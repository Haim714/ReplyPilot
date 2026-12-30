"""Native workbench bridge; contact preferences are distinct from model access."""
import json, sqlite3, time, sys
from pathlib import Path
import config, draft_session, listener_service as svc, personal_rules as dm, scoped_reply as sr


def last_send(db, room, person, grant):
    import account_guard as _ag
    acct = _ag.resolve_db_account_id(db)
    row=db.execute("""SELECT final_status,anomaly_reason,submitted_at_ts,self_event_id,
            strftime('%H:%M',updated_at,'localtime'),needs_manual_check
        FROM real_send_receipts WHERE platform='dingtalk' AND account_id=?
          AND room_id=? AND person_id=? AND context_version=? AND is_simulated=0
          AND room_kind='direct' AND reply_kind='scoped_ack' ORDER BY id DESC LIMIT 1""",
        (acct,room,person,grant)).fetchone()
    if not row:return ''
    status,reason,submitted,event,stamp,manual=row
    if manual or status in ('OUTCOME_UNKNOWN','MANUAL_ACTION_REQUIRED'):
        text='结果未确认，请核对钉钉'
    elif status in ('CONFIRMED_LOCAL','DELIVERED') and event and submitted:
        text='本机已确认发送'
    elif status in ('BLOCKED','CANCELLED') and submitted is None:
        text={'window_occluded':'窗口遮挡，未发送','input_box_not_empty':'有未发文字，已暂停本条',
              'live_target_changed':'聊天对象变化，未发送','ime_composing':'输入中，未发送',
              'active_room_mismatch':'会话已切换，未发送'}.get(reason,'安全检查未通过，未发送')
    elif status in ('PREPARING','PREPARED','SUBMITTING'):
        text='尚未确认发送'
    else:text='请核对钉钉发送结果'
    return '上次 '+(stamp or '')+' '+text


def review_groups(db, *, include_archived=False):
    """Group only consecutive single greetings. Excludes superseded historical `changed` rows by default."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_review'").fetchone():
        return []
    groups=[]
    previous=None
    for tail,room,title,reason,stamp in db.execute('''SELECT v.tail,v.room,c.title,v.reason,v.opened
            FROM inbox_review v JOIN conversations c ON c.id=v.room WHERE v.handled IS NULL
            ORDER BY v.room,v.opened,v.tail'''):
        if not include_archived and dm.is_superseded_historical_review(db, room, tail, reason, stamp):
            continue
        key=None
        if reason in ('output','prior'):
            row=db.execute('''SELECT e.position,e.author,e.body,j.event_ids,x.revision,j.consent_epoch
                FROM inbox_draft_jobs j JOIN dm_job_rules x ON x.tail=j.tail
                JOIN dm_preferences p ON p.room=j.room AND p.revision=x.revision AND p.mode='natural'
                JOIN context_events e ON e.id=j.tail AND e.room=j.room AND e.author=p.author
                JOIN identities i ON i.id=e.author AND i.room=j.room AND i.person=p.person AND i.sender_type='human'
                JOIN conversations c ON c.id=j.room AND c.kind='direct' AND c.platform='dingtalk'
                WHERE j.room=? AND j.tail=? AND j.source='current' AND j.status='manual_review'
                  AND e.direction='other' AND e.position IS NOT NULL AND json_valid(j.event_ids)
                  AND (? != 'prior' OR (j.decision_id IS NULL AND j.draft_id IS NULL))''',(room,tail,reason)).fetchone()
            if row and json.loads(row[3])==[tail] and not dm.risk([row[2]]):
                intent=dm.intent([row[2]])
                if intent in ('hello','ping'):
                    key=(room,row[1],row[4],row[5],intent)
        if (reason=='prior' and key and previous==(key,row[0]-1) and len(groups[-1]['ids'])<6
                and 0<=stamp-groups[-1]['stamp']<=1800):
            groups[-1]['ids'].append(tail)
        else:
            groups.append(dict(room=room,title=title,reason=reason,stamp=stamp,ids=[tail]))
        previous=(key,row[0]) if key else None
    for group in groups:
        ids=group['ids']
        group['selection']=ids[0] if len(ids)==1 else 'group:%s:%s'%(group['room'],','.join(map(str,ids)))
    return sorted(groups,key=lambda g:g['stamp'],reverse=True)


def handle_review(db,selection,*,ledger_state='已取消',ledger_reason='user_marked_handled',receipt_id=None):
    import message_ledger as ml
    now_t=time.time()
    with db:
        db.execute('BEGIN IMMEDIATE')
        group=next((g for g in review_groups(db) if g['selection']==selection),None)
        if not group:
            raise ValueError('审核列表已更新，请重新核对后再操作。')
        ids=group['ids']
        count=db.executemany('UPDATE inbox_review SET handled=? WHERE room=? AND tail=? AND handled IS NULL',
            [(now_t,group['room'],tail) for tail in ids]).rowcount
        if count!=len(ids):
            raise ValueError('审核状态变化，请刷新后重试。')
        for tail in ids:
            ml.mark_review_handled(
                db, group['room'], tail,
                terminal_state=ledger_state, terminal_reason=ledger_reason,
                receipt_id=receipt_id, now_ts=now_t,
            )
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='review_handoffs'").fetchone():
            hstate = 'sent_by_user_popup' if ledger_reason == 'sent_by_user_popup' else 'user_dismissed'
            for tail in ids:
                db.execute(
                    "UPDATE review_handoffs SET state=? WHERE room=? AND tail=? AND state IN ('filled','occupied','reserved')",
                    (hstate, group['room'], tail),
                )
        more=dm.prior_review(db,group['room'],-1)
    return f'已处理 {count} 条，不会补发。'+('该私聊仍有待审核消息。' if more else '该私聊已无待审核消息。')


def cooldown_label(db,room,now):
    row=db.execute('''SELECT max(submitted_at_ts) FROM real_send_receipts
        WHERE room_id=? AND is_simulated=0 AND submitted_at_ts>?''',(room,now-300)).fetchone()
    if not row or row[0] is None:return ''
    return '防重复发送至 '+time.strftime('%H:%M:%S',time.localtime(row[0]+300))


def turn_label(db,room,person,now):
    row=db.execute('''SELECT j.tail,j.status,j.event_ids,j.created,a.outcome FROM inbox_draft_jobs j
        JOIN ack_grants g ON g.room=j.room AND g.person=? AND g.epoch=j.consent_epoch
        LEFT JOIN ack_claims a ON a.tail=j.tail
        WHERE j.room=? AND j.source='current' AND j.tail>g.floor AND j.created>=g.granted
          AND j.tail=(SELECT id FROM context_events WHERE room=? AND position IS NOT NULL
                      ORDER BY position DESC,id DESC LIMIT 1)''',(person,room,room)).fetchone()
    if not row:return ''
    tail,status,raw,created,outcome=row
    if outcome:
        return '正在核对本机发送结果' if outcome=='claimed' else '本条已处理，不会重发，请核对钉钉'
    if status in sr.turns.LABELS:return sr.turns.LABELS[status]
    if status in ('pending_analysis','waiting_batch'):return f'合并来信中（{len(json.loads(raw))} 条）'
    if status=='generating':return 'GPT 正在生成本轮回复'
    if status=='draft_ready':
        if now-created>90:return '本轮草稿已过期，不会补发'
        reason=sr.turns.check(db,room,person,json.loads(raw),now)
        return sr.turns.LABELS.get(reason,'草稿已生成，等待发送条件核验')
    return {'draft_failed':'本轮生成失败，未发送','draft_stale':'对话已变化，旧草稿不发送',
            'no_draft_needed':'本轮无需回复','policy_blocked':'本轮不符合自动回复策略',
            'keychain_confirmation_required':'本轮未取得 GPT 授权，未发送',
            'manual_review':'本轮审核已处理，不补发',
            'auto_replied':'本轮已自动回复，不会重发'}.get(status,'')


def state(db):
    import dm_modes
    import dm_rename
    h=svc.read_health(); now=time.time()
    healthy=0<=now-h.get('heartbeat',0)<20 and not svc.STOP.exists() and h.get('dm_rules_version') in (2,3)
    overview=dm_modes.compute_runtime_overview(db, h)
    summary=overview['summary']
    details=overview['contact_details']
    scope=draft_session.model_binding(db)
    groups=review_groups(db)
    rows=[]
    for room,person,author,title in dm.contacts(db):
        r=dm.get(db,room) or {}; g=dm.live_grant(db,room,person,now)
        plan=dm.plan(db,room); active=bool(g)
        cd=details.get(str(person), {})
        cfg_lbl=cd.get('configured_mode_label') or ('未单独设置' if not r else dm.MODES.get(r['mode'],'已关闭'))
        grant_lbl=cd.get('grant_status_label') or ('持续有效' if active else '无发送权限')
        live_lbl=cd.get('live_exec_label') or '🔵 仅监听'
        blk=cd.get('blocker')
        parts=[f"模式:{cfg_lbl}", f"权限:{grant_lbl}", f"执行:{live_lbl}"]
        if blk and blk.get('reason'):
            parts.append(f"原因:{blk['reason']}")
        if active and g:
            last=last_send(db,room,person,g[0])
            if last:
                parts.append(last)
        label='  ·  '.join(parts)
        rows.append(dict(
            room=room,person=person,author=author,title=title,
            mode=r.get('mode','off'),style=r.get('style','natural'),gap=r.get('gap',5),
            start=plan[2] if plan else '',end=plan[3] if plan else '',persistent=bool(plan and plan[1]),
            configured_mode_label=cfg_lbl,grant_status_label=grant_lbl,live_exec_label=live_lbl,
            live_exec_code=cd.get('live_exec_code','listen_only'),blocker=blk,
            status=label,active=active,actual_auto_ready=bool(cd.get('actual_auto_ready')),
        ))
    reviews=[]
    handed=dict(db.execute('SELECT tail,state FROM review_handoffs')) if db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='review_handoffs'").fetchone() else {}
    for group in groups:
        ids=group['ids']; reason=group['reason']
        label=dm.REASONS.get(reason,reason)
        label={'filled':'已填入钉钉，请本人审核发送','occupied':'已有输入，未覆盖',
               'reserved':'待核对输入框，不重填','uncertain':'未确认写入，请检查钉钉'}.get(handed.get(ids[-1]),label)
        if len(ids)>1:
            label=f'合并处理 {len(ids)} 条问候 · '+label
        numbers='、'.join('#'+str(i) for i in ids)
        reviews.append(dict(tail=group['selection'],label=f'{numbers}   {label}   {group["title"]}   {time.strftime("%m/%d %H:%M",time.localtime(group["stamp"]))}'))
    return dict(ok=True,contacts=rows,reviews=reviews,healthy=healthy,registered=svc.loaded() and svc.P.is_file(),
        summary=summary,blockers=overview['blockers'],
        gpt_ready=bool(overview.get('gpt_ready')),
        gpt_needs_keychain=bool(overview.get('gpt_needs_keychain')),
        header=summary['header_text'])


def act(db,q):
    op=q['action']
    if op in ('riskLibraryGet', 'riskLibrarySave', 'riskLibraryReset', 'riskLibraryTest'):
        import risk_library as rl
        if op == 'riskLibraryGet':
            return dict(ok=True, rules=rl.list_rules(db))
        if op == 'riskLibrarySave':
            return rl.save_rule(db, str(q.get('category', '')), enabled=bool(q.get('enabled', True)), keywords_text=str(q.get('keywords_text', '')))
        if op == 'riskLibraryReset':
            return rl.reset_defaults(db)
        return rl.evaluate_text(db, [str(q.get('text', ''))])
    if op in ('autopilotStatus','autopilotBootstrap','pendingReviews','sendReviewReply','fillReviewDraft','groupRulesStatus','saveGroupRule'):
        import autopilot
        if op=='autopilotStatus':return autopilot.autopilot_summary(db,svc.read_health())
        if op=='autopilotBootstrap':return autopilot.ensure_runtime_ready(db,allow_start_listener=True)
        if op=='pendingReviews':
            cards=autopilot.pending_review_cards(db,svc.read_health())
            return dict(ok=True,cards=cards,count=len(cards))
        if op=='fillReviewDraft':
            return autopilot.fill_review_draft(db,q.get('selection',''),q.get('body',''),health=svc.read_health())
        if op=='groupRulesStatus':
            import group_rules as gr
            return dict(ok=True,groups=gr.group_status_map(db))
        if op=='saveGroupRule':
            import group_rules as gr
            return gr.save_group_rule(db,int(q['room']),str(q['mode']),style=str(q.get('style','natural')),gap=int(q.get('gap',8)))
        return autopilot.send_review_reply(db,q.get('selection',''),q.get('body',''))
    if op in ('modesStatus','modesPreview','modesApply','batchClassifyPreview','batchClassifyApply'):
        import dm_modes
        if op=='modesStatus':return dm_modes.status(db,svc.read_health())
        if op=='modesPreview':return dm_modes.preview(db,q)
        if op=='modesApply':return dm_modes.apply(db,q)
        if op=='batchClassifyPreview':return dm_modes.batch_classify_preview(db,q)
        return dm_modes.batch_classify_apply(db,q)
    if op in ('roleStatus' ,'rolePreview','roleApply','roleModel'):
        import role_rules
        if op=='roleStatus':return role_rules.status(db,svc.read_health())
        if op=='rolePreview':return role_rules.preview(db,q)
        if op=='roleApply':return role_rules.apply(db,q)
        scope=draft_session.model_binding(db)
        if not scope:raise ValueError('请先开启至少一个自动回复联系人或群聊，再解锁钥匙串。')
        h=svc.read_health()
        if not 0<=time.time()-h.get('heartbeat',0)<25 or svc.STOP.exists():
            raise ValueError('后台监听未运行，请先恢复监听。')
        if q.get('force_reverify'):
            draft_session.REQUEST.write_text('reverify:' + scope[2])
            return '已触发后台静默恢复校验。'
        if h.get('draft_access')=='ready':
            return 'GPT 已就绪，无需重复解锁。'
        draft_session.REQUEST.write_text(scope[2])
        return '已发送解锁请求，请在弹出的 macOS 钥匙串窗口中点击「始终允许」。'
    if op=='status':return state(db)
    if op=='pauseAutopilot':
        import autopilot
        return autopilot.pause_autopilot(db, minutes=float(q.get('minutes', 15)), reason=str(q.get('reason') or ''))
    if op=='resumeAutopilot':
        import autopilot
        return autopilot.resume_autopilot(db)
    if op=='historyDiagnosis':
        import auto_sync
        return auto_sync.diagnose_pending_and_gaps(db)
    if op=='abnormalDraftsSummary':
        import autopilot
        return autopilot.classify_abnormal_drafts(db)
    if op=='recentRoundDiagnostics':
        import autopilot
        lim = int(q.get('limit', 20) or 20)
        return dict(ok=True, rounds=autopilot.recent_round_diagnostics(db, svc.read_health(), limit=lim))
    if op=='reconcileAbnormalDrafts':
        import inbox_pipeline as _ip_rec
        return _ip_rec.reconcile_historical_abnormal_drafts(db)
    if op=='versionDetails':
        import deploy_formal_app as dfa
        return dfa.collect_version_details()
    if op=='exportDiagnostics':
        import autopilot
        return autopilot.export_desensitized_diagnostics(db, svc.read_health(), write_file=bool(q.get('write_file', True)))
    if op=='setLoginAutostart':
        import autopilot
        return autopilot.set_login_autostart(bool(q.get('enabled')))
    if op=='unifiedAuthPreview':
        import dm_modes
        return dm_modes.unified_auth_preview(db, q)
    if op=='unifiedAuthApply':
        import dm_modes
        return dm_modes.unified_auth_apply(db, q)
    if op=='batchAssignContacts':
        import dm_modes
        return dm_modes.batch_assign_contacts(
            db, q.get('person_ids') or [], q.get('role') or '普通联系人',
            modes_override=q.get('modes'), confirm=bool(q.get('confirm')),
            enable_gpt_confirmed=bool(q.get('enable_gpt_confirmed')),
            grant_duration=q.get('grant_duration'),
            minutes=q.get('minutes'),
        )
    if op=='batchPauseContacts':
        import dm_modes
        return dm_modes.batch_pause_contacts(db, q.get('person_ids') or [], paused=bool(q.get('paused', True)))
    if op=='stopAll':
        with db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM ack_grants')
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_schedule'").fetchone():db.execute('DELETE FROM dm_schedule')
        return '全部自动发送授权已撤销，不会自动恢复。'
    if op=='start':svc.start();return '已请求开启登录监听，请稍后刷新。'
    if op=='stopServiceOnly':
        # Phase 6 R2 Rework #4: Quitting workbench stops the listener cleanly WITHOUT revoking saved grants!
        svc.stop()
        return '已停止后台监听服务，已保存的联系人分组与长期授权完整保留。'
    if op=='stop':
        act(db,{'action':'stopAll'});svc.stop();return '已停止监听和登录启动，自动发送授权已撤销。'
    if op=='handled':
        return handle_review(db,q['tail'])
    key=tuple(q[k] for k in ('room','person','author','title'))
    room,person,author,title=key
    if key not in map(tuple,dm.contacts(db)):raise ValueError('联系人已变化，请刷新。')
    if op=='revoke':
        sr.configure(db,room,person);return '已关闭此人自动发送。'
    if op=='model':
        scope=draft_session.model_binding(db)
        if not scope or scope[:2]!=(room,person):raise ValueError('请确认联系人授权有效，并在钉钉打开此私聊，停留在底部等待核验。')
        h=svc.read_health()
        if not 0<=time.time()-h.get('heartbeat',0)<20 or svc.STOP.exists():raise ValueError('请先恢复监听。')
        if h.get('draft_access')=='ready':
            identity=draft_session._identity(db,scope)
            if not identity:return 'GPT 已就绪，无需重复授权。'
            result=draft_session.preference(db,scope,identity)
            return {'remember':'已记住此私聊，重启后核验通过且钥匙串允许时自动恢复 GPT。',
                    'once':'仅本次使用 GPT，重启后不再自动恢复。',
                    'changed':'私聊授权已变化，未保存。'}.get(result,'未更改，当前 GPT 授权不受影响。')
        if h.get('draft_access') in ('restoring','opening','panel_visible','panel_unverified','system_request'):
            return '正在处理 GPT 授权，无需重复点击。'
        draft_session.REQUEST.write_text(scope[2]);return '请在系统授权窗口确认，然后刷新。'
    if op!='save':raise ValueError('无效操作')
    mode,style,gap=q['mode'],q['style'],q['gap']
    if mode!='natural':
        dm.save(db,room,person,author,mode,style,gap);return '已保存，仅适用于新消息。此联系人不会自动发送。'
    h=svc.read_health()
    if not (state(db)['healthy'] and h.get('live_account_verified') and h.get('session_verified') and h.get('active_room_id')==room and h.get('bottom_evidence_trusted')):
        raise ValueError('请先开启监听，打开该钉钉私聊并停留在最底部，再保存。')
    receipt=db.execute("""SELECT id FROM real_send_receipts WHERE room_id=? AND person_id=? AND is_simulated=0
        AND reply_kind='single_test' AND final_status IN ('CONFIRMED_LOCAL','DELIVERED') ORDER BY id DESC LIMIT 1""",(room,person)).fetchone()
    if not receipt and not sr._authorized(db,room,person,sr.executor.get_real_send_policy(db)):
        raise ValueError('尚无可靠身份或单次测试回执，请先在发送管理核实此私聊。')
    if q.get('confirm') is not True or q['duration'] not in (10,30,60,120,240,-1):raise ValueError('需要明确确认发送范围。')
    long=q['duration']==-1
    if long:
        rule=dm.get(db,room);plan=dm.plan(db,room);scope=draft_session.model_binding(db)
        if (scope and scope[:2]==(room,person) and rule and plan and tuple(plan)==(scope[2],1,q['start'],q['end'])
                and (rule['mode'],rule['author'],rule['style'],rule['gap'])==('natural',author,style,gap)
                and draft_session._identity(db,scope)):
            pin=sr._pin(db,*scope[:3],sr.executor.get_real_send_policy(db))
            if pin and pin[3]==h.get('dingtalk_pid'):return '规则未变化，已保留原有授权。'
    import dm_modes
    if not dm_modes.verified(db,room,person,author):raise ValueError('同名或改名待核实，暂不能启用')
    with db:
        db.execute('BEGIN IMMEDIATE')
        result=sr.configure(db,room,person,minutes=60 if long else q['duration'],confirmed=True,confirm_natural=True,natural_author=author,
            style=style,gap=gap,test_receipt=receipt[0] if receipt else None,dingtalk_pid=h.get('dingtalk_pid'),
            persistent=long,hours=(q['start'],q['end']),_locked=True)
        if result=='enabled_future_only':
            dm_modes.remember_source(db,room,'personal')
            dm.expand_current(db,room,person,author,dm.get(db,room)['grant_id'],confirmed=True)
    if result!='enabled_future_only':raise ValueError({'draft_consent_required':'先在「后台收件」开启后台 GPT 草稿。','invalid_hours':'时段请填写 HH:mm，例如 09:00 至 18:00，不能相同。'}.get(result,'授权未通过，请检查发送管理、联系人身份及测试回执。'))
    try:
        sc = draft_session.model_binding(db)
        if sc:
            ident = draft_session._identity(db, sc)
            if ident and not draft_session._saved(db, ident):
                draft_session._remember(db, sc, ident)
    except Exception:
        pass
    return '已保存并自动包含 GPT 授权，仅处理新消息。'


def main():
    try:
        target_db = Path(sys.argv[1]).resolve()
        try:
            active_db = config.db_path().resolve()
            if target_db != active_db:
                raise ValueError('统一数据库路径不符。')
        except Exception as _path_exc:
            # Multi-account CLI mode: allow explicit isolated account DB verified via open_unified_db
            if isinstance(_path_exc, ValueError):
                raise
        q=json.load(sys.stdin)
        is_ro = q['action'] in ('status','roleStatus','rolePreview','modesStatus','modesPreview','batchClassifyPreview','autopilotStatus','pendingReviews','groupRulesStatus','riskLibraryGet','riskLibraryTest','historyDiagnosis','abnormalDraftsSummary','versionDetails','unifiedAuthPreview')
        db=config.open_unified_db(target_db, readonly=is_ro, timeout=3.0, attach_context=(not is_ro), require_verified=(not is_ro))
        try:
            res=act(db,q);out=res if isinstance(res,dict) else dict(ok=True,message=res)
        finally:
            db.close()
    except (SystemExit,Exception) as exc:
        out=dict(ok=False,error_code=type(exc).__name__,message=str(exc) if isinstance(exc, (ValueError,)) or type(exc).__name__.endswith('Error') else '操作未确认，请检查外接盘与监听状态。')
    print(json.dumps(out,ensure_ascii=False))

if __name__=='__main__':main()
