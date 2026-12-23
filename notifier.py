"""
ESP32-CAM Alert Notifier — Email (with Screenshot) & WhatsApp
=============================================================
Sends instant alerts with the captured JPEG screenshot whenever a human
(Man/Woman/Person) or configured wildlife category is detected.

Features:
  - Email via SMTP (Gmail App Password or custom SMTP) with .jpg attachment
  - Optional WhatsApp via Twilio or CallMeBot
  - Per-category cooldown (default 30s) to prevent inbox spam
  - Non-blocking background thread delivery (never stalls ESP32-CAM serial)
  - Offline retry queue (buffers alerts when forest network drops)

Setup:
  1. Fill in alerts_config.json (see alerts_config.example.json)
  2. Test with: python notifier.py --test
"""

import os
import json
import time
import smtplib
import argparse
import threading
from collections import deque
from datetime import datetime
from email.message import EmailMessage

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG_PATH = os.path.join(BASE_DIR, "alerts_config.json")


class AlertNotifier:
    """Thread-safe Email + WhatsApp screenshot notifier with offline retry queue."""

    def __init__(self, config_path=DEFAULT_CONFIG_PATH):
        self.config_path = config_path
        self.config = self._load_config()
        self.lock = threading.Lock()
        self.last_alert_by_cat = {}
        self.pending_queue = deque(maxlen=20)
        self._flushing = False

    def _load_config(self):
        cfg = {
            "alert_categories": ["person", "danger"],
            "cooldown_seconds": 30,
            "email": {
                "enabled": False,
                "smtp_host": "smtp.gmail.com",
                "smtp_port": 465,
                "sender_email": "",
                "app_password": "",
                "recipient_email": ""
            },
            "whatsapp": {
                "enabled": False,
                "provider": "callmebot",
                "phone": "",
                "apikey": "",
                "twilio_account_sid": "",
                "twilio_auth_token": "",
                "twilio_from": "whatsapp:+14155238886",
                "twilio_to": ""
            }
        }

        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    user_cfg = json.load(f)
                for key in ("alert_categories", "cooldown_seconds"):
                    if key in user_cfg:
                        cfg[key] = user_cfg[key]
                for section in ("email", "whatsapp"):
                    if isinstance(user_cfg.get(section), dict):
                        cfg[section].update(user_cfg[section])
            except Exception as e:
                print(f"[WARN] Failed to parse {self.config_path}: {e}")

        # Environment variable overrides
        if os.environ.get("ALERT_EMAIL_TO"):
            cfg["email"]["recipient_email"] = os.environ["ALERT_EMAIL_TO"]
        if os.environ.get("ALERT_EMAIL_FROM"):
            cfg["email"]["sender_email"] = os.environ["ALERT_EMAIL_FROM"]
        if os.environ.get("ALERT_EMAIL_PASS"):
            cfg["email"]["app_password"] = os.environ["ALERT_EMAIL_PASS"]
            cfg["email"]["enabled"] = True

        return cfg

    def is_any_channel_enabled(self):
        email_ok = (
            self.config["email"].get("enabled")
            and self.config["email"].get("sender_email")
            and self.config["email"].get("app_password")
            and self.config["email"].get("recipient_email")
        )
        wa = self.config["whatsapp"]
        wa_ok = False
        if wa.get("enabled"):
            if wa.get("provider") == "callmebot" and wa.get("phone") and wa.get("apikey"):
                wa_ok = True
            elif wa.get("provider") == "twilio" and wa.get("twilio_account_sid") and wa.get("twilio_auth_token") and wa.get("twilio_to"):
                wa_ok = True
        return bool(email_ok or wa_ok)

    def should_notify(self, detections):
        """Return matching detections if an enabled alert category passed its cooldown."""
        if not detections or not self.is_any_channel_enabled():
            return []

        target_cats = set(self.config.get("alert_categories", ["person"]))
        cooldown = float(self.config.get("cooldown_seconds", 30))
        now = time.time()

        matching = [d for d in detections if d.get("category") in target_cats]
        if not matching:
            return []

        # Check cooldown per matched category
        with self.lock:
            triggered_cats = set()
            for d in matching:
                cat = d.get("category", "person")
                last_t = self.last_alert_by_cat.get(cat, 0.0)
                if now - last_t >= cooldown:
                    triggered_cats.add(cat)

            if not triggered_cats:
                return []

            for cat in triggered_cats:
                self.last_alert_by_cat[cat] = now

        return [d for d in matching if d.get("category") in triggered_cats]

    def _build_message(self, detections, alert_level, timestamp_str, saved_path=None):
        labels_str = ", ".join(
            f"{d['label']} ({int(d.get('conf', d.get('confidence', 0)) * 100)}%)"
            for d in detections
        )
        has_person = any(d.get("category") == "person" for d in detections)
        prefix = "HUMAN DETECTED" if has_person else "WILDLIFE ALERT"
        if alert_level == "danger":
            prefix = "DANGER WILDLIFE ALERT"

        subject = f"[ESP32-CAM {prefix}] {labels_str}"
        body = (
            f"ESP32-CAM Surveillance Alert\n"
            f"----------------------------\n"
            f"Event:      {prefix}\n"
            f"Detected:   {labels_str}\n"
            f"Time:       {timestamp_str}\n"
            f"Saved File: {saved_path or 'Attached JPEG'}\n"
        )
        return subject, body

    def _send_email(self, subject, body, jpeg_bytes, filename):
        ecfg = self.config["email"]
        if not (ecfg.get("enabled") and ecfg.get("sender_email") and ecfg.get("app_password") and ecfg.get("recipient_email")):
            return True  # Not enabled -> skip without failing

        recipients = [r.strip() for r in ecfg["recipient_email"].split(",") if r.strip()]
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = ecfg["sender_email"]
        msg["To"] = ", ".join(recipients)
        msg.set_content(body)
        msg.add_attachment(
            jpeg_bytes,
            maintype="image",
            subtype="jpeg",
            filename=filename
        )

        host = ecfg.get("smtp_host", "smtp.gmail.com")
        port = int(ecfg.get("smtp_port", 465))

        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=10) as server:
                server.login(ecfg["sender_email"], ecfg["app_password"])
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=10) as server:
                server.starttls()
                server.login(ecfg["sender_email"], ecfg["app_password"])
                server.send_message(msg)

        print(f"  [EMAIL ✓] Sent screenshot alert to {', '.join(recipients)}")
        return True

    def _send_whatsapp(self, subject, body):
        wa = self.config["whatsapp"]
        if not wa.get("enabled"):
            return True

        text = f"{subject}\n{body}"
        provider = wa.get("provider", "callmebot").lower()

        if provider == "callmebot":
            phone = wa.get("phone", "").strip()
            apikey = wa.get("apikey", "").strip()
            if not (phone and apikey):
                return True
            r = requests.get(
                "https://api.callmebot.com/whatsapp.php",
                params={"phone": phone, "text": text, "apikey": apikey},
                timeout=10
            )
            r.raise_for_status()
            print(f"  [WHATSAPP ✓] Sent alert to {phone} (CallMeBot)")
            return True

        if provider == "twilio":
            sid = wa.get("twilio_account_sid", "").strip()
            token = wa.get("twilio_auth_token", "").strip()
            from_num = wa.get("twilio_from", "").strip()
            to_num = wa.get("twilio_to", "").strip()
            if not (sid and token and from_num and to_num):
                return True
            r = requests.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                auth=(sid, token),
                data={"From": from_num, "To": to_num, "Body": text},
                timeout=10
            )
            r.raise_for_status()
            print(f"  [WHATSAPP ✓] Sent alert to {to_num} (Twilio)")
            return True

        return True

    def _deliver_item(self, item):
        try:
            self._send_email(item["subject"], item["body"], item["jpeg_bytes"], item["filename"])
            self._send_whatsapp(item["subject"], item["body"])
            return True
        except Exception as e:
            print(f"  [ALERT QUEUED] Delivery failed ({e}); will retry when network recovers.")
            return False

    def _worker(self, item):
        ok = self._deliver_item(item)
        if not ok:
            with self.lock:
                self.pending_queue.append(item)
            return
        self.flush_pending()

    def flush_pending(self):
        """Attempt to deliver queued offline alerts when network recovers."""
        with self.lock:
            if self._flushing or not self.pending_queue:
                return
            self._flushing = True

        try:
            while True:
                with self.lock:
                    if not self.pending_queue:
                        break
                    item = self.pending_queue[0]
                if self._deliver_item(item):
                    with self.lock:
                        if self.pending_queue and self.pending_queue[0] is item:
                            self.pending_queue.popleft()
                else:
                    break
        finally:
            with self.lock:
                self._flushing = False

    def notify_if_needed(self, detections, alert_level, jpeg_bytes, saved_path=None):
        """Check rules/cooldown and dispatch async screenshot alert if triggered."""
        triggered = self.should_notify(detections)
        if not triggered:
            # Even if no new alert, flush pending queue opportunistically
            if self.pending_queue:
                threading.Thread(target=self.flush_pending, daemon=True).start()
            return False

        now = datetime.now()
        ts_str = now.strftime("%Y-%m-%d %H:%M:%S")
        filename = os.path.basename(saved_path) if saved_path else f"alert_{now.strftime('%H-%M-%S')}.jpg"
        subject, body = self._build_message(triggered, alert_level, ts_str, saved_path)

        item = {
            "subject": subject,
            "body": body,
            "jpeg_bytes": jpeg_bytes,
            "filename": filename
        }
        threading.Thread(target=self._worker, args=(item,), daemon=True).start()
        return True


def run_test():
    """Send a test screenshot alert using current alerts_config.json."""
    import cv2
    import numpy as np

    notifier = AlertNotifier()
    if not notifier.is_any_channel_enabled():
        print("[ERROR] No Email or WhatsApp channel is enabled in alerts_config.json yet.")
        print(f"        Edit: {DEFAULT_CONFIG_PATH}")
        return 1

    img = np.zeros((360, 480, 3), dtype=np.uint8)
    cv2.rectangle(img, (150, 70), (330, 310), (0, 255, 0), 2)
    cv2.putText(img, "PERSON TEST 99%", (155, 62), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 255, 0), 2)
    cv2.putText(img, "ESP32-CAM ALERT TEST", (95, 340), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)
    _, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])

    item = {
        "subject": "[ESP32-CAM TEST] Human Detection Screenshot Alert",
        "body": "Test alert from ESP32-CAM Forest Surveillance System.\nIf you received this with the attached JPEG, alerts are working!",
        "jpeg_bytes": buf.tobytes(),
        "filename": "test_person_alert.jpg"
    }
    ok = notifier._deliver_item(item)
    return 0 if ok else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="ESP32-CAM Alert Notifier")
    parser.add_argument("--test", action="store_true", help="Send a test alert using alerts_config.json")
    args = parser.parse_args()
    if args.test:
        raise SystemExit(run_test())
    print(f"Config path: {DEFAULT_CONFIG_PATH}")
    n = AlertNotifier()
    print("Alert channels enabled:", n.is_any_channel_enabled())
