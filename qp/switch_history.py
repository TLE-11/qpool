"""Subscription moves and rejected attempts. Never count a rejection as a request."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

from .collectors.base import CollectorError


# Only these codes are persisted for refusals. Exceptions can contain credentials
# or upstream text and must not be copied into chat history.
REFUSALS = {
    'model': ('没有符合方案的同款备用模型', '在另一主力订阅勾选原模型，并检查模型目录。'),
    'unknown': ('备用订阅的额度待确认', '同步备用账号额度，必要时重新登录。'),
    'blocked': ('同款备用订阅的额度已耗尽或失效', '检查备用订阅的额度窗口，重置后同步确认。'),
    'source': ('原账号或原模型未满足自动切换条件', '检查方案中的原模型，并同步原账号额度。'),
    'refresh': ('原账号额度刷新失败', '检查原账号登录并重新同步额度。'),
    'quota': ('发送前复查时目标额度不可用', '同步目标账号额度，再检查备用订阅。'),
    'busy': ('本地执行队列繁忙', '等待在途请求结束后再试。'),
    'changed': ('发送前方案、绑定或可用订阅已变化', '刷新聊天，核对当前绑定和待生效的手动安排。'),
    'route': ('准备后路由方案或授权已变化', '检查启用的方案，确认后重新提问。'),
    'pending': ('已有手动切换安排，自动计划失效', '核对待生效的手动安排后再提问。'),
    'cancelled': ('手动切换计划已撤销或变更', '刷新聊天，核对当前绑定和手动安排。'),
    'validation': ('未通过发送前检查', '检查账号登录、模型和额度，再重新提问。'),
}


class SwitchError(CollectorError):
    def __init__(self, code, message=None):
        self.code = code
        super().__init__(message or '。'.join(REFUSALS[code]))


def planned_move(binding):
    if binding.get('auto_move'):
        return 'auto'
    if binding.get('move_created') is not None:
        return 'manual'
    return None


def rejected(native, sid, kind, model, cause, *, source=None, target=None):
    # Selection can fail while preparing a desktop turn, before any HTTP
    # generation. Never wait for a writer or replace the original error.
    code = cause.code if isinstance(cause, SwitchError) else cause
    if not isinstance(code, str) or code not in REFUSALS:
        code = 'validation'
    try:
        uri = Path(native.receipt_path).resolve().as_uri() + '?mode=rw'
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db, db:
            db.execute("""INSERT INTO switch_events(session,at,kind,source,target,model,refusal)
                          VALUES (?,?,?,?,?,?,?)""", (sid, time.time(), kind, source, target, model, code))
    except sqlite3.Error:
        # Refusals are best effort, unlike the binding and dispatch receipt.
        return


def committed(db, sid, kind, channel, request_id):
    # Both manual and automatic moves save the real prior execution binding.
    # The legacy migration's source column may instead identify the login.
    row = db.execute('SELECT previous_binding FROM legacy_migrations WHERE session=?', (sid,)).fetchone()
    source = json.loads(row['previous_binding'])['channel']['account_id']
    db.execute("""INSERT INTO switch_events(session,at,kind,source,target,model,request_id)
                  VALUES (?,?,?,?,?,?,?)""",
               (sid, time.time(), kind, source, channel['account_id'], channel['model'], request_id))


FOLLOWUP_LIMIT = 4


def _followups(db, sid, entry):
    # Read only visible turns. Dispatch order is independent of clock skew
    # and of when each HTTP request entered the local queue.
    first = entry.pop('request_id')
    if not first:
        return
    rows = db.execute('''
        SELECT started AS at, followup_kind AS kind, status FROM requests
        WHERE followup_of=? AND session=? AND account_id=? AND model=?
        ORDER BY rowid DESC LIMIT ?''', (first, sid, entry['target'], entry['model'], FOLLOWUP_LIMIT + 1)).fetchall()
    if rows:
        entry.update(first_status=entry['status'], status=rows[0]['status'],
                     followups=[dict(r) for r in reversed(rows[:FOLLOWUP_LIMIT])],
                     more_followups=len(rows) > FOLLOWUP_LIMIT)


def recent(db, sid):
    """Keep moves visible even when tool traffic fills the global receipt list."""
    entries = []
    switches = db.execute("""
        SELECT e.at,e.kind,e.source,e.target,e.model,e.refusal,r.id,r.status
        FROM switch_events e LEFT JOIN requests r ON r.id=e.request_id AND r.session=e.session
        WHERE e.session=? ORDER BY e.at DESC,e.rowid DESC LIMIT 8""", (sid,))
    for row in switches:
        if row['refusal']:
            reason, action = REFUSALS.get(row['refusal'], REFUSALS['validation'])
            status = 'rejected'
        else:
            reason = '原订阅额度耗尽，沿用原模型。' if row['kind'] == 'auto' else '手动安排已生效。'
            status, action = row['status'] or 'interrupted', ''
        entries.append(dict(at=row['at'], kind=row['kind'], source=row['source'], target=row['target'],
                            model=row['model'], status=status, reason=reason, action=action,
                            request_id=row['id']))
    # Only the first dispatched request of a user task has a task_id. Never
    # infer a historical move from account names, current settings or prose.
    turns = db.execute("""
        SELECT r.id,r.started,r.account_id,r.model,r.status FROM requests r
        WHERE r.session=? AND r.task_id IS NOT NULL AND r.started IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM switch_events e WHERE e.request_id=r.id)
        ORDER BY r.rowid DESC LIMIT 8""", (sid,))
    for row in turns:
        entries.append(dict(at=row['started'], kind='request', source=None, target=row['account_id'],
                            model=row['model'], status=row['status'], reason='', action='', request_id=row['id']))
    # Preserve the last switch attempt even in a long chat.
    last_move = entries[0] if entries and entries[0]['kind'] != 'request' else None
    entries = sorted(entries, key=lambda e: e['at'], reverse=True)[:8]
    if last_move and last_move not in entries:
        entries[-1] = last_move
    for entry in entries:
        _followups(db, sid, entry)
        if entry['status'] == 'failed':
            entry['action'] = '本次生成失败，qpool 未自动重发。请检查登录、额度和模型权限。'
        elif entry['status'] == 'interrupted':
            entry['action'] = '请先核对本轮输出，避免重复提交。'
    return entries
