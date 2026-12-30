"""Phase 3 Round 1: Unified Contact Center, Cross-Session Attribution, Merge/Split/Undo, and Message Relations.

Principles:
- Single source of truth built additively on existing `people`, `identities`, `events`, `sender_evidence`,
  `attribution_history`, `attribution_reversals`, `identity_candidates`, `context_events`, and `contact_memory`.
- Strictly separates Person (real person), Source Identity (per-room expression), and Event (message in room).
- Never deletes original events or identities; every merge/split/reject/undo is transactional and reversible.
- Manual user fields (remark_name, organization, department, job_title, relation_type, tags, notes, starred)
  are NEVER overwritten by automatic collection.
- All queries and auto-matching are strictly scoped by (platform, account_id).
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import config as _cfg

DEFAULT_PLATFORM = 'dingtalk'
DEFAULT_ACCOUNT = None
SCHEMA_VERSION = '3.2.2'
AVATAR_CACHE_DIR = _cfg.avatar_cache_dir(create=False)

RELATION_TYPES = (
    '本人',
    '同事',
    '领导',
    '客户',
    '供应商',
    '合作伙伴',
    '外部联系人',
    '机器人',
    '未确认联系人',
    '其他',
)

DEFAULT_AVATAR_PATTERNS = (
    'default_avatar',
    'avatar_default',
    'default-avatar',
    'defaulticon',
    'blank_avatar',
    'placeholder',
    'anonymous',
    'text_avatar',
    'color_avatar',
    'letter_avatar',
    'system_avatar',
    '/default/',
    'default.png',
    'default.jpg',
    'default.svg',
)

MENTION_RE = re.compile(r'@([^\s@：:,，。！？?!;；()（）\[\]]{1,24})')
QUOTE_RE = re.compile(r'^(?:「|『|\[引用\]|引用\s+|>\s*)([^：:\n]{1,24})[：:]')


def _has_col(db, table, col):
    return any(r[1] == col for r in db.execute(f'pragma table_info({table})'))


def normalize_name(label):
    t = str(label or '').strip()
    m = re.match(r'^(.{1,24}?)[（(][^（()）]{1,24}[)）]$', t)
    base = m.group(1).strip() if m and m.group(1).strip() else t
    return re.sub(r'\s+', '', base)


def is_default_avatar(url_or_hash):
    raw = str(url_or_hash or '').strip()
    if not raw:
        return True
    low = raw.lower()
    if low.startswith('data:image/svg'):
        return True
    if any(pat in low for pat in DEFAULT_AVATAR_PATTERNS):
        return True
    if low in ('default', 'none', 'null', 'empty', '0' * 16, '0' * 32):
        return True
    return False


def normalize_avatar_fingerprint(url_or_hash):
    """Return (fingerprint_or_None, is_default). Strips temporary URL query params & OSS resize suffixes."""
    raw = str(url_or_hash or '').strip()
    if not raw:
        return None, True
    if is_default_avatar(raw):
        return None, True
    if re.fullmatch(r'[0-9a-fA-F]{12,64}', raw):
        return raw.lower()[:16], False
    if raw.startswith('http://') or raw.startswith('https://'):
        # Strip query/fragment & OSS resize suffix to stabilize fingerprint
        canonical = raw.split('?', 1)[0].split('#', 1)[0]
        canonical = re.sub(r'_\d+x\d+q\d+\.(webp|jpg|jpeg|png)$', '', canonical, flags=re.I)
        if is_default_avatar(canonical):
            return None, True
        return hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:16], False
    return None, True


def _full_company(org):
    """Extract normalized full company name (before department separator). Returns '' if missing or ambiguous."""
    s = str(org or '').strip()
    if not s or s.startswith('归属于') or '\n' in s:
        return ''
    for sep in (' - ', '－', '—', '/', '｜', '|'):
        if sep in s:
            s = s.split(sep, 1)[0].strip()
            break
    if '-' in s:
        head = s.split('-', 1)[0].strip()
        if len(head) >= 4:
            s = head
    return s if len(s) >= 4 else ''


def _bump_history(db, tag='contact'):
    db.execute(
        "insert or replace into sync_state(key,value,updated_at) values('history_version',?,current_timestamp)",
        (f"{tag}-{hashlib.sha256(os.urandom(8)).hexdigest()[:10]}",),
    )


def _pair_key(t1, id1, t2, id2):
    a = (str(t1), int(id1))
    b = (str(t2), int(id2))
    return (a, b) if a <= b else (b, a)


def _is_query_only(db):
    try:
        r = db.execute('pragma query_only').fetchone()
        return bool(r and r[0])
    except sqlite3.Error:
        return False


def _contacts_acct(db, explicit=None):
    import account_guard as _ag
    return _ag.resolve_db_account_id(db, explicit, allow_legacy_default=False)


def install(db, platform=DEFAULT_PLATFORM, account_id=DEFAULT_ACCOUNT, force=False):
    """Idempotently install Phase 3 contact tables, additive columns, and refreshed views.

    Fast-path: when schema is already at SCHEMA_VERSION (or connection is query_only with required tables),
    returns immediately with ZERO SQLite writes so read queries NEVER contend for write locks!
    """
    if not force:
        try:
            row = db.execute("select value from sync_state where key='contacts_schema_v'").fetchone()
            if row and row[0] == SCHEMA_VERSION:
                return
        except sqlite3.Error:
            pass
        if _is_query_only(db):
            # Read-only connection: never attempt DDL/DML writes
            return
    eff_acct = ''
    try:
        eff_acct = _contacts_acct(db, account_id)
    except Exception:
        eff_acct = str(account_id or '')
    adds = (
        ('conversations', 'platform', f"TEXT NOT NULL DEFAULT '{platform}'"),
        ('conversations', 'account_id', f"TEXT NOT NULL DEFAULT '{eff_acct}'"),
        ('people', 'platform', f"TEXT NOT NULL DEFAULT '{platform}'"),
        ('people', 'account_id', f"TEXT NOT NULL DEFAULT '{eff_acct}'"),
        ('people', 'stable_user_id', 'TEXT'),
        ('people', 'display_name', 'TEXT'),
        ('people', 'identity_status', "TEXT NOT NULL DEFAULT 'unverified'"),
        ('people', 'confidence', 'REAL NOT NULL DEFAULT 0'),
        ('people', 'avatar_hash', 'TEXT'),
        ('people', 'avatar_path', 'TEXT'),
        ('people', 'organization', 'TEXT'),
        ('people', 'department', 'TEXT'),
        ('people', 'job_title', 'TEXT'),
        ('people', 'first_seen', 'TEXT'),
        ('people', 'last_seen', 'TEXT'),
        ('people', 'first_message_time', 'TEXT'),
        ('people', 'last_message_time', 'TEXT'),
        ('identities', 'platform', f"TEXT NOT NULL DEFAULT '{platform}'"),
        ('identities', 'account_id', f"TEXT NOT NULL DEFAULT '{account_id}'"),
        ('identities', 'stable_user_id', 'TEXT'),
        ('identities', 'display_name', 'TEXT'),
        ('identities', 'avatar_is_default', 'INTEGER NOT NULL DEFAULT 0'),
        ('identities', 'first_seen', 'TEXT'),
        ('identities', 'source_origin', "TEXT NOT NULL DEFAULT 'collected'"),
        ('identities', 'manual_state', "TEXT NOT NULL DEFAULT 'normal'"),
        ('identities', 'auto_link_blocked', 'INTEGER NOT NULL DEFAULT 0'),
        ('message_relations', 'source', "TEXT NOT NULL DEFAULT 'auto'"),
        ('message_relations', 'active', 'INTEGER NOT NULL DEFAULT 1'),
        ('message_relations', 'invalidated_at', 'TEXT'),
        ('message_relations', 'invalidated_reason', 'TEXT'),
    )
    for table, col, ddl in adds:
        if db.execute("select 1 from sqlite_master where type='table' and name=?", (table,)).fetchone() and not _has_col(db, table, col):
            db.execute(f'alter table {table} add column {col} {ddl}')

    for ddl in (
        """create table if not exists contact_profiles(
            person_id integer primary key references people(id),
            remark_name text,
            remark_source text not null default 'manual',
            former_names text not null default '[]',
            organization text,
            organization_source text not null default 'none',
            department text,
            department_source text not null default 'none',
            job_title text,
            job_title_source text not null default 'none',
            relation_type text not null default '未确认联系人',
            relation_source text not null default 'inferred',
            is_starred integer not null default 0,
            avatar_hash text,
            avatar_path text,
            updated_at text default current_timestamp
        )""",
        """create table if not exists contact_tags(
            person_id integer not null references people(id),
            tag text not null,
            source text not null default 'manual',
            created_at text default current_timestamp,
            primary key(person_id, tag)
        )""",
        """create table if not exists contact_notes(
            id integer primary key,
            person_id integer not null references people(id),
            note text not null,
            source text not null default 'manual',
            created_at text default current_timestamp,
            updated_at text default current_timestamp
        )""",
        """create table if not exists identity_links(
            identity_id integer primary key references identities(id),
            person_id integer not null references people(id),
            level text not null check(level in ('A_stable_id','A_manual','B_name_avatar','C_candidate','legacy')),
            link_source text not null check(link_source in ('manual','system','collected')),
            confidence real not null default 0,
            evidence text not null,
            created_at text default current_timestamp,
            updated_at text default current_timestamp
        )""",
        """create table if not exists identity_exclusions(
            id integer primary key,
            entity_a_type text not null check(entity_a_type in ('person','identity')),
            entity_a_id integer not null,
            entity_b_type text not null check(entity_b_type in ('person','identity')),
            entity_b_id integer not null,
            reason text not null,
            created_by text not null default 'user',
            created_at text default current_timestamp,
            unique(entity_a_type, entity_a_id, entity_b_type, entity_b_id)
        )""",
        """create table if not exists identity_merge_history(
            op_id integer primary key,
            op_time text default current_timestamp,
            op_type text not null check(op_type in ('merge','split','reassign','unassign','reclassify_revert','manual_confirm','manual_reject','undo')),
            source_person_id integer,
            target_person_id integer,
            affected_identities text not null,
            before_mapping text not null,
            after_mapping text not null,
            evidence text not null,
            actor text not null check(actor in ('auto','user')),
            undone integer not null default 0,
            undone_at text,
            undone_by_op_id integer
        )""",
        """create table if not exists conversation_members(
            room integer not null references conversations(id),
            identity_id integer not null references identities(id),
            person_id integer references people(id),
            role text not null default 'member',
            first_seen text default current_timestamp,
            last_seen text default current_timestamp,
            primary key(room, identity_id)
        )""",
        """create table if not exists message_relations(
            id integer primary key,
            event_id integer not null references events(id),
            room integer not null references conversations(id),
            relation_type text not null check(relation_type in ('direct_peer_reply','quote','mention')),
            target_event_id integer references events(id),
            target_person_id integer references people(id),
            target_identity_id integer references identities(id),
            target_name text,
            evidence text not null,
            confidence real not null default 0,
            source text not null default 'auto',
            active integer not null default 1,
            invalidated_at text,
            invalidated_reason text,
            created_at text default current_timestamp,
            unique(event_id, relation_type, target_person_id, target_name)
        )""",
        """create table if not exists identity_change_log(
            id integer primary key,
            person_id integer references people(id),
            identity_id integer references identities(id),
            field text not null,
            old_value text,
            new_value text,
            evidence text,
            status text not null default 'recorded',
            observed_at text default current_timestamp
        )""",
    ):
        db.execute(ddl)

    # Backfill basic fields on existing people / identities / contact_profiles without overwriting manual edits.
    db.execute("update people set display_name=name where display_name is null")
    db.execute("update people set first_seen=coalesce(first_seen,created_at,current_timestamp), last_seen=coalesce(last_seen,updated_at,current_timestamp) where first_seen is null or last_seen is null")
    db.execute("update identities set display_name=label where display_name is null and label not in ('','身份未确认','__self__')")
    db.execute("update identities set first_seen=coalesce(first_seen,last_seen,current_timestamp) where first_seen is null")

    for pid, name, kind, src in db.execute("select id,name,kind,coalesce(source,'') from people").fetchall():
        default_rel = '本人' if kind == 'self' else ('机器人' if kind == 'bot' else '未确认联系人')
        default_status = 'self' if kind == 'self' else ('bot' if kind == 'bot' else ('system_linked' if src == 'name_and_avatar' else 'confirmed' if src == 'manual' else 'unverified'))
        default_conf = 1.0 if kind in ('self', 'bot') else (0.85 if src == 'name_and_avatar' else 0.6)
        db.execute(
            "update people set identity_status=case when identity_status='unverified' then ? else identity_status end, confidence=case when confidence=0 then ? else confidence end where id=?",
            (default_status, default_conf, pid),
        )
        db.execute(
            "insert or ignore into contact_profiles(person_id,relation_type,relation_source) values(?,?,?)",
            (pid, default_rel, 'collected' if kind in ('self', 'bot') else 'inferred'),
        )
    # Sync existing identities -> identity_links & conversation_members
    for iid, room, pid, stype, ahash, conf, s_uid in db.execute(
        "select id,room,person,sender_type,avatar_hash,confidence,stable_user_id from identities"
    ).fetchall():
        if pid is not None:
            level = 'A_stable_id' if s_uid else ('B_name_avatar' if ahash else 'legacy')
            ev = 'stable_user_id' if s_uid else ('name_and_avatar:' + ahash if ahash else 'existing_person_mapping')
            db.execute(
                "insert or ignore into identity_links(identity_id,person_id,level,link_source,confidence,evidence) values(?,?,?,?,?,?)",
                (iid, pid, level, 'collected' if stype in ('self', 'bot') else 'system', conf or 0.6, ev),
            )
        role = 'self' if stype == 'self' else ('bot' if stype == 'bot' else 'member')
        db.execute(
            """insert into conversation_members(room,identity_id,person_id,role) values(?,?,?,?)
               on conflict(room,identity_id) do update set person_id=excluded.person_id, role=excluded.role, last_seen=current_timestamp""",
            (room, iid, pid, role),
        )
    if db.execute("select 1 from sqlite_master where type='table' and name='sync_state'").fetchone():
        db.execute(
            "insert or replace into sync_state(key,value,updated_at) values('contacts_schema_v',?,current_timestamp)",
            (SCHEMA_VERSION,),
        )


def is_excluded(db, type_a, id_a, type_b, id_b):
    if id_a is None or id_b is None:
        return False
    (ta, ia), (tb, ib) = _pair_key(type_a, id_a, type_b, id_b)
    return bool(
        db.execute(
            "select 1 from identity_exclusions where entity_a_type=? and entity_a_id=? and entity_b_type=? and entity_b_id=? limit 1",
            (ta, ia, tb, ib),
        ).fetchone()
    )


def add_exclusion(db, type_a, id_a, type_b, id_b, reason, created_by='user'):
    """Insert symmetric exclusion pair. Returns True ONLY if a new row was inserted (False if already existed)."""
    (ta, ia), (tb, ib) = _pair_key(type_a, id_a, type_b, id_b)
    cur = db.execute(
        "insert or ignore into identity_exclusions(entity_a_type,entity_a_id,entity_b_type,entity_b_id,reason,created_by) values(?,?,?,?,?,?)",
        (ta, ia, tb, ib, reason, created_by),
    )
    return cur.rowcount > 0


def _delete_exclusions(db, pairs):
    """Delete ONLY the exact exclusion tuples created by a specific operation."""
    for item in (pairs or []):
        if not isinstance(item, (list, tuple)) or len(item) != 4:
            continue
        (ta, ia), (tb, ib) = _pair_key(item[0], item[1], item[2], item[3])
        db.execute(
            "delete from identity_exclusions where entity_a_type=? and entity_a_id=? and entity_b_type=? and entity_b_id=?",
            (ta, ia, tb, ib),
        )


def _person_effective_org(db, person_id):
    r = db.execute(
        """select case when cp.organization_source='manual' then coalesce(cp.organization,'')
                       else coalesce(nullif(cp.organization,''), p.organization, '') end
           from people p left join contact_profiles cp on cp.person_id=p.id where p.id=?""",
        (person_id,),
    ).fetchone()
    return str(r[0] or '').strip() if r else ''


def _person_stable_uids(db, person_id):
    uids = set()
    p = db.execute("select stable_user_id from people where id=?", (person_id,)).fetchone()
    if p and str(p[0] or '').strip():
        uids.add(str(p[0]).strip())
    for (u,) in db.execute("select distinct stable_user_id from identities where person=? and stable_user_id is not null and stable_user_id<>''", (person_id,)).fetchall():
        if str(u or '').strip():
            uids.add(str(u).strip())
    return uids


def assert_people_compatible(db, src_pid, dst_pid, actor='user'):
    """Unified compatibility guard for merging two people: checks platform, account, self/bot, stable_user_id, and explicit full-org conflict."""
    src_id, dst_id = int(src_pid), int(dst_pid)
    if src_id == dst_id:
        raise ValueError('不能将联系人合并到自身')
    src = db.execute("select id,name,kind,platform,account_id,stable_user_id,identity_status,avatar_hash,organization from people where id=?", (src_id,)).fetchone()
    dst = db.execute("select id,name,kind,platform,account_id,stable_user_id,identity_status,avatar_hash,organization from people where id=?", (dst_id,)).fetchone()
    if not src or not dst:
        raise ValueError('待合并的联系人不存在')
    if src[6] == 'merged' or dst[6] == 'merged':
        raise ValueError('已合并归档的联系人不能重复合并')
    if src[3] != dst[3] or src[4] != dst[4]:
        raise ValueError('不同平台或不同账号范围的联系人禁止合并')
    if src[2] == 'self' or dst[2] == 'self':
        raise ValueError('本人档案禁止与其他联系人合并')
    if src[2] != dst[2]:
        raise ValueError('真人与机器人禁止合并')
    if actor == 'auto' and is_excluded(db, 'person', src_id, 'person', dst_id):
        raise ValueError('用户已排除该组联系人，禁止自动合并')
    src_uids = _person_stable_uids(db, src_id)
    dst_uids = _person_stable_uids(db, dst_id)
    if src_uids and dst_uids and src_uids != dst_uids:
        raise ValueError(f'双方可靠稳定用户ID冲突（{sorted(src_uids)} vs {sorted(dst_uids)}），禁止合并')
    src_comp = _full_company(_person_effective_org(db, src_id))
    dst_comp = _full_company(_person_effective_org(db, dst_id))
    if src_comp and dst_comp and src_comp != dst_comp:
        raise ValueError(f'双方可靠组织全称明确冲突（{src_comp} vs {dst_comp}），禁止合并')
    return src, dst


def assert_identity_compatible(db, identity_id, target_person_id, actor='user'):
    """Unified compatibility guard for assigning/moving a source identity into target_person_id."""
    iid, dst_id = int(identity_id), int(target_person_id)
    id_row = db.execute(
        "select id, room, label, organization, person, sender_type, platform, account_id, stable_user_id from identities where id=?",
        (iid,),
    ).fetchone()
    if not id_row:
        raise ValueError(f'来源身份不存在: {iid}')
    dst = db.execute("select id, name, kind, platform, account_id, stable_user_id, identity_status, organization from people where id=?", (dst_id,)).fetchone()
    if not dst or dst[6] == 'merged':
        raise ValueError('目标联系人不存在或已归档')
    _, room, label, id_org, old_pid, stype, plat, acct, id_uid = id_row
    if stype == 'self' or dst[2] == 'self':
        raise ValueError('本人身份与普通联系人禁止互相移动')
    if dst[3] != plat or dst[4] != acct:
        raise ValueError('不能跨平台或跨账号移入联系人')
    if (dst[2] == 'bot') != (stype == 'bot'):
        raise ValueError('不能将身份移入不同类型（真人/机器人）联系人')
    if actor == 'auto' and is_excluded(db, 'identity', iid, 'person', dst_id):
        raise ValueError('用户已排除该身份与目标联系人，禁止自动归集')
    clean_id_uid = str(id_uid or '').strip()
    dst_uids = _person_stable_uids(db, dst_id)
    if clean_id_uid and dst_uids and clean_id_uid not in dst_uids:
        raise ValueError(f'来源身份与目标联系人可靠稳定用户ID冲突（{clean_id_uid} vs {sorted(dst_uids)}），禁止普通身份移动；如需纠正采集错误请使用专用证据纠错流程')
    # Check explicit full-company organization conflict
    id_comp = _full_company(id_org)
    dst_comp = _full_company(_person_effective_org(db, dst_id))
    if id_comp and dst_comp and id_comp != dst_comp:
        raise ValueError(f'来源身份与目标联系人可靠组织全称冲突（{id_comp} vs {dst_comp}），禁止移动')
    return id_row, dst


def correct_identity_stable_uid(db, identity_id, new_stable_uid, reason='evidence_correction'):
    """Dedicated audited flow for correcting an erroneously captured stable_user_id (never performed by normal move/merge)."""
    install(db)
    iid = int(identity_id)
    row = db.execute("select id, person, stable_user_id from identities where id=?", (iid,)).fetchone()
    if not row:
        raise ValueError(f'来源身份不存在: {iid}')
    old_uid = str(row[2] or '').strip()
    clean_new = str(new_stable_uid or '').strip() or None
    if not str(reason or '').strip():
        raise ValueError('稳定用户ID纠错必须填写明确依据')
    with db:
        db.execute("update identities set stable_user_id=?, last_seen=current_timestamp where id=?", (clean_new, iid))
        db.execute(
            "insert into identity_change_log(person_id,identity_id,field,old_value,new_value,evidence,status) values(?,?,'stable_user_id',?,?,?,'corrected')",
            (row[1], iid, old_uid, clean_new or '', str(reason).strip()),
        )
        _bump_history(db, 'uid_fix')
    return {'identity_id': iid, 'old_stable_user_id': old_uid, 'new_stable_user_id': clean_new or '', 'reason': reason}


def _record_former_name(db, person_id, name):
    name = str(name or '').strip()
    if not name or name in ('身份未确认', '__self__'):
        return
    row = db.execute("select former_names from contact_profiles where person_id=?", (person_id,)).fetchone()
    try:
        arr = json.loads(row[0]) if row and row[0] else []
    except (ValueError, TypeError):
        arr = []
    if name not in arr:
        arr.append(name)
        db.execute(
            "update contact_profiles set former_names=?, updated_at=current_timestamp where person_id=?",
            (json.dumps(arr, ensure_ascii=False), person_id),
        )


def set_my_organization(db, org_name):
    """Set the user's own organization full name for automatic colleague vs external classification."""
    install(db)
    val = str(org_name or '').strip()
    with db:
        db.execute("insert or replace into sync_state(key,value,updated_at) values('my_organization',?,current_timestamp)", (val,))
        refresh_contact_aggregates(db)
        _bump_history(db, 'myorg')
    return val


def get_my_organization(db):
    r = db.execute("select value from sync_state where key='my_organization'").fetchone()
    return str(r[0] or '').strip() if r else ''


def _auto_classify_relation(db, person_id):
    """Apply Section 3.1.3 auto-classification rules without EVER overwriting manual user relation_type."""
    prow = db.execute("select kind, organization from people where id=?", (person_id,)).fetchone()
    if not prow:
        return
    kind, p_org = prow
    prof = db.execute(
        "select organization, organization_source, relation_type, relation_source from contact_profiles where person_id=?",
        (person_id,),
    ).fetchone()
    if not prof:
        return
    prof_org, org_src, cur_rel, rel_src = prof
    if rel_src == 'manual':
        return
    if kind == 'self':
        new_rel, new_src = '本人', 'collected'
    elif kind == 'bot':
        new_rel, new_src = '机器人', 'collected'
    else:
        eff_org = prof_org if (org_src == 'manual' and prof_org) else (p_org or prof_org or '')
        my_comp = _full_company(get_my_organization(db))
        his_comp = _full_company(eff_org)
        if my_comp and his_comp:
            if my_comp == his_comp:
                new_rel, new_src = '同事', 'inferred'
            else:
                new_rel, new_src = '外部联系人', 'inferred'
        else:
            new_rel, new_src = cur_rel if cur_rel in ('同事', '外部联系人', '未确认联系人') else '未确认联系人', 'inferred'
            if not my_comp or not his_comp:
                # Company info insufficient -> never force colleague
                if cur_rel == '同事' and rel_src != 'manual':
                    new_rel = '未确认联系人'
    if new_rel != cur_rel or new_src != rel_src:
        db.execute(
            "update contact_profiles set relation_type=?, relation_source=?, updated_at=current_timestamp where person_id=?",
            (new_rel, new_src, person_id),
        )


def resolve_or_create_person(
    db,
    room_id,
    label,
    sender_type='human',
    avatar_hash=None,
    organization=None,
    stable_user_id=None,
    platform=DEFAULT_PLATFORM,
    account_id=DEFAULT_ACCOUNT,
    identity_id=None,
):
    """Graded A/B/C/D cross-session identity resolution.

    Returns (person_id, level, evidence_str, confidence).
    NEVER merges across different platform/account_id, never merges self/bot/human, never merges on default avatar,
    never merges excluded pairs, and logs Level C candidates without auto-merging.
    """
    install(db, platform=platform, account_id=account_id)
    account_id = _contacts_acct(db, account_id)
    base = normalize_name(label)
    if sender_type == 'self':
        row = db.execute(
            "select id from people where kind='self' and platform=? and account_id=? order by id limit 1",
            (platform, account_id),
        ).fetchone()
        if not row:
            pid = db.execute(
                "insert into people(name,display_name,stable_id,kind,source,platform,account_id,identity_status,confidence) values('我','我',?,'self','runtime',?,?,'self',1.0)",
                (f'self:{platform}:{account_id}' if (platform != DEFAULT_PLATFORM or account_id) else 'self', platform, account_id),
            ).lastrowid
            db.execute("insert or ignore into contact_profiles(person_id,relation_type,relation_source) values(?,'本人','collected')", (pid,))
            return pid, 'A_stable_id', 'self_account', 1.0
        return row[0], 'A_stable_id', 'self_account', 1.0

    if sender_type == 'bot':
        sid = f'bot:{platform}:{account_id}:{base}' if (platform != DEFAULT_PLATFORM or account_id) else f'bot:{base}'
        row = db.execute(
            "select id from people where kind='bot' and platform=? and account_id=? and (stable_id=? or name=?) order by id limit 1",
            (platform, account_id, sid, base),
        ).fetchone()
        if row:
            return row[0], 'A_stable_id', 'bot_identity', 0.95
        pid = db.execute(
            "insert into people(name,display_name,stable_id,kind,source,platform,account_id,identity_status,confidence) values(?,?,?,'bot','identity_label',?,?,'bot',0.95)",
            (base, base, sid, platform, account_id),
        ).lastrowid
        db.execute("insert or ignore into contact_profiles(person_id,relation_type,relation_source) values(?,'机器人','collected')", (pid,))
        return pid, 'A_stable_id', 'bot_identity', 0.95

    clean_av, av_is_def = normalize_avatar_fingerprint(avatar_hash)
    if av_is_def:
        clean_av = None
    clean_uid = str(stable_user_id or '').strip() or None
    clean_org = str(organization or '').strip() or None
    comp = _full_company(clean_org)

    # Helper to check exclusion against an existing person
    def _blocked_with(pid):
        if identity_id is not None and is_excluded(db, 'identity', identity_id, 'person', pid):
            return True
        if identity_id is not None:
            for (other_iid,) in db.execute("select id from identities where person=?", (pid,)).fetchall():
                if is_excluded(db, 'identity', identity_id, 'identity', other_iid):
                    return True
        return False

    # === Level A: Same platform + account_id + stable_user_id ===
    if clean_uid:
        hit = db.execute(
            """select id, display_name, avatar_hash, organization, kind from people
               where platform=? and account_id=? and stable_user_id=? and kind='human' and identity_status!='merged' limit 1""",
            (platform, account_id, clean_uid),
        ).fetchone()
        if hit and not _blocked_with(hit[0]):
            pid, old_name, old_av, old_org, _ = hit
            # Record nickname/avatar/org evolution WITHOUT breaking the person record
            if base and old_name and base != old_name:
                _record_former_name(db, pid, old_name)
                db.execute("update people set name=?, display_name=?, updated_at=current_timestamp where id=?", (base, base, pid))
                db.execute(
                    "insert into identity_change_log(person_id,identity_id,field,old_value,new_value,evidence) values(?,?,'display_name',?,?,'stable_user_id_kept')",
                    (pid, identity_id, old_name, base),
                )
            if clean_av and old_av and clean_av != old_av:
                db.execute("update people set avatar_hash=?, updated_at=current_timestamp where id=?", (clean_av, pid))
                db.execute(
                    "insert into identity_change_log(person_id,identity_id,field,old_value,new_value,evidence) values(?,?,'avatar_hash',?,?,'stable_user_id_kept')",
                    (pid, identity_id, old_av, clean_av),
                )
            elif clean_av and not old_av:
                db.execute("update people set avatar_hash=?, updated_at=current_timestamp where id=?", (clean_av, pid))
            if clean_org and clean_org != (old_org or ''):
                db.execute("update people set organization=?, updated_at=current_timestamp where id=?", (clean_org, pid))
                db.execute(
                    "insert into identity_change_log(person_id,identity_id,field,old_value,new_value,evidence) values(?,?,'organization',?,?,'stable_user_id_kept')",
                    (pid, identity_id, old_org or '', clean_org),
                )
            db.execute("update people set identity_status='confirmed', confidence=max(confidence,0.98), last_seen=current_timestamp where id=?", (pid,))
            return pid, 'A_stable_id', f'stable_user_id:{clean_uid}', 0.98

    # === Level B: Normalized name + non-default avatar_hash (same platform/account, no UID/org conflict, not excluded) ===
    if clean_av and base:
        candidates = db.execute(
            """select id, stable_user_id, organization, name from people
               where platform=? and account_id=? and kind='human' and identity_status!='merged'
                 and (avatar_hash=? or exists(select 1 from identities i where i.person=people.id and i.avatar_hash=? and coalesce(i.avatar_is_default,0)=0))""",
            (platform, account_id, clean_av, clean_av),
        ).fetchall()
        for pid, p_uid, p_org, p_name in candidates:
            if normalize_name(p_name) != base:
                continue
            # Level D guard: stable_user_id conflict
            if clean_uid and p_uid and clean_uid != p_uid:
                continue
            # Level D guard: explicit organization full-name conflict
            p_comp = _full_company(p_org)
            if comp and p_comp and comp != p_comp:
                continue
            if _blocked_with(pid):
                continue
            if clean_org and not p_org:
                db.execute("update people set organization=?, updated_at=current_timestamp where id=?", (clean_org, pid))
            db.execute(
                "update people set avatar_hash=coalesce(avatar_hash,?), identity_status=case when identity_status='unverified' then 'system_linked' else identity_status end, confidence=max(confidence,0.88), last_seen=current_timestamp where id=?",
                (clean_av, pid),
            )
            return pid, 'B_name_avatar', f'name_and_avatar:{base}:{clean_av}', 0.88

    # === Create new person scoped to (platform, account_id) ===
    scope_prefix = '' if (platform == DEFAULT_PLATFORM and not account_id) else f'{platform}:{account_id}:'
    if clean_uid:
        sid = f'{scope_prefix}uid:{clean_uid}'
        src = 'stable_user_id'
        istatus = 'confirmed'
        conf = 0.98
        lvl = 'A_stable_id'
        ev = f'stable_user_id:{clean_uid}'
    elif clean_av:
        sid = f'{scope_prefix}person:{base}:{clean_av}'
        src = 'name_and_avatar'
        istatus = 'system_linked'
        conf = 0.85
        lvl = 'B_name_avatar'
        ev = f'name_and_avatar:{base}:{clean_av}'
    else:
        sid = f'{scope_prefix}room:{room_id}:{base}'
        src = 'identity_label'
        istatus = 'unverified'
        conf = 0.55
        lvl = 'legacy'
        ev = f'room_local_label:{room_id}:{base}'

    # Avoid UNIQUE collision on people.stable_id if same room had split/different UID
    existing = db.execute("select id, platform, account_id, stable_user_id, organization, avatar_hash from people where stable_id=?", (sid,)).fetchone()
    if existing and existing[1] == platform and existing[2] == account_id:
        e_pid, _, _, e_uid, e_org, e_av = existing
        e_status = db.execute("select identity_status from people where id=?", (e_pid,)).fetchone()[0]
        uid_conflict = bool(clean_uid and e_uid and clean_uid != e_uid)
        org_conflict = bool(comp and _full_company(e_org) and comp != _full_company(e_org))
        av_conflict = bool(clean_av and e_av and clean_av != e_av and not clean_uid)
        if e_status != 'merged' and not uid_conflict and not org_conflict and not av_conflict and not _blocked_with(e_pid):
            return e_pid, lvl, ev, conf
        sid = f'{sid}:{hashlib.sha256(os.urandom(6)).hexdigest()[:8]}'

    pid = db.execute(
        """insert into people(name,display_name,stable_id,kind,source,platform,account_id,stable_user_id,
           identity_status,confidence,avatar_hash,organization,first_seen,last_seen)
           values(?,?,?,'human',?,?,?,?,?,?,?,?,current_timestamp,current_timestamp)""",
        (base, base, sid, src, platform, account_id, clean_uid, istatus, conf, clean_av, clean_org),
    ).lastrowid
    db.execute(
        "insert or ignore into contact_profiles(person_id,organization,organization_source,relation_type,relation_source,avatar_hash) values(?,?,?,?,?,?)",
        (pid, clean_org, 'collected' if clean_org else 'none', '未确认联系人', 'inferred', clean_av),
    )
    _auto_classify_relation(db, pid)

    # === Level C: Detect suspected duplicates (same name / same avatar / same org) without auto-merging ===
    detect_candidates(db, focus_person_id=pid)
    return pid, lvl, ev, conf


def detect_candidates(db, focus_person_id=None):
    """Detect Level C suspected duplicate people within the same (platform, account_id), respecting exclusions & Level D guards."""
    install(db)
    people = db.execute(
        """select p.id, p.name, p.platform, p.account_id, p.stable_user_id, p.avatar_hash,
                  coalesce(cp.organization, p.organization, ''), p.kind, p.identity_status
           from people p left join contact_profiles cp on cp.person_id=p.id
           where p.kind='human' and p.identity_status!='merged'"""
    ).fetchall()
    # Map each person's known non-default avatars
    av_map = {}
    for pid, _, _, _, _, pah, _, _, _ in people:
        s = set()
        if pah and not is_default_avatar(pah):
            s.add(pah)
        for (iah,) in db.execute("select distinct avatar_hash from identities where person=? and avatar_hash is not null and coalesce(avatar_is_default,0)=0", (pid,)).fetchall():
            if iah and not is_default_avatar(iah):
                s.add(iah)
        av_map[pid] = s

    created = 0
    for i in range(len(people)):
        a = people[i]
        for j in range(i + 1, len(people)):
            b = people[j]
            if focus_person_id is not None and a[0] != focus_person_id and b[0] != focus_person_id:
                continue
            # Level D: different platform/account
            if a[2] != b[2] or a[3] != b[3]:
                continue
            # Level D: excluded by user
            if is_excluded(db, 'person', a[0], 'person', b[0]):
                continue
            # Level D: different non-empty stable_user_id
            if a[4] and b[4] and a[4] != b[4]:
                continue
            name_same = normalize_name(a[1]) == normalize_name(b[1])
            shared_avs = av_map[a[0]] & av_map[b[0]]
            comp_a, comp_b = _full_company(a[6]), _full_company(b[6])
            org_same = bool(comp_a and comp_b and comp_a == comp_b)
            org_conflict = bool(comp_a and comp_b and comp_a != comp_b)
            diff_avs = bool(av_map[a[0]] and av_map[b[0]] and not shared_avs)

            ev_code = None
            conf = 0.0
            if name_same and org_same and not shared_avs:
                ev_code, conf = 'same_name_same_org_no_avatar', 0.72
            elif name_same and diff_avs:
                ev_code, conf = 'same_name_avatar_changed', 0.50 if not org_conflict else 0.30
            elif shared_avs and not name_same:
                ev_code, conf = 'same_avatar_nickname_diff', 0.78 if not org_conflict else 0.45
            elif name_same:
                ev_code, conf = 'same_label', 0.45 if not org_conflict else 0.25

            if ev_code:
                pa, pb = (a[0], b[0]) if a[0] < b[0] else (b[0], a[0])
                # Skip if already rejected
                rej = db.execute(
                    "select 1 from identity_candidates where person_a=? and person_b=? and status='rejected' limit 1",
                    (pa, pb),
                ).fetchone()
                if rej:
                    continue
                cur = db.execute(
                    "insert or ignore into identity_candidates(person_a,person_b,evidence,confidence,status) values(?,?,?,?,'candidate')",
                    (pa, pb, ev_code, conf),
                )
                if cur.rowcount:
                    created += 1
    return created


def add_manual_message_relation(db, event_id, room, relation_type, target_person_id,
                                target_identity_id=None, target_name='', evidence='user_manual_confirm', confidence=1.0):
    """Persist a user-confirmed manual message relation that auto-recomputation must NEVER clear."""
    install(db)
    with db:
        existing = db.execute(
            """select id from message_relations
               where event_id=? and relation_type=? and coalesce(target_person_id,-1)=coalesce(?,-1) and coalesce(target_name,'')=?""",
            (int(event_id), str(relation_type), target_person_id, str(target_name or '')),
        ).fetchone()
        if existing:
            db.execute(
                """update message_relations set target_identity_id=?, evidence=?, confidence=?, source='manual', active=1,
                   invalidated_at=NULL, invalidated_reason=NULL where id=?""",
                (target_identity_id, str(evidence), float(confidence), existing[0]),
            )
            rid = existing[0]
        else:
            rid = db.execute(
                """insert into message_relations(event_id,room,relation_type,target_person_id,target_identity_id,
                   target_name,evidence,confidence,source,active)
                   values(?,?,?,?,?,?,?,?,'manual',1)""",
                (int(event_id), int(room), str(relation_type), target_person_id, target_identity_id,
                 str(target_name or ''), str(evidence), float(confidence)),
            ).lastrowid
    return rid


def _extract_quote_parts(text):
    """Extract (quoted_name, quoted_snippet) from an explicit quote header, or (None, '')."""
    s = str(text or '').strip()
    qm = QUOTE_RE.match(s)
    if not qm:
        return None, ''
    qname = qm.group(1).strip()
    rest = s[qm.end():]
    # Trim at closing quote bracket or first newline
    for sep in ('」', '』', '\n'):
        if sep in rest:
            rest = rest.split(sep, 1)[0]
    return qname, rest.strip()


def _resolve_group_target(members_by_name, raw_name, quoted_snippet='', prior_msgs=None, allow_prefix=False):
    """P1-03: Disambiguate group quote/mention target safely when multiple members share the same name.

    Returns tuple: (target_identity_id, target_person_id, target_name, target_event_id, evidence, confidence) or None.
    When multiple distinct members share the same normalized name and cannot be uniquely disambiguated,
    returns (None, None, raw_name, None, 'ambiguous_same_name_members', 0.30) instead of force-linking!
    """
    nt = normalize_name(raw_name)
    if not nt:
        return None
    cands = list(members_by_name.get(nt, []))
    if not cands and allow_prefix:
        pref_keys = [k for k in members_by_name if len(k) >= 2 and nt.startswith(k)]
        if len(pref_keys) == 1:
            cands = list(members_by_name[pref_keys[0]])
    if not cands:
        return None

    # Deduplicate logical entities: same non-null person_id counts as 1 logical person;
    # distinct person_ids or distinct unassigned identities count as distinct members!
    by_entity = {}
    for item in cands:
        iid, pid, lbl, suid, avh, mstate = item
        ekey = ('p', pid) if pid is not None else ('i', iid)
        by_entity.setdefault(ekey, []).append(item)

    if len(by_entity) == 1:
        iid, pid, lbl, suid, avh, mstate = next(iter(by_entity.values()))[0]
        if pid is None or mstate == 'manual_unassigned':
            return (iid, None, lbl, None, 'unassigned_member_target', 0.40)
        return (iid, pid, lbl, None, None, None)

    # Multiple distinct members share the exact same name in this group!
    # Try structural disambiguation via quoted body matching prior messages in the room.
    qsnip = re.sub(r'\s+', '', str(quoted_snippet or ''))
    if qsnip and len(qsnip) >= 2 and prior_msgs:
        cand_iids = {item[0] for item in cands}
        matched_entities = {}
        for peid, piid, ppid, plbl, pbody in reversed(prior_msgs):
            if piid not in cand_iids:
                continue
            pnorm = re.sub(r'\s+', '', str(pbody or ''))
            if pnorm and (qsnip in pnorm or pnorm in qsnip):
                ekey = ('p', ppid) if ppid is not None else ('i', piid)
                matched_entities.setdefault(ekey, (peid, piid, ppid, plbl))
        if len(matched_entities) == 1:
            peid, piid, ppid, plbl = next(iter(matched_entities.values()))
            return (piid, ppid, plbl, peid, 'explicit_quote_body_disambiguated', 0.88)

    # Cannot uniquely disambiguate same-name members -> keep unconfirmed, NEVER force-link!
    return (None, None, str(raw_name).strip(), None, 'ambiguous_same_name_members', 0.30)


def rebuild_message_relations(db, room_id=None):
    """Build & reconcile Section 7 message_relations transactionally (P0-03 & P1-03).

    - Confirmed direct chat: self messages -> direct_peer_reply ONLY to currently active confirmed peer.
    - Group chat: explicit quote -> quote; explicit @member -> mention (with same-name disambiguation!);
      ordinary self message -> NO forced contact link!
    - Invalidates stale auto-generated relations (active=0, audited) whenever identities change
      (unassign, split, move_to_person, merge, undo), while strictly protecting source='manual' relations!
    """
    install(db)
    rooms = (
        db.execute("select id, kind, coalesce(kind_confidence,'none') from conversations where id=?", (room_id,)).fetchall()
        if room_id is not None
        else db.execute("select id, kind, coalesce(kind_confidence,'none') from conversations").fetchall()
    )
    changed = 0
    for rid, kind, kconf in rooms:
        # desired: key=(event_id, relation_type, target_person_id, target_identity_id, target_name) -> (target_event_id, evidence, confidence)
        desired = {}

        if kind == 'direct' and kconf != 'suspected':
            peers = db.execute(
                """select distinct i.id, i.person, i.label
                   from context_events e
                   join identities i on i.id=e.author
                   left join people p on p.id=i.person
                   where e.room=? and e.direction='other'
                     and i.person is not null and i.sender_type='human'
                     and coalesce(i.manual_state,'normal')!='manual_unassigned'
                     and coalesce(p.identity_status,'unverified')!='merged'""",
                (rid,),
            ).fetchall()
            # Ensure all active peer identities belong to exactly 1 person
            distinct_pids = {r[1] for r in peers}
            if len(distinct_pids) == 1 and peers:
                peer_iid, peer_pid, peer_label = peers[0]
                for (eid,) in db.execute("select id from context_events where room=? and direction='self'", (rid,)).fetchall():
                    desired[(eid, 'direct_peer_reply', peer_pid, peer_iid, peer_label or '')] = (
                        None, 'confirmed_direct_chat', 0.95
                    )
        elif kind == 'group':
            # P1-03: Index ALL members sharing a normalized name (never overwrite with single dict entry!)
            members_by_name = {}
            for iid, pid, lbl, suid, avh, mstate in db.execute(
                """select i.id,
                          case when coalesce(i.manual_state,'normal')='manual_unassigned' then NULL else i.person end,
                          i.label, coalesce(i.stable_user_id,''), coalesce(i.avatar_hash,''),
                          coalesce(i.manual_state,'normal')
                   from identities i
                   where i.room=? and i.label not in ('','身份未确认','__self__')""",
                (rid,),
            ).fetchall():
                n = normalize_name(lbl)
                if n:
                    members_by_name.setdefault(n, []).append((iid, pid, lbl, suid, avh, mstate))

            evs = db.execute(
                """select e.id, e.direction, e.body, e.position, e.author,
                          case when coalesce(i.manual_state,'normal')='manual_unassigned' then NULL else i.person end,
                          coalesce(i.label,'')
                   from context_events e
                   left join identities i on i.id=e.author
                   where e.room=?
                   order by (e.position is null), e.position, e.id""",
                (rid,),
            ).fetchall()
            prior_msgs = []
            for eid, direction, body, pos, author_iid, author_pid, author_lbl in evs:
                text = str(body or '')
                # 1) Explicit quote
                qname, qsnip = _extract_quote_parts(text)
                if qname:
                    res = _resolve_group_target(members_by_name, qname, quoted_snippet=qsnip, prior_msgs=prior_msgs, allow_prefix=False)
                    if res:
                        t_iid, t_pid, t_lbl, t_eid, ev_ov, cf_ov = res
                        desired[(eid, 'quote', t_pid, t_iid, t_lbl or '')] = (
                            t_eid, ev_ov or 'explicit_quote_header', cf_ov if cf_ov is not None else 0.90
                        )
                # 2) Explicit @mention (distinct from reply; never inferred from adjacent message!)
                for m in MENTION_RE.finditer(text):
                    raw_target = m.group(1).strip()
                    res = _resolve_group_target(members_by_name, raw_target, quoted_snippet='', prior_msgs=prior_msgs, allow_prefix=True)
                    if res:
                        t_iid, t_pid, t_lbl, t_eid, ev_ov, cf_ov = res
                        desired[(eid, 'mention', t_pid, t_iid, t_lbl or '')] = (
                            t_eid, ev_ov or 'explicit_at_mention', cf_ov if cf_ov is not None else 0.85
                        )
                prior_msgs.append((eid, author_iid, author_pid, author_lbl, text))

        # Reconcile existing source='auto' rows ONLY (strictly preserving source='manual' rows!)
        existing_auto = db.execute(
            """select id, event_id, relation_type, target_person_id, target_identity_id,
                      coalesce(target_name,''), coalesce(active,1), target_event_id, evidence, confidence
               from message_relations where room=? and coalesce(source,'auto')='auto'""",
            (rid,),
        ).fetchall()
        matched_keys = set()
        for row_id, eid, rtype, tpid, tiid, tname, is_act, teid, ev_str, conf in existing_auto:
            k = (eid, rtype, tpid, tiid, tname)
            if k in desired and k not in matched_keys:
                matched_keys.add(k)
                new_teid, new_ev, new_conf = desired[k]
                if not is_act or teid != new_teid or ev_str != new_ev or abs(float(conf or 0) - float(new_conf)) > 1e-6:
                    db.execute(
                        """update message_relations set active=1, invalidated_at=NULL, invalidated_reason=NULL,
                           target_event_id=?, evidence=?, confidence=? where id=?""",
                        (new_teid, new_ev, float(new_conf), row_id),
                    )
                    changed += 1
            else:
                if is_act:
                    db.execute(
                        """update message_relations set active=0, invalidated_at=current_timestamp,
                           invalidated_reason='recomputed_identity_changed' where id=?""",
                        (row_id,),
                    )
                    changed += 1

        for k, (new_teid, new_ev, new_conf) in desired.items():
            if k in matched_keys:
                continue
            eid, rtype, tpid, tiid, tname = k
            # Check if an existing auto row occupies the UNIQUE(event_id, relation_type, target_person_id, target_name) slot
            if tpid is not None:
                slot = db.execute(
                    """select id, coalesce(source,'auto') from message_relations
                       where event_id=? and relation_type=? and target_person_id=? and coalesce(target_name,'')=?""",
                    (eid, rtype, tpid, tname),
                ).fetchone()
            else:
                slot = db.execute(
                    """select id, coalesce(source,'auto') from message_relations
                       where event_id=? and relation_type=? and target_person_id is null
                         and coalesce(target_identity_id,-1)=coalesce(?,-1) and coalesce(target_name,'')=?""",
                    (eid, rtype, tiid, tname),
                ).fetchone()
            if slot:
                if slot[1] == 'auto':
                    db.execute(
                        """update message_relations set target_identity_id=?, target_event_id=?, evidence=?, confidence=?,
                           active=1, invalidated_at=NULL, invalidated_reason=NULL where id=?""",
                        (tiid, new_teid, new_ev, float(new_conf), slot[0]),
                    )
                    changed += 1
            else:
                cur = db.execute(
                    """insert or ignore into message_relations(event_id,room,relation_type,target_event_id,
                       target_person_id,target_identity_id,target_name,evidence,confidence,source,active)
                       values(?,?,?,?,?,?,?,?,?,'auto',1)""",
                    (eid, rid, rtype, new_teid, tpid, tiid, tname, new_ev, float(new_conf)),
                )
                changed += cur.rowcount
    return changed


def refresh_contact_aggregates(db, person_ids=None, room_ids=None):
    """Refresh first/last message times, collected org/avatar sync, conversation_members, and auto-classification.

    When person_ids / room_ids are provided, performs fast scoped refresh instead of scanning the entire DB!
    """
    install(db)
    target_rooms = [int(r) for r in room_ids if r is not None] if room_ids is not None else None
    target_people = [int(p) for p in person_ids if p is not None] if person_ids is not None else None

    # Sync room_meta organization for confirmed direct rooms into peer people (never overwriting manual org!)
    if target_rooms is not None:
        direct_rooms = [
            r[0] for r in db.execute(
                f"select id from conversations where id in ({','.join('?'*len(target_rooms))}) and kind='direct' and coalesce(kind_confidence,'none')='confirmed'",
                target_rooms,
            ).fetchall()
        ] if target_rooms else []
    else:
        direct_rooms = [r[0] for r in db.execute("select id from conversations where kind='direct' and coalesce(kind_confidence,'none')='confirmed'").fetchall()]

    for rid in direct_rooms:
        rm = db.execute("select value from sync_state where key=?", (f'room_meta:{rid}',)).fetchone()
        if not rm:
            continue
        try:
            org = str(json.loads(rm[0]).get('organization') or '').strip()
        except (ValueError, TypeError):
            org = ''
        if not org:
            continue
        peers = db.execute(
            "select distinct i.person from context_events e join identities i on i.id=e.author where e.room=? and e.direction='other' and i.person is not null and i.sender_type='human'",
            (rid,),
        ).fetchall()
        if len(peers) == 1:
            pid = peers[0][0]
            db.execute("update people set organization=coalesce(nullif(organization,''),?), updated_at=current_timestamp where id=?", (org, pid))
            db.execute(
                """update contact_profiles set organization=?, organization_source='collected', updated_at=current_timestamp
                   where person_id=? and organization_source!='manual' and coalesce(organization,'')=''""",
                (org, pid),
            )

    if target_people is not None:
        pids = [
            r[0] for r in db.execute(
                f"select id from people where id in ({','.join('?'*len(target_people))}) and identity_status!='merged'",
                target_people,
            ).fetchall()
        ] if target_people else []
    else:
        pids = [r[0] for r in db.execute("select id from people where identity_status!='merged'").fetchall()]

    for pid in pids:
        # Update non-default avatar_hash from linked identities if missing
        av = db.execute(
            "select avatar_hash from identities where person=? and avatar_hash is not null and coalesce(avatar_is_default,0)=0 order by id desc limit 1",
            (pid,),
        ).fetchone()
        if av and av[0] and not is_default_avatar(av[0]):
            db.execute("update people set avatar_hash=coalesce(avatar_hash,?) where id=?", (av[0], pid))
            db.execute("update contact_profiles set avatar_hash=coalesce(avatar_hash,?) where person_id=?", (av[0], pid))
        # P1-02: 若联系人仅来源于 suspected_direct 历史推断且无任何高可信/人工确认来源，保持 identity_status='suspected' 以提醒待复核
        p_info = db.execute("select kind, identity_status from people where id=?", (pid,)).fetchone()
        if p_info and p_info[0] == 'human' and p_info[1] not in ('confirmed', 'merged'):
            id_rooms = db.execute(
                """select c.kind, coalesce(c.kind_confidence,'none'), coalesce(l.link_source,'system')
                   from identities i join conversations c on c.id=i.room
                   left join identity_links l on l.identity_id=i.id
                   where i.person=?""",
                (pid,),
            ).fetchall()
            if id_rooms and all(
                (rk in ('suspected_direct', 'unknown') or rconf == 'suspected') and lsrc != 'manual'
                for rk, rconf, lsrc in id_rooms
            ):
                db.execute("update people set identity_status='suspected' where id=?", (pid,))
        # Update trustworthy first/last message times from context_events (only real sent_at, never fake with captured_at!)
        trow = db.execute(
            """select min(e.sent_at), max(e.sent_at), min(e.captured_at), max(e.captured_at)
               from context_events e join identities i on i.id=e.author where i.person=?""",
            (pid,),
        ).fetchone()
        if trow:
            f_msg, l_msg, f_cap, l_cap = trow
            db.execute(
                """update people set first_message_time=coalesce(?,first_message_time),
                   last_message_time=coalesce(?,last_message_time),
                   first_seen=coalesce(first_seen,?), last_seen=coalesce(?,last_seen) where id=?""",
                (f_msg, l_msg, f_cap, l_cap, pid),
            )
        _auto_classify_relation(db, pid)
    if target_rooms is not None:
        for rid in target_rooms:
            rebuild_message_relations(db, room_id=rid)
    else:
        rebuild_message_relations(db)


# === Contact CRUD & Query Operations (Section 3.1.4) ===

def list_contacts(db, search='', filter_mode='all', platform=None, account_id=None):
    """List active (non-merged) contacts with stats based ONLY on context_events (effective canonical messages)."""
    install(db)
    q = """
        select p.id, p.name, p.display_name, p.kind, p.platform, p.account_id, p.stable_user_id,
               p.identity_status, p.confidence, coalesce(cp.avatar_hash, p.avatar_hash, ''),
               coalesce(cp.avatar_path, p.avatar_path, ''),
               coalesce(cp.remark_name, ''),
               case when cp.organization_source='manual' then coalesce(cp.organization,'') else coalesce(nullif(cp.organization,''), p.organization, '') end as org,
               coalesce(cp.department, p.department, ''),
               coalesce(cp.job_title, p.job_title, ''),
               coalesce(cp.relation_type, '未确认联系人'),
               coalesce(cp.relation_source, 'inferred'),
               coalesce(cp.is_starred, 0),
               p.first_seen, p.last_seen, p.first_message_time, p.last_message_time
        from people p
        left join contact_profiles cp on cp.person_id=p.id
        where p.identity_status!='merged'
    """
    args = []
    if platform:
        q += " and p.platform=?"
        args.append(platform)
    if account_id:
        q += " and p.account_id=?"
        args.append(account_id)
    q += " order by coalesce(cp.is_starred,0) desc, case p.kind when 'self' then 0 when 'human' then 1 when 'bot' then 2 else 3 end, p.id"

    out = []
    kw = str(search or '').strip().lower()
    for row in db.execute(q, args).fetchall():
        pid = row[0]
        tags = [r[0] for r in db.execute("select tag from contact_tags where person_id=? order by tag", (pid,)).fetchall()]
        rooms = db.execute(
            "select count(distinct i.room) from identities i where i.person=?",
            (pid,),
        ).fetchone()[0]
        msg_cnt = db.execute(
            "select count(*) from context_events e join identities i on i.id=e.author where i.person=?",
            (pid,),
        ).fetchone()[0]
        id_cnt = db.execute("select count(*) from identities where person=?", (pid,)).fetchone()[0]
        item = {
            'person_id': pid,
            'name': row[1],
            'display_name': row[2] or row[1],
            'kind': row[3],
            'platform': row[4],
            'account_id': row[5],
            'stable_user_id': row[6] or '',
            'identity_status': row[7],
            'confidence': round(float(row[8] or 0), 2),
            'avatar_hash': row[9] or '',
            'avatar_path': row[10] or '',
            'remark_name': row[11] or '',
            'organization': row[12] or '',
            'department': row[13] or '',
            'job_title': row[14] or '',
            'relation_type': row[15] or '未确认联系人',
            'relation_source': row[16] or 'inferred',
            'is_starred': bool(row[17]),
            'first_seen': row[18] or '',
            'last_seen': row[19] or '',
            'first_message_time': row[20] or '',
            'last_message_time': row[21] or '',
            'tags': tags,
            'room_count': rooms,
            'identity_count': id_cnt,
            'message_count': msg_cnt,
        }
        if filter_mode == 'starred' and not item['is_starred']:
            continue
        elif filter_mode == 'human' and item['kind'] != 'human':
            continue
        elif filter_mode == 'bot' and item['kind'] != 'bot':
            continue
        elif filter_mode == 'unverified' and item['identity_status'] not in ('unverified', 'suspected'):
            continue
        if kw:
            hay = ' '.join([item['display_name'], item['remark_name'], item['organization'], item['department'], item['relation_type'], ' '.join(tags)]).lower()
            if kw not in hay:
                continue
        out.append(item)
    return out


def get_contact_detail(db, person_id, message_limit=40):
    """Full contact detail including source identities, rooms, shared groups, provenance, and sample messages with original rooms."""
    install(db)
    row = db.execute(
        """select p.id, p.name, p.display_name, p.kind, p.platform, p.account_id, p.stable_user_id,
                  p.identity_status, p.confidence, coalesce(cp.avatar_hash, p.avatar_hash, ''),
                  coalesce(cp.avatar_path, p.avatar_path, ''),
                  coalesce(cp.remark_name, ''), coalesce(cp.former_names, '[]'),
                  case when cp.organization_source='manual' then coalesce(cp.organization,'') else coalesce(nullif(cp.organization,''), p.organization, '') end,
                  coalesce(cp.organization_source, 'none'),
                  coalesce(cp.department, p.department, ''), coalesce(cp.department_source, 'none'),
                  coalesce(cp.job_title, p.job_title, ''), coalesce(cp.job_title_source, 'none'),
                  coalesce(cp.relation_type, '未确认联系人'), coalesce(cp.relation_source, 'inferred'),
                  coalesce(cp.is_starred, 0), p.first_seen, p.last_seen, p.first_message_time, p.last_message_time,
                  p.created_at, p.updated_at, p.source
           from people p left join contact_profiles cp on cp.person_id=p.id where p.id=?""",
        (person_id,),
    ).fetchone()
    if not row:
        return None
    try:
        former = json.loads(row[12] or '[]')
    except (ValueError, TypeError):
        former = []
    tags = [r[0] for r in db.execute("select tag from contact_tags where person_id=? order by tag", (person_id,)).fetchall()]
    note_row = db.execute("select note from contact_notes where person_id=? order by id desc limit 1", (person_id,)).fetchone()
    identities = []
    rooms_summary = {}
    for iid, room_id, rtitle, rkind, rconf, lbl, stype, ahash, s_uid, mstate, ablk, l_lvl, l_src, l_conf, l_ev in db.execute(
        """select i.id, i.room, c.title, c.kind, coalesce(c.kind_confidence,'none'), i.label, i.sender_type,
                  coalesce(i.avatar_hash,''), coalesce(i.stable_user_id,''),
                  coalesce(i.manual_state,'normal'), coalesce(i.auto_link_blocked,0),
                  coalesce(l.level,'legacy'), coalesce(l.link_source,'system'), coalesce(l.confidence,i.confidence),
                  coalesce(l.evidence,'')
           from identities i
           join conversations c on c.id=i.room
           left join identity_links l on l.identity_id=i.id
           where i.person=? order by i.room, i.id""",
        (person_id,),
    ).fetchall():
        mcnt = db.execute("select count(*) from context_events where author=?", (iid,)).fetchone()[0]
        direct_hist_cnt = db.execute(
            """select count(*) from attribution_history h join events e on e.id=h.event_id
               where e.room=? and e.author=? and h.evidence in ('confirmed_direct_peer','aligned_page_no_header','direct_title_inferred')""",
            (room_id, iid),
        ).fetchone()[0]
        if l_src == 'manual' or l_lvl == 'A_stable_id':
            rev_status, rev_note = 'confirmed', '已确认'
        elif rkind == 'suspected_direct' or rconf == 'suspected':
            rev_status = 'historical_inferred_review'
            rev_note = f'待复核（历史私聊推断，含 {direct_hist_cnt} 条历史回填，缺少顶栏私聊信号）' if direct_hist_cnt else '待复核（疑似私聊推断）'
        elif l_lvl == 'B_name_avatar':
            rev_status, rev_note = 'system_linked', '系统高可信关联（姓名+非默认头像）'
        else:
            rev_status, rev_note = 'unverified', '待确认（缺少跨会话强证据）'
        identities.append({
            'identity_id': iid,
            'room_id': room_id,
            'room_title': rtitle,
            'room_kind': rkind,
            'room_kind_confidence': rconf,
            'label': lbl,
            'sender_type': stype,
            'avatar_hash': ahash,
            'stable_user_id': s_uid,
            'manual_state': mstate,
            'auto_link_blocked': bool(ablk),
            'link_level': l_lvl,
            'link_source': l_src,
            'confidence': round(float(l_conf or 0), 2),
            'evidence': l_ev,
            'review_status': rev_status,
            'review_note': rev_note,
            'historical_inferred_count': direct_hist_cnt,
            'message_count': mcnt,
        })
        if room_id not in rooms_summary:
            rooms_summary[room_id] = {'room_id': room_id, 'room_title': rtitle, 'room_kind': rkind, 'room_kind_confidence': rconf, 'message_count': 0}
        rooms_summary[room_id]['message_count'] += mcnt

    shared_groups = [r for r in rooms_summary.values() if r['room_kind'] == 'group']
    # Messages strictly from context_events, preserving original room source (never copied into contact!)
    messages = []
    for eid, rid, rtitle, rkind, direction, body, sent_at, pos, mkey in db.execute(
        """select e.id, e.room, c.title, c.kind, e.direction, e.body, coalesce(e.sent_at,''), e.position, coalesce(e.message_key,'')
           from context_events e
           join identities i on i.id=e.author
           join conversations c on c.id=e.room
           where i.person=?
           order by e.id desc limit ?""",
        (person_id, int(message_limit)),
    ).fetchall():
        messages.append({
            'event_id': eid,
            'room_id': rid,
            'room_title': rtitle,
            'room_kind': rkind,
            'direction': direction,
            'body': body,
            'sent_at': sent_at,
            'position': pos,
            'message_key': mkey,
        })
    relations_cnt = db.execute("select count(*) from message_relations where target_person_id=?", (person_id,)).fetchone()[0]
    changes = [
        {'field': r[0], 'old_value': r[1], 'new_value': r[2], 'evidence': r[3], 'observed_at': r[4]}
        for r in db.execute("select field,old_value,new_value,evidence,observed_at from identity_change_log where person_id=? order by id desc limit 20", (person_id,)).fetchall()
    ]
    return {
        'person_id': row[0],
        'name': row[1],
        'display_name': row[2] or row[1],
        'kind': row[3],
        'platform': row[4],
        'account_id': row[5],
        'stable_user_id': row[6] or '',
        'identity_status': row[7],
        'confidence': round(float(row[8] or 0), 2),
        'avatar_hash': row[9] or '',
        'avatar_path': row[10] or '',
        'remark_name': row[11] or '',
        'former_names': former,
        'organization': row[13] or '',
        'organization_source': row[14],
        'department': row[15] or '',
        'department_source': row[16],
        'job_title': row[17] or '',
        'job_title_source': row[18],
        'relation_type': row[19] or '未确认联系人',
        'relation_source': row[20],
        'is_starred': bool(row[21]),
        'first_seen': row[22] or '',
        'last_seen': row[23] or '',
        'first_message_time': row[24] or '',
        'last_message_time': row[25] or '',
        'created_at': row[26] or '',
        'updated_at': row[27] or '',
        'source': row[28] or '',
        'tags': tags,
        'notes': note_row[0] if note_row else '',
        'identities': identities,
        'rooms': list(rooms_summary.values()),
        'shared_groups': shared_groups,
        'total_messages': sum(r['message_count'] for r in rooms_summary.values()),
        'related_self_or_mentions': relations_cnt,
        'messages': messages,
        'change_log': changes,
    }


def update_contact_profile(
    db,
    person_id,
    remark_name=None,
    organization=None,
    department=None,
    job_title=None,
    relation_type=None,
    tags=None,
    notes=None,
    is_starred=None,
):
    """Persist user manual edits to contact_profiles/tags/notes; marked source='manual' so auto-sync never overwrites them."""
    install(db)
    if not db.execute("select 1 from people where id=?", (person_id,)).fetchone():
        raise ValueError(f'联系人不存在: {person_id}')
    with db:
        db.execute("insert or ignore into contact_profiles(person_id) values(?)", (person_id,))
        if remark_name is not None:
            db.execute(
                "update contact_profiles set remark_name=?, remark_source='manual', updated_at=current_timestamp where person_id=?",
                (str(remark_name).strip(), person_id),
            )
        if organization is not None:
            db.execute(
                "update contact_profiles set organization=?, organization_source='manual', updated_at=current_timestamp where person_id=?",
                (str(organization).strip(), person_id),
            )
        if department is not None:
            db.execute(
                "update contact_profiles set department=?, department_source='manual', updated_at=current_timestamp where person_id=?",
                (str(department).strip(), person_id),
            )
        if job_title is not None:
            db.execute(
                "update contact_profiles set job_title=?, job_title_source='manual', updated_at=current_timestamp where person_id=?",
                (str(job_title).strip(), person_id),
            )
        if relation_type is not None:
            rt = str(relation_type).strip() or '未确认联系人'
            db.execute(
                "update contact_profiles set relation_type=?, relation_source='manual', updated_at=current_timestamp where person_id=?",
                (rt, person_id),
            )
        if is_starred is not None:
            db.execute(
                "update contact_profiles set is_starred=?, updated_at=current_timestamp where person_id=?",
                (1 if is_starred else 0, person_id),
            )
        if tags is not None:
            if isinstance(tags, str):
                tag_list = [t.strip() for t in re.split(r'[,，、;\n]+', tags) if t.strip()]
            else:
                tag_list = [str(t).strip() for t in tags if str(t).strip()]
            db.execute("delete from contact_tags where person_id=?", (person_id,))
            for tg in dict.fromkeys(tag_list):
                db.execute("insert or ignore into contact_tags(person_id,tag,source) values(?,?,'manual')", (person_id, tg))
        if notes is not None:
            nt = str(notes).strip()
            existing_note = db.execute("select id from contact_notes where person_id=? order by id desc limit 1", (person_id,)).fetchone()
            if existing_note:
                db.execute("update contact_notes set note=?, source='manual', updated_at=current_timestamp where id=?", (nt, existing_note[0]))
            elif nt:
                db.execute("insert into contact_notes(person_id,note,source) values(?,?,'manual')", (person_id, nt))
        db.execute("update people set updated_at=current_timestamp where id=?", (person_id,))
        _bump_history(db, 'profile')
    return get_contact_detail(db, person_id)


# === Section 5: Candidates, Merge, Reject, Split, Undo ===

def list_candidates(db, refresh=True):
    """Return active suspected duplicate candidates with full comparison evidence & suggested action."""
    install(db)
    if refresh and not _is_query_only(db):
        detect_candidates(db)
    rows = db.execute(
        """select c.id, c.person_a, c.person_b, c.evidence, c.confidence, c.status
           from identity_candidates c
           join people pa on pa.id=c.person_a and pa.identity_status!='merged'
           join people pb on pb.id=c.person_b and pb.identity_status!='merged'
           where c.status='candidate' order by c.confidence desc, c.id"""
    ).fetchall()
    out = []
    for cid, pa, pb, ev_code, conf, st in rows:
        if is_excluded(db, 'person', pa, 'person', pb):
            continue
        da = get_contact_detail(db, pa, message_limit=0)
        db_ = get_contact_detail(db, pb, message_limit=0)
        if not da or not db_:
            continue
        same_ev = []
        conflict_ev = []
        if normalize_name(da['display_name']) == normalize_name(db_['display_name']):
            same_ev.append('规范化姓名一致')
        else:
            conflict_ev.append(f"姓名不同({da['display_name']} / {db_['display_name']})")
        if da['avatar_hash'] and db_['avatar_hash']:
            if da['avatar_hash'] == db_['avatar_hash']:
                same_ev.append('非默认头像指纹一致')
            else:
                conflict_ev.append('头像指纹不同')
        else:
            conflict_ev.append('至少一方缺少可靠头像')
        ca, cb = _full_company(da['organization']), _full_company(db_['organization'])
        if ca and cb:
            if ca == cb:
                same_ev.append(f'组织全称一致({ca})')
            else:
                conflict_ev.append(f'组织冲突({ca} vs {cb})')
        suggestion = '建议人工核对后确认合并' if (not conflict_ev or len(same_ev) >= len(conflict_ev)) else '证据存在冲突，建议谨慎核对或拒绝合并'
        out.append({
            'candidate_id': cid,
            'evidence': ev_code,
            'confidence': round(float(conf or 0), 2),
            'same_evidence': same_ev,
            'conflict_evidence': conflict_ev,
            'suggestion': suggestion,
            'person_a': {
                'person_id': pa, 'display_name': da['display_name'], 'remark_name': da['remark_name'],
                'avatar_hash': da['avatar_hash'], 'organization': da['organization'],
                'rooms': [r['room_title'] for r in da['rooms']], 'message_count': da['total_messages'],
            },
            'person_b': {
                'person_id': pb, 'display_name': db_['display_name'], 'remark_name': db_['remark_name'],
                'avatar_hash': db_['avatar_hash'], 'organization': db_['organization'],
                'rooms': [r['room_title'] for r in db_['rooms']], 'message_count': db_['total_messages'],
            },
        })
    return out


def _person_meta_snapshot(db, person_id):
    """Capture complete reversible metadata snapshot of a person + profile before a merge."""
    p = db.execute(
        "select stable_user_id, identity_status, confidence, avatar_hash, organization, display_name from people where id=?",
        (person_id,),
    ).fetchone()
    cp = db.execute(
        "select former_names, avatar_hash, organization, organization_source, remark_name, relation_type, relation_source from contact_profiles where person_id=?",
        (person_id,),
    ).fetchone()
    try:
        former = json.loads(cp[0] or '[]') if (cp and cp[0]) else []
    except (ValueError, TypeError):
        former = []
    return {
        'stable_user_id': p[0] if p else None,
        'identity_status': p[1] if p else 'unverified',
        'confidence': float(p[2] or 0) if p else 0.0,
        'avatar_hash': p[3] if p else None,
        'organization': p[4] if p else None,
        'display_name': p[5] if p else None,
        'former_names': former,
        'profile_avatar_hash': cp[1] if cp else None,
        'profile_organization': cp[2] if cp else None,
        'profile_organization_source': cp[3] if cp else 'none',
    }


def list_unassigned_identities(db, platform=None, account_id=None, manual_only=False):
    """List source identities with person IS NULL (including manual_unassigned) separately from confirmed contacts."""
    install(db)
    q = """
        select i.id, i.room, c.title, c.kind, i.label, coalesce(i.display_name, i.label),
               i.sender_type, coalesce(i.avatar_hash, ''), coalesce(i.stable_user_id, ''),
               i.platform, i.account_id,
               coalesce(i.manual_state, 'normal'), coalesce(i.auto_link_blocked, 0),
               i.first_seen, i.last_seen
        from identities i
        join conversations c on c.id=i.room
        where i.person is null and i.sender_type!='self'
    """
    args = []
    if platform:
        q += " and i.platform=?"
        args.append(platform)
    if account_id:
        q += " and i.account_id=?"
        args.append(account_id)
    if manual_only:
        q += " and (coalesce(i.manual_state,'normal')='manual_unassigned' or coalesce(i.auto_link_blocked,0)=1)"
    q += " order by case when coalesce(i.manual_state,'normal')='manual_unassigned' or coalesce(i.auto_link_blocked,0)=1 then 0 else 1 end, i.id desc"

    # Pre-index latest non-undone unassign operation per identity
    unassign_ops = {}
    for op_id, aff_json, ev_text, op_time in db.execute(
        "select op_id, affected_identities, evidence, op_time from identity_merge_history where op_type='unassign' and undone=0 order by op_id desc"
    ).fetchall():
        for iid in json.loads(aff_json or '[]'):
            if iid not in unassign_ops:
                unassign_ops[iid] = (op_id, ev_text or '', op_time or '')

    out = []
    for r in db.execute(q, args).fetchall():
        iid = r[0]
        mcnt = db.execute("select count(*) from context_events where author=?", (iid,)).fetchone()[0]
        is_manual = (r[11] == 'manual_unassigned' or int(r[12] or 0) == 1)
        # Skip legacy empty/placeholder identities that have 0 context messages and are not manually unassigned
        if not is_manual and mcnt == 0:
            continue
        uop = unassign_ops.get(iid)
        out.append({
            'identity_id': iid,
            'room_id': r[1],
            'room_title': r[2],
            'room_kind': r[3],
            'label': r[4],
            'display_name': r[5] or r[4] or '身份未确认',
            'sender_type': r[6],
            'avatar_hash': r[7],
            'stable_user_id': r[8],
            'platform': r[9],
            'account_id': r[10],
            'manual_state': r[11],
            'auto_link_blocked': bool(r[12]),
            'is_manual_unassigned': is_manual,
            'first_seen': r[13] or '',
            'last_seen': r[14] or '',
            'message_count': mcnt,
            'last_unassign_op_id': uop[0] if uop else None,
            'unassign_reason': uop[1] if uop else ('手动退回待确认' if is_manual else '证据不足待确认'),
            'unassigned_at': uop[2] if uop else '',
        })
    return out


def merge_people(db, source_person_id, target_person_id, evidence='user_manual_merge', actor='user'):
    """Transactionally merge source_person_id into target_person_id; snapshots full source/target metadata for clean rollback."""
    install(db)
    src_id, dst_id = int(source_person_id), int(target_person_id)
    src, dst = assert_people_compatible(db, src_id, dst_id, actor=actor)

    with db:
        src_meta_before = _person_meta_snapshot(db, src_id)
        dst_meta_before = _person_meta_snapshot(db, dst_id)
        id_rows = db.execute(
            """select i.id, i.person, coalesce(l.level,'legacy'), coalesce(l.link_source,'system'),
                      coalesce(l.confidence,i.confidence), coalesce(l.evidence,''),
                      coalesce(i.manual_state,'normal'), coalesce(i.auto_link_blocked,0), i.confidence
               from identities i left join identity_links l on l.identity_id=i.id
               where i.person=? order by i.id""",
            (src_id,),
        ).fetchall()
        affected = [r[0] for r in id_rows]
        before_map = {
            'source_status': src[6],
            'source_meta': src_meta_before,
            'target_meta': dst_meta_before,
            'identities': {
                str(r[0]): {'person_id': r[1], 'level': r[2], 'link_source': r[3], 'confidence': r[4], 'evidence': r[5],
                            'manual_state': r[6], 'auto_link_blocked': r[7], 'identity_confidence': r[8]}
                for r in id_rows
            },
        }
        new_level = 'A_manual' if actor == 'user' else 'B_name_avatar'
        new_lsrc = 'manual' if actor == 'user' else 'system'
        new_conf = 1.0 if actor == 'user' else 0.88
        after_map = {'source_status': 'merged', 'identities': {}, 'added_exclusions': [], 'added_former_names': []}
        for iid in affected:
            db.execute(
                "update identities set person=?, confidence=max(confidence,?), manual_state=?, auto_link_blocked=0 where id=?",
                (dst_id, new_conf, 'manual_assigned' if actor == 'user' else 'normal', iid),
            )
            db.execute(
                """insert into identity_links(identity_id,person_id,level,link_source,confidence,evidence,updated_at)
                   values(?,?,?,?,?,?,current_timestamp)
                   on conflict(identity_id) do update set person_id=excluded.person_id, level=excluded.level,
                   link_source=excluded.link_source, confidence=excluded.confidence, evidence=excluded.evidence,
                   updated_at=current_timestamp""",
                (iid, dst_id, new_level, new_lsrc, new_conf, evidence),
            )
            db.execute("update conversation_members set person_id=?, last_seen=current_timestamp where identity_id=?", (dst_id, iid))
            after_map['identities'][str(iid)] = {
                'person_id': dst_id, 'level': new_level, 'link_source': new_lsrc, 'confidence': new_conf, 'evidence': evidence,
                'manual_state': 'manual_assigned' if actor == 'user' else 'normal', 'auto_link_blocked': 0,
            }
        # Merge metadata cleanly without overwriting target's manual profile, tracking exact changes for undo
        added_former = []
        if normalize_name(src[1]) != normalize_name(dst[1]) and src[1] not in dst_meta_before['former_names']:
            _record_former_name(db, dst_id, src[1])
            added_former.append(src[1])
        for fn in src_meta_before.get('former_names') or []:
            if fn and fn not in dst_meta_before['former_names'] and fn not in added_former and normalize_name(fn) != normalize_name(dst[1]):
                _record_former_name(db, dst_id, fn)
                added_former.append(fn)
        after_map['added_former_names'] = added_former

        if src[5] and not dst[5]:
            db.execute("update people set stable_user_id=? where id=?", (src[5], dst_id))
        if src[7] and not dst[7] and not is_default_avatar(src[7]):
            db.execute("update people set avatar_hash=? where id=?", (src[7], dst_id))
        if src[8] and not dst[8]:
            db.execute("update people set organization=? where id=?", (src[8], dst_id))
        db.execute(
            "update people set identity_status=?, confidence=max(confidence,?), updated_at=current_timestamp where id=?",
            ('confirmed' if actor == 'user' else 'system_linked', new_conf, dst_id),
        )
        db.execute("update people set identity_status='merged', updated_at=current_timestamp where id=?", (src_id,))
        pa, pb = (src_id, dst_id) if src_id < dst_id else (dst_id, src_id)
        db.execute("update identity_candidates set status='merged' where (person_a=? and person_b=?) or person_a=? or person_b=?", (pa, pb, src_id, src_id))
        refresh_contact_aggregates(db)
        after_map['target_meta_after'] = _person_meta_snapshot(db, dst_id)
        op_id = db.execute(
            """insert into identity_merge_history(op_type,source_person_id,target_person_id,affected_identities,
               before_mapping,after_mapping,evidence,actor) values('merge',?,?,?,?,?,?,?)""",
            (src_id, dst_id, json.dumps(affected), json.dumps(before_map, ensure_ascii=False), json.dumps(after_map, ensure_ascii=False), evidence, actor),
        ).lastrowid
        _bump_history(db, 'merge')
    try:
        import memory_engine as _me
        _me.reconcile_memories_after_contact_change(db, source_person_id=src_id, target_person_id=dst_id, identity_ids=affected, op_type='merge')
    except Exception:
        pass
    return {'op_id': op_id, 'source_person_id': src_id, 'target_person_id': dst_id, 'affected_identities': affected}


def reject_candidate(db, person_a, person_b, reason='user_rejected_merge'):
    """Persistently record that person_a and person_b are NOT the same person; tracks exact newly-added exclusions for clean undo."""
    install(db)
    pa, pb = int(person_a), int(person_b)
    if pa == pb:
        raise ValueError('无效的排除对象')
    a_ids = [r[0] for r in db.execute("select id from identities where person=?", (pa,)).fetchall()]
    b_ids = [r[0] for r in db.execute("select id from identities where person=?", (pb,)).fetchall()]
    added_exclusions = []
    with db:
        if add_exclusion(db, 'person', pa, 'person', pb, reason, created_by='user'):
            added_exclusions.append(['person', pa, 'person', pb])
        for ia in a_ids:
            if add_exclusion(db, 'identity', ia, 'person', pb, reason, created_by='user'):
                added_exclusions.append(['identity', ia, 'person', pb])
            for ib in b_ids:
                if add_exclusion(db, 'identity', ia, 'identity', ib, reason, created_by='user'):
                    added_exclusions.append(['identity', ia, 'identity', ib])
        for ib in b_ids:
            if add_exclusion(db, 'identity', ib, 'person', pa, reason, created_by='user'):
                added_exclusions.append(['identity', ib, 'person', pa])
        lo, hi = (pa, pb) if pa < pb else (pb, pa)
        db.execute("update identity_candidates set status='rejected' where person_a=? and person_b=?", (lo, hi))
        op_id = db.execute(
            """insert into identity_merge_history(op_type,source_person_id,target_person_id,affected_identities,
               before_mapping,after_mapping,evidence,actor) values('manual_reject',?,?,?,?,?,?,?)""",
            (pa, pb, json.dumps(a_ids + b_ids), json.dumps({'pair': [pa, pb]}),
             json.dumps({'excluded': True, 'added_exclusions': added_exclusions}), reason, 'user'),
        ).lastrowid
        _bump_history(db, 'reject')
    return {'op_id': op_id, 'excluded': [pa, pb], 'added_exclusions': len(added_exclusions)}


def split_identity(db, identity_id, mode='new_person', target_person_id=None, new_name=None, reason='user_split'):
    """Split/move/unassign a single source identity with unified conflict guards, persistent manual_unassigned state, and exact undo tracking.

    ONLY affects this single identity_id (never other members of the same group chat).
    """
    install(db)
    iid = int(identity_id)
    row = db.execute(
        """select i.id, i.room, i.label, i.avatar_hash, i.organization, i.person, i.sender_type,
                  i.platform, i.account_id, i.stable_user_id, i.confidence,
                  coalesce(i.manual_state,'normal'), coalesce(i.auto_link_blocked,0),
                  coalesce(l.level,'legacy'), coalesce(l.link_source,'system'), coalesce(l.confidence,i.confidence), coalesce(l.evidence,'')
           from identities i left join identity_links l on l.identity_id=i.id where i.id=?""",
        (iid,),
    ).fetchone()
    if not row:
        raise ValueError(f'来源身份不存在: {iid}')
    (_, room, label, ahash, org, old_pid, stype, plat, acct, s_uid, old_id_conf,
     old_mstate, old_ablk, old_lvl, old_lsrc, old_conf, old_ev) = row
    if stype == 'self':
        raise ValueError('本人身份不允许拆分')

    # Validate BEFORE starting any DB mutations so rejected operations leave DB 100% unchanged!
    if mode == 'move_to_person':
        if target_person_id is None:
            raise ValueError('请指定目标联系人编号')
        new_pid = int(target_person_id)
        if old_pid is not None and new_pid == old_pid:
            raise ValueError('该来源身份已归属目标联系人')
        assert_identity_compatible(db, iid, new_pid, actor='user')
        op_type = 'reassign'
    elif mode == 'new_person':
        new_pid = None
        op_type = 'split'
    elif mode == 'unassign':
        new_pid = None
        op_type = 'unassign'
    else:
        raise ValueError(f'不支持的拆分模式: {mode}')

    before_map = {
        'identities': {
            str(iid): {
                'person_id': old_pid, 'level': old_lvl, 'link_source': old_lsrc,
                'confidence': old_conf, 'identity_confidence': old_id_conf, 'evidence': old_ev,
                'manual_state': old_mstate, 'auto_link_blocked': old_ablk,
            }
        }
    }
    added_exclusions = []
    with db:
        if mode == 'new_person':
            pname = str(new_name or normalize_name(label) or f'联系人#{iid}').strip()
            pkind = 'bot' if stype == 'bot' else 'human'
            sid = f'split:{iid}:{hashlib.sha256(os.urandom(6)).hexdigest()[:8]}'
            new_pid = db.execute(
                """insert into people(name,display_name,stable_id,kind,source,platform,account_id,stable_user_id,
                   identity_status,confidence,avatar_hash,organization,first_seen,last_seen)
                   values(?,?,?,?,?,?,?,?,?,?,?, ?,current_timestamp,current_timestamp)""",
                (pname, pname, sid, pkind, 'manual_split', plat, acct, s_uid, 'confirmed', 1.0, ahash if not is_default_avatar(ahash) else None, org),
            ).lastrowid
            db.execute(
                "insert or ignore into contact_profiles(person_id,organization,organization_source,relation_type,relation_source,avatar_hash) values(?,?,?,?,?,?)",
                (new_pid, org, 'collected' if org else 'none', '机器人' if pkind == 'bot' else '未确认联系人', 'inferred', ahash if not is_default_avatar(ahash) else None),
            )

        if mode == 'unassign':
            new_mstate, new_ablk = 'manual_unassigned', 1
            db.execute("update identities set person=null, manual_state=?, auto_link_blocked=? where id=?", (new_mstate, new_ablk, iid))
            db.execute("delete from identity_links where identity_id=?", (iid,))
            after_entry = {'person_id': None, 'level': None, 'link_source': None, 'confidence': 0, 'evidence': reason,
                           'manual_state': new_mstate, 'auto_link_blocked': new_ablk}
        else:
            new_mstate, new_ablk = 'manual_assigned', 0
            db.execute("update identities set person=?, manual_state=?, auto_link_blocked=?, confidence=max(confidence,1.0) where id=?", (new_pid, new_mstate, new_ablk, iid))
            db.execute(
                """insert into identity_links(identity_id,person_id,level,link_source,confidence,evidence,updated_at)
                   values(?,?,'A_manual','manual',1.0,?,current_timestamp)
                   on conflict(identity_id) do update set person_id=excluded.person_id, level='A_manual',
                   link_source='manual', confidence=1.0, evidence=excluded.evidence, updated_at=current_timestamp""",
                (iid, new_pid, reason),
            )
            after_entry = {'person_id': new_pid, 'level': 'A_manual', 'link_source': 'manual', 'confidence': 1.0, 'evidence': reason,
                           'manual_state': new_mstate, 'auto_link_blocked': new_ablk}
        db.execute("update conversation_members set person_id=?, last_seen=current_timestamp where identity_id=?", (new_pid, iid))
        if old_pid is not None and old_pid != new_pid:
            if add_exclusion(db, 'identity', iid, 'person', old_pid, f'split_from_person:{reason}', created_by='user'):
                added_exclusions.append(['identity', iid, 'person', old_pid])
            if new_pid is not None:
                if add_exclusion(db, 'person', old_pid, 'person', new_pid, f'split_pair:{reason}', created_by='user'):
                    added_exclusions.append(['person', old_pid, 'person', new_pid])
        after_map = {'identities': {str(iid): after_entry}, 'added_exclusions': added_exclusions}
        op_id = db.execute(
            """insert into identity_merge_history(op_type,source_person_id,target_person_id,affected_identities,
               before_mapping,after_mapping,evidence,actor) values(?,?,?,?,?,?,?,?)""",
            (op_type, old_pid, new_pid, json.dumps([iid]), json.dumps(before_map, ensure_ascii=False), json.dumps(after_map, ensure_ascii=False), reason, 'user'),
        ).lastrowid
        refresh_contact_aggregates(db, person_ids=[p for p in (old_pid, new_pid) if p is not None], room_ids=[room])
        _bump_history(db, 'split')
    try:
        import memory_engine as _me
        _me.reconcile_memories_after_contact_change(db, source_person_id=old_pid, target_person_id=new_pid, identity_ids=[iid], op_type=mode)
    except Exception:
        pass
    return {'op_id': op_id, 'identity_id': iid, 'old_person_id': old_pid, 'new_person_id': new_pid, 'mode': mode, 'added_exclusions': len(added_exclusions)}


def restore_auto_link(db, identity_id, reason='user_restore_auto_link'):
    """Explicitly lift manual_unassigned / auto_link_blocked on a source identity so automatic attribution may resume."""
    install(db)
    iid = int(identity_id)
    row = db.execute(
        """select i.id, i.room, i.label, i.avatar_hash, i.organization, i.person, i.sender_type,
                  i.platform, i.account_id, i.stable_user_id, i.confidence,
                  coalesce(i.manual_state,'normal'), coalesce(i.auto_link_blocked,0),
                  coalesce(l.level,'legacy'), coalesce(l.link_source,'system'), coalesce(l.confidence,i.confidence), coalesce(l.evidence,'')
           from identities i left join identity_links l on l.identity_id=i.id where i.id=?""",
        (iid,),
    ).fetchone()
    if not row:
        raise ValueError(f'来源身份不存在: {iid}')
    (_, room, label, ahash, org, old_pid, stype, plat, acct, s_uid, old_id_conf,
     old_mstate, old_ablk, old_lvl, old_lsrc, old_conf, old_ev) = row
    # Check if any unassign-created self-exclusion ('split_from_person:%') exists for this identity;
    # explicit user 'restore_auto_link' lifts that unassign hold (never touching independent 'user_rejected_merge' exclusions!).
    unassign_excls = db.execute(
        """select id, entity_a_type, entity_a_id, entity_b_type, entity_b_id, reason, created_by
           from identity_exclusions
           where reason like 'split_from_person:%'
             and ((entity_a_type='identity' and entity_a_id=?) or (entity_b_type='identity' and entity_b_id=?))""",
        (iid, iid),
    ).fetchall()
    before_map = {
        'cleared_exclusions': [[r[1], r[2], r[3], r[4], r[5], r[6]] for r in unassign_excls],
        'identities': {
            str(iid): {
                'person_id': old_pid, 'level': old_lvl if old_pid is not None else None,
                'link_source': old_lsrc if old_pid is not None else None,
                'confidence': old_conf if old_pid is not None else 0,
                'identity_confidence': old_id_conf, 'evidence': old_ev,
                'manual_state': old_mstate, 'auto_link_blocked': old_ablk,
            }
        }
    }
    with db:
        for r in unassign_excls:
            db.execute("delete from identity_exclusions where id=?", (r[0],))
        db.execute("update identities set manual_state='normal', auto_link_blocked=0, last_seen=current_timestamp where id=?", (iid,))
        new_pid, lvl, lev, lconf = (old_pid, old_lvl, old_ev, old_conf)
        if old_pid is None and label not in ('', '身份未确认', '__self__'):
            cand_pid, lvl, lev, lconf = resolve_or_create_person(
                db, room, label, sender_type=('bot' if stype == 'bot' else 'human'),
                avatar_hash=ahash, organization=org, stable_user_id=s_uid,
                platform=plat, account_id=acct, identity_id=iid,
            )
            if cand_pid is not None:
                assert_identity_compatible(db, iid, cand_pid, actor='auto')
            new_pid = cand_pid
            db.execute("update identities set person=?, confidence=max(confidence,?) where id=?", (new_pid, lconf, iid))
            if new_pid is not None:
                db.execute(
                    """insert into identity_links(identity_id,person_id,level,link_source,confidence,evidence,updated_at)
                       values(?,?,?,'system',?,?,current_timestamp)
                       on conflict(identity_id) do update set person_id=excluded.person_id, level=excluded.level,
                       link_source='system', confidence=excluded.confidence, evidence=excluded.evidence, updated_at=current_timestamp""",
                    (iid, new_pid, lvl, lconf, lev),
                )
            db.execute("update conversation_members set person_id=?, last_seen=current_timestamp where identity_id=?", (new_pid, iid))
        after_map = {
            'identities': {
                str(iid): {'person_id': new_pid, 'level': lvl, 'link_source': 'system', 'confidence': lconf, 'evidence': lev,
                           'manual_state': 'normal', 'auto_link_blocked': 0}
            },
            'added_exclusions': [],
        }
        op_id = db.execute(
            """insert into identity_merge_history(op_type,source_person_id,target_person_id,affected_identities,
               before_mapping,after_mapping,evidence,actor) values('manual_confirm',?,?,?,?,?,?,?)""",
            (old_pid, new_pid, json.dumps([iid]), json.dumps(before_map, ensure_ascii=False), json.dumps(after_map, ensure_ascii=False), f'restore_auto_link:{reason}', 'user'),
        ).lastrowid
        refresh_contact_aggregates(db, person_ids=[p for p in (old_pid, new_pid) if p is not None], room_ids=[room])
        _bump_history(db, 'restore_auto')
    try:
        import memory_engine as _me
        _me.reconcile_memories_after_contact_change(db, source_person_id=old_pid, target_person_id=new_pid, identity_ids=[iid], op_type='restore_auto_link')
    except Exception:
        pass
    return {'op_id': op_id, 'identity_id': iid, 'person_id': new_pid}


def list_operations(db, limit=50):
    install(db)
    out = []
    for r in db.execute(
        """select op_id, op_time, op_type, source_person_id, target_person_id, affected_identities,
                  evidence, actor, undone, undone_at
           from identity_merge_history order by op_id desc limit ?""",
        (int(limit),),
    ).fetchall():
        out.append({
            'op_id': r[0],
            'op_time': r[1],
            'op_type': r[2],
            'source_person_id': r[3],
            'target_person_id': r[4],
            'affected_identities': json.loads(r[5] or '[]'),
            'evidence': r[6],
            'actor': r[7],
            'undone': bool(r[8]),
            'undone_at': r[9] or '',
        })
    return out


def undo_operation(db, op_id):
    """Safely undo merge/split/reassign/unassign/manual_reject/manual_confirm, restoring exact mappings, manual_state, and ONLY exclusions added by this op."""
    install(db)
    oid = int(op_id)
    row = db.execute(
        """select op_id, op_type, source_person_id, target_person_id, affected_identities,
                  before_mapping, after_mapping, evidence, undone
           from identity_merge_history where op_id=?""",
        (oid,),
    ).fetchone()
    if not row:
        raise ValueError(f'操作记录不存在: #{oid}')
    _, op_type, src_pid, dst_pid, aff_json, before_json, after_json, orig_ev, undone = row
    if undone:
        raise ValueError(f'操作 #{oid} 已经撤销过')
    if op_type not in ('merge', 'split', 'reassign', 'unassign', 'manual_reject', 'manual_confirm'):
        raise ValueError(f'操作类型 {op_type} 不支持直接撤销')

    affected = set(json.loads(aff_json or '[]'))
    # Dependency check: ensure no newer non-undone operation touched the same identities
    newer = db.execute(
        "select op_id, op_type, affected_identities from identity_merge_history where op_id>? and undone=0 and op_type!='undo'",
        (oid,),
    ).fetchall()
    for nid, ntype, naff_json in newer:
        naff = set(json.loads(naff_json or '[]'))
        if affected & naff:
            raise ValueError(f'存在后续依赖操作 #{nid}({ntype})，请先撤销最新操作后再撤销 #{oid}')

    before_map = json.loads(before_json or '{}')
    after_map = json.loads(after_json or '{}')
    added_exclusions = after_map.get('added_exclusions')
    preserved_manual = []
    warnings = []
    with db:
        if op_type == 'manual_reject':
            if isinstance(added_exclusions, list):
                _delete_exclusions(db, added_exclusions)
            else:
                # Legacy fallback for older history rows without added_exclusions
                pair = before_map.get('pair') or [src_pid, dst_pid]
                if len(pair) == 2:
                    _delete_exclusions(db, [['person', pair[0], 'person', pair[1]]])
            pair = before_map.get('pair') or [src_pid, dst_pid]
            if len(pair) == 2:
                lo, hi = (int(pair[0]), int(pair[1])) if int(pair[0]) < int(pair[1]) else (int(pair[1]), int(pair[0]))
                db.execute("update identity_candidates set status='candidate' where person_a=? and person_b=? and status='rejected'", (lo, hi))
        else:
            # 1) Restore affected identities & links first (preserves all messages arrived during merge!)
            id_map = before_map.get('identities') or {}
            for iid_str, info in id_map.items():
                iid = int(iid_str)
                orig_p = info.get('person_id')
                orig_mstate = info.get('manual_state') or 'normal'
                orig_ablk = int(info.get('auto_link_blocked') or 0)
                orig_id_conf = info.get('identity_confidence')
                if orig_id_conf is not None:
                    db.execute(
                        "update identities set person=?, manual_state=?, auto_link_blocked=?, confidence=? where id=?",
                        (orig_p, orig_mstate, orig_ablk, float(orig_id_conf), iid),
                    )
                else:
                    db.execute(
                        "update identities set person=?, manual_state=?, auto_link_blocked=? where id=?",
                        (orig_p, orig_mstate, orig_ablk, iid),
                    )
                if orig_p is None:
                    db.execute("delete from identity_links where identity_id=?", (iid,))
                else:
                    db.execute(
                        """insert into identity_links(identity_id,person_id,level,link_source,confidence,evidence,updated_at)
                           values(?,?,?,?,?,?,current_timestamp)
                           on conflict(identity_id) do update set person_id=excluded.person_id, level=excluded.level,
                           link_source=excluded.link_source, confidence=excluded.confidence, evidence=excluded.evidence,
                           updated_at=current_timestamp""",
                        (iid, orig_p, info.get('level') or 'legacy', info.get('link_source') or 'system',
                         float(info.get('confidence') or 0.6), info.get('evidence') or 'restored_by_undo'),
                    )
                db.execute("update conversation_members set person_id=?, last_seen=current_timestamp where identity_id=?", (orig_p, iid))

            # 2) For merge undo: restore BOTH source person AND target person metadata changes safely
            if op_type == 'merge':
                if src_pid is not None:
                    sm = before_map.get('source_meta') or {}
                    prev_status = sm.get('identity_status') or before_map.get('source_status') or 'unverified'
                    if sm:
                        db.execute(
                            """update people set identity_status=?, confidence=?, stable_user_id=?, avatar_hash=?,
                               organization=?, updated_at=current_timestamp where id=?""",
                            (prev_status, float(sm.get('confidence') or 0.6), sm.get('stable_user_id'),
                             sm.get('avatar_hash'), sm.get('organization'), src_pid),
                        )
                    else:
                        db.execute("update people set identity_status=?, updated_at=current_timestamp where id=?", (prev_status, src_pid))

                if dst_pid is not None and isinstance(before_map.get('target_meta'), dict):
                    tb = before_map['target_meta']
                    ta = after_map.get('target_meta_after') or {}
                    tc = _person_meta_snapshot(db, dst_pid)
                    dst_own_uids = {
                        str(u).strip() for (u,) in db.execute(
                            "select distinct stable_user_id from identities where person=? and stable_user_id is not null and stable_user_id<>''",
                            (dst_pid,),
                        ).fetchall() if str(u or '').strip()
                    }
                    dst_own_avs = {
                        str(a).strip() for (a,) in db.execute(
                            "select distinct avatar_hash from identities where person=? and avatar_hash is not null and coalesce(avatar_is_default,0)=0",
                            (dst_pid,),
                        ).fetchall() if str(a or '').strip()
                    }
                    src_uids_now = _person_stable_uids(db, src_pid) if src_pid is not None else set()

                    # stable_user_id: revert if copied by merge (and not backed by dst's own identities); also guarantee no duplicate active UID!
                    new_dst_uid = tc['stable_user_id']
                    if tb.get('stable_user_id') != ta.get('stable_user_id'):
                        if tc['stable_user_id'] == ta.get('stable_user_id') and (not tc['stable_user_id'] or tc['stable_user_id'] not in dst_own_uids):
                            new_dst_uid = tb.get('stable_user_id')
                        elif tc['stable_user_id'] and tc['stable_user_id'] in src_uids_now and tc['stable_user_id'] not in dst_own_uids:
                            new_dst_uid = tb.get('stable_user_id')
                        elif tc['stable_user_id'] != tb.get('stable_user_id'):
                            warnings.append(f"目标联系人 #{dst_pid} 的稳定用户ID在合并后发生独立变更，已保留请人工核对")
                    elif new_dst_uid and new_dst_uid in src_uids_now and new_dst_uid not in dst_own_uids:
                        new_dst_uid = None

                    # avatar_hash (people + contact_profiles)
                    new_dst_av = tc['avatar_hash']
                    new_dst_prof_av = tc['profile_avatar_hash']
                    if tb.get('avatar_hash') != ta.get('avatar_hash'):
                        if tc['avatar_hash'] == ta.get('avatar_hash') and (not tc['avatar_hash'] or tc['avatar_hash'] not in dst_own_avs):
                            new_dst_av = tb.get('avatar_hash')
                        elif tc['avatar_hash'] != tb.get('avatar_hash'):
                            warnings.append(f"目标联系人 #{dst_pid} 头像在合并后已更新，保留新头像")
                    if tb.get('profile_avatar_hash') != ta.get('profile_avatar_hash'):
                        if tc['profile_avatar_hash'] == ta.get('profile_avatar_hash') and (not tc['profile_avatar_hash'] or tc['profile_avatar_hash'] not in dst_own_avs):
                            new_dst_prof_av = tb.get('profile_avatar_hash')

                    # organization (people + contact_profiles; NEVER overwrite post-merge manual user edit!)
                    new_dst_org = tc['organization']
                    if tb.get('organization') != ta.get('organization'):
                        if tc['organization'] == ta.get('organization'):
                            new_dst_org = tb.get('organization')
                        elif tc['organization'] != tb.get('organization'):
                            warnings.append(f"目标联系人 #{dst_pid} 采集组织在合并后有更新，已保留")
                    if tc.get('profile_organization_source') == 'manual':
                        if tc.get('profile_organization') != tb.get('profile_organization'):
                            preserved_manual.append('organization')
                    elif tb.get('profile_organization') != ta.get('profile_organization') and tc.get('profile_organization') == ta.get('profile_organization'):
                        db.execute(
                            "update contact_profiles set organization=?, organization_source=?, updated_at=current_timestamp where person_id=?",
                            (tb.get('profile_organization'), tb.get('profile_organization_source') or 'none', dst_pid),
                        )

                    # identity_status & confidence: restore if still equal to what this merge wrote
                    new_dst_status = tb.get('identity_status') if tc.get('identity_status') == ta.get('identity_status') else tc.get('identity_status')
                    new_dst_conf = float(tb.get('confidence') or 0) if abs(float(tc.get('confidence') or 0) - float(ta.get('confidence') or 0)) < 1e-6 else float(tc.get('confidence') or 0)

                    db.execute(
                        """update people set stable_user_id=?, identity_status=?, confidence=?, avatar_hash=?,
                           organization=?, updated_at=current_timestamp where id=?""",
                        (new_dst_uid, new_dst_status, new_dst_conf, new_dst_av, new_dst_org, dst_pid),
                    )
                    db.execute(
                        "update contact_profiles set avatar_hash=?, updated_at=current_timestamp where person_id=?",
                        (new_dst_prof_av, dst_pid),
                    )

                    # former_names: remove ONLY names appended by THIS merge
                    added_former = after_map.get('added_former_names') or []
                    if added_former:
                        cur_former = list(tc.get('former_names') or [])
                        restored_former = [n for n in cur_former if n not in added_former]
                        db.execute(
                            "update contact_profiles set former_names=?, updated_at=current_timestamp where person_id=?",
                            (json.dumps(restored_former, ensure_ascii=False), dst_pid),
                        )

            # Restore any exclusions that were cleared by restore_auto_link (manual_confirm)
            if op_type == 'manual_confirm':
                for item in (before_map.get('cleared_exclusions') or []):
                    if isinstance(item, (list, tuple)) and len(item) == 6:
                        add_exclusion(db, item[0], item[1], item[2], item[3], item[4], created_by=item[5])
            # Delete ONLY exclusions added by THIS operation (never touching pre-existing exclusions!)
            if isinstance(added_exclusions, list):
                _delete_exclusions(db, added_exclusions)
            elif op_type in ('split', 'reassign', 'unassign'):
                # Legacy fallback
                if src_pid is not None and dst_pid is not None:
                    _delete_exclusions(db, [['person', src_pid, 'person', dst_pid]])
                for iid in affected:
                    if src_pid is not None:
                        _delete_exclusions(db, [['identity', iid, 'person', src_pid]])
            # If split created a brand-new person that now has zero identities, mark it archived ('merged') without deleting history
            if op_type == 'split' and dst_pid is not None:
                cnt = db.execute("select count(*) from identities where person=?", (dst_pid,)).fetchone()[0]
                if cnt == 0:
                    db.execute("update people set identity_status='merged', updated_at=current_timestamp where id=?", (dst_pid,))

        undo_op = db.execute(
            """insert into identity_merge_history(op_type,source_person_id,target_person_id,affected_identities,
               before_mapping,after_mapping,evidence,actor) values('undo',?,?,?,?,?,?,?)""",
            (dst_pid, src_pid, aff_json, after_json, before_json, f'undo_op:{oid}:{orig_ev}', 'user'),
        ).lastrowid
        db.execute("update identity_merge_history set undone=1, undone_at=current_timestamp, undone_by_op_id=? where op_id=?", (undo_op, oid))
        refresh_contact_aggregates(db)
        _bump_history(db, 'undo')
    try:
        import memory_engine as _me
        _me.reconcile_memories_after_contact_change(db, source_person_id=src_pid, target_person_id=dst_pid, identity_ids=affected, op_type='undo')
    except Exception:
        pass
    return {
        'undone_op_id': oid,
        'undo_op_id': undo_op,
        'restored_identities': sorted(affected),
        'preserved_manual_fields': preserved_manual,
        'warnings': warnings,
    }


def audit_summary(db):
    """Comprehensive Phase 3 contact & attribution audit summary (for reports & independent GPT verification)."""
    install(db)
    refresh_contact_aggregates(db)
    detect_candidates(db)
    people_by_kind = dict(db.execute("select kind, count(*) from people where identity_status!='merged' group by kind").fetchall())
    id_total = db.execute("select count(*) from identities").fetchone()[0]
    id_linked = db.execute("select count(*) from identities where person is not null").fetchone()[0]
    id_unlinked = id_total - id_linked
    cross_room = []
    for pid, name, kind, rc, mc in db.execute(
        """select p.id, p.name, p.kind, count(distinct i.room) rc,
                  (select count(*) from context_events e join identities i2 on i2.id=e.author where i2.person=p.id) mc
           from people p join identities i on i.person=p.id
           where p.identity_status!='merged'
           group by p.id having count(distinct i.room)>=2 order by p.id"""
    ).fetchall():
        rlist = [r[0] for r in db.execute("select distinct c.title from identities i join conversations c on c.id=i.room where i.person=? order by c.id", (pid,)).fetchall()]
        cross_room.append({'person_id': pid, 'name': name, 'kind': kind, 'room_count': rc, 'rooms': rlist, 'context_messages': mc})
    links_by_level = dict(db.execute("select level, count(*) from identity_links group by level").fetchall())
    cands = list_candidates(db)
    conflicts = sum(1 for c in cands if c['conflict_evidence'])
    return {
        'events_total': db.execute("select count(*) from events").fetchone()[0],
        'context_events': db.execute("select count(*) from context_events").fetchone()[0],
        'people_active': sum(people_by_kind.values()),
        'people_by_kind': people_by_kind,
        'identities': {'total': id_total, 'linked': id_linked, 'unlinked': id_unlinked},
        'cross_room_people': cross_room,
        'links_by_level': links_by_level,
        'suspected_candidates': len(cands),
        'candidates_with_conflicts': conflicts,
        'exclusions': db.execute("select count(*) from identity_exclusions").fetchone()[0],
        'merge_history': db.execute("select count(*) from identity_merge_history").fetchone()[0],
        'message_relations': dict(db.execute("select relation_type, count(*) from message_relations where coalesce(active,1)=1 group by relation_type").fetchall()),
    }


def _parse_full_sent_at(raw):
    """Parse trustworthy full date+time sent_at into an ISO-comparable tuple, or None if bare HH:MM / missing."""
    s = str(raw or '').strip()
    if not s:
        return None
    for fmt in (
        '%Y-%m-%d %H:%M:%S',
        '%Y-%m-%d %H:%M',
        '%Y-%m-%dT%H:%M:%S',
        '%Y-%m-%dT%H:%M',
        '%Y/%m/%d %H:%M:%S',
        '%Y/%m/%d %H:%M',
    ):
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    m = re.match(r'^(\d{4})年(\d{1,2})月(\d{1,2})日\s+(\d{1,2}):(\d{2})(?::(\d{2}))?', s)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                            int(m.group(4)), int(m.group(5)), int(m.group(6) or 0))
        except ValueError:
            return None
    return None


def get_contact_timeline(db, person_id, room_id=None, limit=80, offset=0):
    """Phase 3 Round 2 (P0-01/P0-02/P0-03): Position-accurate unified cross-session timeline with pagination.

    - Within each room: ALWAYS sorted strictly by (position IS NULL, position, event_id).
      Never uses event_id/captured_at to override real chat position (so upward historical backfill stays in true order!).
    - Contact messages + verified active related self replies are merged into the SAME room sequence BEFORE slicing!
    - Double-checks live identities.person consistency on auto relations so unassigned/moved identities NEVER leak replies.
    - Cross-room: uses verified full date+time sent_at when reliably comparable (preserving strict in-room position order);
      otherwise groups clearly by room without fabricating fake cross-room absolute order.
    - Supports offset/limit pagination AFTER exact sorting (offset=0 returns latest `limit` items; offset>0 loads earlier pages).
    """
    install(db)
    pid = int(person_id)
    detail = get_contact_detail(db, pid, message_limit=0)
    if not detail:
        return None
    room_filter = int(room_id) if room_id is not None else None
    seen_eids = set()
    entries = []

    # 1) Contact's own effective messages across all linked identities/rooms (NO premature LIMIT!)
    q_own = """
        select e.id, e.room, c.title, c.kind, coalesce(c.kind_confidence,'none'),
               e.direction, coalesce(nullif(i.label,''), case when e.direction='self' then '我' else '身份未确认' end),
               e.body, coalesce(e.sent_at,''), e.position, coalesce(e.message_key,''), i.id,
               coalesce(cp.avatar_path, p.avatar_path, '')
        from context_events e
        join identities i on i.id=e.author
        join conversations c on c.id=e.room
        left join people p on p.id=i.person
        left join contact_profiles cp on cp.person_id=p.id
        where i.person=? and coalesce(i.manual_state,'normal')!='manual_unassigned'
    """
    args_own = [pid]
    if room_filter is not None:
        q_own += " and e.room=?"
        args_own.append(room_filter)
    for r in db.execute(q_own, args_own).fetchall():
        seen_eids.add(r[0])
        entries.append({
            'event_id': r[0],
            'room_id': r[1],
            'room_title': r[2],
            'room_kind': r[3],
            'room_kind_confidence': r[4],
            'direction': r[5],
            'sender_label': r[6],
            'body': r[7],
            'sent_at': r[8],
            'position': r[9],
            'message_key': r[10],
            'identity_id': r[11],
            'avatar_path': r[12],
            'entry_kind': 'self_message' if detail['kind'] == 'self' else 'contact_message',
            'entry_label': '本人发言' if detail['kind'] == 'self' else '对方发言',
            'relation_evidence': 'identity_link',
            'relation_source': 'identity',
        })

    # 2) Verified active related self replies (live-checked against current identities.person!)
    if detail['kind'] != 'self':
        rel_labels = {
            'direct_peer_reply': '本人私聊回复',
            'quote': '本人群内引用',
            'mention': '本人群内@提及',
        }
        q_rel = """
            select e.id, e.room, c.title, c.kind, coalesce(c.kind_confidence,'none'),
                   e.direction, '我', e.body, coalesce(e.sent_at,''), e.position,
                   coalesce(e.message_key,''), r.relation_type, r.evidence, coalesce(r.source,'auto')
            from message_relations r
            join context_events e on e.id=r.event_id
            join conversations c on c.id=e.room
            where coalesce(r.active,1)=1
              and e.direction='self'
              and r.relation_type in ('direct_peer_reply','quote','mention')
              and (
                    (coalesce(r.source,'auto')='manual' and r.target_person_id=?)
                 or (
                      coalesce(r.source,'auto')='auto'
                      and r.target_person_id=?
                      and r.target_identity_id is not null
                      and exists (
                          select 1 from identities ti
                          where ti.id=r.target_identity_id
                            and ti.person=?
                            and coalesce(ti.manual_state,'normal')!='manual_unassigned'
                      )
                    )
                  )
        """
        args_rel = [pid, pid, pid]
        if room_filter is not None:
            q_rel += " and e.room=?"
            args_rel.append(room_filter)
        for r in db.execute(q_rel, args_rel).fetchall():
            if r[0] in seen_eids:
                continue
            seen_eids.add(r[0])
            entries.append({
                'event_id': r[0],
                'room_id': r[1],
                'room_title': r[2],
                'room_kind': r[3],
                'room_kind_confidence': r[4],
                'direction': r[5],
                'sender_label': r[6],
                'body': r[7],
                'sent_at': r[8],
                'position': r[9],
                'message_key': r[10],
                'identity_id': None,
                'avatar_path': '',
                'entry_kind': r[11],
                'entry_label': rel_labels.get(r[11], r[11]),
                'relation_evidence': r[12],
                'relation_source': r[13],
            })

    # 3) Strict in-room sorting by (position IS NULL, position, event_id)
    by_room = {}
    for e in entries:
        by_room.setdefault(e['room_id'], []).append(e)
    for rid, rlist in by_room.items():
        rlist.sort(key=lambda x: (x['position'] is None, x['position'] if x['position'] is not None else 0, x['event_id']))
        for idx, item in enumerate(rlist):
            item['_in_room_rank'] = idx
            item['_parsed_dt'] = _parse_full_sent_at(item['sent_at'])

    # 4) Cross-room organization:
    #    - Single room: strict in-room position order.
    #    - Multiple rooms where EVERY entry has a verified full date+time sent_at: merge chronologically
    #      using a monotonic k-way merge so in-room position order can NEVER be violated!
    #    - Multiple rooms with missing/bare-HH:MM times: group cleanly by room (never fabricate cross-room order!).
    if len(by_room) <= 1:
        ordered = next(iter(by_room.values()), [])
        ordering_mode = 'in_room_position'
        for item in ordered:
            item['time_certainty'] = 'exact' if item['_parsed_dt'] else 'in_room_position_only'
            item['group_label'] = item['room_title']
    else:
        all_dated = all(item['_parsed_dt'] is not None for rlist in by_room.values() for item in rlist)
        if all_dated:
            # Monotonic k-way merge across rooms: preserves strict in-room position order at every step!
            cursors = {rid: 0 for rid in by_room}
            ordered = []
            while True:
                best_rid = None
                best_key = None
                for rid, rlist in by_room.items():
                    c = cursors[rid]
                    if c >= len(rlist):
                        continue
                    it = rlist[c]
                    k = (it['_parsed_dt'], rid, c)
                    if best_key is None or k < best_key:
                        best_key = k
                        best_rid = rid
                if best_rid is None:
                    break
                it = by_room[best_rid][cursors[best_rid]]
                it['time_certainty'] = 'exact'
                it['group_label'] = it['_parsed_dt'].strftime('%Y-%m-%d')
                ordered.append(it)
                cursors[best_rid] += 1
            ordering_mode = 'cross_room_verified_time'
        else:
            # Cross-room absolute timing uncertain -> group explicitly by room, oldest/lowest room_id first
            def _room_sort_key(rid):
                rlist = by_room[rid]
                dts = [x['_parsed_dt'] for x in rlist if x['_parsed_dt'] is not None]
                return (0 if dts else 1, max(dts) if dts else datetime.min, rid)

            ordered = []
            for rid in sorted(by_room.keys(), key=_room_sort_key):
                for it in by_room[rid]:
                    it['time_certainty'] = 'exact' if it['_parsed_dt'] else 'room_grouped_uncertain_time'
                    it['group_label'] = f"会话分组：{it['room_title']}"
                    ordered.append(it)
            ordering_mode = 'room_grouped_by_position'

    for it in ordered:
        it.pop('_in_room_rank', None)
        it.pop('_parsed_dt', None)

    total_count = len(ordered)
    lim = max(1, int(limit))
    off = max(0, int(offset))
    end = max(0, total_count - off)
    start = max(0, end - lim)
    page = ordered[start:end]
    return {
        'detail': detail,
        'timeline': page,
        'pagination': {
            'total_count': total_count,
            'loaded_count': len(page),
            'offset': off,
            'limit': lim,
            'has_more': start > 0,
            'next_offset': off + len(page),
            'ordering_mode': ordering_mode,
        },
    }


def list_conversations(db, search='', kind_filter='all'):
    """Phase 3 Round 2: Structured conversation list for workbench Conversations View."""
    install(db)
    kw = str(search or '').strip().lower()
    out = []
    for rid, title, kind, kconf, kevid in db.execute(
        "select id, title, kind, coalesce(kind_confidence,'none'), coalesce(kind_evidence,'') from conversations order by id desc"
    ).fetchall():
        mcnt = db.execute("select count(*) from context_events where room=?", (rid,)).fetchone()[0]
        last = db.execute(
            """select e.id, e.direction, e.body, coalesce(e.sent_at,''),
                      coalesce(nullif(i.label,''), case when e.direction='self' then '我' else '身份未确认' end),
                      e.position
               from context_events e left join identities i on i.id=e.author
               where e.room=? order by (e.position is null), e.position desc, e.id desc limit 1""",
            (rid,),
        ).fetchone()
        members = [
            r[0] for r in db.execute(
                """select distinct coalesce(nullif(cp.remark_name,''), nullif(p.display_name,''), i.label)
                   from identities i left join people p on p.id=i.person left join contact_profiles cp on cp.person_id=p.id
                   where i.room=? and i.sender_type!='self' and coalesce(i.label,'') not in ('','身份未确认')""",
                (rid,),
            ).fetchall()
        ]
        # Primary peer person_id & avatar_path for direct/suspected_direct chats
        peer_pid = None
        peer_avatar = ''
        if kind in ('direct', 'suspected_direct'):
            prow = db.execute(
                """select distinct i.person, coalesce(cp.avatar_path, p.avatar_path, '')
                   from identities i left join people p on p.id=i.person left join contact_profiles cp on cp.person_id=p.id
                   where i.room=? and i.sender_type!='self' and i.person is not null
                     and coalesce(i.manual_state,'normal')!='manual_unassigned'
                   limit 2""",
                (rid,),
            ).fetchall()
            if len(prow) == 1:
                peer_pid, peer_avatar = prow[0][0], prow[0][1]
        org = ''
        rm = db.execute("select value from sync_state where key=?", (f'room_meta:{rid}',)).fetchone()
        if rm and rm[0]:
            try:
                org = str(json.loads(rm[0]).get('organization') or '')
            except (ValueError, TypeError):
                pass
        gap_cnt = db.execute("select count(*) from sync_gaps where room=? and state!='resolved'", (rid,)).fetchone()[0] if db.execute("select 1 from sqlite_master where type='table' and name='sync_gaps'").fetchone() else 0
        rev_cnt = db.execute("select count(*) from event_review r join events e on e.id=r.event_id where e.room=? and r.kind in ('sequence_review','control_review','manual_review')", (rid,)).fetchone()[0] if db.execute("select 1 from sqlite_master where type='table' and name='event_review'").fetchone() else 0
        item = {
            'room_id': rid,
            'title': title,
            'kind': kind,
            'kind_confidence': kconf,
            'kind_evidence': kevid,
            'organization': org,
            'message_count': mcnt,
            'latest_event_id': last[0] if last else 0,
            'latest_direction': last[1] if last else '',
            'latest_body': last[2] if last else '',
            'latest_time': last[3] if last else '',
            'latest_sender': last[4] if last else '',
            'tail_position': last[5] if last else None,
            'peer_person_id': peer_pid,
            'avatar_path': peer_avatar,
            'members': members,
            'active_gaps': gap_cnt,
            'review_count': rev_cnt,
        }
        if kind_filter == 'group' and kind != 'group':
            continue
        elif kind_filter == 'direct' and kind not in ('direct', 'suspected_direct'):
            continue
        elif kind_filter == 'review' and not (gap_cnt > 0 or rev_cnt > 0 or kind == 'suspected_direct'):
            continue
        if kw:
            hay = ' '.join([title, org, item['latest_body'], ' '.join(members)]).lower()
            if kw not in hay:
                continue
        out.append(item)
    out.sort(key=lambda x: (-x['latest_event_id'], -x['room_id']))
    # P0: Disambiguate duplicate room titles cleanly while keeping room_id as primary identity
    title_counts = {}
    for item in out:
        title_counts[item['title']] = title_counts.get(item['title'], 0) + 1
    for item in out:
        dup = title_counts.get(item['title'], 1) > 1
        item['duplicate_title'] = dup
        if dup:
            ktag = '群聊' if item['kind'] == 'group' else ('私聊' if item['kind'] == 'direct' else ('疑似私聊' if item['kind'] == 'suspected_direct' else '会话'))
            hint_org = f" · {item['organization']}" if item['organization'] else ''
            item['display_title'] = f"{item['title']}（#{item['room_id']} {ktag}{hint_org}）"
        else:
            item['display_title'] = item['title']
    return out


def get_room_timeline(db, room_title=None, room_id=None, limit=80, before_position=None,
                      around_event_id=None, after_position=None,
                      filter_person_id=None, filter_identity_id=None):
    """Phase 3 Round 2 (P0-02 + P0 room_id isolation + P0 unique member filter + P1 filtered upward pagination)."""
    install(db)
    if room_id is not None:
        crow = db.execute("select id, title, kind, coalesce(kind_confidence,'none'), coalesce(kind_evidence,'') from conversations where id=?", (int(room_id),)).fetchone()
    elif room_title:
        crow = db.execute("select id, title, kind, coalesce(kind_confidence,'none'), coalesce(kind_evidence,'') from conversations where source_key=? or title=? limit 2", (room_title, room_title)).fetchall()
        crow = crow[0] if len(crow)==1 else None
    else:
        return None
    if not crow:
        return None
    rid, title, kind, kconf, kevid = crow
    org = ''
    rm = db.execute("select value from sync_state where key=?", (f'room_meta:{rid}',)).fetchone()
    if rm and rm[0]:
        try:
            org = str(json.loads(rm[0]).get('organization') or '')
        except (ValueError, TypeError):
            pass
    hv_row = db.execute("select value from sync_state where key='history_version'").fetchone()
    history_version = hv_row[0] if hv_row else ''

    rel_map = {}
    for eid, rtype, tname, tpid, ev_str in db.execute(
        "select event_id, relation_type, coalesce(target_name,''), target_person_id, evidence from message_relations where room=? and coalesce(active,1)=1",
        (rid,),
    ).fetchall():
        rel_map.setdefault(eid, []).append({'type': rtype, 'target_name': tname, 'target_person_id': tpid, 'evidence': ev_str})

    # P0 + P1: Optional SQL-level member filter by unique person_id or identity_id (NEVER by plain display name!)
    filter_sql = ''
    filter_params = []
    if filter_person_id is not None:
        filter_sql = (
            " and e.author in (select id from identities where room=? and person=?"
            " and coalesce(manual_state,'normal')!='manual_unassigned')"
        )
        filter_params = [rid, int(filter_person_id)]
    elif filter_identity_id is not None:
        filter_sql = " and e.author=?"
        filter_params = [int(filter_identity_id)]

    room_total_count = db.execute("select count(*) from context_events where room=? and position is not null", (rid,)).fetchone()[0]
    total_count = db.execute(
        "select count(*) from context_events e where e.room=? and e.position is not null" + filter_sql,
        [rid] + filter_params,
    ).fetchone()[0]

    # Authoritative room-level tail (always unfiltered so room new-message alerts work accurately!)
    tail_row = db.execute(
        "select id, position, coalesce(message_key,'') from context_events where room=? and position is not null order by position desc, id desc limit 1",
        (rid,),
    ).fetchone()
    tail_eid = tail_row[0] if tail_row else None
    tail_pos = tail_row[1] if tail_row else None
    tail_mkey = tail_row[2] if tail_row else ''

    newer_tail_count = 0
    if after_position is not None:
        newer_tail_count = db.execute(
            "select count(*) from context_events e where e.room=? and e.position is not null and e.position>?" + filter_sql,
            [rid, int(after_position)] + filter_params,
        ).fetchone()[0]

    lim = max(1, int(limit))
    base_select = """
        select e.id, e.position, e.direction, e.body, coalesce(e.sent_at,''), coalesce(e.message_key,''),
               i.id, coalesce(i.label,''), coalesce(i.sender_type,'unknown'),
               case when coalesce(i.manual_state,'normal')='manual_unassigned' then NULL else i.person end as active_person,
               coalesce(cp.remark_name,''), coalesce(p.display_name,''), coalesce(p.identity_status,'unverified'),
               coalesce(cp.avatar_path, p.avatar_path, '')
        from context_events e
        left join identities i on i.id=e.author
        left join people p on p.id=(case when coalesce(i.manual_state,'normal')='manual_unassigned' then NULL else i.person end)
        left join contact_profiles cp on cp.person_id=p.id
        where e.room=? and e.position is not null
    """ + filter_sql

    rows = []
    if around_event_id is not None:
        trow = db.execute("select position from context_events where room=? and id=?", (rid, int(around_event_id))).fetchone()
        if trow and trow[0] is not None:
            tpos = trow[0]
            half_older = max(10, lim // 2)
            older = db.execute(
                base_select + " and e.position<=? order by e.position desc, e.id desc limit ?",
                [rid] + filter_params + [tpos, half_older],
            ).fetchall()[::-1]
            rem = max(1, lim - len(older))
            newer = db.execute(
                base_select + " and e.position>? order by e.position asc, e.id asc limit ?",
                [rid] + filter_params + [tpos, rem],
            ).fetchall()
            rows = older + newer
        else:
            rows = db.execute(
                base_select + " order by e.position desc, e.id desc limit ?",
                [rid] + filter_params + [lim],
            ).fetchall()[::-1]
    elif before_position is not None:
        rows = db.execute(
            base_select + " and e.position<? order by e.position desc, e.id desc limit ?",
            [rid] + filter_params + [int(before_position), lim],
        ).fetchall()[::-1]
    else:
        rows = db.execute(
            base_select + " order by e.position desc, e.id desc limit ?",
            [rid] + filter_params + [lim],
        ).fetchall()[::-1]

    events = []
    for r in rows:
        disp = '我' if r[2] == 'self' else (r[10] or r[11] or r[7] or '身份未确认')
        events.append({
            'event_id': r[0],
            'position': r[1],
            'direction': r[2],
            'body': r[3],
            'sent_at': r[4],
            'message_key': r[5],
            'identity_id': r[6],
            'label': r[7],
            'sender_type': r[8],
            'person_id': r[9],
            'sender_display': disp,
            'identity_status': r[12],
            'avatar_path': r[13],
            'relations': rel_map.get(r[0], []),
        })

    min_pos = events[0]['position'] if events else None
    max_pos = events[-1]['position'] if events else None
    has_more_older = bool(
        min_pos is not None
        and db.execute(
            "select 1 from context_events e where e.room=? and e.position is not null and e.position<?" + filter_sql + " limit 1",
            [rid, min_pos] + filter_params,
        ).fetchone()
    )
    has_more_newer = bool(
        max_pos is not None
        and db.execute(
            "select 1 from context_events e where e.room=? and e.position is not null and e.position>?" + filter_sql + " limit 1",
            [rid, max_pos] + filter_params,
        ).fetchone()
    )

    # P0: Unique member filter list (keyed by person_id or identity_id; disambiguated if 2+ members share same display name!)
    raw_fmembers = db.execute(
        """select i.id,
                  case when coalesce(i.manual_state,'normal')='manual_unassigned' then NULL else i.person end as active_person,
                  coalesce(nullif(cp.remark_name,''), nullif(p.display_name,''), nullif(i.label,''), '身份未确认') as disp,
                  coalesce(i.label,''), coalesce(i.avatar_hash,''), coalesce(p.stable_user_id, i.stable_user_id, ''),
                  coalesce(nullif(cp.organization,''), p.organization, i.organization, ''),
                  count(e.id) as mcnt
           from context_events e
           join identities i on i.id=e.author
           left join people p on p.id=(case when coalesce(i.manual_state,'normal')='manual_unassigned' then NULL else i.person end)
           left join contact_profiles cp on cp.person_id=p.id
           where e.room=? and e.direction!='self' and e.position is not null
           group by coalesce(active_person, -i.id)
           order by mcnt desc, i.id asc""",
        (rid,),
    ).fetchall()
    name_freq = {}
    for fm in raw_fmembers:
        nm = normalize_name(fm[2])
        name_freq[nm] = name_freq.get(nm, 0) + 1
    filter_members = []
    for iid, pid, disp, lbl, ahash, suid, morg, mcnt in raw_fmembers:
        nm = normalize_name(disp)
        dup_name = name_freq.get(nm, 1) > 1
        if dup_name:
            tag_parts = []
            if morg:
                tag_parts.append(morg)
            if suid:
                tag_parts.append(f"ID:{suid[-6:]}")
            elif ahash:
                tag_parts.append(f"头像:{ahash[:6]}")
            tag_parts.append(f"#{pid}" if pid is not None else f"#身份{iid}")
            menu_title = f"{disp}（{' · '.join(tag_parts)}）"
        else:
            menu_title = disp
        filter_members.append({
            'filter_key': f'p:{pid}' if pid is not None else f'i:{iid}',
            'person_id': pid,
            'identity_id': iid,
            'display_name': disp,
            'menu_title': menu_title,
            'duplicate_name': dup_name,
            'message_count': mcnt,
        })

    # Active room members for right-side collapsible inspector
    room_members = []
    seen_mp = set()
    for pid, disp_name, rel_t, st, avp in db.execute(
        """select distinct p.id, coalesce(nullif(cp.remark_name,''), nullif(p.display_name,''), p.name),
                  coalesce(cp.relation_type,'未确认联系人'), p.identity_status, coalesce(cp.avatar_path, p.avatar_path, '')
           from identities i
           join people p on p.id=i.person
           left join contact_profiles cp on cp.person_id=p.id
           where i.room=? and i.sender_type!='self' and coalesce(i.manual_state,'normal')!='manual_unassigned'
             and p.identity_status!='merged'
           order by p.id""",
        (rid,),
    ).fetchall():
        if pid in seen_mp:
            continue
        seen_mp.add(pid)
        room_members.append({
            'person_id': pid,
            'display_name': disp_name,
            'relation_type': rel_t,
            'identity_status': st,
            'avatar_path': avp,
        })
    peer_pid = room_members[0]['person_id'] if (kind in ('direct', 'suspected_direct') and len(room_members) == 1) else None

    return {
        'room': {
            'room_id': rid,
            'title': title,
            'kind': kind,
            'kind_confidence': kconf,
            'kind_evidence': kevid,
            'organization': org,
            'peer_person_id': peer_pid,
            'members': room_members,
            'filter_members': filter_members,
        },
        'events': events,
        'pagination': {
            'total_count': total_count,
            'room_total_count': room_total_count,
            'loaded_count': len(events),
            'min_position': min_pos,
            'max_position': max_pos,
            'tail_position': tail_pos,
            'tail_event_id': tail_eid,
            'tail_message_key': tail_mkey,
            'has_more_older': has_more_older,
            'has_more_newer': has_more_newer,
            'newer_tail_count': newer_tail_count,
            'history_version': history_version,
            'filtered': bool(filter_person_id is not None or filter_identity_id is not None),
        },
    }


def get_panel_state(db, search='', filter_mode='all', person_id=None, ops_limit=60):
    """P1: Single read-only bundled payload for ContactsPanelController (replaces 5 sequential Python spawns!)."""
    install(db)
    contacts_list = list_contacts(db, search=search, filter_mode=filter_mode)
    unassigned_list = list_unassigned_identities(db)
    cands = list_candidates(db, refresh=False)
    ops = list_operations(db, limit=ops_limit)
    sel_pid = int(person_id) if person_id is not None else (contacts_list[0]['person_id'] if contacts_list else None)
    detail = get_contact_detail(db, sel_pid, message_limit=20) if sel_pid is not None else None
    return {
        'ok': True,
        'contacts': contacts_list,
        'unassigned': unassigned_list,
        'candidates': cands,
        'operations': ops,
        'detail': detail,
        'my_org': get_my_organization(db),
    }


def flag_event_review(db, event_id, kind='manual_review', reason='user_flagged_in_workbench'):
    """Mark an event for manual review without deleting or mutating the original event."""
    install(db)
    ev = db.execute("select id, room from events where id=?", (int(event_id),)).fetchone()
    if not ev:
        raise ValueError(f'事件 #{event_id} 不存在')
    with db:
        db.execute(
            """create table if not exists event_review(
                event_id integer primary key references events(id),
                kind text not null,
                reason text,
                created_at text default current_timestamp
            )"""
        )
        db.execute(
            "insert or replace into event_review(event_id,kind,reason,created_at) values(?,?,?,current_timestamp)",
            (int(event_id), str(kind or 'manual_review'), str(reason or 'user_flagged')),
        )
        _bump_history(db, 'review')
    return {'event_id': int(event_id), 'room_id': ev[1], 'kind': kind, 'reason': reason}


def _open_db(path, read_only=False):
    return _cfg.open_unified_db(path, readonly=read_only, timeout=(3.0 if read_only else 5.0))


def main():
    ap = argparse.ArgumentParser(description='信笺助手联系人管理 CLI（供工作台与脚本调用）')
    ap.add_argument('--db', required=True)
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_list = sub.add_parser('list')
    p_list.add_argument('--search', default='')
    p_list.add_argument('--filter', default='all')

    p_det = sub.add_parser('detail')
    p_det.add_argument('--person', type=int, required=True)
    p_det.add_argument('--limit', type=int, default=40)

    p_upd = sub.add_parser('update')
    p_upd.add_argument('--person', type=int, required=True)
    p_upd.add_argument('--remark', default=None)
    p_upd.add_argument('--org', default=None)
    p_upd.add_argument('--dept', default=None)
    p_upd.add_argument('--title', default=None)
    p_upd.add_argument('--relation', default=None)
    p_upd.add_argument('--tags', default=None)
    p_upd.add_argument('--notes', default=None)
    p_upd.add_argument('--starred', default=None)

    sub.add_parser('candidates')

    p_m = sub.add_parser('merge')
    p_m.add_argument('--source', type=int, required=True)
    p_m.add_argument('--target', type=int, required=True)
    p_m.add_argument('--evidence', default='user_manual_merge')

    p_r = sub.add_parser('reject')
    p_r.add_argument('--a', type=int, required=True)
    p_r.add_argument('--b', type=int, required=True)
    p_r.add_argument('--reason', default='user_rejected_merge')

    p_s = sub.add_parser('split')
    p_s.add_argument('--identity', type=int, required=True)
    p_s.add_argument('--mode', choices=('new_person', 'move_to_person', 'unassign'), default='new_person')
    p_s.add_argument('--target', type=int, default=None)
    p_s.add_argument('--name', default=None)
    p_s.add_argument('--reason', default='user_split')

    p_u = sub.add_parser('undo')
    p_u.add_argument('--op', type=int, required=True)

    p_ra = sub.add_parser('restore-auto')
    p_ra.add_argument('--identity', type=int, required=True)
    p_ra.add_argument('--reason', default='user_restore_auto_link')

    p_cu = sub.add_parser('correct-uid')
    p_cu.add_argument('--identity', type=int, required=True)
    p_cu.add_argument('--uid', required=True)
    p_cu.add_argument('--reason', required=True)

    p_ops = sub.add_parser('ops')
    p_ops.add_argument('--limit', type=int, default=50)

    p_un = sub.add_parser('unassigned')
    p_un.add_argument('--manual-only', action='store_true')

    p_ct = sub.add_parser('contact-timeline')
    p_ct.add_argument('--person', type=int, required=True)
    p_ct.add_argument('--room', type=int, default=None)
    p_ct.add_argument('--limit', type=int, default=80)
    p_ct.add_argument('--offset', type=int, default=0)

    p_rm = sub.add_parser('rooms')
    p_rm.add_argument('--search', default='')
    p_rm.add_argument('--kind', default='all')

    p_rt = sub.add_parser('room-timeline')
    p_rt.add_argument('--room-id', type=int, default=None)
    p_rt.add_argument('--room-title', default=None)
    p_rt.add_argument('--limit', type=int, default=80)
    p_rt.add_argument('--before-position', type=int, default=None)
    p_rt.add_argument('--around-event', type=int, default=None)
    p_rt.add_argument('--after-position', type=int, default=None)
    p_rt.add_argument('--filter-person', type=int, default=None)
    p_rt.add_argument('--filter-identity', type=int, default=None)

    p_ps = sub.add_parser('panel-state')
    p_ps.add_argument('--search', default='')
    p_ps.add_argument('--filter', default='all')
    p_ps.add_argument('--person', type=int, default=None)

    p_fr = sub.add_parser('flag-review')
    p_fr.add_argument('--event', type=int, required=True)
    p_fr.add_argument('--kind', default='manual_review')
    p_fr.add_argument('--reason', default='user_flagged_in_workbench')

    p_org = sub.add_parser('my-org')
    p_org.add_argument('--set', dest='org_val', default=None)

    sub.add_parser('audit')

    args = ap.parse_args()
    ro_cmds = {'list', 'detail', 'ops', 'unassigned', 'contact-timeline', 'rooms', 'room-timeline', 'panel-state'}
    use_ro = (args.cmd in ro_cmds) or (args.cmd == 'my-org' and args.org_val is None)
    # P1 #6: Enforce multi-account read-only archive / unverified write protection on mutating CLI ops!
    if not use_ro:
        try:
            import account_guard as _aguard
            import account_registry as _areg
            import account_storage as _astor
            _dbp = Path(args.db).resolve()
            _probe = _open_db(args.db, read_only=True)
            try:
                _has_meta = _probe.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_db_metadata'"
                ).fetchone()
                if _has_meta:
                    _mrow = _probe.execute(
                        'SELECT account_uuid, coalesce(readonly_archive, 0) FROM account_db_metadata WHERE id=1'
                    ).fetchone()
                    if _mrow and _areg.is_valid_account_uuid(_mrow[0]):
                        _auid = str(_mrow[0]).strip().lower()
                        _db_meta = {'readonly_archive': bool(_mrow[1])}
                        _root = _astor._infer_base_root_for_db(_dbp)
                        _rec = _areg.get_account(_auid, base_root=_root) if _root else None
                        _aguard.assert_write_permitted(_rec, db_meta=_db_meta, allow_during_global_stop=False, base_root=_root)
            finally:
                _probe.close()
        except Exception as _wexc:
            if type(_wexc).__name__ in ('AccountReadOnlyError', 'AccountNotOperableError', 'AccountOwnershipMismatchError'):
                print(json.dumps({'ok': False, 'error_code': type(_wexc).__name__, 'error': str(_wexc)}, ensure_ascii=False))
                sys.exit(1)
    # Only use strict read-only open when schema is already at SCHEMA_VERSION
    db = None
    if use_ro:
        try:
            ro_db = _open_db(args.db, read_only=True)
            row = ro_db.execute("select value from sync_state where key='contacts_schema_v'").fetchone()
            if row and row[0] == SCHEMA_VERSION:
                db = ro_db
            else:
                ro_db.close()
        except sqlite3.Error:
            db = None
    if db is None:
        db = _open_db(args.db, read_only=False)
    try:
        if args.cmd == 'list':
            res = {'ok': True, 'contacts': list_contacts(db, search=args.search, filter_mode=args.filter), 'my_org': get_my_organization(db)}
        elif args.cmd == 'detail':
            d = get_contact_detail(db, args.person, message_limit=args.limit)
            res = {'ok': d is not None, 'detail': d}
        elif args.cmd == 'panel-state':
            res = get_panel_state(db, search=args.search, filter_mode=args.filter, person_id=args.person)
        elif args.cmd == 'update':
            st = None if args.starred is None else (args.starred.lower() in ('1', 'true', 'yes'))
            d = update_contact_profile(
                db, args.person,
                remark_name=args.remark, organization=args.org, department=args.dept,
                job_title=args.title, relation_type=args.relation, tags=args.tags,
                notes=args.notes, is_starred=st,
            )
            res = {'ok': True, 'detail': d}
        elif args.cmd == 'candidates':
            res = {'ok': True, 'candidates': list_candidates(db)}
        elif args.cmd == 'merge':
            res = {'ok': True, 'result': merge_people(db, args.source, args.target, evidence=args.evidence, actor='user')}
        elif args.cmd == 'reject':
            res = {'ok': True, 'result': reject_candidate(db, args.a, args.b, reason=args.reason)}
        elif args.cmd == 'split':
            res = {'ok': True, 'result': split_identity(db, args.identity, mode=args.mode, target_person_id=args.target, new_name=args.name, reason=args.reason)}
        elif args.cmd == 'undo':
            res = {'ok': True, 'result': undo_operation(db, args.op)}
        elif args.cmd == 'restore-auto':
            res = {'ok': True, 'result': restore_auto_link(db, args.identity, reason=args.reason)}
        elif args.cmd == 'correct-uid':
            res = {'ok': True, 'result': correct_identity_stable_uid(db, args.identity, args.uid, reason=args.reason)}
        elif args.cmd == 'ops':
            res = {'ok': True, 'operations': list_operations(db, limit=args.limit)}
        elif args.cmd == 'unassigned':
            res = {'ok': True, 'unassigned': list_unassigned_identities(db, manual_only=args.manual_only)}
        elif args.cmd == 'contact-timeline':
            tl = get_contact_timeline(db, args.person, room_id=args.room, limit=args.limit, offset=args.offset)
            res = {'ok': tl is not None, **(tl or {'error': '联系人不存在'})}
        elif args.cmd == 'rooms':
            res = {'ok': True, 'rooms': list_conversations(db, search=args.search, kind_filter=args.kind)}
        elif args.cmd == 'room-timeline':
            rt = get_room_timeline(
                db, room_title=args.room_title, room_id=args.room_id, limit=args.limit,
                before_position=args.before_position, around_event_id=args.around_event,
                after_position=args.after_position,
                filter_person_id=args.filter_person, filter_identity_id=args.filter_identity,
            )
            res = {'ok': rt is not None, **(rt or {'error': '会话不存在'})}
        elif args.cmd == 'flag-review':
            res = {'ok': True, 'result': flag_event_review(db, args.event, kind=args.kind, reason=args.reason)}
        elif args.cmd == 'my-org':
            if args.org_val is not None:
                val = set_my_organization(db, args.org_val)
                res = {'ok': True, 'my_org': val}
            else:
                res = {'ok': True, 'my_org': get_my_organization(db)}
        elif args.cmd == 'audit':
            res = {'ok': True, 'audit': audit_summary(db)}
        print(json.dumps(res, ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=False))
        sys.exit(1)
    finally:
        db.close()


if __name__ == '__main__':
    main()
