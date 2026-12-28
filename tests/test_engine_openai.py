"""OpenAI 兼容引擎的测试 —— **不联网**。

把 ``urllib.request.urlopen`` 换成一个假的，断言的是：
请求形状对不对、usage 有没有归一、错误信息有没有泄露 key、SSE 解析对不对。

零第三方依赖，直接跑：

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_engine_openai.py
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

# Windows 控制台默认 GBK，中文在别的终端里会变乱码；统一按 UTF-8 输出。
try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import price_catalog, pricing  # noqa: E402
from book.engine import providers  # noqa: E402
from book.engine.base import Engine  # noqa: E402
from book.engine.openai_compat import OpenAICompatEngine, _normalize_usage  # noqa: E402

KEY = "sk-test-123456"
captured: dict = {}
failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class FakeResp:
    """够 urlopen 的返回用：read() + 上下文管理器 + 按行迭代。"""

    def __init__(self, payload=None, *, lines=None):
        self.body = (json.dumps(payload, ensure_ascii=False).encode("utf-8")
                     if payload is not None else b"")
        self.lines = lines or []

    def read(self) -> bytes:
        return self.body

    def __iter__(self):
        return iter(self.lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def patch_urlopen(handler):
    """把 urlopen 换成 handler(captured)；返回原函数用于还原。"""
    original = urllib.request.urlopen

    def fake(req, timeout=None):
        captured["url"] = req.full_url
        captured["headers"] = {k.lower(): v for k, v in req.headers.items()}
        captured["body"] = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = timeout
        return handler(captured)

    urllib.request.urlopen = fake
    return original


def make_engine() -> OpenAICompatEngine:
    return OpenAICompatEngine(
        base_url="https://api.example.com/v1",
        model="deepseek-chat",
        api_key=KEY,
        provider="deepseek",
        label="测试服务",
    )


def completion(text: str, usage: dict | None = None) -> dict:
    data = {"choices": [{"message": {"content": text}}]}
    if usage is not None:
        data["usage"] = usage
    return data


# ── 请求形状 ──────────────────────────────────────────────────────

def test_request_shape() -> None:
    original = patch_urlopen(lambda c: FakeResp(completion("  分章结果  ")))
    try:
        got = make_engine().ask("提示词")
        check(got == "分章结果", "ask 返回正文并去掉首尾空白", repr(got))
        check(captured["url"] == "https://api.example.com/v1/chat/completions",
              "URL 拼接正确", captured["url"])
        check(captured["headers"].get("authorization") == "Bearer " + KEY,
              "带上 Bearer 鉴权头")
        check(captured["headers"].get("content-type") == "application/json",
              "Content-Type 正确")
        check(captured["body"]["model"] == "deepseek-chat", "model 正确")
        check(captured["body"]["messages"][0]["content"] == "提示词",
              "提示词从 messages 进（不走命令行参数）")
        check(captured["body"]["stream"] is False, "非流式请求")
    finally:
        urllib.request.urlopen = original


def test_content_as_list() -> None:
    payload = {"choices": [{"message": {"content": [
        {"type": "text", "text": "甲"}, {"type": "text", "text": "乙"}]}}]}
    original = patch_urlopen(lambda c: FakeResp(payload))
    try:
        check(make_engine().ask("x") == "甲乙", "content 是数组时也能取全")
    finally:
        urllib.request.urlopen = original


def test_reasoning_fallback() -> None:
    payload = {"choices": [{"message": {"content": "",
                                        "reasoning_content": "推理结果"}}]}
    original = patch_urlopen(lambda c: FakeResp(payload))
    try:
        check(make_engine().ask("x") == "推理结果",
              "正文为空时退回 reasoning_content")
    finally:
        urllib.request.urlopen = original


# ── usage 归一与算钱 ──────────────────────────────────────────────

def test_usage_and_cost() -> None:
    # 固定成高峰价，避免测试结果随运行时刻红绿闪烁
    original_peak = pricing.is_peak
    pricing.is_peak = lambda at=None: True
    # 本机如果刷过价目（library/prices.json），DeepSeek 的价格会被覆盖，
    # 固定断言就失去意义。这个用例测的是「用 pricing 算钱」，钉死内置基线。
    original_catalog = price_catalog.load
    price_catalog.load = lambda root=None: {}
    original = patch_urlopen(lambda c: FakeResp(completion(
        "ok", {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000})))
    try:
        eng = make_engine()
        text, usd = eng.ask_with_cost("x")
        meta = eng.last_meta or {}
        check(text == "ok", "ask_with_cost 返回正文")
        check(meta["usage"] == {
            "input_tokens": 1_000_000,
            "output_tokens": 1_000_000,
            "cache_read_input_tokens": 0,
        }, "usage 归一成 pricing 认识的键")
        # Flash 高峰：输入 0.30 + 输出 1.20（美元/百万）
        check(abs(usd - 1.5) < 1e-9, "按价目表算出 $1.50", f"usd={usd}")
        check(meta["cost_known"] is True, "cost_known 为 True")
    finally:
        urllib.request.urlopen = original
        pricing.is_peak = original_peak
        price_catalog.load = original_catalog


def test_deepseek_cache_fields() -> None:
    norm = _normalize_usage({
        "prompt_tokens": 1000,
        "completion_tokens": 100,
        "prompt_cache_hit_tokens": 400,
    })
    check(norm["cache_read_input_tokens"] == 400,
          "DeepSeek 的 prompt_cache_hit_tokens 被识别")
    check(norm["input_tokens"] == 1000,
          "input_tokens 保持原值（命中部分已包含，不要再扣）")


def test_openai_cache_details() -> None:
    norm = _normalize_usage({
        "prompt_tokens": 800,
        "completion_tokens": 50,
        "prompt_tokens_details": {"cached_tokens": 300},
    })
    check(norm["cache_read_input_tokens"] == 300,
          "OpenAI 的 prompt_tokens_details.cached_tokens 被识别")


def test_unknown_model_cost() -> None:
    original_peak = pricing.is_peak
    pricing.is_peak = lambda at=None: True
    original = patch_urlopen(lambda c: FakeResp(completion(
        "ok", {"prompt_tokens": 10, "completion_tokens": 5})))
    try:
        eng = OpenAICompatEngine(base_url="https://api.example.com/v1",
                                 model="some-unknown-model",
                                 api_key=KEY, provider="custom", label="自定义")
        eng.ask("x")
        check(eng.last_meta["cost_known"] is False,
              "价目表里没有的模型标记为费用未知")
    finally:
        urllib.request.urlopen = original
        pricing.is_peak = original_peak


# ── 错误处理 ──────────────────────────────────────────────────────

def test_http_error_redacts_key() -> None:
    def handler(c):
        body = json.dumps({"error": {"message": "bad key " + KEY}}).encode()
        raise urllib.error.HTTPError(c["url"], 401, "Unauthorized", {},
                                     io.BytesIO(body))

    original = patch_urlopen(handler)
    try:
        make_engine().ask("x")
        check(False, "401 应该抛异常")
    except RuntimeError as e:
        msg = str(e)
        check("API key" in msg, "401 翻译成「API key 无效」", msg[:80])
        check(KEY not in msg, "错误信息里不出现明文 key")
        check("***" in msg, "key 被替换成 ***")
    finally:
        urllib.request.urlopen = original


def test_connection_error() -> None:
    def handler(c):
        raise urllib.error.URLError("connection refused")

    original = patch_urlopen(handler)
    try:
        make_engine().ask("x")
        check(False, "连接失败应该抛异常")
    except RuntimeError as e:
        check("连接" in str(e) and "connection refused" in str(e),
              "连接失败给出可读原因", str(e)[:80])
    finally:
        urllib.request.urlopen = original


def test_missing_config() -> None:
    cases = [
        (dict(base_url="", model="m", api_key="k"), "接口地址"),
        (dict(base_url="https://x/v1", model="", api_key="k"), "模型名"),
        (dict(base_url="https://x/v1", model="m", api_key=""), "API key"),
    ]
    for kwargs, want in cases:
        try:
            OpenAICompatEngine(**kwargs)
            check(False, f"缺 {want} 应该报错")
        except ValueError as e:
            check(want in str(e), f"缺 {want} 的报错指向正确字段", str(e)[:50])


def test_non_ascii_key_rejected() -> None:
    """中文占位符（"你的 key"）会被 HTTP 头拒收，要提前给出人话。"""
    try:
        OpenAICompatEngine(base_url="https://x/v1", model="m", api_key="你的 key")
        check(False, "中文占位符 key 应该报错")
    except ValueError as e:
        check("占位符" in str(e) and "ASCII" in str(e),
              "中文 key 的报错指向「占位符」", str(e)[:60])


def test_from_settings_missing_key() -> None:
    try:
        OpenAICompatEngine.from_settings({
            "provider": "deepseek", "base_url": "", "model": "", "api_key": "",
        })
        check(False, "from_settings 缺 key 应该报错")
    except ValueError as e:
        check("DeepSeek" in str(e) and "API key" in str(e),
              "from_settings 的报错包含服务商名和缺失字段", str(e)[:80])


# ── 流式 ──────────────────────────────────────────────────────────

def test_stream_sse() -> None:
    lines = [
        b'data: {"choices":[{"delta":{"content":"\xe4\xbd\xa0"}}]}\n',
        b'data: {"choices":[{"delta":{"content":"\xe5\xa5\xbd"}}]}\n',
        b'data: [DONE]\n',
    ]
    original = patch_urlopen(lambda c: FakeResp(lines=lines))
    try:
        got = "".join(make_engine().stream("x"))
        check(got == "你好", "SSE 片段拼成完整回答", repr(got))
        check(captured["body"]["stream"] is True, "流式请求带 stream=true")
        check(captured["headers"].get("accept") == "text/event-stream",
              "流式请求的 Accept 正确")
    finally:
        urllib.request.urlopen = original


def sse(*chunks: str) -> list[bytes]:
    """把若干 SSE data 行拼成 FakeResp 需要的 bytes 列表。"""
    return [("data: " + c + "\n").encode("utf-8") for c in chunks] + [
        b"data: [DONE]\n"]


def test_messages_payload() -> None:
    eng = make_engine()
    body = eng._payload([
        {"role": "system", "content": "你是编辑"},
        {"role": "user", "content": "第一问"},
        {"role": "assistant", "content": "第一答"},
        {"role": "user", "content": "第二问"},
    ], stream=True)
    check(len(body["messages"]) == 4, "messages 原样进请求")
    check(body["messages"][0]["role"] == "system", "system 消息保留")
    check(body["messages"][-1]["content"] == "第二问", "最后一轮内容正确")
    check(body["stream"] is True, "多轮流式请求仍带 stream=true")
    check("stream_options" not in body, "默认不擅自加 stream_options")


def test_default_engine_messages_fallback() -> None:
    """基类的默认实现：单条原样，多条加角色前缀。"""
    class Echo(Engine):
        name = "echo"

        def ask(self, prompt, *, timeout=180):
            self.seen = prompt
            return "答：" + prompt

    e = Echo()
    check(e.ask_messages([{"role": "user", "content": "你好"}]) == "答：你好",
          "单条 user 消息不加前缀")
    check(e.seen == "你好", "单条消息原样压成提示词")

    e.ask_messages([
        {"role": "user", "content": "甲"},
        {"role": "assistant", "content": "乙"},
    ])
    check(e.seen == "用户：甲\n\n助手：乙", "多条消息带角色前缀", repr(e.seen))

    events = list(e.stream_events([{"role": "user", "content": "嗨"}]))
    check([x["type"] for x in events] == ["delta", "done"],
          "默认流式退化成 delta + done")
    check(events[-1]["text"] == "答：嗨", "done 带完整文本")


def test_stream_events_usage() -> None:
    lines = sse(
        '{"choices":[{"delta":{"content":"你"},"finish_reason":null}]}',
        '{"choices":[{"delta":{"content":"好"},"finish_reason":"stop"}],'
        '"usage":{"prompt_tokens":100,"completion_tokens":20}}',
    )
    original = patch_urlopen(lambda c: FakeResp(lines=lines))
    original_peak = pricing.is_peak
    pricing.is_peak = lambda at=None: True
    try:
        events = list(make_engine().stream_events([
            {"role": "user", "content": "第一问"},
            {"role": "assistant", "content": "第一答"},
            {"role": "user", "content": "第二问"},
        ]))
        kinds = [e["type"] for e in events]
        check(kinds == ["delta", "delta", "done"], "事件顺序是 delta…done",
              str(kinds))
        check(events[0]["text"] == "你", "第一块正文")
        done = events[-1]
        check(done["text"] == "你好", "done 带完整回答")
        check(done["finish_reason"] == "stop", "finish_reason 被读出来")
        check(done["meta"]["usage"]["input_tokens"] == 100
              and done["meta"]["usage"]["output_tokens"] == 20,
              "usage 从流尾那块读出来", str(done["meta"]["usage"]))
        check(done["meta"]["cost_known"] is True, "费用可算")
        check(captured["body"].get("stream_options") ==
              {"include_usage": True}, "请求带 stream_options.include_usage")
        check(len(captured["body"]["messages"]) == 3, "多轮消息都进了请求")
    finally:
        urllib.request.urlopen = original
        pricing.is_peak = original_peak


def test_stream_events_error_line() -> None:
    msg = json.dumps({"error": {"message": "bad key " + KEY}})
    lines = sse(msg)
    original = patch_urlopen(lambda c: FakeResp(lines=lines))
    try:
        try:
            list(make_engine().stream_events([{"role": "user", "content": "x"}]))
            check(False, "流里的 error 事件应该抛异常")
        except RuntimeError as e:
            check(KEY not in str(e) and "***" in str(e),
                  "流中错误也抹掉 key", str(e)[:80])
    finally:
        urllib.request.urlopen = original


def test_stream_options_retry() -> None:
    """不认 stream_options 的服务商：400 → 去掉字段重试一次。"""
    calls: list[dict] = []
    lines = sse('{"choices":[{"delta":{"content":"好"},"finish_reason":"stop"}]}')

    def handler(c):
        calls.append(c["body"])
        if len(calls) == 1:
            body = json.dumps({"error": {
                "message": "unknown field stream_options"}}).encode()
            raise urllib.error.HTTPError(c["url"], 400, "Bad Request", {},
                                         io.BytesIO(body))
        return FakeResp(lines=lines)

    original = patch_urlopen(handler)
    try:
        events = list(make_engine().stream_events(
            [{"role": "user", "content": "x"}]))
        check(len(calls) == 2, "只重试一次", f"{len(calls)} 次请求")
        check("stream_options" in calls[0], "第一次请求带了 stream_options")
        check("stream_options" not in calls[1], "重试时去掉了 stream_options")
        check(events[-1]["type"] == "done", "重试后正常完成")
    finally:
        urllib.request.urlopen = original


def test_stream_no_retry_on_unrelated_400() -> None:
    calls: list[dict] = []

    def handler(c):
        calls.append(c["body"])
        body = json.dumps({"error": {"message": "model not found"}}).encode()
        raise urllib.error.HTTPError(c["url"], 400, "Bad Request", {},
                                     io.BytesIO(body))

    original = patch_urlopen(handler)
    try:
        try:
            list(make_engine().stream_events([{"role": "user", "content": "x"}]))
            check(False, "无关的 400 应该直接失败")
        except RuntimeError:
            pass
        check(len(calls) == 1, "不是 stream_options 的 400 不重试",
              f"{len(calls)} 次请求")
    finally:
        urllib.request.urlopen = original


def test_stream_empty_answer() -> None:
    original = patch_urlopen(lambda c: FakeResp(lines=sse(
        '{"choices":[{"delta":{},"finish_reason":"stop"}]}')))
    try:
        try:
            list(make_engine().stream_events([{"role": "user", "content": "x"}]))
            check(False, "空回答应该报错")
        except RuntimeError as e:
            check("空内容" in str(e), "空回答给出人话", str(e)[:60])
    finally:
        urllib.request.urlopen = original


# ── 设置读写 ──────────────────────────────────────────────────────

def test_settings_roundtrip() -> None:
    with tempfile.TemporaryDirectory() as d:
        providers.save({"provider": "deepseek", "api_key": KEY}, d)
        cfg = providers.load(d)
        check(cfg["provider"] == "deepseek", "设置写入并读回")
        check(cfg["api_key"] == KEY, "api_key 原样保存")
        check(cfg["engine"] == "openai-compat", "未写的字段保留默认值（v2 默认直连 API）")

        shown = providers.redacted(cfg)
        check(KEY not in shown["api_key"], "回显时 key 被遮蔽")
        check(shown["has_api_key"] is True, "回显时标记「已配置 key」")


def test_settings_broken_json() -> None:
    """手改 JSON 少个逗号时，诊断脚本要能指出是文件坏了。"""
    with tempfile.TemporaryDirectory() as d:
        p = providers.settings_path(d)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"api_key": "sk-1",}', encoding="utf-8")   # 多余逗号

        check(providers.load_error(d) is not None, "坏 JSON 能被识别")
        check(providers.load(d)["engine"] == "openai-compat",
              "坏 JSON 时 load 仍退回默认值（程序要能启动）")


def main() -> int:
    for fn in (
        test_request_shape,
        test_content_as_list,
        test_reasoning_fallback,
        test_usage_and_cost,
        test_deepseek_cache_fields,
        test_openai_cache_details,
        test_unknown_model_cost,
        test_http_error_redacts_key,
        test_connection_error,
        test_missing_config,
        test_non_ascii_key_rejected,
        test_from_settings_missing_key,
        test_stream_sse,
        test_messages_payload,
        test_default_engine_messages_fallback,
        test_stream_events_usage,
        test_stream_events_error_line,
        test_stream_options_retry,
        test_stream_no_retry_on_unrelated_400,
        test_stream_empty_answer,
        test_settings_roundtrip,
        test_settings_broken_json,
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
