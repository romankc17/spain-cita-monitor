import copy
import json
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from direct_http import availability_path, build_session, classify_response, direct_check, inspect_response, response_support_id, validate_capture


URL = 'https://icp.administracionelectronica.gob.es/icpplustiem/acCitar'
PROXY = 'http://127.0.0.1:9876'


def capture():
    return {'request': {'url': URL, 'method': 'POST',
            'headers': {'Content-Type': 'application/x-www-form-urlencoded',
                        'User-Agent': 'Captured Browser',
                        'Origin': 'https://icp.administracionelectronica.gob.es',
                        'Referer': URL.replace('acCitar', 'acValidarEntrada'),
                        'Host': 'ignored.example', 'Content-Length': '99999', 'Cookie': 'session=STALE_COOKIE',
                        'Connection': 'keep-alive', 'Proxy-Connection': 'keep-alive',
                        'Proxy-Authorization': 'DO_NOT_FORWARD', 'Accept-Encoding': 'br'},
            'postData': 'opaque=SECRET_TOKEN&another=SECOND_SECRET'},
            'cookies': [{'name': 'JSESSIONID', 'value': 'SECRET_COOKIE',
                         'domain': 'icp.administracionelectronica.gob.es', 'path': '/',
                         'hostOnly': True, 'httpOnly': True, 'secure': True, 'session': True}]}


def response(body='En este momento no hay citas disponibles.', status=200, url=URL, content_type='text/html; charset=UTF-8'):
    result = requests.Response()
    result.status_code = status
    result.url = url
    result.headers['Content-Type'] = content_type
    result.encoding = 'utf-8'
    result._content = f'<html><body>{body}</body></html>'.encode()
    return result


class CaptureValidationTest(unittest.TestCase):
    def test_accepts_only_matching_official_availability_routes(self):
        for province, route in [('Madrid', 'm'), ('Barcelona', 'b')]:
            url = URL.replace('icpplustiem', f'icpplustie{route}') + ';jsessionid=SECRET_SESSION'
            self.assertEqual(availability_path(url, province), f'/icpplustie{route}/acCitar')

    def test_rejects_wrong_origin_route_method_and_city_before_any_network(self):
        variants = [
            {'url': 'http://icp.administracionelectronica.gob.es/icpplustiem/acCitar'},
            {'url': URL.replace('gob.es', 'gob.es.evil.example')},
            {'url': URL.replace('/acCitar', '/acConfirmarCita')},
            {'url': URL.replace('/acCitar', '/acCitar/extra')},
            {'url': URL.replace('/acCitar', '/acCitar;other=secret')},
            {'url': URL.replace('/acCitar', '/acCitar;jsessionid=secret/path')},
            {'url': URL.replace('https://', 'https://user:password@')},
            {'url': URL.replace('.es/', '.es:444/')},
            {'url': URL.replace('icpplustiem', 'icpplustieb')},
            {'url': URL + '#secret'}, {'method': 'GET'}, {'method': 'PUT'},
        ]
        with patch('direct_http.requests.Session') as session:
            for update in variants:
                with self.subTest(update=update):
                    payload = capture()
                    payload['request'].update(update)
                    with self.assertRaises(ValueError):
                        direct_check(payload, PROXY, 'Madrid')
            session.assert_not_called()

    def test_private_form_parse_errors_do_not_include_secret_values(self):
        payload = capture()
        payload['request']['postData'] = 'SECRET_TOKEN'
        with self.assertRaises(ValueError) as raised:
            validate_capture(payload, 'Madrid')
        self.assertNotIn('SECRET_TOKEN', str(raised.exception))
        self.assertTrue(raised.exception.__suppress_context__)

    def test_rejects_nonform_payload_and_header_injection(self):
        for changes in [{'Content-Type': 'application/json'}, {'Referer': 'valid\r\nX-Evil: SECRET'}]:
            payload = capture()
            payload['request']['headers'].update(changes)
            with self.assertRaises(ValueError):
                validate_capture(payload, 'Madrid')

    def test_cookies_from_unrelated_sites_are_rejected(self):
        payload = capture()
        payload['cookies'][0]['domain'] = 'example.com'
        with self.assertRaises(ValueError):
            validate_capture(payload, 'Madrid')

    def test_captured_values_are_kept_private_and_input_is_not_modified(self):
        original = capture()
        before = copy.deepcopy(original)
        validated = validate_capture(original, 'Madrid')
        self.assertEqual(validated['fieldCount'], 2)
        self.assertEqual(original, before)


class SessionTest(unittest.TestCase):
    def test_session_uses_only_assigned_proxy_and_preserves_session_headers(self):
        with patch.dict('os.environ', {'HTTPS_PROXY': 'http://wrong-proxy:9999'}):
            session = build_session(validate_capture(capture(), 'Madrid'), PROXY)
        self.addCleanup(session.close)
        self.assertFalse(session.trust_env)
        self.assertEqual(session.proxies, {'http': PROXY, 'https': PROXY})
        self.assertEqual(session.headers['User-Agent'], 'Captured Browser')
        self.assertEqual(session.headers['Origin'], 'https://icp.administracionelectronica.gob.es')

    def test_hop_headers_encoding_and_proxy_credentials_are_never_forwarded(self):
        session = build_session(validate_capture(capture(), 'Madrid'), PROXY)
        self.addCleanup(session.close)
        removed = {'host', 'content-length', 'cookie', 'connection', 'proxy-connection', 'proxy-authorization', 'accept-encoding'}
        self.assertFalse(removed.intersection(name.lower() for name in session.headers))

    def test_secure_host_only_session_cookie_is_preserved(self):
        session = build_session(validate_capture(capture(), 'Madrid'), PROXY)
        self.addCleanup(session.close)
        cookie = next(iter(session.cookies))
        self.assertEqual(cookie.value, 'SECRET_COOKIE')
        self.assertTrue(cookie.secure)
        self.assertFalse(cookie.domain_specified)
        self.assertIsNone(cookie.expires)

    def test_expiring_domain_cookie_is_preserved(self):
        payload = capture()
        payload['cookies'][0].update(domain='.administracionelectronica.gob.es', hostOnly=False,
                                     session=False, expirationDate=1900000000.5)
        session = build_session(validate_capture(payload, 'Madrid'), PROXY)
        self.addCleanup(session.close)
        cookie = next(iter(session.cookies))
        self.assertTrue(cookie.domain_specified)
        self.assertEqual(cookie.expires, 1900000000)


class ResponseTest(unittest.TestCase):
    def test_shared_javascript_classifier_fixtures(self):
        fixtures = json.loads((Path(__file__).parent / 'chrome-monitor/result-fixtures.json').read_text())
        for fixture in fixtures:
            with self.subTest(fixture=fixture['name']):
                self.assertEqual(classify_response(response(fixture['html']), 'Madrid'), fixture['expected'])

    def test_actual_no_slots_and_clave_results_are_recognized(self):
        self.assertEqual(classify_response(response(), 'Madrid'), 'no_slots')
        self.assertEqual(classify_response(response('No hay citas disponibles para la reserva sin Cl@ve.'), 'Madrid'), 'clave_only')

    def test_possible_slot_requires_actionable_availability_evidence(self):
        self.assertEqual(classify_response(response('<select id="txtFecha"></select>'), 'Madrid'), 'attention')
        self.assertEqual(classify_response(response('Seleccione la fecha'), 'Madrid'), 'attention')
        self.assertEqual(classify_response(response('Everything is fine'), 'Madrid'), 'attention')
        self.assertEqual(classify_response(response('<button id="btnSiguiente">Siguiente</button>'), 'Madrid'), 'attention')

    def test_actionable_date_overrides_conflicting_no_slots_text_but_disabled_options_do_not(self):
        available = '<select id="txtFecha"><option value="1">07/12/2026</option></select>'
        outcome, evidence = inspect_response(response(available + 'No hay citas disponibles'), 'Madrid')
        self.assertEqual(outcome, 'possible_slots')
        self.assertEqual(evidence['dates'], ['2026-12-07'])
        disabled = '<select id="txtFecha" disabled><option value="1">07/12/2026</option></select>'
        self.assertEqual(classify_response(response(disabled + 'No hay citas disponibles'), 'Madrid'), 'no_slots')

    def test_hidden_text_and_booking_options_are_not_availability_evidence(self):
        hidden_notice = '<span hidden>No hay citas disponibles</span><p>Review required</p>'
        self.assertEqual(classify_response(response(hidden_notice), 'Madrid'), 'attention')
        hidden_date = '<select id="txtFecha" style="display: none"><option value="1">07/12/2026</option></select>'
        self.assertEqual(classify_response(response(hidden_date + 'No hay citas disponibles'), 'Madrid'), 'no_slots')
        hidden_option = '<select id="txtFecha"><option value="1" aria-hidden="true">07/12/2026</option></select>'
        self.assertEqual(classify_response(response(hidden_option + 'No hay citas disponibles'), 'Madrid'), 'no_slots')
        visible_date = '<select id="txtFecha"><option value="1">07/12/2026</option></select>'
        self.assertEqual(classify_response(response(visible_date + hidden_notice), 'Madrid'), 'possible_slots')
        css_hidden = '<style>.notice {display: none}</style><span class="notice">No hay citas disponibles</span>'
        self.assertEqual(classify_response(response(css_hidden + 'Review required'), 'Madrid'), 'attention')
        invalid_date = '<select id="txtFecha"><option value="1">31/02/2026</option></select>'
        self.assertEqual(classify_response(response(invalid_date + 'No hay citas disponibles'), 'Madrid'), 'no_slots')
        descendant = ('<style>#result .notice {display: none}</style><div id="result">'
                      '<span class="notice">No hay citas disponibles</span></div>')
        self.assertEqual(classify_response(response(descendant), 'Madrid'), 'attention')
        override = ('<style>#txtFecha {display: none} .calendar {display: block}</style>'
                    '<select id="txtFecha" class="calendar"><option value="1">07/12/2026</option></select>')
        self.assertEqual(classify_response(response(override + 'No hay citas disponibles'), 'Madrid'), 'attention')

    def test_offered_options_distinguish_office_selection_from_dates_and_times(self):
        office = '<select id="idSede"><option value="">Seleccione</option><option value="12">Oficina Centro</option></select>'
        calendar = '<select id="txtFecha"><option value="1">07/12/2026</option><option value="2">30/02/2027</option></select>'
        times = '<select id="txtHora"><option value="1">9:30</option><optgroup disabled><option value="2">10:30</option></optgroup></select>'
        for html, stage, dates, offered_times in [
            (office, 'office_selection_available', [], []),
            (office + calendar, 'dates_available', ['2026-12-07'], []),
            (office + calendar + times, 'times_available', ['2026-12-07'], ['09:30']),
        ]:
            with self.subTest(stage=stage):
                self.assertEqual(inspect_response(response(html), 'Madrid'), ('possible_slots', {
                    'stage': stage, 'offices': ['Oficina Centro'], 'dates': dates, 'times': offered_times}))

    def test_radio_offer_page_is_availability_evidence(self):
        def slot(number, day, time, attributes=''):
            return (f'<div id="cita_{number}" class="mf-layout--module__s tc">'
                    f'<label id="lCita_{number}" for="cita{number}"><strong><span>CITA</span> {number}</strong><br>'
                    f'<span>Día</span>: <span>{day}</span><br><span>Hora</span>: <span>{time}</span><br></label>'
                    f'<input type="radio" id="cita{number}" name="rdbCita" value="{number}" {attributes}></div>')
        html = ('<h2>CITA PREVIA EXTRANJERÍA</h2><p>Selecciona una de las siguientes citas disponibles:</p>'
                f'<form name="procedimientos" action="acVerificarCita" method="post">'
                f'{slot(3, "19/02/2027", "09:30")}{slot(2, "18/02/2027", "9:5")}'
                f'{slot(1, "17/02/2027", "09:50", "disabled")}'
                f'<div style="display: none">{slot(4, "03/01/2027", "10:00")}</div>'
                f'{slot(5, "31/02/2027", "10:00")}'
                '<input id="captcha" name="txtCaptcha" type="text"></form>')
        self.assertEqual(inspect_response(response(html), 'Madrid'), ('possible_slots', {
            'stage': 'times_available', 'offices': [],
            'dates': ['2027-02-19'], 'times': ['09:30']}))

    def test_calendar_free_cells_are_availability_evidence(self):
        table = ('<table id="VistaMapa_Datatable">'
                 '<thead><tr><td></td><th class="colFecha0">12/01/2027</th>'
                 '<th class="colFecha1">13/01/2027</th><th class="colFecha2" hidden>14/01/2027</th></tr></thead>'
                 '<tbody>'
                 '<tr><th>09:14</th><td class="colFecha0"><span>OCUPADO</span></td>'
                 '<td class="colFecha1"><a role="button" onclick="confirmarHueco(1)">LIBRE</a></td>'
                 '<td class="colFecha2"><a role="button">LIBRE</a></td></tr>'
                 '<tr><th>10:00</th><td class="colFecha0"><a role="button" aria-disabled="true">LIBRE</a></td>'
                 '<td class="colFecha1"><span>OCUPADO</span></td></tr>'
                 '<tr><th>bad time</th><td class="colFecha0"><a role="button">LIBRE</a></td></tr>'
                 '</tbody></table>')
        self.assertEqual(inspect_response(response(table), 'Madrid'), ('possible_slots', {
            'stage': 'times_available', 'offices': [], 'dates': ['2027-01-13'], 'times': ['09:14']}))

    def test_external_stylesheets_require_rendering_before_availability_can_be_decided(self):
        stylesheet_references = [
            '<link rel="StyleSheet" href="/fixture.css">',
            '<style>@import url("/fixture.css");</style>',
        ]
        result_evidence = [
            '<p class="notice">No hay citas disponibles</p>',
            '<select id="txtFecha"><option value="1">07/12/2026</option></select>',
        ]
        with patch('direct_http.requests.Session') as session:
            for stylesheet in stylesheet_references:
                for evidence in result_evidence:
                    with self.subTest(stylesheet=stylesheet, evidence=evidence):
                        self.assertEqual(inspect_response(response(stylesheet + evidence), 'Madrid'), ('attention', None))
            session.assert_not_called()

    def test_access_rejection_is_not_a_success_even_with_http_200(self):
        for body in ['Request Rejected', 'Access denied', 'Please enable JavaScript. Your support ID is secret.']:
            for style in ('', '<style>.notice {display: none}</style>', '<link rel="stylesheet" href="/style.css">'):
                with self.subTest(body=body, style=style):
                    self.assertEqual(classify_response(response(style + body + ' No hay citas disponibles'), 'Madrid'), 'blocked')

    def test_support_id_is_extracted_only_as_a_bounded_numeric_identifier(self):
        rejection = response('Request Rejected. Your support ID is: &lt;6677429521898476351&gt;. PRIVATE_APPLICANT')
        self.assertEqual(response_support_id(rejection), '6677429521898476351')
        self.assertEqual(response_support_id(response('Request Rejected. Your support ID is: 12345-678')), '12345-678')
        for body in ('Request Rejected PRIVATE_APPLICANT', 'Request Rejected. Your support ID is: PRIVATE_APPLICANT',
                     'Request Rejected. Your support ID is: ' + '1' * 65):
            with self.subTest(body=body):
                self.assertIsNone(response_support_id(response(body)))

    def test_redirect_and_http_errors_never_count_as_availability(self):
        for status, expected in [(302, 'redirect'), (307, 'redirect'), (403, 'blocked'), (429, 'blocked'),
                                 (500, 'http_error'), (204, 'http_error')]:
            with self.subTest(status=status):
                self.assertEqual(classify_response(response(status=status), 'Madrid'), expected)

    def test_wrong_page_or_nonhtml_no_slots_notice_is_not_a_result(self):
        for result in [response(url=URL.replace('acCitar', 'acInfo')), response(url=URL.replace('icpplustiem', 'icpplustieb')),
                       response(content_type='application/json'), response('<input id="txtIdCitado">No hay citas disponibles'),
                       response('<select id="tramiteGrupo[1]"></select>No hay citas disponibles'),
                       response('<select id="sede"></select>No hay citas disponibles')]:
            self.assertEqual(classify_response(result, 'Madrid'), 'attention')

    def test_site_error_or_expiry_overrides_a_general_no_slots_notice(self):
        for message in ['Se ha producido un error', 'Sesión caducada', 'Mantenimiento']:
            self.assertEqual(classify_response(response(message + ' No hay citas disponibles'), 'Madrid'), 'attention')

    def test_observed_inactive_session_notice_overrides_availability_markers(self):
        expired = ('Su sesión ha caducado por permanecer demasiado tiempo inactiva. '
                   'Deberás iniciar de nuevo la solicitud de la cita previa.')
        for suffix in ['', ' No hay citas disponibles', '<input id="txtFecha">',
                       ' Seleccione la fecha', ' No hay citas disponibles <input id="txtFecha">']:
            with self.subTest(suffix=suffix):
                self.assertEqual(classify_response(response(expired + suffix), 'Madrid'), 'attention')

    def test_inactive_session_notice_handles_markup_accents_case_and_whitespace(self):
        expired = ('sU <span>SESIÓN</span> ha\n caducado POR\tpermanecer '
                   '<strong>demasiado</strong> tiempo   inactiva.')
        self.assertEqual(classify_response(response(expired + ' No hay citas disponibles'), 'Madrid'), 'attention')


class DirectCheckTest(unittest.TestCase):
    def test_explicit_existing_ca_bundle_keeps_tls_verification_enabled(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / 'ca.pem'
            bundle.write_text('test CA bundle; network is mocked')
            with patch.object(requests.Session, 'post', return_value=response()) as post:
                _, _, session = direct_check(capture(), PROXY, 'Madrid', verify=bundle)
            session.close()
            self.assertEqual(post.call_args.kwargs['verify'], str(bundle.resolve()))

    def test_tls_verification_cannot_be_disabled_or_point_to_a_missing_bundle(self):
        with patch('direct_http.requests.Session') as session:
            for verify in (False, None, 0, 1, '', '/nonexistent-icp-ca.pem'):
                with self.subTest(verify=verify), self.assertRaises(ValueError):
                    direct_check(capture(), PROXY, 'Madrid', verify=verify)
            session.assert_not_called()

    def test_tls_failure_exposes_only_numeric_verification_code(self):
        cause = ssl.SSLCertVerificationError(1, 'SECRET certificate context')
        cause.verify_code = 20
        error = requests.exceptions.SSLError(cause)
        with patch.object(requests.Session, 'post', side_effect=error) as post:
            record, raw, session = direct_check(capture(), PROXY, 'Madrid')
        self.addCleanup(session.close)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(record['transportCategory'], 'SSLError')
        self.assertEqual(record['tlsVerifyCode'], 20)
        self.assertIsNone(raw)
        self.assertNotIn('SECRET', json.dumps(record))

    def test_submits_once_without_redirects_retries_or_unverified_tls(self):
        result = response()
        with patch.object(requests.Session, 'post', return_value=result) as post:
            record, raw, session = direct_check(capture(), PROXY, 'Madrid')
        self.addCleanup(session.close)
        post.assert_called_once_with(URL, data=b'opaque=SECRET_TOKEN&another=SECOND_SECRET',
                                     allow_redirects=False, timeout=45, verify=True)
        self.assertEqual(record['outcome'], 'no_slots')
        self.assertIs(raw, result)

    def test_redirect_is_returned_without_a_second_request(self):
        result = response(status=302)
        result.headers['Location'] = 'https://example.com/SECRET'
        with patch.object(requests.Session, 'post', return_value=result) as post:
            record, _, session = direct_check(capture(), PROXY, 'Madrid')
        self.addCleanup(session.close)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(record['outcome'], 'redirect')

    def test_transport_error_is_sanitized_and_never_retried(self):
        with patch.object(requests.Session, 'post', side_effect=requests.ConnectionError('SECRET_COOKIE')) as post:
            record, raw, session = direct_check(capture(), PROXY, 'Madrid')
        self.addCleanup(session.close)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(record['outcome'], 'transport_error')
        self.assertEqual(record['transportCategory'], 'ConnectionError')
        self.assertIsNone(raw)
        self.assertNotIn('SECRET', json.dumps(record))

    def test_evidence_never_contains_session_ids_payload_cookies_or_response_text(self):
        payload = capture()
        payload['request']['url'] += ';jsessionid=SECRET_SESSION'
        result = response('No hay citas disponibles SECRET_BODY', url=payload['request']['url'])
        with patch.object(requests.Session, 'post', return_value=result):
            record, _, session = direct_check(payload, PROXY, 'Madrid')
        self.addCleanup(session.close)
        self.assertEqual(set(record), {'outcome', 'httpStatus', 'contentType', 'responsePath', 'elapsedSecs', 'fieldCount'})
        self.assertNotIn('SECRET', json.dumps(record))
        self.assertEqual(record['responsePath'], '/icpplustiem/acCitar')


if __name__ == '__main__':
    unittest.main()
