"""Handoff to the human in the native DM composer. No submit or clear operation."""
import json
from pathlib import Path
import subprocess
import time

import dm_rename
import inbox_pipeline as inbox
import personal_rules as dm
import reply_policy as policy
import scoped_reply as sr

HELPER=Path(__file__).with_name('review_composer')
LOCAL={
    'finance':'金额和付款信息我先核对一下，确认后再回复你。',
    'legal':'条款我先仔细看一下，暂时还不能确认。',
    'promise':'我先核实一下具体安排，再跟你确认。',
    'complaint':'我看到你的消息了，具体情况我先了解一下。',
    'policy':'收到，我先看一下具体情况。',
    'decision':'我先核实一下，再跟你确认。',
    'output':'我先看一下，稍后再回复你。',
}


def compose_safe_review_draft(db, room, person, reason, risk, parts, style='natural'):
    """P1-03 (Build 4047) + Build 4055: Intent-aware, context-aware, role- & 5-style-aware local risk draft generator.
    - NEVER fabricates work progress or confirms amounts/prices/contracts/payments/deadlines.
    - NEVER uploads confidential credentials to cloud.
    - Checks the last 4 self replies (via normalized signature matching) to avoid repetitive phrasing!
    """
    import reply_style_engine as rse
    text = ' '.join(str(p or '') for p in (parts or []))
    role = rse.resolve_contact_role(db, person, room_id=room) or '普通联系人'
    is_client = role in ('客户', '合作伙伴', '重要联系人')
    is_leader = role in ('领导', '直属上级')
    is_supplier = role == '供应商'
    st = str(style or 'natural').strip().lower()
    is_concise = (st == 'concise')
    is_formal = (st == 'formal')
    is_polite = (st == 'polite')
    is_rigorous = (st == 'rigorous')

    recent_self_list = []
    try:
        rows = db.execute(
            "SELECT body FROM context_events WHERE room=? AND direction='self' AND coalesce(body,'')!='' ORDER BY position DESC, id DESC LIMIT 4",
            (room,),
        ).fetchall()
        recent_self_list = [str(r[0]).strip() for r in rows if r and str(r[0] or '').strip()]
    except Exception:
        pass

    def _pick(variants):
        for v in variants:
            if v and not rse.is_repetitive_reply(v, recent_self_list):
                return v
        for v in variants:
            if v and v not in recent_self_list:
                return v
        return variants[0] if variants else ''

    eff = risk or reason
    if eff == 'finance':
        if any(w in text for w in ('便宜', '报价', '折扣', '优惠', '降价', '单价', '价格', '预算', '砍价')):
            if is_leader:
                return _pick(['收到，价格和成本我先核对一下，确认空间后向您汇报。', '明白，报价明细我先核算一遍，核实清楚后再跟您同步。'])
            if is_client or is_polite:
                return _pick(['您好，价格这边我先内部核对一下，看看还有没有调整空间，确认后尽快回复您。', '您好，报价明细我先复核一遍，确认清楚后第一时间给您答复。', '您好，感谢沟通，具体价格方案我先核实一下再回复您。'])
            if is_formal:
                return _pick(['您好，报价与成本明细我先核对一遍，确认后给您正式回复。', '收到，这边先复核一下报价方案，确认后回复您。'])
            if is_rigorous:
                return _pick(['报价和成本明细需逐项复核，确认后再给您准确答复。', '价格调整需要核对对应配置与核算标准，核实后反馈。'])
            if is_supplier:
                return _pick(['报价我先对照核算一下，确认后再给您回复。', '价格明细我先核对清楚，稍后回复您。'])
            if is_concise:
                return _pick(['价格我先核对一下，确认后回复你。', '我先核对报价，再回复你。', '报价核实后回你。'])
            return _pick(['我先核对一下价格，看看还有没有调整空间，再回复你。', '价格细节我先核实清楚，确认后再答复你。', '报价这块我先对照看一下，核实好回你。'])
        if any(w in text for w in ('发票', '开票', '税点', '对账', '税率')):
            if is_client or is_polite or is_formal:
                return _pick(['您好，开票及对账信息我先核对一下，确认后尽快回复您。', '您好，发票信息我先核实清楚，稍后同步给您。'])
            if is_concise:
                return _pick(['开票信息核实后回你。', '对账明细我核对好发你。'])
            return _pick(['开票和对账信息我先核实一下，确认后再发你。', '发票信息我先核对一下，确认后再回复你。'])
        if is_leader:
            return _pick(['收到，付款明细我先核对一遍，确认后向您汇报。', '明白，款项信息我先核实一下再向您同步。'])
        if is_client or is_polite:
            return _pick(['您好，款项和付款信息我先核对清楚，确认后第一时间回复您。', '您好，金额与支付明细我先核实一下，确认后给您答复。'])
        if is_rigorous:
            return _pick(['涉及款项金额，需先核对账目与审批记录，确认后再回复。', '支付明细和金额我先逐项核实，确认无误后答复。'])
        if is_supplier:
            return _pick(['款项和付款明细我先对照核实，确认后再给您回复。', '金额及结款信息我先核对，确认后回复您。'])
        if is_formal:
            return _pick([LOCAL['finance'], '您好，这笔款项和付款明细我先核对清楚，确认后正式回复您。'])
        if is_concise:
            return _pick(['金额和付款信息我先核对，确认后回你。', '款项核实后答复你。'])
        return _pick([LOCAL['finance'], '这笔款项和付款明细我先核实一下，确认后再答复你。', '金额这边我先确认清楚，稍后回你。'])

    if eff == 'legal':
        if any(w in text for w in ('盖章', '签字', '签署', '签约', '用印')):
            if is_client or is_polite:
                return _pick(['您好，合同条款和签署流程我先仔细核对一遍，确认后尽快回复您。', '您好，协议及签章事宜我先核实一下，确认后回复您。'])
            if is_leader:
                return _pick(['收到，合同文本和签署要点我先核对一遍，确认后向您汇报。', '明白，签约条款与用印流程我先核实，确认后向您反馈。'])
            if is_formal:
                return _pick(['您好，合同文本与签署要点我先逐项核对，确认后回复您。', '收到，协议与用印流程我先核实清楚再回复您。'])
            if is_rigorous:
                return _pick(['合同文本及签署条款需逐条复核，确认后再作回复。', '协议与用印安排需先完整核对条款细节，稍后反馈。'])
            if is_concise:
                return _pick(['合同和签章细节我先核对，确认后回你。', '协议条款核实后回复你。'])
            return _pick(['合同签署和条款我先仔细核对一遍，确认后再回复你。', '协议内容我先逐条核实一下，确认后再答复你。'])
        if is_client or is_polite:
            return _pick(['您好，相关条款我先仔细核对一下，确认后再给您答复。', '您好，协议细节我先核实清楚，稍后回复您。'])
        if is_leader:
            return _pick(['收到，条款细节我先核对一下，确认后向您反馈。', '明白，合同相关内容我先复核一遍，再向您汇报。'])
        if is_formal:
            return _pick(['您好，相关条款我先仔细复核，确认后再给您正式答复。', '收到，合同细节我先核对清楚，确认后回复您。'])
        if is_rigorous:
            return _pick(['相关条款需逐项核对确认，暂不作口头确认，核实后回复。', '条款细节我先完整审查，确认后再给您明确答复。'])
        if is_concise:
            return _pick(['条款我先核对，确认后回你。', '合同细节核实后答复你。'])
        return _pick([LOCAL['legal'], '相关条款我先核实一下细节，确认后再回复你。', '条款内容我先仔细过一遍，确认清楚再回你。'])

    if eff == 'promise':
        if any(w in text for w in ('发货', '交付', '进度', '上线', '完成', '交期')):
            if is_client or is_polite:
                return _pick(['您好，当前安排和交付时间我先核实一下，确认后尽快回复您。', '您好，进度节点我先确认清楚，再给您准确答复。'])
            if is_leader:
                return _pick(['收到，具体进度和时间节点我先核实一下，确认后向您汇报。', '明白，交付排期我先核对清楚，稍后向您同步。'])
            if is_formal:
                return _pick(['您好，具体进度与交付节点我先核实清楚，确认后回复您。', '收到，当前排期我先复核确认，稍后同步给您。'])
            if is_rigorous:
                return _pick(['交付节点需先核对当前实际进度，暂不提前承诺，核实后回复。', '具体排期与完成时间需复核确认，确认后同步。'])
            if is_concise:
                return _pick(['进度和交期我先核实，确认后回你。', '排期核对好回复你。'])
            return _pick(['进度和交付时间我先核实一下，确认后再回复你。', LOCAL['promise'], '具体交期我先核对清楚，确认后同步你。'])
        if any(w in text for w in ('开会', '日程', '几点', '明天', '后天', '周')):
            if is_leader or is_formal:
                return _pick(['收到，我先核对一下日程安排，确认后回复您。', '明白，时间安排我先确认一下，稍后向您反馈。'])
            if is_client or is_polite:
                return _pick(['您好，我先核对一下时间安排，确认后尽快回复您。', '您好，日程这边我先确认清楚，稍后给您答复。'])
            if is_concise:
                return _pick(['时间我先核对一下，确认后回你。', '日程确认好回复你。'])
            return _pick(['时间安排我先核对一下，确认后再回复你。', LOCAL['promise'], '日程我先看下，确认好再跟你说。'])
        return _pick([LOCAL['promise'], '具体安排我先核对一下，确认后再给你答复。', '这件事我先确认清楚，再回复你。'])

    if eff == 'complaint':
        if is_client or is_polite or is_formal:
            return _pick(['您好，您反馈的情况我已经看到，我先核实一下具体经过，尽快给您回复。', '您好，非常重视您反馈的问题，我先了解清楚具体情况后第一时间回复您。'])
        return _pick([LOCAL['complaint'], '你提到的情况我看到了，我先核实一下经过，稍后回复你。', '情况已收到，我先了解清楚具体原因再回复你。'])

    if eff in LOCAL:
        if is_client or is_polite:
            return _pick(['您好，消息我看到了，先核实一下具体情况，稍后回复您。', '您好，收到您的消息，我先确认一下细节再回复您。', LOCAL[eff]])
        if is_leader:
            return _pick(['收到，我先核实一下情况，确认后向您汇报。', '明白，具体情况我先核对清楚，稍后向您反馈。', LOCAL[eff]])
        if is_formal:
            return _pick(['您好，相关情况我先核实清楚，确认后再正式回复您。', LOCAL[eff]])
        if is_rigorous:
            return _pick(['收到，相关细节我先核实确认，稍后给您明确回复。', LOCAL[eff]])
        if is_concise:
            return _pick(['收到，我核实后回你。', '我先看一下，稍后回你。'])
        return _pick([LOCAL[eff], '我先核实一下具体情况，稍后回复你。', '收到，我先确认一下细节再回你。'])
    return _pick([LOCAL.get('output'), '我先核对一下，稍后回复你。'])


def native(action,data):
    if action not in ('probe','fill'):raise ValueError('invalid composer operation')
    try:
        r=subprocess.run([str(HELPER),action],input=json.dumps(data).encode(),capture_output=True,timeout=5)
        return r.stdout.decode().strip() if r.returncode==0 else 'unverified'
    except (OSError,subprocess.TimeoutExpired):return 'unverified'


def notify(state):
    subprocess.Popen([str(HELPER),'notice' if state=='filled' else 'occupied'],stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)


def _visible(db,h,room,person,ids,title):
    import background_sync as bg
    from native_reply import reread
    meta={}; actual,rows=reread(db,room,meta); w=bg.window_state()
    if (actual!=title or bg.STOP.exists() or bg.scrolling() or not w.get('ok') or not w.get('window_bound')
            or w.get('dingtalk_pid')!=h['dingtalk_pid'] or w.get('number')!=h['window_number']
            or w.get('window_mode_7') not in (*sr.BG_MODES,'foreground_visible')
            or w.get('user_typing',True) or w.get('ime_composing',True)):return False
    import account_guard as _ag
    _acct = _ag.resolve_db_account_id(db)
    account=bg.resolve_real_account_evidence(db,observed_self_label=meta.get('self_label'),observed_dingtalk_pid=h['dingtalk_pid'])
    bottom=bg.verify_visible_chat_bottom(db,room,rows,scroll_cursor=meta.get('scroll_cursor'))
    return bool(account.get('live_account_verified') and account.get('account_id')==_acct
                and bottom.get('bottom_evidence_trusted') and bottom.get('matched_by_key')
                and bottom.get('visible_tail_event_id')==ids[-1] and sr._matches_history(db,room,title,rows,ids))


def _candidate(db,h,room,tail):
    j=db.execute('''SELECT j.event_ids,j.created,j.consent_epoch,j.draft_id,j.decision_id,r.reason,
            coalesce(d.revision,'')
        FROM inbox_draft_jobs j JOIN inbox_review r ON r.room=j.room AND r.tail=j.tail
        LEFT JOIN dm_job_rules d ON d.tail=j.tail WHERE j.room=? AND j.tail=? AND j.status='manual_review'
        AND r.handled IS NULL AND j.source='current' ''',(room,tail)).fetchone()
    if not j:return None
    raw,created,epoch,draft,did,reason,revision=j
    ids=json.loads(raw);now=time.time();rule=dm.get(db,room)
    if not rule:
        # Also support authorized group chats hitting manual_review so group drafts pre-fill DingTalk without sending!
        import group_rules as gr
        grule = gr.get(db, room)
        all_risks = inbox.draft_all_risks_enabled(db)
        fill_ttl = 1800 if all_risks else 300
        min_ts = grule['changed'] if (grule and all_risks) else (max(grule['changed'], h['started']) if grule else 0)
        if (not grule or grule['mode'] not in ('at_auto','all_auto','draft')
                or not ids or ids[-1]!=tail or min(ids)<=grule['floor'] or created<min_ts
                or not 0<=now-created<=fill_ttl or not inbox.current(db,room,ids)
                or (not all_risks and reason in ('changed','identity','prior','interrupted','confidential'))):
            return None
        pol = sr.executor.get_real_send_policy(db)
        if pol['real_send_emergency_stop']:
            return None
        import account_guard as _ag
        c_row = db.execute("SELECT title FROM conversations WHERE id=? AND kind='group' AND platform='dingtalk' AND account_id=?", (room, _ag.resolve_db_account_id(db))).fetchone()
        if not c_row or not c_row[0]:
            return None
        title = str(c_row[0])
        prow = db.execute(
            """SELECT coalesce(l.person_id, i.person) FROM context_events e
               JOIN identities i ON i.id=e.author AND i.room=e.room
               LEFT JOIN identity_links l ON l.identity_id=i.id
               WHERE e.room=? AND e.id=? LIMIT 1""",
            (room, tail),
        ).fetchone()
        person = int(prow[0]) if (prow and prow[0] is not None) else 0
        if sr.de.get_active_takeover(db, room_id=room, person_id=(person or None), now_ts=now):
            return None
        gate = policy.evaluate_authorization(db, room_id=room, room_kind='group', person_id=(person or None))
        if not all_risks and (not gate['allow_draft'] or gate['blocked']):
            return None
        parts = dm.bodies(db, room, ids); risk = dm.risk(parts, db=db)
        if risk == 'confidential' and not all_risks:
            return None
        body = ''
        if draft:
            row = db.execute(
                """SELECT coalesce(edited_text, original_text, ''), coalesce(risk_level,'')
                   FROM ai_reply_drafts WHERE id=? AND room_id=? AND validity_state='valid' LIMIT 1""",
                (draft, room),
            ).fetchone()
            if row and str(row[0]).strip() and (all_risks or (row[1] != 'critical' and not dm.risk([str(row[0])], db=db))):
                body = str(row[0]).strip()
        if not body or (risk and not (all_risks and draft and body)):
            body = compose_safe_review_draft(db, room, person, reason, risk, parts, style=grule.get('style', 'natural'))
        if not body or len(body) > 1200:
            return None
        return (person, ids, title, body, grule['revision'], gate['policy_version'])
    all_risks = inbox.draft_all_risks_enabled(db)
    fill_ttl = 1800 if all_risks else 300
    min_ts = rule['changed'] if all_risks else max(rule['changed'], h['started'])
    if (rule['mode'] not in ('draft','natural','manual') or not revision or rule['revision']!=revision
            or not ids or ids[-1]!=tail or min(ids)<=rule['floor'] or created<min_ts
            or not 0<=now-created<=fill_ttl or not inbox.current(db,room,ids)
            or reason in ('changed','identity','prior','interrupted')
            or (reason == 'confidential' and not all_risks)
            or not dm.in_hours(db,room,now)):return None
    person=rule['person'];author=rule['author']
    contacts=[c for c in dm.contacts(db) if c[1]==person]
    if (len(contacts)!=1 or tuple(contacts[0][:3])!=(room,person,author) or inbox._direct_peer(db,room,ids)!=person
            or dm_rename.pending(db,room,person,author) or not sr.executor._check_homonymous_ambiguity(db,room,person)['ok']):return None
    if rule['mode']!='manual' and not dm.valid(db,room,person,ids,rule,now):return None
    pol=sr.executor.get_real_send_policy(db)
    if pol['real_send_emergency_stop']:return None
    if rule['mode']=='natural':
        if not inbox._grant_covers_job(db,epoch,created,ids):return None
        grant=rule['grant_id']
        if grant.startswith('test-'):
            pin=sr._pin(db,room,person,grant,pol)
            if not pin or pin[1]!=author or pin[3]!=h['dingtalk_pid'] or pin[6] is None or min(ids)<=pin[6]:return None
        elif not sr._authorized(db,room,person,pol):return None
    if sr.de.get_active_takeover(db,room_id=room,person_id=person,now_ts=now):return None
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_claims'").fetchone() and db.execute(
            'SELECT 1 FROM ack_claims WHERE tail=?',(tail,)).fetchone():return None
    gate=policy.evaluate_authorization(db,room_id=room,room_kind='direct',person_id=person)
    if not all_risks and (not gate['allow_draft'] or gate['blocked']):return None
    parts=dm.bodies(db,room,ids);risk=dm.risk(parts, db=db)
    if risk=='confidential' and not all_risks:return None
    if did and not all_risks:
        dec=db.execute('''SELECT risk_level,allow_draft,needs_reply,trigger_event_ids_json FROM message_decisions
            WHERE room_id=? AND person_id=? AND id=? AND validity_state='valid' ''',(room,person,did)).fetchone()
        if not dec or dec[0]=='R4' or not dec[1] or not dec[2] or json.loads(dec[3])!=ids:return None
    gpt_body = ''
    if draft:
        if all_risks:
            row = db.execute(
                """SELECT coalesce(edited_text, original_text, '') FROM ai_reply_drafts
                   WHERE id=? AND room_id=? AND validity_state='valid' LIMIT 1""",
                (draft, room),
            ).fetchone()
            if row and str(row[0]).strip():
                gpt_body = str(row[0]).strip()
        else:
            if not did or not inbox._grant_covers_job(db,epoch,created,ids) or not gate['allow_cloud_analysis']:return None
            row=db.execute('''SELECT a.original_text,a.trigger_event_ids_json,a.risk_level FROM ai_reply_drafts a
                JOIN inbox_draft_consent c ON c.enabled=1 AND c.epoch=? AND c.model=a.model_name AND c.endpoint=a.base_url
                WHERE a.room_id=? AND a.person_id=? AND a.id=? AND a.is_mock=0 AND a.user_edited=0
                AND a.original_text=a.edited_text AND a.validity_state='valid' AND a.request_key!=''
                AND EXISTS(SELECT 1 FROM ai_cost_usage u WHERE u.request_key=a.request_key AND u.is_mock=0
                    AND u.room_id=a.room_id AND u.person_id=a.person_id AND u.status='ok' AND u.op_type='analyze_and_draft')''',
                (epoch,room,person,draft)).fetchone()
            if row and json.loads(row[1])==ids and sr.ai.check_draft_validity(db,draft,current_room_id=room,persist=False)['valid']:
                cand_b = row[0].strip()
                gpt_body = LOCAL['output'] if (dm.risk([cand_b], db=db) or row[2]=='critical' or reason=='output') else cand_b
            else:
                return None
    if gpt_body:
        body = gpt_body
    else:
        body=compose_safe_review_draft(db,room,person,reason,risk,parts,style=rule.get('style','natural'))
    if risk and not (all_risks and gpt_body):
        body=compose_safe_review_draft(db,room,person,reason,risk,parts,style=rule.get('style','natural'))
    if not body or len(body)>1200:return None
    return (person,ids,contacts[0][3],body,revision,gate['policy_version'])


def _settle(db,room):
    # Only a verified HUMAN self bubble (strictly excluding AI auto-sends and in-flight receipts!)
    # settles the review handoffs belonging to this turn (never sweeping across an intervening self turn).
    cand_rows=db.execute('''SELECT r.tail,e.id,e.position,coalesce(e.body,''),e.captured_at,v.reason FROM review_handoffs r
        JOIN inbox_review v ON v.tail=r.tail AND v.handled IS NULL
        JOIN context_events t ON t.id=r.tail AND t.room=r.room AND t.direction='other'
        JOIN context_events e ON e.room=r.room AND e.position>t.position AND e.direction='self'
        JOIN capture_links b ON b.event_id=e.id
        JOIN snapshots s ON s.id=b.snapshot_id AND s.room=r.room AND s.status='saved'
        WHERE r.room=? AND r.state IN ('filled','occupied') AND e.id>r.tail AND e.message_key!=''
        AND v.reason!='send_uncertain'
        AND unixepoch(e.captured_at)>=cast(r.created AS INTEGER) AND NOT EXISTS(
        SELECT 1 FROM real_send_receipts x WHERE x.self_event_id=e.id AND x.is_simulated=0)
        AND (
            (e.position=t.position+1 AND EXISTS(
                SELECT 1 FROM capture_links a WHERE a.event_id=t.id AND a.snapshot_id=b.snapshot_id AND a.row_index<b.row_index))
            OR (NOT EXISTS(
                SELECT 1 FROM context_events m WHERE m.room=r.room AND m.position>t.position AND m.position<e.position AND m.direction='self'))
        )
        ORDER BY e.position ASC, e.id ASC''',(room,)).fetchall()
    matched = None
    for row in cand_rows:
        r_tail, self_eid, self_pos, self_body, self_cap, _reason = row
        if dm.is_ai_auto_sent_event(db, room, self_eid, body=self_body, captured_at=self_cap, target_review_tail=r_tail):
            continue
        matched = (int(r_tail), int(self_eid), int(self_pos))
        break
    if matched:
        _rt, self_eid, self_pos = matched
        now = time.time()
        # Find the immediately preceding self position before `self_pos` so we ONLY settle reviews in THIS turn!
        prev_self = db.execute(
            "SELECT max(position) FROM context_events WHERE room=? AND direction='self' AND position<?",
            (room, self_pos),
        ).fetchone()
        min_pos = int(prev_self[0]) if (prev_self and prev_self[0] is not None) else -1
        with db:
            open_tails = [x[0] for x in db.execute(
                """SELECT v.tail FROM inbox_review v JOIN context_events t ON t.id=v.tail AND t.room=v.room
                   WHERE v.room=? AND v.handled IS NULL AND v.reason!='send_uncertain'
                     AND t.position>? AND t.position<?""",
                (room, min_pos, self_pos),
            ).fetchall()]
            for ot in open_tails:
                db.execute('UPDATE inbox_review SET handled=? WHERE tail=? AND handled IS NULL', (now, ot))
                db.execute("UPDATE review_handoffs SET state='self_reply_seen',self_event=? WHERE tail=? AND state IN ('filled','occupied','reserved')", (self_eid, ot))
                try:
                    import message_ledger as ml
                    ml.mark_review_handled(db, room, ot, terminal_state='已人工回复', terminal_reason='user_replied_in_dingtalk', now_ts=now)
                except Exception:
                    pass


def settle_only(db, h):
    """Way A unified review mode: settle open inbox_review rows ONLY when a verified subsequent
    HUMAN self reply is captured (NEVER on AI auto-sent messages or in-flight receipts!)."""
    if db.in_transaction or not h or not h.get('active_room_id') or not h.get('session_verified'):
        return 'idle'
    room = int(h['active_room_id'])
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='review_handoffs'").fetchone():
        if db.execute("SELECT 1 FROM review_handoffs WHERE room=? AND state IN ('filled','occupied') LIMIT 1", (room,)).fetchone():
            _settle(db, room)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_review'").fetchone():
        return 'idle'
    open_revs = db.execute(
        """SELECT v.tail, v.reason, v.opened, t.position FROM inbox_review v
           JOIN context_events t ON t.id=v.tail AND t.room=v.room AND t.direction='other'
           WHERE v.room=? AND v.handled IS NULL AND v.reason!='send_uncertain'
           ORDER BY t.position ASC, v.tail ASC""",
        (room,),
    ).fetchall()
    settled_tails = []
    for r_tail, _r_reason, r_opened, t_pos in open_revs:
        if t_pos is None:
            continue
        hrep = dm.find_human_self_reply_after(
            db, room, t_pos, min_id=r_tail, min_captured_ts=r_opened, target_review_tail=r_tail, stop_at_intervening_turn=True,
        )
        if hrep:
            settled_tails.append((int(r_tail), int(hrep[0])))
    if settled_tails:
        now = time.time()
        with db:
            for st_tail, st_self_id in settled_tails:
                db.execute(
                    "UPDATE inbox_review SET handled=? WHERE room=? AND tail=? AND handled IS NULL",
                    (now, room, st_tail),
                )
                try:
                    import message_ledger as ml
                    ml.mark_room_manual_replied(db, room, tail_event_id=st_tail, before_event_id=st_self_id, now_ts=now)
                except Exception:
                    pass
        return 'settled_by_self_reply'
    return 'way_a_unified'


def _ensure_handoff_table(db):
    db.execute('''CREATE TABLE IF NOT EXISTS review_handoffs(tail INTEGER PRIMARY KEY, room INTEGER NOT NULL,
                  created REAL NOT NULL,state TEXT NOT NULL,self_event INTEGER,filled_body TEXT)''')
    cols = {r[1] for r in db.execute('PRAGMA table_info(review_handoffs)').fetchall()}
    if 'filled_body' not in cols:
        db.execute('ALTER TABLE review_handoffs ADD COLUMN filled_body TEXT')


def tick(db,h,*,suppress_notice=False):
    if db.in_transaction or not all(h.get(k) for k in ('started','active_room_id','dingtalk_pid','window_number',
            'session_verified','storage_ok','window_bound','live_account_verified','bottom_evidence_trusted','visible_tail_event_id')):
        return 'waiting_window'
    room=h['active_room_id'];tail=h['visible_tail_event_id']
    room_tail_row = db.execute(
        "SELECT id FROM context_events WHERE room=? AND position IS NOT NULL ORDER BY position DESC, id DESC LIMIT 1",
        (room,),
    ).fetchone()
    room_latest_id = int(room_tail_row[0]) if room_tail_row else h.get('latest_db_event_id')
    import account_guard as _ag
    if (tail!=room_latest_id or h.get('account_id')!=_ag.resolve_db_account_id(db) or h.get('chat_window_count')!=1
            or h.get('in_history_browse_mode') or h.get('auto_sync_paused') or h.get('user_typing',True)
            or h.get('ime_composing',True) or h.get('window_mode_7') not in (*sr.BG_MODES,'foreground_visible')):return 'waiting_window'
    _ensure_handoff_table(db)
    if db.execute("SELECT 1 FROM review_handoffs WHERE room=? AND state IN ('filled','occupied') LIMIT 1",(room,)).fetchone():_settle(db,room)
    old=db.execute('SELECT state FROM review_handoffs WHERE tail=?',(tail,)).fetchone()
    if old:return old[0]
    item=_candidate(db,h,room,tail)
    if not item:return 'idle'
    person,ids,title,body,rev,version=item
    data=dict(win=h['window_number'],pid=h['dingtalk_pid'],title=title)
    state=native('probe',data)
    if state not in ('ready','occupied'):return state
    # P0-04/P1-02: If an earlier unhandled draft was already filled for this room, never overwrite even if probe fluctuates
    prior_open = db.execute(
        """SELECT r.tail FROM review_handoffs r JOIN inbox_review v ON v.tail=r.tail AND v.handled IS NULL
           WHERE r.room=? AND r.tail<? AND r.state='filled' LIMIT 1""",
        (room, tail),
    ).fetchone()
    if prior_open and state == 'ready':
        # Previous filled draft still open; user cleared it or follow-up arrived — mark old handoff superseded cleanly
        with db:
            db.execute("UPDATE review_handoffs SET state='superseded_by_followup' WHERE tail=? AND state='filled'", (prior_open[0],))
    if not _visible(db,h,room,person,ids,title) or _candidate(db,h,room,tail)!=item:return 'changed'
    has_gr = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='group_auto_rules'").fetchone())
    with db:
        db.execute('BEGIN IMMEDIATE')
        if has_gr:
            ins = db.execute('''INSERT OR IGNORE INTO review_handoffs(tail,room,created,state)
                SELECT v.tail,v.room,?,'reserved' FROM inbox_review v JOIN inbox_draft_jobs j ON j.tail=v.tail
                LEFT JOIN dm_preferences p ON p.room=v.room
                LEFT JOIN group_auto_rules g ON g.room=v.room
                WHERE v.tail=? AND v.room=? AND v.handled IS NULL
                AND (p.revision=? OR g.revision=?) AND j.status='manual_review'
                AND v.tail=(SELECT id FROM context_events WHERE room=v.room AND position IS NOT NULL ORDER BY position DESC,id DESC LIMIT 1)''',
                (time.time(),tail,room,rev,rev)).rowcount
        else:
            ins = db.execute('''INSERT OR IGNORE INTO review_handoffs(tail,room,created,state)
                SELECT v.tail,v.room,?,'reserved' FROM inbox_review v JOIN inbox_draft_jobs j ON j.tail=v.tail
                JOIN dm_preferences p ON p.room=v.room WHERE v.tail=? AND v.room=? AND v.handled IS NULL
                AND p.revision=? AND j.status='manual_review'
                AND v.tail=(SELECT id FROM context_events WHERE room=v.room AND position IS NOT NULL ORDER BY position DESC,id DESC LIMIT 1)''',
                (time.time(),tail,room,rev)).rowcount
        if not ins:return 'changed'
    if state=='ready':state=native('fill',dict(data,body=body))
    if state not in ('filled','occupied'):state='uncertain'
    with db:db.execute('UPDATE review_handoffs SET state=?, filled_body=? WHERE tail=?',(state, body if state=='filled' else None, tail))
    if state in ('filled','occupied') and not suppress_notice:notify(state)
    return state
