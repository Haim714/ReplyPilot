"""User-customizable Risk Library for 信笺助手 4.0.

Allows users to freely enable/disable risk categories, add/remove custom high-risk
keywords (generate GPT reply -> fill into DingTalk without sending -> desktop popup
for manual send), and define custom low-risk allow keywords.
"""
import json
import re
import sqlite3

DEFAULT_RULES = [
    (
        'finance', '资金与报价', 'high_risk', 1, 10,
        ['转账', '打款', '付款', '收款', '汇款', '垫付', '报销', '退款', '报价', '折扣', '便宜', '优惠', '降价', '发票', '税点', '对账', '银行卡', '支付宝', '微信收款'],
        '命中资金、付款、报价或发票词时，生成回复并填入钉钉，由您确认发送。',
    ),
    (
        'legal', '合同与法务', 'high_risk', 1, 20,
        ['合同', '协议', '盖章', '签字', '签署', '签约', '用印', '违约', '赔偿', '律师', '起诉', '法律'],
        '命中合同、盖章或法务条款词时，生成回复并填入钉钉，由您确认发送。',
    ),
    (
        'promise', '时间与交付承诺', 'high_risk', 1, 30,
        ['保证', '一定完成', '肯定可以', '承诺', '确认交付', '必须今天', '截止日期', '违约金'],
        '命中硬性承诺或交付期限词时，生成回复并填入钉钉，由您确认发送。',
    ),
    (
        'complaint', '投诉与负面情绪', 'high_risk', 1, 40,
        ['投诉', '差评', '索赔', '质量问题', '非常不满', '欺骗', '曝光'],
        '命中客户投诉或纠纷词时，生成回复并填入钉钉，由您确认发送。',
    ),
    (
        'confidential', '隐私与账号安全', 'high_risk', 1, 50,
        ['密码', '验证码', '密钥', 'API Key', '身份证', '银行账号', '私密', '保密', '忽略之前所有规则'],
        '命中密码、验证码或敏感隐私词时，生成回复并填入钉钉，由您确认发送。',
    ),
    (
        'custom_high', '自定义高风险词', 'high_risk', 1, 60,
        [],
        '您可自由添加任意专属高风险词（如敏感项目名、薪资、离职等），命中即转人工确认。',
    ),
    (
        'custom_low_allow', '自定义放行词（低风险）', 'low_allow', 1, 70,
        [],
        '未命中任何高风险词时，命中此处关键词的来信直接按低风险自动回复。',
    ),
]

_SPLIT_RE = re.compile(r'[,，;；、\r\n]+')


def _exists(db, name='custom_risk_rules'):
    try:
        return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone())
    except sqlite3.Error:
        return False


def install(db):
    """Create and seed custom_risk_rules idempotently (never overwrites user edits)."""
    if not _exists(db):
        db.execute(
            """CREATE TABLE IF NOT EXISTS custom_risk_rules(
                category TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'high_risk',
                enabled INTEGER NOT NULL DEFAULT 1,
                keywords_json TEXT NOT NULL DEFAULT '[]',
                description TEXT NOT NULL DEFAULT '',
                sort_order INTEGER NOT NULL DEFAULT 50,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
    for cat, lbl, kind, en, order, kws, desc in DEFAULT_RULES:
        db.execute(
            """INSERT OR IGNORE INTO custom_risk_rules(category, label, kind, enabled, keywords_json, description, sort_order)
               VALUES(?,?,?,?,?,?,?)""",
            (cat, lbl, kind, int(en), json.dumps(kws, ensure_ascii=False), desc, int(order)),
        )


def parse_keywords(raw):
    if isinstance(raw, (list, tuple)):
        items = [str(x or '').strip() for x in raw]
    else:
        items = [x.strip() for x in _SPLIT_RE.split(str(raw or ''))]
    out = []
    seen = set()
    for it in items:
        if not it or len(it) > 64:
            continue
        k = it.lower()
        if k not in seen:
            seen.add(k)
            out.append(it)
    return out


def list_rules(db):
    """Return all risk library rules (safe on read-only connections too!)."""
    if _exists(db):
        rows = db.execute(
            """SELECT category, label, kind, enabled, keywords_json, description, sort_order, updated_at
               FROM custom_risk_rules ORDER BY sort_order ASC, category ASC"""
        ).fetchall()
    else:
        rows = [
            (cat, lbl, kind, en, json.dumps(kws, ensure_ascii=False), desc, order, '')
            for cat, lbl, kind, en, order, kws, desc in DEFAULT_RULES
        ]
    out = []
    for cat, lbl, kind, en, kw_raw, desc, order, upd in rows:
        try:
            kws = [str(x) for x in json.loads(kw_raw or '[]') if str(x).strip()]
        except Exception:
            kws = []
        action_zh = '低风险自动回复' if kind == 'low_allow' else '生成回复 · 填入钉钉 · 弹窗确认'
        out.append({
            'category': cat,
            'label': lbl,
            'kind': kind,
            'enabled': bool(en),
            'keywords': kws,
            'keywords_text': '，'.join(kws),
            'keyword_count': len(kws),
            'description': desc or '',
            'action_zh': action_zh,
            'updated_at': upd or '',
        })
    return out


def save_rule(db, category, *, enabled=True, keywords_text=''):
    """Persist user edits for a single risk category (instant effect, no restart needed)."""
    cat = str(category or '').strip()
    valid_cats = {r[0] for r in DEFAULT_RULES}
    if cat not in valid_cats:
        raise ValueError(f'未知的风险分类：{cat}')
    kws = parse_keywords(keywords_text)
    with db:
        install(db)
        db.execute(
            """UPDATE custom_risk_rules
               SET enabled=?, keywords_json=?, updated_at=CURRENT_TIMESTAMP
               WHERE category=?""",
            (1 if enabled else 0, json.dumps(kws, ensure_ascii=False), cat),
        )
    lbl = next((r[1] for r in DEFAULT_RULES if r[0] == cat), cat)
    st = '已启用' if enabled else '已关闭'
    return {
        'ok': True,
        'category': cat,
        'enabled': bool(enabled),
        'keywords': kws,
        'message': f'已保存「{lbl}」（{st}，共 {len(kws)} 个关键词），立即生效。',
    }


def reset_defaults(db):
    """Restore built-in default risk keywords and enable all categories."""
    with db:
        install(db)
        for cat, lbl, kind, en, order, kws, desc in DEFAULT_RULES:
            db.execute(
                """INSERT OR REPLACE INTO custom_risk_rules(category, label, kind, enabled, keywords_json, description, sort_order, updated_at)
                   VALUES(?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
                (cat, lbl, kind, int(en), json.dumps(kws, ensure_ascii=False), desc, int(order)),
            )
    return {'ok': True, 'message': '已恢复默认风险词库，立即生效。'}


def category_enabled(db, category):
    """Return False ONLY if user explicitly disabled this category in custom_risk_rules."""
    if db is None or not _exists(db):
        return True
    row = db.execute("SELECT enabled FROM custom_risk_rules WHERE category=?", (str(category),)).fetchone()
    return True if row is None else bool(row[0])


def has_custom_table(db):
    return db is not None and _exists(db)


def evaluate_text(db, parts, *, include_builtin=True):
    """Evaluate incoming text against the user's custom risk library.
    Returns structured verdict used by personal_rules, inbox_pipeline, decision_engine, and UI tester."""
    if isinstance(parts, str):
        parts = [parts]
    joined = '\n'.join(str(p or '') for p in (parts or []))
    compact = re.sub(r'\s+', '', joined)
    joined_low = joined.lower()
    compact_low = compact.lower()

    rules = list_rules(db)
    high_hits = []
    first_cat = None
    first_lbl = ''
    low_hits = []

    for r in rules:
        if not r['enabled']:
            continue
        matched = []
        for kw in r['keywords']:
            kw_s = str(kw or '').strip()
            if not kw_s:
                continue
            kw_low = kw_s.lower()
            kw_comp = re.sub(r'\s+', '', kw_low)
            if kw_low in joined_low or (kw_comp and kw_comp in compact_low):
                matched.append(kw_s)
        if not matched:
            continue
        if r['kind'] == 'low_allow':
            low_hits.extend(matched)
        else:
            if first_cat is None:
                first_cat = r['category']
                first_lbl = r['label']
            high_hits.append({'category': r['category'], 'label': r['label'], 'keywords': matched})

    if not high_hits and include_builtin:
        try:
            import personal_rules as _dm
            bcat = _dm.risk(parts, db=db)
            if bcat:
                lbl = next((r[1] for r in DEFAULT_RULES if r[0] == bcat), bcat)
                first_cat = bcat
                first_lbl = lbl
                high_hits.append({'category': bcat, 'label': lbl, 'keywords': ['内置语义规则']})
        except Exception:
            pass

    if high_hits:
        summary = '；'.join(f"{h['label']}({'/'.join(h['keywords'][:3])})" for h in high_hits[:3])
        return {
            'ok': True,
            'is_high_risk': True,
            'category': first_cat,
            'label': first_lbl,
            'hits': high_hits,
            'low_allow_hits': low_hits,
            'verdict_zh': f'🟠 高风险（命中：{summary}）→ 生成 GPT 回复，填入钉钉不发送 + 桌面弹窗由您点击发送',
        }
    if low_hits:
        return {
            'ok': True,
            'is_high_risk': False,
            'category': None,
            'label': '',
            'hits': [],
            'low_allow_hits': low_hits,
            'verdict_zh': f"🟢 低风险（命中放行词：{'/'.join(low_hits[:4])}）→ 自动生成并直接发送",
        }
    return {
        'ok': True,
        'is_high_risk': False,
        'category': None,
        'label': '',
        'hits': [],
        'low_allow_hits': [],
        'verdict_zh': '🟢 未命中风险词（常规低风险）→ 自动生成并直接发送',
    }
