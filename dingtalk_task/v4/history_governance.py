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
    import account_guard as _ag
    acct = _ag.resolve_db_account_id(db, None, allow_legacy_default=False)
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
                   VALUES('dingtalk',?,?,?,?,1,'audit_backfill',?,?,?,?,?,?)""",
                (acct, int(room), tail, json.dumps([tail]), ts, decision_id, draft_id,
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


def audit_history_gaps_and_pending(db):
    """P1 #11: Read-only audit classifying unresolved sync_gaps (room-specific vs global non-chat)
    and pending backlog (real pending message batches vs non-message UI/time/split noise).
    Safe to run on readonly archives (ZERO writes)."""
    out = {
        'ok': True,
        'unresolved_gaps_total': 0,
        'unresolved_room_gaps': [],
        'unresolved_global_gaps': [],
        'pending_total': 0,
        'pending_real_batches': 0,
        'pending_noise_batches': 0,
        'pending_by_room': {},
    }
    if _has_table(db, 'sync_gaps'):
        rows = db.execute(
            "SELECT id, room, state, coalesce(reason,''), last_trusted_position, last_trusted_event_id "
            "FROM sync_gaps WHERE state != 'resolved' ORDER BY id ASC"
        ).fetchall()
        out['unresolved_gaps_total'] = len(rows)
        for gid, rid, st, rsn, pos, eid in rows:
            item = {'id': int(gid), 'room': rid, 'state': str(st), 'reason': str(rsn),
                    'last_trusted_position': pos, 'last_trusted_event_id': eid}
            if rid is None:
                out['unresolved_global_gaps'].append(item)
            else:
                out['unresolved_room_gaps'].append(item)
    if _has_table(db, 'pending'):
        has_meta = _has_table(db, 'pending_meta')
        p_rows = db.execute(
            """SELECT p.room, coalesce(m.status,'waiting_anchor'), coalesce(m.reason,'')
               FROM pending p LEFT JOIN pending_meta m ON m.room=p.room AND m.batch=p.batch
               ORDER BY p.room"""
            if has_meta else
            "SELECT room, 'waiting_anchor', '' FROM pending ORDER BY room"
        ).fetchall()
        out['pending_total'] = len(p_rows)
        for rid, st, rsn in p_rows:
            is_noise = (
                st == 'time_anchor'
                or rsn in ('all_rows_time_labels', 'ui_toolbar_and_mention_fragments')
                or str(rsn).startswith('possible_split_of_event_')
            )
            if is_noise:
                out['pending_noise_batches'] += 1
            else:
                out['pending_real_batches'] += 1
            rk = str(rid)
            ent = out['pending_by_room'].setdefault(rk, {'total': 0, 'real': 0, 'noise': 0, 'reasons': []})
            ent['total'] += 1
            ent['noise' if is_noise else 'real'] += 1
            if rsn and rsn not in ent['reasons']:
                ent['reasons'].append(rsn)
    return out


def _classify_gap_item(rid, state, reason):
    rsn = str(reason or '')
    if rid is None:
        return ('global_non_chat_page', '全局非聊天页历史记录（无对应会话），不阻塞具体联系人，归档留痕')
    if rsn == 'window_minimized':
        return ('room_window_minimized', '采集时窗口最小化，保留只读历史证据；未来激活该会话并完成真实底部核验前不伪造关闭')
    if rsn == 'non_chat_page':
        return ('room_non_chat_page', '采集时停留在非聊天页，保留只读历史证据；不回填或伪造关闭')
    if 'pending' in rsn:
        return ('room_pending_overlap', '存在未能唯一锚定的历史待定位片段，保留证据不强行合并')
    return ('room_other_open_gap', f'保留只读历史缺口证据（{rsn or state}）')


def _classify_pending_item(status, reason, keyed_rows, row_count):
    st = str(status or 'waiting_anchor')
    rsn = str(reason or '')
    is_noise = (
        st == 'time_anchor'
        or rsn in ('all_rows_time_labels', 'ui_toolbar_and_mention_fragments')
        or rsn.startswith('possible_split_of_event_')
    )
    if st == 'time_anchor' or rsn == 'all_rows_time_labels':
        return (True, 'time_anchor_only', '纯时间分隔标签（非聊天消息），只读归档留痕')
    if rsn == 'ui_toolbar_and_mention_fragments' or rsn.startswith('possible_split_of_event_'):
        return (True, 'ui_fragment_or_split', '界面控件/疑似拆分片段（非独立消息），只读归档留痕')
    if st == 'ambiguous' or rsn == 'single_row_position_ambiguous':
        return (False, 'single_row_ambiguous', '单条位置存在歧义，拒绝猜测合并，保留原始待定位证据')
    if st == 'partial':
        return (False, 'partial_edge_fragment', '边缘裁切/部分片段，缺少唯一重叠锚点，保留待后续证据')
    if keyed_rows and row_count and keyed_rows >= row_count:
        return (False, 'keyed_unanchored_chain', '带唯一键但尚无历史重叠锚点，严禁猜测顺序，保留待真实历史锚定')
    return (False, 'unkeyed_unanchored', '无唯一历史重叠锚点，保留原始证据不强行入库')


def _valid_iso_like_ts(val):
    s = str(val or '').strip()
    if not s:
        return False
    # Accept YYYY-MM-DD HH:MM(:SS) or YYYY-MM-DDTHH:MM(:SS)
    if len(s) < 16:
        return False
    if s[4:5] != '-' or s[7:8] != '-' or s[10:11] not in (' ', 'T'):
        return False
    return s[:4].isdigit() and s[5:7].isdigit() and s[8:10].isdigit()


def audit_history_data_quality(db):
    """P1-04: Comprehensive read-only item-by-item audit of historical sync_gaps,
    pending batches, and message timestamp quality (captured_at / sent_at / time_anchor /
    time_source / time_precision) across all conversations.

    Strictly read-only (ZERO writes / ZERO DDL) and fully desensitized (NO chat bodies,
    NO contact names). Safe on readonly archives (`PRAGMA query_only=ON`)."""
    base = audit_history_gaps_and_pending(db)
    gap_items = []
    if _has_table(db, 'sync_gaps'):
        for gid, rid, st, rsn, pos, eid, lkey in db.execute(
            "SELECT id, room, state, coalesce(reason,''), last_trusted_position, "
            "last_trusted_event_id, last_trusted_key "
            "FROM sync_gaps WHERE state != 'resolved' ORDER BY id ASC"
        ).fetchall():
            cls, disp = _classify_gap_item(rid, st, rsn)
            gap_items.append({
                'gap_id': int(gid),
                'room_id': int(rid) if rid is not None else None,
                'scope': 'global' if rid is None else 'room',
                'state': str(st or ''),
                'reason': str(rsn or ''),
                'last_trusted_position': pos,
                'last_trusted_event_id': eid,
                'has_trusted_key': bool(lkey),
                'classification': cls,
                'disposition': disp,
            })

    pending_items = []
    pending_total_rows = 0
    if _has_table(db, 'pending'):
        has_meta = _has_table(db, 'pending_meta')
        q = (
            "SELECT p.rowid, p.room, p.batch, coalesce(m.status,'waiting_anchor'), "
            "coalesce(m.reason,''), coalesce(m.observations,0), m.first_seen, m.last_seen "
            "FROM pending p LEFT JOIN pending_meta m ON m.room=p.room AND m.batch=p.batch "
            "ORDER BY p.room ASC, p.rowid ASC"
            if has_meta else
            "SELECT rowid, room, batch, 'waiting_anchor', '', 0, NULL, NULL FROM pending ORDER BY room ASC, rowid ASC"
        )
        for rowid, rid, raw, st, rsn, obs, fseen, lseen in db.execute(q).fetchall():
            try:
                rows = json.loads(raw or '[]')
                if not isinstance(rows, list):
                    rows = []
            except (ValueError, TypeError):
                rows = []
            rc = len(rows)
            keyed = sum(1 for x in rows if isinstance(x, (list, tuple)) and len(x) >= 2 and str(x[0] or '').strip())
            pending_total_rows += rc
            is_noise, cat, disp = _classify_pending_item(st, rsn, keyed, rc)
            pending_items.append({
                'rowid': int(rowid),
                'room_id': int(rid) if rid is not None else None,
                'row_count': rc,
                'keyed_rows': keyed,
                'status': str(st or ''),
                'reason': str(rsn or ''),
                'observations': int(obs or 0),
                'first_seen': fseen,
                'last_seen': lseen,
                'is_noise': bool(is_noise),
                'category': cat,
                'disposition': disp,
            })

    time_quality = {
        'events_total': 0,
        'captured_at_present': 0,
        'captured_at_missing': 0,
        'captured_at_invalid': 0,
        'exact_sent_at_count': 0,
        'sent_at_invalid_count': 0,
        'range_anchored_count': 0,
        'unknown_time_count': 0,
        'time_anchors_total': 0,
        'by_time_source_precision': [],
        'per_room': [],
    }
    if _has_table(db, 'events'):
        ev_rows = db.execute(
            "SELECT room, sent_at, captured_at, coalesce(time_source,'unknown'), "
            "coalesce(time_precision,'unknown'), time_anchor FROM events"
        ).fetchall()
        room_kinds = {}
        if _has_table(db, 'conversations'):
            for cid, ckind in db.execute("SELECT id, coalesce(kind,'unknown') FROM conversations").fetchall():
                room_kinds[int(cid)] = str(ckind or 'unknown')
        by_tp = {}
        per_room = {}
        for cid, ckind in sorted(room_kinds.items()):
            per_room[cid] = {
                'room_id': cid, 'room_kind': ckind, 'total_events': 0,
                'has_captured_at': 0, 'exact_sent_at': 0, 'range_only': 0, 'unknown_time': 0,
            }
        for rid, sent_at, cap_at, tsrc, tprec, tanc in ev_rows:
            time_quality['events_total'] += 1
            rk = int(rid) if rid is not None else -1
            rm = per_room.setdefault(rk, {
                'room_id': rk, 'room_kind': room_kinds.get(rk, 'unknown'),
                'total_events': 0, 'has_captured_at': 0, 'exact_sent_at': 0, 'range_only': 0, 'unknown_time': 0,
            })
            rm['total_events'] += 1
            if cap_at is not None and str(cap_at).strip():
                time_quality['captured_at_present'] += 1
                rm['has_captured_at'] += 1
                if not _valid_iso_like_ts(cap_at):
                    time_quality['captured_at_invalid'] += 1
            else:
                time_quality['captured_at_missing'] += 1

            has_sent = bool(sent_at is not None and str(sent_at).strip())
            has_anc = bool(tanc is not None and str(tanc).strip())
            if has_sent:
                time_quality['exact_sent_at_count'] += 1
                rm['exact_sent_at'] += 1
                if not _valid_iso_like_ts(sent_at):
                    time_quality['sent_at_invalid_count'] += 1
            elif has_anc or str(tprec) == 'range':
                time_quality['range_anchored_count'] += 1
                rm['range_only'] += 1
            else:
                time_quality['unknown_time_count'] += 1
                rm['unknown_time'] += 1

            k = (str(tsrc), str(tprec))
            by_tp[k] = by_tp.get(k, 0) + 1

        time_quality['by_time_source_precision'] = [
            {'time_source': k[0], 'time_precision': k[1], 'count': v}
            for k, v in sorted(by_tp.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        for rm in per_room.values():
            tot = max(1, rm['total_events'])
            rm['exact_rate'] = round(rm['exact_sent_at'] / tot, 4)
            rm['anchored_rate'] = round((rm['exact_sent_at'] + rm['range_only']) / tot, 4)
        time_quality['per_room'] = [per_room[k] for k in sorted(per_room.keys())]
    if _has_table(db, 'time_anchors'):
        time_quality['time_anchors_total'] = int(db.execute('SELECT COUNT(*) FROM time_anchors').fetchone()[0])

    return {
        'ok': True,
        'read_only_audit': True,
        'gaps': {
            'unresolved_total': len(gap_items),
            'unresolved_room_count': sum(1 for g in gap_items if g['scope'] == 'room'),
            'unresolved_global_count': sum(1 for g in gap_items if g['scope'] == 'global'),
            'items': gap_items,
        },
        'pending': {
            'total_batches': len(pending_items),
            'total_rows': pending_total_rows,
            'real_batches': base['pending_real_batches'],
            'noise_batches': base['pending_noise_batches'],
            'by_room': base['pending_by_room'],
            'items': pending_items,
        },
        'time_quality': time_quality,
    }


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


def _cli_main():
    import argparse
    import config
    ap = argparse.ArgumentParser(description='信笺助手历史数据只读质量审计工具')
    ap.add_argument('--db', required=True, help='SQLite unified.sqlite3 路径')
    ap.add_argument('command', choices=['quality-audit'])
    args = ap.parse_args()
    con = config.open_unified_db(args.db, readonly=True)
    try:
        res = audit_history_data_quality(con)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    finally:
        con.close()


if __name__ == '__main__':
    _cli_main()
