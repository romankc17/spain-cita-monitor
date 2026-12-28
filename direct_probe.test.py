import io
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from direct_probe import (CaptureHandler, DiagnosticController, choose_proxy, install_probe, record_outcome,
                          preserve_possible_slot, preserve_return_page, reprepare_http, run_probe, run_repeated_checks, stop_browser_keep_lease)
from direct_probe import wait_capture
from http_flow import HttpFlowError
from monitor_settings import set_proxy_disabled, try_manual_check
from proxy_monitor import Controller


class ProbeInstallationTest(unittest.TestCase):
    def test_timer_override_resets_only_generated_worker_startup_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            extension = Path(directory)
            source = Path(__file__).with_name('chrome-monitor') / 'worker.js'
            original = source.read_text()
            (extension / 'manifest.json').write_text(json.dumps({'permissions': []}))
            (extension / 'runner-test.js').write_text(original)
            install_probe(extension, 'runner-test.js', ignore_local_cooldown=True)
            self.assertIn('preparingAt: null, retryAt: null,', (extension / 'runner-test.js').read_text())
            self.assertEqual(source.read_text(), original)

    def test_installs_interceptor_only_in_generated_bundle_and_only_for_prepared_submit(self):
        with tempfile.TemporaryDirectory() as directory:
            extension = Path(directory)
            source_manifest = Path(__file__).with_name('chrome-monitor') / 'manifest.json'
            source_worker = source_manifest.with_name('worker.js')
            original_source = (source_manifest.read_bytes(), source_worker.read_bytes())
            (extension / 'manifest.json').write_text(json.dumps({'permissions': ['alarms', 'storage']}))
            submit = ('await chrome.tabs.sendMessage(tab.id, {type: "submit-parked-menu",\n'
                      '        trustedInput: !!(RUNNER?.sharedBrowser && chrome.debugger)}, {documentId: current.menuDocumentId})')
            (extension / 'runner-test.js').write_text(f'const prepared = {submit};\nconst legacy = {submit};')
            install_probe(extension, 'runner-test.js')
            generated = (extension / 'runner-test.js').read_text()
            self.assertIn('const prepared = await captureDirectRequest(tab, current);', generated)
            self.assertIn(f'const legacy = {submit};', generated)
            self.assertIn('Fetch.enable', generated)
            self.assertEqual(json.loads((extension / 'manifest.json').read_text())['permissions'],
                             ['alarms', 'storage', 'debugger', 'cookies'])
            self.assertEqual((source_manifest.read_bytes(), source_worker.read_bytes()), original_source)

    def test_missing_submission_hook_fails_before_a_browser_can_start(self):
        with tempfile.TemporaryDirectory() as directory:
            extension = Path(directory)
            (extension / 'manifest.json').write_text(json.dumps({'permissions': []}))
            (extension / 'runner-test.js').write_text('changed worker')
            with self.assertRaisesRegex(ValueError, 'submission hook changed'):
                install_probe(extension, 'runner-test.js')


class ProbeBrowserLeaseTest(unittest.TestCase):
    def test_waits_for_browser_exit_and_shuts_bridge_without_releasing_proxy_or_relay(self):
        events = []
        process, server = Mock(), Mock()
        process.terminate.side_effect = lambda: events.append('terminate')
        process.wait.side_effect = lambda **kwargs: events.append('exit')
        server.shutdown.side_effect = lambda: events.append('bridge-stop')
        server.server_close.side_effect = lambda: events.append('bridge-close')
        handle, relay = object(), Mock()
        session = SimpleNamespace(process=process, server=server,
                                  ownership=SimpleNamespace(handle=handle), relay=relay)
        stop_browser_keep_lease(session)
        self.assertEqual(events, ['terminate', 'exit', 'bridge-stop', 'bridge-close'])
        self.assertIsNone(session.process)
        self.assertIsNone(session.server)
        self.assertIs(session.ownership.handle, handle)
        self.assertIs(session.relay, relay)
        relay.close.assert_not_called()

    def test_kills_a_browser_that_does_not_exit_before_retaining_its_lease(self):
        process = Mock()
        process.wait.side_effect = [subprocess.TimeoutExpired('browser', 5), None]
        session = SimpleNamespace(process=process, server=None,
                                  ownership=SimpleNamespace(handle=object()), relay=Mock())
        stop_browser_keep_lease(session)
        process.kill.assert_called_once()
        self.assertEqual(process.wait.call_count, 2)
        self.assertIsNone(session.process)

    def test_lost_proxy_lease_prevents_direct_submission(self):
        session = SimpleNamespace(process=None, server=None,
                                  ownership=SimpleNamespace(handle=None), relay=Mock())
        with self.assertRaisesRegex(RuntimeError, 'ownership was lost'):
            stop_browser_keep_lease(session)


class CaptureStartupStatusTest(unittest.TestCase):
    def session(self, **status):
        event = Mock()
        event.wait.side_effect = [False, True]
        server = SimpleNamespace(probe_event=event, probe_error=False, probe_capture={'captured': True})
        controller = SimpleNamespace(saved_statuses={'proxy': {'kind': 'attention', 'running': True,
            'lastStart': 100000, 'lastPreparationAt': 90000, 'lastAttemptAt': 80000, **status}})
        return SimpleNamespace(server=server, controller=controller, tag='proxy',
                               process=Mock(poll=Mock(return_value=None)))

    def test_restored_attention_from_before_this_browser_does_not_abort_capture(self):
        session = self.session()
        with patch('direct_probe.time.monotonic', return_value=0):
            self.assertEqual(wait_capture(session, 10), {'captured': True})
        self.assertEqual(session.server.probe_event.wait.call_count, 2)

    def test_attention_after_this_browser_preparation_grant_aborts_capture(self):
        session = self.session(lastPreparationAt=100001)
        with patch('direct_probe.time.monotonic', return_value=0):
            with self.assertRaisesRegex(RuntimeError, 'preparation ended'):
                wait_capture(session, 10)

    def test_restored_possible_slot_or_stopped_status_always_aborts_capture(self):
        for status in ({'kind': 'possible_slots'}, {'running': False}):
            with self.subTest(status=status), patch('direct_probe.time.monotonic', return_value=0):
                with self.assertRaisesRegex(RuntimeError, 'preparation ended'):
                    wait_capture(self.session(**status), 10)


class CaptureAuthorizationTest(unittest.TestCase):
    def setUp(self):
        self.payload = {'province': 'Barcelona', 'request': {
            'url': 'https://icp.administracionelectronica.gob.es/icpplustieb/acCitar',
            'method': 'POST', 'headers': {'Content-Type': 'application/x-www-form-urlencoded'},
            'postData': 'token=private-test-token'}, 'cookies': []}
        self.server = SimpleNamespace(token='local-test-token', probe_tag='proxy',
            probe_controller=SimpleNamespace(saved_statuses={'proxy': {'pendingAt': 1000, 'province': 'Barcelona'}}),
            probe_capture=None, probe_error=False, probe_event=threading.Event())

    def handle(self, payload=None, token='Bearer local-test-token', origin=True):
        body = json.dumps(self.payload if payload is None else payload).encode()
        handler = CaptureHandler.__new__(CaptureHandler)
        handler.path = '/direct-probe'
        handler.headers = {'Authorization': token, 'Content-Length': str(len(body))}
        handler.rfile = io.BytesIO(body)
        handler.server = self.server
        handler.authorized_origin = Mock(return_value=origin)
        handler.reply = Mock()
        handler.do_POST()
        return handler.reply.call_args.args[0]

    def test_missing_token_cannot_export_a_request(self):
        self.assertEqual(self.handle(token=''), 403)
        self.assertIsNone(self.server.probe_capture)

    def test_wrong_extension_origin_cannot_export_a_request(self):
        self.assertEqual(self.handle(origin=False), 403)
        self.assertIsNone(self.server.probe_capture)

    def test_capture_without_a_scheduled_final_grant_is_rejected(self):
        self.server.probe_controller.saved_statuses['proxy']['pendingAt'] = None
        self.assertEqual(self.handle(), 400)
        self.assertIsNone(self.server.probe_capture)

    def test_other_destinations_cannot_be_captured_for_replay(self):
        self.payload['request']['url'] = 'https://example.com/icpplustieb/acCitar'
        self.assertEqual(self.handle(), 400)
        self.assertIsNone(self.server.probe_capture)

    def test_booking_endpoint_cannot_be_captured_for_replay(self):
        self.payload['request']['url'] = 'https://icp.administracionelectronica.gob.es/icpplustieb/acVerFormulario'
        self.assertEqual(self.handle(), 400)
        self.assertIsNone(self.server.probe_capture)

    def test_scheduled_capture_is_accepted_only_once(self):
        self.assertEqual(self.handle(), 200)
        self.assertTrue(self.server.probe_event.is_set())
        self.assertEqual(self.handle(), 409)


class ProbeSelectionAndResultTest(unittest.TestCase):
    def test_explicit_timer_override_allows_local_deadlines_but_not_disabled_endpoints(self):
        with tempfile.TemporaryDirectory() as directory, patch('direct_probe.time.time', return_value=1000):
            runtime = Path(directory)
            proxy = 'http://user:password@proxy.example:10002'
            status = {'proxy.example:10002': {'checks': 1, 'retryAt': 2000000, 'quarantineUntil': 3000000}}
            with patch('direct_probe.load_proxies', return_value=[proxy]):
                self.assertEqual(choose_proxy(runtime, status, 'proxy.example:10002', True)[1], proxy)
                with self.assertRaises(ValueError):
                    choose_proxy(runtime, status, 'proxy.example:10002')
                set_proxy_disabled(runtime, 'proxy.example:10002', True)
                with self.assertRaises(ValueError):
                    choose_proxy(runtime, status, 'proxy.example:10002', True)

    def test_timer_override_requires_explicit_proxy_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, 'explicitly selected'):
                choose_proxy(Path(directory), {}, ignore_local_cooldown=True)

    def test_selects_only_previously_successful_idle_enabled_proxies_without_cooldown(self):
        with tempfile.TemporaryDirectory() as directory, patch('direct_probe.time.time', return_value=1000):
            runtime = Path(directory)
            proxies = [f'http://user:password@proxy.example:{10000 + index}' for index in range(9)]
            statuses = {f'proxy.example:{10000 + index}': {'checks': 1, 'lastCheck': 100000 + index}
                        for index in range(9)}
            set_proxy_disabled(runtime, 'proxy.example:10001', True)
            statuses['proxy.example:10002']['retryAt'] = 1100000
            statuses['proxy.example:10003']['pendingAt'] = 900000
            statuses['proxy.example:10004']['preparingAt'] = 900000
            statuses['proxy.example:10005']['quarantineUntil'] = 1100000
            statuses['proxy.example:10006']['kind'] = 'possible_slots'
            statuses['proxy.example:10007']['checks'] = 0
            statuses['proxy.example:10008']['running'] = False
            with patch('direct_probe.load_proxies', return_value=proxies):
                self.assertEqual(choose_proxy(runtime, statuses)[0], 'proxy.example:10000')

    def test_diagnostic_result_preserves_monitor_counters_and_scheduled_attempt(self):
        with tempfile.TemporaryDirectory() as directory, patch('direct_probe.time.time', return_value=1000):
            controller = Controller(Path(directory))
            controller.report('proxy', {'kind': 'checking', 'checks': 8, 'lastCheck': 800000,
                'lastAttemptAt': 900000, 'lastStart': 850000, 'pendingAt': 900001,
                'preparingAt': None, 'running': True})
            record_outcome(controller, 'proxy', {'outcome': 'no_slots'})
            saved = Controller(Path(directory)).saved_statuses['proxy']
            self.assertEqual((saved['checks'], saved['lastCheck'], saved['lastAttemptAt']), (8, 800000, 900000))
            self.assertIsNone(saved['pendingAt'])
            self.assertEqual(saved['kind'], 'checking')

    def test_possible_slot_result_blocks_a_restarted_pool(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = Controller(Path(directory))
            controller.report('proxy', {'checks': 8, 'kind': 'checking', 'pendingAt': 900000})
            record_outcome(controller, 'proxy', {'outcome': 'possible_slots'})
            self.assertEqual(Controller(Path(directory)).found_proxy, 'proxy')

    def test_run_probe_does_not_resume_pool_after_possible_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            before = Mock(found_proxy=None, saved_statuses={})
            active = Mock(found_proxy=None, province='Barcelona', saved_statuses={})
            finished = Mock(found_proxy='proxy.example:10000')
            control = Mock()
            control.owned_pid.side_effect = [123, None]
            control.binary = Path('/mock/browser')
            session = Mock()
            response = SimpleNamespace(content=b'<html>Possible slot</html>')
            http_session = Mock(cookies=[])
            with patch('direct_probe.MonitorControl', return_value=control), \
                    patch('direct_probe.Controller', side_effect=[before, active, finished]), \
                    patch('direct_probe.choose_proxy', return_value=('proxy.example:10000', 'http://user:password@proxy.example:10000')), \
                    patch('direct_probe.ProbeSession', return_value=session), \
                    patch('direct_probe.wait_capture', return_value={'province': 'Barcelona'}), \
                    patch('direct_probe.stop_browser_keep_lease'), \
                    patch('direct_probe.direct_check', return_value=({'outcome': 'possible_slots', 'httpStatus': 200}, response, http_session)), \
                    patch('direct_probe.record_outcome'):
                result = run_probe(runtime)
            self.assertEqual(result['outcome'], 'possible_slots')
            self.assertEqual([call.args[0] for call in control.act.call_args_list], ['stop'])
            session.close.assert_called_once()
            http_session.close.assert_called_once()


class DiagnosticTimerOverrideTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.runtime = Path(self.temporary.name)
        self.tag = 'proxy.example:10002'
        self.clock = patch('direct_probe.time.time', return_value=1000)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        Controller(self.runtime).report(self.tag, {'checks': 8, 'kind': 'checking', 'running': True,
            'lastAttemptAt': 999000, 'lastPreparationAt': 999000, 'retryAt': 2000000,
            'lastCheck': 900000, 'province': 'Madrid'})
        saved = json.loads((self.runtime / 'status.json').read_text())
        saved[self.tag]['quarantineUntil'] = 3000000
        (self.runtime / 'status.json').write_text(json.dumps(saved))
        self.controller = DiagnosticController(self.runtime, self.tag)

    def park(self):
        previous = self.controller.saved_statuses[self.tag]
        self.controller.report(self.tag, {**previous, 'preparingAt': None,
            'phase': 'menu', 'warmUntil': 1600000, 'retryAt': None})

    def test_one_preparation_and_one_final_grant_keep_production_deadlines_and_real_attempt(self):
        self.assertTrue(self.controller.acquire_preparation(self.tag, 300, 5)['granted'])
        self.park()
        self.assertTrue(self.controller.acquire_turn(self.tag, 300, 30, 'Madrid')['granted'])
        record_outcome(self.controller, self.tag, {'outcome': 'no_slots'})
        self.assertFalse(self.controller.acquire_preparation(self.tag, 300, 5)['granted'])

        self.park()
        self.assertFalse(self.controller.acquire_turn(self.tag, 300, 30, 'Madrid')['granted'])
        saved = Controller(self.runtime).saved_statuses[self.tag]
        self.assertEqual((saved['retryAt'], saved['quarantineUntil'], saved['lastAttemptAt']),
                         (3000000, 3000000, 1000000))
        self.assertEqual(saved['checks'], 8)

    def test_timer_override_still_requires_a_fresh_prepared_menu(self):
        self.assertFalse(self.controller.acquire_turn(self.tag, 300, 30, 'Madrid')['granted'])
        self.controller.acquire_preparation(self.tag, 300, 5)
        self.assertFalse(self.controller.acquire_turn(self.tag, 300, 30, 'Madrid')['granted'])

    def test_timer_override_does_not_steal_a_manual_reservation(self):
        with try_manual_check(self.runtime, self.tag) as acquired:
            self.assertTrue(acquired)
            self.assertFalse(self.controller.acquire_preparation(self.tag, 300, 5)['granted'])

    def test_timer_override_does_not_override_disabled_or_possible_slot_protection(self):
        set_proxy_disabled(self.runtime, self.tag, True)
        self.assertFalse(self.controller.acquire_preparation(self.tag, 300, 5)['granted'])
        set_proxy_disabled(self.runtime, self.tag, False)
        self.controller.found_proxy = self.tag
        self.assertFalse(self.controller.acquire_preparation(self.tag, 300, 5)['granted'])

    def test_pending_countdown_reset_does_not_erase_preserved_retry_only_cooldown(self):
        saved = json.loads((self.runtime / 'status.json').read_text())
        saved[self.tag].update(quarantineUntil=0, retryAt=2000000, resetAppliedAt=0)
        (self.runtime / 'status.json').write_text(json.dumps(saved))
        (self.runtime / 'countdown-reset.json').write_text(json.dumps({
            'requestedAt': 999000, 'notBefore': 1029000}))
        controller = DiagnosticController(self.runtime, self.tag)
        controller.report(self.tag, {**saved[self.tag], 'retryAt': None})
        persisted = Controller(self.runtime).saved_statuses[self.tag]
        self.assertEqual((persisted['retryAt'], persisted['quarantineUntil'], persisted['resetAppliedAt']),
                         (2000000, 0, 999000))

    def test_repeats_are_disabled_by_default_and_cannot_precede_control_check(self):
        self.assertFalse(self.controller.acquire_repeat(self.tag, 'Madrid'))
        explicit = DiagnosticController(self.runtime, self.tag, 2)
        self.assertFalse(explicit.acquire_repeat(self.tag, 'Madrid'))

    def test_explicit_repeat_budget_preserves_counters_and_latest_attempt_time(self):
        self.controller = DiagnosticController(self.runtime, self.tag, 2)
        self.controller.acquire_preparation(self.tag, 300, 5)
        self.park()
        self.controller.acquire_turn(self.tag, 300, 30, 'Madrid')
        self.assertFalse(self.controller.acquire_repeat(self.tag, 'Madrid'))
        record_outcome(self.controller, self.tag, {'outcome': 'no_slots'})
        with patch('direct_probe.time.time', return_value=1001):
            self.assertTrue(self.controller.acquire_repeat(self.tag, 'Madrid'))
        record_outcome(self.controller, self.tag, {'outcome': 'no_slots'})
        with patch('direct_probe.time.time', return_value=1002):
            self.assertTrue(self.controller.acquire_repeat(self.tag, 'Madrid'))
        record_outcome(self.controller, self.tag, {'outcome': 'no_slots'})
        self.assertFalse(self.controller.acquire_repeat(self.tag, 'Madrid'))
        saved = Controller(self.runtime).saved_statuses[self.tag]
        self.assertEqual((saved['checks'], saved['lastAttemptAt'], saved['retryAt']), (8, 1002000, 3000000))


class RepeatedChecksTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.controller = Mock(directory=Path(self.temporary.name))
        self.controller.acquire_repeat.return_value = True

    def test_rejection_ends_experiment_without_another_request(self):
        replies = [({'outcome': 'no_slots', 'freshnessVerified': True}, Mock()),
                   ({'outcome': 'blocked', 'freshnessVerified': False}, Mock())]
        with patch('http_reuse_probe.reusable_repeat', side_effect=replies) as repeat, \
                patch('direct_probe.wait_repeat_interval') as wait, patch('direct_probe.record_outcome'):
            records, last = run_repeated_checks(self.controller, 'proxy', {}, 'Madrid', Mock(), Mock(), True, 3)
        self.assertEqual(repeat.call_count, 2)
        self.assertEqual([call.args[-1] for call in wait.call_args_list], [3, 10])
        self.assertEqual(last['outcome'], 'blocked')

    def test_normal_interval_reuse_is_tested_without_any_preceding_fast_repeat(self):
        with patch('http_reuse_probe.reusable_repeat', return_value=({'outcome': 'no_slots', 'freshnessVerified': True}, Mock())) as repeat, \
                patch('direct_probe.wait_repeat_interval') as wait, patch('direct_probe.record_outcome'):
            run_repeated_checks(self.controller, 'proxy', {}, 'Madrid', Mock(), Mock(), True, 1, 300)
        repeat.assert_called_once()
        wait.assert_called_once_with(self.controller, 'proxy', 300)

    def test_unverified_document_stops_even_when_it_says_no_slots(self):
        with patch('http_reuse_probe.reusable_repeat', return_value=({'outcome': 'no_slots', 'freshnessVerified': False}, Mock())) as repeat, \
                patch('direct_probe.wait_repeat_interval'), patch('direct_probe.record_outcome') as report:
            run_repeated_checks(self.controller, 'proxy', {}, 'Madrid', Mock(), Mock(), True, 3)
        repeat.assert_called_once()
        self.assertEqual(report.call_args.args[-1], {'outcome': 'unverified_result'})

    def test_possible_slot_is_preserved_and_stops_remaining_repeats(self):
        response, session = Mock(), Mock()
        with patch('http_reuse_probe.reusable_repeat', return_value=({'outcome': 'possible_slots'}, response)) as repeat, \
                patch('direct_probe.wait_repeat_interval'), patch('direct_probe.record_outcome'), \
                patch('direct_probe.preserve_possible_slot') as preserve:
            run_repeated_checks(self.controller, 'proxy', {}, 'Madrid', session, Mock(), True, 3)
        repeat.assert_called_once()
        preserve.assert_called_once_with(self.controller.directory, response, session, 'proxy')

    def test_possible_slot_stops_controller_before_artifact_storage_can_fail(self):
        self.controller.found_proxy = None
        with patch('http_reuse_probe.reusable_repeat', return_value=({'outcome': 'possible_slots'}, Mock())), \
                patch('direct_probe.wait_repeat_interval'), patch('direct_probe.record_outcome') as report, \
                patch('direct_probe.preserve_possible_slot', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                run_repeated_checks(self.controller, 'proxy', {}, 'Madrid', Mock(), Mock(), True, 3)
        self.assertEqual(self.controller.found_proxy, 'proxy')
        self.assertEqual(report.call_args.args[-1]['outcome'], 'possible_slots')

    def test_explicit_override_and_selected_proxy_are_required_before_stopping_monitor(self):
        with patch('direct_probe.MonitorControl') as control:
            for options in [{'repeat_checks': 1}, {'repeat_checks': 1, 'ignore_local_cooldown': True},
                            {'repeat_checks': 4}, {'repeat_checks': True}]:
                with self.assertRaises(ValueError):
                    run_probe(self.controller.directory, **options)
        control.assert_not_called()


class HttpRepreparationTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / 'applicants.json').write_text(json.dumps([{
            'province_code': 8, 'nie': 'private-id', 'name': 'private-name', 'nationality': 'NEPAL'}]))
        self.capture = {'request': {'headers': {'User-Agent': 'captured browser UA'}}}
        self.session = Mock()

    def test_reprepare_uses_existing_session_and_user_agent_without_checking_slots(self):
        flow = Mock()
        flow.prepare.return_value = {'outcome': 'ready', 'phase': 'menu'}
        with patch('direct_probe.ROOT', self.root), patch('direct_probe.HttpFlow', return_value=flow) as constructor:
            result = reprepare_http(self.capture, 'http://user:password@proxy:10002', 'Madrid', True, self.session)
        self.assertEqual(result['outcome'], 'ready')
        self.assertIs(constructor.call_args.kwargs['session'], self.session)
        self.assertEqual(constructor.call_args.kwargs['user_agent'], 'captured browser UA')
        flow.check.assert_not_called()
        self.session.close.assert_not_called()

    def test_reprepare_rejection_is_sanitized_and_does_not_retry(self):
        flow = Mock()
        flow.prepare.side_effect = HttpFlowError('province', 'blocked', 'access_rejected', {'httpStatus': 200})
        with patch('direct_probe.ROOT', self.root), patch('direct_probe.HttpFlow', return_value=flow):
            result = reprepare_http(self.capture, 'http://user:password@proxy:10002', 'Madrid', True, self.session)
        self.assertEqual((result['outcome'], result['availabilityRequestAttempted']), ('blocked', False))
        flow.prepare.assert_called_once()
        self.assertNotIn('private', json.dumps(result))
        flow.check.assert_not_called()

    def test_result_return_uses_current_response_without_loading_applicant_or_starting_over(self):
        flow = Mock()
        flow.prepare_from_result.return_value = {'outcome': 'ready', 'phase': 'menu'}
        response = Mock()
        with patch('direct_probe.HttpFlow', return_value=flow), patch.object(Path, 'read_text', side_effect=AssertionError):
            result = reprepare_http(self.capture, 'http://user:password@proxy:10002', 'Madrid', True,
                                    self.session, response)
        flow.prepare_from_result.assert_called_once_with(response)
        flow.prepare.assert_not_called()
        flow.check.assert_not_called()
        self.assertEqual(result['outcome'], 'ready')

    def test_return_evidence_keeps_html_private_and_omits_handler_arguments(self):
        body = ('<input type="button" onclick="goAc_opc_direct();">'
                '<input type="button" onclick="goPrivate(\'PRIVATE_IDENTIFIER\')">')
        response = SimpleNamespace(text=body, content=body.encode())
        handlers = preserve_return_page(self.root, response)
        path = self.root / 'direct-http-return-trial/response.html'
        self.assertEqual(handlers, ['goAc_opc_direct'])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_http_possible_slot_is_visible_on_dashboard_without_claiming_a_browser(self):
        (self.root / 'health.json').write_text(json.dumps({'running': True, 'proxies': {
            'winner': {'mode': 'checking', 'browserAlive': True},
            'other': {'mode': 'waiting', 'browserAlive': True}}}))
        preserve_possible_slot(self.root, SimpleNamespace(content=b'<html>slot</html>'),
                               SimpleNamespace(cookies=[]), 'winner')
        health = json.loads((self.root / 'health.json').read_text())
        self.assertEqual((health['running'], health['possibleSlotProxy'], health['openProxySupported']),
                         (False, 'winner', False))
        self.assertEqual(health['proxies']['winner']['transport'], 'http')
        self.assertFalse(any(row['browserAlive'] for row in health['proxies'].values()))

    def test_mutually_exclusive_repreparation_modes_fail_before_pausing_monitor(self):
        with patch('direct_probe.MonitorControl') as control, self.assertRaises(ValueError):
            run_probe(self.root, http_reprepare=True, http_return=True)
        control.assert_not_called()


if __name__ == '__main__':
    unittest.main()
