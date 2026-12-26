"""One-shot replay of a captured ICP availability POST; no browser or retries."""

import math
import re
import ssl
import time
from datetime import date
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from bs4 import BeautifulSoup
import requests

from cita_monitor import BLOCKED, ERROR_TEXT, challenge_present, classify_page, normalized, support_id


OFFICIAL_HOST = 'icp.administracionelectronica.gob.es'
PROVINCE_ROUTES = {'Barcelona': 'b', 'Madrid': 'm'}
REMOVED_HEADERS = {'host', 'content-length', 'cookie', 'connection', 'proxy-connection',
                   'proxy-authorization', 'accept-encoding', 'transfer-encoding',
                   'te', 'trailer', 'upgrade'}
KNOWN_CONTENT_TYPES = {'text/html', 'application/xhtml+xml', 'text/plain', 'application/json'}


def availability_path(url, province):
    """Return the non-secret availability path, rejecting every other destination."""
    try:
        route = PROVINCE_ROUTES[province]
        parsed = urlsplit(url)
        valid_origin = (parsed.scheme == 'https' and parsed.hostname == OFFICIAL_HOST
                        and parsed.port in {None, 443} and not parsed.username
                        and not parsed.password and not parsed.fragment)
        pattern = rf'/icpplustie{route}/acCitar(?:;jsessionid=[A-Za-z0-9._-]+)?'
        if valid_origin and re.fullmatch(pattern, parsed.path):
            return f'/icpplustie{route}/acCitar'
    except (KeyError, TypeError, ValueError):
        pass
    raise ValueError('Captured request is not the expected official availability POST')


def validate_capture(payload, province):
    """Validate private capture data without including its values in errors."""
    if not isinstance(payload, dict) or not isinstance(payload.get('request'), dict):
        raise ValueError('Invalid captured request')
    request = payload['request']
    url = request.get('url')
    if not isinstance(url, str) or request.get('method') != 'POST':
        raise ValueError('Invalid captured request method or URL')
    availability_path(url, province)
    body = request.get('postData')
    headers = request.get('headers')
    cookies = payload.get('cookies')
    if (not isinstance(body, str) or not body or len(body.encode('utf-8')) > 1048576
            or not isinstance(headers, dict) or len(headers) > 128
            or not isinstance(cookies, list) or len(cookies) > 500):
        raise ValueError('Invalid captured request payload')
    clean_headers = {}
    for name, value in headers.items():
        if (not isinstance(name, str) or not isinstance(value, str)
                or len(name) > 256 or len(value) > 65536
                or '\r' in name + value or '\n' in name + value):
            raise ValueError('Invalid captured request headers')
        if name.lower() in REMOVED_HEADERS or name.startswith(':'):
            continue
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            raise ValueError('Invalid captured request headers')
        clean_headers[name.lower()] = value
    content_type = clean_headers.get('content-type', 'application/x-www-form-urlencoded')
    if content_type.split(';', 1)[0].strip().lower() != 'application/x-www-form-urlencoded':
        raise ValueError('Captured request is not an encoded availability form')
    clean_headers['content-type'] = content_type
    try:
        fields = parse_qsl(body, keep_blank_values=True, max_num_fields=512, strict_parsing=True)
    except ValueError:
        raise ValueError('Invalid captured availability form') from None
    if not fields:
        raise ValueError('Captured availability form is empty')
    clean_cookies = []
    for cookie in cookies:
        if not isinstance(cookie, dict):
            raise ValueError('Invalid captured cookies')
        name, value, domain, path = (cookie.get(key) for key in ('name', 'value', 'domain', 'path'))
        if (not all(isinstance(item, str) for item in (name, value, domain, path))
                or not name or len(name) > 4096 or len(value) > 65536
                or '\r' in name + value or '\n' in name + value or not path.startswith('/')):
            raise ValueError('Invalid captured cookies')
        cookie_domain = domain.lstrip('.').lower()
        if cookie_domain not in {OFFICIAL_HOST, 'administracionelectronica.gob.es'}:
            raise ValueError('Captured cookie does not belong to the official site')
        expires = cookie.get('expirationDate')
        if expires is not None and (type(expires) not in {int, float} or not math.isfinite(expires)):
            raise ValueError('Invalid captured cookie expiry')
        clean_cookies.append({**cookie, 'name': name, 'value': value, 'domain': domain, 'path': path})
    return {'url': url, 'method': 'POST', 'headers': clean_headers, 'postData': body,
            'cookies': clean_cookies, 'fieldCount': len(fields)}


def build_session(capture, proxy):
    """Use only the assigned proxy; the caller owns its exclusive endpoint lease."""
    if not isinstance(proxy, str) or urlsplit(proxy).scheme not in {'http', 'https'} or not urlsplit(proxy).hostname:
        raise ValueError('An assigned HTTP proxy is required')
    session = requests.Session()
    session.trust_env = False
    session.headers.clear()
    session.headers.update(capture['headers'])
    session.proxies = {'http': proxy, 'https': proxy}
    for source in capture['cookies']:
        expires = source.get('expirationDate')
        cookie = requests.cookies.create_cookie(
            source['name'], source['value'], domain=source['domain'], path=source['path'],
            secure=bool(source.get('secure')), expires=int(expires) if expires is not None and not source.get('session') else None,
            rest={'HttpOnly': bool(source.get('httpOnly'))})
        cookie.domain_specified = not source.get('hostOnly', not source['domain'].startswith('.'))
        session.cookies.set_cookie(cookie)
    return session


def session_expired_text(text):
    return ('SU SESION HA CADUCADO POR PERMANECER DEMASIADO TIEMPO INACTIVA'
            in ' '.join(normalized(text).split()))


def needs_rendered_visibility(soup):
    if soup.select_one('link[rel~="stylesheet" i][href]'):
        return True
    css = '\n'.join(style.get_text() for style in soup.find_all('style'))
    return bool(re.search(r'@import\b|display\s*:\s*none\b|visibility\s*:\s*(?:hidden|collapse)\b', css, re.I))


def visible_text(soup):
    for element in list(soup.find_all(True)):
        if element.parent is None:
            continue
        style = element.get('style', '')
        if (element.has_attr('hidden') or element.get('aria-hidden', '').lower() == 'true'
                or {'hidden', 'd-none', 'visually-hidden', 'sr-only'}.intersection(element.get('class', []))
                or re.search(r'(?:^|;)\s*display\s*:\s*none\b', style, re.I)
                or re.search(r'(?:^|;)\s*visibility\s*:\s*(?:hidden|collapse)\b', style, re.I)
                or element.name in {'script', 'style', 'noscript', 'template'}):
            element.decompose()
    return soup.get_text(' ', strip=True)


def offered_options(soup, field):
    selector = f'select#{field}:not([disabled]) option[value]:not([disabled])'
    for option in soup.select(selector):
        if option.find_parent(['optgroup', 'fieldset'], disabled=True):
            continue
        value = option['value'].strip()
        label = ' '.join(option.get_text(' ', strip=True).split())
        if value not in {'', '0', '-1'} and label:
            yield label


def offered_date(label):
    for pattern in (r'(\d{4})-(\d{2})-(\d{2})', r'(\d{1,2})/(\d{1,2})/(\d{4})'):
        match = re.fullmatch(pattern, label)
        if match:
            parts = tuple(map(int, match.groups()))
            try:
                return date(*(parts if '-' in label else parts[::-1])).isoformat()
            except ValueError:
                return None
    return None


SLOT_EXACT = re.compile(r'\bD[IÍ]A\s*:?\s*(\d{1,2}/\d{1,2}/\d{4})\s+HORA\s*:?\s*((?:[01]?\d|2[0-3]):[0-5]\d)\b')
SLOT_DATE = re.compile(r'\b(?:\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})\b')
SLOT_TIME = re.compile(r'\b(?:[01]?\d|2[0-3]):[0-5]\d\b')


def slot_from_text(text):
    clean = normalized(' '.join(text.split()))
    exact = SLOT_EXACT.search(clean)
    if exact:
        day = offered_date(exact.group(1))
        if day:
            return day, exact.group(2).zfill(5)
    dates = SLOT_DATE.findall(clean)
    times = SLOT_TIME.findall(clean)
    if len(dates) != 1 or len(times) != 1:
        return None
    day = offered_date(dates[0])
    return (day, times[0].zfill(5)) if day else None


def offered_radio_slots(soup):
    for radio in soup.select('input[type="radio"][name="rdbCita" i]'):
        if radio.has_attr('disabled'):
            continue
        radio_id = radio.get('id')
        label = soup.find('label', attrs={'for': radio_id}) if radio_id else None
        label = label or radio.find_parent('label') or radio.parent
        if label is None or hidden(label) or hidden(radio):
            continue
        slot = slot_from_text(label.get_text(' ', strip=True))
        if slot:
            yield slot


def offered_calendar_slots(soup):
    for table in soup.select('#VistaMapa_Datatable, #CitaMAP_HORAS'):
        legacy_grid = table.get('id') == 'CitaMAP_HORAS'
        columns = {}
        for header in table.select('thead th'):
            if hidden(header):
                continue
            column = next((name for name in header.get('class', []) if re.fullmatch(r'colFecha\d+', name)), None)
            shown = re.search(r'\b\d{1,2}/\d{1,2}/\d{4}\b', header.get_text(' ', strip=True))
            day = offered_date(shown.group(0)) if shown else None
            if column and day:
                columns[column] = day
                if legacy_grid and header.get('colspan', '1') == '1':
                    columns[len(header.find_previous_siblings(['th', 'td']))] = day
        if not columns:
            continue
        for row in table.select('tbody > tr'):
            heading = row.find('th', recursive=False)
            if heading is None:
                continue
            label = heading.get_text(' ', strip=True)
            if not re.fullmatch(r'(?:[01]?\d|2[0-3]):[0-5]\d', label):
                continue
            time = label.zfill(5)
            for cell in row.find_all('td', recursive=False):
                column = next((name for name in cell.get('class', []) if name in columns), None)
                if column is None and legacy_grid and cell.get('colspan', '1') == '1':
                    column = len(cell.find_previous_siblings(['th', 'td']))
                if column not in columns or hidden(cell) or cell.get('aria-disabled', '').lower() == 'true':
                    continue
                free = any(
                    not hidden(link) and link.get('aria-disabled', '').lower() != 'true'
                    and (normalized(link.get_text(' ', strip=True)).strip() == 'LIBRE'
                         or (legacy_grid and re.fullmatch(r'HUECO\d+', link.get('id', ''))
                             and not link.get_text(' ', strip=True)))
                    for link in cell.select('a, button, [id^="HUECO"]'))
                if free:
                    yield columns[column], time


def hidden(element):
    for node in [element, *element.parents]:
        style = node.get('style', '')
        if (node.has_attr('hidden') or node.get('aria-hidden', '').lower() == 'true'
                or node.has_attr('disabled')
                or re.search(r'(?:^|;)\s*display\s*:\s*none\b', style, re.I)
                or re.search(r'(?:^|;)\s*visibility\s*:\s*(?:hidden|collapse)\b', style, re.I)):
            return True
    return False


def booking_evidence(soup):
    offices = list(dict.fromkeys(label for label in offered_options(soup, 'idSede') if
                   0 < len(label) <= 160 and re.search(r'[A-Za-zÀ-ÿ]', label)
                   and not normalized(label).startswith(('SELECCION', 'SELECT', 'ELIJA', 'CUALQUIER'))
                   and not re.search(r'@|\b[XYZ]\d{7}[A-Z]\b', label, re.I)))[:50]
    dates = {day for label in offered_options(soup, 'txtFecha') if (day := offered_date(label))}
    times = {label.zfill(5) for label in offered_options(soup, 'txtHora')
             if re.fullmatch(r'(?:[01]?\d|2[0-3]):[0-5]\d', label)}
    for day, time in (*offered_radio_slots(soup), *offered_calendar_slots(soup)):
        dates.add(day)
        times.add(time)
    dates = sorted(dates)[:50]
    times = sorted(times)[:50]
    stage = ('times_available' if times else 'dates_available' if dates else
             'office_selection_available' if offices else 'unknown')
    return {'stage': stage, 'offices': offices, 'dates': dates, 'times': times}


def assess_response(response, province):
    """Never treat a redirect, generic HTTP 200, or an earlier form as a result."""
    if response.status_code in {403, 429}:
        return 'blocked', None, None
    if 300 <= response.status_code < 400:
        return 'redirect', None, None
    if response.status_code != 200:
        return 'http_error', None, None
    try:
        availability_path(response.url, province)
    except ValueError:
        return 'attention', None, None
    content_type = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
    if content_type not in {'text/html', 'application/xhtml+xml'}:
        return 'attention', None, None
    soup = BeautifulSoup(response.text, 'html.parser')
    needs_rendering = needs_rendered_visibility(soup)
    text = visible_text(soup)
    page_text = normalized(text)
    if any(marker in page_text for marker in (*BLOCKED, 'ACCESS DENIED', 'ACCESO DENEGADO')) or challenge_present(page_text):
        return 'blocked', None, None
    if session_expired_text(text):
        return 'attention', None, 'session_expired'
    if (any(marker in page_text for marker in (*ERROR_TEXT, 'SE HA PRODUCIDO UN ERROR',
            'SESION CADUCADA', 'MANTENIMIENTO', 'MAINTENANCE', 'INTERNAL SERVER ERROR', 'SERVICE UNAVAILABLE'))
            or soup.select_one('#txtIdCitado, #sede, select[id^="tramiteGrupo"]')):
        return 'attention', None, None
    if needs_rendering:
        return 'attention', None, 'stylesheet_visibility'
    title = soup.title.get_text(' ', strip=True) if soup.title else ''
    evidence = booking_evidence(soup)
    if evidence['stage'] != 'unknown':
        return 'possible_slots', evidence, None
    result = classify_page(title, text, False)
    if result in {'no_slots', 'clave_only'}:
        return result, None, None
    return 'attention', None, None


def response_support_id(response):
    try:
        soup = BeautifulSoup(response.text, 'html.parser')
        return support_id(visible_text(soup))
    except (AttributeError, TypeError, ValueError):
        return None


def inspect_response(response, province):
    outcome, evidence, _ = assess_response(response, province)
    return outcome, evidence


def classify_response(response, province):
    return inspect_response(response, province)[0]


def verified_ca_bundle(verify):
    if verify is True:
        return True
    if isinstance(verify, (str, Path)) and str(verify):
        path = Path(verify).expanduser()
        if path.is_file():
            return str(path.resolve())
    raise ValueError('TLS verification requires True or an existing CA bundle file')


def tls_verify_code(error):
    pending = [error]
    visited = set()
    while pending and len(visited) < 20:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            code = getattr(current, 'verify_code', None)
            if type(code) is int:
                return code
        related = [getattr(current, key, None) for key in ('__cause__', '__context__', 'reason')]
        related.extend(getattr(current, 'args', ()))
        pending.extend(value for value in related if isinstance(value, BaseException))
    return None


def direct_check(payload, proxy, province, *, verify=True):
    """Return (sanitized evidence, raw response or None, private live session)."""
    capture = validate_capture(payload, province)
    ca_bundle = verified_ca_bundle(verify)
    session = build_session(capture, proxy)
    started = time.monotonic()
    record = {'outcome': 'transport_error', 'httpStatus': None, 'contentType': None,
              'responsePath': None, 'elapsedSecs': None, 'fieldCount': capture['fieldCount']}
    response = None
    try:
        response = session.post(capture['url'], data=capture['postData'].encode('utf-8'),
                                allow_redirects=False, timeout=45, verify=ca_bundle)
    except requests.RequestException as error:
        record['transportCategory'] = type(error).__name__
        verification_code = tls_verify_code(error)
        if verification_code is not None:
            record['tlsVerifyCode'] = verification_code
        record['elapsedSecs'] = round(time.monotonic() - started, 3)
        return record, response, session
    record.update(outcome=classify_response(response, province), httpStatus=response.status_code,
                  elapsedSecs=round(time.monotonic() - started, 3))
    content_type = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
    record['contentType'] = content_type if content_type in KNOWN_CONTENT_TYPES else 'other'
    try:
        record['responsePath'] = availability_path(response.url, province)
    except ValueError:
        record['responsePath'] = None
    return record, response, session
