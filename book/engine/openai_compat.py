"""方案 C —— 直接用 API key 调任意 OpenAI 兼容接口。

为什么是「兼容」而不是「一家一个适配器」
--------------------------------------
DeepSeek、豆包、通义、Kimi、智谱的 ``/chat/completions`` 是同一个形状。
差异被收进 :mod:`book.engine.providers` 的一张表里，这里只写一次 HTTP。

为什么不用第三方 HTTP 库
------------------------
项目从第一天就是**零第三方依赖**（见 ``run.py`` 开头的说明）。
``urllib.request`` 够用，而且打包成 exe 时不用再处理依赖。

成本
----
``usage`` 里有每家自己的 token 口径，这里统一归一成 Anthropic 风格的
``input_tokens`` / ``output_tokens`` / ``cache_read_input_tokens``，
再交给 ``book/pricing.py`` 按价目表算钱。价目里没有的模型会返回
``cost_known = False`` —— **不要把它显示成 $0.00**，那是撒谎。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Iterator

from .. import pricing
from ..errors import UserRuntimeError, UserValueError
from . import providers
from .base import Engine


class ApiError(RuntimeError):
    """HTTP 层的失败 —— 除了人话，还带机器可读的状态和原文。

    为什么不能只有字符串：有些服务商不认 ``stream_options.include_usage``，
    会回 400。要知道「是不是这个字段导致的」，只能看响应详情；而原来的
    ``_open()`` 把 HTTPError 压成一句话，调用方没法判断该不该重试。

    ``code`` 是 HTTP 状态码（重试逻辑要看它）；给前端的错误码放在
    ``err_code`` —— 两者名字接近但含义不同，故意不合并。
    """

    def __init__(self, message: str, *, code: int = 0, detail: str = "",
                 label: str = "") -> None:
        super().__init__(message)
        self.code = int(code or 0)
        self.detail = detail or ""
        self.err_code = "engine.http"
        self.params = {
            "label": label or "",
            "status": self.code,
            "detail": self.detail,
        }


def _normalize_usage(raw: dict | None) -> dict:
    """把各家的 usage 统一成 pricing.py 认识的键。

    - OpenAI / 通义 / Kimi / 智谱：``prompt_tokens`` / ``completion_tokens``
    - DeepSeek 另给 ``prompt_cache_hit_tokens``
    - OpenAI 系的缓存命中在 ``prompt_tokens_details.cached_tokens``

    ⚠ DeepSeek 的 ``prompt_tokens`` **已经包含**缓存命中部分，
      ``pricing.cost_from_usage`` 会按模型名扣一次，这里不要再扣。
    """
    raw = raw if isinstance(raw, dict) else {}
    details = raw.get("prompt_tokens_details")
    details = details if isinstance(details, dict) else {}

    cached = details.get("cached_tokens")
    if cached is None:
        cached = raw.get("prompt_cache_hit_tokens")

    def _int(v) -> int:
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0

    return {
        "input_tokens": _int(raw.get("prompt_tokens")),
        "output_tokens": _int(raw.get("completion_tokens")),
        "cache_read_input_tokens": _int(cached),
    }


class OpenAICompatEngine(Engine):
    """把问题 POST 给任意一家 OpenAI 兼容接口。"""

    name = "openai-compat"

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str,
        timeout: float = 180,
        provider: str = "custom",
        label: str = "",
        extra_headers: dict | None = None,
    ):
        base_url = (base_url or "").strip().rstrip("/")
        model = (model or "").strip()
        api_key = (api_key or "").strip()
        if not base_url:
            raise UserValueError(
                "engine.missing_base_url",
                "没有配置接口地址（base_url）。打开设置填好后再试。")
        if not model:
            raise UserValueError(
                "engine.missing_model",
                "没有配置模型名。打开设置填好后再试。")
        if not api_key:
            raise UserValueError(
                "engine.missing_key",
                "没有配置 API key。打开设置填好后再试。")
        # HTTP 头只允许 latin-1。中文占位符（"你的 key"）会在这里变成一个
        # 莫名其妙的 UnicodeEncodeError，不如提前说清楚。
        if not api_key.isascii():
            raise UserValueError(
                "engine.key_non_ascii",
                "API key 里有非英文字符 —— 现在填的很可能是占位符。"
                "请到服务商控制台复制真实的 key（通常是一串 ASCII 字母数字）。"
            )

        self.base_url = base_url
        #: 拼死也别忘了 /chat/completions —— 各家的 base_url 都停在版本段
        self.endpoint = base_url + "/chat/completions"
        self.model = model
        self.api_key = api_key
        self.timeout = float(timeout or 180)
        self.provider = provider
        self.label = label or providers.preset(provider).get("label") or provider
        self.extra_headers = dict(extra_headers or {})

        #: 上一次调用的账目，形状与 CliClaudeEngine.last_meta 一致，
        #: 分章那边靠它写用量样本（见 pipeline/chapterize.py）。
        self.last_meta: dict | None = None

    # ── 构造 ──────────────────────────────────────────────────────

    @classmethod
    def from_settings(cls, cfg: dict | None = None) -> "OpenAICompatEngine":
        """按 library/settings.json 里的配置造一个。

        服务商预设填的 base_url / 模型名可以被用户覆盖；key 必须由用户填。
        """
        cfg = providers.load() if cfg is None else cfg
        name = str(cfg.get("provider") or "custom")
        pre = providers.preset(name)

        base_url = str(cfg.get("base_url") or pre.get("base_url") or "").strip()
        model = str(cfg.get("model") or pre.get("model") or "").strip()
        api_key = str(cfg.get("api_key") or "").strip()

        missing: list[str] = []
        if not base_url:
            missing.append("base_url")
        if not model:
            missing.append("model")
        if not api_key:
            missing.append("api_key")
        if missing:
            labels_cn = {
                "base_url": "接口地址", "model": "模型名", "api_key": "API key",
            }
            raise UserValueError(
                "engine.missing_fields",
                "「%s」还没配置 %s。打开设置填好后再试。"
                % (pre.get("label") or name,
                   "、".join(labels_cn[k] for k in missing)),
                label=str(pre.get("label") or name),
                fields=missing,
            )

        return cls(
            base_url=base_url,
            model=model,
            api_key=api_key,
            timeout=float(cfg.get("timeout") or 180),
            provider=name,
            label=str(pre.get("label") or name),
        )

    # ── HTTP ──────────────────────────────────────────────────────

    def _payload(self, prompt, *, stream: bool = False,
                 max_tokens: int | None = None,
                 include_usage: bool = False) -> dict:
        """``prompt`` 可以是字符串（单轮）或 messages（多轮）。

        字符串仍然包成一条 user 消息 —— 分章、批注、设置自检都走这条路，
        请求形状必须和以前一模一样。
        """
        if isinstance(prompt, str):
            messages = [{"role": "user", "content": prompt}]
        elif isinstance(prompt, (list, tuple)):
            messages = [m for m in prompt if isinstance(m, dict)]
        else:
            raise TypeError("prompt 必须是字符串或 messages 列表")

        body: dict = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.3,
            "stream": bool(stream),
        }
        if max_tokens:
            body["max_tokens"] = int(max_tokens)
        if include_usage:
            body["stream_options"] = {"include_usage": True}
        return body

    def _open(self, payload: dict, timeout: float):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.endpoint, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", "Bearer " + self.api_key)
        req.add_header(
            "Accept",
            "text/event-stream" if payload.get("stream") else "application/json",
        )
        for k, v in self.extra_headers.items():
            req.add_header(k, v)

        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:600]
            except Exception:       # 读错误响应体失败不该盖掉真正的原因
                pass
            detail = self._redact(detail)
            raise ApiError(self._error_text(e.code, detail),
                           code=e.code, detail=detail, label=self.label) from None
        except urllib.error.URLError as e:
            # Windows 的 e.reason 常常自带句号；再补一个就成了「。。」。
            reason = str(e.reason).rstrip()
            if not reason.endswith(("。", "！", "!", ".", "?")):
                reason += "。"
            raise UserRuntimeError(
                "engine.connect_failed",
                "连接「%s」失败：%s检查网络和接口地址。" % (self.label, reason),
                label=self.label, reason=reason,
            ) from None
        except TimeoutError:
            raise UserRuntimeError(
                "engine.timeout",
                "「%s」超时了（%ss）。" % (self.label, timeout),
                label=self.label, seconds=timeout,
            ) from None

    def _redact(self, text: str) -> str:
        """错误信息可能回显请求头 —— API key 绝不能出现在界面或日志里。"""
        return str(text or "").replace(self.api_key, "***")

    def _error_text(self, code: int, detail: str) -> str:
        """把 HTTP 状态翻译成人话；detail 里的 key 必须抹掉。"""
        if detail:
            detail = self._redact(detail)
        # 有些服务在 JSON 里再套一层 message
        try:
            parsed = json.loads(detail)
            msg = parsed.get("error", {}).get("message") if isinstance(parsed.get("error"), dict) else None
            if msg:
                detail = str(msg) + "｜" + detail
        except (ValueError, AttributeError):
            pass

        hint = {
            400: "请求格式不对，多半是模型名写错了",
            401: "API key 无效或没有权限",
            402: "账户余额不足，需要先充值",
            403: "API key 没有访问这个模型的权限",
            404: "接口地址或模型名不对",
            429: "请求太频繁，或者额度用完了",
        }.get(code)
        if hint is None and code >= 500:
            hint = "服务商那边出错了，过一会儿再试"
        if hint is None:
            hint = "请求失败"

        return "「%s」%s（HTTP %d）%s" % (
            self.label, hint, code, ("：" + detail) if detail else "")

    # ── 解析 ──────────────────────────────────────────────────────

    def _text_of(self, data: dict) -> str:
        choices = data.get("choices") or []
        if not isinstance(choices, list) or not choices:
            raise UserRuntimeError(
                "engine.no_choices",
                "「%s」没有返回 choices。" % self.label, label=self.label)

        msg = (choices[0] or {}).get("message") or {}
        content = msg.get("content")
        if isinstance(content, list):
            # 少数兼容实现会把 content 拆成 [{"type":"text","text":"..."}]
            content = "".join(
                str(p.get("text", "")) if isinstance(p, dict) else str(p)
                for p in content
            )
        text = (content or "").strip()
        if not text:
            # DeepSeek reasoner 一类模型：推理过程在 reasoning_content，
            # 正文为空时至少别丢结果
            text = str(msg.get("reasoning_content") or "").strip()
        if not text:
            raise UserRuntimeError(
                "engine.empty_reply",
                "「%s」返回了空内容。" % self.label, label=self.label)
        return text

    def _record(self, usage_raw: dict | None) -> dict:
        """算账并返回**这一次调用**的 meta。

        ``last_meta`` 仍然保留（旧代码在看），但流式对话**不能依赖它**：
        两个标签页同时提问时，共享字段会被另一路请求覆盖。
        """
        usage = _normalize_usage(usage_raw)
        usd = pricing.cost_from_usage(usage, self.model)
        meta = {
            "model": self.model,
            "provider": self.provider,
            "usage": usage,
            "usd": usd,
            #: 价目表里没有这个模型时，usd 是 None —— 界面要显示「费用未知」，
            #: 不能显示「$0.00」
            "cost_known": usd is not None,
            "reported_usd": 0.0,
        }
        self.last_meta = meta
        return meta

    # ── Engine 接口 ───────────────────────────────────────────────

    def _complete(self, payload: dict, timeout: float) -> str:
        with self._open(payload, timeout or self.timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise UserRuntimeError(
                "engine.not_json",
                "「%s」返回的不是 JSON：%s" % (self.label, raw[:300]),
                label=self.label, preview=raw[:300],
            ) from None
        if data.get("error"):
            err = data["error"]
            msg = err.get("message") if isinstance(err, dict) else err
            raise UserRuntimeError(
                "engine.remote_error",
                "「%s」报错：%s" % (self.label, msg),
                label=self.label, detail=self._redact(str(msg)),
            )
        text = self._text_of(data)
        self._record(data.get("usage"))
        return text

    def ask(self, prompt: str, *, timeout: float = 180) -> str:
        return self._complete(self._payload(prompt), timeout)

    def ask_messages(self, messages, *, timeout: float = 180) -> str:
        """多轮 messages（可带 image_url 多模态片段）→ 一次回答。"""
        return self._complete(self._payload(messages), timeout)

    def ask_with_cost(self, prompt: str, *, timeout: float = 180):
        """跟 ask 一样，但返回 ``(文本, 美元)``。

        价目表认不出模型时返回 ``0.0``，并把 ``cost_known = False``
        写进 :attr:`last_meta` —— 调用方应该看这个标志决定怎么显示。
        """
        text = self.ask(prompt, timeout=timeout)
        usd = (self.last_meta or {}).get("usd")
        return text, float(usd or 0.0)

    def ask_messages_with_cost(self, messages, *, timeout: float = 180):
        text = self.ask_messages(messages, timeout=timeout)
        usd = (self.last_meta or {}).get("usd")
        return text, float(usd or 0.0)

    def stream(self, prompt: str, *, timeout: float = 180) -> Iterator[str]:
        """旧接口：只吐文本片段，保留给已有调用方。

        真正的实现在 :meth:`stream_events` —— 那里能带回 usage 和
        finish_reason。这里刻意**不带 include_usage**，保持老请求形状，
        也避免给不认这个字段的服务商添麻烦。
        """
        for ev in self.stream_events(
                [{"role": "user", "content": prompt}],
                include_usage=False, timeout=timeout):
            if ev.get("type") == "delta":
                yield ev.get("text") or ""

    def stream_events(self, messages, *, include_usage: bool = True,
                      timeout: float = 180):
        """多轮流式对话，逐事件产出（见 :meth:`Engine.stream_events`）。

        和旧 ``stream()`` 的区别：

        - 请求体是多轮 ``messages``，不是一段拼接提示词；
        - 默认带 ``stream_options.include_usage``，末尾那块 usage 才有机会
          进来 —— 否则费用永远是「未知」；
        - ``done`` 带回这一次调用**自己的** meta，不读共享的 ``last_meta``。

        服务商不认 ``stream_options`` 时（400 且详情点名该字段）只重试一次。
        """
        payload = self._payload(messages, stream=True,
                                include_usage=include_usage)
        try:
            resp = self._open(payload, timeout or self.timeout)
        except ApiError as e:
            detail = (e.detail or "").lower()
            retryable = (
                include_usage and e.code == 400
                and ("stream_options" in detail or "include_usage" in detail)
            )
            if not retryable:
                raise
            # 只在错误详情**确实点名**这个字段时重试。模型名写错也会 400，
            # 那种情况重发一遍只是白花钱、白等一轮。
            payload = self._payload(messages, stream=True, include_usage=False)
            resp = self._open(payload, timeout or self.timeout)

        parts: list[str] = []
        usage_raw = None
        finish_reason = ""
        with resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", "replace").strip()
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                body = line[5:].strip()
                if body == "[DONE]":
                    break
                try:
                    obj = json.loads(body)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue

                # 流里的错误不是 HTTP 错误 —— 头早就 200 了，只能从事件里认出来。
                if obj.get("error"):
                    err = obj["error"]
                    msg = (err.get("message") if isinstance(err, dict) else err)
                    raise UserRuntimeError(
                        "engine.remote_error",
                        "「%s」报错：%s" % (self.label, self._redact(str(msg))),
                        label=self.label, detail=self._redact(str(msg)))

                if isinstance(obj.get("usage"), dict):
                    usage_raw = obj["usage"]

                for ch in obj.get("choices") or []:
                    if not isinstance(ch, dict):
                        continue
                    if ch.get("finish_reason"):
                        finish_reason = str(ch["finish_reason"])
                    delta = ch.get("delta") or {}
                    piece = delta.get("content")
                    if piece:
                        parts.append(str(piece))
                        yield {"type": "delta", "text": str(piece)}

        text = "".join(parts)
        if not text.strip():
            raise UserRuntimeError(
                "engine.empty_reply",
                "「%s」返回了空内容。" % self.label, label=self.label)
        yield {
            "type": "done",
            "text": text,
            "meta": self._record(usage_raw),
            "finish_reason": finish_reason or "stop",
        }

    # ── 设置面板用的自检 ──────────────────────────────────────────

    def test_connection(self, timeout: float = 30) -> dict:
        """发一句 `ping`，确认地址、key、模型名三样都对。

        会花掉一丁点 token（几十个），但比让用户去猜错在哪便宜得多。
        """
        start = time.monotonic()
        payload = self._payload("ping", max_tokens=8)
        with self._open(payload, timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")

        # 地址填错时，对面可能返回一段 HTML。这种失败要报「返回的不是 JSON」，
        # 而不是让 JSONDecodeError 冒到接口层，被误判成配置问题。
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise UserRuntimeError(
                "engine.not_json",
                "「%s」返回的不是 JSON：%s" % (self.label, raw[:300]),
                label=self.label, preview=raw[:300],
            ) from None
        if not isinstance(data, dict):
            raise UserRuntimeError(
                "engine.not_object",
                "「%s」返回的 JSON 不是对象。" % self.label, label=self.label)
        if data.get("error"):
            err = data["error"]
            msg = err.get("message") if isinstance(err, dict) else err
            raise UserRuntimeError(
                "engine.remote_error",
                "「%s」报错：%s" % (self.label, msg),
                label=self.label, detail=self._redact(str(msg)))

        text = self._text_of(data)
        # 只留一行预览：模型常回 "Pong!\n\nHow can I help…"，直接截断会把
        # 换行带进终端输出，看起来像多了一行莫名其妙的字。
        reply = " ".join(text.split())[:40]
        return {
            "ok": True,
            "provider": self.provider,
            "model": self.model,
            "reply": reply,
            "latency_ms": int((time.monotonic() - start) * 1000),
        }
