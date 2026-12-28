from pathlib import Path
from contextlib import closing
import sqlite3


def parse(line):
    if line.startswith('我：'):
        return 'self', '', line[2:]
    if line.startswith('对方：'):
        label, sep, body = line[3:].partition('：')
        if sep:
            return 'other', label, body
    return 'unknown', '', line


def migrate(source, target):
    with closing(sqlite3.connect(Path(source).resolve().as_uri()+'?mode=ro', uri=True)) as old:
        old.execute('BEGIN')
        rows = old.execute('SELECT id,room,line,saved_at FROM messages ORDER BY id')
        Path(target).touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(target)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            db.executescript('BEGIN;\n'+Path(__file__).with_name('schema.sql').read_text())
            rooms = {}
            for key, title, raw, stamp in rows:
                if title not in rooms:
                    rooms[title] = db.execute('INSERT INTO conversations(title) VALUES(?)',(title,)).lastrowid
                room = rooms[title]
                direction, label, body = parse(raw)
                author = None
                if label and label != '身份未确认':
                    author = db.execute('INSERT INTO identities(room,label) VALUES(?,?)',(room,label)).lastrowid
                db.execute('INSERT INTO events(legacy_id,room,author,direction,body,raw_line,captured_at,source) VALUES(?,?,?,?,?,?,?,?)',(key,room,author,direction,body,raw,stamp,'legacy'))
            if db.execute('PRAGMA foreign_key_check').fetchall() or db.execute('PRAGMA integrity_check').fetchone()!=('ok',):
                raise ValueError('integrity')
            if db.execute('SELECT count(*) FROM events').fetchone()!=old.execute('SELECT count(*) FROM messages').fetchone():
                raise ValueError('count')
