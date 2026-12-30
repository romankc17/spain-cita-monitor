import json
import logging
import signal
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch, Mock
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from notification_bridge import make_server
from proxy_monitor import ApiCheckError, BrowserSession, Controller, ManualCheckController, RepeatedResultFilter, StatusHandler, browser_restart_required, browser_turn_finished, pool_gap, release_idle_browser, restart_not_before, worker_stalled, write_health
from monitor_settings import browser_request_path, quarantine_reset_path, request_quarantine_reset, reset_countdowns, set_proxy_disabled, try_manual_check, write_location
from proxy_monitor import (cleanup_crashpad_handlers, disable_chrome_translate, recover_unresponsive_browser, run_monitor,
                             SharedBrowserSession, tiled_window_flags)


class PlaywrightResultTest(unittest.IsolatedAsyncioTestCase):
    async def test_new_document_on_menu_url_reports_one_result_to_dashboard(self):
        from monitor_dashboard import snapshot
        from playwright_monitor import ContextWorker, ORIGIN
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            controller = Controller(root, prepare_ahead=True, shared_browser=True)
            tag = 'isp.decodo.com:10004'
            session = BrowserSession('http://user:secret@isp.decodo.com:10004', Path('/browser'),
                                     root, 30, controller, 'Madrid', tag=tag)
            worker = ContextWorker([session])
            worker.page = Mock(url=f'{ORIGIN}/icpplustiem/acValidarEntrada')
            worker.started = worker.prepared = 0
            controller.report(tag, {'checks': 1, 'kind': 'checking', 'phase': 'result', 'province': 'Madrid'})
            worker.messages.put_nowait(('new-document', {'url': worker.page.url,
                'message': {'type': 'page', 'phase': 'menu', 'kind': 'no_slots'}}))
            await worker.follow_pages()
            health = write_health(controller, [session], 'Madrid', 30, browser=[worker])
            state = snapshot(root, health)
            self.assertEqual(state['completed'], 2)
            self.assertEqual([e['title'] for e in state['successfulChecks']], ['No appointments available'])


class RoundRobinTest(unittest.TestCase):
    def test_restart_does_not_replay_old_rejection_or_reschedule_saved_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reset_countdowns(root)
            controller = Controller(root)
            controller.report('first', {'kind': 'checking', 'checks': 1, 'preparingAt': 123})
            controller.report('first', {'kind': 'attention', 'checks': 1,
                'message': 'Monitoring paused: ICP rejected access on the procedure page.'})
            restored = Controller(root)
            session = Mock(tag='first', reset_applied_at=0, failures=2, next_start=999)
            with patch.object(restored, 'report', wraps=restored.report) as report:
                restored.sync_countdown_reset([session])
                report.assert_not_called()
            self.assertEqual((session.failures, session.next_start), (2, 999))
            self.assertGreater(restored.site_pause_until(), 0)
            self.assertEqual(session.reset_applied_at, restored.saved_statuses['first']['resetAppliedAt'])

    def test_rotation_ignores_recent_success_and_quarantine_leaves_the_queue(self):
        now = 200000
        with patch('proxy_monitor.time.time', return_value=now):
            self.controller.proxy_order = ['unknown', 'older', 'healthy', 'failed', 'proven', 'quarantined']
            self.controller.saved_statuses.update({
                'healthy': {'checks': 1, 'lastCheck': (now - 60) * 1000},
                'proven': {'checks': 1, 'lastCheck': (now - 6 * 3600) * 1000},
                'older': {'checks': 1, 'lastCheck': (now - 25 * 3600) * 1000},
                'failed': {'checks': 1, 'lastCheck': (now - 5 * 3600) * 1000, 'consecutiveCheckFailures': 1},
                'quarantined': {'checks': 1, 'lastCheck': (now - 5 * 3600) * 1000, 'quarantineUntil': (now + 5) * 1000},
            })
            # A recent success no longer jumps the queue; only quarantine is skipped.
            self.assertEqual(self.controller.resource_order(), ['unknown', 'older', 'healthy', 'failed', 'proven'])
            self.assertEqual(self.controller.scheduling_order(), ['unknown', 'older', 'healthy', 'failed', 'proven'])

    def test_single_rate_limit_quarantines_only_that_proxy_across_restart(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            root = Path(directory)
            controller = Controller(root, prepare_ahead=True)
            controller.report('first', {'checks': 0, 'kind': 'checking', 'preparingAt': 998000,
                                        'lastPreparationAt': 998000})
            controller.report('first', {'checks': 0, 'kind': 'attention',
                'message': 'Monitoring paused: ICP returned 429 Too Many Requests on the information page. Check the tab.'})
            restored = Controller(root, prepare_ahead=True)
            self.assertEqual(restored.site_pause_until(), 0)
            self.assertEqual(restored.saved_statuses['first']['quarantineUntil'], 2800000)
            with patch('proxy_monitor.time.time', return_value=1030):
                self.assertTrue(restored.acquire_preparation('other', 30, 30)['granted'])
            with patch('proxy_monitor.time.time', return_value=1000):
                denied = restored.acquire_turn('first', 30, 30, 'Madrid')
            self.assertFalse(denied['granted'])
            self.assertGreaterEqual(denied['retryAt'], 2800000)

    def test_repeated_rate_limits_only_quarantine_those_proxies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch('proxy_monitor.time.time', return_value=1000):
                controller = Controller(root, prepare_ahead=True)
                for tag in ('first', 'second', 'third'):
                    controller.report(tag, {'checks': 0, 'kind': 'checking', 'preparingAt': 998000,
                                            'lastPreparationAt': 998000})
                    controller.report(tag, {'checks': 0, 'kind': 'attention',
                        'message': 'Monitoring paused: ICP returned 429 Too Many Requests on the information page. Check the tab.'})
                    self.assertEqual(controller.site_pause_until(), 0)
                    self.assertEqual(controller.saved_statuses[tag]['quarantineUntil'], 2800000)
            restored = Controller(root, prepare_ahead=True)
            with patch('proxy_monitor.time.time', return_value=1000):
                self.assertTrue(restored.can_start_browser('fourth', []))
                with patch('proxy_monitor.time.time', return_value=1030):
                    self.assertTrue(restored.acquire_preparation('fourth', 30, 30)['granted'])

    def test_first_site_rejection_pauses_both_grants_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            root = Path(directory)
            controller = Controller(root, prepare_ahead=True)
            controller.report('first', {'checks': 0, 'kind': 'checking', 'preparingAt': 998000})
            controller.report('first', {'checks': 0, 'kind': 'attention',
                'message': 'Monitoring paused: ICP rejected access on the procedure page.'})
            restored = Controller(root, prepare_ahead=True)
            expected = {'granted': False, 'retryAt': 1300000}
            self.assertEqual(restored.acquire_preparation('fourth', 30, 30), expected)
            self.assertEqual(restored.acquire_turn('fourth', 30, 30, 'Madrid'), expected)
            self.assertFalse(restored.can_start_browser('fourth', []))

    def test_direct_and_form_rejections_with_support_ids_count_toward_the_site_pause(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            controller = Controller(Path(directory), prepare_ahead=True)
            messages = [
                'Monitoring paused: ICP rejected the direct availability request. '
                'Support ID: 6677429521898476351. Recovery is scheduled.',
                'Monitoring paused: ICP rejected access on the information page. '
                'Support ID: 6677429521898476352. Check the tab.',
                'Monitoring paused: ICP rejected the direct availability request. Recovery is scheduled.',
            ]
            for tag, message in zip(('first', 'second', 'third'), messages):
                controller.report(tag, {'checks': 0, 'kind': 'checking', 'pendingAt': 999000})
                controller.report(tag, {'checks': 0, 'kind': 'attention', 'message': message})
            self.assertEqual(controller.site_pause_until(), 1300000)
            self.assertIn('Support ID: 6677429521898476351.', controller.saved_statuses['first']['message'])
            with patch('proxy_monitor.time.time', return_value=1400):
                controller.report('fourth', {'checks': 0, 'kind': 'checking', 'pendingAt': 1399000})
                controller.report('fourth', {'checks': 0, 'kind': 'attention',
                    'message': 'Monitoring paused: ICP rejected the direct availability request. '
                               'Support ID: PRIVATE_APPLICANT. Recovery is scheduled.'})
            self.assertEqual(controller.site_pause_until(), 1300000)
            self.assertNotIn('siteRejectedAt', controller.saved_statuses['fourth'])

    def test_unproven_endpoints_share_browser_slots_and_preparation_flows(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.controller.prepare_ahead = True
            self.controller.proxy_order = ['productive', 'weak1', 'weak2', 'weak3', 'new']
            self.controller.saved_statuses['productive'] = {
                'checks': 1, 'kind': 'no_slots', 'lastCheck': 1000000, 'pendingAt': 999000}
            sessions = [Mock(process=Mock()) for _ in range(4)]
            # Productive peers no longer reserve spare browser or preparation places.
            self.assertTrue(self.controller.can_start_browser('new', sessions))
            self.controller.report('weak1', {'checks': 0, 'kind': 'checking', 'preparingAt': 990000})
            self.assertTrue(self.controller.acquire_preparation('weak2', 300, 5)['granted'])
            self.controller.report('weak2', {'checks': 0, 'kind': 'checking', 'preparingAt': 990001})
            with patch('proxy_monitor.time.time', return_value=1005):
                self.assertTrue(self.controller.acquire_preparation('weak3', 300, 5)['granted'])
            self.assertEqual(self.controller.active_flow_count(), 3)

    def test_quarantine_reset_is_persistent_selected_and_waits_for_active_checks(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            root = Path(directory)
            rows = {
                tag: {'checks': 0, 'kind': 'attention', 'consecutiveCheckFailures': 3,
                      'lastFailedAttemptAt': 900000, 'quarantineUntil': 2000000,
                      'retryAt': 2000000, 'failures': 3}
                for tag in ('first', 'second', 'stale')
            }
            rows['second'].update(kind='checking', pendingAt=900000)
            rows['stale'].update(kind='checking', preparingAt=900000)
            (root / 'status.json').write_text(json.dumps(rows))
            controller = Controller(root)
            controller.statuses['second'] = rows['second']
            sessions = [Mock(tag=tag) for tag in ('first', 'second', 'stale')]
            with patch('monitor_settings.time.time', return_value=1000):
                for tag in ('first', 'second', 'stale'):
                    request_quarantine_reset(root, tag)
            controller.sync_quarantine_resets(sessions)
            first = controller.saved_statuses['first']
            self.assertEqual((first['quarantineUntil'], first['consecutiveCheckFailures'], first['lastFailedAttemptAt']), (0, 0, 0))
            self.assertIsNone(first['retryAt'])
            self.assertEqual((first['failures'], sessions[0].failures), (0, 0))
            self.assertFalse(quarantine_reset_path(root, 'first').exists())
            self.assertEqual(controller.saved_statuses['second']['quarantineUntil'], 2000000)
            self.assertTrue(quarantine_reset_path(root, 'second').exists())
            stale = controller.saved_statuses['stale']
            self.assertEqual((stale['quarantineUntil'], stale['preparingAt'], stale['retryAt']), (0, None, None))
            self.assertFalse(quarantine_reset_path(root, 'stale').exists())
            restored = Controller(root)
            restored.report('first', restored.saved_statuses['first'])
            self.assertEqual(restored.saved_statuses['first']['quarantineUntil'], 0)

    def test_new_session_reliability_reset_preserves_history_and_other_endpoints(self):
        self.controller.saved_statuses['first'] = {'checks': 4, 'kind': 'attention',
            'consecutiveCheckFailures': 3, 'lastFailedAttemptAt': 900000,
            'quarantineUntil': 2000000, 'retryAt': 2000000, 'failures': 3}
        self.controller.saved_statuses['second'] = {'checks': 1, 'kind': 'attention',
            'consecutiveCheckFailures': 2, 'quarantineUntil': 2000000, 'retryAt': 2000000}
        session = BrowserSession('http://user:secret@pr.oxylabs.io:7777', Path('/browser'),
                                 self.directory, 300, self.controller, tag='first')
        session.reset_session_reliability(1000000)
        first = self.controller.saved_statuses['first']
        self.assertEqual((first['checks'], first['quarantineUntil'], first['consecutiveCheckFailures'],
                          first['lastFailedAttemptAt'], first['failures']), (4, 0, 0, 0, 0))
        self.assertIsNone(first['retryAt'])
        self.assertEqual(first['quarantineResetAt'], 1000000)
        self.assertEqual(session.failures, 0)
        second = self.controller.saved_statuses['second']
        self.assertEqual((second['quarantineUntil'], second['retryAt']), (2000000, 2000000))

    def test_repeated_rejections_extend_the_next_pause_then_reset_after_a_quiet_period(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for now, expected_end in [(1000, 1300), (1400, 3200), (1410, 3200), (5100, 5400)]:
                with patch('proxy_monitor.time.time', return_value=now):
                    controller = Controller(root)
                    for tag in ('first', 'second', 'third'):
                        controller.report(tag, {'checks': 0, 'kind': 'checking', 'pendingAt': now * 1000})
                        controller.report(tag, {'checks': 0, 'kind': 'attention',
                                                'message': 'Monitoring paused: ICP rejected access on the menu page.'})
                    self.assertEqual(Controller(root).site_pause_until(), expected_end * 1000)

    def test_manual_check_grants_once_without_blocking_other_proxy_turns(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            root = Path(directory)
            manual_root = root / 'isolated'
            manual_root.mkdir()
            background = Controller(root)
            background.proxy_order = ['first', 'second']
            manual = ManualCheckController(manual_root)
            with try_manual_check(root, 'first') as acquired:
                self.assertTrue(acquired)
                self.assertTrue(manual.acquire_turn('first', 300, 30)['granted'])
                self.assertFalse(background.acquire_turn('first', 300, 30)['granted'])
                self.assertTrue(background.acquire_turn('second', 300, 30)['granted'])
            with patch('proxy_monitor.time.time', return_value=1400):
                self.assertFalse(manual.acquire_turn('first', 300, 30)['granted'])
                self.assertTrue(background.acquire_turn('first', 300, 30)['granted'])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.controller = Controller(self.directory)
        self.controller.proxy_order = ['first', 'second', 'third']

    def tearDown(self):
        self.temp.cleanup()

    def test_requests_cannot_jump_ahead_of_round_robin_order(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.assertFalse(self.controller.acquire_turn('third', 300, 30)['granted'])
            self.assertTrue(self.controller.acquire_turn('first', 300, 30)['granted'])
            self.assertFalse(self.controller.acquire_turn('second', 300, 30)['granted'])
        with patch('proxy_monitor.time.time', return_value=1030):
            self.assertTrue(self.controller.acquire_turn('second', 300, 30)['granted'])
        restored = Controller(self.directory)
        restored.proxy_order = self.controller.proxy_order
        with patch('proxy_monitor.time.time', return_value=1060):
            self.assertTrue(restored.acquire_turn('third', 300, 30)['granted'])

    def test_busy_disabled_and_unready_ports_do_not_stall_the_round(self):
        self.controller.proxy_order = ['first', 'unready', 'second', 'third']
        self.controller.ready_tags = {'first', 'second', 'third'}
        self.controller.report('first', {'checks': 0, 'kind': 'checking', 'pendingAt': 969000})
        set_proxy_disabled(self.directory, 'second', True)
        with patch('proxy_monitor.time.time', return_value=1000):
            self.assertTrue(self.controller.acquire_turn('third', 300, 30)['granted'])

    def test_pool_gap_stays_thirty_seconds_for_any_pool_size(self):
        self.assertEqual([pool_gap(300, size) for size in (1, 5, 10, 70)], [30] * 4)

    def test_turns_rotate_across_ready_proxies_with_a_thirty_second_gap(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = Controller(Path(directory), prepare_ahead=True)
            tags = ['p1', 'p2', 'p3', 'p4']
            controller.proxy_order = list(tags)
            controller.ready_tags = set(tags)

            def stage(tag):
                previous = controller.saved_statuses.get(tag, {})
                controller.report(tag, {**previous, 'checks': previous.get('checks', 0), 'running': True,
                    'kind': 'checking', 'pendingAt': None, 'preparingAt': None, 'province': 'Madrid',
                    'phase': 'menu', 'warmUntil': 10**16})

            now = 1000.0
            for tag in tags:
                with patch('proxy_monitor.time.time', return_value=now):
                    stage(tag)
            for index in range(8):
                expected = tags[index % len(tags)]
                with patch('proxy_monitor.time.time', return_value=now):
                    # Only the next endpoint in rotation may take the turn.
                    self.assertFalse(controller.acquire_turn(tags[(index + 1) % len(tags)], 30, 30, 'Madrid')['granted'])
                    self.assertTrue(controller.acquire_turn(expected, 30, 30, 'Madrid')['granted'])
                with patch('proxy_monitor.time.time', return_value=now + 1):
                    controller.report(expected, {**controller.saved_statuses[expected], 'pendingAt': None,
                        'kind': 'no_slots', 'lastCheck': round((now + 1) * 1000),
                        'checks': controller.saved_statuses[expected]['checks'] + 1})
                    stage(expected)
                # A request just under 30 seconds after the last result is denied.
                with patch('proxy_monitor.time.time', return_value=now + 30.9):
                    self.assertFalse(controller.acquire_turn(expected, 30, 30, 'Madrid')['granted'])
                now += 31
            self.assertEqual(controller.saved_statuses['p1']['checks'], 2)

    def test_duplicate_result_report_logs_once_per_grant(self):
        result = {'checks': 1, 'kind': 'no_slots', 'message': 'No appointments available.',
                  'grantIndex': 1, 'lastAttemptAt': 1000}
        with self.assertLogs(level='INFO') as logs:
            self.controller.report('first', result)
            Controller(self.directory).report('first', {**result, 'grantIndex': 99, 'lastAttemptAt': 1500})
            self.controller.report('first', {**result, 'checks': 2, 'grantIndex': 2, 'lastAttemptAt': 2000})
        messages = [line for line in logs.output if 'No appointments available.' in line]
        self.assertEqual(len(messages), 2)

    def test_result_log_filter_suppresses_only_identical_consecutive_results(self):
        result_filter = RepeatedResultFilter()
        def record(message):
            return logging.LogRecord('test', logging.INFO, __file__, 1, message, (), None)
        self.assertTrue(result_filter.filter(record('[first] No appointments available.; completed checks=1')))
        self.assertFalse(result_filter.filter(record('[first] No appointments available.; completed checks=1')))
        self.assertTrue(result_filter.filter(record('[first] No appointments available.; completed checks=2')))
        self.assertTrue(result_filter.filter(record('[first] Check started')))

    def test_possible_api_result_survives_delayed_heartbeat_and_failed_browser_display(self):
        self.controller.report('first', {'checks': 2, 'kind': 'possible_slots', 'pendingAt': 1000,
                                         'message': 'Possible appointment found.'})
        for kind in ('checking', 'attention', 'no_slots'):
            self.controller.report('first', {'checks': 2, 'kind': kind, 'pendingAt': None})
            self.assertEqual(self.controller.saved_statuses['first']['kind'], 'possible_slots')
        self.controller.report('first', {'checks': 3, 'kind': 'possible_slots', 'pendingAt': None})
        self.assertEqual(self.controller.saved_statuses['first']['checks'], 3)
        self.assertIsNone(self.controller.saved_statuses['first']['pendingAt'])

    def test_reset_does_not_erase_a_new_failure_from_an_active_check(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.controller.acquire_turn('first', 300, 30)
        with patch('proxy_monitor.time.time', return_value=1010):
            reset_countdowns(self.directory)
        self.controller.report('first', {'checks': 0, 'kind': 'attention', 'pendingAt': None,
                                         'retryAt': 1600000, 'failures': 2})
        saved = self.controller.saved_statuses['first']
        self.controller.report('first', saved)
        self.assertEqual(self.controller.saved_statuses['first']['retryAt'], 1600000)

    def test_reset_cannot_release_an_active_grant_after_its_interval(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.controller.acquire_turn('first', 300, 30)
        with patch('proxy_monitor.time.time', return_value=1400):
            reset_countdowns(self.directory)
        with patch('proxy_monitor.time.time', return_value=1430):
            self.assertFalse(self.controller.acquire_turn('first', 300, 30)['granted'])

    def test_small_pool_cannot_repeat_a_port_early_even_after_reset(self):
        self.controller.proxy_order = ['first']
        with patch('proxy_monitor.time.time', return_value=1000):
            self.assertTrue(self.controller.acquire_turn('first', 300, 30)['granted'])
        self.controller.report('first', {'checks': 1, 'kind': 'no_slots', 'pendingAt': None})
        with patch('proxy_monitor.time.time', return_value=1010):
            reset_countdowns(self.directory)
        with patch('proxy_monitor.time.time', return_value=1040):
            self.assertEqual(self.controller.acquire_turn('first', 300, 30)['retryAt'], 1300000)

    def test_reset_restarts_cursor_without_resetting_city_rotation(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.controller.acquire_turn('first', 300, 30)
        self.controller.report('first', {'checks': 1, 'kind': 'no_slots', 'pendingAt': None})
        with patch('proxy_monitor.time.time', return_value=1400):
            reset_countdowns(self.directory)
        with patch('proxy_monitor.time.time', return_value=1430):
            self.assertFalse(self.controller.acquire_turn('second', 300, 30)['granted'])
            self.assertTrue(self.controller.acquire_turn('first', 300, 30)['granted'])
        self.assertEqual(self.controller.saved_statuses['first']['grantIndex'], 2)


class BrowserReuseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.controller = Controller(Path(self.temp.name))
        self.controller.proxy_order = ['near', 'far', 'warm']
        self.controller.ready_tags = set(self.controller.proxy_order)
        self.sessions = [Mock(tag=tag, process=Mock()) for tag in self.controller.proxy_order]
        for session in self.sessions:
            self.controller.report(session.tag, {'checks': 1, 'running': True, 'kind': 'no_slots',
                'lastStart': 100, 'lastAttemptAt': 200, 'lastCheck': 300})
        self.controller.saved_statuses['warm']['warmUntil'] = 10**15
        self.controller.saved_statuses['warm']['grantIndex'] = 1

    def tearDown(self):
        self.temp.cleanup()

    def test_releases_farthest_cold_browser_and_keeps_warm_menu(self):
        self.assertTrue(release_idle_browser(self.sessions, self.controller))
        self.sessions[1].retire.assert_called_once()
        self.sessions[0].retire.assert_not_called()
        self.sessions[2].retire.assert_not_called()

    def test_active_and_starting_browsers_are_never_evicted(self):
        for session in self.sessions:
            self.controller.saved_statuses[session.tag]['pendingAt'] = 200
        self.controller.saved_statuses['near'].update(pendingAt=None, kind='checking')
        self.assertFalse(release_idle_browser(self.sessions, self.controller))
        for session in self.sessions:
            session.retire.assert_not_called()

    def test_preparing_browsers_are_not_evicted_even_with_previous_results(self):
        for session in self.sessions:
            self.controller.saved_statuses[session.tag]['preparingAt'] = 500
        self.assertFalse(release_idle_browser(self.sessions, self.controller))

    def test_possible_slot_preserves_every_browser_until_normal_stop_handling(self):
        self.controller.found_proxy = 'warm'
        self.assertFalse(release_idle_browser(self.sessions, self.controller))
        for session in self.sessions:
            session.retire.assert_not_called()

    def test_full_pool_keeps_warm_browsers_when_no_cold_browser_remains(self):
        for session in self.sessions:
            self.controller.saved_statuses[session.tag]['warmUntil'] = 10**15
        self.assertFalse(release_idle_browser(self.sessions, self.controller))
        for session in self.sessions:
            session.retire.assert_not_called()

    def test_no_new_grant_can_race_browser_retirement(self):
        victim = self.sessions[1]
        def retire(_status):
            self.controller.proxy_order = [victim.tag]
            self.assertFalse(self.controller.acquire_turn(victim.tag, 300, 30)['granted'])
            victim.process = None
        victim.retire.side_effect = retire
        self.assertTrue(release_idle_browser(self.sessions, self.controller))
        self.assertNotIn(victim.tag, self.controller.ready_tags)
        self.assertFalse(self.controller.retiring_tags)

    def test_requested_browser_is_held_until_focus_acknowledged_then_for_five_minutes(self):
        path = browser_request_path(self.controller.directory, 'far')
        path.parent.mkdir()
        path.write_text(json.dumps({'requestedAt': 1000000}))
        with patch('proxy_monitor.time.time', return_value=1000):
            self.assertEqual(self.controller.requested_browser('far'), 1000000)
            self.controller.saved_statuses['near']['pendingAt'] = 900000
            self.controller.saved_statuses['warm']['pendingAt'] = 900000
            self.assertFalse(release_idle_browser(self.sessions, self.controller))
            self.controller.saved_statuses['far']['browserOpenedAt'] = 1000000
            self.assertIsNone(self.controller.requested_browser('far'))
            self.assertFalse(path.exists())
            self.assertFalse(release_idle_browser(self.sessions, self.controller))
        with patch('proxy_monitor.time.time', return_value=1301):
            self.assertTrue(release_idle_browser(self.sessions, self.controller))


class RunnerStatusTest(unittest.TestCase):
    def setUp(self):
        self.received = []
        self.server = make_server('a' * 32, port=0, send_mail=lambda *_args, **_kwargs: False)
        self.server.RequestHandlerClass = StatusHandler
        self.server.report_status = self.received.append
        self.server.acquire_turn = lambda: {'granted': True}
        self.server.acquire_preparation = lambda: {'granted': True, 'province': 'Madrid'}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def post(self, data, origin=None, token=None, path='/status'):
        request = Request(f'http://127.0.0.1:{self.server.server_address[1]}{path}',
            data=json.dumps(data).encode(), method='POST', headers={
                'Content-Type': 'application/json', 'X-ICP-Extension': 'a' * 32,
                'Origin': origin or self.server.allowed_origin,
                'Authorization': f'Bearer {token or self.server.token}'})
        try:
            with urlopen(request, timeout=3) as response:
                return response.status
        except HTTPError as error:
            return error.code

    def test_accepts_authenticated_result_categories(self):
        status = {'checks': 1, 'kind': 'no_slots', 'message': 'No appointments available.'}
        self.assertEqual(self.post(status), 200)
        self.assertEqual(self.received, [status])

    def test_rejects_status_from_an_untrusted_web_origin(self):
        self.assertEqual(self.post({'checks': 0, 'kind': 'checking'}, origin='https://example.com'), 403)
        self.assertEqual(self.received, [])

    def test_rejects_an_invalid_runner_token(self):
        self.assertEqual(self.post({'checks': 0, 'kind': 'checking'}, token='wrong'), 403)

    def test_cannot_export_applicant_details_in_status_messages(self):
        self.assertEqual(self.post({'checks': 0, 'kind': 'checking', 'nie': 'X0000000T'}), 400)
        self.assertEqual(self.received, [])

    def test_rejects_invalid_completed_check_counts(self):
        for value in (-1, True, '1'):
            with self.subTest(value=value):
                self.assertEqual(self.post({'checks': value, 'kind': 'no_slots'}), 400)

    def test_turn_requests_require_the_existing_extension_authentication(self):
        self.assertEqual(self.post({}, path='/turn'), 200)
        self.assertEqual(self.post({}, token='wrong', path='/turn'), 403)
        self.assertEqual(self.post({'interval': 1}, path='/turn'), 400)

    def test_preparation_requests_require_authentication_and_an_empty_body(self):
        self.assertEqual(self.post({}, path='/prepare'), 200)
        self.assertEqual(self.post({}, token='wrong', path='/prepare'), 403)
        self.assertEqual(self.post({'province': 'Madrid'}, path='/prepare'), 400)

    def test_direct_api_routes_require_authentication_and_propagate_duplicate_rejection(self):
        api = Mock()
        api.begin.return_value = {'granted': True}
        api.result.return_value = {'outcome': 'no_slots', 'possibleSlots': False}
        api.execute.return_value = {'outcome': 'no_slots', 'possibleSlots': False}
        self.server.api_check = api
        self.assertEqual(self.post({'province': 'Madrid'}, path='/api-attempt', token='wrong'), 403)
        api.begin.assert_not_called()
        self.assertEqual(self.post({'province': 'Madrid'}, path='/api-attempt'), 200)
        api.begin.side_effect = ApiCheckError(409, 'This check already started')
        self.assertEqual(self.post({'province': 'Madrid'}, path='/api-attempt'), 409)
        self.assertEqual(self.post({'province': 'Madrid'}, path='/api-result'), 200)
        self.assertEqual(self.post({'province': 'Madrid', 'request': {}, 'cookies': []}, path='/api-native'), 200)
        api.execute.assert_called_once_with({'province': 'Madrid', 'request': {}, 'cookies': []})
        self.assertEqual(self.received, [])

    def test_direct_api_routes_are_unavailable_on_native_or_manual_sessions(self):
        self.assertEqual(self.post({'province': 'Madrid'}, path='/api-attempt'), 404)

    def test_prepared_turn_requests_accept_only_known_provinces(self):
        self.server.acquire_turn = lambda province: {'granted': True, 'province': province}
        self.assertEqual(self.post({'preparedProvince': 'Madrid'}, path='/turn'), 200)
        self.assertEqual(self.post({'preparedProvince': 'elsewhere'}, path='/turn'), 400)
        self.assertEqual(self.post({'preparedProvince': []}, path='/turn'), 400)

    def test_preparation_status_accepts_only_valid_timestamps(self):
        self.assertEqual(self.post({'checks': 0, 'kind': 'checking', 'preparingAt': 1000}), 200)
        self.assertEqual(self.post({'checks': 0, 'kind': 'checking', 'preparingAt': 'soon'}), 400)

    def test_rejects_invalid_cooldown_timestamps(self):
        for value in ('soon', 10**1000):
            with self.subTest(value_type=type(value).__name__):
                self.assertEqual(self.post({'checks': 0, 'kind': 'attention', 'retryAt': value}), 400)

    def test_health_metadata_is_limited_to_known_phases_and_valid_timestamps(self):
        self.assertEqual(self.post({'checks': 0, 'kind': 'checking', 'phase': 'identity', 'nextCheckAt': 1000}), 200)
        self.assertEqual(self.post({'checks': 0, 'kind': 'checking', 'phase': 'arbitrary page text'}), 400)
        self.assertEqual(self.post({'checks': 0, 'kind': 'checking', 'nextCheckAt': 'soon'}), 400)
        self.assertEqual(self.post({'checks': 1, 'kind': 'no_slots', 'warmUntil': 1000}), 200)
        self.assertEqual(self.post({'checks': 1, 'kind': 'no_slots', 'warmUntil': 'soon'}), 400)


class PrepareAheadTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.controller = Controller(self.directory, prepare_ahead=True)
        self.controller.proxy_order = ['first', 'second']

    def tearDown(self):
        self.temp.cleanup()

    def park(self, tag, now, province='Madrid'):
        previous = self.controller.saved_statuses.get(tag, {})
        self.controller.report(tag, {**previous, 'checks': previous.get('checks', 0),
            'running': True, 'kind': 'checking', 'pendingAt': None, 'preparingAt': None,
            'province': province, 'phase': 'menu', 'warmUntil': now + 600000})

    def test_prepares_during_cooldown_but_submits_only_when_the_check_is_due(self):
        self.controller.report('first', {'checks': 1, 'running': True, 'kind': 'no_slots',
            'lastCheck': 990000, 'lastAttemptAt': 970000})
        with patch('proxy_monitor.time.time', return_value=1000):
            self.assertEqual(self.controller.acquire_preparation('first', 300, 30),
                             {'granted': False, 'retryAt': 1005000})
        with patch('proxy_monitor.time.time', return_value=1005):
            self.assertTrue(self.controller.acquire_preparation('first', 300, 30)['granted'])
            self.park('first', 1005000)
            self.assertEqual(self.controller.acquire_turn('first', 300, 30, 'Madrid'),
                             {'granted': False, 'retryAt': 1270000})
        with patch('proxy_monitor.time.time', return_value=1270):
            self.assertTrue(self.controller.acquire_turn('first', 300, 30, 'Madrid')['granted'])
        self.assertEqual(self.controller.saved_statuses['first']['checks'], 1)

    def test_preparation_does_not_consume_check_grants_or_rotate_cities(self):
        write_location(self.directory, 'alternate')
        self.controller.report('first', {'checks': 0, 'kind': 'checking', 'running': True})
        with patch('proxy_monitor.time.time', return_value=1000):
            first = self.controller.acquire_preparation('first', 300, 30)
            saved = self.controller.saved_statuses['first']
            self.assertEqual(first['province'], 'Madrid')
            self.assertNotIn('lastAttemptAt', saved)
            self.assertNotIn('grantIndex', saved)
            self.assertIsNone(saved['pendingAt'])
        with patch('proxy_monitor.time.time', return_value=1030):
            self.assertEqual(self.controller.acquire_preparation('second', 300, 30)['province'], 'Barcelona')
        self.assertEqual(self.controller.next_province(), 'Madrid')

    def test_alternating_menus_wait_for_their_city_and_submit_without_rebuilding(self):
        write_location(self.directory, 'alternate')
        with patch('proxy_monitor.time.time', return_value=1000):
            self.park('first', 1000000, 'Madrid')
            self.park('second', 1000000, 'Barcelona')
            denied = self.controller.acquire_turn('second', 300, 30, 'Barcelona')
            self.assertFalse(denied['granted'])
            self.assertNotIn('province', denied)
            self.assertTrue(self.controller.acquire_turn('first', 300, 30, 'Madrid')['granted'])
            self.controller.report('first', {'checks': 1, 'kind': 'no_slots', 'lastCheck': 1002000})
        with patch('proxy_monitor.time.time', return_value=1032):
            self.assertTrue(self.controller.acquire_turn('second', 300, 30, 'Barcelona')['granted'])
        self.assertNotIn('lastPreparationAt', self.controller.saved_statuses['second'])

    def test_alternating_preparation_ignores_offline_failed_and_expired_menus(self):
        write_location(self.directory, 'alternate')
        self.controller.ready_tags = {'failed', 'expired', 'new'}
        with patch('proxy_monitor.time.time', return_value=1000):
            self.park('offline', 1000000, 'Madrid')
            self.park('failed', 1000000, 'Madrid')
            self.controller.saved_statuses['failed']['retryAt'] = 2000000
            self.park('expired', 300000, 'Madrid')
            self.assertEqual(self.controller.acquire_preparation('new', 300, 30)['province'], 'Madrid')

    def test_single_surviving_proxy_prepares_the_other_city_after_its_check(self):
        write_location(self.directory, 'alternate')
        self.controller.ready_tags = {'first'}
        with patch('proxy_monitor.time.time', return_value=1000):
            self.park('first', 1000000, 'Madrid')
            self.assertTrue(self.controller.acquire_turn('first', 300, 30, 'Madrid')['granted'])
        with patch('proxy_monitor.time.time', return_value=1030):
            self.park('first', 1030000, 'Madrid')
            correction = self.controller.acquire_turn('first', 300, 30, 'Madrid')
            self.assertEqual(correction, {'granted': False, 'retryAt': 1031000, 'province': 'Barcelona'})
            self.assertEqual(self.controller.acquire_preparation('first', 300, 30)['province'], 'Barcelona')
            self.park('first', 1030000, 'Barcelona')
            self.assertEqual(self.controller.acquire_turn('first', 300, 30, 'Barcelona')['retryAt'], 1300000)
        with patch('proxy_monitor.time.time', return_value=1300):
            self.assertTrue(self.controller.acquire_turn('first', 300, 30, 'Barcelona')['granted'])

    def test_missing_city_restages_one_menu_when_neither_city_can_check_yet(self):
        write_location(self.directory, 'alternate')
        self.controller.saved_statuses['history'] = {'checks': 1, 'grantIndex': 1, 'running': False}
        with patch('proxy_monitor.time.time', return_value=1000):
            self.park('first', 1000000, 'Madrid')
            self.park('second', 1000000, 'Madrid')
            for tag in ('first', 'second'):
                self.controller.saved_statuses[tag]['lastAttemptAt'] = 990000
            self.assertNotIn('province', self.controller.acquire_turn('second', 300, 30, 'Madrid'))
            self.assertEqual(self.controller.acquire_turn('first', 300, 30, 'Madrid')['province'], 'Barcelona')
            self.assertEqual(self.controller.acquire_preparation('first', 300, 30)['province'], 'Barcelona')
            self.assertNotIn('province', self.controller.acquire_turn('second', 300, 30, 'Madrid'))

    def test_simultaneous_preparations_are_paced_and_survive_restart(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            with ThreadPoolExecutor(max_workers=4) as workers:
                results = list(workers.map(lambda tag: self.controller.acquire_preparation(tag, 300, 30),
                                          ['first', 'second', 'third', 'fourth']))
            self.assertEqual(sum(result['granted'] for result in results), 1)
        restored = Controller(self.directory, prepare_ahead=True)
        with patch('proxy_monitor.time.time', return_value=1020):
            self.assertEqual(restored.acquire_preparation('other', 300, 30)['retryAt'], 1030000)

    def test_a_completed_check_can_prepare_its_next_menu_after_short_delay(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.controller.acquire_preparation('first', 300, 30)
        self.controller.report('first', {'checks': 1, 'kind': 'no_slots', 'lastCheck': 1100000,
            'lastAttemptAt': 1080000, 'running': True, 'preparingAt': None, 'pendingAt': None, 'province': 'Madrid'})
        with patch('proxy_monitor.time.time', return_value=1101):
            self.assertEqual(self.controller.acquire_preparation('first', 300, 30),
                             {'granted': False, 'retryAt': 1115000})
        with patch('proxy_monitor.time.time', return_value=1115):
            self.assertTrue(self.controller.acquire_preparation('first', 300, 30)['granted'])
        self.assertEqual(self.controller.saved_statuses['first']['lastAttemptAt'], 1080000)

    def test_unfinished_preparation_cannot_repeat_or_receive_a_slot_turn(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.controller.acquire_preparation('first', 300, 30)
        with patch('proxy_monitor.time.time', return_value=1400):
            self.assertFalse(self.controller.acquire_preparation('first', 300, 30)['granted'])
            self.assertFalse(self.controller.acquire_turn('first', 300, 30, 'Madrid')['granted'])

    def test_granted_preparation_proxy_failure_adds_a_strike_without_a_completed_check(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.controller.acquire_preparation('first', 300, 30)
            self.controller.report('first', {'checks': 0, 'kind': 'attention', 'running': True,
                'preparingAt': None, 'retryAt': 1400000,
                'message': 'Monitoring paused: ICP page did not load within 60 seconds.'})
            self.assertEqual(self.controller.acquire_preparation('first', 300, 30)['retryAt'], 1400000)
        saved = self.controller.saved_statuses['first']
        self.assertEqual((saved['consecutiveCheckFailures'], saved['checks']), (1, 0))
        self.assertNotIn('lastAttemptAt', saved)

    def test_preparation_failure_after_a_completed_check_does_not_reclassify_that_grant(self):
        self.controller.report('first', {'checks': 1, 'kind': 'no_slots', 'running': True,
            'lastAttemptAt': 900000, 'lastCheck': 950000, 'pendingAt': None})
        with patch('proxy_monitor.time.time', return_value=1000):
            self.controller.acquire_preparation('first', 300, 30)
            self.controller.report('first', {'checks': 1, 'kind': 'attention', 'running': True,
                'lastCheck': 950000, 'preparingAt': None, 'retryAt': 1400000,
                'message': 'Monitoring paused: ICP page did not load within 60 seconds.'})
        saved = self.controller.saved_statuses['first']
        self.assertEqual((saved['checks'], saved['consecutiveCheckFailures'], saved['lastAttemptAt']),
                         (1, 1, 900000))

    def test_preparation_respects_disable_quarantine_manual_ownership_and_stop(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            set_proxy_disabled(self.directory, 'first', True)
            self.assertFalse(self.controller.acquire_preparation('first', 300, 30)['granted'])
            with try_manual_check(self.directory, 'second'):
                self.assertFalse(self.controller.acquire_preparation('second', 300, 30)['granted'])
            self.controller.saved_statuses['second'] = {'checks': 0, 'quarantineUntil': 2000000}
            self.assertFalse(self.controller.acquire_preparation('second', 300, 30)['granted'])
            self.controller.saved_statuses.clear()
            self.controller.found_proxy = 'first'
            self.assertFalse(self.controller.acquire_preparation('second', 300, 30)['granted'])

    def test_expired_or_unprepared_menus_cannot_submit_or_block_ready_proxy(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.park('first', 300000)
            self.park('second', 1000000)
            self.assertFalse(self.controller.acquire_turn('first', 300, 30, 'Madrid')['granted'])
            self.assertTrue(self.controller.acquire_turn('second', 300, 30, 'Madrid')['granted'])

    def test_city_change_requires_new_menu_without_consuming_a_grant(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.controller.acquire_preparation('first', 300, 30)
            self.park('first', 1000000)
        write_location(self.directory, 'Barcelona')
        with patch('proxy_monitor.time.time', return_value=1030):
            denied = self.controller.acquire_turn('first', 300, 30, 'Madrid')
            self.assertEqual(denied, {'granted': False, 'retryAt': 1031000, 'province': 'Barcelona'})
            self.assertEqual(self.controller.acquire_preparation('first', 300, 30)['province'], 'Barcelona')
        self.assertNotIn('grantIndex', self.controller.saved_statuses['first'])

    def test_wrong_city_menu_does_not_block_the_next_ready_proxy(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.park('first', 1000000, 'Barcelona')
            self.park('second', 1000000)
            self.assertTrue(self.controller.acquire_turn('second', 300, 30, 'Madrid')['granted'])

    def test_slot_grants_still_enforce_pool_gap_after_preparation(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.park('first', 1000000)
            self.park('second', 1000000)
            self.assertTrue(self.controller.acquire_turn('first', 300, 30, 'Madrid')['granted'])
            self.assertEqual(self.controller.acquire_turn('second', 300, 30, 'Madrid')['retryAt'], 1030000)

    def test_preparation_timeout_is_detected_even_with_fresh_heartbeats(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.assertTrue(worker_stalled({'running': True, 'updatedAt': 1000, 'preparingAt': 699000}, 0))
            self.assertFalse(worker_stalled({'running': True, 'updatedAt': 1000, 'preparingAt': None,
                                            'phase': 'menu', 'warmUntil': 1500000}, 0))

    def test_preparation_browser_restart_can_precede_check_due_but_preserves_backoff(self):
        recent = {'lastStart': 1000000, 'lastAttemptAt': 990000, 'lastCheck': 999000}
        self.assertEqual(restart_not_before(recent, 300, prepare_ahead=True), 0)
        self.assertEqual(restart_not_before({**recent, 'retryAt': 1200000}, 300, prepare_ahead=True), 1200)
        self.assertEqual(restart_not_before({**recent, 'quarantineUntil': 1500000}, 300, prepare_ahead=True), 1500)

    def test_retired_preparation_browser_can_reopen_before_its_slot_cooldown(self):
        session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'),
                                 self.directory, 300, self.controller)
        with patch('proxy_monitor.time.time', return_value=1000), \
                patch('proxy_monitor.time.monotonic', return_value=500), patch.object(session, 'close'):
            session.retire({'lastCheck': 999000, 'lastAttemptAt': 990000})
        self.assertEqual(session.next_start, 500)

    def test_pool_above_browser_capacity_preserves_and_executes_next_ready_checks(self):
        self.controller.proxy_order = [f'proxy-{index}' for index in range(16)]
        self.controller.ready_tags = set(self.controller.proxy_order[:12])
        sessions = [Mock(tag=tag, interval=300, process=Mock() if index < 12 else None)
                    for index, tag in enumerate(self.controller.proxy_order)]
        for session in sessions:
            session.retire.side_effect = lambda _status, target=session: setattr(target, 'process', None)
        with patch('proxy_monitor.time.time', return_value=1000):
            for session in sessions[:12]:
                self.park(session.tag, 1000000)
        for index in range(4):
            with patch('proxy_monitor.time.time', return_value=1000 + 30 * index):
                next_ready = self.controller.next_ready_proxy((1000 + 30 * index) * 1000, 300)
                self.assertFalse(release_idle_browser(sessions, self.controller))
                target = next(session for session in sessions if session.tag == next_ready)
                target.retire.assert_not_called()
                self.assertTrue(self.controller.acquire_turn(next_ready, 300, 30, 'Madrid')['granted'])
                self.controller.report(next_ready, {'checks': 1, 'kind': 'no_slots',
                                                    'lastCheck': (1000 + 30 * index) * 1000})
        self.assertEqual(sum('lastAttemptAt' in status for status in self.controller.saved_statuses.values()), 4)


class ParallelFlowsTest(unittest.TestCase):
    def test_live_monitor_waits_for_slow_form_even_after_start_gap(self):
        self.controller = Controller(Path(self.temp.name), prepare_ahead=True, serial_checks=True)
        with patch('proxy_monitor.time.time', return_value=1000):
            self.assertTrue(self.controller.acquire_preparation('first', 30, 30)['granted'])
        with patch('proxy_monitor.time.time', return_value=1031):
            self.assertFalse(self.controller.acquire_preparation('second', 30, 30)['granted'])
            self.assertNotIn('second', self.controller.saved_statuses)
            self.controller.proxy_order = ['first', 'second']
            self.park('first')
            self.assertFalse(self.controller.acquire_preparation('second', 30, 30)['granted'])
            self.assertTrue(self.controller.acquire_turn('first', 30, 30, 'Madrid')['granted'])
        with patch('proxy_monitor.time.time', return_value=1036):
            self.assertFalse(self.controller.acquire_preparation('second', 30, 30)['granted'])
            self.controller.report('first', {'kind': 'no_slots', 'checks': 1, 'lastCheck': 1036000})
            expected = {'granted': False, 'retryAt': 1051000}
            self.assertEqual(self.controller.acquire_preparation('second', 30, 30), expected)
            restored = Controller(Path(self.temp.name), prepare_ahead=True, serial_checks=True)
            self.assertEqual(restored.acquire_preparation('second', 30, 30), expected)
        with patch('proxy_monitor.time.time', return_value=1051):
            self.assertTrue(restored.acquire_preparation('second', 30, 30)['granted'])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.controller = Controller(Path(self.temp.name), prepare_ahead=True)
        self.controller.proxy_order = [f'proxy-{index}' for index in range(10)] + ['ready', 'replacement']

    def prepare(self, count):
        for index in range(count):
            with patch('proxy_monitor.time.time', return_value=1000 + 5 * index):
                self.assertTrue(self.controller.acquire_preparation(f'proxy-{index}', 300, 5)['granted'])

    def park(self, tag, last_attempt=None):
        previous = self.controller.saved_statuses.get(tag, {})
        self.controller.report(tag, {**previous, 'checks': 0, 'running': True, 'kind': 'checking',
            'preparingAt': None, 'pendingAt': None, 'phase': 'menu', 'province': 'Madrid',
            'warmUntil': 1600000, **({'lastAttemptAt': last_attempt} if last_attempt else {})})

    def test_five_preparations_can_run_and_a_sixth_waits_for_capacity(self):
        self.prepare(5)
        with patch('proxy_monitor.time.time', return_value=1025):
            result = self.controller.acquire_preparation('proxy-5', 300, 5)
        self.assertFalse(result['granted'])
        self.assertGreaterEqual(result['retryAt'], 1030000)
        self.assertEqual(self.controller.active_flow_count(), 5)

    def test_preparation_starts_are_paced_five_seconds_apart(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.assertTrue(self.controller.acquire_preparation('proxy-0', 300, 5)['granted'])
        with patch('proxy_monitor.time.time', return_value=1004):
            self.assertEqual(self.controller.acquire_preparation('proxy-1', 300, 5)['retryAt'], 1005000)
        with patch('proxy_monitor.time.time', return_value=1005):
            self.assertTrue(self.controller.acquire_preparation('proxy-1', 300, 5)['granted'])

    def test_a_parked_menu_in_cooldown_releases_capacity_for_another_preparation(self):
        self.prepare(5)
        with patch('proxy_monitor.time.time', return_value=1025):
            self.park('proxy-0', last_attempt=1000000)
            self.assertTrue(self.controller.acquire_preparation('replacement', 300, 5)['granted'])
        self.assertEqual(self.controller.active_flow_count(), 5)

    def test_a_finished_or_failed_flow_releases_its_capacity(self):
        self.prepare(5)
        for tag, kind, now in [('proxy-0', 'no_slots', 1025), ('proxy-1', 'attention', 1030)]:
            with self.subTest(kind=kind), patch('proxy_monitor.time.time', return_value=now):
                previous = self.controller.saved_statuses[tag]
                self.controller.report(tag, {**previous, 'kind': kind, 'preparingAt': None, 'pendingAt': None,
                    'lastCheck': now * 1000 if kind == 'no_slots' else None,
                    'retryAt': (now + 300) * 1000 if kind == 'attention' else None})
                self.assertTrue(self.controller.acquire_preparation(f'replacement-{tag}', 300, 5)['granted'])
                self.assertEqual(self.controller.active_flow_count(), 5)

    def test_final_check_cannot_become_a_sixth_active_flow(self):
        self.prepare(5)
        with patch('proxy_monitor.time.time', return_value=1025):
            self.park('ready')
            self.assertFalse(self.controller.acquire_turn('ready', 300, 30, 'Madrid')['granted'])
        self.assertNotIn('lastAttemptAt', self.controller.saved_statuses['ready'])
        self.assertNotIn('grantIndex', self.controller.saved_statuses['ready'])

    def test_an_eligible_final_check_gets_the_fifth_slot_before_new_preparation(self):
        self.prepare(4)
        with patch('proxy_monitor.time.time', return_value=1020):
            self.park('ready')
            self.assertFalse(self.controller.acquire_preparation('replacement', 300, 5)['granted'])
            self.assertTrue(self.controller.acquire_turn('ready', 300, 30, 'Madrid')['granted'])
        self.assertEqual(self.controller.active_flow_count(), 5)

    def test_preparation_reserves_capacity_for_a_menu_due_soon(self):
        self.prepare(4)
        with patch('proxy_monitor.time.time', return_value=1020):
            self.park('ready', last_attempt=780000)
            self.assertFalse(self.controller.acquire_preparation('replacement', 300, 5)['granted'])
            self.assertFalse(self.controller.acquire_turn('ready', 300, 30, 'Madrid')['granted'])
        with patch('proxy_monitor.time.time', return_value=1080):
            self.assertTrue(self.controller.acquire_turn('ready', 300, 30, 'Madrid')['granted'])

    def test_a_menu_that_needs_rebuilding_does_not_reserve_capacity_for_itself(self):
        self.prepare(4)
        with patch('proxy_monitor.time.time', return_value=1020):
            self.park('ready')
            self.assertTrue(self.controller.acquire_preparation('ready', 300, 5)['granted'])
        self.assertEqual(self.controller.active_flow_count(), 5)

    def test_stale_saved_flows_do_not_consume_live_capacity_after_restart(self):
        self.controller.saved_statuses = {f'old-{index}': {'checks': 0, 'kind': 'checking',
            'running': True, 'pendingAt': 100000} for index in range(8)}
        self.prepare(5)
        self.assertEqual(self.controller.active_flow_count(), 5)

    def test_new_grants_count_even_before_the_ready_browser_inventory_refreshes(self):
        self.controller.ready_tags = set()
        self.prepare(5)
        with patch('proxy_monitor.time.time', return_value=1025):
            self.assertFalse(self.controller.acquire_preparation('replacement', 300, 5)['granted'])

    def test_concurrent_requests_cannot_overbook_the_last_free_slot(self):
        self.prepare(4)
        with patch('proxy_monitor.time.time', return_value=1020), ThreadPoolExecutor(max_workers=6) as workers:
            results = list(workers.map(lambda index: self.controller.acquire_preparation(f'proxy-{index}', 300, 0),
                                      range(4, 10)))
        self.assertEqual(sum(result['granted'] for result in results), 1)
        self.assertEqual(self.controller.active_flow_count(), 5)


class RunnerControllerTest(unittest.TestCase):
    def test_shared_browser_respects_post_result_wait_after_restart(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            root = Path(directory)
            controller = Controller(root, prepare_ahead=True, shared_browser=True)
            controller.report('first', {'checks': 1, 'kind': 'no_slots', 'lastCheck': 1000000, 'lastAttemptAt': 995000})
            restored = Controller(root, prepare_ahead=True, shared_browser=True)
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'),
                                     root, 30, restored, tag='second')
            browser = SharedBrowserSession([session])
            self.assertEqual(browser.select_proxy(), 1002000)
            self.assertEqual(restored.acquire_preparation('second', 30, 30),
                             {'granted': False, 'retryAt': 1002000})
            self.assertEqual(restored.pool_due_at(20), 1020000)
            health = write_health(restored, [session], 'Madrid', 30, browser=browser)
            self.assertEqual(health['nextPoolTurnAt'], 1020000)
            self.assertEqual(health['minimumPoolGapSeconds'], 20)
            self.assertEqual(health['targetPoolGapSeconds'], 20)
            self.assertEqual(health['poolPostSuccessDelaySeconds'], 20)
            with patch('proxy_monitor.time.time', return_value=1002):
                self.assertTrue(restored.acquire_preparation('second', 30, 30)['granted'])
                turn = restored.acquire_turn('second', 30, 30, 'Madrid')
                self.assertFalse(turn['granted'])
                self.assertGreaterEqual(turn['retryAt'], 1020000)

    def test_shared_browser_isolated_rejection_does_not_pause_the_pool(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            controller = Controller(root, prepare_ahead=True, shared_browser=True)
            message = 'Monitoring paused: ICP rejected access on the procedure page.'
            with patch('proxy_monitor.time.time', return_value=1000):
                controller.report('first', {'checks': 0, 'kind': 'checking', 'preparingAt': 998000})
                controller.report('first', {'checks': 0, 'kind': 'attention', 'message': message})
            self.assertEqual(controller.site_pause_until(), 0)

    def test_shared_browser_forbidden_quarantines_only_the_blocked_proxy(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            root = Path(directory)
            controller = Controller(root, prepare_ahead=True, shared_browser=True)
            controller.report('first', {'checks': 0, 'kind': 'checking', 'preparingAt': 998000,
                                        'lastPreparationAt': 998000})
            controller.report('first', {'checks': 0, 'kind': 'attention',
                'message': 'Monitoring paused: ICP rejected access (HTTP 403 Forbidden) on the procedure page.'})
            restored = Controller(root, prepare_ahead=True, shared_browser=True)
            self.assertEqual(restored.site_pause_until(), 0)
            self.assertEqual(restored.saved_statuses['first']['quarantineUntil'], 2800000)
            with patch('proxy_monitor.time.time', return_value=1030):
                self.assertTrue(restored.acquire_preparation('second', 30, 30)['granted'])
            with patch('proxy_monitor.time.time', return_value=1000):
                denied = restored.acquire_turn('first', 30, 30, 'Madrid')
            self.assertFalse(denied['granted'])
            self.assertGreaterEqual(denied['retryAt'], 2800000)

    def test_shared_browser_rate_limit_quarantines_only_the_throttled_proxy(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            root = Path(directory)
            controller = Controller(root, prepare_ahead=True, shared_browser=True)
            controller.report('first', {'checks': 0, 'kind': 'checking', 'preparingAt': 998000,
                                        'lastPreparationAt': 998000})
            controller.report('first', {'checks': 0, 'kind': 'attention',
                'message': 'Monitoring paused: ICP returned 429 Too Many Requests on the information page.'})
            restored = Controller(root, prepare_ahead=True, shared_browser=True)
            self.assertEqual(restored.site_pause_until(), 0)
            self.assertEqual(restored.saved_statuses['first']['quarantineUntil'], 2800000)
            self.assertEqual(restored.saved_statuses['first']['consecutiveCheckFailures'], 1)
            self.assertTrue(restored.acquire_preparation('second', 30, 30)['granted'])

    def test_shared_rotation_uses_all_eligible_endpoints_before_repeating(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000), \
                patch('proxy_monitor.random.shuffle'), patch('proxy_monitor.ProxyOwnership'):
            root = Path(directory)
            tags = ['disabled', 'quarantined', 'cooling', 'recent', 'older', 'unused']
            set_proxy_disabled(root, 'disabled', True)
            (root / 'status.json').write_text(json.dumps({
                'quarantined': {'checks': 0, 'quarantineUntil': 1100000},
                'cooling': {'checks': 0, 'retryAt': 1100000},
                'recent': {'checks': 0, 'lastPreparationAt': 900000},
                'older': {'checks': 0, 'lastAttemptAt': 800000},
            }))
            restored = Controller(root, prepare_ahead=True, shared_browser=True, shared_workers=2)
            restored.proxy_order = tags
            sessions = [BrowserSession(f'http://user:secret@proxy.example:{port}', Path('/browser'),
                                       root, 30, restored, tag=tag)
                        for port, tag in enumerate(tags, start=10000)]
            first, second = [SharedBrowserSession(sessions, index=i) for i in range(2)]
            self.addCleanup(first.close)
            self.addCleanup(second.close)
            self.assertIsNone(first.select_proxy())
            self.assertIsNone(second.select_proxy())
            self.assertEqual((first.tag, second.tag), ('unused', 'older'))
            restored.report('unused', {'checks': 0, 'kind': 'checking', 'lastStart': 950000})
            first.close()
            self.assertIsNone(first.select_proxy())
            self.assertEqual(first.tag, 'recent')

    def test_shared_browser_recycles_chrome_with_a_fresh_profile_after_a_flow(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            controller = Controller(path, 2, prepare_ahead=True, shared_browser=True)
            sessions = [BrowserSession(f'http://user:secret@proxy.example:{port}', Path('/browser'),
                                       path, 30, controller, tag=tag)
                        for tag, port in zip(['first', 'second'], [10008, 10009])]
            controller.proxy_order = [session.tag for session in sessions]
            browser = SharedBrowserSession(sessions)
            self.addCleanup(browser.close)
            with patch('proxy_monitor.time.time', return_value=1000) as clock, \
                    patch('proxy_monitor.random.shuffle'), \
                    patch('proxy_monitor.ProxyOwnership') as owner, \
                    patch('proxy_monitor.subprocess.Popen') as spawn:
                spawn.return_value.pid = 123
                spawn.return_value.poll.return_value = None
                browser.tick()
                self.assertEqual(browser.tag, 'first')
                profile = browser.directory / 'profile'
                (profile / 'Default').mkdir(parents=True, exist_ok=True)
                (profile / 'Default' / 'Cookies').write_text('old session')
                controller.report('first', {'checks': 1, 'running': True, 'kind': 'no_slots',
                                            'lastCheck': 1000100, 'lastAttemptAt': 990000, 'grantIndex': 1})
                browser.tick()
                self.assertIsNone(browser.process)
                self.assertIsNone(browser.active)
                spawn.return_value.terminate.assert_called_once()
                clock.return_value = 1003
                browser.tick()
                self.assertEqual(spawn.call_count, 2)
                self.assertEqual(browser.tag, 'second')
                self.assertFalse((profile / 'Default' / 'Cookies').exists())

    def test_shared_browser_switches_proxy_after_local_browser_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            controller = Controller(path, 2, prepare_ahead=True, shared_browser=True)
            sessions = [BrowserSession(f'http://user:secret@proxy.example:{port}', Path('/browser'),
                                       path, 30, controller, tag=tag)
                        for tag, port in zip(['first', 'second'], [10008, 10009])]
            controller.proxy_order = [session.tag for session in sessions]
            browser = SharedBrowserSession(sessions)
            self.addCleanup(browser.close)
            started = Mock(pid=456)
            started.poll.return_value = None
            with patch('proxy_monitor.time.time', return_value=1000) as clock, \
                    patch('proxy_monitor.random.shuffle'), \
                    patch('proxy_monitor.ProxyOwnership'), \
                    patch('proxy_monitor.subprocess.Popen', side_effect=[OSError('startup failed'), started]) as spawn:
                browser.tick()
                self.assertIsNone(browser.process)
                self.assertEqual(browser.next_start, 0)
                self.assertEqual(controller.saved_statuses['first']['kind'], 'attention')
                self.assertEqual(controller.saved_statuses['first']['retryAt'], 1030000)
                clock.return_value = 1001
                browser.tick()
                self.assertEqual(browser.tag, 'second')
                self.assertIs(browser.process, started)
                self.assertEqual(spawn.call_count, 2)

    def test_shared_browser_startup_does_not_block_worker_status(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            controller = Controller(path, 2, prepare_ahead=True, shared_browser=True)
            sessions = [BrowserSession(f'http://user:secret@proxy.example:{port}', Path('/browser'),
                                       path, 30, controller, tag=tag)
                        for tag, port in zip(['first', 'second'], [10008, 10009])]
            controller.proxy_order = [session.tag for session in sessions]
            browser = SharedBrowserSession(sessions)
            self.addCleanup(browser.close)
            launched, release = threading.Event(), threading.Event()
            started = Mock(pid=123)
            started.poll.return_value = None

            def slow_spawn(*args, **kwargs):
                launched.set()
                release.wait(5)
                return started

            with patch('proxy_monitor.time.time', return_value=1000), \
                    patch('proxy_monitor.ProxyOwnership'), \
                    patch('proxy_monitor.subprocess.Popen', side_effect=slow_spawn):
                worker = threading.Thread(target=browser.tick, daemon=True)
                worker.start()
                self.assertTrue(launched.wait(5))
                reported = threading.Event()

                def report():
                    controller.report(browser.tag, {'checks': 0, 'running': True,
                                                    'kind': 'checking', 'message': 'Status while Chrome starts.'})
                    reported.set()

                threading.Thread(target=report, daemon=True).start()
                try:
                    self.assertTrue(reported.wait(2), 'worker status blocked while Chrome was starting')
                    self.assertFalse(browser.acquire_preparation()['granted'])
                finally:
                    release.set()
                    worker.join(5)
            self.assertTrue(browser.starting is False)

    def test_shared_browser_selects_proxy_without_scanning_running_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            controller = Controller(path, 2, prepare_ahead=True, shared_browser=True)
            sessions = [BrowserSession(f'http://user:secret@proxy.example:{port}', Path('/browser'),
                                       path, 30, controller, tag=tag)
                        for tag, port in zip(['first', 'second'], [10008, 10009])]
            controller.proxy_order = [session.tag for session in sessions]
            browser = SharedBrowserSession(sessions)
            self.addCleanup(browser.close)
            with patch('proxy_monitor.time.time', return_value=1000), \
                    patch('proxy_monitor.random.shuffle'), \
                    patch('proxy_ownership.LOCKS', path / 'locks'), \
                    patch('proxy_ownership.subprocess.check_output',
                          side_effect=AssertionError('shared selection must not scan processes')) as scan, \
                    patch('proxy_monitor.subprocess.Popen') as spawn:
                spawn.return_value.pid = 123
                spawn.return_value.poll.return_value = None
                browser.tick()
            self.assertEqual(browser.tag, 'first')
            self.assertIsNotNone(browser.process)
            self.assertEqual(scan.call_count, 0)

    def test_shared_browser_selects_a_random_eligible_proxy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            controller = Controller(path, 3, prepare_ahead=True, shared_browser=True)
            sessions = [BrowserSession(f'http://user:secret@proxy.example:{port}', Path('/browser'),
                                       path, 30, controller, tag=tag)
                        for tag, port in zip(['first', 'second', 'third'], [10008, 10009, 10010])]
            controller.proxy_order = [session.tag for session in sessions]
            browser = SharedBrowserSession(sessions)
            self.addCleanup(browser.close)
            with patch('proxy_monitor.time.time', return_value=1000), \
                    patch('proxy_monitor.random.shuffle', side_effect=lambda items: items.reverse()):
                browser.select_proxy()
                self.assertEqual(browser.tag, 'third')

    def test_shared_browser_profile_disables_chrome_translate(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            (profile / 'Default').mkdir()
            (profile / 'Default' / 'Preferences').write_text(json.dumps({'translate': {'enabled': True}, 'other': 1}))
            disable_chrome_translate(profile)
            preferences = json.loads((profile / 'Default' / 'Preferences').read_text())
            self.assertIs(preferences['translate']['enabled'], False)
            self.assertEqual(preferences['other'], 1)
            disable_chrome_translate(profile)
            self.assertEqual(json.loads((profile / 'Default' / 'Preferences').read_text()), preferences)

    def test_closed_browser_crashpad_helpers_are_removed(self):
        listing = ' 101 /opt/Chrome for Testing/chrome_crashpad_handler --monitor-self\n 102 /Applications/Google Chrome Helper --type=gpu\n'
        environments = {'101': 'Chrome --type=utility SPAIN_MONITOR_CRASHPAD_TAG=run-1', '102': ''}
        def output(*args):
            if args[0] == '-axo':
                return listing
            return environments[args[-1]]
        with patch('proxy_monitor.run_ps', side_effect=output), \
                patch('proxy_monitor.os.kill') as kill:
            cleanup_crashpad_handlers('run-1')
            kill.assert_called_once_with(101, signal.SIGKILL)
            kill.reset_mock()
            cleanup_crashpad_handlers('run-2')
            kill.assert_not_called()

    def test_linux_root_disables_the_chrome_sandbox(self):
        from proxy_monitor import chrome_sandbox_flags
        with patch('proxy_monitor.sys.platform', 'linux'), patch('proxy_monitor.os.geteuid', return_value=0):
            self.assertEqual(chrome_sandbox_flags(), ['--no-sandbox'])
        with patch('proxy_monitor.sys.platform', 'linux'), patch('proxy_monitor.os.geteuid', return_value=1000):
            self.assertEqual(chrome_sandbox_flags(), [])
        with patch('proxy_monitor.sys.platform', 'darwin'), patch('proxy_monitor.os.geteuid', create=True, return_value=0):
            self.assertEqual(chrome_sandbox_flags(), [])

    def test_downloaded_browser_is_found_per_platform(self):
        from proxy_monitor import downloaded_browser
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            linux = root / 'tmp/chrome-for-testing-157/chrome-linux64/chrome'
            linux.parent.mkdir(parents=True)
            linux.write_text('#!/bin/sh\n')
            linux.chmod(0o755)
            with patch('proxy_monitor.ROOT', root), patch('proxy_monitor.sys.platform', 'linux'), \
                    patch('proxy_monitor.platform.machine', return_value='x86_64'):
                self.assertEqual(downloaded_browser(), linux)
            with patch('proxy_monitor.ROOT', root), patch('proxy_monitor.sys.platform', 'linux'), \
                    patch('proxy_monitor.platform.machine', return_value='aarch64'):
                self.assertIsNone(downloaded_browser())
            mac = root / 'tmp/chrome-for-testing-157/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing'
            mac.parent.mkdir(parents=True)
            mac.write_text('#!/bin/sh\n')
            mac.chmod(0o755)
            with patch('proxy_monitor.ROOT', root), patch('proxy_monitor.sys.platform', 'darwin'), \
                    patch('proxy_monitor.platform.machine', return_value='arm64'):
                self.assertEqual(downloaded_browser(), mac)

    def test_linux_display_size_uses_xrandr_then_xdpyinfo(self):
        from proxy_monitor import _linux_display_size
        xrandr = Mock(returncode=0, stdout='Screen 0: minimum 8 x 8, current 2560 x 1440, maximum 8192 x 8192\n')
        with patch('proxy_monitor.subprocess.run', return_value=xrandr):
            self.assertEqual(_linux_display_size(), (2560, 1440))
        xdpyinfo = Mock(returncode=0, stdout='  dimensions:    1600x900 pixels (423x238 millimeters)\n')
        with patch('proxy_monitor.subprocess.run', side_effect=[FileNotFoundError(), xdpyinfo]):
            self.assertEqual(_linux_display_size(), (1600, 900))
        with patch('proxy_monitor.subprocess.run', side_effect=OSError):
            self.assertIsNone(_linux_display_size())

    def test_stale_scheduler_lease_is_cleared_on_monitor_lifecycle(self):
        from proxy_monitor import clear_stale_scheduler_lease
        database = Mock()
        clear_stale_scheduler_lease(database)
        database.clear_stale_lease.assert_called_once_with()
        clear_stale_scheduler_lease(None)
        database = Mock()
        database.clear_stale_lease.side_effect = OSError('unavailable')
        clear_stale_scheduler_lease(database)


        flags = [tiled_window_flags(index, 5, (1920, 1050)) for index in range(5)]
        top = tiled_window_flags(0, 5, (1920, 1050))[0].split(',')[1]
        self.assertEqual(flags[0], [f'--window-position=0,{top}', '--window-size=640,510'])
        self.assertEqual(flags[1], [f'--window-position=640,{top}', '--window-size=640,510'])
        self.assertEqual(flags[2], [f'--window-position=1280,{top}', '--window-size=640,510'])
        self.assertEqual(flags[3], [f'--window-position=0,{int(top) + 510}', '--window-size=640,510'])
        self.assertEqual(flags[4], [f'--window-position=640,{int(top) + 510}', '--window-size=640,510'])
        self.assertEqual(tiled_window_flags(0, 1, (1920, 1050)), [])

    def test_shared_browser_pool_runs_parallel_fresh_chrome_workers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            controller = Controller(path, 4, prepare_ahead=True, shared_browser=True, shared_workers=2)
            sessions = [BrowserSession(f'http://user:secret@proxy.example:{port}', Path('/browser'),
                                       path, 30, controller, tag=tag)
                        for tag, port in zip(['first', 'second', 'third', 'fourth'],
                                             [10008, 10009, 10010, 10011])]
            controller.proxy_order = [session.tag for session in sessions]
            first = SharedBrowserSession(sessions, index=0)
            second = SharedBrowserSession(sessions, index=1)
            self.addCleanup(first.close)
            self.addCleanup(second.close)
            self.assertNotEqual(first.directory, second.directory)
            with patch('proxy_monitor.time.time', return_value=1000) as clock, \
                    patch('proxy_monitor.ProxyOwnership') as owner, \
                    patch('proxy_monitor.subprocess.Popen') as spawn:
                spawn.return_value.pid = 123
                spawn.return_value.poll.return_value = None
                first.tick()
                second.tick()
                self.assertNotEqual(first.tag, second.tag)
                self.assertEqual(spawn.call_count, 2)
                self.assertEqual(controller.ready_tags, {first.tag, second.tag})
                self.assertEqual(controller.flow_limit, 2)
                self.assertTrue(first.acquire_preparation()['granted'])
                self.assertFalse(second.acquire_preparation()['granted'])
                clock.return_value = 1002
                self.assertTrue(second.acquire_preparation()['granted'])
                self.assertEqual(controller.active_flow_count(), 2)
                health = write_health(controller, sessions, 'Madrid', 30, browser=[first, second])
                alive = sorted(tag for tag, row in health['proxies'].items() if row['browserAlive'])
                self.assertEqual(alive, sorted([first.tag, second.tag]))
                self.assertEqual(health['schedulerMode'], 'shared_browser')
                self.assertEqual(health['maxParallelFlows'], 2)
                self.assertEqual(health['minimumPoolGapSeconds'], 20)

    def test_restart_clears_stale_flows_so_shared_workers_can_start(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / 'status.json').write_text(json.dumps({
                tag: {'checks': 0, 'kind': 'checking', 'preparingAt': 900000, 'pendingAt': None}
                for tag in ('first', 'second', 'third', 'fourth', 'fifth')
            }))
            controller = Controller(path, 5, prepare_ahead=True, shared_browser=True, shared_workers=5)
            controller.proxy_order = ['first', 'second', 'third', 'fourth', 'fifth']
            self.assertEqual(controller.active_flow_count(), 0)
            self.assertEqual(controller.acquire_preparation('first', 30, 30)['granted'], True)
            self.assertEqual(controller.active_flow_count(), 1)

    def test_reset_does_not_restore_old_preparations_as_live_workers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / 'status.json').write_text(json.dumps({
                'previous': {'checks': 0, 'running': True, 'kind': 'checking',
                             'preparingAt': 900000, 'phase': 'procedure'}
            }))
            controller = Controller(path, prepare_ahead=True, shared_browser=True, shared_workers=2)
            controller.report('active', {'checks': 0, 'running': True, 'kind': 'checking', 'preparingAt': 950000})
            reset_countdowns(path)
            controller.sync_countdown_reset([Mock(tag=tag, reset_applied_at=0) for tag in ('previous', 'active')])
            self.assertEqual(controller.active_flow_count(), 1)
            self.assertIsNone(controller.saved_statuses['previous']['preparingAt'])
            self.assertEqual(controller.saved_statuses['active']['preparingAt'], 950000)

    def test_shared_browser_gap_setting_applies_immediately(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / 'schedule-settings.json').write_text(json.dumps({'workers': 4, 'gapSeconds': 30}))
            controller = Controller(path, 2, prepare_ahead=True, shared_browser=True, shared_workers=4)
            sessions = [BrowserSession(f'http://user:secret@proxy.example:{port}', Path('/browser'),
                                       path, 30, controller, tag=tag)
                        for tag, port in zip(['first', 'second'], [10008, 10009])]
            controller.report('first', {'checks': 1, 'kind': 'no_slots', 'lastCheck': 1000000, 'lastAttemptAt': 995000})
            self.assertEqual(controller.minimum_interval(30), 30)
            self.assertEqual(controller.pool_due_at(30), 1030000)
            (path / 'schedule-settings.json').write_text(json.dumps({'workers': 4, 'gapSeconds': 12}))
            controller._schedule_checked = 0
            self.assertEqual(controller.minimum_interval(30), 12)
            self.assertEqual(controller.pool_due_at(12), 1012000)
            health = write_health(controller, sessions, 'Madrid', 30)
            self.assertEqual(health['minimumPoolGapSeconds'], 12)
            self.assertEqual(health['preparationGapSeconds'], 2)

    def test_shared_prepared_menu_can_take_the_first_eligible_turn_after_rotation(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000) as clock:
            path = Path(directory)
            (path / 'schedule-settings.json').write_text(json.dumps({'workers': 1, 'gapSeconds': 12}))
            controller = Controller(path, prepare_ahead=True, shared_browser=True)
            controller.proxy_order = ['first']
            controller.report('first', {'checks': 1, 'kind': 'no_slots', 'lastCheck': 990000, 'lastAttemptAt': 985000})
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'),
                                     path, 30, controller, tag='first')
            browser = SharedBrowserSession([session])
            self.addCleanup(browser.close)
            self.assertEqual(browser.select_proxy(), 1005000)
            clock.return_value = 1005
            with patch('proxy_monitor.ProxyOwnership'):
                self.assertIsNone(browser.select_proxy())
            self.assertTrue(controller.acquire_preparation('first', 30, 30)['granted'])
            controller.report('first', {'checks': 1, 'running': True, 'kind': 'checking',
                                        'phase': 'menu', 'province': 'Madrid', 'warmUntil': 1605000})
            self.assertTrue(controller.acquire_turn('first', 30, 30, 'Madrid')['granted'])
            self.assertFalse(controller.acquire_turn('first', 30, 30, 'Madrid')['granted'])

    def test_shared_chrome_rotates_only_between_complete_flows(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            controller = Controller(path, 3, prepare_ahead=True, shared_browser=True)
            sessions = [BrowserSession(f'http://user:secret@proxy.example:{port}', Path('/browser'),
                                       path, 30, controller, tag=tag)
                        for tag, port in zip(['first', 'disabled', 'second'], [10008, 10009, 10010])]
            controller.proxy_order = [session.tag for session in sessions]
            set_proxy_disabled(path, 'disabled', True)
            controller.saved_statuses['second'] = {'checks': 4, 'lastCheck': 500000, 'kind': 'no_slots'}
            browser = SharedBrowserSession(sessions)
            self.addCleanup(browser.close)
            with patch('proxy_monitor.time.time', return_value=1000) as clock, \
                    patch('proxy_monitor.random.shuffle'), \
                    patch('proxy_monitor.ProxyOwnership') as owner, \
                    patch('proxy_monitor.subprocess.Popen') as spawn:
                spawn.return_value.pid = 123
                spawn.return_value.poll.return_value = None
                browser.tick()
                self.assertEqual(browser.tag, 'first')
                self.assertFalse(browser.direct_api)
                url = browser.relay.url
                controller.report('first', {'checks': 0, 'running': True, 'kind': 'checking'})
                self.assertTrue(browser.acquire_preparation()['granted'])
                self.assertFalse(browser.acquire_preparation()['granted'])
                controller.report('first', {'checks': 0, 'running': True, 'kind': 'checking',
                                            'phase': 'menu', 'province': 'Madrid', 'warmUntil': 1600000})
                self.assertTrue(controller.acquire_turn('first', 30, 30, 'Madrid')['granted'])
                clock.return_value = 1100
                self.assertFalse(browser.acquire_preparation()['granted'])
                controller.report('first', {'checks': 1, 'running': True, 'kind': 'no_slots',
                                            'lastCheck': 1100000, 'lastAttemptAt': 1110000})
                self.assertFalse(browser.acquire_preparation()['granted'])
                browser.tick()
                self.assertIsNone(browser.process)
                clock.return_value = 1120
                browser.tick()
                grant = browser.acquire_preparation()
                self.assertTrue(grant['granted'])
                self.assertEqual((browser.tag, grant['checks'], grant['lastCheck']), ('second', 4, 500000))
                self.assertNotEqual(browser.relay.url, url)
                self.assertEqual(browser.relay.port, 10010)
                self.assertEqual(owner.call_count, 2)
                self.assertEqual(spawn.call_count, 2)
                health = write_health(controller, sessions, 'Madrid', 30, browser=browser)
                self.assertEqual([tag for tag, row in health['proxies'].items() if row['browserAlive']], ['second'])
                controller.report('second', {'kind': 'attention', 'running': True, 'checks': 4, 'retryAt': 1460000,
                                             'message': 'Monitoring paused: ICP rejected access on the identity page.'})
                clock.return_value = 1200
                self.assertFalse(browser.acquire_preparation()['granted'])
                self.assertEqual(browser.tag, 'second')
                self.assertEqual(controller.saved_statuses['first']['checks'], 1)

    def test_single_proxy_runs_only_selected_browser_and_preserves_pool_history(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            entries = [('first', 'http://user:secret@proxy.example:10008', True),
                       ('second', 'http://user:secret@proxy.example:10009', True)]
            (path / 'status.json').write_text(json.dumps({'first': {'checks': 4, 'kind': 'no_slots'}}))
            with patch.object(BrowserSession, 'try_start', return_value=True) as start, \
                    patch('proxy_monitor.shutil.which', return_value=None), \
                    patch('proxy_monitor.time.sleep', side_effect=KeyboardInterrupt):
                run_monitor(province='Madrid', interval=30, runtime_dir=path, binary=Path('/browser'),
                            shared_database=None, entries=entries, single_proxy='second')
            start.assert_called_once()
            health = json.loads((path / 'health.json').read_text())
            self.assertEqual(health['schedulerMode'], 'single_proxy')
            self.assertEqual(health['maxParallelFlows'], 1)
            self.assertEqual(list(health['proxies']), ['second'])
            self.assertEqual(health['proxies']['second']['availabilityTransport'], 'native_browser')
            self.assertEqual(json.loads((path / 'status.json').read_text())['first']['checks'], 4)

    def test_regular_monitor_enables_direct_api_but_manual_and_diagnostics_do_not(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            controller = Controller(path, prepare_ahead=True)
            make = lambda **kwargs: BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'),
                                                   path, 300, controller, **kwargs)
            self.assertTrue(make().direct_api)
            self.assertFalse(make(manual=True).direct_api)
            self.assertFalse(make(extension_setup=lambda *_args: None).direct_api)

    def test_rotating_oxylabs_uses_native_browser_availability(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = Controller(Path(directory), prepare_ahead=True)
            session = BrowserSession('http://user:secret@pr.oxylabs.io:7777', Path('/browser'),
                                     Path(directory), 300, controller)
            self.assertFalse(session.direct_api)

    def test_manual_browser_bridge_grants_once_with_optional_prepared_province_dispatch(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            path = Path(directory)
            controller = ManualCheckController(path)
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'),
                                     path, 300, controller, manual=True)
            server = Mock(server_address=('127.0.0.1', 8765))
            relay = Mock(url='http://127.0.0.1:8767')
            with patch('proxy_monitor.make_server', return_value=server), \
                    patch('proxy_monitor.AuthenticatedProxyRelay', return_value=relay), \
                    patch('proxy_monitor.threading.Thread'), patch('proxy_monitor.subprocess.Popen') as launch, \
                    patch('proxy_monitor.lock_owner_alive', return_value=False):
                session.start_owned_browser()
                try:
                    manifest = json.loads((session.directory / 'extension/manifest.json').read_text())
                    self.assertNotIn('declarative_net_request', manifest)
                    self.assertFalse(any(flag.startswith('--proxy-bypass-list=') for flag in launch.call_args.args[0]))
                    self.assertTrue(server.acquire_turn()['granted'])
                    self.assertFalse(server.acquire_turn()['granted'])
                finally:
                    session.close()
                first_worker = next((session.directory / 'extension').glob('runner-*.js'))
                session.start_owned_browser()
                try:
                    workers = list((session.directory / 'extension').glob('runner-*.js'))
                    self.assertEqual(len(workers), 1)
                    self.assertNotEqual(workers[0].name, first_worker.name)
                finally:
                    session.close()

    def test_shared_browser_extension_can_clear_icp_cookies(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            controller = Controller(path, prepare_ahead=True, shared_browser=True)
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'),
                                     path, 30, controller)
            server = Mock(server_address=('127.0.0.1', 8765))
            relay = Mock(url='http://127.0.0.1:8767')
            with patch('proxy_monitor.make_server', return_value=server), \
                    patch('proxy_monitor.AuthenticatedProxyRelay', return_value=relay), \
                    patch('proxy_monitor.threading.Thread'), patch('proxy_monitor.subprocess.Popen'), \
                    patch('proxy_monitor.lock_owner_alive', return_value=False):
                session.start_owned_browser()
                try:
                    manifest = json.loads((session.directory / 'extension/manifest.json').read_text())
                    self.assertIn('cookies', manifest['permissions'])
                    self.assertNotIn('debugger', manifest['permissions'])
                    self.assertEqual(manifest['content_scripts'][0]['run_at'], 'document_end')
                    self.assertIn('https://*.administracionelectronica.gob.es/*', manifest['host_permissions'])
                finally:
                    session.close()

    def test_automated_monitor_filters_only_static_visual_resources(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            controller = Controller(path, prepare_ahead=True)
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'),
                                     path, 30, controller)
            server = Mock(server_address=('127.0.0.1', 8765))
            relay = Mock(url='http://127.0.0.1:8767')
            with patch('proxy_monitor.make_server', return_value=server), \
                    patch('proxy_monitor.AuthenticatedProxyRelay', return_value=relay), \
                    patch('proxy_monitor.threading.Thread'), patch('proxy_monitor.subprocess.Popen') as launch, \
                    patch('proxy_monitor.lock_owner_alive', return_value=False):
                session.start_owned_browser()
                try:
                    extension = session.directory / 'extension'
                    manifest = json.loads((extension / 'manifest.json').read_text())
                    rule_resource = manifest['declarative_net_request']['rule_resources'][0]
                    self.assertTrue(rule_resource['enabled'])
                    rules = json.loads((extension / rule_resource['path']).read_text())
                    block, allow = rules[:2]
                    self.assertEqual(set(block['condition']['resourceTypes']), {'image', 'font', 'media', 'stylesheet'})
                    self.assertGreater(allow['priority'], block['priority'])
                    self.assertIn('captcha', allow['condition']['regexFilter'])
                    self.assertEqual(len(rules), 3)
                    self.assertIn('ruxitagentjs', rules[2]['condition']['regexFilter'])
                    self.assertEqual(set(rules[2]['condition']['resourceTypes']), {'script'})
                    command = launch.call_args.args[0]
                    self.assertIn('--disable-sync', command)
                    self.assertIn('--disable-default-apps', command)
                    bypass = next(flag.split('=', 1)[1] for flag in command if flag.startswith('--proxy-bypass-list='))
                    self.assertEqual(set(bypass.split(';')), {'https://safebrowsing.googleapis.com:443',
                                     'https://safebrowsing.google.com:443', 'https://sb-ssl.google.com:443'})
                    self.assertTrue(any(flag.startswith('--proxy-server=') for flag in command))
                finally:
                    session.close()
                metadata = extension / '_metadata'
                metadata.mkdir(exist_ok=True)
                compiled = metadata / 'rules'
                compiled.write_text('compiled rules')
                metadata.chmod(0o600)
                session.start_owned_browser()
                try:
                    self.assertEqual(metadata.stat().st_mode & 0o777, 0o700)
                    self.assertEqual(compiled.read_text(), 'compiled rules')
                finally:
                    session.close()

    def test_bandwidth_comparison_samples_normal_preparations_and_restores_filter(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            controller = Controller(path, prepare_ahead=True)
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'),
                                     path, 30, controller)
            session.relay = Mock()
            counts = {'icp_upload': 100, 'icp_download': 200, 'other_upload': 10, 'other_download': 20}
            session.relay.traffic_snapshot.side_effect = lambda: counts.copy()
            session.relay.other_host_snapshot.return_value = {}
            marker = path / 'bandwidth-comparison'
            marker.write_text('1500')
            with patch('proxy_monitor.time.time', return_value=1000):
                self.assertTrue(session.acquire_preparation()['filterStaticResources'])
            with patch('proxy_monitor.time.time', return_value=1001):
                counts['icp_download'] += 500
                with self.assertLogs(level='INFO') as logs:
                    session.report_status({'running': True, 'kind': 'no_slots', 'checks': 1, 'lastCheck': 1001000,
                                           'province': 'Madrid', 'staticResourceFilter': True})
                self.assertIn('filter=on; province=Madrid; check=1; icp_upload=0; icp_download=500', '\n'.join(logs.output))
            with patch('proxy_monitor.time.time', return_value=1015):
                self.assertEqual(session.acquire_preparation(), {'granted': False, 'retryAt': 1030000})
            with patch('proxy_monitor.time.time', return_value=1030):
                self.assertFalse(session.acquire_preparation()['filterStaticResources'])
            with patch('proxy_monitor.time.time', return_value=1031):
                session.report_status({'running': True, 'kind': 'no_slots', 'checks': 2, 'lastCheck': 1031000,
                                       'province': 'Madrid', 'staticResourceFilter': False})
            marker.unlink()
            with patch('proxy_monitor.time.time', return_value=1060):
                self.assertTrue(session.acquire_preparation()['filterStaticResources'])

    def test_alternating_grants_survive_restarts_and_denied_turns_do_not_advance_city(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)
            write_location(path,'alternate')
            controller=Controller(path)
            with patch('proxy_monitor.time.time',return_value=1000):
                self.assertEqual(controller.acquire_turn('first',300,30)['province'],'Madrid')
                self.assertFalse(controller.acquire_turn('second',300,30)['granted'])
            controller.report('first',{'checks':1,'kind':'no_slots','province':'Madrid'})
            controller=Controller(path)
            with patch('proxy_monitor.time.time',return_value=1030):
                self.assertEqual(controller.acquire_turn('second',300,30)['province'],'Barcelona')
            with patch('proxy_monitor.time.time',return_value=1060):
                self.assertEqual(controller.acquire_turn('third',300,30)['province'],'Madrid')
                self.assertFalse(controller.acquire_turn('first',300,30)['granted'])

    def test_location_change_preserves_failure_cooldown_and_current_assignment(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time',return_value=1000):
            path=Path(directory);controller=Controller(path)
            controller.report('proxy',{'checks':2,'kind':'attention','province':'Madrid','retryAt':1500000})
            write_location(path,'Barcelona')
            self.assertFalse(controller.acquire_turn('proxy',300,30)['granted'])
            self.assertEqual(controller.saved_statuses['proxy']['province'],'Madrid')
            with patch('proxy_monitor.time.time',return_value=1500):
                self.assertEqual(controller.acquire_turn('proxy',300,30)['province'],'Barcelona')

    def test_simultaneous_proxy_alarms_only_grant_one_check(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            controller = Controller(Path(directory))
            with ThreadPoolExecutor(max_workers=10) as workers:
                results = list(workers.map(lambda proxy: controller.acquire_turn(str(proxy), 300, 30), range(10)))
            self.assertEqual(sum(result['granted'] for result in results), 1)
            self.assertTrue(all(result.get('retryAt', 1030000) == 1030000 for result in results))

    def test_pool_gap_and_proxy_interval_survive_reports_and_controller_restart(self):
        gap = pool_gap(300, 70)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            with patch('proxy_monitor.time.time', return_value=1000):
                controller = Controller(path)
                self.assertTrue(controller.acquire_turn('first', 300, gap)['granted'])
                controller.report('first', {'checks': 1, 'kind': 'no_slots'})
            controller = Controller(path)
            with patch('proxy_monitor.time.time', return_value=1029.999):
                self.assertEqual(controller.acquire_turn('second', 300, gap), {'granted': False, 'retryAt': 1030000})
            with patch('proxy_monitor.time.time', return_value=1030):
                self.assertTrue(controller.acquire_turn('second', 300, gap)['granted'])
                self.assertEqual(controller.acquire_turn('first', 300, gap)['retryAt'], 1300000)

    def test_failure_backoff_and_incomplete_checks_cannot_get_another_turn(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            controller = Controller(Path(directory))
            controller.report('failed', {'checks': 0, 'kind': 'attention', 'retryAt': 1500000})
            self.assertEqual(controller.acquire_turn('failed', 300, 30)['retryAt'], 1500000)
            controller.report('pending', {'checks': 0, 'kind': 'checking', 'pendingAt': 500000})
            self.assertFalse(controller.acquire_turn('pending', 300, 30)['granted'])

    def test_reporting_one_proxy_retains_other_proxies_cooldowns(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / 'status.json').write_text(json.dumps({'other': {'checks': 0, 'retryAt': 900000}}))
            controller = Controller(path)
            controller.report('active', {'checks': 1, 'kind': 'no_slots'})
            self.assertEqual(json.loads((path / 'status.json').read_text())['other']['retryAt'], 900000)

    def test_browser_recovery_persists_a_restart_deadline_and_completed_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            controller = Controller(path)
            session = BrowserSession('http://user:password@proxy.example:10008', Path('/browser'), path, 600, controller)
            controller.report(session.tag, {'checks': 2, 'kind': 'clave_only', 'lastCheck': 100000})
            session.recover('Browser stopped')
            restored = Controller(path).saved_statuses[session.tag]
            self.assertEqual(restored['checks'], 2)
            self.assertGreater(restart_not_before(restored, 600), 0)

    def test_unreachable_proxy_backs_off_without_starting_browser_or_taking_turn(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            path = Path(directory)
            controller = Controller(path)
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'), path, 600, controller)
            with patch('proxy_monitor.socket.create_connection', side_effect=ConnectionRefusedError), \
                 patch.object(session, 'start') as start:
                self.assertFalse(session.try_start())
                start.assert_not_called()
            status = controller.saved_statuses[session.tag]
            self.assertNotIn('lastAttemptAt', status)
            self.assertEqual(status['retryAt'], 1600000)
            self.assertTrue(controller.acquire_turn('other', 600, 30)['granted'])

    def test_restart_preserves_both_failure_backoff_and_per_proxy_cooldown(self):
        status = {'pendingAt': 100000, 'lastCheck': 200000, 'retryAt': 900000}
        self.assertEqual(restart_not_before(status, 600), 900)
        self.assertEqual(restart_not_before({'lastCheck': 400000}, 600), 1000)
        self.assertEqual(restart_not_before({'lastStart': 500000}, 600), 1100)

    def test_large_pool_only_retires_a_finished_or_cooled_down_browser(self):
        status = {'running': True, 'lastStart': 100, 'lastAttemptAt': 200, 'lastCheck': 300, 'kind': 'no_slots'}
        self.assertTrue(browser_turn_finished(status))
        self.assertFalse(browser_turn_finished({**status, 'lastAttemptAt': 400}))
        self.assertFalse(browser_turn_finished({**status, 'lastStart': 400}))
        self.assertFalse(browser_turn_finished({**status, 'pendingAt': 220}))
        self.assertFalse(browser_turn_finished({**status, 'kind': 'possible_slots'}))
        self.assertTrue(browser_turn_finished({**status, 'kind': 'attention', 'retryAt': 600}))
        self.assertFalse(browser_turn_finished({**status, 'kind': 'attention', 'retryAt': 200}))

    def test_site_rejections_reuse_browser_but_other_failures_restart_it(self):
        for message in ('Monitoring paused: ICP rejected access on the menu page.',
                        'Monitoring paused: ICP rejected the direct availability request. Recovery is scheduled.',
                        'Monitoring paused: ICP returned an access-denied page on the identity page.'):
            self.assertFalse(browser_restart_required({'kind': 'attention', 'message': message}))
        for message in ('Monitoring paused: local direct-check setup failed. Session ownership mismatch.',
                        'Monitoring paused: direct availability check timed out; recovery scheduled',
                        'Monitoring paused: ICP returned an empty document on the procedure page.'):
            self.assertTrue(browser_restart_required({'kind': 'attention', 'message': message}))

    def test_browser_reports_cannot_erase_the_launch_cooldown(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = Controller(Path(directory))
            controller.report('proxy', {'checks': 0, 'kind': 'checking', 'lastStart': 500000})
            controller.report('proxy', {'checks': 0, 'kind': 'attention'})
            restored = Controller(Path(directory)).saved_statuses['proxy']
            self.assertEqual(restart_not_before(restored, 600), 1100)

    def test_refuses_corrupt_saved_state_instead_of_losing_cooldowns(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / 'status.json').write_text('{broken')
            with self.assertRaises(ValueError):
                Controller(Path(directory))

    def test_persists_results_privately_and_stops_other_sessions_on_a_possible_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = Controller(Path(directory))
            controller.report('proxy.example:10008', {'checks': 1, 'kind': 'possible_slots'})
            output = Path(directory) / 'status.json'
            self.assertEqual(json.loads(output.read_text())['proxy.example:10008']['checks'], 1)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertEqual(controller.found_proxy, 'proxy.example:10008')
            restored = Controller(Path(directory))
            self.assertEqual(restored.found_proxy, 'proxy.example:10008')
            self.assertFalse(restored.acquire_turn('other', 300, 30)['granted'])

    def test_silent_worker_recovers_but_long_cooldown_with_heartbeats_does_not(self):
        with patch('proxy_monitor.time.time', return_value=1000):
            self.assertTrue(worker_stalled({'running': True, 'updatedAt': 819}, 0))
            self.assertFalse(worker_stalled({'running': True, 'updatedAt': 950, 'retryAt': 2000000}, 0))
            self.assertFalse(worker_stalled({'running': False, 'updatedAt': 0}, 0))

    def test_worker_recovery_cannot_shorten_an_existing_failure_cooldown(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            path = Path(directory)
            controller = Controller(path)
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'), path, 300, controller)
            controller.report(session.tag, {'checks': 0, 'kind': 'attention', 'retryAt': 2500000})
            session.recover('Worker stopped reporting')
            self.assertGreaterEqual(controller.saved_statuses[session.tag]['retryAt'], 2500000)

    def test_direct_check_deadline_releases_the_flow_without_changing_its_grant(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000) as clock:
            path = Path(directory)
            controller = Controller(path, prepare_ahead=True)
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'), path, 300, controller)
            session.process = Mock()
            session.process.poll.return_value = None
            controller.report(session.tag, {'checks': 4, 'kind': 'checking', 'running': True,
                           'phase': 'result', 'pendingAt': 926000, 'lastAttemptAt': 926000, 'grantIndex': 3})
            self.assertFalse(recover_unresponsive_browser(session, controller))
            clock.return_value = 1001
            self.assertTrue(recover_unresponsive_browser(session, controller))
            self.assertEqual(controller.active_flow_count(), 0)
            saved = controller.saved_statuses[session.tag]
            self.assertEqual((saved['checks'], saved['lastAttemptAt'], saved['grantIndex']), (4, 926000, 3))
            self.assertGreaterEqual(saved['retryAt'], 1301000)
            self.assertIn('timed out', saved['message'])
            self.assertEqual(saved['consecutiveCheckFailures'], 1)

    def test_local_setup_failure_does_not_count_as_a_remote_timeout(self):
        for alias, mismatch, started in [(True, False, False), (False, True, False), (False, False, True)]:
            with self.subTest(alias=alias, mismatch=mismatch, started=started), tempfile.TemporaryDirectory() as directory, \
                    patch('proxy_monitor.time.time', return_value=1000):
                controller = Controller(Path(directory), prepare_ahead=True)
                tag = 'proxy.example:10008' + ('#1234567890' if alias else '')
                session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'),
                                         Path(directory), 300, controller, tag=tag)
                if mismatch:
                    session.ownership.endpoint = 'another:10008'
                session.process = Mock()
                session.process.poll.return_value = None
                session.server = Mock()
                grant_time = 900000 if started else 999000
                bridge = session.server.api_check
                bridge.received_grant = None
                bridge.started_grant = (3, grant_time) if started else (2, 800000)
                controller.report(tag, {'checks': 0, 'kind': 'checking', 'running': True,
                                  'pendingAt': grant_time, 'lastAttemptAt': grant_time, 'grantIndex': 3})
                recovered = recover_unresponsive_browser(session, controller)
                self.assertEqual(recovered, mismatch or started)
                saved = controller.saved_statuses[tag]
                if not recovered:
                    self.assertEqual(saved['pendingAt'], grant_time)
                    self.assertEqual(saved['consecutiveCheckFailures'], 0)
                    self.assertNotIn('ownership mismatch', saved.get('message', ''))
                    return
                self.assertEqual(saved['consecutiveCheckFailures'], int(started))
                self.assertEqual('local direct-check setup' in saved['message'], not started)
                self.assertEqual('ownership mismatch' in saved['message'], mismatch)
                self.assertIsNone(saved['pendingAt'])
                self.assertEqual(saved['checks'], 0)

    def test_direct_deadline_leaves_preparations_and_saved_possible_results_open(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            controller = Controller(Path(directory), prepare_ahead=True)
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'),
                                     Path(directory), 300, controller)
            session.process = Mock()
            session.process.poll.return_value = None
            controller.report(session.tag, {'checks': 4, 'kind': 'checking', 'running': True,
                           'phase': 'identity', 'preparingAt': 800000})
            self.assertFalse(recover_unresponsive_browser(session, controller))
            controller.report(session.tag, {'checks': 4, 'kind': 'possible_slots', 'running': True,
                           'phase': 'result', 'pendingAt': 800000})
            self.assertFalse(recover_unresponsive_browser(session, controller))
            session.process.terminate.assert_not_called()

    def test_recorded_rejection_frees_the_active_slot_before_the_watchdog_timeout(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            controller = Controller(Path(directory), prepare_ahead=True)
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'),
                                     Path(directory), 300, controller)
            session.process = Mock()
            session.process.poll.return_value = None
            session.server = Mock()
            bridge = session.server.api_check
            bridge.received_record = {'outcome': 'blocked', 'observedAt': 994}
            bridge.received_grant = (2, 970000)
            controller.report(session.tag, {'checks': 4, 'kind': 'checking', 'running': True,
                           'phase': 'result', 'pendingAt': 990000, 'lastAttemptAt': 990000,
                           'lastStart': 980000, 'grantIndex': 3})
            self.assertFalse(recover_unresponsive_browser(session, controller))
            bridge.received_grant = (3, 990000)
            self.assertTrue(recover_unresponsive_browser(session, controller))
            saved = controller.saved_statuses[session.tag]
            self.assertEqual(controller.active_flow_count(), 0)
            self.assertEqual((saved['checks'], saved['consecutiveCheckFailures']), (4, 0))
            self.assertIn('ICP rejected', saved['message'])
            self.assertGreaterEqual(saved['retryAt'], 1300000)

    def test_recorded_rejection_support_id_survives_watchdog_recovery(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            controller = Controller(Path(directory), prepare_ahead=True)
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'),
                                     Path(directory), 300, controller)
            session.process = Mock()
            session.process.poll.return_value = None
            session.server = Mock()
            bridge = session.server.api_check
            bridge.received_record = {'outcome': 'blocked', 'observedAt': 994, 'supportId': '6677429521898476351'}
            bridge.received_grant = (3, 990000)
            controller.report(session.tag, {'checks': 4, 'kind': 'checking', 'running': True,
                           'phase': 'result', 'pendingAt': 990000, 'lastAttemptAt': 990000,
                           'lastStart': 980000, 'grantIndex': 3})
            self.assertTrue(recover_unresponsive_browser(session, controller))
            self.assertEqual(controller.saved_statuses[session.tag]['message'],
                'Monitoring paused: ICP rejected the direct availability request. '
                'Support ID: 6677429521898476351. Recovery is scheduled.')

    def test_received_result_with_stalled_display_does_not_penalize_proxy_health(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            controller = Controller(Path(directory), prepare_ahead=True)
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'),
                                     Path(directory), 300, controller)
            session.process = Mock()
            session.process.poll.return_value = None
            session.server = Mock()
            session.server.api_check.received_grant = (3, 900000)
            session.server.api_check.received_record = {'outcome': 'no_slots', 'observedAt': 901}
            controller.report(session.tag, {'checks': 4, 'kind': 'checking', 'running': True,
                           'pendingAt': 900000, 'lastAttemptAt': 900000, 'grantIndex': 3})
            self.assertTrue(recover_unresponsive_browser(session, controller))
            self.assertEqual(controller.saved_statuses[session.tag]['consecutiveCheckFailures'], 0)

    def test_health_does_not_present_saved_inflight_checks_as_live_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            controller = Controller(path)
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'), path, 300, controller)
            controller.report(session.tag, {'checks': 4, 'kind': 'checking', 'pendingAt': 1000, 'running': True})
            controller.statuses.clear()
            health = write_health(controller, [session], 'Madrid', 300)
            self.assertEqual(health['proxies'][session.tag]['mode'], 'waiting_for_browser')
            self.assertEqual(health['completedChecks'], 4)
            self.assertNotIn('secret', json.dumps(health))
            self.assertEqual((path / 'health.json').stat().st_mode & 0o777, 0o600)
            session.process = Mock()
            session.process.poll.return_value = None
            controller.report(session.tag, {'checks': 5, 'kind': 'no_slots', 'running': True})
            self.assertEqual(write_health(controller, [session], 'Madrid', 300)['proxies'][session.tag]['mode'], 'waiting')


class BookingEntryTest(unittest.TestCase):
    def test_unarmed_slot_enters_booking_forms_but_stops_before_contact_or_confirmation(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            root = Path(directory)
            (root / 'booking-preferences.json').write_text(json.dumps({
                'city': 'either', 'dateFrom': '', 'dateTo': '', 'timeFrom': '', 'timeTo': '', 'offices': 'BARCELONA'}))
            controller = Controller(root)
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'), root, 300, controller)
            controller.found_proxy = session.tag
            last_check = 900000
            controller.statuses[session.tag] = {'kind': 'possible_slots', 'running': False,
                                                'lastCheck': last_check, 'province': 'Barcelona'}
            session.server = Mock(current_applicant=None)
            session.booking_plan = session.booking_next = None
            session.booking_armed = False
            office = session.booking_step('office', last_check, 'Barcelona')
            self.assertEqual(office, {'city': 'either', 'offices': 'BARCELONA'})
            self.assertEqual(session.booking_step('contact', last_check, 'Barcelona'), {})
            self.assertFalse(session.booking_armed)

    def test_unarmed_offer_selects_slot_but_cannot_confirm(self):
        with tempfile.TemporaryDirectory() as directory, patch('proxy_monitor.time.time', return_value=1000):
            root = Path(directory)
            controller = Controller(root)
            session = BrowserSession('http://user:secret@proxy.example:10008', Path('/browser'), root, 300, controller)
            controller.found_proxy = session.tag
            last_check = 900000
            controller.statuses[session.tag] = {'kind': 'possible_slots', 'running': False,
                                                'lastCheck': last_check, 'province': 'Barcelona'}
            session.server = Mock(current_applicant=None)
            session.booking_plan = session.booking_next = None
            session.booking_armed = False
            self.assertEqual(session.booking_step('offer', last_check, 'Barcelona'),
                             {'city': 'either', 'offices': ''})
            self.assertEqual(session.booking_step('offer', last_check, 'Barcelona'),
                             {'city': 'either', 'offices': ''})
            self.assertEqual(session.booking_step('confirm', last_check, 'Barcelona'), {})
            self.assertEqual(session.booking_step('receipt', last_check, 'Barcelona'), {})


if __name__ == '__main__':
    unittest.main()
