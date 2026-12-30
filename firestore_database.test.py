import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import firestore_database
from firestore_database import FirestoreDatabase, FirestoreStore
from sqlite_database import SQLiteDatabase, proxy_job_key


class FakeSnapshot:
    def __init__(self, data):
        self.data = data
        self.exists = data is not None

    def to_dict(self):
        return copy.deepcopy(self.data)


class FakeTransaction:
    def __init__(self, client):
        self.client = client
        self.writes = []

    def set(self, document, data):
        self.writes.append((document.name, copy.deepcopy(data)))


class FakeDocument:
    def __init__(self, client, name):
        self.client = client
        self.name = name

    def get(self, transaction=None):
        return FakeSnapshot(self.client.docs.get(self.name))

    def set(self, data):
        self.client.docs[self.name] = copy.deepcopy(data)


class FakeCollection:
    def __init__(self, client, name):
        self.client = client
        self.name = name

    def document(self, name):
        return FakeDocument(self.client, name)


class FakeClient:
    def __init__(self, docs=None):
        self.docs = copy.deepcopy(docs or {})

    def collection(self, name):
        return FakeCollection(self, name)

    def transaction(self):
        transaction = FakeTransaction(self)

        class Active(FakeTransaction):
            pass

        active = Active(self)
        client = self

        def commit():
            for name, data in active.writes:
                client.docs[name] = copy.deepcopy(data)

        object.__setattr__(active, 'commit_writes', commit)
        return active


def transactional(function):
    def run(transaction):
        result = function(transaction)
        if hasattr(transaction, 'writes') and getattr(transaction, '_committed', False) is False:
            for name, data in transaction.writes:
                transaction.client.docs[name] = copy.deepcopy(data)
            transaction._committed = True
        return result
    return run


class FirestoreDatabaseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'monitor.sqlite3'
        self.local = SQLiteDatabase(self.path)
        roster = [
            {'nie': 'X1234567L', 'name': 'TEST CLIENT', 'nationality': 'NEPAL',
             'birth_year': '1990', 'phone': '600000000', 'email': 'test@example.com', 'enabled': True},
            {'nie': 'Y7654321M', 'name': 'OTHER CLIENT', 'nationality': 'NEPAL',
             'birth_year': '1991', 'phone': '600000001', 'email': 'other@example.com', 'enabled': True},
        ]
        with self.local.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute('insert into applicants (id, roster, next_client) values (1, ?, 0)',
                               (json.dumps(roster),))
            connection.execute('COMMIT')
        proxy = 'http://user:pass@proxy.example:10008'
        self.local.add_proxies([('proxy.example:10008', proxy, True)])
        self.preferences = {'city': 'either', 'dateFrom': '', 'dateTo': '',
                            'timeFrom': '', 'timeTo': '', 'offices': ''}
        self.local.write_preferences(self.preferences)
        self.store = FirestoreStore(credentials_path=Path(self.temp.name) / 'missing.json', cache_seconds=0)
        client = FakeClient()
        self.store._client = None
        self.client = client
        self.store.__dict__['_client'] = client
        self.db = FirestoreDatabase(self.local, self.store)
        self.patches = [
            patch.object(firestore_database, '_transactional', transactional),
            patch.object(FirestoreStore, 'client', lambda store: client),
        ]
        for item in self.patches:
            item.start()
        self.addCleanup(lambda: [item.stop() for item in self.patches])

    def tearDown(self):
        self.temp.cleanup()

    def test_seed_from_local_fills_missing_documents_and_keeps_existing(self):
        self.db.seed_from_local()
        self.assertEqual(self.db.read_proxies(), self.local.read_proxies())
        self.assertEqual(self.db.read_applicants(), self.local.read_applicants())
        self.assertEqual(self.db.read_preferences(), self.preferences)
        self.db.write_preferences({**self.preferences, 'city': 'Madrid'})
        self.client.docs['proxies'] = {'entries': []}
        self.db.seed_from_local()
        self.assertEqual(self.db.read_proxies(), [])
        self.assertEqual(self.db.read_preferences()['city'], 'Madrid')

    def test_proxies_crud_preserves_order_enabled_and_validation(self):
        self.db.seed_from_local()
        self.db.change_proxies(['proxy.example:10008'], enabled=False)
        self.assertEqual(self.db.read_proxies(), [('proxy.example:10008', 'http://user:pass@proxy.example:10008', False)])
        with self.assertRaises(ValueError):
            self.db.change_proxies(['missing:1'], enabled=True)
        with self.assertRaises(ValueError):
            self.db.add_proxies([('proxy.example:10008', 'http://u:p@proxy.example:10008', True)])
        self.db.update_proxy('proxy.example:10008', 'http://user:new@proxy.example:10008')
        self.assertEqual(self.db.read_proxies()[0][1], 'http://user:new@proxy.example:10008')
        self.db.add_proxies([('proxy.example:10009', 'http://user:pass@proxy.example:10009', True)])
        self.assertEqual([row[0] for row in self.db.read_proxies()], ['proxy.example:10008', 'proxy.example:10009'])
        self.db.change_proxies(['proxy.example:10009'])
        self.assertEqual([row[0] for row in self.db.read_proxies()], ['proxy.example:10008'])
        with self.assertRaises(ValueError):
            self.db.change_proxies(['proxy.example:10008'])
            self.db.monitor_proxies()

    def test_next_form_rotates_clients_atomically_and_skips_write_for_single_client(self):
        from client_roster import ClientRoster
        self.db.seed_from_local()
        roster = ClientRoster(Path(self.temp.name) / 'applicants.json', self.db)
        first, rotating = roster.next_form()
        self.assertEqual((first['nie'], rotating), ('X1234567L', True))
        self.assertEqual(self.client.docs['applicants']['next_client'], 1)
        second, rotating = roster.next_form()
        self.assertEqual((second['nie'], rotating), ('Y7654321M', True))
        self.assertEqual(self.client.docs['applicants']['next_client'], 2)
        third, rotating = roster.next_form()
        self.assertEqual(third['nie'], 'X1234567L')
        single = [dict(self.db.read_applicants()[0], enabled=False), self.db.read_applicants()[1]]
        self.client.docs['applicants'] = {'roster': single, 'next_client': 0}
        writes = len(self.client.transaction().writes)
        self.assertEqual(roster.next_form()[0]['nie'], 'Y7654321M')
        self.assertEqual(self.client.docs['applicants']['next_client'], 0)

    def test_client_update_persists_and_detects_concurrent_change(self):
        from client_roster import ClientRoster
        self.db.seed_from_local()
        roster = ClientRoster(Path(self.temp.name) / 'applicants.json', self.db)
        view = roster.view()
        client = dict(view['clients'][0], name='UPDATED CLIENT')
        result = roster.update({'revision': view['revision'], 'original': 'X1234567L', 'client': client})
        self.assertEqual(result['clients'][0]['name'], 'UPDATED CLIENT')
        self.assertEqual(self.client.docs['applicants']['roster'][0]['name'], 'UPDATED CLIENT')
        # A different writer changes the roster before this update is saved.
        changed = copy.deepcopy(self.client.docs['applicants']['roster'])
        changed[0]['name'] = 'REMOTE CHANGE'
        self.client.docs['applicants'] = {'roster': changed, 'next_client': 0}
        with self.assertRaises(ValueError):
            roster.update({'revision': result['revision'], 'original': 'X1234567L', 'client': client})
        with self.assertRaises(ValueError):
            with self.db.client_transaction() as state:
                state['index'] = 5
                self.client.docs['applicants']['next_client'] = 9

    def test_preferences_and_consuming_preparation_once(self):
        from booking_preferences import prepare_once, take_preparation
        from client_roster import enabled_clients
        self.db.seed_from_local()
        roster = copy.deepcopy(self.client.docs['applicants']['roster'])
        roster[1]['enabled'] = False
        self.client.docs['applicants']['roster'] = roster
        prepare_once(self.db, self.preferences, {'phone': '600000000', 'email': 'test@example.com'})
        self.assertIn('preparation', self.client.docs['preferences']['value'])
        applicant = enabled_clients(self.db.read_applicants())[0]
        plan = take_preparation(self.db, applicant, 'Barcelona')
        self.assertEqual(plan['phone'], '600000000')
        self.assertNotIn('preparation', self.client.docs['preferences']['value'])
        self.assertIsNone(take_preparation(self.db, applicant, 'Barcelona'))

    def test_local_runner_state_delegates_to_sqlite(self):
        self.db.seed_from_local()
        key = proxy_job_key('http://user:pass@proxy.example:10008')
        with patch('sqlite_database.time.time', return_value=1000):
            token, retry = self.db.claim(key, 30, 20, tag='proxy.example:10008')
        self.assertIsNotNone(token)
        self.assertEqual(retry, 0)
        self.assertEqual(self.db.pause_for_slot('pause-1'), 'pause-1')
        self.assertEqual(self.db.dashboard_pool()[1], 'pause-1')
        self.assertTrue(self.db.release_slot_pause('pause-1'))
        self.db.finish(token, 0)

    def test_claim_validates_the_endpoint_against_firestore_not_the_local_table(self):
        self.db.seed_from_local()
        self.db.add_proxies([('floppy#new', 'http://user-session-a:pw@geo.example:10080', True)])
        key = proxy_job_key('http://user-session-a:pw@geo.example:10080')
        with patch('sqlite_database.time.time', return_value=1000):
            denied, retry = self.db.claim(proxy_job_key('http://other:pw@geo.example:10081'), 30, 20,
                                          tag='floppy#new')
            self.assertIsNone(denied)
            self.assertEqual(retry, 30000)
            denied, _ = self.db.claim(key, 30, 20, tag='missing#tag')
            self.assertIsNone(denied)
            self.db.change_proxies(['floppy#new'], enabled=False)
            denied, _ = self.db.claim(key, 30, 20, tag='floppy#new')
            self.assertIsNone(denied)
            self.db.change_proxies(['floppy#new'], enabled=True)
            token, retry = self.db.claim(key, 30, 20, tag='floppy#new')
        self.assertIsNotNone(token)
        self.assertEqual(retry, 0)
        self.db.finish(token, 0)


if __name__ == '__main__':
    unittest.main()
