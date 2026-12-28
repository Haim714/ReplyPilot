#!/usr/bin/env python3
"""Single source of truth for the deployed build number.

The shipped .app is codesigned with CODE_BUILD_VERSION. Bumping it requires a
rebuild + re-sign of the formal app, so all Python modules must read the value
from here instead of hard-coding their own copy.

INCREMENT_LABELS records logic-only increments that did NOT change the shipped
app binary/signature (they only touched Python logic and CLI bridges).
"""
CODE_BUILD_VERSION = '4054'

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
}


def increment_labels():
    return dict(INCREMENT_LABELS)
