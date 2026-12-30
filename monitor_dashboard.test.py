import json
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from monitor_dashboard import category_catalog, MonitorControl, MonitorUnavailable, configured_proxies, describe_event, make_server, proxy_history, proxy_id, read_proxy_categories, request_path, snapshot
from monitor_alerts import alert_status, check_alerts
from proxy_monitor import Controller
from monitor_settings import browser_request_path, countdown_not_before, disabled_marker, quarantine_reset_path, read_quarantine_reset, set_proxies_disabled, set_proxy_disabled


class DashboardTest(unittest.TestCase):
    def test_only_possible_slots_trigger_automatic_email(self):
        sender = Mock()
        for kind in ('attention', 'checking', 'stopped', 'no_slots', 'clave_only'):
            (self.root / 'status.json').write_text(json.dumps({'first': {'kind': kind, 'checks': 1}}))
            check_alerts(self.root, time.time(), sender)
        sender.assert_not_called()

    def test_persisted_slot_email_retries_without_exposing_raw_office_values(self):
        tag = 'isp.decodo.com:10004'
        evidence = {'stage': 'dates_available', 'dates': ['2026-12-07'], 'times': [],
                    'offices': ['PRIVATE'], 'dashboardAlerts': True, 'observedAt': 1796126400}
        (self.root / 'status.json').write_text(json.dumps({tag: {'province': 'Madrid', 'kind': 'possible_slots',
                                                                 'bookingEvidence': evidence}}))
        sender = Mock(side_effect=[False, True])
        now = time.time()
        check_alerts(self.root, now, sender)
        check_alerts(self.root, now + 10, sender)
        self.assertEqual(sender.call_count, 1)
        self.assertEqual(alert_status(self.root / 'slot-alert.json')['state'], 'queued')
        check_alerts(self.root, now + 16, sender)
        check_alerts(self.root, now + 60, sender)
        self.assertEqual(sender.call_count, 2)
        self.assertIn('2026-12-07', sender.call_args.args[0])
        self.assertNotIn('PRIVATE', sender.call_args.args[0])
        self.assertEqual(alert_status(self.root / 'slot-alert.json')['state'], 'sent')

    def test_cached_log_refreshes_after_append_and_does_not_share_mutable_rows(self):
        from monitor_dashboard import read_events
        path = self.root / 'monitor.log'
        line = '2026-11-09 18:00:00,000 [isp.decodo.com:10004] Check start granted; province=Madrid\n'
        path.write_text(line)
        read_events(path)[0]['title'] = 'changed'
        self.assertEqual(read_events(path)[0]['title'], 'Check started')
        with path.open('a') as log:
            log.write(line.replace('18:00', '18:01'))
        self.assertEqual(len(read_events(path)), 2)
        self.assertEqual(read_events(path, limit=1)[0]['time'], read_events(path)[0]['time'])

    def test_check_activity_distinguishes_starts_from_successful_results(self):
        (self.root / 'monitor.log').write_text(
            '2026-11-09 18:00:00,000 [isp.decodo.com:10004] Check start granted; minimum pool gap=30s; province=Madrid\n'
            '2026-11-09 18:20:00,000 [isp.decodo.com:10004] Check start granted; minimum pool gap=30s; province=Madrid\n'
            '2026-11-09 18:20:00,100 [isp.decodo.com:10004] Checking slots with a direct availability request.; completed checks=0\n'
            '2026-11-09 18:20:01,000 [isp.decodo.com:10004] No appointments available.; completed checks=1\n'
            '2026-11-09 18:20:30,000 [isp.decodo.com:10005] Check start granted; minimum pool gap=30s; province=Barcelona\n'
            '2026-11-09 18:20:31,000 [isp.decodo.com:10005] Monitoring paused: ICP rejected the direct availability request.; completed checks=0\n')
        now = datetime(2026, 11, 9, 18, 21).timestamp()
        with patch('monitor_dashboard.time.time', return_value=now):
            activity = snapshot(self.root, self.health)['checkActivity']
        self.assertEqual(activity['latestStartGapSeconds'], 30)
        self.assertEqual((activity['startsLast15Minutes'], activity['resultsLast15Minutes']), (2, 1))
        self.assertIn('18:20:30', activity['lastStartedAt'])
        self.assertIn('18:20:01', activity['lastResultAt'])

    def test_empty_history_does_not_claim_any_check_activity(self):
        self.assertEqual(snapshot(self.root, self.health)['checkActivity'], {
            'lastStartedAt': None, 'lastResultAt': None, 'latestStartGapSeconds': None,
            'startsLast15Minutes': 0, 'resultsLast15Minutes': 0})

    def test_check_activity_uses_saved_timestamps_when_the_log_is_older(self):
        tag = 'isp.decodo.com:10004'
        old = '2026-11-24 18:20:00,000'
        (self.root / 'monitor.log').write_text(
            f'{old} [{tag}] Check start granted; province=Madrid\n'
            f'{old} [{tag}] Checking slots with a direct availability request.; completed checks=0\n'
            f'{old} [{tag}] No appointments available.; completed checks=1\n')
        started = datetime(2026, 12, 15, 13, 39).astimezone()
        completed = datetime(2026, 12, 15, 13, 39, 23).astimezone()
        (self.root / 'status.json').write_text(json.dumps({tag: {
            'lastAttemptAt': int(started.timestamp() * 1000), 'lastCheck': int(completed.timestamp() * 1000),
            'checks': 2, 'kind': 'no_slots', 'message': 'No appointments available.',
            'province': 'Madrid', 'assignedProvince': 'Madrid',
        }}))
        with patch('monitor_dashboard.time.time', return_value=completed.timestamp() + 10):
            state = snapshot(self.root, self.health)
        activity = state['checkActivity']
        self.assertEqual(activity['lastStartedAt'], started.isoformat())
        self.assertEqual(activity['lastResultAt'], completed.isoformat())
        self.assertEqual((activity['startsLast15Minutes'], activity['resultsLast15Minutes']), (1, 1))
        self.assertEqual(state['proxies'][0]['lastAvailability'], state['successfulChecks'][0])
        self.assertEqual(state['successfulChecks'][0]['title'], 'No appointments available')

    def test_saved_timestamps_for_logged_checks_do_not_duplicate_events(self):
        tag = 'isp.decodo.com:10004'
        (self.root / 'monitor.log').write_text(
            f'2026-12-15 13:39:00,000 [{tag}] Check start granted; province=Madrid\n'
            f'2026-12-15 13:39:01,000 [{tag}] Checking slots with a direct availability request.; completed checks=0\n'
            f'2026-12-15 13:39:02,000 [{tag}] No appointments available.; province=Madrid; completed checks=1\n')
        (self.root / 'status.json').write_text(json.dumps({tag: {
            'lastAttemptAt': int(datetime(2026, 12, 15, 13, 39, 0, 100000).timestamp() * 1000),
            'lastCheck': int(datetime(2026, 12, 15, 13, 39, 2, 100000).timestamp() * 1000), 'checks': 1,
        }}))
        state = snapshot(self.root, self.health)
        self.assertEqual([event['kind'] for event in state['events']], ['result', 'step', 'start'])
        self.assertEqual(len(state['successfulChecks']), 1)

    def test_setup_failure_is_reported_once_with_its_city_and_no_result(self):
        message = 'Monitoring paused: local direct-check setup failed. Session ownership mismatch.'
        (self.root / 'monitor.log').write_text(
            f'2026-12-16 17:45:10,698 [geo.g-w.info:10080#1234567890] {message}; province=Madrid; completed checks=0\n'
            f'2026-12-16 17:45:10,699 [geo.g-w.info:10080#1234567890] {message}; retry in 300 seconds\n')
        state = snapshot(self.root, self.health)
        self.assertEqual(state['successfulChecks'], [])
        event, = state['events']
        self.assertEqual((event['kind'], event['title'], event['province'], event['proxy']),
                         ('error', 'Local check setup failed', 'Madrid', 'FD-10080-1234567890'))
        self.assertIn('ownership mismatch', event['detail'])

    def test_direct_check_timeout_shows_recovery_instead_of_a_live_check(self):
        self.assertEqual(describe_event('Direct availability check timed out; recovery scheduled'),
                         ('error', 'Availability check timed out', 'Recovery scheduled with cooldown preserved'))

    def test_adaptive_quarantine_events_show_the_recorded_duration(self):
        self.assertEqual(describe_event('Proxy quarantined for 360 minutes after repeated failed checks'),
                         ('error', 'Proxy quarantined', 'Skipped for 360 minutes after repeated failed checks'))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.health = {'generatedAt': time.time(), 'running': True, 'province': 'Madrid', 'intervalSeconds': 300,
                       'minimumPoolGapSeconds': 30, 'proxies': {'isp.decodo.com:10004': {'mode': 'cooldown',
                       'checks': 0, 'retryAt': (time.time()+1500)*1000, 'lastResultOrError': 'SECRET APPLICANT'}}}
        self.save_health()
        self.control = MonitorControl(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def save_health(self):
        (self.root/'health.json').write_text(json.dumps(self.health))

    def test_snapshot_does_not_publish_arbitrary_log_or_health_text(self):
        (self.root/'monitor.log').write_text('2026-11-09 18:20:00,000 [isp.decodo.com:10004] SECRET APPLICANT\n2026-11-09 18:20:01,000 [isp.decodo.com:10004] CONNECT rejected with HTTP 503; target=other\n')
        result = snapshot(self.root)
        self.assertNotIn('SECRET', json.dumps(result))
        self.assertEqual(result['events'][0]['detail'], 'Other browser traffic')

    def test_live_page_is_distinct_from_the_next_expected_page(self):
        self.health['proxies']['isp.decodo.com:10004'].update(mode='checking', phase='information',
            lastResultOrError='Checking through the official procedure form.')
        self.save_health()
        row = snapshot(self.root)['proxies'][0]
        self.assertEqual(row['confirmedPhase'], 'procedure')
        self.assertEqual(row['phase'], 'information')

    def test_previous_page_is_not_presented_as_live_after_the_check_ends(self):
        self.health['proxies']['isp.decodo.com:10004'].update(mode='cooldown', phase=None,
            lastResultOrError='Checking through the official procedure form.')
        self.save_health()
        self.assertIsNone(snapshot(self.root)['proxies'][0]['confirmedPhase'])

    def test_preparation_progress_preserves_the_confirmed_page_and_waiting_deadline(self):
        self.health['proxies']['isp.decodo.com:10004'].update(mode='checking', phase='information',
            preparingAt=1000, warmUntil=2000, lastResultOrError='Preparing through the official procedure form.')
        row = snapshot(self.root, self.health)['proxies'][0]
        self.assertEqual((row['confirmedPhase'], row['preparingAt'], row['warmUntil']), ('procedure', 1000, 2000))

    def test_prepared_slot_check_confirms_the_menu_page(self):
        self.health['proxies']['isp.decodo.com:10004'].update(mode='checking', phase='result',
            lastResultOrError='Checking slots from the prepared appointment menu.')
        self.assertEqual(snapshot(self.root, self.health)['proxies'][0]['confirmedPhase'], 'menu')

    def test_direct_api_progress_and_transport_are_exposed_without_request_data(self):
        tag = 'isp.decodo.com:10004'
        message = 'Checking slots with a direct availability request.'
        self.health['proxies'][tag].update(mode='checking', phase='result',
            lastResultOrError=message, availabilityTransport='direct_api', pendingAt=12345)
        state = snapshot(self.root, self.health)
        self.assertEqual(state['availabilityTransport'], 'direct_api')
        self.assertEqual(state['proxies'][0]['availabilityTransport'], 'direct_api')
        self.assertEqual(state['proxies'][0]['confirmedPhase'], 'menu')
        self.assertEqual(state['proxies'][0]['pendingAt'], 12345)
        self.assertEqual(describe_event(message),
                         ('step', 'Checking slots with direct API', 'One availability request; no duplicate native submission'))

    def test_unknown_transport_text_is_not_published(self):
        self.health['proxies']['isp.decodo.com:10004']['availabilityTransport'] = 'PRIVATE_TRANSPORT'
        state = snapshot(self.root, self.health)
        self.assertIsNone(state['availabilityTransport'])
        self.assertIsNone(state['proxies'][0]['availabilityTransport'])
        self.assertNotIn('PRIVATE_TRANSPORT', json.dumps(state))

    def test_preparation_and_waiting_events_do_not_count_as_successful_checks(self):
        messages = ['Preparing the official forms before the next slot check.',
                    'Preparing through the official identity form.',
                    'Appointment menu ready; waiting for the scheduled slot check.',
                    'Checking slots from the prepared appointment menu.']
        (self.root / 'monitor.log').write_text(''.join(
            f'2026-11-09 18:20:0{index},000 [isp.decodo.com:10004] {message}; completed checks=3\n'
            for index, message in enumerate(messages)))
        state = snapshot(self.root)
        self.assertEqual(len(state['events']), 4)
        self.assertEqual(state['successfulChecks'], [])

    def test_dataimpulse_spain_connection_appears_without_credentials(self):
        path = self.root / 'proxies.txt'
        path.write_text('http://PRIVATE_LOGIN__cr.es:PRIVATE_PASSWORD@gw.dataimpulse.com:10000\n')
        state = snapshot(self.root, self.health, configured_proxies(path))
        row = next(row for row in state['proxies'] if row['id'] == 'DI-10000')
        self.assertEqual(row['label'], 'DataImpulse Spain 10000')
        self.assertNotIn('PRIVATE_', json.dumps(state))

    def test_dataimpulse_identity_does_not_collide_with_decodo(self):
        self.assertNotEqual(proxy_id('gw.dataimpulse.com:10000'), proxy_id('isp.decodo.com:10000'))

    def test_dataimpulse_rotating_port_is_not_accepted_as_sticky_connection(self):
        self.assertIsNone(proxy_id('gw.dataimpulse.com:823'))

    def test_oxylabs_proxy_has_a_private_identity_and_category(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        message = self.control.add('isp.oxylabs.io:8001', 'oxylabs', True, 'TEST_USER', 'TEST_PASSWORD')
        self.assertIn('OX-8001', message)
        categories = read_proxy_categories(self.control.categories_path)
        self.assertEqual(categories, {'OX-8001': 'oxylabs'})
        state = snapshot(self.root, self.health, self.control.configured(), categories)
        row = next(row for row in state['proxies'] if row['id'] == 'OX-8001')
        self.assertEqual((row['label'], row['category'], row['loaded']), ('Oxylabs ISP 8001', 'oxylabs', False))
        self.assertNotIn('TEST_', json.dumps(state))
        self.assertNotIn('isp.oxylabs.io', json.dumps(state))
        self.assertNotEqual(proxy_id('isp.oxylabs.io:8001'), proxy_id('192.0.2.1:8001'))

    def test_floppydata_proxy_has_a_private_identity_and_residential_category(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        message = self.control.add('geo.g-w.info:10080', 'floppydata', True, 'TEST_USER', 'TEST_PASSWORD')
        self.assertIn('FD-10080', message)
        categories = read_proxy_categories(self.control.categories_path)
        self.assertEqual(categories, {'FD-10080': 'floppydata'})
        state = snapshot(self.root, self.health, self.control.configured(), categories)
        row = next(row for row in state['proxies'] if row['id'] == 'FD-10080')
        self.assertEqual((row['label'], row['category'], row['residential'], row['loaded']),
                         ('FloppyData Residential 10080', 'floppydata', True, False))
        self.assertNotIn('TEST_', json.dumps(state))
        self.assertNotIn('geo.g-w.info', json.dumps(state))

    def test_oxylabs_mobile_proxy_has_a_private_identity_and_category(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        message = self.control.add('pr.oxylabs.io:7777', 'oxylabs_mobile', True, 'customer-mobile_TEST', 'TEST_PASSWORD')
        self.assertIn('OX-7777', message)
        categories = read_proxy_categories(self.control.categories_path)
        self.assertEqual(categories, {'OX-7777': 'oxylabs_mobile'})
        state = snapshot(self.root, self.health, self.control.configured(), categories)
        row = next(row for row in state['proxies'] if row['id'] == 'OX-7777')
        self.assertEqual((row['label'], row['category'], row['residential'], row['loaded']),
                         ('Oxylabs Mobile 7777', 'oxylabs_mobile', True, False))
        self.assertNotIn('TEST_', json.dumps(state))
        self.assertNotIn('pr.oxylabs.io', json.dumps(state))

    def test_soax_proxy_has_a_private_identity_and_category(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        message = self.control.add('proxy.soax.com:1337', 'soax', True, 'TEST_USER', 'TEST_PASSWORD')
        self.assertIn('SX-1337', message)
        categories = read_proxy_categories(self.control.categories_path)
        self.assertEqual(categories, {'SX-1337': 'soax'})
        state = snapshot(self.root, self.health, self.control.configured(), categories)
        row = next(row for row in state['proxies'] if row['id'] == 'SX-1337')
        self.assertEqual((row['label'], row['category'], row['residential'], row['loaded']),
                         ('SOAX Residential / Mobile 1337', 'soax', True, False))
        self.assertNotIn('TEST_', json.dumps(state))
        self.assertNotIn('proxy.soax.com', json.dumps(state))

    def test_floppydata_sessions_share_an_endpoint_with_stable_private_aliases(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        self.control.add_many([
            {'proxy': 'geo.g-w.info:10080', 'username': 'FIRST_USER', 'password': 'FIRST_PASSWORD'},
            {'proxy': 'geo.g-w.info:10080', 'username': 'SECOND_USER', 'password': 'SECOND_PASSWORD'},
        ], 'floppydata', True)
        configured = self.control.configured()
        self.assertIn('geo.g-w.info:10080', configured)
        second_tag = next(tag for tag in configured if tag.startswith('geo.g-w.info:10080#'))
        second_id = proxy_id(second_tag)
        self.assertRegex(second_id, r'^FD-10080-[a-f0-9]{10}$')
        state = snapshot(self.root, self.health, configured, read_proxy_categories(self.control.categories_path))
        rows = [row for row in state['proxies'] if row['id'].startswith('FD-10080')]
        self.assertEqual(len(rows), 2)
        self.assertNotIn('FIRST_', json.dumps(state))
        self.assertNotIn('SECOND_', json.dumps(state))
        self.assertNotIn('geo.g-w.info', json.dumps(state))
        message = self.control.add('geo.g-w.info:10080', 'floppydata', True, 'FIRST_USER', 'OTHER_PASSWORD')
        self.assertIn('1 session ID assigned automatically', message)
        self.assertEqual(len(self.control.configured()), 3)
        self.assertRegex(self.control.proxy_path.read_text(), r'FIRST_USER-session-[a-f0-9]{16}:OTHER_PASSWORD')
        self.control.update_credentials(second_id, 'SECOND_USER', 'NEW_PASSWORD')
        self.assertIn(second_tag, self.control.configured())
        self.assertIn('SECOND_USER:NEW_PASSWORD', self.control.proxy_path.read_text())

    def test_delete_primary_shared_proxy_preserves_survivor_identity_and_settings(self):
        from cita_monitor import load_proxies, proxy_tags
        control = self.control
        control.proxy_path = self.root / 'proxies.txt'
        endpoint = 'pr.oxylabs.io:7777'
        control.add(endpoint, 'oxylabs_mobile', True, 'customer-mobile_FIRST', 'FIRST_PASS')
        control.add(endpoint, 'Backup', False, 'customer-resi_SECOND', 'SECOND_PASS')
        control.add(endpoint, 'Backup', True, 'customer-resi_THIRD', 'THIRD_PASS')
        primary, second, third = control.configured()
        request = request_path(self.root, second)
        request.parent.mkdir(exist_ok=True)
        request.write_text('{}')
        control.bulk('delete', ['OX-7777', proxy_id(third)])
        self.assertNotIn('FIRST_PASS', control.proxy_path.read_text())
        self.assertEqual(proxy_tags(load_proxies(control.proxy_path), control.proxy_path), [second])
        self.assertEqual(list(control.configured()), [second])
        self.assertEqual(control.configured()[second]['category'], 'Backup')
        self.assertTrue(disabled_marker(self.root, second).exists())
        self.assertTrue(request.exists())
        control.update_credentials(proxy_id(second), 'customer-resi_SECOND', 'UPDATED_PASS')
        control.add(endpoint, 'Backup', True, 'customer-resi_FOURTH', 'FOURTH_PASS')
        self.assertNotIn(primary, control.configured())
        self.assertIn(second, control.configured())
        control.bulk('delete', [proxy_id(tag) for tag in control.configured()])
        self.assertEqual(control.proxy_path.read_text(), '')
        control.add(endpoint, 'Backup', True, 'customer-mobile_NEW', 'NEW_PASS')
        self.assertEqual(list(control.configured()), [primary])

    def test_oxylabs_and_soax_sessions_can_share_endpoints(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        self.control.add('pr.oxylabs.io:7777', 'oxylabs_mobile', True, 'customer-mobile_FIRST', 'FIRST_PASS')
        self.control.add('pr.oxylabs.io:7777', 'oxylabs_residential', True, 'customer-resi_SECOND', 'SECOND_PASS')
        configured = self.control.configured()
        second_tag = next(tag for tag in configured if tag.startswith('pr.oxylabs.io:7777#'))
        self.assertRegex(proxy_id(second_tag), r'^OX-7777-[a-f0-9]{10}$')
        self.assertEqual(configured[second_tag]['label'], f'Oxylabs Residential 7777 · {proxy_id(second_tag)[8:]}')
        message = self.control.add('pr.oxylabs.io:7777', 'oxylabs_residential', True, 'customer-resi_SECOND', 'OTHER_PASS')
        self.assertIn('1 session ID assigned automatically', message)
        self.assertEqual(len(self.control.configured()), 3)
        self.assertIn('-sessid_oneip-', self.control.proxy_path.read_text())
        self.control.add('proxy.soax.com:1337', 'soax', True, 'country-es-FIRST', 'FIRST_PASS')
        self.control.add('proxy.soax.com:1337', 'soax', True, 'country-es-SECOND', 'SECOND_PASS')
        with self.assertRaisesRegex(ValueError, 'already configured'):
            self.control.add('proxy.soax.com:1337', 'soax', True, 'country-es-FIRST', 'FIRST_PASS')
        configured = self.control.configured()
        soax_tag = next(tag for tag in configured if tag.startswith('proxy.soax.com:1337#'))
        self.assertRegex(proxy_id(soax_tag), r'^SX-1337-[a-f0-9]{10}$')
        state = snapshot(self.root, self.health, configured, read_proxy_categories(self.control.categories_path))
        self.assertNotIn('FIRST_PASS', json.dumps(state))
        self.assertNotIn('pr.oxylabs.io', json.dumps(state))
        self.assertNotIn('proxy.soax.com', json.dumps(state))

    def test_repeated_oxylabs_rows_receive_unique_session_ids_automatically(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        endpoint = 'customer-mobile_c1952130-cc-es-city-madrid:TEST_PASS@pr.oxylabs.io:7777'
        message = self.control.import_file(endpoint + '\n' + endpoint, 'oxylabs_mobile', True, 'user_pass_host_port')
        self.assertIn('2 proxies added', message)
        self.assertIn('1 session ID assigned automatically', message)
        lines = self.control.proxy_path.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn('customer-mobile_c1952130-cc-es-city-madrid:TEST_PASS@pr.oxylabs.io:7777', lines[0])
        self.assertRegex(lines[1], r'-sessid_oneip-\d{10}-sesstime-1440:TEST_PASS@pr\.oxylabs\.io:7777')
        self.assertEqual(len(self.control.configured()), 2)

    def test_result_page_errors_show_in_activity_without_incrementing_the_check_count(self):
        (self.root / 'monitor.log').write_text(
            '2026-12-29 17:45:01,000 [isp.decodo.com:10004] Monitoring paused: ICP returned an empty document on the result page. Check the tab.; province=Madrid; completed checks=0\n'
            '2026-12-29 17:45:02,000 [isp.decodo.com:10004] Monitoring paused: Browser navigation failed on the procedure page. Error.; province=Madrid; completed checks=0\n')
        state = snapshot(self.root)
        self.assertEqual([event['resultPageError'] for event in state['events']], [False, True])
        self.assertEqual(state['completed'], 0)
        self.assertEqual(state['successfulChecks'], [])

    def test_page_load_timeout_is_an_error_not_an_availability_result(self):
        event = describe_event('Monitoring paused: ICP page did not load within 60 seconds; this proxy attempt ended.')
        self.assertEqual(event[:2], ('error', 'Page did not load'))

    def test_rejected_page_events_show_only_a_validated_support_id(self):
        message = ('Monitoring paused: ICP rejected access on the information page. '
                   'Support ID: 6677429521898476351. Check the tab.')
        self.assertEqual(describe_event(message),
                         ('error', 'Site rejected the request', 'Information page · ICP support ID 6677429521898476351'))
        direct = ('Monitoring paused: ICP rejected the direct availability request. '
                  'Support ID: 6677429521898476351. Recovery is scheduled.')
        self.assertEqual(describe_event(direct),
                         ('error', 'Site rejected the request', 'Failure cooldown applies · ICP support ID 6677429521898476351'))
        for body in ('PRIVATE_APPLICANT', '123 PRIVATE_APPLICANT', '1' * 65):
            detail = describe_event(
                f'Monitoring paused: ICP rejected access on the information page. Support ID: {body}. Check the tab.')[2]
            self.assertNotIn('PRIVATE', detail)
            self.assertEqual(detail, 'Information page')

    def test_background_browser_errors_do_not_count_as_appointment_errors(self):
        for message in ('CONNECT rejected with HTTP 503', 'Proxy connection failed during tunnel_data (TimeoutError)'):
            self.assertEqual(describe_event(message + '; target=other')[0], 'system')
            self.assertEqual(describe_event(message + '; target=icp')[0], 'error')
        for duration in ('five', '5', '30'):
            message = f'ICP rejected requests across several endpoints. New checks and preparation paused for {duration} minutes.'
            self.assertEqual(describe_event(message)[0], 'error')

    def test_add_proxy_saves_private_credentials_disabled_state_and_category(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        message = self.control.add('gw.dataimpulse.com:10001', 'dataimpulse', False, 'TEST_USER', 'TEST:PASSWORD')
        self.assertIn('DI-10001', message)
        self.assertIn('disabled', message)
        content = self.control.proxy_path.read_text()
        self.assertIn('http://TEST_USER:TEST%3APASSWORD@gw.dataimpulse.com:10001', content)
        self.assertEqual(self.control.proxy_path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(disabled_marker(self.root, 'gw.dataimpulse.com:10001').exists())
        categories = read_proxy_categories(self.control.categories_path)
        self.assertEqual(categories, {'DI-10001': 'dataimpulse'})
        state = snapshot(self.root, self.health, self.control.configured(), categories)
        row = next(row for row in state['proxies'] if row['id'] == 'DI-10001')
        self.assertEqual((row['category'], row['mode'], row['loaded']), ('dataimpulse', 'disabled', False))
        self.assertNotIn('TEST_USER', json.dumps(state))
        self.assertNotIn('TEST%3APASSWORD', json.dumps(state))
        self.assertNotIn('gw.dataimpulse.com', json.dumps(state))
        self.assertEqual(proxy_history(self.root, 'DI-10001')[0]['title'], 'Proxy added')

    def test_add_enabled_proxy_clears_a_stale_disabled_marker(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        tag = 'isp.decodo.com:10001'
        set_proxy_disabled(self.root, tag, True)
        self.control.add('isp.decodo.com:10001:user:password', 'decodo', True)
        self.assertFalse(disabled_marker(self.root, tag).exists())
        row = next(row for row in snapshot(self.root, configured=self.control.configured())['proxies'] if row['id'] == '10001')
        self.assertEqual(row['category'], 'decodo')
        self.assertFalse(row['disabled'])

    def test_decodo_keeps_different_users_on_same_port(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        endpoint = 'isp.decodo.com:10001'
        self.control.add(f'{endpoint}:first:password', 'decodo', True)
        self.control.import_file(f'{endpoint}:second:password', 'decodo', True)
        first, second = self.control.configured()
        self.assertEqual(proxy_id(first), '10001')
        self.assertRegex(proxy_id(second), r'^10001-[a-f0-9]{10}$')
        with self.assertRaisesRegex(ValueError, 'already configured'):
            self.control.import_file(f'{endpoint}:second:changed', 'decodo', True)
        self.control.bulk('delete', [proxy_id(first)])
        self.assertEqual(list(self.control.configured()), [second])

    def test_add_proxy_rejects_duplicates_and_invalid_entries_without_saving(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        self.control.proxy_path.write_text('http://user:password@isp.decodo.com:10001\n')
        original = self.control.proxy_path.read_text()
        with self.assertRaisesRegex(ValueError, 'already configured'):
            self.control.add('isp.decodo.com:10001', 'decodo', False, 'user', 'password')
        for value in ('not a proxy', 'http://example.com:8080', 'http://user@isp.decodo.com:10002',
                      'isp.decodo.com:10002', 'socks5://user:password@isp.decodo.com:10002'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.control.add(value, 'decodo', False)
        self.assertEqual(self.control.proxy_path.read_text(), original)
        self.assertFalse(self.control.categories_path.exists())

    def test_decodo_spain_import_keeps_distinct_hosts_and_users(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        self.control.add('isp.decodo.com:10001:first:password', 'decodo', True)
        content = '\n'.join(f'es.decodo.com:{port}:first:password' for port in range(10001, 10006))
        self.assertIn('5 proxies added', self.control.import_file(content, 'decodo', True))
        self.control.add('es.decodo.com:10001:second:password', 'decodo', True)
        identifiers = [proxy_id(tag) for tag in self.control.configured()]
        self.assertEqual(len(set(identifiers)), 7)
        self.assertEqual(identifiers[:6], ['10001', *[f'ES-{port}' for port in range(10001, 10006)]])
        self.assertRegex(identifiers[-1], r'^ES-10001-[a-f0-9]{10}$')
        self.control.bulk('disable', ['ES-10001'])
        self.assertTrue(disabled_marker(self.root, 'es.decodo.com:10001').exists())
        self.assertFalse(disabled_marker(self.root, 'isp.decodo.com:10001').exists())
        with self.assertRaisesRegex(ValueError, 'already configured'):
            self.control.add('es.decodo.com:10001:first:password', 'decodo', True)

    def test_import_proxy_file_accepts_export_formats_and_saves_all_entries(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        content = '\n'.join([
            'host,port,user,password',
            '46.203.153.20,8001,CSV_USER,"CSV:PASSWORD"',
            '46.203.153.21:8002:HOST_USER:HOST_PASSWORD',
            'URL_USER:URL_PASSWORD@46.203.153.22:8003',
            'http://SCHEME_USER:SCHEME_PASSWORD@46.203.153.23:8004',
        ])
        message = self.control.import_file(content, 'webshare', False)
        self.assertIn('4 proxies added', message)
        saved = self.control.proxy_path.read_text()
        self.assertIn('http://CSV_USER:CSV%3APASSWORD@46.203.153.20:8001', saved)
        self.assertIn('http://HOST_USER:HOST_PASSWORD@46.203.153.21:8002', saved)
        self.assertIn('http://URL_USER:URL_PASSWORD@46.203.153.22:8003', saved)
        self.assertIn('http://SCHEME_USER:SCHEME_PASSWORD@46.203.153.23:8004', saved)
        self.assertEqual(len(self.control.configured()), 4)
        self.assertEqual(set(read_proxy_categories(self.control.categories_path).values()), {'webshare'})
        for port in range(8001, 8005):
            self.assertTrue(disabled_marker(self.root, f'46.203.153.{19 + port - 8000}:{port}').exists())

    def test_pasted_proxy_formats_are_validated_and_saved(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        self.control.import_file('46.203.153.20:8001:USER_ONE:PASS_ONE\n46.203.153.21:8002:USER_TWO:PASS_TWO',
                                 'webshare', False, 'host_port_user_pass')
        self.control.import_file('USER_THREE:PASS_THREE@46.203.153.22:8003\nhttp://USER_FOUR:PASS_FOUR@46.203.153.23:8004',
                                 'webshare', False, 'user_pass_host_port')
        self.control.import_file('host,port,user,password\n46.203.153.24,8005,USER_FIVE,PASS_FIVE',
                                 'webshare', False, 'csv')
        self.assertEqual(len(self.control.configured()), 5)
        saved = self.control.proxy_path.read_text()
        for expected in ('USER_ONE:PASS_ONE', 'USER_TWO:PASS_TWO', 'USER_THREE:PASS_THREE',
                         'USER_FOUR:PASS_FOUR', 'USER_FIVE:PASS_FIVE'):
            self.assertIn(expected, saved)

    def test_pasted_proxy_format_mismatch_rejects_the_whole_list(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        self.control.proxy_path.write_text('http://user:password@46.203.153.20:8001\n')
        original = self.control.proxy_path.read_text()
        cases = [
            ('host_port_user_pass', 'USER:PASS@46.203.153.21:8002'),
            ('user_pass_host_port', '46.203.153.21:8002:USER:PASS'),
            ('csv', '46.203.153.21:8002:USER:PASS'),
        ]
        for input_format, content in cases:
            with self.subTest(input_format=input_format), self.assertRaises(ValueError):
                self.control.import_file(content, 'webshare', True, input_format)
            self.assertEqual(self.control.proxy_path.read_text(), original)
        with self.assertRaisesRegex(ValueError, 'supported proxy list format'):
            self.control.import_file('46.203.153.21:8002:USER:PASS', 'webshare', True, 'unknown')

    def test_import_proxy_file_rejects_incomplete_rows_without_saving(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        for content in ('46.203.153.20\n', 'ip,geo location\n46.203.153.20,Spain\n',
                        '46.203.153.20:8001:user:password\nnot a proxy\n'):
            with self.subTest(content=content), self.assertRaises(ValueError):
                self.control.import_file(content, 'webshare', True)
            self.assertFalse(self.control.proxy_path.exists())
            self.assertFalse(self.control.categories_path.exists())

    def test_import_proxy_file_rejects_all_duplicates_without_partial_changes(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        original = 'http://user:password@46.203.153.20:8001\n'
        self.control.proxy_path.write_text(original)
        for content in (
                '46.203.153.20:8001:user:password\n46.203.153.21:8002:user:password\n',
                '46.203.153.21:8002:user:password\nOTHER_USER:OTHER_PASSWORD@46.203.153.21:8002\n'):
            with self.subTest(content=content), self.assertRaises(ValueError):
                self.control.import_file(content, 'webshare', True)
            self.assertEqual(self.control.proxy_path.read_text(), original)
            self.assertFalse(self.control.categories_path.exists())

    def test_category_lifecycle_preserves_proxies_and_empty_categories(self):
        control = self.control
        control.proxy_path = self.root / 'proxies.txt'
        control.manage_category('create', None, 'Backup')
        self.assertIn('Backup', category_catalog(control.categories_path))
        for duplicate in ('backup', 'Decodo ISP', 'all'):
            with self.assertRaises(ValueError):
                control.manage_category('create', None, duplicate)
        control.add('isp.decodo.com:10001:test:pass', 'Backup', False)
        before = control.proxy_path.read_text()
        control.manage_category('rename', 'Backup', 'East')
        self.assertEqual(read_proxy_categories(control.categories_path), {'10001': 'East'})
        control.manage_category('delete', 'East', None)
        self.assertNotIn('East', category_catalog(control.categories_path))
        self.assertEqual(read_proxy_categories(control.categories_path), {'10001': 'other'})
        self.assertEqual(control.proxy_path.read_text(), before)
        with self.assertRaises(ValueError):
            control.manage_category('delete', 'other', None)

    def test_delete_inferred_category_moves_existing_proxies(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        self.control.proxy_path.write_text('http://test:pass@isp.decodo.com:10003\n')
        self.control.manage_category('delete', 'decodo', None)
        self.assertNotIn('decodo', category_catalog(self.control.categories_path))
        self.assertEqual(self.control.configured()['isp.decodo.com:10003']['category'], 'other')

    def test_delete_proxies_preserves_unselected_lines_and_rejects_stale_selection(self):
        control = self.control
        control.proxy_path = self.root / 'proxies.txt'
        retained = '# keep\n\nhttp://test:pass@isp.decodo.com:10002\n'
        control.proxy_path.write_text(retained)
        for port in ('10001', '10003'):
            control.add(f'isp.decodo.com:{port}:test:pass', 'Empty pool', False)
        original = control.proxy_path.read_text()
        with self.assertRaises(ValueError):
            control.bulk('delete', ['10001', '10009'])
        self.assertEqual(control.proxy_path.read_text(), original)
        with patch('monitor_dashboard.write_proxy_categories', side_effect=OSError), self.assertRaises(OSError):
            control.bulk('delete', ['10001'])
        self.assertEqual(control.proxy_path.read_text(), original)
        self.assertTrue(disabled_marker(self.root, 'isp.decodo.com:10001').exists())
        control.bulk('delete', ['10001', '10003'])
        self.assertEqual(control.proxy_path.read_text(), retained)
        self.assertFalse(disabled_marker(self.root, 'isp.decodo.com:10001').exists())
        self.assertEqual(read_proxy_categories(control.categories_path), {})
        self.assertIn('Empty pool', category_catalog(control.categories_path))
        control.bulk('delete', ['10002'])
        self.assertEqual(control.configured(), {})

    def test_delete_protects_live_sessions_and_possible_slots(self):
        control = self.control
        control.proxy_path = self.root / 'proxies.txt'
        control.add('isp.decodo.com:10004:test:pass', 'decodo', True)
        with patch.object(control, 'owned_pid', return_value=42), self.assertRaises(ValueError):
            control.bulk('delete', ['10004'])
        self.health['possibleSlotProxy'] = 'isp.decodo.com:10004'
        self.save_health()
        with self.assertRaises(ValueError):
            control.bulk('delete', ['10004'])
        with self.assertRaises(ValueError):
            control.manage_category('delete', 'decodo', None)
        self.assertEqual(len(control.configured()), 1)

    def test_custom_proxy_categories_persist_and_work_with_bulk_changes(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        message = self.control.add('isp.decodo.com:10002', 'My Provider Pool', False, 'TEST_USER', 'TEST_PASSWORD')
        self.assertIn('My Provider Pool', message)
        self.assertEqual(read_proxy_categories(self.control.categories_path), {'10002': 'My Provider Pool'})
        state = snapshot(self.root, self.health, self.control.configured(), read_proxy_categories(self.control.categories_path))
        row = next(row for row in state['proxies'] if row['id'] == '10002')
        self.assertEqual(row['category'], 'My Provider Pool')
        self.assertIn('My Provider Pool', proxy_history(self.root, '10002')[0]['detail'])
        self.control.bulk('categorize', ['10002'], 'Another Custom Pool')
        self.assertEqual(read_proxy_categories(self.control.categories_path)['10002'], 'Another Custom Pool')
        self.assertIn('Another Custom Pool', proxy_history(self.root, '10002')[0]['detail'])
        for invalid in ('', ' leading space', 'bad!', '__new__', 'x' * 41):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.control.add('isp.decodo.com:10003', invalid, False, 'USER', 'PASS')

    def test_update_credentials_replaces_one_private_entry_and_preserves_settings(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        self.control.proxy_path.write_text('# retain this comment\nhttps://OLD_USER:OLD_PASSWORD@isp.decodo.com:10004\n')
        self.control.bulk('categorize', ['10004'], 'other')
        set_proxy_disabled(self.root, 'isp.decodo.com:10004', True)
        message = self.control.update_credentials('10004', 'NEW_USER', 'NEW:PASSWORD')
        self.assertIn('Restart the monitor', message)
        content = self.control.proxy_path.read_text()
        self.assertIn('# retain this comment', content)
        self.assertIn('https://NEW_USER:NEW%3APASSWORD@isp.decodo.com:10004', content)
        self.assertNotIn('OLD_USER', content)
        self.assertEqual(self.control.proxy_path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(disabled_marker(self.root, 'isp.decodo.com:10004').exists())
        self.assertEqual(read_proxy_categories(self.control.categories_path), {'10004': 'other'})
        event = proxy_history(self.root, '10004')[0]
        self.assertEqual(event['title'], 'Credentials updated')
        self.assertNotIn('NEW_USER', json.dumps(event))
        self.assertNotIn('NEW:PASSWORD', json.dumps(event))

    def test_update_credentials_rejects_invalid_or_ambiguous_entries_without_changes(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        original = 'http://user:password@isp.decodo.com:10004\nhttp://other:password@isp.decodo.com:10004\n'
        self.control.proxy_path.write_text(original)
        for port, username, password in [('10004', '', 'password'), ('10004', 'user', ''),
                                         ('unknown', 'user', 'password')]:
            with self.subTest(port=port), self.assertRaises(ValueError):
                self.control.update_credentials(port, username, password)
        self.assertEqual(self.control.proxy_path.read_text(), original)

    def test_bulk_categorize_updates_aliases_without_changing_enabled_state(self):
        self.control.bulk('categorize', ['10004'], 'other')
        self.assertEqual(read_proxy_categories(self.control.categories_path), {'10004': 'other'})
        row = snapshot(self.root, self.health, categories={'10004': 'other'})['proxies'][0]
        self.assertEqual(row['category'], 'other')
        self.assertFalse(row['disabled'])
        event = proxy_history(self.root, '10004')[0]
        self.assertEqual((event['title'], event['detail']), ('Category changed', 'Assigned to Other.'))
        with self.assertRaises(ValueError):
            self.control.bulk('categorize', ['10004'], 'INVALID!')

    def test_bulk_disable_and_enable_preserve_active_checks_cooldowns_and_queue(self):
        tags = ['isp.decodo.com:10004', 'isp.decodo.com:10005']
        self.health['proxies'][tags[1]] = {'mode': 'checking', 'checks': 3}
        self.save_health()
        request = request_path(self.root, tags[0]); request.parent.mkdir(); request.write_text('{}')
        with patch('monitor_dashboard.configured_proxies', return_value={}):
            self.control.bulk('disable', ['10004', '10005'])
            self.assertTrue(all(disabled_marker(self.root, tag).exists() for tag in tags))
            self.assertEqual(snapshot(self.root)['proxies'][1]['mode'], 'checking')
            self.control.bulk('enable', ['10004', '10005'])
        self.assertFalse(any(disabled_marker(self.root, tag).exists() for tag in tags))
        self.assertEqual(json.loads((self.root/'health.json').read_text()), self.health)
        self.assertTrue(request.exists())
        self.assertEqual({event['title'] for event in proxy_history(self.root, '10004')}, {'Proxy enabled', 'Proxy disabled'})

    def test_bulk_validation_happens_before_any_settings_change(self):
        with patch('monitor_dashboard.configured_proxies', return_value={}):
            for ports in ([], ['10004', 'unknown'], ['10004', '10004'], ['10004', {}], ['10004']*501):
                with self.assertRaises(ValueError):
                    self.control.bulk('disable', ports)
        self.assertFalse(disabled_marker(self.root, 'isp.decodo.com:10004').exists())

    def test_bulk_controls_preserve_possible_slot(self):
        self.health['possibleSlotProxy'] = 'isp.decodo.com:10004'
        self.save_health()
        with self.assertRaises(ValueError):
            self.control.bulk('disable', ['10004'])
        self.assertFalse(disabled_marker(self.root, 'isp.decodo.com:10004').exists())

    def test_bulk_filesystem_failure_rolls_back_earlier_changes(self):
        tags = ['first', 'second']; touch = Path.touch
        def fail_second(path, *args, **kwargs):
            if path == disabled_marker(self.root, tags[1]):
                raise OSError('Test failure')
            return touch(path, *args, **kwargs)
        with patch.object(Path, 'touch', fail_second), self.assertRaises(OSError):
            set_proxies_disabled(self.root, tags, True)
        self.assertFalse(any(disabled_marker(self.root, tag).exists() for tag in tags))

    def test_history_filters_by_proxy_and_never_exposes_arbitrary_messages(self):
        (self.root/'monitor.log').write_text(
            '2026-11-10 10:00:00,000 [isp.decodo.com:10004] Check start granted; province=Madrid\n'
            '2026-11-10 10:00:01,000 [isp.decodo.com:10005] Check start granted; province=Madrid\n'
            '2026-11-10 10:00:02,000 [isp.decodo.com:10004] PRIVATE APPLICANT\n')
        (self.root/'proxy-actions.jsonl').write_text('broken\n'+json.dumps({'proxy':'10004','action':'PRIVATE SECRET','time':'2026-11-10T10:00:00Z'})+'\n')
        history = proxy_history(self.root, '10004')
        self.assertEqual(len(history), 1)
        self.assertNotIn('PRIVATE', json.dumps(history))
        self.assertNotIn('10005', json.dumps(history))

    def test_stale_reports_do_not_claim_running(self):
        self.health['generatedAt'] = time.time()-90
        self.save_health()
        self.assertFalse(snapshot(self.root)['running'])

    def test_residential_proxy_is_visible_before_monitor_loads_it_without_exposing_credentials(self):
        config = self.root / 'proxies.txt'
        config.write_text('http://teststaticresidential:PRIVATE_PASSWORD@192.0.2.5:8000\n')
        state = snapshot(self.root, configured=configured_proxies(config))
        row = next(row for row in state['proxies'] if row['residential'])
        self.assertEqual(row['label'], 'Webshare Residential 8000')
        self.assertEqual(row['mode'], 'not_loaded')
        self.assertFalse(row['loaded'])
        self.assertEqual(state['notLoadedCount'], 1)
        for secret in ('PRIVATE_PASSWORD', 'teststaticresidential', '192.0.2.5'):
            self.assertNotIn(secret, json.dumps(state))

    def test_loaded_residential_proxy_keeps_its_result_and_is_not_duplicated(self):
        tag = '192.0.2.5:8000'
        self.health['proxies'][tag] = {'mode': 'waiting', 'checks': 7}
        config = {tag: {'label': 'Webshare Residential 8000', 'residential': True}}
        state = snapshot(self.root, self.health, config)
        rows = [row for row in state['proxies'] if row['residential']]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]['loaded'])
        self.assertEqual(rows[0]['checks'], 7)
        self.assertEqual(state['notLoadedCount'], 0)

    def test_unloaded_proxy_can_queue_for_the_restart_that_loads_it(self):
        config = {'192.0.2.5:8000': {'label': 'Webshare Residential 8000', 'residential': True}}
        row = next(row for row in snapshot(self.root, self.health, config)['proxies'] if row['residential'])
        with patch('monitor_dashboard.configured_proxies', return_value=config), patch.object(self.control, 'owned_pid', return_value=123):
            self.control.act('disable-proxy', row['id'])
            self.control.act('enable-proxy', row['id'])
            self.assertIn('next restart', self.control.act('check', row['id']))
        self.assertTrue(request_path(self.root, '192.0.2.5:8000').exists())

    def test_webshare_rows_and_events_use_a_private_alias_and_queue_the_right_proxy(self):
        webshare = '192.0.2.1:10004'
        decodo = 'isp.decodo.com:10004'
        self.health['proxies'][webshare] = self.health['proxies'][decodo].copy()
        self.save_health()
        (self.root/'monitor.log').write_text(
            f'2026-11-09 18:20:00,000 [{webshare}] Checking through the official menu form.; completed checks=0\n'
            f'2026-11-09 18:20:01,000 [{webshare}] No appointments available.; completed checks=1\n')
        result = snapshot(self.root)
        row = next(row for row in result['proxies'] if row['label'] == 'Webshare 10004')
        self.assertEqual(result['successfulChecks'][0]['proxy'], row['id'])
        self.assertNotIn('192.0.2.1', json.dumps(result))
        with patch.object(self.control, 'owned_pid', return_value=123):
            self.control.act('check', row['id'])
        self.assertTrue(request_path(self.root, webshare).is_file())
        self.assertFalse(request_path(self.root, decodo).exists())

    def test_location_control_changes_mode_without_restarting_monitor_or_shortening_cooldowns(self):
        with patch.object(self.control,'owned_pid',return_value=123), patch('monitor_dashboard.subprocess.Popen') as spawn:
            self.control.act('location',mode='alternate')
            self.assertEqual(snapshot(self.root)['locationMode'],'alternate')
            spawn.assert_not_called()
            self.assertEqual(json.loads((self.root/'health.json').read_text()),self.health)

    def test_open_disabled_proxy_runs_independently_while_monitor_is_paused(self):
        tag = 'isp.decodo.com:10004'
        self.control.binary = self.root / 'Chrome'
        self.control.binary.touch()
        self.control.runtime_arguments[-1] = str(self.control.binary)
        pause = self.root / 'dashboard-paused.json'
        pause.write_text('{}')
        set_proxy_disabled(self.root, tag, True)
        self.health['running'] = False
        self.save_health()
        with patch.object(self.control, 'owned_pid', return_value=None), \
             patch('monitor_dashboard.configured_proxies', return_value={tag: {}}), \
             patch('monitor_dashboard.subprocess.Popen') as spawn:
            self.control.act('open-proxy', '10004')
            arguments = spawn.call_args.args[0]
            self.assertEqual(arguments[0], sys.executable)
            self.assertEqual(arguments[arguments.index('--inspect-proxy') + 1], tag)
        self.assertFalse(request_path(self.root, tag).exists())
        self.assertTrue(browser_request_path(self.root, tag).exists())
        self.assertTrue(snapshot(self.root)['proxies'][0]['disabled'])
        self.assertTrue(pause.exists())
        self.assertEqual(json.loads((self.root/'health.json').read_text()), self.health)

    def test_open_active_proxy_does_not_queue_another_check(self):
        self.health['openProxySupported'] = True
        self.health['proxies']['isp.decodo.com:10004']['mode'] = 'checking'
        self.save_health()
        with patch.object(self.control, 'owned_pid', return_value=123), \
             patch('monitor_dashboard.configured_proxies', return_value={'isp.decodo.com:10004': {}}):
            self.control.act('open-proxy', '10004')
        self.assertTrue(browser_request_path(self.root, 'isp.decodo.com:10004').exists())
        self.assertFalse(request_path(self.root, 'isp.decodo.com:10004').exists())

    def test_open_proxy_requires_current_configuration(self):
        with patch('monitor_dashboard.configured_proxies', return_value={}), \
             patch('monitor_dashboard.subprocess.Popen') as spawn:
            with self.assertRaisesRegex(ValueError, 'no longer configured'):
                self.control.act('open-proxy', '10004')
            spawn.assert_not_called()

    def test_quarantine_status_exposes_deadline_and_reason_without_raw_error_text(self):
        tag = 'isp.decodo.com:10004'
        deadline = time.time() * 1000 + 1800000
        self.health['proxies'][tag].update(mode='cooldown', quarantineUntil=deadline,
                                          consecutiveCheckFailures=3, lastResultOrError='private unknown error')
        self.save_health()
        row = next(row for row in snapshot(self.root)['proxies'] if row['id'] == '10004')
        self.assertEqual(row['quarantineUntil'], deadline)
        self.assertEqual(row['consecutiveCheckFailures'], 3)
        self.assertEqual(row['message'], 'Quarantined after repeated failed checks')
        self.health['proxies'][tag]['lastResultOrError'] = 'Monitoring paused: ICP rejected access on the identity page. SECRET'
        row = snapshot(self.root, self.health)['proxies'][0]
        self.assertEqual(row['message'], 'Quarantined after repeated failed checks · Site rejected the request')

    def test_quarantine_reset_queues_a_private_persistent_request(self):
        tag = 'isp.decodo.com:10004'
        self.health['proxies'][tag].update(mode='cooldown', quarantineUntil=2000000,
                                          consecutiveCheckFailures=3, retryAt=2000000)
        self.save_health()
        with patch('monitor_dashboard.time.time', return_value=1000), \
             patch('monitor_settings.time.time', return_value=1000), patch.object(self.control, 'owned_pid', return_value=123):
            message = self.control.act('reset-quarantine', '10004')
        self.assertIn('quarantine reset requested', message)
        self.assertEqual(read_quarantine_reset(self.root, tag), 1000000)
        self.assertEqual(quarantine_reset_path(self.root, tag).stat().st_mode & 0o777, 0o600)
        self.assertEqual(proxy_history(self.root, '10004')[0]['title'], 'Quarantine reset requested')
        self.assertEqual(json.loads((self.root / 'health.json').read_text()), self.health)

    def test_quarantine_reset_rejects_active_or_unquarantined_proxies(self):
        tag = 'isp.decodo.com:10004'
        with patch('monitor_dashboard.time.time', return_value=1000), patch.object(self.control, 'owned_pid', return_value=123):
            with self.assertRaisesRegex(ValueError, 'not currently quarantined'):
                self.control.act('reset-quarantine', '10004')
            self.health['proxies'][tag].update(mode='checking', quarantineUntil=2000000)
            self.save_health()
            with self.assertRaisesRegex(ValueError, 'active check'):
                self.control.act('reset-quarantine', '10004')
        self.assertFalse(quarantine_reset_path(self.root, tag).exists())

    def test_open_waiting_proxy_reuses_pool_browser_without_spawning_manual_session(self):
        tag = 'isp.decodo.com:10004'
        self.health['openProxySupported'] = True
        self.health['proxies'][tag]['mode'] = 'waiting'
        self.save_health()
        with patch.object(self.control, 'owned_pid', return_value=123), \
             patch('monitor_dashboard.configured_proxies', return_value={tag: {}}), \
             patch('monitor_dashboard.subprocess.Popen') as spawn:
            self.control.act('open-proxy', '10004')
            spawn.assert_not_called()
        self.assertTrue(browser_request_path(self.root, tag).exists())
        self.assertFalse(request_path(self.root, tag).exists())

    def test_check_can_queue_while_paused_without_opening_a_browser(self):
        tag = 'isp.decodo.com:10004'
        self.health['running'] = False
        self.save_health()
        with patch.object(self.control, 'owned_pid', return_value=None), \
             patch('monitor_dashboard.configured_proxies', return_value={tag: {}}), \
             patch('monitor_dashboard.subprocess.Popen') as spawn:
            self.assertIn('next monitor start', self.control.act('check', '10004'))
            spawn.assert_not_called()
        self.assertTrue(request_path(self.root, tag).exists())
        self.assertFalse(browser_request_path(self.root, tag).exists())

    def test_pool_reset_clears_counts_and_proxy_cooldowns_and_preserves_site_pause(self):
        tag = 'isp.decodo.com:10004'
        self.health.update(generatedAt=1000, poolResetSupported=True, sitePauseUntil=2000000)
        self.health['proxies'][tag].update(checks=42, retryAt=1500000, quarantineUntil=1500000,
                                           consecutiveCheckFailures=4, lastCheck=900000)
        self.save_health()
        controller = Controller(self.root, prepare_ahead=True, shared_browser=True)
        controller.report(tag, {'kind': 'attention', 'checks': 42, 'lastCheck': 900000,
                                'sitePauseUntil': 2000000, 'retryAt': 1500000})
        controller.saved_statuses[tag].update(quarantineUntil=1500000, consecutiveCheckFailures=4)
        with patch('monitor_dashboard.time.time', return_value=1000), patch.object(self.control, 'owned_pid', return_value=123):
            self.control.act('reset-pool')
            self.assertEqual(snapshot(self.root)['completed'], 0)
            controller.sync_pool_reset([])
        restored = Controller(self.root, prepare_ahead=True, shared_browser=True)
        restored.upgrade_quarantines()
        restored.sync_pool_reset([])
        row = restored.saved_statuses[tag]
        self.assertEqual((row['checks'], row['quarantineUntil'], row['consecutiveCheckFailures']), (0, 0, 0))
        self.assertIsNone(row['retryAt'])
        self.assertEqual(restored.site_pause_until(), 2000000)
        self.assertEqual(row['lastCheck'], 900000)
        restored.report(tag, {**row, 'kind': 'no_slots', 'checks': 1, 'lastCheck': 2100000})
        restored.sync_pool_reset([])
        self.assertEqual(snapshot(self.root)['completed'], 1)

    def test_pool_reset_when_stopped_preserves_history_and_blocks_a_possible_slot(self):
        tag = 'isp.decodo.com:10004'
        self.health.update(running=False)
        self.health['proxies'][tag].update(checks=5, quarantineUntil=1500000)
        self.save_health()
        (self.root / 'status.json').write_text(json.dumps({tag: {'checks': 5, 'kind': 'attention',
                                                                   'quarantineUntil': 1500000}}))
        with patch.object(self.control, 'owned_pid', return_value=None):
            self.control.act('reset-pool')
            self.assertEqual(snapshot(self.root)['completed'], 0)
            self.assertEqual(Controller(self.root).saved_statuses[tag]['quarantineUntil'], 0)
            self.health['possibleSlotProxy'] = tag
            self.save_health()
            with self.assertRaises(ValueError):
                self.control.act('reset-pool')

    def test_reset_request_preserves_results_and_requests_until_monitor_applies_it(self):
        tag = 'isp.decodo.com:10004'
        self.health.update(generatedAt=1000, countdownResetSupported=2)
        self.health['proxies'][tag].update(checks=4, retryAt=1500000, nextCheckAt=1100000)
        self.save_health()
        request = request_path(self.root, tag)
        request.parent.mkdir()
        request.write_text('{"requestedAt": 999}')
        with patch('monitor_dashboard.time.time', return_value=1000), patch.object(self.control, 'owned_pid', return_value=123):
            self.control.act('reset-countdowns')
            state = snapshot(self.root)
        self.assertEqual(countdown_not_before(self.root), 1030000)
        self.assertEqual(state['proxies'][0]['retryAt'], 1500000)
        self.assertEqual(state['completed'], 4)
        self.assertTrue(request.exists())
        self.assertEqual(json.loads((self.root/'health.json').read_text()), self.health)

    def test_reset_is_enforced_after_restart_without_losing_shared_gap(self):
        self.health.update(generatedAt=1000, countdownResetSupported=2)
        self.save_health()
        with patch('monitor_dashboard.time.time', return_value=1000), patch.object(self.control, 'owned_pid', return_value=123):
            self.control.act('reset-countdowns')
        controller = Controller(self.root)
        with patch('proxy_monitor.time.time', return_value=1029):
            self.assertEqual(controller.acquire_turn('first', 300, 30), {'granted': False, 'retryAt': 1030000})
        with patch('proxy_monitor.time.time', return_value=1030):
            self.assertTrue(controller.acquire_turn('first', 300, 30)['granted'])
            self.assertEqual(controller.acquire_turn('second', 300, 30), {'granted': False, 'retryAt': 1060000})

    def test_reset_clears_waiting_cooldowns_without_releasing_active_checks(self):
        self.health.update(generatedAt=1000, countdownResetSupported=2)
        self.save_health()
        controller = Controller(self.root)
        controller.report('active', {'checks': 0, 'pendingAt': 990000, 'kind': 'checking'})
        controller.report('failed', {'checks': 0, 'retryAt': 1600000, 'kind': 'attention'})
        with patch('monitor_dashboard.time.time', return_value=1000), patch.object(self.control, 'owned_pid', return_value=123):
            self.control.act('reset-countdowns')
        sessions = [Mock(tag=tag, reset_applied_at=0) for tag in ('active', 'failed')]
        controller.sync_countdown_reset(sessions)
        with patch('proxy_monitor.time.time', return_value=1030):
            self.assertFalse(controller.acquire_turn('active', 300, 30)['granted'])
            self.assertTrue(controller.acquire_turn('failed', 300, 30)['granted'])

    def test_reset_requires_live_updated_monitor_and_preserves_possible_slot(self):
        with patch.object(self.control, 'owned_pid', return_value=123):
            with self.assertRaises(ValueError):
                self.control.act('reset-countdowns')
            self.health.update(countdownResetSupported=2, possibleSlotProxy='isp.decodo.com:10004')
            self.save_health()
            with self.assertRaises(ValueError):
                self.control.act('reset-countdowns')
        self.assertEqual(countdown_not_before(self.root), 0)

    def test_timeline_keeps_the_city_attached_to_each_completed_result(self):
        (self.root/'province.txt').write_text('Madrid')
        (self.root/'monitor.log').write_text(
            '2026-11-09 18:20:00,000 [isp.decodo.com:10004] Checking through the official menu form.; completed checks=0\n'
            '2026-11-09 18:20:01,000 [isp.decodo.com:10004] No appointments available.; completed checks=1\n'
            '2026-11-09 18:25:01,000 [isp.decodo.com:10004] No appointments available.; province=Barcelona; completed checks=2\n')
        self.health['proxies']['isp.decodo.com:10004'].update(
            mode='checking', phase='procedure', preparingAt=1000, province='Madrid')
        self.save_health()
        state = snapshot(self.root)
        self.assertEqual([event['province'] for event in state['successfulChecks']], ['Barcelona', 'Madrid'])
        self.assertEqual(state['proxies'][0]['phase'], 'procedure')
        self.assertEqual(state['proxies'][0]['lastAvailability'], state['successfulChecks'][0])

    def test_network_events_without_city_evidence_are_not_mislabeled_as_madrid(self):
        (self.root/'province.txt').write_text('Madrid')
        (self.root/'monitor.log').write_text('2026-11-09 18:20:01,000 [isp.decodo.com:10004] CONNECT rejected with HTTP 503; target=other\n')
        self.assertIsNone(snapshot(self.root)['events'][0]['province'])

    def test_success_timeline_excludes_errors_steps_restores_and_duplicate_slot_reports(self):
        messages = [
            'Starting the browser; awaiting its status.; completed checks=2',
            'No appointments available.; completed checks=2',
            'Checking through the official identity form.; completed checks=2',
            'Monitoring paused: the availability check did not finish within 240 seconds.; completed checks=2',
            'No appointments available.; completed checks=3',
            'Needs attention.; completed checks=4',
            'Possible appointment found. Open the ICP tab now; nothing has been booked.; completed checks=4',
            'Possible appointment found. Open the ICP tab now; nothing has been booked.; completed checks=4',
        ]
        (self.root/'monitor.log').write_text(''.join(
            f'2026-11-09 18:20:{index:02d},000 [isp.decodo.com:10004] {message}\n'
            for index, message in enumerate(messages)))
        results = snapshot(self.root)['successfulChecks']
        self.assertEqual([(event['kind'],event['checkNumber']) for event in results], [('slot',4),('result',3)])

    def test_success_results_remain_visible_when_recent_activity_is_noisy(self):
        initial = ('2026-11-09 18:20:00,000 [isp.decodo.com:10004] Checking through the official menu form.; completed checks=0\n'
                   '2026-11-09 18:20:01,000 [isp.decodo.com:10004] No appointments available.; completed checks=1\n')
        noise = '2026-11-09 18:20:02,000 [isp.decodo.com:10005] CONNECT rejected with HTTP 503; target=other\n'
        (self.root/'monitor.log').write_text(initial + noise * 501)
        state = snapshot(self.root)
        self.assertEqual(len(state['events']),500)
        self.assertEqual(len(state['successfulChecks']),1)

    def test_result_without_evidence_of_a_new_completed_check_is_not_in_success_timeline(self):
        (self.root/'monitor.log').write_text('2026-11-09 18:20:00,000 [isp.decodo.com:10004] No appointments available.; completed checks=8\n')
        self.assertEqual(snapshot(self.root)['successfulChecks'],[])

    def test_restored_status_is_not_displayed_as_a_new_availability_result(self):
        (self.root/'monitor.log').write_text(
            '2026-11-09 18:20:00,000 [isp.decodo.com:10004] Starting the browser; awaiting its status.; completed checks=3\n'
            '2026-11-09 18:20:01,000 [isp.decodo.com:10004] No appointments available.; completed checks=3\n'
            '2026-11-09 18:22:01,000 [isp.decodo.com:10004] No appointments available.; completed checks=4\n')
        events=snapshot(self.root)['events']
        self.assertEqual([event['kind'] for event in events],['result','system'])

    def test_single_proxy_start_resolves_session_and_recognizes_runner_for_stop(self):
        self.control.proxy_path = self.root / 'proxies.txt'
        self.control.proxy_path.write_text('isp.decodo.com:10004:user:password\nisp.decodo.com:10004:other:password\n')
        tag = next(tag for tag in self.control.configured() if '#' in tag)
        self.control.binary = self.root / 'Chrome'
        self.control.binary.touch()
        self.control.runtime_arguments[-1] = str(self.control.binary)
        with patch('monitor_dashboard.subprocess.Popen') as spawn:
            set_proxy_disabled(self.root, tag, True)
            with self.assertRaises(MonitorUnavailable):
                self.control.act('start-single', proxy_id(tag))
            spawn.assert_not_called()
            set_proxy_disabled(self.root, tag, False)
            self.control.act('start-single', proxy_id(tag))
            command = spawn.call_args.args[0]
            self.assertEqual(command[command.index('--single-proxy') + 1], tag)
            (self.root / 'monitor.pid').write_text('123')
            with patch('monitor_dashboard.subprocess.check_output', return_value=' '.join(command)):
                self.assertEqual(self.control.owned_pid(), 123)

    def test_repeated_start_does_not_launch_duplicate_monitor(self):
        with patch.object(self.control, 'owned_pid', return_value=123), patch('monitor_dashboard.subprocess.Popen') as spawn:
            self.control.act('start')
            spawn.assert_not_called()

    def test_start_refreshes_changed_python_dependencies_before_spawning(self):
        self.control.binary = self.root / 'Chrome'
        self.control.binary.touch()
        self.control.runtime_arguments[-1] = str(self.control.binary)
        with patch.object(self.control, 'owned_pid', return_value=None), \
                patch('monitor_dashboard.ensure_dependencies') as ensure, \
                patch('monitor_dashboard.subprocess.Popen') as spawn:
            self.control.act('start')
        ensure.assert_called_once_with()
        spawn.assert_called_once()

    def test_dependency_install_failure_prevents_worker_launch(self):
        self.control.binary = self.root / 'Chrome'
        self.control.binary.touch()
        self.control.runtime_arguments[-1] = str(self.control.binary)
        with patch.object(self.control, 'owned_pid', return_value=None), \
                patch('monitor_dashboard.ensure_dependencies',
                      side_effect=RuntimeError('Required Python packages are missing or out of date.')), \
                patch('monitor_dashboard.subprocess.Popen') as spawn:
            with self.assertRaisesRegex(MonitorUnavailable, 'Required Python packages'):
                self.control.act('start')
        spawn.assert_not_called()

    def test_missing_browser_prevents_worker_launch(self):
        self.control.binary = self.root / 'missing-chrome'
        with patch.object(self.control, 'owned_pid', return_value=None), patch('monitor_dashboard.subprocess.Popen') as spawn:
            with self.assertRaisesRegex(MonitorUnavailable, 'Chrome for Testing 157 is missing'):
                self.control.act('start')
            spawn.assert_not_called()

    def test_dashboard_launches_and_recognizes_runner_at_each_pool_size(self):
        self.control.binary = self.root / 'Chrome'
        self.control.binary.touch()
        self.control.runtime_arguments[-1] = str(self.control.binary)
        pid_file = self.root / 'monitor.pid'
        for proxy_count in (10, 22, 70):
            with self.subTest(proxy_count=proxy_count):
                with patch('monitor_dashboard.load_proxies', return_value=['proxy'] * proxy_count), \
                     patch('monitor_dashboard.subprocess.Popen') as spawn:
                    self.control.act('start')
                    command = spawn.call_args.args[0]
                self.assertEqual(command[0], sys.executable)
                self.assertIn('--shared-browser', command)
                self.assertEqual(command[command.index('--interval') + 1], '30')
                pid_file.write_text('123')
                with patch('monitor_dashboard.subprocess.check_output', return_value=' '.join(command)):
                    self.assertEqual(self.control.owned_pid(), 123)
                pid_file.unlink()
                self.control.process = None

    def test_stop_signals_only_verified_owned_pid_and_records_user_pause(self):
        with patch.object(self.control, 'owned_pid', return_value=123), patch('monitor_dashboard.os.kill') as kill:
            self.control.act('stop')
            self.assertEqual(kill.call_args.args[0], 123)
            self.assertTrue((self.root/'dashboard-paused.json').exists())

    def test_unrelated_process_is_not_owned(self):
        (self.root/'monitor.pid').write_text('123')
        with patch('monitor_dashboard.subprocess.check_output', return_value='python other.py'):
            self.assertIsNone(self.control.owned_pid())

    def test_possible_slot_locks_all_controls(self):
        self.health['possibleSlotProxy'] = 'isp.decodo.com:10004'
        self.save_health()
        with patch.object(self.control, 'owned_pid', return_value=123):
            for action in ('start', 'stop', 'check'):
                with self.assertRaises(ValueError):
                    self.control.act(action, '10004')

    def test_port_request_waits_for_cooldown_and_is_consumed_only_on_grant(self):
        with patch.object(self.control, 'owned_pid', return_value=123):
            self.control.act('check', '10004')
        controller = Controller(self.root)
        tag = 'isp.decodo.com:10004'
        deadline = round(self.health['proxies'][tag]['retryAt'])
        controller.report(tag, {'checks': 0, 'kind': 'attention', 'running': True, 'retryAt': deadline})
        self.assertEqual(controller.requested_check(tag, 300), deadline)
        self.assertFalse(controller.acquire_turn(tag, 300, 30)['granted'])
        self.assertTrue(request_path(self.root, tag).exists())
        with patch('proxy_monitor.time.time', return_value=deadline/1000+1):
            self.assertTrue(controller.acquire_turn(tag, 300, 30)['granted'])
        self.assertFalse(request_path(self.root, tag).exists())

    def test_proxy_toggle_persists_and_keeps_queued_check_and_cooldown(self):
        tag = 'isp.decodo.com:10004'
        controller = Controller(self.root)
        controller.report(tag, {'checks': 0, 'kind': 'attention', 'running': True, 'retryAt': 1500000})
        with patch.object(self.control, 'owned_pid', return_value=123):
            self.control.act('check', '10004')
            self.control.act('disable-proxy', '10004')
            self.assertIn('resumes monitoring', self.control.act('check', '10004'))
        row = snapshot(self.root)['proxies'][0]
        self.assertEqual(row['mode'], 'disabled')
        self.assertTrue(row['queued'])
        restarted = Controller(self.root)
        with patch('proxy_monitor.time.time', return_value=1490):
            self.assertIsNone(restarted.requested_check(tag, 300))
            self.assertFalse(restarted.acquire_turn(tag, 300, 30)['granted'])
            MonitorControl(self.root).act('enable-proxy', '10004')
            self.assertFalse(restarted.acquire_turn(tag, 300, 30)['granted'])
        self.assertTrue(request_path(self.root, tag).exists())
        with patch('proxy_monitor.time.time', return_value=1510):
            self.assertTrue(restarted.acquire_turn(tag, 300, 30)['granted'])
        self.assertFalse(request_path(self.root, tag).exists())
        self.assertFalse(snapshot(self.root)['proxies'][0]['disabled'])

    def test_inflight_port_does_not_queue_an_overlapping_check(self):
        self.health['proxies']['isp.decodo.com:10004']['mode']='checking'
        self.save_health()
        with patch.object(self.control, 'owned_pid', return_value=123):
            self.assertIn('in progress', self.control.act('check','10004'))
        self.assertFalse(request_path(self.root,'isp.decodo.com:10004').exists())

    def test_missing_files_show_an_empty_stale_state(self):
        (self.root/'health.json').unlink()
        state=snapshot(self.root)
        self.assertTrue(state['stale'])
        self.assertEqual(state['events'],[])

    def test_booking_browser_only_opens_for_a_live_preserved_opportunity(self):
        tag = 'isp.decodo.com:10004'
        self.health['possibleSlotProxy'] = tag
        now = round(time.time() * 1000)
        row = self.health['proxies'][tag]
        row.update(browserAlive=True, bookingTabOpen=True, bookingTabCheckedAt=now, lastCheck=now-1000)
        self.save_health()
        path = browser_request_path(self.root, tag)
        status = self.root / 'status.json'
        status.write_text(json.dumps({tag: {**row, 'kind': 'possible_slots'}}))
        def acknowledge(_):
            request = json.loads(path.read_text())
            self.assertEqual(request['bookingCheck'], row['lastCheck'])
            stamp = request['requestedAt']
            status.write_text(json.dumps({tag: {**row, 'kind': 'possible_slots',
                                             'browserOpenedAt': stamp, 'bookingTabCheckedAt': stamp}}))
        with patch.object(self.control,'owned_pid',return_value=123), patch('monitor_dashboard.subprocess.run') as run, \
                patch('monitor_dashboard.time.sleep', side_effect=acknowledge):
            self.control.act('booking-browser')
            run.assert_not_called()
            self.assertFalse(path.exists())

    def test_booking_browser_rejects_missing_stale_or_dead_session(self):
        with patch.object(self.control,'owned_pid',return_value=123), patch('monitor_dashboard.subprocess.run') as run:
            with self.assertRaises(ValueError): self.control.act('booking-browser')
            self.health['possibleSlotProxy']='isp.decodo.com:10004'
            self.save_health()
            with self.assertRaises(ValueError): self.control.act('booking-browser')
            self.health['proxies']['isp.decodo.com:10004']['browserAlive']=True
            self.health['generatedAt']=time.time()-90
            self.save_health()
            with self.assertRaises(ValueError): self.control.act('booking-browser')
            run.assert_not_called()


class DashboardHttpTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.server=make_server(Path(self.temp.name),0)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.base=f'http://127.0.0.1:{self.server.server_port}'

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();self.temp.cleanup()

    def request(self,path,headers=None,body=None):
        req=Request(self.base+path,headers=headers or {},data=body)
        try:
            with urlopen(req,timeout=3) as response:return response.status,response.read()
        except HTTPError as error:return error.code,error.read()

    def test_private_files_are_not_served(self):
        self.assertEqual(self.request('/applicants.json')[0],404)
        self.assertEqual(self.request('/../proxies.txt')[0],404)

    def test_clients_require_token_and_reject_stale_edits(self):
        self.server.clients.path = Path(self.temp.name) / 'applicants.json'
        self.server.clients.cursor = Path(self.temp.name) / 'tmp' / 'rotation.json'
        headers = {'Origin': self.base, 'X-Dashboard-Token': self.server.token}
        self.assertEqual(self.request('/api/clients')[0], 403)
        initial = json.loads(self.request('/api/clients', headers)[1])
        client = dict(nie='x0000000t', name='Test', birth_year='1990', nationality='Nepal',
                      phone='600 000 000', email='test@example.com', enabled=True)
        body = json.dumps(dict(original=None, client=client, revision=initial['revision'])).encode()
        self.assertEqual(self.request('/api/clients', {'Origin': self.base}, body)[0], 403)
        self.assertEqual(self.request('/api/clients', headers, body)[0], 200)
        self.assertEqual(self.request('/api/clients', headers, body)[0], 400)
        self.assertEqual(self.server.clients.next_form()[0]['name'], 'TEST')
        self.assertNotIn(b'X0000000T', self.request('/api/status')[1])

    def test_settings_page_and_email_endpoints_validate_and_store_privately(self):
        for path in ('/settings', '/settings.js', '/settings.css'):
            self.assertEqual(self.request(path)[0], 200)
        config_path = Path(self.temp.name) / 'smtp.json'
        self.server.email_config_path = config_path
        headers = {'Origin': self.base, 'X-Dashboard-Token': self.server.token}
        self.assertEqual(self.request('/api/email-settings')[0], 403)
        code, body = self.request('/api/email-settings', headers)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {'sender': '', 'recipient': '', 'host': 'smtp.gmail.com',
                                            'port': 587, 'hasPassword': False, 'configured': False})
        self.assertEqual(self.request('/api/email-test', headers, b'{}')[0], 400)
        for payload in (
                {'sender': 'not-an-email', 'password': 'abcdefghijklmnop', 'recipient': 'dest@example.com'},
                {'sender': 'sender@gmail.com', 'password': 'abcdefghijklmnop', 'recipient': 'bad'},
                {'sender': 'sender@gmail.com', 'password': '', 'recipient': 'dest@example.com'},
                {'sender': 'sender@gmail.com', 'password': 'short', 'recipient': 'dest@example.com'},
                {'sender': 'sender@gmail.com', 'password': 'abcdefghijklmnop', 'recipient': 'dest@example.com', 'extra': 1}):
            self.assertEqual(self.request('/api/email-settings', headers, json.dumps(payload).encode())[0], 400)
        self.assertFalse(config_path.exists())
        self.assertEqual(self.request('/api/email-settings', {'Origin': self.base},
                                      b'{"sender":"a@gmail.com","password":"abcdefghijklmnop","recipient":"b@example.com"}')[0], 403)
        code, body = self.request('/api/email-settings', headers, json.dumps({
            'sender': 'alerts.sender@gmail.com', 'password': 'abcd efgh ijkl mnop',
            'recipient': 'dest@example.com'}).encode())
        self.assertEqual(code, 200)
        result = json.loads(body)['settings']
        self.assertTrue(result['configured'] and result['hasPassword'])
        self.assertNotIn(b'abcdefghijklmnop', body)
        self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)
        saved = json.loads(config_path.read_text())
        self.assertEqual(saved, {'host': 'smtp.gmail.com', 'port': 587, 'username': 'alerts.sender@gmail.com',
                                 'password': 'abcdefghijklmnop', 'recipient': 'dest@example.com'})
        code, body = self.request('/api/email-settings', headers, json.dumps({
            'sender': 'alerts.sender@gmail.com', 'password': '', 'recipient': 'other@example.com'}).encode())
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(config_path.read_text())['recipient'], 'other@example.com')
        self.assertEqual(json.loads(config_path.read_text())['password'], 'abcdefghijklmnop')
        with patch('monitor_dashboard.send_slot_email', return_value=True) as send:
            code, body = self.request('/api/email-test', headers, b'{}')
            self.assertEqual(code, 200)
            self.assertEqual(send.call_args.args[1], config_path)
            self.assertIn('test alert', send.call_args.kwargs['subject'])
        with patch('monitor_dashboard.send_slot_email', return_value=False):
            self.assertEqual(self.request('/api/email-test', headers, b'{}')[0], 502)

    def test_firestore_key_upload_validates_and_saves_privately(self):
        path = Path(self.temp.name) / 'firestore-service-account.json'
        self.server.firestore_key_path = path
        headers = {'Origin': self.base, 'X-Dashboard-Token': self.server.token}
        self.assertEqual(self.request('/api/firestore-key')[0], 403)
        code, body = self.request('/api/firestore-key', headers)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {'configured': False, 'project': None})
        key = {'type': 'service_account', 'project_id': 'spain-cita-monitor',
               'private_key_id': 'abc123', 'private_key': '-----BEGIN PRIVATE KEY-----\nMIIB\n-----END PRIVATE KEY-----\n',
               'client_email': 'spain-monitor@spain-cita-monitor.iam.gserviceaccount.com',
               'token_uri': 'https://oauth2.googleapis.com/token'}
        for payload in ({'credentials': 'not-a-dict'}, {'credentials': {**key, 'type': 'other'}},
                        {'credentials': {k: v for k, v in key.items() if k != 'private_key'}},
                        {'credentials': {**key, 'private_key': 'invalid'}}, {'other': key}):
            self.assertEqual(self.request('/api/firestore-key', headers, json.dumps(payload).encode())[0], 400)
        self.assertFalse(path.exists())
        self.assertEqual(self.request('/api/firestore-key', {'Origin': self.base},
                                      json.dumps({'credentials': key}).encode())[0], 403)
        code, body = self.request('/api/firestore-key', headers, json.dumps({'credentials': key}).encode())
        self.assertEqual(code, 200)
        result = json.loads(body)
        self.assertEqual(result['status'], {'configured': True, 'project': 'spain-cita-monitor'})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(path.read_text()), key)
        self.assertNotIn(b'PRIVATE KEY', body)

    def test_schedule_settings_validate_and_apply_to_runtime(self):
        headers = {'Origin': self.base, 'X-Dashboard-Token': self.server.token}
        self.assertEqual(self.request('/api/schedule-settings')[0], 403)
        code, body = self.request('/api/schedule-settings', headers)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {'workers': 5, 'gapSeconds': 20})
        for payload in ({'workers': 0, 'gapSeconds': 20}, {'workers': 9, 'gapSeconds': 20},
                        {'workers': 5, 'gapSeconds': 4}, {'workers': 5, 'gapSeconds': 301},
                        {'workers': '5', 'gapSeconds': 20}, {'workers': 5}, {'workers': 5, 'gapSeconds': 20, 'extra': 1}):
            self.assertEqual(self.request('/api/schedule-settings', headers, json.dumps(payload).encode())[0], 400)
        self.assertEqual(self.request('/api/schedule-settings', {'Origin': self.base},
                                      b'{"workers":4,"gapSeconds":25}')[0], 403)
        code, body = self.request('/api/schedule-settings', headers, b'{"workers":4,"gapSeconds":25}')
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)['settings'], {'workers': 4, 'gapSeconds': 25})
        saved = Path(self.temp.name) / 'schedule-settings.json'
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(saved.read_text()), {'workers': 4, 'gapSeconds': 25})
        self.assertEqual(json.loads(self.request('/api/schedule-settings', headers)[1]),
                         {'workers': 4, 'gapSeconds': 25})

    def test_proxy_manager_page_and_assets_are_served(self):
        for path in ('/proxies', '/proxies.js', '/proxies.css'):
            self.assertEqual(self.request(path)[0], 200)

    def test_category_endpoint_requires_auth(self):
        body = json.dumps({'action': 'create', 'current': None, 'name': 'North'}).encode()
        headers = {'Origin': self.base}
        self.assertEqual(self.request('/api/proxies/categories', headers, body)[0], 403)
        headers['X-Dashboard-Token'] = self.server.token
        self.assertEqual(self.request('/api/proxies/categories', headers, body)[0], 200)
        self.assertIn('North', category_catalog(self.server.control.categories_path))

    def test_bulk_endpoint_requires_auth_and_forwards_selected_ids(self):
        body = json.dumps({'action':'disable','ports':['10004','WS-0123456789']}).encode()
        with patch.object(self.server.control, 'bulk', return_value='Updated') as bulk:
            self.assertEqual(self.request('/api/proxies/bulk', {'Origin':self.base}, body)[0], 403)
            bulk.assert_not_called()
            headers = {'Origin':self.base, 'X-Dashboard-Token':self.server.token}
            self.assertEqual(self.request('/api/proxies/bulk', headers, body)[0], 200)
            bulk.assert_called_once_with('disable', ['10004','WS-0123456789'])

    def test_add_endpoint_requires_auth_and_forwards_validated_fields(self):
        payload = {'proxy':'isp.decodo.com:10001', 'category':'decodo', 'enabled':False,
                   'username':'PRIVATE_USER', 'password':'PRIVATE_PASSWORD'}
        body = json.dumps(payload).encode()
        with patch.object(self.server.control, 'add', return_value='Added') as add:
            self.assertEqual(self.request('/api/proxies/add', {'Origin':self.base}, body)[0], 403)
            add.assert_not_called()
            headers = {'Origin':self.base, 'X-Dashboard-Token':self.server.token}
            self.assertEqual(self.request('/api/proxies/add', headers, body)[0], 200)
            add.assert_called_once_with('isp.decodo.com:10001', 'decodo', False, 'PRIVATE_USER', 'PRIVATE_PASSWORD')

    def test_import_endpoint_requires_auth_and_forwards_file_settings(self):
        content = '46.203.153.20:8001:PRIVATE_USER:PRIVATE_PASSWORD'
        body = json.dumps({'content':content, 'category':'webshare', 'enabled':True}).encode()
        with patch.object(self.server.control, 'import_file', return_value='Imported') as import_file:
            self.assertEqual(self.request('/api/proxies/import', {'Origin':self.base}, body)[0], 403)
            import_file.assert_not_called()
            headers = {'Origin':self.base, 'X-Dashboard-Token':self.server.token}
            self.assertEqual(self.request('/api/proxies/import', headers, body)[0], 200)
            import_file.assert_called_once_with(content, 'webshare', True, 'auto')

    def test_credential_endpoint_requires_auth_and_forwards_fields(self):
        payload = json.dumps({'port':'10004', 'username':'PRIVATE_USER', 'password':'PRIVATE_PASSWORD'}).encode()
        with patch.object(self.server.control, 'update_credentials', return_value='Updated') as update:
            self.assertEqual(self.request('/api/proxies/credentials', {'Origin':self.base}, payload)[0], 403)
            update.assert_not_called()
            headers = {'Origin':self.base, 'X-Dashboard-Token':self.server.token}
            self.assertEqual(self.request('/api/proxies/credentials', headers, payload)[0], 200)
            update.assert_called_once_with('10004', 'PRIVATE_USER', 'PRIVATE_PASSWORD')

    def test_category_bulk_endpoint_forwards_category(self):
        body = json.dumps({'action':'categorize', 'ports':['10004'], 'category':'other'}).encode()
        headers = {'Origin':self.base, 'X-Dashboard-Token':self.server.token}
        with patch.object(self.server.control, 'bulk', return_value='Updated') as bulk:
            self.assertEqual(self.request('/api/proxies/bulk', headers, body)[0], 200)
            bulk.assert_called_once_with('categorize', ['10004'], 'other')

    def test_history_endpoint_rejects_unknown_proxy(self):
        self.assertEqual(self.request('/api/proxy-history?port=unknown')[0], 404)
        with patch('monitor_dashboard.configured_proxies', return_value={'isp.decodo.com:10004': {}}):
            code, body = self.request('/api/proxy-history?port=10004')
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)['events'], [])

    def test_rejects_foreign_hosts_origins_and_unauthenticated_controls(self):
        self.assertEqual(self.request('/api/status',{'Host':'attacker.example'})[0],403)
        self.assertEqual(self.request('/api/status',{'Origin':'https://attacker.example'})[0],403)
        self.assertEqual(self.request('/api/control',{'Origin':self.base},b'{"action":"stop"}')[0],403)

    def test_valid_control_requires_token_and_exact_same_origin(self):
        with patch.object(self.server.control,'act',return_value='Queued') as act:
            code,body=self.request('/api/control',{'Origin':self.base,'X-Dashboard-Token':self.server.token},b'{"action":"check","port":"10004"}')
            self.assertEqual(code,200)
            act.assert_called_once_with('check','10004')

    def test_private_serve_requires_identity_and_keeps_same_origin_controls(self):
        host = 'spain-dashboard.tail1234.ts.net'
        origin = f'https://{host}'
        self.server.tailnet_origin = origin
        headers = {'Host': host, 'X-Forwarded-Host': host, 'X-Forwarded-Proto': 'https'}
        self.assertEqual(self.request('/api/status', headers)[0], 403)
        headers['Tailscale-User-Login'] = 'test@example.com'
        self.assertEqual(self.request('/api/status', headers)[0], 200)
        navigation = {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-Dest': 'document'}
        self.assertEqual(self.request('/', {**headers, **navigation})[0], 200)
        self.assertEqual(self.request('/api/status', {**headers, **navigation})[0], 403)
        command = b'{"action":"stop"}'
        with patch.object(self.server.control, 'act', return_value='Stopped') as act:
            token = {'X-Dashboard-Token': self.server.token}
            self.assertEqual(self.request('/api/control', {**headers, **token, 'Origin': self.base}, command)[0], 403)
            self.assertEqual(self.request('/api/control', {**headers, 'Origin': origin}, command)[0], 403)
            self.assertEqual(self.request('/api/control', {**headers, **token, 'Origin': origin}, command)[0], 200)
            act.assert_called_once_with('stop', None)

    def test_missing_browser_error_reaches_the_dashboard(self):
        self.server.control.binary = Path(self.temp.name) / 'missing-chrome'
        headers = {'Origin': self.base, 'X-Dashboard-Token': self.server.token}
        code, body = self.request('/api/control', headers, b'{"action":"start"}')
        self.assertEqual(code, 409)
        self.assertIn('Chrome for Testing 157 is missing', json.loads(body)['message'])

    def test_toggle_actions_use_the_same_authenticated_control_route(self):
        headers={'Origin':self.base,'X-Dashboard-Token':self.server.token}
        with patch.object(self.server.control,'act',return_value='Updated') as act:
            for action in ('disable-proxy', 'enable-proxy', 'reset-quarantine'):
                payload=json.dumps({'action':action,'port':'WS-0123456789'}).encode()
                self.assertEqual(self.request('/api/control',headers,payload)[0],200)
                act.assert_called_with(action,'WS-0123456789')

    def test_dataimpulse_control_uses_authenticated_route(self):
        headers = {'Origin': self.base, 'X-Dashboard-Token': self.server.token}
        with patch.object(self.server.control, 'act', return_value='Updated') as act:
            payload = json.dumps({'action': 'disable-proxy', 'port': 'DI-10000'}).encode()
            self.assertEqual(self.request('/api/control', headers, payload)[0], 200)
            act.assert_called_once_with('disable-proxy', 'DI-10000')

    def test_reset_uses_authenticated_control_route(self):
        headers = {'Origin': self.base, 'X-Dashboard-Token': self.server.token}
        with patch.object(self.server.control, 'act', return_value='Countdowns reset') as act:
            code, _ = self.request('/api/control', headers, b'{"action":"reset-countdowns"}')
            self.assertEqual(code, 200)
            act.assert_called_once_with('reset-countdowns', None)

    def test_booking_preferences_persist_without_changing_monitor_settings(self):
        preferences={'city':'either','dateFrom':'2026-11-10','dateTo':'2026-12-10',
                     'timeFrom':'09:00','timeTo':'16:00','offices':'Any office'}
        headers={'Origin':self.base,'X-Dashboard-Token':self.server.token}
        with patch.object(self.server.control,'act') as control:
            self.assertEqual(self.request('/api/booking',headers,json.dumps(preferences).encode())[0],200)
            control.assert_not_called()
        self.assertEqual(json.loads(self.request('/api/booking')[1])['preferences'],preferences)
        saved=Path(self.temp.name)/'booking-preferences.json'
        self.assertEqual(saved.stat().st_mode & 0o777,0o600)

    def test_booking_preferences_reject_invalid_ranges_and_extra_data(self):
        headers={'Origin':self.base,'X-Dashboard-Token':self.server.token}
        preferences={'city':'either','dateFrom':'2026-12-10','dateTo':'2026-11-10',
                     'timeFrom':'','timeTo':'','offices':''}
        self.assertEqual(self.request('/api/booking',headers,json.dumps(preferences).encode())[0],400)
        preferences.update(dateTo='',nie='PRIVATE')
        self.assertEqual(self.request('/api/booking',headers,json.dumps(preferences).encode())[0],400)
        self.assertFalse((Path(self.temp.name)/'booking-preferences.json').exists())

    def test_booking_preferences_require_same_origin_token(self):
        self.assertEqual(self.request('/api/booking',{'Origin':self.base},b'{}')[0],403)

    def test_booking_page_and_assets_are_served_but_private_file_is_not(self):
        for path in ('/booking','/booking.js','/booking.css'):
            self.assertEqual(self.request(path)[0],200)
        self.assertEqual(self.request('/booking-preferences.json')[0],404)

    def test_sms_code_is_saved_privately_and_validated(self):
        headers={'Origin':self.base,'X-Dashboard-Token':self.server.token}
        for payload in ({'code':'12'},{'code':'bad code'},{'code':'123456','extra':1},{}):
            self.assertEqual(self.request('/api/sms-code',headers,json.dumps(payload).encode())[0],400)
        self.assertFalse((Path(self.temp.name)/'sms-code.json').exists())
        self.assertEqual(self.request('/api/sms-code',{'Origin':self.base},b'{"code":"482913"}')[0],403)
        code, body=self.request('/api/sms-code',headers,b'{"code":"482913"}')
        self.assertEqual(code,200)
        saved=Path(self.temp.name)/'sms-code.json'
        self.assertEqual(saved.stat().st_mode & 0o777,0o600)
        self.assertEqual(json.loads(saved.read_text())['code'],'482913')


if __name__ == '__main__':
    unittest.main()
