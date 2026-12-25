"""Booking preferences and single-use preparation for the shared ICP runner."""
import hashlib
import json
import os
import re
import tempfile
from datetime import date, time
from pathlib import Path

from notification_bridge import applicant_for_form

DEFAULTS = {'city': 'either', 'dateFrom': '', 'dateTo': '',
            'timeFrom': '', 'timeTo': '', 'offices': ''}


def validate_preferences(data):
    # Keep the legacy fields in storage for older dashboards on the same database.
    if isinstance(data, dict) and set(data) == {'city', 'offices'}:
        data = {**DEFAULTS, **data}
    if not isinstance(data, dict) or set(data) != set(DEFAULTS):
        raise ValueError('Provide all booking preference fields.')
    if any(not isinstance(value, str) for value in data.values()):
        raise ValueError('Preferences must be text values.')
    if data['city'] not in {'either', 'Madrid', 'Barcelona'}:
        raise ValueError('Choose Madrid, Barcelona, or either city.')
    for key in ('dateFrom', 'dateTo'):
        if data[key] and date.fromisoformat(data[key]).isoformat() != data[key]:
            raise ValueError('Use a valid appointment date.')
    for key in ('timeFrom', 'timeTo'):
        if data[key] and time.fromisoformat(data[key]).strftime('%H:%M') != data[key]:
            raise ValueError('Use a valid appointment time.')
    for start, end in (('dateFrom', 'dateTo'), ('timeFrom', 'timeTo')):
        if data[start] and data[end] and data[start] > data[end]:
            raise ValueError('The end of a range must follow its start.')
    if len(data['offices']) > 240:
        raise ValueError('Office preferences must be at most 240 characters.')
    return {**data, 'offices': data['offices'].strip()}


def read_booking(runtime, *, shared_database=None):
    if shared_database is not None:
        stored = shared_database.read_preferences()
        if stored is None:
            return dict(DEFAULTS), False
        armed = 'preparation' in stored
        return validate_preferences({key: value for key, value in stored.items() if key != 'preparation'}), armed
    try:
        return validate_preferences(json.loads((Path(runtime) / 'booking-preferences.json').read_text())), False
    except FileNotFoundError:
        return dict(DEFAULTS), False


def read_preferences(runtime, *, shared_database=None):
    return read_booking(runtime, shared_database=shared_database)[0]


def applicant_key(applicant):
    return hashlib.sha256(json.dumps(applicant, sort_keys=True).encode()).hexdigest()


def prepare_once(database, preferences, contact):
    if database is None:
        raise ValueError('Automatic preparation requires the shared database.')
    preferences = validate_preferences(preferences)
    if not isinstance(contact, dict) or set(contact) != {'phone', 'email'} or not all(
            isinstance(value, str) for value in contact.values()):
        raise ValueError('Enter the applicant’s phone and email.')
    phone = re.sub(r'[ -]', '', contact['phone']).removeprefix('+34')
    email = contact['email'].strip()
    if not re.fullmatch(r'[67][0-9]{8}', phone):
        raise ValueError('Enter a Spanish mobile number with nine digits.')
    if len(email) > 254 or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
        raise ValueError('Enter a valid booking email address.')
    roster = database.read_applicants()
    if len(roster) != 1:
        raise ValueError('Automatic preparation requires exactly one monitored applicant.')
    applicant = applicant_for_form(roster)
    database.write_preferences({**preferences, 'preparation': {
        'applicant': applicant_key(applicant), 'phone': phone, 'email': email,
    }})
    return preferences


def take_preparation(database, applicant, province):
    """Consume the approval under the preferences row lock, before any form action."""
    if database is None or not applicant:
        return None
    with database.connect() as connection:
        row = connection.execute('select value from spain_monitor.preferences where id for update').fetchone()
        if not row or not isinstance(row[0], dict) or 'preparation' not in row[0]:
            return None
        stored = dict(row[0])
        approval = stored.pop('preparation')
        preferences = validate_preferences(stored)
        if (preferences['city'] not in ('either', province)
                or not isinstance(approval, dict) or approval.get('applicant') != applicant_key(applicant)):
            return None
        roster = connection.execute('select roster from spain_monitor.applicants where id').fetchone()
        if not roster or len(roster[0]) != 1 or applicant_for_form(roster[0]) != applicant:
            return None
        connection.execute("update spain_monitor.preferences set value = value - 'preparation' where id")
        return {'city': preferences['city'], 'offices': preferences['offices'],
                'phone': approval['phone'], 'email': approval['email']}


def write_preferences(runtime, data, *, shared_database=None):
    preferences = validate_preferences(data)
    if shared_database is not None:
        shared_database.write_preferences(preferences)
        return preferences
    runtime = Path(runtime)
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix='.booking-', dir=runtime)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(preferences, stream)
            stream.write('\n')
        os.replace(temporary, runtime / 'booking-preferences.json')
    finally:
        Path(temporary).unlink(missing_ok=True)
    return preferences
