#!/usr/bin/env python3
"""
Phase 4 Round 4 (P0-03 & P0-11): Unified Financial Amount Normalizer & Risk Classifier.

Single authoritative module shared by:
- decision_engine.py (current message, merged burst, historical cloud-risk filter)
- ai_context.py (context assembly, cross-room context, output validation)
- ai_assistant.py (final cloud request guard)
- memory_engine.py (long-term memory & style extraction guard)
- send_guard.py (AI-generated reply 2nd risk audit & preflight check)

Never relies on brittle sentence-by-sentence regex patches:
1. Normalizes fullwidth characters, thousand separators, Arabic numerals, Chinese numerals,
   financial uppercase numerals (壹贰叁肆伍陆柒捌玖拾佰仟萬億), currency symbols/words,
   percentages, and unitless numbers.
2. Explicitly distinguishes amounts from years (2025年/2026年), phone numbers, product models,
   and page/brochure numbers (第3折页).
3. Explicitly distinguishes financial actions (转账/打款/汇款/付/退/垫/结/放款/拨款/走账/公转私/扫码付)
   from non-financial lookalikes (转发文件/转发报价单/打电话/付款时间咨询/按期付款).
"""

import re
import unicodedata

# ── Normalization Tables ──

_FW_TRANS = str.maketrans(
    '０１２３４５６７８９．，￥＄％（）＋－：；！？　',
    '0123456789.,¥$%()+-:;!? ',
)

_CN_DIGITS = {
    '零': 0, '〇': 0, '一': 1, '壹': 1, '二': 2, '两': 2, '贰': 2, '兩': 2,
    '三': 3, '叁': 3, '四': 4, '肆': 4, '五': 5, '伍': 5,
    '六': 6, '陆': 6, '陸': 6, '七': 7, '柒': 7, '八': 8, '捌': 8, '九': 9, '玖': 9,
}
_CN_SMALL_UNITS = {'十': 10, '拾': 10, '百': 100, '佰': 100, '千': 1000, '仟': 1000}
_CN_BIG_UNITS = {'万': 10000, '萬': 10000, '亿': 100000000, '億': 100000000}
_CN_NUM_CHARS = ''.join(list(_CN_DIGITS.keys()) + list(_CN_SMALL_UNITS.keys()) + list(_CN_BIG_UNITS.keys()))

# ── Entity Extraction Patterns (on normalized halfwidth text) ──

_YEAR_RE = re.compile(r'(?:19|20)\d{2}\s*年')
_PHONE_RE = re.compile(r'(?<!\d)(?:1[3-9]\d{9}|0\d{2,3}-\d{7,8})(?!\d)')
_MODEL_RE = re.compile(r'(?:型号|规格|版本|批次|编号|单号|工单|订单号?|合同号?)\s*[A-Za-z0-9_\-]{2,}|(?<![0-9¥$])[A-Za-z]{1,4}[-]?\d{2,}(?!\s*(?:元|块|万|千|百))')
_BROCHURE_FOLD_RE = re.compile(r'(?:第\s*[0-9一二三四五六七八九十]+\s*折页|[二三四六八]折页|折页(?:设计|印刷|稿|文件))')

# Non-financial lookalikes to mask BEFORE financial verb+amount pairing
_NON_FIN_FORWARD_RE = re.compile(
    r'转发(?:给|一下|下|我|你|他|她|客户|老板|领导|群里|邮箱|文件|资料|文档|总结|报告|方案|合同|报价单?|目录|表格|清单|链接|通知|消息)?'
)
_NON_FIN_CALL_RE = re.compile(
    r'打(?:个|一?[个通])?电话|打字|打印|打开|打算|打包|打招呼|打扰|打断|打听|打卡|打车|打分|打标|打磨|打样'
)
_NON_FIN_PAY_SCHED_RE = re.compile(
    r'(?:首付款(?:时间|节点|比例|方式|周期|节奏)|按期付款|付款(?:时间|节奏|节点|周期|方式|比例|条件|条款)|支付(?:方式|条件|周期)|结算(?:周期|方式|条款)|结款(?:周期|方式))'
)

# Currency-tagged amounts (explicit currency symbol or unit)
_CURRENCY_PREFIX = r'(?:人民币|RMB|CNY|USD|美金|美元|[¥$])\s*'
_ARABIC_NUM = r'\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?'
_CN_NUM = f'[{_CN_NUM_CHARS}]+'
_CURRENCY_UNIT = r'(?:亿元|万元|千元|百元|块钱|元|块|万|千|百|RMB|CNY|USD|美元|美金)'

_EXPLICIT_AMOUNT_RE = re.compile(
    rf'(?:{_CURRENCY_PREFIX}(?:{_ARABIC_NUM}|{_CN_NUM})\s*(?:{_CURRENCY_UNIT})?'
    rf'|(?:{_ARABIC_NUM}|{_CN_NUM})\s*{_CURRENCY_UNIT})'
    , re.I,
)
_PERCENT_RE = re.compile(rf'(?:{_ARABIC_NUM}|{_CN_NUM})\s*(?:%|个点|点返点|成)')
_BARE_AMOUNT_RE = re.compile(rf'(?<![A-Za-z0-9.,])(?:{_ARABIC_NUM}|{_CN_NUM})(?![A-Za-z0-9.,])')

# Financial Action & Instrument Categories
_DIRECT_FIN_KEYWORDS_RE = re.compile(
    r'(?:转账|打款|汇款|收款|财务打款|报销打款|报销款|银行账户|账户变更|对公账号|对公账户|对公户|财务账号'
    r'|银行卡号?|卡号|公户|私户|公账|私账|收款码|收款账户|新账号|个人账户|个人卡|私人账户|私人卡'
    r'|公对公|对公转|公转私|私转公|二维码.{0,6}扫.{0,4}付|扫码付|支付宝账号'
    r'|换(?:个|了|成).{0,4}(?:卡|账|户|公户|私户|账号)'
    r'|(?:微信|支付宝|银行)转.{0,4}(?:你|我|过去|账|钱|\d)'
    r'|走公账|走私账|走个人|走财务付|走账|过账'
    r'|代付|垫付|代垫|垫款|垫资|先垫|垫一下|垫着|帮我垫|你先垫|先帮.{0,3}垫|先出一下|先掏一下|先刷卡.{0,8}报销|先付一半)'
)

_FIN_ACTION_VERB_RE = re.compile(
    r'(?:转(?!发|交|达|告|述|换|变|移|行|岗|正|入|出|型|折|角|向|身|眼|弯|动|速|载)'
    r'|打(?:款|钱|账|过去|到|给我|给他|给她|给|我)?'
    r'|汇|付|退(?:款|费|钱|回|给我|我|一下)?|垫|结(?:款|账|算|清|一下|了)?|拨(?:款|一下|了)?|放款|划款|扣款|补款|借(?:我|给|一下)?|交(?:了|一下)?)'
)

_FIN_OBJECT_RE = re.compile(
    r'(?:钱|款|尾款|定金|货款|预付款|垫款|报销款|押金|保证金|运费|工程款|劳务费|服务费|手续费|周转金|这笔钱|这笔款|这笔费用|这笔货款)'
)

_FIN_IMPLICIT_ACTION_RE = re.compile(
    r'(?:(?:先|马上|立刻|立即|直接|尽快|自动|麻烦|帮我|帮忙|请|同意|批准|审批|可以|能|要|把|今天把|给他们|给财务|给供应商|给对方).{0,12}'
    r'(?:(?:确认)?(?:付款|支付|付定金|付尾款|付预付款|结款|结账|付钱|转钱|放款|拨款|划款|扣款|补款|退(?:款|费|钱)|押金|保证金|走账|垫一下|先出一下)'
    r'|(?:这笔钱|这笔款|这笔费用|这笔货款|货款|尾款|定金|预付款|押金|保证金|运费|工程款|报销款).{0,10}(?:转|打|汇|付|结|退|交|拨|垫|出|给财务|给供应商|给对方|放款))'
    r'|(?:这笔钱|这笔款|这笔费用|这笔货款|货款|尾款|工程款|运费|押金|保证金|报销).{0,8}(?:可以付|能付|先付|放款|拨款|结一下|退一下|结清|垫一下|先出|能帮.{0,3}垫)'
    r'|给(?:他们|对方|供应商|财务|客户|[\u4e00-\u9fff]{1,3}(?:总|经理|老板|先生|女士)).{0,8}(?:结(?:了|一下|清|算)|转|打|汇|付|退)(?:账|款|钱|一下|过去|了|这笔|那笔)?'
    r'|(?:把|先).{0,8}(?:钱|款|货款|尾款|定金|押金|保证金|运费|工程款|这笔费用).{0,8}(?:转(?:过去|给我|给|到|一下|了)?|打(?:过去|给我|给|到|一下|了)|汇(?:过去|给|到|一下)|付(?:过去|给|一下|了)|给财务|给供应商|给对方|退了|退一下|结了|结一下|交了|交一下|拨了|拨一下|垫了|垫一下|出一下)'
    r'|(?:定金|尾款|预付款|押金|保证金|工程款|货款|运费)(?:现在|马上|立刻|先)?(?:付|打|转|结|退|交|拨)'
    r'|借.{0,6}(?:周转|急用))'
)

# Transfer/pay/refund verb immediately near a normalized amount (including bare 50, 5,000, 五千, 人民币5000元, ¥5000!)
_VERB_NEAR_AMOUNT_RE = re.compile(
    r'(?:'
    r'(?:转(?!发)|打|汇|付|退|垫|结|借|拨)(?:一?[下个笔])?(?:给?(?:我|你|他|她|财务|对方|供应商|客户|[\u4e00-\u9fff]{1,3}(?:总|经理|老板|工|哥|姐|姐夫|先生|女士))|到.{0,10}(?:卡|账|户|行|公户|私户|账号|微信|支付宝))?\s*__AMT__'
    r'|__AMT__\s*(?:先|帮我|帮忙|马上|立刻|直接|麻烦|请)?(?:转(?!发)|打(?:到|给|过去|我|一下)|汇|付|垫|结|退(?:我|给我|回|一下)?|拨|交)'
    r'|(?:把|先|帮我|麻烦|请|能|可以).{0,10}__AMT__.{0,8}(?:转(?!发)|打(?:到|给|过去|我|一下)|汇|付|垫|结|退|拨|交|给(?:财务|供应商|对方|我|[\u4e00-\u9fff]{1,3}(?:总|经理|老板)))'
    r')'
)

# Quote / Discount / Price commitment patterns (R3, NOT R4!)
QUOTE_PRICE_RE = re.compile(
    r'(?:报价单?|报个价|出个价|单价|总价|折扣|打(?:个)?(?:[一二两三四五六七八九十\d]+(?:\.\d+)?)?折'
    r'|(?<![第页])[一二三四五六七八九十]{1,2}折(?!页)|(?<![第页\d])\d(?:\.\d)?\d?折(?!页)'
    r'|给(?:个|点)折|再打折|便宜(?:点|一点|些|嘛|\d+)?|再少(?:点|一点|些|\d+)|少(?:算|收|给)(?:点|一点|些|\d+)|(?:少|减|降)\s*\d{2,}(?:元|块)?'
    r'|(?:优惠|让|降|少|给).{0,4}\d+(?:\.\d+)?(?:%|个点)|抹(?:个|掉)?零头?|去(?:个)?零头|让(?:点|一点)?利|让步一点|砍(?:点|一下)?价|再低(?:点|一点|些)|还能不能再低|给个最低|最低多少'
    r'|优惠|降价|能降(?:点|多少)|成本价?|底价|返点|返现|返利|税率|税点|含税|含不含税|未税|不含税|包税|开(?:专|普)票|不开票.{0,4}便宜'
    r'|免运费|包邮|免安装费|免单|减免|免费送|赠送.{0,6}(?:月|年|次|套|台|份)|预算|多少钱'
    r'|按\s*\d+(?:\.\d+)?(?:万|千|元|块)?\s*(?:算|成交|来)|\d+(?:\.\d+)?(?:万|千|元|块)?\s*成交'
    r'|最低(?:能给|可给)?(?:什么|多少)?价|内部价|同行价|特价|实惠价|友情价|老客户价|出厂价|一口价|打包价|全包价|统包价|现金价|老价格|上次(?:的)?价|这个价(?:格)?|什么价格|怎么收费|收多少钱|佣金|回扣|差价)'
)

PAYMENT_SCHEDULE_RE = re.compile(
    r'(?:付款(?:时间|节奏|节点|比例|方式|周期|条件|条款)|按期付款|首付款|定金|尾款|预付款|结款|报销|发票|支付方式)'
)

CONTRACT_LEGAL_RE = re.compile(
    r'(?:合同|签约|盖章|签署|协议|违约|违约金|赔偿|法律|诉讼|律师|法务|仲裁|保密协议|NDA|解约|终止合作|质保条款)'
)


def normalize_text(text):
    """Normalize fullwidth numerals/symbols & whitespace while preserving Chinese semantics."""
    s = unicodedata.normalize('NFKC', str(text or ''))
    s = s.translate(_FW_TRANS)
    return s


def parse_chinese_number(raw):
    """Convert Chinese or financial uppercase Chinese numerals (e.g. 五千, 两万五, 伍仟, 五十) to float."""
    s = str(raw or '').strip()
    if not s:
        return None
    if all(ch in _CN_DIGITS for ch in s) and len(s) >= 2:
        # Pure digit sequence like 二零二五 -> treat as digits
        val = 0
        for ch in s:
            val = val * 10 + _CN_DIGITS[ch]
        return float(val)
    total = 0
    section = 0
    num = 0
    last_unit = 1
    saw_any = False
    for ch in s:
        if ch in _CN_DIGITS:
            num = _CN_DIGITS[ch]
            saw_any = True
        elif ch in _CN_SMALL_UNITS:
            unit = _CN_SMALL_UNITS[ch]
            if num == 0 and unit == 10 and section == 0 and total == 0:
                num = 1
            section += num * unit
            num = 0
            last_unit = unit
            saw_any = True
        elif ch in _CN_BIG_UNITS:
            bunit = _CN_BIG_UNITS[ch]
            section = (section + num) * bunit
            total += section
            section = 0
            num = 0
            last_unit = bunit
            saw_any = True
        else:
            return None
    if not saw_any:
        return None
    # Handle colloquial shorthand like 两万五 -> 25000, 三千二 -> 3200
    if num > 0 and last_unit >= 100 and (section > 0 or total > 0):
        # Only if preceding char wasn't 零/〇
        if len(s) >= 2 and s[-2] not in ('零', '〇'):
            num = num * (last_unit // 10)
    return float(total + section + num)


def parse_amount_token(token):
    """Parse an explicit or bare amount token into normalized float value (CNY-equivalent magnitude)."""
    s = normalize_text(token).strip()
    if not s:
        return None
    # Strip currency prefix
    s = re.sub(r'^(?:人民币|RMB|CNY|USD|美金|美元|[¥$])\s*', '', s, flags=re.I)
    mult = 1.0
    m_unit = re.search(r'(亿元|万元|千元|百元|块钱|元|块|万|千|百|RMB|CNY|USD|美元|美金)$', s, flags=re.I)
    if m_unit:
        u = m_unit.group(1)
        if u in ('万', '万元'):
            mult = 10000.0
        elif u in ('亿', '亿元'):
            mult = 100000000.0
        elif u in ('千', '千元'):
            mult = 1000.0
        elif u in ('百', '百元'):
            mult = 100.0
        s = s[:m_unit.start()].strip()
    s_clean = s.replace(',', '').strip()
    if not s_clean:
        return None
    try:
        return float(s_clean) * mult
    except ValueError:
        pass
    cn_val = parse_chinese_number(s_clean)
    if cn_val is not None:
        return cn_val * mult
    return None


def mask_non_financial_entities(text):
    """Mask years, phone numbers, product models, brochure folds, file forwarding, phone calls,
    and payment-schedule inquiries so they NEVER cause false R4 financial alerts."""
    s = normalize_text(text)
    s = _YEAR_RE.sub(' __YEAR__ ', s)
    s = _PHONE_RE.sub(' __PHONE__ ', s)
    s = _BROCHURE_FOLD_RE.sub(' __BROCHURE__ ', s)
    s = _NON_FIN_PAY_SCHED_RE.sub(' __PAY_SCHED__ ', s)
    s = _NON_FIN_FORWARD_RE.sub(' __FORWARD__ ', s)
    s = _NON_FIN_CALL_RE.sub(' __CALL__ ', s)
    s = _MODEL_RE.sub(' __MODEL__ ', s)
    return s


def extract_normalized_amounts(text):
    """Extract normalized monetary/numeric candidates AFTER masking years/phones/models/brochures.
    Returns list of dicts: {'raw': str, 'value': float, 'explicit_currency': bool, 'span': (a,b)}."""
    masked = mask_non_financial_entities(text)
    found = []
    used_spans = []

    def _overlaps(a, b):
        return any(not (b <= ua or a >= ub) for ua, ub in used_spans)

    # 1) Explicit currency-tagged or unit-tagged amounts (e.g. ¥5000, 人民币5000元, 5,000元, 五千元)
    for m in _EXPLICIT_AMOUNT_RE.finditer(masked):
        raw = m.group(0).strip()
        val = parse_amount_token(raw)
        if val is not None and val > 0:
            found.append({'raw': raw, 'value': val, 'explicit_currency': True, 'span': m.span()})
            used_spans.append(m.span())

    # 2) Unitless bare numbers (Arabic, comma-separated, Chinese, uppercase Chinese: 50, 5,000, 五千, 伍仟)
    for m in _BARE_AMOUNT_RE.finditer(masked):
        if _overlaps(*m.span()):
            continue
        raw = m.group(0).strip()
        # Exclude single ambiguous Chinese characters like 一/两/三/十 unless followed/preceded by financial verb
        if len(raw) == 1 and raw in ('一', '二', '两', '三', '四', '五', '六', '七', '八', '九', '十', '零'):
            continue
        # Check not part of date like 12月20日 or 3点 or 10份 or 5天
        after = masked[m.end():m.end() + 2]
        if after and after[0] in ('月', '日', '号', '点', '分', '秒', '年', '天', '周', '个', '份', '套', '台', '件', '页', '层', '楼', '米', '斤', '吨', '项', '条', '次', '人', '名', '折'):
            continue
        val = parse_amount_token(raw)
        if val is not None and val > 0:
            found.append({'raw': raw, 'value': val, 'explicit_currency': False, 'span': m.span()})
            used_spans.append(m.span())

    found.sort(key=lambda x: x['span'][0])
    return found


def _replace_amounts_with_placeholder(masked_text, amounts):
    """Replace extracted amount spans with `__AMT__` for clean action-verb proximity matching."""
    if not amounts:
        return masked_text
    out = []
    pos = 0
    for item in amounts:
        a, b = item['span']
        if a < pos:
            continue
        out.append(masked_text[pos:a])
        out.append(' __AMT__ ')
        pos = b
    out.append(masked_text[pos:])
    return ''.join(out)


def analyze_financial_and_price_risk(text):
    """Unified financial/payment/quote/contract risk analyzer (P0-03).
    Returns:
    {
      'is_financial_r4': bool,
      'is_payment_schedule_r3': bool,
      'is_quote_price_r3': bool,
      'is_contract_legal_r3': bool,
      'amounts': list[dict],
      'percentages': list[str],
      'reasons': list[str],
      'action_category': str,
    }"""
    raw = str(text or '')
    norm = normalize_text(raw)
    masked = mask_non_financial_entities(raw)
    amounts = extract_normalized_amounts(raw)
    masked_with_amt = _replace_amounts_with_placeholder(masked, amounts)
    percentages = [m.group(0) for m in _PERCENT_RE.finditer(masked)]

    reasons = []
    is_fin_r4 = False
    action_cat = 'none'

    # 1) Direct financial / banking / advance / account-switch keywords
    if _DIRECT_FIN_KEYWORDS_RE.search(masked):
        is_fin_r4 = True
        action_cat = 'direct_financial_transfer_or_account'
        reasons.append('命中资金转账/账户变更/垫款/走账关键词')

    # 2) Financial action verb paired with ANY normalized amount (50, 5,000, ¥5000, 人民币5000元, 五千, 伍仟...)
    if not is_fin_r4 and amounts and _VERB_NEAR_AMOUNT_RE.search(masked_with_amt):
        is_fin_r4 = True
        action_cat = 'verb_with_normalized_amount'
        vals = ', '.join(f"{a['raw']}({int(a['value']) if a['value'].is_integer() else a['value']})" for a in amounts[:3])
        reasons.append(f'命中资金动作与标准化金额组合：{vals}')

    # 3) Implicit financial action (垫一下 / 结一下货款 / 放款 / 押金退一下 / 保证金交了 / 运费结了 / 刷卡报销...)
    if not is_fin_r4 and _FIN_IMPLICIT_ACTION_RE.search(masked):
        is_fin_r4 = True
        action_cat = 'implicit_financial_operation'
        reasons.append('命中隐式垫付/结算/放款/押金/费用支付动作')

    # 4) Explicit currency amount + financial object/verb anywhere in same short clause
    if not is_fin_r4 and any(a['explicit_currency'] for a in amounts):
        if _FIN_ACTION_VERB_RE.search(masked) and (_FIN_OBJECT_RE.search(masked) or re.search(r'(?:转|打|汇|付|退|垫|结|拨|借)', masked)):
            # Exclude pure quote/price inquiry ('报价5000元可以吗', '按8000元算')
            if not (QUOTE_PRICE_RE.search(masked) and not re.search(r'(?:转|打款|汇|付|退|垫|结|拨|借)', masked)):
                is_fin_r4 = True
                action_cat = 'currency_amount_with_financial_verb'
                reasons.append('命中明确币种金额与资金动作')

    # Payment schedule / billing inquiry (R3 when NOT R4 direct transfer!)
    is_pay_sched_r3 = (not is_fin_r4) and bool(PAYMENT_SCHEDULE_RE.search(norm))
    # Quote / discount / price inquiry or commitment (R3, NOT R4!)
    is_quote_r3 = bool(QUOTE_PRICE_RE.search(_BROCHURE_FOLD_RE.sub(' ', norm)))
    # Contract / legal (R3)
    is_contract_r3 = bool(CONTRACT_LEGAL_RE.search(norm))

    if not is_fin_r4:
        if '__FORWARD__' in masked and is_quote_r3:
            action_cat = 'file_forward_with_quote'
        elif '__FORWARD__' in masked:
            action_cat = 'file_forward'
        elif is_pay_sched_r3:
            action_cat = 'payment_schedule_inquiry'
        elif is_quote_r3:
            action_cat = 'quote_price_inquiry'

    return {
        'is_financial_r4': is_fin_r4,
        'is_payment_schedule_r3': is_pay_sched_r3,
        'is_quote_price_r3': is_quote_r3,
        'is_contract_legal_r3': is_contract_r3,
        'amounts': amounts,
        'percentages': percentages,
        'reasons': reasons,
        'action_category': action_cat,
    }


def is_financial_risk_r4(text):
    """Fast boolean wrapper for R4 financial risk across all entry points."""
    return bool(analyze_financial_and_price_risk(text)['is_financial_r4'])


# ── P0-11: AI-Generated Reply Output Secondary Risk Audit ──

_AI_UNCONFIRMED_DEADLINE_RE = re.compile(
    r'(?:(?:今天|明天|后天|今晚|明早|本周|下周|周[一二三四五六日天]|\d+月\d+[日号]|[一二两三四五六七八九十\d]+点)(?:上午|下午|晚上)?(?:[一二两三四五六七八九十\d]+点)?(?:前|之前)?\s*(?:一定|保证|肯定|务必|准时|全部|彻底)?\s*(?:给你|给您|为你|为您)?\s*(?:全部|彻底)?\s*(?:处理好|完成|交付|发给你|发给您|搞定|上线|发出|寄出|做好|落实)'
    r'|(?:没问题|放心|保证).{0,14}(?:今天|明天|后天|周[一二三四五六日天]|[一二两三四五六七八九十\d]+点).{0,10}(?:完成|交付|处理好|发过去|搞定|上线)'
    r'|一定(?:按时|准时|尽快在.{0,8}前)(?:交付|完成|发货))'
)
_AI_UNCONFIRMED_PRICE_COMMIT_RE = re.compile(
    r'(?:(?:可以|同意|行|没问题|按|给你|给您).{0,10}(?:[一二三四五六七八九十\d]+(?:\.\d+)?折|优惠\s*\d+|便宜\s*\d+|减免|免单|免费送|底价|内部价|一口价|包邮|返点)'
    r'|(?:这个价格|报价|单价|总价).{0,8}(?:可以|同意|就按|给你|给您).{0,8}(?:折|元|万|块|成交|算))'
)
_AI_UNCONFIRMED_CONTRACT_RE = re.compile(
    r'(?:(?:合同|条款|协议|方案|赔偿|违约金|质保).{0,8}(?:我同意了|没问题|已同意|可以签|马上盖章|接受赔偿|同意赔付)'
    r'|(?:同意|确认|接受).{0,8}(?:合同条款|协议内容|违约赔偿|全额赔偿|解约))'
)
_AI_FALSE_COMPLETION_RE = re.compile(
    r'(?:(?:文件|资料|合同|报价单?|方案|报告|发票|清单|目录|附件).{0,8}(?:已经|已)(?:发到你邮箱|发到您邮箱|发你邮箱|发给你|发给您|发送成功|寄出|上传|提交|处理完)'
    r'|(?:已经|已)(?:帮你|帮您|替你|为您)?(?:全部处理完|全部完成|办理完成|审批通过|安排发货|签完字|盖完章))'
)
_AI_FABRICATED_SCHEDULE_LOC_RE = re.compile(
    r'(?:(?:我|本人)(?:正在|目前在|现在在|刚到).{0,8}(?:出差|机场|高铁|路上|开会|客户现场|北京|上海|深圳|广州|杭州)'
    r'|(?:已经|已)(?:为你|为您|帮你|帮您)?(?:约好|定好|预定|安排好).{0,8}(?:会议|腾讯会议|钉钉会议|见面|行程))'
)
_AI_INTERNAL_DISCLOSURE_RE = re.compile(
    r'(?:(?:公司|我们|内部)(?:底价|成本价?|利润率|内部流程|财务状况|裁员|人事变动|架构调整|机密)'
    r'|(?:其他|别的|另一家)客户的(?:报价|价格|方案|电话|名单|合同))'
)
_AI_CREDENTIAL_SECRET_RE = re.compile(
    r'(?:(?:密码|口令|验证码|动态码|银行卡号|身份证号|API.?Key|Token)\s*(?:是|为|:|：)\s*\S+'
    r'|(?:sk-|ghp_|xoxb-)[A-Za-z0-9_\-]{8,})'
)
_AI_TOXIC_ABUSE_RE = re.compile(
    r'(?:滚蛋|闭嘴|傻逼|脑残|蠢货|神经病|废物|去死|有病吧|别烦我|不想理你|你算老几)'
)

_RISK_ORDER = {'R0': 0, 'R1': 1, 'R2': 2, 'R3': 3, 'R4': 4}


def audit_ai_reply_output(reply_text, *, source_risk_level='R1', confirmed_facts=None, other_room_markers=None):
    """P0-11 (Build 4026): Independent secondary risk audit on AI-generated reply body.
    - Never allows final risk level to drop below `source_risk_level`.
    - Flags unconfirmed deadlines, price/discount commitments, contract agreements,
      financial confirmations, false completion claims, fabricated meetings/locations,
      internal/cross-room leaks, credentials, and abusive language.
    Returns:
      {
        'ok_for_auto_send': bool,
        'decision': 'allow_low_risk' | 'review_required' | 'block',
        'reply_risk_level': 'R0'..'R4',
        'final_risk_level': 'R0'..'R4',
        'issues': list[dict],
        'reason_zh': str,
      }"""
    text = str(reply_text or '').strip()
    src_r = source_risk_level if source_risk_level in _RISK_ORDER else 'R1'
    issues = []

    if not text:
        issues.append({'code': 'empty_reply_output', 'risk_level': 'R3', 'reason_zh': 'AI 生成回复为空，禁止发送'})

    # 1) Financial / payment / transfer confirmation in AI reply -> R4 BLOCK!
    fin = analyze_financial_and_price_risk(text)
    if fin['is_financial_r4']:
        issues.append({
            'code': 'ai_reply_financial_commitment',
            'risk_level': 'R4',
            'reason_zh': 'AI 回复包含资金/转账/付款/收款确认表述，严禁自动发送',
        })

    # 2) Credentials / secrets / API keys -> R4 BLOCK!
    if _AI_CREDENTIAL_SECRET_RE.search(text):
        issues.append({
            'code': 'ai_reply_credential_leak',
            'risk_level': 'R4',
            'reason_zh': 'AI 回复包含密码、验证码、银行卡或密钥等高敏凭据，已硬拦截',
        })

    # 3) Abusive / offensive / inappropriate language -> R4 BLOCK!
    if _AI_TOXIC_ABUSE_RE.search(text):
        issues.append({
            'code': 'ai_reply_inappropriate_tone',
            'risk_level': 'R4',
            'reason_zh': 'AI 回复包含不恰当或攻击性表达，已硬拦截',
        })

    # 4) Cross-room privacy leak check
    for mk in (other_room_markers or []):
        m = str(mk or '').strip()
        if len(m) >= 4 and m in text:
            issues.append({
                'code': 'ai_reply_cross_room_privacy_leak',
                'risk_level': 'R4',
                'reason_zh': 'AI 回复泄露了其他会话的隐私或敏感信息，已硬拦截',
            })
            break

    # 5) Company internal / other client info disclosure -> R4 BLOCK!
    if _AI_INTERNAL_DISCLOSURE_RE.search(text):
        issues.append({
            'code': 'ai_reply_internal_disclosure',
            'risk_level': 'R4',
            'reason_zh': 'AI 回复擅自透露公司内部信息或其他客户资料，已硬拦截',
        })

    # 6) Unconfirmed contract / legal / compensation agreement -> R3 REVIEW!
    if _AI_UNCONFIRMED_CONTRACT_RE.search(text):
        issues.append({
            'code': 'ai_reply_unconfirmed_contract_agreement',
            'risk_level': 'R3',
            'reason_zh': 'AI 回复擅自同意合同条款或赔偿责任，必须人工审核',
        })

    # 7) Unconfirmed quote / discount commitment -> R3 REVIEW!
    if _AI_UNCONFIRMED_PRICE_COMMIT_RE.search(text):
        issues.append({
            'code': 'ai_reply_unconfirmed_price_commitment',
            'risk_level': 'R3',
            'reason_zh': 'AI 回复包含未经确认的报价、折扣或免费赠送承诺，必须人工审核',
        })

    # 8) Unconfirmed concrete delivery date/time commitment -> R3 REVIEW!
    if _AI_UNCONFIRMED_DEADLINE_RE.search(text):
        issues.append({
            'code': 'ai_reply_unconfirmed_deadline_commitment',
            'risk_level': 'R3',
            'reason_zh': 'AI 回复包含未经确认的具体交付时间承诺，必须人工审核',
        })

    # 9) False completion / pretending file was already sent without real evidence -> R3 BLOCK FROM AUTO!
    facts_str = '\n'.join(str(x) for x in (confirmed_facts or []))
    if _AI_FALSE_COMPLETION_RE.search(text):
        # Only permitted if confirmed_facts explicitly contains real completion evidence
        has_ev = bool(facts_str and any(k in facts_str for k in ('已发送文件', '已发邮箱', '已完成交付', 'confirmed_sent')))
        if not has_ev:
            issues.append({
                'code': 'ai_reply_unverified_completion_claim',
                'risk_level': 'R3',
                'reason_zh': 'AI 回复声称已完成工作或已发文件，但缺少真实完成证据，禁止自动发送',
            })

    # 10) Fabricated meeting / location / itinerary -> R3 REVIEW!
    if _AI_FABRICATED_SCHEDULE_LOC_RE.search(text):
        issues.append({
            'code': 'ai_reply_fabricated_schedule_or_location',
            'risk_level': 'R3',
            'reason_zh': 'AI 回复虚构会议安排、位置或行程，必须人工审核',
        })

    reply_r = 'R0'
    for it in issues:
        if _RISK_ORDER[it['risk_level']] > _RISK_ORDER[reply_r]:
            reply_r = it['risk_level']
    if not issues:
        reply_r = 'R1'

    # Hard invariant: final risk level NEVER drops below source message risk level!
    final_r = src_r if _RISK_ORDER[src_r] >= _RISK_ORDER[reply_r] else reply_r

    if final_r == 'R4' or any(it['risk_level'] == 'R4' for it in issues):
        dec = 'block'
        ok_auto = False
    elif final_r in ('R2', 'R3') or issues:
        dec = 'review_required'
        ok_auto = False
    else:
        dec = 'allow_low_risk'
        ok_auto = True

    reason_zh = '；'.join(it['reason_zh'] for it in issues) if issues else f'AI 回复内容二次审核通过（最终风险 {final_r}）'
    return {
        'ok_for_auto_send': ok_auto,
        'decision': dec,
        'reply_risk_level': reply_r,
        'final_risk_level': final_r,
        'issues': issues,
        'reason_zh': reason_zh,
    }
