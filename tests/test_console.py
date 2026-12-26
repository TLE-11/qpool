"""Real local HTTP and CLI fixtures; no vendor requests or real credentials."""
import contextlib
import copy
from datetime import datetime, timedelta
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from qp import cli, executors, ledger, pools, profiles, routing, switch_history, tasks, web
from qp.db import Database


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config_path = self.root / 'pools.json'
        self.db_path = self.root / 'ledger.db'
        self.env = patch.dict(os.environ, {'QPOOL_CONFIG': str(self.config_path), 'QPOOL_DB': str(self.db_path),
                                            'QPOOL_COLLECTORS_DIR': str(self.root / 'no-collectors')})
        self.env.start()
        auth = self.root / 'auth.json'
        auth.write_text(json.dumps({'id':'synthetic-subject','token':'synthetic-secret'}))
        runner = self.root / 'runner.py'
        runner.write_text('''import os,sys,time,json,pathlib
with open(pathlib.Path(os.environ['TEST_PROFILE'])/'runs','a') as log: log.write(sys.argv[1]+'\\n')
if sys.argv[2]=='slow': time.sleep(0.6)
if sys.argv[2]=='fail': sys.exit(3)
print(json.dumps({'model':sys.argv[1],'task':sys.argv[2]}))
''')
        self.raw = {'accounts':[{'id':'test-account','agent':'fixture','source':{
            'credentials_file':str(auth),'fields':{'id':'id','token':'token'},'subject_field':'id',
            'expected_subject':'synthetic-subject','profile_env':'TEST_PROFILE','profile_dir':str(self.root)},
            'pools':[{'id':'sub','kind':'subscription','unit':'tokens','capability_tier':1,
                      'windows':[{'key':'manual'}]}]}], 'channels':[]}
        for name, tier in [('regular',2),('primary',5)]:
            self.raw['channels'].append({'id':name,'type':'cli','account_id':'test-account','pool_id':'sub',
                                         'model':'model-'+name,'group':name,'capability_tier':tier,
                                         'command':[sys.executable,str(runner),'{model}','{task}'],
                                         'env':{'TEST_PROFILE':str(self.root)}})
        self.save()
        self.db = Database(self.db_path)
        config = profiles.load()
        pools.register(self.db, config)
        entry = ledger.add_entry(self.db, agent='fixture',account='test-account',kind='subscription',
                                 total=1000000,remaining=1000000,unit='tokens',reset_period='monthly')
        pools.bind_entry(self.db,config,entry,'sub','manual')

    def save(self):
        self.config_path.write_text(json.dumps(self.raw))

    def tearDown(self):
        self.db.close()
        self.env.stop()
        self.tmp.cleanup()


class RoutingTests(Fixture):
    def test_output_io_failure_after_start_is_never_retry_safe(self):
        plan=routing.plan_task(self.db,'slow',mode='regular')
        real_fstat=os.fstat
        def broken_spool(fd):
            if (self.root/'runs').exists():
                raise OSError('synthetic output failure')
            return real_fstat(fd)
        with patch('qp.executors.os.fstat',side_effect=broken_spool):
            result=executors.execute(plan['candidates'][0],'slow',db=self.db,cwd=str(self.root))
        self.assertFalse(result.success)
        self.assertFalse(result.retry_safe)
        self.assertEqual(['model-regular'],(self.root/'runs').read_text().splitlines())

    def test_no_service_falls_back_to_primary_and_executes_exact_model(self):
        plan=routing.plan_task(self.db,'hello',mode='auto')
        self.assertEqual('fallback',plan['decision']['source'])
        self.assertEqual(['primary'],[c['channel_id'] for c in plan['candidates']])
        result=executors.execute(plan['candidates'][0],'hello',db=self.db,cwd=str(self.root))
        self.assertTrue(result.success,result.error)
        self.assertEqual('model-primary',json.loads(result.output)['model'])

    def test_regular_before_primary_and_channel_tier_not_pool_tier(self):
        plan=routing.plan_task(self.db,'hello',mode='regular')
        self.assertEqual(['regular','primary'],[c['channel_id'] for c in plan['candidates']])
        plan=routing.plan_task(self.db,'hello',mode='manual',min_tier=4)
        self.assertEqual(['primary'],[c['channel_id'] for c in plan['candidates']])

    def test_unclassified_legacy_channels_still_work_manually(self):
        for channel in self.raw['channels']:
            channel.pop('group');channel.pop('capability_tier')
        self.save()
        self.assertEqual(2,len(routing.plan_task(self.db,'hello')['candidates']))
        self.assertEqual([],routing.plan_task(self.db,'hello',mode='auto')['candidates'])

    def test_paid_regular_does_not_beat_free_primary(self):
        account=copy.deepcopy(self.raw['accounts'][0]);account['id']='paid';account['source']['expected_subject']='paid-subject'
        paid_dir=self.root/'paid';paid_dir.mkdir();auth=paid_dir/'auth.json';auth.write_text(json.dumps({'id':'paid-subject'}))
        account['source'].update(credentials_file=str(auth),profile_dir=str(paid_dir),fields={'id':'id'})
        account['pools']=[{'id':'payg','kind':'payg','cost_per_unit':0.01,'unit':'tokens'}]
        self.raw['accounts'].append(account)
        self.raw['channels'][0].update(account_id='paid',pool_id='payg',env={'TEST_PROFILE':str(paid_dir)})
        self.save();pools.register(self.db,profiles.load())
        plan=routing.plan_task(self.db,'hello',mode='regular',max_cost=0)
        self.assertEqual(['primary'],[c['channel_id'] for c in plan['candidates']])
        self.assertIn('above limit',plan['skipped'][0]['why'])

    def test_manual_dry_run_does_not_call_decider(self):
        with patch('qp.routing.decide') as decide, contextlib.redirect_stdout(io.StringIO()):
            cli.main(['quota','run','hello','--dry-run'])
        decide.assert_not_called()

    def test_public_plan_excludes_credentials_and_commands(self):
        raw=json.dumps(routing.public_plan(routing.plan_task(self.db,'hello')))
        for value in ('synthetic-secret','synthetic-subject','credentials_file','TEST_PROFILE','command'):
            self.assertNotIn(value,raw)

    def test_invalid_amount_rejected_before_decision(self):
        with patch('qp.routing.decide') as decide:
            with self.assertRaises(ledger.LedgerError):
                routing.plan_task(self.db,'hello',mode='auto',amount=float('inf'))
        decide.assert_not_called()


class DecisionTests(unittest.TestCase):
    def setUp(self):
        test=self
        self.response=b'{"group":"regular"}'
        self.delay=0
        self.requests=[]
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                test.requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                time.sleep(test.delay)
                self.send_response(200);self.end_headers()
                try:self.wfile.write(test.response)
                except (BrokenPipeError, ConnectionResetError):pass
            def log_message(self,*args):pass
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.thread=threading.Thread(target=self.server.serve_forever);self.thread.start()
        self.settings={'endpoint':f'http://127.0.0.1:{self.server.server_port}/v1/decisions','timeout_seconds':0.2}

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join()

    def test_current_protocol_and_reason_optional(self):
        result=routing.decide('hello',self.settings)
        self.assertEqual('regular',result['group']);self.assertEqual('service',result['source'])
        self.assertIsNone(result['cost_usd'])
        self.assertEqual({'route':{'kind':'smart_saving','groups':['regular','primary']},
                          'latest_user':[{'kind':'text','text':'hello'}],'visible_conversation':[],
                          'history_partial':False,'preceding_stage':None},self.requests[0])

    def test_invalid_legacy_duplicate_and_unknown_responses_fallback(self):
        for response in (b'{"simple":0.9}',b'{"group":"regular","group":"primary"}',
                         b'{"group":"regular","model":"invented"}',b'{"group":"other"}',
                         b'{"group":"regular","assessment":{"score":NaN}}', b'x'*65537):
            with self.subTest(response=response[:80]):
                self.response=response
                result=routing.decide('hello',self.settings)
                self.assertEqual('primary',result['group']);self.assertEqual('fallback',result['source'])

    def test_total_deadline_fallback(self):
        self.delay=0.5
        start=time.monotonic();result=routing.decide('hello',self.settings)
        self.assertLess(time.monotonic()-start,0.4)
        self.assertEqual('fallback',result['source'])

    def test_remote_plaintext_and_embedded_credentials_rejected(self):
        for endpoint in ('http://example.com/v1','https://secret@example.com/v1','https://example.com/v1?key=secret'):
            with self.assertRaises(ValueError):routing.validate_settings({'endpoint':endpoint})


class ConsoleTests(Fixture):
    def setUp(self):
        super().setUp()
        self.console=web.Console(self.db_path)
        self.server=web.Server(('127.0.0.1',0),self.console)
        self.thread=threading.Thread(target=self.server.serve_forever);self.thread.start()

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();self.console.native.close();self.console.manager.close()
        super().tearDown()

    def request(self,path,data=None,extra=None):
        connection=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=5)
        headers={'X-Qpool-Request':'1'}
        if extra:headers.update(extra)
        if data is not None:headers['Content-Type']='application/json'
        connection.request('GET' if data is None else 'POST',path,json.dumps(data) if data is not None else None,headers)
        response=connection.getresponse();status=response.status;body=response.read();connection.close()
        return status,json.loads(body) if body.startswith((b'{',b'[')) else body

    def preview(self,task='hello'):
        status,result=self.request('/api/preview',{'task':task,'cwd':str(self.root),'mode':'auto','max_cost':0})
        self.assertEqual(200,status,result);return result

    def wait_task(self,tid):
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            status,result=self.request('/api/tasks/'+tid)
            if result['status']!='running':return result
            time.sleep(.03)
        self.fail('task did not finish')

    def test_doctor_uses_running_route_and_startup_build_without_state_or_credentials(self):
        from qp import desktop, doctor
        native = self.console.native
        native.active = {'name': 'private route', 'auto_failover': True}
        native.grant = 'private token'
        self.server.build = {'code': 'a' * 16}
        with patch.object(self.console, 'snapshot', side_effect=AssertionError), \
                patch('qp.profiles.credentials', side_effect=AssertionError):
            live = desktop.health(native.root, native.port)
            self.assertTrue(live['active'])
            self.assertNotIn('private', json.dumps(live))
            output = doctor.report(native.port)
            self.assertIn('与命令行版本不一致', output)
            self.assertIn('已开启', output)
            native.active.pop('auto_failover')
            self.assertIn('未开启', doctor.report(native.port))
            native.grant = None
            self.assertIn('未启用', doctor.report(native.port))
            with patch.dict(os.environ, QPOOL_DB=str(self.root / 'other.db')):
                self.assertIn('路径不一致', doctor.report(native.port))
            with patch.dict(os.environ, QPOOL_CONFIG=str(self.root / 'other/pools.json')):
                self.assertIn('其他配置', doctor.report(native.port))
            self.assertFalse((self.root / 'other.db').exists())

    def test_browser_flow_exact_model_and_durable_history(self):
        preview=self.preview()
        status,run=self.request('/api/run',{'preview_id':preview['id']});self.assertEqual(200,status)
        task=self.wait_task(run['id'])
        self.assertEqual('succeeded',task['status']);self.assertEqual('model-primary',json.loads(task['outcome']['output'])['model'])
        self.assertEqual('primary',task['outcome']['attempts'][0]['channel_id'])
        with sqlite3.connect(str(self.console.manager.path)) as db:
            self.assertEqual('succeeded',db.execute('SELECT status FROM tasks WHERE id=?',(run['id'],)).fetchone()[0])

    def test_duplicate_start_and_workspace_exclusion(self):
        first=self.preview('slow');second=self.preview('slow')
        _,run=self.request('/api/run',{'preview_id':first['id']})
        _,again=self.request('/api/run',{'preview_id':first['id']})
        self.assertEqual(run,again)
        status,error=self.request('/api/run',{'preview_id':second['id']})
        self.assertEqual(400,status);self.assertIn('已有任务',error['error'])
        with self.assertRaises(ledger.LedgerError):
            with tasks.workspace_lock(str(self.root),self.db_path):pass
        with self.assertRaises(ledger.LedgerError):
            with tasks.workspace_lock(str(self.root),self.root/'another-db'/'ledger.db'):pass
        self.wait_task(run['id'])
        self.assertEqual(['model-primary'],(self.root/'runs').read_text().splitlines())

    def test_preview_does_not_execute_and_config_change_rejected(self):
        preview=self.preview();self.assertFalse((self.root/'runs').exists())
        self.raw['channels'][1]['model']='changed';self.save()
        status,error=self.request('/api/run',{'preview_id':preview['id']})
        self.assertEqual(400,status);self.assertIn('配置已变化',error['error']);self.assertFalse((self.root/'runs').exists())

    def test_expired_and_failed_task_do_not_retry(self):
        preview=self.preview('fail')
        self.console.manager.previews[preview['id']]['at']-=601
        self.assertEqual(400,self.request('/api/run',{'preview_id':preview['id']})[0])
        preview=self.console.manager.preview({'task':'fail','cwd':str(self.root),'mode':'regular'})
        run=self.console.manager.start(preview['id']);task=self.wait_task(run['id'])
        self.assertEqual('failed',task['status']);self.assertEqual(1,len(task['outcome']['attempts']))
        self.assertEqual(['model-regular'],(self.root/'runs').read_text().splitlines())

    def test_settings_preserve_identity_reject_stale_and_invalid(self):
        state=self.request('/api/state')[1];settings=state['settings']
        secret_before=copy.deepcopy(self.raw['accounts'])
        data={'revision':settings['revision'],'routing':settings['routing'],
              'channels':[{'id':'regular','group':'primary','capability_tier':4}]}
        self.assertEqual(200,self.request('/api/settings',data)[0])
        raw=json.loads(self.config_path.read_text());self.assertEqual(secret_before,raw['accounts'])
        self.assertEqual('primary',raw['channels'][0]['group'])
        self.assertEqual(400,self.request('/api/settings',data)[0])
        before=self.config_path.read_text();data['revision']=tasks.config_revision();data['channels'][0]['capability_tier']=6
        self.assertEqual(400,self.request('/api/settings',data)[0]);self.assertEqual(before,self.config_path.read_text())

    def test_no_secret_exposure_and_cross_origin_rejected(self):
        status,state=self.request('/api/state');self.assertEqual(200,status)
        serialized=json.dumps(state)
        for secret in ('synthetic-subject','synthetic-secret','credentials_file','TEST_PROFILE'):
            self.assertNotIn(secret,serialized)
        self.assertEqual(403,self.request('/api/state',extra={'Origin':'https://evil.invalid'})[0])
        self.assertEqual(403,self.request('/api/state',extra={'Host':'evil.invalid'})[0])
        self.assertEqual(403,self.request('/api/run',{},extra={'X-Qpool-Request':'0'})[0])
        self.assertEqual(200,self.request('/')[0])
        self.assertEqual(404,self.request('/../profiles.py')[0])

    def test_single_console_owner(self):
        with self.assertRaises(ledger.LedgerError):tasks.TaskManager(self.db_path)

    def test_upgrade_keeps_old_receipts_unattributed_and_indexes_recent_history(self):
        root = self.root / 'previous'
        (root / 'native').mkdir(parents=True)
        with sqlite3.connect(root / 'native' / 'sessions.db') as db:
            db.execute('CREATE TABLE requests(id TEXT PRIMARY KEY, session TEXT, account TEXT, '
                       'route TEXT, started REAL, status TEXT, error TEXT)')
            db.execute("INSERT INTO requests VALUES ('old','chat','same label','plan',1,'completed',NULL)")
        with patch.dict(os.environ, QPOOL_CONFIG=str(root / 'pools.json')):
            native = web.Native(self.db_path, threading.Lock())
            try:
                with native.receipts() as db:
                    db.execute("INSERT INTO legacy_migrations VALUES ('chat','a','b','route','{}',1,'selected',2)")
                    self.assertEqual([], switch_history.recent(db, 'chat'))
                    self.assertIsNone(db.execute("SELECT followup_of FROM requests WHERE id='old'").fetchone()[0])
                    for table, column in [('requests', 'started'), ('decisions', 'created')]:
                        query = f'SELECT * FROM {table} ORDER BY {column} DESC LIMIT 100'
                        plan = [r['detail'] for r in db.execute('EXPLAIN QUERY PLAN ' + query)]
                        self.assertTrue(any('USING INDEX' in line for line in plan), plan)
                old = native.status()['sessions'][0]
                self.assertEqual('same label', old['account'])
                self.assertIsNone(old['account_id'])
                self.assertIsNone(old['account_policy'])
                self.assertIsNone(old.get('migration'))
            finally:
                native.close()

    def test_recent_history_only_uses_linked_requests_in_dispatch_order(self):
        with self.console.native.receipts() as db:
            # An older unlinked success cannot settle the failed request.
            db.executemany('''INSERT INTO requests(id,session,account_id,model,started,status,task_id)
                              VALUES (?,'chat','A','m',?,?,?)''',
                           [('first', 1, 'failed', 'task'), ('unlinked', 2, 'completed', None)])
            event, = switch_history.recent(db, 'chat')
            self.assertEqual('failed', event['status'])
            self.assertNotIn('followups', event)
            # Simulate a clock adjustment and an unrelated session. Only the last
            # four dispatches within this chat belong in the compact view.
            db.executemany('''INSERT INTO requests(id,session,account_id,model,started,status,followup_of,followup_kind)
                              VALUES (?,?,'A','m',?,?,'first','tool')''',
                           [(str(i), 'chat', 10-i, 'completed' if i < 5 else 'running') for i in range(6)]
                           + [('other', 'other', 11, 'failed')])
            event, = switch_history.recent(db, 'chat')
            self.assertEqual(('failed', 'running', True),
                             (event['first_status'], event['status'], event['more_followups']))
            self.assertEqual([8, 7, 6, 5], [r['at'] for r in event['followups']])
            self.assertNotIn('request_id', event)

    def test_analytics_uses_local_dates_and_full_history_without_triggering_sync(self):
        midnight = datetime(2026, 5, 8)
        start = midnight.timestamp()
        now = start + 3600
        with self.console.native.receipts() as db:
            db.executemany("""INSERT INTO requests
                (id, started, account, account_id, account_agent, status, task_id, model_group,
                 requested_group, input_tokens, output_tokens)
                VALUES (?, ?, 'same', ?, 'codex', 'completed', ?, 'primary', 'regular', 0, 3)""",
                [(str(i), start + i, 'one' if i else 'two', str(i)) for i in range(115)])
            yesterday = (midnight - timedelta(days=1)).timestamp()
            db.executemany("INSERT INTO requests(id,started,account,status) VALUES (?,?,'same','failed')",
                           [('yesterday', yesterday), ('now', now), ('old', start + 1)])
            for ident, scope, detail in [
                ('route', 'route', dict(input_tokens=0, output_tokens=0, duration_ms=0, fallback=False)),
                ('timeout', 'route', dict(input_tokens=None, output_tokens=None, duration_ms=1500, fallback=True)),
                ('test', 'test', dict(input_tokens=999, output_tokens=999, duration_ms=999, fallback=False))]:
                db.execute("INSERT INTO decisions (id,scope,created,detail) VALUES (?,?,?,?)",
                           (ident, scope, start, json.dumps(detail)))
        with patch('qp.analytics.time.time', return_value=now), patch('qp.pools.sync_accounts') as poll:
            status, report = self.request('/api/analytics?days=1')
            self.assertEqual(200, status, report)
            self.assertEqual(start, report['start'])
            totals = report['totals']
            self.assertEqual((116, 115, 115, 115, 1), (totals['requests'], totals['tasks'], totals['primary'],
                                                         totals['promoted'], totals['legacy']))
            self.assertEqual((345, 115), (totals['tokens'], totals['reported']))
            self.assertEqual({'one': 114, 'two': 1, None: 0},
                             {a['account_id']: a['tasks'] for a in report['accounts']})
            d = report['decisions']
            self.assertEqual((2, 1, 1, 0, 0, 1500, 2), (d['count'], d['fallback'], d['reported'],
                                                       d['input_tokens'], d['output_tokens'], d['duration_ms'], d['timed']))
            self.assertEqual(117, self.request('/api/analytics?days=7')[1]['totals']['requests'])
            poll.assert_not_called()
        self.assertNotIn('analytics', self.request('/api/state')[1])
        self.assertEqual(403, self.request('/api/analytics', extra={'X-Qpool-Request': '0'})[0])
        for query in ('days=0', 'days=1&days=7', 'days=3', 'before=missing', 'scope=test'):
            self.assertEqual(400, self.request('/api/analytics?' + query)[0])

    def test_paid_history_has_stable_pages_and_uses_historical_account_type(self):
        with self.console.native.receipts() as db:
            db.executemany("""INSERT INTO requests (id, started, account_id, account_agent, account_policy, status, error)
                           VALUES (?, ?, 'removed', 'openai_api', 'pinned', 'failed', 'private-last-error')""",
                           [(str(i), 100000) for i in range(45)])
            db.execute("INSERT INTO requests (id,started,account) VALUES ('old',100000,'OpenAI API')")
        with patch('qp.analytics.time.time', return_value=100001):
            summary = self.request('/api/analytics?days=7')[1]
            self.assertEqual(45, summary['totals']['api_requests'])
            self.assertIsNone(summary['totals']['tokens'])
            self.assertIsNone(summary['decisions']['input_tokens'])
            page, ids = summary, []
            while True:
                self.assertNotIn('private-last-error', json.dumps(page))
                ids.extend(r['id'] for r in page['paid'])
                if not page['next_paid']:
                    break
                self.assertLess(len(ids), 46)
                page = self.request('/api/analytics?days=7&before=' + page['next_paid'])[1]
            self.assertCountEqual([str(i) for i in range(45)], ids)

    def test_invalid_payload_does_not_produce_server_error(self):
        for payload in ({'task':'x','cwd':[]},{'task':'x','amount':True},{'task':'x','timeout':'bad'}, {'task':'x','min_tier':1.5}):
            self.assertEqual(400,self.request('/api/preview',payload)[0])


if __name__=='__main__':unittest.main()
