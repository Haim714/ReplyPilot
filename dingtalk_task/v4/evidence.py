"""Evidence is additive. A text match alone never changes an original event."""
import collections
import json
import re


def install(db):
    for sql in (
        """create table if not exists attribution_history(event_id integer references events, original_author integer,
            new_author integer references identities, evidence text not null, observed_at text default current_timestamp,
            primary key(event_id,new_author))""",
        """create table if not exists attribution_reversals(id integer primary key, event_id integer references events,
            reverted_author integer, restored_author integer, reason text not null,
            reverted_at text default current_timestamp)""",
        """create view if not exists pending_work as select p.room,p.batch,m.status,m.reason,m.first_seen,
            json_array_length(p.batch) as candidate_rows from pending p left join pending_meta m on m.room=p.room and m.batch=p.batch
            where coalesce(m.status,'pending') not in ('merged','duplicate','system_element','time_anchor')""",
        """create view if not exists contact_memory as select e.id as event_id,e.room,e.position,e.direction,e.body,a.person
            from context_events e join sender_attribution a on a.event_id=e.id
            where a.verified_author is not null and a.person is not null""",
        '''create table if not exists event_review(
           event_id integer primary key references events, kind text not null
           check(kind in ('sequence_review','control_review','duplicate','control','cleared')),
           original_id integer references events, evidence text not null,
           created_at text default current_timestamp,
           check(kind!='duplicate' or (original_id is not null and event_id!=original_id)))''',
        '''create table if not exists capture_links(
           snapshot_id integer references snapshots,event_id integer references events,
           row_index integer, method text not null, primary key(snapshot_id,row_index))''',
        '''create view if not exists canonical_events as select e.* from events e
           where not exists(select 1 from event_review r where r.event_id=e.id
           and r.kind in ('duplicate','control','control_review'))''',
        '''create view if not exists context_events as select e.* from canonical_events e
           where not exists(select 1 from event_review r where r.event_id=e.id and r.kind='sequence_review')''',
        """create view if not exists sender_attribution as select e.id as event_id,e.room,e.author as source_author,
           case when i.person is not null and i.sender_type!='unknown' then i.id end as verified_author,
           case when i.person is not null then i.person end as person from events e
           left join identities i on i.room=e.room and e.author=i.id""",
        '''create view if not exists reply_candidates as select * from context_events where eligible=1''',
        '''create trigger if not exists review_guard before insert on event_review
           when new.original_id is not null and not exists(select 1 from events a join events b
             on a.room=b.room and a.direction=b.direction where a.id=new.event_id and b.id=new.original_id)
           begin select raise(abort,'review target must be in the same conversation'); end''',
        '''create trigger if not exists reject_old_append before insert on events
           when new.raw_line is not null and new.source='snapshot' and new.raw_body is null
           begin select raise(abort,'obsolete desktop writer: use Timeline'); end''',
    ):
        db.execute(sql)
    db.execute("""create trigger if not exists review_update_guard before update on event_review
        when new.original_id is not null and not exists(select 1 from events a join events b
        on a.room=b.room and a.direction=b.direction where a.id=new.event_id and b.id=new.original_id)
        begin select raise(abort,'review target must be in the same conversation'); end""")
    for op in ('insert','update','delete'):
        db.execute(f'''create trigger if not exists refresh_review_{op} after {op} on event_review
            begin insert or replace into sync_state(key,value) values('history_version','review-'||random()); end''')


def revert_attribution(db, event_id=None, room=None, evidence_prefix=None, reason='manual_revert'):
    """Safely undo _bind_sender mappings using attribution_history without losing audit trail."""
    install(db)
    q = """select h.event_id, h.original_author, h.new_author, h.evidence
           from attribution_history h join events e on e.id=h.event_id
           where e.author=h.new_author"""
    args = []
    if event_id is not None:
        q += " and h.event_id=?"
        args.append(event_id)
    if room is not None:
        q += " and e.room=?"
        args.append(room)
    if evidence_prefix:
        q += " and h.evidence like ?"
        args.append(evidence_prefix + '%')
    q += " order by h.observed_at desc, h.event_id desc"
    reverted = 0
    for eid, orig_author, new_author, ev in db.execute(q, args).fetchall():
        db.execute("update events set author=? where id=? and author=?", (orig_author, eid, new_author))
        db.execute(
            "insert into attribution_reversals(event_id,reverted_author,restored_author,reason) values(?,?,?,?)",
            (eid, new_author, orig_author, f"{reason}:{ev}"),
        )
        db.execute("delete from attribution_history where event_id=? and new_author=?", (eid, new_author))
        reverted += 1
    return reverted


def repeated_runs(rows, minimum=4):
    # Index the first two rows, then extend only non-overlapping runs with no conflicting evidence.
    starts=collections.defaultdict(list)
    def compatible(a,b):
        return (a[1:3]==b[1:3] and all(not x or not y or x==y for x,y in zip(a[3:],b[3:])))
    for j in range(len(rows)-1):
        key=(rows[j][1:3],rows[j+1][1:3])
        for i in starts[key]:
            if j-i<minimum or (i and compatible(rows[i-1],rows[j-1])):continue
            n=0
            while i+n<j and j+n<len(rows) and compatible(rows[i+n],rows[j+n]):n+=1
            if n>=minimum and len({r[2] for r in rows[j:j+n]})>=3:
                yield i,j,n
        starts[key].append(j)


def _snapshot_bridge_note(db, rid, orig_start_body, dup_prev_body):
    """Check if a saved snapshot directly proves dup_prev_body preceded orig_start_body (out-of-order scroll replay)."""
    if not orig_start_body or not dup_prev_body:
        return ''
    for sid, batch in db.execute("select id,batch from snapshots where room=? and status='saved'", (rid,)):
        try:
            items = [r[3] for r in json.loads(batch) if r and len(r) >= 4 and r[1] in ('self', 'other')]
        except (ValueError, TypeError):
            continue
        for idx in range(len(items) - 1):
            if items[idx] == dup_prev_body and items[idx + 1] == orig_start_body:
                return f'; scroll_replay_bridge=snapshot#{sid}'
    return ''


def audit(db):
    install(db)
    for rid, in db.execute('select id from conversations'):
        rows=db.execute('''select e.id,e.direction,e.body,e.sent_at,e.message_key,
            case when i.sender_type!='unknown' then i.stable_id end
            from events e left join identities i on i.id=e.author where e.room=?
            and e.position is not null order by e.position,e.id''',(rid,)).fetchall()
        for i,j,n in repeated_runs(rows):
            bridge = _snapshot_bridge_note(db, rid, rows[i][2], rows[j - 1][2] if j > 0 else '')
            ev_text = f'same direction + text; run={n}; no unique source id{bridge}'
            for a,b in zip(rows[i:i+n],rows[j:j+n]):
                existing = db.execute('select kind,evidence from event_review where event_id=?', (b[0],)).fetchone()
                if existing is None:
                    db.execute('insert or ignore into event_review(event_id,kind,original_id,evidence) values(?,?,?,?)',
                               (b[0],'sequence_review',a[0],ev_text))
                elif existing[0] == 'sequence_review' and bridge and bridge not in (existing[1] or ''):
                    db.execute('update event_review set evidence=? where event_id=? and kind=?',
                               (existing[1] + bridge, b[0], 'sequence_review'))
        # Recover only unique sequence associations; never mislabel retrospective links as capture provenance.
        for sid,batch in db.execute('select id,batch from snapshots where room=?',(rid,)):
            items=[(k,r) for k,r in enumerate(json.loads(batch)) if r[1] in ('self','other')]
            if len(items)<2:continue
            hits=[p for p in range(len(rows)-len(items)+1) if all(
                rows[p+k][1:3]==(r[1],r[3]) and (not r[0] or rows[p+k][4]==r[0]) and
                (not r[4] or not rows[p+k][3] or r[4]==rows[p+k][3]) for k,(_,r) in enumerate(items))]
            if len(hits)==1:
                db.executemany('insert or ignore into capture_links values(?,?,?,?)',
                    [(sid,rows[hits[0]+k][0],idx,'retrospective_sequence') for k,(idx,r) in enumerate(items)])
    for eid,body in db.execute('''select id,body from events where raw_line is not null and source='snapshot'
            and message_key is null and sent_at is null and not exists(select 1 from capture_links where event_id=events.id)'''):
        if re.fullmatch(r'\d+条回复|已读|未读|已送达|复制|转发|撤回|回复',body):
            db.execute('insert or ignore into event_review(event_id,kind,evidence) values(?,?,?)',
                       (eid,'control_review','legacy desktop only; missing AX role; review, not confirmed'))
    # 早期无 message_key 快照误把纯时间分隔线/通话系统状态写入 events：只标 control_review 隔离，不删除原始记录。
    legacy_time_re = re.compile(r'^(?:\d{4}年)?\d{1,2}月\d{1,2}日(?:\s*(?:上午|下午)?\s*\d{1,2}:\d{2})?$')
    legacy_sys_re = re.compile(r'^(?:对方无应答|对方已取消|通话已取消|未接听|已取消|已拒绝)$')
    for eid,body in db.execute('''select id,body from events where source='snapshot'
            and message_key is null and sent_at is null'''):
        t = str(body or '').strip()
        if legacy_time_re.fullmatch(t):
            db.execute('insert or ignore into event_review(event_id,kind,evidence) values(?,?,?)',
                       (eid,'control_review','legacy unkeyed time divider stored as event; quarantined without deletion'))
        elif legacy_sys_re.fullmatch(t):
            db.execute('insert or ignore into event_review(event_id,kind,evidence) values(?,?,?)',
                       (eid,'control_review','legacy unkeyed call/system notice stored as event; quarantined without deletion'))
