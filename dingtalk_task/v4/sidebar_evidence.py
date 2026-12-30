"""Read-only checks for sidebar observations followed by a verified natural open."""
import json
import re


RAW_FORMAT = 'sidebar_raw_v1'


def mention_shape(preview, body, label):
    """An ordinal-one badge is evidence of addressing, not a source of message text."""
    if not label or not body or not preview or not preview.startswith(('[有人@我] ', '[@我] ')):
        return None
    from discover_sessions import _sender_hint
    hint, text = _sender_hint(preview, {label})
    if hint != 'label:'+label or not text.startswith('@') or text.count('@') != 1 or len(text)>=100:
        return None
    token, sep, rest = text.partition(' ')
    if not sep or not rest or not re.fullmatch(r'@[\w-]{1,32}', token) or token.lower() in ('@所有人','@全体成员','@all'):
        return None
    if body == text:
        return 'mention_exact'
    # AX trims the space between two inline spans. A trailing AX line
    # must not be silently discarded, or uploaded as part of the request.
    if body == token+rest:
        return 'mention_inline'
    first, _, extra = body.partition('\n')
    if first in (text,token+rest) and re.fullmatch(r'[^\s@]{1,16}',extra):
        return 'mention_extra_review'
    return None


def repeated_mention_suffix(db,rid,preview,body,label,pos):
    from discover_sessions import _sender_hint
    token=_sender_hint(preview,{label})[1].split(' ',1)[0]
    suffix='\n'+body.split('\n',1)[1]
    return db.execute('''SELECT count(DISTINCT message_key) FROM context_events WHERE room=?
        AND position<? AND direction='other' AND message_key!='' AND substr(body,1,?)=?
        AND substr(body,-?)=? AND body=raw_body''',(rid,pos,len(token),token,len(suffix),suffix)).fetchone()[0]>=2


def bind_group_badge(db, rid, ids):
    """Only the first unread can prove a *new* badge. A sticky badge on later rows cannot."""
    if not ids or db.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('message_relations','sender_evidence','multichannel_candidates','session_sync_batches')").fetchone()[0]!=4:
        return None
    if not db.execute("SELECT 1 FROM conversations WHERE id=? AND kind='group' AND identity_status IN ('confirmed','inferred')",(rid,)).fetchone():
        return None
    import account_guard as _ag
    acct = _ag.resolve_db_account_id(db)
    rows=db.execute('''SELECT m.id,m.preview_text,e.body,i.label,p.id,m.status,m.matched_event_id,
              e.position,b.baseline_position,b.baseline_event_id,m.detected_at,unixepoch(e.captured_at)
        FROM multichannel_candidates m JOIN context_events e ON e.room=m.room_id AND e.id=?
        JOIN conversations c ON c.id=e.room AND c.kind='group' AND c.platform='dingtalk' AND c.account_id=?
        JOIN identities i ON i.id=e.author AND i.room=e.room AND i.sender_type='human' AND i.label=m.sender_candidate
        JOIN people p ON p.kind='self' AND p.platform=c.platform AND p.account_id=c.account_id
        JOIN session_sync_batches b ON b.room_id=e.room AND b.baseline_event_id=m.baseline_max_event_id
             AND b.baseline_position=m.baseline_max_position AND b.verified_incoming_count=?
        JOIN context_events a ON a.room=e.room AND a.id=b.baseline_event_id AND a.position=b.baseline_position
             AND a.message_key=b.baseline_message_key AND a.message_key!=''
        WHERE e.room=? AND e.direction='other' AND e.message_key!='' AND e.raw_body=e.body
          AND m.platform=c.platform AND m.channel='session_list' AND m.unread_hint=1 AND m.is_truncated=0
          AND (m.preview_text LIKE '[有人@我] %' OR m.preview_text LIKE '[@我] %')
          AND json_valid(m.source_evidences_json) AND json_array_length(m.source_evidences_json)=1
          AND json_extract(m.source_evidences_json,'$[0].preview_format')='sidebar_raw_v1'
          AND json_extract(m.source_evidences_json,'$[0].channel')='session_list'
          AND json_extract(m.source_evidences_json,'$[0].unread_hint')=1
          AND json_extract(m.source_evidences_json,'$[0].source_key') LIKE 'session:'||b.task_id||':%'
          AND m.candidate_id='MCC-list-'||e.room||'-'||json_extract(m.source_evidences_json,'$[0].source_key')
          AND b.integrity_status='complete_verified' AND b.batch_state='completed' AND b.has_gap=0
          AND b.verified_incoming_count=b.expected_incoming_count AND b.fetched_self_count=0
          AND b.baseline_bridge_verified=1 AND b.tail_preview_matched=1 AND b.history_isolated=0
          AND b.superseded_by_batch_id IS NULL AND e.id>b.baseline_event_id AND e.position=b.baseline_position+1
          AND EXISTS(SELECT 1 FROM sender_evidence s WHERE s.event_id=e.id AND s.room=e.room
              AND s.message_key=e.message_key AND s.sender_source='header_name' AND s.sender_label=i.label
              AND json_extract(s.evidence_json,'$.path')='structured' AND json_extract(s.evidence_json,'$.clipped')=0)
          AND NOT EXISTS(SELECT 1 FROM multichannel_candidates x WHERE x.room_id=e.room AND x.id!=m.id
              AND x.channel='session_list' AND (x.matched_event_id=e.id OR (x.unread_hint=1
              AND x.baseline_max_event_id=b.baseline_event_id AND x.baseline_max_position=b.baseline_position)))''',
        (ids[0],acct,len(ids),rid)).fetchall()
    if len(rows)!=1:
        return None
    mid,preview,body,label,owner,status,matched,pos,base_pos,base,observed,captured=rows[0]
    shape=mention_shape(preview,body,label)
    if not shape or not captured or not observed or observed>=captured or (status,matched) not in (
            ('WAITING_FULL_BODY',None),('MERGED',ids[0])):
        return None
    wave=db.execute('''SELECT e.id,e.message_key FROM context_events e WHERE e.room=? AND e.position>?
        AND e.position<=? AND e.direction='other' AND e.id>? AND e.message_key!=''
        AND EXISTS(SELECT 1 FROM multichannel_candidates w WHERE w.room_id=e.room AND w.platform='dingtalk'
          AND w.channel='chat_window' AND w.status='MERGED' AND w.message_key=e.message_key AND w.matched_event_id=e.id)
        ORDER BY e.position,e.id''',(rid,base_pos,base_pos+len(ids),base)).fetchall()
    if [r[0] for r in wave]!=list(ids) or len({r[1] for r in wave})!=len(ids):
        return None
    if shape=='mention_extra_review' and not repeated_mention_suffix(db,rid,preview,body,label,pos):
        return None
    if db.execute("SELECT 1 FROM message_relations WHERE room=? AND event_id=? AND (source!='sidebar_badge' OR active=0 OR target_person_id IS NOT ?)",
                  (rid,ids[0],owner)).fetchone():
        return None
    db.execute('''UPDATE multichannel_candidates SET status='MERGED',matched_event_id=?,updated_at=CURRENT_TIMESTAMP,
        source_evidences_json=json_set(source_evidences_json,'$[0].preview_match',?) WHERE id=?
        AND status='WAITING_FULL_BODY' AND matched_event_id IS NULL''',(ids[0],shape,mid))
    db.execute('''INSERT OR IGNORE INTO message_relations(event_id,room,relation_type,target_person_id,target_name,
        evidence,confidence,source,active) VALUES(?,?,'mention',?,'',?,?,'sidebar_badge',1)''',
        (ids[0],rid,owner,shape,0.9 if shape=='mention_extra_review' else 0.96))
    return shape


def staged_counts(db):
    """Count observed ordinals, not unread badges, without releasing preview text."""
    if db.execute("SELECT count(*) FROM sqlite_master WHERE name IN ('session_sync_batches','session_sync_tasks','multichannel_candidates')").fetchone()[0]!=3:
        return {}
    import account_guard as _ag
    acct = _ag.resolve_db_account_id(db)
    rows=db.execute('''SELECT b.id,b.expected_incoming_count,count(DISTINCT m.unread_hint),
                count(DISTINCT CASE WHEN m.is_truncated=1 THEN m.unread_hint END),
                max(CASE WHEN m.preview_text LIKE '[有人@我] %' OR m.preview_text LIKE '[@我] %' THEN 1 ELSE 0 END)
        FROM session_sync_batches b JOIN session_sync_tasks s ON s.id=b.task_id AND s.room_id=b.room_id
        JOIN conversations c ON c.id=b.room_id AND c.platform='dingtalk' AND c.account_id=?
        LEFT JOIN multichannel_candidates m ON m.room_id=b.room_id AND m.channel='session_list'
          AND m.platform=c.platform AND m.baseline_max_event_id=b.baseline_event_id
          AND m.baseline_max_position=b.baseline_position AND m.status='WAITING_FULL_BODY'
          AND m.matched_event_id IS NULL AND m.unread_hint BETWEEN 1 AND b.expected_incoming_count
          AND m.preview_text!='' AND json_valid(m.source_evidences_json)
          AND json_extract(m.source_evidences_json,'$[0].source_key') LIKE 'session:'||s.id||':%'
        WHERE s.source='session_list' AND s.awaiting_new_event=1 AND b.history_isolated=0
          AND b.superseded_by_batch_id IS NULL AND b.integrity_status!='complete_verified'
          AND b.expected_incoming_count>0 AND b.verified_incoming_count=0 GROUP BY b.id''', (acct,)).fetchall()
    return dict(batches=len(rows),observed=sum(r[2] for r in rows),missing=sum(r[1]-r[2] for r in rows),
                truncated=sum(r[3] for r in rows),mention_alerts=sum(r[4] for r in rows))


def preview_relation(preview, body, label=None):
    """Compare a sidebar hint to a keyed bubble. Never reconstruct text from a hint."""
    if not preview or not body:
        return None
    if label is not None:
        from discover_sessions import _sender_hint
        if not label or label == '身份未确认':
            return None
        hint, preview = _sender_hint(preview, {label})
        if hint != 'label:' + label:
            return None
    if preview == body:
        return 'exact'
    flat = body.replace('\n', ' ')
    if preview == flat:
        return 'line_breaks_flattened'
    if len(preview) == 100 and len(flat) > 100 and flat.startswith(preview):
        return 'capped_100'
    return None


def at_preview_limit(preview, sender):
    from discover_sessions import _sender_hint
    hint, text = _sender_hint(preview, {sender} if sender else set())
    return len(text if hint else preview) == 100


def sidebar_matches(preview, body, label, truncated):
    """Only remove recognizable UI prefixes. Preserve whitespace inside the message."""
    from discover_sessions import _sender_hint
    if not preview or not body:
        return False
    hint, text = _sender_hint(preview, {label} if label else set())
    if hint == 'self':
        return False
    if preview == body or text == body:
        return True
    prefix = re.sub(r'(?:\.\.\.|\u2026)+$', '', text)
    return bool(truncated and prefix != text and len(prefix) >= 4 and body.startswith(prefix))


def _legacy_snapshot(db, rid, room_hash, change, observed, stored, body):
    # Old candidates stored a lossy search string. Never use it as a body, or
    # borrow a later occurrence of the same fingerprint as the original text.
    rows = db.execute('''SELECT id,preview_hint,preview_norm FROM discovery_messages
        WHERE source='session_list' AND room_id=? AND room_hash=? AND parse_version=2
          AND preview_hash=? AND first_seen BETWEEN datetime(?,'unixepoch','-1 second')
                                              AND datetime(?,'unixepoch')
          AND last_seen>=datetime(?,'unixepoch','-1 second')''',
        (rid, room_hash, change['preview_hash'], observed, observed, observed)).fetchall()
    if len(rows) != 1:
        return None
    mid, raw, normalized = rows[0]
    if raw == body and normalized == stored == ''.join(body.split()):
        return mid
    return None


def _check_wave(db, batch, since):
    rid, room_hash, sid, base, pos, total, changes, queue = batch
    changes, queue = json.loads(changes), json.loads(queue)
    sources = queue.get('prior_sources', []) + [{'key':queue['source_key'], 'unread':queue['unread_before']}]
    if len(sources) != total or len(changes) != total:
        return []
    events = db.execute('''SELECT e.id,e.position,e.message_key,e.body,e.raw_body,e.direction,
               cast(strftime('%s',e.captured_at) AS INTEGER),
               EXISTS (SELECT 1 FROM multichannel_candidates w WHERE w.room_id=e.room
                 AND w.channel='chat_window' AND w.status='MERGED' AND w.matched_event_id=e.id
                 AND w.message_key=e.message_key AND w.platform='dingtalk')
        FROM context_events e WHERE e.room=? AND e.position>? AND e.position<=?
        ORDER BY e.position,e.id''', (rid, pos, pos+total)).fetchall()
    if (len(events) != total or events[-1][0] != queue['verified_tail']
            or len({e[2] for e in events}) != total):
        return []
    hints = db.execute('''SELECT id,candidate_id,unread_hint,source_evidences_json,detected_at,
               preview_text,matched_event_id,status,is_truncated
        FROM multichannel_candidates WHERE room_id=? AND platform='dingtalk' AND channel='session_list'
          AND baseline_max_event_id=? AND baseline_max_position=? AND unread_hint>0
        ORDER BY detected_at,id''', (rid, base, pos)).fetchall()
    if len(hints) != total:
        return []
    result = []
    previous = 0
    for index, (change, source, event, hint) in enumerate(zip(changes, sources, events, hints), 1):
        eid, position, key, body, raw, direction, captured, window = event
        mid, cid, unread, evidence, observed, text, matched, status, truncated = hint
        evidence, = json.loads(evidence)
        source_key = source['key']
        if (not re.fullmatch(fr'session:{sid}:[1-9]\d*', source_key)
                or cid != f'MCC-list-{rid}-{source_key}' or evidence.get('source_key') != source_key
                or evidence.get('channel') != 'session_list' or evidence.get('unread_hint') != index
                or source['unread'] != index or unread != index or change['unread'] != index
                or abs(change['at'] - observed) > 1 or observed < since or observed >= captured
                or position != pos+index or eid <= base or not key or direction != 'other'
                or not window or not body or body != raw or truncated
                or (matched, status) not in ((None, 'WAITING_FULL_BODY'), (eid, 'MERGED'))):
            return []
        revision = int(source_key.split(':')[-1])
        if revision <= previous:
            return []
        previous = revision
        snapshot = None
        if evidence.get('preview_format') == RAW_FORMAT:
            if text != body:
                return []
        else:
            snapshot = _legacy_snapshot(db, rid, room_hash, change, observed, text, body)
            if not snapshot or any(row[2] == snapshot for row in result):
                return []
        result.append((mid, eid, snapshot, len(body), matched == eid))
    return result


def verified_list_waves(db, *, rid=None, since=0):
    """Yield only entire 1..N waves, with no message text or conversation names."""
    tables = ('session_sync_batches','background_task_queue','discovery_messages')
    if not all(db.execute('SELECT 1 FROM sqlite_master WHERE name=?', (t,)).fetchone() for t in tables):
        return
    batches = db.execute('''SELECT b.room_id,b.room_hash,b.task_id,b.baseline_event_id,b.baseline_position,
               b.expected_incoming_count,b.unread_history_json,q.payload_json
        FROM session_sync_batches b JOIN context_events anchor
          ON anchor.room=b.room_id AND anchor.id=b.baseline_event_id AND anchor.position=b.baseline_position
          AND anchor.message_key=b.baseline_message_key AND anchor.message_key!=''
        JOIN conversations c ON c.id=b.room_id AND c.kind='direct' AND c.platform='dingtalk'
        JOIN background_task_queue q ON q.room_id=c.id AND q.platform=c.platform AND q.account_id=c.account_id
          AND q.task_type='select_session' AND q.state='DONE' AND q.reason='saved_on_natural_open'
          AND json_extract(q.payload_json,'$.batch_id')=b.id AND json_extract(q.payload_json,'$.source')='session_list'
        WHERE (? IS NULL OR b.room_id=?) AND b.completed_at>=datetime(?,'unixepoch')
          AND b.sync_mode_used='natural_open' AND b.batch_state='completed' AND b.integrity_status='complete_verified'
          AND b.superseded_by_batch_id IS NULL AND b.history_isolated=0 AND b.has_gap=0
          AND b.tail_preview_matched=1 AND b.baseline_bridge_verified=1 AND b.fetched_self_count=0
          AND b.expected_incoming_count=b.peak_unread_count AND b.peak_unread_count=b.verified_incoming_count
          AND b.expected_incoming_count BETWEEN 1 AND 50''', (rid, rid, since))
    for batch in batches:
        try:
            wave = _check_wave(db, batch, since)
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
        if wave:
            yield wave
