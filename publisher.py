"""
ESP32-CAM Serial Publisher — Forest Wildlife & Low-Network Edition
==================================================================
Reads raw JPEG frames strictly from an ESP32-CAM over a USB-to-TTL
serial converter (NO laptop webcam), performs 100% offline edge AI
detection for BOTH humans and forest/wild animals using YOLOv8n-OIV7
(Open Images V7 — 601 classes via ONNX Runtime), saves detections
locally for zero-network resilience, and uploads frames to the relay
server with adaptive low-bandwidth compression and offline retry.

CRITICAL ANTI-LATENCY & LOW-NETWORK MEASURES:
  1. Serial Buffer Purging: ser.reset_input_buffer() discards stale
     backed-up serial data so we only read the newest live ESP32-CAM frame.
  2. 100% Offline Edge AI: YOLOv8n-OIV7 ONNX runs locally on CPU (~40ms)
     with zero internet required.
  3. Local Sighting Archival: Every animal/human detection is saved to
     captures/YYYY-MM-DD/ and logged in captures/detections.csv.
  4. Adaptive Forest Bandwidth Mode: Sends lightweight periodic
     heartbeats when the forest scene is clear, and immediately bursts
     annotated detections when wildlife or people appear.
  5. Offline Retry Queue: Detection frames that fail during signal drops
     are queued and auto-flushed when the network returns.

Protocol:
  [0xAA 0xBB] [4-byte LE size] [JPEG payload of `size` bytes]

Usage:
  python publisher.py                      # Auto-detects TTL port & relay
  python publisher.py COM19                # Specific USB-to-TTL COM port
  python publisher.py --forest             # Force low-bandwidth forest mode
  python publisher.py --conf 0.25          # Adjust detection sensitivity
  python publisher.py --relay http://localhost:3001/upload
"""

import os
import csv
import sys
import time
import struct
import base64
import argparse
import threading
from collections import deque
from datetime import datetime

import cv2
import numpy as np
import requests
import serial
import serial.tools.list_ports

try:
    from ultralytics import YOLO
    YOLO_AVAILABLE = True
except ImportError:
    YOLO_AVAILABLE = False

from notifier import AlertNotifier

# ═══════════════════════════════════════════════════════════════
# ▸ CONFIGURATION
# ═══════════════════════════════════════════════════════════════
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MODELS_DIR = os.path.join(BASE_DIR, "models")
CAPTURES_DIR = os.path.join(BASE_DIR, "captures")

ONNX_MODEL_PATH = os.path.join(MODELS_DIR, "yolov8n-oiv7.onnx")
PT_MODEL_PATH = os.path.join(MODELS_DIR, "yolov8n-oiv7.pt")

DEFAULT_LOCAL_RELAY = "http://localhost:3001/upload"
DEFAULT_CLOUD_RELAY = "https://image-esp32-cam.onrender.com/upload"

SERIAL_PORT = "COM19"
BAUD_RATE = 115200

OUTPUT_WIDTH = 480
OUTPUT_HEIGHT = 360

# Quality settings (Normal vs Low-Bandwidth Forest Mode)
JPEG_QUALITY_NORMAL = 70
JPEG_QUALITY_DETECTION = 65
JPEG_QUALITY_HEARTBEAT = 42

# Inference settings
DEFAULT_CONF = 0.28
YOLO_IMGSZ = 320
YOLO_IOU = 0.45

# Low-network forest adaptation settings
HEARTBEAT_INTERVAL_SEC = 3.0     # In forest mode, upload idle frames every 3s
CAPTURE_COOLDOWN_SEC = 3.0       # Minimum seconds between saving same label locally
MAX_RETRY_QUEUE = 30             # Max detection frames buffered during net outage
AUTO_FOREST_AFTER_FAILS = 2      # Auto-enable forest mode after N consecutive upload failures

# Sync header bytes from ESP32-CAM
SYNC_BYTE_1 = 0xAA
SYNC_BYTE_2 = 0xBB
MIN_FRAME_SIZE = 1024
MAX_FRAME_SIZE = 512000
MAX_CONSECUTIVE_ERRORS = 20
# ═══════════════════════════════════════════════════════════════

# Curated Open Images V7 classes for forest wildlife & human surveillance
DANGER_ANIMALS = {
    "Tiger", "Lion", "Leopard", "Cheetah", "Jaguar (Animal)", "Lynx",
    "Bear", "Brown bear", "Polar bear", "Elephant", "Rhinoceros",
    "Hippopotamus", "Crocodile", "Snake", "Scorpion", "Carnivore"
}

WILDLIFE_ANIMALS = {
    "Animal", "Mammal", "Antelope", "Deer", "Monkey", "Fox", "Pig",
    "Bull", "Cattle", "Goat", "Sheep", "Horse", "Mule", "Camel",
    "Giraffe", "Zebra", "Kangaroo", "Panda", "Red panda", "Koala",
    "Alpaca", "Armadillo", "Bat (Animal)", "Dog", "Cat", "Rabbit",
    "Raccoon", "Hedgehog", "Skunk", "Otter", "Squirrel", "Mouse",
    "Hamster", "Porcupine", "Bird", "Eagle", "Falcon", "Owl", "Raven",
    "Magpie", "Woodpecker", "Sparrow", "Parrot", "Canary", "Blue jay",
    "Duck", "Goose", "Swan", "Turkey", "Chicken", "Ostrich", "Penguin",
    "Tortoise", "Turtle", "Sea turtle", "Lizard", "Reptile", "Frog",
    "Snail", "Worm", "Caterpillar", "Bee", "Butterfly",
    "Moths and butterflies", "Dragonfly", "Ladybug", "Spider",
    "Centipede", "Tick", "Insect", "Crab", "Fish", "Goldfish",
    "Dolphin", "Harbor seal", "Sea lion", "Whale", "Shark"
}

HUMAN_CLASSES = {"Person", "Man", "Woman", "Boy", "Girl"}
GENERIC_ANIMAL_CLASSES = {"Animal", "Mammal", "Carnivore", "Bird", "Reptile", "Insect"}

ALL_TARGET_CLASSES = DANGER_ANIMALS | WILDLIFE_ANIMALS | HUMAN_CLASSES

# Shared upload / network state
upload_thread = None
state_lock = threading.Lock()
frames_skipped = 0
consecutive_net_failures = 0
auto_forest_active = False
retry_queue = deque(maxlen=MAX_RETRY_QUEUE)
last_saved_by_label = {}


def detect_relay_url(specified_url=None):
    """Use specified relay URL, local relay if active, or default cloud relay."""
    if specified_url:
        return specified_url

    try:
        r = requests.get("http://localhost:3001/health", timeout=0.8)
        if r.status_code == 200:
            print("[INFO] Detected active local relay server on http://localhost:3001")
            return DEFAULT_LOCAL_RELAY
    except Exception:
        pass

    return DEFAULT_CLOUD_RELAY


def select_serial_port(requested_port=None):
    """Select the requested COM port or auto-detect a USB-to-TTL serial port."""
    if requested_port:
        return requested_port

    ports = list(serial.tools.list_ports.comports())
    if not ports:
        return SERIAL_PORT

    for p in ports:
        desc = (p.description or "").upper()
        if any(tag in desc for tag in ("CP210", "SILICON", "CH340", "FTDI", "UART", "USB")):
            print(f"[INFO] Auto-detected TTL converter: {p.device} ({p.description})")
            return p.device

    print(f"[INFO] Auto-selected serial port: {ports[0].device} ({ports[0].description})")
    return ports[0].device


def load_detector():
    """Load offline YOLOv8n-OIV7 ONNX/PT wildlife+human model and Haar face fallback."""
    yolo_model = None
    target_indices = None

    if YOLO_AVAILABLE:
        model_path = None
        if os.path.exists(ONNX_MODEL_PATH):
            model_path = ONNX_MODEL_PATH
        elif os.path.exists(PT_MODEL_PATH):
            model_path = PT_MODEL_PATH

        if model_path:
            print(f"[INFO] Loading offline Wildlife+Human AI model: {os.path.basename(model_path)}")
            yolo_model = YOLO(model_path, task="detect")
            names = yolo_model.names
            target_indices = [idx for idx, name in names.items() if name in ALL_TARGET_CLASSES]
            print(f"[INFO] Offline AI ready ({len(target_indices)} wildlife/animal/human classes enabled)")
        else:
            print("[WARN] Local YOLO model not found in models/. Falling back to face cascade only.")
    else:
        print("[WARN] ultralytics not installed. Using Haar Cascade face detection only.")

    cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
    face_cascade = cv2.CascadeClassifier(cascade_path)
    if face_cascade.empty():
        print("[WARN] Could not load Haar Cascade from:", cascade_path)
        face_cascade = None

    return yolo_model, target_indices, face_cascade


def compute_iou(box_a, box_b):
    """Compute Intersection over Union of two (x1, y1, x2, y2) boxes."""
    x1 = max(box_a[0], box_b[0])
    y1 = max(box_a[1], box_b[1])
    x2 = min(box_a[2], box_b[2])
    y2 = min(box_a[3], box_b[3])
    inter = max(0, x2 - x1) * max(0, y2 - y1)
    if inter == 0:
        return 0.0
    area_a = max(1, (box_a[2] - box_a[0]) * (box_a[3] - box_a[1]))
    area_b = max(1, (box_b[2] - box_b[0]) * (box_b[3] - box_b[1]))
    return inter / float(area_a + area_b - inter)


def deduplicate_detections(raw_dets):
    """
    Suppress generic/overlapping duplicate boxes:
    - Prefer specific animal species (e.g. Tiger, Deer) over generic 'Animal'/'Mammal'.
    - Merge overlapping Person/Man/Woman/Boy/Girl into one clean human detection.
    """
    sorted_dets = sorted(raw_dets, key=lambda d: (
        0 if d["label"] in GENERIC_ANIMAL_CLASSES else 1,
        d["conf"]
    ), reverse=True)

    kept = []
    for det in sorted_dets:
        suppress = False
        for existing in kept:
            iou = compute_iou(det["box"], existing["box"])
            if iou > 0.55:
                # Both human or same category -> suppress overlapping duplicate
                if det["category"] == existing["category"]:
                    suppress = True
                    break
                # Generic animal overlapping specific animal -> suppress generic
                if det["label"] in GENERIC_ANIMAL_CLASSES and existing["category"] in ("danger", "wildlife"):
                    suppress = True
                    break
        if not suppress:
            kept.append(det)
    return kept


def classify_label(label):
    """Return (category, alert_level, BGR_color) for a detected class."""
    clean = label.replace(" (Animal)", "")
    if label in DANGER_ANIMALS:
        return "danger", "danger", (0, 0, 255), clean
    if label in WILDLIFE_ANIMALS:
        return "wildlife", "wildlife", (0, 180, 255), clean
    return "person", "person", (0, 255, 0), clean


def save_local_capture(frame, detections, alert_level):
    """
    Save annotated detection snapshot and CSV log locally on disk.
    Works 100% offline in zero-network forest deployments.
    """
    now = datetime.now()
    date_dir = os.path.join(CAPTURES_DIR, now.strftime("%Y-%m-%d"))
    os.makedirs(date_dir, exist_ok=True)

    top_det = detections[0]
    label_slug = top_det["label"].lower().replace(" ", "_")
    last_t = last_saved_by_label.get(label_slug, 0.0)
    if time.time() - last_t < CAPTURE_COOLDOWN_SEC:
        return None

    last_saved_by_label[label_slug] = time.time()
    filename = f"{now.strftime('%H-%M-%S')}_{label_slug}.jpg"
    filepath = os.path.join(date_dir, filename)
    cv2.imwrite(filepath, frame, [cv2.IMWRITE_JPEG_QUALITY, 85])

    csv_path = os.path.join(CAPTURES_DIR, "detections.csv")
    write_header = not os.path.exists(csv_path)
    try:
        with open(csv_path, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            if write_header:
                writer.writerow(["timestamp", "label", "category", "confidence", "alert_level", "image_path"])
            for d in detections:
                writer.writerow([
                    now.isoformat(timespec="seconds"),
                    d["label"],
                    d["category"],
                    f"{d['conf']:.2f}",
                    alert_level,
                    os.path.relpath(filepath, BASE_DIR)
                ])
    except OSError as e:
        print(f"[WARN] Could not write detections.csv: {e}")

    return filepath


def find_sync_header(ser):
    """Scan incoming serial bytes until 0xAA 0xBB sync header is found."""
    while True:
        byte1 = ser.read(1)
        if len(byte1) == 0:
            continue
        if byte1[0] == SYNC_BYTE_1:
            byte2 = ser.read(1)
            if len(byte2) == 0:
                continue
            if byte2[0] == SYNC_BYTE_2:
                return True


def read_frame_payload(ser):
    """Read 4-byte LE frame size and raw JPEG bytes from ESP32-CAM serial."""
    size_bytes = ser.read(4)
    if len(size_bytes) < 4:
        print("[WARN] Incomplete size field, skipping frame")
        return None

    frame_size = struct.unpack('<I', size_bytes)[0]
    if frame_size < MIN_FRAME_SIZE or frame_size > MAX_FRAME_SIZE:
        print(f"[WARN] Suspicious frame size: {frame_size} bytes, skipping")
        return None

    jpeg_data = bytearray()
    remaining = frame_size
    while remaining > 0:
        chunk = ser.read(min(remaining, 4096))
        if len(chunk) == 0:
            print("[WARN] Serial read timeout during payload, skipping frame")
            return None
        jpeg_data.extend(chunk)
        remaining -= len(chunk)

    return bytes(jpeg_data)


def process_frame(jpeg_bytes, yolo_model, target_indices, face_cascade, conf_thresh, forest_mode, notifier=None):
    """
    Decode ESP32-CAM JPEG, upscale, run offline animal+human AI detection,
    draw color-coded bounding boxes, save local sightings, and encode JPEG.
    """
    np_arr = np.frombuffer(jpeg_bytes, dtype=np.uint8)
    frame = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)
    if frame is None:
        print("[WARN] Failed to decode JPEG frame")
        return None, [], "none"

    frame = cv2.resize(frame, (OUTPUT_WIDTH, OUTPUT_HEIGHT), interpolation=cv2.INTER_LINEAR)
    raw_dets = []

    if yolo_model is not None:
        results = yolo_model.predict(
            frame,
            imgsz=YOLO_IMGSZ,
            conf=conf_thresh,
            iou=YOLO_IOU,
            classes=target_indices,
            verbose=False
        )
        for r in results:
            if r.boxes is None:
                continue
            for box in r.boxes:
                cls_id = int(box.cls[0])
                conf = float(box.conf[0])
                raw_name = yolo_model.names[cls_id]
                cat, alert_lvl, color, clean_name = classify_label(raw_name)
                x1, y1, x2, y2 = [int(v) for v in box.xyxy[0].tolist()]
                raw_dets.append({
                    "label": clean_name,
                    "category": cat,
                    "alert_level": alert_lvl,
                    "color": color,
                    "conf": conf,
                    "box": (x1, y1, x2, y2)
                })

    detections = deduplicate_detections(raw_dets)

    # Optional Haar face confirmation if no YOLO person box was found
    if not any(d["category"] == "person" for d in detections) and face_cascade is not None:
        gray = cv2.equalizeHist(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
        faces = face_cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(30, 30))
        for (x, y, w, h) in faces:
            detections.append({
                "label": "Person (Face)",
                "category": "person",
                "alert_level": "person",
                "color": (0, 255, 0),
                "conf": 0.75,
                "box": (x, y, x + w, y + h)
            })

    # Determine overall frame alert level
    alert_level = "none"
    if any(d["category"] == "danger" for d in detections):
        alert_level = "danger"
    elif any(d["category"] == "wildlife" for d in detections):
        alert_level = "wildlife"
    elif any(d["category"] == "person" for d in detections):
        alert_level = "person"

    # Draw bounding boxes & HUD tag
    for d in detections:
        x1, y1, x2, y2 = d["box"]
        color = d["color"]
        tag = f"{d['label'].upper()} {int(d['conf'] * 100)}%"
        if d["category"] == "danger":
            tag = f"! {tag}"
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
        (tw, th), _ = cv2.getTextSize(tag, cv2.FONT_HERSHEY_SIMPLEX, 0.45, 1)
        ty = max(th + 6, y1)
        cv2.rectangle(frame, (x1, ty - th - 6), (x1 + tw + 6, ty), color, -1)
        text_color = (255, 255, 255) if d["category"] == "danger" else (0, 0, 0)
        cv2.putText(frame, tag, (x1 + 3, ty - 4),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, text_color, 1, cv2.LINE_AA)

    saved_path = None
    if detections:
        summary = ", ".join(f"{d['label']}({int(d['conf']*100)}%)" for d in detections)
        prefix = "[ALERT!!]" if alert_level == "danger" else "[DETECT]"
        print(f"{prefix} {summary}")
        saved_path = save_local_capture(frame, detections, alert_level)
        if saved_path:
            print(f"  [SAVED] Offline capture -> {os.path.relpath(saved_path, BASE_DIR)}")

    # Choose JPEG quality based on network mode & detection priority
    if detections:
        q = JPEG_QUALITY_DETECTION if forest_mode else JPEG_QUALITY_NORMAL
    else:
        q = JPEG_QUALITY_HEARTBEAT if forest_mode else JPEG_QUALITY_NORMAL

    success, encoded = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, q])
    if not success:
        return None, [], "none"

    jpeg_out = encoded.tobytes()

    if notifier is not None:
        notifier.notify_if_needed(detections, alert_level, jpeg_out, saved_path)

    meta_list = [
        {"label": d["label"], "category": d["category"], "confidence": round(d["conf"], 2)}
        for d in detections
    ]
    return jpeg_out, meta_list, alert_level


def post_payload(relay_url, payload, timeout=5):
    """Send payload to relay server and update adaptive forest network state."""
    global consecutive_net_failures, auto_forest_active
    try:
        resp = requests.post(relay_url, json=payload, timeout=timeout)
        if resp.status_code == 200:
            with state_lock:
                consecutive_net_failures = 0
            return True, resp.status_code
        return False, resp.status_code
    except requests.exceptions.RequestException:
        with state_lock:
            consecutive_net_failures += 1
            if consecutive_net_failures >= AUTO_FOREST_AFTER_FAILS and not auto_forest_active:
                auto_forest_active = True
                print("[NET] Weak/offline network detected -> Auto-enabling Forest Low-Bandwidth & Retry Queue")
        return False, None


def upload_frame_async(jpeg_bytes, frame_num, relay_url, detections, alert_level, forest_mode):
    """Background upload worker with offline retry queue for detections."""
    b64_string = base64.b64encode(jpeg_bytes).decode('utf-8')
    payload = {
        "image": b64_string,
        "detections": detections,
        "alertLevel": alert_level,
        "capturedAt": datetime.now().isoformat(timespec="seconds"),
        "mode": "forest-low-bw" if forest_mode else "normal"
    }

    ok, status_code = post_payload(relay_url, payload, timeout=5)
    size_kb = len(jpeg_bytes) / 1024

    if ok:
        tag = f" | {alert_level.upper()}" if detections else ""
        print(f"  [✓] Frame #{frame_num:04d} uploaded | {size_kb:.1f} KB{tag}")
        # Flush up to 2 queued offline detections when network recovers
        flushed = 0
        while retry_queue and flushed < 2:
            queued_payload = retry_queue[0]
            q_ok, _ = post_payload(relay_url, queued_payload, timeout=4)
            if q_ok:
                retry_queue.popleft()
                flushed += 1
                print(f"  [↻] Flushed queued offline sighting ({len(retry_queue)} remaining)")
            else:
                break
    else:
        if detections:
            retry_queue.append(payload)
            print(f"  [QUEUE] Network unavailable — buffered detection locally (queued: {len(retry_queue)}/{MAX_RETRY_QUEUE})")
        else:
            reason = f"HTTP {status_code}" if status_code else "network unreachable"
            print(f"  [✗] Frame #{frame_num:04d} skipped ({reason})")


def main():
    global upload_thread, frames_skipped

    parser = argparse.ArgumentParser(description="ESP32-CAM USB-to-TTL Forest Wildlife & Human Publisher")
    parser.add_argument("port", nargs="?", default=None,
                        help="Serial COM port (e.g. COM19). Auto-detects if omitted.")
    parser.add_argument("--relay", type=str, default=None, help="Target relay URL")
    parser.add_argument("--forest", "--low-bandwidth", action="store_true", dest="forest",
                        help="Force low-bandwidth forest mode (heartbeat + detection bursts)")
    parser.add_argument("--conf", type=float, default=DEFAULT_CONF,
                        help=f"AI detection confidence threshold (default: {DEFAULT_CONF})")
    args = parser.parse_args()

    port = select_serial_port(args.port)
    relay_url = detect_relay_url(args.relay)
    notifier = AlertNotifier()
    alerts_status = "ENABLED (Email/WhatsApp)" if notifier.is_any_channel_enabled() else "DISABLED (edit alerts_config.json)"

    print("=" * 64)
    print("  ESP32-CAM Forest Surveillance Publisher (USB-to-TTL Only)")
    print(f"  Port:        {port} @ {BAUD_RATE} baud")
    print(f"  Relay:       {relay_url}")
    print(f"  Output:      {OUTPUT_WIDTH}x{OUTPUT_HEIGHT}")
    print(f"  AI Mode:     100% OFFLINE (Humans + Wild/Forest Animals)")
    print(f"  Forest Mode: {'FORCED ON' if args.forest else 'AUTO-ADAPTIVE'}")
    print(f"  Alerts:      {alerts_status}")
    print(f"  Captures:    {CAPTURES_DIR}")
    print("=" * 64)

    yolo_model, target_indices, face_cascade = load_detector()

    print(f"\n[INFO] Waiting for serial port {port}...")
    frame_num = 0
    consecutive_errors = 0
    last_heartbeat_upload = 0.0
    ser = None

    try:
        while True:
            if ser is None or not ser.is_open:
                active_port = select_serial_port(args.port)
                try:
                    ser = serial.Serial(active_port, BAUD_RATE, timeout=2)
                    print(f"[INFO] Serial port {active_port} opened. Waiting for ESP32-CAM frames...\n")
                    consecutive_errors = 0
                except serial.SerialException as e:
                    print(f"[WAIT] Waiting for USB-to-TTL ESP32-CAM on {active_port} ({e})... retrying in 3s")
                    time.sleep(3)
                    continue

            try:
                ser.reset_input_buffer()
                find_sync_header(ser)
                jpeg_data = read_frame_payload(ser)
            except serial.SerialException as e:
                print(f"\n[WARN] Serial connection lost ({e}). Reconnecting...")
                try:
                    ser.close()
                except Exception:
                    pass
                ser = None
                time.sleep(2)
                continue

            if jpeg_data is None:
                consecutive_errors += 1
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    print("[WARN] Too many consecutive errors, resetting serial...")
                    try:
                        ser.reset_input_buffer()
                    except serial.SerialException:
                        pass
                    consecutive_errors = 0
                continue

            consecutive_errors = 0
            forest_mode = args.forest or auto_forest_active

            processed, detections, alert_level = process_frame(
                jpeg_data, yolo_model, target_indices, face_cascade, args.conf, forest_mode, notifier=notifier
            )
            if processed is None:
                continue

            frame_num += 1

            # In forest / low-bandwidth mode, throttle empty frames to save bandwidth
            if forest_mode and not detections:
                if time.time() - last_heartbeat_upload < HEARTBEAT_INTERVAL_SEC:
                    continue

            if upload_thread is not None and upload_thread.is_alive():
                frames_skipped += 1
                if not forest_mode:
                    print(f"  [SKIP] Frame #{frame_num:04d} dropped "
                          f"(upload busy, total skipped: {frames_skipped})")
                continue

            last_heartbeat_upload = time.time()
            upload_thread = threading.Thread(
                target=upload_frame_async,
                args=(processed, frame_num, relay_url, detections, alert_level, forest_mode),
                daemon=True
            )
            upload_thread.start()

    except KeyboardInterrupt:
        print("\n\n[INFO] Stopped by user.")
        print(f"  Total frames processed: {frame_num}")
        print(f"  Total frames skipped:   {frames_skipped}")
        print(f"  Pending queued alerts:  {len(retry_queue)}")
    finally:
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass
        print("[INFO] Serial port closed.")


if __name__ == "__main__":
    main()
