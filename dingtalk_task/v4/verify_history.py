from sync import Timeline
from tempfile import TemporaryDirectory
from pathlib import Path
from test_account_fixture import TEST_ACCOUNT_UUID
with TemporaryDirectory() as tmp:
    path=Path(tmp)/'test.db'
    def page(a,b):return [(None,'self' if i%2 else 'other','','消息'+str(i),None) for i in range(a,b+1)]
    t=Timeline(path,account_id=TEST_ACCOUNT_UUID)
    for _ in range(3):assert not t.ingest('A',page(8,15),'unknown')
    assert t.db.execute('select count(*) from events').fetchone()==(8,)
    t.db.close();t=Timeline(path,account_id=TEST_ACCOUNT_UUID)
    for a,b in [(1,5),(4,9),(8,15)]:assert not t.ingest('A',page(a,b),'unknown')
    assert list(t.db.execute('select body,eligible from events order by position'))==[(r[3],0) for r in page(1,15)]
    assert not t.db.execute('select * from pending').fetchall()
    t.ingest('A',page(15,18),'unknown')
    assert t.db.execute('select count(*) from pending').fetchone()==(1,)
    print('PASS unknown / restart / bridge / order / single anchor blocked')
