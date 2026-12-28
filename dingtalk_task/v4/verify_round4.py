from sync import Timeline
from evidence import audit
from discover_sessions import discover, reconcile_discovery
from verify_round3 import payload_table, block_items
import sqlite3


def run():
    t=Timeline(':memory:');db=t.db
    def row(n):return [None,'other','身份未确认',f'item-{n}',None]
    page=[row(i) for i in range(8)]
    t.ingest('R',page,'history')
    assert db.execute('select count(author) from events').fetchone()==(0,)
    t.ingest('R',page[4:]+page[:4],'history')
    assert db.execute('select count(*) from events').fetchone()==(8,)
    assert db.execute('select count(*) from pending').fetchone()==(1,)
    assert db.execute('select count(*) from capture_links').fetchone()==(8,)
    db.execute("insert into conversations(title,source_key,kind) values('张三','张三','direct')")
    t.ingest('张三',page,'history')
    assert db.execute('select count(distinct author),count(author) from events where room=2').fetchone()==(1,8)
    t.ingest('群',page+page,'history')
    with db:audit(db)
    assert db.execute("select count(*) from event_review where kind='sequence_review'").fetchone()==(8,)
    assert db.execute('select count(*) from context_events where room=3').fetchone()==(8,)
    assert db.execute('select count(*) from canonical_events where room=3').fetchone()==(16,)
    db.execute("update event_review set kind='duplicate'")
    assert db.execute('select count(*) from canonical_events where room=3').fetchone()==(8,)
    db.execute("update event_review set kind='cleared'")
    assert db.execute('select count(*) from context_events where room=3').fetchone()==(16,)
    try:
        db.execute("insert into events(room,direction,source,body,raw_line) values(1,'other','snapshot','x','x')")
    except sqlite3.IntegrityError:pass
    else:raise AssertionError('desktop bypass')
    discover(db,payload_table(block_items('新会话','新来信',100)),'session_list')
    t.ingest('新会话',[[None,'other','乙','新来信',None]],'history')
    assert reconcile_discovery(db)==1
    assert db.execute('select count(*) from discovery_messages m join events e on m.linked_event_id=e.id where e.room=m.room_id').fetchone()==(1,)
    t.ingest('时间',[[None,'time','','昨天 11:00',None],row(1),[None,'time','','昨天 11:02',None],row(1)],'history')
    assert db.execute('select count(distinct sent_at) from events where room=5').fetchone()==(2,)
    assert not db.execute('pragma foreign_key_check').fetchall()
    z=Timeline(':memory:');z.ingest('李华',page,'history')
    assert z.db.execute('select count(*) from contact_memory').fetchone()==(0,)
    z.db.execute("update conversations set kind='direct'")
    z.backfill_direct(1);z.backfill_direct(1)
    assert z.db.execute('select count(*),count(distinct person) from contact_memory').fetchone()==(8,1)
    assert z.db.execute('select count(*) from attribution_history').fetchone()==(8,)
    print('PASS sequence quarantine, evidence, direct/group, legacy guard, preview rebind, timestamp by row')


if __name__=='__main__':run()
