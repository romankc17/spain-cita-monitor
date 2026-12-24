"""Preferences for a human-completed ICP booking."""
import json
import os
import tempfile
from datetime import date, time
from pathlib import Path

DEFAULTS = {'city': 'either', 'dateFrom': '', 'dateTo': '',
            'timeFrom': '', 'timeTo': '', 'offices': ''}


def validate_preferences(data):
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


def read_preferences(runtime, *, shared_database=None):
    if shared_database is not None:
        preferences = shared_database.read_preferences()
        return dict(DEFAULTS) if preferences is None else validate_preferences(preferences)
    try:
        return validate_preferences(json.loads((Path(runtime) / 'booking-preferences.json').read_text()))
    except FileNotFoundError:
        return dict(DEFAULTS)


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
