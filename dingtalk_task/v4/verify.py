from tempfile import TemporaryDirectory
from contextlib import closing
from migrate import migrate, Path, sqlite3

samples=[('项目群','对方：张三：收到'),('项目群','对方：李四：收到'),('项目群','我：明天\n上午十点'),('项目群','对方：身份未确认：好的'),('私聊','对方：张三：预算：待确认'),('私聊','旧版未标注')]
with TemporaryDirectory() as tmp:
    a,b=Path(tmp)/'old.db',Path(tmp)/'new.db'
    with closing(sqlite3.connect(a)) as old, old:
        old.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,room TEXT,line TEXT,saved_at TEXT DEFAULT CURRENT_TIMESTAMP)')
        old.executemany('INSERT INTO messages(room,line) VALUES(?,?)',samples)
    initial=a.read_bytes()
    migrate(a,b)
    try: migrate(a,b)
    except FileExistsError: pass
    else: raise AssertionError('overwrite')
    assert initial==a.read_bytes()
    with closing(sqlite3.connect(b)) as db:
        assert db.execute('SELECT title,raw_line FROM events JOIN conversations ON room=conversations.id ORDER BY legacy_id').fetchall()==samples
        assert db.execute('SELECT sum(eligible),count(sent_at),count(position) FROM events').fetchone()==(0,0,0)
        assert db.execute('SELECT count(*) FROM people').fetchone()==(0,)
        assert db.execute('SELECT label FROM identities ORDER BY id').fetchall()==[('张三',),('李四',),('张三',)]
        assert db.execute('SELECT direction FROM events ORDER BY legacy_id').fetchall()==[(x,) for x in ['other','other','self','other','other','unknown']]
        assert db.execute('SELECT body FROM events WHERE legacy_id=5').fetchone()==('预算：待确认',)
        assert not db.execute('pragma foreign_key_check').fetchall()
    with closing(sqlite3.connect(a)) as old:
        assert old.execute('SELECT room,line FROM messages ORDER BY id').fetchall()==samples
print('阶段 1｜模拟库验证通过，待用户验收\n\n6 条导入，6 条重开逐条一致，2 个会话，0 条可触发发送。\n同文不同人、跨会话同名未强行关联、本人多行、匿名与未标注行均保留。\n已拒绝覆盖；旧库字节不变，回读旧库 6 条一致。未接入真实应用。')
