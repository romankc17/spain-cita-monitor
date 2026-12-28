"""Persist one browser API check per granted monitoring turn, without networking."""

import base64
import binascii
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

from direct_http import KNOWN_CONTENT_TYPES, assess_response, availability_path, direct_check, offered_date, response_support_id
from monitor_paths import ROOT
from monitor_settings import disabled_marker, lock_proxy_settings


MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_ENCODED_BYTES = ((MAX_DOCUMENT_BYTES + 2) // 3) * 4
RESULT_FIELDS = {'province', 'url', 'status', 'contentType', 'bodyBase64', 'elapsedMs', 'fieldCount'}
OUTCOMES = {'no_slots', 'clave_only', 'possible_slots', 'attention', 'blocked', 'http_error', 'redirect'}
VERIFIED_CA_BUNDLE = ROOT / 'tmp/direct-http-tls/verified-ca-bundle.pem'


class ApiCheckError(RuntimeError):
    """A fixed public error with an HTTP status; never includes request values."""

    def __init__(self, status, message):
        self.status = status
        self.message = message
        super().__init__(message)


def _private_bytes(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='wb', dir=path.parent, prefix=f'.{path.name}-', delete=False) as handle:
            temporary = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_private_json(path, value):
    _private_bytes(path, (json.dumps(value, indent=2) + '\n').encode('utf-8'))


def _positive_number(value):
    return type(value) in {int, float} and 0 < value <= 10**16 and math.isfinite(value)


def validate_result(payload, province, transport='browser_api'):
    if transport not in {'browser_api', 'python_http'}:
        raise ApiCheckError(400, 'Invalid API transport')
    if not isinstance(payload, dict) or set(payload) != RESULT_FIELDS or payload.get('province') != province:
        raise ApiCheckError(400, 'Invalid API result')
    url = payload['url']
    if not isinstance(url, str) or len(url) > 4096:
        raise ApiCheckError(400, 'Invalid API result URL')
    try:
        path = availability_path(url, province)
        if urlsplit(url).query:
            raise ValueError
    except ValueError:
        raise ApiCheckError(400, 'Invalid API result URL') from None
    status, content_type = payload['status'], payload['contentType']
    elapsed, fields, encoded = payload['elapsedMs'], payload['fieldCount'], payload['bodyBase64']
    if (type(status) is not int or not 100 <= status <= 599
            or not isinstance(content_type, str) or len(content_type) > 256
            or '\r' in content_type or '\n' in content_type
            or type(elapsed) not in {int, float} or not 0 <= elapsed <= 120000 or not math.isfinite(elapsed)
            or type(fields) is not int or not 1 <= fields <= 512
            or not isinstance(encoded, str) or len(encoded) > MAX_ENCODED_BYTES):
        raise ApiCheckError(400, 'Invalid API result metadata')
    try:
        body = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ApiCheckError(400, 'Invalid API response body') from None
    if len(body) > MAX_DOCUMENT_BYTES:
        raise ApiCheckError(400, 'API response body is too large')
    response = requests.Response()
    response.status_code = status
    response.url = url
    response.headers['Content-Type'] = content_type
    response._content = body
    response.encoding = requests.utils.get_encoding_from_headers(response.headers) or 'utf-8'
    media_type = content_type.split(';', 1)[0].strip().lower()
    outcome, evidence, reason = assess_response(response, province)
    record = {'outcome': outcome, 'httpStatus': status,
              'province': province, 'responsePath': path,
              'contentType': media_type if media_type in KNOWN_CONTENT_TYPES else 'other',
              'elapsedSecs': round(elapsed / 1000, 3), 'fieldCount': fields,
              'transport': transport, 'availabilityRequestAttempted': True}
    if evidence is not None:
        record['bookingEvidence'] = evidence
    if reason is not None:
        record['reason'] = reason
    if outcome == 'blocked':
        identifier = response_support_id(response)
        if identifier:
            record['supportId'] = identifier
    return record, body


class ApiCheckBridge:
    def __init__(self, controller, tag, ownership, proxy_directory, *, dashboard_alerts=False, proxy=None):
        self.controller = controller
        self.tag = tag
        self.ownership = ownership
        self.directory = Path(proxy_directory)
        self.dashboard_alerts = dashboard_alerts
        self.proxy = proxy
        self.verify = str(VERIFIED_CA_BUNDLE) if VERIFIED_CA_BUNDLE.is_file() else True
        self.attempt_path = self.directory / 'api-attempt.json'
        self.started_grant = None
        self.received_grant = None
        self.received_record = None
        self.executing_grant = None
        self.pending_render_body = None

    def _current(self, province, allow_found_self=False, allow_disabled=False):
        controller = self.controller
        status = controller.saved_statuses.get(self.tag, {})
        handle = self.ownership.handle
        found = controller.found_proxy
        if (handle is None or getattr(handle, 'closed', False) or self.ownership.endpoint != self.tag.partition('#')[0]
                or status.get('running') is not True or status.get('phase') != 'result'
                or status.get('preparingAt') or not _positive_number(status.get('pendingAt'))
                or not _positive_number(status.get('lastAttemptAt'))
                or not _positive_number(status.get('lastStart'))
                or status['lastAttemptAt'] < status['lastStart']
                or type(status.get('grantIndex')) is not int or status['grantIndex'] < 1
                or status.get('province') != province or status.get('assignedProvince') != province
                or self.tag in getattr(controller, 'retiring_tags', set())
                or (not allow_disabled and disabled_marker(controller.directory, self.tag).exists())
                or (found is not None and (not allow_found_self or found != self.tag))):
            raise ApiCheckError(409, 'No active API check grant')
        return status, (status['grantIndex'], status['lastAttemptAt'])

    def _read_attempt(self):
        try:
            data = json.loads(self.attempt_path.read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError):
            raise ApiCheckError(503, 'API attempt storage unavailable') from None
        if (not isinstance(data, dict) or set(data) != {'grantIndex', 'lastAttemptAt', 'province', 'state'}
                or type(data.get('grantIndex')) is not int or data['grantIndex'] < 1
                or not _positive_number(data.get('lastAttemptAt'))
                or not isinstance(data.get('province'), str) or data['province'] not in {'Madrid', 'Barcelona'}
                or not isinstance(data.get('state'), str) or data['state'] not in {'begun', 'received'}):
            raise ApiCheckError(503, 'API attempt storage unavailable')
        return data

    def begin(self, payload):
        if (not isinstance(payload, dict) or set(payload) != {'province'}
                or not isinstance(payload['province'], str) or payload['province'] not in {'Madrid', 'Barcelona'}):
            raise ApiCheckError(400, 'Invalid API attempt')
        try:
            with self.controller.lock, lock_proxy_settings(self.controller.directory):
                _, grant = self._current(payload['province'])
                previous = self._read_attempt()
                if previous and (previous['grantIndex'] >= grant[0] or previous['lastAttemptAt'] >= grant[1]):
                    raise ApiCheckError(409, 'API check already started')
                write_private_json(self.attempt_path, {'grantIndex': grant[0], 'lastAttemptAt': grant[1],
                              'province': payload['province'], 'state': 'begun'})
                self.started_grant = grant
                self.pending_render_body = None
                return {'granted': True}
        except OSError:
            raise ApiCheckError(503, 'API attempt storage unavailable') from None

    def result(self, payload, transport='browser_api'):
        province = payload.get('province') if isinstance(payload, dict) else None
        if not isinstance(province, str) or province not in {'Madrid', 'Barcelona'}:
            raise ApiCheckError(400, 'Invalid API result')
        record, body = validate_result(payload, province, transport)
        try:
            with self.controller.lock, lock_proxy_settings(self.controller.directory):
                status, grant = self._current(province, allow_disabled=True)
                previous = self._read_attempt()
                if (previous is None or previous['state'] != 'begun'
                        or (previous['grantIndex'], previous['lastAttemptAt']) != grant
                        or previous['province'] != province or self.received_grant == grant):
                    raise ApiCheckError(409, 'API result has no unused attempt')
                self.received_grant = grant
                possible = record['outcome'] == 'possible_slots'
                record.update(grantIndex=grant[0], lastAttemptAt=grant[1], observedAt=time.time())
                self.received_record = record
                if record.get('reason') == 'stylesheet_visibility':
                    self.pending_render_body = body
                if possible:
                    # Preserve the winner before any secondary artifact can fail.
                    self.controller.found_proxy = self.tag
                    evidence = record['bookingEvidence']
                    self.controller.report(self.tag, {**status, 'kind': 'possible_slots',
                        'bookingEvidence': {'stage': evidence['stage'], 'officeCount': len(evidence['offices']),
                                            'dates': evidence['dates'], 'times': evidence['times'],
                                            'observedAt': record['observedAt'], 'dashboardAlerts': self.dashboard_alerts},
                        'message': 'Possible appointment found; preserving the direct response for browser display.'})
                write_private_json(self.attempt_path, {**previous, 'state': 'received'})
                if possible:
                    self._preserve_possible_response(record, body)
                write_private_json(self.directory / 'api-last-result.json', record)
                return self._result_reply(record)
        except (OSError, ValueError):
            raise ApiCheckError(503, 'API result storage unavailable') from None

    def _preserve_possible_response(self, record, body):
        destination = self.directory / 'api-possible-slot'
        _private_bytes(destination / 'response.html', body)
        write_private_json(destination / 'response.json', record)

    @staticmethod
    def _result_reply(record):
        reply = {'outcome': record['outcome'], 'possibleSlots': record['outcome'] == 'possible_slots'}
        if record.get('reason') == 'stylesheet_visibility':
            reply['needsRender'] = True
        if record.get('supportId'):
            reply['supportId'] = record['supportId']
        return reply

    def finish_rendered(self, visible_options=None):
        with self.controller.lock:
            if self.pending_render_body is None:
                return
            status = self.controller.saved_statuses.get(self.tag, {})
            grant = (status.get('grantIndex'), status.get('lastAttemptAt'))
            outcome = status.get('kind')
            if (grant != self.received_grant or outcome not in {'no_slots', 'clave_only', 'possible_slots'}
                    or status.get('pendingAt') or status.get('preparingAt')
                    or (status.get('lastCheck') or 0) < grant[1]
                    or status.get('province') != self.received_record['province']):
                return
            record = {**self.received_record, 'outcome': outcome}
            record.pop('reason', None)
            if outcome == 'possible_slots':
                evidence = self._rendered_evidence(visible_options, record['observedAt'])
                self.controller.report(self.tag, {**status, 'bookingEvidence': evidence})
                record['bookingEvidence'] = evidence
                self._preserve_possible_response(record, self.pending_render_body)
            write_private_json(self.directory / 'api-last-result.json', record)
            self.received_record = record
            self.pending_render_body = None

    def _rendered_evidence(self, options, observed_at):
        options = options if isinstance(options, dict) else {}
        office_count = options.get('officeCount')
        office_count = min(50, max(0, office_count)) if type(office_count) is int else 0
        dates = options.get('dates')
        dates = sorted({day for value in dates[:50]
                        if isinstance(value, str) and (day := offered_date(value))}) if isinstance(dates, list) else []
        times = options.get('times')
        times = sorted({value for value in times[:50] if isinstance(value, str)
                        and re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', value)}) if isinstance(times, list) else []
        stage = ('times_available' if times else 'dates_available' if dates else
                 'office_selection_available' if office_count else 'unknown')
        return {'stage': stage, 'officeCount': office_count, 'dates': dates, 'times': times,
                'observedAt': observed_at, 'dashboardAlerts': self.dashboard_alerts}

    @staticmethod
    def _response_headers(response):
        raw = getattr(getattr(response, 'raw', None), 'headers', None)
        if raw is not None and hasattr(raw, 'getlist'):
            pairs = [(name, value) for name in raw.keys() for value in raw.getlist(name)]
        else:
            pairs = list(response.headers.items())
        stripped = {'content-encoding', 'content-length', 'transfer-encoding', 'connection', 'proxy-connection',
                    'proxy-authenticate', 'proxy-authorization', 'keep-alive', 'te', 'trailer', 'upgrade'}
        return [{'name': name, 'value': value} for name, value in pairs
                if name.lower() not in stripped and len(name) <= 256 and len(value) <= 65536
                and '\r' not in name + value and '\n' not in name + value][:128]

    def execute(self, payload):
        province = payload.get('province') if isinstance(payload, dict) else None
        if (not isinstance(payload, dict) or set(payload) != {'province', 'request', 'cookies'}
                or province not in {'Madrid', 'Barcelona'}):
            raise ApiCheckError(400, 'Invalid captured request')
        session = None
        owns_execution = False
        try:
            with self.controller.lock, lock_proxy_settings(self.controller.directory):
                _, grant = self._current(province)
                previous = self._read_attempt()
                if (previous is None or previous['state'] != 'begun'
                        or (previous['grantIndex'], previous['lastAttemptAt']) != grant
                        or previous['province'] != province or self.executing_grant is not None
                        or self.received_grant == grant):
                    raise ApiCheckError(409, 'API capture has no unused attempt')
                self.executing_grant = grant
                owns_execution = True
            if not self.proxy:
                raise ApiCheckError(503, 'Python transport is unavailable')
            result, response, session = direct_check(payload, self.proxy, province, verify=self.verify)
            if response is None:
                result.update(grantIndex=grant[0], lastAttemptAt=grant[1], observedAt=time.time(),
                              transport='python_http', availabilityRequestAttempted=True)
                with self.controller.lock, lock_proxy_settings(self.controller.directory):
                    previous = self._read_attempt()
                    if (previous is None or previous['state'] != 'begun'
                            or (previous['grantIndex'], previous['lastAttemptAt']) != grant):
                        raise ApiCheckError(409, 'API transport attempt changed')
                    self.received_grant = grant
                    self.received_record = result
                    write_private_json(self.attempt_path, {**previous, 'state': 'received'})
                    write_private_json(self.directory / 'api-last-result.json', result)
                return {'outcome': 'attention', 'possibleSlots': False, 'transportError': True}
            body = response.content
            reply = self.result({'province': province, 'url': response.url, 'status': response.status_code,
                                 'contentType': response.headers.get('Content-Type', ''),
                                 'bodyBase64': base64.b64encode(body).decode('ascii'),
                                 'elapsedMs': result['elapsedSecs'] * 1000,
                                 'fieldCount': result['fieldCount']}, transport='python_http')
            if not (reply['possibleSlots'] or reply.get('needsRender')):
                return reply
            return {**reply, 'response': {'url': response.url, 'status': response.status_code,
                        'contentType': response.headers.get('Content-Type', ''),
                        'bodyBase64': base64.b64encode(body).decode('ascii'),
                        'elapsedMs': result['elapsedSecs'] * 1000, 'fieldCount': result['fieldCount'],
                        'responseHeaders': self._response_headers(response)}}
        except ApiCheckError:
            raise
        except (ValueError, TypeError) as error:
            raise ApiCheckError(400, 'Invalid captured request') from error
        except OSError as error:
            raise ApiCheckError(503, 'Python transport storage failed') from error
        finally:
            if session is not None:
                session.close()
            with self.controller.lock:
                if owns_execution and self.executing_grant == grant:
                    self.executing_grant = None

    def state(self, payload):
        if (not isinstance(payload, dict) or set(payload) != {'province'}
                or not isinstance(payload['province'], str) or payload['province'] not in {'Madrid', 'Barcelona'}):
            raise ApiCheckError(400, 'Invalid API state request')
        try:
            with self.controller.lock, lock_proxy_settings(self.controller.directory):
                status, grant = self._current(payload['province'], allow_found_self=True, allow_disabled=True)
                previous = self._read_attempt()
                if (previous is None or (previous['grantIndex'], previous['lastAttemptAt']) != grant
                        or previous['province'] != payload['province']):
                    raise ApiCheckError(409, 'API result is not available')
                if self.controller.found_proxy == self.tag and status.get('kind') == 'possible_slots':
                    return {'outcome': 'possible_slots', 'possibleSlots': True}
                if self.received_grant == grant and self.received_record is not None:
                    record = self.received_record
                elif previous['state'] == 'received':
                    record = json.loads((self.directory / 'api-last-result.json').read_text())
                else:
                    raise ApiCheckError(409, 'API result is not available')
                if (not isinstance(record, dict) or record.get('province') != payload['province']
                        or (record.get('grantIndex'), record.get('lastAttemptAt')) != grant
                        or not isinstance(record.get('outcome'), str) or record['outcome'] not in OUTCOMES):
                    raise ApiCheckError(503, 'API result storage unavailable')
                return self._result_reply(record)
        except (OSError, ValueError, TypeError):
            raise ApiCheckError(503, 'API result storage unavailable') from None
