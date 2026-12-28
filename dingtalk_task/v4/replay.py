import sqlite3,json
from pathlib import Path
from sync import Timeline

class Replay:
    def __init__(self, local):
        self.q=sqlite3.connect(local)
        self.q.execute('CREATE TABLE IF NOT EXISTS spool(id INTEGER PRIMARY KEY, batch TEXT)')

    def stage(self,room,rows,mode):
        if mode not in ('bottom','history','unknown') or not rows:return
        with self.q:
            self.q.execute('insert into spool(batch) values(?)',(json.dumps([room,rows,mode]),))

    def drain(self,target):
        if not Path(target).is_file():return False
        t=Timeline(target)
        try:
            for i,batch in self.q.execute('select id,batch from spool order by id').fetchall():
                room,rows,mode=json.loads(batch)
                t.bottom=None
                t.ingest(room,rows,mode)
                with self.q:self.q.execute('delete from spool where id=?',(i,))
        finally:t.db.close()
        return True
