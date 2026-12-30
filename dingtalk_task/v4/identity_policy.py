"""4074 P1-05: evidence-graded identity linking.

The project requirement is explicit: only "name + avatar" (or a stable platform user id)
may join the same person across group chats and private chats. A unique matching NAME
alone is NOT evidence of identity and must never reuse an existing person record.

Evidence ladder
--------------
stable platform user id equal          -> A_stable_id, auto link
name + real avatar hash, no conflict   -> B_name_avatar, auto link
name + organization equal             -> C_name_org, candidate only (no cross-room reuse)
name only                             -> D_name_only, no cross-room reuse
conflicting evidence                  -> X_evidence_conflict, manual confirmation
"""
import re

LEVEL_A = 'A_stable_id'
LEVEL_B = 'B_name_avatar'
LEVEL_C = 'C_name_org'
LEVEL_D = 'D_name_only'
LEVEL_X = 'X_evidence_conflict'

_HASH_RE = re.compile(r'^[0-9a-fA-F]{16,64}$')


def real_avatar_hash(value):
    """A real avatar hash must be a hex digest; placeholder/default avatars do not count."""
    s = str(value or '').strip()
    if not s or s.lower() in ('default', 'none', 'null', 'placeholder', '0'):
        return ''
    return s if _HASH_RE.match(s) else ''


def grade(*, stable_user_id='', name='', avatar_hash='', organization='', candidates=()):
    """Return the evidence verdict for one observed identity.

    `candidates` is an iterable of mappings with keys: id, stable_user_id,
    avatar_hash, organization (all optional). The function NEVER writes to the DB.
    """
    name = str(name or '').strip()
    sid = str(stable_user_id or '').strip()
    av = real_avatar_hash(avatar_hash)
    org = str(organization or '').strip()
    cands = [dict(c or {}) for c in candidates]
    ids = [int(c['id']) for c in cands if c.get('id') is not None]
    unique_ids = sorted(set(ids))

    def verdict(action, level, confidence, evidence, blocked=0, person_id=None):
        return {
            'action': action, 'level': level, 'confidence': confidence,
            'evidence': evidence, 'auto_link_blocked': blocked,
            'person_id': person_id, 'manual_review': level == LEVEL_X,
        }

    # 1) Stable platform user id — strongest evidence.
    if sid:
        exact = [c for c in cands if str(c.get('stable_user_id') or '').strip() == sid]
        owners = sorted({int(c['id']) for c in exact if c.get('id') is not None})
        if len(owners) == 1:
            return verdict('auto_link', LEVEL_A, 1.0, 'stable_user_id:' + sid, person_id=owners[0])
        if len(owners) > 1:
            return verdict('manual_review', LEVEL_X, 0.4, 'stable_user_id_conflict:' + sid, blocked=1)
        # No existing person carries this stable id: create a fresh person, do not
        # fall back to a name-only reuse.
        return verdict('no_link', LEVEL_A, 0.95, 'stable_user_id_new:' + sid)

    # 2) Name + real avatar hash (no conflict).
    if av:
        same = [c for c in cands if real_avatar_hash(c.get('avatar_hash')) == av]
        owners = sorted({int(c['id']) for c in same if c.get('id') is not None})
        if len(owners) == 1:
            return verdict('auto_link', LEVEL_B, 0.85, 'name_and_avatar:%s:%s' % (name, av), person_id=owners[0])
        if len(owners) > 1:
            return verdict('manual_review', LEVEL_X, 0.4, 'avatar_conflict:' + av, blocked=1)
        conflicting = [c for c in cands if c.get('avatar_hash') and real_avatar_hash(c.get('avatar_hash')) != av]
        if conflicting:
            return verdict('manual_review', LEVEL_X, 0.4, 'avatar_mismatch:%s' % av, blocked=1)
        # Evidence exists but no cross-room person to join yet.
        return verdict('no_link', LEVEL_B, 0.85, 'name_and_avatar_new:%s:%s' % (name, av))

    # 3) Name + organization -> candidate only.
    if org and name:
        same = [c for c in cands if str(c.get('organization') or '').strip() == org]
        owners = sorted({int(c['id']) for c in same if c.get('id') is not None})
        if len(unique_ids) > 1:
            return verdict('manual_review', LEVEL_X, 0.4, 'name_org_conflict:' + name, blocked=1)
        if len(owners) == 1:
            return verdict('candidate', LEVEL_C, 0.6, 'name_and_organization:%s:%s' % (name, org))
        return verdict('candidate', LEVEL_C, 0.6, 'name_and_organization_new:%s:%s' % (name, org))

    # 4) Name only -> never auto-link across rooms.
    if len(unique_ids) > 1:
        return verdict('manual_review', LEVEL_X, 0.35, 'name_conflict:' + name, blocked=1)
    # `auto_link_blocked` also hides the contact from the workbench, so do NOT set it
    # for a plain name-only identity: it is valid INSIDE this room, it simply may not
    # be joined across rooms. The `legacy` link level + name_only evidence is the gate.
    return verdict('no_link', LEVEL_D, 0.5, 'name_only:' + name)


def db_level(verdict):
    """Map the fine-grained 4074 grade onto the existing identity_links.level CHECK set.

    The precise grade is always preserved in `evidence` (and in `auto_link_blocked`),
    so no schema migration / formal-DB rewrite is needed.
    """
    lv = verdict['level']
    if lv in (LEVEL_A, LEVEL_B):
        return lv
    if lv in (LEVEL_C, LEVEL_X):
        return 'C_candidate'
    return 'legacy'


def link_row(identity_id, person_id, verdict):
    """Build the (identity_id, person_id, level, link_source, confidence, evidence) tuple."""
    ev = verdict['evidence']
    if verdict['level'] not in (LEVEL_A, LEVEL_B):
        ev = '%s|grade=%s' % (ev, verdict['level'])
    return (int(identity_id), int(person_id), db_level(verdict), 'collected',
            float(verdict['confidence']), ev)


def candidate_rows(db, *, name, stable_user_id='', avatar_hash='', organization='',
                   kind='human', direct_only=False, account_id=None):
    """Read-only candidate person lookup scoped strictly to the DB's owning account (never cross-account)."""
    import account_guard as _ag
    aid = _ag.resolve_db_account_id(db, account_id)
    sql = """SELECT p.id, p.stable_user_id, p.avatar_hash, p.organization
               FROM people p
               WHERE p.id != 1 AND p.platform='dingtalk' AND p.account_id=?
                 AND p.kind=? AND (p.name=? OR p.display_name=?)"""
    args = [aid, kind, name, name]
    if direct_only:
        sql += """ AND NOT EXISTS (
                    SELECT 1 FROM identities i JOIN conversations c ON c.id=i.room
                    WHERE i.person=p.id AND c.kind='direct'
                      AND c.platform='dingtalk' AND c.account_id=?)"""
        args.append(aid)
    try:
        rows = db.execute(sql, args).fetchall()
    except Exception:
        return []
    return [{'id': r[0], 'stable_user_id': r[1], 'avatar_hash': r[2], 'organization': r[3]} for r in rows]
