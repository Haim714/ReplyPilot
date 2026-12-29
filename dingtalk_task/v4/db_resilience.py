"""Phase 6 P1-06: External Disk (数据盘) Disconnect/Reconnect Recovery, SQLite Online Backup,
Disk Space Monitoring, Log Rotation & Sensitive Temp Cache Cleanup."""
import json
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

DEFAULT_MIN_FREE_MB = 512.0
DEFAULT_CRITICAL_FREE_MB = 128.0


def check_storage_volume(db_path, *, min_free_mb=DEFAULT_MIN_FREE_MB, critical_free_mb=DEFAULT_CRITICAL_FREE_MB):
    """Verify external volume & official DB availability WITHOUT ever creating a blank DB elsewhere."""
    p = Path(db_path)
    parent = p.parent
    # Determine mount root (e.g. /Volumes/ExternalDrive when path starts with /Volumes/<name>)
    parts = p.parts
    if len(parts) >= 3 and parts[1] == 'Volumes':
        vol_root = Path('/Volumes') / parts[2]
        vol_mounted = vol_root.is_dir() and os.path.ismount(str(vol_root))
    else:
        vol_root = parent
        vol_mounted = parent.is_dir()

    if not vol_mounted:
        return {
            'available': False, 'volume_mounted': False, 'db_exists': False,
            'free_mb': 0.0, 'free_gb': 0.0, 'low_space': True, 'critical_space': True,
            'volume_path': str(vol_root), 'reason': 'external_volume_unmounted',
            'reason_zh': '外接磁盘已断开，已暂停写入并在重连后自动恢复（未在其他盘创建空白库）',
        }
    if not p.is_file():
        return {
            'available': False, 'volume_mounted': True, 'db_exists': False,
            'free_mb': 0.0, 'free_gb': 0.0, 'low_space': False, 'critical_space': False,
            'volume_path': str(vol_root), 'reason': 'official_db_missing',
            'reason_zh': '未找到正式数据库文件，已安全暂停，避免误建空白数据库',
        }
    try:
        du = shutil.disk_usage(str(parent))
        free_mb = round(du.free / (1024 * 1024), 1)
        free_gb = round(du.free / (1024 * 1024 * 1024), 2)
    except OSError:
        free_mb, free_gb = 0.0, 0.0
    low = free_mb < float(min_free_mb)
    crit = free_mb < float(critical_free_mb)
    return {
        'available': not crit,
        'volume_mounted': True,
        'db_exists': True,
        'free_mb': free_mb,
        'free_gb': free_gb,
        'low_space': low,
        'critical_space': crit,
        'volume_path': str(vol_root),
        'reason': 'disk_space_critical' if crit else ('disk_space_low' if low else 'ok'),
        'reason_zh': '外接盘空间严重不足，已暂停写入' if crit else ('外接盘剩余空间偏低，请适时清理' if low else '存储正常'),
    }


def verify_db_identity(db_path, *, expected_first_event_id=None, min_expected_events=None):
    """Read-only verification that reconnected SQLite DB is genuinely our official database and healthy."""
    p = Path(db_path)
    if not p.is_file():
        return {'ok': False, 'reason': 'db_missing', 'event_count': 0, 'first_event_id': None}
    con = None
    try:
        con = sqlite3.connect(p.as_uri() + '?mode=ro', uri=True, timeout=3.0)
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        required = {'events', 'conversations', 'people'}
        if not required.issubset(tables):
            return {'ok': False, 'reason': 'missing_core_tables', 'event_count': 0, 'first_event_id': None}
        qc = con.execute('PRAGMA quick_check(1)').fetchone()
        if not qc or qc[0] != 'ok':
            return {'ok': False, 'reason': 'quick_check_failed', 'event_count': 0, 'first_event_id': None}
        ev_cnt, first_id = con.execute('SELECT count(*), min(id) FROM events').fetchone()
        ev_cnt = int(ev_cnt or 0)
        if expected_first_event_id is not None and first_id is not None and int(first_id) != int(expected_first_event_id):
            return {'ok': False, 'reason': 'db_identity_mismatch', 'event_count': ev_cnt, 'first_event_id': first_id}
        if min_expected_events is not None and ev_cnt < int(min_expected_events):
            return {'ok': False, 'reason': 'db_truncated_or_replaced', 'event_count': ev_cnt, 'first_event_id': first_id}
        return {'ok': True, 'reason': 'ok', 'event_count': ev_cnt, 'first_event_id': first_id}
    except sqlite3.Error as exc:
        return {'ok': False, 'reason': f'sqlite_error:{type(exc).__name__}', 'event_count': 0, 'first_event_id': None}
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def _cleanup_orphan_backup_sidecars(bdir, *, min_age_sec=600.0, now_ts=None):
    """Remove orphaned `.tmp_backup_*.sqlite3-wal/-shm` and stale `.tmp_backup_*.sqlite3` files
    so hourly online backups NEVER leak sidecar files in `auto_online/`."""
    ts = float(now_ts if now_ts is not None else time.time())
    removed = 0
    for f in bdir.glob('.tmp_backup_*.sqlite3*'):
        try:
            name = f.name
            if name.endswith(('-wal', '-shm')):
                base = f.with_name(name[:-4])
                if not base.exists() or (ts - f.stat().st_mtime) > float(min_age_sec):
                    f.unlink(missing_ok=True)
                    removed += 1
            elif (ts - f.stat().st_mtime) > float(min_age_sec):
                f.unlink(missing_ok=True)
                removed += 1
        except OSError:
            pass
    return removed


def checkpoint_wal(db_path, *, max_wal_bytes=2 * 1024 * 1024, force=False, mode='PASSIVE', busy_timeout_ms=250):
    """Build 4055/4056: Non-blocking WAL checkpoint keeping `-wal` compact without stalling listener!
    - Defaults strictly to `PASSIVE` mode (never blocks concurrent readers/writers!).
    - NEVER reports `ok=True` when `busy != 0`, when frames remain uncheckpointed (`checkpointed_frames < log_frames`),
      or when `mode='TRUNCATE'` fails to shrink a non-empty WAL."""
    p = Path(db_path)
    wal_p = Path(str(p) + '-wal')
    eff_mode = str(mode or 'PASSIVE').strip().upper()
    if eff_mode not in ('PASSIVE', 'FULL', 'RESTART', 'TRUNCATE'):
        eff_mode = 'PASSIVE'
    if not p.is_file():
        return {'ok': False, 'skipped': True, 'status': 'db_missing', 'reason': 'db_missing'}
    before_bytes = int(wal_p.stat().st_size) if wal_p.is_file() else 0
    if not force and before_bytes < int(max_wal_bytes):
        return {
            'ok': True, 'skipped': True, 'status': 'below_threshold', 'reason': 'below_threshold',
            'mode': eff_mode, 'busy': 0, 'log_frames': 0, 'checkpointed_frames': 0,
            'wal_before_kb': round(before_bytes / 1024.0, 1), 'wal_after_kb': round(before_bytes / 1024.0, 1),
        }
    con = None
    try:
        con = sqlite3.connect(str(p), timeout=max(0.2, float(busy_timeout_ms) / 1000.0))
        con.execute(f'PRAGMA busy_timeout={int(max(50, busy_timeout_ms))}')
        row = con.execute(f'PRAGMA wal_checkpoint({eff_mode})').fetchone()
        busy, log_frames, ckpt_frames = (int(row[0]), int(row[1]), int(row[2])) if row else (-1, -1, -1)
        con.close()
        con = None
        after_bytes = int(wal_p.stat().st_size) if wal_p.is_file() else 0

        if busy != 0 or log_frames < 0:
            ok_flag, status, reason = False, 'busy_blocked', 'checkpoint_busy_blocked'
        elif log_frames > 0 and ckpt_frames < log_frames:
            ok_flag, status, reason = False, 'partial', 'checkpoint_incomplete_frames'
        elif eff_mode == 'TRUNCATE' and before_bytes > 0 and after_bytes >= before_bytes:
            ok_flag, status, reason = False, 'not_truncated', 'wal_not_shrunk'
        else:
            ok_flag, status, reason = True, 'completed', 'ok'

        return {
            'ok': ok_flag,
            'skipped': False,
            'status': status,
            'reason': reason,
            'mode': eff_mode,
            'busy': busy,
            'log_frames': log_frames,
            'checkpointed_frames': ckpt_frames,
            'wal_before_kb': round(before_bytes / 1024.0, 1),
            'wal_after_kb': round(after_bytes / 1024.0, 1),
        }
    except sqlite3.Error as exc:
        return {
            'ok': False, 'skipped': False, 'status': 'error',
            'reason': f'sqlite_error:{type(exc).__name__}',
            'mode': eff_mode, 'wal_before_kb': round(before_bytes / 1024.0, 1),
        }
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def run_periodic_online_backup(db_path, backup_dir=None, *, min_interval_sec=3600.0, max_keep=12, now_ts=None):
    """WAL-safe periodic SQLite online backup with DELETE-journal self-containment, integrity check,
    orphan sidecar cleanup, and rotation."""
    ts = float(now_ts if now_ts is not None else time.time())
    src_p = Path(db_path)
    if not src_p.is_file():
        return {'ok': False, 'skipped': True, 'reason': 'source_missing'}
    bdir = Path(backup_dir) if backup_dir else (src_p.parent.parent / '备份' / 'auto_online')
    bdir.mkdir(parents=True, exist_ok=True)
    cleaned_sidecars = _cleanup_orphan_backup_sidecars(bdir, min_age_sec=600.0, now_ts=ts)

    existing = sorted(bdir.glob('auto_backup_*.sqlite3'), key=lambda x: x.stat().st_mtime, reverse=True)
    if existing and min_interval_sec > 0:
        last_mtime = existing[0].stat().st_mtime
        if (ts - last_mtime) < float(min_interval_sec):
            return {'ok': True, 'skipped': True, 'reason': 'interval_not_elapsed', 'latest': str(existing[0]), 'cleaned_sidecars': cleaned_sidecars}

    stamp = time.strftime('%Y%m%d_%H%M%S', time.localtime(ts))
    tmp_dst = bdir / f'.tmp_backup_{stamp}_{os.getpid()}.sqlite3'
    final_dst = bdir / f'auto_backup_{stamp}.sqlite3'
    src_con = None
    dst_con = None
    try:
        src_con = sqlite3.connect(src_p.as_uri() + '?mode=ro', uri=True, timeout=5.0)
        dst_con = sqlite3.connect(str(tmp_dst), timeout=5.0)
        src_con.backup(dst_con, pages=128)
        dst_con.commit()
        # Flush into DELETE journal mode so each backup is 100% single-file self-contained (zero -wal/-shm leak!)
        try:
            dst_con.execute('PRAGMA journal_mode=DELETE')
        except sqlite3.Error:
            pass
        ic = dst_con.execute('PRAGMA integrity_check(1)').fetchone()
        if not ic or ic[0] != 'ok':
            dst_con.close(); dst_con = None
            for ext in ('', '-wal', '-shm'):
                Path(str(tmp_dst) + ext).unlink(missing_ok=True)
            return {'ok': False, 'skipped': False, 'reason': 'backup_integrity_failed'}
        dst_con.close(); dst_con = None
        os.replace(str(tmp_dst), str(final_dst))
        for ext in ('-wal', '-shm'):
            Path(str(tmp_dst) + ext).unlink(missing_ok=True)
    except Exception as exc:
        if dst_con is not None:
            try:
                dst_con.close()
            except Exception:
                pass
        for ext in ('', '-wal', '-shm'):
            try:
                Path(str(tmp_dst) + ext).unlink(missing_ok=True)
            except OSError:
                pass
        return {'ok': False, 'skipped': False, 'reason': f'backup_error:{type(exc).__name__}'}
    finally:
        if src_con is not None:
            try:
                src_con.close()
            except Exception:
                pass

    # Rotate excess backups safely (only touching our own auto_backup_*.sqlite3 files!)
    rotated = 0
    all_baks = sorted(bdir.glob('auto_backup_*.sqlite3'), key=lambda x: x.stat().st_mtime, reverse=True)
    for old_f in all_baks[max(1, int(max_keep)):]:
        try:
            old_f.unlink()
            rotated += 1
        except OSError:
            pass
    cleaned_sidecars += _cleanup_orphan_backup_sidecars(bdir, min_age_sec=60.0, now_ts=ts)
    return {
        'ok': True, 'skipped': False, 'backup_path': str(final_dst),
        'kept': min(len(all_baks), max(1, int(max_keep))),
        'rotated': rotated, 'cleaned_sidecars': cleaned_sidecars,
    }


def rotate_logs_and_cleanup_tmp(log_dir, *, max_log_bytes=5 * 1024 * 1024, max_rotated=3, max_tmp_age_sec=3600.0, now_ts=None):
    """Keep runtime logs bounded and remove stale temporary files."""
    ts = float(now_ts if now_ts is not None else time.time())
    rotated = 0
    cleaned_tmp = 0
    ldir = Path(log_dir)
    if ldir.is_dir():
        for lf in ldir.glob('*.log'):
            try:
                if lf.stat().st_size > int(max_log_bytes):
                    for idx in range(int(max_rotated), 0, -1):
                        older = lf.with_name(f'{lf.name}.{idx}')
                        prev = lf if idx == 1 else lf.with_name(f'{lf.name}.{idx - 1}')
                        if idx == int(max_rotated) and older.exists():
                            older.unlink(missing_ok=True)
                        if prev.exists():
                            os.replace(str(prev), str(older))
                    rotated += 1
            except OSError:
                pass
    # Clean stale xinjian temp files & orphaned sandbox -wal/-shm sidecars in /tmp (preserving active lock & fresh cards)
    tmp_dir = Path('/tmp')
    for tf in tmp_dir.glob('replypilot_*.tmp'):
        try:
            if (ts - tf.stat().st_mtime) > float(max_tmp_age_sec):
                tf.unlink(missing_ok=True)
                cleaned_tmp += 1
        except OSError:
            pass
    for sf in list(tmp_dir.glob('replypilot_*.sqlite3-wal')) + list(tmp_dir.glob('replypilot_*.sqlite3-shm')):
        try:
            base = sf.with_name(sf.name[:-4])
            if not base.exists():
                sf.unlink(missing_ok=True)
                cleaned_tmp += 1
        except OSError:
            pass
    return {'rotated_logs': rotated, 'cleaned_tmp': cleaned_tmp}


def check_network_reachable(host='api.wandapi.com', *, timeout_sec=1.5):
    """Zero-cost local macOS SystemConfiguration reachability check (NEVER calls paid APIs!)."""
    try:
        r = subprocess.run(
            ['/usr/sbin/scutil', '-r', str(host)],
            capture_output=True, text=True, timeout=float(timeout_sec),
        )
        out = (r.stdout or '').strip()
        reachable = ('Reachable' in out) and ('Not Reachable' not in out)
        return {'ok': True, 'reachable': reachable, 'flags': out, 'host': str(host)}
    except Exception as exc:
        return {'ok': False, 'reachable': None, 'flags': type(exc).__name__, 'host': str(host)}


def record_network_reconnect(db, offline_at, online_at):
    """Record network outage recovery window and trigger quiet GPT session re-check."""
    info = {
        'offline_at': float(offline_at),
        'online_at': float(online_at),
        'duration_sec': round(max(0.0, float(online_at) - float(offline_at)), 1),
    }
    try:
        if db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_state'").fetchone():
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO sync_state(key, value) VALUES('last_network_reconnect', ?)",
                    (json.dumps(info, ensure_ascii=False),),
                )
    except Exception:
        pass
    try:
        import draft_session as ds
        ds.notify_recovery_trigger('network_recovered', now_ts=online_at)
    except Exception:
        pass
    return info


def record_disconnect_window(db, disconnected_at, reconnected_at):
    """Record external disk disconnect/reconnect window so expired outage messages are never
    auto-replied retroactively, and notify draft_session for clean recovery."""
    info = {
        'disconnected_at': float(disconnected_at),
        'reconnected_at': float(reconnected_at),
        'duration_sec': round(max(0.0, float(reconnected_at) - float(disconnected_at)), 1),
    }
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_state'").fetchone():
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO sync_state(key, value) VALUES('last_storage_reconnect', ?)",
                    (json.dumps(info, ensure_ascii=False),),
                )
    except Exception:
        pass
    try:
        import draft_session as ds
        ds.notify_recovery_trigger('storage_reconnected', now_ts=reconnected_at)
    except Exception:
        pass
    return info
