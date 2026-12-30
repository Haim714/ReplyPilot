from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch
from unified import Store,sync_view
from test_account_fixture import TEST_ACCOUNT_UUID, TEST_ACCOUNT_UUID_B
import chat_walk
class Driver:
    movement=staticmethod(chat_walk.movement)
    def __init__(self):self.start=8;self.moves=0
    def stable(self,room='A'):
        return [room,[[None,'other','test',str(i),None] for i in range(self.start,self.start+5)],list(range(0,250,50)),None]
    def call(self,delta,title):
        self.moves+=1;self.start+=-1 if delta=='-12' else 1
with TemporaryDirectory() as tmp,patch('unified.time.sleep'):
    d=Driver();root=Path(tmp);s=Store(root,'one',account_id=TEST_ACCOUNT_UUID);assert sync_view(s,d.stable(),d,9);assert s.stats('A')==(9,0) and d.start==8 and d.moves==8
    s.close();s=Store(root,'one',account_id=TEST_ACCOUNT_UUID);assert not s.put('A',d.stable()[1]);d.start+=1
    for _ in range(10):assert sync_view(s,d.stable(),d,20)
    assert s.stats('A')==(10,0) and d.moves==8
    assert [r[0] for r in s.db.execute('select body from events order by position')]==list(map(str,range(4,14)))
    s.put('B',d.stable()[1]);assert s.stats('B')==(5,0) and s.stats('A')==(10,0)
    d.start=50;s.put('A',d.stable()[1]);assert s.stats('A')==(10,1)
    assert s.db.execute('select sum(eligible) from events').fetchone()==(0,);s.close()
    s=Store(root,'two',account_id=TEST_ACCOUNT_UUID_B);assert s.stats('A')==(0,0);s.close();print('PASS unified, auto, restart, delta, room/profile, pending')
