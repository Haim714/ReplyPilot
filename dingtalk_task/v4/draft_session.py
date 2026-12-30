"""One private model transport. Only explicit per-grant consent survives restart."""
import base64
from collections import deque
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time

import ai_config as cfg
import config as _cfg

HERE = Path(__file__).resolve().parent
REQUEST = _cfg.runtime_state_file('.request-draft-panel', create_dir=False)

# Phase 6 P0-01: Separated AI Service State Machine (exact 10 states)
AI_SERVICE_STATES = (
    'disabled',
    'configured',
    'restoring',
    'ready',
    'keychain_locked',
    'user_confirmation_required',
    'network_error',
    'model_error',
    'temporarily_unavailable',
    'revoked',
)
BACKOFF_SCHEDULE = (30.0, 120.0, 300.0, 900.0)
MAX_ACL_RETRIES = 2        # -25293 (macOS Keychain ACL denial): 1 initial + 1 bounded retry, then stop & wait for user!
MAX_LOCKED_RETRIES = 4     # -25308 / transient exit: capped exponential backoff, then stop & wait for user/wake!
RESTORE_TIMEOUT_SEC = 12.0 # Restoring must never hang silently forever

_session = None
_attempted = None
_last_attempt_at = None
_last_recovery_at = None
_last_error = ''
_last_error_at = None
_last_runtime_error = ''
_last_runtime_error_at = None
_keychain_blocked = None  # (scope, identity, error_code) to prevent Keychain prompt loops
_retry_count = 0
_next_retry_at = None
_retries_exhausted = False
_pending_recovery_trigger = None  # One-shot event trigger consumed immediately upon launch
_last_accounted_session = None    # Ensures each failed Session increments _retry_count EXACTLY ONCE
_last_recovery_reason = ''
_last_wall_ts = None
_last_uptime_ts = None
_last_dingtalk_pid = None
_persistent_acl_verified = None  # True once restore=True succeeds; False if -25293 seen on restore probe
_carry_ready_at = None           # (consent_epoch, ready_at) preserved across same-epoch silent scope rebinds


def _current_uptime():
    """Return macOS uptime clock (CLOCK_UPTIME_RAW pauses during system sleep, unlike wall clock)."""
    try:
        clk = getattr(time, 'CLOCK_UPTIME_RAW', None)
        if clk is not None:
            return float(time.clock_gettime(clk))
    except Exception:
        pass
    return float(time.monotonic())


def binding(db):
    import scoped_reply
    import role_rules
    if not scoped_reply.active(db):
        return None
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_test_pairs'").fetchone():
        return role_rules.category_scope(db)
    rows = db.execute('''SELECT g.room,g.person,g.grant_id,g.epoch,g.expires FROM ack_grants g
        JOIN ack_test_pairs t ON t.grant_id=g.grant_id AND t.baseline IS NOT NULL
        JOIN inbox_draft_consent c ON c.epoch=g.epoch AND c.enabled=1
        JOIN inbox_draft_grants d ON d.epoch=c.epoch AND d.revoked_at IS NULL
        JOIN real_send_policies p ON p.boot_session_id=g.boot AND p.version_no=g.version
        WHERE c.model=? AND c.endpoint=? AND g.expires>?''',
        (cfg.DEFAULT_MODEL,cfg.DEFAULT_BASE_URL,time.time())).fetchall()
    if rows:
        if len(rows)!=1 or not role_rules.valid(db,*rows[0][:3]):return None
        return tuple(rows[0])
    if db.execute("SELECT 1 FROM ack_grants WHERE grant_id LIKE 'test-%' AND expires>?",(time.time(),)).fetchone():return None
    return role_rules.category_scope(db)


def model_binding(db):
    # Do not give draft-only contacts a send-capable binding or an ack_grant.
    import dm_modes
    import group_rules as gr
    scope=binding(db)
    if scope and (scope[-1]!=dm_modes.dm.UNTIL_REVOKED or _identity(db,scope)):return scope
    candidates = list(dm_modes.model_scopes(db)) + list(gr.active_group_scopes(db))
    # Prefer an active scope already remembered in draft_resume_consent so restart auto-restores GPT!
    for sc in candidates:
        if _saved(db, _identity(db, sc)):
            return sc
    return candidates[0] if candidates else None


def _identity(db,scope):
    import personal_rules as dm
    import scoped_reply as sr
    if scope and scope[2].startswith(('grp-', 'grp-draft-')):
        import group_rules as gr
        if scope not in gr.active_group_scopes(db):
            return None
        room, _, grant, epoch, _ = scope
        grule = gr.get(db, room)
        if not grule:
            return None
        return (grant, room, 0, 0, 0, grule['revision'], epoch, cfg.DEFAULT_MODEL, cfg.DEFAULT_BASE_URL)
    if scope and scope[2].startswith('draft-'):
        import dm_modes
        if scope not in dm_modes.model_scopes(db):return None
        room,person,grant,epoch,_=scope
        rule=dm.get(db,room)
        return (grant,room,person,rule['author'],0,rule['revision'],epoch,cfg.DEFAULT_MODEL,cfg.DEFAULT_BASE_URL)
    if not scope or scope[-1]!=dm.UNTIL_REVOKED or not scope[2].startswith(('test-nl-','nl-')):
        return None
    room,person,grant,epoch,_=scope
    plan=dm.plan(db,room)
    rule=dm.get(db,room)
    if (not plan or tuple(plan[:2])!=(grant,1) or not rule or rule['mode']!='natural'
            or rule['person']!=person or rule['grant_id']!=grant):return None
    if grant.startswith('nl-'):
        import role_rules
        import dm_modes
        if role_rules.category_scope(db,room,person)!=scope and scope not in dm_modes.model_scopes(db):return None
        return (grant,room,person,rule['author'],0,rule['revision'],epoch,cfg.DEFAULT_MODEL,cfg.DEFAULT_BASE_URL)
    pin=sr._pin(db,room,person,grant,sr.executor.get_real_send_policy(db))
    if not pin or pin[6] is None or pin[1]!=rule['author']:return None
    return (grant,room,person,pin[1],pin[0],rule['revision'],epoch,cfg.DEFAULT_MODEL,cfg.DEFAULT_BASE_URL)


def _saved(db,identity):
    if not identity or not db.execute("SELECT 1 FROM sqlite_master WHERE name='draft_resume_consent'").fetchone():
        return False
    row=db.execute('''SELECT grant_id,room,person,author,receipt,revision,epoch,model,endpoint
         FROM draft_resume_consent WHERE grant_id=?''',(identity[0],)).fetchone()
    return bool(row and tuple(row)==identity)


def _ensure_pref_table(db):
    db.execute('''CREATE TABLE IF NOT EXISTS draft_consent_preferences(
        room INTEGER PRIMARY KEY, preference TEXT NOT NULL, updated_at REAL NOT NULL)''')


def _room_pref(db, room):
    if not room or not db.execute("SELECT 1 FROM sqlite_master WHERE name='draft_consent_preferences'").fetchone():
        return ''
    row = db.execute("SELECT preference FROM draft_consent_preferences WHERE room=?", (int(room),)).fetchone()
    return str(row[0] or '') if row else ''


def _set_room_pref_locked(db, room, pref):
    if not room:
        return
    _ensure_pref_table(db)
    db.execute(
        "INSERT OR REPLACE INTO draft_consent_preferences(room, preference, updated_at) VALUES(?,?,?)",
        (int(room), str(pref), time.time()),
    )


def mark_room_revoked(db, room):
    """P0-05: Record explicit revocation so another room's grant NEVER silently restores this room."""
    if not room:
        return
    if db.in_transaction:
        _set_room_pref_locked(db, room, 'revoked')
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='draft_resume_consent'").fetchone():
            db.execute("DELETE FROM draft_resume_consent WHERE room=?", (int(room),))
    else:
        with db:
            _set_room_pref_locked(db, room, 'revoked')
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='draft_resume_consent'").fetchone():
                db.execute("DELETE FROM draft_resume_consent WHERE room=?", (int(room),))


def _remember(db,scope,identity):
    if not identity or db.in_transaction:return False
    with db:
        db.execute('BEGIN IMMEDIATE')
        if model_binding(db)!=scope or _identity(db,scope)!=identity:return False
        db.execute('''CREATE TABLE IF NOT EXISTS draft_resume_consent(
            grant_id TEXT PRIMARY KEY,room INTEGER NOT NULL,person INTEGER NOT NULL,author INTEGER NOT NULL,
            receipt INTEGER NOT NULL,revision TEXT NOT NULL,epoch REAL NOT NULL,model TEXT NOT NULL,endpoint TEXT NOT NULL)''')
        db.execute('''CREATE TRIGGER IF NOT EXISTS forget_draft_on_revoke AFTER DELETE ON ack_grants
            BEGIN DELETE FROM draft_resume_consent WHERE grant_id=OLD.grant_id; END''')
        db.execute('''CREATE TRIGGER IF NOT EXISTS forget_draft_on_cloud_revoke AFTER UPDATE OF revoked_at ON inbox_draft_grants
            WHEN NEW.revoked_at IS NOT NULL BEGIN DELETE FROM draft_resume_consent WHERE epoch=OLD.epoch; END''')
        db.execute('DELETE FROM draft_resume_consent WHERE room=?',(scope[0],))
        db.execute('INSERT INTO draft_resume_consent VALUES(?,?,?,?,?,?,?,?,?)',identity)
        _set_room_pref_locked(db, scope[0], 'remember')
    return True


def preference(db,scope,identity):
    """An already-running helper need not be restarted to remember the user's choice."""
    if not identity or db.in_transaction or os.environ.get('XINJIAN_NO_KEYCHAIN')=='1':return 'cancelled'
    try:
        result=subprocess.run([str(HERE/'WandDraft'),str(scope[-1]),'preference'],input=b'',
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=90,check=True,
            env={'PATH':'/usr/bin:/bin','HOME':str(Path.home())},close_fds=True)
    except (OSError,subprocess.SubprocessError):return 'cancelled'
    choice=result.stdout.splitlines()[-1:]
    if choice==[b'remember']:
        return 'remember' if _remember(db,scope,identity) else 'changed'
    if choice==[b'once']:
        with db:
            db.execute('BEGIN IMMEDIATE')
            if model_binding(db)!=scope or _identity(db,scope)!=identity:return 'changed'
            if _saved(db,identity):db.execute('DELETE FROM draft_resume_consent WHERE grant_id=?',(scope[2],))
            _set_room_pref_locked(db, scope[0], 'once')
        return 'once'
    return 'cancelled'


class Session:
    def __init__(self, scope, identity=None, restore=False, direct=False):
        self.scope = scope
        self.identity=identity
        self.restore=restore
        self.direct=direct
        self.had_choice=bool(identity and not restore and not direct)
        self.remember=False
        self.ready_at = None
        self.status = 'restoring' if restore else 'opening'
        self.responses = queue.Queue()
        self.lock = threading.Lock()
        self._queue_cond = threading.Condition(self.lock)
        self._queue = deque()
        self._next_ticket = 0
        self._active_ticket = None
        self._queue_completed = 0
        self._queue_cancelled = 0
        args=[str(HERE/'WandDraft'),str(scope[-1])]
        if identity:args.append('restore' if restore else ('direct' if direct else 'choice'))
        self.proc = subprocess.Popen(args,
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
            env={'PATH':'/usr/bin:/bin','HOME':str(Path.home())},close_fds=True)
        threading.Thread(target=self._read,daemon=True).start()

    def _read(self):
        try:
            for line in self.proc.stdout:
                if self.ready_at is not None:
                    self.responses.put(line.rstrip(b'\n'))
                    continue
                if line==b'ready_remember\n' and self.identity and not self.restore:
                    self.remember=True
                    line=b'ready\n'
                if re.fullmatch(rb'(?:panel_visible|panel_unverified|system_request|cancelled|ready|unavailable:-?\d+)\n',line):
                    if line==b'ready\n':self.ready_at=time.time()
                    self.status = line.decode().strip()
        finally:
            if self.status not in ('cancelled','revoked') and not self.status.startswith('unavailable:'):
                self.status='closed'
            self.responses.put(None)

    def stop(self):
        self.status = 'revoked'
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=2)

    def queue_stats(self):
        with self._queue_cond:
            return {
                'queued': len(self._queue),
                'active_ticket': self._active_ticket,
                'completed': self._queue_completed,
                'cancelled_before_send': self._queue_cancelled,
            }

    def request(self, body, cancel):
        # Build 4058 P1-02: Strict FIFO ticket queue for concurrent multi-contact GPT requests.
        # - Scales queue-wait budget with queue position so 4 simultaneous contacts NEVER falsely
        #   time out waiting behind earlier contacts!
        # - Cancels cleanly with attempts=0 (ZERO billing!) if revoked/superseded while queued!
        # - Once a ticket owns the WandDraft pipe, executes strictly single-shot (attempts=1 max, zero double-billing!).
        with self._queue_cond:
            self._next_ticket += 1
            my_ticket = self._next_ticket
            self._queue.append(my_ticket)
            my_pos = len(self._queue)
            # Budget up to 45s per queued slot ahead (min 90s, capped at 240s) so slow real API turns never starve later contacts
            queue_deadline = time.time() + min(240.0, max(90.0, 45.0 * my_pos))
            try:
                while self._active_ticket is not None or (self._queue and self._queue[0] != my_ticket):
                    if cancel.is_set() or _cfg.stop_file(create_dir=False).exists() or time.time()>=self.scope[-1]:
                        if my_ticket in self._queue:
                            self._queue.remove(my_ticket)
                        self._queue_cancelled += 1
                        self._queue_cond.notify_all()
                        return None, 'cancelled', 0
                    if self.status != 'ready' or self.proc.poll() is not None:
                        if my_ticket in self._queue:
                            self._queue.remove(my_ticket)
                        self._queue_cond.notify_all()
                        return None, 'keychain_confirmation_required', 0
                    if time.time() >= queue_deadline:
                        if my_ticket in self._queue:
                            self._queue.remove(my_ticket)
                        self._queue_cond.notify_all()
                        return None, 'request_in_flight', 0
                    self._queue_cond.wait(timeout=0.1)
                if self._queue and self._queue[0] == my_ticket:
                    self._queue.popleft()
                self._active_ticket = my_ticket
            except BaseException:
                if my_ticket in self._queue:
                    self._queue.remove(my_ticket)
                self._queue_cond.notify_all()
                raise
        try:
            if len(body)>524288 or self.status!='ready' or self.proc.poll() is not None:
                return None,'keychain_confirmation_required',0
            if cancel.is_set() or _cfg.stop_file(create_dir=False).exists() or time.time()>=self.scope[-1]:
                with self._queue_cond:
                    self._queue_cancelled += 1
                return None,'cancelled',0
            try:
                self.proc.stdin.write(base64.b64encode(body)+b'\n')
                self.proc.stdin.flush()
                line=self.responses.get(timeout=50)
            except (OSError,queue.Empty):
                self.stop()
                return None,'timeout_outcome_unknown',1
            if not line:
                return None,'timeout_outcome_unknown',1
            if line.startswith(b'ok:'):
                try:
                    decoded = base64.b64decode(line[3:],validate=True).decode()
                    record_runtime_outcome(ok=True)
                    with self._queue_cond:
                        self._queue_completed += 1
                    return decoded,None,1
                except ValueError:
                    record_runtime_outcome(ok=False, error_code='invalid_json')
                    return None,'invalid_json',1
            if line==b'rejected':
                record_runtime_outcome(ok=False, error_code='authorization_config_mismatch')
                return None,'authorization_config_mismatch',0
            code={b'http:401':'auth_error',b'http:403':'auth_error',b'http:429':'rate_limit',
                  b'http:402':'insufficient_balance',b'http:404':'model_unavailable',
                  b'http:503':'temporarily_unavailable',
                  b'invalid':'invalid_json',b'unknown':'timeout_outcome_unknown'}.get(line,'network_error')
            record_runtime_outcome(ok=False, error_code=code)
            return None,code,1
        finally:
            with self._queue_cond:
                if self._active_ticket == my_ticket:
                    self._active_ticket = None
                self._queue_cond.notify_all()


def record_runtime_outcome(*, ok, error_code=''):
    """Track latest cloud transport outcome separately from Keychain authorization state."""
    global _last_runtime_error, _last_runtime_error_at, _last_error, _last_error_at
    if ok:
        _last_runtime_error = ''
        _last_runtime_error_at = None
    elif error_code:
        _last_runtime_error = str(error_code)
        _last_runtime_error_at = time.time()
        _last_error = str(error_code)
        _last_error_at = _last_runtime_error_at


def _max_retries_for(err_code):
    return MAX_ACL_RETRIES if str(err_code or '') == 'unavailable:-25293' else MAX_LOCKED_RETRIES


def _record_restore_failure(scope, identity, err_code, ts):
    """P0-01 (Build 4049): Account EVERY restore failure EXACTLY ONCE.
    Always increments _retry_count and either schedules a strictly future _next_retry_at
    or exhausts retries cleanly (setting _next_retry_at=None, _retries_exhausted=True)."""
    global _last_error, _last_error_at, _keychain_blocked, _retry_count, _next_retry_at, _retries_exhausted
    global _persistent_acl_verified
    ec = str(err_code or 'unavailable:closed')
    if ec == 'unavailable:-25293':
        _persistent_acl_verified = False
    _last_error = ec
    _last_error_at = ts
    _keychain_blocked = (scope, identity, ec)
    _retry_count += 1
    cap = _max_retries_for(ec)
    if _retry_count >= cap:
        _retries_exhausted = True
        _next_retry_at = None
        return None
    _retries_exhausted = False
    if ec == 'unavailable:-25293':
        idx = min(max(2, _retry_count - 1), len(BACKOFF_SCHEDULE) - 1)
    else:
        idx = min(_retry_count - 1, len(BACKOFF_SCHEDULE) - 1)
    delay = BACKOFF_SCHEDULE[idx]
    _next_retry_at = ts + delay
    return delay


def notify_recovery_trigger(reason, *, now_ts=None, reset_keychain_block=False):
    """P0-01 (Build 4049): One-shot event-driven recovery trigger.
    - Consumed EXACTLY ONCE by the next poll() launch; NEVER leaves an expired _next_retry_at behind!
    - Does NOT reset _retry_count on repeated triggers (prevents infinite loops if -25293 persists).
    - For genuine sleep_wake / user_unlock_clicked / keychain_unlocked, allows ONE bounded re-probe
      even if prior retries were exhausted (still strictly capped and never opening interactive prompts!).
    """
    global _pending_recovery_trigger, _last_recovery_reason, _last_runtime_error
    global _retry_count, _retries_exhausted, _keychain_blocked, _next_retry_at
    r = str(reason or 'system_event')
    _last_recovery_reason = r
    if r in ('network_recovered', 'sleep_wake', 'zxx_reconnected'):
        if _last_runtime_error in ('network_error', 'temporarily_unavailable', 'rate_limit', 'timeout_outcome_unknown'):
            _last_runtime_error = ''
    if reset_keychain_block or r in ('user_unlock_clicked', 'keychain_unlocked'):
        _keychain_blocked = None
        _retry_count = 0
        _retries_exhausted = False
        _next_retry_at = None
        _pending_recovery_trigger = r
        return
    # Genuine sleep/wake or DingTalk/数据盘 recovery: grant ONE bounded probe without looping!
    if r in ('sleep_wake', 'dingtalk_restarted', 'zxx_reconnected', 'sync_healed'):
        if _retries_exhausted and r != 'sleep_wake':
            # Already exhausted ACL/locked retries -> wait for explicit user unlock or genuine wake!
            return
        _pending_recovery_trigger = r
        return
    if not _retries_exhausted:
        _pending_recovery_trigger = r


def cleanup_orphan_helpers():
    """Ensure any stopped/zombie WandDraft session is cleanly terminated (zero lingering auth windows)."""
    global _session
    if _session is not None and _session.proc.poll() is not None:
        try:
            _session.proc.wait(timeout=0.5)
        except Exception:
            pass
        if _session.status not in ('cancelled', 'revoked') and not _session.status.startswith('unavailable:'):
            _session.status = 'closed'


def _classify_ai_service_state(db, st, remembered, now_ts=None):
    """P0-01: Map separated dimensions into the exact 10-state AI Service State Machine."""
    ts = float(now_ts if now_ts is not None else time.time())
    ucfg = {}
    try:
        ucfg = cfg.load_unified_config(db=db, key_status_override='configured_or_keychain')
    except Exception:
        ucfg = {}
    config_ok = bool(ucfg.get('base_url_valid', True) and ucfg.get('model'))
    config_state = 'configured' if config_ok else 'missing_config'

    consent_enabled = False
    consent_revoked = False
    if db is not None:
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_consent'").fetchone():
                crow = db.execute("SELECT enabled FROM inbox_draft_consent WHERE id=1").fetchone()
                consent_enabled = bool(crow and crow[0])
            if not consent_enabled and db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_grants'").fetchone():
                rrow = db.execute("SELECT 1 FROM inbox_draft_grants WHERE revoked_at IS NOT NULL LIMIT 1").fetchone()
                consent_revoked = bool(rrow)
        except Exception:
            pass
    business_consent_state = 'enabled' if consent_enabled else ('revoked' if consent_revoked else 'disabled')

    proc_state = 'none'
    if _session is not None:
        proc_state = 'running' if _session.proc.poll() is None else 'exited'

    if st == 'ready':
        keychain_state = 'ready'
    elif st == 'restoring':
        keychain_state = 'restoring'
    elif st == 'unavailable:-25308':
        keychain_state = 'locked'
    elif st == 'unavailable:-25293':
        keychain_state = 'auth_failed_acl'
    elif st in ('opening', 'panel_visible', 'system_request', 'panel_unverified'):
        keychain_state = 'confirmation_required'
    elif st == 'cancelled':
        keychain_state = 'cancelled'
    elif st == 'revoked':
        keychain_state = 'revoked'
    else:
        keychain_state = 'idle'

    recent_rt_err = ''
    if _last_runtime_error and _last_runtime_error_at and (ts - _last_runtime_error_at) < 300:
        recent_rt_err = _last_runtime_error
    if recent_rt_err in ('network_error', 'timeout_outcome_unknown'):
        network_state = 'network_error'
    elif recent_rt_err in ('rate_limit', 'temporarily_unavailable'):
        network_state = 'temporarily_unavailable'
    elif recent_rt_err in ('model_unavailable', 'invalid_json', 'auth_error', 'insufficient_balance'):
        network_state = 'model_error'
    else:
        network_state = 'ok' if st == 'ready' else 'unknown'

    # Compute canonical 10-state ai_service_state
    if not config_ok:
        ai_state = 'disabled'
    elif st == 'revoked' or (db is not None and not consent_enabled and consent_revoked):
        ai_state = 'revoked'
    elif db is not None and not consent_enabled:
        ai_state = 'disabled'
    elif st == 'ready':
        if recent_rt_err in ('network_error', 'timeout_outcome_unknown'):
            ai_state = 'network_error'
        elif recent_rt_err in ('model_unavailable', 'auth_error', 'insufficient_balance'):
            ai_state = 'model_error'
        elif recent_rt_err in ('rate_limit', 'temporarily_unavailable'):
            ai_state = 'temporarily_unavailable'
        else:
            ai_state = 'ready'
    elif st == 'restoring':
        ai_state = 'restoring'
    elif st == 'unavailable:-25308':
        ai_state = 'keychain_locked'
    elif st in ('unavailable:-25293', 'opening', 'panel_visible', 'system_request', 'panel_unverified', 'cancelled'):
        ai_state = 'user_confirmation_required'
    elif st.startswith('unavailable:'):
        ai_state = 'temporarily_unavailable'
    elif remembered or consent_enabled:
        ai_state = 'configured'
    else:
        ai_state = 'disabled'

    return {
        'ai_service_state': ai_state,
        'config_state': config_state,
        'business_consent_state': business_consent_state,
        'keychain_state': keychain_state,
        'process_state': proc_state,
        'network_state': network_state,
    }


def status_detail(db=None, *, now_ts=None):
    ts = float(now_ts if now_ts is not None else time.time())
    st = _session.status if _session else ('idle' if not _last_error else _last_error)
    # If restoring has hung past RESTORE_TIMEOUT_SEC, surface as user_confirmation_required immediately!
    restoring_timed_out = bool(
        st == 'restoring' and _last_attempt_at is not None and (ts - float(_last_attempt_at)) > RESTORE_TIMEOUT_SEC
    )
    eff_st = 'unavailable:restore_timeout' if restoring_timed_out else st
    remembered = False
    if db is not None:
        try:
            sc = model_binding(db)
            remembered = bool(sc and _saved(db, _identity(db, sc)))
        except Exception:
            remembered = False
    dims = _classify_ai_service_state(db, eff_st, remembered, now_ts=ts)
    ai_state = dims['ai_service_state']
    if restoring_timed_out or (_retries_exhausted and _last_error.startswith('unavailable:')):
        ai_state = 'keychain_locked' if _last_error == 'unavailable:-25308' else 'user_confirmation_required'
        dims['ai_service_state'] = ai_state
    needs_user = bool(
        ai_state in ('user_confirmation_required', 'keychain_locked')
        or eff_st.startswith('unavailable:')
        or eff_st in ('opening', 'panel_visible', 'system_request', 'panel_unverified', 'cancelled')
        or _retries_exhausted
        or restoring_timed_out
    )
    plain_map = {
        'ready': 'GPT 服务运行正常',
        'restoring': '正在后台自动恢复 GPT 连接',
        'configured': '已配置 GPT，等待触发或恢复',
        'disabled': 'GPT 服务已关闭',
        'revoked': 'GPT 授权已撤销，需重新开启',
        'keychain_locked': '电脑钥匙串当前已锁定，解锁后自动恢复',
        'user_confirmation_required': '需要您在系统弹窗中点击一次「始终允许」以记住钥匙串访问',
        'network_error': 'GPT 网络连接异常，网络恢复后自动重连',
        'model_error': '模型服务返回异常，请检查模型配置或余额',
        'temporarily_unavailable': 'GPT 服务暂时繁忙，稍后自动恢复',
    }
    reason_map = {
        'ready': 'GPT 服务已就绪',
        'restoring': '正在后台自动恢复 GPT 授权',
        'opening': '正在打开系统授权窗口',
        'panel_visible': '等待用户在系统授权窗口确认',
        'system_request': '等待 macOS 钥匙串授权确认',
        'cancelled': '用户取消了授权确认，原有长期授权记录已保留',
        'idle': '等待私聊核验或用户开启 GPT',
        'closed': 'GPT 通道已关闭，待条件满足时自动恢复',
        'revoked': 'GPT 授权已撤销',
    }
    if eff_st == 'unavailable:restore_timeout':
        reason_zh = '后台恢复 GPT 超时，请点击「解锁钥匙串」手动确认一次（原有长期授权记录已保留）'
        acl_note = '后台静默读取超时，请手动点一次「解锁钥匙串」并在系统弹窗选「始终允许」。'
    elif eff_st.startswith('unavailable:-25293') or _last_error == 'unavailable:-25293':
        reason_zh = '需要您在钥匙串弹窗中点击一次「始终允许」后，后台即可长期自动恢复（当前长期授权记录已保留）'
        acl_note = '当前辅助进程 WandDraft 为本地自签名程序，若此前点了「允许」而非「始终允许」，后台静默读取会被系统拒绝；点击「解锁钥匙串」并在系统弹窗点「始终允许」一次即可。'
    elif eff_st.startswith('unavailable:-25308') or _last_error == 'unavailable:-25308':
        reason_zh = '系统钥匙串处于锁定状态，解锁电脑后后台会自动恢复（原有长期授权记录已保留）'
        acl_note = '系统锁屏或休眠期间钥匙串不可读取，解锁或唤醒后将按有限退避自动静默重连。'
    elif eff_st.startswith('unavailable:'):
        reason_zh = '钥匙串暂时不可访问，请点「解锁钥匙串」确认（原有长期授权记录已保留）'
        acl_note = ''
    elif eff_st == 'ready' and _persistent_acl_verified is False:
        reason_zh = 'GPT 本次已就绪（当前为单次允许，重启后需再次确认钥匙串）'
        acl_note = '本次已连接 GPT，但后台静默读取仍被 macOS 钥匙串拒绝（-25293）。请在「AI 服务设置」点击「授权后台长期读取」或在下次系统弹窗选择「始终允许」。'
    else:
        reason_zh = reason_map.get(eff_st, plain_map.get(ai_state, '正在检查 GPT 状态'))
        acl_note = ''
    return {
        'status': eff_st,
        'ai_service_state': ai_state,
        'config_state': dims['config_state'],
        'business_consent_state': dims['business_consent_state'],
        'keychain_state': dims['keychain_state'],
        'process_state': dims['process_state'],
        'network_state': dims['network_state'],
        'persistent_acl_verified': _persistent_acl_verified,
        'last_attempt_at': _last_attempt_at,
        'last_recovery_at': _last_recovery_at,
        'last_recovery_reason': _last_recovery_reason,
        'last_error': _last_error or (eff_st if eff_st.startswith('unavailable:') else ''),
        'last_error_at': _last_error_at,
        'retry_count': _retry_count,
        'max_retries': _max_retries_for(_last_error),
        'retries_exhausted': bool(_retries_exhausted),
        'next_retry_at': _next_retry_at,
        'needs_user_action': needs_user,
        'plain_status_zh': plain_map.get(ai_state, reason_zh),
        'reason_zh': reason_zh,
        'keychain_acl_note_zh': acl_note,
        'remembered': remembered,
    }


def poll(db, *, dingtalk_pid=None, now_ts=None, uptime_ts=None):
    global _session, _attempted, _last_attempt_at, _last_recovery_at, _last_error, _last_error_at
    global _keychain_blocked, _retry_count, _next_retry_at, _retries_exhausted
    global _pending_recovery_trigger, _last_accounted_session
    global _last_wall_ts, _last_uptime_ts, _last_dingtalk_pid, _persistent_acl_verified, _carry_ready_at
    ts = float(now_ts if now_ts is not None else time.time())
    up = float(uptime_ts if uptime_ts is not None else (_current_uptime() if now_ts is None else ts))

    # P0-01 (Build 4049): Detect GENUINE macOS sleep/wake ONLY when wall clock jumped significantly
    # MORE than the uptime clock (CLOCK_UPTIME_RAW pauses during system sleep).
    # Normal 15s / 30s / 60s poll delays have wall_delta ≈ uptime_delta -> sleep_gap ≈ 0 -> NEVER false wake!
    if _last_wall_ts is not None and _last_uptime_ts is not None:
        wall_delta = ts - _last_wall_ts
        uptime_delta = up - _last_uptime_ts
        sleep_gap = wall_delta - uptime_delta
        if wall_delta > 15.0 and sleep_gap > 15.0:
            notify_recovery_trigger('sleep_wake', now_ts=ts)
    _last_wall_ts = ts
    _last_uptime_ts = up

    if dingtalk_pid is not None:
        if _last_dingtalk_pid is not None and int(dingtalk_pid) != int(_last_dingtalk_pid):
            notify_recovery_trigger('dingtalk_restarted', now_ts=ts)
        _last_dingtalk_pid = int(dingtalk_pid)

    cleanup_orphan_helpers()
    disabled=os.environ.get('XINJIAN_NO_KEYCHAIN')=='1' or _cfg.stop_file(create_dir=False).exists()
    if not _session and not REQUEST.exists() and not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='draft_resume_consent'").fetchone():return 'idle'
    scope = model_binding(db)
    identity=_identity(db,scope) if scope else None
    if scope and identity and not _saved(db, identity) and not db.in_transaction:
        # P0-05-03: NEVER auto-copy remembered consent across DIFFERENT rooms, NEVER upgrade an explicit
        # 'once' choice to permanent, and NEVER restore a 'revoked' room!
        try:
            rpref = _room_pref(db, scope[0])
            if rpref not in ('once', 'revoked') and db.execute(
                "SELECT 1 FROM draft_resume_consent WHERE room=? AND epoch=? AND model=? AND endpoint=? LIMIT 1",
                (int(scope[0]), identity[6], identity[7], identity[8]),
            ).fetchone():
                _remember(db, scope, identity)
        except Exception:
            pass
    if not scope:
        if _session is not None:
            _session.stop()
            _session=None
        _attempted = None
        _retry_count = 0
        _next_retry_at = None
        _retries_exhausted = False
        _pending_recovery_trigger = None
        _last_accounted_session = None
        _persistent_acl_verified = None
        _carry_ready_at = None
        return 'idle'
    if _session and (disabled or _session.scope!=scope or _session.identity!=identity):
        if (not disabled and _session.status == 'ready' and _session.ready_at
                and _session.scope and scope and _session.scope[3] == scope[3]):
            _carry_ready_at = (scope[3], float(_session.ready_at))
        elif disabled:
            _carry_ready_at = None
        _session.stop()
        _session=None
        _last_accounted_session = None
    # If the bound (scope, identity) changed to a brand new grant/epoch, clear any stale retry block from the prior scope!
    if _keychain_blocked is not None and _keychain_blocked[:2] != (scope, identity):
        _keychain_blocked = None
        _retry_count = 0
        _next_retry_at = None
        _retries_exhausted = False
        _last_accounted_session = None
    if _session and _session.restore and not _saved(db,identity):
        if _session.status=='ready':_session.restore=False
        else:
            _session.stop()
            _session=None
            _last_accounted_session = None

    # P0-01 (Build 4049): Enforce restoring timeout (>12s) so a hung helper never stays 'restoring' forever!
    if _session and _session.status == 'restoring' and _last_attempt_at is not None and (ts - float(_last_attempt_at)) > RESTORE_TIMEOUT_SEC:
        try:
            _session.stop()
        except Exception:
            pass
        _session.status = 'unavailable:restore_timeout'

    # Account EVERY failed or prematurely exited restore session EXACTLY ONCE!
    if _session and _session is not _last_accounted_session:
        is_unavail = _session.status.startswith('unavailable:')
        is_crashed = (_session.status in ('closed', 'cancelled') and _session.proc.poll() is not None and _session.restore)
        if is_unavail or is_crashed:
            _last_accounted_session = _session
            _record_restore_failure(scope, identity, _session.status, ts)

    if REQUEST.exists():
        stat=REQUEST.lstat()
        requested=REQUEST.read_text().strip()
        REQUEST.unlink()
        silent_reverify = requested.startswith('reverify:')
        req_grant = requested[9:] if silent_reverify else requested
        if (not scope or (req_grant and req_grant!=scope[2]) or disabled or stat.st_uid!=os.getuid()
                or not 0<=time.time()-stat.st_mtime<30):
            return 'request_expired_or_unbound'
        if silent_reverify and identity and _saved(db, identity):
            # Triggered after binding WandDraft's own Keychain partition: swap cleanly to silent restore=True!
            if _session is not None:
                try:
                    _session.stop()
                except Exception:
                    pass
                _session = None
            _keychain_blocked = None
            _last_error = ''
            _last_error_at = None
            _retry_count = 0
            _next_retry_at = None
            _retries_exhausted = False
            _pending_recovery_trigger = None
            _last_accounted_session = None
            _persistent_acl_verified = None
            _last_attempt_at = ts
            _attempted = scope
            _session = Session(scope, identity, restore=True)
            if isinstance(getattr(_session, 'proc', None), subprocess.Popen):
                settle_end = time.time() + 1.5
                while time.time() < settle_end and _session.status == 'restoring' and _session.proc.poll() is None:
                    time.sleep(0.03)
                if _session.status.startswith('unavailable:'):
                    _last_accounted_session = _session
                    _record_restore_failure(scope, identity, _session.status, ts)
        else:
            # User explicitly clicked "解锁钥匙串": tear down any non-ready session and reset retry state!
            if _session is not None and _session.status != 'ready':
                try:
                    _session.stop()
                except Exception:
                    pass
                _session = None
            if not _session or _session.proc.poll() is not None:
                _keychain_blocked = None
                _last_error = ''
                _last_error_at = None
                _retry_count = 0
                _next_retry_at = None
                _retries_exhausted = False
                _pending_recovery_trigger = None
                _last_accounted_session = None
                _persistent_acl_verified = None
                _last_attempt_at = ts
                _attempted = scope
                _session = Session(scope, identity, direct=True) if identity else Session(scope, identity)
    else:
        # P0-01 (Build 4049): Strictly bounded silent restore — impossible to loop!
        has_active_helper = bool(_session is not None and _session.proc.poll() is None)
        is_first_attempt = (_attempted != scope and _retry_count == 0 and _keychain_blocked is None)
        backoff_due = bool(not _retries_exhausted and _next_retry_at is not None and ts >= _next_retry_at)
        trigger_due = bool(_pending_recovery_trigger is not None)
        should_try_restore = bool(
            not disabled
            and identity
            and _saved(db, identity)
            and not has_active_helper
            and (is_first_attempt or backoff_due or trigger_due)
        )
        if should_try_restore:
            # Consume BOTH one-shot trigger AND scheduled retry timestamp IMMEDIATELY before launch!
            _pending_recovery_trigger = None
            _next_retry_at = None
            _last_attempt_at = ts
            _attempted = scope
            _last_accounted_session = None
            _session = Session(scope, identity, restore=True)
            # For real WandDraft subprocesses (never unit-test Mocks), wait up to 0.35s so fast
            # Keychain responses (ready or -25293 in ~60ms) settle cleanly on THIS tick!
            if isinstance(getattr(_session, 'proc', None), subprocess.Popen):
                settle_end = time.time() + 0.35
                while time.time() < settle_end and _session.status == 'restoring' and _session.proc.poll() is None:
                    time.sleep(0.02)
                if _session.status.startswith('unavailable:') or (_session.status in ('closed', 'cancelled') and _session.proc.poll() is not None):
                    _last_accounted_session = _session
                    _record_restore_failure(scope, identity, _session.status, ts)
    if _session and _session.status=='ready':
        if _session.restore:
            _persistent_acl_verified = True
        if (_carry_ready_at is not None and _session.scope and _carry_ready_at[0] == _session.scope[3]
                and _session.ready_at is not None and _carry_ready_at[1] < _session.ready_at):
            _session.ready_at = _carry_ready_at[1]
        if _last_error or _retry_count > 0 or _last_recovery_at is None:
            _last_recovery_at = ts
        _last_error = ''
        _last_error_at = None
        _keychain_blocked = None
        _retry_count = 0
        _next_retry_at = None
        _retries_exhausted = False
        _pending_recovery_trigger = None
        _last_accounted_session = None
        if _session.remember:
            if not _remember(db,scope,identity):return 'remember_pending'
            _session.remember=False
            _session.had_choice=False
            _attempted=None
            # Replace the interactive WandDraft process (whose NSAlert window can linger while stdin blocks)
            # with a clean headless restore=True session now that Keychain access & consent are saved.
            if not _session.restore and _saved(db, identity):
                try:
                    headless = Session(scope, identity, restore=True)
                    deadline = time.time() + 2.5
                    while time.time() < deadline and headless.status == 'restoring' and headless.proc.poll() is None:
                        time.sleep(0.05)
                    if headless.status == 'ready':
                        old_s = _session
                        _session = headless
                        _persistent_acl_verified = True
                        old_s.stop()
                    else:
                        if headless.status == 'unavailable:-25293':
                            _persistent_acl_verified = False
                        headless.stop()
                except Exception:
                    pass
        elif (not _session.restore and _saved(db, identity) and _persistent_acl_verified is None
              and isinstance(getattr(_session, 'proc', None), subprocess.Popen)):
            # Verify whether silent restore actually persists after direct Keychain unlock!
            try:
                headless = Session(scope, identity, restore=True)
                deadline = time.time() + 2.0
                while time.time() < deadline and headless.status == 'restoring' and headless.proc.poll() is None:
                    time.sleep(0.05)
                if headless.status == 'ready':
                    old_s = _session
                    _session = headless
                    _persistent_acl_verified = True
                    old_s.stop()
                else:
                    if headless.status == 'unavailable:-25293':
                        _persistent_acl_verified = False
                    headless.stop()
            except Exception:
                pass
        elif getattr(_session, 'had_choice', False) is True:
            # User explicitly chose "仅本次" in the interactive dialog.
            with db:
                if _saved(db, identity):
                    db.execute('DELETE FROM draft_resume_consent WHERE grant_id=?', (scope[2],))
                _set_room_pref_locked(db, scope[0], 'once')
            _session.had_choice=False
    return _session.status if _session else (_last_error or 'idle')


def for_new_job(db,room,person,epoch,ids,created):
    import role_rules
    s=_session
    other=not s or (room,person)!=s.scope[:2]
    import dm_modes
    import group_rules as gr
    def sharing():
        if not s or not other:return None
        target=role_rules.shared_scope(db,s.scope,room,person)
        if target:return target
        dm_hit = next((x for x in dm_modes.model_scopes(db) if x[:2]==(room,person) and x[3]==s.scope[3]),None)
        if dm_hit:return dm_hit
        return next((x for x in gr.active_group_scopes(db) if x[0]==room and x[3]==s.scope[3]),None)
    shared=sharing()
    if other and not shared:
        if dm_modes.dm.get(db,room) or gr.get(db,room):return lambda body,cancel: (None,'keychain_confirmation_required',0)
        scope=model_binding(db) if not s else None
        if (scope and (room,person)==scope[:2]) or (role_rules.installed(db) and db.execute(
                'SELECT 1 FROM dm_role_members WHERE room=? AND person=?',(room,person)).fetchone()):
            return lambda body,cancel: (None,'keychain_confirmation_required',0)
        return None
    def send(body,cancel):
        if (not s.ready_at or s.status!='ready' or epoch!=s.scope[3] or s is not _session
                or not s.ready_at<=created<time.time() or model_binding(db)!=s.scope
                or (shared and shared!=sharing())
                or (s.scope[-1]==253402300799 and s.identity!=_identity(db,s.scope))):
            return None,'keychain_confirmation_required',0
        import decision_engine as de
        for eid in ids:
            row=db.execute('SELECT captured_at FROM context_events WHERE id=? AND room=? AND direction=\'other\'',
                           (eid,room)).fetchone()
            # SQLite CURRENT_TIMESTAMP truncates captured_at to whole seconds; allow 1s truncation tolerance.
            if not row or (de._parse_captured_epoch(row[0]) or 0) + 1.0 < s.ready_at:
                return None,'cancelled',0
        return s.request(body,cancel)
    return send
