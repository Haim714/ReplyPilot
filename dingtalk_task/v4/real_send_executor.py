#!/usr/bin/env python3
"""
Phase 5 Round 2 Pre-Work (Build 4032 · P0-01..P0-07):
Hardened Real-Send Authorization System, Reply/Proactive Baseline Binding,
Post-Write Final Atomic Submit Gate, Crash-Safe Receipt State Machine,
Strict Post-Submit Reconciliation, Service Startup Boot-Session Lifecycle & Account Reconfirmation.

HARD INVARIANTS:
  - Phase 4 simulation permissions NEVER upgrade automatically to Phase 5 real-send permissions.
  - `real_manual_send_enabled` defaults to FALSE; `real_auto_send_enabled` remains HARD-LOCKED FALSE.
  - Post-write (`prepare_message`) -> pre-submit (`submit_once`) ALWAYS runs a full BEGIN IMMEDIATE
    revalidation gate (emergency stop, auth, takeover, self reply, peer follow-up, pending_work VIEW,
    live sync_gaps, incomplete batches, decision/draft validity, window/PID/account/confirmation).
  - Pre-submit durable receipt (`SUBMITTING` + pre-submit event/position/key baseline) MUST commit
    before ANY external `submit_once()` call; DB write failures NEVER silently succeed!
  - `OUTCOME_UNKNOWN` NEVER auto-retries and NEVER falsely matches pre-submit historical same-body events!
"""

import argparse
import base64
import hashlib
import json
import os
import sqlite3
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

V4_DIR = Path(__file__).resolve().parent
if str(V4_DIR) not in sys.path:
    sys.path.insert(0, str(V4_DIR))

import config
import decision_engine as DE
import dingtalk_send_adapter as DSA
import memory_engine as ME
import reply_execution as RE
import reply_policy as RP
import build_version as BV

PHASE5_BUILD_VERSION = BV.CODE_BUILD_VERSION
REAL_AUTO_SEND_HARD_LOCKED_R1 = True

FINAL_RECEIPT_STATUSES = {
    'CONFIRMED': '已创建确认，等待准备',
    'PREPARING': '正在核实目标与输入框',
    'PREPARED': '已安全写入输入框并完成回读校验',
    'SUBMITTING': '正在提交外部发送动作',
    'CONFIRMED_LOCAL': '已在钉钉聊天中确认发送记录',
    'DELIVERED': '平台已明确提供送达证据',
    'FAILED': '发送明确失败',
    'OUTCOME_UNKNOWN': '发送结果未知，请人工检查',
    'CANCELLED': '发送已取消',
    'BLOCKED': '安全检查未通过，已阻断',
    'MANUAL_ACTION_REQUIRED': '需要用户人工处理',
}

DEFAULT_REAL_SEND_POLICY = {
    'real_send_feature_available': True,
    'real_manual_send_enabled': False,     # DEFAULT OFF!
    'real_auto_send_enabled': False,       # HARD LOCKED OFF!
    'real_send_authorized_rooms': [],      # Explicit room_ids ONLY (ZERO inherited from simulation!)
    'real_send_authorized_contacts': [],
    'real_send_daily_limit': 20,
    'real_send_emergency_stop': False,
    'real_send_emergency_reason': '',
    'real_send_emergency_at': None,
    'allow_enter_fallback': False,
}


def _is_ro(db):
    try:
        r = db.execute("PRAGMA query_only").fetchone()
        return bool(r and int(r[0]) == 1)
    except sqlite3.Error:
        return True


class _AtomicClaimAbort(Exception):
    def __init__(self, code, status, reason_zh):
        self.code = code
        self.status = status
        self.reason_zh = reason_zh
        super().__init__(code)


def _run_tx_immediate(db, fn):
    if db.in_transaction:
        db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        res = fn()
        db.commit()
        return res
    except _AtomicClaimAbort as ab:
        try:
            db.rollback()
        except sqlite3.Error:
            pass
        return False, ab.code, ab.status, ab.reason_zh
    except Exception:
        try:
            db.rollback()
        except sqlite3.Error:
            pass
        raise


def _ensure_col(db, table, col, ddl):
    cols = {r[1] for r in db.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def install_phase5_tables(db):
    """P0-12 & Build 4032: Strictly additive schema extension & safe column migrations (zero data loss)."""
    if _is_ro(db):
        return
    RE.install_execution_tables(db)
    with db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS real_send_policies(
                id INTEGER PRIMARY KEY,
                platform TEXT NOT NULL DEFAULT 'dingtalk',
                account_id TEXT NOT NULL DEFAULT 'default',
                policy_json TEXT NOT NULL DEFAULT '{}',
                boot_session_id TEXT NOT NULL DEFAULT '',
                version_no INTEGER NOT NULL DEFAULT 1,
                updated_by TEXT NOT NULL DEFAULT 'system',
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(platform, account_id)
            )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS real_send_authorizations(
                id INTEGER PRIMARY KEY,
                confirmation_id TEXT NOT NULL UNIQUE,
                platform TEXT NOT NULL DEFAULT 'dingtalk',
                account_id TEXT NOT NULL DEFAULT 'default',
                room_id INTEGER NOT NULL,
                room_kind TEXT NOT NULL DEFAULT 'direct',
                person_id INTEGER,
                trigger_event_ids_json TEXT NOT NULL DEFAULT '[]',
                decision_id INTEGER,
                mode TEXT NOT NULL DEFAULT 'manual_confirmed',
                body_hash TEXT NOT NULL,
                body_len INTEGER NOT NULL DEFAULT 0,
                body_safe_summary TEXT NOT NULL DEFAULT '',
                draft_version TEXT NOT NULL DEFAULT '',
                boot_session_id TEXT NOT NULL DEFAULT '',
                confirmed_by TEXT NOT NULL DEFAULT 'user',
                confirmed_at_ts REAL NOT NULL,
                expires_at_ts REAL NOT NULL,
                max_uses INTEGER NOT NULL DEFAULT 1,
                use_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                consumed_task_id TEXT,
                invalidate_reason TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_rsa_room_status ON real_send_authorizations(room_id, status)")
        db.execute(
            """CREATE TABLE IF NOT EXISTS real_send_receipts(
                id INTEGER PRIMARY KEY,
                receipt_id TEXT NOT NULL UNIQUE,
                task_id TEXT NOT NULL UNIQUE,
                confirmation_id TEXT NOT NULL,
                platform TEXT NOT NULL DEFAULT 'dingtalk',
                account_id TEXT NOT NULL DEFAULT 'default',
                room_id INTEGER NOT NULL,
                room_kind TEXT NOT NULL DEFAULT 'direct',
                person_id INTEGER,
                trigger_event_ids_json TEXT NOT NULL DEFAULT '[]',
                decision_id INTEGER,
                reply_kind TEXT NOT NULL DEFAULT 'manual_confirmed',
                is_simulated INTEGER NOT NULL DEFAULT 0,
                body_hash TEXT NOT NULL,
                body_len INTEGER NOT NULL DEFAULT 0,
                body_safe_summary TEXT NOT NULL DEFAULT '',
                draft_version TEXT NOT NULL DEFAULT '',
                submitted_at_ts REAL,
                final_status TEXT NOT NULL,
                platform_message_key TEXT DEFAULT '',
                self_event_id INTEGER,
                submit_method TEXT DEFAULT '',
                anomaly INTEGER NOT NULL DEFAULT 0,
                anomaly_reason TEXT DEFAULT '',
                needs_manual_check INTEGER NOT NULL DEFAULT 0,
                status_detail_zh TEXT DEFAULT '',
                timeline_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_rsr_room_status ON real_send_receipts(room_id, final_status)")
        db.execute(
            """CREATE TABLE IF NOT EXISTS real_send_reconciliation(
                id INTEGER PRIMARY KEY,
                receipt_id TEXT NOT NULL,
                room_id INTEGER NOT NULL,
                prev_status TEXT NOT NULL,
                new_status TEXT NOT NULL,
                matched_self_event_id INTEGER,
                note_zh TEXT NOT NULL DEFAULT '',
                checked_by TEXT NOT NULL DEFAULT 'system',
                checked_at_ts REAL NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        # Build 4032 Additive Columns (P0-02, P0-03, P0-04, P0-05)
        for col, ddl in (
            ('send_intent', "TEXT NOT NULL DEFAULT 'proactive_new'"),
            ('baseline_event_id', "INTEGER NOT NULL DEFAULT 0"),
            ('baseline_position', "INTEGER"),
            ('baseline_message_key', "TEXT DEFAULT ''"),
            ('context_version', "TEXT DEFAULT ''"),
            ('batch_id', "TEXT DEFAULT ''"),
            ('draft_id', "TEXT DEFAULT ''"),
            ('reply_intent_key', "TEXT DEFAULT ''"),
            ('bound_window_number', "INTEGER NOT NULL DEFAULT 0"),
            ('bound_dingtalk_pid', "INTEGER NOT NULL DEFAULT 0"),
            ('baseline_was_empty', "INTEGER NOT NULL DEFAULT 0"),
        ):
            _ensure_col(db, 'real_send_authorizations', col, ddl)
        for col, ddl in (
            ('send_intent', "TEXT NOT NULL DEFAULT 'proactive_new'"),
            ('pre_max_event_id', "INTEGER NOT NULL DEFAULT 0"),
            ('pre_max_position', "INTEGER"),
            ('pre_max_message_key', "TEXT DEFAULT ''"),
            ('pre_tail_seq_json', "TEXT DEFAULT '[]'"),
            ('reply_intent_key', "TEXT DEFAULT ''"),
            ('bound_window_number', "INTEGER NOT NULL DEFAULT 0"),
            ('bound_dingtalk_pid', "INTEGER NOT NULL DEFAULT 0"),
            ('context_version', "TEXT DEFAULT ''"),
            ('composer_restored', "INTEGER NOT NULL DEFAULT 0"),
        ):
            _ensure_col(db, 'real_send_receipts', col, ddl)
        db.execute("CREATE INDEX IF NOT EXISTS idx_rsr_intent ON real_send_receipts(reply_intent_key, final_status)")


def compute_reply_intent_key(*, platform='dingtalk', account_id=None, room_id=0, trigger_event_ids=None, body='', send_intent='proactive_new'):
    """P0-04 (#9, #10) & P1-02: Deduplicate concurrent or repeated confirmations for the exact same reply task."""
    import account_guard as _ag
    eff_acct = _ag.assert_valid_account_uuid(account_id) if account_id is not None else _ag.resolve_db_account_id(None, None, allow_legacy_default=False)
    eids = sorted({int(x) for x in (trigger_event_ids or [])})
    if not eids:
        return ''
    raw = f"{platform}|{eff_acct}|{int(room_id)}|{send_intent}|{eids}|{DSA.message_text_hash(body)}"
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]


def _capture_room_tail_baseline(db, room_id):
    """P0-02 & P0-05: Capture exact room tail baseline (max_event_id, max_position, max_message_key, recent sequence)."""
    rid = int(room_id)
    r = db.execute(
        "SELECT id, position, coalesce(message_key,'') FROM context_events WHERE room=? ORDER BY position DESC, id DESC LIMIT 1",
        (rid,),
    ).fetchone()
    seq_rows = db.execute(
        "SELECT id, position, direction, coalesce(message_key,'') FROM context_events WHERE room=? ORDER BY position DESC, id DESC LIMIT 5",
        (rid,),
    ).fetchall()
    max_id_all = db.execute("SELECT coalesce(max(id),0) FROM events WHERE room=?", (rid,)).fetchone()[0]
    return {
        'max_event_id': max(int(r[0]) if r else 0, int(max_id_all or 0)),
        'max_position': (int(r[1]) if (r and r[1] is not None) else None),
        'max_message_key': (str(r[2] or '') if r else ''),
        'tail_seq': [[int(x[0]), x[1], str(x[2]), str(x[3])] for x in reversed(seq_rows)],
    }


def rotate_boot_session_on_restart(db, *, platform='dingtalk', account_id=None, actor='restart'):
    account_id = _resolve_acct(db, account_id)
    """P0-06: Rotate boot_session_id on REAL service startup so unused old confirmations auto-invalidate!"""
    if _is_ro(db):
        return {'ok': False, 'error_code': 'db_read_only'}
    install_phase5_tables(db)
    new_boot = f"boot-{int(time.time())}-{uuid.uuid4().hex[:8]}"
    ts = time.time()

    def _do():
        cur = get_real_send_policy(db, platform=platform, account_id=account_id)
        p_clean = {k: cur[k] for k in DEFAULT_REAL_SEND_POLICY.keys() if k in cur}
        p_clean['real_auto_send_enabled'] = False
        db.execute(
            """INSERT INTO real_send_policies(platform, account_id, policy_json, boot_session_id, version_no, updated_by, updated_at)
               VALUES (?,?,?,?,1,?,CURRENT_TIMESTAMP)
               ON CONFLICT(platform, account_id) DO UPDATE SET
                   boot_session_id=excluded.boot_session_id,
                   version_no=real_send_policies.version_no+1,
                   updated_by=excluded.updated_by, updated_at=CURRENT_TIMESTAMP""",
            (platform, account_id, json.dumps(p_clean, ensure_ascii=False), new_boot, actor),
        )
        c = db.execute(
            """UPDATE real_send_authorizations
               SET status='invalidated', invalidate_reason='invalidated_on_restart', updated_at=CURRENT_TIMESTAMP
               WHERE platform=? AND account_id=? AND status='pending' AND boot_session_id!=?""",
            (platform, account_id, new_boot),
        )
        if platform=='dingtalk' and account_id==_resolve_acct(db):
            import personal_rules as dm
            dm.rebind_on_restart(db,cur,new_boot,ts)
        return c.rowcount

    inv_n = _run_tx_immediate(db, _do)
    return {'ok': True, 'boot_session_id': new_boot, 'invalidated_confirmations': inv_n, 'ts': round(ts, 2)}


def recover_real_send_tasks_on_restart(db, *, actor='service_restart_recovery'):
    """P0-04 (#3, #4, #5): On startup, convert any crashed `SUBMITTING` receipts to `OUTCOME_UNKNOWN`
    (NEVER auto-retried!) and any interrupted `PREPARING`/`PREPARED` receipts to `CANCELLED`."""
    if _is_ro(db):
        return {'ok': False, 'error_code': 'db_read_only'}
    install_phase5_tables(db)
    ts = time.time()

    def _do():
        sub_rows = db.execute(
            "SELECT receipt_id, room_id FROM real_send_receipts WHERE final_status='SUBMITTING'"
        ).fetchall()
        unk_n = 0
        for rec_id, rid in sub_rows:
            db.execute(
                """UPDATE real_send_receipts
                   SET final_status='OUTCOME_UNKNOWN', anomaly=1, anomaly_reason='crash_during_submitting',
                       needs_manual_check=1,
                       status_detail_zh='进程异常重启前正处于提交阶段，外部结果未知，严禁自动重发（请对账或人工核查）',
                       updated_at=CURRENT_TIMESTAMP
                   WHERE receipt_id=? AND final_status='SUBMITTING'""",
                (rec_id,),
            )
            db.execute(
                """INSERT INTO real_send_reconciliation(receipt_id, room_id, prev_status, new_status, matched_self_event_id, note_zh, checked_by, checked_at_ts)
                   VALUES (?,?,'SUBMITTING','OUTCOME_UNKNOWN',NULL,'重启恢复发现遗留SUBMITTING记录，转为OUTCOME_UNKNOWN严禁自动重发',?,?)""",
                (rec_id, int(rid), actor, ts),
            )
            unk_n += 1
        prep_n = db.execute(
            """UPDATE real_send_receipts
               SET final_status='CANCELLED', anomaly=1, anomaly_reason='interrupted_before_submit',
                   status_detail_zh='进程重启前尚未提交，已安全取消', updated_at=CURRENT_TIMESTAMP
               WHERE final_status IN ('CONFIRMED','PREPARING','PREPARED')"""
        ).rowcount
        return unk_n, prep_n

    unk_n, prep_n = _run_tx_immediate(db, _do)
    return {'ok': True, 'recovered_outcome_unknown': unk_n, 'cancelled_pre_submit': prep_n}


def on_service_startup(db, *, service_pid=None, dingtalk_pid=None, platform='dingtalk', account_id=None):
    account_id = _resolve_acct(db, account_id)
    """P0-06 & P0-07: Official background listener daemon startup lifecycle hook (called ONCE per
    service process boot, NEVER on ordinary CLI reads!).
    1. Rotates `boot_session_id` and invalidates unused old confirmations;
    2. Recovers crashed `SUBMITTING` receipts to `OUTCOME_UNKNOWN`;
    3. Compatibly migrates existing `verified_account_binding` to include PID/expiry metadata."""
    if _is_ro(db):
        return {'ok': False, 'error_code': 'db_read_only'}
    install_phase5_tables(db)
    rot = rotate_boot_session_on_restart(db, platform=platform, account_id=account_id, actor=f'service_boot:{service_pid or os.getpid()}')
    rec = recover_real_send_tasks_on_restart(db, actor=f'service_boot:{service_pid or os.getpid()}')
    mig = migrate_account_binding_compat(db, observed_dingtalk_pid=dingtalk_pid)
    return {
        'ok': True,
        'boot_session_id': rot.get('boot_session_id'),
        'invalidated_confirmations': rot.get('invalidated_confirmations', 0),
        'recovered_outcome_unknown': rec.get('recovered_outcome_unknown', 0),
        'cancelled_pre_submit': rec.get('cancelled_pre_submit', 0),
        'account_binding_migrated': mig.get('migrated', False),
    }


def migrate_account_binding_compat(db, *, observed_dingtalk_pid=None, default_ttl_sec=7 * 86400.0):
    """P0-07: Compatibly upgrade legacy `verified_account_binding` records lacking PID/expiry
    without wiping existing user confirmation or touching TCC."""
    if _is_ro(db):
        return {'ok': False, 'migrated': False}
    try:
        row = db.execute("SELECT value FROM sync_state WHERE key='verified_account_binding'").fetchone()
    except sqlite3.Error:
        return {'ok': False, 'migrated': False}
    if not row or not row[0]:
        return {'ok': True, 'migrated': False, 'reason': 'no_binding'}
    try:
        b = json.loads(row[0])
    except (ValueError, TypeError):
        return {'ok': False, 'migrated': False}
    if not isinstance(b, dict) or not b.get('verified'):
        return {'ok': True, 'migrated': False}
    changed = False
    now_t = time.time()
    if 'verified_ts' not in b or b.get('verified_ts') is None:
        b['verified_ts'] = round(now_t, 2)
        changed = True
    if 'expires_at_ts' not in b or b.get('expires_at_ts') is None:
        b['expires_at_ts'] = round(float(b['verified_ts']) + float(default_ttl_sec), 2)
        changed = True
    if ('dingtalk_pid' not in b or not b.get('dingtalk_pid')) and observed_dingtalk_pid and int(observed_dingtalk_pid) > 0:
        b['dingtalk_pid'] = int(observed_dingtalk_pid)
        changed = True
    if 'pid_auxiliary_only' not in b:
        b['pid_auxiliary_only'] = True
        changed = True
    if changed:
        with db:
            db.execute("INSERT OR REPLACE INTO sync_state(key,value) VALUES('verified_account_binding',?)", (json.dumps(b, ensure_ascii=False),))
    return {'ok': True, 'migrated': changed, 'binding': b}


def _resolve_acct(db, account_id=None):
    import account_guard as _ag
    return _ag.resolve_db_account_id(db, account_id)


def _registry_global_stop(db):
    """Task 7.1 (T15): Check independent registry-level global emergency stop for this DB's root
    or active account_context so switching accounts NEVER clears global emergency stop."""
    try:
        import account_context as _actx
        import account_registry as _areg
        import account_storage as _astor
        eff_root = None
        if db is not None:
            row = db.execute('PRAGMA database_list').fetchone()
            if row and row[2]:
                eff_root = _astor._infer_base_root_for_db(Path(row[2]))
        if eff_root is None:
            cur = _actx.current_context()
            if cur is not None:
                eff_root = cur.base_root
        if eff_root is not None and _areg.registry_exists(eff_root):
            return _areg.get_global_emergency_stop(base_root=eff_root)
    except Exception:
        pass
    return {'active': False, 'reason': '', 'at': ''}


def get_real_send_policy(db, *, platform='dingtalk', account_id=None):
    account_id = _resolve_acct(db, account_id)
    out = json.loads(json.dumps(DEFAULT_REAL_SEND_POLICY))
    boot_id = 'boot-default'
    ver = 1
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='real_send_policies'").fetchone():
            r = db.execute(
                "SELECT policy_json, boot_session_id, version_no FROM real_send_policies WHERE platform=? AND account_id=?",
                (platform, account_id),
            ).fetchone()
            if r and r[0]:
                loaded = json.loads(r[0])
                if isinstance(loaded, dict):
                    out.update(loaded)
                boot_id = str(r[1] or 'boot-default')
                ver = int(r[2] or 1)
    except (sqlite3.Error, ValueError):
        pass
    gstop = _registry_global_stop(db)
    if gstop.get('active'):
        out['real_send_emergency_stop'] = True
        out['real_manual_send_enabled'] = False
        out['real_auto_send_enabled'] = False
        out['real_send_emergency_reason'] = gstop.get('reason') or out.get('real_send_emergency_reason') or '全局紧急停止生效中'
    out['real_auto_send_enabled'] = False
    out['real_send_authorized_rooms'] = sorted({int(x) for x in (out.get('real_send_authorized_rooms') or [])})
    out['real_send_authorized_contacts'] = sorted({int(x) for x in (out.get('real_send_authorized_contacts') or [])})
    out['boot_session_id'] = boot_id
    out['version_no'] = ver
    return out


def save_real_send_policy(db, patch, *, platform='dingtalk', account_id=None, actor='user', _locked=False):
    account_id = _resolve_acct(db, account_id)
    if _is_ro(db):
        return {'ok': False, 'error_code': 'db_read_only', 'error': '数据库处于只读保护状态，无法修改真实发送策略'}
    if _locked and not db.in_transaction:
        raise ValueError('missing transaction')
    if not _locked:
        install_phase5_tables(db)
    p = dict(patch or {})
    if p.get('real_auto_send_enabled') is True:
        return {
            'ok': False, 'error_code': 'real_auto_send_locked_in_phase5_r1',
            'error': '当前阶段严禁开启无人值守真实自动发送，仅开放人工二次确认发送',
            'real_auto_send_enabled': False,
        }
    cur = get_real_send_policy(db, platform=platform, account_id=account_id)
    boot_id = cur.get('boot_session_id') or f"boot-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    merged = {k: cur.get(k, DEFAULT_REAL_SEND_POLICY[k]) for k in DEFAULT_REAL_SEND_POLICY.keys()}
    for k, v in p.items():
        if k in DEFAULT_REAL_SEND_POLICY:
            merged[k] = v
    merged['real_auto_send_enabled'] = False
    merged['real_send_authorized_rooms'] = sorted({int(x) for x in (merged.get('real_send_authorized_rooms') or [])})
    merged['real_send_authorized_contacts'] = sorted({int(x) for x in (merged.get('real_send_authorized_contacts') or [])})
    merged['real_send_daily_limit'] = max(1, min(200, int(merged.get('real_send_daily_limit', 20))))

    def _do():
        db.execute(
            """INSERT INTO real_send_policies(platform, account_id, policy_json, boot_session_id, version_no, updated_by, updated_at)
               VALUES (?,?,?,?,1,?,CURRENT_TIMESTAMP)
               ON CONFLICT(platform, account_id) DO UPDATE SET
                   policy_json=excluded.policy_json,
                   boot_session_id=CASE WHEN real_send_policies.boot_session_id='' THEN excluded.boot_session_id ELSE real_send_policies.boot_session_id END,
                   version_no=real_send_policies.version_no+1,
                   updated_by=excluded.updated_by, updated_at=CURRENT_TIMESTAMP""",
            (platform, account_id, json.dumps(merged, ensure_ascii=False), boot_id, actor),
        )

    if _locked:
        _do()
    else:
        _run_tx_immediate(db, _do)
    return {'ok': True, 'policy': get_real_send_policy(db, platform=platform, account_id=account_id)}


def trigger_real_send_emergency_stop(db, reason='用户点击紧急停止真实发送', *, platform='dingtalk', account_id=None, actor='user', now_ts=None):
    account_id = _resolve_acct(db, account_id)
    if _is_ro(db):
        return {'ok': False, 'error_code': 'db_read_only', 'error': '数据库只读保护状态，无法激活真实发送紧急停止'}
    install_phase5_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    res_p = save_real_send_policy(
        db,
        {'real_send_emergency_stop': True, 'real_send_emergency_reason': str(reason), 'real_send_emergency_at': round(ts, 2), 'real_manual_send_enabled': False},
        platform=platform, account_id=account_id, actor=actor,
    )
    if not res_p.get('ok'):
        return res_p
    inv = _run_tx_immediate(db, lambda: db.execute(
        "UPDATE real_send_authorizations SET status='cancelled', invalidate_reason=?, updated_at=CURRENT_TIMESTAMP WHERE platform=? AND account_id=? AND status='pending'",
        (f'emergency_stop:{reason}', platform, account_id),
    ).rowcount)
    RE.trigger_emergency_stop(db, reason=f'真实发送急停联动：{reason}', platform=platform, account_id=account_id, actor=actor, now_ts=ts)
    return {'ok': True, 'real_send_emergency_stop': True, 'invalidated_confirmations': inv}


def clear_real_send_emergency_stop(db, *, platform='dingtalk', account_id=None, actor='user'):
    account_id = _resolve_acct(db, account_id)
    if _is_ro(db):
        return {'ok': False, 'error_code': 'db_read_only', 'error': '数据库只读保护状态'}
    if _registry_global_stop(db).get('active'):
        return {'ok': False, 'error_code': 'global_emergency_stop_active', 'error': '全局紧急停止仍处于激活状态，请先在全局安全控制中解除'}
    install_phase5_tables(db)
    return save_real_send_policy(
        db,
        {'real_send_emergency_stop': False, 'real_send_emergency_reason': '', 'real_send_emergency_at': None},
        platform=platform, account_id=account_id, actor=actor,
    )


def _validate_trigger_events_strict(db, room_id, trigger_event_ids, *, person_id=None, platform='dingtalk', account_id=None):
    account_id = _resolve_acct(db, account_id)
    """P0-01 (Build 4033 · S01-S04): Strictly validate EVERY trigger_event_id:
      - S01: Event MUST exist in canonical `context_events` (non-quarantined, non-deleted);
      - S02: Event's room, platform, and account_id MUST match target;
      - S03: Event's direction MUST be `'other'` (never `'self'`/`'time'`/`'system'`);
      - S04: Author's resolved person MUST be verified and match `person_id` when specified."""
    rid = int(room_id)
    eids = sorted({int(x) for x in (trigger_event_ids or [])})
    if not eids:
        return True, 'ok', 'OK', ''
    for eid in eids:
        row = db.execute(
            """SELECT e.id, e.room, e.direction, e.author,
                      coalesce(c.platform,'dingtalk'), coalesce(c.account_id,''),
                      coalesce(i.sender_type,''), coalesce(l.person_id, i.person)
               FROM context_events e
               JOIN conversations c ON c.id=e.room
               LEFT JOIN identities i ON i.id=e.author
               LEFT JOIN identity_links l ON l.identity_id=e.author
               WHERE e.id=?""",
            (int(eid),),
        ).fetchone()
        if not row:
            return False, 'trigger_event_not_found', 'BLOCKED', f'触发消息 #{eid} 不存在或已被排除，禁止发送'
        ev_room = int(row[1])
        ev_dir = str(row[2] or '')
        ev_plat = str(row[4] or 'dingtalk')
        ev_acct = str(row[5] or '')
        ev_stype = str(row[6] or '')
        ev_pid = int(row[7]) if row[7] is not None else None
        if ev_plat != str(platform) or ev_acct != str(account_id):
            return False, 'trigger_event_account_mismatch', 'BLOCKED', f'触发消息 #{eid} 所属平台或账号与目标不一致，禁止发送'
        if ev_room != rid:
            return False, 'trigger_event_room_mismatch', 'BLOCKED', f'触发消息 #{eid} 属于会话 #{ev_room} 而非目标会话 #{rid}，禁止跨会话触发发送'
        if ev_dir != 'other':
            return False, 'trigger_event_not_peer_message', 'BLOCKED', f'触发消息 #{eid} 方向为 {ev_dir}（非对方来信），禁止使用本人或系统消息触发回复'
        if ev_stype in ('bot', 'system'):
            return False, 'trigger_event_non_human_sender', 'BLOCKED', f'触发消息 #{eid} 发言人类型为 {ev_stype}，禁止作为真人回复触发依据'
        if person_id is not None:
            if ev_pid is None:
                return False, 'trigger_speaker_unverified', 'BLOCKED', f'触发消息 #{eid} 发言人身份尚未可靠归属，请转人工核对'
            if ev_pid != int(person_id):
                return False, 'trigger_speaker_person_mismatch', 'BLOCKED', f'触发消息 #{eid} 实际发言人（#{ev_pid}）与确认目标联系人（#{int(person_id)}）不一致，禁止发送'
    return True, 'ok', 'OK', ''


def create_manual_confirmation(
    db, *, room_id, body, person_id=None, trigger_event_ids=None, decision_id=None,
    draft_id='', draft_version='', context_version='', batch_id='',
    send_intent=None, is_ai_reply=False, bound_window_number=0, bound_dingtalk_pid=0,
    mode='manual_confirmed', ttl_sec=120.0,
    platform='dingtalk', account_id=None, actor='user', now_ts=None,
):
    if mode not in ('manual_confirmed', 'single_test'):
        return {'ok': False, 'error_code': 'invalid_mode', 'error': '人工确认不接受自动发送模式'}
    return _issue_send_token(**locals())


def _issue_send_token(
    db, *, room_id, body, person_id=None, trigger_event_ids=None, decision_id=None,
    draft_id='', draft_version='', context_version='', batch_id='',
    send_intent=None, is_ai_reply=False, bound_window_number=0, bound_dingtalk_pid=0,
    mode, ttl_sec=120.0, platform='dingtalk', account_id=None, actor, now_ts=None,
):
    account_id = _resolve_acct(db, account_id)
    """P0-02 & P0-06 (Build 4032): Create explicit single-use confirmation distinguishing:
      - `proactive_new`: records baseline room tail (max_event_id, max_position, max_message_key);
      - `reply_to_message`: REQUIRES non-empty `trigger_event_ids` (and `decision_id` if `is_ai_reply=True`)."""
    if _is_ro(db):
        return {'ok': False, 'error_code': 'db_read_only', 'error': '数据库只读保护状态，无法创建发送确认'}
    install_phase5_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    norm_b = DSA.normalize_message_text(body)
    if not norm_b:
        return {'ok': False, 'error_code': 'empty_body', 'error': '发送正文不能为空'}
    if mode == 'scoped_ack':
        import scoped_reply
        if (not context_version or actor != 'scoped_reply' or not is_ai_reply or not draft_id
                or not trigger_event_ids or not person_id or not bound_window_number or not bound_dingtalk_pid
                or not scoped_reply.active(db)):
            return {'ok': False, 'error_code': 'scoped_grant_required'}
    elif mode not in ('manual_confirmed', 'single_test'):
        return {'ok': False, 'error_code': 'invalid_mode', 'error': '当前阶段仅允许 manual_confirmed 或 single_test 确认模式'}

    eids = sorted({int(x) for x in (trigger_event_ids or [])})
    eff_intent = str(send_intent or ('reply_to_message' if eids else 'proactive_new')).strip()
    if eff_intent not in ('proactive_new', 'reply_to_message'):
        return {'ok': False, 'error_code': 'invalid_send_intent', 'error': f'无效发送意图：{eff_intent}'}
    if eff_intent == 'reply_to_message' and not eids:
        return {'ok': False, 'error_code': 'missing_trigger_events_for_reply', 'error': '回复已有消息必须绑定触发消息编号（trigger_event_ids），不得省略绕过安全检查'}
    if eff_intent == 'reply_to_message' and is_ai_reply and (decision_id is None or str(decision_id).strip() == ''):
        return {'ok': False, 'error_code': 'missing_decision_for_ai_reply', 'error': 'AI 回复任务必须绑定有效决策编号（decision_id）'}

    rid = int(room_id)
    c_row = db.execute(
        "SELECT id, kind, platform, account_id, coalesce(identity_status,'confirmed') FROM conversations WHERE id=?",
        (rid,),
    ).fetchone()
    if not c_row:
        return {'ok': False, 'error_code': 'room_not_found', 'error': f'目标会话 #{rid} 不存在'}
    if str(c_row[4]) in ('conflict', 'unconfirmed'):
        return {'ok': False, 'error_code': 'room_identity_unconfirmed', 'error': '目标会话存在同名冲突或身份未确认，禁止创建真实发送确认'}
    if str(c_row[2] or 'dingtalk') != str(platform) or str(c_row[3] or '') != str(account_id):
        return {'ok': False, 'error_code': 'room_platform_account_mismatch', 'error': '目标会话所属平台或账号与当前确认不一致，禁止创建确认'}
    rk = str(c_row[1] or 'unknown')

    # P0-01 (Build 4033 · S01-S04): Validate every trigger event & speaker identity BEFORE creating confirmation!
    if eids:
        ok_t, t_code, _t_st, t_why = _validate_trigger_events_strict(
            db, rid, eids, person_id=person_id, platform=platform, account_id=account_id,
        )
        if not ok_t:
            return {'ok': False, 'error_code': t_code, 'error': t_why}

    rpol = get_real_send_policy(db, platform=platform, account_id=account_id)
    if rpol.get('real_send_emergency_stop'):
        return {'ok': False, 'error_code': 'real_send_emergency_stop', 'error': '真实发送紧急停止已激活，禁止创建确认'}
    if not rpol.get('real_manual_send_enabled'):
        return {'ok': False, 'error_code': 'real_manual_send_disabled', 'error': '真实人工确认发送开关当前处于关闭状态，请先在发送管理中显式开启'}
    if rid not in set(rpol.get('real_send_authorized_rooms') or []):
        return {'ok': False, 'error_code': 'room_not_authorized_for_real_send', 'error': '当前会话未在真实发送授权列表中（模拟授权不会自动继承为真实发送权限）'}

    base = _capture_room_tail_baseline(db, rid)
    base_was_empty = 1 if int(base['max_event_id'] or 0) == 0 else 0
    cid = f"CONF-{rid}-{int(ts)}-{uuid.uuid4().hex[:8]}"
    b_hash = DSA.message_text_hash(norm_b)
    b_safe = ME.desensitize_for_ai(norm_b, enabled=True)[:160]
    boot_id = rpol.get('boot_session_id') or 'boot-default'
    dver = str(draft_version or b_hash)
    exp_ts = ts + max(15.0, min(600.0, float(ttl_sec)))
    ri_key = compute_reply_intent_key(platform=platform, account_id=account_id, room_id=rid, trigger_event_ids=eids, body=norm_b, send_intent=eff_intent)

    def _ins():
        db.execute(
            """INSERT INTO real_send_authorizations(
                confirmation_id, platform, account_id, room_id, room_kind, person_id,
                trigger_event_ids_json, decision_id, mode, body_hash, body_len, body_safe_summary,
                draft_version, boot_session_id, confirmed_by, confirmed_at_ts, expires_at_ts,
                max_uses, use_count, status,
                send_intent, baseline_event_id, baseline_position, baseline_message_key,
                context_version, batch_id, draft_id, reply_intent_key,
                bound_window_number, bound_dingtalk_pid, baseline_was_empty
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,0,'pending',?,?,?,?,?,?,?,?,?,?,?)""",
            (
                cid, platform, account_id, rid, rk, person_id, json.dumps(eids), decision_id, mode,
                b_hash, len(norm_b), b_safe, dver, boot_id, actor, ts, exp_ts,
                eff_intent, base['max_event_id'], base['max_position'], base['max_message_key'],
                str(context_version or ''), str(batch_id or ''), str(draft_id or ''), ri_key,
                int(bound_window_number or 0), int(bound_dingtalk_pid or 0), base_was_empty,
            ),
        )

    _run_tx_immediate(db, _ins)
    return {'ok': True, 'confirmation': get_confirmation(db, cid)}


def get_confirmation(db, confirmation_id):
    try:
        cols = {r[1] for r in db.execute("PRAGMA table_info(real_send_authorizations)").fetchall()}
        has_ext = 'send_intent' in cols
        has_empty = 'baseline_was_empty' in cols
        if has_ext:
            r = db.execute(
                f"""SELECT confirmation_id, platform, account_id, room_id, room_kind, person_id,
                          trigger_event_ids_json, decision_id, mode, body_hash, body_len, body_safe_summary,
                          draft_version, boot_session_id, confirmed_by, confirmed_at_ts, expires_at_ts,
                          max_uses, use_count, status, consumed_task_id, invalidate_reason,
                          send_intent, baseline_event_id, baseline_position, baseline_message_key,
                          context_version, batch_id, draft_id, reply_intent_key,
                          bound_window_number, bound_dingtalk_pid,
                          {'baseline_was_empty' if has_empty else '0'}
                   FROM real_send_authorizations WHERE confirmation_id=?""",
                (str(confirmation_id),),
            ).fetchone()
        else:
            r = db.execute(
                """SELECT confirmation_id, platform, account_id, room_id, room_kind, person_id,
                          trigger_event_ids_json, decision_id, mode, body_hash, body_len, body_safe_summary,
                          draft_version, boot_session_id, confirmed_by, confirmed_at_ts, expires_at_ts,
                          max_uses, use_count, status, consumed_task_id, invalidate_reason
                   FROM real_send_authorizations WHERE confirmation_id=?""",
                (str(confirmation_id),),
            ).fetchone()
    except sqlite3.Error:
        return None
    if not r:
        return None
    out = {
        'confirmation_id': str(r[0]), 'platform': str(r[1]), 'account_id': str(r[2]),
        'room_id': int(r[3]), 'room_kind': str(r[4]), 'person_id': r[5],
        'trigger_event_ids': json.loads(r[6] or '[]'), 'decision_id': r[7],
        'mode': str(r[8]), 'body_hash': str(r[9]), 'body_len': int(r[10] or 0),
        'body_safe_summary': str(r[11] or ''), 'draft_version': str(r[12] or ''),
        'boot_session_id': str(r[13] or ''), 'confirmed_by': str(r[14] or ''),
        'confirmed_at_ts': float(r[15]), 'expires_at_ts': float(r[16]),
        'max_uses': int(r[17] or 1), 'use_count': int(r[18] or 0),
        'status': str(r[19]), 'consumed_task_id': r[20], 'invalidate_reason': str(r[21] or ''),
        'send_intent': (str(r[22]) if len(r) > 22 else 'proactive_new'),
        'baseline_event_id': (int(r[23] or 0) if len(r) > 23 else 0),
        'baseline_position': (r[24] if len(r) > 24 else None),
        'baseline_message_key': (str(r[25] or '') if len(r) > 25 else ''),
        'context_version': (str(r[26] or '') if len(r) > 26 else ''),
        'batch_id': (str(r[27] or '') if len(r) > 27 else ''),
        'draft_id': (str(r[28] or '') if len(r) > 28 else ''),
        'reply_intent_key': (str(r[29] or '') if len(r) > 29 else ''),
        'bound_window_number': (int(r[30] or 0) if len(r) > 30 else 0),
        'bound_dingtalk_pid': (int(r[31] or 0) if len(r) > 31 else 0),
        'baseline_was_empty': (bool(r[32]) if len(r) > 32 else False),
    }
    return out


def cancel_confirmation(db, confirmation_id, reason='用户主动取消确认'):
    if _is_ro(db):
        return {'ok': False, 'error_code': 'db_read_only'}
    install_phase5_tables(db)
    c = _run_tx_immediate(db, lambda: db.execute(
        "UPDATE real_send_authorizations SET status='cancelled', invalidate_reason=?, updated_at=CURRENT_TIMESTAMP WHERE confirmation_id=? AND status='pending'",
        (str(reason), str(confirmation_id)),
    ).rowcount)
    return {'ok': c == 1, 'cancelled': c == 1, 'confirmation': get_confirmation(db, confirmation_id)}


def _check_homonymous_ambiguity(db, room_id, person_id=None, platform='dingtalk', account_id=None):
    account_id = _resolve_acct(db, account_id)
    c_row = db.execute(
        "SELECT id, title, kind, coalesce(identity_status,'confirmed') FROM conversations WHERE id=?",
        (int(room_id),),
    ).fetchone()
    if not c_row:
        return {'ok': False, 'code': 'room_missing', 'reason_zh': '目标会话在数据库中不存在'}
    title, rk, idst = str(c_row[1] or ''), str(c_row[2] or 'unknown'), str(c_row[3] or 'confirmed')
    if idst in ('conflict', 'unconfirmed'):
        return {'ok': False, 'code': 'room_identity_conflict', 'reason_zh': '目标会话存在同名冲突或未确认身份，禁止真实发送'}
    if title:
        same_t = int(db.execute(
            "SELECT count(*) FROM conversations WHERE title=? AND kind=? AND platform=? AND account_id=?",
            (title, rk, platform, account_id),
        ).fetchone()[0] or 0)
        if same_t > 1:
            return {'ok': False, 'code': ('homonymous_group' if rk == 'group' else 'homonymous_contact'),
                    'reason_zh': f"检测到 {same_t} 个同名{'群聊' if rk == 'group' else '联系人会话'}，存在身份歧义，禁止真实发送"}
    if person_id is not None:
        pr = db.execute("SELECT id, coalesce(display_name, name, ''), coalesce(identity_status,'confirmed') FROM people WHERE id=?", (int(person_id),)).fetchone()
        if not pr:
            return {'ok': False, 'code': 'person_missing', 'reason_zh': '目标联系人档案不存在'}
        if str(pr[2]) in ('conflict', 'unconfirmed'):
            return {'ok': False, 'code': 'person_unconfirmed', 'reason_zh': '目标联系人身份尚未确认，禁止真实发送'}
    return {'ok': True, 'room_kind': rk}


def _check_db_gates_in_tx(
    db, *, conf, task_id, room_id, person_id, norm_b, b_hash, draft_version,
    trigger_event_ids, decision_id, require_decision, send_intent, reply_intent_key,
    baseline_event_id, baseline_position, baseline_was_empty=False, platform, account_id, now_ts, check_pending_conf=True,
):
    """Shared strict DB-resident safety validation called inside BEGIN IMMEDIATE BOTH before write
    AND AFTER write right before `submit_once()` (P0-01, P0-02, P0-04)!"""
    rid = int(room_id)
    eids = sorted({int(x) for x in (trigger_event_ids or [])})

    # 1. Real-send emergency stop, manual toggle, room authorization & global emergency stop
    rpol = get_real_send_policy(db, platform=platform, account_id=account_id)
    if rpol.get('real_send_emergency_stop'):
        return False, 'real_send_emergency_stop', 'BLOCKED', '真实发送紧急停止已激活，严禁提交'
    if not rpol.get('real_manual_send_enabled'):
        return False, 'real_manual_send_disabled', 'BLOCKED', '真实人工确认发送开关已关闭，严禁提交'
    if rid not in set(rpol.get('real_send_authorized_rooms') or []):
        return False, 'room_auth_revoked', 'BLOCKED', '目标会话真实发送授权已撤销，严禁提交'

    gpol = RP.get_global_execution_policy(db, platform=platform, account_id=account_id)
    if gpol.get('emergency_stop_active'):
        return False, 'global_emergency_stop', 'CANCELLED', '全局紧急停止已激活，取消真实发送'

    # Active manual takeover check (user took over room/contact mid-flow!)
    tk = DE.get_active_takeover(db, room_id=rid, person_id=person_id, now_ts=now_ts)
    if tk:
        return False, 'manual_takeover_active', 'CANCELLED', f"当前会话或联系人处于人工接管中（{tk.get('mode')}），停止发送"

    # 2. Global hard prohibitions (Build 4030 P0-02)
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_policies'").fetchone():
        de_g = DE.get_global_policy(db, platform=platform, account_id=account_id)
        if de_g.get('record_only') is True or de_g.get('enable_analysis') is False:
            return False, 'global_record_only_prohibition', 'BLOCKED', '全局策略处于仅记录/关闭分析状态，禁止真实发送'

    # 3. Daily real-send cap
    day_sent = int(db.execute(
        """SELECT count(*) FROM real_send_receipts
           WHERE platform=? AND account_id=? AND is_simulated=0
             AND final_status IN ('SUBMITTING','CONFIRMED_LOCAL','DELIVERED','OUTCOME_UNKNOWN')
             AND task_id!=? AND coalesce(submitted_at_ts, 0) >= ?""",
        (platform, account_id, task_id, now_ts - 86400.0),
    ).fetchone()[0] or 0)
    if day_sent >= int(rpol.get('real_send_daily_limit', 20)):
        return False, 'real_send_daily_limit_reached', 'BLOCKED', f"今日真实发送已达上限（{day_sent}/{rpol.get('real_send_daily_limit')}）"

    # 4. Homonymous ambiguity & room identity
    hom = _check_homonymous_ambiguity(db, rid, person_id=person_id, platform=platform, account_id=account_id)
    if not hom.get('ok'):
        return False, hom['code'], 'BLOCKED', hom['reason_zh']

    # 5. Anti-duplicate task_id, same-room concurrent SUBMITTING & reply_intent_key dedup (P0-04 #9, #10!)
    ex_rec = db.execute(
        "SELECT receipt_id, final_status FROM real_send_receipts WHERE task_id=? AND final_status IN ('SUBMITTING','CONFIRMED_LOCAL','DELIVERED','OUTCOME_UNKNOWN','MANUAL_ACTION_REQUIRED')",
        (task_id,),
    ).fetchone()
    if ex_rec:
        return False, 'duplicate_task_id', 'BLOCKED', f'相同任务编号已存在发送记录（{ex_rec[1]}），严禁重复发送'

    in_flight_rm = db.execute(
        "SELECT task_id FROM real_send_receipts WHERE room_id=? AND final_status='SUBMITTING' AND task_id!=? LIMIT 1",
        (rid, task_id),
    ).fetchone()
    if in_flight_rm:
        return False, 'room_concurrent_submit_in_flight', 'BLOCKED', f'同一会话已有正在提交的任务（{in_flight_rm[0]}），禁止并发双发'

    if reply_intent_key:
        dup_int = db.execute(
            """SELECT task_id, final_status FROM real_send_receipts
               WHERE reply_intent_key=? AND task_id!=?
                 AND final_status IN ('SUBMITTING','CONFIRMED_LOCAL','DELIVERED','OUTCOME_UNKNOWN','MANUAL_ACTION_REQUIRED')
               LIMIT 1""",
            (reply_intent_key, task_id),
        ).fetchone()
        if dup_int:
            return False, 'duplicate_reply_intent', 'BLOCKED', f'同一回复任务已由任务 {dup_int[0]}（{dup_int[1]}）执行，更换确认凭证也不得重复发送'

    # 6. Confirmation strict validation
    if not conf:
        return False, 'confirmation_not_found', 'BLOCKED', '用户确认记录不存在'
    if check_pending_conf and (conf['status'] != 'pending' or conf['use_count'] >= conf['max_uses']):
        return False, f"confirmation_not_pending:{conf['status']}", 'CANCELLED', f"确认记录已使用或失效（{conf['status']}），一次确认不可重复使用"
    if now_ts > conf['expires_at_ts']:
        db.execute("UPDATE real_send_authorizations SET status='expired', invalidate_reason='expired', updated_at=CURRENT_TIMESTAMP WHERE confirmation_id=? AND status='pending'", (conf['confirmation_id'],))
        return False, 'confirmation_expired', 'CANCELLED', '用户发送确认已过期，请重新确认'
    cur_boot = rpol.get('boot_session_id') or 'boot-default'
    if conf['boot_session_id'] != cur_boot:
        db.execute("UPDATE real_send_authorizations SET status='invalidated', invalidate_reason='boot_session_changed', updated_at=CURRENT_TIMESTAMP WHERE confirmation_id=? AND status='pending'", (conf['confirmation_id'],))
        return False, 'confirmation_invalidated_by_restart', 'CANCELLED', '后台已重启，旧发送确认自动失效，请重新确认'
    if conf['platform'] != platform or conf['account_id'] != account_id:
        return False, 'confirmation_account_mismatch', 'CANCELLED', '平台或账号与确认记录不一致'
    if conf['room_id'] != rid:
        db.execute("UPDATE real_send_authorizations SET status='invalidated', invalidate_reason='room_switched', updated_at=CURRENT_TIMESTAMP WHERE confirmation_id=? AND status='pending'", (conf['confirmation_id'],))
        return False, 'confirmation_room_mismatch', 'CANCELLED', '目标会话已切换，原确认立即失效'
    if conf['body_hash'] != b_hash:
        db.execute("UPDATE real_send_authorizations SET status='invalidated', invalidate_reason='body_modified', updated_at=CURRENT_TIMESTAMP WHERE confirmation_id=? AND status='pending'", (conf['confirmation_id'],))
        return False, 'confirmation_body_mismatch', 'CANCELLED', '发送正文已被修改，原确认立即失效'
    if draft_version and conf['draft_version'] and str(draft_version) != conf['draft_version']:
        return False, 'confirmation_draft_version_mismatch', 'CANCELLED', '草稿版本已变化，原确认立即失效'

    # 7. Reply-mode mandatory trigger & speaker validation (S01-S04) + empty-room baseline check (S05)!
    if send_intent == 'reply_to_message' and not eids:
        return False, 'missing_trigger_events_for_reply', 'BLOCKED', '回复已有消息任务缺少触发消息绑定，禁止发送'
    if eids:
        ok_t, t_code, t_st, t_why = _validate_trigger_events_strict(
            db, rid, eids, person_id=person_id, platform=platform, account_id=account_id,
        )
        if not ok_t:
            return False, t_code, t_st, t_why

    room_evs = DE._fetch_room_context_events(db, rid, limit=30)
    eff_empty_base = bool(baseline_was_empty) or (not eids and int(baseline_event_id or 0) == 0 and baseline_position is None)
    if eids:
        max_ref_id = max(max(eids), int(baseline_event_id or 0))
        trig_pos = max((e['position'] for e in room_evs if e['event_id'] in set(eids) and e['position'] is not None), default=baseline_position)
        ref_pos = max(p for p in (trig_pos, baseline_position) if p is not None) if (trig_pos is not None or baseline_position is not None) else None
    else:
        # P0-01 (S05): Preserve empty-room baseline (`baseline_event_id == 0`, `baseline_was_empty == True`)!
        max_ref_id = int(baseline_event_id or 0)
        ref_pos = baseline_position
    for e in room_evs:
        ep = e.get('position')
        if eff_empty_base:
            is_newer = True
        else:
            is_newer = (
                (ep is not None and ref_pos is not None and int(ep) > int(ref_pos))
                or (int(e['event_id']) > max_ref_id and (ep is None or ref_pos is None or int(ep) > int(ref_pos)))
            )
        if not is_newer:
            continue
        if e['direction'] == 'self':
            return False, 'user_already_replied', 'CANCELLED', '发送已取消：检测到本人已经提前回复。'
        if e['direction'] == 'other':
            return False, 'new_peer_message_arrived', 'CANCELLED', '发送已取消：检测到新的消息。'

    # 8. Pending_work VIEW (first_seen), live open sync_gaps, incomplete session_sync_batches (fail-closed!)
    conf_ts = conf['confirmed_at_ts']
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name='pending_work'").fetchone():
            pw_cols = {r[1] for r in db.execute("PRAGMA table_info(pending_work)").fetchall()}
            tcol = 'first_seen' if 'first_seen' in pw_cols else ('captured_at' if 'captured_at' in pw_cols else None)
            if tcol and 'room' in pw_cols:
                for (pt,) in db.execute(f"SELECT {tcol} FROM pending_work WHERE room=?", (rid,)).fetchall():
                    pep = DE._parse_captured_epoch(pt) if pt else None
                    if pt is None or pep is None or pep >= conf_ts - 2.0:
                        return False, 'new_pending_messages_affecting_tail', 'BLOCKED', '检测到当前会话新增待定位数据，已阻止发送'
    except sqlite3.Error:
        return False, 'pending_check_error', 'BLOCKED', '无法核实待定位消息状态，安全阻断发送'

    # Pre-authorization cutoff (mirrors inbox_pipeline.complete()): ancient historical gaps/failed
    # batches from days before the user's active DM/group rule do not freeze live authorized sends,
    # while ANY post-authorization, live, or untimestamped gap/batch still strictly fail-closes!
    _auth_cutoff = None
    try:
        import personal_rules as _pr_cut, group_rules as _gr_cut
        _r_cut = _pr_cut.get(db, rid)
        _g_cut = _gr_cut.get(db, rid) if not _r_cut else None
        _ch_ts = (_r_cut.get('changed') if _r_cut else None) or (_g_cut.get('changed') if _g_cut else None)
        if _ch_ts:
            _auth_cutoff = float(_ch_ts) - 5.0
    except Exception:
        _auth_cutoff = None

    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_gaps'").fetchone():
            mx_r = db.execute("SELECT max(position) FROM context_events WHERE room=?", (rid,)).fetchone()
            mx_p = int(mx_r[0]) if (mx_r and mx_r[0] is not None) else None
            for gst, st_at, lt_pos in db.execute("SELECT state, started_at, last_trusted_position FROM sync_gaps WHERE room=? AND state NOT IN ('resolved')", (rid,)).fetchall():
                age_g = (now_ts - float(st_at)) if st_at else 0.0
                is_old = bool(gst in ('needs_recheck', 'unverified') and age_g > 3600.0 and lt_pos is not None and mx_p is not None and int(lt_pos) < int(mx_p) - 3)
                is_pre_auth_hist = bool(_auth_cutoff is not None and st_at is not None and float(st_at) < _auth_cutoff and age_g > 3600.0 and gst in ('needs_recheck', 'unverified'))
                if not is_old and not is_pre_auth_hist:
                    return False, 'live_sync_gap_open', 'BLOCKED', '当前会话存在未关闭的实时同步缺口，已阻止发送'
    except sqlite3.Error:
        return False, 'sync_gap_check_error', 'BLOCKED', '无法核实同步缺口状态，安全阻断发送'

    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_batches'").fetchone():
            sb_cols = {r[1] for r in db.execute("PRAGMA table_info(session_sync_batches)").fetchall()}
            st_col = 'batch_state' if 'batch_state' in sb_cols else ('status' if 'status' in sb_cols else None)
            if st_col and 'room_id' in sb_cols:
                blk_b = DE.blocking_sync_batch(db,rid,sb_cols,st_col)
                if blk_b:
                    _allow_pre_auth_batch = False
                    if _auth_cutoff is not None:
                        import auto_sync as _as_chk
                        _has_live_inc, _ = _as_chk.has_incomplete_batch(db, rid)
                        if not _has_live_inc:
                            _ts_cols = [c for c in ('last_incoming_at', 'updated_at', 'created_at') if c in sb_cols]
                            if _ts_cols:
                                _brow = db.execute(
                                    f"SELECT {', '.join(_ts_cols)} FROM session_sync_batches WHERE id=?",
                                    (int(blk_b[0]),),
                                ).fetchone()
                                _b_ep = None
                                for _v in (_brow or ()):
                                    if isinstance(_v, (int, float)) and _v > 1e8:
                                        _b_ep = float(_v); break
                                    if _v:
                                        _b_ep = DE._parse_captured_epoch(_v)
                                        if _b_ep:
                                            break
                                if _b_ep is not None and _b_ep < _auth_cutoff and (now_ts - _b_ep) > 3600.0:
                                    _allow_pre_auth_batch = True
                    if not _allow_pre_auth_batch:
                        return False, 'incomplete_sync_batch_active', 'BLOCKED', '会话存在未完成增量同步批次，已阻止发送'
    except sqlite3.Error:
        return False, 'sync_batch_check_error', 'BLOCKED', '无法核实增量同步批次状态，安全阻断发送'

    # 9. Bound decision & draft validity
    eff_dec_id = decision_id if decision_id is not None else conf.get('decision_id')
    if require_decision and (eff_dec_id is None or str(eff_dec_id).strip() == ''):
        return False, 'decision_id_missing', 'BLOCKED', '缺少有效关联决策编号，禁止执行'
    if eff_dec_id is not None:
        dr = db.execute("SELECT id, room_id, validity_state, risk_level FROM message_decisions WHERE id=?", (int(eff_dec_id),)).fetchone()
        if not dr or int(dr[1]) != rid or str(dr[2]) != 'valid':
            return False, 'decision_invalidated', 'CANCELLED', '关联决策已失效或归属不匹配，发送已取消'

    eff_draft_ref = str(draft_version or conf.get('draft_id') or '').strip()
    if eff_draft_ref.isdigit():
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_reply_drafts'").fetchone():
                drow = db.execute("SELECT validity_state FROM ai_reply_drafts WHERE id=?", (int(eff_draft_ref),)).fetchone()
                if not drow or str(drow[0]) != 'valid':
                    return False, 'draft_invalidated', 'CANCELLED', '关联回复草稿已失效，发送已取消'
        except sqlite3.Error:
            return False, 'draft_check_error', 'BLOCKED', '无法核实草稿状态'

    if conf['mode'] == 'scoped_ack':
        import scoped_reply
        if (not require_decision or conf['send_intent'] != 'reply_to_message' or send_intent != conf['send_intent']
                or conf['trigger_event_ids'] != eids or conf['person_id'] != person_id or conf['decision_id'] != decision_id
                or not scoped_reply.bound(db, conf, norm_b, task_id)):
            return False, 'scoped_permission_changed', 'CANCELLED', '限定授权、草稿或目标来信已改变'
    elif conf['mode'] not in ('manual_confirmed', 'single_test'):
        return False, 'unexpected_mode', 'BLOCKED', '凭证类别无法核实'
    if not db.in_transaction:
        return False, 'send_lock_lost', 'BLOCKED', '提交前数据库锁已丢失'
    return True, 'ok', 'OK', '所有数据库安全校验通过'


def execute_confirmed_real_send(
    db, *, confirmation_id, body, room_id=None, person_id=None, draft_version='',
    trigger_event_ids=None, decision_id=None, require_decision=False, send_intent=None,
    adapter=None, task_id=None, before_submit_hook=None, after_prepare_hook=None,
    simulate_receipt_write_error=False,
    platform='dingtalk', account_id=None, actor='user', now_ts=None,
):
    account_id = _resolve_acct(db, account_id)
    """P0-01..P0-05 (Build 4032): Two-Phase Durable State Machine:
      1. Validate target (window/PID/account/input empty) -> persist `PREPARING` (atomic pre-check)
      2. `prepare_message()` (targeted AX write + readback hash verification) -> persist `PREPARED`
      3. `after_prepare_hook` (optional test hook) + `before_submit_hook`
      4. FINAL ATOMIC `BEGIN IMMEDIATE` SUBMIT GATE (`PREPARED -> SUBMITTING` + single-use confirmation
         consume + durable pre-submit baseline snapshot!) + `confirm_submission()` window/PID/content recheck!
         If ANY check fails here -> safely restore composer ONLY if unmodified by user, ZERO `submit_once()` calls!
      5. `submit_once()` (strictly ONCE; if exception/crash -> `OUTCOME_UNKNOWN` already durably persisted as `SUBMITTING` -> recovered on restart!)
      6. `verify_outgoing_message()` -> persist `CONFIRMED_LOCAL` / `OUTCOME_UNKNOWN` / `FAILED` (if DB write fails -> NEVER return `ok=True`!)."""
    if _is_ro(db):
        return {'ok': False, 'final_status': 'BLOCKED', 'code': 'db_read_only', 'reason_zh': '数据库只读保护状态，无法执行发送'}
    install_phase5_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    conf = get_confirmation(db, confirmation_id)
    if not conf:
        return {'ok': False, 'final_status': 'BLOCKED', 'code': 'confirmation_not_found', 'reason_zh': '未找到有效用户确认记录'}

    rid = int(room_id if room_id is not None else conf['room_id'])
    pid = person_id if person_id is not None else conf.get('person_id')
    eids = sorted({int(x) for x in (trigger_event_ids if trigger_event_ids is not None else conf.get('trigger_event_ids') or [])})
    eff_dec = decision_id if decision_id is not None else conf.get('decision_id')
    eff_intent = str(send_intent or conf.get('send_intent') or ('reply_to_message' if eids else 'proactive_new'))
    tid = str(task_id or f"RS-{rid}-{confirmation_id[-8:]}")
    rec_id = f"RCP-{tid}"
    norm_b = DSA.normalize_message_text(body)
    b_hash = DSA.message_text_hash(norm_b)
    b_safe = ME.desensitize_for_ai(norm_b, enabled=True)[:160]
    ri_key = conf.get('reply_intent_key') or compute_reply_intent_key(platform=platform, account_id=account_id, room_id=rid, trigger_event_ids=eids, body=norm_b, send_intent=eff_intent)
    ad = adapter if adapter is not None else DSA.DingTalkReadOnlyAdapter(db=db)
    is_sim = 1 if ad.is_simulator else 0
    timeline = []

    def _step(code, msg_zh):
        timeline.append({'ts': round(time.time(), 2), 'time': datetime.now().strftime('%H:%M:%S'), 'code': code, 'message_zh': msg_zh})

    def _persist_receipt_strict(final_st, code, reason_zh, *, pre_snap=None, submitted_at=None, self_eid=None, pkey='', smethod='', anomaly=0, needs_manual=0, wnum=0, dt_pid=0, restored=0, allow_update_from_submitting=False):
        if simulate_receipt_write_error and final_st in ('CONFIRMED_LOCAL', 'DELIVERED', 'FAILED', 'OUTCOME_UNKNOWN'):
            raise sqlite3.OperationalError('simulated_receipt_db_write_failure')
        ps = pre_snap or {}

        def _w():
            ex = db.execute("SELECT final_status FROM real_send_receipts WHERE task_id=?", (tid,)).fetchone()
            if ex:
                ex_st = str(ex[0] or '')
                if ex_st in ('CONFIRMED_LOCAL', 'DELIVERED', 'OUTCOME_UNKNOWN', 'MANUAL_ACTION_REQUIRED'):
                    return
                if ex_st == 'SUBMITTING' and not allow_update_from_submitting:
                    return
                db.execute(
                    """UPDATE real_send_receipts
                       SET final_status=?, submitted_at_ts=coalesce(?,submitted_at_ts),
                           platform_message_key=CASE WHEN ?!='' THEN ? ELSE platform_message_key END,
                           self_event_id=coalesce(?,self_event_id),
                           submit_method=CASE WHEN ?!='' THEN ? ELSE submit_method END,
                           anomaly=?, anomaly_reason=?, needs_manual_check=?, status_detail_zh=?,
                           timeline_json=?, bound_window_number=CASE WHEN ?>0 THEN ? ELSE bound_window_number END,
                           bound_dingtalk_pid=CASE WHEN ?>0 THEN ? ELSE bound_dingtalk_pid END,
                           composer_restored=?, updated_at=CURRENT_TIMESTAMP
                       WHERE task_id=?""",
                    (
                        final_st, submitted_at, str(pkey or ''), str(pkey or ''), self_eid,
                        str(smethod or ''), str(smethod or ''), int(anomaly), str(code if anomaly else ''),
                        int(needs_manual), str(reason_zh), json.dumps(timeline, ensure_ascii=False),
                        int(wnum or 0), int(wnum or 0), int(dt_pid or 0), int(dt_pid or 0),
                        int(restored), tid,
                    ),
                )
            else:
                db.execute(
                    """INSERT INTO real_send_receipts(
                        receipt_id, task_id, confirmation_id, platform, account_id, room_id, room_kind,
                        person_id, trigger_event_ids_json, decision_id, reply_kind, is_simulated,
                        body_hash, body_len, body_safe_summary, draft_version, submitted_at_ts,
                        final_status, platform_message_key, self_event_id, submit_method,
                        anomaly, anomaly_reason, needs_manual_check, status_detail_zh, timeline_json,
                        send_intent, pre_max_event_id, pre_max_position, pre_max_message_key,
                        pre_tail_seq_json, reply_intent_key, bound_window_number, bound_dingtalk_pid,
                        context_version, composer_restored
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        rec_id, tid, confirmation_id, platform, account_id, rid, conf['room_kind'],
                        pid, json.dumps(eids), eff_dec, conf['mode'], is_sim,
                        b_hash, len(norm_b), b_safe, str(draft_version or conf['draft_version']), submitted_at,
                        final_st, str(pkey or ''), self_eid, str(smethod or ''),
                        int(anomaly), str(code if anomaly else ''), int(needs_manual),
                        str(reason_zh), json.dumps(timeline, ensure_ascii=False),
                        eff_intent, int(ps.get('max_event_id') or 0), ps.get('max_position'),
                        str(ps.get('max_message_key') or ''), json.dumps(ps.get('tail_seq') or []),
                        ri_key, int(wnum or 0), int(dt_pid or 0), str(conf.get('context_version') or ''), int(restored),
                    ),
                )
        _run_tx_immediate(db, _w)

    target_spec = {
        'task_id': tid, 'platform': platform, 'account_id': account_id,
        'room_id': rid, 'room_kind': conf['room_kind'], 'person_id': pid,
        'expected_window_number': int(conf.get('bound_window_number') or 0),
        'expected_dingtalk_pid': int(conf.get('bound_dingtalk_pid') or 0),
    }

    # Step 1: Read-only Target & Input Pre-Validation (zero writes yet!)
    _step('checking_target', '正在检查目标会话……')
    val_r = ad.validate_target(target_spec)
    if not val_r.get('ok'):
        _step('target_blocked', val_r.get('reason_zh') or '目标核实未通过')
        st_f = 'CANCELLED' if val_r.get('code') in ('window_minimized', 'active_room_mismatch', 'history_browse_mode', 'input_box_not_empty', 'ime_composing', 'user_typing') else 'BLOCKED'
        try:
            _persist_receipt_strict(st_f, val_r.get('code'), val_r.get('reason_zh') or '目标核实未通过', anomaly=1)
        except sqlite3.Error:
            pass
        return {'ok': False, 'final_status': st_f, 'code': val_r.get('code'), 'reason_zh': val_r.get('reason_zh'), 'receipt_id': rec_id, 'timeline': timeline}

    if ad.adapter_kind == 'readonly':
        _step('readonly_blocked', '只读适配器禁止写入或发送真实消息')
        try:
            _persist_receipt_strict('BLOCKED', 'readonly_adapter_no_send', '只读适配器严禁发送真实消息', anomaly=1)
        except sqlite3.Error:
            pass
        return {'ok': False, 'final_status': 'BLOCKED', 'code': 'readonly_adapter_no_send', 'reason_zh': '只读适配器严禁发送真实消息', 'receipt_id': rec_id, 'timeline': timeline}

    # Step 2: Pre-write DB Gate + Durable PREPARING record BEFORE touching composer!
    # P0-01 (S05): NEVER overwrite `baseline_event_id == 0` with current `pre_snap['max_event_id']`!
    _step('checking_input', '正在核实输入框与前置授权……')
    pre_snap = _capture_room_tail_baseline(db, rid)
    base_was_empty = bool(conf.get('baseline_was_empty')) or (int(conf.get('baseline_event_id') or 0) == 0 and conf.get('baseline_position') is None)
    base_eid = int(conf.get('baseline_event_id') or 0)
    base_pos = conf.get('baseline_position')

    def _pre_write_check():
        c_now = get_confirmation(db, confirmation_id)
        return _check_db_gates_in_tx(
            db, conf=c_now, task_id=tid, room_id=rid, person_id=pid,
            norm_b=norm_b, b_hash=b_hash, draft_version=draft_version,
            trigger_event_ids=eids, decision_id=eff_dec, require_decision=require_decision,
            send_intent=eff_intent, reply_intent_key=ri_key,
            baseline_event_id=base_eid, baseline_position=base_pos,
            baseline_was_empty=base_was_empty,
            platform=platform, account_id=account_id, now_ts=ts, check_pending_conf=True,
        )

    try:
        ok_pre, pre_code, pre_st, pre_why = _run_tx_immediate(db, _pre_write_check)
    except sqlite3.Error as e:
        return {'ok': False, 'final_status': 'BLOCKED', 'code': 'db_precheck_failed', 'reason_zh': f'数据库前置核查写入失败（{type(e).__name__}），严禁写入或发送'}
    if not ok_pre:
        _step(f'pre_write_blocked:{pre_code}', pre_why)
        try:
            _persist_receipt_strict(pre_st, pre_code, pre_why, pre_snap=pre_snap, anomaly=1)
        except sqlite3.Error:
            pass
        return {'ok': False, 'final_status': pre_st, 'code': pre_code, 'reason_zh': pre_why, 'receipt_id': rec_id, 'timeline': timeline}

    # Step 3: Safe composer write + readback match
    try:
        _persist_receipt_strict('PREPARING', '', '正在写入目标输入框并核对回读', pre_snap=pre_snap, wnum=int(val_r.get('window_number') or 0), dt_pid=int(val_r.get('dingtalk_pid') or 0))
    except sqlite3.Error as e:
        return {'ok': False, 'final_status': 'BLOCKED', 'code': 'db_prepare_persist_failed', 'reason_zh': f'提交前记录落盘失败（{type(e).__name__}），已阻止写入与发送'}

    prep = ad.prepare_message(target_spec, norm_b)
    if not prep.get('ok'):
        ad.cancel_pending(target_spec)
        _step(f"prepare_failed:{prep.get('code')}", prep.get('reason_zh') or '写入输入框校验失败')
        try:
            _persist_receipt_strict('CANCELLED', prep.get('code'), prep.get('reason_zh') or '写入输入框校验失败', pre_snap=pre_snap, anomaly=1)
        except sqlite3.Error:
            pass
        return {'ok': False, 'final_status': 'CANCELLED', 'code': prep.get('code'), 'reason_zh': prep.get('reason_zh'), 'receipt_id': rec_id, 'timeline': timeline}

    prep_wnum = int(prep.get('window_number') or val_r.get('window_number') or 0)
    prep_pid = int(prep.get('dingtalk_pid') or val_r.get('dingtalk_pid') or 0)
    _step('prepared', '已安全写入输入框并完成正文回读比对，开始提交前最终复核……')
    try:
        _persist_receipt_strict('PREPARED', '', '输入框写入与回读通过，待最终提交复核', pre_snap=pre_snap, wnum=prep_wnum, dt_pid=prep_pid)
    except sqlite3.Error as e:
        ad.safe_restore_composer(target_spec, norm_b)
        return {'ok': False, 'final_status': 'BLOCKED', 'code': 'db_prepared_persist_failed', 'reason_zh': f'无法持久化准备态（{type(e).__name__}），已中止发送'}

    # Optional test hooks right AFTER prepare_message() and BEFORE final atomic submit gate (P0-01!)
    if after_prepare_hook is not None:
        after_prepare_hook(db, target_spec, ad)
    if before_submit_hook is not None:
        before_submit_hook(db, target_spec, ad)

    # Step 4 (P0-01, P0-03, P0-04): FINAL POST-WRITE ATOMIC BEGIN IMMEDIATE SUBMIT GATE!
    # Re-checks EVERY DB condition AFTER prepare_message(), atomically consumes the single-use
    # confirmation AND durably writes `SUBMITTING` + fresh pre-submit baseline BEFORE `submit_once()`!
    live_snap_now = _capture_room_tail_baseline(db, rid)
    eff_pre_snap = {
        'max_event_id': max(pre_snap['max_event_id'], live_snap_now['max_event_id']),
        'max_position': (live_snap_now['max_position'] if live_snap_now['max_position'] is not None else pre_snap['max_position']),
        'max_message_key': (live_snap_now['max_message_key'] or pre_snap['max_message_key']),
        'tail_seq': (live_snap_now['tail_seq'] or pre_snap['tail_seq']),
    }

    # Check live adapter target/window/PID/account/input consistency right BEFORE atomic claim!
    chk_ad = ad.confirm_submission(target_spec, norm_b, conf)
    if not chk_ad.get('ok'):
        rest = ad.safe_restore_composer(target_spec, norm_b)
        _step(f"post_write_adapter_abort:{chk_ad.get('code')}", chk_ad.get('reason_zh') or '写入后目标或输入框状态变化，已中止提交')
        try:
            _persist_receipt_strict('CANCELLED', chk_ad.get('code'), chk_ad.get('reason_zh') or '写入后目标状态变化', pre_snap=eff_pre_snap, anomaly=1, restored=(1 if rest.get('cleared') else 0))
        except sqlite3.Error:
            pass
        return {'ok': False, 'final_status': 'CANCELLED', 'code': chk_ad.get('code'), 'reason_zh': chk_ad.get('reason_zh'), 'composer_restored': bool(rest.get('cleared')), 'receipt_id': rec_id, 'timeline': timeline}

    def _final_atomic_claim():
        c_now = get_confirmation(db, confirmation_id)
        ok_g, g_code, g_st, g_why = _check_db_gates_in_tx(
            db, conf=c_now, task_id=tid, room_id=rid, person_id=pid,
            norm_b=norm_b, b_hash=b_hash, draft_version=draft_version,
            trigger_event_ids=eids, decision_id=eff_dec, require_decision=require_decision,
            send_intent=eff_intent, reply_intent_key=ri_key,
            baseline_event_id=base_eid, baseline_position=base_pos,
            baseline_was_empty=base_was_empty,
            platform=platform, account_id=account_id, now_ts=max(ts, time.time() if now_ts is None else ts),
            check_pending_conf=True,
        )
        if not ok_g:
            return False, g_code, g_st, g_why
        # P0-02 (S07): Atomically transition receipt PREPARED -> SUBMITTING AND verify rowcount == 1!
        # If the receipt was cancelled or altered after prepare_message(), ROLLBACK and NEVER submit!
        now_sub_ts = round(time.time(), 2)
        c_rec = db.execute(
            """UPDATE real_send_receipts
               SET final_status='SUBMITTING', submitted_at_ts=?,
                   pre_max_event_id=?, pre_max_position=?, pre_max_message_key=?, pre_tail_seq_json=?,
                   bound_window_number=?, bound_dingtalk_pid=?,
                   status_detail_zh='已通过写入后最终原子安全复核，开始执行单次提交',
                   updated_at=CURRENT_TIMESTAMP
               WHERE task_id=? AND final_status='PREPARED'""",
            (
                now_sub_ts, eff_pre_snap['max_event_id'], eff_pre_snap['max_position'],
                eff_pre_snap['max_message_key'], json.dumps(eff_pre_snap['tail_seq']),
                prep_wnum, prep_pid, tid,
            ),
        )
        if c_rec.rowcount != 1:
            raise _AtomicClaimAbort('receipt_not_in_prepared_state', 'CANCELLED', '提交前回执状态已变化（可能已被取消），已原子回滚并严禁提交')
        # Atomically consume single-use confirmation inside the SAME write lock!
        c = db.execute(
            """UPDATE real_send_authorizations
               SET status='consumed', use_count=use_count+1, consumed_task_id=?, updated_at=CURRENT_TIMESTAMP
               WHERE confirmation_id=? AND status='pending' AND use_count=0""",
            (tid, confirmation_id),
        )
        if c.rowcount != 1:
            raise _AtomicClaimAbort('confirmation_concurrently_consumed', 'BLOCKED', '该确认已被并发消费，已原子回滚并严禁重复发送')
        return True, 'claimed', 'SUBMITTING', '已通过写入后最终原子安全校验并锁定唯一提交权'

    try:
        ok_claim, cl_code, cl_st, cl_why = _run_tx_immediate(db, _final_atomic_claim)
    except sqlite3.Error as e:
        rest = ad.safe_restore_composer(target_spec, norm_b)
        return {'ok': False, 'final_status': 'BLOCKED', 'code': 'db_submitting_claim_failed', 'reason_zh': f'提交前原子持久化失败（{type(e).__name__}），严禁在无持久化记录情况下发送', 'composer_restored': bool(rest.get('cleared'))}

    if not ok_claim:
        ad.cancel_pending(target_spec)
        rest = ad.safe_restore_composer(target_spec, norm_b)
        _step(f'post_write_claim_failed:{cl_code}', cl_why)
        try:
            _persist_receipt_strict(cl_st, cl_code, cl_why, pre_snap=eff_pre_snap, anomaly=1, restored=(1 if rest.get('cleared') else 0))
        except sqlite3.Error:
            pass
        return {'ok': False, 'final_status': cl_st, 'code': cl_code, 'reason_zh': cl_why, 'composer_restored': bool(rest.get('cleared')), 'receipt_id': rec_id, 'timeline': timeline}

    # Step 5: Execute STRICTLY ONE external submit! (Durable `SUBMITTING` is ALREADY on disk!)
    _step('submitting', '正在提交发送……')
    try:
        sub = ad.submit_once(target_spec, norm_b, conf)
    except Exception as sub_err:
        # P0-04: Crash/exception during external submit -> persist OUTCOME_UNKNOWN, NEVER retry!
        why_crash = f'外部提交阶段发生异常（{type(sub_err).__name__}），结果未知，严禁自动重发'
        _step('submit_exception', why_crash)
        try:
            _persist_receipt_strict('OUTCOME_UNKNOWN', f'submit_exception:{type(sub_err).__name__}', why_crash, pre_snap=eff_pre_snap, anomaly=1, needs_manual=1, allow_update_from_submitting=True)
        except sqlite3.Error:
            pass
        return {'ok': False, 'final_status': 'OUTCOME_UNKNOWN', 'code': 'submit_exception', 'reason_zh': why_crash, 'receipt_id': rec_id, 'timeline': timeline}

    sub_ts = float(sub.get('submitted_at_ts') or time.time())
    if sub.get('outcome') in ('cancelled', 'blocked'):
        ad.cancel_pending(target_spec)
        rest = ad.safe_restore_composer(target_spec, norm_b)
        st_sub = 'CANCELLED' if sub.get('outcome') == 'cancelled' else 'BLOCKED'
        _step(f"submit_aborted:{sub.get('code')}", sub.get('reason_zh') or '提交前已中止')
        try:
            _persist_receipt_strict(st_sub, sub.get('code'), sub.get('reason_zh') or '提交前已中止', pre_snap=eff_pre_snap, anomaly=1, restored=(1 if rest.get('cleared') else 0), allow_update_from_submitting=True)
        except sqlite3.Error:
            pass
        return {'ok': False, 'final_status': st_sub, 'code': sub.get('code'), 'reason_zh': sub.get('reason_zh'), 'composer_restored': bool(rest.get('cleared')), 'receipt_id': rec_id, 'timeline': timeline}

    # Step 6: Outgoing self-message verification & STRICT receipt persistence (NEVER falsely report ok if DB write fails!)
    _step('verifying_result', '正在核实发送结果……')
    ver = ad.verify_outgoing_message(target_spec, norm_b, eff_pre_snap, sub)
    rcp = ad.collect_receipt(target_spec, sub, ver)
    f_st = str(rcp.get('final_status') or 'OUTCOME_UNKNOWN')
    is_anom = 0 if f_st in ('CONFIRMED_LOCAL', 'DELIVERED') else 1
    need_man = 1 if f_st in ('OUTCOME_UNKNOWN', 'MANUAL_ACTION_REQUIRED') else 0
    _step(f'final:{f_st}', ver.get('reason_zh') or FINAL_RECEIPT_STATUSES.get(f_st, f_st))
    try:
        _persist_receipt_strict(
            f_st, (ver.get('code') or sub.get('code') or f_st),
            ver.get('reason_zh') or FINAL_RECEIPT_STATUSES.get(f_st, f_st),
            pre_snap=eff_pre_snap, submitted_at=sub_ts, self_eid=ver.get('self_event_id'),
            pkey=ver.get('platform_message_key') or '', smethod=sub.get('submit_method') or '',
            anomaly=is_anom, needs_manual=need_man, wnum=prep_wnum, dt_pid=prep_pid,
            allow_update_from_submitting=True,
        )
    except sqlite3.Error as db_err:
        # P0-04 (#2): NEVER falsely report `ok=True` when receipt persistence fails!
        return {
            'ok': False,
            'final_status': 'OUTCOME_UNKNOWN',
            'code': 'receipt_persist_failed_after_submit',
            'reason_zh': f'外部提交后回执写入数据库失败（{type(db_err).__name__}），不得虚报成功，请人工核查且严禁自动重发',
            'receipt_id': rec_id, 'task_id': tid, 'timeline': timeline,
        }

    return {
        'ok': f_st in ('CONFIRMED_LOCAL', 'DELIVERED'),
        'final_status': f_st,
        'final_status_label': FINAL_RECEIPT_STATUSES.get(f_st, f_st),
        'receipt_id': rec_id, 'task_id': tid,
        'self_event_id': ver.get('self_event_id'),
        'is_simulated': bool(is_sim),
        'reason_zh': ver.get('reason_zh') or '',
        'timeline': timeline,
    }


def reconcile_outcome_unknown(db, receipt_id, *, body=None, actor='reconciler'):
    """P0-05 (Build 4032): STRICT post-submit baseline reconciliation — ONLY matches a `self` event
    strictly AFTER `pre_max_event_id` AND `pre_max_position` (and distinct from `pre_max_message_key`),
    so historical same-body messages ('收到'/'好的'/'可以'/'稍等') can NEVER falsely confirm a send!"""
    if _is_ro(db):
        return {'ok': False, 'error_code': 'db_read_only'}
    install_phase5_tables(db)
    r = db.execute(
        """SELECT receipt_id, room_id, body_hash, submitted_at_ts, final_status,
                  coalesce(pre_max_event_id, 0), pre_max_position, coalesce(pre_max_message_key, '')
           FROM real_send_receipts WHERE receipt_id=?""",
        (str(receipt_id),),
    ).fetchone()
    if not r:
        return {'ok': False, 'error_code': 'receipt_not_found'}
    rid_int, b_hash, sub_ts, cur_st = int(r[1]), str(r[2]), float(r[3] or 0.0), str(r[4])
    pre_max_eid, pre_max_pos, pre_max_key = int(r[5] or 0), r[6], str(r[7] or '')
    if cur_st not in ('OUTCOME_UNKNOWN', 'MANUAL_ACTION_REQUIRED'):
        return {'ok': True, 'changed': False, 'status': cur_st, 'note_zh': f'当前状态为 {cur_st}，无需对账'}

    matched_eid = None
    matched_key = ''
    for eid, pos, btxt, mkey, cap_at in db.execute(
        "SELECT id, position, body, coalesce(message_key,''), captured_at FROM context_events WHERE room=? AND direction='self' AND id>? ORDER BY id DESC LIMIT 20",
        (rid_int, pre_max_eid),
    ).fetchall():
        # Strictly require post-submit event_id AND post-submit position AND non-identical pre-submit key!
        if int(eid) <= pre_max_eid:
            continue
        if pre_max_pos is not None and pos is not None and int(pos) <= int(pre_max_pos):
            continue
        if pre_max_key and mkey and str(mkey) == pre_max_key:
            continue
        if DSA.message_text_hash(btxt) == b_hash:
            matched_eid = int(eid)
            matched_key = str(mkey or '')
            break

    ts = time.time()
    new_st = 'CONFIRMED_LOCAL' if matched_eid is not None else 'MANUAL_ACTION_REQUIRED'
    note = f'对账已核实提交后新增本人消息（event #{matched_eid}），严禁重发' if matched_eid is not None else '未检测到提交后新增的本人消息（已排除历史同文消息），转为人工核对且严禁自动重发'

    def _u():
        db.execute(
            """UPDATE real_send_receipts
               SET final_status=?, self_event_id=coalesce(?,self_event_id),
                   platform_message_key=CASE WHEN ?!='' THEN ? ELSE platform_message_key END,
                   needs_manual_check=?, status_detail_zh=?, updated_at=CURRENT_TIMESTAMP
               WHERE receipt_id=?""",
            (new_st, matched_eid, matched_key, matched_key, (0 if matched_eid is not None else 1), note, str(receipt_id)),
        )
        db.execute(
            "INSERT INTO real_send_reconciliation(receipt_id, room_id, prev_status, new_status, matched_self_event_id, note_zh, checked_by, checked_at_ts) VALUES (?,?,?,?,?,?,?,?)",
            (str(receipt_id), rid_int, cur_st, new_st, matched_eid, note, actor, ts),
        )

    _run_tx_immediate(db, _u)
    return {'ok': True, 'changed': True, 'prev_status': cur_st, 'new_status': new_st, 'matched_self_event_id': matched_eid, 'note_zh': note}


def get_real_send_management_status(db, *, platform='dingtalk', account_id=None, now_ts=None):
    account_id = _resolve_acct(db, account_id)
    ts = float(now_ts if now_ts is not None else time.time())
    if not _is_ro(db):
        install_phase5_tables(db)
    rpol = get_real_send_policy(db, platform=platform, account_id=account_id)
    day_start = ts - 86400.0
    today_real = 0
    today_unknown = 0
    pending_conf = 0
    receipts = []
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='real_send_receipts'").fetchone():
            today_real = int(db.execute(
                "SELECT count(*) FROM real_send_receipts WHERE is_simulated=0 AND final_status IN ('CONFIRMED_LOCAL','DELIVERED') AND submitted_at_ts>=?",
                (day_start,),
            ).fetchone()[0] or 0)
            today_unknown = int(db.execute(
                "SELECT count(*) FROM real_send_receipts WHERE final_status IN ('OUTCOME_UNKNOWN','MANUAL_ACTION_REQUIRED')"
            ).fetchone()[0] or 0)
            for row in db.execute(
                """SELECT r.receipt_id, r.task_id, r.room_id, coalesce(c.title,''), r.is_simulated,
                          r.final_status, r.self_event_id, r.body_len, r.status_detail_zh, r.created_at
                   FROM real_send_receipts r LEFT JOIN conversations c ON c.id=r.room_id
                   ORDER BY r.id DESC LIMIT 50"""
            ).fetchall():
                receipts.append({
                    'receipt_id': str(row[0]), 'task_id': str(row[1]), 'room_id': int(row[2]),
                    'room_title': str(row[3] or f'会话#{row[2]}'), 'is_simulated': bool(row[4]),
                    'final_status': str(row[5]), 'final_status_label': FINAL_RECEIPT_STATUSES.get(str(row[5]), str(row[5])),
                    'self_event_id': row[6], 'body_len': int(row[7] or 0),
                    'status_detail_zh': str(row[8] or ''), 'created_at': str(row[9] or ''),
                })
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='real_send_authorizations'").fetchone():
            pending_conf = int(db.execute(
                "SELECT count(*) FROM real_send_authorizations WHERE status='pending' AND mode IN ('manual_confirmed','single_test') AND expires_at_ts>?",
                (ts,),
            ).fetchone()[0] or 0)
    except sqlite3.Error:
        pass

    today_sim = 0
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_execution_tasks'").fetchone():
            today_sim = int(db.execute(
                "SELECT count(*) FROM reply_execution_tasks WHERE state='SIMULATED' AND created_at_ts>=?",
                (day_start,),
            ).fetchone()[0] or 0)
    except sqlite3.Error:
        pass

    ai_cost_zh = '¥0.00'
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_cost_usage'").fetchone():
            ar = db.execute(
                "SELECT count(*), sum(CASE WHEN coalesce(cost_basis,'unknown')='unknown' THEN 1 ELSE 0 END), coalesce(sum(cost_cny),0.0) FROM ai_cost_usage WHERE is_mock=0 AND created_at >= datetime('now','-1 day')"
            ).fetchone()
            if ar and int(ar[0] or 0) > 0:
                ai_cost_zh = '费用未知' if int(ar[1] or 0) > 0 else f"¥{float(ar[2] or 0.0):.4f}"
    except sqlite3.Error:
        pass

    rooms = []
    auth_set = set(rpol.get('real_send_authorized_rooms') or [])
    try:
        for cid, title, kind, idst in db.execute(
            "SELECT id, title, kind, coalesce(identity_status,'confirmed') FROM conversations WHERE platform=? AND account_id=? ORDER BY id ASC",
            (platform, account_id),
        ).fetchall():
            rooms.append({
                'room_id': int(cid), 'title': str(title or ''), 'kind': str(kind or 'unknown'),
                'identity_status': str(idst or 'confirmed'),
                'real_send_authorized': int(cid) in auth_set,
            })
    except sqlite3.Error:
        pass

    return {
        'ok': True,
        'build_version': PHASE5_BUILD_VERSION,
        'phase_label': '第五阶段第二轮前置（真实发送加固 + 多通道后台无干扰）',
        'scoped_ack_active': __import__('scoped_reply').active(db),
        'real_manual_send_enabled': bool(rpol.get('real_manual_send_enabled')),
        'real_auto_send_enabled': False,
        'real_send_emergency_stop': bool(rpol.get('real_send_emergency_stop')),
        'real_send_emergency_reason': str(rpol.get('real_send_emergency_reason') or ''),
        'real_send_authorized_rooms': rpol.get('real_send_authorized_rooms') or [],
        'real_send_daily_limit': int(rpol.get('real_send_daily_limit', 20)),
        'today_real_sent': today_real,
        'today_simulated': today_sim,
        'pending_manual_confirm': pending_conf,
        'outcome_unknown_count': today_unknown,
        'today_ai_cost_zh': ai_cost_zh,
        'receipts': receipts,
        'rooms': rooms,
        'policy': rpol,
    }


def _open_db(path, ro=False):
    p = Path(path)
    if not p.exists():
        print(json.dumps({'ok': False, 'error_code': 'db_missing', 'error': f'数据库不存在：{p}'}, ensure_ascii=False))
        sys.exit(2)
    return config.open_unified_db(p, readonly=ro, timeout=(5.0 if ro else 10.0))


def main(argv=None):
    ap = argparse.ArgumentParser(description='信笺助手 4.0 Build 4034 受控真实发送管理器')
    ap.add_argument('--db', default=None)
    ap.add_argument('--ro', action='store_true')
    sub = ap.add_subparsers(dest='cmd', required=True)

    sub.add_parser('status')
    p_ins = sub.add_parser('inspect-live')
    p_ins.add_argument('--room-id', type=int, required=True)
    p_cfg = sub.add_parser('set-config')
    p_cfg.add_argument('--json', required=True)
    p_es = sub.add_parser('emergency-stop')
    p_es.add_argument('--reason', default='工作台紧急停止真实发送')
    sub.add_parser('clear-emergency-stop')
    p_cc = sub.add_parser('create-confirmation')
    p_cc.add_argument('--room-id', type=int, required=True)
    p_cc.add_argument('--body-b64', required=True)
    p_cc.add_argument('--person-id', type=int, default=None)
    p_cc.add_argument('--trigger-ids', default='')
    p_cc.add_argument('--decision-id', type=int, default=None)
    p_cc.add_argument('--draft-id', default='')
    p_cc.add_argument('--draft-version', default='')
    p_cc.add_argument('--context-version', default='')
    p_cc.add_argument('--send-intent', default='')
    p_cc.add_argument('--window-number', type=int, default=0)
    p_cc.add_argument('--dingtalk-pid', type=int, default=0)
    p_cc.add_argument('--mode', default='manual_confirmed')
    p_cc.add_argument('--ttl', type=float, default=120.0)
    p_cn = sub.add_parser('cancel-confirmation')
    p_cn.add_argument('--confirmation-id', required=True)
    p_ex = sub.add_parser('execute-confirmed')
    p_ex.add_argument('--confirmation-id', required=True)
    p_ex.add_argument('--body-b64', required=True)
    p_ex.add_argument('--simulate', action='store_true')
    p_ex.add_argument('--allow-enter-fallback', action='store_true')
    p_rc = sub.add_parser('reconcile')
    p_rc.add_argument('--receipt-id', required=True)
    p_ra = sub.add_parser('reconfirm-account')
    p_ra.add_argument('--self-label', default='')
    p_ra.add_argument('--dingtalk-pid', type=int, default=0)

    args = ap.parse_args(argv)
    ro_cmds = {'status', 'inspect-live'}
    con = _open_db(args.db, ro=(args.ro or args.cmd in ro_cmds))
    try:
        if args.cmd == 'status':
            out = get_real_send_management_status(con)
        elif args.cmd == 'inspect-live':
            ad = DSA.DingTalkReadOnlyAdapter(db=con)
            hom = _check_homonymous_ambiguity(con, args.room_id)
            vt = ad.validate_target({'room_id': args.room_id, 'account_id': _resolve_acct(con)}) if hom.get('ok') else hom
            out = {'ok': bool(vt.get('ok')), 'validation': vt, 'capabilities': ad.inspect_capabilities()}
        elif args.cmd == 'set-config':
            out = save_real_send_policy(con, json.loads(args.json))
        elif args.cmd == 'emergency-stop':
            out = trigger_real_send_emergency_stop(con, reason=args.reason)
        elif args.cmd == 'clear-emergency-stop':
            out = clear_real_send_emergency_stop(con)
        elif args.cmd == 'create-confirmation':
            body = base64.b64decode(args.body_b64).decode('utf-8')
            eids = [int(x) for x in args.trigger_ids.split(',') if x.strip().isdigit()]
            out = create_manual_confirmation(
                con, room_id=args.room_id, body=body, person_id=args.person_id,
                trigger_event_ids=eids, decision_id=args.decision_id,
                draft_id=args.draft_id, draft_version=args.draft_version,
                context_version=args.context_version, send_intent=(args.send_intent or None),
                bound_window_number=int(args.window_number or 0),
                bound_dingtalk_pid=int(args.dingtalk_pid or 0),
                mode=args.mode, ttl_sec=args.ttl,
            )
        elif args.cmd == 'cancel-confirmation':
            out = cancel_confirmation(con, args.confirmation_id)
        elif args.cmd == 'execute-confirmed':
            body = base64.b64decode(args.body_b64).decode('utf-8')
            if args.simulate:
                conf = get_confirmation(con, args.confirmation_id)
                ad = DSA.SimulationAdapter(db=con, active_room_id=(conf['room_id'] if conf else None))
            else:
                ad = DSA.DingTalkRealSendAdapter(db=con, allow_enter_fallback=bool(args.allow_enter_fallback))
            out = execute_confirmed_real_send(con, confirmation_id=args.confirmation_id, body=body, adapter=ad)
        elif args.cmd == 'reconcile':
            out = reconcile_outcome_unknown(con, args.receipt_id)
        elif args.cmd == 'reconfirm-account':
            import background_sync as BGS
            rec = BGS.confirm_account_binding(
                con, account_id=_resolve_acct(con), self_label=args.self_label,
                dingtalk_pid=(args.dingtalk_pid if args.dingtalk_pid > 0 else None),
                source='user_reconfirmed_binding', expires_after_sec=7 * 86400.0,
            )
            out = {'ok': True, 'binding': rec}
        else:
            out = {'ok': False, 'error': 'unknown_cmd'}
        print(json.dumps(out, ensure_ascii=False))
    finally:
        con.close()


if __name__ == '__main__':
    main()
