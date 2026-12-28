"""One scheduled direct HTTP trial, with Chrome stopped before the request."""

import argparse
import fcntl
import json
import logging
import os
import re
import secrets
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from cita_monitor import load_proxies
from direct_http import direct_check, validate_capture
from http_flow import HttpFlow, HttpFlowError
from monitor_dashboard import MonitorControl
from monitor_settings import disabled_marker, lock_proxy_settings, read_countdown_reset, try_manual_check
from proxy_monitor import BrowserSession, Controller, StatusHandler, ROOT


class CaptureHandler(StatusHandler):
    def do_POST(self):
        if self.path != '/direct-probe':
            return super().do_POST()
        if not self.authorized_origin() or not secrets.compare_digest(
                self.headers.get('Authorization', ''), f'Bearer {self.server.token}'):
            self.reply(403, {'error': 'Unauthorized capture'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 262144:
                raise ValueError
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError
            if payload == {'error': 'capture_failed'}:
                self.server.probe_error = True
            else:
                status = self.server.probe_controller.saved_statuses[self.server.probe_tag]
                if not status.get('pendingAt') or payload.get('province') != status.get('province'):
                    raise ValueError
                validate_capture(payload, status['province'])
                if self.server.probe_capture is not None:
                    self.reply(409, {'error': 'Request already captured'})
                    return
                self.server.probe_capture = payload
        except (ValueError, TypeError, KeyError):
            self.reply(400, {'error': 'Invalid capture'})
            return
        self.reply(200, {'captured': True})
        self.server.probe_event.set()


def install_probe(extension, worker_name, ignore_local_cooldown=False):
    manifest_path = extension / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest['permissions'] += ['debugger', 'cookies']
    manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
    worker_path = extension / worker_name
    worker = worker_path.read_text()
    submit = ('await chrome.tabs.sendMessage(tab.id, {type: "submit-parked-menu",\n'
              '        trustedInput: !!(RUNNER?.sharedBrowser && chrome.debugger)}, {documentId: current.menuDocumentId})')
    if submit not in worker:
        raise ValueError('The prepared-menu submission hook changed')
    worker = worker.replace(submit, 'await captureDirectRequest(tab, current)', 1)
    if ignore_local_cooldown:
        startup = 'current = {...current, startupId: RUNNER.startupId, tabId: null, pendingAt: null, preparingAt: null,'
        if startup not in worker:
            raise ValueError('The diagnostic startup hook changed')
        worker = worker.replace(startup, startup + ' retryAt: null,', 1)
    worker_path.write_text(worker + '\n' + (ROOT / 'chrome-monitor/direct-probe.js').read_text())


class DiagnosticController(Controller):
    """Explicit, one-shot timer override; production cooldowns stay persisted."""

    def __init__(self, directory, tag, repeat_limit=0):
        if type(repeat_limit) is not int or not 0 <= repeat_limit <= 3:
            raise ValueError('Choose at most three diagnostic repeat checks')
        super().__init__(directory, prepare_ahead=True)
        self.diagnostic_tag = tag
        self.original_deadlines = {key: self.saved_statuses.get(tag, {}).get(key) or 0
                                   for key in ('retryAt', 'quarantineUntil')}
        self.preparation_granted = False
        self.check_granted = False
        self.repeat_limit = repeat_limit
        self.repeats_granted = 0

    def report(self, tag, status):
        if tag == self.diagnostic_tag:
            # Applying a pending reset inside Controller.report would otherwise
            # clear the production cooldown that this diagnostic must retain.
            reset = read_countdown_reset(self.directory)
            status = {**status, 'retryAt': max(status.get('retryAt') or 0,
                                              self.original_deadlines['retryAt']) or None,
                      'resetAppliedAt': max(status.get('resetAppliedAt') or 0, reset['requestedAt'])}
        super().report(tag, status)

    def diagnostic_grant(self, tag, *, prepared_province=None):
        with self.lock, lock_proxy_settings(self.directory):
            now = round(time.time() * 1000)
            denied = {'granted': False, 'retryAt': now + 30000}
            previous = self.saved_statuses.get(tag, {})
            checking = prepared_province is not None
            if (tag != self.diagnostic_tag or self.found_proxy or tag in self.retiring_tags
                    or previous.get('running') is False or previous.get('pendingAt') or previous.get('preparingAt')
                    or disabled_marker(self.directory, tag).exists()
                    or (self.check_granted if checking else self.preparation_granted)):
                return denied
            province = self.next_province()
            if checking and (not self.preparation_granted or prepared_province != province
                             or not self.prepared_menu(previous, now, province)):
                return denied
            with try_manual_check(self.directory, tag) as available:
                if not available:
                    return denied
            if checking:
                grant_index = max((row.get('grantIndex', 0) for row in self.saved_statuses.values()), default=0) + 1
                self.report(tag, {**previous, 'checks': previous.get('checks', 0),
                    'lastAttemptAt': now, 'grantIndex': grant_index, 'assignedProvince': province, 'pendingAt': now})
                self.request_path(tag).unlink(missing_ok=True)
                self.check_granted = True
            else:
                self.report(tag, {**previous, 'checks': previous.get('checks', 0), 'kind': 'checking',
                    'preparingAt': now, 'pendingAt': None, 'lastPreparationAt': now,
                    'province': province, 'phase': 'province', 'warmUntil': None})
                self.preparation_granted = True
            logging.info('One-shot diagnostic %s granted with local timers waived', 'check' if checking else 'preparation')
            return {'granted': True, 'province': province}

    def acquire_preparation(self, tag, interval, gap):
        return self.diagnostic_grant(tag)

    def acquire_turn(self, tag, interval, gap, prepared_province=None):
        if prepared_province is None:
            return {'granted': False, 'retryAt': round(time.time() * 1000) + 30000}
        return self.diagnostic_grant(tag, prepared_province=prepared_province)

    def acquire_repeat(self, tag, province):
        """Grant a bounded explicit experiment; retain its real production cooldown."""
        with self.lock, lock_proxy_settings(self.directory):
            previous = self.saved_statuses.get(tag, {})
            if (tag != self.diagnostic_tag or not self.check_granted or self.found_proxy
                    or self.repeats_granted >= self.repeat_limit or tag in self.retiring_tags
                    or previous.get('running') is not True or previous.get('pendingAt')
                    or previous.get('preparingAt') or previous.get('province') != province
                    or disabled_marker(self.directory, tag).exists()):
                return False
            with try_manual_check(self.directory, tag) as available:
                if not available:
                    return False
            now = round(time.time() * 1000)
            self.report(tag, {**previous, 'pendingAt': now, 'lastAttemptAt': now,
                              'message': 'Testing a repeated availability POST without form navigation.'})
            self.repeats_granted += 1
            return True


class ProbeSession(BrowserSession):
    def start_owned_browser(self):
        super().start_owned_browser()
        self.server.probe_event = threading.Event()
        self.server.probe_capture = None
        self.server.probe_error = False
        self.server.probe_controller = self.controller
        self.server.probe_tag = self.tag
        self.server.RequestHandlerClass = CaptureHandler
        if isinstance(self.controller, DiagnosticController):
            self.server.countdown_reset = lambda: None


def stop_browser_keep_lease(session):
    if session.process:
        session.process.terminate()
        try:
            session.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            session.process.kill()
            session.process.wait(timeout=5)
        session.process = None
    if session.server:
        session.server.shutdown()
        session.server.server_close()
        session.server = None
    if session.ownership.handle is None:
        raise RuntimeError('Exclusive proxy ownership was lost')


def choose_proxy(runtime, statuses, requested=None, ignore_local_cooldown=False):
    if ignore_local_cooldown and not requested:
        raise ValueError('The timer override requires an explicitly selected proxy')
    now = time.time() * 1000
    candidates = []
    for proxy in load_proxies(ROOT / 'proxies.txt'):
        parsed = urlparse(proxy)
        tag = f'{parsed.hostname}:{parsed.port}'
        status = statuses.get(tag, {})
        if requested and requested != tag:
            continue
        if (disabled_marker(runtime, tag).exists() or status.get('kind') == 'possible_slots' or status.get('running') is False):
            continue
        if not ignore_local_cooldown and ((status.get('retryAt') or 0) > now or (status.get('quarantineUntil') or 0) > now):
            continue
        if status.get('checks', 0) and not status.get('pendingAt') and not status.get('preparingAt'):
            candidates.append((status.get('lastCheck') or 0, tag, proxy))
    if not candidates:
        raise ValueError('No previously successful idle proxy is eligible for this trial')
    _, tag, proxy = max(candidates)
    return tag, proxy


def private_json(path, value):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), 'w') as handle:
        json.dump(value, handle, indent=2)
        handle.write('\n')


def wait_capture(session, deadline):
    previous_phase = None
    while time.monotonic() < deadline:
        if session.server.probe_event.wait(timeout=1):
            if session.server.probe_error:
                raise RuntimeError('The browser could not capture the outgoing request')
            return session.server.probe_capture
        status = session.controller.saved_statuses.get(session.tag, {})
        phase = status.get('phase')
        if phase != previous_phase:
            logging.info('Trial browser phase: %s', phase or 'waiting')
            previous_phase = phase
        started = status.get('lastStart') or 0
        attempted = max(status.get('lastPreparationAt') or 0, status.get('lastAttemptAt') or 0)
        current_attempt = (started > 0 and attempted >= started) or (
            isinstance(session.controller, DiagnosticController) and session.controller.preparation_granted)
        # Chrome restores the previous status before its first startup alarm.
        # Only a failure after this browser's grant belongs to this diagnostic.
        if (status.get('kind') == 'possible_slots' or status.get('running') is False
                or (status.get('kind') == 'attention' and current_attempt)):
            raise RuntimeError('The browser preparation ended before request capture')
        if session.process.poll() is not None:
            raise RuntimeError('The trial browser closed before request capture')
    raise TimeoutError('The scheduled trial did not become ready within its time limit')


def record_outcome(controller, tag, result):
    previous = controller.saved_statuses[tag]
    outcome = result['outcome']
    successful = outcome in {'no_slots', 'clave_only', 'possible_slots'}
    controller.report(tag, {**previous, 'pendingAt': None, 'preparingAt': None,
        'phase': None, 'warmUntil': None, 'running': outcome != 'possible_slots',
        'kind': 'possible_slots' if outcome == 'possible_slots' else 'checking' if successful else 'attention',
        'retryAt': None if successful else max(previous.get('retryAt') or 0, round(time.time() * 1000) + 300000),
        'message': f'Direct HTTP diagnostic outcome: {outcome}; normal monitor counts preserved.'})


def reprepare_http(capture, proxy, province, verify, http_session, result_response=None):
    """Test only fresh HTTP preparation with the browser-established cookie jar."""
    started = time.monotonic()
    try:
        user_agent = next((value for name, value in capture['request']['headers'].items()
                           if name.lower() == 'user-agent'), None)
        flow = HttpFlow(proxy, province, verify=verify, user_agent=user_agent, session=http_session)
        if result_response is not None:
            record = flow.prepare_from_result(result_response)
        else:
            roster = json.loads((ROOT / 'applicants.json').read_text())
            applicant = next(row for row in roster if isinstance(row, dict) and row.get('province_code') == 8)
            record = flow.prepare(applicant)
    except HttpFlowError as error:
        record = error.record
    except (OSError, ValueError, TypeError, KeyError, StopIteration) as error:
        record = {'outcome': 'attention', 'reason': 'http_preparation_unavailable',
                  'errorCategory': type(error).__name__}
    return {**record, 'elapsedSecs': round(time.monotonic() - started, 3),
            'sameHttpSession': True, 'availabilityRequestAttempted': False}


def preserve_return_page(runtime, response):
    """Keep the current result private; expose only static navigation function names."""
    directory = runtime / 'direct-http-return-trial'
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    with os.fdopen(os.open(directory / 'response.html', os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), 'wb') as handle:
        handle.write(response.content)
    soup = BeautifulSoup(response.text, 'html.parser')
    handlers = set()
    for button in soup.select('input[type="button"][onclick], button[onclick]'):
        match = re.fullmatch(r'\s*([A-Za-z_][A-Za-z0-9_]*)\(\s*\)\s*;?\s*', button['onclick'])
        if match:
            handlers.add(match.group(1))
    return sorted(handlers)


def preserve_possible_slot(runtime, response, http_session, winner=None):
    health_path = runtime / 'health.json'
    health = json.loads(health_path.read_text()) if health_path.exists() else {}
    if winner:
        health.update(running=False, generatedAt=time.time(), possibleSlotProxy=winner, openProxySupported=False)
        for tag, row in health.setdefault('proxies', {}).items():
            row.update(mode='possible_slots' if tag == winner else 'stopped', browserAlive=False)
        health['proxies'].setdefault(winner, {}).update(mode='possible_slots', browserAlive=False, transport='http')
        private_json(health_path, health)
    directory = runtime / 'direct-http-possible-slot'
    directory.mkdir(mode=0o700, exist_ok=True)
    with os.fdopen(os.open(directory / 'response.html', os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), 'wb') as handle:
        handle.write(response.content)
    private_json(directory / 'session.json', {'cookies': [cookie.__dict__ for cookie in http_session.cookies]})


def wait_repeat_interval(controller, tag, seconds):
    deadline = time.monotonic() + seconds
    logging.info('Waiting %ss before the next same-session diagnostic POST', seconds)
    while time.monotonic() < deadline:
        if controller.found_proxy or disabled_marker(controller.directory, tag).exists():
            raise RuntimeError('Diagnostic stopped by monitor settings')
        time.sleep(max(0, min(1, deadline - time.monotonic())))


def run_repeated_checks(controller, tag, capture, province, http_session, response, verify, count, interval=None):
    from http_reuse_probe import reusable_repeat
    records = []
    final_record = None
    delays = (interval,) * count if interval is not None else (3, 10, 300)[:count]
    for index, seconds in enumerate(delays, start=1):
        wait_repeat_interval(controller, tag, seconds)
        if not controller.acquire_repeat(tag, province):
            raise RuntimeError('Diagnostic repeat was not granted')
        record, response = reusable_repeat(capture, province, http_session, response, verify=verify)
        record.update(repeat=index, waitSeconds=seconds, observedAt=time.time(),
                      exclusiveProxyLease=True, browserUsed=False)
        records.append(record)
        final_record = record
        successful = record['outcome'] in {'no_slots', 'clave_only'}
        reported = {'outcome': 'unverified_result'} if successful and not record.get('freshnessVerified') else record
        if record['outcome'] == 'possible_slots':
            controller.found_proxy = tag
        record_outcome(controller, tag, reported)
        if record['outcome'] == 'possible_slots':
            preserve_possible_slot(controller.directory, response, http_session, tag)
        private_json(controller.directory / 'direct-http-repeat-trial.json', {'repeatedChecks': records})
        logging.info('Repeat %s: %s; fresh document evidence: %s', index, record['outcome'], record.get('freshnessVerified'))
        if not successful or not record.get('freshnessVerified'):
            break
    return records, final_record


def run_probe(runtime, requested=None, timeout=480, verify=True, ignore_local_cooldown=False,
              http_reprepare=False, http_return=False, repeat_checks=0, repeat_interval=None):
    if type(repeat_checks) is not int or not 0 <= repeat_checks <= 3:
        raise ValueError('Choose at most three diagnostic repeat checks')
    if sum((bool(http_reprepare), bool(http_return), bool(repeat_checks))) > 1:
        raise ValueError('Choose one follow-up experiment')
    if repeat_checks and (not ignore_local_cooldown or not requested):
        raise ValueError('Repeated checks require an explicit proxy and diagnostic timer override')
    if repeat_interval is not None and (type(repeat_interval) is not int
            or repeat_interval not in {3, 10, 30, 300} or not repeat_checks):
        raise ValueError('Choose a supported repeat interval for an explicit repeat experiment')
    control = MonitorControl(runtime)
    before = Controller(runtime, prepare_ahead=True)
    if before.found_proxy:
        raise ValueError('A possible-slot result requires review before a diagnostic')
    tag, proxy = choose_proxy(runtime, before.saved_statuses, requested, ignore_local_cooldown)
    was_running = control.owned_pid() is not None
    logging.info('Testing one direct request on %s', tag)
    session = None
    http_session = None
    process_lock = None
    result = {'outcome': 'preparation_failed', 'directRequestAttempted': False,
              'proxyPort': urlparse(proxy).port, 'localCooldownOverride': ignore_local_cooldown}
    evidence = runtime / 'direct-http-trial.json'
    try:
        if was_running:
            logging.info('%s', control.act('stop'))
            deadline = time.monotonic() + 60
            while control.owned_pid() is not None:
                if time.monotonic() >= deadline:
                    raise TimeoutError('The owned pool did not stop; trial cancelled')
                time.sleep(0.5)
        process_lock = (runtime / 'monitor.pid').open('a+')
        fcntl.flock(process_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        controller = DiagnosticController(runtime, tag, repeat_checks) if ignore_local_cooldown else Controller(runtime, prepare_ahead=True)
        if controller.found_proxy:
            raise ValueError('A possible slot was reported during shutdown; trial cancelled')
        controller.proxy_order = [tag]
        controller.ready_tags = {tag}
        setup = (lambda extension, worker: install_probe(extension, worker, True)) if ignore_local_cooldown else install_probe
        session = ProbeSession(proxy, control.binary, runtime, 300, controller,
                               province=controller.province, extension_setup=setup)
        session.start()
        capture = wait_capture(session, time.monotonic() + timeout)
        province = capture['province']
        stop_browser_keep_lease(session)
        # The actual browser request is paused before network dispatch. Its
        # persisted /turn grant is reused by this single Python submission.
        logging.info('Chrome exited; sending one direct POST under the retained proxy lease')
        result, response, http_session = direct_check(capture, proxy, province, verify=verify)
        result.update(directRequestAttempted=True, browserStoppedBeforeRequest=True,
                      exclusiveProxyLease=True, province=province, proxyPort=urlparse(proxy).port,
                      observedAt=time.time(), requestCapturedBeforeBrowserDispatch=True,
                      localCooldownOverride=ignore_local_cooldown)
        if result['outcome'] == 'possible_slots':
            controller.found_proxy = tag
            record_outcome(controller, tag, result)
            preserve_possible_slot(runtime, response, http_session, tag)
        reported_result = result
        if (http_reprepare or http_return) and result['outcome'] in {'no_slots', 'clave_only'}:
            logging.info('Testing fresh HTTP preparation with the same browser-established cookie jar')
            if http_return:
                result['returnHandlers'] = preserve_return_page(runtime, response)
            result['httpReprepare'] = reprepare_http(capture, proxy, province, verify, http_session,
                                                    response if http_return else None)
            if result['httpReprepare']['outcome'] != 'ready':
                reported_result = result['httpReprepare']
        record_outcome(controller, tag, reported_result)
        if repeat_checks and result['outcome'] in {'no_slots', 'clave_only'}:
            private_json(evidence, result)
            result['repeatedChecks'], last_repeat = run_repeated_checks(
                controller, tag, capture, province, http_session, response, verify, repeat_checks, repeat_interval)
            if last_repeat and last_repeat['outcome'] == 'possible_slots':
                result.update(initialOutcome=result['outcome'], outcome='possible_slots')
        private_json(evidence, result)
        logging.info('Direct trial: %s; HTTP status: %s', result['outcome'], result.get('httpStatus'))
    except (OSError, ValueError, RuntimeError, TimeoutError, subprocess.SubprocessError) as error:
        # Never echo network exceptions or captured request data to logs.
        result['errorCategory'] = type(error).__name__
        if session and session.controller.found_proxy:
            result.update(initialOutcome=result['outcome'], outcome='possible_slots')
        private_json(evidence, result)
        logging.error('Trial stopped before completion (%s)', type(error).__name__)
        if session:
            status = session.controller.saved_statuses.get(tag, {})
            if not session.controller.found_proxy and (status.get('pendingAt') or status.get('preparingAt')):
                record_outcome(session.controller, tag, {'outcome': 'diagnostic_failed'})
    finally:
        cleaned_up = False
        try:
            try:
                if http_session:
                    http_session.close()
            finally:
                if session:
                    session.close()
            cleaned_up = True
        finally:
            if process_lock:
                process_lock.close()
        current = Controller(runtime)
        possible_slot = current.found_proxy or (session and session.controller.found_proxy)
        if cleaned_up and was_running and not possible_slot:
            logging.info('%s', control.act('start'))
        elif possible_slot:
            logging.warning('Possible slot preserved; the pool remains paused for review')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dir', type=Path, default=ROOT / 'tmp/proxy-monitor-madrid')
    parser.add_argument('--proxy', metavar='HOST:PORT')
    parser.add_argument('--timeout', type=int, default=480)
    parser.add_argument('--ca-bundle', type=Path, help='Verified CA bundle including a missing issuer certificate')
    parser.add_argument('--ignore-local-cooldown', action='store_true',
                        help='Permit exactly one explicitly selected diagnostic despite local timers')
    parser.add_argument('--http-reprepare', action='store_true',
                        help='After a successful direct check, test fresh HTTP preparation using the same session')
    parser.add_argument('--http-return', action='store_true',
                        help='After a successful direct check, test the result page\'s observed return action')
    parser.add_argument('--repeat-checks', type=int, choices=range(4), default=0,
                        help='Test up to three same-session POSTs after 3, 10, and 300 seconds')
    parser.add_argument('--repeat-interval', type=int, choices=[3, 10, 30, 300],
                        help='Use a fixed repeat interval; 300 tests reuse at normal cadence')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    result = run_probe(args.runtime_dir.resolve(), args.proxy, args.timeout, args.ca_bundle or True,
                       args.ignore_local_cooldown, args.http_reprepare, args.http_return, args.repeat_checks,
                       args.repeat_interval)
    print(json.dumps(result, indent=2))
