from replay import Replay,Timeline,Path
from tempfile import TemporaryDirectory
with TemporaryDirectory() as tmp:
    disk=Path(tmp)/'ext.db';local=Path(tmp)/'queue.db'
    t=Timeline(disk)
    a=(None,'other','甲','收到',None);b=(None,'other','乙','收到',None);c=(None,'self','','周三',None)
    for _ in range(10):assert not t.ingest('群',[a,a,b,c],'bottom')
    assert not t.ingest('群',[a,a],'history')
    assert t.db.execute('select count(*) from events').fetchone()==(4,)
    t.db.close();off=disk.rename(disk.with_suffix('.offline'))
    q=Replay(local);q.stage('群',[b,c,a],'bottom');assert not q.drain(disk);q.q.close()
    off.rename(disk);q=Replay(local);assert q.drain(disk);q.stage('群',[b,c,a],'bottom');q.drain(disk)
    t=Timeline(disk);assert t.db.execute('select count(*),sum(eligible) from events').fetchone()==(5,0)
    print('PASS: no ID / repetitions / two authors / offline queue / restart / replay')
