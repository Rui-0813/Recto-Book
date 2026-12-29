"""「问 AI」带本章图片的测试 —— 不联网、不花钱。

覆盖：
    1. 关闭/不传 images 时，请求形状和原来完全一样（纯文本 prompt）
    2. 打开开关：本地 /media 图片转成 data URL，以多模态 messages 发送
    3. 模型不支持视觉时返回 ai.vision_unsupported，不调用模型
    4. 远程 URL / 不存在 / 路径穿越一律忽略

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_ask_images.py
"""

from __future__ import annotations

import base64
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import api, paths  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


class FakeEngine:
    name = "fake"
    last_meta = {"usd": 0.001, "cost_known": True}

    def __init__(self):
        self.prompts: list[str] = []
        self.messages: list = []

    def ask(self, prompt, *, timeout=180):
        self.prompts.append(prompt)
        return "text answer"

    def ask_with_cost(self, prompt, *, timeout=180):
        self.prompts.append(prompt)
        return "text answer", 0.001

    def ask_messages_with_cost(self, messages, *, timeout=180):
        self.messages.append(messages)
        return "vision answer", 0.002


def main() -> int:
    old_root = paths.library_root
    old_get = api._get_engine
    old_vision = api.vision_status
    try:
        with tempfile.TemporaryDirectory(prefix="ask-images-") as tmp:
            root = Path(tmp)
            sid = "a" * 32
            media_dir = root / "media" / sid
            media_dir.mkdir(parents=True)
            (media_dir / "pic.png").write_bytes(PNG_1X1)
            paths.library_root = lambda: root

            print("── 1. 不传 images：保持纯文本请求 ──────────────────")
            eng = FakeEngine()
            api._get_engine = lambda: eng
            api.vision_status = lambda: {"status": "yes", "model": "v"}
            out = api.ai_ask("选中的话", [], "解释一下", "本章正文")
            check(out.get("answer") == "text answer"
                  and len(eng.prompts) == 1 and not eng.messages,
                  "无图片时走原来的 ask_with_cost(prompt)", str(out))
            check("本章图片" not in eng.prompts[0],
                  "提示词里没有多出图片说明")

            print("\n── 2. 打开开关：图片进入多模态上下文 ────────────────")
            eng = FakeEngine()
            api._get_engine = lambda: eng
            out = api.ai_ask(
                "选中的话", [{"role": "user", "text": "上一轮"}],
                "图里是什么", "本章正文",
                images=[{"src": f"/media/{sid}/pic.png", "alt": "封面"}],
            )
            check(out.get("answer") == "vision answer"
                  and out.get("cost") == 0.002
                  and out.get("cost_known") is True,
                  "走 ask_messages_with_cost，返回答案与费用", str(out))
            check(len(eng.messages) == 1 and not eng.prompts,
                  "文本 prompt 没有被重复发送")
            msgs = eng.messages[0]
            parts = msgs[0]["content"]
            check(msgs[0]["role"] == "user" and isinstance(parts, list)
                  and parts[0]["type"] == "text"
                  and parts[1]["type"] == "image_url",
                  "user content 是多模态片段数组",
                  str([p.get("type") for p in parts]))
            check("选中的话" in parts[0]["text"]
                  and "本章正文" in parts[0]["text"]
                  and "1 张图片" in parts[0]["text"],
                  "提示词包含选中段、上下文和图片说明",
                  parts[0]["text"][:200])
            url = parts[1]["image_url"]["url"]
            check(url.startswith("data:image/png;base64,"),
                  "本地图片转成 data URL", url[:32])

            print("\n── 3. 模型不支持视觉：明确报错、不调用模型 ──────────")
            eng = FakeEngine()
            api._get_engine = lambda: eng
            api.vision_status = lambda: {"status": "no", "model": "text-only"}
            out = api.ai_ask(
                "话", [], "问", "上下文",
                images=[f"/media/{sid}/pic.png"],
            )
            check(out.get("code") == "ai.vision_unsupported"
                  and out.get("params", {}).get("model") == "text-only"
                  and not eng.messages and not eng.prompts,
                  "视觉不支持时返回错误码且没发请求", str(out))

            print("\n── 4. 只接受本地 /media、/tutorial 图片 ────────────")
            eng = FakeEngine()
            api._get_engine = lambda: eng
            api.vision_status = lambda: {"status": "yes", "model": "v"}
            out = api.ai_ask(
                "话", [], "问", "上下文",
                images=[
                    "https://evil.example/x.png",
                    "/media/../../../secret.png",
                    f"/media/{sid}/../pic.png",
                    f"/media/{sid}/missing.png",
                ],
            )
            check(out.get("answer") == "text answer"
                  and not eng.messages and len(eng.prompts) == 1
                  and "本章图片" not in eng.prompts[0],
                  "非法/远程/缺失图片被忽略，退回纯文本", str(out))
    finally:
        paths.library_root = old_root
        api._get_engine = old_get
        api.vision_status = old_vision

    print()
    if failures:
        print(f"失败 {len(failures)} 项：")
        for item in failures:
            print("  -", item)
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
