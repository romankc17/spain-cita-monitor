"""Deliver saved appointment alerts from outside the checker process."""

import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from api_monitor import write_private_json
from cita_monitor import send_slot_email


STAGES = {
    'office_selection_available': 'ICP offered an office selection. Open the preserved browser to see whether dates are offered.',
    'dates_available': 'ICP displayed appointment dates.',
    'times_available': 'ICP displayed appointment times.',
    'unknown': 'ICP showed a booking-related page. An offered date or time could not be confirmed.',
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


def check_alerts(runtime, now, send_mail=send_slot_email):
    status = read_json(runtime / 'status.json')
    winner = next((row for row in status.values() if isinstance(row, dict) and row.get('kind') == 'possible_slots'), {})
    deliver_alert(runtime / 'slot-alert.json', slot_alert(winner), now, send_mail)


def alert_status(path):
    state = read_json(path)
    if not state:
        return None
    return {'state': 'sent' if state.get('sentAt') is not None else 'queued',
            'attempts': state.get('attempts'), 'nextAttemptAt': state.get('nextAttemptAt')}
