"""Local, on-demand routing statistics. Never infer past choices from today's routes."""
from contextlib import closing
from datetime import datetime, timedelta
import json
import sqlite3
import time

from . import pools

PAGE_SIZE = 20


def _executions(conn, start, end):
    # Only the first execution of a routed turn carries task_id. Unattributed
    # legacy requests still count toward observed workload and reported usage.
    rows = conn.execute("""
        SELECT account_id, MAX(account) AS account, COUNT(*) AS requests,
               COUNT(task_id) AS tasks,
               COUNT(CASE WHEN model_group='regular' THEN task_id END) AS regular,
               COUNT(CASE WHEN model_group='primary' THEN task_id END) AS "primary",
               COUNT(CASE WHEN model_group='retained' THEN task_id END) AS retained,
               COUNT(CASE WHEN requested_group='regular' AND model_group='primary' THEN task_id END) AS promoted,
               COUNT(CASE WHEN status='completed' THEN 1 END) AS completed,
               COUNT(CASE WHEN account_agent='openai_api' THEN 1 END) AS api_requests,
               COUNT(CASE WHEN account_agent IS NULL THEN 1 END) AS legacy,
               COUNT(CASE WHEN entry_mode='native' THEN 1 END) AS native,
               COUNT(CASE WHEN input_tokens >= 0 AND output_tokens >= 0 THEN 1 END) AS reported,
               SUM(CASE WHEN input_tokens >= 0 AND output_tokens >= 0 THEN input_tokens + output_tokens END) AS tokens
        FROM requests WHERE started >= ? AND started < ?
        GROUP BY account_id ORDER BY tasks DESC, requests DESC, account_id
    """, (start, end))
    accounts = [dict(row) for row in rows]
    totals = {key: sum(a[key] or 0 for a in accounts)
              for key in ('requests', 'tasks', 'regular', 'primary', 'retained', 'promoted', 'completed',
                          'api_requests', 'legacy', 'native', 'reported', 'tokens')}
    if not totals['reported']:
        totals['tokens'] = None
    return totals, accounts


def _decisions(conn, start, end):
    # Query each decision once, even if a turn has multiple tool calls or a
    # prepared plan never dispatched. Console tests are explicitly excluded.
    result = dict(count=0, fallback=0, timed=0, duration_ms=0, reported=0,
                  input_tokens=0, output_tokens=0, api_selected=0, identified=0)
    for row in conn.execute("""SELECT detail FROM decisions
                               WHERE scope='route' AND created >= ? AND created < ?""", (start, end)):
        item = json.loads(row['detail'])
        result['count'] += 1
        result['fallback'] += item.get('fallback') is True
        result['identified'] += bool(item.get('account_agent'))
        result['api_selected'] += item.get('account_agent') == 'openai_api'
        elapsed = item.get('duration_ms')
        if type(elapsed) is int and elapsed >= 0:
            result['timed'] += 1
            result['duration_ms'] += elapsed
        incoming, outgoing = item.get('input_tokens'), item.get('output_tokens')
        if all(type(n) is int and n >= 0 for n in (incoming, outgoing)):
            result['reported'] += 1
            result['input_tokens'] += incoming
            result['output_tokens'] += outgoing
    if not result['reported']:
        result['input_tokens'] = result['output_tokens'] = None
    if not result['timed']:
        result['duration_ms'] = None
    return result


def _paid(conn, start, end, before):
    params = [start, end]
    cursor = ''
    if before is not None:
        row = conn.execute("SELECT started FROM requests WHERE id=? AND account_agent='openai_api'",
                           (before,)).fetchone()
        if not row:
            raise ValueError('找不到上一页的请求，请刷新看板')
        cursor = ' AND (started, id) < (?, ?)'
        params.extend((row['started'], before))
    rows = conn.execute("""SELECT id, session, started, account_id, account, account_policy,
                                  route, model, actual_model, decision, status, input_tokens, output_tokens
                           FROM requests WHERE account_agent='openai_api' AND started >= ? AND started < ?"""
                        + cursor + ' ORDER BY started DESC, id DESC LIMIT ?', (*params, PAGE_SIZE + 1))
    page = [dict(row) for row in rows]
    return {'paid': page[:PAGE_SIZE], 'next_paid': page[PAGE_SIZE - 1]['id'] if len(page) > PAGE_SIZE else None}


def report(native, days, before=None):
    if type(days) is not int or days not in (1, 7, 30):
        raise ValueError('请选择今天、近 7 天或近 30 天')
    end = time.time()
    # Use local calendar dates rather than subtracting 24 hours across DST.
    today = datetime.fromtimestamp(end).date()
    start = datetime.combine(today - timedelta(days=days - 1), datetime.min.time()).timestamp()
    with native.receipts() as conn:
        conn.execute('BEGIN')
        result = _paid(conn, start, end, before)
        if before is not None:
            return result
        totals, accounts = _executions(conn, start, end)
        decisions = _decisions(conn, start, end)
    resets = []
    if native.db_path.is_file():
        with closing(sqlite3.connect(native.db_path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            resets = pools.reset_summary(conn, start, end)
    return dict(result, start=start, end=end, totals=totals, accounts=accounts, decisions=decisions, resets=resets)
