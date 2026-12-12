"""Native preview and dispatch exercise the same synthetic quota snapshots."""
import json
from datetime import timedelta
from pathlib import Path
import unittest
from unittest.mock import Mock

from qp import ledger, pools, profiles
from qp.candidates import choose
from qp.collectors.base import CollectorError, QuotaReading
from qp.db import Database


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(Path(':memory:'))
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
        self.config = profiles.load({'accounts': accounts, 'channels': channels})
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

    def test_missing_reset_follows_known_reset_and_ties_keep_route_order(self):
        self.snapshot('plus')
        self.snapshot('pro', five=30)
        self.assertEqual('prosmall', choose(self.config, self.db, self.route, 'regular')[0]['id'])
        self.snapshot('plus', week=30, offset=1)
        self.assertEqual('plussmall', choose(self.config, self.db, self.route, 'regular')[0]['id'])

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
