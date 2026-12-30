#!/usr/bin/env python3
"""Phase 3 Round 3 (P1-06): Legacy History (`desk_legacy`) Read-Only Audit & Reversible Migration.

Classifies every `desk_legacy` record into the 8 required audit buckets without ever deleting,
clearing, or force-migrating ambiguous legacy data:
  - migrated              : 已完成迁移 (events.legacy_id == desk_legacy.id)
  - confirmed_duplicate   : 已确认重复 (desk_dedupe classification='duplicate' with event_id)
  - independent_valid     : 独立有效消息 (belongs to room with clear direction/sender/body, no formal event match)
  - ambiguous_position    : 位置存在歧义 (belongs to an existing formal room, body not uniquely anchored to timeline position)
  - ambiguous_sender      : 发送人存在歧义 (incoming message missing verified speaker label)
  - suspected_ui_control  : 疑似界面控件 (UI button/receipt/time label/system chrome)
  - unattributable_room   : 无法确认会话归属 (blank/unverified room title or multiple same-title formal rooms)
  - needs_manual_review   : 待人工确认 (fragment/too-short/partial evidence)
"""
import config as rp_config
import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

V4_DIR = Path(__file__).resolve().parent
if str(V4_DIR) not in sys.path:
    sys.path.insert(0, str(V4_DIR))

DEFAULT_DB = str(rp_config.DB_ROOT / rp_config.db_name())

UI_CONTROL_WORDS = {
    '已读', '未读', '全部已读', '已送达', '回复', '发送', '点赞', '点踩', '复制',
    '有帮助', '没帮助', '创建任务', '任务列表', '我的任务', '进入项目', '查看详情',
    'AI听记', '展开', '收起', '更多', '关闭', '取消', '确定', '删除', '转发', '收藏',
}
RECEIPT_RE = re.compile(r'^\d+人(?:已读|未读)$|^\d+条回复$')
TIME_ONLY_RE = re.compile(
    r'^(\d{1,2}:\d{2}|今天|昨天|前天|刚刚|\d+分钟前|'
    r'(?:昨天|前天|星期[一二三四五六日天]|\d{1,2}月\d{1,2}日|\d{4}年\d{1,2}月\d{1,2}日)(?:\s*(?:[上下]午\s*)?\d{1,2}:\d{2})?)$'
)

CATEGORY_LABELS = {
    'migrated': '已完成迁移',
    'confirmed_duplicate': '已确认重复',
    'independent_valid': '独立有效消息',
    'ambiguous_position': '位置存在歧义',
    'ambiguous_sender': '发送人存在歧义',
    'suspected_ui_control': '疑似界面控件',
    'unattributable_room': '无法确认会话归属',
    'needs_manual_review': '待人工确认',
}


def _norm(s):
    return ' '.join(str(s or '').strip().split())


def _parse_legacy_line(line):
    s = str(line or '').strip()
    if s.startswith('我：'):
        return 'self', '我', s[2:].strip()
    if s.startswith('对方：'):
        rest = s[3:].strip()
        if rest.startswith('身份未确认：'):
            return 'other', '身份未确认', rest[len('身份未确认：'):].strip()
        if '：' in rest:
            sp, body = rest.split('：', 1)
            if 0 < len(sp.strip()) <= 40:
                return 'other', sp.strip(), body.strip()
        return 'other', '', rest
    return 'unknown', '', s


def audit_legacy_history(db):
    """Read-only full classification audit of `desk_legacy` (NEVER modifies or deletes records)."""
    has_legacy = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='desk_legacy'").fetchone())
    if not has_legacy:
        return {
            'ok': True, 'total': 0, 'in_formal_rooms_count': 0, 'formal_rooms_matched': 0,
            'counts': {k: 0 for k in CATEGORY_LABELS}, 'labels': CATEGORY_LABELS, 'rooms': [], 'items': [],
        }

    # Map formal conversations by title -> list of room_ids
    rooms_by_title = {}
    for rid, title in db.execute("SELECT id, title FROM conversations ORDER BY id").fetchall():
        rooms_by_title.setdefault(title, []).append(rid)

    # Preload migrated legacy_ids & desk_dedupe duplicates
    migrated_ids = {
        r[0] for r in db.execute("SELECT legacy_id FROM events WHERE legacy_id IS NOT NULL").fetchall()
    }
    dedupe_dups = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='desk_dedupe'").fetchone():
        for lid, eid, cls in db.execute(
            "SELECT legacy_id, event_id, classification FROM desk_dedupe WHERE classification='duplicate' AND event_id IS NOT NULL"
        ).fetchall():
            dedupe_dups[lid] = eid

    # Preload formal event bodies per room for exact duplicate checks
    room_bodies = {}
    for rid, d, body in db.execute("SELECT room, direction, body FROM events").fetchall():
        room_bodies.setdefault(rid, set()).add((d, _norm(body)))

    rows = db.execute("SELECT id, room, line, saved_at FROM desk_legacy ORDER BY id").fetchall()
    counts = Counter({k: 0 for k in CATEGORY_LABELS})
    per_room = {}
    items = []
    in_formal_rooms_count = 0
    matched_formal_titles = set()

    for lid, room_title, line, saved_at in rows:
        rt = str(room_title or '').strip()
        rids = rooms_by_title.get(rt, [])
        in_formal = len(rids) == 1
        if len(rids) >= 1:
            in_formal_rooms_count += 1
            matched_formal_titles.add(rt)

        direction, speaker, body = _parse_legacy_line(line)
        nb = _norm(body)

        if lid in migrated_ids:
            cat = 'migrated'
            reason = '已写入 events.legacy_id'
        elif lid in dedupe_dups:
            cat = 'confirmed_duplicate'
            reason = f'desk_dedupe 已确认与正式事件 #{dedupe_dups[lid]} 重复'
        elif not rt or '未核实' in rt or len(rids) > 1:
            cat = 'unattributable_room'
            reason = '会话名为空/未核实或存在多个同名正式会话，无法唯一归属'
        elif not nb or nb in UI_CONTROL_WORDS or RECEIPT_RE.match(nb) or TIME_ONLY_RE.match(nb):
            cat = 'suspected_ui_control'
            reason = '纯时间标签、已读回执或界面控件文字'
        elif in_formal and (direction, nb) in room_bodies.get(rids[0], set()):
            cat = 'needs_manual_review'
            reason = f'与正式会话 #{rids[0]} 同方向同文，缺少唯一位置证据'
        elif direction == 'other' and speaker in ('', '身份未确认'):
            cat = 'ambiguous_sender'
            reason = '来信缺少明确发言人标识，禁止强行归属联系人'
        elif direction == 'unknown' or len(nb) <= 1:
            cat = 'needs_manual_review'
            reason = '缺少明确方向或正文过短，待人工确认'
        elif in_formal:
            cat = 'ambiguous_position'
            reason = f'对应正式会话 #{rids[0]} 已有时间线，但该旧记录缺少精确位置锚点（仅只读归档）'
        else:
            cat = 'independent_valid'
            reason = '尚未建立正式会话的独立旧版有效消息（只读归档保留）'

        counts[cat] += 1
        rm_stat = per_room.setdefault(rt or '(未命名)', {'room_title': rt or '(未命名)', 'formal_room_ids': rids, 'total': 0, 'counts': Counter()})
        rm_stat['total'] += 1
        rm_stat['counts'][cat] += 1
        items.append({
            'legacy_id': lid, 'room_title': rt, 'formal_room_ids': rids,
            'direction': direction, 'category': cat, 'category_label': CATEGORY_LABELS[cat],
            'reason': reason, 'saved_at': saved_at or '',
        })

    rooms_summary = [
        {'room_title': v['room_title'], 'formal_room_ids': v['formal_room_ids'], 'total': v['total'], 'counts': dict(v['counts'])}
        for v in sorted(per_room.values(), key=lambda x: (-x['total'], x['room_title']))
    ]
    return {
        'ok': True,
        'total': len(rows),
        'in_formal_rooms_count': in_formal_rooms_count,
        'formal_rooms_matched': len(matched_formal_titles),
        'counts': {k: counts[k] for k in CATEGORY_LABELS},
        'labels': CATEGORY_LABELS,
        'rooms': rooms_summary,
        'items': items,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default=os.environ.get('XINJIAN_CONTACTS_DB') or DEFAULT_DB)
    ap.add_argument('--summary-only', action='store_true')
    args = ap.parse_args()
    con = sqlite3.connect(Path(args.db).resolve(strict=True).as_uri()+'?mode=ro', uri=True, timeout=5.0)
    con.execute('pragma query_only=ON')
    try:
        res = audit_legacy_history(con)
        if args.summary_only:
            res.pop('items', None)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    finally:
        con.close()


if __name__ == '__main__':
    main()
