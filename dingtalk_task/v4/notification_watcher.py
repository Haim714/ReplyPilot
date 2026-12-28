#!/usr/bin/env python3
"""
Phase 5 Round 2 Pre-Work (Build 4032 · P0-08 & P0-09):
Independent macOS DingTalk Notification Banner Watcher & 4-Channel Unified Message Collector.

Channels:
  - Channel A: `notification_banner` (macOS Notification Center AX / DingTalk toast AX)
  - Channel B: `session_list`        (DingTalk sidebar session preview)
  - Channel C: `chat_window`         (DingTalk main chat window)
  - Channel D: `independent_chat_window` (DingTalk popped-out independent chat windows)

HARD INVARIANTS:
  - Notification detection runs INDEPENDENTLY of main chat window state (continues even when
    DingTalk is minimized, occluded, on another space, or not on a chat page!).
  - Strictly filters to DingTalk-only notifications (ignores all other apps).
  - Unconfirmed notification previews NEVER enter `events`, NEVER enter long-term memory, and
    NEVER trigger unattended real auto-send.
  - Same incoming message observed across multiple channels merges into ONE canonical event_id
    preserving all channel evidences; consecutive identical messages ('111', '111', '111') are
    preserved as distinct messages.
"""

import calendar
import hashlib
import json
import re
import sqlite3
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path

from sidebar_evidence import RAW_FORMAT, sidebar_matches, verified_list_waves, preview_relation, at_preview_limit

V4_DIR = Path(__file__).resolve().parent
PROBE_BIN = V4_DIR / 'notification_probe'

MULTICHANNEL_STATUSES = (
    'NOTIFICATION_DETECTED',
    'PREVIEW_ONLY',
    'WAITING_FULL_BODY',
    'SESSION_MATCHED',
    'BODY_CONFIRMED',
    'MERGED',
    'AMBIGUOUS',
    'IGNORED',
)

HIDDEN_PREVIEW_RE = re.compile(
    r'^(?:[您你]有\s*(?:\d+|一|两|多)\s*条新消息|收到\s*(?:\d+|一|两|多)\s*条新消息|(?:\d+|一|两|多)\s*条新消息|发来(?:\d+|一|两|多)?条(?:新)?消息|\[?新消息\]?|You have \d+ new messages?|New message)$',
    re.I,
)
GROUP_SENDER_PREFIX_RE = re.compile(r'^([^\s:：]{1,24})\s*[:：]\s*(.+)$', re.S)
AT_SELF_RE = re.compile(r'(?:\[有人@你\]|\[有人@我\]|@所有人|@全体成员)')


def _norm(s):
    return re.sub(r'\s+', ' ', str(s or '').strip())


def _is_ro(db):
    try:
        r = db.execute("PRAGMA query_only").fetchone()
        return bool(r and int(r[0]) == 1)
    except sqlite3.Error:
        return True


def _ensure_col(db, table, col, ddl):
    cols = {r[1] for r in db.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def _capture_room_baseline(db, room_id):
    if room_id is None:
        return 0, None
    try:
        r = db.execute(
            "SELECT coalesce(max(id), 0), max(position) FROM context_events WHERE room=?",
            (int(room_id),),
        ).fetchone()
        if r:
            return int(r[0] or 0), (int(r[1]) if r[1] is not None else None)
    except sqlite3.Error:
        pass
    return 0, None


def _parse_sqlite_ts(ts_str):
    s = str(ts_str or '').strip()
    if not s:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S'):
        try:
            # events.captured_at is SQLite CURRENT_TIMESTAMP (UTC).
            return calendar.timegm(time.strptime(s[:19], fmt))
        except (ValueError, TypeError):
            pass
    return None


def install_multichannel_tables(db):
    """P0-08 & P0-09: Strictly additive tables for notifications & 4-channel unified candidates."""
    if _is_ro(db):
        return
    with db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS notification_events(
                id INTEGER PRIMARY KEY,
                notification_id TEXT NOT NULL UNIQUE,
                platform TEXT NOT NULL DEFAULT 'dingtalk',
                detected_at REAL NOT NULL,
                notification_title TEXT NOT NULL DEFAULT '',
                sender_candidate TEXT NOT NULL DEFAULT '',
                room_candidate TEXT NOT NULL DEFAULT '',
                preview_text TEXT NOT NULL DEFAULT '',
                message_type TEXT NOT NULL DEFAULT 'text',
                is_group_candidate INTEGER NOT NULL DEFAULT 0,
                has_at_self INTEGER NOT NULL DEFAULT 0,
                is_truncated INTEGER NOT NULL DEFAULT 0,
                body_unavailable INTEGER NOT NULL DEFAULT 0,
                source_type TEXT NOT NULL DEFAULT 'macos_notification_center_ax',
                confidence REAL NOT NULL DEFAULT 0.85,
                instance_signature TEXT NOT NULL DEFAULT '',
                match_status TEXT NOT NULL DEFAULT 'NOTIFICATION_DETECTED',
                matched_room_id INTEGER,
                matched_person_id INTEGER,
                matched_event_id INTEGER,
                occurrence_count INTEGER NOT NULL DEFAULT 1,
                last_seen_at REAL NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_ne_sig_seen ON notification_events(instance_signature, last_seen_at)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_ne_status ON notification_events(match_status, matched_event_id)")

        db.execute(
            """CREATE TABLE IF NOT EXISTS multichannel_candidates(
                id INTEGER PRIMARY KEY,
                candidate_id TEXT NOT NULL UNIQUE,
                platform TEXT NOT NULL DEFAULT 'dingtalk',
                channel TEXT NOT NULL,
                room_id INTEGER,
                person_id INTEGER,
                room_candidate TEXT NOT NULL DEFAULT '',
                sender_candidate TEXT NOT NULL DEFAULT '',
                preview_text TEXT NOT NULL DEFAULT '',
                body_hash TEXT NOT NULL DEFAULT '',
                message_key TEXT NOT NULL DEFAULT '',
                unread_hint INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'NOTIFICATION_DETECTED',
                matched_event_id INTEGER,
                source_evidences_json TEXT NOT NULL DEFAULT '[]',
                detected_at REAL NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_mcc_room_status ON multichannel_candidates(room_id, status)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_mcc_ev ON multichannel_candidates(matched_event_id)")
        # Build 4033 (P0-03 & P1-01) additive columns for exact instance_id dedup, truncation flag & post-baseline fusion
        for col, ddl in (
            ('instance_id', "TEXT NOT NULL DEFAULT ''"),
            ('baseline_max_event_id', "INTEGER NOT NULL DEFAULT 0"),
            ('baseline_max_position', "INTEGER"),
            ('needs_count_verify', "INTEGER NOT NULL DEFAULT 0"),
        ):
            _ensure_col(db, 'notification_events', col, ddl)
        for col, ddl in (
            ('instance_id', "TEXT NOT NULL DEFAULT ''"),
            ('is_truncated', "INTEGER NOT NULL DEFAULT 0"),
            ('baseline_max_event_id', "INTEGER NOT NULL DEFAULT 0"),
            ('baseline_max_position', "INTEGER"),
            ('occurrence_count', "INTEGER NOT NULL DEFAULT 1"),
            ('needs_count_verify', "INTEGER NOT NULL DEFAULT 0"),
        ):
            _ensure_col(db, 'multichannel_candidates', col, ddl)


class BannerStream:
    """Capture transient banners while the database owner is reading chat windows."""
    def __init__(self, binary=PROBE_BIN):
        self.binary=binary
        self.lock=threading.Lock()
        self.buffer=deque(maxlen=128)
        self.last={}
        self.previous={}
        self.frames=self.dropped=self.restarts=0
        self.counts=dict(nc_frames=0, filtered_frames=0, small_frames=0, oversize_frames=0,
                         toast_frames=0, ding_frames=0, rejected=0, buffered=0, hidden=0,
                         nc_created=0, dt_created=0, last_detected_at=0,
                         nc_empty=0, nc_unsafe=0, nc_recovered=0, nc_single_line=0,
                         nc_previews=0, dt_previews=0,
                         dt_empty=0, dt_no_children=0, dt_unsafe=0, dt_recovered=0, dt_single_line=0,
                         dt_last_seen=0)
        self.previous_created={}
        self.received=0
        self.started=0
        self.process=None
        self.stopping=threading.Event()
        self.sidebar_signal=threading.Event()
        self.sidebar_signal_at=0.0
        self.fallback = dict(attempts=0, successes=0, failures=0, last_at=None,
                             last_ok=None, last_count=0, last_error='')

    def capture(self,frame,ts):
        with self.lock:
            self.frames+=1
            self.received=time.monotonic()
            previous_empty = self.last.get('dt_empty', 0)
            self.last={k:v for k,v in frame.items() if k!='notifications'}
            if not frame.get('ok'):
                return
            # A blank DingTalk toast is only a scheduling signal, never a
            # notification record. Rate-limit checks for persistent empty popups.
            wake = bool(frame.get('dt_toasts_scanned') and frame.get('dt_empty',0)>previous_empty)
            # Never turn a blank notification into a message. Only recheck an
            # already readable sidebar after an attributed DingTalk popup.
            if (not wake and frame.get('dt_toasts_scanned') and frame.get('dt_no_children')
                    and not frame.get('notifications') and self.received-self.sidebar_signal_at>=3):
                wake=True
            for key,field in [('nc_frames','nc_windows_scanned'),('filtered_frames','nc_non_dingtalk_filtered'),
                              ('small_frames','nc_small_skipped'),('oversize_frames','nc_oversize_skipped'),
                              ('toast_frames','dt_toasts_scanned'),('ding_frames','notifications')]:
                self.counts[key]+=int(bool(frame.get(field)))
            if frame.get('dt_toasts_scanned'):
                self.counts['dt_last_seen']=int(ts)
            for key in ('dt_empty','dt_no_children','dt_unsafe','dt_recovered','dt_single_line',
                        'nc_empty','nc_unsafe','nc_recovered','nc_single_line'):
                self.counts[key]+=int(bool(frame.get(key)))
            for key in ('nc_created','dt_created'):
                value=int(frame.get(key,0))
                self.counts[key]+=max(0,value-self.previous_created.get(key,0))
                self.previous_created[key]=value
            current={}
            for item in frame.get('notifications',[]):
                parsed=parse_raw_notification(item)
                if not parsed or not parsed['notification_title']:
                    self.counts['rejected']+=1
                    continue
                key=(parsed['source_type'],parsed['instance_id'] or parsed['instance_signature'],
                     parsed['notification_title'],parsed['sender_candidate'],parsed['preview_text'])
                if key in current:
                    continue
                current[key]=ts
                if key in self.previous:continue
                wake = True
                self.counts['buffered']+=1
                self.counts['hidden']+=int(parsed['body_unavailable'])
                if parsed['preview_text'] and not parsed['body_unavailable']:
                    counter={'macos_notification_center_ax':'nc_previews','dingtalk_toast_ax':'dt_previews'}.get(parsed['source_type'])
                    if counter:
                        self.counts[counter]+=1
                self.counts['last_detected_at']=int(ts)
                if len(self.buffer)==self.buffer.maxlen:
                    self.dropped+=1
                self.buffer.append((ts,item))
            # Suppress duplicate frames, but preserve changes in a reused banner.
            self.previous=current
            if wake:
                self.sidebar_signal_at=self.received
                self.sidebar_signal.set()

    def wait_sidebar_signal(self, timeout):
        if not self.sidebar_signal.wait(timeout):
            return False
        with self.lock:
            self.sidebar_signal.clear()
            return time.monotonic()-self.sidebar_signal_at < 2

    def run(self):
        while not self.stopping.is_set():
            try:
                with subprocess.Popen([str(self.binary),'--watch'],stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL,stdin=subprocess.DEVNULL) as proc:
                    self.started=time.monotonic()
                    self.process=proc
                    self.previous_created={}
                    try:
                        for line in proc.stdout:
                            if self.stopping.is_set():break
                            self.capture(json.loads(line),time.time())
                    finally:
                        if proc.poll() is None:proc.kill()
            except (OSError,ValueError,TypeError,AttributeError):
                pass
            self.process=None
            self.restarts+=1
            self.stopping.wait(2)

    def drain(self):
        with self.lock:
            frames=list(self.buffer)
            self.buffer.clear()
            age=time.monotonic()-self.received if self.received else None
            health=dict(self.last,stream_frames=self.frames,stream_dropped=self.dropped,
                        stream_counts=dict(self.counts),stream_nc_observing=bool(self.last.get('nc_observing')),
                        stream_dt_observing=bool(self.last.get('dt_observing')),
                        stream_restarts=self.restarts,stream_live=age is not None and age<3 and bool(self.last.get('ok')))
        if self.started and time.monotonic()-max(self.started,self.received)>6:
            proc=self.process
            if proc and proc.poll() is None:proc.kill()
        return health,frames

    def stop(self):
        self.stopping.set()
        proc=self.process
        if proc and proc.poll() is None:proc.terminate()


_stream=None


_last_probe_fallback_at = time.time()


def start_stream():
    global _stream
    if _stream is None:
        _stream=BannerStream()
        threading.Thread(target=_stream.run,daemon=True,name='banner-stream').start()


def probe_notifications(probe_bin=None, summary_only=False):
    """Run native AX `notification_probe` (ZERO clicks, ZERO focus steal, strictly DingTalk-only)."""
    exe = Path(probe_bin) if probe_bin else PROBE_BIN
    if not exe.is_file():
        return {'ok': False, 'reason': 'notification_probe_missing', 'notifications': [], 'source': 'notification_ax'}
    cmd = [str(exe)]
    if summary_only:
        cmd.append('--summary-only')
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=4)
        if p.stdout.strip():
            return json.loads(p.stdout.strip().splitlines()[-1])
        return {'ok': False, 'reason': 'notification_probe_empty', 'notifications': [], 'source': 'notification_ax'}
    except subprocess.TimeoutExpired:
        return {'ok': False, 'reason': 'notification_probe_timeout', 'notifications': [], 'source': 'notification_ax'}
    except Exception as e:
        return {'ok': False, 'reason': f'notification_probe_error:{type(e).__name__}', 'notifications': [], 'source': 'notification_ax'}


def parse_raw_notification(raw):
    """P0-08: Parse raw DingTalk notification into structured fields; reject non-DingTalk apps!"""
    if not isinstance(raw, dict):
        return None
    plat = str(raw.get('platform') or 'dingtalk').strip().lower()
    src_app = str(raw.get('app_name') or raw.get('source_app') or '').strip()
    if (plat != 'dingtalk' or (src_app and src_app.lower() not in ('钉钉','dingtalk'))
            or raw.get('bundle_id') not in (None,'','com.alibaba.DingTalkMac')):
        return None

    title = _norm(raw.get('notification_title') or raw.get('title') or '')
    body_raw = str(raw.get('preview_text') if raw.get('preview_text') is not None else (raw.get('body') or '')).strip()
    src_type = str(raw.get('source_type') or 'macos_notification_center_ax')
    conf = float(raw.get('confidence') or 0.85)

    body_unavailable = False
    is_truncated = False
    has_at = False
    is_group = False
    room_cand = title
    sender_cand = title
    preview = body_raw
    msg_type = 'text'

    if not body_raw or HIDDEN_PREVIEW_RE.match(body_raw):
        body_unavailable = True
        preview = ''
        msg_type = 'body_unavailable'
    else:
        if body_raw.endswith('...') or body_raw.endswith('…') or bool(raw.get('is_truncated')):
            is_truncated = True
        body_clean = re.sub(r'^\[\s*\d+\s*条\]\s*', '', body_raw)
        if AT_SELF_RE.search(body_clean) or AT_SELF_RE.search(title):
            has_at = True
            body_clean = re.sub(r'^\[(?:有人@你|有人@我)\]\s*', '', body_clean)
        # Detect group notification format: Title = Group Name, Body = "Sender: Message"
        m_grp = GROUP_SENDER_PREFIX_RE.match(body_clean)
        if m_grp and not body_clean.startswith(('http://', 'https://')):
            cand_sp = m_grp.group(1).strip()
            cand_msg = m_grp.group(2).strip()
            if cand_sp and cand_msg and cand_sp != title:
                is_group = True
                room_cand = title
                sender_cand = cand_sp
                preview = cand_msg
        if preview in ('[图片]', '[语音]', '[文件]', '[视频]', '[表情]'):
            msg_type = 'media_placeholder'

    if not title and not preview and not body_unavailable:
        body_unavailable = True
        msg_type = 'body_unavailable'

    sig = str(raw.get('instance_signature') or '').strip()
    if not sig:
        sig = hashlib.sha256(f"{src_type}|{title}|{preview}|{raw.get('instance_id') or ''}".encode('utf-8')).hexdigest()[:16]

    return {
        'platform': 'dingtalk',
        'notification_title': title,
        'sender_candidate': sender_cand,
        'room_candidate': room_cand,
        'preview_text': preview,
        'message_type': msg_type,
        'is_group_candidate': bool(is_group or raw.get('is_group_candidate')),
        'has_at_self': bool(has_at or raw.get('has_at_self')),
        'is_truncated': bool(is_truncated),
        'body_unavailable': bool(body_unavailable),
        'source_type': src_type,
        'confidence': conf,
        'instance_signature': sig,
        'instance_id': str(raw.get('instance_id') or ''),
    }


def _match_room_and_person(db, room_candidate, sender_candidate, is_group):
    """Best-effort read-only match to confirmed conversation & person (never merges ambiguous homonyms!)."""
    rid = None
    pid = None
    ambiguous = False
    rc = _norm(room_candidate)
    sc = _norm(sender_candidate)
    if rc:
        try:
            rows = db.execute("SELECT id, kind, coalesce(identity_status,'confirmed') FROM conversations WHERE title=?", (rc,)).fetchall()
            if len(rows) == 1 and str(rows[0][2]) not in ('conflict', 'unconfirmed'):
                rid = int(rows[0][0])
            elif len(rows) > 1:
                ambiguous = True
        except sqlite3.Error:
            pass
    if sc:
        try:
            prows = db.execute(
                """SELECT p.id FROM people p LEFT JOIN contact_profiles cp ON cp.person_id=p.id
                   WHERE p.id != 1 AND (p.display_name=? OR p.name=? OR cp.remark_name=?)""",
                (sc, sc, sc),
            ).fetchall()
            if len(prows) == 1:
                pid = int(prows[0][0])
        except sqlite3.Error:
            pass
    return rid, pid, ambiguous


def ingest_notifications(db, raw_notifications, *, now_ts=None, repeat_window_sec=12.0):
    """P0-08 & P0-09: Ingest DingTalk notifications cleanly:
    - Filters non-DingTalk notifications;
    - Deduplicates repeated polls of the SAME on-screen banner (`same instance_signature` within `repeat_window_sec`
      when no distinct `instance_id` is supplied);
    - Preserves distinct rapid consecutive notifications (including 3 identical '111' messages with distinct
      `instance_id` or banner updates!);
    - Creates corresponding `multichannel_candidates` entries (NEVER writes into `events`!)."""
    if _is_ro(db):
        return {'ok': False, 'error_code': 'db_read_only', 'inserted': 0, 'updated': 0, 'filtered': 0}
    install_multichannel_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    inserted, updated, filtered = 0, 0, 0
    created_ids = []

    for raw in (raw_notifications or []):
        parsed = parse_raw_notification(raw)
        if parsed is None:
            filtered += 1
            continue
        rid, pid, is_amb = _match_room_and_person(db, parsed['room_candidate'], parsed['sender_candidate'], parsed['is_group_candidate'])
        init_st = 'AMBIGUOUS' if is_amb else ('SESSION_MATCHED' if rid is not None else 'NOTIFICATION_DETECTED')
        if parsed['body_unavailable']:
            init_st = 'NOTIFICATION_DETECTED'

        # P0-03 (Build 4033 · Scenarios 4 & 5):
        #   - If `instance_id` is non-empty and already recorded -> SAME banner instance polled repeatedly!
        #     Update occurrence_count & last_seen_at on BOTH tables; NEVER create duplicate candidates!
        #   - If `instance_id` is empty and same `instance_signature` was seen within `repeat_window_sec`
        #     (including same batch of identical banners without IDs) -> update occurrence_count on BOTH
        #     tables and mark `needs_count_verify=1` so chat window full-body verification resolves exact count!
        sig = parsed['instance_signature']
        inst_id = str(parsed.get('instance_id') or '').strip()
        existing = None
        if inst_id:
            existing = db.execute(
                """SELECT id, notification_id, preview_text, last_seen_at,room_candidate,sender_candidate
                   FROM notification_events
                   WHERE source_type=? AND instance_id=?
                   ORDER BY id DESC LIMIT 1""",
                (parsed['source_type'], inst_id),
            ).fetchone()
            # Notification Center can reuse a banner container when the next message arrives.
            if existing and (existing[2]!=parsed['preview_text'] or existing[4:]!=(parsed['room_candidate'],parsed['sender_candidate'])
                             or ts-float(existing[3] or 0)>repeat_window_sec):
                existing=None
        else:
            existing = db.execute(
                """SELECT id, notification_id, preview_text, last_seen_at
                   FROM notification_events
                   WHERE instance_signature=? AND last_seen_at >= ?
                   ORDER BY id DESC LIMIT 1""",
                (sig, ts - float(repeat_window_sec)),
            ).fetchone()

        if existing:
            ex_id, ex_nid = int(existing[0]), str(existing[1])
            needs_cv = 0 if inst_id else 1
            with db:
                db.execute(
                    """UPDATE notification_events
                       SET occurrence_count=occurrence_count+1,
                           needs_count_verify=CASE WHEN ?=1 THEN 1 ELSE needs_count_verify END,
                           last_seen_at=?, updated_at=CURRENT_TIMESTAMP
                       WHERE id=?""",
                    (needs_cv, ts, ex_id),
                )
                db.execute(
                    """UPDATE multichannel_candidates
                       SET occurrence_count=occurrence_count+1,
                           needs_count_verify=CASE WHEN ?=1 THEN 1 ELSE needs_count_verify END,
                           updated_at=CURRENT_TIMESTAMP
                       WHERE candidate_id=?""",
                    (needs_cv, f"MCC-{ex_nid}"),
                )
            updated += 1
            continue

        base_eid, base_pos = _capture_room_baseline(db, rid)
        nid = f"NTF-{int(ts)}-{uuid.uuid4().hex[:8]}"
        b_hash = hashlib.sha256(_norm(parsed['preview_text']).encode('utf-8')).hexdigest()[:16] if parsed['preview_text'] else ''
        with db:
            db.execute(
                """INSERT INTO notification_events(
                    notification_id, platform, detected_at, notification_title, sender_candidate,
                    room_candidate, preview_text, message_type, is_group_candidate, has_at_self,
                    is_truncated, body_unavailable, source_type, confidence, instance_signature,
                    match_status, matched_room_id, matched_person_id, occurrence_count, last_seen_at,
                    instance_id, baseline_max_event_id, baseline_max_position, needs_count_verify
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,0)""",
                (
                    nid, 'dingtalk', ts, parsed['notification_title'], parsed['sender_candidate'],
                    parsed['room_candidate'], parsed['preview_text'], parsed['message_type'],
                    1 if parsed['is_group_candidate'] else 0, 1 if parsed['has_at_self'] else 0,
                    1 if parsed['is_truncated'] else 0, 1 if parsed['body_unavailable'] else 0,
                    parsed['source_type'], parsed['confidence'], sig, init_st, rid, pid, ts,
                    inst_id, base_eid, base_pos,
                ),
            )
            ev_obj = [{'channel': 'notification_banner', 'notification_id': nid, 'source_type': parsed['source_type'], 'instance_id': inst_id, 'detected_at': round(ts, 2), 'truncated': parsed['is_truncated'], 'body_unavailable': parsed['body_unavailable']}]
            db.execute(
                """INSERT INTO multichannel_candidates(
                    candidate_id, platform, channel, room_id, person_id, room_candidate,
                    sender_candidate, preview_text, body_hash, status, source_evidences_json, detected_at,
                    instance_id, is_truncated, baseline_max_event_id, baseline_max_position, occurrence_count, needs_count_verify
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,0)""",
                (
                    f"MCC-{nid}", 'dingtalk', 'notification_banner', rid, pid,
                    parsed['room_candidate'], parsed['sender_candidate'],
                    parsed['preview_text'], b_hash, init_st,
                    json.dumps(ev_obj, ensure_ascii=False), ts,
                    inst_id, 1 if parsed['is_truncated'] else 0, base_eid, base_pos,
                ),
            )
        inserted += 1
        created_ids.append(nid)

    return {'ok': True, 'inserted': inserted, 'updated': updated, 'filtered': filtered, 'notification_ids': created_ids}


def record_channel_candidate(db, *, channel, room_id=None, person_id=None, room_candidate='', sender_candidate='', preview_text='', message_key='', unread_hint=0, is_truncated=False, baseline_max_event_id=None, baseline_max_position=None, now_ts=None, source_key=None):
    """P0-09 & P1-01: Record a candidate from Channel B (`session_list`), Channel C (`chat_window`), or Channel D (`independent_chat_window`)."""
    if _is_ro(db):
        return {'ok': False, 'error_code': 'db_read_only'}
    install_multichannel_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    hash_text = preview_text if channel == 'session_list' and source_key else _norm(preview_text)
    b_hash = hashlib.sha256(hash_text.encode('utf-8')).hexdigest()[:16] if hash_text else ''
    cid = f"MCC-{channel[:4]}-{int(ts)}-{uuid.uuid4().hex[:8]}"
    st = 'BODY_CONFIRMED' if channel in ('chat_window', 'independent_chat_window') else ('PREVIEW_ONLY' if room_id is None else 'WAITING_FULL_BODY')
    ev = [{'channel': channel, 'detected_at': round(ts, 2), 'message_key': str(message_key or ''), 'unread_hint': int(unread_hint or 0)}]
    if channel == 'session_list' and source_key:
        # A sidebar revision identifies an observation, not a DingTalk message.
        cid = f'MCC-list-{room_id}-{source_key}'
        ev[0]['source_key'] = source_key
        ev[0]['preview_format'] = RAW_FORMAT
    if baseline_max_event_id is None:
        if channel in ('chat_window', 'independent_chat_window'):
            b_eid, b_pos = 0, None
        else:
            b_eid, b_pos = _capture_room_baseline(db, room_id)
    else:
        b_eid = int(baseline_max_event_id or 0)
        b_pos = baseline_max_position
    eff_trunc = bool(is_truncated) or str(preview_text or '').rstrip().endswith(('...', '…'))
    if channel=='session_list' and source_key and at_preview_limit(preview_text or '',sender_candidate):
        # A 100-character message may also be exact. Wait for the keyed bubble.
        ev[0]['possible_cap']=100
    with db:
        inserted = db.execute(
            """INSERT INTO multichannel_candidates(
                candidate_id, platform, channel, room_id, person_id, room_candidate,
                sender_candidate, preview_text, body_hash, message_key, unread_hint,
                status, source_evidences_json, detected_at,
                is_truncated, baseline_max_event_id, baseline_max_position, occurrence_count, needs_count_verify
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,0) ON CONFLICT(candidate_id) DO NOTHING""",
            (cid, 'dingtalk', channel, room_id, person_id, room_candidate, sender_candidate,
             preview_text, b_hash, str(message_key or ''), int(unread_hint or 0), st,
             json.dumps(ev, ensure_ascii=False), ts,
             1 if eff_trunc else 0, b_eid, b_pos),
        ).rowcount
    return {'ok': True, 'candidate_id': cid, 'status': st, 'inserted': inserted}


def record_linked_list_evidence(db, rid, eid, sid, rev, observed_at, just_inserted, truncated):
    """A changed sidebar row can lag a window commit. Never infer it from a window alone."""
    if _is_ro(db):
        return 0
    install_multichannel_tables(db)
    row = db.execute('''SELECT s.preview_text,e.body,i.label FROM session_sync_tasks s
        JOIN context_events e ON e.room=s.room_id AND e.id=s.linked_event_id
        LEFT JOIN identities i ON i.id=e.author
        WHERE s.id=? AND s.preview_version=? AND s.room_id=? AND e.id=?''', (sid,rev,rid,eid)).fetchone()
    if not row or not sidebar_matches(*row, truncated):
        return 0
    source = f'session:{sid}:{rev}'
    evidence = json.dumps([{'channel':'session_list','source_key':source,
                            'detected_at':round(observed_at,2),'event_id':eid}])
    with db:
        return db.execute('''INSERT INTO multichannel_candidates(candidate_id,channel,room_id,
                unread_hint,status,matched_event_id,source_evidences_json,detected_at,is_truncated)
            SELECT ?,'session_list',s.room_id,s.unread,'MERGED',e.id,?,?,?
            FROM session_sync_tasks s JOIN context_events e ON e.room=s.room_id AND e.id=s.linked_event_id
            WHERE s.id=? AND s.preview_version=? AND s.source='session_list' AND s.room_id=? AND e.id=?
              AND s.task_state='completed_full_body' AND e.direction='other' AND coalesce(e.message_key,'')!=''
              AND e.id=(SELECT id FROM context_events WHERE room=s.room_id AND position IS NOT NULL
                        ORDER BY position DESC,id DESC LIMIT 1)
              AND (? OR EXISTS (SELECT 1 FROM multichannel_candidates w WHERE w.room_id=s.room_id
                  AND w.matched_event_id=e.id AND w.status='MERGED' AND w.message_key=e.message_key
                  AND w.channel IN ('chat_window','independent_chat_window') AND w.detected_at BETWEEN ? AND ?))
              AND NOT EXISTS (SELECT 1 FROM multichannel_candidates m WHERE m.room_id=s.room_id
                  AND m.matched_event_id=e.id AND m.channel='session_list')
            ON CONFLICT(candidate_id) DO NOTHING''',
            (f'MCC-list-{rid}-{source}',evidence,observed_at,int(truncated),sid,rev,rid,eid,
             int(just_inserted),observed_at-10,observed_at)).rowcount


def record_window_evidence(db, rid, rows, new_ids, *, independent=False, loaded_prefix=()):
    """Attest to a keyed incoming suffix, distinguishing loaded rows above the viewport."""
    if not new_ids or _is_ro(db):
        return 0
    visible = [r for r in rows if len(r)>=4 and r[1] in ('self','other')]
    if not visible or (loaded_prefix and independent):
        return 0
    window_rows=list(loaded_prefix)+visible
    install_multichannel_tables(db)
    channel = 'independent_chat_window' if independent else 'chat_window'
    tail = db.execute('''SELECT id,message_key,direction,body FROM context_events
        WHERE room=? AND position IS NOT NULL ORDER BY position DESC,id DESC LIMIT ?''',
        (rid,len(window_rows))).fetchall()
    ids = set(new_ids)
    observed = []
    for (eid,key,direction,body), row in zip(tail,reversed(window_rows)):
        if eid not in ids or direction!='other':
            break
        if not key or (key,direction,body)!=(row[0],row[1],row[3]):
            return 0
        observed.append((eid,key,len(observed)>=len(visible)))
    if loaded_prefix and len(observed)!=len(window_rows):
        return 0
    ts=time.time()
    count=0
    with db:
        for eid,key,above in reversed(observed):
            source={'channel':channel,'event_id':eid,'detected_at':round(ts,2)}
            if above:
                source['loaded_above_viewport']=True
            evidence=json.dumps([source])
            count+=db.execute('''INSERT INTO multichannel_candidates(candidate_id,channel,room_id,
                message_key,status,matched_event_id,source_evidences_json,detected_at)
                VALUES(?,?,?,?,'MERGED',?,?,?) ON CONFLICT(candidate_id) DO NOTHING''',
                (f'MCC-{channel}-{rid}-{eid}',channel,rid,key,eid,evidence,ts)).rowcount
    return count


def reconcile_multichannel_with_events(db, room_id, *, now_ts=None):
    """P0-03 & P1-01 (Build 4033): Strictly evidence-gated multi-channel fusion onto canonical `event_id`:
      1. Stable `message_key` conflict NEVER falls back to body matching (marks AMBIGUOUS, keeps original evidence).
      2. Old same-body events existing BEFORE candidate detection (`eid <= baseline_max_event_id` or older than
         arrival window) are NEVER falsely matched; candidate stays pending until the genuinely NEW event arrives!
      3. Prefix matching is ONLY permitted when `is_truncated == 1` (explicitly truncated) + `len >= 4` + post-baseline
         and speaker agreement; non-truncated short text NEVER merges onto a longer message!
      4. Preserves 1-to-1 matching for 3 distinct consecutive identical messages ('111', '111', '111') and preserves
         all channel evidences on `multichannel_candidates`."""
    if _is_ro(db):
        return {'ok': False, 'merged': 0}
    install_multichannel_tables(db)
    rid = int(room_id)
    room_row = db.execute("SELECT title, kind FROM conversations WHERE id=?", (rid,)).fetchone()
    room_title = str(room_row[0] or '') if room_row else ''
    room_kind = str(room_row[1] or 'unknown') if room_row else 'unknown'
    evs = db.execute(
        """SELECT e.id, e.position, e.direction, e.body, coalesce(e.message_key,''),
                  coalesce(i.label,''), coalesce(l.person_id, i.person), coalesce(e.captured_at,'')
           FROM context_events e
           LEFT JOIN identities i ON i.id=e.author
           LEFT JOIN identity_links l ON l.identity_id=e.author
           WHERE e.room=? AND e.direction='other'
           ORDER BY e.position ASC, e.id ASC""",
        (rid,),
    ).fetchall()
    self_bodies = {
        _norm(r[0]) for r in db.execute(
            "SELECT body FROM context_events WHERE room=? AND direction='self' AND coalesce(body,'')!=''",
            (rid,),
        ).fetchall()
        if _norm(r[0])
    }
    if not evs and not self_bodies:
        return {'ok': True, 'merged': 0}

    # Immediately retire sidebar self-reply echoes so they never linger as WAITING_FULL_BODY
    # and never poison personal_rules.valid() or scoped_reply.candidate()!
    if self_bodies:
        echo_rows = db.execute(
            """SELECT id, preview_text FROM multichannel_candidates
               WHERE room_id=? AND channel='session_list' AND matched_event_id IS NULL
                 AND status NOT IN ('MERGED','IGNORED')""",
            (rid,),
        ).fetchall()
        echo_ids = [
            int(ec_id) for ec_id, ec_txt in echo_rows
            if _norm(ec_txt) in self_bodies or str(ec_txt or '').strip().startswith(('我：', '我:'))
        ]
        if echo_ids:
            with db:
                for ec_id in echo_ids:
                    db.execute(
                        "UPDATE multichannel_candidates SET status='IGNORED', updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (ec_id,),
                    )
    if not evs:
        return {'ok': True, 'merged': 0}

    matched_by_channel = {}
    for ch_r, eid_r in db.execute(
        "SELECT channel, matched_event_id FROM multichannel_candidates WHERE room_id=? AND matched_event_id IS NOT NULL",
        (rid,),
    ).fetchall():
        matched_by_channel.setdefault(str(ch_r), set()).add(int(eid_r))

    cands = db.execute(
        """SELECT id, candidate_id, channel, preview_text, body_hash, message_key,
                  source_evidences_json, status, sender_candidate, person_id,
                  coalesce(is_truncated, 0), coalesce(baseline_max_event_id, 0),
                  baseline_max_position, detected_at, unread_hint
           FROM multichannel_candidates
           WHERE (room_id=? OR (room_id IS NULL AND room_candidate=?))
             AND matched_event_id IS NULL
             AND status NOT IN ('MERGED','IGNORED','AMBIGUOUS')
           ORDER BY detected_at ASC, id ASC""",
        (rid, room_title),
    ).fetchall()

    merged_n = 0
    ambiguous_n = 0
    legacy_hits = None
    for (cid_row, cid_str, ch, ptxt, bh, mkey, evs_j, cur_st,
         snd_cand, cand_pid, is_trunc, base_eid, base_pos, det_at, unread) in cands:
        pnorm = _norm(ptxt)
        mkey_s = str(mkey or '').strip()
        if not pnorm and not mkey_s:
            continue
        used_eids = matched_by_channel.setdefault(str(ch), set())
        hit_eid = None
        key_conflict = False
        relation = None
        sidebar = ch == 'session_list' and cid_str.startswith('MCC-list-') and not mkey_s
        if sidebar:
            try:
                evidence, = json.loads(evs_j)
                if cid_str != f"MCC-list-{rid}-{evidence['source_key']}":
                    continue
            except (ValueError, KeyError, TypeError):
                continue
            if evidence.get('preview_format') != RAW_FORMAT:
                # Pre-4041 revisions have lost whitespace. Only an independently
                # proven raw snapshot can repair them, never a future same text.
                if legacy_hits is None:
                    legacy_hits = {mid:eid for wave in verified_list_waves(db,rid=rid)
                                   for mid,eid,snapshot,_,_ in wave if snapshot}
                hit_eid = legacy_hits.get(cid_row)
                if not hit_eid or hit_eid in used_eids:
                    continue

        # Priority 1: Stable `message_key` — STRICT! NEVER fall back to body when key is present!
        if mkey_s:
            for eid, pos, d, body, emk, lbl, pid, cap_at in evs:
                emk_s = str(emk or '').strip()
                if emk_s and emk_s == mkey_s:
                    hit_eid = int(eid)
                    break
            if hit_eid is None:
                # Check if any event with same body has a CONFLICTING stable message_key -> AMBIGUOUS!
                for eid, pos, d, body, emk, lbl, pid, cap_at in evs:
                    emk_s = str(emk or '').strip()
                    if emk_s and emk_s != mkey_s and pnorm and _norm(body) == pnorm:
                        key_conflict = True
                        break
                if key_conflict:
                    with db:
                        db.execute(
                            "UPDATE multichannel_candidates SET status='AMBIGUOUS', updated_at=CURRENT_TIMESTAMP WHERE id=?",
                            (int(cid_row),),
                        )
                    ambiguous_n += 1
                continue

        # Priority 2: Evidence-gated chronological 1-to-1 match (STRICTLY post-baseline & truncation-gated!)
        if hit_eid is None and pnorm:
            p_clean = pnorm.rstrip('.…')
            snd_norm = _norm(snd_cand)
            allow_prefix = bool(int(is_trunc or 0) == 1 and len(p_clean) >= 4)
            ordinal = 0
            for eid, pos, d, body, emk, lbl, pid, cap_at in evs:
                eid_i = int(eid)
                if sidebar and base_pos is not None:
                    if pos is None or pos <= base_pos:
                        continue
                    ordinal += 1
                    # A jump from 1 to 3 exposes the third preview, not the second.
                    if unread and ordinal != unread:
                        continue
                if eid_i in used_eids:
                    continue
                # Scenario 1 Guard: NEVER match an older event that ALREADY existed before notification/preview detection!
                if ch in ('notification_banner', 'session_list'):
                    if int(base_eid or 0) > 0:
                        if eid_i <= int(base_eid):
                            continue
                        if base_pos is not None and pos is not None and int(pos) <= int(base_pos):
                            continue
                    else:
                        # Room wasn't matched at detection time; require event captured around/after detected_at
                        cap_ep = _parse_sqlite_ts(cap_at)
                        if cap_ep is not None and det_at is not None and cap_ep < float(det_at) - 15.0:
                            continue
                # Speaker agreement check when both sides carry reliable speaker info
                lbl_norm = _norm(lbl)
                if cand_pid is not None and pid is not None and int(cand_pid) != int(pid):
                    continue
                if room_kind == 'group' and snd_norm and lbl_norm and snd_norm != room_title and snd_norm != lbl_norm:
                    continue
                if sidebar:
                    if room_kind!='group' and emk and pos is not None and sidebar_matches(ptxt,body,lbl,is_trunc):
                        hit_eid = eid_i
                        break
                    # The list can render each LF as one space. Only acknowledge
                    # that lossy hint after the *whole* keyed wave was verified.
                    observed=preview_relation(ptxt,body,lbl if room_kind=='group' else None)
                    if (room_kind in ('direct','group') and emk and base_eid and ordinal>0 and ordinal==unread
                            and evidence.get('channel')=='session_list' and evidence.get('unread_hint')==ordinal
                            and observed and not is_trunc and pos==base_pos+ordinal
                            and db.execute("SELECT 1 FROM sqlite_master WHERE name='session_sync_batches'").fetchone()
                            and db.execute('''SELECT 1 FROM session_sync_batches b
                                WHERE b.room_id=? AND b.baseline_event_id=? AND b.baseline_position=?
                                  AND b.integrity_status='complete_verified' AND b.has_gap=0 AND b.batch_state='completed'
                                  AND b.baseline_bridge_verified=1 AND b.tail_preview_matched=1
                                  AND b.expected_incoming_count=b.verified_incoming_count
                                  AND b.fetched_self_count=0 AND b.verified_incoming_count>=?
                                  AND b.superseded_by_batch_id IS NULL AND b.history_isolated=0
                                  AND ? LIKE 'session:'||b.task_id||':%' LIMIT 1''',
                                (rid,base_eid,base_pos,unread,evidence['source_key'])).fetchone()):
                        hit_eid = eid_i
                        relation = observed
                        break
                    continue
                bnorm = _norm(body)
                # Scenario 2 Guard: Non-truncated text MUST match exact body; prefix ONLY if explicitly truncated!
                if bnorm == pnorm:
                    hit_eid = eid_i
                    break
                if allow_prefix and bnorm.startswith(p_clean):
                    hit_eid = eid_i
                    break

        if hit_eid is not None:
            used_eids.add(hit_eid)
            with db:
                db.execute(
                    "UPDATE multichannel_candidates SET room_id=?, matched_event_id=?, status='MERGED', updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (rid, hit_eid, int(cid_row)),
                )
                if relation:
                    db.execute('''UPDATE multichannel_candidates SET source_evidences_json=json_set(
                        source_evidences_json,'$[0].preview_match',?),is_truncated=? WHERE id=?''',
                        (relation,int(relation=='capped_100'),cid_row))
                if ch == 'notification_banner' and cid_str.startswith('MCC-'):
                    nid = cid_str[4:]
                    db.execute(
                        "UPDATE notification_events SET matched_room_id=?, matched_event_id=?, match_status='MERGED', updated_at=CURRENT_TIMESTAMP WHERE notification_id=?",
                        (rid, hit_eid, nid),
                    )
            merged_n += 1

    return {'ok': True, 'merged': merged_n, 'ambiguous': ambiguous_n}


def get_multichannel_summary(db):
    """Strictly desensitized statistics for health files, UI, and acceptance reports (ZERO raw text!)."""
    out = {
        'notification_total': 0,
        'notification_matched': 0,
        'notification_unmatched': 0,
        'multichannel_merged': 0,
        'multichannel_pending': 0,
        'by_channel': {},
        'by_status': {},
    }
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='notification_events'").fetchone():
            out['notification_total'] = int(db.execute("SELECT count(*) FROM notification_events").fetchone()[0] or 0)
            out['notification_matched'] = int(db.execute("SELECT count(*) FROM notification_events WHERE matched_event_id IS NOT NULL").fetchone()[0] or 0)
            out['notification_unmatched'] = out['notification_total'] - out['notification_matched']
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='multichannel_candidates'").fetchone():
            out['multichannel_merged'] = int(db.execute("SELECT count(*) FROM multichannel_candidates WHERE status='MERGED' OR matched_event_id IS NOT NULL").fetchone()[0] or 0)
            out['multichannel_pending'] = int(db.execute("SELECT count(*) FROM multichannel_candidates WHERE matched_event_id IS NULL AND status NOT IN ('MERGED','IGNORED')").fetchone()[0] or 0)
            out['by_channel'] = dict(db.execute("SELECT channel, count(*) FROM multichannel_candidates GROUP BY channel").fetchall())
            out['by_status'] = dict(db.execute("SELECT status, count(*) FROM multichannel_candidates GROUP BY status").fetchall())
    except sqlite3.Error:
        pass
    return out


def run_notification_poll_tick(db, *, probe_bin=None, now_ts=None):
    """Independent fault-isolated notification poll tick (runs even when DingTalk is minimized/occluded!)."""
    ts = float(now_ts if now_ts is not None else time.time())
    try:
        stream=_stream if not probe_bin else None
        info,frames=stream.drain() if stream else ({},[])
        pr=info if info.get('stream_live') else probe_notifications(probe_bin=probe_bin, summary_only=False)
        frames.extend((ts,item) for item in pr.get('notifications',[]))
        # Cross-check live streams independently, never poll the desktop for a replay.
        global _last_probe_fallback_at
        fallback_ran = False
        if (stream and info.get('stream_live') and probe_bin is None and now_ts is None
                and (ts < _last_probe_fallback_at or ts - _last_probe_fallback_at >= 10.0)):
            _last_probe_fallback_at = ts
            fallback_ran = True
            stats = stream.fallback
            stats.update(attempts=stats['attempts']+1, last_at=round(ts,1), last_count=0,
                         last_ok=False, last_error='probe_failed')
            try:
                poll = probe_notifications(summary_only=False)
                if poll.get('ok'):
                    items = poll.get('notifications', [])
                    if not isinstance(items, list):
                        raise ValueError('invalid notification frame')
                    frames.extend((ts,item) for item in items)
                    stats.update(last_ok=True, last_count=len(items), last_error='')
                    for k in ('nc_process_running','nc_windows_scanned','dt_toasts_scanned'):
                        if k in poll: pr[k] = poll[k]
                elif poll.get('reason') in ('notification_probe_timeout','notification_probe_empty',
                                            'notification_probe_missing','accessibility_not_trusted'):
                    stats['last_error'] = poll['reason']
            except Exception as exc:
                stats['last_error'] = type(exc).__name__
            stats['successes' if stats['last_ok'] else 'failures'] += 1
        inserted=updated=0
        try:
            install_multichannel_tables(db)
        except sqlite3.Error:
            if stream:
                with stream.lock:
                    stream.buffer.extendleft(reversed(frames))
            raise
        for index,(observed,item) in enumerate(frames):
            try:
                ing=ingest_notifications(db,[item],now_ts=observed)
            except sqlite3.Error:
                if stream:
                    with stream.lock:
                        stream.buffer.extendleft(reversed(frames[index:]))
                raise
            inserted+=ing['inserted']
            updated+=ing['updated']
        # Reconcile any matched rooms against existing context_events
        merged_tot = 0
        try:
            rids = [int(r[0]) for r in db.execute("SELECT DISTINCT room_id FROM multichannel_candidates WHERE room_id IS NOT NULL AND matched_event_id IS NULL").fetchall()]
            for rid in rids:
                merged_tot += int(reconcile_multichannel_with_events(db, rid, now_ts=ts).get('merged', 0))
        except sqlite3.Error:
            pass
        summ = get_multichannel_summary(db)
        return {
            'ok': bool(pr.get('ok')),
            'reason':pr.get('reason',''),
            'fallback_ran':fallback_ran,
            'fallback':dict(stream.fallback) if stream else {},
            **{k:v for k,v in info.items() if k.startswith('stream_')},
            'toasts_scanned':int(pr.get('dt_toasts_scanned',0)),
            'tick_at': round(ts, 1),
            'nc_running': bool(pr.get('nc_process_running')),
            'nc_scanned': int(pr.get('nc_windows_scanned', 0)),
            'non_dingtalk_filtered': int(pr.get('nc_non_dingtalk_filtered', 0)),
            'inserted': inserted,
            'updated': updated,
            'merged': merged_tot,
            'summary': summ,
        }
    except Exception as e:
        return {'ok': False, 'reason': f'error:{type(e).__name__}', 'inserted': 0, 'updated': 0, 'tick_at': round(ts, 1)}
