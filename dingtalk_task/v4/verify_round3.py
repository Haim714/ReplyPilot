"""第三轮专项整改隔离测试：会话列表几何解析、跨会话同文隔离、同步缺口状态机、兼容性能力拆分。"""
import json, sqlite3, tempfile
from pathlib import Path

from sync import Timeline, norm
from discover_sessions import parse_sessions, discover, reconcile_discovery, stats as discovery_stats
from discover_sessions import clean_preview, _is_time_text
import background_sync as bg
import compatibility as compat


def check(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def text(x, y, w, h, v, r='text'):
    return {'r': r, 'x': float(x), 'y': float(y), 'w': float(w), 'h': float(h), 'v': v}


def payload_table(items, x=147, y=99, w=226, h=4000):
    return {'ok': True, 'containers': [{
        'role': 'AXTable', 'x': x, 'y': y, 'w': w, 'h': h, 'items': items}]}


def block_items(title, preview, y, time_text='', unread='', title_x=210, preview_dy=22, time_x=334, height=21):
    items = [text(title_x, y, min(125, max(40, len(title) * 9)), height, title)]
    if preview:
        items.append(text(title_x, y + preview_dy, min(125, max(40, len(preview) * 9)), height + 1, preview))
    if time_text:
        items.append(text(time_x, y + 3, max(22, len(time_text) * 9), 15, time_text))
    if unread:
        items.append(text(354, y + 4, 14, 14, unread, r='btn'))
    return items


def test_geometry_precision():
    # 不同会话行高（自适应，不依赖固定 18px 分桶）+ 时间/未读徽标/多行预览
    items = []
    items += block_items('会话甲', '甲的最新预览', 100, time_text='00:52', unread='3')
    items += block_items('会话乙', '乙的第二条预览内容', 190, time_text='昨天')  # 行高不同
    items += block_items('会话丙', '丙的预览', 260, time_text='08-28', height=24)
    parsed = parse_sessions(payload_table(items))
    ss = parsed['sessions']
    check(len(ss) == 3, '应识别3个会话，实际 %d' % len(ss))
    got = [(s['title'], s['preview'], s['preview_time'], s['unread']) for s in ss]
    check(got[0] == ('会话甲', '甲的最新预览', '00:52', 3), '会话甲标题/预览/未读错误 %s' % (got[0],))
    check(got[1] == ('会话乙', '乙的第二条预览内容', '昨天', 0), '会话乙标题/预览/时间错误 %s' % (got[1],))
    check(got[2] == ('会话丙', '丙的预览', '08-28', 0), '会话丙标题/预览/时间错误 %s' % (got[2],))
    check(all(s['confidence'] == 'high' for s in ss), '正常行应为高置信')
    check(parsed['diag']['unconfirmed_blocks'] == 0, '不应产生不确定块')
    # 日期格式时间必须从预览中剥离
    check(all(not s['preview'].startswith('08-28') for s in ss), '日期混入预览')
    check(_is_time_text('08-28') and _is_time_text('2026-12-19') and _is_time_text('00:52'), '时间格式漏识别')
    check(not _is_time_text('好的'), '正文误判为时间')
    print('OK 会话列表几何：3/3 标题预览时间未读准确，行高自适应，日期不混入预览')


def test_geometry_edge_cases():
    # 只有时间的块：不确定，不建会话
    only_time = payload_table(block_items('正常会话', '正常预览', 100) + [text(334, 190, 30, 15, '00:52')])
    p = parse_sessions(only_time)
    check(len(p['sessions']) == 1 and p['diag']['unconfirmed_blocks'] == 1, '仅有时间的块应计入不确定 %s' % (p['diag'],))
    # 单行标题无预览仍可发现，但标记 title_only
    p = parse_sessions(payload_table(block_items('正常会话', '正常预览', 100) + [text(210, 190, 60, 21, '仅标题会话')]))
    check(len(p['sessions']) == 2 and p['sessions'][1]['title'] == '仅标题会话' and not p['sessions'][1]['has_preview'], '仅标题会话处理错误 %s' % (p['sessions'],))
    # 重复标题不静默合并为两个会话
    dup = payload_table(block_items('同名会话', '预览一', 100) + block_items('同名会话', '预览二', 180))
    p = parse_sessions(dup)
    check(len(p['sessions']) == 1 and p['diag']['duplicate_titles'] == 1, '重复标题应去重并告警')
    # 工具栏 AXOutline（每行单文本）不抢会话列表
    outline = {'role': 'AXOutline', 'x': -1, 'y': 100, 'w': 142, 'h': 700,
               'rows': [{'x': 0, 'y': 100 + i * 30, 'w': 142, 'h': 28, 'nodes': [text(10, 100 + i * 30, 80, 20, '工具栏%d' % i)]} for i in range(5)]}
    p = parse_sessions({'ok': True, 'containers': [outline, payload_table(block_items('真实会话', '真实预览', 100))['containers'][0]]})
    check(len(p['sessions']) == 1 and p['sessions'][0]['title'] == '真实会话', '工具栏被误当会话列表')
    check(p['diag']['container_roles'] == ['AXOutline', 'AXTable'], '容器角色统计错误')
    # 可用 AXOutline 行（行内含标题+预览）可作为候选
    outline2 = {'role': 'AXOutline', 'x': 0, 'y': 100, 'w': 200, 'h': 500,
                'items': [{'r': 'row', 'x': 0, 'y': 100, 'w': 200, 'h': 50, 'nodes': [text(10, 100, 100, 20, '列表会话'), text(10, 122, 120, 20, '列表预览')]}]}
    p = parse_sessions({'ok': True, 'containers': [outline2]})
    check(len(p['sessions']) == 1 and p['sessions'][0]['title'] == '列表会话' and p['sessions'][0]['preview'] == '列表预览', 'AXOutline 可用行未识别')
    print('OK 会话列表边界：时间块不确定/仅标题/重复标题/工具栏排除/Outline可用行')


def test_cross_session_isolation():
    with tempfile.TemporaryDirectory() as td:
        t = Timeline(Path(td) / 'd.db')
        db = t.db
        t.ingest('张三', [[1, 'other', '张三', '好的', None]], 'history')
        t.ingest('李四', [[2, 'other', '李四', '在吗', None]], 'history')
        t.ingest('群X', [[3, 'other', 'AI小钉', '机器人回复', None]], 'history')
        t.ingest('群Y', [[4, 'other', 'AI小钉', '其他内容', None]], 'history')
        t.ingest('连发', [[5, 'other', '张三', '收到', None], [6, 'other', '张三', '收到', None]], 'history')
        t.ingest('非尾', [[7, 'other', '老王', '旧文', None], [8, 'other', '老王', '新文', None]], 'history')
        t.ingest('多称呼', [[9, 'other', '李四', '好的', None], [10, 'other', '张三', '好的', None]], 'history')
        t.ingest('我发的', [[11, 'other', '张三', '好的', None], [12, 'self', '', '好的', None]], 'history')

        # 1) 李四会话已有自己的尾部；预览“好的”只在张三会话出现 -> 不跨会话关联
        r = discover(db, payload_table(block_items('李四', '好的', 100)), 'session_list', migrate=True)
        m = db.execute("select d.id,d.room_id,m.status,m.linked_event_id,m.reason,m.room_id from discovered_sessions d join discovery_messages m on m.room_hash=d.room_hash where d.title='李四' and d.parse_version>=2").fetchone()
        check(m[2] == 'waiting_sync' and m[3] is None, '跨会话同文被错误关联 %s' % (m,))
        check(m[4] == 'same_body_only_in_other_session_not_linked', '跨会话同文原因错误 %s' % (m[4],))
        check(m[1] == m[5], '会话房间关联不一致')
        # 2) 王五会话不在正式库 -> 仅预览，不关联
        discover(db, payload_table(block_items('王五', '好的', 100)), 'session_list')
        m = db.execute("select m.status,m.linked_event_id,m.reason from discovery_messages m join discovered_sessions d on d.room_hash=m.room_hash where d.title='王五' and m.parse_version>=2").fetchone()
        check(m == ('preview_only', None, 'conversation_not_in_formal_db'), '未入库会话应仅预览 %s' % (m,))
        # 3) 不同会话同机器人回复不互相关联
        discover(db, payload_table(block_items('群Y', '机器人回复', 100)), 'session_list')
        m = db.execute("select m.status,m.linked_event_id,m.reason from discovery_messages m join discovered_sessions d on d.room_hash=m.room_hash where d.title='群Y' and m.parse_version>=2").fetchone()
        check(m[0] == 'waiting_sync' and m[1] is None and m[2] == 'same_body_only_in_other_session_not_linked', '跨会话同机器人回复错误关联 %s' % (m,))
        # 4) 同会话尾部同文（同一人连发）只关联尾部事件
        discover(db, payload_table(block_items('连发', '收到', 100)), 'session_list')
        m = db.execute("select m.status,m.linked_event_id from discovery_messages m join discovered_sessions d on d.room_hash=m.room_hash where d.title='连发' and m.parse_version>=2").fetchone()
        tail = db.execute("select id from events where body='收到' order by position desc,id desc limit 1").fetchone()[0]
        check(m == ('matched', tail), '同会话连发同文应关联尾部 %s' % (m,))
        # 5) 同会话非尾部 -> waiting_sync，不关联旧事件
        discover(db, payload_table(block_items('非尾', '旧文', 100)), 'session_list')
        m = db.execute("select m.status,m.linked_event_id,m.reason from discovery_messages m join discovered_sessions d on d.room_hash=m.room_hash where d.title='非尾' and m.parse_version>=2").fetchone()
        check(m[0] == 'waiting_sync' and m[1] is None and m[2] == 'preview_matches_non_tail_only', '非尾部预览被错误关联 %s' % (m,))
        # 6) 发送人前缀校验：同名正文但发送人不一致 -> ambiguous
        discover(db, payload_table(block_items('多称呼', '对方：李四：好的', 100)), 'session_list')
        m = db.execute("select m.status,m.linked_event_id,m.reason from discovery_messages m join discovered_sessions d on d.room_hash=m.room_hash where d.title='多称呼' and m.parse_version>=2").fetchone()
        check(m[0] == 'ambiguous' and m[1] is None and m[2] == 'preview_sender_mismatch_tail', '发送人前缀不匹配未拦截 %s' % (m,))
        # 7) 方向前缀校验：对方消息 vs 我发出的尾部 -> ambiguous
        discover(db, payload_table(block_items('我发的', '对方：张三：好的', 100)), 'session_list')
        m = db.execute("select m.status,m.linked_event_id,m.reason from discovery_messages m join discovered_sessions d on d.room_hash=m.room_hash where d.title='我发的' and m.parse_version>=2").fetchone()
        check(m[0] == 'ambiguous' and m[1] is None and m[2] == 'preview_direction_mismatch_tail', '方向前缀不匹配未拦截 %s' % (m,))
        # 8) 预览变化联系人不变 + 旧快照标记 superseded + 新事件到达推进 inserted
        discover(db, payload_table(block_items('张三', '好的', 100)), 'session_list')
        before = db.execute("select id,room_id,status from discovered_sessions where title='张三' and parse_version>=2").fetchone()
        check(before[2] == 'matched' and before[1] is not None, '张三预览应匹配尾部')
        t.ingest('张三', [['1', 'other', '张三', '好的', None], ['13', 'other', '张三', '晚上开会', None]], 'history')
        new_id = db.execute("select id from events where body='晚上开会'").fetchone()[0]
        discover(db, payload_table(block_items('张三', '晚上开会', 100)), 'session_list', new_event_ids=[new_id])
        after = db.execute("select id,room_id from discovered_sessions where title='张三' and parse_version>=2").fetchone()
        check(after == before[:2], '预览变化后联系人会话不应改变 %s -> %s' % (before, after))
        m = db.execute("select m.status,m.linked_event_id,m.reason from discovery_messages m join discovered_sessions d on d.room_hash=m.room_hash where d.title='张三' and m.parse_version>=2 order by m.id desc limit 1").fetchone()
        check(m[0] == 'inserted' and m[1] == new_id, '新事件到达未推进 inserted %s' % (m,))
        sup = db.execute("select count(*) from discovery_messages m join discovered_sessions d on d.room_hash=m.room_hash where d.title='张三' and m.parse_version>=2 and m.status='superseded'").fetchone()[0]
        check(sup >= 1, '旧预览快照未标记 superseded')
        # 9) 等待中的预览在新事件入库后由 reconcile_discovery 推进
        discover(db, payload_table(block_items('迟到会话', '尚未同步的消息', 100)), 'session_list')
        t.ingest('迟到会话', [[14, 'other', '小赵', '尚未同步的消息', None]], 'history')
        nid2 = db.execute("select id from events where body='尚未同步的消息'").fetchone()[0]
        rid = db.execute("select id from conversations where source_key='迟到会话'").fetchone()[0]
        # 模拟第二轮发现时该会话尚未在统一库（预览 only），现在入库后建立 room_id 再核对
        db.execute("update discovery_messages set room_id=? where room_hash=(select room_hash from discovered_sessions where title='迟到会话' and parse_version>=2)", (rid,))
        n = reconcile_discovery(db, [nid2])
        check(n >= 1, 'reconcile_discovery 未推进等待记录')
        m = db.execute("select m.status,m.linked_event_id from discovery_messages m join discovered_sessions d on d.room_hash=m.room_hash where d.title='迟到会话' and m.parse_version>=2 order by m.id desc limit 1").fetchone()
        check(m[0] in ('matched', 'inserted') and m[1] == nid2, '等待记录未关联到新事件 %s' % (m,))
        # 10) 统计口径：有效预览=当前快照，不把 superseded 旧快照算进去
        st = discovery_stats(db)
        cur = db.execute("select count(*) from discovered_sessions where parse_version>=2 and preview_hash is not null").fetchone()[0]
        check(st['valid_previews'] == cur, '有效预览统计包含了旧快照 %s vs %s' % (st['valid_previews'], cur))
        check(db.execute("select count(*) from discovery_messages m join events e on e.id=m.linked_event_id where m.room_id is not null and e.room<>m.room_id").fetchone()[0] == 0, '存在跨会话错误关联')
        t.db.close()
    print('OK 跨会话同文隔离：不同会话/同机器人/非尾部/发送人/方向/预览变化/补录推进/统计口径')


def test_gap_state_machine():
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / 'gap.db'
        orig = bg.db_path
        bg.db_path = lambda profile=None: path
        try:
            t = Timeline(path)
            db = t.db
            t.ingest('甲会话', [[1, 'other', '甲', '甲尾消息', None]], 'history')
            t.ingest('乙会话', [[2, 'other', '乙', '乙尾消息', None]], 'history')
            t.ingest('重复会话', [[3, 'other', '甲', '重复正文', None], [4, 'other', '甲', '重复正文', None]], 'history')
            ra = db.execute("select id from conversations where source_key='甲会话'").fetchone()[0]
            rb = db.execute("select id from conversations where source_key='乙会话'").fetchone()[0]
            rd = db.execute("select id from conversations where source_key='重复会话'").fetchone()[0]

            bg.open_gap('甲会话', 'window_minimized')
            g = db.execute('select state,reason,room,last_trusted_position from sync_gaps where room=?', (ra,)).fetchone()
            check(g[0] == 'open' and g[1] == 'window_minimized' and g[3] == 0, '缺口建立错误 %s' % (g,))

            # 无重叠证据：即使 pending=0 也不能结束
            h = bg.evaluate_gaps(db, '甲会话', [[None, 'other', '甲', '完全不同的新内容', None]], ra, 0, True, [])
            st = db.execute('select state,reason,evidence from sync_gaps where room=? order by id desc limit 1', (ra,)).fetchone()
            check(st[0] == 'unverified' and st[1] == 'no_unique_overlap_anchor_cannot_confirm_no_loss', '无锚点却结束缺口 %s' % (st,))
            # 有唯一尾部锚点但仍有未解决消息 -> needs_recheck，不结束
            bg.evaluate_gaps(db, '甲会话', [[None, 'other', '甲', '甲尾消息', None]], ra, 1, True, [])
            st = db.execute('select state,reason from sync_gaps where room=? order by id desc limit 1', (ra,)).fetchone()
            check(st[0] == 'needs_recheck' and st[1] == 'trusted_anchor_overlap_but_pending_messages_remain', '仍有 pending 却结束缺口 %s' % (st,))
            # 唯一尾部锚点 + pending=0 -> resolved
            h = bg.evaluate_gaps(db, '甲会话', [[None, 'other', '甲', '甲尾消息', None]], ra, 0, True, [])
            st = db.execute('select state,evidence,resolved_at from sync_gaps where room=? order by id desc limit 1', (ra,)).fetchone()
            check(st[0] == 'resolved' and st[2] is not None and 'unique_body_direction_anchor' in st[1], '有效锚点未结束缺口 %s' % (st,))
            check(h['last_gap_resolved_at'] is not None, '缺少最近结束时间')

            # 缺失多条且无重叠 -> needs_recheck；不同会话互不影响
            bg.open_gap('甲会话', 'window_minimized')
            bg.open_gap('乙会话', 'window_minimized')
            h = bg.evaluate_gaps(db, '乙会话', [[None, 'other', '乙', '乙尾消息', None]], rb, 0, True, [])
            sa = db.execute("select state from sync_gaps where room=? order by id desc limit 1", (ra,)).fetchone()[0]
            sb = db.execute("select state from sync_gaps where room=? order by id desc limit 1", (rb,)).fetchone()[0]
            check(sa == 'open' and sb == 'resolved', '会话间缺口状态串扰 %s %s' % (sa, sb))
            h = bg.evaluate_gaps(db, '甲会话', [[None, 'other', '甲', '别的1', None], [None, 'other', '甲', '别的2', None]], ra, 1, True, [])
            st = db.execute("select state from sync_gaps where room=? order by id desc limit 1", (ra,)).fetchone()[0]
            check(st == 'needs_recheck' and h['active_gaps'] == 1, '缺失多条未保持重核 %s' % st)
            bg.evaluate_gaps(db, '甲会话', [[None, 'other', '甲', '甲尾消息', None]], ra, 0, True, [])
            check(bg.active_gap_count() == 0, '缺口应全部结束')

            # 重复正文同方向：仅正文不算唯一锚点
            bg.open_gap('重复会话', 'window_reset')
            bg.evaluate_gaps(db, '重复会话', [[None, 'other', '甲', '重复正文', None]], rd, 0, True, [])
            st = db.execute("select state,evidence from sync_gaps where room=? order by id desc limit 1", (rd,)).fetchone()
            check(st[0] == 'unverified' and 'duplicate_body_ambiguous' in st[1], '重复正文被误当唯一锚点 %s' % (st,))

            # 重启后状态保留，不因重启自动清除
            db.close()
            t2 = Timeline(path)
            db2 = t2.db
            check(db2.execute("select state from sync_gaps where room=?", (rd,)).fetchone()[0] == 'unverified', '重启后缺口状态丢失')
            check(bg.active_gap_count() == 1, '重启后活动缺口计数错误')
            # 启动阶段无基线读取暂停：首次成功读取可记为无基线恢复
            bg.open_gap(None, 'window_minimized')
            bg.evaluate_gaps(db2, '甲会话', [[None, 'other', '甲', '甲尾消息', None]], ra, 0, True, [])
            g = db2.execute("select state,reason from sync_gaps where room is null order by id desc limit 1").fetchone()
            check(g == ('resolved', 'startup_read_pause_no_baseline'), '无基线启动缺口未单独处理 %s' % (g,))
            # 会话切换期间缺口仍在，不因读取到别的会话结束
            bg.open_gap('重复会话', 'session_changed')
            bg.evaluate_gaps(db2, '甲会话', [[None, 'other', '甲', '甲尾消息', None]], ra, 0, True, [])
            st = db2.execute("select state from sync_gaps where room=? and state<>'resolved' order by id desc limit 1", (rd,)).fetchone()
            check(st and st[0] == 'open', '读取其他会话时结束本会话缺口 %s' % (st,))
            db2.close()
        finally:
            bg.db_path = orig
    print('OK 同步缺口：暂停开启/无重叠不结束/pending未清不结束/唯一锚点结束/会话独立/重启保留/切换不串扰')


def _fake_compat(dbpath, shape, parsed, window, runtime, now, version='9.0.18'):
    orig_probe, orig_ver = compat.structure_probe, compat.app_version
    compat.app_version = lambda: (version, '/tmp/DingTalk.app')
    compat.structure_probe = lambda: ('hash-fixed', shape, window, parsed)
    try:
        return compat.check(path=dbpath, runtime=runtime, now=now)
    finally:
        compat.structure_probe, compat.app_version = orig_probe, orig_ver


def test_compatibility():
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / 'c.db'
        Timeline(path).db.close()
        shape = {'window_ok': True, 'window_state': 'background', 'window_count': 1, 'session_ok': True,
                 'session_containers': 1, 'session_rows': 3, 'raw_text_nodes': 30,
                 'structure_hash_basis': {'window_state_kind': 'visible', 'container_roles': ['AXTable'], 'has_table': True}}
        window = {'ok': True, 'state': 'background', 'input_box': 1}
        parsed = {'sessions': [{'title': 'A'}, {'title': 'B'}, {'title': 'C'}]}
        t0 = 1800000000
        r = _fake_compat(path, shape, parsed, window, {'chat_body': 'ok', 'sender_names': 'limited'}, t0)
        check(r['status'] == 'ok' and r['last_validated'] is not None, '兼容性正常应为 ok %s' % (r,))
        check(r['capabilities'] == {'session_list': 'ok', 'chat_body': 'ok', 'sender_names': 'limited', 'input_box': 'ok', 'window_state': 'background'}, '能力拆分错误 %s' % (r['capabilities'],))
        db = sqlite3.connect(path)
        check(db.execute('select hash_changed from compatibility_profile').fetchone()[0] == 0, '首次不应标记哈希变化')
        # 结构哈希变化但能力仍可用：不判重大不兼容，记录哈希变化并重新验证
        orig_probe, orig_ver = compat.structure_probe, compat.app_version
        compat.app_version = lambda: ('9.0.18', '/tmp/DingTalk.app')
        compat.structure_probe = lambda: ('hash-changed', shape, window, parsed)
        try:
            r2 = compat.check(path=path, runtime={'chat_body': 'ok', 'sender_names': 'limited'}, now=t0 + 60)
        finally:
            compat.structure_probe, compat.app_version = orig_probe, orig_ver
        check(r2['status'] == 'ok', '哈希变化不应直接判不兼容 %s' % (r2['status'],))
        row = db.execute('select hash_changed,last_validated from compatibility_profile').fetchone()
        check(row[0] == 1 and row[1] is not None, '哈希变化未记录/未重新验证 %s' % (row,))
        # 仅聊天正文可用 -> partial
        r3 = _fake_compat(path, shape, parsed, window, {'chat_body': 'unavailable', 'sender_names': 'limited'}, t0 + 120)
        check(r3['status'] == 'partial', '仅会话列表可用应为 partial %s' % (r3['status'],))
        # 窗口最小化 -> window_not_visible
        win_min = dict(window, state='window_minimized', input_box=0)
        shape_min = dict(shape, window_state='window_minimized', window_ok=False)
        r4 = _fake_compat(path, shape_min, parsed, win_min, {'chat_body': 'unavailable'}, t0 + 180)
        check(r4['status'] == 'window_not_visible' and r4['capabilities']['input_box'] == 'not_found', '最小化状态错误 %s' % (r4,))
        # 会话列表不可用但聊天正文可用 -> partial；全部不可用 -> unavailable
        r5 = _fake_compat(path, dict(shape, session_ok=False), {'sessions': []}, window, {'chat_body': 'ok'}, t0 + 240)
        check(r5['status'] == 'partial' and r5['capabilities']['session_list'] == 'unavailable', '会话列表不可用状态错误 %s' % (r5,))
        r6 = _fake_compat(path, {'window_ok': False, 'window_state': 'not_found', 'session_ok': False},
                          {'sessions': []}, {'ok': False, 'state': 'not_found'}, {'chat_body': 'unavailable'}, t0 + 300)
        check(r6['status'] == 'unavailable', '全部不可用状态错误 %s' % (r6['status'],))
        # 结构可见但内容为空 -> structure_not_visible
        r7 = _fake_compat(path, dict(shape, window_ok=True, window_state='background', session_ok=True),
                          {'sessions': []}, window, {'chat_body': 'empty'}, t0 + 360)
        check(r7['status'] == 'structure_not_visible', '结构可见但无内容状态错误 %s' % (r7['status'],))
        # 过期判定
        ts = sqlite3.connect(path).execute('select last_check from compatibility_profile').fetchone()[0]
        check(not compat.is_stale((ts,), now=t0 + 360 + 100), '90秒内不应判过期')
        check(compat.is_stale((ts,), now=t0 + 360 + compat.STALE_AFTER + 1), '超过阈值应判过期')
        check(compat.is_stale((None,), now=t0), '空记录未判过期')
        db.close()
    print('OK 兼容性：按能力拆分/哈希变化不误判/partial/window_not_visible/unavailable/stale')


if __name__ == '__main__':
    test_geometry_precision()
    test_geometry_edge_cases()
    test_cross_session_isolation()
    test_gap_state_machine()
    test_compatibility()
    print('PASS round3')
