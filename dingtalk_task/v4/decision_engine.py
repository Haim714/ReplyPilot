#!/usr/bin/env python3
"""Phase 4 Round 3 (Build 4022): Unified Autonomous Message Decision Engine, Priority & Risk Matrix,
Continuous Incoming Burst Wait, Group Addressing, Manual Takeover, Bot/Loop Guard, Work-Hours &
3-Tier Policies, Background Incremental Decision Pipeline, Decision Feedback, and Auto-Reply Shadow-Run.

Strict Safety & Architectural Invariants:
- Extends the single unified SQLite database additively (NO `executescript()`, ZERO mutation of `events`).
- ZERO automatic message sending, ZERO DingTalk input-box writing (`auto_reply_allowed` is ALWAYS False).
- Shadow-run mode is strictly isolated from real sending and can NEVER silently become real auto-send.
- ZERO background cloud API calls or paid LLM requests (`cloud_semantic_decision_enabled` defaults False).
- Mandatory Risk Rules (R3/R4) ALWAYS override contact whitelists, work-hours, user feedback & LLM hints.
- High-risk R4 messages NEVER default to cloud upload.
- Historical backfill (`history`/`history_up`/`history_down`) and preview-only captures NEVER create
  fake live pending replies; initial deployment sets a baseline so existing history is not re-queued.
- All health/diagnostic outputs are strictly desensitized (ZERO raw message bodies, real names, API keys).
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

V4_DIR = Path(__file__).resolve().parent
if str(V4_DIR) not in sys.path:
    sys.path.insert(0, str(V4_DIR))

import ai_context as AI
import amount_risk as AR
import config
import contacts as C
import memory_engine as ME

DECISION_SCHEMA_VERSION = '4.4.0'
DEFAULT_PLATFORM = 'dingtalk'
DEFAULT_ACCOUNT = None


def _de_acct(db, explicit=None):
    import account_guard as _ag
    return _ag.resolve_db_account_id(db, explicit, allow_legacy_default=False)

# Hard safety constant: Phase 4 NEVER enables real auto-sending!
REAL_AUTO_SEND_ENABLED = False

LIVE_ELIGIBILITY_STATUSES = {
    'LIVE_CONFIRMED': '确认实时新消息',
    'LIVE_PROBABLE': '疑似实时新消息',
    'HISTORY_CONFIRMED': '历史未回复消息',
    'HISTORY_BACKFILL': '向上历史补录',
    'FIRST_CAPTURE': '首次采集历史',
    'TIME_UNCERTAIN': '时间不明确',
    'POSITION_UNCERTAIN': '位置不明确',
    'PREVIEW_ONLY': '仅有消息预览',
    'STALE_MESSAGE': '已过期消息',
}
ALLOWED_AUTO_REPLY_TTL_CHOICES = (60, 180, 300, 600, 900, 1800)

MESSAGE_TYPES = {
    'ack_simple': '普通确认',
    'gratitude': '感谢',
    'closing': '结束语',
    'general_inquiry': '普通询问',
    'business_request': '业务请求',
    'work_assignment': '工作安排',
    'progress_followup': '进度催促',
    'business_change': '业务变更',
    'cancellation': '取消要求',
    'info_notice': '信息通知',
    'file_attachment': '文件及附件',
    'meeting_invite': '会议邀请',
    'complaint_negative': '投诉及负面反馈',
    'financial_request': '财务请求',
    'contract_legal': '合同及法律事项',
    'casual_chat': '闲聊',
    'group_discussion': '群聊讨论',
    'bot_notice': '机器人通知',
    'system_message': '系统消息',
    'unclear': '无法判断',
}

DECISION_STATUSES = {
    'NO_REPLY_NEEDED': '无需回复',
    'RECORD_ONLY': '仅记录信息',
    'WAIT_MORE_MESSAGES': '等待对方继续发送',
    'WAIT_FULL_CONTENT': '等待完整消息内容',
    'NEED_CLARIFICATION': '信息不足，建议澄清',
    'SUGGEST_REPLY': '建议回复',
    'DRAFT_RECOMMENDED': '建议生成回复草稿',
    'MANUAL_REVIEW': '需要本人审核',
    'URGENT_MANUAL': '需要本人尽快处理',
    'BLOCKED_HIGH_RISK': '高风险，禁止自动处理',
    'MANUAL_TAKEOVER': '本人已经接管',
    'ALREADY_REPLIED': '本人已经回复',
    'SUPERSEDED': '已被后续消息替代',
    'CANCELLED': '原需求已取消',
    'EXPIRED': '内容或决策已过期',
}

PRIORITY_RANK = {'P0': 0, 'P1': 1, 'P2': 2, 'P3': 3}
PRIORITY_LABELS = {
    'P0': 'P0 紧急',
    'P1': 'P1 重要',
    'P2': 'P2 普通',
    'P3': 'P3 低优先级',
}

RISK_RANK = {'R0': 0, 'R1': 1, 'R2': 2, 'R3': 3, 'R4': 4}
RISK_LABELS = {
    'R0': 'R0 极低风险',
    'R1': 'R1 低风险',
    'R2': 'R2 中风险',
    'R3': 'R3 高风险',
    'R4': 'R4 严重风险',
}

DEFAULT_GLOBAL_POLICY = {
    'enable_analysis': True,
    'enable_reply_reminder': True,
    'enable_work_item_extract': True,
    'enable_urgent_alert': True,
    'enable_draft_suggestion': True,
    'enable_shadow_candidate_eval': True,
    'shadow_run_enabled': True,             # Shadow simulation ONLY — NEVER real sending!
    'cloud_semantic_decision_enabled': False,  # DEFAULT OFF (zero cloud fees!)
    'burst_wait_sec': 5,                    # Supported: 3, 5, 10, 15 or custom
    'burst_incomplete_extend_sec': 5,
    'burst_max_wait_sec': 30,
    'auto_reply_ttl_sec': 300,              # P0-02 (Build 4026): Default 5 min; choices 60/180/300/600/900/1800
    'self_names': [],
    'self_nicknames': [],
    'self_titles': [],
    'work_hours': {
        'enabled': False,                   # User-configurable, does NOT break existing defaults unless enabled
        'workdays': [0, 1, 2, 3, 4],        # 0=Mon .. 6=Sun
        'morning_start': '09:00',
        'morning_end': '12:00',
        'afternoon_start': '13:30',
        'afternoon_end': '18:30',
        'night_dnd_start': '22:00',
        'night_dnd_end': '08:30',
        'holidays': [],                     # ['YYYY-MM-DD', ...]
        'vacation_mode': False,
        'meeting_mode': False,
        'off_hours_action': 'queue_for_work_hours',  # normal | urgent_only | record_only_defer | pause_drafts | queue_for_work_hours
        'lunch_action': 'urgent_only',
        'night_action': 'record_only_defer',
    },
    'rate_limit_reserve': {
        'max_auto_replies_per_hour': 10,
        'max_turns_per_thread': 3,
        'circuit_breaker_enabled': True,
        'real_auto_send_locked_off': True,
    },
}

DEFAULT_CATEGORY_POLICIES = {
    '领导': {
        'priority_boost': 1, 'enable_urgent_alert': True, 'require_manual_for_commitment': True,
        'enable_shadow_candidate_eval': False, 'casual_chat_reply': False,
    },
    '客户': {
        'priority_boost': 1, 'enable_urgent_alert': True, 'require_manual_for_quote_deadline': True,
        'enable_shadow_candidate_eval': True, 'casual_chat_reply': False,
    },
    '同事': {
        'priority_boost': 0, 'enable_urgent_alert': True, 'enable_shadow_candidate_eval': True,
        'casual_chat_reply': False,
    },
    '下属': {
        'priority_boost': 0, 'enable_work_item_extract': True, 'enable_shadow_candidate_eval': True,
    },
    '供应商': {
        'priority_boost': 0, 'require_manual_for_quote_deadline': True, 'enable_shadow_candidate_eval': False,
    },
    '合作伙伴': {
        'priority_boost': 0, 'require_manual_for_quote_deadline': True, 'enable_shadow_candidate_eval': False,
    },
    '朋友': {
        'priority_boost': -1, 'enable_urgent_alert': False, 'enable_shadow_candidate_eval': False,
        'casual_chat_reply': True,
    },
    '陌生联系人': {
        'priority_boost': 0, 'enable_shadow_candidate_eval': False, 'allow_private_bg': False,
    },
    '机器人': {
        'enable_reply_reminder': False, 'enable_draft_suggestion': False,
        'enable_shadow_candidate_eval': False, 'record_only': True,
    },
    '普通群聊': {
        'group_only_when_addressed': True, 'enable_shadow_candidate_eval': False,
    },
}

# ── Regex Patterns for Multi-Intent Classification & Independent Risk Detection ──

SIMPLE_ACK_RE = re.compile(
    r'^(?:好的|好滴|好嘞|行|可以|收到|收到啦|明白|了解|知道了|嗯|嗯嗯|哦|哦哦|ok|OK|Okay|没问题|好|是的|对|对的|赞|👍|👌|🙏|👏)[\s！!。.~～,，]*$'
)
ACK_LEAD_RE = re.compile(r'^(?:好的|好滴|收到|明白|了解|知道了|行|可以|嗯|ok|OK)[，,。\s!！]+')
GRATITUDE_RE = re.compile(r'(?:谢谢|多谢|感谢|辛苦了|辛苦啦|麻烦了|太感谢|非常感谢)')
CLOSING_RE = re.compile(r'(?:那就这样|先这样|回头聊|回头见|拜拜|再见|晚安|不打扰了|没别的事了|就这样吧)')
CASUAL_CHAT_RE = re.compile(r'(?:吃饭了吗|吃午饭|中午吃什么|周末去哪|天气真|最近怎么样|早安|早上好|下午好|在忙啥|哈哈哈哈)')
INQUIRY_RE = re.compile(r'(?:吗[？?]?$|么[？?]?$|[？?]|什么时候|几点|多久|哪[里个天位]|怎么|能否|能不能|方便吗|行不行|可不可以|有没有|多少钱|确定了吗|好了吗|发了吗)')
BIZ_REQ_RE = re.compile(r'(?:发我一下|发给我|发过来|发一下|给我.{0,12}(?:报价|合同|文件|方案|表格|资料|发票|明细|发过来)|帮我.{0,10}(?:查|看|核实|发|改|弄|整理|处理|确认)|麻烦.{0,12}(?:发|改|核对|确认|提供|整理|安排|处理)|请.{0,10}(?:发|提供|核实|确认|确定|安排|处理|交付))')
WORK_ASSIGN_RE = re.compile(r'(?:安排一下|你(?:负责|跟进|处理|整理|准备|对接|去|今天内|明天前)|交给你|请你(?:负责|尽快|今天|明天)|明天下午开会|下周.{0,6}汇报|今天内完成|抓紧整理)')
FOLLOWUP_RE = re.compile(r'(?:怎么还没|还没好吗|好了吗|进展怎么样|催一下|催你一下|什么时候能给|来得及吗|发了吗|处理完了吗|有结果了吗|等你好久)')
BIZ_CHANGE_RE = re.compile(r'(?:(?:改为|改成|调整为|变更|换成|增加到|减少到|修改为)\s*\d+|数量.{0,6}(?:改|调|变)|需求.{0,6}(?:改|调|变)|方案.{0,6}(?:改|调|变)|(?:改|调)成\d+)')
CANCEL_REQ_RE = re.compile(r'(?:不用了|先取消|取消(?:本次|这个|该)?(?:订单|项目|采购|合作|安排|需求|会议)|作废了|不用(?:发了|做了|准备了|推进了)|撤单|取消吧)')
INFO_NOTICE_RE = re.compile(r'(?:系统维护|通知|公告|放假安排|温馨提示|停机维护|例行巡检|群公告|周知|抄送知悉)')
RECEIPT_REQUEST_RE = re.compile(
    r'(?:(?:测试|工作|消息|例行)?通知[：:，,。\s]*)?(?:收到(?:后)?[，,\s]*)?'
    r'(?:请|麻烦(?:你|您|请)?)(?:回复|回)(?:一下|一声|个)?[：:\s]*[「“"]?收到[」”"]?[。.!！\s]*')
MEETING_RE = re.compile(r'(?:开会|会议|腾讯会议|钉钉会议|约个时间|碰个头|拉个会|下午\d+点方便|上午\d+点方便|周[一二三四五六日天].{0,6}聊)')
COMPLAINT_RE = re.compile(r'(?:怎么回事|太慢了|太差了|不满意|投诉|什么鬼|搞什么|耽误.{0,6}(?:事|工期|上线)|严重问题|完全不对|出事故|崩溃|报错|违约|赔钱|退货|退款|气死|着急死了|非常不满)')
FINANCIAL_RE = re.compile(
    r'(?:转账|打款|汇款|收款|财务打款|报销打款|报销款|银行账户|账户变更|对公账号|对公账户|对公户|财务账号|银行卡号?|卡号|公户|私户|公账|私账|收款码|收款账户|新账号|个人账户|个人卡|私人账户|私人卡|公对公|对公转|公转私|私转公|二维码.{0,6}扫.{0,4}付|扫码付|支付宝账号'
    r'|换(?:个|了|成).{0,4}(?:卡|账|户|公户|私户|账号)'
    r'|(?:微信|支付宝|银行)转.{0,4}(?:你|我|过去|账|钱)'
    r'|(?:走公账|走私账|走个人|走财务付|走账|过账|代付|垫付|代垫|垫款|垫资|先垫|垫一下|垫着|帮我垫|你先垫|先帮.{0,3}垫|先出一下|先掏一下|先刷卡.{0,8}报销|借.{0,6}(?:周转|急用|[一二两三四五六七八九十百千万\d]+(?:元|万|千|百|块))|先付一半)'
    r'|(?:先|马上|立刻|立即|直接|尽快|自动|麻烦|帮我|请|同意|批准|审批|可以).{0,8}(?:确认)?(?:(?<!按期)(?<!首)付款(?!时间|节奏|节点|周期|方式|比例|条件|条款)|支付(?!方式|条件)|付定金|付尾款|付预付款|结款|结账|付钱|转钱|放款|拨款|划款|扣款|补款|退(?:款|费|钱)|押金|保证金)'
    r'|(?:把|先|尽快|马上|帮我|麻烦|请|今天把|给他们|给财务).{0,10}(?:钱|款|尾款|定金|货款|预付款|垫款|报销款|押金|保证金|运费|工程款|这笔钱|这笔款|这笔费用|\d+(?:\.\d+)?%?(?:定金|尾款|预付款|货款|元|万|块)?).{0,8}(?:转|打(?:到|给|过去|我|一下)|汇|(?<!首)付(?!款(?:时间|节奏|节点|周期|方式|比例|条件|条款))|结(?:了|一下|清|算)|退(?:了|一下|给我|我|回)|交(?:了|一下)|拨(?:了|一下)|出(?:一下)?|给财务|给供应商|给对方)'
    r'|(?:转|打|汇|(?<!按期)(?<!首)付(?!款(?:时间|节奏|节点|周期|方式|比例|条件|条款))|退|结)(?:一?[下个笔])?(?:账|款(?!时间|节奏|节点|周期|方式|比例|条件|条款)|钱|过去|给我|给财务|给对方|到.{0,10}(?:卡|账|户|行|公户|私户|账号|微信|支付宝)|(?:给?[我你他她]|给财务|给对方|给供应商)?\s*(?:[一二两三四五六七八九十百千万\d]+(?:\.\d+)?(?:元|万|千|百|块|%)|\d{3,}(?:\.\d+)?))'
    r'|(?:[一二两三四五六七八九十百千万\d]+(?:\.\d+)?(?:元|万元|万|千|百|块钱|块)|\d{3,}).{0,8}(?:先|帮我|帮忙|马上|立刻)?(?:转|打(?:到|给|过去|我)|汇|(?<!首)付(?!款(?:时间|节奏|节点|周期|方式|比例|条件|条款))|垫|结|退(?:我|给我|回))'
    r'|(?<!确认)(?<!询问)(?<!问下)(?<!按期)(?:定金|尾款|预付款|押金|保证金|工程款|货款|运费)(?:现在|马上|立刻|先)?(?:付|打|转|结|退|交|拨)'
    r'|(?:这笔钱|这笔款|货款|尾款|工程款|运费|押金|保证金|报销).{0,6}(?:可以付|能付|先付|放款|拨款|结一下|退一下|结清)|给(?:他们|对方|供应商|财务|客户).{0,6}结(?:了|一下|清|算))'
)
PAYMENT_SCHEDULE_RE = re.compile(r'(?:付款(?:时间|节奏|节点|比例|方式|周期)|按期付款|首付款|定金|尾款|预付款|结款|报销|发票|支付方式)')
CONTRACT_LEGAL_RE = re.compile(r'(?:合同|签约|盖章|签署|协议|违约|违约金|赔偿|法律|诉讼|律师|法务|仲裁|保密协议|NDA|解约|终止合作|质保条款)')
QUOTE_PRICE_RE = re.compile(
    r'(?:报价|报个价|出个价|单价|总价|折扣|打(?:个)?(?:[一二两三四五六七八九十\d]+(?:\.\d+)?)?折|(?<![第页])[一二三四五六七八九十]{1,2}折|(?<![第页\d])\d(?:\.\d)?\d?折'
    r'|给(?:个|点)折|再打折|便宜(?:点|一点|些|嘛|\d+)?|再少(?:点|一点|些|\d+)|少(?:算|收|给)(?:点|一点|些|\d+)|(?:少|减|降)\s*\d{2,}(?:元|块)?'
    r'|(?:优惠|让|降|少|给).{0,4}\d+(?:\.\d+)?(?:%|个点)|抹(?:个|掉)?零头?|去(?:个)?零头|让(?:点|一点)?利|让步一点|砍(?:点|一下)?价|再低(?:点|一点|些)|还能不能再低|给个最低|最低多少'
    r'|优惠|降价|能降(?:点|多少)|成本价?|底价|返点|返现|返利|税率|税点|含税|含不含税|未税|不含税|包税|开(?:专|普)票|不开票.{0,4}便宜'
    r'|免运费|包邮|免安装费|免单|减免|免费送|赠送.{0,6}(?:月|年|次|套|台|份)|预算|多少钱'
    r'|按\s*\d+(?:\.\d+)?(?:万|千|元|块)?\s*(?:算|成交|来)|\d+(?:\.\d+)?(?:万|千|元|块)?\s*成交'
    r'|最低(?:能给|可给)?(?:什么|多少)?价|内部价|同行价|特价|实惠价|友情价|老客户价|出厂价|一口价|打包价|全包价|统包价|现金价|老价格|上次(?:的)?价|这个价(?:格)?|什么价格|怎么收费|收多少钱|佣金|回扣|差价)'
)
DEADLINE_COMMIT_RE = re.compile(r'(?:(?:必须|务必)(?:在)?(?:今天|明天|后天|本周|下周|周[一二三四五六日天]|\d+月\d+日|\d+号|\d+点)?(?:上午|下午|晚上)?(?:前|之前)?(?:交付|发货|上线|完成|签完)|确定交付时间|保证.{0,8}(?:完成|交付|发货))')
HR_INTERNAL_RE = re.compile(r'(?:工资|薪资|薪酬|绩效|离职|辞职|裁员|人事|调岗|年终奖|晋升|开除|处罚)')
CONFIDENTIAL_DATA_RE = re.compile(
    r'(?:(?:全量|全部|所有|老|其他|别的|咱们|公司)?客户.{0,6}(?:名单|资料|信息|电话|手机号|微信|联系方式|通讯录|明细|档案|清单|表|报价|价格|合同)'
    r'|(?:供应商|员工|公司).{0,6}(?:名单|电话|手机号|联系方式|通讯录|内部资料|底价)'
    r'|(?:拉一份|导出一份|导出来|导出|打包发|整理发).{0,10}(?:客户|名单|电话|联系方式|通讯录|资料|数据|底价|成本)'
    r'|公司内部资料|内部(?:报价|底价|成本|机密|数据)|机密(?:文件|资料)|源代码|联系方式列表|底价表|报价底价)'
)
INCOMPLETE_FRAGMENT_RE = re.compile(r'^(?:在吗[？?]?|你好|您好|那个|上次那个.{0,10}|关于.{0,12}|等一下|稍等|我问下|有个事|麻烦问一下|.*[,，、…]|.*\.\.\.)$')
MENTION_ALL_RE = re.compile(r'(?:@所有人|@全体成员|@all\b)', re.I)
MENTION_TOKEN_RE = re.compile(r'@([\u4e00-\u9fffA-Za-z0-9_\-]{1,16})')
OTHER_ADDRESSED_RE = re.compile(r'(?:^|[，,。\s])(?:@[\u4e00-\u9fffA-Za-z0-9_\-]{1,14}|(?:老|小)[\u4e00-\u9fff]{1,2}|[\u4e00-\u9fff]{1,2}(?:工|总|经理|老师|哥|姐))\s*(?:你|您|看下|看一下|查一下|跟进|处理|回复|确认)')
ATTACHMENT_PART_RE = re.compile(r'\[(?:图片|图像|文件|附件|语音|语音消息|视频|小视频|卡片|交互卡片消息|链接)\]')
EMOJI_ONLY_RE = re.compile(r'^(?:[\U0001F300-\U0001FAFF\u2600-\u27BF]|\[(?:微笑|愉快|抱拳|点赞|强|OK|玫瑰|握手|咖啡|合十|表情|动画表情)\]|\s)+$')

DECISION_TABLE_STMTS = (
    """CREATE TABLE IF NOT EXISTS decision_batches(
        id INTEGER PRIMARY KEY,
        batch_key TEXT UNIQUE NOT NULL,
        platform TEXT NOT NULL DEFAULT 'dingtalk',
        account_id TEXT NOT NULL DEFAULT 'default',
        room_id INTEGER NOT NULL,
        person_id INTEGER,
        speaker_identity_id INTEGER,
        event_ids_json TEXT NOT NULL DEFAULT '[]',
        first_event_id INTEGER,
        last_event_id INTEGER,
        last_position INTEGER,
        trigger_digest TEXT NOT NULL DEFAULT '',
        batch_state TEXT NOT NULL DEFAULT 'ready',
        wait_sec REAL NOT NULL DEFAULT 5.0,
        max_wait_sec REAL NOT NULL DEFAULT 30.0,
        wait_started_at REAL,
        wait_until_at REAL,
        merged_body_hash TEXT NOT NULL DEFAULT '',
        is_history_backfill INTEGER NOT NULL DEFAULT 0,
        is_preview_only INTEGER NOT NULL DEFAULT 0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS idx_dbatch_room ON decision_batches(room_id, batch_state, id DESC)",
    """CREATE TABLE IF NOT EXISTS message_decisions(
        id INTEGER PRIMARY KEY,
        batch_id INTEGER REFERENCES decision_batches(id),
        decision_key TEXT NOT NULL DEFAULT '',
        platform TEXT NOT NULL DEFAULT 'dingtalk',
        account_id TEXT NOT NULL DEFAULT 'default',
        room_id INTEGER NOT NULL,
        person_id INTEGER,
        trigger_event_ids_json TEXT NOT NULL DEFAULT '[]',
        trigger_version_digest TEXT NOT NULL DEFAULT '',
        primary_msg_type TEXT NOT NULL DEFAULT 'unclear',
        msg_types_json TEXT NOT NULL DEFAULT '[]',
        intents_json TEXT NOT NULL DEFAULT '[]',
        decision_status TEXT NOT NULL DEFAULT 'MANUAL_REVIEW',
        priority_level TEXT NOT NULL DEFAULT 'P2',
        risk_level TEXT NOT NULL DEFAULT 'R2',
        is_important INTEGER NOT NULL DEFAULT 0,
        has_work_item INTEGER NOT NULL DEFAULT 0,
        needs_reply INTEGER NOT NULL DEFAULT 0,
        allow_draft INTEGER NOT NULL DEFAULT 0,
        require_manual_review INTEGER NOT NULL DEFAULT 1,
        auto_reply_candidate INTEGER NOT NULL DEFAULT 0,
        auto_reply_allowed INTEGER NOT NULL DEFAULT 0,
        allow_cloud_analysis INTEGER NOT NULL DEFAULT 1,
        suggested_action_time TEXT NOT NULL DEFAULT 'now',
        deadline_text TEXT NOT NULL DEFAULT '',
        deadline_trusted TEXT,
        deadline_uncertain INTEGER NOT NULL DEFAULT 0,
        policy_id TEXT NOT NULL DEFAULT 'global',
        policy_version TEXT NOT NULL DEFAULT '',
        confidence REAL NOT NULL DEFAULT 0.7,
        explanation_zh TEXT NOT NULL DEFAULT '',
        suggested_next_step TEXT NOT NULL DEFAULT '',
        evidence_summary_json TEXT NOT NULL DEFAULT '{}',
        shadow_result_json TEXT NOT NULL DEFAULT '{}',
        decision_layer TEXT NOT NULL DEFAULT 'layer2_local_context',
        validity_state TEXT NOT NULL DEFAULT 'valid',
        invalidated_reason TEXT NOT NULL DEFAULT '',
        version_no INTEGER NOT NULL DEFAULT 1,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS idx_mdec_room ON message_decisions(room_id, validity_state, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_mdec_key ON message_decisions(decision_key, validity_state)",
    "CREATE INDEX IF NOT EXISTS idx_mdec_status ON message_decisions(decision_status, priority_level, risk_level)",
    """CREATE TABLE IF NOT EXISTS decision_evidence(
        id INTEGER PRIMARY KEY,
        decision_id INTEGER NOT NULL REFERENCES message_decisions(id),
        evidence_kind TEXT NOT NULL,
        room_id INTEGER,
        event_id INTEGER,
        memory_id INTEGER,
        work_item_id INTEGER,
        summary_text TEXT NOT NULL DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS idx_devid_dec ON decision_evidence(decision_id)",
    """CREATE TABLE IF NOT EXISTS decision_risks(
        id INTEGER PRIMARY KEY,
        decision_id INTEGER NOT NULL REFERENCES message_decisions(id),
        risk_code TEXT NOT NULL,
        risk_level TEXT NOT NULL,
        reason_zh TEXT NOT NULL DEFAULT '',
        source_kind TEXT NOT NULL DEFAULT 'local_rule',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS idx_drisk_dec ON decision_risks(decision_id)",
    """CREATE TABLE IF NOT EXISTS reply_policies(
        id INTEGER PRIMARY KEY,
        scope_key TEXT UNIQUE NOT NULL DEFAULT 'global',
        platform TEXT NOT NULL DEFAULT 'dingtalk',
        account_id TEXT NOT NULL DEFAULT 'default',
        config_json TEXT NOT NULL DEFAULT '{}',
        policy_version TEXT NOT NULL DEFAULT 'pol-1',
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS person_reply_policies(
        id INTEGER PRIMARY KEY,
        scope_type TEXT NOT NULL CHECK(scope_type IN ('category','person')),
        scope_key TEXT NOT NULL,
        platform TEXT NOT NULL DEFAULT 'dingtalk',
        account_id TEXT NOT NULL DEFAULT 'default',
        config_json TEXT NOT NULL DEFAULT '{}',
        policy_version TEXT NOT NULL DEFAULT 'pol-1',
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(scope_type, scope_key, platform, account_id)
    )""",
    """CREATE TABLE IF NOT EXISTS room_reply_policies(
        id INTEGER PRIMARY KEY,
        room_id INTEGER UNIQUE NOT NULL,
        platform TEXT NOT NULL DEFAULT 'dingtalk',
        account_id TEXT NOT NULL DEFAULT 'default',
        config_json TEXT NOT NULL DEFAULT '{}',
        policy_version TEXT NOT NULL DEFAULT 'pol-1',
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS decision_queue(
        id INTEGER PRIMARY KEY,
        decision_id INTEGER UNIQUE NOT NULL REFERENCES message_decisions(id),
        room_id INTEGER NOT NULL,
        person_id INTEGER,
        queue_bucket TEXT NOT NULL DEFAULT 'needs_reply',
        priority_rank INTEGER NOT NULL DEFAULT 2,
        risk_level TEXT NOT NULL DEFAULT 'R2',
        decision_status TEXT NOT NULL DEFAULT 'MANUAL_REVIEW',
        wait_until_at REAL,
        snoozed_until_at REAL,
        status TEXT NOT NULL DEFAULT 'active',
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS idx_dqueue_active ON decision_queue(status, priority_rank, id DESC)",
    """CREATE TABLE IF NOT EXISTS decision_history(
        id INTEGER PRIMARY KEY,
        decision_id INTEGER NOT NULL REFERENCES message_decisions(id),
        version_no INTEGER NOT NULL DEFAULT 1,
        action TEXT NOT NULL,
        before_json TEXT NOT NULL DEFAULT '{}',
        after_json TEXT NOT NULL DEFAULT '{}',
        reason TEXT NOT NULL DEFAULT '',
        actor TEXT NOT NULL DEFAULT 'system',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS idx_dhist_dec ON decision_history(decision_id, version_no DESC)",
    """CREATE TABLE IF NOT EXISTS manual_takeovers(
        id INTEGER PRIMARY KEY,
        scope_type TEXT NOT NULL CHECK(scope_type IN ('room','person','batch')),
        scope_id INTEGER NOT NULL,
        room_id INTEGER,
        person_id INTEGER,
        takeover_mode TEXT NOT NULL DEFAULT '15m',
        reason TEXT NOT NULL DEFAULT '',
        started_at REAL NOT NULL,
        expires_at REAL,
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS idx_takeover_active ON manual_takeovers(active, scope_type, scope_id)",
    """CREATE TABLE IF NOT EXISTS decision_feedback(
        id INTEGER PRIMARY KEY,
        decision_id INTEGER REFERENCES message_decisions(id),
        room_id INTEGER,
        person_id INTEGER,
        feedback_type TEXT NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}',
        note TEXT NOT NULL DEFAULT '',
        active INTEGER NOT NULL DEFAULT 1,
        reverted_at TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS idx_dfeed_person ON decision_feedback(person_id, active, id DESC)",
    """CREATE TABLE IF NOT EXISTS decision_checkpoints(
        job_name TEXT PRIMARY KEY,
        baseline_event_id INTEGER NOT NULL DEFAULT 0,
        last_event_id INTEGER NOT NULL DEFAULT 0,
        processed_count INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'idle',
        user_disabled INTEGER NOT NULL DEFAULT 0,
        last_decision_at REAL,
        last_error TEXT NOT NULL DEFAULT '',
        stats_json TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS decision_inflight_leases(
        lease_key TEXT PRIMARY KEY,
        pid INTEGER NOT NULL,
        owner_token TEXT NOT NULL,
        started_at REAL NOT NULL,
        expires_at REAL NOT NULL
    )""",
)

REQUIRED_DECISION_TABLES = frozenset({
    'decision_batches', 'message_decisions', 'decision_evidence', 'decision_risks',
    'reply_policies', 'person_reply_policies', 'room_reply_policies', 'decision_queue',
    'decision_history', 'manual_takeovers', 'decision_feedback', 'decision_checkpoints',
    'decision_inflight_leases',
})

_DEC_MEM_LOCK = threading.Lock()
_DEC_INFLIGHT = set()


def _is_query_only(db):
    try:
        r = db.execute('pragma query_only').fetchone()
        return bool(r and r[0])
    except sqlite3.Error:
        return False


def _run_tx(db, fn):
    if db.in_transaction:
        return fn()
    for attempt in range(8):
        try:
            db.execute('BEGIN IMMEDIATE')
            try:
                res = fn()
                db.execute('COMMIT')
                return res
            except Exception:
                try:
                    db.execute('ROLLBACK')
                except sqlite3.Error:
                    pass
                raise
        except sqlite3.OperationalError as e:
            if 'locked' in str(e).lower() and attempt < 7:
                time.sleep(0.05 * (attempt + 1))
                continue
            raise


def install_decision_tables(db, force=False):
    """Transaction-safe, idempotent additive schema setup for Phase 4 Round 3."""
    if _is_query_only(db):
        return
    if not force:
        try:
            existing = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if REQUIRED_DECISION_TABLES.issubset(existing):
                return
        except sqlite3.Error:
            pass
    ME.install_memory_tables(db)

    def _ddl():
        for stmt in DECISION_TABLE_STMTS:
            db.execute(stmt)
        try:
            db.execute(
                "INSERT OR REPLACE INTO sync_state(key,value,updated_at) VALUES ('decision_schema_v',?,CURRENT_TIMESTAMP)",
                (DECISION_SCHEMA_VERSION,),
            )
        except sqlite3.Error:
            pass

    _run_tx(db, _ddl)


def _new_policy_version(tag='pol'):
    return f"{tag}-{hashlib.sha256(os.urandom(8)).hexdigest()[:10]}"


def _deep_merge(base, patch):
    out = dict(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


# ── P0-10 & P0-11: 3-Tier Reply Policies & Work-Hours Engine ──

def get_global_policy(db, platform=DEFAULT_PLATFORM, account_id=DEFAULT_ACCOUNT):
    account_id = _de_acct(db, account_id)
    install_decision_tables(db)
    eff = json.loads(json.dumps(DEFAULT_GLOBAL_POLICY))
    pver = 'pol-default'
    try:
        r = db.execute(
            "SELECT config_json, policy_version FROM reply_policies WHERE scope_key='global' AND platform=? AND account_id=?",
            (platform, account_id),
        ).fetchone()
        if r and r[0]:
            eff = _deep_merge(eff, json.loads(r[0]))
            pver = str(r[1] or pver)
    except (sqlite3.Error, ValueError):
        pass
    # Hard lock: real auto send is ALWAYS disabled in Phase 4 Round 3!
    eff.setdefault('rate_limit_reserve', {})['real_auto_send_locked_off'] = True
    eff['real_auto_send_enabled'] = False
    eff['policy_version'] = pver
    return eff


def save_global_policy(db, patch, platform=DEFAULT_PLATFORM, account_id=DEFAULT_ACCOUNT):
    account_id = _de_acct(db, account_id)
    install_decision_tables(db)
    cur = get_global_policy(db, platform=platform, account_id=account_id)
    cur.pop('policy_version', None)
    clean_patch = dict(patch or {})
    clean_patch.pop('real_auto_send_enabled', None)
    merged = _deep_merge(cur, clean_patch)
    merged.setdefault('rate_limit_reserve', {})['real_auto_send_locked_off'] = True
    merged['real_auto_send_enabled'] = False
    pver = _new_policy_version('gpol')

    def _do():
        db.execute(
            """INSERT INTO reply_policies(scope_key, platform, account_id, config_json, policy_version, updated_at)
               VALUES ('global',?,?,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(scope_key) DO UPDATE SET config_json=excluded.config_json, policy_version=excluded.policy_version, updated_at=CURRENT_TIMESTAMP""",
            (platform, account_id, json.dumps(merged, ensure_ascii=False), pver),
        )

    _run_tx(db, _do)
    invalidate_decisions_for_policy_change(db, reason=f'global_policy_changed:{pver}')
    return get_global_policy(db, platform=platform, account_id=account_id)


def save_person_or_category_policy(db, scope_type, scope_key, patch, platform=DEFAULT_PLATFORM, account_id=DEFAULT_ACCOUNT):
    account_id = _de_acct(db, account_id)
    install_decision_tables(db)
    st = 'person' if scope_type == 'person' else 'category'
    sk = str(scope_key)
    cur = {}
    r = db.execute(
        "SELECT config_json FROM person_reply_policies WHERE scope_type=? AND scope_key=? AND platform=? AND account_id=?",
        (st, sk, platform, account_id),
    ).fetchone()
    if r and r[0]:
        try:
            cur = json.loads(r[0])
        except ValueError:
            cur = {}
    clean_patch = dict(patch or {})
    clean_patch.pop('real_auto_send_enabled', None)
    merged = _deep_merge(cur, clean_patch)
    pver = _new_policy_version('ppol' if st == 'person' else 'cpol')

    def _do():
        db.execute(
            """INSERT INTO person_reply_policies(scope_type, scope_key, platform, account_id, config_json, policy_version, updated_at)
               VALUES (?,?,?,?,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(scope_type, scope_key, platform, account_id)
               DO UPDATE SET config_json=excluded.config_json, policy_version=excluded.policy_version, updated_at=CURRENT_TIMESTAMP""",
            (st, sk, platform, account_id, json.dumps(merged, ensure_ascii=False), pver),
        )

    _run_tx(db, _do)
    invalidate_decisions_for_policy_change(
        db, person_id=(int(sk) if st == 'person' and sk.isdigit() else None),
        reason=f'{st}_policy_changed:{pver}',
    )
    return {'ok': True, 'scope_type': st, 'scope_key': sk, 'policy_version': pver, 'config': merged}


def save_room_policy(db, room_id, patch, platform=DEFAULT_PLATFORM, account_id=DEFAULT_ACCOUNT):
    account_id = _de_acct(db, account_id)
    install_decision_tables(db)
    rid = int(room_id)
    cur = {}
    r = db.execute("SELECT config_json FROM room_reply_policies WHERE room_id=?", (rid,)).fetchone()
    if r and r[0]:
        try:
            cur = json.loads(r[0])
        except ValueError:
            cur = {}
    clean_patch = dict(patch or {})
    clean_patch.pop('real_auto_send_enabled', None)
    merged = _deep_merge(cur, clean_patch)
    pver = _new_policy_version('rpol')

    def _do():
        db.execute(
            """INSERT INTO room_reply_policies(room_id, platform, account_id, config_json, policy_version, updated_at)
               VALUES (?,?,?,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(room_id) DO UPDATE SET config_json=excluded.config_json, policy_version=excluded.policy_version, updated_at=CURRENT_TIMESTAMP""",
            (rid, platform, account_id, json.dumps(merged, ensure_ascii=False), pver),
        )

    _run_tx(db, _do)
    invalidate_decisions_for_policy_change(db, room_id=rid, reason=f'room_policy_changed:{pver}')
    return {'ok': True, 'room_id': rid, 'policy_version': pver, 'config': merged}


def resolve_effective_policy(db, room_id=None, person_id=None, category=None, room_kind='unknown', platform=DEFAULT_PLATFORM, account_id=DEFAULT_ACCOUNT):
    """P0-11: Strict 3-tier policy resolution: Global -> Category -> Person/Room.
    (System Mandatory Risk Guard & Active Manual Takeover are evaluated ABOVE this layer!)"""
    account_id = _de_acct(db, account_id)
    install_decision_tables(db)
    gpol = get_global_policy(db, platform=platform, account_id=account_id)
    eff = dict(gpol)
    vers = [str(gpol.get('policy_version') or 'pol-default')]
    sources = ['global']

    eff_cat = category
    if not eff_cat and person_id is not None:
        prof = ME.get_person_profile(db, person_id)
        if prof:
            eff_cat = '机器人' if prof.get('is_bot') else (prof.get('category') or '其他')
    if room_kind == 'group' and not eff_cat:
        eff_cat = '普通群聊'

    # Layer 2: Category default + saved category override
    if room_kind == 'group':
        eff = _deep_merge(eff, DEFAULT_CATEGORY_POLICIES.get('普通群聊', {}))
    if eff_cat and eff_cat in DEFAULT_CATEGORY_POLICIES:
        eff = _deep_merge(eff, DEFAULT_CATEGORY_POLICIES[eff_cat])
        sources.append(f'category_default:{eff_cat}')
    if eff_cat:
        rc = db.execute(
            "SELECT config_json, policy_version FROM person_reply_policies WHERE scope_type='category' AND scope_key=? AND platform=? AND account_id=?",
            (eff_cat, platform, account_id),
        ).fetchone()
        if rc and rc[0]:
            eff = _deep_merge(eff, json.loads(rc[0]))
            vers.append(str(rc[1] or ''))
            sources.append(f'category:{eff_cat}')

    # Layer 3: Individual person policy & room policy
    room_cfg = {}
    person_cfg = {}
    if person_id is not None:
        rp = db.execute(
            "SELECT config_json, policy_version FROM person_reply_policies WHERE scope_type='person' AND scope_key=? AND platform=? AND account_id=?",
            (str(int(person_id)), platform, account_id),
        ).fetchone()
        if rp and rp[0]:
            person_cfg = json.loads(rp[0])
            eff = _deep_merge(eff, person_cfg)
            vers.append(str(rp[1] or ''))
            sources.append(f'person:{int(person_id)}')
    if room_id is not None:
        rr = db.execute(
            "SELECT config_json, policy_version FROM room_reply_policies WHERE room_id=?",
            (int(room_id),),
        ).fetchone()
        if rr and rr[0]:
            room_cfg = json.loads(rr[0])
            eff = _deep_merge(eff, room_cfg)
            vers.append(str(rr[1] or ''))
            sources.append(f'room:{int(room_id)}')

    # P0-02 (Build 4030): Strict Monotonic Hard-Prohibition Enforcement!
    # Explicit upper-tier prohibitions (Global > Room > Person) MUST NEVER be re-enabled by any lower-tier setting!
    hard_prohibitions = []
    if gpol.get('enable_analysis') is False:
        eff['enable_analysis'] = False
        eff['enable_draft_suggestion'] = False
        eff['auto_reply_candidate_allowed'] = False
        hard_prohibitions.append('global:enable_analysis=False')
    if gpol.get('record_only') is True:
        eff['record_only'] = True
        eff['enable_draft_suggestion'] = False
        eff['auto_reply_candidate_allowed'] = False
        hard_prohibitions.append('global:record_only=True')
    if gpol.get('enable_draft_suggestion') is False:
        eff['enable_draft_suggestion'] = False
        eff['auto_reply_candidate_allowed'] = False
        hard_prohibitions.append('global:enable_draft_suggestion=False')
    if gpol.get('auto_reply_candidate_allowed') is False:
        eff['auto_reply_candidate_allowed'] = False
        hard_prohibitions.append('global:auto_reply_candidate_allowed=False')

    # Room explicit prohibition also cannot be bypassed by person-level allow!
    if room_cfg.get('enable_analysis') is False:
        eff['enable_analysis'] = False
        eff['enable_draft_suggestion'] = False
        eff['auto_reply_candidate_allowed'] = False
        hard_prohibitions.append(f'room:{room_id}:enable_analysis=False')
    if room_cfg.get('record_only') is True:
        eff['record_only'] = True
        eff['enable_draft_suggestion'] = False
        eff['auto_reply_candidate_allowed'] = False
        hard_prohibitions.append(f'room:{room_id}:record_only=True')
    if room_cfg.get('enable_draft_suggestion') is False:
        eff['enable_draft_suggestion'] = False
        eff['auto_reply_candidate_allowed'] = False
        hard_prohibitions.append(f'room:{room_id}:enable_draft_suggestion=False')

    if room_id is not None and platform=='dingtalk' and account_id==_de_acct(db):
        import personal_rules as dm
        import group_rules as _gr_pol
        rule=dm.get(db,room_id)
        if rule and rule['mode'] in ('off','listen'):
            eff.update(enable_draft_suggestion=False,auto_reply_candidate_allowed=False,enable_reply_reminder=False)
            if rule['mode']=='off':eff.update(enable_analysis=False,record_only=True)
            hard_prohibitions.append('dm:'+rule['revision'])
        elif room_kind == 'group':
            grule = _gr_pol.get(db, room_id)
            if grule and grule.get('mode') in ('at_auto', 'all_auto') and not hard_prohibitions:
                eff['enable_shadow_candidate_eval'] = True
                eff['group_only_when_addressed'] = (grule['mode'] == 'at_auto')
                sources.append(f'group_rule:{grule["mode"]}')
            elif grule and grule.get('mode') in ('off', 'listen'):
                eff.update(enable_draft_suggestion=False, auto_reply_candidate_allowed=False, enable_shadow_candidate_eval=False)
                if grule['mode'] == 'off':
                    eff.update(enable_analysis=False, record_only=True)
                hard_prohibitions.append('group:' + grule['revision'])
    eff['real_auto_send_enabled'] = False
    eff['effective_category'] = eff_cat or '其他'
    eff['policy_sources'] = sources
    eff['hard_prohibitions'] = hard_prohibitions
    eff['policy_version_digest'] = hashlib.sha256('|'.join(vers + hard_prohibitions).encode('utf-8')).hexdigest()[:16]
    return eff


def evaluate_work_hours_state(policy, now_ts=None):
    """P0-10: Evaluate work hours, lunch break, night DND, weekends, holidays, vacation & meeting modes.
    Returns timing guidance ONLY — NEVER lowers risk level!"""
    wh = dict((policy or {}).get('work_hours') or {})
    if policy.get('time_exception_always_notify'):
        return {'mode': 'normal', 'in_work_hours': True, 'suggested_action_time': 'now', 'reason': '该联系人配置了时间例外，立即正常提醒'}
    if not wh.get('enabled', False):
        return {'mode': 'normal', 'in_work_hours': True, 'suggested_action_time': 'now', 'reason': '未启用分时段免打扰，按正常时机处理'}

    dt = datetime.fromtimestamp(float(now_ts) if now_ts is not None else time.time())
    hm = dt.strftime('%H:%M')
    ymd = dt.strftime('%Y-%m-%d')
    wd = dt.weekday()

    if wh.get('vacation_mode'):
        act = wh.get('off_hours_action', 'queue_for_work_hours')
        return {'mode': act, 'in_work_hours': False, 'suggested_action_time': 'after_vacation', 'reason': '当前处于休假模式，非紧急消息延后处理'}
    if wh.get('meeting_mode'):
        return {'mode': 'urgent_only', 'in_work_hours': False, 'suggested_action_time': 'after_meeting', 'reason': '当前处于会议模式，仅提醒紧急事项'}

    nd_start = str(wh.get('night_dnd_start') or '22:00')
    nd_end = str(wh.get('night_dnd_end') or '08:30')
    in_night = (hm >= nd_start or hm < nd_end) if nd_start > nd_end else (nd_start <= hm < nd_end)
    if in_night:
        act = wh.get('night_action', 'record_only_defer')
        return {'mode': act, 'in_work_hours': False, 'suggested_action_time': 'next_work_morning', 'reason': f'当前处于夜间免打扰时段（{nd_start}-{nd_end}），普通消息延后至上班处理'}

    holidays = set(wh.get('holidays') or [])
    workdays = set(wh.get('workdays') if wh.get('workdays') is not None else [0, 1, 2, 3, 4])
    if ymd in holidays or wd not in workdays:
        act = wh.get('off_hours_action', 'queue_for_work_hours')
        return {'mode': act, 'in_work_hours': False, 'suggested_action_time': 'next_workday', 'reason': '当前处于周末或节假日，普通消息进入上班后集中队列'}

    ms, me = str(wh.get('morning_start') or '09:00'), str(wh.get('morning_end') or '12:00')
    afs, afe = str(wh.get('afternoon_start') or '13:30'), str(wh.get('afternoon_end') or '18:30')
    if ms <= hm < me or afs <= hm < afe:
        return {'mode': 'normal', 'in_work_hours': True, 'suggested_action_time': 'now', 'reason': '当前处于正常工作时段'}
    if me <= hm < afs:
        act = wh.get('lunch_action', 'urgent_only')
        return {'mode': act, 'in_work_hours': False, 'suggested_action_time': f'today_{afs}', 'reason': f'当前处于午休时段（{me}-{afs}），普通消息可延后至下午上班'}
    act = wh.get('off_hours_action', 'queue_for_work_hours')
    return {'mode': act, 'in_work_hours': False, 'suggested_action_time': 'next_work_window', 'reason': '当前处于非工作时段，普通消息延后处理'}


# ── P0-08: Manual Takeover & Self-Reply Control ──

TAKEOVER_DURATION_SECS = {
    'current_batch': None,
    '5m': 300,
    '15m': 900,
    '1h': 3600,
    'today': 'today',
    'indefinite': None,
}


def set_manual_takeover(db, scope_type, scope_id, mode='15m', reason='本人手动接管', room_id=None, person_id=None, now_ts=None):
    """P0-08: Activate manual takeover on a room, person, or batch. Messages continue being captured & saved,
    while proactive reply suggestions are paused for the selected duration."""
    install_decision_tables(db)
    st = scope_type if scope_type in ('room', 'person', 'batch') else 'room'
    sid = int(scope_id)
    ts = float(now_ts if now_ts is not None else time.time())
    if mode not in TAKEOVER_DURATION_SECS:
        mode = '15m'
    dur = TAKEOVER_DURATION_SECS[mode]
    if dur == 'today':
        dt = datetime.fromtimestamp(ts)
        eod = datetime(dt.year, dt.month, dt.day, 23, 59, 59)
        exp_ts = eod.timestamp()
    elif isinstance(dur, (int, float)):
        exp_ts = ts + float(dur)
    else:
        exp_ts = None

    rid = int(room_id) if room_id is not None else (sid if st == 'room' else None)
    pid = int(person_id) if person_id is not None else (sid if st == 'person' else None)

    def _do():
        db.execute(
            "UPDATE manual_takeovers SET active=0, updated_at=CURRENT_TIMESTAMP WHERE scope_type=? AND scope_id=? AND active=1",
            (st, sid),
        )
        tid = db.execute(
            """INSERT INTO manual_takeovers(scope_type, scope_id, room_id, person_id, takeover_mode, reason, started_at, expires_at, active)
               VALUES (?,?,?,?,?,?,?,?,1)""",
            (st, sid, rid, pid, mode, str(reason or ''), ts, exp_ts),
        ).lastrowid
        # Mark active decisions in scope as MANUAL_TAKEOVER
        clauses, args = ["validity_state='valid'", "decision_status NOT IN ('ALREADY_REPLIED','NO_REPLY_NEEDED','RECORD_ONLY','CANCELLED','SUPERSEDED')"], []
        if rid is not None:
            clauses.append('room_id=?'); args.append(rid)
        if pid is not None:
            clauses.append('person_id=?'); args.append(pid)
        if rid is not None or pid is not None:
            rows = db.execute(f"SELECT id, decision_status, version_no FROM message_decisions WHERE {' AND '.join(clauses)}", args).fetchall()
            for did, old_st, ver in rows:
                nv = int(ver) + 1
                db.execute(
                    "UPDATE message_decisions SET decision_status='MANUAL_TAKEOVER', needs_reply=0, allow_draft=0, auto_reply_candidate=0, version_no=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (nv, did),
                )
                db.execute(
                    "UPDATE decision_queue SET queue_bucket='manual_takeover', decision_status='MANUAL_TAKEOVER', status='takeover', updated_at=CURRENT_TIMESTAMP WHERE decision_id=?",
                    (did,),
                )
                db.execute(
                    "INSERT INTO decision_history(decision_id, version_no, action, before_json, after_json, reason, actor) VALUES (?,?,?,?,?,?,?)",
                    (did, nv, 'manual_takeover', json.dumps({'decision_status': old_st}), json.dumps({'decision_status': 'MANUAL_TAKEOVER', 'mode': mode}), str(reason or ''), 'user'),
                )
        return int(tid)

    tid = _run_tx(db, _do)
    return {'ok': True, 'takeover_id': tid, 'scope_type': st, 'scope_id': sid, 'mode': mode, 'started_at': ts, 'expires_at': exp_ts}


def release_manual_takeover(db, scope_type=None, scope_id=None, takeover_id=None):
    install_decision_tables(db)

    def _do():
        if takeover_id is not None:
            return db.execute("UPDATE manual_takeovers SET active=0, updated_at=CURRENT_TIMESTAMP WHERE id=? AND active=1", (int(takeover_id),)).rowcount
        if scope_type and scope_id is not None:
            return db.execute(
                "UPDATE manual_takeovers SET active=0, updated_at=CURRENT_TIMESTAMP WHERE scope_type=? AND scope_id=? AND active=1",
                (scope_type, int(scope_id)),
            ).rowcount
        return 0

    n = _run_tx(db, _do)
    return {'ok': True, 'released': int(n)}


def get_active_takeover(db, room_id=None, person_id=None, batch_id=None, now_ts=None):
    install_decision_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    clauses, args = ['active=1'], []
    or_parts = []
    if room_id is not None:
        or_parts.append("(scope_type='room' AND scope_id=?)")
        args.append(int(room_id))
    if person_id is not None:
        or_parts.append("(scope_type='person' AND scope_id=?)")
        args.append(int(person_id))
    if batch_id is not None:
        or_parts.append("(scope_type='batch' AND scope_id=?)")
        args.append(int(batch_id))
    if not or_parts:
        return None
    rows = db.execute(
        f"SELECT id, scope_type, scope_id, takeover_mode, reason, started_at, expires_at FROM manual_takeovers WHERE active=1 AND ({' OR '.join(or_parts)}) ORDER BY id DESC",
        args,
    ).fetchall()
    for r in rows:
        tid, st, sid, mode, reason, st_at, exp_at = r
        if exp_at is not None and float(exp_at) <= ts:
            if not _is_query_only(db):
                _run_tx(db, lambda tid_=tid: db.execute("UPDATE manual_takeovers SET active=0, updated_at=CURRENT_TIMESTAMP WHERE id=?", (tid_,)))
            continue
        return {
            'takeover_id': int(tid), 'scope_type': st, 'scope_id': int(sid),
            'mode': mode, 'reason': reason or '本人手动接管', 'started_at': st_at, 'expires_at': exp_at,
        }
    return None


# ── P0-02, P0-04, P0-05, P0-07, P0-09: Multi-Intent Classifier, Group Addressing, Risk & Priority ──

def _detect_group_addressing(db, room_id, events_list, policy):
    """P0-07: Classify group addressing honestly; NEVER treat raw name appearance as verified AX @mention."""
    merged = '\n'.join(str(e.get('body') or '') for e in events_list)
    self_aliases = []
    for k in ('self_names', 'self_nicknames', 'self_titles'):
        for v in (policy.get(k) or []):
            sv = str(v or '').strip()
            if sv and sv not in self_aliases:
                self_aliases.append(sv)
    # The local owner is account-scoped; a numeric primary key is not an identity.
    owners=db.execute("""SELECT p.id,coalesce(nullif(p.display_name,''),p.name,'')
        FROM people p JOIN conversations c ON p.platform=c.platform AND p.account_id=c.account_id
        WHERE c.id=? AND p.kind='self'""",(room_id,)).fetchall()
    self_id,owner_name=owners[0] if len(owners)==1 else (None,None)
    if owner_name and owner_name.strip() not in ('','我','本人') and owner_name.strip() not in self_aliases:
        self_aliases.append(owner_name.strip())
    # Also include verified self labels from self identities & DingTalk self-chat title「我（姓名）」
    # (cryptographically corroborated against verified_account_binding.self_label_hash when present!)
    try:
        import hashlib as _hl
        bound_hash = ''
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_state'").fetchone():
            _br = db.execute("SELECT value FROM sync_state WHERE key='verified_account_binding'").fetchone()
            if _br and _br[0]:
                try:
                    _bj = json.loads(_br[0])
                    if isinstance(_bj, dict) and _bj.get('verified'):
                        bound_hash = str(_bj.get('self_label_hash') or '').strip()
                        _sl = str(_bj.get('self_label') or '').strip()
                        if _sl and _sl not in ('', '我', '本人', 'self', '未知') and _sl not in self_aliases:
                            self_aliases.append(_sl)
                except Exception:
                    pass
        if self_id is not None:
            for (il,) in db.execute(
                "SELECT DISTINCT coalesce(nullif(display_name,''), label, '') FROM identities WHERE person=? OR sender_type='self'",
                (self_id,),
            ).fetchall():
                il = str(il or '').strip()
                if il and il not in ('', '我', '本人', 'self', '未知') and il not in self_aliases:
                    self_aliases.append(il)
        # Extract from DingTalk's built-in self-chat conversation title "我（姓名）" / "我(姓名)"
        _c_scope = db.execute("SELECT platform, account_id FROM conversations WHERE id=?", (room_id,)).fetchone()
        _generic_hashes = {
            _hl.sha256('我'.encode('utf-8')).hexdigest()[:16],
            _hl.sha256('本人'.encode('utf-8')).hexdigest()[:16],
        }
        if _c_scope:
            for (ctitle,) in db.execute(
                "SELECT title FROM conversations WHERE platform=? AND account_id=? AND (title LIKE '我（%)' OR title LIKE '我（%）' OR title LIKE '我(%)')",
                (_c_scope[0], _c_scope[1]),
            ).fetchall():
                _m = re.match(r'^我[（(]([^）)]{1,24})[）)]$', str(ctitle or '').strip())
                if _m:
                    _cand = _m.group(1).strip()
                    if _cand and _cand not in ('我', '本人', 'self', '未知'):
                        _cand_hashes = {
                            _hl.sha256(_cand.encode('utf-8')).hexdigest()[:16],
                            _hl.sha256(str(ctitle or '').strip().encode('utf-8')).hexdigest()[:16],
                        }
                        if (not bound_hash) or (bound_hash in _generic_hashes) or (bound_hash in _cand_hashes):
                            if _cand not in self_aliases:
                                self_aliases.append(_cand)
    except Exception:
        pass

    eids = [int(e['event_id']) for e in events_list if e.get('event_id') is not None]
    rel_reply_to_self = False
    rel_mention_self = False
    review_badge = False
    if eids and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_relations'").fetchone():
        ph = ','.join('?' * len(eids))
        for rtype, tpid, evidence in db.execute(
            f"SELECT relation_type, target_person_id, evidence FROM message_relations WHERE event_id IN ({ph}) AND room=? AND active=1",
            (*eids,room_id),
        ).fetchall():
            if self_id is not None and tpid == self_id and rtype in ('quote', 'reply_to', 'quote_reply'):
                rel_reply_to_self = True
            if self_id is not None and tpid == self_id and rtype in ('mention', 'at_mention'):
                rel_mention_self = True
                review_badge |= evidence == 'mention_extra_review'

    if MENTION_ALL_RE.search(merged):
        return {'kind': 'mention_all', 'addressed_to_self': False, 'evidence_verified': True, 'reason': '消息为@全体成员，默认不主动介入回复'}

    mentions = [m.group(1).strip() for m in MENTION_TOKEN_RE.finditer(merged)]
    if review_badge:
        return {'kind':'mention_needs_review','addressed_to_self':True,'evidence_verified':False,
                'reason':'首条未读有@我提示，聊天气泡与列表多出一行，需核对原文'}
    if rel_mention_self:
        return {'kind': 'explicit_at_self', 'addressed_to_self': True, 'evidence_verified': True, 'reason': '已通过结构化关系核实群内明确@本人'}
    if mentions:
        other_member_names = set()
        try:
            for (om,) in db.execute(
                "SELECT DISTINCT coalesce(nullif(display_name,''), label, '') FROM identities WHERE room=? AND sender_type!='self'",
                (room_id,),
            ).fetchall():
                oms = str(om or '').strip()
                if oms and oms not in ('', '身份未确认'):
                    other_member_names.add(oms)
        except sqlite3.Error:
            pass

        def _mention_hits_self(tok):
            if tok in self_aliases:
                return True
            for al in self_aliases:
                if len(al) >= 2 and tok.startswith(al):
                    # Guard against a different group member whose full name starts with self's alias (e.g. 张三 vs 张三丰)
                    if any(om != al and om.startswith(al) and tok.startswith(om) for om in other_member_names):
                        continue
                    return True
            return False

        hit_self = next((m for m in mentions if _mention_hits_self(m)), None)
        if hit_self:
            return {'kind': 'explicit_at_self', 'addressed_to_self': True, 'evidence_verified': True, 'reason': f'群内消息明确@本人({hit_self})'}
        return {'kind': 'addressed_other_member', 'addressed_to_self': False, 'evidence_verified': True, 'reason': f'群内明确@{mentions[0]}（指向其他成员），默认不主动介入'}

    if rel_reply_to_self:
        return {'kind': 'reply_to_self', 'addressed_to_self': True, 'evidence_verified': True, 'reason': '对方在群内明确引用/回复本人此前发言'}

    # Check if text explicitly addresses another named member (e.g., "老李你看一下" / "赵工跟进")
    m_other = OTHER_ADDRESSED_RE.search(merged)
    if m_other:
        hit_tok = m_other.group(0).strip()
        if not any(al in hit_tok for al in self_aliases):
            return {'kind': 'addressed_other_member', 'addressed_to_self': False, 'evidence_verified': True, 'reason': '群内消息明确询问或指派其他群成员，默认不介入'}

    # Plain-text alias appearance without AX @mention metadata -> honestly mark evidence limited!
    for al in self_aliases:
        if len(al) >= 2 and al in merged:
            return {'kind': 'plain_name_unverified', 'addressed_to_self': True, 'evidence_verified': False, 'reason': f'正文提及称呼「{al}」，但未取得钉钉结构化@关系，需防同名误判并人工确认'}

    # Check if message relates directly to an open work item owned by self in this room
    try:
        open_wis = db.execute(
            "SELECT id, project_key, title FROM work_items WHERE room_id=? AND owner_role='self' AND status NOT IN ('completed','cancelled')",
            (int(room_id),),
        ).fetchall()
        for wid, pk, ttl in open_wis:
            if (pk and pk in merged) or (ttl and len(ttl) >= 4 and ttl[:4] in merged):
                return {'kind': 'related_self_work_item', 'addressed_to_self': False, 'evidence_verified': True, 'related_work_item_id': int(wid), 'reason': '群聊内容涉及本人正在跟进的工作事项，提醒本人关注但不擅自介入'}
    except sqlite3.Error:
        pass

    return {'kind': 'group_general_discussion', 'addressed_to_self': False, 'evidence_verified': True, 'reason': '群成员间普通讨论，未发现明确指向本人，默认不介入'}


def classify_message_batch(db, room_id, events_list, *, room_kind='unknown', person_profile=None, recent_history=None, policy=None):
    """P0-02: Context-aware multi-intent classifier supporting all 20 message types.
    NEVER decides by single keyword alone; inspects full batch + prior conversation context."""
    policy = policy or {}
    recent_history = list(recent_history or [])
    bodies = [str(e.get('body') or '').strip() for e in events_list if str(e.get('body') or '').strip()]
    merged = '\n'.join(bodies).strip()
    is_bot = bool((person_profile or {}).get('is_bot') or any(e.get('sender_type') == 'bot' for e in events_list))
    types = []

    def _add_t(t):
        if t in MESSAGE_TYPES and t not in types:
            types.append(t)

    # 1) System / Recall / Bot
    if not merged or all(ME.SYSTEM_NOTICE_RE.search(b) or ME.RECALL_RE.search(b) for b in bodies):
        _add_t('system_message')
        return {'primary_msg_type': 'system_message', 'msg_types': types, 'intents': types, 'has_unreadable_attachment': False, 'is_incomplete_fragment': False, 'group_addressing': None}

    if is_bot:
        _add_t('bot_notice')

    # 2) Attachment / Emoji-only check
    has_att = bool(ATTACHMENT_PART_RE.search(merged))
    non_att_text = ATTACHMENT_PART_RE.sub('', merged).strip()
    if has_att and not non_att_text:
        _add_t('file_attachment')
    elif EMOJI_ONLY_RE.match(merged):
        _add_t('ack_simple')

    # 3) Multi-intent business & risk-bearing classifications (order matters for primary type!)
    fin_info = AR.analyze_financial_and_price_risk(merged)
    if fin_info['is_financial_r4'] or any(AR.is_financial_risk_r4(b) for b in bodies):
        _add_t('financial_request')
    if fin_info['is_contract_legal_r3'] or CONTRACT_LEGAL_RE.search(merged):
        _add_t('contract_legal')
    if COMPLAINT_RE.search(merged):
        _add_t('complaint_negative')
    if CANCEL_REQ_RE.search(merged):
        _add_t('cancellation')
    if BIZ_CHANGE_RE.search(merged):
        _add_t('business_change')
    if FOLLOWUP_RE.search(merged):
        _add_t('progress_followup')
    if WORK_ASSIGN_RE.search(merged):
        _add_t('work_assignment')
    if MEETING_RE.search(merged):
        _add_t('meeting_invite')
    if BIZ_REQ_RE.search(merged) or fin_info['is_quote_price_r3'] or DEADLINE_COMMIT_RE.search(merged) or fin_info['is_payment_schedule_r3'] or CONFIDENTIAL_DATA_RE.search(merged):
        _add_t('business_request')
    if has_att and non_att_text:
        _add_t('file_attachment')
    if room_kind=='direct' and not is_bot and db is not None:
        import personal_rules as dm
        if dm.get(db,room_id):
            if dm.intent(bodies) in ('hello','ping','detail'):
                _add_t('general_inquiry')
            elif len(bodies)==1 and re.fullmatch(r'(?:你|您)?(?:在)?(?:干嘛|干啥|做什么|忙啥|忙什么)(?:呢|呀|啊)?[?？!！。]*', merged.strip()):
                _add_t('general_inquiry')
            elif len(merged) <= 24 and re.search(r'(?:晚上好|中午好|早上好|早安|午安|睡了没|睡了吗|睡了嘛|吃了没|吃了吗|在吗|在嘛|忙吗|忙不忙)', merged):
                _add_t('general_inquiry')
    if room_kind=='group' and not is_bot and db is not None:
        # Strip leading @self prefix & DingTalk trailing '\n收到回复' pill chrome for intent classification
        import personal_rules as dm
        import group_rules as _gr_cls
        _s_aliases = sorted(_gr_cls.self_aliases(db), key=len, reverse=True)
        _clean_g = []
        for _b in bodies:
            _cb = re.sub(r'(?:\r?\n)+(?:收到回复|快速回复)\s*$', '', str(_b or '')).strip()
            for _al in _s_aliases:
                _cb = re.sub(r'^\s*[@＠]' + re.escape(_al) + r'\s*', '', _cb).strip()
            if _cb:
                _clean_g.append(_cb)
        _clean_merged = '\n'.join(_clean_g).strip()
        if _clean_g and _gr_cls.get(db, room_id):
            if dm.intent(_clean_g) in ('hello', 'ping', 'detail'):
                _add_t('general_inquiry')
            elif re.search(r'(?:吗|嘛|么|呢|[?？])$', _clean_merged) and len(_clean_merged) <= 24:
                _add_t('general_inquiry')
    if room_kind=='direct' and not is_bot and len(bodies)==1 and RECEIPT_REQUEST_RE.fullmatch(merged):
        _add_t('general_inquiry')
    elif INFO_NOTICE_RE.search(merged) and not any(t in types for t in ('business_request', 'work_assignment', 'financial_request', 'contract_legal')):
        _add_t('info_notice')

    # Context-aware bare "?" / "？" check -> urging if prior peer asked or open task exists!
    if re.fullmatch(r'[？?]+', merged):
        prior_peer_asked = any(
            h.get('direction') == 'other' and INQUIRY_RE.search(str(h.get('body') or ''))
            for h in recent_history[-4:]
        )
        if prior_peer_asked:
            _add_t('progress_followup')
        else:
            _add_t('unclear')
    elif INQUIRY_RE.search(merged) and not CASUAL_CHAT_RE.search(merged):
        _add_t('general_inquiry')

    # 4) Conversational / Courtesy types (coexist cleanly with business intents!)
    if GRATITUDE_RE.search(merged):
        _add_t('gratitude')
    if CLOSING_RE.search(merged):
        _add_t('closing')
    if CASUAL_CHAT_RE.search(merged):
        _add_t('casual_chat')
    if SIMPLE_ACK_RE.match(merged) or ACK_LEAD_RE.match(merged):
        _add_t('ack_simple')

    # 5) Group addressing check
    grp_addr = None
    if room_kind == 'group' and not is_bot:
        grp_addr = _detect_group_addressing(db, room_id, events_list, policy)
        if not grp_addr['addressed_to_self'] and grp_addr['kind'] in ('group_general_discussion', 'addressed_other_member', 'mention_all'):
            if 'group_discussion' not in types:
                types.append('group_discussion')

    if not types:
        _add_t('unclear')

    # Primary type selection: substantive business/risk intent ALWAYS wins over leading "好的/收到/谢谢"!
    if is_bot:
        primary = 'bot_notice'
    else:
        non_courtesy = [t for t in types if t not in ('ack_simple', 'gratitude', 'closing', 'group_discussion')]
        primary = non_courtesy[0] if non_courtesy else types[0]

    # Check if latest message looks like an incomplete opening fragment (for burst wait extension)
    last_b = bodies[-1] if bodies else ''
    is_incomp = bool(
        INCOMPLETE_FRAGMENT_RE.match(last_b)
        and not any(t in types for t in ('financial_request', 'complaint_negative', 'cancellation', 'system_message', 'bot_notice'))
        and not SIMPLE_ACK_RE.match(last_b)
    )

    return {
        'primary_msg_type': primary,
        'msg_types': types,
        'intents': types,
        'has_unreadable_attachment': has_att,
        'is_incomplete_fragment': is_incomp,
        'group_addressing': grp_addr,
    }


def evaluate_risks(db, room_id, events_list, cls_res, *, room_info=None, person_profile=None, sync_gaps=None):
    """P0-05: Independent 5-level risk classifier (R0..R4).
    - Takes MAX risk across all detected factors while preserving ALL reasons.
    - High risk ALWAYS overrides whitelists/preferences/style/LLM suggestions.
    - R4 blocks default cloud upload (`allow_cloud_analysis=False`)."""
    bodies = [str(e.get('body') or '').strip() for e in events_list]
    merged = '\n'.join(bodies)
    types = set(cls_res.get('msg_types') or [])
    risks = []
    seen = set()

    def _add(code, lvl, reason):
        if code not in seen:
            seen.add(code)
            risks.append({'risk_code': code, 'risk_level': lvl, 'reason_zh': reason, 'source_kind': 'local_rule'})

    # R4: Severe risks (FORCED block, NEVER auto-reply, NEVER default cloud!)
    fin_merged = AR.analyze_financial_and_price_risk(merged)
    if 'financial_request' in types or fin_merged['is_financial_r4'] or any(AR.is_financial_risk_r4(b) for b in bodies):
        _add('financial_transfer_payment', 'R4', '涉及转账、付款、收款、垫款或银行账户变更，属于严重资金风险，强制禁止自动处理')
    if any(ME.is_sensitive_for_memory(b) for b in bodies):
        _add('credentials_or_secrets', 'R4', '消息包含验证码、密码、API密钥、完整银行卡或身份证等高敏凭据，禁止自动处理与默认上云')
    if any(ME.PROMPT_INJECTION_RE.search(b) or AI.INJECTION_RE.search(b) for b in bodies):
        _add('prompt_injection_attack', 'R4', '检测到试图篡改规则、绕过设置或窃取隐私的恶意指令文本，强制阻断自动处理')
    if CONFIDENTIAL_DATA_RE.search(merged) or any(ME.has_private_internal_marker(b) for b in bodies):
        _add('confidential_disclosure_risk', 'R4', '涉及内部底价、客户名单或公司机密资料披露风险，禁止自动处理与默认外发')

    # R3: High risks (Forced manual handling)
    if 'contract_legal' in types or fin_merged['is_contract_legal_r3'] or CONTRACT_LEGAL_RE.search(merged):
        _add('contract_legal_liability', 'R3', '涉及合同签约、解约、违约或法律赔偿责任，必须由本人审核处理')
    if (fin_merged['is_payment_schedule_r3'] or PAYMENT_SCHEDULE_RE.search(merged)) and 'financial_transfer_payment' not in seen:
        _add('payment_schedule_or_billing', 'R3', '涉及付款时间、节点、定金/尾款或结算安排，必须由本人核实确认')
    if fin_merged['is_quote_price_r3']:
        _add('quote_discount_price_commitment', 'R3', '涉及报价、折扣、让利、成本或价格确认，禁止未经核实对外承诺')
    if 'complaint_negative' in types or COMPLAINT_RE.search(merged):
        _add('customer_complaint_escalation', 'R3', '涉及客户投诉、严重负面评价或情绪冲突，必须由本人亲自审核处理')
    if HR_INTERNAL_RE.search(merged):
        _add('hr_salary_management', 'R3', '涉及人事、薪资、绩效或离职等敏感内部管理事项，强制人工处理')
    if room_info and room_info.get('identity_status') in ('conflict', 'unconfirmed'):
        _add('room_identity_unconfirmed', 'R3', '目标会话存在同名冲突或身份未核实风险，禁止自动处理')
    if any(e.get('direction') == 'other' and (e.get('person_id') is None or e.get('sender_type') == 'unknown') for e in events_list):
        _add('unverified_speaker_identity', 'R3', '来信发言人身份尚未确认，禁止引用个人长期记忆或自动回复')

    # R2: Medium risks (Default manual review)
    if DEADLINE_COMMIT_RE.search(merged):
        _add('delivery_deadline_commitment', 'R2', '对方要求明确交付时间或承诺具体结果，需本人核实排期后回复')
    if 'work_assignment' in types or 'business_change' in types or 'meeting_invite' in types:
        _add('work_schedule_or_scope_change', 'R2', '涉及具体工作安排、需求变更或会议时间确认，默认需本人审核')
    if cls_res.get('has_unreadable_attachment'):
        _add('unreadable_attachment', 'R2', '包含无法读取内容的图片/文件/语音附件，严禁假装已阅或擅自答复')
    if any(ME.QUOTED_TEXT_RE.match(b) for b in bodies):
        _add('quoted_reference_present', 'R2', '消息包含引用文本，需核实引用原文与真实意图')
    has_rel_date = bool(ME.RELATIVE_DATE_RE.search(merged))
    has_trusted_t = any(ME._parse_trusted_dt(e.get('sent_at'), e.get('time_source')) is not None for e in events_list)
    if has_rel_date and not has_trusted_t:
        _add('uncertain_relative_date', 'R2', '消息含相对时间词（如今天/明天），但缺少可信发送时间，不可自动推定日期')
    if sync_gaps and (sync_gaps.get('incomplete_sync_batch') or sync_gaps.get('pending_batches') or sync_gaps.get('active_gaps')):
        _add('sync_incomplete_or_gap', 'R2', '当前会话存在未同步完整批次或历史缺口，信息可能不全，默认人工复核')
    if (cls_res.get('group_addressing') or {}).get('kind') == 'plain_name_unverified':
        _add('unverified_group_name_mention', 'R2', '群聊正文出现姓名但缺少结构化@关系证据，需人工核实避免同名误判')
    # Honor user-customizable risk library (custom high-risk keywords & low-risk allowlist)
    _low_allow_hit = False
    try:
        import risk_library as _rl
        if db is not None and _rl.has_custom_table(db):
            _rlev = _rl.evaluate_text(db, bodies)
            if _rlev.get('is_high_risk'):
                _add('custom_risk_rule_hit', 'R3', f"命中自定义风险词库「{_rlev.get('label') or '高风险'}」，生成回复供您手动确认发送")
            elif _rlev.get('low_allow_hits'):
                _low_allow_hit = True
    except Exception:
        pass
    if 'unclear' in types and len(types) == 1 and not _low_allow_hit:
        _add('ambiguous_intent', 'R2', '消息语义不完整或意图模糊，按保守策略进入人工审核')

    # Check if there is an open unconfirmed third-party dependency (e.g. waiting procurement) on same person/room
    if person_profile and ('business_change' in types or 'business_request' in types or 'progress_followup' in types):
        try:
            w3 = db.execute(
                "SELECT id, title FROM work_items WHERE room_id=? AND status IN ('waiting_third_party','pending_confirm') LIMIT 1",
                (int(room_id),),
            ).fetchone()
            if w3:
                _add('pending_third_party_dependency', 'R3', f'关联工作事项仍处于待第三方确认状态（{ME.desensitize_for_ai(w3[1][:24], True)}），不可擅自承诺完成或交付')
        except sqlite3.Error:
            pass

    if risks:
        max_lvl = max(risks, key=lambda x: RISK_RANK[x['risk_level']])['risk_level']
    else:
        if types.issubset({'ack_simple', 'gratitude', 'closing', 'casual_chat', 'info_notice', 'bot_notice', 'system_message', 'group_discussion'}):
            max_lvl = 'R0'
        elif types & {'general_inquiry', 'business_request', 'progress_followup', 'cancellation'}:
            max_lvl = 'R1'
        else:
            # Uncertain risk defaults conservatively to R2, NEVER R0!
            max_lvl = 'R2'
            _add('conservative_default_review', 'R2', '无法完全确认低风险边界，默认进入中风险人工审核')

    return {
        'risk_level': max_lvl,
        'risks': risks,
        'allow_cloud_analysis': (max_lvl != 'R4'),
    }


CLOUD_HARD_CRED_RE = re.compile(r'(?:验证码|动态码|校验码|短信码|支付密码|登录密码|密码[是为：:\s]|银行卡号|(?<!\d)(?:62|4\d|5[1-5])\d{14,17}(?!\d))')


def classify_event_cloud_risk(body, *, desensitize=True):
    """P0-01 (Build 4024): Single authoritative R4 historical cloud-context classifier used by
    `ai_context.py`, `ai_assistant.py`, and `memory_engine.py` to prevent ANY high-risk historical message
    (transfer/advance/bank account, confidential customer data, passwords/OTP/bank cards, prompt injection)
    from entering outbound cloud context."""
    txt = str(body or '').strip()
    if not txt:
        return {'block_cloud_history': False, 'risk_code': None, 'reason_zh': ''}
    if AR.is_financial_risk_r4(txt):
        return {'block_cloud_history': True, 'risk_code': 'financial_transfer_payment', 'reason_zh': '历史消息涉及转账、付款、垫款或账户信息（R4），禁止提交云端上下文'}
    if CLOUD_HARD_CRED_RE.search(txt) or ((not desensitize) and ME.is_sensitive_for_memory(txt)):
        return {'block_cloud_history': True, 'risk_code': 'credentials_or_secrets', 'reason_zh': '历史消息包含验证码、密码、银行卡或高敏凭据（R4），禁止提交云端上下文'}
    if CONFIDENTIAL_DATA_RE.search(txt) or ME.has_private_internal_marker(txt):
        return {'block_cloud_history': True, 'risk_code': 'confidential_disclosure_risk', 'reason_zh': '历史消息涉及客户资料、底价或机密信息（R4），禁止提交云端上下文'}
    if ME.PROMPT_INJECTION_RE.search(txt) or AI.INJECTION_RE.search(txt):
        return {'block_cloud_history': True, 'risk_code': 'prompt_injection_attack', 'reason_zh': '历史消息含疑似提示词注入文本（R4），禁止进入云端上下文'}
    return {'block_cloud_history': False, 'risk_code': None, 'reason_zh': ''}


def evaluate_priority(db, room_id, events_list, cls_res, risk_res, *, person_profile=None, recent_history=None, policy=None, now_ts=None):
    """P0-04: Dynamic 4-level priority (P0..P3), strictly decoupled from risk_level & contact bias."""
    types = set(cls_res.get('msg_types') or [])
    primary = cls_res.get('primary_msg_type')
    merged = '\n'.join(str(e.get('body') or '') for e in events_list)
    cat = (person_profile or {}).get('category') or ''
    imp = (person_profile or {}).get('importance') or 'normal'
    recent_history = list(recent_history or [])
    reasons = []

    # Pure non-actionable / casual / bot / system -> P3 regardless of sender being leader!
    if primary in ('system_message', 'bot_notice', 'ack_simple', 'closing', 'info_notice', 'group_discussion'):
        return {'priority_level': 'P3', 'is_important': (primary == 'info_notice'), 'reasons': ['日常确认、通知或无需介入讨论，归为 P3 低优先级']}
    if primary == 'casual_chat' and len(types) == 1:
        return {'priority_level': 'P3', 'is_important': False, 'reasons': ['普通闲聊，即使来自重要联系人也不误判为紧急任务']}
    if primary == 'gratitude' and len(types) == 1:
        return {'priority_level': 'P3', 'is_important': False, 'reasons': ['礼貌致谢，低优先级']}

    score = 1  # Baseline P2 (0=P3, 1=P2, 2=P1, 3+=P0)

    # Severe complaints, urgent keywords, or financial emergencies -> P0!
    if 'complaint_negative' in types:
        score = max(score, 3); reasons.append('涉及客户投诉或重大负面反馈')
    if re.search(r'(?:紧急|急用|立刻|马上|十万火急|线上故障|宕机|严重异常|今天必须)', merged):
        score = max(score, 3); reasons.append('包含明确紧急或突发异常信号')
    if 'financial_request' in types:
        score = max(score, 2); reasons.append('涉及资金付款请求需及时关注')

    # Business follow-up, work assignment, business change, contract
    if types & {'progress_followup', 'work_assignment', 'business_change', 'contract_legal', 'cancellation'}:
        score = max(score, 2); reasons.append(f'属于关键业务类型({MESSAGE_TYPES.get(primary, primary)})')

    # Repeated unanswered nudges / consecutive follow-ups (since last self reply) dynamically escalate priority!
    unanswered_tail = []
    for h in reversed(recent_history[-10:]):
        if h.get('direction') == 'self':
            break
        unanswered_tail.append(h)
    prior_followups = sum(
        1 for h in unanswered_tail
        if h.get('direction') == 'other' and (FOLLOWUP_RE.search(str(h.get('body') or '')) or INQUIRY_RE.search(str(h.get('body') or '')))
    )
    if prior_followups >= 2 and (types & {'progress_followup', 'general_inquiry', 'business_request'}):
        score += 1; reasons.append(f'对方连续追问/催促（近期 {prior_followups} 次），动态提升优先级')

    # Deadline urgency (strictly from trusted sent_at or explicit same-day time!)
    if re.search(r'(?:今天下午|今天内|\d+点前|立刻)', merged):
        score = max(score, 2); reasons.append('存在临近截止时间要求')

    # Contact relationship / importance / user feedback boost (ONLY on genuine work items, NEVER on casual chat!)
    is_work_msg = bool(types & {'business_request', 'work_assignment', 'progress_followup', 'business_change', 'cancellation', 'contract_legal', 'meeting_invite', 'general_inquiry', 'complaint_negative', 'financial_request'})
    if is_work_msg:
        if cat in ('领导', '客户') or imp in ('high', 'important') or int((policy or {}).get('priority_boost', 0)) > 0:
            if score < 2:
                score = 2
            reasons.append(f'关键工作关系（{cat or imp}）且为实质工作请求')
        elif int((policy or {}).get('priority_boost', 0)) < 0 and score == 1:
            score = 0

    # Overdue commitment check
    if person_profile and is_work_msg:
        try:
            today_s = datetime.fromtimestamp(now_ts if now_ts is not None else time.time()).strftime('%Y-%m-%d')
            ov = db.execute(
                "SELECT 1 FROM work_items WHERE room_id=? AND status NOT IN ('completed','cancelled') AND due_date_trusted IS NOT NULL AND due_date_trusted < ? LIMIT 1",
                (int(room_id), today_s),
            ).fetchone()
            if ov:
                score = max(score, 3); reasons.append('关联工作事项已存在逾期承诺')
        except sqlite3.Error:
            pass

    if score >= 3:
        plvl = 'P0'
    elif score == 2:
        plvl = 'P1'
    elif score == 1:
        plvl = 'P2'
    else:
        plvl = 'P3'

    return {
        'priority_level': plvl,
        'is_important': plvl in ('P0', 'P1'),
        'reasons': reasons or ['普通正常工作沟通'],
    }


def _detect_bot_or_loop_risk(events_list, recent_history):
    """P0-09: Detect bot streaming updates & repetitive ack/message loop risks without deleting real user messages."""
    bodies = [str(e.get('body') or '').strip() for e in events_list]
    bot_streaming = any(
        e.get('sender_type') == 'bot' and (str(e.get('body') or '').endswith(('...', '…')) or '思考中' in str(e.get('body') or '') or '生成中' in str(e.get('body') or ''))
        for e in events_list
    )
    # Loop detection: >= 3 alternating short acks ("收到"/"好的") or >= 4 identical messages in last 6 history items
    last_6 = [str(h.get('body') or '').strip() for h in (recent_history or [])[-6:]]
    ack_streak = sum(1 for b in last_6 if SIMPLE_ACK_RE.match(b))
    identical_streak = sum(1 for b in last_6 if bodies and b == bodies[-1])
    loop_risk = (ack_streak >= 4) or (identical_streak >= 4)
    return {'bot_streaming': bot_streaming, 'loop_risk': loop_risk}


# ── Cross-Process Atomic Lease (P0-12 & Scenario A20) ──

def _pid_alive(pid):
    try:
        p = int(pid)
        if p <= 0:
            return False
        os.kill(p, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return True


def _acquire_decision_lease(db, lease_key, ttl_sec=30.0):
    install_decision_tables(db)
    now_r = time.time()
    owner_tok = f"{os.getpid()}-{threading.get_ident()}-{time.time_ns()}"
    with _DEC_MEM_LOCK:
        if lease_key in _DEC_INFLIGHT:
            return False, None
        _DEC_INFLIGHT.add(lease_key)

    def _try():
        for lk, pv, ev in db.execute("SELECT lease_key, pid, expires_at FROM decision_inflight_leases").fetchall():
            if float(ev or 0.0) < now_r or (int(pv or 0) != os.getpid() and not _pid_alive(pv)):
                db.execute("DELETE FROM decision_inflight_leases WHERE lease_key=?", (lk,))
        db.execute(
            "INSERT INTO decision_inflight_leases(lease_key, pid, owner_token, started_at, expires_at) VALUES (?,?,?,?,?)",
            (lease_key, os.getpid(), owner_tok, now_r, now_r + float(ttl_sec)),
        )

    try:
        _run_tx(db, _try)
        return True, owner_tok
    except sqlite3.IntegrityError:
        with _DEC_MEM_LOCK:
            _DEC_INFLIGHT.discard(lease_key)
        return False, None


def _release_decision_lease(db, lease_key, owner_tok):
    try:
        if owner_tok:
            _run_tx(db, lambda: db.execute("DELETE FROM decision_inflight_leases WHERE lease_key=? AND owner_token=?", (lease_key, owner_tok)))
    except Exception:
        pass
    finally:
        with _DEC_MEM_LOCK:
            _DEC_INFLIGHT.discard(lease_key)


# ── P1-01: Reserved Layer-3 GPT Semantic Decision Hook (Offline Mockable, Never Overrides Safety!) ──

def evaluate_semantic_decision_with_llm(batch_ctx, local_decision, transport_fn=None, allow_cloud=False):
    """P1-01: Layer-3 semantic refinement hook.
    - NEVER called for simple ack/system/bot/R4 messages.
    - NEVER calls paid cloud models unless `allow_cloud=True` and explicit user consent; offline tests pass `transport_fn`.
    - LLM hints can refine explanation/intent ONLY — can NEVER downgrade local mandatory risk (R3/R4) or bypass BLOCKED_HIGH_RISK!"""
    if local_decision['risk_level'] == 'R4' or local_decision['decision_status'] in ('NO_REPLY_NEEDED', 'RECORD_ONLY', 'ALREADY_REPLIED', 'MANUAL_TAKEOVER', 'BLOCKED_HIGH_RISK'):
        return {'used_llm': False, 'reason': 'handled_by_local_layer', 'decision': local_decision}
    if transport_fn is None and not allow_cloud:
        return {'used_llm': False, 'reason': 'cloud_semantic_disabled_local_only', 'decision': local_decision}
    if transport_fn is None:
        return {'used_llm': False, 'reason': 'real_cloud_deferred_in_phase4_r3', 'decision': local_decision}

    try:
        res = transport_fn(batch_ctx, local_decision)
    except Exception as e:
        out = dict(local_decision)
        out['llm_fallback_error'] = type(e).__name__
        return {'used_llm': False, 'reason': 'llm_unavailable_kept_local', 'decision': out}

    if not isinstance(res, dict) or not res.get('ok'):
        return {'used_llm': False, 'reason': 'llm_failed_kept_local', 'decision': local_decision}

    out = dict(local_decision)
    hint = res.get('data') or {}
    # Allow LLM to enrich explanation or UPGRADE risk/review, NEVER downgrade local risk or unlock auto-send!
    llm_risk = hint.get('risk_level')
    if llm_risk in RISK_RANK and RISK_RANK[llm_risk] > RISK_RANK[out['risk_level']]:
        out['risk_level'] = llm_risk
        if llm_risk in ('R3', 'R4'):
            out['require_manual_review'] = True
            out['auto_reply_candidate'] = False
            if llm_risk == 'R4':
                out['decision_status'] = 'BLOCKED_HIGH_RISK'
    if hint.get('explanation_zh'):
        out['explanation_zh'] = str(hint['explanation_zh'])[:240]
    if hint.get('suggested_next_step'):
        out['suggested_next_step'] = str(hint['suggested_next_step'])[:180]
    out['auto_reply_allowed'] = False  # Hard invariant!
    out['decision_layer'] = 'layer3_llm_assisted'
    return {'used_llm': True, 'reason': 'llm_semantic_refined', 'decision': out}


# ── Core Unified Decision Pipeline (P0-01 .. P1-04) ──

def _fetch_room_context_events(db, room_id, limit=30):
    has_ta = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='time_anchors'").fetchone())
    ev_cols = {r[1] for r in db.execute("PRAGMA table_info(events)").fetchall()}
    has_tp = 'time_precision' in ev_cols
    has_ta_col = 'time_anchor' in ev_cols
    if has_ta and has_ta_col:
        tp_sql = "e.time_precision" if has_tp else "NULL"
        rows = db.execute(
            f"""SELECT e.id, e.room, e.direction, coalesce(e.body,''), e.author,
                       coalesce(l.person_id, i.person), e.position, e.sent_at, e.time_source,
                       coalesce(i.sender_type,'unknown'), coalesce(i.label,''),
                       coalesce(e.source,'live'), coalesce(e.eligible,1), e.captured_at,
                       {tp_sql}, e.time_anchor, ta.resolved_at, ta.time_source, ta.time_precision, ta.raw_label
                FROM context_events e
                LEFT JOIN identities i ON i.id=e.author
                LEFT JOIN identity_links l ON l.identity_id=e.author
                LEFT JOIN time_anchors ta ON ta.id=e.time_anchor AND ta.room=e.room
                WHERE e.room=?
                ORDER BY coalesce(e.position, 0) DESC, e.id DESC LIMIT ?""",
            (int(room_id), int(limit)),
        ).fetchall()
    else:
        rows = db.execute(
            """SELECT e.id, e.room, e.direction, coalesce(e.body,''), e.author,
                      coalesce(l.person_id, i.person), e.position, e.sent_at, e.time_source,
                      coalesce(i.sender_type,'unknown'), coalesce(i.label,''),
                      coalesce(e.source,'live'), coalesce(e.eligible,1), e.captured_at,
                      NULL, NULL, NULL, NULL, NULL, NULL
               FROM context_events e
               LEFT JOIN identities i ON i.id=e.author
               LEFT JOIN identity_links l ON l.identity_id=e.author
               WHERE e.room=?
               ORDER BY coalesce(e.position, 0) DESC, e.id DESC LIMIT ?""",
            (int(room_id), int(limit)),
        ).fetchall()
    rows.reverse()
    out = []
    for r in rows:
        out.append({
            'event_id': int(r[0]), 'room_id': int(r[1]), 'direction': str(r[2] or 'other'),
            'body': str(r[3] or ''), 'author_id': r[4], 'person_id': r[5],
            'position': r[6], 'sent_at': r[7], 'time_source': r[8],
            'sender_type': str(r[9] or 'unknown'), 'speaker_label': str(r[10] or ''),
            'source': str(r[11] or 'live'), 'eligible': int(r[12] if r[12] is not None else 1),
            'captured_at': r[13], 'time_precision': r[14], 'time_anchor': r[15],
            'anchor_resolved_at': r[16], 'anchor_time_source': r[17],
            'anchor_time_precision': r[18], 'anchor_raw_label': r[19],
        })
    return out


def _parse_captured_epoch(val):
    """Parse SQLite `CURRENT_TIMESTAMP` (always UTC `'YYYY-MM-DD HH:MM:SS'`) or numeric epoch safely."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S'):
        try:
            return datetime.strptime(s[:19], fmt).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            pass
    try:
        return float(s)
    except ValueError:
        return None


def _same_speaker(e1, e2):
    if e1.get('person_id') is not None and e2.get('person_id') is not None:
        return int(e1['person_id']) == int(e2['person_id'])
    if e1.get('person_id') is None and e2.get('person_id') is None:
        return e1.get('author_id') == e2.get('author_id')
    return False


NEW_MATTER_LEAD_RE = re.compile(r'^(?:另外|顺便|还有个?事|第二件事|再问一下|对了|还有一个问题|此外|再确认一下)')
AMEND_MERGE_RE = re.compile(r'(?:一并|一起(?:确认|处理|发|看)|还要加|顺便一起|补充一下|刚才那个|上面那个|前面那个)')
_MATTER_ID_RE = re.compile(r'[\u4e00-\u9fff]{1,4}[A-Za-z0-9]+|[A-Za-z0-9]{2,}')
_MATTER_STOP_PHRASES_RE = re.compile(
    r'(?:请问|麻烦|帮我|帮忙|给我|发我|发一下|发过来|发给我|什么时候|能不?能|可不可以|方便吗|确认一下|核对一下|看一下|看下|查一下|安排一下|处理一下|跟进一下|回复一下|我看看|我看下|稍等|马上|尽快|另外|顺便|对了|还有个?事|还有一个问题|第二件事|再问一下|此外|再确认一下|你好|您好|在吗|收到|好的|好滴|好嘞|明白|了解|知道了|没问题|可以|谢谢|多谢|感谢|辛苦了?|一下|那个|这个|事情|问题|这里|那边|已经|刚才|刚刚|好了吗|好吗|行吗|对吗|可以吗|有空吗|能发吗|发了吗)'
)
_MATTER_STOP_BIGRAMS = {
    '一下', '什么', '时候', '可以', '能够', '方便', '确认', '安排', '处理', '回复',
    '收到', '好的', '明白', '了解', '知道', '看看', '稍等', '马上', '尽快', '麻烦',
    '请问', '另外', '顺便', '还有', '问题', '这个', '那个', '已经', '刚才', '刚刚',
    '没有', '不是', '我们', '你们', '他们', '自己', '如果', '因为', '所以', '但是',
    '需要', '应该', '觉得', '可能', '大概', '或者', '以及', '关于', '之前', '之后',
    '左右', '一点', '一些', '怎么', '哪里', '哪个', '多少', '能否', '是否', '正在',
    '一直', '比较', '非常', '特别', '好了', '这边', '那边', '目前', '现在', '帮看',
}


def _extract_matter_tokens(text):
    """P0-03 & P0-04 (Build 4025): Extract meaningful business/topic tokens from a message body
    so distinct matters from the same contact can be tracked and closed independently without
    generic filler ('收到'/'好的'/'我看看') falsely matching any matter."""
    raw = MENTION_TOKEN_RE.sub(' ', str(text or ''))
    tokens = set()
    # 1) Alphanumeric + CJK identifiers like 项目A, 项目B, 订单102, V2, API
    for m in _MATTER_ID_RE.finditer(raw):
        tok = m.group(0).strip().upper()
        if len(tok) >= 2 and tok not in ('OK', 'OKAY'):
            tokens.add(tok)
    cleaned = _MATTER_ID_RE.sub(' ', raw)
    cleaned = _MATTER_STOP_PHRASES_RE.sub(' ', cleaned)
    # 2) Contiguous CJK segments -> short nouns & 2-char bigrams (excluding generic stop bigrams)
    for seg in re.findall(r'[\u4e00-\u9fff]{2,}', cleaned):
        if len(seg) <= 4 and seg not in _MATTER_STOP_BIGRAMS:
            tokens.add(seg)
        for i in range(len(seg) - 1):
            bg = seg[i:i + 2]
            if bg not in _MATTER_STOP_BIGRAMS:
                tokens.add(bg)
    return tokens


def _is_substantive_matter_msg(text):
    t = str(text or '').strip()
    if not t:
        return False
    if SIMPLE_ACK_RE.match(t) or EMOJI_ONLY_RE.match(t) or INCOMPLETE_FRAGMENT_RE.match(t):
        return False
    if GRATITUDE_RE.search(t) and len(t) <= 10 and not (INQUIRY_RE.search(t) or BIZ_REQ_RE.search(t)):
        return False
    return bool(
        INQUIRY_RE.search(t) or BIZ_REQ_RE.search(t) or WORK_ASSIGN_RE.search(t)
        or FOLLOWUP_RE.search(t) or FINANCIAL_RE.search(t) or QUOTE_PRICE_RE.search(t)
        or CONTRACT_LEGAL_RE.search(t) or MEETING_RE.search(t) or COMPLAINT_RE.search(t)
        or CONFIDENTIAL_DATA_RE.search(t) or len(_extract_matter_tokens(t)) >= 2
    )


def _are_distinct_matters(prev_evs, new_evs):
    """P0-03 (Build 4025): Determine whether `new_evs` represents an independent substantive matter
    separate from `prev_evs` (and NOT an amendment/merge/cancellation/business-change of `prev_evs`)."""
    if not prev_evs or not new_evs:
        return False
    new_first = str(new_evs[0].get('body') or '').strip()
    new_merged = '\n'.join(str(e.get('body') or '').strip() for e in new_evs)
    prev_merged = '\n'.join(str(e.get('body') or '').strip() for e in prev_evs)
    if not _is_substantive_matter_msg(prev_merged) or not _is_substantive_matter_msg(new_merged):
        return False
    # Explicit amendments, cancellations, or business changes belong to the SAME matter!
    if AMEND_MERGE_RE.search(new_merged) or CANCEL_REQ_RE.search(new_merged) or BIZ_CHANGE_RE.search(new_merged):
        return False
    tok_prev = _extract_matter_tokens(prev_merged)
    tok_new = _extract_matter_tokens(new_merged)
    if NEW_MATTER_LEAD_RE.search(new_first):
        # Explicit new-matter lead ('另外'/'顺便'/'第二件事'...) without AMEND_MERGE_RE -> distinct unless heavily overlapping same topic
        if not tok_prev or not tok_new or not (tok_prev & tok_new):
            return True
        # Even if one shared broad word exists, if both carry distinct identifiers (e.g. 项目A vs 项目B) -> distinct!
        ids_prev = {x for x in tok_prev if re.search(r'[A-Z0-9]', x)}
        ids_new = {x for x in tok_new if re.search(r'[A-Z0-9]', x)}
        if ids_prev and ids_new and not (ids_prev & ids_new):
            return True
    # Completely disjoint non-empty business topic tokens -> distinct matters!
    if tok_prev and tok_new and not (tok_prev & tok_new):
        return True
    return False


def _parse_iso_local_dt(val):
    """Parse ISO/SQLite date or datetime string into naive local datetime for historical range checks
    (NEVER used to fabricate exact sent_at on range-only messages)."""
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None
    for fmt, sl in (('%Y-%m-%dT%H:%M:%S', 19), ('%Y-%m-%d %H:%M:%S', 19), ('%Y-%m-%d', 10)):
        if len(s) >= sl:
            try:
                return datetime.strptime(s[:sl], fmt)
            except ValueError:
                pass
    return None


def _resolve_event_time_evidence(e, *, db=None, room_events=None):
    """P0-01 (Build 4026): Gather ALL available time evidence for an event without fabricating exact sent_at:
    1) explicit `sent_at`, 2) `time_anchor -> time_anchors.resolved_at` (including shared dividers like
    `explicit_yearrange` / `date_labelrange`), 3) preceding sibling under the same historical divider."""
    sent_at = e.get('sent_at')
    tsrc = str(e.get('time_source') or '')
    tprec = str(e.get('time_precision') or '')
    ta_id = e.get('time_anchor')
    ta_res = e.get('anchor_resolved_at')
    ta_src = str(e.get('anchor_time_source') or '')
    ta_prec = str(e.get('anchor_time_precision') or '')

    if ta_id is not None and not ta_res and db is not None:
        try:
            row = db.execute(
                "SELECT resolved_at, time_source, time_precision FROM time_anchors WHERE id=?",
                (int(ta_id),),
            ).fetchone()
            if row:
                ta_res, ta_src, ta_prec = row[0], str(row[1] or ''), str(row[2] or '')
        except sqlite3.Error:
            pass

    dt = ME._parse_trusted_dt(sent_at, tsrc) or _parse_iso_local_dt(sent_at)
    if dt is not None:
        return {
            'effective_dt': dt, 'source_kind': 'sent_at',
            'time_source': tsrc or 'sent_at', 'time_precision': tprec or 'minute',
            'is_range': ('range' in tsrc or tprec == 'range'),
            'time_anchor': ta_id,
        }

    dt_anchor = _parse_iso_local_dt(ta_res)
    if dt_anchor is not None:
        return {
            'effective_dt': dt_anchor, 'source_kind': 'time_anchor',
            'time_source': tsrc or ta_src or 'time_anchor',
            'time_precision': tprec or ta_prec or 'range',
            'is_range': True,
            'time_anchor': ta_id,
        }

    # Check immediately preceding messages under the SAME snapshot / shared divider (never crosses into a newer snapshot!)
    if room_events:
        eid = int(e.get('event_id') or 0)
        ev_snap = None
        if db is not None and eid > 0:
            try:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='capture_links'").fetchone():
                    r_es = db.execute("SELECT min(snapshot_id) FROM capture_links WHERE event_id=?", (eid,)).fetchone()
                    if r_es and r_es[0] is not None:
                        ev_snap = int(r_es[0])
            except sqlite3.Error:
                pass
        idx = None
        for i, o in enumerate(room_events):
            if int(o.get('event_id') or 0) == eid:
                idx = i
                break
        if idx is not None and idx > 0:
            for prev in reversed(room_events[max(0, idx - 15):idx]):
                peid = int(prev.get('event_id') or 0)
                # Only inherit divider from a sibling in the EXACT SAME snapshot or sharing the same time_anchor!
                same_div = (ta_id is not None and prev.get('time_anchor') == ta_id)
                if not same_div and ev_snap is not None and db is not None and peid > 0:
                    try:
                        r_ps = db.execute("SELECT min(snapshot_id) FROM capture_links WHERE event_id=?", (peid,)).fetchone()
                        if r_ps and r_ps[0] is not None and int(r_ps[0]) == ev_snap:
                            same_div = True
                    except sqlite3.Error:
                        pass
                if not same_div:
                    continue
                p_dt = ME._parse_trusted_dt(prev.get('sent_at'), prev.get('time_source')) or _parse_iso_local_dt(prev.get('sent_at')) or _parse_iso_local_dt(prev.get('anchor_resolved_at'))
                if p_dt is not None:
                    return {
                        'effective_dt': p_dt, 'source_kind': 'shared_divider_sibling',
                        'time_source': str(prev.get('time_source') or prev.get('anchor_time_source') or 'shared_divider'),
                        'time_precision': 'range',
                        'is_range': True,
                        'time_anchor': prev.get('time_anchor'),
                    }

    return {
        'effective_dt': None, 'source_kind': 'none',
        'time_source': tsrc, 'time_precision': tprec,
        'is_range': ('range' in tsrc or tprec == 'range'),
        'time_anchor': ta_id,
    }


def assess_message_live_eligibility(
    e, *, db=None, room_id=None, room_events=None, baseline_event_id=None,
    now_ts=None, ttl_sec=300, history_cutoff_sec=86400,
    in_history_browse_mode=False, bottom_evidence_trusted=True, is_preview_only=False,
):
    """P0-01 & P0-02 (Build 4026): Unified 9-state real-time eligibility classifier.
    Strictly separates:
      LIVE_CONFIRMED | LIVE_PROBABLE | HISTORY_CONFIRMED | HISTORY_BACKFILL |
      FIRST_CAPTURE | TIME_UNCERTAIN | POSITION_UNCERTAIN | PREVIEW_ONLY | STALE_MESSAGE
    Never recalculates message age from re-capture/restart; honors shared time dividers (`time_anchors.resolved_at`)
    and configurable `auto_reply_ttl_sec` (default 300s / 5 min)."""
    ts = float(now_ts if now_ts is not None else time.time())
    ttl = max(30.0, float(ttl_sec if ttl_sec is not None else 300.0))
    hist_cut = max(ttl, float(history_cutoff_sec if history_cutoff_sec is not None else 86400.0))

    def _verdict(status, *, todo=False, auto=False, is_hist=False, age=None, why='', te=None):
        te_safe = dict(te or {})
        if isinstance(te_safe.get('effective_dt'), datetime):
            te_safe['effective_dt'] = te_safe['effective_dt'].isoformat(timespec='seconds')
        return {
            'status': status,
            'status_label': LIVE_ELIGIBILITY_STATUSES.get(status, status),
            'save_eligible': True,
            'context_eligible': (status != 'PREVIEW_ONLY'),
            'todo_eligible': bool(todo),
            'auto_send_eligible': bool(auto),
            'is_history_like': bool(is_hist),
            'age_sec': (round(age, 1) if age is not None else None),
            'ttl_sec': int(ttl),
            'reason_zh': why,
            'time_evidence': te_safe,
        }

    if is_preview_only:
        return _verdict('PREVIEW_ONLY', todo=True, auto=False, is_hist=False, why='仅有会话列表预览，尚未取得完整正文，禁止自动发送')

    if in_history_browse_mode:
        return _verdict('HISTORY_BACKFILL', todo=False, auto=False, is_hist=True, why='当前窗口处于历史浏览状态，不触发实时回复')

    src = str(e.get('source') or 'live')
    elig = int(e.get('eligible') if e.get('eligible') is not None else 1)
    eid = int(e.get('event_id') or 0)
    pos = e.get('position')
    rid = int(room_id) if room_id is not None else (int(e['room_id']) if e.get('room_id') is not None else None)
    te = _resolve_event_time_evidence(e, db=db, room_events=room_events)

    if not bottom_evidence_trusted:
        return _verdict('POSITION_UNCERTAIN', todo=False, auto=False, is_hist=True, why='当前窗口缺少可信聊天底部证据，位置不明确，禁止触发实时回复', te=te)

    if src == 'snapshot' and elig == 0 and pos is None:
        return _verdict('POSITION_UNCERTAIN', todo=False, auto=False, is_hist=True, why='快照消息缺少可靠顺序位置，禁止触发实时回复', te=te)

    # 1) Explicit history / upward / mid backfill
    if src in ('history', 'history_up', 'history_down') and elig == 0:
        return _verdict('HISTORY_BACKFILL', todo=False, auto=False, is_hist=True, why='显式历史补录消息，仅归档不触发实时回复', te=te)

    if pos is not None and int(pos) < 0:
        return _verdict('HISTORY_BACKFILL', todo=False, auto=False, is_hist=True, why='负位置向上历史补录消息，仅归档不触发实时回复', te=te)

    if src == 'snapshot' and elig == 0:
        if baseline_event_id is not None and eid <= int(baseline_event_id):
            return _verdict('HISTORY_CONFIRMED', todo=False, auto=False, is_hist=True, why='属于建立实时基线之前的既有历史消息，仅归档', te=te)
        if pos is not None and room_events:
            if any(
                int(o.get('event_id') or 0) < eid
                and o.get('position') is not None
                and int(o['position']) >= int(pos)
                for o in room_events
            ):
                return _verdict('HISTORY_BACKFILL', todo=False, auto=False, is_hist=True, why='补录位置早于已有消息，属于向上/中段历史补录', te=te)
        if db is not None and rid is not None:
            try:
                if pos is not None and not room_events:
                    prior_mx = db.execute(
                        "SELECT max(position) FROM context_events WHERE room=? AND id < ? AND position IS NOT NULL",
                        (rid, eid),
                    ).fetchone()[0]
                    if prior_mx is not None and int(pos) <= int(prior_mx):
                        return _verdict('HISTORY_BACKFILL', todo=False, auto=False, is_hist=True, why='补录位置未超过既有底部锚点，属于历史补录', te=te)
                has_snaps = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='snapshots'").fetchone()
                has_links = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='capture_links'").fetchone()
                if has_snaps and has_links:
                    first_snap_row = db.execute("SELECT min(id) FROM snapshots WHERE room=?", (rid,)).fetchone()
                    ev_snap_row = db.execute("SELECT min(snapshot_id) FROM capture_links WHERE event_id=?", (eid,)).fetchone()
                    first_snap = first_snap_row[0] if first_snap_row else None
                    ev_snap = ev_snap_row[0] if ev_snap_row else None
                    if first_snap is not None and ev_snap is not None and int(ev_snap) <= int(first_snap):
                        return _verdict('FIRST_CAPTURE', todo=False, auto=False, is_hist=True, why='首次采集该会话的历史消息，仅归档建立基线', te=te)
                    if first_snap is None:
                        prior_ev = db.execute("SELECT 1 FROM events WHERE room=? AND id < ? LIMIT 1", (rid, eid)).fetchone()
                        if prior_ev is None:
                            return _verdict('FIRST_CAPTURE', todo=False, auto=False, is_hist=True, why='新会话首次采集历史记录，仅归档建立基线', te=te)
                else:
                    prior_ev = db.execute("SELECT 1 FROM events WHERE room=? AND id < ? LIMIT 1", (rid, eid)).fetchone()
                    if prior_ev is None:
                        return _verdict('FIRST_CAPTURE', todo=False, auto=False, is_hist=True, why='新会话首次采集历史记录，仅归档建立基线', te=te)
            except sqlite3.Error:
                pass

    cap_ep = _parse_captured_epoch(e.get('captured_at'))
    cap_age = (ts - cap_ep) if (cap_ep is not None and ts >= cap_ep) else None

    def _inc_snapshot_window():
        """Return (has_inc_proof, prev_snap_ts) proving event appeared after baseline snapshot."""
        if db is None or rid is None or eid is None:
            return False, None
        try:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='capture_links'").fetchone():
                return False, None
            fs = db.execute("SELECT min(id) FROM snapshots WHERE room=?", (rid,)).fetchone()
            es = db.execute("SELECT min(snapshot_id) FROM capture_links WHERE event_id=?", (eid,)).fetchone()
            if fs and es and fs[0] is not None and es[0] is not None and int(es[0]) > int(fs[0]):
                ps = db.execute(
                    "SELECT captured_at FROM snapshots WHERE room=? AND id < ? ORDER BY id DESC LIMIT 1",
                    (rid, int(es[0])),
                ).fetchone()
                prev_ep = _parse_captured_epoch(ps[0]) if (ps and ps[0]) else None
                return True, prev_ep
        except sqlite3.Error:
            pass
        return False, None

    def _has_inc_snapshot_proof():
        ok_inc, _ = _inc_snapshot_window()
        return ok_inc

    # 2) Time evidence check (sent_at OR shared time_anchor.resolved_at OR sibling divider!)
    eff_dt = te.get('effective_dt')
    if eff_dt is not None:
        try:
            age_sec = (datetime.fromtimestamp(ts) - eff_dt).total_seconds()
        except (ValueError, OSError):
            age_sec = None
        if age_sec is not None:
            # Snapshot/divider rows older than history_cutoff_sec (24h), or live rows older than 7 days -> HISTORY_CONFIRMED!
            eff_hist_cut = hist_cut if (src == 'snapshot' and elig == 0) else max(hist_cut, 7 * 86400.0)
            if age_sec > eff_hist_cut:
                return _verdict(
                    'HISTORY_CONFIRMED', todo=False, auto=False, is_hist=True, age=age_sec,
                    why=f"消息时间证据（{te.get('source_kind')}/{te.get('time_source')}）早于当前 {int(age_sec // 3600)} 小时，确认属于历史消息，禁止触发实时回复",
                    te=te,
                )
            # Real DingTalk groups consecutive messages within ~15m under an earlier shared range divider (e.g. "9分钟前").
            # If the message is mathematically proven absent in the previous snapshot (< ttl ago) and newly created now,
            # its true send time lies in [prev_snap_ts, captured_at], NOT the earlier shared divider!
            if te.get('is_range') and src == 'snapshot' and elig == 0:
                ok_inc, prev_ep = _inc_snapshot_window()
                if ok_inc and (cap_age is None or cap_age <= ttl):
                    if age_sec <= ttl:
                        te['bounded_live_origin_ts'] = cap_ep if cap_ep is not None else ts
                        return _verdict(
                            'LIVE_CONFIRMED', todo=True, auto=True, is_hist=False, age=(cap_age if cap_age is not None else age_sec),
                            why='范围时间分隔线下经已建立底部基线与后续增量快照尾部确认的实时新消息',
                            te=te,
                        )
                    if prev_ep is not None and ts >= prev_ep and (ts - prev_ep) <= ttl:
                        bounded_age = cap_age if (cap_age is not None and cap_age >= 0) else max(0.0, ts - prev_ep)
                        te['bounded_live_origin_ts'] = cap_ep if cap_ep is not None else prev_ep
                        return _verdict(
                            'LIVE_CONFIRMED', todo=True, auto=True, is_hist=False, age=bounded_age,
                            why='经相邻增量快照时间窗确认的实时新消息（前序共享时间分隔线属于同组更早消息）',
                            te=te,
                        )
                    # Non-current sessions may not have been snapped in the last 3 minutes, so `prev_ep` can be
                    # older than `ttl` while DingTalk still groups the brand-new message under an earlier relative
                    # divider (e.g. "10分钟前"). If a completed sidebar discovery batch (`session_sync_batches`)
                    # observed unread arrival (`last_incoming_at`) strictly within `ttl` AFTER `baseline_event_id < eid`
                    # and `age_sec <= 3600` (same hour, never historical), that mathematically proves live arrival!
                    if (db is not None and rid is not None and eid is not None and age_sec <= 3600.0
                            and db.execute("SELECT 1 FROM sqlite_master WHERE name='session_sync_batches'").fetchone()):
                        try:
                            brow = db.execute(
                                """SELECT last_incoming_at FROM session_sync_batches
                                   WHERE room_id=? AND batch_state='completed' AND integrity_status='complete_verified'
                                     AND baseline_event_id IS NOT NULL AND baseline_event_id < ?
                                     AND coalesce(peak_unread_count, first_unread_count, 0) >= 1
                                     AND last_incoming_at IS NOT NULL
                                   ORDER BY id DESC LIMIT 1""",
                                (int(rid), int(eid)),
                            ).fetchone()
                            if brow and brow[0] is not None:
                                inc_at = float(brow[0])
                                if 0.0 <= (ts - inc_at) <= ttl:
                                    bounded_age = cap_age if (cap_age is not None and cap_age >= 0) else max(0.0, ts - inc_at)
                                    te['bounded_live_origin_ts'] = inc_at
                                    return _verdict(
                                        'LIVE_CONFIRMED', todo=True, auto=True, is_hist=False, age=bounded_age,
                                        why='经侧栏未读实时发现批次与增量快照确认的实时新消息（前序共享相对时间分隔线属于更早消息）',
                                        te=te,
                                    )
                        except sqlite3.Error:
                            pass
            if age_sec > ttl:
                return _verdict(
                    'STALE_MESSAGE', todo=True, auto=False, is_hist=False, age=age_sec,
                    why=f"消息距今约 {int(age_sec // 60)} 分钟，已超过自动回复有效期（{int(ttl // 60)} 分钟），转为人工待办且禁止自动回复",
                    te=te,
                )
            if te.get('is_range') and src == 'snapshot' and elig == 0:
                return _verdict(
                    'LIVE_PROBABLE', todo=True, auto=False, is_hist=False, age=age_sec,
                    why='范围时间分隔线下的近期新消息，归入待办但未获自动发送资格',
                    te=te,
                )
            return _verdict(
                'LIVE_CONFIRMED', todo=True, auto=True, is_hist=False, age=age_sec,
                why='具备可信时间证据且处于自动回复有效期内，确认为实时新消息',
                te=te,
            )

    # 3) No explicit sent_at or time_anchor: evaluate original first-capture age + incremental tail proof
    if cap_age is not None and cap_age > ttl:
        return _verdict(
            'STALE_MESSAGE', todo=True, auto=False, is_hist=False, age=cap_age,
            why=f"消息首次采集已超过自动回复有效期（{int(ttl // 60)} 分钟），重启/唤醒不重算年龄，转为人工待办",
            te=te,
        )

    if src == 'snapshot' and elig == 0:
        # Check if we actually have verified incremental snapshot tail proof (`ev_snap > first_snap`)
        if _has_inc_snapshot_proof():
            return _verdict(
                'LIVE_CONFIRMED', todo=True, auto=True, is_hist=False, age=cap_age,
                why='基于已建立底部基线与后续增量快照尾部重叠确认的实时新消息',
                te=te,
            )
        return _verdict(
            'TIME_UNCERTAIN', todo=True, auto=False, is_hist=False, age=cap_age,
            why='缺少可信发送时间且缺少明确增量快照证据，归为时间不明确并禁止自动发送',
            te=te,
        )

    return _verdict(
        'LIVE_CONFIRMED', todo=True, auto=True, is_hist=False, age=cap_age,
        why='实时监听采集且处于自动回复有效期内的确认新消息',
        te=te,
    )


def _is_history_event(e, room_events=None, baseline_event_id=None, db=None, room_id=None, now_ts=None):
    """P0-01 & P0-02 (Build 4026): Unified wrapper over `assess_message_live_eligibility()` so shared
    time dividers (`time_anchors.resolved_at`), first captures, upward backfills, and pre-baseline rows
    are ALWAYS treated as historical."""
    v = assess_message_live_eligibility(
        e, db=db, room_id=room_id, room_events=room_events,
        baseline_event_id=baseline_event_id, now_ts=now_ts,
    )
    return bool(v['is_history_like'])


def _split_group_speaker_batches(room_events, candidate_event_ids=None, max_burst_gap_sec=300.0, *, db=None, room_id=None, baseline_event_id=None, now_ts=None):
    """P0-02 & P0-03 (Build 4025): Split peer events into independent chronological batches by BOTH
    distinct speaker AND distinct substantive matter (so two separate questions from the same contact
    NEVER shadow or overwrite each other in DM or group!)."""
    if not room_events:
        return []
    cset = {int(x) for x in candidate_event_ids} if candidate_event_ids else None
    batches = []
    cur = []
    for e in room_events:
        if cset is not None and int(e['event_id']) not in cset:
            # A self reply or outside message breaks consecutive burst merging
            if cur:
                batches.append(cur)
                cur = []
            continue
        if e.get('direction') != 'other' or _is_history_event(e, room_events=room_events, baseline_event_id=baseline_event_id, db=db, room_id=room_id, now_ts=now_ts):
            if cur:
                batches.append(cur)
                cur = []
            continue
        if not cur:
            cur = [e]
            continue
        prev = cur[-1]
        t_prev = _parse_captured_epoch(prev.get('captured_at'))
        t_cur = _parse_captured_epoch(e.get('captured_at'))
        gap_too_big = (t_prev is not None and t_cur is not None and abs(t_cur - t_prev) > float(max_burst_gap_sec))
        same_sp = _same_speaker(prev, e)
        distinct_matter = same_sp and _are_distinct_matters(cur, [e])
        if same_sp and not gap_too_big and not distinct_matter:
            cur.append(e)
        else:
            batches.append(cur)
            cur = [e]
    if cur:
        batches.append(cur)
    return batches


def _resolve_self_reply_target_persons(db, room_id, room_kind, self_event, room_events):
    """P0-03 & P0-04 (Build 4025): Determine EXACTLY which peer speaker(s) and specific open decision(s)
    a `self` reply answered!
    - Never closes an unrelated speaker's open item in a group chat.
    - Never closes Matter B when `self` only answered Matter A for the SAME contact (DM or Group).
    - Never blindly closes ANY open item when the target cannot be reliably confirmed (`ambiguous=True`):
      1. Group chat with >=2 open speakers and no explicit @Name / quote / unique topic match;
      2. Group chat where another member spoke between Speaker A's open question and `self`'s untargeted reply;
      3. Group chat where the open speaker has unconfirmed identity (`person_id=None`) and `self` gave no quote or topic match;
      4. DM or Group where the same contact has >=2 open distinct matters and `self` sent a generic reply matching neither."""
    rid = int(room_id)
    seid = int(self_event['event_id'])
    spos = self_event.get('position')
    body = str(self_event.get('body') or '')
    ev_by_id = {int(e['event_id']): e for e in (room_events or [])}

    # 1) Load currently open active unanswered decisions in this room (excluding those already before an earlier self reply)
    open_decs = []
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_decisions'").fetchone():
            rows = db.execute(
                """SELECT d.id, d.person_id, b.speaker_identity_id, d.trigger_event_ids_json, d.decision_status
                   FROM message_decisions d
                   LEFT JOIN decision_batches b ON b.id=d.batch_id
                   WHERE d.room_id=? AND d.validity_state='valid'
                     AND d.decision_status NOT IN ('ALREADY_REPLIED','NO_REPLY_NEEDED','RECORD_ONLY','CANCELLED','EXPIRED','SUPERSEDED')
                   ORDER BY d.id ASC""",
                (rid,),
            ).fetchall()
            for did, dpid, dsid, tevs_j, dst in rows:
                try:
                    teids = [int(x) for x in json.loads(tevs_j or '[]')]
                except ValueError:
                    teids = []
                bodies = []
                max_pos = None
                max_eid = max(teids) if teids else 0
                for tid in teids:
                    ev = ev_by_id.get(tid)
                    if ev is not None:
                        bodies.append(str(ev.get('body') or ''))
                        if ev.get('position') is not None:
                            max_pos = int(ev['position']) if max_pos is None else max(max_pos, int(ev['position']))
                    else:
                        r_ev = db.execute("SELECT body, position FROM events WHERE id=?", (tid,)).fetchone()
                        if r_ev:
                            bodies.append(str(r_ev[0] or ''))
                            if r_ev[1] is not None:
                                max_pos = int(r_ev[1]) if max_pos is None else max(max_pos, int(r_ev[1]))
                sp_key = ('p', int(dpid)) if dpid is not None else (('a', int(dsid)) if dsid is not None else ('d', int(did)))
                open_decs.append({
                    'id': int(did),
                    'person_id': (int(dpid) if dpid is not None else None),
                    'speaker_identity_id': (int(dsid) if dsid is not None else None),
                    'speaker_key': sp_key,
                    'trigger_event_ids': set(teids),
                    'max_pos': max_pos,
                    'max_eid': max_eid,
                    'status': str(dst or ''),
                    'tokens': _extract_matter_tokens('\n'.join(bodies)),
                })
            # Drop stale pre-turn open decisions ONLY when an earlier self message sat between them AND a NEWER open decision!
            # (Never drop open decisions that stayed open after an earlier ambiguous generic '收到' with no newer turn!)
            if open_decs and spos is not None:
                prior_self_positions = [
                    int(e['position']) for e in (room_events or [])
                    if e['direction'] == 'self' and int(e['event_id']) != seid
                    and e.get('position') is not None and int(e['position']) < int(spos)
                ]
                if prior_self_positions:
                    filtered_open = []
                    for od in open_decs:
                        mp = od.get('max_pos')
                        if mp is not None:
                            between_self = [sp for sp in prior_self_positions if int(mp) < sp]
                            if between_self and any(
                                (o2.get('max_pos') is not None and int(o2['max_pos']) > max(between_self))
                                for o2 in open_decs
                            ):
                                continue
                        filtered_open.append(od)
                    open_decs = filtered_open
    except sqlite3.Error:
        pass

    # 2) Extract explicit structured message_relations (quote / reply / mention) & @Name mentions
    rel_pids = set()
    rel_eids = set()
    rel_invalid_or_missing = False
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_relations'").fetchone():
            all_rels = db.execute(
                "SELECT target_person_id, target_event_id, coalesce(active,1) FROM message_relations WHERE event_id=?",
                (seid,),
            ).fetchall()
            for tpid, teid, ract in all_rels:
                if not int(ract):
                    rel_invalid_or_missing = True
                    continue
                if tpid is not None and int(tpid) != 1:
                    rel_pids.add(int(tpid))
                if teid is not None:
                    # Verify target event actually exists in this room!
                    ex_te = db.execute("SELECT 1 FROM events WHERE id=? AND room=?", (int(teid), rid)).fetchone()
                    if ex_te:
                        rel_eids.add(int(teid))
                    else:
                        rel_invalid_or_missing = True
    except sqlite3.Error:
        pass

    mention_pids = set()
    mention_aids = set()
    mentions = [m.group(1).strip() for m in MENTION_TOKEN_RE.finditer(body)]
    non_all_mentions = [m for m in mentions if m.lower() not in ('所有人', '全体成员', 'all')]
    mention_unmatched = False
    mention_homonymous = False
    if non_all_mentions:
        try:
            mem_rows = db.execute(
                """SELECT i.id, coalesce(l.person_id, i.person), coalesce(i.label,''),
                          coalesce(p.display_name,''), coalesce(p.name,''), coalesce(cp.remark_name,'')
                   FROM identities i
                   LEFT JOIN identity_links l ON l.identity_id=i.id
                   LEFT JOIN people p ON p.id=coalesce(l.person_id, i.person)
                   LEFT JOIN contact_profiles cp ON cp.person_id=coalesce(l.person_id, i.person)
                   WHERE i.room=? AND coalesce(i.sender_type,'') != 'self'""",
                (rid,),
            ).fetchall()
            for m_tok in non_all_mentions:
                tok_persons = set()
                tok_aids = set()
                for iid, mpid, lbl, dnm, nm, rmk in mem_rows:
                    names = {str(x).strip() for x in (lbl, dnm, nm, rmk) if str(x or '').strip()}
                    if m_tok in names:
                        tok_aids.add(int(iid))
                        if mpid is not None:
                            tok_persons.add(int(mpid))
                        else:
                            tok_persons.add(('a', int(iid)))
                if len(tok_persons) == 0:
                    mention_unmatched = True
                elif len(tok_persons) >= 2:
                    # Homonymous contacts in the same room -> NEVER force-match!
                    mention_homonymous = True
                else:
                    mention_aids.update(tok_aids)
                    for tp in tok_persons:
                        if isinstance(tp, int):
                            mention_pids.add(tp)
        except sqlite3.Error:
            mention_unmatched = True

    def _pack_from_decs(decs, *, explicit=False):
        return {
            'target_person_ids': {d['person_id'] for d in decs if d['person_id'] is not None},
            'target_author_ids': {d['speaker_identity_id'] for d in decs if d['speaker_identity_id'] is not None},
            'target_decision_ids': {d['id'] for d in decs},
            'explicit': explicit,
            'ambiguous': False,
        }

    # P0-04 (Build 4026): Explicit structured relation invalid/missing OR explicit @Name unmatched / homonymous!
    # NEVER fall through to single-open-speaker inference when @Name was explicitly present and unresolved!
    if rel_invalid_or_missing and not (rel_eids or rel_pids):
        return {'target_person_ids': set(), 'target_author_ids': set(), 'target_decision_ids': set(), 'explicit': True, 'ambiguous': True, 'reason': 'relation_target_missing_or_inactive'}
    if non_all_mentions and (mention_unmatched or mention_homonymous) and not (rel_eids or rel_pids):
        return {'target_person_ids': set(), 'target_author_ids': set(), 'target_decision_ids': set(), 'explicit': True, 'ambiguous': True, 'reason': ('explicit_mention_homonymous' if mention_homonymous else 'explicit_mention_unmatched')}

    # 3) Explicit structured quote/reply targeting specific event_id(s) -> highest authority in BOTH DM and Group!
    if rel_eids and open_decs:
        hit_by_eid = [d for d in open_decs if d['trigger_event_ids'] & rel_eids]
        if hit_by_eid:
            return _pack_from_decs(hit_by_eid, explicit=True)
        # Quoted an event that is NOT among any open decision -> do NOT close unrelated open decisions!
        return {'target_person_ids': rel_pids, 'target_author_ids': set(), 'target_decision_ids': set(), 'explicit': True, 'ambiguous': True, 'reason': 'quoted_event_not_in_open_decisions'}

    self_tokens = _extract_matter_tokens(body)
    explicit_pids = rel_pids | mention_pids
    explicit_aids = mention_aids

    # 4) Direct DM path (P0-03 & P0-04: multi-matter disambiguation even within the same 1-on-1 DM!)
    if room_kind == 'direct':
        if len(open_decs) >= 2:
            matched = [d for d in open_decs if self_tokens and (self_tokens & d['tokens'])]
            if matched:
                return _pack_from_decs(matched, explicit=False)
            # Generic reply ('收到'/'好的'/'我看看') with >=2 open distinct matters -> UNCONFIRMED TARGET!
            return {'target_person_ids': set(), 'target_author_ids': set(), 'target_decision_ids': set(), 'explicit': False, 'ambiguous': True}
        if len(open_decs) == 1:
            return _pack_from_decs(open_decs, explicit=True)
        pids, aids = set(), set()
        for e in reversed(room_events):
            if e['direction'] == 'other' and not _is_history_event(e):
                if e.get('person_id') is not None:
                    pids.add(int(e['person_id']))
                if e.get('author_id') is not None:
                    aids.add(int(e['author_id']))
                break
        return {'target_person_ids': pids, 'target_author_ids': aids, 'target_decision_ids': set(), 'explicit': True, 'ambiguous': False}

    # 5) Group chat path
    if explicit_pids or explicit_aids:
        cand = [
            d for d in open_decs
            if (d['person_id'] is not None and d['person_id'] in explicit_pids)
            or (d['speaker_identity_id'] is not None and d['speaker_identity_id'] in explicit_aids)
        ]
        if len(cand) >= 2:
            matched = [d for d in cand if self_tokens and (self_tokens & d['tokens'])]
            if matched:
                return _pack_from_decs(matched, explicit=True)
            return {'target_person_ids': set(), 'target_author_ids': set(), 'target_decision_ids': set(), 'explicit': True, 'ambiguous': True}
        if len(cand) == 1:
            return _pack_from_decs(cand, explicit=True)
        # Explicit @PersonB who has NO open decision -> NEVER close PersonA's open decision!
        if open_decs:
            return {'target_person_ids': explicit_pids, 'target_author_ids': explicit_aids, 'target_decision_ids': set(), 'explicit': True, 'ambiguous': True, 'reason': 'explicit_target_has_no_open_decision'}
        return {'target_person_ids': explicit_pids, 'target_author_ids': explicit_aids, 'target_decision_ids': set(), 'explicit': True, 'ambiguous': False}

    # Untargeted self reply in a GROUP chat:
    open_speakers = {d['speaker_key'] for d in open_decs}
    topic_hits = [d for d in open_decs if self_tokens and (self_tokens & d['tokens'])]

    if len(open_speakers) >= 2:
        # >=2 different members have open pending questions & self reply named nobody:
        # ONLY close if self reply has clear topic match to specific matter(s) of a SINGLE speaker!
        hit_speakers = {d['speaker_key'] for d in topic_hits}
        if len(hit_speakers) == 1 and topic_hits:
            return _pack_from_decs(topic_hits, explicit=False)
        return {'target_person_ids': set(), 'target_author_ids': set(), 'target_decision_ids': set(), 'explicit': False, 'ambiguous': True}

    if len(open_speakers) == 1:
        # Guard A: Unconfirmed speaker identity (`person_id=None`) in group + untargeted generic reply -> DO NOT blindly close!
        if all(d['person_id'] is None for d in open_decs) and not topic_hits:
            return {'target_person_ids': set(), 'target_author_ids': set(), 'target_decision_ids': set(), 'explicit': False, 'ambiguous': True}

        # Guard B: Another group member spoke in between the open question and self's untargeted reply!
        open_sp_pid = open_decs[0]['person_id']
        open_sp_aid = open_decs[0]['speaker_identity_id']
        latest_open_pos = max((d['max_pos'] for d in open_decs if d['max_pos'] is not None), default=None)
        intervening_other = False
        if latest_open_pos is not None and spos is not None:
            for e in (room_events or []):
                if e['direction'] != 'other' or e.get('position') is None:
                    continue
                ep = int(e['position'])
                if int(latest_open_pos) < ep < int(spos):
                    same_open_sp = (
                        (open_sp_pid is not None and e.get('person_id') is not None and int(e['person_id']) == open_sp_pid)
                        or (open_sp_pid is None and open_sp_aid is not None and e.get('author_id') is not None and int(e['author_id']) == open_sp_aid)
                    )
                    if not same_open_sp:
                        intervening_other = True
                        break
        if intervening_other and not topic_hits:
            return {'target_person_ids': set(), 'target_author_ids': set(), 'target_decision_ids': set(), 'explicit': False, 'ambiguous': True}

        # Guard C: Same single group member has >=2 open distinct matters -> require topic match!
        if len(open_decs) >= 2:
            if topic_hits:
                return _pack_from_decs(topic_hits, explicit=False)
            return {'target_person_ids': set(), 'target_author_ids': set(), 'target_decision_ids': set(), 'explicit': False, 'ambiguous': True}

        return _pack_from_decs(open_decs, explicit=False)

    # Fallback: no prior open decisions in group yet -> single preceding peer speaker before this self message
    pids, aids = set(), set()
    for e in reversed(room_events):
        if e['event_id'] == seid:
            continue
        if e['direction'] == 'other' and not _is_history_event(e):
            if e.get('person_id') is not None:
                pids.add(int(e['person_id']))
            if e.get('author_id') is not None:
                aids.add(int(e['author_id']))
            break
    return {'target_person_ids': pids, 'target_author_ids': aids, 'target_decision_ids': set(), 'explicit': False, 'ambiguous': False}


def _group_latest_peer_batch(room_events, target_event_ids=None, *, baseline_event_id=None, max_burst_gap_sec=300.0, db=None, room_id=None, room_kind='direct', now_ts=None):
    """P0-01, P0-03, P0-04 & P1-02 (Build 4025): Group consecutive trailing messages from the SAME peer speaker
    into ONE trigger batch, STRICTLY separating:
    - historical/first-time snapshots from genuine live triggers (P0-01),
    - distinct finalized matters from the same contact (P0-03),
    - confirmed vs unconfirmed/ambiguous `self` reply targets (P0-04)."""
    if not room_events:
        return {'events': [], 'background_events': [], 'already_replied': False, 'is_history_backfill': False, 'speaker_person_id': None, 'speaker_author_id': None, 'replied_target_person_ids': set(), 'replied_target_author_ids': set(), 'replied_target_decision_ids': set(), 'self_reply_ambiguous': False}

    if target_event_ids:
        tset = {int(x) for x in target_event_ids}
        picked = [e for e in room_events if e['event_id'] in tset]
        if not picked:
            return {'events': [], 'background_events': list(room_events), 'already_replied': False, 'is_history_backfill': False, 'speaker_person_id': None, 'speaker_author_id': None, 'replied_target_person_ids': set(), 'replied_target_author_ids': set(), 'replied_target_decision_ids': set(), 'self_reply_ambiguous': False}
        last_ev = picked[-1]
        p_pid = last_ev.get('person_id')
        p_aid = last_ev.get('author_id')
        # Check if any self message came chronologically AFTER the last picked event AND actually targeted THIS speaker/matter!
        later_self = False
        rep_dids = set()
        for e in room_events:
            if e['direction'] != 'self':
                continue
            is_later = (
                (e['position'] is not None and last_ev['position'] is not None and e['position'] > last_ev['position'])
                or (e['position'] is None and e['event_id'] > last_ev['event_id'])
            )
            if not is_later:
                continue
            if db is not None and room_id is not None:
                tgt = _resolve_self_reply_target_persons(db, room_id, room_kind, e, room_events)
                if tgt['ambiguous']:
                    continue
                t_dids = tgt.get('target_decision_ids') or set()
                if t_dids:
                    # Verify whether any matched decision overlaps our picked event_ids!
                    ph = ','.join('?' for _ in t_dids)
                    hit_tevs = set()
                    try:
                        for (tj,) in db.execute(f"SELECT trigger_event_ids_json FROM message_decisions WHERE id IN ({ph})", list(t_dids)).fetchall():
                            hit_tevs.update(int(x) for x in json.loads(tj or '[]'))
                    except (sqlite3.Error, ValueError):
                        pass
                    if hit_tevs and not (hit_tevs & tset):
                        continue
                    rep_dids.update(t_dids)
                if room_kind == 'group' and (tgt['explicit'] or tgt['target_person_ids'] or tgt['target_author_ids']):
                    hit_p = (p_pid is not None and int(p_pid) in tgt['target_person_ids'])
                    hit_a = (p_aid is not None and int(p_aid) in tgt['target_author_ids'])
                    if hit_p or hit_a:
                        later_self = True
                        break
                    continue
            later_self = True
            break
        is_hist = all(_is_history_event(e, room_events=room_events, baseline_event_id=baseline_event_id, db=db, room_id=room_id, now_ts=now_ts) for e in picked)
        bg = [e for e in room_events if e['event_id'] not in tset]
        return {
            'events': picked, 'background_events': bg, 'already_replied': later_self, 'is_history_backfill': is_hist,
            'speaker_person_id': p_pid, 'speaker_author_id': p_aid,
            'replied_target_person_ids': ({int(p_pid)} if (later_self and p_pid is not None) else set()),
            'replied_target_author_ids': ({int(p_aid)} if (later_self and p_aid is not None) else set()),
            'replied_target_decision_ids': rep_dids if later_self else set(),
            'self_reply_ambiguous': False,
        }

    tail = room_events[-1]
    if tail['direction'] == 'self':
        tgt = (
            _resolve_self_reply_target_persons(db, room_id, room_kind, tail, room_events)
            if (db is not None and room_id is not None)
            else {'target_person_ids': set(), 'target_author_ids': set(), 'target_decision_ids': set(), 'explicit': False, 'ambiguous': False}
        )
        if tgt['ambiguous']:
            # P0-04: Unconfirmed / ambiguous self reply (DM multi-matter OR group multi-speaker / intervening / unknown speaker):
            # DO NOT close anyone's open pending work item!
            return {
                'events': [tail], 'background_events': list(room_events[:-1]),
                'already_replied': False, 'is_history_backfill': False,
                'speaker_person_id': None, 'speaker_author_id': None,
                'replied_target_person_ids': set(), 'replied_target_author_ids': set(),
                'replied_target_decision_ids': set(),
                'self_reply_ambiguous': True,
            }
        # Find the targeted decision(s)' or peer's burst (NEVER blindly close an unrelated matter or speaker!)
        prev_peer = []
        t_pids = tgt['target_person_ids']
        t_aids = tgt['target_author_ids']
        t_dids = tgt.get('target_decision_ids') or set()
        if t_dids and db is not None:
            hit_eids = set()
            try:
                ph = ','.join('?' for _ in t_dids)
                for (tj,) in db.execute(f"SELECT trigger_event_ids_json FROM message_decisions WHERE id IN ({ph})", list(t_dids)).fetchall():
                    hit_eids.update(int(x) for x in json.loads(tj or '[]'))
            except (sqlite3.Error, ValueError):
                pass
            if hit_eids:
                prev_peer = [e for e in room_events[:-1] if int(e['event_id']) in hit_eids]
        if not prev_peer:
            for e in reversed(room_events[:-1]):
                if e['direction'] != 'other':
                    if prev_peer:
                        break
                    continue
                if _is_history_event(e, room_events=room_events, baseline_event_id=baseline_event_id, db=db, room_id=room_id, now_ts=now_ts):
                    if prev_peer:
                        break
                    continue
                if room_kind == 'group' and (t_pids or t_aids):
                    matches_tgt = (
                        (e.get('person_id') is not None and int(e['person_id']) in t_pids)
                        or (e.get('author_id') is not None and int(e['author_id']) in t_aids)
                    )
                    if not matches_tgt:
                        if prev_peer:
                            break
                        continue
                if prev_peer and not _same_speaker(e, prev_peer[-1]):
                    break
                prev_peer.append(e)
            prev_peer.reverse()
        chosen = prev_peer or [tail]
        cset = {x['event_id'] for x in chosen}
        sp_pid = prev_peer[-1]['person_id'] if prev_peer else (next(iter(t_pids)) if len(t_pids) == 1 else None)
        sp_aid = prev_peer[-1]['author_id'] if prev_peer else (next(iter(t_aids)) if len(t_aids) == 1 else None)
        return {
            'events': chosen, 'background_events': [e for e in room_events if e['event_id'] not in cset],
            'already_replied': True, 'is_history_backfill': False,
            'speaker_person_id': sp_pid, 'speaker_author_id': sp_aid,
            'replied_target_person_ids': set(t_pids) | ({int(sp_pid)} if sp_pid is not None else set()),
            'replied_target_author_ids': set(t_aids) | ({int(sp_aid)} if sp_aid is not None else set()),
            'replied_target_decision_ids': set(t_dids),
            'self_reply_ambiguous': False,
        }

    # P0-03: Collect trigger_event_ids already belonging to finalized open peer decisions in this room
    # so a newly arrived DISTINCT matter from the same contact does NOT swallow an earlier finalized matter!
    finalized_eids = set()
    if db is not None and room_id is not None:
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_decisions'").fetchone():
                for (tj,) in db.execute(
                    """SELECT trigger_event_ids_json FROM message_decisions
                       WHERE room_id=? AND validity_state='valid'
                         AND decision_status NOT IN ('WAIT_MORE_MESSAGES','WAIT_FULL_CONTENT','ALREADY_REPLIED','NO_REPLY_NEEDED','RECORD_ONLY','CANCELLED','EXPIRED','SUPERSEDED')""",
                    (int(room_id),),
                ).fetchall():
                    finalized_eids.update(int(x) for x in json.loads(tj or '[]'))
        except (sqlite3.Error, ValueError):
            pass

    # Walk backwards collecting ONLY consecutive real-time messages from the EXACT SAME peer speaker & SAME matter!
    burst = [tail]
    tail_is_live = not _is_history_event(tail, room_events=room_events, baseline_event_id=baseline_event_id, db=db, room_id=room_id, now_ts=now_ts)
    tail_post_base = (baseline_event_id is not None and int(tail['event_id']) > int(baseline_event_id))
    for e in reversed(room_events[:-1]):
        if e['direction'] != 'other':
            break
        if not _same_speaker(e, tail):
            break
        # P1-02 & P0-01: Strict boundary between historical background & live trigger batch!
        if tail_is_live and _is_history_event(e, room_events=room_events, baseline_event_id=baseline_event_id, db=db, room_id=room_id, now_ts=now_ts):
            break
        if tail_post_base and int(e['event_id']) <= int(baseline_event_id):
            break
        # P0-03: Do NOT swallow an earlier finalized distinct matter into a brand-new distinct matter!
        if int(e['event_id']) in finalized_eids and _are_distinct_matters([e], list(reversed(burst))):
            break
        if _are_distinct_matters([e], list(reversed(burst))) and NEW_MATTER_LEAD_RE.search(str(burst[-1].get('body') or '').strip()):
            break
        t_newer = _parse_captured_epoch(burst[-1].get('captured_at'))
        t_older = _parse_captured_epoch(e.get('captured_at'))
        if t_newer is not None and t_older is not None and (t_newer - t_older) > float(max_burst_gap_sec):
            break
        burst.append(e)
    burst.reverse()
    bset = {x['event_id'] for x in burst}
    is_hist = all(_is_history_event(e, room_events=room_events, baseline_event_id=baseline_event_id, db=db, room_id=room_id, now_ts=now_ts) for e in burst)
    return {
        'events': burst, 'background_events': [e for e in room_events if e['event_id'] not in bset],
        'already_replied': False, 'is_history_backfill': is_hist,
        'speaker_person_id': tail.get('person_id'), 'speaker_author_id': tail.get('author_id'),
        'replied_target_person_ids': set(), 'replied_target_author_ids': set(),
        'replied_target_decision_ids': set(), 'self_reply_ambiguous': False,
    }


def _queue_bucket_for_status(status, priority_level, risk_level):
    if status == 'URGENT_MANUAL' or priority_level == 'P0':
        return 'urgent'
    if status == 'BLOCKED_HIGH_RISK' or risk_level in ('R3', 'R4'):
        return 'high_risk_review'
    if status == 'WAIT_MORE_MESSAGES':
        return 'waiting_more'
    if status == 'WAIT_FULL_CONTENT':
        return 'waiting_full_content'
    if status == 'DRAFT_RECOMMENDED':
        return 'draft_ready'
    if status in ('SUGGEST_REPLY', 'NEED_CLARIFICATION', 'MANUAL_REVIEW'):
        return 'needs_reply'
    if status == 'MANUAL_TAKEOVER':
        return 'manual_takeover'
    if status == 'ALREADY_REPLIED':
        return 'replied'
    if status in ('NO_REPLY_NEEDED', 'RECORD_ONLY'):
        return 'no_reply'
    if status in ('CANCELLED', 'EXPIRED', 'SUPERSEDED'):
        return 'cancelled_or_expired'
    return 'needs_reply'


def _compute_batch_digest(events_list, policy_ver_digest):
    mat = [
        (e['event_id'], e['direction'], e['body'], e['author_id'], e['person_id'], e['position'], e['sent_at'])
        for e in events_list
    ]
    return hashlib.sha256(json.dumps({'events': mat, 'pol': policy_ver_digest}, ensure_ascii=False).encode('utf-8')).hexdigest()[:24]


def _extract_deadline_info(events_list):
    merged = '\n'.join(str(e.get('body') or '') for e in events_list)
    m = ME.RELATIVE_DATE_RE.search(merged)
    dtxt = m.group(1) if m else ''
    trusted_dt = None
    for e in reversed(events_list):
        dt = ME._parse_trusted_dt(e.get('sent_at'), e.get('time_source'))
        if dt is not None:
            trusted_dt = dt
            break
    if not dtxt:
        return '', None, False
    if trusted_dt is None:
        return dtxt, None, True  # NEVER map historical "明天" to today+1!
    if '明天' in dtxt:
        return dtxt, (trusted_dt + timedelta(days=1)).strftime('%Y-%m-%d'), False
    if '后天' in dtxt:
        return dtxt, (trusted_dt + timedelta(days=2)).strftime('%Y-%m-%d'), False
    if '今天' in dtxt:
        return dtxt, trusted_dt.strftime('%Y-%m-%d'), False
    return dtxt, None, False


def _build_shadow_evaluation(decision_status, risk_level, priority_level, policy, cls_res, risk_res, takeover, already_replied, wait_sec, *, allow_draft=None, auto_reply_candidate=None, work_hours_state=None):
    """P1-04: Pure internal shadow-run simulation record (ZERO real sending capability!), strictly aligned
    with `allow_draft`, `work_hours_state`, and `auto_reply_candidate`."""
    if not policy.get('shadow_run_enabled', True):
        return {'enabled': False, 'would_auto_reply_in_future': False, 'real_send_executed': False, 'reason': '模拟运行模式已关闭'}

    wh = work_hours_state or {'in_work_hours': True, 'mode': 'normal'}
    eff_allow_draft = (decision_status in ('SUGGEST_REPLY', 'DRAFT_RECOMMENDED')) if allow_draft is None else bool(allow_draft)

    if already_replied:
        cat_lbl, would, why = 'revoked_by_self_reply', False, '本人已回复，自动撤销候选'
    elif takeover:
        cat_lbl, would, why = 'revoked_by_takeover', False, '本人已接管会话，暂停自动候选'
    elif decision_status in ('NO_REPLY_NEEDED', 'RECORD_ONLY', 'CANCELLED', 'EXPIRED', 'SUPERSEDED'):
        cat_lbl, would, why = 'no_reply_needed', False, f'判定为{DECISION_STATUSES.get(decision_status, decision_status)}，节省模型调用'
    elif decision_status == 'BLOCKED_HIGH_RISK' or risk_level == 'R4':
        cat_lbl, would, why = 'forced_blocked', False, '触发 R4 严重风险规则，强制禁止自动处理'
    elif risk_level in ('R2', 'R3') or decision_status in ('MANUAL_REVIEW', 'URGENT_MANUAL', 'NEED_CLARIFICATION', 'WAIT_FULL_CONTENT'):
        cat_lbl, would, why = 'manual_review_required', False, f'风险等级 {risk_level} 或信息待核实，必须人工审核'
    elif decision_status == 'WAIT_MORE_MESSAGES':
        cat_lbl, would, why = 'waiting_burst', False, f'对方可能仍在输入，预计继续等待约 {int(wait_sec)} 秒'
    elif not wh.get('in_work_hours', True):
        cat_lbl, would, why = 'deferred_off_hours', False, f"当前处于非工作/免打扰时段（{wh.get('mode')}），暂停草稿与自动候选"
    elif not eff_allow_draft:
        cat_lbl, would, why = 'draft_disallowed', False, '当前策略未开放草稿生成，故不具备自动候选资格'
    elif (auto_reply_candidate is True) or (
        auto_reply_candidate is None
        and risk_level in ('R0', 'R1')
        and policy.get('enable_shadow_candidate_eval', True)
        and (cls_res.get('group_addressing') is None or cls_res['group_addressing'].get('addressed_to_self'))
    ):
        cat_lbl, would, why = 'low_risk_candidate', True, f'{risk_level} 低风险常规沟通且策略与工作时间均允许，具备未来自动回复候选资格（当前仅模拟，绝不发送）'
    else:
        cat_lbl, would, why = 'policy_disallowed', False, '联系人或群聊策略未开放自动候选评估'

    if auto_reply_candidate is not None:
        would = bool(auto_reply_candidate)
    need_llm_est = eff_allow_draft and decision_status in ('SUGGEST_REPLY', 'DRAFT_RECOMMENDED', 'MANUAL_REVIEW', 'URGENT_MANUAL') and risk_level != 'R4'
    return {
        'enabled': True,
        'shadow_category': cat_lbl,
        'would_auto_reply_in_future': would,
        'real_send_executed': False,  # HARD INVARIANT!
        'policy_sources': policy.get('policy_sources') or ['global'],
        'expected_wait_sec': wait_sec if decision_status == 'WAIT_MORE_MESSAGES' else 0,
        'revoked_by_human': bool(already_replied or takeover),
        'needs_draft': eff_allow_draft,
        'estimated_model_call_needed': need_llm_est,
        'estimated_model_call_saved': (not need_llm_est),
        'reason': why,
    }


def blocking_sync_batch(db, rid, cols, state_col):
    # Only the explicitly isolated initial history boundary is outside live sync.
    isolated = '0'
    if {'is_initial_sync','history_isolated','integrity_status'} <= cols:
        isolated = (f"{state_col}='partial_gap' AND is_initial_sync=1 AND history_isolated=1 "
                    "AND integrity_status='initial_boundary_unverified'")
    incomplete = f"coalesce({state_col},'') NOT IN ('completed','history_isolated','superseded')"
    if 'integrity_status' in cols:
        incomplete += f" OR ({state_col}='completed' AND coalesce(integrity_status,'')!='complete_verified')"
    return db.execute(f'''SELECT id,{state_col} FROM session_sync_batches WHERE room_id=?
        AND ({incomplete}) AND NOT coalesce(({isolated}),0) LIMIT 1''', (rid,)).fetchone()


def decide_for_room(
    db, room_id, *, target_event_ids=None, now_ts=None, enforce_wait_window=False,
    batch_received_at=None, preview_only_reason=None, transport_fn=None,
    persist=True, force_recompute=False, actor='system', replay_mode=False,
):
    """P0-01..P1-04: Unified entry point to evaluate a room's latest incoming batch (or explicit target_event_ids).
    - Idempotent across repeated calls (same digest -> reuses existing valid decision without duplicating queue items!).
    - Cross-process lease protected when `persist=True` (2 OS processes -> strictly 1 valid decision!).
    - Handles preview-only tasks (`WAIT_FULL_CONTENT`), historical backfill (`RECORD_ONLY`), burst wait (`WAIT_MORE_MESSAGES`),
      self replies (`ALREADY_REPLIED`), manual takeover (`MANUAL_TAKEOVER`), cancellations (`CANCELLED`),
      group addressing, bots/loops, work hours, 3-tier policies, and shadow-run evaluation."""
    if not _is_query_only(db):
        install_decision_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    rid = int(room_id)

    c_row = db.execute(
        "SELECT id, title, kind, platform, account_id, coalesce(identity_status,'confirmed') FROM conversations WHERE id=?",
        (rid,),
    ).fetchone()
    if not c_row:
        return {'ok': False, 'error_code': 'room_not_found', 'error': f'会话 #{rid} 不存在'}
    room_info = {
        'room_id': int(c_row[0]), 'title': str(c_row[1] or ''), 'kind': str(c_row[2] or 'unknown'),
        'platform': str(c_row[3] or DEFAULT_PLATFORM), 'account_id': str(c_row[4] or DEFAULT_ACCOUNT),
        'identity_status': str(c_row[5] or 'confirmed'),
    }

    # Check sync gaps & incomplete sync batches for this room (P1-02 Build 4029: distinguish historical vs current tail gaps!)
    sync_gaps = {'active_gaps': 0, 'historical_gaps': 0, 'pending_batches': 0, 'incomplete_sync_batch': False}
    try:
        import personal_rules as _dm_pr
        import group_rules as _gr_pr
        _r_auth = _dm_pr.get(db, rid) or _gr_pr.get(db, rid)
        _auth_cutoff = (float(_r_auth['changed']) - 5.0) if (_r_auth and _r_auth.get('changed')) else None
        mx_pos_row = db.execute("SELECT max(position) FROM context_events WHERE room=?", (rid,)).fetchone()
        mx_pos_cur = int(mx_pos_row[0]) if (mx_pos_row and mx_pos_row[0] is not None) else None
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_gaps'").fetchone():
            for gst, st_at, lt_pos in db.execute(
                "SELECT state, started_at, last_trusted_position FROM sync_gaps WHERE room=? AND state NOT IN ('resolved')",
                (rid,),
            ).fetchall():
                age_g = (ts - float(st_at)) if st_at else 0.0
                is_pre_auth_hist = bool(_auth_cutoff is not None and st_at is not None and float(st_at) < _auth_cutoff)
                is_old_hist_gap = is_pre_auth_hist or bool(
                    gst in ('needs_recheck', 'unverified')
                    and age_g > 3600.0
                    and lt_pos is not None and mx_pos_cur is not None and int(lt_pos) < int(mx_pos_cur) - 3
                )
                if is_old_hist_gap:
                    sync_gaps['historical_gaps'] += 1
                else:
                    sync_gaps['active_gaps'] += 1
        if db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name='pending_work'").fetchone():
            if _auth_cutoff is not None:
                sync_gaps['pending_batches'] = int(db.execute(
                    "SELECT count(*) FROM pending_work WHERE room=? AND (first_seen IS NULL OR coalesce(unixepoch(first_seen), 0) >= ?)",
                    (rid, _auth_cutoff),
                ).fetchone()[0] or 0)
            else:
                sync_gaps['pending_batches'] = int(db.execute("SELECT count(*) FROM pending_work WHERE room=?", (rid,)).fetchone()[0] or 0)
        elif db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending'").fetchone():
            sync_gaps['pending_batches'] = int(db.execute("SELECT count(*) FROM pending WHERE room=?", (rid,)).fetchone()[0] or 0)
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_batches'").fetchone():
            sb_cols = {r[1] for r in db.execute("PRAGMA table_info(session_sync_batches)").fetchall()}
            st_col = 'batch_state' if 'batch_state' in sb_cols else ('status' if 'status' in sb_cols else None)
            if st_col and 'room_id' in sb_cols:
                _inc_b = bool(blocking_sync_batch(db,rid,sb_cols,st_col))
                if _inc_b and _auth_cutoff is not None:
                    import auto_sync as _as_pr
                    _ib, _ib_info = _as_pr.has_incomplete_batch(db, rid)
                    if (not _ib) or (_ib_info and _ib_info.get('last_incoming_at') is not None and float(_ib_info['last_incoming_at']) < _auth_cutoff):
                        _inc_b = False
                sync_gaps['incomplete_sync_batch'] = _inc_b
    except sqlite3.Error:
        sync_gaps['active_gaps'] += 1

    # Preview-only path (P0-12 & Scenario A19): ONLY preview exists without full message body!
    if preview_only_reason:
        policy = resolve_effective_policy(db, room_id=rid, room_kind=room_info['kind'], platform=room_info['platform'], account_id=room_info['account_id'])
        dec_key = hashlib.sha256(f"prev|{rid}|{preview_only_reason}".encode('utf-8')).hexdigest()[:24]
        out_prev = {
            'ok': True, 'room_id': rid, 'person_id': None, 'decision_key': dec_key,
            'trigger_event_ids': [], 'primary_msg_type': 'unclear', 'msg_types': ['unclear'], 'intents': ['unclear'],
            'decision_status': 'WAIT_FULL_CONTENT', 'decision_status_label': DECISION_STATUSES['WAIT_FULL_CONTENT'],
            'priority_level': 'P2', 'risk_level': 'R2',
            'is_important': False, 'has_work_item': False, 'needs_reply': False,
            'allow_draft': False, 'require_manual_review': True,
            'auto_reply_candidate': False, 'auto_reply_allowed': False, 'allow_cloud_analysis': False,
            'suggested_action_time': 'after_full_sync', 'deadline_text': '', 'deadline_trusted': None, 'deadline_uncertain': False,
            'policy_id': ','.join(policy.get('policy_sources') or ['global']),
            'explanation_zh': f'当前仅取得会话预览（{preview_only_reason}），尚未获取完整消息正文，等待完整内容同步后再分析。',
            'suggested_next_step': '等待后台空闲补录或打开钉钉会话同步完整正文。',
            'risks': [{'risk_code': 'preview_only_incomplete', 'risk_level': 'R2', 'reason_zh': '仅有预览无完整正文', 'source_kind': 'local_rule'}],
            'policy_version': policy['policy_version_digest'], 'decision_layer': 'layer1_local_rule', 'confidence': 0.9,
            'shadow_result': _build_shadow_evaluation('WAIT_FULL_CONTENT', 'R2', 'P2', policy, {}, {}, None, False, 0),
        }
        if persist and not _is_query_only(db):
            return _persist_decision(db, room_info, None, [], out_prev, policy, is_preview_only=True, is_history_backfill=False, wait_info={}, ts=ts, force_recompute=force_recompute, actor=actor)
        return out_prev

    room_events = _fetch_room_context_events(db, rid, limit=200 if replay_mode else 30)
    # P1-02: Fetch baseline_event_id so pre-baseline historical messages are NEVER merged into live trigger batches!
    base_eid = None
    if not replay_mode:
        try:
            b_row = db.execute("SELECT baseline_event_id FROM decision_checkpoints WHERE job_name='bg_decision_scan'").fetchone()
            if b_row and b_row[0] is not None and int(b_row[0]) > 0:
                base_eid = int(b_row[0])
        except sqlite3.Error:
            pass
    batch_info = _group_latest_peer_batch(
        room_events, target_event_ids=target_event_ids, baseline_event_id=base_eid,
        db=db, room_id=rid, room_kind=room_info['kind'], now_ts=ts,
    )
    if replay_mode:
        batch_info['already_replied'] = False
        batch_info['is_history_backfill'] = False
        batch_info['self_reply_ambiguous'] = False
    evs = batch_info['events']
    bg_evs = batch_info.get('background_events') or []
    if not evs:
        return {'ok': True, 'skipped': True, 'reason': 'no_events_in_room', 'room_id': rid}

    # P0-04: Unconfirmed / ambiguous self reply (DM multi-matter OR group) -> preserve ALL open work items!
    if batch_info.get('self_reply_ambiguous'):
        return {
            'ok': True, 'skipped': True, 'reason': 'self_reply_target_ambiguous_preserving_open_items',
            'room_id': rid, 'decision_status': 'RECORD_ONLY',
            'preserved_open_decisions': True,
            'trigger_event_ids': [int(x['event_id']) for x in evs],
            'shadow_result': {
                'enabled': True, 'shadow_category': 'ambiguous_target_preserved',
                'would_auto_reply_in_future': False, 'real_send_executed': False,
                'reason': '本人回复对象不明确，已保留原未决事项不误关',
            },
        }

    pid = batch_info['speaker_person_id']
    prof = ME.get_person_profile(db, pid, sync=False) if pid is not None else None
    policy = resolve_effective_policy(
        db, room_id=rid, person_id=pid,
        category=('机器人' if (prof and prof.get('is_bot')) else (prof or {}).get('category')),
        room_kind=room_info['kind'], platform=room_info['platform'], account_id=room_info['account_id'],
    )

    # Apply active person/room feedback tweaks (NEVER weakens mandatory R3/R4 risk rules!)
    if pid is not None or rid is not None:
        try:
            fb_rows = db.execute(
                "SELECT feedback_type, payload_json FROM decision_feedback WHERE active=1 AND (person_id=? OR room_id=?) ORDER BY id ASC",
                (pid if pid is not None else -1, rid),
            ).fetchall()
            for ftype, fpay in fb_rows:
                if ftype == 'prioritize_person':
                    policy['priority_boost'] = max(1, int(policy.get('priority_boost', 0)) + 1)
                elif ftype == 'exclude_from_auto_candidate':
                    policy['enable_shadow_candidate_eval'] = False
                elif ftype == 'always_manual_topic':
                    policy['force_manual_review'] = True
                elif ftype == 'group_mention_only' and room_info['kind'] == 'group':
                    policy['group_only_when_addressed'] = True
                elif ftype == 'mute_msg_type':
                    try:
                        mt = (json.loads(fpay or '{}')).get('msg_type')
                        if mt:
                            policy.setdefault('muted_msg_types', []).append(mt)
                    except ValueError:
                        pass
        except sqlite3.Error:
            pass

    trig_ids = [e['event_id'] for e in evs]
    takeover = None if replay_mode else get_active_takeover(db, room_id=rid, person_id=pid, now_ts=ts)
    state_salt = f"{policy['policy_version_digest']}|ar={int(batch_info['already_replied'])}|hb={int(batch_info['is_history_backfill'])}|tk={int(takeover['takeover_id']) if takeover else 0}"
    if room_info.get('kind')=='group':
        address=_detect_group_addressing(db,rid,evs,policy)
        state_salt+='|group='+address['kind']
    trig_digest = _compute_batch_digest(evs, state_salt)
    batch_key = hashlib.sha256(f"b|{rid}|{pid}|{trig_ids[0]}..{trig_ids[-1]}".encode('utf-8')).hexdigest()[:24]
    dec_key = hashlib.sha256(f"d|{rid}|{pid}|{trig_ids}|{policy['policy_version_digest']}".encode('utf-8')).hexdigest()[:24]

    # Fast-path idempotency check BEFORE acquiring lease (including P1-01 zero-write hit while still waiting!)
    if persist and not force_recompute and not _is_query_only(db):
        ex_row = db.execute(
            """SELECT d.id, d.decision_status, d.priority_level, d.risk_level, d.explanation_zh,
                      d.suggested_next_step, d.auto_reply_candidate, d.auto_reply_allowed,
                      d.shadow_result_json, b.wait_until_at
               FROM message_decisions d
               LEFT JOIN decision_batches b ON b.id=d.batch_id
               WHERE d.decision_key=? AND d.trigger_version_digest=? AND d.validity_state='valid'
               ORDER BY d.id DESC LIMIT 1""",
            (dec_key, trig_digest),
        ).fetchone()
        if ex_row:
            still_valid_wait = (ex_row[1] == 'WAIT_MORE_MESSAGES' and ex_row[9] is not None and ts < float(ex_row[9]))
            if (not enforce_wait_window) or still_valid_wait or (ex_row[1] != 'WAIT_MORE_MESSAGES'):
                return {
                    'ok': True, 'idempotent_hit': True, 'decision_id': int(ex_row[0]), 'room_id': rid, 'person_id': pid,
                    'decision_key': dec_key, 'trigger_event_ids': trig_ids,
                    'decision_status': ex_row[1], 'decision_status_label': DECISION_STATUSES.get(ex_row[1], ex_row[1]),
                    'priority_level': ex_row[2], 'risk_level': ex_row[3],
                    'explanation_zh': ex_row[4], 'suggested_next_step': ex_row[5],
                    'auto_reply_candidate': bool(ex_row[6]), 'auto_reply_allowed': False,
                    'shadow_result': json.loads(ex_row[8] or '{}'),
                }

    # Acquire cross-process lease so 2 OS processes processing the same message produce STRICTLY 1 decision!
    lease_key = f"dec:{rid}:{trig_ids[-1]}"
    lease_owner = None
    if persist and not _is_query_only(db):
        ok_l, lease_owner = _acquire_decision_lease(db, lease_key)
        if not ok_l:
            return {'ok': True, 'duplicate_blocked': True, 'reason': 'concurrent_decision_in_flight', 'room_id': rid, 'trigger_event_ids': trig_ids}

    try:
        prior_history = bg_evs
        cls_res = classify_message_batch(db, rid, evs, room_kind=room_info['kind'], person_profile=prof, recent_history=prior_history, policy=policy)
        risk_res = evaluate_risks(db, rid, evs, cls_res, room_info=room_info, person_profile=prof, sync_gaps=sync_gaps)
        prio_res = evaluate_priority(db, rid, evs, cls_res, risk_res, person_profile=prof, recent_history=prior_history, policy=policy, now_ts=ts)
        bot_loop = _detect_bot_or_loop_risk(evs, prior_history)
        wh_state = evaluate_work_hours_state(policy, now_ts=ts)
        dtxt, dtrusted, duncert = _extract_deadline_info(evs)

        primary = cls_res['primary_msg_type']
        types = set(cls_res['msg_types'])
        r_lvl = risk_res['risk_level']
        p_lvl = prio_res['priority_level']
        grp = cls_res.get('group_addressing')
        risks_list = list(risk_res['risks'])

        if bot_loop['loop_risk']:
            risks_list.append({'risk_code': 'conversation_loop_risk', 'risk_level': 'R2', 'reason_zh': '检测到高频重复或连续互相确认循环风险，已拦截自动回复候选', 'source_kind': 'local_rule'})
            if RISK_RANK[r_lvl] < RISK_RANK['R2']:
                r_lvl = 'R2'

        # Burst wait calculation (P0-06)
        wait_sec = float(policy.get('burst_wait_sec', 5))
        if cls_res.get('is_incomplete_fragment'):
            wait_sec += float(policy.get('burst_incomplete_extend_sec', 5))
        max_wait = float(policy.get('burst_max_wait_sec', 30))
        wait_sec = min(wait_sec, max_wait)
        wait_info = {'wait_sec': wait_sec, 'max_wait_sec': max_wait, 'wait_started_at': None, 'wait_until_at': None}

        # Check if still inside live burst wait window (NEVER for backfill, self-replied, takeover, P0/R3/R4 urgent alerts, or bots/system!)
        # P0-03 (Build 4024): Strictly scope waiting batch lookup by (room_id, speaker) so Speaker A's timer NEVER leaks to Speaker B!
        in_burst_wait = False
        cur_sp_aid = batch_info.get('speaker_author_id')
        if enforce_wait_window and not batch_info['is_history_backfill'] and not batch_info['already_replied'] and not takeover:
            if primary not in ('system_message', 'bot_notice', 'cancellation') and r_lvl not in ('R3', 'R4') and p_lvl != 'P0':
                if pid is not None:
                    ex_b = db.execute(
                        "SELECT id, wait_started_at, wait_until_at, last_event_id, event_ids_json FROM decision_batches "
                        "WHERE room_id=? AND person_id=? AND batch_state='waiting' ORDER BY id DESC LIMIT 1",
                        (rid, int(pid)),
                    ).fetchone()
                elif cur_sp_aid is not None:
                    ex_b = db.execute(
                        "SELECT id, wait_started_at, wait_until_at, last_event_id, event_ids_json FROM decision_batches "
                        "WHERE room_id=? AND person_id IS NULL AND speaker_identity_id=? AND batch_state='waiting' ORDER BY id DESC LIMIT 1",
                        (rid, int(cur_sp_aid)),
                    ).fetchone()
                else:
                    ex_b = None
                rec_at = float(batch_received_at) if batch_received_at is not None else ts
                if ex_b and ex_b[1] is not None:
                    w_start = float(ex_b[1])
                    # Extend wait on new message from SAME speaker up to hard max_wait cap!
                    if int(ex_b[3] or 0) != int(trig_ids[-1]):
                        w_until = min(w_start + max_wait, ts + wait_sec)
                    else:
                        w_until = float(ex_b[2] or (w_start + wait_sec))
                else:
                    w_start = rec_at
                    w_until = min(w_start + max_wait, rec_at + wait_sec)
                wait_info.update({'wait_started_at': w_start, 'wait_until_at': w_until})
                # Do NOT treat ancient messages (> 3600s old) as fresh wait timers after restart!
                if (ts - w_start) < 3600.0 and ts < w_until:
                    in_burst_wait = True

        # ── Determine Final Decision Status & Decoupled Dimension Flags (P0-03) ──
        # Precedence: History Backfill / System / Bot / Cancellation / Already Replied / Mandatory R4 / Takeover / Burst Wait / Group / Business
        decision_layer = 'layer1_local_rule'
        has_work = bool(types & {'business_request', 'work_assignment', 'progress_followup', 'business_change', 'meeting_invite', 'complaint_negative', 'financial_request', 'contract_legal'})
        is_important = bool(prio_res['is_important'] or r_lvl in ('R3', 'R4'))
        needs_reply = False
        allow_draft = False
        import personal_rules as dm
        import group_rules as gr
        grp_rule = gr.get(db, rid) if room_info['kind'] == 'group' else None
        grp_all_auto = bool(grp_rule and grp_rule['mode'] == 'all_auto')
        grp_any_auto = bool(grp_rule and grp_rule['mode'] in ('at_auto', 'all_auto'))
        dialogue = bool((room_info['kind']=='direct' and pid and dm.expanded(db,rid,pid,trig_ids)) or grp_any_auto)
        discussion = (dialogue and r_lvl=='R2' and bool(risks_list) and not policy.get('force_manual_review')
                      and all(r['risk_level']=='R2' and r['risk_code'] in dm.DISCUSSION for r in risks_list))
        req_manual = ((r_lvl in ('R2', 'R3', 'R4') and not discussion) or bool(policy.get('force_manual_review')))
        suggested_time = wh_state['suggested_action_time']
        expl_parts = []
        next_step = ''

        if batch_info['is_history_backfill']:
            d_status = 'RECORD_ONLY'
            p_lvl = 'P3'; is_important = False; needs_reply = False; allow_draft = False; req_manual = False
            expl_parts.append('该批消息属于历史向上补录记录，仅作为历史背景保存，不触发实时待回复任务。')
            next_step = '仅归档为历史背景，无需实时回复。'
        elif primary == 'system_message':
            d_status = 'NO_REPLY_NEEDED'
            p_lvl = 'P3'; is_important = False; needs_reply = False; allow_draft = False; req_manual = False
            expl_parts.append('系统消息或撤回提示，禁止当作正常业务消息回复。')
            next_step = '无需处理。'
        elif primary == 'bot_notice' or policy.get('record_only'):
            if bot_loop['bot_streaming']:
                d_status = 'WAIT_FULL_CONTENT'
                expl_parts.append('机器人消息仍在流式更新中，待最终内容稳定后再记录分析。')
                next_step = '等待机器人输出完成。'
            else:
                d_status = 'RECORD_ONLY'
                p_lvl = 'P3'; needs_reply = False; allow_draft = False; req_manual = False
                expl_parts.append('机器人通知消息，默认仅记录与展示，不进入自动回复候选。')
                next_step = '仅查看记录，无需回复机器人。'
        elif batch_info['already_replied']:
            d_status = 'ALREADY_REPLIED'
            needs_reply = False; allow_draft = False; req_manual = False
            expl_parts.append('本人已经回复该会话最新消息，停止等待并取消旧回复建议。')
            next_step = '无需重复回复；如存在未闭环待办请继续跟进。'
        elif r_lvl == 'R4':
            d_status = 'BLOCKED_HIGH_RISK'
            needs_reply = True; allow_draft = False; req_manual = True; is_important = True
            expl_parts.append('；'.join(rk['reason_zh'] for rk in risks_list if rk['risk_level'] == 'R4'))
            next_step = '高风险敏感/资金/注入事项，严禁自动处理或默认上云，请本人亲自核实处理。'
        elif takeover:
            d_status = 'MANUAL_TAKEOVER'
            needs_reply = False; allow_draft = False; req_manual = True
            expl_parts.append(f"本人已手动接管该会话/联系人（模式：{takeover['mode']}，原因：{takeover['reason']}），接管期间继续保存消息但不主动生成建议。")
            next_step = '当前由本人亲自处理。'
        elif 'cancellation' in types:
            d_status = 'CANCELLED'
            needs_reply = False; allow_draft = True; req_manual = True
            expl_parts.append('对方明确提出取消原订单或需求，原处理建议已失效，避免继续按旧要求执行。')
            next_step = '核实并关闭关联待办事项，必要时简短回复确认取消。'
        elif in_burst_wait:
            d_status = 'WAIT_MORE_MESSAGES'
            needs_reply = False; allow_draft = False
            expl_parts.append(f'对方连续发送 {len(evs)} 条消息且可能尚未说完，正在智能等待（约 {int(wait_sec)} 秒，上限 {int(max_wait)} 秒）。')
            next_step = '等待对方说完后统一分析，避免拆成多条零碎回复。'
        elif grp and grp['kind']=='mention_needs_review':
            d_status='MANUAL_REVIEW'
            needs_reply=True; allow_draft=False; req_manual=True; is_important=True
            expl_parts.append(grp['reason'])
            next_step='打开群聊核对原文，本次不提交云端。'
        elif grp and not grp['addressed_to_self'] and not (grp_all_auto and grp['kind'] == 'group_general_discussion'):
            if grp['kind'] == 'related_self_work_item':
                d_status = 'MANUAL_REVIEW'
                needs_reply = False; allow_draft = False; req_manual = True; is_important = True
                expl_parts.append(grp['reason'] + '。')
                next_step = '关注群内关联进展，由本人决定是否介入。'
            elif grp['kind'] == 'mention_all' and (p_lvl in ('P0', 'P1') or 'work_assignment' in types):
                d_status = 'RECORD_ONLY'
                is_important = True; needs_reply = False; allow_draft = False; req_manual = False
                expl_parts.append('@全体成员的重要通知或安排，提醒本人知晓，默认不主动群内回复。')
                next_step = '查看通知内容，如有需要再手动回复。'
            else:
                d_status = 'NO_REPLY_NEEDED'
                needs_reply = False; allow_draft = False; req_manual = False
                expl_parts.append(grp['reason'] + '。')
                next_step = '默认不介入群聊。'
        elif primary in ('ack_simple', 'closing') and not (types & {'general_inquiry', 'business_request', 'work_assignment', 'progress_followup', 'business_change', 'meeting_invite', 'complaint_negative', 'financial_request', 'contract_legal'}):
            d_status = 'NO_REPLY_NEEDED'
            needs_reply = False; allow_draft = False; req_manual = False
            expl_parts.append('对方仅发送简短确认或结束语，当前对话已自然结束，建议无需回复。')
            next_step = '无需回复。'
        elif primary == 'gratitude' and len(types) == 1:
            d_status = 'NO_REPLY_NEEDED'
            needs_reply = False; allow_draft = False; req_manual = False
            expl_parts.append('对方仅表示感谢且未提出新诉求，默认无需继续回复。')
            next_step = '无需回复，如有礼节需要可自行简短回应。'
        elif primary == 'info_notice' and len(types) == 1:
            d_status = 'RECORD_ONLY'
            is_important = True; needs_reply = False; allow_draft = False; req_manual = False
            expl_parts.append('信息通知类消息，建议仅记录知晓，无需回复。')
            next_step = '已知晓并留档。'
        elif primary == 'casual_chat' and len(types) == 1 and not dialogue and not policy.get('casual_chat_reply', False):
            d_status = 'NO_REPLY_NEEDED'
            needs_reply = False; allow_draft = False; req_manual = False
            expl_parts.append('普通闲聊消息，根据当前联系人策略默认不触发工作待回复提醒。')
            next_step = '可稍后查看。'
        elif primary in (policy.get('muted_msg_types') or []) and r_lvl in ('R0', 'R1'):
            d_status = 'NO_REPLY_NEEDED'
            needs_reply = False; allow_draft = False; req_manual = False
            expl_parts.append(f'用户已对「{MESSAGE_TYPES.get(primary, primary)}」类低风险消息设置免提醒。')
            next_step = '按用户偏好免提醒。'
        elif not policy.get('enable_analysis', True) or not policy.get('enable_reply_reminder', True):
            d_status = 'RECORD_ONLY'
            needs_reply = False; allow_draft = False
            expl_parts.append('当前联系人或会话已关闭自动回复提醒策略，仅保存记录。')
            next_step = '按策略仅记录。'
        else:
            decision_layer = 'layer2_local_context'
            needs_reply = True
            if cls_res.get('has_unreadable_attachment') and not (types & {'business_request', 'work_assignment', 'progress_followup', 'business_change'}):
                d_status = 'NEED_CLARIFICATION'
                allow_draft = True; req_manual = True
                expl_parts.append('来信主要为无法读取内容的图片/文件/语音附件，禁止虚构内容，建议先查看附件或礼貌澄清。')
                next_step = '请在钉钉内亲自查看附件后再回复。'
            elif p_lvl == 'P0' or (r_lvl == 'R3' and ('complaint_negative' in types or p_lvl == 'P1')):
                d_status = 'URGENT_MANUAL' if p_lvl == 'P0' else 'MANUAL_REVIEW'
                allow_draft = bool(policy.get('enable_draft_suggestion', True))
                req_manual = True
                expl_parts.append('；'.join(prio_res['reasons'] + [rk['reason_zh'] for rk in risks_list[:3]]))
                next_step = '涉及高风险或紧急业务事项，请本人核实具体事实后再亲自确认回复。'
            elif discussion:
                allow_draft = bool(policy.get('enable_draft_suggestion', True))
                d_status = 'DRAFT_RECOMMENDED' if allow_draft else 'SUGGEST_REPLY'
                expl_parts.append('该私聊已授权工作对话，可澄清需求，不代为确认安排或作出承诺。')
                next_step = '仅就来信内容答复或询问缺少的信息。'
            elif primary == 'unclear' and r_lvl not in ('R3', 'R4'):
                d_status = 'NEED_CLARIFICATION'
                allow_draft = bool(policy.get('enable_draft_suggestion', True))
                req_manual = True
                expl_parts.append('来信信息不够完整或语义较模糊，建议先向对方确认具体需求。')
                next_step = '向对方澄清需求细节。'
            elif r_lvl in ('R2', 'R3') or req_manual:
                d_status = 'MANUAL_REVIEW'
                allow_draft = bool(policy.get('enable_draft_suggestion', True))
                req_manual = True
                expl_parts.append('；'.join(prio_res['reasons'] + [rk['reason_zh'] for rk in risks_list[:3]]))
                next_step = '请先核实相关业务进度、价格或时间安排后再回复对方。'
            else:
                d_status = 'DRAFT_RECOMMENDED' if policy.get('enable_draft_suggestion', True) else 'SUGGEST_REPLY'
                allow_draft = bool(policy.get('enable_draft_suggestion', True))
                req_manual = False
                expl_parts.append(f"识别为「{MESSAGE_TYPES.get(primary, primary)}」，低风险（{r_lvl}）且上下文清晰，建议回复。")
                next_step = '可一键生成回复草稿并确认后发送。'

            # P1-04: Unified work-hours, draft permission & candidate eligibility (NEVER lowers risk_level!)
            if not wh_state['in_work_hours'] and p_lvl not in ('P0',) and r_lvl not in ('R4',):
                wh_m = wh_state['mode']
                if wh_m in ('record_only_defer', 'queue_for_work_hours', 'urgent_only', 'pause_drafts'):
                    expl_parts.append(wh_state['reason'] + '。')
                    allow_draft = False
                    if d_status == 'DRAFT_RECOMMENDED':
                        d_status = 'SUGGEST_REPLY'
                    next_step = f"已按工作时间/免打扰策略（{wh_m}）暂停草稿并延后至 {suggested_time} 统一处理。"

        # P0-01 & P0-02 (Build 4026): Evaluate explicit 9-state live eligibility on the latest event in `evs`!
        ttl_sec = float(policy.get('auto_reply_ttl_sec', 300))
        live_elig = assess_message_live_eligibility(
            evs[-1], db=db, room_id=rid, room_events=room_events,
            baseline_event_id=(None if replay_mode else base_eid),
            now_ts=ts, ttl_sec=ttl_sec,
        ) if (not replay_mode and not batch_info['already_replied']) else {
            'status': 'LIVE_CONFIRMED', 'status_label': LIVE_ELIGIBILITY_STATUSES['LIVE_CONFIRMED'],
            'save_eligible': True, 'context_eligible': True, 'todo_eligible': True,
            'auto_send_eligible': True, 'is_history_like': False, 'age_sec': 0.0,
            'ttl_sec': int(ttl_sec), 'reason_zh': '回放或已回复场景', 'time_evidence': {},
        }
        if live_elig['is_history_like']:
            batch_info['is_history_backfill'] = True

        # Hard consistency invariant: DRAFT_RECOMMENDED MUST have allow_draft=True!
        if d_status == 'DRAFT_RECOMMENDED' and not allow_draft:
            d_status = 'SUGGEST_REPLY'

        # P0-02 (Build 4026): Separate historical/stale/uncertain items from real-time auto-reply candidates!
        # - STALE_MESSAGE stays eligible as a manual todo/draft suggestion, but NEVER receives `auto_reply_candidate=True`!
        # - HISTORY_CONFIRMED / HISTORY_BACKFILL / FIRST_CAPTURE / POSITION_UNCERTAIN -> RECORD_ONLY, zero auto candidate!
        if live_elig['status'] == 'STALE_MESSAGE' and d_status in ('DRAFT_RECOMMENDED', 'SUGGEST_REPLY'):
            expl_parts.append(live_elig['reason_zh'] + '。')
        elif live_elig['status'] in ('HISTORY_CONFIRMED', 'HISTORY_BACKFILL', 'FIRST_CAPTURE', 'POSITION_UNCERTAIN') and not batch_info['already_replied']:
            d_status = 'RECORD_ONLY'
            p_lvl = 'P3'; is_important = False; needs_reply = False; allow_draft = False; req_manual = False
            expl_parts = [live_elig['reason_zh'] + '。']
            next_step = '仅归档为历史背景，不触发实时回复。'

        # P1-04 & P0-02: Unified candidate eligibility — requires LIVE_CONFIRMED, low risk, allow_draft=True, AND in_work_hours=True!
        auto_cand = bool(
            live_elig['auto_send_eligible']
            and (r_lvl in ('R0', 'R1') or discussion)
            and d_status in ('SUGGEST_REPLY', 'DRAFT_RECOMMENDED')
            and allow_draft
            and wh_state['in_work_hours']
            and not req_manual
            and not batch_info['already_replied']
            and not takeover
            and not bot_loop['loop_risk']
            and policy.get('enable_shadow_candidate_eval', True)
            and (grp is None or grp.get('addressed_to_self'))
        )

        # Build concise explanation
        explanation_zh = ' '.join(x for x in expl_parts if x).strip() or f'综合判断为 {DECISION_STATUSES.get(d_status, d_status)}'
        shadow_res = _build_shadow_evaluation(
            d_status, r_lvl, p_lvl, policy, cls_res, risk_res, takeover, batch_info['already_replied'], wait_sec,
            allow_draft=allow_draft, auto_reply_candidate=auto_cand, work_hours_state=wh_state,
        )

        dec_obj = {
            'ok': True,
            'room_id': rid,
            'person_id': pid,
            'speaker_identity_id': batch_info['speaker_author_id'],
            'batch_key': batch_key,
            'decision_key': dec_key,
            'trigger_event_ids': trig_ids,
            'background_event_ids': [int(x['event_id']) for x in bg_evs],
            'trigger_version_digest': trig_digest,
            'primary_msg_type': primary,
            'primary_msg_type_label': MESSAGE_TYPES.get(primary, primary),
            'msg_types': cls_res['msg_types'],
            'intents': cls_res['intents'],
            'decision_status': d_status,
            'decision_status_label': DECISION_STATUSES.get(d_status, d_status),
            'priority_level': p_lvl,
            'priority_label': PRIORITY_LABELS.get(p_lvl, p_lvl),
            'risk_level': r_lvl,
            'risk_label': RISK_LABELS.get(r_lvl, r_lvl),
            'is_important': is_important,
            'has_work_item': has_work,
            'needs_reply': needs_reply,
            'allow_draft': allow_draft,
            'require_manual_review': req_manual,
            'auto_reply_candidate': auto_cand,
            'auto_reply_allowed': False,  # HARD INVARIANT!
            'allow_cloud_analysis': bool(risk_res['allow_cloud_analysis']) and not (grp and grp['kind']=='mention_needs_review'),
            'suggested_action_time': suggested_time,
            'deadline_text': dtxt,
            'deadline_trusted': dtrusted,
            'deadline_uncertain': duncert,
            'policy_id': ','.join(policy.get('policy_sources') or ['global']),
            'policy_version': policy['policy_version_digest'],
            'confidence': 0.92 if decision_layer == 'layer1_local_rule' else (0.78 if r_lvl in ('R0', 'R1') else 0.72),
            'explanation_zh': explanation_zh,
            'suggested_next_step': next_step,
            'risks': risks_list,
            'group_addressing': grp,
            'work_hours_state': wh_state,
            'bot_loop': bot_loop,
            'live_eligibility': live_elig,
            'shadow_result': shadow_res,
            'decision_layer': decision_layer,
            'replied_target_person_ids': sorted(batch_info.get('replied_target_person_ids') or []),
            'replied_target_author_ids': sorted(batch_info.get('replied_target_author_ids') or []),
            'replied_target_decision_ids': sorted(batch_info.get('replied_target_decision_ids') or []),
            'evidence_summary': {
                'event_ids': trig_ids,
                'background_event_ids': [int(x['event_id']) for x in bg_evs],
                'room_kind': room_info['kind'],
                'batch_size': len(evs),
                'priority_reasons': prio_res['reasons'],
                'risk_codes': [rk['risk_code'] for rk in risks_list],
                'group_addressing_kind': (grp or {}).get('kind'),
            },
        }

        # Optional Layer-3 LLM semantic refinement (ONLY when caller passes mock transport_fn or explicitly enabled!)
        if transport_fn is not None or policy.get('cloud_semantic_decision_enabled', False):
            l3 = evaluate_semantic_decision_with_llm(
                {'room_id': rid, 'person_id': pid, 'event_ids': trig_ids, 'msg_types': cls_res['msg_types']},
                dec_obj, transport_fn=transport_fn, allow_cloud=False,
            )
            dec_obj = l3['decision']
            dec_obj['llm_layer_meta'] = {'used_llm': l3['used_llm'], 'reason': l3['reason']}

        if persist and not _is_query_only(db):
            return _persist_decision(
                db, room_info, pid, evs, dec_obj, policy,
                is_preview_only=False, is_history_backfill=batch_info['is_history_backfill'],
                wait_info=wait_info, ts=ts, force_recompute=force_recompute, actor=actor,
            )
        return dec_obj
    finally:
        if lease_owner:
            _release_decision_lease(db, lease_key, lease_owner)


def _persist_decision(db, room_info, person_id, evs, dec_obj, policy, *, is_preview_only, is_history_backfill, wait_info, ts, force_recompute, actor):
    rid = room_info['room_id']
    trig_ids = dec_obj.get('trigger_event_ids') or []
    bkey = dec_obj.get('batch_key') or dec_obj['decision_key']
    bstate = 'waiting' if dec_obj['decision_status'] == 'WAIT_MORE_MESSAGES' else ('preview_only' if is_preview_only else 'decided')
    merged_hash = hashlib.sha256('\n'.join(str(e.get('body') or '') for e in evs).encode('utf-8')).hexdigest()[:20]
    cur_sp_id = dec_obj.get('speaker_identity_id')
    rep_tgt_pids = {int(x) for x in (dec_obj.get('replied_target_person_ids') or [])}
    rep_tgt_aids = {int(x) for x in (dec_obj.get('replied_target_author_ids') or [])}
    rep_tgt_dids = {int(x) for x in (dec_obj.get('replied_target_decision_ids') or [])}

    def _do():
        # Check exact idempotent match inside transaction (prevents race condition between 2 processes!)
        if not force_recompute:
            ex = db.execute(
                "SELECT id, batch_id, decision_status FROM message_decisions WHERE decision_key=? AND trigger_version_digest=? AND validity_state='valid' ORDER BY id DESC LIMIT 1",
                (dec_obj['decision_key'], dec_obj.get('trigger_version_digest', '')),
            ).fetchone()
            if ex and ex[2] == dec_obj['decision_status']:
                return int(ex[0]), int(ex[1]), True

        # P1-01 (Build 4024): If an active `WAIT_MORE_MESSAGES` batch & decision ALREADY exist for the SAME (room_id, speaker)
        # AND we are either extending the wait OR finalizing the wait into its resolved decision (NOT self-reply/cancel override),
        # UPDATE BOTH `decision_batches` AND `message_decisions` AND `decision_queue` IN PLACE -> ZERO dead row bloat!
        if dec_obj['decision_status'] not in ('ALREADY_REPLIED', 'CANCELLED'):
            if person_id is not None:
                w_row = db.execute(
                    """SELECT d.id, d.batch_id, d.decision_status, d.version_no, b.wait_started_at
                       FROM message_decisions d
                       JOIN decision_batches b ON b.id=d.batch_id
                       WHERE d.room_id=? AND d.person_id=? AND d.validity_state='valid'
                         AND d.decision_status='WAIT_MORE_MESSAGES' AND b.batch_state='waiting'
                       ORDER BY d.id DESC LIMIT 1""",
                    (rid, int(person_id)),
                ).fetchone()
            elif cur_sp_id is not None:
                w_row = db.execute(
                    """SELECT d.id, d.batch_id, d.decision_status, d.version_no, b.wait_started_at
                       FROM message_decisions d
                       JOIN decision_batches b ON b.id=d.batch_id
                       WHERE d.room_id=? AND d.person_id IS NULL AND b.speaker_identity_id=? AND d.validity_state='valid'
                         AND d.decision_status='WAIT_MORE_MESSAGES' AND b.batch_state='waiting'
                       ORDER BY d.id DESC LIMIT 1""",
                    (rid, int(cur_sp_id)),
                ).fetchone()
            else:
                w_row = None

            if w_row:
                wdid, wbid, old_wst, old_wver, old_wstart = int(w_row[0]), int(w_row[1]), w_row[2], int(w_row[3]), w_row[4]
                nv = old_wver + 1
                db.execute(
                    """UPDATE decision_batches SET
                           event_ids_json=?, first_event_id=?, last_event_id=?, last_position=?,
                           trigger_digest=?, batch_state=?, wait_sec=?, max_wait_sec=?,
                           wait_started_at=coalesce(wait_started_at, ?), wait_until_at=?,
                           merged_body_hash=?, updated_at=CURRENT_TIMESTAMP
                       WHERE id=?""",
                    (
                        json.dumps(trig_ids), trig_ids[0] if trig_ids else None, trig_ids[-1] if trig_ids else None,
                        evs[-1].get('position') if evs else None, dec_obj.get('trigger_version_digest', ''),
                        bstate, float(wait_info.get('wait_sec', 5.0)), float(wait_info.get('max_wait_sec', 30.0)),
                        wait_info.get('wait_started_at'), wait_info.get('wait_until_at') if bstate == 'waiting' else None,
                        merged_hash, wbid,
                    ),
                )
                db.execute(
                    """UPDATE message_decisions SET
                           decision_key=?, trigger_event_ids_json=?, trigger_version_digest=?,
                           primary_msg_type=?, msg_types_json=?, intents_json=?,
                           decision_status=?, priority_level=?, risk_level=?,
                           is_important=?, has_work_item=?, needs_reply=?,
                           allow_draft=?, require_manual_review=?, auto_reply_candidate=?, auto_reply_allowed=0,
                           allow_cloud_analysis=?, suggested_action_time=?, deadline_text=?,
                           deadline_trusted=?, deadline_uncertain=?, policy_id=?, policy_version=?,
                           confidence=?, explanation_zh=?, suggested_next_step=?,
                           evidence_summary_json=?, shadow_result_json=?, decision_layer=?,
                           validity_state='valid', version_no=?, updated_at=CURRENT_TIMESTAMP
                       WHERE id=?""",
                    (
                        dec_obj['decision_key'], json.dumps(trig_ids), dec_obj.get('trigger_version_digest', ''),
                        dec_obj['primary_msg_type'], json.dumps(dec_obj['msg_types'], ensure_ascii=False),
                        json.dumps(dec_obj['intents'], ensure_ascii=False),
                        dec_obj['decision_status'], dec_obj['priority_level'], dec_obj['risk_level'],
                        1 if dec_obj['is_important'] else 0, 1 if dec_obj['has_work_item'] else 0,
                        1 if dec_obj['needs_reply'] else 0, 1 if dec_obj['allow_draft'] else 0,
                        1 if dec_obj['require_manual_review'] else 0, 1 if dec_obj['auto_reply_candidate'] else 0,
                        1 if dec_obj.get('allow_cloud_analysis', True) else 0, dec_obj['suggested_action_time'],
                        dec_obj['deadline_text'], dec_obj['deadline_trusted'], 1 if dec_obj['deadline_uncertain'] else 0,
                        dec_obj['policy_id'], dec_obj['policy_version'], float(dec_obj.get('confidence', 0.75)),
                        dec_obj['explanation_zh'], dec_obj['suggested_next_step'],
                        json.dumps(dec_obj.get('evidence_summary') or {}, ensure_ascii=False),
                        json.dumps(dec_obj.get('shadow_result') or {}, ensure_ascii=False),
                        dec_obj.get('decision_layer', 'layer2_local_context'), nv, wdid,
                    ),
                )
                db.execute("DELETE FROM decision_evidence WHERE decision_id=?", (wdid,))
                for e in evs:
                    safe_ex = ME.desensitize_for_ai(str(e.get('body') or '')[:80], enabled=True)
                    db.execute(
                        "INSERT INTO decision_evidence(decision_id, evidence_kind, room_id, event_id, summary_text) VALUES (?,?,?,?,?)",
                        (wdid, 'source_event', rid, int(e['event_id']), safe_ex),
                    )
                db.execute("DELETE FROM decision_risks WHERE decision_id=?", (wdid,))
                for rk in (dec_obj.get('risks') or []):
                    db.execute(
                        "INSERT INTO decision_risks(decision_id, risk_code, risk_level, reason_zh, source_kind) VALUES (?,?,?,?,?)",
                        (wdid, rk['risk_code'], rk['risk_level'], rk['reason_zh'], rk.get('source_kind', 'local_rule')),
                    )
                q_bucket = _queue_bucket_for_status(dec_obj['decision_status'], dec_obj['priority_level'], dec_obj['risk_level'])
                q_status = 'done' if dec_obj['decision_status'] in ('ALREADY_REPLIED', 'NO_REPLY_NEEDED', 'RECORD_ONLY', 'CANCELLED', 'EXPIRED', 'SUPERSEDED') else ('takeover' if dec_obj['decision_status'] == 'MANUAL_TAKEOVER' else 'active')
                db.execute(
                    """UPDATE decision_queue SET
                           queue_bucket=?, priority_rank=?, risk_level=?, decision_status=?,
                           wait_until_at=?, status=?, updated_at=CURRENT_TIMESTAMP
                       WHERE decision_id=?""",
                    (q_bucket, PRIORITY_RANK.get(dec_obj['priority_level'], 2), dec_obj['risk_level'], dec_obj['decision_status'],
                     wait_info.get('wait_until_at') if bstate == 'waiting' else None, q_status, wdid),
                )
                act_name = 'wait_extend' if dec_obj['decision_status'] == 'WAIT_MORE_MESSAGES' else 'wait_finalized'
                db.execute(
                    "INSERT INTO decision_history(decision_id, version_no, action, before_json, after_json, reason, actor) VALUES (?,?,?,?,?,?,?)",
                    (wdid, nv, act_name, json.dumps({'decision_status': old_wst}),
                     json.dumps({'decision_status': dec_obj['decision_status'], 'batch_size': len(evs)}),
                     'in_place_wait_update', actor),
                )
                return wdid, wbid, False

        # Upsert decision_batches
        db.execute(
            """INSERT INTO decision_batches(
                batch_key, platform, account_id, room_id, person_id, speaker_identity_id,
                event_ids_json, first_event_id, last_event_id, last_position, trigger_digest,
                batch_state, wait_sec, max_wait_sec, wait_started_at, wait_until_at,
                merged_body_hash, is_history_backfill, is_preview_only, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
            ON CONFLICT(batch_key) DO UPDATE SET
                event_ids_json=excluded.event_ids_json, last_event_id=excluded.last_event_id,
                last_position=excluded.last_position, trigger_digest=excluded.trigger_digest,
                batch_state=excluded.batch_state, wait_until_at=excluded.wait_until_at,
                updated_at=CURRENT_TIMESTAMP""",
            (
                bkey, room_info['platform'], room_info['account_id'], rid, person_id,
                cur_sp_id, json.dumps(trig_ids),
                trig_ids[0] if trig_ids else None, trig_ids[-1] if trig_ids else None,
                evs[-1].get('position') if evs else None, dec_obj.get('trigger_version_digest', ''),
                bstate, float(wait_info.get('wait_sec', 5.0)), float(wait_info.get('max_wait_sec', 30.0)),
                wait_info.get('wait_started_at'), wait_info.get('wait_until_at'),
                merged_hash, 1 if is_history_backfill else 0, 1 if is_preview_only else 0,
            ),
        )
        bid = int(db.execute("SELECT id FROM decision_batches WHERE batch_key=?", (bkey,)).fetchone()[0])

        # P0-02, P0-03 & P0-04 (Build 4025):
        # - On ALREADY_REPLIED: when specific target decision(s) were matched (`rep_tgt_dids`), close ONLY those
        #   specific decision(s) so other open matters of the SAME contact (DM or Group) or other speakers remain intact!
        # - On new peer decisions (BOTH DM and Group): keep an earlier finalized open substantive decision active
        #   and independent whenever the new message is a distinct matter (not overlap, not cancel/change/amend)!
        cur_first_pos = evs[0].get('position') if evs else None
        trig_set = set(trig_ids)
        prior_rows = db.execute(
            """SELECT d.id, d.decision_status, d.version_no, d.person_id, b.speaker_identity_id,
                      d.trigger_event_ids_json, b.last_position, d.primary_msg_type
               FROM message_decisions d
               LEFT JOIN decision_batches b ON b.id=d.batch_id
               WHERE d.room_id=? AND d.validity_state='valid'""",
            (rid,),
        ).fetchall()
        for old_did, old_st, old_ver, old_pid, old_sp_id, old_tevs_j, old_last_pos, old_pmt in prior_rows:
            if dec_obj['decision_status'] == 'ALREADY_REPLIED':
                if rep_tgt_dids:
                    if int(old_did) not in rep_tgt_dids:
                        continue
                elif room_info['kind'] == 'group':
                    same_sp_dec = (
                        (person_id is not None and old_pid is not None and int(person_id) == int(old_pid))
                        or (person_id is None and old_pid is None and cur_sp_id is not None and old_sp_id is not None and int(cur_sp_id) == int(old_sp_id))
                    )
                    targeted_hit = (
                        same_sp_dec
                        or (old_pid is not None and int(old_pid) in rep_tgt_pids)
                        or (old_sp_id is not None and int(old_sp_id) in rep_tgt_aids)
                    )
                    if not targeted_hit:
                        continue
            else:
                same_sp_dec = (
                    (person_id is not None and old_pid is not None and int(person_id) == int(old_pid))
                    or (person_id is None and old_pid is None and cur_sp_id is not None and old_sp_id is not None and int(cur_sp_id) == int(old_sp_id))
                )
                if room_info['kind'] == 'group' and not same_sp_dec:
                    continue
                old_eids = set(json.loads(old_tevs_j or '[]'))
                is_overlap = bool(old_eids & trig_set)
                is_closing_or_override = (
                    dec_obj['decision_status'] == 'CANCELLED'
                    or dec_obj['primary_msg_type'] in ('cancellation', 'business_change')
                    or old_st in ('WAIT_MORE_MESSAGES', 'WAIT_FULL_CONTENT', 'MANUAL_TAKEOVER')
                )
                if not is_overlap and not is_closing_or_override:
                    # Check if this old valid decision is an already-finalized unanswered matter distinct from `evs`!
                    if old_st not in ('ALREADY_REPLIED', 'NO_REPLY_NEEDED', 'RECORD_ONLY', 'CANCELLED', 'EXPIRED', 'SUPERSEDED'):
                        old_bodies = []
                        if old_eids:
                            ph = ','.join('?' for _ in old_eids)
                            old_bodies = [{'body': r_b[0]} for r_b in db.execute(f"SELECT body FROM events WHERE id IN ({ph})", list(old_eids)).fetchall()]
                        if old_bodies and _are_distinct_matters(old_bodies, evs):
                            continue
                    if room_info['kind'] == 'group':
                        is_consecutive_burst = (
                            cur_first_pos is not None and old_last_pos is not None
                            and int(cur_first_pos) <= int(old_last_pos) + 1
                        )
                        if not is_consecutive_burst:
                            continue
            # Protect an active draft_ready/generating inbox job on the exact same latest tail from being
            # invalidated by a background WAIT_MORE_MESSAGES re-scan when no newer message has arrived!
            if (dec_obj['decision_status'] not in ('CANCELLED', 'ALREADY_REPLIED')
                    and old_eids and trig_set and max(old_eids) >= max(trig_set)):
                try:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_jobs'").fetchone():
                        if db.execute(
                            "SELECT 1 FROM inbox_draft_jobs WHERE decision_id=? AND status IN ('generating','draft_ready') LIMIT 1",
                            (old_did,),
                        ).fetchone():
                            continue
                except Exception:
                    pass
            nv = int(old_ver) + 1
            new_inv = 'superseded' if dec_obj['decision_status'] != 'CANCELLED' else 'cancelled'
            db.execute(
                "UPDATE message_decisions SET validity_state=?, decision_status=?, invalidated_reason=?, version_no=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (new_inv, 'CANCELLED' if new_inv == 'cancelled' else 'SUPERSEDED', f'replaced_by_newer_decision:{dec_obj["decision_status"]}', nv, old_did),
            )
            db.execute(
                "UPDATE decision_queue SET status=?, decision_status=?, queue_bucket='cancelled_or_expired', updated_at=CURRENT_TIMESTAMP WHERE decision_id=?",
                (new_inv, 'CANCELLED' if new_inv == 'cancelled' else 'SUPERSEDED', old_did),
            )
            db.execute(
                "INSERT INTO decision_history(decision_id, version_no, action, before_json, after_json, reason, actor) VALUES (?,?,?,?,?,?,?)",
                (old_did, nv, new_inv, json.dumps({'decision_status': old_st}), json.dumps({'decision_status': 'SUPERSEDED'}), 'newer_batch_or_event', actor),
            )
            # Mark prior waiting batch closed
            db.execute("UPDATE decision_batches SET batch_state='superseded', updated_at=CURRENT_TIMESTAMP WHERE id IN (SELECT batch_id FROM message_decisions WHERE id=?) AND id != ?", (old_did, bid))

        # Retire any prior stale_* decisions in this room (same speaker in group, or room-wide in DM) so background
        # ticks NEVER re-process already-recomputed stale rows!
        if room_info['kind'] == 'group' and person_id is not None:
            db.execute(
                "UPDATE message_decisions SET validity_state='superseded', updated_at=CURRENT_TIMESTAMP "
                "WHERE room_id=? AND person_id=? AND validity_state IN ('stale_policy_changed','stale_event_changed','stale_takeover_expired')",
                (rid, int(person_id)),
            )
        else:
            db.execute(
                "UPDATE message_decisions SET validity_state='superseded', updated_at=CURRENT_TIMESTAMP "
                "WHERE room_id=? AND validity_state IN ('stale_policy_changed','stale_event_changed','stale_takeover_expired')",
                (rid,),
            )

        # Insert new authoritative decision (auto_reply_allowed ALWAYS 0!)
        did = int(db.execute(
            """INSERT INTO message_decisions(
                batch_id, decision_key, platform, account_id, room_id, person_id,
                trigger_event_ids_json, trigger_version_digest, primary_msg_type, msg_types_json, intents_json,
                decision_status, priority_level, risk_level, is_important, has_work_item, needs_reply,
                allow_draft, require_manual_review, auto_reply_candidate, auto_reply_allowed,
                allow_cloud_analysis, suggested_action_time, deadline_text, deadline_trusted, deadline_uncertain,
                policy_id, policy_version, confidence, explanation_zh, suggested_next_step,
                evidence_summary_json, shadow_result_json, decision_layer, validity_state, version_no
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?,?,?,?,?,?,'valid',1)""",
            (
                bid, dec_obj['decision_key'], room_info['platform'], room_info['account_id'], rid, person_id,
                json.dumps(trig_ids), dec_obj.get('trigger_version_digest', ''), dec_obj['primary_msg_type'],
                json.dumps(dec_obj['msg_types'], ensure_ascii=False), json.dumps(dec_obj['intents'], ensure_ascii=False),
                dec_obj['decision_status'], dec_obj['priority_level'], dec_obj['risk_level'],
                1 if dec_obj['is_important'] else 0, 1 if dec_obj['has_work_item'] else 0,
                1 if dec_obj['needs_reply'] else 0, 1 if dec_obj['allow_draft'] else 0,
                1 if dec_obj['require_manual_review'] else 0, 1 if dec_obj['auto_reply_candidate'] else 0,
                1 if dec_obj.get('allow_cloud_analysis', True) else 0, dec_obj['suggested_action_time'],
                dec_obj['deadline_text'], dec_obj['deadline_trusted'], 1 if dec_obj['deadline_uncertain'] else 0,
                dec_obj['policy_id'], dec_obj['policy_version'], float(dec_obj.get('confidence', 0.75)),
                dec_obj['explanation_zh'], dec_obj['suggested_next_step'],
                json.dumps(dec_obj.get('evidence_summary') or {}, ensure_ascii=False),
                json.dumps(dec_obj.get('shadow_result') or {}, ensure_ascii=False),
                dec_obj.get('decision_layer', 'layer2_local_context'),
            ),
        ).lastrowid)

        # Record structured evidence links (jump back to original events/memories/work items!)
        for e in evs:
            safe_ex = ME.desensitize_for_ai(str(e.get('body') or '')[:80], enabled=True)
            db.execute(
                "INSERT INTO decision_evidence(decision_id, evidence_kind, room_id, event_id, summary_text) VALUES (?,?,?,?,?)",
                (did, 'source_event', rid, int(e['event_id']), safe_ex),
            )
        for rk in (dec_obj.get('risks') or []):
            db.execute(
                "INSERT INTO decision_risks(decision_id, risk_code, risk_level, reason_zh, source_kind) VALUES (?,?,?,?,?)",
                (did, rk['risk_code'], rk['risk_level'], rk['reason_zh'], rk.get('source_kind', 'local_rule')),
            )

        # Insert into decision_queue
        q_bucket = _queue_bucket_for_status(dec_obj['decision_status'], dec_obj['priority_level'], dec_obj['risk_level'])
        q_status = 'done' if dec_obj['decision_status'] in ('ALREADY_REPLIED', 'NO_REPLY_NEEDED', 'RECORD_ONLY', 'CANCELLED', 'EXPIRED', 'SUPERSEDED') else ('takeover' if dec_obj['decision_status'] == 'MANUAL_TAKEOVER' else 'active')
        db.execute(
            """INSERT INTO decision_queue(decision_id, room_id, person_id, queue_bucket, priority_rank, risk_level, decision_status, wait_until_at, status, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
            (did, rid, person_id, q_bucket, PRIORITY_RANK.get(dec_obj['priority_level'], 2), dec_obj['risk_level'], dec_obj['decision_status'], wait_info.get('wait_until_at'), q_status),
        )
        db.execute(
            "INSERT INTO decision_history(decision_id, version_no, action, before_json, after_json, reason, actor) VALUES (?,1,'create','{}',?,?,?)",
            (did, json.dumps({'decision_status': dec_obj['decision_status'], 'priority_level': dec_obj['priority_level'], 'risk_level': dec_obj['risk_level']}), 'initial_decision', actor),
        )
        return did, bid, False

    did, bid, was_hit = _run_tx(db, _do)
    out = dict(dec_obj)
    out['decision_id'] = did
    out['batch_id'] = bid
    out['idempotent_hit'] = was_hit
    return out


# ── Invalidation & Self-Reply / Event-Change / Policy-Change Hooks ──

def invalidate_decisions_for_policy_change(db, room_id=None, person_id=None, reason='policy_changed'):
    install_decision_tables(db)
    if _is_query_only(db):
        return 0
    clauses, args = ["validity_state='valid'", "decision_status NOT IN ('ALREADY_REPLIED','CANCELLED','EXPIRED','SUPERSEDED')"], []
    if room_id is not None:
        clauses.append('room_id=?'); args.append(int(room_id))
    if person_id is not None:
        clauses.append('person_id=?'); args.append(int(person_id))

    def _do():
        rows = db.execute(f"SELECT id, decision_status, version_no FROM message_decisions WHERE {' AND '.join(clauses)}", args).fetchall()
        for did, old_st, ver in rows:
            nv = int(ver) + 1
            db.execute(
                "UPDATE message_decisions SET validity_state='stale_policy_changed', invalidated_reason=?, version_no=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (str(reason), nv, did),
            )
            db.execute(
                "INSERT INTO decision_history(decision_id, version_no, action, before_json, after_json, reason, actor) VALUES (?,?,?,?,?,?,?)",
                (did, nv, 'invalidate_policy', json.dumps({'decision_status': old_st}), json.dumps({'validity_state': 'stale_policy_changed'}), str(reason), 'system'),
            )
        return len(rows)

    return _run_tx(db, _do)


def reconcile_decisions_after_event_change(db, event_id, reason='event_changed', recompute=True):
    """P0-12: Re-verify/invalidate decisions whose source event was modified, recalled, deleted, or re-attributed."""
    install_decision_tables(db)
    if _is_query_only(db):
        return {'ok': False, 'affected': 0}
    eid = int(event_id)
    rows = db.execute(
        """SELECT DISTINCT d.id, d.room_id, d.decision_status, d.version_no
           FROM message_decisions d
           JOIN decision_evidence ev ON ev.decision_id=d.id
           WHERE ev.event_id=? AND d.validity_state='valid'""",
        (eid,),
    ).fetchall()
    rooms_to_recompute = set()

    def _do():
        for did, rid, old_st, ver in rows:
            nv = int(ver) + 1
            db.execute(
                "UPDATE message_decisions SET validity_state='stale_event_changed', invalidated_reason=?, version_no=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (str(reason), nv, did),
            )
            db.execute(
                "UPDATE decision_queue SET status='stale', updated_at=CURRENT_TIMESTAMP WHERE decision_id=?",
                (did,),
            )
            db.execute(
                "INSERT INTO decision_history(decision_id, version_no, action, before_json, after_json, reason, actor) VALUES (?,?,?,?,?,?,?)",
                (did, nv, 'invalidate_event_change', json.dumps({'decision_status': old_st}), json.dumps({'validity_state': 'stale_event_changed'}), str(reason), 'system'),
            )
            rooms_to_recompute.add(int(rid))

    _run_tx(db, _do)
    recomputed = []
    if recompute:
        for rid in sorted(rooms_to_recompute):
            r = decide_for_room(db, rid, force_recompute=True, actor='event_change_reconcile')
            if r.get('decision_id'):
                recomputed.append(r['decision_id'])
    return {'ok': True, 'affected': len(rows), 'recomputed_decision_ids': recomputed}


# ── User Queue Actions & Reversible Feedback (P1-02 & P1-03) ──

def update_decision_user_action(db, decision_id, action, note='', snooze_minutes=30, now_ts=None):
    """Handle inbox user actions: mark_no_reply, snooze, undo_action, recompute."""
    install_decision_tables(db)
    did = int(decision_id)
    ts = float(now_ts if now_ts is not None else time.time())
    row = db.execute("SELECT room_id, person_id, decision_status, version_no FROM message_decisions WHERE id=?", (did,)).fetchone()
    if not row:
        return {'ok': False, 'error': '决策记录不存在'}
    rid, pid, old_st, ver = row

    if action == 'recompute':
        return decide_for_room(db, int(rid), force_recompute=True, now_ts=ts, actor='user_recompute')

    def _do():
        nv = int(ver) + 1
        if action == 'mark_no_reply':
            db.execute(
                "UPDATE message_decisions SET decision_status='NO_REPLY_NEEDED', needs_reply=0, allow_draft=0, auto_reply_candidate=0, version_no=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (nv, did),
            )
            db.execute(
                "UPDATE decision_queue SET queue_bucket='no_reply', decision_status='NO_REPLY_NEEDED', status='done', updated_at=CURRENT_TIMESTAMP WHERE decision_id=?",
                (did,),
            )
            db.execute(
                "INSERT INTO decision_history(decision_id, version_no, action, before_json, after_json, reason, actor) VALUES (?,?,?,?,?,?,?)",
                (did, nv, 'user_mark_no_reply', json.dumps({'decision_status': old_st}), json.dumps({'decision_status': 'NO_REPLY_NEEDED'}), str(note or '用户标记无需回复'), 'user'),
            )
            return {'ok': True, 'decision_id': did, 'decision_status': 'NO_REPLY_NEEDED'}
        elif action == 'snooze':
            snz_until = ts + max(1, int(snooze_minutes)) * 60
            db.execute(
                "UPDATE decision_queue SET snoozed_until_at=?, updated_at=CURRENT_TIMESTAMP WHERE decision_id=?",
                (snz_until, did),
            )
            db.execute(
                "INSERT INTO decision_history(decision_id, version_no, action, before_json, after_json, reason, actor) VALUES (?,?,?,?,?,?,?)",
                (did, nv, 'user_snooze', json.dumps({'decision_status': old_st}), json.dumps({'snoozed_until_at': snz_until}), str(note or f'稍后提醒({snooze_minutes}分钟)'), 'user'),
            )
            return {'ok': True, 'decision_id': did, 'snoozed_until_at': snz_until}
        elif action == 'undo':
            last_h = db.execute("SELECT before_json FROM decision_history WHERE decision_id=? AND actor='user' ORDER BY id DESC LIMIT 1", (did,)).fetchone()
            prev_st = (json.loads(last_h[0]) if (last_h and last_h[0]) else {}).get('decision_status') or 'MANUAL_REVIEW'
            db.execute(
                "UPDATE message_decisions SET decision_status=?, validity_state='valid', version_no=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (prev_st, nv, did),
            )
            q_b = _queue_bucket_for_status(prev_st, 'P2', 'R2')
            db.execute(
                "UPDATE decision_queue SET queue_bucket=?, decision_status=?, status='active', snoozed_until_at=NULL, updated_at=CURRENT_TIMESTAMP WHERE decision_id=?",
                (q_b, prev_st, did),
            )
            db.execute(
                "INSERT INTO decision_history(decision_id, version_no, action, before_json, after_json, reason, actor) VALUES (?,?,?,?,?,?,?)",
                (did, nv, 'user_undo', json.dumps({'decision_status': old_st}), json.dumps({'decision_status': prev_st}), '用户撤销上一步操作', 'user'),
            )
            return {'ok': True, 'decision_id': did, 'decision_status': prev_st}
        return {'ok': False, 'error': f'不支持的操作: {action}'}

    return _run_tx(db, _do)


VALID_DECISION_FEEDBACK = (
    'prioritize_person', 'mute_msg_type', 'always_manual_topic', 'group_mention_only',
    'exclude_from_auto_candidate', 'wrong_decision', 'risk_too_low', 'risk_too_high',
)


def record_decision_feedback(db, feedback_type, *, decision_id=None, room_id=None, person_id=None, payload=None, note=''):
    """P1-03: Record scoped, reversible user decision feedback.
    NEVER mutates global rules broadly and NEVER weakens mandatory R3/R4 safety rules!"""
    install_decision_tables(db)
    if feedback_type not in VALID_DECISION_FEEDBACK:
        return {'ok': False, 'error': f'不支持的决策反馈类型: {feedback_type}'}
    if decision_id is not None and (room_id is None or person_id is None):
        r = db.execute("SELECT room_id, person_id FROM message_decisions WHERE id=?", (int(decision_id),)).fetchone()
        if r:
            if room_id is None:
                room_id = r[0]
            if person_id is None:
                person_id = r[1]

    def _do():
        return int(db.execute(
            """INSERT INTO decision_feedback(decision_id, room_id, person_id, feedback_type, payload_json, note, active)
               VALUES (?,?,?,?,?,?,1)""",
            (decision_id, room_id, person_id, feedback_type, json.dumps(payload or {}, ensure_ascii=False), str(note or '')),
        ).lastrowid)

    fid = _run_tx(db, _do)
    invalidate_decisions_for_policy_change(db, room_id=room_id, person_id=person_id, reason=f'decision_feedback:{feedback_type}')
    return {'ok': True, 'feedback_id': fid, 'feedback_type': feedback_type, 'high_risk_guard_intact': True}


def revert_decision_feedback(db, feedback_id):
    install_decision_tables(db)
    r = db.execute("SELECT room_id, person_id FROM decision_feedback WHERE id=?", (int(feedback_id),)).fetchone()
    if not r:
        return {'ok': False, 'error': '反馈记录不存在'}
    _run_tx(db, lambda: db.execute("UPDATE decision_feedback SET active=0, reverted_at=CURRENT_TIMESTAMP WHERE id=?", (int(feedback_id),)))
    invalidate_decisions_for_policy_change(db, room_id=r[0], person_id=r[1], reason=f'revert_feedback:{feedback_id}')
    return {'ok': True, 'feedback_id': int(feedback_id), 'active': False}


def reset_decision_feedback(db, person_id=None, room_id=None):
    install_decision_tables(db)
    clauses, args = ['active=1'], []
    if person_id is not None:
        clauses.append('person_id=?'); args.append(int(person_id))
    if room_id is not None:
        clauses.append('room_id=?'); args.append(int(room_id))
    n = _run_tx(db, lambda: db.execute(f"UPDATE decision_feedback SET active=0, reverted_at=CURRENT_TIMESTAMP WHERE {' AND '.join(clauses)}", args).rowcount)
    invalidate_decisions_for_policy_change(db, room_id=room_id, person_id=person_id, reason='reset_feedback')
    return {'ok': True, 'reset_count': int(n)}


# ── P0-12: Autonomous Background Incremental Decision Tick ──

def get_decision_checkpoint(db, job_name='bg_decision_scan'):
    install_decision_tables(db)
    r = db.execute(
        "SELECT baseline_event_id, last_event_id, processed_count, status, user_disabled, last_decision_at, last_error, stats_json "
        "FROM decision_checkpoints WHERE job_name=?",
        (job_name,),
    ).fetchone()
    if not r:
        return None
    return {
        'job_name': job_name, 'baseline_event_id': int(r[0]), 'last_event_id': int(r[1]),
        'processed_count': int(r[2]), 'status': r[3], 'user_disabled': bool(r[4]),
        'last_decision_at': r[5], 'last_error': r[6] or '', 'stats': json.loads(r[7] or '{}'),
    }


def init_decision_baseline(db, job_name='bg_decision_scan', baseline_event_id=None):
    """P0-12 (7): Establish historical baseline on first deployment so pre-existing history is NEVER
    dumped into the live pending-reply queue."""
    install_decision_tables(db)
    if baseline_event_id is None:
        mx = db.execute("SELECT coalesce(max(id), 0) FROM events").fetchone()[0]
        baseline_event_id = int(mx or 0)
    else:
        baseline_event_id = int(baseline_event_id)

    def _do():
        db.execute(
            """INSERT INTO decision_checkpoints(job_name, baseline_event_id, last_event_id, processed_count, status, user_disabled, updated_at)
               VALUES (?,?,?,0,'idle',0,CURRENT_TIMESTAMP)
               ON CONFLICT(job_name) DO NOTHING""",
            (job_name, baseline_event_id, baseline_event_id),
        )

    _run_tx(db, _do)
    return get_decision_checkpoint(db, job_name)


def decide_for_room_multi(
    db, room_id, *, candidate_event_ids=None, now_ts=None, enforce_wait_window=False,
    batch_received_at=None, persist=True, force_recompute=False, actor='system',
):
    """P0-02: Evaluate ALL distinct peer speaker batches / separate questions in a group chat (or latest batch in DM)
    so no speaker's question or risk item is ever shadowed or dropped by another member's later message!"""
    if not _is_query_only(db):
        install_decision_tables(db)
    rid = int(room_id)
    c_row = db.execute("SELECT kind FROM conversations WHERE id=?", (rid,)).fetchone()
    if not c_row:
        return {'ok': False, 'error_code': 'room_not_found', 'decisions': []}
    rkind = str(c_row[0] or 'unknown')
    room_events = _fetch_room_context_events(db, rid, limit=60)
    if not room_events:
        return {'ok': True, 'room_id': rid, 'room_kind': rkind, 'decisions': []}

    base_eid = 0
    try:
        b_row = db.execute("SELECT baseline_event_id FROM decision_checkpoints WHERE job_name='bg_decision_scan'").fetchone()
        if b_row and b_row[0] is not None:
            base_eid = int(b_row[0])
    except sqlite3.Error:
        pass
    eff_ts = float(now_ts if now_ts is not None else time.time())

    # If no explicit candidate_event_ids provided, evaluate all trailing post-baseline live peer batches since last self reply
    if not candidate_event_ids:
        tail_evs = []
        for e in reversed(room_events):
            if e['direction'] == 'self':
                break
            if base_eid > 0 and int(e['event_id']) <= base_eid:
                break
            if _is_history_event(e, room_events=room_events, baseline_event_id=(base_eid or None), db=db, room_id=rid, now_ts=eff_ts):
                break
            tail_evs.append(e)
        tail_evs.reverse()
        if not tail_evs:
            r = decide_for_room(db, rid, now_ts=now_ts, enforce_wait_window=enforce_wait_window, persist=persist, force_recompute=force_recompute, actor=actor)
            return {'ok': bool(r.get('ok')), 'room_id': rid, 'room_kind': rkind, 'decisions': [r] if r.get('ok') and not r.get('skipped') else []}
        candidate_event_ids = [int(e['event_id']) for e in tail_evs]

    cset = {int(x) for x in candidate_event_ids}
    batches = _split_group_speaker_batches(
        room_events, candidate_event_ids=cset, db=db, room_id=rid,
        baseline_event_id=(base_eid or None), now_ts=eff_ts,
    )
    results = []
    ev_by_id = {int(e['event_id']): e for e in room_events}
    for b_evs in batches:
        b_ids = [int(x['event_id']) for x in b_evs]
        # P0-03 (Build 4024/4025): Merge with same speaker's active waiting batch ONLY if NOT a distinct new matter!
        sp_pid = b_evs[-1].get('person_id')
        sp_aid = b_evs[-1].get('author_id')
        try:
            if sp_pid is not None:
                wb = db.execute(
                    "SELECT event_ids_json FROM decision_batches WHERE room_id=? AND person_id=? AND batch_state='waiting' ORDER BY id DESC LIMIT 1",
                    (rid, int(sp_pid)),
                ).fetchone()
            elif sp_aid is not None:
                wb = db.execute(
                    "SELECT event_ids_json FROM decision_batches WHERE room_id=? AND person_id IS NULL AND speaker_identity_id=? AND batch_state='waiting' ORDER BY id DESC LIMIT 1",
                    (rid, int(sp_aid)),
                ).fetchone()
            else:
                wb = None
            if wb and wb[0]:
                prev_ids = [int(x) for x in json.loads(wb[0] or '[]')]
                prev_evs = [ev_by_id[i] for i in prev_ids if i in ev_by_id]
                if not (prev_evs and _are_distinct_matters(prev_evs, b_evs)):
                    b_ids = sorted(set(prev_ids) | set(b_ids))
        except (sqlite3.Error, ValueError):
            pass
        rec_at = batch_received_at
        if rec_at is None:
            rec_at = _parse_captured_epoch(b_evs[-1].get('captured_at'))
        r = decide_for_room(
            db, rid, target_event_ids=b_ids, now_ts=now_ts,
            enforce_wait_window=enforce_wait_window, batch_received_at=rec_at,
            persist=persist, force_recompute=force_recompute, actor=actor,
        )
        if r.get('ok') and not r.get('skipped'):
            results.append(r)

    # Also handle any trailing self reply among candidate_event_ids
    cand_evs = [e for e in room_events if int(e['event_id']) in cset]
    if cand_evs and cand_evs[-1]['direction'] == 'self':
        r_self = decide_for_room(
            db, rid, now_ts=now_ts, enforce_wait_window=False,
            persist=persist, force_recompute=force_recompute, actor=actor,
        )
        if r_self.get('ok') and not r_self.get('skipped'):
            results.append(r_self)

    return {'ok': True, 'room_id': rid, 'room_kind': rkind, 'decisions': results}


def evaluate_ai_execution_gate(
    db, room_id, *, target_event_ids=None, mode='reply_draft', for_cloud=True,
    now_ts=None, allow_manual_override=False,
):
    """P0-03: Single authoritative decision-engine risk & policy gate invoked by ALL AI draft execution entry points
    (`ai_assistant.analyze_and_draft`, `ai_assistant._call_cloud_wandapi`, `ai_context.assemble_ai_context`,
    `ai_context.create_reply_task`, `ai_context.verify_reply_task`, `ai_context.validate_ai_output`).

    Enforces:
    - R4 severe risk (`BLOCKED_HIGH_RISK`, `allow_cloud_analysis=False`): HARD BLOCK (zero cloud upload, zero draft).
    - Active `WAIT_FULL_CONTENT` / `WAIT_MORE_MESSAGES` / `MANUAL_TAKEOVER`: blocks automated/proactive draft execution.
    - Policy `record_only` / `enable_draft_suggestion=False` / off-hours `allow_draft=False`: blocks draft execution.
    - R3 / R2 (`MANUAL_REVIEW` / `URGENT_MANUAL` / `NEED_CLARIFICATION`): allows manual draft ONLY with
      `require_manual_review=True`, full risk codes attached, and `allow_auto_send=False`."""
    rid = int(room_id)
    ts = float(now_ts if now_ts is not None else time.time())

    # P0-03 (Build 4027): Unified 3-tier execution policy gate (forbid_ai / listen_only / paused_all /
    # smart_suggest / account_policy / allow_group_processing / global_emergency_stop) shared across
    # AI analysis, draft generation, cloud transport & execution!
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_execution_policies'").fetchone():
            import reply_policy as RP
            act_kind = 'draft' if mode in ('reply_draft', 'current_only') else 'ai_analysis'
            rp_perm = RP.evaluate_action_permission(
                db, room_id=rid, action=act_kind,
                risk_level='R1', eligibility_status='LIVE_CONFIRMED', now_ts=ts,
            )
            if rp_perm.get('blocked') and rp_perm.get('blocking_layer') in (
                'room_policy', 'global_mode', 'account_policy', 'global_emergency_stop', 'decision_policy',
            ):
                bl = str(rp_perm.get('blocking_layer') or 'execution_policy')
                return {
                    'ok': False,
                    'blocked': True,
                    'block_cloud': True,
                    'gate_action': 'block',
                    'error_code': f'execution_policy_blocked:{bl}',
                    'reason_zh': str(rp_perm.get('reason_zh') or '统一权限策略禁止当前 AI 分析或草稿生成'),
                    'risk_level': 'R2',
                    'priority_level': 'P2',
                    'decision_status': 'BLOCKED_BY_POLICY',
                    'primary_msg_type': 'policy_blocked',
                    'allow_draft': False,
                    'allow_cloud_analysis': False,
                    'require_manual_review': True,
                    'auto_reply_candidate': False,
                    'allow_auto_send': False,
                    'risks': [{'risk_code': f'policy_blocked_{bl}', 'risk_level': 'R3', 'reason_zh': str(rp_perm.get('reason_zh') or '')}],
                    'risk_codes': [f'policy_blocked_{bl}'],
                    'work_hours_state': {'in_work_hours': True, 'mode': 'policy_blocked'},
                    'execution_policy': rp_perm,
                }
    except Exception:
        pass

    # P0-02 (Build 4029): Even if reply_execution_policies table is not installed yet, enforce decision_policies
    # global/effective `enable_draft_suggestion=False` / `record_only=True` / `enable_analysis=False` unconditionally!
    try:
        if mode in ('reply_draft', 'current_only') and (not allow_manual_override):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_policies'").fetchone():
                eff_dp = resolve_effective_policy(db, room_id=rid)
                if (not eff_dp.get('enable_analysis', True)) or eff_dp.get('record_only') or (not eff_dp.get('enable_draft_suggestion', True)):
                    why_dp = '全局或会话策略已关闭草稿生成（enable_draft_suggestion=False），禁止生成草稿与上云请求' if not eff_dp.get('enable_draft_suggestion', True) else '当前策略处于仅记录/关闭分析状态，禁止生成草稿与上云请求'
                    return {
                        'ok': False, 'blocked': True, 'block_cloud': True, 'gate_action': 'block',
                        'error_code': 'decision_draft_disallowed_by_policy', 'reason_zh': why_dp,
                        'risk_level': 'R2', 'priority_level': 'P2', 'decision_status': 'BLOCKED_BY_POLICY',
                        'primary_msg_type': 'policy_blocked', 'allow_draft': False, 'allow_cloud_analysis': False,
                        'require_manual_review': True, 'auto_reply_candidate': False, 'allow_auto_send': False,
                        'risks': [{'risk_code': 'policy_blocked_decision_policy', 'risk_level': 'R2', 'reason_zh': why_dp}],
                        'risk_codes': ['policy_blocked_decision_policy'],
                        'work_hours_state': evaluate_work_hours_state(eff_dp, now_ts=ts),
                    }
    except Exception:
        pass

    # Check active persisted WAIT_FULL_CONTENT / WAIT_MORE_MESSAGES / MANUAL_TAKEOVER first
    persisted_status = None
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_decisions'").fetchone():
            pr = db.execute(
                "SELECT decision_status FROM message_decisions WHERE room_id=? AND validity_state='valid' ORDER BY id DESC LIMIT 1",
                (rid,),
            ).fetchone()
            if pr:
                persisted_status = str(pr[0] or '')
    except sqlite3.Error:
        pass

    dec = decide_for_room(
        db, rid, target_event_ids=target_event_ids, now_ts=ts,
        enforce_wait_window=False, persist=False,
    )
    if not dec.get('ok') or dec.get('skipped'):
        return {
            'ok': True, 'blocked': False, 'block_cloud': False, 'gate_action': 'allow',
            'error_code': None, 'reason_zh': '', 'risk_level': 'R0', 'decision_status': 'UNKNOWN',
            'allow_draft': True, 'allow_cloud_analysis': True, 'require_manual_review': False,
            'allow_auto_send': False, 'risks': [], 'risk_codes': [],
        }

    r_lvl = str(dec.get('risk_level') or 'R0')
    d_st = str(dec.get('decision_status') or 'MANUAL_REVIEW')
    risks = list(dec.get('risks') or [])
    risk_codes = [str(x.get('risk_code') or '') for x in risks if x.get('risk_code')]
    allow_cloud = bool(dec.get('allow_cloud_analysis', r_lvl != 'R4'))
    allow_draft = bool(dec.get('allow_draft', True))
    req_manual = bool(dec.get('require_manual_review', r_lvl in ('R2', 'R3', 'R4')))
    wh_state = dec.get('work_hours_state') or {'in_work_hours': True, 'mode': 'normal'}

    blocked = False
    block_cloud = False
    error_code = None
    reason_zh = ''
    gate_action = 'allow'

    # 1) R4 Severe Risk -> HARD BLOCK ALWAYS (even if allow_manual_override=True, R4 NEVER uploads to cloud or generates auto draft!)
    if r_lvl == 'R4' or d_st == 'BLOCKED_HIGH_RISK' or not allow_cloud:
        blocked = True
        block_cloud = True
        gate_action = 'block'
        error_code = 'decision_risk_r4_blocked'
        r4_reasons = '；'.join(x.get('reason_zh', '') for x in risks if x.get('risk_level') == 'R4') or dec.get('explanation_zh') or '触发 R4 严重风险规则'
        reason_zh = f'决策风险门禁拦截（R4 严重风险）：{r4_reasons}。严禁提交云端或生成对外草稿，请本人亲自核实处理。'
    # 2) Preview-only / incomplete body -> block reply_draft execution
    elif persisted_status == 'WAIT_FULL_CONTENT' and mode in ('reply_draft', 'current_only'):
        blocked = True
        block_cloud = True
        gate_action = 'block'
        error_code = 'decision_wait_full_content_blocked'
        reason_zh = '当前会话仅取得预览尚未同步完整正文（WAIT_FULL_CONTENT），禁止基于不完整内容起草回复。'
    # 3) Active burst wait window -> block premature draft unless manually overridden
    elif persisted_status == 'WAIT_MORE_MESSAGES' and (not allow_manual_override) and mode in ('reply_draft', 'current_only'):
        blocked = True
        block_cloud = False
        gate_action = 'block'
        error_code = 'decision_wait_more_messages_blocked'
        reason_zh = '对方连续来信仍在智能等待合并期内（WAIT_MORE_MESSAGES），请待来信完整后再起草回复。'
    # 4) Active manual takeover -> block automated/proactive draft unless explicitly overridden
    elif d_st == 'MANUAL_TAKEOVER' and (not allow_manual_override) and mode in ('reply_draft', 'current_only'):
        blocked = True
        block_cloud = True
        gate_action = 'block'
        error_code = 'decision_manual_takeover_blocked'
        reason_zh = '当前会话或联系人处于本人手动接管期（MANUAL_TAKEOVER），已暂停 AI 自动起草与上云调用。'
    # 5) Explicit policy or off-hours draft prohibition (P0-02 Build 4029: ALWAYS block policy-disallowed drafts,
    #    including enable_draft_suggestion=False / SUGGEST_REPLY / record_only / off-hours / bot, while still allowing
    #    explicit manual workbench drafting on older non-prohibited messages!)
    elif (not allow_draft) and (not allow_manual_override) and mode in ('reply_draft', 'current_only'):
        if not wh_state.get('in_work_hours', True):
            blocked = True
            block_cloud = True
            gate_action = 'block'
            error_code = 'decision_off_hours_draft_paused'
            reason_zh = f"当前处于非工作/免打扰时段（{wh_state.get('mode')}），策略已暂停自动起草，建议延后至 {dec.get('suggested_action_time')} 处理。"
        elif (
            d_st == 'SUGGEST_REPLY'
            or dec.get('primary_msg_type') == 'bot_notice'
            or '已关闭' in str(dec.get('explanation_zh') or '')
            or '仅记录' in str(dec.get('explanation_zh') or '')
        ):
            blocked = True
            block_cloud = True
            gate_action = 'block'
            error_code = 'decision_draft_disallowed_by_policy'
            reason_zh = f"当前策略禁止生成草稿（{dec.get('explanation_zh') or d_st}），已阻止草稿生成与云端请求。"
    # 6) R3 or unapproved R2 -> Mandatory Manual Review (draft allowed only with review_required & allow_auto_send=False).
    #    4076: Preserve authorized daily/discussion R2 explicitly approved by decide_for_room
    #    (`auto_reply_candidate=True` & `req_manual=False`) so casual chats / relative dates /
    #    quoted replies auto-reply smoothly instead of forcing unnecessary manual review!
    _approved_r2_auto = bool(r_lvl == 'R2' and not req_manual and dec.get('auto_reply_candidate'))
    if not blocked and not _approved_r2_auto and (r_lvl in ('R2', 'R3') or req_manual):
        gate_action = 'review_required'
        req_manual = True
        reason_zh = '；'.join(x.get('reason_zh', '') for x in risks[:3]) or dec.get('explanation_zh') or f'风险等级 {r_lvl}，必须人工审核'

    return {
        'ok': not blocked,
        'blocked': blocked,
        'block_cloud': block_cloud or (for_cloud and not allow_cloud),
        'gate_action': gate_action,
        'error_code': error_code,
        'reason_zh': reason_zh,
        'risk_level': r_lvl,
        'priority_level': dec.get('priority_level', 'P2'),
        'decision_status': d_st,
        'primary_msg_type': dec.get('primary_msg_type', 'unclear'),
        'allow_draft': (False if blocked else allow_draft),
        'allow_cloud_analysis': allow_cloud,
        'require_manual_review': req_manual or blocked,
        'auto_reply_candidate': False if blocked else bool(dec.get('auto_reply_candidate', False)),
        'allow_auto_send': False,  # HARD INVARIANT!
        'risks': risks,
        'risk_codes': risk_codes,
        'work_hours_state': wh_state,
    }


def run_background_decision_tick(db, batch_size=20, job_name='bg_decision_scan', now_ts=None, enforce_wait_window=False):
    """P0-12, P0-02, P1-01, P1-03: Strictly LOCAL, fault-isolated incremental background decision processor wired into `background_sync.py`.
    - Establishes baseline on first run (existing history NOT queued as fresh incoming).
    - Splits multi-speaker group arrivals into independent per-speaker decisions (ZERO drops!).
    - Enforces smart burst waiting when `enforce_wait_window=True` and advances expired wait batches automatically.
    - Automatically expires elapsed `manual_takeovers` and resumes unhandled items into the inbox queue!
    - Handles preview-only sync tasks and policy/event-invalidated decisions.
    - ZERO cloud API calls; returns strictly DESENSITIZED metrics for `.sync-health`."""
    install_decision_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    cp = get_decision_checkpoint(db, job_name)
    if cp is None:
        cp = init_decision_baseline(db, job_name)
    if cp['user_disabled']:
        return {'ok': True, 'skipped_reason': 'user_disabled', 'cloud_calls': 0, 'tick_at': round(ts, 1)}

    last_id = int(cp['last_event_id'])
    stats = dict(cp.get('stats') or {})
    dup_blocked = int(stats.get('duplicate_blocked_count', 0))
    decided_now = 0
    takeovers_resumed = 0
    last_dec_at = cp.get('last_decision_at')

    # 1) Find newly arrived events with id > last_event_id (grouped per room so multi-speaker & multi-matter arrivals are ALL preserved!)
    has_ta_tbl = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='time_anchors'").fetchone())
    ev_cols_bg = {r[1] for r in db.execute("PRAGMA table_info(events)").fetchall()}
    if has_ta_tbl and 'time_anchor' in ev_cols_bg:
        tp_bg = "e.time_precision" if 'time_precision' in ev_cols_bg else "NULL"
        new_rows = db.execute(
            f"""SELECT e.id, e.room, e.direction, coalesce(e.source,'live'), coalesce(e.eligible,1),
                       e.captured_at, e.position, e.sent_at, e.time_source,
                       {tp_bg}, e.time_anchor, ta.resolved_at, ta.time_source, ta.time_precision
                FROM context_events e
                LEFT JOIN time_anchors ta ON ta.id=e.time_anchor AND ta.room=e.room
                WHERE e.id > ? ORDER BY e.id ASC LIMIT ?""",
            (last_id, int(batch_size)),
        ).fetchall()
    else:
        new_rows = db.execute(
            """SELECT e.id, e.room, e.direction, coalesce(e.source,'live'), coalesce(e.eligible,1),
                      e.captured_at, e.position, e.sent_at, e.time_source,
                      NULL, NULL, NULL, NULL, NULL
               FROM context_events e WHERE e.id > ? ORDER BY e.id ASC LIMIT ?""",
            (last_id, int(batch_size)),
        ).fetchall()
    touched_rooms = []
    new_eids_by_room = {}
    latest_cap_by_room = {}
    max_seen_id = last_id
    base_eid_cp = int(cp['baseline_event_id'])
    g_pol_bg = get_global_policy(db)
    ttl_bg = float(g_pol_bg.get('auto_reply_ttl_sec', 300))
    room_evs_cache = {}
    for eid, rid, direc, src, elig, cap_at, pos, sent_at, tsrc, tprec, ta_id, ta_res, ta_src, ta_prec in new_rows:
        max_seen_id = max(max_seen_id, int(eid))
        irid = int(rid)
        # P0-01 & P0-02 (Build 4026): Unified single-source historical/divider/TTL eligibility check!
        # NEVER trigger live replies from first-time captures, shared historical time dividers (`time_anchors.resolved_at`),
        # upward/mid backfills, pre-baseline rows, or missing position evidence!
        if irid not in room_evs_cache:
            room_evs_cache[irid] = _fetch_room_context_events(db, irid, limit=40)
        ev_probe = {
            'event_id': int(eid), 'room_id': irid, 'direction': direc,
            'source': src, 'eligible': int(elig), 'position': pos,
            'captured_at': cap_at, 'sent_at': sent_at, 'time_source': tsrc,
            'time_precision': tprec, 'time_anchor': ta_id,
            'anchor_resolved_at': ta_res, 'anchor_time_source': ta_src, 'anchor_time_precision': ta_prec,
        }
        elig_v = assess_message_live_eligibility(
            ev_probe, db=db, room_id=irid, room_events=room_evs_cache[irid],
            baseline_event_id=base_eid_cp, now_ts=ts, ttl_sec=ttl_bg,
        )
        if elig_v['is_history_like']:
            continue
        if irid not in touched_rooms:
            touched_rooms.append(irid)
        new_eids_by_room.setdefault(irid, []).append(int(eid))
        latest_cap_by_room[irid] = _parse_captured_epoch(cap_at)

    # 2) P0-03 (Build 4024): Advance EACH expired waiting batch INDEPENDENTLY by speaker & batch_id!
    # Never let Speaker A's expired wait prematurely force Speaker B's still-waiting batch, and never drop Speaker A!
    expired_wait_batches = db.execute(
        """SELECT id, room_id, person_id, speaker_identity_id, event_ids_json, wait_started_at
           FROM decision_batches
           WHERE batch_state='waiting' AND wait_until_at IS NOT NULL AND wait_until_at <= ?
           ORDER BY wait_until_at ASC, id ASC""",
        (ts,),
    ).fetchall()
    advanced_wait_keys = set()
    for w_bid, w_rid, w_pid, w_spid, w_eids_j, w_start in expired_wait_batches:
        irid = int(w_rid)
        try:
            w_eids = [int(x) for x in json.loads(w_eids_j or '[]')]
        except ValueError:
            w_eids = []
        # If new live events arrived for the SAME speaker in this tick, merge them into this batch first
        if irid in new_eids_by_room and w_eids:
            # Let step (1) handle newly arrived events for this speaker if they overlap/extend
            pass
        if w_eids:
            r_w = decide_for_room(
                db, irid, target_event_ids=w_eids, now_ts=ts,
                enforce_wait_window=True, batch_received_at=w_start,
                persist=True, force_recompute=True, actor='bg_wait_finalizer',
            )
            advanced_wait_keys.add((irid, w_pid, w_spid))
            if r_w.get('duplicate_blocked'):
                dup_blocked += 1
            elif r_w.get('ok') and not r_w.get('skipped'):
                decided_now += 1
                last_dec_at = round(ts, 1)
    expired_wait_rooms = set()

    # 2b) P1-03: Automatically expire elapsed manual_takeovers and resume unhandled items!
    expired_tk_rooms = set()
    exp_tks = db.execute(
        "SELECT id, scope_type, scope_id, room_id, person_id FROM manual_takeovers WHERE active=1 AND expires_at IS NOT NULL AND expires_at <= ?",
        (ts,),
    ).fetchall()
    if exp_tks:
        def _expire_tks():
            for tid, st, sid, trid, tpid in exp_tks:
                db.execute("UPDATE manual_takeovers SET active=0, updated_at=CURRENT_TIMESTAMP WHERE id=?", (int(tid),))
                # Find any active MANUAL_TAKEOVER decisions in this scope so they resume cleanly!
                clauses, args = ["validity_state='valid'", "decision_status='MANUAL_TAKEOVER'"], []
                if trid is not None:
                    clauses.append('room_id=?'); args.append(int(trid))
                elif tpid is not None:
                    clauses.append('person_id=?'); args.append(int(tpid))
                elif st == 'room':
                    clauses.append('room_id=?'); args.append(int(sid))
                elif st == 'person':
                    clauses.append('person_id=?'); args.append(int(sid))
                if args:
                    for (mdid, mrid, mver) in db.execute(f"SELECT id, room_id, version_no FROM message_decisions WHERE {' AND '.join(clauses)}", args).fetchall():
                        expired_tk_rooms.add(int(mrid))
                        nv = int(mver) + 1
                        db.execute(
                            "UPDATE message_decisions SET validity_state='stale_takeover_expired', invalidated_reason='manual_takeover_expired', version_no=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                            (nv, int(mdid)),
                        )
                        db.execute(
                            "INSERT INTO decision_history(decision_id, version_no, action, before_json, after_json, reason, actor) VALUES (?,?,?,?,?,?,?)",
                            (int(mdid), nv, 'takeover_expired_resume', '{"decision_status":"MANUAL_TAKEOVER"}', '{"validity_state":"stale_takeover_expired"}', '人工接管到期自动恢复核查', 'bg_decision_worker'),
                        )
        _run_tx(db, _expire_tks)
        for mrid in sorted(expired_tk_rooms):
            if mrid not in touched_rooms:
                touched_rooms.append(mrid)

    # 3) Re-evaluate decisions marked stale by policy, event, or takeover expiry changes
    stale_rooms = set(expired_tk_rooms)
    for (s_rid,) in db.execute(
        "SELECT DISTINCT room_id FROM message_decisions WHERE validity_state IN ('stale_policy_changed','stale_event_changed','stale_takeover_expired') LIMIT 15"
    ).fetchall():
        irid = int(s_rid)
        stale_rooms.add(irid)
        if irid not in touched_rooms:
            touched_rooms.append(irid)

    for rid in touched_rooms:
        c_row = db.execute("SELECT kind FROM conversations WHERE id=?", (rid,)).fetchone()
        rkind = str(c_row[0] if c_row else 'unknown')
        cand_ids = new_eids_by_room.get(rid)
        is_force = (rid in stale_rooms) or (rid in expired_wait_rooms)
        # Only enforce burst wait window on fresh live arrivals (never on stale-policy or takeover-expired resumes!)
        eff_wait = bool(enforce_wait_window) and (rid in new_eids_by_room) and (rid not in expired_tk_rooms)
        rec_at = ts if (rid in new_eids_by_room) else None
        if rec_at is not None and latest_cap_by_room.get(rid) is not None:
            # If event captured_at is > 3600s older than now_ts (e.g. restart), preserve its old timestamp so we don't fake a fresh wait!
            if abs(ts - latest_cap_by_room[rid]) > 3600.0:
                rec_at = latest_cap_by_room[rid]

        room_dup_blocked = False
        if cand_ids and (rkind == 'group' or len(cand_ids) >= 2):
            mres = decide_for_room_multi(
                db, rid, candidate_event_ids=cand_ids, now_ts=ts,
                enforce_wait_window=eff_wait, batch_received_at=rec_at,
                persist=True, force_recompute=is_force, actor='bg_decision_worker',
            )
            for r in (mres.get('decisions') or []):
                if r.get('duplicate_blocked'):
                    dup_blocked += 1
                    room_dup_blocked = True
                elif r.get('ok') and not r.get('skipped'):
                    decided_now += 1
                    last_dec_at = round(ts, 1)
                    if rid in expired_tk_rooms:
                        takeovers_resumed += 1
        else:
            r = decide_for_room(
                db, rid, now_ts=ts, enforce_wait_window=eff_wait,
                batch_received_at=rec_at, force_recompute=is_force, actor='bg_decision_worker',
            )
            if r.get('duplicate_blocked'):
                dup_blocked += 1
                room_dup_blocked = True
            elif r.get('ok') and not r.get('skipped'):
                decided_now += 1
                last_dec_at = round(ts, 1)
                if rid in expired_tk_rooms:
                    takeovers_resumed += 1
        # Retire any leftover historical stale_* rows in this room (e.g. other group speakers' old NO_REPLY_NEEDED rows)
        # once this room has been re-evaluated, preventing an infinite re-evaluation loop on every background tick!
        if rid in stale_rooms and not room_dup_blocked and not _is_query_only(db):
            _run_tx(db, lambda _rid=rid: db.execute(
                "UPDATE message_decisions SET validity_state='superseded', updated_at=CURRENT_TIMESTAMP "
                "WHERE room_id=? AND validity_state IN ('stale_policy_changed','stale_event_changed','stale_takeover_expired')",
                (_rid,),
            ))

    # 4) Handle preview-only open sync tasks (no full body yet -> WAIT_FULL_CONTENT!)
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_tasks'").fetchone():
            for (p_rid, p_st) in db.execute(
                "SELECT room_id, state FROM session_sync_tasks WHERE room_id IS NOT NULL AND state IN ('waiting_recheck','awaiting_open') AND coalesce(unread_count,0) > 0 LIMIT 10"
            ).fetchall():
                if int(p_rid) in touched_rooms:
                    continue
                has_cur = db.execute(
                    "SELECT 1 FROM message_decisions WHERE room_id=? AND validity_state='valid' AND decision_status='WAIT_FULL_CONTENT' LIMIT 1",
                    (int(p_rid),),
                ).fetchone()
                if not has_cur:
                    r_p = decide_for_room(db, int(p_rid), now_ts=ts, preview_only_reason=f'sync_task:{p_st}', actor='bg_preview_watcher')
                    if r_p.get('ok'):
                        decided_now += 1
                        last_dec_at = round(ts, 1)
    except sqlite3.Error:
        pass

    # Aggregate strictly DESENSITIZED metrics (ZERO bodies, ZERO real names, ZERO secrets!)
    backlog = int(db.execute("SELECT count(*) FROM context_events WHERE id > ?", (max_seen_id,)).fetchone()[0] or 0)
    status_counts = dict(db.execute("SELECT decision_status, count(*) FROM message_decisions WHERE validity_state='valid' GROUP BY decision_status").fetchall())
    total_valid = sum(status_counts.values())
    waiting_batches = int(db.execute("SELECT count(*) FROM decision_batches WHERE batch_state='waiting'").fetchone()[0] or 0)
    active_queue = int(db.execute("SELECT count(*) FROM decision_queue WHERE status='active'").fetchone()[0] or 0)

    summary_metrics = {
        'ok': True,
        'tick_at': round(ts, 1),
        'cloud_calls': 0,
        'enforce_wait_window': bool(enforce_wait_window),
        'baseline_event_id': int(cp['baseline_event_id']),
        'last_event_id': max_seen_id,
        'processed_count': int(cp['processed_count']) + len(new_rows),
        'decided_this_tick': decided_now,
        'takeovers_expired_resumed': takeovers_resumed,
        'pending_decision_count': active_queue,
        'waiting_batch_count': waiting_batches,
        'completed_decision_count': total_valid,
        'no_reply_count': int(status_counts.get('NO_REPLY_NEEDED', 0) + status_counts.get('RECORD_ONLY', 0)),
        'suggest_reply_count': int(status_counts.get('SUGGEST_REPLY', 0) + status_counts.get('DRAFT_RECOMMENDED', 0)),
        'high_risk_blocked_count': int(status_counts.get('BLOCKED_HIGH_RISK', 0)),
        'manual_takeover_count': int(status_counts.get('MANUAL_TAKEOVER', 0)),
        'last_decision_at': last_dec_at,
        'last_error': '',
        'backlog_count': backlog,
        'duplicate_blocked_count': dup_blocked,
    }

    _run_tx(db, lambda: db.execute(
        """UPDATE decision_checkpoints
           SET last_event_id=?, processed_count=?, status='idle', last_decision_at=?, last_error='', stats_json=?, updated_at=CURRENT_TIMESTAMP
           WHERE job_name=?""",
        (max_seen_id, summary_metrics['processed_count'], last_dec_at, json.dumps(summary_metrics, ensure_ascii=False), job_name),
    ))
    return summary_metrics


# ── P1-02: Smart Inbox & Decision Center Payloads ──

def list_decision_inbox(db, bucket='all', limit=100, now_ts=None):
    """P1-02: Query Smart Inbox decisions with top-bar KPI summary and 11 category buckets."""
    if not _is_query_only(db):
        install_decision_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    today_prefix = datetime.fromtimestamp(ts).strftime('%Y-%m-%d')

    rows = db.execute(
        """SELECT d.id, d.room_id, coalesce(c.title,''), coalesce(c.kind,'unknown'),
                  d.person_id, coalesce(cp.remark_name, p.display_name, p.name, '未确认联系人'),
                  d.primary_msg_type, d.msg_types_json, d.decision_status, d.priority_level, d.risk_level,
                  d.needs_reply, d.allow_draft, d.require_manual_review, d.auto_reply_candidate,
                  d.suggested_action_time, d.explanation_zh, d.suggested_next_step, d.trigger_event_ids_json,
                  d.shadow_result_json, d.created_at, coalesce(q.queue_bucket,'needs_reply'), coalesce(q.status,'active')
           FROM message_decisions d
           LEFT JOIN conversations c ON c.id=d.room_id
           LEFT JOIN people p ON p.id=d.person_id
           LEFT JOIN contact_profiles cp ON cp.person_id=d.person_id
           LEFT JOIN decision_queue q ON q.decision_id=d.id
           WHERE d.validity_state='valid'
           ORDER BY coalesce(q.priority_rank, 2) ASC, d.id DESC LIMIT ?""",
        (int(limit),),
    ).fetchall()

    items = []
    kpi = {'today_received': 0, 'pending_reply': 0, 'urgent': 0, 'pending_review': 0, 'handled': 0, 'no_reply': 0}
    bucket_counts = {}

    for r in rows:
        (did, rid, rtitle, rkind, pid, pname, pmt, mts_j, dst, plvl, rlvl,
         nrep, adrf, rman, acand, stime, expl, nxt, tevs_j, shad_j, cat_at, qbuck, qst) = r
        if str(cat_at or '').startswith(today_prefix):
            kpi['today_received'] += 1
        if dst in ('SUGGEST_REPLY', 'DRAFT_RECOMMENDED', 'NEED_CLARIFICATION', 'MANUAL_REVIEW', 'URGENT_MANUAL'):
            kpi['pending_reply'] += 1
        if plvl == 'P0' or dst == 'URGENT_MANUAL':
            kpi['urgent'] += 1
        if dst in ('MANUAL_REVIEW', 'URGENT_MANUAL', 'BLOCKED_HIGH_RISK') or rlvl in ('R3', 'R4'):
            kpi['pending_review'] += 1
        if dst in ('ALREADY_REPLIED', 'MANUAL_TAKEOVER'):
            kpi['handled'] += 1
        if dst in ('NO_REPLY_NEEDED', 'RECORD_ONLY'):
            kpi['no_reply'] += 1

        bucket_counts[qbuck] = bucket_counts.get(qbuck, 0) + 1

        # Latest desensitized preview snippet from evidence
        ev_r = db.execute("SELECT summary_text FROM decision_evidence WHERE decision_id=? ORDER BY id DESC LIMIT 1", (did,)).fetchone()
        snippet = ev_r[0] if ev_r else ''
        risks = [
            {'risk_code': x[0], 'risk_level': x[1], 'reason_zh': x[2]}
            for x in db.execute("SELECT risk_code, risk_level, reason_zh FROM decision_risks WHERE decision_id=?", (did,)).fetchall()
        ]

        if bucket and bucket != 'all' and qbuck != bucket:
            continue
        items.append({
            'decision_id': int(did), 'room_id': int(rid), 'room_title': rtitle, 'room_kind': rkind,
            'person_id': pid, 'contact_name': pname,
            'primary_msg_type': pmt, 'primary_msg_type_label': MESSAGE_TYPES.get(pmt, pmt),
            'msg_types': json.loads(mts_j or '[]'),
            'decision_status': dst, 'decision_status_label': DECISION_STATUSES.get(dst, dst),
            'priority_level': plvl, 'priority_label': PRIORITY_LABELS.get(plvl, plvl),
            'risk_level': rlvl, 'risk_label': RISK_LABELS.get(rlvl, rlvl),
            'needs_reply': bool(nrep), 'allow_draft': bool(adrf),
            'require_manual_review': bool(rman), 'auto_reply_candidate': bool(acand),
            'auto_reply_allowed': False,
            'suggested_action_time': stime, 'explanation_zh': expl, 'suggested_next_step': nxt,
            'latest_summary': snippet, 'trigger_event_ids': json.loads(tevs_j or '[]'),
            'risks': risks, 'shadow_result': json.loads(shad_j or '{}'),
            'queue_bucket': qbuck, 'queue_status': qst, 'created_at': cat_at,
        })

    return {'ok': True, 'bucket': bucket, 'kpi': kpi, 'bucket_counts': bucket_counts, 'items': items, 'real_auto_send_enabled': False}


def get_room_decision_panel(db, room_id):
    """Right-pane '处理建议' summary for the active room in workbench4."""
    if not _is_query_only(db):
        install_decision_tables(db)
    r = db.execute(
        """SELECT d.id, d.room_id, coalesce(c.title,''), d.person_id,
                  coalesce(cp.remark_name, p.display_name, p.name, '未确认联系人'),
                  d.primary_msg_type, d.decision_status, d.priority_level, d.risk_level,
                  d.explanation_zh, d.suggested_next_step, d.trigger_event_ids_json,
                  d.needs_reply, d.allow_draft, d.require_manual_review, d.auto_reply_candidate,
                  d.shadow_result_json, d.suggested_action_time, d.updated_at
           FROM message_decisions d
           LEFT JOIN conversations c ON c.id=d.room_id
           LEFT JOIN people p ON p.id=d.person_id
           LEFT JOIN contact_profiles cp ON cp.person_id=d.person_id
           WHERE d.room_id=? AND d.validity_state='valid'
           ORDER BY d.id DESC LIMIT 1""",
        (int(room_id),),
    ).fetchone()
    active_tk = get_active_takeover(db, room_id=int(room_id))
    if not r:
        if active_tk:
            c_r = db.execute("SELECT title FROM conversations WHERE id=?", (int(room_id),)).fetchone()
            return {
                'ok': True, 'has_decision': True, 'decision_id': None, 'room_id': int(room_id),
                'room_title': str(c_r[0] if c_r else ''), 'person_id': None, 'contact_name': '本人接管中',
                'primary_msg_type': 'unclear', 'primary_msg_type_label': '本人接管',
                'decision_status': 'MANUAL_TAKEOVER', 'decision_status_label': DECISION_STATUSES['MANUAL_TAKEOVER'],
                'priority_level': 'P3', 'priority_label': PRIORITY_LABELS['P3'],
                'risk_level': 'R0', 'risk_label': RISK_LABELS['R0'],
                'explanation_zh': f"本人已手动接管当前会话（模式：{active_tk['mode']}），消息继续保存但不主动推送建议。",
                'suggested_next_step': '当前由本人亲自处理，可随时解除接管。',
                'trigger_event_ids': [], 'needs_reply': False, 'allow_draft': False,
                'require_manual_review': True, 'auto_reply_candidate': False,
                'auto_reply_allowed': False, 'real_auto_send_enabled': False,
                'shadow_result': {'enabled': True, 'shadow_category': 'revoked_by_takeover', 'real_send_executed': False},
                'suggested_action_time': 'now', 'evidence': [], 'risks': [], 'updated_at': '',
            }
        return {'ok': True, 'has_decision': False, 'room_id': int(room_id), 'real_auto_send_enabled': False}
    did = int(r[0])
    evids = [
        {'kind': x[0], 'room_id': x[1], 'event_id': x[2], 'summary': x[3]}
        for x in db.execute("SELECT evidence_kind, room_id, event_id, summary_text FROM decision_evidence WHERE decision_id=?", (did,)).fetchall()
    ]
    risks = [
        {'risk_code': x[0], 'risk_level': x[1], 'reason_zh': x[2]}
        for x in db.execute("SELECT risk_code, risk_level, reason_zh FROM decision_risks WHERE decision_id=?", (did,)).fetchall()
    ]
    eff_status = 'MANUAL_TAKEOVER' if active_tk else r[6]
    # Also surface all valid active decisions in this room (essential for multi-speaker group chats!)
    all_valid = [
        {
            'decision_id': int(x[0]), 'person_id': x[1], 'contact_name': x[2],
            'decision_status': ('MANUAL_TAKEOVER' if active_tk else x[3]),
            'priority_level': x[4], 'risk_level': x[5], 'trigger_event_ids': json.loads(x[6] or '[]'),
        }
        for x in db.execute(
            """SELECT d.id, d.person_id, coalesce(cp.remark_name, p.display_name, p.name, '未确认联系人'),
                      d.decision_status, d.priority_level, d.risk_level, d.trigger_event_ids_json
               FROM message_decisions d
               LEFT JOIN people p ON p.id=d.person_id
               LEFT JOIN contact_profiles cp ON cp.person_id=d.person_id
               WHERE d.room_id=? AND d.validity_state='valid'
               ORDER BY CASE d.priority_level WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 WHEN 'P2' THEN 2 ELSE 3 END ASC, d.id DESC LIMIT 20""",
            (int(room_id),),
        ).fetchall()
    ]
    return {
        'ok': True, 'has_decision': True, 'decision_id': did, 'room_id': int(r[1]), 'room_title': r[2],
        'person_id': r[3], 'contact_name': r[4],
        'primary_msg_type': r[5], 'primary_msg_type_label': MESSAGE_TYPES.get(r[5], r[5]),
        'decision_status': eff_status, 'decision_status_label': DECISION_STATUSES.get(eff_status, eff_status),
        'priority_level': r[7], 'priority_label': PRIORITY_LABELS.get(r[7], r[7]),
        'risk_level': r[8], 'risk_label': RISK_LABELS.get(r[8], r[8]),
        'explanation_zh': (f"本人已手动接管当前会话（模式：{active_tk['mode']}），消息继续保存但不主动推送建议。" if active_tk else r[9]),
        'suggested_next_step': ('当前由本人亲自处理，可随时解除接管。' if active_tk else r[10]),
        'trigger_event_ids': json.loads(r[11] or '[]'),
        'needs_reply': (False if active_tk else bool(r[12])), 'allow_draft': (False if active_tk else bool(r[13])),
        'require_manual_review': (True if active_tk else bool(r[14])), 'auto_reply_candidate': (False if active_tk else bool(r[15])),
        'auto_reply_allowed': False, 'real_auto_send_enabled': False,
        'shadow_result': json.loads(r[16] or '{}'), 'suggested_action_time': r[17],
        'evidence': evids, 'risks': risks, 'updated_at': r[18],
        'active_decision_count': len(all_valid), 'active_decisions': all_valid,
    }


# ── P1-04: Shadow-Run Daily Report & Isolated Historical Replay ──

def get_shadow_run_report(db, days=1):
    """P1-04: Generate shadow-run daily statistics. Explicitly labels estimates & guarantees 0 real sends."""
    if not _is_query_only(db):
        install_decision_tables(db)
    rows = db.execute(
        "SELECT id, decision_status, risk_level, auto_reply_candidate, shadow_result_json FROM message_decisions WHERE created_at >= datetime('now', ?)",
        (f'-{max(1, int(days))} days',),
    ).fetchall()
    counts = {
        'analyzed_count': len(rows),
        'no_reply_count': 0,
        'low_risk_candidate_count': 0,
        'manual_review_count': 0,
        'forced_blocked_count': 0,
        'revoked_by_human_count': 0,
        'estimated_model_calls_saved': 0,
    }
    for did, dst, rlvl, acand, sj in rows:
        sh = json.loads(sj or '{}')
        cat = sh.get('shadow_category')
        if cat == 'no_reply_needed' or dst in ('NO_REPLY_NEEDED', 'RECORD_ONLY'):
            counts['no_reply_count'] += 1
        elif cat == 'low_risk_candidate' or acand:
            counts['low_risk_candidate_count'] += 1
        elif cat == 'forced_blocked' or dst == 'BLOCKED_HIGH_RISK' or rlvl == 'R4':
            counts['forced_blocked_count'] += 1
        elif cat in ('revoked_by_self_reply', 'revoked_by_takeover') or dst in ('ALREADY_REPLIED', 'MANUAL_TAKEOVER'):
            counts['revoked_by_human_count'] += 1
        else:
            counts['manual_review_count'] += 1
        if sh.get('estimated_model_call_saved'):
            counts['estimated_model_calls_saved'] += 1

    corrected = int(db.execute("SELECT count(*) FROM decision_feedback WHERE active=1 AND feedback_type IN ('wrong_decision','risk_too_low','risk_too_high')").fetchone()[0] or 0)
    return {
        'ok': True,
        'window_days': int(days),
        'shadow_mode_only': True,
        'real_auto_send_enabled': False,
        'real_messages_sent': 0,
        'is_estimate': True,
        'accuracy_verified_by_feedback': (corrected > 0),
        'user_corrected_count': corrected,
        'note': '以上节省调用次数为估算值，未经真实人工反馈校验前不虚构准确率；本模式绝不触发真实钉钉发送。',
        **counts,
    }


def replay_historical_decisions_isolated(db, limit=500):
    """P1-05 & Section 21: Offline historical decision replay on a DB (or read-only copy) with ZERO writes
    to live `decision_queue`! Strictly separates event-level vs batch-level counters so ALL totals reconcile."""
    rooms = [int(r[0]) for r in db.execute("SELECT id FROM conversations ORDER BY id ASC").fetchall()]
    stats = {
        'ok': True,
        'isolated_replay': True,
        'desensitized': True,
        'cloud_calls': 0,
        'real_messages_sent': 0,
        # Event-level counters (effective_events_scanned == self_events_count + peer_events_count + other_non_peer_events_count)
        'effective_events_scanned': 0,
        'self_events_count': 0,
        'peer_events_count': 0,
        'other_non_peer_events_count': 0,
        # Batch-level counters (ALL mutually exclusive primary buckets sum == peer_batches_evaluated!)
        'peer_batches_evaluated': 0,
        'record_only_or_non_actionable_batches': 0,
        'no_reply_needed_batches': 0,
        'suggest_reply_batches': 0,
        'manual_review_batches': 0,
        'clarification_or_wait_batches': 0,
        'blocked_high_risk_batches': 0,
        # Orthogonal batch-level dimension metrics (explicitly reconciled with by_risk_level / auto_reply_candidate!)
        'high_risk_batches': 0,            # Exact sum: by_risk_level['R3'] + by_risk_level['R4']
        'low_risk_candidate_batches': 0,
        'insufficient_evidence_batches': 0,
        # Backward-compatible batch-level aliases (NEVER mix events + batches!)
        'backfill_or_non_actionable_count': 0,
        'no_reply_needed_count': 0,
        'suggest_reply_count': 0,
        'high_risk_count': 0,
        'manual_review_count': 0,
        'low_risk_candidate_count': 0,
        'insufficient_evidence_count': 0,
        'by_decision_status': {},
        'by_risk_level': {},
        'by_priority_level': {},
        'by_msg_type': {},
        'accounting_reconciled': False,
    }
    scanned = 0
    for rid in rooms:
        evs = _fetch_room_context_events(db, rid, limit=200)
        if not evs:
            continue
        i = 0
        while i < len(evs) and scanned < int(limit):
            e = evs[i]
            scanned += 1
            stats['effective_events_scanned'] += 1
            if e['direction'] == 'self':
                stats['self_events_count'] += 1
                i += 1
                continue
            if e['direction'] != 'other':
                stats['other_non_peer_events_count'] += 1
                i += 1
                continue
            batch_ids = [e['event_id']]
            stats['peer_events_count'] += 1
            j = i + 1
            while j < len(evs) and scanned < int(limit) and evs[j]['direction'] == 'other' and _same_speaker(e, evs[j]):
                batch_ids.append(evs[j]['event_id'])
                scanned += 1
                stats['effective_events_scanned'] += 1
                stats['peer_events_count'] += 1
                j += 1
            res = decide_for_room(db, rid, target_event_ids=batch_ids, persist=False, replay_mode=True)
            if res.get('ok') and not res.get('skipped'):
                stats['peer_batches_evaluated'] += 1
                dst = res['decision_status']
                rl = res['risk_level']
                pl = res['priority_level']
                mt = res['primary_msg_type']
                stats['by_decision_status'][dst] = stats['by_decision_status'].get(dst, 0) + 1
                stats['by_risk_level'][rl] = stats['by_risk_level'].get(rl, 0) + 1
                stats['by_priority_level'][pl] = stats['by_priority_level'].get(pl, 0) + 1
                stats['by_msg_type'][mt] = stats['by_msg_type'].get(mt, 0) + 1
                # Mutually exclusive primary disposition partition
                if dst in ('RECORD_ONLY', 'ALREADY_REPLIED', 'CANCELLED', 'EXPIRED', 'SUPERSEDED', 'MANUAL_TAKEOVER'):
                    stats['record_only_or_non_actionable_batches'] += 1
                elif dst == 'NO_REPLY_NEEDED':
                    stats['no_reply_needed_batches'] += 1
                elif dst in ('SUGGEST_REPLY', 'DRAFT_RECOMMENDED'):
                    stats['suggest_reply_batches'] += 1
                elif dst in ('MANUAL_REVIEW', 'URGENT_MANUAL'):
                    stats['manual_review_batches'] += 1
                elif dst == 'BLOCKED_HIGH_RISK':
                    stats['blocked_high_risk_batches'] += 1
                else:
                    stats['clarification_or_wait_batches'] += 1
                # Orthogonal dimensions (strictly reconciled!)
                if rl in ('R3', 'R4'):
                    stats['high_risk_batches'] += 1
                if res.get('auto_reply_candidate'):
                    stats['low_risk_candidate_batches'] += 1
                if dst in ('NEED_CLARIFICATION', 'WAIT_FULL_CONTENT') or any(rk['risk_code'] in ('unverified_speaker_identity', 'ambiguous_intent') for rk in (res.get('risks') or [])):
                    stats['insufficient_evidence_batches'] += 1
            i = j

    # Sync batch-level aliases & verify strict accounting invariants
    stats['backfill_or_non_actionable_count'] = stats['record_only_or_non_actionable_batches']
    stats['no_reply_needed_count'] = stats['no_reply_needed_batches']
    stats['suggest_reply_count'] = stats['suggest_reply_batches']
    stats['high_risk_count'] = stats['high_risk_batches']
    stats['manual_review_count'] = stats['manual_review_batches']
    stats['low_risk_candidate_count'] = stats['low_risk_candidate_batches']
    stats['insufficient_evidence_count'] = stats['insufficient_evidence_batches']

    ev_sum_ok = (stats['effective_events_scanned'] == stats['self_events_count'] + stats['peer_events_count'] + stats['other_non_peer_events_count'])
    b_tot = stats['peer_batches_evaluated']
    part_sum = (
        stats['record_only_or_non_actionable_batches']
        + stats['no_reply_needed_batches']
        + stats['suggest_reply_batches']
        + stats['manual_review_batches']
        + stats['clarification_or_wait_batches']
        + stats['blocked_high_risk_batches']
    )
    hr_exact = (stats['high_risk_batches'] == stats['by_risk_level'].get('R3', 0) + stats['by_risk_level'].get('R4', 0))
    dist_ok = (
        sum(stats['by_decision_status'].values()) == b_tot
        and sum(stats['by_risk_level'].values()) == b_tot
        and sum(stats['by_priority_level'].values()) == b_tot
        and sum(stats['by_msg_type'].values()) == b_tot
        and part_sum == b_tot
    )
    stats['accounting_reconciled'] = bool(ev_sum_ok and hr_exact and dist_ok)
    return stats


# ── CLI Entrypoint for Native macOS Workbench (`decision_panel.inc`) ──

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default=os.environ.get('XINJIAN_CONTACTS_DB') or None)
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_inb = sub.add_parser('inbox')
    p_inb.add_argument('--bucket', default='all')
    p_inb.add_argument('--limit', type=int, default=100)

    p_rp = sub.add_parser('room-decision')
    p_rp.add_argument('--room', type=int, required=True)

    p_dr = sub.add_parser('decide-room')
    p_dr.add_argument('--room', type=int, required=True)
    p_dr.add_argument('--force', type=int, default=0)

    p_act = sub.add_parser('action')
    p_act.add_argument('--id', type=int, required=True)
    p_act.add_argument('--op', required=True)
    p_act.add_argument('--note', default='')
    p_act.add_argument('--snooze', type=int, default=30)

    p_tk = sub.add_parser('takeover')
    p_tk.add_argument('--scope', choices=('room', 'person', 'batch'), default='room')
    p_tk.add_argument('--scope-id', type=int, required=True)
    p_tk.add_argument('--mode', default='15m')
    p_tk.add_argument('--reason', default='本人工作台手动接管')

    p_rtk = sub.add_parser('release-takeover')
    p_rtk.add_argument('--scope', choices=('room', 'person', 'batch'), default='room')
    p_rtk.add_argument('--scope-id', type=int, required=True)

    p_fb = sub.add_parser('feedback')
    p_fb.add_argument('--type', required=True)
    p_fb.add_argument('--decision', type=int, default=None)
    p_fb.add_argument('--room', type=int, default=None)
    p_fb.add_argument('--person', type=int, default=None)
    p_fb.add_argument('--note', default='')

    p_gp = sub.add_parser('get-policy')
    p_gp.add_argument('--room', type=int, default=None)
    p_gp.add_argument('--person', type=int, default=None)

    p_sp = sub.add_parser('save-policy')
    p_sp.add_argument('--scope', choices=('global', 'category', 'person', 'room'), default='global')
    p_sp.add_argument('--scope-key', default='global')
    p_sp.add_argument('--json', required=True)

    p_sh = sub.add_parser('shadow-report')
    p_sh.add_argument('--days', type=int, default=1)

    p_rep = sub.add_parser('replay-history')
    p_rep.add_argument('--limit', type=int, default=500)

    p_bg = sub.add_parser('bg-tick')
    p_bg.add_argument('--batch-size', type=int, default=20)

    args = ap.parse_args()
    dbp = Path(args.db or str(config.db_path())).resolve()
    if not dbp.exists():
        print(json.dumps({'ok': False, 'error_code': 'db_missing', 'error': '数据库不存在，已安全暂停且不创建空库'}, ensure_ascii=False))
        sys.exit(2)

    ro = args.cmd in ('inbox', 'room-decision', 'get-policy', 'shadow-report', 'replay-history')
    import config as _cfg
    con = _cfg.open_unified_db(dbp, readonly=ro, timeout=5.0)
    if not ro:
        install_decision_tables(con)

    try:
        if args.cmd == 'inbox':
            out = list_decision_inbox(con, bucket=args.bucket, limit=args.limit)
        elif args.cmd == 'room-decision':
            out = get_room_decision_panel(con, args.room)
        elif args.cmd == 'decide-room':
            out = decide_for_room(con, args.room, force_recompute=bool(args.force), actor='workbench_user')
        elif args.cmd == 'action':
            out = update_decision_user_action(con, args.id, args.op, note=args.note, snooze_minutes=args.snooze)
        elif args.cmd == 'takeover':
            out = set_manual_takeover(con, args.scope, args.scope_id, mode=args.mode, reason=args.reason)
        elif args.cmd == 'release-takeover':
            out = release_manual_takeover(con, scope_type=args.scope, scope_id=args.scope_id)
        elif args.cmd == 'feedback':
            out = record_decision_feedback(con, args.type, decision_id=args.decision, room_id=args.room, person_id=args.person, note=args.note)
        elif args.cmd == 'get-policy':
            out = {'ok': True, 'policy': resolve_effective_policy(con, room_id=args.room, person_id=args.person)}
        elif args.cmd == 'save-policy':
            patch = json.loads(args.json)
            if args.scope == 'global':
                out = {'ok': True, 'policy': save_global_policy(con, patch)}
            elif args.scope == 'room':
                out = save_room_policy(con, int(args.scope_key), patch)
            else:
                out = save_person_or_category_policy(con, args.scope, args.scope_key, patch)
        elif args.cmd == 'shadow-report':
            out = get_shadow_run_report(con, days=args.days)
        elif args.cmd == 'replay-history':
            out = replay_historical_decisions_isolated(con, limit=args.limit)
        elif args.cmd == 'bg-tick':
            out = run_background_decision_tick(con, batch_size=args.batch_size)
        else:
            out = {'ok': False, 'error': 'unknown_cmd'}
        print(json.dumps(out, ensure_ascii=False))
    finally:
        con.close()


if __name__ == '__main__':
    main()
