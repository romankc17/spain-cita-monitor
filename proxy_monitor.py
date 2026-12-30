"""Run isolated extension-driven ICP checks through authenticated proxies."""

import argparse
import fcntl
import hashlib
import json
import logging
import math
import os
import platform
import random
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from cita_monitor import SUPPORT_ID_PATTERN, load_proxies, lock_owner_alive, proxy_tags
from api_monitor import ApiCheckBridge, ApiCheckError
from booking_preferences import read_booking, take_preparation
from client_roster import ClientRoster
from notification_bridge import AlertHandler, make_server
from proxy_relay import AuthenticatedProxyRelay
from proxy_ownership import ProxyInUse, ProxyOwnership
from sqlite_database import open_database, proxy_job_key
from proxy_health import (DIRECT_CHECK_BLOCKED, DIRECT_CHECK_BLOCKED_PREFIX, FORBIDDEN_PREFIX, RATE_LIMIT_PREFIX,
                             RELIABILITY_FIELDS, SUCCESS_WINDOW_MS, quarantine_deadline, recently_successful, track_reliability)
from monitor_settings import (MIN_CHECK_INTERVAL_SECONDS, SESSION_PROXY_HOSTS, apply_countdown_reset, browser_request_path, countdown_not_before, disabled_marker,
                              lock_proxy_settings, quarantine_reset_path, read_countdown_reset, read_location, read_pool_reset, read_quarantine_reset, read_schedule_settings,
                              set_proxies_disabled, try_manual_check)

from monitor_paths import ROOT

STATUS_FIELDS = {"running", "pendingAt", "preparingAt", "kind", "checks", "lastCheck", "message",
                 "failures", "retryAt", "emailError", "phase", "nextCheckAt", "province", "warmUntil", "resetAppliedAt", "browserOpenedAt",
                 "renderedEvidence", "staticResourceFilter", "bookingStage", "bookingReference",
                 "bookingTabOpen", "bookingTabCheckedAt"}
KINDS = {"checking", "attention", "possible_slots", "no_slots", "clave_only", "stopped"}
PHASES = {None, 'province', 'procedure', 'information', 'identity', 'menu', 'result'}
BOOKING_STAGES = {'office', 'contact', 'offer', 'selected', 'confirming', 'sms', 'receipt', 'booked', 'manual'}
BOOKING_REFERENCE = re.compile(r'(?=[A-Z0-9-]{5,64}\Z)(?=.*[0-9])[A-Z0-9]+(?:-[A-Z0-9]+)*')
MAX_PARALLEL_FLOWS = 5
PREPARATION_GAP_SECONDS = 30
BROWSER_START_GAP_SECONDS = 5
POST_SUCCESS_PREPARATION_DELAY_MS = 15000
SHARED_POST_SUCCESS_SECONDS = 20
SHARED_PREPARATION_DELAY_SECONDS = 2
# Shared checks use a fresh browser context for each proxy.
# Transport failures cool down individually. A 429 pauses the whole pool.
SHARED_FAILURE_RETRY_SECONDS = 30
DEFAULT_SHARED_BROWSER_WORKERS = 5
# Chromium identifies these exact HTTPS hosts as Safe Browsing endpoints.
# Dedicated security updates use the machine's normal connection; the ICP host
# and shared component-update/CDN hosts continue to use the authenticated relay.
CHROME_SECURITY_UPDATE_BYPASS = ('https://safebrowsing.googleapis.com:443',
                                 'https://safebrowsing.google.com:443', 'https://sb-ssl.google.com:443')
OPTIONAL_ANALYTICS_HOSTS = ('ssl.google-analytics.com', 'www.google-analytics.com')
STATIC_RESOURCE_HOSTS = ('fonts.googleapis.com', 'fonts.gstatic.com', 'cdn.jsdelivr.net')
CHROME_BACKGROUND_HOSTS = ('edgedl.me.gvt1.com', 'update.googleapis.com',
                           'content-autofill.googleapis.com', 'translate.googleapis.com',
                           'optimizationguide-pa.googleapis.com')
LOCAL_RETRY_MS = 5000
PREPARATION_LOOKAHEAD_MS = 120000
MAX_POOL_TARGET_SECONDS = 50
SITE_PAUSE_MS = 300000
REPEATED_SITE_PAUSE_MS = 30 * 60 * 1000


def productive_proxy(status, now):
    return (now - SUCCESS_WINDOW_MS < (status.get('lastCheck') or 0) <= now
            and status.get('checks', 0) > 0 and status.get('consecutiveCheckFailures', 0) < 3)


def worker_stalled(status, started_at):
    if not status:
        return time.monotonic() - started_at > 90
    if not status.get('running'):
        return False
    pending = status.get('pendingAt') or status.get('preparingAt')
    return bool((pending and time.time() > pending / 1000 + 300) or
                time.time() - status.get('updatedAt', 0) > 180)


# Allow the extension's 57-second API operation, cleanup, and status report.
DIRECT_API_TIMEOUT_SECONDS = 75
BLOCKED_RESPONSE_GRACE_SECONDS = 5
DIRECT_CHECK_BLOCKED_SUPPORTED = re.compile(
    rf'Monitoring paused: ICP rejected the direct availability request\.(?: Support ID: {SUPPORT_ID_PATTERN}\.)? Recovery is scheduled\.')
LOGGED_EVENTS = {}


def icp_rejection_message(message):
    return (message.startswith((RATE_LIMIT_PREFIX, 'Monitoring paused: ICP rejected access',
                                'Monitoring paused: ICP returned an access-denied page'))
            or DIRECT_CHECK_BLOCKED_SUPPORTED.fullmatch(message) is not None)


def direct_blocked_message(identifier=None):
    if isinstance(identifier, str) and re.fullmatch(SUPPORT_ID_PATTERN, identifier):
        return f'{DIRECT_CHECK_BLOCKED_PREFIX} Support ID: {identifier}. Recovery is scheduled.'
    return DIRECT_CHECK_BLOCKED


class RepeatedResultFilter(logging.Filter):
    def __init__(self):
        super().__init__()
        self.previous = None

    def filter(self, record):
        message = record.getMessage()
        if not any(marker in message for marker in ('No appointments available.',
                'No slots without Cl@ve; Cl@ve slots are offered.', 'Possible appointment found.')):
            return True
        current = message
        repeated = current == self.previous
        self.previous = current
        return not repeated


def recover_unresponsive_browser(session, controller):
    if session.process is None:
        return False
    with controller.lock:
        status = controller.statuses.get(session.tag, {})
        if controller.found_proxy or status.get('running') is False:
            return False
        pending = status.get('pendingAt')
        now = time.time()
        bridge = getattr(session.server, 'api_check', None)
        blocked = False
        received_result = False
        grant = (status.get('grantIndex'), status.get('lastAttemptAt'))
        if pending and bridge is not None and bridge.received_grant == grant:
            record = bridge.received_record
            blocked = bool(record and record.get('outcome') == 'blocked'
                           and now >= record['observedAt'] + BLOCKED_RESPONSE_GRACE_SECONDS)
            received_result = bool(record and record.get('outcome') in {'no_slots', 'clave_only'})
        timed_out = (session.direct_api and pending and not status.get('preparingAt')
                     and now >= pending / 1000 + DIRECT_API_TIMEOUT_SECONDS)
        if blocked:
            reason = direct_blocked_message((record or {}).get('supportId'))
        elif (session.direct_api and pending and bridge is not None and not received_result
              and bridge.started_grant != grant and bridge.received_grant != grant
              and (session.ownership.endpoint != session.tag.partition('#')[0] or timed_out)):
            reason = ('Monitoring paused: local direct-check setup failed. Session ownership mismatch.'
                      if session.ownership.endpoint != session.tag.partition('#')[0] else
                      'Monitoring paused: local direct-check setup timed out before authorization.')
        elif timed_out:
            reason = ('Monitoring paused: local result display timed out after a recorded availability response.'
                      if received_result else 'Monitoring paused: direct availability check timed out; recovery scheduled')
        elif session.process.poll() is not None or worker_stalled(status, session.started_at):
            reason = 'Browser stopped or stalled; recovery scheduled'
        else:
            return False
        # Serialize the decision with API result recording so a saved possible
        # appointment is never closed by the watchdog.
        controller.retiring_tags.add(session.tag)
    try:
        session.recover(reason)
    finally:
        with controller.lock:
            if controller.ready_tags is not None:
                controller.ready_tags.discard(session.tag)
            controller.retiring_tags.discard(session.tag)
    return True


def _linux_display_size():
    probes = (
        (['xrandr', '--current'], re.compile(r'current (\d+) x (\d+)')),
        (['xdpyinfo'], re.compile(r'dimensions:\s+(\d+)x(\d+)')),
    )
    for command, pattern in probes:
        try:
            result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        match = pattern.search(result.stdout or '')
        if result.returncode == 0 and match:
            width, height = int(match.group(1)), int(match.group(2))
            if width >= 400 and height >= 300:
                return width, height
    return None


def clear_stale_scheduler_lease(shared_database):
    """A restarted monitor must not wait for the previous process's check lease."""
    if shared_database is None:
        return
    clear = getattr(shared_database, 'clear_stale_lease', None)
    if clear is None:
        return
    try:
        clear()
    except OSError:
        logging.warning('Could not clear the previous scheduler lease')


def display_size():
    if getattr(os, 'uname', lambda: None)().sysname == 'Linux':
        size = _linux_display_size()
        if size:
            return size
    try:
        import AppKit
        visible = AppKit.NSScreen.mainScreen().visibleFrame()
        width, height = int(visible.size.width), int(visible.size.height)
        if width >= 400 and height >= 300:
            # visibleFrame excludes the macOS menu bar and Dock; the grid
            # reserves that same menu-bar inset again, so add it back.
            top = 30 if os.uname().sysname == 'Darwin' else 0
            return width, height + top
    except Exception:
        pass
    try:
        import Quartz
        bounds = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
        width, height = int(bounds.size.width), int(bounds.size.height)
        if width >= 400 and height >= 300:
            return width, height
    except Exception:
        pass
    return 1440, 900


CRASHPAD_TAG_ENV = 'SPAIN_MONITOR_CRASHPAD_TAG'
_ORIGINAL_POPEN = subprocess.Popen


def run_ps(*arguments):
    process = _ORIGINAL_POPEN(['ps', *arguments], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        output, _ = process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        return ''
    return output


def disable_chrome_translate(profile):
    """Chrome 157 ignores --disable-features=Translate; opt the fresh profile out."""
    path = profile / 'Default' / 'Preferences'
    try:
        data = json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    translate = data.get('translate') if isinstance(data.get('translate'), dict) else {}
    if translate.get('enabled') is False:
        return
    data['translate'] = {**translate, 'enabled': False}
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name('Preferences.tmp')
    temporary.write_text(json.dumps(data))
    temporary.replace(path)


def cleanup_crashpad_handlers(tag=None):
    """Chrome's macOS crashpad helpers outlive the browser; shared mode launches Chrome for every flow."""
    marker = f'{CRASHPAD_TAG_ENV}={tag}' if tag else f'{CRASHPAD_TAG_ENV}='
    try:
        listing = run_ps('-axo', 'pid=,command=')
        if not isinstance(listing, str):
            return
        for line in listing.splitlines():
            pid, _, command = line.lstrip().partition(' ')
            if 'chrome_crashpad_handler' not in command or 'Chrome for Testing' not in command:
                continue
            try:
                environment = run_ps('eww', '-p', pid.strip())
            except Exception:
                continue
            if isinstance(environment, str) and marker in environment:
                try:
                    os.kill(int(pid), signal.SIGKILL)
                except (OSError, ValueError):
                    pass
    except Exception:
        # Best-effort housekeeping; never interrupt browser shutdown.
        return


def chrome_sandbox_flags():
    """Chrome refuses to start as root on Linux unless its sandbox is disabled."""
    if sys.platform.startswith('linux') and hasattr(os, 'geteuid') and os.geteuid() == 0:
        return ['--no-sandbox']
    return []


def tiled_window_flags(index, count, screen=None):
    """Tile the shared Chrome windows in a grid so every worker is visible."""
    if count <= 1:
        return []
    width, height = screen or display_size()
    cols = math.ceil(math.sqrt(count))
    rows = math.ceil(count / cols)
    top = 30 if getattr(os, 'uname', lambda: None)().sysname == 'Darwin' else 0
    cell_width = max(320, width // cols)
    cell_height = max(240, (height - top) // rows)
    return [f'--window-position={(index % cols) * cell_width},{top + (index // cols) * cell_height}',
            f'--window-size={cell_width},{cell_height}']


def pool_gap(interval, proxy_count):
    return 30


def ready_proxy_tags(sessions, controller):
    with controller.lock:
        return {session.tag for session in sessions
                if session.process and session.process.poll() is None
                and controller.statuses.get(session.tag, {}).get('running') is True}


def write_health(controller, sessions, province, interval, running=True, *, browser=None):
    now = time.time()
    rows = {}
    browser_list = [] if browser is None else (list(browser) if isinstance(browser, (list, tuple)) else [browser])
    live_browsers = {item.tag for item in browser_list if item.browser_alive()}
    with controller.lock:
        shared_gap = controller.shared_gap()
        target_gap = (shared_gap if controller.shared_browser
                      else controller.target_pool_gap(round(now * 1000), interval))
        for session in sessions:
            saved = controller.saved_statuses.get(session.tag, {})
            live = controller.statuses.get(session.tag, {})
            alive = (session.tag in live_browsers if browser_list else
                     session.process is not None and session.process.poll() is None)
            if controller.found_proxy:
                mode = 'possible_slots' if session.tag == controller.found_proxy else 'stopped'
            elif not running or controller.shared_pause:
                mode = 'stopped'
            elif (saved.get('quarantineUntil') or 0) > now * 1000:
                mode = 'cooldown'
            elif not alive:
                mode = 'waiting_for_browser'
            elif not live:
                mode = 'starting'
            elif not live.get('running'):
                mode = 'stopped'
            elif live.get('pendingAt') or live.get('preparingAt'):
                mode = 'checking'
            elif (live.get('retryAt') or 0) > now * 1000:
                mode = 'cooldown'
            else:
                mode = 'waiting'
            rows[session.tag] = {
                'mode': mode, 'browserAlive': alive, 'checks': saved.get('checks', 0),
                'bookingTabOpen': bool(alive and mode == 'possible_slots' and live.get('bookingTabOpen') is True),
                'bookingTabCheckedAt': live.get('bookingTabCheckedAt'),
                'availabilityTransport': 'direct_api' if getattr(session, 'direct_api', False) is True else 'native_browser',
                'province': saved.get('province', saved.get('assignedProvince', province)),
                'lastCheck': saved.get('lastCheck'), 'lastResultOrError': saved.get('message'),
                **({'bookingEvidence': saved['bookingEvidence']} if mode == 'possible_slots' and 'bookingEvidence' in saved else {}),
                **({'bookingStage': saved['bookingStage']} if mode == 'possible_slots' and saved.get('bookingStage') in BOOKING_STAGES else {}),
                **({'bookingReference': saved['bookingReference']} if mode == 'possible_slots'
                   and isinstance(saved.get('bookingReference'), str)
                   and BOOKING_REFERENCE.fullmatch(saved['bookingReference']) else {}),
                'checkEligibleAt': (saved.get('lastAttemptAt') or 0) + controller.minimum_interval(interval) * 1000,
                'phase': live.get('phase') if mode in {'checking', 'waiting'} else None,
                'pendingAt': live.get('pendingAt') if alive else None,
                'preparingAt': live.get('preparingAt') if alive else None,
                'warmUntil': live.get('warmUntil') if alive else None,
                'nextCheckAt': live.get('nextCheckAt') if alive else None,
                'retryAt': saved.get('retryAt'), 'lastReportAt': live.get('updatedAt'),
                'quarantineUntil': saved.get('quarantineUntil', 0),
                'consecutiveCheckFailures': saved.get('consecutiveCheckFailures', 0),
                'browserEligibleAt': round((now + max(0, session.next_start - time.monotonic())) * 1000) if not alive else None,
            }
        pool_due = max(countdown_not_before(controller.directory), controller.site_pause_until(),
                       controller.pool_due_at(target_gap))
        if browser_list and not controller.active_flow_count():
            for item in browser_list:
                pool_due = max(pool_due, controller.statuses.get(item.tag, {}).get('nextCheckAt') or 0)
        snapshot = {'generatedAt': now, 'pid': os.getpid(), 'running': running and not controller.shared_pause,
                    'sharedPause': bool(controller.shared_pause), 'countdownResetSupported': 2,
                    'poolResetSupported': True, 'poolResetAt': controller.pool_reset_at,
                    'openProxySupported': True,
                    'schedulerMode': ('shared_browser' if browser_list else
                                      'single_proxy' if controller.single_proxy else 'fair_rotation'),
                    'roundRobinOrder': controller.scheduling_order(),
                    'sitePauseUntil': controller.site_pause_until(),
                    'nextPoolTurnAt': pool_due,
                    'province': province, 'locationMode': read_location(controller.directory, province), 'intervalSeconds': interval,
                    'nextProvince': controller.scheduled_province(round(now * 1000), interval),
                    'minimumPoolGapSeconds': (shared_gap if controller.shared_browser
                                              else pool_gap(interval, len(sessions))),
                    'targetPoolGapSeconds': target_gap,
                    'maxParallelFlows': controller.flow_limit,
                    'maxParallelPreparations': controller.flow_limit,
                    'poolPostSuccessDelaySeconds': (shared_gap if browser_list else
                        POST_SUCCESS_PREPARATION_DELAY_MS // 1000 if controller.serial_checks else 0),
                    'preparationGapSeconds': (SHARED_PREPARATION_DELAY_SECONDS if controller.shared_browser
                                              else PREPARATION_GAP_SECONDS),
                    'completedChecks': sum(row['checks'] for row in rows.values()),
                    'proxiesWithCompletedChecks': sum(row['checks'] > 0 for row in rows.values()),
                    'possibleSlotProxy': controller.found_proxy, 'proxies': rows}
        output = controller.directory / 'health.json'
        temporary = output.with_suffix('.json.tmp')
        temporary.write_text(json.dumps(snapshot, indent=2) + '\n')
        temporary.chmod(0o600)
        temporary.replace(output)
        controller.health_dirty = False
    return snapshot


def restart_not_before(status, interval, prepare_ahead=False):
    deadlines = [status.get('retryAt') or 0, status.get('quarantineUntil') or 0]
    if prepare_ahead:
        return max(deadlines) / 1000
    for key in ('pendingAt', 'lastCheck', 'lastStart', 'lastAttemptAt'):
        if status.get(key):
            deadlines.append(status[key] + interval * 1000)
    return max(deadlines) / 1000


def browser_turn_finished(status):
    if not status.get('running') or status.get('pendingAt') or status.get('preparingAt'):
        return False
    if status.get('phase') == 'menu' and status.get('warmUntil'):
        return True
    started = status.get('lastStart') or 0
    attempt = status.get('lastAttemptAt') or 0
    if status.get('kind') == 'attention':
        return (status.get('retryAt') or 0) > max(started, attempt)
    return (status.get('kind') in {'no_slots', 'clave_only'} and
            attempt >= started > 0 and (status.get('lastCheck') or 0) >= attempt)


def browser_restart_required(status):
    message = status.get('message', '')
    return not message.startswith((RATE_LIMIT_PREFIX, 'Monitoring paused: ICP rejected', 'Monitoring paused: ICP returned an access-denied page'))


def release_idle_browser(sessions, controller, incoming_tag=None):
    """Make room on demand, preferring to retain warm menus and nearer turns."""
    with controller.lock:
        if controller.found_proxy:
            return False
        now = round(time.time() * 1000)
        order = controller.resource_order()
        positions = {tag: index for index, tag in enumerate(order)}
        next_ready = controller.next_ready_proxy(now, sessions[0].interval,
            province=controller.scheduled_province(now, sessions[0].interval)) if controller.prepare_ahead and sessions else None
        incoming_position = positions.get(incoming_tag) if incoming_tag is not None else None
        candidates = []
        for session in sessions:
            status = controller.saved_statuses.get(session.tag, {})
            if (session.tag == incoming_tag or session.tag == next_ready or not session.process
                    or not browser_turn_finished(status) or browser_inspection_active(status)
                    or browser_request_path(controller.directory, session.tag).exists()):
                continue
            position = positions.get(session.tag, len(order))
            if (status.get('warmUntil') or 0) > now:
                # Retain prepared menus for endpoints still ahead in the rotation.
                # The next endpoint in line may replace a menu behind its own turn
                # so a pool larger than the browser slots keeps cycling.
                if incoming_position is None or incoming_position >= position:
                    continue
            candidates.append((position, session))
        if not candidates:
            return False
        # Free the slot of the endpoint farthest back in the rotation so the next
        # endpoint in line can start its browser and keep the pool moving.
        victim = max(candidates, key=lambda item: item[0])[-1]
        status = controller.saved_statuses[victim.tag].copy()
        # Block grants before releasing the lock; closing an HTTP bridge can wait
        # on a reporting thread, so it must happen outside the controller lock.
        controller.retiring_tags.add(victim.tag)
    try:
        victim.retire(status)
    finally:
        with controller.lock:
            if controller.ready_tags is not None:
                controller.ready_tags.discard(victim.tag)
            controller.retiring_tags.discard(victim.tag)
    return True


def browser_inspection_active(status):
    return (status.get('browserOpenedAt') or 0) > (time.time() - 300) * 1000


def extension_id(directory):
    digest = hashlib.sha256(str(directory.resolve()).encode()).hexdigest()[:32]
    return ''.join(chr(ord('a') + int(character, 16)) for character in digest)


def next_extension_version(base, previous=None):
    versions = []
    for version in (base, previous or base):
        parts = [int(part) for part in version.split('.')]
        if not 1 <= len(parts) <= 4 or any(not 0 <= part <= 65535 for part in parts):
            raise ValueError('Invalid extension version')
        versions.append(parts + [0] * (4 - len(parts)))
    parts = max(versions)
    for index in range(3, -1, -1):
        if parts[index] < 65535:
            parts[index] += 1
            return '.'.join(map(str, parts))
        parts[index] = 0
    raise ValueError('Extension version space exhausted')


def downloaded_browser():
    """Locate the Chrome for Testing download that ./run-monitor installed."""
    machine = platform.machine().lower()
    arm = machine in {'arm64', 'aarch64'}
    if sys.platform == 'darwin':
        target = 'mac-arm64' if arm else 'mac-x64'
        executable = 'Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing'
    elif sys.platform.startswith('linux'):
        if machine not in {'x86_64', 'amd64', 'aarch64', 'arm64'}:
            return None
        target = 'linux-arm64' if arm else 'linux64'
        executable = 'chrome'
    else:
        return None
    candidate = ROOT / 'tmp/chrome-for-testing-157' / f'chrome-{target}' / executable
    return candidate if candidate.is_file() and os.access(candidate, os.X_OK) else None


def browser_binary(explicit=None):
    if explicit:
        binary = Path(explicit).expanduser().resolve()
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError("The browser executable is unavailable")
        if binary.name == 'Google Chrome':
            raise ValueError('Use Chrome for Testing or Chromium; branded Chrome does not load the runner extension')
        return binary
    installed = downloaded_browser()
    if installed is not None:
        return installed
    cache = Path.home() / ('Library/Caches/ms-playwright' if sys.platform == 'darwin' else '.cache/ms-playwright')
    patterns = (('chromium-*/chrome-mac-*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing',)
                if sys.platform == 'darwin' else ('chromium-*/chrome-linux*/chrome',))
    candidates = [candidate for pattern in patterns for candidate in cache.glob(pattern)
                  if candidate.is_file() and os.access(candidate, os.X_OK)]
    if not candidates:
        raise ValueError("Pass --browser with an installed Chrome for Testing or Chromium executable")
    return max(candidates, key=lambda candidate: int(candidate.relative_to(cache).parts[0].split('-')[1]))


class StatusHandler(AlertHandler):
    def do_POST(self):
        api_route = self.path in {'/api-attempt', '/api-native', '/api-result', '/api-state'}
        if self.path not in {'/status', '/turn', '/prepare', '/booking-step'} and not api_route:
            return super().do_POST()
        if not self.authorized_origin() or not secrets.compare_digest(
                self.headers.get('Authorization', ''), f'Bearer {self.server.token}'):
            self.reply(403, {"error": "Request rejected"})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= (4 * 1024 * 1024 if self.path in {'/api-native', '/api-result'} else 2048):
                raise ValueError
            status = json.loads(self.rfile.read(length))
            if self.path == '/booking-step':
                if (not isinstance(status, dict) or set(status) != {'step', 'lastCheck', 'province'}
                        or status['step'] not in ('office', 'contact', 'offer', 'confirm', 'sms', 'receipt')
                        or status['province'] not in ('Madrid', 'Barcelona')):
                    raise ValueError
                try:
                    self.reply(200, self.server.booking_step(**status))
                except OSError:
                    self.reply(503, {'error': 'Booking preparation unavailable'})
                return
            if api_route:
                api_check = getattr(self.server, 'api_check', None)
                if api_check is None:
                    self.reply(404, {'error': 'Direct availability checks are unavailable'})
                    return
                try:
                    action = {'/api-attempt': api_check.begin, '/api-native': api_check.execute,
                              '/api-result': api_check.result, '/api-state': api_check.state}
                    result = action[self.path](status)
                except ApiCheckError as error:
                    self.reply(error.status, {'error': str(error)})
                    return
                except OSError:
                    logging.error('Could not persist the direct availability check')
                    self.reply(503, {'error': 'Direct-check storage failed'})
                    return
                self.reply(200, result)
                return
            if self.path in {'/turn', '/prepare'}:
                if not isinstance(status, dict) or (status != {} and
                        (self.path != '/turn' or set(status) != {'preparedProvince'} or
                         status['preparedProvince'] not in {'Madrid', 'Barcelona'})):
                    raise ValueError
                try:
                    if self.path == '/prepare':
                        result = self.server.acquire_preparation()
                    elif status:
                        result = self.server.acquire_turn(status['preparedProvince'])
                    else:
                        result = self.server.acquire_turn()
                except (OSError, ValueError):
                    logging.exception('Could not persist check scheduling')
                    self.reply(503, {"error": "Scheduling storage failed"})
                    return
                self.reply(200, result)
                return
            if not isinstance(status, dict) or set(status) - STATUS_FIELDS or status.get('kind') not in KINDS:
                raise ValueError
            if type(status.get('checks')) is not int or status['checks'] < 0:
                raise ValueError
            for key in ('pendingAt', 'preparingAt', 'lastCheck', 'retryAt', 'nextCheckAt', 'warmUntil', 'resetAppliedAt', 'browserOpenedAt', 'bookingTabCheckedAt'):
                value = status.get(key)
                if value is not None and (type(value) not in {int, float} or value < 0 or value > 10**16 or not math.isfinite(value)):
                    raise ValueError
            if 'running' in status and type(status['running']) is not bool:
                raise ValueError
            if 'bookingTabOpen' in status and (type(status['bookingTabOpen']) is not bool or
                                               status['kind'] != 'possible_slots'):
                raise ValueError
            if 'staticResourceFilter' in status and type(status['staticResourceFilter']) is not bool:
                raise ValueError
            if status.get('phase') not in PHASES:
                raise ValueError
            if 'bookingStage' in status and (status['bookingStage'] not in BOOKING_STAGES
                                             or status['kind'] != 'possible_slots'):
                raise ValueError
            if 'bookingReference' in status and (status.get('bookingStage') != 'booked'
                                                 or not isinstance(status['bookingReference'], str)
                                                 or not BOOKING_REFERENCE.fullmatch(status['bookingReference'])):
                raise ValueError
            if 'province' in status and status['province'] not in {'Madrid', 'Barcelona'}:
                raise ValueError
            if any(key in status and (not isinstance(status[key], str) or len(status[key]) > 700)
                   for key in ('message', 'emailError')):
                raise ValueError
        except (ValueError, TypeError):
            self.reply(400, {"error": "Invalid monitor status"})
            return
        try:
            rendered_evidence = status.pop('renderedEvidence', None)
            self.server.report_status(status)
            api_check = getattr(self.server, 'api_check', None)
            if api_check is not None:
                api_check.finish_rendered(rendered_evidence)
            requested = getattr(self.server, 'requested_check', lambda: None)()
            reset = getattr(self.server, 'countdown_reset', lambda: None)()
            open_browser = getattr(self.server, 'requested_browser', lambda: None)()
            site_pause_until = getattr(self.server, 'site_pause_until', lambda: 0)()
        except (OSError, ValueError):
            logging.exception('Could not save monitor status')
            self.reply(503, {"error": "Status storage failed"})
            return
        self.reply(200, {"received": True, "requestedCheckAt": requested, "countdownReset": reset,
                         "openBrowserRequestedAt": open_browser, "sitePauseUntil": site_pause_until})


class Controller:
    def __init__(self, directory, proxy_count=1, province='Madrid', prepare_ahead=False, adaptive_pacing=False,
                 *, serial_checks=False, shared_database=None, single_proxy=False, shared_browser=False, shared_workers=1):
        self.single_proxy = single_proxy
        self.shared_browser = shared_browser
        self.shared_workers = max(1, int(shared_workers)) if shared_browser else 1
        self.serial_checks = serial_checks or single_proxy or shared_browser
        self.flow_limit = self.shared_workers if shared_browser else (1 if self.serial_checks else MAX_PARALLEL_FLOWS)
        self.directory = directory
        self.province = province
        self.proxy_count = proxy_count
        self.prepare_ahead = prepare_ahead
        self.adaptive_pacing = adaptive_pacing
        self.proxy_order = []
        self._tag_order = None
        self._tag_order_key = None
        self.ready_tags = None
        self.retiring_tags = set()
        self.ready_wait_started = None
        self.lock = threading.RLock()
        self._schedule_settings = None
        self._schedule_checked = 0
        self.statuses = {}
        self.health_dirty = True
        self.pool_reset_at = 0
        self.found_proxy = None
        self.shared_database = shared_database
        self.client_roster = ClientRoster(ROOT / 'applicants.json', shared_database)
        self.shared_job_keys = {}
        self.shared_claims = {}
        self.shared_pause = None
        self.pause_id = None
        self.pause_pending = False
        self.next_pause_check = 0
        output = directory / 'status.json'
        try:
            self.saved_statuses = json.loads(output.read_text()) if output.exists() else {}
            if not isinstance(self.saved_statuses, dict):
                raise ValueError
            for status in self.saved_statuses.values():
                if not isinstance(status, dict) or type(status.get('checks')) is not int or status['checks'] < 0:
                    raise ValueError
                for key in ('pendingAt', 'preparingAt', 'lastPreparationAt', 'warmUntil', 'lastCheck', 'retryAt', 'lastStart', 'lastAttemptAt', 'resetAppliedAt', 'poolResetAt', 'quarantineResetAt', 'browserOpenedAt', 'siteRejectedAt', 'sitePauseUntil', 'rateLimitedAt'):
                    value = status.get(key)
                    if value is not None and (type(value) not in {int, float} or value < 0 or value > 10**16 or not math.isfinite(value)):
                        raise ValueError
                for key in RELIABILITY_FIELDS:
                    if key in status and (type(status[key]) is not int or not 0 <= status[key] <= 10**16):
                        raise ValueError
                if 'grantIndex' in status and (type(status['grantIndex']) is not int or status['grantIndex'] < 0):
                    raise ValueError
        except (OSError, ValueError, TypeError) as error:
            raise ValueError('Saved monitor status is invalid; refusing to discard its cooldowns') from error
        self.found_proxy = next((tag for tag, status in self.saved_statuses.items()
                                 if status.get('kind') == 'possible_slots'), None)
        if self.found_proxy:
            self.pause_id = self.saved_statuses[self.found_proxy].get('pauseId')

    def sync_shared_pause(self):
        if self.shared_database is None:
            return
        with self.lock:
            if time.monotonic() < self.next_pause_check:
                return
            self.next_pause_check = time.monotonic() + 5
            pending, pause_id = self.pause_pending, self.pause_id
            if pending:
                self.pause_pending = False
        try:
            value = (self.shared_database.pause_for_slot(pause_id) if pending
                     else self.shared_database.slot_pause())
        except OSError:
            # Fail closed until the scheduler can be reached again.
            value = 'unavailable'
        with self.lock:
            if self.pause_pending and not pending:
                # A new slot pause was reported while this query was in flight.
                self.next_pause_check = 0
                return
            if value == 'unavailable' and pending:
                self.pause_pending = True
            previous = self.shared_pause
            self.shared_pause = value
            if previous != value:
                self.health_dirty = True

    def upgrade_quarantines(self):
        """Called only by the runner holding its runtime process lock."""
        with self.lock:
            if self.statuses:
                raise RuntimeError('Quarantine migration requires a fresh controller')
            updated = self.saved_statuses.copy()
            for tag, status in list(self.saved_statuses.items()):
                deadline = quarantine_deadline(status)
                if deadline > (status.get('quarantineUntil') or 0):
                    updated[tag] = {**status, 'quarantineUntil': deadline,
                                    'retryAt': max(status.get('retryAt') or 0, deadline)}
            if updated != self.saved_statuses:
                output = self.directory / 'status.json'
                temporary = output.with_suffix('.json.tmp')
                temporary.write_text(json.dumps(updated, indent=2) + '\n')
                temporary.chmod(0o600)
                temporary.replace(output)
                self.saved_statuses = updated

    def report(self, tag, status):
        with self.lock:
            now = time.time()
            now_ms = round(now * 1000)
            previous = self.statuses.get(tag, self.saved_statuses.get(tag, {}))
            if self.found_proxy == tag and previous.get('kind') == 'possible_slots' and status.get('kind') != 'possible_slots':
                # The API can find a slot before its response is displayed. A
                # delayed heartbeat or failed handoff must not discard it.
                status = {**previous, 'browserOpenedAt': max(previous.get('browserOpenedAt') or 0,
                                                            status.get('browserOpenedAt') or 0)}
            reset = read_countdown_reset(self.directory)
            if (previous.get('pendingAt') or previous.get('preparingAt')) and reset['requestedAt']:
                status = {**status, 'resetAppliedAt': reset['requestedAt']}
            status = apply_countdown_reset(status, reset)
            # A restarted browser may report an empty or older local history.
            # Never let that erase the pool's persisted result deadline.
            if (previous.get('lastCheck') or 0) > (status.get('lastCheck') or 0):
                status = {**status, 'lastCheck': previous['lastCheck'],
                          'checks': max(previous.get('checks', 0), status.get('checks', 0))}
            status = track_reliability(previous, status, now_ms)
            launch = {key: previous[key] for key in ('lastStart', 'lastAttemptAt', 'lastPreparationAt', 'grantIndex', 'assignedProvince',
                                                     'poolResetAt', 'quarantineResetAt', 'siteRejectedAt', 'sitePauseUntil', 'rateLimitedAt', 'bookingEvidence')
                      if key in previous and not (key == 'sitePauseUntil' and self._ignore_site_pause(previous))}
            if ((previous.get('pendingAt') or previous.get('preparingAt')) and
                    not (status.get('pendingAt') or status.get('preparingAt')) and status.get('kind') == 'attention' and
                    icp_rejection_message(status.get('message', ''))):
                status['siteRejectedAt'] = now_ms
                previous_pause = self.site_pause_until()
                limited = status.get('message', '').startswith(RATE_LIMIT_PREFIX)
                forbidden = status.get('message', '').startswith(FORBIDDEN_PREFIX)
                if limited:
                    # A 429 throttles that exit IP only; reliability tracking
                    # quarantines it while the rest of the pool keeps working.
                    status['rateLimitedAt'] = now_ms
                    status['sitePauseUntil'] = 0
                elif forbidden and self.shared_browser:
                    # A 403 blocks that exit IP only; the rest of the pool keeps working.
                    status['sitePauseUntil'] = 0
                elif not self.shared_browser and previous_pause <= now_ms:
                    repeated = previous_pause > 0 and now_ms - previous_pause < REPEATED_SITE_PAUSE_MS
                    duration = REPEATED_SITE_PAUSE_MS if repeated else SITE_PAUSE_MS
                    status['sitePauseUntil'] = max(previous_pause, now_ms + duration)
                    logging.warning('ICP rejected access. New checks and preparation paused for %d minutes.',
                                    duration // 60000)
            self.statuses[tag] = {**launch, **status, 'updatedAt': now}
            if self.pool_reset_at:
                self.statuses[tag]['poolResetAt'] = self.pool_reset_at
            if status.get('kind') == 'possible_slots':
                self.found_proxy = tag
                if self.shared_database is not None and not self.pause_id:
                    self.pause_id = str(uuid4())
                    self.pause_pending = True
                    self.next_pause_check = 0
                    self.sync_shared_pause()
                if self.pause_id:
                    self.statuses[tag]['pauseId'] = self.pause_id
                # A slot supersedes the finite check lease. Never finish it as a negative result.
                self.shared_claims.pop(tag, None)
            output = self.directory / 'status.json'
            temporary = output.with_suffix('.json.tmp')
            temporary.write_text(json.dumps({**self.saved_statuses, **self.statuses}, indent=2) + '\n')
            temporary.chmod(0o600)
            temporary.replace(output)
            self.saved_statuses[tag] = self.statuses[tag]
            self.health_dirty = True
            if (tag in self.shared_claims and not status.get('pendingAt') and
                    (status.get('kind') in {'attention', 'stopped'} or
                     (status.get('lastCheck') or 0) >= previous['lastAttemptAt'])):
                token = self.shared_claims.pop(tag)
                pause_seconds = math.ceil(max(0, (status.get('sitePauseUntil') or 0) - now_ms) / 1000)
                try:
                    self.shared_database.finish(token, pause_seconds)
                except OSError:
                    logging.warning('Shared check completion could not be saved. The claim will expire.')
            if status['quarantineUntil'] > (previous.get('quarantineUntil') or 0):
                minutes = max(1, round((status['quarantineUntil'] - time.time() * 1000) / 60000))
                logging.warning('[%s] Proxy quarantined for %s minutes after repeated failed checks', tag, minutes)
            event = (status.get('kind'), status.get('checks'), status.get('message'))
            if status.get('kind') not in {'no_slots', 'clave_only', 'possible_slots'}:
                event += (status.get('grantIndex'), status.get('lastAttemptAt'), status.get('lastPreparationAt'))
            log_key = (str(self.directory.resolve()), tag)
            if LOGGED_EVENTS.get(log_key) != event:
                logging.info('[%s] %s; province=%s; completed checks=%s', tag, status.get('message', status['kind']),
                             status.get('province', previous.get('assignedProvince', self.province)), status['checks'])
                LOGGED_EVENTS[log_key] = event
                if self.shared_browser and status.get('kind') in {'no_slots', 'clave_only'} and status.get('nextCheckAt'):
                    logging.info('[%s] Waiting %d seconds before the next form flow', tag,
                                 max(0, math.ceil((status['nextCheckAt'] - (status.get('lastCheck') or now_ms)) / 1000)))
                if status.get('kind') == 'attention' and status.get('running'):
                    retry = max(status.get('retryAt') or 0, status['quarantineUntil'], self.site_pause_until())
                    if retry > now_ms:
                        logging.info('[%s] Retry eligible in %d seconds', tag, math.ceil((retry - now_ms) / 1000))

    def _ignore_site_pause(self, row):
        message = row.get('message') or ''
        return message.startswith(RATE_LIMIT_PREFIX) or (self.shared_browser and message.startswith(FORBIDDEN_PREFIX))

    def site_pause_until(self):
        return max((row.get('sitePauseUntil') or 0 for row in self.saved_statuses.values()
                    if not self._ignore_site_pause(row)), default=0)

    def round_robin_order(self):
        """Rotate shared workers by last use, including preparations that never reached a turn."""
        if self.shared_browser:
            key = tuple(self.proxy_order)
            if self._tag_order_key != key:
                # Break ties once so unused endpoints have a stable order across workers.
                self._tag_order = list(key)
                random.shuffle(self._tag_order)
                self._tag_order_key = key

            def last_use(tag):
                row = self.saved_statuses.get(tag, {})
                return max(row.get('lastStart') or 0, row.get('lastPreparationAt') or 0,
                           row.get('lastAttemptAt') or 0, row.get('lastCheck') or 0)

            return sorted((tag for tag in self._tag_order if not disabled_marker(self.directory, tag).exists()),
                          key=last_use)
        order = self.proxy_order[:]
        if not order:
            return []
        latest_tag = max(self.saved_statuses, key=lambda tag: self.saved_statuses[tag].get('grantIndex', 0), default=None)
        latest = self.saved_statuses.get(latest_tag, {})
        reset = read_countdown_reset(self.directory)
        if latest_tag in order and (latest.get('lastAttemptAt') or 0) > reset['requestedAt']:
            pivot = order.index(latest_tag) + 1
            order = order[pivot:] + order[:pivot]
        return [tag for tag in order if not disabled_marker(self.directory, tag).exists()]

    def scheduling_order(self):
        """Eligible endpoints in selection order."""
        now = round(time.time() * 1000)
        return [tag for tag in self.round_robin_order()
                if (self.saved_statuses.get(tag, {}).get('quarantineUntil') or 0) <= now]

    def schedule_settings(self):
        now = time.monotonic()
        if self._schedule_settings is None or now >= self._schedule_checked:
            self._schedule_settings = read_schedule_settings(self.directory)
            self._schedule_checked = now + 2
        return self._schedule_settings

    def shared_gap(self):
        return self.schedule_settings()['gapSeconds'] if self.shared_browser else SHARED_POST_SUCCESS_SECONDS

    def minimum_interval(self, interval):
        return self.shared_gap() if self.shared_browser else max(MIN_CHECK_INTERVAL_SECONDS, interval)

    def pool_due_at(self, target_gap):
        # A slow result can arrive long after the start-based deadline.
        rows = self.saved_statuses.values()
        started = max((max(row.get('lastAttemptAt') or 0, row.get('pendingAt') or 0) for row in rows), default=0)
        completed = max((row.get('lastCheck') or 0 for row in rows), default=0)
        if self.shared_browser:
            return max(started, completed) + self.shared_gap() * 1000
        return max(started + target_gap * 1000, completed + MIN_CHECK_INTERVAL_SECONDS * 1000)

    def result_recovery_needed(self):
        latest = max(self.saved_statuses.values(), key=lambda row: row.get('lastAttemptAt') or 0, default={})
        return (latest.get('lastAttemptAt') or 0) > (latest.get('lastCheck') or 0)

    def resource_order(self, interval=MIN_CHECK_INTERVAL_SECONDS):
        """Eligible endpoints for browser starts and preparations."""
        return self.scheduling_order()

    def target_pool_gap(self, now, interval, minimum=30):
        if not self.adaptive_pacing or not self.prepare_ahead or self.ready_tags is None:
            return minimum
        # Pacing successful cycles must not add idle time after a rejection or
        # while an earlier request is stalled. All per-proxy gates still apply.
        if self.result_recovery_needed():
            return minimum
        healthy = sum(recently_successful(row, now) for _, row in self.live_browser_rows(now))
        # A smaller pool needs pacing when a longer interval is configured.
        # Leave ten seconds below the one-minute target for local scheduling.
        return max(minimum, min(MAX_POOL_TARGET_SECONDS, max(MIN_CHECK_INTERVAL_SECONDS, interval) / max(1, healthy)))

    def can_start_browser(self, tag, sessions):
        # Untried endpoints share the browser slots with proven ones so the whole
        # pool is discovered and rotated. Site pauses, per-proxy backoff and the
        # caller's browser limit still bound how many can launch.
        return self.site_pause_until() <= round(time.time() * 1000)

    def preparation_due(self, status, province, now, interval):
        due = max(status.get('retryAt') or 0, status.get('quarantineUntil') or 0,
                  countdown_not_before(self.directory))
        last_check = status.get('lastCheck') or 0
        if last_check:
            due = max(due, last_check + POST_SUCCESS_PREPARATION_DELAY_MS)
        prepared_at = status.get('lastPreparationAt') or 0
        same_browser = prepared_at >= (status.get('lastStart') or 0)
        if prepared_at and same_browser and not last_check > prepared_at and status.get('province') == province:
            due = max(due, prepared_at + self.minimum_interval(interval) * 1000)
        return due

    def next_preparation_proxy(self, now, interval, requesting_tag):
        live = dict(self.live_browser_rows(now))
        for tag in self.resource_order(interval):
            row = live.get(tag, {})
            if not row or row.get('pendingAt') or row.get('preparingAt'):
                continue
            if tag != requesting_tag and (row.get('nextCheckAt') or 0) > now + LOCAL_RETRY_MS:
                continue
            if tag != requesting_tag and self.prepared_menu(row, now, row.get('province')):
                continue
            province = self.preparation_province(tag, now, interval)
            if self.preparation_due(row, province, now, interval) <= now:
                with try_manual_check(self.directory, tag) as available:
                    if available:
                        return tag
        return None

    def next_ready_proxy(self, now, interval, lookahead=0, province=None):
        sleeping = None
        wait_ms = self.minimum_interval(interval) * 1000
        for tag in self.scheduling_order():
            row = self.saved_statuses.get(tag, {})
            if tag in self.retiring_tags:
                continue
            if self.ready_tags is not None and tag not in self.ready_tags:
                continue
            if row.get('pendingAt') or row.get('preparingAt') or row.get('running') is False:
                continue
            if self.prepare_ahead and not self.prepared_menu(row, now, province or self.next_province()):
                continue
            due = max((row.get('lastAttemptAt') or 0) + wait_ms,
                      row.get('retryAt') or 0, row.get('quarantineUntil') or 0)
            if due <= now + lookahead and (not self.prepare_ahead or (row.get('warmUntil') or 0) > max(now, due)):
                with try_manual_check(self.directory, tag) as available:
                    if available:
                        # A future alarm must not hold up a peer asking now.
                        if (row.get('nextCheckAt') or 0) > now + LOCAL_RETRY_MS:
                            sleeping = sleeping or tag
                            continue
                        return tag
        return sleeping

    def sync_quarantine_resets(self, sessions):
        with self.lock, lock_proxy_settings(self.directory):
            if self.found_proxy:
                return
            for session in sessions:
                requested = read_quarantine_reset(self.directory, session.tag)
                if not requested:
                    continue
                saved = self.saved_statuses.get(session.tag, {})
                path = quarantine_reset_path(self.directory, session.tag)
                if requested <= saved.get('quarantineResetAt', 0):
                    path.unlink(missing_ok=True)
                    continue
                live = self.statuses.get(session.tag, {})
                if live.get('pendingAt') or live.get('preparingAt') or saved.get('kind') == 'possible_slots':
                    continue
                updated = {**saved, 'retryAt': None, 'failures': 0, 'nextCheckAt': None,
                           'quarantineResetAt': requested}
                if saved.get('pendingAt') or saved.get('preparingAt'):
                    updated.update(pendingAt=None, preparingAt=None, warmUntil=None, phase=None)
                self.report(session.tag, updated)
                session.failures = 0
                session.next_start = time.monotonic()
                path.unlink(missing_ok=True)
                logging.info('[%s] Quarantine and failure streak reset; normal scheduling limits still apply', session.tag)

    def sync_pool_reset(self, sessions):
        requested = read_pool_reset(self.directory)
        if requested <= self.pool_reset_at:
            return
        with self.lock, lock_proxy_settings(self.directory):
            if self.found_proxy or self.shared_pause or requested <= self.pool_reset_at:
                return
            updated = self.saved_statuses.copy()
            offsets = {}
            for tag, row in self.saved_statuses.items():
                if row.get('poolResetAt', 0) >= requested:
                    continue
                offsets[tag] = row['checks']
                new = {**row, 'checks': 0, 'poolResetAt': requested, 'retryAt': None,
                       'nextCheckAt': None, 'failures': 0, 'consecutiveCheckFailures': 0,
                       'lastFailedAttemptAt': 0, 'quarantineUntil': 0, 'quarantineResetAt': requested,
                       'resetAppliedAt': max(requested, row.get('resetAppliedAt', 0))}
                if tag not in self.statuses:
                    new.update(pendingAt=None, preparingAt=None, phase=None, warmUntil=None)
                updated[tag] = new
            if offsets:
                output = self.directory / 'status.json'
                temporary = output.with_suffix('.json.tmp')
                temporary.write_text(json.dumps(updated, indent=2) + '\n')
                temporary.chmod(0o600)
                temporary.replace(output)
                self.saved_statuses = updated
                self.statuses.update({tag: updated[tag] for tag in self.statuses})
                for session in sessions:
                    session.failures = 0
                    session.next_start = 0
                    if session.process is not None:
                        session.check_offset += offsets.get(session.tag, 0)
                    session.last_success_count = 0
                    session.bandwidth_sample = None
                logging.info('Pool reset. Proxy cooldowns, quarantines and check counts cleared.')
            self.pool_reset_at = requested
            self.health_dirty = True

    def sync_countdown_reset(self, sessions):
        reset = read_countdown_reset(self.directory)
        with self.lock:
            if self.found_proxy:
                return
            for session in sessions:
                if session.reset_applied_at >= reset['requestedAt']:
                    continue
                session.reset_applied_at = reset['requestedAt']
                saved = self.saved_statuses.get(session.tag, {})
                # A restart recreates sessions, but a persisted reset is already
                # consumed. Replaying it logs old failures and drops startup delays.
                if not saved or (saved.get('resetAppliedAt') or 0) >= reset['requestedAt']:
                    continue
                # A saved flow from an earlier process must not become a live
                # reservation when the reset publishes a fresh status report.
                if self.shared_browser and session.tag not in self.statuses:
                    saved = {**saved, 'preparingAt': None, 'pendingAt': None,
                             'warmUntil': None, 'phase': None}
                updated = apply_countdown_reset(saved, reset)
                if not saved.get('pendingAt') and not saved.get('preparingAt'):
                    session.failures = 0
                    session.next_start = time.monotonic() + max(0, reset['notBefore'] / 1000 - time.time())
                self.report(session.tag, updated)

    def next_province(self):
        mode = read_location(self.directory, self.province)
        latest = max(self.saved_statuses.values(), key=lambda row: row.get('grantIndex', 0), default={})
        if mode == 'alternate' and latest.get('grantIndex') and latest.get('assignedProvince') in {'Madrid', 'Barcelona'}:
            return 'Barcelona' if latest['assignedProvince'] == 'Madrid' else 'Madrid'
        grant_index = latest.get('grantIndex', 0) + 1
        return ('Madrid', 'Barcelona')[(grant_index - 1) % 2] if mode == 'alternate' else mode

    def scheduled_province(self, now, interval):
        preferred = self.next_province()
        if read_location(self.directory, self.province) != 'alternate':
            return preferred
        other = 'Barcelona' if preferred == 'Madrid' else 'Madrid'
        preferred_tag = self.next_ready_proxy(now, interval, province=preferred)
        other_tag = self.next_ready_proxy(now, interval, province=other)
        if (self.result_recovery_needed() and other_tag is not None
                and recently_successful(self.saved_statuses.get(other_tag, {}), now)
                and not recently_successful(self.saved_statuses.get(preferred_tag, {}), now)):
            return other
        return preferred if preferred_tag is not None or other_tag is None else other

    def preparation_province(self, tag, now, interval=MIN_CHECK_INTERVAL_SECONDS):
        preferred = self.next_province()
        if read_location(self.directory, self.province) != 'alternate':
            return preferred
        if self.replace_missing_city_menu(tag, preferred, now, interval, pool_gap(interval, self.proxy_count)):
            return preferred
        counts = {'Madrid': 0, 'Barcelona': 0}
        candidate = self.saved_statuses.get(tag, {})
        protect_ready_supply = productive_proxy(candidate, now)
        horizon = max(now + PREPARATION_LOOKAHEAD_MS,
                      (candidate.get('lastAttemptAt') or 0) + self.minimum_interval(interval) * 1000)
        for other, status in self.live_browser_rows(now):
            if other == tag:
                continue
            preparing = now - 300000 < (status.get('preparingAt') or 0) <= now
            parked = status.get('phase') == 'menu' and (status.get('warmUntil') or 0) > now
            if protect_ready_supply and preparing and not parked and not productive_proxy(status, now):
                continue
            # Count supply that can actually serve a turn by this browser's
            # preparation horizon, rather than every menu still cooling down.
            due = max((status.get('lastAttemptAt') or 0) + self.minimum_interval(interval) * 1000,
                      status.get('retryAt') or 0, status.get('quarantineUntil') or 0)
            if due > horizon or (parked and (status.get('warmUntil') or 0) <= max(now, due)):
                continue
            if (preparing or parked) and status.get('province') in counts:
                counts[status['province']] += 1
        return min(counts, key=lambda province: (counts[province], province != preferred))

    def live_browser_rows(self, now):
        for tag, status in self.saved_statuses.items():
            if ((self.ready_tags is not None and tag not in self.ready_tags)
                    or tag in self.retiring_tags or disabled_marker(self.directory, tag).exists()
                    or status.get('running') is not True or (status.get('retryAt') or 0) > now
                    or (status.get('quarantineUntil') or 0) > now):
                continue
            yield tag, status

    def replace_missing_city_menu(self, tag, province, now, interval=MIN_CHECK_INTERVAL_SECONDS, gap=30):
        live = dict(self.live_browser_rows(now))
        last_attempt = lambda status: max(status.get('lastAttemptAt') or 0, status.get('pendingAt') or 0)
        pool_due = max(now, self.pool_due_at(gap), countdown_not_before(self.directory))

        def check_due(status):
            return max(pool_due, last_attempt(status) + self.minimum_interval(interval) * 1000,
                       status.get('retryAt') or 0, status.get('quarantineUntil') or 0)

        candidates = []
        for candidate in self.resource_order(interval) or list(live):
            status = live.get(candidate, {})
            if status.get('province') == province or not self.prepared_menu(status, now, status.get('province')):
                continue
            with try_manual_check(self.directory, candidate) as available:
                if available:
                    candidates.append(candidate)
        if not candidates:
            return False
        candidate = min(candidates, key=lambda item: check_due(live[item]))
        if candidate != tag:
            return False
        candidate_due = check_due(live[candidate])
        protect_ready_supply = productive_proxy(self.saved_statuses.get(tag, {}), now)
        for status in live.values():
            preparing = now - 300000 < (status.get('preparingAt') or 0) <= now
            checking = now - 300000 < (status.get('pendingAt') or 0) <= now
            covered_preparation = preparing and (not protect_ready_supply or productive_proxy(status, now))
            if status.get('province') == province and (
                    checking or ((covered_preparation or self.prepared_menu(status, now, province))
                                 and check_due(status) <= candidate_due + PREPARATION_LOOKAHEAD_MS)):
                return False
        # Fresh forms take time: keep a city menu due within the preparation
        # lead, and rebuild just one earlier browser for a longer supply gap.
        return True

    @staticmethod
    def prepared_menu(status, now, province):
        return (status.get('running') is True and status.get('phase') == 'menu' and not status.get('preparingAt')
                and not status.get('pendingAt') and (status.get('warmUntil') or 0) > now
                and status.get('province') == province)

    def active_flow_count(self):
        # Saved rows can describe interrupted checks from an older runner. Only
        # this runner's reports and grants reserve live preparation capacity.
        return sum(bool(status.get('preparingAt') or status.get('pendingAt'))
                   for status in self.statuses.values())

    def flow_busy(self, tag):
        if self.shared_browser:
            live = self.statuses.get(tag)
            return bool(live and (live.get('preparingAt') or live.get('pendingAt')))
        row = self.saved_statuses.get(tag, {})
        return bool(row.get('preparingAt') or row.get('pendingAt'))

    def acquire_preparation(self, tag, interval, gap):
        self.sync_shared_pause()
        with self.lock, lock_proxy_settings(self.directory):
            now = round(time.time() * 1000)
            if self.shared_browser:
                gap = SHARED_PREPARATION_DELAY_SECONDS
            if self.shared_pause:
                return {'granted': False, 'retryAt': now + 10000}
            site_pause = self.site_pause_until()
            previous = self.saved_statuses.get(tag, {})
            if site_pause > now:
                return {'granted': False, 'retryAt': max(site_pause, previous.get('retryAt') or 0,
                                                       previous.get('quarantineUntil') or 0)}
            latest = max((row.get('lastPreparationAt') or 0 for row in self.saved_statuses.values()), default=0)
            province = self.preparation_province(tag, now, interval)
            due = max(latest + gap * 1000, self.preparation_due(previous, province, now, interval))
            if self.shared_browser:
                # Preparation overlaps the post-result window; only the check
                # turn itself must wait SHARED_POST_SUCCESS_SECONDS.
                completed = max((row.get('lastCheck') or 0 for row in self.saved_statuses.values()), default=0)
                due = max(due, completed + SHARED_PREPARATION_DELAY_SECONDS * 1000 if completed else 0)
            elif self.serial_checks:
                last_result = max((row.get('lastCheck') or 0 for row in self.saved_statuses.values()), default=0)
                if last_result:
                    due = max(due, last_result + POST_SUCCESS_PREPARATION_DELAY_MS)
            if (not self.prepare_ahead or self.found_proxy or tag in self.retiring_tags
                    or previous.get('running') is False or self.flow_busy(tag)
                    or disabled_marker(self.directory, tag).exists()):
                return {'granted': False, 'retryAt': max(due, now + gap * 1000)}
            if now < due:
                return {'granted': False, 'retryAt': due}
            active = self.active_flow_count()
            # Reserve the final flow for a prepared menu through the handoff to
            # the availability request. This also serializes the isolated pool.
            ready = (self.next_ready_proxy(now, interval, PREPARATION_LOOKAHEAD_MS,
                self.scheduled_province(now, interval))
                if not self.shared_browser and active == self.flow_limit - 1 else None)
            if (active >= self.flow_limit or
                    (ready is not None and ready != tag)):
                return {'granted': False, 'retryAt': max(due, now + LOCAL_RETRY_MS)}
            if not self.shared_browser:
                preferred = self.next_preparation_proxy(now, interval, tag)
                if preferred is not None and preferred != tag:
                    return {'granted': False, 'retryAt': now + LOCAL_RETRY_MS}
            with try_manual_check(self.directory, tag) as available:
                if not available:
                    return {'granted': False, 'retryAt': now + gap * 1000}
            self.report(tag, {**previous, 'checks': previous.get('checks', 0),
                             'kind': 'checking', 'preparingAt': now,
                             'pendingAt': None, 'lastPreparationAt': now, 'province': province,
                             'phase': 'province', 'warmUntil': None, 'message': 'Preparation granted.'})
            logging.info('[%s] Preparing appointment menu; province=%s', tag, province)
            return {'granted': True, 'province': province}

    def acquire_turn(self, tag, interval, gap, prepared_province=None):
        # Persist grants under the same lock as reports, so simultaneous alarms
        # and controller restarts cannot collapse the gap between proxies.
        with self.lock, lock_proxy_settings(self.directory):
            now = round(time.time() * 1000)
            if self.shared_browser:
                gap = self.shared_gap()
            site_pause = self.site_pause_until()
            previous = self.saved_statuses.get(tag, {})
            if site_pause > now:
                return {'granted': False, 'retryAt': max(site_pause, previous.get('retryAt') or 0,
                                                       previous.get('quarantineUntil') or 0)}
            last_attempt = lambda row: max(row.get('lastAttemptAt') or 0, row.get('pendingAt') or 0)
            wait_seconds = self.minimum_interval(interval)
            target_gap = self.shared_gap() if self.shared_browser else self.target_pool_gap(now, interval, gap)
            due = max(self.pool_due_at(target_gap), last_attempt(previous) + wait_seconds * 1000,
                      previous.get('retryAt') or 0, previous.get('quarantineUntil') or 0,
                      countdown_not_before(self.directory))
            if (self.shared_pause or self.found_proxy or tag in self.retiring_tags or self.flow_busy(tag) or
                    disabled_marker(self.directory, tag).exists()):
                return {'granted': False, 'retryAt': max(due, now + gap * 1000)}
            if (self.prepare_ahead and prepared_province in {'Madrid', 'Barcelona'} and now >= due
                    and self.prepared_menu(previous, now, prepared_province)
                    and self.ready_wait_started is None):
                self.ready_wait_started = now
            priority_expired = (self.prepare_ahead and self.ready_wait_started is not None
                                and now >= self.ready_wait_started + LOCAL_RETRY_MS)
            province = self.scheduled_province(now, interval) if self.prepare_ahead else self.next_province()
            # Ready reports are advisory. If the preferred worker does not
            # claim its turn, let a currently responding eligible worker run.
            if (priority_expired and prepared_province in {'Madrid', 'Barcelona'}
                    and read_location(self.directory, self.province) == 'alternate'
                    and self.prepared_menu(previous, now, prepared_province)):
                province = prepared_province
            if self.prepare_ahead:
                if prepared_province is not None and prepared_province != province:
                    if (read_location(self.directory, self.province) == 'alternate'
                            and not self.replace_missing_city_menu(tag, province, now, interval, gap)):
                        # This is only a local scheduler poll. Wake to reassess
                        # city supply before a long per-proxy cooldown ends.
                        return {'granted': False, 'retryAt': now + LOCAL_RETRY_MS}
                    return {'granted': False, 'retryAt': now + 1000, 'province': province}
                if prepared_province != province or not self.prepared_menu(previous, now, province):
                    return {'granted': False, 'retryAt': max(due, now + gap * 1000)}
            if now < due:
                return {'granted': False, 'retryAt': due}
            # Only live grants count. An interrupted runner can leave pending
            # timestamps on disk, but cannot deliver another result.
            if self.prepare_ahead and any(row.get('pendingAt') for row in self.statuses.values()):
                return {'granted': False, 'retryAt': now + LOCAL_RETRY_MS}
            if self.prepare_ahead and self.active_flow_count() >= self.flow_limit:
                return {'granted': False, 'retryAt': now + LOCAL_RETRY_MS}
            with try_manual_check(self.directory, tag) as available:
                if not available:
                    return {'granted': False, 'retryAt': now + gap * 1000}
            if (not priority_expired and self.proxy_order
                    and self.next_ready_proxy(now, interval, province=province) != tag):
                return {'granted': False, 'retryAt': max(due, now + LOCAL_RETRY_MS)}
            if self.shared_database is not None:
                try:
                    token, retry_ms = self.shared_database.claim(
                        self.shared_job_keys[tag], wait_seconds, math.ceil(target_gap), tag=tag)
                except OSError:
                    logging.warning('Shared database unavailable. Check dispatch paused.')
                    return {'granted': False, 'retryAt': round(time.time() * 1000) + 30000}
                now = round(time.time() * 1000)
                if token is None:
                    return {'granted': False, 'retryAt': now + retry_ms}
            grant_index = max((row.get('grantIndex', 0) for row in self.saved_statuses.values()), default=0) + 1
            self.report(tag, {**previous, 'checks': previous.get('checks', 0),
                             'kind': previous.get('kind', 'checking'), 'lastAttemptAt': now,
                             'grantIndex': grant_index, 'assignedProvince': province, 'pendingAt': now})
            self.request_path(tag).unlink(missing_ok=True)
            if self.shared_database is not None:
                self.shared_claims[tag] = token
            self.ready_wait_started = None
            logging.info('[%s] Check start granted; attempt=%d; minimum pool gap=%ss; target pool gap=%.3fs; province=%s',
                         tag, grant_index, gap, target_gap, province)
            return {'granted': True, 'province': province}

    def request_path(self, tag):
        return self.directory / 'check-requests' / (hashlib.sha256(tag.encode()).hexdigest() + '.json')

    def requested_check(self, tag, interval):
        with self.lock:
            status = self.saved_statuses.get(tag, {})
            if (self.found_proxy or status.get('pendingAt') or status.get('preparingAt') or not status.get('running') or
                    disabled_marker(self.directory, tag).exists() or not self.request_path(tag).exists()):
                return None
            return max(round(time.time() * 1000) + 1000, status.get('retryAt') or 0,
                       (status.get('lastAttemptAt') or 0) + interval * 1000,
                       countdown_not_before(self.directory))

    def requested_browser(self, tag, request_directory=None):
        with self.lock:
            path = browser_request_path(request_directory or self.directory, tag)
            try:
                request = json.loads(path.read_text())
            except FileNotFoundError:
                return None
            if not isinstance(request, dict):
                raise ValueError('Invalid browser request')
            requested = request.get('requestedAt')
            if 'bookingCheck' in request:
                status = self.saved_statuses.get(tag, {})
                if (self.found_proxy != tag or status.get('bookingTabOpen') is not True
                        or request['bookingCheck'] != status.get('lastCheck')):
                    return None
            elif self.found_proxy:
                return None
            if type(requested) is not int or not 0 < requested <= 10**16:
                raise ValueError('Invalid browser request')
            if (self.saved_statuses.get(tag, {}).get('browserOpenedAt') or 0) >= requested:
                path.unlink(missing_ok=True)
                return None
            return requested


class BrowserSession:
    def __init__(self, proxy, binary, directory, interval, controller, province='Barcelona', manual=False,
                 extension_setup=None, inspection_runtime=None, tag=None):
        parsed = urlparse(proxy)
        if parsed.scheme not in {'http', 'https'} or not parsed.username:
            raise ValueError('The extension runner requires authenticated HTTP(S) proxies')
        self.proxy = proxy
        self.tag = tag or f'{parsed.hostname}:{parsed.port}'
        self.binary = binary
        self.directory = directory / hashlib.sha256(proxy.encode()).hexdigest()[:12]
        self.directory.mkdir(exist_ok=True, mode=0o700)
        self.interval = interval
        self.controller = controller
        if controller.shared_database is not None:
            controller.shared_job_keys[self.tag] = proxy_job_key(proxy)
        self.province = province
        self.manual = manual
        self.inspection_runtime = inspection_runtime
        self.extension_setup = extension_setup
        self.static_resource_filter = not manual and inspection_runtime is None and extension_setup is None
        self.direct_api = (controller.prepare_ahead and not controller.single_proxy and not controller.shared_browser and not manual
                           and extension_setup is None and parsed.hostname != 'pr.oxylabs.io')
        self.process = self.server = self.relay = None
        self.crashpad_tag = None
        self.bandwidth_sample = None
        self.ownership = ProxyOwnership(proxy, self.directory / 'profile', shared=controller.shared_database is not None)
        self.next_start = 0
        self.next_inspection_start = 0
        self.started_at = 0
        self.failures = controller.saved_statuses.get(self.tag, {}).get('failures', 0)
        self.last_success_count = 0
        self.check_offset = 0
        self.reset_applied_at = 0

    def browser_alive(self):
        return self.process is not None and self.process.poll() is None

    def reset_session_reliability(self, rotated_at=None):
        with self.controller.lock, lock_proxy_settings(self.controller.directory):
            previous = self.controller.saved_statuses.get(self.tag, {})
            if not previous or previous.get('pendingAt') or previous.get('preparingAt'):
                return
            requested = rotated_at or max(round(time.time() * 1000), previous.get('quarantineResetAt', 0) + 1)
            self.controller.report(self.tag, {**previous, 'consecutiveCheckFailures': 0,
                'lastFailedAttemptAt': 0, 'quarantineUntil': 0, 'retryAt': None,
                'failures': 0, 'nextCheckAt': None, 'quarantineResetAt': requested})
        self.failures = 0
        self.next_start = time.monotonic()

    def start(self):
        self.ownership.acquire()
        try:
            self.start_owned_browser()
        except BaseException:
            self.close()
            raise

    def acquire_preparation(self):
        result = self.controller.acquire_preparation(self.tag, self.interval, PREPARATION_GAP_SECONDS)
        if not result.get('granted') or not self.static_resource_filter:
            return result
        previous = self.controller.saved_statuses.get(self.tag, {})
        if browser_inspection_active(previous):
            self.bandwidth_sample = None
            return result
        # Compare both settings on normal scheduled checks from the same proxies.
        # Removing the temporary marker returns every subsequent preparation to filtering.
        try:
            compare = int((self.controller.directory / 'bandwidth-comparison').read_text()) > time.time()
        except (OSError, ValueError):
            compare = False
        filtered = not compare or previous.get('checks', 0) % 2 == 0
        self.bandwidth_sample = {'start': self.relay.traffic_snapshot(), 'other_start': self.relay.other_host_snapshot(),
                                 'checks': previous.get('checks', 0),
                                 'startedAt': round(time.time() * 1000), 'filtered': filtered}
        return {**result, 'filterStaticResources': filtered}

    def booking_step(self, step, lastCheck, province):
        """Keep contact details in this winning bridge only, for one forward pass."""
        with self.controller.lock:
            status = self.controller.statuses.get(self.tag, {})
            if (self.inspection_runtime is not None or self.controller.found_proxy != self.tag
                    or status.get('kind') != 'possible_slots' or status.get('running') is not False
                    or status.get('lastCheck') != lastCheck or status.get('province') != province
                    or type(lastCheck) is not int or not 0 <= time.time() * 1000 - lastCheck < 300000):  # ICP's five-minute window
                return {}
            if self.controller.shared_database is not None and (
                    not self.controller.pause_id or self.controller.shared_pause != self.controller.pause_id):
                return {}
            if self.booking_plan is None:
                if step not in ('office', 'offer'):
                    return {}
                plan = take_preparation(self.controller.shared_database, self.server.current_applicant, province)
                self.booking_armed = plan is not None
                if plan is None:
                    preferences, _ = read_booking(self.controller.directory, shared_database=self.controller.shared_database)
                    if preferences['city'] not in ('either', province):
                        return {}
                    plan = {'city': preferences['city'], 'offices': preferences['offices']}
                self.booking_plan = plan
            else:
                allowed = {self.booking_next} if self.booking_next else set()
                if self.booking_next == 'confirm':
                    allowed |= {'sms', 'offer'}
                if self.booking_next == 'sms':
                    allowed |= {'receipt'}
                if not self.booking_armed and step not in ('office', 'offer'):
                    return {}
                if step not in allowed:
                    return {}
            self.booking_next = {'office': 'contact', 'contact': 'offer', 'offer': 'confirm',
                                 'confirm': 'receipt', 'sms': 'sms', 'receipt': None}[step]
            if step == 'contact':
                return {key: self.booking_plan.pop(key) for key in ('phone', 'email')}
            if step == 'confirm':
                return {'confirm': True}
            if step == 'sms':
                return {'confirm': True, 'sms': True}
            if step == 'receipt':
                self.booking_plan.clear()
                return {'receipt': True}
            if step == 'offer':
                for key in ('phone', 'email'):
                    self.booking_plan.pop(key, None)
            return {key: value for key, value in self.booking_plan.items() if key not in ('phone', 'email')}

    def report_status(self, status):
        with self.controller.lock:
            if self.check_offset:
                status = {**status, 'checks': max(0, status['checks'] - self.check_offset)}
            self.controller.report(self.tag, status)
        sample = self.bandwidth_sample
        if not sample:
            return
        if status.get('kind') == 'attention' and not (status.get('pendingAt') or status.get('preparingAt')):
            self.bandwidth_sample = None
            return
        if status.get('kind') not in {'no_slots', 'clave_only', 'possible_slots'} or status.get('checks', 0) <= sample['checks']:
            return
        self.bandwidth_sample = None
        if (status.get('staticResourceFilter') is not sample['filtered'] or
                (status.get('browserOpenedAt') or 0) >= sample['startedAt'] or
                (status.get('lastCheck') or 0) < sample['startedAt']):
            return
        end = self.relay.traffic_snapshot()
        delta = {key: end[key] - value for key, value in sample['start'].items()}
        logging.info('[%s] Check bandwidth: filter=%s; province=%s; check=%d; icp_upload=%d; icp_download=%d; other_upload=%d; other_download=%d',
                     self.tag, 'on' if sample['filtered'] else 'off', status.get('province', self.province), status['checks'],
                     delta['icp_upload'], delta['icp_download'], delta['other_upload'], delta['other_download'])
        destinations = {host: total - sample['other_start'].get(host, 0)
                        for host, total in self.relay.other_host_snapshot().items()}
        largest = sorted(((host, size) for host, size in destinations.items() if size > 0),
                         key=lambda item: item[1], reverse=True)[:10]
        if largest:
            logging.info('[%s] Check background destinations: check=%d; %s', self.tag, status['checks'],
                         '; '.join(f'{host}={size}' for host, size in largest))

    def create_relay(self, replace=None):
        return AuthenticatedProxyRelay(self.proxy, log_tag=self.tag, state_path=self.directory / 'proxy-session.json',
                                       on_rotate=self.reset_session_reliability,
                                       log_background_hosts=self.static_resource_filter,
                                       blocked_hosts=(*OPTIONAL_ANALYTICS_HOSTS, *STATIC_RESOURCE_HOSTS, *CHROME_BACKGROUND_HOSTS) if self.static_resource_filter else (),
                                       replace=replace)

    def start_owned_browser(self):
        self.check_offset = 0
        profile = self.directory / 'profile'
        if lock_owner_alive(profile / 'SingletonLock'):
            raise RuntimeError('This monitor browser profile is already running')
        (profile / 'SingletonLock').unlink(missing_ok=True)
        extension = self.directory / 'extension'
        extension.mkdir(exist_ok=True, mode=0o700)
        self.relay = self.create_relay()
        previous = self.controller.saved_statuses.get(self.tag, {})
        rotated_at = getattr(self.relay, 'rotated_at', 0)
        if type(rotated_at) in {int, float} and rotated_at > previous.get('quarantineResetAt', 0):
            self.reset_session_reliability(rotated_at)
        port_file = self.directory / 'bridge-port.txt'
        bridge_port = int(port_file.read_text()) if port_file.exists() else 0
        self.server = make_server(extension_id(extension), port=bridge_port,
                                  sms_path=self.controller.directory / 'sms-code.json')
        self.server.client_roster = self.controller.client_roster
        self.server.RequestHandlerClass = StatusHandler
        self.server.report_status = self.report_status
        self.booking_plan = self.booking_next = None
        self.booking_armed = False
        self.server.booking_step = self.booking_step
        self.server.site_pause_until = self.controller.site_pause_until
        self.server.countdown_reset = lambda: read_countdown_reset(self.controller.directory)
        self.server.requested_check = lambda: self.controller.requested_check(self.tag, self.interval)
        self.server.requested_browser = lambda: self.controller.requested_browser(self.tag, self.inspection_runtime)
        self.server.acquire_turn = lambda prepared_province=None: self.controller.acquire_turn(
            self.tag, self.interval, pool_gap(self.interval, self.controller.proxy_count), prepared_province)
        self.server.acquire_preparation = self.acquire_preparation
        dashboard_alerts = self.direct_api and os.environ.get('ICP_DASHBOARD_ALERTS') == '1'
        self.server.api_check = (ApiCheckBridge(self.controller, self.tag, self.ownership, self.directory,
                                                 dashboard_alerts=dashboard_alerts, proxy=self.proxy) if self.direct_api else None)
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.1}, daemon=True).start()
        port_file.write_text(str(self.server.server_address[1]) + '\n')
        port_file.chmod(0o600)
        address = f'http://127.0.0.1:{self.server.server_address[1]}'
        previous = self.controller.saved_statuses.get(self.tag, {})
        config = {'bridge': address, 'interval': self.interval, 'province': self.province, 'manualCheck': self.manual,
                  'prepareAhead': self.controller.prepare_ahead and not self.manual,
                  'freshForms': self.controller.single_proxy or self.controller.shared_browser,
                  'sharedBrowser': self.controller.shared_browser,
                  'postSuccessSeconds': self.controller.shared_gap(),
                  'initialChecks': previous.get('checks', 0),
                  'initialLastCheck': previous.get('lastCheck'),
                  'sharedDatabase': self.controller.shared_database is not None,
                  'directApi': self.direct_api,
                  'pythonApi': self.direct_api and os.environ.get('ICP_ENABLE_PYTHON_API') == '1',
                  'dashboardAlerts': dashboard_alerts,
                  'minimizeOnStart': self.direct_api,
                  'inspectionOnly': self.inspection_runtime is not None,
                  'startupRetryAt': previous.get('retryAt') if self.direct_api else None,
                  'startupId': secrets.token_hex(16)}
        worker_name = f"runner-{config['startupId']}.js"
        manifest = json.loads((ROOT / 'chrome-monitor/manifest.json').read_text())
        previous_manifest = extension / 'manifest.json'
        previous_version = json.loads(previous_manifest.read_text()).get('version') if previous_manifest.exists() else None
        manifest['version_name'] = manifest['version']
        manifest['version'] = next_extension_version(manifest['version'], previous_version)
        # Change both: a fresh URL avoids stale script code, and a new version
        # replaces Chrome's old worker registration instead of failing startup.
        manifest['background']['service_worker'] = worker_name
        manifest['permissions'].append('webNavigation')
        if self.static_resource_filter:
            manifest['permissions'].append('declarativeNetRequestWithHostAccess')
            manifest['declarative_net_request'] = {'rule_resources': [
                {'id': 'monitor_static_resources', 'enabled': True, 'path': 'static-resource-rules.json'}]}
            shutil.copyfile(ROOT / 'chrome-monitor/static-resource-rules.json', extension / 'static-resource-rules.json')
        if self.direct_api:
            manifest['permissions'] = list(dict.fromkeys([*manifest['permissions'], 'debugger', 'cookies']))
        elif self.controller.shared_browser:
            manifest['permissions'].append('cookies')
            manifest['content_scripts'][0]['run_at'] = 'document_end'
        manifest['host_permissions'] = ['https://icp.administracionelectronica.gob.es/*', f'{address}/*']
        if self.controller.shared_browser:
            manifest['host_permissions'].append('https://*.administracionelectronica.gob.es/*')

        (extension / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        for name in ('classify.js', 'booking.js', 'content.js', 'worker.js', 'api-check.js', 'popup.js', 'popup.html', 'popup.css', 'icon.png'):
            shutil.copyfile(ROOT / 'chrome-monitor' / name, extension / name)
        classifier = (ROOT / 'chrome-monitor/classify.js').read_text()
        worker = (ROOT / 'chrome-monitor/worker.js').read_text().removeprefix('importScripts("classify.js");\n')
        api_worker = (ROOT / 'chrome-monitor/api-check.js').read_text() if self.direct_api else ''
        (extension / worker_name).write_text(f'const ICP_RUNNER = {json.dumps(config)};\n{classifier}\n{api_worker}\n{worker}')
        if self.extension_setup:
            self.extension_setup(extension, worker_name)
        # The previous browser is closed before this bundle is replaced. Keep
        # one generated worker so repeated recoveries cannot grow disk use.
        for artifact in extension.glob('runner-*.js'):
            if artifact.name != worker_name and re.fullmatch(r'runner-[a-f0-9]{32}\.js', artifact.name):
                artifact.unlink()
        for artifact in extension.iterdir():
            # Chrome creates a metadata directory for compiled declarative rules.
            # It must remain searchable when the unpacked extension is relaunched.
            artifact.chmod(0o700 if artifact.is_dir() else 0o600)
        self.controller.report(self.tag, {**previous, 'checks': previous.get('checks', 0),
            'kind': 'checking', 'running': True, 'pendingAt': None, 'preparingAt': None, 'warmUntil': None, 'phase': None,
            'lastStart': round(time.time() * 1000), 'message': 'Starting the browser; awaiting its status.'})
        self.controller.statuses.pop(self.tag, None)
        browser_flags = [str(self.binary), f'--user-data-dir={profile.resolve()}',
            '--no-first-run', '--no-default-browser-check', f'--proxy-server={self.relay.url}',
            f'--load-extension={extension.resolve()}', *chrome_sandbox_flags()]
        if self.controller.shared_browser:
            browser_flags.extend(['--disable-background-timer-throttling', '--disable-backgrounding-occluded-windows',
                                  '--disable-renderer-backgrounding'])
            browser_flags.extend(getattr(self, 'window_flags', []))
        if self.static_resource_filter:
            # A fresh profile is created for every shared flow. Without these
            # flags Chrome re-downloads multi-megabyte component updates
            # through the same proxy and stalls ICP page loads.
            browser_flags.extend(['--disable-sync', '--disable-default-apps',
                                  '--disable-component-update', '--disable-background-networking',
                                  '--disable-domain-reliability', '--disable-breakpad', '--no-pings',
                                  '--disable-client-side-phishing-detection', '--metrics-recording-only',
                                  '--disable-component-extensions-with-background-pages',
                                  '--disable-features=OptimizationHints,MediaRouter,Translate,'
                                  'InterestFeedContentSuggestions,AutofillServerCommunication',
                                  '--proxy-bypass-list=' + ';'.join(CHROME_SECURITY_UPDATE_BYPASS)])
        disable_chrome_translate(profile)
        self.crashpad_tag = f'{os.getpid()}-{uuid4().hex}'
        environment = dict(os.environ, **{CRASHPAD_TAG_ENV: self.crashpad_tag})
        self.process = subprocess.Popen([*browser_flags, 'about:blank'], stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, env=environment)
        self.started_at = time.monotonic()
        logging.info('[%s] Browser started through its authenticated proxy; PID=%d', self.tag, self.process.pid)

    def try_start(self, opening=False):
        if not opening:
            parsed = urlparse(self.proxy)
            port = parsed.port or (443 if parsed.scheme == 'https' else 80)
            try:
                with socket.create_connection((parsed.hostname, port), timeout=3):
                    pass
            except OSError:
                self.recover('Proxy unreachable before ICP; retry scheduled')
                return False
        try:
            self.start()
        except ProxyInUse:
            self.next_start = time.monotonic() + 30
            logging.info('[%s] Proxy already has an open browser; skipping duplicate launch', self.tag)
            return False
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            self.recover('Browser startup failed; retry scheduled')
            logging.exception('[%s] Browser startup failed; retry scheduled', self.tag)
            return False
        return True

    def recover(self, message):
        self.close()
        self.failures += 1
        previous = self.controller.statuses.get(self.tag, self.controller.saved_statuses.get(self.tag, {}))
        delay = max(self.interval, min(1800, 300 * 2 ** min(self.failures - 1, 3)),
                    (previous.get('retryAt') or 0) / 1000 - time.time())
        self.next_start = time.monotonic() + delay
        self.controller.report(self.tag, {**previous, 'checks': previous.get('checks', 0),
            'running': True, 'pendingAt': None, 'preparingAt': None, 'warmUntil': None, 'phase': None,
            'kind': 'attention', 'message': message,
            'failures': self.failures, 'retryAt': round((time.time() + delay) * 1000)})
        logging.warning('[%s] %s; retry in %s seconds', self.tag, message, delay)

    def retire(self, status):
        self.next_start = time.monotonic() + max(0, restart_not_before(
            status, self.interval, self.controller.prepare_ahead) - time.time())
        self.close()

    def close(self):
        self.bandwidth_sample = None
        if self.process:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill(); self.process.wait()
            self.process = None
        cleanup_crashpad_handlers(self.crashpad_tag)
        self.crashpad_tag = None
        if self.server:
            self.server.shutdown(); self.server.server_close()
            self.server = None
        if self.relay:
            self.relay.close()
            self.relay = None
        self.ownership.release()


class SharedBrowserSession(BrowserSession):
    """One Chrome profile and tab, with one owned endpoint per complete form flow."""

    def __init__(self, sessions, index=0):
        first = sessions[0]
        super().__init__(first.proxy, first.binary, first.controller.directory, first.interval,
                         first.controller, first.province, tag=first.tag)
        self.worker_index = index
        self.window_flags = tiled_window_flags(index, self.controller.flow_limit)
        name = 'shared-browser' if index == 0 else f'shared-browser-{index + 1}'
        self.directory = self.controller.directory / name
        self.directory.mkdir(exist_ok=True, mode=0o700)
        if self.controller.ready_tags is None:
            self.controller.ready_tags = set()
        self.members = {session.tag: session for session in sessions}
        self.active = None
        self.started_wall = 0
        self.starting = False

    def start_owned_browser(self):
        # CitaYa-style fresh session: every proxy flow gets a clean Chrome
        # profile with no cookies, storage, cache or TLS session from the last IP.
        for stale in self.directory.glob('profile-stale-*'):
            shutil.rmtree(stale, ignore_errors=True)
        profile = self.directory / 'profile'
        if profile.exists():
            stale = self.directory / f'profile-stale-{uuid4().hex[:8]}'
            try:
                profile.rename(stale)
            except OSError:
                stale = profile
            shutil.rmtree(stale, ignore_errors=True)
        profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        super().start_owned_browser()
        self.started_wall = round(time.time() * 1000)

    def select_proxy(self):
        controller = self.controller
        now = round(time.time() * 1000)
        if controller.ready_tags is None:
            controller.ready_tags = set()
        if controller.found_proxy or controller.shared_pause:
            return now + LOCAL_RETRY_MS
        if self.active is not None:
            current = controller.statuses.get(self.tag, {})
            if controller.prepared_menu(current, now, current.get('province')):
                return now + LOCAL_RETRY_MS
            return None
        if controller.active_flow_count() >= controller.flow_limit:
            return now + LOCAL_RETRY_MS
        if controller.site_pause_until() > now:
            return controller.site_pause_until()
        wait_seconds = controller.minimum_interval(self.interval)
        completed = max((row.get('lastCheck') or 0 for row in controller.saved_statuses.values()), default=0)
        due = max(countdown_not_before(controller.directory),
                  completed + SHARED_PREPARATION_DELAY_SECONDS * 1000 if completed else 0)
        if due > now:
            return due
        earliest = now + 30000
        for tag in controller.scheduling_order():
            if tag in controller.ready_tags:
                continue
            member = self.members[tag]
            row = controller.saved_statuses.get(tag, {})
            if row.get('preparingAt') or row.get('pendingAt'):
                if tag not in controller.statuses:
                    controller.report(tag, {**row, 'pendingAt': None, 'preparingAt': None,
                                            'phase': None, 'warmUntil': None})
                    row = controller.saved_statuses.get(tag, row)
                else:
                    continue
            retry = max(row.get('retryAt') or 0, (row.get('lastAttemptAt') or 0) + wait_seconds * 1000,
                        (row.get('lastPreparationAt') or 0) + wait_seconds * 1000,
                        (row.get('lastCheck') or 0) + POST_SUCCESS_PREPARATION_DELAY_MS)
            if retry > now:
                earliest = min(earliest, retry)
                continue
            ownership = ProxyOwnership(member.proxy, self.directory / 'profile', shared=controller.shared_database is not None)
            try:
                # Every shared worker's Chrome uses the same session profile
                # directory, so a running Chrome there belongs to whichever
                # endpoint it currently holds; only the per-proxy lock proves
                # that another worker owns this endpoint.
                ownership.acquire(current_browser_pid=self.process.pid if self.process is not None else None,
                                  check_running=False)
            except ProxyInUse:
                continue
            try:
                if self.relay is not None:
                    self.relay = member.create_relay(replace=self.relay)
                    self.server.current_applicant = None
                    self.ownership.release()
            except BaseException:
                ownership.release()
                raise
            self.active, self.ownership = member, ownership
            self.tag, self.proxy = tag, member.proxy
            self.failures = row.get('failures', 0)
            self.bandwidth_sample = None
            controller.ready_tags.add(tag)
            try:
                tag_file = self.directory / 'worker-tag.txt'
                tag_file.write_text(tag + '\n')
                tag_file.chmod(0o600)
            except OSError:
                pass
            if self.process is not None:
                controller.report(tag, {**row, 'running': True, 'checks': row.get('checks', 0),
                    'pendingAt': None, 'preparingAt': None, 'phase': None, 'warmUntil': None,
                    'nextCheckAt': None, 'retryAt': None, 'lastStart': now,
                    'kind': 'checking', 'message': 'Selected for the next browser check.'})
                logging.info('[%s] Reusing Chrome PID=%d for the next form flow', tag, self.process.pid)
            return None
        return earliest

    def create_relay(self, replace=None):
        return self.active.create_relay(replace)

    def acquire_preparation(self):
        with self.controller.lock:
            now = round(time.time() * 1000)
            if self.starting or (self.process is not None and self.needs_fresh_session(now)):
                # Starting or about to recycle Chrome; do not start a flow in
                # the previous proxy's profile.
                return {'granted': False, 'retryAt': now + 1000}
            retry = self.select_proxy()
            if retry is not None:
                return {'granted': False, 'retryAt': retry}
            result = super().acquire_preparation()
            if not result['granted']:
                return result
            row = self.controller.saved_statuses[self.tag]
            return {**result, 'checks': row['checks'], 'lastCheck': row.get('lastCheck'),
                    'failures': row.get('failures', 0)}

    def tick(self):
        if self.controller.found_proxy:
            return
        if self.controller.shared_pause:
            if self.process:
                self.close()
                # The closed worker cannot complete its in-flight form. Keep
                # the persisted deadlines but release the live preparation slot.
                with self.controller.lock:
                    self.controller.statuses.pop(self.tag, None)
            return
        if self.process:
            if recover_unresponsive_browser(self, self.controller):
                return
            if self.needs_fresh_session(round(time.time() * 1000)):
                self.recycle()
            return
        if time.monotonic() < self.next_start:
            return
        with self.controller.lock:
            if self.select_proxy() is not None:
                return
            self.starting = True
        # Selection already owns the endpoint. Startup runs without the pool
        # lock so worker status and scheduling calls never time out while a
        # fresh Chrome profile is being prepared and launched.
        try:
            self.start_owned_browser()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            self.recover('Browser startup failed; retry scheduled')
            logging.exception('[%s] Browser startup failed; retry scheduled', self.tag)
        finally:
            with self.controller.lock:
                self.starting = False

    def needs_fresh_session(self, now):
        controller = self.controller
        if not self.started_wall or controller.found_proxy or controller.shared_pause:
            return False
        with controller.lock:
            row = controller.statuses.get(self.tag) or controller.saved_statuses.get(self.tag, {})
        if not row or row.get('pendingAt') or row.get('preparingAt'):
            return False
        if row.get('kind') in {'no_slots', 'clave_only'}:
            return (row.get('lastCheck') or 0) >= self.started_wall
        if row.get('kind') == 'attention' and row.get('running') is True:
            return (row.get('updatedAt') or 0) * 1000 >= self.started_wall
        return row.get('message') == 'Waiting for ICP site cooldown.'

    def recover(self, message):
        # One failed proxy must not hold a worker slot idle. Cool only that
        # endpoint down and let the next tick pick the next eligible proxy.
        self.close()
        self.failures += 1
        previous = self.controller.statuses.get(self.tag, self.controller.saved_statuses.get(self.tag, {}))
        delay = max(SHARED_FAILURE_RETRY_SECONDS,
                    (previous.get('retryAt') or 0) / 1000 - time.time())
        self.next_start = 0
        self.controller.report(self.tag, {**previous, 'checks': previous.get('checks', 0),
            'running': True, 'pendingAt': None, 'preparingAt': None, 'warmUntil': None, 'phase': None,
            'kind': 'attention', 'message': message,
            'failures': self.failures, 'retryAt': round((time.time() + delay) * 1000)})
        logging.warning('[%s] %s; switching to another proxy', self.tag, message)

    def recycle(self):
        logging.info('[%s] Closing Chrome for a fresh browser session', self.tag)
        self.close()
        self.next_start = 0

    def close(self):
        active = self.active
        super().close()
        self.active = None
        with self.controller.lock:
            if active is not None and self.controller.ready_tags is not None:
                self.controller.ready_tags.discard(active.tag)


class ManualCheckController(Controller):
    def acquire_turn(self, tag, interval, gap, prepared_province=None):
        with self.lock:
            if self.saved_statuses.get(tag, {}).get('lastAttemptAt'):
                return {'granted': False, 'retryAt': round(time.time() * 1000) + 30000}
            return super().acquire_turn(tag, interval, gap, prepared_province)


def run_manual_check(proxy, tag, binary, runtime, province, *, shared_database=None):
    with tempfile.TemporaryDirectory(prefix='manual-', dir=runtime) as directory:
        directory = Path(directory)
        controller = ManualCheckController(directory, province=province, shared_database=shared_database)
        session = BrowserSession(proxy, binary, directory, 300, controller, province, manual=True, tag=tag)
        result = {}
        try:
            # Take the lease before inspecting saved status so a concurrent pool
            # grant cannot start another check through this same endpoint.
            with try_manual_check(runtime, tag) as reserved:
                if not reserved:
                    return
                with lock_proxy_settings(runtime):
                    background = Controller(runtime)
                    if background.found_proxy:
                        return
                    if background.site_pause_until() > time.time() * 1000:
                        logging.info('[%s] Manual check skipped during the shared site pause', tag)
                        return
                    saved = background.saved_statuses.get(tag, {})
                    if (saved.get('quarantineUntil') or 0) > time.time() * 1000:
                        logging.info('[%s] Manual check waits for the proxy quarantine to expire', tag)
                        return
                    with (runtime / 'monitor.pid').open('a+') as handle:
                        try:
                            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            if saved.get('pendingAt'):
                                return
                try:
                    session.start()
                except ProxyInUse:
                    logging.info('[%s] Proxy already has an open browser; skipping duplicate launch', tag)
                    return
                deadline = time.monotonic() + 275
                while session.process.poll() is None and time.monotonic() < deadline:
                    result = controller.saved_statuses.get(tag, {})
                    if result.get('kind') in {'no_slots', 'clave_only', 'possible_slots', 'attention'}:
                        break
                    time.sleep(0.5)
            # Leave a completed check visible for inspection, including any possible slot.
            if result.get('kind') in {'no_slots', 'clave_only', 'possible_slots', 'attention'}:
                session.process.wait()
        finally:
            session.close()


def run_proxy_inspection(proxy, binary, runtime, province, tag, *, shared_database=None):
    pid_file = runtime / 'monitor.pid'
    def runner_id():
        try:
            return pid_file.read_text().strip()
        except FileNotFoundError:
            return None

    initial_runner = runner_id()
    with tempfile.TemporaryDirectory(prefix='inspect-', dir=runtime) as name:
        directory = Path(name)
        session = BrowserSession(proxy, binary, directory, 300, Controller(directory, shared_database=shared_database),
                                 province, inspection_runtime=runtime, tag=tag)
        try:
            session.start()
            while session.process.poll() is None and runner_id() == initial_runner:
                time.sleep(1)
        except ProxyInUse:
            logging.info('Existing proxy browser will handle the open request')
        finally:
            session.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--proxies', type=Path, help='Local proxy file for standalone use')
    parser.add_argument('--browser', default=os.environ.get('ICP_BROWSER_BINARY'))
    parser.add_argument('--interval', type=int, default=MIN_CHECK_INTERVAL_SECONDS, help='Seconds between starts per proxy (default: 30)')
    parser.add_argument('--runtime-dir', type=Path, default=ROOT / 'tmp/proxy-monitor')
    parser.add_argument('--province', choices=['Barcelona', 'Madrid'], default='Barcelona')
    parser.add_argument('--status', action='store_true', help='Read the live health snapshot without starting browsers')
    parser.add_argument('--require-shared', action='store_true', help='Refuse to run without a shared database')
    parser.add_argument('--serial-checks', action='store_true', help='Diagnostic: run one flow at a time instead of parallel preparation')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--shared-browser', action='store_true', help='Use one Chrome tab across scheduled proxy checks')
    mode.add_argument('--single-proxy', metavar='TAG', help='Continuously check one enabled proxy in its own Chrome session')
    mode.add_argument('--manual-proxy', metavar='HOST:PORT', help='Open a separate browser for one availability check')
    mode.add_argument('--inspect-proxy', metavar='HOST:PORT', help='Open a proxy browser without requesting a check')
    args = parser.parse_args()
    if args.status:
        try:
            snapshot = json.loads((args.runtime_dir / 'health.json').read_text())
            snapshot['stale'] = time.time() - snapshot['generatedAt'] > 60
        except (OSError, ValueError, KeyError, TypeError) as error:
            parser.error(f'Health snapshot unavailable: {type(error).__name__}')
        print(json.dumps(snapshot, indent=2))
        return
    try:
        shared_database = open_database()
        if args.require_shared and shared_database is None:
            parser.error('Shared database configuration is required')
        if shared_database is not None:
            if args.proxies is not None:
                parser.error('Shared mode uses the Firestore proxy list. Omit --proxies.')
            shared_database.check()
            entries = shared_database.monitor_proxies() if args.require_shared else shared_database.read_proxies()
            if not entries:
                parser.error('The shared proxy list is empty')
        else:
            path = args.proxies or ROOT / 'proxies.txt'
            proxies = load_proxies(path)
            entries = [(tag, url, True) for tag, url in zip(proxy_tags(proxies, path), proxies)]
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if args.interval < MIN_CHECK_INTERVAL_SECONDS:
        parser.error(f'--interval must be at least {MIN_CHECK_INTERVAL_SECONDS} seconds per proxy')
    try:
        binary = browser_binary(args.browser)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    run_monitor(province=args.province, interval=args.interval, runtime_dir=args.runtime_dir,
                binary=binary, shared_database=shared_database, entries=entries,
                require_shared=args.require_shared, serial_checks=args.serial_checks,
                shared_browser=args.shared_browser, single_proxy=args.single_proxy,
                manual_proxy=args.manual_proxy, inspect_proxy=args.inspect_proxy)


def run_monitor(*, province, interval, runtime_dir, binary, shared_database, entries,
                require_shared=False, serial_checks=False, shared_browser=False, single_proxy=None,
                manual_proxy=None, inspect_proxy=None, shared_workers=None):
    tags = [tag for tag, _, _ in entries]
    proxies = [url for _, url, _ in entries]
    identities = []
    for proxy in proxies:
        parsed = urlparse(proxy)
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        endpoint = f'{parsed.hostname}:{port}'
        identities.append((endpoint, parsed.username or '') if parsed.hostname in SESSION_PROXY_HOSTS else (endpoint, ''))
    if len(identities) != len(set(identities)) or len(tags) != len(set(tags)):
        raise SystemExit('The proxy list contains duplicate endpoints or FloppyData sessions')
    if single_proxy is not None:
        if single_proxy not in tags:
            raise SystemExit('The requested proxy is not configured')
        index = tags.index(single_proxy)
        if not entries[index][2] or (shared_database is None and disabled_marker(runtime_dir, single_proxy).exists()):
            raise SystemExit('The selected proxy is disabled')
        tags = [single_proxy]
        proxies = [proxies[index]]
    runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    runtime_dir.chmod(0o700)
    selected_proxy = manual_proxy or inspect_proxy
    if selected_proxy:
        for proxy, tag in zip(proxies, tags):
            if tag == selected_proxy:
                if shared_database is not None and manual_proxy and not entries[tags.index(tag)][2]:
                    raise SystemExit('The selected proxy is disabled in Firestore')
                mode = read_location(runtime_dir, province)
                province = province if mode == 'alternate' else mode
                if inspect_proxy:
                    run_proxy_inspection(proxy, binary, runtime_dir, province, tag, shared_database=shared_database)
                else:
                    run_manual_check(proxy, tag, binary, runtime_dir, province, shared_database=shared_database)
                return
        raise SystemExit('The requested proxy is not configured')
    process_lock = (runtime_dir / 'monitor.pid').open('a+')
    try:
        fcntl.flock(process_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        process_lock.close()
        raise SystemExit('A monitor is already using this runtime directory')
    clear_stale_scheduler_lease(shared_database)
    province_file = runtime_dir / 'province.txt'
    if province_file.exists() and province_file.read_text().strip() != province:
        process_lock.close()
        raise SystemExit('Use the original province for this runtime directory and switch cities in the dashboard')
    province_file.write_text(province + '\n')
    province_file.chmod(0o600)
    process_lock.seek(0); process_lock.truncate()
    process_lock.write(str(os.getpid()) + '\n'); process_lock.flush()
    (runtime_dir / 'monitor.pid').chmod(0o600)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    logging.getLogger().addFilter(RepeatedResultFilter())
    cleanup_crashpad_handlers()
    schedule = read_schedule_settings(runtime_dir)
    requested_workers = shared_workers if shared_workers is not None else schedule['workers']
    worker_count = (min(max(1, int(requested_workers)), max(1, len(proxies))) if shared_browser else 1)
    try:
        controller = Controller(runtime_dir, len(proxies), province, prepare_ahead=True, adaptive_pacing=True,
                                serial_checks=serial_checks, shared_database=shared_database,
                                single_proxy=single_proxy is not None, shared_browser=shared_browser,
                                shared_workers=worker_count)
    except (OSError, ValueError) as error:
        process_lock.close()
        raise SystemExit(str(error))
    controller.upgrade_quarantines()
    if shared_database is not None:
        for enabled in (True, False):
            set_proxies_disabled(runtime_dir, [tag for tag, _, active in entries if active == enabled], not enabled)
    sessions = [BrowserSession(proxy, binary, runtime_dir, interval, controller, province, tag=tag)
                for proxy, tag in zip(proxies, tags)]
    controller.proxy_order = [session.tag for session in sessions]
    controller.sync_pool_reset(sessions)
    if shared_browser:
        from playwright_monitor import ContextWorker, run_pool
        browsers = [ContextWorker(sessions, index=index) for index in range(worker_count)]
    else:
        browsers = []
    if controller.found_proxy:
        write_health(controller, sessions, province, interval, running=False, browser=browsers or None)
        logging.warning('A saved possible-slot result requires review; no browsers or checks started')
        process_lock.close()
        return
    if require_shared:
        (runtime_dir / 'dashboard-paused.json').unlink(missing_ok=True)
    startup_gap = BROWSER_START_GAP_SECONDS
    # Keep larger pools within the host's memory budget while retaining each browser profile.
    browser_limit = min(12, len(sessions))
    for session in ([] if browsers else sessions):
        remaining = max(0, restart_not_before(controller.saved_statuses.get(session.tag, {}), interval,
                                            controller.prepare_ahead) - time.time())
        session.next_start = time.monotonic() + remaining
        logging.info('[%s] Startup eligible in %s seconds; browser starts remain staggered', session.tag, round(remaining))
    caffeinate = shutil.which('caffeinate')
    sleep_guard = subprocess.Popen([caffeinate, '-i', '-w', str(os.getpid())],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) if caffeinate else None
    last_browser_start = -float('inf')
    last_browser_session = None
    next_health = 0
    try:
        if browsers:
            run_pool(browsers, sessions, binary)
            return
        while True:
            controller.sync_shared_pause()
            controller.sync_pool_reset(sessions)
            controller.sync_quarantine_resets(sessions)
            controller.sync_countdown_reset(sessions)
            controller.ready_tags = ready_proxy_tags(sessions, controller)
            positions = {tag: index for index, tag in enumerate(controller.resource_order(interval))}
            ordered_sessions = sorted(sessions, key=lambda session: positions.get(session.tag, len(sessions)))
            for session in ordered_sessions:
                if controller.found_proxy:
                    if session.tag != controller.found_proxy:
                        session.close()
                    continue
                if controller.shared_pause:
                    if session.process:
                        session.close()
                    continue
                status = controller.statuses.get(session.tag, {})
                opening = browser_request_path(controller.directory, session.tag).exists()
                disabled = disabled_marker(controller.directory, session.tag).exists()
                if disabled and session.process and not opening:
                    with controller.lock, lock_proxy_settings(controller.directory):
                        disabled = disabled_marker(controller.directory, session.tag).exists()
                        saved = controller.saved_statuses.get(session.tag, {})
                        never_granted = (saved.get('lastAttemptAt') or 0) < (saved.get('lastStart') or 0)
                        if disabled and not browser_inspection_active(saved) and (saved.get('running') is False or browser_turn_finished(saved) or
                                         (never_granted and not saved.get('pendingAt') and not saved.get('preparingAt'))):
                            session.retire(saved)
                if status and status.get('running') is False and not opening:
                    continue
                if status.get('kind') in {'no_slots', 'clave_only', 'possible_slots'} and status['checks'] > session.last_success_count:
                    session.last_success_count = status['checks']
                    session.failures = 0
                if recover_unresponsive_browser(session, controller):
                    next_health = 0
                    saved = controller.saved_statuses.get(session.tag, {})
                    if session is last_browser_session and (saved.get('lastAttemptAt') or 0) < (saved.get('lastStart') or 0):
                        last_browser_start = -float('inf')
                elif (session.process and status.get('kind') == 'attention'
                      and browser_turn_finished(status) and browser_restart_required(status)
                      and not browser_inspection_active(status)
                      and not browser_request_path(controller.directory, session.tag).exists()):
                    session.retire(status)
                quarantined = (controller.saved_statuses.get(session.tag, {}).get('quarantineUntil') or 0) > time.time() * 1000
                now = time.monotonic()
                opening = opening and now >= session.next_inspection_start
                eligible = not disabled and not quarantined and now >= session.next_start
                if not session.process and (opening or eligible) and now >= last_browser_start + startup_gap:
                    if not opening and not controller.can_start_browser(session.tag, sessions):
                        continue
                    if sum(item.process is not None for item in sessions) >= browser_limit:
                        if not release_idle_browser(sessions, controller, incoming_tag=None if opening else session.tag):
                            continue
                    started = session.try_start(opening=True) if opening else session.try_start()
                    if started:
                        last_browser_start = time.monotonic()
                        last_browser_session = session
                    elif opening:
                        session.next_inspection_start = time.monotonic() + 30
            if controller.health_dirty or time.monotonic() >= next_health:
                write_health(controller, sessions, province, interval, browser=browsers or None)
                next_health = time.monotonic() + 15
            time.sleep(1)
    except KeyboardInterrupt:
        logging.info('Stopping the proxy monitor')
    finally:
        for session in (browsers if browsers else sessions):
            session.close()
        clear_stale_scheduler_lease(shared_database)
        write_health(controller, sessions, province, interval, running=False, browser=browsers or None)
        if sleep_guard:
            sleep_guard.terminate(); sleep_guard.wait()
        process_lock.close()


if __name__ == '__main__':
    main()
