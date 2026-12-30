# ReplyPilot · 信笺助手

[English](README_EN.md) · [隐私说明](PRIVACY.md) · [安全报告](SECURITY.md) · [变更记录](CHANGELOG.md)

ReplyPilot 是一个面向 macOS 钉钉桌面端的个人消息工作台。它通过辅助功能识别当前可访问的聊天内容，把消息存入本地 SQLite，再根据会话规则生成草稿、提交人工审核或执行获准的自动回复。不是钉钉官方产品。

例如，你可以给指定联系人准备回复草稿，由本人核对后发送。开启自动发送则可能以你的身份发出真实消息。请先使用测试账号，不要在重要会话中直接启用。

**发布范围**：开发源码和离线回归环境，不是完整安装包。暂不支持企业微信或飞书。最小化窗口、隐藏通知和界面改版都可能造成漏读；预览不等于完整正文。

## 安装开发环境

需要 macOS、Xcode Command Line Tools、Git 和 Python 3.12。`xcode-select -p` 可检查开发工具；未安装时运行 `xcode-select --install`。确认 `python3 --version` 后执行：

```sh
git clone https://github.com/Haim714/ReplyPilot.git
cd ReplyPilot
./scripts/check.sh
```

脚本先编译工作台与审核弹窗，再运行模拟消息样例和指定的离线测试。不会注册登录服务、发送钉钉消息或要求模型密钥。只编译可执行 `./scripts/build.sh`。构建结果在 `build/信笺助手.app`，不是已签名发行版，未打包监听器和完整收发工具链。

## 目录和配置

- `dingtalk_task/v4/`：原生工作台、消息同步、联系人和回复逻辑。`dingtalk_task/contacts.m` 是部分采集程序的依赖。
- `packaging/`：工作台与监听服务的配置模板。自建监听服务时，在本机副本中填入 `__V4_DIRECTORY__` 和 `__PYTHON_EXECUTABLE__` 的实际绝对路径，不要提交填好的副本。
- `XINJIAN_DATA_ROOT`：4.1（4085）账号注册库和独立账号数据的根目录，默认为 `~/Library/Application Support/ReplyPilot`。请事先创建目录；自定义时使用绝对路径，工作台与监听器必须一致。
- `XINJIAN_DB_ROOT`：旧版历史库目录，默认为 `~/Library/Application Support/ReplyPilot/History`。`XINJIAN_PROFILE` 选择旧版档案，不代替多账号身份核验。
- `XINJIAN_V4_DIR`：原生工作台查找脚本的目录。`REPLYPILOT_PYTHON` 指定本机解释器，`REPLYPILOT_APP` 指定部署工具使用的应用路径。

实机使用前应单独配置并核对本机权限、存储目录、模型服务和联系人授权。登录服务不一定继承终端环境。不要批量执行项目脚本：部分历史验收或部署工具会访问正式数据库、操作聊天窗口或重启服务。

## 开源许可

ReplyPilot 采用 [BSD 零条款许可证（0BSD）](LICENSE)。任何人都可以免费或收费使用、复制、修改和分发本项目，包括商用和闭源发布。无需署名，也无需公开修改后的源码。软件按现状提供，不附带担保。第三方组件和服务仍受其各自的许可和条款约束。
