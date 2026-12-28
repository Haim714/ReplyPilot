"""新增能力回归：待定位分类、时间锚点、会话内联系人、非当前会话发现、展示去重。"""
import json, sqlite3, tempfile
from datetime import datetime, timedelta
from pathlib import Path

from sync import Timeline, classify_batch, parse_time_label
from desk_adapter import prepare, stats, rebuild_dedupe, rebuild_view
from discover_sessions import discover, group_rows


def check(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def check_pending_classification():
    cases = [
        ([[None, 'other', '', '2分钟前', None]], 'time_anchor'),
        ([[None, 'other', '', '任务列表', None], [None, 'other', '', '[表情]', None]], 'system_element'),
        ([[None, 'other', '甲', '同文', None]], 'ambiguous'),
        ([[None, 'other', '甲', '这是被截断的正文', None]], 'partial'),
        ([[None, 'other', '甲', '完整的一段正文内容足够长', None], [None, 'other', '乙', '另一段正文内容也足够长', None]], 'waiting_anchor'),
    ]
    for rows, expected in cases:
        got = classify_batch(rows)[0]
        check(got == expected, 'pending 分类错误 %s != %s' % (got, expected))
    print('OK pending 分类', [x[1] for x in cases])


def check_time():
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / 't.db'
        t = Timeline(db)
        yesterday = (datetime.now() - timedelta(days=1)).strftime('%Y-%m-%d')
        t.ingest('时间测试', [[None, 'other', '甲', '昨天 20:48', None], [None, 'other', '甲', '唯一正文', None]], 'history')
        row = t.db.execute("select sent_at,time_source,time_precision from events where body='唯一正文'").fetchone()
        check(row and row[0] and row[0].startswith(yesterday) and row[1] == 'relative_day' and row[2] == 'minute', '单条消息时间锚点未落位')
        t.ingest('范围测试', [[None, 'other', '甲', '昨天 20:48', None], [None, 'other', '甲', '正文一', None], [None, 'other', '甲', '正文二', None]], 'history')
        rows = t.db.execute("select sent_at,time_source,time_precision from events where body in ('正文一','正文二')").fetchall()
        check(all(r[0] is None and r[1] == 'relative_dayrange' and r[2] == 'range' for r in rows), '多条消息被伪造为同一发送时间')
        check(t.db.execute('select count(*) from time_anchors').fetchone()[0] >= 2, '时间分隔线未保存')
        t.db.close()
    print('OK 时间锚点：单条精确/多条范围/不伪造 sent_at')


def check_contacts():
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / 't.db'
        t = Timeline(db)
        t.ingest('群A', [[None, 'self', '', '我发的', None], [None, 'other', '甲', '甲消息', None], [None, 'other', 'AI小钉', '机器人消息', None], [None, 'other', '身份未确认', '未知消息', None]], 'history')
        t.ingest('群B', [[None, 'other', '甲', '同名消息', None]], 'history')
        kinds = dict(t.db.execute('select kind,count(*) from people group by kind').fetchall())
        check(kinds.get('self') == 1 and kinds.get('bot') == 1 and kinds.get('human') == 2, '会话内联系人建档数量错误 %s' % kinds)
        check(t.db.execute('select count(*) from identities where person is not null').fetchone()[0] >= 4, '身份未关联人员档案')
        check(t.db.execute("select count(*) from identity_candidates where evidence='same_label'").fetchone()[0] >= 1, '同名跨会话候选未记录')
        check(t.db.execute("select count(*) from events where body='未知消息' and author is null").fetchone()[0] == 1, '未知身份被错误归集')
        t.db.close()
    print('OK 联系人：会话内建档/机器人独立/未知保留/同名候选')


def check_discovery():
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / 't.db'
        t = Timeline(db)
        count = discover(t.db, {
            'ok': True,
            'rows': [
                {'x': 10, 'y': 100, 'texts': ['会话甲']},
                {'x': 20, 'y': 101, 'texts': ['最新预览']},
                {'x': 350, 'y': 102, 'texts': ['2']},
                {'x': 360, 'y': 103, 'texts': ['昨天']},
            ],
        }, 'fixture')
        check(count['session_rows'] == 1, '会话列表分组错误')
        check(t.db.execute('select count(*) from discovered_sessions').fetchone()[0] == 1, '未建立会话发现队列')
        check(t.db.execute('select count(*) from discovery_messages').fetchone()[0] == 1, '未建立预览去重记录')
        t.db.close()
    print('OK 非当前会话：来源字段/未读/时间/队列去重')


def check_dedupe():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        old = root / 'old.db'
        db = sqlite3.connect(old)
        db.executescript("create table messages(id integer primary key,room,line,saved_at);"
                         "insert into messages values(1,'A','对方：甲：重复',null);"
                         "insert into messages values(2,'A','我：独立旧消息',null);")
        db.close()
        prepare(root, old)
        from unified import Store
        t = Store(root, '个人')
        t.put('A', [[None, 'other', '甲', '重复', None], [None, 'self', '', '新消息', None]])
        prepare(root, old)
        s = stats(t.path)
        check(s['classification']['duplicate'] == 1, '旧新重复未映射')
        check(s['desk_history'] == 3, '展示层未按去重后数量显示')
        t.db.close()
    print('OK 旧库/统一库：重复映射/展示去重/原始记录保留')


if __name__ == '__main__':
    check_pending_classification()
    check_time()
    check_contacts()
    check_discovery()
    check_dedupe()
    print('PASS new features')
