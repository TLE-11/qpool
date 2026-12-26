"""Native preview and dispatch exercise the same synthetic quota snapshots."""
import json
from concurrent.futures import ThreadPoolExecutor, TimeoutError as WaitTimeout
from datetime import timedelta
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from qp import candidates, ledger, pools, profiles
from qp.candidates import choose
from qp.collectors.base import CollectorError, QuotaReading
from qp.db import Database
from qp.native import Native


class CandidateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / 'quota.db')
        self.addCleanup(self.db.close)
        self.now = ledger.now_utc() - timedelta(seconds=5)
        accounts, channels = [], []
        for aid in ('api', 'plus', 'pro'):
            paid = aid == 'api'
            pool = {'id': aid, 'kind': 'payg', 'billing': 'provider'} if paid else {
                'id': aid, 'kind': 'subscription', 'windows': [
                    {'key': 'five_hour'}, {'key': 'seven_day'},
                    {'key': 'special', 'scope': 'large'}, {'key': 'report', 'role': 'stat'}]}
            accounts.append({'id': aid, 'agent': 'openai_api' if paid else 'codex',
                             'source': {'expected_subject': 'private-' + aid, 'subject_field': 'id'},
                             'paid_enabled': paid, 'pools': [pool]})
            for model in ('small', 'large'):
                channels.append({'id': aid + model, 'type': 'native', 'model': model,
                                 'account_id': aid, 'pool_id': aid})
        self.raw = {'accounts': accounts, 'channels': channels}
        self.config = profiles.load(self.raw)
        pools.register(self.db, self.config)
        self.route = {'primary': ['apilarge', 'pluslarge', 'prolarge'],
                      'regular': ['apismall', 'plussmall', 'prosmall'],
                      'allow_api': True, 'account_strategy': 'earliest_reset'}

    def snapshot(self, aid, five=None, week=None, special=None, exhausted=None, offset=0):
        readings = [QuotaReading('codex', key, key, used_percent=100 if key == exhausted else 10,
                                 resets_at=self.now + timedelta(minutes=delay) if delay is not None else None)
                    for key, delay in [('five_hour', five), ('seven_day', week),
                                       ('special', special), ('report', 1)]]
        pools.apply_snapshot(self.db, self.config, aid, readings, self.now + timedelta(seconds=offset))

    def test_only_verified_exhaustion_allows_same_model_subscription_failover(self):
        self.snapshot('plus', exhausted='five_hour')
        self.snapshot('pro')
        source = next(c for c in self.config['channels'] if c['id'] == 'plussmall')
        def target(**changes):
            route = dict(self.route, auto_failover=True)
            route.update(changes)
            return candidates.failover_target(self.config, self.db, route, source, 'regular')
        self.assertIsNone(target(auto_failover=False))
        self.assertEqual('prosmall', target()['id'])
        with self.assertRaises(CollectorError):
            target(regular=['plussmall', 'apismall'])
        self.snapshot('pro', exhausted='seven_day', offset=1)
        with self.assertRaises(CollectorError):
            target()
        self.db.conn.execute("UPDATE quota_entries SET last_synced_at=NULL WHERE pool_id='plus' AND window_key='seven_day'")
        self.assertIsNone(target())
        self.db.conn.commit()
        self.snapshot('plus', offset=1, exhausted='special')
        self.assertIsNone(target())

    def test_blocked_failover_estimates_recovery_only_with_all_reset_times(self):
        source = next(c for c in self.config['channels'] if c['id'] == 'plussmall')
        route = dict(self.route, auto_failover=True)

        def rejection():
            with self.assertRaises(CollectorError) as error:
                candidates.failover_target(self.config, self.db, route, source, 'regular')
            return str(error.exception)

        def local(minutes):
            return (self.now + timedelta(minutes=minutes)).astimezone().strftime('%Y-%m-%d %H:%M:%S')

        self.snapshot('plus', five=5, week=45, exhausted='five_hour')
        with self.db.conn as db:
            db.execute("UPDATE quota_entries SET used_percent=100 WHERE pool_id='plus' AND window_key='seven_day'")
        self.snapshot('pro', week=30, exhausted='seven_day')
        self.assertIn(local(30), rejection())
        self.snapshot('pro', week=60, exhausted='seven_day', offset=1)
        self.assertIn(local(45), rejection())
        self.snapshot('pro', exhausted='seven_day', offset=2)
        self.assertNotIn('预计', rejection())

    def test_preflight_uses_dispatch_order_and_only_distinct_subscription_accounts(self):
        import copy
        source = next(c for c in self.config['channels'] if c['id'] == 'plussmall')
        # A third account lets the two ordering strategies disagree.
        third = copy.deepcopy(self.raw['accounts'][-1])
        third.update(id='other')
        third['source']['expected_subject'] = 'private-other'
        third['pools'][0]['id'] = 'other'
        self.raw['accounts'].append(third)
        for model in ('small', 'large'):
            self.raw['channels'].append(dict(source, id='other'+model, model=model, account_id='other', pool_id='other'))
        self.config = profiles.load(self.raw)
        pools.register(self.db, self.config)
        self.snapshot('plus', exhausted='five_hour')
        self.snapshot('pro', five=55)
        self.snapshot('other', five=10)
        route = dict(self.route, auto_failover=True)
        route['primary'].append('otherlarge')
        route['regular'].append('othersmall')
        for strategy, first in [('ordered', 'pro'), ('earliest_reset', 'other')]:
            route['account_strategy'] = strategy
            options = candidates.preview_failover(self.config, self.db, route, source)['options']
            self.assertEqual({'pro', 'other'}, {o['account_id'] for o in options})
            self.assertEqual((first, 'selected'), (options[0]['account_id'], options[0]['state']))
            actual = candidates.failover_target(self.config, self.db, route, source, 'regular')
            self.assertEqual(first, actual['account_id'])

    def test_preview_ranks_accounts_using_only_selected_models_limit_windows(self):
        self.snapshot('plus', five=60, week=90, special=10)
        self.snapshot('pro', five=120, week=20)
        self.db.conn.execute('PRAGMA query_only=ON')
        selected, error, rows = choose(self.config, self.db.conn, self.route, 'regular')
        self.assertEqual(('prosmall', ''), (selected['id'], error))
        self.assertEqual(['selected'] + ['available'] * 5, [r['state'] for r in rows])
        self.assertEqual(ledger.iso(self.now + timedelta(minutes=20)), rows[0]['resets_at'])
        self.assertNotIn('private-', json.dumps(rows))
        refresh = Mock()
        self.assertEqual((selected, error, rows), choose(self.config, self.db, self.route, 'regular', refresh=refresh))
        refresh.assert_not_called()
        self.assertEqual('pluslarge', choose(self.config, self.db, self.route, 'primary')[0]['id'])
        del self.route['account_strategy']
        self.assertEqual('plussmall', choose(self.config, self.db, self.route, 'regular')[0]['id'])

    def test_failover_recovery_waits_for_all_depleted_windows_and_requires_fresh_evidence(self):
        source = next(c for c in self.config['channels'] if c['id'] == 'plussmall')

        def standby():
            return candidates.preview_failover(self.config, self.db, self.route, source)['options'][0]

        self.snapshot('pro', five=10, week=45, special=90, exhausted='five_hour')
        self.assertEqual(ledger.iso(self.now + timedelta(minutes=10)), standby()['recover_at'])
        self.snapshot('pro', five=10, week=45, special=90, exhausted='seven_day', offset=1)
        recovery = ledger.iso(self.now + timedelta(minutes=45))
        self.assertEqual(recovery, standby()['recover_at'])  # earlier reset is a healthy window
        with self.db.conn as db:
            db.execute("UPDATE quota_entries SET used_percent=100 WHERE pool_id='pro'")
        row = standby()
        self.assertEqual(('blocked', None, recovery), (row['state'], row['resets_at'], row['recover_at']))
        self.assertIn('5 小时', row['reason'])
        self.assertIn('每周', row['reason'])
        with self.db.conn as db:
            db.execute("UPDATE quota_entries SET resets_at=NULL WHERE pool_id='pro' AND window_key='five_hour'")
        self.assertIsNone(standby()['recover_at'])
        with self.db.conn as db:
            db.execute("UPDATE quota_entries SET last_synced_at=NULL WHERE pool_id='pro' AND window_key='five_hour'")
        self.assertIsNone(standby()['recover_at'])
        self.assertIn('同步', standby()['reason'])
        self.snapshot('pro', five=10, week=45, exhausted='seven_day', offset=2)
        self.config['pools']['pro']['expires_at'] = ledger.iso(self.now + timedelta(minutes=30))
        self.assertIsNone(standby()['recover_at'])

    def test_missing_reset_follows_known_reset_and_ties_keep_route_order(self):
        self.snapshot('plus')
        self.snapshot('pro', five=30)
        self.assertEqual('prosmall', choose(self.config, self.db, self.route, 'regular')[0]['id'])
        self.snapshot('plus', week=30, offset=1)
        self.assertEqual('plussmall', choose(self.config, self.db, self.route, 'regular')[0]['id'])

    def test_ordered_live_stops_at_first_subscription_but_preview_and_reset_order_scan_all(self):
        self.snapshot('plus', five=60)
        ordered = dict(self.route, account_strategy='ordered')
        refresh = Mock(side_effect=lambda aid: self.snapshot(aid, five=10, offset=1))
        selected, _, _ = choose(self.config, self.db, ordered, 'regular', refresh=refresh, live=True)
        self.assertEqual('plussmall', selected['id'])
        refresh.assert_not_called()
        _, _, rows = choose(self.config, self.db, ordered, 'regular')
        self.assertEqual(6, len(rows))
        self.assertEqual('unknown', next(r['state'] for r in rows if r['account_id'] == 'pro'))
        selected, _, _ = choose(self.config, self.db, self.route, 'regular', refresh=refresh, live=True)
        refresh.assert_called_once_with('pro')
        self.assertEqual('prosmall', selected['id'])

    def test_paid_fallback_rechecks_expiry_recovery_and_model_without_polling(self):
        self.snapshot('plus', five=1, exhausted='five_hour')
        self.snapshot('pro', week=60, exhausted='seven_day')
        channel, _, _ = choose(self.config, self.db, self.route, 'regular')
        self.assertEqual('apismall', channel['id'])
        args = (self.config, self.db.path, self.route, 'regular')
        with patch.object(pools, 'sync_accounts') as poll:
            candidates.check_paid_fallback(*args, channel)
            with self.assertRaises(CollectorError):
                candidates.check_paid_fallback(*args, dict(channel, model='large'))
            with patch.object(ledger, 'now_utc', return_value=self.now + timedelta(seconds=61)) as clock:
                with self.assertRaisesRegex(CollectorError, '订阅额度尚未确认'):
                    candidates.check_paid_fallback(*args, channel)
                clock.assert_called_once()
            self.snapshot('plus', five=15, offset=1)
            with self.assertRaises(CollectorError):
                candidates.check_paid_fallback(*args, channel)
            poll.assert_not_called()

    def test_concurrent_refresh_shares_result_per_account_and_honors_waiter_deadline(self):
        config_path = self.db.path.parent / 'pools.json'
        config_path.write_text(json.dumps(self.raw))
        with patch.object(profiles, 'config_path', return_value=config_path):
            native = Native(self.db.path, threading.Lock())
            self.addCleanup(native.close)
            for fails in (False, True):
                entered, release = threading.Event(), threading.Event()

                def collect(db, *, apply, account_id, deadline):
                    if account_id == 'plus':
                        entered.set()
                        self.assertTrue(release.wait(3))
                    return {'errors': ['failed'] if fails and account_id == 'plus' else []}

                with self.subTest(fails=fails), patch.object(pools, 'sync_accounts', side_effect=collect) as poll, \
                        ThreadPoolExecutor(max_workers=2) as workers:
                    first = workers.submit(native.refresh, 'plus')
                    try:
                        self.assertTrue(entered.wait(2))
                        second = workers.submit(native.refresh, 'plus')
                        with self.assertRaises(WaitTimeout):
                            second.result(timeout=.05)
                        native.refresh('pro')
                        with self.assertRaises(CollectorError):
                            native.refresh('plus', deadline=time.monotonic() + .02)
                    finally:
                        release.set()
                    for future in (first, second):
                        if fails:
                            with self.assertRaises(CollectorError):
                                future.result(timeout=2)
                        else:
                            future.result(timeout=2)
                    self.assertEqual(['plus', 'pro'], [c.kwargs['account_id'] for c in poll.call_args_list])

    def test_bound_account_and_manual_model_take_precedence_over_reset(self):
        self.snapshot('plus', five=60)
        self.snapshot('pro', five=10)
        selected, _, _ = choose(self.config, self.db, self.route, 'regular', bound_account='plus')
        self.assertEqual('plussmall', selected['id'])
        selected, _, _ = choose(self.config, self.db, self.route, 'regular',
                                bound_account='plus', manual_model='large')
        self.assertEqual('pluslarge', selected['id'])
        self.snapshot('plus', exhausted='seven_day', offset=1)
        self.assertIsNone(choose(self.config, self.db, self.route, 'regular', bound_account='plus')[0])

    def test_unknown_blocks_spend_until_rechecked_once_even_with_two_models(self):
        self.snapshot('plus', five=5, exhausted='seven_day')
        self.snapshot('pro', five=-1)
        selected, error, rows = choose(self.config, self.db, self.route, 'regular')
        self.assertIsNone(selected)
        self.assertIn('订阅额度尚未确认', error)
        self.assertIn('每周', rows[0]['reason'])
        self.assertEqual('unknown', rows[2]['state'])
        self.assertTrue(all(r['state'] == 'blocked' for r in rows if r['account_id'] == 'api'))
        refresh = Mock(side_effect=lambda aid: self.snapshot(aid, five=50, offset=1))
        selected, _, _ = choose(self.config, self.db, self.route, 'regular', refresh=refresh)
        refresh.assert_called_once_with('pro')
        self.assertEqual('prosmall', selected['id'])

    def test_failed_refresh_is_private_and_does_not_hide_ready_subscription(self):
        self.snapshot('pro')
        refresh = Mock(side_effect=CollectorError('private-error'))
        selected, _, rows = choose(self.config, self.db, self.route, 'regular', refresh=refresh)
        self.assertEqual('prosmall', selected['id'])
        refresh.assert_called_once_with('plus')
        self.assertNotIn('private-', json.dumps(rows))
        self.assertTrue(all(r['state'] == 'blocked' for r in rows if r['account_id'] == 'api'))

    def test_paid_fallback_requires_both_permissions_and_respects_model_availability(self):
        self.snapshot('plus', five=10)
        self.snapshot('pro', week=5, exhausted='five_hour')
        next(c for c in self.config['channels'] if c['id'] == 'pluslarge')['available'] = False
        selected, _, rows = choose(self.config, self.db, self.route, 'regular')
        self.assertEqual('apismall', selected['id'])
        self.assertEqual('blocked', rows[0]['state'])
        self.assertIn('主力组', rows[0]['reason'])
        self.route['allow_api'] = False
        self.assertIsNone(choose(self.config, self.db, self.route, 'regular')[0])
        self.route['allow_api'] = True
        self.config['accounts']['api']['paid_enabled'] = False
        self.assertIsNone(choose(self.config, self.db, self.route, 'regular')[0])
