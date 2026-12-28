"""Shared settings for the monitor and its local dashboard."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import time
from pathlib import Path

LOCATION_MODES = {'Madrid', 'Barcelona', 'alternate'}
MIN_CHECK_INTERVAL_SECONDS = 30
SCHEDULE_WORKERS_RANGE = (1, 8)
SCHEDULE_GAP_RANGE = (5, 300)
DEFAULT_SCHEDULE_SETTINGS = {'workers': 5, 'gapSeconds': 20}
SESSION_PROXY_HOSTS = {'isp.decodo.com', 'es.decodo.com', 'geo.g-w.info', 'pr.oxylabs.io', 'proxy.soax.com'}


MONITOR_CONFIG = Path(__file__).resolve().with_name('monitor.config.json')


def monitor_runtime(settings):
    root = MONITOR_CONFIG.parent
    if settings.get('runtime_dir'):
        return (root / Path(settings['runtime_dir']).expanduser()).resolve()
    # Reuse existing profiles, cooldowns and history when upgrading.
    for name in ('monitor', 'proxy-monitor-madrid', 'proxy-monitor-barcelona'):
        directory = root / 'tmp' / name
        if directory.is_dir():
            return directory.resolve()
    return root / 'tmp' / 'monitor'


def initialize_location(directory, default):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with lock_proxy_settings(directory):
        if not (directory / 'location-settings.json').exists():
            write_location(directory, default)


def runtime_province(directory):
    # The original province identifies old log records and saved browser profiles.
    marker = directory / 'province.txt'
    return marker.read_text().strip() if marker.exists() else 'Madrid'


def read_monitor_config():
    try:
        settings = json.loads(MONITOR_CONFIG.read_text())
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, UnicodeError):
        raise ValueError('Invalid JSON in monitor.config.json.') from None
    if not isinstance(settings, dict) or set(settings) - {'province', 'interval', 'browser', 'runtime_dir', 'database_url'}:
        raise ValueError('Check the settings in monitor.config.json against monitor.config.example.json.')
    if settings.get('province', 'Barcelona') not in ('Barcelona', 'Madrid', 'alternate'):
        raise ValueError('Set province to Barcelona, Madrid or alternate in monitor.config.json.')
    interval = settings.get('interval', MIN_CHECK_INTERVAL_SECONDS)
    if type(interval) is not int or interval < MIN_CHECK_INTERVAL_SECONDS:
        raise ValueError(f'interval must be an integer of at least {MIN_CHECK_INTERVAL_SECONDS} seconds.')
    for key in ('browser', 'runtime_dir', 'database_url'):
        value = settings.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f'{key} must be a nonempty string or null in monitor.config.json.')
    return settings


def browser_request_path(directory, tag):
    return Path(directory) / 'browser-requests' / (hashlib.sha256(tag.encode()).hexdigest() + '.json')


def read_countdown_reset(directory):
    path = Path(directory) / 'countdown-reset.json'
    if not path.exists():
        return {'notBefore': 0, 'requestedAt': 0}
    data = json.loads(path.read_text())
    deadline = data.get('notBefore') if isinstance(data, dict) else None
    if type(deadline) is not int or not 0 <= deadline <= 10**16:
        raise ValueError('Invalid saved countdown reset')
    requested = data.get('requestedAt', 0)
    if type(requested) is not int or not 0 <= requested <= deadline:
        raise ValueError('Invalid countdown reset generation')
    return {'notBefore': deadline, 'requestedAt': requested}


def countdown_not_before(directory):
    return read_countdown_reset(directory)['notBefore']


def apply_countdown_reset(status, reset):
    if reset['requestedAt'] <= status.get('resetAppliedAt', 0):
        return status
    updated = {**status, 'resetAppliedAt': reset['requestedAt']}
    # A reset must not change the outcome or backoff of a check already underway.
    if not status.get('pendingAt') and not status.get('preparingAt') and status.get('kind') != 'possible_slots':
        updated.update(retryAt=None, failures=0, nextCheckAt=reset['notBefore'])
    return updated


def reset_countdowns(directory):
    with lock_proxy_settings(directory):
        requested = round(time.time() * 1000)
        deadline = requested + 30000
        output = Path(directory) / 'countdown-reset.json'
        temporary = output.with_suffix('.json.tmp')
        temporary.write_text(json.dumps({'notBefore': deadline, 'requestedAt': requested}) + '\n')
        temporary.chmod(0o600)
        temporary.replace(output)
    return deadline


def quarantine_reset_path(directory, tag):
    return Path(directory) / 'quarantine-resets' / (hashlib.sha256(tag.encode()).hexdigest() + '.json')


def read_quarantine_reset(directory, tag):
    try:
        data = json.loads(quarantine_reset_path(directory, tag).read_text())
    except FileNotFoundError:
        return 0
    requested = data.get('requestedAt') if isinstance(data, dict) else None
    if type(requested) is not int or not 0 < requested <= 10**16 or set(data) != {'requestedAt'}:
        raise ValueError('Invalid saved quarantine reset')
    return requested


def request_quarantine_reset(directory, tag):
    with lock_proxy_settings(directory):
        requested = round(time.time() * 1000)
        output = quarantine_reset_path(directory, tag)
        output.parent.mkdir(mode=0o700, exist_ok=True)
        temporary = output.with_suffix('.json.tmp')
        temporary.write_text(json.dumps({'requestedAt': requested}) + '\n')
        temporary.chmod(0o600)
        temporary.replace(output)
    return requested


def read_location(directory, default='Madrid'):
    path = Path(directory) / 'location-settings.json'
    if not path.exists():
        return default
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or set(data) != {'mode'} or data['mode'] not in LOCATION_MODES:
        raise ValueError('Invalid saved location mode')
    return data['mode']


def write_location(directory, mode):
    if mode not in LOCATION_MODES:
        raise ValueError('Choose Madrid, Barcelona or alternate')
    output = Path(directory) / 'location-settings.json'
    temporary = output.with_suffix('.json.tmp')
    temporary.write_text(json.dumps({'mode': mode}) + '\n')
    temporary.chmod(0o600)
    temporary.replace(output)


def read_schedule_settings(directory):
    path = Path(directory) / 'schedule-settings.json'
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError, TypeError):
        return dict(DEFAULT_SCHEDULE_SETTINGS)
    if not isinstance(data, dict):
        return dict(DEFAULT_SCHEDULE_SETTINGS)
    workers = data.get('workers')
    gap = data.get('gapSeconds')
    low, high = SCHEDULE_WORKERS_RANGE
    if type(workers) is not int or not low <= workers <= high:
        workers = DEFAULT_SCHEDULE_SETTINGS['workers']
    low, high = SCHEDULE_GAP_RANGE
    if type(gap) is not int or not low <= gap <= high:
        gap = DEFAULT_SCHEDULE_SETTINGS['gapSeconds']
    return {'workers': workers, 'gapSeconds': gap}


def write_schedule_settings(directory, data):
    if not isinstance(data, dict) or set(data) != {'workers', 'gapSeconds'}:
        raise ValueError('Invalid scheduling settings.')
    workers, gap = data['workers'], data['gapSeconds']
    low, high = SCHEDULE_WORKERS_RANGE
    if type(workers) is not int or not low <= workers <= high:
        raise ValueError(f'Parallel Chrome workers must be between {low} and {high}.')
    low, high = SCHEDULE_GAP_RANGE
    if type(gap) is not int or not low <= gap <= high:
        raise ValueError(f'Gap between checks must be between {low} and {high} seconds.')
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    output = directory / 'schedule-settings.json'
    temporary = output.with_suffix('.json.tmp')
    temporary.write_text(json.dumps({'workers': workers, 'gapSeconds': gap}) + '\n')
    temporary.chmod(0o600)
    temporary.replace(output)
    return {'workers': workers, 'gapSeconds': gap}


def disabled_marker(directory, tag):
    return Path(directory) / 'disabled-proxies' / hashlib.sha256(tag.encode()).hexdigest()


@contextmanager
def try_manual_check(directory, tag):
    path = Path(directory) / f'manual-{hashlib.sha256(tag.encode()).hexdigest()}.lock'
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, 'rb') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


@contextmanager
def lock_proxy_settings(directory):
    descriptor = os.open(Path(directory) / 'proxy-settings.lock', os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, 'rb') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def set_proxy_disabled(directory, tag, disabled):
    set_proxies_disabled(directory, [tag], disabled)


def set_proxies_disabled(directory, tags, disabled):
    with lock_proxy_settings(directory):
        markers = [disabled_marker(directory, tag) for tag in dict.fromkeys(tags)]
        previous = {marker: marker.exists() for marker in markers}
        try:
            for marker in markers:
                if disabled:
                    marker.parent.mkdir(mode=0o700, exist_ok=True)
                    marker.touch(mode=0o600)
                else:
                    marker.unlink(missing_ok=True)
        except OSError:
            for marker, existed in previous.items():
                if existed:
                    marker.touch(mode=0o600)
                else:
                    marker.unlink(missing_ok=True)
            raise
