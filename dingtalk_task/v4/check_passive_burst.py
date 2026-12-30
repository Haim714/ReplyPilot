"""Read-only coverage check: never starts a probe, selects a chat or prints message data."""
import argparse
import json
import sqlite3
import time
from contextlib import closing

import config
from sidebar_evidence import RAW_FORMAT, verified_list_waves


def unopened_wave(db,health,anchor,after_hint,expected=10):
    """Count distinct list ordinals at the original boundary, before any window merge."""
    boundary=db.execute('SELECT room,position FROM context_events WHERE id=? AND message_key!=""',
                        (anchor,)).fetchone()
    if not boundary:
        return {'state':'unknown_anchor'}
    room,pos=boundary
    waves=db.execute('''SELECT b.id,b.task_id,b.peak_unread_count,b.latest_unread_count,
               b.verified_incoming_count,b.integrity_status FROM session_sync_batches b
        WHERE b.room_id=? AND b.baseline_event_id=? AND b.baseline_position=?
          AND b.history_isolated=0 AND b.superseded_by_batch_id IS NULL
          AND b.peak_unread_count>0''',(room,anchor,pos)).fetchall()
    import account_guard as _ag
    _acct = _ag.resolve_db_account_id(db)
    now=time.time()
    ready=bool(health.get('session_verified') and health.get('live_account_verified')
               and health.get('account_verified') and health.get('account_id')==_acct
               and health.get('storage_ok') and not health.get('auto_sync_paused')
               and health.get('active_room_id')
               and health.get('active_room_id')!=room and not health.get('independent_windows_read')
               and health.get('chat_window_count')==1 and health.get('discovered_rows')
               and (health.get('background_ops_status') or {}).get('passive_only')
               and health.get('window_mode_7') in ('background_visible','background_occluded','foreground_visible')
               and 0<=now-float(health.get('last_ok_read') or 0)<6)
    result={'other_chat_readable_now':ready,'expected':expected,
            'other_chat_history_flag_now':bool(ready and health.get('in_history_browse_mode'))}
    if (db.execute('SELECT 1 FROM context_events WHERE room=? AND position>?',(room,pos)).fetchone()
            or db.execute('SELECT 1 FROM pending_work WHERE room=?',(room,)).fetchone()):
        return dict(result,state='not_unopened')
    if len(waves)!=1:
        return dict(result,state='no_wave_yet' if not waves else 'ambiguous_waves')
    batch,sid,peak,latest,verified,status=waves[0]
    result.update(peak=peak,latest=latest,verified=verified)
    if not latest or verified or status=='complete_verified':
        return dict(result,state='not_unopened')
    task=db.execute('''SELECT preview_version,unread,last_confirmed_event_id FROM session_sync_tasks
        WHERE id=? AND room_id=? AND source='session_list' ''',(sid,room)).fetchone()
    if not task or task[1:]!=(latest,anchor):
        return dict(result,state='inconclusive')
    queued=db.execute('''SELECT state, json_extract(payload_json,'$.unread_before'),
        coalesce(json_array_length(payload_json,'$.prior_sources'),0),coalesce(lease_owner,'')
        FROM background_task_queue WHERE room_id=? AND task_type='select_session'
          AND platform='dingtalk' AND account_id=?
          AND json_extract(payload_json,'$.batch_id')=?''',(room,_acct,batch)).fetchall()
    hints=db.execute('''SELECT m.unread_hint,m.preview_text,m.detected_at,m.is_truncated
        FROM multichannel_candidates m WHERE m.id>? AND m.room_id=? AND m.platform='dingtalk'
          AND m.channel='session_list' AND m.baseline_max_event_id=? AND m.baseline_max_position=?
          AND m.matched_event_id IS NULL AND m.status='WAITING_FULL_BODY'
          AND m.unread_hint>0 AND m.unread_hint<=? AND m.preview_text!=''
          AND json_valid(m.source_evidences_json) AND json_extract(m.source_evidences_json,'$[0].preview_format')=?
          AND json_extract(m.source_evidences_json,'$[0].unread_hint')=m.unread_hint
          AND json_extract(m.source_evidences_json,'$[0].source_key') LIKE 'session:'||?||':%'
          AND CAST(substr(json_extract(m.source_evidences_json,'$[0].source_key'),length('session:'||?||':')+1)
              AS INTEGER) BETWEEN 1 AND ?
          AND m.candidate_id='MCC-list-'||m.room_id||'-'||json_extract(m.source_evidences_json,'$[0].source_key')
        ORDER BY m.detected_at,m.id''',(after_hint,room,anchor,pos,peak,RAW_FORMAT,sid,sid,task[0])).fetchall()
    first={}
    conflicts=set()
    for n,txt,ts,trunc in hints:
        if first.setdefault(n,(txt,ts,trunc))[0]!=txt:
            conflicts.add(n)
    ordinals=[n for n in first if n not in conflicts]
    times=[first[n][1] for n in ordinals]
    state='unopened_snapshot' if ready and latest==peak==expected and not conflicts and ordinals==sorted(ordinals) else 'inconclusive'
    queue_state=queued[0][0] if len(queued)==1 else None
    at_peak=len(queued)==1 and queued[0][1]==peak and not queued[0][3]
    return dict(result,state=state,observations=len(hints),distinct_ordinals=len(ordinals),
        observed=ordinals,unseen=sorted(set(range(1,expected+1))-set(ordinals)),conflicts=sorted(conflicts),
        intervals_sec=[round(y-x,3) for x,y in zip(times,times[1:])],
        preview_characters=sum(len(first[n][0]) for n in ordinals),
        truncated=sum(bool(first[n][2]) for n in ordinals),
        exact_numbered=sum(not first[n][2] and first[n][0]==f'测试{n:02d}' for n in ordinals if n<=expected),
        prior_versions=queued[0][2] if len(queued)==1 else None,
        queue_state=queue_state,single_queued_at_peak=at_peak and queue_state=='QUEUED',
        single_retained_at_peak=at_peak and queue_state in ('QUEUED','PAUSED_UNREADABLE'))


def coverage(db, since):
    # A duplicate probe hit is not a new message. Count paths by canonical event.
    paths = ('notification_banner', 'session_list', 'chat_window', 'independent_chat_window')
    counts = {name: 0 for name in paths}
    matched = counts.copy()
    joined = {}
    for channel, rid, eid, state in db.execute('''SELECT channel,room_id,matched_event_id,status
            FROM multichannel_candidates WHERE platform='dingtalk' AND detected_at>=?''', (since,)):
        if channel not in counts:
            continue
        counts[channel] += 1
        if rid and eid and state=='MERGED':
            joined.setdefault((rid,eid),set()).add(channel)
    incoming = set()
    complete_runs = longest = run = window_run = longest_window = 0
    previous = None
    # Require an uninterrupted run in the SAME room, including intervening self messages.
    for rid, eid, direction, keyed, recent in db.execute('''SELECT room,id,direction,
            coalesce(message_key,'')!='', captured_at>=datetime(?,'unixepoch') FROM context_events
            WHERE position IS NOT NULL AND room IN (SELECT DISTINCT room_id FROM multichannel_candidates
                WHERE detected_at>=? AND platform='dingtalk') ORDER BY room,position,id''',(since,since)):
        if rid!=previous:
            run=window_run=0
        previous=rid
        seen=joined.get((rid,eid),set())
        if not recent or not keyed or direction!='other':
            run=window_run=0
            continue
        for ch in seen:
            matched[ch]+=1
        window_run=window_run+1 if seen.intersection(paths[2:]) else 0
        longest_window=max(window_run,longest_window)
        if not window_run or not set(paths[:2])<=seen:
            run=0
            continue
        incoming.add((rid,eid))
        run+=1
        if run==2:
            complete_runs+=1
        longest=max(longest,run)
    # Independent historical cross-check only. Do not fabricate missing channel evidence.
    sidebar=None
    if 'preview_hint' in {r[1] for r in db.execute('PRAGMA table_info(discovery_messages)')}:
        sidebar=db.execute('''SELECT count(DISTINCT e.id) FROM discovery_messages d
            JOIN context_events e ON e.room=d.room_id AND e.id=d.linked_event_id
            WHERE d.source='session_list' AND d.reason='unique_tail_body_match'
              AND d.first_seen>=datetime(?,'unixepoch') AND e.captured_at>=datetime(?,'unixepoch')
              AND d.first_seen BETWEEN datetime(e.captured_at,'-10 seconds') AND datetime(e.captured_at,'+10 seconds')
              AND e.direction='other' AND coalesce(e.message_key,'')!='' AND e.position IS NOT NULL
              AND d.preview_hint=e.body''',(since,since)).fetchone()[0]
    # Partial waves can still carry exact or lossy hints. Never report LF ->
    # space, a prefix, or a duplicate observation as another exact message.
    formats=None
    if {'preview_text','source_evidences_json','is_truncated'} <= {
            r[1] for r in db.execute('PRAGMA table_info(multichannel_candidates)')}:
        exact,flattened=db.execute('''SELECT
            count(DISTINCT CASE WHEN m.preview_text=e.body THEN e.id END),
            count(DISTINCT CASE WHEN m.preview_text!=e.body AND replace(e.body,char(10),' ')=m.preview_text
                AND json_extract(m.source_evidences_json,'$[0].preview_match')='line_breaks_flattened' THEN e.id END)
            FROM multichannel_candidates m JOIN context_events e ON e.room=m.room_id AND e.id=m.matched_event_id
            WHERE m.platform='dingtalk' AND m.channel='session_list' AND m.status='MERGED'
              AND e.direction='other' AND e.position IS NOT NULL AND coalesce(e.message_key,'')!=''
              AND m.is_truncated=0 AND json_valid(m.source_evidences_json)
              AND json_extract(m.source_evidences_json,'$[0].preview_format')=?
              AND m.detected_at>=? AND e.captured_at>=datetime(?,'unixepoch')''',(RAW_FORMAT,since,since)).fetchone()
        formats={'exact':exact,'line_breaks_flattened':flattened}
    # A delayed user open is not a near-simultaneous observation. Recheck the
    # entire unread sequence and report it separately from recorded merges.
    waves=list(verified_list_waves(db,since=since))
    before_open={'batches':len(waves),'messages':sum(map(len,waves)),
                 'characters':sum(row[3] for wave in waves for row in wave),
                 'linked':sum(row[4] for wave in waves for row in wave),
                 'longest_run':max(map(len,waves),default=0)}
    return {'observations':counts, 'matched_incoming':matched, 'longest_window_run':longest_window,
            'sidebar_matched_raw_previews':formats,
            'sidebar_exact_before_natural_open':before_open,
            'sidebar_exact_snapshots_near_capture':sidebar,'matched_on_both_hints_and_window':len(incoming),
            'consecutive_runs':complete_runs, 'longest_run':longest}


def main():
    args=argparse.ArgumentParser(description='只读核对连续来信，不显示会话或正文')
    args.add_argument('--minutes', type=int, default=30, choices=range(1,1441), metavar='1..1440')
    args.add_argument('--unopened',nargs=2,type=int,metavar=('BASE_EVENT','LAST_HINT'),
                      help='按测试前事件和观察编号核对未打开的连续来信')
    args.add_argument('--expected',type=int,default=10,choices=range(1,100),metavar='1..99',
                      help='本轮实际发送条数，默认 10')
    opts=args.parse_args()
    now=time.time()
    health=json.loads(config.HEALTH_FILE.read_text())
    # Match the running service's DB, not a separately configured workbench copy.
    with closing(sqlite3.connect(config.db_path().resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        report=coverage(db,now-opts.minutes*60)
        if opts.unopened:
            report['unopened']=unopened_wave(db,health,*opts.unopened,expected=opts.expected)
    notif=health.get('notification_bg_status') or {}
    counts=notif.get('stream_counts') or {}
    report.update(minutes=opts.minutes, heartbeat_current=0<=now-float(health.get('heartbeat') or 0)<15,
        passive_now=bool((health.get('background_ops_status') or {}).get('passive_only')),
        chat_readable_now=bool(health.get('session_verified') and health.get('account_verified') and health.get('live_account_verified')),
        sidebar_wakes_since_restart=health.get('sidebar_wakes',0),
        sidebar_wake_checks_since_restart=health.get('sidebar_wake_checks',0),
        sidebar_growth_checks_since_restart=health.get('sidebar_growth_checks',0),
        sidebar_growth_behind_checks_since_restart=health.get('sidebar_growth_behind_checks',0),
        sidebar_growth_hints_since_restart=health.get('sidebar_growth_hints',0),
        passive_overlap_verified_since_restart=health.get('passive_overlap_verified',0),
        listener_state=health.get('state'),
        window_mode=health.get('window_mode_7'),
        notification_since_restart={k:counts.get(k,0) for k in ('nc_frames','ding_frames','dt_created',
            'dt_empty','dt_no_children','dt_recovered','buffered','hidden')},
        stream_live=bool(notif.get('stream_live')),stream_dropped=notif.get('stream_dropped'),
        fallback_since_restart=notif.get('fallback',{}))
    print(json.dumps(report,ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
