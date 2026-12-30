import json,subprocess,tempfile,sys
from pathlib import Path
from sync import Timeline
from test_account_fixture import TEST_ACCOUNT_UUID
from collections import Counter

def check(ok):
    if not ok:raise RuntimeError('归属或去重不一致')

def verify(room,rows):
    with tempfile.TemporaryDirectory() as d:
        path=Path(d)/'test.db'; t=Timeline(path,account_id=TEST_ACCOUNT_UUID)
        for i in range(10):check(not t.ingest(room,rows,'history'))
        t.db.close();t=Timeline(path,account_id=TEST_ACCOUNT_UUID)
        stored=t.db.execute("select direction,coalesce(label,case when direction='other' then '身份未确认' else '' end),body,eligible from events left join identities on identities.id=events.author order by position").fetchall()
        check(stored==[(r[1],r[2],r[3],0) for r in rows]);t.db.close()
    counts=Counter('本人' if r[1]=='self' else '未知' if r[2] in ('','身份未确认',room) else '机器人标记' if any(s in r[2] for s in ('机器人','AI小钉','智能群助手')) else '其他具名' for r in rows)
    print('重开归属一致',len(rows),dict(counts),'不同外部标签',len({r[2] for r in rows if r[1]=='other' and r[2] not in ('','身份未确认',room)}))

if __name__=='__main__':
    print('模拟')
    verify('sample',[(None,'self','','收到',None)]+[(None,'other',n,'收到',None) for n in ('甲','AI小钉','乙','乙','机器人B','甲','身份未确认')])
    t=Timeline(':memory:',account_id=TEST_ACCOUNT_UUID);initial=[('1','other','甲','测试',None),('2','self','','测试',None)]
    check(not t.ingest('sample',initial,'bottom'));check(not t.ingest('sample',initial+[('3','other','AI小钉','测试',None),('4','other','机器人B','测试',None)],'bottom'))
    print('模拟机器人新增无候选')
    if '--live' in sys.argv:
        base=None
        for _ in range(3):
            p=subprocess.run([str(Path(__file__).resolve().with_name('probe3'))],capture_output=True,timeout=15)
            if p.returncode:raise SystemExit('读取失败 '+str(p.returncode))
            room,rows,mode=json.loads(p.stdout)
            if base is not None and base!=(room,rows):raise SystemExit('页面变化')
            base=room,rows
        print('真实同屏三次一致');verify(room,rows)
