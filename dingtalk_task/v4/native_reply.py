"""Native DingTalk live suffixes: local evidence IDs, never title-only matching."""
import sqlite3
import time


def install_ingest_queue(db):
    """P0-04: Strictly additive durable queue linking saved live native messages to GPT analysis jobs.
    Ensures zero silent drops between `events` persistence and `inbox_draft_jobs` creation."""
    sql = """CREATE TABLE IF NOT EXISTS native_ingest_queue(
        event_id INTEGER PRIMARY KEY,
        room_id INTEGER NOT NULL,
        source_kind TEXT NOT NULL DEFAULT 'live_native_new',
        dingtalk_pid INTEGER NOT NULL DEFAULT 0,
        window_number INTEGER NOT NULL DEFAULT 0,
        captured_at_ts REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        reason TEXT NOT NULL DEFAULT '',
        job_tail INTEGER,
        created_at_ts REAL NOT NULL,
        updated_at_ts REAL NOT NULL
    )"""
    idx = "CREATE INDEX IF NOT EXISTS idx_niq_room_status ON native_ingest_queue(room_id, status, event_id)"
    if db.in_transaction:
        db.execute(sql)
        db.execute(idx)
    else:
        with db:
            db.execute(sql)
            db.execute(idx)


def record_live_ingest(db, room_id, event_ids, *, dingtalk_pid=0, window_number=0,
                       source_kind='live_native_new', captured_at_ts=None):
    """Persist genuinely new live native `other` events into `native_ingest_queue` so transient
    window changes, <3 visible overlap, DB busy errors, or worker restarts never drop GPT tasks."""
    ids = sorted({int(x) for x in (event_ids or []) if int(x) > 0})
    if not ids:
        return 0
    install_ingest_queue(db)
    now = float(captured_at_ts if captured_at_ts is not None else time.time())
    inserted = 0
    def _do():
        nonlocal inserted
        for eid in ids:
            inserted += db.execute(
                """INSERT OR IGNORE INTO native_ingest_queue(
                    event_id, room_id, source_kind, dingtalk_pid, window_number,
                    captured_at_ts, status, reason, job_tail, created_at_ts, updated_at_ts
                ) VALUES(?,?,?,?,?,?,'pending','',NULL,?,?)""",
                (eid, int(room_id), str(source_kind or 'live_native_new'),
                 int(dingtalk_pid or 0), int(window_number or 0), now, now, now),
            ).rowcount
    if db.in_transaction:
        _do()
    else:
        with db:
            _do()
    return inserted


def _mark_ingest_rows(db, room_id, event_ids, status, reason='', *, job_tail=None, now_ts=None):
    ids = [int(x) for x in (event_ids or []) if int(x) > 0]
    if not ids or not db.execute("SELECT 1 FROM sqlite_master WHERE name='native_ingest_queue'").fetchone():
        return 0
    ts = float(now_ts if now_ts is not None else time.time())
    ph = ','.join('?' for _ in ids)
    sql = (
        f"UPDATE native_ingest_queue SET status=?, reason=?, job_tail=coalesce(?, job_tail), updated_at_ts=? "
        f"WHERE room_id=? AND event_id IN ({ph}) AND status='pending'"
    )
    args = (str(status), str(reason or '')[:160], int(job_tail) if job_tail is not None else None, ts, int(room_id), *ids)
    if db.in_transaction:
        return db.execute(sql, args).rowcount
    with db:
        return db.execute(sql, args).rowcount


def compensate_missing_live_ingest(db, room_id, tail, now, *, ttl_sec=180.0):
    """P0-01 (Build 4071): Automatic compensation for any fresh live trailing `other` message that
    exists in `events` without a `native_ingest_queue` row (e.g. legacy path or abnormal crash).
    Strictly NEVER replays old history (>ttl_sec), pre-grant messages (<=floor), cold re-anchored
    messages (capture_links.method='native_reanchor'), or already-handled/self-replied turns."""
    if not tail:
        return 0
    trailing_other_ids = []
    for r in reversed(tail):
        if r[2] != 'other':
            break
        trailing_other_ids.append(int(r[0]))
    trailing_other_ids.reverse()
    if not trailing_other_ids:
        return 0

    # Determine room's active authorization floor (never compensate pre-grant historical messages!)
    floor_id = 0
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_preferences'").fetchone():
            r_dm = db.execute("SELECT floor FROM dm_preferences WHERE room=? AND mode IN ('natural','draft')", (int(room_id),)).fetchone()
            if r_dm and r_dm[0] is not None:
                floor_id = max(floor_id, int(r_dm[0]))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_grants'").fetchone():
            r_ag = db.execute("SELECT max(floor) FROM ack_grants WHERE room=? AND expires>?", (int(room_id), float(now))).fetchone()
            if r_ag and r_ag[0] is not None:
                floor_id = max(floor_id, int(r_ag[0]))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='group_auto_rules'").fetchone():
            r_gr = db.execute("SELECT floor FROM group_auto_rules WHERE room=? AND mode IN ('at_auto','all_auto','draft')", (int(room_id),)).fetchone()
            if r_gr and r_gr[0] is not None:
                floor_id = max(floor_id, int(r_gr[0]))
    except sqlite3.Error:
        return 0
    if floor_id <= 0:
        return 0

    import decision_engine as _de_c
    has_q = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='native_ingest_queue'").fetchone())
    has_jobs = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_jobs'").fetchone())
    has_claims = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_claims'").fetchone())
    has_receipts = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='real_send_receipts'").fetchone())
    has_links = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='capture_links'").fetchone())

    to_add = []
    for eid in trailing_other_ids:
        if eid <= floor_id:
            continue
        if has_q and db.execute("SELECT 1 FROM native_ingest_queue WHERE event_id=? LIMIT 1", (eid,)).fetchone():
            continue
        if has_jobs and db.execute(
            "SELECT 1 FROM inbox_draft_jobs WHERE room=? AND (tail=? OR event_ids LIKE ?) LIMIT 1",
            (int(room_id), eid, f'%{eid}%'),
        ).fetchone():
            continue
        if has_claims and db.execute("SELECT 1 FROM ack_claims WHERE tail=? LIMIT 1", (eid,)).fetchone():
            continue
        if has_receipts and db.execute(
            "SELECT 1 FROM real_send_receipts WHERE room_id=? AND is_simulated=0 AND trigger_event_ids_json LIKE ? LIMIT 1",
            (int(room_id), f'%{eid}%'),
        ).fetchone():
            continue
        if has_links and db.execute(
            "SELECT 1 FROM capture_links WHERE event_id=? AND method IN ('native_reanchor','native_initial_register') LIMIT 1",
            (eid,),
        ).fetchone():
            continue
        erow = db.execute(
            "SELECT position, direction, source, captured_at FROM context_events WHERE room=? AND id=?",
            (int(room_id), eid),
        ).fetchone()
        if not erow or erow[0] is None or erow[1] != 'other' or erow[2] not in ('snapshot', 'live'):
            continue
        cap_ep = _de_c._parse_captured_epoch(erow[3])
        if not cap_ep or not (-5.0 <= float(now) - float(cap_ep) <= float(ttl_sec)):
            continue
        if db.execute(
            "SELECT 1 FROM context_events WHERE room=? AND direction='self' AND position>? LIMIT 1",
            (int(room_id), int(erow[0])),
        ).fetchone():
            continue
        to_add.append(eid)

    if not to_add:
        return 0
    return record_live_ingest(
        db, int(room_id), to_add,
        source_kind='live_native_compensated', captured_at_ts=float(now),
    )


def resolve_pending_live_ingest(db, room_id, tail, now, *, ttl_sec=180.0):
    """P0-04 + P0-01 (Build 4071): Recover any still-valid pending live native `other` events sitting at
    the current contiguous tail (including automatic compensation if an abnormal write bypassed the queue).
    NEVER replays old history (> ttl_sec), cold re-anchors, already-handled turns, or superseded messages."""
    try:
        compensate_missing_live_ingest(db, room_id, tail, now, ttl_sec=ttl_sec)
    except sqlite3.Error:
        pass
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='native_ingest_queue'").fetchone():
        return []
    rows = db.execute(
        """SELECT event_id, captured_at_ts, source_kind FROM native_ingest_queue
           WHERE room_id=? AND status='pending' ORDER BY event_id ASC""",
        (int(room_id),),
    ).fetchall()
    if not rows:
        return []
    has_jobs = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_jobs'").fetchone())
    has_claims = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_claims'").fetchone())
    has_receipts = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='real_send_receipts'").fetchone())

    # Contiguous trailing `other` event IDs from the verified live bottom `tail`
    trailing_other_ids = []
    for r in reversed(tail):
        if r[2] != 'other':
            break
        trailing_other_ids.append(int(r[0]))
    trailing_other_ids.reverse()
    trailing_set = set(trailing_other_ids)

    valid_ids = []
    for eid, cap_ts, skind in rows:
        eid = int(eid)
        age = float(now) - float(cap_ts or 0.0)
        if skind not in ('live_native_new', 'live_native_compensated'):
            _mark_ingest_rows(db, room_id, [eid], 'skipped', 'non_live_source', now_ts=now)
            continue
        if age < -5.0 or age > float(ttl_sec):
            _mark_ingest_rows(db, room_id, [eid], 'skipped', 'expired_over_ttl', now_ts=now)
            continue
        if has_jobs and db.execute(
            "SELECT 1 FROM inbox_draft_jobs WHERE room=? AND (tail=? OR event_ids LIKE ?) LIMIT 1",
            (int(room_id), eid, f'%{eid}%'),
        ).fetchone():
            _mark_ingest_rows(db, room_id, [eid], 'done', 'already_in_pipeline', now_ts=now)
            continue
        if has_claims and db.execute("SELECT 1 FROM ack_claims WHERE tail=? LIMIT 1", (eid,)).fetchone():
            _mark_ingest_rows(db, room_id, [eid], 'done', 'already_claimed', now_ts=now)
            continue
        if has_receipts and db.execute(
            "SELECT 1 FROM real_send_receipts WHERE room_id=? AND is_simulated=0 AND trigger_event_ids_json LIKE ? LIMIT 1",
            (int(room_id), f'%{eid}%'),
        ).fetchone():
            _mark_ingest_rows(db, room_id, [eid], 'done', 'already_has_receipt', now_ts=now)
            continue
        epos_row = db.execute("SELECT position, direction FROM context_events WHERE room=? AND id=?", (int(room_id), eid)).fetchone()
        if not epos_row or epos_row[0] is None or epos_row[1] != 'other':
            _mark_ingest_rows(db, room_id, [eid], 'skipped', 'event_missing_or_not_other', now_ts=now)
            continue
        later_self = db.execute(
            "SELECT 1 FROM context_events WHERE room=? AND direction='self' AND position>? LIMIT 1",
            (int(room_id), int(epos_row[0])),
        ).fetchone()
        if later_self:
            _mark_ingest_rows(db, room_id, [eid], 'skipped', 'superseded_by_self_reply', now_ts=now)
            continue
        if eid not in trailing_set:
            # If a newer `other` event arrived after this pending one and is still in the same trailing burst,
            # `eid` would be in `trailing_set`. Otherwise it's no longer at the live tail.
            _mark_ingest_rows(db, room_id, [eid], 'skipped', 'not_at_live_tail', now_ts=now)
            continue
        valid_ids.append(eid)

    if not valid_ids:
        return []
    # Return the contiguous suffix of `trailing_other_ids` starting at the earliest valid pending event
    start_idx = trailing_other_ids.index(min(valid_ids))
    return trailing_other_ids[start_idx:]


def _visible(rows):
    return [(r[1],r[3]) for r in rows if r[1] in ('self','other')]


def _align(db,page,pid):
    import background_sync as bg
    match=bg.native_history_guard(db,page,pid)
    if not match:return None
    rid,n=match
    cinfo=db.execute("select kind, identity_status from conversations where id=?", (rid,)).fetchone()
    kind=cinfo[0] if cinfo else 'direct'
    visible=_visible(page[1])
    min_vis=3 if kind=='group' else 4
    if kind=='direct' and len(visible)==3 and len(set(visible))>=2:
        import personal_rules as _pr
        _r=_pr.get(db,rid)
        if _r and _r.get('mode') in ('natural','draft'):
            min_vis=3
    if n!=len(visible) or n<min_vis:return None
    history=bg._native_visible_history(db,rid,limit=200)
    if len(history)<n or [tuple(r[2:4]) for r in history[-n:]]!=visible:return None
    seq=[tuple(r[2:4]) for r in history]
    if any(seq[i:i+n]==visible for i in range(len(history)-n)):return None
    tail=history[-n:]
    for a,b in zip(tail,tail[1:]):
        if b[1]==a[1]+1:
            continue
        if b[1]<=a[1] or not bg._has_only_nontext_after(db,rid,a[1],upper_pos=b[1]):
            return None
    if kind=='group':
        import group_rules as gr
        grule=gr.get(db,rid)
        if not grule or grule.get('mode') not in ('at_auto','all_auto','draft'):
            return None
        if not cinfo or cinfo[1] not in ('confirmed','inferred'):
            return None
        # Verify every trailing `other` message at the live tail has a verified human group speaker
        trailing_other=[]
        for r in reversed(tail):
            if r[2]!='other':break
            trailing_other.append(r[4])
        for auth_id in set(trailing_other):
            if not auth_id:return None
            who=db.execute(
                """select coalesce(l.person_id, i.person) from identities i
                   left join identity_links l on l.identity_id=i.id
                   where i.room=? and i.id=? and i.sender_type='human' and coalesce(i.auto_link_blocked,0)=0""",
                (rid, auth_id),
            ).fetchone()
            if not who or not who[0]:return None
        return rid,tail
    other={r[4] for r in tail if r[2]=='other'}
    if len(other)!=1:return None
    who=db.execute("select person from identities where room=? and id=? and sender_type='human'",(rid,next(iter(other)))).fetchone()
    if not who or not who[0]:return None
    import dm_modes
    if not dm_modes.verified(db,rid,who[0],next(iter(other))):return None
    return rid,tail


def bind_rows(db,page,pid,*,record=False):
    # Establish a mapping only after a complete, unique, consecutive snapshot match.
    hit=_align(db,page,pid)
    if not hit:return None
    rid,tail=hit
    if record:
        with db:
            db.execute('BEGIN IMMEDIATE')
            if _align(db,page,pid)!=hit:return None
            for eid,pos,side,body,author,key in tail:
                if key:continue
                evidence=db.execute("select 1 from capture_links l join snapshots s on s.id=l.snapshot_id where s.status='saved' and s.room=? and l.event_id=?",(rid,eid)).fetchone()
                if not evidence:raise ValueError('native_snapshot_missing')
                # These keys identify local ledger entries only, not platform IDs.
                db.execute("update events set message_key=? where room=? and id=? and message_key is null",(f'local-ax:{rid}:{eid}',rid,eid))
        hit=_align(db,page,pid)
        if not hit:return None
        rid,tail=hit
    if not all(r[5] for r in tail):return None
    if len(set(r[5] for r in tail))!=len(tail):return None
    it=iter(tail);rows=[]
    for row in page[1]:
        row=list(row)
        if row[1] in ('self','other'):row[0]=next(it)[5]
        rows.append(row)
    return rid,rows,tail


def reread(db,room,meta):
    import background_sync as bg
    title,rows=bg.read(meta,allow_native=True)
    if meta.get('reader_path')!='native_table':return title,rows
    w=bg.window_state()
    if not meta.get('native_bottom') or not w.get('window_bound') or w.get('chat_window_count')!=1:raise ValueError('native_window_changed')
    hit=bind_rows(db,(title,rows),w.get('dingtalk_pid'))
    if not hit or hit[0]!=room:raise ValueError('native_tail_changed')
    return title,hit[1]


def candidate_ids(previous,now,rid,pid,win,tail):
    if not previous or previous[:3]!=(rid,pid,win) or not 0<=now-previous[3]<=15:return []
    before=previous[4];ids=tuple(r[0] for r in tail)
    if not before or before[-1] not in ids:return []
    overlap=ids.index(before[-1])+1
    if overlap<3 or before[-overlap:]!=ids[:overlap]:return []
    if any(eid<=before[-1] for eid in ids[overlap:]):return []
    return list(ids[overlap:])


def _retry_anchor(previous,now,rid,pid,win,tail):
    # Keep the original clock. A retry is valid for this exact saved suffix only.
    ids=candidate_ids(previous,now,rid,pid,win,tail)
    if not ids or tail[-1][2]!='other':return None
    marker=tuple((r[0],r[2],r[3],r[4]) for r in tail)
    if len(previous)>5 and previous[5]!=marker:return None
    return (*previous[:5],marker)


def cycle(store,h,page,meta,previous,*,dispatch=True):
    stored=h.get('native_history_status')=='stored'
    retry=bool(previous and len(previous)>5)
    # No retry tickets in the health file or across process restarts.
    if stored and retry:previous=previous[:5]
    base,status=_checked_cycle(store,h,page,meta,previous,dispatch=dispatch)
    if not (stored or retry):return base,status
    h['native_last_queue_check_at']=time.time()
    h['native_last_queue_result']=status
    if base is not None:
        h['native_last_queue_tail']=base[4][-1]
        if status=='queued' and retry:h['native_last_queue_result']='queued_after_recheck'
        return base,status
    if (not previous or status not in ('waiting_bottom','unverified_tail','window_changed','waiting_window','pending_gap')
            or not meta.get('read_only') or not meta.get('native_bottom') or meta.get('reader_path')!='native_table'):
        return None,status
    import background_sync as bg
    w=bg.window_state();pid=w.get('dingtalk_pid');win=w.get('number')
    if (not w.get('ok') or not w.get('window_bound') or w.get('chat_window_count')!=1
            or pid!=h.get('dingtalk_pid') or (pid,win)!=previous[1:3] or bg.scrolling()):return None,status
    hit=_align(store.db,page,pid)
    if not hit:return None,status
    anchor=_retry_anchor(previous,time.time(),hit[0],pid,win,hit[1])
    if not anchor:return None,status
    h['native_last_queue_tail']=hit[1][-1][0]
    return anchor,'recheck_'+status


def _checked_cycle(store,h,page,meta,previous,*,dispatch=True):
    import background_sync as bg, scoped_reply as sr, inbox_pipeline as inbox
    db=store.db; now=time.time();w=bg.window_state();pid=w.get('dingtalk_pid');win=w.get('number')
    if (not meta.get('native_bottom') or not meta.get('read_only') or not w.get('ok') or not win
            or not w.get('window_bound') or w.get('chat_window_count')!=1
            or w.get('window_mode_7') not in (*sr.BG_MODES,'foreground_visible') or pid!=h.get('dingtalk_pid')
            or bg.scrolling()):return None,'waiting_window'
    check={}
    # 逻辑增量 4073: transient AX read failures (non_chat_page / window covered / session_unverified)
    # must be a witnessed waiting state, never an uncaught exception that kills the worker process.
    try:
        again=bg.read(check,allow_native=True)
    except bg.ReaderError:
        return None,'read_retry'
    if again!=page or not check.get('native_bottom') or check.get('reader_path')!='native_table':return None,'window_changed'
    ib=bg.independent_bottom_probe(expected_room_title=page[0])
    if not ib.get('independent_bottom_evidence') or ib.get('room')!=page[0]:return None,'waiting_bottom'
    hit=bind_rows(db,page,pid,record=True)
    if not hit:return None,'waiting_identity'
    rid,rows,tail=hit
    bot=bg.verify_visible_chat_bottom(db,rid,rows,scroll_cursor=check.get('scroll_cursor'),independent_bottom=ib)
    if not bot.get('bottom_evidence_trusted') or not bot.get('matched_by_key') or bot.get('visible_tail_event_id')!=tail[-1][0]:return None,'unverified_tail'
    fresh=bg.window_state()
    if fresh.get('dingtalk_pid')!=pid or fresh.get('number')!=win or not fresh.get('window_bound') or bg.scrolling():return None,'window_changed'
    # A gap can close only through the existing same-room continuity checks.
    if db.execute("select 1 from sync_gaps where room=? and state!='resolved'",(rid,)).fetchone():
        bg.evaluate_gaps(db,page[0],rows,rid,bg.pending_relevant(db,rid),True,[])
    if not inbox.complete(db,rid):return None,'pending_gap'
    import account_guard as _ag
    acct=bg.resolve_real_account_evidence(db,observed_dingtalk_pid=pid,window_readable=True)
    if not acct.get('live_account_verified') or acct.get('account_id')!=_ag.resolve_db_account_id(db):return None,'waiting_account'
    h.update(acct);h.update(bot)
    h.update(active_room_id=rid,session_verified=True,window_bound=True,chat_window_count=1,
             window_number=win,window_state=fresh.get('state'),window_mode_7=fresh.get('window_mode_7'),
             window_input_box=fresh.get('input_box'),
             window_probe_ts=time.time(),_live_account_read_at=time.time(),last_ok_read=time.time())
    _ib_ver=bool(fresh.get('input_box_verified'))
    _ib_emp=bool(fresh.get('input_box_empty'))
    h['input_box_verified']=_ib_ver
    h['input_box_empty']=_ib_emp
    h['input_box_not_empty']=(not _ib_emp) if _ib_ver else False
    for k in ('input_box_len','user_typing','ime_composing','input_state'):
        h[k]=fresh.get(k)
    sr.observe_baseline(db,h,page[0],rows)
    new=candidate_ids(previous,now,rid,pid,win,tail)
    durable_pending=resolve_pending_live_ingest(db,rid,tail,now)
    baseline=(rid,pid,win,now,tuple(r[0] for r in tail))
    queued=False
    queue_source=''
    retry=bool(previous and len(previous)>5 and h.get('native_history_status')=='up_to_date')
    if retry and not _retry_anchor(previous,time.time(),rid,pid,win,tail):
        if not durable_pending:
            return baseline,'retry_expired_or_changed'
        retry=False
    effective_ids=[]
    if new and (h.get('native_history_status')=='stored' or retry):
        effective_ids=list(new)
        queue_source='live_overlap'
    elif durable_pending:
        effective_ids=list(durable_pending)
        queue_source='durable_ingest_queue'
    if effective_ids:
        additions=[(r[0],r[2]) for r in tail if r[0] in effective_ids]
        if bg.NW:bg.NW.record_window_evidence(db,rid,rows,effective_ids)
        queued=inbox.enqueue_current_suffix(db,rid,additions,effective_ids)
        if queued:
            _mark_ingest_rows(db,rid,effective_ids,'enqueued',queue_source,job_tail=effective_ids[-1],now_ts=now)
        else:
            rej_why='self_tail' if tail[-1][2]=='self' else 'queue_rejected'
            _mark_ingest_rows(db,rid,effective_ids,'rejected',rej_why,now_ts=now)
    if dispatch:
        bg.run_decision_background_hook(db,h,force=queued,min_interval_sec=2.0)
        bg.run_background_ops_hook(db,h,store=store,origin_room_title='',force=True)
    if not queued and h.get('native_history_status')=='stored':
        if not previous and not effective_ids:return baseline,'baseline'
        if not effective_ids:return baseline,'no_fresh_overlap'
        return baseline,'self_tail' if tail[-1][2]=='self' else 'queue_rejected'
    if queued and queue_source=='durable_ingest_queue':
        return baseline,'queued_from_durable_ingest'
    return baseline,('queued' if queued else 'watching' if previous else 'baseline')
