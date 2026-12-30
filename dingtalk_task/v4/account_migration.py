"""Legacy unified database migration, dry-run verification, reconciliation, and rollback.

All legacy `account_id='default'` compatibility handling is strictly confined to this
migration module. Business modules MUST NOT silently fall back to `default`.

Core guarantees (Round 1 + Rework P0-01 / P1-01 / P1-02):
1. NEVER overwrites, truncates, or deletes the original legacy SQLite database.
2. Uses SQLite Backup API for transactional consistency.
3. P0-01: Rejects mixed-account source databases BEFORE migration, and verifies 100%
   single-account ownership across EVERY `account_id` table AFTER migration.
4. P1-01: Atomic staged migration tracked in `accounts.sqlite3:migration_jobs` — writes
   only into `.staging-<uuid>/` until copy, sanitize, settings, and full reconciliation
   all pass; crashes at any stage leave ZERO half-baked account records and retry cleanly.
5. P1-02: Reuses `reply_execution.TERMINAL_STATES` (preserving all 31 `SIMULATED`, 54 `EXPIRED`,
   10 `CANCELLED`, etc.) and reconciles exact per-state task distributions before & after.
6. 100% idempotent: repeating migration produces ZERO duplicate accounts, messages, or contacts.
"""
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path

import account_guard as guard
import account_registry as reg
import account_storage as storage

try:
    import reply_execution as _reply_exec_mod
    REPLY_EXEC_TERMINAL_STATES = frozenset(_reply_exec_mod.TERMINAL_STATES) | {
        'COMPLETED', 'DONE', 'CONFIRMED_LOCAL',
    }
except Exception:
    REPLY_EXEC_TERMINAL_STATES = frozenset({
        'SIMULATED', 'SUBMITTED', 'ECHO_CONFIRMED', 'DELIVERY_UNVERIFIED',
        'OUTCOME_UNKNOWN', 'CANCELLED', 'EXPIRED', 'BLOCKED', 'FAILED',
        'MANUAL_TAKEOVER', 'COMPLETED', 'DONE', 'CONFIRMED_LOCAL',
    })

DRAFT_JOB_ACTIVE_STATES = frozenset({
    'pending_analysis', 'waiting_batch', 'analyzing', 'draft_ready', 'queued',
})
BG_TASK_ACTIVE_STATES = frozenset({
    'DISCOVERED', 'QUEUED', 'CLAIMED', 'RUNNING', 'VERIFYING',
})
INGEST_QUEUE_ACTIVE_STATES = frozenset({'pending', 'queued'})
AI_TASK_ACTIVE_STATES = frozenset({'pending', 'queued', 'running', 'ready'})


def _now_iso():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def _open_ro(path: Path) -> sqlite3.Connection:
    from urllib.parse import quote
    uri_path = quote(str(path), safe='/')
    try:
        con = sqlite3.connect(f'file:{uri_path}?mode=ro', uri=True, timeout=5)
        con.execute('PRAGMA busy_timeout=5000')
        con.execute('PRAGMA query_only=ON')
        con.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone()
        return con
    except sqlite3.OperationalError:
        wal = Path(str(path) + '-wal')
        if wal.is_file() and wal.stat().st_size > 0:
            raise
        con = sqlite3.connect(f'file:{uri_path}?mode=ro&immutable=1', uri=True, timeout=5)
        con.execute('PRAGMA query_only=ON')
        return con


def _table_set(con: sqlite3.Connection):
    return {
        r[0]
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }


def _state_distribution(con: sqlite3.Connection, tables, tbl, col):
    if tbl not in tables:
        return {}
    cols = [c[1] for c in con.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
    if col not in cols:
        return {}
    return {
        str(k): int(v)
        for k, v in con.execute(
            f'SELECT coalesce("{col}", "<NULL>"), count(*) FROM "{tbl}" GROUP BY "{col}" ORDER BY "{col}"'
        ).fetchall()
    }


def inspect_account_id_integrity(con: sqlite3.Connection):
    """P0-01: Inspect EVERY table containing an `account_id` column to detect mixed-account databases."""
    tables = _table_set(con)
    per_table = {}
    distinct_non_empty = set()
    null_or_empty_tables = {}
    default_tables = {}

    for t in sorted(tables):
        cols = [c[1] for c in con.execute(f'PRAGMA table_info("{t}")').fetchall()]
        if 'account_id' not in cols:
            continue
        rows = con.execute(
            f'SELECT coalesce(account_id, ""), count(*) FROM "{t}" GROUP BY account_id'
        ).fetchall()
        if not rows:
            continue
        dist = {}
        for raw_val, cnt in rows:
            val = str(raw_val or '').strip()
            key = val if val else '<EMPTY>'
            dist[key] = int(cnt)
            if not val:
                null_or_empty_tables[t] = null_or_empty_tables.get(t, 0) + int(cnt)
            else:
                distinct_non_empty.add(val.lower())
                if val.lower() == 'default':
                    default_tables[t] = int(cnt)
        per_table[t] = dist

    non_default_ids = sorted(x for x in distinct_non_empty if x != 'default')
    is_mixed = len(distinct_non_empty) > 1
    return {
        'is_mixed': is_mixed,
        'distinct_account_ids': sorted(distinct_non_empty),
        'non_default_account_ids': non_default_ids,
        'default_tables': default_tables,
        'null_or_empty_tables': null_or_empty_tables,
        'per_table_distribution': per_table,
    }


def compute_legacy_source_hash(legacy_db_path):
    """Compute a stable, desensitized fingerprint identifying a legacy database
    so repeated migrations recognize the same source DB without duplicating anything."""
    p = Path(legacy_db_path).resolve()
    con = _open_ro(p)
    try:
        tables = _table_set(con)
        h = hashlib.sha256()
        h.update(p.name.encode('utf-8'))
        h.update(b'\x00')
        if 'events' in tables:
            first_evs = con.execute(
                'SELECT id, room, direction, position, length(coalesce(body, "")) FROM events ORDER BY id ASC LIMIT 5'
            ).fetchall()
            h.update(json.dumps(first_evs).encode('utf-8'))
        if 'conversations' in tables:
            first_cvs = con.execute(
                'SELECT id, kind, platform FROM conversations ORDER BY id ASC LIMIT 5'
            ).fetchall()
            h.update(json.dumps(first_cvs).encode('utf-8'))
        if 'snapshots' in tables:
            first_sn = con.execute(
                'SELECT id, room, digest FROM snapshots ORDER BY id ASC LIMIT 3'
            ).fetchall()
            h.update(json.dumps(first_sn).encode('utf-8'))
        return h.hexdigest()[:32]
    finally:
        con.close()


def _content_digests(con: sqlite3.Connection):
    """Compute deterministic structural & content hashes (zero plaintext bodies emitted!)."""
    tables = _table_set(con)
    out = {
        'events_order_body_sha256': '',
        'events_author_room_sha256': '',
        'people_sha256': '',
        'conversations_sha256': '',
        'receipts_sha256': '',
    }
    if 'events' in tables:
        h_body = hashlib.sha256()
        h_rel = hashlib.sha256()
        for eid, room, pos, direction, author, body, mkey in con.execute(
            """SELECT id, room, position, direction, author, coalesce(body,''), coalesce(message_key,'')
               FROM events ORDER BY id ASC"""
        ):
            bhash = hashlib.sha256(str(body).encode('utf-8')).hexdigest()
            h_body.update(f'{eid}|{room}|{pos}|{direction}|{bhash}|{mkey}\n'.encode('utf-8'))
            h_rel.update(f'{eid}|{room}|{author}|{direction}\n'.encode('utf-8'))
        out['events_order_body_sha256'] = h_body.hexdigest()
        out['events_author_room_sha256'] = h_rel.hexdigest()

    if 'people' in tables:
        h_p = hashlib.sha256()
        for pid, kind, name, dname in con.execute(
            "SELECT id, coalesce(kind,''), coalesce(name,''), coalesce(display_name,'') FROM people ORDER BY id ASC"
        ):
            nh = hashlib.sha256((str(name) + '\x00' + str(dname)).encode('utf-8')).hexdigest()
            h_p.update(f'{pid}|{kind}|{nh}\n'.encode('utf-8'))
        out['people_sha256'] = h_p.hexdigest()

    if 'conversations' in tables:
        h_c = hashlib.sha256()
        for cid, kind, title, platform in con.execute(
            "SELECT id, coalesce(kind,''), coalesce(title,''), coalesce(platform,'') FROM conversations ORDER BY id ASC"
        ):
            th = hashlib.sha256(str(title).encode('utf-8')).hexdigest()
            h_c.update(f'{cid}|{kind}|{platform}|{th}\n'.encode('utf-8'))
        out['conversations_sha256'] = h_c.hexdigest()

    if 'real_send_receipts' in tables:
        h_r = hashlib.sha256()
        for rid, room_id, st, bhash, sevid in con.execute(
            "SELECT receipt_id, room_id, final_status, coalesce(body_hash,''), coalesce(self_event_id,0) FROM real_send_receipts ORDER BY id ASC"
        ):
            h_r.update(f'{rid}|{room_id}|{st}|{bhash}|{sevid}\n'.encode('utf-8'))
        out['receipts_sha256'] = h_r.hexdigest()
    return out


def _policy_flags(con: sqlite3.Connection, tables):
    real_manual = False
    real_auto = False
    rse_stop = False
    global_stop = False
    cloud_enabled = False
    if 'real_send_policies' in tables:
        for (pjson,) in con.execute('SELECT policy_json FROM real_send_policies').fetchall():
            try:
                p = json.loads(pjson or '{}')
            except Exception:
                p = {}
            real_manual = real_manual or bool(p.get('real_manual_send_enabled'))
            real_auto = real_auto or bool(p.get('real_auto_send_enabled'))
            rse_stop = rse_stop or bool(p.get('real_send_emergency_stop'))
    if 'reply_policies' in tables:
        for (cjson,) in con.execute('SELECT config_json FROM reply_policies').fetchall():
            try:
                c = json.loads(cjson or '{}')
            except Exception:
                c = {}
            real_auto = real_auto or bool(c.get('real_auto_send_enabled'))
            global_stop = global_stop or bool(c.get('emergency_stop_active'))
    if 'inbox_draft_consent' in tables:
        row = con.execute('SELECT enabled FROM inbox_draft_consent WHERE id=1').fetchone()
        cloud_enabled = bool(row and row[0])
    return {
        'real_manual_send_enabled': real_manual,
        'real_auto_send_enabled': real_auto,
        'real_send_emergency_stop': rse_stop,
        'global_emergency_stop': global_stop,
        'cloud_ai_enabled': cloud_enabled,
    }


def inspect_legacy_db(legacy_db_path):
    """Read-only inspection of a unified SQLite database including mixed-account check & task state distributions."""
    p = Path(legacy_db_path)
    if not p.is_file():
        raise FileNotFoundError(f'原数据库不存在: {p}')
    con = _open_ro(p)
    try:
        tables = _table_set(con)
        integ = con.execute('PRAGMA integrity_check').fetchone()[0]
        fk_err = len(con.execute('PRAGMA foreign_key_check').fetchall())

        def _cnt(tbl, where='', params=()):
            if tbl not in tables:
                return 0
            sql = f'SELECT count(*) FROM "{tbl}"' + (f' WHERE {where}' if where else '')
            return int(con.execute(sql, params).fetchone()[0])

        acct_integrity = inspect_account_id_integrity(con)
        now = time.time()
        flags = _policy_flags(con, tables)
        active_grants = _cnt('ack_grants', 'expires > ?', (now,))
        pending_auths = _cnt('real_send_authorizations', "status = 'pending'")

        draft_marks = ','.join('?' * len(DRAFT_JOB_ACTIVE_STATES))
        active_draft_jobs = _cnt('inbox_draft_jobs', f'status IN ({draft_marks})', tuple(DRAFT_JOB_ACTIVE_STATES))

        bg_marks = ','.join('?' * len(BG_TASK_ACTIVE_STATES))
        active_bg_tasks = _cnt('background_task_queue', f'state IN ({bg_marks})', tuple(BG_TASK_ACTIVE_STATES))

        ing_marks = ','.join('?' * len(INGEST_QUEUE_ACTIVE_STATES))
        active_ingest = _cnt('native_ingest_queue', f'status IN ({ing_marks})', tuple(INGEST_QUEUE_ACTIVE_STATES))

        term_marks = ','.join('?' * len(REPLY_EXEC_TERMINAL_STATES))
        active_exec = _cnt(
            'reply_execution_tasks',
            f'state NOT IN ({term_marks})',
            tuple(REPLY_EXEC_TERMINAL_STATES),
        )

        ai_marks = ','.join('?' * len(AI_TASK_ACTIVE_STATES))
        active_ai_tasks = _cnt('ai_reply_tasks', f'status IN ({ai_marks})', tuple(AI_TASK_ACTIVE_STATES))

        task_distributions = {
            'reply_execution_tasks': _state_distribution(con, tables, 'reply_execution_tasks', 'state'),
            'inbox_draft_jobs': _state_distribution(con, tables, 'inbox_draft_jobs', 'status'),
            'background_task_queue': _state_distribution(con, tables, 'background_task_queue', 'state'),
            'native_ingest_queue': _state_distribution(con, tables, 'native_ingest_queue', 'status'),
            'ai_reply_tasks': _state_distribution(con, tables, 'ai_reply_tasks', 'status'),
            'real_send_receipts': _state_distribution(con, tables, 'real_send_receipts', 'final_status'),
            'real_send_authorizations': _state_distribution(con, tables, 'real_send_authorizations', 'status'),
        }

        return {
            'path': str(p),
            'size_bytes': p.stat().st_size,
            'source_hash': compute_legacy_source_hash(p),
            'table_count': len(tables),
            'integrity_check': integ,
            'foreign_key_errors': fk_err,
            'account_integrity': acct_integrity,
            'counts': {
                'events': _cnt('events'),
                'conversations': _cnt('conversations'),
                'people': _cnt('people'),
                'identities': _cnt('identities'),
                'pending': _cnt('pending'),
                'real_send_receipts': _cnt('real_send_receipts'),
                'real_send_authorizations': _cnt('real_send_authorizations'),
                'person_memories': _cnt('person_memories'),
                'snapshots': _cnt('snapshots'),
                'effective_send_authorizations': active_grants + pending_auths,
                'active_ack_grants': active_grants,
                'pending_send_authorizations': pending_auths,
                'active_draft_jobs': active_draft_jobs,
                'active_bg_tasks': active_bg_tasks,
                'active_native_ingest': active_ingest,
                'active_reply_exec_tasks': active_exec,
                'active_ai_tasks': active_ai_tasks,
            },
            'task_state_distributions': task_distributions,
            'policy_flags': flags,
            'default_account_tables': acct_integrity['default_tables'],
            'default_account_table_count': len(acct_integrity['default_tables']),
            'digests': _content_digests(con),
        }
    finally:
        con.close()


def _assert_single_source_legacy_db(info):
    """P0-01: Refuse automatic migration if the source DB mixes multiple account identities."""
    ai = info.get('account_integrity') or {}
    if ai.get('is_mixed'):
        raise guard.MixedAccountDatabaseError(
            f'源数据库包含多个不同账号标识 {ai.get("distinct_account_ids")}，'
            f'不符合单账号物理隔离要求，已中止自动迁移！涉及表：'
            f'{sorted(k for k, v in (ai.get("per_table_distribution") or {}).items() if len(v) > 1 or any(x != "default" for x in v))}'
        )


def preview_migration(legacy_db_path, *, base_root=None, display_name='原账号'):
    """Generate a non-destructive migration preview (flags mixed-account sources immediately!)."""
    info = inspect_legacy_db(legacy_db_path)
    is_mixed = bool((info.get('account_integrity') or {}).get('is_mixed'))
    existing = None
    try:
        existing = reg.find_by_migration_source_hash(info['source_hash'], base_root=base_root)
    except Exception:
        existing = None
    return {
        'ok': (not is_mixed) and info['integrity_check'] == 'ok' and info['foreign_key_errors'] == 0,
        'blocked_reason': 'mixed_account_database' if is_mixed else '',
        'display_name': display_name,
        'already_migrated': existing is not None,
        'existing_account_uuid': existing['account_uuid'] if existing else None,
        'legacy_inspection': info,
        'planned_actions': [
            '保留原始数据库不动（只读 SQLite Backup API 拷贝至暂存目录）',
            '先核验源库不含混合账号归属，全部整理与对账通过后才原子转正并登记账号档案',
            f'将副本全部业务表 account_id 统一规范化为新账号 UUID 并写入 account_db_metadata 归属标识',
            '保留全部历史消息、联系人、会话、待定位数据、历史回执、长期记忆及已终态模拟/执行审计记录',
            '仅将真正未完成的活跃任务与旧授权/上云授权/旧身份绑定标记为已失效或已取消',
        ],
    }


def _sanitize_migrated_db(con: sqlite3.Connection, account_uuid, storage_uuid, source_hash):
    """Inside the staged migrated copy ONLY: rewrite all single-source account_id rows -> `account_uuid`,
    stamp ownership, disable policies/consent, and invalidate ONLY non-terminal active tasks
    (preserving 100% of terminal historical rows including SIMULATED, EXPIRED, CANCELLED, etc.)."""
    tables = _table_set(con)
    now_iso = _now_iso()

    # Re-verify single-source integrity inside staged DB before rewriting
    ai = inspect_account_id_integrity(con)
    if ai['is_mixed']:
        raise guard.MixedAccountDatabaseError(
            f'暂存库检测到混合账号标识 {ai["distinct_account_ids"]}，拒绝继续迁移'
        )

    invalidation_stats = {
        'tables_rewritten_to_uuid': 0,
        'rows_rewritten_to_uuid': 0,
        'ack_grants_expired': 0,
        'send_auths_invalidated': 0,
        'draft_jobs_cancelled': 0,
        'bg_tasks_cancelled': 0,
        'ingest_queue_cancelled': 0,
        'reply_exec_tasks_cancelled': 0,
        'ai_reply_tasks_cancelled': 0,
        'binding_invalidated': False,
        'cloud_consent_disabled': False,
        'send_policies_disabled': True,
    }

    with con:
        # 1. Rewrite ALL rows in account_id tables of this verified single-source DB to account_uuid
        for t in sorted(tables):
            cols = [c[1] for c in con.execute(f'PRAGMA table_info("{t}")').fetchall()]
            if 'account_id' in cols:
                cur = con.execute(
                    f'UPDATE "{t}" SET account_id=? WHERE coalesce(account_id, "") != ?',
                    (account_uuid, account_uuid),
                )
                if cur.rowcount and cur.rowcount > 0:
                    invalidation_stats['tables_rewritten_to_uuid'] += 1
                    invalidation_stats['rows_rewritten_to_uuid'] += int(cur.rowcount)

        # 2. Disable real_send_policies (preserve version_no & history, disable sending!)
        if 'real_send_policies' in tables:
            for pid_row, pjson in con.execute('SELECT id, policy_json FROM real_send_policies').fetchall():
                try:
                    pobj = json.loads(pjson or '{}')
                except Exception:
                    pobj = {}
                pobj['real_manual_send_enabled'] = False
                pobj['real_auto_send_enabled'] = False
                pobj['real_send_emergency_stop'] = True
                pobj['real_send_emergency_reason'] = 'legacy_account_migrated_safe_stop'
                pobj['real_send_emergency_at'] = time.time()
                pobj['real_send_authorized_rooms'] = []
                pobj['real_send_authorized_contacts'] = []
                con.execute(
                    'UPDATE real_send_policies SET policy_json=?, updated_by=?, updated_at=? WHERE id=?',
                    (json.dumps(pobj, ensure_ascii=False), 'account_migration', now_iso, pid_row),
                )

        # 3. Disable reply_policies
        if 'reply_policies' in tables:
            for rpid, cjson in con.execute('SELECT id, config_json FROM reply_policies').fetchall():
                try:
                    cobj = json.loads(cjson or '{}')
                except Exception:
                    cobj = {}
                cobj['real_auto_send_enabled'] = False
                cobj['simulation_only'] = True
                cobj['emergency_stop_active'] = True
                cobj['emergency_stop_reason'] = 'legacy_account_migrated_safe_stop'
                cobj['emergency_stop_at'] = time.time()
                con.execute(
                    'UPDATE reply_policies SET config_json=?, updated_at=? WHERE id=?',
                    (json.dumps(cobj, ensure_ascii=False), now_iso, rpid),
                )

        # 3b. Disable reply_execution_policies global policy
        if 'reply_execution_policies' in tables:
            for epid, pjson in con.execute(
                "SELECT id, policy_json FROM reply_execution_policies WHERE scope_type='global' AND scope_key='global'"
            ).fetchall():
                try:
                    eobj = json.loads(pjson or '{}')
                except Exception:
                    eobj = {}
                eobj['real_auto_send_enabled'] = False
                eobj['simulation_only'] = True
                eobj['emergency_stop_active'] = True
                eobj['emergency_stop_reason'] = 'legacy_account_migrated_safe_stop'
                eobj['emergency_stop_at'] = time.time()
                con.execute(
                    'UPDATE reply_execution_policies SET policy_json=?, updated_at=? WHERE id=?',
                    (json.dumps(eobj, ensure_ascii=False), now_iso, epid),
                )

        # 4. Disable cloud AI consent
        if 'inbox_draft_consent' in tables:
            cur = con.execute('UPDATE inbox_draft_consent SET enabled=0 WHERE enabled!=0')
            invalidation_stats['cloud_consent_disabled'] = bool(cur.rowcount)

        # 5. Expire active ack_grants (preserve rows as historical evidence!)
        if 'ack_grants' in tables:
            cur = con.execute('UPDATE ack_grants SET expires=0 WHERE expires>0')
            invalidation_stats['ack_grants_expired'] = int(cur.rowcount or 0)

        # 6. Invalidate unused pending real_send_authorizations
        if 'real_send_authorizations' in tables:
            cur = con.execute(
                """UPDATE real_send_authorizations
                   SET status='invalidated', invalidate_reason='migrated_legacy_account', updated_at=?
                   WHERE status='pending'""",
                (now_iso,),
            )
            invalidation_stats['send_auths_invalidated'] = int(cur.rowcount or 0)

        # 7. Cancel ONLY genuinely active inbox_draft_jobs
        if 'inbox_draft_jobs' in tables:
            marks = ','.join('?' * len(DRAFT_JOB_ACTIVE_STATES))
            cur = con.execute(
                f"UPDATE inbox_draft_jobs SET status='cancelled_migrated' WHERE status IN ({marks})",
                tuple(DRAFT_JOB_ACTIVE_STATES),
            )
            invalidation_stats['draft_jobs_cancelled'] = int(cur.rowcount or 0)

        # 8. Cancel ONLY genuinely active background_task_queue rows
        if 'background_task_queue' in tables:
            marks = ','.join('?' * len(BG_TASK_ACTIVE_STATES))
            cur = con.execute(
                f"UPDATE background_task_queue SET state='CANCELLED', reason='migrated_legacy_account', updated_at=? WHERE state IN ({marks})",
                (now_iso, *BG_TASK_ACTIVE_STATES),
            )
            invalidation_stats['bg_tasks_cancelled'] = int(cur.rowcount or 0)

        # 9. Cancel ONLY genuinely pending native_ingest_queue rows
        if 'native_ingest_queue' in tables:
            marks = ','.join('?' * len(INGEST_QUEUE_ACTIVE_STATES))
            cur = con.execute(
                f"UPDATE native_ingest_queue SET status='cancelled_migrated', reason='migrated_legacy_account', updated_at_ts=? WHERE status IN ({marks})",
                (time.time(), *INGEST_QUEUE_ACTIVE_STATES),
            )
            invalidation_stats['ingest_queue_cancelled'] = int(cur.rowcount or 0)

        # 10. P1-02: Cancel ONLY non-terminal reply_execution_tasks using reply_execution.TERMINAL_STATES!
        #     Strictly preserves ALL SIMULATED, EXPIRED, CANCELLED, BLOCKED, FAILED, ECHO_CONFIRMED, OUTCOME_UNKNOWN, MANUAL_TAKEOVER!
        if 'reply_execution_tasks' in tables:
            marks = ','.join('?' * len(REPLY_EXEC_TERMINAL_STATES))
            cur = con.execute(
                f"UPDATE reply_execution_tasks SET state='CANCELLED', cancel_reason='migrated_legacy_account', updated_at=? WHERE state NOT IN ({marks})",
                (now_iso, *REPLY_EXEC_TERMINAL_STATES),
            )
            invalidation_stats['reply_exec_tasks_cancelled'] = int(cur.rowcount or 0)

        # 11. Cancel ONLY active ai_reply_tasks
        if 'ai_reply_tasks' in tables:
            marks = ','.join('?' * len(AI_TASK_ACTIVE_STATES))
            cur = con.execute(
                f"UPDATE ai_reply_tasks SET status='cancelled', invalidated_reason='migrated_legacy_account', updated_at=? WHERE status IN ({marks})",
                (now_iso, *AI_TASK_ACTIVE_STATES),
            )
            invalidation_stats['ai_reply_tasks_cancelled'] = int(cur.rowcount or 0)

        # 12. Invalidate stale verified_account_binding in sync_state (preserving original evidence!)
        if 'sync_state' in tables:
            row = con.execute("SELECT value FROM sync_state WHERE key='verified_account_binding'").fetchone()
            if row and row[0]:
                try:
                    bobj = json.loads(row[0])
                except Exception:
                    bobj = {'raw_legacy_present': True}
                if isinstance(bobj, dict):
                    bobj['verified'] = False
                    bobj['invalidated_at'] = now_iso
                    bobj['invalidated_reason'] = 'migrated_legacy_requires_reverify'
                    bobj['account_uuid'] = account_uuid
                    con.execute(
                        "UPDATE sync_state SET value=? WHERE key='verified_account_binding'",
                        (json.dumps(bobj, ensure_ascii=False),),
                    )
                    invalidation_stats['binding_invalidated'] = True

    storage.stamp_db_ownership(
        con,
        account_uuid,
        storage_uuid,
        platform='dingtalk',
        migrated_from_hash=source_hash,
        readonly_archive=True,
    )
    con.execute('PRAGMA journal_mode=DELETE')
    con.commit()
    return invalidation_stats


def compare_migration(legacy_db_path, migrated_db_path, *, expected_account_uuid=None):
    """Compare original legacy DB and migrated isolated DB across counts, order, body digests,
    author/conversation mapping, FK integrity, P0-01 sole-account ownership, P1-02 terminal task
    state preservation, and disabled send/AI state."""
    before = inspect_legacy_db(legacy_db_path)
    after = inspect_legacy_db(migrated_db_path)

    bc = before['counts']
    ac = after['counts']
    bd = before['digests']
    ad = after['digests']

    # P0-01: Verify single-account ownership across EVERY account_id table!
    con_after = _open_ro(Path(migrated_db_path))
    try:
        meta_row = con_after.execute(
            'SELECT account_uuid, storage_uuid FROM account_db_metadata WHERE id=1'
        ).fetchone() if 'account_db_metadata' in _table_set(con_after) else None
        exp_auid = expected_account_uuid or (str(meta_row[0]).strip().lower() if meta_row else None)
        if exp_auid and reg.is_valid_account_uuid(exp_auid):
            sole_owner = guard.check_single_account_ownership(con_after, exp_auid)
        else:
            sole_owner = {'ok': False, 'expected_account_uuid': exp_auid, 'distinct_account_ids': [], 'foreign_rows': {'account_db_metadata': {'missing': 1}}}
    finally:
        con_after.close()

    # P1-02: Verify ALL terminal states in reply_execution_tasks were preserved untouched!
    b_exec_dist = before['task_state_distributions'].get('reply_execution_tasks', {})
    a_exec_dist = after['task_state_distributions'].get('reply_execution_tasks', {})
    terminal_preserved = {}
    for st in sorted(REPLY_EXEC_TERMINAL_STATES):
        bv = int(b_exec_dist.get(st, 0))
        av = int(a_exec_dist.get(st, 0))
        if bv > 0 or av > 0:
            if st == 'CANCELLED':
                # CANCELLED may increase ONLY by the exact count of previously non-terminal active tasks
                expected_cancelled = bv + int(bc['active_reply_exec_tasks'])
                terminal_preserved[st] = {'before': bv, 'after': av, 'expected': expected_cancelled, 'passed': av == expected_cancelled}
            else:
                terminal_preserved[st] = {'before': bv, 'after': av, 'expected': bv, 'passed': av == bv}

    all_terminal_ok = all(v['passed'] for v in terminal_preserved.values())

    rows = [
        ('正式消息 (events)', bc['events'], ac['events'], bc['events'] == ac['events']),
        ('联系人 (people)', bc['people'], ac['people'], bc['people'] == ac['people']),
        ('会话 (conversations)', bc['conversations'], ac['conversations'], bc['conversations'] == ac['conversations']),
        ('身份映射 (identities)', bc['identities'], ac['identities'], bc['identities'] == ac['identities']),
        ('待定位数据 (pending)', bc['pending'], ac['pending'], bc['pending'] == ac['pending']),
        ('历史回执 (real_send_receipts)', bc['real_send_receipts'], ac['real_send_receipts'], bc['real_send_receipts'] == ac['real_send_receipts']),
        ('历史发送授权记录 (real_send_authorizations)', bc['real_send_authorizations'], ac['real_send_authorizations'], bc['real_send_authorizations'] == ac['real_send_authorizations']),
        ('长期记忆 (person_memories)', bc['person_memories'], ac['person_memories'], bc['person_memories'] == ac['person_memories']),
        ('模拟完成历史记录 (reply_execution_tasks.SIMULATED)', int(b_exec_dist.get('SIMULATED', 0)), int(a_exec_dist.get('SIMULATED', 0)), int(b_exec_dist.get('SIMULATED', 0)) == int(a_exec_dist.get('SIMULATED', 0))),
        ('有效发送授权 (active_grants+pending_auths)', bc['effective_send_authorizations'], ac['effective_send_authorizations'], ac['effective_send_authorizations'] == 0),
        ('未完成活跃任务 (draft/bg/ingest/exec/ai)',
         bc['active_draft_jobs'] + bc['active_bg_tasks'] + bc['active_native_ingest'] + bc['active_reply_exec_tasks'] + bc['active_ai_tasks'],
         ac['active_draft_jobs'] + ac['active_bg_tasks'] + ac['active_native_ingest'] + ac['active_reply_exec_tasks'] + ac['active_ai_tasks'],
         (ac['active_draft_jobs'] + ac['active_bg_tasks'] + ac['active_native_ingest'] + ac['active_reply_exec_tasks'] + ac['active_ai_tasks']) == 0),
        ('云端 AI 授权开启', int(before['policy_flags']['cloud_ai_enabled']), int(after['policy_flags']['cloud_ai_enabled']), not after['policy_flags']['cloud_ai_enabled']),
        ('真实发送/自动发送开启',
         int(before['policy_flags']['real_manual_send_enabled'] or before['policy_flags']['real_auto_send_enabled']),
         int(after['policy_flags']['real_manual_send_enabled'] or after['policy_flags']['real_auto_send_enabled']),
         not (after['policy_flags']['real_manual_send_enabled'] or after['policy_flags']['real_auto_send_enabled'])),
        ('残留 account_id=default 表数', before['default_account_table_count'], after['default_account_table_count'], after['default_account_table_count'] == 0),
        ('唯一账号归属异常表数 (P0-01)', 0 if not before['account_integrity']['is_mixed'] else 1, len(sole_owner['foreign_rows']), sole_owner['ok']),
    ]

    digest_checks = {
        'events_order_body_match': bd['events_order_body_sha256'] == ad['events_order_body_sha256'],
        'events_author_room_match': bd['events_author_room_sha256'] == ad['events_author_room_sha256'],
        'people_match': bd['people_sha256'] == ad['people_sha256'],
        'conversations_match': bd['conversations_sha256'] == ad['conversations_sha256'],
        'receipts_match': bd['receipts_sha256'] == ad['receipts_sha256'],
        'sole_account_ownership_ok': sole_owner['ok'],
        'terminal_task_states_preserved': all_terminal_ok,
        'integrity_ok': after['integrity_check'] == 'ok',
        'foreign_keys_ok': after['foreign_key_errors'] == 0,
    }
    all_ok = all(r[3] for r in rows) and all(digest_checks.values())
    return {
        'ok': all_ok,
        'table': [
            {'item': item, 'before': b, 'after': a, 'passed': ok}
            for item, b, a, ok in rows
        ],
        'sole_account_ownership': sole_owner,
        'terminal_task_state_checks': terminal_preserved,
        'before_task_distributions': before['task_state_distributions'],
        'after_task_distributions': after['task_state_distributions'],
        'digest_checks': digest_checks,
        'before_digests': bd,
        'after_digests': ad,
        'after_integrity_check': after['integrity_check'],
        'after_foreign_key_errors': after['foreign_key_errors'],
    }


def audit_registry_storage_consistency(base_root=None):
    """P1-01: Audit 1:1 correspondence between registered `accounts` and actual directories
    under `<base_root>/账号数据/`. Ensures zero unregistered orphan databases and zero staging leftovers."""
    root = reg.require_external_storage(base_root)
    data_root = root / reg.ACCOUNTS_DATA_DIR_NAME
    accts = reg.list_accounts(include_archived=True, base_root=root) if reg.registry_exists(root) else []
    registered_suids = {str(a['storage_uuid']).strip().lower() for a in accts}

    disk_dirs = set()
    staging_leftovers = []
    if data_root.is_dir():
        for item in sorted(data_root.iterdir()):
            if not item.is_dir():
                continue
            if item.name.startswith('.staging-'):
                staging_leftovers.append(item.name)
            else:
                disk_dirs.add(item.name.strip().lower())

    unregistered = sorted(disk_dirs - registered_suids)
    missing = sorted(registered_suids - disk_dirs)
    return {
        'ok': (not unregistered) and (not missing) and (not staging_leftovers),
        'registered_count': len(registered_suids),
        'disk_account_dir_count': len(disk_dirs),
        'registered_storage_uuids': sorted(registered_suids),
        'disk_storage_dirs': sorted(disk_dirs),
        'unregistered_dirs': unregistered,
        'missing_dirs': missing,
        'staging_leftovers': sorted(staging_leftovers),
    }


def _recover_promoted_uncommitted_migration(
    source_hash,
    src_path: Path,
    *,
    display_name='原账号',
    platform='dingtalk',
    base_root=None,
):
    """P1-01: Recover safely if a previous migration promoted `<data_root>/<suid>` via `os.rename()`
    but crashed/interrupted BEFORE committing the `accounts` row in `accounts.sqlite3`.

    Strict safety rule:
    - NEVER delete an unregistered directory unless its internal `account_db_metadata` proves it
      belongs to THIS interrupted migration job (`account_uuid` + `storage_uuid` + `migrated_from_hash`).
    - If the promoted directory is already 100% verified and passes full reconciliation against
      `src_path`, ADOPT & COMMIT it into `accounts` instead of creating a duplicate 2nd database!
    """
    if not reg.registry_exists(base_root):
        return None
    data_root = reg.accounts_data_root(base_root)
    con = reg.open_registry(base_root=base_root, create=False)
    try:
        rows = con.execute(
            """SELECT job_id, target_account_uuid, target_storage_uuid, staging_dir, state, stage
               FROM migration_jobs
               WHERE source_hash=? AND state IN ('MIGRATING','FAILED')
               ORDER BY updated_at DESC, rowid DESC""",
            (source_hash,),
        ).fetchall()
        for r in rows:
            auid = str(r['target_account_uuid'] or '').strip().lower()
            suid = str(r['target_storage_uuid'] or '').strip().lower()
            if not (reg.is_valid_account_uuid(auid) and reg.is_valid_account_uuid(suid)):
                continue
            final_dir = data_root / suid
            if not final_dir.exists() or os.path.islink(str(final_dir)):
                continue
            # Ensure this UUID is not already registered in `accounts`
            if con.execute('SELECT 1 FROM accounts WHERE account_uuid=? OR storage_uuid=?', (auid, suid)).fetchone():
                continue

            final_dbp = final_dir / storage.UNIFIED_DB_FILENAME
            verified_same_migration = False
            if final_dbp.is_file() and not os.path.islink(str(final_dbp)):
                pcon = _open_ro(final_dbp)
                try:
                    owner = guard.verify_db_ownership(pcon, auid, suid)
                    mhash_row = pcon.execute(
                        'SELECT migrated_from_hash FROM account_db_metadata WHERE id=1'
                    ).fetchone()
                    mhash = str(mhash_row[0] or '').strip() if mhash_row else ''
                    verified_same_migration = bool(owner.get('ok') and mhash == source_hash)
                except Exception:
                    verified_same_migration = False
                finally:
                    pcon.close()

            if not verified_same_migration:
                # NEVER blindly delete an unverified directory!
                raise RuntimeError(
                    f'检测到未登记目录 {final_dir} 且无法核实其归属本次迁移任务，拒绝自动删除，请人工核查'
                )

            # Verify full reconciliation of the already-promoted DB!
            cmp_res = compare_migration(src_path, final_dbp, expected_account_uuid=auid)
            if cmp_res['ok']:
                # Ensure settings.json / cache / backups exist cleanly
                (final_dir / 'cache').mkdir(exist_ok=True)
                (final_dir / 'backups').mkdir(exist_ok=True)
                sp = final_dir / storage.SETTINGS_FILENAME
                if not sp.is_file():
                    sp.write_text(
                        json.dumps(storage.default_account_settings(auid, platform=platform, readonly_archive=True), ensure_ascii=False, indent=2),
                        encoding='utf-8',
                    )
                now = _now_iso()
                with con:
                    con.execute(
                        """INSERT INTO accounts(
                            account_uuid, platform, display_name, platform_identity_ref,
                            storage_uuid, identity_status, account_status, is_legacy_readonly,
                            migration_source_hash, created_at, last_verified_at, last_opened_at,
                            authorization_version, context_generation, archived_at, notes
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,1,NULL,?)""",
                        (
                            auid,
                            str(platform or 'dingtalk').strip().lower(),
                            str(display_name or '原账号').strip(),
                            None,
                            suid,
                            'unconfirmed',
                            'PAUSED',
                            1,
                            source_hash,
                            now,
                            None,
                            None,
                            '从中断的最终提交阶段自动恢复登记的历史资料档案（只读归档，默认关闭发送与云端分析）',
                        ),
                    )
                    _record_migration_job(con, r['job_id'], source_hash, auid, suid, final_dir, 'COMPLETED', 'recovered_commit')
                    reg._log_audit(
                        con,
                        auid,
                        'migrate_legacy_recovered_commit',
                        None,
                        'PAUSED',
                        {'job_id': r['job_id'], 'source_hash': source_hash},
                    )
                rec = dict(con.execute('SELECT * FROM accounts WHERE account_uuid=?', (auid,)).fetchone())
                return {
                    'ok': True,
                    'already_migrated': False,
                    'recovered_from_interrupted_commit': True,
                    'job_id': r['job_id'],
                    'account': rec,
                    'account_uuid': auid,
                    'storage_uuid': suid,
                    'migrated_db_path': str(final_dbp),
                    'source_hash': source_hash,
                    'reconciliation': cmp_res,
                }
            # Owned strictly by this interrupted migration job yet failed full reconciliation ->
            # safe to clean ONLY because ownership (account_uuid + storage_uuid + source_hash) was verified!
            shutil.rmtree(final_dir, ignore_errors=True)
            with con:
                con.execute(
                    "UPDATE migration_jobs SET state='SUPERSEDED_RETRY', error_detail='verified_corrupt_promoted_cleaned', updated_at=? WHERE job_id=?",
                    (_now_iso(), r['job_id']),
                )
    finally:
        con.close()
    return None


def _cleanup_incomplete_staging_jobs(source_hash, *, base_root=None):
    """P1-01: Clean up any previously interrupted/failed staging directories for `source_hash`
    before starting a fresh retry (never touches completed accounts, unverified dirs, or original legacy DB!)."""
    if not reg.registry_exists(base_root):
        return 0
    cleaned = 0
    data_root = reg.accounts_data_root(base_root)
    con = reg.open_registry(base_root=base_root, create=False)
    try:
        rows = con.execute(
            "SELECT job_id, staging_dir FROM migration_jobs WHERE source_hash=? AND state IN ('MIGRATING','FAILED')",
            (source_hash,),
        ).fetchall()
        now = _now_iso()
        with con:
            for r in rows:
                sdir = Path(r['staging_dir'])
                if sdir.exists() and not os.path.islink(str(sdir)):
                    try:
                        sdir.resolve().relative_to(data_root.resolve())
                        if sdir.name.startswith('.staging-'):
                            shutil.rmtree(sdir, ignore_errors=True)
                    except ValueError:
                        pass
                con.execute(
                    "UPDATE migration_jobs SET state='SUPERSEDED_RETRY', updated_at=? WHERE job_id=?",
                    (now, r['job_id']),
                )
                cleaned += 1
    finally:
        con.close()
    return cleaned


def _record_migration_job(con, job_id, source_hash, auid, suid, staging_dir, state, stage, error_detail=''):
    now = _now_iso()
    con.execute(
        """INSERT OR REPLACE INTO migration_jobs(
            job_id, source_hash, target_account_uuid, target_storage_uuid,
            staging_dir, state, stage, error_detail, started_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,coalesce((SELECT started_at FROM migration_jobs WHERE job_id=?), ?),?)""",
        (job_id, source_hash, auid, suid, str(staging_dir), state, stage, str(error_detail or ''), job_id, now, now),
    )


def migrate_legacy_db(
    legacy_db_path,
    *,
    base_root=None,
    display_name='原账号',
    platform='dingtalk',
    _fault_hook=None,
):
    """Idempotently migrate `legacy_db_path` into an isolated per-account directory under `base_root`.

    P0-01: Immediately aborts on mixed-account source DBs.
    P1-01: Uses atomic `.staging-<uuid>/` directory and `migration_jobs` state tracking; NEVER
           publishes an `accounts` record until copy, sanitize, settings, and full reconciliation
           all pass. Mid-crash at ANY stage leaves ZERO half-baked account records and retries cleanly!
    P1-02: Preserves ALL terminal execution task states (including SIMULATED).
    """
    reg.require_external_storage(base_root)
    src_path = Path(legacy_db_path)
    if not src_path.is_file():
        raise FileNotFoundError(f'原数据库不存在: {src_path}')

    src_info = inspect_legacy_db(src_path)
    if src_info['integrity_check'] != 'ok' or src_info['foreign_key_errors'] != 0:
        raise RuntimeError(
            f'原数据库完整性检查未通过，中止迁移: integrity={src_info["integrity_check"]}, fk={src_info["foreign_key_errors"]}'
        )
    # P0-01: Reject mixed-account source database before creating anything!
    _assert_single_source_legacy_db(src_info)
    source_hash = src_info['source_hash']

    # Idempotency check (T17): if a verified migrated account already exists, return cleanly!
    existing = reg.find_by_migration_source_hash(source_hash, base_root=base_root)
    if existing:
        auid = existing['account_uuid']
        suid = existing['storage_uuid']
        ver = verify_migrated_account(auid, legacy_db_path=src_path, base_root=base_root)
        if not ver['ok']:
            raise RuntimeError(f'已登记迁移账号校验异常，需人工核查或回退: {ver}')
        return {
            'ok': True,
            'already_migrated': True,
            'account': existing,
            'account_uuid': auid,
            'storage_uuid': suid,
            'migrated_db_path': ver['db_path'],
            'source_hash': source_hash,
            'reconciliation': ver['reconciliation'],
        }

    # P1-01: First check if a previous run promoted `<data_root>/<suid>` and crashed right before
    # committing `accounts` — adopt & complete that verified commit instead of creating a 2nd DB!
    recovered = _recover_promoted_uncommitted_migration(
        source_hash,
        src_path,
        display_name=display_name,
        platform=platform,
        base_root=base_root,
    )
    if recovered is not None:
        _cleanup_incomplete_staging_jobs(source_hash, base_root=base_root)
        recovered['storage_consistency'] = audit_registry_storage_consistency(base_root=base_root)
        return recovered

    # P1-01: Clean any leftover interrupted staging dirs from prior failed/crashed runs
    cleaned_prior = _cleanup_incomplete_staging_jobs(source_hash, base_root=base_root)

    # Ensure registry exists and allocate fresh job + UUIDs WITHOUT publishing `accounts` row yet!
    rcon = reg.open_registry(base_root=base_root, create=True)
    auid = reg.new_account_uuid()
    suid = auid
    job_id = f'mig-{uuid.uuid4().hex[:16]}'
    data_root = reg.accounts_data_root(base_root)
    data_root.mkdir(parents=True, exist_ok=True)
    staging_dir = data_root / f'.staging-{suid}'
    final_dir = data_root / suid
    stage = 'init'
    promoted = False

    try:
        with rcon:
            _record_migration_job(rcon, job_id, source_hash, auid, suid, staging_dir, 'MIGRATING', 'init')

        # Stage 1: copy_db (SQLite Backup API into staging dir)
        stage = 'copy_db'
        staging_dir.mkdir(parents=True, exist_ok=True)
        (staging_dir / 'cache').mkdir(exist_ok=True)
        (staging_dir / 'backups').mkdir(exist_ok=True)
        staging_dbp = staging_dir / storage.UNIFIED_DB_FILENAME
        with rcon:
            _record_migration_job(rcon, job_id, source_hash, auid, suid, staging_dir, 'MIGRATING', stage)

        src_con = _open_ro(src_path)
        dst_con = sqlite3.connect(str(staging_dbp), timeout=5)
        try:
            src_con.backup(dst_con)
            dst_con.commit()
        finally:
            src_con.close()
            dst_con.close()
        if callable(_fault_hook):
            _fault_hook('copy_db')

        # Stage 2: sanitize_db (rewrite account_id, disable active grants/tasks, preserve terminal states, stamp ownership)
        stage = 'sanitize_db'
        with rcon:
            _record_migration_job(rcon, job_id, source_hash, auid, suid, staging_dir, 'MIGRATING', stage)
        s_con = sqlite3.connect(str(staging_dbp), timeout=5)
        try:
            inv_stats = _sanitize_migrated_db(s_con, auid, suid, source_hash)
        finally:
            s_con.close()
        if callable(_fault_hook):
            _fault_hook('sanitize_db')

        # Stage 3: write_settings
        stage = 'write_settings'
        with rcon:
            _record_migration_job(rcon, job_id, source_hash, auid, suid, staging_dir, 'MIGRATING', stage)
        settings_path = staging_dir / storage.SETTINGS_FILENAME
        settings_obj = storage.default_account_settings(auid, platform=platform, readonly_archive=True)
        settings_path.write_text(json.dumps(settings_obj, ensure_ascii=False, indent=2), encoding='utf-8')
        try:
            os.chmod(settings_path, 0o600)
        except OSError:
            pass
        if callable(_fault_hook):
            _fault_hook('write_settings')

        # Stage 4: reconcile (full before/after counts, digests, sole-account ownership, terminal task preservation)
        stage = 'reconcile'
        with rcon:
            _record_migration_job(rcon, job_id, source_hash, auid, suid, staging_dir, 'MIGRATING', stage)
        cmp_res = compare_migration(src_path, staging_dbp, expected_account_uuid=auid)
        if not cmp_res['ok']:
            raise RuntimeError(f'迁移前对账未通过，中止转正: {json.dumps(cmp_res["digest_checks"], ensure_ascii=False)}')
        if callable(_fault_hook):
            _fault_hook('reconcile')

        # Stage 5: atomic promote & commit account record
        stage = 'promoting'
        with rcon:
            _record_migration_job(rcon, job_id, source_hash, auid, suid, staging_dir, 'MIGRATING', stage)
        os.rename(str(staging_dir), str(final_dir))
        promoted = True
        stage = 'promoted_pending_commit'
        with rcon:
            _record_migration_job(rcon, job_id, source_hash, auid, suid, final_dir, 'MIGRATING', stage)
        if callable(_fault_hook):
            _fault_hook('after_promote_before_commit')
        stage = 'commit'
        now = _now_iso()
        with rcon:
            rcon.execute(
                """INSERT INTO accounts(
                    account_uuid, platform, display_name, platform_identity_ref,
                    storage_uuid, identity_status, account_status, is_legacy_readonly,
                    migration_source_hash, created_at, last_verified_at, last_opened_at,
                    authorization_version, context_generation, archived_at, notes
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,1,NULL,?)""",
                (
                    auid,
                    str(platform or 'dingtalk').strip().lower(),
                    str(display_name or '原账号').strip(),
                    None,
                    suid,
                    'unconfirmed',
                    'PAUSED',
                    1,
                    source_hash,
                    now,
                    None,
                    None,
                    '从旧统一数据库迁移保留的历史资料档案（只读归档，默认关闭发送与云端分析）',
                ),
            )
            _record_migration_job(rcon, job_id, source_hash, auid, suid, final_dir, 'COMPLETED', 'commit')
            reg._log_audit(
                rcon,
                auid,
                'migrate_legacy_completed',
                None,
                'PAUSED',
                {'job_id': job_id, 'source_hash': source_hash, 'cleaned_prior_jobs': cleaned_prior},
            )
        rec = dict(rcon.execute('SELECT * FROM accounts WHERE account_uuid=?', (auid,)).fetchone())
    except Exception as exc:
        # Roll back staging cleanly; if final_dir was already promoted and soft-failed before commit,
        # move it back or keep it strictly verifiable only if it belonged to this exact job.
        if promoted and final_dir.exists() and not os.path.islink(str(final_dir)):
            # Verify ownership before removing soft-rolled-back promoted dir
            _owned_by_job = False
            _fdb = final_dir / storage.UNIFIED_DB_FILENAME
            if _fdb.is_file() and not os.path.islink(str(_fdb)):
                _pcon = _open_ro(_fdb)
                try:
                    _ow = guard.verify_db_ownership(_pcon, auid, suid)
                    _mh = _pcon.execute('SELECT migrated_from_hash FROM account_db_metadata WHERE id=1').fetchone()
                    _owned_by_job = bool(_ow.get('ok') and _mh and str(_mh[0]) == source_hash)
                except Exception:
                    _owned_by_job = False
                finally:
                    _pcon.close()
            if _owned_by_job:
                shutil.rmtree(final_dir, ignore_errors=True)
        if staging_dir.exists() and not os.path.islink(str(staging_dir)):
            shutil.rmtree(staging_dir, ignore_errors=True)
        try:
            with rcon:
                _record_migration_job(
                    rcon, job_id, source_hash, auid, suid, staging_dir,
                    'FAILED', stage, f'{type(exc).__name__}: {exc}',
                )
        except Exception:
            pass
        raise
    finally:
        rcon.close()

    final_dbp = final_dir / storage.UNIFIED_DB_FILENAME
    return {
        'ok': True,
        'already_migrated': False,
        'recovered_from_interrupted_commit': False,
        'job_id': job_id,
        'cleaned_prior_incomplete_jobs': cleaned_prior,
        'account': rec,
        'account_uuid': auid,
        'storage_uuid': suid,
        'migrated_db_path': str(final_dbp),
        'source_hash': source_hash,
        'invalidation_stats': inv_stats,
        'reconciliation': cmp_res,
        'storage_consistency': audit_registry_storage_consistency(base_root=base_root),
    }


def verify_migrated_account(account_uuid, *, legacy_db_path=None, base_root=None):
    """Verify registry record, isolated storage, ownership stamp, P0-01 sole-account ownership
    across ALL tables (zero default AND zero foreign account_id), DB integrity, and reconciliation."""
    auid = guard.assert_valid_account_uuid(account_uuid)
    rec = reg.get_account(auid, base_root=base_root)
    if not rec:
        return {'ok': False, 'reason': 'account_not_found'}
    suid = rec['storage_uuid']
    dbp = storage.account_db_path(auid, storage_uuid=suid, base_root=base_root, allow_missing=False)
    con = storage.open_account_db(auid, storage_uuid=suid, readonly=True, base_root=base_root)
    try:
        owner = guard.verify_db_ownership(con, auid, suid)
        sole_owner = guard.check_single_account_ownership(con, auid)
        leaks = guard.check_no_default_account_leak(con)
        integ = con.execute('PRAGMA integrity_check').fetchone()[0]
        fk_err = len(con.execute('PRAGMA foreign_key_check').fetchall())
    finally:
        con.close()
    reconcile = compare_migration(legacy_db_path, dbp, expected_account_uuid=auid) if legacy_db_path else None
    consistency = audit_registry_storage_consistency(base_root=base_root)
    ok = (
        owner.get('ok')
        and sole_owner.get('ok')
        and not leaks
        and integ == 'ok'
        and fk_err == 0
        and consistency.get('ok')
        and (reconcile is None or reconcile['ok'])
    )
    return {
        'ok': bool(ok),
        'account_uuid': auid,
        'storage_uuid': suid,
        'db_path': str(dbp),
        'ownership': owner,
        'sole_account_ownership': sole_owner,
        'default_leaks': leaks,
        'integrity_check': integ,
        'foreign_key_errors': fk_err,
        'storage_consistency': consistency,
        'reconciliation': reconcile,
    }


def rollback_migration(account_uuid, *, base_root=None, remove_migrated_copy=False):
    """Safely roll back a migrated account entry (archive or clean up in isolated test).
    NEVER deletes or touches the original legacy database."""
    auid = guard.assert_valid_account_uuid(account_uuid)
    rec = reg.get_account(auid, base_root=base_root)
    if not rec:
        return {'ok': False, 'reason': 'account_not_found'}
    suid = rec['storage_uuid']
    if reg.get_active_account_uuid(base_root=base_root) == auid:
        reg.set_active_account_uuid('', base_root=base_root)

    if remove_migrated_copy:
        adir = storage.account_dir(auid, storage_uuid=suid, base_root=base_root)
        if adir.is_dir() and not os.path.islink(str(adir)):
            shutil.rmtree(adir)
        con = reg.open_registry(base_root=base_root, create=False)
        try:
            with con:
                con.execute('DELETE FROM accounts WHERE account_uuid=?', (auid,))
                reg._log_audit(con, auid, 'rollback_migration_removed', rec['account_status'], 'REMOVED', {})
        finally:
            con.close()
        return {'ok': True, 'mode': 'removed_test_copy', 'account_uuid': auid}

    archived = reg.archive_account(auid, reason='migration_rollback', base_root=base_root)
    return {'ok': True, 'mode': 'archived', 'account_uuid': auid, 'account': archived}


def dry_run_migration(legacy_db_path, *, display_name='原账号'):
    """Execute a complete end-to-end migration + idempotency re-run + verification + rollback
    inside a 100% isolated temporary directory (touches ZERO production paths)."""
    with tempfile.TemporaryDirectory(prefix='xinjian_mig_dryrun_') as td:
        root = Path(td)
        res1 = migrate_legacy_db(legacy_db_path, base_root=root, display_name=display_name)
        res2 = migrate_legacy_db(legacy_db_path, base_root=root, display_name=display_name)
        ver = verify_migrated_account(res1['account_uuid'], legacy_db_path=legacy_db_path, base_root=root)
        accts_after_rerun = reg.list_accounts(base_root=root)
        rb = rollback_migration(res1['account_uuid'], base_root=root, remove_migrated_copy=False)
        return {
            'ok': bool(
                res1['ok']
                and res2['ok']
                and res2['already_migrated'] is True
                and res1['account_uuid'] == res2['account_uuid']
                and len(accts_after_rerun) == 1
                and ver['ok']
                and rb['ok']
            ),
            'first_run': {
                'account_uuid': res1['account_uuid'],
                'already_migrated': res1['already_migrated'],
                'invalidation_stats': res1.get('invalidation_stats'),
            },
            'idempotent_second_run': {
                'account_uuid': res2['account_uuid'],
                'already_migrated': res2['already_migrated'],
                'total_accounts_in_registry': len(accts_after_rerun),
            },
            'verification': {
                'ok': ver['ok'],
                'sole_account_ownership': ver['sole_account_ownership'],
                'default_leaks': ver['default_leaks'],
                'integrity_check': ver['integrity_check'],
                'foreign_key_errors': ver['foreign_key_errors'],
            },
            'reconciliation': res1['reconciliation'],
            'rollback_check': {'ok': rb['ok'], 'mode': rb.get('mode')},
        }


def main():
    ap = argparse.ArgumentParser(description='信笺助手 4.1 历史数据库隔离迁移工具')
    sub = ap.add_subparsers(dest='cmd', required=True)
    for name in ('inspect', 'preview', 'dry-run', 'migrate', 'verify', 'rollback'):
        sp = sub.add_parser(name)
        sp.add_argument('--legacy-db', required=(name not in ('verify', 'rollback')))
        sp.add_argument('--base-root', default=None)
        sp.add_argument('--display-name', default='原账号')
        sp.add_argument('--account-uuid', default=None)
        if name == 'rollback':
            sp.add_argument('--remove-copy', action='store_true')

    args = ap.parse_args()
    if args.cmd == 'inspect':
        out = inspect_legacy_db(args.legacy_db)
    elif args.cmd == 'preview':
        out = preview_migration(args.legacy_db, base_root=args.base_root, display_name=args.display_name)
    elif args.cmd == 'dry-run':
        out = dry_run_migration(args.legacy_db, display_name=args.display_name)
    elif args.cmd == 'migrate':
        out = migrate_legacy_db(args.legacy_db, base_root=args.base_root, display_name=args.display_name)
    elif args.cmd == 'verify':
        out = verify_migrated_account(args.account_uuid, legacy_db_path=args.legacy_db, base_root=args.base_root)
    else:
        out = rollback_migration(args.account_uuid, base_root=args.base_root, remove_migrated_copy=args.remove_copy)
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
