import subprocess,json,time
from pathlib import Path
from sync import Timeline
binary=Path(__file__).resolve().with_name('history_cursor')
def call(*args,title=''):
    r=subprocess.run([binary,*args],input=title.encode(),capture_output=True,timeout=15)
    if r.returncode:raise SystemExit('window guard '+str(r.returncode))
    return r.stdout

def stable(room=None):
    prev=None
    for _ in range(5):
        current=json.loads(call())
        if room is not None and current[0]!=room:raise SystemExit('room changed')
        if current==prev and current[1]:return current
        prev=current;time.sleep(.2)
    raise SystemExit('unstable')

def movement(a,b):
    if a[3]!=None and b[3]!=None and abs(a[3]-b[3])>1e-6:return 1 if a[3]>b[3] else -1
    pairs=[y-x for r,x in zip(a[1],a[2]) for s,y in zip(b[1],b[2]) if r[:4]==s[:4] and sum(q[:4]==r[:4] for q in a[1])==sum(q[:4]==r[:4] for q in b[1])==1]
    if len(pairs)>=2 and max(pairs)-min(pairs)<=5 and abs(min(pairs))>3:return 1 if min(pairs)>0 else -1
    return 0

def collect(t,base):
    room=base[0];t.ingest(room,base[1],'history');before=base;steps=[]
    print('start',len(base[1]),base[3],flush=True)
    for delta in (120,180,180,180):
        if stable(room)!=before:raise SystemExit('view changed')
        call(str(delta),title=room);time.sleep(.6);now=stable(room)
        direction=movement(before,now);print('cursor',now[3],'direction',direction,'same rows',now[1]==before[1],flush=True)
        if now==before:
            if delta==120:continue
            break
        if direction!=1:print('no verified upward motion');return False
        before=now;steps.append(delta);t.ingest(room,now[1],'history')
        if t.db.execute('select count(*) from pending').fetchone()[0]:break
    for delta in reversed(steps):
        if stable(room)!=before:raise SystemExit('view changed')
        call(str(-delta),title=room);time.sleep(.6);now=stable(room)
        if now==base:break
        if movement(before,now)!=-1:break
        before=now
    end=stable(room);print('verified',len(steps),'restored',end==base,'older',t.db.execute('select count(*) from events where position<0').fetchone()[0],'pending',t.db.execute('select count(*) from pending').fetchone()[0],'eligible',t.db.execute('select sum(eligible) from events').fetchone()[0]);return end==base
if __name__=='__main__':collect(Timeline(':memory:'),stable())
