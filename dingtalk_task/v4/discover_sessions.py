"""非当前会话发现：只读会话列表/通知来源，建立待同步队列，不打开会话、不标记已读。

第三轮修正：
- 不再按文本长度猜测标题/预览，改为按容器几何（标题在上的第一行、正文在下的行、右侧时间/未读）。
- 不再使用固定 18px 分组；使用节点实际高度自适应分行、分块。
- 消息关联限定同一会话，并且只接受该会话尾部事件；跨会话同文不关联。
- 发现记录区分 discovered/unchanged/waiting_sync/preview_only/matched/inserted/ambiguous/unavailable。
"""
import argparse, hashlib, json, os, re, sqlite3, subprocess, time
from pathlib import Path

import auto_sync
from config import PROFILE, db_path
from sync import Timeline, norm, is_time_label

HERE = Path(__file__).resolve().parent
PROBE = HERE / 'session_probe'
PARSE_VERSION = 2
UNREAD_RE = re.compile(r'^(\d{1,3}|[0-9]+\+|未读|[0-9]+条未读)$')
TIME_EXTRA_RE = re.compile(r'^(刚刚|[0-9]+\s*(秒|分钟|小时|天|周|个月|年)前|(今天|昨天|前天)(\s*(上午|下午)?\s*[0-9]{1,2}:[0-9]{2})?|(星期|周)[一二三四五六日天](\s*(上午|下午)?\s*[0-9]{1,2}:[0-9]{2})?|[0-9]{1,2}[-/][0-9]{1,2}|[0-9]{4}[-/][0-9]{1,2}[-/][0-9]{1,2})$')


def h(text, n=20):
    return hashlib.sha256(str(text or '').encode('utf-8')).hexdigest()[:n]


def _is_time_text(v):
    t = str(v or '').strip()
    return bool(t) and (is_time_label(t) or TIME_EXTRA_RE.match(t))


def probe(use_binary=True):
    if not use_binary or not PROBE.exists():
        return {'ok': False, 'reason': 'probe_unavailable', 'containers': []}
    try:
        r = subprocess.run([str(PROBE)], capture_output=True, text=True, timeout=8)
        if r.returncode or not r.stdout.strip():
            return {'ok': False, 'reason': 'probe_failed', 'containers': []}
        return json.loads(r.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return {'ok': False, 'reason': 'probe_error', 'containers': []}


def _legacy_items(rows):
    """兼容旧探测格式 {'rows':[{x,y,texts:[...]}]} 与历史测试夹具。"""
    items = []
    for node in rows or []:
        x = float(node.get('x', 0) or 0)
        y = float(node.get('y', 0) or 0)
        texts = node.get('texts')
        if texts is None:
            texts = [node.get('v', '')]
        for k, t in enumerate(texts):
            t = str(t or '').strip()
            if not t:
                continue
            items.append({'r': 'text', 'x': x, 'y': y + k * 1.0, 'w': max(12.0, len(t) * 9.0), 'h': 20.0, 'v': t})
    return items


def _normalized_containers(payload):
    containers = []
    if payload.get('containers'):
        for c in payload['containers']:
            flat = []
            rows = []
            for it in c.get('items', []):
                if it.get('r') == 'row':
                    rows.append(it)
                    for n in it.get('nodes', []):
                        flat.append(dict(n, _row=True))
                else:
                    flat.append(it)
            containers.append({'role': c.get('role', ''), 'x': float(c.get('x', 0)), 'y': float(c.get('y', 0)),
                               'w': float(c.get('w', 0)), 'h': float(c.get('h', 0)), 'items': flat, 'rows': rows})
    elif payload.get('rows'):
        items = _legacy_items(payload['rows'])
        if items:
            x0 = min(i['x'] for i in items)
            y0 = min(i['y'] for i in items)
            x1 = max(i['x'] + i['w'] for i in items)
            y1 = max(i['y'] + i['h'] for i in items)
            containers.append({'role': 'LEGACY', 'x': x0, 'y': y0, 'w': x1 - x0, 'h': y1 - y0, 'items': items, 'rows': []})
    return containers


def _content_items(container):
    texts = []
    for it in container['items']:
        v = str(it.get('v', '') or '').strip()
        r = it.get('r', 'text')
        if not v:
            continue
        if r in ('text', 'field'):
            texts.append(dict(it, v=v))
    if container.get('role') == 'LEGACY':
        # 旧格式所有文字都作为正文候选（数字/时间由后续按位置识别）
        return [dict(it, v=str(it.get('v', '')).strip()) for it in container['items'] if str(it.get('v', '')).strip()]
    # 按钮只在数值未读徽标时纳入
    for it in container['items']:
        if it.get('r') == 'btn':
            v = str(it.get('v', '') or '').strip()
            if UNREAD_RE.match(v):
                texts.append(dict(it, v=v))
    return texts


def _group_lines(items):
    """按节点实际高度把文字节点聚成视觉行（不依赖固定像素）。"""
    items = sorted(items, key=lambda i: (float(i.get('y', 0)) + float(i.get('h', 20)) / 2, float(i.get('x', 0))))
    lines = []
    for it in items:
        y = float(it.get('y', 0)); hh = max(1.0, float(it.get('h', 20))); cy = y + hh / 2; x = float(it.get('x', 0))
        best = None
        for line in reversed(lines[-4:]):
            lh = max(1.0, line['h'])
            overlap = min(y + hh, line['y'] + line['h']) - max(y, line['y'])
            if abs(cy - line['cy']) <= max(4.0, 0.55 * max(hh, lh)) or overlap >= 0.5 * min(hh, lh):
                best = line; break
        if best is None:
            lines.append({'y': y, 'h': hh, 'cy': cy, 'items': [it], 'left': x, 'right': x + float(it.get('w', 0) or 0)})
        else:
            best['items'].append(it)
            top = min(best['y'], y); bottom = max(best['y'] + best['h'], y + hh)
            best['y'] = top; best['h'] = max(1.0, bottom - top); best['cy'] = (top + bottom) / 2
            best['left'] = min(best['left'], x); best['right'] = max(best['right'], x + float(it.get('w', 0) or 0))
    for line in lines:
        line['items'].sort(key=lambda i: float(i.get('x', 0)))
        line['text'] = ''.join(str(i.get('v', '')) for i in line['items'])
    lines.sort(key=lambda l: (l['y'], l['left']))
    return lines


def _group_blocks(lines):
    """同一会话的标题行与预览行间距远小于会话间距；按行高比例聚类，适配缩放/行高变化。"""
    if not lines:
        return []
    hs = sorted(max(1.0, line['h']) for line in lines)
    med = hs[len(hs) // 2]
    blocks = []
    for line in sorted(lines, key=lambda l: (l['y'], l['left'])):
        if not blocks:
            blocks.append({'lines': [line], 'top': line['y'], 'bottom': line['y'] + line['h']})
            continue
        prev = blocks[-1]
        gap = line['y'] - prev['bottom']
        if gap <= max(3.0, 0.55 * med):
            prev['lines'].append(line); prev['bottom'] = max(prev['bottom'], line['y'] + line['h'])
        else:
            blocks.append({'lines': [line], 'top': line['y'], 'bottom': line['y'] + line['h']})
    return blocks


def _classify_block(block, container):
    lines = sorted(block['lines'], key=lambda l: (l['y'], l['left']))
    cx = float(container.get('x', 0)); cw = max(1.0, float(container.get('w', 0)))
    right_edge = cx + cw * 0.68
    unread = 0; preview_time = ''; content = []; unread_visible = False
    for li, line in enumerate(lines):
        for it in line['items']:
            v = str(it.get('v', '') or '').strip()
            if not v:
                continue
            x = float(it.get('x', 0)); y = float(it.get('y', 0))
            on_right = x >= right_edge or (x + float(it.get('w', 0) or 0) * 0.5) >= cx + cw * 0.78
            if _is_time_text(v) and (on_right or len(line['items']) == 1):
                if not preview_time:
                    preview_time = v
                continue
            if UNREAD_RE.match(v) and on_right:
                n = re.match(r'\d+', v)
                unread = max(unread, int(n.group()) if n else 1)
                unread_visible = True
                continue
            if container.get('role') == 'LEGACY' and v.isdigit() and len(v) <= 3 and x > cx + cw * 0.6:
                unread = max(unread, int(v)); unread_visible = True
                continue
            content.append({'v': v, 'line': li, 'x': x, 'y': y})
    content.sort(key=lambda i: (i['line'], i['x']))
    if not content:
        return None
    title = content[0]['v'].strip()
    rest = content[1:]
    preview = '\n'.join(i['v'].strip() for i in rest if i['v'].strip()).strip()
    return {'title': title, 'preview': preview, 'preview_time': preview_time,
            'unread': unread, 'unread_visible': unread_visible,
            'lines': len(lines), 'title_len': len(title), 'preview_len': len(preview),
            'box': [round(block['top'], 1), round(min(l['left'] for l in lines), 1)]}


def group_rows(nodes):
    """兼容旧接口：返回每个会话 [标题, 预览?, 未读?, 时间?]。"""
    payload = {'containers': _normalized_containers({'rows': nodes})}
    parsed = parse_sessions(payload)
    out = []
    for s in parsed['sessions']:
        row = [s['title']]
        if s.get('preview'):
            row.append(s['preview'])
        if s.get('unread'):
            row.append(str(s['unread']))
        if s.get('preview_time'):
            row.append(s['preview_time'])
        out.append(row)
    return out


def classify_row(texts):
    """兼容旧接口：按给定顺序（已由几何分组排序）取标题/预览，不再按长度猜测。"""
    unread = 0; preview_time = ''; content = []
    for t in texts or []:
        t = str(t or '').strip()
        if not t:
            continue
        if UNREAD_RE.match(t):
            n = re.match(r'\d+', t); unread = int(n.group()) if n else max(unread, 1)
        elif _is_time_text(t):
            preview_time = t
        else:
            content.append(t)
    return (content[0] if content else ''), (content[1] if len(content) > 1 else ''), unread, preview_time


def parse_sessions(payload):
    diag = {'containers': 0, 'container_roles': [], 'raw_nodes': 0, 'chosen_role': None,
            'chosen_box': None, 'lines': 0, 'blocks': 0, 'unconfirmed_blocks': 0,
            'duplicate_titles': 0, 'title_only': 0, 'with_preview': 0}
    containers = _normalized_containers(payload or {})
    diag['containers'] = len(containers)
    diag['container_roles'] = [c['role'] for c in containers]
    best = None; best_score = 0
    for c in containers:
        items = _content_items(c)
        c['_text_items'] = items
        diag['raw_nodes'] += len(items)
        score = len(items)
        if c['role'] == 'AXOutline' and c.get('rows'):
            usable_rows = 0
            for row in c['rows']:
                tx = [n for n in row.get('nodes', []) if n.get('r') in ('text', 'field') and str(n.get('v', '') or '').strip()]
                if len(tx) >= 2:
                    usable_rows += 1
            if usable_rows < 1:
                score = 0
            else:
                score = usable_rows * 3
        if score > best_score and score >= 2 and (c.get('w', 0) >= 80 or c['role'] == 'LEGACY'):
            best = c; best_score = score
    if not best:
        return {'sessions': [], 'diag': diag}
    diag['chosen_role'] = best['role']; diag['chosen_box'] = [round(best['x'], 1), round(best['y'], 1), round(best['w'], 1), round(best['h'], 1)]
    sessions = []
    raw_blocks = []
    if best['role'] == 'AXOutline' and best.get('rows'):
        for row in best['rows']:
            items = []
            for n in row.get('nodes', []):
                v = str(n.get('v', '') or '').strip()
                if not v:
                    continue
                r = n.get('r', 'text')
                if r in ('text', 'field') or (r == 'btn' and UNREAD_RE.match(v)):
                    items.append(dict(n, v=v))
            if not items:
                continue
            bx = float(row.get('x', 0)); by = float(row.get('y', 0)); bw = float(row.get('w', 0)) or best['w']
            rc = {'x': bx, 'y': by, 'w': bw, 'h': float(row.get('h', 0)) or best['h'], 'role': best['role']}
            lines = _group_lines(items)
            blocks = _group_blocks(lines)
            for blk in blocks:
                raw_blocks.append((blk, rc))
    else:
        lines = _group_lines(best['_text_items'])
        diag['lines'] = len(lines)
        for blk in _group_blocks(lines):
            raw_blocks.append((blk, best))
    diag['blocks'] = len(raw_blocks)
    seen_titles = {}
    for blk, rc in raw_blocks:
        s = _classify_block(blk, rc)
        if not s or not s['title']:
            diag['unconfirmed_blocks'] += 1
            continue
        s['container_role'] = rc.get('role'); s['confidence'] = 'high' if (rc.get('role') in ('AXTable', 'AXList', 'AXOutline') and s['lines'] >= 2) else 'medium'
        if not s['preview']:
            if rc.get('role') == 'LEGACY' and len(blk['lines']) == 1:
                # 旧夹具可能标题/预览同处一行且文本相邻：仅当同块存在多个内容节点时上面已切分；单文本视为仅有标题
                pass
            diag['title_only'] += 1
            s['has_preview'] = False
        else:
            diag['with_preview'] += 1
            s['has_preview'] = True
        key = h(s['title'])
        if key in seen_titles:
            diag['duplicate_titles'] += 1
            s['ambiguous'] = True
            continue
        seen_titles[key] = True
        sessions.append(s)
    return {'sessions': sessions, 'diag': diag}


def ensure_tables(db):
    try:
        qo = db.execute('pragma query_only').fetchone()[0]
    except sqlite3.Error:
        qo = 0
    if qo:
        return
    def cols(table):
        return {r[1] for r in db.execute('pragma table_info(%s)' % table)}
    # P0-04: Fast-path read-only check so normal transactional callers NEVER trigger DDL or nested commits!
    tc_now = cols('session_sync_tasks')
    if ('awaiting_new_event' in tc_now and 'preview_len' in cols('discovered_sessions')
            and 'evidence' in cols('discovery_messages')):
        auto_sync.ensure_tables(db)
        return

    def _run_ddl():
        db.execute('''create table if not exists discovered_sessions(
          id integer primary key,room_hash text not null,title text,preview_hash text,
          unread integer not null default 0,preview_time text,source text not null,
          first_seen text default current_timestamp,last_seen text default current_timestamp,
          status text not null default 'discovered',unique(room_hash,source))''')
        db.execute('''create table if not exists discovery_messages(
          id integer primary key,source text not null,room_hash text not null,fingerprint text not null,
          preview_time text,unread integer not null default 0,linked_event_id integer,
          status text not null default 'waiting_sync',first_seen text default current_timestamp,
          last_seen text default current_timestamp,unique(source,fingerprint))''')
        db.execute('''create table if not exists session_sync_tasks(
          id integer primary key,source text not null,room_hash text not null,
          room_id integer references conversations(id),title text not null,
          preview_version integer not null default 1,preview_hash text,preview_text text,
          preview_sender text,preview_time text,unread integer not null default 0,
          change_kinds text,priority integer not null default 2,
          task_state text not null default 'pending',
          outcome_category text not null default 'preview_only',
          retry_count integer not null default 0,linked_event_id integer references events(id),
          first_discovered_at text default current_timestamp,
          last_changed_at text default current_timestamp,
          last_processed_at text,completed_at text,last_result text,
          unique(source,room_hash))''')
        sc = cols('discovered_sessions')
        for name, ddl in (
            ('room_id', 'INTEGER'), ('parse_version', 'INTEGER DEFAULT 1'), ('time_hash', 'TEXT'),
            ('status_reason', 'TEXT'), ('unread_visible', 'INTEGER DEFAULT 0'), ('preview_len', 'INTEGER DEFAULT 0'),
        ):
            if name not in sc:
                db.execute('alter table discovered_sessions add column %s %s' % (name, ddl))
        mc = cols('discovery_messages')
        for name, ddl in (
            ('room_id', 'INTEGER'), ('preview_hash', 'TEXT'), ('reason', 'TEXT'), ('parse_version', 'INTEGER DEFAULT 1'),
            ('preview_hint', 'TEXT'), ('preview_norm', 'TEXT'), ('matched_at', 'TEXT'), ('evidence', 'TEXT'),
        ):
            if name not in mc:
                db.execute('alter table discovery_messages add column %s %s' % (name, ddl))
        tc = cols('session_sync_tasks')
        for name, ddl in (
            ('last_confirmed_event_id', 'INTEGER'),
            ('last_confirmed_message_key', 'TEXT'),
            ('last_confirmed_preview_version', 'INTEGER'),
            ('awaiting_new_event', 'INTEGER NOT NULL DEFAULT 0'),
        ):
            if name not in tc:
                db.execute('alter table session_sync_tasks add column %s %s' % (name, ddl))
        db.execute("""update session_sync_tasks set
            last_confirmed_event_id=coalesce(last_confirmed_event_id,linked_event_id),
            last_confirmed_preview_version=coalesce(last_confirmed_preview_version,preview_version)
            where linked_event_id is not null and last_confirmed_event_id is null""")
        auto_sync.ensure_tables(db)

    if db.in_transaction:
        _run_ddl()
    else:
        with db:
            _run_ddl()


def _migrate_legacy(db):
    with db:
        db.execute("update discovered_sessions set status='superseded',status_reason=coalesce(status_reason,'legacy_length_or_grouping') where coalesce(parse_version,1)<2 and status<>'superseded'")
        db.execute("update discovery_messages set status='superseded',reason=coalesce(reason,'legacy_global_body_link') where coalesce(parse_version,1)<2 and status<>'superseded'")
        db.execute("insert or replace into sync_state(key,value) values('discovery_parse_version',?)", (str(PARSE_VERSION),))


PREVIEW_BADGE_RE = re.compile(r'^(?:\[(?:已读|未读|全部已读|有人@我|@我|草稿)\]\s*)+')
NO_SYNC_TITLE_RE = re.compile(r'^(?:钉钉安全助手|应用开发助手|钉钉邮箱|员工关怀|钉钉小秘书|钉钉ONE|工作通知[:：].*)$')


def _strip_preview_badges(s):
    return PREVIEW_BADGE_RE.sub('', str(s or '').strip()).strip()


def _is_no_sync_session(title, preview, unread, room_id):
    if room_id is not None or int(unread or 0) > 0:
        return False
    t = str(title or '').strip()
    p = _strip_preview_badges(preview)
    if NO_SYNC_TITLE_RE.match(t):
        return True
    if p == '团队中过往的群聊都在这里':
        return True
    return False


def _extract_preview_sender(preview):
    t = _strip_preview_badges(preview)
    if t.startswith(('我：', '我:')):
        return 'self'
    if t.startswith(('对方：', '对方:')):
        rest = t[3:].strip()
        m = re.match(r'^([^：:]{1,24})[：:]\s*(.*)$', rest, re.S)
        return m.group(1).strip() if m else 'other'
    m = re.match(r'^([^：:]{1,24})[：:]\s*(.*)$', t, re.S)
    if m and not t.startswith(('http://', 'https://')):
        cand = m.group(1).strip()
        if len(cand) <= 16 and not any(ch in cand for ch in '。？！?!，,《》「」'):
            return cand
    return ''


def clean_preview(s):
    s = _strip_preview_badges(s)
    for prefix in ('我：', '对方：', '我:', '对方:'):
        if s.startswith(prefix):
            s = s[len(prefix):]
            if prefix.startswith('对方'):
                sep = s.find('：')
                if sep < 0:
                    sep = s.find(':')
                if 0 <= sep < 40:
                    s = s[sep + 1:]
            break
    return norm(s)


def _sender_hint(preview, labels):
    t = _strip_preview_badges(preview)
    if t.startswith('我：') or t.startswith('我:'):
        return 'self', t[2:].strip()
    if t.startswith('对方：') or t.startswith('对方:'):
        rest = t[3:].strip()
        m = re.match(r'^([^：:]{1,24})[：:]\s*(.*)$', rest, re.S)
        if m and m.group(1).strip() in labels:
            return 'label:' + m.group(1).strip(), m.group(2).strip()
        return 'other', rest
    m = re.match(r'^([^：:]{1,24})[：:]\s*(.*)$', t, re.S)
    if m and m.group(1).strip() in labels:
        return 'label:' + m.group(1).strip(), m.group(2).strip()
    return None, t


def _preview_parts(preview, room_id, db):
    labels = set()
    if room_id is not None:
        labels = {r[0] for r in db.execute("select distinct label from identities where room=? and coalesce(label,'')<>'' and sender_type!='unknown' and person is not null", (room_id,)).fetchall()}
    hint, body = _sender_hint(preview, labels)
    cleaned = clean_preview(preview)
    return hint, norm(body) if hint else cleaned


def _tail_matches_target(events, target, hint):
    """检查同会话尾部 1 条（或连续 2 条同方向同作者的拆段气泡）是否匹配预览。"""
    tail = events[-1]
    tnorm = norm(tail[1])
    if tnorm == target:
        return tail, 'unique_tail_body_match'
    # 兼容钉钉群聊 @我 气泡尾部附带的快捷按钮文案（如 "\n收到回复" / "\n快速回复"）
    stripped_qr = re.sub(r'(?:\r?\n)+(?:收到回复|快速回复)\s*$', '', str(tail[1] or ''))
    if stripped_qr != str(tail[1] or ''):
        tnorm_qr = norm(stripped_qr)
        if tnorm_qr == target:
            return tail, 'unique_tail_body_match'
        tnorm = tnorm_qr
    # 兼容长预览截断（>=12字且以...或…结尾，仅匹配同会话尾部前缀）
    stripped_ellipsis = re.sub(r'(\.\.\.|…)+$', '', target)
    if target != stripped_ellipsis and len(stripped_ellipsis) >= 12 and tnorm.startswith(stripped_ellipsis):
        return tail, 'unique_tail_prefix_match'
    # 兼容旧读取器将单条双段长消息拆成尾部相邻两条（严格要求同会话、同方向、同作者）
    if len(events) >= 2:
        prev = events[-2]
        if prev[2] == tail[2] and prev[3] == tail[3]:
            combined = norm(prev[1]) + tnorm
            if combined == target or (len(target) >= 24 and combined.startswith(target)):
                return tail, 'unique_tail_joined_paragraphs_match'
    return None, ''


_CLOCK_RE = re.compile(r'^(?:(?:上午|下午)\s*)?(\d{1,2}):(\d{2})$')
_REL_AGE_RE = re.compile(r'^(刚刚|(\d+)\s*(秒|分钟|小时|天)前)$')
_MD_SHORT_RE = re.compile(r'^(\d{1,2})[-/](\d{1,2})$')


def _rel_seconds(t):
    m = _REL_AGE_RE.match(t)
    if not m:
        return None
    if m.group(1) == '刚刚':
        return 0
    n = int(m.group(2))
    unit = m.group(3)
    return n * {'秒': 1, '分钟': 60, '小时': 3600, '天': 86400}[unit]


def _time_format_refresh(old_t, new_t):
    """判断预览时间变化是否仅属于跨日/相对时间老化刷新（不应单独视为确定新消息）。"""
    a = str(old_t or '').strip()
    b = str(new_t or '').strip()
    if not a or not b or a == b:
        return False
    # 1) 相对时间变老：刚刚 -> 2分钟前 -> 10分钟前 -> 1小时前，或相对时间转为 HH:MM / 昨天 / 星期X / MM-DD
    ra, rb = _rel_seconds(a), _rel_seconds(b)
    if ra is not None and rb is not None:
        return rb > ra
    if ra is not None and (_CLOCK_RE.match(b) or b in ('昨天', '前天') or b.startswith(('星期', '周')) or _MD_SHORT_RE.match(b)):
        return True
    # 2) 当日 HH:MM 跨日老化为 昨天 / 昨天 HH:MM / 星期X / MM-DD
    if _CLOCK_RE.match(a):
        if b in ('昨天', '前天') or b.startswith(('昨天 ', '前天 ', '星期', '周')) or _MD_SHORT_RE.match(b):
            return True
        # 同一天内 HH:MM 推进（如 10:01 -> 10:02）属于明确新时间，不是格式化刷新
        return False
    # 3) 昨天 / 昨天 HH:MM 老化为 前天 / 星期X / MM-DD（或省略时刻 '昨天 10:01' -> '昨天'）
    if a == '昨天' or a.startswith('昨天 '):
        if b in ('昨天', '前天') or b.startswith(('前天 ', '星期', '周')) or _MD_SHORT_RE.match(b):
            return True
    # 3b) 前天 / 前天 HH:MM 老化为 星期X / 周X / MM-DD / YYYY-MM-DD
    if a == '前天' or a.startswith('前天 '):
        if b == '前天' or b.startswith(('星期', '周', '20')) or _MD_SHORT_RE.match(b):
            return True
    # 4) 星期X 老化为 MM-DD / YYYY-MM-DD
    if a.startswith(('星期', '周')) and (_MD_SHORT_RE.match(b) or re.match(r'^20\d\d[-/]\d{1,2}[-/]\d{1,2}$', b)):
        return True
    # 5) MM-DD 跨年老化为 YYYY-MM-DD
    if _MD_SHORT_RE.match(a) and re.match(r'^20\d\d[-/]\d{1,2}[-/]\d{1,2}$', b):
        return True
    return False


def _analyze_task_delta(old_row, preview_hash, psender, ptime, unread):
    """分析本次探测相对持久化任务的变化维度，并判定是否必须要求新正式事件才可完成同步。"""
    if old_row is None:
        changes = ['new_session']
        if int(unread or 0) > 0:
            changes.append('unread_present')
        return changes, False, None, None
    (tid, pver, old_ph, old_ps, old_pt, old_unr, old_st, old_link, retries,
     last_ev, last_key, last_pver, awaiting_new) = old_row
    changes = []
    preview_changed = (old_ph or '') != (preview_hash or '')
    sender_changed = (old_ps or '') != (psender or '')
    time_changed = (old_pt or '') != (ptime or '')
    time_refresh = bool(time_changed and _time_format_refresh(old_pt, ptime))
    unr_new, unr_old = int(unread or 0), int(old_unr or 0)
    unread_increased = unr_new > unr_old
    unread_decreased = unr_new < unr_old
    if preview_changed:
        changes.append('preview_changed')
    if sender_changed:
        changes.append('sender_changed')
    if time_changed:
        changes.append('time_format_refresh' if time_refresh else 'time_changed')
    if unread_increased:
        changes.append('unread_increased')
    elif unread_decreased:
        changes.append('unread_decreased')
    credible_new = bool(preview_changed or sender_changed or unread_increased or (time_changed and not time_refresh))
    confirmed_id = last_ev or old_link
    require_new = bool(confirmed_id is not None and (awaiting_new or credible_new))
    return changes, require_new, (confirmed_id if require_new else None), (last_key if require_new else None)


def resolve_preview(db, room_id, preview, new_event_ids=None, min_event_id=None, exclude_message_key=None):
    """预览只能关联同一会话的尾部正式事件；当存在新消息迹象时不得重复关联已匹配的旧事件。"""
    raw_preview = str(preview or '').strip()
    if not raw_preview:
        return 'discovered', None, 'title_only_no_preview', ''
    if room_id is None:
        return 'preview_only', None, 'conversation_not_in_formal_db', 'preview_available_full_body_requires_room_sync'
    stripped = _strip_preview_badges(raw_preview)
    hint, target = _preview_parts(stripped, room_id, db)
    is_card_placeholder = '[交互卡片消息]' in stripped
    if not hint and not is_card_placeholder and re.match(r'^[^：:]{1,24}[：:]\s*.+', stripped) and norm(clean_preview(stripped)) != norm(stripped):
        return 'ambiguous', None, 'unconfirmed_sender_prefix', 'await_named_bubble'

    events = db.execute("select e.id,e.body,e.direction,coalesce(i.label,''),e.position,coalesce(i.sender_type,'unknown'),e.message_key from canonical_events e left join identities i on i.id=e.author where e.room=? and e.position is not null order by e.position,e.id", (room_id,)).fetchall()
    if not events:
        return 'waiting_sync', None, 'room_has_no_events', ''
    tail = events[-1]

    def _is_stale(ev_row):
        if min_event_id is not None and ev_row[0] <= min_event_id:
            return True
        if exclude_message_key and ev_row[6] and ev_row[6] == exclude_message_key:
            return True
        return False

    # 交互卡片占位预览（如 "AI小钉:[交互卡片消息]"）：只在同会话尾部确为同一核实机器人且非旧事件时关联。
    if not target and is_card_placeholder:
        if hint and hint.startswith('label:'):
            want = hint[6:]
            if tail[2] == 'other' and tail[3] == want and tail[5] == 'bot':
                if not db.execute('select 1 from context_events where id=?', (tail[0],)).fetchone():
                    return 'ambiguous', None, 'tail_under_review', 'review_required'
                if _is_stale(tail):
                    return 'waiting_sync', None, 'new_preview_requires_new_event', 'stale_tail_event_%d' % tail[0]
                status = 'inserted' if new_event_ids and tail[0] in set(new_event_ids) else 'matched'
                return status, tail[0], 'card_placeholder_verified_bot_tail', 'sender_and_tail_position_%s' % tail[4]
        return 'preview_only', None, 'card_preview_awaiting_body', 'card_placeholder_only'
    if not target:
        return 'preview_only', None, 'empty_normalized_preview', ''
    matched_tail, match_reason = _tail_matches_target(events, norm(target), hint)
    if (not matched_tail and min_event_id and new_event_ids and tail[0] in new_event_ids
            and tail[6] and tail[2]=='other' and tail[5]=='human' and hint=='label:'+tail[3]
            and stripped.startswith(tail[3]) and '@' in stripped):
        from sidebar_evidence import mention_shape, repeated_mention_suffix
        import account_guard as _ag
        _acct = _ag.resolve_db_account_id(db)
        hints=db.execute('''SELECT m.preview_text FROM multichannel_candidates m
            JOIN session_sync_batches b ON b.room_id=m.room_id AND b.baseline_event_id=m.baseline_max_event_id
              AND b.baseline_position=m.baseline_max_position
            JOIN conversations c ON c.id=b.room_id AND c.kind='group' AND c.platform='dingtalk' AND c.account_id=?
            WHERE m.room_id=? AND m.baseline_max_event_id=? AND b.baseline_position+1=?
              AND b.expected_incoming_count=1 AND b.peak_unread_count=1 AND m.unread_hint=1
              AND b.superseded_by_batch_id IS NULL AND b.history_isolated=0 AND m.sender_candidate=?
              AND m.status='WAITING_FULL_BODY' AND m.channel='session_list' AND m.is_truncated=0
              AND m.matched_event_id IS NULL AND json_valid(m.source_evidences_json)
              AND json_extract(m.source_evidences_json,'$[0].source_key') LIKE 'session:'||b.task_id||':%'
              AND EXISTS(SELECT 1 FROM sender_evidence x WHERE x.room=c.id AND x.event_id=?
                 AND x.message_key=? AND x.sender_source='header_name' AND x.sender_label=m.sender_candidate)''',
            (_acct,room_id,min_event_id,tail[4],tail[3],tail[0],tail[6])).fetchall()
        if len(hints)==1 and _strip_preview_badges(hints[0][0])==stripped:
            original=hints[0][0]
            if (mention_shape(original,tail[1],tail[3])=='mention_extra_review'
                    and repeated_mention_suffix(db,room_id,original,tail[1],tail[3],tail[4])):
                matched_tail,match_reason=tail,'keyed_mention_extra_review'
    # A silent 100-character cut is not an identity. Only corroborate a new
    # keyed tail at the exact unread boundary; never match an old prefix.
    if (matched_tail is None and min_event_id and new_event_ids and tail[0] in new_event_ids
            and tail[6] and tail[2]=='other' and hint!='self'):
        from sidebar_evidence import preview_relation
        label=tail[3] if hint and hint.startswith('label:') else None
        if (preview_relation(stripped,tail[1],label)=='capped_100' and db.execute('''
                SELECT 1 FROM session_sync_batches b JOIN session_sync_tasks s ON s.id=b.task_id
                JOIN conversations c ON c.id=b.room_id AND c.id=s.room_id
                WHERE b.room_id=? AND b.baseline_event_id=? AND b.baseline_position+b.peak_unread_count=?
                  AND b.peak_unread_count=b.expected_incoming_count AND b.peak_unread_count>0
                  AND b.history_isolated=0 AND b.superseded_by_batch_id IS NULL
                  AND s.preview_text=? AND s.preview_hash=b.latest_preview_hash
                  AND (c.kind='direct' OR (c.kind='group' AND ?=1))''',
                (room_id,min_event_id,tail[4],raw_preview,int(bool(label)))).fetchone()):
            matched_tail,match_reason=tail,'keyed_tail_capped_100'
    if matched_tail is not None:
        if not db.execute('select 1 from context_events where id=?', (matched_tail[0],)).fetchone():
            return 'ambiguous', None, 'tail_under_review', 'review_required'
        if hint == 'self' and matched_tail[2] != 'self':
            return 'ambiguous', None, 'preview_direction_mismatch_tail', ''
        if hint == 'other' and matched_tail[2] != 'other':
            return 'ambiguous', None, 'preview_direction_mismatch_tail', ''
        if hint and hint.startswith('label:'):
            if matched_tail[2] != 'other':
                return 'ambiguous', None, 'preview_direction_mismatch_tail', ''
            want = hint[6:]
            if not matched_tail[3] or matched_tail[3] == '身份未确认':
                return 'ambiguous', None, 'sender_not_verified', ''
            if matched_tail[3] != want:
                return 'ambiguous', None, 'preview_sender_mismatch_tail', ''
        if _is_stale(matched_tail):
            return 'waiting_sync', None, 'new_preview_requires_new_event', 'stale_tail_event_%d' % matched_tail[0]
        status = 'inserted' if new_event_ids and matched_tail[0] in set(new_event_ids) else 'matched'
        return status, matched_tail[0], match_reason, ('sender_and_' if hint else '') + 'tail_position_%s' % matched_tail[4]
    same_room = [e for e in events if norm(e[1]) == norm(target)]
    if same_room:
        return 'waiting_sync', None, 'preview_matches_non_tail_only', 'candidate_event_%d_not_tail' % same_room[-1][0]
    other_hit = False
    for (body,) in db.execute("select body from events where room<>?", (room_id,)).fetchall():
        if norm(body) == norm(target):
            other_hit = True; break
    if other_hit:
        return 'waiting_sync', None, 'same_body_only_in_other_session_not_linked', ''
    return 'waiting_sync', None, 'preview_not_in_room_events_yet', 'may_be_unsynced_or_truncated_preview'


def _event_key_for(db, eid):
    if eid is None:
        return None
    r = db.execute('select message_key from events where id=?', (eid,)).fetchone()
    return r[0] if r and r[0] else None


def _check_open_batch_before_close(db, room_hash, room_id, task_id=None, title='', unread=0,
                                   preview_hash=None, preview_text=None, linked_event_id=None,
                                   preview_matched=True, explicit_baseline_event_id=None,
                                   require_new=False, update_batch_first=False, sync_mode_used='natural_open'):
    """P0-01 + P0-02 (Round 7): Unified completion gate via `auto_sync.finalize_task_and_batch_state()`.
    NEVER evaluates against stale batch unread demand and NEVER bypasses integrity verification."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_batches'").fetchone():
        if not update_batch_first:
            return True, None
    fin = auto_sync.finalize_task_and_batch_state(
        db,
        task_id=task_id,
        room_id=room_id,
        room_hash=room_hash,
        title=title or '',
        unread=int(unread or 0),
        preview_hash=preview_hash,
        preview_text=preview_text or '',
        linked_event_id=linked_event_id,
        preview_matched=bool(preview_matched),
        sync_mode_used=sync_mode_used,
        explicit_baseline_event_id=explicit_baseline_event_id,
        require_new=bool(require_new),
        update_batch_first=bool(update_batch_first),
        update_task=False,
    )
    if fin.get('can_complete'):
        return True, None
    return False, (fin.get('reason') or fin.get('integrity_status') or 'batch_incomplete')


def _upsert_sync_task(db, source, room_hash, room_id, title, preview, preview_hash, ptime, unread, status, linked, reason,
                      require_new=False, floor_event_id=None, explicit_baseline_event_id=None):
    """P0-01 + P0-02 (Round 7): Strict unified ordering for task + batch integrity:
    discover delta -> resolve pre-burst baseline -> update/create batch with latest unread ->
    evaluate integrity via finalize_task_and_batch_state() -> update task state."""
    psender = _extract_preview_sender(preview)
    no_sync = _is_no_sync_session(title, preview, unread, room_id)
    unr = max(0, int(unread or 0))

    old = db.execute(
        """select id,preview_version,preview_hash,preview_sender,preview_time,unread,task_state,linked_event_id,retry_count,
                  last_confirmed_event_id,last_confirmed_message_key,last_confirmed_preview_version,coalesce(awaiting_new_event,0)
           from session_sync_tasks where source=? and room_hash=?""",
        (source, room_hash),
    ).fetchone()
    linked_key = _event_key_for(db, linked)

    if old is None:
        changes = ['new_session']
        if unr > 0:
            changes.append('unread_present')
        has_demand = bool(unr > 0 or require_new)
        eff_base = explicit_baseline_event_id if explicit_baseline_event_id is not None else floor_event_id
        # Insert task row first so batch can bind task_id cleanly, then run unified batch update + integrity check!
        init_last_ev = floor_event_id
        init_last_key = _event_key_for(db, floor_event_id)
        new_tid = db.execute(
            """insert into session_sync_tasks(source,room_hash,room_id,title,preview_version,preview_hash,preview_text,
               preview_sender,preview_time,unread,change_kinds,priority,task_state,outcome_category,retry_count,
               linked_event_id,last_confirmed_event_id,last_confirmed_message_key,last_confirmed_preview_version,
               awaiting_new_event,last_processed_at,completed_at,last_result)
               values(?,?,?,?,1,?,?,?,?,?,?,1,'waiting_recheck','preview_only',1,?,?,?,?,1,current_timestamp,null,?)""",
            (source, room_hash, room_id, title, preview_hash, preview or None, psender or None, ptime or None,
             unr, json.dumps(changes, ensure_ascii=False), linked, init_last_ev, init_last_key, None, reason),
        ).lastrowid

        batch_allows_close = True
        eff_reason = reason
        if has_demand or linked:
            batch_allows_close, batch_gap = _check_open_batch_before_close(
                db, room_hash, room_id, task_id=new_tid, title=title, unread=unr,
                preview_hash=preview_hash, preview_text=preview, linked_event_id=linked,
                preview_matched=bool(linked), explicit_baseline_event_id=eff_base,
                require_new=has_demand, update_batch_first=has_demand,
            )
            if not batch_allows_close:
                eff_reason = batch_gap or reason
        elif room_id is not None and not no_sync:
            # Waiting room with preview not yet matched (unread=0): do not create spurious batch unless unread > 0
            pass

        can_complete = bool(linked and batch_allows_close)
        if can_complete:
            tstate, outcome, prio = 'completed_full_body', 'full_body_synced', 3
        elif no_sync and not has_demand:
            tstate, outcome, prio = 'no_sync_needed', 'no_sync_needed', 3
        elif room_id is None:
            tstate, outcome, prio = 'awaiting_open', 'platform_limited', (0 if unr > 0 else 2)
        else:
            tstate, outcome, prio = 'waiting_recheck', 'preview_only', (0 if unr > 0 else 1)

        db.execute(
            """update session_sync_tasks set priority=?, task_state=?, outcome_category=?, retry_count=?,
               last_confirmed_event_id=?, last_confirmed_message_key=?, last_confirmed_preview_version=?,
               awaiting_new_event=?, completed_at=case when ? then current_timestamp else null end,
               last_result=? where id=?""",
            (prio, tstate, outcome, 0 if can_complete else 1,
             linked if can_complete else init_last_ev,
             linked_key if can_complete else init_last_key,
             1 if can_complete else None,
             0 if can_complete else (1 if (has_demand or not batch_allows_close) else 0),
             1 if can_complete else 0, eff_reason, new_tid),
        )
        return True, changes

    (tid, pver, old_ph, old_ps, old_pt, old_unr, old_st, old_link, retries,
     last_ev, last_key, last_pver, awaiting_new) = old
    changes, delta_req_new, _, _ = _analyze_task_delta(old, preview_hash, psender, ptime, unr)
    need_new = bool(require_new or delta_req_new)
    eff_base = explicit_baseline_event_id if explicit_baseline_event_id is not None else (last_ev or old_link or floor_event_id)

    if not changes:
        # 静态轮询（R707）：绝不重复累计未读需求；仅核对已有未完成批次是否现已满足完整闭环。
        batch_allows_close = True
        eff_reason = reason
        if linked or old_st == 'completed_full_body':
            batch_allows_close, batch_gap = _check_open_batch_before_close(
                db, room_hash, room_id, task_id=tid, title=title, unread=unr,
                preview_hash=preview_hash, preview_text=preview, linked_event_id=linked,
                preview_matched=bool(linked), explicit_baseline_event_id=eff_base,
                require_new=False, update_batch_first=False,
            )
            if not batch_allows_close:
                eff_reason = batch_gap or reason
        if linked and batch_allows_close and (linked != old_link or old_st != 'completed_full_body'):
            db.execute(
                """update session_sync_tasks set room_id=coalesce(?,room_id),task_state='completed_full_body',
                   outcome_category='full_body_synced',priority=3,linked_event_id=?,last_confirmed_event_id=?,
                   last_confirmed_message_key=?,last_confirmed_preview_version=?,awaiting_new_event=0,
                   last_processed_at=current_timestamp,completed_at=current_timestamp,last_result=? where id=?""",
                (room_id, linked, linked, linked_key, pver, eff_reason, tid),
            )
        elif not batch_allows_close:
            db.execute(
                """update session_sync_tasks set room_id=coalesce(?,room_id),task_state='waiting_recheck',
                   outcome_category='preview_only',linked_event_id=coalesce(?,linked_event_id),
                   awaiting_new_event=1,completed_at=null,
                   last_processed_at=current_timestamp,last_result=? where id=?""",
                (room_id, linked, eff_reason, tid),
            )
        elif room_id is not None and old_st == 'awaiting_open':
            tstate = 'waiting_recheck'
            outcome = 'preview_only'
            prio = 0 if unr > 0 else 1
            db.execute(
                """update session_sync_tasks set room_id=?,task_state=?,outcome_category=?,priority=?,
                   last_processed_at=current_timestamp,last_result=? where id=?""",
                (room_id, tstate, outcome, prio, eff_reason, tid),
            )
        return False, []

    # 仅时间跨日/相对时间刷新且无其他变化：同步更新时间显示，不误置 waiting_recheck，绝不创建 0/0 空批次。
    if changes == ['time_format_refresh'] and (not need_new or unr == 0):
        db.execute(
            """update session_sync_tasks set preview_time=?,change_kinds=?,last_processed_at=current_timestamp where id=?""",
            (ptime or None, json.dumps(changes, ensure_ascii=False), tid),
        )
        return False, changes

    # P0-01 (Build 4047): 本人发送消息后的 0 未读预览已直接关联到最新正式 self 事件且当前无未完成批次时，
    # 不得将本人发送误当作对方未读批次写入 session_sync_batches。
    if (unr == 0 and linked is not None and room_id is not None and not awaiting_new
            and 'unread_increased' not in changes and 'unread_present' not in changes):
        has_open_b = bool(db.execute(
            "SELECT 1 FROM session_sync_batches WHERE (room_hash=? OR room_id=?) AND superseded_by_batch_id IS NULL "
            "AND coalesce(history_isolated,0)=0 "
            "AND (batch_state IN ('open','syncing','partial_gap','identity_unconfirmed','failed') "
            "     OR coalesce(integrity_status,'waiting_evidence') != 'complete_verified') LIMIT 1",
            (room_hash, room_id),
        ).fetchone()) if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_batches'").fetchone() else False
        if not has_open_b:
            ev_dir = db.execute("SELECT direction FROM context_events WHERE id=? AND room=?", (linked, room_id)).fetchone()
            if ev_dir and ev_dir[0] == 'self':
                new_pver = pver + 1
                db.execute(
                    """update session_sync_tasks set room_id=coalesce(?,room_id),title=?,preview_version=?,preview_hash=?,
                       preview_text=?,preview_sender=?,preview_time=?,unread=0,change_kinds=?,priority=3,
                       task_state='completed_full_body',outcome_category='full_body_synced',retry_count=0,
                       linked_event_id=?,last_confirmed_event_id=?,last_confirmed_message_key=?,
                       last_confirmed_preview_version=?,awaiting_new_event=0,last_changed_at=current_timestamp,
                       last_processed_at=current_timestamp,completed_at=current_timestamp,last_result=? where id=?""",
                    (room_id, title, new_pver, preview_hash, preview or None, psender or None, ptime or None,
                     json.dumps(changes, ensure_ascii=False), linked, linked, linked_key, new_pver, reason or 'self_tail_synced', tid),
                )
                return True, changes

    # Phase 4 R1 P0-01: 已完成任务的纯未读下降/清零（相同预览、无新增需求、无未完成批次）-> 仅更新 unread，严禁新建 0/0 空批次或重开任务！
    if (old_st == 'completed_full_body' and not need_new and unr < int(old_unr or 0)
            and set(changes).issubset({'unread_decreased', 'time_format_refresh'})):
        has_open_b = bool(db.execute(
            "SELECT 1 FROM session_sync_batches WHERE room_hash=? AND superseded_by_batch_id IS NULL "
            "AND coalesce(history_isolated,0)=0 "
            "AND (batch_state IN ('open','syncing','partial_gap','identity_unconfirmed','failed') "
            "     OR coalesce(integrity_status,'waiting_evidence') != 'complete_verified') LIMIT 1",
            (room_hash,),
        ).fetchone()) if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_batches'").fetchone() else False
        if not has_open_b:
            db.execute(
                """update session_sync_tasks set unread=?, preview_time=coalesce(?,preview_time),
                   change_kinds=?, last_processed_at=current_timestamp where id=?""",
                (unr, ptime or None, json.dumps(changes, ensure_ascii=False), tid),
            )
            return False, changes

    # P0-01 核心修正顺序：先将最新未读与预览变化写入批次，再统一执行完整性评估，绝不使用旧需求判定完成！
    has_demand = bool(unr > 0 or need_new or awaiting_new or 'unread_decreased' in changes or 'unread_increased' in changes or 'preview_changed' in changes)
    batch_allows_close, batch_gap = _check_open_batch_before_close(
        db, room_hash, room_id, task_id=tid, title=title, unread=unr,
        preview_hash=preview_hash, preview_text=preview, linked_event_id=linked,
        preview_matched=bool(linked), explicit_baseline_event_id=eff_base,
        require_new=bool(need_new or unr > 0), update_batch_first=has_demand,
    )
    eff_reason = reason if batch_allows_close else (batch_gap or reason)

    new_pver = pver + 1
    can_complete = bool(linked and batch_allows_close)
    if can_complete:
        tstate, outcome, prio = 'completed_full_body', 'full_body_synced', 3
    elif no_sync and not has_demand:
        tstate, outcome, prio = 'no_sync_needed', 'no_sync_needed', 3
    elif room_id is None:
        tstate, outcome, prio = 'awaiting_open', 'platform_limited', (0 if unr > 0 else 2)
    else:
        tstate, outcome, prio = 'waiting_recheck', 'preview_only', (0 if unr > 0 else 1)

    new_prio = 0 if (unr > 0 or 'preview_changed' in changes or 'unread_increased' in changes or 'time_changed' in changes) and not can_complete else prio
    new_last_ev = linked if can_complete else (last_ev or old_link)
    new_last_key = linked_key if can_complete else last_key
    new_last_pver = new_pver if can_complete else last_pver
    new_awaiting = 0 if can_complete else (1 if need_new or awaiting_new or not batch_allows_close else 0)
    db.execute(
        """update session_sync_tasks set room_id=coalesce(?,room_id),title=?,preview_version=?,preview_hash=?,
           preview_text=?,preview_sender=?,preview_time=?,unread=?,change_kinds=?,priority=?,task_state=?,
           outcome_category=?,retry_count=?,linked_event_id=?,last_confirmed_event_id=?,last_confirmed_message_key=?,
           last_confirmed_preview_version=?,awaiting_new_event=?,last_changed_at=current_timestamp,
           last_processed_at=current_timestamp,
           completed_at=case when ? then current_timestamp else null end,
           last_result=? where id=?""",
        (room_id, title, new_pver, preview_hash, preview or None, psender or None, ptime or None,
         unr, json.dumps(changes, ensure_ascii=False), new_prio, tstate, outcome,
         0 if can_complete else (retries + 1), linked, new_last_ev, new_last_key, new_last_pver, new_awaiting,
         1 if can_complete else 0, eff_reason, tid),
    )
    return True, changes


def sync_tasks_from_discovered(db):
    """确保已有 v2 discovered_sessions/discovery_messages 补齐进持久化任务队列（幂等，不覆盖已有任务的等待状态）。"""
    ensure_tables(db)
    rows = db.execute(
        """select d.source,d.room_hash,d.room_id,d.title,d.preview_hash,d.preview_time,d.unread,d.status,d.status_reason,
                  m.preview_hint,m.preview_norm,m.linked_event_id
           from discovered_sessions d
           left join discovery_messages m on m.source=d.source and m.room_hash=d.room_hash
                and m.preview_hash=d.preview_hash and m.parse_version>=2 and m.status!='superseded'
           where d.parse_version>=2 and d.preview_hash is not null
             and not exists(select 1 from session_sync_tasks t where t.source=d.source and t.room_hash=d.room_hash)"""
    ).fetchall()
    for src, rhash, rid, title, phash, ptime, unread, st, rsn, phint, pnorm, linked in rows:
        preview = phint or pnorm or ''
        _upsert_sync_task(db, src, rhash, rid, title or '', preview, phash, ptime or '', unread or 0, st, linked, rsn or '')


def _recover_badge_link(db, task_id, expected_mid=None):
    # Old workers sometimes reopened a verified cumulative badge on a static poll.
    # Repair its original association only. Never claim a newer bubble or enqueue it.
    pair = auto_sync.confirmed_badge_link(db, task_id, detached=True)
    if not pair or (expected_mid is not None and pair[0] != expected_mid):
        return None
    mid,eid=pair
    db.execute('''UPDATE discovery_messages SET linked_event_id=?,status='matched',
        reason='restored_verified_badge',matched_at=current_timestamp WHERE id=?''',(eid,mid))
    db.execute('''UPDATE discovered_sessions SET status='matched',status_reason='restored_verified_badge'
        WHERE (source,room_hash)=(SELECT source,room_hash FROM session_sync_tasks WHERE id=?)''',(task_id,))
    db.execute('''UPDATE session_sync_tasks SET task_state='completed_full_body',priority=3,
        outcome_category='full_body_synced',awaiting_new_event=0,completed_at=current_timestamp,
        last_result='restored_verified_badge' WHERE id=?''',(task_id,))
    return eid


def discover(db, payload, source='session_list', current_room=None, new_event_ids=None, migrate=True, *, growth_only=None):
    ensure_tables(db)
    if migrate:
        _migrate_legacy(db)
    parsed = parse_sessions(payload)
    diag = parsed['diag']
    counts = {'rows': diag['raw_nodes'], 'session_rows': len(parsed['sessions']), 'containers': diag['containers'],
              'raw_blocks': diag['blocks'], 'linked': 0, 'waiting': 0, 'unchanged': 0, 'preview_only': 0,
              'matched': 0, 'inserted': 0, 'ambiguous': 0, 'title_only': 0, 'discovered': 0, 'unavailable': 0,
              'valid_previews': 0, 'duplicate_titles': diag['duplicate_titles']}
    changed_sessions = 0
    hints = []
    linked_hints = []
    observed_at = time.time()
    if growth_only is not None and (not payload.get('ok') or diag['duplicate_titles']):
        return counts
    with db:
        for s in parsed['sessions']:
            title = s['title']; preview = s.get('preview') or ''; ptime = s.get('preview_time') or ''
            if growth_only is not None:
                target=growth_only.get(title)
                if (not target or s.get('confidence')!='high' or not s.get('unread_visible') or s.get('unread',0)<=target[1]
                        or not preview or preview.startswith('[草稿]') or _extract_preview_sender(preview)=='self'):
                    continue
            room_hash = h(title)
            prow = db.execute('select min(id) from conversations where title=? having count(*)=1', (title,)).fetchone()
            room_id = prow[0] if prow else None
            if growth_only is not None and room_id!=target[0]:
                continue
            prev = db.execute("select id,preview_hash,status,room_id from discovered_sessions where room_hash=? and source=? and coalesce(parse_version,1)>=2", (room_hash, source)).fetchone()
            prev_hash = prev[1] if prev else None
            preview_norm = norm(clean_preview(preview)) if preview else ''
            if not preview_norm and '[交互卡片消息]' in str(preview or ''):
                preview_norm = _strip_preview_badges(preview)
            preview_hash = h(preview_norm) if preview_norm else None
            if growth_only is not None and not preview_hash:
                continue
            time_hash = h(ptime) if ptime else None
            evid = ''
            req_new = False
            if not preview_hash:
                status, linked, reason = 'discovered', None, 'title_only_no_preview'
                counts['title_only'] += 1; counts['discovered'] += 1
            else:
                counts['valid_previews'] += 1
                old_task = db.execute(
                    """select id,preview_version,preview_hash,preview_sender,preview_time,unread,task_state,linked_event_id,retry_count,
                              last_confirmed_event_id,last_confirmed_message_key,last_confirmed_preview_version,coalesce(awaiting_new_event,0)
                       from session_sync_tasks where source=? and room_hash=?""",
                    (source, room_hash),
                ).fetchone()
                if growth_only is not None and (not old_task or old_task[5]!=target[1] or old_task[6]!='waiting_recheck'):
                    continue
                psender = _extract_preview_sender(preview)
                _changes, req_new, min_ev_id, excl_key = _analyze_task_delta(old_task, preview_hash, psender, ptime, s.get('unread', 0))
                # 首次发现且未读>0但本次并无对应新入库事件时，不得直接把已有旧尾行当成新未读全文已同步。
                if old_task is None and int(s.get('unread', 0) or 0) > 0 and room_id is not None and not new_event_ids:
                    cur_tail = db.execute("select max(id) from canonical_events where room=?", (room_id,)).fetchone()
                    if cur_tail and cur_tail[0] is not None:
                        req_new = True
                        min_ev_id = cur_tail[0]
                status, linked, reason, evid = resolve_preview(
                    db, room_id, preview, new_event_ids, min_event_id=min_ev_id, exclude_message_key=excl_key
                )
                # P0-01 (Build 4047): Already-confirmed latest `self` tail preview reappearing after
                # time-format aging / restart / switch with unread==0 must NOT demand a non-existent new event.
                if (linked is None and reason == 'new_preview_requires_new_event' and room_id is not None
                        and int(s.get('unread', 0) or 0) == 0 and old_task is not None and old_task[9] is not None
                        and not (set(_changes) & {'preview_changed', 'sender_changed', 'unread_increased', 'unread_present'})):
                    tail_self = db.execute(
                        "SELECT id, body, direction, message_key FROM context_events "
                        "WHERE room=? AND position IS NOT NULL ORDER BY position DESC, id DESC LIMIT 1",
                        (room_id,),
                    ).fetchone()
                    if (tail_self and tail_self[0] == old_task[9] and tail_self[2] == 'self'
                            and tail_self[3] and (not old_task[10] or tail_self[3] == old_task[10])
                            and norm(tail_self[1]) == norm(clean_preview(preview))):
                        pw_cnt = db.execute("SELECT count(*) FROM pending_work WHERE room=?", (room_id,)).fetchone()[0] if db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='pending_work'"
                        ).fetchone() else 0
                        sg_cnt = db.execute("SELECT count(*) FROM sync_gaps WHERE room=? AND state!='resolved'", (room_id,)).fetchone()[0] if db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_gaps'"
                        ).fetchone() else 0
                        if pw_cnt == 0 and sg_cnt == 0:
                            status, linked, reason, evid = 'matched', tail_self[0], 'existing_self_tail_confirmed', 'self_tail_verified'
                            req_new = False
                unchanged = bool(prev_hash and prev_hash == preview_hash and not _changes)
                if unchanged and old_task and old_task[6]=='waiting_recheck' and old_task[12]:
                    prior = _recover_badge_link(db, old_task[0])
                    if prior:
                        status,linked,reason,evid='matched',prior,'restored_verified_badge','prior_confirmed_link'
                        req_new=False
                # A new bubble may precede its badge. A still-unchanged sidebar
                # observation cannot move an already confirmed link to its twin.
                if (unchanged and old_task and old_task[6]=='completed_full_body'
                        and old_task[7]==old_task[9] and old_task[9] and linked and linked!=old_task[9]
                        and not req_new and db.execute('''SELECT 1 FROM context_events a
                            JOIN context_events b ON b.room=a.room AND b.position>a.position
                            JOIN discovery_messages d ON d.room_id=a.room AND d.linked_event_id=a.id
                            WHERE a.room=? AND a.id=? AND b.id=? AND a.message_key=?
                              AND a.message_key<>b.message_key AND a.body=b.body AND a.direction=b.direction
                              AND d.source=? AND d.room_hash=? AND d.preview_hash=? AND d.preview_time IS ?
                              AND d.status IN ('matched','inserted') AND d.unread=?''',
                            (room_id,old_task[9],linked,old_task[10],source,room_hash,preview_hash,
                             ptime or None,old_task[5])).fetchone()):
                    status,linked,reason,evid='matched',old_task[9],'unchanged_preview_kept','prior_confirmed_link'
                if unchanged:
                    counts['unchanged'] += 1
                if status == 'matched' or status == 'inserted':
                    counts['linked'] += 1; counts[status] += 1
                elif status == 'ambiguous':
                    counts['ambiguous'] += 1; counts['waiting'] += 1
                elif status == 'preview_only':
                    counts['preview_only'] += 1; counts['waiting'] += 1
                else:
                    counts['waiting'] += 1
            if not preview_hash:
                db.execute("update discovery_messages set status='superseded' where room_hash=? and source=? and status in ('waiting_sync','preview_only','ambiguous')",(room_hash,source))
            if preview_hash:
                fp = h('v2|' + source + '|' + room_hash + '|' + preview_hash + '|' + (time_hash or ''))
                oldmsg = db.execute('select id,status,linked_event_id from discovery_messages where source=? and fingerprint=?', (source, fp)).fetchone()
                msg_status = status if status in ('matched', 'inserted', 'ambiguous', 'preview_only', 'waiting_sync') else 'waiting_sync'
                db.execute('''insert into discovery_messages(source,room_hash,fingerprint,preview_time,unread,linked_event_id,status,
                              room_id,preview_hash,reason,parse_version,preview_norm,evidence,matched_at,last_seen)
                              values(?,?,?,?,?,?,?,?,?,?,?,?,?,case when ? then current_timestamp else null end,current_timestamp)
                              on conflict(source,fingerprint) do update set
                              preview_time=excluded.preview_time,unread=excluded.unread,
                              linked_event_id=excluded.linked_event_id,status=excluded.status,
                              room_id=coalesce(excluded.room_id,discovery_messages.room_id),
                              preview_hash=excluded.preview_hash,reason=excluded.reason,
                              parse_version=excluded.parse_version,preview_norm=excluded.preview_norm,
                              evidence=coalesce(nullif(excluded.evidence,''),discovery_messages.evidence),
                              matched_at=case when excluded.linked_event_id is null then null when excluded.linked_event_id=discovery_messages.linked_event_id then discovery_messages.matched_at else excluded.matched_at end,last_seen=current_timestamp''',
                           (source, room_hash, fp, ptime or None, s.get('unread', 0), linked, msg_status,
                            room_id, preview_hash, reason, PARSE_VERSION, preview_norm, evid if preview_hash else '',
                            bool(linked)))
                db.execute('update discovery_messages set preview_hint=? where source=? and fingerprint=?',(preview,source,fp))
                db.execute("update discovery_messages set status='superseded',reason=coalesce(reason,'preview_changed_snapshot') where source=? and room_hash=? and fingerprint<>? and coalesce(parse_version,1)>=2 and status<>'superseded'", (source, room_hash, fp))
                if oldmsg is None:
                    changed_sessions += 1
            db.execute('''insert into discovered_sessions(room_hash,title,preview_hash,unread,preview_time,source,
                          first_seen,last_seen,status,room_id,parse_version,time_hash,status_reason,unread_visible,preview_len)
                          values(?,?,?,?,?,?,current_timestamp,current_timestamp,?,?,?,?,?,?,?)
                          on conflict(room_hash,source) do update set
                          title=excluded.title,preview_hash=excluded.preview_hash,unread=excluded.unread,
                          preview_time=excluded.preview_time,last_seen=current_timestamp,status=excluded.status,
                          room_id=excluded.room_id,parse_version=excluded.parse_version,time_hash=excluded.time_hash,
                          status_reason=excluded.status_reason,unread_visible=excluded.unread_visible,preview_len=excluded.preview_len''',
                       (room_hash, title, preview_hash, s.get('unread', 0), ptime or None, source,
                        status, room_id, PARSE_VERSION, time_hash, reason, int(bool(s.get('unread_visible'))), len(preview or '')))
            if preview_hash:
                # Resolve pre-burst trusted baseline so newly inserted messages NEVER become their own baseline!
                pre_base_id = None
                if old_task is not None and old_task[9] is not None:
                    pre_base_id = old_task[9]
                elif room_id is not None and new_event_ids:
                    min_new_id = min(int(x) for x in new_event_ids)
                    pb_r = db.execute(
                        "select id from context_events where room=? and id<? and position is not null order by position desc, id desc limit 1",
                        (room_id, min_new_id),
                    ).fetchone()
                    if pb_r:
                        pre_base_id = pb_r[0]
                elif min_ev_id is not None:
                    pre_base_id = min_ev_id
                elif room_id is not None and linked is not None and int(s.get('unread', 0) or 0) > 0:
                    lpos = db.execute("select position from events where id=?", (linked,)).fetchone()
                    if lpos and lpos[0] is not None:
                        pb_r = db.execute(
                            "select id from context_events where room=? and position<? order by position desc, id desc limit 1",
                            (room_id, lpos[0]),
                        ).fetchone()
                        if pb_r:
                            pre_base_id = pb_r[0]
                revised, changes = _upsert_sync_task(
                    db, source, room_hash, room_id, title, preview, preview_hash, ptime, s.get('unread', 0),
                    status, linked, reason, require_new=req_new, floor_event_id=min_ev_id,
                    explicit_baseline_event_id=pre_base_id,
                )
                if (source == 'session_list' and payload.get('ok') and revised and room_id and psender != 'self'
                        and not preview.startswith('[草稿]') and not diag['duplicate_titles']
                        and (set(changes) & {'unread_present','unread_increased','preview_changed'})):
                    sid, rev = db.execute('SELECT id,preview_version FROM session_sync_tasks WHERE source=? AND room_hash=?',
                                          (source,room_hash)).fetchone()
                    if not linked:
                        hints.append((room_id,title,preview,s.get('unread',0),sid,rev,observed_at))
                    elif reason in ('unique_tail_body_match','unique_tail_prefix_match'):
                        linked_hints.append((room_id,linked,sid,rev,observed_at,
                                             current_room == title and status == 'inserted',
                                             reason == 'unique_tail_prefix_match'))
        # 已存在的等待记录随新事件到达或当前会话自然打开重新核对（只看变化/当前会话，不无差别全量空转）
        if new_event_ids or current_room:
            reconcile_discovery(db, new_event_ids=new_event_ids, current_room=current_room)
        if growth_only is None:
            cur = stats(db)
            db.execute("insert or replace into sync_state(key,value) values('discovery_last',?)",
                       (json.dumps({'at': time.time(), 'ok': bool(payload.get('ok')), 'reason': payload.get('reason'),
                                    'parse_version': PARSE_VERSION, 'diag': diag, **counts, **cur}, ensure_ascii=False),))
    # Do not let a busy or deduplicated navigation queue erase intermediate previews.
    if hints:
        import background_ops
        counts['list_hints'] = sum(background_ops.record_list_hint(db,*hint) for hint in hints)
    if linked_hints:
        import notification_watcher as nw
        counts['linked_list_hints'] = sum(nw.record_linked_list_evidence(db,*hint) for hint in linked_hints)
    if growth_only is None:
        counts['stats'] = stats(db)
    return counts


def reconcile_discovery(db, new_event_ids=None, current_room=None):
    """Revisit pending previews after the room is naturally opened or receives new events."""
    ensure_tables(db)
    sync_tasks_from_discovered(db)
    db.execute("""update discovered_sessions set room_id=(select min(id) from conversations where title=discovered_sessions.title having count(*)=1)
        where parse_version>=2 and room_id is null and 1=(select count(*) from conversations where title=discovered_sessions.title)""")
    db.execute("""update discovery_messages set room_id=(select d.room_id from discovered_sessions d
        where d.room_hash=discovery_messages.room_hash and d.source=discovery_messages.source and d.parse_version>=2)
        where parse_version>=2 and room_id is null and status='preview_only'""")
    db.execute("""update session_sync_tasks set room_id=(select min(id) from conversations where title=session_sync_tasks.title having count(*)=1)
        where room_id is null and 1=(select count(*) from conversations where title=session_sync_tasks.title)""")
    db.execute("""update discovery_messages set linked_event_id=null,status='ambiguous',reason='tail_under_review',
        evidence='previous_link_'||linked_event_id,matched_at=null where linked_event_id in
        (select event_id from event_review where kind!='cleared') and status in ('matched','inserted')""")
    db.execute("""update discovered_sessions set status='ambiguous',status_reason='tail_under_review' where exists
        (select 1 from discovery_messages m where m.source=discovered_sessions.source and m.room_hash=discovered_sessions.room_hash
        and m.preview_hash=discovered_sessions.preview_hash and m.status='ambiguous' and m.reason='tail_under_review')""")
    db.execute("""update session_sync_tasks set linked_event_id=null,task_state='waiting_recheck',
        outcome_category='preview_only',awaiting_new_event=1,completed_at=null,last_result='tail_under_review'
        where linked_event_id in (select event_id from event_review where kind!='cleared')""")
    target_rooms = set()
    if current_room:
        r = db.execute('select min(id) from conversations where title=? having count(*)=1', (current_room,)).fetchone()
        if r:
            target_rooms.add(r[0])
    if new_event_ids:
        for (rid,) in db.execute('select distinct room from events where id in (%s)' % ','.join('?' * len(new_event_ids)), tuple(new_event_ids)):
            target_rooms.add(rid)
    q = """select id,room_id,coalesce(preview_hint,preview_norm),preview_hash,fingerprint,source,room_hash,status
        from discovery_messages where exists(select 1 from discovered_sessions d where d.source=discovery_messages.source
        and d.room_hash=discovery_messages.room_hash and d.preview_hash=discovery_messages.preview_hash
        and d.preview_time is discovery_messages.preview_time) and parse_version>=2 and linked_event_id is null and room_id is not null
        and status in ('waiting_sync','preview_only','ambiguous') and (preview_hint is not null or status!='ambiguous')"""
    args = []
    if target_rooms:
        q += " and room_id in (%s)" % ','.join('?' * len(target_rooms))
        args.extend(sorted(target_rooms))
    rows = db.execute(q, args).fetchall()
    # A delayed binding must never overwrite a newer preview with identical text.
    current = {(src, rh, ph, pt) for src, rh, ph, pt in db.execute('select source,room_hash,preview_hash,preview_time from discovered_sessions where parse_version>=2')}
    updated = 0
    for mid, room_id, pnorm, phash, fp, source, rhash, old_status in rows:
        if not pnorm:
            continue
        observed = db.execute('select preview_time from discovery_messages where id=?', (mid,)).fetchone()
        if not observed or (source, rhash, phash, observed[0]) not in current:
            continue
        trow = db.execute(
            """select last_confirmed_event_id,last_confirmed_message_key,coalesce(awaiting_new_event,0),preview_version,id
               from session_sync_tasks where source=? and room_hash=?""",
            (source, rhash),
        ).fetchone()
        if trow and trow[2] and _recover_badge_link(db, trow[4], mid):
            updated += 1
            continue
        min_ev_id = trow[0] if (trow and trow[2]) else None
        excl_key = trow[1] if (trow and trow[2]) else None
        pver = trow[3] if trow else 1
        status, linked, reason, evid = resolve_preview(
            db, room_id, pnorm, new_event_ids, min_event_id=min_ev_id, exclude_message_key=excl_key
        )
        if not linked:
            db.execute('update discovery_messages set status=?,reason=?,evidence=? where id=?', (status, reason, evid, mid))
            db.execute('update discovered_sessions set status=?,status_reason=? where room_hash=? and source=? and preview_hash=?', (status, reason, rhash, source, phash))
            db.execute(
                """update session_sync_tasks set room_id=coalesce(?,room_id),task_state='waiting_recheck',
                   outcome_category='preview_only',retry_count=retry_count+1,last_processed_at=current_timestamp,
                   last_result=? where source=? and room_hash=? and preview_hash=? and linked_event_id is null""",
                (room_id, reason, source, rhash, phash),
            )
        if linked:
            linked_key = _event_key_for(db, linked)
            # P0-01 + P0-02: Verify ANY active/failed/unverified incoming batch integrity via unified gate BEFORE closing!
            batch_ok, batch_gap_reason = _check_open_batch_before_close(
                db, rhash, room_id, linked_event_id=linked, preview_matched=True,
                update_batch_first=False, sync_mode_used='natural_open',
            )
            with db:
                db.execute("update discovery_messages set linked_event_id=?,status=?,reason=?,evidence=?,matched_at=current_timestamp,last_seen=current_timestamp where id=?", (linked, status, reason, evid, mid))
                db.execute("update discovered_sessions set status=?,status_reason=?,last_seen=current_timestamp where room_hash=? and source=? and preview_hash=? and coalesce(parse_version,1)>=2", (status, reason, rhash, source, phash))
                if batch_ok:
                    db.execute(
                        """update session_sync_tasks set room_id=coalesce(?,room_id),task_state='completed_full_body',
                           outcome_category='full_body_synced',priority=3,linked_event_id=?,
                           last_confirmed_event_id=?,last_confirmed_message_key=?,last_confirmed_preview_version=?,
                           awaiting_new_event=0,last_processed_at=current_timestamp,
                           completed_at=current_timestamp,last_result=? where source=? and room_hash=? and preview_hash=?""",
                        (room_id, linked, linked, linked_key, pver, reason, source, rhash, phash),
                    )
                else:
                    db.execute(
                        """update session_sync_tasks set room_id=coalesce(?,room_id),task_state='waiting_recheck',
                           outcome_category='preview_only',linked_event_id=?,
                           awaiting_new_event=1,last_processed_at=current_timestamp,
                           last_result=? where source=? and room_hash=? and preview_hash=?""",
                        (room_id, linked, batch_gap_reason or 'batch_incomplete_gap', source, rhash, phash),
                    )
                updated += 1
    return updated


def stats(db):
    ensure_tables(db)
    sync_tasks_from_discovered(db)
    db.execute("""create view if not exists preview_work as select d.id,d.room_id,d.source,d.room_hash,d.status_reason,
        case when d.unread>0 then 0 when d.status='waiting_sync' then 1 else 2 end priority,
        case when d.status='ambiguous' then 'verify_sender_or_tail' when d.room_id is null then 'await_open'
        else 'recheck_full_body' end action from discovered_sessions d where d.parse_version>=2
        and d.preview_hash is not null and d.status in ('preview_only','waiting_sync','ambiguous')""")
    srows = db.execute("select status,count(*) from discovered_sessions where coalesce(parse_version,1)>=2 group by status").fetchall()
    mrows = db.execute("select status,count(*) from discovery_messages where coalesce(parse_version,1)>=2 group by status").fetchall()
    legacy = db.execute("select count(*) from discovered_sessions where coalesce(parse_version,1)<2").fetchone()[0]
    sessions = {k: v for k, v in srows}
    messages = {k: v for k, v in mrows}
    active_sessions = sum(sessions.values())
    valid_previews = sum(v for k, v in messages.items() if k != 'superseded')
    linked = messages.get('matched', 0) + messages.get('inserted', 0)
    waiting_full = messages.get('waiting_sync', 0) + messages.get('preview_only', 0) + messages.get('ambiguous', 0)
    confirmed_rooms = db.execute("select count(distinct room_id) from discovered_sessions where coalesce(parse_version,1)>=2 and room_id is not null").fetchone()[0]
    reasons = dict(db.execute("select reason,count(*) from discovery_messages where parse_version>=2 and status in ('preview_only','waiting_sync','ambiguous') group by reason"))
    outcomes = dict(db.execute("select outcome_category,count(*) from session_sync_tasks group by outcome_category"))
    task_states = dict(db.execute("select task_state,count(*) from session_sync_tasks group by task_state"))
    return {'waiting_reasons': reasons, 'discovered_sessions': active_sessions, 'session_status': sessions, 'message_status': messages,
            'legacy_candidates': legacy, 'confirmed_rooms': confirmed_rooms, 'valid_previews': valid_previews,
            'matched_messages': linked, 'waiting_full_body': waiting_full,
            'sync_task_outcomes': outcomes, 'sync_task_states': task_states}


def notification_payload():
    """P0-08 (Build 4032): Probe macOS Notification Center AX & DingTalk toast windows (strictly DingTalk-only, zero clicks)."""
    try:
        import notification_watcher as NW
        pr = NW.probe_notifications()
        if pr.get('ok'):
            return {'ok': True, 'reason': 'ok', 'rows': pr.get('notifications') or [], 'source': pr.get('source') or 'notification_ax', 'nc_running': bool(pr.get('nc_process_running'))}
        return {'ok': False, 'reason': pr.get('reason') or 'notification_probe_unavailable', 'rows': [], 'source': 'notification_ax'}
    except Exception as e:
        return {'ok': False, 'reason': f'notification_probe_error:{type(e).__name__}', 'rows': [], 'source': 'notification_ax'}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--fixture')
    ap.add_argument('--db')
    ap.add_argument('--profile', default=PROFILE)
    ap.add_argument('--raw', action='store_true')
    args = ap.parse_args()
    os.umask(0o077)
    path = Path(args.db) if args.db else db_path(args.profile)
    t = Timeline(path)
    db = t.db
    try:
        if args.raw:
            payload = probe()
            print(json.dumps(payload, ensure_ascii=False))
            return
        payload = json.loads(Path(args.fixture).read_text(encoding='utf-8')) if args.fixture else probe()
        if args.fixture:
            print('fixture', json.dumps(discover(db, payload, 'fixture'), ensure_ascii=False))
        elif payload.get('ok') and payload.get('containers'):
            print('session_list', json.dumps(discover(db, payload, 'session_list'), ensure_ascii=False))
        else:
            with db:
                db.execute("insert or replace into sync_state(key,value) values('discovery_last',?)",
                           (json.dumps({'at': time.time(), 'ok': False, 'reason': payload.get('reason', 'no_accessible_rows')}, ensure_ascii=False),))
            print('unavailable', payload.get('reason', 'no_accessible_rows'))
        print('notification', notification_payload()['reason'])
    finally:
        db.close()


if __name__ == '__main__':
    main()
