"""Desktop chat settings. The Codex login and approval identity never move."""
import json
from pathlib import Path
import re

from . import candidates, desktop, profiles
from .collectors.base import CollectorError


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
