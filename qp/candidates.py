"""Native channel selection shared by live routing and read-only previews."""
from contextlib import closing
from functools import partial
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from . import ledger, pools
from .switch_history import SwitchError
from .collectors.base import CollectorError


def _quota(db, pool, model, refresh, refreshed, evaluate):
    aid = pool['account_id']
    verdict = evaluate(db, pool, model)
    if verdict['state'] == 'unknown' and refresh is not None and aid not in refreshed:
        refreshed.add(aid)
        try:
            refresh(aid)
        except CollectorError:
            return 'unknown', '刷新失败，请重新同步额度', None, None
        verdict = evaluate(db, pool, model)
    if verdict['state'] == 'ready':
        return 'available', '订阅额度可用', verdict.get('next_reset'), None
    if verdict['state'] == 'unknown':
        return 'unknown', '订阅额度缺失或已过期，请同步额度', None, None
    if verdict.get('expired'):
        return 'blocked', '订阅或额度窗口已过期，请检查账号并同步额度', None, None
    labels = {'five_hour': '5 小时', 'seven_day': '每周'}
    windows = dict.fromkeys(labels.get(key, '其他窗口') for key in verdict.get('depleted_windows', ()))
    reason = '、'.join(windows) + '额度已耗尽' if windows else '订阅额度已耗尽或失效'
    if not verdict.get('confirmed_depletion'):
        reason += '，请同步额度确认'
    elif not verdict.get('recover_at'):
        reason += '，恢复时间未知'
    return 'blocked', reason, None, verdict.get('recover_at')


def primary_accounts(config, route):
    """Accounts that can serve a future primary turn without changing the binding."""
    ids = set(route['primary'])
    return {c['account_id'] for c in config['channels']
            if c['id'] in ids and c.get('type') == 'native' and c.get('available', True)}


def choose(config, db, route, group, *, bound_account=None, manual_model=None, refresh=None,
           live=False, snapshot_time=None):
    """Return (channel, error, options). Live callers may stop before listing options."""
    if isinstance(db, sqlite3.Connection):
        db = SimpleNamespace(conn=db)
    evaluate = pools.evaluate if snapshot_time is None else partial(pools.evaluate, now=snapshot_time)
    by_id = {c['id']: c for c in config['channels']}
    ids = route['primary'] if group == 'primary' else route['regular'] + route['primary']
    if manual_model is not None:
        ids = [c['id'] for c in config['channels']
               if c['account_id'] == bound_account and c['model'] == manual_model]
    eligible_accounts = primary_accounts(config, route)
    accounts = {}
    for cid in ids:
        if cid in by_id:
            channel = by_id[cid]
            accounts.setdefault(channel['account_id'], []).append(channel)

    dynamic = bound_account is None and route.get('account_strategy') == 'earliest_reset'
    refreshed, ranked = set(), []
    unknown = False
    for aid, channels in accounts.items():
        account = config['accounts'][aid]
        paid = account['agent'] == 'openai_api'
        rows = []
        for channel in channels:
            pool = config['pools'][channel['pool_id']]
            state, reset, recovery = 'blocked', None, None
            if bound_account is not None and aid != bound_account:
                reason = '会话已绑定其他账号'
            elif channel.get('type') != 'native' or not channel.get('available', True):
                reason = '该模型无法通过原生入口使用'
            elif manual_model is None and aid not in eligible_accounts:
                reason = '该账号没有可用的主力组模型'
            elif paid:
                if route.get('allow_api') is True and account.get('paid_enabled') is True:
                    state, reason = 'available', '已允许 API 计费，余额由上游确认'
                else:
                    reason = '方案或账号未允许 API 计费'
            elif pool['kind'] != 'subscription':
                reason = '此渠道不支持订阅额度'
            else:
                state, reason, reset, recovery = _quota(db, pool, channel['model'], refresh, refreshed, evaluate)
                # Only a subscription can win before all other accounts are checked.
                if live and not dynamic and state == 'available':
                    return channel, '', []
                if state == 'unknown':
                    unknown = True
            option = dict(account_id=aid, model=channel['model'], state=state, reason=reason, resets_at=reset)
            if state == 'blocked' and pool['kind'] == 'subscription':
                option['recover_at'] = recovery
            rows.append((channel, option))
        # Rank accounts by the model they would actually run. A primary fallback
        # must not outrank the account's own regular model just because it resets sooner.
        reset = next((o['resets_at'] for _, o in rows if o['state'] == 'available'), None)
        priority = ledger.parse_dt(reset).timestamp() if dynamic and reset else float('inf')
        ranked.append((paid, priority, rows))

    selected, options = None, []
    error = '没有符合路由的可用账号，请同步额度、模型或检查 API 计费许可'
    for paid, _, rows in sorted(ranked, key=lambda item: item[:2]):
        for channel, option in rows:
            if option['state'] == 'available':
                if paid and unknown:
                    error = '订阅额度尚未确认，暂不转入付费 API；请稍后重试额度同步'
                    option.update(state='blocked', reason=error)
                elif selected is None:
                    selected = channel
                    option['state'] = 'selected'
                    if not paid and bound_account is None:
                        option['reason'] = ('按最早重置时间选择' if dynamic and option['resets_at']
                                            else '按方案顺序选择')
            options.append(option)
    return selected, '' if selected else error, options


def _subscription_channels(config, route):
    """Selected native subscriptions with a primary model, in dispatch order."""
    primary = primary_accounts(config, route)
    by_id = {c['id']: c for c in config['channels']}
    selected = []
    for cid in route['primary'] + route['regular']:
        channel = by_id.get(cid)
        if not channel or channel.get('type') != 'native' or not channel.get('available', True):
            continue
        aid = channel['account_id']
        if (aid in primary and config['accounts'][aid]['agent'] == 'codex'
                and config['pools'][channel['pool_id']]['kind'] == 'subscription'):
            selected.append(channel)
    return selected


def failover_coverage(config, draft):
    """Check incomplete editor selections without validating or saving a route."""
    for group in ('primary', 'regular'):
        ids = draft.get(group)
        if not isinstance(ids, list) or any(not isinstance(cid, str) for cid in ids):
            raise CollectorError('请选择要检查的模型')
    models = {}
    for channel in _subscription_channels(config, draft):
        models.setdefault(channel['model'], {})[channel['account_id']] = None
    return {'models': [{'model': model, 'accounts': list(owners)} for model, owners in models.items()]}


def _standby_route(route, channels, previous):
    targets = [c['id'] for c in channels if c['model'] == previous['model']
               and c['account_id'] != previous['account_id']]
    return dict(route, primary=targets, regular=[], allow_api=False)


def preview_failover(config, db, route, previous):
    """Assume source exhaustion, without assuming what the next user will ask."""
    channels = _subscription_channels(config, route)
    if previous not in channels:
        return {'message': '当前绑定的订阅或模型已不在可用范围，请检查主力组和原模型。', 'options': []}
    standby = _standby_route(route, channels, previous)
    now = ledger.now_utc()
    selected, _, options = choose(config, db, standby, 'primary', snapshot_time=now)
    # Explain missing channels separately. A manual move can use a catalog
    # model even when that model was never selected for automatic failover.
    source, model = previous['account_id'], previous['model']
    listed = {o['account_id'] for o in options}
    catalog = {}
    for c in config['channels']:
        if c.get('type') == 'native' and c['model'] == model:
            catalog.setdefault(c['account_id'], []).append(c)
    active = {c['account_id'] for c in channels}
    by_id = {c['id']: c for c in config['channels']}
    members = dict.fromkeys(by_id[cid]['account_id'] for cid in route['primary'] + route['regular']
                            if cid in by_id)
    for aid in members:
        if aid == source or aid in listed or config['accounts'][aid]['agent'] != 'codex':
            continue
        if aid not in active:
            why = '该账号在主力组没有可用的订阅模型'
        elif aid not in catalog:
            why = '模型目录中没有原模型'
        elif not any(c.get('available', True) for c in catalog[aid]):
            why = '原模型已不可用，请同步模型目录'
        else:
            why = '方案中未勾选此账号的原模型'
        options.append(dict(account_id=aid, model=model, state='excluded', reason=why))
    message = '假设当前订阅额度耗尽，以下是原模型的备用顺序。' if selected else '按本地记录，暂无可接手的订阅。'
    if not options:
        message = '方案中没有其他订阅账号，请在主力组补选。'
    return dict(message=message, options=options)


def failover_target(config, db, route, previous, group, *, refresh=None, snapshot_time=None):
    """Keep the original model. Only exhausted subscriptions may transfer history."""
    if isinstance(db, sqlite3.Connection):
        db = SimpleNamespace(conn=db)
    if route.get('auto_failover') is not True:
        return None
    source = previous['account_id']
    channels = _subscription_channels(config, route)
    if previous not in channels:
        return None
    # A model-specific limit must not mask a usable fallback on this account.
    ids = {previous['id']}
    if group != 'manual':
        ids.update(route['primary'])
        if group == 'regular':
            ids.update(route['regular'])
    now = snapshot_time or ledger.now_utc()
    source_recovery = None
    for c in config['channels']:
        if c['id'] not in ids or c['account_id'] != source or not c.get('available', True):
            continue
        pool = config['pools'][c['pool_id']]
        if pool['kind'] != 'subscription':
            return None
        verdict = pools.evaluate(db, pool, c['model'], now=now)
        if not verdict.get('confirmed_depletion'):
            return None
        if c['id'] == previous['id']:
            source_recovery = verdict.get('recover_at')

    eligible = _standby_route(route, channels, previous)
    selected, _, options = choose(config, db, eligible, 'primary', live=True, refresh=refresh,
                                  snapshot_time=snapshot_time)
    if not selected:
        if not options:
            raise SwitchError('model')
        if any(o['state'] == 'unknown' for o in options):
            raise SwitchError('unknown')
        # Each account waits for its last depleted window. Only compare
        # the original model, and never guess when a reset time is missing.
        recoveries = [source_recovery, *(o.get('recover_at') for o in options)]
        if all(recoveries):
            earliest = min(map(ledger.parse_dt, recoveries))
            if earliest > (snapshot_time or ledger.now_utc()):
                local = earliest.astimezone().strftime('%Y-%m-%d %H:%M:%S')
                raise SwitchError('blocked', '当前和备用订阅的原模型额度均已耗尽。'
                                  f'预计最早 {local} 有订阅恢复额度，届时请同步确认。')
        raise SwitchError('blocked')
    return selected


def check_paid_fallback(config, db_path, route, group, channel):
    """Recheck a first paid choice against one read snapshot, without polling or rerouting."""
    if group not in ('regular', 'primary'):
        raise CollectorError('无法确认原路由模型组，未转入付费 API')
    try:
        uri = Path(db_path).resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('BEGIN')
            # BEGIN is deferred. Pin the snapshot before taking the clock reading.
            conn.execute('SELECT 1 FROM quota_pools LIMIT 1').fetchone()
            selected, error, options = choose(config, conn, route, group, snapshot_time=ledger.now_utc())
    except (sqlite3.Error, ledger.LedgerError) as exc:
        raise CollectorError('无法确认订阅额度，未转入付费 API') from exc
    if (not selected or config['accounts'][selected['account_id']]['agent'] != 'openai_api'
            or dict(selected, available=selected.get('available', True)) !=
            dict(channel, available=channel.get('available', True))):
        raise CollectorError(error or '订阅额度或路由已变化，未转入付费 API，请重新提问')
    # Reuse the final check. The route or the balances may change after dispatch.
    reasons = dict.fromkeys(o['reason'] for o in options
                            if config['accounts'][o['account_id']]['agent'] != 'openai_api')
    return '订阅不可用（' + '、'.join(reasons) + '）' if reasons else '本轮候选中只有付费 API'
