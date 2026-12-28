"""Phase 2: offline regressions and optional isolated DingTalk round trip."""
import os,sys,subprocess,sqlite3,tempfile
import config as rp_config
from pathlib import Path
from sync import Timeline

HERE=Path(__file__).resolve().parent

def check(condition,reason):
    if not condition:raise RuntimeError(reason)

def snapshot(t):
    return t.db.execute("select message_key,direction,coalesce(label,''),body,sent_at,position,eligible from events left join identities on author=identities.id order by position").fetchall()

def test(db,live):
    import chat_walk as walk
    t=Timeline(db)
    if live:
        base=walk.stable()
        check(walk.collect(t,base),'未确认返回起始位置')
    else:
        rows=[[None,'other' if i%2 else 'self','甲' if i%2 else '',str(i),None] for i in range(4,13)]
        base=['sample',rows[4:],[],None]
        for page in [base[1],rows[:6],base[1]]:t.ingest(base[0],page,'history')
        check([r[3] for r in snapshot(t)]==[str(i) for i in range(4,13)],'历史顺序不符')
    saved=snapshot(t);n=sum(r[5]<0 for r in saved)
    check(n>0,'没有确认历史补入');check(len(saved)==n+len(base[1]),'出现意外追加')
    check([r[:4] for r in saved[n:]]==[tuple(r[:4]) for r in base[1]],'首屏顺序变化')
    check(not any(r[6] for r in saved),'历史进入回复候选');t.db.close()
    t=Timeline(db)
    try:
        check(snapshot(t)==saved,'重开数据变化')
        for _ in range(10):check(not t.ingest(base[0],base[1],'history'),'重放生成候选')
        check(snapshot(t)==saved,'重放后数据变化')
        check(not t.db.execute('select count(*) from pending').fetchone()[0],'仍有待定位记录')
        check(t.db.execute('pragma integrity_check').fetchone()==('ok',),'完整性异常')
        check(not t.db.execute('pragma foreign_key_check').fetchall(),'关联异常')
        print('真实窗口' if live else '模拟',len(base[1]),'+',n,'=',len(saved),'重开一致，首屏重放10次，零候选、零待定位')
    finally:t.db.close()

if __name__=='__main__':
    os.umask(0o077)
    if not __debug__:raise SystemExit('请用普通模式运行')
    for f in ('verify_history','verify_scroll','verify_sync','check_replay','verify_pending_merge','verify_features','verify_runtime','verify_round3','verify_round4','verify_round5','verify_round6','verify_unified','verify_members'):
        subprocess.run([sys.executable,'-B',f+'.py'],cwd=HERE,check=True)
    with tempfile.TemporaryDirectory() as tmp:test(Path(tmp)/'test.db',False)
    if '--live' in sys.argv:
        root=rp_config.DB_ROOT
        check(root.is_dir(),'外盘存档目录不可用')
        with tempfile.TemporaryDirectory(dir=root,prefix='verify-') as tmp:test(Path(tmp)/'test.db',True)
