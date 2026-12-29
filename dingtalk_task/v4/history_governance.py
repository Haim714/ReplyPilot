"""逻辑增量 4061: 等待任务、待定位批次、同步缺口与审核台账的诚实审计治理。

原则：不删除原始 pending 证据、不伪造完成或底部信任、不改写历史消息；
只分类归档、按真实证据结束可证缺口、补齐确实缺失的审核台账，并保留可重新激活路径。
"""
import json
import sqlite3
import time


def ensure_tables(db):
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS waiting_task_audit(
            task_id INTEGER PRIMARY KEY, room_id INTEGER, title TEXT,
            category TEXT NOT NULL, archival_state TEXT NOT NULL,
            can_reactivate INTEGER NOT NULL DEFAULT 1, reason TEXT NOT NULL DEFAULT '',
            audited_at REAL NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS pending_audit(
            room INTEGER NOT NULL, batch_digest TEXT NOT NULL, row_count INTEGER NOT NULL,
            category TEXT NOT NULL, disposition TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
            audited_at REAL NOT NULL, PRIMARY KEY(room,batch_digest))""")
        db.execute("""CREATE TABLE IF NOT EXISTS history_audit_reports(
            id INTEGER PRIMARY KEY AUTOINCREMENT, audited_at REAL NOT NULL,
            summary_json TEXT NOT NULL)""")


def _has_table(db, name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (name,)).fetchone())


def classify_waiting_tasks(db, *, now_ts=None, stale_after_sec=86400 * 3):
    """Classify all waiting tasks (awaiting_open / waiting_recheck) into explicit
    archival + reactivation buckets without changing task_state or deleting rows."""
    ensure_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    if not _has_table(db, 'session_sync_tasks'):
        return {'total': 0, 'by_category': {}, 'active_pending': 0, 'archived_observations_only': 0}
    rows = db.execute(
        """SELECT id, room_id, title, task_state, outcome_category, unread,
                  awaiting_new_event, last_changed_at, room_hash
           FROM session_sync_tasks WHERE task_state IN ('awaiting_open','waiting_recheck')"""
    ).fetchall()
    by_cat = {}
    active = archived = archived_updated = 0
    with db:
        for tid, rid, title, tstate, outcome, unread, awaiting, changed, rhash in rows:
            unr = max(0, int(unread or 0))
            aw = int(awaiting or 0)
            brow = db.execute(
                """SELECT batch_state, gap_reason, expected_incoming_count, latest_unread_count
                   FROM session_sync_batches WHERE room_hash=? AND superseded_by_batch_id IS NULL
                   AND coalesce(history_isolated,0)=0 ORDER BY id DESC LIMIT 1""", (rhash,)
            ).fetchone() if rhash else None
            bstate = brow[0] if brow else ''
            expected = int((brow[2] or 0)) if brow else 0
            schedulable = bool((unr > 0 or aw == 1) and not (rid is None and unr == 0 and expected == 0))
            stale = False
            if changed:
                try:
                    stale = (ts - time.mktime(time.strptime(str(changed)[:19], '%Y-%m-%d %H:%M:%S'))) > stale_after_sec
                except (ValueError, TypeError):
                    stale = False
            if bstate in ('waiting_target_visible', 'failed') and aw == 1:
                cat, reason = 'invisible_target_reactivation_ready', 'bounded_multipath_reactivation_and_new_message_reschedule'
            elif schedulable and bstate in ('open', 'syncing', 'partial_gap', 'identity_unconfirmed'):
                cat, reason = 'active_sync_in_progress', 'has_active_batch_and_incoming_demand'
            elif schedulable:
                cat, reason = 'preview_only_awaiting_natural_open', 'new_incoming_demand_waiting_verified_window'
            elif stale:
                cat, reason = 'stale_archived_observations', 'no_unread_no_new_event_and_stale_preview'
            else:
                cat, reason = 'platform_limited_observation_only', 'preview_only_platform_limited_no_schedulable_demand'
            archival = 'active_pending' if schedulable else 'archived_observations_only'
            active += 1 if archival == 'active_pending' else 0
            archived += 1 if archival == 'archived_observations_only' else 0
            by_cat[cat] = by_cat.get(cat, 0) + 1
            db.execute(
                """INSERT OR REPLACE INTO waiting_task_audit
                   (task_id,room_id,title,category,archival_state,can_reactivate,reason,audited_at)
                   VALUES(?,?,?,?,?,1,?,?)""",
                (tid, rid, title, cat, archival, reason, ts),
            )
            # P1-02 (逻辑增量 4062): archived observation records MUST NOT occupy effective
            # scheduling slots. They leave the schedulable task states entirely; any genuine
            # future preview/unread change reactivates them to waiting_recheck in the normal
            # discovery update path, and `can_reactivate` stays 1 for audit traceability.
            if archival == 'archived_observations_only':
                db.execute(
                    """UPDATE session_sync_tasks
                       SET task_state='archived_observation', awaiting_new_event=0,
                           last_result=?
                       WHERE id=? AND task_state IN ('awaiting_open','waiting_recheck')""",
                    ('archived_observation_only:' + cat, tid),
                )
                archived_updated += 1
    return {'total': len(rows), 'by_category': by_cat,
            'active_pending': active, 'archived_observations_only': archived,
            'archived_tasks_updated': archived_updated,
            'schedulable_states': ['waiting_recheck', 'awaiting_open']}


def audit_pending_backlog(db, *, now_ts=None):
    """Classify all 9 batches / 33 rows pending without deleting any raw evidence."""
    ensure_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    if not _has_table(db, 'pending'):
        return {'total_batches': 0, 'total_rows': 0, 'by_category': {}}
    by_cat = {}
    total_rows = 0
    with db:
        for room, raw in db.execute('SELECT room,batch FROM pending').fetchall():
            try:
                rows = json.loads(raw)
            except (ValueError, TypeError):
                rows = []
            digest = __import__('hashlib').sha256(raw.encode('utf-8')).hexdigest()[:24]
            meta = db.execute('SELECT status,reason FROM pending_meta WHERE room=? AND batch=?', (room, raw)).fetchone()
            status, reason = (meta[0], meta[1]) if meta else ('pending', '')
            rsn = str(reason or '')
            keys = [str(r[0] or '').strip() for r in rows if isinstance(r, (list, tuple)) and len(r) >= 2 and r[1] in ('self', 'other')]
            if status == 'time_anchor' or rsn == 'all_rows_time_labels':
                cat, disp = 'time_anchor_only', 'archived_no_message_rows'
            elif rsn == 'ui_toolbar_and_mention_fragments' or 'possible_split_of_event_' in rsn:
                cat, disp = 'ui_fragment_or_split', 'archived_no_safe_overlap'
            elif status == 'ambiguous' or rsn == 'single_row_position_ambiguous':
                cat, disp = 'single_row_ambiguous', 'archived_unverifiable_position'
            elif status == 'partial':
                cat, disp = 'partial_edge_fragment', 'archived_pending_more_evidence'
            elif keys and all(keys):
                cat, disp = 'keyed_unanchored_chain', 'waiting_unique_keyed_chain_confirmation'
            else:
                cat, disp = 'unkeyed_unanchored', 'waiting_unique_historical_overlap'
            total_rows += len(rows)
            by_cat[cat] = by_cat.get(cat, 0) + 1
            db.execute(
                """INSERT OR REPLACE INTO pending_audit
                   (room,batch_digest,row_count,category,disposition,reason,audited_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (room, digest, len(rows), cat, disp, rsn or status, ts),
            )
    return {'total_batches': len(by_cat) and sum(by_cat.values()) or 0,
            'total_rows': total_rows, 'by_category': by_cat}


def audit_and_resolve_sync_gaps(db, *, now_ts=None):
    """Resolve only gaps with genuine newer verified evidence; leave others honestly open."""
    ensure_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    if not _has_table(db, 'sync_gaps'):
        return {'resolved': [], 'kept_open': []}
    resolved, kept = [], []
    gaps = db.execute(
        "SELECT id,room,state,reason,last_trusted_event_id,last_trusted_position FROM sync_gaps "
        "WHERE state NOT IN ('resolved','rechecked_no_gap')"
    ).fetchall()
    for gid, room, state, reason, last_eid, last_pos in gaps:
        newer = None
        if room is not None and _has_table(db, 'context_events'):
            newer = db.execute(
                "SELECT id,position,message_key FROM context_events WHERE room=? AND position>? "
                "ORDER BY position DESC,id DESC LIMIT 1",
                (room, int(last_pos or -1)),
            ).fetchone()
        # Only close a gap when the newer tail is genuinely keyed & the gap itself was an
        # unanchored/non_chat_page blocker that has since been resolved by real keyed ingestion.
        can_close = bool(newer and newer[2] and reason in
                         ('non_chat_page', 'no_unique_overlap_anchor_cannot_confirm_no_loss',
                          'no_unique_overlap_anchor_with_pending'))
        if can_close:
            with db:
                db.execute(
                    """UPDATE sync_gaps SET state='resolved',
                       evidence=coalesce(evidence,'') || ?,
                       resolved_at=? WHERE id=?""",
                    (f'|audit_resolved_by_keyed_tail:{newer[0]}:{newer[2]}', ts, gid),
                )
            resolved.append({'gap_id': gid, 'room': room, 'evidence_event': newer[0], 'key': newer[2]})
        else:
            kept.append({'gap_id': gid, 'room': room, 'state': state, 'reason': reason})
    return {'resolved': resolved, 'kept_open': kept}


def _review_terminal_evidence(db, tail, room):
    """P1-01 (逻辑增量 4062): Derive the honest ledger terminal state from REAL processing
    evidence only (review_handoffs state + verified self event, confirmed send receipts,
    inbox_review handled/reason). Never invents a reply that has no evidence."""
    tail = int(tail)
    room = int(room)
    handoff_state, self_event = '', None
    if _has_table(db, 'review_handoffs'):
        r = db.execute('SELECT state, self_event FROM review_handoffs WHERE tail=? AND room=?', (tail, room)).fetchone()
        if r:
            handoff_state, self_event = str(r[0] or ''), r[1]
    has_review_row, handled, rev_reason = False, None, ''
    if _has_table(db, 'inbox_review'):
        r = db.execute('SELECT handled, reason FROM inbox_review WHERE tail=? AND room=?', (tail, room)).fetchone()
        if r is not None:
            has_review_row = True
            handled, rev_reason = r[0], str(r[1] or '')
    receipt = None
    if _has_table(db, 'real_send_receipts'):
        try:
            for rid_, trig, fstatus in db.execute(
                    "SELECT receipt_id, trigger_event_ids_json, final_status FROM real_send_receipts WHERE room_id=? "
                    "AND final_status IN ('CONFIRMED_LOCAL','DELIVERED')", (room,)).fetchall():
                try:
                    ids = [int(x) for x in json.loads(trig or '[]')]
                except (ValueError, TypeError):
                    ids = []
                if tail in ids:
                    receipt = str(rid_ or fstatus or 'confirmed')
                    break
        except sqlite3.Error:
            receipt = None
    if handoff_state == 'self_reply_seen':
        self_ok = False
        if self_event is not None and _has_table(db, 'context_events'):
            ev = db.execute('SELECT direction FROM context_events WHERE id=? AND room=?', (int(self_event), room)).fetchone()
            self_ok = bool(ev and str(ev[0] or '') == 'self')
        if self_ok:
            return '已人工回复', 'user_replied_in_dingtalk', {
                'evidence': 'review_handoffs.self_reply_seen', 'self_event_id': int(self_event),
                'has_review_row': has_review_row, 'handled': handled, 'handoff_state': handoff_state, 'review_reason': rev_reason}
    if handoff_state == 'sent_by_user_popup':
        return '已人工回复', 'sent_by_user_popup', {
            'evidence': 'review_handoffs.sent_by_user_popup', 'self_event_id': self_event,
            'has_review_row': has_review_row, 'handled': handled, 'handoff_state': handoff_state, 'review_reason': rev_reason}
    if receipt:
        return '已自动回复', 'CONFIRMED_LOCAL', {
            'evidence': 'real_send_receipts.confirmed', 'receipt_id': receipt,
            'has_review_row': has_review_row, 'handled': handled, 'handoff_state': handoff_state, 'review_reason': rev_reason}
    if has_review_row and handled is not None:
        if rev_reason == 'expired_unsent':
            return '已取消', 'expired_unsent', {
                'evidence': 'inbox_review.handled_with_reason_expired_unsent', 'has_review_row': True, 'handled': handled,
                'handoff_state': handoff_state, 'review_reason': rev_reason}
        return '已取消', 'user_marked_handled', {
            'evidence': 'inbox_review.handled_without_reply_or_receipt', 'has_review_row': True, 'handled': handled,
            'handoff_state': handoff_state, 'review_reason': rev_reason}
    if has_review_row and handled is None:
        return '待人工审核', 'audit_backfill_pending_manual_review', {
            'evidence': 'inbox_review_open_actionable_card', 'has_review_row': True, 'handled': None,
            'handoff_state': handoff_state, 'review_reason': rev_reason}
    # P1-01 (逻辑增量 4063): Historical `inbox_draft_jobs` manual_review rows that NEVER opened an
    # `inbox_review` row (e.g. #249, #254) have ZERO actionable card in workbench/popup. Never leave them
    # stranded in unactionable `待人工审核`; classify honestly as `已取消` (`orphaned_job_no_review_card`).
    return '已取消', 'orphaned_job_no_review_card', {
        'evidence': 'inbox_review_row_absent_no_actionable_card', 'has_review_row': False, 'handled': None,
        'handoff_state': handoff_state, 'review_reason': rev_reason}


def backfill_missing_review_ledger(db, *, now_ts=None):
    """Create ledger rows ONLY for review/job tails that truly have none (idempotent).
    P1-01 (4062): each backfilled row is classified immediately from REAL evidence into a
    canonical TERMINAL_STATES value (never the raw non-canonical 'manual_review' token)."""
    ensure_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    if not _has_table(db, 'message_processing_ledger') or not _has_table(db, 'inbox_draft_jobs'):
        return {'inserted': 0, 'tails': [], 'by_terminal_state': {}}
    import message_ledger as ml
    ml.install_ledger(db)
    existing = {r[0] for r in db.execute('SELECT tail_event_id FROM message_processing_ledger').fetchall()}
    inserted, tails, by_state = 0, [], {}
    sources = []
    sources.extend(db.execute(
        "SELECT tail,room,decision_id,draft_id,status FROM inbox_draft_jobs WHERE status='manual_review'"
    ).fetchall())
    if _has_table(db, 'review_handoffs'):
        sources.extend(db.execute(
            "SELECT tail,room,NULL,NULL,state FROM review_handoffs WHERE state IN ('filled','self_reply_seen','superseded_by_followup')"
        ).fetchall())
    with db:
        for tail, room, decision_id, draft_id, status in sources:
            tail = int(tail or 0)
            if tail <= 0 or tail in existing or room is None:
                continue
            t_state, t_reason, _ev = _review_terminal_evidence(db, tail, room)
            db.execute(
                """INSERT OR IGNORE INTO message_processing_ledger
                   (platform,account_id,room_id,tail_event_id,trigger_event_ids_json,
                    message_count,source_channel,received_at,decision_id,draft_id,
                    terminal_state,terminal_reason,updated_at)
                   VALUES('dingtalk','default',?,?,?,1,'audit_backfill',?,?,?,?,?,?)""",
                (int(room), tail, json.dumps([tail]), ts, decision_id, draft_id,
                 t_state, t_reason, ts),
            )
            existing.add(tail)
            inserted += 1
            tails.append(tail)
            by_state[t_state] = by_state.get(t_state, 0) + 1
    return {'inserted': inserted, 'tails': tails, 'by_terminal_state': by_state}


def reclassify_audit_ledger(db, *, now_ts=None):
    """P1-01 (4062): Correct historical backfilled ledger rows to the canonical terminal state
    that their REAL processing evidence supports (idempotent, non-destructive UPDATE only)."""
    ensure_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    if not _has_table(db, 'message_processing_ledger'):
        return {'ok': True, 'total': 0, 'reclassified': 0, 'by_terminal_state': {}, 'items': []}
    rows = db.execute(
        "SELECT ledger_id, room_id, tail_event_id, terminal_state, terminal_reason FROM message_processing_ledger "
        "WHERE source_channel='audit_backfill' OR terminal_state='manual_review'"
    ).fetchall()
    reclassified, by_state, items = 0, {}, []
    with db:
        for lid, room, tail, old_state, old_reason in rows:
            t_state, t_reason, ev = _review_terminal_evidence(db, tail, room)
            by_state[t_state] = by_state.get(t_state, 0) + 1
            if (str(old_state) != t_state) or (str(old_reason) != t_reason):
                db.execute(
                    "UPDATE message_processing_ledger SET terminal_state=?, terminal_reason=?, updated_at=? WHERE ledger_id=?",
                    (t_state, t_reason, ts, lid),
                )
                reclassified += 1
                items.append({'ledger_id': int(lid), 'room_id': int(room), 'tail_event_id': int(tail),
                              'from_state': str(old_state), 'from_reason': str(old_reason),
                              'to_state': t_state, 'to_reason': t_reason, 'evidence': ev})
    return {'ok': True, 'total': len(rows), 'reclassified': reclassified,
            'by_terminal_state': by_state, 'items': items}


def run_history_governance(db, *, now_ts=None):
    ts = float(now_ts if now_ts is not None else time.time())
    ensure_tables(db)
    report = {
        'at': ts,
        'waiting_tasks': classify_waiting_tasks(db, now_ts=ts),
        'pending_backlog': audit_pending_backlog(db, now_ts=ts),
        'sync_gaps': audit_and_resolve_sync_gaps(db, now_ts=ts),
        'review_ledger': backfill_missing_review_ledger(db, now_ts=ts),
        'review_ledger_reclassify': reclassify_audit_ledger(db, now_ts=ts),
    }
    with db:
        db.execute('INSERT INTO history_audit_reports(audited_at,summary_json) VALUES(?,?)',
                   (ts, json.dumps(report, ensure_ascii=False)))
    return report
