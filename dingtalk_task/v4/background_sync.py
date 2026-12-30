import os,sys,subprocess,time,json,sqlite3,fcntl,errno,hashlib
from pathlib import Path
from unified import Store,ROOT
from config import db_path, verify_db, publish_path
import auto_sync
import build_version as BV_RT
try:
    import memory_engine as ME
except Exception:
    ME = None
try:
    import decision_engine as DE
except Exception:
    DE = None
try:
    import reply_execution as RE
except Exception:
    RE = None
try:
    import real_send_executor as RSE
except Exception:
    RSE = None
try:
    import notification_watcher as NW
except Exception:
    NW = None
try:
    import background_ops as BGO
except Exception:
    BGO = None
from discover_sessions import probe as session_probe, discover as discover_sessions, stats as discovery_stats, reconcile_discovery
from compatibility import check as compat_check, is_stale, STALE_AFTER
from sync import norm, is_time_divider_row, stable_page_digest
from config import PROFILE
import config as _cfg
HERE=Path(__file__).resolve().parent
STATE=_cfg.health_file(create_dir=False)
STOP=_cfg.stop_file(create_dir=False)
SCROLL_LOCK=_cfg.scroll_lock_file(create_dir=False)
OFFLINE_QUEUE=_cfg.offline_queue_file(create_dir=False)

# passive_reader 退出码 -> 脱敏分类（不记录聊天正文、联系人、密钥）
READER_CODES={
    1:'reader_generic_failure',
    2:'accessibility_not_trusted',
    3:'bad_arguments',
    4:'window_or_session_unverified',
    5:'window_too_small',
    6:'incomplete_bubble',
}
# 退出码 4 的细分原因：均由读取器在 stderr 以 JSON 输出，只含类别不含标题/正文。
WINDOW_REASONS={
    'app_not_running','window_not_found','window_minimized','non_chat_page','chat_area_not_found',
    'session_title_missing','session_changed','session_ambiguous','window_or_session_unverified',
}
WINDOW_HINTS={
    'incomplete_bubble':'当前聊天存在未展开或未读全的消息，暂缓入库和回复，继续监听其他来信',
    'app_not_running':'钉钉未启动',
    'window_not_found':'未找到钉钉窗口',
    'window_minimized':'钉钉窗口已最小化，恢复窗口后自动继续',
    'non_chat_page':'当前不是聊天页面',
    'chat_area_not_found':'无法定位聊天区域',
    'session_title_missing':'会话标题未核实，等待切换完成',
    'session_changed':'正在切换会话',
    'session_ambiguous':'多个候选会话窗口，无法唯一确认',
}
GAP_ACTIVE=('open','rechecking','needs_recheck','unverified','unverified_no_baseline')

from reader_error import ReaderError  # single shared class object across __main__ / imported copies

def classify_oserror(e):
    code=e.errno
    if code in (errno.EACCES,errno.EPERM):
        return 'permission_denied_filesystem'
    if code in (errno.ENOENT,errno.ENODEV,errno.EIO,errno.ESTALE):
        return 'disk_or_path_unavailable'
    if code==errno.ETIMEDOUT:
        return 'timeout'
    return 'os_error'

def sqlite_detail(e):
    m=str(e).lower()
    for key,label in (('unable to open','db_open_failed'),('readonly','db_readonly'),('read-only','db_readonly'),
                      ('locked','db_locked'),('disk i/o','db_io_error'),('authorization denied','db_authorization_denied'),
                      ('permission','db_permission_denied'),('not a database','db_not_a_database')):
        if key in m:return label
    msg=str(e).replace(str(ROOT),'<ROOT>')
    return type(e).__name__.lower()+':'+msg[:60]

def failure_payload(e):
    if isinstance(e,ReaderError):
        return e.reason,e.code,e.detail
    if isinstance(e,subprocess.TimeoutExpired):
        return 'reader_timeout',None,''
    if isinstance(e,OSError):
        return classify_oserror(e),e.errno,os.strerror(e.errno) if e.errno else ''
    if isinstance(e,sqlite3.Error):
        return 'database_error',None,sqlite_detail(e)
    if isinstance(e,ValueError):
        return 'invalid_reader_output',None,''
    if isinstance(e,json.JSONDecodeError):
        return 'invalid_reader_output',None,''
    return 'unexpected_'+type(e).__name__.lower(),None,''

def count_pending():
    """打开 Store 前只读统计全库待定位，避免把重启时的自动合并漏掉。"""
    try:
        path=db_path(PROFILE)
    except Exception:
        return None
    if not path.exists():return None
    try:
        db = _cfg.open_unified_db(path, readonly=True, timeout=2.0)
        try:
            return db.execute('select count(*) from pending').fetchone()[0]
        finally:
            db.close()
    except Exception:return None

def scrolling():
    """前台翻页/回滚期间暂停采样，避免把渲染中间态当成待定位窗口。锁定超过 30 秒自动失效。"""
    try:return time.time()-SCROLL_LOCK.stat().st_mtime<30
    except OSError:return False

def offline_queue_count(account_uuid=None):
    if not OFFLINE_QUEUE.is_file():return 0
    try:
        lines=[ln for ln in OFFLINE_QUEUE.read_text(encoding='utf-8').splitlines() if ln.strip()]
    except OSError:return 0
    if not account_uuid:
        return len(lines)
    want=str(account_uuid).strip().lower()
    cnt=0
    for ln in lines:
        try:
            obj=json.loads(ln)
            if str(obj.get('account_uuid') or '').strip().lower()==want:
                cnt+=1
        except ValueError:
            pass
    return cnt

def spool_offline(room,rows,metadata=None,*,account_uuid=None,storage_uuid=None,context_generation=None,base_root=None):
    """P0 #1: 外接盘断开期间将读取到的有效页按 (account_uuid, room, stable_digest) 去重暂存到本地 0600 队列。
    多账号模式下必须携带已核实的 account_uuid / storage_uuid / context_generation；未绑定合法账号时拒绝暂存，
    防止离线消息在重连或切换账号后跨账号串库！"""
    if not room or not rows:return False
    import account_context as _actx
    import account_guard as _aguard
    import account_registry as _areg

    ctx=_actx.current_context()
    eff_auid=str(account_uuid or (ctx.account_uuid if ctx is not None else '') or '').strip().lower()
    eff_suid=str(storage_uuid or (ctx.storage_uuid if ctx is not None else '') or '').strip().lower()
    eff_gen=context_generation if context_generation is not None else (ctx.context_generation if ctx is not None else None)

    multi_mode=False
    try:
        multi_mode=bool(ctx is not None or _areg.registry_exists(base_root))
    except Exception:
        multi_mode=bool(ctx is not None)
    if multi_mode:
        if not eff_auid or not _areg.is_valid_account_uuid(eff_auid):
            return False
        if ctx is not None:
            if ctx.account_uuid!=eff_auid or ctx.account_status!='VERIFIED' or ctx.identity_status!='verified':
                return False
            if not eff_suid:
                eff_suid=ctx.storage_uuid
        if eff_suid and not _areg.is_valid_account_uuid(eff_suid):
            return False
    elif eff_auid:
        _aguard.assert_valid_account_uuid(eff_auid)

    dig=stable_page_digest(rows)
    seen=set()
    if OFFLINE_QUEUE.is_file():
        try:
            for ln in OFFLINE_QUEUE.read_text(encoding='utf-8').splitlines():
                if not ln.strip():continue
                obj=json.loads(ln)
                seen.add((str(obj.get('account_uuid') or '').strip().lower(),obj.get('room'),obj.get('digest')))
        except (OSError,ValueError):pass
    if (eff_auid,room,dig) in seen:return False
    rec={
        'account_uuid':eff_auid,
        'storage_uuid':eff_suid,
        'context_generation':eff_gen,
        'room':room,'rows':rows,'digest':dig,'metadata':metadata or {},'spooled_at':time.time(),
    }
    fd=os.open(str(OFFLINE_QUEUE),os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)
    with os.fdopen(fd,'a',encoding='utf-8') as f:
        f.write(json.dumps(rec,ensure_ascii=False)+'\n')
    return True

def drain_offline_queue(store,*,return_report=False):
    """P0 #1: 外接盘恢复并校验通过后，仅补写严格属于当前目标账号 (account_uuid + storage_uuid) 的暂存页。
    - 严禁将其他账号或无账号标识/default 的离线暂存页写入当前账号数据库！
    - 属于其他账号的暂存页保留在队列中等待其本人核实恢复；无账号标识的脏记录被丢弃隔离。"""
    rep={'replayed':0,'skipped_foreign_account':0,'dropped_untagged':0,'remaining':0}
    if not OFFLINE_QUEUE.is_file():
        return rep if return_report else 0
    try:
        lines=[ln for ln in OFFLINE_QUEUE.read_text(encoding='utf-8').splitlines() if ln.strip()]
    except OSError:
        return rep if return_report else 0
    if not lines:
        try:OFFLINE_QUEUE.unlink()
        except OSError:pass
        return rep if return_report else 0

    import account_context as _actx
    import account_registry as _areg

    target_auid=''
    target_suid=''
    isolated_db=False
    try:
        has_meta=store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_db_metadata'").fetchone()
        if has_meta:
            mrow=store.db.execute('SELECT account_uuid, storage_uuid FROM account_db_metadata WHERE id=1').fetchone()
            if mrow and _areg.is_valid_account_uuid(mrow[0]):
                isolated_db=True
                target_auid=str(mrow[0]).strip().lower()
                target_suid=str(mrow[1] or '').strip().lower()
    except sqlite3.Error:
        pass

    cur_ctx=_actx.current_context()
    if isolated_db and cur_ctx is not None:
        if cur_ctx.account_uuid!=target_auid or cur_ctx.account_status!='VERIFIED' or cur_ctx.identity_status!='verified':
            rep['remaining']=len(lines)
            return rep if return_report else 0

    replayed=0;remaining=[]
    for ln in lines:
        try:
            rec=json.loads(ln)
            room=rec.get('room');rows=rec.get('rows');meta=rec.get('metadata') or {}
            rec_auid=str(rec.get('account_uuid') or '').strip().lower()
            rec_suid=str(rec.get('storage_uuid') or '').strip().lower()
            if isolated_db:
                if not rec_auid or not _areg.is_valid_account_uuid(rec_auid):
                    rep['dropped_untagged']+=1
                    continue
                if rec_auid!=target_auid or (rec_suid and target_suid and rec_suid!=target_suid):
                    rep['skipped_foreign_account']+=1
                    remaining.append(ln)
                    continue
            elif rec_auid and _areg.is_valid_account_uuid(rec_auid):
                # Tagged multi-account record must NEVER replay into a legacy non-isolated DB!
                rep['skipped_foreign_account']+=1
                remaining.append(ln)
                continue
            if room and rows:
                reconcile(store,room,rows,meta.get('sender_evidence'),meta.get('room_meta'))
                replayed+=1
        except (ValueError,TypeError):
            continue
        except (OSError,sqlite3.Error):
            remaining.append(ln)
    if remaining:
        tmp=OFFLINE_QUEUE.with_suffix('.tmp')
        tmp.write_text('\n'.join(remaining)+'\n',encoding='utf-8')
        os.chmod(tmp,0o600)
        tmp.replace(OFFLINE_QUEUE)
    else:
        try:OFFLINE_QUEUE.unlink()
        except OSError:pass
    rep['replayed']=replayed
    rep['remaining']=len(remaining)
    return rep if return_report else replayed

# P1-01 (Build 4029): Strictly strip PII / raw chat titles / secrets from ordinary diagnostic files!
_HEALTH_FORBIDDEN_KEYS = frozenset({
    'current_room_title', 'active_room_title', 'room_title', 'contact_name',
    'sender_name', 'body', 'draft_text', 'draft_body', 'pending_draft_text',
    'api_key', 'token', 'secret', 'password', 'authorization', 'cookie',
    'notification_title', 'notification_subtitle', 'preview_text',
    'sender_candidate', 'room_candidate', 'raw_payload_json',
})


def sanitize_health_payload(d):
    """P1-01 (Build 4029): Recursively drop forbidden PII/secret keys before persisting `.sync-health`."""
    if not isinstance(d, dict):
        return d
    out = {}
    for k, v in d.items():
        if str(k) in _HEALTH_FORBIDDEN_KEYS:
            continue
        if k=='foreground_capture_status' and isinstance(v,dict):
            v={name:v[name] for name in ('ok','reason','tick_at','restore_verified','dry_run',
                                         'mouse_restored','clipboard_unchanged') if name in v}
        if isinstance(v, dict):
            out[k] = sanitize_health_payload(v)
        else:
            out[k] = v
    return out


def _db_acct(db, explicit=None):
    import account_guard as _ag
    return _ag.resolve_db_account_id(db, explicit, allow_legacy_default=False)


def resolve_real_account_evidence(db, *, observed_self_label=None, observed_dingtalk_pid=None, window_readable=True, now_ts=None):
    """P0-03 (Build 4030) & P1-02 (Build 4033) & Phase 6 Multi-Account: Strictly separate historical
    account binding from LIVE verified identity, scoped to the DB's owning account UUID!"""
    import account_switch as _asw
    acct_id = _db_acct(db)
    try:
        _asw.guard_business_lifecycle(
            db,
            op_name='background_sync.resolve_real_account_evidence',
            require_verified=True,
            expected_account_id=acct_id,
        )
    except Exception as _lc_exc:
        return {
            'account_id': acct_id,
            'account_verified': False,
            'live_account_verified': False,
            'historical_account_binding_valid': False,
            'account_evidence_source': f'account_lifecycle_blocked:{type(_lc_exc).__name__}',
            'account_verified_at': None,
            'account_confidence': 0.0,
        }
    obs = str(observed_self_label or '').strip()
    obs_hash = hashlib.sha256(obs.encode('utf-8')).hexdigest()[:16] if obs else ''
    ts = float(now_ts if now_ts is not None else time.time())
    try:
        row = db.execute("SELECT value FROM sync_state WHERE key='verified_account_binding'").fetchone()
    except sqlite3.Error:
        row = None
    if row and row[0]:
        try:
            b = json.loads(row[0])
            if isinstance(b, dict) and b.get('verified') and str(b.get('account_id') or '').strip():
                acct_id = str(b['account_id']).strip()
                bound_hash = str(b.get('self_label_hash') or '').strip()
                bound_pid = b.get('dingtalk_pid')
                exp_ts = b.get('expires_at_ts')
                if exp_ts is not None and ts > float(exp_ts):
                    return {
                        'account_id': acct_id,
                        'account_verified': False,
                        'live_account_verified': False,
                        'historical_account_binding_valid': False,
                        'account_evidence_source': 'account_binding_expired',
                        'account_verified_at': None,
                        'account_confidence': 0.0,
                    }
                if obs_hash and bound_hash and obs_hash != bound_hash:
                    return {
                        'account_id': acct_id,
                        'account_verified': False,
                        'live_account_verified': False,
                        'historical_account_binding_valid': False,
                        'account_evidence_source': 'account_changed_reconfirm_required',
                        'account_verified_at': None,
                        'account_confidence': 0.0,
                    }
                if observed_dingtalk_pid is not None and bound_pid is not None:
                    try:
                        if int(observed_dingtalk_pid) > 0 and int(bound_pid) > 0 and int(observed_dingtalk_pid) != int(bound_pid):
                            return {
                                'account_id': acct_id,
                                'account_verified': False,
                                'live_account_verified': False,
                                'historical_account_binding_valid': True,
                                'account_evidence_source': 'account_reconfirm_required_after_app_restart',
                                'account_verified_at': None,
                                'account_confidence': 0.0,
                            }
                    except (ValueError, TypeError):
                        pass
                if not window_readable:
                    return {
                        'account_id': acct_id,
                        'account_verified': False,
                        'live_account_verified': False,
                        'historical_account_binding_valid': True,
                        'account_evidence_source': 'historical_binding_only_window_unreadable',
                        'account_verified_at': str(b.get('verified_at') or ''),
                        'account_confidence': 0.0,
                    }
                return {
                    'account_id': acct_id,
                    'account_verified': True,
                    'live_account_verified': True,
                    'historical_account_binding_valid': True,
                    'account_evidence_source': str(b.get('source') or 'user_confirmed_binding'),
                    'account_verified_at': str(b.get('verified_at') or ''),
                    'account_confidence': float(b.get('confidence') or 0.95),
                }
        except (ValueError, TypeError):
            pass
    return {
        'account_id': acct_id,
        'account_verified': False,
        'live_account_verified': False,
        'historical_account_binding_valid': False,
        'account_evidence_source': 'unverified_default_only',
        'account_verified_at': None,
        'account_confidence': 0.0,
    }


def _hash16(text):
    s = str(text or '').strip()
    return hashlib.sha256(s.encode('utf-8')).hexdigest()[:16] if s else ''


def _notify_account_reconfirm_once(new_pid, reason_zh):
    """Send at most ONE macOS desktop notification per restarted DingTalk PID when automatic
    account re-verification genuinely fails (e.g. account switched or logged out)."""
    try:
        marker = HERE / '.last-reconfirm-notified-pid'
        prev = marker.read_text().strip() if marker.is_file() else ''
        if prev == str(int(new_pid or 0)):
            return
        marker.write_text(str(int(new_pid or 0)))
        msg = str(reason_zh or '钉钉已重启，需要确认当前登录账号后恢复自动回复').replace('"', "'")
        subprocess.Popen(
            ['osascript', '-e', f'display notification "{msg}" with title "信笺助手 · 账号安全提醒"'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def refresh_account_ui_fingerprint(db, pid, *, scan_data=None):
    """Capture a strictly public-UI, hash-only fingerprint of the verified DingTalk account's
    sidebar `AXList` (self-chat `我（...）` + authorized rooms' permanent `AXIdentifier`s).
    Zero credentials, zero tokens, zero plaintext names stored."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        row = db.execute("SELECT value FROM sync_state WHERE key='verified_account_binding'").fetchone()
    except sqlite3.Error:
        return None
    if not row or not row[0]:
        return None
    try:
        b = json.loads(row[0])
    except (ValueError, TypeError):
        return None
    if not isinstance(b, dict) or not b.get('verified') or b.get('dingtalk_pid') != pid:
        return None

    scan = scan_data
    if not isinstance(scan, dict) or not scan.get('ok'):
        try:
            import native_multiroom as nmr
            scan = nmr.scan_sidebar(max_rows=120, expected_pid=pid)
        except Exception:
            return None
    if not isinstance(scan, dict) or not scan.get('ok'):
        return None
    rows = scan.get('rows') or []
    if not rows:
        return None

    by_title = {}
    self_rows = []
    for r in rows:
        t = str(r.get('title') or '').strip()
        if not t:
            continue
        by_title.setdefault(t, []).append(r)
        if t.startswith('我（') and t.endswith('）') and len(t) >= 4:
            self_rows.append(r)
        elif t.startswith('我(') and t.endswith(')') and len(t) >= 4:
            self_rows.append(r)

    fp = dict(b.get('ui_fingerprint') or {})
    if len(self_rows) == 1:
        st = str(self_rows[0].get('title') or '').strip()
        inner = st[2:-1].strip()
        sident = str(self_rows[0].get('identifier') or '').strip()
        fp['self_chat_title_hash'] = _hash16(st)
        fp['self_chat_name_hash'] = _hash16(inner)
        if sident:
            fp['self_chat_conv_id_hash'] = _hash16(sident)

    auth_map = dict(fp.get('authorized_conv_id_hashes') or {})
    direct_map = dict(fp.get('direct_conv_id_hashes') or {})
    group_map = dict(fp.get('group_conv_id_hashes') or {})
    try:
        import native_multiroom as nmr
        auth_rooms = nmr.authorized_rooms(db)
    except Exception:
        auth_rooms = {}
    for rid, info in auth_rooms.items():
        hits = by_title.get(info['title']) or []
        if len(hits) == 1:
            ident = str(hits[0].get('identifier') or '').strip()
            if ident:
                ih = _hash16(ident)
                auth_map[str(int(rid))] = ih
                if info.get('kind') == 'direct':
                    direct_map[str(int(rid))] = ih
                elif info.get('kind') == 'group':
                    group_map[str(int(rid))] = ih
    if auth_map:
        fp['authorized_conv_id_hashes'] = auth_map
    if direct_map:
        fp['direct_conv_id_hashes'] = direct_map
    if group_map:
        fp['group_conv_id_hashes'] = group_map
    if not fp.get('self_chat_title_hash') and not auth_map:
        return None
    fp['updated_at'] = time.strftime('%Y-%m-%dT%H:%M:%S')
    if fp == b.get('ui_fingerprint'):
        return fp
    b['ui_fingerprint'] = fp
    try:
        with db:
            db.execute("INSERT OR REPLACE INTO sync_state(key,value) VALUES('verified_account_binding',?)", (json.dumps(b, ensure_ascii=False),))
    except sqlite3.Error:
        return None
    return fp


def try_auto_reverify_after_restart(db, new_pid, *, page=None, scan_data=None, now_ts=None):
    """Safely auto-reverify the SAME DingTalk account after DingTalk restarts (PID change) using
    multi-factor public Accessibility UI evidence (permanent account-scoped AXIdentifier hashes +
    self-chat `我（...）` name hash + DB transcript overlap).
    HARD-REJECTS whenever a different `我（...）` self-chat is detected, binding is expired/revoked,
    or multi-factor proof is insufficient — NEVER bypasses genuine account switches!"""
    if not isinstance(new_pid, int) or new_pid <= 0:
        return {'ok': False, 'reason': 'invalid_pid'}
    ts = float(now_ts if now_ts is not None else time.time())
    cur = resolve_real_account_evidence(db, observed_dingtalk_pid=new_pid, window_readable=True, now_ts=ts)
    if cur.get('live_account_verified'):
        return {'ok': True, 'reason': 'already_verified'}
    if cur.get('account_evidence_source') != 'account_reconfirm_required_after_app_restart':
        return {'ok': False, 'reason': str(cur.get('account_evidence_source') or 'not_restart_reconfirm')}
    row = db.execute("SELECT value FROM sync_state WHERE key='verified_account_binding'").fetchone()
    if not row or not row[0]:
        return {'ok': False, 'reason': 'binding_missing'}
    try:
        b = json.loads(row[0])
    except (ValueError, TypeError):
        return {'ok': False, 'reason': 'binding_corrupt'}
    if not isinstance(b, dict) or not b.get('verified'):
        return {'ok': False, 'reason': 'binding_unverified'}
    exp_ts = b.get('expires_at_ts')
    if exp_ts is not None and ts > float(exp_ts):
        return {'ok': False, 'reason': 'account_binding_expired'}

    scan = scan_data
    if not isinstance(scan, dict) or not scan.get('ok'):
        try:
            import native_multiroom as nmr
            scan = nmr.scan_sidebar(max_rows=120, expected_pid=new_pid)
        except Exception:
            return {'ok': False, 'reason': 'sidebar_scan_failed'}
    if not isinstance(scan, dict) or not scan.get('ok'):
        return {'ok': False, 'reason': str((scan or {}).get('reason') or 'sidebar_unreadable')}
    rows = scan.get('rows') or []
    if not rows:
        return {'ok': False, 'reason': 'sidebar_empty'}

    # Collect live sidebar facts (hashes only!)
    live_ident_hashes = {_hash16(r.get('identifier')) for r in rows if str(r.get('identifier') or '').strip()}
    by_title = {}
    live_self_rows = []
    for r in rows:
        t = str(r.get('title') or '').strip()
        if not t:
            continue
        by_title.setdefault(t, []).append(r)
        if (t.startswith('我（') and t.endswith('）') and len(t) >= 4) or (t.startswith('我(') and t.endswith(')') and len(t) >= 4):
            live_self_rows.append(r)

    fp = b.get('ui_fingerprint') if isinstance(b.get('ui_fingerprint'), dict) else {}
    bound_self_title_h = str(fp.get('self_chat_title_hash') or '').strip()
    bound_self_name_h = str(fp.get('self_chat_name_hash') or '').strip()
    bound_self_conv_h = str(fp.get('self_chat_conv_id_hash') or '').strip()
    bound_auth_convs = fp.get('authorized_conv_id_hashes') if isinstance(fp.get('authorized_conv_id_hashes'), dict) else {}

    # Also collect DB self-chat hashes as fallback reference if `ui_fingerprint` hasn't been seeded yet
    db_self_title_hashes = set()
    db_self_name_hashes = set()
    try:
        for (st,) in db.execute(
            "SELECT title FROM conversations WHERE platform='dingtalk' AND account_id=? AND (title LIKE '我（%)' OR title LIKE '我（%）' OR title LIKE '我(%)')",
            (_db_acct(db),),
        ).fetchall():
            st_s = str(st or '').strip()
            if len(st_s) >= 4:
                db_self_title_hashes.add(_hash16(st_s))
                db_self_name_hashes.add(_hash16(st_s[2:-1].strip()))
    except sqlite3.Error:
        pass
    expected_self_title_hashes = ({bound_self_title_h} if bound_self_title_h else set()) | db_self_title_hashes
    expected_self_name_hashes = ({bound_self_name_h} if bound_self_name_h else set()) | db_self_name_hashes

    # HARD NEGATIVE GUARD: If live DingTalk shows a `我（...）` self-chat that contradicts our bound self-chat -> ACCOUNT SWITCHED!
    self_title_matched = False
    self_conv_matched = False
    for sr_row in live_self_rows:
        st = str(sr_row.get('title') or '').strip()
        sh = _hash16(st)
        nh = _hash16(st[2:-1].strip())
        ch = _hash16(sr_row.get('identifier'))
        if expected_self_title_hashes and (sh not in expected_self_title_hashes) and (nh not in expected_self_name_hashes):
            _notify_account_reconfirm_once(new_pid, '检测到重启后的钉钉账号与原绑定不一致，已暂停自动回复，请打开信笺助手确认账号')
            return {'ok': False, 'reason': 'account_changed_self_chat_mismatch'}
        if sh in expected_self_title_hashes or nh in expected_self_name_hashes:
            self_title_matched = True
        if bound_self_conv_h and ch and ch == bound_self_conv_h:
            self_conv_matched = True

    # Count matched permanent account-scoped DIRECT conversation IDs (in DingTalk, 1-on-1 DM
    # AXIdentifiers encode self_uid:peer_uid so they are strictly account-unique, whereas shared
    # work group AXIdentifiers can match another coworker in the same group and NEVER prove identity alone!)
    direct_convs_fp = fp.get('direct_conv_id_hashes') if isinstance(fp.get('direct_conv_id_hashes'), dict) else {}
    if not direct_convs_fp and bound_auth_convs:
        # Backward-compat with 4070 `authorized_conv_id_hashes`: filter strictly to kind='direct' rooms!
        for rid_s, conv_h in bound_auth_convs.items():
            try:
                ck = db.execute("SELECT kind FROM conversations WHERE id=?", (int(rid_s),)).fetchone()
                if ck and ck[0] == 'direct':
                    direct_convs_fp[str(rid_s)] = conv_h
            except (sqlite3.Error, ValueError, TypeError):
                pass
    matched_direct_room_ids = []
    for rid_s, conv_h in direct_convs_fp.items():
        if conv_h and conv_h in live_ident_hashes:
            try:
                matched_direct_room_ids.append(int(rid_s))
            except (ValueError, TypeError):
                pass
    matched_conv_count = len(matched_direct_room_ids)

    # Check live chat transcript overlap against our DB if `page` is available (recording room kind!)
    hist_overlap = 0
    hist_room_kind = ''
    if page and isinstance(page, tuple) and len(page) == 2:
        try:
            ov = native_overlap_info(db, page)
            hist_overlap = int(ov.get('native_overlap') or 0)
            mrid = ov.get('native_matched_room_id')
            if mrid:
                ck = db.execute("SELECT kind FROM conversations WHERE id=?", (int(mrid),)).fetchone()
                hist_room_kind = str(ck[0] or '') if ck else ''
        except Exception:
            hist_overlap = 0

    # P0-02 (Build 4071): Strict multi-factor account-unique verification rule.
    # - With persisted direct AXIdentifier fingerprint: require >=2 direct DM AXIdentifiers, OR
    #   (self_conv_matched + >=1 direct DM AXIdentifier), OR (self_title_matched + >=1 direct DM AXIdentifier + >=3 overlap).
    # - Without fingerprint (cold bootstrap): NEVER rely on room titles + group history alone!
    #   Require explicit self_title_matched (`我(...)` matching bound/DB self identity) + >=1 direct room + >=5 DIRECT DM overlap!
    verified_ok = False
    proof_mode = ''
    if direct_convs_fp or bound_self_conv_h:
        if matched_conv_count >= 2:
            verified_ok = True; proof_mode = 'multi_direct_conv_id_match'
        elif self_conv_matched and matched_conv_count >= 1:
            verified_ok = True; proof_mode = 'self_and_direct_conv_id_match'
        elif self_title_matched and matched_conv_count >= 1 and hist_overlap >= 3:
            verified_ok = True; proof_mode = 'self_title_direct_conv_and_history_match'
    else:
        try:
            import native_multiroom as nmr
            auth_rooms = nmr.authorized_rooms(db, now_ts=ts)
        except Exception:
            auth_rooms = {}
        matched_direct_titles = [
            int(rid) for rid, info in auth_rooms.items()
            if info.get('kind') == 'direct' and len(by_title.get(info['title']) or []) == 1
        ]
        if self_title_matched and len(matched_direct_titles) >= 1 and hist_room_kind == 'direct' and hist_overlap >= 5:
            verified_ok = True
            proof_mode = 'bootstrap_self_and_direct_history_match'

    if not verified_ok:
        _notify_account_reconfirm_once(new_pid, '钉钉已重启，未能自动核验登录账号，请在信笺助手中重新确认账号后恢复自动回复')
        return {
            'ok': False, 'reason': 'insufficient_restart_evidence',
            'matched_conv_count': matched_conv_count, 'self_title_matched': self_title_matched,
            'self_conv_matched': self_conv_matched, 'hist_overlap': hist_overlap,
        }

    # Multi-factor proof PASSED! Atomically rebind PID + active room test pairs + refresh UI fingerprint.
    old_pid = b.get('dingtalk_pid')
    b['dingtalk_pid'] = int(new_pid)
    b['source'] = 'auto_reverified_after_restart'
    b['last_auto_reverified_at'] = time.strftime('%Y-%m-%dT%H:%M:%S')
    b['auto_reverify_evidence'] = {
        'proof_mode': proof_mode,
        'prev_pid': old_pid,
        'new_pid': int(new_pid),
        'matched_conv_count': matched_conv_count,
        'self_title_matched': self_title_matched,
        'self_conv_matched': self_conv_matched,
        'hist_overlap': hist_overlap,
    }
    with db:
        db.execute("INSERT OR REPLACE INTO sync_state(key,value) VALUES('verified_account_binding',?)", (json.dumps(b, ensure_ascii=False),))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_test_pairs'").fetchone():
            db.execute(
                "UPDATE ack_test_pairs SET dt_pid=? WHERE grant_id IN (SELECT grant_id FROM ack_grants WHERE expires>?)",
                (int(new_pid), ts),
            )
    # Refresh & persist the full UI fingerprint under the newly verified PID
    refresh_account_ui_fingerprint(db, int(new_pid), scan_data=scan)
    try:
        import scoped_reply as _sr_rb
        _sr_rb.recover_same_pid_baselines(db, live_dt_pid=int(new_pid))
    except Exception:
        pass
    try:
        import native_multiroom as nmr
        nmr.reset_state()
    except Exception:
        pass
    try:
        import draft_session as _ds_r
        _ds_r.poll(db, dingtalk_pid=int(new_pid))
    except Exception:
        pass
    try:
        marker = HERE / '.last-reconfirm-notified-pid'
        if marker.is_file():
            marker.unlink()
    except Exception:
        pass
    return {'ok': True, 'reason': 'auto_reverified_after_restart', 'proof_mode': proof_mode, 'matched_conv_count': matched_conv_count}


def confirm_account_binding(db, *, account_id=None, self_label='', dingtalk_pid=None, source='user_confirmed_binding', confidence=0.95, expires_after_sec=None):
    """P0-03 (Build 4030) & Phase 6: Persist an explicit user/public-profile verified account binding (zero secrets)."""
    eff_acct = _db_acct(db, account_id)
    lbl = str(self_label or '').strip()
    now_t = time.time()
    rec = {
        'account_id': eff_acct,
        'verified': True,
        'source': str(source or 'user_confirmed_binding'),
        'self_label_hash': (hashlib.sha256(lbl.encode('utf-8')).hexdigest()[:16] if lbl else ''),
        'dingtalk_pid': (int(dingtalk_pid) if dingtalk_pid is not None and int(dingtalk_pid) > 0 else None),
        'verified_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
        'verified_ts': round(now_t, 2),
        'expires_at_ts': (round(now_t + float(expires_after_sec), 2) if expires_after_sec is not None else None),
        'confidence': float(confidence),
    }
    with db:
        db.execute("INSERT OR REPLACE INTO sync_state(key,value) VALUES('verified_account_binding',?)", (json.dumps(rec, ensure_ascii=False),))
    return rec


def independent_bottom_probe(expected_room_title=None):
    """P0 (逻辑增量 4061/4062): Read-only AX bottom evidence independent of DB/appended messages.

    Never fabricates trust: returns independent_bottom_evidence=True only from an actual
    AXVerticalScrollBar at bottom, or content-container bottom aligned with the chat
    viewport/toolbar bottom, and False whenever a '回到最新消息' hint is visible.
    Also reports the AX room title actually probed so callers can bind evidence to a room.
    """
    exe = HERE / 'bottom_geometry_probe'
    if not exe.exists():
        return {'ok': False, 'independent_bottom_evidence': False, 'reason': 'probe_unavailable'}
    argv = [str(exe)]
    want = str(expected_room_title or '').strip()
    if want:
        argv += ['--room-title', want]
    try:
        p = subprocess.run(argv, capture_output=True, timeout=8)
        for line in reversed(p.stdout.decode('utf-8', 'replace').splitlines()):
            s = line.strip()
            if s.startswith('{'):
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict) and 'ok' in obj:
                        if 'independent_bottom_evidence' not in obj:
                            obj['independent_bottom_evidence'] = False
                            obj.setdefault('reason', 'probe_not_ready')
                        return obj
                except (ValueError, TypeError):
                    pass
        return {'ok': False, 'independent_bottom_evidence': False, 'reason': 'probe_invalid_output'}
    except (OSError, subprocess.SubprocessError):
        return {'ok': False, 'independent_bottom_evidence': False, 'reason': 'probe_failed'}


def verify_visible_chat_bottom(db, room_id, page_rows, *, scroll_cursor=None, is_scrolling=False, independent_bottom=None):
    """P0-03 (Build 4030) + P0 (逻辑增量 4061): Genuine visible-window vs DB-latest chat
    bottom comparison with same-body disambiguation. NEVER matches a duplicate-body
    historical message as latest, and NEVER establishes bottom trust from appended rows
    without independent AX bottom evidence."""
    if room_id is None or not page_rows:
        return {
            'bottom_evidence_trusted': False,
            'in_history_browse_mode': bool(is_scrolling),
            'visible_tail_event_id': None,
            'latest_db_event_id': None,
            'bottom_verified_at': None,
            'bottom_evidence_reason': 'no_visible_rows_or_room',
            'scroll_cursor': scroll_cursor,
        }
    non_time = [r for r in page_rows if len(r) >= 4 and r[1] in ('self', 'other') and str(r[3] or '').strip()]
    has_jump_hint = any(
        ('回到最新消息' in str(r[3] or '')) or ('回到底部' in str(r[3] or ''))
        for r in page_rows if len(r) >= 4
    )
    latest_row = db.execute(
        "SELECT id, position, direction, body, message_key FROM context_events WHERE room=? ORDER BY position DESC, id DESC LIMIT 1",
        (int(room_id),),
    ).fetchone()
    latest_db_eid = int(latest_row[0]) if latest_row else None
    latest_db_pos = int(latest_row[1]) if (latest_row and latest_row[1] is not None) else None

    vis_tail_eid = None
    vis_tail_pos = None
    matched_by_key = False
    ambiguous_tail = False
    if non_time:
        last_vis = non_time[-1]
        v_key = str(last_vis[0] or '').strip() if last_vis[0] is not None else ''
        v_dir = str(last_vis[1] or '')
        v_norm = norm(str(last_vis[3] or ''))
        if v_key:
            mr = db.execute(
                "SELECT id, position FROM context_events WHERE room=? AND message_key=? ORDER BY position DESC LIMIT 1",
                (int(room_id), v_key),
            ).fetchone()
            if mr:
                vis_tail_eid, vis_tail_pos = int(mr[0]), mr[1]
                matched_by_key = True
        if vis_tail_eid is None and v_norm:
            # Fetch chronological tail (up to 80 recent rows) to detect duplicate bodies & use multi-row sequence!
            hist_desc = db.execute(
                "SELECT id, position, direction, body FROM context_events WHERE room=? ORDER BY position DESC, id DESC LIMIT 80",
                (int(room_id),),
            ).fetchall()
            hist = list(reversed(hist_desc))
            single_hits = [
                idx for idx, (cid, cpos, cdir, cbody) in enumerate(hist)
                if str(cdir or '') == v_dir and norm(str(cbody or '')) == v_norm
            ]
            if len(single_hits) == 1:
                hit_row = hist[single_hits[0]]
                vis_tail_eid, vis_tail_pos = int(hit_row[0]), hit_row[1]
            elif len(single_hits) > 1:
                # Duplicate same-body rows exist in this room! Require multi-row consecutive visible suffix match!
                vis_seq = [(str(r[1] or ''), norm(str(r[3] or ''))) for r in non_time[-4:]]
                if len(vis_seq) >= 2:
                    seq_hits = []
                    k_len = len(vis_seq)
                    for idx in single_hits:
                        if idx + 1 >= k_len:
                            cand_seq = [(str(hist[j][2] or ''), norm(str(hist[j][3] or ''))) for j in range(idx - k_len + 1, idx + 1)]
                            if cand_seq == vis_seq:
                                seq_hits.append(idx)
                    if len(seq_hits) == 1:
                        hit_row = hist[seq_hits[0]]
                        vis_tail_eid, vis_tail_pos = int(hit_row[0]), hit_row[1]
                    else:
                        ambiguous_tail = True
                else:
                    ambiguous_tail = True

    sc_val = None
    if scroll_cursor is not None:
        try:
            sc_val = float(scroll_cursor)
        except (ValueError, TypeError):
            sc_val = None

    try:
        _crow = db.execute('select title from conversations where id=?', (int(room_id),)).fetchone()
    except (sqlite3.Error, ValueError, TypeError):
        _crow = None
    expected_title = str(_crow[0] or '').strip() if _crow else ''
    # P0-02 (逻辑增量 4062): EVERY bottom verification path (main loop, background passive read,
    # cross-session read, review handoff, pre-send guard) resolves independent AX bottom evidence
    # through this single entry. No caller can silently fall back to DB-matching alone.
    ib = independent_bottom if isinstance(independent_bottom, dict) else None
    if ib is None:
        try:
            ib = independent_bottom_probe(expected_room_title=expected_title)
        except Exception:
            ib = {'ok': False, 'independent_bottom_evidence': False, 'reason': 'probe_failed'}
        if not isinstance(ib, dict):
            ib = {'ok': False, 'independent_bottom_evidence': False, 'reason': 'probe_failed'}
    ib_jump = bool(ib.get('jump_hint'))
    ib_scrolled_up = bool(ib.get('has_content_geometry') and ib.get('at_bottom_geometry') is False)
    probe_room = str(ib.get('room') or '').strip()
    probe_bound = bool(expected_title and probe_room and probe_room == expected_title)
    if ib.get('independent_bottom_evidence'):
        independent_ok = bool(not ib_jump and not ib_scrolled_up and probe_bound)
        independent_reason = str(ib.get('reason') or 'independent_bottom_probe')
        if not probe_bound and not ib_jump and not ib_scrolled_up:
            independent_reason = 'independent_probe_room_mismatch'
    else:
        independent_ok = False
        independent_reason = str(ib.get('reason') or 'no_independent_bottom_evidence')
    scrolled_up = (sc_val is not None and sc_val < 0.92) or ib_scrolled_up
    missing_both_key_and_scroll = (not matched_by_key) and (sc_val is None)
    behind_latest = (vis_tail_pos is not None and latest_db_pos is not None and int(vis_tail_pos) < int(latest_db_pos))
    matched_latest = (vis_tail_eid is not None and latest_db_eid is not None and int(vis_tail_eid) == int(latest_db_eid))
    if (behind_latest and not matched_latest and matched_by_key and independent_ok
            and vis_tail_pos is not None and _has_only_nontext_after(db, int(room_id), int(vis_tail_pos))):
        behind_latest = False
        matched_latest = True
    in_hist = bool(is_scrolling or has_jump_hint or ib_jump or scrolled_up or behind_latest)
    trusted = bool((not in_hist) and (not ambiguous_tail) and (not missing_both_key_and_scroll)
                   and matched_latest and independent_ok)

    if is_scrolling:
        reason = 'user_scrolling'
    elif has_jump_hint or ib_jump:
        reason = 'jump_to_bottom_hint_visible'
    elif scrolled_up:
        reason = 'scrolled_up_history_browse'
    elif ambiguous_tail:
        reason = 'ambiguous_same_body_tail'
    elif behind_latest:
        reason = 'visible_tail_behind_db_latest'
    elif not independent_ok:
        reason = ('independent_probe_room_mismatch'
                  if independent_reason == 'independent_probe_room_mismatch' else 'no_independent_bottom_evidence')
    elif not matched_latest:
        reason = 'visible_tail_unmatched'
    elif missing_both_key_and_scroll:
        reason = 'missing_key_and_scroll_cursor'
    else:
        reason = 'matched_visible_tail_and_db_latest'

    return {
        'bottom_evidence_trusted': trusted,
        'in_history_browse_mode': in_hist,
        'visible_tail_event_id': vis_tail_eid,
        'latest_db_event_id': latest_db_eid,
        'bottom_verified_at': (time.strftime('%Y-%m-%dT%H:%M:%S') if trusted else None),
        'bottom_evidence_reason': reason,
        'independent_bottom_evidence': independent_ok,
        'independent_bottom_reason': independent_reason,
        'scroll_cursor': (round(sc_val, 3) if sc_val is not None else None),
        'matched_by_key': matched_by_key,
        'ambiguous_tail': ambiguous_tail,
    }


import re as _re
_NATIVE_NONTEXT_RE = _re.compile(r'^\[[^\]]{1,8}\]$')


def _is_native_nontext_row(body, message_key=None, has_links=True):
    """True for bubbles that Native Cocoa AXTextArea does not render: bracketed non-text media
    placeholders ([图片]/[表情]/[语音]/[文件]) or legacy unkeyed 1-2 char orphan rows with 0 capture_links."""
    b = str(body or '').strip()
    if _NATIVE_NONTEXT_RE.match(b):
        return True
    if (not message_key) and (not has_links) and len(b) <= 2:
        return True
    return False


def _native_visible_history(db, rid, limit=100):
    """Return chronological [(id, position, direction, body, author, message_key), ...] for rows
    renderable as native Cocoa AXTextArea bubbles (skipping non-text media placeholders / orphan fragments)."""
    cols = {r[1] for r in db.execute("PRAGMA table_info(context_events)").fetchall()}
    has_key = 'message_key' in cols
    has_auth = 'author' in cols
    has_links_tbl = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='capture_links'").fetchone())
    sel_auth = 'author' if has_auth else 'NULL'
    sel_key = 'message_key' if has_key else 'NULL'
    raw = db.execute(
        f"SELECT id, position, direction, body, {sel_auth}, {sel_key} "
        f"FROM context_events WHERE room=? AND position IS NOT NULL "
        f"ORDER BY position DESC, id DESC LIMIT ?",
        (int(rid), int(limit)),
    ).fetchall()
    out = []
    for eid, pos, direction, body, author, mkey in reversed(raw):
        if direction not in ('self', 'other'):
            continue
        has_links = True
        if has_links_tbl and (not mkey) and len(str(body or '').strip()) <= 2:
            has_links = bool(db.execute("SELECT 1 FROM capture_links WHERE event_id=? LIMIT 1", (int(eid),)).fetchone())
        if _is_native_nontext_row(body, message_key=mkey, has_links=has_links):
            continue
        out.append((eid, pos, direction, body, author, mkey))
    return out


def _has_only_nontext_after(db, rid, pos, upper_pos=None):
    """True when every context_events row strictly after `pos` (and strictly before `upper_pos` if given)
    is a non-text media placeholder or unkeyed orphan row — ZERO real text messages skipped."""
    has_links_tbl = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='capture_links'").fetchone())
    if upper_pos is None:
        rows = db.execute(
            "SELECT id, direction, body, message_key FROM context_events WHERE room=? AND position>?",
            (int(rid), int(pos)),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT id, direction, body, message_key FROM context_events WHERE room=? AND position>? AND position<?",
            (int(rid), int(pos), int(upper_pos)),
        ).fetchall()
    for eid, direction, body, mkey in rows:
        if direction not in ('self', 'other'):
            continue
        has_links = True
        if has_links_tbl and (not mkey) and len(str(body or '').strip()) <= 2:
            has_links = bool(db.execute("SELECT 1 FROM capture_links WHERE event_id=? LIMIT 1", (int(eid),)).fetchone())
        if not _is_native_nontext_row(body, message_key=mkey, has_links=has_links):
            return False
    return True


def native_overlap_info(db,page):
    # A display-only match is not an authorization, a send target or a durable event key.
    title,rows=page
    rooms=db.execute('select id from conversations where title=? limit 2',(title,)).fetchall()
    if len(rooms)!=1:return {'native_overlap':0}
    rid=rooms[0][0]
    vis=[(r[1],r[3]) for r in rows if r[1] in ('self','other')]
    history=[(r[2],r[3]) for r in _native_visible_history(db,rid,limit=100)]
    n=max((k for k in range(1,min(len(vis),len(history))+1) if history[-k:]==vis[:k]),default=0)
    out={'native_overlap':n}
    # 4075 P1-2: support repeated identical short bodies (e.g. "好的", "收到") when n>=3,
    # >=2 distinct (direction, body) pairs exist, AND this exact suffix occurs UNIQUELY at history tail!
    uniq_cnt = len(set(vis[:n]))
    seq_unique_at_tail = bool(
        n >= 3 and uniq_cnt >= 2
        and not any(history[i:i+n] == vis[:n] for i in range(len(history) - n))
    )
    if n>=3 and (uniq_cnt>=3 or seq_unique_at_tail):out['native_matched_room_id']=rid
    return out


def _resolve_native_group_speaker(db, rid, sender_name):
    """Resolve a native group speaker label strictly to an existing verified human identity in this group."""
    name = str(sender_name or '').strip()
    if not name or name == '身份未确认':
        return None
    hits = db.execute(
        """SELECT i.id FROM identities i
           LEFT JOIN identity_links l ON l.identity_id=i.id
           LEFT JOIN people p ON p.id=coalesce(l.person_id, i.person)
           WHERE i.room=? AND i.sender_type='human' AND coalesce(i.auto_link_blocked,0)=0
             AND coalesce(l.person_id, i.person) IS NOT NULL
             AND (i.label=? OR i.display_name=? OR p.display_name=? OR p.name=?)""",
        (int(rid), name, name, name, name),
    ).fetchall()
    uniq = sorted({int(r[0]) for r in hits})
    return uniq[0] if len(uniq) == 1 else None


def native_authorized_fallback(db, page, meta, pid):
    """Strict opt-in anchor/append guard for explicitly authorized direct/group rooms when standard
    `native_overlap >= 3` cannot fire (e.g., short 3-row screen scrolled by 1 -> overlap=2, burst >3
    new messages while on another room, or cold re-anchor on an authorized group chat with 4+ new messages).
    NEVER authorizes unconfigured rooms, unverified accounts, scrollback pages, or unknown group speakers."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    if not isinstance(meta, dict) or meta.get('reader_path') != 'native_table' or not meta.get('read_only') or not meta.get('native_bottom'):
        return None
    expected_acct = _db_acct(db)
    acct = resolve_real_account_evidence(db, observed_dingtalk_pid=pid, window_readable=True)
    if not acct.get('live_account_verified') or acct.get('account_id') != expected_acct:
        return None
    b_row = db.execute("SELECT value FROM sync_state WHERE key='verified_account_binding'").fetchone()
    if not b_row:
        return None
    try:
        binding = json.loads(b_row[0])
    except Exception:
        return None
    if binding.get('dingtalk_pid') != pid:
        return None
    title, rows = page
    rooms = db.execute(
        "SELECT id, kind, identity_status FROM conversations WHERE title=? AND platform='dingtalk' AND account_id=? LIMIT 2",
        (title, expected_acct),
    ).fetchall()
    if len(rooms) != 1:
        return None
    rid, kind, id_status = int(rooms[0][0]), str(rooms[0][1] or ''), str(rooms[0][2] or '')
    if kind not in ('direct', 'group') or id_status not in ('confirmed', 'inferred'):
        return None
    vis_full = [r for r in rows if r[1] in ('self', 'other')]
    vis = [(r[1], r[3]) for r in vis_full]
    if len(vis) < 3 or len(set(vis)) < 2:
        return None
    if kind == 'direct':
        import personal_rules as dm, dm_modes as _dmm
        rule = dm.get(db, rid)
        if not rule or rule.get('mode') not in ('natural', 'draft') or not rule.get('author') or not rule.get('person'):
            return None
        if not _dmm.verified(db, rid, rule['person'], rule['author']):
            return None
    else:
        import group_rules as gr
        grule = gr.get(db, rid)
        if not grule or grule.get('mode') not in ('at_auto', 'all_auto', 'draft'):
            return None
        # Every visible `other` bubble in the group MUST have a uniquely resolved verified human speaker!
        for r in vis_full:
            if r[1] == 'other' and _resolve_native_group_speaker(db, rid, r[2]) is None:
                return None
    hist_full = _native_visible_history(db, rid, limit=100)
    history = [(r[2], r[3]) for r in hist_full]
    overlap = max((k for k in range(1, min(len(vis), len(history)) + 1) if history[-k:] == vis[:k]), default=0)
    if overlap >= len(vis):
        return None
    # Anti-scrollback: reject if full visible screen (or any 3-row run of the new suffix) already exists in history!
    if len(history) >= len(vis) and any(history[i:i + len(vis)] == vis for i in range(len(history) - len(vis) + 1)):
        return None
    new_part = vis[overlap:]
    if len(new_part) >= 3 and len(history) >= 3:
        for k in range(len(new_part) - 2):
            run = new_part[k:k + 3]
            if len(set(run)) >= 3 and any(history[i:i + 3] == run for i in range(len(history) - 2)):
                return None
    return rid, kind, overlap


def _append_native_rows(store, rid, kind, page, pid, ws1, overlap, *, is_reanchor=False):
    """Atomically append verified native Cocoa visible rows after `max(position)` with a `'saved'`
    snapshot + `capture_links` (linking overlapping anchor rows so `verified_natural()` passes cleanly).
    When `is_reanchor=True` (cold 0-overlap baseline), NEVER queues pre-existing rows into `native_ingest_queue`!"""
    import account_switch as _asw
    _asw.guard_business_lifecycle(
        store.db,
        op_name='background_sync.append_native_rows',
        require_verified=True,
    )
    db = store.db
    title, rows = page
    vis_full = [r for r in rows if r[1] in ('self', 'other')]
    if not vis_full or overlap >= len(vis_full):
        return 'up_to_date'
    # Require independent AX bottom proof before writing!
    ib = independent_bottom_probe(expected_room_title=title)
    if not ib.get('independent_bottom_evidence') or str(ib.get('room') or '').strip() != str(title or '').strip():
        return 'waiting_bottom'
    if ib.get('jump_hint') or (ib.get('has_content_geometry') and ib.get('at_bottom_geometry') is False):
        return 'waiting_bottom'

    # Resolve authors before entering write transaction
    self_row = db.execute(
        "SELECT id FROM identities WHERE room=? AND (person=1 OR sender_type='self') ORDER BY id LIMIT 1",
        (int(rid),),
    ).fetchone()
    self_aid = int(self_row[0]) if self_row else None
    dm_peer_aid = None
    if kind == 'direct':
        import personal_rules as dm
        rule = dm.get(db, rid)
        if not rule or not rule.get('author'):
            return 'unverified_speaker'
        dm_peer_aid = int(rule['author'])

    new_slice = vis_full[overlap:]
    resolved_authors = []
    for r in new_slice:
        if r[1] == 'self':
            if self_aid is None:
                return 'unverified_speaker'
            resolved_authors.append(self_aid)
        else:
            if kind == 'direct':
                resolved_authors.append(dm_peer_aid)
            else:
                aid = _resolve_native_group_speaker(db, rid, r[2])
                if aid is None:
                    return 'unverified_speaker'
                resolved_authors.append(aid)

    hist_full = _native_visible_history(db, rid, limit=100)
    if overlap > 0:
        if len(hist_full) < overlap or [(r[2], r[3]) for r in hist_full[-overlap:]] != [(r[1], r[3]) for r in vis_full[:overlap]]:
            return 'page_changed'
    anchor_events = hist_full[-overlap:] if overlap > 0 else []

    from sync import digest_rows
    now_ts = time.time()
    base_dig = digest_rows(rows)
    dig = base_dig
    if db.execute("SELECT 1 FROM snapshots WHERE room=? AND digest=?", (int(rid), dig)).fetchone():
        dig = hashlib.sha256(f"{base_dig}:{now_ts:.6f}".encode()).hexdigest()

    new_other_ids = []
    new_other_details = []
    new_all_ids = []
    import native_reply as _nr_q
    if not is_reanchor:
        _nr_q.install_ingest_queue(db)
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            cur_max_pos = db.execute("SELECT coalesce(max(position), -1) FROM events WHERE room=?", (int(rid),)).fetchone()[0]
            next_pos = int(cur_max_pos) + 1
            snap_note = 'native_authorized_reanchor' if is_reanchor else 'native_authorized_append'
            snap_id = db.execute(
                "INSERT INTO snapshots(room, digest, batch, source, status, resolved_at, note) VALUES(?,?,?,?, 'saved', datetime('now'), ?)",
                (int(rid), dig, json.dumps(rows, ensure_ascii=False), 'history', snap_note),
            ).lastrowid
            row_idx = 0
            for a_ev in anchor_events:
                db.execute(
                    "INSERT OR IGNORE INTO capture_links(snapshot_id, event_id, row_index, method) VALUES(?,?,?,?)",
                    (int(snap_id), int(a_ev[0]), row_idx, 'native_anchor'),
                )
                row_idx += 1
            for r, aid in zip(new_slice, resolved_authors):
                direction, body, stamp = r[1], str(r[3] or ''), r[4]
                eid = db.execute(
                    """INSERT INTO events(room, author, direction, body, raw_body, sent_at, captured_at, position, source, message_key, eligible)
                       VALUES(?,?,?,?,?,?,datetime('now'),?,'snapshot',NULL,0)""",
                    (int(rid), int(aid), direction, body, body, stamp, next_pos),
                ).lastrowid
                db.execute(
                    "UPDATE events SET message_key=? WHERE id=? AND room=?",
                    (f'local-ax:{int(rid)}:{int(eid)}', int(eid), int(rid)),
                )
                db.execute(
                    "INSERT OR IGNORE INTO capture_links(snapshot_id, event_id, row_index, method) VALUES(?,?,?,?)",
                    (int(snap_id), int(eid), row_idx, 'native_reanchor' if is_reanchor else 'native_append'),
                )
                new_all_ids.append(int(eid))
                if direction == 'other':
                    new_other_ids.append(int(eid))
                    new_other_details.append((int(eid), int(aid), body))
                next_pos += 1
                row_idx += 1
            # P0-01 (Build 4071): Atomic single-transaction durability! Never swallow queue write errors;
            # any sqlite3.Error here rolls back snapshots/events/capture_links cleanly as one unit.
            if (not is_reanchor) and new_other_ids and 1 <= len(new_all_ids) <= 10:
                _nr_q.record_live_ingest(
                    db, int(rid), new_other_ids,
                    dingtalk_pid=pid, window_number=int(ws1.get('number') or 0),
                    source_kind='live_native_new', captured_at_ts=now_ts,
                )
    except sqlite3.Error:
        return 'queue_write_failed'
    if (not is_reanchor) and kind == 'group' and any('\ufffc' in b for _, _, b in new_other_details):
        try:
            import group_rules as _gr_m
            _gr_m.resolve_native_group_mentions(db, int(rid), title, new_other_details, pid=pid)
        except Exception as _gm_exc:
            try:
                import group_rules as _gr_m2
                _gr_m2._record_mention_diag(room_id=int(rid), matched=0, attempts=0, reason='exc:' + type(_gm_exc).__name__)
            except Exception:
                pass
    try:
        import contacts as _ct
        _ct.rebuild_message_relations(db, room_id=int(rid))
    except Exception:
        pass
    try:
        store.t.bump_history_version()
    except Exception:
        pass
    return 'reanchored' if is_reanchor else 'stored'


def native_history_guard(db,page,pid):
    if not isinstance(pid,int) or pid<=0:return None
    expected_acct=_db_acct(db)
    acct=resolve_real_account_evidence(db,observed_dingtalk_pid=pid,window_readable=True)
    if not acct.get('live_account_verified') or acct.get('account_id')!=expected_acct:return None
    binding=json.loads(db.execute("select value from sync_state where key='verified_account_binding'").fetchone()[0])
    if binding.get('dingtalk_pid')!=pid:return None
    info=native_overlap_info(db,page)
    rid=info.get('native_matched_room_id')
    if not rid:return None
    target=db.execute(
        "select kind from conversations where id=? and kind in ('direct','group') and platform='dingtalk' and account_id=?",
        (rid,expected_acct),
    ).fetchone()
    if not target:return None
    if target[0]=='group':
        # Group chats strictly require explicit group_auto_rules opt-in.
        has_grule=bool(
            db.execute("SELECT 1 FROM sqlite_master WHERE name='group_auto_rules'").fetchone()
            and db.execute("SELECT 1 FROM group_auto_rules WHERE room=? AND mode IN ('at_auto','all_auto','draft','listen')", (rid,)).fetchone()
        )
        if not has_grule:
            return None
    return rid,info['native_overlap']


_NON_CONTACT_TITLE_HINTS = (
    '机器人', 'AI小钉', '智能群助手', '办公助手', '工作通知', '系统通知',
    '文件传输助手', '钉钉运动', '钉钉小蜜', '钉钉团队', '服务窗', '推送通知',
    '审批', '考勤', '日程提醒', '邮箱', 'DING', '消息通知', '小助手',
)
_GROUP_ONLY_SUFFIXES = ('通知群', '公告群', '机器人群')
_REGISTER_SKIP_CACHE = {}  # (pid, title) -> expires_monotonic


def register_new_native_conversation(root, page, meta, pid, *, scan_fn=None, bottom_probe_fn=None):
    """Safely auto-register a brand-new DingTalk contact (DM) or group chat when the user
    explicitly opens it in Native Cocoa DingTalk, so it immediately appears in the workbench's
    「私聊联系人」/「群聊」lists without requiring manual DB/script steps.

    Strict invariants:
    1. Only runs when live account is verified, same DingTalk PID, single bound chat window,
       read-only native bottom is independently confirmed, and sidebar shows a UNIQUE selected
       row matching BOTH `selected_title` and `header_title`.
    2. Strictly rejects self-chat (`我(...)`), bots, system notices, and homonymous titles.
    3. Saves initial visible messages strictly as a baseline snapshot (`method='native_initial_register'`),
       with ZERO `native_ingest_queue` entries and ZERO auto-reply/GPT permissions enabled —
       NEVER triggers back-replies to pre-existing messages!
    4. All DB rows (`conversations`, `people`, `identities`, `identity_links`, `snapshots`,
       `events`, `capture_links`) are written atomically inside one `BEGIN IMMEDIATE` transaction."""
    if not isinstance(pid, int) or pid <= 0:
        return {'ok': False, 'status': 'invalid_pid'}
    if not isinstance(meta, dict) or meta.get('reader_path') != 'native_table' or not meta.get('read_only') or not meta.get('native_bottom'):
        return {'ok': False, 'status': 'unverified_reader'}
    title, rows = page
    title = str(title or '').strip()
    if not title or len(title) > 64 or '未核实' in title:
        return {'ok': False, 'status': 'invalid_title'}
    vis_full = [r for r in (rows or []) if len(r) >= 5 and r[1] in ('self', 'other')]
    if not vis_full:
        return {'ok': False, 'status': 'no_visible_messages'}

    ws1 = window_state()
    # 4074 P0-01: auxiliary DingTalk windows must not block registration; only the
    # number of REAL chat windows matters (window_probe already classifies them).
    if (not ws1.get('ok') or ws1.get('dingtalk_pid') != pid
            or ws1.get('chat_window_count') != 1
            or ws1.get('window_bound') is False):
        return {'ok': False, 'status': 'window_not_ready'}

    m2 = {}
    if (read(m2, allow_native=True) != page or m2.get('reader_path') != 'native_table'
            or not m2.get('read_only') or not m2.get('native_bottom')
            or window_state().get('dingtalk_pid') != pid):
        return {'ok': False, 'status': 'page_changed'}

    probe = bottom_probe_fn if bottom_probe_fn is not None else independent_bottom_probe
    ib = probe(expected_room_title=title)
    if (not isinstance(ib, dict) or not ib.get('independent_bottom_evidence')
            or str(ib.get('room') or '').strip() != title
            or ib.get('jump_hint')
            or (ib.get('has_content_geometry') and ib.get('at_bottom_geometry') is False)):
        return {'ok': False, 'status': 'waiting_bottom'}

    if scan_fn is None:
        import native_multiroom as _nmr_reg
        scan = _nmr_reg.scan_sidebar(max_rows=150, expected_pid=pid)
    else:
        scan = scan_fn(max_rows=150, expected_pid=pid)
    if not isinstance(scan, dict) or not scan.get('ok'):
        return {'ok': False, 'status': 'sidebar_unavailable'}
    if str(scan.get('selected_title') or '').strip() != title:
        return {'ok': False, 'status': 'sidebar_selection_mismatch'}
    hdr_t = str(scan.get('header_title') or '').strip()
    if hdr_t and hdr_t != title:
        return {'ok': False, 'status': 'header_title_mismatch'}

    srows = scan.get('rows') if isinstance(scan.get('rows'), list) else []
    title_hits = [r for r in srows if isinstance(r, dict) and str(r.get('title') or '').strip() == title]
    sel_hits = [r for r in title_hits if r.get('selected')]
    if len(sel_hits) != 1 or len(title_hits) != 1:
        return {'ok': False, 'status': 'ambiguous_sidebar_title'}
    sel_ident = str(sel_hits[0].get('identifier') or '').strip()

    from sync import BOT_MARKS, digest_rows, plausible_sender_label
    has_group_speaker = any(r[1] == 'other' and str(r[2] or '').strip() not in ('', '身份未确认') for r in vis_full)
    is_cid_group = sel_ident.startswith('cid')
    is_dm_ident = bool(':' in sel_ident and len(sel_ident) >= 8 and not is_cid_group)

    store = Store(root, PROFILE)
    try:
        db = store.db
        expected_acct = _db_acct(db)
        acct = resolve_real_account_evidence(db, observed_dingtalk_pid=pid, window_readable=True)
        if not acct.get('live_account_verified') or acct.get('account_id') != expected_acct:
            return {'ok': False, 'status': 'account_unverified'}
        b_row = db.execute("SELECT value FROM sync_state WHERE key='verified_account_binding'").fetchone()
        if not b_row:
            return {'ok': False, 'status': 'account_unverified'}
        try:
            binding = json.loads(b_row[0])
        except Exception:
            return {'ok': False, 'status': 'account_unverified'}
        if binding.get('dingtalk_pid') != pid:
            return {'ok': False, 'status': 'pid_mismatch'}

        if db.execute(
            "SELECT 1 FROM conversations WHERE title=? AND platform='dingtalk' AND account_id=? LIMIT 1",
            (title, expected_acct),
        ).fetchone():
            return {'ok': False, 'status': 'already_exists'}

        # Reject self-chat (e.g. `我（姓名）` or exact self person name)
        self_names = set()
        sp = db.execute("SELECT name, display_name FROM people WHERE id=1").fetchone()
        if sp:
            for nm in sp:
                if nm and str(nm).strip():
                    self_names.add(str(nm).strip())
        if title in self_names or title == '我' or title.startswith(('我（', '我(')):
            return {'ok': False, 'status': 'skipped_self_chat'}

        # Classify group vs direct vs non-contact
        if is_cid_group or has_group_speaker:
            if (not is_cid_group) and any(h in title for h in ('工作通知', '系统通知', '服务窗', '文件传输助手', '钉钉小蜜', '办公助手')):
                return {'ok': False, 'status': 'skipped_non_contact'}
            kind = 'group'
            kind_conf = 'confirmed' if is_cid_group else 'inferred'
            kind_ev = 'native_cid_and_speakers' if (is_cid_group and has_group_speaker) else ('native_cid_identifier' if is_cid_group else 'native_group_speakers')
        else:
            if (any(h in title for h in _NON_CONTACT_TITLE_HINTS)
                    or any(m in title for m in BOT_MARKS)
                    or title.endswith(('群', '小组', '团队', '通知', '助手'))
                    or not plausible_sender_label(title)):
                return {'ok': False, 'status': 'skipped_non_contact'}
            if not is_dm_ident and sel_ident:
                # Non-empty identifier that is neither cid* nor uid:uid -> likely service/app channel, do not misregister as DM
                return {'ok': False, 'status': 'skipped_non_contact'}
            kind = 'direct'
            kind_conf = 'confirmed' if is_dm_ident else 'inferred'
            kind_ev = 'native_dm_identifier' if is_dm_ident else 'native_dm_single_peer'

        now_iso = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())
        src_hash = hashlib.sha256((sel_ident or title).encode('utf-8')).hexdigest()[:16]
        source_key = f'native:{kind}:{src_hash}'
        dig = digest_rows(rows)

        try:
            with db:
                db.execute('BEGIN IMMEDIATE')
                if db.execute(
                    "SELECT 1 FROM conversations WHERE title=? AND platform='dingtalk' AND account_id=? LIMIT 1",
                    (title, expected_acct),
                ).fetchone():
                    return {'ok': False, 'status': 'already_exists'}
                if db.execute("SELECT 1 FROM conversations WHERE source_key=? LIMIT 1", (source_key,)).fetchone():
                    source_key = f'native:{kind}:{src_hash}:{int(time.time())}'
                rid = db.execute(
                    """INSERT INTO conversations(
                        title, source_key, kind, kind_confidence, kind_evidence,
                        platform, account_id, identity_status, identity_confidence, identity_evidence
                    ) VALUES(?,?,?,?,?,'dingtalk',?,'inferred',0.8,?)""",
                    (title, source_key, kind, kind_conf, kind_ev, expected_acct, 'native_initial_register'),
                ).lastrowid
                rid = int(rid)
                self_aid = int(db.execute(
                    """INSERT INTO identities(
                        room, label, person, sender_type, confidence, last_seen,
                        platform, account_id, first_seen, source_origin, manual_state, auto_link_blocked
                    ) VALUES(?,'',1,'self',1.0,?,'dingtalk',?,?,'collected','normal',0)""",
                    (rid, now_iso, expected_acct, now_iso),
                ).lastrowid)

                peer_aid = None
                peer_pid = None
                speaker_aids = {}
                import identity_policy as _ipol
                if kind == 'direct':
                    # 4074 P1-05: evidence-graded linking. A unique NAME alone must NOT reuse
                    # an existing person (that silently claims name+avatar evidence we lack).
                    self_uid = str((db.execute("SELECT stable_user_id FROM people WHERE id=1").fetchone() or ('',))[0] or '')
                    uid_parts = [p.strip() for p in sel_ident.split(':') if p.strip()]
                    peer_stable = ''
                    if is_dm_ident and len(uid_parts) == 2 and self_uid and self_uid in uid_parts:
                        peer_stable = uid_parts[1] if uid_parts[0] == self_uid else uid_parts[0]
                    cands = _ipol.candidate_rows(db, name=title, kind='human', direct_only=True, account_id=expected_acct)
                    verdict = _ipol.grade(stable_user_id=peer_stable, name=title,
                                          avatar_hash='', organization='', candidates=cands)
                    if verdict['action'] == 'auto_link' and verdict['person_id']:
                        peer_pid = int(verdict['person_id'])
                        db.execute("UPDATE people SET last_seen=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (now_iso, peer_pid))
                    else:
                        peer_pid = int(db.execute(
                            """INSERT INTO people(
                                name, display_name, kind, source, platform, account_id,
                                identity_status, confidence, first_seen, last_seen
                            ) VALUES(?,?,'human','native_register','dingtalk',?,?,?,?,?)""",
                            (title, title, expected_acct,
                             'verified' if verdict['level'] == _ipol.LEVEL_A else 'unverified',
                             float(verdict['confidence']), now_iso, now_iso),
                        ).lastrowid)
                        if peer_stable:
                            db.execute("UPDATE people SET stable_user_id=? WHERE id=?", (peer_stable, peer_pid))
                    peer_aid = int(db.execute(
                        """INSERT INTO identities(
                            room, label, display_name, person, sender_type, confidence,
                            last_seen, platform, account_id, first_seen, source_origin, manual_state, auto_link_blocked
                        ) VALUES(?,?,?,?,'human',0.8,?,'dingtalk',?,?,'collected','normal',?)""",
                        (rid, title, title, peer_pid, now_iso, expected_acct, now_iso, int(verdict['auto_link_blocked'])),
                    ).lastrowid)
                    db.execute(
                        """INSERT INTO identity_links(identity_id, person_id, level, link_source, confidence, evidence)
                           VALUES(?,?,?,?,?,?)""",
                        _ipol.link_row(peer_aid, peer_pid, verdict),
                    )
                else:
                    # Group chat: register visible confirmed speakers into identities + identity_links
                    seen_speakers = []
                    for r in vis_full:
                        if r[1] != 'other':
                            continue
                        sname = str(r[2] or '').strip()
                        if sname and sname not in speaker_aids and sname != '身份未确认' and plausible_sender_label(sname):
                            seen_speakers.append(sname)
                            speaker_aids[sname] = None
                    for sname in seen_speakers:
                        is_bot = any(m in sname for m in BOT_MARKS)
                        pkind = 'bot' if is_bot else 'human'
                        stype = 'bot' if is_bot else 'human'
                        # 4074 P1-05: native AX rows carry no avatar hash for group speakers,
                        # so a same-name person from another room is NOT auto-linked.
                        cands = _ipol.candidate_rows(db, name=sname, kind=pkind, account_id=expected_acct)
                        verdict = _ipol.grade(name=sname, candidates=cands)
                        if verdict['action'] == 'auto_link' and verdict['person_id']:
                            spid = int(verdict['person_id'])
                            db.execute("UPDATE people SET last_seen=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (now_iso, spid))
                        else:
                            spid = int(db.execute(
                                """INSERT INTO people(
                                    name, display_name, kind, source, platform, account_id,
                                    identity_status, confidence, first_seen, last_seen
                                ) VALUES(?,?,?,'native_register','dingtalk',?,?,?,?,?)""",
                                (sname, sname, pkind, expected_acct, 'bot' if is_bot else 'unverified',
                                 float(verdict['confidence']), now_iso, now_iso),
                            ).lastrowid)
                        said = int(db.execute(
                            """INSERT INTO identities(
                                room, label, display_name, person, sender_type, confidence,
                                last_seen, platform, account_id, first_seen, source_origin, manual_state, auto_link_blocked
                            ) VALUES(?,?,?,?,?,0.8,?,'dingtalk',?,?,'collected','normal',?)""",
                            (rid, sname, sname, spid, stype, now_iso, expected_acct, now_iso, int(verdict['auto_link_blocked'])),
                        ).lastrowid)
                        db.execute(
                            """INSERT INTO identity_links(identity_id, person_id, level, link_source, confidence, evidence)
                               VALUES(?,?,?,?,?,?)""",
                            _ipol.link_row(said, spid, verdict),
                        )
                        speaker_aids[sname] = said

                snap_id = int(db.execute(
                    """INSERT INTO snapshots(room, digest, batch, source, status, resolved_at, note)
                       VALUES(?,?,?,'history','saved',datetime('now'),'native_initial_register')""",
                    (rid, dig, json.dumps(rows, ensure_ascii=False)),
                ).lastrowid)
                for idx, r in enumerate(vis_full):
                    direction, sname, body, stamp = r[1], str(r[2] or '').strip(), str(r[3] or ''), r[4]
                    if direction == 'self':
                        aid = self_aid
                    elif kind == 'direct':
                        aid = peer_aid
                    else:
                        aid = speaker_aids.get(sname)
                    eid = int(db.execute(
                        """INSERT INTO events(room, author, direction, body, raw_body, sent_at, captured_at, position, source, message_key, eligible)
                           VALUES(?,?,?,?,?,?,datetime('now'),?,'snapshot',NULL,0)""",
                        (rid, aid, direction, body, body, stamp, idx),
                    ).lastrowid)
                    db.execute(
                        "UPDATE events SET message_key=? WHERE id=? AND room=?",
                        (f'local-ax:{rid}:{eid}', eid, rid),
                    )
                    db.execute(
                        "INSERT INTO capture_links(snapshot_id, event_id, row_index, method) VALUES(?,?,?,'native_initial_register')",
                        (snap_id, eid, idx),
                    )
        except sqlite3.Error as exc:
            return {'ok': False, 'status': 'db_error:' + type(exc).__name__}

        try:
            import contacts as _ct_reg
            _ct_reg.rebuild_message_relations(db, room_id=rid)
        except Exception:
            pass
        if sel_ident:
            try:
                import native_multiroom as _nmr_id
                _nmr_id.record_stable_identifier(db, rid, sel_ident, kind=kind, source='native_initial_register')
            except Exception:
                pass
        try:
            store.t.bump_history_version()
        except Exception:
            pass
        return {'ok': True, 'status': 'registered', 'room_id': rid, 'kind': kind, 'person_id': peer_pid, 'saved_events': len(vis_full)}
    finally:
        store.close()


def save_native_history(root,page,meta,pid,*,allow_authorized_fallback=False):
    # History storage + durable P0-04 live-ingest journaling (never sends or grants authority).
    if meta.get('reader_path')!='native_table' or not meta.get('read_only'):return 'unverified_reader'
    ws1=window_state()
    if not pid or ws1.get('dingtalk_pid')!=pid:return 'process_changed'
    m2={}
    if (read(m2,allow_native=True)!=page or m2.get('reader_path')!='native_table'
            or not m2.get('read_only') or window_state().get('dingtalk_pid')!=pid):return 'page_changed'
    store=Store(root,PROFILE)
    try:
        checked=native_history_guard(store.db,page,pid)
        if not checked:
            if not allow_authorized_fallback:
                return 'unverified_history'
            fb=native_authorized_fallback(store.db,page,m2,pid)
            if not fb:
                return 'unverified_history'
            rid_fb,kind_fb,ov_fb=fb
            return _append_native_rows(store,rid_fb,kind_fb,page,pid,ws1,ov_fb,is_reanchor=(ov_fb==0))
        rid,n=checked
        vis_count=sum(r[1] in ('self','other') for r in page[1])
        if n==vis_count:return 'up_to_date'
        # If context_events has trailing non-text media/orphan rows after our matched text tail (e.g. [表情] in Room 4),
        # or for group chats with native AX speaker names, use atomic verified native append directly!
        hist_vis=_native_visible_history(store.db,rid,limit=100)
        cinfo=store.db.execute("SELECT kind FROM conversations WHERE id=?", (rid,)).fetchone()
        rkind=cinfo[0] if cinfo else 'direct'
        raw_tail_pos=store.db.execute("SELECT max(position) FROM context_events WHERE room=? AND position IS NOT NULL",(rid,)).fetchone()[0]
        has_nontext_tail=bool(hist_vis and raw_tail_pos is not None and int(raw_tail_pos)>int(hist_vis[-1][1]))
        if has_nontext_tail or rkind=='group':
            if native_authorized_fallback(store.db,page,m2,pid):
                return _append_native_rows(store,rid,rkind,page,pid,ws1,n,is_reanchor=False)
        pre=store.db.execute(
            "SELECT coalesce(max(id),0), max(position) FROM context_events WHERE room=? AND position IS NOT NULL",
            (rid,),
        ).fetchone()
        pre_max_id=int(pre[0] or 0) if pre else 0
        pre_max_pos=int(pre[1]) if (pre and pre[1] is not None) else -1
        # P0-01 (Build 4071): Ensure queue table exists BEFORE the ingest transaction, then execute
        # `record_live_ingest()` INSIDE `Timeline.ingest()`'s single `BEGIN IMMEDIATE` transaction via
        # `post_ingest_hook`. Any sqlite3.Error rolls back BOTH event persistence AND queue write atomically
        # so messages are NEVER half-saved without a durable reply task!
        import native_reply as _nr_q
        _nr_q.install_ingest_queue(store.db)
        _hook_state = {'overlap_ok': False, 'new_other_details': []}
        def _atomic_ingest_queue_hook(tx_db, ingested_rid, _result):
            if ingested_rid != rid:
                return
            after_tx = native_overlap_info(tx_db, page)
            if after_tx.get('native_overlap') != vis_count:
                return
            _hook_state['overlap_ok'] = True
            if pre_max_id > 0 and pre_max_pos >= 0 and meta.get('native_bottom') and m2.get('native_bottom'):
                new_rows = tx_db.execute(
                    "SELECT id, position, direction, author, coalesce(body,'') FROM context_events WHERE room=? AND id>? AND position>? ORDER BY position ASC, id ASC",
                    (rid, pre_max_id, pre_max_pos),
                ).fetchall()
                if 1 <= len(new_rows) <= 10 and new_rows[0][1] == pre_max_pos + 1 and all(
                    b[1] == a[1] + 1 for a, b in zip(new_rows, new_rows[1:])
                ):
                    new_other_ids = [int(r[0]) for r in new_rows if r[2] == 'other']
                    _hook_state['new_other_details'] = [
                        (int(r[0]), int(r[3]), str(r[4] or ''))
                        for r in new_rows if r[2] == 'other' and r[3] is not None
                    ]
                    if new_other_ids:
                        _nr_q.record_live_ingest(
                            tx_db, rid, new_other_ids,
                            dingtalk_pid=pid, window_number=int(ws1.get('number') or 0),
                            source_kind='live_native_new', captured_at_ts=time.time(),
                        )
        try:
            store.put(page[0],page[1],mode='history',evidence=m2.get('sender_evidence'),
                      room_meta=m2.get('room_meta'),expected_room_id=rid,
                      post_ingest_hook=_atomic_ingest_queue_hook)
        except sqlite3.Error:
            return 'queue_write_failed'
        if store.last_room_id!=rid:return 'room_changed'
        if rkind == 'group' and any('\ufffc' in b for _, _, b in _hook_state['new_other_details']):
            try:
                import group_rules as _gr_m
                _gr_m.resolve_native_group_mentions(store.db, int(rid), page[0], _hook_state['new_other_details'], pid=pid)
            except Exception as _gm_exc:
                try:
                    import group_rules as _gr_m2
                    _gr_m2._record_mention_diag(room_id=int(rid), matched=0, attempts=0, reason='exc:' + type(_gm_exc).__name__)
                except Exception:
                    pass
        if not _hook_state['overlap_ok']:
            after=native_overlap_info(store.db,page)
            if after.get('native_overlap')!=vis_count:
                return 'pending'
        return 'stored'
    finally:
        store.close()


def read(metadata=None, *, allow_native=False):
    try:
        cmd=[str(HERE/'passive_reader')]
        if allow_native and metadata is not None:
            cmd.append('--native-readonly')
        p=subprocess.run(cmd,capture_output=True,timeout=15)
    except subprocess.TimeoutExpired:
        raise ReaderError('reader_timeout')
    except OSError as e:
        raise ReaderError(classify_oserror(e),e.errno)
    if p.returncode:
        reason=READER_CODES.get(p.returncode,'reader_exit_'+str(p.returncode))
        detail=''
        if p.returncode==4:
            # passive_reader 可能先输出若干诊断行，最后一行才是 JSON {"stage":"..."}。
            for line in reversed(p.stderr.decode('utf-8','replace').splitlines()):
                s=line.strip()
                if not s.startswith('{'):continue
                try:
                    obj=json.loads(s)
                    stage=obj.get('stage')
                    if stage in WINDOW_REASONS:
                        reason=stage;detail='stage='+stage+((' '+str(obj.get('diag'))) if obj.get('diag') else '')
                        break
                except (ValueError,AttributeError,TypeError):
                    pass
        raise ReaderError(reason,p.returncode,detail)
    try:
        out=json.loads(p.stdout)
        room,rows=out[0],out[1]
        if metadata is not None:
            if len(out)>3:metadata['scroll_cursor']=out[3]
            if len(out)>4 and isinstance(out[4],dict):metadata.update(out[4])
    except Exception:
        raise ReaderError('invalid_reader_output',0)
    if not room or '未核实' in room:
        raise ReaderError('session_unverified',0)
    if not rows:
        raise ReaderError('no_rows_in_window',0)
    return room,rows

def window_state():
    exe=HERE/'window_probe'
    if not exe.exists():return {'ok':False,'state':'probe_unavailable'}
    try:
        p=subprocess.run([str(exe)],capture_output=True,timeout=6)
        return json.loads(p.stdout) if p.stdout.strip() else {'ok':False,'state':'empty'}
    except (OSError,subprocess.SubprocessError,json.JSONDecodeError):
        return {'ok':False,'state':'probe_failed'}

# ---------- 同步缺口：按会话独立记录，只在有证据时结束 ----------
def _gap_db():
    con=_cfg.open_unified_db(db_path(PROFILE), readonly=False, timeout=2.0)
    con.execute('create table if not exists sync_gaps(id integer primary key,room integer,room_hash text,started_at real not null,last_trusted_position integer,last_trusted_event_id integer,last_trusted_key text,state text not null default \'open\',reason text,evidence text,resolved_at real,updated_at real)')
    return con

def open_gap(room_title,reason,verified_id=None):
    try:
        if not db_path(PROFILE).is_file():return
        con=_gap_db()
    except Exception:return
    try:
        room_id=None;room_hash=None
        if room_title:
            room_hash=hashlib.sha256(room_title.encode()).hexdigest()[:16]
            r=(verified_id,) if verified_id else con.execute('select min(id) from conversations where title=? having count(*)=1',(room_title,)).fetchone()
            room_id=r[0] if r else None
        trusted=con.execute('select id,position,message_key from context_events where room=? order by position desc,id desc limit 1',(room_id,)).fetchone() if room_id is not None else None
        q="select id from sync_gaps where state not in ('resolved') and "+('room=?' if room_id is not None else 'room is null')
        args=(room_id,) if room_id is not None else ()
        old=con.execute(q+' order by id desc limit 1',args).fetchone()
        now=time.time()
        if old:
            con.execute("update sync_gaps set reason=?,state='open',updated_at=? where id=?",(reason,now,old[0]))
        else:
            con.execute("insert into sync_gaps(room,room_hash,started_at,last_trusted_position,last_trusted_event_id,last_trusted_key,state,reason,updated_at) values(?,?,?,?,?,?,?,?,?)",
                        (room_id,room_hash,now,trusted[1] if trusted else None,trusted[0] if trusted else None,trusted[2] if trusted else None,'open',reason,now))
        con.commit()
    except sqlite3.Error:
        pass
    finally:
        con.close()

def active_gap_count():
    try:
        con=_cfg.open_unified_db(db_path(PROFILE), readonly=True, timeout=1.0)
        try:
            if not con.execute("select 1 from sqlite_master where type='table' and name='sync_gaps'").fetchone():return 0
            return con.execute("select count(*) from sync_gaps where state not in ('resolved')").fetchone()[0]
        finally:con.close()
    except Exception:return 0

def reviewed_overlap(db,room,teid,rows):
    # A quarantined control cannot anchor a gap. Keep its original ID for audit.
    pos=db.execute("""select e.position from events e join event_review r on r.event_id=e.id
        where e.room=? and e.id=? and r.kind in ('control_review','control','sequence_review','duplicate')""",(room,teid)).fetchone()
    if not pos:return False,'trusted_event_missing'
    # 若当前实时窗口已采集到 >=2 个与本会话 context_events 精确匹配的稳定 message_key，则足以证明已恢复可靠重叠。
    has_ex=any(r and len(r)>=2 and r[1]=='time' for r in rows)
    live_keys=[r[0] for r in rows if r and r[0] and not is_time_divider_row(r,has_explicit_time=has_ex)]
    if len(live_keys)>=2:
        matched_keys=db.execute("select count(*) from context_events where room=? and message_key in (%s)"%','.join('?'*len(live_keys)),(room,*live_keys)).fetchone()[0]
        if matched_keys>=2:
            return True,'verified_key_overlap_after_quarantined_control'
    tail=db.execute('select id,body,direction from context_events where room=? and position<? order by position desc limit 3',(room,pos[0])).fetchall()[::-1]
    if len(tail)<3:return False,'insufficient_prior_context'
    seq=[(norm(body),d) for _,body,d in tail]
    live=[(norm(r[3]),r[1]) for r in rows if not is_time_divider_row(r,has_explicit_time=has_ex)]
    history=[(norm(body),d) for body,d in db.execute('select body,direction from context_events where room=? order by position',(room,))]
    def hits(items):return [i for i in range(len(items)-2) if items[i:i+3]==seq]
    if len(hits(live))!=1 or len(hits(history))!=1:return False,'prior_sequence_ambiguous'
    ids=[r[0] for r in tail]
    linked=db.execute("""select 1 from capture_links a join capture_links b on b.snapshot_id=a.snapshot_id and b.row_index=a.row_index+1
        join capture_links c on c.snapshot_id=a.snapshot_id and c.row_index=a.row_index+2
        join snapshots s on s.id=a.snapshot_id where s.room=? and s.status='saved' and a.event_id=? and b.event_id=? and c.event_id=?""",(room,*ids)).fetchone()
    if not linked:return False,'prior_sequence_without_snapshot'
    evidence='snapshot_overlap_%d_%d'%(ids[0],ids[-1])
    if db.execute("""select 1 from events e join event_review r on r.event_id=e.id where e.room=? and e.position>(select position from events where id=?) and r.kind in ('sequence_review','control_review') limit 1""",(room,ids[-1])).fetchone():
        return False,evidence+'_tail_under_review'
    if live[hits(live)[0]:]!=history[hits(history)[0]:]:return False,evidence+'_tail_unverified'
    return True,evidence


def evaluate_gaps(db,room_title,rows,room_id,pending_relevant,changed,new_ids):
    """根据同会话尾部唯一锚点与未解决消息证据结束缺口；缺证据保持明确状态，不无条件 rechecking。"""
    now=time.time()
    gaps=db.execute("select id,room,started_at,last_trusted_position,last_trusted_event_id,last_trusted_key,state,reason from sync_gaps where state not in ('resolved')").fetchall()
    for gid,groom,started,tpos,teid,tkey,state,reason in gaps:
        if groom is None:
            # 启动阶段尚未建立任何会话基线时的读取暂停：首次成功读取后记录为无基线恢复
            with db:
                db.execute("update sync_gaps set state='resolved',resolved_at=?,updated_at=?,evidence=?,reason=? where id=?",(now,now,'no_prior_room_baseline_first_verified_read','startup_read_pause_no_baseline',gid))
            continue
        if groom!=room_id:continue
        if not (changed or state in ('open','rechecking','unverified')):
            if state=='needs_recheck' and pending_relevant==0:
                pass
            else:
                continue
        if state!='unverified':
            with db:
                db.execute("update sync_gaps set state='rechecking',updated_at=? where id=?",(now,gid))
        anchor=False;anchor_kind=''
        if teid is not None:
            ev=db.execute("select id,body,direction,message_key,position from context_events where id=? and room=?",(teid,room_id)).fetchone()
            if not ev:
                anchor,anchor_kind=reviewed_overlap(db,room_id,teid,rows)
            else:
                body_n=norm(ev[1]);direction=ev[2];key=ev[3]
                has_ex=any(r and len(r)>=2 and r[1]=='time' for r in rows)
                msg_rows=[(i,r) for i,r in enumerate(rows) if not is_time_divider_row(r,has_explicit_time=has_ex)]
                key_matches=[(i,'key') for i,r in msg_rows if key and r[0] and r[0]==key]
                if len(key_matches)==1:
                    matches=key_matches
                else:
                    matches=[]
                    for i,r in msg_rows:
                        if key and r[0] and r[0]==key:matches.append((i,'key'));continue
                        if norm(r[3])==body_n and r[1]==direction:matches.append((i,'body_dir'))
                if len(matches)==1:
                    # 同正文同方向若在正式库中还有其他事件，仅允许 message_key 锚点，避免重复同文误判
                    others=0
                    if matches[0][1]!='key':
                        for (eb,ed) in db.execute("select body,direction from events where room=? and id<>?",(room_id,ev[0])).fetchall():
                            if norm(eb)==body_n and ed==direction:others+=1
                    if others==0:
                        anchor=True;anchor_kind='unique_key_anchor' if matches[0][1]=='key' else 'unique_body_direction_anchor'
                    else:
                        anchor_kind='duplicate_body_ambiguous'
                else:
                    # P1-01 (Build 4071): If `teid` is a non-text media placeholder ([表情]/[图片])
                    # not rendered by Native Cocoa AXTextArea, verify whether `rows` uniquely matches
                    # the immediately preceding visible text anchor with ZERO real text rows after it.
                    if _is_native_nontext_row(ev[1], message_key=ev[3], has_links=True):
                        vis_h = _native_visible_history(db, room_id, limit=30)
                        if vis_h and vis_h[-1][1] < ev[4] and _has_only_nontext_after(db, room_id, vis_h[-1][1]):
                            prev_ev = vis_h[-1]
                            p_key, p_dir, p_body_n = prev_ev[5], prev_ev[2], norm(prev_ev[3])
                            p_hits = [
                                (i, 'key' if (p_key and r[0] == p_key) else 'body_dir')
                                for i, r in msg_rows
                                if (p_key and r[0] and r[0] == p_key) or (norm(r[3]) == p_body_n and r[1] == p_dir)
                            ]
                            if len(p_hits) == 1:
                                anchor = True
                                anchor_kind = 'native_text_anchor_before_nontext_tail'
                    if not anchor:
                        anchor_kind='no_unique_overlap_anchor'
        elif not rows:
            anchor_kind='no_rows'
        else:
            anchor_kind='no_trusted_baseline'
        if anchor and pending_relevant==0:
            evidence='%s+unresolved_message_pending=0+new_events=%d'%(anchor_kind,len(new_ids or []))
            with db:
                db.execute("update sync_gaps set state='resolved',resolved_at=?,updated_at=?,evidence=?,reason='gap_covered_by_overlap_evidence' where id=?",(now,now,evidence,gid))
        elif anchor:
            with db:
                db.execute("update sync_gaps set state='needs_recheck',reason=?,evidence=?,updated_at=? where id=?",('trusted_anchor_overlap_but_pending_messages_remain',anchor_kind,now,gid))
        else:
            new_state='needs_recheck' if pending_relevant>0 else 'unverified'
            new_reason='no_unique_overlap_anchor_with_pending' if pending_relevant>0 else 'no_unique_overlap_anchor_cannot_confirm_no_loss'
            if state!=new_state or reason!=new_reason:
                with db:
                    db.execute("update sync_gaps set state=?,reason=?,evidence=?,updated_at=? where id=?",(new_state,new_reason,anchor_kind,now,gid))
    return _gap_health(db,room_id)

def run_memory_background_hook(db, health_dict, force=False, min_interval_sec=30.0, batch_size=20, now_ts=None):
    """P0-04 (Build 4020): Fault-isolated, throttled, strictly LOCAL incremental memory scan & style
    learning hook for `background_sync.py`. ZERO cloud API calls; strictly respects `user_disabled`
    and `paused`; NEVER disrupts DingTalk window polling."""
    ts = float(now_ts if now_ts is not None else time.time())
    last_t = float(health_dict.get('_last_memory_tick_at') or 0.0)
    if (not force) and (ts - last_t < float(min_interval_sec)):
        return health_dict.get('memory_bg_status')
    if ME is None:
        health_dict['_last_memory_tick_at'] = ts
        health_dict['memory_bg_status'] = {'ok': True, 'tick_at': round(ts, 1), 'cloud_calls': 0, 'skipped_reason': 'memory_engine_unavailable'}
        return health_dict['memory_bg_status']
    try:
        rep = ME.run_background_memory_tick(db, batch_size=int(batch_size), job_name='bg_memory_scan', learn_styles=True, now_ts=ts)
        health_dict['_last_memory_tick_at'] = ts
        health_dict['memory_bg_status'] = {
            'ok': bool(rep.get('ok')),
            'tick_at': rep.get('tick_at'),
            'cloud_calls': 0,
            'memory_enabled': rep.get('memory_enabled'),
            'user_disabled': rep.get('user_disabled'),
            'checkpoint_status': rep.get('checkpoint_status'),
            'last_event_id': rep.get('last_event_id'),
            'processed_count': rep.get('processed_count'),
            'batch_processed': rep.get('batch_processed'),
            'memories_created': rep.get('memories_created'),
            'work_items_created': rep.get('work_items_created'),
            'profiles_migrated': rep.get('profiles_migrated'),
            'styles_updated': rep.get('styles_updated'),
            'skipped_reason': rep.get('skipped_reason', ''),
        }
        return health_dict['memory_bg_status']
    except Exception as _me_err:
        health_dict['_last_memory_tick_at'] = ts
        health_dict['memory_bg_status'] = {
            'ok': False, 'tick_at': round(ts, 1), 'cloud_calls': 0,
            'error': 'error:' + type(_me_err).__name__,
        }
        return health_dict['memory_bg_status']


def run_decision_background_hook(db, health_dict, force=False, min_interval_sec=10.0, batch_size=20, now_ts=None, enforce_wait_window=True):
    """P0-12 & P1-01 (Build 4023): Fault-isolated, throttled, strictly LOCAL incremental decision worker hook for
    `background_sync.py`. Enables real smart burst wait (`enforce_wait_window=True`), shortens poll throttle to
    <=2s when waiting batches exist, expires elapsed manual takeovers, and writes strictly DESENSITIZED metrics
    to `.sync-health` (ZERO cloud calls, ZERO bodies, ZERO real contact names, ZERO API keys)."""
    ts = float(now_ts if now_ts is not None else time.time())
    last_t = float(health_dict.get('_last_decision_tick_at') or 0.0)
    prev_st = health_dict.get('decision_bg_status') or {}
    eff_interval = min(float(min_interval_sec), 2.0) if int(prev_st.get('waiting_batch_count') or 0) > 0 else float(min_interval_sec)
    if (not force) and (ts - last_t < eff_interval):
        return health_dict.get('decision_bg_status')
    if DE is None:
        health_dict['_last_decision_tick_at'] = ts
        health_dict['decision_bg_status'] = {'ok': True, 'tick_at': round(ts, 1), 'cloud_calls': 0, 'enforce_wait_window': bool(enforce_wait_window), 'skipped_reason': 'decision_engine_unavailable'}
        return health_dict['decision_bg_status']
    import account_switch as _asw
    try:
        _asw.guard_business_lifecycle(db, op_name='background_sync.run_decision_background_hook', require_verified=True)
        _dec_fence = _asw.capture_task_fence(require_verified=True)
    except Exception as _lc_exc:
        health_dict['_last_decision_tick_at'] = ts
        health_dict['decision_bg_status'] = {
            'ok': False, 'tick_at': round(ts, 1), 'cloud_calls': 0,
            'account_guard_blocked': True,
            'skipped_reason': f'account_guard_blocked:{type(_lc_exc).__name__}',
            'last_error': str(_lc_exc),
        }
        return health_dict['decision_bg_status']
    try:
        rep = DE.run_background_decision_tick(
            db, batch_size=int(batch_size), job_name='bg_decision_scan',
            now_ts=ts, enforce_wait_window=bool(enforce_wait_window),
        )
        _dec_commit = _asw.commit_fenced_result(_dec_fence, lambda: rep, require_verified=True)
        if not _dec_commit.get('ok'):
            health_dict['_last_decision_tick_at'] = ts
            health_dict['decision_bg_status'] = {
                'ok': False, 'tick_at': round(ts, 1), 'cloud_calls': 0,
                'discarded': True,
                'skipped_reason': f'account_fence_discarded:{_dec_commit.get("reason")}',
            }
            return health_dict['decision_bg_status']
        health_dict['_last_decision_tick_at'] = ts
        health_dict['decision_bg_status'] = {
            'ok': bool(rep.get('ok')),
            'tick_at': rep.get('tick_at'),
            'cloud_calls': 0,
            'real_auto_send_enabled': False,
            'enforce_wait_window': bool(rep.get('enforce_wait_window', enforce_wait_window)),
            'takeovers_expired_resumed': int(rep.get('takeovers_expired_resumed', 0)),
            'pending_decision_count': int(rep.get('pending_decision_count', 0)),
            'waiting_batch_count': int(rep.get('waiting_batch_count', 0)),
            'completed_decision_count': int(rep.get('completed_decision_count', 0)),
            'no_reply_count': int(rep.get('no_reply_count', 0)),
            'suggest_reply_count': int(rep.get('suggest_reply_count', 0)),
            'high_risk_blocked_count': int(rep.get('high_risk_blocked_count', 0)),
            'manual_takeover_count': int(rep.get('manual_takeover_count', 0)),
            'last_decision_at': rep.get('last_decision_at'),
            'last_error': str(rep.get('last_error') or ''),
            'backlog_count': int(rep.get('backlog_count', 0)),
            'duplicate_blocked_count': int(rep.get('duplicate_blocked_count', 0)),
            'skipped_reason': str(rep.get('skipped_reason') or ''),
        }
        return health_dict['decision_bg_status']
    except Exception as _de_err:
        health_dict['_last_decision_tick_at'] = ts
        health_dict['decision_bg_status'] = {
            'ok': False, 'tick_at': round(ts, 1), 'cloud_calls': 0,
            'real_auto_send_enabled': False, 'enforce_wait_window': bool(enforce_wait_window),
            'last_error': 'error:' + type(_de_err).__name__,
        }
        return health_dict['decision_bg_status']


def should_run_static_page_tick(health_dict, last_static_db, now_ts=None):
    """P1-02 (Build 4028): High-precision static-page scheduler for waiting decisions & active COUNTDOWN tasks.
    Ensures static pages NEVER delay a 5s/10s COUNTDOWN by 20s!"""
    ts = float(now_ts if now_ts is not None else time.time())
    if ts - float(last_static_db or 0.0) >= 20.0:
        return True
    dec_st = (health_dict or {}).get('decision_bg_status') or {}
    if int(dec_st.get('waiting_batch_count') or 0) > 0:
        if ts - float((health_dict or {}).get('_last_decision_tick_at') or 0.0) >= 2.0:
            return True
    exec_st = (health_dict or {}).get('execution_bg_status') or {}
    if int(exec_st.get('countdown_waiting') or 0) > 0:
        next_cd = exec_st.get('next_countdown_until_ts')
        if next_cd is not None and ts >= float(next_cd):
            return True
        if ts - float((health_dict or {}).get('_last_exec_tick_at') or 0.0) >= 1.0:
            return True
    return False


def _health_account_matches_active(h):
    aid = str(h.get('account_id') or '').strip().lower()
    if not aid or aid == 'default':
        return False
    try:
        import account_context as _actx
        import account_registry as _areg
        if not _areg.is_valid_account_uuid(aid):
            return False
        cur = _actx.current_context()
        if cur is not None and cur.account_uuid != aid:
            return False
    except ImportError:
        pass
    return True


def passive_sidebar_ready(h):
    return bool(h.get('storage_ok') and h.get('session_verified') and h.get('account_verified')
                and h.get('live_account_verified') and _health_account_matches_active(h)
                and not h.get('auto_sync_paused') and (h.get('background_ops_status') or {}).get('passive_only'))


def wait_sidebar_or_timeout(h, seconds):
    stream = NW and NW._stream
    if not stream or not passive_sidebar_ready(h):
        time.sleep(seconds)
        return False
    if not stream.wait_sidebar_signal(seconds):
        return False
    now=time.time()
    if now-h.get('_sidebar_wake_at',0)<0.4:
        return False
    h['_sidebar_wake_at']=now
    h['sidebar_wakes']=h.get('sidebar_wakes',0)+1
    return True


def sidebar_interval(h, now_ts=None):
    ts = time.time() if now_ts is None else now_ts
    if passive_sidebar_ready(h) and 0 <= ts-h.get('_sidebar_wake_at',0) < 6:
        return 0.9
    banner = ((h.get('notification_bg_status') or {}).get('stream_counts') or {}).get('last_detected_at')
    if any(stamp and 0 <= ts-float(stamp) < 30 for stamp in (
            banner, h.get('_last_list_hint_at'), h.get('last_event_insert'))):
        return 0.9
    if (h.get('background_ops_status') or {}).get('passive_only'):
        return 2.0
    return 3 if int(h.get('window_count') or 0)>1 else 5


def _passive_list_view_ok(h):
    # An older visible tail in the *other* chat is not a scroll event. Never
    # promote it to bottom evidence; allow only a background list recheck.
    if not h.get('in_history_browse_mode'):
        return True
    return bool(h.get('bottom_evidence_reason')=='visible_tail_behind_db_latest'
                and h.get('scroll_cursor') is None and not h.get('bottom_evidence_trusted')
                and h.get('visible_tail_event_id') and h.get('latest_db_event_id')
                and h['visible_tail_event_id']!=h['latest_db_event_id']
                and h.get('window_mode_7') in ('background_visible','background_occluded')
                and h.get('chat_window_count')==1 and not h.get('independent_windows_read')
                and h.get('discovered_rows'))


def burst_sidebar_ready(h):
    now=time.time()
    return (passive_sidebar_ready(h) and h.get('active_room_id') and h.get('window_number')
            and h.get('dingtalk_pid') and not h.get('user_typing')
            and not h.get('ime_composing') and _passive_list_view_ok(h)
            and 0<=now-(h.get('last_ok_read') or 0)<3
            and 0<=now-(h.get('_live_account_read_at') or 0)<3
            and 0<=now-(h.get('_last_list_hint_at') or 0)<_burst_seconds(h))


def _burst_seconds(h):
    staged=(h.get('background_ops_status') or {}).get('staged') or {}
    return 20 if staged.get('missing') or staged.get('mention_alerts') else 8


def same_passive_window(h, *, background_only=False, single_chat=False):
    ws=window_state()
    return bool(ws.get('ok') and ws.get('has_chat_area') and h.get('window_number')
                and (not single_chat or (ws.get('window_bound') and ws.get('chat_window_count')==1))
                and (not background_only or (not ws.get('active',True) and ws.get('window_bound')
                     and ws.get('window_mode_7') in ('background_visible','background_occluded')))
                and ws.get('number')==h['window_number'] and h.get('dingtalk_pid')
                and ws.get('dingtalk_pid')==h['dingtalk_pid']
                and ws.get('window_mode_7') in ('foreground_visible','background_visible','background_occluded')
                and not ws.get('user_typing',True) and not ws.get('ime_composing',True))


def sample_unread_growth(db,h):
    """Extra list-only reads in the normal sleep interval, never a navigation or draft."""
    if (not BGO or not burst_sidebar_ready(h) or scrolling() or auto_sync.get_sync_config(db).get('paused')
            or time.time()-h.get('_last_growth_check',0)<0.28):
        return 0
    h['_last_growth_check']=time.time()
    expected_acct = _db_acct(db)
    if str(h.get('account_id') or '').strip().lower() != expected_acct:
        return 0
    targets={title:(rid,unread) for title,rid,unread in db.execute('''SELECT s.title,s.room_id,s.unread
        FROM session_sync_tasks s JOIN conversations c ON c.id=s.room_id AND c.title=s.title
        JOIN session_sync_batches b ON b.task_id=s.id AND b.room_id=s.room_id
        WHERE s.source='session_list' AND s.room_id!=? AND s.task_state='waiting_recheck'
          AND c.platform='dingtalk' AND c.account_id=? AND s.unread>0 AND s.unread=b.expected_incoming_count
          AND b.baseline_event_id=s.last_confirmed_event_id AND s.preview_hash=b.latest_preview_hash
          AND b.history_isolated=0 AND b.superseded_by_batch_id IS NULL AND b.integrity_status!='complete_verified'
          AND b.last_incoming_at BETWEEN ? AND ? AND EXISTS (SELECT 1 FROM background_op_policies
          WHERE id=1 AND background_mode='zero_interference')''', (h['active_room_id'],expected_acct,time.time()-_burst_seconds(h),time.time()+1))}
    if not targets:
        return 0
    behind=bool(h.get('in_history_browse_mode'))
    if behind and not db.execute('''SELECT 1 FROM context_events v JOIN context_events t ON t.room=v.room
            WHERE v.id=? AND t.id=? AND v.room=? AND v.position<t.position AND coalesce(v.message_key,'')!=''
              AND NOT EXISTS (SELECT 1 FROM context_events n WHERE n.room=v.room AND n.position>t.position)''',
            (h['visible_tail_event_id'],h['latest_db_event_id'],h['active_room_id'])).fetchone():
        return 0
    payload=session_probe()
    h['sidebar_growth_checks']=h.get('sidebar_growth_checks',0)+1
    if (not payload.get('ok') or payload.get('hidden') or not payload.get('visible_windows',1)
            or (behind and (payload.get('active')!=0 or payload.get('visible_windows')!=1))
            or not same_passive_window(h,background_only=behind) or not burst_sidebar_ready(h) or scrolling()
            or auto_sync.get_sync_config(db).get('paused')
            or not db.execute("SELECT 1 FROM background_op_policies WHERE id=1 AND background_mode='zero_interference'").fetchone()):
        return 0
    if behind:
        h['sidebar_growth_behind_checks']=h.get('sidebar_growth_behind_checks',0)+1
    counts=discover_sessions(db,payload,migrate=False,growth_only=targets)
    additions=counts.get('list_hints',0)
    if additions:
        h['_last_list_hint_at']=time.time()
        h['sidebar_growth_hints']=h.get('sidebar_growth_hints',0)+additions
        BGO.refresh_session_bursts(db,'dingtalk',expected_acct,int(h.get('window_number') or 0))
    return additions


def compute_static_nap_sec(health_dict, default_sec=2.0, now_ts=None):
    """P1-02 (Build 4028): Dynamically shorten static-page sleep when a COUNTDOWN is active (<= 1.0s,
    tightening down to 0.2s right before `next_countdown_until_ts`)."""
    ts = float(now_ts if now_ts is not None else time.time())
    exec_st = (health_dict or {}).get('execution_bg_status') or {}
    if int(exec_st.get('countdown_waiting') or 0) > 0:
        next_cd = exec_st.get('next_countdown_until_ts')
        if next_cd is not None:
            rem = float(next_cd) - ts
            if rem <= 0.0:
                return 0.2
            return max(0.2, min(1.0, rem))
        return min(float(default_sec), 1.0)
    return float(default_sec)


def run_execution_background_hook(db, health_dict, force=False, min_interval_sec=10.0, now_ts=None, defer_countdown=True):
    """P0-04, P0-05, P1-02 & P1-07 (Build 4028): Strictly LOCAL, fault-isolated background reply execution hook
    (SIMULATION-ONLY, ZERO real sends, ZERO cloud calls, strictly DESENSITIZED metrics!).
    - Runs restart recovery once per worker lifetime so old pre-crash tasks never silently resume.
    - Passes live DingTalk window telemetry (`health_dict`) for genuine read-only preflight verification.
    - Advances real persistent COUNTDOWN tasks with <=1s precision (immediate trigger once deadline arrives)."""
    ts = float(now_ts if now_ts is not None else time.time())
    last_t = float(health_dict.get('_last_exec_tick_at') or 0.0)
    prev_st = health_dict.get('execution_bg_status') or {}
    has_cd = int(prev_st.get('countdown_waiting') or 0) > 0
    next_cd = prev_st.get('next_countdown_until_ts')
    if has_cd and next_cd is not None and ts >= float(next_cd):
        eff_interval = 0.0
    elif has_cd:
        eff_interval = min(float(min_interval_sec), 1.0)
    else:
        eff_interval = float(min_interval_sec)
    if (not force) and (ts - last_t < eff_interval):
        return health_dict.get('execution_bg_status')
    if RE is None:
        health_dict['_last_exec_tick_at'] = ts
        health_dict['execution_bg_status'] = {
            'ok': True, 'tick_at': round(ts, 1), 'cloud_calls': 0,
            'real_auto_send_enabled': False, 'real_messages_sent': 0,
            'skipped_reason': 'reply_execution_unavailable',
        }
        return health_dict['execution_bg_status']
    import account_switch as _asw
    try:
        _asw.guard_business_lifecycle(db, op_name='background_sync.run_execution_background_hook', require_verified=True)
        _exec_fence = _asw.capture_task_fence(require_verified=True)
    except Exception as _lc_exc:
        health_dict['_last_exec_tick_at'] = ts
        health_dict['execution_bg_status'] = {
            'ok': False, 'tick_at': round(ts, 1), 'cloud_calls': 0,
            'real_auto_send_enabled': False, 'real_messages_sent': 0,
            'account_guard_blocked': True,
            'skipped_reason': f'account_guard_blocked:{type(_lc_exc).__name__}',
            'last_error': str(_lc_exc),
        }
        return health_dict['execution_bg_status']
    try:
        if not health_dict.get('_exec_restart_recovered'):
            RE.recover_tasks_after_restart(db, now_ts=ts)
            health_dict['_exec_restart_recovered'] = True
        has_live_tel = isinstance(health_dict, dict) and any(
            k in health_dict for k in ('heartbeat', 'compatibility_state', 'window_state', 'active_room_id', 'state')
        )
        live_h = health_dict if has_live_tel else None
        rep = RE.run_background_execution_tick(db, now_ts=ts, live_health=live_h, defer_countdown=defer_countdown)
        _exec_commit = _asw.commit_fenced_result(_exec_fence, lambda: rep, require_verified=True)
        if not _exec_commit.get('ok'):
            health_dict['_last_exec_tick_at'] = ts
            health_dict['execution_bg_status'] = {
                'ok': False, 'tick_at': round(ts, 1), 'cloud_calls': 0,
                'real_auto_send_enabled': False, 'real_messages_sent': 0,
                'discarded': True,
                'skipped_reason': f'account_fence_discarded:{_exec_commit.get("reason")}',
            }
            return health_dict['execution_bg_status']
        health_dict['_last_exec_tick_at'] = ts
        health_dict['execution_bg_status'] = {
            'ok': bool(rep.get('ok')),
            'tick_at': rep.get('tick_at'),
            'global_mode': str(rep.get('global_mode') or ''),
            'emergency_stop_active': bool(rep.get('emergency_stop_active')),
            'real_auto_send_enabled': False,
            'real_messages_sent': 0,
            'cloud_calls': 0,
            'created_this_tick': int(rep.get('created_this_tick', 0)),
            'countdown_started_this_tick': int(rep.get('countdown_started_this_tick', 0)),
            'simulated_this_tick': int(rep.get('simulated_this_tick', 0)),
            'expired_this_tick': int(rep.get('expired_this_tick', 0)),
            'waiting_count': int(rep.get('waiting_count', 0)),
            'countdown_waiting': int(rep.get('countdown_waiting', 0)),
            'next_countdown_until_ts': rep.get('next_countdown_until_ts'),
            'review_count': int(rep.get('review_count', 0)),
            'blocked_count': int(rep.get('blocked_count', 0)),
            'simulated_count': int(rep.get('simulated_count', 0)),
            'readonly_window_wired': bool(has_live_tel),
            'last_error': str(rep.get('last_error') or ''),
        }
        return health_dict['execution_bg_status']
    except Exception as _re_err:
        health_dict['_last_exec_tick_at'] = ts
        health_dict['execution_bg_status'] = {
            'ok': False, 'tick_at': round(ts, 1), 'cloud_calls': 0,
            'real_auto_send_enabled': False, 'real_messages_sent': 0,
            'last_error': 'error:' + type(_re_err).__name__,
        }
        return health_dict['execution_bg_status']


def run_real_send_startup_once(db, health_dict):
    """P0-06 & P0-07 (Build 4032) + P0-03 Multi-Account Lifecycle Guard:
    Execute once per worker process boot ONLY after unified account lifecycle guard verifies
    active VERIFIED context, DB ownership, external storage, and absence of global stop / pending cleanups."""
    if health_dict.get('_rse_startup_done'):
        return health_dict.get('real_send_startup')
    import account_switch as _asw
    try:
        _asw.guard_business_lifecycle(
            db,
            op_name='background_sync.run_real_send_startup_once',
            require_verified=True,
        )
    except Exception as _lc_exc:
        health_dict['real_send_startup'] = {
            'ok': False,
            'account_guard_blocked': True,
            'error_code': type(_lc_exc).__name__,
            'error': str(_lc_exc),
        }
        return health_dict['real_send_startup']
    res = {'ok': True}
    try:
        if RSE is not None:
            res = RSE.on_service_startup(
                db,
                service_pid=os.getpid(),
                dingtalk_pid=health_dict.get('dingtalk_pid'),
            )
        if BGO is not None:
            BGO.install_background_ops_tables(db)
        if NW is not None:
            NW.install_multichannel_tables(db)
        # Build 4053 #2 & #4: Immediately recover same-PID persistent baselines AND classify historical
        # abnormal drafts right after boot rotation — even if DingTalk is currently in other_space/minimized!
        rec_baselines = []
        abn_counts = {}
        try:
            import scoped_reply as _sr_st
            dt_pid_now = health_dict.get('dingtalk_pid')
            if not dt_pid_now:
                try:
                    ws0 = window_state()
                    if isinstance(ws0, dict) and ws0.get('dingtalk_pid'):
                        dt_pid_now = int(ws0['dingtalk_pid'])
                        health_dict['dingtalk_pid'] = dt_pid_now
                except Exception:
                    pass
            rec_baselines = _sr_st.recover_same_pid_baselines(db, live_dt_pid=dt_pid_now)
        except Exception:
            pass
        try:
            import inbox_pipeline as _ip_st
            abn_rep = _ip_st.reconcile_historical_abnormal_drafts(db)
            abn_counts = {
                k: len(abn_rep.get(k) or [])
                for k in ('promoted_to_manual_review', 'superseded_by_self', 'expired_superseded', 'failed_latest_review')
            }
        except Exception:
            pass
        health_dict['_rse_startup_done'] = True
        health_dict['boot_session_id'] = str(res.get('boot_session_id') or '')
        health_dict['real_send_startup'] = {
            'ok': bool(res.get('ok', True)),
            'boot_session_id': str(res.get('boot_session_id') or ''),
            'recovered_outcome_unknown': int((res.get('recovery') or {}).get('recovered_outcome_unknown', 0)),
            'recovered_baselines': len(rec_baselines),
            'reconciled_abnormal_drafts': abn_counts,
            'service_pid': os.getpid(),
        }
    except Exception as _se:
        health_dict['real_send_startup'] = {'ok': False, 'error': 'error:' + type(_se).__name__}
    return health_dict.get('real_send_startup')


def run_notification_background_hook(db, health_dict, force=False, min_interval_sec=2.0, now_ts=None):
    """P0-08 & P0-09 (Build 4032): Independent, fault-isolated DingTalk notification banner polling.
    Runs even when main chat window is minimized, hidden, covered, or on a non-chat page.
    ZERO screen recording, ZERO focus steals, ZERO real sends, ZERO PII in .sync-health."""
    ts = float(now_ts if now_ts is not None else time.time())
    last_t = float(health_dict.get('_last_notif_tick_at') or 0.0)
    if (not force) and (0 <= ts - last_t < float(min_interval_sec)):
        return health_dict.get('notification_bg_status')
    if NW is None:
        health_dict['_last_notif_tick_at'] = ts
        health_dict['notification_bg_status'] = {'ok': True, 'tick_at': round(ts, 1), 'skipped_reason': 'notification_watcher_unavailable'}
        return health_dict['notification_bg_status']
    try:
        # None means a live poll; supplying a replay clock suppresses the real probe.
        rep = NW.run_notification_poll_tick(db, now_ts=now_ts)
        health_dict['_last_notif_tick_at'] = ts
        health_dict['notification_bg_status'] = {
            'ok': bool(rep.get('ok')),
            'tick_at': rep.get('tick_at', round(ts, 1)),
            'nc_running': bool(rep.get('nc_running', False)),
            'nc_scanned': int(rep.get('nc_scanned', 0)),
            'toasts_scanned': int(rep.get('toasts_scanned', 0)),
            'stream_live': bool(rep.get('stream_live')),
            'stream_frames': int(rep.get('stream_frames',0)),
            'stream_restarts': int(rep.get('stream_restarts',0)),
            'stream_dropped': int(rep.get('stream_dropped',0)),
            'stream_counts': rep.get('stream_counts',{}),
            'fallback_ran': bool(rep.get('fallback_ran')),
            'fallback': rep.get('fallback',{}),
            'by_channel': (rep.get('summary') or {}).get('by_channel',{}),
            'stream_nc_observing': bool(rep.get('stream_nc_observing')),
            'stream_dt_observing': bool(rep.get('stream_dt_observing')),
            'matched_total': int((rep.get('summary') or {}).get('notification_matched',0)),
            'unmatched_total': int((rep.get('summary') or {}).get('notification_unmatched',0)),
            'non_dingtalk_filtered': int(rep.get('non_dingtalk_filtered', 0)),
            'inserted': int(rep.get('inserted', 0)),
            'updated': int(rep.get('updated', 0)),
            'merged': int(rep.get('merged', 0)),
            'reason': str(rep.get('reason') or ''),
        }
        return health_dict['notification_bg_status']
    except Exception as _ne:
        health_dict['_last_notif_tick_at'] = ts
        health_dict['notification_bg_status'] = {
            'ok': False, 'tick_at': round(ts, 1), 'error': 'error:' + type(_ne).__name__,
        }
        return health_dict['notification_bg_status']


def run_multi_contact_followup_tick(db, health_dict, *, now_ts=None, min_interval_sec=5.0):
    """Phase 6 P0-02/P0-03: per-contact non-blocking follow-up.

    Starts bounded per-room GPT draft workers and dispatches pending review cards
    for ALL rooms, independent of which chat is currently active in DingTalk.
    Never switches rooms, never blocks on one contact's analysis or human review.
    """
    ts = float(now_ts if now_ts is not None else time.time())
    if ts - float(health_dict.get('_last_multi_contact_followup_at') or 0.0) < float(min_interval_sec):
        return health_dict.get('multi_contact_followup_status')
    health_dict['_last_multi_contact_followup_at'] = ts
    rep = {'ok': True, 'tick_at': round(ts, 1), 'started_workers': 0, 'review_cards': 0}
    try:
        import inbox_pipeline as _inb
        before = getattr(_inb, '_worker', None)
        _inb.start_worker(db)
        if getattr(_inb, '_worker', None) is not before:
            rep['started_workers'] = 1
    except Exception as exc:
        rep['worker_error'] = type(exc).__name__
    try:
        import autopilot as _ap
        if not db.in_transaction:
            rep['review_cards'] = int(_ap.dispatch_new_review_popups(db, health_dict) or 0)
    except Exception as exc:
        rep['review_error'] = type(exc).__name__
    health_dict['multi_contact_followup_status'] = rep
    return rep


def run_foreground_capture_hook(db, health_dict, *, store=None, force=False, min_interval_sec=10.0, now_ts=None):
    """Authorized A+B hook: Channel A notification candidates may trigger a strictly guarded
    short-lived foreground full-body read with full restore. OFF unless the user explicitly
    enabled allow_activate_dingtalk+allow_move_mouse in background_op_policies."""
    ts = float(now_ts if now_ts is not None else time.time())
    last_t = float(health_dict.get('_last_foreground_capture_at') or 0.0)
    if (not force) and (ts - last_t < float(min_interval_sec)):
        return health_dict.get('foreground_capture_status')
    try:
        # Legacy installations may have both foreground permissions set while
        # still in zero-interference mode. Never infer intent from those bits.
        pol = BGO.get_background_policy(db) if BGO else {}
        if (pol.get('background_mode')!='foreground_assisted'
                or not pol.get('allow_change_unread') or auto_sync.get_sync_config(db).get('paused')):
            status = {'ok': True, 'reason': 'passive_only', 'tick_at': round(ts, 1)}
            health_dict['_last_foreground_capture_at'] = ts
            health_dict['foreground_capture_status'] = status
            return status
        import foreground_capture as FC
        return FC.run_foreground_capture_tick(db, health_dict, store=store, now_ts=ts)
    except Exception as e:
        status = {'ok': False, 'reason': 'error:' + type(e).__name__, 'tick_at': round(ts, 1)}
        health_dict['_last_foreground_capture_at'] = ts
        health_dict['foreground_capture_status'] = status
        return status


def verified_extra_pages(db, origin, pages):
    import inbox_pipeline as inbox
    titles=[p[0] for p in pages if p and len(p)>=4]
    for title,rows,evidence,meta in pages:
        if not title or title==origin or titles.count(title)!=1 or not rows:
            continue
        match=db.execute("SELECT id FROM conversations WHERE title=?",(title,)).fetchall()
        if len(match)>1 or not inbox.page_keys_belong_to_room(db,match[0][0] if match else -1,rows):
            continue
        yield title,rows,evidence,meta


def read_verified_extra_pages(db, health, origin):
    # This guard must run before the history writer, not just before the draft handoff.
    expected_acct = _db_acct(db)
    if (not origin or not health.get('session_verified') or not health.get('live_account_verified')
            or not health.get('account_verified') or health.get('account_id')!=expected_acct
            or auto_sync.get_sync_config(db).get('paused')):
        return []
    return list(verified_extra_pages(db,origin,auto_sync.default_read_extra_windows()))


def route_extra_pages(db,health,pages,report):
    import inbox_pipeline as inbox
    by_title={p[0]:p[1] for p in pages}
    health['independent_windows_read']=len(pages)
    if report.get('paused') or not health.get('account_verified') or health.get('account_id')!=_db_acct(db):
        return
    for item in report.get('processed',[]):
        rid=item.get('room_id')
        if not rid or item.get('mode')!='silent_window' or not item.get('new_ids'):
            continue
        rows=by_title.get(item['title'])
        if not rows:continue
        NW.reconcile_multichannel_with_events(db,rid)
        if not item.get('ok') or not verify_visible_chat_bottom(db,rid,rows)['bottom_evidence_trusted']:
            continue
        if inbox.complete(db,rid):
            NW.record_window_evidence(db,rid,rows,item['new_ids'],independent=True)
        if inbox.handoff_observed_window(db,rid,rows,item['new_ids'],item.get('baseline'),independent=True):
            health['independent_batches_verified']=health.get('independent_batches_verified',0)+1


def route_verified_open(db,rid,visible,new_ids,overlap_rows=None):
    """Use a verified loaded prefix for receipt, never for proving the visible bottom."""
    import inbox_pipeline as inbox
    if not visible or not inbox.complete(db,rid):
        return False
    if overlap_rows and (len(overlap_rows)<=len(visible) or overlap_rows[-len(visible):]!=visible):
        return False
    # The first row is the old boundary, not one of the incoming messages.
    prefix=overlap_rows[1:-len(visible)] if overlap_rows else []
    if NW:
        NW.record_window_evidence(db,rid,visible,new_ids,loaded_prefix=prefix)
    if BGO and db.execute("SELECT 1 FROM sqlite_master WHERE name='session_sync_batches'").fetchone():
        BGO.install_background_ops_tables(db)
        return inbox.reconcile_natural_open(db,rid,new_ids,prefix+visible)
    return False


def run_background_ops_hook(db, health_dict, *, store=None, origin_room_title='', force=False, min_interval_sec=5.0, now_ts=None):
    """Passive by default. A live navigation reader is only built in opted-in idle mode."""
    ts = float(now_ts if now_ts is not None else time.time())
    last_t = float(health_dict.get('_last_bgops_tick_at') or 0.0)
    m7 = str(health_dict.get('window_mode_7') or health_dict.get('window_state') or 'unknown')
    m7_changed = (m7 != 'unknown' and m7 != health_dict.get('_last_cap_window_mode_7'))
    if (not force) and (not m7_changed) and (ts - last_t < float(min_interval_sec)):
        return health_dict.get('background_ops_status')
    if BGO is None:
        health_dict['_last_bgops_tick_at'] = ts
        health_dict['background_ops_status'] = {'ok': True, 'tick_at': round(ts, 1), 'skipped_reason': 'background_ops_unavailable'}
        return health_dict['background_ops_status']
    try:
        import inbox_pipeline as inbox
        import scoped_reply
        if scoped_reply.busy():
            health_dict['_last_bgops_tick_at'] = ts
            health_dict['background_ops_status'] = {'ok': True, 'tick_at': round(ts, 1),
                'navigation':'paused_for_receipt', 'scoped_ack':'send_in_progress'}
            return health_dict['background_ops_status']
        pol = BGO.get_background_policy(db)
        origin_candidate = (health_dict.get('bottom_evidence_trusted') and not health_dict.get('in_history_browse_mode')) or (
            health_dict.get('bottom_evidence_reason')=='visible_tail_behind_db_latest' and health_dict.get('scroll_cursor') is None)
        passive = pol['background_mode'] in ('zero_interference','listen_suggest_only')
        allow_live = bool(store and origin_room_title and health_dict.get('active_room_id') and origin_candidate
            and pol.get('allow_change_unread') and pol['background_mode']=='user_idle'
            and int(health_dict.get('chat_window_count') or 1)==1
            and m7 in ('background_visible','background_occluded') and not scrolling()
            and not auto_sync.get_sync_config(db).get('paused'))
        live = inbox.LiveInbox(store,health_dict,origin_room_title,read,window_state,
            verify_visible_chat_bottom,scrolling,resolve_real_account_evidence,evaluate_gaps) if allow_live else None
        popouts = []
        if store and int(health_dict.get('window_count') or 0)>1:
            popouts=[w[0] for w in read_verified_extra_pages(db,health_dict,origin_room_title)]
        rep = BGO.run_background_ops_tick(
            db, health_dict, window_number=int(health_dict.get('window_number') or 0),
            account_id=str(health_dict.get('account_id') or _db_acct(db)),
            origin_room_title=origin_room_title,popout_room_titles=popouts,
            env_state={'window_mode_7':m7,'user_typing':bool(health_dict.get('user_typing')),
                       'ime_composing':bool(health_dict.get('ime_composing'))},
            read_body_fn=live,is_user_active_fn=live.active if live else None,
            on_batch_complete_fn=lambda **kw:inbox.enqueue_draft(db,**kw),
            allow_live_window_ops=allow_live,passive_only=passive,now_ts=ts)
        rep['inbox_pipeline']=1
        if passive and rep.get('waiting_full_body_rooms'):
            from sidebar_evidence import staged_counts
            try:
                rep['staged']=staged_counts(db)
            except sqlite3.Error:
                rep['staged_error']='unavailable'
        rep['saved_incoming']=live.saved if live else 0
        rep['navigation']=('waiting_chat' if not store else 'waiting_safe_window' if not live else live.block or 'ready')
        if passive or rep.get('selection_highlight_only'):
            rep['navigation']=('waiting_full_body_on_open' if rep.get('waiting_full_body_rooms')
                               else 'passive_listening')
        if rep.get('origin_restored') is False:
            health_dict.update(session_verified=False,bottom_evidence_trusted=False,active_room_id=None)
            rep['navigation']='restore_unverified'
        if live and live.saved:
            health_dict['last_event_insert']=health_dict['last_db_commit']=time.time()
        if store and rep.get('origin_restored') is not False:
            try:
                import draft_session
                health_dict['draft_access']=draft_session.poll(db, dingtalk_pid=health_dict.get('dingtalk_pid'))
                health_dict['draft_access_detail']=draft_session.status_detail(db)
            except Exception as err:
                health_dict['draft_access']='unavailable:'+type(err).__name__
                health_dict['draft_access_detail']={'status':health_dict['draft_access'],'last_attempt_at':time.time(),'last_error':type(err).__name__,'needs_user_action':True,'reason_zh':'GPT 会话轮询异常','remembered':False}
            inbox.start_worker(db)
            health_dict['dm_rules_version']=3
            if not db.in_transaction and not scoped_reply.busy():
                try:
                    import review_handoff
                    _st_settle = review_handoff.settle_only(db,health_dict)
                    # Pre-fill special review drafts into DingTalk's input box WITHOUT sending,
                    # then pop up our floating review_popup for human confirmation!
                    _st_fill = review_handoff.tick(db,health_dict,suppress_notice=True)
                    rep['review_handoff'] = _st_fill if _st_fill not in ('idle','waiting_window') else _st_settle
                    if _st_fill in ('filled', 'occupied') or _st_settle == 'settled_by_self_reply':
                        import autopilot as _ap_pop
                        _ap_pop.dispatch_new_review_popups(db, health_dict)
                        if _st_fill in ('filled', 'occupied'):
                            _ap_pop.refresh_review_popup(db, health_dict, force_show=True)
                except Exception as exc:
                    db.rollback()
                    rep['review_handoff']='blocked:'+type(exc).__name__
            if not db.in_transaction and (ts - float(health_dict.get('_last_autopilot_heal_at') or 0) >= 8.0):
                try:
                    import autopilot
                    heal_rep = autopilot.self_heal_tick(db, health_dict)
                    if heal_rep:
                        rep['autopilot_heal'] = heal_rep
                    health_dict['_last_autopilot_heal_at'] = ts
                except Exception as exc:
                    db.rollback()
                    rep['autopilot_heal'] = 'blocked:' + type(exc).__name__
                finally:
                    if db.in_transaction:
                        try:
                            db.rollback()
                        except Exception:
                            pass
            if not db.in_transaction and scoped_reply.active(db):
                try:
                    _allow_fg = bool(
                        health_dict.get('window_mode_7') == 'foreground_visible'
                        and health_dict.get('input_state') == 'empty_verified'
                        and not health_dict.get('user_typing')
                        and not health_dict.get('ime_composing')
                        and not scrolling()
                    )
                    rep['scoped_ack'] = scoped_reply.tick(db, health_dict, dispatch=True, allow_idle_foreground=_allow_fg)
                except Exception as exc:
                    db.rollback()
                    rep['scoped_ack'] = 'blocked:' + type(exc).__name__
                if (rep.get('scoped_ack')=='no_eligible_draft' and health_dict.get('draft_access')=='ready'
                        and not db.in_transaction and not scoped_reply.busy()):
                    try:
                        import passive_baseline
                        rep['baseline_check']=passive_baseline.capture(db,draft_session.binding(db),sys.modules[__name__])
                    except Exception as exc:
                        db.rollback()
                        rep['baseline_check']='unavailable:'+type(exc).__name__
        health_dict['_last_bgops_tick_at'] = ts
        health_dict['background_ops_status'] = rep
        return rep
    except Exception as _be:
        health_dict['_last_bgops_tick_at'] = ts
        health_dict['background_ops_status'] = {'ok': False, 'tick_at': round(ts, 1), 'error': 'error:' + type(_be).__name__}
        return health_dict['background_ops_status']


def _gap_health(db,room_id=None):
    active=db.execute("select count(*) from sync_gaps where state not in ('resolved')").fetchone()[0]
    cur=None
    if room_id is not None:
        cur=db.execute("select state,reason,started_at from sync_gaps where room=? and state not in ('resolved') order by id desc limit 1",(room_id,)).fetchone()
    last=db.execute("select max(resolved_at) from sync_gaps where state='resolved'").fetchone()[0]
    return {'active_gaps':active,'current_gap':cur,'last_gap_resolved_at':last}

def reconcile(store,room,rows,evidence=None,room_meta=None):
    if not store.put(room,rows,evidence=evidence,room_meta=room_meta):return
    db=store.db
    key=(store.last_room_id,)
    old=db.execute("select message_key,direction,coalesce(label,''),body,sent_at from canonical_events events left join identities on author=identities.id where events.room=? and position is not null order by position",key).fetchall()
    for raw, in db.execute('select batch from pending where room=?',(key[0],)).fetchall():
        batch=json.loads(raw);fixed=[list(r) for r in batch]
        for i in range(1,len(batch)-1):
            r=batch[i]
            if r[1]!='other' or r[2] not in ('','身份未确认'):continue
            matches=[a for j,a in enumerate(old) if 0<j<len(old)-1 and old[j-1]==tuple(batch[i-1]) and old[j+1]==tuple(batch[i+1]) and a[:2]==tuple(r[:2]) and a[3:]==tuple(r[3:]) and a[2] not in ('','身份未确认')]
            if len(matches)==1 and batch[i-1]!=batch[i+1]:fixed[i]=list(matches[0])
        if fixed==batch:continue
        with db:
            store.t._ingest_into_room(key[0],room,fixed,'history')
            store.t.bump_history_version()
        if fixed!=batch and not db.execute('select 1 from pending where room=? and batch=?',(key[0],json.dumps(fixed))).fetchone():
            with db:
                db.execute('create table if not exists resolved_batches(room integer,batch text,unique(room,batch))')
                db.execute('insert or ignore into resolved_batches values(?,?)',(key[0],raw))
                db.execute('delete from pending where room=? and batch=?',(key[0],raw))

def pending_relevant(db,room_id):
    try:
        return db.execute("""select count(*) from pending p left join pending_meta m on m.room=p.room and m.batch=p.batch
                             where p.room=? and coalesce(m.status,'pending') not in ('merged','duplicate','system_element','time_anchor')
                             and coalesce(m.reason,'') not in ('ui_toolbar_and_mention_fragments')
                             and coalesce(m.reason,'') not like 'possible_split_of_event_%'""",(room_id,)).fetchone()[0]
    except sqlite3.Error:
        return db.execute('select count(*) from pending where room=?',(room_id,)).fetchone()[0]

def load_persisted_stats():
    try:
        con=_cfg.open_unified_db(db_path(PROFILE), readonly=True, timeout=1.0)
        try:
            r=con.execute("select value from sync_state where key='runtime_stats'").fetchone()
            return json.loads(r[0]) if r and r[0] else {}
        finally:con.close()
    except Exception:return {}

def prior_highlight_guard(path):
    # Only inherit a negative capability. Never restore active room, account or permission evidence.
    try:
        prior=json.loads(path.read_text())
        pair=prior.get('_highlight_only_window') if isinstance(prior,dict) else None
        if isinstance(pair,list) and len(pair)==2 and all(type(i) is int and i>0 for i in pair):
            return tuple(pair)
    except (OSError,ValueError):
        pass
    return None


def prior_flat_retry_state(path):
    """Persist bounded one-shot switch retries across worker restarts."""
    try:
        prior = json.loads(path.read_text())
        if not isinstance(prior, dict):
            return {}
        sigs = prior.get('_flat_retry_signatures')
        out = {}
        if isinstance(sigs, list):
            out['_flat_retry_signatures'] = sigs[-8:]
        if prior.get('_flat_retry_at'):
            out['_flat_retry_at'] = float(prior['_flat_retry_at'])
        return out
    except (OSError, ValueError, TypeError):
        return {}


def recheck_visible_batch(db,h,room,live_rows=None):
    tail=h.get('visible_tail_event_id')
    if (not tail or tail!=h.get('latest_db_event_id') or h.get('active_room_id')!=room
            or not h.get('bottom_evidence_trusted') or not h.get('live_account_verified')
            or not h.get('session_verified') or h.get('account_id')!=_db_acct(db)
            or h.get('in_history_browse_mode') or h.get('chat_window_count')!=1
            or not h.get('window_bound') or h.get('window_mode_7') not in
            ('foreground_visible','background_visible','background_occluded')):
        return False
    if not auto_sync.has_incomplete_batch(db,room)[0]:
        return False
    if auto_sync.reconcile_incremental_tail(db,room,tail):
        return True
    archived = auto_sync.reconcile_zero_new_open_batches(
        db, room_id=room, live_tail_id=tail, live_rows=live_rows,
        bottom_trusted=bool(h.get('bottom_evidence_trusted')),
        live_account_verified=bool(h.get('live_account_verified')),
        session_verified=bool(h.get('session_verified')),
    )
    return bool(archived)


def recheck_before_sidebar(db,h,room,page,cursor,is_scrolling):
    # Opening the chat can clear the badge before the next list observation.
    # Validate the existing evidence first; never enqueue a previously stored tail.
    if (db.in_transaction or not h.get('live_account_verified') or h.get('account_id')!=_db_acct(db)
            or not h.get('session_verified') or h.get('active_room_id')!=room
            or not h.get('window_bound') or h.get('chat_window_count')!=1
            or h.get('window_mode_7') not in ('foreground_visible','background_visible','background_occluded')):
        return False
    title,rows=page
    bottom=verify_visible_chat_bottom(db,room,rows,scroll_cursor=cursor,is_scrolling=is_scrolling)
    if not bottom['bottom_evidence_trusted'] or not bottom['matched_by_key']:
        return False
    tail=bottom['visible_tail_event_id']
    visible=next((r for r in reversed(rows) if len(r)>=4 and r[1] in ('self','other')),None)
    if not visible or visible[1] not in ('self','other') or not db.execute('''SELECT 1 FROM context_events e
            JOIN conversations c ON c.id=e.room AND c.title=? AND c.platform='dingtalk'
            WHERE e.id=? AND e.room=? AND e.direction=? AND e.message_key=? AND e.body=?''',
            (title,tail,room,visible[1],visible[0],visible[3])).fetchone():
        return False
    evaluate_gaps(db,title,rows,room,pending_relevant(db,room),True,[])
    return recheck_visible_batch(db,{**h,**bottom},room,live_rows=rows)


def try_keyed_tail_bootstrap(store, h, room_title, rows, metadata, *, is_scrolling=False, independent_bottom=None):
    """P0 (逻辑增量 4060): Evidence-gated keyed-tail bootstrap for legacy keyless rooms.

    When a verified room's DB history has zero structured message_key anchors and its
    visible tail carries genuine AX DOM message keys obstructed by unanchored pending
    batches, append the uniquely chained pending keyed suffix after max(position).
    Never fabricates bottom trust, never rewrites legacy rows, never marks old visible
    rows as live-eligible for auto-reply.
    """
    rid = h.get('active_room_id')
    if (not h.get('session_verified') or not h.get('live_account_verified')
            or h.get('account_id') != _db_acct(store.db) or rid is None):
        return {'ok': False, 'reason': 'verification_gate'}
    if not h.get('window_bound') or h.get('chat_window_count') != 1:
        return {'ok': False, 'reason': 'window_gate'}
    if h.get('window_mode_7') not in ('foreground_visible', 'background_visible', 'background_occluded'):
        return {'ok': False, 'reason': 'window_mode_gate'}
    if is_scrolling or h.get('user_typing') or h.get('ime_composing'):
        return {'ok': False, 'reason': 'user_activity_gate'}
    cursor = metadata.get('scroll_cursor')
    try:
        sc = float(cursor) if cursor is not None else None
    except (ValueError, TypeError):
        sc = None
    if sc is not None and sc < 0.92:
        return {'ok': False, 'reason': 'scrolled_up_history_browse'}
    if any(('回到最新消息' in str(r[3] or '')) or ('回到底部' in str(r[3] or '')) for r in rows if len(r) >= 4):
        return {'ok': False, 'reason': 'jump_to_bottom_hint_visible'}
    # P0-02 (4062): appending keyed rows requires genuine room-bound independent AX bottom evidence.
    if independent_bottom is None:
        independent_bottom = independent_bottom_probe(expected_room_title=room_title)
    _ib = independent_bottom if isinstance(independent_bottom, dict) else {}
    _ib_ok = bool(_ib.get('independent_bottom_evidence')) and not _ib.get('jump_hint') and not (
        _ib.get('has_content_geometry') and _ib.get('at_bottom_geometry') is False)
    _ib_room = str(_ib.get('room') or '').strip()
    if not _ib_ok or not _ib_room or _ib_room != str(room_title or '').strip():
        return {'ok': False, 'reason': 'no_independent_bottom_evidence'}
    ws = window_state()
    if not ws.get('ok') or ws.get('dingtalk_pid') != h.get('dingtalk_pid') or ws.get('window_bound', True) is False:
        return {'ok': False, 'reason': 'window_probe_mismatch'}
    before = verify_visible_chat_bottom(store.db, rid, rows, scroll_cursor=sc,
                                       is_scrolling=is_scrolling, independent_bottom=independent_bottom)
    if before['bottom_evidence_trusted'] and independent_bottom is not None:
        return {'ok': False, 'reason': 'already_trusted'}
    try:
        return store.t.bootstrap_keyed_tail(
            rid, room_title, rows, evidence=metadata.get('sender_evidence'),
            live_confirmed=True, at_bottom=True,
        )
    except (sqlite3.Error, ValueError, TypeError) as exc:
        return {'ok': False, 'reason': 'bootstrap_error_' + type(exc).__name__}


def continue_suffix(db,h,pending,room,previous,new_ids,fresh,now):
    """Extend only a still-unconsumed live suffix on the same bound window."""
    import draft_session
    rid,tail,first,prior,ids,window,pid,grant=pending
    if (rid!=room or not 0<=now-first<45 or window!=h.get('window_number') or pid!=h.get('dingtalk_pid')
            or not all(h.get(k) for k in ('live_account_verified','bottom_evidence_trusted','window_bound','session_verified'))
            or h.get('active_room_id')!=room or h.get('chat_window_count')!=1 or h.get('account_id')!=_db_acct(db)
            or h.get('in_history_browse_mode') or h.get('failures') or h.get('draft_access')!='ready'
            or h.get('visible_tail_event_id')!=h.get('latest_db_event_id') or draft_session.binding(db)!=grant):
        return None
    end=h['latest_db_event_id']
    if new_ids:
        if not fresh or previous!=tail or end not in new_ids:return None
    elif end!=tail:return None
    joined=list(ids)+list(new_ids)
    if len(joined)>30 or len(set(joined))!=len(joined):return None
    rows=db.execute('''SELECT e.id,e.direction,i.person,e.author,e.position-p.position,
            EXISTS(SELECT 1 FROM inbox_draft_jobs j WHERE j.tail=e.id)
        FROM context_events e JOIN context_events p ON p.room=e.room AND p.id=?
        LEFT JOIN identities i ON i.id=e.author AND i.room=e.room AND i.sender_type='human'
        WHERE e.room=? AND e.position>p.position ORDER BY e.position LIMIT 31''',(prior,room)).fetchall()
    if (not ids or len(rows)<len(ids) or rows[-1][0]!=end or rows[len(ids)-1][0]!=tail
            or [r[0] for r in rows]!=joined or any(tuple(r[1:])!=('other',grant[1],rows[0][3],n,0)
                for n,r in enumerate(rows,1))):return None
    return (room,end,first,prior,tuple(joined),window,pid,grant)


def bootstrap_background_startup(health_dict=None, *, base_root=None, boot_session_key=None, hold_session_lease=True):
    """P0-01 & P1-01: Formal background service startup recovery gate executed at process boot BEFORE any
    DingTalk polling, DB sync, AI analysis, or reply task runs.

    Holds a kernel-enforced LOCK_SH app run-cycle lease while the background daemon stays alive so
    Workbench re-shows / concurrent launches share the live run cycle without re-revoking, while
    full exit of all processes releases the lease so the next start triggers a fresh app run cycle."""
    import account_switch as _asw
    h = health_dict if isinstance(health_dict, dict) else {}
    try:
        rec = _asw.ensure_startup_recovery_completed(
            boot_owner='background_sync',
            boot_session_key=boot_session_key,
            revoke_business_authorizations=True,
            hold_session_lease=hold_session_lease,
            base_root=base_root,
        )
    except Exception as exc:
        out = {
            'ok': False,
            'ready_for_business': False,
            'partial_failure': True,
            'pending_cleanup_count': 0,
            'error_code': type(exc).__name__,
            'error': str(exc),
        }
        h['account_startup_ready'] = False
        h['account_startup_recovery'] = out
        h['state'] = 'account_recovery_blocked'
        return out

    ready = bool(rec.get('ok') and rec.get('ready_for_business', True))
    summary = {
        'ok': bool(rec.get('ok')),
        'ready_for_business': ready,
        'already_completed': bool(rec.get('already_completed')),
        'reused_boot_session': bool(rec.get('reused_boot_session')),
        'reused_run_session': bool(rec.get('reused_run_session')),
        'app_run_cycle_alive': bool(rec.get('app_run_cycle_alive')),
        'partial_failure': bool(rec.get('partial_failure')),
        'pending_cleanup_count': int(rec.get('pending_cleanup_count') or 0),
        'interrupted_switch_recovered': bool(rec.get('interrupted_switch_recovered')),
        'paused_accounts': list(rec.get('paused_accounts') or []),
        'revoked_accounts': list(rec.get('revoked_accounts') or []),
        'boot_session_key': rec.get('boot_session_key', ''),
        'run_session_id': rec.get('run_session_id', ''),
    }
    h['account_startup_ready'] = ready
    h['account_startup_recovery'] = summary
    if not ready:
        h['state'] = 'account_recovery_blocked'
    return {**summary, 'recovery': rec}


def main(*, base_root=None, boot_session_key=None, stop_after_bootstrap=False, lock_path=None, state_path=None):
    os.umask(0o077)
    eff_lock = Path(lock_path) if lock_path is not None else _cfg.lock_file(base_root=base_root)
    eff_state = Path(state_path) if state_path is not None else _cfg.health_file(base_root=base_root)
    eff_lock.parent.mkdir(parents=True, exist_ok=True)
    eff_state.parent.mkdir(parents=True, exist_ok=True)
    lock=open(eff_lock,'a')
    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:return {'ok': False, 'reason': 'lock_busy'}
    now=time.time()
    persisted=load_persisted_stats()
    import conversation_guard
    h=dict(code_build_version=auto_sync.CODE_BUILD_VERSION,logic_build_version=BV_RT.LOGIC_BUILD_VERSION,loaded_source_fingerprint=BV_RT.LOADED_SOURCE_FINGERPRINT,conversation_rule_revision=conversation_guard.REVISION,review_handoff_version=1,
        badge_rule_revision=auto_sync.BADGE_RULE_REVISION,silent_extra_windows_wired=True,
           _highlight_only_window=prior_highlight_guard(STATE),
           **prior_flat_retry_state(STATE),
           login_agent=os.getenv('XJ_LOGIN_AGENT')=='1',host_pid=int(os.environ.get('XJ_HOST_PID','0')),heartbeat=now,started=now,state='starting',last_ok_read=persisted.get('last_ok_read'),last_ok_write=persisted.get('last_ok_write'),
           last_db_commit=None,last_event_insert=persisted.get('last_event_insert'),last_event_update=persisted.get('last_event_update'),
           last_revision_at=persisted.get('last_revision_at'),last_pending_merge=persisted.get('last_pending_merge'),
           last_verified_event=None,inserted_count=0,updated_count=0,duplicate_count=0,
           pending_added=0,pending_resolved=0,unresolved_count=0,poll_ticks=0,window_refreshes=0,
           failures=0,error=None,detail=None,exit_code=None,session_verified=False,pending_batches=None,
           events=None,total_events=None,current_room_events=None,pid=os.getpid(),poll_interval=2,storage_ok=None,db_identity=None,
           window_state=None,window_active=None,window_occluded=None,window_bounds=None,
           last_trusted_position=None,sync_gap_since=None,sync_gap_state='none',sync_gap_reason=None,
           active_gaps=0,last_gap_resolved_at=persisted.get('last_gap_resolved_at'),
           discovery_state='unknown',discovered_rows=0,discovered_candidates=0,confirmed_rooms=0,
           valid_previews=0,matched_messages=0,waiting_full_body=0,discovery_summary=None,
           compatibility_state='unknown',compatibility_checked_at=None,compatibility_validated_at=None,compatibility_caps=None,
           recoveries=persisted.get('recoveries',0),last_recovery_at=persisted.get('last_recovery_at'),uptime_seconds=0,
           offline_queue_count=offline_queue_count(),last_offline_replay_at=persisted.get('last_offline_replay_at'))
    def write(**kw):
        h.update(kw);h['heartbeat']=time.time()
        h['uptime_seconds']=round(time.time()-h['started'],1)
        safe_h=sanitize_health_payload(h)
        payload=json.dumps(safe_h,ensure_ascii=False,sort_keys=True)
        tmp=eff_state.with_suffix('.tmp')
        tmp.write_text(payload)
        tmp.replace(eff_state)
        # 同步在数据库目录发布同内容状态文件，供工作台读取，避免访问文档目录触发系统授权弹窗
        if base_root is None:
            try:
                pub=db_path(PROFILE).parent/'.sync-health'
                if pub.parent.is_dir():
                    ptmp=pub.with_suffix('.tmp')
                    ptmp.write_text(payload)
                    ptmp.replace(pub)
                    os.chmod(pub,0o600)
            except Exception:
                pass
    READ_FAIL_REASONS={'accessibility_not_trusted','window_or_session_unverified','window_too_small','reader_timeout',
                       'invalid_reader_output','no_rows_in_window','session_unverified','reader_generic_failure','bad_arguments'}|WINDOW_REASONS
    def _try_recover_minimized_window(h):
        """Phase 6 P0-01: restore a minimized DingTalk window under explicit idle/foreground_assisted
        guards, so reading & pending replies resume instead of failing forever."""
        try:
            import window_recovery as _wr
            now = time.time()
            if now - float(h.get('_last_window_recovery_attempt_at') or 0) < 20.0:
                return False
            h['_last_window_recovery_attempt_at'] = now
            if not h.get('storage_ok') or DB_PATH is None or not DB_PATH.is_file():
                return False
            con = _cfg.open_unified_db(DB_PATH, readonly=False, timeout=1.5)
            try:
                rep = _wr.attempt_restore(con, health=h)
            finally:
                con.close()
            return bool(rep.get('ok'))
        except Exception:
            return False

    def fail(reason,code,detail):
        if reason == 'window_minimized' and _try_recover_minimized_window(h):
            h['_force_bottom_reverify'] = True
            write(state='window_recovered',error=None,detail=None,exit_code=None,failures=0)
            return 0.0
        h['failures']+=1
        backoff=min(30,h['poll_interval']*min(h['failures'],15))
        if reason=='accessibility_not_trusted':
            state='permission_missing';backoff=30
        elif reason in ('permission_denied_filesystem','disk_or_path_unavailable') or reason.startswith('db_identity'):
            state='storage_unavailable';backoff=15
        elif reason=='database_error':
            state='write_failed';backoff=min(10,h['poll_interval']*min(h['failures'],5))
        elif reason=='incomplete_bubble':
            state='waiting_full_body';backoff=4
        elif reason in WINDOW_REASONS:
            state=reason
            backoff=5 if reason in ('app_not_running','window_minimized','window_not_found') else min(15,2*min(h['failures'],7))
            if h['failures']>=5 and reason not in ('app_not_running','window_minimized'):
                h['window_refreshes']+=1
        else:
            state='retry'
        if reason in READ_FAIL_REASONS or reason.startswith('reader_') or reason=='incomplete_bubble':
            h['session_verified']=False
            # S0-03 (Build 4030) & P1-02 (Build 4033): Clear live window/bottom/input AND live account evidence!
            h['bottom_evidence_trusted']=False
            h['input_box_verified']=False
            h['input_box_empty']=False
            h['window_bound']=False
            h['input_state']='unreadable_unknown'
            h['account_verified']=False
            h['live_account_verified']=False
            h['independent_windows_read']=0
            h['discovery_state']='window_unreadable'
            h['discovered_rows']=0
            if h.get('historical_account_binding_valid'):
                h['account_evidence_source']='historical_binding_only_window_unreadable'
        if reason=='disk_or_path_unavailable' or reason.startswith('db_'):
            h['storage_ok']=False
        shown=WINDOW_HINTS.get(reason,detail)
        if detail and ' ' in str(detail):
            shown=(shown+' ['+str(detail).split(' ',1)[1]+']') if shown else detail
        write(state=state,error=reason,detail=shown or None,exit_code=code)
        # P1-02 (Build 4028) & P0-08 (Build 4032): Even when DingTalk window is minimized/hidden/non-chat/not found,
        # keep independent notification banner polling alive AND advance any active countdown cancellation!
        if h.get('storage_ok') and DB_PATH is not None and DB_PATH.is_file():
            try:
                s_bg = _open_active_store()
                try:
                    run_real_send_startup_once(s_bg.db, h)
                    run_notification_background_hook(s_bg.db, h, force=False, min_interval_sec=2.0)
                    run_multi_contact_followup_tick(s_bg.db, h)
                    if reason=='incomplete_bubble':
                        # Keep discovering sidebar hints, without validating the previous chat's tail.
                        payload=session_probe()
                        if payload.get('ok'):
                            counts=discover_sessions(s_bg.db,payload,'session_list',current_room=None,new_event_ids=[])
                            h['discovered_rows']=counts.get('session_rows',0)
                    run_background_ops_hook(s_bg.db, h, force=False, min_interval_sec=5.0)
                    if int((h.get('execution_bg_status') or {}).get('countdown_waiting') or 0) > 0:
                        run_execution_background_hook(s_bg.db, h, force=True, min_interval_sec=0.0)
                finally:
                    s_bg.close()
            except Exception:
                pass
        return backoff
    def nap(seconds, *, allow_sidebar_wake=False):
        end=time.time()+seconds
        while not STOP.exists() and time.time()<end:
            write()
            if (h.get('storage_ok') and DB_PATH is not None and DB_PATH.is_file()
                    and time.time()-float(h.get('_last_notif_tick_at') or 0)>=2):
                try:
                    con=_cfg.open_unified_db(DB_PATH, readonly=False, timeout=1.0)
                    try:
                        run_notification_background_hook(con,h)
                        if not h.get('session_verified'):
                            run_background_ops_hook(con,h)
                    finally:
                        con.close()
                except sqlite3.Error:
                    h['notification_bg_status']={'ok':False,'reason':'storage_unavailable'}
            growth=bool(allow_sidebar_wake and BGO and burst_sidebar_ready(h))
            delay=min(0.32 if growth else 1,max(0,end-time.time()))
            if allow_sidebar_wake:
                if wait_sidebar_or_timeout(h,delay):
                    return
                if growth and not STOP.exists() and end-time.time()>0.05 and DB_PATH is not None and DB_PATH.is_file():
                    try:
                        con=_cfg.open_unified_db(DB_PATH, readonly=False, timeout=0.2)
                        try:
                            sample_unread_growth(con,h)
                        finally:
                            con.close()
                    except (sqlite3.Error,OSError,ValueError,TypeError) as exc:
                        h['sidebar_growth_error']=type(exc).__name__
            else:
                # 4077: Wake immediately (<5ms) if GPT worker just produced a ready draft!
                try:
                    import inbox_pipeline as _inb_wake
                    if _inb_wake.wait_draft_ready_wake(delay):
                        return
                except Exception:
                    time.sleep(delay)
    write(state='starting')
    # P0-01 & P1-01: Execute formal coordinated account startup recovery BEFORE entering any business loop!
    # Only hold the long-lived app run-cycle lease when actually staying running (not stop_after_bootstrap)!
    boot_rec = bootstrap_background_startup(
        h,
        base_root=base_root,
        boot_session_key=boot_session_key,
        hold_session_lease=(not stop_after_bootstrap),
    )
    if not boot_rec.get('ready_for_business'):
        write(
            state='account_recovery_blocked',
            error='startup_recovery_failed',
            detail=f'启动恢复未完成（待清理账号={boot_rec.get("pending_cleanup_count", 0)}），禁止进入正常业务状态',
        )
        lock.close()
        return boot_rec
    if stop_after_bootstrap:
        write(state='bootstrap_completed')
        lock.close()
        return boot_rec
    deferred_suffix=None
    last=None;last_good_room=None;last_scope=None;last_rid=None;last_static_db=0.0;last_global_merge=0.0
    last_db_verify=0.0;last_window_check=0.0;last_discovery=0.0;last_compat=0.0
    last_window_state=None;last_discovery_ok=False;overlap_tries=0;next_overlap_retry=0.0
    import account_switch as _asw_loop
    import account_registry as _areg_loop
    def _open_active_store(*, readonly=None):
        """P0 #2 & #3: Open Store strictly via synchronized multi-account context; NEVER open legacy DB."""
        sr = _asw_loop.sync_runtime_context_with_registry(base_root=base_root, require_verified=True)
        if sr.get('multi_account'):
            if not sr.get('operable'):
                raise RuntimeError(f"账号不可执行({sr.get('reason')})")
            return Store(None, PROFILE, account_uuid=sr['active_account_uuid'], base_root=base_root, readonly=readonly)
        return Store(ROOT, PROFILE, readonly=readonly)
    DB_PATH=None
    try:
        if not _areg_loop.registry_exists(base_root):
            DB_PATH=db_path(PROFILE)
    except Exception:
        DB_PATH=None
    native_baseline=None
    while not STOP.exists():
        h['poll_ticks']=h.get('poll_ticks',0)+1
        try:
            # P0 #2 & P0 #3: Synchronize background worker with accounts.sqlite3 EVERY tick BEFORE any DB/AI/send!
            sync_st = _asw_loop.sync_runtime_context_with_registry(base_root=base_root, require_verified=True)
            if sync_st.get('multi_account'):
                h['multi_account_mode'] = True
                h['active_account_uuid'] = sync_st.get('active_account_uuid') or ''
                h['account_status'] = sync_st.get('account_status') or ''
                h['context_generation'] = sync_st.get('context_generation')
                h['account_sync_reason'] = sync_st.get('reason') or ''
                if sync_st.get('changed'):
                    last=None;last_good_room=None;last_scope=None;last_rid=None;native_baseline=None;last_db_verify=0.0
                if not sync_st.get('operable'):
                    DB_PATH = None
                    h['storage_ok'] = (sync_st.get('reason') != 'storage_unavailable')
                    write(
                        state='account_standby',
                        error=None if sync_st.get('ok') else sync_st.get('reason'),
                        detail=f"多账号安全待机：{sync_st.get('reason')}",
                        exit_code=None,
                    )
                    nap(2.0)
                    continue
                DB_PATH = Path(sync_st['db_path'])
            elif DB_PATH is None:
                DB_PATH = db_path(PROFILE)
            if DB_PATH is None or not DB_PATH.parent.is_dir():
                h['storage_ok']=False
                if not h.get('_storage_disconnected_at'):
                    h['_storage_disconnected_at']=time.time()
                # 外接盘断开期间仅在已核实账号上下文有效时暂存到本地持久化待写队列，重连后按账号幂等补写。
                try:
                    ometa={};opage=read(ometa)
                    if spool_offline(opage[0],opage[1],ometa,base_root=base_root):
                        h['last_ok_read']=time.time()
                except Exception:
                    pass
                h['offline_queue_count']=offline_queue_count(h.get('active_account_uuid') or None)
                raise OSError(errno.ENOENT,'disk')
            if time.time()-last_db_verify>=30:
                import db_resilience as _dbr
                vol_chk = _dbr.check_storage_volume(DB_PATH)
                h['storage_resilience'] = vol_chk
                ok,why=verify_db(DB_PATH)
                h['storage_ok']=bool(ok and vol_chk.get('available', True));h['db_identity']=why
                if not ok:
                    if why=='missing':
                        try:
                            ometa={};opage=read(ometa)
                            if spool_offline(opage[0],opage[1],ometa,base_root=base_root):
                                h['last_ok_read']=time.time()
                        except Exception:
                            pass
                        h['offline_queue_count']=offline_queue_count(h.get('active_account_uuid') or None)
                    raise ReaderError('db_identity_'+why,None,'数据库身份或完整性校验失败')
                if not h.get('multi_account_mode'):
                    publish_path(DB_PATH)
                last_db_verify=time.time()
                # Build 4055: Zero-cost network reachability tracking + automatic reconnect recovery trigger
                try:
                    net_chk = _dbr.check_network_reachable()
                    if net_chk.get('reachable') is False:
                        h['network_reachable'] = False
                        if not h.get('_network_offline_at'):
                            h['_network_offline_at'] = time.time()
                    elif net_chk.get('reachable') is True:
                        h['network_reachable'] = True
                except Exception:
                    pass
                if time.time()-float(h.get('_last_online_backup_at') or 0)>=3600:
                    try:
                        h['last_wal_checkpoint'] = _dbr.checkpoint_wal(DB_PATH, max_wal_bytes=2 * 1024 * 1024, mode='PASSIVE')
                        bak_r = _dbr.run_periodic_online_backup(DB_PATH, min_interval_sec=3600.0, max_keep=12)
                        h['last_online_backup'] = bak_r
                        h['_last_online_backup_at'] = time.time()
                        _dbr.rotate_logs_and_cleanup_tmp(HERE)
                    except Exception:
                        pass
                elif time.time() - float(h.get('_last_wal_check_at') or 0) >= 600:
                    try:
                        h['last_wal_checkpoint'] = _dbr.checkpoint_wal(DB_PATH, max_wal_bytes=2 * 1024 * 1024, mode='PASSIVE')
                        h['_last_wal_check_at'] = time.time()
                    except Exception:
                        pass
                if NW is not None:
                    NW.start_stream()
                # P0-04 & P0-06/P0-08 (Build 4032): Startup boot_session rotation + strictly local memory/decision/notification ticks
                try:
                    _ms=_open_active_store()
                    try:
                        if h.get('_storage_disconnected_at'):
                            _dbr.record_disconnect_window(_ms.db, h['_storage_disconnected_at'], time.time())
                            h['_storage_disconnected_at'] = None
                        if h.get('_network_offline_at') and h.get('network_reachable') is True:
                            _dbr.record_network_reconnect(_ms.db, h['_network_offline_at'], time.time())
                            h['_network_offline_at'] = None
                        run_real_send_startup_once(_ms.db, h)
                        try:
                            import draft_session as _ds
                            import inbox_pipeline as _inb
                            h['draft_access'] = _ds.poll(_ms.db, dingtalk_pid=h.get('dingtalk_pid'))
                            h['draft_access_detail'] = _ds.status_detail(_ms.db)
                            _inb.start_worker(_ms.db)
                            h['dm_rules_version'] = 3
                        except Exception:
                            pass
                        run_notification_background_hook(_ms.db, h, force=False, min_interval_sec=2.0)
                        run_memory_background_hook(_ms.db, h, force=False, min_interval_sec=30.0, batch_size=20)
                        run_decision_background_hook(_ms.db, h, force=False, min_interval_sec=10.0, batch_size=20)
                    finally:
                        _ms.close()
                except Exception:
                    pass
            def _apply_window_probe(ws_obj):
                h['window_probe_ts']=time.time()
                if ws_obj.get('dingtalk_pid'):
                    h['dingtalk_pid']=int(ws_obj['dingtalk_pid'])
                elif ws_obj.get('state')=='app_not_running' or ws_obj.get('window_mode_7')=='app_not_running':
                    h['dingtalk_pid']=None
                    try:
                        import native_multiroom as _nmr_rst
                        _nmr_rst.reset_state()
                    except Exception:
                        pass
                h['window_state']=ws_obj.get('state')
                h['window_mode_7']=ws_obj.get('window_mode_7') or ws_obj.get('state')
                h['window_active']=ws_obj.get('active')
                h['window_occluded']=ws_obj.get('occluded')
                h['window_onscreen']=ws_obj.get('onscreen')
                h['window_fully_covered']=ws_obj.get('fully_covered')
                h['window_covered_ratio']=ws_obj.get('covered_ratio')
                # 4080: unattended (screen-locked / display-asleep) sessions stay fully
                # operational via pure AX; keep the state visible for diagnostics & audits.
                h['screen_locked']=bool(ws_obj.get('screen_locked'))
                h['display_asleep']=bool(ws_obj.get('display_asleep'))
                h['unattended_session']=bool(ws_obj.get('unattended_session')
                                            or ws_obj.get('screen_locked') or ws_obj.get('display_asleep'))
                h['window_input_box']=ws_obj.get('input_box')
                h['window_number']=ws_obj.get('number')
                h['window_count']=ws_obj.get('window_count')
                h['chat_window_count']=ws_obj.get('chat_window_count')
                h['window_bound']=bool(ws_obj.get('window_bound')) if 'window_bound' in ws_obj else None
                h['input_state']=ws_obj.get('input_state') or 'unknown'
                h['ime_composing']=bool(ws_obj.get('ime_composing', False))
                h['user_typing']=bool(ws_obj.get('user_typing', False))
                if ws_obj.get('input_box_verified') and (ws_obj.get('window_bound') is not False):
                    h['input_box_verified']=True
                    h['input_box_empty']=bool(ws_obj.get('input_box_empty'))
                    h['input_box_not_empty']=(not bool(ws_obj.get('input_box_empty')))
                else:
                    h['input_box_verified']=False
                    h.pop('input_box_empty', None)
                    h.pop('input_box_not_empty', None)
                h['window_bounds']=None if not ws_obj.get('w') else [ws_obj.get('x'),ws_obj.get('y'),ws_obj.get('w'),ws_obj.get('h')]

            _cd_active = int((h.get('execution_bg_status') or {}).get('countdown_waiting') or 0) > 0
            _prev_fail_probe = h['failures'] > 0 or h.get('state') in ('app_not_running', 'window_not_found', 'non_chat_page', 'window_minimized', 'other_space', 'app_hidden')
            if _prev_fail_probe or h.get('_force_bottom_reverify') or time.time()-last_window_check>=(1.0 if _cd_active else 5.0):
                ws=window_state()
                _apply_window_probe(ws)
                last_window_state=ws.get('state')
                last_window_check=time.time()
            if scrolling():
                # S0-03 (Build 4030): If user starts scrolling during an active countdown, invalidate bottom evidence & cancel promptly!
                h['in_history_browse_mode']=True
                h['bottom_evidence_trusted']=False
                if h.get('storage_ok') and int((h.get('execution_bg_status') or {}).get('countdown_waiting') or 0) > 0:
                    try:
                        s_sc = _open_active_store()
                        try:
                            run_execution_background_hook(s_sc.db, h, force=True, min_interval_sec=0.0)
                        finally:
                            s_sc.close()
                    except Exception:
                        pass
                write()
                nap(.5);continue
            prev_failed=h['failures']>0 or h['state'] in ('retry','permission_missing','storage_unavailable','write_failed','window_recovered') or h['state'] in WINDOW_REASONS
            metadata={}
            page=read(metadata,allow_native=True)
            if metadata.get('reader_path')=='native_table':
                # P0-02: Stage native probe into a working copy (`work_h`) and only publish an
                # atomic verified snapshot once full verification succeeds — NEVER clobber the
                # live published `h` with transient `account_verified=False` mid-send!
                # Genuine account/PID/window/room failures still fail-closed immediately.
                last=last_good_room=last_scope=last_rid=None
                deferred_suffix=None
                _nt_now=time.time()
                _nt_prev_snap=h.get('verified_snapshot') if isinstance(h.get('verified_snapshot'), dict) else None
                work_h=dict(h)
                work_h.update(
                    reader_path='native_table',
                    native_visible_rows=sum(r[1] in ('self','other') for r in page[1]),
                    session_verified=False,active_room_id=None,account_verified=False,live_account_verified=False,
                    window_bound=False,bottom_evidence_trusted=False,input_box_verified=False,
                    input_box_empty=False,input_box_not_empty=False,_force_bottom_reverify=True,
                    account_evidence_source='native_read_only',native_overlap=0,
                    native_history_status='not_verified',native_account_confirmed=False,
                    native_reply_status='history_only',
                )
                work_h.pop('native_matched_room_id',None)
                work_h.pop('transient_probe_status',None)
                _nt_pid=work_h.get('dingtalk_pid')
                _nt_ok=None
                _nt_acct={}
                _nt_fb=None
                if DB_PATH.is_file() and work_h.get('storage_ok') and _nt_pid and int(work_h.get('chat_window_count') or 0)==1:
                    _nt_conn=_cfg.open_unified_db(DB_PATH, readonly=True, timeout=2.0)
                    try:
                        _nt_acct=resolve_real_account_evidence(_nt_conn,observed_dingtalk_pid=_nt_pid,window_readable=True)
                    finally:
                        _nt_conn.close()
                    # Auto-reverify same DingTalk account after app restart using multi-factor public UI proof!
                    if (_nt_acct.get('account_evidence_source')=='account_reconfirm_required_after_app_restart'
                            and _nt_acct.get('historical_account_binding_valid')
                            and time.time()-float(h.get('_last_restart_reverify_at') or 0)>=3.0):
                        h['_last_restart_reverify_at']=time.time()
                        try:
                            _rv_store=_open_active_store()
                            try:
                                _rv_res=try_auto_reverify_after_restart(_rv_store.db, int(_nt_pid), page=page)
                                work_h['restart_reverify_status']=_rv_res
                            finally:
                                _rv_store.close()
                        except Exception as _rv_exc:
                            work_h['restart_reverify_status']={'ok':False,'reason':'exc:'+type(_rv_exc).__name__}
                    _nt_expected_acct = ''
                    _nt_conn=_cfg.open_unified_db(DB_PATH, readonly=True, timeout=2.0)
                    try:
                        _nt_expected_acct=_db_acct(_nt_conn)
                        _nt_acct=resolve_real_account_evidence(_nt_conn,observed_dingtalk_pid=_nt_pid,window_readable=True)
                        work_h['account_evidence_source']=_nt_acct.get('account_evidence_source','native_read_only')
                        work_h.update(native_overlap_info(_nt_conn,page))
                        _nt_ok=native_history_guard(_nt_conn,page,_nt_pid)
                        _nt_room_exists=bool(_nt_conn.execute(
                            "SELECT 1 FROM conversations WHERE title=? AND platform='dingtalk' AND account_id=? LIMIT 1",
                            (page[0],_nt_expected_acct),
                        ).fetchone())
                        if not _nt_ok and not scrolling():
                            _nt_fb=native_authorized_fallback(_nt_conn,page,metadata,_nt_pid)
                    finally:
                        _nt_conn.close()
                    if (not _nt_ok and not _nt_fb and not _nt_room_exists and not scrolling()
                            and _nt_acct.get('live_account_verified') and _nt_acct.get('account_id')==_nt_expected_acct
                            and metadata.get('read_only') and metadata.get('native_bottom')):
                        _reg_key=(int(_nt_pid), str(page[0]))
                        if time.monotonic() >= float(_REGISTER_SKIP_CACHE.get(_reg_key, 0.0)):
                            _reg_res=register_new_native_conversation(ROOT, page, metadata, int(_nt_pid))
                            work_h['native_register_status']=_reg_res.get('status')
                            if _reg_res.get('ok'):
                                work_h['native_history_status']='registered'
                                work_h['native_account_confirmed']=True
                                work_h['native_last_register_room_id']=_reg_res.get('room_id')
                                native_baseline=None
                                _nt_conn_r=_cfg.open_unified_db(DB_PATH, readonly=True, timeout=2.0)
                                try:
                                    work_h.update(native_overlap_info(_nt_conn_r,page))
                                    _nt_ok=native_history_guard(_nt_conn_r,page,_nt_pid)
                                finally:
                                    _nt_conn_r.close()
                            else:
                                _REGISTER_SKIP_CACHE[_reg_key]=time.monotonic()+15.0
                if _nt_ok:
                    work_h['native_account_confirmed']=True
                    if _nt_ok[1]==work_h['native_visible_rows']:
                        work_h['native_history_status']='up_to_date'
                    elif not scrolling():
                        work_h['native_history_status']=save_native_history(ROOT,page,metadata,_nt_pid)
                        if work_h['native_history_status']=='stored':
                            work_h['native_last_store_at']=time.time()
                        try:
                            import group_rules as _gr_diag
                            _gmd = _gr_diag.last_mention_diag()
                            if _gmd:
                                work_h['native_last_group_mention_diag'] = _gmd
                        except Exception:
                            pass
                elif _nt_fb and not scrolling():
                    work_h['native_account_confirmed']=True
                    _fb_res=save_native_history(ROOT,page,metadata,_nt_pid,allow_authorized_fallback=True)
                    work_h['native_history_status']=_fb_res
                    if _fb_res in ('stored','reanchored'):
                        if _fb_res=='stored':
                            work_h['native_last_store_at']=time.time()
                        else:
                            # Cold baseline re-anchor NEVER back-replies to pre-existing messages!
                            native_baseline=None
                        _nt_conn2=_cfg.open_unified_db(DB_PATH, readonly=True, timeout=2.0)
                        try:
                            work_h.update(native_overlap_info(_nt_conn2,page))
                            _nt_ok=native_history_guard(_nt_conn2,page,_nt_pid)
                        finally:
                            _nt_conn2.close()
                if _nt_ok and work_h['native_history_status'] in ('stored','up_to_date','reanchored'):
                    import native_reply
                    _nt_store=_open_active_store()
                    try:
                        if prev_failed:native_baseline=None
                        native_baseline,work_h['native_reply_status']=native_reply.cycle(_nt_store,work_h,page,metadata,native_baseline)
                    finally:
                        _nt_store.close()
                elif (_nt_ok and not prev_failed and native_baseline and work_h['native_history_status']=='page_changed'
                      and native_baseline[:3]==(_nt_ok[0],_nt_pid,work_h.get('window_number'))
                      and 0<=time.time()-native_baseline[3]<=15 and not scrolling()):
                    work_h['native_reply_status']='recheck_page_changed'
                else:
                    native_baseline=None

                _nt_status=str(work_h.get('native_reply_status') or '')
                _nt_verified=bool(
                    work_h.get('session_verified')
                    and work_h.get('account_verified')
                    and work_h.get('live_account_verified')
                    and work_h.get('window_bound')
                    and work_h.get('bottom_evidence_trusted')
                    and work_h.get('active_room_id')
                )
                _TRANSIENT_REPLIES={
                    'window_changed','waiting_bottom','waiting_window',
                    'recheck_window_changed','recheck_waiting_bottom',
                    'recheck_page_changed','recheck_unverified_tail','recheck_waiting_window',
                }
                _prev_snap_fresh=bool(
                    _nt_prev_snap
                    and 0 <= (_nt_now - float(_nt_prev_snap.get('captured_at') or 0)) <= 8.0
                    and _nt_prev_snap.get('dingtalk_pid') == _nt_pid
                    and _nt_prev_snap.get('window_number') == work_h.get('window_number')
                    and (_nt_ok is not None and _nt_prev_snap.get('active_room_id') == _nt_ok[0])
                    and _nt_acct.get('live_account_verified')
                    and _nt_acct.get('account_id') == _nt_expected_acct
                    and work_h.get('storage_ok')
                    and int(work_h.get('chat_window_count') or 1) == 1  # 4074: auxiliary windows are harmless
                    and not scrolling()
                )
                if _nt_verified:
                    _seq=int(h.get('snapshot_seq') or 0)+1
                    _snap_ts=time.time()
                    work_h['snapshot_seq']=_seq
                    work_h['compatibility_state']='compatible'
                    work_h['compatibility_caps']={
                        'chat_body': 'native_table',
                        'input_box': ('ok' if work_h.get('input_box_verified') else 'unknown'),
                        'sender_names': 'native_ax',
                        'session_list': 'native_sidebar',
                        'window_state': str(work_h.get('window_mode_7') or work_h.get('window_state') or 'visible'),
                    }
                    work_h['verified_snapshot']={
                        'snapshot_seq': _seq,
                        'captured_at': _snap_ts,
                        'account_id': work_h.get('account_id'),
                        'account_verified': True,
                        'live_account_verified': True,
                        'account_evidence_source': work_h.get('account_evidence_source'),
                        'dingtalk_pid': work_h.get('dingtalk_pid'),
                        'window_number': work_h.get('window_number'),
                        'active_room_id': work_h.get('active_room_id'),
                        'visible_tail_event_id': work_h.get('visible_tail_event_id'),
                        'latest_db_event_id': work_h.get('latest_db_event_id'),
                        'bottom_evidence_trusted': True,
                        'session_verified': True,
                        'window_bound': True,
                        'chat_window_count': work_h.get('chat_window_count'),
                        'window_count': work_h.get('window_count'),
                        'window_mode_7': work_h.get('window_mode_7'),
                        'reader_path': 'native_table',
                        'input_box_verified': work_h.get('input_box_verified'),
                        'input_box_empty': work_h.get('input_box_empty'),
                        'input_state': work_h.get('input_state'),
                    }
                    work_h.pop('transient_probe_status', None)
                    h.clear(); h.update(work_h)
                    _pub_state='native_listening' if (native_baseline and not _nt_status.startswith('recheck_')) else 'native_history'
                elif _nt_status in _TRANSIENT_REPLIES and _prev_snap_fresh:
                    # Preserve last verified atomic snapshot across brief composer-write / redraw ripples!
                    h['transient_probe_status']=_nt_status
                    h['native_reply_status']=_nt_status
                    h['native_history_status']=work_h.get('native_history_status')
                    h['native_visible_rows']=work_h.get('native_visible_rows')
                    if work_h.get('native_last_store_at'):
                        h['native_last_store_at']=work_h['native_last_store_at']
                    if work_h.get('native_last_queue_check_at'):
                        h['native_last_queue_check_at']=work_h['native_last_queue_check_at']
                        h['native_last_queue_result']=work_h.get('native_last_queue_result')
                        h['native_last_queue_tail']=work_h.get('native_last_queue_tail')
                    _pub_state='native_listening'
                else:
                    # Genuine failure or parked on an unauthorized/unconfigured contact:
                    # Keep session_verified=False & active_room_id=None (NEVER allow sends to current room),
                    # while publishing the TRUE account verdict so multi-room coordination can still serve
                    # OTHER authorized contacts (4075 P0-1)!
                    _nt_acct_ok=bool(_nt_acct.get('live_account_verified') and _nt_acct.get('account_id')==_nt_expected_acct)
                    if _nt_acct_ok:
                        work_h['account_id']=_nt_expected_acct
                        work_h['account_verified']=True
                        work_h['live_account_verified']=True
                        work_h['account_evidence_source']=_nt_acct.get('account_evidence_source','user_reconfirmed_binding')
                        work_h['_live_account_read_at']=_nt_now
                    work_h['snapshot_seq']=int(h.get('snapshot_seq') or 0)+1
                    work_h.pop('verified_snapshot', None)
                    work_h['transient_probe_status']=_nt_status or 'unverified'
                    h.clear(); h.update(work_h)
                    _pub_state='native_history' if _nt_ok else 'native_read_only'
                _mr_switched=False
                if DB_PATH.is_file() and h.get('storage_ok') and _nt_pid and not scrolling():
                    try:
                        _mr_store=_open_active_store()
                        try:
                            run_notification_background_hook(_mr_store.db, h, force=False, min_interval_sec=2.0)
                            import native_multiroom as _nmr
                            # 4075 P0-1: pass true verified-account verdict (separate from whether the currently
                            # displayed chat is an authorized contact), so parking on an unauthorized contact
                            # NEVER blocks other authorized contacts from receiving/sending!
                            _mr_acct_ok=bool(
                                _nt_verified
                                or (_nt_acct.get('live_account_verified') and _nt_acct.get('account_id')==_nt_expected_acct)
                            )
                            _mr_rep=_nmr.tick(
                                _mr_store.db, h,
                                active_room_id=h.get('active_room_id'),
                                active_title=page[0],
                                pid=_nt_pid,
                                account_verified=_mr_acct_ok,
                            )
                            h['native_multiroom_status']=_mr_rep
                            _mr_switched=bool(_mr_rep.get('action') in ('switched','restored_origin'))
                            # Keep public-UI account fingerprint fresh for zero-friction restart recovery!
                            if _nt_verified and time.time()-float(h.get('_last_ui_fp_at') or 0)>=45.0:
                                refresh_account_ui_fingerprint(_mr_store.db, int(_nt_pid), scan_data=_nmr.last_scan_data())
                                h['_last_ui_fp_at']=time.time()
                            # Cleanly resolve transient room-less read-pause gaps (app_not_running / non_chat_page)
                            if _nt_verified and h.get('sync_gap_state')=='read_paused':
                                with _mr_store.db:
                                    _mr_store.db.execute(
                                        "UPDATE sync_gaps SET state='resolved', resolved_at=?, updated_at=?, evidence='native_listening_recovered' WHERE room IS NULL AND state!='resolved'",
                                        (time.time(), time.time()),
                                    )
                                h['sync_gap_state']='ok'; h['sync_gap_reason']=None; h['sync_gap_since']=None
                        finally:
                            _mr_store.close()
                    except Exception as _mr_exc:
                        h['native_multiroom_status']={'ok':False,'error':type(_mr_exc).__name__}
                write(state=_pub_state,last_ok_read=time.time(),failures=0,error=None,detail=None,exit_code=None)
                _mr_for_send=bool(_mr_switched and isinstance(h.get('native_multiroom_status'),dict) and h['native_multiroom_status'].get('reason')=='draft_ready_to_send')
                _wake_now=False
                try:
                    import inbox_pipeline as _inb_wk2
                    _wake_now=_inb_wk2.has_fresh_draft_ready_wake(max_age=1.5)
                except Exception:
                    pass
                nap(0.12 if _mr_for_send else (0.35 if _mr_switched else (0.08 if _wake_now else 2)));continue
            native_baseline=None
            h.pop('native_reply_status',None)
            h['reader_path']='web'
            for _nt_key in ('native_overlap','native_matched_room_id','native_visible_rows','native_account_confirmed','native_history_status'):
                h.pop(_nt_key,None)
            read_at=time.time()
            if prev_failed:
                h['recoveries']=h.get('recoveries',0)+1;h['last_recovery_at']=read_at
                h['_force_bottom_reverify']=True
            h['last_ok_read']=read_at;h['session_verified']=True
            scope=json.dumps([metadata.get('room_meta'), metadata.get('sender_evidence')],sort_keys=True)
            changed=page!=last or scope!=last_scope or not h.get('active_room_id')
            if last is not None and page[0]!=last[0]:
                write(state='session_changed',last_ok_read=read_at,error=None,detail=None,exit_code=None,
                      failures=0,session_verified=True)
            has_waiting_dec = int((h.get('decision_bg_status') or {}).get('waiting_batch_count') or 0) > 0
            discovery_interval=sidebar_interval(h)
            sidebar_wake=h.get('_sidebar_wake_at',0)>last_discovery and passive_sidebar_ready(h)
            force_bottom = bool(h.get('_force_bottom_reverify'))
            due = force_bottom or sidebar_wake or should_run_static_page_tick(h, last_static_db) or time.time()-last_discovery>=discovery_interval
            if not changed and not due and deferred_suffix is None:
                # P0-08 (Build 4032) & P0-01/P0-02 (Build 4047): Keep notification polling, static-page zero-new
                # batch re-verification, and baseline/GPT recovery active even on static chat pages!
                if h.get('storage_ok') and DB_PATH is not None and DB_PATH.is_file() and (time.time()-float(h.get('_last_bgops_tick_at') or 0)>=5 or time.time()-float(h.get('_last_notif_tick_at') or 0)>=2):
                    try:
                        _ns = _open_active_store()
                        try:
                            run_real_send_startup_once(_ns.db, h)
                            run_notification_background_hook(_ns.db, h, force=False, min_interval_sec=2.0)
                            run_multi_contact_followup_tick(_ns.db, h)
                            if h.get('active_room_id') and auto_sync.has_incomplete_batch(_ns.db, h['active_room_id'])[0]:
                                if recheck_visible_batch(_ns.db, h, h['active_room_id'], live_rows=page[1]):
                                    h['last_badge_recheck'] = time.time()
                            if _ns.db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_test_pairs'").fetchone():
                                try:
                                    import scoped_reply
                                    scoped_reply.recover_same_pid_baselines(_ns.db, live_dt_pid=h.get('dingtalk_pid'))
                                    scoped_reply.observe_baseline(_ns.db, h, page[0], page[1])
                                except Exception as _bexc:
                                    h['ack_baseline_error'] = type(_bexc).__name__
                            run_foreground_capture_hook(_ns.db, h, store=_ns, force=False, min_interval_sec=10.0)
                            run_background_ops_hook(_ns.db, h, store=_ns, origin_room_title=page[0], force=False, min_interval_sec=5.0)
                        finally:
                            _ns.close()
                    except Exception:
                        pass
                write(state='waiting_for_new_page',last_ok_read=read_at,error=None,detail=None,exit_code=None,
                      failures=0,session_verified=bool(h.get('active_room_id')))
                nap(compute_static_nap_sec(h, min(2.0,sidebar_interval(h))),allow_sidebar_wake=True);continue
            pending_before_open=count_pending()
            s=_open_active_store()
            try:
                h['storage_ok']=True;h['db_identity']='ok'
                run_real_send_startup_once(s.db, h)
                # Drain transient banners before committing a new visible tail;
                # otherwise the very message to match becomes its own baseline.
                run_notification_background_hook(s.db, h, force=changed or sidebar_wake, min_interval_sec=2.0)
                run_foreground_capture_hook(s.db, h, store=s, force=False, min_interval_sec=10.0)
                replayed=drain_offline_queue(s)
                if replayed:
                    h['last_offline_replay_at']=time.time()
                h['offline_queue_count']=offline_queue_count()
                # 兼容性：按条件重新探测，而不是只读旧结果；60 秒内强制重探覆盖窗口恢复/发现恢复
                if time.time()-last_compat>=60 or h.get('compatibility_state') in ('unknown','stale') or (
                        page[1] and h.get('compatibility_state')=='structure_not_visible' and time.time()-last_compat>=4):
                    named=any(r[1]=='other' and str(r[2] or '') not in ('','身份未确认') for r in page[1])
                    res=compat_check(db=s.db,runtime={'chat_body':'ok' if page[1] else 'empty','sender_names':'named' if named else 'limited'})
                    h['compatibility_state']=res.get('status')
                    h['compatibility_checked_at']=res.get('last_check')
                    h['compatibility_validated_at']=res.get('last_validated')
                    h['compatibility_caps']=res.get('capabilities')
                    last_compat=time.time()
                c0=s.db.total_changes
                before_ev,before_pd=s.stats(page[0])
                before_rev=s.db.execute('select count(*) from revisions').fetchone()[0]
                before_max_id=s.db.execute('select coalesce(max(id),0) from events').fetchone()[0]
                room_id=last_rid
                previous_tail=h.get('latest_db_event_id') if room_id and changed and last and last[0]==page[0] else None
                if changed:
                    reconcile(s,page[0],page[1],metadata.get('sender_evidence'),metadata.get('room_meta'))
                    room_id=s.last_room_id
                if room_id is None:
                    # Never recover an isolated page by looking up a similar title.
                    last=last_good_room=last_scope=last_rid=None
                    write(state='session_ambiguous',session_verified=False,events=0,
                          error='session_ambiguous',detail='identity_isolated',failures=0)
                    nap(2);continue
                last,last_scope,last_rid=page,scope,room_id
                h['active_room_id']=room_id
                h.pop('current_room_title', None)
                # P0-03 (Build 4029) & S0-03 (Build 4030): Real account evidence with observed self-label switch detection!
                obs_self = str(metadata.get('self_label') or '').strip()
                if not obs_self:
                    for _r in (page[1] or []):
                        if len(_r) >= 3 and _r[1] == 'self':
                            _cand = str(_r[2] or '').strip()
                            if _cand and _cand not in ('我', '本人', '身份未确认'):
                                obs_self = _cand
                                break
                acct_ev=resolve_real_account_evidence(s.db, observed_self_label=(obs_self or None), observed_dingtalk_pid=h.get('dingtalk_pid'), window_readable=True)
                h['account_id']=acct_ev['account_id']
                h['account_verified']=acct_ev['account_verified']
                h['live_account_verified']=acct_ev['live_account_verified']
                h['_live_account_read_at']=read_at if h['live_account_verified'] else 0
                h['historical_account_binding_valid']=acct_ev['historical_account_binding_valid']
                h['account_evidence_source']=acct_ev['account_evidence_source']
                h['account_verified_at']=acct_ev['account_verified_at']
                h['account_confidence']=acct_ev['account_confidence']
                if room_id is not None:
                    with s.db:s.t.resolve_pending(room_id=room_id)
                overlap_rows=None
                if changed:
                    overlap_tries=3
                    next_overlap_retry=time.monotonic()+30
                elif not overlap_tries and time.monotonic()>=next_overlap_retry:
                    next_overlap_retry=time.monotonic()+30
                    if room_id and pending_relevant(s.db,room_id):
                        overlap_tries=1
                        h['static_overlap_rechecks']=h.get('static_overlap_rechecks',0)+1
                if (overlap_tries and room_id and pending_relevant(s.db,room_id)
                        and not h.get('user_typing') and not h.get('ime_composing')):
                    import passive_overlap
                    overlap_tries-=1
                    try:
                        overlap_rows=passive_overlap.try_overlap(s,h,page,metadata,scrolling=scrolling,
                                                                 window_ok=lambda:same_passive_window(h,single_chat=True))
                        if overlap_rows:
                            previous_tail=None
                            overlap_tries=0
                            h['passive_overlap_verified']=h.get('passive_overlap_verified',0)+1
                    except (sqlite3.Error,ValueError,TypeError,OSError) as exc:
                        h['passive_overlap_error']=type(exc).__name__
                last_static_db=time.time()
                if time.time()-last_global_merge>=120:
                    with s.db:s.t.resolve_pending()
                    last_global_merge=time.time()
                new_ids=[r[0] for r in s.db.execute('select id from events where id>? order by id',(before_max_id,)).fetchall()]
                if (not new_ids and not overlap_rows and h.get('live_account_verified')
                        and auto_sync.has_incomplete_batch(s.db,room_id)[0]):
                    ws_now=window_state()
                    if ws_now.get('ok') and ws_now.get('dingtalk_pid')==h.get('dingtalk_pid'):
                        _apply_window_probe(ws_now)
                        last_window_check=time.time()
                        if recheck_before_sidebar(s.db,h,room_id,page,metadata.get('scroll_cursor'),scrolling()):
                            h['last_badge_recheck']=time.time()
                if (changed or new_ids) and room_id is not None:
                    with s.db:reconcile_discovery(s.db,new_event_ids=new_ids,current_room=page[0])
                    if new_ids and NW is not None:
                        try:
                            NW.reconcile_multichannel_with_events(s.db, room_id)
                        except Exception:
                            pass
                org=metadata.get('organization')
                if isinstance(org,str) and 0<len(org.strip())<=100 and room_id is not None:
                    with s.db:s.db.execute("""update identities set organization=? where room=? and sender_type='human'
                        and organization is null and exists(select 1 from conversations where id=? and kind='direct')""",(org.strip(),room_id,room_id))
                after_ev,after_pd=s.stats(page[0],room_id=room_id)
                pos=s.db.execute('select max(position) from context_events where room=?',(room_id,)).fetchone() if room_id is not None else None
                h['last_trusted_position']=pos[0] if pos and pos[0] is not None else None
                h['current_room_events']=after_ev
                sidebar_wake=sidebar_wake and passive_sidebar_ready(h)
                if sidebar_wake:
                    h['sidebar_wake_checks']=h.get('sidebar_wake_checks',0)+1
                if new_ids or sidebar_wake or time.time()-last_discovery>=discovery_interval or not last_discovery_ok:
                    payload=session_probe()
                    counts=discover_sessions(s.db,payload,'session_list',current_room=page[0],new_event_ids=new_ids)
                    if BGO and counts.get('list_hints'):
                        h['_last_list_hint_at']=time.time()
                        BGO.refresh_session_bursts(s.db,'dingtalk',h.get('account_id') or _db_acct(s.db),int(h.get('window_number') or 0))
                    ok=bool(payload.get('ok')) and bool(counts.get('session_rows'))
                    h['discovery_state']='ok' if ok else (payload.get('reason') or ('empty' if payload.get('ok') else 'unavailable'))
                    h['discovered_rows']=counts.get('session_rows',0)
                    last_discovery=time.time()
                    if ok and not last_discovery_ok:last_compat=0
                    last_discovery_ok=ok
                with s.db:
                    reconcile_discovery(s.db,new_event_ids=new_ids,current_room=page[0])
                # P0-01 + P1-02 (Build 4047): Periodically audit verified 0/0/0/0 self-tail open batches & superseded historical changed reviews
                try:
                    if auto_sync.reconcile_zero_new_open_batches(s.db):
                        h['last_zero_new_reconcile'] = time.time()
                    import personal_rules as _pr
                    _pr.archive_superseded_reviews(s.db)
                except Exception:
                    pass
                # P0-01..P0-06: Guarded non-current session sync cycle (silent multi-window ALWAYS wired; idle_auto_sync only when enabled & user idle)
                try:
                    def _r5_read_page():
                        m={};p=read(m)
                        return (p[0],p[1],m.get('sender_evidence'),m.get('room_meta'))
                    def _r5_scroll(direction_step, target_title):
                        import chat_walk as cw
                        cw.call(str(direction_step), title=target_title)
                        time.sleep(0.38)
                        return _r5_read_page()
                    extras=[]
                    def _read_extra():
                        extras.extend(read_verified_extra_pages(s.db,h,page[0]))
                        return extras
                    def _on_idle_room_synced(*, room_id, room_title, new_event_ids, is_user_active_fn):
                        import autopilot
                        import group_rules as _gr
                        import inbox_pipeline as _inb
                        import personal_rules as _dm
                        import scoped_reply as _sr
                        rule = _dm.get(s.db, room_id)
                        grule = _gr.get(s.db, room_id) if not rule else None
                        is_auto = bool((rule and rule.get('mode') == 'natural') or (grule and grule.get('mode') in ('at_auto', 'all_auto')))
                        is_draft = bool((rule and rule.get('mode') == 'draft') or (grule and grule.get('mode') == 'draft'))
                        if not is_auto and not is_draft:
                            return 'not_ai_enabled'
                        tail_id = int(new_event_ids[-1])
                        deadline = time.time() + 60.0
                        # Phase 6 P0-02: when multiple contacts have pending work, yield the
                        # single active chat promptly instead of blocking other rooms for 60s.
                        try:
                            other_pending = s.db.execute(
                                """SELECT 1 FROM session_sync_tasks
                                   WHERE room_id != ? AND task_state IN ('waiting_recheck','awaiting_open')
                                     AND (unread > 0 OR coalesce(awaiting_new_event,0)=1)
                                   UNION ALL
                                   SELECT 1 FROM inbox_draft_jobs
                                   WHERE room IS NOT ? AND status IN ('pending_analysis','waiting_batch','draft_ready')
                                   LIMIT 1""",
                                (room_id, room_id),
                            ).fetchone()
                        except Exception:
                            other_pending = None
                        effective_deadline = min(deadline, time.time() + 8.0) if other_pending else deadline
                        last_st = 'queued'

                        def _build_idle_room_h(return_rows=False):
                            rmeta = {}
                            rpage = read(rmeta)
                            rws = window_state()
                            if not (rpage and rpage[0] == room_title and rws.get('ok')):
                                return (None, None) if return_rows else None
                            rbot = verify_visible_chat_bottom(s.db, room_id, rpage[1], scroll_cursor=rmeta.get('scroll_cursor'))
                            racct = resolve_real_account_evidence(
                                s.db,
                                observed_self_label=rmeta.get('self_label'),
                                observed_dingtalk_pid=rws.get('dingtalk_pid') or h.get('dingtalk_pid'),
                            )
                            if not (rbot.get('bottom_evidence_trusted') and racct.get('live_account_verified') and racct.get('account_id') == _db_acct(s.db)):
                                return (None, None) if return_rows else None
                            now_idle = time.time()
                            out_h = dict(
                                h,
                                heartbeat=now_idle,
                                window_probe_ts=now_idle,
                                started=h.get('started') or now_idle,
                                state='ok',
                                active_room_id=room_id,
                                session_verified=True,
                                window_bound=bool(rws.get('window_bound', True)),
                                chat_window_count=int(rws.get('chat_window_count') or 1),
                                account_id=str(racct.get('account_id') or _db_acct(s.db)),
                                storage_ok=True,
                                auto_sync_paused=False,
                                in_history_browse_mode=bool(rbot.get('in_history_browse_mode', False)),
                                live_account_verified=True,
                                _live_account_read_at=now_idle,
                                bottom_evidence_trusted=True,
                                visible_tail_event_id=rbot.get('visible_tail_event_id') or tail_id,
                                latest_db_event_id=rbot.get('latest_db_event_id') or tail_id,
                                window_mode_7=rws.get('window_mode_7') or 'foreground_visible',
                                window_number=rws.get('number') or h.get('window_number'),
                                dingtalk_pid=rws.get('dingtalk_pid') or h.get('dingtalk_pid'),
                                user_typing=bool(rws.get('user_typing', False)),
                                ime_composing=bool(rws.get('ime_composing', False)),
                            )
                            return (out_h, rpage[1]) if return_rows else out_h

                        # Re-verify persistent test-nl-* baseline while DingTalk is open on this room AFTER restart
                        # (before queueing GPT!), capping baseline strictly before min(new_event_ids) so new incoming
                        # messages stay eligible and draft_session binds cleanly without false keychain_blocked!
                        try:
                            init_h, init_rows = _build_idle_room_h(return_rows=True)
                            if init_h and init_rows:
                                _sr.observe_baseline(
                                    s.db, init_h, room_title, init_rows,
                                    baseline_cap_event_id=min(int(x) for x in new_event_ids) - 1,
                                )
                                import draft_session as _ds
                                ds_st = _ds.poll(s.db, dingtalk_pid=init_h.get('dingtalk_pid'))
                                if ds_st == 'restoring':
                                    _ds_wait = time.time() + 2.5
                                    while time.time() < _ds_wait:
                                        ds_st = _ds.poll(s.db, dingtalk_pid=init_h.get('dingtalk_pid'))
                                        if ds_st != 'restoring':
                                            break
                                        time.sleep(0.15)
                        except Exception:
                            pass

                        _inb.enqueue_draft(s.db, room_id=room_id, new_event_ids=new_event_ids, source='current')
                        _inb.start_worker(s.db)

                        _last_hb_refresh = time.time()
                        while time.time() < effective_deadline:
                            active_now, _why = is_user_active_fn()
                            if active_now or STOP.exists():
                                return 'user_active'
                            if time.time() - _last_hb_refresh >= 3.0:
                                _last_hb_refresh = time.time()
                                try:
                                    # Build 4053 #3: Re-probe real live window state during GPT wait (never fake window_probe_ts!)
                                    _ws_wait = window_state()
                                    h['heartbeat'] = _last_hb_refresh
                                    if isinstance(_ws_wait, dict) and _ws_wait.get('ok'):
                                        h['window_probe_ts'] = _last_hb_refresh
                                        h['window_state'] = _ws_wait.get('state')
                                        h['window_mode_7'] = _ws_wait.get('window_mode_7') or _ws_wait.get('state')
                                        h['window_bound'] = bool(_ws_wait.get('window_bound')) if 'window_bound' in _ws_wait else h.get('window_bound')
                                        h['user_typing'] = bool(_ws_wait.get('user_typing', False))
                                        h['ime_composing'] = bool(_ws_wait.get('ime_composing', False))
                                    health(h)
                                except Exception:
                                    pass
                            jrow = s.db.execute(
                                "SELECT status FROM inbox_draft_jobs WHERE tail=? AND room=?",
                                (tail_id, room_id),
                            ).fetchone()
                            if not jrow:
                                return 'no_job'
                            last_st = str(jrow[0] or '')
                            if last_st in ('pending_analysis', 'waiting_batch'):
                                # Keep polling start_worker so once burst wait (5-8s) elapses,
                                # GPT starts IMMEDIATELY instead of sleeping until the 60s deadline!
                                try:
                                    _inb.start_worker(s.db)
                                except Exception:
                                    pass
                            if last_st == 'manual_review':
                                tmp_h = _build_idle_room_h()
                                try:
                                    import review_handoff as _rh
                                    if tmp_h:
                                        _rh.tick(s.db, tmp_h, suppress_notice=True)
                                except Exception:
                                    pass
                                if not autopilot.dispatch_new_review_popups(s.db, tmp_h or h):
                                    autopilot.refresh_review_popup(s.db, tmp_h or h, force_show=True)
                                return 'manual_review_notified_nonblocking'
                            if last_st == 'draft_ready':
                                if is_auto:
                                    sr_res = 'no_tmp_h'
                                    for _try_i in range(4):
                                        if is_user_active_fn()[0] or STOP.exists():
                                            return 'user_active'
                                        tmp_h = _build_idle_room_h()
                                        if not tmp_h:
                                            time.sleep(0.4)
                                            continue
                                        try:
                                            health(tmp_h)
                                        except Exception:
                                            pass
                                        sr_res = _sr.tick(s.db, tmp_h, dispatch=True, allow_idle_foreground=True)
                                        if sr_res == 'send_in_progress':
                                            wait_send = time.time() + 18.0
                                            last_ingest = 0.0
                                            while _sr.busy() and time.time() < wait_send:
                                                _act_now, _act_why = is_user_active_fn()
                                                # Our own real_send_executor temporarily writes the reply into DingTalk's
                                                # composer between prepare_message() and submit_once() — do NOT misclassify
                                                # `unsent_draft_present` as user takeover while `_sr.busy()` is active!
                                                if (_act_now and _act_why != 'unsent_draft_present') or STOP.exists():
                                                    return 'user_active'
                                                # Keep ingesting visible chat so the sent self bubble enters DB immediately for CONFIRMED_LOCAL!
                                                if time.time() - last_ingest >= 0.65:
                                                    last_ingest = time.time()
                                                    try:
                                                        cm = {}
                                                        cp = read(cm)
                                                        if cp and cp[0] == room_title and cp[1]:
                                                            reconcile(s, cp[0], cp[1], cm.get('sender_evidence'), cm.get('room_meta'))
                                                    except Exception:
                                                        pass
                                                time.sleep(0.25)
                                            out_st = _sr.last_dispatch_outcome()
                                            h['scoped_ack'] = out_st
                                            if out_st in ('CONFIRMED_LOCAL', 'DELIVERED'):
                                                return 'auto_replied'
                                            h['scoped_worker_error'] = _sr.last_dispatch_detail() or out_st
                                            try:
                                                health(h)
                                            except Exception:
                                                pass
                                            if out_st.startswith('waiting_safe_target'):
                                                time.sleep(0.5)
                                                continue
                                            break
                                        if sr_res in ('waiting_verified_window', 'waiting_visible_tail', 'waiting_safe_target'):
                                            time.sleep(0.45)
                                            continue
                                        break
                                    # Build 4052 #3 & #4: NEVER strand a generated draft silently!
                                    # If auto-send could not safely complete, promote to manual_review ->
                                    # pre-fill composer WITHOUT sending -> pop up desktop review card -> keep chat open!
                                    try:
                                        with s.db:
                                            changed=s.db.execute(
                                                "UPDATE inbox_draft_jobs SET status='manual_review' WHERE tail=? AND room=? AND status='draft_ready' AND NOT EXISTS (SELECT 1 FROM ack_claims WHERE tail=inbox_draft_jobs.tail)",
                                                (tail_id, room_id),
                                            ).rowcount
                                            if not changed:return 'claimed_or_state_changed'
                                            s.db.execute(
                                                "INSERT OR IGNORE INTO inbox_review(tail,room,reason,opened) VALUES(?,?,?,?)",
                                                (tail_id, room_id, 'review_draft', time.time()),
                                            )
                                            import message_ledger as _ml_fb
                                            _ml_fb.sync_from_inbox_job(s.db, tail_id, 'manual_review', reason='review_draft')
                                        fb_h = _build_idle_room_h()
                                        import review_handoff as _rh_fb
                                        if fb_h:
                                            _rh_fb.tick(s.db, fb_h, suppress_notice=True)
                                        if not autopilot.dispatch_new_review_popups(s.db, fb_h or h):
                                            autopilot.refresh_review_popup(s.db, fb_h or h, force_show=True)
                                        return 'manual_review_notified_nonblocking'
                                    except Exception:
                                        pass
                                    return 'draft_ready_not_sent:' + str(sr_res)
                                return 'draft_ready_waiting_window'
                            if last_st in ('no_draft_needed', 'policy_blocked', 'draft_failed', 'draft_stale', 'keychain_confirmation_required', 'contact_disabled', 'listen_only'):
                                return last_st
                            time.sleep(0.4)
                        return 'timeout:' + last_st

                    sync_rep=auto_sync.execute_pending_sync_cycle(
                        s,
                        origin_room_title=page[0],
                        origin_room_id=room_id,
                        read_page_fn=_r5_read_page,
                        scroll_up_fn=lambda t:_r5_scroll(-12,t),
                        scroll_down_fn=lambda t:_r5_scroll(12,t),
                        reconcile_fn=reconcile_discovery,
                        silent_extra_windows_fn=_read_extra,
                        restore_app_fn=auto_sync.default_restore_app,
                        on_room_synced_fn=_on_idle_room_synced,
                    )
                    route_extra_pages(s.db,h,extras,sync_rep)
                    h['auto_sync_mode']=sync_rep.get('mode')
                    h['auto_sync_paused']=bool(sync_rep.get('paused'))
                    h['auto_sync_pause_reason']=sync_rep.get('skipped_reason') or ''
                    h['auto_sync_current_room']=''
                    h['auto_sync_restored_origin']=sync_rep.get('restored_origin')
                    h['auto_sync_restore_reason']=sync_rep.get('restore_reason') or ''
                    h['auto_sync_restored_frontmost']=sync_rep.get('restored_frontmost_app')
                    if sync_rep.get('processed'):
                        last_p=sync_rep['processed'][-1]
                        h['auto_sync_last_result']=f"{'ok' if last_p.get('ok') else 'incomplete'}:{last_p.get('integrity_status') or last_p.get('batch_state') or last_p.get('reason')}"
                    else:
                        h['auto_sync_last_result']=sync_rep.get('skipped_reason') or 'idle'
                        # Build 4052 #4 & #5 + Build 4053 #2: If no unread sync task is pending:
                        # (a) First auto-recover any same-PID baselines without touching UI;
                        # (b) If a persistent room STILL needs live window baseline recovery (e.g. DingTalk restarted),
                        #     perform guarded idle switch -> read -> observe_baseline -> restore;
                        # (c) Check whether an authorized non-active room has an unclaimed valid `draft_ready` waiting to send!
                        try:
                            if (sync_rep.get('skipped_reason') == 'no_pending_sync_tasks'
                                    and not sync_rep.get('paused') and not STOP.exists()
                                    and auto_sync._legacy_action_allowed(s.db)):
                                import scoped_reply as _sr_q
                                _sr_q.recover_same_pid_baselines(s.db, live_dt_pid=h.get('dingtalk_pid'))
                                pend_sends = [x for x in _sr_q.pending_auto_send_rooms(s.db) if x['room_id'] != room_id and x['title']]
                                need_bases = [x for x in _sr_q.rooms_needing_baseline(s.db) if x['room_id'] != room_id and x['title']]
                                if pend_sends or need_bases:
                                    env_s = auto_sync.default_inspect_env()
                                    cfg_s = auto_sync.get_sync_config(s.db)
                                    pend_init_ctx = auto_sync.review_draft_binding_context(s.db, room_id) or None
                                    safe_s, _ = auto_sync.check_operation_guards(env_s, cfg_s, synthetic_context=pend_init_ctx)
                                    if safe_s:
                                        orig_bundle = str(env_s.get('frontmost_bundle_id') or '')
                                        if pend_sends:
                                            # Build 4057/4058/4059 P0-02/#03/#06: Iterate through ALL pending auto-send rooms so
                                            # one invalid/unselectable or review-routed room NEVER blocks other contacts!
                                            switched_any_pend = False
                                            last_syn_ctx = pend_init_ctx
                                            aborted_pend = False
                                            for tgt in pend_sends:
                                                if STOP.exists():
                                                    aborted_pend = True
                                                    break
                                                sel_r = auto_sync.default_select_title(
                                                    tgt['title'],
                                                    min_idle=float(cfg_s.get('min_idle_seconds') or 25.0),
                                                    synthetic_context=last_syn_ctx,
                                                )
                                                if not sel_r or not sel_r.get('ok'):
                                                    if auto_sync._is_user_activity_reason(str((sel_r or {}).get('reason') or '')):
                                                        aborted_pend = True
                                                        break
                                                    continue
                                                switched_any_pend = True
                                                time.sleep(0.45)
                                                syn_ctx = {
                                                    'saved_mouse': (sel_r.get('saved_mouse_x'), sel_r.get('saved_mouse_y')),
                                                    'min_kbd_idle': float(cfg_s.get('min_idle_seconds') or 25.0),
                                                }
                                                syn_ctx.update(auto_sync.review_draft_binding_context(s.db, tgt.get('room_id')))
                                                last_syn_ctx = syn_ctx
                                                def _is_user_active_pend(_ctx=syn_ctx):
                                                    _ok_p, _why_p = auto_sync.check_operation_guards(
                                                        auto_sync.default_inspect_env(),
                                                        auto_sync.get_sync_config(s.db),
                                                        synthetic_context=_ctx,
                                                    )
                                                    return (not _ok_p, _why_p)
                                                cb_pend = _on_idle_room_synced(
                                                    room_id=tgt['room_id'], room_title=tgt['title'],
                                                    new_event_ids=tgt['item']['trigger_event_ids'],
                                                    is_user_active_fn=_is_user_active_pend,
                                                )
                                                if cb_pend == 'user_active':
                                                    aborted_pend = True
                                                    break
                                                if cb_pend in ('manual_review_popup', 'manual_review_notified_nonblocking'):
                                                    syn_ctx.update(auto_sync.review_draft_binding_context(s.db, tgt.get('room_id')))
                                            if switched_any_pend and not aborted_pend:
                                                if page[0]:
                                                    auto_sync.default_select_title(page[0], min_idle=float(cfg_s.get('min_idle_seconds') or 25.0), synthetic_context=last_syn_ctx)
                                                if orig_bundle and orig_bundle != 'com.alibaba.DingTalkMac':
                                                    auto_sync.default_restore_app(orig_bundle, synthetic_context=last_syn_ctx)
                                        elif need_bases:
                                            bt = need_bases[0]
                                            sel_b = auto_sync.default_select_title(bt['title'], min_idle=float(cfg_s.get('min_idle_seconds') or 25.0))
                                            if sel_b.get('ok'):
                                                time.sleep(0.45)
                                                syn_ctx = {'saved_mouse': (sel_b.get('saved_mouse_x'), sel_b.get('saved_mouse_y')), 'min_kbd_idle': float(cfg_s.get('min_idle_seconds') or 25.0)}
                                                bmeta = {}
                                                bpage = read(bmeta)
                                                bws = window_state()
                                                if bpage and bpage[0] == bt['title'] and bws.get('ok'):
                                                    bbot = verify_visible_chat_bottom(s.db, bt['room_id'], bpage[1], scroll_cursor=bmeta.get('scroll_cursor'))
                                                    bacct = resolve_real_account_evidence(s.db, observed_self_label=bmeta.get('self_label'), observed_dingtalk_pid=bws.get('dingtalk_pid'))
                                                    _b_expected = _db_acct(s.db)
                                                    if bbot.get('bottom_evidence_trusted') and bacct.get('live_account_verified') and bacct.get('account_id') == _b_expected:
                                                        bh = dict(h, active_room_id=bt['room_id'], session_verified=True, live_account_verified=True, account_id=_b_expected,
                                                                  bottom_evidence_trusted=True, window_bound=bool(bws.get('window_bound', True)),
                                                                  chat_window_count=int(bws.get('chat_window_count') or 1), in_history_browse_mode=False,
                                                                  visible_tail_event_id=bbot.get('visible_tail_event_id'), latest_db_event_id=bbot.get('latest_db_event_id'),
                                                                  dingtalk_pid=bws.get('dingtalk_pid') or h.get('dingtalk_pid'))
                                                        _sr_q.observe_baseline(s.db, bh, bt['title'], bpage[1])
                                                if page[0] and page[0] != bt['title']:
                                                    auto_sync.default_select_title(page[0], min_idle=float(cfg_s.get('min_idle_seconds') or 25.0), synthetic_context=syn_ctx)
                                                if orig_bundle and orig_bundle != 'com.alibaba.DingTalkMac':
                                                    auto_sync.default_restore_app(orig_bundle, synthetic_context=syn_ctx)
                        except Exception:
                            pass
                except Exception as _ae:
                    h['auto_sync_last_result']='error:'+type(_ae).__name__
                dstats=discovery_stats(s.db)
                h['preview_work']=dict(s.db.execute('select action,count(*) from preview_work group by action'))
                h['sync_task_outcomes']=dstats.get('sync_task_outcomes')
                h['discovery_summary']=dstats
                h['discovered_candidates']=dstats.get('discovered_sessions',0)
                h['confirmed_rooms']=dstats.get('confirmed_rooms',0)
                h['valid_previews']=dstats.get('valid_previews',0)
                h['matched_messages']=dstats.get('matched_messages',0)
                h['waiting_full_body']=dstats.get('waiting_full_body',0)
                # 同步缺口：只在有本会话缺口且出现新证据时评估
                if room_id is not None:
                    prel=pending_relevant(s.db,room_id)
                    gh=evaluate_gaps(s.db,page[0],overlap_rows or page[1],room_id,prel,changed,new_ids)
                    cur=gh.get('current_gap')
                    h['active_gaps']=gh.get('active_gaps',0)
                    h['last_gap_resolved_at']=gh.get('last_gap_resolved_at')
                    if cur:
                        h['sync_gap_state']=cur[0];h['sync_gap_since']=cur[2];h['sync_gap_reason']=cur[1]
                    else:
                        h['sync_gap_state']='none';h['sync_gap_since']=None;h['sync_gap_reason']=None
                else:
                    h['active_gaps']=active_gap_count()
                after_total=s.db.execute('select count(*) from pending').fetchone()[0]
                after_rev=s.db.execute('select count(*) from revisions').fetchone()[0]
                inserted=len(new_ids) if new_ids else max(0,after_ev-before_ev)
                pending_added=max(0,after_pd-before_pd)
                pending_resolved=max(0,(pending_before_open if pending_before_open is not None else before_pd)-after_total)
                updated=max(0,after_rev-before_rev)
                duplicate_count=max(0,len(page[1])-inserted-pending_added) if changed else 0
                row=s.db.execute('select id,body from context_events where room=? order by position desc limit 1',(room_id,)).fetchone() if room_id is not None else None
                verified=row[0] if row and row[1] else None
                if s.db.total_changes>c0:h['last_db_commit']=time.time()
                commit_at=time.time()
                h['heartbeat']=commit_at
                if verified:h['last_verified_event']=verified
                if inserted:h['last_event_insert']=commit_at
                if updated:h['last_event_update']=commit_at;h['last_revision_at']=commit_at
                # P0 (逻辑增量 4061): Independent AX bottom evidence is measured BEFORE any
                # keyed-chain dedupe/ingestion. Appending rows can NEVER create bottom trust.
                ib = independent_bottom_probe(expected_room_title=(page[0] if page else None))
                h['independent_bottom_evidence'] = bool(ib.get('independent_bottom_evidence'))
                h['independent_bottom_reason'] = ib.get('reason')
                # P0 (逻辑增量 4060): Idempotent keyed-chain dedupe for legacy keyless rooms.
                # Runs only on a verified, non-scrolled, live-bound window with zero genuine new events
                # so bootstrapped old visible rows never trigger GPT analysis or auto-reply.
                if (room_id is not None and h.get('active_room_id') == room_id and not new_ids
                        and ib.get('independent_bottom_evidence')):
                    try:
                        bboot = try_keyed_tail_bootstrap(s, h, page[0], page[1], metadata,
                                                         is_scrolling=scrolling(), independent_bottom=ib)
                        if bboot.get('ok'):
                            h['keyed_tail_bootstrap'] = bboot
                            h['keyed_tail_bootstrap_at'] = time.time()
                            after_ev, after_pd = s.stats(page[0], room_id=room_id)
                            _bpos = s.db.execute('select max(position) from context_events where room=?', (room_id,)).fetchone()
                            h['last_trusted_position'] = _bpos[0] if _bpos and _bpos[0] is not None else None
                            h['current_room_events'] = after_ev
                            h['events'] = after_ev
                            h['pending_batches'] = after_pd
                            h['last_verified_event'] = bboot['inserted_ids'][-1] if bboot.get('inserted_ids') else h.get('last_verified_event')
                    except (sqlite3.Error, ValueError, TypeError, OSError):
                        pass
                # P0-03 (Build 4029) & P0 (逻辑增量 4061): Genuine visible-window vs DB-latest chat bottom
                # verification, gated by independent AX bottom evidence (never by appended rows).
                bot_ev=verify_visible_chat_bottom(s.db, room_id, page[1], scroll_cursor=metadata.get('scroll_cursor'),
                                                  is_scrolling=scrolling(), independent_bottom=ib)
                h['bottom_evidence_trusted']=bot_ev['bottom_evidence_trusted']
                h['_force_bottom_reverify']=False
                h['in_history_browse_mode']=bot_ev['in_history_browse_mode']
                h['visible_tail_event_id']=bot_ev['visible_tail_event_id']
                h['latest_db_event_id']=bot_ev['latest_db_event_id']
                h['bottom_verified_at']=bot_ev['bottom_verified_at']
                h['bottom_evidence_reason']=bot_ev['bottom_evidence_reason']
                h['scroll_cursor']=bot_ev['scroll_cursor']
                if changed or inserted or int((h.get('execution_bg_status') or {}).get('countdown_waiting') or 0) > 0:
                    ws_now=window_state()
                    _apply_window_probe(ws_now)
                    last_window_check=time.time()
                verified_new_tail=((changed or bool(overlap_rows)) and h.get('account_verified') and h.get('account_id')==_db_acct(s.db)
                    and bot_ev['bottom_evidence_trusted'] and bot_ev['latest_db_event_id'] in new_ids)
                if recheck_visible_batch(s.db,h,room_id,live_rows=page[1]):
                    h['last_badge_recheck']=time.time()
                if deferred_suffix:
                    deferred_suffix=continue_suffix(s.db,h,deferred_suffix,room_id,previous_tail,new_ids,verified_new_tail,time.time())
                    if deferred_suffix:
                        import inbox_pipeline as inbox
                        verified_new_tail=inbox.complete(s.db,room_id)
                        if verified_new_tail:
                            previous_tail=deferred_suffix[3]
                            new_ids=list(deferred_suffix[4])
                            deferred_suffix=None
                if verified_new_tail and not previous_tail:
                    route_verified_open(s.db,room_id,page[1],new_ids,overlap_rows)
                if verified_new_tail and previous_tail:
                    import inbox_pipeline as inbox
                    if NW and inbox.complete(s.db,room_id):
                        NW.record_window_evidence(s.db,room_id,page[1],new_ids)
                    additions=s.db.execute("""SELECT id,direction FROM context_events WHERE room=? AND position>
                        (SELECT position FROM context_events WHERE room=? AND id=?) ORDER BY position""",
                        (room_id,room_id,previous_tail)).fetchall()
                    queued=inbox.enqueue_current_suffix(s.db,room_id,additions,new_ids)
                    if (not queued and not inbox.complete(s.db,room_id) and h.get('draft_access')=='ready'
                            and h.get('live_account_verified') and h.get('window_bound') and additions
                            and all(eid in new_ids and direction=='other' for eid,direction in additions)):
                        import draft_session
                        binding=draft_session.binding(s.db)
                        if binding and binding[0]==room_id:
                            deferred_suffix=(room_id,bot_ev['latest_db_event_id'],read_at,previous_tail,
                                             tuple(eid for eid,_ in additions),h.get('window_number'),h.get('dingtalk_pid'),binding)
                if s.db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_test_pairs'").fetchone():
                    try:
                        import scoped_reply
                        scoped_reply.recover_same_pid_baselines(s.db, live_dt_pid=h.get('dingtalk_pid'))
                        scoped_reply.observe_baseline(s.db,h,page[0],page[1])
                    except Exception as exc:
                        h['ack_baseline_error']=type(exc).__name__
                bg_report=run_background_ops_hook(s.db,h,store=s,origin_room_title=page[0],
                    force=bool(h.get('_last_list_hint_at',0)>=read_at)) or {}
                if bg_report.get('origin_restored') is False:
                    last=last_scope=last_rid=None
                    write(state='session_ambiguous',session_verified=False,error='origin_restore_unverified')
                    nap(2);continue
                if inserted or updated:
                    run_memory_background_hook(s.db, h, force=True, min_interval_sec=0.0, batch_size=20)
                    run_decision_background_hook(s.db, h, force=True, min_interval_sec=0.0, batch_size=20)
                    run_execution_background_hook(s.db, h, force=True, min_interval_sec=0.0)
                else:
                    run_memory_background_hook(s.db, h, force=False, min_interval_sec=30.0, batch_size=20)
                    _prev_wait = int((h.get('decision_bg_status') or {}).get('waiting_batch_count') or 0)
                    _dec_res = run_decision_background_hook(s.db, h, force=(_prev_wait > 0), min_interval_sec=(2.0 if _prev_wait > 0 else 10.0), batch_size=20)
                    _just_settled = (_prev_wait > 0 and int((_dec_res or {}).get('waiting_batch_count') or 0) < _prev_wait)
                    run_execution_background_hook(s.db, h, force=_just_settled, min_interval_sec=10.0)
                if pending_resolved:h['last_pending_merge']=commit_at
                total_events=s.db.execute('select count(*) from events').fetchone()[0]
                h['total_events']=total_events
                h['pending_work_batches'],h['pending_work_rows']=s.db.execute('select count(*),coalesce(sum(candidate_rows),0) from pending_work').fetchone()
                h['pending_raw_batches']=after_pd
                h['review_counts']=dict(s.db.execute("select kind,count(*) from event_review group by kind"))
                if h.get('last_revision_at') is None:
                    rr=s.db.execute('select max(captured_at) from revisions').fetchone()[0]
                    if rr:
                        try:h['last_revision_at']=time.mktime(time.strptime(rr,'%Y-%m-%d %H:%M:%S'))
                        except (ValueError,TypeError):pass
                stats_obj={k:h.get(k) for k in ('last_ok_read','last_ok_write','last_event_insert','last_event_update','last_revision_at',
                                                'last_pending_merge','last_verified_event','last_gap_resolved_at','recoveries','last_recovery_at',
                                                'total_events','current_room_events','discovered_candidates','confirmed_rooms','valid_previews',
                                                'matched_messages','waiting_full_body','active_gaps','compatibility_state',
                                                'compatibility_checked_at','compatibility_validated_at','sync_gap_state')}
                stats_obj.update({'started_at':h['started'],'uptime_seconds':round(time.time()-h['started'],1),'pid':os.getpid(),
                                  'room_events':after_ev,'pending_total':after_total,'pending_current':after_pd})
                with s.db:s.db.execute("insert or replace into sync_state(key,value) values('runtime_stats',?)",(json.dumps(stats_obj,ensure_ascii=False,sort_keys=True),))
                write(state='ok' if changed else 'waiting_for_new_page',last_ok_read=read_at,
                      last_ok_write=h.get('last_db_commit') or h.get('last_ok_write'),
                      inserted_count=inserted,updated_count=updated,duplicate_count=duplicate_count,
                      pending_added=pending_added,pending_resolved=pending_resolved,unresolved_count=after_total,
                      events=after_ev,pending_batches=prel if room_id is not None else after_pd,error=None,detail=None,exit_code=None,
                      failures=0,session_verified=True)
            finally:
                s.close()
        except (OSError,sqlite3.Error,subprocess.SubprocessError,ReaderError,ValueError,json.JSONDecodeError) as e:
            reason,code,detail=failure_payload(e)
            last=None
            if reason in READ_FAIL_REASONS or reason.startswith('reader_') or reason.startswith('db_'):
                open_gap(last_good_room,reason,last_rid)
                h['sync_gap_state']='read_paused';h['sync_gap_reason']=reason
                if h.get('sync_gap_since') is None:h['sync_gap_since']=time.time()
                try:h['active_gaps']=active_gap_count()
                except Exception:pass
                # 失败期间同步刷新兼容性状态（不假装读取成功）
                if time.time()-last_compat>=30 and DB_PATH.is_file():
                    try:
                        res=compat_check(path=DB_PATH,runtime={'chat_body':'unavailable','sender_names':'unknown'})
                        h['compatibility_state']=res.get('status');h['compatibility_checked_at']=res.get('last_check');h['compatibility_caps']=res.get('capabilities')
                    except Exception:pass
                    last_compat=time.time()
            wait=fail(reason,code,detail)
            nap(wait);continue
        if page and page[0]:last_good_room=page[0]
        nap(min(2.0,sidebar_interval(h)),allow_sidebar_wake=True)
    if NW is not None and NW._stream:
        NW._stream.stop()
    write(state='stopped')

if __name__=='__main__':
    # 逻辑增量 4073: imported helper modules lazily `import background_sync`; bind that name to this
    # already-running module so no second copy is executed (shared classes, constants and db config).
    sys.modules.setdefault('background_sync',sys.modules[__name__])
    main()
