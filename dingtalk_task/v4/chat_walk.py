import re,subprocess,json,time
from pathlib import Path
from sync import Timeline
binary=Path(__file__).resolve().with_name('chat_scroll')
class WindowGuardError(RuntimeError):
    """P0-05: Catchable scroll/window guard exception (NEVER kills background worker via SystemExit!)."""
    def __init__(self, msg, code=None):
        super().__init__(msg)
        self.code = code


def call(*args,title=''):
    for attempt in range(4):
        r=subprocess.run([binary,*args],input=title.encode(),capture_output=True,timeout=15)
        if r.returncode==0:return r.stdout
        # Exit code 8 means user moved mouse or deactivated DingTalk mid-scroll -> yield immediately!
        if r.returncode==8:
            raise WindowGuardError('user_activity_during_scroll_guard_8', code=8)
        if r.returncode in (3,7) and attempt<2:
            time.sleep(.35)
            continue
        raise WindowGuardError('window guard '+str(r.returncode), code=r.returncode)

def stable(room=None):
    prev=None
    for _ in range(5):
        current=json.loads(call())
        if room is not None and current[0]!=room:raise WindowGuardError('room changed')
        if current==prev and current[1]:return current
        prev=current;time.sleep(.2)
    raise WindowGuardError('unstable')

def _key(r):
    s=r[3]
    for x in ('[交互卡片消息]','@AI小钉','全部已读','已送达','未读','任务列表','我的任务','进入项目','AI听记','创建任务','查看详情'):s=s.replace(x,'')
    s=re.sub(r'[0-9]+(秒|分钟|小时|天|周|个月|年)前','',s).replace('刚刚','')
    return (r[1],''.join(s.split()))
def movement(a,b):
    if a[3]!=None and b[3]!=None and abs(a[3]-b[3])>1e-6:return 1 if a[3]>b[3] else -1
    used=set();pairs=[]
    for r,x in zip(a[1],a[2]):
        k=_key(r)
        for j,(s,y) in enumerate(zip(b[1],b[2])):
            if j not in used and _key(s)==k:
                used.add(j);pairs.append(b[2][j]-x);break
    pos=sum(1 for p in pairs if p>5);neg=sum(1 for p in pairs if p<-5)
    if pos>neg:return 1
    if neg>pos:return -1
    return 0

def _meta(view):
    m=view[4] if len(view)>4 and isinstance(view[4],dict) else {}
    return m.get('sender_evidence'),m.get('room_meta')

def collect(t,base):
    room=base[0];before=base;steps=0
    ev0,rm0=_meta(base)
    t.ingest(room,base[1],'history',evidence=ev0,room_meta=rm0)
    print('起始',len(base[1]),flush=True)
    for _ in range(6):
        if stable(room)!=before:raise SystemExit('页面已变动')
        call('-12',title=room);time.sleep(.38);now=stable(room)
        if before==now:break
        # Negative wheel input moves existing bubbles down, increasing their Y.
        if movement(before,now)!=1:print('未确认上翻');return False
        steps+=1;before=now;ev,rm=_meta(now);t.ingest(room,now[1],'history_up',evidence=ev,room_meta=rm)
        older=t.db.execute('select count(*) from events where position<0').fetchone()[0]
        print('上翻',steps,'累计补入',older,flush=True)
        if older>=3 or t.db.execute('select count(*) from pending').fetchone()[0]:break
    for _ in range(steps):
        if stable(room)!=before:raise SystemExit('页面已变动')
        call('12',title=room);time.sleep(.38);now=stable(room)
        if now!=base and movement(before,now)!=-1:break
        ev,rm=_meta(now);t.ingest(room,now[1],'history_down',evidence=ev,room_meta=rm);before=now
        if now==base:break
    restored=stable(room)==base
    print('恢复',restored,'累计/候选',t.db.execute('select count(*),sum(eligible) from events').fetchone(),'待定位',t.db.execute('select count(*) from pending').fetchone()[0])
    return restored
if __name__=='__main__':collect(Timeline(':memory:'),stable())
