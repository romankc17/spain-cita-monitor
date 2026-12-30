"""Firestore storage for shared proxies, clients and booking settings."""

from contextlib import contextmanager
import json
import os
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from monitor_paths import ROOT

CREDENTIALS = ROOT / 'firestore-service-account.json'
COLLECTION = 'monitor'
CACHE_SECONDS = 15


def configured():
    path = os.environ.get('SPAIN_FIRESTORE_CREDENTIALS')
    return Path(path).is_file() if path else CREDENTIALS.is_file()


def _transactional(function):
    from google.cloud import firestore
    return firestore.transactional(function)


class FirestoreStore:
    """Document store with a short read cache and transactional writes."""

    def __init__(self, credentials_path=None, cache_seconds=None):
        configured_path = os.environ.get('SPAIN_FIRESTORE_CREDENTIALS') or CREDENTIALS
        self.credentials_path = Path(credentials_path or configured_path)
        self.cache_seconds = CACHE_SECONDS if cache_seconds is None else float(cache_seconds)
        if cache_seconds is None and os.environ.get('SPAIN_FIRESTORE_CACHE_SECONDS'):
            self.cache_seconds = float(os.environ['SPAIN_FIRESTORE_CACHE_SECONDS'])
        self.lock = threading.RLock()
        self._client = None
        self._cache = {}
        self._expires = {}

    def client(self):
        if self._client is None:
            try:
                from google.cloud import firestore
                from google.oauth2 import service_account
            except ImportError:
                raise OSError('Install requirements.txt to use Firestore storage') from None
            try:
                settings = json.loads(self.credentials_path.read_text())
                credentials = service_account.Credentials.from_service_account_file(str(self.credentials_path))
                self._client = firestore.Client(project=settings.get('project_id'), credentials=credentials)
            except (OSError, ValueError, TypeError, KeyError) as error:
                raise OSError('Check the Firestore service-account file') from error
        return self._client

    def document(self, name):
        return self.client().collection(COLLECTION).document(name)

    def _copy(self, value):
        return json.loads(json.dumps(value)) if value is not None else None

    def _read(self, name, transaction=None):
        try:
            snapshot = (self.document(name).get(transaction=transaction) if transaction is not None
                        else self.document(name).get())
            return self._copy(snapshot.to_dict() if snapshot.exists else None)
        except OSError:
            raise
        except Exception as error:
            raise OSError('Firestore storage is unavailable') from error

    def _remember(self, name, data):
        with self.lock:
            self._cache[name] = self._copy(data)
            self._expires[name] = time.monotonic() + self.cache_seconds

    def read(self, name, *, fresh=False):
        with self.lock:
            if not fresh and name in self._cache and time.monotonic() < self._expires.get(name, 0):
                return self._copy(self._cache[name])
        data = self._read(name)
        self._remember(name, data)
        return data

    def mutate(self, name, change):
        """Apply change(current, transaction) inside a transaction.

        Returning None leaves the document untouched. The change function may
        read other documents through the same transaction."""
        with self.lock:
            transaction = self.client().transaction()

            @_transactional
            def run(active):
                current = self._read(name, active)
                updated = change(self._copy(current), active)
                if updated is None:
                    return current
                if not isinstance(updated, dict):
                    raise ValueError('Shared document data is invalid.')
                active.set(self.document(name), updated)
                return updated

            try:
                updated = run(transaction)
            except ValueError:
                raise
            except OSError:
                raise
            except Exception as error:
                raise OSError('Firestore storage is unavailable') from error
            self._remember(name, updated)
            return self._copy(updated)

    def seed(self, name, data):
        def fill(current, _active):
            return current if current is not None else data
        return self.mutate(name, fill)


class FirestoreDatabase:
    """Firestore for shared proxies, clients and settings; SQLite for local runner state."""

    def __init__(self, local, store=None):
        self.local = local
        self.store = store or FirestoreStore()

    def __getattr__(self, name):
        return getattr(self.local, name)

    def check(self):
        self.local.check()
        self.store.read('proxies', fresh=True)

    def seed_from_local(self):
        """Create missing shared documents from the local SQLite database."""
        if self.store.read('proxies') is None:
            self.store.seed('proxies', self._proxy_doc(self.local.read_proxies()))
        if self.store.read('applicants') is None:
            try:
                roster = self.local.read_applicants()
            except (OSError, ValueError):
                roster = None
            if roster is not None:
                with self.local.connect() as connection:
                    row = connection.execute('select next_client from applicants where id = 1').fetchone()
                self.store.seed('applicants', {'roster': roster, 'next_client': int(row[0]) if row else 0})
        if self.store.read('preferences') is None:
            try:
                preferences = self.local.read_preferences()
            except OSError:
                preferences = None
            if preferences is not None:
                self.store.seed('preferences', {'value': preferences})

    # Proxies

    @staticmethod
    def _parse_proxies(data):
        entries = data.get('entries') if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise OSError('Saved Firestore proxies are invalid')
        rows = []
        for entry in entries:
            if (not isinstance(entry, dict) or set(entry) != {'tag', 'url', 'enabled'}
                    or not isinstance(entry['tag'], str) or not entry['tag']
                    or not isinstance(entry['url'], str) or type(entry['enabled']) is not bool):
                raise OSError('Saved Firestore proxies are invalid')
            rows.append((entry['tag'], entry['url'], entry['enabled']))
        if len({tag for tag, _, _ in rows}) != len(rows):
            raise OSError('Saved Firestore proxies are invalid')
        return rows

    @staticmethod
    def _proxy_doc(rows):
        return {'entries': [{'tag': tag, 'url': url, 'enabled': enabled} for tag, url, enabled in rows]}

    def read_proxies(self):
        return self._parse_proxies(self.store.read('proxies'))

    def dashboard_pool(self):
        return self.read_proxies(), self.local.slot_pause()

    def monitor_proxies(self):
        entries = self.read_proxies()
        if not any(enabled for _, _, enabled in entries):
            raise ValueError('Firestore has no enabled proxies.')
        for _, proxy, _ in entries:
            parsed = urlsplit(proxy)
            if parsed.scheme not in {'http', 'https'} or not parsed.hostname or not parsed.username:
                raise ValueError('Firestore must contain authenticated HTTP(S) proxies.')
        return entries

    def _change_proxies(self, change):
        def apply(data, _active):
            return self._proxy_doc(change(self._parse_proxies(data)))
        return self._parse_proxies(self.store.mutate('proxies', apply))

    def add_proxies(self, entries):
        def add(rows):
            existing = {tag for tag, _, _ in rows}
            additions = [(tag, url, bool(enabled)) for tag, url, enabled in entries]
            if len({tag for tag, _, _ in additions} - existing) != len(additions):
                raise ValueError('A proxy with this ID already exists.')
            return [*rows, *additions]
        self._change_proxies(add)

    def change_proxies(self, tags, *, enabled=None):
        tags = list(tags)
        if not tags:
            return
        wanted = set(tags)
        def change(rows):
            if enabled is None:
                keep = [row for row in rows if row[0] not in wanted]
                if len(rows) - len(keep) != len(wanted):
                    raise ValueError('The shared proxy list changed. Refresh and try again.')
                return keep
            if sum(1 for row in rows if row[0] in wanted) != len(wanted):
                raise ValueError('The shared proxy list changed. Refresh and try again.')
            return [(tag, url, bool(enabled) if tag in wanted else row_enabled)
                    for tag, url, row_enabled in rows]
        self._change_proxies(change)

    def claim(self, job_key, interval, gap, *, tag=None):
        """Validate the endpoint against Firestore, then claim the local pool slot."""
        from sqlite_database import proxy_job_key
        if tag is not None:
            entry = next((row for row in self.read_proxies() if row[0] == tag), None)
            if entry is None or not entry[2] or proxy_job_key(entry[1]) != job_key:
                return None, 30000
        return self.local.claim(job_key, interval, gap)

    def update_proxy(self, tag, url):
        def change(rows):
            if sum(1 for row in rows if row[0] == tag) != 1:
                raise ValueError('The selected proxy is no longer available.')
            return [(row_tag, url if row_tag == tag else row_url, row_enabled)
                    for row_tag, row_url, row_enabled in rows]
        self._change_proxies(change)

    # Clients

    def read_applicants(self):
        data = self.store.read('applicants')
        if not isinstance(data, dict) or not isinstance(data.get('roster'), list):
            raise ValueError('The shared applicant roster is empty.')
        return data['roster']

    def next_form(self):
        from client_roster import enabled_clients
        result = {}
        def change(data, _active):
            if (not isinstance(data, dict) or not isinstance(data.get('roster'), list)
                    or type(data.get('next_client')) is not int or data['next_client'] < 0):
                raise ValueError('The shared applicant roster is empty.')
            active_clients = enabled_clients(data['roster'])
            if not active_clients:
                raise ValueError('Add an enabled client before checking slots.')
            if len(active_clients) == 1:
                result.update(applicant=active_clients[0], rotating=False)
                return None
            index = data['next_client'] % len(active_clients)
            result.update(applicant=active_clients[index], rotating=True)
            return {'roster': data['roster'], 'next_client': index + 1}
        self.store.mutate('applicants', change)
        return result['applicant'], result['rotating']

    @contextmanager
    def client_transaction(self):
        data = self.store.read('applicants', fresh=True)
        if (not isinstance(data, dict) or not isinstance(data.get('roster'), list)
                or type(data.get('next_client')) is not int or data['next_client'] < 0):
            raise ValueError('The shared applicant roster is empty.')
        state = {'roster': data['roster'], 'index': data['next_client']}
        yield state
        if state['roster'] == data['roster'] and state['index'] == data['next_client']:
            return
        def change(current, _active):
            if (not isinstance(current, dict) or current.get('roster') != data['roster']
                    or current.get('next_client') != data['next_client']):
                raise ValueError('The client list changed on another computer. Reload and try again.')
            return {'roster': state['roster'], 'next_client': state['index']}
        self.store.mutate('applicants', change)

    # Booking preferences

    def read_preferences(self):
        data = self.store.read('preferences')
        if data is None:
            return None
        if not isinstance(data, dict) or 'value' not in data:
            raise OSError('Saved Firestore preferences are invalid')
        return data['value']

    def write_preferences(self, preferences):
        self.store.mutate('preferences', lambda _current, _active: {'value': preferences})
        return preferences

    def take_preparation(self, applicant, province):
        from booking_preferences import applicant_key, validate_preferences
        from client_roster import enabled_clients
        result = {}
        def change(data, active):
            stored = data.get('value') if isinstance(data, dict) else None
            if not isinstance(stored, dict) or 'preparation' not in stored:
                result['plan'] = None
                return None
            try:
                stored = dict(stored)
                approval = stored.pop('preparation')
                preferences = validate_preferences(stored)
                roster_doc = self.store._read('applicants', active)
                if (preferences['city'] not in ('either', province)
                        or not isinstance(approval, dict)
                        or approval.get('applicant') != applicant_key(applicant)
                        or not isinstance(roster_doc, dict)
                        or enabled_clients(roster_doc.get('roster') or []) != [applicant]):
                    result['plan'] = None
                    return None
            except (ValueError, TypeError, KeyError):
                result['plan'] = None
                return None
            result['plan'] = {'city': preferences['city'], 'offices': preferences['offices'],
                              'phone': approval.get('phone'), 'email': approval.get('email')}
            return {'value': preferences}
        self.store.mutate('preferences', change)
        return result.get('plan')
