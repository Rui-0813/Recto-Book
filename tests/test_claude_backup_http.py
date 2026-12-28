"""Claude Code 存档接口：状态 / 开关 / 固定参数校验。

用临时 ACB_LIBRARY，不碰真实书库；不调用 /run，避免在测试里扫描
真实的 ~/.claude/projects。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from functools import partial
from http.server import ThreadingHTTPServer

_TMP = tempfile.TemporaryDirectory(prefix="recto-cb-http-")
os.environ["ACB_LIBRARY"] = _TMP.name
os.environ["ACB_HOME"] = _TMP.name

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import run  # noqa: E402


class Quiet(run.Handler):
    def log_message(self, *args):
        pass


def call(port: int, path: str, payload=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, headers=headers,
        method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8") or "{}")


def main() -> int:
    handler = partial(Quiet, directory=str(run.WEB))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = int(srv.server_address[1])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    failures = []
    try:
        print("-- 1. GET 状态 --")
        status, data = call(port, "/api/claude-backup")
        ok = (status == 200 and data.get("configured") is False
              and data.get("effective") is True)
        print(f"[{'  OK  ' if ok else ' FAIL '}] 默认状态")
        if not ok:
            failures.append("默认状态")
            print(data)

        print("\n-- 2. 明确关闭 --")
        status, data = call(port, "/api/claude-backup", {"auto_backup": False})
        ok = (status == 200 and data.get("configured") is True
              and data.get("effective") is False)
        print(f"[{'  OK  ' if ok else ' FAIL '}] configured=true / effective=false")
        if not ok:
            failures.append("明确关闭")
            print(data)

        print("\n-- 3. 参数校验 --")
        status, data = call(port, "/api/claude-backup/pin",
                            {"session_ids": []})
        ok = status == 400 and data.get("code") == "claude_backup.no_sessions"
        print(f"[{'  OK  ' if ok else ' FAIL '}] 空 session_ids → 400")
        if not ok:
            failures.append("空 session_ids")
            print(data)

        status, data = call(port, "/api/claude-backup",
                            {"auto_backup": "yes"})
        ok = status == 400 and data.get("code") == "claude_backup.bad_value"
        print(f"[{'  OK  ' if ok else ' FAIL '}] 非布尔 auto_backup → 400")
        if not ok:
            failures.append("非布尔 auto_backup")
            print(data)
    finally:
        srv.shutdown()
        srv.server_close()

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败")
        return 1
    print("[ OK ] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
