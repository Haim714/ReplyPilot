# ReplyPilot · 数据与隐私 / Privacy

- 辅助功能可以读取窗口和通知，也可以操作输入框。只有在账号和组织政策允许时才能使用。代读可能改变未读状态。
- 会话内容、联系人、草稿、回执及诊断信息可能存在本机数据库、日志、临时文件与备份中。不要把它们加入版本控制。不能假定 SQLite 文件已加密。
- 使用云端模型时，所选消息、上下文和指令可能发送至配置的服务商并产生费用。脱敏不能保证覆盖所有敏感内容。使用前核对服务商、留存政策和授权；不允许外发的消息不要启用云分析。
- 停用时先关闭自动回复、云端授权及后台服务。撤销 macOS 辅助功能权限不会删除历史记录。需要清除时，在核对账号和保留要求后单独处理本地数据、备份、日志和钥匙串条目；云端记录需按服务商流程处理。

Accessibility access may read notifications, change unread status and operate the composer. Use only with permission. Local storage, temporary files, backups and logs can contain personal data. Do not assume database encryption. Cloud features may send context to the configured provider and incur charges. Disabling access does not erase existing data. Stop services before managing local copies, Keychain entries and provider retention separately.
