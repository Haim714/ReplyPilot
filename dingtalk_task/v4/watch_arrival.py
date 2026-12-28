import time,sqlite3,os
from config import PROFILE
from unified import Store,ROOT
import chat_walk

def check():
    os.umask(0o077);s=Store(ROOT,PROFILE);room,rows,*_=chat_walk.stable();s.put(room,rows);start=s.stats(room);observed=0
    try:
        for _ in range(8):
            time.sleep(.8);page=chat_walk.stable(room)[1];s.put(room,page);new=s.stats(room)
            for k in range(min(len(rows),len(page)),1,-1):
                if rows[-k:]==page[:k]:
                    if len(page)>k and new[0]-start[0]==len(page)-k and not new[1]:observed+=sum(r[1]=='other' for r in page[k:])
                    break
            rows=page;start=new
        with sqlite3.connect(s.path.as_uri()+'?mode=ro',uri=True) as db:
            print('polls 8 incoming append',observed,'total pending',start,'check',db.execute('pragma integrity_check').fetchone())
    finally:s.close()
if __name__=='__main__':check()
