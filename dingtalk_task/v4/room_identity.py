"""Unified Conversation Identity Resolver (Phase 3 Round 3 · P0-01).

Resolves captured DingTalk (and multi-platform) conversation snapshots BEFORE any event,
snapshot, or pending batch is written to the database.

Key invariants:
1. Never treat `title` alone as a permanent unique conversation ID (`source_key`).
2. Never concatenate unstable fields (title + member_count + last_body) to fake a permanent ID.
3. Always scope resolution by `(platform, account_id)`.
4. When a real `platform_conversation_id` is exposed (e.g., DingTalk `cid` from AXURL), match by
   `(platform, account_id, platform_conversation_id)`, tracking title renames in `former_titles`.
5. When `platform_conversation_id` is unavailable, combine multi-evidence (stable message overlap,
   confirmed kind `group` vs `direct`, organization, peer `stable_user_id`s, non-default avatar hashes).
6. On any same-title conflict, multi-candidate ambiguity, or unverifiable identity:
   - Quarantine raw capture into `conversation_conflicts` (status='open').
   - NEVER merge into existing same-title rooms.
   - NEVER pollute existing `events`, `snapshots`, `pending`, or formal AI context.
   - NEVER allow auto-send on conflicted/unverified rooms.
7. Support persistent manual binding (bind to existing / create distinct room / rebind) with
   full transactional audit trail & undo (`conversation_identity_history`).
"""
import hashlib
import json
import sqlite3
import uuid

DEFAULT_PLATFORM = 'dingtalk'
DEFAULT_ACCOUNT = None


def _ri_acct(db, explicit=None):
    import account_guard as _ag
    return _ag.resolve_db_account_id(db, explicit, allow_legacy_default=False)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS conversation_conflicts(
    id INTEGER PRIMARY KEY,
    platform TEXT NOT NULL DEFAULT 'dingtalk',
    account_id TEXT NOT NULL DEFAULT 'default',
    captured_title TEXT NOT NULL,
    captured_kind TEXT DEFAULT 'unknown',
    platform_conversation_id TEXT,
    candidate_room_ids TEXT NOT NULL DEFAULT '[]',
    conflict_reason TEXT NOT NULL,
    evidence_signature TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    resolved_room_id INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_conv_conflicts_scope
    ON conversation_conflicts(platform, account_id, status, captured_title);

CREATE TABLE IF NOT EXISTS conversation_bindings(
    id INTEGER PRIMARY KEY,
    platform TEXT NOT NULL DEFAULT 'dingtalk',
    account_id TEXT NOT NULL DEFAULT 'default',
    captured_title TEXT NOT NULL,
    platform_conversation_id TEXT,
    evidence_signature TEXT NOT NULL,
    room_id INTEGER NOT NULL REFERENCES conversations(id),
    active INTEGER NOT NULL DEFAULT 1,
    reason TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_conv_bindings_lookup
    ON conversation_bindings(platform, account_id, active, evidence_signature);

CREATE TABLE IF NOT EXISTS conversation_identity_history(
    id INTEGER PRIMARY KEY,
    op_type TEXT NOT NULL,
    conflict_id INTEGER,
    from_room_id INTEGER,
    to_room_id INTEGER,
    before_json TEXT NOT NULL,
    after_json TEXT NOT NULL,
    reason TEXT,
    actor TEXT NOT NULL DEFAULT 'user',
    reverted INTEGER NOT NULL DEFAULT 0,
    reverted_at TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
"""


def _cols(db, table):
    return {r[1] for r in db.execute(f'pragma table_info({table})')}


def install(db):
    """Idempotently install P0-01 conversation identity tables & columns without touching existing data."""
    if not _cols(db, 'conversations'):
        return
    # Fast-path check for read-only connections
    try:
        qo = db.execute('pragma query_only').fetchone()[0]
    except sqlite3.Error:
        qo = 0
    if qo or db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_conv_platform_cid'").fetchone():
        return
    cols = _cols(db, 'conversations')
    if 'platform' not in cols:
        db.execute("ALTER TABLE conversations ADD COLUMN platform TEXT NOT NULL DEFAULT 'dingtalk'")
    if 'account_id' not in cols:
        db.execute("ALTER TABLE conversations ADD COLUMN account_id TEXT NOT NULL DEFAULT 'default'")
    if 'platform_conversation_id' not in cols:
        db.execute("ALTER TABLE conversations ADD COLUMN platform_conversation_id TEXT")
    if 'identity_status' not in cols:
        db.execute("ALTER TABLE conversations ADD COLUMN identity_status TEXT NOT NULL DEFAULT 'legacy'")
    if 'identity_confidence' not in cols:
        db.execute("ALTER TABLE conversations ADD COLUMN identity_confidence REAL NOT NULL DEFAULT 0.5")
    if 'identity_evidence' not in cols:
        db.execute("ALTER TABLE conversations ADD COLUMN identity_evidence TEXT")
    if 'former_titles' not in cols:
        db.execute("ALTER TABLE conversations ADD COLUMN former_titles TEXT NOT NULL DEFAULT '[]'")
    if 'organization' not in cols:
        db.execute("ALTER TABLE conversations ADD COLUMN organization TEXT")
    if 'member_count' not in cols:
        db.execute("ALTER TABLE conversations ADD COLUMN member_count INTEGER")
    if 'identity_confidence' not in cols:
        # SQLite 3.43 integrity_check needs the REAL default materialized on old rows.
        db.execute('UPDATE conversations SET identity_confidence=coalesce(identity_confidence,0.5)')
    # P0-04: Never call executescript() (which implicitly COMMITs any active caller transaction!).
    for stmt in SCHEMA_SQL.split(';'):
        s = stmt.strip()
        if s:
            db.execute(s)
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_conv_platform_cid "
        "ON conversations(platform, account_id, platform_conversation_id) "
        "WHERE platform_conversation_id IS NOT NULL AND platform_conversation_id != ''"
    )


def _norm_text(s):
    return ' '.join(str(s or '').strip().split())


def _extract_incoming_features(title, rows, evidence=None, room_meta=None):
    rm = room_meta if isinstance(room_meta, dict) else {}
    evs = evidence if isinstance(evidence, list) else []

    platform_cid = str(rm.get('platform_conversation_id') or rm.get('cid') or '').strip() or None
    org = str(rm.get('organization') or '').strip() or None
    member_count = rm.get('member_count')
    try:
        member_count = int(member_count) if member_count is not None and int(member_count) > 0 else None
    except (ValueError, TypeError):
        member_count = None

    hint = str(rm.get('room_kind_hint') or 'unknown').strip().lower()
    if hint not in ('group', 'direct', 'suspected_direct', 'unknown'):
        hint = 'unknown'
    group_signals = list(rm.get('group_signals') or [])
    direct_signals = list(rm.get('direct_signals') or [])
    if rm.get('header_direct_signal') and 'header_direct_signal' not in direct_signals:
        direct_signals.append('header_direct_signal')

    msg_keys = []
    other_senders = set()
    peer_suids = set()
    peer_avatars = set()
    body_pairs = []

    for idx, r in enumerate(rows or []):
        if not r or len(r) < 4:
            continue
        k, d, sender, body = r[0], r[1], str(r[2] or '').strip(), _norm_text(r[3])
        if d == 'time':
            continue
        if k:
            msg_keys.append(str(k))
        if body:
            body_pairs.append((d, sender, body))
        ev = evs[idx] if idx < len(evs) and isinstance(evs[idx], dict) else {}
        if d == 'other':
            if sender and sender != '身份未确认':
                other_senders.add(sender)
            suid = str(ev.get('stable_user_id') or '').strip()
            if suid:
                peer_suids.add(suid)
            av = str(ev.get('avatar_hash') or ev.get('avatar_url') or '').strip()
            if av and not any(tok in av.lower() for tok in ('default', 'placeholder', 'empty', 'blank')):
                peer_avatars.add(hashlib.sha256(av.encode()).hexdigest()[:16] if len(av) > 24 else av)
            if not org:
                eorg = str(ev.get('organization') or '').strip()
                if eorg:
                    org = eorg

    # Infer strong kind from capture if explicit signals exist
    confirmed_kind = 'unknown'
    if hint == 'group' or group_signals or (member_count and member_count >= 3) or len(other_senders) >= 2 or len(peer_suids) >= 2:
        confirmed_kind = 'group'
    elif hint == 'direct' and (direct_signals or rm.get('header_direct_signal')):
        confirmed_kind = 'direct'

    # Deterministic evidence signature used ONLY for manual binding recall (never as a permanent room ID!)
    sig_parts = {
        'title': str(title or '').strip(),
        'cid': platform_cid or '',
        'kind': confirmed_kind,
        'org': org or '',
        'suids': sorted(peer_suids),
        'avatars': sorted(peer_avatars),
        'senders': sorted(other_senders),
    }
    evidence_sig = hashlib.sha256(json.dumps(sig_parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]

    return {
        'title': str(title or '').strip(),
        'platform_cid': platform_cid,
        'organization': org,
        'member_count': member_count,
        'kind_hint': hint,
        'confirmed_kind': confirmed_kind,
        'group_signals': group_signals,
        'direct_signals': direct_signals,
        'msg_keys': msg_keys,
        'body_pairs': body_pairs,
        'other_senders': sorted(other_senders),
        'peer_suids': sorted(peer_suids),
        'peer_avatars': sorted(peer_avatars),
        'evidence_sig': evidence_sig,
        'unverifiable': bool(rm.get('identity_unverifiable')),
    }


def _room_profile(db, rid):
    """Collect stored multi-evidence profile for an existing conversation."""
    row = db.execute(
        "SELECT id, title, source_key, kind, platform, account_id, platform_conversation_id, "
        "identity_status, identity_confidence, identity_evidence, former_titles, organization, member_count "
        "FROM conversations WHERE id=?",
        (rid,),
    ).fetchone()
    if not row:
        return None
    ev_stored = {}
    try:
        ev_stored = json.loads(row[9]) if row[9] else {}
    except (ValueError, TypeError):
        ev_stored = {}
    former = []
    try:
        former = json.loads(row[10]) if row[10] else []
    except (ValueError, TypeError):
        former = []

    # Check kind confidence from conversation_kind_evidence if present
    kind_conf = 'none'
    try:
        kc_row = db.execute("SELECT kind_confidence FROM conversations WHERE id=?", (rid,)).fetchone()
        if kc_row and kc_row[0]:
            kind_conf = kc_row[0]
    except sqlite3.Error:
        pass

    # Stored peer stable_user_ids, avatars, named senders, orgs from identities
    id_cols = _cols(db, 'identities')
    suid_expr = 'coalesce(nullif(stable_user_id,""), nullif(stable_id,""))' if 'stable_user_id' in id_cols else 'stable_id'
    id_rows = db.execute(
        f"SELECT label, {suid_expr}, avatar_hash, organization, sender_type FROM identities WHERE room=?",
        (rid,),
    ).fetchall()
    peer_suids = set(ev_stored.get('peer_suids') or [])
    peer_avatars = set(ev_stored.get('peer_avatars') or [])
    peer_senders = set(ev_stored.get('other_senders') or [])
    orgs = set()
    if row[11]:
        orgs.add(str(row[11]).strip())
    if ev_stored.get('organization'):
        orgs.add(str(ev_stored['organization']).strip())
    for label, suid, av, iorg, stype in id_rows:
        if stype == 'self' or label == '__self__':
            continue
        if label and label != '身份未确认':
            peer_senders.add(str(label).strip())
        if suid:
            peer_suids.add(str(suid).strip())
        if av and not any(tok in str(av).lower() for tok in ('default', 'placeholder', 'empty', 'blank')):
            peer_avatars.add(str(av).strip())
        if iorg:
            orgs.add(str(iorg).strip())

    return {
        'id': row[0],
        'title': row[1],
        'source_key': row[2],
        'kind': row[3] or 'unknown',
        'kind_confidence': kind_conf,
        'platform': row[4] or DEFAULT_PLATFORM,
        'account_id': row[5] or DEFAULT_ACCOUNT,
        'platform_cid': row[6] or None,
        'identity_status': row[7] or 'legacy',
        'identity_confidence': float(row[8] or 0.5),
        'evidence': ev_stored,
        'former_titles': former,
        'organizations': sorted(o for o in orgs if o),
        'member_count': row[12] or ev_stored.get('member_count'),
        'peer_suids': sorted(peer_suids),
        'peer_avatars': sorted(peer_avatars),
        'peer_senders': sorted(peer_senders),
    }


def _find_message_overlap_rooms(db, platform, account_id, features):
    """Find rooms in (platform, account_id) that have strong message overlap with incoming capture."""
    key_hits = {}
    for mk in features['msg_keys']:
        for (rid,) in db.execute(
            "SELECT e.room FROM events e JOIN conversations c ON c.id=e.room "
            "WHERE c.platform=? AND c.account_id=? AND e.message_key=?",
            (platform, account_id, mk),
        ).fetchall():
            key_hits[rid] = key_hits.get(rid, 0) + 1
    if key_hits:
        return key_hits, 'message_key_overlap'

    # Check >= 2 consecutive exact (direction, body) matches (for captures without stable message_key)
    bp = features['body_pairs']
    if len(bp) >= 2:
        cand_rooms = {}
        # Limit scan to rooms in this platform/account that share at least the first or last body
        sample_bodies = list({b for _, _, b in bp if len(b) >= 4})[:6]
        if sample_bodies:
            placeholders = ','.join('?' * len(sample_bodies))
            rids = [
                r[0] for r in db.execute(
                    f"SELECT DISTINCT e.room FROM events e JOIN conversations c ON c.id=e.room "
                    f"WHERE c.platform=? AND c.account_id=? AND e.body IN ({placeholders})",
                    (platform, account_id, *sample_bodies),
                ).fetchall()
            ]
            for rid in rids:
                existing = [
                    (d, _norm_text(b))
                    for d, b in db.execute(
                        "SELECT direction, body FROM events WHERE room=? AND position IS NOT NULL ORDER BY position, id",
                        (rid,),
                    ).fetchall()
                ]
                in_seq = [(d, b) for d, _, b in bp]
                # Count longest contiguous exact match of length >= 2
                best = 0
                for i in range(len(existing)):
                    for j in range(len(in_seq)):
                        k = 0
                        while i + k < len(existing) and j + k < len(in_seq) and existing[i + k] == in_seq[j + k]:
                            k += 1
                        if k > best:
                            best = k
                if best >= 2:
                    cand_rooms[rid] = best
        if cand_rooms:
            return cand_rooms, 'body_sequence_overlap'
    return {}, None


def _check_contradiction(existing, features, has_msg_overlap=False):
    """Return (is_conflict, reason_code) when incoming capture contradicts an existing room."""
    # 1) Platform conversation ID mismatch
    if existing['platform_cid'] and features['platform_cid'] and existing['platform_cid'] != features['platform_cid']:
        return True, 'platform_cid_mismatch'

    # 2) Confirmed kind mismatch (group vs direct)
    ek = existing['kind']
    fk = features['confirmed_kind']
    if ek in ('group', 'direct') and fk in ('group', 'direct') and ek != fk:
        # Allow legacy/suspected direct->group upgrade ONLY when there is message overlap or shared participants!
        shared_suid = bool(set(existing['peer_suids']) & set(features['peer_suids']))
        shared_av = bool(set(existing['peer_avatars']) & set(features['peer_avatars']))
        if not (has_msg_overlap or shared_suid or shared_av):
            return True, 'same_title_kind_mismatch'

    if has_msg_overlap:
        if existing['kind']=='direct' and existing['peer_suids'] and features['peer_suids'] and not set(existing['peer_suids']).intersection(features['peer_suids']):
            return True, 'same_title_direct_distinct_peer'
        if features['organization'] and existing['organizations'] and features['organization'] not in existing['organizations']:
            return True, 'same_title_org_conflict'
        return False, None

    # 3) Explicit organization conflict with zero message overlap
    in_org = features['organization']
    if in_org and existing['organizations'] and in_org not in existing['organizations']:
        shared_suid = bool(set(existing['peer_suids']) & set(features['peer_suids']))
        if not shared_suid:
            return True, 'same_title_org_conflict'

    # 4) Disjoint confirmed participants (peer stable_user_ids or non-default avatars) with zero message overlap
    ex_suids = set(existing['peer_suids'])
    in_suids = set(features['peer_suids'])
    ex_avs = set(existing['peer_avatars'])
    in_avs = set(features['peer_avatars'])
    ex_names = set(existing['peer_senders'])
    in_names = set(features['other_senders'])

    if ek == 'direct' or fk == 'direct':
        # Two DMs with the same title but different peer stable_user_id or non-default avatar -> collision!
        if ex_suids and in_suids and not (ex_suids & in_suids):
            return True, 'same_title_direct_distinct_peer'
        if ex_avs and in_avs and not (ex_avs & in_avs):
            return True, 'same_title_direct_distinct_avatar'

    # For groups (or unknown): disjoint peer_suids AND (disjoint avatars or disjoint senders or member_count mismatch)
    if ex_suids and in_suids and not (ex_suids & in_suids):
        disjoint_names = bool(ex_names and in_names and not (ex_names & in_names))
        disjoint_avs = bool(ex_avs and in_avs and not (ex_avs & in_avs))
        mc_diff = bool(existing['member_count'] and features['member_count'] and existing['member_count'] != features['member_count'])
        if disjoint_names or disjoint_avs or mc_diff or (in_org and existing['organizations']):
            return True, 'same_title_distinct_participants'

    if ex_avs and in_avs and not (ex_avs & in_avs) and ex_names and in_names and not (ex_names & in_names):
        return True, 'same_title_distinct_participants'

    return False, None


def _merge_room_evidence(db, rid, features, renamed_from=None):
    """Update stored conversation evidence & metadata without losing prior evidence."""
    prof = _room_profile(db, rid)
    if not prof:
        return
    ev = dict(prof['evidence'] or {})
    suids = sorted(set(ev.get('peer_suids') or []) | set(features['peer_suids']))
    avs = sorted(set(ev.get('peer_avatars') or []) | set(features['peer_avatars']))
    senders = sorted(set(ev.get('other_senders') or []) | set(features['other_senders']))
    if suids:
        ev['peer_suids'] = suids
    if avs:
        ev['peer_avatars'] = avs
    if senders:
        ev['other_senders'] = senders
    if features['organization']:
        ev['organization'] = features['organization']
    if features['member_count']:
        ev['member_count'] = features['member_count']
    if features['platform_cid']:
        ev['platform_cid'] = features['platform_cid']

    former = list(prof['former_titles'] or [])
    new_title = prof['title']
    if renamed_from and renamed_from != features['title'] and features['title']:
        if renamed_from not in former:
            former.append(renamed_from)
        new_title = features['title']
        db.execute(
            "INSERT INTO conversation_identity_history(op_type, from_room_id, to_room_id, before_json, after_json, reason, actor) "
            "VALUES ('rename', ?, ?, ?, ?, 'detected_rename', 'system')",
            (rid, rid, json.dumps({'title': renamed_from}, ensure_ascii=False), json.dumps({'title': new_title}, ensure_ascii=False)),
        )

    new_cid = prof['platform_cid'] or features['platform_cid']
    new_status = 'confirmed' if new_cid else (prof['identity_status'] if prof['identity_status'] == 'confirmed' else 'inferred')
    new_conf = 1.0 if new_cid else max(prof['identity_confidence'], 0.75 if (suids or avs) else 0.55)
    db.execute(
        "UPDATE conversations SET title=?, platform_conversation_id=?, identity_status=?, identity_confidence=?, "
        "identity_evidence=?, former_titles=?, organization=coalesce(?, organization), member_count=coalesce(?, member_count) "
        "WHERE id=?",
        (
            new_title,
            new_cid,
            new_status,
            new_conf,
            json.dumps(ev, ensure_ascii=False),
            json.dumps(former, ensure_ascii=False),
            features['organization'],
            features['member_count'],
            rid,
        ),
    )


def _create_room(db, title, platform, account_id, features):
    """Create a new formal conversation row with a guaranteed-unique source_key."""
    # Backward compatibility: first room for default dingtalk account without cid uses title as source_key if unused;
    # any subsequent same-title room, cid-backed room, or non-default account gets a guaranteed-unique source_key.
    if features['platform_cid']:
        source_key = f"cid:{platform}:{account_id}:{features['platform_cid']}"
    elif platform == DEFAULT_PLATFORM and account_id == DEFAULT_ACCOUNT and not db.execute(
        "SELECT 1 FROM conversations WHERE source_key=?", (title,)
    ).fetchone():
        source_key = title
    else:
        source_key = f"room:{platform}:{account_id}:{uuid.uuid4().hex[:12]}"

    kind = features['confirmed_kind'] if features['confirmed_kind'] in ('group', 'direct') else 'unknown'
    status = 'confirmed' if features['platform_cid'] else 'inferred'
    conf = 1.0 if features['platform_cid'] else (0.75 if (features['peer_suids'] or features['peer_avatars']) else 0.55)
    ev = {
        'platform_cid': features['platform_cid'],
        'organization': features['organization'],
        'member_count': features['member_count'],
        'peer_suids': features['peer_suids'],
        'peer_avatars': features['peer_avatars'],
        'other_senders': features['other_senders'],
    }
    rid = db.execute(
        "INSERT INTO conversations(title, source_key, kind, platform, account_id, platform_conversation_id, "
        "identity_status, identity_confidence, identity_evidence, former_titles, organization, member_count) "
        "VALUES (?,?,?,?,?,?,?,?,?,'[]',?,?)",
        (
            title,
            source_key,
            kind,
            platform,
            account_id,
            features['platform_cid'],
            status,
            conf,
            json.dumps(ev, ensure_ascii=False),
            features['organization'],
            features['member_count'],
        ),
    ).lastrowid
    return rid


def _quarantine_conflict(db, platform, account_id, title, rows, evidence, room_meta, mode, features, candidate_rids, reason):
    """Isolate ambiguous/conflicting capture without polluting any formal room."""
    payload = {
        'title': title,
        'mode': mode,
        'rows': rows,
        'evidence': evidence,
        'room_meta': room_meta,
        'features': {k: v for k, v in features.items() if k != 'body_pairs'},
    }
    ev_json = json.dumps(payload, ensure_ascii=False)
    # Deduplicate identical open conflict captures
    existing = db.execute(
        "SELECT id FROM conversation_conflicts WHERE platform=? AND account_id=? AND status='open' "
        "AND captured_title=? AND conflict_reason=? AND evidence_signature=? AND evidence_json=?",
        (platform, account_id, title, reason, features['evidence_sig'], ev_json),
    ).fetchone()
    if existing:
        cid = existing[0]
        db.execute("UPDATE conversation_conflicts SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (cid,))
        return cid
    cid = db.execute(
        "INSERT INTO conversation_conflicts(platform, account_id, captured_title, captured_kind, "
        "platform_conversation_id, candidate_room_ids, conflict_reason, evidence_signature, evidence_json, status) "
        "VALUES (?,?,?,?,?,?,?,?,?,'open')",
        (
            platform,
            account_id,
            title,
            features['confirmed_kind'],
            features['platform_cid'],
            json.dumps(sorted(set(candidate_rids))),
            reason,
            features['evidence_sig'],
            ev_json,
        ),
    ).lastrowid
    return cid


def resolve_conversation_identity(db, title, rows, evidence=None, room_meta=None,
                                  platform=DEFAULT_PLATFORM, account_id=DEFAULT_ACCOUNT, mode='live'):
    """Resolve captured conversation BEFORE writing snapshots/events/pending.

    Returns dict:
      {
        'status': 'resolved' | 'isolated',
        'room_id': int | None,
        'conflict_id': int | None,
        'reason': str,
        'confidence': float,
        'created': bool,
        'renamed_from': str | None,
      }
    """
    install(db)
    platform = str(platform or DEFAULT_PLATFORM).strip() or DEFAULT_PLATFORM
    account_id = _ri_acct(db, account_id)
    raw_title = str(title or '').strip()
    features = _extract_incoming_features(raw_title, rows, evidence=evidence, room_meta=room_meta)

    # Rule 0: Unverifiable title or explicitly unverifiable capture -> isolate immediately!
    if not raw_title or '未核实' in raw_title or features['unverifiable']:
        cid = _quarantine_conflict(
            db, platform, account_id, raw_title or '(未核实会话)', rows, evidence, room_meta, mode,
            features, [], 'unverifiable_identity',
        )
        return {'status': 'isolated', 'room_id': None, 'conflict_id': cid, 'reason': 'unverifiable_identity', 'confidence': 0.0, 'created': False, 'renamed_from': None}

    # Rule 1: Real platform_conversation_id match (strongest, survives renames!)
    if features['platform_cid']:
        row = db.execute(
            "SELECT id, title FROM conversations WHERE platform=? AND account_id=? AND platform_conversation_id=?",
            (platform, account_id, features['platform_cid']),
        ).fetchone()
        if row:
            rid, old_title = row
            renamed = old_title if old_title != raw_title else None
            _merge_room_evidence(db, rid, features, renamed_from=renamed)
            return {'status': 'resolved', 'room_id': rid, 'conflict_id': None, 'reason': 'platform_conversation_id', 'confidence': 1.0, 'created': False, 'renamed_from': renamed}
        # New distinct platform_conversation_id: check if an unclaimed legacy room with same title & compatible evidence should claim it
        legacy_cands = [
            r[0] for r in db.execute(
                "SELECT id FROM conversations WHERE platform=? AND account_id=? AND title=? "
                "AND (platform_conversation_id IS NULL OR platform_conversation_id='')",
                (platform, account_id, raw_title),
            ).fetchall()
        ]
        overlap_map, _ = _find_message_overlap_rooms(db, platform, account_id, features)
        compatible_legacy = []
        for lrid in legacy_cands:
            prof = _room_profile(db, lrid)
            has_ov = lrid in overlap_map
            is_conf, _ = _check_contradiction(prof, features, has_msg_overlap=has_ov)
            if not is_conf and (has_ov or (set(prof['peer_suids']) & set(features['peer_suids']))):
                compatible_legacy.append(lrid)
        if len(compatible_legacy) == 1:
            rid = compatible_legacy[0]
            _merge_room_evidence(db, rid, features)
            return {'status': 'resolved', 'room_id': rid, 'conflict_id': None, 'reason': 'platform_cid_claimed_legacy', 'confidence': 0.98, 'created': False, 'renamed_from': None}
        # Otherwise create a brand-new confirmed room for this distinct platform_conversation_id!
        rid = _create_room(db, raw_title, platform, account_id, features)
        return {'status': 'resolved', 'room_id': rid, 'conflict_id': None, 'reason': 'created_with_platform_cid', 'confidence': 1.0, 'created': True, 'renamed_from': None}

    # Rule 2: Persistent active manual binding (survives restarts!)
    bind_row = db.execute(
        "SELECT room_id FROM conversation_bindings "
        "WHERE platform=? AND account_id=? AND active=1 AND evidence_signature=? "
        "ORDER BY id DESC LIMIT 1",
        (platform, account_id, features['evidence_sig']),
    ).fetchone()
    if bind_row:
        rid = bind_row[0]
        prof = _room_profile(db, rid)
        if prof:
            renamed = prof['title'] if prof['title'] != raw_title else None
            _merge_room_evidence(db, rid, features, renamed_from=renamed)
            return {'status': 'resolved', 'room_id': rid, 'conflict_id': None, 'reason': 'manual_binding', 'confidence': 0.95, 'created': False, 'renamed_from': renamed}

    # Rule 3: Exact message overlap (handles renames & same-title disambiguation!)
    overlap_map, ov_reason = _find_message_overlap_rooms(db, platform, account_id, features)
    if len(overlap_map) == 1:
        rid = next(iter(overlap_map.keys()))
        prof = _room_profile(db, rid)
        is_conf, conf_reason = _check_contradiction(prof, features, has_msg_overlap=True)
        # A single common message is not evidence of a rename.
        if not is_conf and (prof['title']==raw_title or (ov_reason=='message_key_overlap' and overlap_map[rid]>=2)):
            renamed = prof['title'] if prof['title'] != raw_title else None
            _merge_room_evidence(db, rid, features, renamed_from=renamed)
            return {'status': 'resolved', 'room_id': rid, 'conflict_id': None, 'reason': ov_reason, 'confidence': 0.92, 'created': False, 'renamed_from': renamed}

    # Rule 4: Same-title candidate lookup inside (platform, account_id)
    same_title_rows = db.execute(
        "SELECT id, title, former_titles FROM conversations WHERE platform=? AND account_id=?",
        (platform, account_id),
    ).fetchall()
    same_title_rids = []
    for cand_id, cand_title, cand_former_raw in same_title_rows:
        if cand_title == raw_title:
            same_title_rids.append(cand_id)
            continue
        try:
            ft = json.loads(cand_former_raw or '[]')
        except (ValueError, TypeError):
            ft = []
        if raw_title in ft:
            same_title_rids.append(cand_id)

    # Case 4A: Zero existing rooms with this title in this (platform, account_id) -> create cleanly
    if not same_title_rids:
        rid = _create_room(db, raw_title, platform, account_id, features)
        return {'status': 'resolved', 'room_id': rid, 'conflict_id': None, 'reason': 'new_room_in_scope', 'confidence': 0.7, 'created': True, 'renamed_from': None}

    # Case 4B: Multiple existing rooms share this title -> must disambiguate uniquely via multi-evidence, else ISOLATE!
    if len(same_title_rids) >= 2:
        matched = []
        for cand_id in same_title_rids:
            prof = _room_profile(db, cand_id)
            has_ov = cand_id in overlap_map
            is_conf, _ = _check_contradiction(prof, features, has_msg_overlap=has_ov)
            if is_conf:
                continue
            # Require positive multi-evidence confirmation (overlap OR shared peer_suids OR shared non-default avatars)
            pos_score = 0
            if has_ov:
                pos_score += 3
            if set(prof['peer_suids']) & set(features['peer_suids']):
                pos_score += 2
            if set(prof['peer_avatars']) & set(features['peer_avatars']):
                pos_score += 2
            if features['organization'] and features['organization'] in prof['organizations']:
                pos_score += 1
            if features['confirmed_kind'] in ('group', 'direct') and prof['kind'] == features['confirmed_kind']:
                pos_score += 1
            if has_ov or (prof['kind']=='direct' and set(prof['peer_suids']) & set(features['peer_suids'])):
                matched.append((pos_score, cand_id))
        matched.sort(reverse=True)
        if len(matched) == 1 or (len(matched) >= 2 and matched[0][0] >= matched[1][0] + 2):
            rid = matched[0][1]
            _merge_room_evidence(db, rid, features)
            return {'status': 'resolved', 'room_id': rid, 'conflict_id': None, 'reason': 'multi_evidence_disambiguated', 'confidence': 0.85, 'created': False, 'renamed_from': None}
        cid = _quarantine_conflict(
            db, platform, account_id, raw_title, rows, evidence, room_meta, mode,
            features, same_title_rids, 'same_title_ambiguous_multi_candidates',
        )
        return {'status': 'isolated', 'room_id': None, 'conflict_id': cid, 'reason': 'same_title_ambiguous_multi_candidates', 'confidence': 0.0, 'created': False, 'renamed_from': None}

    # Case 4C: Exactly 1 existing room with this title -> check contradiction before resolving
    rid = same_title_rids[0]
    prof = _room_profile(db, rid)
    has_ov = rid in overlap_map
    is_conf, conf_reason = _check_contradiction(prof, features, has_msg_overlap=has_ov)
    if is_conf:
        cid = _quarantine_conflict(
            db, platform, account_id, raw_title, rows, evidence, room_meta, mode,
            features, [rid], conf_reason,
        )
        return {'status': 'isolated', 'room_id': None, 'conflict_id': cid, 'reason': conf_reason, 'confidence': 0.0, 'created': False, 'renamed_from': None}

    _merge_room_evidence(db, rid, features)
    return {'status': 'resolved', 'room_id': rid, 'conflict_id': None, 'reason': 'single_candidate_compatible', 'confidence': 0.75 if (features['peer_suids'] or features['peer_avatars']) else 0.6, 'created': False, 'renamed_from': None}


def preview_resolve_conversation_identity(db, title, rows, evidence=None, room_meta=None,
                                          platform=DEFAULT_PLATFORM, account_id=DEFAULT_ACCOUNT):
    """P0-06: 100% read-only pre-write conversation identity check.

    Executes the EXACT same multi-evidence rules as `resolve_conversation_identity` WITHOUT
    creating any conversation, updating any row, or writing to `conversation_conflicts`.
    Returns:
      {
        'status': 'resolved' | 'would_create' | 'isolated',
        'room_id': int | None,
        'reason': str,
        'confidence': float,
        'candidate_room_ids': list[int],
        'renamed_from': str | None,
      }
    """
    platform = str(platform or DEFAULT_PLATFORM).strip() or DEFAULT_PLATFORM
    account_id = _ri_acct(db, account_id)
    raw_title = str(title or '').strip()
    features = _extract_incoming_features(raw_title, rows, evidence=evidence, room_meta=room_meta)

    if not raw_title or '未核实' in raw_title or features['unverifiable']:
        return {'status': 'isolated', 'room_id': None, 'reason': 'unverifiable_identity', 'confidence': 0.0, 'candidate_room_ids': [], 'renamed_from': None}

    if features['platform_cid']:
        row = db.execute(
            "SELECT id, title FROM conversations WHERE platform=? AND account_id=? AND platform_conversation_id=?",
            (platform, account_id, features['platform_cid']),
        ).fetchone()
        if row:
            rid, old_title = row
            renamed = old_title if old_title != raw_title else None
            return {'status': 'resolved', 'room_id': rid, 'reason': 'platform_conversation_id', 'confidence': 1.0, 'candidate_room_ids': [rid], 'renamed_from': renamed}
        legacy_cands = [
            r[0] for r in db.execute(
                "SELECT id FROM conversations WHERE platform=? AND account_id=? AND title=? "
                "AND (platform_conversation_id IS NULL OR platform_conversation_id='')",
                (platform, account_id, raw_title),
            ).fetchall()
        ]
        overlap_map, _ = _find_message_overlap_rooms(db, platform, account_id, features)
        compatible_legacy = []
        for lrid in legacy_cands:
            prof = _room_profile(db, lrid)
            has_ov = lrid in overlap_map
            is_conf, _ = _check_contradiction(prof, features, has_msg_overlap=has_ov)
            if not is_conf and (has_ov or (set(prof['peer_suids']) & set(features['peer_suids']))):
                compatible_legacy.append(lrid)
        if len(compatible_legacy) == 1:
            return {'status': 'resolved', 'room_id': compatible_legacy[0], 'reason': 'platform_cid_claimed_legacy', 'confidence': 0.98, 'candidate_room_ids': compatible_legacy, 'renamed_from': None}
        return {'status': 'would_create', 'room_id': None, 'reason': 'created_with_platform_cid', 'confidence': 1.0, 'candidate_room_ids': [], 'renamed_from': None}

    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_bindings'").fetchone():
        bind_row = db.execute(
            "SELECT room_id FROM conversation_bindings "
            "WHERE platform=? AND account_id=? AND active=1 AND evidence_signature=? "
            "ORDER BY id DESC LIMIT 1",
            (platform, account_id, features['evidence_sig']),
        ).fetchone()
        if bind_row:
            rid = bind_row[0]
            prof = _room_profile(db, rid)
            if prof:
                renamed = prof['title'] if prof['title'] != raw_title else None
                return {'status': 'resolved', 'room_id': rid, 'reason': 'manual_binding', 'confidence': 0.95, 'candidate_room_ids': [rid], 'renamed_from': renamed}

    overlap_map, ov_reason = _find_message_overlap_rooms(db, platform, account_id, features)
    if len(overlap_map) == 1:
        rid = next(iter(overlap_map.keys()))
        prof = _room_profile(db, rid)
        is_conf, _ = _check_contradiction(prof, features, has_msg_overlap=True)
        if not is_conf and (prof['title'] == raw_title or (ov_reason == 'message_key_overlap' and overlap_map[rid] >= 2)):
            renamed = prof['title'] if prof['title'] != raw_title else None
            return {'status': 'resolved', 'room_id': rid, 'reason': ov_reason, 'confidence': 0.92, 'candidate_room_ids': [rid], 'renamed_from': renamed}

    same_title_rows = db.execute(
        "SELECT id, title, former_titles FROM conversations WHERE platform=? AND account_id=?",
        (platform, account_id),
    ).fetchall()
    same_title_rids = []
    for cand_id, cand_title, cand_former_raw in same_title_rows:
        if cand_title == raw_title:
            same_title_rids.append(cand_id)
            continue
        try:
            ft = json.loads(cand_former_raw or '[]')
        except (ValueError, TypeError):
            ft = []
        if raw_title in ft:
            same_title_rids.append(cand_id)

    if not same_title_rids:
        return {'status': 'would_create', 'room_id': None, 'reason': 'new_room_in_scope', 'confidence': 0.7, 'candidate_room_ids': [], 'renamed_from': None}

    if len(same_title_rids) >= 2:
        matched = []
        for cand_id in same_title_rids:
            prof = _room_profile(db, cand_id)
            has_ov = cand_id in overlap_map
            is_conf, _ = _check_contradiction(prof, features, has_msg_overlap=has_ov)
            if is_conf:
                continue
            pos_score = 0
            if has_ov:
                pos_score += 3
            if set(prof['peer_suids']) & set(features['peer_suids']):
                pos_score += 2
            if set(prof['peer_avatars']) & set(features['peer_avatars']):
                pos_score += 2
            if features['organization'] and features['organization'] in prof['organizations']:
                pos_score += 1
            if features['confirmed_kind'] in ('group', 'direct') and prof['kind'] == features['confirmed_kind']:
                pos_score += 1
            if has_ov or (prof['kind'] == 'direct' and set(prof['peer_suids']) & set(features['peer_suids'])):
                matched.append((pos_score, cand_id))
        matched.sort(reverse=True)
        if len(matched) == 1 or (len(matched) >= 2 and matched[0][0] >= matched[1][0] + 2):
            return {'status': 'resolved', 'room_id': matched[0][1], 'reason': 'multi_evidence_disambiguated', 'confidence': 0.85, 'candidate_room_ids': [matched[0][1]], 'renamed_from': None}
        return {'status': 'isolated', 'room_id': None, 'reason': 'same_title_ambiguous_multi_candidates', 'confidence': 0.0, 'candidate_room_ids': same_title_rids, 'renamed_from': None}

    rid = same_title_rids[0]
    prof = _room_profile(db, rid)
    has_ov = rid in overlap_map
    is_conf, conf_reason = _check_contradiction(prof, features, has_msg_overlap=has_ov)
    if is_conf:
        return {'status': 'isolated', 'room_id': None, 'reason': conf_reason, 'confidence': 0.0, 'candidate_room_ids': [rid], 'renamed_from': None}

    return {'status': 'resolved', 'room_id': rid, 'reason': 'single_candidate_compatible', 'confidence': 0.75 if (features['peer_suids'] or features['peer_avatars']) else 0.6, 'candidate_room_ids': [rid], 'renamed_from': None}


def quarantine_unconfirmed_capture(db, title, rows, evidence=None, room_meta=None,
                                   reason='pre_write_identity_mismatch', candidate_room_ids=None,
                                   platform=DEFAULT_PLATFORM, account_id=DEFAULT_ACCOUNT, mode='idle_auto_sync'):
    """P0-06: Safely quarantine an unconfirmed capture into `conversation_conflicts` with ZERO formal event writes."""
    install(db)
    platform = str(platform or DEFAULT_PLATFORM).strip() or DEFAULT_PLATFORM
    account_id = _ri_acct(db, account_id)
    raw_title = str(title or '').strip() or '(未核实会话)'
    features = _extract_incoming_features(raw_title, rows, evidence=evidence, room_meta=room_meta)
    return _quarantine_conflict(
        db, platform, account_id, raw_title, rows, evidence, room_meta, mode,
        features, list(candidate_room_ids or []), reason,
    )


def list_conversation_conflicts(db, status='open', platform=None, account_id=None):
    install(db)
    q = "SELECT id, platform, account_id, captured_title, captured_kind, platform_conversation_id, candidate_room_ids, conflict_reason, evidence_signature, status, resolved_room_id, created_at FROM conversation_conflicts WHERE 1=1"
    args = []
    if status:
        q += " AND status=?"; args.append(status)
    if platform:
        q += " AND platform=?"; args.append(platform)
    if account_id:
        q += " AND account_id=?"; args.append(account_id)
    q += " ORDER BY id DESC"
    out = []
    for r in db.execute(q, args).fetchall():
        out.append({
            'conflict_id': r[0], 'platform': r[1], 'account_id': r[2],
            'captured_title': r[3], 'captured_kind': r[4], 'platform_conversation_id': r[5],
            'candidate_room_ids': json.loads(r[6] or '[]'), 'conflict_reason': r[7],
            'evidence_signature': r[8], 'status': r[9], 'resolved_room_id': r[10], 'created_at': r[11],
        })
    return out


def resolve_conflict_create_room(db, conflict_id, display_title=None, reason='user_created_distinct_room', timeline=None):
    """Manually resolve an isolated conflict by creating a brand-new distinct conversation & binding it."""
    install(db)
    row = db.execute(
        "SELECT id, platform, account_id, captured_title, captured_kind, platform_conversation_id, "
        "evidence_signature, evidence_json, status FROM conversation_conflicts WHERE id=?",
        (conflict_id,),
    ).fetchone()
    if not row:
        raise ValueError(f'conflict {conflict_id} not found')
    if row[8] != 'open':
        raise ValueError(f'conflict {conflict_id} is not open (status={row[8]})')
    platform, account_id, cap_title, _, _, ev_sig, ev_json = row[1], row[2], row[3], row[4], row[5], row[6], row[7]
    payload = json.loads(ev_json)
    features = _extract_incoming_features(cap_title, payload.get('rows'), payload.get('evidence'), payload.get('room_meta'))
    title_to_use = str(display_title or cap_title).strip()

    with db:
        before_max_ev = db.execute('SELECT coalesce(max(id), 0) FROM events').fetchone()[0]
        new_rid = _create_room(db, title_to_use, platform, account_id, features)
        db.execute("UPDATE conversations SET identity_status='confirmed', identity_confidence=1.0 WHERE id=?", (new_rid,))
        bind_id = db.execute(
            "INSERT INTO conversation_bindings(platform, account_id, captured_title, platform_conversation_id, evidence_signature, room_id, active, reason) "
            "VALUES (?,?,?,?,?,?,1,?)",
            (platform, account_id, cap_title, features['platform_cid'], ev_sig, new_rid, reason),
        ).lastrowid
        db.execute(
            "UPDATE conversation_conflicts SET status='created_new', resolved_room_id=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (new_rid, conflict_id),
        )
        # Replay quarantined rows directly into new_rid if timeline provided
        created_event_ids = []
        if timeline is not None:
            timeline._ingest_into_room(
                new_rid, title_to_use, payload.get('rows') or [], payload.get('mode') or 'live',
                evidence=payload.get('evidence'), room_meta=payload.get('room_meta'),
            )
            created_event_ids = [
                r[0] for r in db.execute('SELECT id FROM events WHERE id>? AND room=?', (before_max_ev, new_rid)).fetchall()
            ]
        op_id = db.execute(
            "INSERT INTO conversation_identity_history(op_type, conflict_id, from_room_id, to_room_id, before_json, after_json, reason, actor) "
            "VALUES ('create_from_conflict', ?, NULL, ?, ?, ?, ?, 'user')",
            (
                conflict_id,
                new_rid,
                json.dumps({'conflict_status': 'open', 'resolved_room_id': None}),
                json.dumps({'conflict_status': 'created_new', 'room_id': new_rid, 'binding_id': bind_id, 'created_event_ids': created_event_ids}),
                reason,
            ),
        ).lastrowid
    return {'ok': True, 'op_id': op_id, 'room_id': new_rid, 'binding_id': bind_id, 'created_event_ids': created_event_ids}


def resolve_conflict_bind_existing(db, conflict_id, target_room_id, reason='user_bound_existing', timeline=None):
    """Manually bind an isolated conflict to an existing formal room (persistently across restarts)."""
    install(db)
    row = db.execute(
        "SELECT id, platform, account_id, captured_title, platform_conversation_id, evidence_signature, evidence_json, status "
        "FROM conversation_conflicts WHERE id=?",
        (conflict_id,),
    ).fetchone()
    if not row:
        raise ValueError(f'conflict {conflict_id} not found')
    if row[7] != 'open':
        raise ValueError(f'conflict {conflict_id} is not open (status={row[7]})')
    target = _room_profile(db, target_room_id)
    if not target:
        raise ValueError(f'target room {target_room_id} not found')
    if target['platform'] != row[1] or target['account_id'] != row[2]:
        raise ValueError('cross-account or cross-platform binding is forbidden')

    payload = json.loads(row[6])
    with db:
        before_max_ev = db.execute('SELECT coalesce(max(id), 0) FROM events').fetchone()[0]
        bind_id = db.execute(
            "INSERT INTO conversation_bindings(platform, account_id, captured_title, platform_conversation_id, evidence_signature, room_id, active, reason) "
            "VALUES (?,?,?,?,?,?,1,?)",
            (row[1], row[2], row[3], row[4], row[5], target_room_id, reason),
        ).lastrowid
        db.execute(
            "UPDATE conversation_conflicts SET status='bound_existing', resolved_room_id=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (target_room_id, conflict_id),
        )
        created_event_ids = []
        if timeline is not None:
            timeline._ingest_into_room(
                target_room_id, target['title'], payload.get('rows') or [], payload.get('mode') or 'live',
                evidence=payload.get('evidence'), room_meta=payload.get('room_meta'),
            )
            created_event_ids = [
                r[0] for r in db.execute('SELECT id FROM events WHERE id>? AND room=?', (before_max_ev, target_room_id)).fetchall()
            ]
        op_id = db.execute(
            "INSERT INTO conversation_identity_history(op_type, conflict_id, from_room_id, to_room_id, before_json, after_json, reason, actor) "
            "VALUES ('bind_conflict', ?, NULL, ?, ?, ?, ?, 'user')",
            (
                conflict_id,
                target_room_id,
                json.dumps({'conflict_status': 'open', 'resolved_room_id': None}),
                json.dumps({'conflict_status': 'bound_existing', 'room_id': target_room_id, 'binding_id': bind_id, 'created_event_ids': created_event_ids}),
                reason,
            ),
        ).lastrowid
    return {'ok': True, 'op_id': op_id, 'room_id': target_room_id, 'binding_id': bind_id, 'created_event_ids': created_event_ids}


def rebind_conversation_binding(db, binding_id, new_room_id, reason='user_corrected_binding'):
    """Correct an existing manual binding to point to a different room in the same (platform, account_id)."""
    install(db)
    row = db.execute(
        "SELECT id, platform, account_id, room_id, active FROM conversation_bindings WHERE id=?",
        (binding_id,),
    ).fetchone()
    if not row or not row[4]:
        raise ValueError(f'active binding {binding_id} not found')
    target = _room_profile(db, new_room_id)
    if not target or target['platform'] != row[1] or target['account_id'] != row[2]:
        raise ValueError('target room missing or cross-account/platform')
    old_rid = row[3]
    with db:
        db.execute("UPDATE conversation_bindings SET room_id=?, reason=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (new_room_id, reason, binding_id))
        op_id = db.execute(
            "INSERT INTO conversation_identity_history(op_type, conflict_id, from_room_id, to_room_id, before_json, after_json, reason, actor) "
            "VALUES ('rebind', NULL, ?, ?, ?, ?, ?, 'user')",
            (
                old_rid, new_room_id,
                json.dumps({'binding_id': binding_id, 'room_id': old_rid}),
                json.dumps({'binding_id': binding_id, 'room_id': new_room_id}),
                reason,
            ),
        ).lastrowid
    return {'ok': True, 'op_id': op_id, 'from_room_id': old_rid, 'to_room_id': new_room_id}


def undo_conversation_identity_op(db, op_id):
    """Transactionally undo a manual bind/create/rebind operation without losing unrelated formal events."""
    install(db)
    row = db.execute(
        "SELECT id, op_type, conflict_id, from_room_id, to_room_id, before_json, after_json, reverted "
        "FROM conversation_identity_history WHERE id=?",
        (op_id,),
    ).fetchone()
    if not row:
        raise ValueError(f'op {op_id} not found')
    if row[7]:
        raise ValueError(f'op {op_id} already reverted')
    op_type, conflict_id, from_rid, to_rid = row[1], row[2], row[3], row[4]
    before = json.loads(row[5] or '{}')
    after = json.loads(row[6] or '{}')

    with db:
        if op_type in ('create_from_conflict', 'bind_conflict'):
            bind_id = after.get('binding_id')
            if bind_id:
                db.execute("UPDATE conversation_bindings SET active=0, updated_at=CURRENT_TIMESTAMP WHERE id=?", (bind_id,))
            if conflict_id:
                db.execute(
                    "UPDATE conversation_conflicts SET status='open', resolved_room_id=NULL, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (conflict_id,),
                )
            # Quarantine any events strictly created during that conflict replay (never delete raw events; mark review!)
            created_eids = after.get('created_event_ids') or []
            for eid in created_eids:
                db.execute(
                    "INSERT OR REPLACE INTO event_review(event_id, kind, original_id, evidence) VALUES (?, 'sequence_review', NULL, ?)",
                    (eid, f'undo_conv_op_{op_id}'),
                )
            if op_type == 'create_from_conflict' and to_rid:
                db.execute(
                    "UPDATE conversations SET identity_status='conflict', identity_confidence=0.0 WHERE id=?",
                    (to_rid,),
                )
        elif op_type == 'rebind':
            bind_id = before.get('binding_id')
            if bind_id and from_rid:
                db.execute(
                    "UPDATE conversation_bindings SET room_id=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (from_rid, bind_id),
                )
        else:
            raise ValueError(f'unsupported undo op_type: {op_type}')

        db.execute(
            "UPDATE conversation_identity_history SET reverted=1, reverted_at=CURRENT_TIMESTAMP WHERE id=?",
            (op_id,),
        )
    return {'ok': True, 'reverted_op_id': op_id, 'op_type': op_type}
