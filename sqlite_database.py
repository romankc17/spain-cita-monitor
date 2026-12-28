"""SQLite storage for the local monitor scheduler, roster and preferences."""

import hashlib
import json
import math
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from monitor_settings import SESSION_PROXY_HOSTS

ROOT = Path(__file__).resolve().parent
SQLITE_PATH = ROOT / 'tmp' / 'spain-monitor.sqlite3'
INFINITY = 10**18


def proxy_job_key(proxy):
    parsed = urlsplit(proxy)
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    session = unquote(parsed.username or '') if parsed.hostname in SESSION_PROXY_HOSTS else ''
    return hashlib.sha256(f'{parsed.hostname}:{port}/{session}'.encode()).hexdigest()


class SQLiteDatabase:
    """Local SQLite store for the single-machine dashboard and monitor runners."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = threading.RLock()
        self._initialize()

    @contextmanager
    def connect(self):
        # A fresh connection per operation is cheap for SQLite and lets the
        # dashboard and monitor see each other's writes without stale state.
        with self.lock:
            connection = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
            try:
                connection.execute('PRAGMA busy_timeout = 30000')
                yield connection
            except sqlite3.Error as error:
                raise OSError('Shared database unavailable. Check the SQLite database file.') from error
            finally:
                connection.close()

    def _initialize(self):
        with self.connect() as connection:
            connection.execute('PRAGMA journal_mode = WAL')
            connection.execute('PRAGMA synchronous = NORMAL')
            connection.executescript("""
                create table if not exists pool (
                    id integer primary key check (id = 1),
                    next_turn integer not null default 0,
                    lease_until integer not null default 0,
                    claim_id text
                );
                insert or ignore into pool (id, next_turn, lease_until, claim_id) values (1, 0, 0, null);
                create table if not exists jobs (
                    job_key text primary key,
                    next_turn integer not null
                );
                create table if not exists proxies (
                    position integer primary key autoincrement,
                    tag text not null unique,
                    url text not null,
                    enabled integer not null default 1
                );
                create table if not exists applicants (
                    id integer primary key check (id = 1),
                    roster text not null,
                    next_client integer not null default 0 check (next_client >= 0)
                );
                create table if not exists preferences (
                    id integer primary key check (id = 1),
                    value text not null
                );
            """)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def seed_from_local_files(self):
        with self.connect() as connection:
            if connection.execute('select count(*) from proxies').fetchone()[0] == 0:
                try:
                    from cita_monitor import load_proxies, proxy_tags
                    path = ROOT / 'proxies.txt'
                    values = load_proxies(path)
                    tags = proxy_tags(values, path)
                    connection.execute('BEGIN IMMEDIATE')
                    connection.executemany(
                        'insert into proxies (tag, url, enabled) values (?, ?, 1)',
                        list(zip(tags, values)))
                    connection.execute('COMMIT')
                except (OSError, ValueError, SystemExit):
                    try:
                        connection.execute('ROLLBACK')
                    except sqlite3.Error:
                        pass
            if connection.execute('select count(*) from applicants').fetchone()[0] == 0:
                try:
                    roster = json.loads((ROOT / 'applicants.json').read_text())
                    if isinstance(roster, list) and roster:
                        connection.execute('BEGIN IMMEDIATE')
                        connection.execute(
                            'insert into applicants (id, roster, next_client) values (1, ?, 0)',
                            (json.dumps(roster, ensure_ascii=False),))
                        connection.execute('COMMIT')
                except (OSError, ValueError):
                    try:
                        connection.execute('ROLLBACK')
                    except sqlite3.Error:
                        pass

    def check(self):
        with self.connect() as connection:
            connection.execute('select claim_id from pool where id = 1').fetchone()

    def read_proxies(self):
        with self.connect() as connection:
            rows = connection.execute('select tag, url, enabled from proxies order by position').fetchall()
        return [(tag, url, bool(enabled)) for tag, url, enabled in rows]

    def dashboard_pool(self):
        with self.connect() as connection:
            rows = connection.execute('select tag, url, enabled from proxies order by position').fetchall()
            proxies = [(tag, url, bool(enabled)) for tag, url, enabled in rows]
            pause = self._slot_pause(connection)
        return proxies, pause

    def monitor_proxies(self):
        entries = self.read_proxies()
        if not any(enabled for _, _, enabled in entries):
            raise ValueError('The shared database has no enabled proxies.')
        for _, proxy, _ in entries:
            parsed = urlsplit(proxy)
            if parsed.scheme not in {'http', 'https'} or not parsed.hostname or not parsed.username:
                raise ValueError('The shared database must contain authenticated HTTP(S) proxies.')
        return entries

    def read_applicants(self):
        with self.connect() as connection:
            row = connection.execute('select roster from applicants where id = 1').fetchone()
        if not row:
            raise ValueError('The shared applicant roster is empty.')
        return json.loads(row[0])

    @contextmanager
    def client_transaction(self):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                row = connection.execute(
                    'select roster, next_client from applicants where id = 1'
                ).fetchone()
                if not row:
                    raise ValueError('The shared applicant roster is empty.')
                roster = json.loads(row[0])
                state = {'roster': roster, 'index': row[1]}
                yield state
                if state['roster'] != roster:
                    connection.execute(
                        'update applicants set roster = ?, next_client = ? where id = 1',
                        (json.dumps(state['roster'], ensure_ascii=False), state['index']))
                elif state['index'] != row[1]:
                    connection.execute('update applicants set next_client = ? where id = 1',
                                       (state['index'],))
                connection.execute('COMMIT')
            except BaseException:
                connection.execute('ROLLBACK')
                raise

    def add_proxies(self, entries):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                connection.executemany(
                    'insert into proxies (tag, url, enabled) values (?, ?, ?)',
                    [(tag, url, 1 if enabled else 0) for tag, url, enabled in entries])
                connection.execute('COMMIT')
            except BaseException:
                connection.execute('ROLLBACK')
                raise

    def change_proxies(self, tags, *, enabled=None):
        tags = list(tags)
        if not tags:
            return
        placeholders = ','.join('?' for _ in tags)
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                if enabled is None:
                    result = connection.execute(
                        f'delete from proxies where tag in ({placeholders})', tags)
                else:
                    result = connection.execute(
                        f'update proxies set enabled = ? where tag in ({placeholders})',
                        [1 if enabled else 0, *tags])
                if result.rowcount != len(tags):
                    raise ValueError('The shared proxy list changed. Refresh and try again.')
                connection.execute('COMMIT')
            except BaseException:
                connection.execute('ROLLBACK')
                raise

    def update_proxy(self, tag, url):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                result = connection.execute('update proxies set url = ? where tag = ?', (url, tag))
                if result.rowcount != 1:
                    raise ValueError('The selected proxy is no longer available.')
                connection.execute('COMMIT')
            except BaseException:
                connection.execute('ROLLBACK')
                raise

    def claim(self, job_key, interval, gap, *, tag=None):
        token = str(uuid4())
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                if tag is not None:
                    row = connection.execute(
                        'select url, enabled from proxies where tag = ?', (tag,)).fetchone()
                    if not row or not row[1] or proxy_job_key(row[0]) != job_key:
                        connection.execute('ROLLBACK')
                        return None, 30000
                pool = connection.execute(
                    'select next_turn, lease_until from pool where id = 1').fetchone()
                job = connection.execute(
                    'select next_turn from jobs where job_key = ?', (job_key,)).fetchone()
                now = int(time.time() * 1000)
                due = max(pool[0], job[0] if job else 0)
                if pool[1] > now:
                    due = max(due, min(pool[1], now + 10000))
                if due > now:
                    connection.execute('ROLLBACK')
                    return None, min(2147483647, math.ceil(due - now))
                connection.execute(
                    'insert into jobs (job_key, next_turn) values (?, ?) '
                    'on conflict (job_key) do update set next_turn = excluded.next_turn',
                    (job_key, now + max(0, int(interval)) * 1000))
                connection.execute(
                    'update pool set next_turn = ?, lease_until = ?, claim_id = ? where id = 1',
                    (now + max(0, int(gap)) * 1000, now + 300000, token))
                connection.execute('COMMIT')
                return token, 0
            except BaseException:
                connection.execute('ROLLBACK')
                raise

    def finish(self, token, pause_seconds):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                now = int(time.time() * 1000)
                connection.execute(
                    'update pool set claim_id = null, lease_until = 0, '
                    'next_turn = max(next_turn, ?) where id = 1 and claim_id = ?',
                    (now + max(0, int(pause_seconds)) * 1000, str(token)))
                connection.execute('COMMIT')
            except BaseException:
                connection.execute('ROLLBACK')
                raise

    def clear_stale_lease(self):
        """Release a finite scheduler claim left behind by a stopped monitor process."""
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                connection.execute(
                    'update pool set lease_until = 0, claim_id = null '
                    'where id = 1 and lease_until <> ?', (INFINITY,))
                connection.execute('COMMIT')
            except BaseException:
                connection.execute('ROLLBACK')
                raise

    @staticmethod
    def _slot_pause(connection):
        row = connection.execute(
            'select claim_id from pool where id = 1 and lease_until = ?', (INFINITY,)).fetchone()
        return str(row[0]) if row and row[0] else None

    def slot_pause(self):
        with self.connect() as connection:
            return self._slot_pause(connection)

    def pause_for_slot(self, pause_id):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                result = connection.execute(
                    'update pool set lease_until = ?, claim_id = ? '
                    'where id = 1 and lease_until <> ?', (INFINITY, str(pause_id), INFINITY))
                if result.rowcount:
                    connection.execute('COMMIT')
                    return str(pause_id)
                existing = self._slot_pause(connection)
                connection.execute('ROLLBACK')
                if not existing:
                    raise OSError('Shared pause could not be verified.')
                return existing
            except BaseException:
                try:
                    connection.execute('ROLLBACK')
                except sqlite3.Error:
                    pass
                raise

    def release_slot_pause(self, pause_id):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                result = connection.execute(
                    'update pool set claim_id = null, lease_until = 0 '
                    'where id = 1 and lease_until = ? and claim_id = ?', (INFINITY, str(pause_id)))
                connection.execute('COMMIT')
                return result.rowcount == 1
            except BaseException:
                connection.execute('ROLLBACK')
                raise

    def read_preferences(self):
        with self.connect() as connection:
            row = connection.execute('select value from preferences where id = 1').fetchone()
        return json.loads(row[0]) if row else None

    def write_preferences(self, preferences):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                connection.execute(
                    'insert into preferences (id, value) values (1, ?) '
                    'on conflict (id) do update set value = excluded.value',
                    (json.dumps(preferences, ensure_ascii=False),))
                connection.execute('COMMIT')
            except BaseException:
                connection.execute('ROLLBACK')
                raise

    def take_preparation(self, applicant, province):
        from booking_preferences import applicant_key, validate_preferences
        from client_roster import enabled_clients
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                row = connection.execute('select value from preferences where id = 1').fetchone()
                if not row:
                    connection.execute('ROLLBACK')
                    return None
                stored = json.loads(row[0])
                if not isinstance(stored, dict) or 'preparation' not in stored:
                    connection.execute('ROLLBACK')
                    return None
                stored = dict(stored)
                approval = stored.pop('preparation')
                preferences = validate_preferences(stored)
                if (preferences['city'] not in ('either', province)
                        or not isinstance(approval, dict)
                        or approval.get('applicant') != applicant_key(applicant)):
                    connection.execute('ROLLBACK')
                    return None
                roster = connection.execute('select roster from applicants where id = 1').fetchone()
                if not roster or enabled_clients(json.loads(roster[0])) != [applicant]:
                    connection.execute('ROLLBACK')
                    return None
                connection.execute('update preferences set value = ? where id = 1',
                                   (json.dumps(preferences, ensure_ascii=False),))
                connection.execute('COMMIT')
                return {'city': preferences['city'], 'offices': preferences['offices'],
                        'phone': approval['phone'], 'email': approval['email']}
            except BaseException:
                connection.execute('ROLLBACK')
                raise


def open_database(settings=None):
    path = os.environ.get('SPAIN_SQLITE_PATH')
    if not path and isinstance(settings, dict):
        path = settings.get('sqlite_path')
    target = Path(path).expanduser() if path else SQLITE_PATH
    database = SQLiteDatabase(target)
    if target.resolve() == SQLITE_PATH.resolve():
        database.seed_from_local_files()
    if not path:
        from firestore_database import FirestoreDatabase, configured
        if configured():
            shared = FirestoreDatabase(database)
            shared.seed_from_local()
            return shared
    return database
