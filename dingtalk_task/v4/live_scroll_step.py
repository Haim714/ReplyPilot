import sys,json,subprocess
from pathlib import Path
from sync import Timeline

HERE=Path(__file__).resolve().parent
STATE=Path('/tmp/live_scroll_state')
DB=STATE/'scroll.db'
BASE=STATE/'baseline.json'

def read():
    raw=subprocess.run([str(HERE/'probe3')],capture_output=True,timeout=25)
    if raw.returncode:
        print((raw.stderr.decode(errors='replace').strip() or '读取失败'),raw.returncode)
        raise SystemExit(raw.returncode)
    if raw.stderr:print(raw.stderr.decode(errors='replace').strip())
    return json.loads(raw.stdout)

def show(t,rows,mode):
    forward=t.db.execute('select count(*) from events where position<0').fetchone()[0]
    stored=t.db.execute('select count(*) from events').fetchone()[0]
    pending=t.db.execute('select count(*) from pending').fetchone()[0]
    print('position',mode,'rows',len(rows),'self',sum(r[1]=='self' for r in rows),'other',sum(r[1]=='other' for r in rows),'stored',stored,'forward',forward,'pending',pending)

stage=sys.argv[1] if len(sys.argv)>1 else 'baseline'

if stage=='baseline':
    STATE.mkdir(exist_ok=True)
    for p in (DB,BASE):
        if p.exists():p.unlink()
    t=Timeline(DB)
    room,rows,mode=read()
    t.ingest(room,rows,mode)
    BASE.write_text(json.dumps({'room':room,'rows':rows}))
    print('=== 基线（首屏/底部）===')
    show(t,rows,mode)
elif stage=='scroll':
    t=Timeline(DB)
    base=json.loads(BASE.read_text())
    room,rows,mode=read()
    if room!=base['room']:raise SystemExit('会话变化，请停留在同一聊天窗口')
    added=[r for r in rows if r not in base['rows']]
    t.ingest(room,rows,mode)
    print('=== 上翻后 ===')
    print('与首屏相比新出现的可见消息:',len(added))
    for r in added[:8]:print('  +',r[1],r[2],repr(r[3])[:60])
    show(t,rows,mode)
elif stage=='bottom':
    t=Timeline(DB)
    base=json.loads(BASE.read_text())
    room,rows,mode=read()
    if room!=base['room']:raise SystemExit('会话变化，请停留在同一聊天窗口')
    print('=== 回到底部 ===')
    print('与首屏一致:',rows==base['rows'])
    t.ingest(room,rows,mode)
    show(t,rows,mode)
else:
    raise SystemExit('用法: live_scroll_step.py baseline|scroll|bottom')
