"""检查 AI 引擎配置 —— 一条命令回答「到底配好了没有」。

    D:\\Myapps\\Python.3.14.6\\python.exe tools\\check_engine.py

它会：
1. 读出 library/settings.json（不存在就告诉你怎么建）
2. 显示服务商、地址、模型名；key 只显示尾号
3. 发一句 ping，报告延迟和模型回复
4. 如果配的是 v1 的 claude-cli，只检查命令行在不在 —— **不真调**，
   省掉那约 2 万 token 的固定开销

⚠ 不打印 key，也不写进任何日志。

路径全部从脚本自身位置推算，**在哪个目录下运行都可以**。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Windows 控制台默认 GBK；统一按 UTF-8 输出，免得中文变乱码
try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book.engine import providers  # noqa: E402
from book.engine.openai_compat import OpenAICompatEngine  # noqa: E402


def main() -> int:
    # 先查文件本身有没有写坏 —— 少了逗号会被 load() 静默当成「没有设置」，
    # 然后报「API key 未配置」，让人完全找错方向。
    broken = providers.load_error()
    if broken:
        print("[ERR] " + broken)
        print("请用记事本打开修好，常见原因：少了逗号、多了逗号、用了中文引号。")
        print("  " + str(providers.settings_path()))
        return 1

    cfg = providers.load()
    shown = providers.redacted(cfg)

    engine = str(cfg.get("engine") or "openai-compat")
    provider = str(cfg.get("provider") or "custom")
    preset = providers.preset(provider)
    path = providers.settings_path()

    print("配置文件：" + str(path))
    print(f"引擎：{engine}")
    print(f"服务商：{preset.get('label') or provider}")
    print(f"接口地址：{cfg.get('base_url') or preset.get('base_url') or '（空）'}")
    print(f"模型：{cfg.get('model') or preset.get('model') or '（空）'}")
    print(f"API key：{shown['api_key'] or '（未配置）'}")
    print()

    if not path.exists():
        print("[ERR] 还没有 settings.json。在下面这个路径建一个：")
        print("  " + str(path))
        print('内容示例：{"engine":"openai-compat","provider":"deepseek","api_key":"sk-..."}')
        print("（base_url / model 留空就用预设默认值）")
        return 1

    # v1：只检查 claude 命令行在不在，不实际调用（会花掉 2 万 token）
    if engine in ("claude-cli", "claude", "a"):
        from book.engine.cli_claude import find_claude
        try:
            exe = find_claude()
        except (OSError, RuntimeError) as e:
            # find_claude 现在抛带错误码的 UserRuntimeError（前端能翻成英文）；
            # 保留 OSError 兜底，命令行工具不该因为异常类型变了就崩。
            print("[ERR] " + str(e))
            return 1
        print("[OK] 找到 claude 命令行：" + exe)
        print("（未实际调用 —— CLI 每次启动都自带固定开销）")
        return 0

    try:
        eng = OpenAICompatEngine.from_settings(cfg)
    except ValueError as e:
        print("[ERR] " + str(e))
        return 1

    print("正在发一句 ping …")
    try:
        result = eng.test_connection()
    except Exception as e:
        print(f"[ERR] {type(e).__name__}: {e}")
        return 1

    print(f"[OK] 连接成功（{result['latency_ms']} ms）")
    print(f"     模型回复：{result['reply']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
