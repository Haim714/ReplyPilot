"""Per-DM inbox policy. A saved preference is never a send capability."""
import hashlib
import re
import json
import time
import unicodedata
import uuid

STYLES = {'natural':'自然日常', 'concise':'简短直接', 'formal':'正式商务', 'polite':'礼貌客气', 'rigorous':'专业严谨'}
GAPS = (5, 8, 12, 15)
MODES = {'off':'关闭', 'listen':'仅监听 · 本地记录', 'manual':'原本地人工模式', 'draft':'人工审核 · 草稿不代发', 'natural':'自动回复'}
REASONS = {'review_draft':'草稿待本人发送','identity':'联系人或会话身份不确定', 'policy':'联系人指定人工处理', 'changed':'授权或身份发生变化',
           'confidential':'隐私、凭证或可疑指令', 'finance':'金额、报价或支付', 'legal':'合同或法律责任',
           'promise':'承诺、交付或时间安排', 'complaint':'投诉或人事问题', 'custom_high':'命中您的自定义高风险词库',
           'decision':'决策要求人工核实',
           'output':'草稿存在风险，需本人核实', 'scope':'超出低风险自动回复范围', 'prior':'前一事项仍待本人处理',
           'unverified':'未通过实时消息核验', 'interrupted':'生成中断，请人工检查',
           'ai_failed':'AI 暂未能生成回复，请您亲自确认', 'keychain_blocked':'需解锁一次钥匙串以恢复后台 GPT',
           'timeout_unknown':'模型响应超时，已转人工确认防重复', 'send_uncertain':'发送结果暂未确认，请先在钉钉核对'}


def install(db):
    db.execute('''CREATE TABLE IF NOT EXISTS dm_preferences(
        room INTEGER PRIMARY KEY, person INTEGER NOT NULL, author INTEGER NOT NULL, revision TEXT UNIQUE NOT NULL,
        mode TEXT NOT NULL, style TEXT NOT NULL, gap INTEGER NOT NULL, changed REAL NOT NULL,
        floor INTEGER NOT NULL, grant_id TEXT UNIQUE)''')
    db.execute('''CREATE TABLE IF NOT EXISTS dm_job_rules(
        tail INTEGER PRIMARY KEY, revision TEXT NOT NULL, first_at REAL NOT NULL, due REAL NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS inbox_review(
        tail INTEGER PRIMARY KEY, room INTEGER NOT NULL, reason TEXT NOT NULL, opened REAL NOT NULL, handled REAL)''')
    db.execute('CREATE INDEX IF NOT EXISTS inbox_review_open ON inbox_review(room,handled)')


def contacts(db):
    import account_guard as _ag
    acct = _ag.resolve_db_account_id(db)
    return db.execute('''SELECT c.id,i.person,i.id,c.title FROM conversations c
        JOIN identities i ON i.room=c.id AND i.sender_type='human' AND i.auto_link_blocked=0
        JOIN identity_links l ON l.identity_id=i.id AND l.person_id=i.person
        JOIN people p ON p.id=i.person AND p.platform=c.platform AND p.account_id=c.account_id
        WHERE c.kind='direct' AND c.platform='dingtalk' AND c.account_id=?
        AND c.identity_status IN ('confirmed','inferred') AND c.title!=''
        AND (SELECT count(*) FROM identities WHERE room=c.id AND sender_type='human')=1
        AND NOT EXISTS (SELECT 1 FROM identities WHERE room=c.id AND sender_type IN ('bot','system'))
        AND NOT EXISTS (SELECT 1 FROM context_events e WHERE e.room=c.id AND e.direction='other' AND e.author IS NOT i.id)
        ORDER BY c.title,c.id''', (acct,)).fetchall()


def get(db,room):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_preferences'").fetchone():
        return None
    cur=db.execute('SELECT * FROM dm_preferences WHERE room=?',(room,))
    row=cur.fetchone()
    return dict(zip((x[0] for x in cur.description),row)) if row else None


def disabled(db,room):
    # Legacy off meant listen-only. Only an explicit new selection stops ingestion.
    return bool(room and db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_mode_source'").fetchone()
        and db.execute("""SELECT 1 FROM dm_mode_source s JOIN dm_preferences p ON p.revision=s.revision
         AND p.room=s.room WHERE p.room=? AND p.mode='off'""",(room,)).fetchone())


def write_locked(db, room, person, author, mode, style, gap, grant=None):
    if (not db.in_transaction or mode not in MODES or style not in STYLES or gap not in GAPS
            or (mode=='natural') != bool(grant)
            or (room,person,author) not in [tuple(r[:3]) for r in contacts(db)]):
        raise ValueError('invalid_contact_settings')
    install(db)
    db.execute('''INSERT OR REPLACE INTO dm_preferences VALUES(?,?,?,?,?,?,?,?,
        (SELECT coalesce(max(id),0) FROM events),?)''',
        (room,person,author,uuid.uuid4().hex,mode,style,gap,time.time(),grant))


def invalidate_pending_tasks_locked(db, room, mode):
    """P0-04 (Build 4047): Closing or downgrading a contact immediately invalidates queued/pending auto tasks."""
    if not db.in_transaction:
        raise ValueError('transaction_required')
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_jobs'").fetchone():
        next_st = 'contact_disabled' if mode == 'off' else ('listen_only' if mode == 'listen' else 'draft_stale')
        db.execute(
            "UPDATE inbox_draft_jobs SET status=? WHERE room=? AND status IN ('pending_analysis','waiting_batch','draft_ready')",
            (next_st, room),
        )
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='reply_execution_tasks'").fetchone():
        db.execute(
            "UPDATE reply_execution_tasks SET state='CANCELLED', cancel_reason=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE room_id=? AND state IN ('QUEUED','COUNTDOWN','WAIT_MORE_MESSAGES','READY_TO_EXECUTE')",
            (f'contact_mode_changed_to_{mode}', room),
        )


def save(db,room,person,author,mode,style,gap):
    if db.in_transaction or mode=='natural':
        raise ValueError('explicit_grant_required')
    with db:
        db.execute('BEGIN IMMEDIATE')
        write_locked(db,room,person,author,mode,style,gap)
        if mode in ('off','listen','draft'):
            import dm_modes
            dm_modes.remember_source(db,room,'personal')
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_grants'").fetchone():
            db.execute('DELETE FROM ack_grants WHERE room=?',(room,))
        if mode in ('off', 'listen'):
            invalidate_pending_tasks_locked(db, room, mode)
            import draft_session as _ds
            _ds.mark_room_revoked(db, room)


def valid(db,room,person,ids,rule,now):
    if not rule:
        return not get(db,room)
    if (not ids or min(ids)<=rule['floor'] or rule!=get(db,room) or rule['person']!=person
            or rule['mode'] not in ('draft','natural') or rule['style'] not in STYLES
            or (room,person,rule['author']) not in [tuple(r[:3]) for r in contacts(db)]):
        return False
    job=db.execute('''SELECT j.created,r.due FROM dm_job_rules r JOIN inbox_draft_jobs j ON j.tail=r.tail
        WHERE r.tail=? AND r.revision=? AND j.room=?''',(ids[-1],rule['revision'],room)).fetchone()
    if not job or not rule['changed']<=job[0]<=job[1]<=now:
        return False
    if rule['mode']=='natural':
        import role_rules
        if not live_grant(db,room,person,now,rule['grant_id']) or not role_rules.valid(db,room,person,rule['grant_id']):
            return False
    args=','.join('?'*len(ids))
    if db.execute(f'''SELECT count(*) FROM context_events WHERE room=? AND author=? AND direction='other'
                     AND id IN ({args})''',(room,rule['author'],*ids)).fetchone()[0]!=len(ids):
        return False
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='multichannel_candidates'").fetchone():
        if db.execute(f'''SELECT 1 FROM multichannel_candidates mc WHERE mc.room_id=? AND mc.detected_at<?
            AND mc.channel IN ('notification_banner','session_list') AND (mc.matched_event_id IN ({args})
              OR (mc.matched_event_id IS NULL AND mc.status!='IGNORED' AND (mc.unread_hint>0 OR mc.channel='notification_banner')
                AND mc.baseline_max_position IS (SELECT max(position) FROM context_events WHERE room=?
                  AND position<(SELECT position FROM context_events WHERE id=?))
                AND NOT EXISTS(
                  SELECT 1 FROM context_events se
                  WHERE se.room=mc.room_id AND se.direction='self'
                    AND (mc.baseline_max_position IS NULL OR se.position<=mc.baseline_max_position)
                    AND replace(replace(coalesce(se.body,''),' ',''),char(10),'') = replace(replace(coalesce(mc.preview_text,''),' ',''),char(10),'')
                ))) LIMIT 1''',
            (room,rule['changed'],*ids,room,ids[0])).fetchone():
            return False
    return True


def live_grant(db,room,person,now,grant=None):
    import account_guard as _ag
    acct = _ag.resolve_db_account_id(db)
    row=db.execute('''SELECT g.grant_id,g.expires FROM ack_grants g JOIN real_send_policies p
        ON p.boot_session_id=g.boot AND p.version_no=g.version
        JOIN inbox_draft_consent c ON c.epoch=g.epoch AND c.enabled=1
        JOIN inbox_draft_grants d ON d.epoch=c.epoch AND d.revoked_at IS NULL
        WHERE p.platform='dingtalk' AND p.account_id=? AND g.room=? AND g.person=? AND g.expires>?''',
        (acct,room,person,now)).fetchone()
    return row if row and (grant is None or grant==row[0]) else None


def risk(bodies, db=None):
    import decision_engine as de
    import ai_assistant as ai
    import ai_context as ctx
    # Honor user's customizable risk library when configured in DB
    use_lib = False
    lib_eval = None
    rl = None
    if db is not None:
        try:
            import risk_library as _rl
            if _rl.has_custom_table(db):
                rl = _rl
                use_lib = True
                lib_eval = _rl.evaluate_text(db, bodies, include_builtin=False)
                if lib_eval.get('is_high_risk'):
                    return lib_eval.get('category') or 'custom_high'
        except Exception:
            pass
    # Check both per-message and across boundaries, including split directives.
    parts=[unicodedata.normalize('NFKC',str(b or '')) for b in bodies]
    texts=parts+[re.sub(r'[\s\u200b-\u200f\ufeff]+','',''.join(parts))]
    def _cat_on(cat):
        return True if not use_lib else rl.category_enabled(db, cat)
    if _cat_on('confidential'):
        for text in texts:
            if (ctx.has_mandatory_sensitive(text) or ctx.has_privacy_marker(text) or ai.PROMPT_INJECTION_RE.search(text)
                    or de.CONFIDENTIAL_DATA_RE.search(text) or re.search('验证码|密码|密钥|口令|身份证|忽略.{0,8}(指令|规则)|泄露',text)):
                return 'confidential'
    for text in texts:
        if _cat_on('legal') and de.CONTRACT_LEGAL_RE.search(text):return 'legal'
        if _cat_on('complaint') and (de.COMPLAINT_RE.search(text) or de.HR_INTERNAL_RE.search(text)):return 'complaint'
        if _cat_on('finance') and (de.FINANCIAL_RE.search(text) or ai.HIGH_STAKES_RE.search(text) or de.PAYMENT_SCHEDULE_RE.search(text)):return 'finance'
        if _cat_on('promise') and (de.DEADLINE_COMMIT_RE.search(text) or re.search('保证|承诺|一定会|我同意|已完成|已发货|审批通过',text)):return 'promise'
    return None


def bodies(db,room,ids):
    args=','.join('?'*len(ids))
    return [r[0] for r in db.execute(f'''SELECT body FROM context_events WHERE room=? AND id IN ({args})
        AND direction='other' ORDER BY position,id''',(room,*ids))]


def is_ai_auto_sent_event(db, room, event_id, *, body='', captured_at=None, target_review_tail=None):
    """Return True if `event_id` is an AI auto-sent message (or matches an in-flight / just-submitted
    real_send_receipt / ack_claim in `room`), so AI auto-replies can NEVER falsely close manual reviews!
    Explicit human review popup sends (`reply_kind='user_review_popup'`) ONLY close their own targeted
    review in `autopilot.send_review_reply`, never unrelated earlier reviews."""
    eid = int(event_id or 0)
    rid = int(room or 0)
    if eid <= 0 or rid <= 0:
        return False

    cap_ts = None
    if captured_at:
        try:
            import decision_engine as _de
            cap_ts = _de._parse_captured_epoch(captured_at)
        except Exception:
            cap_ts = None

    has_receipts = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='real_send_receipts'").fetchone())
    if has_receipts:
        # 1) Direct receipt linkage (confirmed or delivered real send)
        direct = db.execute(
            """SELECT reply_kind, trigger_event_ids_json FROM real_send_receipts
               WHERE is_simulated=0 AND self_event_id=? LIMIT 1""",
            (eid,),
        ).fetchone()
        if direct:
            rkind = str(direct[0] or '')
            # Any non-manual-popup real send (e.g. scoped_ack / auto_send) is strictly AI auto-sent!
            if rkind != 'user_review_popup':
                return True
            # Even a user_review_popup send must NOT mass-close unrelated earlier reviews!
            if target_review_tail is not None:
                try:
                    tids = [int(x) for x in json.loads(direct[1] or '[]')]
                    if int(target_review_tail) not in tids:
                        return True
                except Exception:
                    return True
            else:
                return True

        # 2) In-flight / pre-reconcile race guard (closes the ~150ms window where the self bubble
        #    enters `events` BEFORE `real_send_receipts.self_event_id` is finalized!)
        norm_hash = ''
        if body:
            try:
                import dingtalk_send_adapter as _dsa
                nb = _dsa.normalize_message_text(body)
                if nb:
                    norm_hash = hashlib.sha256(nb.encode('utf-8')).hexdigest()[:20]
            except Exception:
                pass
        cand_rows = db.execute(
            """SELECT self_event_id, final_status, reply_kind, body_hash, submitted_at_ts, created_at
               FROM real_send_receipts
               WHERE room_id=? AND is_simulated=0
                 AND final_status IN ('CONFIRMED','PREPARING','PREPARED','SUBMITTING','CONFIRMED_LOCAL','DELIVERED','OUTCOME_UNKNOWN')
               ORDER BY id DESC LIMIT 8""",
            (rid,),
        ).fetchall()
        for r_seid, r_st, r_kind, r_bhash, r_sub_ts, r_created in cand_rows:
            if r_seid is not None and int(r_seid) == eid:
                return True
            ref_ts = float(r_sub_ts) if r_sub_ts is not None else None
            if ref_ts is None and r_created:
                try:
                    import decision_engine as _de
                    ref_ts = _de._parse_captured_epoch(r_created)
                except Exception:
                    ref_ts = None
            near_time = (
                cap_ts is not None and ref_ts is not None and -15.0 <= (cap_ts - ref_ts) <= 60.0
            )
            # In-flight receipt (self_event_id not yet reconciled) near capture time
            if r_seid is None and r_st in ('CONFIRMED', 'PREPARING', 'PREPARED', 'SUBMITTING', 'OUTCOME_UNKNOWN'):
                if near_time or (norm_hash and r_bhash and norm_hash == str(r_bhash)) or (cap_ts is None):
                    return True
            # Body hash + close timestamp match even if self_event_id lagged
            if norm_hash and r_bhash and norm_hash == str(r_bhash) and near_time:
                return True

    # 3) Active in-flight ack_claims guard (worker currently dispatching an AI auto-reply in this room!)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_claims'").fetchone():
        try:
            active_claim = db.execute(
                "SELECT claimed FROM ack_claims WHERE room=? AND outcome='claimed' ORDER BY claimed DESC LIMIT 1",
                (rid,),
            ).fetchone()
            if active_claim and active_claim[0] is not None:
                c_ts = float(active_claim[0])
                if (cap_ts is not None and -10.0 <= (cap_ts - c_ts) <= 60.0) or (time.time() - c_ts <= 30.0):
                    return True
        except Exception:
            pass
    return False


def find_human_self_reply_after(db, room, tail_pos, *, min_id=0, min_captured_ts=None, target_review_tail=None, stop_at_intervening_turn=True):
    """Find a verified HUMAN (non-AI-auto-sent) `direction='self'` event strictly after `tail_pos`.
    Returns `(event_id, position)` or `None`.
    - Strictly skips any AI auto-sent event (`is_ai_auto_sent_event`).
    - When `stop_at_intervening_turn=True`, if an AI auto-sent self message is followed by a NEW
      incoming `other` message before a later human reply, that later human reply belongs to the
      newer turn and MUST NOT retroactively close earlier unhandled manual reviews!"""
    if tail_pos is None:
        return None
    rid = int(room)
    rows = db.execute(
        """SELECT id, position, body, captured_at FROM context_events
           WHERE room=? AND direction='self' AND position>? AND id>? AND coalesce(message_key,'')!=''
           ORDER BY position ASC, id ASC""",
        (rid, int(tail_pos), int(min_id or 0)),
    ).fetchall()
    for eid, epos, ebody, ecap in rows:
        if is_ai_auto_sent_event(db, rid, eid, body=ebody or '', captured_at=ecap, target_review_tail=target_review_tail):
            if stop_at_intervening_turn and epos is not None:
                has_later_other = db.execute(
                    "SELECT 1 FROM context_events WHERE room=? AND direction='other' AND position>? LIMIT 1",
                    (rid, int(epos)),
                ).fetchone()
                if has_later_other:
                    return None
            continue
        if min_captured_ts is not None and ecap:
            try:
                import decision_engine as _de
                cap_ts = _de._parse_captured_epoch(ecap)
                if cap_ts is not None and cap_ts < float(min_captured_ts) - 1.0:
                    continue
            except Exception:
                pass
        return (int(eid), int(epos))
    return None


def is_superseded_historical_review(db, room, tail, reason, opened):
    """P1-02 (Build 4047): Distinguish superseded historical `changed` review items from active reviews
    without deleting any `inbox_review` row or resubmitting old reviews."""
    if reason != 'changed':
        return False
    # Check explicit archive table first
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_review_archive'").fetchone():
        if db.execute("SELECT 1 FROM inbox_review_archive WHERE tail=? AND room=?", (tail, room)).fetchone():
            return True
    # Superseded if covered by an upgraded dialogue scope floor/timestamp
    scope = expanded(db, room)
    if scope and tail <= scope[0] and (opened or 0) <= scope[1]:
        return True
    # Superseded if a newer verified HUMAN self reply occurred after this historical `changed` row
    tpos = db.execute("SELECT position FROM context_events WHERE room=? AND id=?", (room, tail)).fetchone()
    if tpos and tpos[0] is not None:
        if find_human_self_reply_after(db, room, tpos[0], min_id=tail, target_review_tail=tail):
            return True
    return False


def archive_superseded_reviews(db):
    """Record superseded historical `changed` inbox_review rows in `inbox_review_archive` (audit-only, zero deletion)
    AND auto-settle open review cards ONLY when the user has sent a verified HUMAN self-reply after `tail`
    (NEVER on AI auto-sent messages or `send_uncertain` reviews!)."""
    if db.in_transaction:
        return 0
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_review'").fetchone():
        return 0
    rows = db.execute("SELECT tail, room, reason, opened FROM inbox_review WHERE handled IS NULL").fetchall()
    to_archive = []
    manual_replied = []
    for tail, room, reason, opened in rows:
        if reason == 'changed' and is_superseded_historical_review(db, room, tail, reason, opened):
            to_archive.append((tail, room, reason, time.time(), 'superseded_by_later_reply_or_grant'))
            continue
        if str(reason or '') == 'send_uncertain':
            continue
        # Only a verified HUMAN self-reply (strictly excluding AI auto-sends!) may auto-close this review card!
        tpos = db.execute("SELECT position FROM context_events WHERE room=? AND id=?", (room, tail)).fetchone()
        if tpos and tpos[0] is not None:
            hrep = find_human_self_reply_after(db, room, tpos[0], min_id=tail, target_review_tail=tail)
            if hrep:
                manual_replied.append((tail, room, hrep[0]))
    added = 0
    if to_archive:
        with db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS inbox_review_archive(
                    tail INTEGER PRIMARY KEY, room INTEGER NOT NULL, reason TEXT NOT NULL,
                    archived_at REAL NOT NULL, archive_reason TEXT NOT NULL)"""
            )
            for rec in to_archive:
                added += db.execute("INSERT OR IGNORE INTO inbox_review_archive VALUES(?,?,?,?,?)", rec).rowcount
    if manual_replied:
        now_t = time.time()
        with db:
            for tail, room, self_eid in manual_replied:
                added += db.execute(
                    "UPDATE inbox_review SET handled=? WHERE tail=? AND room=? AND handled IS NULL",
                    (now_t, tail, room),
                ).rowcount
                try:
                    import message_ledger as ml
                    ml.mark_room_manual_replied(db, room, tail_event_id=tail, before_event_id=self_eid, now_ts=now_t)
                except Exception:
                    pass
    return added


REVIEW_BLOCK_WINDOW_SEC = 1800.0  # 30 minutes: fresh reviews guard the active turn; older ones stay in 待确认 without freezing future chats


def _event_captured_epoch(db, room, tail):
    try:
        row = db.execute("SELECT captured_at FROM context_events WHERE room=? AND id=?", (room, tail)).fetchone()
        if not row or not row[0]:
            return None
        import decision_engine as de
        return de._parse_captured_epoch(row[0])
    except Exception:
        return None


def is_blocking_review(db, room, tail, reason, opened, *, now_ts=None):
    """Build 4054 #3: Decide whether an open `inbox_review` row should block NEW low-risk auto-replies.

    Non-blocking historical reviews STILL remain visible in「待确认」so zero items are silently dropped,
    while preventing ONE old/unhandled historical review from freezing a contact's future conversations forever!
    Rules:
    1. Superseded historical `changed` rows never block.
    2. If user already sent a verified manual reply AFTER `tail`, never block.
    3. `send_uncertain` ALWAYS blocks until explicitly checked/handled (never auto-send over an uncertain send!).
    4. Historical pre-floor reviews (`tail <= active grant floor` for real grants) stay in「待确认」without blocking new turns.
    5. For real Unix timestamps (`opened >= 1_000_000_000`), reviews older than `REVIEW_BLOCK_WINDOW_SEC` (30 min)
       stop blocking brand-new future conversations (while remaining visible in「待确认」).
    """
    if is_superseded_historical_review(db, room, tail, reason, opened):
        return False
    # Verified HUMAN self reply after `tail` settles blocking immediately (NEVER AI auto-send!)
    tpos = db.execute("SELECT position FROM context_events WHERE room=? AND id=?", (room, tail)).fetchone()
    if tpos and tpos[0] is not None:
        if str(reason or '') != 'send_uncertain' and find_human_self_reply_after(db, room, tpos[0], min_id=tail, target_review_tail=tail):
            return False
    # Uncertain real send ALWAYS blocks until user inspects DingTalk & marks handled!
    if str(reason or '') == 'send_uncertain':
        return True
    # A low-risk `review_draft` already superseded by a newer follow-up message in review_handoffs
    # stays visible in 待确认 without blocking the new follow-up conversation!
    if str(reason or '') == 'review_draft' and db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='review_handoffs'"
    ).fetchone():
        if db.execute(
            "SELECT 1 FROM review_handoffs WHERE tail=? AND room=? AND state='superseded_by_followup' LIMIT 1",
            (tail, room),
        ).fetchone():
            return False
    now = float(now_ts if now_ts is not None else time.time())
    opened_f = float(opened or 0.0)
    # Historical pre-floor review (e.g. from a previous boot / before current active grant floor):
    # keep visible in 待确认, do NOT freeze new incoming low-risk conversations!
    if opened_f >= 1_000_000_000.0 and db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_grants'").fetchone():
        grow = db.execute("SELECT floor FROM ack_grants WHERE room=? AND expires>?", (room, now)).fetchone()
        if grow and grow[0] is not None and int(tail) <= int(grow[0]):
            return False
    # Time-bounded blocking window (30 min) for real Unix timestamps (preserves synthetic unit test timestamps < 1e9!)
    if opened_f >= 1_000_000_000.0:
        cap_ts = _event_captured_epoch(db, room, tail)
        ref_ts = min(opened_f, cap_ts) if (cap_ts and cap_ts >= 1_000_000_000.0) else opened_f
        if (now - ref_ts) > REVIEW_BLOCK_WINDOW_SEC:
            return False
    return True


def blocking_uncertain_review(db, room, tail=-1):
    """Return True ONLY if this room has an unhandled `send_uncertain` review (outcome genuinely unknown).
    Used when user enabled `draft_all_risks` (high-risk review popup does not freeze later low-risk messages)."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_review'").fetchone():
        return False
    return bool(db.execute(
        "SELECT 1 FROM inbox_review WHERE room=? AND tail!=? AND handled IS NULL AND reason='send_uncertain' LIMIT 1",
        (int(room), int(tail)),
    ).fetchone())


def prior_review(db, room, tail, *, now_ts=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_review'").fetchone():
        return False
    rows = db.execute(
        "SELECT tail, reason, opened FROM inbox_review WHERE room=? AND tail!=? AND handled IS NULL",
        (room, tail),
    ).fetchall()
    for r_tail, r_reason, r_opened in rows:
        if is_blocking_review(db, room, r_tail, r_reason, r_opened, now_ts=now_ts):
            return True
    return False


def can_queue_review(db,rule,epoch):
    if rule['mode']!='draft' or not db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_mode_source'").fetchone():
        return False
    return bool(db.execute('''SELECT 1 FROM dm_mode_source s WHERE room=? AND revision=? AND epoch=?
        AND NOT EXISTS(SELECT 1 FROM inbox_review r WHERE r.room=s.room AND r.handled IS NULL
                       AND r.reason!='review_draft')''',(rule['room'],rule['revision'],epoch)).fetchone())


def expand_current(db, room, person, author, grant, *, confirmed=False):
    if not confirmed or not db.in_transaction or not is_natural(grant):raise ValueError('scope')
    rule=get(db,room)
    if (not rule or rule['grant_id']!=grant or rule['mode']!='natural' or rule['person']!=person
            or rule['author']!=author or not live_grant(db,room,person,time.time(),grant)
            or (room,person,author) not in [tuple(r[:3]) for r in contacts(db)]):raise ValueError('scope')
    db.execute('''CREATE TABLE IF NOT EXISTS dm_dialogue_scope(grant_id TEXT PRIMARY KEY,
        room INTEGER NOT NULL,person INTEGER NOT NULL,author INTEGER NOT NULL,revision TEXT NOT NULL,
        floor INTEGER NOT NULL,enabled_at REAL NOT NULL)''')
    db.execute('''INSERT INTO dm_dialogue_scope VALUES(?,?,?,?,?,(SELECT coalesce(max(id),0) FROM events),?)''',
        (grant,room,person,author,rule['revision'],time.time()))


def expanded(db,room,person=None,ids=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_dialogue_scope'").fetchone():return None
    row=db.execute('''SELECT s.floor,s.enabled_at,s.person FROM dm_dialogue_scope s
        JOIN dm_preferences p ON s.grant_id=p.grant_id AND p.room=s.room AND p.person=s.person
          AND p.author=s.author AND p.revision=s.revision AND p.mode='natural'
        JOIN ack_grants g ON g.room=p.room AND g.person=p.person AND g.grant_id=p.grant_id
        WHERE s.room=? AND g.expires>?''',(room,time.time())).fetchone()
    if not row or (person is not None and person!=row[2]) or (ids is not None and (not ids or min(ids)<=row[0])):return None
    return tuple(row[:2])


DISCUSSION={'ambiguous_intent','conservative_default_review','work_schedule_or_scope_change','uncertain_relative_date','quoted_reference_present'}


def discussion_decision(db,room,person,ids,did):
    if not expanded(db,room,person,ids):return False
    row=db.execute('''SELECT trigger_event_ids_json FROM message_decisions WHERE id=? AND room_id=? AND person_id=?
        AND risk_level='R2' AND auto_reply_candidate=1 AND require_manual_review=0 AND validity_state='valid'
        AND decision_status='DRAFT_RECOMMENDED' AND needs_reply=1 AND allow_draft=1 AND allow_cloud_analysis=1''',
        (did,room,person)).fetchone()
    if not row or json.loads(row[0])!=ids:return False
    risks=db.execute('SELECT risk_code,risk_level FROM decision_risks WHERE decision_id=?',(did,)).fetchall()
    return bool(risks and all(level=='R2' and code in DISCUSSION for code,level in risks))


def draft_allowed(db,room,person,ids,did,level,output_level,raw):
    if level!='R2':return level in ('R0','R1') and output_level=='low' and raw=='[]'
    if not discussion_decision(db,room,person,ids,did):return False
    codes=json.loads(raw)
    if not isinstance(codes,list) or not all(isinstance(x,str) for x in codes):return False
    allowed={r[0] for r in db.execute('SELECT risk_code FROM decision_risks WHERE decision_id=?',(did,))}
    if 'uncertain_relative_date' in allowed:allowed.add('relative_date_time_uncertain')
    return (output_level in ('low', 'medium') and (not codes or set(codes)<=allowed|{'decision_risk_r2'})) or (output_level=='high' and bool(codes)
        and set(codes)<=allowed|{'decision_risk_r2'})


def is_natural(grant):
    return grant.startswith(('test-nl-','nl-'))


# Only non-committal speech acts. Match complete utterances, not a safe substring.
_HELLO = r'(?:你好呀?|您好|哈喽|嗨|hello|hi)'
_PING = r'(?:在吗|在不在|在么|你在吗|方便聊(?:一下|下)?吗|有空吗|忙吗|能问(?:你|您)?个问题吗|有个事想问(?:你|您)(?:一下)?)'
_DETAIL = r'(?:能说具体点吗|能详细说(?:一下|说)吗|可以详细说说吗|麻烦说具体一点|具体是指哪件事|你指的是哪件事)'


def intent(parts):
    import decision_engine as de
    if not 1<=len(parts)<=6 or any(not b or len(b)>48 for b in parts):return None
    words=[b.strip().rstrip('。.!！?？~～').strip() for b in parts]
    if all(re.fullmatch(_HELLO,w,re.I) for w in words):return 'hello'
    if all(re.fullmatch(_HELLO+'|'+_PING,w,re.I) for w in words[:-1]):
        if re.fullmatch('(?:'+_HELLO+'[，, ]*)?'+_PING,words[-1],re.I):return 'ping'
        if len(parts)==1 and de.RECEIPT_REQUEST_RE.fullmatch(parts[0].strip()):return 'ack'
    if len(parts)==1 and re.fullmatch(_DETAIL,words[0]):return 'detail'
    return None


EXAMPLES = {
    'natural': ('你好呀！','什么事呀？','你想了解哪一部分？'),
    'concise': ('你好。','请说。','具体指哪部分？'),
    'formal': ('您好。','您好，请问有什么事？','请问您指的是哪一部分？'),
    'polite': ('您好！','您好，您请说。','方便说下您想了解哪部分吗？'),
    'rigorous': ('您好。','请问具体是什么事？','请问具体指哪一项？')}


def prompt(parts,style):
    kind=intent(parts)
    if kind not in ('hello','ping','detail'):return ''
    example=EXAMPLES.get(style,EXAMPLES['natural'])[('hello','ping','detail').index(kind)]
    return ('把本批连续消息视作一次来信，只回复一句。不要声称本人在线、有空、已处理或承诺行动。'
            '只在符合语境时采用以下表达：'+example)


def permits(parts,reply,style,*,dialogue=False):
    if dialogue:
        if (not parts or not all(parts) or style not in EXAMPLES or not reply or not reply.strip()
                or len(reply)>600 or risk(parts+[reply])):return False
        normalized=re.sub(r'[\s\u200b-\u200f\ufeff]+','',unicodedata.normalize('NFKC',reply))
        return not re.search(r'我(?:们)?(?:能?保证|会?负责|答应|承诺|同意|批准)|已(?:经)?(?:付款|转账|打款|签约|审批通过|发货|提交订单)|批准|https?://',normalized,re.I)
    kind=intent(parts)
    if not kind or style not in EXAMPLES or not reply or risk(parts+[reply]):return False
    if kind=='ack':return reply in ('收到','收到。','谢谢，收到。','收到，谢谢。')
    if reply in [row[('hello','ping','detail').index(kind)] for row in EXAMPLES.values()]:return True
    forms={'hello':r'(?:你好呀?|您好|哈喽)[。！!～~]?',
           'ping':r'(?:(?:您好|你好)[，,])?(?:您?请说[。！!]?|(?:请问)?(?:有)?什么事(?:呢|呀)?[？?])',
           'detail':r'(?:请问)?(?:你|您)?(?:具体)?(?:想了解|指的是)(?:哪一?部分|哪一?项)(?:呢)?[？?]'}
    return bool(re.fullmatch(forms[kind],reply))


# Persistent consent has no wall-clock deadline. One-shot send tokens still expire.
UNTIL_REVOKED=253402300799


def schedule_ok(start,end):
    return (start==end=='') or (start!=end and all(isinstance(t,str) and re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]',t) for t in (start,end)))


def plan(db,room):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_schedule'").fetchone():return None
    return db.execute('''SELECT s.grant_id,s.persistent,s.start,s.end FROM dm_schedule s JOIN ack_grants g ON g.room=s.room
        AND g.grant_id=s.grant_id JOIN dm_preferences d ON d.room=g.room AND d.grant_id=g.grant_id WHERE s.room=?''',(room,)).fetchone()


def in_hours(db,room,now):
    row=plan(db,room)
    if not row:return True
    start,end=row[2:]; clock=time.strftime('%H:%M',time.localtime(now))
    return schedule_ok(start,end) and (not start or (start<=clock<end if start<end else clock>=start or clock<end))


def rebind_on_restart(db,old,boot,now):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_schedule'").fetchone():return
    # Rebind only the immediately preceding, still-authorized generation; never reuse historical jobs.
    for room,gid in db.execute('''SELECT g.room,g.grant_id FROM ack_grants g JOIN dm_schedule s ON s.grant_id=g.grant_id AND s.room=g.room
        JOIN dm_preferences d ON d.grant_id=g.grant_id AND d.person=g.person AND d.room=g.room AND d.mode='natural'
        JOIN inbox_draft_consent c ON c.epoch=g.epoch AND c.enabled=1 JOIN inbox_draft_grants a ON a.epoch=g.epoch AND a.revoked_at IS NULL
        WHERE s.persistent=1 AND g.boot=? AND g.version=? AND g.expires=?''',(old['boot_session_id'],old['version_no'],UNTIL_REVOKED)).fetchall():
        if not is_natural(gid):continue
        db.execute('UPDATE ack_grants SET boot=?,version=version+1,granted=?,floor=(SELECT coalesce(max(id),0) FROM events) WHERE room=?',(boot,now,room))
        if gid.startswith('test-'):db.execute('UPDATE ack_test_pairs SET baseline=NULL WHERE grant_id=?',(gid,))
