import copy
import io
import json
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from browser_fetch_probe import (BrowserFetchHandler, install_browser_probe, run_browser_probe,
                                 preserve_browser_response, validate_browser_result, wait_browser_result)


RESULT_URL = 'https://icp.administracionelectronica.gob.es/icpplustiem/acCitar'


def result_payload(**overrides):
    return {'province': 'Madrid', 'url': RESULT_URL, 'status': 200,
            'contentType': 'text/html; charset=UTF-8',
            'body': '<html><body>En este momento no hay citas disponibles.</body></html>',
            'elapsedMs': 123, 'fieldCount': 2, 'availabilityRequestAttempted': True,
            'cookies': [], 'responseHeaders': {}, **overrides}


class BrowserResultValidationTest(unittest.TestCase):
    def test_actual_availability_response_is_classified_and_retained_privately(self):
        payload = result_payload(body='<html>No hay citas disponibles.<input value="PRIVATE_ID"></html>')
        record, response = validate_browser_result(payload, 'Madrid')
        self.assertEqual((record['outcome'], response.status_code), ('no_slots', 200))
        self.assertIn('PRIVATE_ID', response.text)
        self.assertNotIn('PRIVATE_ID', json.dumps(record))

    def test_cookie_values_never_enter_sanitized_record(self):
        payload = result_payload(cookies=[{'name': 'JSESSIONID', 'value': 'PRIVATE_COOKIE',
            'domain': 'icp.administracionelectronica.gob.es', 'path': '/',
            'secure': True, 'session': True, 'httpOnly': True}])
        record, _ = validate_browser_result(payload, 'Madrid')
        self.assertNotIn('PRIVATE_COOKIE', json.dumps(record))

    def test_form_evidence_reports_only_boolean_comparison(self):
        for unchanged in (True, False):
            with self.subTest(unchanged=unchanged):
                record, _ = validate_browser_result(result_payload(
                    formValuesSameAsFirst=unchanged, formFingerprint='a' * 64), 'Madrid')
                self.assertIs(record['formValuesSameAsFirst'], unchanged)
                self.assertNotIn('formFingerprint', record)

    def test_form_comparison_rejects_non_boolean_values(self):
        for value in (0, 1, 'true', None, []):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_browser_result(result_payload(formValuesSameAsFirst=value), 'Madrid')

    def test_wrong_origin_city_or_booking_destination_is_rejected(self):
        for url in ['https://example.com/icpplustiem/acCitar',
                    RESULT_URL.replace('icpplustiem', 'icpplustieb'),
                    RESULT_URL.replace('acCitar', 'acConfirmarCita'),
                    RESULT_URL.replace('https:', 'http:'),
                    RESULT_URL.replace('gob.es/', 'gob.es:444/')]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_browser_result(result_payload(url=url), 'Madrid')

    def test_payload_province_must_match_the_granted_city(self):
        with self.assertRaises(ValueError):
            validate_browser_result(result_payload(province='Barcelona'), 'Madrid')

    def test_foreign_cookie_is_rejected(self):
        payload = result_payload(cookies=[{'name': 'session', 'value': 'PRIVATE_COOKIE',
                                           'domain': 'example.com', 'path': '/'}])
        with self.assertRaises(ValueError):
            validate_browser_result(payload, 'Madrid')

    def test_response_body_is_bounded(self):
        with self.assertRaises(ValueError):
            validate_browser_result(result_payload(body='x' * (2 * 1024 * 1024 + 1)), 'Madrid')

    def test_invalid_response_metadata_is_rejected(self):
        for changes in [{'status': True}, {'status': 999}, {'elapsedMs': float('inf')},
                        {'fieldCount': -1}, {'body': {}}, {'cookies': 'PRIVATE_COOKIE'}]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_browser_result(result_payload(**changes), 'Madrid')

    def test_challenge_or_unknown_page_never_counts_as_no_slots(self):
        for body, expected in [('<html>Request Rejected</html>', 'blocked'),
                               ('<html>Unexpected form</html>', 'attention')]:
            with self.subTest(expected=expected):
                record, _ = validate_browser_result(result_payload(body=body), 'Madrid')
                self.assertEqual(record['outcome'], expected)

    def test_inactive_session_has_only_sanitized_reason(self):
        expired = ('Su sesión ha caducado por permanecer demasiado tiempo inactiva. '
                   'Deberás iniciar de nuevo la solicitud de la cita previa.')
        for suffix in ['', ' No hay citas disponibles', '<input id="txtFecha">Seleccione la fecha']:
            with self.subTest(suffix=suffix):
                body = f'<html>{expired}{suffix} PRIVATE_APPLICANT</html>'
                record, response = validate_browser_result(result_payload(body=body), 'Madrid')
                self.assertEqual((record['outcome'], record['reason']), ('attention', 'session_expired'))
                self.assertIn('PRIVATE_APPLICANT', response.text)
                self.assertNotIn('PRIVATE_APPLICANT', json.dumps(record))
                self.assertNotIn(expired, json.dumps(record))

    def test_inactive_session_reason_handles_html_and_normalized_text(self):
        body = ('<html>sU <span>SESIÓN</span> ha\n caducado POR\tpermanecer '
                '<strong>demasiado</strong> tiempo   inactiva.</html>')
        record, _ = validate_browser_result(result_payload(body=body), 'Madrid')
        self.assertEqual((record['outcome'], record['reason']), ('attention', 'session_expired'))

    def test_unrelated_attention_has_no_invented_or_copied_reason(self):
        for body in ['<html>Unexpected form PRIVATE_APPLICANT</html>', '<html>Mantenimiento</html>',
                     '<html>No hay citas disponibles.</html>']:
            with self.subTest(body=body):
                record, _ = validate_browser_result(result_payload(body=body, reason='PRIVATE_REASON'), 'Madrid')
                self.assertNotIn('reason', record)

    def test_expiry_phrase_on_blocked_page_does_not_override_block_reason(self):
        body = ('<html>Request Rejected. Su sesión ha caducado por permanecer '
                'demasiado tiempo inactiva.</html>')
        record, _ = validate_browser_result(result_payload(body=body), 'Madrid')
        self.assertEqual(record['outcome'], 'blocked')
        self.assertNotIn('reason', record)

    def test_possible_slot_is_returned_even_without_freshness_markers(self):
        record, response = validate_browser_result(result_payload(
            body='<html><select id="txtFecha"><option value="1">07/12/2026</option></select></html>'), 'Madrid')
        self.assertEqual(record['outcome'], 'possible_slots')
        self.assertIsNotNone(response)

    def test_fixed_fetch_failure_has_no_private_exception_or_response(self):
        record, response = validate_browser_result({'province': 'Madrid', 'error': 'fetch_failed',
                                                     'availabilityRequestAttempted': True}, 'Madrid')
        self.assertEqual(record['outcome'], 'transport_error')
        self.assertIsNone(response)

    def test_unknown_error_text_is_rejected_instead_of_logged(self):
        with self.assertRaises(ValueError) as error:
            validate_browser_result({'province': 'Madrid', 'error': 'PRIVATE_EXCEPTION',
                                     'availabilityRequestAttempted': True}, 'Madrid')
        self.assertNotIn('PRIVATE_EXCEPTION', str(error.exception))

    def test_validation_does_not_modify_the_private_input(self):
        payload = result_payload()
        original = copy.deepcopy(payload)
        validate_browser_result(payload, 'Madrid')
        self.assertEqual(payload, original)


class BrowserFetchInstallationTest(unittest.TestCase):
    def test_only_generated_prepared_menu_submission_is_replaced(self):
        source_manifest = Path(__file__).with_name('chrome-monitor') / 'manifest.json'
        source_worker = source_manifest.with_name('worker.js')
        source_before = (source_manifest.read_bytes(), source_worker.read_bytes())
        submit = ('await chrome.tabs.sendMessage(tab.id, {type: "submit-parked-menu",\n'
                  '        trustedInput: !!(RUNNER?.sharedBrowser && chrome.debugger)}, {documentId: current.menuDocumentId})')
        with tempfile.TemporaryDirectory() as directory:
            extension = Path(directory)
            (extension / 'manifest.json').write_text(json.dumps({'permissions': ['alarms', 'storage']}))
            (extension / 'runner-test.js').write_text(f'const prepared = {submit};\nconst legacy = {submit};')
            install_browser_probe(extension, 'runner-test.js')
            generated = (extension / 'runner-test.js').read_text()
            self.assertIn('const prepared = await browserFetchCheck(tab, current);', generated)
            self.assertIn(f'const legacy = {submit};', generated)
            self.assertEqual(json.loads((extension / 'manifest.json').read_text())['permissions'],
                             ['alarms', 'storage', 'debugger'])
        self.assertEqual((source_manifest.read_bytes(), source_worker.read_bytes()), source_before)

    def test_explicit_timer_override_changes_only_generated_startup_retry(self):
        source = Path(__file__).with_name('chrome-monitor') / 'worker.js'
        original = source.read_text()
        with tempfile.TemporaryDirectory() as directory:
            extension = Path(directory)
            (extension / 'manifest.json').write_text(json.dumps({'permissions': []}))
            (extension / 'runner-test.js').write_text(original)
            install_browser_probe(extension, 'runner-test.js', ignore_local_cooldown=True)
            self.assertIn('preparingAt: null, retryAt: null,', (extension / 'runner-test.js').read_text())
        self.assertEqual(source.read_text(), original)

    def test_changed_submission_hook_fails_before_browser_start(self):
        with tempfile.TemporaryDirectory() as directory:
            extension = Path(directory)
            (extension / 'manifest.json').write_text(json.dumps({'permissions': []}))
            (extension / 'runner-test.js').write_text('changed worker')
            with self.assertRaises(ValueError):
                install_browser_probe(extension, 'runner-test.js')


class BrowserResponsePreservationTest(unittest.TestCase):
    def test_response_bytes_are_saved_privately_for_each_bounded_attempt(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime = Path(temporary)
            response = SimpleNamespace(content=b'<html>PRIVATE_RESPONSE_\xff\x00</html>')
            for attempt in (1, 2):
                preserve_browser_response(runtime, attempt, response)
                path = runtime / 'browser-fetch-responses' / f'attempt-{attempt}.html'
                self.assertEqual(path.read_bytes(), response.content)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            directory = runtime / 'browser-fetch-responses'
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            self.assertEqual({path.name for path in directory.iterdir()}, {'attempt-1.html', 'attempt-2.html'})

    def test_existing_insecure_permissions_are_repaired_before_replacement(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime = Path(temporary)
            directory = runtime / 'browser-fetch-responses'
            directory.mkdir()
            directory.chmod(0o777)
            path = directory / 'attempt-1.html'
            path.write_bytes(b'OLD_PRIVATE_BODY_THAT_IS_LONGER')
            path.chmod(0o666)
            preserve_browser_response(runtime, 1, SimpleNamespace(content=b'NEW_PRIVATE'))
            self.assertEqual(path.read_bytes(), b'NEW_PRIVATE')
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_invalid_attempt_never_creates_an_artifact(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime = Path(temporary)
            for attempt in (0, 3, -1, True, 1.0, '1', '../outside'):
                with self.subTest(attempt=attempt), self.assertRaises(ValueError):
                    preserve_browser_response(runtime, attempt, SimpleNamespace(content=b'PRIVATE'))
            self.assertEqual(list(runtime.iterdir()), [])


class BrowserFetchHandlerTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.tag = 'proxy.example:10002'
        self.controller = Mock(directory=Path(self.temporary.name), found_proxy=None,
            saved_statuses={self.tag: {'pendingAt': 1000, 'province': 'Madrid'}})
        self.server = SimpleNamespace(token='local-test-token', probe_tag=self.tag,
            probe_controller=self.controller, probe_lock=threading.Lock(), probe_event=threading.Event(),
            probe_error=False, probe_capture=None, probe_records=[], probe_response=None,
            probe_repeat_enabled=False, probe_repeat_granted=False, probe_repeat_delay_seconds=3,
            probe_repeat_not_before=None, probe_profile=Path('/private/profile'))
        self.clock = patch('browser_fetch_probe.time.monotonic', return_value=1000)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.report = patch('browser_fetch_probe.record_outcome', side_effect=self.clear_pending)
        self.report.start()
        self.addCleanup(self.report.stop)

    def clear_pending(self, controller, tag, record):
        controller.saved_statuses[tag]['pendingAt'] = None

    def handle(self, payload=None, path='/browser-fetch-probe', token='Bearer local-test-token', origin=True):
        body = json.dumps(result_payload() if payload is None else payload).encode()
        handler = BrowserFetchHandler.__new__(BrowserFetchHandler)
        handler.path = path
        handler.headers = {'Authorization': token, 'Content-Length': str(len(body))}
        handler.rfile = io.BytesIO(body)
        handler.server = self.server
        handler.authorized_origin = Mock(return_value=origin)
        observations = []
        handler.reply = Mock(side_effect=lambda status, data: observations.append(self.server.probe_event.is_set()))
        handler.do_POST()
        return (*handler.reply.call_args.args, observations)

    def test_unauthorized_result_cannot_complete_a_trial(self):
        for options in [{'token': ''}, {'origin': False}]:
            with self.subTest(options=options):
                self.assertEqual(self.handle(**options)[0], 403)
        self.assertEqual(self.server.probe_records, [])

    def test_result_without_final_grant_is_rejected(self):
        self.controller.saved_statuses[self.tag]['pendingAt'] = None
        self.assertEqual(self.handle()[0], 400)
        self.assertFalse(self.server.probe_event.is_set())

    def test_result_can_complete_only_once_and_event_follows_reply(self):
        status, reply, event_at_reply = self.handle()
        self.assertEqual((status, reply['received'], event_at_reply), (200, True, [False]))
        self.assertTrue(self.server.probe_event.is_set())
        self.assertEqual(self.handle()[0], 400)
        self.assertEqual(len(self.server.probe_records), 1)

    def test_repeat_requires_successful_first_result_and_explicit_enablement(self):
        for enabled in [False, True]:
            self.server.probe_repeat_enabled = enabled
            self.assertEqual(self.handle({'province': 'Madrid'}, path='/browser-fetch-repeat')[0], 400)
        self.controller.acquire_repeat.assert_not_called()

    def test_one_repeat_needs_a_separate_grant_and_cannot_trigger_a_third_fetch(self):
        self.server.probe_repeat_enabled = True
        status, reply, _ = self.handle()
        self.assertEqual((status, reply['repeatAfterMs']), (200, 3000))
        self.assertFalse(self.server.probe_event.is_set())
        self.assertEqual(self.handle()[0], 400)
        def grant(tag, province):
            self.controller.saved_statuses[tag]['pendingAt'] = 2000
            return True
        self.controller.acquire_repeat.side_effect = grant
        self.now.return_value = 1003
        self.assertEqual(self.handle({'province': 'Madrid'}, path='/browser-fetch-repeat')[1], {'granted': True})
        self.assertEqual(self.handle({'province': 'Madrid'}, path='/browser-fetch-repeat')[0], 400)
        self.assertEqual(self.handle()[0], 200)
        self.assertTrue(self.server.probe_event.is_set())
        self.assertEqual(self.handle()[0], 400)
        self.assertEqual(len(self.server.probe_records), 2)

    def test_selected_five_minute_repeat_cannot_be_granted_early(self):
        self.server.probe_repeat_enabled = True
        self.server.probe_repeat_delay_seconds = 300
        status, reply, _ = self.handle()
        self.assertEqual((status, reply['repeatAfterMs']), (200, 300000))
        self.assertEqual(self.server.probe_repeat_not_before, 1300)
        for now in [1000, 1299.999]:
            self.now.return_value = now
            self.assertEqual(self.handle({'province': 'Madrid'}, path='/browser-fetch-repeat')[0], 400)
        self.controller.acquire_repeat.assert_not_called()
        self.now.return_value = 1300
        self.controller.acquire_repeat.return_value = True
        self.assertEqual(self.handle({'province': 'Madrid'}, path='/browser-fetch-repeat')[1], {'granted': True})
        self.assertEqual(self.handle({'province': 'Madrid'}, path='/browser-fetch-repeat')[0], 400)
        self.controller.acquire_repeat.assert_called_once_with(self.tag, 'Madrid')

    def test_invalid_repeat_delay_fails_before_monitor_control_is_created(self):
        with patch('browser_fetch_probe.MonitorControl') as control:
            for delay in [0, 10, 301, True]:
                with self.subTest(delay=delay), self.assertRaises(ValueError):
                    run_browser_probe(self.controller.directory, self.tag,
                                      ignore_local_cooldown=True, repeat_checks=1, repeat_delay=delay)
        control.assert_not_called()

    def test_challenge_stops_without_repeat_permission(self):
        self.server.probe_repeat_enabled = True
        status, reply, _ = self.handle(result_payload(body='<html>Request Rejected</html>'))
        self.assertEqual((status, reply), (200, {'received': True}))
        self.assertTrue(self.server.probe_event.is_set())
        self.controller.acquire_repeat.assert_not_called()

    def test_attention_response_is_preserved_without_entering_public_record(self):
        body = '<html>Unfamiliar response: PRIVATE_APPLICANT</html>'
        status, reply, event_at_reply = self.handle(result_payload(body=body))
        self.assertEqual((status, reply, event_at_reply), (200, {'received': True}, [False]))
        path = self.controller.directory / 'browser-fetch-responses' / 'attempt-1.html'
        self.assertEqual(path.read_bytes(), body.encode())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(self.server.probe_records[0]['outcome'], 'attention')
        self.assertNotIn('PRIVATE_APPLICANT', json.dumps(self.server.probe_capture))
        self.assertNotIn('PRIVATE_APPLICANT', (self.controller.directory / 'browser-fetch-trial.json').read_text())

    def test_possible_slot_stays_stopped_even_if_artifact_write_fails(self):
        with patch('browser_fetch_probe.preserve_result', side_effect=OSError('disk full')):
            status, _, _ = self.handle(result_payload(body='<html><select id="txtFecha"><option value="1">07/12/2026</option></select></html>'))
        self.assertEqual(status, 503)
        self.assertEqual(self.controller.found_proxy, self.tag)
        self.assertTrue(self.server.probe_event.is_set())


class BrowserResultWaitTest(unittest.TestCase):
    def session(self, records, kind='attention'):
        event = Mock()
        event.wait.side_effect = [False, True]
        capture = {'results': records}
        server = SimpleNamespace(probe_event=event, probe_lock=threading.Lock(),
                                 probe_capture=capture, probe_error=False, probe_records=records)
        controller = SimpleNamespace(saved_statuses={'test-proxy': {
            'kind': kind, 'running': True, 'lastStart': 100,
            'lastPreparationAt': 101, 'lastAttemptAt': 102}})
        return SimpleNamespace(server=server, controller=controller, tag='test-proxy',
                               process=Mock(poll=Mock(return_value=None)))

    def test_received_attention_waits_for_authenticated_reply_completion(self):
        session = self.session([{'outcome': 'attention', 'browserContextFetch': True}])
        result = wait_browser_result(session, time.monotonic() + 5)
        self.assertIs(result, session.server.probe_capture)
        self.assertEqual(result['results'][0]['outcome'], 'attention')
        self.assertEqual(session.server.probe_event.wait.call_count, 2)

    def test_native_current_attempt_failure_before_result_aborts(self):
        session = self.session([])
        with self.assertRaisesRegex(RuntimeError, 'preparation ended before a fetch result'):
            wait_browser_result(session, time.monotonic() + 5)
        self.assertEqual(session.server.probe_event.wait.call_count, 1)

    def test_possible_slots_result_waits_for_private_artifact_completion(self):
        session = self.session([{'outcome': 'possible_slots'}], kind='possible_slots')
        result = wait_browser_result(session, time.monotonic() + 5)
        self.assertIs(result, session.server.probe_capture)
        self.assertEqual(session.server.probe_event.wait.call_count, 2)


class BrowserFetchJavaScriptTest(unittest.TestCase):
    def test_worker_waits_only_allowed_repeat_delay_before_separate_grant(self):
        script = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
(async () => {
  for (const delay of [3000, 300000, 10]) {
    const events = [];
    const results = [];
    let evaluations = 0;
    const context = vm.createContext({AbortSignal, BRIDGE: 'http://127.0.0.1:1234',
      setTimeout: (callback, milliseconds) => {events.push(`wait:${milliseconds}`); callback();},
      chrome: {runtime: {id: 'test-extension'}, alarms: {clearAll: async () => {}},
        debugger: {attach: async () => {}, detach: async () => {}, sendCommand: async (target, method) => {
          if (method === 'Network.getCookies') return {cookies: []};
          assert.equal(method, 'Runtime.evaluate'); evaluations++; events.push('evaluate');
          return {result: {value: {province: 'Madrid', url: 'https://icp.administracionelectronica.gob.es/icpplustiem/acCitar',
            status: 200, contentType: 'text/html', body: 'No hay citas disponibles.', elapsedMs: 1,
            fieldCount: 2, availabilityRequestAttempted: true,
            formFingerprint: (delay === 300000 && evaluations === 2 ? 'b' : 'a').repeat(64)}}};
        }}},
      fetch: async (url, options) => {
        if (url.endsWith('/health')) return {ok: true, json: async () => ({token: 'private-local-token'})};
        if (url.endsWith('/browser-fetch-repeat')) {
          events.push('repeat-grant'); return {ok: true, json: async () => ({granted: true})};
        }
        assert.ok(url.endsWith('/browser-fetch-probe')); events.push('result');
        const payload = JSON.parse(options.body); results.push(payload);
        assert.ok(!Object.hasOwn(payload, 'formFingerprint'));
        return {ok: true, json: async () => ({received: true, repeatAfterMs: delay})};
      }});
    vm.runInContext(source, context);
    await vm.runInContext("browserFetchCheck({id: 7}, {province: 'Madrid'})", context);
    assert.ok(!Object.hasOwn(results[0], 'formValuesSameAsFirst'));
    if ([3000, 300000].includes(delay)) {
      assert.equal(evaluations, 2);
      assert.equal(results[1].formValuesSameAsFirst, delay === 3000);
      assert.deepEqual(events, ['evaluate', 'result', `wait:${delay}`, 'repeat-grant', 'evaluate', 'result']);
    } else {
      assert.equal(evaluations, 1); assert.deepEqual(events, ['evaluate', 'result']);
    }
  }
})().catch(error => {process.stderr.write(String(error)); process.exitCode = 1;});
'''
        subprocess.run(['node', '-e', script, str(Path(__file__).with_name('chrome-monitor') / 'browser-fetch-probe.js')],
                       check=True, capture_output=True, text=True, timeout=10)

    def test_page_context_fetch_uses_current_fields_once_and_rejects_wrong_pages(self):
        script = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const crypto = require('node:crypto').webcrypto;
const source = fs.readFileSync(process.argv[1], 'utf8');
const calls = [];
let fields = [['opaque', 'FIRST_PRIVATE_VALUE']];
const form = {method: 'post', enctype: 'application/x-www-form-urlencoded'};
const button = {value: 'Solicitar Cita', disabled: false, getClientRects: () => [{}], closest: () => form};
const window = {}; window.top = window;
const context = vm.createContext({URL, URLSearchParams, TextEncoder, TextDecoder, Uint8Array, crypto,
  AbortSignal, window, performance: {now: () => 100},
  location: {href: 'https://icp.administracionelectronica.gob.es/icpplustiem/acValidarEntrada'},
  document: {querySelector: () => button},
  FormData: class {entries() {return fields.values();}},
  fetch: async (url, options) => {
    calls.push({url, options}); let consumed = false;
    return {url, status: 200, redirected: false,
      headers: {get: key => key === 'Content-Type' ? 'text/html' : null},
      body: {getReader: () => ({read: async () => consumed ? {done: true} :
        (consumed = true, {done: false, value: new TextEncoder().encode('<html>No hay citas disponibles.</html>')})})}};
  }});
vm.runInContext(source, context);
(async () => {
  const first = await vm.runInContext("browserFetchInPage('Madrid')", context);
  assert.equal(first.status, 200); assert.equal(calls.length, 1);
  assert.match(first.formFingerprint, /^[0-9a-f]{64}$/);
  assert.equal(calls[0].url, 'https://icp.administracionelectronica.gob.es/icpplustiem/acCitar');
  assert.equal(calls[0].options.method, 'POST');
  assert.equal(calls[0].options.credentials, 'same-origin');
  assert.equal(calls[0].options.redirect, 'error');
  assert.equal(calls[0].options.body, 'opaque=FIRST_PRIVATE_VALUE');
  fields = [['opaque', 'SECOND_PRIVATE_VALUE']];
  const second = await vm.runInContext("browserFetchInPage('Madrid')", context);
  assert.match(second.formFingerprint, /^[0-9a-f]{64}$/);
  assert.notEqual(second.formFingerprint, first.formFingerprint);
  assert.equal(calls.length, 2); assert.equal(calls[1].options.body, 'opaque=SECOND_PRIVATE_VALUE');
  context.location.href = 'https://example.com/icpplustiem/acValidarEntrada';
  const foreign = await vm.runInContext("browserFetchInPage('Madrid')", context);
  assert.equal(foreign.error, 'unexpected_menu'); assert.equal(calls.length, 2);
  context.location.href = 'https://icp.administracionelectronica.gob.es/icpplustiem/acCitar';
  const resultPage = await vm.runInContext("browserFetchInPage('Madrid')", context);
  assert.equal(resultPage.error, 'unexpected_menu'); assert.equal(calls.length, 2);
})().catch(error => {process.stderr.write(String(error)); process.exitCode = 1;});
'''
        subprocess.run(['node', '-e', script, str(Path(__file__).with_name('chrome-monitor') / 'browser-fetch-probe.js')],
                       check=True, capture_output=True, text=True, timeout=10)


if __name__ == '__main__':
    unittest.main()
