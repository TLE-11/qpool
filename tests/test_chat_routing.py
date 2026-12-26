"""Exercise chat-local choices on both the HTTP and model-synchronizing desktop paths."""
import copy
import json
import sqlite3
import unittest
from unittest.mock import patch

import test_api_accounts as accounts
import test_control as control
import test_desktop_switch as hot
from qp.native import digest


class ChatRoutingTests(unittest.TestCase):
    setUp = hot.HotSwitchTests.setUp
    tearDown = hot.HotSwitchTests.tearDown
    request = hot.HotSwitchTests.request
    body = hot.HotSwitchTests.body
    new_turn = hot.HotSwitchTests.new_turn
    mode = hot.HotSwitchTests.mode
    completed_receipts = hot.HotSwitchTests.completed_receipts
    prepare = control.ControlTests.prepare
    controlled = control.ControlTests.controlled
    connect_api = accounts.APIAccountTests.connect_api
    subscription_priority_fixture = accounts.APIAccountTests.subscription_priority_fixture
    sid = digest('native-session')[:16]

    def post(self, action, status=200, **data):
        payload = {'session': self.sid, **data}
        code, raw = self.request(payload, path='/api/sessions/' + action,
                                 headers={'X-Qpool-Request': '1', 'Authorization': ''})
        self.assertEqual(status, code, raw)
        return json.loads(raw)

    def chat(self):
        self.completed_receipts()
        return self.native.status()['chats'][self.sid]

    def send(self, body, account, **kwargs):
        status, raw = self.request(body, **kwargs)
        self.assertEqual(200, status, raw)
        # The fixture's two subscriptions have the same display label. Check
        # which adapter actually received the work, independently of the UI.
        self.assertEqual('Bearer ' + account, self.requests[-1][2]['Authorization'])
        self.assertEqual(body['input'], self.requests[-1][1]['input'])

    def subscriptions(self, controlled=False):
        plus, paid = self.subscription_priority_fixture()

        def distinguish(account, **kwargs):
            adapter = copy.copy(self.adapter_mock.return_value)
            adapter.key = account['id']
            return adapter

        self.adapter_mock.side_effect = distinguish
        body = self.controlled(self.prepare()) if controlled else self.body()
        self.send(body, plus)
        chat = self.chat()
        self.assertEqual(plus, chat['account_id'])
        self.assertEqual([self.aid], chat['targets'])
        return body, {'source_account_id': plus, 'target_account_id': self.aid, 'confirm': True}, paid

    def exhaust(self, aid, used=100):
        with sqlite3.connect(self.native.db_path) as db:
            self.assertGreater(db.execute('UPDATE quota_entries SET used_percent=? WHERE pool_id=?',
                                          (used, aid + '-subscription')).rowcount, 0)

    def automatic(self, controlled=False):
        body, move, _ = self.subscriptions(controlled)
        source = move['source_account_id']
        self.native.save_route(dict(self.native.active, apply_to_active=True, auto_failover=True))
        self.exhaust(source)
        return body, source

    def test_draft_coverage_and_automatic_targets_are_narrower_than_manual_moves(self):
        body, move, paid = self.subscriptions()
        source = move['source_account_id']
        route = dict(self.native.active, auto_failover=True, apply_to_active=True)
        draft = {'primary': route['primary'], 'regular': [source+'-gpt-test-small', paid+'-gpt-test-small']}

        def coverage():
            status, raw = self.request(draft, path='/api/routes/failover', headers={'X-Qpool-Request':'1'})
            self.assertEqual(200, status, raw)
            return {m['model']: m['accounts'] for m in json.loads(raw)['models']}

        self.assertEqual({'gpt-test-small': [source], 'gpt-test-large': [source, self.aid]}, coverage())
        self.assertNotIn('auto_failover', self.native.active)

        def apply():
            status, raw = self.request(dict(route, **draft), path='/api/routes/apply',
                                       headers={'X-Qpool-Request':'1'})
            self.assertEqual(200, status, raw)

        apply()
        current = dict(account_id=source, model='gpt-test-small')
        self.assertEqual([self.aid], self.chat()['targets'])
        excluded = self.post('failover', **current)['options']
        self.assertEqual([(self.aid, 'excluded')], [(o['account_id'], o['state']) for o in excluded])
        self.assertIn('未勾选', excluded[0]['reason'])
        draft['regular'].append(self.small)
        self.assertEqual([source, self.aid], coverage()['gpt-test-small'])
        apply()
        self.assertEqual('selected', self.post('failover', **current)['options'][0]['state'])
        self.exhaust(source)
        self.send(self.new_turn(body, '继续'), self.aid)
        changed = self.post('failover', **current)
        self.assertIn('变更', changed['message'])
        self.assertEqual(dict(account_id=self.aid, model=current['model']), changed['current'])

    def test_preflight_is_read_only_and_observes_quota_unknowns_and_manual_priority(self):
        from pathlib import Path
        from qp import profiles
        _, move, paid = self.subscriptions(controlled=True)
        current = dict(account_id=move['source_account_id'], model='gpt-test-small')
        self.assertIn('未开启', self.post('failover', **current)['message'])
        self.native.save_route(dict(self.native.active, auto_failover=True, apply_to_active=True))
        self.post('failover', 400, session='bad')
        self.post('failover', 400, session='0'*16)
        self.mode('native')
        self.assertIn('未使用', self.post('failover', **current)['message'])
        self.mode('qpool')
        self.exhaust(self.aid)
        self.assertEqual('blocked', self.post('failover', **current)['options'][0]['state'])
        with sqlite3.connect(self.native.db_path) as db:
            db.execute('UPDATE quota_entries SET last_synced_at=NULL WHERE pool_id=?', (self.aid+'-subscription',))
        files = [self.native.path, profiles.config_path(), Path(self.native.receipt_path), self.native.db_path]
        before = [p.read_bytes() for p in files]
        with patch.object(self.native, 'refresh') as refresh, patch.object(profiles, 'credentials') as creds:
            result = self.post('failover', **current)
            refresh.assert_not_called()
            creds.assert_not_called()
        self.assertEqual([(self.aid, 'unknown')], [(o['account_id'], o['state']) for o in result['options']])
        self.assertNotIn(paid, json.dumps(result))
        self.assertNotIn('synthetic', json.dumps(result))
        self.assertEqual(before, [p.read_bytes() for p in files])
        self.assertEqual(1, len(self.requests))
        self.native.refresh(self.aid)
        self.post('migrate', **move)
        self.assertIn('手动', self.post('failover', **current)['message'])
        self.assertEqual(self.aid, self.chat()['pending'])

    def test_stream_failure_does_not_undo_a_move_or_replay_history(self):
        body, source = self.automatic()
        self.stream_error = 'response.failed'
        second = self.new_turn(body, 'private prompt')
        self.send(second, self.aid)
        row = self.completed_receipts()[-1]
        self.assertEqual(('failed', self.aid), (row['status'], self.chat()['account_id']))
        self.assertIn('已自动切换', row['account_policy'])
        self.assertNotIn('未自动切换', row['error'])
        self.assertIn('未自动重发', row['error'])
        self.assertEqual(2, len(self.requests))
        self.stream_error = None
        self.send(self.new_turn(second, '翻译 again'), self.aid)
        chat = self.chat()
        history = self.post('failover', account_id=chat['account_id'], model=chat['model'])['history']
        self.assertEqual([('request', 'completed'), ('auto', 'failed'), ('request', 'completed')],
                         [(h['kind'], h['status']) for h in history])
        self.assertEqual((source, self.aid), (history[1]['source'], history[1]['target']))
        self.assertIn('未自动重发', history[1]['action'])
        self.assertNotIn('private prompt', json.dumps(history))
        self.assertNotIn('secret upstream detail', json.dumps(history))
        # Existing receipts get neutral wording without rewriting the audit log.
        old = '上游生成失败；未自动切换账号或重放'
        with self.native.receipts() as db:
            db.execute('UPDATE requests SET error=? WHERE id=?', (old, row['id']))
        self.assertNotIn('未自动切换', self.native.status()['sessions'][1]['error'])
        self.assertEqual(old, self.completed_receipts()[1]['error'])

    def test_declined_switch_is_not_a_model_request_or_a_new_binding(self):
        body, source = self.automatic()
        self.exhaust(self.aid)
        totals = self.console.analytics(1)['totals']
        code, _ = self.request(self.new_turn(body, 'continue'))
        self.assertEqual(502, code)
        chat = self.chat()
        self.assertEqual(source, chat['account_id'])
        history = self.post('failover', account_id=source, model=chat['model'])['history']
        failed = history[0]
        self.assertEqual(('auto', 'rejected', source, None),
                         (failed['kind'], failed['status'], failed['source'], failed['target']))
        self.assertIn('耗尽', failed['reason'])
        self.assertIn('同步', failed['action'])
        self.assertEqual(1, len(self.requests))
        self.assertEqual(totals, self.console.analytics(1)['totals'])
        # A different chat must never inherit the refusal or the first chat's binding.
        self.exhaust(self.aid, 10)
        self.send(self.body(), self.aid, headers={'session_id': 'other'})
        other = self.post('failover', session=digest('other')[:16], account_id=self.aid, model=chat['model'])
        self.assertEqual(['request'], [h['kind'] for h in other['history']])

    def test_automatic_switch_sticks_until_next_depletion_and_keeps_history(self):
        body, source = self.automatic()
        self.assertEqual(502, self.request(body)[0])  # same-turn retry
        body['input'].append({'type':'function_call_output', 'call_id':'a', 'output':'result'})
        self.assertEqual(502, self.request(body)[0])
        self.assertEqual(502, self.request(body, path='/switch/v1/responses/compact')[0])
        self.assertEqual(source, self.chat()['account_id'])
        second = self.new_turn(body, '实现算法')
        self.send(second, self.aid)
        self.assertEqual('gpt-test-small', self.requests[-1][1]['model'])
        self.assertIn('自动切换', self.completed_receipts()[-1]['account_policy'])
        self.native.bindings.clear()
        self.exhaust(source, 10)
        third = self.new_turn(second, '实现算法')
        self.send(third, self.aid)
        self.assertEqual('gpt-test-large', self.requests[-1][1]['model'])
        self.exhaust(self.aid)
        self.send(self.new_turn(third, '翻译 hello'), source)
        self.assertEqual(source, self.chat()['account_id'])
        self.assertEqual(4, len(self.requests))
        self.assertEqual(self.config, (self.home / 'config.toml').read_bytes())

    def test_auto_control_deferred_busy_recovery_and_no_replay(self):
        _, source = self.automatic(controlled=True)
        plan = self.controlled(self.prepare(text='实现并发算法'))
        self.assertEqual('gpt-test-small', plan['model'])
        self.assertEqual(502, self.request(plan, path='/switch/v1/responses/compact')[0])
        self.assertEqual(source, self.chat()['account_id'])
        with self.native.slots, self.native.slots, self.native.slots, self.native.slots:
            self.assertEqual(429, self.request(plan)[0])
        busy = self.post('failover', account_id=source, model='gpt-test-small')['history'][0]
        self.assertEqual(('rejected', self.aid), (busy['status'], busy['target']))
        self.assertIn('繁忙', busy['reason'])
        self.exhaust(source, 10)
        self.assertEqual(502, self.request(plan)[0])
        self.assertEqual(source, self.chat()['account_id'])
        self.assertEqual(1, len(self.requests))
        self.exhaust(source)
        self.failure = True
        self.assertEqual(429, self.request(plan)[0])
        self.assertEqual(2, len(self.requests))
        self.assertEqual(self.aid, self.chat()['account_id'])
        self.failure = False
        plan['input'].append({'type':'function_call_output', 'call_id':'a', 'output':'result'})
        self.send(plan, self.aid)
        self.assertIsNone(self.completed_receipts()[-1]['task_id'])
        event = self.post('failover', account_id=self.aid, model=plan['model'])['history'][0]
        self.assertEqual('completed', event['status'])
        self.assertEqual(('failed', 'tool'),
                         (event['first_status'], event['followups'][0]['kind']))

    def test_auto_retry_recovers_without_recounting_or_overwriting_the_first_attempt(self):
        first, source = self.automatic()
        first['input'].append({'type': 'reasoning', 'encrypted_content': 'opaque-history'})
        question = self.new_turn(first, 'private question')
        self.failure = True
        self.assertEqual(429, self.request(question)[0])
        self.assertEqual(self.aid, self.chat()['account_id'])
        self.assertEqual(2, len(self.requests))
        self.failure = False
        self.native.bindings.clear()
        self.send(question, self.aid)
        rows = self.completed_receipts()
        self.assertEqual(['completed', 'failed', 'completed'], [r['status'] for r in rows])
        self.assertEqual([True, True, False], [bool(r['task_id']) for r in rows])
        query = dict(account_id=self.aid, model='gpt-test-small')
        history = self.post('failover', **query)['history']
        self.assertEqual(['auto', 'request'], [e['kind'] for e in history])
        event = history[0]
        self.assertEqual('completed', event['status'])
        self.assertEqual((source, self.aid, 'failed', ''),
                         (event['source'], event['target'], event['first_status'], event['action']))
        self.assertEqual([dict(kind='retry', status='completed', at=rows[-1]['started'])], event['followups'])
        self.assertNotIn('opaque-history', json.dumps(history))
        self.assertNotIn('private question', json.dumps(history))
        self.assertNotIn('secret upstream detail', json.dumps(history))
        self.assertEqual(3, len(self.requests))

        # A later tool failure must not be hidden by the successful retry.
        question['input'].extend([{'type': 'custom_tool_call_output', 'call_id': 'x', 'output': 'private tool'},
                                  {'role': 'developer', 'content': 'catalog'}])
        self.stream_error = 'response.failed'
        self.send(question, self.aid)
        self.completed_receipts()
        self.stream_error = None
        self.send(question, self.aid, path='/switch/v1/responses/compact')
        self.completed_receipts()
        event = self.post('failover', **query)['history'][0]
        self.assertEqual('failed', event['status'])
        self.assertEqual([('retry', 'completed'), ('tool', 'failed')],
                         [(r['kind'], r['status']) for r in event['followups']])
        self.assertNotIn('private tool', json.dumps(event))
        self.assertEqual(5, len(self.requests))
        # Successful compaction cannot settle the tool failure. The next
        # question must poll even though the stored snapshot still looks good.
        self.readings.side_effect = TimeoutError()
        self.assertEqual(502, self.request(self.new_turn(question, 'continue'))[0])
        self.assertEqual(self.aid, self.chat()['account_id'])
        self.assertEqual(5, len(self.requests))
        self.assertIn('刷新失败', self.post('failover', **query)['history'][0]['reason'])

    def test_upstream_limit_requires_fresh_evidence_on_next_question(self):
        from dataclasses import replace
        first, move, _ = self.subscriptions()
        source = move['source_account_id']
        self.native.save_route(dict(self.native.active, apply_to_active=True, auto_failover=True))
        failed = self.new_turn(first, 'first failure')
        self.failure = True
        self.assertEqual(429, self.request(failed)[0])
        self.assertEqual(2, len(self.requests))
        self.assertEqual(source, self.chat()['account_id'])
        # The first poll still reports remaining quota. Do not infer exhaustion.
        again = self.new_turn(failed, 'still on source')
        self.assertEqual(429, self.request(again)[0])
        self.assertEqual('Bearer ' + source, self.requests[-1][2]['Authorization'])
        self.assertEqual(3, len(self.requests))
        previous_model = self.requests[-1][1]['model']
        self.failure = False
        self.send(again, source, path='/switch/v1/responses/compact')
        self.completed_receipts()
        self.readings.return_value = [replace(self.readings.return_value[0], used_percent=100)]
        self.send(self.new_turn(again, '翻译 hello'), self.aid)
        self.assertEqual(5, len(self.requests))
        self.assertEqual(previous_model, self.requests[-1][1]['model'])

    def test_auto_rechecks_both_accounts_after_adapter_wait(self):
        body, source = self.automatic()
        question = self.new_turn(body, '继续')
        for account, used in [(source, 10), (self.aid, 100)]:
            with patch.object(self.adapter_mock.return_value, 'ensure',
                              side_effect=lambda: self.exhaust(account, used)):
                self.assertEqual(502, self.request(question)[0])
            self.assertEqual(source, self.chat()['account_id'])
            self.assertEqual(1, len(self.requests))
            with self.native.receipts() as db:
                pin = db.execute('SELECT turn FROM desktop_turns WHERE session=?', (self.sid,)).fetchone()
                self.assertEqual(body['client_metadata']['turn_id'], pin['turn'])
            event = self.post('failover', account_id=source, model='gpt-test-small')['history'][0]
            self.assertEqual(('rejected', self.aid), (event['status'], event['target']))
            self.assertIn('已变化' if account == source else '额度不可用', event['reason'])
            self.exhaust(account, 100 if account == source else 10)
        self.send(question, self.aid)

    def test_retry_success_clears_recheck_but_a_failed_compaction_requires_one(self):
        body, move, _ = self.subscriptions()
        source = move['source_account_id']
        self.native.save_route(dict(self.native.active, apply_to_active=True, auto_failover=True))
        self.readings.reset_mock()
        question = self.new_turn(body, 'first attempt')
        self.failure = True
        self.assertEqual(429, self.request(question)[0])
        self.failure = False
        self.send(question, source)
        self.send(question, source, path='/switch/v1/responses/compact')
        next_question = self.new_turn(question, 'continue')
        self.send(next_question, source)
        self.readings.assert_not_called()

        self.failure = True
        self.assertEqual(429, self.request(next_question, path='/switch/v1/responses/compact')[0])
        self.failure = False
        self.send(self.new_turn(next_question, 'still available'), source)
        self.readings.assert_called_once()

    def test_auto_does_not_override_pending_manual_move(self):
        _, source = self.automatic(controlled=True)
        delayed = self.controlled(self.prepare())
        self.post('migrate', target_account_id=self.aid, confirm=True)
        self.assertEqual(502, self.request(delayed)[0])
        self.assertEqual(source, self.chat()['account_id'])
        self.assertEqual(self.aid, self.chat()['pending'])
        event = self.post('failover', account_id=source, model='gpt-test-small')['history'][0]
        self.assertEqual(('auto', 'rejected', self.aid), (event['kind'], event['status'], event['target']))
        self.assertIn('手动', event['reason'])
        self.send(self.controlled(self.prepare()), self.aid)
        self.assertNotIn('自动切换', self.completed_receipts()[-1]['account_policy'])

    def test_auto_no_paid_fallback_or_move_after_publication(self):
        _, source = self.automatic(controlled=True)
        delayed = self.controlled(self.prepare())
        self.exhaust(self.aid)
        self.assertEqual(502, self.request(delayed)[0])
        event = self.post('failover', account_id=source, model='gpt-test-small')['history'][0]
        self.assertEqual(('rejected', source, self.aid), (event['status'], event['source'], event['target']))
        self.assertEqual(502, self.request(self.new_turn(delayed, 'next'))[0])
        self.exhaust(self.aid, 10)
        self.native.save_route(dict(self.native.active, apply_to_active=True, auto_failover=False))
        self.assertNotIn('auto_failover', self.native.active)
        self.assertEqual(502, self.request(delayed)[0])
        event = self.post('failover', account_id=source, model='gpt-test-small')['history'][0]
        self.assertEqual(('auto', 'rejected', self.aid), (event['kind'], event['status'], event['target']))
        self.assertIn('方案', event['reason'])
        self.assertEqual(502, self.request(self.new_turn(delayed, 'next'))[0])
        self.assertEqual(source, self.chat()['account_id'])
        self.assertEqual(1, len(self.requests))

    def test_per_chat_mode_is_shared_by_both_entries_and_other_chats_follow_default(self):
        first = self.body()
        self.send(first, 'private-adapter-key')
        self.assertEqual('default', self.chat()['mode'])
        self.post('mode', mode='native')
        first['input'].append({'type': 'function_call_output', 'call_id': '1', 'output': 'keep'})
        self.send(first, 'private-adapter-key')
        self.send(self.controlled(self.prepare()), 'synthetic-access-secret')
        self.send(self.body(), 'private-adapter-key', headers={'session_id': 'other'})
        self.post('mode', mode='qpool')
        self.mode('native')
        self.send(self.new_turn(first, '翻译 again'), 'private-adapter-key')
        self.send(self.controlled(self.prepare(threadId='other')), 'synthetic-access-secret',
                  headers={'session_id': 'other'})
        self.post('mode', mode='default')
        self.send(self.controlled(self.prepare()), 'synthetic-access-secret')
        self.assertEqual('default', self.chat()['mode'])

    def test_pending_move_skips_tools_and_native_turn_then_survives_quota_exhaustion(self):
        body, move, _ = self.subscriptions()
        plus = move['source_account_id']
        original = self.native.status()['sessions'][0]
        self.post('migrate', **move)
        self.assertEqual(original, self.native.status()['sessions'][0])
        self.native.bindings.clear()
        body['input'].append({'type': 'function_call_output', 'call_id': '1', 'output': 'old tool'})
        self.send(body, plus)
        self.post('mode', mode='native')
        native = self.new_turn(body, 'continue directly')
        self.send(native, 'synthetic-access-secret')
        self.assertEqual(self.aid, self.chat()['pending'])
        self.post('mode', mode='qpool')

        def quota(db, pool, model):
            return {'state': 'blocked' if pool['account_id'] == plus else 'ready'}

        next_turn = self.new_turn(native, '实现并发算法')
        with patch('qp.native.pools.evaluate', side_effect=quota):
            self.send(next_turn, self.aid)
        self.assertEqual('gpt-test-small', self.requests[-1][1]['model'])
        self.assertIsNone(self.chat()['pending'])
        self.native.bindings.clear()
        self.send(self.new_turn(next_turn, '实现另一个算法'), self.aid)
        self.assertEqual('gpt-test-large', self.requests[-1][1]['model'])
        self.assertEqual(self.aid, self.chat()['account_id'])
        history = self.post('failover', account_id=self.aid, model='gpt-test-large')['history']
        self.assertEqual(['request', 'manual', 'request'], [h['kind'] for h in history])
        self.assertEqual((plus, self.aid), (history[1]['source'], history[1]['target']))
        latest, moved, direct, tool, first = self.native.status()['sessions']
        self.assertEqual(original, first)
        self.assertEqual(first['account'], moved['account'])  # The two masked names collide.
        self.assertEqual([plus, plus, self.aid, self.aid],
                         [r['account_id'] for r in (first, tool, moved, latest)])
        self.assertEqual(self.aid, direct['account_id'])
        report = self.console.analytics(1)
        self.assertEqual((5, 3, 1, 1), tuple(report['totals'][k] for k in ('requests', 'tasks', 'retained', 'native')))
        self.assertEqual({plus: 1, self.aid: 2}, {a['account_id']: a['tasks'] for a in report['accounts']})
        self.assertIn('原生直通', direct['account_policy'])
        self.assertIn('自动路由', first['account_policy'])
        self.assertIn('尚未生效', tool['account_policy'])
        self.assertIn('切换', moved['account_policy'])
        self.assertIn('切换', latest['account_policy'])

    def test_local_account_note_survives_model_refresh_without_changing_routing(self):
        def note(value, account_id=self.aid, code=200):
            status, raw = self.request({'account_id': account_id, 'note': value},
                                       path='/api/accounts/note', headers={'X-Qpool-Request': '1'})
            self.assertEqual(code, status, raw)

        original = self.native.status()['active_revision']
        adapter = self.adapter_mock.return_value
        def refresh():
            # The model sync has read the account, but has not saved the new catalog yet.
            note('  主力  ')
            return adapter.models
        with patch.object(adapter, 'refresh_models', create=True, side_effect=refresh):
            self.assertEqual([], self.native.sync_models(self.aid)['errors'])
        for invalid in (None, 'x' * 61, 'sk-synthetic-test'):
            note(invalid, code=400)
        note('test', 'missing', code=400)
        info = self.console.snapshot()['native']
        self.assertEqual({self.aid: '主力'}, info['account_notes'])
        self.assertEqual(original, info['active_revision'])
        self.assertNotIn('主力', (self.root / 'pools.json').read_text())
        note('task-work')
        self.assertEqual('task-work', self.native.status()['account_notes'][self.aid])
        note('')
        self.assertEqual({}, self.native.status()['account_notes'])

    def test_control_only_moves_on_execution_and_stale_plans_cannot_move_it_back(self):
        _, move, _ = self.subscriptions(controlled=True)
        plus = move['source_account_id']
        old = self.controlled(self.prepare())
        self.post('migrate', **move)
        plan = self.controlled(self.prepare())
        self.send(plan, plus, path='/switch/v1/responses/compact')
        chat = self.chat()
        self.assertEqual((plus, self.aid), (chat['account_id'], chat['pending']))
        self.send(plan, self.aid)
        self.assertEqual(502, self.request(old)[0])
        self.assertEqual(502, self.request(old, path='/switch/v1/responses/compact')[0])
        self.assertEqual(3, len(self.requests))
        plan['input'].append({'type': 'function_call_output', 'call_id': '1', 'output': 'new tool'})
        self.send(plan, self.aid)
        self.assertEqual(self.aid, self.chat()['account_id'])

    def test_cancel_invalidates_a_prepared_move_and_preserves_original_account(self):
        _, move, _ = self.subscriptions(controlled=True)
        self.post('migrate', **move)
        deferred = self.controlled(self.prepare())
        self.post('migrate/cancel', 400, target_account_id=move['source_account_id'])
        self.assertEqual(self.aid, self.chat()['pending'])
        self.post('migrate/cancel', target_account_id=self.aid)
        self.assertIsNone(self.chat()['pending'])
        self.assertEqual(502, self.request(deferred)[0])
        self.assertEqual(502, self.request(deferred, path='/switch/v1/responses/compact')[0])
        tool = dict(deferred, input=deferred['input'] + [{'type': 'function_call_output', 'call_id': 'x', 'output': 'ok'}])
        self.assertEqual(502, self.request(tool)[0])
        self.assertEqual(1, len(self.requests))
        history = self.post('failover', account_id=move['source_account_id'], model='gpt-test-small')['history']
        self.assertEqual(['manual', 'request'], [h['kind'] for h in history])
        self.assertEqual('rejected', history[0]['status'])
        self.assertIn('撤销', history[0]['reason'])
        self.send(self.controlled(self.prepare()), move['source_account_id'])

    def test_same_turn_without_control_token_cannot_trigger_pending_move(self):
        body, move, _ = self.subscriptions(controlled=True)
        self.post('migrate', **move)
        self.native.bindings.clear()
        unmarked = copy.deepcopy(body)
        unmarked['client_metadata'].pop('x-codex-turn-metadata')
        unmarked['input'].append({'type': 'function_call_output', 'call_id': 't', 'output': 'keep'})
        unmarked['client_metadata']['turn_id'] = unmarked['client_metadata']['turn_id'].upper()
        self.send(unmarked, move['source_account_id'])
        self.send(unmarked, move['source_account_id'], path='/switch/v1/responses/compact')
        self.assertEqual(self.aid, self.chat()['pending'])
        self.send(self.controlled(self.prepare()), self.aid)
        self.assertIsNone(self.chat()['pending'])

    def test_plan_prepared_before_scheduling_keeps_its_unmarked_tool_on_source(self):
        _, move, _ = self.subscriptions(controlled=True)
        body = self.controlled(self.prepare())
        self.post('migrate', **move)
        self.send(body, move['source_account_id'])
        self.native.bindings.clear()
        body['client_metadata'].pop('x-codex-turn-metadata')
        body['input'].append({'type': 'function_call_output', 'call_id': 't', 'output': 'old'})
        self.send(body, move['source_account_id'])
        self.assertEqual(self.aid, self.chat()['pending'])
        self.send(self.controlled(self.prepare()), self.aid)

    def test_late_http_tool_cannot_start_a_new_turn_or_consume_a_move(self):
        first, move, _ = self.subscriptions()
        current = self.new_turn(first, '翻译 again')
        self.send(current, move['source_account_id'])
        self.post('migrate', **move)
        first['input'].extend([{'type': 'function_call_output', 'call_id': 'old', 'output': 'late'},
                               {'role': 'developer', 'content': 'tools'}])
        self.assertEqual(502, self.request(first)[0])
        self.assertEqual(2, len(self.requests))
        current['input'].append({'type': 'custom_tool_call_output', 'call_id': 'now', 'output': 'ok'})
        self.send(current, move['source_account_id'])
        self.assertEqual(self.aid, self.chat()['pending'])

    def test_discarded_preselection_cannot_replace_the_last_executed_model(self):
        body, move, _ = self.subscriptions(controlled=True)
        self.assertEqual('gpt-test-large', self.prepare(text='实现算法')['model'])
        self.assertEqual('gpt-test-small', self.chat()['model'])
        self.post('migrate', **move)
        body['client_metadata'].pop('x-codex-turn-metadata')
        body['input'].append({'type': 'function_call_output', 'call_id': 't', 'output': 'old'})
        self.send(body, move['source_account_id'])
        self.send(self.controlled(self.prepare(text='实现算法')), self.aid)
        self.assertEqual('gpt-test-small', self.requests[-1][1]['model'])

    def test_migration_requires_an_eligible_primary_account_even_after_publication(self):
        body, move, _ = self.subscriptions()
        plus = move['source_account_id']
        self.post('migrate', **move)
        self.native.save_route(dict(self.native.active, apply_to_active=True,
            regular=[plus+'-gpt-test-small', self.small], primary=[plus+'-gpt-test-large']))
        self.assertEqual(502, self.request(self.new_turn(body, '翻译 again'))[0])
        self.assertEqual(1, len(self.requests))
        self.post('migrate/cancel', target_account_id=self.aid)
        self.assertEqual([], self.chat()['targets'])
        self.post('migrate', 400, **move)
        self.send(self.new_turn(body, '实现算法'), plus)

    def test_control_busy_rejects_before_migration_and_allows_retry(self):
        _, move, _ = self.subscriptions(controlled=True)
        self.post('migrate', **move)
        body = self.controlled(self.prepare())
        with self.native.slots, self.native.slots, self.native.slots, self.native.slots:
            self.assertEqual(429, self.request(body)[0])
        self.assertEqual(1, len(self.requests))
        self.assertEqual(move['source_account_id'], self.chat()['account_id'])
        self.assertEqual(self.aid, self.chat()['pending'])
        self.send(body, self.aid)
        self.assertIsNone(self.chat()['pending'])

    def check_quota_loss(self, controlled):
        first, move, _ = self.subscriptions()
        self.post('migrate', **move)
        body = self.controlled(self.prepare()) if controlled else self.new_turn(first, 'next')
        with patch('qp.native.pools.evaluate', return_value={'state': 'ready'}) as quota:
            def exhausted():
                quota.return_value = {'state': 'blocked'}
            with patch.object(self.adapter_mock.return_value, 'ensure', side_effect=exhausted):
                status, raw = self.request(body)
        self.assertEqual(502, status)
        self.assertIn('额度不可用', json.loads(raw)['error']['message'])
        self.assertEqual(1, len(self.requests))
        self.assertEqual(move['source_account_id'], self.chat()['account_id'])
        self.post('migrate/cancel', target_account_id=self.aid)

    def test_control_quota_loss_while_waiting_for_adapter_keeps_original_binding(self):
        self.check_quota_loss(True)

    def test_http_quota_loss_while_waiting_for_adapter_keeps_original_binding(self):
        self.check_quota_loss(False)

    def test_first_compaction_does_not_block_a_replanned_first_question(self):
        body = self.controlled(self.prepare())
        self.send(body, 'private-adapter-key', path='/switch/v1/responses/compact')
        self.native.bindings.clear()
        replacement = self.controlled(self.prepare(text='实现算法'))
        self.send(replacement, 'private-adapter-key')
        self.assertEqual('gpt-test-large', self.chat()['model'])

    def test_first_desktop_turn_after_legacy_upgrade_can_change_subscription(self):
        other, _ = self.subscription_priority_fixture()
        self.native.save_route(dict(self.native.active, auto_failover=True, apply_to_active=True))
        body = hot.HotSwitchTests.upgrade_legacy_chat(self)
        self.native.bindings.clear()
        self.exhaust(self.aid)
        self.assertEqual(200, self.request(self.new_turn(body, 'next question'))[0])
        self.assertEqual(other, self.chat()['account_id'])
        self.assertIn('自动切换', self.completed_receipts()[-1]['account_policy'])

    def test_old_control_binding_cannot_fail_over_on_same_turn_retry(self):
        body, source = self.automatic(controlled=True)
        token = json.loads(body['client_metadata'].pop('x-codex-turn-metadata'))['qpool_control_plan']
        with self.native.receipts() as db:
            binding = json.loads(db.execute('SELECT binding FROM session_bindings').fetchone()[0])
            binding.pop('control_token')
            binding['turn'] = token
            db.execute('UPDATE session_bindings SET binding=?', (json.dumps(binding),))
        self.native.bindings.clear()
        self.assertEqual(502, self.request(body)[0])
        replanned = self.controlled(self.prepare())
        replanned['client_metadata']['turn_id'] = body['client_metadata']['turn_id']
        self.assertEqual(502, self.request(replanned)[0])
        self.assertEqual(source, self.chat()['account_id'])
        self.assertEqual(1, len(self.requests))
        self.send(self.new_turn(body, 'next question'), self.aid)

    def test_old_token_only_binding_can_still_resolve_unmarked_callbacks(self):
        body, move, _ = self.subscriptions(controlled=True)
        token = json.loads(body['client_metadata'].pop('x-codex-turn-metadata'))['qpool_control_plan']
        with self.native.receipts() as db:
            binding = json.loads(db.execute('SELECT binding FROM session_bindings').fetchone()[0])
            binding.pop('control_token', None)
            binding['turn'] = token
            db.execute('UPDATE session_bindings SET binding=?', (json.dumps(binding),))
        self.native.bindings.clear()
        self.post('migrate', **move)
        body['input'].append({'type': 'function_call_output', 'call_id': 'old', 'output': 'ok'})
        self.send(body, move['source_account_id'])
        self.assertEqual(self.aid, self.chat()['pending'])

    def test_sent_control_move_stays_on_target_after_upstream_failure(self):
        _, move, _ = self.subscriptions(controlled=True)
        self.post('migrate', **move)
        body = self.controlled(self.prepare())
        self.failure = True
        self.assertEqual(429, self.request(body)[0])
        self.assertEqual(2, len(self.requests))
        self.assertEqual('Bearer ' + self.aid, self.requests[-1][2]['Authorization'])
        self.assertEqual(self.aid, self.chat()['account_id'])
        self.assertIsNone(self.chat()['pending'])
        self.failure = False
        self.send(body, self.aid)
        self.completed_receipts()
        event = self.post('failover', account_id=self.aid, model=body['model'])['history'][0]
        self.assertEqual('completed', event['status'])
        self.assertEqual(('manual', 'failed', 'retry'),
                         (event['kind'], event['first_status'], event['followups'][0]['kind']))

    def test_truncated_stream_and_compaction_do_not_confirm_a_result(self):
        body, move, _ = self.subscriptions(controlled=True)
        self.native.save_route(dict(self.native.active, apply_to_active=True, auto_failover=True))
        self.stream_error = 'response.in_progress'  # EOF without a terminal response
        self.send(body, move['source_account_id'])
        self.completed_receipts()
        self.stream_error = None
        compact = copy.deepcopy(body)
        meta = compact['client_metadata']
        key = 'x-codex-turn-metadata'
        meta[key] = json.dumps(dict(json.loads(meta[key]), compaction={}))
        self.send(compact, move['source_account_id'])
        self.completed_receipts()
        event = self.post('failover', account_id=move['source_account_id'], model=body['model'])['history'][0]
        self.assertEqual('interrupted', event['status'])
        self.assertEqual(('request', 'completed'),
                         (event['kind'], event['first_status']))
        self.assertEqual(['retry'], [r['kind'] for r in event['followups']])
        self.assertIn('核对', event['action'])
        self.readings.reset_mock()
        self.prepare(text='check quota')
        self.readings.assert_called_once()

        # No HTTP response after sending is also indeterminate.
        with patch('qp.gateway.openai_account.connection') as connection:
            connection.return_value.getresponse.side_effect = TimeoutError()
            self.assertEqual(502, self.request(body)[0])
            connection.return_value.request.assert_called_once()
        self.assertEqual('interrupted', self.completed_receipts()[-1]['status'])

    def test_both_precompactions_keep_source_accounts_before_switching(self):
        _, move, _ = self.subscriptions(controlled=True)
        self.post('migrate', **move)
        self.post('mode', mode='native')
        large = self.controlled(self.prepare())
        self.send(large, 'synthetic-access-secret')
        self.post('mode', mode='qpool')
        small = self.controlled(self.prepare())
        self.assertNotEqual(large['model'], small['model'])
        compact = '/switch/v1/responses/compact'
        self.send(dict(small, model=large['model']), 'synthetic-access-secret', path=compact)
        self.send(small, move['source_account_id'], path=compact)
        self.assertEqual(self.aid, self.chat()['pending'])
        self.send(small, self.aid)
        self.send(small, self.aid, path=compact)
        self.assertIsNone(self.chat()['pending'])

    def test_unmarked_callback_rejects_wrong_model_or_missing_plan(self):
        body, move, _ = self.subscriptions(controlled=True)
        self.post('migrate', **move)
        body['client_metadata'].pop('x-codex-turn-metadata')
        self.assertEqual(502, self.request(dict(body, model='gpt-test-large'))[0])
        wrong = dict(body['client_metadata'], thread_id='another-chat')
        self.assertEqual(502, self.request(dict(body, client_metadata=wrong))[0])
        with patch.object(self.native, 'grant', 'replacement'):
            self.assertEqual(502, self.request(body)[0])
        with self.native.receipts() as db:
            db.execute('DELETE FROM control_plans WHERE session=?', (self.sid,))
        self.assertEqual(502, self.request(body)[0])
        self.assertEqual(1, len(self.requests))
        self.assertEqual(self.aid, self.chat()['pending'])
        self.assertEqual(move['source_account_id'], self.chat()['account_id'])

    def test_control_rechecks_target_and_grant_before_committing(self):
        _, move, _ = self.subscriptions(controlled=True)
        self.post('migrate', **move)
        deferred = self.controlled(self.prepare())
        with patch('qp.native.pools.evaluate', return_value={'state': 'blocked'}):
            self.assertEqual(502, self.request(deferred)[0])
        self.assertEqual(move['source_account_id'], self.chat()['account_id'])
        validate = self.native.validate_migration_target

        def revoke_after_check(channel, **kwargs):
            validate(channel, **kwargs)
            self.native.disable()

        with patch.object(self.native, 'validate_migration_target', side_effect=revoke_after_check):
            self.assertEqual(502, self.request(deferred)[0])
        self.assertIsNone(self.native.grant)
        self.assertEqual(1, len(self.requests))
        self.assertEqual(move['source_account_id'], self.chat()['account_id'])
        self.assertEqual(self.aid, self.chat()['pending'])

    def test_invalid_move_and_unavailable_target_never_replay_or_spend_on_api(self):
        body, move, paid = self.subscriptions()
        for change in ({'confirm': False}, {'source_account_id': paid}, {'target_account_id': paid}):
            self.post('migrate', 400, **dict(move, **change))
        self.assertIsNone(self.chat()['pending'])
        self.post('migrate', **move)

        def quota(db, pool, model):
            return {'state': 'blocked' if pool['account_id'] == self.aid else 'ready'}

        with patch('qp.native.pools.evaluate', side_effect=quota):
            self.assertEqual(502, self.request(self.new_turn(body, 'next'))[0])
        self.assertEqual(1, len(self.requests))
        self.assertEqual(move['source_account_id'], self.chat()['account_id'])

    def test_cli_and_foreign_native_login_cannot_change_desktop_chat(self):
        _, move, _ = self.subscriptions()
        body = dict(self.body(), model='qpool-auto')
        self.assertEqual(200, accounts.APIAccountTests.request(self, body, headers={'session_id': 'cli'})[0])
        cli = digest('cli')[:16]
        self.post('mode', 400, session=cli, mode='native')
        self.post('migrate', 400, session=cli, **move)
        original = (self.home / 'auth.json').read_bytes()
        (self.home / 'auth.json').write_text(json.dumps({'tokens': {
            'account_id': 'other-subject', 'access_token': 'other-synthetic-token'}}))
        self.post('mode', 400, mode='native')
        self.post('migrate', 400, **move)
        (self.home / 'auth.json').write_bytes(original)
        chat = self.chat()
        self.assertEqual('default', chat['mode'])
        self.assertIsNone(chat['pending'])
