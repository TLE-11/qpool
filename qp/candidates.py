"""Native channel selection shared by live routing and read-only previews."""
from contextlib import closing
from functools import partial
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from . import ledger, pools
from .collectors.base import CollectorError


def _quota(db, pool, model, refresh, refreshed, evaluate):
    aid = pool['account_id']
    verdict = evaluate(db, pool, model)
    if verdict['state'] == 'unknown' and refresh is not None and aid not in refreshed:
        refreshed.add(aid)
        try:
            refresh(aid)
        except CollectorError:
            return 'unknown', '刷新失败，订阅额度待确认', None
        verdict = evaluate(db, pool, model)
    if verdict['state'] == 'ready':
        return 'available', '订阅额度可用', verdict.get('next_reset')
    if verdict['state'] == 'unknown':
        return 'unknown', '订阅额度缺失或已过期，请同步额度', None
    reasons = verdict.get('why', '').split('; ')
    for key, name in [('five_hour', '5 小时'), ('seven_day', '每周')]:
        if key + ': depleted' in reasons:
            return 'blocked', name + '额度已耗尽', None
    return 'blocked', '订阅额度已耗尽或失效', None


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
            state, reset = 'blocked', None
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
                state, reason, reset = _quota(db, pool, channel['model'], refresh, refreshed, evaluate)
                # Only a subscription can win before all other accounts are checked.
                if live and not dynamic and state == 'available':
                    return channel, '', []
                if state == 'unknown':
                    unknown = True
            rows.append((channel, dict(account_id=aid, model=channel['model'], state=state,
                                       reason=reason, resets_at=reset)))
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


def failover_target(config, db, route, previous, group, *, refresh=None, snapshot_time=None):
    """Keep the original model. Only exhausted subscriptions may transfer history."""
    if isinstance(db, sqlite3.Connection):
        db = SimpleNamespace(conn=db)
    if route.get('auto_failover') is not True:
        return None
    source = previous['account_id']
    primary = primary_accounts(config, route)
    by_id = {c['id']: c for c in config['channels']}
    ordered = route['primary'] + route['regular']
    if (source not in primary or previous['id'] not in ordered or by_id.get(previous['id']) != previous
            or not previous.get('available', True) or config['accounts'][source]['agent'] != 'codex'):
        return None
    # A model-specific limit must not mask a usable fallback on this account.
    ids = {previous['id']}
    if group != 'manual':
        ids.update(route['primary'])
        if group == 'regular':
            ids.update(route['regular'])
    now = snapshot_time or ledger.now_utc()
    for cid in ids:
        c = by_id.get(cid)
        if not c or c['account_id'] != source or not c.get('available', True):
            continue
        pool = config['pools'][c['pool_id']]
        if (pool['kind'] != 'subscription' or not pools.evaluate(
                db, pool, c['model'], now=now).get('confirmed_depletion')):
            return None

    # Keep the route's subscription order and reset policy, excluding even
    # explicitly paid API channels. Only models selected in this route qualify.
    targets = []
    for cid in ordered:
        c = by_id.get(cid)
        if c and c['model'] == previous['model'] and c['account_id'] != source:
            aid = c['account_id']
            if (aid in primary and config['accounts'][aid]['agent'] == 'codex'
                    and config['pools'][c['pool_id']]['kind'] == 'subscription'):
                targets.append(cid)
    eligible = dict(route, primary=targets, regular=[], allow_api=False)
    selected, _, _ = choose(config, db, eligible, 'primary', live=True, refresh=refresh,
                            snapshot_time=snapshot_time)
    if not selected:
        raise CollectorError('当前订阅额度已耗尽，其他订阅没有可用的同款模型，请同步额度或等待重置')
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
