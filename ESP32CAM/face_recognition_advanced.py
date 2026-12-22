
import sys
import io
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace', line_buffering=True)
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace', line_buffering=True)

import cv2
import numpy as np
import os
import sqlite3
import threading
import requests
from flask import Flask, jsonify, request
from datetime import datetime
import base64
from PIL import Image, ImageEnhance
import mediapipe as mp
import time
import json
import paho.mqtt.client as mqtt
from skimage.feature import hog, local_binary_pattern


app = Flask(__name__)

# ============================================================
# CONFIG
# ============================================================
BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
IMG_DIR     = os.path.join(BASE_DIR, "img")
TEMP_DIR    = os.path.join(BASE_DIR, "temp")
DB_FILE     = os.path.join(BASE_DIR, "members.db")

ESP32_IP          = "192.168.1.200"  # default — bị ghi đè bởi esp32_config.json nếu có
ESP32_CAPTURE_PORT = 80              # port riêng cho /capture — không tranh với stream port 81
CONFIG_FILE = os.path.join(BASE_DIR, "esp32_config.json")

def _load_esp32_config():
    global ESP32_IP, ESP32_CAPTURE_PORT
    try:
        with open(CONFIG_FILE, 'r') as f:
            data = json.load(f)
            ESP32_IP           = data.get('ip', ESP32_IP)
            ESP32_CAPTURE_PORT = data.get('capture_port', ESP32_CAPTURE_PORT)
            print(f"📂 Loaded ESP32 config: {ESP32_IP} capture={ESP32_CAPTURE_PORT}")
    except FileNotFoundError:
        pass

def _save_esp32_config():
    with open(CONFIG_FILE, 'w') as f:
        json.dump({'ip': ESP32_IP, 'capture_port': ESP32_CAPTURE_PORT}, f)

_load_esp32_config()  # đọc config ngay khi import

MQTT_BROKER = "x4110724.ala.asia-southeast1.emqxsl.com"
MQTT_PORT   = 8883
MQTT_USER   = "smarthome"
MQTT_PASS   = "Smarthome@2024"

# Bypass proxy hệ thống — requests tới ESP32 trên LAN không qua proxy
_NO_PROXY = {"http": "", "https": ""}

# Recognition tuning
CAPTURE_INTERVAL  = 1.0    # giây giữa mỗi lần lấy frame
NUM_WORKERS       = 1      # 1 worker đủ — AI xử lý ~23ms, capture 1 frame/s
MATCH_THRESHOLD   = 0.55   # ngưỡng cho embedding HOG + LBP + grayscale + color
MATCH_MARGIN      = 0.035  # best phải hơn người thứ hai tối thiểu mức này
COOLDOWN_SECONDS  = 6.0    # sau nhận diện thành công, dừng capture 6s
FACE_SIZE         = 96     # crop chuẩn lớn hơn 64x64 để giữ chi tiết hơn
RECOGNIZER_VERSION = "hog_lbp_color_v2"

# Face detection guard — tránh nhận nhầm đồ vật/chuyển động thành khuôn mặt
FACE_DETECTION_CONFIDENCE = 0.45
TRAIN_FACE_DETECTION_CONFIDENCE = 0.45
ENROLL_FACE_DETECTION_CONFIDENCE = 0.45
FACE_CONFIRM_FRAMES       = 1    # phản hồi mở cửa ngay trong 1 frame ổn định
FACE_CONFIRM_IOU          = 0.30
FACE_MIN_AREA_RATIO       = 0.01
FACE_MAX_AREA_RATIO       = 0.45
FACE_MIN_ASPECT_RATIO     = 0.65
FACE_MAX_ASPECT_RATIO     = 1.55
ENABLE_HAAR_FALLBACK      = True

# MQTT topics — phải khớp với AppConfig trong Flutter
TOPIC_FACE_RESULT = "home/face_recognition/result"
TOPIC_FACE_ALERT  = "home/face_recognition/alert"
TOPIC_FACE_BOX    = "home/face_recognition/bbox"   # tọa độ box để Flutter vẽ overlay
TOPIC_SYSTEM_LOG  = "home/system/log"

# ============================================================
# ============================================================
# SHARED STATE
# ============================================================
lock             = threading.Lock()
known_templates  = []
known_names      = []
known_info       = {}
mqtt_client      = None
mqtt_connected   = False
scan_enabled     = False
scan_until       = 0.0

# ============================================================
# MQTT
# ============================================================
def _get_lan_ip() -> str:
    """Trả về IP của PC trên cùng subnet với ESP32 (192.168.x.x / 10.x.x.x).
    Ưu tiên IP cùng dải với ESP32_IP, fallback về IP đầu tiên tìm được."""
    import socket, ipaddress
    esp_net = ipaddress.ip_network(ESP32_IP + '/24', strict=False)
    candidates = []
    try:
        # Lấy tất cả IP của máy bằng cách connect UDP (không gửi gói thật)
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            try:
                addr = ipaddress.ip_address(ip)
                if addr.is_loopback or addr.is_link_local:
                    continue
                candidates.append(ip)
                if addr in esp_net:
                    return ip  # cùng subnet → dùng ngay
            except ValueError:
                pass
    except Exception:
        pass
    # Fallback: connect tới MQTT broker để OS chọn đúng interface
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('8.8.8.8', 80))
            return s.getsockname()[0]
    except Exception:
        pass
    return candidates[0] if candidates else '127.0.0.1'


def on_connect(client, userdata, flags, rc, props=None):
    global mqtt_connected
    if rc == 0:
        mqtt_connected = True
        print("✅ MQTT connected")
        try:
            public_url = os.environ.get("AI_PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL", "")
            public_url = public_url.strip().rstrip("/")
            if not public_url and os.environ.get("RENDER"):
                public_url = "https://smarthome-face-ai.onrender.com"

            if public_url:
                client.publish(
                    'home/server/ip',
                    json.dumps({'url': public_url, 'ip': public_url, 'port': 443}),
                    qos=1,
                    retain=True,
                )
                print(f"📡 Published cloud AI URL: {public_url} → Flutter tự cấu hình")
            else:
                port = int(os.environ.get("PORT", 5000))
                my_ip = _get_lan_ip()
                client.publish('home/server/ip', json.dumps({'ip': my_ip, 'port': port}), qos=1, retain=True)
                print(f"📡 Published server IP: {my_ip}:{port} → Flutter tự cấu hình")
        except Exception as e:
            print(f"⚠️ Cannot publish server address: {e}")
    else:
        mqtt_connected = False
        print(f"❌ MQTT connect failed: {rc}")

def on_disconnect(client, userdata, flags, rc, props=None):
    global mqtt_connected
    mqtt_connected = False
    print(f"⚠️ MQTT disconnected: {rc}")

def init_mqtt():
    global mqtt_client
    try:
        mqtt_client = mqtt.Client(
            client_id=f"ai_server_{int(time.time())}",
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2
        )
        mqtt_client.username_pw_set(MQTT_USER, MQTT_PASS)
        mqtt_client.tls_set()  # TLS cho EMQX Cloud port 8883
        mqtt_client.on_connect    = on_connect
        mqtt_client.on_disconnect = on_disconnect
        mqtt_client.reconnect_delay_set(min_delay=2, max_delay=60)
        mqtt_client.connect(MQTT_BROKER, MQTT_PORT, keepalive=60)
        mqtt_client.loop_start()
        time.sleep(1)
    except Exception as e:
        print(f"❌ MQTT init error: {e}")
        mqtt_client = None

def publish(topic, payload):
    if mqtt_client and mqtt_connected:
        try:
            mqtt_client.publish(topic, json.dumps(payload), qos=1)
            print(f"📤 MQTT [{topic}]: {payload}")
            return True
        except Exception as e:
            print(f"❌ MQTT publish error: {e}")
    return False

# ============================================================
# CAMERA — gọi /capture trên ESP32 (JPEG tĩnh, độc lập với /stream Flutter)
# ESP32 xử lý /stream và /capture trên 2 handler riêng không block nhau
# ============================================================
def capture_frame():
    """Lấy JPEG từ /capture ESP32 port 80. Chỉ thử 1 lần — không retry flood ESP32."""
    url = f"http://{ESP32_IP}:{ESP32_CAPTURE_PORT}/capture"
    try:
        r = requests.get(url, timeout=5, proxies=_NO_PROXY)
        if r.status_code == 200 and r.content:
            arr = np.frombuffer(r.content, np.uint8)
            frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if frame is not None:
                return frame
    except Exception as e:
        print(f"⚠️ capture timeout — skip frame")
    return None

# ============================================================
# IMAGE PROCESSING
# ============================================================
mp_face = mp.solutions.face_detection

def _valid_face_box(frame, bbox, score=1.0, min_confidence=FACE_DETECTION_CONFIDENCE):
    x, y, w, h = bbox
    fh, fw = frame.shape[:2]
    if w <= 0 or h <= 0:
        return False
    area_ratio = (w * h) / float(fw * fh)
    aspect = w / float(h)
    if score < min_confidence:
        return False
    if area_ratio < FACE_MIN_AREA_RATIO or area_ratio > FACE_MAX_AREA_RATIO:
        return False
    if aspect < FACE_MIN_ASPECT_RATIO or aspect > FACE_MAX_ASPECT_RATIO:
        return False
    return True

def _expand_face_box(frame, bbox, pad_ratio=0.2):
    x, y, w, h = bbox
    fh, fw = frame.shape[:2]
    mx, my = int(w * pad_ratio), int(h * pad_ratio)
    x, y = max(0, x - mx), max(0, y - my)
    w, h = min(fw - x, w + 2 * mx), min(fh - y, h + 2 * my)
    return x, y, w, h

def _bbox_iou(a, b):
    if not a or not b:
        return 0.0
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ax2, ay2 = ax + aw, ay + ah
    bx2, by2 = bx + bw, by + bh
    ix1, iy1 = max(ax, bx), max(ay, by)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0

def detect_faces(frame, min_confidence=FACE_DETECTION_CONFIDENCE, allow_haar=ENABLE_HAAR_FALLBACK):
    faces = []
    # Tăng sáng nhẹ trước khi đưa vào MediaPipe để bắt mặt tốt hơn trong phòng tối
    enhanced_frame = enhance(frame)
    with mp_face.FaceDetection(model_selection=0, min_detection_confidence=min_confidence) as fd:
        rgb = cv2.cvtColor(enhanced_frame, cv2.COLOR_BGR2RGB)
        res = fd.process(rgb)
        if res.detections:
            h, w = frame.shape[:2]
            for det in res.detections:
                b = det.location_data.relative_bounding_box
                x, y = int(b.xmin * w), int(b.ymin * h)
                fw, fh = int(b.width * w), int(b.height * h)
                score = float(det.score[0])
                bbox = _expand_face_box(frame, (x, y, fw, fh))
                if bbox[2] >= 35 and bbox[3] >= 35 and _valid_face_box(frame, bbox, score, min_confidence):
                    faces.append({'bbox': bbox, 'score': score, 'source': 'mediapipe'})
    if not faces and allow_haar:
        cascade = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml')
        gray = cv2.equalizeHist(cv2.cvtColor(enhanced_frame, cv2.COLOR_BGR2GRAY))
        for (x, y, w, h) in cascade.detectMultiScale(gray, 1.08, 4, minSize=(35, 35)):
            bbox = (x, y, w, h)
            if _valid_face_box(frame, bbox, min_confidence, min_confidence):
                faces.append({'bbox': bbox, 'score': min_confidence, 'source': 'haar'})
    return faces

def enhance(image):
    # CLAHE trên LAB để tăng sáng thích nghi — hiệu quả với ảnh tối từ ESP32
    lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)
    # Kiểm tra độ sáng trung bình — nếu tối thì tăng mạnh hơn
    mean_l = float(np.mean(l))
    clip = 4.0 if mean_l < 80 else 2.5
    l = cv2.createCLAHE(clipLimit=clip, tileGridSize=(4, 4)).apply(l)
    bgr = cv2.cvtColor(cv2.merge([l, a, b]), cv2.COLOR_LAB2BGR)
    # Nếu quá tối thì boost thêm brightness/contrast qua PIL
    if mean_l < 80:
        pil = Image.fromarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
        pil = ImageEnhance.Brightness(pil).enhance(1.5)
        pil = ImageEnhance.Contrast(pil).enhance(1.4)
        bgr = cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)
    return bgr

def _safe_l2(vec):
    norm = np.linalg.norm(vec)
    return vec / norm if norm > 1e-6 else vec

def _face_crop(frame, bbox):
    x, y, w, h = bbox
    fh, fw = frame.shape[:2]
    cx, cy = x + w / 2.0, y + h / 2.0
    side = int(max(w, h) * 1.25)
    x1 = max(0, int(cx - side / 2))
    y1 = max(0, int(cy - side / 2))
    x2 = min(fw, int(cx + side / 2))
    y2 = min(fh, int(cy + side / 2))
    crop = frame[y1:y2, x1:x2]
    if crop.size == 0 or crop.shape[0] < 40 or crop.shape[1] < 40:
        return None
    return cv2.resize(crop, (FACE_SIZE, FACE_SIZE), interpolation=cv2.INTER_AREA)

def _fallback_enroll_crop(frame, pose=1):
    """Crop dự phòng chỉ dùng cho ảnh enroll/member do người dùng chọn thủ công.
    Không dùng cho live camera để tránh nhận nhầm chuyển động thành người.
    """
    fh, fw = frame.shape[:2]
    side = int(min(fw, fh) * 0.78)
    if side < 40:
        return None
    cx = fw * 0.50
    if int(pose) == 2:
        cx = fw * 0.45
    elif int(pose) == 3:
        cx = fw * 0.55
    cy = fh * 0.42
    x1 = max(0, int(cx - side / 2))
    y1 = max(0, int(cy - side / 2))
    x2 = min(fw, x1 + side)
    y2 = min(fh, y1 + side)
    if x2 - x1 < 40 or y2 - y1 < 40:
        return None
    crop = frame[y1:y2, x1:x2]
    return cv2.resize(crop, (FACE_SIZE, FACE_SIZE), interpolation=cv2.INTER_AREA)

def _member_crop(frame, pose=1):
    faces = detect_faces(
        frame,
        min_confidence=TRAIN_FACE_DETECTION_CONFIDENCE,
        allow_haar=True
    )
    if faces:
        best = max(faces, key=lambda f: f['score'])
        crop = _face_crop(frame, best['bbox'])
        if crop is not None:
            return crop, best.get('source', 'detector')
    crop = _fallback_enroll_crop(frame, pose)
    return crop, 'fallback_crop' if crop is not None else 'none'

def _embedding_from_crop(crop):
    """Embedding nhẹ, không cần dlib/onnx:
    - HOG giữ hình dạng khuôn mặt.
    - LBP histogram ổn hơn với ánh sáng.
    - Grayscale downsample giữ cấu trúc tổng thể.
    - HSV histogram thêm thông tin màu/da.
    Các nhóm feature được normalize riêng rồi ghép lại để tránh nhóm dài áp đảo.
    """
    enh = enhance(crop)
    gray = cv2.equalizeHist(cv2.cvtColor(enh, cv2.COLOR_BGR2GRAY))

    hog_feat = hog(
        gray,
        orientations=9,
        pixels_per_cell=(12, 12),
        cells_per_block=(2, 2),
        block_norm="L2-Hys",
        transform_sqrt=True,
        feature_vector=True,
    ).astype(np.float32)

    lbp = local_binary_pattern(gray, P=8, R=1, method="uniform")
    lbp_hist, _ = np.histogram(lbp.ravel(), bins=np.arange(0, 11), range=(0, 10))
    lbp_hist = lbp_hist.astype(np.float32)

    small = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
    small = small.flatten()

    hsv = cv2.cvtColor(enh, cv2.COLOR_BGR2HSV)
    color_hist = cv2.calcHist([hsv], [0, 1], None, [12, 8], [0, 180, 0, 256]).flatten().astype(np.float32)

    parts = [
        _safe_l2(hog_feat) * 0.50,
        _safe_l2(lbp_hist) * 0.20,
        _safe_l2(small) * 0.20,
        _safe_l2(color_hist) * 0.10,
    ]
    return _safe_l2(np.concatenate(parts).astype(np.float32))

def extract_template(frame, bbox):
    crop = _face_crop(frame, bbox)
    if crop is None:
        return None
    return _embedding_from_crop(crop)

def _augment_face_crops(crop):
    """Tạo mẫu train phụ từ mỗi pose để chịu sáng/tương phản/lệch nhỏ tốt hơn."""
    variants = [crop]
    variants.append(cv2.flip(crop, 1))
    variants.append(cv2.convertScaleAbs(crop, alpha=1.12, beta=10))
    variants.append(cv2.convertScaleAbs(crop, alpha=0.92, beta=-8))
    center = (FACE_SIZE // 2, FACE_SIZE // 2)
    for angle in (-5, 5):
        mat = cv2.getRotationMatrix2D(center, angle, 1.0)
        variants.append(cv2.warpAffine(crop, mat, (FACE_SIZE, FACE_SIZE), borderMode=cv2.BORDER_REFLECT))
    return variants

def compare_templates(t1, t2):
    if t1 is None or t2 is None:
        return 0.0
    # Cosine similarity trên embedding đã normalize
    score = float(np.dot(t1, t2))
    return max(0.0, min(1.0, score))

# ============================================================
# RECOGNITION PIPELINE
# ============================================================

detector = mp.solutions.face_detection.FaceDetection(
    model_selection=0, min_detection_confidence=FACE_DETECTION_CONFIDENCE
)

def _drain_capture(duration: float):
    """Trong thời gian cooldown vẫn gọi /capture mỗi 1s để ESP32 không tắc buffer."""
    end = time.time() + duration
    while time.time() < end:
        try:
            requests.get(
                f"http://{ESP32_IP}:{ESP32_CAPTURE_PORT}/capture",
                timeout=2, proxies=_NO_PROXY
            )
        except Exception:
            pass
        time.sleep(CAPTURE_INTERVAL)

def process_frame_and_publish(frame):
    """Xử lý nhận diện 1 frame nhận được và publish MQTT kết quả."""
    if frame is None:
        return {'status': 'error', 'message': 'Frame is None'}

    ts = int(time.time() * 1000)
    fh, fw = frame.shape[:2]
    faces = detect_faces(frame)

    if not faces:
        publish(TOPIC_FACE_BOX, {'clear': True, 'ts': ts})
        print("🚫 No face")
        return {'status': 'no_face', 'ts': ts}

    best = max(faces, key=lambda f: f['score'])
    x, y, w, h = best['bbox']
    print(f"👤 face score={best['score']:.2f} source={best.get('source', 'unknown')}")

    publish(TOPIC_FACE_BOX, {
        'x': round(x / fw, 4), 'y': round(y / fh, 4),
        'w': round(w / fw, 4), 'h': round(h / fh, 4),
        'ts': ts,
    })

    # ── Match ────────────────────────────────────────────
    templ = extract_template(frame, best['bbox'])
    if templ is None:
        print("⚠️ Face crop/template failed — skip matching")
        return {'status': 'template_failed', 'ts': ts}

    with lock:
        lt, ln, li = list(known_templates), list(known_names), dict(known_info)

    if not lt:
        print("⚠️ No trained member templates — open app enroll again or call /train")
        return {'status': 'no_templates', 'ts': ts}

    per_member_scores = {}
    for i, kt in enumerate(lt):
        score = compare_templates(templ, kt)
        per_member_scores.setdefault(ln[i], []).append(score)

    ranked = []
    for name, scores in per_member_scores.items():
        top_scores = sorted(scores, reverse=True)[:3]
        final_score = 0.70 * top_scores[0] + 0.30 * (sum(top_scores) / len(top_scores))
        ranked.append((name, final_score, top_scores[0], len(scores)))
    ranked.sort(key=lambda item: item[1], reverse=True)

    best_name = ranked[0][0] if ranked else None
    best_score = ranked[0][1] if ranked else 0.0
    second_score = ranked[1][1] if len(ranked) > 1 else 0.0
    margin = best_score - second_score
    scores_debug = [f"{name}={score:.3f}/max{max_score:.3f}/n{count}" for name, score, max_score, count in ranked[:5]]
    print(f"🔍 scores: {', '.join(scores_debug)} | threshold={MATCH_THRESHOLD} margin={margin:.3f}")

    if best_score < MATCH_THRESHOLD:
        best_name = None
    elif len(ranked) > 1 and margin < MATCH_MARGIN:
        print(f"⚠️ Match rejected — margin {margin:.3f} < {MATCH_MARGIN}")
        best_name = None

    ts2 = int(time.time() * 1000)
    if best_name:
        info = li.get(best_name, {})
        display_name = info.get('name', best_name)
        print(f"✅ {display_name} ({best_score*100:.0f}%)")
        payload = {
            'matched': True, 'name': display_name,
            'id': info.get('id', ''), 'user_id': info.get('user_id', ''), 'role': info.get('role', ''),
            'confidence': round(best_score, 3), 'ts': ts2,
        }
        publish(TOPIC_FACE_RESULT, payload)
        return payload
    else:
        print(f"⚠️ Stranger ({best_score*100:.0f}%)")
        payload = {
            'matched': False, 'name': 'Người lạ',
            'confidence': round(best_score, 3), 'ts': ts2,
        }
        publish(TOPIC_FACE_ALERT, payload)
        return payload

def _capturer():
    """Single-loop pipeline:
    - Lấy 1 frame mỗi CAPTURE_INTERVAL giây
    - Detect + match ngay trong loop
    - Sau khi nhận diện thành công (matched hoặc stranger) → sleep COOLDOWN_SECONDS
      tránh nhận diện lại cùng 1 khuôn mặt nhiều lần liên tiếp
    """
    print(f"📸 Capturer started — interval={CAPTURE_INTERVAL}s, cooldown={COOLDOWN_SECONDS}s")
    prev_face_bbox = None
    stable_face_count = 0

    while True:
        global scan_enabled, scan_until
        # Chỉ quét khi có lệnh từ app Flutter
        if not scan_enabled or time.time() > scan_until:
            if scan_enabled:
                scan_enabled = False
                prev_face_bbox = None
                stable_face_count = 0
                publish(TOPIC_FACE_BOX, {'clear': True, 'ts': int(time.time() * 1000)})
                print("⏸️ Hết thời gian quét — tự dừng")
            time.sleep(0.5)
            continue
        t0 = time.time()
        frame = capture_frame()
        if frame is None:
            # ESP32 bận — thử lại sau 0.5s, không sleep 1s full
            time.sleep(0.5)
            continue

        ts = int(time.time() * 1000)

        fh, fw = frame.shape[:2]
        faces = detect_faces(frame)

        if not faces:
            prev_face_bbox = None
            stable_face_count = 0
            publish(TOPIC_FACE_BOX, {'clear': True, 'ts': ts})
            print("🚫 No face")
            elapsed = time.time() - t0
            time.sleep(max(0.0, CAPTURE_INTERVAL - elapsed))
            continue

        best = max(faces, key=lambda f: f['score'])
        x, y, w, h = best['bbox']
        iou = _bbox_iou(prev_face_bbox, best['bbox'])
        if iou >= FACE_CONFIRM_IOU:
            stable_face_count += 1
        else:
            stable_face_count = 1
        prev_face_bbox = best['bbox']

        print(f"👤 face score={best['score']:.2f} source={best.get('source', 'unknown')} stable={stable_face_count}/{FACE_CONFIRM_FRAMES} iou={iou:.2f}")

        publish(TOPIC_FACE_BOX, {
            'x': round(x / fw, 4), 'y': round(y / fh, 4),
            'w': round(w / fw, 4), 'h': round(h / fh, 4),
            'ts': ts,
        })

        if stable_face_count < FACE_CONFIRM_FRAMES:
            print("⏳ Face candidate not stable enough — wait next frame")
            elapsed = time.time() - t0
            time.sleep(max(0.0, CAPTURE_INTERVAL - elapsed))
            continue

        # ── Match ────────────────────────────────────────────
        templ = extract_template(frame, best['bbox'])
        if templ is None:
            print("⚠️ Face crop/template failed — skip matching")
            elapsed = time.time() - t0
            time.sleep(max(0.0, CAPTURE_INTERVAL - elapsed))
            continue

        with lock:
            lt, ln, li = list(known_templates), list(known_names), dict(known_info)

        if not lt:
            print("⚠️ No trained member templates — open app enroll again or call /train")
            elapsed = time.time() - t0
            time.sleep(max(0.0, CAPTURE_INTERVAL - elapsed))
            continue

        per_member_scores = {}
        for i, kt in enumerate(lt):
            score = compare_templates(templ, kt)
            per_member_scores.setdefault(ln[i], []).append(score)

        ranked = []
        for name, scores in per_member_scores.items():
            top_scores = sorted(scores, reverse=True)[:3]
            # Blend max và mean top-3: ổn định hơn so với chỉ max 1 template
            final_score = 0.70 * top_scores[0] + 0.30 * (sum(top_scores) / len(top_scores))
            ranked.append((name, final_score, top_scores[0], len(scores)))
        ranked.sort(key=lambda item: item[1], reverse=True)

        best_name = ranked[0][0] if ranked else None
        best_score = ranked[0][1] if ranked else 0.0
        second_score = ranked[1][1] if len(ranked) > 1 else 0.0
        margin = best_score - second_score
        scores_debug = [f"{name}={score:.3f}/max{max_score:.3f}/n{count}" for name, score, max_score, count in ranked[:5]]
        print(f"🔍 scores: {', '.join(scores_debug)} | threshold={MATCH_THRESHOLD} margin={margin:.3f}")

        if best_score < MATCH_THRESHOLD:
            best_name = None
        elif len(ranked) > 1 and margin < MATCH_MARGIN:
            print(f"⚠️ Match rejected — margin {margin:.3f} < {MATCH_MARGIN}")
            best_name = None

        now = time.time()
        ts2 = int(now * 1000)
        if best_name:
            info = li.get(best_name, {})
            display_name = info.get('name', best_name)
            print(f"✅ {display_name} ({best_score*100:.0f}%) — cooldown {COOLDOWN_SECONDS}s")
            publish(TOPIC_FACE_RESULT, {
                'matched': True, 'name': display_name,
                'id': info.get('id', ''), 'user_id': info.get('user_id', ''), 'role': info.get('role', ''),
                'confidence': round(best_score, 3), 'ts': ts2,
            })
            scan_enabled = False  # quét trúng mở cửa xong thì tự tắt luôn
            # Cooldown — vẫn capture để drain ESP32 buffer, không xử lý AI
            _drain_capture(COOLDOWN_SECONDS)
        else:
            print(f"⚠️ Stranger ({best_score*100:.0f}%) — cooldown {COOLDOWN_SECONDS}s")
            publish(TOPIC_FACE_ALERT, {
                'matched': False, 'name': 'Người lạ',
                'confidence': round(best_score, 3), 'ts': ts2,
            })
            _drain_capture(COOLDOWN_SECONDS)
            continue

        # Sau cooldown không cần sleep thêm — tiếp tục loop ngay


def _start_recognition_worker():
    """Khởi động capturer trong daemon thread, watchdog tự restart nếu crash."""
    def _watchdog():
        while True:
            try:
                _capturer()
            except Exception as e:
                print(f"💀 Capturer crashed: {e} — restarting in 3s")
                time.sleep(3)
    threading.Thread(target=_watchdog, daemon=True).start()

# ============================================================
# DATABASE
# ============================================================
def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    conn.execute('''
        CREATE TABLE IF NOT EXISTS members (
            id TEXT NOT NULL, user_id TEXT NOT NULL DEFAULT '0', name TEXT NOT NULL,
            role TEXT DEFAULT "Thành viên",
            avatar TEXT, pose1 TEXT, pose2 TEXT, pose3 TEXT,
            enrolled_at TEXT,
            PRIMARY KEY (id, user_id)
        )
    ''')
    conn.commit(); conn.close()

def _resolve_pose_path(raw_path):
    """Chuẩn hóa đường dẫn ảnh từ SQLite (Windows/Linux) để chạy ổn định trên Render."""
    if not raw_path:
        return None
    norm = raw_path.replace("\\", "/")
    if norm.startswith("ESP32CAM/"):
        norm = norm[len("ESP32CAM/"):]
    for candidate in (
        norm,
        os.path.join(BASE_DIR, norm),
        os.path.join(IMG_DIR, os.path.basename(norm)),
    ):
        if os.path.exists(candidate):
            return candidate
    return None

def load_known_faces():
    global known_templates, known_names, known_info
    nt, nn, ni = [], [], {}
    conn = get_db()
    member_count = 0
    for row in conn.execute("SELECT * FROM members").fetchall():
        key = f"{row['user_id']}_{row['name']}"
        member_has_template = False
        for p in ['pose1', 'pose2', 'pose3']:
            path = _resolve_pose_path(row[p])
            if path:
                bgr = cv2.imread(path)
                if bgr is not None:
                    pose_num = int(p[-1])
                    crop, source = _member_crop(bgr, pose_num)
                    if crop is not None:
                        for aug in _augment_face_crops(crop):
                            t = _embedding_from_crop(aug)
                            nt.append(t); nn.append(key)
                            member_has_template = True
                        ni[key] = {'id': row['id'], 'user_id': row['user_id'], 'role': row['role'], 'name': row['name']}
                    else:
                        print(f"⚠️ Cannot train {row['name']} {p}: no usable crop")
        if member_has_template:
            member_count += 1
    conn.close()
    with lock:
        known_templates, known_names, known_info = nt, nn, ni
    print(f"📚 Trained {RECOGNIZER_VERSION}: {len(nt)} templates from {member_count} members")

# ============================================================
# REST API — chỉ dành cho Flutter enroll/delete/sync
# Recognition KHÔNG còn qua API nữa
# ============================================================
@app.route('/members', methods=['GET'])
def get_members():
    user_id = str(request.args.get('user_id', '0'))
    conn = get_db()
    rows = conn.execute("SELECT id, name, role, avatar, enrolled_at FROM members WHERE user_id=?", (user_id,)).fetchall()
    conn.close()
    return jsonify({'members': [dict(r) for r in rows]}), 200

@app.route('/enroll', methods=['POST'])
def enroll():
    data = request.json
    name    = data['name'].strip()
    m_id    = str(data.get('id', ''))
    user_id = str(data.get('user_id', '0'))
    role    = data.get('role', 'Thành viên')
    avatar  = data.get('avatar', '')
    pose    = int(data.get('pose', 1))
    img_data = base64.b64decode(data['image_base64'])
    bgr = cv2.imdecode(np.frombuffer(img_data, np.uint8), cv2.IMREAD_COLOR)
    if bgr is None:
        return jsonify({'error': 'No face found in image'}), 400
    crop, crop_source = _member_crop(bgr, pose)
    if crop is None:
        return jsonify({'error': 'No usable face crop in image'}), 400
    os.makedirs(IMG_DIR, exist_ok=True)
    path = os.path.join(IMG_DIR, f"{user_id}_{m_id}_pose{pose}.jpg")
    cv2.imwrite(path, bgr)
    conn = get_db()
    if conn.execute("SELECT id FROM members WHERE id=? AND user_id=?", (m_id, user_id)).fetchone():
        conn.execute(f"UPDATE members SET name=?,role=?,avatar=?,pose{pose}=? WHERE id=? AND user_id=?",
                     (name, role, avatar, path, m_id, user_id))
    else:
        conn.execute(f"INSERT INTO members (id,user_id,name,role,avatar,pose{pose},enrolled_at) VALUES (?,?,?,?,?,?,?)",
                     (m_id, user_id, name, role, avatar, path, datetime.now().isoformat()))
    conn.commit(); conn.close()
    load_known_faces()
    return jsonify({'message': 'Enrolled', 'pose': pose, 'crop_source': crop_source}), 200

@app.route('/delete', methods=['POST'])
def delete_member():
    data = request.json
    u_id = data.get('id', '').strip()
    user_id = str(data.get('user_id', '0'))
    conn = get_db()
    row = conn.execute("SELECT * FROM members WHERE id=? AND user_id=?", (u_id, user_id)).fetchone()
    if not row:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    for p in ['pose1', 'pose2', 'pose3']:
        if row[p] and os.path.exists(row[p]): os.remove(row[p])
    conn.execute("DELETE FROM members WHERE id=? AND user_id=?", (u_id, user_id))
    conn.commit(); conn.close()
    load_known_faces()
    return jsonify({'message': 'Deleted'}), 200

@app.route('/train', methods=['POST', 'GET'])
def train_faces():
    """Train lại recognizer từ ảnh pose đã lưu trong members.db.
    Không cần gọi khi enroll/delete vì hai API đó tự train lại.
    API này dùng khi copy members.db/img từ máy khác hoặc muốn reload thủ công.
    """
    load_known_faces()
    with lock:
        template_count = len(known_templates)
        member_count = len(set(known_names))
    return jsonify({
        'message': 'Trained',
        'recognizer': RECOGNIZER_VERSION,
        'templates': template_count,
        'members': member_count,
        'threshold': MATCH_THRESHOLD,
        'margin': MATCH_MARGIN,
    }), 200

@app.route('/config', methods=['POST', 'GET'])
def set_config():
    """Flutter gọi sau BLE provisioning để cập nhật IP ESP32"""
    global ESP32_IP, ESP32_CAPTURE_PORT
    if request.method == 'POST' and request.is_json:
        data = request.json
    else:
        data = request.args

    changed = False
    if 'ip' in data and data['ip']:
        ESP32_IP = data['ip']
        changed = True
    if 'capture_port' in data:
        ESP32_CAPTURE_PORT = int(data['capture_port'])
        changed = True

    if changed:
        print(f"📡 ESP32 config updated: {ESP32_IP} capture={ESP32_CAPTURE_PORT}")
        _save_esp32_config()

    return jsonify({'ip': ESP32_IP, 'capture_port': ESP32_CAPTURE_PORT}), 200

@app.route('/status', methods=['GET'])
def status():
    with lock:
        count = len(known_templates)
        member_count = len(set(known_names))
    return jsonify({
        'status': 'running',
        'esp32': f"{ESP32_IP}:{ESP32_CAPTURE_PORT}",
        'templates': count,
        'members': member_count,
        'recognizer': RECOGNIZER_VERSION,
        'threshold': MATCH_THRESHOLD,
        'margin': MATCH_MARGIN,
        'mqtt': mqtt_connected,
        'workers': 1,
    }), 200

@app.route('/api/recognize', methods=['POST'])
def api_recognize():
    img_bytes = request.data
    if not img_bytes:
        return jsonify({"error": "No image data"}), 400
    np_arr = np.frombuffer(img_bytes, np.uint8)
    frame = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)
    if frame is None:
        return jsonify({"error": "Invalid JPEG"}), 400

    # Gọi hàm xử lý nhận diện khuôn mặt & publish MQTT
    result = process_frame_and_publish(frame)
    return jsonify({"status": "ok", "result": result}), 200

@app.route('/health', methods=['GET'])
def health():
    return jsonify({'status': 'ok'}), 200

# ============================================================
# mDNS BROADCAST — Flutter tự tìm server, không cần nhập IP
# ============================================================
def start_mdns(port=5000):
    """Broadcast service _smarthome._tcp trên LAN để Flutter tự discover."""
    try:
        import socket as _sock
        from zeroconf import Zeroconf, ServiceInfo
        zc = Zeroconf()
        local_ip = _get_lan_ip()
        info = ServiceInfo(
            "_smarthome._tcp.local.",
            "SmartHome AI Server._smarthome._tcp.local.",
            addresses=[_sock.inet_aton(local_ip)],
            port=port,
            properties={'version': '1.0', 'esp32': ESP32_IP},
        )
        zc.register_service(info)
        print(f"📡 mDNS broadcast: smarthome.local → {local_ip}:{port}")
        print(f"   Flutter sẽ tự tìm thấy server — không cần nhập IP thủ công")
        return zc, info
    except ImportError:
        print("⚠️ zeroconf chưa cài — chạy: pip install zeroconf")
        print("   Flutter cần nhập IP thủ công trong Devices → Cấu hình AI Server")
        return None, None
    except Exception as e:
        print(f"⚠️ mDNS error: {e}")
        return None, None

# ============================================================
# SCAN CONTROL API
# ============================================================
@app.route('/scan/start', methods=['POST', 'GET'])
def start_scan():
    global scan_enabled, scan_until
    if request.method == 'POST' and request.is_json:
        duration = int(request.json.get('duration', 15))
    else:
        duration = int(request.args.get('duration', 15))
    duration = max(5, min(60, duration))
    scan_enabled = True
    scan_until = time.time() + duration
    print(f"▶️ Bắt đầu quét khuôn mặt trong {duration}s")
    return jsonify({'scanning': True, 'duration': duration}), 200

@app.route('/scan/stop', methods=['POST', 'GET'])
def stop_scan():
    global scan_enabled
    scan_enabled = False
    publish(TOPIC_FACE_BOX, {'clear': True, 'ts': int(time.time() * 1000)})
    print("⏹️ Đã dừng quét khuôn mặt")
    return jsonify({'scanning': False}), 200

# ============================================================
# MAIN
# ============================================================
if __name__ == '__main__':
    from waitress import serve
    os.makedirs(IMG_DIR, exist_ok=True)
    os.makedirs(TEMP_DIR, exist_ok=True)
    init_db()
    load_known_faces()
    init_mqtt()

    # Chỉ chạy loop capturer nếu cờ ENABLE_CAPTURER=true (mặc định tắt trên cloud/Render)
    ENABLE_CAPTURER = os.environ.get("ENABLE_CAPTURER", "false").lower() in ("true", "1", "yes")
    if ENABLE_CAPTURER:
        _start_recognition_worker()
    else:
        print("ℹ️ Capturer background worker is disabled. Frames will be processed via POST /api/recognize")

    port = int(os.environ.get("PORT", 5000))
    print(f"🚀 AI Server starting on port {port}")
    print(f"📡 MQTT: {MQTT_BROKER}:{MQTT_PORT}")
    serve(app, host="0.0.0.0", port=port)

