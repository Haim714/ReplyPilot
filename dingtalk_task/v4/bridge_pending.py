"""在用户空闲且钉钉已在前台时，用已验证的滚轮方案上翻寻找桥接记录，随后回到原位置。"""
import json,os,subprocess,time
from pathlib import Path
from unified import Store,ROOT
from chat_walk import movement

from config import PROFILE
import config as _cfg
HERE=Path(__file__).resolve().parent
SCROLL=HERE/'chat_scroll'
IDLE=HERE/'idle_seconds'
LOCK=_cfg.scroll_lock_file(create_dir=False)

def raw(args,title=''):
    t0=time.monotonic()
    r=subprocess.run([str(SCROLL),*args],input=title.encode(),capture_output=True,timeout=15)
    return r.returncode,r.stdout,time.monotonic()

def stable(room=None):
    prev=None
    for _ in range(5):
        rc,out,_=raw([])
        if rc:raise SystemExit('钉钉不在前台、窗口不可用或放弃操作（code '+str(rc)+'）')
        cur=json.loads(out)
        if room is not None and cur[0]!=room:raise SystemExit('会话已变化，停止')
        if cur==prev and cur[1]:return cur
        prev=cur;time.sleep(.2)
    raise SystemExit('页面不稳定')

def idle():
    if not IDLE.exists():return 0.0
    r=subprocess.run([str(IDLE)],capture_output=True,text=True,timeout=5)
    try:return float(r.stdout.strip())
    except ValueError:return 0.0

def mark():
    """最新输入事件（可能是本脚本自身合成的滚轮）对应的单调时刻，用作空闲基准。"""
    return time.monotonic()-idle()

def user_active_since(t_event):
    """基准之后若出现新的输入，系统空闲时长会明显小于按基准推算的时长。"""
    elapsed=time.monotonic()-t_event
    if elapsed<0.7:return False
    return idle()<elapsed-0.45

def _meta(view):
    m=view[4] if len(view)>4 and isinstance(view[4],dict) else {}
    return m.get('sender_evidence'),m.get('room_meta')

def main():
    os.umask(0o077)
    if not ROOT.is_dir():raise SystemExit('数据盘 不可用')
    room=stable()[0]
    s=Store(ROOT,PROFILE)
    steps=0;moves=0;base=None;locked=False
    try:
        base=stable(room);ev0,rm0=_meta(base);s.put(room,base[1],evidence=ev0,mode='history',room_meta=rm0)
        before=s.stats(room)
        if not before[1]:
            print('当前会话无待定位批次 已保存=%d 待定位=0'%before[0],flush=True);return
        if idle()<1.2:
            print('检测到用户正在操作，未执行上翻',flush=True);return
        LOCK.write_text(str(os.getpid()));locked=True
        time.sleep(.35)
        t_event=mark()
        while steps<6:
            if user_active_since(t_event):
                print('检测到用户操作，停止上翻',flush=True);break
            cur=stable(room)
            rc,_,_=raw(['-12'],room)
            if rc:raise SystemExit('上翻被窗口守卫拒绝 code '+str(rc))
            t_event=mark()
            time.sleep(.38);now=stable(room)
            if now==cur:
                time.sleep(.45);now=stable(room)
                if now==cur:break
            moves+=1
            if movement(cur,now)!=1:
                time.sleep(.65);now=stable(room)
                if now==cur:break
                if movement(cur,now)!=1:
                    print('未确认向上翻页，停止',flush=True);break
            steps+=1
            ev,rm=_meta(now)
            s.put(room,now[1],evidence=ev,mode='history_up',room_meta=rm)
            LOCK.touch()
            t_event=mark()
            if not s.stats(room)[1]:break
        restore=moves;tries=0
        while restore>0 and tries<moves*2+2:
            if user_active_since(t_event):
                print('检测到用户操作，停止回滚',flush=True);break
            cur=stable(room)
            if cur==base:break
            rc,_,_=raw(['12'],room)
            if rc:raise SystemExit('回滚被窗口守卫拒绝 code '+str(rc))
            t_event=mark();tries+=1
            time.sleep(.42);now=stable(room)
            if now!=cur:
                ev,rm=_meta(now)
                s.put(room,now[1],evidence=ev,mode='history_down',room_meta=rm)
                LOCK.touch()
                t_event=mark()
                restore-=1
        restored=stable(room)==base
        after=s.stats(room)
        print('上翻',steps,'已保存',before[0],'->',after[0],'待定位',before[1],'->',after[1],'原位恢复',restored,flush=True)
    finally:
        if locked:
            try:LOCK.unlink()
            except FileNotFoundError:pass
        s.close()

if __name__=='__main__':main()
