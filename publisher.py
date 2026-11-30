"""
ESP32-CAM Publisher — Adaptive Zero-Latency Edition
==================================================
Reads frames from:
  1. ESP32-CAM over USB Serial (binary 0xAA 0xBB protocol)
  2. ESP32-CAM over WiFi (HTTP MJPEG/Snapshot stream)
  3. Laptop Integrated Webcam (Zero-hardware fallback for instant testing)

Performs local face detection using OpenCV Haar Cascades,
draws tactical green bounding boxes, and uploads processed frames
to the relay server asynchronously.

Usage:
  python publisher.py                      # Auto-detects serial; falls back to webcam
  python publisher.py --webcam             # Force laptop webcam
  python publisher.py COM3                 # Use specific serial port
  python publisher.py http://192.168.1.50  # Use ESP32-CAM WiFi stream
  python publisher.py --relay http://localhost:3001/upload
"""

import sys
import time
import base64
import struct
import argparse
import threading

import cv2
import numpy as np
import requests
import serial
import serial.tools.list_ports

# ═══════════════════════════════════════════════════════════════
# ▸ CONFIGURATION DEFAULTS
# ═══════════════════════════════════════════════════════════════
DEFAULT_LOCAL_RELAY = "http://localhost:3001/upload"
DEFAULT_CLOUD_RELAY = "https://image-esp32-cam.onrender.com/upload"

DEFAULT_PORT = "COM9"
BAUD_RATE = 115200

OUTPUT_WIDTH = 480
OUTPUT_HEIGHT = 360
JPEG_QUALITY = 70

FACE_SCALE_FACTOR = 1.1
FACE_MIN_NEIGHBORS = 5
FACE_MIN_SIZE = (30, 30)

SYNC_BYTE_1 = 0xAA
SYNC_BYTE_2 = 0xBB
MIN_FRAME_SIZE = 1024
MAX_FRAME_SIZE = 512000
MAX_CONSECUTIVE_ERRORS = 20
# ═══════════════════════════════════════════════════════════════

upload_thread = None
frames_skipped = 0


def detect_relay_url(specified_url=None):
    """Determine whether to use local or cloud relay server."""
    if specified_url:
        return specified_url

    # Check if local relay server is running
    try:
        r = requests.get("http://localhost:3001/health", timeout=0.8)
        if r.status_code == 200:
            print("[INFO] Detected active local relay server on http://localhost:3001")
            return DEFAULT_LOCAL_RELAY
    except Exception:
        pass

    return DEFAULT_CLOUD_RELAY


def load_face_cascade():
    """Load the Haar Cascade classifier for frontal face detection."""
    cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
    cascade = cv2.CascadeClassifier(cascade_path)
    if cascade.empty():
        print(f"[ERROR] Failed to load Haar Cascade from: {cascade_path}")
        sys.exit(1)
    print(f"[INFO] Haar Cascade loaded: {cascade_path}")
    return cascade


def process_frame(frame, face_cascade):
    """
    Process BGR image: resize, detect faces, draw bounding boxes, encode JPEG.
    """
    if frame is None:
        return None

    # Resize
    frame_resized = cv2.resize(frame, (OUTPUT_WIDTH, OUTPUT_HEIGHT), interpolation=cv2.INTER_LINEAR)

    # Face detection
    gray = cv2.cvtColor(frame_resized, cv2.COLOR_BGR2GRAY)
    gray = cv2.equalizeHist(gray)

    faces = face_cascade.detectMultiScale(
        gray,
        scaleFactor=FACE_SCALE_FACTOR,
        minNeighbors=FACE_MIN_NEIGHBORS,
        minSize=FACE_MIN_SIZE
    )

    for (x, y, w, h) in faces:
        cv2.rectangle(frame_resized, (x, y), (x + w, y + h), (0, 255, 0), 2)
        cv2.putText(frame_resized, "FACE", (x, y - 8),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 0), 1)

    if len(faces) > 0:
        print(f"[DETECT] {len(faces)} face(s) detected")

    encode_params = [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY]
    success, encoded = cv2.imencode('.jpg', frame_resized, encode_params)
    if not success:
        return None

    return encoded.tobytes()


def upload_frame_async(jpeg_bytes, frame_num, relay_url):
    """Async background worker for frame upload."""
    b64_string = base64.b64encode(jpeg_bytes).decode('utf-8')
    payload = {"image": b64_string}

    try:
        resp = requests.post(relay_url, json=payload, timeout=4)
        size_kb = len(jpeg_bytes) / 1024
        if resp.status_code == 200:
            print(f"  [✓] Frame #{frame_num:04d} uploaded | {size_kb:.1f} KB")
        else:
            print(f"  [✗] Frame #{frame_num:04d} upload returned HTTP {resp.status_code}")
    except requests.exceptions.RequestException as e:
        print(f"  [✗] Frame #{frame_num:04d} upload failed: {e}")


def dispatch_upload(processed_jpeg, frame_num, relay_url):
    """Dispatch upload thread if previous upload finished, else drop frame."""
    global upload_thread, frames_skipped
    if upload_thread is not None and upload_thread.is_alive():
        frames_skipped += 1
        print(f"  [SKIP] Frame #{frame_num:04d} dropped (upload in flight, total skipped: {frames_skipped})")
        return False

    upload_thread = threading.Thread(
        target=upload_frame_async,
        args=(processed_jpeg, frame_num, relay_url),
        daemon=True
    )
    upload_thread.start()
    return True


# ─── SERIAL STREAM READER ──────────────────────────────────────
def run_serial_stream(port, relay_url, face_cascade):
    """Read binary frames from ESP32-CAM via USB serial."""
    print(f"\n[INFO] Opening serial port {port} @ {BAUD_RATE} baud...")
    ser = serial.Serial(port, BAUD_RATE, timeout=2)
    print(f"[INFO] Serial port {port} opened. Waiting for frames...\n")

    frame_num = 0
    consecutive_errors = 0

    try:
        while True:
            ser.reset_input_buffer()

            # Find sync 0xAA 0xBB
            while True:
                b1 = ser.read(1)
                if len(b1) == 0:
                    continue
                if b1[0] == SYNC_BYTE_1:
                    b2 = ser.read(1)
                    if len(b2) > 0 and b2[0] == SYNC_BYTE_2:
                        break

            # Read 4-byte size
            size_bytes = ser.read(4)
            if len(size_bytes) < 4:
                continue
            frame_size = struct.unpack('<I', size_bytes)[0]
            if frame_size < MIN_FRAME_SIZE or frame_size > MAX_FRAME_SIZE:
                continue

            # Read JPEG data
            jpeg_data = bytearray()
            remaining = frame_size
            while remaining > 0:
                chunk = ser.read(min(remaining, 4096))
                if len(chunk) == 0:
                    break
                jpeg_data.extend(chunk)
                remaining -= len(chunk)

            if len(jpeg_data) != frame_size:
                consecutive_errors += 1
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    ser.reset_input_buffer()
                    consecutive_errors = 0
                continue

            consecutive_errors = 0
            np_arr = np.frombuffer(bytes(jpeg_data), dtype=np.uint8)
            frame = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)

            processed = process_frame(frame, face_cascade)
            if processed is not None:
                frame_num += 1
                dispatch_upload(processed, frame_num, relay_url)

    finally:
        ser.close()
        print("\n[INFO] Serial port closed.")


# ─── OPENCV CAPTURE STREAM READER (WEBCAM / WIFI) ─────────────
def run_opencv_stream(source, relay_url, face_cascade, is_webcam=True):
    """Read frames from OpenCV VideoCapture (webcam or WiFi MJPEG)."""
    desc = "Laptop Integrated Webcam" if is_webcam else f"WiFi Stream ({source})"
    print(f"\n[INFO] Opening {desc}...")

    cap = cv2.VideoCapture(source)
    if not cap.isOpened():
        print(f"[ERROR] Could not open {desc}")
        return False

    print(f"[INFO] {desc} active. Streaming live frames...\n")
    frame_num = 0

    try:
        while True:
            ret, frame = cap.read()
            if not ret or frame is None:
                time.sleep(0.05)
                continue

            processed = process_frame(frame, face_cascade)
            if processed is not None:
                frame_num += 1
                dispatch_upload(processed, frame_num, relay_url)

            # Limit capture rate ~15 FPS
            time.sleep(0.06)

    finally:
        cap.release()
        print(f"\n[INFO] {desc} released.")


def main():
    parser = argparse.ArgumentParser(description="ESP32-CAM Zero-Latency Adaptive Publisher")
    parser.add_argument("source", nargs="?", default=None,
                        help="COM port (e.g. COM3), WiFi URL, or 'webcam'")
    parser.add_argument("--webcam", action="store_true", help="Force laptop webcam mode")
    parser.add_argument("--wifi", type=str, default=None, help="ESP32-CAM WiFi stream URL")
    parser.add_argument("--relay", type=str, default=None, help="Target relay URL")
    args = parser.parse_args()

    relay_url = detect_relay_url(args.relay)

    print("=" * 60)
    print("  ESP32-CAM Surveillance Publisher (Adaptive Edition)")
    print(f"  Relay:    {relay_url}")
    print(f"  Output:   {OUTPUT_WIDTH}x{OUTPUT_HEIGHT} @ Q{JPEG_QUALITY}")
    print("=" * 60)

    face_cascade = load_face_cascade()

    # Determine mode
    raw_source = args.source or ""
    force_webcam = args.webcam or raw_source.lower() in ("webcam", "camera", "cam")
    wifi_url = args.wifi or (raw_source if raw_source.startswith("http") else None)

    if force_webcam:
        run_opencv_stream(0, relay_url, face_cascade, is_webcam=True)
        return

    if wifi_url:
        run_opencv_stream(wifi_url, relay_url, face_cascade, is_webcam=False)
        return

    # Serial mode candidate
    target_port = raw_source if raw_source.upper().startswith("COM") else None

    # Check available ports
    ports = list(serial.tools.list_ports.comports())

    if target_port:
        selected_port = target_port
    elif ports:
        selected_port = ports[0].device
        print(f"[INFO] Auto-selected detected port: {selected_port}")
    else:
        selected_port = None

    if selected_port:
        try:
            run_serial_stream(selected_port, relay_url, face_cascade)
            return
        except serial.SerialException as e:
            print(f"\n[WARN] Serial error on {selected_port}: {e}")
            print("[INFO] Automatically falling back to Laptop Webcam...")

    # Fallback to Webcam
    print("\n" + "-" * 60)
    print("[FALLBACK] No working USB serial port detected.")
    print("Starting Laptop Integrated Webcam as live video source...")
    print("-" * 60)
    run_opencv_stream(0, relay_url, face_cascade, is_webcam=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[INFO] Stopped by user.")
