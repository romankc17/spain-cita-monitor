import base64
import copy
import json
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

import api_monitor
from api_monitor import ApiCheckBridge, ApiCheckError, MAX_DOCUMENT_BYTES, validate_result
from monitor_settings import disabled_marker


URL = 'https://icp.administracionelectronica.gob.es/icpplustiem/acCitar'
EXPIRY = ('Su sesión ha caducado por permanecer demasiado tiempo inactiva. '
          'Deberás iniciar de nuevo la solicitud de la cita previa.')
SLOT = '<select id="txtFecha"><option value="1">07/12/2026</option></select>'


def payload(body='En este momento no hay citas disponibles.', **overrides):
    raw = body if isinstance(body, bytes) else body.encode('utf-8')
    return {'province': 'Madrid', 'url': URL, 'status': 200,
            'contentType': 'text/html; charset=UTF-8',
            'bodyBase64': base64.b64encode(raw).decode('ascii'),
            'elapsedMs': 876, 'fieldCount': 2, **overrides}


def native_capture():
    return {'province': 'Madrid', 'request': {'url': URL, 'method': 'POST',
            'headers': {'Content-Type': 'application/x-www-form-urlencoded'},
            'postData': 'opaque=PRIVATE_FORM'}, 'cookies': []}


def python_response(body='No hay citas disponibles'):
    response = requests.Response()
    response.status_code = 200
    response.url = URL
    response.headers['Content-Type'] = 'text/html; charset=UTF-8'
    response.encoding = 'utf-8'
    response._content = body.encode()
    return response


class ResultValidationTests(unittest.TestCase):
    def test_response_is_classified_without_exposing_private_body_or_session_url(self):
        data = payload('<html>No hay citas disponibles PRIVATE_APPLICANT</html>',
                       url=URL + ';jsessionid=PRIVATE_SESSION')
        record, body = validate_result(data, 'Madrid')
        self.assertEqual(record['outcome'], 'no_slots')
        self.assertIn(b'PRIVATE_APPLICANT', body)
        self.assertNotIn('PRIVATE', json.dumps(record))

    def test_original_binary_response_is_preserved(self):
        body = (SLOT + 'Información').encode('iso-8859-1')
        record, actual = validate_result(payload(body, contentType='text/html; charset=ISO-8859-1'), 'Madrid')
        self.assertEqual((record['outcome'], actual), ('possible_slots', body))

    def test_expiry_takes_precedence_over_no_slot_and_booking_markers(self):
        for extra in [' No hay citas disponibles.', '<input id="txtFecha">']:
            with self.subTest(extra=extra):
                record, _ = validate_result(payload(EXPIRY + extra), 'Madrid')
                self.assertEqual((record['outcome'], record['reason']), ('attention', 'session_expired'))

    def test_errors_and_unrecognized_pages_are_not_availability_results(self):
        for body, changes, expected in [('Request Rejected', {}, 'blocked'),
                                       ('Unknown page', {}, 'attention'),
                                       ('No hay citas disponibles', {'status': 429}, 'blocked'),
                                       ('No hay citas disponibles', {'status': 302}, 'redirect'),
                                       ('No hay citas disponibles', {'status': 500}, 'http_error'),
                                       ('No hay citas disponibles', {'contentType': 'application/json'}, 'attention')]:
            with self.subTest(expected=expected):
                self.assertEqual(validate_result(payload(body, **changes), 'Madrid')[0]['outcome'], expected)

    def test_rejection_support_id_is_retained_but_other_page_text_is_not(self):
        body = ('<html><title>Request Rejected</title><body>The requested URL was rejected. '
                'Your support ID is: &lt;6677429521898476351&gt;. PRIVATE_APPLICANT</body></html>')
        record, _ = validate_result(payload(body), 'Madrid')
        self.assertEqual(record['outcome'], 'blocked')
        self.assertEqual(record['supportId'], '6677429521898476351')
        self.assertNotIn('PRIVATE', json.dumps(record))
        for body in ['Request Rejected PRIVATE_APPLICANT',
                     'Request Rejected. Your support ID is: PRIVATE_APPLICANT']:
            with self.subTest(body=body):
                record, _ = validate_result(payload(body), 'Madrid')
                self.assertEqual(record['outcome'], 'blocked')
                self.assertNotIn('supportId', record)
                self.assertNotIn('PRIVATE', json.dumps(record))

    def test_foreign_city_booking_query_and_insecure_destinations_are_rejected(self):
        for url in [URL.replace('gob.es', 'example.com'), URL.replace('icpplustiem', 'icpplustieb'),
                    URL.replace('acCitar', 'acConfirmarCita'), URL + '?private=value',
                    URL.replace('https:', 'http:'), URL.replace('gob.es/', 'gob.es:444/'),
                    URL.replace('https://', 'https://user:secret@')]:
            with self.subTest(url=url), self.assertRaises(ApiCheckError) as caught:
                validate_result(payload(url=url), 'Madrid')
            self.assertEqual(caught.exception.status, 400)
            self.assertNotIn(url, str(caught.exception))

    def test_malformed_metadata_and_base64_are_rejected_safely(self):
        cases = [{'status': True}, {'status': 600}, {'elapsedMs': float('inf')},
                 {'elapsedMs': float('nan')}, {'elapsedMs': 10**1000}, {'elapsedMs': -1},
                 {'fieldCount': True}, {'fieldCount': 0}, {'fieldCount': 513},
                 {'contentType': 'text/html\r\nPRIVATE'}, {'contentType': 'x' * 257},
                 {'bodyBase64': 'PRIVATE%%%'}, {'bodyBase64': 'é'}, {'bodyBase64': []},
                 {'province': 'Barcelona'}, {'reason': 'PRIVATE_REASON'}]
        for changes in cases:
            with self.subTest(changes=changes), self.assertRaises(ApiCheckError) as caught:
                validate_result(payload(**changes), 'Madrid')
            self.assertEqual(caught.exception.status, 400)
            self.assertNotIn('PRIVATE', str(caught.exception))

    def test_decoded_limit_rejects_one_extra_byte_even_with_equal_encoded_length(self):
        with self.assertRaises(ApiCheckError) as caught:
            validate_result(payload(b'x' * (MAX_DOCUMENT_BYTES + 1)), 'Madrid')
        self.assertEqual(caught.exception.status, 400)


class FakeController:
    def __init__(self, directory, tag):
        self.directory = directory
        self.lock = threading.RLock()
        self.found_proxy = None
        self.retiring_tags = set()
        self.saved_statuses = {tag: {'checks': 7, 'kind': 'checking', 'running': True,
            'phase': 'result', 'preparingAt': None, 'pendingAt': 2010,
            'lastAttemptAt': 2000, 'lastStart': 1000, 'grantIndex': 9,
            'province': 'Madrid', 'assignedProvince': 'Madrid', 'lastCheck': 900}}

    def report(self, tag, status):
        self.saved_statuses[tag] = dict(status)
        (self.directory / 'status.json').write_text(json.dumps(self.saved_statuses))


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.runtime = Path(self.temporary.name)
        self.tag = 'proxy.example:10002'
        self.directory = self.runtime / 'proxy'
        self.held_handle = tempfile.TemporaryFile()
        self.owner = SimpleNamespace(endpoint=self.tag, handle=self.held_handle)
        self.controller = FakeController(self.runtime, self.tag)
        self.bridge = ApiCheckBridge(self.controller, self.tag, self.owner, self.directory)

    def tearDown(self):
        self.held_handle.close()
        self.temporary.cleanup()

    @property
    def status(self):
        return self.controller.saved_statuses[self.tag]

    def begin(self):
        return self.bridge.begin({'province': 'Madrid'})

    def assert_error(self, expected, call):
        with self.assertRaises(ApiCheckError) as caught:
            call()
        self.assertEqual(caught.exception.status, expected)

    def test_begin_is_durable_before_grant_and_leaves_counts_and_pending_unchanged(self):
        before = copy.deepcopy(self.status)
        self.assertIsNone(self.bridge.started_grant)
        self.assertEqual(self.begin(), {'granted': True})
        self.assertEqual(self.bridge.started_grant, (9, 2000))
        saved = json.loads(self.bridge.attempt_path.read_text())
        self.assertEqual(saved, {'grantIndex': 9, 'lastAttemptAt': 2000,
                                 'province': 'Madrid', 'state': 'begun'})
        self.assertEqual(self.status, before)
        self.assertEqual(stat.S_IMODE(self.bridge.attempt_path.stat().st_mode), 0o600)

    def test_duplicate_begin_cannot_overwrite_attempt_including_after_bridge_restart(self):
        self.begin()
        before = self.bridge.attempt_path.read_bytes()
        self.assert_error(409, self.begin)
        restored = ApiCheckBridge(self.controller, self.tag, self.owner, self.directory)
        self.assert_error(409, lambda: restored.begin({'province': 'Madrid'}))
        self.assertEqual(self.bridge.attempt_path.read_bytes(), before)

    def test_simultaneous_begins_grant_exactly_once(self):
        def start():
            try:
                return self.begin()
            except ApiCheckError as error:
                return error.status
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: start(), range(2)))
        self.assertEqual(results.count({'granted': True}), 1)
        self.assertEqual(results.count(409), 1)

    def test_only_a_newer_granted_turn_can_begin_again(self):
        self.begin()
        self.status.update(grantIndex=8, lastAttemptAt=1999)
        self.assert_error(409, self.begin)
        self.status.update(grantIndex=10, lastAttemptAt=3000, pendingAt=3010)
        self.assertEqual(self.begin(), {'granted': True})

    def test_invalid_begin_payloads_are_fixed_public_errors(self):
        for data in [None, [], {}, {'province': []}, {'province': 'Other'},
                     {'province': 'Madrid', 'extra': 'PRIVATE'}]:
            with self.subTest(data=data):
                self.assert_error(400, lambda: self.bridge.begin(data))

    def test_begin_requires_current_live_final_grant_and_city(self):
        before = copy.deepcopy(self.status)
        for updates in [{'running': False}, {'phase': 'menu'}, {'preparingAt': 1000},
                        {'pendingAt': None}, {'lastAttemptAt': 999}, {'lastStart': None},
                        {'grantIndex': True}, {'grantIndex': 0}, {'assignedProvince': 'Barcelona'},
                        {'province': 'Barcelona'}]:
            with self.subTest(updates=updates):
                self.controller.saved_statuses[self.tag] = {**before, **updates}
                self.assert_error(409, self.begin)

    def test_begin_requires_the_matching_held_endpoint_lease(self):
        for owner in [SimpleNamespace(endpoint=self.tag, handle=None),
                      SimpleNamespace(endpoint='another:10002', handle=self.held_handle),
                      SimpleNamespace(endpoint=self.tag, handle=SimpleNamespace(closed=True))]:
            with self.subTest(owner=owner):
                self.bridge.ownership = owner
                self.assert_error(409, self.begin)

    def test_hashed_session_tag_uses_the_base_endpoint_for_lease_validation(self):
        base = 'pr.oxylabs.io:7777'
        tag = base + '#1234567890'
        self.controller.saved_statuses[tag] = self.controller.saved_statuses.pop(self.tag)
        self.bridge = ApiCheckBridge(self.controller, tag,
                                     SimpleNamespace(endpoint=base, handle=self.held_handle), self.directory)
        self.assertEqual(self.begin(), {'granted': True})

    def test_disabled_retiring_and_possible_slot_states_block_new_attempts(self):
        marker = disabled_marker(self.runtime, self.tag)
        marker.parent.mkdir()
        marker.touch()
        self.assert_error(409, self.begin)
        marker.unlink()
        self.controller.retiring_tags.add(self.tag)
        self.assert_error(409, self.begin)
        self.controller.retiring_tags.clear()
        for winner in [self.tag, 'another:10002']:
            self.controller.found_proxy = winner
            self.assert_error(409, self.begin)

    def test_corrupt_attempt_storage_is_not_discarded_or_overwritten(self):
        self.directory.mkdir()
        for saved in ['PRIVATE_CORRUPT', '{}', '{"grantIndex":true}',
                      json.dumps({'grantIndex': 1, 'lastAttemptAt': 1000, 'province': [], 'state': 'begun'})]:
            self.bridge.attempt_path.write_text(saved)
            self.assert_error(503, self.begin)
            self.assertEqual(self.bridge.attempt_path.read_text(), saved)

    def test_no_network_grant_is_returned_when_attempt_persistence_fails(self):
        with patch('api_monitor.write_private_json', side_effect=OSError('PRIVATE_STORAGE_ERROR')):
            self.assert_error(503, self.begin)
        self.assertFalse(self.bridge.attempt_path.exists())

    def test_result_requires_unused_begin_and_matching_current_grant(self):
        self.assert_error(409, lambda: self.bridge.result(payload()))
        self.begin()
        self.status.update(grantIndex=10, lastAttemptAt=3000)
        self.assert_error(409, lambda: self.bridge.result(payload()))

    def test_negative_result_is_sanitized_and_does_not_increment_or_clear_pending(self):
        self.begin()
        before = copy.deepcopy(self.status)
        with patch('requests.Session', side_effect=AssertionError('No networking')):
            reply = self.bridge.result(payload('No hay citas disponibles PRIVATE_APPLICANT'))
        self.assertEqual(reply, {'outcome': 'no_slots', 'possibleSlots': False})
        self.assertEqual(self.status, before)
        saved = (self.directory / 'api-last-result.json').read_text()
        self.assertNotIn('PRIVATE_APPLICANT', saved)
        self.assertNotIn('bodyBase64', saved)
        self.assertFalse((self.directory / 'api-possible-slot').exists())
        self.assertEqual(json.loads(self.bridge.attempt_path.read_text())['state'], 'received')

    def test_blocked_result_reply_and_saved_record_include_the_support_id(self):
        self.begin()
        body = ('<html><body>Request Rejected. Your support ID is: &lt;6677429521898476351&gt;. '
                'PRIVATE_APPLICANT</body></html>')
        reply = self.bridge.result(payload(body))
        self.assertEqual(reply, {'outcome': 'blocked', 'possibleSlots': False,
                                 'supportId': '6677429521898476351'})
        saved = (self.directory / 'api-last-result.json').read_text()
        self.assertEqual(json.loads(saved)['supportId'], '6677429521898476351')
        self.assertNotIn('PRIVATE', saved)
        self.assertEqual(self.bridge.state({'province': 'Madrid'}), reply)

    def test_completed_result_cannot_be_replaced_even_after_bridge_restart(self):
        self.begin()
        self.bridge.result(payload())
        before = (self.directory / 'api-last-result.json').read_bytes()
        self.assert_error(409, lambda: self.bridge.result(payload(SLOT)))
        restored = ApiCheckBridge(self.controller, self.tag, self.owner, self.directory)
        self.assert_error(409, lambda: restored.result(payload()))
        self.assertEqual((self.directory / 'api-last-result.json').read_bytes(), before)
        self.assertIsNone(self.controller.found_proxy)

    def test_result_rechecks_lease_but_completes_an_already_started_disabled_turn(self):
        self.begin()
        self.owner.handle = None
        self.assert_error(409, lambda: self.bridge.result(payload()))
        self.owner.handle = self.held_handle
        marker = disabled_marker(self.runtime, self.tag)
        marker.parent.mkdir()
        marker.touch()
        self.assertEqual(self.bridge.result(payload()), {'outcome': 'no_slots', 'possibleSlots': False})
        self.assertEqual(self.bridge.state({'province': 'Madrid'}), {'outcome': 'no_slots', 'possibleSlots': False})

    def test_disable_during_request_preserves_possible_slot_but_denies_new_begin(self):
        self.begin()
        marker = disabled_marker(self.runtime, self.tag)
        marker.parent.mkdir()
        marker.touch()
        self.assert_error(409, self.begin)
        self.assertEqual(self.bridge.result(payload(SLOT)),
                         {'outcome': 'possible_slots', 'possibleSlots': True})
        self.assertEqual(self.controller.found_proxy, self.tag)
        self.assertEqual(self.bridge.state({'province': 'Madrid'}),
                         {'outcome': 'possible_slots', 'possibleSlots': True})
        self.assertTrue((self.directory / 'api-possible-slot' / 'response.html').exists())

    def test_possible_slot_is_persisted_before_private_artifacts_and_retains_pending_count(self):
        self.begin()
        raw = b'<html><select id="txtFecha"><option value="PRIVATE_DATE">07/12/2026</option></select></html>'
        original_write = api_monitor._private_bytes
        observed = []
        def inspect_write(path, data):
            if path.name == 'response.html':
                persisted = json.loads((self.runtime / 'status.json').read_text())[self.tag]
                observed.append((self.controller.found_proxy, persisted['kind'], persisted['checks'], persisted['pendingAt']))
            original_write(path, data)
        with patch('api_monitor._private_bytes', side_effect=inspect_write):
            reply = self.bridge.result(payload(raw))
        self.assertEqual(reply, {'outcome': 'possible_slots', 'possibleSlots': True})
        self.assertEqual(observed, [(self.tag, 'possible_slots', 7, 2010)])
        destination = self.directory / 'api-possible-slot'
        self.assertEqual((destination / 'response.html').read_bytes(), raw)
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o700)
        for path in destination.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertNotIn('PRIVATE_DATE', (destination / 'response.json').read_text())

    def test_possible_slot_remains_persisted_if_html_storage_fails(self):
        self.begin()
        original_write = api_monitor._private_bytes
        def fail_html(path, data):
            if path.name == 'response.html':
                raise OSError('PRIVATE_STORAGE_ERROR')
            original_write(path, data)
        with patch('api_monitor._private_bytes', side_effect=fail_html):
            self.assert_error(503, lambda: self.bridge.result(payload(SLOT)))
        persisted = json.loads((self.runtime / 'status.json').read_text())[self.tag]
        self.assertEqual((self.controller.found_proxy, persisted['kind'], persisted['checks']),
                         (self.tag, 'possible_slots', 7))
        self.assertEqual(self.bridge.state({'province': 'Madrid'}),
                         {'outcome': 'possible_slots', 'possibleSlots': True})

    def test_possible_slot_stays_flagged_in_memory_if_status_write_fails(self):
        self.begin()
        with patch.object(self.controller, 'report', side_effect=OSError('PRIVATE_STORAGE_ERROR')):
            self.assert_error(503, lambda: self.bridge.result(payload(SLOT)))
        self.assertEqual(self.controller.found_proxy, self.tag)
        self.assertEqual(self.bridge.state({'province': 'Madrid'}),
                         {'outcome': 'possible_slots', 'possibleSlots': True})

    def test_python_transport_executes_one_captured_post_and_returns_negative_without_display_data(self):
        self.begin()
        self.bridge.proxy = 'http://user:password@proxy.example:10002'
        response = python_response()
        session = Mock()
        with patch('api_monitor.direct_check', return_value=(
                {'elapsedSecs': 0.25, 'fieldCount': 2}, response, session)) as execute:
            reply = self.bridge.execute(native_capture())
        self.assertEqual(reply, {'outcome': 'no_slots', 'possibleSlots': False})
        self.assertNotIn('response', reply)
        execute.assert_called_once_with(native_capture(), self.bridge.proxy, 'Madrid', verify=self.bridge.verify)
        session.close.assert_called_once_with()
        self.assertEqual(json.loads((self.directory / 'api-last-result.json').read_text())['outcome'], 'no_slots')

    def test_stylesheet_response_is_preserved_only_after_browser_confirms_a_slot(self):
        body = '<link rel="stylesheet" href="/style.css">' + SLOT
        self.bridge.dashboard_alerts = True
        self.begin()
        reply = {'outcome': 'attention', 'possibleSlots': False, 'needsRender': True}
        self.assertEqual(self.bridge.result(payload(body)), reply)
        self.assertEqual(self.bridge.state({'province': 'Madrid'}), reply)
        destination = self.directory / 'api-possible-slot' / 'response.html'
        self.bridge.finish_rendered()
        self.assertFalse(destination.exists())
        self.assertIsNone(self.controller.found_proxy)
        self.status.update(kind='possible_slots', pendingAt=None, lastCheck=2100, checks=8)
        self.bridge.finish_rendered({'dates': ['2026-12-07'], 'times': ['invalid']})
        self.assertEqual(destination.read_text(), body)
        result = json.loads((self.directory / 'api-last-result.json').read_text())
        self.assertEqual(result['outcome'], 'possible_slots')
        self.assertNotIn('reason', result)
        evidence = self.status['bookingEvidence']
        self.assertEqual((evidence['stage'], evidence['dates'], evidence['times'], evidence['dashboardAlerts']),
                         ('dates_available', ['2026-12-07'], [], True))

    def test_python_transport_returns_a_possible_response_with_native_display_headers(self):
        self.begin()
        self.bridge.proxy = 'http://user:password@proxy.example:10002'
        response = python_response(SLOT)
        response.headers['Set-Cookie'] = 'fixture=renewed; Path=/; Secure'
        with patch('api_monitor.direct_check', return_value=(
                {'elapsedSecs': 0.5, 'fieldCount': 2}, response, Mock())):
            reply = self.bridge.execute(native_capture())
        self.assertEqual(reply['outcome'], 'possible_slots')
        self.assertEqual(base64.b64decode(reply['response']['bodyBase64']).decode(), SLOT)
        self.assertIn({'name': 'Set-Cookie', 'value': 'fixture=renewed; Path=/; Secure'},
                      reply['response']['responseHeaders'])
        self.assertEqual(self.controller.found_proxy, self.tag)

    def test_python_transport_failure_is_sanitized_and_closes_the_session(self):
        self.begin()
        self.bridge.proxy = 'http://user:password@proxy.example:10002'
        session = Mock()
        with patch('api_monitor.direct_check', return_value=(
                {'outcome': 'transport_error', 'elapsedSecs': 0.1, 'fieldCount': 2}, None, session)):
            reply = self.bridge.execute(native_capture())
        self.assertEqual(reply, {'outcome': 'attention', 'possibleSlots': False, 'transportError': True})
        session.close.assert_called_once_with()
        saved = (self.directory / 'api-last-result.json').read_text()
        self.assertIn('python_http', saved)
        self.assertNotIn('PRIVATE_FORM', saved)
        self.assert_error(409, lambda: self.bridge.execute(native_capture()))
        restored = ApiCheckBridge(self.controller, self.tag, self.owner, self.directory, proxy=self.bridge.proxy)
        self.assert_error(409, lambda: restored.execute(native_capture()))

    def test_python_transport_rejects_a_concurrent_capture_for_the_same_grant(self):
        self.begin()
        self.bridge.proxy = 'http://user:password@proxy.example:10002'
        self.bridge.executing_grant = (9, 2000)
        with patch('api_monitor.direct_check') as execute:
            self.assert_error(409, lambda: self.bridge.execute(native_capture()))
        execute.assert_not_called()
        self.assertEqual(self.bridge.executing_grant, (9, 2000))

    def test_lost_result_acknowledgement_is_recoverable_without_another_result_submission(self):
        self.begin()
        expected = self.bridge.result(payload())
        self.assertEqual(self.bridge.state({'province': 'Madrid'}), expected)
        restored = ApiCheckBridge(self.controller, self.tag, self.owner, self.directory)
        self.assertEqual(restored.state({'province': 'Madrid'}), expected)

    def test_pending_state_is_not_guessed_to_be_a_negative_result(self):
        self.assert_error(409, lambda: self.bridge.state({'province': 'Madrid'}))
        self.begin()
        self.assert_error(409, lambda: self.bridge.state({'province': 'Madrid'}))

    def test_state_cannot_return_an_old_grants_result(self):
        self.begin()
        self.bridge.result(payload())
        self.status.update(grantIndex=10, lastAttemptAt=3000, pendingAt=3010)
        self.begin()
        self.assert_error(409, lambda: self.bridge.state({'province': 'Madrid'}))

    def test_saved_possible_slot_state_survives_bridge_restart_without_artifacts(self):
        self.begin()
        self.status['kind'] = 'possible_slots'
        self.controller.found_proxy = self.tag
        restored = ApiCheckBridge(self.controller, self.tag, self.owner, self.directory)
        self.assertEqual(restored.state({'province': 'Madrid'}),
                         {'outcome': 'possible_slots', 'possibleSlots': True})
        self.assert_error(409, lambda: restored.result(payload(SLOT)))

    def test_state_rejects_invalid_payloads_and_unowned_endpoints(self):
        for data in [None, [], {'province': []}, {'province': 'Other'}, {'province': 'Madrid', 'extra': True}]:
            self.assert_error(400, lambda: self.bridge.state(data))
        self.begin()
        self.bridge.result(payload())
        self.owner.handle = None
        self.assert_error(409, lambda: self.bridge.state({'province': 'Madrid'}))


if __name__ == '__main__':
    unittest.main()
