"""Localhost control dashboard for the existing ICP proxy monitor."""
import argparse
import csv
import fcntl
import hashlib
import json
import logging
import math
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import re
import time
import webbrowser
from datetime import datetime
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit
from cita_monitor import SESSION_TAG_PREFIX, SUPPORT_ID_PATTERN, load_proxies, proxy_tags
from monitor_settings import (LOCATION_MODES, MIN_CHECK_INTERVAL_SECONDS, SESSION_PROXY_HOSTS, browser_request_path, countdown_not_before, disabled_marker, read_location,
                              quarantine_reset_path, read_pool_reset, request_pool_reset, request_quarantine_reset, reset_countdowns, set_proxies_disabled, set_proxy_disabled, write_location)
from booking_preferences import prepare_once, read_booking, write_preferences
from cita_monitor import load_email_settings, save_email_settings, send_slot_email
from client_roster import ClientRoster
from notification_bridge import write_sms_code
from monitor_settings import (initialize_location, lock_proxy_settings, monitor_runtime, read_schedule_settings,
                              runtime_province, write_schedule_settings)
from sqlite_database import open_database
from monitor_alerts import alert_status, check_alerts, public_evidence, read_json
from proxy_monitor import Controller, downloaded_browser
from setup_monitor import ensure_dependencies

from monitor_paths import FROZEN, ROOT

MODES = {'checking', 'cooldown', 'waiting', 'waiting_for_browser', 'starting', 'stopped', 'possible_slots'}
PHASES = {'province', 'procedure', 'information', 'identity', 'menu', 'result'}
BOOKING_STAGES = {'office', 'contact', 'offer', 'selected', 'confirming', 'sms', 'receipt', 'booked', 'manual'}
BOOKING_REFERENCE = re.compile(r'(?=[A-Z0-9-]{5,64}\Z)(?=.*[0-9])[A-Z0-9]+(?:-[A-Z0-9]+)*')
PROXY_CATEGORIES = {
    'decodo': 'Decodo ISP',
    'dataimpulse': 'DataImpulse',
    'oxylabs': 'Oxylabs ISP',
    'oxylabs_dc': 'Oxylabs DC',
    'oxylabs_mobile': 'Oxylabs Mobile',
    'oxylabs_residential': 'Oxylabs Residential',
    'floppydata': 'FloppyData Residential',
    'soax': 'SOAX Residential / Mobile',
    'residential': 'Webshare Residential',
    'webshare': 'Webshare Proxy Server',
    'other': 'Other',
}
PROXY_ID_PATTERN = r'(?:(?:ES-)?[0-9]{5}(?:-[a-f0-9]{10})?|WS-[a-f0-9]{10}|DI-[0-9]{5}|DC-[1-9][0-9]{0,4}|OX-[1-9][0-9]{0,4}(?:-[a-f0-9]{10})?|FD-[1-9][0-9]{0,4}(?:-[a-f0-9]{10})?|SX-[1-9][0-9]{0,4}(?:-[a-f0-9]{10})?)'


def valid_proxy_category(category):
    return (isinstance(category, str) and category == category.strip()
            and (category in PROXY_CATEGORIES or re.fullmatch(r'[A-Za-z][A-Za-z0-9 _-]{0,39}', category) is not None))


def proxy_category_label(category):
    return PROXY_CATEGORIES.get(category, category)


def number(value):
    return value if type(value) in {int, float} and math.isfinite(value) and 0 <= value <= 10**16 else None


def describe_event(message):
    """Generate display text from known events; never publish arbitrary log text."""
    if message == 'Pool reset. Proxy cooldowns, quarantines and check counts cleared.':
        return 'system', 'Pool reset', 'Proxy cooldowns, quarantines and check counts cleared'
    pause = re.fullmatch(r'ICP rejected (?:access|requests across several endpoints)\. New checks and preparation paused for (five|5|30) minutes\.', message)
    if pause:
        minutes = 30 if pause[1] == '30' else 5
        return 'error', 'ICP rejected access', f'All new checks paused for {minutes} minutes'
    if message.startswith('Waiting for ICP site cooldown.'):
        return 'system', 'Waiting for ICP site cooldown', 'No further form submissions will start during the pause'
    if message.startswith('Preparing the official forms before the next slot check.') or message.startswith('Preparing appointment menu;'):
        return 'step', 'Preparing appointment menu', 'The final slot check waits for its scheduled turn'
    if message.startswith('Appointment menu ready; waiting for the scheduled slot check.'):
        return 'step', 'Waiting at appointment menu', 'One click remains; waiting for the scheduled slot check'
    if message.startswith('Checking slots from the prepared appointment menu.'):
        return 'step', 'Checking slots', 'The scheduled turn is submitting the prepared appointment menu'
    if message.startswith('Checking slots with a direct availability request.'):
        return 'step', 'Checking slots with direct API', 'One availability request; no duplicate native submission'
    if message.startswith('Checking from the restored appointment menu.'):
        return 'step', 'Restored appointment menu', 'Checking from the previous form'
    if message.startswith('No appointments available.'):
        return 'result', 'No appointments available', 'Final availability result'
    if message.startswith('No slots without Cl@ve; Cl@ve slots are offered.'):
        return 'result', 'Cl@ve route offered', 'No slots on the route without Cl@ve'
    if message.startswith('Possible appointment found.'):
        return 'slot', 'Possible appointment found', 'Review the preserved browser. Nothing has been booked.'
    match = re.search(r'Checking through the official (province|procedure|information|identity|menu|result) form', message)
    if match:
        return 'step', f'{match[1].capitalize()} form', 'Following the official appointment flow'
    match = re.search(r'Preparing through the official (province|procedure|information|identity|menu) form', message)
    if match:
        return 'step', f'Preparing {match[1]} form', 'The final slot check waits for its scheduled turn'
    if message.startswith('Check start granted;'):
        return 'start', 'Check started', 'The shared scheduler granted a turn'
    if message.startswith('Starting a fresh official form check.'):
        return None
    match = re.fullmatch(r'CONNECT rejected with HTTP (\d{3})(?:; target=(icp|other))?', message)
    if match:
        target = {'icp': 'ICP connection', 'other': 'Other browser traffic', None: 'Destination not recorded'}[match[2]]
        return ('system' if match[2] == 'other' else 'error'), f'Proxy returned HTTP {match[1]}', target
    match = re.fullmatch(r'Proxy connection failed during ([a-z_]+) \(([A-Za-z]+)\)(?:; target=(icp|other|unknown))?', message)
    if match and match[1] in {'client_request', 'proxy_connect', 'proxy_tls', 'connect_response', 'tunnel_data', 'http_data'}:
        target = {'icp': 'ICP', 'other': 'Other browser traffic'}.get(match[3], 'Unknown destination')
        reason = 'Timed out' if match[2] == 'TimeoutError' else 'Connection failed'
        return ('system' if match[3] == 'other' else 'error'), f'{reason}: {match[1].replace("_", " ")}', target
    if message.startswith('Monitoring paused:'):
        if message.startswith('Monitoring paused: ICP returned 429 Too Many Requests'):
            return 'error', 'Site rate limit (429)', 'Proxy quarantined; repeated 429s pause the whole pool.'
        support = re.search(rf'(?:^|\. )Support ID: ({SUPPORT_ID_PATTERN})\.', message)
        identifier = support[1] if support else None
        if 'local direct-check setup' in message:
            detail = ('Session ownership mismatch. No availability request was authorized.'
                      if 'Session ownership mismatch.' in message else 'No availability result was confirmed.')
            return 'error', 'Local check setup failed', detail
        phase = re.search(r'on the (province|procedure|information|identity|menu|result) page', message)
        detail = f'{phase[1].capitalize()} page' if phase else 'Check did not reach a final availability result'
        page_load = re.search(r'ICP page did not load within (\d+) seconds', message)
        if page_load:
            delay = f'Attempt ended after {page_load[1]} seconds; failure cooldown applies'
            return 'error', 'Page did not load', f'{detail}. {delay}' if phase else delay
        if 'browser navigation failed' in message.lower():
            return 'error', 'Browser could not load the page', detail
        if 'form preparation did not finish within' in message:
            return 'error', 'Form preparation timed out', 'Failure cooldown applies'
        if 'did not finish within' in message or 'direct availability check timed out' in message:
            return 'error', 'Availability check timed out', 'Failure cooldown applies'
        if 'expected form control is missing' in message or 'unfamiliar form' in message:
            return 'error', 'Expected form not found', detail
        if 'rejected' in message.lower() or 'blocked' in message.lower() or 'access-denied' in message.lower():
            rejected = detail if phase else 'Failure cooldown applies'
            if message.startswith('Monitoring paused: ICP rejected access (HTTP 403 Forbidden)'):
                rejected = f'HTTP 403 Forbidden · {rejected}'
            return 'error', 'Site rejected the request', f'{rejected} · ICP support ID {identifier}' if identifier else rejected
        if 'ICP returned an empty document' in message:
            return 'error', 'Site returned an empty page', detail
        return 'error', 'Check needs attention', detail
    if message.startswith('Browser started through its authenticated proxy'):
        return 'system', 'Browser connected', 'Using its saved proxy profile'
    if message.startswith('Proxy already has an open browser;'):
        return 'system', 'Proxy already in use', 'Skipped a duplicate browser; other proxies continue'
    quarantine = re.fullmatch(r'Proxy quarantined for ([1-9][0-9]{0,3}) minutes after repeated failed checks', message)
    if quarantine:
        return 'error', 'Proxy quarantined', f'Skipped for {quarantine[1]} minutes after repeated failed checks'
    if message.startswith('Starting the browser;'):
        return None
    if message.startswith('Browser stopped or stalled;'):
        return 'error', 'Browser stopped responding', 'Recovery scheduled with cooldown preserved'
    if message.startswith('Direct availability check timed out;'):
        return 'error', 'Availability check timed out', 'Recovery scheduled with cooldown preserved'
    if message.startswith('Browser startup failed;'):
        return 'error', 'Browser could not start', 'Recovery scheduled'
    if message.startswith('Proxy unreachable before ICP;'):
        return 'error', 'Proxy unreachable before ICP', 'Recovery scheduled with cooldown preserved'
    if message.startswith('Startup eligible in '):
        return 'system', 'Waiting to resume', 'Saved cooldown preserved'
    if message == 'Stopping the proxy monitor':
        return 'system', 'Monitor stopping', 'Browser sessions are closing'
    if message.startswith('A saved possible-slot result requires review;'):
        return 'slot', 'Saved possible slot needs review', 'Further checks remain stopped'
    return None


def proxy_id(tag):
    endpoint, separator, session = tag.partition('#')
    host, _, port = endpoint.rpartition(':')
    if not re.fullmatch(r'[0-9]{1,5}', port) or not 1 <= int(port) <= 65535:
        return None
    if separator and (host not in SESSION_PROXY_HOSTS or not re.fullmatch(r'[a-f0-9]{10}', session)):
        return None
    if host == 'isp.decodo.com' and len(port) == 5:
        return port + (f'-{session}' if session else '')
    if host == 'es.decodo.com' and len(port) == 5:
        return f'ES-{port}' + (f'-{session}' if session else '')
    if host == 'gw.dataimpulse.com' and 10000 <= int(port) <= 20000:
        return f'DI-{port}'
    if host == 'dc.oxylabs.io':
        return f'DC-{int(port)}'
    if host in {'isp.oxylabs.io', 'pr.oxylabs.io'}:
        return f'OX-{int(port)}' + (f'-{session}' if session else '')
    if host == 'geo.g-w.info':
        return f'FD-{int(port)}' + (f'-{session}' if session else '')
    if host == 'proxy.soax.com':
        return f'SX-{int(port)}' + (f'-{session}' if session else '')
    try:
        IPv4Address(host)
    except ValueError:
        return None
    return 'WS-' + hashlib.sha256(tag.encode()).hexdigest()[:10]


def normalize_proxy(value, username='', password=''):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 2048:
        raise ValueError('Enter a proxy address.')
    if any(not isinstance(item, str) or len(item) > 1024 for item in (username, password)):
        raise ValueError('Proxy credentials are too long.')
    value = value.strip()
    if any(character.isspace() for character in value):
        raise ValueError('The proxy address cannot contain whitespace.')
    if '://' not in value and '@' not in value and value.count(':') == 3:
        host, port, username, password = value.split(':')
        value = f'{host}:{port}'
    if '://' not in value:
        value = 'http://' + value
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise ValueError('Enter a valid proxy address and port.') from error
    if parsed.scheme not in {'http', 'https'} or not host or port is None:
        raise ValueError('Use an authenticated http or https proxy with an explicit port.')
    if parsed.path not in {'', '/'} or parsed.query or parsed.fragment:
        raise ValueError('Enter only the proxy address, without a path or query.')
    if (username or password) and (parsed.username is not None or parsed.password is not None):
        raise ValueError('Enter credentials in the address or the credential fields, not both.')
    if parsed.username is not None:
        if not parsed.username or parsed.password is None:
            raise ValueError('Enter both a proxy username and password.')
        credentials = f'{parsed.username}:{parsed.password}@'
    elif username or password:
        if not username or not password:
            raise ValueError('Enter both a proxy username and password.')
        credentials = f'{quote(username, safe="")}:{quote(password, safe="")}@'
    else:
        raise ValueError('Enter the proxy username and password, either separately or in the URL.')
    tag = f'{host}:{port}'
    if not proxy_id(tag):
        raise ValueError('Use a supported Decodo, DataImpulse, Oxylabs, FloppyData, SOAX, or IPv4 proxy address.')
    return f'{parsed.scheme}://{credentials}{tag}', tag


def parse_proxy_file(content, input_format='auto'):
    if not isinstance(content, str) or not content.strip() or len(content) > 1000000:
        raise ValueError('Choose a non-empty proxy list smaller than 1 MB.')
    if input_format not in {'auto', 'host_port_user_pass', 'user_pass_host_port', 'csv'}:
        raise ValueError('Choose a supported proxy list format.')
    entries = []
    aliases = {
        'host': {'host', 'hostname', 'ip'},
        'port': {'port'},
        'username': {'user', 'username'},
        'password': {'pass', 'password'},
    }
    for line_number, line in enumerate(content.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        try:
            fields = [field.strip() for field in next(csv.reader([line], skipinitialspace=True))]
        except csv.Error as error:
            raise ValueError(f'Line {line_number}: Invalid CSV formatting.') from error
        headers = [re.sub(r'[^a-z]', '', field.lower()) for field in fields]
        positions = {name: next((index for index, header in enumerate(headers) if header in names), None)
                     for name, names in aliases.items()}
        if any(position is not None for position in positions.values()):
            if any(position is None for position in positions.values()):
                raise ValueError(f'Line {line_number}: Include host, port, username, and password columns. IP-only and geo-only exports cannot be imported.')
            if input_format not in {'auto', 'csv'}:
                raise ValueError(f'Line {line_number}: CSV headers do not match the selected format.')
            continue
        if len(fields) == 1:
            value = fields[0]
            if ':' not in value:
                raise ValueError(f'Line {line_number}: A complete proxy needs a host, port, username, and password.')
            if input_format == 'csv':
                raise ValueError(f'Line {line_number}: Use CSV host,port,username,password rows.')
            if input_format == 'host_port_user_pass' and ('@' in value or value.count(':') != 3):
                raise ValueError(f'Line {line_number}: Use host:port:username:password.')
            if input_format == 'user_pass_host_port' and '@' not in value:
                raise ValueError(f'Line {line_number}: Use username:password@host:port.')
            entries.append({'proxy': value, 'username': '', 'password': '', 'line': line_number})
        elif len(fields) == 4:
            if input_format not in {'auto', 'csv'}:
                raise ValueError(f'Line {line_number}: CSV rows do not match the selected format.')
            host, port, username, password = fields
            entries.append({'proxy': f'{host}:{port}', 'username': username, 'password': password, 'line': line_number})
        else:
            raise ValueError(f'Line {line_number}: Use host:port:user:password, user:password@host:port, or CSV host,port,user,password.')
    if not entries:
        raise ValueError('The selected file does not contain any proxies.')
    if len(entries) > 500:
        raise ValueError('A proxy list can contain at most 500 entries.')
    return entries


def read_proxy_categories(path):
    try:
        values = json.loads(Path(path).read_text())
    except (FileNotFoundError, ValueError):
        return {}
    if not isinstance(values, dict):
        return {}
    return {identifier: category for identifier, category in values.items()
            if isinstance(identifier, str) and re.fullmatch(PROXY_ID_PATTERN, identifier)
            and valid_proxy_category(category)}


def write_private(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(content)
    temporary.chmod(0o600)
    temporary.replace(path)


def category_catalog(path):
    try:
        saved = json.loads(Path(path).read_text())
    except (FileNotFoundError, ValueError):
        saved = {}
    names = saved.get('_catalog') if isinstance(saved, dict) else None
    if not isinstance(names, list):
        names = list(PROXY_CATEGORIES)
    return {name: proxy_category_label(name) for name in
            [*names, 'other', *read_proxy_categories(path).values()] if valid_proxy_category(name)}


def check_category_name(name, catalog):
    if not valid_proxy_category(name) or name.casefold() in {'all', 'all categories'}:
        raise ValueError('Start with a letter and use up to 40 letters, digits, spaces, hyphens or underscores.')
    if any(name.casefold() in (key.casefold(), label.casefold()) for key, label in catalog.items()):
        raise ValueError('That category already exists. Choose a different name.')


def write_proxy_categories(path, categories, catalog=None):
    if not isinstance(categories, dict) or any(
            not isinstance(identifier, str)
            or not re.fullmatch(PROXY_ID_PATTERN, identifier)
            or not valid_proxy_category(category) for identifier, category in categories.items()):
        raise ValueError('Choose a valid proxy category.')
    names = dict(category_catalog(path) if catalog is None else catalog)
    for name in categories.values():
        if name not in names:
            check_category_name(name, names)
            names[name] = proxy_category_label(name)
    write_private(path, json.dumps({**categories, '_catalog': list(names)}, indent=2, sort_keys=True) + '\n')


def inferred_proxy_category(identifier, residential=False):
    if identifier.startswith('DC-'):
        return 'oxylabs_dc'
    if identifier.startswith('DI-'):
        return 'dataimpulse'
    if identifier.startswith('OX-'):
        return 'oxylabs'
    if identifier.startswith('FD-'):
        return 'floppydata'
    if identifier.startswith('SX-'):
        return 'soax'
    if residential:
        return 'residential'
    if identifier.startswith('WS-'):
        return 'webshare'
    return 'decodo'


def read_events(path, limit=500):
    province_file = path.parent / 'province.txt'
    legacy_province = province_file.read_text().strip() if province_file.exists() else None
    if legacy_province not in {'Madrid', 'Barcelona'}:
        legacy_province = None
    try:
        stat = path.stat()
    except FileNotFoundError:
        return []
    version = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
    events = _parsed_events(path, version, legacy_province)
    return [event.copy() for event in (events[:limit] if limit else events)]


@lru_cache(maxsize=4)
def _parsed_events(path, version, legacy_province):
    """Parse the retained log tail once for all dashboard polls of this version."""
    try:
        with path.open('rb') as handle:
            handle.seek(0, 2)
            start = max(0, handle.tell() - 262144)
            handle.seek(start)
            if start:
                handle.readline()
            lines = handle.read().decode('utf-8', errors='replace').splitlines()
    except FileNotFoundError:
        return []
    events = []
    previous_counts = {}
    advanced_counts = {}
    completed_results = set()
    for line in lines:
        match = re.match(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) (?:\[([^\]]+)\] )?(.*)$', line)
        if not match:
            continue
        tag = match[2]
        if not tag and match[3] == 'Pool reset. Proxy cooldowns, quarantines and check counts cleared.':
            previous_counts.clear()
            advanced_counts.clear()
            completed_results.clear()
        identifier = proxy_id(tag) if tag else None
        if tag and not identifier:
            continue
        count_match = re.search(r'; completed checks=(\d+)$', match[3])
        province_match = re.search(r'; province=(Madrid|Barcelona)(?:;|$)', match[3])
        previous_count = previous_counts.get(tag)
        count = int(count_match[1]) if count_match else None
        if count is not None:
            previous_counts[tag] = count
            if previous_count is not None and count > previous_count:
                advanced_counts[tag] = count
        description = describe_event(match[3])
        if not description:
            continue
        try:
            timestamp = datetime.strptime(match[1], '%Y-%m-%d %H:%M:%S,%f').astimezone().isoformat()
        except ValueError:
            continue
        kind, title, detail = description
        # The runner logs a second line with the retry delay after reporting recovery.
        if (kind == 'error' and '; retry in ' in match[3] and events and
                events[-1]['proxy'] == identifier and events[-1]['title'] == title
                and 0 <= (datetime.fromisoformat(timestamp) - datetime.fromisoformat(events[-1]['time'])).total_seconds() < 1):
            continue
        result_key = (tag, count)
        completed_check = (kind in {'result', 'slot'} and count is not None and
                           advanced_counts.get(tag) == count and result_key not in completed_results)
        if completed_check:
            completed_results.add(result_key)
        if kind in {'result', 'slot'} and count is not None and not completed_check:
            kind, title, detail = 'system', 'Previous result restored', 'Saved result; no new availability check completed'
        events.append({'id': hashlib.sha256(line.encode()).hexdigest()[:20], 'time': timestamp,
                       'proxy': identifier, 'kind': kind, 'title': title, 'detail': detail,
                       'resultPageError': kind == 'error' and 'on the result page' in match[3],
                       'province': province_match[1] if province_match else legacy_province if count is not None else None,
                       'completedCheck': completed_check, 'checkNumber': count if completed_check else None})
    return events[::-1]


def read_health(runtime):
    try:
        source = json.loads((runtime / 'health.json').read_text())
        if not isinstance(source, dict) or number(source.get('generatedAt')) is None:
            raise ValueError('Invalid health snapshot')
    except (FileNotFoundError, ValueError):
        return {}
    return source


def configured_proxies(path=None, categories=None, *, entries=None):
    categories = categories or {}
    if entries is None:
        path = Path(path) if path is not None else ROOT / 'proxies.txt'
        if not path.exists() or not any(line.strip() and not line.lstrip().startswith('#') for line in path.read_text().splitlines()):
            return {}
        values = load_proxies(path)
        entries = zip(proxy_tags(values, path), values, [None] * len(values))
    result = {}
    for tag, value, enabled in entries:
        parsed = urlsplit(value)
        identifier = proxy_id(tag)
        if not identifier:
            continue
        oxylabs_mobile = parsed.hostname == 'pr.oxylabs.io' and (parsed.username or '').startswith('customer-mobile_')
        oxylabs_residential = parsed.hostname == 'pr.oxylabs.io' and (parsed.username or '').startswith('customer-resi_')
        residential = oxylabs_mobile or oxylabs_residential or identifier.startswith(('FD-', 'SX-')) or (identifier.startswith('WS-') and 'staticresidential' in (parsed.username or '').lower())
        label = (f'DataImpulse Spain {parsed.port}' if identifier.startswith('DI-') and '__cr.es' in (parsed.username or '') else
                 f'DataImpulse {parsed.port}' if identifier.startswith('DI-') else
                 f'Oxylabs Mobile {identifier[3:].replace("-", " · ")}' if oxylabs_mobile else
                 f'Oxylabs Residential {identifier[3:].replace("-", " · ")}' if oxylabs_residential else
                 f'Oxylabs DC {parsed.port}' if identifier.startswith('DC-') else
                 f'Oxylabs ISP {parsed.port}' if identifier.startswith('OX-') else
                 f'FloppyData Residential {identifier[3:].replace("-", " · ")}' if identifier.startswith('FD-') else
                 f'SOAX Residential / Mobile {identifier[3:].replace("-", " · ")}' if identifier.startswith('SX-') else
                 f'Decodo Spain {identifier[3:].replace("-", " · ")}' if identifier.startswith('ES-') else
                 f'Webshare Residential {parsed.port}' if residential else
                 f'Webshare {parsed.port}' if identifier.startswith('WS-') else f'Port {identifier}')
        result[tag] = {'label': label, 'residential': residential,
                       'category': categories.get(identifier) or ('oxylabs_mobile' if oxylabs_mobile else 'oxylabs_residential' if oxylabs_residential else inferred_proxy_category(identifier, residential))}
        if enabled is not None:
            result[tag]['disabled'] = not enabled
    return result


def reconcile_check_events(events, rows, statuses, winner_id):
    latest = {}
    for event in events:
        category = 'result' if event['completedCheck'] else event['kind']
        if category in {'start', 'result'}:
            latest.setdefault((event['proxy'], category), datetime.fromisoformat(event['time']).timestamp() * 1000)

    additions = []
    for tag, row in rows.items():
        tracked = statuses.get(tag, {})
        if not isinstance(tracked, dict):
            tracked = {}
        saved_check = number(tracked.get('lastCheck'))
        if saved_check and saved_check >= (row['lastCheck'] or 0) and number(tracked.get('checks')) is not None:
            row['lastCheck'] = saved_check
            row['checks'] = max(row['checks'], tracked['checks'])

        for category, stamp in (('start', number(tracked.get('lastAttemptAt'))), ('result', row['lastCheck'])):
            if not stamp or stamp <= latest.get((row['id'], category), 0) + 1000:
                continue
            if category == 'result' and not row['checks']:
                continue
            try:
                timestamp = datetime.fromtimestamp(stamp / 1000).astimezone().isoformat()
            except (OSError, OverflowError, ValueError):
                continue
            if category == 'start':
                kind, title, detail = 'start', 'Check started', 'The shared scheduler granted a turn'
                province = tracked.get('assignedProvince')
            elif row['id'] == winner_id:
                kind, title, detail = 'slot', 'Possible appointment found', 'Review the preserved browser. Nothing has been booked.'
                province = row['province']
            else:
                result = describe_event(tracked.get('message', '')) if isinstance(tracked.get('message'), str) else None
                if saved_check == stamp and tracked.get('kind') in {'no_slots', 'clave_only'} and result and result[0] == 'result':
                    kind, title, detail = result
                    province = tracked.get('province')
                else:
                    kind, title, detail = 'result', 'Availability check completed', 'Latest result saved by the monitor'
                    province = None
            completed = category == 'result'
            additions.append({'id': f'saved-{row["id"]}-{category}-{stamp}', 'time': timestamp,
                              'proxy': row['id'], 'kind': kind, 'title': title, 'detail': detail,
                              'province': province if province in ('Madrid', 'Barcelona') else None,
                              'completedCheck': completed, 'checkNumber': row['checks'] if completed else None})
    return sorted([*events, *additions], key=lambda event: datetime.fromisoformat(event['time']), reverse=True) if additions else events


def snapshot(runtime, source=None, configured=None, categories=None):
    if source is None:
        source = read_health(runtime)
    generated = number(source.get('generatedAt'))
    stale = generated is None or time.time() - generated > 60
    configured = configured or {}
    categories = categories or {}
    reported = source.get('proxies', {})
    reset_at = read_pool_reset(runtime)
    reset_pending = reset_at > (number(source.get('poolResetAt')) or 0)
    rows = []
    rows_by_tag = {}
    for tag in dict.fromkeys([*reported, *configured]):
        row = reported.get(tag, {})
        if reset_pending and isinstance(row, dict):
            row = {**row, 'checks': 0, 'retryAt': None, 'nextCheckAt': None,
                   'quarantineUntil': 0, 'consecutiveCheckFailures': 0}
            if row.get('mode') == 'cooldown':
                row['mode'] = 'waiting' if row.get('browserAlive') else 'waiting_for_browser'
        loaded = tag in reported
        identifier = proxy_id(tag)
        if not identifier or not isinstance(row, dict):
            continue
        message = describe_event(str(row.get('lastResultOrError', '')))
        confirmed = re.match(r'^(?:Checking|Preparing) through the official (province|procedure|information|identity|menu) form\.',
                             str(row.get('lastResultOrError', '')))
        confirmed_phase = confirmed[1] if confirmed and row.get('mode') == 'checking' else None
        if row.get('mode') == 'checking' and str(row.get('lastResultOrError', '')).startswith(
                ('Checking from the restored appointment menu.', 'Checking slots from the prepared appointment menu.',
                 'Checking slots with a direct availability request.')):
            confirmed_phase = 'menu'
        label = configured.get(tag, {}).get('label') or (f'DataImpulse {identifier[3:]}' if identifier.startswith('DI-') else
                 f'Oxylabs DC {identifier[3:]}' if identifier.startswith('DC-') else
                 f'Oxylabs ISP {identifier[3:]}' if identifier.startswith('OX-') else
                 f'FloppyData Residential {identifier[3:].replace("-", " · ")}' if identifier.startswith('FD-') else
                 f'SOAX Residential / Mobile {identifier[3:]}' if identifier.startswith('SX-') else
                 f'Decodo Spain {identifier[3:].replace("-", " · ")}' if identifier.startswith('ES-') else
                 f"Webshare {tag.rsplit(':', 1)[1]}" if identifier.startswith('WS-') else f'Port {identifier}')
        disabled = configured.get(tag, {}).get('disabled', disabled_marker(runtime, tag).exists())
        mode = row.get('mode') if row.get('mode') in MODES else 'stopped'
        if not loaded:
            mode = 'not_loaded'
        if disabled and mode not in {'checking', 'possible_slots'}:
            mode = 'disabled'
        residential = configured.get(tag, {}).get('residential', False)
        category = (configured.get(tag, {}).get('category') or categories.get(identifier)
                    or inferred_proxy_category(identifier, residential))
        description = message[1] if message else 'Waiting for a new report'
        if not loaded:
            description = ('Outside this single-proxy run.' if source.get('schedulerMode') == 'single_proxy'
                           else 'Restart the monitor to load this configured proxy.')
        elif (number(row.get('quarantineUntil')) or 0) > time.time() * 1000:
            description = 'Quarantined after repeated failed checks'
            if message and message[0] == 'error':
                description += f' · {message[1]}'
        rows.append({'id': identifier, 'label': label, 'mode': mode, 'disabled': disabled,
                     'loaded': loaded, 'configured': tag in configured, 'residential': residential, 'category': category,
                     'browserAlive': row.get('browserAlive') is True,
                     'availabilityTransport': row.get('availabilityTransport') if row.get('availabilityTransport') in {'direct_api', 'native_browser'} else None,
                     'province': row.get('province') if row.get('province') in {'Madrid', 'Barcelona'} else source.get('province', 'Madrid'),
                     'phase': row.get('phase') if row.get('phase') in PHASES else None,
                     'confirmedPhase': confirmed_phase,
                     'checks': number(row.get('checks')) or 0,
                     'message': description,
                     'queued': request_path(runtime, tag).exists(),
                     **{field: number(row.get(field)) for field in
                        ('lastCheck', 'lastReportAt', 'retryAt', 'nextCheckAt', 'browserEligibleAt', 'pendingAt', 'preparingAt', 'warmUntil', 'checkEligibleAt',
                         'quarantineUntil', 'consecutiveCheckFailures')}})
        if loaded:
            rows_by_tag[tag] = rows[-1]
    reset_deadline = countdown_not_before(runtime)
    for row in rows:
        row['nextCheckAt'] = max(row['nextCheckAt'] or 0, reset_deadline)
    transports = {row['availabilityTransport'] for row in rows if row['loaded'] and row['availabilityTransport']}
    try:
        statuses = read_json(runtime / 'status.json')
    except (OSError, ValueError):
        statuses = {}
    if reset_pending:
        statuses = {tag: {**row, 'checks': 0}
                    if isinstance(row, dict) and (row.get('poolResetAt') or 0) < reset_at else row
                    for tag, row in statuses.items()}
    events = reconcile_check_events(read_events(runtime / 'monitor.log', limit=None),
                                    rows_by_tag, statuses, proxy_id(source.get('possibleSlotProxy') or ''))
    successful_checks = [event for event in events if event['completedCheck']][:500]
    starts = [event for event in events if event['kind'] == 'start']
    recent_since = max(time.time() - 900, reset_at / 1000)
    recent = lambda event: datetime.fromisoformat(event['time']).timestamp() >= recent_since
    start_gap = ((datetime.fromisoformat(starts[0]['time']) - datetime.fromisoformat(starts[1]['time'])).total_seconds()
                 if len(starts) >= 2 else None)
    latest_by_proxy = {}
    for event in successful_checks:
        latest_by_proxy.setdefault(event['proxy'], event)
    for row in rows:
        row['lastAvailability'] = latest_by_proxy.get(row['id'])
    winner = reported.get(source.get('possibleSlotProxy'), {})
    checked = number(winner.get('bookingTabCheckedAt')) if isinstance(winner, dict) else None
    tab_open = bool(checked and 0 <= time.time() * 1000 - checked <= 10000 and
                    winner.get('browserAlive') is True and winner.get('bookingTabOpen') is True)
    return {'generatedAt': generated, 'serverTime': time.time(), 'stale': stale,
            'running': source.get('running') is True and not stale,
            'province': source.get('province') if source.get('province') in {'Madrid', 'Barcelona'} else 'Madrid',
            'locationMode': read_location(runtime),
            'availabilityTransport': next(iter(transports)) if len(transports) == 1 else None,
            'countdownResetSupported': source.get('countdownResetSupported') == 2,
            'poolResetSupported': source.get('poolResetSupported') is True,
            'poolResetAt': reset_at,
            'openProxySupported': source.get('openProxySupported') is True,
            'schedulerMode': source.get('schedulerMode'),
            'nextPoolTurnAt': number(source.get('nextPoolTurnAt')),
            'sitePauseUntil': number(source.get('sitePauseUntil')),
            'nextProvince': source.get('nextProvince') if source.get('nextProvince') in {'Madrid', 'Barcelona'} else None,
            'roundRobinOrder': [proxy_id(tag) for tag in source.get('roundRobinOrder', []) if proxy_id(tag)],
            'interval': number(source.get('intervalSeconds')), 'gap': number(source.get('minimumPoolGapSeconds')),
            'targetGap': number(source.get('targetPoolGapSeconds')),
            'postSuccessSeconds': number(source.get('poolPostSuccessDelaySeconds')),
            'maxParallelFlows': number(source.get('maxParallelFlows')),
            'completed': sum(row['checks'] for row in rows), 'successfulProxies': sum(row['checks'] > 0 for row in rows),
            'possibleSlot': bool(source.get('possibleSlotProxy')),
            'bookingTabOpen': tab_open,
            'sharedPause': source.get('sharedPause') is True,
            'bookingStage': winner.get('bookingStage') if isinstance(winner, dict) and
                winner.get('bookingStage') in BOOKING_STAGES else None,
            'bookingReference': winner.get('bookingReference') if isinstance(winner, dict) and
                isinstance(winner.get('bookingReference'), str)
                and BOOKING_REFERENCE.fullmatch(winner['bookingReference']) else None,
            'bookingEvidence': public_evidence(winner.get('bookingEvidence')) if isinstance(winner, dict) else None,
            'notLoadedCount': sum(not row['loaded'] for row in rows),
            'proxies': sorted(rows, key=lambda row: row['id']), 'events': events[:500],
            'checkActivity': {'lastStartedAt': starts[0]['time'] if starts else None,
                              'lastResultAt': successful_checks[0]['time'] if successful_checks else None,
                              'latestStartGapSeconds': start_gap,
                              'startsLast15Minutes': sum(recent(event) for event in starts),
                              'resultsLast15Minutes': sum(recent(event) for event in successful_checks)},
            'successfulChecks': successful_checks}


def request_path(runtime, tag):
    return runtime / 'check-requests' / (hashlib.sha256(tag.encode()).hexdigest() + '.json')


def record_proxy_management(runtime, identifiers, action, category=None, enabled=None):
    path = runtime / 'proxy-actions.jsonl'
    with path.open('a') as handle:
        path.chmod(0o600)
        for identifier in identifiers:
            event = {'time': datetime.now().astimezone().isoformat(), 'proxy': identifier, 'action': action}
            if valid_proxy_category(category):
                event['category'] = category
            if type(enabled) is bool:
                event['enabled'] = enabled
            handle.write(json.dumps(event) + '\n')


def record_proxy_actions(runtime, identifiers, disabled):
    record_proxy_management(runtime, identifiers, 'disabled' if disabled else 'enabled')


def proxy_history(runtime, identifier):
    events = read_events(runtime / 'monitor.log', limit=None) + read_events(runtime / 'manual-check.log', limit=None)
    path = runtime / 'proxy-actions.jsonl'
    if path.exists():
        with path.open('rb') as handle:
            handle.seek(0, 2)
            start = max(0, handle.tell() - 262144)
            handle.seek(start)
            if start:
                handle.readline()
            lines = handle.read().decode('utf-8', errors='replace').splitlines()
        for line in lines:
            try:
                item = json.loads(line)
                action = item.get('action')
                if item.get('proxy') != identifier or action not in {'enabled', 'disabled', 'categorized', 'added', 'credentials', 'quarantine_reset'}:
                    continue
                timestamp = datetime.fromisoformat(item['time']).astimezone().isoformat()
                category = item.get('category')
                if action in {'categorized', 'added'} and not valid_proxy_category(category):
                    continue
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
            title = ('Category changed' if action == 'categorized' else 'Proxy added' if action == 'added' else
                     'Credentials updated' if action == 'credentials' else 'Quarantine reset requested' if action == 'quarantine_reset' else f'Proxy {action}')
            detail = (f"Assigned to {proxy_category_label(category)}." if action == 'categorized' else
                      f"Added to {proxy_category_label(category)}; {'enabled' if item.get('enabled') is True else 'disabled'}." if action == 'added' else
                      'Proxy credentials replaced. Restart the monitor to use them.' if action == 'credentials' else
                      'The quarantine and failure streak will clear without changing normal scheduling limits.' if action == 'quarantine_reset' else
                      'Dashboard setting changed. Existing cooldowns preserved.')
            events.append({'id': hashlib.sha256(line.encode()).hexdigest()[:20], 'time': timestamp,
                           'proxy': identifier, 'kind': 'management', 'title': title, 'detail': detail,
                           'completedCheck': False})
    unique = {event['id']: event for event in events if event['proxy'] == identifier}
    return sorted(unique.values(), key=lambda event: event['time'], reverse=True)[:200]


def firestore_key_status(path=None):
    path = Path(path) if path is not None else ROOT / 'firestore-service-account.json'
    source = os.environ.get('SPAIN_FIRESTORE_CREDENTIALS')
    target = Path(source) if source else path
    project = None
    if target.is_file():
        try:
            data = json.loads(target.read_text())
            if isinstance(data, dict) and isinstance(data.get('project_id'), str):
                project = data['project_id']
        except (OSError, ValueError):
            project = None
    return {'configured': target.is_file(), 'project': project}


def save_firestore_key(document, path=None):
    if not isinstance(document, dict) or document.get('type') != 'service_account':
        raise ValueError('Choose the Firestore service-account JSON key file.')
    for field in ('project_id', 'private_key_id', 'private_key', 'client_email', 'token_uri'):
        if not isinstance(document.get(field), str) or not document[field].strip():
            raise ValueError('The service-account key file is incomplete.')
    if not document['private_key'].startswith('-----BEGIN PRIVATE KEY-----'):
        raise ValueError('The service-account key is not a valid private key file.')
    path = Path(path) if path is not None else ROOT / 'firestore-service-account.json'
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix='.firestore-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(document, stream, indent=2)
            stream.write('\n')
        Path(temporary).chmod(0o600)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return firestore_key_status(path)


class MonitorUnavailable(ValueError):
    """A startup problem safe to show in the dashboard."""


class MonitorControl:
    def __init__(self, runtime, *, shared_database=None, settings=None):
        self.runtime = Path(runtime).resolve()
        settings = settings or {}
        self.interval = settings.get('interval', MIN_CHECK_INTERVAL_SECONDS)
        self.shared_database = shared_database
        self.lock = threading.RLock()
        self.proxy_path = ROOT / 'proxies.txt'
        self.categories_path = self.runtime / 'proxy-categories.json'
        self.process = None
        self.manual_processes = {}
        if settings.get('browser'):
            self.binary = Path(settings['browser']).expanduser().resolve()
        else:
            self.binary = downloaded_browser() or ROOT / 'tmp/chrome-for-testing-157'
        self.runner_arguments = [*(['--monitor'] if FROZEN else [str(ROOT / 'proxy_monitor.py')]),
                                 '--province', runtime_province(self.runtime)]
        if shared_database is not None:
            self.runner_arguments.insert(1, '--require-shared')
        self.runtime_arguments = ['--runtime-dir', str(self.runtime), '--browser', str(self.binary)]

    @staticmethod
    def runner_command(arguments):
        return [sys.executable, *arguments] if FROZEN else [sys.executable, '-u', *arguments]

    def restart_soon(self, wait=20):
        try:
            self.act('stop')
            deadline = time.monotonic() + wait
            while self.owned_pid() is not None and time.monotonic() < deadline:
                time.sleep(0.5)
            if self.owned_pid() is None:
                self.act('start')
        except (OSError, subprocess.SubprocessError, MonitorUnavailable):
            logging.exception('Could not restart the monitor after a scheduling change')

    def owned_pid(self):
        try:
            pid = int((self.runtime / 'monitor.pid').read_text())
            command = subprocess.check_output(['ps', '-p', str(pid), '-o', 'command='], text=True).strip()
        except (OSError, ValueError, subprocess.CalledProcessError):
            return None
        # The current proxy file can change while a runner with the old interval is still active.
        runner = re.escape(' '.join(self.runner_arguments))
        runtime = re.escape(' '.join(self.runtime_arguments))
        mode = r'(?: --shared-browser| --single-proxy [a-zA-Z0-9.-]+:[0-9]{1,5}(?:#[a-f0-9]{10})?)?'
        return pid if re.search(rf' {runner}{mode} --interval [1-9][0-9]* {runtime}$', command) else None

    def configured(self, entries=None):
        if entries is None and self.shared_database is not None:
            entries = self.shared_database.read_proxies()
        rows = configured_proxies(self.proxy_path, read_proxy_categories(self.categories_path), entries=entries)
        catalog = category_catalog(self.categories_path)
        for row in rows.values():
            if 'category' in row and row['category'] not in catalog:
                row['category'] = 'other'
        return rows

    def manage_category(self, action, current, name):
        with self.lock:
            if read_health(self.runtime).get('possibleSlotProxy'):
                raise ValueError('A possible slot needs review. Proxy changes are locked.')
            catalog = category_catalog(self.categories_path)
            assignments = read_proxy_categories(self.categories_path)
            if action == 'create' and current is None:
                check_category_name(name, catalog)
                catalog[name] = proxy_category_label(name)
                message = 'Category created.'
            elif action in ('rename', 'delete') and current in catalog and current != 'other':
                old_label = catalog.pop(current)
                if action == 'rename':
                    check_category_name(name, catalog)
                    catalog[name] = proxy_category_label(name)
                else:
                    name = 'other'
                for tag, row in self.configured().items():
                    if row['category'] == current:
                        assignments[proxy_id(tag)] = name
                assignments = {key: name if value == current else value for key, value in assignments.items()}
                message = (f'{old_label} renamed to {proxy_category_label(name)}.' if action == 'rename'
                           else f'{old_label} deleted. Its proxies are now in Other.')
            else:
                raise ValueError('Choose an existing category. Other is reserved for unassigned proxies.')
            write_proxy_categories(self.categories_path, assignments, catalog)
            return message

    def delete_proxies(self, ports, health):
        if self.shared_database is not None:
            tags = [tag for tag, _, _ in self.shared_database.read_proxies()]
            indices = range(len(tags))
        else:
            original = self.proxy_path.read_text() if self.proxy_path.exists() else ''
            lines = original.splitlines(keepends=True)
            indices = [i for i, line in enumerate(lines) if line.strip() and not line.lstrip().startswith('#')]
            values = load_proxies(self.proxy_path) if indices else []
            tags = proxy_tags(values, self.proxy_path)
        chosen = set(ports)
        remove = {i: tag for i, tag in zip(indices, tags) if proxy_id(tag) in chosen}
        if len(remove) != len(chosen) or {proxy_id(tag) for tag in remove.values()} != chosen:
            raise ValueError('Selection changed or is ambiguous. Refresh and select the proxies again.')
        pid = self.owned_pid()
        if ((self.process and self.process.poll() is None and not pid)
                or (pid and (not health.get('proxies') or any(tag in health['proxies'] for tag in remove.values())))):
            raise ValueError('Stop the monitor before deleting loaded proxies. You can disable them while it runs.')
        if any(proc.poll() is None for tag, proc in self.manual_processes.items() if tag in remove.values()):
            raise ValueError('Close the selected proxy browsers before deleting them.')
        if self.shared_database is None:
            surviving = {tag.partition('#')[0] for i, tag in zip(indices, tags) if i not in remove}
            removed_endpoints = {tag.partition('#')[0] for tag in remove.values()}
            # Keep the marker in the same atomic write as the credentials.
            for index, tag in remove.items():
                lines[index] = f'{SESSION_TAG_PREFIX}{tag}\n' if tag in surviving else ''
            obsolete = {SESSION_TAG_PREFIX + endpoint for endpoint in removed_endpoints - surviving}
            updated = ''.join(line for line in lines if line.rstrip() not in obsolete)
        assignments = read_proxy_categories(self.categories_path)
        markers = [marker(self.runtime, tag) for tag in remove.values()
                   for marker in (request_path, browser_request_path, disabled_marker, quarantine_reset_path)]
        saved = {path: path.read_text() for path in markers if path.exists()}
        try:
            for path in saved:
                path.unlink()
            write_proxy_categories(self.categories_path, {k: v for k, v in assignments.items() if k not in chosen})
            if self.shared_database is not None:
                self.shared_database.change_proxies(list(remove.values()))
            else:
                write_private(self.proxy_path, updated)
        except (OSError, ValueError):
            if self.shared_database is None:
                write_private(self.proxy_path, original)
            for path, content in saved.items():
                write_private(path, content)
            if self.shared_database is not None:
                write_proxy_categories(self.categories_path, assignments)
            raise
        return 'Proxy deleted.' if len(ports) == 1 else f'{len(ports)} proxies deleted.'

    def add(self, value, category, enabled, username='', password=''):
        return self.add_many([{'proxy': value, 'username': username, 'password': password}], category, enabled)

    def import_file(self, content, category, enabled, input_format='auto'):
        return self.add_many(parse_proxy_file(content, input_format), category, enabled)

    def add_many(self, entries, category, enabled):
        if not isinstance(entries, list) or not 1 <= len(entries) <= 500:
            raise ValueError('Choose between 1 and 500 proxies.')
        if not valid_proxy_category(category) or type(enabled) is not bool:
            raise ValueError('Choose a valid category and initial state.')
        with self.lock:
            health = read_health(self.runtime)
            if health.get('possibleSlotProxy'):
                raise ValueError('A possible slot needs review; proxy changes are locked.')
            entries_in_db = self.shared_database.read_proxies() if self.shared_database is not None else None
            configured = self.configured(entries_in_db)
            previous_text = None
            if entries_in_db is not None:
                existing_values = [value for _, value, _ in entries_in_db]
            else:
                previous_text = self.proxy_path.read_text() if self.proxy_path.exists() else None
                existing_values = (load_proxies(self.proxy_path) if previous_text and
                                   any(line.strip() and not line.lstrip().startswith('#') for line in previous_text.splitlines()) else [])

            def identity(value):
                parsed = urlsplit(value)
                endpoint = f'{parsed.hostname}:{parsed.port}'
                return (endpoint, parsed.username or '') if parsed.hostname in SESSION_PROXY_HOSTS else (endpoint, '')

            seen = {identity(value) for value in existing_values}
            existing = set(seen)
            automatic_sessions = 0
            session_numbers = [int(match[1]) for value in existing_values
                               if (match := re.search(r'-sessid_oneip-(\d+)', unquote(urlsplit(value).username or '')))]
            next_oxylabs_session = max(session_numbers, default=0)
            next_floppy_session = 0

            def unique_session(value):
                nonlocal next_oxylabs_session, next_floppy_session
                parsed = urlsplit(value)
                username = unquote(parsed.username or '')
                while True:
                    if parsed.hostname == 'pr.oxylabs.io':
                        next_oxylabs_session += 1
                        base = re.sub(r'-sessid_[^-]+', '', username)
                        sticky = '' if '-sesstime-' in base else '-sesstime-1440'
                        updated = f'{base}-sessid_oneip-{next_oxylabs_session:010d}{sticky}'
                    elif parsed.hostname == 'geo.g-w.info':
                        next_floppy_session += 1
                        base = re.sub(r'-session-[^-]+', '', username)
                        updated = f'{base}-session-{next_floppy_session:016x}'
                    else:
                        return None
                    candidate = f'{parsed.scheme}://{quote(updated, safe="")}:{parsed.password}@{parsed.hostname}:{parsed.port}'
                    if identity(candidate) not in seen:
                        return candidate

            prepared_values = []
            for position, entry in enumerate(entries, 1):
                prefix = f"Line {entry.get('line')}: " if isinstance(entry, dict) and type(entry.get('line')) is int else ''
                if not isinstance(entry, dict) or not {'proxy', 'username', 'password'} <= set(entry) <= {'proxy', 'username', 'password', 'line'}:
                    raise ValueError(f'{prefix}Invalid proxy entry.')
                try:
                    normalized, _ = normalize_proxy(entry['proxy'], entry['username'], entry['password'])
                except ValueError as error:
                    raise ValueError(prefix + str(error)) from error
                key = identity(normalized)
                if key in seen:
                    detail = 'This proxy is already configured.' if key in existing else 'This proxy appears more than once in the file.'
                    normalized = unique_session(normalized)
                    if normalized is None:
                        raise ValueError(prefix + detail)
                    key = identity(normalized)
                    automatic_sessions += 1
                seen.add(key)
                prepared_values.append(normalized)
            session_only = {tag.partition('#')[0] for tag in configured if '#' in tag}
            path = self.proxy_path if entries_in_db is None else None
            tags = proxy_tags(existing_values + prepared_values, path, session_only=session_only)[len(existing_values):]
            prepared = [(value, tag, proxy_id(tag)) for value, tag in zip(prepared_values, tags)]
            if len(configured) + len(prepared) > 500:
                raise ValueError('The proxy pool is limited to 500 entries.')
            previous_categories = read_proxy_categories(self.categories_path)
            catalog = category_catalog(self.categories_path)
            if category not in catalog:
                check_category_name(category, catalog)
            marker_existed = {tag: disabled_marker(self.runtime, tag).exists() for _, tag, _ in prepared}
            separator = '' if not previous_text or previous_text.endswith('\n') else '\n'
            text = (previous_text or '') + separator + ''.join(normalized + '\n' for normalized, _, _ in prepared)
            new_categories = {identifier: category for _, _, identifier in prepared}
            try:
                if self.shared_database is None:
                    write_private(self.proxy_path, text)
                write_proxy_categories(self.categories_path, {**previous_categories, **new_categories})
                for _, tag, _ in prepared:
                    set_proxy_disabled(self.runtime, tag, not enabled)
                if self.shared_database is not None:
                    self.shared_database.add_proxies([(tag, value, enabled) for value, tag, _ in prepared])
            except OSError:
                if self.shared_database is None:
                    if previous_text is None:
                        self.proxy_path.unlink(missing_ok=True)
                    else:
                        write_private(self.proxy_path, previous_text)
                write_proxy_categories(self.categories_path, previous_categories, catalog)
                for tag, existed in marker_existed.items():
                    marker = disabled_marker(self.runtime, tag)
                    if existed:
                        marker.touch(mode=0o600)
                    else:
                        marker.unlink(missing_ok=True)
                raise
            identifiers = [identifier for _, _, identifier in prepared]
            record_proxy_management(self.runtime, identifiers, 'added', category, enabled)
        note = f' {automatic_sessions} session ID{"s" if automatic_sessions != 1 else ""} assigned automatically.' if automatic_sessions else ''
        if len(prepared) == 1:
            return f'{identifiers[0]} added to {proxy_category_label(category)} and {"enabled" if enabled else "disabled"}. Restart the monitor to load it.{note}'
        return f'{len(prepared)} proxies added to {proxy_category_label(category)} and {"enabled" if enabled else "disabled"}. Restart the monitor to load them.{note}'

    def update_credentials(self, port, username, password):
        with self.lock:
            health = read_health(self.runtime)
            if health.get('possibleSlotProxy'):
                raise ValueError('A possible slot needs review; proxy changes are locked.')
            configured = self.configured()
            mapping = {proxy_id(tag): tag for tag in configured if proxy_id(tag)}
            if port not in mapping:
                raise ValueError('Choose a currently configured proxy.')
            tag = mapping[port]
            normalized, _ = normalize_proxy(tag.partition('#')[0], username, password)
            if self.shared_database is not None:
                self.shared_database.update_proxy(tag, normalized)
                record_proxy_management(self.runtime, [port], 'credentials')
                return f'{configured[tag]["label"]} credentials updated. Restart the monitor to use them.'
            lines = self.proxy_path.read_text().splitlines()
            entries = []
            for index, line in enumerate(lines):
                stripped = line.strip()
                if not stripped or stripped.startswith('#'):
                    continue
                try:
                    existing, _ = normalize_proxy(stripped)
                except ValueError:
                    continue
                entries.append((index, existing))
            matches = 0
            for (index, existing), existing_tag in zip(entries, proxy_tags([value for _, value in entries], self.proxy_path)):
                if existing_tag == tag:
                    lines[index] = urlsplit(existing).scheme + '://' + normalized.split('://', 1)[1]
                    matches += 1
            if matches != 1:
                raise ValueError('The selected proxy entry is unavailable or ambiguous. Refresh and retry.')
            write_private(self.proxy_path, '\n'.join(lines) + '\n')
            record_proxy_management(self.runtime, [port], 'credentials')
            return f'{configured[tag]["label"]} credentials updated. Restart the monitor to use them; active checks continue with the previous session.'

    def bulk(self, action, ports, category=None):
        if action not in {'enable', 'disable', 'categorize', 'delete'} or not isinstance(ports, list) or not 1 <= len(ports) <= 500:
            raise ValueError('Choose up to 500 proxies and a valid bulk action.')
        if action == 'categorize' and not valid_proxy_category(category):
            raise ValueError('Choose a valid proxy category.')
        if action != 'categorize' and category is not None:
            raise ValueError('This bulk action does not accept a category.')
        if any(not isinstance(port, str) for port in ports) or len(set(ports)) != len(ports):
            raise ValueError('Proxy selections must be unique identifiers.')
        with self.lock:
            health = read_health(self.runtime)
            if health.get('possibleSlotProxy'):
                raise ValueError('A possible slot needs review; proxy changes are locked.')
            if action == 'delete':
                return self.delete_proxies(ports, health)
            tags = set(self.configured()) | set(health.get('proxies', {}))
            mapping = {proxy_id(tag): tag for tag in tags if proxy_id(tag)}
            if any(port not in mapping for port in ports):
                raise ValueError('One or more selected proxies are no longer available. Refresh the list.')
            if action == 'categorize':
                categories = read_proxy_categories(self.categories_path)
                categories.update({port: category for port in ports})
                write_proxy_categories(self.categories_path, categories)
                record_proxy_management(self.runtime, ports, 'categorized', category)
                return f'{len(ports)} proxies assigned to {proxy_category_label(category)}.'
            disabled = action == 'disable'
            self.set_disabled([mapping[port] for port in ports], disabled)
            record_proxy_actions(self.runtime, ports, disabled)
            return f"{len(ports)} proxies {'disabled' if disabled else 'enabled'}. Active checks finish normally; cooldowns are preserved."

    def set_disabled(self, tags, disabled):
        if self.shared_database is not None:
            self.shared_database.change_proxies(tags, enabled=not disabled)
        set_proxies_disabled(self.runtime, tags, disabled)

    def open_booking_tab(self, winner, last_check):
        path = browser_request_path(self.runtime, winner)
        path.parent.mkdir(exist_ok=True, mode=0o700)
        requested = round(time.time() * 1000)
        temporary = path.with_suffix('.json.tmp')
        temporary.write_text(json.dumps({'requestedAt': requested, 'bookingCheck': last_check}))
        temporary.chmod(0o600)
        temporary.replace(path)
        try:
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                status = read_json(self.runtime / 'status.json').get(winner, {})
                if status.get('kind') != 'possible_slots' or status.get('lastCheck') != last_check:
                    break
                if (status.get('bookingTabCheckedAt') or 0) >= requested:
                    if status.get('bookingTabOpen') is not True:
                        break
                    if (status.get('browserOpenedAt') or 0) >= requested:
                        return 'The original ICP booking tab is open and verified.'
                time.sleep(0.1)
            raise MonitorUnavailable('The original ICP booking tab could not be verified. Check the winning computer.')
        finally:
            path.unlink(missing_ok=True)

    def act(self, action, port=None, mode=None):
        with self.lock:
            health = read_health(self.runtime)
            pause = None
            if self.shared_database is not None:
                entries, pause = self.shared_database.dashboard_pool()
                configured = self.configured(entries)
            else:
                configured = self.configured()
            state = snapshot(self.runtime, health, configured, read_proxy_categories(self.categories_path))
            pid = self.owned_pid()
            if action == 'release-slot-pause':
                if not pause or mode != hashlib.sha256(pause.encode()).hexdigest():
                    raise MonitorUnavailable('The shared pause changed. Refresh the Booking page.')
                if not self.shared_database.release_slot_pause(pause):
                    raise MonitorUnavailable('The shared pause has already changed.')
                return 'Shared pause released. Other running monitors can resume their checks.'
            if action == 'booking-browser':
                winner = health.get('possibleSlotProxy')
                check = health.get('proxies', {}).get(winner, {}).get('lastCheck')
                if not pid or state['stale'] or not state['bookingTabOpen'] or not check:
                    raise MonitorUnavailable('The original ICP booking tab is unavailable.')
                return self.open_booking_tab(winner, check)
            if pause and action in {'start', 'start-single', 'check', 'open-proxy', 'reset-countdowns', 'reset-pool'}:
                raise MonitorUnavailable('All computers are paused for a possible appointment. Review Booking first.')
            if state['possibleSlot']:
                raise ValueError('A possible slot needs review. Keep its browser open; controls are locked.')
            if action == 'reset-pool':
                if pid and not state['poolResetSupported']:
                    raise MonitorUnavailable('Restart the monitor to enable Reset pool.')
                if pid:
                    request_pool_reset(self.runtime)
                else:
                    with (self.runtime / 'monitor.pid').open('a+') as lock:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError as error:
                            raise MonitorUnavailable('The monitor is starting. Try again shortly.') from error
                        controller = Controller(self.runtime)
                        if controller.found_proxy:
                            raise MonitorUnavailable('Review the possible appointment before resetting the pool.')
                        request_pool_reset(self.runtime)
                        controller.sync_pool_reset([])
                return 'Pool reset requested. Check counts, proxy cooldowns and quarantines will clear.'
            if action == 'reset-countdowns':
                if not pid or not state['running'] or not state['countdownResetSupported']:
                    raise ValueError('Start an updated monitor before resetting countdowns.')
                reset_countdowns(self.runtime)
                return ('Round reset requested. Waiting failure cooldowns will clear and the pool restarts '
                        'from its first eligible port after 30 seconds. Active checks finish normally.')
            if action == 'location':
                with lock_proxy_settings(self.runtime):
                    write_location(self.runtime, mode)
                label = 'Madrid and Barcelona, preferring alternate cities when ready' if mode == 'alternate' else mode
                return f'{label} from the next granted check. In-progress checks and cooldowns are preserved.'
            if action in {'start', 'start-single'}:
                if pid or (self.process and self.process.poll() is None):
                    return 'Monitor is already running.'
                if not self.binary.is_file():
                    raise MonitorUnavailable('Chrome for Testing 157 is missing. Restore it in tmp/chrome-for-testing-157 before starting the monitor.')
                try:
                    if self.shared_database is None:
                        load_proxies(self.proxy_path)
                    elif not configured:
                        raise MonitorUnavailable('No shared proxies are configured.')
                except SystemExit as error:
                    raise MonitorUnavailable('No proxies are configured.') from error
                arguments = self.runner_arguments.copy()
                if action == 'start-single':
                    matches = [tag for tag in configured if proxy_id(tag) == port]
                    if len(matches) != 1:
                        raise MonitorUnavailable('Choose one configured proxy.')
                    tag = matches[0]
                    if configured[tag].get('disabled', disabled_marker(self.runtime, tag).exists()):
                        raise MonitorUnavailable('Enable this proxy before starting its session.')
                    arguments.extend(['--single-proxy', tag])
                else:
                    try:
                        ensure_dependencies()
                    except RuntimeError as error:
                        raise MonitorUnavailable(str(error)) from error
                    arguments.append('--shared-browser')
                arguments.extend(['--interval', str(self.interval), *self.runtime_arguments])
                self.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
                with (self.runtime / 'monitor.log').open('a') as log:
                    self.process = subprocess.Popen(self.runner_command(arguments), cwd=ROOT,
                        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                        env={**os.environ, 'ICP_DASHBOARD_ALERTS': '1'})
                (self.runtime / 'dashboard-paused.json').unlink(missing_ok=True)
                if action == 'start-single':
                    return f"Starting one Chrome session for {configured[tag]['label']}."
                return 'Starting parallel shared Chrome workers for the enabled proxies.'
            if action == 'stop':
                if not pid:
                    return 'Monitor is already stopped.'
                marker = self.runtime / 'dashboard-paused.json'
                marker.write_text(json.dumps({'requestedAt': time.time(), 'reason': 'User stopped monitor from dashboard'}))
                marker.chmod(0o600)
                os.kill(pid, signal.SIGINT)
                return 'Monitor stopping. Existing checks will end and cooldowns will be saved.'
            if action not in {'check', 'open-proxy', 'disable-proxy', 'enable-proxy', 'reset-quarantine'}:
                raise ValueError('Unknown action.')
            row = next((row for row in state['proxies'] if row['id'] == port), None)
            if not row:
                raise ValueError('Choose a configured proxy.')
            tags = [tag for tag in set(health.get('proxies', {})) | set(configured) if proxy_id(tag) == port]
            if len(tags) != 1:
                raise ValueError('Proxy selection is ambiguous.')
            tag = tags[0]
            if (action == 'open-proxy' or (action == 'check' and not row['loaded'])) and tag not in configured:
                raise ValueError('The proxy is no longer configured.')
            if action == 'reset-quarantine':
                if (row.get('quarantineUntil') or 0) <= time.time() * 1000:
                    raise ValueError('This proxy is not currently quarantined.')
                if row['mode'] == 'checking':
                    raise ValueError('Wait for the active check to finish before resetting its quarantine.')
                request_quarantine_reset(self.runtime, tag)
                record_proxy_management(self.runtime, [port], 'quarantine_reset')
                when = 'It will rejoin the normal schedule.' if pid else 'It will apply when the monitor next starts.'
                return f"{row['label']} quarantine reset requested. {when}"
            if action == 'disable-proxy':
                self.set_disabled([tag], True)
                record_proxy_actions(self.runtime, [port], True)
                return f"{row['label']} disabled for future checks. Any check already started can finish."
            if action == 'enable-proxy':
                self.set_disabled([tag], False)
                record_proxy_actions(self.runtime, [port], False)
                return f"{row['label']} enabled. Existing cooldowns still apply."
            if action == 'open-proxy':
                if pid and health.get('schedulerMode') == 'shared_browser' and not row['browserAlive']:
                    raise MonitorUnavailable('Open Chrome when this proxy takes its turn.')
                pool_browser = pid and row['loaded']
                previous = self.manual_processes.get(tag)
                already_open = previous is not None and previous.poll() is None
                if not pool_browser and not already_open and not self.binary.is_file():
                    raise MonitorUnavailable('Chrome for Testing 157 is missing. Restore it in tmp/chrome-for-testing-157 before opening a proxy browser.')
                path = browser_request_path(self.runtime, tag)
                path.parent.mkdir(exist_ok=True, mode=0o700)
                temporary = path.with_suffix('.json.tmp')
                temporary.write_text(json.dumps({'requestedAt': round(time.time() * 1000)}))
                temporary.chmod(0o600)
                temporary.replace(path)
                if pool_browser or already_open:
                    return f"{row['label']} browser opening requested."
                self.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
                log_path = self.runtime / 'browser-inspection.log'
                with log_path.open('a') as log:
                    log_path.chmod(0o600)
                    self.manual_processes[tag] = subprocess.Popen(
                        self.runner_command([*self.runner_arguments, '--inspect-proxy', tag, *self.runtime_arguments]),
                        cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                        start_new_session=True)
                return f"{row['label']} browser opening requested."
            if row['mode'] == 'checking':
                return f"{row['label']} already has a check in progress."
            path = request_path(self.runtime, tag)
            path.parent.mkdir(exist_ok=True, mode=0o700)
            if not path.exists():
                temporary = path.with_suffix('.json.tmp')
                temporary.write_text(json.dumps({'requestedAt': time.time()}))
                temporary.chmod(0o600)
                temporary.replace(path)
            if not pid:
                return f"{row['label']} queued for the next monitor start."
            if not row['loaded']:
                return f"{row['label']} queued for the next restart that loads this proxy."
            if row['disabled'] or row['mode'] == 'stopped':
                return f"{row['label']} queued for when this proxy resumes monitoring."
            return f"{row['label']} queued. It will check when its cooldown and the shared schedule allow."


class DashboardHandler(BaseHTTPRequestHandler):
    def request_origin(self):
        host = self.headers.get('Host', '')
        port = self.server.server_port
        if host in {f'127.0.0.1:{port}', f'localhost:{port}'}:
            return f'http://{host}'
        tailnet_origin = self.server.tailnet_origin
        if (tailnet_origin and host == urlsplit(tailnet_origin).netloc
                and self.headers.get('X-Forwarded-Host') == host
                and self.headers.get('X-Forwarded-Proto', 'http') == urlsplit(tailnet_origin).scheme
                and self.headers.get('Tailscale-User-Login')):
            return tailnet_origin
        return None

    def do_POST(self):
        origin = self.request_origin()
        if origin is None or self.headers.get('Origin') != origin or not secrets.compare_digest(
                self.headers.get('X-Dashboard-Token', ''), self.server.token):
            self.send_error(403)
            return
        if self.path == '/api/clients':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 4096:
                    raise ValueError('Invalid client entry size.')
                request = json.loads(self.rfile.read(length))
                self.json_reply(200, self.server.clients.update(request))
            except (json.JSONDecodeError, UnicodeError):
                self.json_reply(400, {'message': 'Invalid client details.'})
            except ValueError as error:
                self.json_reply(400, {'message': str(error)})
            except OSError:
                message = ('Could not save clients. Check the local database connection.'
                           if self.server.shared_database else 'Could not save clients. Check local file permissions.')
                self.json_reply(503, {'message': message})
            return
        if self.path == '/api/proxies/credentials':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 4096:
                    raise ValueError('Invalid credential entry size.')
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict) or set(data) != {'port', 'username', 'password'}:
                    raise ValueError('Complete the proxy credential fields.')
                message = self.server.control.update_credentials(data['port'], data['username'], data['password'])
                self.json_reply(200, {'message': message})
            except (ValueError, TypeError) as error:
                self.json_reply(409, {'message': str(error) if not isinstance(error, json.JSONDecodeError) else 'Invalid credential entry.'})
            except OSError:
                logging.exception('Credential update failed')
                self.json_reply(503, {'message': 'Could not save the credentials. Refresh and retry.'})
            return
        if self.path == '/api/proxies/add':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 6144:
                    raise ValueError('Invalid proxy entry size.')
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict) or set(data) != {'proxy', 'category', 'enabled', 'username', 'password'}:
                    raise ValueError('Complete all required proxy fields.')
                message = self.server.control.add(data['proxy'], data['category'], data['enabled'], data['username'], data['password'])
                self.json_reply(200, {'message': message})
            except (ValueError, TypeError) as error:
                self.json_reply(409, {'message': str(error) if not isinstance(error, json.JSONDecodeError) else 'Invalid proxy entry.'})
            except OSError:
                logging.exception('Proxy addition failed')
                self.json_reply(503, {'message': 'Could not save the proxy. Refresh the list before retrying.'})
            return
        if self.path == '/api/proxies/import':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 1100000:
                    raise ValueError('Invalid proxy file size.')
                data = json.loads(self.rfile.read(length))
                if (not isinstance(data, dict) or not {'content', 'category', 'enabled'} <= set(data)
                        or set(data) - {'content', 'category', 'enabled', 'format'}):
                    raise ValueError('Choose proxy content, a format, category, and initial state.')
                message = self.server.control.import_file(data['content'], data['category'], data['enabled'], data.get('format', 'auto'))
                self.json_reply(200, {'message': message})
            except (ValueError, TypeError) as error:
                self.json_reply(409, {'message': str(error) if not isinstance(error, json.JSONDecodeError) else 'Invalid proxy file.'})
            except OSError:
                logging.exception('Proxy file import failed')
                self.json_reply(503, {'message': 'Could not save the proxies. Refresh the list before retrying.'})
            return
        if self.path in ('/api/proxies/bulk', '/api/proxies/categories'):
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 16384:
                    raise ValueError('Invalid selection size.')
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('Invalid bulk command.')
                if self.path == '/api/proxies/categories':
                    if set(data) != {'action', 'current', 'name'}:
                        raise ValueError('Invalid category command.')
                    message = self.server.control.manage_category(**data)
                elif data.get('action') == 'categorize':
                    if set(data) != {'action', 'ports', 'category'}:
                        raise ValueError('Invalid category command.')
                    message = self.server.control.bulk(data['action'], data['ports'], data['category'])
                else:
                    if set(data) != {'action', 'ports'}:
                        raise ValueError('Invalid bulk command.')
                    message = self.server.control.bulk(data['action'], data['ports'])
                self.json_reply(200, {'message': message})
            except (ValueError, TypeError) as error:
                self.json_reply(409, {'message': str(error) if not isinstance(error, json.JSONDecodeError) else 'Invalid bulk command.'})
            except OSError:
                logging.exception('Bulk proxy update failed')
                self.json_reply(503, {'message': 'Could not finish the update. Refresh the list before retrying.'})
            return
        if self.path == '/api/booking':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 2048:
                    raise ValueError('Invalid preference size.')
                data = json.loads(self.rfile.read(length))
                armed = isinstance(data, dict) and set(data) == {'preferences', 'contact'}
                with self.server.control.lock:
                    if armed:
                        preferences = prepare_once(self.server.shared_database, data['preferences'], data['contact'])
                    else:
                        preferences = write_preferences(self.server.runtime, data, shared_database=self.server.shared_database)
                self.json_reply(200, {'preferences': preferences, 'armed': armed, 'message': 'Preferences saved.'})
            except (ValueError, TypeError) as error:
                self.json_reply(400, {'message': str(error) or 'Check the city, office names and booking contact details.'})
            except OSError:
                self.json_reply(503, {'message': 'Could not save preferences. Please try again.'})
            return
        if self.path == '/api/schedule-settings':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 256:
                    raise ValueError('Invalid scheduling settings size.')
                data = json.loads(self.rfile.read(length))
                saved = write_schedule_settings(self.server.runtime, data)
                restarted = False
                with self.server.control.lock:
                    if self.server.control.owned_pid() is not None:
                        health = read_health(self.server.runtime)
                        if health.get('maxParallelFlows') != saved['workers']:
                            restarted = True
                            threading.Thread(target=self.server.control.restart_soon,
                                             daemon=True).start()
                self.json_reply(200, {'settings': saved, 'restarted': restarted,
                                      'message': ('Scheduling saved. The gap applies immediately; the monitor is restarting to apply the worker count.'
                                                  if restarted else 'Scheduling saved.')})
            except (ValueError, TypeError) as error:
                message = str(error) if isinstance(error, ValueError) and not isinstance(error, json.JSONDecodeError) else 'Invalid scheduling settings.'
                self.json_reply(400, {'message': message})
            except OSError:
                logging.exception('Scheduling settings update failed')
                self.json_reply(503, {'message': 'Could not save the scheduling settings.'})
            return
        if self.path == '/api/firestore-key':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 16384:
                    raise ValueError('Invalid Firestore key size.')
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict) or set(data) != {'credentials'}:
                    raise ValueError('Choose the Firestore service-account JSON key file.')
                status = save_firestore_key(data['credentials'], self.server.firestore_key_path)
                self.json_reply(200, {'status': status, 'message': 'Firestore key saved. Restart the dashboard and monitor to use it.'})
            except (ValueError, TypeError) as error:
                message = str(error) if isinstance(error, ValueError) and not isinstance(error, json.JSONDecodeError) else 'Choose the Firestore service-account JSON key file.'
                self.json_reply(400, {'message': message})
            except OSError:
                logging.exception('Firestore key update failed')
                self.json_reply(503, {'message': 'Could not save the Firestore key.'})
            return
        if self.path == '/api/email-settings':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 4096:
                    raise ValueError('Invalid email settings size.')
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict) or set(data) != {'sender', 'password', 'recipient'}:
                    raise ValueError('Complete the Gmail sender, app password and recipient fields.')
                settings = save_email_settings(data['sender'], data['password'], data['recipient'],
                                               self.server.email_config_path)
                self.json_reply(200, {'settings': settings, 'message': 'Email settings saved.'})
            except (ValueError, TypeError) as error:
                message = str(error) if isinstance(error, ValueError) and not isinstance(error, json.JSONDecodeError) else 'Check the email settings.'
                self.json_reply(400, {'message': message})
            except OSError:
                logging.exception('Email settings update failed')
                self.json_reply(503, {'message': 'Could not save the email settings.'})
            return
        if self.path == '/api/email-test':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 128:
                    raise ValueError('Invalid request size.')
                data = json.loads(self.rfile.read(length))
                if data != {}:
                    raise ValueError('Invalid test request.')
            except (ValueError, TypeError):
                self.json_reply(400, {'message': 'Invalid test request.'})
                return
            if not load_email_settings(self.server.email_config_path)['configured']:
                self.json_reply(400, {'message': 'Save the Gmail sender, app password and recipient first.'})
                return
            sent = send_slot_email('This is a test email from your Spain TIE appointment monitor. '
                                   'Slot alerts will be sent here.', self.server.email_config_path,
                                   subject='Spain TIE monitor: test alert')
            if sent:
                self.json_reply(200, {'message': 'Test email sent. Check the recipient inbox.'})
            else:
                self.json_reply(502, {'message': 'Gmail did not accept the email. Check the app password and sender address.'})
            return
        if self.path == '/api/sms-code':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 128:
                    raise ValueError('Invalid SMS code size.')
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict) or set(data) != {'code'}:
                    raise ValueError('Invalid SMS code.')
                write_sms_code(self.server.runtime / 'sms-code.json', data['code'])
                self.json_reply(200, {'message': 'SMS code sent to the original ICP tab.'})
            except (ValueError, TypeError):
                self.json_reply(400, {'message': 'Enter the 4–12 character SMS verification code.'})
            except OSError:
                self.json_reply(503, {'message': 'Could not save the SMS code. Please try again.'})
            return
        if self.path != '/api/control':
            self.send_error(404)
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 128:
                raise ValueError('Invalid command size.')
            data = json.loads(self.rfile.read(length))
            actions = {'start', 'start-single', 'stop', 'check', 'open-proxy', 'location', 'booking-browser', 'release-slot-pause', 'disable-proxy', 'enable-proxy', 'reset-countdowns', 'reset-quarantine', 'reset-pool'}
            if not isinstance(data, dict) or set(data) - {'action', 'port', 'mode'} or data.get('action') not in actions:
                raise ValueError('Invalid command.')
            if data.get('action') == 'location' and data.get('mode') not in LOCATION_MODES:
                raise ValueError('Invalid location.')
            if 'port' in data and (not isinstance(data['port'], str) or not re.fullmatch(PROXY_ID_PATTERN, data['port'])):
                raise ValueError('Invalid proxy port.')
            message = (self.server.control.act(data['action'], mode=data.get('mode')) if data['action'] in {'location', 'release-slot-pause'}
                       else self.server.control.act(data['action'], data.get('port')))
            self.json_reply(200, {'message': message})
        except MonitorUnavailable as error:
            self.json_reply(409, {'message': str(error)})
        except (ValueError, TypeError):
            self.json_reply(409, {'message': 'Action unavailable. Check the live monitor status; a possible slot, stopped worker, or cooldown may need attention.'})
        except (OSError, subprocess.SubprocessError):
            logging.exception('Dashboard command failed')
            self.json_reply(503, {'message': 'The local monitor could not accept this action.'})

    def json_reply(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        origin = self.request_origin()
        path = urlsplit(self.path).path
        navigation = (origin is not None and origin == self.server.tailnet_origin and path in {'/', '/booking', '/proxies', '/clients'}
                      and self.headers.get('Sec-Fetch-Mode') == 'navigate'
                      and self.headers.get('Sec-Fetch-Dest') == 'document')
        if (origin is None or self.headers.get('Origin', origin) != origin
                or (self.headers.get('Sec-Fetch-Site') == 'cross-site' and not navigation)):
            self.send_error(403)
            return
        assets = {'/': ('index.html', 'text/html; charset=utf-8'), '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
                  '/session-view.js': ('session-view.js', 'text/javascript; charset=utf-8'), '/style.css': ('style.css', 'text/css; charset=utf-8')}
        assets.update({'/dm-sans.woff2': ('dm-sans.woff2', 'font/woff2'),
                       '/booking': ('booking.html', 'text/html; charset=utf-8'),
                       '/booking.js': ('booking.js', 'text/javascript; charset=utf-8'),
                       '/booking.css': ('booking.css', 'text/css; charset=utf-8')})
        assets.update({'/proxies': ('proxies.html', 'text/html; charset=utf-8'),
                       '/proxies.js': ('proxies.js', 'text/javascript; charset=utf-8'),
                       '/proxies.css': ('proxies.css', 'text/css; charset=utf-8')})
        assets.update({'/settings': ('settings.html', 'text/html; charset=utf-8'),
                       '/settings.js': ('settings.js', 'text/javascript; charset=utf-8'),
                       '/settings.css': ('settings.css', 'text/css; charset=utf-8')})
        assets.update({'/clients': ('clients.html', 'text/html; charset=utf-8'),
                       '/clients.js': ('clients.js', 'text/javascript; charset=utf-8'),
                       '/clients.css': ('clients.css', 'text/css; charset=utf-8')})
        try:
            if path == '/api/clients':
                if not secrets.compare_digest(self.headers.get('X-Dashboard-Token', ''), self.server.token):
                    self.send_error(403)
                    return
                self.json_reply(200, self.server.clients.view())
                return
            if path == '/api/email-settings':
                if not secrets.compare_digest(self.headers.get('X-Dashboard-Token', ''), self.server.token):
                    self.send_error(403)
                    return
                self.json_reply(200, load_email_settings(self.server.email_config_path))
                return
            if path == '/api/firestore-key':
                if not secrets.compare_digest(self.headers.get('X-Dashboard-Token', ''), self.server.token):
                    self.send_error(403)
                    return
                self.json_reply(200, firestore_key_status(self.server.firestore_key_path))
                return
            if path == '/api/schedule-settings':
                if not secrets.compare_digest(self.headers.get('X-Dashboard-Token', ''), self.server.token):
                    self.send_error(403)
                    return
                self.json_reply(200, read_schedule_settings(self.server.runtime))
                return
            if path == '/api/proxy-history':
                identifiers = parse_qs(urlsplit(self.path).query).get('port', [])
                known = set(self.server.control.configured()) | set(read_health(self.server.runtime).get('proxies', {}))
                if len(identifiers) != 1 or identifiers[0] not in {proxy_id(tag) for tag in known}:
                    self.json_reply(404, {'message': 'Proxy not found.'})
                    return
                self.json_reply(200, {'events': proxy_history(self.server.runtime, identifiers[0]),
                                      'scope': 'Up to 200 events from retained monitor, manual-check and management logs.'})
                return
            elif path == '/api/booking':
                preferences, armed = read_booking(self.server.runtime, shared_database=self.server.shared_database)
                body = json.dumps({'preferences': preferences, 'armed': armed}).encode()
                content_type = 'application/json'
            elif path == '/api/status':
                control = self.server.control
                with control.lock:
                    entries, pause = self.server.shared_database.dashboard_pool() if self.server.shared_database else (None, None)
                    data = snapshot(self.server.runtime, configured=control.configured(entries),
                                    categories=read_proxy_categories(control.categories_path))
                    data['categories'] = category_catalog(control.categories_path)
                    data['sharedPause'] = bool(pause)
                    data['pauseVersion'] = hashlib.sha256(pause.encode()).hexdigest() if pause else None
                    if pause:
                        data['running'] = False
                data['controlToken'] = self.server.token
                data['preferencesShared'] = self.server.shared_database is not None
                data['processAlive'] = self.server.control.owned_pid() is not None
                if not data['processAlive'] and not data['possibleSlot']:
                    data['proxies'] = [row for row in data['proxies'] if row['configured']]
                data['pausedByUser'] = (self.server.runtime / 'dashboard-paused.json').exists()
                data['slotAlert'] = alert_status(self.server.runtime / 'slot-alert.json')
                body = json.dumps(data).encode()
                content_type = 'application/json'
            elif path in assets:
                name, content_type = assets[path]
                body = (ROOT / 'dashboard' / name).read_bytes()
            else:
                self.send_error(404)
                return
        except (OSError, ValueError, TypeError, AttributeError):
            logging.exception('Dashboard could not read monitor data')
            self.send_error(503, 'Monitor data unavailable')
            return
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def make_server(runtime, port=8766, *, tailnet_origin=None, shared_database=None, settings=None):
    if tailnet_origin is not None and not re.fullmatch(r'https?://[a-z0-9-]+\.[a-z0-9-]+\.ts\.net', tailnet_origin):
        raise ValueError('Expected a Tailscale Serve origin such as https://dashboard.tail1234.ts.net')
    server = ThreadingHTTPServer(('127.0.0.1', port), DashboardHandler)
    server.runtime = Path(runtime)
    server.control = MonitorControl(runtime, shared_database=shared_database, settings=settings)
    server.shared_database = shared_database
    server.clients = ClientRoster(ROOT / 'applicants.json', shared_database)
    server.email_config_path = ROOT / 'smtp.json'
    server.firestore_key_path = ROOT / 'firestore-service-account.json'
    server.token = secrets.token_urlsafe(32)
    server.tailnet_origin = tailnet_origin
    return server


def watch_monitor(control, stop):
    runtime = control.runtime
    while not stop.is_set():
        try:
            if (runtime / 'monitor.pid').is_file():
                with (runtime / 'notifications.lock').open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    check_alerts(runtime, time.time())
        except BlockingIOError:
            pass
        except (OSError, ValueError, TypeError, KeyError):
            logging.exception('Monitor alert check failed')
        stop.wait(5)


def serve_dashboard(runtime, port, *, settings=None, shared_database, tailnet_origin=None, open_browser=False):
    settings = settings or {}
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    initialize_location(runtime, settings.get('province', 'Barcelona'))
    server = make_server(runtime, port, tailnet_origin=tailnet_origin,
                         shared_database=shared_database, settings=settings)
    stop = threading.Event()
    threading.Thread(target=watch_monitor, args=(server.control, stop), daemon=True).start()
    url = f'http://127.0.0.1:{server.server_port}'
    logging.info('Dashboard available at %s', url)
    try:
        if open_browser:
            webbrowser.open(url)
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info('Dashboard stopped')
    finally:
        stop.set()
        server.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-dir', type=Path)
    parser.add_argument('--port', type=int, default=8766)
    parser.add_argument('--tailnet-origin', help='Allow the exact private Tailscale Serve origin')
    args = parser.parse_args()
    try:
        serve_dashboard(args.runtime_dir or monitor_runtime(), args.port,
                        shared_database=open_database(), tailnet_origin=args.tailnet_origin)
    except (ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
