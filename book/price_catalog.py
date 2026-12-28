"""可更新的模型价目表（用户手动刷新，不阻塞任何计算）。

为什么不把价格写死在代码里
--------------------------
各家改价很快，写死一行就多一处会过期的真相。DeepSeek 那几档留在
``pricing.py`` 里当**离线兜底**；OpenAI / Anthropic 这类海外服务商则
从公开价库拉一份，存到 ``library/prices.json``。

为什么是"用户点一下"而不是"算钱前自动拉"
----------------------------------------
实测这份价库约 2.9 MB，本机拉一次要几十秒。费用只是界面上的一行小字，
让它去等一次网络请求（离线时还要等超时）完全不值得。所以：

  算钱 → 只读本地缓存（没有就用内置基线）
  刷新 → 设置面板里的按钮，用户明确要求时才联网

数据源
------
LiteLLM 的 ``model_prices_and_context_window.json`` —— 社区维护的价目事实
标准，每个模型都有统一的字段名。走 jsDelivr 镜像：本机直连 GitHub 不通，
镜像实测可用。文件格式变了或模型名对不上，只会让"这次刷新失败"，
不会影响已有的缓存和内置基线。
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import store

log = logging.getLogger(__name__)

CATALOG_NAME = "prices.json"

#: 公开价库（LiteLLM）。**按顺序尝试**，第一个成功就停。
#:
#: 顺序原则：**先全球主节点，再按地区兜底**。
#:   · `cdn.jsdelivr.net` 是 jsDelivr 的官方主域名，国外用户走它最稳；
#:   · `fastly` / `gcore` 是它的后端节点，国内有时只有其中一个通。
#:
#: 2026-10-26 本机实测：cdn 报 WinError 10054，fastly 可用，fastly 下载
#: 3 MB 约 25 秒。国内失败通常**很快**（0.6 秒就断），所以把 cdn 放第一
#: 不会让国内用户多等；反过来，把 fastly 放第一会让国外用户绕路。
CATALOG_URLS = (
    # 全球主节点：国外用户最稳。
    "https://cdn.jsdelivr.net/gh/BerriAI/litellm@main/"
    "model_prices_and_context_window.json",
    # jsDelivr 的后端节点（国内实测可用，偶尔握手超时）。
    "https://fastly.jsdelivr.net/gh/BerriAI/litellm@main/"
    "model_prices_and_context_window.json",
    # Cloudflare 上的 jsDelivr 镜像：2026-10-26 实测能完整下完 3 MB。
    "https://jsdelivr.b-cdn.net/gh/BerriAI/litellm@main/"
    "model_prices_and_context_window.json",
    # GitHub raw 代理：国内可用，作为下游兜底。
    "https://ghfast.top/https://raw.githubusercontent.com/BerriAI/litellm/"
    "main/model_prices_and_context_window.json",
    "https://gcore.jsdelivr.net/gh/BerriAI/litellm@main/"
    "model_prices_and_context_window.json",
)

#: 兼容旧引用：默认源 = 第一个。新代码用 CATALOG_URLS。
CATALOG_URL = CATALOG_URLS[0]

#: 一次刷新（尝试所有镜像）的总预算，秒。
#: 前端等待 120s，留出余量；最坏情况（cdn 秒断 + fastly 握手超时）
#: 约 25s 后就会落到 b-cdn，正常 15–40s 能完成。
REFRESH_BUDGET = 100.0

#: 单次下载上限。真实文件约 3 MB，8 MB 足够留余量，也能挡住异常大包。
MAX_BYTES = 8 * 1024 * 1024

#: 只收官方直连的服务商。bedrock / azure / vertex 这些是同一个模型的
#: 转售或云上版本，价格不同、名字还带前缀；收进来只会让匹配变乱。
ALLOWED_PROVIDERS = frozenset({
    "openai", "anthropic", "deepseek", "gemini", "xai",
    "mistral", "groq", "cohere", "moonshot", "zhipu",
})

#: 使用 OpenAI 口径的服务商：``prompt_tokens`` **已经包含**缓存命中的 token。
#: 不扣掉就会把缓存部分按全价再收一遍（pricing.cost_from_usage 负责扣）。
CACHE_INCLUSIVE = frozenset({"openai", "deepseek", "groq", "xai"})

#: 刷新/写盘串行化 —— ThreadingHTTPServer 会并发处理请求。
_LOCK = threading.RLock()

#: (路径, 戳) -> 解析结果。价目文件只会在手动刷新时变化。
_CACHE: dict[tuple[str, int, int], dict] = {}


def catalog_path(root: Path | str | None = None) -> Path:
    return Path(root or store.DEFAULT_LIBRARY) / CATALOG_NAME


def _num(value) -> float | None:
    """JSON 里的价格 → 非负有限浮点；不合法返回 None。"""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out) or out < 0:
        return None
    return out


def _entry(raw: dict) -> dict | None:
    """一条 LiteLLM 记录 → 我们自己的条目（美元 / 百万 token）。"""
    provider = str(raw.get("litellm_provider") or "").strip().lower()
    if provider not in ALLOWED_PROVIDERS:
        return None
    if str(raw.get("mode") or "chat") not in ("chat", ""):
        return None
    inp = _num(raw.get("input_cost_per_token"))
    out = _num(raw.get("output_cost_per_token"))
    if inp is None or out is None:
        return None
    hit = _num(raw.get("cache_read_input_token_cost"))
    write = _num(raw.get("cache_creation_input_token_cost"))
    return {
        "provider": provider,
        # *1e6：LiteLLM 是每 token 价，我们的 Price 是每百万 token。
        "input": inp * 1_000_000,
        "output": out * 1_000_000,
        "cache_read": (hit if hit is not None else inp) * 1_000_000,
        "cache_write": (write if write is not None else inp) * 1_000_000,
        "cache_inclusive": provider in CACHE_INCLUSIVE,
    }


def parse_catalog(payload: dict) -> dict:
    """LiteLLM 的原始 JSON → ``{model: 条目}``。不认识的东西静默跳过。"""
    models: dict[str, dict] = {}
    if not isinstance(payload, dict):
        return models
    for name, raw in payload.items():
        if not isinstance(name, str) or not isinstance(raw, dict):
            continue
        key = name.strip().lower()
        # 带 / 的是别家转售/云版本的别名（azure/…、bedrock/…），名字不是
        # 用户在设置里会填的那个；收进来会跟官方名打架。
        if not key or "/" in key:
            continue
        entry = _entry(raw)
        if entry is not None:
            models[key] = entry
    return models


def load(root: Path | str | None = None) -> dict:
    """读本地价目。文件不存在/损坏/格式不对 → 空 dict，绝不抛异常。"""
    p = catalog_path(root)
    try:
        st = p.stat()
    except OSError:
        return {}
    key = (str(p), st.st_mtime_ns, st.st_size)
    hit = _CACHE.get(key)
    if hit is not None:
        return hit

    data: dict = {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        models = raw.get("models") if isinstance(raw, dict) else None
        if isinstance(models, dict):
            # 只保留形状正确的条目；坏条目丢掉比整份作废好。
            for name, entry in models.items():
                if isinstance(name, str) and isinstance(entry, dict):
                    data[name.strip().lower()] = entry
        else:
            log.warning("价目文件缺少 models：%s", p)
    except (OSError, ValueError, UnicodeError) as e:
        log.warning("价目文件读取失败：%s（%s）", p, e)
        data = {}

    _CACHE.clear()                 # 只留最新一份，避免内存里堆历史版本
    _CACHE[key] = data
    return data


def info(root: Path | str | None = None) -> dict:
    """给设置面板看的摘要：有没有、什么时候更新的、多少个模型。"""
    p = catalog_path(root)
    models = load(root)
    updated = ""
    source = ""
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            updated = str(raw.get("fetched_at") or "")
            source = str(raw.get("source") or "")
    except (OSError, ValueError, UnicodeError):
        pass
    return {
        "available": bool(models),
        "updated_at": updated,
        "source": source,
        "models": len(models),
    }


def _download(url: str, timeout: float) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "ai-chat-book/price-catalog (+local)"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as res:
        raw = res.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("price catalog is larger than 8 MB")
    return raw


def refresh(root: Path | str | None = None, timeout: float = 30.0,
            url: str | None = None) -> dict:
    """下载并保存价目。失败抛异常，由调用方变成 ``{ok:false, code}``。

    按 ``CATALOG_URLS`` 的顺序逐个尝试，**任何一个成功就停**。
    国内网络下 jsDelivr 的不同节点可用性差别很大，单个域名失败不代表
    这份价目拿不到；只有全部失败才把最后一次异常抛给界面。

    ``url`` 显式给出时只试这一个（测试和排障用）。

    只做"公开数据的下载与过滤"，不碰设置、不碰引擎 —— 所以这里不需要
    任何 key，也不会有隐私问题。
    """
    candidates = (url,) if url else CATALOG_URLS
    deadline = time.monotonic() + REFRESH_BUDGET
    models: dict | None = None
    source = ""
    last_error: Exception | None = None

    for candidate in candidates:
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            break
        try:
            raw = _download(candidate, min(timeout, remaining))
            payload = json.loads(raw.decode("utf-8"))
            parsed = parse_catalog(payload)
            if not parsed:
                raise ValueError("price catalog has no usable models")
            models = parsed
            source = candidate
            break
        except Exception as e:                  # noqa: BLE001
            last_error = e
            log.warning("价目镜像不可用，换下一个：%s（%s）", candidate, e)

    if models is None:
        raise last_error or ValueError("no price catalog mirror available")

    root_dir = Path(root or store.DEFAULT_LIBRARY)
    store.ensure_library(root_dir)
    p = catalog_path(root_dir)
    doc = {
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "source": source,
        "models": models,
    }
    with _LOCK:
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")),
                       encoding="utf-8")
        tmp.replace(p)
        _CACHE.clear()
    return {"updated_at": doc["fetched_at"], "models": len(models),
            "source": source}
