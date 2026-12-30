"""Reconcile a renamed direct peer without moving a grant or linking people."""
import json
import time
import unicodedata

import personal_rules as dm
import sync


def pending(db, room, person, author):
    return bool(db.execute('''SELECT 1 FROM conversations c JOIN identities i ON i.room=c.id
        JOIN people p ON p.id=i.person WHERE c.id=? AND p.id=? AND i.id=?
        AND (i.label IS NOT c.title OR p.display_name IS NOT c.title)''',
        (room, person, author)).fetchone())


def _evidence(db, room, person, author, title):
    if (not sync.plausible_sender_label(title) or title.strip()!=title
            or any(unicodedata.category(ch) in ('Cc','Cf') for ch in title)
            or any(mark in title for mark in sync.BOT_MARKS)):
        return None
    import account_guard as _ag
    acct = _ag.resolve_db_account_id(db)
    row=db.execute('''SELECT h.id,h.created_at,i.label FROM conversations c
        JOIN conversation_identity_history h ON h.id=(SELECT max(id) FROM conversation_identity_history
             WHERE from_room_id=c.id OR to_room_id=c.id)
        JOIN identities i ON i.room=c.id AND i.platform=c.platform AND i.account_id=c.account_id
        JOIN people p ON p.id=i.person AND p.platform=c.platform AND p.account_id=c.account_id
        JOIN identity_links l ON l.identity_id=i.id AND l.person_id=p.id
        WHERE c.id=? AND p.id=? AND i.id=? AND c.title=? AND c.kind='direct'
        AND c.platform='dingtalk' AND c.account_id=? AND c.identity_status IN ('confirmed','inferred')
        AND i.sender_type='human' AND i.manual_state='normal' AND i.auto_link_blocked=0
        AND p.kind='human' AND p.source='identity_label' AND l.link_source='system'
        AND i.label=i.display_name AND i.label=p.name AND i.label=p.display_name AND i.label<>c.title
        AND (coalesce(i.stable_user_id,'')='' OR coalesce(p.stable_user_id,'')='' OR i.stable_user_id=p.stable_user_id)
        AND h.from_room_id=c.id AND h.to_room_id=c.id AND h.op_type='rename' AND h.reverted=0
        AND json_extract(h.before_json,'$.title')=i.label AND json_extract(h.after_json,'$.title')=c.title
        AND i.label IN (SELECT value FROM json_each(c.former_titles))
        AND (SELECT count(*) FROM identities WHERE person=p.id)=1
        AND (SELECT count(*) FROM identity_links WHERE person_id=p.id)=1
        AND (SELECT count(*) FROM identities WHERE room=c.id AND sender_type!='self')=1
        AND NOT EXISTS (SELECT 1 FROM conversations x WHERE x.id<>c.id AND x.platform=c.platform
            AND x.account_id=c.account_id AND (x.title=c.title OR c.title IN (SELECT value FROM json_each(x.former_titles))))
        AND NOT EXISTS (SELECT 1 FROM people x WHERE x.id<>p.id AND x.platform=c.platform
            AND x.account_id=c.account_id AND (x.display_name=c.title OR x.name=c.title))
        AND NOT EXISTS (SELECT 1 FROM conversation_conflicts f WHERE f.status='open' AND f.platform=c.platform
            AND f.account_id=c.account_id AND (f.captured_title IN (c.title,i.label)
                OR c.id IN (SELECT value FROM json_each(f.candidate_room_ids))))''',
        (room,person,author,title,acct)).fetchone()
    if not row:
        return None
    change,stamp,old=row
    # Require three adjacent old bubbles, including both directions, in the live tail.
    anchors=db.execute('''SELECT e.id,e.direction,e.position,l.row_index FROM capture_links l
        JOIN context_events e ON e.id=l.event_id AND e.room=?
        WHERE l.snapshot_id=(SELECT max(id) FROM snapshots WHERE room=? AND status='saved' AND captured_at<?)
        ORDER BY l.row_index DESC LIMIT 3''',(room,room,stamp)).fetchall()
    if (len(anchors)!=3 or {a[1] for a in anchors}!={'self','other'}
            or any(a[2]!=anchors[0][2]-n or a[3]!=anchors[0][3]-n for n,a in enumerate(anchors))):
        return None
    return change,old,[a[0] for a in anchors]


class Unverified(Exception):
    pass


def reconcile(db,h,title,rows,room,person,grant):
    import account_guard as _ag
    import scoped_reply as sr
    if (db.in_transaction or sr.busy() or h.get('active_room_id')!=room or h.get('chat_window_count')!=1
            or h.get('account_id')!=_ag.resolve_db_account_id(db) or h.get('in_history_browse_mode') or h.get('failures')
            or not all(h.get(k) for k in ('session_verified','live_account_verified','storage_ok',
                                            'window_bound','bottom_evidence_trusted','dingtalk_pid','visible_tail_event_id'))
            or h.get('visible_tail_event_id')!=h.get('latest_db_event_id')):
        return False
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            rule=dm.get(db,room)
            if (not rule or rule['mode']!='natural' or rule['person']!=person or rule['grant_id']!=grant
                    or not dm.live_grant(db,room,person,time.time(),grant) or not sr.inbox.complete(db,room)):
                return False
            author=rule['author']
            evidence=_evidence(db,room,person,author,title)
            if not evidence:
                return False
            change,old,anchors=evidence
            tail=db.execute('SELECT id FROM context_events WHERE room=? ORDER BY position DESC,id DESC LIMIT 1',(room,)).fetchone()
            if (not tail or tail[0]!=h['visible_tail_event_id'] or not sr._matches_history(db,room,title,rows,anchors)):
                return False
            db.execute('UPDATE identities SET label=?,display_name=? WHERE id=? AND person=?',(title,title,author,person))
            db.execute('UPDATE people SET name=?,display_name=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',(title,title,person))
            # Validate the original receipt, peer, grant, anchor digest and process again before committing.
            pin=sr._pin(db,room,person,grant,sr.executor.get_real_send_policy(db))
            if (not pin or pin[1]!=author or pin[3]!=h['dingtalk_pid']
                    or not sr._matches_history(db,room,title,rows,json.loads(pin[4]))):
                raise Unverified
            db.execute('INSERT OR IGNORE INTO contact_profiles(person_id) VALUES(?)',(person,))
            names=json.loads(db.execute('SELECT former_names FROM contact_profiles WHERE person_id=?',(person,)).fetchone()[0])
            if not isinstance(names,list):
                raise Unverified
            if old not in names:
                names.append(old)
            db.execute('UPDATE contact_profiles SET former_names=?,updated_at=CURRENT_TIMESTAMP WHERE person_id=?',
                       (json.dumps(names,ensure_ascii=False),person))
            db.execute('''CREATE TABLE IF NOT EXISTS dm_name_changes(change_id INTEGER PRIMARY KEY,
                room INTEGER,person INTEGER,author INTEGER,receipt INTEGER,anchors TEXT,tail INTEGER,
                checked_at TEXT DEFAULT CURRENT_TIMESTAMP)''')
            db.execute('INSERT INTO dm_name_changes(change_id,room,person,author,receipt,anchors,tail) VALUES(?,?,?,?,?,?,?)',
                       (change,room,person,author,pin[0],json.dumps(anchors),tail[0]))
            db.execute('UPDATE ack_test_pairs SET baseline=(SELECT max(id) FROM events) WHERE grant_id=?',(grant,))
        return True
    except (Unverified,ValueError,TypeError):
        return False
