"""AI 调用的**真实花费**与调用前预估。

为什么不能直接信 ``total_cost_usd``
-----------------------------------
``claude -p --output-format json`` 会返回一个 ``total_cost_usd``。但它只是
Claude Code **客户端**按内置的 Anthropic 价目表算出来的估值，不是账单。

本机的 Claude Code 通过 ``~/.claude/settings.json`` 指向了 DeepSeek
（``ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic``，模型
``deepseek-flash[1m]``）。Claude Code 不认识这个模型名，就套用了兜底的
Opus 价格 —— 实测一次约 ¥0.15 的分章调用被报成了 $1.25（≈ ¥9）。

所以这里的规则是：

1. **认得出模型**（DeepSeek 系列）→ 用接口返回的 ``usage`` token 数
   乘官方价目，自己算钱；
2. **认不出模型** → 退回 ``total_cost_usd``（真实 Anthropic 模型下它是准的）。

价目与时段
----------
DeepSeek V4.1 Flash（2026-10 官方价，美元 / 百万 token）：

                缓存命中    缓存未命中    输出
    高峰        0.006       0.30          1.20
    空闲        0.003       0.15          0.60

高峰是 UTC 周一至周五 01:00–04:00、06:00–10:00（北京时间
09:00–12:00、14:00–18:00），中国法定节假日除外。我们手上没有节假日表，
所以节假日会被当成高峰 —— 只会**高估**，不会低估。

预估用的 token 数
-----------------
Claude Code 每次启动自带约 2.2 万 token 的系统提示（本机实测），
再按正文长度估一部分。第一次真实调用后，实际 token 数会写进
``library/ai_usage.json``，以后的预估用实测比例，不再靠猜。
"""

from __future__ import annotations

import json
import os
import statistics
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import price_catalog, store

#: 人民币换算 —— 项目里所有金额都同时显示美元和人民币
CNY_PER_USD = 7.2

#: 本机 Claude Code 实测的固定开销（系统提示 + 工具定义，token）
SYSTEM_TOKENS = 22_471
#: 认不出 tokenizer 时的保守比例：1 个字符最多按 0.7 个 token 估
TOKENS_PER_CHAR = 0.7
#: 每章 JSON 大约多少输出 token（标题 + 导语）
OUTPUT_TOKENS_PER_CHAPTER = 80
OUTPUT_TOKENS_BASE = 200
#: 预估再多留一点余量 —— 宁可报高一点，也不要再出现"预估 2 块、实花 9 块"
ESTIMATE_MARGIN = 1.25

#: 认不出模型时的兜底预估（真实 Anthropic 模型用；DeepSeek 不会走到这里）
FALLBACK_USD_PER_SESSION = 0.35
FALLBACK_USD_PER_LONG_SESSION = 0.75
LONG_SESSION_CHARS = 100_000

#: 用量样本最多留多少条
MAX_SAMPLES = 100

#: 两个进程（run.py / build.py）可能同时记录用量
USAGE_LOCK = threading.RLock()


@dataclass(frozen=True)
class Price:
    """每百万 token 的价格（美元）。

    三个"行为字段"比价格本身更重要：

    · ``has_off_peak`` —— **只有 DeepSeek** 有低谷半价。以前
      ``cost_from_usage`` 对所有模型都调 ``off_peak()``，接了 OpenAI 之后
      会在 UTC 凌晨把账单显示成一半。
    · ``cache_inclusive`` —— 这个服务商的 ``prompt_tokens`` 是否**已经包含**
      缓存命中的 token。OpenAI 是包含的，Anthropic 是分开报的；混为一谈
      会把缓存部分按全价多收一遍。
    · ``cache_write`` —— 写缓存的单价（Anthropic 约 1.25× 输入价）。
      缺省按输入价算，属于略微低估，但比凭空猜一个系数可靠。
    """

    input_miss: float
    input_hit: float
    output: float
    cache_write: float | None = None
    provider: str = ""
    has_off_peak: bool = False
    cache_inclusive: bool = False

    def off_peak(self) -> "Price":
        return Price(self.input_miss / 2, self.input_hit / 2, self.output / 2,
                     self.cache_write, self.provider, self.has_off_peak,
                     self.cache_inclusive)


def _deepseek(input_miss: float, input_hit: float, output: float) -> Price:
    return Price(input_miss, input_hit, output, provider="deepseek",
                 has_off_peak=True, cache_inclusive=True)


#: DeepSeek V4.1 Flash / 旧别名，高峰价
_DEEPSEEK_FLASH = _deepseek(0.30, 0.006, 1.20)
#: DeepSeek V4 Pro，高峰价
_DEEPSEEK_PRO = _deepseek(1.32, 0.044, 3.96)

#: 内置基线 —— 离线/还没刷新价目时的兜底。数字来自 2026-10 的 LiteLLM
#: 快照；各家改价后，用户在设置里点一次「更新价目」就会覆盖它们。
#: 这里只留最常用的几个型号，不追求全。
PRICES: dict[str, Price] = {
    "deepseek-flash": _DEEPSEEK_FLASH,
    "deepseek-v4-flash": _DEEPSEEK_FLASH,
    "deepseek-v4.1-flash": _DEEPSEEK_FLASH,
    "deepseek-v4-flash-vision-exp": _DEEPSEEK_FLASH,
    "deepseek-v4-pro": _DEEPSEEK_PRO,
    "deepseek-v4.1-pro": _DEEPSEEK_PRO,
    # 旧模型名：deepseek-chat 仍按 Flash 档计价。
    # 官方现行名是 deepseek-flash / deepseek-v4-pro（2026-10 文档）。
    # deepseek-reasoner 不映射 —— 套成 Flash 价会严重低估。
    "deepseek-chat": _DEEPSEEK_FLASH,

    # OpenAI：prompt_tokens 含缓存命中，必须 cache_inclusive。
    "gpt-5.5": Price(5.0, 0.5, 30.0, provider="openai",
                     cache_inclusive=True),
    "gpt-5.4-mini": Price(0.75, 0.075, 4.5, provider="openai",
                          cache_inclusive=True),
    "gpt-5.2": Price(1.75, 0.175, 14.0, provider="openai",
                     cache_inclusive=True),
    "gpt-5.1": Price(1.25, 0.125, 10.0, provider="openai",
                     cache_inclusive=True),

    # Anthropic：缓存读/写分开报，不能从输入里扣。
    "claude-sonnet-5-5": Price(2.0, 0.1, 10.0, cache_write=2.5,
                               provider="anthropic"),
    "claude-haiku-5-5": Price(0.1, 0.01, 0.5, cache_write=0.125,
                              provider="anthropic"),
    "claude-opus-5-5": Price(4.0, 0.2, 20.0, cache_write=5.0,
                             provider="anthropic"),
    "claude-sonnet-4-5": Price(3.0, 0.3, 15.0, cache_write=3.75,
                               provider="anthropic"),
    "claude-haiku-4-5": Price(1.0, 0.1, 5.0, cache_write=1.25,
                              provider="anthropic"),
}


# ── 认模型 / 认价目 ────────────────────────────────────────────────


def _normalize_model(name: str) -> str:
    """``deepseek-flash[1m]`` / ``deepseek/deepseek-v4.1-flash`` → 基础名。"""
    n = str(name or "").strip().lower()
    if "/" in n:
        n = n.rsplit("/", 1)[-1]
    if "[" in n:
        n = n.split("[", 1)[0]
    return n.strip()


def _settings_env() -> dict:
    """``~/.claude/settings.json`` 里的 env。

    ``run.py`` / ``build.py`` 是从普通终端启动的，**看不到** Claude Code
    注入给子进程的那些环境变量；但 ``claude`` 子进程会自己读 settings.json。
    所以这里也读一份，保证两边认的是同一个模型。
    """
    p = Path.home() / ".claude" / "settings.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    env = data.get("env")
    return env if isinstance(env, dict) else {}


def _config(key: str, default: str = "") -> str:
    return str(os.environ.get(key) or _settings_env().get(key) or default)


#: v2 走 API 引擎时，设置在 library/settings.json 里
API_ENGINES = ("openai-compat", "openai", "api", "c")


def _app_settings() -> dict:
    """读 library/settings.json。

    这里**不 import engine 包** —— ``engine.openai_compat`` 反过来要 import
    pricing，绕一圈就是循环导入。直接读文件，几行就够。
    """
    p = Path(store.DEFAULT_LIBRARY) / "settings.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def configured_model() -> str:
    """当前该用哪个模型。

    顺序：v2 的 API 设置 → 环境变量 → Claude Code 的设置。
    v1 用 CLI 时前一步是空的，行为完全不变。
    """
    app = _app_settings()
    if str(app.get("engine") or "") in API_ENGINES:
        model = str(app.get("model") or "").strip()
        if model:
            return model

    for key in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
                "ANTHROPIC_DEFAULT_SONNET_MODEL"):
        v = _config(key)
        if v:
            return v
    return ""


def response_model(data: dict) -> str:
    """从 CLI 的返回里认出实际使用的模型。

    ``modelUsage`` 形如 ``{"deepseek-flash": {...}}``；有多个时取 token
    最多的那个（分章不会起子代理，通常只有一个）。
    """
    usage = data.get("modelUsage")
    if isinstance(usage, dict) and usage:
        def weight(item):
            v = item[1] if isinstance(item[1], dict) else {}
            return (int(v.get("inputTokens") or v.get("input_tokens") or 0)
                    + int(v.get("outputTokens") or v.get("output_tokens") or 0))
        try:
            return str(max(usage.items(), key=weight)[0])
        except (TypeError, ValueError):
            pass
    return configured_model()


def _price_from_catalog(entry: dict) -> Price | None:
    """价目文件里的一条 → Price。字段坏了就跳过这一条。"""
    try:
        provider = str(entry.get("provider") or "")
        return Price(
            input_miss=float(entry["input"]),
            input_hit=float(entry.get("cache_read", entry["input"])),
            output=float(entry["output"]),
            cache_write=(float(entry["cache_write"])
                         if entry.get("cache_write") is not None else None),
            provider=provider,
            # 低谷半价是 DeepSeek 的规则，价目文件里没有这个字段，
            # 只能按服务商还原 —— 漏了它，刷新过价目之后 DeepSeek 就
            # 不再打折，账单会凭空翻倍。
            has_off_peak=(provider == "deepseek"),
            cache_inclusive=bool(entry.get("cache_inclusive")),
        )
    except (KeyError, TypeError, ValueError):
        return None


def price_for(model: str) -> Price | None:
    """已知模型的价格；未知返回 None。

    顺序：**用户刷新的价目 → 内置基线 → DeepSeek 旧兜底**。
    先查价目是因为它更新：用户点过「更新价目」之后，代码里写死的数字
    就该让位。价目文件损坏/不存在时，后两级保证原有行为不变。
    """
    name = _normalize_model(model)
    if name:
        hit = _price_from_catalog(price_catalog.load().get(name) or {})
        if hit is not None:
            return hit
    hit = PRICES.get(name)
    if hit:
        return hit
    # v2：设置里选了 DeepSeek 的官方 API。deepseek-chat 落在 Flash 档；
    # reasoner 不在这个价目里，按 None 处理（宁可显示「未知」也不要低估）。
    app = _app_settings()
    if str(app.get("provider") or "") == "deepseek":
        if not name or ("deepseek" in name and "reason" not in name):
            return _DEEPSEEK_FLASH

    # v1：DeepSeek 网关下出现没收录的 Flash 别名、或模型名没读到（但网关是
    # DeepSeek）时，按 Flash 价保守估。只认 flash —— 把 Pro / Reasoner
    # 也套成 Flash 价会严重低估。
    base = _config("ANTHROPIC_BASE_URL").lower()
    if "deepseek" in base and (not name or ("deepseek" in name and "flash" in name)):
        return _DEEPSEEK_FLASH
    return None


def is_peak(at: datetime | None = None) -> bool:
    """DeepSeek 高峰时段（UTC 工作日两段）。节假日无法判断，按高峰算。"""
    now = at or datetime.now(timezone.utc)
    if now.weekday() >= 5:
        return False
    return 1 <= now.hour < 4 or 6 <= now.hour < 10


# ── 从 usage 算钱 ──────────────────────────────────────────────────


def usage_tokens(usage: dict | None) -> tuple[int, int]:
    """``(输入 token, 输出 token)``，兼容 snake_case / camelCase。"""
    if not isinstance(usage, dict):
        return 0, 0
    return (_usage_int(usage, "input_tokens", "inputTokens"),
            _usage_int(usage, "output_tokens", "outputTokens"))


def _usage_int(usage: dict, *keys: str) -> int:
    for k in keys:
        v = usage.get(k)
        if v is not None:
            try:
                return int(v)
            except (TypeError, ValueError):
                return 0
    return 0


def cost_from_usage(usage: dict | None, model: str,
                    at: datetime | None = None) -> float | None:
    """按 token 用量算真实美元花费。认不出模型 / 没有 usage 时返回 None。"""
    if not isinstance(usage, dict) or not usage:
        return None
    price = price_for(model)
    if price is None:
        return None
    # 低谷半价是 **DeepSeek 独有的定价规则**，不能套到别家 ——
    # 否则 OpenAI/Anthropic 的账单会在 UTC 凌晨被显示成一半。
    if price.has_off_peak and not is_peak(at):
        price = price.off_peak()

    total_in = _usage_int(usage, "input_tokens", "inputTokens")
    hit = _usage_int(usage, "cache_read_input_tokens", "cacheReadInputTokens")
    write = _usage_int(usage, "cache_creation_input_tokens", "cacheCreationInputTokens")
    out = _usage_int(usage, "output_tokens", "outputTokens")
    if total_in + hit + write + out == 0:
        return None

    # 口径差异（踩过一次的东西）：
    # · OpenAI / DeepSeek 的 prompt_tokens **包含**缓存命中 → 要先扣掉，
    #   否则命中部分按全价再收一遍；
    # · Anthropic 的输入与缓存读是分开报的 → 直接相加即可。
    if price.cache_inclusive:
        hit = min(hit, total_in)
        miss = max(0, total_in - hit)
    else:
        miss = total_in

    write_price = (price.cache_write
                   if price.cache_write is not None else price.input_miss)
    return (miss * price.input_miss
            + hit * price.input_hit
            + write * write_price
            + out * price.output) / 1_000_000


# ── 预估 ───────────────────────────────────────────────────────────


def _log_path(root: Path | str = store.DEFAULT_LIBRARY) -> Path:
    return Path(root) / "ai_usage.json"


def load_samples(root: Path | str = store.DEFAULT_LIBRARY) -> list[dict]:
    p = _log_path(root)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def record_sample(sample: dict, root: Path | str = store.DEFAULT_LIBRARY) -> None:
    """记一条真实调用样本（token 用量），用于以后的预估校准。"""
    if not isinstance(sample, dict) or not sample.get("input_tokens"):
        return
    with USAGE_LOCK:
        samples = load_samples(root)
        samples.append(sample)
        samples = samples[-MAX_SAMPLES:]
        store.ensure_library(root)
        p = _log_path(root)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(samples, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        tmp.replace(p)


def learned_tokens_per_char(samples: list[dict], model: str) -> float | None:
    """从历史样本里学「1 个提示词字符 ≈ 多少 token」。

    扣掉固定系统开销后取中位数；样本太怪（比例不在 0.05–2）就忽略。
    """
    family = _normalize_model(model)
    ratios: list[float] = []
    for s in samples:
        if not isinstance(s, dict):
            continue
        if _normalize_model(s.get("model", "")) != family:
            continue
        chars = int(s.get("prompt_chars") or 0)
        tokens = int(s.get("input_tokens") or 0)
        if chars < 500 or tokens <= SYSTEM_TOKENS:
            continue
        r = (tokens - SYSTEM_TOKENS) / chars
        if 0.05 <= r <= 2.0:
            ratios.append(r)
    return statistics.median(ratios) if ratios else None


def estimate_cost(prompt_chars: int, target_chapters: int, model: str,
                  root: Path | str = store.DEFAULT_LIBRARY) -> float | None:
    """调用前预估一次分章要花多少钱（美元）。认不出模型时返回 None。"""
    price = price_for(model)
    if price is None:
        return None
    ratio = learned_tokens_per_char(load_samples(root), model) or TOKENS_PER_CHAR
    input_tokens = SYSTEM_TOKENS + max(0, int(prompt_chars)) * ratio
    output_tokens = OUTPUT_TOKENS_BASE + OUTPUT_TOKENS_PER_CHAPTER * max(1, int(target_chapters))
    # 预估按高峰价算 —— 空闲时段只会更便宜
    usd = (input_tokens * price.input_miss + output_tokens * price.output) / 1_000_000
    return usd * ESTIMATE_MARGIN


def fallback_estimate(chars: int) -> float:
    """认不出模型时的旧启发式（已调保守）。"""
    return (FALLBACK_USD_PER_LONG_SESSION
            if chars > LONG_SESSION_CHARS else FALLBACK_USD_PER_SESSION)


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
