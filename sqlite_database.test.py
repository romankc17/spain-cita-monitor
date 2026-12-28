import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from client_roster import ClientRoster, enabled_clients
from sqlite_database import open_database
from sqlite_database import SQLiteDatabase, proxy_job_key


class SQLiteDatabaseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'monitor.sqlite3'
        self.db = SQLiteDatabase(self.path)
        roster = [{'nie': 'X1234567L', 'name': 'TEST CLIENT', 'nationality': 'NEPAL',
                   'birth_year': '1990', 'phone': '600000000', 'email': 'test@example.com',
                   'enabled': True}]
        with self.db.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute('insert into applicants (id, roster, next_client) values (1, ?, 0)',
                               (json.dumps(roster),))
            connection.execute('COMMIT')

    def tearDown(self):
        self.temp.cleanup()

    def test_claim_and_finish_preserve_per_job_and_pool_gaps(self):
        proxy = 'http://user:pass@proxy.example:10008'
        self.db.add_proxies([('proxy.example:10008', proxy, True)])
        key = proxy_job_key(proxy)
        with patch('sqlite_database.time.time', return_value=1000):
            token, retry = self.db.claim(key, 30, 20, tag='proxy.example:10008')
        self.assertIsNotNone(token)
        self.assertEqual(retry, 0)
        with patch('sqlite_database.time.time', return_value=1001):
            denied, retry = self.db.claim(key, 30, 20, tag='proxy.example:10008')
        self.assertIsNone(denied)
        self.assertEqual(retry, 29000)
        with patch('sqlite_database.time.time', return_value=1030):
            self.db.finish(token, 0)
            token2, retry = self.db.claim(key, 30, 20, tag='proxy.example:10008')
            self.assertIsNotNone(token2)
            self.assertEqual(retry, 0)
            self.db.finish(token2, 10)
        with patch('sqlite_database.time.time', return_value=1035):
            denied, retry = self.db.claim(key, 30, 20, tag='proxy.example:10008')
        self.assertIsNone(denied)
        self.assertEqual(retry, 25000)

    def test_slot_pause_blocks_claims_until_released(self):
        proxy = 'http://user:pass@proxy.example:10008'
        self.db.add_proxies([('proxy.example:10008', proxy, True)])
        self.assertEqual(self.db.pause_for_slot('pause-1'), 'pause-1')
        self.assertEqual(self.db.slot_pause(), 'pause-1')
        self.assertEqual(self.db.pause_for_slot('pause-2'), 'pause-1')
        self.assertIsNone(self.db.claim(proxy_job_key(proxy), 30, 20, tag='proxy.example:10008')[0])
        self.assertTrue(self.db.release_slot_pause('pause-1'))
        self.assertIsNone(self.db.slot_pause())
        self.assertTrue(self.db.release_slot_pause('pause-1') is False)

    def test_clear_stale_lease_releases_abandoned_claim_but_keeps_slot_pause(self):
        proxy = 'http://user:pass@proxy.example:10008'
        self.db.add_proxies([('proxy.example:10008', proxy, True)])
        key = proxy_job_key(proxy)
        with patch('sqlite_database.time.time', return_value=1000):
            token, _ = self.db.claim(key, 30, 20, tag='proxy.example:10008')
            self.assertIsNotNone(token)
            blocked, retry = self.db.claim(key, 30, 20, tag='proxy.example:10008')
        self.assertIsNone(blocked)
        self.assertGreater(retry, 0)
        self.db.clear_stale_lease()
        with patch('sqlite_database.time.time', return_value=1031):
            fresh, _ = self.db.claim(key, 30, 20, tag='proxy.example:10008')
        self.assertIsNotNone(fresh)
        self.db.pause_for_slot('pause-1')
        self.db.clear_stale_lease()
        self.assertEqual(self.db.slot_pause(), 'pause-1')

    def test_client_roster_update_and_rotation_persist(self):
        roster = ClientRoster(Path(self.temp.name) / 'applicants.json', self.db)
        view = roster.view()
        self.assertTrue(view['shared'])
        client = dict(view['clients'][0], name='UPDATED CLIENT')
        result = roster.update({'revision': view['revision'], 'original': 'X1234567L', 'client': client})
        self.assertEqual(result['clients'][0]['name'], 'UPDATED CLIENT')
        self.assertEqual(enabled_clients(self.db.read_applicants())[0]['name'], 'UPDATED CLIENT')
        with self.db.client_transaction() as state:
            state['index'] = 1
        with self.db.client_transaction() as state:
            self.assertEqual(state['index'], 1)

    def test_preferences_are_saved_and_preparation_consumed_once(self):
        preferences = {'city': 'either', 'dateFrom': '', 'dateTo': '',
                       'timeFrom': '', 'timeTo': '', 'offices': ''}
        self.db.write_preferences(preferences)
        self.assertEqual(self.db.read_preferences(), preferences)
        from booking_preferences import prepare_once, take_preparation
        prepare_once(self.db, preferences, {'phone': '600000000', 'email': 'test@example.com'})
        applicant = enabled_clients(self.db.read_applicants())[0]
        self.assertEqual(take_preparation(self.db, applicant, 'Barcelona'),
                         {'city': 'either', 'offices': '', 'phone': '600000000', 'email': 'test@example.com'})
        self.assertIsNone(take_preparation(self.db, applicant, 'Barcelona'))
        prepare_once(self.db, preferences, {})
        self.assertEqual(take_preparation(self.db, applicant, 'Barcelona'),
                         {'city': 'either', 'offices': '', 'phone': '600000000', 'email': 'test@example.com'})

    def test_client_booking_contact_validation_and_preparation(self):
        from booking_preferences import prepare_once
        from client_roster import validate_client
        base = {'nie': 'X1234567L', 'name': 'Test Client', 'nationality': 'Nepal',
                'birth_year': '1990', 'phone': '+34 612-345-678', 'email': ' Client@Example.com ',
                'enabled': True}
        person = validate_client(base)
        self.assertEqual(person['phone'], '612345678')
        self.assertEqual(person['email'], 'Client@Example.com')
        for changes in ({'phone': '123456789'}, {'email': 'not-an-email'}, {'phone': ''}):
            with self.assertRaises(ValueError):
                validate_client({**base, **changes})
        with self.db.connect() as connection:
            connection.execute('update applicants set roster = ? where id = 1',
                               (json.dumps([person]),))
        preferences = {'city': 'either', 'dateFrom': '', 'dateTo': '',
                       'timeFrom': '', 'timeTo': '', 'offices': ''}
        prepare_once(self.db, preferences)
        applicant = enabled_clients(self.db.read_applicants())[0]
        self.assertEqual(self.db.take_preparation(applicant, 'Barcelona')['phone'], '612345678')
        with self.db.connect() as connection:
            connection.execute('update applicants set roster = ? where id = 1',
                               (json.dumps([{'nie': 'X1234567L', 'name': 'TEST CLIENT', 'nationality': 'NEPAL',
                                             'birth_year': '1990', 'enabled': True}]),))
        with self.assertRaisesRegex(ValueError, 'Clients page'):
            prepare_once(self.db, preferences)

    def test_proxy_mutations_keep_order_and_counts(self):
        proxies = [('proxy.example:10008', 'http://user:pass@proxy.example:10008', True),
                   ('proxy.example:10009', 'http://user:pass@proxy.example:10009', False)]
        self.db.add_proxies(proxies)
        self.assertEqual(self.db.read_proxies(), proxies)
        self.db.change_proxies(['proxy.example:10009'], enabled=True)
        self.assertEqual(self.db.read_proxies()[1][2], True)
        self.db.change_proxies(['proxy.example:10009'])
        self.assertEqual([tag for tag, _, _ in self.db.read_proxies()], ['proxy.example:10008'])

    def test_open_database_uses_configured_sqlite_path(self):
        with patch.dict('os.environ', {'SPAIN_SQLITE_PATH': str(self.path)}):
            database = open_database()
        self.assertEqual(database.path, self.path)
        database.check()


if __name__ == '__main__':
    unittest.main()
