from sync import Timeline
from tempfile import TemporaryDirectory
from pathlib import Path
from test_account_fixture import TEST_ACCOUNT_UUID
with TemporaryDirectory() as td:
    path=Path(td)/'sim.db'
    t=Timeline(path,account_id=TEST_ACCOUNT_UUID)
    def page(a,b):return [(str(i),'other','甲','收到',None) for i in range(a,b+1)]
    for mode,a,b in [('bottom',8,12),('history',4,9),('bottom',8,12)]+[('bottom',8,12)]*10:
        assert not t.ingest('A',page(a,b),mode)
    assert list(t.db.execute('select message_key from events order by position'))==[(str(i),) for i in range(4,13)]
    assert not t.ingest('A',page(1,2),'history')
    assert t.db.execute('select count(*) from pending').fetchone()==(1,)
    t.db.close();t=Timeline(path,account_id=TEST_ACCOUNT_UUID)
    assert not t.ingest('A',page(9,13),'bottom')
    assert t.ingest('A',page(10,14),'bottom')==['14']
    assert not t.ingest('B',page(10,14),'bottom')
    assert not t.ingest('B',[('14','other','甲','收到',None),('15','self','','你好',None)],'bottom')
    assert not t.ingest('B',page(16,17),'notification')
    print('PASS: 4–12, 10 polls, pending, restart, candidate, room switch, self, notification')
