import sys,json,subprocess,tempfile
from pathlib import Path
from sync import Timeline
with tempfile.TemporaryDirectory() as temp:
    t=Timeline(Path(temp)/'check.db')
    initial=None
    for i in range(3 if "--static" in sys.argv else 5):
        if i==3:input('同一聊天向上滚半屏，保留至少三条重叠消息，回终端按回车：')
        if i==4:input('回到该聊天底部，再回终端按回车：')
        try:
            raw=subprocess.run([str(Path(__file__).resolve().with_name('probe3'))],capture_output=True,timeout=20)
        except subprocess.TimeoutExpired:
            raise SystemExit('钉钉窗口读取超时')
        if raw.returncode:
            print(raw.stderr.decode(errors='replace').strip() or '读取失败',raw.returncode)
            raise SystemExit(raw.returncode)
        room,rows,mode=json.loads(raw.stdout)
        if raw.stderr:print(raw.stderr.decode(errors="replace").strip())
        if initial is None:initial=room
        if room!=initial:raise SystemExit('会话变化，结束本次测试')
        if i==0:baseline=rows
        if i==3 and rows==baseline:print("未检测到页面变化，无法验证上翻")
        if i==4:print("返回后与首屏一致：",rows==baseline)
        t.ingest(room,rows,mode)
        print('向前补入',t.db.execute('select count(*) from events where position<0').fetchone()[0],'条')
        print('position',mode,'rows',len(rows),'self',sum(r[1]=='self' for r in rows),'other',sum(r[1]=='other' for r in rows),'stored',t.db.execute('select count(*) from events').fetchone()[0],'pending',t.db.execute('select count(*) from pending').fetchone()[0])
