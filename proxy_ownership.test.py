import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cita_monitor import ProxySession
from proxy_ownership import ProxyInUse, ProxyOwnership
from proxy_monitor import BrowserSession, Controller


class OwnershipTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.locks = patch('proxy_ownership.LOCKS', self.root / 'locks')
        self.commands = patch('proxy_ownership.subprocess.check_output', return_value='')
        self.locks.start()
        self.commands.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.locks.stop)
        self.addCleanup(self.commands.stop)

    def owner(self, credential='first', port=10001):
        owner = ProxyOwnership(f'http://{credential}:secret@proxy.example:{port}', self.root / credential / 'profile')
        self.addCleanup(owner.release)
        return owner

    def test_same_endpoint_cannot_open_in_another_runtime_or_with_other_credentials(self):
        first, second = self.owner(), self.owner('second')
        first.acquire()
        with self.assertRaises(ProxyInUse):
            second.acquire()
        first.release()
        second.acquire()

    def test_floppydata_sessions_have_independent_ownership_but_duplicates_do_not(self):
        first = ProxyOwnership('http://first:secret@geo.g-w.info:10080', self.root / 'first/profile')
        second = ProxyOwnership('http://second:secret@geo.g-w.info:10080', self.root / 'second/profile')
        duplicate = ProxyOwnership(first.proxy, self.root / 'duplicate/profile')
        self.addCleanup(first.release)
        self.addCleanup(second.release)
        self.addCleanup(duplicate.release)
        first.acquire()
        second.acquire()
        self.assertIsNotNone(second.handle)
        with self.assertRaises(ProxyInUse):
            duplicate.acquire()

    def test_session_proxy_hosts_have_independent_ownership(self):
        for host in ('geo.g-w.info', 'pr.oxylabs.io', 'proxy.soax.com'):
            with self.subTest(host=host):
                first = ProxyOwnership(f'http://first:secret@{host}:10080', self.root / host / 'first/profile')
                second = ProxyOwnership(f'http://second:secret@{host}:10080', self.root / host / 'second/profile')
                duplicate = ProxyOwnership(first.proxy, self.root / host / 'duplicate/profile')
                self.addCleanup(first.release)
                self.addCleanup(second.release)
                self.addCleanup(duplicate.release)
                first.acquire()
                second.acquire()
                self.assertIsNotNone(second.handle)
                with self.assertRaises(ProxyInUse):
                    duplicate.acquire()

    def test_distinct_endpoints_can_prepare_in_parallel(self):
        first, second = self.owner(), self.owner(port=10002)
        first.acquire()
        second.acquire()
        self.assertIsNotNone(second.handle)

    def test_surviving_browser_blocks_reuse_after_runner_lock_is_released(self):
        first, second = self.owner(), self.owner('second')
        first.acquire()
        first.release()
        with patch('proxy_ownership.subprocess.check_output', return_value=f'Chrome --user-data-dir={first.profile}\n'):
            with self.assertRaises(ProxyInUse):
                second.acquire()

    def test_legacy_manual_browser_is_detected_without_ownership_file(self):
        import hashlib
        owner = self.owner()
        digest = hashlib.sha256(owner.proxy.encode()).hexdigest()[:12]
        command = f'Chrome --user-data-dir={self.root}/manual-old/{digest}/profile --no-first-run\n'
        with patch('proxy_ownership.subprocess.check_output', return_value=command):
            with self.assertRaises(ProxyInUse):
                owner.acquire()

    def test_legacy_selenium_browsers_block_the_same_proxy(self):
        import hashlib
        owner = self.owner()
        digest = hashlib.sha256(owner.proxy.encode()).hexdigest()[:12]
        for variant in ('', '-headless'):
            with self.subTest(variant=variant):
                command = f'Chrome --user-data-dir={self.root}/.chrome-profile{variant}-{digest} --no-first-run\n'
                with patch('proxy_ownership.subprocess.check_output', return_value=command):
                    with self.assertRaises(ProxyInUse):
                        owner.acquire()

    def test_legacy_browser_for_other_proxy_does_not_block_launch(self):
        owner = self.owner()
        command = f'Chrome --user-data-dir={self.root}/.chrome-profile-000000000000 --no-first-run\n'
        with patch('proxy_ownership.subprocess.check_output', return_value=command):
            owner.acquire()
        self.assertIsNotNone(owner.handle)

    def test_exact_profile_blocks_launch_without_saved_ownership(self):
        owner = self.owner()
        command = f'Chrome --user-data-dir={owner.profile} --no-first-run\n'
        with patch('proxy_ownership.subprocess.check_output', return_value=command):
            with self.assertRaises(ProxyInUse):
                owner.acquire()

    def test_shared_browser_excludes_only_its_own_pid_on_proxy_change(self):
        owner = self.owner()
        command = f'Chrome --user-data-dir={owner.profile} --no-first-run\n'
        with patch('proxy_ownership.subprocess.check_output', return_value='  123 ' + command):
            owner.acquire(current_browser_pid=123)
            owner.release()
            with self.assertRaises(ProxyInUse):
                owner.acquire(current_browser_pid=456)

    def test_surviving_browser_with_custom_profile_blocks_reuse(self):
        first = ProxyOwnership('http://first:secret@proxy.example:10001', self.root / 'custom profile')
        first.acquire()
        first.release()
        replacement = self.owner('second')
        command = f'Chrome --user-data-dir={first.profile} --no-first-run\n'
        with patch('proxy_ownership.subprocess.check_output', return_value=command):
            with self.assertRaises(ProxyInUse):
                replacement.acquire()

    def test_process_inspection_failure_does_not_allow_a_browser_launch(self):
        owner = self.owner()
        with patch('proxy_ownership.subprocess.check_output', side_effect=subprocess.CalledProcessError(1, 'ps')):
            with self.assertRaises(subprocess.CalledProcessError):
                owner.acquire()
        self.assertIsNone(owner.handle)

    def test_browser_start_failure_releases_ownership(self):
        controller = Controller(self.root)
        session = BrowserSession('http://first:secret@proxy.example:10001', Path('/browser'), self.root, 300, controller)
        with patch.object(session, 'start_owned_browser', side_effect=RuntimeError('launch failed')):
            with self.assertRaises(RuntimeError):
                session.start()
        replacement = self.owner('second')
        replacement.acquire()

    def test_browser_is_terminated_before_another_owner_can_acquire(self):
        controller = Controller(self.root)
        session = BrowserSession('http://first:secret@proxy.example:10001', Path('/browser'), self.root, 300, controller)
        session.ownership.acquire()
        self.addCleanup(session.ownership.release)
        session.process = Mock()
        replacement = self.owner('second')
        def while_closing(**_kwargs):
            with self.assertRaises(ProxyInUse):
                replacement.acquire()
        session.process.wait.side_effect = while_closing
        session.close()
        replacement.acquire()

    def legacy_session(self):
        session = ProxySession('http://legacy:secret@proxy.example:10001', self.root / 'session.json',
                               profile=self.root / 'legacy' / 'profile')
        self.addCleanup(session.close)
        return session

    def test_modern_browser_blocks_legacy_browser_launch(self):
        owner = self.owner()
        owner.acquire()
        session = self.legacy_session()
        with patch('cita_monitor.launch_chrome') as launch, patch('cita_monitor.log'):
            self.assertFalse(session.recapture('https://example.com'))
        launch.assert_not_called()

    def test_legacy_browser_owns_endpoint_until_shutdown(self):
        session = self.legacy_session()
        process = Mock()
        process.poll.return_value = None
        with patch('cita_monitor.launch_chrome', return_value=process), \
                patch('cita_monitor.launched_debug_port', return_value=1234), \
                patch('cita_monitor.attach_chrome'), patch('cita_monitor.notify'), \
                patch('cita_monitor.time.sleep'), patch('cita_monitor.log'), \
                patch('cita_monitor.capture_snapshot', return_value={'user_agent': 'test', 'cookies': []}):
            self.assertTrue(session.recapture('https://example.com'))
        replacement = self.owner('second')
        with self.assertRaises(ProxyInUse):
            replacement.acquire()
        def while_closing(**_kwargs):
            with self.assertRaises(ProxyInUse):
                replacement.acquire()
        process.wait.side_effect = while_closing
        session.close()
        replacement.acquire()

    def test_failed_legacy_launch_releases_endpoint(self):
        session = self.legacy_session()
        with patch('cita_monitor.launch_chrome', side_effect=RuntimeError('launch failed')), \
                patch('cita_monitor.log'):
            self.assertFalse(session.recapture('https://example.com'))
        self.owner('second').acquire()

    def test_preserved_legacy_result_keeps_endpoint_until_window_exits(self):
        session = self.legacy_session()
        session.ownership.acquire()
        session.available = True
        process = session.process = Mock()
        process.poll.return_value = None
        session.close()
        replacement = self.owner('second')
        with self.assertRaises(ProxyInUse):
            replacement.acquire()
        process.terminate.assert_not_called()
        process.poll.return_value = 0
        session.close()
        replacement.acquire()


if __name__ == '__main__':
    unittest.main()
