#!/usr/bin/env python3
"""Single source of truth for the deployed build number.

The shipped .app is codesigned with CODE_BUILD_VERSION. Bumping it requires a
rebuild + re-sign of the formal app, so all Python modules must read the value
from here instead of hard-coding their own copy.

INCREMENT_LABELS records logic-only increments that did NOT change the shipped
app binary/signature (they only touched Python logic and CLI bridges).
"""
import hashlib as _hashlib
from pathlib import Path as _Path

PRODUCT_VERSION = '4.1'
CODE_BUILD_VERSION = '4085'
# P0/P1 8项专项整改 (逻辑增量): logic build revision synced with formal multi-account Build 4085.
LOGIC_BUILD_VERSION = '4085'
CORE_RUNTIME_FILES = (
    'auto_sync.py', 'background_sync.py', 'sync.py', 'history_governance.py', 'message_ledger.py',
    'autopilot.py', 'background_ops.py', 'inbox_pipeline.py', 'review_handoff.py', 'scoped_reply.py',
    'reply_execution.py', 'draft_session.py', 'window_recovery.py', 'build_version.py',
    'native_reply.py', 'native_multiroom.py', 'group_rules.py', 'conversation_guard.py', 'self_badge.py', 'passive_baseline.py',
    'reader_error.py', 'identity_policy.py',
    'account_registry.py', 'account_context.py', 'account_storage.py', 'account_guard.py',
    'account_migration.py', 'account_switch.py', 'account_ui_bridge.py',
    'account_identity_evidence.py',
)


def source_fingerprint():
    """SHA-256 fingerprint (16 hex) of the Python source files that make up the worker runtime.
    Computed on disk right now."""
    h = _hashlib.sha256()
    base = _Path(__file__).resolve().parent
    for name in CORE_RUNTIME_FILES:
        h.update(name.encode('utf-8'))
        h.update(b'\x00')
        try:
            h.update((base / name).read_bytes())
        except OSError:
            h.update(b'<missing>')
    return h.hexdigest()[:16]


# Captured at import time: the fingerprint of code actually loaded into this process.
LOADED_SOURCE_FINGERPRINT = source_fingerprint()

INCREMENT_LABELS = {
    '4035': '扁平 AXTable 会话列表能力探测与纯 AX 选中路径',
    '4036': '标题/预览严格分离、任务生命周期、授权 epoch、失败保护有界重试',
    '4037': '11.5px 行带偏差、历史批次覆盖守卫、重新授权、往返验证与探针安全',
    '4038': '被动收件、通知兜底实测、授权边界与连续未读任务',
    '4039': '连续来信分次捕获合批、草稿仅限本批、侧栏延迟观测核对',
    '4040': '本机被动收件、独立窗连续来信合批及实时账号核验',
    '4041': '弹窗唤醒被动列表采样、逐版本保留原文、延迟核对和授权前未读保护',
    '4042': '连发短时加采、已加载前一条无滚动衔接、多行预览单独核验',
    '4047': '零新增批次证据核验归档、GPT持久授权自动恢复、工作台三态真相展示、7类联系人继承与自然风险草稿',
    '4048': '第六阶段全链路无人值守稳定化：AI状态机与退避恢复、100例解析加固、后台任务过期治理、权限撤销隔离、统一消息台账、菜单栏常驻与磁盘恢复',
    '4049': '第六阶段第一轮专项返工：根除GPT无限恢复循环、真实休眠检测与有限退避、严格模型JSON解析拦截5类歧义/重复键/类型错误、后台稳定性核验',
    '4050': '第六阶段第二轮：全响应模型歧义/截断拦截（9类全覆盖）、正式应用覆盖一致性部署与版本详情、授权失效与人工审核分离、联系人统一授权与分类自动继承、菜单栏常驻自启与统一首页状态',
    '4051': '第六阶段第二轮专项返工：钥匙串SecAccess绑定WandDraft与静默恢复校验、工作台接入统一授权预览/应用与持久/限时切换、退出服务不撤销授权、全11类联系人分类继承、批量操作单事务原子回滚与暂停/预检误报修复',
    '4052': '第六阶段第三轮8项安全与执行专项整改：高风险草稿与真实发送权限彻底分离、强制执行人工审核与禁发决策、人工审核中心/输入框/弹窗全面打通、修复window_probe_ts过期致草稿未发与后台遮挡/非当前会话发送恢复、消除辅助功能权限缺失误报、支持10/30/60/120/240分钟临时授权时长调整与联系人多选批量操作正式界面',
    '4053': '第六阶段第四轮7项专项整改：批量授权严格限定选中联系人范围、重启后自动恢复联系人聊天基准、发送前实时重探真实窗口状态、历史异常草稿分类归档与人工审核兜底、统一授权页辅助功能状态准确化、更新连续对话回归测试与被遮挡/非当前会话收发核验',
    '4054': '第六阶段第五轮4项核心收尾：GPT授权按需隔离（仅记录/不回复/改非AI分类绝不擅自重启GPT）、联系人与群聊配置全事务原子回退（失败时GPT授权完整复原）、历史/超时人工审核不冻结后续低风险对话（保留待确认入口且send_uncertain仍严格阻断）、后台遮挡/跨会话/连续来信/自动发与人工审核验收',
    '4055': '第六阶段第六轮：AI自动发隔离人工审核结算、存量草稿联系人GPT隔离、回复自然度/防重复/联系人角色风格引擎、在线备份单文件化与孤立WAL清理、定时WAL检查点、网络断线重连自动恢复与脱敏诊断一键导出',
    '4056': '第六阶段第六轮专项修复：彻底封堵AI上下文越界（latest_batch/current_only云端提示词绝不注入included外历史消息，防重复仅基于included或本地后置处理）、人工审核与消息台账全链路一致（handle_review/popup/expiry/self_reply同步更新台账并自动自愈历史漂移）、WAL检查点默认PASSIVE无阻塞且busy/未完成诚实返回失败、脱敏诊断报告原子写入并禁止写失败假成功',
    '4057': '第六阶段P0并发与调度六项专项修复：修复生成中任务被重复调度误判中断、建立严格<=4全局并发任务池、修复会话调度前序无效任务导致后续有效任务漏选、强约束同联系人任务独占防重、连续来信合并与生成中旧任务立即失效禁发、人工审核与其他联系人分析及安全发送完全隔离',
    '4058': '第六阶段第一轮最终返工（6项P0/P1）：修复GPT完成瞬间与后台扫描竞态覆写（100次并发压测零覆写）、打通人工审核草稿SHA-256核验与原生session_switch安全切换（保草稿不丢且改字即阻断）、原生AXVerticalScrollBar多路径定位左侧不可见会话并记录结构化等待原因、GPT生成期间连续追加消息语义承接完整需求、真实WandDraft请求FIFO排队防误超时与防重复计费、窗口恢复后立即重探并重核聊天底部证据',
    '4059': '原生侧栏可见行扫描、审核草稿和会话绑定',
    '4060': '聊天底部证据与旧消息定位键补录',
    '4061': '历史同步缺口管理和版本诊断',
    '4062': '后台任务归档、同名会话隔离及源码指纹核对',
    '4063': '增量历史片段的去重与审核状态核对',
    '4064': '连续消息调度与原生窗口状态核验',
    '4065': '多会话调度及群聊发言人识别',
    '4066': '侧栏预览与群聊提及关系核对',
    '4067': '原生窗口可用状态刷新',
    '4068': '适配引用气泡和群聊连续对话',
    '4069': '钉钉重启后的账号复核、长会话识别',
    '4070': '首次创建账号指纹及会话基准恢复',
    '4071': '消息与入队记录同事务写入、近期任务恢复、收紧重启账号核验条件',
    '4082': '多账号独立存储、切换与历史只读迁移',
    '4083': '平台身份核验与账号绑定',
    '4084': '统一数据库入口、运行状态与账号缓存隔离',
    '4085': '新建账号初始化与回滚、有效身份时间校验和只读历史质量审计',
}


def increment_labels():
    return dict(INCREMENT_LABELS)
