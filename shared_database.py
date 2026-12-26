"""Postgres storage for the shared monitor scheduler and booking preferences."""

import hashlib
import os
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from monitor_settings import SESSION_PROXY_HOSTS, read_monitor_config

CONFIG = Path(__file__).resolve().with_name('.spain-database-url')


def proxy_job_key(proxy):
    parsed = urlsplit(proxy)
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    session = unquote(parsed.username or '') if parsed.hostname in SESSION_PROXY_HOSTS else ''
    return hashlib.sha256(f'{parsed.hostname}:{port}/{session}'.encode()).hexdigest()


class SharedDatabase:
    def __init__(self, connection_string):
        try:
            import psycopg
        except ImportError:
            raise OSError('Install requirements.txt to use the shared database') from None
        self.driver = psycopg
        self.connection_string = connection_string

    @classmethod
    def configured(cls):
        connection_string = os.environ.get('SPAIN_DATABASE_URL')
        if connection_string is None:
            connection_string = read_monitor_config().get('database_url')
        if connection_string is None:
            try:
                connection_string = CONFIG.read_text().strip()
            except FileNotFoundError:
                return None
        if not connection_string:
            raise OSError('The shared database connection string is empty')
        return cls(connection_string)

    @contextmanager
    def connect(self):
        try:
            settings = self.driver.conninfo.conninfo_to_dict(self.connection_string)
            sslmode = settings.get('sslmode')
            if sslmode not in {'verify-ca', 'verify-full'}:
                sslmode = 'require'
            root_cert = settings.get('sslrootcert')
            if root_cert and root_cert != 'system':
                root_cert = str(CONFIG.parent / root_cert)
            with self.driver.connect(self.connection_string, connect_timeout=5, sslmode=sslmode,
                                     sslrootcert=root_cert,
                                     prepare_threshold=None) as connection:
                connection.execute('set local statement_timeout = 1200')
                yield connection
        except self.driver.Error:
            raise OSError('Shared database unavailable. Check the connection and migration.') from None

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

    def read_applicants(self):
        with self.connect() as connection:
            row = connection.execute('select roster from spain_monitor.applicants where id').fetchone()
        if not row:
            raise ValueError('The shared applicant roster is empty.')
        return row[0]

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
