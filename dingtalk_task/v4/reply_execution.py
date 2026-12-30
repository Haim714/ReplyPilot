#!/usr/bin/env python3
"""
Phase 4 Round 4 (P0-05, P0-07..P0-09, P0-12..P0-13, P0-15, P1-04, P1-06, P1-07):
Unified Reply Execution Manager, 23-State Machine, 6 Persistent Additive Tables,
Strict Idempotency & Cross-Process Locks, Emergency Stop, Simulation Pipeline,
AI Cost Budget Guard, Crash/Restart Recovery & Desensitized Execution Timeline.

HARD INVARIANTS:
  - REAL_AUTO_SEND_ENABLED is ALWAYS False in Phase 4 Round 4.
  - SIMULATED state is NEVER recorded as real send success.
  - OUTCOME_UNKNOWN is NEVER automatically retried.
  - Additive SQLite schema only (ZERO destructive DDL, ZERO deletion of existing messages).
  - All diagnostic exports and health metrics are strictly desensitized (ZERO raw bodies/real names/API keys).
"""

import config as rp_config
import argparse
import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

V4_DIR = Path(__file__).resolve().parent
if str(V4_DIR) not in sys.path:
    sys.path.insert(0, str(V4_DIR))

import ai_context as AI
import amount_risk as AR
import config
import decision_engine as DE
import memory_engine as ME
import reply_policy as RP
import send_guard as SG
import send_simulator as SS

EXECUTION_BUILD_VERSION = RP.EXECUTION_BUILD_VERSION
REAL_AUTO_SEND_ENABLED = False

# ── P0-07: All 23 Required Execution Task States ──

TASK_STATES = {
    'DISCOVERED': '已发现消息',
    'WAITING_BATCH': '等待连续消息',
    'ELIGIBILITY_CHECK': '检查处理资格',
    'POLICY_CHECK': '检查授权策略',
    'CONTEXT_READY': '上下文准备完成',
    'GENERATING': '正在生成回复',
    'DRAFT_READY': '草稿生成完成',
    'REVIEW_REQUIRED': '等待人工审核',
    'READY_TO_EXECUTE': '已满足执行条件',
    'COUNTDOWN': '执行前倒计时',
    'REVALIDATING': '再次核实会话',
    'SIMULATED': '模拟执行完成',
    'SUBMITTING': '正在提交',
    'SUBMITTED': '已提交发送请求',
    'ECHO_CONFIRMED': '本人消息已回显',
    'DELIVERY_UNVERIFIED': '对方送达尚未确认',
    'OUTCOME_UNKNOWN': '执行结果未知',
    'CANCELLED': '已取消',
    'EXPIRED': '已过期',
    'BLOCKED': '已阻断',
    'FAILED': '执行失败',
    'MANUAL_TAKEOVER': '用户人工接管',
}

TERMINAL_STATES = frozenset({
    'SIMULATED', 'SUBMITTED', 'ECHO_CONFIRMED', 'DELIVERY_UNVERIFIED',
    'OUTCOME_UNKNOWN', 'CANCELLED', 'EXPIRED', 'BLOCKED', 'FAILED', 'MANUAL_TAKEOVER',
})
PRE_SUBMIT_CANCELLABLE_STATES = frozenset({
    'DISCOVERED', 'WAITING_BATCH', 'ELIGIBILITY_CHECK', 'POLICY_CHECK',
    'CONTEXT_READY', 'GENERATING', 'DRAFT_READY', 'REVIEW_REQUIRED',
    'READY_TO_EXECUTE', 'COUNTDOWN', 'REVALIDATING',
})
NON_RETRYABLE_STATES = frozenset({
    'SIMULATED', 'SUBMITTED', 'ECHO_CONFIRMED', 'DELIVERY_UNVERIFIED', 'OUTCOME_UNKNOWN',
})

TAKEOVER_MODES_SEC = {
    '5m': 300,
    '15m': 900,
    '30m': 1800,
    '1h': 3600,
    'today_end': None,      # computed dynamically to local 23:59:59
    'permanent_off': None,  # permanent room policy -> never_auto_reply
}

# ── P0-08: 6 Additive Persistent Database Tables ──

EXECUTION_TABLE_STMTS = (
    """CREATE TABLE IF NOT EXISTS reply_execution_tasks(
        id INTEGER PRIMARY KEY,
        task_id TEXT UNIQUE NOT NULL,
        idempotency_key TEXT UNIQUE NOT NULL,
        platform TEXT NOT NULL DEFAULT 'dingtalk',
        account_id TEXT NOT NULL DEFAULT 'default',
        room_id INTEGER NOT NULL,
        room_kind TEXT NOT NULL DEFAULT 'unknown',
        person_id INTEGER,
        speaker_identity_id INTEGER,
        trigger_event_ids_json TEXT NOT NULL DEFAULT '[]',
        batch_id INTEGER,
        decision_id INTEGER,
        draft_id TEXT NOT NULL DEFAULT '',
        draft_body_hash TEXT NOT NULL DEFAULT '',
        draft_text_safe TEXT NOT NULL DEFAULT '',
        draft_invalidated INTEGER NOT NULL DEFAULT 0,
        risk_level TEXT NOT NULL DEFAULT 'R2',
        eligibility_status TEXT NOT NULL DEFAULT 'TIME_UNCERTAIN',
        policy_version TEXT NOT NULL DEFAULT '',
        context_version TEXT NOT NULL DEFAULT '',
        message_version_digest TEXT NOT NULL DEFAULT '',
        draft_version_digest TEXT NOT NULL DEFAULT '',
        created_at_ts REAL NOT NULL,
        expires_at_ts REAL NOT NULL,
        countdown_until_ts REAL,
        state TEXT NOT NULL DEFAULT 'DISCOVERED',
        attempt_count INTEGER NOT NULL DEFAULT 0,
        regen_count INTEGER NOT NULL DEFAULT 0,
        block_reason TEXT NOT NULL DEFAULT '',
        cancel_reason TEXT NOT NULL DEFAULT '',
        sim_result_json TEXT NOT NULL DEFAULT '{}',
        real_result_json TEXT NOT NULL DEFAULT '{}',
        echo_event_id INTEGER,
        manual_takeover_id INTEGER,
        is_simulated INTEGER NOT NULL DEFAULT 1,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS idx_re_tasks_room_state ON reply_execution_tasks(room_id, state, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_re_tasks_dec ON reply_execution_tasks(decision_id)",
    "CREATE INDEX IF NOT EXISTS idx_re_tasks_state_exp ON reply_execution_tasks(state, expires_at_ts)",
    """CREATE TABLE IF NOT EXISTS reply_execution_events(
        id INTEGER PRIMARY KEY,
        task_id TEXT NOT NULL,
        room_id INTEGER NOT NULL,
        from_state TEXT NOT NULL DEFAULT '',
        to_state TEXT NOT NULL,
        event_code TEXT NOT NULL DEFAULT '',
        message_zh TEXT NOT NULL DEFAULT '',
        detail_json TEXT NOT NULL DEFAULT '{}',
        actor TEXT NOT NULL DEFAULT 'system',
        event_ts REAL NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS idx_re_events_task ON reply_execution_events(task_id, id ASC)",
    """CREATE TABLE IF NOT EXISTS reply_execution_attempts(
        id INTEGER PRIMARY KEY,
        task_id TEXT NOT NULL,
        platform TEXT NOT NULL DEFAULT 'dingtalk',
        account_id TEXT NOT NULL DEFAULT 'default',
        room_id INTEGER NOT NULL,
        attempt_no INTEGER NOT NULL DEFAULT 1,
        action_kind TEXT NOT NULL DEFAULT 'simulate_send',
        is_simulated INTEGER NOT NULL DEFAULT 1,
        outcome TEXT NOT NULL DEFAULT '',
        receipt_id TEXT NOT NULL DEFAULT '',
        reason_zh TEXT NOT NULL DEFAULT '',
        model_name TEXT NOT NULL DEFAULT '',
        tokens_est INTEGER NOT NULL DEFAULT 0,
        cost_usd REAL,
        created_at_ts REAL NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS idx_re_attempts_rl ON reply_execution_attempts(platform, account_id, room_id, outcome, created_at_ts)",
    "CREATE INDEX IF NOT EXISTS idx_re_attempts_cost ON reply_execution_attempts(action_kind, is_simulated, created_at_ts)",
    """CREATE TABLE IF NOT EXISTS reply_execution_locks(
        lock_key TEXT PRIMARY KEY,
        owner_token TEXT NOT NULL,
        task_id TEXT NOT NULL DEFAULT '',
        acquired_at REAL NOT NULL,
        expires_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS reply_execution_feedback(
        id INTEGER PRIMARY KEY,
        task_id TEXT NOT NULL,
        room_id INTEGER NOT NULL,
        person_id INTEGER,
        feedback_kind TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        actor TEXT NOT NULL DEFAULT 'user',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
)

_MEM_LOCK = threading.Lock()
_INFLIGHT_LOCKS = set()


def _is_ro(db):
    try:
        r = db.execute("PRAGMA query_only").fetchone()
        return bool(r and int(r[0]) == 1)
    except sqlite3.Error:
        return True


def _run_tx(db, fn):
    if db.in_transaction:
        return fn()
    with db:
        return fn()


def _run_tx_immediate(db, fn):
    """P0-01/P0-02 (Build 4027): Serialized BEGIN IMMEDIATE transaction for zero-race CAS
    between cancel_execution_task, trigger_emergency_stop, and submit_once claim."""
    if db.in_transaction:
        return fn()
    prev_iso = db.isolation_level
    try:
        db.isolation_level = None
        db.execute('BEGIN IMMEDIATE')
        try:
            res = fn()
            if db.in_transaction:
                db.execute('COMMIT')
            return res
        except Exception:
            if db.in_transaction:
                try:
                    db.execute('ROLLBACK')
                except sqlite3.Error:
                    pass
            raise
    finally:
        db.isolation_level = prev_iso


def install_execution_tables(db):
    """P0-08: Strictly additive schema migration — NEVER uses executescript(), NEVER clears existing data."""
    if _is_ro(db):
        return False
    RP.install_policy_table(db)
    DE.install_decision_tables(db)
    with db:
        for stmt in EXECUTION_TABLE_STMTS:
            db.execute(stmt)
        # Build 4027 (P0-04): Additive column to hold exact pending draft text across real countdown ticks
        # (NEVER exported in desensitized diagnostics or list_execution_tasks!).
        cols = {r[1] for r in db.execute("PRAGMA table_info(reply_execution_tasks)").fetchall()}
        if 'pending_draft_text' not in cols:
            db.execute("ALTER TABLE reply_execution_tasks ADD COLUMN pending_draft_text TEXT NOT NULL DEFAULT ''")
    return True


def compute_idempotency_key(*, platform, account_id, room_id, trigger_event_ids, action='auto_reply'):
    """P0-09: Authoritative persistent idempotency key bound strictly to:
    platform + account + room_id + sorted trigger_event_ids + action (NEVER body-only!)."""
    eids = sorted({int(x) for x in (trigger_event_ids or [])})
    raw = f"{platform}|{account_id}|{int(room_id)}|{','.join(str(x) for x in eids)}|{action}"
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]


def compute_message_version_digest(db, room_id, trigger_event_ids):
    eids = sorted({int(x) for x in (trigger_event_ids or [])})
    if not eids:
        return ''
    ph = ','.join('?' for _ in eids)
    rows = db.execute(
        f"""SELECT e.id, e.direction, coalesce(e.body,''), e.author, coalesce(l.person_id, i.person), e.position
            FROM events e
            LEFT JOIN identities i ON i.id=e.author
            LEFT JOIN identity_links l ON l.identity_id=e.author
            WHERE e.room=? AND e.id IN ({ph}) ORDER BY e.id ASC""",
        [int(room_id)] + eids,
    ).fetchall()
    mat = [(int(r[0]), str(r[1]), str(r[2]), r[3], r[4], r[5]) for r in rows]
    return hashlib.sha256(json.dumps(mat, ensure_ascii=False).encode('utf-8')).hexdigest()[:20]


def _acquire_exec_lock(db, lock_key, task_id='', ttl_sec=30.0):
    now = time.time()
    owner = f"pid:{os.getpid()}:tid:{threading.get_ident()}:{now:.6f}"
    with _MEM_LOCK:
        if lock_key in _INFLIGHT_LOCKS:
            return False, None
        _INFLIGHT_LOCKS.add(lock_key)
    try:
        def _do():
            db.execute("DELETE FROM reply_execution_locks WHERE expires_at <= ?", (now,))
            cur = db.execute(
                "INSERT OR IGNORE INTO reply_execution_locks(lock_key, owner_token, task_id, acquired_at, expires_at) VALUES (?,?,?,?,?)",
                (lock_key, owner, str(task_id or ''), now, now + float(ttl_sec)),
            )
            return cur.rowcount == 1
        ok = _run_tx(db, _do)
        if not ok:
            with _MEM_LOCK:
                _INFLIGHT_LOCKS.discard(lock_key)
            return False, None
        return True, owner
    except sqlite3.Error:
        with _MEM_LOCK:
            _INFLIGHT_LOCKS.discard(lock_key)
        return False, None


def _release_exec_lock(db, lock_key, owner):
    try:
        if owner and not _is_ro(db):
            _run_tx(db, lambda: db.execute(
                "DELETE FROM reply_execution_locks WHERE lock_key=? AND owner_token=?",
                (lock_key, owner),
            ))
    except sqlite3.Error:
        pass
    finally:
        with _MEM_LOCK:
            _INFLIGHT_LOCKS.discard(lock_key)


def _log_task_event(db, task_id, room_id, from_state, to_state, event_code, message_zh, *, detail=None, actor='system', now_ts=None):
    ts = float(now_ts if now_ts is not None else time.time())
    safe_detail = json.dumps(detail or {}, ensure_ascii=False)
    db.execute(
        """INSERT INTO reply_execution_events(task_id, room_id, from_state, to_state, event_code, message_zh, detail_json, actor, event_ts)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (str(task_id), int(room_id), str(from_state or ''), str(to_state), str(event_code), str(message_zh), safe_detail, str(actor), ts),
    )


def _row_to_task(row):
    if not row:
        return None
    return {
        'id': int(row[0]),
        'task_id': str(row[1]),
        'idempotency_key': str(row[2]),
        'platform': str(row[3]),
        'account_id': str(row[4]),
        'room_id': int(row[5]),
        'room_kind': str(row[6]),
        'person_id': (int(row[7]) if row[7] is not None else None),
        'speaker_identity_id': (int(row[8]) if row[8] is not None else None),
        'trigger_event_ids': json.loads(row[9] or '[]'),
        'batch_id': (int(row[10]) if row[10] is not None else None),
        'decision_id': (int(row[11]) if row[11] is not None else None),
        'draft_id': str(row[12] or ''),
        'draft_body_hash': str(row[13] or ''),
        'draft_text_safe': str(row[14] or ''),
        'draft_invalidated': bool(row[15]),
        'risk_level': str(row[16]),
        'eligibility_status': str(row[17]),
        'policy_version': str(row[18]),
        'context_version': str(row[19]),
        'message_version_digest': str(row[20]),
        'draft_version_digest': str(row[21]),
        'created_at_ts': float(row[22]),
        'expires_at_ts': float(row[23]),
        'countdown_until_ts': (float(row[24]) if row[24] is not None else None),
        'state': str(row[25]),
        'state_label': TASK_STATES.get(str(row[25]), str(row[25])),
        'attempt_count': int(row[26] or 0),
        'regen_count': int(row[27] or 0),
        'block_reason': str(row[28] or ''),
        'cancel_reason': str(row[29] or ''),
        'sim_result': json.loads(row[30] or '{}'),
        'real_result': json.loads(row[31] or '{}'),
        'echo_event_id': (int(row[32]) if row[32] is not None else None),
        'manual_takeover_id': (int(row[33]) if row[33] is not None else None),
        'is_simulated': bool(row[34]),
        'created_at': str(row[35] or ''),
        'updated_at': str(row[36] or ''),
    }


_TASK_SELECT_COLS = """id, task_id, idempotency_key, platform, account_id, room_id, room_kind,
    person_id, speaker_identity_id, trigger_event_ids_json, batch_id, decision_id,
    draft_id, draft_body_hash, draft_text_safe, draft_invalidated, risk_level, eligibility_status,
    policy_version, context_version, message_version_digest, draft_version_digest,
    created_at_ts, expires_at_ts, countdown_until_ts, state, attempt_count, regen_count,
    block_reason, cancel_reason, sim_result_json, real_result_json, echo_event_id,
    manual_takeover_id, is_simulated, created_at, updated_at"""


def get_task(db, task_id):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_execution_tasks'").fetchone():
        return None
    row = db.execute(f"SELECT {_TASK_SELECT_COLS} FROM reply_execution_tasks WHERE task_id=?", (str(task_id),)).fetchone()
    return _row_to_task(row)


def _transition_task_cas(
    db, task_id, to_state, event_code, message_zh, *,
    expected_states=None, extra_updates=None, detail=None, actor='system', now_ts=None,
):
    """P0-01 (Build 4027): Atomic Compare-And-Swap state transition inside BEGIN IMMEDIATE.
    NEVER overwrites a terminal/cancelled/takeover task! Returns `(changed: bool, latest_task: dict)`."""
    assert to_state in TASK_STATES, f'Invalid task state: {to_state}'
    ts = float(now_ts if now_ts is not None else time.time())
    exp_set = set(expected_states) if expected_states is not None else None

    def _do():
        row = db.execute(f"SELECT {_TASK_SELECT_COLS} FROM reply_execution_tasks WHERE task_id=?", (str(task_id),)).fetchone()
        if not row:
            return False, None
        cur = _row_to_task(row)
        from_state = cur['state']
        # HARD P0-01 INVARIANT: Never transition OUT of a terminal state (CANCELLED, MANUAL_TAKEOVER, EXPIRED, BLOCKED, SIMULATED, etc.)!
        if from_state in TERMINAL_STATES:
            return False, cur
        if exp_set is not None and from_state not in exp_set:
            return False, cur
        upd = dict(extra_updates or {})
        upd['state'] = to_state
        cols = ', '.join(f'{k}=?' for k in upd.keys())
        vals = list(upd.values()) + [str(task_id), from_state]
        c = db.execute(
            f"UPDATE reply_execution_tasks SET {cols}, updated_at=CURRENT_TIMESTAMP WHERE task_id=? AND state=?",
            vals,
        )
        if c.rowcount != 1:
            row2 = db.execute(f"SELECT {_TASK_SELECT_COLS} FROM reply_execution_tasks WHERE task_id=?", (str(task_id),)).fetchone()
            return False, _row_to_task(row2)
        _log_task_event(db, task_id, cur['room_id'], from_state, to_state, event_code, message_zh, detail=detail, actor=actor, now_ts=ts)
        row2 = db.execute(f"SELECT {_TASK_SELECT_COLS} FROM reply_execution_tasks WHERE task_id=?", (str(task_id),)).fetchone()
        return True, _row_to_task(row2)

    return _run_tx_immediate(db, _do)


def _transition_task(db, task_id, to_state, event_code, message_zh, *, expected_states=None, extra_updates=None, detail=None, actor='system', now_ts=None):
    """Backward-compatible wrapper around atomic `_transition_task_cas`."""
    _ok, latest = _transition_task_cas(
        db, task_id, to_state, event_code, message_zh,
        expected_states=expected_states, extra_updates=extra_updates,
        detail=detail, actor=actor, now_ts=now_ts,
    )
    return latest


def _re_acct(db, explicit=None):
    import account_guard as _ag
    return _ag.resolve_db_account_id(db, explicit, allow_legacy_default=False)


def _atomic_claim_for_submit(
    db, task_id, *, platform='dingtalk', account_id=None, room_id=None, person_id=None,
    draft_body='', expected_draft_hash='', expected_draft_safe='', expected_draft_version='',
    actor='sim_executor', now_ts=None,
):
    account_id = _re_acct(db, account_id)
    """P0-01 (Build 4029): Zero-race atomic submit gate inside a SINGLE `BEGIN IMMEDIATE` write transaction.
    Eliminates the TOCTOU gap between external preflight and submit ownership by re-verifying ALL
    database-resident state (messages, self reply, peer follow-up, pending tail, live cv2 context digest,
    draft content/hash/version, decision validity/candidate, unified 8-permission policy, emergency stop,
    manual takeover, room identity, expiry & rate limits) inside the SAME `BEGIN IMMEDIATE` lock right
    before CAS `REVALIDATING -> SUBMITTING` + `attempt_count += 1`.
    If SQLite lock conflict prevents verification, NEVER submits (returns `(False, 'db_lock_conflict', None)`)."""
    ts = float(now_ts if now_ts is not None else time.time())

    def _do():
        row = db.execute(f"SELECT {_TASK_SELECT_COLS} FROM reply_execution_tasks WHERE task_id=?", (str(task_id),)).fetchone()
        if not row:
            return False, 'task_not_found', None
        cur = _row_to_task(row)
        cur_st = cur['state']
        if cur_st != 'REVALIDATING':
            return False, f'state_changed:{cur_st}', cur

        rid_c = int(room_id if room_id is not None else cur['room_id'])
        pid_c = person_id if person_id is not None else cur['person_id']
        cur['room_id'] = rid_c
        cur['person_id'] = pid_c
        try:
            pdt_row = db.execute("SELECT coalesce(pending_draft_text,'') FROM reply_execution_tasks WHERE task_id=?", (str(task_id),)).fetchone()
            cur['pending_draft_text'] = str(pdt_row[0] or '') if pdt_row else ''
        except sqlite3.Error:
            cur['pending_draft_text'] = ''

        # Full transactional re-verification inside BEGIN IMMEDIATE write lock!
        tx_chk = SG.run_db_transactional_revalidation(
            db, cur,
            draft_body=draft_body,
            expected_draft_hash=expected_draft_hash,
            expected_draft_safe=expected_draft_safe,
            expected_draft_version=expected_draft_version,
            platform=platform, account_id=account_id, now_ts=ts,
        )
        if not tx_chk['ok']:
            nxt_st = tx_chk['next_state']
            p_code = tx_chk['primary_code']
            why = tx_chk['reason_zh']
            inv_flag = 1 if tx_chk.get('invalidate_draft') else int(cur.get('draft_invalidated') or 0)
            if nxt_st in ('CANCELLED', 'MANUAL_TAKEOVER'):
                db.execute(
                    "UPDATE reply_execution_tasks SET state=?, cancel_reason=?, draft_invalidated=?, updated_at=CURRENT_TIMESTAMP WHERE task_id=? AND state='REVALIDATING'",
                    (nxt_st, f'{p_code}:{why[:120]}', inv_flag, str(task_id)),
                )
            else:
                db.execute(
                    "UPDATE reply_execution_tasks SET state=?, block_reason=?, draft_invalidated=?, updated_at=CURRENT_TIMESTAMP WHERE task_id=? AND state='REVALIDATING'",
                    (nxt_st, f'{p_code}:{why[:120]}', inv_flag, str(task_id)),
                )
            _log_task_event(
                db, task_id, cur['room_id'], 'REVALIDATING', nxt_st,
                f'tx_recheck_failed:{p_code}', why,
                detail={'failed': tx_chk['failed_checks']}, actor=actor, now_ts=ts,
            )
            r2 = db.execute(f"SELECT {_TASK_SELECT_COLS} FROM reply_execution_tasks WHERE task_id=?", (str(task_id),)).fetchone()
            return False, p_code, _row_to_task(r2)

        # Atomic CAS: REVALIDATING -> SUBMITTING (sole submit ownership)
        attempt_no = int(cur['attempt_count']) + 1
        c = db.execute(
            "UPDATE reply_execution_tasks SET state='SUBMITTING', attempt_count=?, updated_at=CURRENT_TIMESTAMP WHERE task_id=? AND state='REVALIDATING'",
            (attempt_no, str(task_id)),
        )
        if c.rowcount != 1:
            r2 = db.execute(f"SELECT {_TASK_SELECT_COLS} FROM reply_execution_tasks WHERE task_id=?", (str(task_id),)).fetchone()
            return False, 'cas_conflict', _row_to_task(r2)
        _log_task_event(
            db, task_id, cur['room_id'], 'REVALIDATING', 'SUBMITTING',
            'submitting_sim', '已通过提交前原子事务全量复核，开始执行模拟提交（绝不写入真实钉钉输入框）',
            actor=actor, now_ts=ts,
        )
        r2 = db.execute(f"SELECT {_TASK_SELECT_COLS} FROM reply_execution_tasks WHERE task_id=?", (str(task_id),)).fetchone()
        return True, 'claimed', _row_to_task(r2)

    try:
        return _run_tx_immediate(db, _do)
    except sqlite3.OperationalError:
        return False, 'db_lock_conflict', None


# ── P1-06: AI Cost Budget & Call Concurrency Control ──

def check_ai_cost_budget(db, *, is_simulated=True, platform='dingtalk', account_id=None, now_ts=None):
    """P1-06: Strictly separates simulated calls from real paid calls, checks daily/monthly call caps
    and cost budgets, and reports unknown pricing honestly without fabricating prices."""
    account_id = _re_acct(db, account_id)
    ts = float(now_ts if now_ts is not None else time.time())
    gpol = RP.get_global_execution_policy(db, platform=platform, account_id=account_id)
    cl = gpol.get('cost_limits') or {}
    daily_max = int(cl.get('daily_max_calls', 100))
    monthly_max = int(cl.get('monthly_max_calls', 2000))
    daily_bud = float(cl.get('daily_budget_usd', 5.0))
    monthly_bud = float(cl.get('monthly_budget_usd', 50.0))
    price_known = bool(cl.get('model_price_known', False))

    sim_flag = 1 if is_simulated else 0
    day_calls = month_calls = 0
    day_cost = month_cost = 0.0
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_execution_attempts'").fetchone():
            r_d = db.execute(
                """SELECT count(*), coalesce(sum(cost_usd), 0.0) FROM reply_execution_attempts
                   WHERE action_kind='ai_generate' AND is_simulated=? AND created_at_ts >= ?""",
                (sim_flag, ts - 86400.0),
            ).fetchone()
            day_calls, day_cost = int(r_d[0] or 0), float(r_d[1] or 0.0)
            r_m = db.execute(
                """SELECT count(*), coalesce(sum(cost_usd), 0.0) FROM reply_execution_attempts
                   WHERE action_kind='ai_generate' AND is_simulated=? AND created_at_ts >= ?""",
                (sim_flag, ts - 30 * 86400.0),
            ).fetchone()
            month_calls, month_cost = int(r_m[0] or 0), float(r_m[1] or 0.0)
    except sqlite3.Error:
        pass

    blocked = False
    reason = ''
    if day_calls >= daily_max:
        blocked = True; reason = f'每日 AI 调用次数已达上限（{day_calls}/{daily_max}）'
    elif month_calls >= monthly_max:
        blocked = True; reason = f'每月 AI 调用次数已达上限（{month_calls}/{monthly_max}）'
    elif (not is_simulated) and price_known and day_cost >= daily_bud:
        blocked = True; reason = f'每日 AI 费用预算已达上限（${day_cost:.2f}/${daily_bud:.2f}）'
    elif (not is_simulated) and price_known and month_cost >= monthly_bud:
        blocked = True; reason = f'每月 AI 费用预算已达上限（${month_cost:.2f}/${monthly_bud:.2f}）'

    return {
        'ok': not blocked,
        'blocked': blocked,
        'reason_zh': reason,
        'is_simulated': bool(is_simulated),
        'daily_calls': day_calls,
        'monthly_calls': month_calls,
        'daily_max_calls': daily_max,
        'monthly_max_calls': monthly_max,
        'daily_cost_usd': (0.0 if is_simulated else (round(day_cost, 6) if price_known else None)),
        'monthly_cost_usd': (0.0 if is_simulated else (round(month_cost, 6) if price_known else None)),
        'price_status': ('simulated_zero' if is_simulated else ('known' if price_known else 'unknown_not_fabricated')),
    }


def _generate_offline_safe_draft(room_kind, primary_msg_type, trigger_bodies, contact_role='同事', custom_draft_fn=None):
    """Offline deterministic simulation draft generator (ZERO paid API calls, ZERO fabricated promises!)."""
    if custom_draft_fn is not None:
        return custom_draft_fn(trigger_bodies)
    if primary_msg_type in ('general_inquiry', 'business_request', 'progress_followup'):
        if contact_role in ('客户', '直属上级', '合作伙伴'):
            return '收到，我先核实一下具体进展，稍后回复您。'
        return '收到，我看一下目前安排，确认后回复你。'
    if primary_msg_type == 'meeting_invite':
        return '收到，我先看下时间安排再回复确认。'
    return '好的，我先了解一下具体情况，确认后回复你。'


# ── P0-05, P0-07, P0-09, P0-12, P0-15: Unified Task Creation & Execution Pipeline ──

def create_or_get_execution_task(
    db, *, room_id, trigger_event_ids, decision=None, decision_id=None,
    person_id=None, speaker_identity_id=None, batch_id=None,
    platform='dingtalk', account_id=None, action='auto_reply',
    is_simulated=True, now_ts=None, actor='system',
):
    account_id = _re_acct(db, account_id)
    """P0-08 & P0-09: Idempotently create (or return existing) execution task bound strictly to
    `(platform, account_id, room_id, sorted trigger_event_ids, action)` with cross-process lease protection."""
    install_execution_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    rid = int(room_id)
    eids = sorted({int(x) for x in (trigger_event_ids or [])})
    if not eids:
        return {'ok': False, 'error_code': 'empty_trigger_events', 'error': '缺少触发消息事件编号'}

    idem_key = compute_idempotency_key(
        platform=platform, account_id=account_id, room_id=rid,
        trigger_event_ids=eids, action=action,
    )
    lock_key = f'exec_create:{idem_key}'
    ok_l, owner = _acquire_exec_lock(db, lock_key)
    if not ok_l:
        ex = db.execute(f"SELECT {_TASK_SELECT_COLS} FROM reply_execution_tasks WHERE idempotency_key=?", (idem_key,)).fetchone()
        if ex:
            return {'ok': True, 'idempotent_hit': True, 'duplicate_blocked': True, 'task': _row_to_task(ex)}
        return {'ok': True, 'idempotent_hit': True, 'duplicate_blocked': True, 'reason': 'concurrent_task_in_flight'}

    try:
        ex_row = db.execute(f"SELECT {_TASK_SELECT_COLS} FROM reply_execution_tasks WHERE idempotency_key=?", (idem_key,)).fetchone()
        if ex_row:
            return {'ok': True, 'idempotent_hit': True, 'duplicate_blocked': False, 'task': _row_to_task(ex_row)}

        c_row = db.execute("SELECT kind FROM conversations WHERE id=?", (rid,)).fetchone()
        rkind = str(c_row[0] if c_row else 'unknown')
        dec = decision
        if dec is None:
            dec = DE.decide_for_room(db, rid, target_event_ids=eids, now_ts=ts, enforce_wait_window=False, persist=True, actor='exec_manager')

        eff_pid = person_id if person_id is not None else dec.get('person_id')
        eff_spid = speaker_identity_id if speaker_identity_id is not None else dec.get('speaker_identity_id')
        eff_did = decision_id if decision_id is not None else dec.get('decision_id')
        eff_bid = batch_id if batch_id is not None else dec.get('batch_id')
        risk_lvl = str(dec.get('risk_level') or 'R2')
        live_elig = dec.get('live_eligibility') or {}
        elig_st = str(live_elig.get('status') or 'TIME_UNCERTAIN')

        gpol = RP.get_global_execution_policy(db, platform=platform, account_id=account_id)
        ttl_sec = float(gpol.get('auto_reply_ttl_sec', 300))

        # Anchor expiry strictly to the original message timestamp / bounded incremental arrival (NEVER reset by restart!)
        room_evs = DE._fetch_room_context_events(db, rid, limit=40)
        ev_map = {e['event_id']: e for e in room_evs}
        last_ev = ev_map.get(eids[-1])
        origin_ts = ts
        if last_ev:
            elig_eval = DE.assess_message_live_eligibility(
                last_ev, db=db, room_id=rid, room_events=room_evs,
                now_ts=ts, ttl_sec=ttl_sec,
            )
            elig_st = str(elig_eval.get('status') or elig_st)
            te_elig = (elig_eval.get('time_evidence') or {}) if isinstance(elig_eval, dict) else {}
            bounded_ts = te_elig.get('bounded_live_origin_ts')
            if bounded_ts is not None:
                try:
                    origin_ts = float(bounded_ts)
                except (ValueError, TypeError):
                    origin_ts = ts
            else:
                te = DE._resolve_event_time_evidence(last_ev, db=db, room_events=room_evs)
                if te.get('effective_dt') is not None:
                    try:
                        origin_ts = te['effective_dt'].timestamp()
                    except (ValueError, OSError):
                        origin_ts = ts
                else:
                    cap_ep = DE._parse_captured_epoch(last_ev.get('captured_at'))
                    if cap_ep is not None and cap_ep <= ts:
                        origin_ts = cap_ep

        expires_at = origin_ts + ttl_sec
        msg_dig = compute_message_version_digest(db, rid, eids)
        task_id = f"RT-{rid}-{eids[-1]}-{idem_key[:8]}"
        ctx_ver = hashlib.sha256(f"{rid}|{eids}|{msg_dig}".encode('utf-8')).hexdigest()[:16]

        def _insert():
            db.execute(
                """INSERT INTO reply_execution_tasks(
                    task_id, idempotency_key, platform, account_id, room_id, room_kind,
                    person_id, speaker_identity_id, trigger_event_ids_json, batch_id, decision_id,
                    risk_level, eligibility_status, context_version, message_version_digest,
                    created_at_ts, expires_at_ts, state, is_simulated
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'DISCOVERED',?)""",
                (
                    task_id, idem_key, platform, account_id, rid, rkind,
                    eff_pid, eff_spid, json.dumps(eids), eff_bid, eff_did,
                    risk_lvl, elig_st, ctx_ver, msg_dig,
                    ts, expires_at, 1 if is_simulated else 0,
                ),
            )
            _log_task_event(db, task_id, rid, '', 'DISCOVERED', 'message_discovered', f'已读取钉钉消息并建立唯一执行任务（触发事件 {eids}）', actor=actor, now_ts=ts)

        _run_tx(db, _insert)
        return {'ok': True, 'idempotent_hit': False, 'duplicate_blocked': False, 'task': get_task(db, task_id), 'decision': dec}
    finally:
        _release_exec_lock(db, lock_key, owner)


def _overlay_readonly_dingtalk_state(db, task, ad, ad_state, live_health, now_ts):
    """P0-05 (Build 4027): Overlay genuine read-only DingTalk window state onto adapter_state
    whenever live_health is provided. Explicitly injected simulator anomalies remain respected."""
    merged = dict(ad_state or {})
    if live_health is None:
        return merged, None
    dt_ro = SS.DingTalkAdapter(db=db, health_dict=live_health)
    ro_st = dt_ro.collect_readonly_window_state(db=db, room_id=int(task['room_id']), health_dict=live_health, now_ts=now_ts, for_execution=True)
    inj = getattr(ad, 'anomalies', {}) or {}
    # Overlay real read-only DingTalk checks unless an explicit simulator anomaly overrides that key
    for k in (
        'dingtalk_running', 'accessibility_trusted', 'external_disk_ok',
        'window_minimized', 'active_room_id', 'input_box_empty', 'input_box_text',
        'user_typing', 'in_history_browse_mode', 'bottom_evidence_trusted',
        'account_id', 'account_verified', 'account_evidence_source', 'account_verified_at',
        'account_confidence', 'session_evidence_verified', 'window_bound', 'chat_window_count',
        'input_box_verified', 'input_state', 'ime_composing',
        'visible_tail_event_id', 'latest_db_event_id', 'bottom_verified_at',
    ):
        if k not in inj and k in ro_st:
            merged[k] = ro_st[k]
    merged['readonly_checked'] = True
    merged['readonly_source'] = ro_st.get('readonly_source', 'dingtalk_live_health')
    return merged, ro_st


def _finalize_from_countdown(
    db, tid, *, draft_body, adapter, live_health=None, other_room_markers=None,
    before_submit_hook=None, reval_ts=None, actor='sim_executor',
):
    """P0-01/P0-02/P0-04/P0-05 (Build 4027): Shared atomic finalization path from COUNTDOWN:
      CAS(COUNTDOWN -> REVALIDATING) -> 4-pillar preflight (+ real DingTalk readonly state)
      -> atomic BEGIN IMMEDIATE submit gate -> SimulatorAdapter.submit_once -> verify_echo -> SIMULATED."""
    ts = float(reval_ts if reval_ts is not None else time.time())
    changed, task = _transition_task_cas(
        db, tid, 'REVALIDATING', 'revalidating',
        '倒计时结束，开始执行发送前最终四维复核（身份/消息/用户状态/AI内容）',
        expected_states=('COUNTDOWN',), actor=actor, now_ts=ts,
    )
    if not changed or not task:
        return {
            'ok': False, 'cancelled_concurrently': True, 'task': task,
            'state': (task['state'] if task else 'UNKNOWN'),
            'reason_zh': '任务已被取消、接管或已进入终态，严格中止后续执行',
            'real_messages_sent': 0, 'real_input_box_writes': 0,
        }

    rid = int(task['room_id'])
    platform = str(task['platform'] or 'dingtalk')
    account_id = _re_acct(db, task.get('account_id'))
    ad = adapter

    ad_state_now = ad.get_adapter_state(task) if hasattr(ad, 'get_adapter_state') else {}
    ad_state_now, ro_st = _overlay_readonly_dingtalk_state(db, task, ad, ad_state_now, live_health, ts)
    if ro_st is not None:
        _run_tx(db, lambda: _log_task_event(
            db, tid, rid, 'REVALIDATING', 'REVALIDATING', 'readonly_dingtalk_check',
            f"真实钉钉只读窗口复核：运行={ro_st['dingtalk_running']} 权限={ro_st['accessibility_trusted']} 最小化={ro_st['window_minimized']} 非聊天页={ro_st['non_chat_page']} 活动会话={ro_st['active_room_id']} 输入框空={ro_st['input_box_empty']}",
            detail={'readonly_source': ro_st.get('readonly_source'), 'health_fresh': ro_st.get('health_fresh'), 'active_room_id': ro_st.get('active_room_id')},
            actor=actor, now_ts=ts,
        ))

    if ad_state_now.get('db_locked'):
        _, task = _transition_task_cas(db, tid, 'FAILED', 'db_locked', '数据库被占用，已暂停执行，禁止无记录发送', expected_states=('REVALIDATING',), extra_updates={'block_reason': 'db_locked'}, actor=actor, now_ts=ts)
        return {'ok': False, 'task': task, 'state': task['state'], 'real_messages_sent': 0, 'real_input_box_writes': 0}

    task_for_check = dict(task)
    task_for_check['draft_text'] = draft_body
    pre = SG.run_preflight_revalidation(db, task_for_check, adapter_state=ad_state_now, now_ts=ts, other_room_markers=other_room_markers)
    if not pre['ok']:
        ad.cancel_pending(task)
        nxt = pre['next_state']
        upd_extra = {'cancel_reason': pre['reason_zh'][:160]} if nxt in ('CANCELLED', 'MANUAL_TAKEOVER') else {'block_reason': pre['reason_zh'][:160]}
        fail_codes = {str(f.get('code') or '') for f in (pre.get('failed_checks') or [])}
        if fail_codes & {'context_content_changed', 'draft_content_changed', 'bound_draft_content_changed', 'bound_draft_invalidated', 'context_version_mismatch', 'draft_version_mismatch'}:
            upd_extra['draft_invalidated'] = 1
        _, task = _transition_task_cas(
            db, tid, nxt, f"preflight_failed:{pre['failed_checks'][0]['code']}", pre['reason_zh'],
            expected_states=('REVALIDATING',), extra_updates=upd_extra,
            detail={'failed': pre['failed_checks']}, actor=actor, now_ts=ts,
        )
        return {'ok': False, 'task': task, 'state': task['state'], 'preflight': pre, 'real_messages_sent': 0, 'real_input_box_writes': 0}

    ad_pre = ad.preflight_check(task)
    if not ad_pre.get('ok'):
        ad.cancel_pending(task)
        _, task = _transition_task_cas(
            db, tid, 'CANCELLED', f"adapter_preflight:{ad_pre.get('code')}",
            ad_pre.get('reason_zh') or '适配器预检查未通过',
            expected_states=('REVALIDATING',), extra_updates={'cancel_reason': str(ad_pre.get('code') or '')},
            actor=actor, now_ts=ts,
        )
        return {'ok': False, 'task': task, 'state': task['state'], 'real_messages_sent': 0, 'real_input_box_writes': 0}

    # Capture pre-hook verified draft digests so any concurrent DB mutation in before_submit_hook is caught inside BEGIN IMMEDIATE!
    exp_d_hash = str(task.get('draft_body_hash') or '')
    exp_d_safe = str(task.get('draft_text_safe') or '')
    exp_d_ver = str(task.get('draft_version_digest') or '')

    # Optional test hook to inject concurrent DB mutations right at the pre-submit boundary (P0-01!)
    if before_submit_hook is not None:
        before_submit_hook(db, task, ad)

    # Step 8: ZERO-RACE ATOMIC SUBMIT GATE (P0-01 Build 4029: full DB state re-verified inside BEGIN IMMEDIATE!)
    claimed, claim_code, task = _atomic_claim_for_submit(
        db, tid, platform=platform, account_id=account_id,
        room_id=rid, person_id=task.get('person_id'),
        draft_body=draft_body,
        expected_draft_hash=exp_d_hash,
        expected_draft_safe=exp_d_safe,
        expected_draft_version=exp_d_ver,
        actor=actor, now_ts=ts,
    )
    if not claimed:
        ad.cancel_pending(task or {'task_id': tid})
        return {
            'ok': False, 'preempted_before_submit': True, 'preempt_code': claim_code,
            'task': task, 'state': (task['state'] if task else 'CANCELLED'),
            'reason_zh': f'提交前原子门禁拦截（{claim_code}），未执行任何提交',
            'real_messages_sent': 0, 'real_input_box_writes': 0,
        }

    attempt_no = int(task['attempt_count'])
    sub_res = ad.submit_once(task, draft_body)

    if sub_res.get('outcome') == 'outcome_unknown':
        _run_tx(db, lambda: db.execute(
            """INSERT INTO reply_execution_attempts(task_id, platform, account_id, room_id, attempt_no, action_kind, is_simulated, outcome, receipt_id, reason_zh, created_at_ts)
               VALUES (?,?,?,?,?,'simulate_send',1,'outcome_unknown',?,?,?)""",
            (tid, platform, account_id, rid, attempt_no, str(sub_res.get('receipt_id') or ''), sub_res.get('reason_zh') or '', ts),
        ))
        _, task = _transition_task_cas(
            db, tid, 'OUTCOME_UNKNOWN', 'submit_outcome_unknown',
            sub_res.get('reason_zh') or '模拟提交结果未知，禁止自动重发',
            expected_states=('SUBMITTING',),
            extra_updates={'sim_result_json': json.dumps(sub_res, ensure_ascii=False), 'real_result_json': json.dumps({'real_send': False})},
            actor=actor, now_ts=ts,
        )
        return {'ok': False, 'task': task, 'state': task['state'], 'sim_result': sub_res, 'real_messages_sent': 0, 'real_input_box_writes': 0}

    if not sub_res.get('ok'):
        _run_tx(db, lambda: db.execute(
            """INSERT INTO reply_execution_attempts(task_id, platform, account_id, room_id, attempt_no, action_kind, is_simulated, outcome, reason_zh, created_at_ts)
               VALUES (?,?,?,?,?,'simulate_send',1,'failed',?,?)""",
            (tid, platform, account_id, rid, attempt_no, sub_res.get('reason_zh') or '模拟提交失败', ts),
        ))
        _, task = _transition_task_cas(
            db, tid, 'FAILED', 'submit_failed', sub_res.get('reason_zh') or '模拟提交失败',
            expected_states=('SUBMITTING',), extra_updates={'block_reason': 'submit_failed'},
            actor=actor, now_ts=ts,
        )
        return {'ok': False, 'task': task, 'state': task['state'], 'real_messages_sent': 0, 'real_input_box_writes': 0}

    # Step 9: verify_echo() -> SIMULATED or DELIVERY_UNVERIFIED (NEVER faked as real delivery!)
    echo_res = ad.verify_echo(task, sub_res)
    deliv_res = ad.get_delivery_status(task, sub_res)
    sim_bundle = {
        'simulated': True, 'real_send': False, 'real_delivery_confirmed': False,
        'submit': sub_res, 'echo': echo_res, 'delivery': deliv_res,
    }
    if not echo_res.get('echo_confirmed'):
        _run_tx(db, lambda: db.execute(
            """INSERT INTO reply_execution_attempts(task_id, platform, account_id, room_id, attempt_no, action_kind, is_simulated, outcome, receipt_id, reason_zh, created_at_ts)
               VALUES (?,?,?,?,?,'simulate_send',1,'delivery_unverified',?,?,?)""",
            (tid, platform, account_id, rid, attempt_no, str(sub_res.get('receipt_id') or ''), echo_res.get('reason_zh') or '', ts),
        ))
        _, task = _transition_task_cas(
            db, tid, 'DELIVERY_UNVERIFIED', 'sim_echo_missing',
            echo_res.get('reason_zh') or '模拟提交成功但未检测到回显，标记为送达未确认且禁止重发',
            expected_states=('SUBMITTING',),
            extra_updates={'sim_result_json': json.dumps(sim_bundle, ensure_ascii=False), 'real_result_json': json.dumps({'real_send': False, 'real_delivery_confirmed': False})},
            actor=actor, now_ts=ts,
        )
        return {'ok': True, 'task': task, 'state': task['state'], 'sim_result': sim_bundle, 'real_messages_sent': 0, 'real_input_box_writes': 0}

    _run_tx(db, lambda: db.execute(
        """INSERT INTO reply_execution_attempts(task_id, platform, account_id, room_id, attempt_no, action_kind, is_simulated, outcome, receipt_id, reason_zh, created_at_ts)
           VALUES (?,?,?,?,?,'simulate_send',1,'simulated_ok',?,?,?)""",
        (tid, platform, account_id, rid, attempt_no, str(sub_res.get('receipt_id') or ''), '模拟执行与模拟回显核实完成（非真实发送）', ts),
    ))
    _, task = _transition_task_cas(
        db, tid, 'SIMULATED', 'sim_completed',
        '模拟执行完成（模拟回显已核实；真实钉钉未写入输入框、未发送消息）',
        expected_states=('SUBMITTING',),
        extra_updates={'sim_result_json': json.dumps(sim_bundle, ensure_ascii=False), 'real_result_json': json.dumps({'real_send': False, 'real_delivery_confirmed': False}), 'pending_draft_text': ''},
        actor=actor, now_ts=ts,
    )
    return {
        'ok': True, 'duplicate_blocked': False, 'task': task, 'state': task['state'],
        'sim_result': sim_bundle, 'real_messages_sent': 0, 'real_input_box_writes': 0,
    }


def run_simulated_execution(
    db, *, room_id, trigger_event_ids, decision=None,
    adapter=None, custom_draft_fn=None, simulate_ai_timeout=False,
    interrupt_new_msg_during_gen_fn=None, interrupt_during_countdown_fn=None,
    before_submit_hook=None, other_room_markers=None,
    skip_countdown_wait=True, defer_countdown=False, live_health=None,
    platform='dingtalk', account_id=None, now_ts=None, actor='sim_executor',
):
    """P0-01..P0-06 (Build 4027) & P0-05..P0-15: Execute the COMPLETE end-to-end reply pipeline
    using SimulatorAdapter (ZERO real DingTalk sends, ZERO real input box writes, ZERO paid API calls!).
    All state transitions are atomic BEGIN IMMEDIATE CAS guards; when `defer_countdown=True` or
    `skip_countdown_wait=False`, tasks genuinely pause in COUNTDOWN until `advance_countdown_tasks`
    finalizes them after `countdown_until_ts`."""
    account_id = _re_acct(db, account_id)
    install_execution_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    rid = int(room_id)
    eids = sorted({int(x) for x in (trigger_event_ids or [])})

    ad = adapter if adapter is not None else SS.SimulatorAdapter(account_id=account_id, active_room_id=rid)
    if not ad.is_simulator:
        return {
            'ok': False, 'error_code': 'real_send_locked_in_phase4_r4',
            'error': '第四阶段第四轮严禁使用真实发送适配器执行提交，仅允许模拟执行适配器',
            'real_messages_sent': 0, 'real_input_box_writes': 0,
        }

    # Step 0: Idempotent task creation / lookup (P0-09)
    cr = create_or_get_execution_task(
        db, room_id=rid, trigger_event_ids=eids, decision=decision,
        platform=platform, account_id=account_id, is_simulated=True, now_ts=ts, actor=actor,
    )
    if not cr.get('ok'):
        return cr
    if not cr.get('task'):
        return {
            'ok': True, 'duplicate_blocked': True, 'idempotent_hit': True,
            'state': 'DISCOVERED', 'reason_zh': '同一消息正在另一进程创建执行任务，已拦截重复执行',
            'real_messages_sent': 0, 'real_input_box_writes': 0,
        }
    task = cr['task']
    tid = task['task_id']

    # P0-09 & P0-01: HARD anti-duplicate & cancelled-task immutability guard!
    if task['state'] in NON_RETRYABLE_STATES:
        return {
            'ok': True, 'duplicate_blocked': True, 'idempotent_hit': True,
            'task': task, 'state': task['state'],
            'reason_zh': f"任务 {tid} 已处于不可重复执行终态（{task['state']}），严格拦截重复执行",
            'real_messages_sent': 0, 'real_input_box_writes': 0,
        }
    if task['state'] in ('EXPIRED', 'MANUAL_TAKEOVER', 'BLOCKED', 'CANCELLED', 'FAILED'):
        return {
            'ok': False, 'duplicate_blocked': False, 'task': task, 'state': task['state'],
            'reason_zh': f"任务 {tid} 当前状态为 {task['state']}，不再继续执行",
            'real_messages_sent': 0, 'real_input_box_writes': 0,
        }
    if task['state'] == 'COUNTDOWN':
        cd_until = float(task['countdown_until_ts'] or 0.0)
        if ts < cd_until:
            return {
                'ok': True, 'in_countdown': True, 'countdown_until_ts': cd_until,
                'countdown_remaining_sec': round(max(0.0, cd_until - ts), 2),
                'task': task, 'state': 'COUNTDOWN',
                'real_messages_sent': 0, 'real_input_box_writes': 0,
            }
        # P1-01 (Build 4028): If already in COUNTDOWN and countdown has elapsed, finalize cleanly via lock!
        exec_lock_key_cd = f"exec_run:{task['idempotency_key']}"
        ok_lcd, owner_cd = _acquire_exec_lock(db, exec_lock_key_cd, task_id=tid)
        if not ok_lcd:
            return {
                'ok': True, 'duplicate_blocked': True, 'reason_zh': '同一执行任务正在另一进程中完成倒计时',
                'task': get_task(db, tid), 'state': 'COUNTDOWN',
                'real_messages_sent': 0, 'real_input_box_writes': 0,
            }
        try:
            prow = db.execute("SELECT coalesce(pending_draft_text,'') FROM reply_execution_tasks WHERE task_id=?", (tid,)).fetchone()
            p_draft = str((prow[0] if prow else '') or task.get('draft_text_safe') or '')
            return _finalize_from_countdown(
                db, tid, draft_body=p_draft, adapter=ad, live_health=live_health,
                other_room_markers=other_room_markers, before_submit_hook=before_submit_hook,
                reval_ts=ts, actor=actor,
            )
        finally:
            _release_exec_lock(db, exec_lock_key_cd, owner_cd)

    exec_lock_key = f"exec_run:{task['idempotency_key']}"
    ok_l, owner = _acquire_exec_lock(db, exec_lock_key, task_id=tid)
    if not ok_l:
        return {
            'ok': True, 'duplicate_blocked': True, 'reason_zh': '同一执行任务正在另一进程中处理，已拦截并发重复执行',
            'task': get_task(db, tid), 'real_messages_sent': 0, 'real_input_box_writes': 0,
        }

    def _aborted(latest):
        return {
            'ok': False, 'cancelled_concurrently': True, 'task': latest,
            'state': (latest['state'] if latest else 'CANCELLED'),
            'reason_zh': '任务已在执行中途被取消或中止，严格停止后续步骤',
            'real_messages_sent': 0, 'real_input_box_writes': 0,
        }

    try:
        # Re-read inside lock in case cancelled before lock acquired
        task = get_task(db, tid)
        if not task or task['state'] in TERMINAL_STATES:
            return _aborted(task)

        dec = cr.get('decision') or DE.decide_for_room(db, rid, target_event_ids=eids, now_ts=ts, enforce_wait_window=False, persist=True, actor=actor)
        gpol = RP.get_global_execution_policy(db, platform=platform, account_id=account_id)
        ttl_sec = float(gpol.get('auto_reply_ttl_sec', 300))
        ad_state = ad.get_adapter_state(task) if hasattr(ad, 'get_adapter_state') else {}

        # Step 1: ELIGIBILITY_CHECK (P0-01 CAS)
        ok_t, task = _transition_task_cas(db, tid, 'ELIGIBILITY_CHECK', 'eligibility_check', '开始核查消息实时资格与有效期', expected_states=('DISCOVERED', 'WAITING_BATCH', 'REVIEW_REQUIRED'), actor=actor, now_ts=ts)
        if not ok_t:
            return _aborted(task)

        room_evs = DE._fetch_room_context_events(db, rid, limit=40)
        trig_evs = [e for e in room_evs if e['event_id'] in set(eids)]
        if not trig_evs:
            _, task = _transition_task_cas(db, tid, 'CANCELLED', 'trigger_missing', '原始消息不存在或已失效，取消执行', expected_states=('ELIGIBILITY_CHECK',), extra_updates={'cancel_reason': 'trigger_missing'}, actor=actor, now_ts=ts)
            return {'ok': False, 'task': task, 'state': task['state'], 'real_messages_sent': 0, 'real_input_box_writes': 0}

        elig_v = DE.assess_message_live_eligibility(
            trig_evs[-1], db=db, room_id=rid, room_events=room_evs,
            now_ts=ts, ttl_sec=ttl_sec,
            in_history_browse_mode=bool(ad_state.get('in_history_browse_mode')),
            bottom_evidence_trusted=bool(ad_state.get('bottom_evidence_trusted', True)),
        )
        eff_exp_ts = float(task['expires_at_ts'])
        te_v = (elig_v.get('time_evidence') or {}) if isinstance(elig_v, dict) else {}
        if elig_v['status'] == 'LIVE_CONFIRMED' and te_v.get('bounded_live_origin_ts') is not None:
            try:
                eff_exp_ts = max(eff_exp_ts, float(te_v['bounded_live_origin_ts']) + ttl_sec)
            except (ValueError, TypeError):
                pass
        _run_tx(db, lambda: db.execute("UPDATE reply_execution_tasks SET eligibility_status=?, expires_at_ts=? WHERE task_id=?", (elig_v['status'], eff_exp_ts, tid)))
        task['expires_at_ts'] = eff_exp_ts
        if elig_v['status'] == 'STALE_MESSAGE' or ts > eff_exp_ts:
            _, task = _transition_task_cas(db, tid, 'EXPIRED', 'message_expired', elig_v['reason_zh'] or '消息已超过自动回复有效期，转为人工待办', expected_states=('ELIGIBILITY_CHECK',), extra_updates={'block_reason': 'expired_ttl'}, actor=actor, now_ts=ts)
            return {'ok': False, 'task': task, 'state': task['state'], 'real_messages_sent': 0, 'real_input_box_writes': 0}
        if elig_v['is_history_like'] or elig_v['status'] == 'PREVIEW_ONLY':
            _, task = _transition_task_cas(db, tid, 'BLOCKED', f"eligibility_{elig_v['status'].lower()}", elig_v['reason_zh'], expected_states=('ELIGIBILITY_CHECK',), extra_updates={'block_reason': elig_v['status']}, actor=actor, now_ts=ts)
            return {'ok': False, 'task': task, 'state': task['state'], 'real_messages_sent': 0, 'real_input_box_writes': 0}

        # Check Bot / Loop guard (P0-14)
        bot_chk = SG.check_bot_and_loop_guard(
            db, room_id=rid, person_id=task['person_id'],
            speaker_label=trig_evs[-1].get('speaker_label', ''),
            sender_type=trig_evs[-1].get('sender_type', ''),
            trigger_events=trig_evs,
        )
        if bot_chk['blocked']:
            _, task = _transition_task_cas(db, tid, 'BLOCKED', bot_chk['code'], bot_chk['reason_zh'], expected_states=('ELIGIBILITY_CHECK',), extra_updates={'block_reason': bot_chk['code']}, actor=actor, now_ts=ts)
            return {'ok': False, 'task': task, 'state': task['state'], 'real_messages_sent': 0, 'real_input_box_writes': 0}

        dst = str(dec.get('decision_status') or '')
        if dst == 'MANUAL_TAKEOVER' or DE.get_active_takeover(db, room_id=rid, person_id=task['person_id'], now_ts=ts):
            _, task = _transition_task_cas(db, tid, 'MANUAL_TAKEOVER', 'takeover_active', '当前会话或联系人处于人工接管状态，停止自动执行', expected_states=('ELIGIBILITY_CHECK',), extra_updates={'cancel_reason': 'manual_takeover'}, actor=actor, now_ts=ts)
            return {'ok': False, 'task': task, 'state': task['state'], 'real_messages_sent': 0, 'real_input_box_writes': 0}
        if dst in ('NO_REPLY_NEEDED', 'RECORD_ONLY', 'ALREADY_REPLIED', 'CANCELLED'):
            _, task = _transition_task_cas(db, tid, 'CANCELLED', f'decision_{dst.lower()}', f'决策状态为 {dst}，无需执行回复', expected_states=('ELIGIBILITY_CHECK',), extra_updates={'cancel_reason': dst}, actor=actor, now_ts=ts)
            return {'ok': False, 'task': task, 'state': task['state'], 'real_messages_sent': 0, 'real_input_box_writes': 0}

        # Step 2: POLICY_CHECK (P0-06 Strictest-Wins 7-Layer Authorization)
        ok_t, task = _transition_task_cas(db, tid, 'POLICY_CHECK', 'policy_check', f"核查三级授权策略与风险等级（{dec.get('risk_level')}）", expected_states=('ELIGIBILITY_CHECK',), actor=actor, now_ts=ts)
        if not ok_t:
            return _aborted(task)

        auth = RP.evaluate_authorization(
            db, room_id=rid, person_id=task['person_id'], room_kind=task['room_kind'],
            risk_level=str(dec.get('risk_level') or 'R2'),
            eligibility_status=elig_v['status'],
            is_bot=(dec.get('primary_msg_type') == 'bot_notice'),
            is_system=(dec.get('primary_msg_type') == 'system_message'),
            decision=dec,
            platform=platform, account_id=account_id, now_ts=ts,
        )
        _run_tx(db, lambda: db.execute("UPDATE reply_execution_tasks SET policy_version=?, risk_level=? WHERE task_id=?", (auth['policy_version'], str(dec.get('risk_level') or 'R2'), tid)))
        if auth['blocked']:
            st_tgt = 'CANCELLED' if auth.get('blocking_layer') in ('global_emergency_stop', 'decision_validity') else 'BLOCKED'
            _, task = _transition_task_cas(db, tid, st_tgt, f"policy_blocked:{auth.get('blocking_layer')}", auth['reason_zh'], expected_states=('POLICY_CHECK',), extra_updates={'block_reason': str(auth.get('blocking_layer') or 'policy')}, actor=actor, now_ts=ts)
            return {'ok': False, 'task': task, 'state': task['state'], 'auth': auth, 'real_messages_sent': 0, 'real_input_box_writes': 0}
        if not auth['allow_draft']:
            _, task = _transition_task_cas(db, tid, 'REVIEW_REQUIRED', 'policy_no_draft', auth['reason_zh'], expected_states=('POLICY_CHECK',), extra_updates={'block_reason': 'draft_disallowed'}, actor=actor, now_ts=ts)
            return {'ok': False, 'task': task, 'state': task['state'], 'auth': auth, 'real_messages_sent': 0, 'real_input_box_writes': 0}
        # P0-02 (Build 4029): Background auto-executor MUST NOT auto-generate drafts or start countdowns
        # when unified authorization denies auto-execution (unauthorized room/contact, R2/R3, non-candidate, manual review)!
        if actor == 'bg_exec_worker' and (not auth['allow_sim_auto_execute'] or not auth['allow_auto_candidate'] or auth['require_manual_review']):
            _, task = _transition_task_cas(db, tid, 'REVIEW_REQUIRED', 'bg_manual_review_only', auth['reason_zh'], expected_states=('POLICY_CHECK',), extra_updates={'block_reason': str(auth.get('blocking_layer') or 'manual_review')}, actor=actor, now_ts=ts)
            return {'ok': False, 'task': task, 'state': task['state'], 'auth': auth, 'real_messages_sent': 0, 'real_input_box_writes': 0}

        rl = SG.check_persistent_rate_limits(db, room_id=rid, room_kind=task['room_kind'], platform=platform, account_id=account_id, now_ts=ts)
        if rl['limited']:
            _, task = _transition_task_cas(db, tid, 'REVIEW_REQUIRED', rl['code'], rl['reason_zh'], expected_states=('POLICY_CHECK',), extra_updates={'block_reason': rl['code']}, actor=actor, now_ts=ts)
            return {'ok': False, 'task': task, 'state': task['state'], 'real_messages_sent': 0, 'real_input_box_writes': 0}

        # Step 3: CONTEXT_READY (P0-06 & P0-04 Build 4028: Honors context_mode + strictest-wins cross-room + actual content digest!)
        ctx_pol = RP.resolve_context_policy(db, room_id=rid, room_kind=task['room_kind'], platform=platform, account_id=account_id)
        ctx_bundle = AI.assemble_ai_context(
            db, room_id=rid, target_event_id=eids[-1],
            mode=ctx_pol['ai_mode'], depth=ctx_pol['depth'],
            cross_room=ctx_pol['allow_cross_room'], desensitize=True,
        )
        ctx_ver = SG.compute_live_context_digest(db, rid, eids, room_kind=task['room_kind'], platform=platform, account_id=account_id)
        ok_t, task = _transition_task_cas(
            db, tid, 'CONTEXT_READY', 'context_ready',
            f"上下文准备完成（范围 {ctx_pol['context_mode']}/depth={ctx_pol['depth']}，跨会话={'开' if ctx_pol['allow_cross_room'] else '关'}，入选 {len(ctx_bundle.get('included') or [])} 条）",
            expected_states=('POLICY_CHECK',),
            extra_updates={'context_version': ctx_ver},
            detail={'context_mode': ctx_pol['context_mode'], 'depth': ctx_pol['depth'], 'allow_cross_room': ctx_pol['allow_cross_room'], 'included_count': len(ctx_bundle.get('included') or [])},
            actor=actor, now_ts=ts,
        )
        if not ok_t:
            return _aborted(task)

        # Step 4: GENERATING
        cost_chk = check_ai_cost_budget(db, is_simulated=True, platform=platform, account_id=account_id, now_ts=ts)
        if cost_chk['blocked']:
            _, task = _transition_task_cas(db, tid, 'BLOCKED', 'ai_cost_budget_exceeded', cost_chk['reason_zh'], expected_states=('CONTEXT_READY',), extra_updates={'block_reason': 'ai_cost_budget_exceeded'}, actor=actor, now_ts=ts)
            return {'ok': False, 'task': task, 'state': task['state'], 'real_messages_sent': 0, 'real_input_box_writes': 0}

        ok_t, task = _transition_task_cas(db, tid, 'GENERATING', 'generating_draft', '正在生成离线模拟回复草稿', expected_states=('CONTEXT_READY',), actor=actor, now_ts=ts)
        if not ok_t:
            return _aborted(task)

        if interrupt_new_msg_during_gen_fn is not None:
            interrupt_new_msg_during_gen_fn(db, task)

        # Re-check in case user cancelled or emergency-stopped DURING generation! (P0-01)
        cur_after_hook = get_task(db, tid)
        if not cur_after_hook or cur_after_hook['state'] != 'GENERATING':
            return _aborted(cur_after_hook)

        if simulate_ai_timeout or ad.anomalies.get('ai_timeout'):
            _run_tx(db, lambda: db.execute(
                """INSERT INTO reply_execution_attempts(task_id, platform, account_id, room_id, attempt_no, action_kind, is_simulated, outcome, reason_zh, created_at_ts)
                   VALUES (?,?,?,?,?,'ai_generate',1,'ai_timeout','AI 生成超时，禁止自动无限重试',?)""",
                (tid, platform, account_id, rid, task['attempt_count'] + 1, ts),
            ))
            _, task = _transition_task_cas(db, tid, 'FAILED', 'ai_generation_timeout', 'AI 生成超时，已停止自动重试并保留记录', expected_states=('GENERATING',), extra_updates={'block_reason': 'ai_timeout'}, actor=actor, now_ts=ts)
            return {'ok': False, 'task': task, 'state': task['state'], 'real_messages_sent': 0, 'real_input_box_writes': 0}

        draft_body = _generate_offline_safe_draft(
            task['room_kind'], dec.get('primary_msg_type', 'general_inquiry'),
            [e['body'] for e in trig_evs],
            contact_role=auth['contact_policy'].get('role', '同事'),
            custom_draft_fn=custom_draft_fn,
        )
        d_hash = hashlib.sha256(draft_body.encode('utf-8')).hexdigest()[:16]
        d_safe = ME.desensitize_for_ai(draft_body, enabled=True)[:240]
        _run_tx(db, lambda: db.execute(
            """INSERT INTO reply_execution_attempts(task_id, platform, account_id, room_id, attempt_no, action_kind, is_simulated, outcome, reason_zh, model_name, tokens_est, cost_usd, created_at_ts)
               VALUES (?,?,?,?,?,'ai_generate',1,'ok','离线模拟草稿生成完成','offline-simulator',64,0.0,?)""",
            (tid, platform, account_id, rid, task['attempt_count'] + 1, ts),
        ))

        # Check if a new message from SAME speaker/matter arrived DURING generation (P0-12)
        cur_evs_after_gen = DE._fetch_room_context_events(db, rid, limit=30)
        max_eid_orig = max(eids)
        gen_interrupted = False
        for ne in cur_evs_after_gen:
            if int(ne['event_id']) > max_eid_orig and ne['direction'] == 'other':
                same_sp = (
                    (task['person_id'] is not None and ne.get('person_id') is not None and int(ne['person_id']) == int(task['person_id']))
                    or (task['speaker_identity_id'] is not None and ne.get('author_id') is not None and int(ne['author_id']) == int(task['speaker_identity_id']))
                )
                if same_sp and not DE._are_distinct_matters(trig_evs, [ne]):
                    gen_interrupted = True
                    break
        if gen_interrupted:
            _, task = _transition_task_cas(
                db, tid, 'CANCELLED', 'draft_invalidated_by_new_message',
                '生成过程中对方补充了新消息，原草稿已立即标记失效并取消执行',
                expected_states=('GENERATING',),
                extra_updates={'draft_body_hash': d_hash, 'draft_text_safe': d_safe, 'draft_version_digest': d_hash, 'draft_invalidated': 1, 'cancel_reason': 'new_message_during_generation'},
                actor=actor, now_ts=ts,
            )
            return {'ok': False, 'draft_invalidated': True, 'task': task, 'state': task['state'], 'real_messages_sent': 0, 'real_input_box_writes': 0}

        # Step 5: DRAFT_READY + P0-11 Secondary AI Output Risk Audit
        ok_t, task = _transition_task_cas(
            db, tid, 'DRAFT_READY', 'draft_ready', '已生成离线测试草稿，准备执行回复内容二次风险审核',
            expected_states=('GENERATING',),
            extra_updates={'draft_id': f"SD-{tid}", 'draft_body_hash': d_hash, 'draft_text_safe': d_safe, 'draft_version_digest': d_hash, 'pending_draft_text': draft_body},
            actor=actor, now_ts=ts,
        )
        if not ok_t:
            return _aborted(task)

        out_audit = SG.audit_reply_content(
            draft_body,
            source_risk_level=str(dec.get('risk_level') or 'R1'),
            confirmed_facts=ad_state.get('confirmed_facts'),
            other_room_markers=other_room_markers,
        )
        if not out_audit['ok_for_auto_send']:
            nxt = 'BLOCKED' if out_audit['decision'] == 'block' else 'REVIEW_REQUIRED'
            _, task = _transition_task_cas(
                db, tid, nxt, f"output_audit_{out_audit['final_risk_level'].lower()}",
                out_audit['reason_zh'],
                expected_states=('DRAFT_READY',),
                extra_updates={'risk_level': out_audit['final_risk_level'], 'block_reason': out_audit['reason_zh'][:160]},
                actor=actor, now_ts=ts,
            )
            return {'ok': False, 'task': task, 'state': task['state'], 'output_audit': out_audit, 'real_messages_sent': 0, 'real_input_box_writes': 0}

        if not auth['allow_sim_auto_execute']:
            _, task = _transition_task_cas(db, tid, 'REVIEW_REQUIRED', 'manual_review_required', auth['reason_zh'], expected_states=('DRAFT_READY',), extra_updates={'block_reason': auth.get('blocking_layer') or 'review_required'}, actor=actor, now_ts=ts)
            return {'ok': False, 'task': task, 'state': task['state'], 'auth': auth, 'output_audit': out_audit, 'real_messages_sent': 0, 'real_input_box_writes': 0}

        # Step 6: READY_TO_EXECUTE -> COUNTDOWN
        cd_sec = float(gpol.get('countdown_sec', 10))
        ok_t, task = _transition_task_cas(db, tid, 'READY_TO_EXECUTE', 'ready_to_execute', '回复内容二次审核与授权均已通过，满足模拟执行条件', expected_states=('DRAFT_READY',), actor=actor, now_ts=ts)
        if not ok_t:
            return _aborted(task)

        ok_t, task = _transition_task_cas(
            db, tid, 'COUNTDOWN', 'countdown_started', f'进入模拟执行倒计时（{int(cd_sec)} 秒）',
            expected_states=('READY_TO_EXECUTE',),
            extra_updates={'countdown_until_ts': ts + cd_sec, 'pending_draft_text': draft_body},
            actor=actor, now_ts=ts,
        )
        if not ok_t:
            return _aborted(task)

        if interrupt_during_countdown_fn is not None:
            interrupt_during_countdown_fn(db, task, ad)

        # Re-read task in case emergency stop or cancel_execution_task fired during countdown! (P0-01)
        task = get_task(db, tid)
        if not task or task['state'] != 'COUNTDOWN':
            return _aborted(task)

        # P0-04 (Build 4027): TRUE non-blocking background countdown!
        # When defer_countdown=True (default in background ticks) or skip_countdown_wait=False,
        # pause genuinely in COUNTDOWN until `advance_countdown_tasks()` runs after `countdown_until_ts`!
        if (defer_countdown or (not skip_countdown_wait)) and cd_sec > 0 and interrupt_during_countdown_fn is None:
            return {
                'ok': True, 'in_countdown': True, 'countdown_until_ts': ts + cd_sec,
                'countdown_remaining_sec': round(cd_sec, 2),
                'task': task, 'state': 'COUNTDOWN', 'context_policy': ctx_pol,
                'real_messages_sent': 0, 'real_input_box_writes': 0,
            }

        # Immediate finalization path (for single-shot unit drills with skip_countdown_wait=True & defer_countdown=False)
        reval_ts = ts + (cd_sec if skip_countdown_wait else 0.0)
        res = _finalize_from_countdown(
            db, tid, draft_body=draft_body, adapter=ad, live_health=live_health,
            other_room_markers=other_room_markers, before_submit_hook=before_submit_hook,
            reval_ts=reval_ts, actor=actor,
        )
        res['context_policy'] = ctx_pol
        return res
    finally:
        _release_exec_lock(db, exec_lock_key, owner)


def advance_countdown_tasks(
    db, *, now_ts=None, adapter=None, live_health=None, other_room_markers=None,
    before_submit_hook=None, platform='dingtalk', account_id=None, actor='bg_exec_worker',
):
    """P0-04 (Build 4027): Real persistent background countdown processor.
    - Tasks whose `countdown_until_ts > now_ts` stay in COUNTDOWN (still cancellable by user/stop/new msg).
    - Tasks interrupted mid-countdown by emergency stop / takeover / expiry / new message are cancelled immediately.
    - Tasks whose `countdown_until_ts <= now_ts` finalize through REVALIDATING -> atomic submit gate -> SIMULATED."""
    account_id = _re_acct(db, account_id)
    if _is_ro(db):
        return {'ok': False, 'read_only_protection': True, 'finalized': 0, 'waiting': 0, 'cancelled': 0, 'expired': 0}
    install_execution_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    gpol = RP.get_global_execution_policy(db, platform=platform, account_id=account_id)

    rows = db.execute(
        f"SELECT {_TASK_SELECT_COLS}, coalesce(pending_draft_text,'') FROM reply_execution_tasks WHERE platform=? AND account_id=? AND state='COUNTDOWN' ORDER BY id ASC",
        (platform, account_id),
    ).fetchall()
    finalized, waiting, cancelled, expired = 0, 0, 0, 0
    results = []
    for r in rows:
        task = _row_to_task(r[:37])
        pending_draft = str(r[37] or task.get('draft_text_safe') or '')
        tid = task['task_id']
        rid = int(task['room_id'])
        if ts > float(task['expires_at_ts']):
            ok_c, _ = _transition_task_cas(db, tid, 'EXPIRED', 'countdown_expired', '倒计时期间超过自动回复有效期，已标记过期', expected_states=('COUNTDOWN',), extra_updates={'block_reason': 'ttl_expired'}, actor=actor, now_ts=ts)
            if ok_c:
                expired += 1
            continue
        if gpol.get('emergency_stop_active'):
            ok_c, _ = _transition_task_cas(db, tid, 'CANCELLED', 'countdown_emergency_stop', '倒计时期间检测到全局紧急停止，立即取消', expected_states=('COUNTDOWN',), extra_updates={'cancel_reason': 'emergency_stop'}, actor=actor, now_ts=ts)
            if ok_c:
                cancelled += 1
            continue
        if DE.get_active_takeover(db, room_id=rid, person_id=task.get('person_id'), now_ts=ts):
            ok_c, _ = _transition_task_cas(db, tid, 'MANUAL_TAKEOVER', 'countdown_takeover', '倒计时期间检测到人工接管，立即停止自动执行', expected_states=('COUNTDOWN',), extra_updates={'cancel_reason': 'manual_takeover'}, actor=actor, now_ts=ts)
            if ok_c:
                cancelled += 1
            continue

        cd_until = float(task['countdown_until_ts'] or 0.0)
        if ts < cd_until:
            # Mid-countdown live interruption check: if newer peer msg or self reply already arrived, cancel early!
            ad_mid = adapter if adapter is not None else SS.SimulatorAdapter(account_id=account_id, active_room_id=rid, active_room_kind=task['room_kind'])
            ad_st_mid, _ = _overlay_readonly_dingtalk_state(db, task, ad_mid, {}, live_health, ts)
            # Only check message/user interruption triggers early (don't expire before countdown_until)
            t_chk = dict(task)
            t_chk['draft_text'] = pending_draft
            pre_mid = SG.run_preflight_revalidation(db, t_chk, adapter_state=ad_st_mid, now_ts=ts, other_room_markers=other_room_markers)
            early_codes = {
                'new_peer_message_arrived', 'user_already_replied', 'user_is_typing',
                'ime_composing', 'input_box_not_empty', 'real_input_box_unverified',
                'user_switched_room', 'window_minimized', 'dingtalk_exited', 'multi_window_unbound',
                'history_browse_mode', 'bottom_evidence_missing',
                'account_changed', 'real_account_unverified', 'accessibility_unavailable',
                'manual_takeover_active', 'emergency_stop_active',
                'trigger_event_recalled_or_deleted', 'trigger_event_modified',
                'context_content_changed', 'draft_content_changed', 'draft_invalidated',
                'bound_draft_content_changed', 'bound_draft_invalidated',
            }
            hit_early = [
                f for f in (pre_mid.get('failed_checks') or [])
                if (f.get('code') in early_codes) or str(f.get('code') or '').startswith('policy_denied:')
            ]
            # Phase 6 P0-01 + Build 4058 P1-03: a minimized DingTalk window must interrupt the countdown ONLY when
            # the guarded window restorer cannot safely restore it (idle/foreground_assisted); after restore,
            # IMMEDIATELY refresh live window + chat-bottom evidence so `bottom_evidence_trusted` is re-verified!
            if hit_early and all(str(f.get('code') or '') in ('window_minimized', 'bottom_evidence_missing') for f in hit_early) and any(str(f.get('code') or '') == 'window_minimized' for f in hit_early) and not db.in_transaction:
                try:
                    import window_recovery as _wr
                    rec = _wr.attempt_restore(db, now_ts=ts)
                    if rec.get('ok'):
                        if live_health is not None:
                            live_health['window_recovery_status'] = {k: v for k, v in rec.items() if k not in ('env', 'restore_call')}
                            _wr.refresh_post_restore_evidence(db, live_health, room_id=rid, now_ts=ts)
                        ad_st_mid, _ = _overlay_readonly_dingtalk_state(db, task, ad_mid, {}, live_health, ts)
                        pre_mid = SG.run_preflight_revalidation(
                            db, t_chk, adapter_state=ad_st_mid, now_ts=ts,
                            other_room_markers=other_room_markers,
                        )
                        hit_early = [
                            f for f in (pre_mid.get('failed_checks') or [])
                            if (f.get('code') in early_codes) or str(f.get('code') or '').startswith('policy_denied:')
                        ]
                except Exception:
                    pass
            if hit_early:
                f0 = hit_early[0]
                ok_c, _ = _transition_task_cas(
                    db, tid, f0['next_state'], f"countdown_interrupted:{f0['code']}", f0['reason_zh'],
                    expected_states=('COUNTDOWN',), extra_updates={'cancel_reason': f0['reason_zh'][:160]},
                    actor=actor, now_ts=ts,
                )
                if ok_c:
                    cancelled += 1
            else:
                waiting += 1
            continue

        # Countdown elapsed (ts >= cd_until): acquire lock and finalize atomically!
        exec_lock_key = f"exec_run:{task['idempotency_key']}"
        ok_l, owner = _acquire_exec_lock(db, exec_lock_key, task_id=tid)
        if not ok_l:
            waiting += 1
            continue
        try:
            ad_fin = adapter if adapter is not None else SS.SimulatorAdapter(account_id=account_id, active_room_id=rid, active_room_kind=task['room_kind'])
            res = _finalize_from_countdown(
                db, tid, draft_body=pending_draft, adapter=ad_fin, live_health=live_health,
                other_room_markers=other_room_markers, before_submit_hook=before_submit_hook,
                reval_ts=ts, actor=actor,
            )
            results.append(res)
            if res.get('state') == 'SIMULATED':
                finalized += 1
            elif res.get('state') in ('CANCELLED', 'MANUAL_TAKEOVER'):
                cancelled += 1
            elif res.get('state') == 'EXPIRED':
                expired += 1
        finally:
            _release_exec_lock(db, exec_lock_key, owner)

    return {
        'ok': True, 'finalized': finalized, 'waiting': waiting,
        'cancelled': cancelled, 'expired': expired, 'results': results,
        'real_messages_sent': 0, 'real_input_box_writes': 0,
    }


# ── P0-13 & P0-02: Atomic Global Emergency Stop & 6-Mode Per-Room Takeover ──

def trigger_emergency_stop(db, reason='用户点击紧急停止', *, platform='dingtalk', account_id=None, actor='user', now_ts=None):
    """P0-13 & P0-02 (Build 4027): Atomic single-transaction BEGIN IMMEDIATE emergency stop.
    Serializes strictly against `_atomic_claim_for_submit()` so ZERO race window exists between
    emergency stop and submission. Returns `{'ok': False, ...}` cleanly on read-only or DB error."""
    account_id = _re_acct(db, account_id)
    if _is_ro(db):
        return {
            'ok': False, 'error_code': 'db_read_only',
            'error': '数据库处于只读保护状态，无法写入全局紧急停止，请检查磁盘与权限',
            'emergency_stop_active': False,
        }
    try:
        install_execution_tables(db)
        ts = float(now_ts if now_ts is not None else time.time())

        def _atomic_stop():
            # 1) Persist emergency_stop_active=True inside the SAME BEGIN IMMEDIATE transaction!
            # Read existing policy row directly (zero nested `with db:` commits!).
            gp_row = db.execute(
                "SELECT policy_json, version_no FROM reply_execution_policies WHERE scope_type='global' AND scope_key='global' AND platform=? AND account_id=?",
                (platform, account_id),
            ).fetchone()
            merged = json.loads(json.dumps(RP.DEFAULT_GLOBAL_EXEC_POLICY))
            nv = 1
            if gp_row and gp_row[0]:
                merged = RP._deep_merge(merged, json.loads(gp_row[0]))
                nv = int(gp_row[1] or 1) + 1
            merged['emergency_stop_active'] = True
            merged['emergency_stop_reason'] = str(reason)
            merged['emergency_stop_at'] = round(ts, 2)
            merged['real_auto_send_enabled'] = False
            merged['simulation_only'] = True
            dig = RP._digest_dict(merged)
            db.execute(
                """INSERT INTO reply_execution_policies(scope_type, scope_key, platform, account_id, policy_json, version_no, policy_digest, updated_by, updated_at)
                   VALUES ('global','global',?,?,?,?,?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(scope_type, scope_key, platform, account_id) DO UPDATE SET
                       policy_json=excluded.policy_json, version_no=excluded.version_no,
                       policy_digest=excluded.policy_digest, updated_by=excluded.updated_by, updated_at=CURRENT_TIMESTAMP""",
                (platform, account_id, json.dumps(merged, ensure_ascii=False), nv, dig, actor),
            )
            # 2) Atomically cancel ALL pre-submit tasks & honestly record any already-submitting tasks!
            cancelled_ids = []
            honest_already_submitted = []
            rows = db.execute(
                "SELECT task_id, room_id, state FROM reply_execution_tasks WHERE platform=? AND account_id=?",
                (platform, account_id),
            ).fetchall()
            for tid, rid, st in rows:
                if st in PRE_SUBMIT_CANCELLABLE_STATES:
                    c = db.execute(
                        "UPDATE reply_execution_tasks SET state='CANCELLED', cancel_reason=?, updated_at=CURRENT_TIMESTAMP WHERE task_id=? AND state=?",
                        (f'emergency_stop:{reason}', tid, st),
                    )
                    if c.rowcount == 1:
                        _log_task_event(
                            db, tid, rid, st, 'CANCELLED', 'emergency_stop_cancelled',
                            f'全局紧急停止已触发（{reason}），已原子取消未提交执行任务并保留草稿',
                            actor=actor, now_ts=ts,
                        )
                        cancelled_ids.append(tid)
                elif st in ('SUBMITTING', 'SUBMITTED', 'OUTCOME_UNKNOWN'):
                    honest_already_submitted.append({'task_id': tid, 'state': st, 'note': '已提交或结果未知，如实保留状态不伪造已取消'})
            return cancelled_ids, honest_already_submitted

        cancelled_ids, honest_already_submitted = _run_tx_immediate(db, _atomic_stop)
        return {
            'ok': True,
            'emergency_stop_active': True,
            'cancelled_count': len(cancelled_ids),
            'cancelled_task_ids': cancelled_ids,
            'already_submitted_preserved': honest_already_submitted,
            'listener_kept_running': True,
        }
    except sqlite3.Error as e:
        return {
            'ok': False, 'error_code': 'db_error',
            'error': f'紧急停止写入数据库失败（{type(e).__name__}），状态未确认变更',
            'emergency_stop_active': False,
        }


def clear_emergency_stop(db, *, platform='dingtalk', account_id=None, actor='user'):
    account_id = _re_acct(db, account_id)
    if _is_ro(db):
        return {'ok': False, 'error_code': 'db_read_only', 'error': '数据库只读保护状态，无法解除紧急停止'}
    try:
        install_execution_tables(db)
        res = RP.save_global_execution_policy(
            db,
            {'emergency_stop_active': False, 'emergency_stop_reason': '', 'emergency_stop_at': None},
            platform=platform, account_id=account_id, actor=actor,
        )
        if not res.get('ok'):
            return {'ok': False, 'error_code': res.get('error_code') or 'save_failed', 'error': res.get('error') or '解除急停失败'}
        return {'ok': True, 'emergency_stop_active': False}
    except sqlite3.Error as e:
        return {'ok': False, 'error_code': 'db_error', 'error': f'解除急停写入数据库失败（{type(e).__name__}）'}


def set_room_takeover_execution(db, room_id, *, mode='15m', reason='用户手动接管', platform='dingtalk', account_id=None, now_ts=None, actor='user'):
    """P0-13: 6 per-room takeover modes: 5m | 15m | 30m | 1h | today_end | permanent_off (plus resume)."""
    account_id = _re_acct(db, account_id)
    if _is_ro(db):
        return {'ok': False, 'error_code': 'db_read_only', 'error': '数据库处于只读保护状态，无法写入会话人工接管'}
    install_execution_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    rid = int(room_id)
    if mode == 'resume':
        RP.set_room_execution_policy(db, rid, mode='allow_low_risk_auto_reply', paused_until=None, note='用户手动恢复会话策略', platform=platform, account_id=account_id, actor=actor)
        try:
            _run_tx(db, lambda: db.execute("UPDATE manual_takeovers SET active=0 WHERE scope_type='room' AND scope_id=? AND active=1", (rid,)))
        except sqlite3.Error:
            pass
        return {'ok': True, 'room_id': rid, 'mode': 'resume'}
    if mode not in TAKEOVER_MODES_SEC:
        return {'ok': False, 'error_code': 'invalid_takeover_mode', 'error': f'不支持的接管时长：{mode}'}

    expires_at = None
    if mode == 'permanent_off':
        RP.set_room_execution_policy(db, rid, mode='never_auto_reply', note='用户永久关闭该会话自动回复', platform=platform, account_id=account_id, actor=actor)
        de_mode = 'permanent'
    elif mode == 'today_end':
        dt = datetime.fromtimestamp(ts)
        end_dt = dt.replace(hour=23, minute=59, second=59, microsecond=0)
        expires_at = end_dt.timestamp()
        de_mode = 'today'
        RP.set_room_execution_policy(db, rid, mode='temp_paused', paused_until=expires_at, note='今天不再自动处理', platform=platform, account_id=account_id, actor=actor)
    else:
        sec = TAKEOVER_MODES_SEC[mode]
        expires_at = ts + sec
        de_mode = mode if mode in ('15m', '30m') else ('60m' if mode == '1h' else '15m')
        RP.set_room_execution_policy(db, rid, mode='temp_paused', paused_until=expires_at, note=f'接管暂停 {mode}', platform=platform, account_id=account_id, actor=actor)

    tk = DE.set_manual_takeover(db, 'room', rid, mode=de_mode, reason=reason, now_ts=ts)
    if expires_at is not None and tk.get('takeover_id'):
        _run_tx(db, lambda: db.execute("UPDATE manual_takeovers SET expires_at=? WHERE id=?", (expires_at, int(tk['takeover_id']))))

    cancelled = []
    for (tid, st) in db.execute("SELECT task_id, state FROM reply_execution_tasks WHERE room_id=?", (rid,)).fetchall():
        if st in PRE_SUBMIT_CANCELLABLE_STATES:
            ok_c, _ = _transition_task_cas(
                db, tid, 'MANUAL_TAKEOVER', f'room_takeover_{mode}',
                f'用户已对该会话开启人工接管（{mode}），停止自动执行',
                expected_states=PRE_SUBMIT_CANCELLABLE_STATES,
                extra_updates={'cancel_reason': f'manual_takeover:{mode}', 'manual_takeover_id': tk.get('takeover_id')},
                actor=actor, now_ts=ts,
            )
            if ok_c:
                cancelled.append(tid)
    return {'ok': True, 'room_id': rid, 'mode': mode, 'expires_at': expires_at, 'takeover_id': tk.get('takeover_id'), 'paused_task_ids': cancelled}


def cancel_execution_task(db, task_id, reason='用户主动取消任务', *, actor='user', now_ts=None):
    """P0-01 (Build 4027): Atomic BEGIN IMMEDIATE CAS cancellation.
    Once `ok=True` is returned, NO concurrent or subsequent execution step can overwrite CANCELLED!"""
    if _is_ro(db):
        return {'ok': False, 'error_code': 'db_read_only', 'error': '数据库只读保护状态，无法取消任务'}
    install_execution_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    t = get_task(db, task_id)
    if not t:
        return {'ok': False, 'error_code': 'task_not_found', 'error': '任务不存在'}
    ok_c, t2 = _transition_task_cas(
        db, task_id, 'CANCELLED', 'user_cancelled',
        f'用户取消执行任务（{reason}），保留原始草稿与记录',
        expected_states=PRE_SUBMIT_CANCELLABLE_STATES,
        extra_updates={'cancel_reason': reason}, actor=actor, now_ts=ts,
    )
    if not ok_c:
        return {
            'ok': False, 'error_code': 'task_already_submitted_or_terminal',
            'error': f"任务已处于「{t2['state_label']}」状态，不可伪造取消", 'task': t2,
        }
    _run_tx(db, lambda: db.execute(
        "INSERT INTO reply_execution_feedback(task_id, room_id, person_id, feedback_kind, note, actor) VALUES (?,?,?,?,?,?)",
        (str(task_id), t['room_id'], t['person_id'], 'cancel_task', str(reason), actor),
    ))
    return {'ok': True, 'task': t2}


# ── P1-07: Restart / Crash Recovery & Background Execution Tick ──

def recover_tasks_after_restart(db, *, now_ts=None, actor='restart_recovery'):
    """P1-07 & P0-09: Safe restart/crash recovery:
    1. Releases stale locks.
    2. Marks any in-flight `SUBMITTING` task as `OUTCOME_UNKNOWN` (NEVER auto-retried!).
    3. Marks any expired pre-submit task (`now_ts > expires_at_ts`) as `EXPIRED` (NEVER re-executed!).
    4. Demotes any surviving `COUNTDOWN`/`READY_TO_EXECUTE` task to `REVIEW_REQUIRED` so old sends
       NEVER silently resume after restart without re-checking permissions & state!
    5. Respects user-activated emergency stop (NEVER auto-resumes after user stop!)."""
    if _is_ro(db):
        return {'ok': False, 'read_only_protection': True, 'error': '数据库只读保护状态，暂停恢复写入'}
    install_execution_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    _run_tx(db, lambda: db.execute("DELETE FROM reply_execution_locks WHERE expires_at <= ?", (ts,)))

    recovered = {'expired': 0, 'outcome_unknown': 0, 'demoted_review': 0, 'cancelled_stop': 0}
    rows = db.execute(f"SELECT {_TASK_SELECT_COLS} FROM reply_execution_tasks WHERE state NOT IN ('SIMULATED','SUBMITTED','ECHO_CONFIRMED','DELIVERY_UNVERIFIED','OUTCOME_UNKNOWN','CANCELLED','EXPIRED','BLOCKED','FAILED','MANUAL_TAKEOVER')").fetchall()
    for r in rows:
        t = _row_to_task(r)
        tid = t['task_id']
        gpol = RP.get_global_execution_policy(db, platform=t['platform'], account_id=t['account_id'])
        if t['state'] == 'SUBMITTING':
            ok_c, _ = _transition_task_cas(db, tid, 'OUTCOME_UNKNOWN', 'crash_during_submit', '进程异常重启前正在提交，结果未知，严禁自动重发', expected_states=('SUBMITTING',), actor=actor, now_ts=ts)
            if ok_c:
                recovered['outcome_unknown'] += 1
        elif ts > t['expires_at_ts']:
            ok_c, _ = _transition_task_cas(db, tid, 'EXPIRED', 'expired_on_restart', '重启核查发现任务已超过自动回复有效期，已标记过期不补发', expected_states=PRE_SUBMIT_CANCELLABLE_STATES, extra_updates={'block_reason': 'expired_on_restart'}, actor=actor, now_ts=ts)
            if ok_c:
                recovered['expired'] += 1
        elif gpol.get('emergency_stop_active'):
            ok_c, _ = _transition_task_cas(db, tid, 'CANCELLED', 'stop_preserved_on_restart', '重启后保持用户紧急停止状态，取消未提交任务', expected_states=PRE_SUBMIT_CANCELLABLE_STATES, extra_updates={'cancel_reason': 'emergency_stop_persisted'}, actor=actor, now_ts=ts)
            if ok_c:
                recovered['cancelled_stop'] += 1
        elif t['state'] in ('COUNTDOWN', 'READY_TO_EXECUTE', 'REVALIDATING', 'GENERATING'):
            ok_c, _ = _transition_task_cas(db, tid, 'REVIEW_REQUIRED', 'demoted_after_restart', '程序重启后旧执行任务不直接自动续发，已转为人工核查', expected_states=('COUNTDOWN', 'READY_TO_EXECUTE', 'REVALIDATING', 'GENERATING'), extra_updates={'block_reason': 'restart_requires_recheck'}, actor=actor, now_ts=ts)
            if ok_c:
                recovered['demoted_review'] += 1
    return {'ok': True, 'recovered': recovered, 'checked_at': round(ts, 1)}


def run_background_execution_tick(
    db, *, now_ts=None, live_health=None, defer_countdown=True, adapter=None,
    platform='dingtalk', account_id=None,
):
    """P0-04, P0-05 & P1-07 (Build 4027): Strictly LOCAL, fault-isolated background execution tick
    (ZERO paid cloud calls, ZERO real sends!).
    - Phase 1: Expire elapsed pre-submit tasks.
    - Phase 2: Advance real persistent COUNTDOWN tasks (staying in COUNTDOWN until `countdown_until_ts`,
      checking live interruptions & real DingTalk read-only state before finalization!).
    - Phase 3: Pick up newly arrived valid live decisions; new tasks genuinely enter COUNTDOWN first."""
    account_id = _re_acct(db, account_id)
    ts = float(now_ts if now_ts is not None else time.time())
    if _is_ro(db):
        return {'ok': False, 'read_only_protection': True, 'cloud_calls': 0, 'real_messages_sent': 0, 'last_error': 'db_read_only'}
    install_execution_tables(db)
    gpol = RP.get_global_execution_policy(db, platform=platform, account_id=account_id)

    # 1) Expire elapsed pre-submit tasks atomically
    expired_n = 0
    for (tid, st) in db.execute(
        "SELECT task_id, state FROM reply_execution_tasks WHERE state IN ('DISCOVERED','WAITING_BATCH','DRAFT_READY','READY_TO_EXECUTE','COUNTDOWN') AND expires_at_ts < ?",
        (ts,),
    ).fetchall():
        ok_c, _ = _transition_task_cas(db, tid, 'EXPIRED', 'ttl_expired', '任务超过自动回复有效期，转为过期且不再自动执行', expected_states=('DISCOVERED', 'WAITING_BATCH', 'DRAFT_READY', 'READY_TO_EXECUTE', 'COUNTDOWN'), extra_updates={'block_reason': 'ttl_expired'}, actor='bg_exec_worker', now_ts=ts)
        if ok_c:
            expired_n += 1

    # 2) Advance real persistent COUNTDOWN tasks (P0-04 + P0-05)
    adv = advance_countdown_tasks(
        db, now_ts=ts, adapter=adapter, live_health=live_health,
        platform=platform, account_id=account_id, actor='bg_exec_worker',
    )
    sim_done = int(adv.get('finalized', 0))
    expired_n += int(adv.get('expired', 0))

    # 3) Respect emergency stop / listen_only / paused_all / smart_suggest / global draft prohibition (P0-02 Build 4029)
    de_gpol = DE.get_global_policy(db, platform=platform, account_id=account_id)
    if (
        gpol.get('emergency_stop_active')
        or gpol.get('global_mode') in ('listen_only', 'paused_all', 'smart_suggest')
        or (not de_gpol.get('enable_draft_suggestion', True))
        or (not de_gpol.get('enable_analysis', True))
        or de_gpol.get('record_only')
    ):
        counts = dict(db.execute("SELECT state, count(*) FROM reply_execution_tasks GROUP BY state").fetchall())
        return {
            'ok': True, 'tick_at': round(ts, 1), 'global_mode': gpol.get('global_mode'),
            'emergency_stop_active': bool(gpol.get('emergency_stop_active')),
            'real_auto_send_enabled': False, 'real_messages_sent': 0, 'cloud_calls': 0,
            'created_this_tick': 0, 'countdown_started_this_tick': 0,
            'expired_this_tick': expired_n, 'simulated_this_tick': sim_done,
            'countdown_waiting': int(counts.get('COUNTDOWN', 0)),
            'state_counts': counts,
        }

    # 4) Pick up recent valid decisions for audit/execution:
    #    - Never pick up SUGGEST_REPLY (draft disabled)
    #    - For MANUAL_REVIEW/URGENT_MANUAL/BLOCKED_HIGH_RISK or unauthorized rooms, POLICY_CHECK stops BEFORE
    #      draft generation and BEFORE countdown (strictly 0 auto drafts, 0 countdowns, 0 submits; audit record only!)
    created_n = 0
    countdown_started = 0
    cand_rows = db.execute(
        """SELECT d.id, d.room_id, d.person_id, d.trigger_event_ids_json, d.decision_status, d.risk_level
           FROM message_decisions d
           WHERE d.validity_state='valid'
             AND d.decision_status IN ('DRAFT_RECOMMENDED','MANUAL_REVIEW','URGENT_MANUAL','BLOCKED_HIGH_RISK')
             AND NOT EXISTS (SELECT 1 FROM reply_execution_tasks t WHERE t.decision_id=d.id)
           ORDER BY d.id ASC LIMIT 10"""
    ).fetchall()
    for did, rid, pid, tevs_j, dst, rlvl in cand_rows:
        try:
            eids = [int(x) for x in json.loads(tevs_j or '[]')]
        except ValueError:
            eids = []
        if not eids:
            continue
        res = run_simulated_execution(
            db, room_id=int(rid), trigger_event_ids=eids,
            adapter=adapter, defer_countdown=defer_countdown, live_health=live_health,
            platform=platform, account_id=account_id, now_ts=ts, actor='bg_exec_worker',
        )
        created_n += 1
        if res.get('state') == 'SIMULATED':
            sim_done += 1
        elif res.get('state') == 'COUNTDOWN':
            countdown_started += 1

    counts = dict(db.execute("SELECT state, count(*) FROM reply_execution_tasks GROUP BY state").fetchall())
    next_cd_row = db.execute(
        "SELECT min(countdown_until_ts) FROM reply_execution_tasks WHERE platform=? AND account_id=? AND state='COUNTDOWN' AND countdown_until_ts IS NOT NULL",
        (platform, account_id),
    ).fetchone()
    next_cd_ts = float(next_cd_row[0]) if (next_cd_row and next_cd_row[0] is not None) else None
    return {
        'ok': True, 'tick_at': round(ts, 1),
        'global_mode': gpol.get('global_mode'),
        'emergency_stop_active': bool(gpol.get('emergency_stop_active')),
        'real_auto_send_enabled': False, 'real_messages_sent': 0, 'cloud_calls': 0,
        'created_this_tick': created_n, 'countdown_started_this_tick': countdown_started,
        'simulated_this_tick': sim_done, 'expired_this_tick': expired_n,
        'waiting_count': int(counts.get('WAITING_BATCH', 0) + counts.get('COUNTDOWN', 0)),
        'countdown_waiting': int(counts.get('COUNTDOWN', 0)),
        'next_countdown_until_ts': next_cd_ts,
        'generating_count': int(counts.get('GENERATING', 0)),
        'review_count': int(counts.get('REVIEW_REQUIRED', 0)),
        'blocked_count': int(counts.get('BLOCKED', 0)),
        'simulated_count': int(counts.get('SIMULATED', 0)),
        'state_counts': counts,
    }


# ── P1-04: Execution Records, Step Timeline, Control Center Status & Desensitized Diagnostics ──

def list_execution_tasks(db, *, state='all', room_id=None, limit=100):
    if not _is_ro(db):
        install_execution_tables(db)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_execution_tasks'").fetchone():
        return {'ok': True, 'tasks': [], 'state_counts': {}, 'real_auto_send_enabled': False}
    clauses, args = ['1=1'], []
    if state and state != 'all':
        clauses.append('t.state=?'); args.append(str(state))
    if room_id is not None:
        clauses.append('t.room_id=?'); args.append(int(room_id))
    rows = db.execute(
        f"""SELECT t.{', t.'.join(x.strip() for x in _TASK_SELECT_COLS.split(','))},
                   coalesce(c.title,''), coalesce(cp.remark_name, p.display_name, p.name, '未确认联系人'),
                   coalesce(cp.organization, p.organization, '')
            FROM reply_execution_tasks t
            LEFT JOIN conversations c ON c.id=t.room_id
            LEFT JOIN people p ON p.id=t.person_id
            LEFT JOIN contact_profiles cp ON cp.person_id=t.person_id
            WHERE {' AND '.join(clauses)}
            ORDER BY t.id DESC LIMIT ?""",
        args + [int(limit)],
    ).fetchall()
    tasks = []
    for r in rows:
        t = _row_to_task(r[:37])
        t['room_title'] = str(r[37] or '')
        t['contact_name'] = str(r[38] or '未确认联系人')
        t['organization'] = str(r[39] or '')
        tasks.append(t)
    counts = dict(db.execute("SELECT state, count(*) FROM reply_execution_tasks GROUP BY state").fetchall())
    return {'ok': True, 'tasks': tasks, 'state_counts': counts, 'real_auto_send_enabled': False}


def get_task_timeline(db, task_id):
    """P1-04: Return human-readable timestamped Chinese execution timeline for a task."""
    t = get_task(db, task_id)
    if not t:
        return {'ok': False, 'error_code': 'task_not_found', 'error': '任务不存在'}
    evs = []
    for r in db.execute(
        "SELECT id, from_state, to_state, event_code, message_zh, actor, event_ts FROM reply_execution_events WHERE task_id=? ORDER BY id ASC",
        (str(task_id),),
    ).fetchall():
        ts_str = datetime.fromtimestamp(float(r[6])).strftime('%H:%M:%S')
        evs.append({
            'id': int(r[0]), 'time_hhmmss': ts_str, 'event_ts': float(r[6]),
            'from_state': str(r[1]), 'to_state': str(r[2]), 'to_state_label': TASK_STATES.get(str(r[2]), str(r[2])),
            'event_code': str(r[3]), 'message_zh': str(r[4]), 'actor': str(r[5]),
            'line': f"{ts_str}  {r[4]}",
        })
    text = '\n'.join(x['line'] for x in evs)
    if t.get('room_kind') == 'direct' and t.get('block_reason') == 'rate_limit_room_10m':
        text = '【历史记录】私聊 10 分钟次数上限已取消。以下是当时的判断，不会自动补发。\n\n' + text
    return {'ok': True, 'task': t, 'timeline': evs, 'formatted_text': text}


def export_desensitized_diagnostics(db, *, limit=50):
    """P1-04: Export strictly desensitized execution diagnostics (ZERO raw chat bodies, ZERO real names, ZERO API keys!)."""
    if not _is_ro(db):
        install_execution_tables(db)
    gpol = RP.get_global_execution_policy(db)
    tasks_raw = list_execution_tasks(db, limit=limit)
    safe_tasks = []
    for t in tasks_raw['tasks']:
        tl = get_task_timeline(db, t['task_id'])
        safe_tasks.append({
            'task_id': t['task_id'],
            'platform': t['platform'],
            'room_id': t['room_id'],
            'room_kind': t['room_kind'],
            'person_id': t['person_id'],
            'trigger_event_count': len(t['trigger_event_ids']),
            'state': t['state'],
            'risk_level': t['risk_level'],
            'eligibility_status': t['eligibility_status'],
            'is_simulated': t['is_simulated'],
            'attempt_count': t['attempt_count'],
            'block_reason': ME.desensitize_for_ai(t['block_reason'], enabled=True)[:120],
            'cancel_reason': ME.desensitize_for_ai(t['cancel_reason'], enabled=True)[:120],
            'step_codes': [x['event_code'] for x in (tl.get('timeline') or [])],
        })
    return {
        'ok': True,
        'desensitized': True,
        'build_version': EXECUTION_BUILD_VERSION,
        'real_auto_send_enabled': False,
        'global_mode': gpol['global_mode'],
        'emergency_stop_active': bool(gpol['emergency_stop_active']),
        'state_counts': tasks_raw['state_counts'],
        'tasks': safe_tasks,
    }


def classify_pending_and_gaps(db, *, now_ts=None):
    """P0-01 (Build 4030): Strictly read-only diagnostic classifier for pending batches (properly
    detecting `pending_work` VIEW + raw `pending` joined with `pending_meta`, preserving real status
    counts like ambiguous/partial/waiting_anchor/time_anchor AND 10 semantic categories) and open
    sync gaps (historical_gap vs current_tail_gap). NEVER deletes or modifies pending rows."""
    ts = float(now_ts if now_ts is not None else time.time())
    pending_items = []
    cat_counts = {}
    status_counts = {}
    raw_pending_total = 0

    def _classify_row(status_raw, reason_raw, rc):
        st_l = str(status_raw or 'pending').strip().lower()
        r_l = str(reason_raw or '').strip().lower()
        if st_l == 'time_anchor' or 'time' in r_l or 'divider' in r_l:
            cat = 'time_label_only'
        elif 'ui_toolbar' in r_l or 'control' in r_l or 'mention_fragment' in r_l:
            cat = 'ui_control_noise'
        elif st_l == 'partial' or 'split' in r_l or 'fragment' in r_l or 'edge' in r_l:
            cat = 'split_line_fragment'
        elif st_l == 'ambiguous' or 'ambig' in r_l or 'single_row' in r_l:
            cat = 'single_line_same_text_ambiguity'
        elif 'overlap' in r_l or 'anchor' in r_l or st_l == 'waiting_anchor':
            cat = 'insufficient_history_overlap'
        elif 'speaker' in r_l or 'unknown' in r_l or 'sender' in r_l:
            cat = 'unknown_speaker_identity'
        elif 'body' in r_l or 'empty' in r_l:
            cat = 'missing_message_body'
        elif 'bot' in r_l or 'dynamic' in r_l:
            cat = 'bot_dynamic_update'
        elif 'bridge' in r_l or 'gap' in r_l:
            cat = 'missing_history_bridge_page'
        else:
            cat = 'other_unanchored'
        return st_l, cat

    try:
        has_p = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending'").fetchone())
        has_pm = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_meta'").fetchone())
        has_pw = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name='pending_work'").fetchone())
        if has_p and has_pm:
            rows = db.execute(
                """SELECT p.room, coalesce(m.status,'pending'), coalesce(m.reason,''), m.first_seen,
                          coalesce(json_array_length(p.batch), 0)
                   FROM pending p
                   LEFT JOIN pending_meta m ON m.room=p.room AND m.batch=p.batch"""
            ).fetchall()
            raw_pending_total = len(rows)
            for rid, pst, prsn, pfs, rc in rows:
                st_l, cat = _classify_row(pst, prsn, int(rc or 0))
                status_counts[st_l] = status_counts.get(st_l, 0) + 1
                cat_counts[cat] = cat_counts.get(cat, 0) + 1
                pending_items.append({'room_id': rid, 'status': st_l, 'category': cat, 'candidate_rows': int(rc or 0), 'first_seen': pfs})
        elif has_pw:
            pw_cols = [r[1] for r in db.execute("PRAGMA table_info(pending_work)").fetchall()]
            for row in db.execute("SELECT * FROM pending_work").fetchall():
                rec = dict(zip(pw_cols, row))
                st_l, cat = _classify_row(rec.get('status'), rec.get('reason') or rec.get('note'), int(rec.get('candidate_rows') or 0))
                status_counts[st_l] = status_counts.get(st_l, 0) + 1
                cat_counts[cat] = cat_counts.get(cat, 0) + 1
                pending_items.append({'room_id': rec.get('room'), 'status': st_l, 'category': cat, 'candidate_rows': int(rec.get('candidate_rows') or 0), 'first_seen': rec.get('first_seen')})
            raw_pending_total = len(pending_items)
        elif has_p:
            for (rid, _b) in db.execute("SELECT room, batch FROM pending").fetchall():
                status_counts['pending'] = status_counts.get('pending', 0) + 1
                cat_counts['insufficient_history_overlap'] = cat_counts.get('insufficient_history_overlap', 0) + 1
                pending_items.append({'room_id': rid, 'status': 'pending', 'category': 'insufficient_history_overlap', 'candidate_rows': 0})
            raw_pending_total = len(pending_items)
    except sqlite3.Error:
        pass

    active_pending_work = sum(1 for x in pending_items if x.get('status') not in ('merged', 'duplicate', 'system_element', 'time_anchor'))

    gap_items = []
    hist_gaps = 0
    tail_gaps = 0
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_gaps'").fetchone():
            for gid, rid, st, rsn, st_at, lt_pos in db.execute(
                "SELECT id, room, state, reason, started_at, last_trusted_position FROM sync_gaps WHERE state != 'resolved'"
            ).fetchall():
                mx_row = db.execute("SELECT max(position) FROM context_events WHERE room=?", (rid,)).fetchone() if rid is not None else None
                mx_pos = int(mx_row[0]) if (mx_row and mx_row[0] is not None) else None
                age_s = (ts - float(st_at)) if st_at else 0.0
                is_hist = bool(
                    st in ('needs_recheck', 'unverified')
                    and age_s > 3600.0
                    and lt_pos is not None and mx_pos is not None and int(lt_pos) < int(mx_pos) - 3
                )
                gtype = 'historical_gap' if is_hist else 'current_tail_gap'
                if is_hist:
                    hist_gaps += 1
                else:
                    tail_gaps += 1
                gap_items.append({
                    'gap_id': gid, 'room_id': rid, 'state': st, 'reason': rsn,
                    'gap_class': gtype, 'last_trusted_position': lt_pos, 'latest_room_pos': mx_pos,
                })
    except sqlite3.Error:
        pass
    return {
        'pending_total': raw_pending_total,
        'pending_work_total': active_pending_work,
        'pending_status_counts': status_counts,
        'pending_categories': cat_counts,
        'pending_items': pending_items,
        'gaps_open_total': len(gap_items),
        'historical_gap_count': hist_gaps,
        'current_tail_gap_count': tail_gaps,
        'gap_items': gap_items,
    }


def get_control_center_status(db, *, platform='dingtalk', account_id=None, now_ts=None):
    """P1-02 & P1-03 (Build 4029): Complete status payload for the native macOS Auto-Reply Control Center,
    including clear Chinese explanations for account, session, chat bottom, input box, draft & execution gates."""
    account_id = _re_acct(db, account_id)
    ts = float(now_ts if now_ts is not None else time.time())
    if not _is_ro(db):
        install_execution_tables(db)
    pols = RP.list_all_policies(db, platform=platform, account_id=account_id)
    gpol = pols['global_policy']
    tasks_info = list_execution_tasks(db, limit=100)
    sc = tasks_info['state_counts']
    de_pol = DE.get_global_policy(db)
    wh = DE.evaluate_work_hours_state(de_pol, now_ts=ts)
    cost_sim = check_ai_cost_budget(db, is_simulated=True, platform=platform, account_id=account_id, now_ts=ts)
    cost_real = check_ai_cost_budget(db, is_simulated=False, platform=platform, account_id=account_id, now_ts=ts)
    pg_summary = classify_pending_and_gaps(db, now_ts=ts)

    # Read listener health snapshot safely via DingTalkAdapter (strictly desensitized; pick freshest between db_dir and v4_dir)
    listener_state = 'unknown'
    ro_st = {}
    hd = _load_freshest_health_dict()
    if hd:
        try:
            listener_state = str(hd.get('state') or 'unknown')
            ro_st = SS.DingTalkAdapter(db=db, health_dict=hd).collect_readonly_window_state(db=db, health_dict=hd, now_ts=ts)
        except Exception:
            ro_st = {}

    listener_ok = bool(ro_st.get('health_fresh')) and bool(ro_st.get('accessibility_trusted', True)) and bool(ro_st.get('external_disk_ok', True))
    acct_ok = bool(ro_st.get('account_verified'))
    sess_ok = bool(ro_st.get('session_evidence_verified'))
    bot_ok = bool(ro_st.get('bottom_evidence_trusted'))
    in_hist = bool(ro_st.get('in_history_browse_mode'))
    inp_ok = bool(ro_st.get('input_box_verified')) and bool(ro_st.get('input_box_empty')) and (not bool(ro_st.get('user_typing')))
    win_bound = bool(ro_st.get('window_bound', True))

    if not ro_st:
        listener_zh = '未检测到后台监听状态文件'
    elif not ro_st.get('health_fresh'):
        listener_zh = f"后台监听心跳已过期（{ro_st.get('heartbeat_age_sec')}秒前）"
    elif not ro_st.get('accessibility_trusted'):
        listener_zh = '辅助功能权限未授权，监听已暂停'
    elif not ro_st.get('external_disk_ok'):
        listener_zh = '外置磁盘或数据库校验异常'
    elif ro_st.get('window_minimized'):
        listener_zh = '后台监听正常（钉钉窗口当前已最小化）'
    elif ro_st.get('non_chat_page'):
        listener_zh = '后台监听正常（钉钉当前不在聊天页面）'
    else:
        listener_zh = '后台监听正常运行中'

    acct_src = str(ro_st.get('account_evidence_source') or 'unverified_missing_evidence')
    if acct_ok:
        account_zh = f"已确认当前账号（来源：{acct_src}）"
    elif acct_src == 'account_changed_reconfirm_required':
        account_zh = '需要人工确认：检测到账号可能已切换，已暂停自动执行'
    else:
        account_zh = '需要人工确认：无法核实当前登录账号，禁止自动执行'

    if sess_ok:
        session_zh = f"已确认当前会话（Room #{ro_st.get('active_room_id')}，同窗口绑定正常）"
    elif not win_bound:
        session_zh = '已暂停自动执行：检测到多个聊天窗口未唯一绑定目标窗口'
    elif ro_st.get('window_minimized'):
        session_zh = '未确认当前会话：钉钉窗口已最小化'
    elif ro_st.get('non_chat_page'):
        session_zh = '未确认当前会话：钉钉当前处于非聊天页面'
    else:
        session_zh = '未确认当前聊天会话'

    if bot_ok:
        bottom_zh = f"已确认位于聊天底部（可见末条事件 #{ro_st.get('visible_tail_event_id')} 与库最新一致）"
    elif in_hist:
        bottom_zh = '已暂停自动执行：当前正在浏览历史消息。'
    else:
        bottom_zh = '已暂停自动执行：无法确认当前位于聊天底部。'

    inp_state = str(ro_st.get('input_state') or 'unreadable_unknown')
    if inp_ok:
        input_zh = '输入框已确认安全（只读核实为空且未在输入）'
    elif ro_st.get('ime_composing'):
        input_zh = '已暂停自动执行：检测到正在使用输入法编辑。'
    elif ro_st.get('user_typing'):
        input_zh = '已暂停自动执行：检测到用户正在输入。'
    elif ro_st.get('input_box_verified') and not ro_st.get('input_box_empty'):
        input_zh = '已暂停自动执行：钉钉输入框已有未发送草稿内容。'
    else:
        input_zh = f'已暂停自动执行：输入框状态无法确认（{inp_state}）。'

    draft_ok_global = bool(de_pol.get('enable_draft_suggestion', True)) and (not de_pol.get('record_only')) and (not gpol.get('emergency_stop_active')) and (gpol.get('global_mode') not in ('listen_only', 'paused_all', 'smart_suggest'))
    draft_zh = '允许生成草稿（离线模拟/经授权云端）' if draft_ok_global else '已禁止生成草稿（全局策略、仅监听或急停限制）'

    block_reasons = []
    if gpol.get('emergency_stop_active'):
        block_reasons.append(f"全局紧急停止已激活（{gpol.get('emergency_stop_reason') or '用户手动停止'}）")
    if not draft_ok_global:
        block_reasons.append('当前全局策略禁止草稿生成')
    if gpol.get('global_mode') != 'scoped_auto_reply':
        block_reasons.append(f"当前运行模式为「{RP.GLOBAL_MODES.get(gpol['global_mode'], gpol['global_mode'])}」，未开放自动执行")
    if not acct_ok:
        block_reasons.append('需要人工确认：无法核实当前登录账号')
    if not sess_ok:
        block_reasons.append('当前聊天会话未确认或窗口不可见')
    if not bot_ok:
        block_reasons.append('当前正在浏览历史消息或无法确认聊天底部')
    if not inp_ok:
        block_reasons.append('输入框存在内容或状态未确认')
    if pols['authorized_room_count'] == 0:
        block_reasons.append('尚未对任何会话授权低风险模拟自动回复')

    auto_exec_zh = '满足模拟自动执行条件（真实发送锁定关闭）' if not block_reasons else ('已暂停自动执行：' + '；'.join(block_reasons[:3]))

    cd_rem = None
    active_cd_tid = ''
    for t in tasks_info['tasks']:
        if t.get('state') == 'COUNTDOWN' and t.get('countdown_until_ts') is not None:
            cd_rem = round(max(0.0, float(t['countdown_until_ts']) - ts), 1)
            active_cd_tid = str(t.get('task_id') or '')
            break

    dm_overview = {}
    try:
        import dm_modes
        dm_overview = dm_modes.compute_runtime_overview(db, hd)
    except Exception:
        dm_overview = {}

    return {
        'ok': True,
        'build_version': EXECUTION_BUILD_VERSION,
        'dm_runtime_overview': dm_overview,
        'compat_rule_version': 'dingtalk-ax-v4.34',
        'listener_state': listener_state,
        'listener_ok': listener_ok,
        'listener_status_zh': listener_zh,
        'account_verified': acct_ok,
        'account_evidence_source': acct_src,
        'account_status_zh': account_zh,
        'session_evidence_verified': sess_ok,
        'active_room_id': ro_st.get('active_room_id'),
        'session_status_zh': session_zh,
        'bottom_evidence_trusted': bot_ok,
        'in_history_browse_mode': in_hist,
        'bottom_status_zh': bottom_zh,
        'input_box_safe': inp_ok,
        'input_state': inp_state,
        'input_status_zh': input_zh,
        'draft_allowed': draft_ok_global,
        'draft_status_zh': draft_zh,
        'auto_exec_allowed': (len(block_reasons) == 0),
        'auto_exec_status_zh': auto_exec_zh,
        'require_manual_review_now': (len(block_reasons) > 0),
        'active_countdown_task_id': active_cd_tid,
        'active_countdown_remaining_sec': cd_rem,
        'simulation_mode_zh': '模拟运行模式（真实自动发送锁定关闭 · 真实发送 0 次）',
        'ai_service_mode': 'WandAPI（离线模拟已就绪，真实调用需人工确认）',
        'global_mode': gpol['global_mode'],
        'global_mode_label': RP.GLOBAL_MODES.get(gpol['global_mode'], gpol['global_mode']),
        'real_auto_send_enabled': False,
        'emergency_stop_active': bool(gpol.get('emergency_stop_active')),
        'emergency_stop_reason': str(gpol.get('emergency_stop_reason') or ''),
        'work_hours_state': wh,
        'authorized_room_count': pols['authorized_room_count'],
        'total_room_count': len(pols['rooms']),
        'waiting_task_count': int(sc.get('WAITING_BATCH', 0) + sc.get('COUNTDOWN', 0) + sc.get('READY_TO_EXECUTE', 0)),
        'generating_task_count': int(sc.get('GENERATING', 0)),
        'review_task_count': int(sc.get('REVIEW_REQUIRED', 0)),
        'blocked_task_count': int(sc.get('BLOCKED', 0)),
        'simulated_task_count': int(sc.get('SIMULATED', 0)),
        'cancelled_task_count': int(sc.get('CANCELLED', 0) + sc.get('MANUAL_TAKEOVER', 0)),
        'state_counts': sc,
        'pending_gap_summary': {
            'pending_total': pg_summary['pending_total'],
            'pending_categories': pg_summary['pending_categories'],
            'historical_gap_count': pg_summary['historical_gap_count'],
            'current_tail_gap_count': pg_summary['current_tail_gap_count'],
        },
        'global_policy': gpol,
        'cost_simulated': cost_sim,
        'cost_real': cost_real,
        'rooms': pols['rooms'],
        'contacts': pols['contacts'],
    }


def _load_freshest_health_dict():
    """S0-04 (Build 4030) + P0-02: Read the freshest consistent `.sync-health` across db_dir and V4_DIR
    (read-only, zero PII). Ranks by (snapshot_seq, heartbeat) when both files are within 2s so a
    lagging copy can never shadow a newer verified atomic snapshot."""
    cands = []
    try:
        cands.append(config.health_file(create_dir=False))
    except Exception:
        pass
    try:
        db_h = Path(config.db_path()).parent / '.sync-health'
        cands.append(db_h)
    except Exception:
        pass
    cands.append(V4_DIR / '.sync-health')
    parsed = []
    for p in cands:
        try:
            if p and p.is_file():
                d = json.loads(p.read_text(encoding='utf-8'))
                if isinstance(d, dict):
                    parsed.append(d)
        except Exception:
            continue
    if not parsed:
        return {}
    if len(parsed) == 1:
        return parsed[0]
    def _rank(d):
        hb = float(d.get('heartbeat') or 0.0)
        seq = int(d.get('snapshot_seq') or 0)
        ver = 1 if (d.get('account_verified') and d.get('live_account_verified') and d.get('session_verified')) else 0
        return (hb, seq, ver)
    # If two files have heartbeats within 1.5s, prefer higher snapshot_seq (atomic verified version), then verified flag.
    parsed.sort(key=_rank, reverse=True)
    a, b = parsed[0], parsed[1]
    hb_a = float(a.get('heartbeat') or 0.0)
    hb_b = float(b.get('heartbeat') or 0.0)
    seq_a = int(a.get('snapshot_seq') or 0)
    seq_b = int(b.get('snapshot_seq') or 0)
    if abs(hb_a - hb_b) <= 1.5 and seq_b > seq_a:
        return b
    return a


def evaluate_phase5_readiness(db, *, health_dict=None, app_plist_path=None, now_ts=None):
    """S0-04 (Build 4030): Strictly read-only 10-gate pre-Phase-5 controlled real-send readiness audit.
    NEVER mutates DB, NEVER unlocks real sending, NEVER emits PII/room titles/contact names."""
    import plistlib
    ts = float(now_ts if now_ts is not None else time.time())
    hd = dict(health_dict) if isinstance(health_dict, dict) else _load_freshest_health_dict()
    checks = []

    def _chk(code, title_zh, ok, detail=''):
        checks.append({'code': code, 'title_zh': title_zh, 'ok': bool(ok), 'detail': str(detail)})

    # 1. Database integrity & zero foreign key errors
    try:
        ic = str(db.execute("PRAGMA integrity_check").fetchone()[0])
        fk = len(db.execute("PRAGMA foreign_key_check").fetchall())
        _chk('db_integrity', '统一数据库完整性与外键零异常', ic == 'ok' and fk == 0, f'ic={ic}, fk={fk}')
    except sqlite3.Error as e:
        _chk('db_integrity', '统一数据库完整性与外键零异常', False, type(e).__name__)

    # 2. Hard safety lock still engaged (Phase 4 -> Phase 5 boundary)
    dt_lock = SS.DingTalkAdapter(db=db).submit_once({'task_id': 'readiness_probe'}, 'probe')
    lock_ok = (RP.REAL_AUTO_SEND_ENABLED is False) and (not dt_lock.get('ok')) and (dt_lock.get('real_send') is False)
    _chk('real_send_hard_locked', '真实自动发送硬锁仍默认关闭', lock_ok, f"flag={RP.REAL_AUTO_SEND_ENABLED}, adapter={dt_lock.get('code')}")

    # 3. Code & Policy Build version alignment
    try:
        import auto_sync as AS
        as_ver = str(getattr(AS, 'CODE_BUILD_VERSION', ''))
    except Exception:
        as_ver = ''
    ver_ok = (int(EXECUTION_BUILD_VERSION) >= 4030) and (as_ver == EXECUTION_BUILD_VERSION)
    _chk('code_build_version', f'代码与策略执行版本号对齐({EXECUTION_BUILD_VERSION})', ver_ok, f'exec={EXECUTION_BUILD_VERSION}, auto_sync={as_ver}')

    # 4. Formal App bundle version alignment (optional override path for isolated tests)
    plist_p = Path(app_plist_path) if app_plist_path else rp_config.APP_BUNDLE / 'Contents/Info.plist'
    if plist_p.is_file():
        try:
            pl = plistlib.loads(plist_p.read_bytes())
            app_ver = str(pl.get('CFBundleVersion') or '')
            app_bid = str(pl.get('CFBundleIdentifier') or '')
            _chk('app_bundle_parity', '正式应用版本与Bundle ID一致', app_ver == EXECUTION_BUILD_VERSION and app_bid == 'app.replypilot.desktop', f'app_ver={app_ver}, bid={app_bid}')
        except Exception as e:
            _chk('app_bundle_parity', '正式应用版本与Bundle ID一致', False, type(e).__name__)
    else:
        _chk('app_bundle_parity', '正式应用版本与Bundle ID一致', False, 'plist_missing')

    # 5. Live background listener freshness, version & accessibility
    hb = float(hd.get('heartbeat') or 0.0)
    hb_age = round(max(0.0, ts - hb), 1) if hb > 0 else 99999.0
    w_ver = str(hd.get('code_build_version') or '')
    acc_ok = str(hd.get('error') or '') != 'accessibility_not_trusted'
    list_ok = bool(hd) and (hb_age <= 30.0) and (w_ver == EXECUTION_BUILD_VERSION) and acc_ok and bool(hd.get('storage_ok', False))
    _chk('listener_live_build', '后台独立监听在线且版本一致', list_ok, f'worker_ver={w_ver}, hb_age={hb_age}s, acc_ok={acc_ok}')

    # 6. Diagnostic zero-PII privacy check
    forbidden_hit = [k for k in ('current_room_title', 'active_room_title', 'room_title', 'contact_name', 'body', 'draft_text', 'api_key') if k in hd]
    _chk('diagnostic_zero_pii', '诊断遥测文件零明文隐私泄露', len(forbidden_hit) == 0, f'forbidden_hits={forbidden_hit}')

    # 7. Real account binding verified (never bare default)
    acct_ok = False
    acct_src = 'missing'
    try:
        row = db.execute("SELECT value FROM sync_state WHERE key='verified_account_binding'").fetchone()
        if row and row[0]:
            b = json.loads(row[0])
            acct_ok = bool(b.get('verified')) and str(b.get('source') or '') not in ('', 'unverified_default_only', 'account_changed_reconfirm_required')
            acct_src = str(b.get('source') or 'unknown')
    except Exception:
        pass
    _chk('account_binding_verified', '当前登录账号显式绑定核实通过', acct_ok, f'source={acct_src}')

    # 8. Zero lingering temporary auto-reply authorizations before Phase 5 approval
    pols = RP.list_all_policies(db)
    auth_rooms = int(pols.get('authorized_room_count') or 0)
    _chk('zero_stale_room_auth', '无残留临时自动回复会话授权', auth_rooms == 0, f'authorized_room_count={auth_rooms}')

    # 9. Zero real messages sent & zero in-flight SUBMITTING tasks
    in_flight = 0
    real_sent = 0
    sim_done = 0
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_execution_tasks'").fetchone():
            in_flight = int(db.execute("SELECT count(*) FROM reply_execution_tasks WHERE state='SUBMITTING'").fetchone()[0] or 0)
            sim_done = int(db.execute("SELECT count(*) FROM reply_execution_tasks WHERE state='SIMULATED'").fetchone()[0] or 0)
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_execution_attempts'").fetchone():
            real_sent = int(db.execute("SELECT count(*) FROM reply_execution_attempts WHERE is_simulated=0 AND action_kind LIKE '%send%'").fetchone()[0] or 0)
    except sqlite3.Error:
        pass
    _chk('clean_execution_ledger', '零真实发送记录且无残留提交中任务', (in_flight == 0 and real_sent == 0), f'in_flight={in_flight}, real_sent={real_sent}, sim_done={sim_done}')

    # 10. Official DB proven natural SIMULATED closed-loop receipt exists
    sim_att = 0
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_execution_attempts'").fetchone():
            sim_att = int(db.execute("SELECT count(*) FROM reply_execution_attempts WHERE action_kind='simulate_send' AND outcome='simulated_ok'").fetchone()[0] or 0)
    except sqlite3.Error:
        pass
    _chk('simulated_closed_loop_proven', '正式库自然来信模拟闭环已留痕验证', sim_done >= 1 and sim_att >= 1, f'simulated_tasks={sim_done}, sim_receipts={sim_att}')

    passed = sum(1 for c in checks if c['ok'])
    return {
        'ok': (passed == len(checks)),
        'ready_for_phase5_entry': (passed == len(checks)),
        'real_auto_send_enabled': False,
        'build_version': EXECUTION_BUILD_VERSION,
        'passed': passed,
        'total': len(checks),
        'checks': checks,
    }


# ── CLI Entry Point for Native macOS Workbench UI (auto_reply_panel.inc & decision_panel.inc) ──

def _open_db_cli(db_path, read_only=False):
    p = Path(db_path)
    if not p.exists():
        print(json.dumps({'ok': False, 'error_code': 'db_missing', 'error': f'数据库文件不存在，已安全暂停：{p}'}, ensure_ascii=False))
        sys.exit(2)
    return config.open_unified_db(p, readonly=read_only, timeout=(5.0 if read_only else 10.0))


def main(argv=None):
    ap = argparse.ArgumentParser(description='信笺助手 4.0 回复执行管理器 CLI（Build 4034，模拟执行管理）')
    ap.add_argument('--db', default=None)
    ap.add_argument('--ro', action='store_true')
    sub = ap.add_subparsers(dest='cmd', required=True)

    sub.add_parser('status')
    sub.add_parser('get-policies')
    p_sg = sub.add_parser('set-global-policy')
    p_sg.add_argument('--json', required=True)
    p_sr = sub.add_parser('set-room-policy')
    p_sr.add_argument('--room-id', type=int, required=True)
    p_sr.add_argument('--mode', required=True)
    p_sr.add_argument('--note', default='')
    p_sc = sub.add_parser('set-contact-policy')
    p_sc.add_argument('--person-id', type=int, required=True)
    p_sc.add_argument('--role', required=True)
    p_sc.add_argument('--allow-auto', type=int, default=None)
    p_lt = sub.add_parser('list-tasks')
    p_lt.add_argument('--state', default='all')
    p_lt.add_argument('--room-id', type=int, default=None)
    p_lt.add_argument('--limit', type=int, default=100)
    p_tl = sub.add_parser('task-timeline')
    p_tl.add_argument('--task-id', required=True)
    p_es = sub.add_parser('emergency-stop')
    p_es.add_argument('--reason', default='用户点击工作台紧急停止')
    sub.add_parser('clear-emergency-stop')
    p_tk = sub.add_parser('takeover')
    p_tk.add_argument('--room-id', type=int, required=True)
    p_tk.add_argument('--mode', default='15m')
    p_tk.add_argument('--reason', default='工作台手动接管')
    p_ct = sub.add_parser('cancel-task')
    p_ct.add_argument('--task-id', required=True)
    p_ct.add_argument('--reason', default='用户取消任务')
    p_sim = sub.add_parser('simulate-decision')
    p_sim.add_argument('--room-id', type=int, required=True)
    p_sim.add_argument('--event-ids', default='')
    sub.add_parser('export-diagnostics')
    sub.add_parser('phase5-readiness')
    sub.add_parser('bg-tick')
    sub.add_parser('recover')

    args = ap.parse_args(argv)
    ro_cmds = {'status', 'get-policies', 'list-tasks', 'task-timeline', 'export-diagnostics', 'phase5-readiness'}
    con = _open_db_cli(args.db, read_only=(args.ro or args.cmd in ro_cmds))
    try:
        if args.cmd == 'status':
            out = get_control_center_status(con)
        elif args.cmd == 'get-policies':
            out = RP.list_all_policies(con)
        elif args.cmd == 'set-global-policy':
            out = RP.save_global_execution_policy(con, json.loads(args.json))
        elif args.cmd == 'set-room-policy':
            out = RP.set_room_execution_policy(con, args.room_id, mode=args.mode, note=args.note)
        elif args.cmd == 'set-contact-policy':
            out = RP.set_contact_execution_policy(con, args.person_id, role=args.role, allow_auto_reply=(None if args.allow_auto is None else bool(args.allow_auto)))
        elif args.cmd == 'list-tasks':
            out = list_execution_tasks(con, state=args.state, room_id=args.room_id, limit=args.limit)
        elif args.cmd == 'task-timeline':
            out = get_task_timeline(con, args.task_id)
        elif args.cmd == 'emergency-stop':
            out = trigger_emergency_stop(con, reason=args.reason)
        elif args.cmd == 'clear-emergency-stop':
            out = clear_emergency_stop(con)
        elif args.cmd == 'takeover':
            out = set_room_takeover_execution(con, args.room_id, mode=args.mode, reason=args.reason)
        elif args.cmd == 'cancel-task':
            out = cancel_execution_task(con, args.task_id, reason=args.reason)
        elif args.cmd == 'simulate-decision':
            eids = [int(x) for x in args.event_ids.split(',') if x.strip().isdigit()]
            if not eids:
                evs = DE._fetch_room_context_events(con, args.room_id, limit=1)
                eids = [evs[-1]['event_id']] if evs else []
            # P1-01 (Build 4028): Manual simulated execution ALSO obeys genuine countdown (`defer_countdown=True`)!
            out = run_simulated_execution(
                con, room_id=args.room_id, trigger_event_ids=eids,
                defer_countdown=True, skip_countdown_wait=False, actor='manual_sim_ui',
            )
        elif args.cmd == 'export-diagnostics':
            out = export_desensitized_diagnostics(con)
        elif args.cmd == 'phase5-readiness':
            out = evaluate_phase5_readiness(con)
        elif args.cmd == 'bg-tick':
            out = run_background_execution_tick(con)
        elif args.cmd == 'recover':
            out = recover_tasks_after_restart(con)
        else:
            out = {'ok': False, 'error': 'unknown_cmd'}
        print(json.dumps(out, ensure_ascii=False))
    finally:
        con.close()


if __name__ == '__main__':
    main()
