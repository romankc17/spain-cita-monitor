import signal
import threading
import time
import unittest
from unittest.mock import patch

import requests

from http_flow import ENTRY_URL, HttpFlow, HttpFlowError, MAX_DOCUMENT_BYTES, ORIGIN, PROCEDURE_URLS


PROXY = 'http://user:PRIVATE_PROXY_PASSWORD@localhost:10002'
APPLICANT = {'nie': 'PRIVATE_NIE', 'name': 'PRIVATE_NAME', 'nationality': 'NEPAL'}


def response(url, body='', status=200, headers=None):
    result = requests.Response()
    result.url = url
    result.status_code = status
    result.encoding = 'utf-8'
    result.headers.update({'Content-Type': 'text/html; charset=UTF-8', **(headers or {})})
    result._content = f'<html><body>{body}</body></html>'.encode()
    result._content_consumed = True
    return result


def pages(province='Madrid', version='first'):
    route, code = ('m', '28') if province == 'Madrid' else ('b', '8')
    prefix = f'{ORIGIN}/icpplustie{route}/'
    token = lambda phase: f'<input type="hidden" name="opaque-{phase}-{version}" value="PRIVATE_{phase}_{version}">'
    groups = ('<select id="tramiteGrupo[0]" name="tramiteGrupo[0]">'
              '<option value="-1">Choose</option><option value="999">Other procedure</option></select>') if route == 'm' else ''
    target_group = '1' if route == 'm' else '0'
    return [
        response(prefix + f'citar?p={code}&locale=es',
                 f'<form method="post" action="acInfo;jsessionid=PRIVATE_SESSION">{token("procedure")}'
                 '<select id="sede" name="sede"><option value="99">Cualquier oficina</option></select>'
                 f'{groups}<select id="tramiteGrupo[{target_group}]" name="tramiteGrupo[{target_group}]">'
                 '<option value="-1">Choose</option><option value="4010">POLICÍA-TOMA DE HUELLAS</option>'
                 '</select><select name="subtramite"></select><input id="btnAceptar" type="button"></form>'),
        response(prefix + 'acInfo;jsessionid=PRIVATE_SESSION',
                 f'<form method="post" action="acEntrada">{token("information")}'
                 '<input type="hidden" name="acceso" value="N"><div id="btnEntrar">Presentación sin Cl@ve</div></form>'),
        response(prefix + 'acEntrada', f'<form method="post" enctype="multipart/form-data" action="acValidarEntrada">{token("identity")}'
                 '<input type="radio" id="rdbTipoDocNie" name="rdbTipoDoc" value="NIE">'
                 '<input type="radio" name="rdbTipoDoc" value="passport" checked>'
                 '<input id="txtIdCitado" name="txtIdCitado"><input id="txtDesCitado" name="txtDesCitado">'
                 '<select id="txtPaisNac" name="txtPaisNac"><option value="1">Other</option>'
                 '<option value="145">NEPAL</option></select><input id="btnEnviar" type="button"></form>'),
        response(prefix + 'acValidarEntrada', f'<form method="post" action="salirInicio">{token("menu")}'
                 '<input type="hidden" name="duplicate" value="one"><input type="hidden" name="duplicate" value="two">'
                 '<input id="btnEnviar" type="button" value="Solicitar Cita"></form>'),
        response(prefix + 'acCitar', 'En este momento no hay citas disponibles.'),
    ]


def result_with_return(province='Madrid'):
    route = 'm' if province == 'Madrid' else 'b'
    return response(f'{ORIGIN}/icpplustie{route}/acCitar',
                    'En este momento no hay citas disponibles.'
                    '<form method="post" action="salirInicio">'
                    '<input type="hidden" name="fresh-result-field" value="PRIVATE_CURRENT_RESULT">'
                    '<input id="btnSalir" type="button" value="Aceptar" onclick="goAc_opc_direct();"></form>')


def returned_menu(province='Madrid'):
    menu = pages(province, version='returned')[3]
    menu.url = menu.url.replace('acValidarEntrada', 'acOpcDirect')
    return menu


class HttpFlowTest(unittest.TestCase):
    def flow(self, province='Madrid', **kwargs):
        flow = HttpFlow(PROXY, province, **kwargs)
        self.addCleanup(flow.close)
        return flow

    def test_prepare_stops_at_menu_and_reports_phase_without_checking_availability(self):
        flow = self.flow()
        phases = []
        with patch.object(flow.session, 'request', side_effect=pages()) as request:
            ready = flow.prepare(APPLICANT, on_phase=phases.append)
        self.assertEqual((ready['outcome'], ready['phase'], request.call_count, phases),
                         ('ready', 'menu', 4, ['procedure', 'information', 'identity', 'menu']))
        self.assertTrue(all('/acCitar' not in call.args[1] for call in request.call_args_list))
        self.assertNotIn(ENTRY_URL, [call.args[1] for call in request.call_args_list])

    def test_selects_correct_city_and_fingerprinting_in_second_madrid_group(self):
        for province, route, code, group in [('Madrid', 'm', '28', '1'), ('Barcelona', 'b', '8', '0')]:
            with self.subTest(province=province):
                flow = self.flow(province)
                with patch.object(flow.session, 'request', side_effect=pages(province)) as request:
                    flow.prepare(APPLICANT)
                city = request.call_args_list[0]
                procedure = dict(request.call_args_list[1].kwargs['data'])
                self.assertEqual(city.args, ('GET', f'{ORIGIN}/icpplustie{route}/citar?p={code}&locale=es'))
                self.assertEqual(procedure[f'tramiteGrupo[{group}]'], '4010')
                if province == 'Madrid':
                    self.assertEqual(procedure['tramiteGrupo[0]'], '-1')

    def test_submits_only_current_form_fields_and_selected_identity_values(self):
        flow = self.flow()
        with patch.object(flow.session, 'request', side_effect=pages()) as request:
            flow.prepare(APPLICANT)
            record, result = flow.check()
        information = dict(request.call_args_list[2].kwargs['data'])
        identity = {name: item[1] for name, item in request.call_args_list[3].kwargs['files']}
        final_data = request.call_args_list[4].kwargs['data']
        self.assertEqual(information, {'opaque-information-first': 'PRIVATE_information_first', 'acceso': 'N'})
        self.assertEqual(identity, {'opaque-identity-first': 'PRIVATE_identity_first', 'rdbTipoDoc': 'NIE',
                                   'txtIdCitado': 'PRIVATE_NIE', 'txtDesCitado': 'PRIVATE_NAME', 'txtPaisNac': '145'})
        self.assertIsNone(request.call_args_list[3].kwargs['data'])
        self.assertEqual(final_data, [('opaque-menu-first', 'PRIVATE_menu_first'), ('duplicate', 'one'), ('duplicate', 'two')])
        self.assertEqual((record['outcome'], record['fieldCount'], result.status_code), ('no_slots', 3, 200))

    def test_every_request_uses_assigned_proxy_verified_tls_and_no_automatic_redirects(self):
        with patch.dict('os.environ', {'HTTPS_PROXY': 'http://wrong-host:9999'}):
            flow = self.flow(user_agent='Test agent')
            with patch.object(flow.session, 'request', side_effect=pages()) as request:
                flow.prepare(APPLICANT)
                flow.check()
        self.assertFalse(flow.session.trust_env)
        self.assertEqual(flow.session.proxies, {'http': PROXY, 'https': PROXY})
        self.assertEqual(flow.session.headers['User-Agent'], 'Test agent')
        self.assertEqual(flow.session.get_adapter(ORIGIN).max_retries.total, 0)
        self.assertTrue(all(call.kwargs['verify'] is True and call.kwargs['allow_redirects'] is False
                            for call in request.call_args_list))

    def test_final_post_uses_current_menu_referer_and_official_origin(self):
        flow = self.flow()
        with patch.object(flow.session, 'request', side_effect=pages()) as request:
            flow.prepare(APPLICANT)
            flow.check()
        self.assertEqual(request.call_args.args, ('POST', f'{ORIGIN}/icpplustiem/acCitar'))
        self.assertEqual(request.call_args.kwargs['headers'],
                         {'Origin': ORIGIN, 'Referer': f'{ORIGIN}/icpplustiem/acValidarEntrada'})

    def test_repeat_prepare_retains_cookie_jar_and_uses_new_hidden_fields(self):
        flow = self.flow()
        flow.session.cookies.set('server-cookie', 'PRIVATE_COOKIE', domain='icp.administracionelectronica.gob.es')
        jar = flow.session.cookies
        with patch.object(flow.session, 'request', side_effect=pages() + pages(version='second')) as request:
            flow.prepare(APPLICANT)
            flow.check()
            flow.prepare(APPLICANT)
            flow.check()
        self.assertIs(flow.session.cookies, jar)
        self.assertEqual(flow.session.cookies.get('server-cookie'), 'PRIVATE_COOKIE')
        self.assertEqual(request.call_args.kwargs['data'][0], ('opaque-menu-second', 'PRIVATE_menu_second'))
        self.assertNotIn('first', str(request.call_args_list[5:]))
        self.assertEqual(request.call_count, 10)
        self.assertNotIn(ENTRY_URL, [call.args[1] for call in request.call_args_list])

    def test_check_cannot_reuse_a_consumed_menu_even_after_transport_failure(self):
        flow = self.flow()
        replies = pages()[:4] + [requests.ConnectionError('PRIVATE_PROXY_PASSWORD')]
        with patch.object(flow.session, 'request', side_effect=replies) as request:
            flow.prepare(APPLICANT)
            record, result = flow.check()
            with self.assertRaises(HttpFlowError) as error:
                flow.check()
        self.assertEqual((record['outcome'], record['transportCategory'], result, request.call_count),
                         ('transport_error', 'ConnectionError', None, 5))
        self.assertEqual(error.exception.reason, 'not_prepared')
        self.assertNotIn('PRIVATE', str(record))

    def test_cold_navigation_rejection_is_classified_without_retry(self):
        for body, status, reason in [('Request rejected. Your support ID is PRIVATE_SUPPORT', 200, 'access_denied'),
                                     ('Please enable JavaScript', 200, 'javascript_challenge'),
                                     ('<input name="captchaAnswer">', 200, 'captcha_required'),
                                     ('Rate limited', 429, 'access_denied')]:
            with self.subTest(reason=reason, status=status):
                flow = self.flow()
                with patch.object(flow.session, 'request', return_value=response(PROCEDURE_URLS['Madrid'], body, status)) as request:
                    with self.assertRaises(HttpFlowError) as error:
                        flow.prepare(APPLICANT)
                self.assertEqual((error.exception.phase, error.exception.outcome, error.exception.reason,
                                  error.exception.record['httpStatus'], request.call_count),
                                 ('procedure', 'blocked', reason, status, 1))
                self.assertNotIn('PRIVATE', str(error.exception) + str(error.exception.record))
                self.assertEqual(request.call_args.args, ('GET', PROCEDURE_URLS['Madrid']))

    def test_unknown_document_and_missing_country_stop_before_availability(self):
        for index, body, reason in [(0, 'Hello', 'missing_option'),
                                    (2, '<form method="post"><input id="txtIdCitado" name="txtIdCitado">'
                                     '<input id="txtDesCitado" name="txtDesCitado"></form>', 'missing_option')]:
            flow = self.flow()
            replies = pages()
            replies[index] = response(replies[index].url, body)
            with patch.object(flow.session, 'request', side_effect=replies) as request:
                with self.assertRaises(HttpFlowError) as error:
                    flow.prepare(APPLICANT)
            self.assertEqual((error.exception.reason, request.call_count), (reason, index + 1))

    def test_ambiguous_procedure_is_never_chosen_arbitrarily(self):
        flow = self.flow()
        replies = pages()
        replies[0]._content = replies[0].content.replace(b'Other procedure', b'FINGERPRINTING')
        with patch.object(flow.session, 'request', side_effect=replies) as request:
            with self.assertRaises(HttpFlowError) as error:
                flow.prepare(APPLICANT)
        self.assertEqual((error.exception.reason, request.call_count), ('ambiguous_option', 1))

    def test_hidden_validation_templates_do_not_masquerade_as_active_errors(self):
        flow = self.flow()
        replies = pages()
        replies[0]._content += b'<input name="alert_captcha" type="hidden" value="Please solve CAPTCHA">'
        replies[1]._content += b'<p id="mensajeError" style="display:none">Se ha producido un error</p>'
        with patch.object(flow.session, 'request', side_effect=replies):
            ready = flow.prepare(APPLICANT)
        self.assertEqual(ready['outcome'], 'ready')

    def test_large_stream_is_stopped_and_closed_before_loading_the_whole_body(self):
        flow = self.flow()
        reply = response(PROCEDURE_URLS['Madrid'])
        consumed = []

        def chunks(chunk_size):
            for index in range(4):
                consumed.append(index)
                yield b'x' * (MAX_DOCUMENT_BYTES // 2)

        with patch.object(flow.session, 'request', return_value=reply) as request, \
                patch.object(reply, 'iter_content', side_effect=chunks), patch.object(reply, 'close') as close:
            with self.assertRaises(HttpFlowError) as error:
                flow.prepare(APPLICANT)
        self.assertEqual((consumed, error.exception.reason), ([0, 1, 2], 'unexpected_document'))
        self.assertTrue(request.call_args.kwargs['stream'])
        close.assert_called_once()

    def test_request_deadline_interrupts_headers_and_restores_previous_handler(self):
        flow = self.flow()
        previous_handler = signal.getsignal(signal.SIGALRM)
        started = time.monotonic()
        with patch('http_flow.REQUEST_TIMEOUT_SECS', 0.02), \
                patch.object(flow.session, 'request', side_effect=lambda *args, **kwargs: time.sleep(0.2)):
            with self.assertRaises(HttpFlowError) as error:
                flow.prepare(APPLICANT)
        self.assertEqual((error.exception.outcome, error.exception.reason), ('transport_error', 'request_deadline'))
        self.assertLess(time.monotonic() - started, 0.15)
        self.assertIs(signal.getsignal(signal.SIGALRM), previous_handler)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

    def test_request_deadline_interrupts_a_body_before_the_next_chunk_arrives(self):
        flow = self.flow()
        reply = response(PROCEDURE_URLS['Madrid'])

        def trickling_body(chunk_size):
            time.sleep(0.2)
            yield b'x'

        with patch('http_flow.REQUEST_TIMEOUT_SECS', 0.02), \
                patch.object(flow.session, 'request', return_value=reply), \
                patch.object(reply, 'iter_content', side_effect=trickling_body), patch.object(reply, 'close') as close:
            with self.assertRaises(HttpFlowError) as error:
                flow.prepare(APPLICANT)
        self.assertEqual(error.exception.reason, 'request_deadline')
        close.assert_called_once()

    def test_existing_alarm_is_left_intact_without_starting_network_request(self):
        flow = self.flow()
        previous_handler = signal.getsignal(signal.SIGALRM)
        signal.setitimer(signal.ITIMER_REAL, 10)
        try:
            with patch.object(flow.session, 'request') as request:
                with self.assertRaises(HttpFlowError) as error:
                    flow.prepare(APPLICANT)
            self.assertEqual(error.exception.reason, 'deadline_unavailable')
            self.assertGreater(signal.getitimer(signal.ITIMER_REAL)[0], 9)
            self.assertIs(signal.getsignal(signal.SIGALRM), previous_handler)
            request.assert_not_called()
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)

    def test_worker_thread_is_rejected_before_any_proxy_activity(self):
        flow = self.flow()
        errors = []

        def prepare():
            try:
                flow.prepare(APPLICANT)
            except HttpFlowError as error:
                errors.append(error.reason)

        with patch.object(flow.session, 'request') as request:
            worker = threading.Thread(target=prepare)
            worker.start()
            worker.join(timeout=1)
        self.assertEqual(errors, ['deadline_unavailable'])
        request.assert_not_called()

    def test_untrusted_form_actions_are_rejected_before_posting(self):
        for replacement in [b'acConfirmarCita', b'https://evil.example/PRIVATE',
                            b'/icpplustieb/acInfo',
                            b'https://user:password@icp.administracionelectronica.gob.es/icpplustiem/acInfo']:
            flow = self.flow()
            replies = pages()
            replies[0]._content = replies[0].content.replace(b'acInfo;jsessionid=PRIVATE_SESSION', replacement)
            with patch.object(flow.session, 'request', side_effect=replies) as request:
                with self.assertRaises(HttpFlowError) as error:
                    flow.prepare(APPLICANT)
            self.assertEqual((error.exception.reason, request.call_count), ('unexpected_destination', 1))
            self.assertNotIn('PRIVATE', str(error.exception))

    def test_procedure_redirect_to_start_page_stops_without_root_fallback(self):
        flow = self.flow()
        with patch.object(flow.session, 'request', return_value=response(PROCEDURE_URLS['Madrid'], status=302,
                            headers={'Location': ENTRY_URL})) as request:
            with self.assertRaises(HttpFlowError) as error:
                flow.prepare(APPLICANT)
        self.assertEqual((error.exception.reason, request.call_count), ('unexpected_destination', 1))
        self.assertEqual(request.call_args.args, ('GET', PROCEDURE_URLS['Madrid']))

    def test_wrong_city_procedure_response_cannot_submit_applicant_or_check(self):
        flow = self.flow()
        with patch.object(flow.session, 'request', return_value=pages('Barcelona')[0]) as request:
            with self.assertRaises(HttpFlowError) as error:
                flow.prepare(APPLICANT)
        self.assertEqual((error.exception.reason, request.call_count), ('unexpected_destination', 1))

    def test_redirect_to_external_or_booking_endpoint_is_never_followed(self):
        for target in ['https://evil.example/PRIVATE_TOKEN', f'{ORIGIN}/icpplustiem/acConfirmarCita']:
            flow = self.flow()
            with patch.object(flow.session, 'request', return_value=response(PROCEDURE_URLS['Madrid'], status=302,
                                                                             headers={'Location': target})) as request:
                with self.assertRaises(HttpFlowError):
                    flow.prepare(APPLICANT)
            self.assertEqual(request.call_count, 1)

    def test_same_phase_redirects_are_bounded(self):
        flow = self.flow()
        with patch.object(flow.session, 'request', return_value=response(PROCEDURE_URLS['Madrid'], status=302,
                                                                         headers={'Location': PROCEDURE_URLS['Madrid']})) as request:
            with self.assertRaises(HttpFlowError) as error:
                flow.prepare(APPLICANT)
        self.assertEqual((request.call_count, error.exception.reason), (4, 'redirect_limit'))

    def test_get_redirect_can_preserve_safe_session_suffix(self):
        flow = self.flow()
        replies = pages()
        redirected = PROCEDURE_URLS['Madrid'].replace('/citar?', '/citar;jsessionid=PRIVATE_SESSION?')
        replies[0].url = redirected
        with patch.object(flow.session, 'request', side_effect=[response(PROCEDURE_URLS['Madrid'], status=302,
                                  headers={'Location': redirected})] + replies) as request:
            record = flow.prepare(APPLICANT)
        self.assertEqual(record['outcome'], 'ready')
        self.assertEqual(request.call_args_list[1].args, ('GET', redirected))

    def test_post_redirect_never_replays_a_single_use_form(self):
        flow = self.flow()
        replies = pages()
        replies[4] = response(replies[4].url, status=307, headers={'Location': replies[4].url})
        with patch.object(flow.session, 'request', side_effect=replies) as request:
            flow.prepare(APPLICANT)
            record, _ = flow.check()
        self.assertEqual((record['outcome'], record['reason'], request.call_count),
                         ('attention', 'post_redirect_requires_replay', 5))

    def test_generic_200_is_not_reported_as_no_slots(self):
        flow = self.flow()
        replies = pages()
        replies[4] = response(replies[4].url, 'Unexpected page')
        with patch.object(flow.session, 'request', side_effect=replies):
            flow.prepare(APPLICANT)
            record, _ = flow.check()
        self.assertEqual(record['outcome'], 'attention')

    def test_possible_slots_are_returned_without_submitting_booking_requests(self):
        flow = self.flow()
        replies = pages()
        replies[4] = response(replies[4].url, '<select id="txtFecha"><option value="1">07/12/2026</option></select>')
        with patch.object(flow.session, 'request', side_effect=replies) as request:
            flow.prepare(APPLICANT)
            record, result = flow.check()
        self.assertEqual((record['outcome'], request.call_count, result), ('possible_slots', 5, replies[4]))

    def test_tls_verification_and_valid_proxy_are_mandatory(self):
        with patch('http_flow.requests.Session') as session:
            for verify in [False, None, '/missing/ca-bundle.pem']:
                with self.assertRaises(ValueError):
                    HttpFlow(PROXY, 'Madrid', verify=verify)
            for proxy in [None, '', 'socks5://localhost:9000', 'http://localhost:invalid', 'http://localhost:90/path']:
                with self.assertRaises(ValueError):
                    HttpFlow(proxy, 'Madrid')
        session.assert_not_called()

    def test_close_prevents_additional_requests(self):
        flow = self.flow()
        flow.close()
        with patch.object(flow.session, 'request') as request:
            with self.assertRaises(HttpFlowError):
                flow.prepare(APPLICANT)
            with self.assertRaises(HttpFlowError):
                flow.check()
        request.assert_not_called()

    def test_return_follows_only_current_result_handler_and_parks_without_checking(self):
        flow = self.flow()
        flow.session.cookies.set('session', 'PRIVATE_COOKIE')
        jar = flow.session.cookies
        phases = []
        with patch.object(flow.session, 'request', return_value=returned_menu()) as request:
            ready = flow.prepare_from_result(result_with_return(), on_phase=phases.append)
        self.assertEqual((ready['outcome'], ready['phase'], phases, request.call_count),
                         ('ready', 'menu', ['return', 'menu'], 1))
        self.assertEqual(request.call_args.args, ('POST', f'{ORIGIN}/icpplustiem/acOpcDirect'))
        self.assertEqual(request.call_args.kwargs['data'], [('fresh-result-field', 'PRIVATE_CURRENT_RESULT')])
        self.assertIs(flow.session.cookies, jar)
        self.assertEqual(flow.session.cookies.get('session'), 'PRIVATE_COOKIE')

    def test_next_scheduled_check_uses_returned_menu_fields_not_previous_result_fields(self):
        flow = self.flow('Barcelona')
        replies = [returned_menu('Barcelona'), pages('Barcelona')[4]]
        with patch.object(flow.session, 'request', side_effect=replies) as request:
            flow.prepare_from_result(result_with_return('Barcelona'))
            record, _ = flow.check()
        self.assertEqual(record['outcome'], 'no_slots')
        self.assertEqual(request.call_args.args, ('POST', f'{ORIGIN}/icpplustieb/acCitar'))
        self.assertEqual(request.call_args.kwargs['data'][0], ('opaque-menu-returned', 'PRIVATE_menu_returned'))
        self.assertNotIn('PRIVATE_CURRENT_RESULT', str(request.call_args))

    def test_unknown_return_handlers_never_trigger_network_or_fallback(self):
        for handler in ['', 'goSalirInicio()', 'goAc_opc_direct();anotherFunction()', 'evilPrivateHandler()']:
            flow = self.flow()
            source = result_with_return()
            source._content = source.content.replace(b'goAc_opc_direct();', handler.encode())
            with patch.object(flow.session, 'request') as request:
                with self.assertRaises(HttpFlowError) as error:
                    flow.prepare_from_result(source)
            self.assertEqual(error.exception.reason, 'return_control_missing')
            self.assertNotIn('evilPrivateHandler', str(error.exception.record))
            request.assert_not_called()

    def test_return_rejects_wrong_city_origin_route_and_possible_slots_before_network(self):
        sources = [result_with_return('Barcelona'), result_with_return(), result_with_return(), result_with_return()]
        sources[1].url = 'https://evil.example/acCitar'
        sources[2].url = f'{ORIGIN}/icpplustiem/acConfirmarCita'
        sources[3]._content = sources[3].content.replace(b'En este momento no hay citas disponibles.', b'<select id="txtFecha"></select>')
        for source in sources:
            flow = self.flow()
            with patch.object(flow.session, 'request') as request:
                with self.assertRaises(HttpFlowError):
                    flow.prepare_from_result(source)
            request.assert_not_called()

    def test_known_handler_must_belong_to_first_form_with_observed_default_action(self):
        for mutation in [lambda body: body.replace(b'action="salirInicio"', b'action="acConfirmarCita"'),
                         lambda body: b'<form method="post" action="salirInicio"></form>' + body]:
            flow = self.flow()
            source = result_with_return()
            source._content = mutation(source.content)
            with patch.object(flow.session, 'request') as request:
                with self.assertRaises(HttpFlowError) as error:
                    flow.prepare_from_result(source)
            self.assertEqual(error.exception.reason, 'unexpected_return_form')
            request.assert_not_called()

    def test_unexpected_return_document_is_not_parked_and_result_is_not_replayed(self):
        flow = self.flow()
        source = result_with_return()
        returned = response(f'{ORIGIN}/icpplustiem/acOpcDirect', 'Unexpected document')
        with patch.object(flow.session, 'request', return_value=returned) as request:
            with self.assertRaises(HttpFlowError):
                flow.prepare_from_result(source)
            with self.assertRaises(HttpFlowError) as repeated:
                flow.prepare_from_result(source)
            with self.assertRaises(HttpFlowError):
                flow.check()
        self.assertEqual((repeated.exception.reason, request.call_count), ('return_already_consumed', 1))

    def test_return_challenge_stops_without_root_fallback_or_availability_request(self):
        flow = self.flow()
        challenge = response(f'{ORIGIN}/icpplustiem/acOpcDirect', 'Please enable JavaScript')
        with patch.object(flow.session, 'request', return_value=challenge) as request:
            with self.assertRaises(HttpFlowError) as error:
                flow.prepare_from_result(result_with_return())
        self.assertEqual((error.exception.outcome, error.exception.reason, request.call_count),
                         ('blocked', 'javascript_challenge', 1))


if __name__ == '__main__':
    unittest.main()
