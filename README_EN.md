# ReplyPilot

[中文](README.md) · [Privacy](PRIVACY.md) · [Security](SECURITY.md) · [Changes](CHANGELOG.md)

ReplyPilot is a macOS desktop assistant for DingTalk. It reads accessible conversation content, stores messages in a local SQLite database, and applies per-conversation rules to drafts, manual review and optional automatic replies. This is an independent project, not an official DingTalk integration.

This repository contains **development sources**, not a complete installer. Visibility changes, minimized windows and client updates can interrupt capture. A notification preview is not a verified message. Automatic replies can send real messages under your identity. Use isolated test accounts first.

## Developer setup

Use macOS with Git, Python 3.12 and Xcode Command Line Tools. Check `xcode-select -p` and `python3 --version`. Install missing Apple developer tools with `xcode-select --install`.

```sh
git clone https://github.com/Haim714/ReplyPilot.git
cd ReplyPilot
./scripts/check.sh
```

The check builds the workbench and review helper, runs a synthetic example and selected offline tests. It does not install a login service, require a model key or send real messages. Run `./scripts/build.sh` for compilation only. The development bundle under `build/` does not package the full listener and messaging toolchain.

## Configuration

Sources live in `dingtalk_task/v4/`. Local packaging requires setting `__V4_DIRECTORY__` and `__PYTHON_EXECUTABLE__` in a private copy of the reader template under `packaging/`. Do not commit machine-specific settings. Use absolute paths and configure the same values for each process, including any login service.

- `XINJIAN_DATA_ROOT`: registry and per-account data root in 4.1 (4085), default `~/Library/Application Support/ReplyPilot`. Create it first and use the same absolute path for the app and listener.
- `XINJIAN_DB_ROOT`: legacy history directory, by default `~/Library/Application Support/ReplyPilot/History`. A legacy profile does not replace account verification.
- `XINJIAN_PROFILE`: account-specific database profile.
- `XINJIAN_V4_DIR`: script directory for the workbench.
- `REPLYPILOT_PYTHON` and `REPLYPILOT_APP`: interpreter and deployment bundle paths.

Review Accessibility permissions, account isolation and model configuration before live use. Do not run every script: legacy diagnostics and deployment utilities may access real data, switch chats or restart services.

## License

ReplyPilot uses the [BSD Zero Clause License (0BSD)](LICENSE). Anyone may use, copy, modify and distribute the software for any purpose, including commercial and closed-source releases, with or without a fee. Attribution and source disclosure are not required. The software is provided as is, without warranty. Third-party components and services remain subject to their own licenses and terms.
