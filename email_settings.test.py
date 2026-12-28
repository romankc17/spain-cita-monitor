import json
import smtplib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cita_monitor


class FakeStore:
    def __init__(self, document=None):
        self.document = document

    def read(self, name):
        self.assert_name(name)
        return self.document

    def seed(self, name, data):
        self.assert_name(name)
        if self.document is None:
            self.document = data
        return self.document

    def mutate(self, name, change):
        self.assert_name(name)
        self.document = change(self.document, None)
        return self.document

    @staticmethod
    def assert_name(name):
        assert name == 'email', name


class SharedEmailSettingsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'smtp.json'
        patcher = patch.object(cita_monitor, 'SMTP_CONFIG_PATH', self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def shared(self, store):
        patcher = patch.object(cita_monitor, '_shared_email_store', return_value=store)
        patcher.start()
        self.addCleanup(patcher.stop)
        return store

    def test_unconfigured_defaults_without_local_or_shared_settings(self):
        self.shared(FakeStore())
        settings = cita_monitor.load_email_settings()
        self.assertEqual(settings, {'sender': '', 'recipient': '', 'host': 'smtp.gmail.com',
                                    'port': 587, 'hasPassword': False, 'configured': False})

    def test_existing_local_file_is_uploaded_to_firestore(self):
        config = {'host': 'smtp.gmail.com', 'port': 587, 'username': 'sender@gmail.com',
                  'password': 'abcdefghijklmnop', 'recipient': 'dest@example.com'}
        self.path.write_text(json.dumps(config))
        store = self.shared(FakeStore())
        self.assertTrue(cita_monitor.load_email_settings()['configured'])
        self.assertEqual(store.document, config)

    def test_save_writes_firestore_and_keeps_password_when_blank(self):
        store = self.shared(FakeStore())
        saved = cita_monitor.save_email_settings('sender@gmail.com', 'abcdefghijklmnop', 'dest@example.com')
        self.assertTrue(saved['configured'] and saved['hasPassword'])
        self.assertEqual(store.document['recipient'], 'dest@example.com')
        self.assertTrue(self.path.exists())
        saved = cita_monitor.save_email_settings('sender@gmail.com', '', 'other@example.com')
        self.assertEqual(saved['recipient'], 'other@example.com')
        self.assertEqual(store.document['password'], 'abcdefghijklmnop')
        self.assertEqual(store.document['recipient'], 'other@example.com')

    def test_send_uses_firestore_settings_without_local_file(self):
        config = {'host': 'smtp.example.com', 'port': 587, 'username': 'sender@example.com',
                  'password': 'test-secret', 'recipient': 'dest@example.com'}
        self.shared(FakeStore(config))
        with patch.object(smtplib, 'SMTP') as smtp:
            self.assertTrue(cita_monitor.send_slot_email('Possible slot'))
        smtp.assert_called_once_with('smtp.example.com', 587, timeout=30)
        self.assertFalse(self.path.exists())


if __name__ == '__main__':
    unittest.main()
