"""Physical per-account SQLite storage management for 信笺助手 4.1.

Each account owns an isolated directory under:
    <data_root>/账号数据/<storage_uuid>/
        ├── unified.sqlite3
        ├── settings.json
        ├── cache/
        └── backups/

Strict invariants:
- External storage MUST be mounted; NEVER creates a fallback DB on local disk.
- Every per-account `unified.sqlite3` embeds `account_db_metadata(account_uuid, storage_uuid)`
  which is checked on every open.
- Zero symlinks or cross-account path escapes are permitted.
- New accounts start completely empty with real send & cloud AI OFF by default.
"""
import hashlib
import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

import account_guard as guard
import account_registry as reg

UNIFIED_DB_FILENAME = 'unified.sqlite3'
SETTINGS_FILENAME = 'settings.json'


def _now_iso():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def account_dir(account_uuid, *, storage_uuid=None, base_root=None):
    auid = guard.assert_valid_account_uuid(account_uuid)
    suid = guard.assert_valid_account_uuid(storage_uuid) if storage_uuid else None
    if suid is None:
        rec = reg.get_account(auid, base_root=base_root)
        suid = guard.assert_valid_account_uuid(rec['storage_uuid']) if rec else auid
    root = reg.require_external_storage(base_root)
    data_root = root / reg.ACCOUNTS_DATA_DIR_NAME
    if data_root.exists() and os.path.islink(str(data_root)):
        raise guard.StorageBoundaryError(f'账号数据总目录不允许为符号链接: {data_root}')
    adir = data_root / suid
    if adir.exists() and os.path.islink(str(adir)):
        raise guard.StorageBoundaryError(f'账号目录不允许为符号链接: {adir}')
    return adir


def account_db_path(account_uuid, *, storage_uuid=None, base_root=None, allow_missing=True):
    adir = account_dir(account_uuid, storage_uuid=storage_uuid, base_root=base_root)
    dbp = adir / UNIFIED_DB_FILENAME
    guard.check_storage_isolation(dbp, adir, allow_missing=allow_missing)
    return dbp


def account_settings_path(account_uuid, *, storage_uuid=None, base_root=None):
    adir = account_dir(account_uuid, storage_uuid=storage_uuid, base_root=base_root)
    sp = adir / SETTINGS_FILENAME
    guard.check_storage_isolation(sp, adir, allow_missing=True)
    return sp


def stamp_db_ownership(
    con: sqlite3.Connection,
    account_uuid,
    storage_uuid=None,
    *,
    platform='dingtalk',
    migrated_from_hash='',
    readonly_archive=False,
):
    auid = guard.assert_valid_account_uuid(account_uuid)
    suid = guard.assert_valid_account_uuid(storage_uuid) if storage_uuid else auid
    now = _now_iso()
    with con:
        con.execute(
            """CREATE TABLE IF NOT EXISTS account_db_metadata(
                id INTEGER PRIMARY KEY CHECK(id=1),
                account_uuid TEXT NOT NULL,
                storage_uuid TEXT NOT NULL,
                platform TEXT NOT NULL DEFAULT 'dingtalk',
                schema_kind TEXT NOT NULL DEFAULT 'unified_account_db',
                created_at TEXT NOT NULL,
                migrated_from_hash TEXT NOT NULL DEFAULT '',
                readonly_archive INTEGER NOT NULL DEFAULT 0
            )"""
        )
        con.execute(
            """INSERT OR REPLACE INTO account_db_metadata(
                id, account_uuid, storage_uuid, platform, schema_kind,
                created_at, migrated_from_hash, readonly_archive
            ) VALUES(1, ?, ?, ?, 'unified_account_db', ?, ?, ?)""",
            (auid, suid, str(platform or 'dingtalk'), now, str(migrated_from_hash or ''), 1 if readonly_archive else 0),
        )
        has_ss = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_state'"
        ).fetchone()
        if has_ss:
            con.execute(
                "INSERT OR REPLACE INTO sync_state(key, value) VALUES('account_owner_uuid', ?)",
                (auid,),
            )
            con.execute(
                "INSERT OR REPLACE INTO sync_state(key, value) VALUES('account_storage_uuid', ?)",
                (suid,),
            )


def default_account_settings(account_uuid, *, platform='dingtalk', readonly_archive=False):
    return {
        'account_uuid': guard.assert_valid_account_uuid(account_uuid),
        'platform': str(platform or 'dingtalk'),
        'send_enabled': False,
        'auto_reply_enabled': False,
        'cloud_ai_enabled': False,
        'readonly_archive': bool(readonly_archive),
        'default_model': 'gpt-6.3-astra',
        'reuse_shared_api_config': False,
        'created_at': _now_iso(),
    }


def write_account_settings(account_uuid, settings, *, storage_uuid=None, base_root=None):
    sp = account_settings_path(account_uuid, storage_uuid=storage_uuid, base_root=base_root)
    sp.parent.mkdir(parents=True, exist_ok=True)
    tmp = sp.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, sp)
    try:
        os.chmod(sp, 0o600)
    except OSError:
        pass
    return sp


def read_account_settings(account_uuid, *, storage_uuid=None, base_root=None):
    sp = account_settings_path(account_uuid, storage_uuid=storage_uuid, base_root=base_root)
    if not sp.is_file():
        return default_account_settings(account_uuid)
    return json.loads(sp.read_text(encoding='utf-8'))


def init_account_storage(
    account_uuid,
    *,
    storage_uuid=None,
    platform='dingtalk',
    readonly_archive=False,
    base_root=None,
):
    """Create a completely clean, physically isolated SQLite database and directory layout
    for `account_uuid`. Zero chat messages, zero contacts, zero memories, zero send/AI grants."""
    auid = guard.assert_valid_account_uuid(account_uuid)
    suid = guard.assert_valid_account_uuid(storage_uuid) if storage_uuid else auid
    adir = account_dir(auid, storage_uuid=suid, base_root=base_root)
    dbp = adir / UNIFIED_DB_FILENAME
    guard.check_storage_isolation(dbp, adir, allow_missing=True)

    if dbp.is_file():
        # Verify existing DB belongs to THIS exact account (never overwrite or borrow another!)
        con = sqlite3.connect('file:' + str(dbp) + '?mode=ro', uri=True, timeout=5)
        try:
            guard.verify_db_ownership(con, auid, suid)
        finally:
            con.close()
        return {'ok': True, 'created': False, 'account_dir': str(adir), 'db_path': str(dbp)}

    # P0-02: Build the brand-new account directory & DB inside a staging dir first so any failure
    # leaves ZERO orphan empty DB or partial account directory behind!
    data_root = adir.parent
    data_root.mkdir(parents=True, exist_ok=True)
    if os.path.islink(str(data_root)):
        raise guard.StorageBoundaryError(f'账号数据总目录不允许为符号链接: {data_root}')
    staging_dir = data_root / f'.init-{suid}-{os.getpid()}-{time.time_ns()}'
    staging_dir.mkdir(parents=True, exist_ok=False)
    (staging_dir / 'cache').mkdir(exist_ok=True)
    (staging_dir / 'backups').mkdir(exist_ok=True)
    staging_dbp = staging_dir / UNIFIED_DB_FILENAME
    staging_settings = staging_dir / SETTINGS_FILENAME

    try:
        # P0-01: Build complete unified schema (core + contacts + AI + memory + decision + execution +
        # real send + inbox + ledger) scoped strictly to `auid`, so first-time read-only opens of
        # AI Settings, Cost Summary, Diagnostics, and Context Views succeed 100%!
        from sync import Timeline

        tl = Timeline(staging_dbp, platform=platform, account_id=auid)
        try:
            db = tl.db
            db.execute('PRAGMA busy_timeout=5000')
            import ai_assistant as AA
            import ai_context as AI
            import background_ops as BGO
            import contacts
            import decision_engine as DE
            import inbox_pipeline as INB
            import memory_engine
            import message_ledger as ML
            import notification_watcher as NW
            import personal_rules as PR
            import real_send_executor as RSE
            import reply_execution as RE
            import reply_policy as rp
            import room_identity as RI

            contacts.install(db, platform=platform, account_id=auid)
            RI.install(db)
            AI.install_ai_tables(db)
            AA.install_phase4_r1_tables(db)
            memory_engine.install_memory_tables(db)
            DE.install_decision_tables(db)
            RE.install_execution_tables(db)
            RSE.install_phase5_tables(db)
            rp.install_policy_table(db)
            NW.install_multichannel_tables(db)
            BGO.install_background_ops_tables(db)
            PR.install(db)
            INB.install(db)
            ML.install_ledger(db)

            # Rewrite any 'default' account_id rows created by installers to this account's UUID,
            # and force real_send_policies & reply_policies to safe-off JSON defaults.
            with db:
                all_tbls = [
                    r[0]
                    for r in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                ]
                for tbl in all_tbls:
                    cols = [c[1] for c in db.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
                    if 'account_id' in cols:
                        db.execute(f'UPDATE "{tbl}" SET account_id=? WHERE account_id=\'default\'', (auid,))
                if 'real_send_policies' in all_tbls:
                    existing_rse = db.execute('SELECT id, policy_json FROM real_send_policies').fetchall()
                    safe_rse = {
                        'real_send_feature_available': True,
                        'real_manual_send_enabled': False,
                        'real_auto_send_enabled': False,
                        'real_send_authorized_rooms': [],
                        'real_send_authorized_contacts': [],
                        'real_send_daily_limit': 20,
                        'real_send_emergency_stop': True,
                        'real_send_emergency_reason': 'new_account_default_safe_off',
                        'real_send_emergency_at': time.time(),
                        'allow_enter_fallback': False,
                    }
                    if not existing_rse:
                        db.execute(
                            """INSERT INTO real_send_policies(platform, account_id, policy_json, boot_session_id, version_no, updated_by, updated_at)
                               VALUES(?,?,?,?,1,'account_storage',?)""",
                            (platform, auid, json.dumps(safe_rse, ensure_ascii=False), '', _now_iso()),
                        )
                    else:
                        for pid_row, pjson in existing_rse:
                            try:
                                pobj = json.loads(pjson or '{}')
                            except Exception:
                                pobj = {}
                            pobj.update(safe_rse)
                            db.execute(
                                'UPDATE real_send_policies SET account_id=?, policy_json=? WHERE id=?',
                                (auid, json.dumps(pobj, ensure_ascii=False), pid_row),
                            )
                if 'reply_policies' in all_tbls:
                    existing_rp = db.execute('SELECT id, config_json FROM reply_policies').fetchall()
                    safe_rp = {
                        'real_auto_send_enabled': False,
                        'simulation_only': True,
                        'emergency_stop_active': True,
                        'emergency_stop_reason': 'new_account_default_safe_off',
                        'emergency_stop_at': time.time(),
                    }
                    if not existing_rp:
                        db.execute(
                            """INSERT INTO reply_policies(scope_key, platform, account_id, config_json, policy_version, updated_at)
                               VALUES('global',?,?,?,1,?)""",
                            (platform, auid, json.dumps(safe_rp, ensure_ascii=False), _now_iso()),
                        )
                    else:
                        for rpid, cjson in existing_rp:
                            try:
                                cobj = json.loads(cjson or '{}')
                            except Exception:
                                cobj = {}
                            cobj.update(safe_rp)
                            db.execute(
                                'UPDATE reply_policies SET account_id=?, config_json=? WHERE id=?',
                                (auid, json.dumps(cobj, ensure_ascii=False), rpid),
                            )
                if 'reply_execution_policies' in all_tbls:
                    safe_exec = {
                        'global_mode': 'listen_only',
                        'real_auto_send_enabled': False,
                        'simulation_only': True,
                        'emergency_stop_active': True,
                        'emergency_stop_reason': 'new_account_default_safe_off',
                        'emergency_stop_at': time.time(),
                    }
                    existing_ep = db.execute(
                        "SELECT id, policy_json FROM reply_execution_policies WHERE scope_type='global' AND scope_key='global'"
                    ).fetchall()
                    if not existing_ep:
                        db.execute(
                            """INSERT INTO reply_execution_policies(
                                scope_type, scope_key, platform, account_id, policy_json,
                                version_no, policy_digest, updated_by, updated_at
                            ) VALUES('global','global',?,?,?,1,'init_safe_off','account_storage',?)""",
                            (platform, auid, json.dumps(safe_exec, ensure_ascii=False), _now_iso()),
                        )
                    else:
                        for epid, pjson in existing_ep:
                            try:
                                eobj = json.loads(pjson or '{}')
                            except Exception:
                                eobj = {}
                            eobj.update(safe_exec)
                            db.execute(
                                'UPDATE reply_execution_policies SET account_id=?, policy_json=? WHERE id=?',
                                (auid, json.dumps(eobj, ensure_ascii=False), epid),
                            )
                if 'inbox_draft_consent' in all_tbls:
                    db.execute('UPDATE inbox_draft_consent SET enabled=0')

            stamp_db_ownership(
                db,
                auid,
                suid,
                platform=platform,
                readonly_archive=readonly_archive,
            )
            db.commit()
            # Self-verify ownership, integrity, foreign keys, and zero 'default' leaks before promote!
            guard.verify_db_ownership(db, auid, suid)
            ic = db.execute('PRAGMA integrity_check').fetchone()[0]
            fk = len(db.execute('PRAGMA foreign_key_check').fetchall())
            if ic != 'ok' or fk != 0:
                raise RuntimeError(f'新账号数据库初始化自检失败: integrity={ic}, fk={fk}')
            leaks = guard.check_no_default_account_leak(db)
            if leaks:
                raise RuntimeError(f'新账号数据库存在 default 归属泄漏: {leaks}')
        finally:
            tl.db.close()

        # Write settings.json inside staging before atomic directory promote
        settings_payload = default_account_settings(auid, platform=platform, readonly_archive=readonly_archive)
        tmp_set = staging_settings.with_suffix('.json.tmp')
        tmp_set.write_text(json.dumps(settings_payload, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(str(tmp_set), str(staging_settings))

        # Remove an empty pre-existing target dir (if any) without ever touching a non-empty dir
        if adir.exists():
            if adir.is_dir() and not any(adir.iterdir()):
                adir.rmdir()
            else:
                raise FileExistsError(f'目标账号目录已存在且非空: {adir}')
        os.rename(str(staging_dir), str(adir))
        staging_dir = None
    except Exception:
        if staging_dir is not None and staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    return {'ok': True, 'created': True, 'account_dir': str(adir), 'db_path': str(dbp)}


def create_account_atomic(
    display_name,
    *,
    platform='dingtalk',
    platform_identity_ref=None,
    identity_status='unconfirmed',
    account_status='UNVERIFIED',
    notes='',
    base_root=None,
):
    """P0-02: Atomically register an account AND initialize its isolated DB/directory.
    If ANY step fails, rolls back BOTH the accounts.sqlite3 row AND any partial directory/DB."""
    rec = reg.create_account(
        display_name,
        platform=platform,
        platform_identity_ref=platform_identity_ref,
        identity_status=identity_status,
        account_status=account_status,
        notes=notes,
        base_root=base_root,
    )
    auid = rec['account_uuid']
    suid = rec['storage_uuid']
    try:
        sinfo = init_account_storage(
            auid,
            storage_uuid=suid,
            platform=platform,
            base_root=base_root,
        )
    except Exception as exc:
        # Roll back registry row AND clean any partial/empty directory created for this account!
        try:
            reg.rollback_failed_account_creation(auid, reason=f'{type(exc).__name__}: {exc}', base_root=base_root)
        except Exception:
            pass
        try:
            adir = account_dir(auid, storage_uuid=suid, base_root=base_root)
            if adir.exists() and adir.is_dir() and not os.path.islink(str(adir)):
                shutil.rmtree(adir, ignore_errors=True)
        except Exception:
            pass
        raise
    return rec, sinfo


def _open_fenced_sqlite(dsn, *, uri=False, timeout=5.0, readonly=False):
    import account_context as _actx
    return _actx.connect_fenced(dsn, uri=uri, timeout=timeout, readonly=readonly)


def _open_fenced_ro(path: Path, *, timeout=5.0):
    """Open SQLite read-only with safe WAL-without-shm fallback (ONLY when no non-empty -wal exists)."""
    from urllib.parse import quote
    uri_path = quote(str(path), safe='/')
    try:
        con = _open_fenced_sqlite(f'file:{uri_path}?mode=ro', uri=True, timeout=timeout, readonly=True)
        con.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone()
        return con
    except sqlite3.OperationalError as exc:
        if 'locked' in str(exc).lower() or 'busy' in str(exc).lower():
            raise
        wal = Path(str(path) + '-wal')
        if wal.is_file() and wal.stat().st_size > 0:
            raise
        return _open_fenced_sqlite(f'file:{uri_path}?mode=ro&immutable=1', uri=True, timeout=timeout, readonly=True)


def _infer_base_root_for_db(p: Path):
    """Best-effort infer `<base_root>` when a DB lives at `<base_root>/账号数据/<uuid>/unified.sqlite3`."""
    try:
        cand = p.resolve().parent.parent.parent
        if (cand / reg.REGISTRY_DIR_NAME / reg.REGISTRY_DB_NAME).is_file():
            return cand
    except OSError:
        pass
    return None


def open_account_db(
    account_uuid,
    *,
    storage_uuid=None,
    readonly=False,
    maintenance=False,
    allow_during_global_stop=True,
    base_root=None,
    timeout=5.0,
):
    """Open an account's isolated SQLite database AFTER verifying storage mount,
    path boundary, symlink safety, internal `account_db_metadata` ownership, and
    P0-02 read-only archive enforcement.

    - Returns a thread-safe `FencedConnection` (P0-01) so cross-thread revocation closes cleanly.
    - `readonly=True` ALWAYS opens SQLite with `?mode=ro` AND `PRAGMA query_only=ON`.
    - `readonly=False` with `maintenance=False` STRICTLY REFUSES (`AccountReadOnlyError`)
      when the account is legacy_readonly, readonly_archive, unverified, paused, restricted,
      or archived.
    """
    auid = guard.assert_valid_account_uuid(account_uuid)
    rec = reg.get_account(auid, base_root=base_root)
    suid = guard.assert_valid_account_uuid(storage_uuid or (rec['storage_uuid'] if rec else auid))
    adir = account_dir(auid, storage_uuid=suid, base_root=base_root)
    dbp = adir / UNIFIED_DB_FILENAME
    guard.check_storage_isolation(dbp, adir, allow_missing=False)

    # First probe metadata read-only so we NEVER open a readonly archive DB in rw mode!
    probe = _open_fenced_ro(dbp, timeout=timeout)
    try:
        db_meta = guard.verify_db_ownership(probe, auid, suid)
        if readonly:
            return probe
        if not maintenance:
            guard.assert_write_permitted(
                rec,
                db_meta=db_meta,
                allow_during_global_stop=allow_during_global_stop,
                base_root=base_root,
            )
    except Exception:
        probe.close()
        raise
    probe.close()

    con = _open_fenced_sqlite(str(dbp), uri=False, timeout=timeout, readonly=False)
    try:
        guard.verify_db_ownership(con, auid, suid)
        return con
    except Exception:
        con.close()
        raise


def open_and_verify_explicit_db(
    db_path,
    expected_account_uuid,
    *,
    expected_storage_uuid=None,
    readonly=True,
    maintenance=False,
    base_root=None,
    allow_during_global_stop=True,
):
    """Verify an explicitly supplied DB path belongs to `expected_account_uuid` AND enforce
    P0-02 read-only archive restrictions identically to every other business DB entrypoint.
    Used to reject misconfigured, cross-account, or illegal writable opens (T18 / P0-02)."""
    auid = guard.assert_valid_account_uuid(expected_account_uuid)
    p = Path(db_path)
    if os.path.islink(str(p)):
        raise guard.StorageBoundaryError(f'数据库文件不允许为符号链接: {p}')
    if not p.is_file():
        raise FileNotFoundError(f'数据库文件不存在: {p}')

    probe = _open_fenced_ro(p, timeout=5.0)
    try:
        db_meta = guard.verify_db_ownership(probe, auid, expected_storage_uuid)
        if readonly:
            return probe
        if not maintenance:
            eff_root = base_root if base_root is not None else _infer_base_root_for_db(p)
            rec = None
            if eff_root is not None:
                try:
                    rec = reg.get_account(auid, base_root=eff_root)
                except Exception:
                    rec = None
            # Enforce BOTH embedded DB `readonly_archive` flag AND registry record state!
            if db_meta.get('readonly_archive'):
                raise guard.AccountReadOnlyError(
                    '显式数据库标记为只读历史归档（readonly_archive=1），禁止申请可写连接'
                )
            if rec is not None:
                guard.assert_write_permitted(
                    rec,
                    db_meta=db_meta,
                    allow_during_global_stop=allow_during_global_stop,
                    base_root=eff_root,
                )
            else:
                # Without a verified registry record confirming VERIFIED status, refuse ordinary writable open!
                raise guard.AccountReadOnlyError(
                    '显式数据库未关联到已核实的活跃账号档案，禁止通过普通业务入口申请可写连接'
                )
    except Exception:
        probe.close()
        raise
    probe.close()

    con = _open_fenced_sqlite(str(p), uri=False, timeout=5.0, readonly=False)
    try:
        guard.verify_db_ownership(con, auid, expected_storage_uuid)
        return con
    except Exception:
        con.close()
        raise


def backup_account_db(account_uuid, *, base_root=None, label=''):
    """Create a verified independent SQLite Backup API snapshot inside `<account_dir>/backups/`."""
    auid = guard.assert_valid_account_uuid(account_uuid)
    rec = reg.get_account(auid, base_root=base_root)
    suid = guard.assert_valid_account_uuid(rec['storage_uuid'] if rec else auid)
    adir = account_dir(auid, storage_uuid=suid, base_root=base_root)
    bdir = adir / 'backups'
    bdir.mkdir(parents=True, exist_ok=True)
    guard.check_storage_isolation(bdir, adir, allow_missing=False)

    tag = time.strftime('%Y%m%d-%H%M%S')
    safe_lbl = ''.join(c for c in str(label or '') if c.isalnum() or c in ('-', '_'))[:24]
    fname = f'unified-{tag}-{safe_lbl}.sqlite3' if safe_lbl else f'unified-{tag}.sqlite3'
    dst_path = bdir / fname

    src = open_account_db(auid, storage_uuid=suid, readonly=True, base_root=base_root)
    dst = sqlite3.connect(str(dst_path))
    try:
        src.backup(dst)
        dst.execute('PRAGMA journal_mode=DELETE')
        dst.commit()
    finally:
        dst.close()
        src.close()

    # Verify backup independently
    vcon = sqlite3.connect('file:' + str(dst_path) + '?mode=ro', uri=True, timeout=5)
    try:
        guard.verify_db_ownership(vcon, auid, suid)
        integ = vcon.execute('PRAGMA integrity_check').fetchone()[0]
        fk = len(vcon.execute('PRAGMA foreign_key_check').fetchall())
        if integ != 'ok' or fk != 0:
            raise RuntimeError(f'备份校验失败: integrity={integ}, fk={fk}')
    finally:
        vcon.close()

    return {
        'ok': True,
        'account_uuid': auid,
        'backup_path': str(dst_path),
        'size_bytes': dst_path.stat().st_size,
        'sha256': _sha256_file(dst_path),
        'integrity_check': 'ok',
        'foreign_key_errors': 0,
    }


REQUIRED_UNIFIED_TABLES = frozenset({
    'account_db_metadata', 'conversations', 'events', 'people', 'identities',
})

_RESTORE_ACTIVE_DRAFT_JOBS = frozenset({'pending_analysis', 'waiting_batch', 'analyzing', 'draft_ready', 'queued'})
_RESTORE_ACTIVE_BG_TASKS = frozenset({'DISCOVERED', 'QUEUED', 'CLAIMED', 'RUNNING', 'VERIFYING'})
_RESTORE_ACTIVE_INGEST = frozenset({'pending', 'queued'})
_RESTORE_ACTIVE_AI_TASKS = frozenset({'pending', 'queued', 'running', 'ready'})


def _get_reply_exec_terminal_states():
    try:
        import reply_execution as _re_mod
        return frozenset(_re_mod.TERMINAL_STATES) | {'COMPLETED', 'DONE', 'CONFIRMED_LOCAL'}
    except Exception:
        return frozenset({
            'SIMULATED', 'SUBMITTED', 'ECHO_CONFIRMED', 'DELIVERY_UNVERIFIED',
            'OUTCOME_UNKNOWN', 'CANCELLED', 'EXPIRED', 'BLOCKED', 'FAILED',
            'MANUAL_TAKEOVER', 'COMPLETED', 'DONE', 'CONFIRMED_LOCAL',
        })


def _sanitize_restored_db(con: sqlite3.Connection, account_uuid: str, storage_uuid: str, *, reason='backup_restored_safe_pause'):
    """P0-01: Sanitize a staged restored DB BEFORE it replaces live storage.

    Preserves 100% of historical evidence (events, conversations, people, identities,
    memories, real_send_receipts, historical authorization rows, terminal tasks like SIMULATED),
    while unconditionally invalidating ALL active execution permissions, temporary grants,
    pending send authorizations, uncompleted tasks, and cloud AI consent.
    """
    now_iso = _now_iso()
    now_ts = time.time()
    tables = {
        r[0]
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    stats = {
        'ack_grants_expired': 0,
        'send_auths_invalidated': 0,
        'draft_jobs_cancelled': 0,
        'bg_tasks_cancelled': 0,
        'ingest_queue_cancelled': 0,
        'reply_exec_tasks_cancelled': 0,
        'ai_reply_tasks_cancelled': 0,
        'cloud_consent_disabled': False,
        'draft_grants_revoked': 0,
        'group_grants_revoked': 0,
        'send_policies_disabled': True,
    }
    terminal_states = _get_reply_exec_terminal_states()

    with con:
        if 'real_send_policies' in tables:
            for pid_row, pjson in con.execute('SELECT id, policy_json FROM real_send_policies').fetchall():
                try:
                    pobj = json.loads(pjson or '{}')
                except Exception:
                    pobj = {}
                pobj['real_manual_send_enabled'] = False
                pobj['real_auto_send_enabled'] = False
                pobj['real_send_emergency_stop'] = True
                pobj['real_send_emergency_reason'] = reason
                pobj['real_send_emergency_at'] = now_ts
                pobj['real_send_authorized_rooms'] = []
                pobj['real_send_authorized_contacts'] = []
                con.execute(
                    'UPDATE real_send_policies SET policy_json=?, updated_by=?, updated_at=? WHERE id=?',
                    (json.dumps(pobj, ensure_ascii=False), 'account_restore', now_iso, pid_row),
                )

        if 'reply_policies' in tables:
            for rpid, cjson in con.execute('SELECT id, config_json FROM reply_policies').fetchall():
                try:
                    cobj = json.loads(cjson or '{}')
                except Exception:
                    cobj = {}
                cobj['real_auto_send_enabled'] = False
                cobj['simulation_only'] = True
                cobj['emergency_stop_active'] = True
                cobj['emergency_stop_reason'] = reason
                cobj['emergency_stop_at'] = now_ts
                con.execute(
                    'UPDATE reply_policies SET config_json=?, updated_at=? WHERE id=?',
                    (json.dumps(cobj, ensure_ascii=False), now_iso, rpid),
                )

        if 'reply_execution_policies' in tables:
            for epid, pjson in con.execute('SELECT id, policy_json FROM reply_execution_policies').fetchall():
                try:
                    eobj = json.loads(pjson or '{}')
                except Exception:
                    eobj = {}
                eobj['real_auto_send_enabled'] = False
                eobj['simulation_only'] = True
                eobj['emergency_stop_active'] = True
                eobj['emergency_stop_reason'] = reason
                eobj['emergency_stop_at'] = now_ts
                con.execute(
                    'UPDATE reply_execution_policies SET policy_json=?, updated_at=? WHERE id=?',
                    (json.dumps(eobj, ensure_ascii=False), now_iso, epid),
                )

        if 'inbox_draft_consent' in tables:
            cur = con.execute('UPDATE inbox_draft_consent SET enabled=0 WHERE enabled!=0')
            stats['cloud_consent_disabled'] = bool(cur.rowcount)

        if 'inbox_draft_grants' in tables:
            cols = [c[1] for c in con.execute('PRAGMA table_info(inbox_draft_grants)').fetchall()]
            if 'enabled' in cols:
                cur = con.execute('UPDATE inbox_draft_grants SET enabled=0 WHERE enabled!=0')
                stats['draft_grants_revoked'] = int(cur.rowcount or 0)
            elif 'expires' in cols:
                cur = con.execute('UPDATE inbox_draft_grants SET expires=0 WHERE expires>0')
                stats['draft_grants_revoked'] = int(cur.rowcount or 0)

        if 'inbox_group_grants' in tables:
            cols = [c[1] for c in con.execute('PRAGMA table_info(inbox_group_grants)').fetchall()]
            if 'enabled' in cols:
                cur = con.execute('UPDATE inbox_group_grants SET enabled=0 WHERE enabled!=0')
                stats['group_grants_revoked'] = int(cur.rowcount or 0)
            elif 'expires' in cols:
                cur = con.execute('UPDATE inbox_group_grants SET expires=0 WHERE expires>0')
                stats['group_grants_revoked'] = int(cur.rowcount or 0)

        if 'ack_grants' in tables:
            cur = con.execute('UPDATE ack_grants SET expires=0 WHERE expires>0')
            stats['ack_grants_expired'] = int(cur.rowcount or 0)

        if 'real_send_authorizations' in tables:
            cols = [c[1] for c in con.execute('PRAGMA table_info(real_send_authorizations)').fetchall()]
            if 'invalidate_reason' in cols and 'updated_at' in cols:
                cur = con.execute(
                    """UPDATE real_send_authorizations
                       SET status='invalidated', invalidate_reason=?, updated_at=?
                       WHERE status IN ('pending', 'active', 'approved')""",
                    (reason, now_iso),
                )
            else:
                cur = con.execute(
                    "UPDATE real_send_authorizations SET status='invalidated' WHERE status IN ('pending', 'active', 'approved')"
                )
            stats['send_auths_invalidated'] = int(cur.rowcount or 0)

        if 'inbox_draft_jobs' in tables:
            marks = ','.join('?' * len(_RESTORE_ACTIVE_DRAFT_JOBS))
            cur = con.execute(
                f"UPDATE inbox_draft_jobs SET status='cancelled_restored' WHERE status IN ({marks})",
                tuple(_RESTORE_ACTIVE_DRAFT_JOBS),
            )
            stats['draft_jobs_cancelled'] = int(cur.rowcount or 0)

        if 'background_task_queue' in tables:
            marks = ','.join('?' * len(_RESTORE_ACTIVE_BG_TASKS))
            cols = [c[1] for c in con.execute('PRAGMA table_info(background_task_queue)').fetchall()]
            if 'reason' in cols and 'updated_at' in cols:
                cur = con.execute(
                    f"UPDATE background_task_queue SET state='CANCELLED', reason=?, updated_at=? WHERE state IN ({marks})",
                    (reason, now_iso, *_RESTORE_ACTIVE_BG_TASKS),
                )
            else:
                cur = con.execute(
                    f"UPDATE background_task_queue SET state='CANCELLED' WHERE state IN ({marks})",
                    tuple(_RESTORE_ACTIVE_BG_TASKS),
                )
            stats['bg_tasks_cancelled'] = int(cur.rowcount or 0)

        if 'native_ingest_queue' in tables:
            marks = ','.join('?' * len(_RESTORE_ACTIVE_INGEST))
            cur = con.execute(
                f"UPDATE native_ingest_queue SET status='cancelled_restored' WHERE status IN ({marks})",
                tuple(_RESTORE_ACTIVE_INGEST),
            )
            stats['ingest_queue_cancelled'] = int(cur.rowcount or 0)

        if 'reply_execution_tasks' in tables:
            marks = ','.join('?' * len(terminal_states))
            cur = con.execute(
                f"UPDATE reply_execution_tasks SET state='CANCELLED', updated_at=? WHERE state NOT IN ({marks})",
                (now_iso, *terminal_states),
            )
            stats['reply_exec_tasks_cancelled'] = int(cur.rowcount or 0)

        if 'ai_reply_tasks' in tables:
            marks = ','.join('?' * len(_RESTORE_ACTIVE_AI_TASKS))
            cur = con.execute(
                f"UPDATE ai_reply_tasks SET status='cancelled_restored' WHERE status IN ({marks})",
                tuple(_RESTORE_ACTIVE_AI_TASKS),
            )
            stats['ai_reply_tasks_cancelled'] = int(cur.rowcount or 0)

        if 'sync_state' in tables:
            con.execute(
                "INSERT OR REPLACE INTO sync_state(key, value) VALUES('last_restore_sanitized_at', ?)",
                (now_iso,),
            )
            con.execute(
                "INSERT OR REPLACE INTO sync_state(key, value) VALUES('account_owner_uuid', ?)",
                (account_uuid,),
            )
            con.execute(
                "INSERT OR REPLACE INTO sync_state(key, value) VALUES('account_storage_uuid', ?)",
                (storage_uuid,),
            )

    # Verify post-sanitization invariants strictly!
    active_grants = int(con.execute('SELECT count(*) FROM ack_grants WHERE expires > ?', (time.time(),)).fetchone()[0]) if 'ack_grants' in tables else 0
    pending_auths = int(con.execute("SELECT count(*) FROM real_send_authorizations WHERE status IN ('pending','active','approved')").fetchone()[0]) if 'real_send_authorizations' in tables else 0
    cloud_on = bool(con.execute('SELECT count(*) FROM inbox_draft_consent WHERE enabled != 0').fetchone()[0]) if 'inbox_draft_consent' in tables else False
    if active_grants != 0 or pending_auths != 0 or cloud_on:
        raise guard.BackupRestoreError(
            f'恢复后安全清理未彻底生效: active_grants={active_grants}, pending_auths={pending_auths}, cloud_on={cloud_on}'
        )
    return stats


def _safe_remove_wal_sidecars(db_path: Path):
    for suffix in ('-wal', '-shm'):
        sp = Path(str(db_path) + suffix)
        try:
            if sp.exists() and not os.path.islink(str(sp)):
                sp.unlink()
        except OSError:
            pass


def restore_account_db(account_uuid, backup_path, *, base_root=None, _fault_hook=None):
    """P0-01, P0-02 & P1 #7: Stage-validate, sanitize, safety-backup, and atomically restore an account DB.

    Guarantees:
    1. Rejects missing, empty, symlinked (file or parent dir), corrupted, FK-broken, schema-incomplete,
       or cross-account backups on an isolated staging DB BEFORE touching live storage.
    2. Sanitizes the staged DB BEFORE swap: preserves all historical evidence while invalidating ALL
       old temporary grants, pending send authorizations, active tasks, real-send policies, and cloud AI.
    3. Takes a pre-restore safety backup of the current live DB BEFORE swap; if pre-backup fails,
       aborts cleanly while keeping the live DB untouched.
    4. Atomically swaps and verifies BOTH post-swap DB integrity AND registry/settings state; if ANY
       step fails after swap, automatically rolls back to the pre-restore DB (or removes partial target
       if no DB existed prior). If rollback itself ever fails, records a pending safety cleanup instead
       of swallowing the error silently.
    """
    import uuid as _uuid
    import account_context as _actx

    auid = guard.assert_valid_account_uuid(account_uuid)
    rec = reg.get_account(auid, base_root=base_root)
    suid = guard.assert_valid_account_uuid(rec['storage_uuid'] if rec else auid)
    adir = account_dir(auid, storage_uuid=suid, base_root=base_root)
    target = adir / UNIFIED_DB_FILENAME
    guard.check_storage_isolation(target, adir, allow_missing=True)

    bpath = Path(backup_path)
    if os.path.islink(str(bpath)) or (bpath.parent.exists() and os.path.islink(str(bpath.parent))):
        raise guard.StorageBoundaryError(f'备份文件或其父目录不允许为符号链接: {bpath}')
    if not bpath.is_file():
        raise guard.BackupRestoreError(f'备份文件不存在: {bpath}')
    if bpath.stat().st_size == 0:
        raise guard.BackupRestoreError(f'备份文件为空，已拒绝覆盖原数据库: {bpath}')

    token = _uuid.uuid4().hex[:12]
    staging_path = adir / f'.restore-staging-{token}.sqlite3'
    rollback_path = adir / f'.pre-restore-rollback-{token}.sqlite3'
    pre_restore_backup_path = ''
    target_existed = target.is_file()

    def _rollback_target(trigger_exc):
        rb_err = None
        try:
            _safe_remove_wal_sidecars(target)
            if target_existed:
                if not rollback_path.is_file():
                    raise RuntimeError('回退快照缺失')
                os.replace(rollback_path, target)
            elif target.exists():
                target.unlink()
            _safe_remove_wal_sidecars(target)
        except Exception as _rbe:
            rb_err = _rbe
            try:
                reg.record_pending_safety_cleanup(
                    auid, suid, 'restore_rollback_failed', 'rollback_failed', str(_rbe), base_root=base_root,
                )
            except Exception:
                pass
        if rb_err is not None:
            raise guard.BackupRestoreError(
                f'数据库恢复失败且自动回退失败（已登记安全清理）: trigger={trigger_exc}; rollback={rb_err}'
            ) from trigger_exc
        raise guard.BackupRestoreError(f'数据库恢复失败，已自动回退至原数据库: {trigger_exc}') from trigger_exc

    try:
        # Step 1: Copy backup into isolated staging DB & validate completely BEFORE touching live DB!
        try:
            src = open_and_verify_explicit_db(bpath, auid, expected_storage_uuid=suid, readonly=True)
        except (guard.AccountOwnershipMismatchError, guard.StorageBoundaryError):
            raise
        except Exception as exc:
            raise guard.BackupRestoreError(f'备份文件无法打开或归属校验失败，原数据库未修改: {exc}') from exc

        try:
            stg_dst = sqlite3.connect(str(staging_path), timeout=5.0)
            try:
                src.backup(stg_dst)
                stg_dst.execute('PRAGMA journal_mode=DELETE')
                stg_dst.commit()
            finally:
                stg_dst.close()
        except Exception as exc:
            raise guard.BackupRestoreError(f'备份复制到隔离暂存库失败，原数据库未修改: {exc}') from exc
        finally:
            src.close()

        # Step 2: Validate integrity, foreign keys, required tables, and sole-account ownership on staging DB!
        scon = sqlite3.connect(str(staging_path), timeout=5.0)
        try:
            try:
                scon.execute('PRAGMA foreign_keys=ON')
                integ = scon.execute('PRAGMA integrity_check').fetchone()[0]
                fk_rows = scon.execute('PRAGMA foreign_key_check').fetchall()
            except sqlite3.DatabaseError as exc:
                raise guard.BackupRestoreError(f'备份数据库已损坏，拒绝覆盖原数据库: {exc}') from exc
            if integ != 'ok':
                raise guard.BackupRestoreError(f'备份数据库完整性校验失败 ({integ})，拒绝覆盖原数据库')
            if fk_rows:
                raise guard.BackupRestoreError(f'备份数据库外键校验失败 ({len(fk_rows)} 条错误)，拒绝覆盖原数据库')

            tables = {
                r[0]
                for r in scon.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            missing_tables = sorted(REQUIRED_UNIFIED_TABLES - tables)
            if missing_tables:
                raise guard.BackupRestoreError(f'备份数据库缺少核心结构表 {missing_tables}，拒绝覆盖原数据库')

            guard.verify_db_ownership(scon, auid, suid)
            sole = guard.check_single_account_ownership(scon, auid)
            if not sole.get('ok'):
                raise guard.AccountOwnershipMismatchError(
                    f'备份数据库包含其他账号记录 {sole.get("foreign_rows")}，拒绝覆盖原数据库'
                )

            # Step 3 (P0-01): Sanitize staging DB so NO historical authorizations or active tasks survive!
            sanitization = _sanitize_restored_db(scon, auid, suid, reason='backup_restored_safe_pause')
            scon.execute('PRAGMA journal_mode=DELETE')
            scon.commit()

            integ2 = scon.execute('PRAGMA integrity_check').fetchone()[0]
            fk2 = len(scon.execute('PRAGMA foreign_key_check').fetchall())
            if integ2 != 'ok' or fk2 != 0:
                raise guard.BackupRestoreError(
                    f'恢复暂存库清理后校验失败 (integrity={integ2}, fk={fk2})，原数据库未修改'
                )
        finally:
            scon.close()

        # Step 4: Back up current live DB BEFORE replacing it; abort cleanly if pre-backup fails!
        _actx.invalidate_and_clear(reason='before_account_restore_swap', raise_on_error=False)
        if target_existed:
            bdir = adir / 'backups'
            bdir.mkdir(parents=True, exist_ok=True)
            guard.check_storage_isolation(bdir, adir, allow_missing=False)
            pre_bak = bdir / f'pre-restore-{time.strftime("%Y%m%d-%H%M%S")}-{token[:6]}.sqlite3'
            try:
                if callable(_fault_hook):
                    _fault_hook('pre_backup')
                cur_src = _open_fenced_ro(target, timeout=5.0)
                try:
                    for snap_dst_p in (pre_bak, rollback_path):
                        snap_con = sqlite3.connect(str(snap_dst_p), timeout=5.0)
                        try:
                            cur_src.backup(snap_con)
                            snap_con.execute('PRAGMA journal_mode=DELETE')
                            snap_con.commit()
                        finally:
                            snap_con.close()
                finally:
                    cur_src.close()
            except Exception as pb_exc:
                raise guard.BackupRestoreError(
                    f'替换前备份当前数据库失败，已中止恢复并保持原数据库不变: {pb_exc}'
                ) from pb_exc
            pre_restore_backup_path = str(pre_bak)

        # Step 5: Atomic swap + post-swap verification + registry/settings update — ANY failure rolls back target!
        final_status = 'PAUSED'
        try:
            _safe_remove_wal_sidecars(target)
            os.replace(staging_path, target)
            _safe_remove_wal_sidecars(target)
            if callable(_fault_hook):
                _fault_hook('after_swap_before_verify')
            vcon = _open_fenced_ro(target, timeout=5.0)
            try:
                guard.verify_db_ownership(vcon, auid, suid)
                v_integ = vcon.execute('PRAGMA integrity_check').fetchone()[0]
                v_fk = len(vcon.execute('PRAGMA foreign_key_check').fetchall())
                if v_integ != 'ok' or v_fk != 0:
                    raise guard.BackupRestoreError(f'替换后校验失败 (integrity={v_integ}, fk={v_fk})')
            finally:
                vcon.close()

            if callable(_fault_hook):
                _fault_hook('after_swap_before_registry_update')

            # Step 6 (P0-01): Enforce PAUSED (or preserve RESTRICTED/ARCHIVED), bump auth_version & context_gen,
            # and force settings.json safe-off so restored DB can NEVER resume business automatically!
            if rec is not None:
                if rec['account_status'] in ('RESTRICTED', 'ARCHIVED'):
                    final_status = rec['account_status']
                    reg.update_account_status(
                        auid,
                        final_status,
                        bump_auth_version=True,
                        bump_context_gen=True,
                        reason='backup_restored_status_preserved',
                        base_root=base_root,
                    )
                else:
                    reg.update_account_status(
                        auid,
                        'PAUSED',
                        bump_auth_version=True,
                        bump_context_gen=True,
                        reason='backup_restored_safe_pause',
                        base_root=base_root,
                    )
            try:
                cur_settings = read_account_settings(auid, storage_uuid=suid, base_root=base_root)
            except Exception:
                cur_settings = default_account_settings(auid)
            cur_settings['send_enabled'] = False
            cur_settings['auto_reply_enabled'] = False
            cur_settings['cloud_ai_enabled'] = False
            write_account_settings(auid, cur_settings, storage_uuid=suid, base_root=base_root)
        except Exception as swap_exc:
            _rollback_target(swap_exc)

        return {
            'ok': True,
            'account_uuid': auid,
            'db_path': str(target),
            'account_status': final_status,
            'pre_restore_backup_path': pre_restore_backup_path,
            'integrity_check': 'ok',
            'foreign_key_errors': 0,
            'active_ack_grants': 0,
            'pending_send_authorizations': 0,
            'cloud_ai_enabled': False,
            'real_send_enabled': False,
            'sanitization': sanitization,
        }
    finally:
        for tmp_p in (staging_path, rollback_path):
            _safe_remove_wal_sidecars(tmp_p)
            try:
                if tmp_p.exists():
                    tmp_p.unlink()
            except OSError:
                pass


def account_storage_stats(account_uuid, *, base_root=None):
    """Return dynamic read-only counts for an account's isolated database."""
    auid = guard.assert_valid_account_uuid(account_uuid)
    rec = reg.get_account(auid, base_root=base_root)
    suid = guard.assert_valid_account_uuid(rec['storage_uuid'] if rec else auid)
    con = open_account_db(auid, storage_uuid=suid, readonly=True, base_root=base_root)
    try:
        tables = {
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        def _cnt(tbl, where=''):
            if tbl not in tables:
                return 0
            sql = f'SELECT count(*) FROM "{tbl}"' + (f' WHERE {where}' if where else '')
            return int(con.execute(sql).fetchone()[0])

        now = time.time()
        return {
            'account_uuid': auid,
            'storage_uuid': suid,
            'table_count': len(tables),
            'events': _cnt('events'),
            'conversations': _cnt('conversations'),
            'people': _cnt('people'),
            'contacts': _cnt('people', "coalesce(kind,'') != 'self'"),
            'identities': _cnt('identities'),
            'pending': _cnt('pending'),
            'real_send_receipts': _cnt('real_send_receipts'),
            'person_memories': _cnt('person_memories'),
            'active_ack_grants': _cnt('ack_grants', f'expires > {now}'),
            'pending_send_authorizations': _cnt('real_send_authorizations', "status = 'pending'"),
            'integrity_check': con.execute('PRAGMA integrity_check').fetchone()[0],
            'foreign_key_errors': len(con.execute('PRAGMA foreign_key_check').fetchall()),
        }
    finally:
        con.close()
