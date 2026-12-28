import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from http_flow import HttpFlowError
from http_flow_probe import run_probe, selected_proxy
from monitor_settings import set_proxy_disabled
from proxy_monitor import Controller


TAG = 'isp.decodo.com:10002'
PROXY = 'http://private-user:private-password@isp.decodo.com:10002'


class Clock:
    def __init__(self):
        self.now = 1000.0

    def sleep(self, seconds):
        self.now += seconds


class ProbeLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.runtime = Path(self.temporary.name)
        self.clock = Clock()
        self.events = []
        self.prepare_times = []
        self.check_times = []
        self.constructor_sessions = []
        self.prepare_error = None
        self.close_error = None
        self.outcomes = ['no_slots', 'no_slots']
        self.cookies = []
        self.session = SimpleNamespace(cookies=self.cookies)
        self.control = Mock()
        self.control.owned_pid.side_effect = [123, None]
        self.control.act.side_effect = lambda action: self.events.append(action) or action
        self.ownership = SimpleNamespace(handle=None)

        def acquire():
            self.ownership.handle = object()
            self.events.append('lease-acquire')

        def release():
            self.ownership.handle = None
            self.events.append('lease-release')

        self.ownership.acquire = acquire
        self.ownership.release = release
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for target, value in [
                ('http_flow_probe.MonitorControl', self.control),
                ('http_flow_probe.ProxyOwnership', self.ownership),
                ('http_flow_probe.load_proxies', [PROXY]),
                ('http_flow_probe.saved_applicant', {'nie': 'private-id', 'name': 'private-name', 'nationality': 'NEPAL'})]:
            self.stack.enter_context(patch(target, return_value=value))
        self.stack.enter_context(patch('http_flow_probe.HttpFlow', side_effect=self.make_flow))
        self.stack.enter_context(patch('http_flow_probe.time.time', side_effect=lambda: self.clock.now))
        self.stack.enter_context(patch('http_flow_probe.time.monotonic', side_effect=lambda: self.clock.now))
        self.stack.enter_context(patch('http_flow_probe.time.sleep', side_effect=self.clock.sleep))
        self.seed()

    def seed(self, **changes):
        status = {'checks': 8, 'kind': 'checking', 'running': True, 'lastCheck': 100000,
                  'lastAttemptAt': 100000, 'province': 'Madrid', **changes}
        Controller(self.runtime).report(TAG, status)

    def make_flow(self, proxy, province, verify=True, session=None):
        self.assertIsNotNone(self.ownership.handle)
        self.constructor_sessions.append(session)
        flow = SimpleNamespace(session=session or self.session)

        def prepare(applicant, on_phase=None):
            self.prepare_times.append(self.clock.now)
            self.events.append('prepare')
            on_phase('province')
            if self.prepare_error:
                raise self.prepare_error
            return {'outcome': 'ready', 'phase': 'menu'}

        def check():
            self.assertIsNotNone(self.ownership.handle)
            self.check_times.append(self.clock.now)
            self.events.append('check')
            return ({'outcome': self.outcomes.pop(0), 'httpStatus': 200},
                    SimpleNamespace(content=b'<html>private possible-slot content</html>'))

        flow.prepare = prepare
        flow.check = check
        def close():
            self.events.append('http-close')
            if self.close_error:
                raise self.close_error

        flow.close = close
        return flow

    def status(self):
        return Controller(self.runtime).saved_statuses[TAG]

    def test_cold_rejection_does_not_consume_final_grant_and_preserves_failure_cooldown(self):
        self.prepare_error = HttpFlowError('province', 'blocked', 'access_rejected', {'httpStatus': 200})
        result = run_probe(self.runtime)
        self.assertEqual((result['outcome'], result['availabilityRequestAttempted']), ('blocked', False))
        self.assertEqual(self.check_times, [])
        self.assertEqual((self.status()['checks'], self.status()['lastAttemptAt']), (8, 100000))
        self.assertGreaterEqual(self.status()['retryAt'], 1300000)
        self.assertEqual(self.events[-3:], ['http-close', 'lease-release', 'start'])

    def test_two_cycles_refresh_forms_under_one_lease_and_keep_the_same_cookie_jar(self):
        result = run_probe(self.runtime, cycles=2)
        self.assertEqual(result['outcome'], 'no_slots')
        self.assertEqual(len(result['trials']), 2)
        self.assertGreaterEqual(self.check_times[1] - self.check_times[0], 300)
        self.assertEqual(self.constructor_sessions, [None, self.session])
        self.assertEqual(self.events.count('lease-acquire'), 1)
        self.assertEqual((self.status()['checks'], self.status()['lastCheck']), (8, 100000))

    def test_recorded_retry_cooldown_prevents_any_early_http_preparation(self):
        self.seed(retryAt=1100000)
        run_probe(self.runtime)
        self.assertGreaterEqual(self.prepare_times[0], 1100)

    def test_global_final_gap_remains_in_effect(self):
        Controller(self.runtime).report('other.example:10003', {'checks': 1, 'kind': 'checking',
            'lastAttemptAt': 990000, 'running': True})
        run_probe(self.runtime)
        self.assertGreaterEqual(self.check_times[0], 1020)

    def test_unclassified_result_stops_additional_cycles_and_backs_off(self):
        self.outcomes = ['attention', 'no_slots']
        result = run_probe(self.runtime, cycles=2)
        self.assertEqual(len(result['trials']), 1)
        self.assertGreaterEqual(self.status()['retryAt'], 1300000)

    def test_possible_slot_is_private_and_prevents_pool_restart(self):
        self.outcomes = ['possible_slots']
        self.cookies.append(SimpleNamespace(name='private-cookie', value='private-value'))
        result = run_probe(self.runtime)
        self.assertEqual(result['outcome'], 'possible_slots')
        self.assertNotIn('start', self.events)
        self.assertEqual(Controller(self.runtime).found_proxy, TAG)
        stored = self.runtime / 'http-flow-possible-slot' / 'session.json'
        self.assertEqual(stored.stat().st_mode & 0o777, 0o600)
        self.assertIn('private-cookie', stored.read_text())
        self.assertNotIn('private-cookie', (self.runtime / 'http-flow-trial.json').read_text())
        self.assertEqual(json.loads((self.runtime / 'health.json').read_text())['possibleSlotProxy'], TAG)

    def test_interrupt_closes_http_before_releasing_lease_and_resumes_pool(self):
        self.prepare_error = KeyboardInterrupt()
        result = run_probe(self.runtime)
        self.assertEqual(result['outcome'], 'interrupted')
        self.assertEqual(self.events[-3:], ['http-close', 'lease-release', 'start'])

    def test_timeout_while_waiting_does_not_send_any_http_request(self):
        self.seed(retryAt=2000000)
        result = run_probe(self.runtime, timeout=10)
        self.assertEqual(result['errorCategory'], 'TimeoutError')
        self.assertEqual(self.prepare_times, [])

    def test_tls_verification_cannot_be_disabled_even_for_a_diagnostic(self):
        with self.assertRaises(ValueError):
            run_probe(self.runtime, verify=False)
        self.control.act.assert_not_called()

    def test_http_close_failure_still_releases_endpoint_lease_without_resuming_pool(self):
        self.close_error = RuntimeError('close failed')
        with self.assertRaisesRegex(RuntimeError, 'close failed'):
            run_probe(self.runtime)
        self.assertEqual(self.events[-2:], ['http-close', 'lease-release'])
        self.assertIsNone(self.ownership.handle)
        self.assertNotIn('start', self.events)


class ProxySelectionTest(unittest.TestCase):
    def test_explicit_endpoint_does_not_silently_enable_a_disabled_proxy(self):
        with tempfile.TemporaryDirectory() as directory, patch('http_flow_probe.load_proxies', return_value=[PROXY]):
            runtime = Path(directory)
            set_proxy_disabled(runtime, TAG, True)
            with self.assertRaisesRegex(ValueError, 'disabled'):
                selected_proxy(runtime, {}, TAG)

    def test_ambiguous_endpoints_are_rejected_without_exposing_credentials(self):
        with tempfile.TemporaryDirectory() as directory, patch('http_flow_probe.load_proxies', return_value=[PROXY, PROXY]):
            with self.assertRaises(ValueError) as captured:
                selected_proxy(Path(directory), {}, TAG)
            self.assertNotIn('private', str(captured.exception))


if __name__ == '__main__':
    unittest.main()
