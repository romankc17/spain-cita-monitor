"""Keep healthy proxy capacity available without relaxing submission spacing."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from monitor_settings import write_location
from proxy_health import quarantine_duration_ms
from proxy_monitor import Controller, release_idle_browser, write_health


class ProxyPoolPriorityTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.controller = Controller(Path(self.temporary.name), prepare_ahead=True)
        self.clock = patch('proxy_monitor.time.time', return_value=1000)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def row(self, tag, *, healthy=False, parked=False, **changes):
        status = {'running': True, 'checks': 3 if healthy else 0,
                  'kind': 'checking', 'pendingAt': None, 'preparingAt': None,
                  'province': 'Madrid', 'phase': 'menu' if parked else None,
                  'warmUntil': 1600000 if parked else None,
                  'lastStart': 100000, 'lastAttemptAt': 500000 if healthy else None,
                  'lastCheck': 900000 if healthy else None, **changes}
        self.controller.report(tag, status)
        return self.controller.saved_statuses[tag]

    def live(self, *tags):
        self.controller.ready_tags = set(tags)
        return [Mock(tag=tag, process=Mock(), interval=300) for tag in tags]

    def test_rotation_continues_after_the_last_granted_endpoint(self):
        self.controller.proxy_order = ['weak', 'healthy']
        self.row('weak')
        self.row('healthy', healthy=True, grantIndex=4)
        # The healthy endpoint was just granted, so the untried peer is next.
        self.assertEqual(self.controller.resource_order(), ['weak', 'healthy'])
        self.assertEqual(self.controller.scheduling_order(), ['weak', 'healthy'])

    def test_incoming_endpoint_keeps_the_prepared_menu_ahead_of_its_turn(self):
        self.controller.proxy_order = ['healthy-a', 'healthy-b', 'incoming']
        self.row('healthy-a', healthy=True, parked=True)
        self.row('healthy-b', healthy=True, parked=True)
        self.row('incoming')
        sessions = self.live('healthy-a', 'healthy-b')
        # healthy-b is next in rotation and protected; healthy-a sits behind
        # incoming and yields its slot so the full pool keeps cycling.
        self.assertTrue(release_idle_browser(sessions, self.controller, incoming_tag='incoming'))
        sessions[0].retire.assert_called_once()
        sessions[1].retire.assert_not_called()

    def test_next_endpoint_in_rotation_replaces_a_later_warm_browser(self):
        self.controller.proxy_order = ['ahead', 'behind', 'incoming']
        self.row('ahead', parked=True)
        self.row('behind', parked=True, lastAttemptAt=900000, grantIndex=5)
        self.row('incoming')
        sessions = self.live('ahead', 'behind')
        self.assertTrue(release_idle_browser(sessions, self.controller, incoming_tag='incoming'))
        sessions[1].retire.assert_called_once()
        sessions[0].retire.assert_not_called()

    def test_rotation_prepares_the_next_endpoint_after_the_last_grant(self):
        self.controller.proxy_order = ['weak', 'healthy']
        self.row('weak')
        self.row('healthy', healthy=True)
        self.live('weak', 'healthy')
        self.assertTrue(self.controller.acquire_preparation('weak', 300, 5)['granted'])
        with patch('proxy_monitor.time.time', return_value=1005):
            self.assertTrue(self.controller.acquire_preparation('healthy', 300, 5)['granted'])

    def test_future_alarm_does_not_block_a_ready_preparation_request(self):
        self.controller.proxy_order = ['sleeping', 'ready']
        self.row('sleeping', healthy=True, lastAttemptAt=100000, nextCheckAt=1080000)
        self.row('ready', healthy=True, lastAttemptAt=500000)
        self.live('sleeping', 'ready')
        self.assertTrue(self.controller.acquire_preparation('ready', 300, 5)['granted'])

    def test_restart_can_rebuild_lost_menu_while_final_check_spacing_stays_saved(self):
        self.controller.proxy_order = ['healthy']
        self.row('healthy', healthy=True, lastPreparationAt=950000, lastStart=990000,
                 lastAttemptAt=940000, lastCheck=945000)
        self.live('healthy')
        self.assertTrue(self.controller.acquire_preparation('healthy', 300, 5)['granted'])
        self.assertEqual(self.controller.saved_statuses['healthy']['lastAttemptAt'], 940000)

    def test_unproven_endpoints_prepare_alongside_a_healthy_browser(self):
        self.controller.proxy_order = ['healthy', 'weak-a', 'weak-b', 'weak-c']
        self.row('healthy', healthy=True, parked=True, lastAttemptAt=950000, lastCheck=960000)
        for tag in self.controller.proxy_order[1:]:
            self.row(tag)
        self.live(*self.controller.proxy_order)
        # The healthy browser still holds a prepared menu; the next untried
        # endpoints in rotation prepare in parallel without a recovery cap.
        self.assertTrue(self.controller.acquire_preparation('weak-a', 300, 5)['granted'])
        with patch('proxy_monitor.time.time', return_value=1005):
            self.assertTrue(self.controller.acquire_preparation('weak-b', 300, 5)['granted'])
        with patch('proxy_monitor.time.time', return_value=1010):
            self.assertTrue(self.controller.acquire_preparation('weak-c', 300, 5)['granted'])
        self.assertEqual(self.controller.active_flow_count(), 3)

    def test_discovery_can_fill_five_places_when_no_healthy_proxy_exists(self):
        tags = [f'weak-{index}' for index in range(6)]
        self.controller.proxy_order = tags
        for tag in tags:
            self.row(tag)
        self.live(*tags)
        for index, tag in enumerate(tags[:5]):
            with patch('proxy_monitor.time.time', return_value=1000 + index * 5):
                self.assertTrue(self.controller.acquire_preparation(tag, 300, 5)['granted'])
        with patch('proxy_monitor.time.time', return_value=1025):
            self.assertFalse(self.controller.acquire_preparation(tags[-1], 300, 5)['granted'])
        self.assertEqual(self.controller.active_flow_count(), 5)

    def test_urgent_healthy_preparation_precedes_a_just_completed_healthy_proxy(self):
        self.controller.proxy_order = ['recent', 'due']
        self.row('recent', healthy=True, lastAttemptAt=990000, lastCheck=995000)
        self.row('due', healthy=True, lastAttemptAt=600000, lastCheck=610000)
        self.live('recent', 'due')
        self.assertFalse(self.controller.acquire_preparation('recent', 300, 5)['granted'])
        self.assertTrue(self.controller.acquire_preparation('due', 300, 5)['granted'])

    def test_waiting_ready_worker_rechecks_locally_within_five_seconds(self):
        self.controller.proxy_order = ['first', 'second']
        self.row('first', healthy=True, parked=True)
        self.row('second', healthy=True, parked=True)
        self.live('first', 'second')
        selected = self.controller.next_ready_proxy(1000000, 300)
        other = next(tag for tag in self.controller.proxy_order if tag != selected)
        denied = self.controller.acquire_turn(other, 300, 30, 'Madrid')
        self.assertFalse(denied['granted'])
        self.assertLessEqual(denied['retryAt'], 1005000)
        self.assertNotIn('grantIndex', self.controller.saved_statuses[other])

    def test_short_local_rechecks_do_not_shorten_pool_or_endpoint_intervals(self):
        self.controller.proxy_order = ['first', 'second']
        self.row('first', healthy=True, parked=True)
        self.row('second', healthy=True, parked=True)
        self.live('first', 'second')
        selected = self.controller.next_ready_proxy(1000000, 300)
        other = next(tag for tag in self.controller.proxy_order if tag != selected)
        self.assertTrue(self.controller.acquire_turn(selected, 300, 30, 'Madrid')['granted'])
        previous = self.controller.saved_statuses[selected]
        self.controller.report(selected, {**previous, 'pendingAt': None, 'phase': 'menu',
                                         'warmUntil': 1600000})
        with patch('proxy_monitor.time.time', return_value=1005):
            denied = self.controller.acquire_turn(other, 300, 30, 'Madrid')
            self.assertFalse(denied['granted'])
            self.assertGreaterEqual(denied['retryAt'], 1030000)
        with patch('proxy_monitor.time.time', return_value=1030):
            self.assertTrue(self.controller.acquire_turn(other, 300, 30, 'Madrid')['granted'])
        with patch('proxy_monitor.time.time', return_value=1060):
            denied = self.controller.acquire_turn(selected, 300, 30, 'Madrid')
            self.assertFalse(denied['granted'])
            self.assertGreaterEqual(denied['retryAt'], 1300000)

    def test_thirty_second_interval_releases_a_prepared_proxy_without_five_minute_wait(self):
        self.controller.adaptive_pacing = True
        self.controller.proxy_order = ['healthy']
        self.row('healthy', healthy=True, parked=True, lastAttemptAt=970000, lastCheck=975000)
        self.live('healthy')
        with patch('proxy_monitor.time.time', return_value=999):
            self.assertEqual(self.controller.acquire_turn('healthy', 30, 30, 'Madrid')['retryAt'], 1005000)
        self.assertFalse(self.controller.acquire_turn('healthy', 30, 30, 'Madrid')['granted'])
        with patch('proxy_monitor.time.time', return_value=1005):
            self.assertTrue(self.controller.acquire_turn('healthy', 30, 30, 'Madrid')['granted'])
        with patch('proxy_monitor.time.time', return_value=1030):
            self.assertFalse(self.controller.acquire_turn('healthy', 30, 30, 'Madrid')['granted'])

    def test_thirty_second_interval_preserves_failure_backoff_and_quarantine(self):
        self.controller.proxy_order = ['cooling']
        self.row('cooling', healthy=True, parked=True, lastAttemptAt=940000, lastCheck=945000, retryAt=1300000)
        self.live('cooling')
        self.assertEqual(self.controller.acquire_turn('cooling', 30, 30, 'Madrid')['retryAt'], 1300000)
        self.controller.saved_statuses['cooling']['quarantineUntil'] = 1800000
        self.assertEqual(self.controller.acquire_turn('cooling', 30, 30, 'Madrid')['retryAt'], 1800000)

    def test_health_reports_actual_thirty_second_proxy_eligibility(self):
        self.controller.proxy_order = ['healthy']
        self.row('healthy', healthy=True, parked=True, lastAttemptAt=970000, lastCheck=975000)
        sessions = self.live('healthy')
        sessions[0].process.poll.return_value = None
        health = write_health(self.controller, sessions, 'Madrid', 30)
        self.assertEqual(health['proxies']['healthy']['checkEligibleAt'], 1000000)
        self.assertEqual(health['nextPoolTurnAt'], 1005000)

    def test_short_interval_preparation_does_not_keep_the_old_five_minute_floor(self):
        self.controller.proxy_order = ['healthy']
        self.row('healthy', healthy=True, lastPreparationAt=960000, lastCheck=950000)
        self.live('healthy')
        self.assertTrue(self.controller.acquire_preparation('healthy', 30, 5)['granted'])

    def test_post_success_delay_applies_only_to_the_completed_proxy(self):
        self.controller.proxy_order = ['recent', 'ready']
        self.row('recent', healthy=True, lastCheck=998000, lastPreparationAt=970000)
        self.row('ready', healthy=True, lastCheck=950000)
        self.live('recent', 'ready')
        self.assertEqual(self.controller.acquire_preparation('recent', 30, 5),
                         {'granted': False, 'retryAt': 1013000})
        self.assertTrue(self.controller.acquire_preparation('ready', 30, 5)['granted'])
        with patch('proxy_monitor.time.time', return_value=1013):
            self.assertTrue(self.controller.acquire_preparation('recent', 30, 5)['granted'])

    def test_unproven_browsers_are_admitted_until_the_site_pause(self):
        self.controller.proxy_order = ['healthy', 'weak-a', 'weak-b', 'weak-c', 'weak-d', 'incoming']
        self.row('healthy', healthy=True, retryAt=1120000)
        for tag in ('weak-a', 'weak-b', 'weak-c', 'weak-d', 'incoming'):
            self.row(tag)
        sessions = self.live('weak-a', 'weak-b', 'weak-c', 'weak-d')
        self.assertTrue(self.controller.can_start_browser('incoming', sessions))
        self.assertTrue(self.controller.can_start_browser('healthy', sessions))
        self.controller.report('paused', {'checks': 0, 'kind': 'checking', 'preparingAt': 999000})
        self.controller.report('paused', {'checks': 0, 'kind': 'attention',
            'message': 'Monitoring paused: ICP rejected access on the procedure page.'})
        self.assertFalse(self.controller.can_start_browser('incoming', sessions))

    def test_quarantine_upgrade_persists_without_extending_again_on_restart(self):
        old = {'checks': 7, 'kind': 'attention', 'running': True,
               'consecutiveCheckFailures': 5, 'lastFailedAttemptAt': 900000,
               'quarantineUntil': 2700000, 'retryAt': 2700000}
        self.controller.saved_statuses['failed'] = old
        self.controller.report('failed', old)
        reader = Controller(self.controller.directory)
        self.assertEqual(reader.saved_statuses['failed']['quarantineUntil'], 2700000)
        reader.upgrade_quarantines()
        expected = 900000 + quarantine_duration_ms(5)
        self.assertEqual(reader.saved_statuses['failed']['quarantineUntil'], expected)
        with patch('proxy_monitor.time.time', return_value=1060):
            restarted = Controller(self.controller.directory)
            restarted.upgrade_quarantines()
        saved = restarted.saved_statuses['failed']
        self.assertEqual((saved['quarantineUntil'], saved['retryAt']), (expected, expected))
        self.assertEqual((saved['checks'], saved['lastFailedAttemptAt']), (7, 900000))

    def test_quarantine_migration_does_not_reserve_live_capacity_for_interrupted_preparations(self):
        old = {f'interrupted-{index}': {'checks': 0, 'kind': 'checking', 'running': True,
                    'preparingAt': 950000, 'lastPreparationAt': 950000, 'lastStart': 940000,
                    'lastFailedAttemptAt': 900000, 'consecutiveCheckFailures': 5,
                    'quarantineUntil': 901000}
               for index in range(5)}
        (self.controller.directory / 'status.json').write_text(json.dumps(old))
        restarted = Controller(self.controller.directory, prepare_ahead=True)
        restarted.proxy_order = [*old, 'new']
        restarted.upgrade_quarantines()
        self.assertEqual(restarted.statuses, {})
        self.assertEqual(restarted.active_flow_count(), 0)
        self.assertTrue(restarted.acquire_preparation('new', 300, 5)['granted'])
        self.assertEqual(restarted.saved_statuses['interrupted-0']['preparingAt'], 950000)

    def test_healthy_city_assignment_ignores_weak_preparation_but_counts_its_ready_menu(self):
        self.controller.proxy_order = ['healthy', 'weak']
        write_location(self.controller.directory, 'alternate')
        self.row('healthy', healthy=True, lastAttemptAt=None)
        self.row('weak', province='Madrid', preparingAt=990000,
                 lastPreparationAt=990000, phase='procedure')
        self.live('healthy', 'weak')
        self.assertEqual(self.controller.preparation_province('healthy', 1000000), 'Madrid')
        previous = self.controller.saved_statuses['weak']
        self.controller.report('weak', {**previous, 'preparingAt': None,
                                       'phase': 'menu', 'warmUntil': 1600000})
        self.assertEqual(self.controller.preparation_province('healthy', 1000000), 'Barcelona')

    def test_city_cooldown_uses_an_eligible_menu_without_rebuilding_it(self):
        write_location(self.controller.directory, 'alternate')
        self.controller.proxy_order = ['madrid-first', 'madrid-second', 'barcelona-first', 'barcelona-second']
        self.row('madrid-first', healthy=True, parked=True, lastAttemptAt=600000)
        self.row('madrid-second', healthy=True, parked=True, lastAttemptAt=650000)
        self.row('barcelona-first', healthy=True, parked=True, province='Barcelona',
                 lastAttemptAt=970000, lastCheck=975000, grantIndex=1)
        self.row('barcelona-second', healthy=True, parked=True, province='Barcelona',
                 lastAttemptAt=980000, lastCheck=985000)
        self.live(*self.controller.proxy_order)
        self.assertNotIn('province', self.controller.acquire_turn('madrid-second', 300, 30, 'Madrid'))
        with patch('proxy_monitor.time.time', return_value=1015):
            granted = self.controller.acquire_turn('madrid-first', 300, 30, 'Madrid')
            self.row('madrid-first', healthy=True, parked=True, lastCheck=1016000, lastAttemptAt=1015000, grantIndex=2, assignedProvince='Madrid')
        self.assertEqual(granted, {'granted': True, 'province': 'Madrid'})
        self.assertNotIn('province', self.controller.acquire_turn('madrid-second', 300, 30, 'Madrid'))
        self.assertEqual(self.controller.next_province(), 'Barcelona')
        self.assertEqual(self.controller.saved_statuses['madrid-first']['phase'], 'menu')
        with patch('proxy_monitor.time.time', return_value=1270):
            self.assertEqual(self.controller.scheduled_province(1270000, 300), 'Barcelona')
            self.assertTrue(self.controller.acquire_turn('barcelona-first', 300, 30, 'Barcelona')['granted'])
        self.assertEqual(self.controller.next_province(), 'Madrid')

    def test_city_due_within_preparation_lead_keeps_other_warm_menus(self):
        write_location(self.controller.directory, 'alternate')
        self.controller.proxy_order = ['madrid', 'barcelona']
        self.row('madrid', healthy=True, parked=True)
        self.row('barcelona', healthy=True, parked=True, province='Barcelona',
                 lastAttemptAt=705000, lastCheck=710000, grantIndex=1)
        self.live(*self.controller.proxy_order)
        for due_in in (5000, 120000):
            with self.subTest(due_in=due_in):
                self.controller.saved_statuses['barcelona']['lastAttemptAt'] = 700000 + due_in
                self.assertEqual(self.controller.scheduled_province(1000000, 300), 'Madrid')
        self.assertEqual(self.controller.saved_statuses['madrid']['phase'], 'menu')

    def test_single_city_mode_never_falls_back_to_the_other_city(self):
        self.controller.proxy_order = ['madrid', 'barcelona']
        self.row('madrid', healthy=True, parked=True, lastAttemptAt=990000)
        self.row('barcelona', healthy=True, parked=True, province='Barcelona')
        self.live(*self.controller.proxy_order)
        self.assertEqual(self.controller.scheduled_province(1000000, 300), 'Madrid')
        self.assertFalse(self.controller.acquire_turn('barcelona', 300, 30, 'Barcelona')['granted'])

    def test_alternate_fallback_still_obeys_proxy_cooldowns(self):
        write_location(self.controller.directory, 'alternate')
        self.controller.proxy_order = ['barcelona']
        self.row('barcelona', healthy=True, parked=True, province='Barcelona', lastAttemptAt=990000)
        self.live('barcelona')
        self.assertEqual(self.controller.scheduled_province(1000000, 300), 'Madrid')
        self.assertFalse(self.controller.acquire_turn('barcelona', 300, 30, 'Barcelona')['granted'])

    def test_city_replacement_uses_configured_interval_and_preserves_final_cooldown(self):
        write_location(self.controller.directory, 'alternate')
        self.controller.proxy_order = ['madrid', 'barcelona']
        self.row('madrid', healthy=True, parked=True, lastAttemptAt=450000)
        self.row('barcelona', healthy=True, parked=True, province='Barcelona',
                 lastAttemptAt=700000, grantIndex=1)
        self.live(*self.controller.proxy_order)
        self.assertEqual(self.controller.acquire_turn('madrid', 600, 30, 'Madrid')['province'], 'Barcelona')
        self.assertEqual(self.controller.acquire_preparation('madrid', 600, 5)['province'], 'Barcelona')
        previous = self.controller.saved_statuses['madrid']
        self.controller.report('madrid', {**previous, 'preparingAt': None,
                                         'phase': 'menu', 'warmUntil': 1600000})
        denied = self.controller.acquire_turn('madrid', 600, 30, 'Barcelona')
        self.assertEqual(denied, {'granted': False, 'retryAt': 1050000})
        self.assertEqual(self.controller.next_province(), 'Barcelona')

    def test_urgent_preparation_does_not_count_menus_cooling_beyond_its_lead(self):
        write_location(self.controller.directory, 'alternate')
        self.controller.proxy_order = ['incoming', 'cooling']
        self.row('incoming', healthy=True)
        self.row('cooling', healthy=True, parked=True, lastAttemptAt=990000,
                 lastCheck=995000, grantIndex=2)
        self.live('incoming', 'cooling')
        self.assertEqual(self.controller.preparation_province('incoming', 1000000, 300), 'Madrid')
        self.assertEqual(self.controller.preparation_province('incoming', 1000000, 30), 'Barcelona')

    def test_wrong_city_rechecks_local_schedule_before_its_own_cooldown_ends(self):
        write_location(self.controller.directory, 'alternate')
        self.controller.proxy_order = ['madrid', 'barcelona']
        self.row('madrid', healthy=True, parked=True, lastAttemptAt=990000, grantIndex=1)
        self.row('barcelona', healthy=True, parked=True, province='Barcelona')
        self.live('madrid', 'barcelona')
        denied = self.controller.acquire_turn('madrid', 300, 30, 'Madrid')
        self.assertLessEqual(denied['retryAt'], 1005000)
        self.assertEqual(self.controller.saved_statuses['madrid']['lastAttemptAt'], 990000)

    def test_sleeping_ready_worker_does_not_block_an_awake_eligible_peer(self):
        self.controller.proxy_order = ['sleeping', 'awake']
        self.row('sleeping', healthy=True, parked=True, nextCheckAt=1030000)
        self.row('awake', healthy=True, parked=True, nextCheckAt=1000000, grantIndex=2)
        self.live('sleeping', 'awake')
        self.assertTrue(self.controller.acquire_turn('awake', 300, 30, 'Madrid')['granted'])

    def test_ready_report_cannot_reserve_a_turn_indefinitely_without_claiming_it(self):
        self.controller.proxy_order = ['silent', 'responding']
        self.row('silent', healthy=True, parked=True, nextCheckAt=999000)
        self.row('responding', healthy=True, parked=True, nextCheckAt=999000, grantIndex=2)
        self.live('silent', 'responding')
        self.assertFalse(self.controller.acquire_turn('responding', 300, 30, 'Madrid')['granted'])
        with patch('proxy_monitor.time.time', return_value=1005):
            self.assertTrue(self.controller.acquire_turn('responding', 300, 30, 'Madrid')['granted'])
            self.assertFalse(self.controller.acquire_turn('silent', 300, 30, 'Madrid')['granted'])

    def test_a_silent_preferred_city_cannot_block_a_responding_other_city(self):
        write_location(self.controller.directory, 'alternate')
        self.controller.proxy_order = ['silent', 'responding']
        self.row('silent', healthy=True, parked=True)
        self.row('responding', healthy=True, parked=True, province='Barcelona')
        self.live('silent', 'responding')
        self.assertFalse(self.controller.acquire_turn('responding', 300, 30, 'Barcelona')['granted'])
        with patch('proxy_monitor.time.time', return_value=1005):
            self.assertEqual(self.controller.acquire_turn('responding', 300, 30, 'Barcelona'),
                             {'granted': True, 'province': 'Barcelona'})
        self.assertEqual(self.controller.next_province(), 'Madrid')

    def test_expired_priority_reservation_does_not_shorten_endpoint_cooldown(self):
        self.controller.proxy_order = ['cooling']
        self.row('cooling', healthy=True, parked=True, lastAttemptAt=990000)
        self.live('cooling')
        self.controller.ready_wait_started = 900000
        self.assertFalse(self.controller.acquire_turn('cooling', 300, 30, 'Madrid')['granted'])

    def test_adaptive_pacing_slows_for_lost_capacity_and_recovers_with_healthy_proxies(self):
        self.controller.adaptive_pacing = True
        tags = [f'healthy-{index}' for index in range(10)]
        self.controller.proxy_order = tags
        for tag in tags:
            self.row(tag, healthy=True, parked=True)
        self.live(*tags)
        self.assertEqual(self.controller.target_pool_gap(1000000, 300), 30)
        for tag in tags[:2]:
            self.controller.saved_statuses[tag]['retryAt'] = 1300000
        self.assertEqual(self.controller.target_pool_gap(1000000, 300), 37.5)
        for tag in tags[:2]:
            self.controller.saved_statuses[tag]['retryAt'] = None
        self.assertEqual(self.controller.target_pool_gap(1000000, 300), 30)

    def test_scarce_pool_spaces_successful_checks_and_preserves_healthy_priority(self):
        self.controller.adaptive_pacing = True
        tags = [f'healthy-{index}' for index in range(6)]
        self.controller.proxy_order = tags
        for tag in tags:
            self.row(tag, healthy=True, parked=True)
        self.row(tags[0], healthy=True, parked=True, lastAttemptAt=990000, lastCheck=995000, grantIndex=1)
        self.live(*tags)
        denied = self.controller.acquire_turn(tags[-1], 300, 30, 'Madrid')
        self.assertEqual(denied, {'granted': False, 'retryAt': 1040000})
        with patch('proxy_monitor.time.time', return_value=1040):
            self.assertFalse(self.controller.acquire_turn(tags[-1], 300, 30, 'Madrid')['granted'])
            self.assertTrue(self.controller.acquire_turn(tags[1], 300, 30, 'Madrid')['granted'])
            self.assertFalse(self.controller.acquire_turn(tags[0], 300, 30, 'Madrid')['granted'])
        self.controller.report(tags[1], {**self.controller.saved_statuses[tags[1]],
                                        'pendingAt': None, 'kind': 'no_slots', 'lastCheck': 1041000})
        with patch('proxy_monitor.time.time', return_value=1089):
            self.assertFalse(self.controller.acquire_turn(tags[2], 300, 30, 'Madrid')['granted'])
        with patch('proxy_monitor.time.time', return_value=1090):
            self.assertTrue(self.controller.acquire_turn(tags[2], 300, 30, 'Madrid')['granted'])

    def test_failed_endpoint_keeps_its_retry_and_rotation_moves_on(self):
        self.controller.adaptive_pacing = True
        self.controller.proxy_order = ['failed', 'weak', 'healthy']
        self.row('failed', healthy=True, lastAttemptAt=970000, grantIndex=4,
                 kind='attention', message='Monitoring paused: ICP rejected the request.', retryAt=1270000)
        self.row('weak', parked=True)
        self.row('healthy', healthy=True, parked=True)
        self.live(*self.controller.proxy_order)
        # The failed endpoint is cooling down; the next endpoint after it in the
        # rotation takes the turn instead of the previously preferred healthy one.
        self.assertTrue(self.controller.acquire_turn('weak', 300, 30, 'Madrid')['granted'])
        self.assertEqual(self.controller.acquire_turn('failed', 300, 30, 'Madrid')['retryAt'], 1270000)
        with patch('proxy_monitor.time.time', return_value=1030):
            self.controller.report('weak', {**self.controller.saved_statuses['weak'], 'pendingAt': None,
                                            'kind': 'no_slots', 'lastCheck': 1030000})
        with patch('proxy_monitor.time.time', return_value=1060):
            self.assertTrue(self.controller.acquire_turn('healthy', 300, 30, 'Madrid')['granted'])

    def test_slow_check_blocks_overlap_and_result_deadline_survives_restart(self):
        self.controller.proxy_order = ['slow', 'healthy']
        self.row('slow', healthy=True, lastAttemptAt=960000, pendingAt=960000, grantIndex=1)
        self.row('healthy', healthy=True, parked=True)
        self.live(*self.controller.proxy_order)
        self.assertFalse(self.controller.acquire_turn('healthy', 30, 30, 'Madrid')['granted'])
        self.assertEqual(self.controller.active_flow_count(), 1)
        self.row('slow', healthy=True, kind='no_slots', lastAttemptAt=960000, lastCheck=1000000)
        self.assertEqual(self.controller.acquire_turn('healthy', 30, 30, 'Madrid')['retryAt'], 1030000)
        self.controller.report('slow', {'kind': 'checking', 'checks': 0, 'lastCheck': None})
        restored = Controller(self.controller.directory, prepare_ahead=True)
        with patch('proxy_monitor.time.time', return_value=1029.999):
            self.assertFalse(restored.acquire_turn('healthy', 30, 30, 'Madrid')['granted'])
        with patch('proxy_monitor.time.time', return_value=1030):
            self.assertTrue(restored.acquire_turn('healthy', 30, 30, 'Madrid')['granted'])

    def test_failed_request_releases_turn_without_extra_success_delay(self):
        self.row('slow', healthy=True, lastAttemptAt=955000, pendingAt=955000)
        self.row('healthy', healthy=True, parked=True)
        self.assertFalse(self.controller.acquire_turn('healthy', 30, 30, 'Madrid')['granted'])
        self.row('slow', healthy=True, kind='attention', lastAttemptAt=955000, retryAt=1300000)
        self.assertTrue(self.controller.acquire_turn('healthy', 30, 30, 'Madrid')['granted'])

    def test_latest_check_result_restores_normal_pacing_despite_older_pending_request(self):
        self.controller.adaptive_pacing = True
        self.controller.proxy_order = ['older', 'latest']
        self.row('older', healthy=True, lastAttemptAt=940000, pendingAt=940000, grantIndex=1)
        self.row('latest', healthy=True, lastAttemptAt=970000, lastCheck=990000, grantIndex=2)
        self.live(*self.controller.proxy_order)
        self.assertEqual(self.controller.target_pool_gap(1000000, 300), 50)

    def test_paced_turn_follows_rotation_and_keeps_the_adapted_gap(self):
        self.controller.adaptive_pacing = True
        self.controller.proxy_order = ['previous', 'weak', 'healthy']
        self.row('previous', healthy=True, lastAttemptAt=950000, lastCheck=955000, grantIndex=1)
        self.row('weak', parked=True)
        self.row('healthy', healthy=True, parked=True)
        self.live(*self.controller.proxy_order)
        # The endpoint after the last grant is next even when its history is weaker.
        self.assertTrue(self.controller.acquire_turn('weak', 300, 30, 'Madrid')['granted'])
        denied = self.controller.acquire_turn('healthy', 300, 30, 'Madrid')
        self.assertFalse(denied['granted'])
        # While the granted request is still pending, recovery uses the minimum 30-second gap.
        self.assertEqual(denied['retryAt'], 1030000)

    def test_recovery_can_use_healthy_other_city_before_weak_preferred_city(self):
        write_location(self.controller.directory, 'alternate')
        self.controller.proxy_order = ['failed', 'weak', 'healthy']
        self.row('failed', lastAttemptAt=970000, grantIndex=4, assignedProvince='Barcelona', retryAt=1270000)
        self.row('weak', parked=True)
        self.row('healthy', healthy=True, parked=True, province='Barcelona')
        self.live(*self.controller.proxy_order)
        self.assertEqual(self.controller.next_province(), 'Madrid')
        self.assertFalse(self.controller.acquire_turn('weak', 300, 30, 'Madrid')['granted'])
        self.assertEqual(self.controller.acquire_turn('healthy', 300, 30, 'Barcelona'),
                         {'granted': True, 'province': 'Barcelona'})
        self.assertEqual(self.controller.next_province(), 'Madrid')

    def test_recovery_respects_single_city_selection(self):
        self.controller.proxy_order = ['failed', 'weak', 'healthy']
        self.row('failed', lastAttemptAt=970000, grantIndex=4, retryAt=1270000)
        self.row('weak', parked=True)
        self.row('healthy', healthy=True, parked=True, province='Barcelona')
        self.live(*self.controller.proxy_order)
        self.assertFalse(self.controller.acquire_turn('healthy', 300, 30, 'Barcelona')['granted'])
        self.assertTrue(self.controller.acquire_turn('weak', 300, 30, 'Madrid')['granted'])

    def test_adaptive_pacing_does_not_clear_a_failed_proxy_cooldown(self):
        self.controller.adaptive_pacing = True
        self.controller.proxy_order = ['cooling']
        self.row('cooling', healthy=True, parked=True, retryAt=1300000)
        self.live('cooling')
        self.assertEqual(self.controller.target_pool_gap(1000000, 300), 50)
        self.assertEqual(self.controller.acquire_turn('cooling', 300, 30, 'Madrid'),
                         {'granted': False, 'retryAt': 1300000})


if __name__ == '__main__':
    unittest.main()
