"""Verify a stale unread badge echoed on a confirmed outgoing bubble."""
import json,sqlite3

def post_echo(db,bid,rid,base,expected,count=1):
    """The first reply after a completed self echo starts at old+1, not old."""
    if not base or not 1<=count<expected<=32:
        return None
    try:
        from auto_sync import _continuous_bubbles
        old=expected-count
        row=db.execute('''SELECT b.latest_unread_count,b.unread_history_json,b.room_hash,
            b.latest_preview_hash,p.id,p.integrity_evidence_json,p.latest_preview_hash,
            p.baseline_event_id,b.baseline_position,p.latest_preview_text,b.latest_preview_text,
            b.baseline_message_key,p.baseline_message_key
            FROM session_sync_batches b JOIN conversations c ON c.id=b.room_id
            JOIN session_sync_batches p ON p.id=(SELECT max(id) FROM session_sync_batches
                WHERE room_id=b.room_id AND id<b.id AND superseded_by_batch_id IS NULL)
            WHERE b.id=? AND b.room_id=? AND b.baseline_event_id=? AND c.kind='direct'
              AND c.platform='dingtalk' AND c.title=b.title AND b.title=p.title AND b.room_hash=p.room_hash
              AND b.task_id=p.task_id AND b.history_isolated=0 AND b.superseded_by_batch_id IS NULL
              AND b.first_unread_count=? AND b.peak_unread_count=?
              AND p.latest_unread_count=? AND p.peak_unread_count=p.latest_unread_count
              AND p.batch_state='completed' AND p.integrity_status='complete_verified' AND p.has_gap=0
              AND p.fetched_self_count=1 AND p.fetched_other_count=0 AND p.verified_incoming_count=0
              AND p.baseline_position+1=b.baseline_position AND p.tail_preview_matched=1
              AND p.baseline_bridge_verified=1 AND p.history_isolated=0
              AND NOT EXISTS(SELECT 1 FROM sync_gaps WHERE room=c.id AND state!='resolved')
              AND NOT EXISTS(SELECT 1 FROM pending_work WHERE room=c.id)''',(bid,rid,base,old+1,expected,old)).fetchone()
        if not row:return None
        latest,raw,rhash,new_hash,prev,proof,self_hash,trigger,pos,self_body,new_body,self_key,trigger_key=row
        steps=json.loads(raw)
        if latest not in (0,expected) or [s['unread'] for s in steps]!=list(range(old+1,expected+1))+([] if latest else [0]):
            return None
        echo=json.loads(proof)['confirmed_chain']
        if (echo['self_event'],echo['tail'],echo['carried'],echo['new'])!=(base,base,old,0):return None
        if not db.execute('''SELECT 1 FROM real_send_receipts r JOIN context_events se ON se.id=r.self_event_id AND se.room=r.room_id
                WHERE r.id=? AND r.room_id=? AND r.self_event_id=?
                AND ((r.platform_message_key!='' AND r.platform_message_key=?)
                     OR (r.platform_message_key='' AND ?=printf('local-ax:%d:%d',r.room_id,r.self_event_id) AND se.source='snapshot'
                         AND NOT EXISTS(SELECT 1 FROM real_send_receipts o WHERE o.id!=r.id AND o.is_simulated=0 AND o.self_event_id=r.self_event_id)))
                AND json_extract(r.trigger_event_ids_json,'$[#-1]')=?
                AND r.is_simulated=0 AND r.anomaly=0 AND r.needs_manual_check=0 AND r.submitted_at_ts IS NOT NULL
                AND r.reply_kind='scoped_ack' AND r.room_kind='direct' AND r.final_status IN ('CONFIRMED_LOCAL','DELIVERED')''',
                (echo['receipt'],rid,base,self_key,self_key,trigger)).fetchone():return None
        events=db.execute('''SELECT id,position,direction,body,message_key,author,unixepoch(captured_at)
            FROM context_events WHERE room=? AND position>=? ORDER BY position,id LIMIT ?''',(rid,pos-1,count+3)).fetchall()
        if (len(events)!=count+2 or [r[0] for r in events[:2]]!=[trigger,base] or not events[0][5]
                or events[0][4]!=trigger_key or events[1][4]!=self_key
                or events[1][3]!=self_body or events[-1][3]!=new_body):return None
        previews=db.execute('''SELECT id,linked_event_id,unread,status,preview_hash,preview_hint,unixepoch(first_seen),room_hash
            FROM discovery_messages WHERE room_id=? AND source='session_list' AND id>=? ORDER BY id LIMIT ?''',
            (rid,echo['current_preview'],count+2)).fetchall()
        if len(previews)!=count+1:return None
        a,b=previews[0],previews[-1]
        # An upsert can detach the outgoing sidebar row. Its original link must be
        # independently witnessed by the saved batch, receipt, capture and candidate.
        if (a[0]!=echo['current_preview'] or a[1] not in (None,base) or a[2]!=old or a[3]!='superseded'
                or a[4]!=self_hash or a[5]!=self_body or a[7]!=rhash or abs(a[6]-events[1][6])>8
                or b[2]!=latest or b[3] not in ('matched','inserted') or b[4]!=new_hash):return None
        pages=[echo['previous_snapshot'],echo['current_snapshot']]
        for k,(e,p) in enumerate(zip(events[2:],previews[1:])):
            if (e[5]!=events[0][5] or p[1]!=e[0] or p[5]!=e[3] or p[7]!=rhash or abs(p[6]-e[6])>8
                    or abs(steps[k]['at']-e[6])>8 or (count>1 and steps[k]['preview_hash']!=p[4])
                    or (k<count-1 and (p[2]!=old+k+1 or p[3]!='superseded'))):return None
            pages.append(db.execute('SELECT min(snapshot_id) FROM capture_links WHERE event_id=?',(e[0],)).fetchone()[0])
        if any(y<=x for x,y in zip(pages,pages[1:])):return None
        for n,(eid,position,direction,body,key,author,stamp) in enumerate(events):
            if (position!=pos+n-1 or direction!=('self' if n==1 else 'other') or not key or not body
                    or db.execute('SELECT count(*) FROM events WHERE message_key=?',(key,)).fetchone()[0]!=1):return None
            links=db.execute('''SELECT l.event_id,l.row_index FROM capture_links l JOIN snapshots s ON s.id=l.snapshot_id
                WHERE s.id=? AND s.room=? AND s.status='saved' ORDER BY l.row_index DESC LIMIT 2''',(pages[n],rid)).fetchall()
            if not links or links[0][0]!=eid or n and (len(links)!=2 or links[1][0]!=events[n-1][0]
                    or not _continuous_bubbles(db,pages[n],links[::-1])):return None
            if n and not db.execute('''SELECT 1 FROM multichannel_candidates WHERE room_id=? AND channel='session_list'
                    AND baseline_max_event_id IN (?,?) AND unread_hint=? AND preview_text=? AND is_truncated=0
                    AND abs(detected_at-?)<=8''',(rid,eid,events[n-1][0] if count>1 and n>1 else eid,old+n-1,body,stamp)).fetchone():return None
        return dict(previous_batch=prev,receipt=echo['receipt'],carried=old,new=count,
                    previous_snapshot=pages[1],current_snapshot=pages[-1],current_preview=b[0],
                    tail=events[-1][0],self_event=base,post_echo=True,badge_cleared=latest==0)
    except (ValueError,IndexError,TypeError,KeyError,sqlite3.Error):return None

def proof(db,bid,rid,base,expected,incoming):
    if not base or not 0<incoming<expected<=32:return None
    try:
        batch=db.execute('''SELECT b.unread_history_json,b.task_id,p.id,p.integrity_evidence_json,b.latest_preview_text
            FROM session_sync_batches b JOIN session_sync_batches p ON p.id=(SELECT max(id) FROM session_sync_batches
              WHERE id<b.id AND room_id=b.room_id AND task_id=b.task_id AND superseded_by_batch_id IS NULL)
            WHERE b.id=? AND b.room_id=? AND b.baseline_event_id=? AND b.first_unread_count=? AND b.latest_unread_count=0
            AND b.peak_unread_count=? AND p.batch_state='completed' AND p.integrity_status='complete_verified'
            AND p.latest_unread_count=b.first_unread_count AND p.tail_preview_matched=1 AND p.baseline_bridge_verified=1
            AND p.baseline_position+p.verified_incoming_count=b.baseline_position''',(bid,rid,base,expected,expected)).fetchone()
        if not batch:return None
        hist=json.loads(batch[0]); prior=json.loads(batch[3])['badge_carry']
        if len(hist)<2 or hist[0]['unread']!=expected or any(z['unread']!=0 for z in hist[1:]) or prior['carried']+prior['new']!=expected:return None
        seq=db.execute('''SELECT id,direction,body,position,message_key,author,unixepoch(captured_at) FROM context_events
            WHERE room=? AND position>=(SELECT position FROM context_events WHERE id=? AND room=?) ORDER BY position,id''',(rid,base,rid)).fetchall()
        if len(seq)!=incoming+2 or seq[0][0]!=base or seq[-1][2]!=batch[4]:return None
        if [x[1] for x in seq]!=['other','self']+['other']*incoming or len({x[5] for x in seq if x[1]=='other'})!=1:return None
        if abs(hist[0]['at']-seq[1][6])>5 or hist[1]['at']>=seq[2][6]:return None
        receipt=db.execute('''SELECT r.id FROM real_send_receipts r JOIN context_events se ON se.id=r.self_event_id AND se.room=r.room_id
            WHERE r.room_id=? AND r.self_event_id=?
            AND ((r.platform_message_key!='' AND r.platform_message_key=?)
                 OR (r.platform_message_key='' AND ?=printf('local-ax:%d:%d',r.room_id,r.self_event_id) AND se.source='snapshot'
                     AND NOT EXISTS(SELECT 1 FROM real_send_receipts o WHERE o.id!=r.id AND o.is_simulated=0 AND o.self_event_id=r.self_event_id)))
            AND r.is_simulated=0 AND r.final_status IN ('CONFIRMED_LOCAL','DELIVERED') AND r.anomaly=0 AND r.needs_manual_check=0
            AND json_extract(r.trigger_event_ids_json,'$[#-1]')=?''',(rid,seq[1][0],seq[1][4],seq[1][4],base)).fetchone()
        if not receipt:return None
        previews=db.execute('''SELECT id,linked_event_id FROM discovery_messages WHERE room_id=? AND id>=? ORDER BY id''',(rid,prior['current_preview'])).fetchall()
        if [r[1] for r in previews]!=[x[0] for x in seq]:return None
        pages=[]
        for n,(eid,direction,body,pos,key,author,cap) in enumerate(seq):
            if not key or pos!=seq[0][3]+n or db.execute('SELECT count(*) FROM events WHERE message_key=?',(key,)).fetchone()[0]!=1:return None
            sid=db.execute('SELECT min(snapshot_id) FROM capture_links WHERE event_id=?',(eid,)).fetchone()[0]
            if n==0 and sid!=prior['current_snapshot']:return None
            if not sid or (pages and sid<=pages[-1]):return None
            links=[x[0] for x in db.execute('''SELECT l.event_id FROM capture_links l JOIN snapshots s ON s.id=l.snapshot_id
                WHERE s.id=? AND s.room=? AND s.status='saved' ORDER BY l.row_index''',(sid,rid))]
            if links[-n-1:]!=[x[0] for x in seq[:n+1]]:return None
            pages.append(sid)
            if n and not db.execute('''SELECT 1 FROM multichannel_candidates WHERE room_id=? AND channel='session_list'
                AND baseline_max_event_id=? AND unread_hint=? AND preview_text=? AND abs(detected_at-?)<=8 AND is_truncated=0''',
                (rid,eid,expected if n==1 else 0,body,cap)).fetchone():return None
        return dict(previous_batch=batch[2],receipt=receipt[0],snapshots=pages,old_badge=expected,new_incoming=incoming)
    except (ValueError,IndexError,TypeError,KeyError,sqlite3.Error):return None


def _initial_carry(db,bid,rid,prior,trigger):
    # The first complete incoming page after a badge reset has no previous carry.
    anchors=db.execute('''SELECT d.id,p.verified_incoming_count,
          (SELECT min(snapshot_id) FROM capture_links WHERE event_id=e.id)
        FROM session_sync_batches p JOIN session_sync_batches b ON b.id=? AND b.room_id=p.room_id
        JOIN conversations c ON c.id=p.room_id AND c.title=p.title AND c.platform='dingtalk' AND c.kind='direct'
        JOIN context_events e ON e.id=? AND e.room=p.room_id AND e.direction='other' AND e.source='snapshot'
        JOIN discovery_messages d ON d.linked_event_id=e.id AND d.room_id=e.room AND d.source='session_list'
        WHERE p.id=? AND p.room_id=? AND b.task_id=p.task_id AND b.room_hash=p.room_hash AND b.title=p.title
          AND b.history_isolated=0 AND p.history_isolated=0 AND p.is_initial_sync=0 AND p.history_backfill_count=0
          AND p.batch_state='completed' AND p.integrity_status='complete_verified' AND p.has_gap=0
          AND p.baseline_bridge_verified=1 AND p.tail_preview_matched=1 AND p.fetched_self_count=0
          AND p.latest_unread_count>0 AND p.latest_unread_count=p.expected_incoming_count
          AND p.peak_unread_count=p.latest_unread_count AND p.verified_incoming_count=p.latest_unread_count
          AND p.fetched_other_count=p.verified_incoming_count AND p.baseline_position+p.verified_incoming_count=e.position
          AND p.latest_preview_text=e.body AND d.preview_norm=e.body AND d.unread=p.latest_unread_count
          AND d.room_hash=p.room_hash AND d.preview_hash=p.latest_preview_hash AND d.matched_at IS NOT NULL
          AND NOT EXISTS(SELECT 1 FROM pending_work WHERE room=p.room_id) LIMIT 2''',(bid,trigger,prior,rid)).fetchall()
    if len(anchors)!=1:return None
    preview,count,sid=anchors[0]
    if not db.execute('''SELECT 1 FROM snapshots s JOIN capture_links l ON l.snapshot_id=s.id
        WHERE s.id=? AND s.room=? AND s.status='saved' AND l.event_id=?
          AND l.row_index=(SELECT max(row_index) FROM capture_links WHERE snapshot_id=s.id)''',
        (sid,rid,trigger)).fetchone():return None
    return dict(carried=0,new=count,current_preview=preview,current_snapshot=sid)


def confirmed_chain(db,bid,rid,base,expected):
    """Prove the retained unread count across a confirmed self echo and sidebar re-key."""
    if not base or not 0<expected<=32:return None
    try:
        receipt=db.execute('''SELECT r.id,e.id,e.position,json_extract(r.trigger_event_ids_json,'$[#-1]')
          FROM real_send_receipts r JOIN context_events e ON e.id=r.self_event_id AND e.room=r.room_id
          JOIN conversations c ON c.id=e.room AND c.kind='direct'
          WHERE r.room_id=? AND r.is_simulated=0 AND r.reply_kind='scoped_ack' AND r.room_kind='direct'
          AND r.final_status IN ('CONFIRMED_LOCAL','DELIVERED') AND r.anomaly=0 AND r.needs_manual_check=0
          AND r.submitted_at_ts IS NOT NULL
          AND ((r.platform_message_key!='' AND r.platform_message_key=e.message_key)
               OR (r.platform_message_key='' AND e.message_key=printf('local-ax:%d:%d',e.room,e.id) AND e.source='snapshot'
                   AND NOT EXISTS(SELECT 1 FROM real_send_receipts o WHERE o.id!=r.id AND o.is_simulated=0 AND o.self_event_id=e.id)))
          AND e.direction='self'
          ORDER BY r.id DESC LIMIT 1''',(rid,)).fetchone()
        if not receipt:return None
        rec,eid,pos,trigger=receipt
        if base not in (eid,trigger):return None
        seq=db.execute('''SELECT id,position,direction,body,message_key,author,unixepoch(captured_at)
          FROM context_events WHERE room=? AND position>=? ORDER BY position,id LIMIT 35''',(rid,pos-1)).fetchall()
        if not 2<=len(seq)<=34 or [r[0] for r in seq[:2]]!=[trigger,eid]:return None
        if any(r[1]!=pos-1+n or r[2]!=('self' if n==1 else 'other') or (n!=1 and r[5]!=seq[0][5]) or not r[3] or not r[4] for n,r in enumerate(seq)):return None
        if db.execute("SELECT 1 FROM sync_gaps WHERE room=? AND state!='resolved'",(rid,)).fetchone():return None
        prior=db.execute('''SELECT id,latest_unread_count,baseline_position,verified_incoming_count,integrity_evidence_json
          FROM session_sync_batches WHERE room_id=? AND id<? AND superseded_by_batch_id IS NULL
          AND baseline_position<? ORDER BY id DESC LIMIT 1''',(rid,bid,pos-1)).fetchone()
        if not prior or prior[2]+prior[3]!=pos-1 or not 0<prior[1]<=32:return None
        if not db.execute("SELECT 1 FROM session_sync_batches WHERE id=? AND batch_state='completed' AND integrity_status='complete_verified' AND has_gap=0 AND baseline_bridge_verified=1 AND tail_preview_matched=1",(prior[0],)).fetchone():return None
        old=prior[1];ev=json.loads(prior[4]);carry=ev.get('badge_carry') or ev.get('confirmed_chain')
        if 'badge_carry' not in ev and 'confirmed_chain' not in ev:
            carry=_initial_carry(db,bid,rid,prior[0],trigger)
        if not carry or carry['carried']+carry['new']!=old or carry['new']!=prior[3]:return None
        previews=db.execute('''SELECT id,linked_event_id,unread,preview_norm,preview_time,preview_hash FROM discovery_messages
          WHERE room_id=? AND id>=? ORDER BY id''',(rid,carry['current_preview'])).fetchall()
        if len(previews)<len(seq) or previews[1][1]!=eid:return None
        # Only duplicate self previews with the exact same time, text and count may be collapsed.
        while len(previews)>2 and previews[2][1] in (None,eid) and previews[2][2:]==previews[1][2:] and previews[1][4] and previews[1][5]:previews.pop(2)
        if len(previews)!=len(seq):return None
        pages=[]
        for n,(event,preview) in enumerate(zip(seq,previews)):
            ident,_,_,body,key,_,stamp=event
            if preview[1]!=ident or preview[2]!=old+max(0,n-1) or preview[3]!=body:return None
            if db.execute('SELECT count(*) FROM events WHERE message_key=?',(key,)).fetchone()[0]!=1:return None
            sid=carry['current_snapshot'] if n==0 else db.execute('SELECT min(snapshot_id) FROM capture_links WHERE event_id=?',(ident,)).fetchone()[0]
            if not sid or pages and sid<=pages[-1]:return None
            links=db.execute('''SELECT l.event_id FROM capture_links l JOIN snapshots s ON s.id=l.snapshot_id
                WHERE s.id=? AND s.room=? AND s.status='saved' ORDER BY l.row_index DESC LIMIT 2''',(sid,rid)).fetchall()
            if not links or links[0][0]!=ident or n and (len(links)!=2 or links[1][0]!=seq[n-1][0]):return None
            pages.append(sid)
            if n and not db.execute('''SELECT 1 FROM multichannel_candidates WHERE room_id=? AND channel='session_list'
                AND baseline_max_event_id=? AND unread_hint=? AND preview_text=? AND abs(detected_at-?)<=8 AND is_truncated=0''',(rid,ident,preview[2],body,stamp)).fetchone():return None
        batches=db.execute('''SELECT id,baseline_event_id,first_unread_count,latest_unread_count,peak_unread_count,latest_preview_text,unread_history_json
          FROM session_sync_batches WHERE room_id=? AND id>? AND superseded_by_batch_id IS NULL ORDER BY id''',(rid,prior[0])).fetchall()
        if len(batches) not in (1,2) or batches[0][1]!=trigger or len(batches)==2 and batches[1][1]!=eid:return None
        result=None
        for index,b in enumerate(batches):
            end=1 if index==0 and len(batches)==2 else len(seq)-1
            final=old+end-1
            if b[2:5]!=(old,final,final) or b[5]!=seq[end][3]:return None
            history=json.loads(b[6])
            if [v['unread'] for v in history]!=list(range(old,final+1)):return None
            if not index and abs(history[0]['at']-seq[1][6])>8:return None
            if b[0]==bid and b[1]==base and final==expected:
                result=dict(previous_batch=prior[0],receipt=rec,carried=old,new=end-1,previous_snapshot=pages[index],current_snapshot=pages[end],current_preview=previews[end][0],tail=seq[end][0],self_event=eid)
        return result
    except (ValueError,IndexError,TypeError,KeyError,sqlite3.Error):return None
