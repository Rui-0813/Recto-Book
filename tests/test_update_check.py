"""检查更新：版本比较、version.json 解析、api 错误码。

全部离线：用 monkeypatch 替换 ``updates._download``，不访问真实网络。

    D:\\Myapps\\Python.3.14.6\\python.exe -X utf8 tests\\test_update_check.py
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import __version__, api, updates  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    print(f"[{'  OK  ' if cond else ' FAIL '}] {label}"
          + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def with_download(fake, fn):
    """临时把 updates._download 换成 fake，跑完恢复。"""
    old = updates._download
    updates._download = fake
    try:
        return fn()
    finally:
        updates._download = old


def test_versions() -> None:
    check(updates.parse_version("0.3.10") == (0, 3, 10), "parse 0.3.10")
    check(updates.parse_version("v0.4") == (0, 4), "parse v0.4")
    check(updates.parse_version("1.2.3.4") == (1, 2, 3, 4), "parse 四段")
    check(updates.parse_version("") is None, "空串不是版本号")
    check(updates.parse_version("abc") is None, "非数字不是版本号")

    check(updates.is_newer("0.3.10", "0.3.9") is True,
          "0.3.10 比 0.3.9 新（不能按字符串比）")
    check(updates.is_newer("0.3.9", "0.3.10") is False, "0.3.9 不比 0.3.10 新")
    check(updates.is_newer("0.3.10", "0.3.10") is False, "同版本不算更新")
    check(updates.is_newer("0.4", "0.3.10") is True, "0.4 比 0.3.10 新")
    check(updates.is_newer("bad", "0.3.10") is False, "非法版本号返回 False")


def test_check() -> None:
    def fake(payload):
        def _dl(url, timeout):
            return json.dumps(payload).encode("utf-8")
        return _dl

    out = with_download(
        fake({"version": "0.3.11", "url": "https://example.com/dl"}),
        lambda: updates.check(current="0.3.10"))
    check(out["has_update"] is True, "有更新时 has_update=True")
    check(out["latest"] == "0.3.11", "返回 latest")
    check(out["current"] == "0.3.10", "返回 current")
    check(out["url"] == "https://example.com/dl", "沿用清单里的下载地址")

    out = with_download(
        fake({"version": "0.3.10"}),
        lambda: updates.check(current="0.3.10"))
    check(out["has_update"] is False, "同版本 has_update=False")
    check(out["url"] == updates.STORE_URL, "缺 url 时回退到商店页")

    out = with_download(
        fake({"version": "0.3.11", "url": "javascript:alert(1)"}),
        lambda: updates.check(current="0.3.10"))
    check(out["url"] == updates.STORE_URL, "非 http(s) 地址被拒绝")

    # 默认 current 就是当前版本号。
    out = with_download(
        fake({"version": __version__}), lambda: updates.check())
    check(out["current"] == __version__, "默认用 __version__")

    for label, payload in (
        ("非法 JSON", None),
        ("不是对象", ["0.3.11"]),
        ("缺 version", {"url": "https://example.com"}),
        ("version 非法", {"version": "next"}),
    ):
        def run(payload=payload):
            if payload is None:
                return with_download(
                    lambda url, timeout: b"not json",
                    lambda: updates.check(current="0.3.10"))
            return with_download(fake(payload),
                                 lambda: updates.check(current="0.3.10"))
        try:
            run()
            ok = False
        except ValueError:
            ok = True
        check(ok, f"version.json {label} → ValueError")


def test_api() -> None:
    old = updates.check
    try:
        updates.check = lambda: {
            "current": "0.3.10", "latest": "0.3.11",
            "has_update": True, "url": "https://example.com/dl",
        }
        res = api.check_update()
        check(res.get("ok") is True and res.get("has_update") is True,
              "api.check_update 成功返回 ok:true")

        def boom(exc):
            def _raise():
                raise exc
            updates.check = _raise
        boom(TimeoutError("timed out"))
        res = api.check_update()
        check(res.get("ok") is False and res.get("code") == "updates.timeout",
              "超时 → updates.timeout", str(res))

        boom(OSError("network down"))
        res = api.check_update()
        check(res.get("ok") is False
              and res.get("code") == "updates.network"
              and res.get("params", {}).get("detail") == "network down",
              "网络失败 → updates.network", str(res))

        url = "https://recto-privacy.netlify.app/version.json"
        boom(urllib.error.HTTPError(url, 404, "Not Found", {}, None))
        res = api.check_update()
        check(res.get("ok") is False
              and res.get("code") == "updates.not_found"
              and res.get("params", {}).get("status") == 404,
              "HTTP 404 → updates.not_found", str(res))

        boom(urllib.error.HTTPError(url, 503, "Unavailable", {}, None))
        res = api.check_update()
        check(res.get("ok") is False
              and res.get("code") == "updates.http_error"
              and res.get("params", {}).get("status") == 503,
              "HTTP 503 → updates.http_error", str(res))

        boom(urllib.error.URLError(TimeoutError("timed out")))
        res = api.check_update()
        check(res.get("ok") is False and res.get("code") == "updates.timeout",
              "URLError(TimeoutError) → updates.timeout", str(res))

        boom(urllib.error.URLError("getaddrinfo failed"))
        res = api.check_update()
        check(res.get("ok") is False
              and res.get("code") == "updates.network"
              and "getaddrinfo" in res.get("params", {}).get("detail", ""),
              "URLError → updates.network", str(res))

        boom(ValueError("bad json"))
        res = api.check_update()
        check(res.get("ok") is False
              and res.get("code") == "updates.bad_response",
              "坏 JSON → updates.bad_response", str(res))
    finally:
        updates.check = old


def main() -> int:
    test_versions()
    test_check()
    test_api()

    print()
    if failures:
        print(f"FAIL：{len(failures)} 项未通过")
        for name in failures:
            print("  ✗ " + name)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
