"""Phase 6 P0-06: Unified Message Processing Ledger.

Every incoming message round that enters the assistant pipeline gets a single,
auditable, non-destructive lifecycle record with one of the 10 canonical terminal states.
Zero silent drops: any failure or uncertain outcome is recorded and surfaced cleanly.
"""
import json
import time

TERMINAL_STATES = (
    '已自动回复',
    '已人工回复',
    '无需回复',
    '已合并处理',
    '待人工审核',
    '待补充正文',
    '等待系统恢复',
    '处理失败',
    '发送结果不确定',
    '已取消',
)

STATUS_TO_TERMINAL = {
    'auto_replied': '已自动回复',
    'manual_replied': '已人工回复',
    'no_draft_needed': '无需回复',
    'listen_only': '无需回复',
    'merged_into_next': '已合并处理',
    'superseded_by_new_message': '已合并处理',
    'manual_review': '待人工审核',
    'interrupted_check_manually': '待人工审核',
    'draft_ready': '待人工审核',
    'mock_draft': '待人工审核',
    'waiting_body': '待补充正文',
    'waiting_batch': '待补充正文',
    'pending_analysis': '待补充正文',
    'generating': '待补充正文',
    'turn_busy': '待补充正文',
    'keychain_confirmation_required': '等待系统恢复',
    'awaiting_cloud_consent': '等待系统恢复',
    'draft_failed': '处理失败',
    'analysis_error': '处理失败',
    'send_blocked': '处理失败',
    'turn_invalid': '处理失败',
    'send_uncertain': '发送结果不确定',
    'turn_unconfirmed': '发送结果不确定',
    'send_cancelled': '已取消',
    'turn_duplicate': '已取消',
    'turn_loop': '已取消',
    'turn_limit': '已取消',
    'contact_disabled': '已取消',
    'stale_or_incomplete': '已取消',
    'draft_stale': '已取消',
    'policy_blocked': '已取消',
    'superseded_by_self': '已人工回复',
    'expired_superseded': '已取消',
    'turn_prior_review': '待人工审核',
}

# P0-03: Authoritative terminal-state precedence so recovery/expiry jobs NEVER reopen or
# downgrade an already-confirmed send, stopped send, or uncertain send into `待人工审核`.
_LOCKED_TERMINAL_STATES = frozenset({'已自动回复', '已人工回复', '发送结果不确定'})


def install_ledger(db):
    sql = """CREATE TABLE IF NOT EXISTS message_processing_ledger(
        ledger_id INTEGER PRIMARY KEY AUTOINCREMENT,
        platform TEXT NOT NULL DEFAULT 'dingtalk',
        account_id TEXT NOT NULL DEFAULT 'default',
        room_id INTEGER NOT NULL,
        person_id INTEGER,
        tail_event_id INTEGER NOT NULL UNIQUE,
        trigger_event_ids_json TEXT NOT NULL,
        message_count INTEGER NOT NULL DEFAULT 1,
        source_channel TEXT NOT NULL DEFAULT 'current',
        received_at REAL NOT NULL,
        read_at REAL,
        analyzed_at REAL,
        generated_at REAL,
        decision_id INTEGER,
        draft_id TEXT,
        receipt_id TEXT,
        terminal_state TEXT NOT NULL,
        terminal_reason TEXT NOT NULL DEFAULT '',
        risk_level TEXT NOT NULL DEFAULT '',
        model_name TEXT NOT NULL DEFAULT '',
        cost_cny REAL,
        updated_at REAL NOT NULL
    )"""
    idx1 = "CREATE INDEX IF NOT EXISTS idx_mpl_room_state ON message_processing_ledger(room_id, terminal_state, received_at)"
    idx2 = "CREATE INDEX IF NOT EXISTS idx_mpl_received ON message_processing_ledger(received_at)"
    if db.in_transaction:
        db.execute(sql)
        db.execute(idx1)
        db.execute(idx2)
    else:
        with db:
            db.execute(sql)
            db.execute(idx1)
            db.execute(idx2)


def _normalize_terminal(state_or_status):
    s = str(state_or_status or '').strip()
    if s in TERMINAL_STATES:
        return s
    return STATUS_TO_TERMINAL.get(s, '待人工审核')


def upsert_ledger_entry(
    db,
    *,
    room_id,
    tail_event_id,
    trigger_event_ids=None,
    person_id=None,
    source_channel='current',
    received_at=None,
    read_at=None,
    analyzed_at=None,
    generated_at=None,
    decision_id=None,
    draft_id=None,
    receipt_id=None,
    terminal_state='待人工审核',
    terminal_reason='',
    risk_level='',
    model_name='',
    cost_cny=None,
    platform='dingtalk',
    account_id=None,
    now_ts=None,
):
    import account_switch as _asw
    _lc = _asw.guard_business_lifecycle(
        db,
        op_name='message_ledger.upsert_ledger_entry',
        require_verified=True,
        expected_account_id=account_id,
    )
    eff_account_id = _lc['account_uuid']
    install_ledger(db)
    ts = float(now_ts if now_ts is not None else time.time())
    rec_ts = float(received_at if received_at is not None else ts)
    ids = [int(x) for x in (trigger_event_ids or [tail_event_id]) if int(x) > 0]
    if int(tail_event_id) not in ids:
        ids.append(int(tail_event_id))
    term = _normalize_terminal(terminal_state)
    # P0-03: Never allow a weaker/stale transition to overwrite a locked final outcome
    # (`已自动回复` / `已人工回复` / `发送结果不确定`) unless explicitly escalating to a locked outcome.
    existing = db.execute(
        "SELECT terminal_state, receipt_id FROM message_processing_ledger WHERE tail_event_id=?",
        (int(tail_event_id),),
    ).fetchone()
    if existing and existing[0] in _LOCKED_TERMINAL_STATES:
        cur_term = str(existing[0])
        # Allow `已人工回复` / `已自动回复` / `发送结果不确定` to keep their locked state;
        # never downgrade `已自动回复` or `发送结果不确定` back to `待人工审核` / `已取消` / `处理失败`.
        if cur_term == '已自动回复' and term != '已自动回复':
            return cur_term
        if cur_term == '发送结果不确定' and term not in ('已自动回复', '已人工回复', '发送结果不确定'):
            return cur_term
        if cur_term == '已人工回复' and term not in ('已自动回复', '已人工回复'):
            return cur_term
    params = (
        str(platform or 'dingtalk'),
        eff_account_id,
        int(room_id),
        int(person_id) if person_id is not None else None,
        int(tail_event_id),
        json.dumps(ids),
        len(ids),
        str(source_channel or 'current'),
        rec_ts,
        float(read_at) if read_at is not None else rec_ts,
        float(analyzed_at) if analyzed_at is not None else None,
        float(generated_at) if generated_at is not None else None,
        int(decision_id) if decision_id is not None else None,
        str(draft_id or '') if draft_id else None,
        str(receipt_id or '') if receipt_id else None,
        term,
        str(terminal_reason or '')[:200],
        str(risk_level or '')[:32],
        str(model_name or '')[:64],
        float(cost_cny) if cost_cny is not None else None,
        ts,
    )
    sql = """INSERT INTO message_processing_ledger(
        platform, account_id, room_id, person_id, tail_event_id, trigger_event_ids_json,
        message_count, source_channel, received_at, read_at, analyzed_at, generated_at,
        decision_id, draft_id, receipt_id, terminal_state, terminal_reason,
        risk_level, model_name, cost_cny, updated_at
    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    ON CONFLICT(tail_event_id) DO UPDATE SET
        person_id=coalesce(excluded.person_id, message_processing_ledger.person_id),
        trigger_event_ids_json=excluded.trigger_event_ids_json,
        message_count=excluded.message_count,
        analyzed_at=coalesce(excluded.analyzed_at, message_processing_ledger.analyzed_at),
        generated_at=coalesce(excluded.generated_at, message_processing_ledger.generated_at),
        decision_id=coalesce(excluded.decision_id, message_processing_ledger.decision_id),
        draft_id=coalesce(excluded.draft_id, message_processing_ledger.draft_id),
        receipt_id=coalesce(excluded.receipt_id, message_processing_ledger.receipt_id),
        terminal_state=excluded.terminal_state,
        terminal_reason=CASE WHEN excluded.terminal_reason!='' THEN excluded.terminal_reason ELSE message_processing_ledger.terminal_reason END,
        risk_level=CASE WHEN excluded.risk_level!='' THEN excluded.risk_level ELSE message_processing_ledger.risk_level END,
        model_name=CASE WHEN excluded.model_name!='' THEN excluded.model_name ELSE message_processing_ledger.model_name END,
        cost_cny=coalesce(excluded.cost_cny, message_processing_ledger.cost_cny),
        updated_at=excluded.updated_at"""
    if db.in_transaction:
        db.execute(sql, params)
    else:
        with db:
            db.execute(sql, params)
    return term


def sync_from_inbox_job(db, tail_event_id, status, *, reason='', decision_id=None, draft_id=None, receipt_id=None, now_ts=None):
    """Update the unified ledger directly from an inbox_draft_jobs transition (inside or outside a transaction)."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_jobs'").fetchone():
        return None
    row = db.execute(
        "SELECT room, event_ids, source, created, decision_id, draft_id FROM inbox_draft_jobs WHERE tail=?",
        (int(tail_event_id),),
    ).fetchone()
    if not row:
        return None
    room_id, raw_ids, src, created, dec_id, dr_id = row
    try:
        ids = [int(x) for x in json.loads(raw_ids or '[]') if int(x) > 0]
    except Exception:
        ids = [int(tail_event_id)]
    eff_dec = decision_id if decision_id is not None else dec_id
    eff_draft = draft_id if draft_id is not None else dr_id
    person_id = None
    risk_level = ''
    model_name = ''
    cost_cny = None
    try:
        prow = db.execute(
            """SELECT coalesce(l.person_id, i.person) FROM context_events e
               LEFT JOIN identities i ON i.id=e.author LEFT JOIN identity_links l ON l.identity_id=e.author
               WHERE e.id=?""",
            (int(tail_event_id),),
        ).fetchone()
        if prow and prow[0] is not None:
            person_id = int(prow[0])
    except Exception:
        pass
    if eff_dec and db.execute("SELECT 1 FROM sqlite_master WHERE name='message_decisions'").fetchone():
        drow = db.execute("SELECT risk_level FROM message_decisions WHERE id=?", (int(eff_dec),)).fetchone()
        if drow and drow[0]:
            risk_level = str(drow[0])
    if eff_draft and db.execute("SELECT 1 FROM sqlite_master WHERE name='ai_reply_drafts'").fetchone():
        arow = db.execute("SELECT model_name, cost_cny FROM ai_reply_drafts WHERE id=?", (str(eff_draft),)).fetchone()
        if arow:
            model_name = str(arow[0] or '')
            cost_cny = arow[1]
    ts = float(now_ts if now_ts is not None else time.time())
    return upsert_ledger_entry(
        db,
        room_id=int(room_id),
        tail_event_id=int(tail_event_id),
        trigger_event_ids=ids,
        person_id=person_id,
        source_channel=str(src or 'current'),
        received_at=float(created or ts),
        analyzed_at=ts if eff_dec else None,
        generated_at=ts if eff_draft else None,
        decision_id=eff_dec,
        draft_id=eff_draft,
        receipt_id=receipt_id,
        terminal_state=status,
        terminal_reason=reason or status,
        risk_level=risk_level,
        model_name=model_name,
        cost_cny=cost_cny,
        now_ts=ts,
    )


def record_stopped_send(db, tail, receipt_id, *, repair_review=False):
    """Close an unsubmitted attempt atomically; never reopen or resend it."""
    if not db.in_transaction:
        with db:
            db.execute('BEGIN IMMEDIATE')
            return record_stopped_send(db,tail,receipt_id,repair_review=repair_review)
    rows = db.execute('''SELECT r.room_id,r.final_status,r.anomaly_reason,j.status FROM real_send_receipts r
        JOIN ack_claims a ON a.task=r.task_id AND a.outcome=r.final_status
        JOIN inbox_draft_jobs j ON j.tail=a.tail AND j.room=r.room_id
        WHERE r.receipt_id=? AND a.tail=? AND r.is_simulated=0 AND r.reply_kind='scoped_ack'
        AND r.final_status IN ('CANCELLED','BLOCKED') AND r.submitted_at_ts IS NULL
        AND r.self_event_id IS NULL AND r.needs_manual_check=0
        AND json(j.event_ids)=json(r.trigger_event_ids_json)
        AND json_extract(j.event_ids,'$[#-1]')=j.tail''',(receipt_id,tail)).fetchall()
    if len(rows)!=1:return 0
    room,outcome,reason,job=rows[0]
    if job!='draft_ready' and not (repair_review and job=='manual_review'):return 0
    review=db.execute('SELECT reason,handled FROM inbox_review WHERE tail=? AND room=?',(tail,room)).fetchone()
    if job=='manual_review':
        if not review or tuple(review)!=('review_draft',None):return 0
        if db.execute('SELECT 1 FROM review_handoffs WHERE tail=?',(tail,)).fetchone():return 0
    elif review:return 0
    status,state=('send_cancelled','已取消') if outcome=='CANCELLED' else ('send_blocked','处理失败')
    now=time.time()
    db.execute('SAVEPOINT stopped_receipt')
    try:
        n=db.execute('''UPDATE message_processing_ledger SET terminal_state=?,terminal_reason=?,receipt_id=?,updated_at=?
            WHERE room_id=? AND tail_event_id=? AND terminal_state IN ('待人工审核','待补充正文','已取消','处理失败')
            AND terminal_reason IN ('draft_ready','review_draft','orphaned_job_no_review_card',?)
            AND coalesce(receipt_id,'') IN ('',?)''',
            (state,reason or outcome,receipt_id,now,room,tail,reason or outcome,receipt_id)).rowcount
        if n!=1:
            db.execute('ROLLBACK TO stopped_receipt')
            return 0
        if db.execute('UPDATE inbox_draft_jobs SET status=? WHERE tail=? AND room=? AND status=?',
                      (status,tail,room,job)).rowcount!=1:raise sqlite3.IntegrityError('job_changed')
        if review:
            if db.execute("UPDATE inbox_review SET handled=? WHERE tail=? AND room=? AND reason='review_draft' AND handled IS NULL",
                          (now,tail,room)).rowcount!=1:raise sqlite3.IntegrityError('review_changed')
        return 1
    except Exception:
        db.execute('ROLLBACK TO stopped_receipt')
        raise
    finally:
        db.execute('RELEASE stopped_receipt')


def mark_room_manual_replied(db, room_id, *, tail_event_id=None, before_event_id=None, now_ts=None):
    """When the user replies manually in DingTalk, automatically close open pending/failed/recovery
    ledger entries for this room as `已人工回复` (zero stale backlog!).
    When `tail_event_id` is supplied, updates ONLY that specific review tail (never sweeping unrelated turns!)."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='message_processing_ledger'").fetchone():
        return 0
    ts = float(now_ts if now_ts is not None else time.time())
    open_states = ('待人工审核', '待补充正文', '等待系统恢复', '处理失败')
    marks = ','.join('?' for _ in open_states)
    sql = f"""UPDATE message_processing_ledger
        SET terminal_state='已人工回复', terminal_reason='user_replied_in_dingtalk', updated_at=?
        WHERE room_id=? AND terminal_state IN ({marks})"""
    args = [ts, int(room_id), *open_states]
    if tail_event_id is not None:
        sql += " AND tail_event_id = ?"
        args.append(int(tail_event_id))
    elif before_event_id is not None:
        sql += " AND tail_event_id < ?"
        args.append(int(before_event_id))
    if db.in_transaction:
        return db.execute(sql, tuple(args)).rowcount
    with db:
        return db.execute(sql, tuple(args)).rowcount


def mark_review_handled(
    db,
    room_id,
    tail_event_id,
    *,
    terminal_state='已取消',
    terminal_reason='user_marked_handled',
    receipt_id=None,
    now_ts=None,
):
    """Build 4056 #2: Synchronize `message_processing_ledger` whenever an `inbox_review` row is closed
    (user dismiss/handle, popup confirmed send, verified human self-reply, or expired unsent hold)."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='message_processing_ledger'").fetchone():
        return 0
    ts = float(now_ts if now_ts is not None else time.time())
    norm_state = _normalize_terminal(terminal_state)
    open_states = ('待人工审核', '待补充正文', '等待系统恢复', '处理失败', '发送结果不确定')
    marks = ','.join('?' for _ in open_states)
    sql = f"""UPDATE message_processing_ledger
        SET terminal_state=?, terminal_reason=?, receipt_id=coalesce(?, receipt_id), updated_at=?
        WHERE room_id=? AND tail_event_id=? AND terminal_state IN ({marks})"""
    args = (norm_state, str(terminal_reason or ''), receipt_id, ts, int(room_id), int(tail_event_id), *open_states)
    if db.in_transaction:
        return db.execute(sql, args).rowcount
    with db:
        return db.execute(sql, args).rowcount


def reconcile_review_ledger_consistency(db, *, now_ts=None):
    """Build 4056 #2: Reconcile any drift between `inbox_review` and `message_processing_ledger`
    (non-destructive; never deletes rows; accurately reflects manual-reply vs user-dismiss vs expired)."""
    if db.in_transaction:
        return {'ok': False, 'reason': 'in_transaction', 'fixed_closed': 0, 'fixed_open': 0, 'fixed_jobs_closed': 0}
    if not (
        db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_review'").fetchone()
        and db.execute("SELECT 1 FROM sqlite_master WHERE name='message_processing_ledger'").fetchone()
    ):
        return {'ok': True, 'fixed_closed': 0, 'fixed_open': 0}
    ts = float(now_ts if now_ts is not None else time.time())
    has_handoffs = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='review_handoffs'").fetchone())
    # 0) P0-03: Reconcile authoritative real_send_receipts / ack_claims / turn_unconfirmed first so
    #    confirmed sends, stopped sends, and uncertain outcomes are NEVER misclassified as orphaned reviews.
    fixed_receipt_sync = 0
    has_jobs = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_jobs'").fetchone())
    has_claims = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_claims'").fetchone())
    has_receipts = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='real_send_receipts'").fetchone())
    if has_jobs and has_claims and has_receipts:
        rec_rows = db.execute(
            """SELECT l.tail_event_id, l.room_id, r.receipt_id, r.final_status, r.anomaly_reason, r.submitted_at_ts, j.status
               FROM message_processing_ledger l
               JOIN ack_claims a ON a.tail=l.tail_event_id
               JOIN real_send_receipts r ON r.task_id=a.task AND r.room_id=l.room_id AND r.is_simulated=0
               JOIN inbox_draft_jobs j ON j.tail=l.tail_event_id AND j.room=l.room_id
               WHERE l.terminal_state NOT IN ('已自动回复')"""
        ).fetchall()
        for tail, room, rid_str, fst, freason, sub_ts, jst in rec_rows:
            if fst in ('CONFIRMED_LOCAL', 'DELIVERED') and sub_ts is not None:
                with db:
                    fixed_receipt_sync += db.execute(
                        "UPDATE message_processing_ledger SET terminal_state='已自动回复', terminal_reason=?, receipt_id=?, updated_at=? "
                        "WHERE room_id=? AND tail_event_id=? AND terminal_state!='已自动回复'",
                        (fst, str(rid_str or ''), ts, int(room), int(tail)),
                    ).rowcount
            elif fst in ('OUTCOME_UNKNOWN', 'MANUAL_ACTION_REQUIRED'):
                with db:
                    fixed_receipt_sync += db.execute(
                        "UPDATE message_processing_ledger SET terminal_state='发送结果不确定', terminal_reason=?, receipt_id=?, updated_at=? "
                        "WHERE room_id=? AND tail_event_id=? AND terminal_state NOT IN ('已自动回复','发送结果不确定')",
                        (str(freason or fst), str(rid_str or ''), ts, int(room), int(tail)),
                    ).rowcount
            elif fst in ('CANCELLED', 'BLOCKED') and sub_ts is None and jst == 'draft_ready':
                try:
                    fixed_receipt_sync += record_stopped_send(db, int(tail), str(rid_str or ''))
                except Exception:
                    pass
    if has_jobs and has_claims and has_receipts:
        # 逻辑增量 4073: historical drift repair — a draft job whose scoped-ack send is already
        # CONFIRMED_LOCAL/DELIVERED must not stay `draft_ready` (would keep showing as unsent draft).
        with db:
            fixed_jobs_closed = db.execute(
                """UPDATE inbox_draft_jobs SET status='auto_replied'
                   WHERE status='draft_ready' AND EXISTS (
                     SELECT 1 FROM ack_claims a JOIN real_send_receipts r ON r.task_id=a.task
                     WHERE a.tail=inbox_draft_jobs.tail AND r.room_id=inbox_draft_jobs.room
                       AND r.is_simulated=0 AND r.final_status IN ('CONFIRMED_LOCAL','DELIVERED'))"""
            ).rowcount
    else:
        fixed_jobs_closed = 0
    if has_jobs:
        # Align `turn_unconfirmed` jobs whose ledger fell through to `待人工审核` -> `发送结果不确定`
        tu_rows = db.execute(
            """SELECT l.tail_event_id, l.room_id FROM message_processing_ledger l
               JOIN inbox_draft_jobs j ON j.tail=l.tail_event_id AND j.room=l.room_id
               WHERE j.status='turn_unconfirmed' AND l.terminal_state='待人工审核'"""
        ).fetchall()
        if tu_rows:
            with db:
                for tail, room in tu_rows:
                    fixed_receipt_sync += db.execute(
                        "UPDATE message_processing_ledger SET terminal_state='发送结果不确定', terminal_reason='turn_unconfirmed', updated_at=? "
                        "WHERE room_id=? AND tail_event_id=? AND terminal_state='待人工审核'",
                        (ts, int(room), int(tail)),
                    ).rowcount

    # 1) Reviews already closed (`inbox_review.handled IS NOT NULL`) whose ledger is still stuck in `待人工审核`
    stale_closed = db.execute(
        """SELECT v.tail, v.room, v.reason, v.handled
           FROM inbox_review v
           JOIN message_processing_ledger l ON l.tail_event_id=v.tail AND l.room_id=v.room
           WHERE v.handled IS NOT NULL AND l.terminal_state='待人工审核'"""
    ).fetchall()
    fixed_closed = 0
    if stale_closed:
        with db:
            for tail, room, rev_reason, handled_ts in stale_closed:
                t_state = '已取消'
                t_reason = 'user_marked_handled'
                if str(rev_reason or '') == 'expired_unsent':
                    t_state, t_reason = '已取消', 'expired_unsent'
                elif has_handoffs:
                    hrow = db.execute("SELECT state FROM review_handoffs WHERE tail=? AND room=?", (tail, room)).fetchone()
                    hst = str(hrow[0] or '') if hrow else ''
                    if hst == 'sent_by_user_popup':
                        t_state, t_reason = '已人工回复', 'sent_by_user_popup'
                    elif hst == 'self_reply_seen':
                        t_state, t_reason = '已人工回复', 'user_replied_in_dingtalk'
                fixed_closed += mark_review_handled(
                    db, room, tail, terminal_state=t_state, terminal_reason=t_reason,
                    now_ts=float(handled_ts or ts),
                )
    # 2) P1-01 (逻辑增量 4063) + P0-03 guard: Eliminate unactionable zombie `待人工审核` rows in ledger
    #    that have NO corresponding `inbox_review` row — STRICTLY excluding active fresh `draft_ready` /
    #    `pending_analysis` / `generating` / `waiting_batch` jobs waiting to be dispatched!
    orphaned_open = db.execute(
        """SELECT l.tail_event_id, l.room_id
           FROM message_processing_ledger l
           LEFT JOIN inbox_review v ON v.tail=l.tail_event_id AND v.room=l.room_id
           WHERE l.terminal_state='待人工审核' AND v.tail IS NULL"""
    ).fetchall()
    fixed_orphaned = 0
    if orphaned_open:
        to_close = []
        for tail, room in orphaned_open:
            if has_jobs:
                jrow = db.execute(
                    "SELECT status, created FROM inbox_draft_jobs WHERE tail=? AND room=?",
                    (int(tail), int(room)),
                ).fetchone()
                if jrow:
                    jst, jcrt = str(jrow[0] or ''), float(jrow[1] or 0.0)
                    # NEVER prematurely cancel an active fresh in-pipeline draft waiting for send!
                    if jst in ('pending_analysis', 'waiting_batch', 'generating', 'draft_ready') and (ts - jcrt) <= 240.0:
                        continue
            to_close.append((tail, room))
        if to_close:
            with db:
                for tail, room in to_close:
                    fixed_orphaned += mark_review_handled(
                        db, room, tail, terminal_state='已取消', terminal_reason='orphaned_job_no_review_card',
                        now_ts=ts,
                    )
    return {'ok': True, 'fixed_closed': fixed_closed, 'fixed_orphaned': fixed_orphaned, 'fixed_receipt_sync': fixed_receipt_sync, 'fixed_jobs_closed': fixed_jobs_closed, 'fixed_open': 0}


def query_today_summary(db, *, now_ts=None):
    """P1-05: Plain-Chinese daily dashboard counts, explicitly distinguishing message count vs round count."""
    ts = float(now_ts if now_ts is not None else time.time())
    lt = time.localtime(ts)
    day_start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, lt.tm_wday, lt.tm_yday, lt.tm_isdst))
    out = {
        'day': time.strftime('%Y-%m-%d', lt),
        'received_rounds': 0,
        'received_messages': 0,
        'auto_replied_rounds': 0,
        'manual_replied_rounds': 0,
        'no_reply_needed_rounds': 0,
        'merged_rounds': 0,
        'pending_review_rounds': 0,
        'waiting_recovery_rounds': 0,
        'failed_rounds': 0,
        'send_uncertain_rounds': 0,
        'cancelled_rounds': 0,
        'by_state': {s: 0 for s in TERMINAL_STATES},
    }
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='message_processing_ledger'").fetchone():
        return out
    rows = db.execute(
        "SELECT terminal_state, count(*), coalesce(sum(message_count), 0) "
        "FROM message_processing_ledger WHERE received_at >= ? GROUP BY terminal_state",
        (day_start,),
    ).fetchall()
    for st, rcnt, mcnt in rows:
        rc = int(rcnt or 0)
        mc = int(mcnt or 0)
        out['received_rounds'] += rc
        out['received_messages'] += mc
        if st in out['by_state']:
            out['by_state'][st] = rc
    out['auto_replied_rounds'] = out['by_state']['已自动回复']
    out['manual_replied_rounds'] = out['by_state']['已人工回复']
    out['no_reply_needed_rounds'] = out['by_state']['无需回复']
    out['merged_rounds'] = out['by_state']['已合并处理']
    out['pending_review_rounds'] = out['by_state']['待人工审核']
    out['waiting_recovery_rounds'] = out['by_state']['等待系统恢复']
    out['failed_rounds'] = out['by_state']['处理失败']
    out['send_uncertain_rounds'] = out['by_state']['发送结果不确定']
    out['cancelled_rounds'] = out['by_state']['已取消']
    return out
