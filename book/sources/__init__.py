"""数据来源适配器。

每个来源把自家格式翻译成统一的 ``model.SourceSession``，
上层（pipeline / api / web）永远不需要知道原料长什么样。

目前已实现：

    claude_code      读 ~/.claude/projects/**/*.jsonl（只读）
    codex_cli        读 ~/.codex/sessions|archived_sessions/*.jsonl（只读）
    kimi_code        读 ~/.kimi-code 的 wire.jsonl 协议日志（只读）
    gemini_cli       读 ~/.gemini/tmp/*/chats/session-*.jsonl（只读）
    deepseek_harness 读 ~/.dsh 的 zstd 事件流（只读）
    imported         官方导出包 / 粘贴导入
    live             书内直接对话，library/live/<sid>.jsonl（可读写）

将来可加：Cursor / Cline / Continue 等其它本地格式
"""
