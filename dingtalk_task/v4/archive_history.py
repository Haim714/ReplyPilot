import os, sqlite3, tempfile, time, subprocess
import config as rp_config
from pathlib import Path
from history_walk import stable,run
from sync import Timeline

def save(root,room,rows):
    if not root.is_dir():raise SystemExit('数据盘 不可用，未写入')
    dest=Path(tempfile.mkdtemp(prefix=time.strftime('%Y%m%d-%H%M%S-'),dir=root))/'历史.sqlite3'
    t=Timeline(dest)
    t.ingest(room,rows,'history')
    return dest,t

def collect(root):
    import chat_walk
    start=chat_walk.stable()
    dest,t=save(root,start[0],start[1])
    restored=chat_walk.collect(t,start)
    t.db.close()
    with sqlite3.connect(dest.as_uri()+'?mode=ro',uri=True) as db:
        print('重开核对：总计、向前补入、可触发回复',db.execute('select count(*),sum(position<0),sum(eligible) from events').fetchone(),'原位一致',restored)
    print('存档位置',dest)

if __name__=='__main__':
    os.umask(0o077)
    root=rp_config.DB_ROOT
    if not root.parent.is_dir():raise SystemExit('请连接 数据盘')
    root.mkdir(exist_ok=True)
    subprocess.run(['open','-b','com.alibaba.DingTalkMac'],check=True);time.sleep(1)
    collect(root)
