"""英文界面的错误兜底 —— 静态覆盖 + 真实 HTTP 失败路径。

`tests/test_errors.py` 只抽查了几个具体的错误码；这里补的是**面**：

  1. 后端源码里出现的每一个 ``code``，中英字典都有 ``err.<code>``；
  2. `en.json` 里所有 ``err.*`` 都不含中文；
  3. 引擎错误经过 `_ai_failure()` 之后**保留原错误码**，不会被压成
     ``ai.failed``（压掉码 = 英文界面只能看到中文 detail）；
  4. 真起一个 HTTP 服务，用 `acb.lang=en` 请求几条失败路径，按前端的
     规则（code → err.* → 插值）算出用户会看到的句子，断言里面没有中文。

第 4 条用真实响应而不是直接调函数：后端可能返回了码，但接口层把它弄丢，
只有走一遍 HTTP 才看得见。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_error_i18n.py
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

import run  # noqa: E402
from book import api, errors  # noqa: E402

failures: list[str] = []
CJK = re.compile(r"[\u4e00-\u9fff]")


def check(cond: bool, label: str, detail: str = "") -> None:
    print(f"[{'  OK  ' if cond else ' FAIL '}] {label}"
          + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def load_tool():
    """tools/ 不是包，按路径加载同一个检查器 —— 测试和命令行不会各扫各的。"""
    path = ROOT / "tools" / "backend_i18n_check.py"
    spec = importlib.util.spec_from_file_location("backend_i18n_check", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fmt(template: str, params: dict) -> str:
    """照着 web/js/i18n.js 的最小插值规则（只处理 {name}）。"""
    return re.sub(r"\{(\w+)\}",
                  lambda m: str(params.get(m.group(1), m.group(0))),
                  str(template))


class QuietHandler(run.Handler):
    def log_message(self, *args):
        pass


class Server:
    def __init__(self):
        handler = partial(QuietHandler, directory=str(run.WEB))
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.host, self.port = self.httpd.server_address[:2]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def call(self, path: str, payload=None, method: str = "POST"):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Cookie": "acb.lang=en"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"http://{self.host}:{self.port}{path}", data=data,
            headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))
        except Exception as exc:              # noqa: BLE001
            return 0, {"error": f"{type(exc).__name__}: {exc}"}

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_static_coverage() -> None:
    tool = load_tool()
    codes = tool.scan_codes()
    zh = tool.load_locale("zh")
    en = tool.load_locale("en")
    missing_zh = sorted(c for c in codes if f"err.{c}" not in zh)
    missing_en = sorted(c for c in codes if f"err.{c}" not in en)
    check(not missing_zh, "每个后端错误码都有中文翻译", ", ".join(missing_zh[:6]))
    check(not missing_en, "每个后端错误码都有英文翻译", ", ".join(missing_en[:6]))

    chinese = sorted(k for k in en if k.startswith("err.") and CJK.search(str(en[k])))
    check(not chinese, "en.json 的 err.* 不含中文", ", ".join(chinese[:6]))


def test_ai_failure_keeps_code() -> None:
    coded = api._ai_failure(errors.UserRuntimeError(
        "engine.missing_key", "没有配置 API key"))
    check(coded.get("code") == "engine.missing_key",
          "带码的引擎错误保留原码", str(coded.get("code")))
    check("detail" in (coded.get("params") or {}),
          "仍保留 detail 供排障")

    plain = api._ai_failure(RuntimeError("boom"))
    check(plain.get("code") == "ai.failed",
          "没有码的意外才落到 ai.failed", str(plain.get("code")))
    check("boom" in ((plain.get("params") or {}).get("detail") or ""),
          "ai.failed 的 detail 还在")


def test_english_failure_paths() -> None:
    en = json.loads((ROOT / "web/locales" / "en.json").read_text(encoding="utf-8"))
    srv = Server()
    try:
        cases = [
            ("POST", "/api/app/quit", {}, "app.quit_forbidden"),
            ("POST", "/api/annotations", {}, "ann.bad_payload"),
            ("POST", "/api/import", None, "import.empty_upload"),
            ("POST", "/api/ai/rechapter", {"book_id": "nope"}, "book.not_found"),
            ("GET", "/api/book/nope", None, "book.not_found"),
        ]
        for method, path, payload, want in cases:
            status, data = srv.call(path, payload, method=method)
            got = data.get("code")
            check(got == want, f"{path} → {want}", f"得到 {got} / HTTP {status}")

            translated = fmt(en.get("err." + str(got), ""),
                             data.get("params") or {})
            check(bool(translated) and not CJK.search(translated),
                  f"{want} 翻成英文后没有中文", translated[:70])
    finally:
        srv.close()


def test_missing_book_param() -> None:
    srv = Server()
    try:
        _status, data = srv.call("/api/book/nope", method="GET")
        check((data.get("params") or {}).get("book") == "nope",
              "找不到书时带上是哪个 id", str(data.get("params")))
    finally:
        srv.close()


def main() -> int:
    for fn in (
        test_static_coverage,
        test_ai_failure_keeps_code,
        test_english_failure_paths,
        test_missing_book_param,
    ):
        print(f"\n── {fn.__name__} " + "─" * 40)
        fn()

    print()
    if failures:
        for label in failures:
            print("  ×", label)
        print(f"\n[FAIL] {len(failures)} 项未通过")
        return 1
    print("[PASS] 英文错误兜底全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
