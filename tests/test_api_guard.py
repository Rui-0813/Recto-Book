"""本地 API 的统一安全闸门：Host / Origin / Content-Type。

这三条不是"某个端点危险才加"，而是全局规则：

1. Host 必须是 loopback —— 防 DNS rebinding（evil.example 解析到 127.0.0.1，
   浏览器仍然发 `Host: evil.example`）。
2. 写请求的 Origin 必须是本应用 —— 防跨站表单 / fetch。
3. 写请求必须是 application/json —— 跨站表单发不出这个 MIME。

书签导入是唯一允许跨源的写接口（另有 token + 域名白名单）。

直接跑：

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_api_guard.py
"""

from __future__ import annotations

import functools
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import run  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class QuietHandler(run.Handler):
    def log_message(self, fmt, *args):
        pass


def call(port: int, path: str, *, method: str = "GET",
         body: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=body, method=method,
        headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw or "{}")
        except ValueError:
            return exc.code, {"raw": raw}


def start():
    handler = functools.partial(QuietHandler, directory=str(run.WEB))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = int(srv.server_address[1])
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, port, thread


def test_host(port: int) -> None:
    print("\n-- 1. Host 必须是 loopback --")
    status, data = call(port, "/api/app/status",
                        headers={"Host": f"evil.example:{port}"})
    check(status == 403 and data.get("code") == "http.forbidden_host",
          "Host: evil.example → 403", str(status) + " " + str(data.get("code")))

    status, data = call(port, "/api/app/status",
                        headers={"Host": f"127.0.0.1:{port}"})
    check(status == 200 and data.get("app") == run.runtime.APP_ID,
          "Host: 127.0.0.1:<实际端口> → 200", str(status))

    status, data = call(port, "/api/app/status",
                        headers={"Host": f"localhost:{port}"})
    check(status == 200, "Host: localhost → 200", str(status))

    status, data = call(port, "/api/app/status",
                        headers={"Host": f"127.0.0.1:{port + 1}"})
    check(status == 403 and data.get("code") == "http.forbidden_host",
          "Host 端口不对 → 403", str(status))


def test_origin(port: int) -> None:
    print("\n-- 2. 写请求的 Origin --")
    body = b"{}"
    json_h = {"Content-Type": "application/json"}

    status, data = call(
        port, "/api/settings", method="POST", body=body,
        headers={**json_h, "Origin": "https://evil.example"})
    check(status == 403 and data.get("code") == "http.forbidden_origin",
          "跨站 Origin → 403", str(status) + " " + str(data.get("code")))

    # 同源 Origin 要能通过闸门。用 /api/app/quit 验证：它没有正确自定义头
    # 会返回 app.quit_forbidden —— 说明请求已经到达端点，而不是被闸门拦下。
    status, data = call(
        port, "/api/app/quit", method="POST", body=body,
        headers={**json_h, "Origin": f"http://127.0.0.1:{port}"})
    check(status == 403 and data.get("code") == "app.quit_forbidden",
          "同源 Origin → 放行到端点", str(status) + " " + str(data.get("code")))

    # 书签导入：白名单域名 + 错误 token，应回 token 错误而不是 Origin 错误。
    status, data = call(
        port, "/api/import/paste", method="POST", body=body,
        headers={**json_h,
                 "Origin": "https://www.doubao.com",
                 "X-Recto-Token": "wrong"})
    check(status == 403 and data.get("code") == "import.paste_forbidden",
          "书签白名单 Origin → 放行到 token 检查",
          str(status) + " " + str(data.get("code")))


def test_content_type(port: int) -> None:
    print("\n-- 3. JSON 写接口的 Content-Type --")
    # 用 /api/annotations 而不是 /api/settings：空对象会在参数校验那一步
    # 返回 400，不会真的写盘 —— 测试不该改用户的 settings.json。
    status, data = call(
        port, "/api/annotations", method="POST", body=b"{}",
        headers={"Content-Type": "text/plain"})
    check(status == 415
          and data.get("code") == "http.unsupported_media_type",
          "text/plain → 415", str(status) + " " + str(data.get("code")))

    status, data = call(
        port, "/api/annotations", method="POST", body=b"{}",
        headers={"Content-Type": "application/json; charset=utf-8"})
    check(status != 415, "application/json（带 charset）→ 放行", str(status))


def main() -> int:
    srv, port, thread = start()
    try:
        test_host(port)
        test_origin(port)
        test_content_type(port)
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)

    print("\n" + ("[ OK ] 全部通过" if not failures
                  else f"[FAIL] {len(failures)} 项失败"))
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
