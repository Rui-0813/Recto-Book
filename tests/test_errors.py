"""错误码 / 双语报错的测试 —— 不联网、不碰真实书库。

这一层要保证三件事：

    1. 用户可见的失败都带稳定 ``code``（前端才能翻译）；
    2. ``params`` 里的字段名是稳定键（base_url / model / api_key），
       不是中文句子 —— 否则翻译时还得猜；
    3. 中文兜底句还在（旧客户端、日志、已有测试都依赖它）。

零第三方依赖，直接跑：

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_errors.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import api, chat, viewedit  # noqa: E402
from book import errors  # noqa: E402
from book.engine import providers  # noqa: E402
from book.engine.openai_compat import OpenAICompatEngine  # noqa: E402
from book.sources.live import check_sid  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def code_of(fn) -> tuple[str, dict, str]:
    """跑一个应当失败的函数，返回 (err_code, params, 中文兜底句)。"""
    try:
        fn()
    except Exception as e:          # noqa: BLE001 —— 这里就是要抓所有失败
        return (str(getattr(e, "err_code", "")),
                dict(getattr(e, "params", None) or {}),
                str(e))
    return ("", {}, "")


def test_payload_shape() -> None:
    e = errors.UserError("demo.code", "中文兜底", n=3)
    p = errors.payload(e)
    check(p == {"error": "中文兜底", "code": "demo.code", "params": {"n": 3}},
          "payload 带 error / code / params", str(p))

    plain = errors.payload(ValueError("普通错误"), "fallback.code")
    check(plain["code"] == "fallback.code" and plain["error"] == "普通错误",
          "普通异常也能挂上兜底错误码", str(plain))


def test_settings_codes() -> None:
    cases = [
        (lambda: api._canonical_engine("nope"), "settings.unknown_engine"),
        (lambda: api._clean_base_url("ftp://x"), "settings.base_url_scheme"),
        (lambda: api._clean_api_key("你的 key"), "settings.api_key_non_ascii"),
        (lambda: api._clean_timeout("abc", 180), "settings.timeout_number"),
        (lambda: api._merge_settings({"provider": "nope"}, {}),
         "settings.unknown_provider"),
        (lambda: api._merge_settings({"clear_api_key": "yes"}, {}),
         "settings.clear_not_bool"),
    ]
    for fn, want in cases:
        got, _params, msg = code_of(fn)
        check(got == want, f"设置错误码 {want}", f"得到 {got or '（无）'} / {msg[:40]}")

    got, params, _ = code_of(
        lambda: api._clean_text("x" * 11, "模型名", max_len=10, key="model"))
    check(got == "settings.field_too_long" and params.get("field") == "model"
          and params.get("max") == 10,
          "字段错误带稳定字段名和上限", str(params))


def test_engine_codes() -> None:
    cases = [
        (dict(base_url="", model="m", api_key="k"), "engine.missing_base_url"),
        (dict(base_url="https://x/v1", model="", api_key="k"), "engine.missing_model"),
        (dict(base_url="https://x/v1", model="m", api_key=""), "engine.missing_key"),
        (dict(base_url="https://x/v1", model="m", api_key="中文"),
         "engine.key_non_ascii"),
    ]
    for kwargs, want in cases:
        got, _params, _msg = code_of(lambda kw=kwargs: OpenAICompatEngine(**kw))
        check(got == want, f"引擎错误码 {want}", got or "（无）")

    # DeepSeek 预设自带 base_url / model，只有 key 必须由用户填。
    got, params, _ = code_of(lambda: OpenAICompatEngine.from_settings({
        "provider": "deepseek", "base_url": "", "model": "", "api_key": "",
    }))
    check(got == "engine.missing_fields"
          and params.get("fields") == ["api_key"]
          and params.get("label") == "DeepSeek",
          "from_settings 的缺失项是稳定键", str(params))


def test_view_and_live_codes() -> None:
    got, _p, _m = code_of(lambda: viewedit.move_book({"groups": []}, "x", "y"))
    check(got == "view.book_missing", "布局错误的错误码", got or "（无）")

    got, params, _ = code_of(lambda: check_sid("../etc/passwd"))
    check(got == "live.bad_sid" and "sid" in params,
          "非法会话 id 带错误码和参数", str(params))


def test_chat_busy_code() -> None:
    sid = "0" * 32
    with chat.busy(sid):
        got, _p, msg = code_of(lambda: chat.busy(sid).__enter__())
    check(got == "chat.busy" and "生成" in msg, "对话忙碌的错误码", got or "（无）")


def test_ready_missing_fields_are_stable() -> None:
    ready = api._settings_ready({
        "provider": "deepseek", "base_url": "", "model": "", "api_key": "",
    })
    check(ready.get("code") == "settings.not_ready"
          and ready.get("missing") == ["api_key"],
          "就绪状态用稳定字段名", str(ready.get("missing")))


def test_provider_presets_are_bilingual() -> None:
    missing = []
    for key, preset in providers.PROVIDERS.items():
        for field in ("label", "hint"):
            if not preset.get(field + "_en"):
                missing.append(f"{key}.{field}_en")
    check(not missing, "每家服务商都有英文 label / hint", ", ".join(missing))

    anthropic = providers.PROVIDERS.get("anthropic") or {}
    check(anthropic.get("base_url") == "https://api.anthropic.com/v1",
          "Anthropic 预设指向 OpenAI 兼容端点", anthropic.get("base_url", ""))


def test_locale_parity() -> None:
    zh = json.loads((ROOT / "web/locales/zh.json").read_text(encoding="utf-8"))
    en = json.loads((ROOT / "web/locales/en.json").read_text(encoding="utf-8"))
    check(set(zh) == set(en), "中英字典键集合一致",
          f"zh-only={sorted(set(zh) - set(en))[:4]} en-only={sorted(set(en) - set(zh))[:4]}")
    check("err.settings.base_url_scheme" in zh and "err.settings.base_url_scheme" in en,
          "示例错误码在两边都有翻译")


def main() -> int:
    for fn in (
        test_payload_shape,
        test_settings_codes,
        test_engine_codes,
        test_view_and_live_codes,
        test_chat_busy_code,
        test_ready_missing_fields_are_stable,
        test_provider_presets_are_bilingual,
        test_locale_parity,
    ):
        print(f"\n── {fn.__name__} " + "─" * 40)
        fn()

    print()
    if failures:
        for label in failures:
            print("  ×", label)
        print(f"\n[FAIL] {len(failures)} 项未通过")
        return 1
    print("[PASS] 错误码与双语报错全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
