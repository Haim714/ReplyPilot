from sync import Timeline

def exercise(rows):
    t=Timeline(':memory:')
    old=[list(r) for r in rows]
    for r in old:r[4]=None
    up=[r.copy() for r in old[:-1]]
    up[0][4]='07-29 11:18'
    prior=[None,'other','test','prior',None]
    for page,mode in [(old,'unknown'),([prior]+up,'history'),(old,'bottom')]+[(old,'bottom')]*10:
        assert not t.ingest('sample',page,mode)
    got=t.db.execute('select body,sent_at,eligible from events order by position').fetchall()
    assert [r[0] for r in got]==[prior[3]]+[r[3] for r in rows]
    assert not any(r[2] for r in got) and got[1][1]==up[0][4]
    assert not t.db.execute('select count(*) from pending').fetchone()[0]
    up[0][4]='07-30 11:18'
    t.ingest('sample',up,'history')
    assert t.db.execute('select count(*) from pending').fetchone()[0]==1
    print('PASS simulated scroll, optional time, conflict isolated')
if __name__=='__main__':
    exercise([[None,'other','test',str(i),None] for i in range(6)])
