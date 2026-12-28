import json
import unittest
from unittest.mock import Mock, patch

import requests

from http_reuse_probe import freshness_evidence, reusable_repeat
from http_flow import MAX_DOCUMENT_BYTES, RequestDeadlineExpired, RequestDeadlineUnavailable


URL = 'https://icp.administracionelectronica.gob.es/icpplustiem/acCitar'
PROXY = 'http://private-user:PRIVATE_PROXY_SECRET@localhost:10002'


def capture():
    return {'request': {'url': URL, 'method': 'POST',
            'headers': {'User-Agent': 'Captured browser', 'Cookie': 'session=PRIVATE_OLD_COOKIE',
                        'Content-Type': 'application/x-www-form-urlencoded',
                        'Origin': 'https://icp.administracionelectronica.gob.es',
                        'Referer': URL.replace('acCitar', 'acValidarEntrada')},
            'postData': 'opaque=PRIVATE_FORM_TOKEN&second=PRIVATE_SECOND_TOKEN'},
            'cookies': [{'name': 'session', 'value': 'PRIVATE_OLD_COOKIE',
                         'domain': 'icp.administracionelectronica.gob.es', 'path': '/'}]}


def response(*, reference='PRIVATE_REFERENCE_A', timestamp='10/11/2026 13:00:00',
             body='En este momento no hay citas disponibles.', status=200, headers=None, url=URL):
    result = requests.Response()
    result.status_code = status
    result.url = url
    result.encoding = 'utf-8'
    result.headers.update({'Content-Type': 'text/html; charset=UTF-8', **(headers or {})})
    operation = f'<p>Cod. Oper.: {reference} {timestamp}</p>' if reference is not None else ''
    result._content = f'<html><body>{body}{operation}</body></html>'.encode()
    result._content_consumed = True
    return result


class ReuseRequestTest(unittest.TestCase):
    def setUp(self):
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.proxies = {'http': PROXY, 'https': PROXY}
        self.session.headers['Cookie'] = 'session=PRIVATE_OLD_COOKIE'
        self.session.cookies.set('session', 'PRIVATE_CURRENT_COOKIE',
                                 domain='icp.administracionelectronica.gob.es', path='/')
        self.addCleanup(self.session.close)
        self.previous = response()

    def repeat(self, reply, **kwargs):
        with patch.object(self.session, 'post', return_value=reply) as post:
            record, returned = reusable_repeat(capture(), 'Madrid', self.session, self.previous, **kwargs)
        return record, returned, post

    def test_reuses_original_form_once_and_current_cookie_jar_without_preparation_or_session_close(self):
        jar = self.session.cookies
        fresh = response(reference='PRIVATE_REFERENCE_B', timestamp='10/11/2026 13:00:03')
        with patch.object(self.session, 'get') as get, patch.object(self.session, 'close') as close:
            record, returned, post = self.repeat(fresh)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.args, (URL,))
        self.assertEqual(post.call_args.kwargs['data'], capture()['request']['postData'].encode())
        self.assertFalse(post.call_args.kwargs['allow_redirects'])
        self.assertTrue(post.call_args.kwargs['stream'])
        self.assertTrue(post.call_args.kwargs['verify'])
        self.assertNotIn('cookie', post.call_args.kwargs['headers'])
        self.assertNotIn('Cookie', self.session.headers)
        self.assertIs(self.session.cookies, jar)
        self.assertEqual(jar.get('session'), 'PRIVATE_CURRENT_COOKIE')
        self.assertIs(returned, fresh)
        self.assertEqual((record['outcome'], record['preparationRequests'], record['freshnessVerified']),
                         ('no_slots', 0, True))
        get.assert_not_called()
        close.assert_not_called()

    def test_refuses_unverified_or_possible_slot_previous_results_before_network(self):
        variants = [response(body='Session expired', reference=None),
                    response(body='<input id="txtFecha">', reference=None),
                    response(url=URL.replace('/acCitar', '/acEntrada'))]
        with patch.object(self.session, 'post') as post:
            for previous in variants:
                with self.subTest(previous=previous.status_code), self.assertRaises(ValueError):
                    reusable_repeat(capture(), 'Madrid', self.session, previous)
            post.assert_not_called()

    def test_rejects_other_destination_city_or_method_before_network(self):
        with patch.object(self.session, 'post') as post:
            for update in [{'url': URL.replace('gob.es', 'example.com')},
                           {'url': URL.replace('acCitar', 'acVerFormulario')},
                           {'url': URL.replace('icpplustiem', 'icpplustieb')}, {'method': 'GET'}]:
                payload = capture()
                payload['request'].update(update)
                with self.subTest(update=update), self.assertRaises(ValueError):
                    reusable_repeat(payload, 'Madrid', self.session, self.previous)
            post.assert_not_called()

    def test_requires_verified_tls_and_existing_assigned_proxy_configuration(self):
        with patch.object(self.session, 'post') as post:
            with self.assertRaises(ValueError):
                reusable_repeat(capture(), 'Madrid', self.session, self.previous, verify=False)
            self.session.trust_env = True
            with self.assertRaises(ValueError):
                reusable_repeat(capture(), 'Madrid', self.session, self.previous)
            self.session.trust_env = False
            self.session.proxies['https'] = 'http://different-proxy:10003'
            with self.assertRaises(ValueError):
                reusable_repeat(capture(), 'Madrid', self.session, self.previous)
            post.assert_not_called()

    def test_rejects_an_adapter_that_could_retry_the_same_post(self):
        self.session.mount('https://', requests.adapters.HTTPAdapter(max_retries=2))
        with patch.object(self.session, 'post') as post, self.assertRaises(ValueError):
            reusable_repeat(capture(), 'Madrid', self.session, self.previous)
        post.assert_not_called()

    def test_rejection_redirect_and_error_are_returned_without_retry_or_freshness_claim(self):
        for reply, outcome in [(response(body='Request Rejected'), 'blocked'),
                               (response(status=429), 'blocked'),
                               (response(status=302, headers={'Location': '/acEntrada'}), 'redirect'),
                               (response(status=500), 'http_error'),
                               (response(body='Generic welcome page', reference=None), 'attention')]:
            with self.subTest(outcome=outcome):
                record, returned, post = self.repeat(reply)
                self.assertEqual((record['outcome'], record['freshnessVerified'], post.call_count),
                                 (outcome, False, 1))
                self.assertIs(returned, reply)

    def test_possible_slots_are_returned_for_preservation_even_without_freshness_markers(self):
        reply = response(body='<select id="txtFecha"><option value="1">07/12/2026</option></select>', reference=None)
        record, returned, _ = self.repeat(reply)
        self.assertEqual((record['outcome'], record['freshnessVerified']), ('possible_slots', False))
        self.assertIs(returned, reply)

    def test_transport_errors_do_not_echo_private_request_or_proxy_details(self):
        with patch.object(self.session, 'post', side_effect=requests.ConnectionError('PRIVATE_PROXY_SECRET')) as post:
            record, returned = reusable_repeat(capture(), 'Madrid', self.session, self.previous)
        self.assertEqual((record['outcome'], record['transportCategory'], returned, post.call_count),
                         ('transport_error', 'ConnectionError', None, 1))
        self.assertNotIn('PRIVATE', json.dumps(record))

    def test_unavailable_deadline_prevents_network_and_expired_deadline_stops_one_attempt(self):
        with patch('http_reuse_probe.request_deadline', side_effect=RequestDeadlineUnavailable), \
                patch.object(self.session, 'post') as post:
            record, _ = reusable_repeat(capture(), 'Madrid', self.session, self.previous)
        self.assertEqual((record['reason'], record['availabilityRequestAttempted']), ('deadline_unavailable', False))
        post.assert_not_called()
        with patch.object(self.session, 'post', side_effect=RequestDeadlineExpired) as post:
            record, _ = reusable_repeat(capture(), 'Madrid', self.session, self.previous)
        self.assertEqual((record['reason'], record['availabilityRequestAttempted'], post.call_count),
                         ('request_deadline', True, 1))

    def test_declared_and_streamed_oversize_responses_are_closed_and_not_classified(self):
        for declared in [True, False]:
            reply = response()
            if declared:
                reply.headers['Content-Length'] = str(MAX_DOCUMENT_BYTES + 1)
            else:
                reply.iter_content = Mock(return_value=iter([b'x' * MAX_DOCUMENT_BYTES, b'x']))
            with self.subTest(declared=declared), patch.object(reply, 'close') as close:
                record, returned, _ = self.repeat(reply)
            self.assertEqual((record['outcome'], record['reason'], record['freshnessVerified']),
                             ('attention', 'response_too_large', False))
            self.assertIs(returned, reply)
            close.assert_called_once()


class FreshnessTest(unittest.TestCase):
    def test_advanced_operation_time_can_verify_new_document_with_session_stable_reference(self):
        prior = response(headers={'Date': 'Tue, 10 Nov 2026 12:00:00 GMT'})
        current = response(timestamp='10/11/2026 13:00:03',
                           headers={'Date': 'Tue, 10 Nov 2026 12:00:03 GMT'})
        evidence = freshness_evidence(prior, current)
        self.assertEqual((evidence['freshnessVerified'], evidence['operationReferenceChanged'],
                          evidence['operationTimeAdvanced'], evidence['responseDateAdvanced']),
                         (True, False, True, True))
        self.assertNotIn('PRIVATE', json.dumps(evidence))

    def test_changed_transport_date_or_body_without_advanced_operation_time_is_inconclusive(self):
        prior = response(headers={'Date': 'Tue, 10 Nov 2026 12:00:00 GMT'})
        current = response(body='En este momento no hay citas disponibles. New markup.',
                           headers={'Date': 'Tue, 10 Nov 2026 12:00:03 GMT'})
        evidence = freshness_evidence(prior, current)
        self.assertEqual((evidence['bodyChanged'], evidence['responseDateAdvanced'], evidence['freshnessVerified']),
                         (True, True, False))

    def test_changed_reference_alone_is_not_freshness(self):
        evidence = freshness_evidence(response(), response(reference='PRIVATE_REFERENCE_B'))
        self.assertEqual((evidence['operationReferenceChanged'], evidence['operationTimeAdvanced'],
                          evidence['freshnessVerified']), (True, False, False))

    def test_cache_hits_make_even_advanced_operation_markers_inconclusive(self):
        for headers in [{'Age': '12'}, {'X-Cache': 'MISS, HIT'}, {'CF-Cache-Status': 'STALE'},
                        {'X-Cache-Status': 'HIT'}]:
            with self.subTest(headers=headers):
                evidence = freshness_evidence(response(), response(timestamp='10/11/2026 13:00:03', headers=headers))
                self.assertEqual((evidence['cachedResponse'], evidence['freshnessVerified']), (True, False))

    def test_missing_invalid_or_ambiguous_operation_markers_do_not_verify_freshness(self):
        for current in [response(reference=None), response(timestamp='40/11/2026 13:00:03'),
                        response(body='En este momento no hay citas disponibles.'
                                      '<p>Cod. Oper.: PRIVATE_OTHER 10/11/2026 13:00:03</p>',
                                 timestamp='10/11/2026 13:00:04')]:
            with self.subTest():
                evidence = freshness_evidence(response(), current)
                self.assertFalse(evidence['currentOperationPresent'])
                self.assertFalse(evidence['freshnessVerified'])


if __name__ == '__main__':
    unittest.main()
