"""Explicit category decisions in 会话权限. A default display label is not membership."""
import hashlib
import json
import time

import draft_session as ds
import personal_rules as dm
import reply_policy as rp
import scoped_reply as sr

ROLES=('同事','普通联系人')


def installed(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_role_rules'").fetchone())


def enabled(db):
    if not installed(db):return []
    return [r[0] for r in db.execute('SELECT role FROM dm_role_rules WHERE enabled=1 ORDER BY role')]


def member(db,room,person,grant):
    if not installed(db):return False
    row=db.execute('''SELECT m.role FROM dm_role_members m JOIN dm_role_rules r ON r.role=m.role AND r.enabled=1
        JOIN ack_grants g ON g.room=m.room AND g.person=m.person AND g.grant_id=m.grant_id
        JOIN dm_preferences d ON d.grant_id=g.grant_id AND d.author=m.author AND d.mode='natural' AND d.room=m.room AND d.person=m.person
        WHERE m.room=? AND m.person=? AND m.grant_id=?''',(room,person,grant)).fetchone()
    if not row:return False
    cp=rp.get_contact_execution_policy(db,person)
    role_ok = cp['explicit'] and cp['role']==row[0] and not cp['forbid_auto_reply']
    if row[0] in ROLES:
        role_ok = role_ok and cp['allow_auto_reply'] and not cp['require_manual_review']
    return (len([x for x in dm.contacts(db) if x[1]==person])==1 and role_ok
            and rp.get_room_execution_policy(db,room)['mode']=='allow_low_risk_auto_reply')


def valid(db,room,person,grant):
    if not installed(db) or not db.execute('SELECT 1 FROM dm_role_members WHERE grant_id=?',(grant,)).fetchone():return True
    return member(db,room,person,grant)


def category_scope(db,room=None,person=None):
    if not installed(db):return None
    policy=sr.executor.get_real_send_policy(db)
    for r,p,g,e,x in db.execute('''SELECT g.room,g.person,g.grant_id,g.epoch,g.expires FROM dm_role_members m
        JOIN ack_grants g ON g.grant_id=m.grant_id AND g.room=m.room AND g.person=m.person
        JOIN inbox_draft_consent c ON c.epoch=g.epoch AND c.enabled=1
        JOIN inbox_draft_grants d ON d.epoch=c.epoch AND d.revoked_at IS NULL
        WHERE g.grant_id LIKE 'nl-%' AND g.boot=? AND g.version=? AND g.expires>?
        AND c.model=? AND c.endpoint=? ORDER BY g.granted,g.room''',
        (policy['boot_session_id'],policy['version_no'],time.time(),ds.cfg.DEFAULT_MODEL,ds.cfg.DEFAULT_BASE_URL)):
        if room is not None and (r,p)!=(room,person):continue
        if member(db,r,p,g) and sr._authorized(db,r,p,policy) and sr.executor._check_homonymous_ambiguity(db,r,p)['ok']:
            return (r,p,g,e,x)
    return None


def shared_scope(db,source,room,person):
    if not installed(db) or not source:return None
    target=category_scope(db,room,person)
    if not target or target[3]!=source[3] or not member(db,*source[:3]):return None
    row=db.execute('''SELECT 1 FROM dm_role_access WHERE source=? AND target=? AND epoch=? AND boot=?''',
        (source[2],target[2],source[3],sr.executor.get_real_send_policy(db)['boot_session_id'])).fetchone()
    return target if row else None


def _review(db,roles,edit=None):
    if not isinstance(roles,list) or any(r not in ROLES for r in roles):raise ValueError('无效分类')
    policy=sr.executor.get_real_send_policy(db)
    people={}
    for room,person,author,title in dm.contacts(db):people.setdefault(person,[]).append((room,author,title))
    owned={}
    if installed(db):
        owned={r:p for r,p in db.execute('''SELECT m.room,m.person FROM dm_role_members m
            JOIN ack_grants g ON g.room=m.room AND g.grant_id=m.grant_id''')}
    selected=edit['person'] if edit else None
    if edit and (edit.get('role') not in rp.CONTACT_ROLES or type(selected)!=int or selected<=1):raise ValueError('请选择联系人和分类')
    records=[];labels={};seen=False
    import account_guard as _ag
    _acct = _ag.resolve_db_account_id(db)
    for person,name in db.execute('''SELECT p.id,coalesce(cp.remark_name,p.display_name,p.name,'未命名')
            FROM people p LEFT JOIN contact_profiles cp ON cp.person_id=p.id
            WHERE p.id!=1 AND p.platform='dingtalk' AND p.account_id=? ORDER BY p.id''', (_acct,)):
        cp=rp.get_contact_execution_policy(db,person)
        changing=person==selected
        if changing:
            seen=True
            if edit.get('name')!=name:raise ValueError('联系人已变化，请刷新')
        role=edit['role'] if changing else cp['role']
        actual=changing or cp['explicit']
        target=actual and role in roles
        rooms=people.get(person,[])
        if len(rooms)!=1:
            labels[str(person)]='无唯一私聊' if actual else '未分类'
            if changing or target:
                records.append(dict(person=person,room=0,title=name,role=role,action='skip',label='无唯一私聊',version=cp['version_no']))
            continue
        room,author,title=rooms[0]
        rule=dm.get(db,room)
        live=dm.live_grant(db,room,person,time.time()) if rule else None
        existing=live and rule['mode']=='natural' and rule['author']==author and rule['grant_id']==live[0]
        mode=rp.get_room_execution_policy(db,room)['mode']
        action='skip'
        restricted=cp['explicit'] and (cp['forbid_auto_reply'] or cp['require_manual_review'] or not cp['allow_auto_reply'])
        if not target:
            if existing and (room in owned or changing or (cp['role'] in enabled(db) and cp['role'] not in roles)):
                action='stop';label='将停止'
            else:label='单独授权' if existing else ('仅人工' if actual else '未分类')
        elif restricted and (not changing or cp['role']==role):label='个人限制'
        elif mode not in ('inherit_global','allow_low_risk_auto_reply'):label='会话限制'
        elif not sr.executor._check_homonymous_ambiguity(db,room,person)['ok']:label='同名待核实'
        elif rule and not existing and not (rule['mode']=='natural' and room in _paused(db)):label='个人设置优先'
        elif existing:
            if live[0].startswith('test-') and not sr._pin(db,room,person,live[0],policy):label='身份待核实'
            elif not live[0].startswith('test-') and not sr._authorized(db,room,person,policy):label='待核实'
            else:action='keep';label='已授权'
        elif rule and rule['grant_id'].startswith('test-'):
            old=db.execute('SELECT receipt,self_event FROM ack_test_pairs WHERE grant_id=? AND author=?',(rule['grant_id'],author)).fetchone()
            if old and sr._test_pair(db,room,person,old[0],policy)==(author,old[1]):
                action='resume';label='可重新开启'
            else:label='身份待核实'
        elif not sr._authorized(db,room,person,policy):
            verified=db.execute('''SELECT 1 FROM people p JOIN conversations c ON c.id=? WHERE p.id=?
                AND p.identity_status='confirmed' AND c.identity_status='confirmed' ''',(room,person)).fetchone()
            label='无发送权限' if verified else '身份待核实'
        elif rule:action='resume';label='可重新开启'
        else:action='enable';label='可开启'
        labels[str(person)]=label
        if target or action=='stop' or changing:
            records.append(dict(person=person,room=room,author=author,title=title,role=role,action=action,
                label=label,mode=mode,version=cp['version_no'],grant=live[0] if live else '',revision=rule and rule['revision']))
    if edit and not seen:raise ValueError('联系人不存在，请刷新')
    consent=db.execute('SELECT enabled,epoch,model,endpoint FROM inbox_draft_consent WHERE id=1').fetchone()
    payload=[sorted(roles),enabled(db),edit,records,policy['version_no'],policy['boot_session_id'],list(consent or ())]
    digest=hashlib.sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()
    return records,labels,digest


def _paused(db):
    if not installed(db) or not db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_schedule'").fetchone():return set()
    return {x[0] for x in db.execute('''SELECT d.room FROM dm_role_members m JOIN dm_preferences d
        ON m.grant_id=d.grant_id AND d.room=m.room AND d.author=m.author AND d.person=m.person
        JOIN dm_schedule s ON s.grant_id=m.grant_id AND s.room=m.room AND s.persistent=1
        WHERE m.role='paused' AND NOT EXISTS(SELECT 1 FROM ack_grants WHERE room=d.room)''')}


def status(db,h):
    roles=enabled(db);_,labels,_=_review(db,roles)
    scope=ds.binding(db);ready=bool(scope and h.get('draft_access')=='ready' and 0<=time.time()-h.get('heartbeat',0)<20)
    remembered=bool(scope and ds._saved(db,ds._identity(db,scope)))
    return dict(ok=True,configured=installed(db),roles=roles,labels=labels,ready=ready,remembered=remembered,
                model='GPT 已就绪' if ready else ('GPT 待授权' if scope else '等待核验私聊'),
                count=sum(v in ('单独授权','已授权') for v in labels.values()))


def preview(db,q):
    rows,_,digest=_review(db,q['roles'],q.get('edit'))
    items=[f"{r['title']}（#{r['room']}） · {r['role']} · "+{'enable':'开启真实自动回复','resume':'重新授权真实回复','keep':'保留现有授权','stop':'停止自动回复'}.get(r['action'],r['label']) for r in rows]
    if q.get('edit') and q['edit']['role'] not in q['roles']:items.insert(0,'所选分类未开启自动回复。')
    return dict(ok=True,token=digest,detail='\n'.join(items) or '暂无符合条件的已分类私聊。仅保存分类规则。')


def apply(db,q):
    if db.in_transaction or q.get('confirm') is not True:raise ValueError('请先确认分类范围')
    roles=q['roles'];edit=q.get('edit');kept=added=stopped=skipped=0
    with db:
        db.execute('BEGIN IMMEDIATE')
        rows,_,digest=_review(db,roles,edit)
        if q.get('token')!=digest:raise ValueError('授权或联系人已变化，请重新核对')
        db.execute('CREATE TABLE IF NOT EXISTS dm_role_rules(role TEXT PRIMARY KEY,enabled INTEGER NOT NULL)')
        db.execute('''CREATE TABLE IF NOT EXISTS dm_role_members(room INTEGER PRIMARY KEY,person INTEGER NOT NULL,
            author INTEGER NOT NULL,role TEXT NOT NULL,grant_id TEXT UNIQUE NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS dm_role_access(source TEXT,target TEXT PRIMARY KEY,epoch REAL,boot TEXT)''')
        db.execute('DELETE FROM dm_role_access')
        previous=rp.get_contact_execution_policy(db,edit['person']) if edit else None
        if edit and (not previous['explicit'] or previous['role']!=edit['role']):
            result=rp.set_contact_execution_policy(db,edit['person'],role=edit['role'],_locked=True)
            if not result['ok']:raise ValueError('分类保存失败')
        db.executemany('INSERT OR REPLACE INTO dm_role_rules VALUES(?,?)',[(r,int(r in roles)) for r in ROLES])
        accepted=[]
        for r in rows:
            if r['action']=='skip':skipped+=1;continue
            room,person,author=r['room'],r['person'],r['author']
            if r['action']=='stop':
                db.execute('DELETE FROM ack_grants WHERE room=? AND grant_id=?',(room,r['grant']))
                db.execute("INSERT OR REPLACE INTO dm_role_members VALUES(?,?,?,'paused',?)",(room,person,author,r['grant']))
                stopped+=1;continue
            if r['mode']=='inherit_global':
                if not rp.set_room_execution_policy(db,room,room_kind='direct',mode='allow_low_risk_auto_reply',_locked=True)['ok']:
                    raise ValueError('会话权限未保存')
            grant=r['grant']
            if r['action'] in ('enable','resume'):
                opts={}
                if r['action']=='resume':
                    rule=dm.get(db,room)
                    hours=db.execute('SELECT start,end FROM dm_schedule WHERE grant_id=?',(rule['grant_id'],)).fetchone()
                    opts.update(style=rule['style'],gap=rule['gap'],hours=tuple(hours))
                if r['action']=='resume' and rule['grant_id'].startswith('test-'):
                    receipt,pid=db.execute('SELECT receipt,dt_pid FROM ack_test_pairs WHERE grant_id=?',(rule['grant_id'],)).fetchone()
                    import listener_service as service
                    h=service.read_health()
                    if not h.get('session_verified') or h.get('dingtalk_pid')!=pid or h.get('active_room_id')!=room or not h.get('bottom_evidence_trusted'):
                        raise ValueError('重新开启前请打开原私聊并停留在底部。')
                    opts.update(test_receipt=receipt,dingtalk_pid=pid)
                result=sr.configure(db,room,person,minutes=60,confirmed=True,natural_author=author,
                    confirm_natural=True,persistent=True,_locked=True,**opts)
                if result!='enabled_future_only':raise ValueError('真实发送条件不满足，未应用，请核实后台 GPT 和授权状态')
                grant=dm.get(db,room)['grant_id'];added+=1
            else:kept+=1
            db.execute('INSERT OR REPLACE INTO dm_role_members VALUES(?,?,?,?,?)',(room,person,author,r['role'],grant))
            accepted.append(grant)
        if len(accepted)>1:
            source=ds.binding(db)
            if not source or source[2] not in accepted:raise ValueError('请先核验 GPT 对应的私聊，再应用多联系人授权。')
            boot=sr.executor.get_real_send_policy(db)['boot_session_id']
            db.executemany('INSERT INTO dm_role_access VALUES(?,?,?,?)',
                [(source[2],g,source[3],boot) for g in accepted if g!=source[2]])
        if not db.in_transaction:raise RuntimeError('lost write transaction')
    return f'已保存：新开 {added}，保留 {kept}，停止 {stopped}，未启用 {skipped}。仅对新来信生效。'
