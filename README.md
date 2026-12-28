# Recto

把 AI 对话渲染成一本可以翻阅、划线、批注的书。  
*Turn AI conversations into a book you can read, annotate, and keep.*

Recto 不是聊天客户端，也不训练模型。它只做四件事：把对话整理成内容、
给内容排成书、允许你在书上做标注、把这一切呈现出来。

## 快速开始（开发模式）

```bash
# 运行时只依赖标准库 + pypdfium2（解析 PDF）
python -m pip install -r requirements.txt

# 开发模式读仓库里的 library/
python -X utf8 run.py
```

浏览器会打开 `http://127.0.0.1:8765/`。  
如果想用打包版的数据目录：

```bash
set ACB_LIBRARY=%APPDATA%\ai-chat-book\library
python -X utf8 run.py
```

> Windows 上不要敲裸 `py`，也不要把 `.py` 文件交给系统关联程序打开 ——
> 那会触发 Microsoft Store 的 Python 安装器。用完整的解释器路径。

## 数据放在哪

| 模式 | 位置 |
| --- | --- |
| 开发 | `<仓库>/library/` |
| 打包版 | `%APPDATA%\ai-chat-book\library\` |
| 覆盖 | `ACB_LIBRARY`（书库）、`ACB_HOME`（整个数据根） |

`library/` 里最重要的三个文件：

- `content.json` —— 内容层，导入时生成；
- `structure.json` —— 结构层，AI 可以整体重算；
- `annotations.json` —— **标注层，用户数据，永不自动重建**。

每次覆盖标注前都会在 `library/backups/` 留一份带时间戳的备份；
备份失败会直接中止保存。

## Claude Code 会话存档

Claude Code 默认只保留 30 天聊天记录（`cleanupPeriodDays`）。Recto 的
Claude Code 书是实时读取 `~/.claude/projects` 的，源文件被清理后正文就没了。

默认情况下，Recto 每次启动会把 Claude Code 会话增量复制到
`library/claude-backups/`；源文件缺失时，来源适配器会自动回退到存档。
设置里可以关闭自动备份，也可以右键任意一本 Claude Code 书 →
「固定这本书（备份源会话）」只备份重要的书。

第一次启动会弹窗询问是否保持自动备份，并提示把
`"cleanupPeriodDays": 36500` 写进 `~/.claude/settings.json`。

目前内置的 CLI 来源有四个：Claude Code（`~/.claude/projects/*/*.jsonl`）、
Codex CLI（`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`，含
`archived_sessions/`）、Kimi Code（`~/.kimi-code/sessions/*/*/agents/main/
wire.jsonl` + Kimi 桌面 Work 的 `daimon-share` 根目录）和 Gemini CLI
（`~/.gemini/tmp/*/chats/session-*.jsonl`）。

Kimi 的 `wire.jsonl` 是协议事件流；Gemini 的 session 是**追加式操作日志**
（`$patch` / `$rewindTo` / `$set`），适配器按 Gemini CLI 自己的重放语义
还原用户消息、AI 正文、思考和工具调用。书架上每本书会标出它来自哪个 CLI。

Kimi Code 的**官方导出 ZIP** 也可以直接从「导入…」导入（一个 ZIP 一本书）。
更多客户端的本地路径与完整度见 `docs/ai-client-storage.md`。

## 架构：四层 + 四道接缝

```
内容层  book/model.py        Block / SourceSession
结构层  book/model.py        Book / Section / Library
标注层  book/model.py        Annotation（双 selector：位置 + 引文）
呈现层  web/                 零构建的原生 ES Module
```

四道可替换的接缝：

| 接缝 | 目录 |
| --- | --- |
| 数据来源 | `book/sources/`（Claude Code / Kimi Code / Gemini / 导入 / 书内对话 / 教程） |
| 外壳 | `run.py`（本地 HTTP 服务 + 浏览器） |
| 呈现 | `web/`（滚动 / 翻页） |
| AI 引擎 | `book/engine/` |

## 测试

项目没有 pytest，测试是独立脚本，逐个跑：

```bash
for f in tests/test_*.py; do python -X utf8 "$f" || break; done
```

测试**不读写真实书库**：需要数据的地方自己建临时目录、临时 fixture。
`tests/test_annotations.py` 和 `tests/test_parse.py` 曾经依赖本机真实会话，
2026-11-29 已改成完全自包含。

## 本地接口的安全边界

服务只绑 `127.0.0.1`，但这还不够（DNS rebinding 能让攻击页面的 URL
解析到本机）。所有 `/api/*` 请求统一过三道闸：

1. `Host` 必须是 `127.0.0.1` / `localhost` / `[::1]`，端口必须是实际监听端口；
2. 写请求的 `Origin` 必须是本应用（书签导入另有域名白名单 + token）；
3. 写请求必须是 `application/json`（原始文件上传和退出接口除外）。

远程图片下载只允许公网 http/https：域名解析结果里只要有一个内网地址就
拒绝，重定向逐跳重新校验。

## 打包

```bash
# Windows 目录版 + portable zip；加 --installer 出 Inno Setup 安装包
python -X utf8 tools/build_windows.py --installer

# MSIX（Microsoft Store）
python -X utf8 tools/build_msix.py \
  --identity Recto.Recto-AIChatBook \
  --publisher "CN=537D3B5E-…" \
  --display-name "Recto Book"
```

版本号要同时改 `book/__init__.py`、`installer/ai-chat-book.iss`、
产物文件名和 MSIX 的 `Version`。
