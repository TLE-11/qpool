"""Desktop chat settings. The Codex login and approval identity never move."""
from contextlib import closing
import json
import sqlite3
from pathlib import Path
import re

from . import candidates, desktop, profiles, switch_history
from .collectors.base import CollectorError


def input_kind(items):
    # Desktop may append catalog or runtime metadata after a tool result.
    if isinstance(items, list):
        tail = next((i for i in reversed(items) if isinstance(i, dict)
                     and i.get('role') not in ('developer', 'system')), {})
        if tail.get('type') in ('function_call_output', 'custom_tool_call_output',
                                'computer_call_output', 'tool_search_output') or tail.get('role') == 'tool':
            return 'tool'
        if tail.get('role') == 'user' and tail.get('type') in (None, 'message'):
            return 'user'
    return 'continuation'


def session_id(data):
    sid = data.get('session')
    if not isinstance(sid, str) or not re.fullmatch('[0-9a-f]{16}', sid):
        raise CollectorError('请选择已接入的聊天')
    return sid


def check_owner(native, db, sid):
    from .native import digest, read_login
    state = desktop.read_state(native.root)
    if not state or not state.get('hot_switch') or not desktop.status(native)['connected']:
        raise CollectorError('请先接入常驻桌面入口')
    login = read_login(Path(state['config_path']).parent / 'auth.json')
    pin = db.execute('SELECT subject FROM desktop_turns WHERE session=?', (sid,)).fetchone()
    if not pin or pin['subject'] != digest(login['account_id']):
        raise CollectorError('未找到当前登录对应的桌面聊天')


def set_mode(native, data):
    sid, mode = session_id(data), data.get('mode')
    if mode not in ('default', 'native', 'qpool'):
        raise CollectorError('请选择跟随默认、原生或 qpool')
    if mode == 'qpool' and (not native.active or not native.grant):
        raise CollectorError('请先启用 qpool 路由')
    with native.receipts() as db:
        check_owner(native, db, sid)
        if mode == 'default':
            db.execute('DELETE FROM chat_modes WHERE session=?', (sid,))
        else:
            db.execute('INSERT OR REPLACE INTO chat_modes VALUES (?,?)', (sid, mode))
    return {'session': sid, 'mode': mode}


def effective_mode(db, sid, state):
    row = db.execute('SELECT mode FROM chat_modes WHERE session=?', (sid,)).fetchone()
    return row['mode'] if row else state['switch_mode']


def preview_failover(native, data):
    """Look up only the selected chat. No credentials, live polling or binding changes."""
    from .native import digest
    sid = session_id(data)

    def unavailable(message):
        return {'message': message, 'options': [], 'history': history}

    route = native.active
    uri = Path(native.receipt_path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN')
        row = conn.execute("""
            SELECT d.subject, m.mode, l.route AS legacy_route, s.route,
                   COALESCE(l.binding, s.binding) AS binding, p.state
            FROM (SELECT ? AS session) c LEFT JOIN desktop_turns d USING(session)
            LEFT JOIN chat_modes m USING(session) LEFT JOIN legacy_bindings l USING(session)
            LEFT JOIN session_bindings s USING(session) LEFT JOIN legacy_migrations p USING(session)
            WHERE d.session IS NOT NULL OR l.session IS NOT NULL""", (sid,)).fetchone()
        if not row:
            raise CollectorError('找不到可管理的聊天，请刷新列表')
        history = switch_history.recent(conn, sid)
    binding = json.loads(row['binding'] or '{}')
    previous = binding.get('channel') or {}
    current = {k: previous.get(k) for k in ('account_id', 'model')}
    if any(current[k] != data.get(k) for k in current):
        return dict(unavailable('执行账号或模型已变更，请刷新聊天列表后重试。'), current=current)
    if not route or not native.grant:
        return unavailable('没有启用中的 qpool 方案。')
    if route.get('auto_failover') is not True:
        return unavailable('当前方案未开启自动切换订阅。')
    if not row['binding']:
        return unavailable('此聊天尚未绑定 qpool 执行账号。')
    if row['state'] == 'pending':
        return unavailable('已有手动切换安排，自动切换暂不生效。')
    if row['subject']:
        state = desktop.read_state(native.root) or {}
        if (row['mode'] or state.get('switch_mode')) != 'qpool':
            return unavailable('当前聊天未使用 qpool 路由，自动切换暂不生效。')
    revision = digest(json.dumps(route, sort_keys=True))
    if row['legacy_route'] != route['id'] and row['route'] != revision:
        return unavailable('聊天绑定的方案与当前方案不同，请检查原方案。')
    if type(binding.get('user_count')) is not int:
        return unavailable('旧绑定缺少轮次信息，无法确认自动切换条件。')
    config = profiles.load()
    if config['accounts'].get(previous['account_id'], {}).get('agent') == 'openai_api':
        return unavailable('此聊天已绑定付费 API，不能自动切换订阅。')
    with closing(sqlite3.connect(native.db_path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        return dict(candidates.preview_failover(config, db, route, previous), history=history)


def chat_status(db, route, migrations):
    """Return current bindings separately from historical request receipts."""
    from .native import digest
    config = profiles.load()
    targets = {}
    if route:
        accounts = candidates.primary_accounts(config, route)
        for c in config['channels']:
            aid = c['account_id']
            if (aid in accounts and config['accounts'][aid]['agent'] == 'codex'
                    and c.get('type') == 'native' and c.get('available', True)):
                targets.setdefault(c['model'], set()).add(aid)
    revision = digest(json.dumps(route, sort_keys=True)) if route else None
    result = {}
    for row in db.execute("""
            WITH chats AS (SELECT session FROM desktop_turns UNION SELECT session FROM legacy_bindings)
            SELECT c.session, d.subject, m.mode, l.route AS legacy_route, s.route,
                   COALESCE(l.binding, s.binding) AS binding
            FROM chats c LEFT JOIN desktop_turns d USING(session)
            LEFT JOIN chat_modes m USING(session) LEFT JOIN legacy_bindings l USING(session)
            LEFT JOIN session_bindings s USING(session)"""):
        sid = row['session']
        binding = json.loads(row['binding'] or '{}')
        channel = binding.get('channel', {})
        account, model = channel.get('account_id'), channel.get('model')
        matching = route and (row['legacy_route'] == route['id'] or row['route'] == revision)
        migration = migrations.get(sid)
        pending = migration['target'] if migration and migration['state'] == 'pending' else None
        eligible = (matching and not pending and type(binding.get('user_count')) is int
                    and config['accounts'].get(account, {}).get('agent') == 'codex')
        result[sid] = {
            'mode': (row['mode'] or 'default') if row['subject'] else None,
            'account_id': account, 'model': model, 'pending': pending,
            'targets': sorted(targets.get(model, set()) - {account}) if eligible else []}
    return result
