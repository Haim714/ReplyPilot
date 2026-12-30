#!/usr/bin/env python3
"""Phase 3 Round 6 (Build 4012 · P0-01..P0-06):
Non-Current Session Full-Body Auto-Sync Orchestrator, Multi-Stage Unread Demand &
First-Sync Historical Boundary Integrity Engine, Full Cross-Page Snapshot Continuity
Verifier, Transaction-Safe Schema Init, Real User-Activity Operation Guards (Keyboard,
Mouse Move/Click/Right-Click, Scroll/Trackpad, App Switch, Occlusion), Pre-Write
Conversation Identity Verification & Silent Multi-Window Ingestion.
"""
import argparse
import collections
import fcntl
import json
import math
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

V4_DIR = Path(__file__).resolve().parent
if str(V4_DIR) not in sys.path:
    sys.path.insert(0, str(V4_DIR))

import config
import room_identity as RI
import build_version as BV

CODE_BUILD_VERSION = BV.CODE_BUILD_VERSION
SWITCH_BIN = V4_DIR / 'session_switch'
EXTRA_WINDOWS_BIN = V4_DIR / 'extra_windows_reader'
LOCK_FILE = V4_DIR / '.autosync-lock'

SYNC_MODES = ('silent', 'idle_auto_sync', 'natural_open')
SYNC_MODE_LABELS = {
    'silent': '静默同步（默认 · 不切会话不改已读）',
    'idle_auto_sync': '空闲自动补录（可能改变已读状态）',
    'natural_open': '自然打开补录（切回后自动补全）',
}

INTEGRITY_STATUSES = (
    'complete_verified',
    'partial_gap',
    'waiting_evidence',
    'identity_unconfirmed',
    'count_mismatch',
    'history_only',
    'initial_boundary_unverified',
    'snapshot_gap',
    'failed',
)

RETRY_BACKOFF_SCHEDULE = (30.0, 60.0, 180.0, 600.0, 1200.0)
DEFAULT_MAX_RETRIES = 5

DEFAULT_SYNC_CONFIG = {
    'mode': 'silent',                  # DEFAULT OFF for auto-switching!
    'paused': False,                   # One-click global pause for auto operations
    'pause_reason': '',
    'idle_threshold_sec': 25.0,        # Require user idle >= 25s before idle auto-switch
    'read_state_warning_acked': False, # Must be True to activate idle_auto_sync
    'max_scroll_up_steps': 8,          # Bounded scroll-up for 10+ consecutive unread messages
    'burst_settle_sec': 4.0,           # P1-04: settle rapid consecutive incoming messages
    'auto_restore_origin': True,
}

# Exact 9 per-conversation statuses required by P2-01
ROOM_STATUS_LABELS = {
    'synced_complete': '已完整同步',
    'new_message_detected': '发现新消息',
    'preview_only': '仅有预览',
    'waiting_idle_sync': '等待空闲补录',
    'syncing_now': '正在补录',
    'identity_unconfirmed': '身份待确认',
    'possible_missing_messages': '消息可能缺失',
    'awaiting_user_open': '等待用户打开',
    'sync_failed': '同步失败',
}

BATCH_SCHEMA_STMTS = (
    """CREATE TABLE IF NOT EXISTS session_sync_batches(
        id INTEGER PRIMARY KEY,
        task_id INTEGER,
        room_id INTEGER,
        room_hash TEXT NOT NULL,
        title TEXT NOT NULL,
        first_unread_count INTEGER NOT NULL DEFAULT 0,
        latest_unread_count INTEGER NOT NULL DEFAULT 0,
        peak_unread_count INTEGER NOT NULL DEFAULT 0,
        unread_history_json TEXT NOT NULL DEFAULT '[]',
        expected_incoming_count INTEGER NOT NULL DEFAULT 0,
        verified_incoming_count INTEGER NOT NULL DEFAULT 0,
        unread_drop_reason TEXT,
        integrity_evidence_json TEXT NOT NULL DEFAULT '{}',
        last_verified_anchor TEXT,
        is_initial_sync INTEGER NOT NULL DEFAULT 0,
        initial_page_snapshot_id INTEGER,
        initial_upper_event_id INTEGER,
        initial_lower_event_id INTEGER,
        initial_upper_position INTEGER,
        baseline_event_id INTEGER,
        baseline_message_key TEXT,
        baseline_position INTEGER,
        latest_preview_hash TEXT,
        latest_preview_text TEXT,
        preview_history_json TEXT NOT NULL DEFAULT '[]',
        fetched_other_count INTEGER NOT NULL DEFAULT 0,
        fetched_self_count INTEGER NOT NULL DEFAULT 0,
        fetched_total_count INTEGER NOT NULL DEFAULT 0,
        history_backfill_count INTEGER NOT NULL DEFAULT 0,
        tail_preview_matched INTEGER NOT NULL DEFAULT 0,
        baseline_bridge_verified INTEGER NOT NULL DEFAULT 0,
        has_gap INTEGER NOT NULL DEFAULT 0,
        need_scroll_up INTEGER NOT NULL DEFAULT 0,
        gap_reason TEXT,
        batch_state TEXT NOT NULL DEFAULT 'open',
        integrity_status TEXT NOT NULL DEFAULT 'waiting_evidence',
        sync_mode_used TEXT,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        next_retry_at REAL,
        max_retries INTEGER NOT NULL DEFAULT 5,
        superseded_by_batch_id INTEGER,
        last_restore_verified INTEGER,
        last_restore_reason TEXT,
        last_user_takeover INTEGER NOT NULL DEFAULT 0,
        last_incoming_at REAL,
        last_error TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        completed_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_sync_batches_state ON session_sync_batches(batch_state, room_hash)",
    "CREATE INDEX IF NOT EXISTS idx_sync_batches_room ON session_sync_batches(room_id, batch_state)",
    """CREATE TABLE IF NOT EXISTS session_sync_attempts(
        id INTEGER PRIMARY KEY,
        batch_id INTEGER NOT NULL REFERENCES session_sync_batches(id),
        attempt_no INTEGER NOT NULL,
        sync_mode TEXT NOT NULL DEFAULT 'idle_auto_sync',
        started_at REAL NOT NULL,
        finished_at REAL,
        stage TEXT NOT NULL DEFAULT 'init',
        ok INTEGER NOT NULL DEFAULT 0,
        failure_reason TEXT,
        fetched_other_count INTEGER NOT NULL DEFAULT 0,
        fetched_self_count INTEGER NOT NULL DEFAULT 0,
        history_backfill_count INTEGER NOT NULL DEFAULT 0,
        identity_verified INTEGER NOT NULL DEFAULT 0,
        identity_reason TEXT,
        user_takeover INTEGER NOT NULL DEFAULT 0,
        restore_verified INTEGER,
        restore_reason TEXT,
        frontmost_restored INTEGER,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS idx_sync_attempts_batch ON session_sync_attempts(batch_id, attempt_no)",
)

_BATCH_EXTRA_COLS = (
    ('integrity_status', "TEXT NOT NULL DEFAULT 'waiting_evidence'"),
    ('history_backfill_count', 'INTEGER NOT NULL DEFAULT 0'),
    ('attempt_count', 'INTEGER NOT NULL DEFAULT 0'),
    ('next_retry_at', 'REAL'),
    ('max_retries', f'INTEGER NOT NULL DEFAULT {DEFAULT_MAX_RETRIES}'),
    ('superseded_by_batch_id', 'INTEGER'),
    ('last_restore_verified', 'INTEGER'),
    ('last_restore_reason', 'TEXT'),
    ('last_user_takeover', 'INTEGER NOT NULL DEFAULT 0'),
    ('peak_unread_count', 'INTEGER NOT NULL DEFAULT 0'),
    ('unread_history_json', "TEXT NOT NULL DEFAULT '[]'"),
    ('expected_incoming_count', 'INTEGER NOT NULL DEFAULT 0'),
    ('verified_incoming_count', 'INTEGER NOT NULL DEFAULT 0'),
    ('unread_drop_reason', 'TEXT'),
    ('integrity_evidence_json', "TEXT NOT NULL DEFAULT '{}'"),
    ('last_verified_anchor', 'TEXT'),
    ('is_initial_sync', 'INTEGER NOT NULL DEFAULT 0'),
    ('initial_page_snapshot_id', 'INTEGER'),
    ('initial_upper_event_id', 'INTEGER'),
    ('initial_lower_event_id', 'INTEGER'),
    ('initial_upper_position', 'INTEGER'),
    ('state_version', 'INTEGER NOT NULL DEFAULT 1'),
    ('history_isolated', 'INTEGER NOT NULL DEFAULT 0'),
    ('manual_boundary_confirmed', 'INTEGER NOT NULL DEFAULT 0'),
    ('manual_boundary_note', 'TEXT'),
    ('manual_boundary_confirmed_at', 'TEXT'),
    ('manual_boundary_prev_state', 'TEXT'),
)


def _cols(db, table):
    return {r[1] for r in db.execute(f'pragma table_info({table})')}


def ensure_tables(db):
    """P0-04: Transaction-safe schema initialization.

    NEVER calls `db.executescript()` (which forces an implicit COMMIT of any open caller transaction!).
    Fast-path check runs pure read-only `pragma table_info` so repeated calls during active
    transactions perform ZERO DDL and ZERO commits.
    """
    try:
        qo = db.execute('pragma query_only').fetchone()[0]
    except sqlite3.Error:
        qo = 0
    if qo:
        return

    bc = _cols(db, 'session_sync_batches')
    ac = _cols(db, 'session_sync_attempts')
    has_cl = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='capture_links'").fetchone())
    has_cl_idx = (not has_cl) or bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_capture_links_event_snap'").fetchone())
    if bc and ac and has_cl_idx and all(name in bc for name, _ in _BATCH_EXTRA_COLS):
        return

    # Execute individual statements via db.execute() (NO executescript() implicit commit!)
    for stmt in BATCH_SCHEMA_STMTS:
        db.execute(stmt)
    if has_cl:
        db.execute("CREATE INDEX IF NOT EXISTS idx_capture_links_event_snap ON capture_links(event_id, snapshot_id)")
    bc = _cols(db, 'session_sync_batches')
    added_cols = set()
    for name, ddl in _BATCH_EXTRA_COLS:
        if name not in bc:
            db.execute(f'ALTER TABLE session_sync_batches ADD COLUMN {name} {ddl}')
            added_cols.add(name)
    if 'integrity_status' in added_cols:
        db.execute(
            "UPDATE session_sync_batches SET integrity_status = CASE "
            "WHEN batch_state='completed' THEN 'complete_verified' "
            "WHEN batch_state='partial_gap' THEN 'partial_gap' "
            "WHEN batch_state='identity_unconfirmed' THEN 'identity_unconfirmed' "
            "WHEN batch_state='failed' THEN 'failed' "
            "ELSE 'waiting_evidence' END "
            "WHERE integrity_status='waiting_evidence' AND batch_state!='open'"
        )
    if 'peak_unread_count' in added_cols or 'expected_incoming_count' in added_cols:
        db.execute(
            "UPDATE session_sync_batches SET "
            "peak_unread_count = MAX(coalesce(peak_unread_count,0), coalesce(first_unread_count,0), coalesce(latest_unread_count,0)), "
            "expected_incoming_count = CASE WHEN coalesce(expected_incoming_count,0)=0 "
            "THEN MAX(coalesce(first_unread_count,0), coalesce(latest_unread_count,0)) ELSE expected_incoming_count END, "
            "verified_incoming_count = CASE WHEN coalesce(verified_incoming_count,0)=0 AND batch_state='completed' "
            "THEN coalesce(fetched_other_count,0) ELSE coalesce(verified_incoming_count,0) END, "
            "is_initial_sync = CASE WHEN baseline_event_id IS NULL AND baseline_position IS NULL THEN 1 ELSE 0 END"
        )


def reconcile_superseded_echo(db, room_id, batch_id):
    """Normalize only a zero-row sidebar echo with an existing, independently proven replacement."""
    if db.in_transaction:
        return False
    with db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('''SELECT b.id, p.id, b.baseline_event_id, b.state_version
            FROM session_sync_batches b
            JOIN session_sync_batches p ON p.id=b.superseded_by_batch_id AND p.id<b.id
                AND p.task_id=b.task_id AND p.room_id=b.room_id AND p.room_hash=b.room_hash AND p.title=b.title
            JOIN conversations c ON c.id=b.room_id AND c.kind='direct' AND c.platform='dingtalk' AND c.title=b.title
            JOIN context_events e ON e.id=b.baseline_event_id AND e.room=c.id AND e.direction='other'
                AND e.message_key=b.baseline_message_key AND e.position=b.baseline_position AND e.body=b.latest_preview_text
            JOIN discovery_messages d ON d.id=json_extract(p.integrity_evidence_json,'$.confirmed_chain.current_preview')
                AND d.room_id=c.id AND d.room_hash=b.room_hash AND d.source='session_list' AND d.linked_event_id=e.id
                AND d.preview_hash=b.latest_preview_hash AND d.preview_hint=e.body AND d.unread=b.first_unread_count
                AND b.created_at BETWEEN d.first_seen AND d.last_seen AND d.status='superseded'
            JOIN real_send_receipts r ON r.id=json_extract(p.integrity_evidence_json,'$.confirmed_chain.receipt')
                AND r.room_id=c.id AND r.self_event_id=p.baseline_event_id AND r.is_simulated=0
                AND r.anomaly=0 AND r.needs_manual_check=0 AND r.final_status IN ('CONFIRMED_LOCAL','DELIVERED')
            JOIN snapshots s ON s.id=json_extract(p.integrity_evidence_json,'$.confirmed_chain.current_snapshot')
                AND s.room=c.id AND s.status='saved'
            JOIN session_sync_batches n ON n.id=(SELECT min(id) FROM session_sync_batches
                WHERE room_id=c.id AND id>b.id AND superseded_by_batch_id IS NULL)
                AND n.task_id=b.task_id AND n.room_hash=b.room_hash AND n.baseline_event_id=e.id
                AND n.baseline_message_key=e.message_key AND n.baseline_position=e.position
                AND n.batch_state='completed' AND n.integrity_status='complete_verified' AND n.has_gap=0
                AND json_extract(n.integrity_evidence_json,'$.badge_carry.previous_batch')=p.id
                AND json_extract(n.integrity_evidence_json,'$.badge_carry.previous_preview')=d.id
                AND json_extract(n.integrity_evidence_json,'$.badge_carry.previous_snapshot')=s.id
                AND json_extract(n.integrity_evidence_json,'$.badge_carry.carried')=d.unread
            WHERE b.room_id=? AND b.id=? AND b.batch_state='partial_gap' AND b.integrity_status='partial_gap'
              AND b.gap_reason='no_incoming_other_messages_fetched_yet' AND b.history_isolated=0 AND b.is_initial_sync=0
              AND b.fetched_total_count=0 AND b.fetched_self_count=0 AND b.fetched_other_count=0
              AND b.verified_incoming_count=0 AND b.history_backfill_count=0 AND b.has_gap=1
              AND b.expected_incoming_count=d.unread AND b.latest_unread_count=d.unread AND b.peak_unread_count=d.unread
              AND json_array_length(b.unread_history_json)=1 AND json_extract(b.unread_history_json,'$[0].unread')=d.unread
              AND p.superseded_by_batch_id IS NULL AND p.history_isolated=0 AND p.has_gap=0
              AND p.batch_state='completed' AND p.integrity_status='complete_verified' AND p.baseline_bridge_verified=1
              AND p.tail_preview_matched=1 AND p.latest_preview_hash=d.preview_hash AND p.latest_preview_text=e.body
              AND p.latest_unread_count=d.unread AND p.peak_unread_count=d.unread AND p.expected_incoming_count=d.unread
              AND p.baseline_position+p.verified_incoming_count=e.position AND p.verified_incoming_count>0
              AND json_extract(p.integrity_evidence_json,'$.confirmed_chain.tail')=e.id
              AND e.id=(SELECT event_id FROM capture_links WHERE snapshot_id=s.id ORDER BY row_index DESC LIMIT 1)
              AND NOT EXISTS(SELECT 1 FROM pending_work WHERE room=c.id)
              AND NOT EXISTS(SELECT 1 FROM sync_gaps WHERE room=c.id AND state!='resolved')''',
            (room_id,batch_id)).fetchone()
        if not row:
            return False
        # Keep the original gap fields, preview history and provenance for audit.
        return db.execute('''UPDATE session_sync_batches SET batch_state='superseded',
            state_version=state_version+1,updated_at=CURRENT_TIMESTAMP
            WHERE id=? AND superseded_by_batch_id=? AND baseline_event_id=? AND state_version=?''',tuple(row)).rowcount==1


def migrate_historical_batches(db):
    """P0-04 + P1-04: Non-destructive, fully idempotent migration for historical batches & audit rows.

    - NEVER deletes any row from `session_sync_batches`.
    - Links older failed batches with same (task_id, room_hash, baseline_event_id) to their
      superseding completed batch via `superseded_by_batch_id`.
    - Copies any stale `last_error` from a completed batch into `session_sync_attempts` before
      clearing `session_sync_batches.last_error`.
    - Backfills `peak_unread_count`, `expected_incoming_count`, `verified_incoming_count`,
      and `is_initial_sync` idempotently.
    """
    ensure_tables(db)
    report = {'superseded_linked': 0, 'cleared_stale_errors': 0, 'attempts_backfilled': 0}

    def _do():
        db.execute(
            "UPDATE session_sync_batches SET "
            "peak_unread_count = MAX(coalesce(peak_unread_count,0), coalesce(first_unread_count,0), coalesce(latest_unread_count,0)), "
            "expected_incoming_count = CASE WHEN coalesce(expected_incoming_count,0)=0 "
            "THEN MAX(coalesce(first_unread_count,0), coalesce(latest_unread_count,0)) ELSE expected_incoming_count END, "
            "is_initial_sync = CASE WHEN baseline_event_id IS NULL AND baseline_position IS NULL THEN 1 ELSE is_initial_sync END"
        )
        rows = db.execute(
            "SELECT id, task_id, room_hash, baseline_event_id, batch_state, last_error, "
            "fetched_other_count, fetched_self_count, sync_mode_used, superseded_by_batch_id "
            "FROM session_sync_batches ORDER BY id ASC"
        ).fetchall()
        completed_by_key = {}
        for r in rows:
            bid, tid, rhash, base_id, bstate = r[0], r[1], r[2], r[3], r[4]
            if bstate == 'completed':
                completed_by_key[(tid, rhash, base_id)] = bid

        for r in rows:
            bid, tid, rhash, base_id, bstate, lerr, f_other, f_self, smode, sup_by = r
            has_att = db.execute("SELECT count(*) FROM session_sync_attempts WHERE batch_id=?", (bid,)).fetchone()[0]
            if bstate == 'failed' and sup_by is None:
                comp_id = completed_by_key.get((tid, rhash, base_id))
                if comp_id and comp_id > bid:
                    db.execute(
                        "UPDATE session_sync_batches SET superseded_by_batch_id=?, integrity_status='failed', "
                        "attempt_count=CASE WHEN attempt_count=0 THEN 1 ELSE attempt_count END, "
                        "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (comp_id, bid),
                    )
                    report['superseded_linked'] += 1
                    if has_att == 0:
                        db.execute(
                            "INSERT INTO session_sync_attempts(batch_id, attempt_no, sync_mode, started_at, finished_at, "
                            "stage, ok, failure_reason, fetched_other_count, fetched_self_count, identity_verified) "
                            "VALUES (?,1,?,strftime('%s','now'),strftime('%s','now'),'migrated_historical_failed',0,?,?,?,0)",
                            (bid, smode or 'idle_auto_sync', lerr or 'historical_failed', f_other or 0, f_self or 0),
                        )
                        report['attempts_backfilled'] += 1
            elif bstate == 'completed':
                if lerr:
                    next_no = (db.execute("SELECT coalesce(max(attempt_no),0) FROM session_sync_attempts WHERE batch_id=?", (bid,)).fetchone()[0]) + 1
                    db.execute(
                        "INSERT INTO session_sync_attempts(batch_id, attempt_no, sync_mode, started_at, finished_at, "
                        "stage, ok, failure_reason, fetched_other_count, fetched_self_count, identity_verified) "
                        "VALUES (?,?,?,strftime('%s','now'),strftime('%s','now'),'migrated_prior_error_before_recovery',0,?,0,0,0)",
                        (bid, next_no, smode or 'idle_auto_sync', lerr),
                    )
                    db.execute(
                        "INSERT INTO session_sync_attempts(batch_id, attempt_no, sync_mode, started_at, finished_at, "
                        "stage, ok, failure_reason, fetched_other_count, fetched_self_count, identity_verified) "
                        "VALUES (?,?,?,strftime('%s','now'),strftime('%s','now'),'migrated_completed_recovery',1,NULL,?,?,1)",
                        (bid, next_no + 1, smode or 'idle_auto_sync', f_other or 0, f_self or 0),
                    )
                    db.execute(
                        "UPDATE session_sync_batches SET last_error=NULL, integrity_status='complete_verified', "
                        "attempt_count=CASE WHEN attempt_count<? THEN ? ELSE attempt_count END, "
                        "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (next_no + 1, next_no + 1, bid),
                    )
                    report['cleared_stale_errors'] += 1
                    report['attempts_backfilled'] += 2
                elif has_att == 0:
                    db.execute(
                        "INSERT INTO session_sync_attempts(batch_id, attempt_no, sync_mode, started_at, finished_at, "
                        "stage, ok, failure_reason, fetched_other_count, fetched_self_count, identity_verified) "
                        "VALUES (?,1,?,strftime('%s','now'),strftime('%s','now'),'migrated_completed',1,NULL,?,?,1)",
                        (bid, smode or 'idle_auto_sync', f_other or 0, f_self or 0),
                    )
                    db.execute(
                        "UPDATE session_sync_batches SET integrity_status='complete_verified', "
                        "attempt_count=CASE WHEN attempt_count=0 THEN 1 ELSE attempt_count END WHERE id=?",
                        (bid,),
                    )
                    report['attempts_backfilled'] += 1

    if db.in_transaction:
        _do()
    else:
        with db:
            _do()
    return report


def get_sync_config(db):
    cfg = dict(DEFAULT_SYNC_CONFIG)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_state'").fetchone():
        return cfg
    row = db.execute("SELECT value FROM sync_state WHERE key='sync_mode_config'").fetchone()
    if row and row[0]:
        try:
            loaded = json.loads(row[0])
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except (ValueError, TypeError):
            pass
    if cfg.get('mode') not in SYNC_MODES:
        cfg['mode'] = 'silent'
    return cfg


def save_sync_config(db, patch):
    cfg = get_sync_config(db)
    for k in DEFAULT_SYNC_CONFIG:
        if k in (patch or {}):
            cfg[k] = patch[k]
    if cfg.get('mode') not in SYNC_MODES:
        raise ValueError(f"unsupported sync mode: {cfg.get('mode')}")
    if cfg['mode'] == 'idle_auto_sync' and not cfg.get('read_state_warning_acked'):
        raise ValueError('开启空闲自动补录前必须明确确认「可能改变消息已读状态」提示')
    sql = "INSERT OR REPLACE INTO sync_state(key, value, updated_at) VALUES ('sync_mode_config', ?, CURRENT_TIMESTAMP)"
    val = json.dumps(cfg, ensure_ascii=False)
    if db.in_transaction:
        db.execute(sql, (val,))
    else:
        with db:
            db.execute(sql, (val,))
    return cfg


def set_global_pause(db, paused, reason=''):
    """One-click global pause / resume for all automatic switching operations."""
    cfg = get_sync_config(db)
    cfg['paused'] = bool(paused)
    cfg['pause_reason'] = str(reason or ('用户一键暂停自动补录' if paused else ''))
    sql = "INSERT OR REPLACE INTO sync_state(key, value, updated_at) VALUES ('sync_mode_config', ?, CURRENT_TIMESTAMP)"
    val = json.dumps(cfg, ensure_ascii=False)
    if db.in_transaction:
        db.execute(sql, (val,))
    else:
        with db:
            db.execute(sql, (val,))
    return cfg


# ── P0-01 + P0-02 + P0-06: Strict Batch Integrity, First-Sync Boundary & Snapshot Continuity Engine ──

def _room_baseline(db, room_id):
    if room_id is None:
        return None, None, None
    row = db.execute(
        "SELECT id, message_key, position FROM context_events WHERE room=? AND position IS NOT NULL "
        "ORDER BY position DESC, id DESC LIMIT 1",
        (room_id,),
    ).fetchone()
    return (row[0], row[1], row[2]) if row else (None, None, None)


def _has_open_room_conflict(db, room_id):
    if room_id is None:
        return False
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_conflicts'").fetchone():
        return False
    for (craw,) in db.execute("SELECT candidate_room_ids FROM conversation_conflicts WHERE status='open'").fetchall():
        try:
            if int(room_id) in [int(x) for x in json.loads(craw or '[]')]:
                return True
        except Exception:
            pass
    return False


def _next_retry_delay(attempt_no):
    idx = max(0, min(int(attempt_no) - 1, len(RETRY_BACKOFF_SCHEDULE) - 1))
    return float(RETRY_BACKOFF_SCHEDULE[idx])


def _start_attempt(db, batch_id, sync_mode='idle_auto_sync', now_ts=None):
    ensure_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    cur_no = db.execute("SELECT coalesce(max(attempt_no),0) FROM session_sync_attempts WHERE batch_id=?", (batch_id,)).fetchone()[0] + 1
    aid = db.execute(
        "INSERT INTO session_sync_attempts(batch_id, attempt_no, sync_mode, started_at, stage) VALUES (?,?,?,?,'started')",
        (batch_id, cur_no, sync_mode, ts),
    ).lastrowid
    db.execute(
        "UPDATE session_sync_batches SET attempt_count=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (cur_no, batch_id),
    )
    return aid, cur_no


def _finish_attempt(db, attempt_id, stage, ok=False, failure_reason=None, fetched_other=0, fetched_self=0,
                    history_backfill=0, identity_verified=False, identity_reason=None, user_takeover=False,
                    restore_verified=None, restore_reason=None, frontmost_restored=None, now_ts=None):
    if attempt_id is None:
        return
    ts = float(now_ts if now_ts is not None else time.time())
    db.execute(
        """UPDATE session_sync_attempts SET
            finished_at=?, stage=?, ok=?, failure_reason=?,
            fetched_other_count=?, fetched_self_count=?, history_backfill_count=?,
            identity_verified=?, identity_reason=?, user_takeover=?,
            restore_verified=coalesce(?, restore_verified),
            restore_reason=coalesce(?, restore_reason),
            frontmost_restored=coalesce(?, frontmost_restored)
           WHERE id=?""",
        (
            ts, stage, 1 if ok else 0, failure_reason,
            int(fetched_other or 0), int(fetched_self or 0), int(history_backfill or 0),
            1 if identity_verified else 0, identity_reason, 1 if user_takeover else 0,
            (1 if restore_verified else 0) if restore_verified is not None else None,
            restore_reason,
            (1 if frontmost_restored else 0) if frontmost_restored is not None else None,
            attempt_id,
        ),
    )


def record_initial_sync_bounds(db, batch_id, room_id):
    """P0-02: Capture the FIRST visible page's upper/lower event bounds & snapshot_id on an initial sync.

    Idempotent: only writes when `initial_upper_event_id IS NULL` so subsequent upward scrolling
    NEVER overwrites the original first-capture boundary!
    """
    ensure_tables(db)
    if batch_id is None or room_id is None:
        return None
    row = db.execute(
        "SELECT is_initial_sync, baseline_event_id, initial_upper_event_id FROM session_sync_batches WHERE id=?",
        (batch_id,),
    ).fetchone()
    if not row or row[2] is not None:
        return None
    is_init = bool(row[0] or row[1] is None)
    if not is_init:
        return None
    ev_rows = db.execute(
        "SELECT id, position FROM context_events WHERE room=? AND position IS NOT NULL ORDER BY position ASC, id ASC",
        (room_id,),
    ).fetchall()
    if not ev_rows:
        return None
    upper_eid, upper_pos = ev_rows[0][0], ev_rows[0][1]
    lower_eid = ev_rows[-1][0]
    snap_row = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='snapshots'").fetchone():
        snap_row = db.execute(
            "SELECT id FROM snapshots WHERE room=? AND status='saved' ORDER BY id ASC LIMIT 1",
            (room_id,),
        ).fetchone()
    snap_id = snap_row[0] if snap_row else None
    db.execute(
        """UPDATE session_sync_batches SET
            is_initial_sync=1,
            initial_page_snapshot_id=coalesce(initial_page_snapshot_id, ?),
            initial_upper_event_id=?,
            initial_lower_event_id=?,
            initial_upper_position=?
           WHERE id=? AND initial_upper_event_id IS NULL""",
        (snap_id, upper_eid, lower_eid, upper_pos, batch_id),
    )
    return {
        'snapshot_id': snap_id, 'upper_event_id': upper_eid,
        'lower_event_id': lower_eid, 'upper_position': upper_pos,
    }


def _baseline_from_event_id(db, room_id, event_id):
    """Resolve (event_id, message_key, position) for an explicit pre-burst baseline event."""
    if room_id is None or event_id is None:
        return None, None, None
    row = db.execute(
        "SELECT id, message_key, position FROM events WHERE room=? AND id=?",
        (room_id, int(event_id)),
    ).fetchone()
    if not row:
        return None, None, None
    return row[0], row[1], row[2]


def record_incoming_batch(db, task_id, room_id, room_hash, title, unread, preview_hash, preview_text,
                          linked_event_id=None, now_ts=None, unread_drop_reason=None,
                          explicit_baseline_event_id=None, allow_create_even_if_linked=False):
    """Create or REUSE an active/retryable business batch in `session_sync_batches`.

    Invariants (Round 7 · P0-01 + P0-02 + P0-04 + P1-01):
    - Tracks `peak_unread_count`, `unread_history_json`, `expected_incoming_count`, `unread_drop_reason`,
      and monotonic `state_version` (bumped on every demand/preview change so stale evaluations cannot close it).
    - Supports `explicit_baseline_event_id` so first-discovery / body-before-preview paths NEVER anchor on
      already-inserted new messages.
    - P1-01: When an existing open batch is an uncertain historical initial sync (`initial_boundary_unverified`)
      and a brand-new incoming wave arrives after its verified tail, automatically isolates the historical
      batch (`history_isolated=1`, preserving all evidence without forcing completion) and opens a fresh
      independent live batch anchored at the latest verified tail!
    - Never creates spurious `unread=0` open batches for unopened sidebar rooms (`room_id is None and unread == 0`).
    """
    ensure_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    unr = max(0, int(unread or 0))
    open_row = db.execute(
        "SELECT id, first_unread_count, latest_unread_count, peak_unread_count, unread_history_json, "
        "expected_incoming_count, verified_incoming_count, unread_drop_reason, "
        "baseline_event_id, baseline_message_key, baseline_position, preview_history_json, "
        "batch_state, latest_preview_hash, max_retries, attempt_count, "
        "coalesce(integrity_status,'waiting_evidence'), coalesce(is_initial_sync,0), initial_lower_event_id "
        "FROM session_sync_batches "
        "WHERE (room_hash=? OR (? IS NOT NULL AND room_id=?)) AND superseded_by_batch_id IS NULL AND coalesce(history_isolated,0)=0 "
        "AND batch_state IN ('open','syncing','partial_gap','identity_unconfirmed','failed','waiting_target_visible') "
        "ORDER BY id DESC LIMIT 1",
        (room_hash, room_id, room_id),
    ).fetchone()

    # P1-01: Isolate an unverified historical initial-sync batch when a genuinely NEW live wave arrives
    # on a room that already has verified events, so historical uncertainty never permanently blocks future sync!
    if open_row is not None and room_id is not None:
        old_ist = open_row[16]
        old_is_init = bool(open_row[17])
        old_ph = open_row[13]
        old_lower_eid = open_row[18]
        has_new_wave = bool(
            (preview_hash and old_ph and preview_hash != old_ph and (unr > 0 or linked_event_id is None or (old_lower_eid is not None and linked_event_id is not None and int(linked_event_id) > int(old_lower_eid))))
            or (unr > 0 and old_ph and preview_hash and preview_hash != old_ph)
        )
        if old_ist == 'initial_boundary_unverified' and old_is_init and has_new_wave:
            db.execute(
                "UPDATE session_sync_batches SET history_isolated=1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (open_row[0],),
            )
            if explicit_baseline_event_id is None and old_lower_eid is not None:
                explicit_baseline_event_id = old_lower_eid
            open_row = None

    if open_row is None:
        if linked_event_id is not None and unr == 0 and not allow_create_even_if_linked:
            return None
        if room_id is None and unr == 0:
            return None
        base_id, base_key, base_pos = _baseline_from_event_id(db, room_id, explicit_baseline_event_id)
        if base_id is None:
            base_id, base_key, base_pos = _room_baseline(db, room_id)
        is_init = 1 if (base_id is None and base_pos is None) else 0
        hist = [preview_hash] if preview_hash else []
        uhist = [{'at': round(ts, 1), 'unread': unr, 'delta': unr, 'preview_hash': preview_hash or ''}]
        anchor_str = f"ev:{base_id}|pos:{base_pos}|key:{base_key or ''}" if base_id is not None else 'initial_no_baseline'
        bid = db.execute(
            """INSERT INTO session_sync_batches(
                task_id, room_id, room_hash, title,
                first_unread_count, latest_unread_count, peak_unread_count,
                unread_history_json, expected_incoming_count, verified_incoming_count,
                last_verified_anchor, is_initial_sync,
                baseline_event_id, baseline_message_key, baseline_position,
                latest_preview_hash, latest_preview_text, preview_history_json,
                batch_state, integrity_status, state_version, last_incoming_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open','waiting_evidence',1,?)""",
            (
                task_id, room_id, room_hash, title,
                unr, unr, unr,
                json.dumps(uhist, ensure_ascii=False), unr, 0,
                anchor_str, is_init,
                base_id, base_key, base_pos,
                preview_hash, (preview_text or '')[:120], json.dumps(hist),
                ts,
            ),
        ).lastrowid
        return bid

    (bid, first_unr, prev_unr, peak_unr, uhist_raw, exp_inc, ver_inc, old_drop_reason,
     base_id, base_key, base_pos, hist_raw, bstate, old_ph, max_ret, att_cnt,
     _old_ist, _old_is_init, _old_lower_eid) = open_row

    try:
        hist = json.loads(hist_raw or '[]')
    except (ValueError, TypeError):
        hist = []
    try:
        uhist = json.loads(uhist_raw or '[]')
        if not isinstance(uhist, list):
            uhist = []
    except (ValueError, TypeError):
        uhist = []

    prev_unr = max(0, int(prev_unr or 0))
    peak_unr = max(int(peak_unr or 0), int(first_unr or 0), prev_unr)
    exp_inc = max(int(exp_inc or 0), peak_unr)

    changed = False
    preview_changed = False
    if preview_hash and preview_hash not in hist:
        hist.append(preview_hash)
        changed = True
        preview_changed = True
    elif preview_hash and preview_hash != old_ph:
        changed = True
        preview_changed = True

    new_peak = max(peak_unr, unr)
    new_expected = exp_inc
    new_drop_reason = old_drop_reason

    if unr > prev_unr:
        changed = True
        if prev_unr == 0 and exp_inc > 0 and any(int(h.get('unread', 0)) == 0 for h in uhist):
            # Multi-stage incoming after a drop-to-zero (e.g. 3 -> 0 -> 2): accumulate phase 2 onto unverified phase 1!
            new_expected = exp_inc + unr
        else:
            # Normal rise (e.g. 1 -> 3 or 3 -> 0 -> 2 -> 4): add exact positive increment
            new_expected = max(exp_inc + (unr - prev_unr), new_peak, unr)
    elif unr < prev_unr:
        # Unread dropped (e.g. phone read 1 -> 3 -> 0 or 2 -> 8 -> 0): NEVER reduce expected demand without proof!
        new_expected = max(exp_inc, new_peak)
        if unread_drop_reason:
            new_drop_reason = str(unread_drop_reason)
        elif not new_drop_reason:
            new_drop_reason = f'unread_dropped_{prev_unr}_to_{unr}_without_local_sync'

    if unr != prev_unr or preview_changed:
        uhist.append({
            'at': round(ts, 1),
            'unread': unr,
            'delta': unr - prev_unr,
            'expected': new_expected,
            'preview_hash': preview_hash or '',
        })
        if len(uhist) > 50:
            uhist = uhist[-50:]

    new_first_unr = first_unr if first_unr > 0 else unr
    reopen = bool(changed and bstate in ('failed', 'waiting_target_visible'))
    new_bstate = 'open' if reopen else bstate
    new_ist = 'waiting_evidence' if reopen else None
    new_max_ret = max(int(max_ret or DEFAULT_MAX_RETRIES), int(att_cnt or 0) + DEFAULT_MAX_RETRIES) if reopen else int(max_ret or DEFAULT_MAX_RETRIES)
    bump_ver = bool(changed or unr != prev_unr)

    db.execute(
        """UPDATE session_sync_batches SET
            task_id=coalesce(?, task_id),
            room_id=coalesce(?, room_id),
            title=?,
            first_unread_count=?,
            latest_unread_count=?,
            peak_unread_count=?,
            unread_history_json=?,
            expected_incoming_count=?,
            unread_drop_reason=?,
            latest_preview_hash=coalesce(?, latest_preview_hash),
            latest_preview_text=coalesce(?, latest_preview_text),
            preview_history_json=?,
            batch_state=?,
            integrity_status=coalesce(?, integrity_status),
            state_version=coalesce(state_version,1) + CASE WHEN ? THEN 1 ELSE 0 END,
            next_retry_at=CASE WHEN ? THEN NULL ELSE next_retry_at END,
            max_retries=?,
            last_incoming_at=CASE WHEN ? THEN ? ELSE last_incoming_at END,
            updated_at=CURRENT_TIMESTAMP
           WHERE id=?""",
        (
            task_id, room_id, title,
            new_first_unr, unr, new_peak,
            json.dumps(uhist, ensure_ascii=False), new_expected, new_drop_reason,
            preview_hash, (preview_text or '')[:120] if preview_text else None,
            json.dumps(hist), new_bstate, new_ist,
            1 if bump_ver else 0,
            1 if reopen else 0, new_max_ret,
            1 if changed else 0, ts, bid,
        ),
    )
    return bid


def _check_snapshot_bridge(db, room_id, cur_base_pos, forward_ids, base_id=None, base_key=None):
    """P0-04 (Round 7): Strict Trusted-Baseline Snapshot Overlap-Graph BFS with Intra-Snapshot Contiguity & Bounded Scope.

    Fixes the older-history false-seed vulnerability:
    - ONLY snapshots containing the EXACT trusted baseline event (`base_id` / `base_key`, or exact `position == cur_base_pos`
      when no ID/key exists) are trusted BFS seeds — an arbitrary older historical event (`pos < cur_base_pos`, e.g. ev#99)
      NEVER turns an unlinked snapshot into a trusted seed!
    - Checks intra-snapshot position contiguity: if a single snapshot skips intermediate room positions (e.g. [pos=6, pos=9, pos=10]
      skipping existing pos=7,8), it is split into separate contiguous segments so an internally gapped snapshot cannot falsely
      bridge across missing messages.
    - Bounded SQL query window (`position >= min_pos - 20` or touching `forward_ids`/`trusted_base_ids`) keeps BFS fast even
      on 50,000+ message rooms.
    """
    if room_id is None or not forward_ids:
        return None, {'mode': 'no_forward_ids'}
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='capture_links'").fetchone():
        return None, {'mode': 'no_capture_links_table'}

    fwd_set = set(int(x) for x in forward_ids)
    ph = ','.join('?' * len(fwd_set))
    fwd_snap_rows = db.execute(
        f"SELECT DISTINCT cl.snapshot_id FROM capture_links cl "
        f"JOIN snapshots s ON s.id=cl.snapshot_id "
        f"WHERE s.room=? AND s.status='saved' AND cl.event_id IN ({ph})",
        (room_id, *sorted(fwd_set)),
    ).fetchall()
    if not fwd_snap_rows:
        return None, {'mode': 'no_snapshots_attached'}

    # 1) Resolve EXACT trusted baseline event IDs (NEVER all `position <= cur_base_pos`!)
    trusted_base_ids = set()
    if base_id is not None:
        r_b = db.execute("SELECT id FROM events WHERE room=? AND id=?", (room_id, int(base_id))).fetchone()
        if r_b:
            trusted_base_ids.add(int(r_b[0]))
    if base_key:
        for (eid,) in db.execute("SELECT id FROM events WHERE room=? AND message_key=?", (room_id, base_key)).fetchall():
            trusted_base_ids.add(int(eid))
    if not trusted_base_ids and cur_base_pos is not None:
        for (eid,) in db.execute("SELECT id FROM events WHERE room=? AND position=?", (room_id, int(cur_base_pos))).fetchall():
            trusted_base_ids.add(int(eid))

    # 2) Compute bounded position window for 50k+ room performance
    fwd_pos_rows = db.execute(
        f"SELECT position FROM events WHERE room=? AND id IN ({ph}) AND position IS NOT NULL",
        (room_id, *sorted(fwd_set)),
    ).fetchall()
    all_window_pos = [int(r[0]) for r in fwd_pos_rows]
    if cur_base_pos is not None:
        all_window_pos.append(int(cur_base_pos))
    min_win_pos = (min(all_window_pos) - 20) if all_window_pos else -1000000
    max_win_pos = (max(all_window_pos) + 20) if all_window_pos else 1000000

    # Existing room positions in this bounded window (to detect intra-snapshot position skips)
    existing_win_pos = {
        int(r[0]) for r in db.execute(
            "SELECT position FROM events WHERE room=? AND position IS NOT NULL AND position BETWEEN ? AND ?",
            (room_id, min_win_pos, max_win_pos),
        ).fetchall()
    }

    # Bounded query: only snapshots touching events in the window or trusted_base_ids/fwd_set
    target_eids = sorted(fwd_set | trusted_base_ids)
    t_ph = ','.join('?' * len(target_eids))
    candidate_sids = {
        r[0] for r in db.execute(
            f"SELECT DISTINCT cl.snapshot_id FROM capture_links cl "
            f"JOIN snapshots s ON s.id=cl.snapshot_id "
            f"JOIN events e ON e.id=cl.event_id "
            f"WHERE s.room=? AND s.status='saved' AND e.room=? "
            f"AND (cl.event_id IN ({t_ph}) OR (e.position IS NOT NULL AND e.position BETWEEN ? AND ?))",
            (room_id, room_id, *target_eids, min_win_pos, max_win_pos),
        ).fetchall()
    }
    if not candidate_sids:
        return False, {'mode': 'no_candidate_snapshots', 'unreachable_events': sorted(fwd_set)[:10]}

    s_ph = ','.join('?' * len(candidate_sids))
    all_links = db.execute(
        f"SELECT cl.snapshot_id, cl.row_index, cl.event_id, e.position FROM capture_links cl "
        f"JOIN events e ON e.id=cl.event_id "
        f"WHERE cl.snapshot_id IN ({s_ph}) AND e.room=? "
        f"ORDER BY cl.snapshot_id ASC, cl.row_index ASC, cl.event_id ASC",
        (*sorted(candidate_sids), room_id),
    ).fetchall()

    # 3) Split each snapshot into contiguous runs (prevents an internally gapped snapshot from falsely bridging!)
    snap_raw = collections.defaultdict(list)
    for sid, ridx, eid, epos in all_links:
        snap_raw[sid].append((int(ridx or 0), int(eid), int(epos) if epos is not None else None))

    seg_events = {}
    seg_idx = 0
    anchor_segs = set()
    min_fwd_id = min(forward_ids) if forward_ids else None

    for sid, rows_in_snap in snap_raw.items():
        current_seg = set()
        prev_pos = None
        for _, eid, epos in rows_in_snap:
            if prev_pos is not None and epos is not None:
                lo, hi = (prev_pos, epos) if prev_pos <= epos else (epos, prev_pos)
                if hi - lo > 1:
                    # Check if any real room event exists strictly between prev_pos and epos
                    skipped_existing = any(p in existing_win_pos for p in range(lo + 1, hi))
                    if skipped_existing and current_seg:
                        seg_events[seg_idx] = current_seg
                        seg_idx += 1
                        current_seg = set()
            current_seg.add(eid)
            if epos is not None:
                prev_pos = epos
        if current_seg:
            seg_events[seg_idx] = current_seg
            seg_idx += 1

    # 4) Identify ONLY trusted baseline seed segments
    for k, evs in seg_events.items():
        if cur_base_pos is not None or trusted_base_ids:
            if evs & trusted_base_ids:
                anchor_segs.add(k)
        else:
            if min_fwd_id in evs:
                anchor_segs.add(k)

    if not anchor_segs:
        return False, {
            'mode': 'no_trusted_baseline_anchor_snapshot',
            'trusted_base_ids': sorted(trusted_base_ids)[:5],
            'forward_snapshots': len(fwd_snap_rows),
            'unreachable_events': sorted(fwd_set)[:10],
        }

    # 5) Overlap-graph BFS strictly from trusted baseline segments
    ev_to_segs = collections.defaultdict(set)
    for k, evs in seg_events.items():
        for eid in evs:
            ev_to_segs[eid].add(k)

    visited_segs = set(anchor_segs)
    queue = collections.deque(anchor_segs)
    reachable_events = set()
    while queue:
        cur_k = queue.popleft()
        evs = seg_events[cur_k]
        reachable_events.update(evs)
        for eid in evs:
            for nb_k in ev_to_segs[eid]:
                if nb_k not in visited_segs:
                    visited_segs.add(nb_k)
                    queue.append(nb_k)

    unreachable = sorted(fwd_set - reachable_events)
    if unreachable:
        return False, {
            'mode': 'snapshot_disjoint_gap',
            'trusted_base_ids': sorted(trusted_base_ids)[:5],
            'anchor_segments': len(anchor_segs),
            'visited_segments': len(visited_segs),
            'total_forward': len(fwd_set),
            'unreachable_count': len(unreachable),
            'unreachable_events': unreachable[:10],
        }

    return True, {
        'mode': 'snapshot_chain_verified',
        'trusted_base_ids': sorted(trusted_base_ids)[:5],
        'anchor_segments': len(anchor_segs),
        'visited_segments': len(visited_segs),
        'total_forward': len(fwd_set),
    }


def _continuous_bubbles(db, sid, links):
    """Ascending snapshot links may span explicit AX clock rows, never unknown bubbles."""
    indices=[idx for _,idx in links]
    if not indices or indices[0]<0 or any(b<=a for a,b in zip(indices,indices[1:])):
        return False
    if indices[-1]-indices[0]==len(indices)-1:
        return True
    from sync import parse_time_label
    rows=json.loads(db.execute('SELECT batch FROM snapshots WHERE id=?',(sid,)).fetchone()[0])
    if not isinstance(rows,list) or indices[-1]>=len(rows):
        return False
    linked=set(indices)
    for idx in range(indices[0]+1,indices[-1]):
        if idx not in linked:
            row=rows[idx]
            if (not isinstance(row,list) or len(row)!=5 or row[1]!='time' or row[0] or row[2]
                    or not isinstance(row[3],str) or parse_time_label(row[3]).get('precision') in (None,'unknown')):
                return False
    return True


def _incremental_badge_carry(db, bid, rid, base_id, tail, count, carry):
    """Prove each badge step after a verified carry, even across a self bubble."""
    if not base_id or not 0 < carry < carry+count <= 32:
        return None
    try:
        prior=db.execute('''SELECT p.id,p.integrity_evidence_json,b.unread_history_json,e.position,
                   e.author,b.room_hash,b.latest_preview_hash,p.latest_preview_hash
            FROM session_sync_batches b JOIN conversations c ON c.id=b.room_id
            JOIN session_sync_batches p ON p.id=(SELECT max(id) FROM session_sync_batches
                WHERE room_id=b.room_id AND id<b.id AND superseded_by_batch_id IS NULL)
            JOIN context_events e ON e.id=b.baseline_event_id AND e.room=c.id
            WHERE b.id=? AND b.room_id=? AND b.baseline_event_id=? AND b.baseline_message_key=e.message_key
              AND e.direction='other' AND c.platform='dingtalk' AND c.kind='direct'
              AND b.superseded_by_batch_id IS NULL AND b.history_isolated=0 AND p.history_isolated=0
              AND p.task_id=b.task_id AND p.room_hash=b.room_hash AND p.title=b.title AND b.title=c.title
              AND p.integrity_status='complete_verified' AND p.batch_state='completed' AND p.has_gap=0
              AND p.tail_preview_matched=1 AND p.baseline_bridge_verified=1 AND p.fetched_self_count=0
              AND p.baseline_position+p.verified_incoming_count=e.position AND p.latest_preview_text=e.body
              AND p.latest_unread_count=? AND p.peak_unread_count=p.latest_unread_count
              AND b.first_unread_count=? AND b.latest_unread_count=? AND b.peak_unread_count=b.latest_unread_count
              AND b.latest_preview_text=(SELECT body FROM context_events WHERE id=? AND room=b.room_id)''',
            (bid,rid,base_id,carry,carry+1,carry+count,tail)).fetchone()
        if not prior:
            return None
        previous,raw,history,pos,author,room_hash,new_hash,old_hash=prior
        evidence=json.loads(raw)
        proof=evidence.get('confirmed_chain') or evidence['badge_carry']
        if proof['carried']+proof['new']!=carry or proof['new']<=0:
            return None
        if 'confirmed_chain' in evidence and (proof['tail']!=base_id or not db.execute('''SELECT 1
            FROM real_send_receipts WHERE id=? AND room_id=? AND self_event_id=? AND is_simulated=0
            AND anomaly=0 AND needs_manual_check=0 AND final_status IN ('CONFIRMED_LOCAL','DELIVERED')''',
            (proof['receipt'],rid,proof['self_event'])).fetchone()):
            return None
        steps=json.loads(history)
        if [step['unread'] for step in steps]!=list(range(carry+1,carry+count+1)):
            return None
        previews=db.execute('''SELECT id,linked_event_id,unread,status,preview_hint,preview_hash,
            unixepoch(first_seen),unixepoch(last_seen),room_hash,matched_at FROM discovery_messages
            WHERE room_id=? AND source='session_list' AND id>=? ORDER BY id LIMIT 34''',
            (rid,proof['current_preview'])).fetchall()
        events=db.execute('''SELECT id,author,position,body,message_key,direction,source,unixepoch(captured_at)
            FROM context_events WHERE room=? AND position>=? ORDER BY position,id LIMIT 34''',(rid,pos)).fetchall()
        if (len(events)!=count+1 or len(previews)!=len(events) or events[0][0]!=base_id
                or events[-1][0]!=tail or previews[0][5]!=old_hash or previews[-1][5]!=new_hash):
            return None
        pages=[]
        for n,(event,preview) in enumerate(zip(events,previews)):
            eid,who,position,body,key,direction,source,captured=event
            mid,linked,badge,status,hint,_,seen,_,room,matched=preview
            if (not key or not body or who!=author or position!=pos+n or direction!='other' or source!='snapshot'
                    or not matched or linked!=eid or hint!=body or room!=room_hash or badge!=carry+n
                    or status not in (('matched','inserted') if n==count else ('superseded',))
                    or db.execute('SELECT count(*) FROM events WHERE message_key=?',(key,)).fetchone()[0]!=1):
                return None
            sid=proof['current_snapshot']
            if n:
                if (not 0<=seen-previews[n-1][7]<=10 or abs(seen-captured)>10
                        or abs(steps[n-1]['at']-captured)>10 or not db.execute('''SELECT 1 FROM multichannel_candidates
                        WHERE room_id=? AND channel='session_list' AND baseline_max_event_id=? AND unread_hint=?
                        AND preview_text=? AND is_truncated=0 AND abs(detected_at-?)<=10''',
                        (rid,eid,badge,body,captured)).fetchone()):
                    return None
                sid=db.execute('SELECT min(snapshot_id) FROM capture_links WHERE event_id=?',(eid,)).fetchone()[0]
                if not sid or sid<=pages[-1]:
                    return None
            links=db.execute('''SELECT l.event_id,l.row_index FROM capture_links l JOIN snapshots s ON s.id=l.snapshot_id
                WHERE s.id=? AND s.room=? AND s.status='saved' ORDER BY l.row_index DESC LIMIT 2''',(sid,rid)).fetchall()
            if not links or links[0][0]!=eid or (n and (len(links)!=2 or links[1][0]!=events[n-1][0]
                    or not _continuous_bubbles(db,sid,links[::-1]))):
                return None
            pages.append(sid)
        return dict(previous_batch=previous,previous_preview=previews[0][0],current_preview=previews[-1][0],
                    previous_snapshot=pages[0],current_snapshot=pages[-1],carried=carry,new=count,steps=pages)
    except (sqlite3.OperationalError,TypeError,KeyError,ValueError,IndexError):
        return None


BADGE_RULE_REVISION = 5


def reconcile_incremental_tail(db, rid, tail):
    """Retry only an exact, linked preview after the last sidebar observation was saved."""
    if not rid or not tail or db.in_transaction:
        return False
    with db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('''SELECT b.id,t.id,b.baseline_event_id,b.fetched_other_count,b.expected_incoming_count,t.unread
            FROM session_sync_batches b JOIN session_sync_tasks t ON t.id=b.task_id
            JOIN context_events e ON e.id=t.linked_event_id AND e.room=t.room_id
            WHERE b.room_id=? AND b.room_id=t.room_id AND e.id=? AND e.direction='other'
              AND b.id=(SELECT max(id) FROM session_sync_batches WHERE room_id=b.room_id AND superseded_by_batch_id IS NULL)
              AND e.position=(SELECT max(position) FROM context_events WHERE room=e.room)
              AND t.task_state='waiting_recheck' AND t.unread=b.latest_unread_count AND t.unread IN (0,b.expected_incoming_count)
              AND t.room_hash=b.room_hash AND t.preview_hash=b.latest_preview_hash AND t.preview_text=e.body
              AND b.integrity_status='count_mismatch' AND b.batch_state='partial_gap'
              AND b.tail_preview_matched=1 AND b.baseline_bridge_verified=1 AND b.fetched_self_count=0
              AND b.history_isolated=0 AND b.is_initial_sync=0 AND b.history_backfill_count=0
              AND NOT EXISTS(SELECT 1 FROM pending_work WHERE room=b.room_id)
              AND NOT EXISTS(SELECT 1 FROM sync_gaps WHERE room=b.room_id AND state!='resolved')''',
            (rid,tail)).fetchone()
        if not row:
            return False
        bid,tid,base,count,expected,unread=row
        kind='badge_carry'
        proof=_incremental_badge_carry(db,bid,rid,base,tail,count,expected-count)
        if not proof and count>=1:
            from self_badge import post_echo
            proof=post_echo(db,bid,rid,base,expected,count)
            kind='confirmed_chain'
        if not proof:
            return False
        result=evaluate_batch_integrity(db,bid,room_id=rid,tail_preview_matched=True,
                                        sync_mode_used='verified_incremental_carry')
        if (result.get('integrity_status')!='complete_verified' or
                result.get('integrity_evidence',{}).get(kind)!=proof):
            db.rollback()
            return False
        # Preserve the observed badge; zeroing it would make the next static scan look new.
        db.execute('''UPDATE session_sync_tasks SET last_confirmed_event_id=linked_event_id,
            last_confirmed_message_key=(SELECT message_key FROM context_events WHERE id=? AND room=?),
            last_confirmed_preview_version=preview_version,task_state='completed_full_body',
            outcome_category='full_body_synced',priority=3,awaiting_new_event=0,
            completed_at=current_timestamp,last_result='verified_incremental_carry' WHERE id=?''',(tail,rid,tid))
        if unread:
            verified=confirmed_badge_link(db,tid)==(proof['current_preview'],tail)
        else:
            # A cleared sidebar is not evidence of delivery or completeness.
            verified=(proof.get('badge_cleared') and proof['tail']==tail and not has_incomplete_batch(db,rid)[0]
                      and db.execute('''SELECT 1 FROM session_sync_tasks t JOIN discovery_messages d
                          ON d.room_id=t.room_id AND d.room_hash=t.room_hash AND d.source=t.source
                          JOIN discovered_sessions s ON s.room_id=t.room_id AND s.source=t.source AND s.room_hash=t.room_hash
                          WHERE t.id=? AND d.id=? AND t.last_confirmed_event_id=d.linked_event_id AND d.linked_event_id=?
                          AND t.preview_hash=d.preview_hash AND s.preview_hash=d.preview_hash AND t.unread=d.unread
                          AND d.unread=s.unread AND d.unread=0 AND t.preview_time IS d.preview_time
                          AND d.preview_time IS s.preview_time AND d.status IN ('matched','inserted')''',
                          (tid,proof['current_preview'],tail)).fetchone())
        if not verified:
            db.rollback()
            return False
    return True


def _verified_badge_carry(db, bid, rid, base_id, tail, count, carry):
    """A passive capture can save a direct message without clearing its sidebar badge."""
    if not (base_id and 0 < carry <= 32 and 0 < count <= 32):
        return None
    try:
        # Only adjacent, exact sidebar observations. A reset, different peer,
        # stale preview or intervening unlinked preview invalidates this proof.
        rows = db.execute('''SELECT p.id,old.id,new.id,e.position,b.unread_history_json
            FROM session_sync_batches b JOIN conversations c ON c.id=b.room_id
            JOIN session_sync_batches p ON p.id=(SELECT max(id) FROM session_sync_batches
                WHERE room_id=b.room_id AND id<b.id)
            JOIN context_events e ON e.id=b.baseline_event_id AND e.room=c.id
            JOIN context_events t ON t.room=c.id AND t.id=? AND t.author=e.author
            JOIN discovery_messages new ON new.room_id=c.id AND new.room_hash=b.room_hash
                AND new.source='session_list' AND new.preview_hash=b.latest_preview_hash
                AND new.linked_event_id=t.id AND new.status IN ('matched','inserted')
            JOIN discovery_messages old ON old.id=(SELECT max(id) FROM discovery_messages
                WHERE source='session_list' AND room_hash=b.room_hash AND id<new.id)
            WHERE b.id=? AND b.room_id=? AND c.kind='direct' AND c.platform='dingtalk'
              AND b.superseded_by_batch_id IS NULL AND b.history_isolated=0
              AND p.task_id=b.task_id AND p.room_hash=b.room_hash AND p.title=b.title AND b.title=c.title
              AND p.superseded_by_batch_id IS NULL AND p.history_isolated=0 AND p.is_initial_sync=0
              AND p.integrity_status='complete_verified' AND p.batch_state='completed' AND p.has_gap=0
              AND p.baseline_bridge_verified=1 AND p.tail_preview_matched=1
              AND p.verified_incoming_count=p.fetched_other_count AND p.fetched_other_count>0
              AND p.fetched_self_count=0 AND p.baseline_position+p.fetched_other_count=e.position
              AND p.latest_unread_count=? AND p.peak_unread_count=old.unread AND old.unread=p.latest_unread_count
              AND old.room_id=c.id AND old.linked_event_id=e.id AND old.status='superseded'
              AND old.preview_hash=p.latest_preview_hash
              AND (old.preview_hash<>new.preview_hash OR (
                  old.preview_time!='' AND new.preview_time!='' AND old.preview_time<>new.preview_time
                  AND e.body=t.body AND old.first_seen<new.first_seen AND old.unread+1=b.first_unread_count
                  AND (SELECT count(*) FROM events WHERE room=c.id AND message_key=e.message_key)=1
                  AND (SELECT count(*) FROM events WHERE room=c.id AND message_key=t.message_key)=1))
              AND old.preview_hint=e.body AND p.latest_preview_text=e.body AND old.matched_at IS NOT NULL
              AND new.preview_hint=t.body AND b.latest_preview_text=t.body AND new.matched_at IS NOT NULL
              AND e.id=? AND e.message_key=b.baseline_message_key AND e.message_key<>t.message_key
              AND t.position=e.position+? AND t.id>e.id AND b.first_unread_count=?
              AND unixepoch(new.first_seen)-unixepoch(old.last_seen) BETWEEN 0 AND 10
              AND abs(unixepoch(new.first_seen)-unixepoch(t.captured_at))<=10
              AND abs(unixepoch(b.created_at)-unixepoch(new.first_seen))<=10''',
            (tail,bid,rid,carry,base_id,count,carry+count)).fetchall()
        if len(rows)!=1:
            return None
        previous,old,new,pos,raw=rows[0]
        badges=[x['unread'] for x in json.loads(raw)]
        if badges not in ([carry+count],[carry+count,0]):
            return None
        # The old page must end at the baseline. The first new page must
        # contain that same suffix plus exactly the newly arrived bubbles.
        seq=db.execute('''SELECT id,author,message_key,direction,source FROM context_events
            WHERE room=? AND position>? ORDER BY position''',(rid,pos-carry)).fetchall()
        if (len(seq)!=carry+count or len({r[2] for r in seq})!=len(seq)
                or any(not r[2] or r[1]!=seq[0][1] or r[3]!='other' or r[4]!='snapshot' for r in seq)):
            return None
        ids=[r[0] for r in seq]
        if ids[carry-1]!=base_id or ids[-1]!=tail:
            return None
        pages=db.execute('''SELECT id,status,unixepoch(captured_at) FROM snapshots WHERE room=?
            AND id<=(SELECT min(snapshot_id) FROM capture_links WHERE event_id=?) ORDER BY id DESC LIMIT 2''',
            (rid,ids[carry])).fetchall()
        if len(pages)!=2 or not 0<=pages[0][2]-pages[1][2]<=90:
            return None
        for (sid,status,_),suffix in zip(pages,(ids,ids[:carry])):
            links=db.execute('''SELECT event_id,row_index FROM capture_links WHERE snapshot_id=?
                ORDER BY row_index DESC LIMIT ?''',(sid,len(suffix))).fetchall()[::-1]
            if status!='saved' or [r[0] for r in links]!=suffix:
                return None
            if not _continuous_bubbles(db,sid,links):
                return None
        return dict(previous_batch=previous,previous_preview=old,current_preview=new,
                    previous_snapshot=pages[1][0],current_snapshot=pages[0][0],carried=carry,new=count)
    except (sqlite3.OperationalError,TypeError,KeyError,ValueError):
        return None  # Older stores without complete evidence remain blocked.


def verify_zero_new_existing_tail(db, batch_id, room_id=None, *, live_tail_id=None, live_rows=None,
                                  bottom_trusted=False, live_account_verified=False, session_verified=False):
    """P0-01 (Build 4047): Strict evidence-based verification for 0/0/0/0 open batches.

    NEVER blindly completes unread=0 batches, NEVER uses timeout, and NEVER bypasses real gaps.
    Returns an audit proof dict ONLY when ALL invariants hold:
    1) Zero unread across first/latest/peak/expected AND entire unread_history_json.
    2) Non-initial batch with confirmed/inferred room identity, zero room conflicts,
       zero pending_work, zero unresolved sync_gaps, zero forward messages after baseline.
    3) baseline_event_id IS the exact latest context_events tail of room_id, NOT under event_review,
       with verified saved-snapshot linkage in capture_links and contiguous tail positions.
    4) Batch's latest_preview_text/hash strictly matches tail_ev.body (and if linked to a task,
       task unread==0 and task preview_hash==batch latest_preview_hash).
    5) Either (A) live DingTalk window proves visible tail == DB tail (bottom_trusted + matched key/body
       + live_account_verified + session_verified), OR (B) tail_ev is a keyed `self` message with saved
       snapshot linkage and task change_kinds contains no unread growth signal.
    """
    ensure_tables(db)
    row = db.execute(
        """SELECT id, task_id, room_id, room_hash, title, first_unread_count, latest_unread_count,
                  coalesce(peak_unread_count,0), coalesce(expected_incoming_count,0),
                  coalesce(unread_history_json,'[]'), coalesce(is_initial_sync,0),
                  baseline_event_id, baseline_message_key, baseline_position,
                  latest_preview_hash, latest_preview_text, batch_state, coalesce(integrity_status,'waiting_evidence')
           FROM session_sync_batches
           WHERE id=? AND superseded_by_batch_id IS NULL AND coalesce(history_isolated,0)=0""",
        (batch_id,),
    ).fetchone()
    if not row:
        return None
    (bid, tid, stored_rid, rhash, title, first_u, latest_u, peak_u, exp_u, uhist_raw,
     is_init, base_id, base_key, base_pos, b_phash, b_ptext, b_state, b_ist) = row
    rid = room_id if room_id is not None else stored_rid
    if rid is None or is_init or b_ist == 'complete_verified' or b_state == 'identity_unconfirmed':
        return None
    if max(int(first_u or 0), int(latest_u or 0), int(peak_u or 0), int(exp_u or 0)) != 0:
        return None
    try:
        uhist = json.loads(uhist_raw or '[]')
        if isinstance(uhist, list) and any(int(x.get('unread', 0) or 0) > 0 for x in uhist if isinstance(x, dict)):
            return None
    except (ValueError, TypeError):
        return None
    if base_id is None:
        return None
    # Room identity & conflict check
    conv = db.execute(
        "SELECT identity_status, kind FROM conversations WHERE id=?",
        (rid,),
    ).fetchone()
    if not conv or conv[0] not in ('confirmed', 'inferred') or _has_open_room_conflict(db, rid):
        return None
    # Pending work & unresolved sync gaps MUST be 0
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='view' AND name='pending_work'").fetchone():
        if db.execute("SELECT count(*) FROM pending_work WHERE room=?", (rid,)).fetchone()[0] > 0:
            return None
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_gaps'").fetchone():
        if db.execute("SELECT count(*) FROM sync_gaps WHERE room=? AND state!='resolved'", (rid,)).fetchone()[0] > 0:
            return None
    # Latest context_events tail MUST equal baseline_event_id with zero newer events
    tail = db.execute(
        "SELECT id, position, direction, message_key, body FROM context_events "
        "WHERE room=? AND position IS NOT NULL ORDER BY position DESC, id DESC LIMIT 1",
        (rid,),
    ).fetchone()
    if not tail or int(tail[0]) != int(base_id):
        return None
    tid_ev, tpos, tdir, tkey, tbody = tail
    if base_key and tkey and base_key != tkey:
        return None
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_review'").fetchone():
        if db.execute("SELECT 1 FROM event_review WHERE event_id=? AND kind!='cleared'", (tid_ev,)).fetchone():
            return None
    # Ensure no unlinked forward event exists after baseline
    if db.execute("SELECT 1 FROM context_events WHERE room=? AND position>?", (rid, tpos)).fetchone():
        return None
    # Check saved snapshot link exists for tail_ev
    snap_id = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='capture_links'").fetchone():
        srow = db.execute(
            "SELECT cl.snapshot_id FROM capture_links cl JOIN snapshots s ON s.id=cl.snapshot_id "
            "WHERE cl.event_id=? AND s.room=? AND s.status='saved' ORDER BY cl.snapshot_id DESC LIMIT 1",
            (tid_ev, rid),
        ).fetchone()
        if srow:
            snap_id = srow[0]
    if snap_id is None and not tkey:
        return None
    # Preview text MUST match tail_ev.body (exact normalized match or >=12-char ellipsis prefix)
    import re
    import discover_sessions as ds
    task_row = None
    if tid is not None and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_tasks'").fetchone():
        task_row = db.execute(
            "SELECT id, unread, preview_hash, preview_text, coalesce(change_kinds,'[]') "
            "FROM session_sync_tasks WHERE id=?",
            (tid,),
        ).fetchone()
        if task_row:
            if int(task_row[1] or 0) != 0:
                return None
            if b_phash and task_row[2] and task_row[2] != b_phash:
                return None
    raw_preview = (task_row[3] if (task_row and task_row[3]) else b_ptext) or ''
    if not raw_preview.strip() and not b_phash:
        return None
    tnorm = ds.norm(tbody or '')
    if not tnorm:
        return None
    pnorm = ds.norm(ds.clean_preview(raw_preview)) if raw_preview.strip() else ''
    preview_matched = False
    match_kind = ''
    if pnorm and pnorm == tnorm:
        preview_matched = True
        match_kind = 'exact_body'
    elif pnorm:
        stripped = re.sub(r'(\.\.\.|…)+$', '', pnorm)
        if pnorm != stripped and len(stripped) >= 12 and tnorm.startswith(stripped):
            preview_matched = True
            match_kind = 'ellipsis_prefix'
    if not preview_matched and b_phash and ds.h(tnorm) == b_phash:
        preview_matched = True
        match_kind = 'exact_hash'
    if not preview_matched:
        return None
    # Direction / live-window corroboration
    proof_mode = None
    live_verified = False
    if (bottom_trusted and live_account_verified and session_verified
            and live_tail_id is not None and int(live_tail_id) == int(tid_ev)):
        if live_rows:
            vis = [r for r in live_rows if len(r) >= 4 and r[1] in ('self', 'other')]
            if vis:
                last_vis = vis[-1]
                key_ok = (not tkey) or (last_vis[0] == tkey)
                if key_ok and last_vis[1] == tdir and ds.norm(last_vis[3]) == tnorm:
                    live_verified = True
                    proof_mode = 'live_window_and_db_tail_verified'
        elif tkey:
            live_verified = True
            proof_mode = 'live_bottom_tail_id_verified'
    if not proof_mode and tdir == 'self' and tkey and snap_id is not None:
        try:
            ckinds = set(json.loads(task_row[4] or '[]')) if task_row else set()
        except (ValueError, TypeError):
            ckinds = set()
        if not (ckinds & {'unread_increased', 'unread_present'}):
            proof_mode = 'self_tail_snapshot_verified'
    if not proof_mode:
        return None
    return {
        'mode': proof_mode,
        'batch_id': int(bid),
        'room_id': int(rid),
        'tail_event_id': int(tid_ev),
        'tail_position': int(tpos),
        'tail_direction': tdir,
        'tail_message_key': tkey or '',
        'snapshot_id': snap_id,
        'preview_match_kind': match_kind,
        'live_window_verified': live_verified,
        'verified_at': round(time.time(), 1),
    }


def reconcile_zero_new_open_batches(db, room_id=None, *, live_tail_id=None, live_rows=None,
                                    bottom_trusted=False, live_account_verified=False, session_verified=False):
    """P0-01 (Build 4047): Re-verify open 0/0/0/0 batches against authoritative DB + live window evidence.
    Archives ONLY batches that pass `verify_zero_new_existing_tail()` and atomically updates tasks/discovery."""
    ensure_tables(db)
    if db.in_transaction:
        return []
    where = "WHERE superseded_by_batch_id IS NULL AND coalesce(history_isolated,0)=0 AND coalesce(is_initial_sync,0)=0 " \
            "AND coalesce(first_unread_count,0)=0 AND coalesce(latest_unread_count,0)=0 " \
            "AND coalesce(peak_unread_count,0)=0 AND coalesce(expected_incoming_count,0)=0 " \
            "AND coalesce(fetched_other_count,0)=0 AND coalesce(fetched_self_count,0)=0 " \
            "AND batch_state IN ('open','partial_gap','failed') AND coalesce(integrity_status,'waiting_evidence')!='complete_verified'"
    params = []
    if room_id is not None:
        where += " AND room_id=?"
        params.append(int(room_id))
    else:
        where += " AND room_id IS NOT NULL"
    candidates = db.execute(
        f"SELECT id, task_id, room_id, room_hash, latest_preview_hash FROM session_sync_batches {where} ORDER BY id DESC",
        params,
    ).fetchall()
    archived = []
    for bid, tid, rid, rhash, phash in candidates:
        use_live = (room_id is not None and int(rid) == int(room_id))
        proof = verify_zero_new_existing_tail(
            db, bid, room_id=rid,
            live_tail_id=live_tail_id if use_live else None,
            live_rows=live_rows if use_live else None,
            bottom_trusted=bottom_trusted if use_live else False,
            live_account_verified=live_account_verified if use_live else False,
            session_verified=session_verified if use_live else False,
        )
        if not proof:
            continue
        with db:
            db.execute('BEGIN IMMEDIATE')
            # Re-verify inside write lock
            proof2 = verify_zero_new_existing_tail(
                db, bid, room_id=rid,
                live_tail_id=live_tail_id if use_live else None,
                live_rows=live_rows if use_live else None,
                bottom_trusted=bottom_trusted if use_live else False,
                live_account_verified=live_account_verified if use_live else False,
                session_verified=session_verified if use_live else False,
            )
            if not proof2:
                continue
            res = evaluate_batch_integrity(
                db, bid, room_id=rid, tail_preview_matched=False,
                sync_mode_used='verified_existing_tail',
                existing_tail_proof=proof2,
            )
            if res.get('integrity_status') != 'complete_verified':
                continue
            eid = proof2['tail_event_id']
            ekey = proof2['tail_message_key'] or None
            if tid is not None:
                db.execute(
                    """UPDATE session_sync_tasks SET
                        room_id=coalesce(?,room_id), task_state='completed_full_body',
                        outcome_category='full_body_synced', priority=3, awaiting_new_event=0,
                        linked_event_id=?, last_confirmed_event_id=?,
                        last_confirmed_message_key=coalesce(?, last_confirmed_message_key),
                        last_confirmed_preview_version=preview_version,
                        last_processed_at=CURRENT_TIMESTAMP, completed_at=CURRENT_TIMESTAMP,
                        last_result='zero_new_verified_existing_tail'
                       WHERE id=? AND unread=0""",
                    (rid, eid, eid, ekey, tid),
                )
            if rhash and phash:
                db.execute(
                    """UPDATE discovery_messages SET linked_event_id=?, status='matched',
                        reason='zero_new_verified_existing_tail', matched_at=CURRENT_TIMESTAMP,
                        last_seen=CURRENT_TIMESTAMP
                       WHERE room_hash=? AND preview_hash=? AND linked_event_id IS NULL AND status!='superseded'""",
                    (eid, rhash, phash),
                )
                db.execute(
                    """UPDATE discovered_sessions SET status='matched',
                        status_reason='zero_new_verified_existing_tail', last_seen=CURRENT_TIMESTAMP
                       WHERE room_hash=? AND preview_hash=? AND unread=0""",
                    (rhash, phash),
                )
            archived.append({'batch_id': int(bid), 'room_id': int(rid), 'proof': proof2})
    return archived


def evaluate_batch_integrity(db, batch_id, room_id=None, tail_preview_matched=False,
                             sync_mode_used=None, extra_expected_unread=0,
                             explained_unread_delta=0, unread_boundary_verified=False,
                             existing_tail_proof=None):
    """P0-01 + P0-02 + P0-06: Authoritative batch completeness & first-sync boundary verifier.

    Guarantees:
    - P0-01: Uses `max(expected_incoming_count, peak_unread_count, first_unread_count, latest_unread_count)`
      so `1->3->0`, `2->8->0`, and `3->0->2` NEVER lose demand when unread drops to 0!
    - P0-02: Separate first-sync boundary logic when `is_initial_sync=1` / `baseline_event_id IS NULL`:
      messages scrolled above `initial_upper_position` OR prior to a `self` reply are strictly
      classified as historical (NEVER counted toward unread incoming); mixed initial history exceeding
      unread without explicit unread boundary stays `initial_boundary_unverified`!
    - P0-06: Full BFS cross-page snapshot continuity verification (`snapshot_gap` when disjoint!).
    """
    ensure_tables(db)
    row = db.execute(
        "SELECT id, task_id, room_id, room_hash, title, first_unread_count, latest_unread_count, "
        "coalesce(peak_unread_count,0), coalesce(expected_incoming_count,0), unread_drop_reason, "
        "coalesce(is_initial_sync,0), initial_page_snapshot_id, initial_upper_event_id, initial_upper_position, "
        "baseline_event_id, baseline_message_key, baseline_position, batch_state, preview_history_json, "
        "coalesce(integrity_status, 'waiting_evidence') "
        "FROM session_sync_batches WHERE id=?",
        (batch_id,),
    ).fetchone()
    if not row:
        return {'ok': False, 'integrity_status': 'failed', 'reason': 'batch_not_found'}

    (bid, tid, stored_rid, rhash, title, first_unr, latest_unr, peak_unr, exp_inc, drop_reason,
     is_init_flag, init_snap_id, init_upper_eid, init_upper_pos,
     base_id, base_key, base_pos, cur_state, hist_raw, cur_ist) = row
    rid = room_id if room_id is not None else stored_rid
    if rid is None:
        db.execute(
            "UPDATE session_sync_batches SET batch_state='open', integrity_status='waiting_evidence', "
            "has_gap=1, need_scroll_up=0, gap_reason='conversation_not_opened_yet', "
            "updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (bid,),
        )
        return {
            'ok': False, 'batch_id': bid, 'batch_state': 'open', 'integrity_status': 'waiting_evidence',
            'has_gap': True, 'need_scroll_up': False, 'gap_reason': 'conversation_not_opened_yet',
        }

    is_initial_sync = bool(is_init_flag or (base_id is None and base_pos is None))

    # 1) Dynamically re-anchor baseline position (handles historical inserts shifting position!)
    cur_base_pos = base_pos
    if base_key:
        re_row = db.execute(
            "SELECT position FROM context_events WHERE room=? AND message_key=? AND position IS NOT NULL "
            "ORDER BY position DESC LIMIT 1",
            (rid, base_key),
        ).fetchone()
        if re_row and re_row[0] is not None:
            cur_base_pos = re_row[0]
    if base_id is not None and (not base_key or cur_base_pos == base_pos):
        re_row = db.execute(
            "SELECT position FROM events WHERE room=? AND id=? AND position IS NOT NULL",
            (rid, base_id),
        ).fetchone()
        if re_row and re_row[0] is not None:
            cur_base_pos = re_row[0]

    # Re-anchor initial_upper_position if initial_upper_event_id exists
    cur_init_upper_pos = init_upper_pos
    if is_initial_sync and init_upper_eid is not None:
        iu_row = db.execute(
            "SELECT position FROM events WHERE room=? AND id=? AND position IS NOT NULL",
            (rid, init_upper_eid),
        ).fetchone()
        if iu_row and iu_row[0] is not None:
            cur_init_upper_pos = iu_row[0]

    # 2) Separate FORWARD incoming vs HISTORICAL BACKFILL
    historical_before_self = 0
    initial_mixed_excess = False
    if not is_initial_sync and cur_base_pos is not None:
        forward_rows = db.execute(
            "SELECT id, direction, position, message_key FROM context_events "
            "WHERE room=? AND position IS NOT NULL AND position > ? "
            "ORDER BY position ASC, id ASC",
            (rid, cur_base_pos),
        ).fetchall()
        if base_id is not None:
            history_backfill_count = db.execute(
                "SELECT count(*) FROM context_events WHERE room=? AND id > ? AND (position IS NULL OR position <= ?)",
                (rid, base_id, cur_base_pos),
            ).fetchone()[0]
        else:
            history_backfill_count = 0
    elif not is_initial_sync and base_id is not None:
        forward_rows = db.execute(
            "SELECT id, direction, position, message_key FROM context_events "
            "WHERE room=? AND id > ? AND position IS NOT NULL "
            "ORDER BY position ASC, id ASC",
            (rid, base_id),
        ).fetchall()
        history_backfill_count = 0
    else:
        # P0-02: INITIAL SYNC (brand-new room with NO prior trusted baseline!)
        all_rows = db.execute(
            "SELECT id, direction, position, message_key FROM context_events "
            "WHERE room=? AND position IS NOT NULL ORDER BY position ASC, id ASC",
            (rid,),
        ).fetchall()
        history_backfill_count = 0
        # 2a) Any messages scrolled in strictly ABOVE initial_upper_position are historical backfill!
        if cur_init_upper_pos is not None:
            above_rows = [r for r in all_rows if int(r[2]) < int(cur_init_upper_pos)]
            in_page_rows = [r for r in all_rows if int(r[2]) >= int(cur_init_upper_pos)]
            history_backfill_count += len(above_rows)
        else:
            in_page_rows = list(all_rows)

        # 2b) Any `other` messages strictly BEFORE a `self` reply in initial sync are pre-reply history!
        self_positions = [int(r[2]) for r in in_page_rows if r[1] == 'self']
        if self_positions:
            last_self_pos = max(self_positions)
            pre_self_other = [r for r in in_page_rows if r[1] == 'other' and int(r[2]) < last_self_pos]
            historical_before_self = len(pre_self_other)
            history_backfill_count += historical_before_self
            forward_rows = [r for r in in_page_rows if not (r[1] == 'other' and int(r[2]) < last_self_pos)]
        else:
            forward_rows = in_page_rows

    fetched_other = sum(1 for _, d, _, _ in forward_rows if d == 'other')
    fetched_self = sum(1 for _, d, _, _ in forward_rows if d == 'self')
    fetched_total = len(forward_rows)
    forward_ids = [r[0] for r in forward_rows]
    forward_positions = [int(r[2]) for r in forward_rows if r[2] is not None]

    # 3) Expected unread demand (P0-01: NEVER shrinks when unread drops to 0!)
    expected_unr = max(
        int(exp_inc or 0),
        int(peak_unr or 0),
        int(first_unr or 0),
        int(latest_unr or 0),
        int(extra_expected_unread or 0),
    )
    explained_delta = max(0, int(explained_unread_delta or 0))

    # P0-02 mixed-history check on initial sync:
    # If brand-new room has MORE `other` messages on first page than `expected_unr` and NO explicit unread boundary
    # (and NO self boundary proving exact post-self incoming count), we cannot distinguish history from live unread!
    if is_initial_sync and expected_unr > 0 and fetched_other > expected_unr and not unread_boundary_verified:
        initial_mixed_excess = True

    # 4) Pending, conflicts, FULL sequence contiguity & FULL BFS snapshot continuity (P0-06!)
    pending_cnt = db.execute("SELECT count(*) FROM pending_work WHERE room=?", (rid,)).fetchone()[0] if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='view' AND name='pending_work'"
    ).fetchone() else 0
    open_conflict = _has_open_room_conflict(db, rid)

    missing_positions = []
    if forward_positions:
        existing_all_pos = {
            int(r[0]) for r in db.execute(
                "SELECT position FROM events WHERE room=? AND position IS NOT NULL", (rid,)
            ).fetchall()
        }
        start_p = (int(cur_base_pos) + 1) if (not is_initial_sync and cur_base_pos is not None) else min(forward_positions)
        end_p = max(forward_positions)
        if end_p >= start_p:
            if (end_p - start_p) <= 2000:
                missing_positions = [p for p in range(start_p, end_p + 1) if p not in existing_all_pos]
            else:
                missing_positions = [-1]

    has_position_gap = bool(missing_positions)
    snap_bridge, snap_detail = _check_snapshot_bridge(
        db, rid, None if is_initial_sync else cur_base_pos, forward_ids,
        base_id=None if is_initial_sync else base_id,
        base_key=None if is_initial_sync else base_key,
    )
    snapshot_gap = (snap_bridge is False)

    if is_initial_sync or cur_base_pos is None:
        baseline_bridge = (fetched_total > 0 and pending_cnt == 0 and not has_position_gap and not snapshot_gap)
    else:
        baseline_bridge = (bool(forward_positions) and pending_cnt == 0 and not has_position_gap and not snapshot_gap)

    badge_proof=None
    if (not explained_delta and not is_initial_sync and baseline_bridge and tail_preview_matched
            and not open_conflict and not history_backfill_count and not fetched_self
            and cur_state!='identity_unconfirmed' and 0<fetched_other<expected_unr):
        badge_proof=_verified_badge_carry(db,bid,rid,base_id,forward_ids[-1],fetched_other,expected_unr-fetched_other)
        if not badge_proof:
            badge_proof=_incremental_badge_carry(db,bid,rid,base_id,forward_ids[-1],fetched_other,expected_unr-fetched_other)
        if badge_proof:
            explained_delta=badge_proof['carried']

    # A verified self echo can carry the *previous* unread badge. Never count
    # the outgoing message as incoming or discard unseen incoming demand.
    echo_proof=None
    if (not explained_delta and not is_initial_sync and baseline_bridge and tail_preview_matched
            and not open_conflict and not history_backfill_count and fetched_self==1
            and cur_state!='identity_unconfirmed' and 0<fetched_other<expected_unr):
        from self_badge import proof
        echo_proof=proof(db,bid,rid,base_id,expected_unr,fetched_other)
        if echo_proof:
            explained_delta=expected_unr-fetched_other

    chain=None
    if (not is_initial_sync and not pending_cnt and not has_position_gap and not snapshot_gap
            and not open_conflict and not history_backfill_count and cur_state!='identity_unconfirmed'
            and expected_unr>fetched_other and not explained_delta and fetched_self<=1):
        from self_badge import confirmed_chain
        chain=confirmed_chain(db,bid,rid,base_id,expected_unr)
        if not chain and baseline_bridge and tail_preview_matched and fetched_other>=1 and not fetched_self:
            from self_badge import post_echo
            chain=post_echo(db,bid,rid,base_id,expected_unr,fetched_other)
        if chain and chain['new']==fetched_other and chain['carried']+fetched_other==expected_unr:
            explained_delta=chain['carried']
            baseline_bridge=tail_preview_matched=True
        else:
            chain=None

    # Proven self-preview ghost-unread check: if unread +delta entries in unread_history
    # literally carried ONLY the preview hash of a verified `self` reply (already proven inside
    # the unbroken snapshot chain with zero missing positions and zero pending), explain that delta.
    if (not explained_delta and not is_initial_sync and not pending_cnt and not has_position_gap
            and not snapshot_gap and baseline_bridge and tail_preview_matched
            and not open_conflict and not history_backfill_count and cur_state != 'identity_unconfirmed'
            and fetched_self > 0 and 0 <= fetched_other < expected_unr and base_id is not None):
        try:
            import discover_sessions as _ds_mod
            self_rows = db.execute(
                "SELECT id, body FROM context_events WHERE room=? AND id>? AND direction='self' AND position IS NOT NULL",
                (rid, int(base_id)),
            ).fetchall()
            self_hashes = {_ds_mod.h(_ds_mod.norm(b or '')) for _, b in self_rows if _ds_mod.norm(b or '')}
            self_ids = [int(eid) for eid, _ in self_rows]
            confirmed_self_auto = False
            if self_ids and db.execute("SELECT 1 FROM sqlite_master WHERE name='real_send_receipts'").fetchone():
                ph_s = ','.join('?' * len(self_ids))
                confirmed_self_auto = bool(db.execute(
                    f"SELECT 1 FROM real_send_receipts WHERE room_id=? AND is_simulated=0 "
                    f"AND final_status IN ('CONFIRMED_LOCAL','DELIVERED') AND self_event_id IN ({ph_s}) LIMIT 1",
                    (rid, *self_ids),
                ).fetchone())
            uh_row = db.execute("SELECT coalesce(unread_history_json,'[]') FROM session_sync_batches WHERE id=?", (bid,)).fetchone()
            hist_entries = json.loads((uh_row[0] if uh_row else '[]') or '[]')
            pos_entries = [ent for ent in hist_entries if isinstance(ent, dict) and int(ent.get('delta') or 0) > 0]
            if fetched_other == 0:
                # Only explain a 0-incoming batch when a confirmed local self auto-reply is proven AND
                # every single positive unread delta carried a verified self-reply preview hash (zero peer previews!)
                if confirmed_self_auto and pos_entries and all(str(ent.get('preview_hash') or '') in self_hashes for ent in pos_entries):
                    explained_delta = expected_unr
            else:
                ghost_self_delta = 0
                seen_ghost_hashes = set()
                for ent in pos_entries:
                    d_val = int(ent.get('delta') or 0)
                    ph_val = str(ent.get('preview_hash') or '')
                    if ph_val and ph_val in self_hashes and ph_val not in seen_ghost_hashes:
                        seen_ghost_hashes.add(ph_val)
                        ghost_self_delta += min(d_val, 1)
                if ghost_self_delta > 0 and (fetched_other + ghost_self_delta) >= expected_unr:
                    explained_delta = min(ghost_self_delta, expected_unr - fetched_other)
        except Exception:
            pass

    # Already-captured live baseline check (e.g. Batch 114): when the chat window ALREADY captured
    # the 1 incoming `other` message as `baseline_event_id` right before the sidebar poll saw its
    # lingering `unread=1` badge with the EXACT SAME preview hash (and zero newer messages exist),
    # that baseline event IS the 1 incoming message — do NOT open a false partial_gap!
    if (not explained_delta and not is_initial_sync and not pending_cnt and not has_position_gap
            and not snapshot_gap and not open_conflict and not history_backfill_count
            and cur_state != 'identity_unconfirmed'
            and fetched_other == 0 and expected_unr == 1 and base_id is not None):
        try:
            import discover_sessions as _ds_mod
            brow_ev = db.execute(
                "SELECT id, position, direction, body, unixepoch(captured_at) FROM context_events WHERE room=? AND id=?",
                (rid, int(base_id)),
            ).fetchone()
            bmeta = db.execute(
                "SELECT coalesce(latest_preview_hash,''), coalesce(unread_history_json,'[]'), unixepoch(created_at) "
                "FROM session_sync_batches WHERE id=?",
                (bid,),
            ).fetchone()
            if brow_ev and bmeta and brow_ev[2] == 'other' and brow_ev[1] is not None:
                b_ev_pos = int(brow_ev[1])
                b_ev_hash = _ds_mod.h(_ds_mod.norm(brow_ev[3] or ''))
                b_ev_cap = float(brow_ev[4] or 0)
                b_phash, b_uh_raw, b_crt = str(bmeta[0] or ''), str(bmeta[1] or '[]'), float(bmeta[2] or 0)
                newer_exists = bool(db.execute(
                    "SELECT 1 FROM context_events WHERE room=? AND position>? LIMIT 1",
                    (rid, b_ev_pos),
                ).fetchone())
                hist_entries = json.loads(b_uh_raw or '[]')
                pos_entries = [ent for ent in hist_entries if isinstance(ent, dict) and int(ent.get('delta') or 0) > 0]
                hashes_match = bool(
                    b_ev_hash and b_phash and b_ev_hash == b_phash
                    and pos_entries and all(str(ent.get('preview_hash') or '') == b_ev_hash for ent in pos_entries)
                )
                captured_just_before = bool(b_ev_cap > 0 and b_crt > 0 and -5.0 <= (b_crt - b_ev_cap) <= 180.0)
                # Strictly distinguish a live-captured unlinked event (Batch 114) from a GENUINE
                # second identical peer message arriving AFTER the first one was already confirmed in discovery!
                already_confirmed_in_disc = False
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='discovery_messages'").fetchone():
                    if db.execute(
                        "SELECT 1 FROM discovery_messages WHERE room_id=? AND linked_event_id=? LIMIT 1",
                        (rid, int(base_id)),
                    ).fetchone():
                        already_confirmed_in_disc = True
                if not newer_exists and hashes_match and captured_just_before and not already_confirmed_in_disc:
                    explained_delta = 1
                    tail_preview_matched = True
                    baseline_bridge = True
        except Exception:
            pass

    # 5) Determine authoritative integrity_status & batch_state
    need_scroll_up = False
    has_gap = False
    gap_reason = ''
    integrity_status = 'waiting_evidence'
    next_state = 'open'
    verified_inc = fetched_other

    if open_conflict or cur_state == 'identity_unconfirmed':
        integrity_status = 'identity_unconfirmed'
        next_state = 'identity_unconfirmed'
        has_gap = True
        need_scroll_up = False
        verified_inc = 0
        gap_reason = 'conversation_identity_unconfirmed_or_conflict'
    elif pending_cnt > 0:
        integrity_status = 'partial_gap'
        next_state = 'partial_gap'
        has_gap = True
        need_scroll_up = True
        gap_reason = 'pending_unanchored_rows_need_scroll_overlap'
    elif has_position_gap:
        integrity_status = 'partial_gap'
        next_state = 'partial_gap'
        has_gap = True
        need_scroll_up = True
        gap_reason = f'position_sequence_gap_missing_{missing_positions[:6]}'
    elif snapshot_gap:
        integrity_status = 'snapshot_gap'
        next_state = 'partial_gap'
        has_gap = True
        need_scroll_up = True
        gap_reason = f"snapshot_continuity_gap:{snap_detail.get('mode')}:unreachable={snap_detail.get('unreachable_count',0)}"
    elif initial_mixed_excess:
        integrity_status = 'initial_boundary_unverified'
        next_state = 'open'
        has_gap = True
        need_scroll_up = False
        verified_inc = 0
        gap_reason = f'initial_sync_mixed_history_other_{fetched_other}_exceeds_unread_{expected_unr}_boundary_uncertain'
    elif expected_unr > 0 and fetched_other == 0 and history_backfill_count > 0 and fetched_self == 0:
        integrity_status = 'history_only'
        next_state = 'partial_gap'
        has_gap = True
        need_scroll_up = True
        verified_inc = 0
        gap_reason = f'history_backfill_only_{history_backfill_count}_no_new_incoming'
    elif expected_unr > 0 and fetched_other == 0 and not chain and explained_delta < expected_unr:
        integrity_status = 'partial_gap'
        next_state = 'partial_gap'
        has_gap = True
        need_scroll_up = True
        verified_inc = 0
        gap_reason = 'no_incoming_other_messages_fetched_yet'
    elif expected_unr > 0 and (fetched_other + explained_delta) < expected_unr:
        integrity_status = 'initial_boundary_unverified' if (is_initial_sync and history_backfill_count > 0) else 'count_mismatch'
        next_state = 'partial_gap'
        has_gap = True
        need_scroll_up = True
        extra_note = f'_unread_drop:{drop_reason}' if drop_reason else ''
        gap_reason = f'fetched_other_{fetched_other}_lt_expected_{expected_unr}_history_excluded_{history_backfill_count}{extra_note}'
    elif expected_unr > 0 and not baseline_bridge:
        integrity_status = 'partial_gap'
        next_state = 'partial_gap'
        has_gap = True
        need_scroll_up = True
        gap_reason = 'snapshot_or_baseline_not_bridged_scroll_up_required'
    elif expected_unr > 0 and not tail_preview_matched:
        integrity_status = 'partial_gap'
        next_state = 'partial_gap'
        has_gap = True
        need_scroll_up = (fetched_other < expected_unr)
        gap_reason = 'latest_preview_not_matched_at_tail'
    elif expected_unr == 0:
        if fetched_total == 0 and not tail_preview_matched and existing_tail_proof:
            tail_preview_matched = True
            baseline_bridge = True
            integrity_status = 'complete_verified'
            next_state = 'completed'
            has_gap = False
            need_scroll_up = False
            gap_reason = 'zero_new_verified_existing_tail'
        elif fetched_total == 0 and not tail_preview_matched:
            integrity_status = 'waiting_evidence'
            next_state = 'open'
            has_gap = True
            need_scroll_up = False
            gap_reason = 'no_new_messages_and_no_tail_match_evidence'
        elif fetched_other == 0 and history_backfill_count > 0 and not tail_preview_matched:
            integrity_status = 'history_only'
            next_state = 'open'
            has_gap = True
            need_scroll_up = False
            gap_reason = 'history_backfill_only_no_tail_evidence'
        elif not tail_preview_matched:
            integrity_status = 'waiting_evidence'
            next_state = 'open'
            has_gap = True
            need_scroll_up = False
            gap_reason = 'tail_preview_not_matched_waiting_evidence'
        elif fetched_total > 0 and not baseline_bridge:
            integrity_status = 'partial_gap'
            next_state = 'partial_gap'
            has_gap = True
            need_scroll_up = True
            gap_reason = 'baseline_not_bridged_scroll_up_required'
        else:
            integrity_status = 'complete_verified'
            next_state = 'completed'
            has_gap = False
            need_scroll_up = False
            gap_reason = 'batch_complete_verified'
    else:
        integrity_status = 'complete_verified'
        next_state = 'completed'
        has_gap = False
        need_scroll_up = False
        gap_reason = 'batch_complete_verified'

    evidence_obj = {
        'is_initial_sync': is_initial_sync,
        'cur_base_pos': cur_base_pos,
        'cur_init_upper_pos': cur_init_upper_pos,
        'expected_incoming': expected_unr,
        'peak_unread': max(int(peak_unr or 0), int(first_unr or 0), int(latest_unr or 0)),
        'fetched_other': fetched_other,
        'fetched_self': fetched_self,
        'history_backfill': history_backfill_count,
        'historical_before_self': historical_before_self,
        'missing_positions': missing_positions[:10],
        'snapshot_check': snap_detail,
        'unread_drop_reason': drop_reason,
        'explained_unread_delta': explained_delta,
        'tail_preview_matched': bool(tail_preview_matched),
    }

    if chain:
        evidence_obj['confirmed_chain']=chain
    if echo_proof:
        evidence_obj['self_badge_carry']=echo_proof
    if badge_proof:
        evidence_obj['badge_carry']=badge_proof
    if existing_tail_proof:
        evidence_obj['existing_tail_proof']=existing_tail_proof
    _upd_sql = """UPDATE session_sync_batches SET
            room_id=?, baseline_position=coalesce(?, baseline_position),
            peak_unread_count=MAX(coalesce(peak_unread_count,0), ?),
            expected_incoming_count=MAX(coalesce(expected_incoming_count,0), ?),
            verified_incoming_count=?,
            integrity_evidence_json=?,
            fetched_other_count=?, fetched_self_count=?, fetched_total_count=?,
            history_backfill_count=?,
            tail_preview_matched=?, baseline_bridge_verified=?, has_gap=?, need_scroll_up=?,
            gap_reason=?, batch_state=?, integrity_status=?,
            sync_mode_used=coalesce(?, sync_mode_used),
            last_error=CASE WHEN ?='complete_verified' THEN NULL ELSE last_error END,
            next_retry_at=CASE WHEN ?='complete_verified' THEN NULL ELSE next_retry_at END,
            updated_at=CURRENT_TIMESTAMP,
            completed_at=CASE WHEN ?='complete_verified' THEN CURRENT_TIMESTAMP ELSE NULL END
           WHERE id=?"""
    _upd_params = (
        rid, cur_base_pos,
        max(int(peak_unr or 0), int(first_unr or 0), int(latest_unr or 0)),
        expected_unr, verified_inc, json.dumps(evidence_obj, ensure_ascii=False),
        fetched_other, fetched_self, fetched_total, history_backfill_count,
        1 if tail_preview_matched else 0, 1 if baseline_bridge else 0,
        1 if has_gap else 0, 1 if need_scroll_up else 0,
        gap_reason, next_state, integrity_status, sync_mode_used,
        integrity_status, integrity_status, integrity_status, bid,
    )
    if db.in_transaction:
        db.execute(_upd_sql, _upd_params)
    else:
        with db:
            db.execute(_upd_sql, _upd_params)
    return {
        'ok': (integrity_status == 'complete_verified'),
        'batch_id': bid,
        'room_id': rid,
        'is_initial_sync': is_initial_sync,
        'batch_state': next_state,
        'integrity_status': integrity_status,
        'first_unread_count': first_unr,
        'latest_unread_count': latest_unr,
        'peak_unread_count': max(int(peak_unr or 0), int(first_unr or 0), int(latest_unr or 0)),
        'expected_incoming_count': expected_unr,
        'verified_incoming_count': verified_inc,
        'unread_drop_reason': drop_reason,
        'fetched_other_count': fetched_other,
        'fetched_self_count': fetched_self,
        'fetched_total_count': fetched_total,
        'history_backfill_count': history_backfill_count,
        'missing_positions': missing_positions,
        'tail_preview_matched': bool(tail_preview_matched),
        'baseline_bridge_verified': baseline_bridge,
        'snapshot_bridge_verified': snap_bridge,
        'snapshot_detail': snap_detail,
        'has_gap': has_gap,
        'need_scroll_up': need_scroll_up,
        'gap_reason': gap_reason,
        'integrity_evidence': evidence_obj,
    }


def has_incomplete_batch(db, room_id, include_isolated_history=False):
    """Return True if ANY active non-superseded (non-isolated) batch for `room_id` is NOT `complete_verified`,
    OR if there is a task/batch consistency contradiction (task says completed while batch is incomplete)."""
    if room_id is None:
        return False, None
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_batches'").fetchone():
        return False, None
    cols = _cols(db, 'session_sync_batches')
    sup_clause = "AND superseded_by_batch_id IS NULL" if 'superseded_by_batch_id' in cols else ""
    iso_clause = "" if (include_isolated_history or 'history_isolated' not in cols) else "AND coalesce(history_isolated, 0) = 0"
    ist_expr = "coalesce(integrity_status, batch_state)" if 'integrity_status' in cols else "batch_state"
    ist_cond = "OR coalesce(integrity_status, 'waiting_evidence') != 'complete_verified'" if 'integrity_status' in cols else ""
    exp_expr = "coalesce(expected_incoming_count, first_unread_count)" if 'expected_incoming_count' in cols else "first_unread_count"
    drop_expr = "unread_drop_reason" if 'unread_drop_reason' in cols else "NULL"
    init_expr = "coalesce(is_initial_sync, 0)" if 'is_initial_sync' in cols else "0"
    ver_expr = "coalesce(state_version, 1)" if 'state_version' in cols else "1"
    row = db.execute(
        f"SELECT id, batch_state, {ist_expr}, gap_reason, first_unread_count, fetched_other_count, "
        f"last_incoming_at, last_error, {exp_expr}, {drop_expr}, {init_expr}, {ver_expr} "
        f"FROM session_sync_batches "
        f"WHERE room_id=? {sup_clause} {iso_clause} "
        f"AND (batch_state IN ('open','syncing','partial_gap','identity_unconfirmed','failed') {ist_cond}) "
        f"ORDER BY id DESC LIMIT 1",
        (room_id,),
    ).fetchone()
    if not row:
        return False, None
    return True, {
        'batch_id': row[0], 'batch_state': row[1], 'integrity_status': row[2],
        'gap_reason': row[3], 'first_unread_count': row[4], 'fetched_other_count': row[5],
        'last_incoming_at': row[6], 'last_error': row[7], 'expected_incoming_count': row[8],
        'unread_drop_reason': row[9], 'is_initial_sync': bool(row[10]), 'state_version': int(row[11] or 1),
    }


def has_historical_boundary_gap(db, room_id):
    """P1-01: Return isolated historical initial-sync boundary gap info (warns AI without blocking live batches)."""
    if room_id is None:
        return False, None
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_batches'").fetchone():
        return False, None
    cols = _cols(db, 'session_sync_batches')
    if 'history_isolated' not in cols:
        return False, None
    row = db.execute(
        "SELECT id, integrity_status, gap_reason, expected_incoming_count, fetched_other_count, "
        "coalesce(manual_boundary_confirmed,0), manual_boundary_note "
        "FROM session_sync_batches "
        "WHERE room_id=? AND superseded_by_batch_id IS NULL AND coalesce(history_isolated,0)=1 "
        "AND coalesce(manual_boundary_confirmed,0)=0 "
        "AND coalesce(integrity_status,'') != 'complete_verified' "
        "ORDER BY id DESC LIMIT 1",
        (room_id,),
    ).fetchone()
    if not row:
        return False, None
    return True, {
        'batch_id': row[0], 'integrity_status': row[1], 'gap_reason': row[2],
        'expected_incoming_count': row[3], 'fetched_other_count': row[4],
        'manual_boundary_confirmed': bool(row[5]), 'manual_boundary_note': row[6] or '',
    }


def confirm_historical_boundary(db, batch_id, note='用户人工核实历史边界'):
    """P1-01: Reversible manual confirmation of a historical initial-sync boundary batch."""
    ensure_tables(db)
    row = db.execute(
        "SELECT id, batch_state, integrity_status, gap_reason, coalesce(history_isolated,0), coalesce(manual_boundary_confirmed,0) "
        "FROM session_sync_batches WHERE id=?",
        (int(batch_id),),
    ).fetchone()
    if not row:
        return {'ok': False, 'error': 'batch_not_found'}
    prev_state = {
        'batch_state': row[1], 'integrity_status': row[2],
        'gap_reason': row[3], 'history_isolated': int(row[4] or 0),
    }
    def _do():
        db.execute(
            "UPDATE session_sync_batches SET manual_boundary_confirmed=1, history_isolated=1, "
            "manual_boundary_note=?, manual_boundary_confirmed_at=CURRENT_TIMESTAMP, "
            "manual_boundary_prev_state=coalesce(manual_boundary_prev_state, ?), "
            "updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (str(note or '用户人工核实历史边界'), json.dumps(prev_state, ensure_ascii=False), int(batch_id)),
        )
    if db.in_transaction:
        _do()
    else:
        with db:
            _do()
    return {'ok': True, 'batch_id': int(batch_id), 'manual_boundary_confirmed': True, 'prev_state': prev_state}


def undo_manual_boundary_confirmation(db, batch_id):
    """P1-01: Undo manual historical boundary confirmation, restoring exact prior state."""
    ensure_tables(db)
    row = db.execute(
        "SELECT id, coalesce(manual_boundary_confirmed,0), manual_boundary_prev_state "
        "FROM session_sync_batches WHERE id=?",
        (int(batch_id),),
    ).fetchone()
    if not row:
        return {'ok': False, 'error': 'batch_not_found'}
    if not row[1]:
        return {'ok': False, 'error': 'not_manually_confirmed'}
    try:
        prev = json.loads(row[2] or '{}')
    except Exception:
        prev = {}
    def _do():
        db.execute(
            "UPDATE session_sync_batches SET manual_boundary_confirmed=0, manual_boundary_note=NULL, "
            "manual_boundary_confirmed_at=NULL, manual_boundary_prev_state=NULL, "
            "batch_state=coalesce(?, batch_state), integrity_status=coalesce(?, integrity_status), "
            "gap_reason=coalesce(?, gap_reason), history_isolated=coalesce(?, history_isolated), "
            "updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (prev.get('batch_state'), prev.get('integrity_status'), prev.get('gap_reason'),
             prev.get('history_isolated'), int(batch_id)),
        )
    if db.in_transaction:
        _do()
    else:
        with db:
            _do()
    return {'ok': True, 'batch_id': int(batch_id), 'restored': prev}


def get_batch_state_version(db, batch_id):
    if batch_id is None:
        return None
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_batches'").fetchone():
        return None
    cols = _cols(db, 'session_sync_batches')
    if 'state_version' not in cols:
        return 1
    r = db.execute("SELECT coalesce(state_version,1) FROM session_sync_batches WHERE id=?", (int(batch_id),)).fetchone()
    return int(r[0]) if r else None


def confirmed_badge_link(db, task_id, *, detached=False):
    """Return only the frozen preview/event pair from the latest proven cumulative badge."""
    try:
        row = db.execute('''SELECT d.id,e.id,d.unread,b.verified_incoming_count,b.integrity_evidence_json,
                    b.baseline_event_id,e.room,d.linked_event_id,d.status,t.task_state,t.last_result
            FROM session_sync_tasks t JOIN session_sync_batches b ON b.task_id=t.id AND b.room_id=t.room_id
            JOIN discovery_messages d ON d.room_hash=t.room_hash AND d.source=t.source AND d.room_id=t.room_id
            JOIN discovered_sessions s ON s.room_hash=t.room_hash AND s.source=t.source AND s.room_id=t.room_id
            JOIN context_events e ON e.room=t.room_id AND e.id=t.last_confirmed_event_id
            JOIN conversations c ON c.id=t.room_id AND c.kind='direct' AND c.platform='dingtalk'
            WHERE t.id=? AND t.source='session_list' AND t.last_confirmed_preview_version=t.preview_version
              AND t.linked_event_id=e.id AND e.message_key=t.last_confirmed_message_key AND e.message_key<>''
              AND e.direction='other' AND e.source='snapshot' AND e.position=b.baseline_position+b.verified_incoming_count
              AND t.preview_hash=b.latest_preview_hash AND t.preview_hash=d.preview_hash AND s.preview_hash=d.preview_hash
              AND t.preview_time IS d.preview_time AND s.preview_time IS d.preview_time
              AND d.preview_hint=e.body AND t.preview_text=e.body AND b.latest_preview_text=e.body
              AND t.unread=d.unread AND s.unread=d.unread AND b.latest_unread_count=d.unread
              AND b.expected_incoming_count=d.unread AND b.peak_unread_count=d.unread
              AND b.verified_incoming_count BETWEEN 1 AND 32 AND b.verified_incoming_count=b.fetched_other_count
              AND b.fetched_self_count=0 AND b.history_isolated=0 AND b.has_gap=0 AND b.is_initial_sync=0
              AND b.baseline_bridge_verified=1 AND b.tail_preview_matched=1 AND b.superseded_by_batch_id IS NULL
              AND b.batch_state='completed' AND b.integrity_status='complete_verified' AND b.room_hash=t.room_hash
              AND b.id=(SELECT max(id) FROM session_sync_batches WHERE room_id=t.room_id AND superseded_by_batch_id IS NULL)
              AND NOT EXISTS(SELECT 1 FROM session_sync_batches x WHERE x.room_id=t.room_id
                  AND x.history_isolated=0 AND x.superseded_by_batch_id IS NULL
                  AND (x.batch_state!='completed' OR x.integrity_status IS NOT 'complete_verified'))
              AND d.id=(SELECT max(id) FROM discovery_messages WHERE source=t.source AND room_hash=t.room_hash)
              AND NOT EXISTS(SELECT 1 FROM event_review WHERE event_id=e.id AND kind!='cleared')''',
            (task_id,)).fetchone()
        if not row:
            return None
        mid,eid,badge,count,raw,base,rid,linked,status,state,reason=row
        if detached:
            if (linked,status,state,reason)!=(None,'waiting_sync','waiting_recheck','waiting_for_full_body'):
                return None
        elif linked!=eid or status not in ('matched','inserted'):
            return None
        evidence=json.loads(raw)
        proof=evidence.get('badge_carry') or evidence['confirmed_chain']
        if 'confirmed_chain' in evidence:
            if proof['tail']!=eid or proof['self_event']!=base or not db.execute('''SELECT 1 FROM real_send_receipts
                    WHERE id=? AND room_id=? AND self_event_id=? AND is_simulated=0 AND anomaly=0 AND needs_manual_check=0
                    AND final_status IN ('CONFIRMED_LOCAL','DELIVERED')''',(proof['receipt'],rid,base)).fetchone():return None
        if (proof['current_preview']!=mid or proof['new']!=count or not 0<proof['carried']<=32
                or proof['carried']+count!=badge):
            return None
        for sid,tail in ((proof['previous_snapshot'],base),(proof['current_snapshot'],eid)):
            last=db.execute('''SELECT l.event_id FROM snapshots p JOIN capture_links l ON l.snapshot_id=p.id
                WHERE p.id=? AND p.room=? AND p.status='saved' ORDER BY l.row_index DESC LIMIT 1''',(sid,rid)).fetchone()
            if not last or last[0]!=tail:
                return None
        return mid,eid
    except (sqlite3.OperationalError,TypeError,KeyError,ValueError):
        return None


def finalize_task_and_batch_state(
    db,
    task_id=None,
    room_id=None,
    room_hash=None,
    title='',
    unread=0,
    preview_hash=None,
    preview_text=None,
    linked_event_id=None,
    preview_matched=False,
    sync_mode_used='natural_open',
    explicit_baseline_event_id=None,
    require_new=False,
    update_batch_first=True,
    expected_state_version=None,
    explained_unread_delta=0,
    unread_boundary_verified=False,
    update_task=False,
    now_ts=None,
):
    """P0-01 + P0-02 (Round 7): Single Authoritative Completion Gate for ALL Sync Paths.

    Enforces the mandatory ordering:
      1) Record / update latest unread & preview demand into `session_sync_batches` FIRST
         (never evaluating against stale expected_incoming_count!).
      2) Verify optimistic `state_version` (if newer incoming arrived mid-evaluation, refuse to close!).
      3) If an active non-superseded non-isolated batch exists (or was just created for `unread > 0` / `require_new`),
         run `evaluate_batch_integrity()` as the SOLE authority for `complete_verified`.
      4) Optionally synchronize `session_sync_tasks` atomically so task and batch can NEVER contradict.
    """
    ensure_tables(db)
    unr = max(0, int(unread or 0))

    # Locate current active non-isolated batch for this room
    open_b = None
    if room_hash:
        open_b = db.execute(
            "SELECT id, coalesce(state_version,1), coalesce(integrity_status,'waiting_evidence') "
            "FROM session_sync_batches WHERE room_hash=? AND superseded_by_batch_id IS NULL "
            "AND coalesce(history_isolated,0)=0 "
            "AND (batch_state IN ('open','syncing','partial_gap','identity_unconfirmed','failed') "
            "     OR coalesce(integrity_status,'waiting_evidence') != 'complete_verified') "
            "ORDER BY id DESC LIMIT 1",
            (room_hash,),
        ).fetchone()
    if open_b is None and room_id is not None:
        open_b = db.execute(
            "SELECT id, coalesce(state_version,1), coalesce(integrity_status,'waiting_evidence') "
            "FROM session_sync_batches WHERE room_id=? AND superseded_by_batch_id IS NULL "
            "AND coalesce(history_isolated,0)=0 "
            "AND (batch_state IN ('open','syncing','partial_gap','identity_unconfirmed','failed') "
            "     OR coalesce(integrity_status,'waiting_evidence') != 'complete_verified') "
            "ORDER BY id DESC LIMIT 1",
            (room_id,),
        ).fetchone()

    # Step 1: Optimistic state_version check (R708: stale evaluation must NEVER overwrite newer incoming demand!)
    if expected_state_version is not None and open_b is not None:
        cur_ver = int(open_b[1] or 1)
        if cur_ver > int(expected_state_version):
            if update_task and task_id is not None:
                db.execute(
                    "UPDATE session_sync_tasks SET room_id=coalesce(?,room_id), task_state='waiting_recheck', "
                    "outcome_category='preview_only', awaiting_new_event=1, last_processed_at=CURRENT_TIMESTAMP, "
                    "last_result='batch_state_version_stale_new_incoming_arrived' WHERE id=?",
                    (room_id, task_id),
                )
            return {
                'ok': False, 'can_complete': False, 'batch_id': open_b[0],
                'stale_version': True, 'integrity_status': open_b[2],
                'reason': 'batch_state_version_stale_new_incoming_arrived',
            }

    # Step 2: Update or create business batch BEFORE evaluating completeness!
    bid = open_b[0] if open_b else None
    need_batch = bool(open_b is not None or unr > 0 or require_new)
    if update_batch_first and need_batch and room_hash:
        bid = record_incoming_batch(
            db, task_id, room_id, room_hash, title or '', unr,
            preview_hash, preview_text or '',
            linked_event_id=None,
            now_ts=now_ts,
            explicit_baseline_event_id=explicit_baseline_event_id,
            allow_create_even_if_linked=True,
        )

    # Step 3: If NO active batch and NO incoming demand -> check static preview match or already-verified completed batch
    if bid is None:
        covered_by_completed = False
        if unr > 0 and room_hash:
            cb = db.execute(
                "SELECT id, coalesce(verified_incoming_count, fetched_other_count, 0), latest_preview_hash "
                "FROM session_sync_batches WHERE room_hash=? AND superseded_by_batch_id IS NULL "
                "AND batch_state='completed' AND coalesce(integrity_status,'')='complete_verified' "
                "ORDER BY id DESC LIMIT 1",
                (room_hash,),
            ).fetchone()
            if cb and int(cb[1] or 0) >= unr and (not preview_hash or not cb[2] or cb[2] == preview_hash):
                covered_by_completed = True
            elif cb and linked_event_id and preview_hash and cb[2]==preview_hash and not require_new:
                # A static cumulative badge is not a second incoming wave.
                pair = confirmed_badge_link(db, task_id)
                covered_by_completed = bool(pair and pair[1]==linked_event_id and db.execute(
                    'SELECT 1 FROM session_sync_batches WHERE id=? AND task_id=? AND room_id=? AND latest_unread_count=?',
                    (cb[0],task_id,room_id,unr)).fetchone())
        can_complete = bool(preview_matched and (unr == 0 or covered_by_completed) and not require_new)
        reason = 'already_complete_verified_same_batch' if (can_complete and covered_by_completed) else (
            'static_preview_matched_no_incoming_demand' if can_complete else 'waiting_for_full_body'
        )
        return {
            'ok': can_complete, 'can_complete': can_complete, 'batch_id': None,
            'integrity_status': 'complete_verified' if can_complete else 'waiting_evidence',
            'reason': reason, 'eval': None,
        }

    # Step 4: Authoritative integrity evaluation
    pre_eval_ver = get_batch_state_version(db, bid)
    if expected_state_version is not None and pre_eval_ver is not None and pre_eval_ver > int(expected_state_version):
        return {
            'ok': False, 'can_complete': False, 'batch_id': bid,
            'stale_version': True, 'integrity_status': 'waiting_evidence',
            'reason': 'batch_state_version_stale_new_incoming_arrived',
        }

    ev_res = evaluate_batch_integrity(
        db, bid, room_id=room_id,
        tail_preview_matched=bool(preview_matched),
        sync_mode_used=sync_mode_used,
        explained_unread_delta=explained_unread_delta,
        unread_boundary_verified=unread_boundary_verified,
    )
    can_complete = bool(ev_res.get('integrity_status') == 'complete_verified')
    reason = ev_res.get('gap_reason') or ev_res.get('integrity_status') or 'batch_incomplete'

    # Step 5: Optional atomic task synchronization
    if update_task and task_id is not None:
        if can_complete:
            latest_ev = db.execute(
                "SELECT id, message_key FROM context_events WHERE room=? ORDER BY position DESC, id DESC LIMIT 1",
                (room_id,),
            ).fetchone() if room_id is not None else None
            eff_eid = linked_event_id if linked_event_id is not None else (latest_ev[0] if latest_ev else None)
            eff_key = latest_ev[1] if (latest_ev and latest_ev[0] == eff_eid) else None
            if eff_eid is not None and eff_key is None:
                kr = db.execute("SELECT message_key FROM events WHERE id=?", (eff_eid,)).fetchone()
                eff_key = kr[0] if kr else None
            db.execute(
                """UPDATE session_sync_tasks SET room_id=coalesce(?,room_id), task_state='completed_full_body',
                   outcome_category='full_body_synced', priority=3, unread=0, awaiting_new_event=0,
                   linked_event_id=coalesce(?, linked_event_id),
                   last_confirmed_event_id=coalesce(?, last_confirmed_event_id),
                   last_confirmed_message_key=coalesce(?, last_confirmed_message_key),
                   last_processed_at=CURRENT_TIMESTAMP, completed_at=CURRENT_TIMESTAMP,
                   last_result=? WHERE id=?""",
                (room_id, eff_eid, eff_eid, eff_key, f'{sync_mode_used}_complete_verified', task_id),
            )
        else:
            db.execute(
                """UPDATE session_sync_tasks SET room_id=coalesce(?,room_id), task_state='waiting_recheck',
                   outcome_category='preview_only', awaiting_new_event=1,
                   linked_event_id=coalesce(?, linked_event_id),
                   last_processed_at=CURRENT_TIMESTAMP, completed_at=NULL, last_result=? WHERE id=?""",
                (room_id, linked_event_id, reason, task_id),
            )

    return {
        'ok': can_complete, 'can_complete': can_complete, 'batch_id': bid,
        'stale_version': False, 'integrity_status': ev_res.get('integrity_status'),
        'reason': reason, 'eval': ev_res,
    }


def audit_sync_consistency(db):
    """P0-02 (Round 7): Read-only consistency auditor across all `session_sync_tasks` and `session_sync_batches`."""
    has_t = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_tasks'").fetchone())
    has_b = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_batches'").fetchone())
    if not has_t or not has_b:
        return {'ok': True, 'total_tasks': 0, 'total_batches': 0, 'issue_count': 0, 'issues': []}

    bc = _cols(db, 'session_sync_batches')
    sup_where = "superseded_by_batch_id IS NULL" if 'superseded_by_batch_id' in bc else "1=1"
    iso_where = "coalesce(history_isolated,0)=0" if 'history_isolated' in bc else "1=1"
    ist_col = "coalesce(integrity_status, batch_state)" if 'integrity_status' in bc else "batch_state"
    exp_col = "coalesce(expected_incoming_count, first_unread_count)" if 'expected_incoming_count' in bc else "first_unread_count"

    total_tasks = db.execute("SELECT count(*) FROM session_sync_tasks").fetchone()[0]
    total_batches = db.execute("SELECT count(*) FROM session_sync_batches").fetchone()[0]
    issues = []

    # 1) Task completed_full_body while latest active non-isolated batch is NOT complete_verified
    for r in db.execute(
        f"SELECT t.id, t.room_id, t.task_state, t.unread, b.id, b.batch_state, {ist_col}, {exp_col}, b.fetched_other_count "
        f"FROM session_sync_tasks t "
        f"JOIN session_sync_batches b ON b.room_hash=t.room_hash AND {sup_where} AND {iso_where} "
        f"WHERE b.id=(SELECT max(id) FROM session_sync_batches b2 WHERE b2.room_hash=t.room_hash AND {sup_where.replace('superseded_by_batch_id','b2.superseded_by_batch_id')} AND {iso_where.replace('history_isolated','b2.history_isolated')}) "
        f"AND t.task_state='completed_full_body' AND (b.batch_state!='completed' OR {ist_col}!='complete_verified')"
    ).fetchall():
        issues.append({
            'code': 'task_completed_with_incomplete_batch',
            'task_id': r[0], 'room_id': r[1], 'batch_id': r[4],
            'batch_state': r[5], 'integrity_status': r[6],
            'expected': r[7], 'fetched_other': r[8],
        })

    # 2) Task unread > 0 exceeds open active batch expected_incoming_count
    for r in db.execute(
        f"SELECT t.id, t.room_id, t.unread, b.id, {exp_col} "
        f"FROM session_sync_tasks t "
        f"JOIN session_sync_batches b ON b.room_hash=t.room_hash AND {sup_where} AND {iso_where} "
        f"WHERE b.batch_state IN ('open','syncing','partial_gap','identity_unconfirmed','failed') "
        f"AND t.unread > {exp_col}"
    ).fetchall():
        issues.append({
            'code': 'unread_exceeds_batch_expected',
            'task_id': r[0], 'room_id': r[1], 'task_unread': r[2], 'batch_id': r[3], 'batch_expected': r[4],
        })

    # 3) Completed task still carrying unread > 0 WITHOUT a complete_verified batch covering it
    for r in db.execute(
        f"SELECT t.id, t.room_id, t.unread, t.linked_event_id FROM session_sync_tasks t "
        f"WHERE t.task_state='completed_full_body' AND t.unread > 0 "
        f"AND NOT EXISTS ("
        f"  SELECT 1 FROM session_sync_batches b WHERE b.room_hash=t.room_hash AND {sup_where.replace('superseded_by_batch_id','b.superseded_by_batch_id')} "
        f"  AND b.batch_state='completed' AND coalesce(b.integrity_status,'')='complete_verified' "
        f"  AND coalesce(b.verified_incoming_count, b.fetched_other_count, 0) >= t.unread"
        f")"
    ).fetchall():
        if confirmed_badge_link(db, r[0]):
            continue
        issues.append({
            'code': 'completed_task_with_nonzero_unread',
            'task_id': r[0], 'room_id': r[1], 'task_unread': r[2], 'linked_event_id': r[3],
        })

    # 4) Incomplete non-isolated batch not caught by has_incomplete_batch()
    for r in db.execute(
        f"SELECT DISTINCT room_id, id, {ist_col} FROM session_sync_batches "
        f"WHERE room_id IS NOT NULL AND {sup_where} AND {iso_where} "
        f"AND (batch_state IN ('open','syncing','partial_gap','identity_unconfirmed','failed') OR {ist_col}!='complete_verified')"
    ).fetchall():
        inc, _ = has_incomplete_batch(db, r[0])
        if not inc:
            issues.append({
                'code': 'incomplete_batch_missed_by_ai_guard',
                'room_id': r[0], 'batch_id': r[1], 'integrity_status': r[2],
            })

    # 5) Duplicate concurrent non-isolated open batches for same room_hash
    for r in db.execute(
        f"SELECT room_hash, count(*) FROM session_sync_batches "
        f"WHERE {sup_where} AND {iso_where} "
        f"AND batch_state IN ('open','syncing','partial_gap','identity_unconfirmed','failed') "
        f"GROUP BY room_hash HAVING count(*) > 1"
    ).fetchall():
        issues.append({
            'code': 'duplicate_active_open_batches',
            'room_hash': r[0], 'count': r[1],
        })

    # 6) Spurious 0-expected/0-unread open batch created on a room that already has a completed batch (Phase 4 R1 P0-01)
    for r in db.execute(
        f"SELECT b.id, b.room_id, b.room_hash FROM session_sync_batches b "
        f"WHERE b.room_id IS NOT NULL AND {sup_where.replace('superseded_by_batch_id','b.superseded_by_batch_id')} "
        f"AND {iso_where.replace('history_isolated','b.history_isolated')} "
        f"AND b.batch_state='open' AND coalesce(b.expected_incoming_count,0)=0 AND coalesce(b.latest_unread_count,0)=0 "
        f"AND EXISTS (SELECT 1 FROM session_sync_batches c WHERE c.room_hash=b.room_hash AND c.id<b.id "
        f"AND c.batch_state='completed' AND coalesce(c.integrity_status,'')='complete_verified')"
    ).fetchall():
        issues.append({
            'code': 'spurious_zero_demand_batch_after_completion',
            'batch_id': r[0], 'room_id': r[1], 'room_hash': r[2],
        })

    # 7) Task stuck in waiting_recheck despite latest batch already complete_verified with same preview and no open batch
    for r in db.execute(
        f"SELECT t.id, t.room_id, t.unread, b.id, coalesce(b.verified_incoming_count, b.fetched_other_count, 0) "
        f"FROM session_sync_tasks t "
        f"JOIN session_sync_batches b ON b.room_hash=t.room_hash AND {sup_where.replace('superseded_by_batch_id','b.superseded_by_batch_id')} "
        f"WHERE b.id=(SELECT max(id) FROM session_sync_batches b2 WHERE b2.room_hash=t.room_hash AND {sup_where.replace('superseded_by_batch_id','b2.superseded_by_batch_id')} AND {iso_where.replace('history_isolated','b2.history_isolated')}) "
        f"AND t.task_state='waiting_recheck' AND t.linked_event_id IS NOT NULL "
        f"AND b.batch_state='completed' AND coalesce(b.integrity_status,'')='complete_verified' "
        f"AND coalesce(b.latest_preview_hash,'')=coalesce(t.preview_hash,'') "
    ).fetchall():
        if r[2] > r[4] and not (confirmed_badge_link(db,r[0]) or confirmed_badge_link(db,r[0],detached=True)):
            continue
        issues.append({
            'code': 'reopened_waiting_task_despite_complete_batch',
            'task_id': r[0], 'room_id': r[1], 'task_unread': r[2], 'batch_id': r[3], 'verified_count': r[4],
        })

    return {
        'ok': len(issues) == 0,
        'total_tasks': total_tasks,
        'total_batches': total_batches,
        'issue_count': len(issues),
        'issues': issues,
    }


def is_burst_settling(db, room_id, settle_sec=None, now_ts=None):
    """Return True if rapid consecutive incoming messages are still within the settle window."""
    if room_id is None:
        return False, 0.0
    cfg = get_sync_config(db)
    win = float(settle_sec if settle_sec is not None else cfg.get('burst_settle_sec', 4.0))
    if win <= 0:
        return False, 0.0
    now = float(now_ts if now_ts is not None else time.time())
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_batches'").fetchone():
        return False, 0.0
    cols = _cols(db, 'session_sync_batches')
    sup_clause = "AND superseded_by_batch_id IS NULL" if 'superseded_by_batch_id' in cols else ""
    row = db.execute(
        f"SELECT last_incoming_at FROM session_sync_batches WHERE room_id=? {sup_clause} ORDER BY id DESC LIMIT 1",
        (room_id,),
    ).fetchone()
    if not row or row[0] is None:
        return False, 0.0
    elapsed = now - float(row[0])
    if 0 <= elapsed < win:
        return True, round(win - elapsed, 2)
    return False, 0.0


# ── P0-05: Native Drivers & Complete User-Activity Operation Guards ──

def default_inspect_env():
    if not SWITCH_BIN.is_file():
        return {'ok': False, 'reason': 'session_switch_binary_missing'}
    try:
        p = subprocess.run([str(SWITCH_BIN), '--inspect'], capture_output=True, text=True, timeout=6)
        if p.stdout.strip():
            return json.loads(p.stdout.strip().splitlines()[-1])
        return {'ok': False, 'reason': f'inspect_exit_{p.returncode}'}
    except Exception as e:
        return {'ok': False, 'reason': f'inspect_error_{type(e).__name__}'}


def get_active_filled_review_draft_hashes(db):
    """Build 4058 P0-02: Return SHA-256 hex digests of trimmed `review_handoffs.filled_body` for
    currently open (unhandled) assistant-filled human review drafts. Passed cryptographically
    (zero plaintext on CLI!) so switching to Contact B preserves Contact A's review draft while
    still strictly blocking on ANY user-typed or user-edited draft."""
    if db is None:
        return []
    import hashlib
    try:
        if not (db.execute("SELECT 1 FROM sqlite_master WHERE name='review_handoffs'").fetchone()
                and db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_review'").fetchone()):
            return []
        cols = {r[1] for r in db.execute("PRAGMA table_info(review_handoffs)").fetchall()}
        if 'filled_body' not in cols:
            return []
        rows = db.execute(
            """SELECT r.filled_body FROM review_handoffs r
               JOIN inbox_review v ON v.tail=r.tail AND v.room=r.room
               WHERE v.handled IS NULL AND r.state='filled' AND coalesce(r.filled_body,'')!=''"""
        ).fetchall()
        hashes = []
        seen = set()
        for (body,) in rows:
            trimmed = str(body or '').strip()
            if not trimmed:
                continue
            h = hashlib.sha256(trimmed.encode('utf-8')).hexdigest()
            if h not in seen:
                seen.add(h)
                hashes.append(h)
        return hashes
    except sqlite3.Error:
        return []


def get_active_filled_review_draft_binding_owners(db):
    """P0-03 (逻辑增量 4062): Return {pair: sorted([room_id,...])} for every currently open
    assistant-filled human-review draft, where pair = `<sha256(room_title)>:<sha256(filled_body)>`."""
    if db is None:
        return {}
    import hashlib
    try:
        if not (db.execute("SELECT 1 FROM sqlite_master WHERE name='review_handoffs'").fetchone()
                and db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_review'").fetchone()
                and db.execute("SELECT 1 FROM sqlite_master WHERE name='conversations'").fetchone()):
            return {}
        cols = {r[1] for r in db.execute("PRAGMA table_info(review_handoffs)").fetchall()}
        if 'filled_body' not in cols:
            return {}
        rows = db.execute(
            """SELECT r.room, c.title, r.filled_body FROM review_handoffs r
               JOIN inbox_review v ON v.tail=r.tail AND v.room=r.room
               JOIN conversations c ON c.id=r.room
               WHERE v.handled IS NULL AND r.state='filled'
                 AND coalesce(r.filled_body,'')!='' AND coalesce(c.title,'')!=''"""
        ).fetchall()
        owners = {}
        for (room_id, title, body) in rows:
            t_trim = str(title or '').strip()
            b_trim = str(body or '').strip()
            if not t_trim or not b_trim:
                continue
            th = hashlib.sha256(t_trim.encode('utf-8')).hexdigest()
            bh = hashlib.sha256(b_trim.encode('utf-8')).hexdigest()
            pair = f'{th}:{bh}'
            owners.setdefault(pair, set()).add(int(room_id))
        return {k: sorted(v) for k, v in owners.items()}
    except sqlite3.Error:
        return {}


def get_active_filled_review_draft_bindings(db, room_id=None):
    """Build 4059 P0-02 / P0-03 (4062): Strict room-bound SHA-256 pairings `<sha256(room_title)>:<sha256(filled_body)>`.

    - With `room_id`: ONLY drafts owned by that exact conversation room are returned.
    - Without `room_id` (legacy callers/tests): pairs shared by multiple different rooms are
      withheld (previous 4061 rule); production guard paths pass an explicit room context via
      `review_draft_binding_context`.
    Neither plaintext room titles nor draft bodies ever appear on CLI arguments."""
    owners = get_active_filled_review_draft_binding_owners(db)
    if room_id is not None:
        try:
            rid = int(room_id)
        except (TypeError, ValueError):
            return []
        return [p for p, rooms in owners.items() if rid in rooms]
    return [p for p, rooms in owners.items() if len(rooms) == 1]


def review_draft_binding_context(db, current_room_id=None):
    """P0-03 (4062): Build synthetic_context fields for draft-aware switching, bound to the
    EXACT currently open verified room. Two same-name contacts therefore never share draft
    ownership: only the room that actually owns an open filled review draft may switch away."""
    owners = get_active_filled_review_draft_binding_owners(db)
    if not owners:
        return {}
    ctx = {
        'allowed_review_draft_bindings': list(owners.keys()),
        'review_draft_binding_owners': owners,
    }
    if current_room_id is not None:
        try:
            ctx['current_room_id'] = int(current_room_id)
        except (TypeError, ValueError):
            ctx['current_room_id'] = None
    return ctx


def reactivate_legacy_invisible_target_batches(db, *, now_ts=None, capability_version='4059_sidebar_ax_scroll'):
    """Build 4059 P0-01: Re-evaluate legacy exhausted/failed invisible-target batches (such as Room 18)
    ONCE per multi-path sidebar locate capability upgrade without deleting any historical rows or attempts.
    Each reactivated batch gets a bounded +2 retry allowance and transitions to `waiting_target_visible`
    with immediate eligibility (`next_retry_at=now`), preventing permanent starvation AND infinite loops."""
    ensure_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    reactivated = []
    try:
        has_ss = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_state'").fetchone())
        done_map = {}
        if has_ss:
            row_ss = db.execute("SELECT value FROM sync_state WHERE key='reactivated_invisible_batches'").fetchone()
            if row_ss and row_ss[0]:
                try:
                    parsed = json.loads(row_ss[0])
                    if isinstance(parsed, dict):
                        done_map = parsed
                except (ValueError, TypeError):
                    done_map = {}
        cands = db.execute(
            """SELECT b.id, b.room_id, b.task_id, b.title, b.batch_state, b.attempt_count, b.max_retries,
                      coalesce(b.last_error,''), coalesce(b.gap_reason,'')
               FROM session_sync_batches b
               JOIN session_sync_tasks t ON t.id=b.task_id
               WHERE b.superseded_by_batch_id IS NULL
                 AND coalesce(b.history_isolated,0)=0
                 AND b.batch_state IN ('failed','waiting_target_visible')
                 AND t.task_state IN ('waiting_recheck','awaiting_open')
                 AND (t.unread > 0 OR coalesce(t.awaiting_new_event,0)=1)
                 AND (
                     coalesce(b.last_error,'') IN (
                         'target_row_not_visible_in_sidebar',
                         'target_not_found_after_sidebar_scan',
                         'select_error_TimeoutExpired'
                     )
                     OR coalesce(b.gap_reason,'')='target_not_visible_waiting_natural_open'
                 )"""
        ).fetchall()
        for bid, rid, tid, title, bstate, att_cnt, max_ret, lerr, greason in cands:
            key = str(int(bid))
            if done_map.get(key) == capability_version:
                continue
            new_max = max(int(max_ret or DEFAULT_MAX_RETRIES), int(att_cnt or 0) + 2)
            with db:
                db.execute(
                    """UPDATE session_sync_batches
                       SET batch_state='waiting_target_visible',
                           integrity_status='waiting_target_visible',
                           gap_reason='reactivated_for_multipath_sidebar_scan',
                           max_retries=?,
                           next_retry_at=?,
                           updated_at=CURRENT_TIMESTAMP
                       WHERE id=?""",
                    (new_max, ts, int(bid)),
                )
                done_map[key] = capability_version
                if has_ss:
                    db.execute(
                        "INSERT OR REPLACE INTO sync_state(key, value) VALUES('reactivated_invisible_batches', ?)",
                        (json.dumps(done_map, ensure_ascii=False),),
                    )
            reactivated.append({
                'batch_id': int(bid), 'room_id': rid, 'task_id': tid,
                'title': title, 'prev_error': lerr or greason, 'new_max_retries': new_max,
            })
    except sqlite3.Error:
        return []
    return reactivated


def default_select_title(title, min_idle=25.0, synthetic_context=None):
    if not SWITCH_BIN.is_file():
        return {'ok': False, 'reason': 'session_switch_binary_missing'}
    cmd = [str(SWITCH_BIN), '--select-title', str(title), str(max(1.0, float(min_idle)))]
    if synthetic_context and synthetic_context.get('saved_mouse') is not None:
        mx, my = synthetic_context['saved_mouse']
        min_kbd = max(1.0, float(synthetic_context.get('min_kbd_idle') or min_idle or 25.0))
        cmd.extend(['--after-synthetic', str(float(mx)), str(float(my)), str(min_kbd)])
    if isinstance(synthetic_context, dict):
        allow_bindings = [
            str(b).strip().lower()
            for b in (synthetic_context.get('allowed_review_draft_bindings') or [])
            if ':' in str(b) and len(str(b).strip()) == 129
        ]
        _owners = synthetic_context.get('review_draft_binding_owners')
        _cur_rid = synthetic_context.get('current_room_id')
        # P1-02 (逻辑增量 4063): Remove legacy hash-only compatibility bypass — EVERY real window switch
        # MUST supply verified `current_room_id` + `review_draft_binding_owners` before allowlisting any draft!
        if isinstance(_owners, dict) and _cur_rid is not None:
            try:
                _cur = int(_cur_rid)
            except (TypeError, ValueError):
                _cur = None
            allow_bindings = [b for b in allow_bindings
                              if _cur is not None and _cur in [int(x) for x in (_owners.get(b) or [])]]
        else:
            allow_bindings = []
        if allow_bindings:
            cmd.extend(['--allow-assistant-draft-binding', ','.join(allow_bindings[:8])])
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=22)
        if p.stdout.strip():
            return json.loads(p.stdout.strip().splitlines()[-1])
        return {'ok': False, 'reason': f'select_exit_{p.returncode}'}
    except Exception as e:
        return {'ok': False, 'reason': f'select_error_{type(e).__name__}'}


def default_restore_app(bundle_id, synthetic_context=None):
    if not bundle_id or bundle_id == 'com.alibaba.DingTalkMac':
        return {'ok': True, 'reason': 'already_dingtalk_or_empty'}
    if not SWITCH_BIN.is_file():
        return {'ok': False, 'reason': 'session_switch_binary_missing'}
    cmd = [str(SWITCH_BIN), '--restore-app', str(bundle_id)]
    if synthetic_context and synthetic_context.get('saved_mouse') is not None:
        mx, my = synthetic_context['saved_mouse']
        min_kbd = max(1.0, float(synthetic_context.get('min_kbd_idle') or 25.0))
        cmd.extend([str(float(mx)), str(float(my)), str(min_kbd)])
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
        if p.stdout.strip():
            return json.loads(p.stdout.strip().splitlines()[-1])
        return {'ok': False, 'reason': f'restore_app_exit_{p.returncode}'}
    except Exception as e:
        return {'ok': False, 'reason': f'restore_app_error_{type(e).__name__}'}


def default_read_extra_windows():
    """Read all OTHER non-minimized DingTalk chat windows silently (read-only, zero switching)."""
    if not EXTRA_WINDOWS_BIN.is_file():
        return []
    try:
        p = subprocess.run([str(EXTRA_WINDOWS_BIN)], capture_output=True, text=True, timeout=10)
        if p.returncode != 0 or not p.stdout.strip():
            return []
        obj = json.loads(p.stdout.strip().splitlines()[-1])
        if not obj.get('ok'):
            return []
        pages = []
        for raw in obj.get('pages') or []:
            if not isinstance(raw, list) or len(raw) < 5:
                continue
            title, rows, meta = raw[0], raw[1], raw[4] if isinstance(raw[4], dict) else {}
            pages.append((title, rows, meta.get('sender_evidence'), meta.get('room_meta')))
        return pages
    except Exception:
        return []


class SingleFlightGuard:
    """Guarantee at most ONE auto-switch operation runs at any time."""
    def __init__(self, lock_path=LOCK_FILE):
        self.lock_path = Path(lock_path)
        self.fp = None

    def __enter__(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self.fp = open(self.lock_path, 'a')
        try:
            fcntl.flock(self.fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            self.fp.close()
            self.fp = None
            return False

    def __exit__(self, *args):
        if self.fp is not None:
            try:
                fcntl.flock(self.fp.fileno(), fcntl.LOCK_UN)
            finally:
                self.fp.close()
                self.fp = None


def check_operation_guards(env_state, cfg, synthetic_context=None, now_ts=None):
    """P0-05: Complete user-activity protection covering keyboard, mouse move, in-place click,
    right-click/drag, mouse wheel / trackpad scroll, app switch, unsent draft, modal/call & lock screen.

    NEVER uses a blind min_idle=0 bypass!
    """
    if cfg.get('paused'):
        return False, cfg.get('pause_reason') or 'global_auto_sync_paused'
    if not env_state or not env_state.get('ok'):
        return False, (env_state or {}).get('reason') or 'env_inspect_failed'
    if env_state.get('input_has_draft'):
        # Build 4059 P0-02: Strict room-bound review draft ownership!
        # Allow switching away ONLY when the composer holds OUR OWN verified unmodified
        # assistant-filled human-review draft belonging to the EXACT currently open chat room
        # (`sha256(current_chat_title):sha256(draft_text)`).
        # - Same text in a DIFFERENT chat -> BLOCKED (`unsent_draft_present`).
        # - User modifies even 1 character -> BLOCKED (`unsent_draft_present`).
        # - Current chat title unverified/empty -> BLOCKED (`unsent_draft_present`).
        allow_draft = False
        if isinstance(synthetic_context, dict):
            obs_draft_sha = str(env_state.get('draft_sha256') or '').strip().lower()
            obs_title_sha = str(env_state.get('current_chat_title_sha256') or '').strip().lower()
            if not obs_title_sha:
                obs_title = str(env_state.get('current_chat_title') or '').strip()
                if obs_title:
                    import hashlib
                    obs_title_sha = hashlib.sha256(obs_title.encode('utf-8')).hexdigest()
            allowed_bindings = {
                str(b).strip().lower()
                for b in (synthetic_context.get('allowed_review_draft_bindings') or [])
                if ':' in str(b) and len(str(b).strip()) == 129
            }
            if obs_title_sha and len(obs_title_sha) == 64 and obs_draft_sha and len(obs_draft_sha) == 64:
                _pair = f'{obs_title_sha}:{obs_draft_sha}'
                if _pair in allowed_bindings:
                    _owners = synthetic_context.get('review_draft_binding_owners')
                    _cur_rid = synthetic_context.get('current_room_id')
                    # P1-02 (逻辑增量 4063): Remove ALL legacy compatibility fallbacks (hash-only and bare
                    # `assistant_filled_review_draft`). Every window switch MUST prove verified room ownership!
                    if isinstance(_owners, dict) and _cur_rid is not None:
                        try:
                            allow_draft = int(_cur_rid) in [int(x) for x in (_owners.get(_pair) or [])]
                        except (TypeError, ValueError):
                            allow_draft = False
        if not allow_draft:
            return False, 'unsent_draft_present'
    if env_state.get('modal_active') or env_state.get('call_or_file_dialog_active'):
        return False, 'modal_or_call_active'
    if env_state.get('frontmost_bundle_id') in ('com.apple.loginwindow', 'com.apple.ScreenSaver.Engine'):
        return False, 'screen_locked_or_screensaver'
    wf = env_state.get('window_frame')
    if isinstance(wf, (list, tuple)) and len(wf) == 4 and (float(wf[2]) < 200 or float(wf[3]) < 160):
        return False, 'dingtalk_window_collapsed_or_invisible'

    min_idle = max(1.0, float(cfg.get('idle_threshold_sec') or 25.0))
    now = float(now_ts if now_ts is not None else time.time())

    is_after_synthetic = isinstance(synthetic_context, dict) and (
        synthetic_context.get('saved_mouse') is not None
        or synthetic_context.get('last_synthetic_click_at') is not None
    )
    if is_after_synthetic:
        min_kbd = max(1.0, float(synthetic_context.get('min_kbd_idle') or min_idle))
        # 1) Keyboard activity (program NEVER posts keyboard events!)
        if 'keyboard_idle_seconds' in env_state and env_state['keyboard_idle_seconds'] is not None:
            kbd_sec = float(env_state['keyboard_idle_seconds'])
            if kbd_sec < min_kbd:
                return False, f'user_keyboard_activity_detected_{kbd_sec:.1f}s_lt_{min_kbd:.0f}s'

        # 2) Scroll wheel / trackpad scroll activity (P0-03 Round 7: ZERO 0.35s blind window!)
        if 'scroll_idle_seconds' in env_state and env_state['scroll_idle_seconds'] is not None:
            scr_sec = float(env_state['scroll_idle_seconds'])
            last_syn_scroll = synthetic_context.get('last_synthetic_scroll_at')
            if last_syn_scroll is None:
                # Program has NOT performed any synthetic scroll -> ANY recent scroll is 100% user!
                if scr_sec < min_kbd:
                    return False, f'user_scroll_or_trackpad_activity_detected_{scr_sec:.2f}s_lt_{min_kbd:.0f}s'
            else:
                # Program scrolled at `last_syn_scroll`; NEVER blanket-ignore the first 0.35s!
                scroll_age = max(0.0, now - float(last_syn_scroll))
                if scroll_age >= 0.06 and scr_sec < (scroll_age - 0.04):
                    return False, f'user_scroll_after_synthetic_scroll_{scr_sec:.2f}s_lt_{scroll_age:.2f}s'
                if scroll_age < 0.12 and scr_sec < 0.08:
                    return False, f'ambiguous_scroll_activity_requires_recheck_{scr_sec:.2f}s_age_{scroll_age:.2f}s'

        # 3) Right-click / in-place mouse click / drag (P0-03 Round 7: ZERO 0.35s blind window!)
        if 'right_click_idle_seconds' in env_state and env_state['right_click_idle_seconds'] is not None:
            rc_sec = float(env_state['right_click_idle_seconds'])
            if rc_sec < min_kbd:
                return False, f'user_right_click_activity_detected_{rc_sec:.2f}s'
        if 'mouse_click_idle_seconds' in env_state and env_state['mouse_click_idle_seconds'] is not None:
            mc_sec = float(env_state['mouse_click_idle_seconds'])
            last_syn_click = synthetic_context.get('last_synthetic_click_at')
            if last_syn_click is None:
                if mc_sec < min_kbd:
                    return False, f'user_mouse_click_activity_detected_{mc_sec:.2f}s'
            else:
                click_age = max(0.0, now - float(last_syn_click))
                if click_age >= 0.06 and mc_sec < (click_age - 0.04):
                    return False, f'user_in_place_click_detected_{mc_sec:.2f}s_lt_{click_age:.2f}s'
                if click_age < 0.12 and mc_sec < 0.08:
                    return False, f'ambiguous_click_activity_requires_recheck_{mc_sec:.2f}s_age_{click_age:.2f}s'

        # 4) Mouse cursor displacement from saved warp position
        if synthetic_context.get('saved_mouse') is not None and env_state.get('mouse_x') is not None and env_state.get('mouse_y') is not None:
            sx, sy = synthetic_context['saved_mouse']
            dist = math.hypot(float(env_state['mouse_x']) - float(sx), float(env_state['mouse_y']) - float(sy))
            if dist > 10.0:
                return False, f'user_mouse_activity_detected_delta_{dist:.1f}px'

        # 5) Frontmost application change
        exp_front = synthetic_context.get('expected_frontmost')
        if exp_front and env_state.get('frontmost_bundle_id') and env_state['frontmost_bundle_id'] != exp_front:
            return False, f"user_switched_frontmost_app_{env_state['frontmost_bundle_id']}"
        if 'app_active' in env_state and not env_state.get('app_active'):
            return False, 'user_deactivated_dingtalk'

        if ('keyboard_idle_seconds' not in env_state and 'mouse_x' not in env_state
                and 'scroll_idle_seconds' not in env_state and 'mouse_click_idle_seconds' not in env_state
                and env_state.get('idle_seconds') is not None and float(env_state['idle_seconds']) < min_idle):
            return False, f"user_not_idle_{float(env_state['idle_seconds']):.1f}s_lt_{min_idle:.0f}s"
        return True, 'ok'

    idle_sec = float(env_state.get('idle_seconds') or 0.0)
    app_active = bool(env_state.get('app_active', True))
    if env_state.get('input_focused') and app_active and idle_sec < min_idle:
        return False, 'user_typing_input_focused'
    if idle_sec < min_idle:
        return False, f'user_not_idle_{idle_sec:.1f}s_lt_{min_idle:.0f}s'
    if 'keyboard_idle_seconds' in env_state and env_state['keyboard_idle_seconds'] is not None:
        kbd_sec = float(env_state['keyboard_idle_seconds'])
        if kbd_sec < min_idle:
            return False, f'user_keyboard_activity_detected_{kbd_sec:.1f}s_lt_{min_idle:.0f}s'
    if 'scroll_idle_seconds' in env_state and env_state['scroll_idle_seconds'] is not None:
        scr_sec = float(env_state['scroll_idle_seconds'])
        if scr_sec < min_idle:
            return False, f'user_scroll_or_trackpad_activity_detected_{scr_sec:.2f}s_lt_{min_idle:.0f}s'
    if 'mouse_click_idle_seconds' in env_state and env_state['mouse_click_idle_seconds'] is not None:
        mc_sec = float(env_state['mouse_click_idle_seconds'])
        if mc_sec < min_idle:
            return False, f'user_mouse_click_activity_detected_{mc_sec:.2f}s_lt_{min_idle:.0f}s'
    return True, 'ok'


def _is_user_activity_reason(reason):
    s = str(reason or '')
    return any(tok in s for tok in (
        'user_', 'typing', 'draft', 'mouse_activity', 'mouse_click', 'in_place_click',
        'right_click', 'keyboard_activity', 'scroll_or_trackpad', 'scroll_after_synthetic',
        'ambiguous_scroll_activity', 'ambiguous_click_activity',
        'switched_frontmost', 'deactivated_dingtalk', 'guard_8',
    ))


def _guard_with_recheck(inspect_fn, cfg, synthetic_context=None, live_sleep=False):
    """P0-03 (Round 7): When ultra-short post-synthetic activity is ambiguous, pause briefly and recheck once;
    user always wins if activity persists or stays uncertain."""
    env1 = inspect_fn()
    safe1, why1 = check_operation_guards(env1, cfg, synthetic_context=synthetic_context)
    if safe1 or not str(why1).startswith('ambiguous_'):
        return safe1, why1, env1
    if live_sleep:
        time.sleep(0.18)
    env2 = inspect_fn()
    safe2, why2 = check_operation_guards(env2, cfg, synthetic_context=synthetic_context)
    return safe2, why2, env2


def _call_select(select_fn, title, min_idle, synthetic_context=None):
    if select_fn is None:
        return default_select_title(title, min_idle=min_idle, synthetic_context=synthetic_context)
    try:
        return select_fn(title, synthetic_context=synthetic_context)
    except TypeError:
        return select_fn(title)


def _call_restore_app(restore_app_fn, bundle_id, synthetic_context=None):
    if restore_app_fn is None:
        return default_restore_app(bundle_id, synthetic_context=synthetic_context)
    try:
        return restore_app_fn(bundle_id, synthetic_context=synthetic_context)
    except TypeError:
        return restore_app_fn(bundle_id)


def _ingest_silent_extra_windows(store, silent_extra_windows_fn, reconcile_fn=None, now_ts=None):
    """Silently ingest other already-open DingTalk windows with pre-write identity & batch integrity checks."""
    db = store.db
    results = []
    extra_pages = silent_extra_windows_fn() or []
    for ep in extra_pages:
        if not ep or len(ep) < 4:
            continue
        etitle, erows, eev, erm = ep[0], ep[1], ep[2], ep[3]
        if not etitle or not erows:
            continue
        prev = RI.preview_resolve_conversation_identity(db, etitle, erows, evidence=eev, room_meta=erm, account_id=store.t.account_id)
        if prev.get('status') == 'isolated':
            with db:
                RI.quarantine_unconfirmed_capture(
                    db, etitle, erows, evidence=eev, room_meta=erm,
                    reason='silent_window_identity_' + str(prev.get('reason') or 'isolated'),
                    candidate_room_ids=prev.get('candidate_room_ids'),
                    account_id=store.t.account_id,
                    mode='silent_extra_window',
                )
            results.append({'title': etitle, 'room_id': None, 'mode': 'silent_window', 'ok': False, 'reason': 'identity_isolated:' + str(prev.get('reason'))})
            continue

        before_max = db.execute('SELECT coalesce(max(id),0) FROM events').fetchone()[0]
        expected=prev.get('room_id') if prev.get('status')=='resolved' else None
        prior=db.execute('''SELECT id FROM context_events WHERE room=? AND position IS NOT NULL
                            ORDER BY position DESC,id DESC LIMIT 1''',(expected,)).fetchone()
        store.put(etitle, erows, evidence=eev, mode='history', room_meta=erm, expected_room_id=expected)
        rid = store.last_room_id
        if rid is None:
            results.append({'title': etitle, 'room_id': None, 'mode': 'silent_window', 'ok': False, 'reason': 'store_put_isolated'})
            continue
        with db:
            store.t.resolve_pending(room_id=rid)
        b_row = db.execute(
            "SELECT id, task_id FROM session_sync_batches WHERE (room_id=? OR (room_id IS NULL AND title=?)) "
            "AND superseded_by_batch_id IS NULL "
            "AND batch_state IN ('open','syncing','partial_gap','failed') ORDER BY id DESC LIMIT 1",
            (rid, etitle),
        ).fetchone()
        if b_row:
            with db:
                record_initial_sync_bounds(db, b_row[0], rid)
        new_ids = [r[0] for r in db.execute('SELECT id FROM events WHERE room=? AND id>? ORDER BY id', (rid,before_max))]
        if reconcile_fn is not None:
            with db:
                reconcile_fn(db, new_event_ids=new_ids, current_room=etitle)
        b_status = 'synced_no_open_batch'
        b_ok = True
        if b_row:
            bid, tid = b_row
            t_matched = False
            if tid:
                tr = db.execute("SELECT linked_event_id FROM session_sync_tasks WHERE id=?", (tid,)).fetchone()
                t_matched = bool(tr and tr[0] is not None and (not new_ids or tr[0] in set(new_ids) or tr[0] > before_max))
            elif new_ids:
                t_matched = True
            with db:
                att_id, _ = _start_attempt(db, bid, sync_mode='silent_window', now_ts=now_ts)
                fin = finalize_task_and_batch_state(
                    db, task_id=tid, room_id=rid,
                    room_hash=db.execute("SELECT room_hash FROM session_sync_batches WHERE id=?", (bid,)).fetchone()[0],
                    title=etitle, preview_matched=t_matched, sync_mode_used='silent_window',
                    update_batch_first=False, update_task=bool(tid),
                )
                ev_res = fin.get('eval') or {}
                b_ok = bool(fin.get('can_complete'))
                b_status = fin.get('integrity_status') or 'waiting_evidence'
                _finish_attempt(
                    db, att_id, stage='silent_window_complete' if b_ok else 'silent_window_incomplete',
                    ok=b_ok, failure_reason=None if b_ok else (fin.get('reason') or ev_res.get('gap_reason')),
                    fetched_other=ev_res.get('fetched_other_count', 0),
                    fetched_self=ev_res.get('fetched_self_count', 0),
                    history_backfill=ev_res.get('history_backfill_count', 0),
                    identity_verified=True, identity_reason=prev.get('reason'),
                    now_ts=now_ts,
                )
        results.append({
            'title': etitle, 'room_id': rid, 'mode': 'silent_window', 'ok': b_ok,
            'new_events': len(new_ids), 'integrity_status': b_status,
            'new_ids':new_ids,'baseline':prior[0] if prior else None,
        })
    return results


def _legacy_foreground_enabled(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='background_op_policies'").fetchone():
        return False
    return bool(db.execute('''SELECT 1 FROM background_op_policies WHERE id=1
        AND background_mode='foreground_assisted' AND allow_move_mouse=1 AND allow_activate_dingtalk=1
        AND allow_change_unread=1 AND allow_use_clipboard=0''').fetchone())


def _legacy_action_allowed(db):
    cfg=get_sync_config(db)
    return (cfg['mode']=='idle_auto_sync' and cfg.get('read_state_warning_acked')
            and not cfg.get('paused') and _legacy_foreground_enabled(db))


def execute_pending_sync_cycle(
    store,
    origin_room_title,
    origin_room_id=None,
    inspect_fn=None,
    select_fn=None,
    read_page_fn=None,
    scroll_up_fn=None,
    scroll_down_fn=None,
    reconcile_fn=None,
    silent_extra_windows_fn=None,
    restore_app_fn=None,
    on_room_synced_fn=None,
    lock_path=LOCK_FILE,
    max_tasks_per_cycle=2,
    now_ts=None,
):
    """Execute one guarded sync cycle according to configured mode ('silent' | 'idle_auto_sync' | 'natural_open')."""
    db = store.db
    ensure_tables(db)
    RI.install(db)
    cfg = get_sync_config(db)
    mode = cfg.get('mode', 'silent')
    inspect = inspect_fn or default_inspect_env
    ts_now = float(now_ts if now_ts is not None else time.time())

    report = {
        'mode': mode,
        'code_build_version': CODE_BUILD_VERSION,
        'paused': bool(cfg.get('paused')),
        'processed': [],
        'skipped_reason': None,
        'restored_origin': None,
        'restore_verified_by_reread': False,
        'restore_reason': '',
        'restored_frontmost_app': None,
        'origin_frontmost_bundle_id': '',
        'aborted_by_user': False,
    }

    if mode in ('silent', 'idle_auto_sync') and silent_extra_windows_fn is not None:
        try:
            silent_res = _ingest_silent_extra_windows(store, silent_extra_windows_fn, reconcile_fn=reconcile_fn, now_ts=ts_now)
            report['processed'].extend(silent_res)
        except Exception as e:
            report['skipped_reason'] = f'silent_extra_window_error:{type(e).__name__}'

    if mode != 'idle_auto_sync':
        if not report['skipped_reason']:
            report['skipped_reason'] = 'mode_is_' + mode
        return report

    if not _legacy_foreground_enabled(db):
        report['skipped_reason'] = 'legacy_navigation_disabled_by_background_policy'
        return report

    if not cfg.get('read_state_warning_acked'):
        report['skipped_reason'] = 'read_state_warning_not_acked'
        return report

    if cfg.get('paused'):
        report['skipped_reason'] = cfg.get('pause_reason') or 'paused_by_user'
        return report

    # Build 4059 P0-01: Reactivate legacy exhausted invisible-target batches (e.g. Room 18) ONCE under
    # multi-path sidebar locate capability so they get re-evaluated cleanly instead of staying dead forever.
    reactivated_batches = reactivate_legacy_invisible_target_batches(db, now_ts=ts_now)
    if reactivated_batches:
        report['reactivated_invisible_batches'] = reactivated_batches

    # Build 4057 #03: Scan ALL eligible pending sync tasks (no tiny max_tasks_per_cycle*3 LIMIT
    # that starves valid later tasks when leading tasks are in backoff, exhausted, disabled, or origin!)
    raw_tasks = db.execute(
        """SELECT id, room_hash, room_id, title, unread, preview_hash, preview_text, task_state
           FROM session_sync_tasks
           WHERE task_state IN ('waiting_recheck', 'awaiting_open')
             AND (unread > 0 OR coalesce(awaiting_new_event, 0) = 1)
           ORDER BY priority ASC, unread DESC, last_changed_at DESC"""
    ).fetchall()

    tasks = []
    backoff_skipped = 0
    for t in raw_tasks:
        if origin_room_title and str(t[3] or '') == str(origin_room_title):
            continue
        rhash = t[1]
        brow = db.execute(
            "SELECT id, next_retry_at, attempt_count, max_retries, batch_state, coalesce(expected_incoming_count,0), coalesce(latest_unread_count,0) "
            "FROM session_sync_batches WHERE room_hash=? AND superseded_by_batch_id IS NULL "
            "AND coalesce(history_isolated,0)=0 "
            "AND batch_state IN ('open','syncing','partial_gap','identity_unconfirmed','failed','waiting_target_visible') "
            "ORDER BY id DESC LIMIT 1",
            (rhash,),
        ).fetchone()
        if t[2] is None and int(t[4] or 0) == 0 and (brow is None or (int(brow[5] or 0) == 0 and int(brow[6] or 0) == 0)):
            # P1-01: Historical unopened room with unread=0 & expected=0 (e.g. Batch #9) must not trigger idle switch
            continue
        if brow:
            _, next_at, att_cnt, max_ret, bstate, _bexp, _bunr = brow
            if next_at is not None and float(next_at) > ts_now:
                backoff_skipped += 1
                continue
            if bstate in ('failed', 'waiting_target_visible') and int(att_cnt or 0) >= int(max_ret or DEFAULT_MAX_RETRIES):
                backoff_skipped += 1
                continue
        tasks.append(t)
        if len(tasks) >= int(max_tasks_per_cycle):
            break

    if not tasks:
        report['skipped_reason'] = 'tasks_in_retry_backoff_or_exhausted' if backoff_skipped else 'no_pending_sync_tasks'
        return report

    if read_page_fn is None:
        report['skipped_reason'] = 'missing_read_page_driver'
        return report

    with SingleFlightGuard(lock_path=lock_path) as acquired:
        if not acquired:
            report['skipped_reason'] = 'single_flight_lock_busy'
            return report

        if origin_room_id is None and origin_room_title:
            _orow0 = db.execute(
                "SELECT min(id) FROM conversations WHERE title=? HAVING count(*)=1",
                (origin_room_title,),
            ).fetchone()
            origin_room_id = _orow0[0] if _orow0 else None
        current_open_room_id = origin_room_id
        env0 = inspect()
        init_ctx = review_draft_binding_context(db, current_open_room_id) or None
        safe0, guard_reason = check_operation_guards(env0, cfg, synthetic_context=init_ctx, now_ts=ts_now)
        if not safe0:
            report['skipped_reason'] = guard_reason
            report['aborted_by_user'] = _is_user_activity_reason(guard_reason)
            return report

        if origin_room_id is None and origin_room_title:
            orow = db.execute(
                "SELECT min(id) FROM conversations WHERE title=? HAVING count(*)=1",
                (origin_room_title,),
            ).fetchone()
            origin_room_id = orow[0] if orow else None
        origin_tail_id, origin_tail_key, _ = _room_baseline(db, origin_room_id)
        origin_frontmost = str(env0.get('frontmost_bundle_id') or '').strip()
        report['origin_frontmost_bundle_id'] = origin_frontmost
        origin_mouse = (
            (float(env0['mouse_x']), float(env0['mouse_y']))
            if (env0.get('mouse_x') is not None and env0.get('mouse_y') is not None)
            else None
        )
        min_idle_cfg = max(1.0, float(cfg.get('idle_threshold_sec') or 25.0))

        switched_away = False
        user_took_over = False
        stay_on_target_for_review = False
        syn_ctx = dict(init_ctx) if isinstance(init_ctx, dict) else None
        touched_attempts = []

        try:
            for tid, rhash, expected_rid, target_title, unread, phash, ptext, tstate in tasks:
                cfg_now = get_sync_config(db)
                env_now = inspect()
                cur_draft_ctx = review_draft_binding_context(db, current_open_room_id)
                if cur_draft_ctx:
                    if syn_ctx is None:
                        syn_ctx = dict(cur_draft_ctx)
                    else:
                        syn_ctx.update(cur_draft_ctx)
                elif isinstance(syn_ctx, dict):
                    syn_ctx.pop('allowed_review_draft_bindings', None)
                    syn_ctx.pop('review_draft_binding_owners', None)
                    syn_ctx.pop('current_room_id', None)
                safe_now, why_now = check_operation_guards(env_now, cfg_now, synthetic_context=syn_ctx)
                if not safe_now:
                    report['aborted_by_user'] = _is_user_activity_reason(why_now)
                    report['skipped_reason'] = why_now
                    if report['aborted_by_user']:
                        user_took_over = True
                    break

                if target_title == origin_room_title:
                    continue

                with db:
                    bid = record_incoming_batch(db, tid, expected_rid, rhash, target_title, unread, phash, ptext, now_ts=ts_now)
                    att_id = None
                    att_no = 0
                    if bid:
                        db.execute(
                            "UPDATE session_sync_batches SET batch_state='syncing', sync_mode_used='idle_auto_sync', "
                            "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                            (bid,),
                        )
                        att_id, att_no = _start_attempt(db, bid, sync_mode='idle_auto_sync', now_ts=ts_now)

                try:
                    sel_res = (_call_select(select_fn, target_title, min_idle_cfg, synthetic_context=syn_ctx)
                               if _legacy_action_allowed(db) else {'ok':False,'reason':'user_revoked_navigation'})
                    if not sel_res or not sel_res.get('ok'):
                        fail_why = (sel_res or {}).get('reason') or 'select_failed'
                        is_user = _is_user_activity_reason(fail_why)
                        is_target_not_visible = fail_why in ('target_row_not_visible_in_sidebar', 'target_not_found_after_sidebar_scan')
                        safe_wait = str((sel_res or {}).get('safe_wait_reason') or '')
                        if is_target_not_visible:
                            st_fail = 'waiting_target_visible'
                            ist_fail = 'waiting_target_visible'
                            fail_detail = safe_wait or fail_why
                        elif 'ambiguous' in fail_why:
                            st_fail = 'identity_unconfirmed'
                            ist_fail = 'identity_unconfirmed'
                            fail_detail = fail_why
                        else:
                            st_fail = 'failed'
                            ist_fail = 'failed'
                            fail_detail = fail_why
                        retry_at = ts_now + _next_retry_delay(att_no)
                        with db:
                            if bid:
                                db.execute(
                                    "UPDATE session_sync_batches SET batch_state=?, integrity_status=?, gap_reason=?, last_error=?, "
                                    "next_retry_at=?, last_user_takeover=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                                    (st_fail, ist_fail, (fail_detail if is_target_not_visible else ''), fail_detail, retry_at, 1 if is_user else 0, bid),
                                )
                                _finish_attempt(
                                    db, att_id, stage='select_target', ok=False, failure_reason=fail_detail,
                                    identity_verified=False, user_takeover=is_user, now_ts=ts_now,
                                )
                            db.execute(
                                "UPDATE session_sync_tasks SET retry_count=retry_count+1, last_processed_at=CURRENT_TIMESTAMP, "
                                "last_result=? WHERE id=?",
                                (fail_detail, tid),
                            )
                        report['processed'].append({
                            'task_id': tid, 'batch_id': bid, 'attempt_no': att_no, 'title': target_title,
                            'ok': False, 'reason': fail_why, 'safe_wait_reason': (fail_detail if is_target_not_visible else ''),
                            'locate_paths_tried': (sel_res or {}).get('locate_paths_tried') or [],
                            'scroll_steps': int((sel_res or {}).get('scroll_steps') or 0),
                        })
                        if is_user:
                            report['aborted_by_user'] = True
                            user_took_over = True
                            break
                        continue

                    switched_away = True
                    smx = sel_res.get('saved_mouse_x')
                    smy = sel_res.get('saved_mouse_y')
                    saved_m = (float(smx), float(smy)) if (smx is not None and smy is not None) else origin_mouse
                    syn_ctx = {
                        'saved_mouse': saved_m,
                        'min_kbd_idle': min_idle_cfg,
                        'expected_frontmost': 'com.alibaba.DingTalkMac',
                        'last_synthetic_click_at': time.time(),
                        'last_synthetic_scroll_at': None,
                    }
                    current_open_room_id = expected_rid
                    syn_ctx.update(review_draft_binding_context(db, current_open_room_id))
                    if select_fn is None:
                        time.sleep(0.9)

                    try:
                        opened = read_page_fn()
                    except Exception as e:
                        fail_why = f'read_after_switch_failed:{type(e).__name__}'
                        retry_at = ts_now + _next_retry_delay(att_no)
                        with db:
                            if bid:
                                db.execute(
                                    "UPDATE session_sync_batches SET batch_state='failed', integrity_status='failed', "
                                    "last_error=?, next_retry_at=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                                    (fail_why, retry_at, bid),
                                )
                                _finish_attempt(db, att_id, stage='read_after_switch', ok=False, failure_reason=fail_why, now_ts=ts_now)
                        report['processed'].append({'task_id': tid, 'batch_id': bid, 'attempt_no': att_no, 'title': target_title, 'ok': False, 'reason': fail_why})
                        continue

                    opened_title, opened_rows, opened_ev, opened_rm = opened[0], opened[1], opened[2], opened[3]
                    if opened_title != target_title:
                        fail_why = f"opened_room_title_mismatch_aborted(method={sel_res.get('method')},same_as_origin={int(opened_title==origin_room_title)})"
                        retry_at = ts_now + _next_retry_delay(att_no)
                        with db:
                            if bid:
                                db.execute(
                                    "UPDATE session_sync_batches SET batch_state='identity_unconfirmed', integrity_status='identity_unconfirmed', "
                                    "last_error=?, next_retry_at=?, last_user_takeover=1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                                    (fail_why, retry_at, bid),
                                )
                                _finish_attempt(
                                    db, att_id, stage='verify_opened_title', ok=False, failure_reason=fail_why,
                                    identity_verified=False, identity_reason=fail_why, user_takeover=True, now_ts=ts_now,
                                )
                        report['processed'].append({'task_id': tid, 'batch_id': bid, 'attempt_no': att_no, 'title': target_title, 'ok': False, 'reason': fail_why})
                        report['aborted_by_user'] = True
                        user_took_over = True
                        break

                    # Pre-write read-only identity verification BEFORE store.put()!
                    prev_res = RI.preview_resolve_conversation_identity(db, opened_title, opened_rows, evidence=opened_ev, room_meta=opened_rm)
                    pre_mismatch = None
                    if prev_res.get('status') == 'isolated':
                        pre_mismatch = 'pre_write_identity_isolated:' + str(prev_res.get('reason') or 'conflict')
                    elif expected_rid is not None and prev_res.get('room_id') != expected_rid:
                        pre_mismatch = f"pre_write_room_id_{prev_res.get('room_id')}_mismatch_expected_{expected_rid}"

                    if pre_mismatch is not None:
                        retry_at = ts_now + _next_retry_delay(att_no)
                        with db:
                            RI.quarantine_unconfirmed_capture(
                                db, opened_title, opened_rows, evidence=opened_ev, room_meta=opened_rm,
                                reason=pre_mismatch,
                                candidate_room_ids=prev_res.get('candidate_room_ids') or ([expected_rid] if expected_rid else []),
                                mode='idle_auto_sync',
                            )
                            if bid:
                                db.execute(
                                    "UPDATE session_sync_batches SET batch_state='identity_unconfirmed', integrity_status='identity_unconfirmed', "
                                    "last_error=?, next_retry_at=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                                    (pre_mismatch, retry_at, bid),
                                )
                                _finish_attempt(
                                    db, att_id, stage='pre_write_identity_check', ok=False, failure_reason=pre_mismatch,
                                    identity_verified=False, identity_reason=pre_mismatch, now_ts=ts_now,
                                )
                            db.execute("UPDATE session_sync_tasks SET last_processed_at=CURRENT_TIMESTAMP, last_result=? WHERE id=?", (pre_mismatch, tid))
                        report['processed'].append({'task_id': tid, 'batch_id': bid, 'attempt_no': att_no, 'title': target_title, 'ok': False, 'reason': pre_mismatch})
                        if att_id and bid:
                            touched_attempts.append((bid, att_id))
                        continue

                    before_max = db.execute('SELECT coalesce(max(id),0) FROM events').fetchone()[0]
                    store.put(opened_title, opened_rows, evidence=opened_ev, mode='history', room_meta=opened_rm)
                    res = store.last_resolution or {}
                    if res.get('status') != 'resolved' or store.last_room_id is None:
                        fail_why = 'room_identity_isolated:' + str(res.get('reason') or 'conflict')
                        retry_at = ts_now + _next_retry_delay(att_no)
                        with db:
                            if bid:
                                db.execute(
                                    "UPDATE session_sync_batches SET batch_state='identity_unconfirmed', integrity_status='identity_unconfirmed', "
                                    "last_error=?, next_retry_at=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                                    (fail_why, retry_at, bid),
                                )
                                _finish_attempt(db, att_id, stage='store_put', ok=False, failure_reason=fail_why, identity_verified=False, now_ts=ts_now)
                            db.execute("UPDATE session_sync_tasks SET last_processed_at=CURRENT_TIMESTAMP, last_result=? WHERE id=?", (fail_why, tid))
                        report['processed'].append({'task_id': tid, 'batch_id': bid, 'attempt_no': att_no, 'title': target_title, 'ok': False, 'reason': fail_why})
                        if att_id and bid:
                            touched_attempts.append((bid, att_id))
                        continue

                    resolved_rid = store.last_room_id
                    with db:
                        store.t.resolve_pending(room_id=resolved_rid)
                        if bid:
                            # P0-02: Capture first-page upper/lower bounds BEFORE any upward scroll!
                            record_initial_sync_bounds(db, bid, resolved_rid)

                    new_ids = [r[0] for r in db.execute('SELECT id FROM events WHERE id>? ORDER BY id', (before_max,)).fetchall()]
                    tail_matched = False
                    if reconcile_fn is not None:
                        with db:
                            reconcile_fn(db, new_event_ids=new_ids, current_room=opened_title)
                        trow = db.execute("SELECT linked_event_id FROM session_sync_tasks WHERE id=?", (tid,)).fetchone()
                        tail_matched = bool(trow and trow[0] is not None and (not new_ids or trow[0] in set(new_ids) or trow[0] > before_max))
                    else:
                        tail_matched = bool(new_ids)

                    with db:
                        ev_res = evaluate_batch_integrity(db, bid, room_id=resolved_rid, tail_preview_matched=tail_matched, sync_mode_used='idle_auto_sync')

                    steps_up = 0
                    max_steps = int(cfg_now.get('max_scroll_up_steps') or 8)
                    while ev_res.get('need_scroll_up') and scroll_up_fn is not None and steps_up < max_steps:
                        safe_step, why_step, env_step = _guard_with_recheck(
                            inspect, get_sync_config(db), synthetic_context=syn_ctx, live_sleep=(inspect_fn is None)
                        )
                        if safe_step and not _legacy_action_allowed(db):
                            safe_step, why_step = False, 'user_revoked_navigation'
                        if not safe_step:
                            report['aborted_by_user'] = _is_user_activity_reason(why_step)
                            user_took_over = True
                            report['skipped_reason'] = 'scroll_aborted_' + why_step
                            break
                        try:
                            syn_ctx['last_synthetic_scroll_at'] = time.time()
                            up_page = scroll_up_fn(opened_title)
                            syn_ctx['last_synthetic_scroll_at'] = time.time()
                        except Exception as se:
                            if _is_user_activity_reason(str(se)):
                                user_took_over = True
                                report['aborted_by_user'] = True
                            ev_res = dict(ev_res, ok=False, gap_reason=f'scroll_up_exception:{type(se).__name__}:{str(se)[:40]}')
                            break
                        if not up_page or not up_page[1]:
                            break
                        if up_page[0] != opened_title:
                            report['aborted_by_user'] = True
                            user_took_over = True
                            report['skipped_reason'] = 'scroll_room_changed_by_user'
                            break
                        steps_up += 1
                        up_mode = 'history' if not ev_res.get('baseline_bridge_verified') else 'history_up'
                        store.put(up_page[0], up_page[1], evidence=up_page[2], mode=up_mode, room_meta=up_page[3])
                        with db:
                            store.t.resolve_pending(room_id=resolved_rid)
                            if reconcile_fn is not None:
                                reconcile_fn(db, current_room=opened_title)
                                trow2 = db.execute("SELECT linked_event_id FROM session_sync_tasks WHERE id=?", (tid,)).fetchone()
                                if trow2 and trow2[0] is not None:
                                    tail_matched = True
                            ev_res = evaluate_batch_integrity(db, bid, room_id=resolved_rid, tail_preview_matched=tail_matched, sync_mode_used='idle_auto_sync')
                        if not ev_res.get('need_scroll_up'):
                            break

                    if steps_up > 0 and scroll_down_fn is not None and not user_took_over:
                        for _ in range(steps_up):
                            safe_dn, why_dn, env_dn = _guard_with_recheck(
                                inspect, get_sync_config(db), synthetic_context=syn_ctx, live_sleep=(inspect_fn is None)
                            )
                            if safe_dn and not _legacy_action_allowed(db):
                                safe_dn, why_dn = False, 'user_revoked_navigation'
                            if not safe_dn:
                                user_took_over = True
                                report['aborted_by_user'] = _is_user_activity_reason(why_dn)
                                break
                            try:
                                syn_ctx['last_synthetic_scroll_at'] = time.time()
                                dn_page = scroll_down_fn(opened_title)
                                syn_ctx['last_synthetic_scroll_at'] = time.time()
                            except Exception as de:
                                if _is_user_activity_reason(str(de)):
                                    user_took_over = True
                                    report['aborted_by_user'] = True
                                break
                            if not dn_page or dn_page[0] != opened_title:
                                break
                            store.put(dn_page[0], dn_page[1], evidence=dn_page[2], mode='history_down', room_meta=dn_page[3])

                    # Re-check via unified completion gate to guard against concurrent state_version changes (P0-02)
                    eval_ver = get_batch_state_version(db, bid)
                    with db:
                        fin = finalize_task_and_batch_state(
                            db, task_id=tid, room_id=resolved_rid, room_hash=rhash, title=target_title,
                            unread=0, preview_hash=phash, preview_text=ptext,
                            preview_matched=tail_matched, sync_mode_used='idle_auto_sync',
                            update_batch_first=False, expected_state_version=eval_ver, update_task=True,
                        )
                        if fin.get('eval'):
                            ev_res = fin['eval']
                        batch_complete = bool(fin.get('can_complete'))
                        if not batch_complete:
                            retry_at = ts_now + _next_retry_delay(att_no)
                            if bid:
                                db.execute(
                                    "UPDATE session_sync_batches SET next_retry_at=?, last_error=?, "
                                    "last_user_takeover=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                                    (retry_at, fin.get('reason') or ev_res.get('gap_reason') or 'batch_incomplete', 1 if user_took_over else 0, bid),
                                )
                        _finish_attempt(
                            db, att_id,
                            stage='completed' if batch_complete else ('user_takeover' if user_took_over else 'incomplete_gap'),
                            ok=batch_complete,
                            failure_reason=None if batch_complete else (fin.get('reason') or ev_res.get('gap_reason')),
                            fetched_other=ev_res.get('fetched_other_count', 0),
                            fetched_self=ev_res.get('fetched_self_count', 0),
                            history_backfill=ev_res.get('history_backfill_count', 0),
                            identity_verified=True,
                            identity_reason=prev_res.get('reason'),
                            user_takeover=user_took_over,
                            now_ts=ts_now,
                        )
                    if att_id and bid:
                        touched_attempts.append((bid, att_id))

                    report['processed'].append({
                        'task_id': tid, 'batch_id': bid, 'attempt_no': att_no,
                        'title': target_title, 'room_id': resolved_rid,
                        'ok': batch_complete, 'steps_up': steps_up,
                        'fetched_other': ev_res.get('fetched_other_count', 0),
                        'fetched_self': ev_res.get('fetched_self_count', 0),
                        'history_backfill': ev_res.get('history_backfill_count', 0),
                        'batch_state': ev_res.get('batch_state'),
                        'integrity_status': ev_res.get('integrity_status'),
                        'gap_reason': ev_res.get('gap_reason'),
                    })
                    if on_room_synced_fn is not None and batch_complete and not user_took_over and resolved_rid is not None:
                        fresh_other_ids = [
                            r[0] for r in db.execute(
                                "SELECT id FROM context_events WHERE room=? AND id>? AND direction='other' AND position IS NOT NULL ORDER BY position ASC, id ASC",
                                (resolved_rid, before_max),
                            ).fetchall()
                        ]
                        if fresh_other_ids:
                            def _is_user_active_now():
                                env_chk = inspect()
                                cfg_chk = get_sync_config(db)
                                safe_chk, why_chk = check_operation_guards(env_chk, cfg_chk, synthetic_context=syn_ctx)
                                if not safe_chk or not _legacy_action_allowed(db):
                                    return True, why_chk
                                return False, ''
                            try:
                                cb_res = on_room_synced_fn(
                                    room_id=resolved_rid,
                                    room_title=target_title,
                                    new_event_ids=fresh_other_ids,
                                    is_user_active_fn=_is_user_active_now,
                                )
                                report['processed'][-1]['reply_cycle'] = cb_res
                                if cb_res == 'user_active':
                                    user_took_over = True
                                    report['aborted_by_user'] = True
                                elif cb_res == 'manual_review_popup_blocking':
                                    # Explicit legacy opt-in only: keep DingTalk on the review chat.
                                    stay_on_target_for_review = True
                                    report['stay_on_target_for_review'] = True
                                elif cb_res in ('manual_review_popup', 'manual_review_notified_nonblocking'):
                                    # Phase 6 P0-03 / Build 4057-4058 P0-02: human review in one room must NEVER block
                                    # reading/drafting/replying for other contacts. Refresh verified SHA-256 hashes of
                                    # open assistant-filled review drafts so native `session_switch` preserves Contact A's
                                    # composer draft untouched while switching safely to Contact B (or restoring origin)!
                                    report['manual_review_nonblocking'] = True
                                    if isinstance(syn_ctx, dict):
                                        syn_ctx.update(review_draft_binding_context(db, current_open_room_id))
                            except Exception as _cb_exc:
                                report['processed'][-1]['reply_cycle'] = 'error:' + type(_cb_exc).__name__
                    if user_took_over or stay_on_target_for_review:
                        break
                except Exception as task_exc:
                    fail_why = f'task_exception:{type(task_exc).__name__}'
                    is_user_exc = _is_user_activity_reason(str(task_exc))
                    if is_user_exc:
                        user_took_over = True
                        report['aborted_by_user'] = True
                    retry_at = ts_now + _next_retry_delay(att_no)
                    try:
                        with db:
                            if bid:
                                db.execute(
                                    "UPDATE session_sync_batches SET batch_state='failed', integrity_status='failed', "
                                    "last_error=?, next_retry_at=?, last_user_takeover=CASE WHEN ? THEN 1 ELSE last_user_takeover END, "
                                    "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                                    (fail_why, retry_at, 1 if is_user_exc else 0, bid),
                                )
                                _finish_attempt(db, att_id, stage='exception', ok=False, failure_reason=fail_why, user_takeover=is_user_exc, now_ts=ts_now)
                    except Exception:
                        pass
                    report['processed'].append({'task_id': tid, 'batch_id': bid, 'attempt_no': att_no, 'title': target_title, 'ok': False, 'reason': fail_why})
                    if att_id and bid:
                        touched_attempts.append((bid, att_id))
                    break
        finally:
            if switched_away and not stay_on_target_for_review and cfg.get('auto_restore_origin', True) and origin_room_title:
                restore_ok = False
                restore_why = ''
                frontmost_ok = None
                if user_took_over:
                    restore_ok = False
                    restore_why = 'abandoned_restore_user_active'
                else:
                    try:
                        env_fin = inspect()
                        cfg_fin = get_sync_config(db)
                        safe_fin, why_fin = check_operation_guards(env_fin, cfg_fin, synthetic_context=syn_ctx)
                        if safe_fin and not _legacy_action_allowed(db):
                            safe_fin, why_fin = False, 'user_revoked_navigation'
                        if not safe_fin:
                            restore_ok = False
                            if _is_user_activity_reason(why_fin):
                                user_took_over = True
                                report['aborted_by_user'] = True
                            restore_why = 'abandoned_restore_' + why_fin
                        else:
                            rr = _call_select(select_fn, origin_room_title, min_idle_cfg, synthetic_context=syn_ctx)
                            if not (rr and rr.get('ok')):
                                restore_ok = False
                                rr_why = str((rr or {}).get('reason') or '')
                                restore_why = 'restore_select_failed:' + rr_why
                                # P0-05 FIX: Record user_takeover=1 consistently when restore select detects user activity!
                                if _is_user_activity_reason(rr_why):
                                    user_took_over = True
                                    report['aborted_by_user'] = True
                            else:
                                if select_fn is None:
                                    time.sleep(0.85)
                                syn_ctx = dict(
                                    syn_ctx or {},
                                    last_synthetic_click_at=time.time(),
                                    saved_mouse=(float(rr['saved_mouse_x']), float(rr['saved_mouse_y']))
                                    if (rr.get('saved_mouse_x') is not None and rr.get('saved_mouse_y') is not None)
                                    else (syn_ctx or {}).get('saved_mouse'),
                                )
                                try:
                                    reread = read_page_fn()
                                    rt, rrows, rev, rrm = reread[0], reread[1], reread[2], reread[3]
                                    if rt != origin_room_title:
                                        restore_ok = False
                                        restore_why = 'restore_reread_title_mismatch'
                                    else:
                                        rprev = RI.preview_resolve_conversation_identity(db, rt, rrows, evidence=rev, room_meta=rrm)
                                        if origin_room_id is not None and rprev.get('room_id') != origin_room_id:
                                            restore_ok = False
                                            restore_why = f"restore_reread_identity_mismatch_{rprev.get('room_id')}_vs_{origin_room_id}"
                                        else:
                                            restore_ok = True
                                            report['restore_verified_by_reread'] = True
                                            rkeys = {r[0] for r in (rrows or []) if r and len(r) >= 1 and r[0]}
                                            pos_note = 'tail_anchor_present' if (origin_tail_key and origin_tail_key in rkeys) else 'identity_verified'
                                            restore_why = 'restore_reread_verified_' + pos_note
                                except Exception as re_exc:
                                    restore_ok = False
                                    restore_why = f'restore_reread_failed:{type(re_exc).__name__}'

                                if restore_ok and origin_frontmost and origin_frontmost != 'com.alibaba.DingTalkMac':
                                    env_app = inspect()
                                    safe_app, why_app = check_operation_guards(env_app, get_sync_config(db), synthetic_context=syn_ctx)
                                    if safe_app and not _legacy_action_allowed(db):
                                        safe_app, why_app = False, 'user_revoked_navigation'
                                    if safe_app:
                                        fa_res = _call_restore_app(restore_app_fn, origin_frontmost, synthetic_context=syn_ctx)
                                        frontmost_ok = bool(fa_res and fa_res.get('ok'))
                                        if not frontmost_ok:
                                            fa_why = str((fa_res or {}).get('reason') or '')
                                            if _is_user_activity_reason(fa_why):
                                                user_took_over = True
                                                report['aborted_by_user'] = True
                                            restore_why += '|frontmost_restore_failed:' + fa_why
                                    else:
                                        frontmost_ok = False
                                        if _is_user_activity_reason(why_app):
                                            user_took_over = True
                                            report['aborted_by_user'] = True
                                        restore_why += '|frontmost_abandoned_' + why_app
                    except Exception as fin_exc:
                        restore_ok = False
                        restore_why = f'restore_exception:{type(fin_exc).__name__}'

                report['restored_origin'] = restore_ok
                report['restore_reason'] = restore_why
                report['restored_frontmost_app'] = frontmost_ok
                if not restore_ok and not report['skipped_reason']:
                    report['skipped_reason'] = restore_why
                try:
                    with db:
                        for b_id, a_id in touched_attempts:
                            db.execute(
                                "UPDATE session_sync_batches SET last_restore_verified=?, last_restore_reason=?, "
                                "last_user_takeover=CASE WHEN ? THEN 1 ELSE last_user_takeover END WHERE id=?",
                                (1 if restore_ok else 0, restore_why, 1 if user_took_over else 0, b_id),
                            )
                            db.execute(
                                "UPDATE session_sync_attempts SET restore_verified=?, restore_reason=?, "
                                "frontmost_restored=?, user_takeover=CASE WHEN ? THEN 1 ELSE user_takeover END WHERE id=?",
                                (1 if restore_ok else 0, restore_why,
                                 (1 if frontmost_ok else 0) if frontmost_ok is not None else None,
                                 1 if user_took_over else 0, a_id),
                            )
                except Exception:
                    pass

    return report


# ── Unified 9-State Sync Status Summary for Workbench ──

def build_sync_dashboard(db, health_path=None):
    """Build complete user-friendly sync management snapshot (read-only, desensitized)."""
    cfg = get_sync_config(db)
    import config as _cfg
    hp = Path(health_path) if health_path else _cfg.health_file(create_dir=False)
    if not hp.is_file() and not health_path:
        alt_hp = V4_DIR / '.sync-health'
        if alt_hp.is_file():
            hp = alt_hp
    health = {}
    if hp.is_file():
        try:
            health = json.loads(hp.read_text(encoding='utf-8'))
        except Exception:
            health = {}

    now = time.time()
    hb = health.get('heartbeat')
    process_running = bool(hb and (now - float(hb)) < 30.0)
    last_read = health.get('last_ok_read')
    last_write = health.get('last_ok_write') or health.get('last_db_commit')
    last_insert = health.get('last_event_insert')
    actual_read_ok = bool(process_running and health.get('state') in ('ok', 'waiting_for_new_page', 'session_changed') and last_read)
    actual_write_ok = bool(health.get('storage_ok') and last_write)

    has_tasks = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_tasks'").fetchone())
    has_batches = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_batches'").fetchone())
    has_gaps = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_gaps'").fetchone())
    has_pw = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='view' AND name='pending_work'").fetchone())
    has_conf = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_conflicts'").fetchone())

    open_conflicts = set()
    if has_conf:
        for (craw,) in db.execute("SELECT candidate_room_ids FROM conversation_conflicts WHERE status='open'").fetchall():
            try:
                for x in json.loads(craw or '[]'):
                    open_conflicts.add(int(x))
            except Exception:
                pass

    gap_rooms = set()
    open_gaps_count = 0
    if has_gaps:
        grows = db.execute("SELECT room FROM sync_gaps WHERE state IN ('open','rechecking','needs_recheck','unverified','unverified_no_baseline')").fetchall()
        open_gaps_count = len(grows)
        gap_rooms = {r[0] for r in grows if r[0] is not None}

    pw_by_room = {}
    pending_work_total = 0
    if has_pw:
        for rid, cnt in db.execute("SELECT room, count(*) FROM pending_work GROUP BY room").fetchall():
            pw_by_room[rid] = cnt
            pending_work_total += cnt

    batch_by_room = {}
    batch_by_hash = {}
    if has_batches:
        bc = _cols(db, 'session_sync_batches')
        sup_where = "WHERE superseded_by_batch_id IS NULL" if 'superseded_by_batch_id' in bc else ""
        ist_col = "coalesce(integrity_status, batch_state)" if 'integrity_status' in bc else "batch_state"
        att_col = "coalesce(attempt_count, 0)" if 'attempt_count' in bc else "0"
        for r in db.execute(
            f"SELECT id, room_id, room_hash, batch_state, {ist_col}, first_unread_count, latest_unread_count, "
            f"fetched_other_count, fetched_self_count, has_gap, need_scroll_up, gap_reason, last_error, {att_col} "
            f"FROM session_sync_batches {sup_where} ORDER BY id DESC"
        ).fetchall():
            info = {
                'batch_id': r[0], 'room_id': r[1], 'room_hash': r[2], 'batch_state': r[3],
                'integrity_status': r[4], 'first_unread': r[5], 'latest_unread': r[6],
                'fetched_other': r[7], 'fetched_self': r[8], 'has_gap': bool(r[9]),
                'need_scroll_up': bool(r[10]), 'gap_reason': r[11] or '', 'last_error': r[12] or '',
                'attempt_count': int(r[13] or 0),
            }
            if r[1] is not None and r[1] not in batch_by_room:
                batch_by_room[r[1]] = info
            if r[2] not in batch_by_hash:
                batch_by_hash[r[2]] = info

    rooms_list = []
    counts_by_code = {k: 0 for k in ROOM_STATUS_LABELS}

    cols_c = _cols(db, 'conversations')
    id_st_expr = "coalesce(identity_status,'legacy')" if 'identity_status' in cols_c else "'legacy'"
    for rid, title, kind, id_st in db.execute(f"SELECT id, title, coalesce(kind,'unknown'), {id_st_expr} FROM conversations ORDER BY id").fetchall():
        ev_cnt = db.execute("SELECT count(*) FROM context_events WHERE room=?", (rid,)).fetchone()[0]
        task = db.execute(
            "SELECT id, task_state, outcome_category, unread, last_result FROM session_sync_tasks WHERE room_id=? ORDER BY last_changed_at DESC LIMIT 1",
            (rid,),
        ).fetchone() if has_tasks else None
        batch = batch_by_room.get(rid)
        reason = ''
        if id_st == 'conflict' or rid in open_conflicts or (batch and batch['integrity_status'] == 'identity_unconfirmed'):
            code = 'identity_unconfirmed'
            reason = (batch or {}).get('last_error') or '存在同名或身份冲突待确认'
        elif batch and batch['batch_state'] == 'syncing':
            code = 'syncing_now'
            reason = '正在自动补录完整正文'
        elif batch and (batch['batch_state'] == 'failed' or batch['integrity_status'] == 'failed'):
            code = 'sync_failed'
            reason = batch['last_error'] or '补录失败'
        elif batch and (batch['integrity_status'] in ('partial_gap', 'count_mismatch', 'history_only', 'snapshot_gap', 'initial_boundary_unverified') or batch['has_gap']):
            code = 'possible_missing_messages'
            reason = batch['gap_reason'] or '未完成连续重叠核验'
        elif task and task[1] == 'waiting_recheck':
            if cfg['mode'] == 'idle_auto_sync' and not cfg.get('paused'):
                code = 'waiting_idle_sync'
                reason = f"未读 {task[3]} 条，等待电脑空闲后自动补录"
            elif int(task[3] or 0) > 0:
                code = 'new_message_detected'
                reason = f"发现未读 {task[3]} 条（当前为{SYNC_MODE_LABELS[cfg['mode']]}）"
            else:
                code = 'preview_only'
                reason = task[4] or '仅有列表预览，尚未核对完整正文'
        elif rid in gap_rooms or pw_by_room.get(rid, 0) > 0:
            code = 'possible_missing_messages'
            reason = f"存在历史缺口或 {pw_by_room.get(rid, 0)} 批待定位"
        else:
            code = 'synced_complete'
            reason = '正文与时间线已核对'

        counts_by_code[code] += 1
        rooms_list.append({
            'room_id': rid, 'title': title, 'kind': kind, 'context_events': ev_cnt,
            'unread': int(task[3]) if task else 0,
            'status_code': code, 'status_label': ROOM_STATUS_LABELS[code], 'reason': reason,
            'integrity_status': batch['integrity_status'] if batch else 'complete_verified',
        })

    if has_tasks:
        for tid, rhash, rid, title, tstate, outcome, unread, lres in db.execute(
            "SELECT id, room_hash, room_id, title, task_state, outcome_category, unread, last_result "
            "FROM session_sync_tasks WHERE room_id IS NULL AND task_state!='no_sync_needed' ORDER BY priority ASC, unread DESC"
        ).fetchall():
            batch = batch_by_hash.get(rhash)
            if batch and batch['batch_state'] == 'syncing':
                code = 'syncing_now'; reason = '正在自动补录'
            elif batch and batch['integrity_status'] == 'identity_unconfirmed':
                code = 'identity_unconfirmed'; reason = batch['last_error'] or '侧栏重名待确认'
            elif batch and (batch['batch_state'] == 'failed' or batch['integrity_status'] == 'failed'):
                code = 'sync_failed'; reason = batch['last_error'] or '自动切换失败'
            elif cfg['mode'] == 'idle_auto_sync' and not cfg.get('paused') and int(unread or 0) > 0:
                code = 'waiting_idle_sync'; reason = f"未读 {unread} 条，等待空闲补录"
            elif tstate == 'awaiting_open':
                code = 'awaiting_user_open'; reason = '钉钉未暴露非当前会话全文，等待自然打开或开启空闲补录'
            else:
                code = 'preview_only'; reason = lres or '仅有会话预览'
            counts_by_code[code] += 1
            rooms_list.append({
                'room_id': None, 'task_id': tid, 'title': title, 'kind': 'unknown', 'context_events': 0,
                'unread': int(unread or 0),
                'status_code': code, 'status_label': ROOM_STATUS_LABELS[code], 'reason': reason,
            })

    waiting_body = (
        counts_by_code['new_message_detected'] + counts_by_code['preview_only']
        + counts_by_code['waiting_idle_sync'] + counts_by_code['awaiting_user_open']
    )

    # P1-03 (Round 7): Honest top-level diagnostics (NEVER lump degraded states into "同步正常"!)
    unverified_speaker_ctx = 0
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='view' AND name='context_events'").fetchone() and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='identity_links'").fetchone():
        unverified_speaker_ctx = db.execute(
            "SELECT count(*) FROM context_events e LEFT JOIN identity_links l ON l.identity_id=e.author "
            "WHERE e.direction='other' AND l.person_id IS NULL"
        ).fetchone()[0]

    consistency = audit_sync_consistency(db)
    active_integrity_risks = counts_by_code['possible_missing_messages'] + counts_by_code['sync_failed'] + counts_by_code['identity_unconfirmed']
    # Latest batch progress (fetched vs expected) and last restore outcome
    latest_batch_summary = None
    if has_batches:
        bc = _cols(db, 'session_sync_batches')
        exp_c = "coalesce(expected_incoming_count, first_unread_count)" if 'expected_incoming_count' in bc else "first_unread_count"
        ist_c = "coalesce(integrity_status, batch_state)" if 'integrity_status' in bc else "batch_state"
        iso_c = "coalesce(history_isolated, 0)" if 'history_isolated' in bc else "0"
        lr_c = "last_restore_verified" if 'last_restore_verified' in bc else "NULL"
        lrr_c = "last_restore_reason" if 'last_restore_reason' in bc else "''"
        lut_c = "coalesce(last_user_takeover, 0)" if 'last_user_takeover' in bc else "0"
        lb = db.execute(
            f"SELECT id, room_id, batch_state, {ist_c}, fetched_other_count, {exp_c}, {iso_c}, {lr_c}, {lrr_c}, {lut_c} "
            f"FROM session_sync_batches WHERE superseded_by_batch_id IS NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if lb:
            latest_batch_summary = {
                'batch_id': lb[0], 'room_id': lb[1], 'batch_state': lb[2], 'integrity_status': lb[3],
                'fetched_other': int(lb[4] or 0), 'expected_incoming': int(lb[5] or 0),
                'history_isolated': bool(lb[6]), 'last_restore_verified': (bool(lb[7]) if lb[7] is not None else None),
                'last_restore_reason': lb[8] or '', 'last_user_takeover': bool(lb[9]),
            }

    if not process_running:
        overall_code, overall_label = 'listener_offline', '后台监听未运行'
    elif not actual_read_ok:
        overall_code, overall_label = 'alive_cannot_read', f"后台存活但当前无法读取钉钉窗口（{health.get('state') or 'unknown'}）"
    elif not actual_write_ok:
        overall_code, overall_label = 'db_write_unavailable', '数据库写入异常'
    elif not consistency['ok']:
        overall_code, overall_label = 'consistency_mismatch', f"任务与批次存在 {consistency['issue_count']} 处状态不一致"
    elif active_integrity_risks > 0:
        overall_code, overall_label = 'integrity_risk_present', f"存在 {active_integrity_risks} 个完整性/身份风险会话"
    elif waiting_body > 0:
        overall_code, overall_label = 'waiting_full_body', f"仍有 {waiting_body} 个会话仅有预览待获取正文"
    elif unverified_speaker_ctx > 0:
        overall_code, overall_label = 'unverified_speakers_present', f"正文已读但仍有 {unverified_speaker_ctx} 条有效上下文发言人未确认"
    else:
        overall_code, overall_label = 'all_verified_ok', '同步正常（读取/入库/完整性/身份均核实）'

    return {
        'ok': True,
        'code_build_version': CODE_BUILD_VERSION,
        'sync_mode': cfg['mode'],
        'sync_mode_label': SYNC_MODE_LABELS[cfg['mode']],
        'paused': bool(cfg.get('paused')),
        'pause_reason': cfg.get('pause_reason') or '',
        'idle_threshold_sec': cfg.get('idle_threshold_sec', 25.0),
        'read_state_warning_acked': bool(cfg.get('read_state_warning_acked')),
        'overall_status_code': overall_code,
        'overall_status_label': overall_label,
        'runtime': {
            'process_running': process_running,
            'actual_read_ok': actual_read_ok,
            'actual_db_write_ok': actual_write_ok,
            'listener_state': health.get('state') or 'unknown',
            'loaded_code_build_version': health.get('code_build_version') or 'unknown',
            'window_state': health.get('window_state') or 'unknown',
            'last_ok_read': last_read,
            'last_ok_write': last_write,
            'last_event_insert': last_insert,
            'current_processing_room': health.get('auto_sync_current_room') or '',
            'last_auto_sync_result': health.get('auto_sync_last_result') or 'idle',
            'last_auto_sync_pause_reason': health.get('auto_sync_pause_reason') or '',
            'paused_by_user_activity': _is_user_activity_reason(health.get('auto_sync_pause_reason') or ''),
            'last_restore_verified': health.get('auto_sync_restored_origin'),
            'last_restore_reason': health.get('auto_sync_restore_reason') or '',
            'last_frontmost_restored': health.get('auto_sync_restored_frontmost'),
            'silent_extra_windows_wired': bool(health.get('silent_extra_windows_wired')),
        },
        'summary': {
            'synced_complete': counts_by_code['synced_complete'],
            'waiting_full_body': waiting_body,
            'pending_work_batches': pending_work_total,
            'open_sync_gaps': open_gaps_count,
            'integrity_risk_rooms': active_integrity_risks,
            'unverified_speaker_context_events': unverified_speaker_ctx,
            'consistency_ok': consistency['ok'],
            'consistency_issue_count': consistency['issue_count'],
            'latest_batch': latest_batch_summary,
            'counts_by_status': counts_by_code,
        },
        'rooms': rooms_list,
    }


def export_diagnostic_report(db, health_path=None):
    """P1-03 (Round 7): Export strictly desensitized runtime & DB diagnostic JSON (NO message bodies, NO real names, NO API keys)."""
    dash = build_sync_dashboard(db, health_path=health_path)
    consistency = audit_sync_consistency(db)
    db_counts = {}
    for k, sql in (
        ('events', 'SELECT count(*) FROM events'),
        ('context_events', 'SELECT count(*) FROM context_events'),
        ('people', 'SELECT count(*) FROM people'),
        ('identities', 'SELECT count(*) FROM identities'),
        ('conversations', 'SELECT count(*) FROM conversations'),
        ('pending_work', 'SELECT count(*) FROM pending_work'),
        ('sync_tasks', 'SELECT count(*) FROM session_sync_tasks'),
        ('sync_batches', 'SELECT count(*) FROM session_sync_batches'),
        ('sync_attempts', 'SELECT count(*) FROM session_sync_attempts'),
        ('time_anchors', 'SELECT count(*) FROM time_anchors'),
    ):
        try:
            db_counts[k] = int(db.execute(sql).fetchone()[0])
        except Exception:
            db_counts[k] = None
    batches_safe = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_batches'").fetchone():
        bc = _cols(db, 'session_sync_batches')
        exp_c = "coalesce(expected_incoming_count, first_unread_count)" if 'expected_incoming_count' in bc else "first_unread_count"
        iso_c = "coalesce(history_isolated, 0)" if 'history_isolated' in bc else "0"
        ver_c = "coalesce(state_version, 1)" if 'state_version' in bc else "1"
        for r in db.execute(
            f"SELECT id, task_id, room_id, batch_state, coalesce(integrity_status, batch_state), "
            f"first_unread_count, latest_unread_count, {exp_c}, fetched_other_count, "
            f"coalesce(history_backfill_count,0), {iso_c}, {ver_c}, superseded_by_batch_id, gap_reason, last_error "
            f"FROM session_sync_batches ORDER BY id ASC"
        ).fetchall():
            batches_safe.append({
                'batch_id': r[0], 'task_id': r[1], 'room_id': r[2],
                'batch_state': r[3], 'integrity_status': r[4],
                'first_unread': r[5], 'latest_unread': r[6], 'expected_incoming': r[7],
                'fetched_other': r[8], 'history_backfill': r[9], 'history_isolated': bool(r[10]),
                'state_version': r[11], 'superseded_by_batch_id': r[12],
                'gap_reason': r[13] or '', 'last_error': r[14] or '',
            })
    return {
        'ok': True,
        'desensitized': True,
        'generated_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'code_build_version': CODE_BUILD_VERSION,
        'overall_status_code': dash['overall_status_code'],
        'overall_status_label': dash['overall_status_label'],
        'sync_mode': dash['sync_mode'],
        'paused': dash['paused'],
        'runtime': dash['runtime'],
        'db_counts': db_counts,
        'summary': dash['summary'],
        'consistency_audit': consistency,
        'batches': batches_safe,
    }


def diagnose_pending_and_gaps(db):
    """Phase 6 P1-01: Non-destructive per-item diagnosis of ALL pending batches, open sync_gaps,
    and incomplete session_sync_batches. Strictly separates historical completeness from live-reply
    context completeness, WITHOUT deleting any row!"""
    import sync as sync_mod
    room_titles = {}
    room_kinds = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='conversations'").fetchone():
        for rid, title, kind in db.execute("SELECT id, title, kind FROM conversations").fetchall():
            room_titles[int(rid)] = str(title or '')
            room_kinds[int(rid)] = str(kind or '')
    enabled_rooms = set()
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_preferences'").fetchone():
        for (rid,) in db.execute("SELECT room FROM dm_preferences WHERE mode IN ('natural','draft')").fetchall():
            enabled_rooms.add(int(rid))
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='group_auto_rules'").fetchone():
        for (rid,) in db.execute("SELECT room FROM group_auto_rules WHERE mode IN ('at_auto','all_auto','draft')").fetchall():
            enabled_rooms.add(int(rid))

    pending_items = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='pending'").fetchone():
        for rowid, rid, raw in db.execute("SELECT rowid, room, batch FROM pending ORDER BY rowid").fetchall():
            rtitle = room_titles.get(int(rid), f'会话#{rid}') if rid is not None else '未关联会话'
            try:
                parsed = json.loads(raw or '[]')
            except Exception:
                parsed = []
            bodies = [str(r[3] or '').strip() for r in parsed if isinstance(r, list) and len(r) >= 4]
            sample_preview = ' | '.join(b[:24] for b in bodies if b)[:80]
            has_keys = any(isinstance(r, list) and len(r) >= 1 and bool(r[0]) for r in parsed)
            is_self_room = ('我（' in rtitle or '我(' in rtitle or rtitle == '文件传输助手')
            is_ui_noise = bool(
                not bodies
                or all(
                    (b in ('@', 'AI小钉:', 'AI小钉：') or b.endswith('分钟前') or b.endswith('小时前') or len(b) <= 2)
                    for b in bodies
                )
            )
            if is_self_room:
                cat, note = 'self_chat_or_system_room', '本人自聊或系统会话，不触发自动回复，已与实时回复隔离'
            elif is_ui_noise:
                cat, note = 'ui_fragment_noise', '历史界面碎片或时间戳残片，非真实待定位聊天正文，已与实时回复隔离'
            elif not has_keys:
                cat, note = 'historical_unanchored', '早期无消息标识的历史快照，缺少重叠锚点，保留原始记录但与实时新消息隔离'
            else:
                cat, note = 'historical_unanchored', '历史待定位批次，保留原始记录供人工补录，不阻塞已启用会话的实时回复'
            pending_items.append({
                'rowid': int(rowid),
                'room_id': int(rid) if rid is not None else None,
                'room_title': rtitle,
                'row_count': len(parsed),
                'category': cat,
                'blocks_live_reply': bool(rid in enabled_rooms and cat == 'active_blocking_live'),
                'live_isolated': True,
                'sample_preview': sample_preview,
                'note_zh': note,
            })

    gap_items = []
    _TRANSIENT_REASONS = {'non_chat_page', 'window_minimized', 'dingtalk_hidden', 'window_occluded', 'dingtalk_not_running'}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_gaps'").fetchone():
        for gid, rid, state, reason, started_at in db.execute(
            "SELECT id, room, state, coalesce(reason,''), started_at FROM sync_gaps WHERE state!='resolved' ORDER BY id"
        ).fetchall():
            rtitle = room_titles.get(int(rid), f'会话#{rid}') if rid is not None else '未知会话'
            if reason in _TRANSIENT_REASONS:
                cat, note = 'transient_window_state', '历史窗口不可读/非聊天页留下的缺口记录，不代表当前新消息缺失'
            elif 'pending' in reason:
                cat, note = 'historical_pending_remain', '因历史待定位碎片保留而保持 needs_recheck，与新消息实时判断隔离'
            else:
                cat, note = 'historical_unverified_overlap', '早期历史页无锚点重叠记录，保留历史审计，不影响当前已核验会话'
            gap_items.append({
                'gap_id': int(gid),
                'room_id': int(rid) if rid is not None else None,
                'room_title': rtitle,
                'state': state,
                'reason': reason,
                'started_at': started_at,
                'category': cat,
                'blocks_live_reply': bool(rid in enabled_rooms and cat == 'active_blocking_live'),
                'live_isolated': True,
                'note_zh': note,
            })

    batch_items = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='session_sync_batches'").fetchone():
        for bid, rid, rtitle_b, bstate, istat, exp_c, ver_c, grsn in db.execute(
            """SELECT id, room_id, coalesce(title,''), coalesce(batch_state,''), coalesce(integrity_status,''),
                      coalesce(expected_incoming_count,0), coalesce(verified_incoming_count,0), coalesce(gap_reason,'')
               FROM session_sync_batches
               WHERE superseded_by_batch_id IS NULL AND coalesce(history_isolated,0)=0
                 AND (coalesce(integrity_status,'waiting_evidence')!='complete_verified'
                      OR batch_state IN ('open','syncing','partial_gap','identity_unconfirmed','failed'))
               ORDER BY id"""
        ).fetchall():
            t = rtitle_b or (room_titles.get(int(rid), '') if rid is not None else '')
            if rid is None or t in ('新的好友', '钉钉通知', '系统消息') or '我（' in t or '我(' in t:
                cat, note = 'self_chat_or_system_room', '系统/自聊会话且无新增对方消息，保留原始批次审计且不阻塞正常联系人'
            elif exp_c == 0 and ver_c == 0:
                cat, note = 'zero_incoming_historical_batch', '无新增对方来信的历史等待批次，不阻塞其他联系人'
            else:
                cat, note = 'active_incomplete_batch', '仍有未补齐来信的同步批次，需等待打开或空闲补录核实'
            batch_items.append({
                'batch_id': int(bid),
                'room_id': int(rid) if rid is not None else None,
                'room_title': t,
                'batch_state': bstate,
                'integrity_status': istat,
                'expected_incoming_count': int(exp_c),
                'verified_incoming_count': int(ver_c),
                'gap_reason': grsn,
                'category': cat,
                'blocks_live_reply': bool(rid in enabled_rooms and cat == 'active_incomplete_batch'),
                'live_isolated': (cat != 'active_incomplete_batch'),
                'note_zh': note,
            })

    return {
        'ok': True,
        'pending_total': len(pending_items),
        'open_gaps_total': len(gap_items),
        'incomplete_batches_total': len(batch_items),
        'blocking_enabled_rooms': sorted({
            x['room_id'] for x in (pending_items + gap_items + batch_items)
            if x.get('blocks_live_reply') and x.get('room_id') is not None
        }),
        'pending_items': pending_items,
        'gap_items': gap_items,
        'incomplete_batches': batch_items,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default=os.environ.get('XINJIAN_CONTACTS_DB') or None)
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('status')
    sub.add_parser('get-config')
    sub.add_parser('migrate-batches')
    sub.add_parser('audit-consistency')
    sub.add_parser('diagnostic-report')
    p_set = sub.add_parser('set-config')
    p_set.add_argument('--mode', choices=SYNC_MODES, default=None)
    p_set.add_argument('--ack-read-warning', action='store_true')
    p_set.add_argument('--idle-sec', type=float, default=None)
    p_pause = sub.add_parser('pause')
    p_pause.add_argument('--reason', default='用户一键暂停自动操作')
    sub.add_parser('resume')

    args = ap.parse_args()
    ro = (args.cmd in ('status', 'get-config', 'audit-consistency', 'diagnostic-report'))
    import config as _cfg
    con = _cfg.open_unified_db(args.db or str(config.db_path()), readonly=ro, timeout=5.0)
    if not ro:
        ensure_tables(con)
    try:
        if args.cmd == 'status':
            print(json.dumps(build_sync_dashboard(con), ensure_ascii=False))
        elif args.cmd == 'get-config':
            print(json.dumps({'ok': True, 'config': get_sync_config(con)}, ensure_ascii=False))
        elif args.cmd == 'migrate-batches':
            print(json.dumps({'ok': True, 'migration': migrate_historical_batches(con)}, ensure_ascii=False))
        elif args.cmd == 'audit-consistency':
            print(json.dumps(audit_sync_consistency(con), ensure_ascii=False))
        elif args.cmd == 'diagnostic-report':
            print(json.dumps(export_diagnostic_report(con), ensure_ascii=False, indent=2))
        elif args.cmd == 'set-config':
            patch = {}
            if args.mode is not None:
                patch['mode'] = args.mode
            if args.ack_read_warning:
                patch['read_state_warning_acked'] = True
            if args.idle_sec is not None:
                patch['idle_threshold_sec'] = max(5.0, float(args.idle_sec))
            cfg = save_sync_config(con, patch)
            print(json.dumps({'ok': True, 'config': cfg}, ensure_ascii=False))
        elif args.cmd == 'pause':
            cfg = set_global_pause(con, True, reason=args.reason)
            print(json.dumps({'ok': True, 'config': cfg}, ensure_ascii=False))
        elif args.cmd == 'resume':
            cfg = set_global_pause(con, False, reason='')
            print(json.dumps({'ok': True, 'config': cfg}, ensure_ascii=False))
    except Exception as e:
        print(json.dumps({'ok': False, 'error': str(e)}, ensure_ascii=False))
        sys.exit(1)
    finally:
        con.close()


if __name__ == '__main__':
    main()
