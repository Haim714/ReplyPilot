import os,sys,subprocess,time,json,sqlite3,fcntl,errno,hashlib
from pathlib import Path
from config import PROFILE
from unified import Store,ROOT
from config import db_path, verify_db, publish_path
import auto_sync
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
HERE=Path(__file__).resolve().parent
STATE=HERE/'.sync-health'
STOP=HERE/'.sync-stop'
SCROLL_LOCK=HERE/'.scroll-lock'
OFFLINE_QUEUE=Path(os.environ.get('XINJIAN_OFFLINE_QUEUE', str(HERE/'.offline-queue.jsonl')))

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

class ReaderError(Exception):
    def __init__(self,reason,code=None,detail=''):
        self.reason=reason;self.code=code;self.detail=detail
        super().__init__(reason)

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
    path=db_path('个人')
    if not path.exists():return None
    try:
        with sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True,timeout=2) as db:
            return db.execute('select count(*) from pending').fetchone()[0]
    except sqlite3.Error:return None

def scrolling():
    """前台翻页/回滚期间暂停采样，避免把渲染中间态当成待定位窗口。锁定超过 30 秒自动失效。"""
    try:return time.time()-SCROLL_LOCK.stat().st_mtime<30
    except OSError:return False

def offline_queue_count():
    if not OFFLINE_QUEUE.is_file():return 0
    try:
        return sum(1 for ln in OFFLINE_QUEUE.read_text(encoding='utf-8').splitlines() if ln.strip())
    except OSError:return 0

def spool_offline(room,rows,metadata=None):
    """外接盘断开期间将读取到的有效页按 (room, stable_digest) 去重暂存到本地 0600 队列，重连后幂等补写。"""
    if not room or not rows:return False
    dig=stable_page_digest(rows)
    seen=set()
    if OFFLINE_QUEUE.is_file():
        try:
            for ln in OFFLINE_QUEUE.read_text(encoding='utf-8').splitlines():
                if not ln.strip():continue
                obj=json.loads(ln)
                seen.add((obj.get('room'),obj.get('digest')))
        except (OSError,ValueError):pass
    if (room,dig) in seen:return False
    rec={'room':room,'rows':rows,'digest':dig,'metadata':metadata or {},'spooled_at':time.time()}
    fd=os.open(str(OFFLINE_QUEUE),os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)
    with os.fdopen(fd,'a',encoding='utf-8') as f:
        f.write(json.dumps(rec,ensure_ascii=False)+'\n')
    return True

def drain_offline_queue(store):
    """外接盘恢复并校验通过后，按幂等规则补写全部本地暂存页，成功后原子清空队列。"""
    if not OFFLINE_QUEUE.is_file():return 0
    try:
        lines=[ln for ln in OFFLINE_QUEUE.read_text(encoding='utf-8').splitlines() if ln.strip()]
    except OSError:return 0
    if not lines:
        try:OFFLINE_QUEUE.unlink()
        except OSError:pass
        return 0
    replayed=0;remaining=[]
    for ln in lines:
        try:
            rec=json.loads(ln)
            room=rec.get('room');rows=rec.get('rows');meta=rec.get('metadata') or {}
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
    return replayed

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


def resolve_real_account_evidence(db, *, observed_self_label=None, observed_dingtalk_pid=None, window_readable=True, now_ts=None):
    """P0-03 (Build 4030) & P1-02 (Build 4033): Strictly separate historical account binding from
    LIVE verified identity! When the DingTalk window is unreadable (`other_space`/`window_minimized`/
    `app_hidden`/`non_chat_page`), `live_account_verified` and `account_verified` MUST be False even
    if a historical binding exists, preventing unattended sends on unverified live identity."""
    acct_id = 'default'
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


def confirm_account_binding(db, *, account_id='default', self_label='', dingtalk_pid=None, source='user_confirmed_binding', confidence=0.95, expires_after_sec=None):
    """P0-03 (Build 4030): Persist an explicit user/public-profile verified account binding (zero secrets)."""
    lbl = str(self_label or '').strip()
    now_t = time.time()
    rec = {
        'account_id': str(account_id or 'default').strip(),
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


def verify_visible_chat_bottom(db, room_id, page_rows, *, scroll_cursor=None, is_scrolling=False):
    """P0-03 (Build 4030): Genuine visible-window vs DB-latest chat bottom comparison with
    same-body disambiguation. NEVER matches a duplicate-body historical message as latest,
    and NEVER assumes bottom when both stable message_key and scroll_cursor are absent!"""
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

    scrolled_up = (sc_val is not None and sc_val < 0.92)
    missing_both_key_and_scroll = (not matched_by_key) and (sc_val is None)
    behind_latest = (vis_tail_pos is not None and latest_db_pos is not None and int(vis_tail_pos) < int(latest_db_pos))
    in_hist = bool(is_scrolling or has_jump_hint or scrolled_up or behind_latest)
    matched_latest = (vis_tail_eid is not None and latest_db_eid is not None and int(vis_tail_eid) == int(latest_db_eid))
    trusted = bool((not in_hist) and (not ambiguous_tail) and (not missing_both_key_and_scroll) and matched_latest)

    if is_scrolling:
        reason = 'user_scrolling'
    elif has_jump_hint:
        reason = 'jump_to_bottom_hint_visible'
    elif scrolled_up:
        reason = 'scrolled_up_history_browse'
    elif ambiguous_tail:
        reason = 'ambiguous_same_body_tail'
    elif missing_both_key_and_scroll:
        reason = 'missing_key_and_scroll_cursor'
    elif behind_latest:
        reason = 'visible_tail_behind_db_latest'
    elif not matched_latest:
        reason = 'visible_tail_unmatched'
    else:
        reason = 'matched_visible_tail_and_db_latest'

    return {
        'bottom_evidence_trusted': trusted,
        'in_history_browse_mode': in_hist,
        'visible_tail_event_id': vis_tail_eid,
        'latest_db_event_id': latest_db_eid,
        'bottom_verified_at': (time.strftime('%Y-%m-%dT%H:%M:%S') if trusted else None),
        'bottom_evidence_reason': reason,
        'scroll_cursor': (round(sc_val, 3) if sc_val is not None else None),
        'matched_by_key': matched_by_key,
        'ambiguous_tail': ambiguous_tail,
    }


def read(metadata=None):
    try:
        p=subprocess.run([str(HERE/'passive_reader')],capture_output=True,timeout=15)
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
    con=sqlite3.connect(str(db_path('个人')),timeout=2)
    con.execute('pragma busy_timeout=2000')
    con.execute('create table if not exists sync_gaps(id integer primary key,room integer,room_hash text,started_at real not null,last_trusted_position integer,last_trusted_event_id integer,last_trusted_key text,state text not null default \'open\',reason text,evidence text,resolved_at real,updated_at real)')
    return con

def open_gap(room_title,reason,verified_id=None):
    if not db_path('个人').is_file():return
    try:
        con=_gap_db()
    except sqlite3.Error:return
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
        con=sqlite3.connect('file:'+str(db_path('个人'))+'?mode=ro',uri=True,timeout=1)
        try:
            if not con.execute("select 1 from sqlite_master where type='table' and name='sync_gaps'").fetchone():return 0
            return con.execute("select count(*) from sync_gaps where state not in ('resolved')").fetchone()[0]
        finally:con.close()
    except sqlite3.Error:return 0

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
    try:
        rep = DE.run_background_decision_tick(
            db, batch_size=int(batch_size), job_name='bg_decision_scan',
            now_ts=ts, enforce_wait_window=bool(enforce_wait_window),
        )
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


def passive_sidebar_ready(h):
    return bool(h.get('storage_ok') and h.get('session_verified') and h.get('account_verified')
                and h.get('live_account_verified') and h.get('account_id')=='default'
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
    targets={title:(rid,unread) for title,rid,unread in db.execute('''SELECT s.title,s.room_id,s.unread
        FROM session_sync_tasks s JOIN conversations c ON c.id=s.room_id AND c.title=s.title
        JOIN session_sync_batches b ON b.task_id=s.id AND b.room_id=s.room_id
        WHERE s.source='session_list' AND s.room_id!=? AND s.task_state='waiting_recheck'
          AND c.platform='dingtalk' AND c.account_id='default' AND s.unread>0 AND s.unread=b.expected_incoming_count
          AND b.baseline_event_id=s.last_confirmed_event_id AND s.preview_hash=b.latest_preview_hash
          AND b.history_isolated=0 AND b.superseded_by_batch_id IS NULL AND b.integrity_status!='complete_verified'
          AND b.last_incoming_at BETWEEN ? AND ? AND EXISTS (SELECT 1 FROM background_op_policies
          WHERE id=1 AND background_mode='zero_interference')''', (h['active_room_id'],time.time()-_burst_seconds(h),time.time()+1))}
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
        BGO.refresh_session_bursts(db,'dingtalk','default',int(h.get('window_number') or 0))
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
    try:
        if not health_dict.get('_exec_restart_recovered'):
            RE.recover_tasks_after_restart(db, now_ts=ts)
            health_dict['_exec_restart_recovered'] = True
        has_live_tel = isinstance(health_dict, dict) and any(
            k in health_dict for k in ('heartbeat', 'compatibility_state', 'window_state', 'active_room_id', 'state')
        )
        live_h = health_dict if has_live_tel else None
        rep = RE.run_background_execution_tick(db, now_ts=ts, live_health=live_h, defer_countdown=defer_countdown)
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
    """P0-06 & P0-07 (Build 4032): Execute once per worker process boot to rotate boot_session_id
    (invalidating stale pre-restart confirmations), recover leftover SUBMITTING receipts to
    OUTCOME_UNKNOWN, and ensure background_ops/notification additive tables exist."""
    if health_dict.get('_rse_startup_done'):
        return health_dict.get('real_send_startup')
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
    if (not origin or not health.get('session_verified') or not health.get('live_account_verified')
            or not health.get('account_verified') or health.get('account_id')!='default'
            or auto_sync.get_sync_config(db).get('paused')):
        return []
    return list(verified_extra_pages(db,origin,auto_sync.default_read_extra_windows()))


def route_extra_pages(db,health,pages,report):
    import inbox_pipeline as inbox
    by_title={p[0]:p[1] for p in pages}
    health['independent_windows_read']=len(pages)
    if report.get('paused') or not health.get('account_verified') or health.get('account_id')!='default':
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
            account_id=str(health_dict.get('account_id') or 'default'),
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
        con=sqlite3.connect('file:'+str(db_path('个人'))+'?mode=ro',uri=True,timeout=1)
        try:
            r=con.execute("select value from sync_state where key='runtime_stats'").fetchone()
            return json.loads(r[0]) if r and r[0] else {}
        finally:con.close()
    except (sqlite3.Error,ValueError,TypeError):return {}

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
            or not h.get('session_verified') or h.get('account_id')!='default'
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
    if (db.in_transaction or not h.get('live_account_verified') or h.get('account_id')!='default'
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


def continue_suffix(db,h,pending,room,previous,new_ids,fresh,now):
    """Extend only a still-unconsumed live suffix on the same bound window."""
    import draft_session
    rid,tail,first,prior,ids,window,pid,grant=pending
    if (rid!=room or not 0<=now-first<45 or window!=h.get('window_number') or pid!=h.get('dingtalk_pid')
            or not all(h.get(k) for k in ('live_account_verified','bottom_evidence_trusted','window_bound','session_verified'))
            or h.get('active_room_id')!=room or h.get('chat_window_count')!=1 or h.get('account_id')!='default'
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


def main():
    os.umask(0o077)
    lock=open(HERE/'.sync-lock','a')
    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:return
    now=time.time()
    persisted=load_persisted_stats()
    import conversation_guard
    h=dict(code_build_version=auto_sync.CODE_BUILD_VERSION,conversation_rule_revision=conversation_guard.REVISION,review_handoff_version=1,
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
        tmp=STATE.with_suffix('.tmp')
        tmp.write_text(payload)
        tmp.replace(STATE)
        # 同步在数据库目录发布同内容状态文件，供工作台读取，避免访问文档目录触发系统授权弹窗
        try:
            pub=db_path('个人').parent/'.sync-health'
            if pub.parent.is_dir():
                ptmp=pub.with_suffix('.tmp')
                ptmp.write_text(payload)
                ptmp.replace(pub)
                os.chmod(pub,0o600)
        except OSError:
            pass
    READ_FAIL_REASONS={'accessibility_not_trusted','window_or_session_unverified','window_too_small','reader_timeout',
                       'invalid_reader_output','no_rows_in_window','session_unverified','reader_generic_failure','bad_arguments'}|WINDOW_REASONS
    def fail(reason,code,detail):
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
        if h.get('storage_ok') and DB_PATH.is_file():
            try:
                s_bg = Store(ROOT, '个人')
                try:
                    run_real_send_startup_once(s_bg.db, h)
                    run_notification_background_hook(s_bg.db, h, force=False, min_interval_sec=2.0)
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
            if (h.get('storage_ok') and DB_PATH.is_file()
                    and time.time()-float(h.get('_last_notif_tick_at') or 0)>=2):
                try:
                    con=sqlite3.connect(DB_PATH.as_uri()+'?mode=rw',uri=True,timeout=1)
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
                if growth and not STOP.exists() and end-time.time()>0.05 and DB_PATH.is_file():
                    try:
                        con=sqlite3.connect(DB_PATH.as_uri()+'?mode=rw',uri=True,timeout=0.2)
                        try:
                            con.execute('PRAGMA foreign_keys=ON')
                            sample_unread_growth(con,h)
                        finally:
                            con.close()
                    except (sqlite3.Error,OSError,ValueError,TypeError) as exc:
                        h['sidebar_growth_error']=type(exc).__name__
            else:
                time.sleep(delay)
    write(state='starting')
    deferred_suffix=None
    last=None;last_good_room=None;last_scope=None;last_rid=None;last_static_db=0.0;last_global_merge=0.0
    last_db_verify=0.0;last_window_check=0.0;last_discovery=0.0;last_compat=0.0
    last_window_state=None;last_discovery_ok=False;overlap_tries=0;next_overlap_retry=0.0
    DB_PATH=db_path('个人')
    while not STOP.exists():
        h['poll_ticks']=h.get('poll_ticks',0)+1
        try:
            if not ROOT.is_dir():
                h['storage_ok']=False
                if not h.get('_storage_disconnected_at'):
                    h['_storage_disconnected_at']=time.time()
                # 外接盘断开期间若仍可读钉钉窗口，暂存到本地持久化待写队列，重连后幂等补写。
                try:
                    ometa={};opage=read(ometa)
                    if spool_offline(opage[0],opage[1],ometa):
                        h['last_ok_read']=time.time()
                except Exception:
                    pass
                h['offline_queue_count']=offline_queue_count()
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
                            if spool_offline(opage[0],opage[1],ometa):
                                h['last_ok_read']=time.time()
                        except Exception:
                            pass
                        h['offline_queue_count']=offline_queue_count()
                    raise ReaderError('db_identity_'+why,None,'数据库身份或完整性校验失败')
                publish_path(DB_PATH);last_db_verify=time.time()
                if time.time()-float(h.get('_last_online_backup_at') or 0)>=3600:
                    try:
                        bak_r = _dbr.run_periodic_online_backup(DB_PATH, min_interval_sec=3600.0, max_keep=12)
                        h['last_online_backup'] = bak_r
                        h['_last_online_backup_at'] = time.time()
                        _dbr.rotate_logs_and_cleanup_tmp(HERE)
                    except Exception:
                        pass
                if NW is not None:
                    NW.start_stream()
                # P0-04 & P0-06/P0-08 (Build 4032): Startup boot_session rotation + strictly local memory/decision/notification ticks
                try:
                    _ms=Store(ROOT,PROFILE)
                    try:
                        if h.get('_storage_disconnected_at'):
                            _dbr.record_disconnect_window(_ms.db, h['_storage_disconnected_at'], time.time())
                            h['_storage_disconnected_at'] = None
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
                h['window_state']=ws_obj.get('state')
                h['window_mode_7']=ws_obj.get('window_mode_7') or ws_obj.get('state')
                h['window_active']=ws_obj.get('active')
                h['window_occluded']=ws_obj.get('occluded')
                h['window_onscreen']=ws_obj.get('onscreen')
                h['window_fully_covered']=ws_obj.get('fully_covered')
                h['window_covered_ratio']=ws_obj.get('covered_ratio')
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
            if time.time()-last_window_check>=(1.0 if _cd_active else 5.0):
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
                        s_sc = Store(ROOT, '个人')
                        try:
                            run_execution_background_hook(s_sc.db, h, force=True, min_interval_sec=0.0)
                        finally:
                            s_sc.close()
                    except Exception:
                        pass
                write()
                nap(.5);continue
            prev_failed=h['failures']>0 or h['state'] in ('retry','permission_missing','storage_unavailable','write_failed') or h['state'] in WINDOW_REASONS
            metadata={}
            page=read(metadata)
            read_at=time.time()
            if prev_failed:
                h['recoveries']=h.get('recoveries',0)+1;h['last_recovery_at']=read_at
            h['last_ok_read']=read_at;h['session_verified']=True
            scope=json.dumps([metadata.get('room_meta'), metadata.get('sender_evidence')],sort_keys=True)
            changed=page!=last or scope!=last_scope or not h.get('active_room_id')
            if last is not None and page[0]!=last[0]:
                write(state='session_changed',last_ok_read=read_at,error=None,detail=None,exit_code=None,
                      failures=0,session_verified=True)
            has_waiting_dec = int((h.get('decision_bg_status') or {}).get('waiting_batch_count') or 0) > 0
            discovery_interval=sidebar_interval(h)
            sidebar_wake=h.get('_sidebar_wake_at',0)>last_discovery and passive_sidebar_ready(h)
            due = sidebar_wake or should_run_static_page_tick(h, last_static_db) or time.time()-last_discovery>=discovery_interval
            if not changed and not due and deferred_suffix is None:
                # P0-08 (Build 4032) & P0-01/P0-02 (Build 4047): Keep notification polling, static-page zero-new
                # batch re-verification, and baseline/GPT recovery active even on static chat pages!
                if h.get('storage_ok') and DB_PATH.is_file() and (time.time()-float(h.get('_last_bgops_tick_at') or 0)>=5 or time.time()-float(h.get('_last_notif_tick_at') or 0)>=2):
                    try:
                        _ns = Store(ROOT, '个人')
                        try:
                            run_real_send_startup_once(_ns.db, h)
                            run_notification_background_hook(_ns.db, h, force=False, min_interval_sec=2.0)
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
            s=Store(ROOT,PROFILE)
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
                        BGO.refresh_session_bursts(s.db,'dingtalk',h.get('account_id') or 'default',int(h.get('window_number') or 0))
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
                            if not (rbot.get('bottom_evidence_trusted') and racct.get('live_account_verified') and racct.get('account_id') == 'default'):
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
                                account_id=str(racct.get('account_id') or 'default'),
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
                        while time.time() < deadline:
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
                                return 'manual_review_popup'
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
                                            s.db.execute(
                                                "UPDATE inbox_draft_jobs SET status='manual_review' WHERE tail=? AND room=? AND status='draft_ready'",
                                                (tail_id, room_id),
                                            )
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
                                        return 'manual_review_popup'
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
                                    safe_s, _ = auto_sync.check_operation_guards(env_s, cfg_s)
                                    if safe_s:
                                        orig_bundle = str(env_s.get('frontmost_bundle_id') or '')
                                        if pend_sends:
                                            tgt = pend_sends[0]
                                            sel_r = auto_sync.default_select_title(tgt['title'], min_idle=float(cfg_s.get('min_idle_seconds') or 25.0))
                                            if sel_r.get('ok'):
                                                time.sleep(0.45)
                                                syn_ctx = {'saved_mouse': (sel_r.get('saved_mouse_x'), sel_r.get('saved_mouse_y')), 'min_kbd_idle': float(cfg_s.get('min_idle_seconds') or 25.0)}
                                                def _is_user_active_pend():
                                                    _ok_p, _why_p = auto_sync.check_operation_guards(
                                                        auto_sync.default_inspect_env(),
                                                        auto_sync.get_sync_config(s.db),
                                                        synthetic_context=syn_ctx,
                                                    )
                                                    return (not _ok_p, _why_p)
                                                cb_pend = _on_idle_room_synced(
                                                    room_id=tgt['room_id'], room_title=tgt['title'],
                                                    new_event_ids=tgt['item']['trigger_event_ids'],
                                                    is_user_active_fn=_is_user_active_pend,
                                                )
                                                if cb_pend not in ('manual_review_popup', 'user_active'):
                                                    if page[0] and page[0] != tgt['title']:
                                                        auto_sync.default_select_title(page[0], min_idle=float(cfg_s.get('min_idle_seconds') or 25.0), synthetic_context=syn_ctx)
                                                    if orig_bundle and orig_bundle != 'com.alibaba.DingTalkMac':
                                                        auto_sync.default_restore_app(orig_bundle, synthetic_context=syn_ctx)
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
                                                    if bbot.get('bottom_evidence_trusted') and bacct.get('live_account_verified') and bacct.get('account_id') == 'default':
                                                        bh = dict(h, active_room_id=bt['room_id'], session_verified=True, live_account_verified=True, account_id='default',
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
                # P0-03 (Build 4029): Genuine visible-window vs DB-latest chat bottom verification!
                bot_ev=verify_visible_chat_bottom(s.db, room_id, page[1], scroll_cursor=metadata.get('scroll_cursor'), is_scrolling=scrolling())
                h['bottom_evidence_trusted']=bot_ev['bottom_evidence_trusted']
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
                verified_new_tail=((changed or bool(overlap_rows)) and h.get('account_verified') and h.get('account_id')=='default'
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

if __name__=='__main__':main()
