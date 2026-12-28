"""「当前模型能不能看图」的能力表测试 —— 纯静态表，不联网。

重点不是把每家的型号都列一遍，而是三态语义：
    yes  确定能看
    no   确定只看文字（只有这种情况才会拦发送）
    unknown  不确定 → 放行，让上游错误说话

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_vision.py
"""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import api, vision  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def test_known_models() -> None:
    print("── 1. 已知模型 ────────────────────────────────────")
    cases = [
        ("deepseek", "deepseek-flash", vision.STATUS_YES),
        ("deepseek", "deepseek-v4-flash-vision-exp", vision.STATUS_YES),
        ("deepseek", "deepseek-v4-pro", vision.STATUS_NO),
        ("deepseek", "deepseek-chat", vision.STATUS_NO),
        ("qwen", "qwen-plus", vision.STATUS_NO),
        ("qwen", "qwen-vl-max", vision.STATUS_YES),
        ("qwen", "qwen3-vl-plus", vision.STATUS_YES),
        ("kimi", "moonshot-v1-8k", vision.STATUS_NO),
        ("kimi", "moonshot-v1-8k-vision-preview", vision.STATUS_YES),
        ("zhipu", "glm-4-flash", vision.STATUS_NO),
        ("zhipu", "glm-4v-plus", vision.STATUS_YES),
        ("zhipu", "glm-4.5v", vision.STATUS_YES),
        ("openai", "gpt-5.5", vision.STATUS_YES),
        ("openai", "gpt-3.5-turbo", vision.STATUS_NO),
        ("anthropic", "claude-sonnet-5-5", vision.STATUS_YES),
        ("openrouter", "deepseek/deepseek-v4-pro", vision.STATUS_NO),
        ("openrouter", "openai/gpt-5.5", vision.STATUS_YES),
        ("doubao", "ep-20261027-abc", vision.STATUS_UNKNOWN),
        ("custom", "some-local-model", vision.STATUS_UNKNOWN),
        ("custom", "", vision.STATUS_UNKNOWN),
    ]
    for provider, model, want in cases:
        got = vision.capability(provider, model)["status"]
        check(got == want, f"{provider} / {model or '(空)'} → {want}", got)


def test_yes_beats_no() -> None:
    print("── 2. yes 优先于 no ───────────────────────────────")
    # 同时命中「moonshot-v1-8k」(no) 和「vision」(yes)，必须判 yes。
    check(vision.model_status("moonshot-v1-8k-vision-preview") == "yes",
          "视觉变体不会被文本型号前缀误判")
    # 同时命中「glm-4.5」(no) 和「glm-4.5v」(yes)。
    check(vision.model_status("glm-4.5v") == "yes",
          "glm-4.5v 不会被 glm-4.5 误伤")


def test_settings_capability() -> None:
    print("── 3. 设置 → 能力 ─────────────────────────────────")
    cap = vision.settings_capability(
        {"engine": "openai-compat", "provider": "deepseek", "model": ""})
    check(cap["status"] == "yes" and cap["model"] == "deepseek-flash",
          "空模型名回退到预设 deepseek-flash", str(cap))

    cap = vision.settings_capability(
        {"engine": "cli-claude", "provider": "anthropic", "model": "claude-sonnet-5-5"})
    check(cap["status"] == "no",
          "CLI 引擎会把 content 压成字符串 → 不支持图片", str(cap))

    cap = vision.settings_capability(
        {"engine": "openai-compat", "provider": "deepseek", "model": "deepseek-v4-pro"})
    check(cap["status"] == "no", "deepseek-v4-pro 明确不支持", str(cap))


def test_settings_payload_has_vision() -> None:
    print("── 4. /api/settings 带 vision ─────────────────────")
    with tempfile.TemporaryDirectory() as td:
        payload = api.settings_payload(root=td)
    cap = payload.get("vision") or {}
    check(cap.get("status") in ("yes", "no", "unknown"),
          "settings payload 里有 vision.status", str(cap))
    check(cap.get("model") == "deepseek-flash",
          "默认配置解析到 deepseek-flash", str(cap))


def main() -> int:
    test_known_models()
    test_yes_beats_no()
    test_settings_capability()
    test_settings_payload_has_vision()
    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败：")
        for f in failures:
            print("  -", f)
        return 1
    print("[PASS] 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
