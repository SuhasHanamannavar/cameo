"""
ESP32-CAM Serial Publisher — Zero-Latency Edition
==================================================
Reads raw JPEG frames from an ESP32-CAM over a USB-to-TTL serial converter,
performs local face detection using OpenCV Haar Cascades, draws green
bounding boxes, and uploads processed frames to the relay server.

CRITICAL ANTI-LATENCY MEASURES:
  1. Serial Buffer Purging: ser.reset_input_buffer() at the start
     of every loop iteration discards stale backed-up data so we
     only ever process the NEWEST live frame.
  2. Asynchronous Non-Blocking Uploads: HTTP POST runs in a
     background thread so the serial reading loop never blocks
     waiting for a 200ms+ network round-trip.
  3. Frame Skipping: If the previous upload thread is still active,
     we skip the current frame entirely to prevent backlog.

Protocol:
  [0xAA 0xBB] [4-byte LE size] [JPEG payload of `size` bytes]

Usage:
  python publisher.py              # Auto-detects TTL converter COM port (or uses COM9)
  python publisher.py COM3         # Use a specific COM port
  python publisher.py --relay http://localhost:3001/upload
"""

import sys
import struct
import base64
import argparse
import threading

import cv2
import numpy as np
import requests
import serial
import serial.tools.list_ports

# ═══════════════════════════════════════════════════════════════
# ▸ CONFIGURATION — Update these if needed
# ═══════════════════════════════════════════════════════════════
DEFAULT_LOCAL_RELAY = "http://localhost:3001/upload"
DEFAULT_CLOUD_RELAY = "https://image-esp32-cam.onrender.com/upload"

SERIAL_PORT = "COM9"
BAUD_RATE = 115200

# Output resolution for face detection and upload
OUTPUT_WIDTH = 480
OUTPUT_HEIGHT = 360

# JPEG encoding quality (0-100, lower = smaller file, faster upload)
JPEG_QUALITY = 70

# Face detection parameters
FACE_SCALE_FACTOR = 1.1
FACE_MIN_NEIGHBORS = 5
FACE_MIN_SIZE = (30, 30)

# Sync header bytes
SYNC_BYTE_1 = 0xAA
SYNC_BYTE_2 = 0xBB

# Frame size sanity bounds (bytes)
MIN_FRAME_SIZE = 1024       # 1 KB
MAX_FRAME_SIZE = 512000     # 500 KB

# Maximum consecutive errors before serial reset
MAX_CONSECUTIVE_ERRORS = 20
# ═══════════════════════════════════════════════════════════════

upload_thread = None
frames_skipped = 0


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

    # Prefer common USB-to-TTL chips (CP210x, CH340, FTDI, Prolific)
    for p in ports:
        desc = (p.description or "").upper()
        if any(tag in desc for tag in ("CP210", "SILICON", "CH340", "FTDI", "UART", "USB")):
            print(f"[INFO] Auto-detected TTL converter: {p.device} ({p.description})")
            return p.device

    print(f"[INFO] Auto-selected serial port: {ports[0].device} ({ports[0].description})")
    return ports[0].device


def load_face_cascade():
    """Load the Haar Cascade classifier for frontal face detection."""
    cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
    cascade = cv2.CascadeClassifier(cascade_path)
    if cascade.empty():
        print("[ERROR] Failed to load Haar Cascade from:", cascade_path)
        sys.exit(1)
    print(f"[INFO] Haar Cascade loaded: {cascade_path}")
    return cascade


def find_sync_header(ser):
    """
    Scan incoming serial bytes until we find the sync header 0xAA 0xBB.
    Returns True when found. Blocks until sync is detected.
    """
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
    """
    After sync header is found, read the 4-byte size field
    and then the JPEG payload.
    Returns raw JPEG bytes, or None on failure.
    """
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


def process_frame(jpeg_bytes, face_cascade):
    """
    Decode JPEG, resize, run face detection, draw bounding boxes,
    re-encode to compressed JPEG.
    Returns processed JPEG bytes, or None on failure.
    """
    np_arr = np.frombuffer(jpeg_bytes, dtype=np.uint8)
    frame = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)

    if frame is None:
        print("[WARN] Failed to decode JPEG frame")
        return None

    frame = cv2.resize(frame, (OUTPUT_WIDTH, OUTPUT_HEIGHT),
                       interpolation=cv2.INTER_LINEAR)

    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    gray = cv2.equalizeHist(gray)

    faces = face_cascade.detectMultiScale(
        gray,
        scaleFactor=FACE_SCALE_FACTOR,
        minNeighbors=FACE_MIN_NEIGHBORS,
        minSize=FACE_MIN_SIZE
    )

    for (x, y, w, h) in faces:
        cv2.rectangle(frame, (x, y), (x + w, y + h), (0, 255, 0), 2)
        cv2.putText(frame, "FACE", (x, y - 8),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 0), 1)

    if len(faces) > 0:
        print(f"[DETECT] {len(faces)} face(s) detected")

    encode_params = [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY]
    success, encoded = cv2.imencode('.jpg', frame, encode_params)
    if not success:
        print("[WARN] Failed to re-encode JPEG")
        return None

    return encoded.tobytes()


def upload_frame_async(jpeg_bytes, frame_num, relay_url):
    """
    Background upload function — runs in a separate thread.
    Base64-encodes the processed JPEG and POSTs to the relay server.
    """
    b64_string = base64.b64encode(jpeg_bytes).decode('utf-8')
    payload = {"image": b64_string}

    try:
        resp = requests.post(relay_url, json=payload, timeout=5)
        size_kb = len(jpeg_bytes) / 1024
        if resp.status_code == 200:
            print(f"  [✓] Frame #{frame_num:04d} uploaded | {size_kb:.1f} KB")
        else:
            print(f"  [✗] Frame #{frame_num:04d} upload returned {resp.status_code}")
    except requests.exceptions.RequestException as e:
        print(f"  [✗] Frame #{frame_num:04d} upload failed: {e}")


def main():
    global upload_thread, frames_skipped

    parser = argparse.ArgumentParser(description="ESP32-CAM USB-to-TTL Serial Publisher")
    parser.add_argument("port", nargs="?", default=None,
                        help="Serial COM port (e.g. COM3). Auto-detects if omitted.")
    parser.add_argument("--relay", type=str, default=None, help="Target relay URL")
    args = parser.parse_args()

    port = select_serial_port(args.port)
    relay_url = detect_relay_url(args.relay)

    print("=" * 60)
    print("  ESP32-CAM Serial Publisher (USB-to-TTL Only)")
    print(f"  Port:      {port} @ {BAUD_RATE} baud")
    print(f"  Relay:     {relay_url}")
    print(f"  Output:    {OUTPUT_WIDTH}x{OUTPUT_HEIGHT} @ Q{JPEG_QUALITY}")
    print(f"  Uploads:   ASYNC (non-blocking threads)")
    print(f"  Buffer:    PURGED every iteration")
    print("=" * 60)

    face_cascade = load_face_cascade()

    print(f"\n[INFO] Opening serial port {port}...")
    try:
        ser = serial.Serial(port, BAUD_RATE, timeout=2)
    except serial.SerialException as e:
        print(f"[FATAL] Cannot open {port}: {e}")
        available = list(serial.tools.list_ports.comports())
        if available:
            print("\n[INFO] Available COM ports detected:")
            for p in available:
                print(f"  - {p.device}: {p.description}")
        else:
            print("\n[INFO] No active COM ports found.")
            print("       Ensure your USB-to-TTL converter is plugged in and its driver (e.g. CP210x) is installed.")
        sys.exit(1)

    print("[INFO] Serial port opened. Waiting for ESP32-CAM frames...\n")

    frame_num = 0
    consecutive_errors = 0

    try:
        while True:
            ser.reset_input_buffer()
            find_sync_header(ser)

            jpeg_data = read_frame_payload(ser)
            if jpeg_data is None:
                consecutive_errors += 1
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    print("[WARN] Too many consecutive errors, resetting serial...")
                    ser.reset_input_buffer()
                    consecutive_errors = 0
                continue

            consecutive_errors = 0

            processed = process_frame(jpeg_data, face_cascade)
            if processed is None:
                continue

            frame_num += 1

            if upload_thread is not None and upload_thread.is_alive():
                frames_skipped += 1
                print(f"  [SKIP] Frame #{frame_num:04d} dropped "
                      f"(upload busy, total skipped: {frames_skipped})")
                continue

            upload_thread = threading.Thread(
                target=upload_frame_async,
                args=(processed, frame_num, relay_url),
                daemon=True
            )
            upload_thread.start()

    except KeyboardInterrupt:
        print("\n\n[INFO] Stopped by user.")
        print(f"  Total frames processed: {frame_num}")
        print(f"  Total frames skipped:   {frames_skipped}")
    finally:
        ser.close()
        print("[INFO] Serial port closed.")


if __name__ == "__main__":
    main()
