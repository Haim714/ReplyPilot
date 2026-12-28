"""工作台展示适配：旧库证据保留，统一库为准，展示层去重并按会话顺序合并。"""
from pathlib import Path
import sqlite3, hashlib, os, re, json

from config import LEGACY_DB, db_path
from unified import Store
from sync import norm

DEFAULT_LEGACY = Path(LEGACY_DB)


def parse_line(line):
    s = str(line or '').strip()
    sender = ''
    if s.startswith('我：'):
        direction, body = 'self', s[2:]
    elif s.startswith('对方：'):
        direction = 'other'
        body = s[3:]
        sep = body.find('：')
        if 0 <= sep < 40:
            sender, body = body[:sep], body[sep + 1:]
    else:
        direction, body = 'unknown', s
    compact = ''.join(norm(body).split())
    return direction, sender, compact


def key_of(room, line):
    direction, sender, body = parse_line(line)
    return (''.join(str(room or '').split()), direction, sender, body)


def _new_lines(db):
    sql = """select e.id,c.title,
             case e.direction when 'self' then '我：' else '对方：'||coalesce(nullif(i.label,''),'身份未确认')||'：' end||e.body,
             e.captured_at,e.position,c.source_key
             from canonical_events e join conversations c on c.id=e.room left join identities i on i.id=e.author
             where e.position is not null order by e.room,e.position,e.id"""
    return db.execute(sql).fetchall()


def rebuild_dedupe(db):
    """逐条比对旧库与统一库；重复只做映射，不删除任何原始记录。"""
    with db:
        db.execute('''create table if not exists desk_dedupe(
            legacy_id integer,event_id integer,room text not null,classification text not null,
            score real,reason text,created_at text default current_timestamp,primary key(legacy_id,event_id))''')
        db.execute('delete from desk_dedupe')
        legacy = db.execute('select id,room,line from desk_legacy order by id').fetchall()
        new = _new_lines(db)
        old_groups, new_groups, rooms = {}, {}, {}
        for lid, room, line in legacy:
            k = key_of(room, line)
            old_groups.setdefault(k, []).append(lid)
            rooms.setdefault(k[0], set()).add(lid)
        for eid, room, line, _stamp, _pos, source_key in new:
            k = key_of(room, line)
            new_groups.setdefault(k, []).append(eid)
            rooms.setdefault(k[0], set())
        counts = {'duplicate': 0, 'suspect': 0, 'independent': 0, 'unconfirmed': 0}
        matched_legacy = set()
        for k, eids in new_groups.items():
            olds = old_groups.get(k, [])
            for idx, eid in enumerate(eids):
                if idx < len(olds):
                    lid = olds[idx]
                    db.execute("insert or replace into desk_dedupe(legacy_id,event_id,room,classification,score,reason) values(?,?,?,?,?,?)",
                               (lid, eid, k[0] or '', 'duplicate', 1.0, 'same_room_direction_sender_body_occurrence'))
                    matched_legacy.add(lid); counts['duplicate'] += 1
        # 同正文但发送人/方向不一致只标疑似，不隐藏，避免同名或连续同文被错误合并。
        for k, eids in new_groups.items():
            if k in old_groups:continue
            loose=[(lid,ok) for ok,ids in old_groups.items() if ok[0]==k[0] and ok[3] and ok[3]==k[3] for lid in ids if lid not in matched_legacy]
            for (lid,_ok),eid in zip(loose,eids):
                db.execute("insert or replace into desk_dedupe(legacy_id,event_id,room,classification,score,reason) values(?,?,?,?,?,?)",
                           (lid,eid,k[0] or '', 'suspect', 0.55, 'same_room_body_different_identity'))
                matched_legacy.add(lid); counts['suspect'] += 1
        counts['independent'] = len(new) - counts['duplicate'] - counts['suspect']
        counts['unconfirmed'] = sum(1 for _lid,_room,line in legacy if not key_of(_room,line)[3] and _lid not in matched_legacy)
        db.execute("insert or replace into sync_state(key,value) values('desk_dedupe_stats',?)",(json.dumps(counts,ensure_ascii=False),))
    return counts


def rebuild_view(db):
    base = db.execute('select coalesce(max(id),0) from desk_legacy').fetchone()[0]
    with db:
        db.execute('drop view if exists desk_history')
        db.execute(f'''create view desk_history as
          select id,room,line,saved_at,'legacy' as source,'shown' as dedupe_status,id as sort_key from desk_legacy
           where id not in (select legacy_id from desk_dedupe where classification='duplicate' and event_id is not null)
          union all
          select {base}+row_number() over(order by e.room,e.position,e.id),c.title,
            case e.direction when 'self' then '我：' else '对方：'||coalesce(nullif(i.label,''),'身份未确认')||'：' end||e.body,
            e.captured_at,'event',coalesce((select kind from event_review where event_id=e.id),'shown'),{base}+row_number() over(order by e.room,e.position,e.id)
          from canonical_events e join conversations c on c.id=e.room left join identities i on i.id=e.author
          where e.position is not null''')


def prepare(root, legacy=None, rebuild=True):
    legacy = Path(legacy) if legacy else DEFAULT_LEGACY
    store = Store(root, '个人')
    db = store.db
    try:
        with db:
            db.execute('create table if not exists desk_legacy(id integer primary key,room text not null,line text not null,saved_at text)')
            if legacy.is_file():
                src = sqlite3.connect(legacy.resolve().as_uri() + '?mode=ro', uri=True)
                try:
                    db.executemany('insert or ignore into desk_legacy values(?,?,?,?)',
                                   src.execute('select id,room,line,saved_at from messages'))
                finally:
                    src.close()
        if rebuild:
            rebuild_dedupe(db)
            rebuild_view(db)
            db.execute("insert or replace into sync_state(key,value) values('history_version',strftime('%Y%m%d%H%M%S','now')||'-desk')")
            db.commit()
        return store.path
    finally:
        store.close()


def stats(path=None):
    p = Path(path) if path else db_path()
    db = sqlite3.connect('file:' + str(p) + '?mode=ro', uri=True)
    try:
        out = {}
        for table in ('desk_legacy', 'events', 'desk_dedupe', 'desk_history'):
            out[table] = db.execute('select count(*) from ' + table).fetchone()[0]
        row = db.execute("select value from sync_state where key='desk_dedupe_stats'").fetchone()
        out['classification'] = json.loads(row[0]) if row else None
        return out
    finally:
        db.close()


if __name__ == '__main__':
    os.umask(0o077)
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        old = root / 'old.db'
        db = sqlite3.connect(old)
        db.executescript("create table messages(id integer primary key,room,line,saved_at);"
                         "insert into messages values(1,'A','历史',null);"
                         "insert into messages values(2,'A','对方：甲：重复',null);")
        db.close()
        prepare(root, old)
        t = Store(root, '个人')
        t.put('A', [[None, 'self', '', '一', None], [None, 'other', '甲', '重复', None]])
        prepare(root, old)
        lines = [r[2] for r in t.db.execute('select id,room,line from desk_history order by id')]
        assert lines == ['历史', '我：一', '对方：甲：重复'], lines
        assert stats(t.path)['classification']['duplicate'] == 1
        t.close()
        print('adapter dedupe pass')
