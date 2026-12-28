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
    'manual_review': '待人工审核',
    'interrupted_check_manually': '待人工审核',
    'draft_ready': '待人工审核',
    'mock_draft': '待人工审核',
    'waiting_body': '待补充正文',
    'waiting_batch': '待补充正文',
    'pending_analysis': '待补充正文',
    'generating': '待补充正文',
    'keychain_confirmation_required': '等待系统恢复',
    'awaiting_cloud_consent': '等待系统恢复',
    'draft_failed': '处理失败',
    'analysis_error': '处理失败',
    'send_uncertain': '发送结果不确定',
    'contact_disabled': '已取消',
    'stale_or_incomplete': '已取消',
    'draft_stale': '已取消',
    'policy_blocked': '已取消',
    'superseded_by_self': '已人工回复',
    'expired_superseded': '已取消',
    'turn_prior_review': '待人工审核',
}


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
    account_id='default',
    now_ts=None,
):
    install_ledger(db)
    ts = float(now_ts if now_ts is not None else time.time())
    rec_ts = float(received_at if received_at is not None else ts)
    ids = [int(x) for x in (trigger_event_ids or [tail_event_id]) if int(x) > 0]
    if int(tail_event_id) not in ids:
        ids.append(int(tail_event_id))
    term = _normalize_terminal(terminal_state)
    params = (
        str(platform or 'dingtalk'),
        str(account_id or 'default'),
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
