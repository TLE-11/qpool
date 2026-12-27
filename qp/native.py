"""Managed Codex onboarding and per-account local adapters.

Only access tokens are borrowed from native login files. Refresh tokens remain
owned by Codex, preventing two clients from rotating the same credential.
"""
from __future__ import annotations

import base64
from concurrent.futures import Future, TimeoutError as WaitTimeout
from contextlib import closing, contextmanager
import hashlib
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone

from . import ledger, pools, profiles, routing, decisions, openai_account, model_catalog, desktop, candidates, chat_routing
from . import switch_history
from .collectors import codex
from .collectors.base import CollectorError
from .db import Database


def atomic(path, value, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise CollectorError("托管文件不能是符号链接")
    fd, name = tempfile.mkstemp(prefix='.qpool-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as out:
            out.write(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2))
            out.flush()
            os.fsync(out.fileno())
        os.chmod(name, mode)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def claims(token):
    try:
        part = token.split('.')[1]
        return json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
    except Exception:
        return {}


def read_login(path, expected=None):
    try:
        tokens = json.loads(Path(path).read_text())['tokens']
        if not tokens.get('access_token') or not tokens.get('account_id'):
            raise ValueError()
        if expected and tokens['account_id'] != expected:
            raise ValueError()
        return tokens
    except Exception as exc:
        raise CollectorError("Codex 登录缺失或账号已变化，请重新发现并接入账号") from exc


def metadata(tokens):
    info = claims(tokens.get('id_token', ''))
    auth = info.get('https://api.openai.com/auth', {})
    email = info.get('email', '')
    # Do not expose a full provider identifier or email to the frontend.
    hint = (email[:2] + '…@' + email.split('@')[-1]) if '@' in email else '本机 Codex'
    return {'hint': hint, 'plan': auth.get('chatgpt_plan_type', 'subscription'),
            'identity': digest(tokens['account_id'])[:10]}


class Adapter:
    def __init__(self, root, account):
        self.root = Path(root)
        self.account = account
        self.process = None
        self.signature = None
        self.key = secrets.token_urlsafe(32)
        self.port = None
        self.models = []
        self.lock = threading.RLock()

    def ensure(self, deadline=None):
        with self.lock:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError()
            source = self.account['source']
            tokens = read_login(source['credentials_file'], source['expected_subject'])
            signature = digest(tokens['access_token'])
            if self.process and self.process.poll() is None and signature == self.signature:
                return self
            self.close(deadline=deadline)
            binary = shutil.which('CLIProxyAPI') or shutil.which('cliproxyapi')
            if not binary:
                raise CollectorError("未找到 CLIProxyAPI，请先安装本地 Codex 适配器")
            # Each instance contains exactly one identity, no fallback sources.
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            authdir = self.root / 'auth'
            authdir.mkdir(exist_ok=True, mode=0o700)
            info = claims(tokens.get('id_token', ''))
            atomic(authdir / 'account.json', {'type': 'codex', 'account_id': tokens['account_id'],
                   'access_token': tokens['access_token'], 'id_token': tokens.get('id_token', ''),
                   'email': info.get('email', ''), 'refresh_token': ''})
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                self.port = sock.getsockname()[1]
            atomic(self.root / 'config.yaml', {
                'host': '127.0.0.1', 'port': self.port, 'auth-dir': str(authdir),
                'api-keys': [self.key], 'remote-management': {'secret-key': '', 'disable-control-panel': True},
                'request-retry': 0, 'max-retry-credentials': 1, 'max-retry-interval': 0,
                'quota-exceeded': {'switch-project': False, 'switch-preview-model': False},
                'debug': False, 'request-log': False, 'logging-to-file': False,
                'error-logs-max-files': 1, 'usage-statistics-enabled': False,
                'discovery': {'enabled': False}, 'disable-image-generation': True})
            self.process = subprocess.Popen([binary, '-config', str(self.root / 'config.yaml')],
                                            cwd=self.root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            for _ in range(60):
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if self.process.poll() is not None:
                    break
                try:
                    request = urllib.request.Request(f'http://127.0.0.1:{self.port}/v1/models',
                                                     headers={'Authorization': 'Bearer ' + self.key})
                    with opener.open(request, timeout=min(1, max(.001, deadline-time.monotonic())) if deadline is not None else 1) as response:
                        data = json.loads(response.read(262144))
                    self.models = sorted({m['id'] for m in data.get('data', [])
                                          if re.fullmatch(r'gpt-[a-zA-Z0-9.\-]+', m.get('id', ''))
                                          and 'image' not in m['id']})
                    if self.models:
                        self.signature = signature
                        return self
                except Exception:
                    pass
                time.sleep(.1)
            self.close(deadline=deadline)
            raise CollectorError("账号适配器未能加载模型，请检查 CLIProxyAPI 版本和 Codex 登录")

    def refresh_models(self, deadline=None):
        deadline = deadline if deadline is not None else time.monotonic() + 20
        tokens = read_login(self.account['source']['credentials_file'], self.account['source']['expected_subject'])
        # Public network lookup must not occupy an execution account lock.
        expected = model_catalog.subscription_models(metadata(tokens)['plan'], deadline)
        if not self.lock.acquire(timeout=max(0, deadline-time.monotonic())):
            raise CollectorError('账号忙，保留上次模型目录')
        try:
            self.ensure(deadline=deadline)
            request = urllib.request.Request(f'http://127.0.0.1:{self.port}/v1/models',
                                             headers={'Authorization': 'Bearer ' + self.key})
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                while time.monotonic() < deadline:
                    with opener.open(request, timeout=min(1, max(.001, deadline-time.monotonic()))) as response:
                        raw = response.read(1048577)
                    if len(raw) > 1048576:
                        raise ValueError()
                    models = {m['id'] for m in json.loads(raw)['data']}
                    if set(expected) <= models:
                        self.models = expected
                        return expected
                    time.sleep(min(.2, max(0, deadline-time.monotonic())))
            except Exception:
                raise CollectorError('读取账号模型目录失败，保留上次同步结果') from None
            raise CollectorError('适配器尚未加载最新目录，保留上次列表，请稍后同步')
        finally:
            self.lock.release()

    def close(self, deadline=None):
        with self.lock:
            if self.process and self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=min(3, max(0, deadline-time.monotonic())) if deadline is not None else 3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            self.process = None
            # CPA error files can contain request data. Never retain adapter files.
            if self.root.exists():
                shutil.rmtree(self.root)


class RecentAccess:
    """Only keep this activation's last user receipt ID for each entry point."""
    def __init__(self):
        self.epoch = secrets.token_hex(12)
        self.latest = {}
        self.lock = threading.Lock()

    def record(self, entry, started, receipt):
        with self.lock:
            if entry not in self.latest or started >= self.latest[entry][0]:
                self.latest[entry] = (started, receipt)

    def snapshot(self, db):
        with self.lock:
            latest = self.latest.copy()
        result = {}
        for entry, (_, receipt) in latest.items():
            # Read the final outcome from the receipt, even if it has fallen
            # outside the session list. No replay of old receipts on restart.
            row = db.execute('''SELECT session,started,account,account_id,model,actual_model,status,
                                COALESCE(entry_mode,'qpool') AS mode FROM requests WHERE id=?''',
                             (receipt,)).fetchone()
            if row:
                result[entry] = dict(row)
        return result


class Native:
    def __init__(self, db_path, lock):
        self.db_path = Path(db_path)
        self.root = profiles.config_path().resolve().parent / 'native'
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.service_lock = open(self.root / 'service.lock', 'a')
        os.chmod(self.root / 'service.lock', 0o600)
        try:
            fcntl.flock(self.service_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.service_lock.close()
            raise CollectorError("此配置目录已有 qpool 原生网关运行，请使用现有控制台") from exc
        self.path = self.root / 'routes.json'
        self.lock = lock
        self.adapter_lock = threading.Lock()
        self.adapters = {}
        self.discovered = {}
        self.port = None
        self.logins = {}
        self.model_sync_lock = threading.Lock()
        self.refresh_lock = threading.Lock()
        self.refreshes = {}
        self.models_stop = threading.Event()
        self.models_thread = None
        # Bound buffered requests separately from actual upstream execution.
        self.admission = threading.BoundedSemaphore(12)
        self.account_limits = {}
        self.account_wait_seconds = 30
        self.slots = threading.BoundedSemaphore(4)
        self.selection_lock = threading.Lock()
        self.bindings = {}
        self.turn_locks = {}
        self.decision_engine = decisions.Engine(self)
        self.receipt_path = str(self.root / 'sessions.db')
        with self.receipts() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS requests
              (id TEXT PRIMARY KEY, session TEXT, route TEXT, account TEXT, model TEXT,
               decision TEXT, status TEXT, started REAL, duration REAL, input_tokens INTEGER,
               output_tokens INTEGER, error TEXT, actual_model TEXT)''')
            columns = {r['name'] for r in conn.execute('PRAGMA table_info(requests)')}
            for name in ('model', 'decision_id', 'entry_mode', 'account_id', 'account_policy',
                         'account_agent', 'task_id', 'model_group', 'requested_group',
                         'followup_of', 'followup_kind'):
                if name not in columns:
                    conn.execute(f'ALTER TABLE requests ADD COLUMN {name} TEXT')
            conn.execute('CREATE TABLE IF NOT EXISTS account_notes (account_id TEXT PRIMARY KEY, note TEXT NOT NULL)')
            conn.execute('''CREATE TABLE IF NOT EXISTS desktop_turns
                (session TEXT PRIMARY KEY, turn TEXT NOT NULL, mode TEXT NOT NULL,
                 model TEXT NOT NULL, subject TEXT NOT NULL)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS chat_modes
                (session TEXT PRIMARY KEY, mode TEXT NOT NULL CHECK(mode IN ('native','qpool')))''')
            conn.execute('''CREATE TABLE IF NOT EXISTS control_plans
                (token TEXT PRIMARY KEY, session TEXT NOT NULL, subject TEXT NOT NULL,
                 detail TEXT NOT NULL, created REAL NOT NULL)''')
            conn.execute('CREATE INDEX IF NOT EXISTS control_plans_session ON control_plans(session, created DESC)')
            conn.execute('''CREATE TABLE IF NOT EXISTS control_queue
                (session TEXT NOT NULL, queued_id TEXT NOT NULL, subject TEXT NOT NULL,
                 result TEXT, PRIMARY KEY(session, queued_id))''')
            conn.execute('''CREATE TABLE IF NOT EXISTS control_previous
                (session TEXT PRIMARY KEY, turn TEXT, subject TEXT NOT NULL, detail TEXT NOT NULL)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS control_preferences
                (session TEXT PRIMARY KEY, subject TEXT NOT NULL, model TEXT NOT NULL,
                 effort TEXT, actual_model TEXT)''')
            if 'actual_effort' not in {r['name'] for r in conn.execute('PRAGMA table_info(control_preferences)')}:
                conn.execute('ALTER TABLE control_preferences ADD COLUMN actual_effort TEXT')
            conn.execute('''CREATE TABLE IF NOT EXISTS decisions
                (id TEXT PRIMARY KEY, created REAL, route TEXT, session TEXT, scope TEXT, detail TEXT)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS switch_events
                (session TEXT NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL, source TEXT,
                 target TEXT, model TEXT NOT NULL, request_id TEXT UNIQUE, refusal TEXT,
                 CHECK ((request_id IS NULL) != (refusal IS NULL)))''')
            conn.execute('CREATE INDEX IF NOT EXISTS switches_by_chat ON switch_events(session, at)')
            conn.execute('CREATE INDEX IF NOT EXISTS requests_session ON requests(session)')
            conn.execute('CREATE INDEX IF NOT EXISTS requests_started ON requests(started DESC)')
            conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS requests_task ON requests(task_id) WHERE task_id IS NOT NULL')
            conn.execute('CREATE INDEX IF NOT EXISTS requests_chat_tasks ON requests(session) WHERE task_id IS NOT NULL')
            conn.execute('CREATE INDEX IF NOT EXISTS requests_followups ON requests(followup_of) WHERE followup_of IS NOT NULL')
            conn.execute("CREATE INDEX IF NOT EXISTS requests_paid ON requests(started DESC, id DESC) WHERE account_agent='openai_api'")
            conn.execute('CREATE INDEX IF NOT EXISTS decisions_created ON decisions(created DESC)')
            conn.execute('CREATE TABLE IF NOT EXISTS legacy_bindings (session TEXT PRIMARY KEY, account TEXT NOT NULL, route TEXT NOT NULL, binding TEXT)')
            conn.execute('CREATE TABLE IF NOT EXISTS session_bindings (session TEXT PRIMARY KEY, route TEXT NOT NULL, binding TEXT NOT NULL)')
            conn.execute('''CREATE TABLE IF NOT EXISTS legacy_migrations
                (session TEXT PRIMARY KEY, source TEXT NOT NULL, target TEXT NOT NULL,
                 route TEXT NOT NULL, previous_binding TEXT NOT NULL, user_count INTEGER NOT NULL,
                 state TEXT NOT NULL, created REAL NOT NULL)''')
            conn.execute("UPDATE requests SET status='interrupted', error='服务重启，结果未确认' WHERE status='running'")
        os.chmod(self.receipt_path, 0o600)
        # Grants are invalidated on restart until user enables a route again.
        self.grant = None
        self.active = None
        self.access = RecentAccess()
        self.audit_error = None
        self.desktop_error = None

    @contextmanager
    def receipts(self):
        conn = sqlite3.connect(self.receipt_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def data(self):
        return json.loads(self.path.read_text()) if self.path.exists() else {'routes': []}

    def adapter(self, account, *, initialize=True, deadline=None):
        wait = max(0, deadline-time.monotonic()) if deadline is not None else -1
        if not self.adapter_lock.acquire(timeout=wait):
            raise TimeoutError()
        try:
            aid = account['id']
            if aid in self.adapters and self.adapters[aid].account['source'] != account['source']:
                if not initialize:
                    raise CollectorError('账号引用已变化，请重新关联登录')
                self.adapters.pop(aid).close()
            if aid not in self.adapters:
                cls = openai_account.APIAdapter if account['agent'] == 'openai_api' else Adapter
                self.adapters[aid] = cls(self.root / 'adapters' / digest(aid)[:16], account)
            adapter = self.adapters[aid]
        finally:
            self.adapter_lock.release()
        return adapter.ensure() if initialize else adapter

    def connect_api(self, data):
        if set(data) - {'api_key', 'label', 'consent'} or data.get('consent') is not True:
            raise CollectorError('请确认在本机保存 Key，并理解 API 调用单独计费')
        key = openai_account.validate_key(data.get('api_key'))
        label = data.get('label', 'OpenAI API')
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= 60 or 'sk-' in label:
            raise CollectorError('请填写 1–60 字的账号名称，不要把密钥填入名称')
        models = openai_account.list_models(key)
        identity = openai_account.fingerprint(key)
        aid = 'openai-' + identity[:16]
        path = self.root / 'api-keys' / (aid + '.json')
        account = {'id': aid, 'agent': 'openai_api', 'label': label.strip(), 'paid_enabled': True,
                   'source': {'credentials_file': str(path), 'subject_field': 'identity',
                              'expected_subject': identity, 'fields': {'api_key': 'api_key', 'identity': 'identity'}},
                   'pools': [{'id': aid + '-api', 'kind': 'payg', 'unit': 'tokens', 'billing': 'provider',
                              'cost_per_unit': 0, 'capability_tier': 5, 'windows': []}]}
        with self.lock:
            raw = json.loads(profiles.config_path().read_text()) if profiles.config_path().exists() else {'accounts': [], 'channels': []}
            self.merge_models(raw, account, models)
            raw['accounts'] = [a for a in raw['accounts'] if a['id'] != aid] + [account]
            config = profiles.load(raw)
            atomic(path, {'api_key': key, 'identity': identity})
            db = Database(self.db_path)
            try:
                pools.register(db, config)
                atomic(profiles.config_path(), raw)
            finally:
                db.close()
        return {'connected': aid, 'models': account['model_inventory']['selectable']}

    def merge_models(self, raw, account, upstream):
        known = self.model_metadata()
        is_api = account['agent'] == 'openai_api'
        selectable = sorted(m for m in upstream if m in known and known[m].get('visibility', 'list') == 'list'
                            and (not is_api or known[m].get('supported_in_api', True)))
        available = set(selectable)
        # Keep IDs referenced by routes, but revoke eligibility when a model disappears.
        for channel in raw['channels']:
            if channel['account_id'] == account['id'] and channel.get('type') == 'native':
                channel['available'] = channel['model'] in available
        for model in selectable:
            cid = account['id'] + '-' + model
            if any(c['id'] == cid for c in raw['channels']):
                continue
            regular = any(word in model for word in ('luna', 'spark', 'mini'))
            raw['channels'].append({'id': cid, 'type': 'native', 'account_id': account['id'],
                'pool_id': account['pools'][0]['id'], 'model': model, 'available': True,
                'group': 'regular' if regular else 'primary', 'capability_tier': 2 if regular else 5})
        missing = sorted(set(known) - set(upstream))
        excluded = [{'model': m, 'reason': '上游目录未提供' if m in missing else
                     'Codex 隐藏模型' if m in known and known[m].get('visibility') == 'hide' else
                     '当前 Codex 无匹配能力信息或不支持 API'}
                    for m in sorted((set(upstream) | set(missing)) - available)]
        account['model_inventory'] = {'upstream': upstream, 'selectable': selectable, 'excluded': excluded,
                                      'synced_at': time.time(), 'error': None}

    def sync_models(self, aid=None):
        if not self.model_sync_lock.acquire(blocking=False):
            raise CollectorError('模型目录正在同步，请稍候')
        results, errors = [], []
        try:
            accounts = profiles.load()['accounts']
            if aid and aid not in accounts:
                raise CollectorError('账号不存在')
            for account in accounts.values():
                if self.models_stop.is_set():
                    break
                if account['agent'] not in ('codex', 'openai_api') or aid and account['id'] != aid:
                    continue
                try:
                    adapter = self.adapter(account)
                    models = adapter.refresh_models()
                    with self.lock:
                        if self.models_stop.is_set():
                            break
                        raw = json.loads(profiles.config_path().read_text())
                        current = next(a for a in raw['accounts'] if a['id'] == account['id'])
                        if current['source'] != account['source']:
                            raise CollectorError('登录引用已变化，请重新同步')
                        self.merge_models(raw, current, models)
                        profiles.load(raw)
                        atomic(profiles.config_path(), raw)
                    results.append({'account_id': account['id'], 'models': current['model_inventory']['selectable']})
                except Exception:
                    errors.append({'account_id': account['id'], 'error': '同步失败，保留上次目录；请检查登录、网络或 Key 权限'})
            if results:
                with self.lock:
                    if self.active and not self.models_stop.is_set():
                        try:
                            self.catalog(self.active)
                        except CollectorError:
                            # A removed route model is already marked unavailable. Keep
                            # the last valid alias metadata until the route is repaired.
                            pass
            return {'synced': results, 'errors': errors}
        finally:
            self.model_sync_lock.release()

    def start_model_sync(self):
        def worker():
            while not self.models_stop.wait(30):
                try:
                    self.sync_models()
                except Exception:
                    pass
                if self.models_stop.wait(270):
                    break
        self.models_thread = threading.Thread(target=worker, daemon=True)
        self.models_thread.start()

    def discover(self):
        homes = {Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))).expanduser()}
        homes.update((self.root / 'logins').glob('*'))
        for account in profiles.load()['accounts'].values():
            if account['agent'] == 'codex' and account['source'].get('credentials_file'):
                homes.add(Path(account['source']['credentials_file']).expanduser().parent)
        configured = {a['source']['expected_subject']: a for a in profiles.load()['accounts'].values()
                      if a['agent'] == 'codex'}
        result = []
        for home in sorted(homes):
            path = home / 'auth.json'
            try:
                tokens = read_login(path)
            except CollectorError:
                continue
            sid = digest(str(path.resolve()) + tokens['account_id'])[:20]
            self.discovered[sid] = (path.resolve(), tokens['account_id'])
            existing = configured.get(tokens['account_id'])
            linked = bool(existing and Path(existing['source'].get('credentials_file', '')).expanduser().resolve() == path.resolve())
            result.append({'id': sid, **metadata(tokens), 'location': str(home),
                           'connected': linked, 'reconnect': bool(existing and not linked)})
        return {'sources': result}

    def connect(self, data):
        sid = data.get('source_id')
        if sid not in self.discovered:
            raise CollectorError("请先点击发现本机账号，再选择接入")
        path, subject = self.discovered[sid]
        tokens = read_login(path, subject)
        meta = metadata(tokens)
        aid = 'codex-' + digest(subject)[:12]
        account = {'id': aid, 'agent': 'codex', 'label': meta['hint'] + ' · ' + meta['plan'],
                   'source': {'credentials_file': str(path), 'subject_field': 'account_id',
                              'expected_subject': subject, 'fields': {'access_token': 'tokens.access_token',
                              'account_id': 'tokens.account_id'}, 'profile_env': 'CODEX_HOME', 'profile_dir': str(path.parent)},
                   'pools': []}
        observed = ledger.now_utc()
        readings = codex.fetch_readings({'access_token': tokens['access_token'], 'account_id': subject})
        limits = [r for r in readings if r.used_percent is not None and r.window_key != 'credits']
        if not limits:
            raise CollectorError("未取得订阅额度窗口，暂不能启用账号")
        adapter = self.adapter(account)
        known_models = self.model_metadata()
        available_models = [m for m in adapter.models if m in known_models]
        if not available_models:
            raise CollectorError("尚无匹配的 Codex 模型能力目录，请先启动原 Codex 更新目录，再重新接入")
        read_login(path, subject)  # login must remain bound throughout onboarding
        pid = aid + '-subscription'
        account['pools'] = [{'id': pid, 'kind': 'subscription', 'unit': 'requests',
                             'capability_tier': 5, 'max_age_seconds': 180,
                             'windows': [{'key': r.window_key} for r in limits]}]
        with self.lock:
            configpath = profiles.config_path()
            raw = json.loads(configpath.read_text()) if configpath.exists() else {'accounts': [], 'channels': []}
            existing = next((a for a in raw['accounts'] if a['agent'] == 'codex'
                             and a['source']['expected_subject'] == subject), None)
            if existing:
                if existing['id'] != aid:
                    raise CollectorError("此账号已有旧版配置，请使用其已绑定的登录目录")
                if existing['source'] == account['source']:
                    raise CollectorError("此账号已经接入，可直接配置路由")
                raw['accounts'] = [a for a in raw['accounts'] if a['id'] != aid]
            raw['accounts'].append(account)
            self.merge_models(raw, account, adapter.models)
            config = profiles.load(raw)
            db = Database(self.db_path)
            try:
                pools.register(db, config)
                outcome = pools.apply_snapshot(db, config, aid, readings, observed)
                if outcome.get('incomplete'):
                    raise CollectorError("额度窗口不完整，请重新接入")
                atomic(configpath, raw)
            finally:
                db.close()
        return {'connected': aid, 'models': account['model_inventory']['selectable']}

    def start_login(self):
        binary = shutil.which('codex')
        if not binary:
            raise CollectorError("未找到 Codex CLI")
        with self.lock:
            if any(p.poll() is None for p, _ in self.logins.values()):
                raise CollectorError("已有登录窗口等待完成，请先完成该登录")
            ident = secrets.token_hex(8)
            home = self.root / 'logins' / ident
            home.mkdir(parents=True, mode=0o700)
            # Native browser login; never collect passwords, cookies or MFA in our UI.
            process = subprocess.Popen([binary, 'login'], env={**os.environ, 'CODEX_HOME': str(home)},
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.logins[ident] = (process, time.monotonic())
        return {'id': ident, 'status': 'waiting', 'message': '请在 Codex 打开的浏览器中完成登录，然后点击重新发现。'}

    @staticmethod
    def parse_route(data, config):
        if not isinstance(data, dict) or not isinstance(data.get('name'), str):
            raise CollectorError('请填写路由名称')
        failover = data.get('auto_failover', False)
        if type(failover) is not bool:
            raise CollectorError('请选择是否允许额度耗尽后自动切换订阅')
        strategy = data.get('account_strategy', 'ordered')
        if strategy not in ('ordered', 'earliest_reset'):
            raise CollectorError('请选择有效的账号顺序')
        name = data.get('name', '').strip()
        mode = data.get('mode')
        if not name or len(name) > 60 or mode not in ('fixed', 'local', 'decider', 'model'):
            raise CollectorError("填写路由名称并选择有效策略")
        channels = {c['id']: c for c in config['channels'] if c.get('type') == 'native' and c.get('available', True)}
        groups = {}
        for key in ('regular', 'primary'):
            ids = data.get(key, [])
            if not isinstance(ids, list) or any(not isinstance(i, str) or i not in channels for i in ids):
                raise CollectorError("请选择已经接入的账号和模型")
            if len(set(ids)) != len(ids):
                raise CollectorError("模型不可重复")
            groups[key] = ids
        if not groups['primary'] or mode != 'fixed' and not groups['regular']:
            raise CollectorError("请选择主力模型；自动路由还需选择常规模型")
        if set(groups['primary']) & set(groups['regular']):
            raise CollectorError("同一账号模型不能同时属于两组")
        decision_settings = decisions.validate(data.get('decision')) if mode == 'model' else None
        allow_api = data.get('allow_api', False)
        if type(allow_api) is not bool:
            raise CollectorError('请选择是否允许 API 计费')
        chosen = groups['regular'] + groups['primary']
        if decision_settings and decision_settings['provider'] == 'account':
            chosen = chosen + [decision_settings['channel_id']]
        if not allow_api and any(config['accounts'][channels[c]['account_id']]['agent'] == 'openai_api' for c in chosen):
            raise CollectorError('此方案包含 API 模型，请勾选允许 API 计费后保存')
        if mode == 'decider' and not config['routing']['endpoint']:
            raise CollectorError("尚未配置决策服务，请先使用本地规则或固定模型")
        if mode != 'fixed':
            regular_accounts = {channels[c]['account_id'] for c in groups['regular']}
            primary_accounts = {channels[c]['account_id'] for c in groups['primary']}
            if not regular_accounts & primary_accounts:
                raise CollectorError("自动路由的两组至少需要一个共同账号，避免会话中途迁移账号")
        route = {'name': name, 'mode': mode, 'allow_api': allow_api, **groups}
        if decision_settings is not None:
            route['decision'] = decision_settings
        # Omit the default to preserve fingerprints of existing routes and bindings.
        if failover:
            subscriptions = {aid for aid in candidates.primary_accounts(config, route)
                             if config['accounts'][aid]['agent'] == 'codex'}
            if len(subscriptions) < 2:
                raise CollectorError('自动切换需要在主力组中选择至少两个订阅账号')
            route['auto_failover'] = True
        if strategy != 'ordered':
            route['account_strategy'] = strategy
        return route

    @staticmethod
    def local_group(text):
        # Conservative local fallback, explicitly not an LLM classifier.
        simple = len(text) <= 800 and bool(re.search(r'翻译|translate|总结|摘要|summari[sz]e|润色|改写|拼写|格式化|你好|hello|只回复|reply.*only', text, re.I))
        complex_task = bool(re.search(r'架构|重构|安全|并发|迁移|实现|修复|debug|implement|refactor|security|design|terminal|shell|tool|运行|执行|文件|代码|算法', text, re.I))
        group = 'regular' if simple and not complex_task else 'primary'
        why = '本地规则：简单文字任务' if group == 'regular' else '本地规则：复杂或不确定任务走主力'
        return group, why

    def preview_route(self, data):
        config = profiles.load()
        route = self.parse_route(data.get('route'), config)
        group = data.get('group')
        if 'task' in data:
            text = data['task']
            if route['mode'] != 'local' or not isinstance(text, str) or not text.strip() or len(text.encode()) > 16000:
                raise CollectorError('仅本地规则可试算任务文本，请输入 1 至 16000 字节的任务')
            group, _ = self.local_group(text)
        if group not in ('primary', 'regular') or (route['mode'] == 'fixed' and group != 'primary'):
            raise CollectorError('请选择当前方案支持的模型组')
        self.catalog(route, write=False)
        conn = sqlite3.connect(self.db_path.resolve().as_uri() + '?mode=ro', uri=True)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute('BEGIN')
            _, error, options = candidates.choose(config, conn, route, group)
            return {'options': options, 'error': error, 'group': group}
        finally:
            conn.close()

    def save_route(self, data):
        with self.lock:
            route = self.parse_route(data, profiles.load())
            raw = self.data()
            ident = data.get('id') or secrets.token_hex(6)
            if data.get('id') and ident not in {r['id'] for r in raw['routes']}:
                raise CollectorError("路由不存在")
            if data.get('require_inactive') and self.active and self.active['id'] == ident:
                raise CollectorError('该方案已启用，请刷新后应用到当前方案')
            route['id'] = ident
            raw['routes'] = [r for r in raw['routes'] if r['id'] != ident] + [route]
            self.catalog(route, write=False)
            if data.get('apply_to_active') is True:
                if not self.active or self.active['id'] != ident or not self.grant:
                    raise CollectorError('只能原位发布当前活动方案')
                # Prevent a new gateway request from starting during publication.
                # Existing requests must finish, including adapter/stream cleanup.
                with self.selection_lock:
                    if any(k[0] in ('request', 'control-prepare') for k in self.turn_locks):
                        raise CollectorError('仍有请求运行，未发布；请等待请求结束')
                    old = self.active
                    old_hash = digest(json.dumps(old, sort_keys=True))
                    if 'expected_revision' in data and data['expected_revision'] != old_hash:
                        raise CollectorError('当前路由已被修改，请刷新后重新编辑')
                    new_hash = digest(json.dumps(route, sort_keys=True))
                    files = [self.path, self.root/'catalog.json', self.root/'desktop-route.json']
                    before = {p:p.read_text() if p.exists() else None for p in files}
                    try:
                        with self.receipts() as conn:
                            self.catalog(route)
                            atomic(self.path, raw)
                            conn.execute('UPDATE session_bindings SET route=? WHERE route=?', (new_hash, old_hash))
                            conn.execute('UPDATE legacy_migrations SET route=? WHERE route=?', (new_hash, old_hash))
                            self.active = route
                            desktop.persist_route(self)
                        if old_hash != new_hash:
                            self.access = RecentAccess()
                    except Exception:
                        self.active = old
                        for path, content in before.items():
                            if content is None:
                                path.unlink(missing_ok=True)
                            else:
                                atomic(path, content)
                        raise
                return route
            atomic(self.path, raw)
            # Editing an active route revokes its entry until explicitly enabled.
            if self.active and self.active['id'] == ident and self.active != route:
                self.disable()
        return route

    def model_metadata(self):
        config = profiles.load()
        homes = {Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))).expanduser()}
        homes.update(Path(a['source']['profile_dir']) for a in config['accounts'].values()
                     if a['agent'] == 'codex' and a['source'].get('profile_dir'))
        known = {}
        # Deterministic precedence: use the newest local catalog per model.
        def freshness(home):
            try:
                return (home / 'models_cache.json').stat().st_mtime
            except OSError:
                return 0
        for home in sorted(homes, key=lambda p: (freshness(p), str(p))):
            try:
                known.update({m['slug']: m for m in json.loads((home / 'models_cache.json').read_text())['models']})
            except (OSError, ValueError, KeyError):
                continue
        return known

    def catalog(self, route, write=True):
        config = profiles.load()
        ids = set(route['primary'] + (route['regular'] if route['mode'] != 'fixed' else []))
        if any(c.get('available') is False for c in config['channels'] if c['id'] in ids):
            raise CollectorError('方案含已从上游目录移除的模型，请重新选择')
        models = {c['model'] for c in config['channels'] if c['id'] in ids}
        known = self.model_metadata()
        if models - known.keys():
            raise CollectorError("所选模型缺少本机 Codex 能力信息，请选择当前 Codex 模型目录中的模型")
        entries = [known[m] for m in sorted(models)]
        if not entries:
            raise CollectorError("路由中没有可用模型")
        for field in ('shell_type', 'apply_patch_tool_type', 'web_search_tool_type'):
            if len({str(e.get(field)) for e in entries}) > 1:
                raise CollectorError("所选模型的工具协议不一致，请分别建立固定路由")
        common = set.intersection(*[{r['effort'] for r in e['supported_reasoning_levels']} for e in entries])
        if 'medium' not in common:
            raise CollectorError("所选模型不支持共同的 medium 推理档位")
        model = dict(entries[0], slug='qpool-auto', display_name='qpool auto',
                     description='Automatic model routing. Existing OpenAI chats keep their original account through the desktop gateway.', upgrade=None,
                     context_window=min(e['context_window'] for e in entries),
                     max_context_window=min(e.get('max_context_window', e['context_window']) for e in entries),
                     supported_reasoning_levels=[r for r in entries[0]['supported_reasoning_levels'] if r['effort'] in common],
                     input_modalities=sorted(set.intersection(*[set(e['input_modalities']) for e in entries])),
                     default_reasoning_level='medium', visibility='list', additional_speed_tiers=[], service_tiers=[])
        if write:
            # This is a global Codex catalog, also used by existing OpenAI threads.
            # Route membership must only constrain routing, never the original picker.
            atomic(self.root / 'catalog.json', {'models': [model] +
                   [entry for slug, entry in known.items() if slug != 'qpool-auto']})

    def enable(self, ident):
        if self.audit_error:
            raise CollectorError(self.audit_error)
        with self.lock:
            route = next((r for r in self.data()['routes'] if r['id'] == ident), None)
            if not route or not self.port:
                raise CollectorError("请选择已保存的路由")
            if route['mode'] == 'model':
                decisions.validate(route.get('decision'))
            self.catalog(route)
            # Enabling an unchanged plan is idempotent, including its grant.
            # Persisted bindings are history, not disposable entry credentials:
            # retain them even when switching plans so restoring a plan restores
            # its sessions. select() checks the saved route fingerprint.
            if self.active == route and self.grant:
                return self.status()
            self.active = route
            self.grant = secrets.token_urlsafe(32)
            self.access = RecentAccess()
            self.write_entry()
            desktop.persist_route(self)
            self.desktop_error = None
        return self.status()

    def write_entry(self):
        atomic(self.root / 'entry.json', {'token': self.grant, 'port': self.port, 'route': self.active['id'],
                                        'codex': shutil.which('codex'), 'home': os.environ.get('CODEX_HOME')})
        atomic(self.root / 'codex-qpool', ENTRY_SCRIPT, 0o700)

    def launch(self, data):
        if not self.active:
            raise CollectorError("请先启用路由")
        cwd = Path(data.get('cwd', '')).expanduser().resolve()
        if not cwd.is_dir():
            raise CollectorError("工作目录不存在")
        if sys.platform != 'darwin':
            raise CollectorError("此系统请复制启动命令到终端执行")
        path = self.root / 'launch-codex.command'
        atomic(path, '#!/bin/sh\ncd -- ' + shlex.quote(str(cwd)) + '\nexec ' +
               shlex.quote(str(self.root / 'codex-qpool')) + '\n', 0o700)
        subprocess.run(['/usr/bin/open', '-a', 'Terminal', str(path)], check=True, timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {'opened': True}

    def disable(self):
        self.grant = None
        self.active = None
        self.access = RecentAccess()
        self.bindings.clear()
        (self.root / 'entry.json').unlink(missing_ok=True)
        (self.root / 'desktop-route.json').unlink(missing_ok=True)
        return {'disabled': True}

    def set_account_note(self, data):
        aid, note = data.get('account_id'), data.get('note')
        if set(data) != {'account_id', 'note'} or not isinstance(aid, str) or not isinstance(note, str):
            raise CollectorError('请选择账号并填写备注')
        note = note.strip()
        if len(note) > 60 or not note.isprintable() or re.search(r'(?<![a-zA-Z0-9])sk-', note):
            raise CollectorError('请填写最多 60 字的单行备注，不要填写密钥')
        if aid not in profiles.load()['accounts']:
            raise CollectorError('账号不存在')
        # Keep annotations independent of account discovery, relinking and catalog refreshes.
        with self.receipts() as conn:
            if note:
                conn.execute('INSERT OR REPLACE INTO account_notes VALUES (?,?)', (aid, note))
            else:
                conn.execute('DELETE FROM account_notes WHERE account_id=?', (aid,))
        return {'account_id': aid, 'note': note}

    @staticmethod
    def account_policy(conn, session, binding, *, approval, legacy, migrated):
        """Capture the execution policy at dispatch. Later chat changes cannot rewrite it."""
        if approval:
            return '原生审批：保留登录账号，不参与 Plus 优先'
        if migrated:
            return '已按授权切换订阅，沿用原模型'
        move = conn.execute('SELECT state,target FROM legacy_migrations WHERE session=?', (session,)).fetchone()
        if move and move['state'] == 'pending':
            return '本次执行时切换尚未生效，沿用原绑定'
        if move and move['state'] == 'selected' and move['target'] == binding['channel']['account_id']:
            return '沿用已切换的订阅账号'
        if legacy and not binding.get('automatic_account'):
            return '原生聊天：保留原账号，不参与 Plus 优先'
        return binding.get('account_policy', '自动路由，沿用会话绑定账号')

    def status(self):
        active = self.active
        with self.receipts() as conn:
            access = self.access.snapshot(conn)
            rows = [dict(row) for row in conn.execute('SELECT * FROM requests ORDER BY started DESC LIMIT 100')]
            # Old streams could fail after a successful move. The old text
            # contradicted the recorded account policy. Leave stored rows intact.
            for row in rows:
                if row.get('error') == '上游生成失败；未自动切换账号或重放':
                    row['error'] = '上游生成失败，qpool 未自动重发本次请求'
            notes = dict(conn.execute('SELECT account_id,note FROM account_notes'))
            migrations = {row['session']: dict(row) for row in conn.execute(
                "SELECT session,target,state FROM legacy_migrations WHERE state='pending'")}
            chats = chat_routing.chat_status(conn, active, migrations)
            judgments = [dict(json.loads(row['detail']), id=row['id'], created=row['created'],
                         route=row['route'], session=row['session'], scope=row['scope']) for row in
                         conn.execute('SELECT * FROM decisions ORDER BY created DESC LIMIT 100')]
        for ident, (process, since) in list(self.logins.items()):
            if process.poll() is None and time.monotonic() - since > 600:
                process.terminate()
        return {'routes': self.data()['routes'], 'active': active, 'access': access, 'audit_error': self.audit_error,
                'active_revision': digest(json.dumps(active, sort_keys=True)) if active else None,
                'entry_command': shlex.quote(str(self.root / 'codex-qpool')) if active else None,
                'codex_installed': bool(shutil.which('codex')),
                'adapter_installed': bool(shutil.which('CLIProxyAPI') or shutil.which('cliproxyapi')),
                'api_key_directory': str(self.root / 'api-keys'),
                'desktop': desktop.status(self),
                'sessions': rows, 'decisions': judgments, 'chats': chats, 'account_notes': notes}

    def refresh(self, aid, *, deadline=None):
        # Share only the in-flight poll. Every caller still rechecks its own
        # account, model, windows and freshness from SQLite after waking up.
        account = profiles.load()['accounts'].get(aid)
        if not account:
            raise CollectorError('额度账号已移除')
        key = (aid, account['agent'], account['source']['expected_subject'])
        if deadline is not None and time.monotonic() >= deadline:
            raise CollectorError('账号额度刷新超时')
        with self.refresh_lock:
            pending = self.refreshes.get(key)
            owner = pending is None
            if owner:
                self.refreshes[key] = pending = Future()
        if owner:
            success = False
            try:
                with closing(Database(self.db_path)) as db:
                    result = pools.sync_accounts(db, apply=True, account_id=aid, deadline=deadline)
                success = not result['errors']
            finally:
                with self.refresh_lock:
                    self.refreshes.pop(key)
                    pending.set_result(success)
        else:
            timeout = None if deadline is None else max(0, deadline - time.monotonic())
            try:
                success = pending.result(timeout=timeout)
            except WaitTimeout as exc:
                raise CollectorError('等待账号额度刷新超时') from exc
        if not success:
            raise CollectorError("账号额度刷新失败，请在账号页重新同步或登录")

    def record_decision(self, result, route, session, scope='route'):
        ident = secrets.token_hex(12)
        try:
            with self.receipts() as conn:
                conn.execute('INSERT INTO decisions VALUES (?,?,?,?,?,?)',
                    (ident, time.time(), route, session, scope, json.dumps(result, ensure_ascii=False)))
        except sqlite3.Error as exc:
            self.audit_error = '决策记录写入失败，请检查磁盘与权限后重启服务'
            self.disable()
            raise CollectorError(self.audit_error) from exc
        return dict(result, id=ident)

    def test_decision(self, data):
        text = data.get('task')
        if not isinstance(text, str) or not text.strip() or len(text.encode()) > 16000:
            raise CollectorError('测试任务须为 1 至 16000 字节的文字')
        settings = decisions.validate(data.get('decision'))
        if settings['provider'] == 'account':
            config = profiles.load()
            channel = next(c for c in config['channels'] if c['id'] == settings['channel_id'])
            if config['accounts'][channel['account_id']]['agent'] == 'openai_api' and data.get('allow_api') is not True:
                raise CollectorError('测试此决策模型会产生 API 用量，请先勾选允许 API 计费')
        result = self.decision_engine.run(settings, text,
                                         [{'role': 'user', 'content': text}])
        return self.record_decision(result, '页面测试', '', 'test')

    @contextmanager
    def turn_lock(self, key):
        # Serialize duplicate requests of one session without blocking other sessions.
        with self.selection_lock:
            slot = self.turn_locks.setdefault(key, [threading.Lock(), 0])
            slot[1] += 1
        try:
            with slot[0]:
                yield
        finally:
            with self.selection_lock:
                slot[1] -= 1
                if slot[1] == 0:
                    self.turn_locks.pop(key, None)

    @contextmanager
    def migration_guard(self, sid):
        # Serialize the console with desktop HTTP, deferred preselection and
        # legacy HTTP. Never hold a SQLite transaction while waiting for a turn.
        with self.turn_lock(('desktop-switch', sid)), self.turn_lock(('control-prepare', sid)):
            with self.turn_lock(('request', sid)):
                yield

    def schedule_migration(self, data):
        """Only the execution subscription changes. Native login and approvals stay put."""
        sid, target = chat_routing.session_id(data), data.get('target_account_id')
        if data.get('confirm') is not True or not isinstance(target, str):
            raise CollectorError('请选择目标订阅账号，并确认原地迁移')
        with self.migration_guard(sid):
            route, grant = self.active, self.grant
            if not route or not grant:
                raise CollectorError('请先启用原聊天的路由方案')
            revision = digest(json.dumps(route, sort_keys=True))
            with self.receipts() as conn:
                saved = conn.execute('SELECT * FROM legacy_bindings WHERE session=?', (sid,)).fetchone()
                legacy = saved is not None
                pin = conn.execute('SELECT turn,mode FROM desktop_turns WHERE session=?', (sid,)).fetchone()
                if not legacy or pin:
                    chat_routing.check_owner(self, conn, sid)
                if not legacy:
                    saved = conn.execute('SELECT * FROM session_bindings WHERE session=?', (sid,)).fetchone()
                prior = conn.execute('SELECT * FROM legacy_migrations WHERE session=?', (sid,)).fetchone()
                running = conn.execute("SELECT 1 FROM requests WHERE session=? AND status='running'", (sid,)).fetchone()
            if not saved or not saved['binding'] or (prior and prior['state'] != 'selected') or running:
                raise CollectorError('会话尚未绑定、已有迁移计划或仍有请求运行，未修改')
            binding = json.loads(saved['binding'])
            if saved['route'] != (route['id'] if legacy else revision) or type(binding.get('user_count')) is not int:
                raise CollectorError('原路由或用户轮次边界未确认，未修改')
            # Older control plans stored their token in place of the protocol UUID.
            if pin and pin['mode'] == 'qpool' and pin['turn'] != binding['turn'] and 'control_token' not in binding:
                binding['control_turn'] = pin['turn']
            config = profiles.load()
            execution_source = binding['channel']['account_id']
            # The original table uses source for the legacy login. New desktop
            # sessions keep the login subject in desktop_turns independently.
            source = saved['account'] if legacy else execution_source
            if data.get('source_account_id', execution_source) != execution_source:
                raise CollectorError('当前执行账号已变化，请刷新后确认')
            if (execution_source == target or any(config['accounts'].get(aid, {}).get('agent') != 'codex'
                                                  for aid in (target, source, execution_source))):
                raise CollectorError('仅支持显式迁移到另一个已接入的订阅账号')
            if prior:
                if ((legacy and prior['source'] != source) or prior['target'] != execution_source
                        or prior['route'] != revision):
                    raise CollectorError('原生身份或当前执行账号与迁移记录不一致，未修改')
            elif execution_source != source and binding.get('automatic_account') is not True:
                raise CollectorError('当前执行账号与原生绑定不一致，未修改')
            # Only the target needs remaining quota.
            profiles.credentials(config['accounts'][source], codex)
            if execution_source != source:
                profiles.credentials(config['accounts'][execution_source], codex)
            channel = self.migration_channel(config, route, target, binding['channel']['model'])
            self.validate_migration_target(channel)
            with self.lock:
                if self.active != route or self.grant != grant:
                    raise CollectorError('检查期间路由已变化，未修改')
                with self.receipts() as conn:
                    conn.execute("INSERT OR REPLACE INTO legacy_migrations VALUES (?,?,?,?,?,?,?,?)",
                                 (sid, source, target, revision, json.dumps(binding),
                                  binding['user_count'], 'pending', time.time()))
            return {'session': sid, 'state': 'pending', 'auth_account': source if legacy else None,
                    'execution_source': execution_source, 'target_account': target,
                    'message': '已安排在下一次新的 qpool 提问切换，原生登录和审批保持不变'}

    def cancel_migration(self, data):
        sid = chat_routing.session_id(data)
        with self.migration_guard(sid), self.receipts() as conn:
            row = conn.execute('SELECT * FROM legacy_migrations WHERE session=?', (sid,)).fetchone()
            if not row or row['state'] != 'pending' or row['target'] != data.get('target_account_id'):
                raise CollectorError('待切换的账号已变化，请刷新后确认')
            if conn.execute('SELECT 1 FROM desktop_turns WHERE session=?', (sid,)).fetchone():
                chat_routing.check_owner(self, conn, sid)
            previous = json.loads(row['previous_binding'])
            account = previous['channel']['account_id']
            # A legacy login may already execute on a different, explicitly
            # selected subscription. Preserve that authorization on cancellation.
            if row['source'] != account and not previous.get('automatic_account'):
                conn.execute("UPDATE legacy_migrations SET state='selected', target=? WHERE session=?", (account, sid))
            else:
                conn.execute('DELETE FROM legacy_migrations WHERE session=?', (sid,))
        return {'session': sid, 'state': 'cancelled'}

    @staticmethod
    def commit_migration(conn, sid, moved, created):
        changed = conn.execute("""UPDATE legacy_migrations SET state='selected'
                                  WHERE session=? AND state='pending' AND target=? AND created=?""",
                               (sid, moved['channel']['account_id'], created))
        if changed.rowcount != 1:
            raise switch_history.SwitchError('cancelled', '迁移计划已撤销或变更，未切换账号')
        payload = json.dumps(moved)
        legacy = conn.execute('UPDATE legacy_bindings SET binding=? WHERE session=?', (payload, sid))
        current = conn.execute('UPDATE session_bindings SET binding=? WHERE session=?', (payload, sid))
        if legacy.rowcount + current.rowcount != 1:
            raise CollectorError('未找到唯一的会话绑定，未切换账号')

    def commit_failover(self, conn, sid, route, moved, intent, legacy_account):
        """Publish the change in the same transaction as the first execution receipt."""
        revision = digest(json.dumps(route, sort_keys=True))
        saved = conn.execute('SELECT * FROM legacy_bindings WHERE session=?', (sid,)).fetchone()
        if not saved:
            saved = conn.execute('SELECT * FROM session_bindings WHERE session=?', (sid,)).fetchone()
        prior = conn.execute('SELECT * FROM legacy_migrations WHERE session=?', (sid,)).fetchone()
        if (not saved or not saved['binding'] or saved['route'] != (route['id'] if legacy_account else revision)
                or ('account' in saved.keys() and saved['account'] != legacy_account)
                or (prior and (prior['state'] != 'selected' or prior['route'] != revision))):
            raise switch_history.SwitchError('changed', '会话绑定或手动切换计划已变化，未自动切换')
        previous = json.loads(saved['binding'])
        source = previous['channel']['account_id']
        # Older control bindings stored a plan token instead of the actual
        # turn UUID. Even a retry without its token must not move the chat.
        pin = conn.execute('SELECT turn FROM desktop_turns WHERE session=?', (sid,)).fetchone()
        if pin and pin['turn'] == moved['turn']:
            raise CollectorError('同一轮请求不能自动切换订阅')
        if (digest(json.dumps(previous, sort_keys=True)) != intent['source']
                or previous['turn'] == moved['turn'] or (prior and prior['target'] != source)):
            raise CollectorError('会话已更新，未自动切换，请重新提问')
        config = profiles.load()
        target = moved['channel']
        profiles.credentials(config['accounts'][source], codex)
        profiles.credentials(config['accounts'][target['account_id']], codex)
        with closing(sqlite3.connect(self.db_path.resolve().as_uri() + '?mode=ro', uri=True)) as quota:
            quota.row_factory = sqlite3.Row
            quota.execute('BEGIN')
            quota.execute('SELECT 1 FROM quota_pools LIMIT 1').fetchone()
            selected = candidates.failover_target(config, quota, route, previous['channel'],
                                                  intent['group'], snapshot_time=ledger.now_utc())
        if selected != target or self.active != route:
            raise switch_history.SwitchError('changed', '订阅额度或可用模型已变化，未自动切换，请重新提问')
        conn.execute('INSERT OR REPLACE INTO legacy_migrations VALUES (?,?,?,?,?,?,?,?)',
                     (sid, legacy_account or source, target['account_id'], revision, saved['binding'],
                      previous['user_count'], 'selected', time.time()))
        self.write_binding(conn, route, sid, moved, legacy_account)

    @staticmethod
    def migration_channel(config, route, target, model):
        if target not in candidates.primary_accounts(config, route):
            raise CollectorError('目标订阅没有可用的主力组模型，无法继续自动路由')
        channel = next((c for c in config['channels'] if c['account_id'] == target and c['model'] == model
                        and c.get('type') == 'native' and c.get('available', True)), None)
        if channel is None:
            raise CollectorError('目标订阅未提供原模型或不在当前方案中，未切换账号')
        return channel

    def validate_migration_target(self, channel, *, check_adapter=True):
        account = profiles.load()['accounts'][channel['account_id']]
        profiles.credentials(account, codex)
        self.validate_binding(channel)
        if not check_adapter:
            return  # The gateway checks the adapter under its bounded account lock.
        adapter = self.adapter(account)
        if channel['model'] not in adapter.models:
            raise CollectorError('目标适配器尚未提供原模型，保留原账号绑定')

    def select(self, body, headers, compact=False, legacy_account=None, protocol_turn=None,
               preselect=False, defer_migration=False):
        """Pin tool continuations; never silently replay a request on another model."""
        # Only new decisions carry this activation's marker. A retry reuses
        # the original binding even if an edit has updated its route revision.
        epoch = self.access.epoch
        route = self.active
        if not route:
            raise CollectorError("Codex 入口已停用，请在控制台启用路由")
        if body.get('previous_response_id'):
            raise CollectorError("此入口需要完整对话上下文，不支持 previous_response_id")
        session = headers.get('session_id') or headers.get('thread-id') or headers.get('x-codex-session-id') or body.get('prompt_cache_key')
        if not isinstance(session, str) or not session or len(session) > 512:
            raise CollectorError("请求缺少 Codex 会话标识")
        sid = digest(session)[:16]
        requested = body.get('model')
        manual = legacy_account and requested not in (None, 'qpool-auto')
        items = body.get('input', [])
        if not isinstance(items, list):
            raise CollectorError("需要原生 Codex 的消息列表")
        users = [i for i in items if isinstance(i, dict) and i.get('role') == 'user']
        text = ''
        content = []
        if users:
            content = users[-1].get('content', '')
            text = content if isinstance(content, str) else '\n'.join(c.get('text', '') for c in content
                      if isinstance(c, dict) and c.get('type') in ('input_text', 'text'))
        has_task = bool(text.strip()) or (isinstance(content, list) and any(
            isinstance(c, dict) and c.get('type') == 'input_image' and
            (c.get('image_url') or c.get('file_id')) for c in content))
        key = (self.grant, route['id'], sid)
        turn = protocol_turn or digest(str(len(users)) + ':' + (text if text else json.dumps(content, sort_keys=True)))
        kind = chat_routing.input_kind(items)
        continuation = compact or (not protocol_turn and kind == 'tool')
        with self.turn_lock(key):
            verified_legacy = False
            migration = None
            execution_account = legacy_account
            if legacy_account:
                with self.receipts() as conn:
                    migration = conn.execute('SELECT * FROM legacy_migrations WHERE session=?', (sid,)).fetchone()
                if migration:
                    if migration['source'] != legacy_account or migration['route'] != digest(json.dumps(route, sort_keys=True)):
                        raise CollectorError('迁移的原生身份或路由已变化，请恢复原配置')
                    if migration['state'] == 'selected':
                        execution_account = migration['target']
                    else:
                        try:
                            execution_account = json.loads(migration['previous_binding'])['channel']['account_id']
                        except (ValueError, TypeError, KeyError) as exc:
                            raise CollectorError('迁移的执行源记录无效，保留原账号绑定') from exc
            if not legacy_account:
                with self.receipts() as conn:
                    if conn.execute('SELECT 1 FROM legacy_bindings WHERE session=?', (sid,)).fetchone():
                        raise CollectorError('此聊天已绑定原生入口，请使用原入口继续')
                    migration = conn.execute(
                        "SELECT * FROM legacy_migrations WHERE session=? AND state='pending'", (sid,)).fetchone()
                    if migration and not protocol_turn:
                        raise CollectorError('此聊天有待切换的订阅，请从常驻桌面入口继续')
            binding = None if preselect else self.bindings.get(key)
            automatic_account = False
            if not legacy_account and not binding:
                with self.receipts() as conn:
                    saved = conn.execute('SELECT * FROM session_bindings WHERE session=?', (sid,)).fetchone()
                if saved:
                    if saved['route'] != digest(json.dumps(route, sort_keys=True)):
                        raise CollectorError('此聊天的路由设置已变化，请恢复原路由后继续')
                    binding = json.loads(saved['binding'])
            if legacy_account:
                with self.receipts() as conn:
                    routed = conn.execute('SELECT binding FROM session_bindings WHERE session=?', (sid,)).fetchone()
                    if routed:
                        raise CollectorError('此聊天已绑定 qpool 专用入口，请使用原入口继续')
                    saved = conn.execute('SELECT * FROM legacy_bindings WHERE session=?', (sid,)).fetchone()
                    if saved:
                        if saved['account'] != legacy_account or (saved['binding'] and saved['route'] != route['id']):
                            raise CollectorError('旧聊天已绑定原账号与路由，请恢复对应账号和路由后继续')
                        if not binding and saved['binding']:
                            binding = json.loads(saved['binding'])
                        automatic_account = bool(binding and binding.get('automatic_account') is True)
                        if automatic_account and not migration:
                            # Authentication stays native; only a previously
                            # persisted automatic binding chooses execution.
                            execution_account = binding['channel']['account_id']
                        if binding and binding['channel']['account_id'] != execution_account:
                            raise CollectorError('持久化账号与迁移状态不一致，拒绝重新选择账号')
                        if manual and binding and 'user_count' not in binding:
                            if requested != binding['channel']['model'] and (compact or binding['turn'] == turn):
                                raise CollectorError('旧绑定的同轮或压缩请求不能更换模型')
                            # Old versions saved no turn boundary. Re-establish
                            # only the authenticated account and explicit model.
                            binding = None
                            verified_legacy = True
                    else:
                        if conn.execute("SELECT 1 FROM requests WHERE session=? AND COALESCE(entry_mode,'qpool')!='native' LIMIT 1", (sid,)).fetchone():
                            raise CollectorError('此聊天已有其他入口的执行记录，不能自动重新绑定')
                if not binding and not manual:
                    # No assistant/reasoning/tool history can cross accounts
                    # implicitly. Only the first user message of a fresh chat
                    # may select an account independently of native login.
                    def environment_message(item):
                        value = item.get('content', '')
                        if isinstance(value, list):
                            if (len(value) != 1 or not isinstance(value[0], dict)
                                    or value[0].get('type') not in ('input_text', 'text')):
                                return False
                            value = value[0].get('text', '')
                        return (isinstance(value, str) and value.strip().startswith('<environment_context>')
                                and value.strip().endswith('</environment_context>'))
                    # The native engine adds a separate user message with its
                    # environment before the actual first user task.
                    fresh = len([i for i in users if not environment_message(i)]) == 1 and all(isinstance(i, dict)
                        and i.get('role') in ('user', 'developer', 'system')
                        and (i.get('type') in (None, 'message') or
                             (i.get('role') == 'developer' and i.get('type') == 'additional_tools')) for i in items)
                    if fresh and not compact:
                        execution_account = None
                        automatic_account = True
            if not binding:
                with self.receipts() as conn:
                    seen = conn.execute("SELECT 1 FROM requests WHERE session=? AND COALESCE(entry_mode,'qpool')!='native' LIMIT 1", (sid,)).fetchone()
                if seen and not verified_legacy:
                    raise CollectorError('此会话的路由绑定已失效，请新建会话；不会跨账号迁移已有上下文')
            if migration and not legacy_account and (not binding or migration['source'] != binding['channel']['account_id']
                    or migration['route'] != digest(json.dumps(route, sort_keys=True))):
                raise CollectorError('迁移的执行账号或路由已变化，未切换账号')
            if (migration and migration['state'] == 'pending' and binding and not continuation and has_task
                    and (turn != binding['turn'] if protocol_turn else
                         (len(users) > migration['user_count'] and
                          len(users) > binding.get('user_count', len(users))))):
                if manual and requested != binding['channel']['model']:
                    raise CollectorError('首次迁移需保持原模型，请勿同时更换模型')
                config = profiles.load()
                try:
                    channel = self.migration_channel(config, route, migration['target'], binding['channel']['model'])
                    self.validate_migration_target(channel, check_adapter=not defer_migration)
                except CollectorError as exc:
                    switch_history.rejected(self, sid, 'manual', binding['channel']['model'],
                                            exc, source=binding['channel']['account_id'],
                                            target=migration['target'])
                    raise
                moved = dict(binding, turn=turn, user_count=len(users), channel=channel,
                             task_id=secrets.token_hex(12), access_epoch=epoch, model_group='retained', requested_group=None,
                             decision='已授权原地迁移：保留历史与原模型，执行账号切至目标订阅', decision_id=None)
                moved.pop('control_token', None)
                if preselect or defer_migration:
                    # Neither a prepared turn nor local gateway admission is an execution.
                    return dict(moved, move_created=migration['created']), sid
                with self.selection_lock:
                    if self.grant != key[0]:
                        raise CollectorError('入口已变化，未切换账号')
                    with self.receipts() as conn:
                        self.commit_migration(conn, sid, moved, migration['created'])
                    self.bindings[key] = moved
                return moved, sid
            if binding and (continuation or binding['turn'] == turn) and (not manual or requested == binding['channel']['model']):
                if (migration and migration['state'] == 'pending'
                        and (continuation or (protocol_turn and binding['turn'] == turn))
                        and len(users) < migration['user_count']):
                    # Compaction/tool reconstruction establishes a shorter
                    # visible baseline, never a migration boundary by itself.
                    with self.receipts() as conn:
                        conn.execute('UPDATE legacy_migrations SET user_count=? WHERE session=? AND state=?',
                                     (len(users), sid, 'pending'))
                if binding.get('user_count') != len(users) or binding['turn'] != turn:
                    binding = dict(binding, turn=turn, user_count=len(users))
                    self.store_binding(key, route, sid, binding, legacy_account)
                return binding, sid
            # A resumed native chat may end with historical browser/tool results.
            # Only an authenticated native account and an explicit real model can
            # seed this first binding; an automatic alias cannot infer that model.
            native_resume = legacy_account and manual and not binding and has_task
            native_model_change = (legacy_account and manual and binding and not compact
                                   and len(users) > binding.get('user_count', len(users)))
            if (continuation and not native_resume and not native_model_change) or not has_task:
                raise CollectorError("未找到此轮会话的路由绑定，请新建会话后重试")
            judgment = None
            if manual:
                group, why = 'primary', '旧聊天：保持原账号与指定模型'
            elif route['mode'] == 'fixed':
                group, why = 'primary', '固定模型'
            elif route['mode'] == 'model':
                judgment = self.record_decision(self.decision_engine.run(route['decision'], text, items), route['name'], sid)
                group, why = judgment['group'], judgment['reason']
            elif route['mode'] == 'decider':
                if text.strip():
                    decision = routing.decide(text, profiles.load()['routing'])
                    group, why = decision['group'], decision['reason']
                else:
                    group, why = 'primary', '当前任务没有可评分文字，使用主力组'
            else:
                group, why = self.local_group(text)
            config = profiles.load()
            bound = binding['channel']['account_id'] if binding else execution_account
            may_switch = (binding and route.get('auto_failover') is True
                          and config['accounts'].get(bound, {}).get('agent') == 'codex'
                          and not (migration and migration['state'] == 'pending')
                          and not continuation and kind == 'user' and turn != binding['turn']
                          and type(binding.get('user_count')) is int
                          and (protocol_turn or len(users) > binding['user_count'])
                          and (not manual or requested == binding['channel']['model']))
            if may_switch:
                # Failure warrants a poll, not a replay or proof of exhaustion.
                # Only a successful task or linked follow-up clears that signal.
                # Successful compactions and unlinked legacy replies have neither ID.
                with self.receipts() as conn:
                    last = conn.execute("""
                        SELECT status FROM requests
                        WHERE session=? AND account_id=? AND COALESCE(entry_mode,'qpool')!='native'
                          AND (status IN ('failed','interrupted')
                               OR (status='completed' AND (task_id IS NOT NULL OR followup_of IS NOT NULL)))
                        ORDER BY rowid DESC LIMIT 1""", (sid, bound)).fetchone()
                if last and last['status'] != 'completed':
                    try:
                        self.refresh(bound)
                    except CollectorError:
                        switch_history.rejected(self, sid, 'auto', binding['channel']['model'], 'refresh', source=bound)
                        raise
            db = Database(self.db_path)
            try:
                selected, error, _ = candidates.choose(
                    config, db, route, group,
                    bound_account=bound, live=True,
                    manual_model=requested if manual else None, refresh=self.refresh)
                if not selected and may_switch:
                    scope = 'manual' if manual else group
                    target = None
                    try:
                        target = candidates.failover_target(config, db, route, binding['channel'], scope,
                                                            refresh=self.refresh)
                        if not target:
                            raise switch_history.SwitchError('source', error)
                        profiles.credentials(config['accounts'][bound], codex)
                        self.validate_migration_target(target, check_adapter=False)
                    except CollectorError as exc:
                        switch_history.rejected(self, sid, 'auto', binding['channel']['model'],
                                                exc, source=bound,
                                                target=target and target['account_id'])
                        raise
                    # Preparation is not a move. Record success only on dispatch.
                    return dict(turn=turn, user_count=len(users), channel=target, route=route['name'],
                                task_id=secrets.token_hex(12), access_epoch=epoch, model_group='retained', requested_group=None,
                                decision='订阅额度已耗尽，自动切换账号并沿用原模型',
                                decision_id=judgment['id'] if judgment else None,
                                auto_move={'source': digest(json.dumps(binding, sort_keys=True)),
                                           'group': scope}), sid
            finally:
                db.close()
            if selected is None:
                raise CollectorError(error)
            # One opaque ID per new routing choice, independent of prompt content
            # and of control tokens. Tools and retries reuse the persisted choice.
            actual_group = 'regular' if group == 'regular' and selected['id'] in route['regular'] else 'primary'
            binding = {'turn': turn, 'user_count': len(users), 'channel': selected, 'decision': why, 'route': route['name'],
                       'decision_id': judgment['id'] if judgment else None, 'task_id': secrets.token_hex(12),
                       'access_epoch': epoch, 'requested_group': None if manual else group,
                       'model_group': 'retained' if manual else actual_group}
            if automatic_account:
                binding['automatic_account'] = True
            if bound is None and config['accounts'][selected['account_id']]['agent'] == 'openai_api':
                # A provisional API choice cannot pin the chat before dispatch.
                binding['paid_group'] = group
            else:
                if bound is None:
                    binding['account_policy'] = ('自动路由，优先选择更早重置的订阅'
                                                 if route.get('account_strategy') == 'earliest_reset'
                                                 else '自动路由，按方案顺序选择可用订阅')
                if not preselect:
                    self.store_binding(key, route, sid, binding, legacy_account)
            return binding, sid

    @staticmethod
    def write_binding(conn, route, sid, binding, legacy_account):
        if legacy_account:
            conn.execute('''INSERT INTO legacy_bindings VALUES (?,?,?,?) ON CONFLICT(session)
                            DO UPDATE SET route=excluded.route, binding=excluded.binding''',
                         (sid, legacy_account, route['id'], json.dumps(binding)))
        else:
            conn.execute('INSERT OR REPLACE INTO session_bindings VALUES (?,?,?)',
                         (sid, digest(json.dumps(route, sort_keys=True)), json.dumps(binding)))

    def store_binding(self, key, route, sid, binding, legacy_account):
        with self.selection_lock:
            if key[0] == self.grant:
                with self.receipts() as conn:
                    self.write_binding(conn, route, sid, binding, legacy_account)
                if len(self.bindings) >= 1024:
                    self.bindings.pop(next(iter(self.bindings)))
                self.bindings[key] = binding

    def approval_binding(self, body, headers, account_id):
        """Native approval keeps its exact hidden model and signed-in account."""
        account = profiles.load()['accounts'].get(account_id)
        model = 'codex-auto-review'
        if not account or account['agent'] != 'codex' or body.get('model') != model:
            raise CollectorError('原生审批账号或模型不匹配')
        if model not in account.get('model_inventory', {}).get('upstream', []):
            raise CollectorError('原账号未提供原生审批模型，请同步模型目录')
        session = headers.get('session_id') or headers.get('thread-id') or headers.get('x-codex-session-id') or body.get('prompt_cache_key')
        if not isinstance(session, str) or not 0 < len(session) <= 512:
            raise CollectorError('原生审批缺少会话标识')
        return {'channel': {'account_id': account_id, 'model': model},
                'route': 'Codex native approval', 'decision': '原账号原模型审批'}, digest('approval:' + session)[:16]

    def validate_binding(self, channel, *, allow_refresh=True, deadline=None):
        config = profiles.load()
        current = next((c for c in config['channels'] if c['id'] == channel['id']), None)
        if (current is None or current.get('available') is False or
                dict(current, available=current.get('available', True)) !=
                dict(channel, available=channel.get('available', True))):
            raise CollectorError("路由模型配置已变化，请新建会话")
        account = config['accounts'][channel['account_id']]
        if account['agent'] == 'openai_api':
            if account.get('paid_enabled') is not True:
                raise CollectorError('此 API 账号未启用付费调用')
            self.adapter(account, initialize=False, deadline=deadline).ensure(deadline=deadline)
            return
        pool = config['pools'][channel['pool_id']]
        db = Database(self.db_path)
        try:
            result = pools.evaluate(db, pool, channel['model'])
            if result['state'] == 'unknown' and allow_refresh:
                self.refresh(channel['account_id'], deadline=deadline)
                result = pools.evaluate(db, pool, channel['model'])
            if result['state'] != 'ready':
                raise switch_history.SwitchError('quota', '会话绑定账号的额度不可用，请同步额度或新建会话')
        finally:
            db.close()

    def close(self):
        self.models_stop.set()
        if self.models_thread:
            # Do not release the process/file lock while a worker can still mutate
            # config or construct an adapter. Each transport has its own timeout.
            self.models_thread.join()
        # Desktop opt-in alone permits recovery of the active route after a restart.
        # Explicit disable/edit/audit failure still removes the persistent grant.
        if (self.root / 'desktop-route.json').exists():
            self.active = self.grant = None
            self.bindings.clear()
        else:
            self.disable()
        for process, _ in self.logins.values():
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for adapter in self.adapters.values():
            adapter.close()
        self.service_lock.close()


ENTRY_SCRIPT = '''#!/usr/bin/env python3
import json, os, pathlib, sys, urllib.request
root = pathlib.Path(__file__).resolve().parent
try:
    entry = json.loads((root / 'entry.json').read_text())
except (OSError, ValueError):
    sys.exit('qpool 入口未启用，请在控制台选择路由并启用。')
if not entry.get('codex'):
    sys.exit('未找到 Codex CLI，请安装后重新启用。')
env = dict(os.environ, QPOOL_ACCESS_TOKEN=entry['token'])
if entry.get('home'):
    env['CODEX_HOME'] = entry['home']
provider = {'name':'qpool', 'base_url':'http://127.0.0.1:%s/v1' % entry['port'],
            'wire_api':'responses', 'requires_openai_auth':False, 'supports_websockets':False,
            'env_key':'QPOOL_ACCESS_TOKEN', 'request_max_retries':0, 'stream_max_retries':0}
# JSON strings are also TOML strings; inline table syntax differs for separators.
value = '{' + ','.join(k + '=' + json.dumps(v) for k,v in provider.items()) + ',http_headers={"X-Qpool-Entry"="cli"}}'
args = [entry['codex'], '--no-daemon', '-c', 'model_provider="qpool"', '-c', 'model_providers.qpool='+value,
        '-c', 'model="qpool-auto"', '-c', 'model_reasoning_effort="medium"',
        '-c', 'model_catalog_json='+json.dumps(str(root / 'catalog.json'))]
# Options stay on the native CLI; no shell interpolation or prompt reconstruction.
os.execve(entry['codex'], args + sys.argv[1:], env)
'''
