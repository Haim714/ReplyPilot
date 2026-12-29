"""Reply Naturalness, Anti-Repetition & Contact-Role Style Engine (Build 4055).

Centralizes:
1. Concrete Chinese stylistic guidance across all reply styles (`natural`, `concise`, `formal`,
   `polite`, `rigorous`, `soft_decline`, `defer_confirm`, `custom`).
2. Authoritative contact-role tone calibration (syncing `reply_execution_policies.role` with
   `contact_profiles.relation_type`) and sensible per-role default styles.
3. Privacy-safe extraction of recent short non-sensitive `self` phrasing in the SAME room
   (strictly zero cross-room, zero sensitive/financial/PII/high-risk leakage, preserving
   `scoped_receipt` and `included_event_ids` invariants).
4. Verbatim & near-verbatim repetition detection (`在呢，怎么啦？` vs `在呢，怎么了？`) plus
   zero-latency style- & role-aware natural diversification for repetitive casual greetings/pings.
5. Adaptive temperature calibration for naturalness without hurting JSON schema reliability.
"""
import hashlib
import re
import unicodedata


STYLE_PROMPT_GUIDANCE = {
    'natural': (
        '自然日常：像平时和熟人/同事在钉钉直接聊天，口语自然顺口、简短不端着（通常 6–25 字），'
        '不打官腔、不套用客服模板句，也不要反复使用相同的固定开头。'
    ),
    'concise': (
        '简短直接：直奔主题，尽量控制在 4–15 字以内，去掉客套寒暄与多余语气词（不用「呀/啦/~」），干净利落。'
    ),
    'formal': (
        '正式商务：措辞得体稳重、称呼规范（优先用「您好」「您」），表达清晰专业，'
        '不使用「呀/啦/哈/~」等口语尾词或颜文字，也不显得生硬冰冷。'
    ),
    'polite': (
        '礼貌客气：温和周到、照顾对方感受，恰当使用「您好」「麻烦」「辛苦」「谢谢您」，'
        '亲切礼貌而不流于公式化客服腔。'
    ),
    'rigorous': (
        '专业严谨：条理清晰、用词准确克制，不口头打包票、不模糊表态；'
        '缺少前提条件时直接点明需要确认的具体信息，不用口语语气词。'
    ),
    'soft_decline': (
        '委婉拒绝：先肯定对方或表达理解，再温和说明暂不方便/目前无法推进，留有余地不生硬。'
    ),
    'defer_confirm': (
        '暂缓确认：礼貌确认已收到消息，明确说明需要先核实细节/确认安排后再回复，绝不提前答应。'
    ),
    'custom': (
        '按用户额外要求灵活调整语气与表达，保持自然真实、不写套话。'
    ),
}

ROLE_TONE_GUIDANCE = {
    '同事': '对方是同事：沟通平等顺畅、自然务实，不必过度敬语，用「你」即可，直接回应重点。',
    '领导': '对方是领导：尊重干练、重点前置，称呼用「您」，避免「呀/啦/~」等过于随意的语气词。',
    '直属上级': '对方是直属上级：尊重高效、答复清晰不拖沓，称呼用「您」，不随意用撒娇或闲聊语气词。',
    '客户': '对方是客户：专业耐心、礼貌周到，优先用「您好」「您」，维护体验但不越权作价格/交付承诺。',
    '重要联系人': '对方是重要联系人：稳重礼貌、表达清楚，优先用「您好」「您」，语气得体重视。',
    '供应商': '对方是供应商：务实清晰、关注节点与细节，语气平和专业，不口头确认款项或变更。',
    '合作伙伴': '对方是合作伙伴：平等专业、合作友好，措辞得体清晰，涉及条款或承诺先核实再确认。',
    '普通联系人': '对方是普通联系人：自然礼貌、简洁大方，不生硬不过分热络。',
    '特别关注': '对方是特别关注联系人：自然贴心、回应及时清晰，语气亲和真实。',
}

ROLE_DEFAULT_STYLE = {
    '领导': 'formal',
    '直属上级': 'formal',
    '客户': 'polite',
    '重要联系人': 'polite',
    '供应商': 'formal',
    '合作伙伴': 'formal',
    '同事': 'natural',
    '普通联系人': 'natural',
    '特别关注': 'natural',
}

# Pure casual greeting / ping variation pools — strictly non-committal (never claim "我有空"/"我在线"/"没问题"),
# calibrated by (intent_kind, style_key) and role-safe!
_PING_VARIATIONS = {
    'natural': [
        '在呢，什么事？',
        '在的，你说~',
        '在呀，咋啦？',
        '刚看到，什么事呀？',
        '在的，请说',
        '怎么啦？',
        '说吧，我看着呢',
    ],
    'concise': [
        '在，请说。',
        '在，什么事？',
        '请说。',
        '在的，说吧。',
        '怎么了？',
    ],
    'formal': [
        '您好，请问有什么事？',
        '您好，请讲。',
        '您好，请问有什么需要协助的？',
        '您好，这边在的，请问什么事？',
        '您好，您请说。',
    ],
    'polite': [
        '您好，您请说。',
        '在的，请问有什么可以帮您？',
        '您好，这边在的，您请讲。',
        '刚看到消息，请问有什么事呀？',
        '您好，请问哪方面需要沟通？',
    ],
    'rigorous': [
        '您好，请问具体是什么事？',
        '在的，请问需要沟通哪一项？',
        '您好，请说明具体事项。',
        '请问具体什么情况？',
    ],
}

_HELLO_VARIATIONS = {
    'natural': ['你好呀', '哈喽，什么事？', '你好，请说~', '嗨，怎么啦？'],
    'concise': ['你好。', '你好，请说。', '在，请讲。'],
    'formal': ['您好。', '您好，请问有什么事？', '您好，请讲。'],
    'polite': ['您好！请问有什么事？', '您好，您请说。', '您好呀，有什么可以帮您？'],
    'rigorous': ['您好，请说明来意。', '您好，请问具体什么事项？'],
}

_PING_LEADER_SAFE = [
    '您好，请问有什么指示？',
    '您好，这边在的，您请说。',
    '您好，请问有什么需要处理的？',
    '您好，您请讲。',
]

_CASUAL_PING_REPLY_RE = re.compile(
    r'^(?:您好|你好|哈喽|嗨|在呢|在的|在呀|在|刚看到|这边在的)?[，,！! ]*'
    r'(?:怎么(?:啦|了)|咋(?:啦|了)|什么事(?:呀|呢)?|有(?:什么)?事(?:吗|呀|呢)?|请说|您?请讲|说吧|有什么可以帮您|请问有什么事)[？?！!。.~～]*$'
)
_CASUAL_HELLO_REPLY_RE = re.compile(
    r'^(?:你好(?:呀)?|您好|哈喽|嗨)[！!。.~～]*$'
)
_DIGIT_OR_URL_RE = re.compile(r'\d|https?://|www\.|@', re.I)
_TRAILING_PARTICLES_RE = re.compile(r'[呀啦啊呢吗吧嘛哈哦噢咯~～!！?？。.,，、\s]+')


def default_style_for_role(role):
    """Return sensible default reply style for a contact role (never returns invalid style)."""
    return ROLE_DEFAULT_STYLE.get(str(role or '').strip(), 'natural')


def resolve_contact_role(db, person_id, room_id=None):
    """Authoritatively resolve contact role from `reply_execution_policies` first, then `contact_profiles`."""
    if db is None:
        return ''
    pid = person_id
    if pid is None and room_id is not None:
        try:
            row = db.execute(
                """SELECT coalesce(l.person_id, i.person) FROM context_events e
                   LEFT JOIN identities i ON i.id=e.author
                   LEFT JOIN identity_links l ON l.identity_id=e.author
                   WHERE e.room=? AND e.direction='other' ORDER BY e.id DESC LIMIT 1""",
                (int(room_id),),
            ).fetchone()
            if row and row[0] is not None:
                pid = int(row[0])
        except Exception:
            pid = None
    if pid is None:
        return ''
    role = ''
    try:
        import reply_policy as rp
        cp = rp.get_contact_execution_policy(db, int(pid))
        cand = str(cp.get('role') or '').strip()
        if cand and cand not in ('未确认联系人', '其他', '普通联系人'):
            role = cand
        elif cand == '普通联系人' and cp.get('explicit'):
            role = cand
    except Exception:
        pass
    if not role:
        try:
            prow = db.execute(
                "SELECT coalesce(relation_type,'') FROM contact_profiles WHERE person_id=?",
                (int(pid),),
            ).fetchone()
            cand2 = str(prow[0] or '').strip() if prow else ''
            if cand2 and cand2 not in ('未确认联系人', '其他'):
                role = cand2
        except Exception:
            pass
    return role


def normalize_phrase_signature(text):
    """Normalize punctuation, whitespace, and trailing modal particles (`啦/了/呀/呢`) to catch
    both exact verbatim repeats AND near-verbatim repeats (`在呢，怎么啦？` vs `在呢，怎么了？`)."""
    s = unicodedata.normalize('NFKC', str(text or '')).strip().lower()
    s = s.replace('怎么了', '怎么').replace('怎么啦', '怎么').replace('咋了', '怎么').replace('咋啦', '怎么')
    s = s.replace('在呢', '在').replace('在的', '在').replace('在呀', '在')
    s = _TRAILING_PARTICLES_RE.sub('', s)
    return s


def is_repetitive_reply(candidate, recent_self_phrases):
    """Return True if `candidate` verbatim-repeats or near-verbatim-repeats any recent self reply."""
    c_raw = str(candidate or '').strip()
    if not c_raw or not recent_self_phrases:
        return False
    c_sig = normalize_phrase_signature(c_raw)
    if not c_sig:
        return False
    for prev in recent_self_phrases:
        p_raw = str(prev or '').strip()
        if not p_raw:
            continue
        if c_raw == p_raw:
            return True
        p_sig = normalize_phrase_signature(p_raw)
        if p_sig and c_sig == p_sig:
            return True
    return False


def collect_recent_self_avoid_phrases(db, room_id, *, before_event_id=None, limit=6, desensitize=True, room_kind=None):
    """Collect up to `limit` recent short, strictly non-sensitive `self` replies in THIS room
    for STRICTLY LOCAL post-generation anti-repetition checking (NEVER smuggled into cloud prompts
    outside `included_event_ids`!). Respects `event_memory_marks` and `conversations.kind`."""
    if db is None or room_id is None:
        return []
    try:
        import ai_context as ctx
        import memory_engine as ME
        import personal_rules as dm
    except Exception:
        return []

    if room_kind is not None:
        try:
            rk_row = db.execute("SELECT kind FROM conversations WHERE id=?", (int(room_id),)).fetchone()
            if not rk_row or str(rk_row[0] or '') != str(room_kind):
                return []
        except Exception:
            return []

    excluded_eids = set()
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='event_memory_marks'").fetchone():
            excluded_eids = {
                int(r[0])
                for r in db.execute(
                    "SELECT event_id FROM event_memory_marks "
                    "WHERE flag_type IN ('exclude_ai','exclude_style','exclude_memory','private_only','sensitive') "
                    "AND flag_value=1"
                ).fetchall()
            }
    except Exception:
        excluded_eids = set()

    sql = """SELECT id, coalesce(body,'') FROM context_events
             WHERE room=? AND direction='self' AND coalesce(body,'')!=''"""
    args = [int(room_id)]
    if before_event_id is not None:
        sql += " AND id < ?"
        args.append(int(before_event_id))
    sql += " ORDER BY coalesce(position, 0) DESC, id DESC LIMIT 20"

    try:
        rows = db.execute(sql, tuple(args)).fetchall()
    except Exception:
        return []

    out = []
    seen = set()
    for eid, raw_body in rows:
        if int(eid) in excluded_eids:
            continue
        b = str(raw_body or '').strip()
        if not b or '\n' in b or len(b) > 36:
            continue
        if _DIGIT_OR_URL_RE.search(b):
            continue
        if (ME.ATTACHMENT_ONLY_RE.match(b) or ME.SYSTEM_NOTICE_RE.search(b)
                or ME.RECALL_RE.search(b) or ME.QUOTED_TEXT_RE.match(b)):
            continue
        if (ctx.has_mandatory_sensitive(b) or ctx.has_privacy_marker(b)
                or ME.is_sensitive_for_memory(b) or ME.has_private_internal_marker(b)
                or ME.PROMPT_INJECTION_RE.search(b)):
            continue
        if dm.risk([b], db=db):
            continue
        safe = ME.desensitize_for_ai(b, enabled=bool(desensitize)).strip()
        if not safe or '[' in safe or len(safe) > 36:
            continue
        if safe not in seen:
            seen.add(safe)
            out.append(safe)
            if len(out) >= int(limit):
                break
    return out


def extract_included_self_avoid_phrases(included_events, *, limit=5):
    """Extract short, non-sensitive `self` phrasing STRICTLY from already-authorized `included_events`
    (ZERO out-of-scope DB reads, 100% bounded by `included_event_ids`!)."""
    if not included_events:
        return []
    out = []
    seen = set()
    for it in reversed(list(included_events)):
        if it.get('direction') != 'self':
            continue
        b = str(it.get('desensitized_body') or '').strip()
        if not b or '\n' in b or len(b) > 36 or '[' in b or _DIGIT_OR_URL_RE.search(b):
            continue
        if b not in seen:
            seen.add(b)
            out.append(b)
            if len(out) >= int(limit):
                break
    return out


def effective_temperature(style, risk_level='R1', *, has_recent_avoid=False, is_polish=False):
    """Calibrate generation temperature: steady & deterministic for formal/rigorous/high-stakes,
    warm & naturally varied for casual/polite low-risk replies."""
    if is_polish:
        return 0.3
    st = str(style or 'natural').strip().lower()
    rl = str(risk_level or 'R1').strip().upper()
    if rl in ('R2', 'R3', 'R4'):
        return 0.25
    if st in ('formal', 'rigorous', 'concise'):
        return 0.3
    return 0.55


def build_style_and_anti_repeat_prompt_block(
    db, *, room_id, person_id, room_kind='direct', eff_style='natural',
    eff_desen=True, before_event_id=None, is_receipt_only=False,
    included_events=None, never_remember=False,
):
    """Build concise, high-signal prompt lines for style guidance, role calibration, and anti-repetition.
    STRICT CONTEXT BOUNDARY (Build 4056 P0):
    - NEVER reads or injects ANY historical event text outside `included_events` into cloud `user_prompt`!
    - Only injects `recent_self_avoid` into `user_prompt` when derived STRICTLY from `included_events`.
    - Only injects private-chat contact role guidance when `room_kind == 'direct'` and not `never_remember`.
    """
    lines = []
    style_key = eff_style if eff_style in STYLE_PROMPT_GUIDANCE else 'natural'
    lines.append(f"风格细则：{STYLE_PROMPT_GUIDANCE[style_key]}")

    role = ''
    if room_kind == 'direct' and not never_remember:
        role = resolve_contact_role(db, person_id, room_id=room_id)
        if role and role in ROLE_TONE_GUIDANCE:
            lines.append(f"对象称呼与分寸：{ROLE_TONE_GUIDANCE[role]}")

    if room_kind == 'group':
        lines.append('群聊表达：回应简洁清晰、紧扣被提及事项，不展开冗余寒暄，不带入其他私聊细节。')

    prompt_recent_avoid = []
    if not is_receipt_only:
        prompt_recent_avoid = extract_included_self_avoid_phrases(included_events, limit=5)
        if prompt_recent_avoid:
            quoted = ' / '.join(f'「{p}」' for p in prompt_recent_avoid[:4])
            lines.append(
                f"本上下文中我方已发措辞（严禁原样照搬或只换标点重复，请自然换一种贴合当下语境的说法）：{quoted}"
            )
        else:
            lines.append('表达自然：结合对方来信自然简短作答，避免生硬客服套话或千篇一律的固定模板句。')

    return lines, {
        'style_key': style_key,
        'contact_role': role,
        'prompt_recent_self_avoid': prompt_recent_avoid,
        'recent_self_avoid': prompt_recent_avoid,
    }


def diversify_repetitive_reply(
    candidate, incoming_parts, recent_self_phrases, *,
    style='natural', role='', dialogue=True, db=None,
):
    """Zero-latency post-generation backstop: ONLY when a casual greeting/ping reply STILL repeats
    a recent self phrase verbatim or near-verbatim, choose a natural, style- & role-matched variation
    that strictly passes `personal_rules.permits()` and `personal_rules.risk() is None`.
    Never alters substantive work replies or high-risk replies!"""
    c_raw = str(candidate or '').strip()
    if not c_raw or not recent_self_phrases or not is_repetitive_reply(c_raw, recent_self_phrases):
        return c_raw, False

    import personal_rules as dm
    kind = dm.intent(incoming_parts) if incoming_parts else None
    is_casual_ping = (kind == 'ping') or bool(_CASUAL_PING_REPLY_RE.fullmatch(c_raw))
    is_casual_hello = (kind == 'hello') or bool(_CASUAL_HELLO_REPLY_RE.fullmatch(c_raw))
    if not (is_casual_ping or is_casual_hello):
        return c_raw, False

    style_key = style if style in _PING_VARIATIONS else 'natural'
    role_s = str(role or '').strip()
    if is_casual_ping:
        if role_s in ('领导', '直属上级') and style_key in ('natural', 'formal', 'polite'):
            pool = list(_PING_LEADER_SAFE) + list(_PING_VARIATIONS['formal'])
        elif role_s in ('客户', '重要联系人') and style_key == 'natural':
            pool = list(_PING_VARIATIONS['polite']) + list(_PING_VARIATIONS['formal'])
        else:
            pool = list(_PING_VARIATIONS[style_key])
    else:
        if role_s in ('领导', '直属上级', '客户', '重要联系人') and style_key == 'natural':
            pool = list(_HELLO_VARIATIONS['formal']) + list(_HELLO_VARIATIONS['polite'])
        else:
            pool = list(_HELLO_VARIATIONS[style_key])

    # Deterministic rotation seed based on recent count + incoming text so consecutive calls vary naturally
    seed_s = f"{len(recent_self_phrases)}|{'|'.join(recent_self_phrases[:2])}|{'|'.join(incoming_parts or [])}"
    offset = int(hashlib.sha256(seed_s.encode('utf-8')).hexdigest()[:8], 16) % len(pool)
    rotated = pool[offset:] + pool[:offset]

    for alt in rotated:
        if is_repetitive_reply(alt, recent_self_phrases):
            continue
        if dm.risk([alt], db=db):
            continue
        if incoming_parts and not dm.permits(incoming_parts, alt, style_key, dialogue=dialogue):
            continue
        return alt, True

    # Fallback pass: allow strict exact-only non-match if all signatures collided
    for alt in rotated:
        if alt == c_raw or alt in recent_self_phrases:
            continue
        if dm.risk([alt], db=db):
            continue
        if incoming_parts and not dm.permits(incoming_parts, alt, style_key, dialogue=dialogue):
            continue
        return alt, True

    return c_raw, False
