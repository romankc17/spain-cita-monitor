"""Client management and one shared rotation for the ICP identity forms."""
import fcntl
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import date
from pathlib import Path

FIELDS = ('nie', 'name', 'nationality', 'birth_year')
CONTACT_FIELDS = ('phone', 'email')


def normalize_phone(value):
    phone = re.sub(r'[ -]', '', value.strip()).removeprefix('+34') if isinstance(value, str) else ''
    if not re.fullmatch(r'[67][0-9]{8}', phone):
        raise ValueError('Enter a Spanish mobile number with nine digits.')
    return phone


def normalize_email(value):
    email = value.strip() if isinstance(value, str) else ''
    if len(email) > 254 or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
        raise ValueError('Enter a valid booking email address.')
    return email


def stored_contact(row):
    try:
        phone = normalize_phone(row.get('phone'))
    except ValueError:
        phone = ''
    try:
        email = normalize_email(row.get('email'))
    except ValueError:
        email = ''
    return {'phone': phone, 'email': email}


def form_fields(row):
    data = {key: row.get(key) for key in FIELDS[:3]}
    if not all(isinstance(value, str) and value.strip() for value in data.values()):
        raise ValueError('Enter the NIE, full name and nationality.')
    if not re.fullmatch(r'[XYZ][0-9]{7}[A-Z]', data['nie']):
        raise ValueError('Enter a NIE such as X1234567L.')
    year = row.get('birth_year')
    if type(year) in {str, int} and re.fullmatch(r'[0-9]{4}', str(year)):
        data['birth_year'] = str(year)
    return data


def _people(roster):
    """Older rosters can repeat a person for different provinces."""
    if not isinstance(roster, list):
        raise ValueError('Invalid client list.')
    people = {}
    for row in roster:
        if not isinstance(row, dict) or type(row.get('enabled', True)) is not bool:
            raise ValueError('Invalid client record.')
        data = form_fields(row)
        nie = data['nie']
        if nie not in people or row.get('province_code') == 8:
            people[nie] = {**data, **stored_contact(row), 'enabled': row.get('enabled', True)}
    return list(people.values())


def clients(roster):
    return [{key: value for key, value in person.items() if key not in CONTACT_FIELDS}
            for person in _people(roster)]


def enabled_clients(roster):
    return [{key: value for key, value in person.items() if key != 'enabled'}
            for person in clients(roster) if person['enabled']]


def validate_client(data):
    fields = {*FIELDS, *CONTACT_FIELDS, 'enabled'}
    if not isinstance(data, dict) or set(data) != fields or type(data['enabled']) is not bool:
        raise ValueError('Check the client details.')
    if not all(isinstance(data[key], str) for key in (*FIELDS, *CONTACT_FIELDS)):
        raise ValueError('Check the client details.')
    person = form_fields({key: data[key].strip().upper() for key in FIELDS})
    if any(len(person[key]) > 120 or not person[key].isprintable() for key in ('name', 'nationality')):
        raise ValueError('Check the full name and nationality.')
    year = int(person.get('birth_year', 0))
    if not 1900 <= year <= date.today().year:
        raise ValueError('Enter a valid four-digit birth year.')
    return {**person, 'birth_year': year, 'phone': normalize_phone(data['phone']),
            'email': normalize_email(data['email']), 'enabled': data['enabled']}


def revision(roster):
    return hashlib.sha256(json.dumps(roster, sort_keys=True).encode()).hexdigest()


def write_private_json(path, data):
    descriptor, name = tempfile.mkstemp(dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class ClientRoster:
    def __init__(self, path, database=None):
        self.path = Path(path)
        self.database = database
        self.cursor = self.path.parent / 'tmp' / 'client-rotation.json'

    def read(self):
        if self.database is not None:
            return self.database.read_applicants()
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return []

    def view(self):
        roster = self.read()
        return {'clients': _people(roster), 'revision': revision(roster), 'shared': self.database is not None}

    @contextmanager
    def transaction(self):
        if self.database is not None:
            with self.database.client_transaction() as state:
                yield state
            return
        self.cursor.parent.mkdir(mode=0o700, exist_ok=True)
        descriptor = os.open(self.cursor.with_suffix('.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(descriptor, 'rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            roster = self.read()
            index = json.loads(self.cursor.read_text()) if self.cursor.exists() else 0
            if type(index) is not int or index < 0:
                raise ValueError('Invalid client rotation.')
            state = {'roster': roster, 'index': index}
            yield state
            if state['roster'] != roster:
                write_private_json(self.path, state['roster'])
            if state['index'] != index:
                write_private_json(self.cursor, state['index'])

    def next_form(self):
        if self.database is not None and hasattr(self.database, 'next_form'):
            return self.database.next_form()
        # A single shared client also works on installations with the original read-only roster.
        if self.database is not None:
            active = enabled_clients(self.read())
            if len(active) == 1:
                return active[0], False
        with self.transaction() as state:
            active = enabled_clients(state['roster'])
            if not active:
                raise ValueError('Add an enabled client before checking slots.')
            index = state['index'] % len(active)
            state['index'] = index + 1
            return active[index], len(active) > 1

    def can_reuse(self, applicant):
        return applicant is not None and enabled_clients(self.read()) == [applicant]

    def update(self, request):
        if not isinstance(request, dict) or set(request) != {'revision', 'original', 'client'}:
            raise ValueError('Invalid client change.')
        original = request['original']
        person = validate_client(request['client']) if request['client'] is not None else None
        with self.transaction() as state:
            roster = state['roster']
            if request['revision'] != revision(roster):
                raise ValueError('The client list changed. Reload the page and try again.')
            existing = {row['nie'] for row in clients(roster)}
            if original is not None and (not isinstance(original, str) or original not in existing):
                raise ValueError('Client unavailable.')
            if person and person['nie'] != original and person['nie'] in existing:
                raise ValueError('A client with this NIE already exists.')
            if original is None:
                if not person:
                    raise ValueError('Select a client to remove.')
                updated = [*roster, {**person, 'province_code': 8, 'office': 'Cualquier oficina'}]
            else:
                updated = [{**row, **person} if row['nie'] == original else row
                           for row in roster if person or row['nie'] != original]
            active = enabled_clients(updated)
            if not active:
                raise ValueError('Keep at least one enabled client.')
            # Keep the next turn in place when a preceding client is paused or removed.
            before = enabled_clients(roster)
            if original is None and person['enabled'] and state['index'] == len(before):
                state['index'] = len(before)
            elif before:
                start = state['index'] % len(before)
                order = [row['nie'] for row in before[start:] + before[:start]]
                if person and original in order:
                    order[order.index(original)] = person['nie']
                positions = {row['nie']: i for i, row in enumerate(active)}
                state['index'] = next((positions[nie] for nie in order if nie in positions), 0)
            state['roster'] = updated
            return {'clients': _people(updated), 'revision': revision(updated), 'shared': self.database is not None}
