"""Local ICP alerts and explicitly enabled access to saved clients."""

import argparse
import json
import os
import re
import secrets
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

from cita_monitor import send_slot_email
from monitor_paths import ROOT
from client_roster import ClientRoster, enabled_clients


ALERTS = {
    "slots": ("Possible Spain TIE appointment available",
              "A possible appointment appeared in your monitored ICP tab. Open Chrome now. Nothing has been booked."),
    "test": ("Spain TIE monitor: test alert",
             "This is a test of your appointment monitor. No appointment was detected or booked."),
}


SMS_CODE_FORMAT = re.compile(r'[A-Za-z0-9]{4,12}')
SMS_CODE_TEXT = re.compile(r'(?:CODIGO|C[OÓ]DIGO)\s*[:#]?\s*([A-Za-z0-9]{4,12})(?![A-Za-z0-9])', re.I)


def write_sms_code(path, code, *, now=None):
    code = code.strip() if isinstance(code, str) else ''
    if not SMS_CODE_FORMAT.fullmatch(code):
        raise ValueError('Enter the SMS verification code.')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix='.sms-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            json.dump({'code': code, 'receivedAt': time.time() if now is None else now}, stream)
            stream.write('\n')
        Path(temporary).chmod(0o600)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return code


def take_sms_code(path, *, now=None, max_age=900):
    path = Path(path)
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return None
    code = data.get('code') if isinstance(data, dict) else None
    received = data.get('receivedAt') if isinstance(data, dict) else None
    if (not isinstance(code, str) or not SMS_CODE_FORMAT.fullmatch(code)
            or type(received) not in {int, float}):
        path.unlink(missing_ok=True)
        return None
    age = (time.time() if now is None else now) - received
    if not 0 <= age <= max_age:
        path.unlink(missing_ok=True)
        return None
    path.unlink(missing_ok=True)
    return code


def fetch_webhook_sms_code(token, *, timeout=4):
    if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9-]{8,128}', token):
        return None
    try:
        response = requests.get(
            f'https://webhook.site/token/{token}/requests', params={'page': 1, 'sorting': 'newest'},
            timeout=timeout)
        if not response.ok:
            return None
        messages = response.json().get('data')
        if not isinstance(messages, list):
            return None
        for message in messages[:10]:
            if not isinstance(message, dict):
                continue
            content = message.get('text_content') or ''
            match = SMS_CODE_TEXT.search(content) if isinstance(content, str) else None
            if not match:
                continue
            message_id = message.get('uuid')
            if isinstance(message_id, str) and message_id:
                try:
                    requests.delete(f'https://webhook.site/token/{token}/request/{message_id}', timeout=timeout)
                except requests.RequestException:
                    pass
            return match.group(1)
    except (ValueError, OSError, requests.RequestException):
        return None
    return None


def applicant_for_form(roster):
    active = enabled_clients(roster)
    if not active:
        raise ValueError('Add an enabled client before checking slots.')
    return active[0]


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
        if self.path == "/sms-code":
            if not self.authorized_origin() or not secrets.compare_digest(
                    self.headers.get("Authorization", ""), f"Bearer {self.server.token}"):
                self.reply(403, {"error": "SMS access is unauthorized"})
                return
            code = None
            try:
                path = getattr(self.server, "sms_path", None)
                if path:
                    code = take_sms_code(path)
            except (OSError, ValueError, TypeError):
                code = None
            if not code:
                token = os.environ.get("SMS_WEBHOOK_TOKEN", "").strip()
                if token:
                    code = fetch_webhook_sms_code(token)
            self.reply(200, {"code": code})
            return
        if self.path in ("/applicant", "/menu-reuse"):
            if not self.authorized_origin() or not (self.server.applicant_file or self.server.applicant or self.server.client_roster) or not secrets.compare_digest(
                    self.headers.get("Authorization", ""), f"Bearer {self.server.token}"):
                self.reply(403, {"error": "Applicant access is disabled or unauthorized"})
                return
            try:
                data = self.server.applicant
                roster = self.server.client_roster
                if roster is None and self.server.applicant_file:
                    roster = ClientRoster(self.server.applicant_file)
                if self.path == "/menu-reuse":
                    self.reply(200, {"allowed": bool(roster and roster.can_reuse(self.server.current_applicant))})
                    return
                if roster is not None:
                    data, rotating = roster.next_form()
                    self.server.current_applicant = data
                    if rotating:
                        data = {**data, 'rotate': True}
            except (OSError, ValueError, TypeError):
                self.reply(503, {"error": "Saved client is unavailable"})
                return
            self.reply(200, data)
            return
        if self.path != "/health" or not self.authorized_origin():
            self.reply(403, {"error": "Request rejected"})
            return
        self.reply(200, {"ready": True, "token": self.server.token,
                         "applicantEnabled": bool(self.server.applicant_file or self.server.applicant or self.server.client_roster)})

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


def make_server(extension_id, port=8765, send_mail=send_slot_email, applicant_file=None, *, applicant=None, sms_path=None):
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
    server.client_roster = None
    server.current_applicant = None
    server.sms_path = Path(sms_path) if sms_path else None
    return server


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extension-id", required=True)
    parser.add_argument("--allow-applicant", action="store_true",
                        help="Allow this extension to read saved clients for official ICP forms")
    args = parser.parse_args()
    with make_server(args.extension_id, applicant_file=ROOT / "applicants.json"
                     if args.allow_applicant else None) as server:
        print("ICP email bridge listening on 127.0.0.1:8765; only the configured extension is allowed.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
