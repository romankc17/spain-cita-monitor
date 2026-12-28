import threading
import unittest
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from notification_bridge import fetch_webhook_sms_code, make_server, take_sms_code, write_sms_code


class NotificationBridgeTest(unittest.TestCase):
    def setUp(self):
        self.mailer = Mock(return_value=True)
        self.server = make_server("a" * 32, port=0, send_mail=self.mailer)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.session = requests.Session()
        self.session.trust_env = False
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.headers = {"Origin": "chrome-extension://" + "a" * 32,
                        "X-ICP-Extension": "a" * 32}

    def tearDown(self):
        self.session.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def authorized_headers(self):
        token = self.session.get(self.url + "/health", headers=self.headers).json()["token"]
        return {**self.headers, "Authorization": f"Bearer {token}"}

    def test_rejects_unrelated_websites_and_missing_credentials(self):
        self.assertEqual(self.session.get(self.url + "/health").status_code, 403)
        hostile = {**self.headers, "Origin": "https://example.com"}
        self.assertEqual(self.session.get(self.url + "/health", headers=hostile).status_code, 403)
        self.assertEqual(self.session.post(self.url + "/alert", headers=self.headers,
                                           json={"kind": "slots"}).status_code, 403)
        self.mailer.assert_not_called()

    def test_rejects_attention_email_even_from_an_older_extension(self):
        response = self.session.post(self.url + "/alert", headers=self.authorized_headers(),
                                     json={"kind": "attention"})
        self.assertEqual(response.status_code, 400)
        self.mailer.assert_not_called()

    def test_delivers_an_explicit_test_and_suppresses_duplicates(self):
        headers = self.authorized_headers()
        first = self.session.post(self.url + "/alert", headers=headers, json={"kind": "test"})
        self.assertTrue(first.json()["sent"])
        self.assertEqual(self.mailer.call_args.kwargs["subject"], "Spain TIE monitor: test alert")
        second = self.session.post(self.url + "/alert", headers=headers, json={"kind": "test"})
        self.assertFalse(second.json()["sent"])
        self.assertEqual(self.mailer.call_count, 1)

    def test_does_not_accept_applicant_details_or_arbitrary_messages(self):
        response = self.session.post(self.url + "/alert", headers=self.authorized_headers(),
                                     json={"kind": "slots", "nie": "PRIVATE"})
        self.assertEqual(response.status_code, 400)
        self.mailer.assert_not_called()

    def test_mail_failures_are_visible_and_can_be_retried(self):
        headers = self.authorized_headers()
        self.mailer.return_value = False
        failed = self.session.post(self.url + "/alert", headers=headers, json={"kind": "slots"})
        self.assertEqual(failed.status_code, 502)
        self.mailer.return_value = True
        retried = self.session.post(self.url + "/alert", headers=headers, json={"kind": "slots"})
        self.assertTrue(retried.json()["sent"])

    def test_applicant_access_is_disabled_by_default(self):
        response = self.session.get(self.url + "/applicant", headers=self.authorized_headers())
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.session.get(self.url + "/health", headers=self.headers).json()["applicantEnabled"])

    def test_applicant_requires_token_and_returns_only_barcelona_form_fields(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "applicants.json"
            path.write_text(json.dumps([{"province_code": 8, "nie": "X0000000T", "name": "TEST",
                                        "nationality": "NEPAL", "birth_year": 2000}]))
            self.server.applicant_file = path
            self.assertEqual(self.session.get(self.url + "/applicant", headers=self.headers).status_code, 403)
            headers = self.authorized_headers()
            hostile = {**headers, "Origin": "https://example.com"}
            self.assertEqual(self.session.get(self.url + "/applicant", headers=hostile).status_code, 403)
            response = self.session.get(self.url + "/applicant", headers=headers)
            self.assertEqual(response.json(), {"nie": "X0000000T", "name": "TEST", "nationality": "NEPAL",
                                               "birth_year": "2000"})
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            path.write_text("{}")
            self.assertEqual(self.session.get(self.url + "/applicant", headers=headers).status_code, 503)
    def test_rotation_skips_paused_clients_and_duplicate_provinces(self):
        with tempfile.TemporaryDirectory() as folder:
            self.server.applicant_file = Path(folder) / 'applicants.json'
            rows = [dict(nie=f'X000000{i}T', name=f'TEST {i}', nationality='NEPAL',
                         birth_year=1990, province_code=8, enabled=i != 1) for i in range(3)]
            self.server.applicant_file.write_text(json.dumps([*rows, {**rows[0], 'province_code': 28}]))
            headers = self.authorized_headers()
            for i in (0, 2, 0, 2):
                response = self.session.get(self.url + '/applicant', headers=headers)
                self.assertEqual(response.json()['nie'], rows[i]['nie'])
                self.assertTrue(response.json()['rotate'])
                self.assertFalse(self.session.get(self.url + '/menu-reuse', headers=headers).json()['allowed'])
            self.server.applicant_file.write_text(json.dumps([rows[2]]))
            self.assertTrue(self.session.get(self.url + '/menu-reuse', headers=headers).json()['allowed'])

    def test_reply_ignores_a_browser_disconnect(self):
        from notification_bridge import AlertHandler
        for error in (BrokenPipeError, ConnectionResetError):
            handler = AlertHandler.__new__(AlertHandler)
            handler.wfile = Mock(side_effect=error)
            handler.send_response = Mock()
            handler.send_header = Mock()
            handler.end_headers = Mock()
            handler.server = SimpleNamespace(allowed_origin="chrome-extension://test")
            handler.reply(200, {"received": True})


class SmsCodeTest(unittest.TestCase):
    def test_sms_code_is_consumed_once_and_expires(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'sms-code.json'
            write_sms_code(path, ' 482913 ', now=1000)
            self.assertEqual(take_sms_code(path, now=1100), '482913')
            self.assertIsNone(take_sms_code(path, now=1100))
            write_sms_code(path, '482914', now=1000)
            self.assertIsNone(take_sms_code(path, now=2000))
            self.assertFalse(path.exists())

    def test_invalid_sms_codes_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'sms-code.json'
            for code in ('', '12', 'too-long-code-123', 'abc def', None):
                with self.subTest(code=code):
                    with self.assertRaises(ValueError):
                        write_sms_code(path, code)

    def test_webhook_extracts_code_and_deletes_used_message(self):
        response = Mock(ok=True)
        response.json.return_value = {'data': [
            {'uuid': 'message-1', 'text_content': 'Su codigo es CODIGO 482913, DE CITA PREVIA'},
        ]}
        with patch('notification_bridge.requests.get', return_value=response) as get, \
                patch('notification_bridge.requests.delete') as delete:
            self.assertEqual(fetch_webhook_sms_code('webhook-token-1234'), '482913')
        get.assert_called_once()
        delete.assert_called_once()
        self.assertIn('message-1', delete.call_args.args[0])
        self.assertIsNone(fetch_webhook_sms_code('bad token'))


if __name__ == "__main__":
    unittest.main()
