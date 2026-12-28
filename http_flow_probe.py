"""Run a scheduled browser-free availability trial through one owned proxy."""

import argparse
import fcntl
import hashlib
import json
import logging
import os
import signal
import time
from pathlib import Path
from urllib.parse import urlparse

from cita_monitor import load_proxies, proxy_tags
from direct_http import verified_ca_bundle
from http_flow import HttpFlow, HttpFlowError
from monitor_dashboard import MonitorControl
from monitor_settings import disabled_marker
from proxy_monitor import Controller, PREPARATION_GAP_SECONDS, ROOT, pool_gap
from proxy_ownership import ProxyOwnership


SUCCESS_OUTCOMES = {'no_slots', 'clave_only', 'possible_slots'}
DEFAULT_PROXY = 'isp.decodo.com:10002'


def private_json(path, value):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), 'w') as handle:
        os.fchmod(handle.fileno(), 0o600)
        json.dump(value, handle, indent=2)
        handle.write('\n')


def selected_proxy(runtime, statuses, requested):
    matches = []
    path = ROOT / 'proxies.txt'
    proxies = load_proxies(path)
    tags = proxy_tags(proxies, path)
    # Repeated entries can receive different session tags despite using the same credentials.
    if len(set(proxies)) != len(proxies) or len(set(tags)) != len(tags):
        raise ValueError('The proxy list contains duplicate entries')
    for proxy, tag in zip(proxies, tags):
        if tag == requested:
            matches.append(proxy)
    if len(matches) != 1:
        raise ValueError('Choose exactly one configured proxy endpoint')
    status = statuses.get(requested, {})
    if disabled_marker(runtime, requested).exists() or status.get('running') is False:
        raise ValueError('The requested proxy is disabled or stopped')
    return matches[0]


def saved_applicant():
    try:
        roster = json.loads((ROOT / 'applicants.json').read_text())
        applicant = next(row for row in roster if isinstance(row, dict) and row.get('province_code') == 8)
        if not all(isinstance(applicant.get(key), str) and applicant[key].strip()
                   for key in ('nie', 'name', 'nationality')):
            raise ValueError
        return applicant
    except (OSError, ValueError, TypeError, StopIteration):
        raise ValueError('The saved monitor applicant is unavailable') from None


def wait_for_grant(controller, tag, deadline, province=None):
    while time.monotonic() < deadline:
        if controller.found_proxy or disabled_marker(controller.directory, tag).exists():
            raise RuntimeError('The diagnostic was stopped by monitor settings')
        if province is None:
            grant = controller.acquire_preparation(tag, 300, PREPARATION_GAP_SECONDS)
        else:
            grant = controller.acquire_turn(tag, 300, pool_gap(300, 1), province)
        if grant['granted']:
            return grant
        if province is not None and grant.get('province') not in {None, province}:
            raise RuntimeError('The selected province changed during the diagnostic')
        remaining = deadline - time.monotonic()
        due = max(0.1, (grant['retryAt'] / 1000) - time.time())
        time.sleep(min(1, due, max(0, remaining)))
    raise TimeoutError('The scheduled diagnostic exceeded its time limit')


def report_phase(controller, tag, phase):
    previous = controller.saved_statuses[tag]
    controller.report(tag, {**previous, 'phase': phase,
        'message': f'Browser-free diagnostic: preparing {phase}.'})
    logging.info('HTTP preparation phase: %s', phase)


def record_outcome(controller, tag, result):
    previous = controller.saved_statuses[tag]
    outcome = result['outcome']
    successful = outcome in SUCCESS_OUTCOMES
    controller.report(tag, {**previous, 'pendingAt': None, 'preparingAt': None,
        'phase': None, 'warmUntil': None, 'running': outcome != 'possible_slots',
        'kind': 'possible_slots' if outcome == 'possible_slots' else 'checking' if successful else 'attention',
        'retryAt': None if successful else max(previous.get('retryAt') or 0, round(time.time() * 1000) + 300000),
        'message': f'Browser-free diagnostic outcome: {outcome}; normal monitor counts preserved.'})


def preserve_possible_slot(runtime, tag, flow, response):
    directory = runtime / 'http-flow-possible-slot'
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    with os.fdopen(os.open(directory / 'response.html', os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), 'wb') as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(response.content)
    private_json(directory / 'session.json', {'cookies': [cookie.__dict__ for cookie in flow.session.cookies]})
    health_path = runtime / 'health.json'
    health = json.loads(health_path.read_text()) if health_path.exists() else {}
    health.update(running=False, generatedAt=time.time(), possibleSlotProxy=tag, openProxySupported=False)
    row = health.setdefault('proxies', {}).setdefault(tag, {})
    row.update(mode='possible_slots', browserAlive=False, transport='http')
    private_json(health_path, health)


def run_probe(runtime, requested=DEFAULT_PROXY, timeout=900, verify=True, cycles=1):
    if cycles not in {1, 2} or type(cycles) is not int:
        raise ValueError('Choose one or two scheduled diagnostic cycles')
    if type(timeout) is not int or timeout < 1:
        raise ValueError('A positive diagnostic timeout is required')
    verify = verified_ca_bundle(verify)
    runtime = Path(runtime).resolve()
    control = MonitorControl(runtime)
    before = Controller(runtime, prepare_ahead=True)
    if before.found_proxy:
        raise ValueError('A possible-slot result requires review before a diagnostic')
    proxy = selected_proxy(runtime, before.saved_statuses, requested)
    applicant = saved_applicant()
    was_running = control.owned_pid() is not None
    flow = controller = ownership = process_lock = None
    result = {'outcome': 'preparation_failed', 'browserUsed': False,
              'availabilityRequestAttempted': False, 'trials': []}
    evidence = runtime / 'http-flow-trial.json'
    logging.info('Testing browser-free preparation and checking on %s', requested)
    try:
        if was_running:
            logging.info('%s', control.act('stop'))
            stop_deadline = time.monotonic() + 60
            while control.owned_pid() is not None:
                if time.monotonic() >= stop_deadline:
                    raise TimeoutError('The owned monitor did not stop; diagnostic cancelled')
                time.sleep(0.5)
        process_lock = (runtime / 'monitor.pid').open('a+')
        fcntl.flock(process_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        controller = Controller(runtime, prepare_ahead=True)
        if controller.found_proxy:
            raise ValueError('A possible slot was reported during shutdown; diagnostic cancelled')
        selected_proxy(runtime, controller.saved_statuses, requested)
        profile = runtime / hashlib.sha256(proxy.encode()).hexdigest()[:12] / 'profile'
        ownership = ProxyOwnership(proxy, profile)
        ownership.acquire()
        controller.proxy_order = [requested]
        controller.ready_tags = {requested}
        previous = controller.saved_statuses.get(requested, {})
        controller.report(requested, {**previous, 'checks': previous.get('checks', 0),
            'running': True, 'kind': 'checking', 'pendingAt': None, 'preparingAt': None,
            'phase': None, 'warmUntil': None, 'message': 'Browser-free diagnostic waiting for its scheduled preparation.'})
        deadline = time.monotonic() + timeout
        for cycle in range(1, cycles + 1):
            grant = wait_for_grant(controller, requested, deadline)
            province = grant['province']
            # Reusing only the cookie jar permits alternating cities while each
            # cycle reloads current forms and cannot replay an earlier POST.
            flow = HttpFlow(proxy, province, verify=verify, session=flow.session if flow else None)
            result['province'] = province
            prepared = flow.prepare(applicant, on_phase=lambda phase: report_phase(controller, requested, phase))
            previous = controller.saved_statuses[requested]
            controller.report(requested, {**previous, 'phase': 'menu', 'preparingAt': None,
                'warmUntil': round(time.time() * 1000) + 600000,
                'message': 'Browser-free diagnostic ready; waiting for its scheduled availability check.'})
            logging.info('HTTP menu prepared; waiting for the scheduled availability grant')
            wait_for_grant(controller, requested, deadline, province)
            result['availabilityRequestAttempted'] = True
            record, response = flow.check()
            record.update(cycle=cycle, province=province, proxyPort=urlparse(proxy).port,
                          observedAt=time.time(), browserUsed=False, exclusiveProxyLease=True,
                          coldStart=cycle == 1, preparationOutcome=prepared['outcome'])
            result['trials'].append(record)
            result['outcome'] = record['outcome']
            record_outcome(controller, requested, record)
            if record['outcome'] == 'possible_slots':
                preserve_possible_slot(runtime, requested, flow, response)
            private_json(evidence, result)
            logging.info('Browser-free cycle %s: %s; HTTP status: %s', cycle, record['outcome'], record.get('httpStatus'))
            if record['outcome'] not in {'no_slots', 'clave_only'}:
                break
    except HttpFlowError as error:
        result.update(error.record)
        if controller and ownership and ownership.handle is not None:
            record_outcome(controller, requested, result)
        private_json(evidence, result)
        logging.error('Browser-free preparation stopped: %s at %s', error.outcome, error.phase)
    except (OSError, ValueError, RuntimeError, TimeoutError, KeyboardInterrupt) as error:
        result['errorCategory'] = type(error).__name__
        if result['outcome'] != 'possible_slots':
            result['outcome'] = 'interrupted' if isinstance(error, KeyboardInterrupt) else 'preparation_failed'
            if controller and ownership and ownership.handle is not None:
                record_outcome(controller, requested, result)
        private_json(evidence, result)
        logging.error('Browser-free diagnostic stopped (%s)', type(error).__name__)
    finally:
        cleaned_up = False
        try:
            try:
                if flow:
                    flow.close()
            finally:
                if ownership:
                    ownership.release()
            cleaned_up = True
        finally:
            if process_lock:
                process_lock.close()
        current = Controller(runtime)
        if cleaned_up and was_running and not current.found_proxy:
            logging.info('%s', control.act('start'))
        elif current.found_proxy:
            logging.warning('Possible slot preserved; the monitor remains paused for review')
    return result


def interrupt_probe(signum, frame):
    raise KeyboardInterrupt


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dir', type=Path, default=ROOT / 'tmp/proxy-monitor-madrid')
    parser.add_argument('--proxy', default=DEFAULT_PROXY, metavar='HOST:PORT')
    parser.add_argument('--timeout', type=int, default=900)
    parser.add_argument('--cycles', type=int, choices=[1, 2], default=1)
    parser.add_argument('--ca-bundle', type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    signal.signal(signal.SIGTERM, interrupt_probe)
    result = run_probe(args.runtime_dir, args.proxy, args.timeout, args.ca_bundle or True, args.cycles)
    print(json.dumps(result, indent=2))
