"""Verify a loaded unread suffix and its stored predecessor without scrolling."""
import json
import subprocess
import time
from pathlib import Path

import auto_sync
from sidebar_evidence import preview_relation


def read_overlap(keys):
    reader=Path(__file__).with_name('passive_overlap')
    try:
        result=subprocess.run([str(reader)],input=json.dumps(keys).encode(),capture_output=True,timeout=5)
        if result.returncode==0:
            return json.loads(result.stdout)
    except (OSError,subprocess.TimeoutExpired,ValueError):
        pass
    return None


def _boundary(db,rid,title,rows):
    import account_guard as _ag
    acct = _ag.resolve_db_account_id(db)
    pending=db.execute('SELECT batch,status,reason FROM pending_work WHERE room=?',(rid,)).fetchall()
    if (len(pending)!=1 or tuple(pending[0][1:])!=('waiting_anchor','no_unique_historical_overlap')
            or json.loads(pending[0][0])!=rows):
        return None
    batches=db.execute('''SELECT b.id,b.expected_incoming_count,a.message_key,a.direction,a.body,c.kind
        FROM session_sync_batches b JOIN conversations c ON c.id=b.room_id
        JOIN session_sync_tasks s ON s.id=b.task_id AND s.room_id=c.id AND s.source='session_list'
        JOIN context_events a ON a.id=b.baseline_event_id AND a.room=c.id
          AND a.message_key=b.baseline_message_key AND a.position=b.baseline_position
        WHERE c.id=? AND c.title=? AND c.kind IN ('direct','group') AND c.platform='dingtalk' AND c.account_id=?
          AND c.identity_status IN ('confirmed','inferred') AND b.history_isolated=0
          AND b.superseded_by_batch_id IS NULL AND b.integrity_status!='complete_verified'
          AND b.expected_incoming_count=b.peak_unread_count AND b.expected_incoming_count>0
          AND s.awaiting_new_event=1 AND s.last_confirmed_event_id=a.id AND s.preview_hash=b.latest_preview_hash
          AND NOT EXISTS (SELECT 1 FROM context_events e WHERE e.room=c.id AND e.position>a.position)
          AND NOT EXISTS (SELECT 1 FROM conversations x WHERE x.title=c.title AND x.id!=c.id)
          AND NOT EXISTS (SELECT 1 FROM sync_gaps g WHERE g.room=c.id AND g.state!='resolved'
              AND (g.last_trusted_event_id IS NOT a.id OR g.last_trusted_position IS NOT a.position
                   OR g.last_trusted_key IS NOT a.message_key))''',
        (rid,title,acct)).fetchall()
    if len(batches)!=1 or not len(rows)<=batches[0][1]<=30 or not batches[0][2]:
        return None
    group=batches[0][5]=='group'
    if group or len(rows)<batches[0][1]:
        # A badge alone cannot identify the last bubble or its author.
        peak=db.execute('''SELECT m.preview_text,m.is_truncated FROM session_sync_batches b
                JOIN session_sync_tasks s ON s.id=b.task_id
                JOIN multichannel_candidates m ON m.room_id=b.room_id AND m.platform='dingtalk'
                    AND m.channel='session_list' AND m.unread_hint=b.peak_unread_count
                    AND m.baseline_max_event_id=b.baseline_event_id AND m.baseline_max_position=b.baseline_position
                WHERE b.id=? AND b.is_initial_sync=0 AND b.verified_incoming_count=0
                  AND s.unread IN (0,b.peak_unread_count) AND s.preview_text=m.preview_text AND s.title=b.title
                  AND m.matched_event_id IS NULL
                  AND m.status='WAITING_FULL_BODY' AND json_valid(m.source_evidences_json)
                  AND json_extract(m.source_evidences_json,'$[0].preview_format')='sidebar_raw_v1'
                  AND json_extract(m.source_evidences_json,'$[0].channel')=m.channel
                  AND json_extract(m.source_evidences_json,'$[0].unread_hint')=m.unread_hint
                  AND json_extract(m.source_evidences_json,'$[0].source_key') LIKE 'session:'||s.id||':%'
                  AND m.candidate_id='MCC-list-'||m.room_id||'-'||json_extract(m.source_evidences_json,'$[0].source_key')
                  AND (SELECT count(*) FROM events e WHERE e.message_key=b.baseline_message_key)=1
                GROUP BY b.id HAVING count(*)=1''',(batches[0][0],)).fetchone()
        if not peak or peak[1] or not preview_relation(peak[0],rows[-1][3],rows[-1][2] if group else None):
            return None
    return tuple(batches[0][:5])


def _group_proof(db,batch,rows,evidence):
    inherited={}
    # Check each available ordinal against its own named bubble, never the
    # previous speaker or a body-to-author dictionary.
    for r,e in zip(rows,evidence):
        if (not isinstance(r[2],str) or not r[2].strip() or r[2]=='身份未确认'
                or e.get('sender')!=r[2] or e.get('sender_type') not in ('human','bot')
                or e.get('sender_source') not in ('header_name','header_bot','group_inherited')
                or (e.get('sender_source')=='group_inherited' and not e.get('inherited_group'))):
            return False
        gid=e.get('bubble_group')
        speaker=(r[2],e['sender_type'])
        if e['sender_source']=='group_inherited':
            if not gid or e['inherited_group']!=gid or inherited.get(gid)!=speaker:
                return False
        elif gid:
            inherited[gid]=speaker
    hints=db.execute('''SELECT m.unread_hint,m.preview_text,m.sender_candidate
        FROM session_sync_batches b JOIN multichannel_candidates m ON m.room_id=b.room_id
        WHERE b.id=? AND m.platform='dingtalk' AND m.channel='session_list'
          AND m.baseline_max_event_id=b.baseline_event_id AND m.baseline_max_position=b.baseline_position
          AND m.unread_hint>0 AND m.status='WAITING_FULL_BODY' AND json_valid(m.source_evidences_json)
          AND json_extract(m.source_evidences_json,'$[0].source_key') LIKE 'session:'||b.task_id||':%' ''',
        (batch,)).fetchall()
    for ordinal,text,sender in hints:
        if not 1<=ordinal<=len(rows):
            return False
        r=rows[ordinal-1]
        if (sender and sender!=r[2]) or not preview_relation(text,r[3],r[2]):
            return False
    return any(n==len(rows) for n,_,_ in hints)


def _fresh_main_window(h):
    return (h.get('window_bound') and h.get('window_number') and h.get('dingtalk_pid')
            and h.get('chat_window_count')==1 and not h.get('independent_windows_read')
            and h.get('window_mode_7') in ('background_occluded','background_visible','foreground_visible')
            and 0<=time.time()-(h.get('_live_account_read_at') or 0)<6)


def _new_keys(db,keys):
    return (len(set(keys))==len(keys) and not db.execute(
        'SELECT 1 FROM events WHERE message_key IN (%s) LIMIT 1' % ','.join('?'*(len(keys)-1)),keys[1:]).fetchone())


def try_overlap(store,h,page,metadata,*,scrolling,window_ok):
    import account_guard as _ag
    db=store.db
    rid=h.get('active_room_id')
    title,rows=page
    cursor=metadata.get('scroll_cursor')
    h.pop('passive_overlap_block',None)
    if (not rid or not h.get('storage_ok') or not h.get('session_verified') or not h.get('live_account_verified')
            or not h.get('account_verified') or h.get('account_id')!=_ag.resolve_db_account_id(db)
            or h.get('user_typing') or h.get('ime_composing') or h.get('auto_sync_paused')
            or not 1<=len(rows)<=30 or (cursor is not None and not 0.92<=cursor<=1)
            or any(not isinstance(r,list) or len(r)!=5 or not isinstance(r[0],str) or not r[0]
                   or r[1]!='other' or not isinstance(r[3],str) or not r[3].strip() for r in rows)
            or scrolling() or auto_sync.get_sync_config(db).get('paused')):
        return False
    def passive():
        policy=db.execute('SELECT background_mode FROM background_op_policies').fetchall()
        return len(policy)==1 and policy[0][0]=='zero_interference'
    if not passive():
        return False
    boundary=_boundary(db,rid,title,rows)
    if not boundary:
        h['passive_overlap_block']='boundary_or_preview_unverified'
        return False
    batch,count,key,direction,body=boundary
    group=db.execute('SELECT kind FROM conversations WHERE id=?',(rid,)).fetchone()[0]=='group'
    if group and (metadata.get('room_meta') or {}).get('room_kind_hint')=='direct':
        return False
    missing=count-len(rows)
    double_check=missing or group
    keys=[key]+[r[0] for r in rows]
    if not _new_keys(db,keys) or (double_check and (not _fresh_main_window(h) or not window_ok())):
        return False
    request=[key]+[None]*missing+keys[1:]
    observed=read_overlap(request)
    if not isinstance(observed,list) or len(observed)!=3 or observed[0]!=title:
        h['passive_overlap_block']='loaded_window_incomplete_or_changed'
        return False
    _,extended,ev=observed
    if (not isinstance(extended,list) or len(extended)!=count+1 or extended[missing+1:]!=rows
            or any(not isinstance(r,list) or len(r)!=5 or not isinstance(r[0],str) or not r[0]
                   or not isinstance(r[3],str) or not r[3].strip() for r in extended)
            or any(r[1]!='other' for r in extended[1:])
            or (extended[0][0],extended[0][1],extended[0][3])!=(key,direction,body)
            or not isinstance(ev,list) or len(ev)!=len(extended)
            or any(not isinstance(e,dict) or e.get('key')!=r[0] or e.get('direction')!=r[1]
                   or e.get('path')!='structured' or e.get('body_incomplete') is not False or e.get('clipped') is not False
                   for e,r in zip(ev,extended))):
        return False
    # Keys above the viewport were not independently seen by the normal reader.
    # Require a second, unchanged live observation, never a DB or preview splice.
    if double_check and (not _new_keys(db,[r[0] for r in extended]) or not window_ok() or scrolling()
                    or not passive() or auto_sync.get_sync_config(db).get('paused')
                    or not _fresh_main_window(h) or read_overlap(request)!=observed):
        return False
    if (not window_ok() or scrolling() or not passive() or auto_sync.get_sync_config(db).get('paused')
            or (double_check and (not _fresh_main_window(h) or not _new_keys(db,[r[0] for r in extended])))
            or (group and not _group_proof(db,batch,extended[1:],ev[1:]))
            or _boundary(db,rid,title,rows)!=boundary):
        return False
    # The ordinary history writer still checks identity, stable keys and overlap.
    store.put(title,extended,evidence=ev,room_meta=metadata.get('room_meta'),
              mode='history',expected_room_id=rid)
    if db.execute('SELECT 1 FROM pending_work WHERE room=?',(rid,)).fetchone():
        return False
    saved=db.execute('''SELECT message_key,direction,body FROM context_events WHERE room=?
            ORDER BY position DESC,id DESC LIMIT ?''',(rid,count+1)).fetchall()
    if [tuple(r) for r in reversed(saved)]!=[(r[0],r[1],r[3]) for r in extended]:
        return False
    return extended
