"""Streaming Responses bridge for the native Codex entry (loopback + bearer)."""
from contextlib import ExitStack, contextmanager
import hmac
import json
import secrets
import sqlite3
import threading
import time
import io
import zstandard

from . import candidates, profiles, openai_account, desktop, chat_routing, switch_history
from .collectors.base import CollectorError


class AccountBusy(Exception):
    pass


@contextmanager
def ready_adapter(native, account, model):
    # A slow stream may have three other chats waiting. None of those
    # waiters owns a global execution slot, or can occupy the entire backlog.
    with native.selection_lock:
        aid = account['id']
        if aid not in native.account_limits:
            native.account_limits[aid] = threading.BoundedSemaphore(4)
        limit = native.account_limits[aid]
    if not limit.acquire(blocking=False):
        raise AccountBusy('此账号排队已满，请稍后重试')
    try:
        adapter = native.adapter(account, initialize=False)
        deadline = time.monotonic() + native.account_wait_seconds
        for attempt in range(2):
            if not adapter.lock.acquire(timeout=max(0, deadline - time.monotonic())):
                raise AccountBusy('等待账号空闲超时，请稍后重试')
            try:
                adapter.ensure()
                if model in adapter.models:
                    yield adapter
                    return
            finally:
                adapter.lock.release()
            if attempt or not hasattr(adapter, 'refresh_models'):
                raise CollectorError('所选模型已不在账号适配器目录中，请调整路由')
            # Catalog refresh may use the network. Do not hold the account lock.
            adapter.refresh_models(deadline=deadline)
    finally:
        limit.release()


def _shared_entry(session, body, headers, legacy, grant):
    """Old desktop providers can share /v1 and its bearer with the CLI."""
    from .desktop_switch import turn_metadata
    try:
        _, _, _, compact = turn_metadata(session, body, headers, False)
    except (CollectorError, RecursionError):
        return None  # Unclear metadata must not change the forwarding decision.
    if compact:
        return None
    # The marker describes the entry point. It never authorizes the request.
    if (not legacy and headers.get('X-Qpool-Entry') == 'cli'
            and hmac.compare_digest(headers.get('Authorization', '').encode(), ('Bearer ' + grant).encode())):
        return 'cli'
    return 'legacy'


def handle(handler, path, *, switch_body=None, switch_model=None, switch_turn=None, switch_compact=False,
           switch_legacy_account=None, switch_plan=None):
    native = handler.server.console.native
    authorization = handler.headers.get('Authorization', '')
    grant = native.grant
    switch_identity = None
    if switch_body is not None:
        from .desktop_switch import identity
        switch_identity = identity(native, handler.headers)
    legacy = path.startswith('/legacy/v1/')
    legacy_account = desktop.legacy_account(native, handler.headers) if legacy and handler.allowed(False) else None
    if legacy:
        path = path.removeprefix('/legacy')
    if (not handler.allowed(False) or not native.grant or
            not (bool(legacy_account) if legacy else
                 (switch_identity or hmac.compare_digest(authorization.encode(), ('Bearer ' + native.grant).encode()) or
                  desktop.authorized(native, handler.headers)))):
        handler.respond(401, {'error': {'message': 'qpool 入口未授权或已停用', 'type': 'authentication_error'}})
        return
    if path not in ('/v1/responses', '/v1/responses/compact'):
        handler.respond(404, {'error': {'message': '仅支持 Codex Responses 请求'}})
        return

    def reject_busy(message):
        # Only a validated, prepared desktop turn already has a known move.
        if switch_plan and switch_plan.get('start'):
            planned = switch_plan['binding']
            kind = switch_history.planned_move(planned)
            if kind:
                target = planned['channel']
                switch_history.rejected(native, switch_plan['session'], kind, target['model'], 'busy',
                                        target=target['account_id'])
        handler.respond(429, {'error': {'message': message}})

    # Reject already saturated traffic before any billable model decision.
    # Reacquire for execution only once the chosen account is ready.
    if not native.slots.acquire(blocking=False):
        return reject_busy('qpool 当前已有 4 个请求运行，请稍后重试')
    native.slots.release()
    if not native.admission.acquire(blocking=False):
        return reject_busy('qpool 请求排队已满，请稍后重试')
    resources = ExitStack()
    resources.callback(native.admission.release)
    upstream = None
    receipt = None
    switching = None
    started = time.time()
    committed = False
    outcome = 'failed'
    error = '请求未完成'
    usage = {}
    actual_model = None
    try:
        if switch_body is None:
            size = int(handler.headers.get('Content-Length', '0'))
            if not 0 < size <= 8 * 1024 * 1024 or handler.headers.get('Transfer-Encoding'):
                raise CollectorError('请求过大或缺少有效 Content-Length')
            raw = handler.rfile.read(size)
            encoding = handler.headers.get('Content-Encoding', 'identity').lower()
            if encoding == 'zstd':
                try:
                    with zstandard.ZstdDecompressor(max_window_size=8 * 1024 * 1024).stream_reader(io.BytesIO(raw)) as reader:
                        raw = reader.read(8 * 1024 * 1024 + 1)
                    if len(raw) > 8 * 1024 * 1024:
                        raise CollectorError('解压后的请求超过大小限制')
                except zstandard.ZstdError as exc:
                    raise CollectorError('请求压缩数据无效：' + str(exc)) from None
            elif encoding != 'identity':
                raise CollectorError('请求使用了不支持的压缩格式')
            body = json.loads(raw)
        else:
            body = switch_body
        if not isinstance(body, dict):
            raise CollectorError('请求必须是对象')
        approval = body.get('model') == 'codex-auto-review' and not path.endswith('/compact')
        if not approval:
            raw_session = handler.headers.get('session_id') or handler.headers.get('thread-id') or handler.headers.get('x-codex-session-id') or body.get('prompt_cache_key')
            if not isinstance(raw_session, str) or not 0 < len(raw_session) <= 512:
                raise CollectorError('请求缺少 Codex 会话标识')
            from .native import digest
            resources.enter_context(native.turn_lock(('request', digest(raw_session)[:16])))
        approval_account = desktop.legacy_account(native, handler.headers) if approval else None
        # Compaction may omit model and reuse an already validated session binding.
        if not approval and not legacy and body.get('model') != 'qpool-auto' and not (path.endswith('/compact') and 'model' not in body):
            raise CollectorError('当前 qpool 会话请选择 qpool auto；原模型请在 OpenAI 会话中使用')
        if switch_plan is not None:
            from . import control
            binding, session = switch_plan['binding'], digest(raw_session)[:16]
        elif approval:
            binding, session = native.approval_binding(body, handler.headers, approval_account)
        else:
            selection = {'legacy_account': legacy_account} if legacy else {}
            if switch_body is not None:
                selection['protocol_turn'] = switch_turn
                selection['legacy_account'] = switch_legacy_account
            binding, session = native.select(body, handler.headers, path.endswith('/compact') or switch_compact,
                                             defer_migration=True, **selection)
        channel = binding['channel']
        switching = switch_history.planned_move(binding)
        if switch_plan is not None:
            control.validate_plan_route(native, switch_plan['grant'], switch_plan['route'],
                                        pinned=switch_plan['route_pinned'])
        if switch_body is not None:
            from .desktop_switch import validate_target
            validate_target(native, body, switch_model, channel['model'])
        account = profiles.load()['accounts'].get(channel['account_id'])
        if not account:
            raise CollectorError('路由绑定的账号已移除，请新建会话')
        adapter = resources.enter_context(ready_adapter(native, account, channel['model']))
        if not native.slots.acquire(blocking=False):
            raise AccountBusy('qpool 当前已有 4 个请求运行，请稍后重试')
        resources.callback(native.slots.release)
        if not native.grant or native.grant != grant or not ((desktop.legacy_account(native, handler.headers) == legacy_account) if legacy else (
                (switch_identity and identity(native, handler.headers) == switch_identity) or
                hmac.compare_digest(authorization.encode(), ('Bearer ' + native.grant).encode()) or
                desktop.authorized(native, handler.headers))):
            raise CollectorError('入口已停用或更新，请重新打开 Codex')
        if approval:
            if desktop.legacy_account(native, handler.headers) != approval_account:
                raise CollectorError('原生审批账号已变化')
            native.approval_binding(body, handler.headers, approval_account)
        else:
            native.validate_binding(channel)
        body['model'] = channel['model']
        # All local checks (including quota after waiting for the adapter)
        # precede the durable dispatch boundary. Never undo an upstream attempt.
        automatic = binding.pop('auto_move', None)
        move = binding.pop('move_created', automatic)
        start = switch_plan and switch_plan['start']
        paid_group = binding.pop('paid_group', None)
        # A first compaction can already have pinned the preselected API.
        first_paid = account['agent'] == 'openai_api' and (
            switch_plan['first_binding'] if switch_plan else paid_group is not None)
        publish = first_paid or move is not None or start is not None or bool(switch_plan and switch_plan['bind_first_compact'])
        if publish:
            route = native.active
            if not route or native.grant != grant:
                raise CollectorError('入口已停用或更新，请重新打开 Codex')
            if move is not None:
                native.migration_channel(profiles.load(), route, channel['account_id'], channel['model'])
            key = (grant, route['id'], session)
        request_id = secrets.token_hex(12)
        with native.receipts() as conn:
            if first_paid:
                # Wait for the receipt writer before taking the final quota snapshot.
                # A declined fallback must leave both the plan and chat unbound.
                conn.execute('BEGIN IMMEDIATE')
                paid_reason = candidates.check_paid_fallback(profiles.load(), native.db_path, route, paid_group, channel)
                if native.grant != grant or native.active != route:
                    raise CollectorError('入口已停用或更新，未转入付费 API')
            if move is not None:
                if automatic:
                    conn.execute('BEGIN IMMEDIATE')
                    native.commit_failover(conn, session, route, binding, automatic,
                                           switch_legacy_account or legacy_account)
                    if native.grant != grant:
                        raise CollectorError('入口已变化，未自动切换')
                else:
                    native.commit_migration(conn, session, binding, move)
            elif publish:
                native.write_binding(conn, switch_plan['route'] if switch_plan else route,
                                     session, binding, switch_legacy_account or legacy_account)
            if switch_turn and (move is not None or (native.active or {}).get('auto_failover') is True):
                conn.execute('INSERT OR REPLACE INTO desktop_turns VALUES (?,?,?,?,?)',
                             (session, switch_turn, 'qpool', switch_model, digest(switch_identity)))
            if start:
                control.start_plan(conn, session, switch_identity, *start)
            if account['agent'] == 'openai_api':
                policy = paid_reason if first_paid else '沿用会话已绑定的付费 API'
            elif automatic:
                policy = '额度耗尽，已自动切换订阅并沿用原模型'
            else:
                policy = native.account_policy(conn, session, binding, approval=approval,
                                               legacy=bool(legacy_account or switch_legacy_account), migrated=move is not None)
            # Only the first dispatch counts as a task. Link later requests to
            # its receipt in the same statement, even after a restart or midnight.
            task = None if path.endswith('/compact') or switch_compact else binding.get('task_id')
            kind = chat_routing.input_kind(body.get('input'))
            conn.execute('''INSERT INTO requests
                (id,session,route,account,model,decision,status,started,decision_id,account_id,account_policy,
                 account_agent,model_group,requested_group,task_id,followup_of,followup_kind)
                SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?,
                       CASE WHEN first.id IS NULL THEN t.task END, first.id,
                       CASE WHEN first.id IS NOT NULL THEN ? END
                FROM (SELECT ? AS task) t LEFT JOIN requests first ON first.task_id=t.task''',
                (request_id, session, binding['route'], account.get('label', account['id']), channel['model'],
                 binding['decision'], 'running', started, binding.get('decision_id'), channel['account_id'], policy,
                 account['agent'], binding.get('model_group'), binding.get('requested_group'),
                 'retry' if kind == 'user' else kind, task))
            if switching:
                switch_history.committed(conn, session, switching, channel, request_id)
        receipt = request_id
        # A running older web server may load this handler after an in-place
        # upgrade. Missing tracking metadata must never block forwarding.
        access = getattr(handler, 'access', None)
        if (access is not None and binding.get('access_epoch') == access.epoch
                and not approval and kind == 'user' and not path.endswith('/compact') and not switch_compact):
            if switch_body is not None:
                access.record('desktop', started, receipt)
            else:
                entry = _shared_entry(session, body, handler.headers, legacy, grant)
                if entry:
                    access.record(entry, started, receipt)
        if publish:
            native.bindings.pop(key, None)
        # Never forward the client's native OAuth credentials or arbitrary headers.
        headers = {'Authorization': 'Bearer ' + adapter.key, 'Content-Type': 'application/json',
                   'Accept': 'text/event-stream', 'Accept-Encoding': 'identity'}
        for name in ('session_id', 'thread-id', 'x-codex-session-id', 'originator', 'version', 'user-agent'):
            value = handler.headers.get(name)
            if value:
                headers[name] = value
        upstream = openai_account.connection(adapter, 180)
        # Once sending begins, a transport error cannot tell us whether the
        # provider finished. Only an explicit result can settle this attempt.
        outcome = 'interrupted'
        upstream.request('POST', path, body=json.dumps(body).encode(), headers=headers)
        response = upstream.getresponse()
        if response.status != 200:
            outcome = 'failed'
            error = f'上游返回 HTTP {response.status}；请检查账号登录、额度和模型权限'
            handler.respond(response.status if 400 <= response.status < 600 else 502,
                            {'error': {'message': error, 'type': 'upstream_error'}})
            return
        content_type = response.getheader('Content-Type', '')
        if 'text/event-stream' in content_type:
            handler.send_response(200)
            handler.send_header('Content-Type', 'text/event-stream')
            handler.send_header('Cache-Control', 'no-store')
            handler.send_header('Connection', 'close')
            handler.send_header('X-Qpool-Request-Id', receipt)
            handler.end_headers()
            handler.close_connection = True
            committed = True
            error = '响应流结束前未确认生成结果，请先核对输出'
            count = 0
            while True:
                line = response.readline(2 * 1024 * 1024 + 1)
                if not line:
                    break
                count += len(line)
                if len(line) > 2 * 1024 * 1024 or count > 32 * 1024 * 1024:
                    raise CollectorError('上游响应超过本地大小限制')
                if line.startswith(b'data:'):
                    try:
                        event = json.loads(line[5:])
                        if event.get('type') == 'response.completed':
                            result = event.get('response', {})
                            usage = result.get('usage') if isinstance(result.get('usage'), dict) else {}
                            actual_model = result.get('model')
                            outcome, error = 'completed', None
                        elif event.get('type') in ('response.failed', 'error', 'response.incomplete'):
                            outcome, error = 'failed', '上游生成未完成，qpool 未自动重发本次请求'
                    except (ValueError, TypeError, AttributeError):
                        pass
                handler.wfile.write(line)
                handler.wfile.flush()
        else:
            raw = response.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise CollectorError('上游响应超过本地大小限制')
            result = json.loads(raw)
            usage = result.get('usage') if isinstance(result.get('usage'), dict) else {}
            actual_model = result.get('model')
            outcome = 'completed' if path.endswith('/compact') or result.get('status') == 'completed' else 'failed'
            error = None if outcome == 'completed' else '上游未返回完成状态'
            handler.respond(200, raw, 'application/json')
            committed = True
    except AccountBusy as exc:
        if switching:
            switch_history.rejected(native, session, switching, channel['model'], 'busy', target=channel['account_id'])
        handler.respond(429, {'error': {'message': str(exc)}})
    except (BrokenPipeError, ConnectionResetError):
        outcome, error = 'interrupted', '客户端连接中断；未自动重放'
    except Exception as exc:
        if switching and not receipt:
            switch_history.rejected(native, session, switching, channel['model'], exc, target=channel['account_id'])
        error = str(exc) if isinstance(exc, CollectorError) else '请求失败或超时，请检查本地适配器和账号连接'
        if not committed:
            handler.respond(502, {'error': {'message': error, 'type': 'qpool_error'}})
    finally:
        try:
            if upstream:
                upstream.close()
            if receipt:
                with native.receipts() as conn:
                    conn.execute('''UPDATE requests SET status=?,duration=?,input_tokens=?,output_tokens=?,error=?,actual_model=?
                                    WHERE id=?''', (outcome, time.time() - started,
                                   usage.get('input_tokens') if type(usage.get('input_tokens')) is int else None,
                                   usage.get('output_tokens') if type(usage.get('output_tokens')) is int else None,
                                   error, actual_model if isinstance(actual_model, str) else None, receipt))
        except sqlite3.Error:
            native.audit_error = '请求记录写入失败，入口已停用；请检查磁盘与权限后重启服务'
            native.disable()
        finally:
            resources.close()
