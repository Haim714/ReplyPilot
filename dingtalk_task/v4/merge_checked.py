from config import PROFILE
from unified import Store, ROOT
import sqlite3,os,datetime
from pathlib import Path
os.umask(0o077)
backup=ROOT.parent/'工作台备份'/datetime.datetime.now().strftime('%Y%m%d-%H%M%S');backup.mkdir(parents=True)
def ro(p):
    src=sqlite3.connect(p.as_uri()+'?mode=ro',uri=True)
    if src.execute('pragma integrity_check').fetchone()!=('ok',):raise RuntimeError('integrity')
    return src
for i,p in enumerate(list(ROOT.glob('统一历史-*.sqlite3'))+list((ROOT.parent/'工作台').glob('*.sqlite3'))):
    src=ro(p);dest=sqlite3.connect(backup/(str(i)+'-'+p.name));src.backup(dest);dest.close();src.close()
store=Store(ROOT,PROFILE);db=store.db
files=list(ROOT.glob('*/历史.sqlite3'));print('source count',len(files))
for p in sorted(files):
    src=ro(p)
    for rid,room in src.execute('select id,title from conversations'):
        rows=src.execute("select message_key,direction,coalesce(label,''),body,sent_at from events left join identities on author=identities.id where events.room=? order by position",(rid,)).fetchall()
        if rows:store.put(room,rows)
        import json
        for batch, in src.execute('select batch from pending where room=?',(rid,)):store.put(room,json.loads(batch))
    src.close()
print('db total/pending',db.execute('select count(*) from events').fetchone(),db.execute('select count(*) from pending').fetchone());store.close();print('backup',backup.name)
