"""Postgres storage for the shared monitor scheduler and booking preferences."""

import hashlib
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from monitor_settings import SESSION_PROXY_HOSTS, read_monitor_config
from sqlite_database import SQLiteDatabase, open_database, proxy_job_key

CONFIG = Path(__file__).resolve().with_name('.spain-database-url')


class SharedDatabase:
    def __init__(self, connection_string):
        try:
            import psycopg
        except ImportError:
            raise OSError('Install requirements.txt to use the shared database') from None
        self.driver = psycopg
        self.connection_string = connection_string
        self.connection = None
        self.lock = threading.RLock()

    @classmethod
    def configured(cls):
        return open_database()

    def open(self):
        settings = self.driver.conninfo.conninfo_to_dict(self.connection_string)
        sslmode = settings.get('sslmode')
        if sslmode not in {'verify-ca', 'verify-full'}:
            sslmode = 'require'
        root_cert = settings.get('sslrootcert')
        if root_cert and root_cert != 'system':
            root_cert = str(CONFIG.parent / root_cert)
        connection = self.driver.connect(self.connection_string, connect_timeout=5, sslmode=sslmode,
                                         sslrootcert=root_cert, prepare_threshold=None)
        connection.execute('set statement_timeout = 1200')
        connection.commit()
        return connection

    def close(self):
        connection, self.connection = self.connection, None
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass

    @contextmanager
    def connect(self):
        # Each connection setup takes seconds with the hosted database. Reuse
        # one connection per process; the monitor and dashboard call small
        # queries frequently while scheduling checks.
        with self.lock:
            try:
                if self.connection is None or self.connection.closed or self.connection.broken:
                    self.close()
                    self.connection = self.open()
                with self.connection.transaction():
                    yield self.connection
            except self.driver.Error:
                self.close()
                raise OSError('Shared database unavailable. Check the connection and migration.') from None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def check(self):
        with self.connect() as connection:
            connection.execute('select claim_id from spain_monitor.pool where id').fetchone()

    def read_proxies(self):
        with self.connect() as connection:
            return connection.execute(
                'select tag, url, enabled from spain_monitor.proxies order by position'
            ).fetchall()

    def dashboard_pool(self):
        with self.connect() as connection:
            proxies = connection.execute(
                'select tag, url, enabled from spain_monitor.proxies order by position'
            ).fetchall()
            return proxies, self._slot_pause(connection)

    def monitor_proxies(self):
        entries = self.read_proxies()
        if not any(enabled for _, _, enabled in entries):
            raise ValueError('Supabase has no enabled proxies.')
        for _, proxy, _ in entries:
            parsed = urlsplit(proxy)
            if parsed.scheme not in {'http', 'https'} or not parsed.hostname or not parsed.username:
                raise ValueError('Supabase must contain authenticated HTTP(S) proxies.')
        return entries

    def read_applicants(self):
        with self.connect() as connection:
            row = connection.execute('select roster from spain_monitor.applicants where id').fetchone()
        if not row:
            raise ValueError('The shared applicant roster is empty.')
        return row[0]

    @contextmanager
    def client_transaction(self):
        from psycopg.types.json import Jsonb

        with self.connect() as connection:
            row = connection.execute(
                'select roster, next_client from spain_monitor.applicants where id for update'
            ).fetchone()
            if not row:
                raise ValueError('The shared applicant roster is empty.')
            state = {'roster': row[0], 'index': row[1]}
            yield state
            if state['roster'] != row[0]:
                connection.execute('update spain_monitor.applicants set roster = %s, next_client = %s where id',
                                   (Jsonb(state['roster']), state['index']))
            elif state['index'] != row[1]:
                connection.execute('update spain_monitor.applicants set next_client = %s where id', (state['index'],))

    def add_proxies(self, entries):
        with self.connect() as connection:
            connection.cursor().executemany(
                'insert into spain_monitor.proxies (tag, url, enabled) values (%s, %s, %s)', entries)

    def change_proxies(self, tags, *, enabled=None):
        with self.connect() as connection:
            if enabled is None:
                result = connection.execute('delete from spain_monitor.proxies where tag = any(%s)', (tags,))
            else:
                result = connection.execute(
                    'update spain_monitor.proxies set enabled = %s where tag = any(%s)', (enabled, tags))
            if result.rowcount != len(tags):
                raise ValueError('The shared proxy list changed. Refresh and try again.')

    def update_proxy(self, tag, url):
        with self.connect() as connection:
            result = connection.execute('update spain_monitor.proxies set url = %s where tag = %s', (url, tag))
            if result.rowcount != 1:
                raise ValueError('The selected proxy is no longer available.')

    def claim(self, job_key, interval, gap, *, tag=None):
        token = uuid4()
        with self.connect() as connection:
            if tag is not None:
                row = connection.execute(
                    'select url from spain_monitor.proxies where tag = %s and enabled for share', (tag,)
                ).fetchone()
                if not row or proxy_job_key(row[0]) != job_key:
                    return None, 30000
            retry_ms, = connection.execute(
                'select spain_monitor.claim(%s, %s, %s, %s)', (job_key, token, interval, gap)
            ).fetchone()
        return (None, retry_ms) if retry_ms else (token, 0)

    def finish(self, token, pause_seconds):
        with self.connect() as connection:
            connection.execute('select spain_monitor.finish(%s, %s)', (token, pause_seconds))

    @staticmethod
    def _slot_pause(connection):
        row = connection.execute(
            "select claim_id from spain_monitor.pool where id and lease_until = 'infinity'"
        ).fetchone()
        return str(row[0]) if row else None

    def slot_pause(self):
        with self.connect() as connection:
            return self._slot_pause(connection)

    def pause_for_slot(self, pause_id):
        # A distinct ID prevents a delayed finish() from releasing the pause.
        # The existing claim function gates all clients on this same row.
        with self.connect() as connection:
            row = connection.execute(
                "update spain_monitor.pool set lease_until = 'infinity', claim_id = %s "
                "where id and lease_until <> 'infinity' returning claim_id", (pause_id,)
            ).fetchone()
            if row:
                return str(row[0])
            existing = self._slot_pause(connection)
            if not existing:
                raise OSError('Shared pause could not be verified.')
            return existing

    def release_slot_pause(self, pause_id):
        with self.connect() as connection:
            result = connection.execute(
                "update spain_monitor.pool set claim_id = null, lease_until = '-infinity' "
                "where id and lease_until = 'infinity' and claim_id = %s", (pause_id,)
            )
            return result.rowcount == 1

    def read_preferences(self):
        with self.connect() as connection:
            row = connection.execute('select value from spain_monitor.preferences where id').fetchone()
        return row[0] if row else None

    def write_preferences(self, preferences):
        from psycopg.types.json import Jsonb

        with self.connect() as connection:
            connection.execute(
                'insert into spain_monitor.preferences (id, value) values (true, %s) '
                'on conflict (id) do update set value = excluded.value', (Jsonb(preferences),)
            )
