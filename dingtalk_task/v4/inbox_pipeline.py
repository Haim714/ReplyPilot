"""Foreground-safe DingTalk inbox. Notification previews are hints, never message bodies."""
from collections import OrderedDict
import hashlib
import json
import math
import sqlite3
import threading
import time
from pathlib import Path

import background_ops as ops
import discover_sessions as discovery
import notification_watcher as notifications
import personal_rules as dm
import room_identity
from sync import norm, stable_page_digest


class LiveInbox:
    def __init__(self, store, health, origin, reader, probe, bottom, scrolling, account_check, evaluate_gaps):
        self.db, self.store, self.health = store.db, store, health
        self.origin = self.current = origin
        self.reader, self.probe, self.bottom = reader, probe, bottom
        self.scrolling, self.account_check = scrolling, account_check
        self.evaluate_gaps = evaluate_gaps
        self.window = int(health.get('window_number') or 0)
        self.pid = int(health.get('dingtalk_pid') or 0)
        import account_guard as _ag
        self.account = _ag.resolve_db_account_id(store.db, health.get('account_id') or None, allow_legacy_default=False)
        self.origin_id = health.get('active_room_id')
        self.source = None
        self.env = {}
        self.saved = 0
        self.block = ''
        self.origin_digest = None

    def unique_room(self, title, rid):
        rows = self.db.execute("""SELECT id,identity_status FROM conversations
            WHERE title=? AND platform='dingtalk' AND account_id=?""", (title,self.account)).fetchall()
        return len(rows)==1 and rows[0][0]==rid and rows[0][1] in ('confirmed','inferred','legacy')

    def safe_window(self, restoring=False):
        ws = self.probe()
        if (not self.window or not self.pid or not ws.get('ok') or ws.get('number')!=self.window
                or ws.get('dingtalk_pid')!=self.pid or not ws.get('window_bound')
                or ws.get('window_mode_7') not in ('background_visible','background_occluded')
                or ws.get('active',True) or ws.get('user_typing',True) or ws.get('ime_composing',True)
                or not ws.get('has_chat_area') or self.scrolling() or ops.has_real_send_in_flight(self.db)):
            self.block='window_changed_or_busy'
            return False
        if not restoring and ws.get('input_state')!='empty_verified':
            self.block='user_input_unverified'
            return False
        return True

    def active(self):
        if not self.safe_window():
            return True
        cap = ops.run_bg_ops_bridge(['--probe-capabilities','--window-number',str(self.window)])
        if (not cap.get('ok') or cap.get('window_number')!=self.window or cap.get('dingtalk_pid')!=self.pid
                or cap.get('dingtalk_active',True) or not cap.get('frontmost_bundle')
                or not cap.get('has_chat_title') or 'user_idle_sec' not in cap):
            self.block='background_target_unverified'
            return True
        self.env = dict(cap,expected_origin=self.current)
        policy=ops.get_background_policy(self.db)
        guard=ops.evaluate_interference_guard(policy,operation='select',may_change_unread=True,
            window_mode_7=cap['window_mode_7'],frontmost_bundle=cap['frontmost_bundle'],user_idle_sec=cap['user_idle_sec'])
        if not guard['allowed']:
            self.block=guard['reason']
            return True
        return False

    def verify_page(self, title, rid, page, meta):
        if not page or page[0]!=title or not page[1] or not self.unique_room(title,rid):
            return False
        acct=self.account_check(self.db,observed_self_label=meta.get('self_label'),observed_dingtalk_pid=self.pid)
        if acct['account_id']!=self.account or acct['account_evidence_source'] in (
                'account_binding_expired','account_changed_reconfirm_required','account_reconfirm_required_after_app_restart'):
            return False
        resolved=room_identity.preview_resolve_conversation_identity(self.db,title,page[1],
            evidence=meta.get('sender_evidence'),room_meta=meta.get('room_meta'),account_id=self.account)
        return resolved.get('status')=='resolved' and resolved.get('room_id')==rid

    @staticmethod
    def sidebar():
        parsed=discovery.parse_sessions(discovery.probe())
        if parsed['diag']['duplicate_titles']:
            return {}
        return {s['title']:s for s in parsed['sessions'] if s['confidence']=='high'}

    def restorable_origin(self,page,meta):
        # Navigation only. A later unkeyed import must not override live sidebar evidence.
        # This never changes the bottom evidence used for sending or target ingestion.
        rid=self.origin_id
        if not self.verify_page(self.origin,rid,page,meta):
            return False
        cursor=meta.get('scroll_cursor')
        ev=self.bottom(self.db,rid,page[1],scroll_cursor=cursor)
        if self.origin_digest:
            return stable_page_digest(page[1])==self.origin_digest and cursor is None
        if ev['bottom_evidence_trusted']:
            return True
        if cursor is not None or ev.get('bottom_evidence_reason')!='visible_tail_behind_db_latest' or not ev.get('matched_by_key'):
            return False
        visible=[r for r in page[1] if r[1] in ('self','other')]
        if len(visible)<3 or not all(r[0] for r in visible):
            return False
        history=self.db.execute('''SELECT id,message_key,direction,body FROM context_events
            WHERE room=? AND position IS NOT NULL ORDER BY position,id''',(rid,)).fetchall()
        hits=[i for i,r in enumerate(history) if r[3]==visible[-1][3]]
        if len(hits)!=1 or history[hits[0]][0]!=ev['visible_tail_event_id']:
            return False
        end=hits[0]+1
        if end<len(visible) or any(r[1] for r in history[end:]):
            return False
        if any((v[0],v[1],v[3])!=h[1:] for v,h in zip(visible,history[end-len(visible):end])):
            return False
        item=self.sidebar().get(self.origin)
        if not item or item.get('unread')!=0 or item.get('preview')!=visible[-1][3]:
            return False
        again={}
        other=self.reader(again)
        digest=stable_page_digest(page[1])
        if (again.get('scroll_cursor') is not None or not self.verify_page(self.origin,rid,other,again)
                or stable_page_digest(other[1])!=digest or not self.safe_window()):
            return False
        self.origin_digest=digest
        return True

    def preflight(self, task):
        rid,title=task['room_id'],task['room_title']
        if title==self.origin or not self.unique_room(title,rid):
            return 'already_open_or_ambiguous'
        key=task['payload'].get('source_key','')
        if key.startswith('session:'):
            _,sid,rev=key.split(':')
            latest=self.db.execute('''SELECT unread FROM session_sync_tasks
                WHERE id=? AND room_id=? AND title=? AND preview_version>=?''',(sid,rid,title,rev)).fetchone()
            if latest and latest[0] > int(task['payload'].get('unread_before') or 0):
                return 'waiting_newer_unread_evidence'
            row=self.db.execute("""SELECT unread,preview_text,last_changed_at>=datetime('now','-5 minutes') FROM session_sync_tasks
                WHERE id=? AND room_id=? AND title=? AND preview_version=?
                AND task_state IN ('waiting_recheck','awaiting_open','pending')
                AND (unread>0 OR (awaiting_new_event=1 AND preview_version>1 AND change_kinds LIKE '%preview_changed%' AND coalesce(preview_sender,'')!='self'))
                AND last_changed_at BETWEEN datetime('now','-30 minutes') AND datetime('now','+5 seconds')""",
                (sid,rid,title,rev)).fetchone()
            if row and not row[2]:
                live=self.sidebar().get(title)
                if live and int(live.get('unread') or 0)>row[0]:
                    return 'waiting_newer_unread_evidence'
                if (not live or not row[1] or row[0]<=0 or live.get('preview')!=row[1]
                        or live.get('unread')!=row[0] or task['payload'].get('unread_before')!=row[0]):
                    return 'stale_or_unverified_source'
        else:
            row=self.db.execute("""SELECT 1,preview_text FROM multichannel_candidates
                WHERE candidate_id=? AND room_id=? AND room_candidate=? AND platform='dingtalk'
                AND channel='notification_banner' AND matched_event_id IS NULL
                AND status IN ('NOTIFICATION_DETECTED','SESSION_MATCHED','PREVIEW_ONLY','WAITING_FULL_BODY')
                AND detected_at BETWEEN ? AND ?""",(key,rid,title,time.time()-300,time.time()+5)).fetchone()
        if not row or (row[1] or '').startswith(('我：','我:')):
            return 'stale_or_unverified_source'
        self.source=(key,max(1,row[0]),row[1])
        meta={}
        page=self.reader(meta)
        if page[0]!=self.current or not self.safe_window():
            return 'window_changed'
        if self.current==self.origin and not self.restorable_origin(page,meta):
            return 'origin_unverified_or_history'
        return None

    def restore(self, origin):
        if not self.safe_window(restoring=True) or not self.unique_room(origin,self.origin_id):
            return False
        try:
            current=self.reader({})[0]
        except Exception:
            # The target may not expose bubbles. Do not guess which chat the user now owns.
            return False
        if current!=self.current or not self.safe_window(restoring=True):
            return False
        result=ops.select_session_zero_interference(self.db,room_id=self.origin_id,room_title=origin,
            window_number=self.window,restore_origin=False,env_state=dict(self.env,expected_origin=current),may_change_unread=True)
        if not result.get('ok'):
            return False
        meta={}
        page=self.reader(meta)
        return bool(self.safe_window(restoring=True) and self.restorable_origin(page,meta))

    def __call__(self, *, room_id, room_title):
        self.current=room_title
        rid=room_id
        meta={}
        page=self.reader(meta)
        if not self.verify_page(room_title,rid,page,meta) or not self.safe_window(restoring=True):
            return {'ok':False,'verified_target':False,'reason':'chat_target_mismatch'}
        # The header may update before the bubbles. Never write a page from the
        # last chat under the new header, even if the title itself is unique.
        check={}
        again=self.reader(check)
        if (not self.verify_page(room_title,rid,again,check) or not self.safe_window(restoring=True)
                or stable_page_digest(page[1])!=stable_page_digest(again[1])
                or check.get('scroll_cursor')!=meta.get('scroll_cursor')):
            return {'ok':False,'reason':'target_still_loading'}
        rows=[r for r in page[1] if len(r)>=4 and r[1] in ('other','self') and norm(str(r[3] or ''))]
        if not rows or (meta.get('scroll_cursor') is not None and not 0.92<=float(meta['scroll_cursor'])<=1.0):
            return {'ok':False,'reason':'no_visible_tail'}
        db=self.db
        if not page_keys_belong_to_room(db,rid,rows):
            return {'ok':False,'reason':'foreign_conversation_bubbles'}
        before,position=db.execute('SELECT coalesce(max(id),0),max(position) FROM events WHERE room=?',(rid,)).fetchone()
        self.store.put(room_title,page[1],evidence=meta.get('sender_evidence'),room_meta=meta.get('room_meta'),expected_room_id=rid)
        if self.store.last_room_id!=rid or db.in_transaction:
            return {'ok':False,'reason':'storage_target_unconfirmed'}
        tail=db.execute('''SELECT id,position,direction,body,message_key FROM context_events
            WHERE room=? AND position IS NOT NULL ORDER BY position DESC,id DESC LIMIT ?''',(rid,len(rows))).fetchall()[::-1]
        bot=self.bottom(db,rid,rows,scroll_cursor=meta.get('scroll_cursor'))
        if (not bot['bottom_evidence_trusted'] or len(tail)!=len(rows) or any(
                a[1]!=b[2] or norm(a[3])!=norm(b[3]) or (a[0] and a[0]!=b[4]) for a,b in zip(rows,tail))):
            return {'ok':False,'verified_target':True,'reason':'visible_sequence_not_saved'}
        fresh=[r[0] for r in tail if r[0]>before and (position is None or r[1]>position) and r[2]=='other']
        with db:
            discovery.reconcile_discovery(db,new_event_ids=fresh,current_room=room_title)
        notifications.reconcile_multichannel_with_events(db,rid)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_gaps'").fetchone():
            pending=db.execute('SELECT count(*) FROM pending WHERE room=?',(rid,)).fetchone()[0]
            self.evaluate_gaps(db,room_title,page[1],rid,pending,True,fresh)
        key,unread,preview=self.source
        if key.startswith('session:'):
            matched=discovery.resolve_preview(db,rid,preview,new_event_ids=fresh)[1] if preview else None
        else:
            matched=db.execute('SELECT matched_event_id FROM multichannel_candidates WHERE candidate_id=? AND room_id=?',(key,rid)).fetchone()[0]
        if not matched or matched!=tail[-1][0] or tail[-1][2]!='other':
            return {'ok':False,'verified_target':True,'reason':'preview_not_bound_to_tail'}
        if not fresh:
            return {'ok':False,'verified_target':True,'reason':'no_new_delivery_evidence'}
        if key.startswith('session:'):
            _,sid,rev=key.split(':')
            done=db.execute("""SELECT 1 FROM session_sync_tasks WHERE id=? AND room_id=? AND preview_version=?
                AND linked_event_id=? AND task_state='completed_full_body'""",(sid,rid,rev,matched)).fetchone()
            if not done:
                return {'ok':False,'verified_target':True,'reason':'discovery_unresolved'}
        if len(fresh)<unread or matched not in fresh:
            return {'ok':False,'verified_target':True,'reason':'batch_not_complete'}
        # Never promote the whole visible history on first capture to a new incoming batch.
        ids=fresh if position is not None else fresh[-unread:]
        self.saved+=len(ids)
        return {'ok':True,'verified_target':True,'room_id':rid,'new_event_ids':ids,'inserted':len(ids),
                'first_event_id':ids[0],'last_event_id':ids[-1]}


def page_keys_belong_to_room(db,rid,rows):
    keys=[r[0] for r in rows if r[1] in ('self','other') and r[0]]
    if not keys:
        return True
    marks=','.join('?' for _ in keys)
    return not db.execute(f'''SELECT 1 FROM events WHERE room!=? AND message_key IN ({marks}) LIMIT 1''',
                          (rid,*keys)).fetchone()


def complete(db,rid):
    import auto_sync
    import group_rules as gr
    rule = dm.get(db, rid)
    grule = gr.get(db, rid) if not rule else None
    changed_ts = (rule.get('changed') if rule else None) or (grule.get('changed') if grule else None)
    cutoff = (float(changed_ts) - 5.0) if changed_ts else None
    pending='pending_work' if db.execute("SELECT 1 FROM sqlite_master WHERE name='pending_work'").fetchone() else 'pending'
    if db.execute('SELECT 1 FROM sqlite_master WHERE name=?',(pending,)).fetchone():
        if cutoff is not None and pending == 'pending_work':
            # Historical pre-authorization pending items are isolated; any new/untimestamped pending strictly blocks!
            if db.execute(
                "SELECT 1 FROM pending_work WHERE room=? AND (first_seen IS NULL OR coalesce(unixepoch(first_seen), 0) >= ?) LIMIT 1",
                (rid, cutoff),
            ).fetchone():
                return False
        else:
            if db.execute(f'SELECT 1 FROM {pending} WHERE room=? LIMIT 1',(rid,)).fetchone():
                return False
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_gaps'").fetchone():
        if cutoff is not None:
            # Historical pre-authorization sync gaps are isolated; any post-authorization or untimestamped gap strictly blocks!
            if db.execute(
                "SELECT 1 FROM sync_gaps WHERE room=? AND state!='resolved' AND (started_at IS NULL OR started_at >= ?) LIMIT 1",
                (rid, cutoff),
            ).fetchone():
                return False
        else:
            if db.execute("SELECT 1 FROM sync_gaps WHERE room=? AND state!='resolved' LIMIT 1",(rid,)).fetchone():
                return False
    inc, inc_info = auto_sync.has_incomplete_batch(db, rid)
    if inc:
        if cutoff is not None and inc_info and inc_info.get('last_incoming_at') is not None and float(inc_info['last_incoming_at']) < cutoff:
            return True
        return False
    return True


def install(db):
    with db:
        dm.install(db)
        db.execute('''CREATE TABLE IF NOT EXISTS inbox_draft_jobs(
            tail INTEGER PRIMARY KEY, room INTEGER NOT NULL, event_ids TEXT NOT NULL,
            source TEXT NOT NULL, created REAL NOT NULL, status TEXT NOT NULL,
            decision_id INTEGER, draft_id TEXT, next_check REAL NOT NULL, consent_epoch REAL NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS inbox_draft_consent(
            id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL,
            epoch REAL NOT NULL, model TEXT NOT NULL, endpoint TEXT NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS inbox_draft_grants(
            epoch REAL PRIMARY KEY, target TEXT NOT NULL, event_floor INTEGER NOT NULL,
            granted_at REAL NOT NULL, revoked_at REAL)''')
        db.execute("""CREATE TABLE IF NOT EXISTS inbox_group_grants(
            room INTEGER PRIMARY KEY, epoch REAL NOT NULL, event_floor INTEGER NOT NULL,
            granted_at REAL NOT NULL)""")


def set_group_consent(db,rid,enabled):
    """A direct-chat grant never silently enables group uploads."""
    install(db)
    with db:
        db.execute('BEGIN IMMEDIATE')
        if not enabled:
            db.execute('DELETE FROM inbox_group_grants WHERE room=?',(rid,))
            return {'ok':True,'enabled':False}
        import account_guard as _ag
        _acct_g = _ag.resolve_db_account_id(db)
        row=db.execute("""SELECT d.epoch FROM inbox_draft_consent d JOIN inbox_draft_grants g ON g.epoch=d.epoch
            JOIN conversations c ON c.id=? AND c.platform='dingtalk' AND c.account_id=?
            WHERE d.enabled=1 AND d.id=1 AND g.revoked_at IS NULL AND c.kind='group'
              AND c.identity_status IN ('confirmed','inferred')""",(rid,_acct_g)).fetchone()
        if not row:
            return {'ok':False,'error':'请先核实群聊并授权云端草稿'}
        db.execute('INSERT OR REPLACE INTO inbox_group_grants SELECT ?,?,coalesce(max(id),0),? FROM events',
                   (rid,row[0],time.time()))
    return {'ok':True,'enabled':True}


def _room_granted(db,rid,kind,ids,epoch,created):
    import account_guard as _ag
    _acct_r = _ag.resolve_db_account_id(db)
    actual=db.execute("""SELECT kind FROM conversations WHERE id=? AND platform='dingtalk'
        AND account_id=? AND identity_status IN ('confirmed','inferred')""",(rid,_acct_r)).fetchone()
    if not actual or actual[0]!=kind or not ids:
        return False
    if kind=='direct':
        return True
    return kind=='group' and bool(db.execute("""SELECT 1 FROM inbox_group_grants WHERE room=? AND epoch=?
        AND event_floor<? AND granted_at<=?""",(rid,epoch,min(ids),created)).fetchone())


def consent(db):
    install(db)
    return tuple(db.execute('SELECT enabled,epoch,model,endpoint FROM inbox_draft_consent WHERE id=1').fetchone() or (0,0,'',''))


def _target(model, endpoint):
    return hashlib.sha256(json.dumps([model, endpoint]).encode()).hexdigest()


def _capture_grant(db, rid, ids):
    """Use the first observation, not when a delayed window finally became readable."""
    enabled, epoch, model, endpoint = consent(db)
    if not enabled:
        return 0
    row = db.execute('SELECT event_floor,granted_at FROM inbox_draft_grants WHERE epoch=? AND target=? AND revoked_at IS NULL',
                     (epoch,_target(model,endpoint))).fetchone()
    if not row or min(ids) <= row[0]:
        return 0
    if db.execute("SELECT 1 FROM conversations WHERE id=? AND kind='group'",(rid,)).fetchone():
        group=db.execute('SELECT event_floor,granted_at FROM inbox_group_grants WHERE room=? AND epoch=?',(rid,epoch)).fetchone()
        if not group or min(ids)<=group[0]:
            return 0
        row=group
    marks = ','.join('?'*len(ids))
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='multichannel_candidates'").fetchone():
        notifications.reconcile_multichannel_with_events(db,rid)
        if db.execute(f'''SELECT 1 FROM multichannel_candidates WHERE room_id=?
                AND channel IN ('notification_banner','session_list') AND detected_at<?
                AND matched_event_id IN ({marks}) LIMIT 1''',(rid,row[1],*ids)).fetchone():
            return 0
        # An unresolved pre-grant banner or unread at the same boundary is a
        # veto, not proof of a match. Missing text cannot create permission.
        if db.execute('''SELECT 1 FROM multichannel_candidates m
                JOIN context_events first ON first.room=m.room_id AND first.id=?
                WHERE m.room_id=? AND m.detected_at<? AND m.platform='dingtalk'
                  AND ((m.channel='session_list' AND m.unread_hint>0) OR m.channel='notification_banner')
                  AND m.matched_event_id IS NULL AND m.status!='IGNORED'
                  AND m.baseline_max_event_id<first.id
                  AND m.baseline_max_position IS (SELECT max(position) FROM context_events
                        WHERE room=first.room AND position<first.position) LIMIT 1''',
                (ids[0],rid,row[1])).fetchone():
            return 0
    return epoch


def is_gpt_master_explicitly_disabled(db):
    """P0-05: True when the user explicitly turned OFF the GPT master switch (must NEVER be silently re-enabled!)."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_consent'").fetchone():
        return False
    row = db.execute("SELECT enabled FROM inbox_draft_consent WHERE id=1").fetchone()
    if row and int(row[0] or 0) == 1:
        return False
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_state'").fetchone():
        sr = db.execute("SELECT value FROM sync_state WHERE key='gpt_master_user_disabled'").fetchone()
        if sr and str(sr[0]).strip() == '1':
            return True
    if row and int(row[0] or 0) == 0 and db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_grants'").fetchone():
        if db.execute("SELECT 1 FROM inbox_draft_grants WHERE revoked_at IS NOT NULL LIMIT 1").fetchone():
            return True
    return False


def set_consent(db, enabled, *, _locked=False):
    """A new grant covers future observations only, never a revoked job.
    Build 4054 #2: Supports `_locked=True` so contact/group auth writes and GPT consent
    commit or roll back in ONE single atomic SQLite transaction!"""
    import ai_config
    from contextlib import nullcontext
    if _locked:
        if not db.in_transaction:
            raise RuntimeError('missing transaction')
    else:
        install(db)
    cfg=ai_config.load_unified_config(db=db,key_status_override='key_missing') if enabled else {}
    if enabled and (not cfg.get('base_url_valid') or not cfg.get('model')):
        return {'ok':False,'error':'请先确认模型和接口地址'}
    model=cfg.get('model','')
    endpoint=cfg.get('base_url','')
    with nullcontext() if _locked else db:
        if not _locked:
            db.execute('BEGIN IMMEDIATE')
        cur=db.execute('SELECT enabled,epoch,model,endpoint FROM inbox_draft_consent WHERE id=1').fetchone()
        target=_target(model,endpoint)
        has_sync_state = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_state'").fetchone())
        if cur and bool(cur[0])==bool(enabled) and (not enabled or (
                cur[2]==model and cur[3]==endpoint and db.execute('''SELECT 1 FROM inbox_draft_grants
                    WHERE epoch=? AND target=? AND revoked_at IS NULL''',(cur[1],target)).fetchone())):
            if has_sync_state:
                db.execute("INSERT OR REPLACE INTO sync_state(key,value) VALUES('gpt_master_user_disabled',?)", ('0' if enabled else '1',))
            return {'ok':True,'enabled':bool(enabled),'epoch':cur[1],'rebound':0,'idempotent':True}
        now=time.time()
        epoch=max(now, math.nextafter(cur[1], math.inf) if cur else 0)
        if cur and cur[0]:
            db.execute('UPDATE inbox_draft_grants SET revoked_at=? WHERE epoch=?',(now,cur[1]))
            db.execute("""UPDATE inbox_draft_jobs SET status='awaiting_cloud_consent'
                WHERE consent_epoch=? AND status IN ('pending_analysis','waiting_batch')""",(cur[1],))
        db.execute('INSERT OR REPLACE INTO inbox_draft_consent VALUES(1,?,?,?,?)',
                   (int(enabled),epoch,model,endpoint))
        if has_sync_state:
            db.execute("INSERT OR REPLACE INTO sync_state(key,value) VALUES('gpt_master_user_disabled',?)", ('0' if enabled else '1',))
        if enabled:
            floor=db.execute('SELECT coalesce(max(id),0) FROM events').fetchone()[0]
            db.execute('INSERT INTO inbox_draft_grants VALUES(?,?,?,?,NULL)',(epoch,target,floor,now))
    return {'ok':True,'enabled':enabled,'epoch':epoch,'rebound':0}


def _grant_covers_job(db,epoch,created,ids):
    # Old versions could rebind an old job to a new epoch. Check both the
    # original capture boundary and the grant, even for queued legacy jobs.
    if not epoch or not ids:
        return False
    row=db.execute('''SELECT g.target,c.model,c.endpoint FROM inbox_draft_grants g
        JOIN inbox_draft_consent c ON c.epoch=g.epoch AND c.enabled=1 AND c.id=1
        WHERE g.epoch=? AND g.revoked_at IS NULL AND g.event_floor<? AND g.granted_at<=?''',
        (epoch,min(ids),created)).fetchone()
    return bool(row and row[0]==_target(row[1],row[2]))


def handoff_observed_window(db,rid,rows,new_ids,baseline,*,independent=False):
    """Bind a passive capture to a real new tail, not a selection or an old page."""
    if not new_ids or not complete(db,rid):
        return False
    visible=[r for r in rows if r[1] in ('other','self')]
    if not visible or not visible[-1][0] or visible[-1][1]!='other':
        return False
    tail=db.execute('''SELECT id,position FROM context_events WHERE room=? AND position IS NOT NULL
                     ORDER BY position DESC,id DESC LIMIT 1''',(rid,)).fetchone()
    if not tail or tail[0] not in new_ids:
        return False
    # An AI draft batch must contain incoming messages only, never self echoes.
    marks=','.join('?'*len(new_ids))
    dirs=dict(db.execute(f'SELECT id,direction FROM events WHERE id IN ({marks})',tuple(new_ids)).fetchall())
    ids=[i for i in new_ids if dirs.get(i)=='other']
    if tail[0] not in ids:
        return False
    notifications.reconcile_multichannel_with_events(db,rid)
    banner=db.execute('''SELECT candidate_id,baseline_max_position FROM multichannel_candidates
        WHERE room_id=? AND matched_event_id=? AND channel='notification_banner' AND status='MERGED'
        AND baseline_max_position IS NOT NULL AND detected_at BETWEEN ? AND ? ORDER BY id DESC LIMIT 1''',
        (rid,tail[0],time.time()-1800,time.time()+5)).fetchone()
    if not independent and not banner:
        return False
    anchor=db.execute('''SELECT id,position FROM context_events WHERE room=? AND position IS NOT NULL AND '''+
        ('id=?' if independent else 'position=?'),(rid,baseline if independent else banner[1])).fetchone()
    if not anchor or anchor[0] in new_ids:
        return False
    seq=db.execute('''SELECT id,message_key,direction,body FROM context_events WHERE room=? AND position>=?
                    ORDER BY position,id''',(rid,anchor[1])).fetchall()
    if (len(seq)<2 or len(seq)>len(visible) or seq[-1][0]!=tail[0]
            or any(not e[1] or (e[1],e[2],e[3])!=(v[0],v[1],v[3]) for e,v in zip(seq,visible[-len(seq):]))
            or any(e[0] not in new_ids or e[2]!='other' for e in seq[1:])):
        return False
    ids=[e[0] for e in seq[1:]]
    session=db.execute(f'''SELECT 'session:'||s.id||':'||s.preview_version FROM session_sync_tasks s
        WHERE s.room_id=? AND s.linked_event_id=? AND s.task_state='completed_full_body'
        AND (s.last_changed_at BETWEEN datetime('now','-5 minutes') AND datetime('now','+5 seconds')
          OR EXISTS (SELECT 1 FROM session_sync_batches b JOIN background_task_queue q
             ON json_extract(q.payload_json,'$.source_key')='session:'||s.id||':'||s.preview_version
             JOIN conversations c ON c.id=s.room_id AND c.platform=q.platform AND c.account_id=q.account_id
             WHERE b.task_id=s.id AND b.room_id=s.room_id AND b.latest_preview_hash=s.preview_hash
             AND q.room_id=s.room_id AND q.room_title=s.title AND q.task_type='select_session'
             AND q.state IN ('DEGRADED_UNSUPPORTED','QUEUED','PAUSED_UNREADABLE')
             AND b.superseded_by_batch_id IS NULL AND b.integrity_status='complete_verified'
             AND b.tail_preview_matched=1 AND b.baseline_bridge_verified=1 AND b.baseline_event_id=?
             AND b.expected_incoming_count=? AND b.expected_incoming_count=json_extract(q.payload_json,'$.unread_before')
             AND {ops._NEWER_INCOMPLETE_SQL}))''',
        (rid,tail[0],anchor[0],len(ids))).fetchone()
    if not banner and not session:
        return False
    source='independent_chat_window' if independent else 'natural_open_banner'
    keys=[r[0] for r in (banner,session) if r]
    install(db)
    grant=_capture_grant(db,rid,ids)
    limits=_burst_limits(db,rid,ids,source)
    with db:
        db.execute('BEGIN IMMEDIATE')
        if not current(db,rid,ids) or not _insert_job(db,rid,ids,source,grant,limits):
            return False
        for key in keys:
            db.execute('''UPDATE background_task_queue SET state='DONE',reason=?,updated_at=?,
                payload_json=json_set(payload_json,'$.prior_navigation',reason,'$.verified_tail',?)
                WHERE room_id=? AND json_extract(payload_json,'$.source_key')=?
                AND state IN ('DEGRADED_UNSUPPORTED','QUEUED','PAUSED_UNREADABLE')''',
                ('saved_'+source,ops._now_iso(),tail[0],rid,key))
        linked=db.execute('''UPDATE assistant_read_records SET gpt_status='pending_analysis',
            new_events_fetched=?,first_new_event_id=?,last_new_event_id=?,
            pipeline_steps_json=json_insert(pipeline_steps_json,'$[#]',json_object('step',8,'name',?,'inserted',?))
            WHERE room_id=? AND gpt_status IN ('switch_uncertain','read_incomplete') AND
            json_extract(pipeline_steps_json,'$[1].task_id') IN (SELECT task_id FROM background_task_queue
              WHERE room_id=? AND json_extract(payload_json,'$.verified_tail')=?)''',
            (len(ids),ids[0],tail[0],source,len(ids),rid,rid,tail[0])).rowcount
        if independent and not linked:
            db.execute('''INSERT INTO assistant_read_records(platform,account_id,room_id,room_title,created_at,
                new_events_fetched,first_new_event_id,last_new_event_id,switch_method,gpt_status,pipeline_steps_json)
                SELECT platform,account_id,id,title,?,?,?,?,?,'pending_analysis',? FROM conversations WHERE id=?''',
                (ops._now_iso(),len(ids),ids[0],tail[0],source,json.dumps([{'step':8,'name':source,'inserted':len(ids)}]),rid))
    return True


def reconcile_natural_open(db,rid,new_ids,rows):
    """Close a deferred task only from a verified, newly stored incoming suffix.

    Natural opening is not a successful assistant switch. Keep the failed attempt
    for audit and do not retroactively authorize a paid call for a delayed read.
    """
    if not new_ids or not complete(db,rid):
        return False
    from sidebar_evidence import bind_group_badge
    with db:
        bind_group_badge(db,rid,new_ids)
    # Opening a chat clears its badge and can advance the sidebar revision.
    # Keep the old task only if its own raw last hint proves this exact tail.
    cleared_badge='0'
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='multichannel_candidates'").fetchone():
        cleared_badge='''s.unread=0 AND s.source='session_list' AND b.sync_mode_used='natural_open'
              AND c.kind IN ('direct','group') AND q.platform='dingtalk' AND b.history_isolated=0 AND b.has_gap=0
              AND b.expected_incoming_count=b.verified_incoming_count AND b.fetched_self_count=0
              AND json_extract(q.payload_json,'$.source')='session_list'
              AND json_extract(q.payload_json,'$.batch_id')=b.id
              AND EXISTS (SELECT 1 FROM multichannel_candidates m
                JOIN context_events tail ON tail.room=s.room_id AND tail.id=s.linked_event_id
                WHERE m.candidate_id='MCC-list-'||s.room_id||'-'||json_extract(q.payload_json,'$.source_key')
                  AND m.room_id=s.room_id AND m.platform=q.platform AND m.channel='session_list' AND m.status='MERGED'
                  AND m.matched_event_id=tail.id AND (m.preview_text=s.preview_text OR
                    (c.kind='group' AND m.preview_text IN ('[有人@我] '||s.preview_text,'[@我] '||s.preview_text)
                     AND m.sender_candidate=(SELECT label FROM identities WHERE id=tail.author AND room=tail.room)))
                  AND ((c.kind='direct' AND m.preview_text=tail.body AND m.is_truncated=0)
                    OR (json_extract(m.source_evidences_json,'$[0].preview_match') IN ('exact','line_breaks_flattened','capped_100','mention_inline','mention_exact','mention_extra_review')
                      AND tail.position=b.baseline_position+b.expected_incoming_count
                      AND EXISTS (SELECT 1 FROM multichannel_candidates w WHERE w.room_id=tail.room
                        AND w.channel='chat_window' AND w.message_key=tail.message_key AND w.status='MERGED'
                        AND w.matched_event_id=tail.id)))
                  AND m.baseline_max_event_id=b.baseline_event_id AND m.baseline_max_position=b.baseline_position
                  AND m.unread_hint=b.expected_incoming_count
                  AND json_extract(m.source_evidences_json,'$[0].channel')='session_list'
                  AND json_extract(m.source_evidences_json,'$[0].preview_format')='sidebar_raw_v1'
                  AND json_extract(m.source_evidences_json,'$[0].unread_hint')=m.unread_hint
                  AND json_extract(m.source_evidences_json,'$[0].source_key')=json_extract(q.payload_json,'$.source_key')
                  AND json_extract(q.payload_json,'$.source_key') LIKE 'session:'||s.id||':%'
                  AND CAST(substr(json_extract(q.payload_json,'$.source_key'),length('session:'||s.id||':')+1)
                      AS INTEGER) BETWEEN 1 AND s.preview_version-1)'''
    candidates=db.execute(f'''SELECT q.task_id,q.state,s.linked_event_id,b.baseline_position,
              b.expected_incoming_count,b.baseline_event_id,q.reason,q.payload_json,c.kind,s.preview_text
        FROM background_task_queue q JOIN session_sync_tasks s ON s.room_id=q.room_id
        JOIN session_sync_batches b ON b.task_id=s.id AND b.room_id=s.room_id
        JOIN conversations c ON c.id=s.room_id AND c.account_id=q.account_id AND c.platform=q.platform
        WHERE s.room_id=? AND q.room_id=s.room_id AND q.room_title=s.title AND c.title=s.title
          AND q.state IN ('DEGRADED_UNSUPPORTED','QUEUED','PAUSED_UNREADABLE') AND q.task_type='select_session'
          AND coalesce(q.lease_owner,'')=''
          AND s.task_state='completed_full_body' AND b.integrity_status='complete_verified'
          AND (json_extract(q.payload_json,'$.source_key')='session:'||s.id||':'||s.preview_version
            OR ({cleared_badge}))
          AND b.superseded_by_batch_id IS NULL AND b.latest_preview_hash=s.preview_hash
          AND b.baseline_bridge_verified=1 AND b.tail_preview_matched=1
          AND b.expected_incoming_count=json_extract(q.payload_json,'$.unread_before')
          AND b.expected_incoming_count>0
          AND {ops._NEWER_INCOMPLETE_SQL}
          ORDER BY b.id DESC LIMIT 1''',(rid,)).fetchone()
    if not candidates:
        return handoff_observed_window(db,rid,rows,new_ids,None)
    tid,state,tail,pos,count,base,reason,payload,kind,preview=candidates
    visible=[r for r in rows if r[1] in ('other','self')]
    stored=db.execute('''SELECT id,message_key,direction,body FROM context_events
        WHERE room=? AND position>=? ORDER BY position,id''',(rid,pos)).fetchall()
    if (len(stored)!=count+1 or stored[0][0]!=base or stored[-1][0]!=tail or len(visible)<count
            or any(e[0] not in new_ids or not e[1] or (e[1],e[2],e[3])!=(v[0],'other',v[3]) or v[1]!='other'
                   for e,v in zip(stored[1:],visible[-count:]))):
        return False
    ids=[e[0] for e in stored[1:]]
    if kind=='group':
        from sidebar_evidence import preview_relation
        label=visible[-1][2]
        if not preview_relation(preview,visible[-1][3],label) and not (len(ids)==1 and db.execute('''
            SELECT 1 FROM message_relations r JOIN multichannel_candidates m ON m.matched_event_id=r.event_id
              AND m.room_id=r.room AND m.channel='session_list' AND m.status='MERGED'
            WHERE r.event_id=? AND r.room=? AND r.source='sidebar_badge' AND r.active=1 AND m.sender_candidate=?
              AND m.preview_text IN (?, '[有人@我] '||?, '[@我] '||?)''',(tail,rid,label,preview,preview,preview)).fetchone()):
            return False
        authors=db.execute('''SELECT i.label FROM context_events e JOIN identities i
            ON i.id=e.author AND i.room=e.room WHERE e.room=? AND e.position>?
            ORDER BY e.position,e.id''',(rid,pos)).fetchall()
        if [a[0] for a in authors]!=[r[2] for r in visible[-count:]]:
            return False
    install(db)
    ts=time.time()
    grant=_capture_grant(db,rid,ids)
    with db:
        changed=db.execute('''UPDATE background_task_queue SET state='DONE',reason='saved_on_natural_open',
            updated_at=?,payload_json=json_set(payload_json,'$.prior_navigation',?,'$.verified_tail',?)
            WHERE task_id=? AND state=? AND payload_json=? AND coalesce(lease_owner,'')='' ''',
            (ops._now_iso(),reason,tail,tid,state,payload)).rowcount
        if not changed:
            return False
        _insert_job(db,rid,ids,'natural_open',grant,(0,0))
        db.execute('''UPDATE assistant_read_records SET gpt_status='pending_analysis',
            unread_before=?,new_events_fetched=?,first_new_event_id=?,last_new_event_id=?,
            pipeline_steps_json=json_insert(pipeline_steps_json,'$[#]',json_object('step',8,'name','saved_on_natural_open','inserted',?))
            WHERE id=(SELECT max(id) FROM assistant_read_records WHERE room_id=? AND gpt_status IN ('switch_uncertain','read_incomplete')
              AND json_extract(pipeline_steps_json,'$[1].task_id')=?)''',(count,count,ids[0],tail,count,rid,tid))
    return True


def repair_badge_review(db,batch_id):
    """Local-only recovery of a missed handoff. Never requeue old messages for the cloud."""
    from sidebar_evidence import bind_group_badge
    import decision_engine as de
    if db.in_transaction:
        raise ValueError('requires_idle_connection')
    with db:
        db.execute('BEGIN IMMEDIATE')
        rows=db.execute('''SELECT b.room_id,b.baseline_position,b.verified_incoming_count,s.linked_event_id,q.task_id
            FROM session_sync_batches b JOIN session_sync_tasks s ON s.id=b.task_id AND s.room_id=b.room_id
            JOIN background_task_queue q ON q.room_id=b.room_id AND q.room_title=s.title
                AND json_extract(q.payload_json,'$.batch_id')=b.id
            WHERE b.id=? AND b.sync_mode_used='natural_open' AND b.integrity_status='complete_verified'
              AND s.task_state='completed_full_body' AND s.unread=0 AND s.awaiting_new_event=0
              AND q.state='DONE' AND q.reason='superseded_by_completed_full_body'
              AND q.platform='dingtalk' AND q.account_id=c.account_id AND coalesce(q.lease_owner,'')=''
              AND json_extract(q.payload_json,'$.superseded_by_event_id')=s.linked_event_id
              AND json_extract(q.payload_json,'$.unread_before')=b.verified_incoming_count
              AND NOT EXISTS (SELECT 1 FROM inbox_draft_jobs j WHERE j.tail=s.linked_event_id)''',(batch_id,)).fetchall()
        if len(rows)!=1:
            return False
        rid,pos,count,tail,task=rows[0]
        ids=[x[0] for x in db.execute('SELECT id FROM context_events WHERE room=? AND position>? ORDER BY position,id',(rid,pos))]
        if not ids or len(ids)!=count or ids[-1]!=tail or not current(db,rid,ids):
            return False
        prior=db.execute("""SELECT trigger_event_ids_json FROM message_decisions WHERE room_id=?
            AND validity_state='valid' AND decision_status='NO_REPLY_NEEDED' ORDER BY id DESC LIMIT 1""",(rid,)).fetchone()
        if not prior or json.loads(prior[0])!=ids:
            return False
        if bind_group_badge(db,rid,ids)!='mention_extra_review':
            db.rollback()
            return False
        decision=de.decide_for_room(db,rid,target_event_ids=ids,force_recompute=True,actor='local_badge_review')
        if (not db.in_transaction or decision.get('decision_status')!='MANUAL_REVIEW'
                or decision.get('trigger_event_ids')!=ids or not decision.get('needs_reply')
                or any(decision.get(k,True) for k in ('allow_draft','allow_cloud_analysis','auto_reply_candidate'))):
            raise ValueError('review_not_safe')
        ts=time.time()
        db.execute("INSERT INTO inbox_draft_jobs VALUES(?,?,?,'natural_open',?,'manual_review',?,NULL,?,0)",
                   (tail,rid,json.dumps(ids),ts,decision['decision_id'],ts))
        db.execute('''UPDATE background_task_queue SET reason='saved_on_natural_open',updated_at=?,
            payload_json=json_set(payload_json,'$.prior_completion',reason,'$.verified_tail',?,
            '$.lifecycle_status','recovered_manual_review') WHERE task_id=?''',(ops._now_iso(),tail,task))
        return True


def _direct_peer(db, rid, ids):
    """Require one verified human identity throughout the actual consecutive tail."""
    import account_guard as _ag
    acct = _ag.resolve_db_account_id(db, None, allow_legacy_default=False)
    rows=db.execute('''SELECT e.id,e.author,CASE WHEN coalesce(l.person_id,i.person)=i.person
                         AND e.direction='other' AND coalesce(e.message_key,'')!='' THEN i.person END
        FROM canonical_events e
        LEFT JOIN identities i ON i.id=e.author AND i.room=e.room AND i.sender_type='human'
        LEFT JOIN identity_links l ON l.identity_id=e.author
        JOIN conversations c ON c.id=e.room
        WHERE e.room=? AND e.position IS NOT NULL AND c.platform='dingtalk' AND c.account_id=?
          AND c.kind='direct' AND c.identity_status IN ('confirmed','inferred')
        ORDER BY e.position DESC,e.id DESC LIMIT ?''',(rid,acct,len(ids))).fetchall()
    if (not rows or [r[0] for r in reversed(rows)]!=ids or not rows[0][2]
            or any(r[1:]!=rows[0][1:] for r in rows)):
        return None
    return rows[0][2]


def _pending_prefix(db, rid, ids, source, epoch, ts, gap, span):
    # Called under the writer lock. Don't reclaim a worker's paid or finished job.
    prior=db.execute('''SELECT tail,event_ids,created FROM inbox_draft_jobs
        WHERE room=? AND source=? AND consent_epoch=? AND draft_id IS NULL
          AND status IN ('pending_analysis','waiting_batch') AND created BETWEEN ? AND ?
          AND tail=(SELECT id FROM context_events WHERE room=? AND position IS NOT NULL
                    ORDER BY position DESC,id DESC LIMIT 1 OFFSET ?)''',
        (rid,source,epoch,ts-gap,ts,rid,len(ids))).fetchone()
    if not prior:
        return []
    prefix=json.loads(prior[1])
    joined=prefix+ids
    if (not prefix or prefix[-1]!=prior[0] or len(joined)>30 or not current(db,rid,joined)
            or not _direct_peer(db,rid,joined)):
        return []
    marks=','.join('?'*len(prefix))
    first=db.execute(f'SELECT min(created) FROM inbox_draft_jobs WHERE room=? AND tail IN ({marks})',
                     (rid,*prefix)).fetchone()[0]
    if first < ts-span:
        return []
    # A burst must not cross the original permission boundary.
    if epoch:
        grant=db.execute('''SELECT event_floor,granted_at FROM inbox_draft_grants
                            WHERE epoch=? AND revoked_at IS NULL''',(epoch,)).fetchone()
        if not grant or min(prefix)<=grant[0] or first<grant[1]:
            return []
    elif db.execute('SELECT 1 FROM inbox_draft_consent WHERE epoch>?',(first,)).fetchone():
        return []
    return prefix


def _burst_limits(db,room_id,ids,source):
    gap=span=0
    if source in ('current','independent_chat_window') and (peer:=_direct_peer(db,room_id,ids)):
        import decision_engine as de
        policy=de.resolve_effective_policy(db,room_id=room_id,person_id=peer,room_kind='direct')
        span=max(0,min(30,float(policy.get('burst_max_wait_sec',30))))
        gap=max(0,min(span,float(policy.get('burst_wait_sec',5))))
    return gap,span


def _insert_job(db,rid,ids,source,epoch,limits):
    """Caller holds the write lock; keep the read audit and supersession atomic."""
    gap,span=limits
    ts=time.time()
    rule=dm.get(db,rid)
    if rule:
        gap,span=rule['gap'],30
    if epoch and not db.execute('SELECT 1 FROM inbox_draft_consent WHERE enabled=1 AND epoch=?',(epoch,)).fetchone():
        epoch=0
    prefix=_pending_prefix(db,rid,ids,source,epoch,ts,gap,span) if gap else []
    first=ts
    if rule and prefix:
        prev=db.execute('SELECT first_at FROM dm_job_rules WHERE tail=? AND revision=?',
                        (prefix[-1],rule['revision'])).fetchone()
        if prev and min(prefix)>rule['floor']:
            first=prev[0]
        else:
            prefix=[]
    due=min(ts+gap,first+span)
    created=db.execute("INSERT OR IGNORE INTO inbox_draft_jobs VALUES(?,?,?,?,?,'pending_analysis',NULL,NULL,?,?)",
                       (ids[-1],rid,json.dumps(prefix+ids),source,ts,due,epoch)).rowcount
    if created and rule:
        db.execute('INSERT INTO dm_job_rules VALUES(?,?,?,?)',(ids[-1],rule['revision'],first,due))
    if created and prefix:
        prev_st_row = db.execute("SELECT status FROM inbox_draft_jobs WHERE tail=?", (prefix[-1],)).fetchone()
        prev_st = str(prev_st_row[0] or '') if prev_st_row else ''
        if prev_st == 'generating':
            db.execute("UPDATE inbox_draft_jobs SET status='superseded_by_new_message' WHERE tail=? AND status='generating'",(prefix[-1],))
        else:
            db.execute("UPDATE inbox_draft_jobs SET status='merged_into_next' WHERE tail=? AND status IN ('pending_analysis','waiting_batch')",(prefix[-1],))
        if source!='current':
            db.execute("""UPDATE assistant_read_records SET gpt_status='merged_into_next',
                pipeline_steps_json=json_insert(pipeline_steps_json,'$[#]',json_object(
                    'step',11,'name','merged_into_next','next_tail',?))
                WHERE room_id=? AND last_new_event_id=? AND gpt_status IN ('pending_analysis','waiting_batch')""",
                (ids[-1],rid,prefix[-1]))
    if created:
        # Build 4057 #05: Immediately invalidate any older unsent `draft_ready` / `generating` jobs in this room
        # so an obsolete draft generated before this new message arrived can NEVER be directly sent!
        has_claims = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_claims'").fetchone())
        stale_rows = db.execute(
            "SELECT tail, status FROM inbox_draft_jobs WHERE room=? AND tail<? AND status IN ('draft_ready','generating')",
            (rid, ids[-1]),
        ).fetchall()
        for old_tail, old_st in stale_rows:
            if has_claims and db.execute("SELECT 1 FROM ack_claims WHERE tail=?", (old_tail,)).fetchone():
                continue
            if old_st == 'generating':
                db.execute(
                    "UPDATE inbox_draft_jobs SET status='superseded_by_new_message' WHERE tail=? AND status='generating'",
                    (old_tail,),
                )
            elif old_st == 'draft_ready':
                db.execute(
                    "UPDATE inbox_draft_jobs SET status='draft_stale' WHERE tail=? AND status='draft_ready'",
                    (old_tail,),
                )
    return created


def _has_inflight_generating_in_room(db, rid):
    try:
        return bool(db.execute("SELECT 1 FROM inbox_draft_jobs WHERE room=? AND status='generating' LIMIT 1", (rid,)).fetchone())
    except sqlite3.Error:
        return False


def enqueue_current_suffix(db,rid,additions,new_ids):
    # A newly observed self reply closes its preceding burst. Only a complete,
    # fresh incoming suffix can start a new job; don't bridge missing rows.
    if not additions or any(eid not in new_ids or direction not in ('other','self')
                            for eid,direction in additions):
        return False
    offset=max((n+1 for n,(_,d) in enumerate(additions) if d=='self'),default=0)
    ids=[eid for eid,_ in additions[offset:]]
    return bool(ids and enqueue_draft(db,rid,ids,source='current')['ok'])


def enqueue_draft(db,room_id,new_event_ids,source='assistant',**unused):
    ids=list(new_event_ids)
    if not ids or not current(db,room_id,ids):
        return {'ok':False,'gpt_status':'stale_or_incomplete'}
    epoch=_capture_grant(db,room_id,ids)
    limits=_burst_limits(db,room_id,ids,source)
    with db:
        db.execute('BEGIN IMMEDIATE')
        if not current(db,room_id,ids):
            return {'ok':False,'gpt_status':'stale_or_incomplete'}
        _insert_job(db,room_id,ids,source,epoch,limits)
    st,dec,draft=db.execute('SELECT status,decision_id,draft_id FROM inbox_draft_jobs WHERE tail=?',(ids[-1],)).fetchone()
    return {'ok':True,'gpt_status':st,'decision_id':dec,'draft_id':draft or ''}


def current(db,rid,ids):
    tail=db.execute("""SELECT id,direction FROM context_events WHERE room=? AND position IS NOT NULL
        ORDER BY position DESC,id DESC LIMIT ?""",(rid,len(ids))).fetchall()
    return bool(ids and [(r[0],r[1]) for r in tail[::-1]]==[(eid,'other') for eid in ids] and complete(db,rid))


def finish_job(db,tail,status,decision=None,draft=None,*,expected_epoch=None,claimed=False,reason=None,only_from_statuses=None):
    # Build 4058 P0-01: NEVER allow `interrupted_check_manually` to clobber a job that is STILL actively
    # owned by a live worker thread or JUST completed within the in-process handoff window!
    if status == 'interrupted_check_manually':
        r_row = db.execute("SELECT room FROM inbox_draft_jobs WHERE tail=?", (tail,)).fetchone()
        r_id = int(r_row[0]) if r_row else -1
        if _is_tail_live_in_process(_db_key(db), tail, r_id):
            return 'not_claimed'
    guard=''
    args=(status,decision,draft,time.time()+3,tail)
    if expected_epoch is not None:
        guard=" AND consent_epoch=? AND status "+("IN ('generating','superseded_by_new_message')" if claimed else "IN ('pending_analysis','waiting_batch')")
        args+=(expected_epoch,)
    else:
        eff_from = tuple(only_from_statuses) if only_from_statuses else (('generating',) if status == 'interrupted_check_manually' else ())
        if eff_from:
            marks = ','.join('?' * len(eff_from))
            guard = f" AND status IN ({marks})"
            args += eff_from
    with db:
        if not db.execute('''UPDATE inbox_draft_jobs SET status=?,decision_id=coalesce(?,decision_id),draft_id=coalesce(?,draft_id),next_check=?
                      WHERE tail=?'''+guard,args).rowcount:
            return 'not_claimed'
        # P0-06: Zero silent drops! Any generation/analysis failure or Keychain block on an active job
        # automatically opens an inbox_review fallback card so the user is notified and can reply safely.
        if status in ('manual_review', 'interrupted_check_manually', 'draft_failed', 'analysis_error', 'keychain_confirmation_required'):
            rev_reason = reason
            if not rev_reason:
                rev_reason = {
                    'interrupted_check_manually': 'interrupted',
                    'draft_failed': 'ai_failed',
                    'analysis_error': 'ai_failed',
                    'keychain_confirmation_required': 'keychain_blocked',
                }.get(status, 'decision')
            db.execute('''INSERT OR IGNORE INTO inbox_review(tail,room,reason,opened)
                SELECT tail,room,?,? FROM inbox_draft_jobs WHERE tail=?''',
                (rev_reason, time.time(), tail))
        try:
            import message_ledger as ml
            ml.sync_from_inbox_job(db, tail, status, reason=reason or status, decision_id=decision, draft_id=draft)
        except Exception:
            pass
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='assistant_read_records'").fetchone():
            for rec,raw in db.execute('''SELECT id,pipeline_steps_json FROM assistant_read_records
                    WHERE last_new_event_id=? AND room_id=(SELECT room FROM inbox_draft_jobs WHERE tail=?)''',(tail,tail)).fetchall():
                steps=[x for x in json.loads(raw) if x.get('step')!=11]
                steps.append({'step':11,'name':'gpt_analyze_and_draft','ok':bool(draft),'status':status})
                db.execute('''UPDATE assistant_read_records SET gpt_status=?,decision_id=coalesce(?,decision_id),
                              draft_id=?,pipeline_steps_json=? WHERE id=?''',(status,decision,draft or '',json.dumps(steps),rec))
    if status in ('draft_ready', 'manual_review'):
        _w_room = 0
        try:
            _wr = db.execute('SELECT room FROM inbox_draft_jobs WHERE tail=?', (tail,)).fetchone()
            _w_room = int(_wr[0]) if (_wr and _wr[0]) else 0
        except sqlite3.Error:
            pass
        notify_draft_ready(_w_room, tail)
    return status


_DRAFT_READY_WAKE = threading.Event()
_LAST_DRAFT_READY_MONOTONIC = 0.0
_LAST_DRAFT_READY_INFO = (0, 0)  # (room_id, tail)


def notify_draft_ready(room_id=0, tail=0):
    """4077: Immediately wake the listener loop the instant a GPT draft finishes (<5ms wakeup)."""
    global _LAST_DRAFT_READY_MONOTONIC, _LAST_DRAFT_READY_INFO
    _LAST_DRAFT_READY_MONOTONIC = time.monotonic()
    _LAST_DRAFT_READY_INFO = (int(room_id or 0), int(tail or 0))
    _DRAFT_READY_WAKE.set()


def wait_draft_ready_wake(timeout):
    """Sleep up to `timeout` seconds, returning True immediately if a draft became ready."""
    t = max(0.0, float(timeout or 0.0))
    if _DRAFT_READY_WAKE.wait(t):
        _DRAFT_READY_WAKE.clear()
        return True
    return False


def has_fresh_draft_ready_wake(max_age=3.0):
    return _LAST_DRAFT_READY_MONOTONIC > 0.0 and (time.monotonic() - _LAST_DRAFT_READY_MONOTONIC) <= float(max_age)


def reset_draft_ready_wake():
    global _LAST_DRAFT_READY_MONOTONIC, _LAST_DRAFT_READY_INFO
    _DRAFT_READY_WAKE.clear()
    _LAST_DRAFT_READY_MONOTONIC = 0.0
    _LAST_DRAFT_READY_INFO = (0, 0)


def _draft_speaker(db,rid,ids,kind,person):
    if kind=='direct':
        return bool(person and _direct_peer(db,rid,ids)==person)
    if kind!='group' or not person or not ids:
        return False
    import group_rules as gr
    grule = gr.get(db, rid)
    if grule and grule['mode'] in ('at_auto', 'all_auto', 'draft'):
        return gr.verified_group_speaker(db, rid, ids, person, grule['mode'])
    # Do not treat a mention typed in plain text as a verified group address.
    q=','.join('?'*len(ids))
    rows=db.execute(f"""SELECT e.id,i.id,i.person FROM context_events e
        JOIN identities i ON i.id=e.author AND i.room=e.room
        LEFT JOIN identity_links l ON l.identity_id=i.id
        WHERE e.room=? AND e.id IN ({q}) AND e.direction='other'
        AND coalesce(e.message_key,'')!='' AND i.sender_type='human'
        AND i.person=? AND coalesce(l.person_id,i.person)=i.person
        AND coalesce(i.auto_link_blocked,0)=0 ORDER BY e.position,e.id""",(rid,*ids,person)).fetchall()
    if [x[0] for x in rows]!=ids or len({x[1] for x in rows})!=1:
        return False
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='message_relations'").fetchone():
        return False
    import account_guard as _ag
    _acct_m = _ag.resolve_db_account_id(db)
    addressed=db.execute(f"""SELECT m.event_id,m.target_person_id,p.kind,m.confidence FROM message_relations m
        LEFT JOIN people p ON p.id=m.target_person_id AND p.platform='dingtalk' AND p.account_id=?
        WHERE m.room=? AND m.active=1 AND m.event_id IN ({q})
          AND m.relation_type IN ('mention','at_mention','quote','reply_to','quote_reply')""",(_acct_m,rid,*ids)).fetchall()
    if not addressed or not all(x[2]=='self' and (x[3] or 0)>=0.95 for x in addressed):
        return False
    import decision_engine as de
    directed={r[0] for r in addressed}
    # A follow-up by the same speaker does not erase an earlier mention.
    # Never inherit across an unverified @target, another author or a self reply.
    if not current(db,rid,ids):
        return False
    for eid,body in db.execute(f'SELECT id,body FROM context_events WHERE room=? AND id IN ({q})',(rid,*ids)):
        body=body or ''
        if de.MENTION_ALL_RE.search(body) or ('@' in body and (eid not in directed or body.count('@')!=1)):
            return False
    return True


def draft_all_risks_enabled(db):
    """User-opted mode: generate real GPT suggested replies for ALL risk levels (with desensitize=True),
    still strictly requiring manual user send for high-risk messages (NEVER auto-sending high-risk)."""
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_state'").fetchone():
            return False
        r = db.execute("SELECT value FROM sync_state WHERE key='allow_high_risk_gpt_draft'").fetchone()
        return bool(r and str(r[0]).strip().lower() in ('1', 'true', 'yes', 'on'))
    except Exception:
        return False


def advance(db,job,*,mock=False):
    tail,rid,raw,created,epoch=job
    # Build 4057 #04: Per-contact & per-room exclusive execution lock (same contact cannot generate duplicate replies!)
    db_key = _db_key(db)
    contact_pid = _resolve_room_person(db, rid)
    slot_acquired = _acquire_contact_slot(db_key, rid, contact_pid, tail)
    if not slot_acquired:
        return 'not_claimed'
    try:
        return _advance_inner(db, job, db_key=db_key, contact_pid=contact_pid, mock=mock)
    finally:
        _release_contact_slot(db_key, rid, contact_pid, tail)


def _collect_superseded_semantic_prefix(db, rid, ids, epoch, created, rule):
    """Build 4058 P1-01: When earlier unanswered messages in THIS continuous turn were superseded
    while generating (`draft_stale` / `superseded_by_new_message`, NEVER sent & NEVER claimed),
    carry them forward into `ids` at analysis time so the new GPT draft understands the complete
    requirement (e.g. Msg 1 main request + Msg 2/3/4 follow-up constraints) while staying 100%
    inside `included_event_ids`, same peer, same consent epoch, and zero intervening self replies."""
    if not ids or not epoch:
        return []
    first_id = int(ids[0])
    frow = db.execute(
        "SELECT position, author FROM context_events WHERE room=? AND id=? AND position IS NOT NULL",
        (rid, first_id),
    ).fetchone()
    if not frow or frow[0] is None:
        return []
    first_pos, first_author = int(frow[0]), frow[1]
    prev_rows = db.execute(
        """SELECT id, position, direction, author FROM context_events
           WHERE room=? AND position IS NOT NULL AND position<?
           ORDER BY position DESC, id DESC LIMIT 12""",
        (rid, first_pos),
    ).fetchall()
    if not prev_rows:
        return []
    # Collect immediately contiguous preceding `other` messages from the EXACT SAME author (stop at any self or other author)
    contig_ids = []
    expected_pos = first_pos - 1
    for peid, ppos, pdir, pauth in prev_rows:
        if pdir != 'other' or pauth != first_author:
            break
        if int(ppos) != expected_pos:
            break
        contig_ids.append(int(peid))
        expected_pos -= 1
    if not contig_ids:
        return []
    contig_ids.reverse()

    # Check excluded memory marks
    excluded_eids = set()
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='event_memory_marks'").fetchone():
        marks = ','.join('?' * len(contig_ids))
        excluded_eids = {
            int(r[0]) for r in db.execute(
                f"SELECT event_id FROM event_memory_marks WHERE event_id IN ({marks}) AND flag_type='exclude_ai' AND flag_value=1",
                tuple(contig_ids),
            ).fetchall()
        }
    has_claims = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_claims'").fetchone())
    has_receipts = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='real_send_receipts'").fetchone())

    # Only carry over events belonging to superseded / stale / unsent jobs from the SAME consent epoch within 180s!
    carry = []
    for peid in reversed(contig_ids):
        if peid in excluded_eids:
            break
        if has_claims and db.execute("SELECT 1 FROM ack_claims WHERE tail=?", (peid,)).fetchone():
            break
        jrow = db.execute(
            """SELECT tail, event_ids, created, status, consent_epoch FROM inbox_draft_jobs
               WHERE room=? AND consent_epoch=? AND status IN ('draft_stale','superseded_by_new_message','merged_into_next')
                 AND (tail=? OR event_ids LIKE ?)
               ORDER BY tail DESC LIMIT 1""",
            (rid, epoch, peid, f'%{peid}%'),
        ).fetchone()
        if not jrow:
            break
        jtail, jraw, jcreated, jst, jep = jrow
        try:
            jids = [int(x) for x in json.loads(jraw or '[]')]
        except Exception:
            break
        if peid not in jids:
            break
        if has_claims and db.execute("SELECT 1 FROM ack_claims WHERE tail=?", (jtail,)).fetchone():
            break
        if abs(float(created or 0) - float(jcreated or 0)) > 180.0:
            break
        if rule and min(jids) <= int(rule.get('floor') or 0):
            break
        if not _grant_covers_job(db, epoch, jcreated, jids):
            break
        carry.append(peid)
    if not carry:
        return []
    carry.reverse()
    joined = carry + list(ids)
    if len(joined) > 30 or not current(db, rid, joined):
        return []
    if has_receipts:
        # Never carry over any event already referenced in a real sent receipt
        for rrow in db.execute(
            "SELECT trigger_event_ids_json FROM real_send_receipts WHERE room_id=? AND is_simulated=0 AND final_status IN ('CONFIRMED_LOCAL','DELIVERED','SUBMITTING','OUTCOME_UNKNOWN')",
            (rid,),
        ).fetchall():
            try:
                if set(carry).intersection(json.loads(rrow[0] or '[]')):
                    return []
            except Exception:
                pass
    return carry


def _advance_inner(db, job, *, db_key, contact_pid, mock=False):
    import decision_engine as de
    import reply_policy
    import ai_assistant as ai
    tail,rid,raw,created,epoch=job
    def finish(status,decision=None,draft=None,*,claimed=False,reason=None):
        return finish_job(db,tail,status,decision,draft,expected_epoch=epoch,claimed=claimed,reason=reason)
    stored=db.execute('SELECT status,consent_epoch FROM inbox_draft_jobs WHERE tail=? AND room=? AND event_ids=? AND created=?',
                      (tail,rid,raw,created)).fetchone()
    if not stored or stored[1]!=epoch:
        return 'not_claimed'
    if stored[0]=='awaiting_cloud_consent':
        return stored[0]
    if stored[0] not in ('pending_analysis','waiting_batch'):
        return 'not_claimed'
    import group_rules as gr
    ids=json.loads(raw)
    rule=dm.get(db,rid)
    grule=gr.get(db,rid) if not rule else None
    # Build 4058 P1-01: Semantically carry over immediately preceding superseded/unsent continuous messages
    # from the same peer & consent epoch so GPT understands the full main requirement + follow-ups!
    carry_prefix = _collect_superseded_semantic_prefix(db, rid, ids, epoch, created, rule)
    if carry_prefix:
        merged_ids = carry_prefix + ids
        merged_raw = json.dumps(merged_ids)
        with db:
            upd = db.execute(
                "UPDATE inbox_draft_jobs SET event_ids=? WHERE tail=? AND room=? AND status IN ('pending_analysis','waiting_batch') AND event_ids=?",
                (merged_raw, tail, rid, raw),
            ).rowcount
        if upd:
            ids = merged_ids
            raw = merged_raw
    if rule and rule['mode'] in ('off','listen'):
        return finish('contact_disabled' if rule['mode']=='off' else 'listen_only')
    if grule and grule['mode'] in ('off','listen'):
        return finish('contact_disabled' if grule['mode']=='off' else 'listen_only')
    if rule and rule['mode'] in ('natural','draft'):
        import dm_modes
        if not dm_modes.verified(db,rid,rule['person'],rule['author']):
            return finish('manual_review',reason='identity')
    if rule:
        due=db.execute('SELECT due FROM dm_job_rules WHERE tail=? AND revision=?',(tail,rule['revision'])).fetchone()
        if due and time.time()<due[0]:
            return 'waiting_batch'
    parts=dm.bodies(db,rid,ids)
    draft_all_risks=draft_all_risks_enabled(db)
    high_risk_reason=dm.risk(parts, db=db)
    if (high_risk_reason and not draft_all_risks) or (rule and rule['mode']=='manual'):
        return finish('manual_review',reason=high_risk_reason or 'policy')
    if epoch and not _grant_covers_job(db,epoch,created,ids):
        return finish('awaiting_cloud_consent')
    if not current(db,rid,ids) or not 0<=time.time()-created<=300:
        return finish('stale_or_incomplete')
    import account_guard as _ag
    expected_acct = _ag.resolve_db_account_id(db, None, allow_legacy_default=False)
    info=db.execute('''SELECT c.kind,i.person,i.sender_type,c.identity_status,c.account_id FROM conversations c
        JOIN context_events e ON e.room=c.id JOIN identities i ON i.id=e.author
        WHERE e.id=? AND c.id=? AND c.platform='dingtalk' ''',(tail,rid)).fetchone()
    if not info or info[2]!='human' or info[4]!=expected_acct or info[3] not in ('confirmed','inferred'):
        return finish('manual_review',reason='identity')
    if not _draft_speaker(db,rid,ids,info[0],info[1]):
        if info[0]=='group' and grule and grule['mode'] in ('at_auto','draft') and info[1]:
            # Speaker is a verified human group member, just not @mentioning self (or @all/@other):
            # First give Native Cocoa `U+FFFC` @mention chips one instant live sidebar re-check in case
            # DingTalk updated the sidebar preview slightly after `AXTable` rendered the bubble!
            q_chk = ','.join('?' * len(ids))
            spk_rows = db.execute(
                f"""SELECT e.id, i.id, coalesce(e.body,'') FROM context_events e
                    JOIN identities i ON i.id=e.author AND i.room=e.room
                    LEFT JOIN identity_links l ON l.identity_id=i.id
                    WHERE e.room=? AND e.id IN ({q_chk}) AND e.direction='other'
                      AND coalesce(e.message_key,'')!='' AND i.sender_type='human'
                      AND coalesce(l.person_id, i.person)=? AND coalesce(i.auto_link_blocked,0)=0
                    ORDER BY e.position, e.id""",
                (int(rid), *ids, int(info[1])),
            ).fetchall()
            if [x[0] for x in spk_rows] == list(ids) and len({x[1] for x in spk_rows}) == 1:
                fffc_cands = [(int(x[0]), int(x[1]), str(x[2] or '')) for x in spk_rows if '\ufffc' in str(x[2] or '')]
                if fffc_cands and 0 <= time.time() - created <= 20:
                    try:
                        import group_rules as _gr_re
                        import listener_service as _svc_re
                        _h_re = _svc_re.read_health()
                        _live_pid = int(_h_re.get('dingtalk_pid') or 0)
                        _probe_age = abs(time.time() - float(_h_re.get('window_probe_ts') or 0))
                        if _live_pid > 0 and _h_re.get('state') == 'native_listening' and _probe_age <= 15:
                            _rt_row = db.execute("SELECT title FROM conversations WHERE id=?", (int(rid),)).fetchone()
                            if _rt_row and _rt_row[0]:
                                _got_m = _gr_re.resolve_native_group_mentions(
                                    db, int(rid), str(_rt_row[0]), fffc_cands,
                                    pid=_live_pid, retry_delays=(0.0,),
                                )
                                if _got_m and _draft_speaker(db, rid, ids, info[0], info[1]):
                                    fffc_cands = None  # Resolved cleanly on second-chance sidebar check!
                    except Exception:
                        pass
                if fffc_cands is not None:
                    return finish('group_not_addressed')
        if not _draft_speaker(db,rid,ids,info[0],info[1]):
            return finish('manual_review',reason='identity')
    if not dm.valid(db,rid,info[1],ids,rule,time.time()):
        return finish('manual_review',reason='changed')
    if rule and rule['mode']=='natural' and not dm.in_hours(db,rid,time.time()):
        return finish('manual_review',reason='scope')
    if not draft_all_risks and rule and dm.prior_review(db,rid,tail) and not dm.can_queue_review(db,rule,epoch):
        if rule['mode']=='natural' and dm.intent(parts) in ('hello','ping'):
            return finish('turn_prior_review')
        return finish('manual_review',reason='prior')
    if rule and rule['mode']=='natural':
        import conversation_guard as turns
        reason=turns.check(db,rid,info[1],ids,time.time())
        if reason=='turn_busy' and time.time()-created<90:
            return finish('waiting_batch')
        if reason:
            return finish(reason)
    def room_allowed():
        return (_room_granted(db,rid,info[0],ids,epoch,created)
                and dm.valid(db,rid,info[1],ids,rule,time.time()) and dm.bodies(db,rid,ids)==parts)
    if not room_allowed():
        return finish('awaiting_cloud_consent')
    def allowed(dec=None):
        return reply_policy.evaluate_authorization(db,room_id=rid,person_id=info[1],room_kind=info[0],
            risk_level=(dec or {}).get('risk_level','R1'),decision=dec)
    if not allowed().get('allow_analysis'):
        return finish('policy_blocked')
    decision=de.decide_for_room(db,rid,target_event_ids=ids,enforce_wait_window=True,batch_received_at=created,persist=True)
    did=decision.get('decision_id')
    if decision.get('duplicate_blocked') or decision.get('decision_status')=='WAIT_MORE_MESSAGES':
        return finish('waiting_batch',did)
    row=db.execute('''SELECT needs_reply,allow_draft,allow_cloud_analysis,person_id,trigger_event_ids_json,risk_level
           FROM message_decisions WHERE id=? AND room_id=? AND validity_state='valid' ''',(did,rid)).fetchone()
    if row and row[5] in ('R3','R4'):
        if not draft_all_risks:
            return finish('manual_review',did,reason='decision')
        high_risk_reason = high_risk_reason or 'decision'
    if not row or not decision.get('ok') or not row[0]:
        if high_risk_reason:
            return finish('manual_review',did,reason=high_risk_reason)
        return finish('no_draft_needed' if row else 'manual_review',did)
    if (not info[1] or row[3]!=info[1]
            or json.loads(row[4])!=ids or (not draft_all_risks and row[5] not in ('R1','R2') and not (row[5]=='R0' and (dm.expanded(db,rid,info[1],ids) or (rule and rule['mode']=='draft') or (grule and grule['mode'] in ('at_auto','all_auto','draft')))))):
        return finish('manual_review',did,reason=high_risk_reason or 'decision')
    decision.update(allow_draft=bool(row[1]) or bool(draft_all_risks),allow_cloud_analysis=bool(row[2]) or bool(draft_all_risks),validity_state='valid')
    gate=allowed(decision)
    if not draft_all_risks and (not all(row[1:3]) or not gate.get('allow_cloud_analysis') or not gate.get('allow_draft')):
        return finish('policy_blocked',did)
    if draft_all_risks and gate.get('blocked') and not high_risk_reason and row[5] not in ('R3','R4'):
        return finish('policy_blocked',did)
    enabled,grant,model,endpoint=consent(db)
    if not enabled or not epoch or epoch!=grant:
        return finish('awaiting_cloud_consent',did)
    batch=ai.collect_incoming_batch(db,rid,selected_suffix=ids)
    if not batch.get('ok'):
        return finish('manual_review',did)
    if not batch.get('ready_for_analysis'):
        return finish('waiting_batch',did)
    if batch.get('event_ids',[])[-1:]!=[tail] or batch.get('person_id')!=info[1]:
        return finish('manual_review',did)
    # Claim durably before crossing the paid API boundary. A crash must never trigger a retry.
    # Build 4057 #04: Enforce strict single-flight per room, per batch, and per direct contact in the atomic claim!
    with db:
        db.execute('BEGIN IMMEDIATE')
        same_person_busy = False
        if info[0] == 'direct' and info[1]:
            same_person_busy = bool(db.execute(
                """SELECT 1 FROM inbox_draft_jobs g
                   JOIN conversations c ON c.id=g.room AND c.kind='direct'
                   JOIN context_events ce ON ce.id=g.tail AND ce.room=g.room
                   JOIN identities ci ON ci.id=ce.author AND ci.room=ce.room
                   LEFT JOIN identity_links cl ON cl.identity_id=ci.id
                   WHERE g.status='generating' AND coalesce(cl.person_id, ci.person)=? LIMIT 1""",
                (int(info[1]),),
            ).fetchone())
        if same_person_busy:
            claimed = 0
        else:
            claimed=db.execute("""UPDATE inbox_draft_jobs SET status='generating',decision_id=? WHERE tail=?
                AND consent_epoch=? AND status IN ('pending_analysis','waiting_batch')
                AND NOT EXISTS (SELECT 1 FROM inbox_draft_jobs g2 WHERE g2.room=? AND g2.status='generating')
                AND NOT EXISTS (SELECT 1 FROM inbox_draft_jobs g3 WHERE g3.room=? AND g3.event_ids=? AND g3.tail!=?
                    AND g3.status IN ('generating','draft_ready','manual_review'))
                AND EXISTS
                (SELECT 1 FROM inbox_draft_consent c JOIN inbox_draft_grants g ON g.epoch=c.epoch
                   WHERE c.enabled=1 AND c.epoch=? AND g.revoked_at IS NULL
                     AND g.event_floor<? AND g.granted_at<=?) AND EXISTS
                (SELECT 1 FROM message_decisions WHERE id=? AND room_id=? AND validity_state='valid')""",
                (did,tail,epoch,rid,rid,raw,tail,epoch,min(ids),created,did,rid)).rowcount
    if not claimed:
        return 'not_claimed'
    _mark_inflight_generating(db_key, rid, contact_pid or info[1], tail)
    if (not room_allowed() or not current(db,rid,ids) or not _draft_speaker(db,rid,ids,info[0],info[1])
            or (not draft_all_risks and not allowed(decision).get('allow_draft'))):
        return finish('stale_or_incomplete',did,claimed=True)
    class Revocation:
        def is_set(self):
            st_now = db.execute("SELECT status FROM inbox_draft_jobs WHERE tail=?", (tail,)).fetchone()
            if st_now and str(st_now[0] or '') == 'superseded_by_new_message':
                return True
            gate=allowed(decision)
            if draft_all_risks and high_risk_reason:
                return (not room_allowed() or not _grant_covers_job(db,epoch,created,ids) or not 0<=time.time()-created<=300
                        or not current(db,rid,ids) or not _draft_speaker(db,rid,ids,info[0],info[1]))
            return (not room_allowed() or not _grant_covers_job(db,epoch,created,ids) or not 0<=time.time()-created<=300
                    or not current(db,rid,ids) or not _draft_speaker(db,rid,ids,info[0],info[1])
                    or not gate.get('allow_draft')
                    or not gate.get('allow_cloud_analysis') or not db.execute("""SELECT 1 FROM message_decisions
                    WHERE id=? AND validity_state='valid' AND allow_draft=1 AND allow_cloud_analysis=1""",(did,)).fetchone())
    import draft_session
    transport=None if mock else draft_session.for_new_job(db,rid,info[1],epoch,ids,created)
    res=ai.analyze_and_draft(db,rid,cross_room=False,desensitize=True,expected_model=model,cancel_event=Revocation(),
        inbox_transport=transport,reply_style=rule['style'] if rule else (grule['style'] if grule else None),
        selected_event_ids=ids,context_mode='latest_batch',strict_inbox=True,
        expected_base_url=endpoint,cloud_authorized=not mock,use_mock=mock,
        allow_manual_override=bool(draft_all_risks and (high_risk_reason or row[5] in ('R3','R4'))),
        enforce_decision_gate=not bool(draft_all_risks and (high_risk_reason or row[5] in ('R3','R4'))))
    draft=res.get('draft_id') if res.get('ok') else None
    # Build 4057 #05: Check supersession / new-message arrival FIRST so an obsolete turn NEVER becomes
    # `draft_ready`, NEVER opens a bogus `draft_failed` review card, and immediately invalidates its draft!
    cur_job_st = db.execute("SELECT status FROM inbox_draft_jobs WHERE tail=?", (tail,)).fetchone()
    superseded_by_new = (not current(db,rid,ids)) or bool(cur_job_st and str(cur_job_st[0] or '') == 'superseded_by_new_message')
    if not draft:
        ec_fail = str(res.get('error_code') or '')
        if superseded_by_new or ec_fail in ('cancelled', 'stale_new_message'):
            return finish('draft_stale',did,claimed=True,reason='superseded_by_new_message')
        if ec_fail == 'keychain_confirmation_required' and not res.get('api_called'):
            return finish('keychain_confirmation_required',did,claimed=True,reason='keychain_blocked')
        if high_risk_reason or row[5] in ('R3','R4'):
            return finish('manual_review',did,None,claimed=True,reason=high_risk_reason or 'decision')
        fail_reason = 'timeout_unknown' if ec_fail == 'timeout_outcome_unknown' else 'ai_failed'
        return finish('draft_failed',did,claimed=True,reason=fail_reason)
    if superseded_by_new:
        try:
            with db:
                db.execute(
                    "UPDATE ai_reply_drafts SET validity_state='stale_new_message', updated_at=CURRENT_TIMESTAMP "
                    "WHERE id=? AND room_id=? AND validity_state='valid'",
                    (str(draft), rid),
                )
        except sqlite3.Error:
            pass
        return finish('draft_stale',did,draft,claimed=True,reason='superseded_by_new_message')
    # High-risk messages ALWAYS route to manual_review (user clicks Send themselves) — NEVER auto-sent!
    if high_risk_reason or row[5] in ('R3','R4'):
        return finish('manual_review',did,draft,claimed=True,reason=high_risk_reason or 'decision')
    valid=(room_allowed() and _draft_speaker(db,rid,ids,info[0],info[1]) and current(db,rid,ids) and ai.check_draft_validity(db,draft,current_room_id=rid)['valid']
           and consent(db)[:2]==(1,epoch))
    if valid:
        import scoped_reply as _sr_chk
        out=db.execute('SELECT original_text,risk_level,risk_codes_json FROM ai_reply_drafts WHERE id=? AND room_id=?',
                       (draft,rid)).fetchone()
        dialogue=bool(rule and rule['mode']=='natural' and dm.expanded(db,rid,info[1],ids))
        # Build 4052 #1: High/critical drafts or manual-only risk codes ALWAYS route to manual_review
        # (composer fill + popup + review center) — NEVER auto-send, even when draft_all_risks is enabled!
        _grp_auto = bool(info[0]=='group' and grule and grule['mode'] in ('at_auto','all_auto'))
        if (not out or not str(out[0] or '').strip() or dm.risk([out[0]], db=db)
                or (not mock and (
                    _sr_chk._draft_risk_blocks_auto_send(out[1], out[2])
                    or not (
                        dm.draft_allowed(db,rid,info[1],ids,did,row[5],out[1],out[2]) if dialogue
                        else (out[1] in ('low','medium') if _grp_auto else (out[1]=='low' and out[2]=='[]')))))):
            return finish('manual_review',did,draft,claimed=True,reason='output')
        if not mock and rule and rule['mode']=='natural' and ((not dialogue and row[5]!='R1') or not dm.permits(parts,out[0],rule['style'],dialogue=dialogue)):
            return finish('manual_review',did,draft,claimed=True,reason='scope')
    if valid and not mock and info[0]=='direct' and rule:
        if rule['mode']=='draft':
            return finish('manual_review',did,draft,claimed=True,reason='review_draft')
        # Build 4052 #2: UNCONDITIONALLY enforce require_manual_review & auto_reply_candidate decisions!
        approval=db.execute('''SELECT require_manual_review,auto_reply_candidate FROM message_decisions
            WHERE id=? AND room_id=? AND validity_state='valid' ''',(did,rid)).fetchone()
        gate=allowed(dict(decision,dialogue_ids=ids,decision_id=did))
        if (not approval or approval[0] or not approval[1]
                or gate.get('blocked') or gate.get('require_manual_review') or not gate.get('allow_auto_candidate')):
            return finish('manual_review',did,draft,claimed=True,reason='review_draft')
    if valid and not mock and info[0]=='group' and grule:
        if grule['mode']=='draft':
            return finish('manual_review',did,draft,claimed=True,reason='review_draft')
        approval=db.execute('''SELECT require_manual_review,auto_reply_candidate FROM message_decisions
            WHERE id=? AND room_id=? AND validity_state='valid' ''',(did,rid)).fetchone()
        gate=allowed(dict(decision,dialogue_ids=ids,decision_id=did))
        if (not approval or approval[0] or not approval[1]
                or gate.get('blocked') or gate.get('require_manual_review') or not gate.get('allow_auto_candidate')):
            return finish('manual_review',did,draft,claimed=True,reason='review_draft')
    return finish(('mock_draft' if mock else 'draft_ready') if valid else 'draft_stale',did,draft,claimed=True)


_worker=None
_room_worker_lock=threading.Lock()
_pool_cond=threading.Condition(_room_worker_lock)
_room_threads={}
_pool_workers=set()
_pending_rooms=OrderedDict()  # (db_key, room_id) -> {'path': Path, 'room': int, 'person_id': Optional[int]}
_active_rooms=set()           # (db_key, room_id)
_active_persons=set()         # (db_key, person_id)
_inflight_tails={}            # (db_key, tail) -> {'room': int, 'person_id': Optional[int], 'thread': Thread, 'generating': bool, 'started_at': float}
_recently_finished_tails={}   # (db_key, tail) -> finished_monotonic_ts (P0-01 race guard!)
_pool_active_count=0
_pool_peak_concurrency=0
MAX_ROOM_WORKERS=4


def _db_key(db):
    try:
        rows = db.execute('PRAGMA database_list').fetchall()
        p = str(rows[0][2] or '').strip() if rows else ''
        if p:
            return str(Path(p).resolve())
    except Exception:
        pass
    return f':mem:{id(db)}'


def _resolve_room_person(db, room_id):
    """Resolve the confirmed direct-chat peer person_id for per-contact exclusivity (None for group/unknown)."""
    try:
        ck = db.execute("SELECT kind FROM conversations WHERE id=?", (int(room_id),)).fetchone()
        if not ck or ck[0] != 'direct':
            return None
        row = db.execute(
            """SELECT coalesce(l.person_id, i.person) FROM identities i
               LEFT JOIN identity_links l ON l.identity_id=i.id
               WHERE i.room=? AND i.sender_type!='self' AND coalesce(l.person_id, i.person) IS NOT NULL
               ORDER BY i.id ASC LIMIT 1""",
            (int(room_id),),
        ).fetchone()
        if row and row[0] is not None:
            return int(row[0])
        # Fallback to dm_preferences if identities table isn't populated (e.g. minimal unit test DBs)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_preferences'").fetchone():
            prow = db.execute("SELECT person FROM dm_preferences WHERE room=?", (int(room_id),)).fetchone()
            if prow and prow[0] is not None:
                return int(prow[0])
    except Exception:
        pass
    return None


def _acquire_contact_slot(db_key, room_id, person_id, tail):
    me = threading.current_thread()
    rk = (db_key, int(room_id))
    pk = (db_key, int(person_id)) if person_id is not None else None
    tk = (db_key, int(tail))
    with _room_worker_lock:
        # Clean dead-thread entries defensively
        for k, info in list(_inflight_tails.items()):
            if not info['thread'].is_alive():
                _inflight_tails.pop(k, None)
        # Re-entrant inside the same worker thread is allowed (pool worker already holds room/person slot)
        cur_owner = _inflight_tails.get(tk)
        if cur_owner and cur_owner['thread'] is not me and cur_owner['thread'].is_alive():
            return False
        for k, info in _inflight_tails.items():
            if info['thread'] is me or not info['thread'].is_alive():
                continue
            if k[0] != db_key:
                continue
            if info['room'] == int(room_id):
                return False
            if person_id is not None and info.get('person_id') == int(person_id):
                return False
        _inflight_tails[tk] = {
            'room': int(room_id),
            'person_id': int(person_id) if person_id is not None else None,
            'thread': me,
            'generating': False,
            'started_at': time.time(),
        }
        return True


def _mark_inflight_generating(db_key, room_id, person_id, tail):
    tk = (db_key, int(tail))
    me = threading.current_thread()
    with _room_worker_lock:
        _inflight_tails[tk] = {
            'room': int(room_id),
            'person_id': int(person_id) if person_id is not None else None,
            'thread': me,
            'generating': True,
            'started_at': time.time(),
        }


def _release_contact_slot(db_key, room_id, person_id, tail):
    tk = (db_key, int(tail))
    me = threading.current_thread()
    now_m = time.monotonic()
    with _room_worker_lock:
        info = _inflight_tails.get(tk)
        if info and info['thread'] is me:
            _recently_finished_tails[tk] = now_m
            _inflight_tails.pop(tk, None)
        # Prune old tombstones (> 5s)
        for old_k, old_t in list(_recently_finished_tails.items()):
            if now_m - old_t > 5.0:
                _recently_finished_tails.pop(old_k, None)
        _pool_cond.notify_all()


def _is_tail_live_in_process(db_key, tail, room_id):
    """Build 4057/4058 P0-01: True when this process has a live worker actively owning `tail` or `room_id`,
    or `tail` JUST finished cleanly within the 1.5s completion handoff window."""
    now_m = time.monotonic()
    with _room_worker_lock:
        info = _inflight_tails.get((db_key, int(tail)))
        if info and info['thread'].is_alive():
            return True
        fin_ts = _recently_finished_tails.get((db_key, int(tail)))
        if fin_ts is not None and (now_m - fin_ts) < 1.5:
            return True
        if (db_key, int(room_id)) in _active_rooms:
            th = _room_threads.get(int(room_id))
            if th is not None and th.is_alive():
                return True
        return False


def get_pool_stats():
    with _room_worker_lock:
        alive_workers = sum(1 for t in _pool_workers if t.is_alive())
        return {
            'max_workers': MAX_ROOM_WORKERS,
            'alive_workers': alive_workers,
            'active_count': _pool_active_count,
            'peak_concurrency': _pool_peak_concurrency,
            'pending_rooms': len(_pending_rooms),
            'active_rooms': len(_active_rooms),
            'active_persons': len(_active_persons),
            'inflight_tails': len(_inflight_tails),
        }


def reset_pool_stats():
    global _pool_peak_concurrency
    with _room_worker_lock:
        _pool_peak_concurrency = _pool_active_count


def wait_for_pool(timeout=15.0):
    deadline = time.time() + float(timeout)
    with _pool_cond:
        while time.time() < deadline:
            alive = [t for t in _pool_workers if t.is_alive()]
            if not alive and not _pending_rooms and not _active_rooms:
                return True
            rem = max(0.01, min(0.1, deadline - time.time()))
            _pool_cond.wait(timeout=rem)
        return not any(t.is_alive() for t in _pool_workers) and not _pending_rooms and not _active_rooms


def _pool_worker_loop():
    """Build 4057 #02/#03/#04: Single global bounded concurrency worker (strictly <= MAX_ROOM_WORKERS=4).
    Drains queued rooms fairly while enforcing strict per-room & per-contact exclusivity."""
    global _pool_active_count, _pool_peak_concurrency
    me = threading.current_thread()
    try:
        while True:
            picked = None
            with _pool_cond:
                while True:
                    # Pick the first pending room whose room & person_id are both idle
                    for key, item in list(_pending_rooms.items()):
                        db_k, rid = key
                        pid = item.get('person_id')
                        if key in _active_rooms:
                            continue
                        if pid is not None and (db_k, pid) in _active_persons:
                            continue
                        picked = _pending_rooms.pop(key)
                        _active_rooms.add(key)
                        _room_threads[rid] = me
                        if pid is not None:
                            _active_persons.add((db_k, pid))
                        _pool_active_count += 1
                        if _pool_active_count > _pool_peak_concurrency:
                            _pool_peak_concurrency = _pool_active_count
                        break
                    if picked is not None:
                        break
                    # If nothing runnable right now, check if there are pending rooms waiting on an active person
                    if _pending_rooms and _active_rooms:
                        _pool_cond.wait(timeout=0.05)
                        continue
                    # Queue fully empty -> retire this pool thread cleanly!
                    _pool_workers.discard(me)
                    _pool_cond.notify_all()
                    return

            db_k = picked['db_key']
            rid = picked['room']
            pid = picked.get('person_id')
            db_path = picked['path']
            con = None
            requeue_needed = False
            try:
                import config as _cfg
                con = _cfg.open_unified_db(db_path, readonly=False, timeout=5.0, attach_context=True, require_verified=True)
                # Drain all due jobs for this room in ascending tail order; re-query after each job
                # so newly merged/arrived continuous messages run immediately after an old job goes stale!
                for _ in range(32):
                    rjobs = con.execute(
                        """SELECT tail,room,event_ids,created,consent_epoch FROM inbox_draft_jobs
                           WHERE room=? AND status IN ('pending_analysis','waiting_batch') AND next_check<=?
                           ORDER BY tail ASC""",
                        (rid, time.time()),
                    ).fetchall()
                    if not rjobs:
                        break
                    progressed = False
                    for job in rjobs:
                        try:
                            st_res = advance(con, job)
                            if st_res not in ('waiting_batch', 'not_claimed'):
                                progressed = True
                        except Exception:
                            try:
                                con.rollback()
                            except Exception:
                                pass
                            finish_job(con, job[0], 'analysis_error', expected_epoch=job[4], reason='ai_failed')
                            progressed = True
                    if not progressed:
                        break
            except Exception:
                pass
            finally:
                if con is not None:
                    try:
                        con.close()
                    except Exception:
                        pass
                with _pool_cond:
                    _active_rooms.discard((db_k, rid))
                    if _room_threads.get(rid) is me:
                        _room_threads.pop(rid, None)
                    if pid is not None:
                        _active_persons.discard((db_k, pid))
                    _pool_active_count = max(0, _pool_active_count - 1)
                    _pool_cond.notify_all()
    finally:
        with _pool_cond:
            _pool_workers.discard(me)
            _pool_cond.notify_all()


def start_worker(db):
    """Build 4057 (#01/#02/#03/#04/#06): Global bounded concurrency pool (<= MAX_ROOM_WORKERS=4).
    - NEVER mis-marks live in-flight `generating` jobs as `interrupted_check_manually`!
    - Enforces a true global concurrency cap of 4 across all repeated calls & 20+ contacts!
    - Scans ALL due rooms (no LIMIT 12 starvation when leading jobs are invalid/busy)!
    - Guarantees strict per-room & per-contact exclusivity!
    """
    global _worker
    install(db)
    db_k = _db_key(db)

    # Build 4057/4058 P0-01: ONLY mark genuinely orphaned `generating` jobs (no live in-process worker AND
    # still strictly `status='generating'` in SQLite CAS!) — NEVER overwrite an already-completed draft!
    for tail, rid in db.execute("SELECT tail, room FROM inbox_draft_jobs WHERE status='generating'").fetchall():
        if _is_tail_live_in_process(db_k, tail, rid):
            continue
        finish_job(db, tail, 'interrupted_check_manually', only_from_statuses=('generating',))

    # Build 4057 #03: Scan ALL distinct due rooms (no LIMIT 12 cutoff that starves later valid rooms!)
    room_rows = db.execute(
        """SELECT room, min(next_check) AS first_due FROM inbox_draft_jobs
           WHERE status IN ('pending_analysis','waiting_batch') AND next_check<=?
           GROUP BY room
           ORDER BY first_due ASC, room ASC""",
        (time.time(),),
    ).fetchall()
    if not room_rows:
        return

    raw_path = db.execute('PRAGMA database_list').fetchone()[2]
    if not raw_path:
        return
    path = Path(raw_path)

    enqueued_any = False
    with _pool_cond:
        # Prune any dead pool threads
        for t in list(_pool_workers):
            if not t.is_alive():
                _pool_workers.discard(t)

        for rid, _first_due in room_rows:
            rid = int(rid)
            key = (db_k, rid)
            if key in _active_rooms or key in _pending_rooms:
                continue
            pid = _resolve_room_person(db, rid)
            _pending_rooms[key] = {'db_key': db_k, 'path': path, 'room': rid, 'person_id': pid}
            enqueued_any = True

        # Spawn pool worker threads strictly up to MAX_ROOM_WORKERS globally!
        need = min(MAX_ROOM_WORKERS, len(_pending_rooms) + len(_active_rooms)) - len(_pool_workers)
        for _ in range(max(0, need)):
            if len(_pool_workers) >= MAX_ROOM_WORKERS:
                break
            t = threading.Thread(target=_pool_worker_loop, name=f'inbox-draft-pool-{len(_pool_workers)+1}', daemon=True)
            _pool_workers.add(t)
            t.start()
        _pool_cond.notify_all()
        has_work = bool(_pool_workers or _pending_rooms or _active_rooms)

    if not has_work:
        return
    if _worker and _worker.is_alive():
        return
    def _join_pool():
        wait_for_pool(timeout=120.0)
    _worker = threading.Thread(target=_join_pool, name='inbox-draft', daemon=True)
    _worker.start()


def reconcile_historical_abnormal_drafts(db, *, now_ts=None, expire_sec=180.0):
    """Build 4053 #4: Non-destructively classify historical unsent / abnormal `inbox_draft_jobs`:
    - `already_replied`: claimed & confirmed sent (`ack_claims.outcome IN ('CONFIRMED_LOCAL','DELIVERED')`)
    - `superseded_by_self`: user replied later in the same room -> ledger=`已人工回复`, close open review
    - `expired_superseded`: obsolete older unsent `draft_ready` replaced by newer incoming messages -> `expired_superseded` / ledger=`已取消`
    - `promoted_to_manual_review`: STILL the latest unanswered incoming round in room, with expired `draft_ready`
      or high-risk/manual-review draft -> `manual_review` + open `inbox_review` row for human confirmation!
    - `failed_latest_review`: STILL the latest unanswered incoming round in room, in failed/keychain/interrupted state
      -> ensure open `inbox_review` row so zero messages are silently dropped!
    NEVER deletes any row from `inbox_draft_jobs`, `ai_reply_drafts`, or `events`.
    """
    if db.in_transaction:
        return {'ok': False, 'reason': 'in_transaction'}
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_jobs'").fetchone():
        return {'ok': True, 'promoted_to_manual_review': [], 'superseded_by_self': [], 'expired_superseded': [], 'failed_latest_review': [], 'already_replied': []}
    install(db)
    import scoped_reply as _sr
    import message_ledger as _ml
    import personal_rules as _dm
    ts = float(now_ts if now_ts is not None else time.time())
    has_claims = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_claims'").fetchone())
    has_drafts = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='ai_reply_drafts'").fetchone())
    has_decs = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='message_decisions'").fetchone())

    rep = {
        'ok': True,
        'promoted_to_manual_review': [],
        'superseded_by_self': [],
        'expired_superseded': [],
        'failed_latest_review': [],
        'already_replied': [],
    }
    rows = db.execute(
        """SELECT tail, room, status, decision_id, draft_id, created
           FROM inbox_draft_jobs
           WHERE status IN ('draft_ready', 'draft_failed', 'analysis_error',
                            'keychain_confirmation_required', 'interrupted_check_manually')
           ORDER BY room ASC, tail ASC"""
    ).fetchall()
    if not rows:
        return rep

    room_latest_cache = {}
    for tail, room, status, dec_id, draft_id, created in rows:
        tail, room = int(tail), int(room)
        created_f = float(created or 0.0)
        claim_outcome = None
        if has_claims:
            crow = db.execute("SELECT outcome FROM ack_claims WHERE tail=?", (tail,)).fetchone()
            if crow:
                claim_outcome = str(crow[0] or '')
        if claim_outcome in ('CONFIRMED_LOCAL', 'DELIVERED'):
            try:
                _ml.sync_from_inbox_job(db, tail, 'auto_replied', reason=claim_outcome, now_ts=ts)
            except Exception:
                pass
            rep['already_replied'].append({'room_id': room, 'tail': tail, 'outcome': claim_outcome})
            continue
        if claim_outcome in ('OUTCOME_UNKNOWN', 'MANUAL_ACTION_REQUIRED'):
            try:
                _ml.sync_from_inbox_job(db, tail, 'send_uncertain', reason=claim_outcome, now_ts=ts)
            except Exception:
                pass
            continue
        # A claimed round belongs to the sender. An expired draft is not evidence
        # that it is safe to create a second manual send path.
        if claim_outcome in ('CANCELLED','BLOCKED') and status=='draft_ready':
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='real_send_receipts'").fetchone():
                stopped=db.execute('''SELECT r.receipt_id FROM real_send_receipts r
                    JOIN ack_claims a ON a.task=r.task_id AND a.outcome=r.final_status
                    WHERE a.tail=? AND r.room_id=? AND r.is_simulated=0''',(tail,room)).fetchall()
                if len(stopped)==1:_ml.record_stopped_send(db,tail,stopped[0][0])
        if claim_outcome is not None:
            continue

        if room not in room_latest_cache:
            lrow = db.execute(
                "SELECT id, position, direction FROM context_events WHERE room=? AND position IS NOT NULL ORDER BY position DESC, id DESC LIMIT 1",
                (room,),
            ).fetchone()
            room_latest_cache[room] = lrow
        latest_ev = room_latest_cache[room]
        ev_row = db.execute(
            "SELECT position FROM context_events WHERE room=? AND id=?", (room, tail),
        ).fetchone()
        ev_pos = int(ev_row[0]) if (ev_row and ev_row[0] is not None) else None

        later_self = False
        if ev_pos is not None:
            later_self = bool(_dm.find_human_self_reply_after(db, room, ev_pos, min_id=tail, target_review_tail=tail))
        else:
            s_rows = db.execute(
                "SELECT id, body, captured_at FROM context_events WHERE room=? AND direction='self' AND id>? ORDER BY id ASC",
                (room, tail),
            ).fetchall()
            later_self = any(
                not _dm.is_ai_auto_sent_event(db, room, s_id, body=s_body or '', captured_at=s_cap, target_review_tail=tail)
                for s_id, s_body, s_cap in s_rows
            )

        is_latest_incoming = bool(latest_ev and int(latest_ev[0]) == tail and str(latest_ev[2]) == 'other')

        if status == 'draft_ready':
            is_expired = (ts - created_f) > float(expire_sec)
            draft_blocked = False
            if has_drafts and draft_id:
                drow = db.execute(
                    "SELECT risk_level, risk_codes_json FROM ai_reply_drafts WHERE id=? AND room_id=?",
                    (str(draft_id), room),
                ).fetchone()
                if drow and _sr._draft_risk_blocks_auto_send(drow[0], drow[1]):
                    draft_blocked = True
            dec_manual = False
            if has_decs and dec_id:
                mrow = db.execute(
                    "SELECT require_manual_review, auto_reply_candidate, risk_level FROM message_decisions WHERE id=? AND room_id=?",
                    (int(dec_id), room),
                ).fetchone()
                if mrow and (mrow[0] or not mrow[1] or str(mrow[2] or '') in ('R3', 'R4')):
                    dec_manual = True

            if later_self:
                with db:
                    db.execute("UPDATE inbox_draft_jobs SET status='superseded_by_self' WHERE tail=? AND status='draft_ready'", (tail,))
                    db.execute("UPDATE inbox_review SET handled=? WHERE room=? AND tail=? AND handled IS NULL", (ts, room, tail))
                    _ml.sync_from_inbox_job(db, tail, 'superseded_by_self', reason='superseded_by_self_reply', now_ts=ts)
                rep['superseded_by_self'].append({'room_id': room, 'tail': tail, 'draft_id': draft_id})
            elif not is_latest_incoming and (is_expired or draft_blocked or dec_manual):
                with db:
                    db.execute("UPDATE inbox_draft_jobs SET status='expired_superseded' WHERE tail=? AND status='draft_ready'", (tail,))
                    _ml.sync_from_inbox_job(db, tail, 'expired_superseded', reason='expired_unsent_superseded', now_ts=ts)
                rep['expired_superseded'].append({'room_id': room, 'tail': tail, 'draft_id': draft_id})
            elif is_latest_incoming and (is_expired or draft_blocked or dec_manual):
                rev_reason = 'risk' if (draft_blocked or dec_manual) else 'review_draft'
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    if has_claims and db.execute('SELECT 1 FROM ack_claims WHERE tail=?',(tail,)).fetchone():continue
                    if not db.execute("UPDATE inbox_draft_jobs SET status='manual_review' WHERE tail=? AND status='draft_ready'", (tail,)).rowcount:continue
                    db.execute(
                        "INSERT OR IGNORE INTO inbox_review(tail,room,reason,opened) VALUES(?,?,?,?)",
                        (tail, room, rev_reason, ts),
                    )
                    _ml.sync_from_inbox_job(db, tail, 'manual_review', reason=rev_reason, now_ts=ts)
                rep['promoted_to_manual_review'].append({'room_id': room, 'tail': tail, 'draft_id': draft_id, 'reason': rev_reason})
        else:
            # Abnormal failure / recovery states: draft_failed, analysis_error, keychain_confirmation_required, interrupted_check_manually
            if later_self:
                with db:
                    db.execute("UPDATE inbox_review SET handled=? WHERE room=? AND tail=? AND handled IS NULL", (ts, room, tail))
                    _ml.sync_from_inbox_job(db, tail, 'superseded_by_self', reason='superseded_by_self_reply', now_ts=ts)
                rep['superseded_by_self'].append({'room_id': room, 'tail': tail, 'prev_status': status})
            elif is_latest_incoming:
                existing_rev = db.execute("SELECT handled FROM inbox_review WHERE room=? AND tail=?", (room, tail)).fetchone()
                if not existing_rev:
                    rev_reason = {
                        'keychain_confirmation_required': 'keychain_blocked',
                        'interrupted_check_manually': 'interrupted',
                    }.get(status, 'ai_failed')
                    with db:
                        db.execute(
                            "INSERT OR IGNORE INTO inbox_review(tail,room,reason,opened) VALUES(?,?,?,?)",
                            (tail, room, rev_reason, ts),
                        )
                    rep['failed_latest_review'].append({'room_id': room, 'tail': tail, 'status': status, 'reason': rev_reason})
    return rep
