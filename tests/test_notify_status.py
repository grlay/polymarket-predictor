import json
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

from scripts import notify_status as ns
from src.db.loaders import connect, insert

NOW = 1_800_000_000
HOUR = 3600
DAY = 86400


def run(profile, started, failed=None, samples=None):
    return {'profile': profile, 'started_at': started, 'finished_at': started + 5, 'ok': {profile: 1},
            'failed': failed or {}, 'zero_results': {},
            'sample_failures': samples if samples is not None else ([{'error': 'HTTPError: 406'}] if failed else [])}


# the two failures seen on the VM on 2026-12-27, every hour: 13 non-binary markets + 1 unusable record
ROUTINE = [{'error': 'ValueError: 0 stored; 13 problem(s): market 7564754: Non-binary market type excluded from binary evaluation',
            'identity': 'batch0', 'stage': 'resolutions'},
           {'error': 'ValueError: 0 stored; 1 problem(s): market 2243897: Resolved record without a usable price or time: '
                     'quarantine and review', 'identity': 'batch9', 'stage': 'resolutions'}]


def healthy_history(now=NOW):
    out = []
    for profile, minutes in (('quotes', 5), ('rss', 15), ('discovery', 180), ('resolutions', 60)):
        out += [run(profile, now - i * minutes * 60 - 30) for i in range(1, 40)]
    return out


def make_db(path, markets):
    """markets: [(market_id, first_seen, scheduled_end, resolved)]"""
    con = connect(path)
    for market_id, first_seen, end, resolved in markets:
        insert(con, 'markets', dict(market_id=market_id, condition_id='c' + market_id, event_group='e', yes_token='y',
                                     no_token='n', yes_index=0, source_kind='real'))
        insert(con, 'market_versions', dict(market_id=market_id, available_at=first_seen, observed_at=first_seen, question='q',
                                            rules='r', scheduled_end=end, category='x', is_open=1, liquidity=1., volume=1.,
                                            provenance='prospective', raw_ref='r', version_id='v' + market_id))
        if resolved:
            insert(con, 'resolutions', dict(market_id=market_id, outcome=1, resolved_at=end + 100, label_available_at=end + 100,
                                            observed_at=end + 100, source='s', status='final', raw_ref='r'))
    con.close()


class ProfileTests(unittest.TestCase):
    def test_healthy_history_has_no_problems(self):
        self.assertEqual(ns.profile_problems(healthy_history(), NOW), [])

    def test_stopped_profile_and_unscheduled_gdelt(self):
        runs = [r for r in healthy_history() if r['profile'] != 'rss']
        keys = [k for k, _ in ns.profile_problems(runs, NOW)]
        self.assertEqual(keys, ['profile:rss'])  # rss NEVER ran; gdelt was never run either but is not watched

    def test_crashed_profile_shows_as_stale(self):
        runs = [r for r in healthy_history() if r['profile'] != 'discovery'] + [run('discovery', NOW - 9 * HOUR)]
        self.assertIn('profile:discovery', [k for k, _ in ns.profile_problems(runs, NOW)])

    def test_repeated_failures_while_still_running(self):
        """discovery HTTP 406 for 18 days showed 'OK' before: the runs happened, they just all failed."""
        runs = [r for r in healthy_history() if r['profile'] != 'discovery']
        runs += [run('discovery', NOW - i * 3 * HOUR - 60, failed={'markets': 1}) for i in range(1, 6)]
        problems = dict(ns.profile_problems(runs, NOW))
        self.assertIn('streak:discovery', problems)
        self.assertIn('406', problems['streak:discovery'])

    def test_two_failures_then_ok_is_not_a_streak(self):
        runs = [r for r in healthy_history() if r['profile'] != 'discovery']
        runs += [run('discovery', NOW - 3 * HOUR * 3 - 60, failed={'markets': 1}), run('discovery', NOW - 3 * HOUR * 2 - 60, failed={'markets': 1}),
                 run('discovery', NOW - 3 * HOUR - 60)]
        self.assertNotIn('streak:discovery', dict(ns.profile_problems(runs, NOW)))

    def history_with_resolutions(self, samples, failed=None):
        runs = [r for r in healthy_history() if r['profile'] != 'resolutions']
        return runs + [run('resolutions', NOW - i * HOUR - 60, failed=failed or {'resolutions': len(samples)}, samples=samples)
                       for i in range(1, 6)]

    def test_routine_quarantine_alerts_until_acknowledged(self):
        runs = self.history_with_resolutions(ROUTINE)
        problems = dict(ns.profile_problems(runs, NOW))
        self.assertIn('14 markets quarantined each run', problems['streak:resolutions'])
        self.assertIn('--ack-resolution-problems 14', problems['streak:resolutions'])
        self.assertNotIn('streak:resolutions', dict(ns.profile_problems(runs, NOW, {'resolution_problems': 14})))

    def test_more_quarantined_than_acknowledged_alerts_again(self):
        runs = self.history_with_resolutions(ROUTINE)
        self.assertIn('streak:resolutions', dict(ns.profile_problems(runs, NOW, {'resolution_problems': 13})))

    def test_a_different_error_is_never_silenced_by_the_acknowledgement(self):
        """The 4 Dec outage was a KeyError, not a quarantine: it must alert even with an acknowledged baseline."""
        runs = self.history_with_resolutions([{'error': "KeyError: 'price'", 'identity': 'batch26', 'stage': 'resolutions'}])
        self.assertIn('streak:resolutions', dict(ns.profile_problems(runs, NOW, {'resolution_problems': 99})))

    def test_routine_plus_one_unknown_error_still_alerts(self):
        runs = self.history_with_resolutions(ROUTINE + [{'error': 'TimeoutError: x'}])
        self.assertIn('streak:resolutions', dict(ns.profile_problems(runs, NOW, {'resolution_problems': 99})))

    def test_truncated_failure_sample_is_not_trusted_as_routine(self):
        runs = self.history_with_resolutions(ROUTINE[:1], failed={'resolutions': 2})  # 2 failed, only 1 sampled
        self.assertIn('streak:resolutions', dict(ns.profile_problems(runs, NOW, {'resolution_problems': 99})))

    def test_other_profiles_ignore_the_resolutions_acknowledgement(self):
        runs = [r for r in healthy_history() if r['profile'] != 'discovery']
        runs += [run('discovery', NOW - i * 3 * HOUR - 60, failed={'markets': 1}, samples=ROUTINE) for i in range(1, 6)]
        self.assertIn('streak:discovery', dict(ns.profile_problems(runs, NOW, {'resolution_problems': 99})))

    def test_quotes_tolerate_a_few_closed_books(self):
        flaky = [dict(run('quotes', NOW - i * 5 * 60 - 30), ok={'quotes': 90}, failed={'quotes': 5}) for i in range(1, 10)]
        runs = [r for r in healthy_history() if r['profile'] != 'quotes'] + flaky
        self.assertNotIn('streak:quotes', dict(ns.profile_problems(runs, NOW)))


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / 'db.sqlite')

    def tearDown(self):
        self.tmp.cleanup()

    def test_new_market_recently_is_fine(self):
        make_db(self.db, [('1', NOW - 20 * DAY, NOW + 5 * DAY, False), ('2', NOW - 1 * DAY, NOW + 5 * DAY, False)])
        self.assertEqual(ns.db_problems(self.db, NOW), [])

    def test_no_new_market_for_days(self):
        make_db(self.db, [('1', NOW - 20 * DAY, NOW + 5 * DAY, False), ('2', NOW - 6 * DAY, NOW + 5 * DAY, False)])
        problems = dict(ns.db_problems(self.db, NOW))
        self.assertIn('new_markets', problems)
        self.assertIn('6.0 days', problems['new_markets'])

    def test_late_labels_counted_and_resolved_markets_ignored(self):
        make_db(self.db, [('1', NOW - DAY, NOW - 72 * HOUR, False), ('2', NOW - DAY, NOW - 72 * HOUR, True),
                          ('3', NOW - DAY, NOW - 10 * HOUR, False), ('4', NOW - DAY, NOW + 5 * DAY, False)])
        problems = dict(ns.db_problems(self.db, NOW))
        self.assertIn('1 markets are over 48 h', problems['late_labels'])  # only market 1: 2 is resolved, 3 is within 48 h

    def test_acknowledged_late_labels_are_quiet_until_more_appear(self):
        make_db(self.db, [('1', NOW - DAY, NOW - 72 * HOUR, False), ('2', NOW - DAY, NOW - 72 * HOUR, False)])
        self.assertEqual(ns.db_problems(self.db, NOW, ack={'late_labels': 2}), [])
        self.assertIn('late_labels', dict(ns.db_problems(self.db, NOW, ack={'late_labels': 1})))
        self.assertIn('(1 accepted;', dict(ns.db_problems(self.db, NOW, ack={'late_labels': 1}))['late_labels'])

    def test_missing_database_is_a_problem_not_a_crash(self):
        self.assertEqual(ns.db_problems(self.tmp.name + '/none.sqlite', NOW)[0][0], 'db')


class DiskTests(unittest.TestCase):
    Usage = namedtuple('Usage', 'total used free')

    def free(self, gb):
        return mock.patch('scripts.notify_status.shutil.disk_usage', return_value=self.Usage(40e9, 40e9 - gb * 1e9, gb * 1e9))

    def test_low_free_space(self):
        with self.free(2.0):
            problems, _ = ns.disk_problems('.', {}, NOW)
        self.assertEqual([k for k, _ in problems], ['disk_free'])

    def test_falling_fast_gives_days_left(self):
        state = {'disk_samples': [[NOW - 7 * DAY, 30e9]]}
        with self.free(10.0):  # 20 GB in 7 days = 2.86 GB/day -> about 3 days left
            problems, samples = ns.disk_problems('.', state, NOW)
        self.assertEqual([k for k, _ in problems], ['disk_days'])
        self.assertEqual(len(samples), 2)

    def test_slow_decline_and_first_run_are_quiet(self):
        with self.free(30.0):
            self.assertEqual(ns.disk_problems('.', {}, NOW)[0], [])
            self.assertEqual(ns.disk_problems('.', {'disk_samples': [[NOW - 7 * DAY, 30.5e9]]}, NOW)[0], [])

    def test_samples_not_added_every_run(self):
        with self.free(30.0):
            _, samples = ns.disk_problems('.', {'disk_samples': [[NOW - HOUR, 30e9]]}, NOW)
        self.assertEqual(len(samples), 1)


class DecideTests(unittest.TestCase):
    P = [('profile:rss', 'rss is STALE, last run 95 min ago')]

    def test_new_problem_is_sent_then_silent_then_reminded(self):
        msg, state = ns.decide(self.P, {}, NOW)
        self.assertEqual(msg['priority'], 'high')
        self.assertIn('NEW: rss is STALE', msg['body'])
        self.assertIsNone(ns.decide(self.P, state, NOW + 3 * HOUR)[0])
        msg, _ = ns.decide(self.P, state, NOW + 25 * HOUR)
        self.assertIn('STILL: rss is STALE', msg['body'])

    def test_recovery_message_once(self):
        _, state = ns.decide(self.P, {}, NOW)
        msg, state = ns.decide([], state, NOW + HOUR, heartbeat_hours=0)
        self.assertIn('RECOVERED: rss is STALE', msg['body'])
        self.assertEqual(msg['tags'], 'white_check_mark')
        self.assertIsNone(ns.decide([], state, NOW + 2 * HOUR, heartbeat_hours=0)[0])

    def test_heartbeat_only_when_due_and_ok(self):
        msg, state = ns.decide([], {}, NOW, heartbeat_hours=24)
        self.assertEqual(msg['title'], 'Collector OK')
        self.assertIsNone(ns.decide([], state, NOW + 5 * HOUR, heartbeat_hours=24)[0])
        self.assertIsNotNone(ns.decide([], state, NOW + 25 * HOUR, heartbeat_hours=24)[0])
        self.assertIsNone(ns.decide([], {}, NOW, heartbeat_hours=0)[0])

    def test_problem_changes_are_reported_individually(self):
        _, state = ns.decide(self.P, {}, NOW)
        both = self.P + [('new_markets', 'no new market seen for 4.0 days')]
        msg, _ = ns.decide(both, state, NOW + HOUR)
        self.assertEqual(msg['body'], 'NEW: no new market seen for 4.0 days')


class MainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        (t / 'art').mkdir()
        self.cfg = {'database': str(t / 'none.sqlite'), 'data_dir': str(t), 'artifact_dir': str(t / 'art')}
        self.topic = t / 'topic'
        self.topic.write_text('secret-topic\n', encoding='utf-8')
        self.state = t / 'art' / 'notify_state.json'
        patcher = mock.patch('scripts.notify_status.load_config', return_value=self.cfg)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_dry_run_sends_nothing_and_saves_nothing(self):
        pusher = mock.Mock()
        status = ns.main([], now=NOW, pusher=pusher)
        self.assertEqual(status, 2)
        pusher.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_send_pushes_logs_and_saves_state(self):
        pusher = mock.Mock()
        self.assertEqual(ns.main(['--send', '--topic-file', str(self.topic)], now=NOW, pusher=pusher), 2)
        topic, message = pusher.call_args[0]
        self.assertEqual(topic, 'secret-topic')
        self.assertIn('database not found', message['body'])
        self.assertNotIn('secret-topic', (Path(self.cfg['artifact_dir']) / 'alerts.log').read_text(encoding='utf-8'))
        self.assertIn('db', json.loads(self.state.read_text(encoding='utf-8'))['open'])
        pusher.reset_mock()  # same problems an hour later: no second push
        ns.main(['--send', '--topic-file', str(self.topic)], now=NOW + HOUR, pusher=pusher)
        pusher.assert_not_called()

    def test_acknowledgement_is_saved_only_with_send(self):
        ns.main(['--ack-resolution-problems', '14', '--ack-late-labels', '3'], now=NOW, pusher=mock.Mock())
        self.assertFalse(self.state.exists())  # a dry run can preview an acknowledgement but never saves it
        ns.main(['--send', '--topic-file', str(self.topic), '--ack-resolution-problems', '14', '--ack-late-labels', '3'],
                now=NOW, pusher=mock.Mock())
        self.assertEqual(json.loads(self.state.read_text(encoding='utf-8'))['ack'], {'resolution_problems': 14, 'late_labels': 3})
        ns.main(['--send', '--topic-file', str(self.topic)], now=NOW + HOUR, pusher=mock.Mock())  # later runs keep it
        self.assertEqual(json.loads(self.state.read_text(encoding='utf-8'))['ack']['resolution_problems'], 14)

    def test_failed_push_keeps_state_so_it_is_retried(self):
        pusher = mock.Mock(side_effect=OSError('network down'))
        self.assertEqual(ns.main(['--send', '--topic-file', str(self.topic)], now=NOW, pusher=pusher), 3)
        self.assertFalse(self.state.exists())

    def test_missing_topic_file_is_reported_not_crashed(self):
        pusher = mock.Mock()
        self.assertEqual(ns.main(['--send', '--topic-file', str(self.topic) + 'x'], now=NOW, pusher=pusher), 3)
        pusher.assert_not_called()


if __name__ == '__main__':
    unittest.main()
