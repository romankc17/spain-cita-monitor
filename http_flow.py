"""Browser-free, read-only ICP availability flow with one assigned proxy."""

import re
import signal
import threading
import time
import weakref
from contextlib import contextmanager
from urllib.parse import parse_qsl, urljoin, urlsplit

from bs4 import BeautifulSoup, Comment
import requests

from cita_monitor import BLOCKED, ERROR_TEXT, challenge_present, normalized
from direct_http import (
    KNOWN_CONTENT_TYPES, OFFICIAL_HOST, PROVINCE_ROUTES, classify_response,
    tls_verify_code, verified_ca_bundle,
)


ORIGIN = f'https://{OFFICIAL_HOST}'
ENTRY_URL = f'{ORIGIN}/icpplus/index.html'
PROVINCE_CODES = {'Barcelona': '8', 'Madrid': '28'}
PROCEDURE_URLS = {
    province: f'{ORIGIN}/icpplustie{PROVINCE_ROUTES[province]}/citar?p={code}&locale=es'
    for province, code in PROVINCE_CODES.items()
}
PHASE_ROUTES = {'procedure': 'citar', 'information': 'acInfo',
                'identity': 'acEntrada', 'menu': 'acValidarEntrada', 'result': 'acCitar',
                'return': 'acOpcDirect'}
HTML_TYPES = {'text/html', 'application/xhtml+xml'}
MAX_REDIRECTS = 3
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
REQUEST_TIMEOUT_SECS = 45


class RequestDeadlineExpired(Exception):
    pass


class RequestDeadlineUnavailable(Exception):
    pass


@contextmanager
def request_deadline():
    """Interrupt header/body reads without leaving a request running elsewhere.

    This experimental synchronous driver requires Unix's main thread. An
    already-active alarm is left untouched and prevents starting a request.
    """
    if (threading.current_thread() is not threading.main_thread()
            or not hasattr(signal, 'setitimer') or not hasattr(signal, 'SIGALRM')):
        raise RequestDeadlineUnavailable from None
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    if previous_timer[0] > 0:
        raise RequestDeadlineUnavailable from None
    previous_handler = signal.getsignal(signal.SIGALRM)

    def expire(signum, frame):
        raise RequestDeadlineExpired from None

    signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, REQUEST_TIMEOUT_SECS)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        signal.setitimer(signal.ITIMER_REAL, *previous_timer)


def visible_text(soup):
    """Ignore dormant validation messages shipped inside otherwise valid forms."""
    parts = []
    for node in soup.find_all(string=True):
        if isinstance(node, Comment):
            continue
        hidden = any(parent.name in {'script', 'style', 'template'} or parent.has_attr('hidden')
                     or re.search(r'(?:display\s*:\s*none|visibility\s*:\s*hidden)', parent.get('style', ''), re.I)
                     for parent in node.parents)
        if not hidden:
            parts.append(str(node))
    return normalized(' '.join(parts))


class HttpFlowError(RuntimeError):
    """A safe-to-log failure; private response documents stay in memory only."""

    def __init__(self, phase, outcome, reason, record=None, response=None):
        self.phase = phase
        self.outcome = outcome
        self.reason = reason
        self.record = {**(record or {}), 'phase': phase, 'outcome': outcome, 'reason': reason}
        self.response = response
        super().__init__(f'HTTP flow stopped at {phase}: {reason}')


class HttpFlow:
    """The caller owns the proxy lease and schedules every call to check().

    prepare() enters the already-assigned province directly, obtains fresh forms,
    and parks immediately before availability. The province links are the same
    observed destinations offered by the site's province selector.
    check() consumes that form exactly once. The same cookie jar survives the
    next prepare(), which repeats the ordinary form sequence without replaying
    any earlier hidden values. Neither method retries a failed request.
    This probe-only implementation requires the Unix main thread so its hard
    request deadline also interrupts trickling headers and response bodies.
    """

    def __init__(self, proxy, province, verify=True, user_agent=None, session=None):
        if province not in PROVINCE_ROUTES:
            raise ValueError('Unsupported province')
        try:
            parsed_proxy = urlsplit(proxy)
            valid_proxy = (parsed_proxy.scheme in {'http', 'https'} and parsed_proxy.hostname
                           and parsed_proxy.port is not None and not parsed_proxy.fragment
                           and not parsed_proxy.query and parsed_proxy.path in {'', '/'})
        except (TypeError, ValueError):
            valid_proxy = False
        if not valid_proxy:
            raise ValueError('An assigned HTTP proxy is required')
        if user_agent is not None and (not isinstance(user_agent, str) or not user_agent
                                      or len(user_agent) > 4096 or '\r' in user_agent or '\n' in user_agent):
            raise ValueError('Invalid user agent')
        self.verify = verified_ca_bundle(verify)
        self.province = province
        self.prefix = f'/icpplustie{PROVINCE_ROUTES[province]}/'
        self.session = session if session is not None else requests.Session()
        self.session.trust_env = False
        self.session.auth = None
        self.session.params = {}
        self.session.proxies = {'http': proxy, 'https': proxy}
        self.session.headers.clear()
        self.session.headers.update({'User-Agent': user_agent or requests.utils.default_user_agent(),
                                     'Accept': 'text/html,application/xhtml+xml',
                                     'Accept-Language': 'es-ES,es;q=0.9'})
        self.session.mount('https://', requests.adapters.HTTPAdapter(max_retries=0))
        self.phase = 'procedure'
        self._parked = None
        self._closed = False
        self._consumed_results = weakref.WeakSet()

    def _fail(self, outcome, reason, response=None):
        raise HttpFlowError(self.phase, outcome, reason, self._record(response), response) from None

    def _route(self, url, expected=None):
        try:
            parsed = urlsplit(url)
            if (parsed.scheme != 'https' or parsed.hostname != OFFICIAL_HOST
                    or parsed.port not in {None, 443} or parsed.username or parsed.password or parsed.fragment):
                raise ValueError
            path = re.sub(r';jsessionid=[A-Za-z0-9._-]+$', '', parsed.path)
            if path == '/icpplus/index.html' and not parsed.query:
                phase = 'province'
            elif path.startswith(self.prefix):
                phase = next((key for key, value in PHASE_ROUTES.items()
                              if path == self.prefix + value), None)
                query = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
                if phase == 'procedure':
                    if sorted(query) != [('locale', 'es'), ('p', PROVINCE_CODES[self.province])]:
                        raise ValueError
                elif parsed.query:
                    raise ValueError
            else:
                raise ValueError
            if phase is None or (expected is not None and phase != expected):
                raise ValueError
            return path
        except (TypeError, ValueError):
            self._fail('attention', 'unexpected_destination')

    def _record(self, response=None):
        record = {'phase': self.phase, 'httpStatus': None, 'contentType': None, 'responsePath': None}
        if response is not None:
            record['httpStatus'] = response.status_code
            content_type = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
            record['contentType'] = content_type if content_type in KNOWN_CONTENT_TYPES else 'other'
            try:
                parsed = urlsplit(response.url)
                path = re.sub(r';jsessionid=[A-Za-z0-9._-]+$', '', parsed.path)
                safe_paths = {'/icpplus/index.html', *(self.prefix + value for value in PHASE_ROUTES.values())}
                if parsed.hostname == OFFICIAL_HOST and path in safe_paths:
                    record['responsePath'] = path
            except (TypeError, ValueError):
                pass
        return record

    def _request(self, method, url, data=None, referer=None, files=None):
        self._route(url, self.phase)
        headers = {'Referer': referer} if referer else {}
        if method == 'POST':
            headers['Origin'] = ORIGIN
        for redirects in range(MAX_REDIRECTS + 1):
            response = None
            try:
                with request_deadline():
                    response = self.session.request(method, url, data=data, files=files, headers=headers,
                                                    allow_redirects=False, timeout=REQUEST_TIMEOUT_SECS,
                                                    verify=self.verify, stream=True)
                    self._route(response.url, self.phase)
                    if response.status_code not in {301, 302, 303, 307, 308}:
                        self._read_body(response)
                        return response
            except RequestDeadlineExpired:
                self._fail('transport_error', 'request_deadline', response)
            except RequestDeadlineUnavailable:
                self._fail('attention', 'deadline_unavailable')
            except requests.RequestException as error:
                record = self._record(response)
                record['transportCategory'] = type(error).__name__
                code = tls_verify_code(error)
                if code is not None:
                    record['tlsVerifyCode'] = code
                raise HttpFlowError(self.phase, 'transport_error', 'request_failed', record) from None
            finally:
                if response is not None:
                    response.close()
            location = response.headers.get('Location')
            if not location or redirects == MAX_REDIRECTS:
                self._fail('attention', 'redirect_limit', response)
            target = urljoin(response.url, location)
            self._route(target, self.phase)
            # Never resend a POST body on a 307/308: the submitted form is single-use.
            if method == 'POST' and response.status_code in {307, 308}:
                self._fail('attention', 'post_redirect_requires_replay', response)
            if response.status_code == 303 or (method == 'POST' and response.status_code in {301, 302}):
                method, data, files = 'GET', None, None
                headers.pop('Origin', None)
            headers['Referer'] = response.url
            url = target
        self._fail('attention', 'redirect_limit')

    def _read_body(self, response):
        declared = response.headers.get('Content-Length', '')
        if declared.isdigit() and int(declared) > MAX_DOCUMENT_BYTES:
            self._fail('attention', 'unexpected_document', response)
        chunks, size = [], 0
        for chunk in response.iter_content(chunk_size=8192):
            size += len(chunk)
            if size > MAX_DOCUMENT_BYTES:
                self._fail('attention', 'unexpected_document', response)
            chunks.append(chunk)
        response._content = b''.join(chunks)
        response._content_consumed = True

    def _page(self, response):
        if response.status_code in {403, 429}:
            self._fail('blocked', 'access_denied', response)
        if response.status_code != 200:
            self._fail('http_error', 'unexpected_http_status', response)
        content_type = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
        if content_type not in HTML_TYPES:
            self._fail('attention', 'unexpected_document', response)
        soup = BeautifulSoup(response.text, 'html.parser')
        text = visible_text(soup)
        if any(marker in text for marker in (*BLOCKED, 'ACCESS DENIED', 'ACCESO DENEGADO')):
            self._fail('blocked', 'access_denied', response)
        if challenge_present(text) or re.search(r'ENABLE JAVASCRIPT|ACTIV[AE]R? JAVASCRIPT', text):
            self._fail('blocked', 'javascript_challenge', response)
        if ('CAPTCHA' in text or soup.select_one(
                '.g-recaptcha, .h-captcha, [id="captcha"], input[name*="captcha" i]:not([type="hidden" i]), '
                'iframe[src*="recaptcha" i]')):
            self._fail('blocked', 'captcha_required', response)
        if any(marker in text for marker in (*ERROR_TEXT, 'SE HA PRODUCIDO UN ERROR',
                'SESION CADUCADA', 'SESION HA CADUCADO', 'MANTENIMIENTO', 'MAINTENANCE',
                'INTERNAL SERVER ERROR', 'SERVICE UNAVAILABLE')):
            self._fail('attention', 'site_error', response)
        return soup

    def _form(self, soup, selector):
        return self._control_form(soup.select_one(selector))

    def _control_form(self, control):
        form = control.find_parent('form') if control is not None else None
        if form is None or control.has_attr('disabled'):
            self._fail('attention', 'missing_control')
        if form.get('method', 'get').lower() != 'post' or form.get(
                'enctype', 'application/x-www-form-urlencoded').lower() not in {
                    'application/x-www-form-urlencoded', 'multipart/form-data'}:
            self._fail('attention', 'unexpected_form')
        return form

    def _values(self, form, updates=None):
        fields = []
        for field in form.select('input[name], select[name], textarea[name]'):
            kind = field.get('type', '').lower()
            if (field.has_attr('disabled') or field.find_parent('fieldset', disabled=True)
                    or kind in {'button', 'submit', 'reset', 'image', 'file'}):
                continue
            if kind in {'checkbox', 'radio'} and not field.has_attr('checked'):
                continue
            if field.name == 'select':
                options = [option for option in field.select('option') if not option.has_attr('disabled')
                           and not option.find_parent('optgroup', disabled=True)]
                selected = [option for option in options if option.has_attr('selected')]
                if not field.has_attr('multiple'):
                    selected = (selected or options)[:1]
                values = [option.get('value', option.get_text()) for option in selected]
            else:
                values = [field.get_text() if field.name == 'textarea' else
                          field.get('value', 'on' if kind in {'checkbox', 'radio'} else '')]
            fields.extend((field['name'], value) for value in values)
        for name, value in (updates or {}).items():
            if form.find(attrs={'name': name}) is None:
                self._fail('attention', 'missing_control')
            fields = [(key, item) for key, item in fields if key != name]
            fields.append((name, str(value)))
        if (not fields or len(fields) > 512
                or any(len(name) > 4096 or len(value) > 65536 for name, value in fields)):
            self._fail('attention', 'unexpected_form')
        return fields

    def _option(self, selects, matches):
        choices = [(select, option) for select in selects for option in select.select('option')
                   if not select.has_attr('disabled') and not option.has_attr('disabled')
                   and not option.find_parent('optgroup', disabled=True)
                   and matches(normalized(option.get_text(' ', strip=True)))]
        if len(choices) != 1:
            self._fail('attention', 'missing_option' if not choices else 'ambiguous_option')
        return choices[0]

    def _advance(self, phase, on_phase):
        self.phase = phase
        if on_phase is not None:
            on_phase(phase)

    def _post_form(self, response, form, phase, on_phase, updates=None):
        data = self._values(form, updates)
        files = None
        if form.get('enctype', '').lower() == 'multipart/form-data':
            files = [(name, (None, value)) for name, value in data]
            data = None
        target = urljoin(response.url, form.get('action', ''))
        self._advance(phase, on_phase)
        return self._request('POST', target, data, response.url, files=files)

    def prepare(self, applicant, on_phase=None):
        """Return a sanitized ready record, or raise HttpFlowError; never check slots."""
        if self._closed:
            self._fail('attention', 'session_closed')
        self._parked = None
        if not isinstance(applicant, dict) or not all(
                isinstance(applicant.get(key), str) and applicant[key].strip()
                for key in ('nie', 'name', 'nationality')):
            self._fail('attention', 'invalid_applicant')
        self._advance('procedure', on_phase)
        response = self._request('GET', PROCEDURE_URLS[self.province])
        soup = self._page(response)
        select, option = self._option(soup.select('select[id^="tramiteGrupo"]'),
                                      lambda label: 'TOMA DE HUELLAS' in label or 'FINGERPRINTING' in label)
        form = self._control_form(select)
        if not select.get('name'):
            self._fail('attention', 'missing_control')
        response = self._post_form(response, form, 'information', on_phase,
                                   {select['name']: option.get('value', '')})
        soup = self._page(response)
        response = self._post_form(response, self._form(soup, '#btnEntrar'), 'identity', on_phase)
        soup = self._page(response)
        form = self._form(soup, '#txtIdCitado')
        updates = {}
        for selector, key in [('#txtIdCitado', 'nie'), ('#txtDesCitado', 'name')]:
            field = form.select_one(selector)
            if field is None or not field.get('name'):
                self._fail('attention', 'missing_control')
            updates[field['name']] = applicant[key]
        select, option = self._option(form.select('#txtPaisNac'),
                                      lambda label: label == normalized(applicant['nationality']))
        if not select.get('name'):
            self._fail('attention', 'missing_control')
        updates[select['name']] = option.get('value', '')
        radio = form.select_one('#rdbTipoDocNie')
        if radio is not None and radio.get('name'):
            updates[radio['name']] = radio.get('value', '')
        year = form.select_one('#txtAnnoNac')
        if year is not None:
            if not year.get('name') or not applicant.get('birth_year'):
                self._fail('attention', 'missing_birth_year')
            updates[year['name']] = applicant['birth_year']
        response = self._post_form(response, form, 'menu', on_phase, updates)
        soup = self._page(response)
        form = self._form(soup, '#btnEnviar')
        button = form.select_one('#btnEnviar')
        if 'SOLICITAR CITA' not in normalized(button.get('value', button.get_text(' ', strip=True))):
            self._fail('attention', 'unexpected_menu')
        self._parked = (response.url, self._values(form))
        return {**self._record(response), 'outcome': 'ready', 'fieldCount': len(self._parked[1])}

    def _has_exit_action(self, form, source_url):
        try:
            target = urlsplit(urljoin(source_url, form.get('action', '')))
            path = re.sub(r';jsessionid=[A-Za-z0-9._-]+$', '', target.path)
            return (target.scheme == 'https' and target.hostname == OFFICIAL_HOST
                    and target.port in {None, 443} and not target.username and not target.password
                    and not target.query and not target.fragment and path == self.prefix + 'salirInicio')
        except (TypeError, ValueError):
            return False

    def prepare_from_result(self, response, on_phase=None):
        """Follow the current result's observed return control and park its fresh menu.

        Only goAc_opc_direct() is supported: the observed official handler posts
        document.forms[0] to acOpcDirect. No script is executed, old result form
        is replayed, root fallback occurs, or availability request is sent here.
        """
        self._parked = None
        if self._closed:
            self._fail('attention', 'session_closed')
        self._advance('return', on_phase)
        if not isinstance(response, requests.Response):
            self._fail('attention', 'invalid_availability_response')
        self._route(response.url, 'result')
        soup = self._page(response)
        if classify_response(response, self.province) not in {'no_slots', 'clave_only'}:
            self._fail('attention', 'unexpected_availability_result', response)
        if response in self._consumed_results:
            self._fail('attention', 'return_already_consumed', response)
        controls = [control for control in soup.select('input[type="button"], button')
                    if re.fullmatch(r'\s*goAc_opc_direct\(\s*\)\s*;?\s*', control.get('onclick', ''))
                    and not control.has_attr('disabled')
                    and not control.find_parent('fieldset', disabled=True)]
        if len(controls) != 1:
            self._fail('attention', 'return_control_missing', response)
        form = self._control_form(controls[0])
        if (form is not soup.find('form') or not self._has_exit_action(form, response.url)
                or form.get('enctype', 'application/x-www-form-urlencoded').lower()
                != 'application/x-www-form-urlencoded'):
            self._fail('attention', 'unexpected_return_form', response)
        data = self._values(form)
        self._consumed_results.add(response)
        returned = self._request('POST', ORIGIN + self.prefix + 'acOpcDirect', data, response.url)
        menu = self._page(returned)
        form = self._form(menu, '#btnEnviar')
        button = form.select_one('#btnEnviar')
        label = normalized(button.get('value', button.get_text(' ', strip=True)))
        if (label != 'SOLICITAR CITA' or not self._has_exit_action(form, returned.url)
                or menu.select_one('#txtIdCitado, #sede, select[id^="tramiteGrupo"]')):
            self._fail('attention', 'unexpected_menu', returned)
        self._parked = (returned.url, self._values(form))
        self._advance('menu', on_phase)
        return {**self._record(returned), 'outcome': 'ready', 'fieldCount': len(self._parked[1])}

    def check(self):
        """Consume the parked form once; return (sanitized result, private response)."""
        if self._closed or self._parked is None:
            self._fail('attention', 'not_prepared')
        referer, data = self._parked
        self._parked = None
        self.phase = 'result'
        started = time.monotonic()
        response = None
        try:
            response = self._request('POST', urljoin(referer, 'acCitar'), data, referer)
            self._page(response)
            record = {**self._record(response), 'outcome': classify_response(response, self.province)}
        except HttpFlowError as error:
            record, response = error.record, error.response
        record.update(elapsedSecs=round(time.monotonic() - started, 3), fieldCount=len(data))
        return record, response

    def close(self):
        self._parked = None
        self._closed = True
        self.session.close()
