"""One browser-context availability fetch, with one optional same-menu repeat."""

import argparse
import fcntl
import json
import logging
import math
import os
import secrets
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from direct_http import KNOWN_CONTENT_TYPES, availability_path, classify_response, session_expired_text, validate_capture
from direct_probe import DiagnosticController, choose_proxy, private_json, record_outcome
from http_flow import MAX_DOCUMENT_BYTES
from http_reuse_probe import freshness_evidence
from monitor_dashboard import MonitorControl
from proxy_monitor import BrowserSession, Controller, ROOT, StatusHandler


ERRORS = {'unexpected_menu', 'invalid_form', 'file_field', 'fetch_failed', 'invalid_response',
          'response_too_large', 'debugger_failed'}
RESPONSE_HEADERS = {'Date', 'Age', 'Cache-Control', 'X-Cache', 'X-Cache-Status', 'CF-Cache-Status'}


def validate_browser_result(payload, province):
    if not isinstance(payload, dict) or payload.get('province') != province:
        raise ValueError('Invalid browser fetch result')
    attempted = payload.get('availabilityRequestAttempted')
    if type(attempted) is not bool:
        raise ValueError('Invalid browser fetch attempt')
    if 'error' in payload:
        if payload['error'] not in ERRORS:
            raise ValueError('Invalid browser fetch error')
        return {'outcome': 'transport_error' if payload['error'] in {'fetch_failed', 'debugger_failed'} else 'attention',
                'reason': payload['error'], 'availabilityRequestAttempted': attempted,
                'browserContextFetch': True}, None
    url = payload.get('url')
    if not isinstance(url, str):
        raise ValueError('Invalid browser response URL')
    path = availability_path(url, province)
    status, body, content_type = (payload.get(key) for key in ('status', 'body', 'contentType'))
    elapsed, fields = payload.get('elapsedMs'), payload.get('fieldCount')
    if 'formValuesSameAsFirst' in payload and type(payload['formValuesSameAsFirst']) is not bool:
        raise ValueError('Invalid browser form comparison')
    if (type(status) is not int or not 100 <= status <= 599 or not attempted
            or not isinstance(body, str) or len(body.encode('utf-8')) > MAX_DOCUMENT_BYTES
            or not isinstance(content_type, str) or len(content_type) > 256
            or type(elapsed) not in {int, float} or not math.isfinite(elapsed) or not 0 <= elapsed <= 120000
            or type(fields) is not int or not 1 <= fields <= 512):
        raise ValueError('Invalid browser response metadata')
    headers = payload.get('responseHeaders', {})
    if not isinstance(headers, dict) or set(headers) - RESPONSE_HEADERS or any(
            not isinstance(value, str) or len(value) > 1024 or '\r' in value or '\n' in value
            for value in headers.values()):
        raise ValueError('Invalid browser response headers')
    validate_capture({'request': {'url': url, 'method': 'POST', 'headers': {}, 'postData': 'probe=1'},
                      'cookies': payload.get('cookies', [])}, province)
    response = requests.Response()
    response.url = url
    response.status_code = status
    response.encoding = 'utf-8'
    response.headers.update(headers)
    response.headers['Content-Type'] = content_type
    response._content = body.encode('utf-8')
    media_type = content_type.split(';', 1)[0].strip().lower()
    record = {'outcome': classify_response(response, province), 'httpStatus': status,
            'contentType': media_type if media_type in KNOWN_CONTENT_TYPES else 'other',
            'responsePath': path, 'elapsedSecs': round(elapsed / 1000, 3), 'fieldCount': fields,
            'availabilityRequestAttempted': True, 'browserContextFetch': True}
    if 'formValuesSameAsFirst' in payload:
        record['formValuesSameAsFirst'] = payload['formValuesSameAsFirst']
    if record['outcome'] == 'attention' and session_expired_text(BeautifulSoup(body, 'html.parser').get_text(' ', strip=True)):
        record['reason'] = 'session_expired'
    return record, response


def preserve_result(runtime, tag, response, cookies, profile):
    directory = runtime / 'browser-fetch-possible-slot'
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    health_path = runtime / 'health.json'
    health = json.loads(health_path.read_text()) if health_path.exists() else {}
    health.update(running=False, generatedAt=time.time(), possibleSlotProxy=tag, openProxySupported=False)
    health.setdefault('proxies', {}).setdefault(tag, {}).update(
        mode='possible_slots', browserAlive=False, transport='browser_fetch')
    private_json(health_path, health)
    with os.fdopen(os.open(directory / 'response.html', os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), 'wb') as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(response.content)
    private_json(directory / 'session.json', {'cookies': cookies, 'profile': str(profile)})


def preserve_browser_response(runtime, attempt, response):
    if type(attempt) is not int or attempt not in {1, 2}:
        raise ValueError('Invalid browser response attempt')
    directory = runtime / 'browser-fetch-responses'
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    path = directory / f'attempt-{attempt}.html'
    with os.fdopen(os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), 'wb') as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(response.content)


class BrowserFetchHandler(StatusHandler):
    def do_POST(self):
        if self.path not in {'/browser-fetch-probe', '/browser-fetch-repeat'}:
            return super().do_POST()
        if not self.authorized_origin() or not secrets.compare_digest(
                self.headers.get('Authorization', ''), f'Bearer {self.server.token}'):
            self.reply(403, {'error': 'Unauthorized diagnostic'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 14 * 1024 * 1024:
                raise ValueError
            payload = json.loads(self.rfile.read(length))
            with self.server.probe_lock:
                reply, complete = self.receive_result(payload)
        except (ValueError, TypeError, KeyError):
            self.reply(400, {'error': 'Invalid browser diagnostic'})
            return
        except OSError:
            self.server.probe_error = True
            self.reply(503, {'error': 'Diagnostic persistence failed'})
            self.server.probe_event.set()
            return
        self.reply(200, reply)
        if complete:
            self.server.probe_event.set()

    def receive_result(self, payload):
        server = self.server
        controller, tag = server.probe_controller, server.probe_tag
        status = controller.saved_statuses.get(tag, {})
        province = status.get('province')
        if self.path == '/browser-fetch-repeat':
            if (payload != {'province': province} or len(server.probe_records) != 1
                    or server.probe_records[0]['outcome'] not in {'no_slots', 'clave_only'}
                    or server.probe_repeat_granted or not server.probe_repeat_enabled
                    or server.probe_repeat_not_before is None
                    or time.monotonic() < server.probe_repeat_not_before):
                raise ValueError
            granted = controller.acquire_repeat(tag, province)
            server.probe_repeat_granted = granted
            if not granted:
                server.probe_capture = {'results': server.probe_records}
            return {'granted': granted}, not granted
        if (not status.get('pendingAt') or len(server.probe_records) >= 2
                or (server.probe_records and not server.probe_repeat_granted)):
            raise ValueError
        record, response = validate_browser_result(payload, province)
        if server.probe_response is not None and response is not None:
            record.update(freshness_evidence(server.probe_response, response))
        record.update(province=province, observedAt=time.time(),
                      attempt=len(server.probe_records) + 1, exclusiveProxyLease=True)
        server.probe_records.append(record)
        server.probe_response = response
        if record['outcome'] == 'possible_slots':
            controller.found_proxy = tag
        unverified_repeat = (record['attempt'] > 1 and record['outcome'] in {'no_slots', 'clave_only'}
                             and not record.get('freshnessVerified'))
        record_outcome(controller, tag, {'outcome': 'unverified_result'} if unverified_repeat else record)
        if record['outcome'] == 'possible_slots':
            preserve_result(controller.directory, tag, response, payload.get('cookies', []), server.probe_profile)
        if response is not None:
            preserve_browser_response(controller.directory, record['attempt'], response)
        private_json(controller.directory / 'browser-fetch-trial.json', {'results': server.probe_records})
        logging.info('Browser-context fetch %s: %s', record['attempt'], record['outcome'])
        repeat = (len(server.probe_records) == 1 and server.probe_repeat_enabled
                  and record['outcome'] in {'no_slots', 'clave_only'})
        if repeat:
            server.probe_repeat_not_before = time.monotonic() + server.probe_repeat_delay_seconds
            logging.info('Browser-context repeat eligible in %ss', server.probe_repeat_delay_seconds)
        if not repeat:
            server.probe_capture = {'results': server.probe_records}
        return {'received': True, **({'repeatAfterMs': server.probe_repeat_delay_seconds * 1000} if repeat else {})}, not repeat


def install_browser_probe(extension, worker_name, ignore_local_cooldown=False):
    manifest_path = extension / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest['permissions'] = list(dict.fromkeys([*manifest['permissions'], 'debugger']))
    manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
    worker_path = extension / worker_name
    worker = worker_path.read_text()
    submit = ('await chrome.tabs.sendMessage(tab.id, {type: "submit-parked-menu",\n'
              '        trustedInput: !!(RUNNER?.sharedBrowser && chrome.debugger)}, {documentId: current.menuDocumentId})')
    if submit not in worker:
        raise ValueError('The prepared-menu submission hook changed')
    worker = worker.replace(submit, 'await browserFetchCheck(tab, current)', 1)
    if ignore_local_cooldown:
        startup = 'current = {...current, startupId: RUNNER.startupId, tabId: null, pendingAt: null, preparingAt: null,'
        if startup not in worker:
            raise ValueError('The diagnostic startup hook changed')
        worker = worker.replace(startup, startup + ' retryAt: null,', 1)
    worker_path.write_text(worker + '\n' + (ROOT / 'chrome-monitor/browser-fetch-probe.js').read_text())


class BrowserFetchSession(BrowserSession):
    def __init__(self, *args, repeat_checks=0, repeat_delay=3, **kwargs):
        self.repeat_checks = repeat_checks
        self.repeat_delay = repeat_delay
        super().__init__(*args, **kwargs)

    def start_owned_browser(self):
        super().start_owned_browser()
        self.server.probe_event = threading.Event()
        self.server.probe_lock = threading.Lock()
        self.server.probe_capture = None
        self.server.probe_error = False
        self.server.probe_controller = self.controller
        self.server.probe_tag = self.tag
        self.server.probe_records = []
        self.server.probe_response = None
        self.server.probe_repeat_enabled = self.repeat_checks == 1
        self.server.probe_repeat_granted = False
        self.server.probe_repeat_delay_seconds = self.repeat_delay
        self.server.probe_repeat_not_before = None
        self.server.probe_profile = self.directory / 'profile'
        self.server.RequestHandlerClass = BrowserFetchHandler
        if isinstance(self.controller, DiagnosticController):
            self.server.countdown_reset = lambda: None


def wait_browser_result(session, deadline):
    previous_phase = None
    while time.monotonic() < deadline:
        if session.server.probe_event.wait(timeout=1):
            if session.server.probe_error:
                raise RuntimeError('The browser result could not be persisted')
            return session.server.probe_capture
        # Fetch results publish attention before the authenticated reply and
        # completion event. Let that handler finish before closing its browser.
        with session.server.probe_lock:
            has_result = bool(session.server.probe_records)
            status = session.controller.saved_statuses.get(session.tag, {})
        phase = status.get('phase')
        if phase != previous_phase:
            logging.info('Trial browser phase: %s', phase or 'waiting')
            previous_phase = phase
        if not has_result:
            started = status.get('lastStart') or 0
            attempted = max(status.get('lastPreparationAt') or 0, status.get('lastAttemptAt') or 0)
            current_attempt = (started > 0 and attempted >= started) or (
                isinstance(session.controller, DiagnosticController) and session.controller.preparation_granted)
            if (status.get('kind') == 'possible_slots' or status.get('running') is False
                    or (status.get('kind') == 'attention' and current_attempt)):
                raise RuntimeError('The browser preparation ended before a fetch result')
        if session.process.poll() is not None:
            raise RuntimeError('The trial browser closed before its result was received')
    raise TimeoutError('The browser-context diagnostic exceeded its time limit')


def run_browser_probe(runtime, requested, timeout=240, ignore_local_cooldown=False, repeat_checks=0, repeat_delay=3):
    if not isinstance(requested, str) or not requested or type(timeout) is not int or timeout < 1:
        raise ValueError('Choose an explicit proxy and positive diagnostic timeout')
    if type(repeat_checks) is not int or repeat_checks not in {0, 1}:
        raise ValueError('Choose at most one browser-context repeat')
    if type(repeat_delay) is not int or repeat_delay not in {3, 300}:
        raise ValueError('Choose a 3- or 300-second repeat delay')
    if repeat_checks and timeout <= repeat_delay:
        raise ValueError('The diagnostic timeout must exceed the repeat delay')
    if repeat_checks and not ignore_local_cooldown:
        raise ValueError('A repeat requires the explicit diagnostic timer override')
    runtime = Path(runtime).resolve()
    control = MonitorControl(runtime)
    before = Controller(runtime, prepare_ahead=True)
    if before.found_proxy:
        raise ValueError('A possible-slot result requires review')
    tag, proxy = choose_proxy(runtime, before.saved_statuses, requested, ignore_local_cooldown)
    was_running = control.owned_pid() is not None
    session = process_lock = None
    result = {'outcome': 'preparation_failed', 'browserContextFetch': True,
              'proxyPort': urlparse(proxy).port, 'results': []}
    try:
        if was_running:
            logging.info('%s', control.act('stop'))
            deadline = time.monotonic() + 60
            while control.owned_pid() is not None:
                if time.monotonic() >= deadline:
                    raise TimeoutError('The owned monitor did not stop')
                time.sleep(0.5)
        process_lock = (runtime / 'monitor.pid').open('a+')
        fcntl.flock(process_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        controller = DiagnosticController(runtime, tag, repeat_checks) if ignore_local_cooldown else Controller(runtime, prepare_ahead=True)
        if controller.found_proxy:
            raise ValueError('A possible slot was reported during shutdown')
        controller.proxy_order = [tag]
        controller.ready_tags = {tag}
        setup = lambda extension, worker: install_browser_probe(extension, worker, ignore_local_cooldown)
        session = BrowserFetchSession(proxy, control.binary, runtime, 300, controller,
                                      province=controller.province, extension_setup=setup,
                                      repeat_checks=repeat_checks, repeat_delay=repeat_delay)
        session.start()
        captured = wait_browser_result(session, time.monotonic() + timeout)
        result.update(captured)
        result['outcome'] = result['results'][-1]['outcome']
    except (OSError, ValueError, RuntimeError, TimeoutError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        result['errorCategory'] = type(error).__name__
        if session:
            result['results'] = session.server.probe_records if session.server else []
            if session.controller.found_proxy:
                result['outcome'] = 'possible_slots'
            else:
                saved = session.controller.saved_statuses.get(tag, {})
                if saved.get('pendingAt') or saved.get('preparingAt'):
                    record_outcome(session.controller, tag, {'outcome': 'diagnostic_failed'})
        logging.error('Browser-context diagnostic stopped (%s)', type(error).__name__)
    finally:
        cleaned_up = False
        try:
            if session:
                session.close()
            cleaned_up = True
        finally:
            if process_lock:
                process_lock.close()
        possible = Controller(runtime).found_proxy or (session and session.controller.found_proxy)
        if cleaned_up and was_running and not possible:
            logging.info('%s', control.act('start'))
        elif possible:
            logging.warning('Possible slot preserved privately; monitor stays paused without a booking-browser handoff')
    private_json(runtime / 'browser-fetch-trial.json', result)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dir', type=Path, default=ROOT / 'tmp/proxy-monitor-madrid')
    parser.add_argument('--proxy', required=True, metavar='HOST:PORT')
    parser.add_argument('--timeout', type=int)
    parser.add_argument('--ignore-local-cooldown', action='store_true')
    parser.add_argument('--repeat-checks', type=int, choices=[0, 1], default=0)
    parser.add_argument('--repeat-delay', type=int, choices=[3, 300], default=3)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    timeout = args.timeout if args.timeout is not None else 600 if args.repeat_delay == 300 else 240
    print(json.dumps(run_browser_probe(args.runtime_dir, args.proxy, timeout,
                                       args.ignore_local_cooldown, args.repeat_checks, args.repeat_delay), indent=2))
