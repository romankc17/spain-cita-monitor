import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from proxy_health import QUARANTINE_MS, quarantine_deadline, quarantine_duration_ms, recently_successful, track_reliability
from proxy_monitor import BrowserSession, Controller, next_extension_version, ready_proxy_tags, restart_not_before
from monitor_settings import reset_countdowns


class ReliabilityTest(unittest.TestCase):
    def test_each_browser_launch_gets_a_new_extension_version_even_after_code_updates(self):
        self.assertEqual(next_extension_version('0.7.0', '0.7.0'), '0.7.0.1')
        self.assertEqual(next_extension_version('0.7.0', '0.7.0.1'), '0.7.0.2')
        self.assertEqual(next_extension_version('0.8.0', '0.7.0.99'), '0.8.0.1')

    def test_extension_version_rollover_stays_within_chromes_component_limits(self):
        self.assertEqual(next_extension_version('0.7.0', '0.7.0.65535'), '0.7.1.0')
        with self.assertRaises(ValueError):
            next_extension_version('0.7.0', '0.7.0.65536')

    def test_three_distinct_failed_checks_quarantine_but_heartbeats_do_not(self):
        previous = {'checks': 0}
        for number in range(1, 4):
            attempt = number * 300000
            previous.update(lastAttemptAt=attempt, pendingAt=attempt, kind='checking')
            result = {'checks': 0, 'kind': 'attention', 'pendingAt': None,
                      'message': 'Monitoring paused: ICP page did not load within 60 seconds.'}
            result = track_reliability(previous, result, attempt + 60000)
            previous = {**previous, **result}
            repeated = track_reliability(previous, result, attempt + 61000)
            self.assertEqual(repeated['consecutiveCheckFailures'], number)
            self.assertEqual(repeated['quarantineUntil'], attempt + 60000 + QUARANTINE_MS if number == 3 else 0)

    def test_local_errors_and_post_result_tab_closures_do_not_blacklist_a_proxy(self):
        previous = {'lastAttemptAt': 100000, 'pendingAt': 100000}
        for message in ['Browser stopped or stalled; recovery scheduled',
                        'Monitoring paused: saved applicant access failed.',
                        'Monitoring paused: the local applicant bridge is unavailable.',
                        'Monitoring paused: browser state could not be restored.',
                        'Monitoring paused: local direct-check setup failed.',
                        'Monitoring paused: local API result could not be acknowledged.',
                        'Monitoring paused: local result display failed.']:
            row = track_reliability(previous, {'kind': 'attention', 'message': message}, 160000)
            self.assertEqual(row['consecutiveCheckFailures'], 0)
        row = track_reliability({**previous, 'pendingAt': None},
                               {'kind': 'attention', 'message': 'Monitoring paused: the ICP tab was closed.'}, 160000)
        self.assertEqual(row['consecutiveCheckFailures'], 0)

    def test_three_failed_preparations_quarantine_once_each_without_completed_checks(self):
        previous = {'checks': 0}
        for number in range(1, 4):
            attempt = number * 300000
            previous.update(lastPreparationAt=attempt, preparingAt=attempt, pendingAt=None, kind='checking')
            result = track_reliability(previous, {'checks': 0, 'kind': 'attention', 'preparingAt': None,
                'message': 'Monitoring paused: ICP rejected access on the procedure page.'}, attempt + 60000)
            previous = {**previous, **result}
            repeated = track_reliability(previous, result, attempt + 61000)
            self.assertEqual(repeated['consecutiveCheckFailures'], number)
            self.assertEqual(repeated['lastFailedAttemptAt'], attempt)
            self.assertEqual(repeated['checks'], 0)
            self.assertEqual(repeated['quarantineUntil'], attempt + 60000 + QUARANTINE_MS if number == 3 else 0)

    def test_preparation_local_errors_and_closed_tabs_do_not_add_strikes(self):
        previous = {'lastPreparationAt': 100000, 'preparingAt': 100000}
        for message in ['Browser stopped or stalled; recovery scheduled',
                        'Monitoring paused after a browser error. Check the ICP tab.',
                        'Monitoring paused: saved applicant access failed.',
                        'Monitoring paused: the local applicant bridge is unavailable.',
                        'Monitoring paused: browser state could not be restored.',
                        'Monitoring paused: the ICP tab was closed.']:
            with self.subTest(message=message):
                row = track_reliability(previous, {'kind': 'attention', 'message': message}, 160000)
                self.assertEqual(row['consecutiveCheckFailures'], 0)

    def test_preparation_failure_uses_its_grant_instead_of_the_previous_slot_check(self):
        previous = {'lastPreparationAt': 500000, 'preparingAt': 500000, 'pendingAt': None,
                    'lastAttemptAt': 100000, 'lastFailedAttemptAt': 100000, 'consecutiveCheckFailures': 1}
        row = track_reliability(previous, {'kind': 'attention', 'preparingAt': None,
            'message': 'Monitoring paused: ICP rejected access on the identity page.'}, 550000)
        self.assertEqual((row['consecutiveCheckFailures'], row['lastFailedAttemptAt']), (2, 500000))

    def test_slot_failure_uses_the_final_click_grant_after_successful_preparation(self):
        previous = {'lastPreparationAt': 500000, 'preparingAt': None, 'pendingAt': 600000,
                    'lastAttemptAt': 600000, 'lastFailedAttemptAt': 300000, 'consecutiveCheckFailures': 1}
        row = track_reliability(previous, {'kind': 'attention', 'pendingAt': None,
            'message': 'Monitoring paused: ICP rejected access on the result page.'}, 650000)
        self.assertEqual((row['consecutiveCheckFailures'], row['lastFailedAttemptAt']), (2, 600000))

    def test_in_progress_or_ungranted_preparation_does_not_add_a_strike(self):
        error = {'kind': 'attention', 'message': 'Monitoring paused: ICP rejected access on the province page.'}
        for previous, result in [
            ({'lastPreparationAt': 100000, 'preparingAt': 100000}, {**error, 'preparingAt': 100000}),
            ({'preparingAt': 100000}, error),
            ({'lastPreparationAt': 100000, 'preparingAt': 100000, 'lastFailedAttemptAt': 200000}, error),
        ]:
            self.assertEqual(track_reliability(previous, result, 260000)['consecutiveCheckFailures'], 0)

    def test_verified_success_resets_streak_and_stale_result_cannot_reset_it(self):
        previous = {'lastAttemptAt': 500000, 'lastCheck': 100000, 'consecutiveCheckFailures': 3,
                    'quarantineUntil': 900000}
        result = {'kind': 'no_slots', 'checks': 2, 'lastCheck': 550000}
        self.assertEqual(track_reliability(previous, result, 550000)['consecutiveCheckFailures'], 0)
        result['lastCheck'] = 100000
        self.assertEqual(track_reliability(previous, result, 550000)['consecutiveCheckFailures'], 3)

    def test_repeated_remote_failures_extend_quarantine_up_to_six_hours(self):
        previous = {'checks': 0}
        for number in range(1, 10):
            attempt = number * 40000000
            previous.update(lastAttemptAt=attempt, pendingAt=attempt, lastStart=attempt, kind='checking')
            result = track_reliability(previous, {'checks': 0, 'kind': 'attention', 'pendingAt': None,
                'message': 'Monitoring paused: ICP rejected access on the result page.'}, attempt + 1000)
            duration_minutes = [0, 0, 30, 60, 120, 240, 360, 360, 360][number - 1]
            expected = attempt + 1000 + duration_minutes * 60000 if duration_minutes else 0
            self.assertEqual(result['quarantineUntil'], expected)
            previous = {**previous, **result}

    def test_heartbeat_does_not_extend_an_existing_adaptive_quarantine(self):
        saved = {'checks': 0, 'kind': 'attention', 'lastAttemptAt': 100000,
                 'lastFailedAttemptAt': 100000, 'consecutiveCheckFailures': 6,
                 'quarantineUntil': 100000 + 240 * 60000,
                 'message': 'Monitoring paused: ICP rejected access on the result page.'}
        for now in (200000, 300000, 400000):
            result = track_reliability(saved, saved, now)
            self.assertEqual(result['quarantineUntil'], saved['quarantineUntil'])
            self.assertEqual(result['consecutiveCheckFailures'], 6)

    def test_explicit_quarantine_reset_survives_later_heartbeats(self):
        previous = {'checks': 0, 'kind': 'attention', 'lastAttemptAt': 100000,
                    'lastFailedAttemptAt': 100000, 'consecutiveCheckFailures': 6,
                    'quarantineUntil': 100000 + 240 * 60000, 'quarantineResetAt': 1000}
        result = track_reliability(previous, {**previous, 'quarantineResetAt': 1001, 'retryAt': None}, 200000)
        self.assertEqual((result['consecutiveCheckFailures'], result['lastFailedAttemptAt'], result['quarantineUntil']), (0, 0, 0))
        heartbeat = track_reliability(result, result, 300000)
        self.assertEqual((heartbeat['consecutiveCheckFailures'], heartbeat['quarantineUntil']), (0, 0))

    def test_saved_quarantine_upgrade_uses_the_failure_time_and_never_slides(self):
        saved = {'consecutiveCheckFailures': 5, 'lastFailedAttemptAt': 100000,
                 'quarantineUntil': 100000 + QUARANTINE_MS}
        deadline = quarantine_deadline(saved)
        self.assertEqual(deadline, 100000 + 120 * 60000)
        saved['quarantineUntil'] = deadline
        self.assertEqual(quarantine_deadline(saved), deadline)
        saved['quarantineUntil'] = deadline + 60000
        self.assertEqual(quarantine_deadline(saved), deadline + 60000)

    def test_quarantine_upgrade_does_not_invent_a_missing_failure(self):
        self.assertEqual(quarantine_deadline({'consecutiveCheckFailures': 2, 'lastFailedAttemptAt': 100000}), 0)
        self.assertEqual(quarantine_deadline({'consecutiveCheckFailures': 8}), 0)
        self.assertEqual(quarantine_duration_ms(1000000), 360 * 60000)

    def test_verified_success_clears_adaptive_quarantine_and_its_upgrade(self):
        previous = {'lastAttemptAt': 1000000, 'lastCheck': 100000, 'consecutiveCheckFailures': 8,
                    'lastFailedAttemptAt': 900000, 'quarantineUntil': 900000 + 360 * 60000}
        result = track_reliability(previous, {'kind': 'no_slots', 'checks': 2, 'lastCheck': 1005000}, 1005000)
        self.assertEqual((result['consecutiveCheckFailures'], result['quarantineUntil'], quarantine_deadline(result)), (0, 0, 0))

    def test_recent_success_priority_expires_and_excludes_recent_failures(self):
        row = {'checks': 1, 'lastCheck': 100000}
        self.assertTrue(recently_successful(row, 200000))
        self.assertFalse(recently_successful(row, 4000000))
        self.assertFalse(recently_successful({**row, 'consecutiveCheckFailures': 1}, 200000))
        self.assertTrue(recently_successful({**row, 'failures': 1, 'kind': 'attention',
                                            'message': 'Browser stopped or stalled; recovery scheduled'}, 200000))


class SchedulingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.controller = Controller(self.root)
        self.controller.proxy_order = ['unproven', 'healthy']
        self.controller.saved_statuses = {
            'unproven': {'checks': 0, 'kind': 'checking'},
            'healthy': {'checks': 1, 'kind': 'no_slots', 'lastCheck': 600000}}

    def test_rotation_ignores_recent_success_and_advances_past_the_last_grant(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.assertEqual(self.controller.next_ready_proxy(1000000, 300), 'unproven')
            self.controller.saved_statuses['unproven'].update(grantIndex=4, lastAttemptAt=950000)
            self.assertEqual(self.controller.next_ready_proxy(1000000, 300), 'healthy')

    def test_busy_healthy_proxy_does_not_block_other_work(self):
        self.controller.saved_statuses['healthy']['pendingAt'] = 900000
        with patch('proxy_monitor.time.time', return_value=1000):
            self.assertEqual(self.controller.next_ready_proxy(1000000, 300), 'unproven')

    def test_unreported_browser_cannot_hold_up_reported_worker(self):
        sessions = [Mock(tag=tag, process=Mock()) for tag in ['unproven', 'healthy']]
        for session in sessions:
            session.process.poll.return_value = None
        self.controller.statuses['healthy'] = {'running': True}
        self.controller.ready_tags = ready_proxy_tags(sessions, self.controller)
        self.controller.saved_statuses['healthy']['grantIndex'] = 4
        with patch('proxy_monitor.time.time', return_value=1000):
            self.assertEqual(self.controller.next_ready_proxy(1000000, 300), 'healthy')

    def test_quarantine_survives_restart_and_round_reset_and_expires(self):
        tag = 'healthy'
        for index, now in enumerate([1000, 1400, 1800], start=1):
            with patch('proxy_monitor.time.time', return_value=now):
                self.controller.report(tag, {'checks': 1, 'kind': 'checking',
                                            'lastAttemptAt': now * 1000, 'pendingAt': now * 1000})
                self.controller.report(tag, {'checks': 1, 'kind': 'attention', 'pendingAt': None,
                                            'message': 'Monitoring paused: ICP rejected access on the province page.'})
        restored = Controller(self.root)
        restored.proxy_order = [tag]
        with patch('proxy_monitor.time.time', return_value=1900):
            reset_countdowns(self.root)
            restored.report(tag, restored.saved_statuses[tag])
            self.assertFalse(restored.acquire_turn(tag, 300, 30)['granted'])
            self.assertEqual(restored.saved_statuses[tag]['consecutiveCheckFailures'], 3)
            self.assertGreaterEqual(restart_not_before(restored.saved_statuses[tag], 300), 3600)
        with patch('proxy_monitor.time.time', return_value=3601):
            self.assertTrue(restored.acquire_turn(tag, 300, 30)['granted'])

    def test_startup_backoff_survives_runner_restart(self):
        self.controller.saved_statuses['proxy.example:10001'] = {'checks': 0, 'kind': 'attention', 'failures': 3}
        session = BrowserSession('http://user:password@proxy.example:10001', Path('/browser'),
                                 self.root, 300, self.controller)
        with patch('proxy_monitor.time.time', return_value=1000):
            session.recover('Browser stopped or stalled; recovery scheduled')
        self.assertGreaterEqual(self.controller.saved_statuses[session.tag]['retryAt'], 2800000)


if __name__ == '__main__':
    unittest.main()
