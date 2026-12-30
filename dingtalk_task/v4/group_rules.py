"""Per-group controlled auto-reply rules & grants.
Groups NEVER inherit DM category permissions; each group requires explicit opt-in.
High-risk messages (finance/legal/promise/complaint/confidential/R3/R4) ALWAYS route to manual review.
"""
import json
import re
import time
import uuid

import listener_service as svc
import personal_rules as dm
import real_send_executor as RSE
import reply_policy as rp

GROUP_MODES = {
    'off': '关闭（不处理）',
    'listen': '仅记录不回复',
    'draft': '人工审核（弹窗确认）',
    'at_auto': '自动回复（仅 @我 时）',
    'all_auto': '自动回复（群内低风险）',
}

MENTION_ALL_RE = re.compile(r'@\s*(?:所有人|全体成员|all|everyone)\b', re.I)
AT_TOKEN_RE = re.compile(r'@([^\s@,，。！？!?:：;；、\n]{1,32})')


def install(db):
    db.execute('''CREATE TABLE IF NOT EXISTS group_auto_rules(
        room INTEGER PRIMARY KEY,
        revision TEXT UNIQUE NOT NULL,
        mode TEXT NOT NULL,
        style TEXT NOT NULL DEFAULT 'natural',
        gap INTEGER NOT NULL DEFAULT 8,
        changed REAL NOT NULL,
        floor INTEGER NOT NULL,
        grant_id TEXT UNIQUE
    )''')


def _exists(db, name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone())


def get(db, room):
    if not room or not _exists(db, 'group_auto_rules'):
        return None
    cur = db.execute('SELECT * FROM group_auto_rules WHERE room=?', (int(room),))
    row = cur.fetchone()
    return dict(zip((x[0] for x in cur.description), row)) if row else None


def is_active_auto(db, room):
    r = get(db, room)
    return bool(r and r['mode'] in ('at_auto', 'all_auto') and r.get('grant_id'))


def _db_acct(db):
    import account_guard as _ag
    return _ag.resolve_db_account_id(db)


def active_group_scopes(db):
    """Return active group model scopes [(room, 0, grant_id, epoch, UNTIL_REVOKED), ...] for draft_session."""
    if not _exists(db, 'group_auto_rules') or not _exists(db, 'inbox_draft_consent') or not _exists(db, 'inbox_group_grants'):
        return []
    import ai_config as cfg
    c = db.execute(
        'SELECT epoch FROM inbox_draft_consent WHERE id=1 AND enabled=1 AND model=? AND endpoint=?',
        (cfg.DEFAULT_MODEL, cfg.DEFAULT_BASE_URL),
    ).fetchone()
    if not c:
        return []
    epoch = c[0]
    aid = _db_acct(db)
    rows = db.execute(
        """SELECT g.room, g.grant_id, g.mode FROM group_auto_rules g
           JOIN conversations cv ON cv.id=g.room AND cv.kind='group' AND cv.platform='dingtalk'
             AND cv.account_id=? AND cv.identity_status IN ('confirmed','inferred')
           JOIN inbox_group_grants ig ON ig.room=g.room AND ig.epoch=?
           WHERE g.mode IN ('at_auto','all_auto','draft')""",
        (aid, epoch),
    ).fetchall()
    out = []
    for rid, gid, mode in rows:
        tok = gid if (mode in ('at_auto', 'all_auto') and gid) else f'grp-draft-{rid}'
        out.append((int(rid), 0, tok, epoch, dm.UNTIL_REVOKED))
    return out


def self_aliases(db):
    """Collect known display names / labels for the local user (self) to recognize @本人."""
    names = set()
    try:
        for row in db.execute(
            "SELECT coalesce(display_name,''), coalesce(name,'') FROM people WHERE (kind='self' OR id=1) AND platform='dingtalk'"
        ).fetchall():
            for x in row:
                x = str(x or '').strip()
                if x and x not in ('本人', '我', 'self', '未知'):
                    names.add(x)
    except Exception:
        pass
    try:
        for (lbl,) in db.execute(
            "SELECT DISTINCT coalesce(display_name, label, '') FROM identities WHERE (person=1 OR sender_type='self')"
        ).fetchall():
            lbl = str(lbl or '').strip()
            if lbl and lbl not in ('本人', '我', 'self', '未知'):
                names.add(lbl)
    except Exception:
        pass
    try:
        import hashlib as _hl
        bound_hash = ''
        if _exists(db, 'sync_state'):
            _br = db.execute("SELECT value FROM sync_state WHERE key='verified_account_binding'").fetchone()
            if _br and _br[0]:
                try:
                    _bj = json.loads(_br[0])
                    if isinstance(_bj, dict) and _bj.get('verified'):
                        bound_hash = str(_bj.get('self_label_hash') or '').strip()
                        _sl = str(_bj.get('self_label') or '').strip()
                        if _sl and _sl not in ('本人', '我', 'self', '未知'):
                            names.add(_sl)
                except Exception:
                    pass
        _generic_hashes = {
            _hl.sha256('我'.encode('utf-8')).hexdigest()[:16],
            _hl.sha256('本人'.encode('utf-8')).hexdigest()[:16],
        }
        aid = _db_acct(db)
        for (ctitle,) in db.execute(
            "SELECT title FROM conversations WHERE platform='dingtalk' AND account_id=? AND (title LIKE '我（%)' OR title LIKE '我（%）' OR title LIKE '我(%)')",
            (aid,),
        ).fetchall():
            _m = re.match(r'^我[（(]([^）)]{1,24})[）)]$', str(ctitle or '').strip())
            if _m:
                _cand = _m.group(1).strip()
                if _cand and _cand not in ('本人', '我', 'self', '未知'):
                    _cand_hashes = {
                        _hl.sha256(_cand.encode('utf-8')).hexdigest()[:16],
                        _hl.sha256(str(ctitle or '').strip().encode('utf-8')).hexdigest()[:16],
                    }
                    if (not bound_hash) or (bound_hash in _generic_hashes) or (bound_hash in _cand_hashes):
                        names.add(_cand)
    except Exception:
        pass
    try:
        h = svc.read_health()
        sl = str(h.get('self_label') or '').strip()
        if sl and sl not in ('本人', '我', 'self', '未知'):
            names.add(sl)
    except Exception:
        pass
    return names


def is_addressed_to_self(db, room, ids):
    """Check whether any message in `ids` explicitly @mentions or quotes/replies to self.
    Strictly rejects @all / @所有人 and rejects @other_member."""
    if not ids:
        return False
    q = ','.join('?' * len(ids))
    bodies = db.execute(f"SELECT id, coalesce(body,'') FROM context_events WHERE room=? AND id IN ({q})", (int(room), *ids)).fetchall()
    if not bodies:
        return False

    # Reject @all / @所有人 unconditionally
    for _, b in bodies:
        if MENTION_ALL_RE.search(b or ''):
            return False

    directed_eids = set()
    if _exists(db, 'message_relations'):
        aid = _db_acct(db)
        rows = db.execute(
            f"""SELECT m.event_id, p.kind, m.confidence FROM message_relations m
                LEFT JOIN people p ON p.id=m.target_person_id AND p.platform='dingtalk' AND p.account_id=?
                WHERE m.room=? AND m.active=1 AND m.event_id IN ({q})
                  AND m.relation_type IN ('mention','at_mention','quote','reply_to','quote_reply')""",
            (aid, int(room), *ids),
        ).fetchall()
        for eid, pkind, conf in rows:
            if pkind == 'self' and (conf or 0) >= 0.75:
                directed_eids.add(int(eid))

    aliases = self_aliases(db)
    for eid, b in bodies:
        tokens = AT_TOKEN_RE.findall(b or '')
        if tokens:
            matched_self = any(
                any(tok == al or al in tok or tok in al for al in aliases)
                for tok in tokens
            ) if aliases else False
            if matched_self:
                directed_eids.add(int(eid))
            elif int(eid) not in directed_eids:
                # Explicitly @mentioned someone else -> NEVER treat as addressed to self!
                return False
    return bool(directed_eids)


def has_mention_other_or_all(db, room, ids):
    """Return True if any message in `ids` mentions @all/@所有人 or explicitly @mentions another member."""
    if not ids:
        return False
    q = ','.join('?' * len(ids))
    bodies = db.execute(f"SELECT id, coalesce(body,'') FROM context_events WHERE room=? AND id IN ({q})", (int(room), *ids)).fetchall()
    aliases = self_aliases(db)
    self_rel_eids = set()
    if _exists(db, 'message_relations'):
        for (eid,) in db.execute(
            f"""SELECT m.event_id FROM message_relations m
                JOIN people p ON p.id=m.target_person_id AND p.kind='self'
                WHERE m.room=? AND m.active=1 AND m.event_id IN ({q})
                  AND m.relation_type IN ('mention','at_mention','quote','reply_to','quote_reply')""",
            (int(room), *ids),
        ).fetchall():
            self_rel_eids.add(int(eid))
    for eid, b in bodies:
        if MENTION_ALL_RE.search(b or ''):
            return True
        tokens = AT_TOKEN_RE.findall(b or '')
        if tokens:
            if int(eid) in self_rel_eids and len(tokens) == 1:
                continue
            matched_self = bool(aliases) and all(
                any(tok == al or al in tok or tok in al for al in aliases) for tok in tokens
            )
            if not matched_self:
                return True
    return False


def verified_group_speaker(db, room, ids, person, mode):
    """Verify all messages in `ids` come from one verified human group member,
    respecting @all / @other rejection and at_auto vs all_auto rules."""
    import inbox_pipeline as inbox
    if not person or not ids or not inbox.current(db, room, ids):
        return False
    q = ','.join('?' * len(ids))
    rows = db.execute(
        f"""SELECT e.id, i.id, coalesce(l.person_id, i.person) FROM context_events e
            JOIN identities i ON i.id=e.author AND i.room=e.room
            LEFT JOIN identity_links l ON l.identity_id=i.id
            WHERE e.room=? AND e.id IN ({q}) AND e.direction='other'
              AND coalesce(e.message_key,'')!='' AND i.sender_type='human'
              AND coalesce(l.person_id, i.person)=? AND coalesce(i.auto_link_blocked,0)=0
            ORDER BY e.position, e.id""",
        (int(room), *ids, int(person)),
    ).fetchall()
    if [x[0] for x in rows] != list(ids) or len({x[1] for x in rows}) != 1:
        return False
    if has_mention_other_or_all(db, room, ids):
        return False
    if mode == 'all_auto':
        return True
    if mode in ('at_auto', 'draft'):
        return is_addressed_to_self(db, room, ids)
    return False


_SIDEBAR_TAG_RE = re.compile(
    r'^(?:\[(?:有人@我|@我|有新消息|草稿|未读|已读|特别关注|置顶|消息免打扰|\d+\s*条(?:未读)?)\]\s*)+'
)
_ZERO_WIDTH_WS_RE = re.compile(r'[\s\u200b\u200c\u200d\ufeff]+')
_LAST_MENTION_DIAG = None


def last_mention_diag():
    return dict(_LAST_MENTION_DIAG) if isinstance(_LAST_MENTION_DIAG, dict) else None


def _record_mention_diag(**kwargs):
    global _LAST_MENTION_DIAG
    d = {'ts': round(time.time(), 3)}
    d.update(kwargs)
    _LAST_MENTION_DIAG = d
    return d


def _strip_matched_at_tokens(rest, matched_pairs):
    """Remove only the verified self `@alias` prefixes from `rest`, supporting BOTH
    `@alias text` (with space) and `@aliastext` (without space), while never swallowing
    body text or hiding an `@other` mention."""
    out = str(rest or '')
    for tok, al in matched_pairs:
        if tok == al:
            out = out.replace('@' + tok, '', 1)
        elif tok.startswith(al):
            out = out.replace('@' + al, '', 1)
        else:
            out = out.replace('@' + tok, '', 1)
    return _ZERO_WIDTH_WS_RE.sub('', out)


def _body_matches_preview(body_clean, rest_clean):
    if body_clean == rest_clean:
        return True
    rest_trim = rest_clean.rstrip('…. ')
    if body_clean and rest_trim:
        if body_clean == rest_trim:
            return True
        min_len = min(4, len(body_clean), len(rest_trim))
        if len(rest_trim) >= min_len and (
            body_clean.startswith(rest_trim) or rest_trim.startswith(body_clean)
        ):
            return True
    return False


def _speaker_name_set(db, room, aid):
    has_cp = _exists(db, 'contact_profiles')
    if has_cp:
        sp_rows = db.execute(
            """SELECT coalesce(i.label,''), coalesce(i.display_name,''),
                      coalesce(p.display_name,''), coalesce(p.name,''),
                      coalesce(cp.remark_name,'')
               FROM identities i
               LEFT JOIN identity_links l ON l.identity_id=i.id
               LEFT JOIN people p ON p.id=coalesce(l.person_id, i.person)
               LEFT JOIN contact_profiles cp ON cp.person_id=p.id
               WHERE i.room=? AND i.id=? AND i.sender_type='human' AND coalesce(i.auto_link_blocked,0)=0""",
            (int(room), int(aid)),
        ).fetchone()
    else:
        sp_rows = db.execute(
            """SELECT coalesce(i.label,''), coalesce(i.display_name,''),
                      coalesce(p.display_name,''), coalesce(p.name,'')
               FROM identities i
               LEFT JOIN identity_links l ON l.identity_id=i.id
               LEFT JOIN people p ON p.id=coalesce(l.person_id, i.person)
               WHERE i.room=? AND i.id=? AND i.sender_type='human' AND coalesce(i.auto_link_blocked,0)=0""",
            (int(room), int(aid)),
        ).fetchone()
    if not sp_rows:
        return set()
    return {str(x).strip() for x in sp_rows if str(x or '').strip()}


def resolve_native_group_mentions(
    db, room, room_title, new_other_events, *,
    sidebar_preview=None, pid=0, retry_delays=(0.0, 0.35, 0.55), scan_fn=None,
):
    """Bridge Native Cocoa DingTalk's `U+FFFC` (NSTextAttachment) @mention chips in group bubbles
    using the exact plain-text sidebar preview from `native_sidebar --scan` (same window/PID).
    Records a protected `source='native_sidebar'` row in `message_relations` ONLY when:
      1) bubble body contains `\\uFFFC`,
      2) sidebar row uniquely matches `room_title`,
      3) sidebar `speaker:` prefix matches the event's verified human speaker,
      4) `@token` matches `self_aliases(db)` with NO `@all`/`@所有人` and NO `@other`,
      5) non-@ body text matches (exact or truncated-preview prefix).
    When `sidebar_preview is None` (live scan), retries briefly (`retry_delays`) to tolerate
    DingTalk updating the open `AXTable` bubble slightly before the sidebar `AXList` preview,
    while immediately breaking without sleeping on definitive `@all` / `@other` non-self mentions.
    NEVER mutates `events.body` (preserving 100% native AX alignment!)."""
    if not new_other_events or not room or not room_title:
        return 0
    cand_events = [(int(eid), int(aid), str(body or '')) for eid, aid, body in new_other_events if '\ufffc' in str(body or '')]
    if not cand_events:
        return 0
    if not _exists(db, 'message_relations'):
        return 0

    aliases = self_aliases(db)
    if not aliases:
        _record_mention_diag(room_id=int(room), matched=0, attempts=0, reason='no_self_aliases')
        return 0

    # Pre-resolve speaker name sets and cleaned bodies once
    cand_meta = []
    for eid, aid, body in reversed(cand_events):
        sp_names = _speaker_name_set(db, room, aid)
        if not sp_names:
            continue
        body_clean = _ZERO_WIDTH_WS_RE.sub('', body.replace('\ufffc', ''))
        cand_meta.append((eid, aid, sp_names, body_clean))
    if not cand_meta:
        _record_mention_diag(room_id=int(room), matched=0, attempts=0, reason='no_verified_speaker')
        return 0

    # Resolve self person & identity for message_relations
    self_p = db.execute(
        "SELECT id FROM people WHERE (kind='self' OR id=1) AND platform='dingtalk' ORDER BY CASE WHEN kind='self' THEN 0 ELSE 1 END, id LIMIT 1"
    ).fetchone()
    self_pid = int(self_p[0]) if self_p else 1
    self_i = db.execute(
        "SELECT id FROM identities WHERE room=? AND (person=? OR sender_type='self') ORDER BY id LIMIT 1",
        (int(room), self_pid),
    ).fetchone()
    self_aid = int(self_i[0]) if self_i else None

    delays = (0.0,) if sidebar_preview is not None else (tuple(retry_delays) or (0.0,))
    last_reason = 'no_match'
    last_scan_ok = True if sidebar_preview is not None else False
    last_scan_reason = ''
    attempts = 0

    for delay in delays:
        if delay and float(delay) > 0:
            time.sleep(float(delay))
        attempts += 1

        if sidebar_preview is not None:
            preview = sidebar_preview
            last_scan_ok = True
        else:
            try:
                if scan_fn is not None:
                    scan = scan_fn(max_rows=60, expected_pid=int(pid or 0), expected_room_title=str(room_title or ''))
                else:
                    import native_multiroom as nmr
                    scan = nmr.scan_sidebar(max_rows=60, expected_pid=int(pid or 0), expected_room_title=str(room_title or ''))
            except TypeError:
                try:
                    scan = scan_fn(max_rows=60, expected_pid=int(pid or 0))
                except Exception as exc:
                    last_scan_ok = False
                    last_scan_reason = 'scan_exc:' + type(exc).__name__
                    last_reason = last_scan_reason
                    continue
            except Exception as exc:
                last_scan_ok = False
                last_scan_reason = 'scan_exc:' + type(exc).__name__
                last_reason = last_scan_reason
                continue
            if not isinstance(scan, dict) or not scan.get('ok'):
                last_scan_ok = False
                last_scan_reason = str((scan or {}).get('reason') or 'scan_failed') if isinstance(scan, dict) else 'scan_invalid'
                last_reason = last_scan_reason
                continue
            last_scan_ok = True
            last_scan_reason = ''
            hits = [r for r in (scan.get('rows') or []) if str(r.get('title') or '').strip() == str(room_title).strip()]
            if len(hits) != 1:
                last_reason = 'room_title_not_unique' if len(hits) > 1 else 'room_not_in_sidebar'
                continue
            preview = str(hits[0].get('preview') or '')

        pv = _SIDEBAR_TAG_RE.sub('', str(preview or '').strip()).strip()
        if not pv or '@' not in pv:
            last_reason = 'preview_no_at_yet'
            continue
        sep_idx = -1
        for ch in (':', '：'):
            idx = pv.find(ch)
            if idx > 0 and (sep_idx < 0 or idx < sep_idx):
                sep_idx = idx
        if sep_idx <= 0:
            last_reason = 'preview_no_speaker_colon'
            continue
        sp_prefix = pv[:sep_idx].strip()
        rest = pv[sep_idx + 1:].strip()
        if not sp_prefix or not rest:
            last_reason = 'preview_empty_parts'
            continue

        # Check if sidebar already reflects our speaker + body with a definitive non-self @mention (@all / @other)
        speaker_cands = [cm for cm in cand_meta if sp_prefix in cm[2]]
        if not speaker_cands:
            last_reason = 'preview_speaker_lag_or_mismatch'
            continue

        if MENTION_ALL_RE.search(rest):
            last_reason = 'mention_all_rejected'
            _record_mention_diag(
                room_id=int(room), matched=0, attempts=attempts,
                scan_ok=last_scan_ok, scan_reason=last_scan_reason, reason=last_reason,
            )
            return 0

        tokens = AT_TOKEN_RE.findall(rest)
        if not tokens:
            last_reason = 'preview_no_at_tokens'
            continue

        matched_pairs = []
        all_tokens_self = True
        for tok in tokens:
            hit_al = next((al for al in sorted(aliases, key=len, reverse=True) if tok == al or tok.startswith(al) or al in tok or tok in al), None)
            if not hit_al:
                all_tokens_self = False
                break
            matched_pairs.append((tok, hit_al))

        if not all_tokens_self:
            # Check if the non-self preview ALREADY matches this candidate's body (definitive @other -> stop retrying!)
            other_rest_clean = _ZERO_WIDTH_WS_RE.sub('', AT_TOKEN_RE.sub('', rest))
            if any(_body_matches_preview(bc, other_rest_clean) for _, _, _, bc in speaker_cands):
                last_reason = 'mention_other_rejected'
                _record_mention_diag(
                    room_id=int(room), matched=0, attempts=attempts,
                    scan_ok=last_scan_ok, scan_reason=last_scan_reason, reason=last_reason,
                )
                return 0
            last_reason = 'preview_other_at_lag'
            continue

        matched_alias = matched_pairs[0][1]
        rest_clean = _strip_matched_at_tokens(rest, matched_pairs)

        written = 0
        for eid, aid, sp_names, body_clean in speaker_cands:
            if not _body_matches_preview(body_clean, rest_clean):
                continue
            with db:
                db.execute(
                    """INSERT OR REPLACE INTO message_relations(
                        event_id, room, relation_type, target_event_id, target_person_id,
                        target_identity_id, target_name, evidence, confidence, source, active,
                        invalidated_at, invalidated_reason
                    ) VALUES(?,?,'mention',NULL,?,?,?,'native_sidebar_at_self',0.98,'native_sidebar',1,NULL,NULL)""",
                    (eid, int(room), self_pid, self_aid, matched_alias),
                )
            written += 1
            break
        if written:
            _record_mention_diag(
                room_id=int(room), matched=written, attempts=attempts,
                scan_ok=last_scan_ok, scan_reason='', reason='matched',
            )
            return written
        last_reason = 'preview_body_lag_or_mismatch'

    _record_mention_diag(
        room_id=int(room), matched=0, attempts=attempts,
        scan_ok=last_scan_ok, scan_reason=last_scan_reason, reason=last_reason,
    )
    return 0


def save_group_rule(db, room, mode, *, style='natural', gap=8, actor='user'):
    """Explicitly configure a DingTalk group chat's auto-reply / review / listen / off mode.
    Immediately updates inbox_group_grants, room_execution_policies, and real_send_authorized_rooms."""
    import dm_modes
    import inbox_pipeline as inbox
    if mode not in GROUP_MODES:
        raise ValueError('无效的群聊回复模式')
    if style not in dm.STYLES:
        style = 'natural'
    if gap not in dm.GAPS:
        gap = 8
    rid = int(room)
    aid = _db_acct(db)
    c = db.execute(
        "SELECT id, title, kind, coalesce(identity_status,'confirmed') FROM conversations WHERE id=? AND platform='dingtalk' AND account_id=?",
        (rid, aid),
    ).fetchone()
    if not c or c[2] != 'group':
        raise ValueError('目标会话不是有效的钉钉群聊')
    if c[3] not in ('confirmed', 'inferred'):
        raise ValueError('群聊存在同名冲突或身份未确认，暂不可启用自动回复')

    install(db)
    inbox.install(db)
    RSE.install_phase5_tables(db)
    rp.install_policy_table(db)

    now = time.time()
    rev = uuid.uuid4().hex
    gid = f'grp-{uuid.uuid4().hex}' if mode in ('at_auto', 'all_auto') else None

    if mode in ('at_auto', 'all_auto', 'draft'):
        with db:
            db.execute('BEGIN IMMEDIATE')
            if not inbox.consent(db)[0]:
                c_res = inbox.set_consent(db, True, _locked=True)
                if not c_res.get('ok'):
                    raise ValueError(c_res.get('error') or '未能激活后台 GPT 草稿授权')
            c_row = db.execute("SELECT epoch FROM inbox_draft_consent WHERE id=1 AND enabled=1").fetchone()
            if not c_row:
                raise ValueError('未能激活后台 GPT 草稿授权')
            epoch = c_row[0]
            floor = db.execute('SELECT coalesce(max(id),0) FROM events').fetchone()[0]
            db.execute(
                'INSERT OR REPLACE INTO group_auto_rules(room,revision,mode,style,gap,changed,floor,grant_id) VALUES(?,?,?,?,?,?,?,?)',
                (rid, rev, mode, style, gap, now, floor, gid),
            )
            db.execute(
                'INSERT OR REPLACE INTO inbox_group_grants(room,epoch,event_floor,granted_at) VALUES(?,?,?,?)',
                (rid, epoch, floor, now),
            )
            # Update room & global policies atomically in the SAME transaction so GPT consent rolls back on error!
            rmode = 'allow_low_risk_auto_reply' if mode in ('at_auto', 'all_auto') else 'require_manual_review'
            res_rm = rp.set_room_execution_policy(db, rid, room_kind='group', mode=rmode, actor=actor, _locked=True)
            if not res_rm.get('ok'):
                raise ValueError(res_rm.get('error') or '群聊策略保存失败')
            gpol = rp.get_global_execution_policy(db)
            if not gpol.get('allow_group_processing', True):
                rp.save_global_execution_policy(db, {'allow_group_processing': True}, actor=actor, _locked=True)
            rpol = RSE.get_real_send_policy(db)
            auth_rooms = sorted(set(int(x) for x in (rpol.get('real_send_authorized_rooms') or [])) | {rid})
            if rid not in (rpol.get('real_send_authorized_rooms') or []):
                RSE.save_real_send_policy(db, {'real_send_authorized_rooms': auth_rooms}, actor=actor, _locked=True)
            RSE.save_real_send_policy(db, {'real_send_authorized_rooms': auth_rooms}, actor=actor)
            new_rpol = RSE.get_real_send_policy(db)
            if _exists(db, 'ack_grants'):
                with db:
                    db.execute(
                        "UPDATE ack_grants SET boot=?, version=? WHERE expires=?",
                        (new_rpol['boot_session_id'], new_rpol['version_no'], dm.UNTIL_REVOKED),
                    )
        return {
            'ok': True, 'room_id': rid, 'title': c[1], 'mode': mode,
            'mode_zh': GROUP_MODES[mode], 'grant_id': gid,
            'message': f'已保存群聊「{c[1]}」设置：{GROUP_MODES[mode]}（仅对新消息生效，风险消息自动转人工确认）。',
        }

    # Turning off / listen-only: revoke group grant & invalidate queued tasks!
    with db:
        db.execute('BEGIN IMMEDIATE')
        floor = db.execute('SELECT coalesce(max(id),0) FROM events').fetchone()[0]
        db.execute(
            'INSERT OR REPLACE INTO group_auto_rules(room,revision,mode,style,gap,changed,floor,grant_id) VALUES(?,?,?,?,?,?,?,NULL)',
            (rid, rev, mode, style, gap, now, floor),
        )
        db.execute('DELETE FROM inbox_group_grants WHERE room=?', (rid,))
        dm.invalidate_pending_tasks_locked(db, rid, 'off' if mode == 'off' else 'listen')
    rp.set_room_execution_policy(db, rid, room_kind='group', mode=('never_auto_reply' if mode == 'off' else 'listen_only'), actor=actor)
    return {
        'ok': True, 'room_id': rid, 'title': c[1], 'mode': mode,
        'mode_zh': GROUP_MODES[mode], 'grant_id': None,
        'message': f'已关闭群聊「{c[1]}」自动回复：{GROUP_MODES[mode]}。',
    }


def group_status_map(db):
    """Return {room_id_str: {mode, mode_zh, plain_status, grant_active}} for all DingTalk group chats."""
    out = {}
    aid = _db_acct(db)
    rows = db.execute(
        "SELECT id, title, coalesce(identity_status,'confirmed') FROM conversations WHERE kind='group' AND platform='dingtalk' AND account_id=? ORDER BY id",
        (aid,),
    ).fetchall()
    for rid, title, idst in rows:
        r = get(db, rid)
        if not r:
            rpol = rp.get_room_execution_policy(db, rid)
            pm = rpol.get('mode', 'inherit_global')
            if pm == 'forbid_ai':
                st = '⚪ 禁止 AI 读取'
            elif pm == 'temp_paused':
                st = '🟠 临时暂停中'
            elif pm == 'never_auto_reply':
                st = '⚪ 永不自动回复'
            else:
                st = '🔵 仅记录不回复'
            out[str(rid)] = {'room_id': rid, 'title': title, 'mode': 'listen', 'mode_zh': '仅记录不回复', 'plain_status': st, 'grant_active': False}
        else:
            m = r['mode']
            st_map = {
                'at_auto': '🟢 自动回复（仅 @我）',
                'all_auto': '🟢 自动回复（群内低风险）',
                'draft': '🟢 人工审核（弹窗确认）',
                'listen': '🔵 仅记录不回复',
                'off': '⚪ 已关闭',
            }
            out[str(rid)] = {
                'room_id': rid, 'title': title, 'mode': m,
                'mode_zh': GROUP_MODES.get(m, m),
                'plain_status': st_map.get(m, m),
                'grant_active': bool(m in ('at_auto', 'all_auto') and r.get('grant_id')),
            }
    return out
