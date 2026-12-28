"""价目表的测试 —— **不联网**。

覆盖：
    1. 内置基线认得 OpenAI / Anthropic；
    2. 用户刷新的价目优先于内置基线；
    3. 价目文件损坏 → 空表，退回基线，不抛异常；
    4. refresh 的过滤规则（转售别名、embedding、未知服务商都丢掉）；
    5. 低谷半价只对 DeepSeek 生效；
    6. 缓存 token 的口径：OpenAI 含在输入里，Anthropic 分开报。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_prices.py
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import price_catalog, pricing  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class FakeResp:
    """最小可用的 urlopen 返回值（上下文管理器）。"""

    def __init__(self, body: bytes):
        self._buf = io.BytesIO(body)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n: int = -1):
        return self._buf.read(n)


def no_catalog():
    """临时把"本地价目"钉成空，保证测的是内置基线。"""
    old = price_catalog.load
    price_catalog.load = lambda root=None: {}
    return old


def main() -> int:
    print("── 1. 内置基线 ────────────────────────────────────")
    old_load = no_catalog()
    try:
        gpt = pricing.price_for("gpt-5.5")
        check(gpt is not None, "认得 gpt-5.5")
        check(gpt is not None and gpt.provider == "openai", "服务商标成 openai")
        check(gpt is not None and gpt.cache_inclusive,
              "OpenAI 的输入包含缓存命中（要扣）")
        claude = pricing.price_for("claude-sonnet-5-5")
        check(claude is not None and claude.provider == "anthropic",
              "认得 claude-sonnet-5-5")
        check(claude is not None and not claude.cache_inclusive,
              "Anthropic 的缓存是分开报的（不扣）")
        check(claude is not None and claude.cache_write == 2.5,
              "Anthropic 的缓存写入有独立单价", str(claude and claude.cache_write))
        check(pricing.price_for("acme-supermodel-9") is None,
              "没收录的模型返回 None")
    finally:
        price_catalog.load = old_load

    print("\n── 2. 用户价目优先于内置基线 ─────────────────────")
    old_load = price_catalog.load
    price_catalog.load = lambda root=None: {
        "gpt-5.5": {"input": 1.0, "output": 2.0, "cache_read": 0.1,
                     "provider": "openai", "cache_inclusive": True,
                     "cache_write": 1.0},
    }
    try:
        p = pricing.price_for("gpt-5.5")
        check(p is not None and p.input_miss == 1.0,
              "刷新的价目覆盖了内置数字", str(p and p.input_miss))
    finally:
        price_catalog.load = old_load

    print("\n── 3. 损坏 / 缺失的价目 ──────────────────────────")
    with tempfile.TemporaryDirectory(prefix="prices-test-") as tmp:
        check(price_catalog.load(tmp) == {}, "没有文件 → 空表")
        Path(tmp, price_catalog.CATALOG_NAME).write_text("{ 坏 JSON",
                                                         encoding="utf-8")
        check(price_catalog.load(tmp) == {}, "坏 JSON → 空表，不抛异常")
        info = price_catalog.info(tmp)
        check(info["available"] is False, "info 报告不可用")

    print("\n── 4. refresh 的过滤与落盘 ───────────────────────")
    raw = {
        "gpt-5.5": {"mode": "chat", "litellm_provider": "openai",
                    "input_cost_per_token": 5e-6,
                    "output_cost_per_token": 3e-5,
                    "cache_read_input_token_cost": 5e-7},
        "azure/gpt-5.5": {"mode": "chat", "litellm_provider": "openai",
                          "input_cost_per_token": 1e-6,
                          "output_cost_per_token": 1e-6},
        "text-embedding": {"mode": "embedding", "litellm_provider": "openai",
                           "input_cost_per_token": 1e-7,
                           "output_cost_per_token": 0},
        "acme-model": {"mode": "chat", "litellm_provider": "acme",
                       "input_cost_per_token": 1.0,
                       "output_cost_per_token": 1.0},
    }
    old_urlopen = price_catalog.urllib.request.urlopen
    price_catalog.urllib.request.urlopen = (
        lambda *a, **k: FakeResp(json.dumps(raw).encode("utf-8")))
    try:
        with tempfile.TemporaryDirectory(prefix="prices-test-") as tmp:
            out = price_catalog.refresh(tmp, timeout=5)
            check(out["models"] == 1, "只留下 1 个可用模型", str(out["models"]))
            saved = price_catalog.load(tmp)
            check("gpt-5.5" in saved, "官方模型被保留")
            check("azure/gpt-5.5" not in saved, "转售别名被丢掉")
            check("text-embedding" not in saved, "embedding 模型被丢掉")
            check("acme-model" not in saved, "未知服务商被丢掉")
            entry = saved["gpt-5.5"]
            check(abs(entry["input"] - 5.0) < 1e-9,
                  "价格换算成每百万 token", str(entry["input"]))
            info = price_catalog.info(tmp)
            check(info["available"] and info["models"] == 1,
                  "info 读得到刷新结果", str(info))
    finally:
        price_catalog.urllib.request.urlopen = old_urlopen

    print("\n── 5. 低谷半价只给 DeepSeek ───────────────────────")
    peak = datetime(2026, 10, 19, 2, 0, tzinfo=timezone.utc)   # 周一高峰
    off = datetime(2026, 10, 17, 12, 0, tzinfo=timezone.utc)   # 周六
    usage = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}

    old_load = no_catalog()
    try:
        gpt_peak = pricing.cost_from_usage(usage, "gpt-5.5", at=peak)
        gpt_off = pricing.cost_from_usage(usage, "gpt-5.5", at=off)
        check(gpt_peak == gpt_off,
              "OpenAI 不受 DeepSeek 低谷时段影响",
              f"{gpt_peak} vs {gpt_off}")

        ds_peak = pricing.cost_from_usage(usage, "deepseek-chat", at=peak)
        ds_off = pricing.cost_from_usage(usage, "deepseek-chat", at=off)
        check(abs(ds_off * 2 - ds_peak) < 1e-12,
              "DeepSeek 空闲价正好是高峰的一半",
              f"{ds_peak} vs {ds_off}")
    finally:
        price_catalog.load = old_load

    # 从价目文件来的 DeepSeek 条目也要保留「有低谷时段」这个属性。
    old_load = price_catalog.load
    price_catalog.load = lambda root=None: {
        "deepseek-chat": {"input": 0.30, "output": 1.20,
                          "cache_read": 0.006, "provider": "deepseek",
                          "cache_inclusive": True},
    }
    try:
        cat_peak = pricing.cost_from_usage(usage, "deepseek-chat", at=peak)
        cat_off = pricing.cost_from_usage(usage, "deepseek-chat", at=off)
        check(abs(cat_off * 2 - cat_peak) < 1e-12,
              "价目文件里的 DeepSeek 也享受低谷半价",
              f"{cat_peak} vs {cat_off}")
    finally:
        price_catalog.load = old_load

    print("\n── 6. 缓存 token 口径 ────────────────────────────")
    old_load = no_catalog()
    try:
        # OpenAI：prompt_tokens 含缓存命中 → 600k 全价 + 400k 缓存价
        openai_cost = pricing.cost_from_usage(
            {"input_tokens": 1_000_000,
             "cache_read_input_tokens": 400_000,
             "output_tokens": 0},
            "gpt-5.5", at=off)
        want = (600_000 * 5.0 + 400_000 * 0.5) / 1e6
        check(abs((openai_cost or 0) - want) < 1e-9,
              "OpenAI 命中部分不按全价重复收", f"{openai_cost} want {want}")

        # Anthropic：输入与缓存读分开报 → 600k 全价 + 400k 缓存价
        anth_cost = pricing.cost_from_usage(
            {"input_tokens": 600_000,
             "cache_read_input_tokens": 400_000,
             "output_tokens": 0},
            "claude-sonnet-5-5", at=off)
        want2 = (600_000 * 2.0 + 400_000 * 0.1) / 1e6
        check(abs((anth_cost or 0) - want2) < 1e-9,
              "Anthropic 的缓存读单独计价", f"{anth_cost} want {want2}")

        # 缓存写入按独立单价（2.5），不是输入价（2.0）
        write_cost = pricing.cost_from_usage(
            {"cache_creation_input_tokens": 1_000_000, "output_tokens": 0},
            "claude-sonnet-5-5", at=off)
        check(abs((write_cost or 0) - 2.5) < 1e-9,
              "缓存写入用 cache_write 单价", str(write_cost))
    finally:
        price_catalog.load = old_load

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败：")
        for f in failures:
            print("  -", f)
        return 1
    print("[PASS] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
