"""Local ICP alerts and explicitly enabled access to the saved Barcelona applicant."""

import argparse
import json
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cita_monitor import send_slot_email


ALERTS = {
    "slots": ("Possible Spain TIE appointment available",
              "A possible appointment appeared in your monitored ICP tab. Open Chrome now. Nothing has been booked."),
    "attention": ("Spain TIE monitor needs attention",
                  "Monitoring paused because the ICP session or tab needs attention. Open Chrome and check the monitor popup."),
    "test": ("Spain TIE monitor: test alert",
             "This is a test of your appointment monitor. No appointment was detected or booked."),
}


def applicant_for_form(roster):
    if not isinstance(roster, list):
        raise ValueError('Invalid applicant roster.')
    applicant = next((a for a in roster if isinstance(a, dict) and a.get("province_code") == 8), None)
    if not applicant:
        raise ValueError('The Barcelona applicant is missing.')
    data = {key: applicant.get(key) for key in ("nie", "name", "nationality")}
    if not all(isinstance(v, str) and v.strip() for v in data.values()) or not re.fullmatch(
            r"[XYZ][0-9]{7}[A-Z]", data["nie"]):
        raise ValueError('The Barcelona applicant is incomplete or invalid.')
    year = applicant.get("birth_year")
    if type(year) in {str, int} and re.fullmatch(r"[0-9]{4}", str(year)):
        data["birth_year"] = str(year)
    return data


class AlertHandler(BaseHTTPRequestHandler):
    def log_message(self, format_string, *args):
        # Do not log request headers, URLs or authentication tokens.
        return

    def authorized_origin(self):
        origin = self.headers.get("Origin")
        return (origin is None or origin == self.server.allowed_origin) and \
            self.headers.get("X-ICP-Extension") == self.server.extension_id

    def reply(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", self.server.allowed_origin)
        self.send_header("Vary", "Origin")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_OPTIONS(self):
        if self.headers.get("Origin") != self.server.allowed_origin:
            self.reply(403, {"error": "Origin rejected"})
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", self.server.allowed_origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-ICP-Extension")
        self.end_headers()

    def do_GET(self):
        if self.path == "/applicant":
            if not self.authorized_origin() or not (self.server.applicant_file or self.server.applicant) or not secrets.compare_digest(
                    self.headers.get("Authorization", ""), f"Bearer {self.server.token}"):
                self.reply(403, {"error": "Applicant access is disabled or unauthorized"})
                return
            try:
                data = self.server.applicant
                if data is None:
                    data = applicant_for_form(json.loads(self.server.applicant_file.read_text()))
            except (OSError, ValueError, TypeError):
                self.reply(503, {"error": "Saved Barcelona applicant is unavailable"})
                return
            self.reply(200, data)
            return
        if self.path != "/health" or not self.authorized_origin():
            self.reply(403, {"error": "Request rejected"})
            return
        self.reply(200, {"ready": True, "token": self.server.token,
                         "applicantEnabled": bool(self.server.applicant_file or self.server.applicant)})

    def do_POST(self):
        if self.path != "/alert" or not self.authorized_origin() or not secrets.compare_digest(
                self.headers.get("Authorization", ""), f"Bearer {self.server.token}"):
            self.reply(403, {"error": "Request rejected"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 128:
                raise ValueError
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict) or set(data) != {"kind"} or data["kind"] not in ALERTS:
                raise ValueError
        except (ValueError, TypeError):
            self.reply(400, {"error": "Invalid alert"})
            return
        kind = data["kind"]
        with self.server.delivery_lock:
            if time.monotonic() - self.server.last_sent.get(kind, -float("inf")) < 60:
                self.reply(200, {"sent": False, "reason": "Duplicate suppressed"})
                return
            subject, body = ALERTS[kind]
            try:
                sent = self.server.send_mail(body, subject=subject)
            except Exception:
                sent = False
            if sent:
                self.server.last_sent[kind] = time.monotonic()
            self.reply(200 if sent else 502, {"sent": bool(sent)})


def make_server(extension_id, port=8765, send_mail=send_slot_email, applicant_file=None, *, applicant=None):
    if not re.fullmatch("[a-p]{32}", extension_id):
        raise ValueError("Expected the 32-letter Chrome extension ID")
    server = ThreadingHTTPServer(("127.0.0.1", port), AlertHandler)
    server.extension_id = extension_id
    server.allowed_origin = f"chrome-extension://{extension_id}"
    server.token = secrets.token_urlsafe(32)
    server.delivery_lock = threading.Lock()
    server.last_sent = {}
    server.send_mail = send_mail
    server.applicant_file = Path(applicant_file) if applicant_file else None
    server.applicant = applicant
    return server


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extension-id", required=True)
    parser.add_argument("--allow-applicant", action="store_true",
                        help="Allow this extension to read the saved Barcelona applicant for official ICP forms")
    args = parser.parse_args()
    with make_server(args.extension_id, applicant_file=Path(__file__).with_name("applicants.json")
                     if args.allow_applicant else None) as server:
        print("ICP email bridge listening on 127.0.0.1:8765; only the configured extension is allowed.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
