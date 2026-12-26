"""Deliver saved appointment and health alerts from outside the checker process."""

import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from api_monitor import write_private_json
from cita_monitor import send_slot_email
from monitor_settings import disabled_marker


STAGES = {
    'office_selection_available': 'ICP offered an office selection. Open the preserved browser to see whether dates are offered.',
    'dates_available': 'ICP displayed appointment dates.',
    'times_available': 'ICP displayed appointment times.',
    'unknown': 'ICP showed a booking-related page. An offered date or time could not be confirmed.',
}

HEALTH_ALERTS = {
    'exited': 'The appointment monitor stopped unexpectedly.',
    'stale': 'The appointment monitor has not updated its health report for two minutes.',
    'no_browsers': 'None of the enabled appointment-monitor browsers are reporting as open.',
    'cooldown': 'All enabled appointment-monitor endpoints are cooling down.',
    'site_pause': 'ICP rejected requests across several endpoints. The monitor paused new checks temporarily.',
    'no_results': 'The appointment monitor has had no completed availability checks for ten minutes.',
}


def read_json(path):
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f'Invalid {path.name}')
    return value


def public_evidence(value):
    stage = value.get('stage') if isinstance(value, dict) else None
    if not isinstance(stage, str) or stage not in STAGES:
        return None
    result = {'stage': stage, 'summary': STAGES[stage]}
    for key, pattern in (('dates', r'[0-9]{4}-[0-9]{2}-[0-9]{2}'), ('times', r'[0-9]{2}:[0-9]{2}')):
        items = value.get(key, [])
        result[key] = [item for item in items[:50] if isinstance(item, str) and re.fullmatch(pattern, item)] if isinstance(items, list) else []
    for key in ('officeCount', 'observedAt'):
        number = value.get(key)
        if type(number) in {int, float} and 0 < number < 10**10:
            result[key] = number
    return result


def watchdog_issue(runtime, health, alive, now, monitor_started_at):
    if (runtime / 'dashboard-paused.json').exists() or health.get('possibleSlotProxy') or health.get('sharedPause'):
        return None
    if not monitor_started_at or now - monitor_started_at < 120:
        return None
    if not alive:
        return 'exited'
    if now - (health.get('generatedAt') or 0) >= 120:
        return 'stale'
    if (health.get('sitePauseUntil') or 0) > now * 1000:
        return 'site_pause'
    enabled = [row for tag, row in health.get('proxies', {}).items() if not disabled_marker(runtime, tag).exists()]
    if not enabled:
        return None
    latest = max((row.get('lastCheck') or 0 for row in enabled), default=0) / 1000
    quiet = now - max(latest, monitor_started_at)
    if quiet >= 180 and all(max(row.get('retryAt') or 0, row.get('quarantineUntil') or 0) > now * 1000 for row in enabled):
        return 'cooldown'
    if quiet >= 180 and not any(row.get('browserAlive') for row in enabled):
        return 'no_browsers'
    return 'no_results' if quiet >= 600 else None


def slot_alert(winner):
    raw = winner.get('bookingEvidence')
    if not isinstance(raw, dict) or raw.get('dashboardAlerts') is not True:
        return None
    evidence = public_evidence(raw)
    province = winner.get('province', winner.get('assignedProvince'))
    if not evidence or 'observedAt' not in evidence or province not in {'Madrid', 'Barcelona'}:
        return None
    observed = datetime.fromtimestamp(evidence['observedAt'], ZoneInfo('Europe/Madrid'))
    lines = [evidence['summary'], f'Detected {observed:%d %b %Y at %H:%M %Z} in {province}.']
    if evidence.get('officeCount'):
        lines.append(f"Offices offered: {evidence['officeCount']}")
    for label, key in (('Dates', 'dates'), ('Times in Spain', 'times')):
        if evidence[key]:
            lines.append(f'{label}: ' + ', '.join(evidence[key]))
    lines.append('Review the preserved browser. Nothing has been booked.')
    return evidence['observedAt'], f'{province} TIE appointment monitor', '\n'.join(lines)


def deliver_alert(path, alert, now, send_mail=send_slot_email):
    if alert is None:
        path.unlink(missing_ok=True)
        return
    key, subject, body = alert
    state = read_json(path)
    if state.get('key') != key:
        state = {'key': key, 'attempts': 0, 'nextAttemptAt': now, 'sentAt': None}
        write_private_json(path, state)
    if state['sentAt'] is not None or now < state['nextAttemptAt']:
        return
    attempts = state['attempts'] + 1
    state.update(attempts=attempts, nextAttemptAt=now + min(900, 15 * 2 ** min(attempts - 1, 6)))
    write_private_json(path, state)
    if send_mail(body, subject=subject):
        state['sentAt'] = now
        write_private_json(path, state)


def check_alerts(runtime, health, alive, now, send_mail=send_slot_email):
    status = read_json(runtime / 'status.json')
    winner = next((row for row in status.values() if isinstance(row, dict) and row.get('kind') == 'possible_slots'), {})
    if winner:
        health = {**health, 'possibleSlotProxy': True}
    deliver_alert(runtime / 'slot-alert.json', slot_alert(winner), now, send_mail)
    pid_file = runtime / 'monitor.pid'
    monitor_started_at = pid_file.stat().st_mtime if pid_file.exists() else None
    issue = watchdog_issue(runtime, health, alive, now, monitor_started_at)
    alert = (issue, 'Spain TIE monitor needs attention', HEALTH_ALERTS[issue]) if issue else None
    deliver_alert(runtime / 'watchdog-alert.json', alert, now, send_mail)


def alert_status(path):
    state = read_json(path)
    if not state:
        return None
    return {'state': 'sent' if state.get('sentAt') is not None else 'queued',
            'attempts': state.get('attempts'), 'nextAttemptAt': state.get('nextAttemptAt')}
