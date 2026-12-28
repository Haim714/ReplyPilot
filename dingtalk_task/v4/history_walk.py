import subprocess,json,time
from pathlib import Path
from sync import Timeline

step=str(Path(__file__).with_name('history_step').resolve())
def run(*args,title=''):
    p=subprocess.run([step,*args],input=title.encode(),capture_output=True,timeout=15)
    if p.returncode: raise SystemExit('stop: window guard or read error '+str(p.returncode))
    return p.stdout

def stable(title=None):
    prev=None
    for _ in range(4):
        room,rows,y=json.loads(run())
        if title is not None and room!=title:raise SystemExit('room changed')
        if rows and prev==(room,rows,y):return prev
        prev=room,rows,y
        time.sleep(.18)
    raise SystemExit('unstable view')

def walk():
    t=Timeline(':memory:');room,base,ys=stable();t.ingest(room,base,'history')
    print('baseline',len(base));before=base,ys;steps=[];stale=0
    for amount in (-120,-180,-180,-180,-180):
        run(str(amount),title=room);time.sleep(.45)
        _,page,y=stable(room)
        if (page,y)==before:
            stale+=1
            if stale==2:break
            continue
        stale=0;steps.append(amount);before=page,y
        assert not t.ingest(room,page,'history')
        n=t.db.execute('select count(*) from events where position<0').fetchone()[0]
        pending=t.db.execute('select count(*) from pending').fetchone()[0]
        print('moved',len(page),'older',n,'pending',pending)
        if pending or n>=5:break
    for amount in reversed(steps):
        run(str(-amount),title=room);time.sleep(.45)
        _,page,y=stable(room);assert not t.ingest(room,page,'history')
        if (page,y)==(base,ys):break
    _,page,y=stable(room)
    print('moves',len(steps),'initial rows restored',base==page,'geometry restored',ys==y,'total/eligible',t.db.execute('select count(*),sum(eligible) from events').fetchone(),'pending',t.db.execute('select count(*) from pending').fetchone()[0])
if __name__=='__main__':walk()
