"""设置接口的测试 —— **不联网**。

覆盖三件事：
    1. GET 永远不回显完整 key（包括很短的 key）；
    2. 空 key / 掩码 = 保持原值，显式 clear 才清空；
    3. 连接测试的预期失败返回 ok:false，而不是抛 500。

零第三方依赖，直接跑：

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_settings_api.py
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import api  # noqa: E402
from book.engine import providers  # noqa: E402

KEY = "sk-test-123456"
captured: dict = {}
failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class FakeResp:
    def __init__(self, payload):
        self.body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def patch_urlopen(handler):
    """替换 urlopen；返回原函数用于还原。"""
    original = urllib.request.urlopen

    def fake(req, timeout=None):
        captured["url"] = req.full_url
        captured["headers"] = {k.lower(): v for k, v in req.headers.items()}
        captured["body"] = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = timeout
        return handler()

    urllib.request.urlopen = fake
    return original


def completion(text: str = "Pong!") -> dict:
    return {"choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2}}


def seed(root: str, **extra) -> None:
    cfg = {
        "engine": "openai-compat",
        "provider": "deepseek",
        "base_url": "https://api.example.com/v1",
        "model": "deepseek-chat",
        "api_key": KEY,
    }
    cfg.update(extra)
    providers.save(cfg, root)


def load(root: str) -> dict:
    return providers.load(root)


# ── GET /api/settings ─────────────────────────────────────────────

def test_payload_redacted() -> None:
    with tempfile.TemporaryDirectory() as d:
        seed(d)
        data = api.settings_payload(d)
        dumped = json.dumps(data, ensure_ascii=False)

        check(KEY not in dumped, "GET 响应里没有完整 key")
        check(data["settings"]["api_key"] != KEY, "回显的是掩码")
        check(data["settings"]["has_api_key"] is True, "has_api_key 为真")
        check(data["settings"]["engine"] == "openai-compat", "回显引擎")
        check("openrouter" in data["providers"], "预设里有 OpenRouter")
        check(all("pricing_url" in p for p in data["providers"].values()),
              "每个预设都有价格链接")
        check(data["ready"]["ok"] is True, "配置完整时 ready.ok")
        check(data["load_error"] is None, "正常文件没有 load_error")


def test_payload_language_defaults() -> None:
    """没有设置文件时，默认服务商跟着界面语言走。

    中文建议 DeepSeek，英文建议 OpenAI —— 这是产品决定，不是随手写的
    兜底值；改预设模型名时这条会一起提醒。
    """
    with tempfile.TemporaryDirectory() as d:
        zh = api.settings_payload(d, lang="zh")
        en = api.settings_payload(d, lang="en")

        check(zh["settings"]["provider"] == "deepseek", "中文默认 DeepSeek")
        check(zh["ready"].get("model") == providers.PROVIDERS["deepseek"]["model"],
              "中文默认模型跟随 DeepSeek 预设",
              str(zh["ready"].get("model")))
        check(en["settings"]["provider"] == "openai", "英文默认 OpenAI")
        check(en["settings"]["model"] == providers.PROVIDERS["openai"]["model"],
              "英文默认模型跟随 OpenAI 预设",
              str(en["settings"]["model"]))


def test_payload_short_key() -> None:
    """长度 ≤ 4 的 key 不能保留尾号，否则等于原样返回。"""
    with tempfile.TemporaryDirectory() as d:
        seed(d, api_key="abcd")
        data = api.settings_payload(d)
        check("abcd" not in json.dumps(data, ensure_ascii=False),
              "短 key 也不泄露")
        check(data["settings"]["api_key"] == "****", "短 key 全掩码")


def test_broken_json() -> None:
    with tempfile.TemporaryDirectory() as d:
        p = providers.settings_path(d)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"api_key": "sk-1",}', encoding="utf-8")

        data = api.settings_payload(d)     # 不能抛异常
        check(data["load_error"] is not None, "坏 JSON 能被识别")
        check(data["settings"]["engine"] == "openai-compat",
              "坏文件回退到 v2 默认引擎")


# ── POST /api/settings：key 合并 ──────────────────────────────────

def test_save_keeps_key() -> None:
    with tempfile.TemporaryDirectory() as d:
        seed(d)

        api.save_settings({"model": "deepseek-chat"}, d)
        check(load(d)["api_key"] == KEY, "字段缺失时保持 key")

        api.save_settings({"api_key": ""}, d)
        check(load(d)["api_key"] == KEY, "空字符串保持 key")

        masked = api.settings_payload(d)["settings"]["api_key"]
        api.save_settings({"api_key": masked}, d)
        check(load(d)["api_key"] == KEY, "回显掩码被当成「未修改」")

        api.save_settings({"api_key": "*" * 8}, d)
        check(load(d)["api_key"] == KEY, "纯星号被当成「未修改」")


def test_save_replace_and_clear() -> None:
    with tempfile.TemporaryDirectory() as d:
        seed(d)

        api.save_settings({"api_key": "sk-new-999"}, d)
        check(load(d)["api_key"] == "sk-new-999", "新 key 替换旧 key")

        api.save_settings({"clear_api_key": True}, d)
        check(load(d)["api_key"] == "", "clear_api_key 清空")
        check(api.settings_payload(d)["settings"]["has_api_key"] is False,
              "清空后 has_api_key 为假")

        try:
            api.save_settings({"clear_api_key": True, "api_key": "sk-x"}, d)
            check(False, "clear + 新 key 必须报错")
        except api.SettingsError:
            check(True, "clear + 新 key 报 SettingsError")
        check(load(d)["api_key"] == "", "报错时文件没被改动")


def test_save_validation() -> None:
    with tempfile.TemporaryDirectory() as d:
        seed(d)

        cases = [
            ("请求体不是对象", []),
            ("未知引擎", {"engine": "nope"}),
            ("未知服务商", {"provider": "nope"}),
            ("非 http 地址", {"base_url": "ftp://example.com/v1"}),
            # 末尾换行会被 strip（粘贴 URL 很常见），中间换行必须拒绝
            ("地址含换行", {"base_url": "https://exa\nmple.com/v1"}),
            ("地址带端点", {"base_url": "https://example.com/v1/chat/completions"}),
            ("中文 key", {"api_key": "你的 key"}),
            ("key 含空格", {"api_key": "sk a"}),
            ("超时不是数字", {"timeout": "abc"}),
            ("超时是 bool", {"timeout": True}),
            ("clear 不是 bool", {"clear_api_key": "yes"}),
        ]
        for label, patch in cases:
            try:
                api.save_settings(patch, d)
                check(False, label + " 必须报错")
            except api.SettingsError:
                check(True, label + " 被拒绝")

        check(load(d)["api_key"] == KEY, "校验失败不改动已存配置")


def test_save_unknown_fields_ignored() -> None:
    with tempfile.TemporaryDirectory() as d:
        seed(d)
        api.save_settings({"evil": "x", "clear_api_key": False}, d)
        cfg = load(d)
        check("evil" not in cfg, "未知字段不落盘")
        check("clear_api_key" not in cfg, "clear_api_key 不落盘")


def test_save_engine_alias_and_cache() -> None:
    with tempfile.TemporaryDirectory() as d:
        seed(d)

        api.save_settings({"engine": "c"}, d)
        check(load(d)["engine"] == "openai-compat", "别名 c → openai-compat")

        api.save_settings({"engine": "claude"}, d)
        check(load(d)["engine"] == "claude-cli", "别名 claude → claude-cli")

        sentinel = object()
        original = api._engine
        try:
            api._engine = sentinel
            api.save_settings({"engine": "openai-compat"}, d)
            check(api._engine is None, "保存后丢弃缓存的引擎")
        finally:
            api._engine = original


# ── POST /api/settings/test ──────────────────────────────────────

def test_test_success_uses_stored_key() -> None:
    with tempfile.TemporaryDirectory() as d:
        seed(d)
        original = patch_urlopen(lambda: FakeResp(completion()))
        try:
            res = api.test_settings({"model": "deepseek-chat"}, d)
        finally:
            urllib.request.urlopen = original

        check(res.get("ok") is True, "测试连接成功")
        check(res.get("model") == "deepseek-chat", "返回模型名")
        check(isinstance(res.get("latency_ms"), int), "返回延迟")
        check(captured["headers"].get("authorization") == "Bearer " + KEY,
              "用已存 key 发请求")
        check(captured["url"].endswith("/chat/completions"), "端点拼接正确")
        check(captured["body"].get("max_tokens") == 8, "ping 限制 max_tokens")


def test_test_unsaved_values_win() -> None:
    with tempfile.TemporaryDirectory() as d:
        seed(d)
        original = patch_urlopen(lambda: FakeResp(completion()))
        try:
            api.test_settings({
                "base_url": "https://other.example/v2",
                "model": "other-model",
            }, d)
        finally:
            urllib.request.urlopen = original

        check(captured["url"] == "https://other.example/v2/chat/completions",
              "测试用表单里的地址", captured["url"])
        check(captured["body"].get("model") == "other-model",
              "测试用表单里的模型")


def test_test_http_error_redacts_key() -> None:
    with tempfile.TemporaryDirectory() as d:
        seed(d)

        def boom():
            body = json.dumps({"error": {"message": "bad key " + KEY}}).encode()
            raise urllib.error.HTTPError(
                "https://api.example.com/v1/chat/completions", 401,
                "Unauthorized", {}, io.BytesIO(body))

        original = patch_urlopen(boom)
        try:
            res = api.test_settings({}, d)
        finally:
            urllib.request.urlopen = original

        dumped = json.dumps(res, ensure_ascii=False)
        check(res.get("ok") is False, "401 返回 ok:false")
        check(res.get("kind") == "connection", "401 归类为连接失败")
        check(KEY not in dumped, "错误信息里的 key 被抹掉")
        check("***" in res.get("error", ""), "错误信息含脱敏标记")


def test_test_connection_errors() -> None:
    with tempfile.TemporaryDirectory() as d:
        seed(d)

        original = patch_urlopen(lambda: (_ for _ in ()).throw(
            urllib.error.URLError("no route")))
        try:
            res = api.test_settings({}, d)
        finally:
            urllib.request.urlopen = original
        check(res.get("ok") is False and res.get("kind") == "connection",
              "URLError → connection")

        original = patch_urlopen(lambda: (_ for _ in ()).throw(TimeoutError()))
        try:
            res = api.test_settings({}, d)
        finally:
            urllib.request.urlopen = original
        check(res.get("ok") is False and "超时" in res.get("error", ""),
              "TimeoutError → 可读超时")


def test_test_config_errors_without_network() -> None:
    with tempfile.TemporaryDirectory() as d:
        # 缺 key：不能发请求
        original = patch_urlopen(lambda: (_ for _ in ()).throw(
            AssertionError("不该联网")))
        try:
            res = api.test_settings({
                "provider": "deepseek",
                "base_url": "https://api.example.com/v1",
                "model": "deepseek-chat",
                "api_key": "",
            }, d)
        finally:
            urllib.request.urlopen = original
        check(res.get("ok") is False and res.get("kind") == "config",
              "缺 key → 配置错误，不联网")

        # 中文 key
        res = api.test_settings({"api_key": "你的 key"}, d)
        check(res.get("ok") is False and res.get("kind") == "config",
              "中文 key → 配置错误")
        check("占位符" in res.get("error", "") or "ASCII" in res.get("error", ""),
              "提示「可能是占位符」")

        # CLI 引擎
        res = api.test_settings({"engine": "claude-cli"}, d)
        check(res.get("ok") is False and "CLI" in res.get("error", ""),
              "CLI 引擎不需要 API 测试")


def main() -> int:
    for fn in (
        test_payload_redacted,
        test_payload_language_defaults,
        test_payload_short_key,
        test_broken_json,
        test_save_keeps_key,
        test_save_replace_and_clear,
        test_save_validation,
        test_save_unknown_fields_ignored,
        test_save_engine_alias_and_cache,
        test_test_success_uses_stored_key,
        test_test_unsaved_values_win,
        test_test_http_error_redacts_key,
        test_test_connection_errors,
        test_test_config_errors_without_network,
    ):
        print(f"\n{fn.__name__}")
        fn()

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
