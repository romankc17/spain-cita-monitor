"""One explicitly requested availability-form reuse experiment; no production loop."""

import hashlib
import re
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
import requests

from direct_http import (
    KNOWN_CONTENT_TYPES, availability_path, classify_response, tls_verify_code,
    validate_capture, verified_ca_bundle,
)
from http_flow import (
    MAX_DOCUMENT_BYTES, REQUEST_TIMEOUT_SECS, RequestDeadlineExpired,
    RequestDeadlineUnavailable, request_deadline,
)


COMPLETED_OUTCOMES = {'no_slots', 'clave_only'}
OPERATION_LINE = re.compile(
    r'Cod\.?\s*Oper\.?\s*:\s*(\S{1,512})\s+'
    r'(\d{2}/\d{2}/\d{4}\s+\d{2}:\d{2}:\d{2})\s*$', re.I)


class ResponseTooLarge(Exception):
    pass


def _operation(response):
    """Keep the opaque reference private, including in diagnostic records."""
    soup = BeautifulSoup(response.text, 'html.parser')
    matches = []
    for paragraph in soup.select('p'):
        match = OPERATION_LINE.fullmatch(' '.join(paragraph.get_text(' ', strip=True).split()))
        if match is None:
            continue
        try:
            observed = datetime.strptime(match.group(2), '%d/%m/%Y %H:%M:%S')
        except ValueError:
            continue
        matches.append((hashlib.sha256(match.group(1).encode()).digest(), observed))
    return matches[0] if len(matches) == 1 else None


def _http_date(response):
    try:
        value = parsedate_to_datetime(response.headers.get('Date', ''))
        return value.timestamp() if value.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _cached_response(response):
    age = response.headers.get('Age', '').strip()
    if age.isdigit() and int(age) > 0:
        return True
    return any(re.search(r'\b(?:HIT|STALE|UPDATING)\b', response.headers.get(header, ''), re.I)
               for header in ('X-Cache', 'X-Cache-Status', 'CF-Cache-Status'))


def freshness_evidence(previous, current):
    """Compare server-generated markers without disclosing their values."""
    old_operation, new_operation = _operation(previous), _operation(current)
    old_date, new_date = _http_date(previous), _http_date(current)
    changed = bool(old_operation and new_operation and old_operation[0] != new_operation[0])
    advanced = bool(old_operation and new_operation and new_operation[1] > old_operation[1])
    body_changed = hashlib.sha256(previous.content).digest() != hashlib.sha256(current.content).digest()
    cached = _cached_response(current)
    return {
        'previousOperationPresent': old_operation is not None,
        'currentOperationPresent': new_operation is not None,
        'operationReferenceChanged': changed,
        'operationTimeAdvanced': advanced,
        'bodyChanged': body_changed,
        'responseDateAdvanced': bool(old_date is not None and new_date is not None and new_date > old_date),
        'cachedResponse': cached,
        # The reference may stay stable within one session. An advanced embedded
        # operation time establishes a fresh document, not a fresh database read.
        'freshnessVerified': advanced and body_changed and not cached,
    }


def _validate_session(session):
    if not isinstance(session, requests.Session) or session.trust_env is not False:
        raise ValueError('The existing assigned-proxy session is required')
    proxies = session.proxies
    if set(proxies) != {'http', 'https'} or proxies['http'] != proxies['https']:
        raise ValueError('The existing session must retain one assigned proxy')
    try:
        parsed = urlsplit(proxies['https'])
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError('The existing session must retain one assigned proxy') from None
    if session.auth is not None or session.params:
        raise ValueError('The existing session has unexpected request overrides')
    retries = session.get_adapter('https://').max_retries
    if retries.total != 0:
        raise ValueError('Automatic retries are not allowed in this diagnostic')


def _read_body(response):
    declared = response.headers.get('Content-Length', '')
    if declared.isdigit() and int(declared) > MAX_DOCUMENT_BYTES:
        raise ResponseTooLarge
    chunks, size = [], 0
    for chunk in response.iter_content(chunk_size=8192):
        size += len(chunk)
        if size > MAX_DOCUMENT_BYTES:
            raise ResponseTooLarge
        chunks.append(chunk)
    response._content = b''.join(chunks)
    response._content_consumed = True


def _response_metadata(response, province):
    record = {'httpStatus': None, 'contentType': None, 'responsePath': None}
    if response is None:
        return record
    record['httpStatus'] = response.status_code
    content_type = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
    record['contentType'] = content_type if content_type in KNOWN_CONTENT_TYPES else 'other'
    try:
        record['responsePath'] = availability_path(response.url, province)
    except ValueError:
        pass
    return record


def reusable_repeat(capture, province, session, previous_response, *, verify=True):
    """POST the captured availability form once using the current cookie jar.

    The caller owns the endpoint lease, explicitly authorizes this experiment,
    and decides whether to run another bounded trial. This function neither
    prepares forms nor creates/closes the existing session. Any possible-slot
    response is returned for preservation regardless of freshness evidence.
    """
    validated = validate_capture(capture, province)
    ca_bundle = verified_ca_bundle(verify)
    _validate_session(session)
    if (not isinstance(previous_response, requests.Response)
            or classify_response(previous_response, province) not in COMPLETED_OUTCOMES):
        raise ValueError('A verified completed availability response is required before reuse')
    headers = {name: value for name, value in validated['headers'].items() if name.lower() != 'cookie'}
    for name in list(session.headers):
        if name.lower() == 'cookie':
            session.headers.pop(name)
    started = time.monotonic()
    response = None
    record = {'outcome': 'transport_error', 'reuseMode': 'same_availability_form',
              'fieldCount': validated['fieldCount'], 'sameHttpSession': True,
              'preparationRequests': 0, 'availabilityRequestAttempted': False,
              'freshnessVerified': False}
    try:
        with request_deadline():
            record['availabilityRequestAttempted'] = True
            response = session.post(validated['url'], data=validated['postData'].encode('utf-8'),
                                    headers=headers, allow_redirects=False, stream=True,
                                    timeout=REQUEST_TIMEOUT_SECS, verify=ca_bundle)
            _read_body(response)
        record['outcome'] = classify_response(response, province)
        if record['outcome'] in COMPLETED_OUTCOMES | {'possible_slots'}:
            record.update(freshness_evidence(previous_response, response))
    except RequestDeadlineUnavailable:
        record.update(outcome='attention', reason='deadline_unavailable')
    except RequestDeadlineExpired:
        record.update(reason='request_deadline')
    except ResponseTooLarge:
        record.update(outcome='attention', reason='response_too_large')
    except requests.RequestException as error:
        record['transportCategory'] = type(error).__name__
        verification_code = tls_verify_code(error)
        if verification_code is not None:
            record['tlsVerifyCode'] = verification_code
    finally:
        if response is not None:
            response.close()
    record.update(_response_metadata(response, province), elapsedSecs=round(time.monotonic() - started, 3))
    return record, response
