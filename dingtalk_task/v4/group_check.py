from sync import Timeline
import subprocess,json,collections,sys
from pathlib import Path
p=Path(__file__).resolve().with_name('probe3.test' if '--trial' in sys.argv else 'probe3')
t=Timeline(':memory:');first=None
for i in range(3):
    res=subprocess.run([str(p)],capture_output=True,timeout=20,check=True)
    room,rows,mode=json.loads(res.stdout)
    if first is None:first=(room,rows)
    if first!=(room,rows):raise SystemExit('window changed')
    t.ingest(room,rows,mode)
    senders=collections.Counter(r[2] for r in rows if r[1]=='other')
    mine=len(rows)-sum(senders.values());unknown=sum(senders.pop(x,0) for x in ('身份未确认','',room))
    print('rows',len(rows),'self',mine,'unknown',unknown,'counts',sorted(senders.values()),'position',mode)
assert t.db.execute('select count(*),sum(eligible) from events').fetchone()==(len(rows),0)
print('stable no duplicates, disabled')
