"""7 天自助试用：计时、到期、与授权码的关系。

跑法（项目里没有 pytest）：

    D:\\Myapps\\Python.3.14.6\\python.exe -X utf8 tests\\test_trial.py

设计要点（改代码前先看这几条）：
  · 计时从**第一次成功的 AI 调用**开始，不是启动、也不是第一次点击；
  · 已授权的人永远优先走授权，试用状态只是兜底；
  · 试用状态每次现算，不进缓存 —— 它随**时间**变化，文件却不动。
"""

from __future__ import annotations

import base64
import functools
import json
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from book import api, ed25519  # noqa: E402
from book import license as lic  # noqa: E402
from book import store  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    print(f"[{'  OK  ' if cond else ' FAIL '}] {label}"
          + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(label)


TEST_SEED = bytes(range(32))
TEST_KEYS = [("rc1", base64.b64encode(ed25519.public_key(TEST_SEED)).decode("ascii"))]


def write_trial(root: Path, **delta) -> None:
    """写一个指定开始时间的试用文件；delta 直接传给 timedelta。"""
    when = (datetime.now() - timedelta(**delta)).isoformat(timespec="seconds")
    (Path(root) / lic.TRIAL_NAME).write_text(
        json.dumps({"v": 1, "started_at": when}), encoding="utf-8")
    lic.clear_cache()


def expect_code(fn, code: str, label: str) -> None:
    try:
        fn()
        check(False, label, "没有抛异常")
    except Exception as e:                      # noqa: BLE001
        got = str(getattr(e, "err_code", "") or "")
        check(got == code, label,
              f"期望 {code}，实际 {got or type(e).__name__}: {e}")


class _FakeEngine:
    def __init__(self) -> None:
        self.model = "fake"


# ── 1. 状态机 ────────────────────────────────────────────────────────
def test_states() -> None:
    print("\n── 1. 试用状态 ────────────────────────────────────")
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)

        st = lic.status(root)
        check(st["trial"]["state"] == "unused" and st["trial"]["days_left"] == 7,
              "新目录 = 未开始试用", str(st["trial"]))
        check(st["ai_allowed"] is True and st["active"] is False,
              "试用未开始也放行 AI")
        check(not (root / lic.TRIAL_NAME).exists(),
              "只看状态不会写试用文件")

        lic.note_ai_success(root)
        first = json.loads((root / lic.TRIAL_NAME).read_text(encoding="utf-8"))
        check(first.get("v") == 1 and first.get("started_at"),
              "第一次成功调用写出开始时间", str(first))
        check("email" not in first and "id" not in first,
              "试用文件不含邮箱或编号", str(sorted(first)))

        st = lic.status(root)
        check(st["trial"]["state"] == "active" and st["trial"]["days_left"] == 7,
              "刚开始 = 还剩 7 天", str(st["trial"]))
        check(st["trial"]["expires_date"], "有到期日期")

        before = (root / lic.TRIAL_NAME).read_bytes()
        lic.note_ai_success(root)
        check((root / lic.TRIAL_NAME).read_bytes() == before,
              "重复调用不会重写开始时间")

        write_trial(root, days=3)
        check(lic.status(root)["trial"]["days_left"] == 4,
              "3 天前开始 = 还剩 4 天")

        write_trial(root, days=6, hours=23)
        check(lic.status(root)["trial"]["days_left"] == 1,
              "差 1 小时到期 = 还剩 1 天")

        write_trial(root, days=8)
        st = lic.status(root)
        check(st["trial"]["state"] == "expired" and st["trial"]["days_left"] == 0,
              "8 天前开始 = 已过期", str(st["trial"]))
        check(st["ai_allowed"] is False, "过期后 AI 不可用")
        expect_code(lambda: lic.require(root), "license.trial_expired",
                    "过期后 require 报试用结束")


def test_clock() -> None:
    print("\n── 2. 时间边界 ────────────────────────────────────")
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)

        # 时钟往回拨：开始时间在未来。夹到 7 天，不出负数。
        future = (datetime.now() + timedelta(days=5)).isoformat(timespec="seconds")
        (root / lic.TRIAL_NAME).write_text(
            json.dumps({"v": 1, "started_at": future}), encoding="utf-8")
        lic.clear_cache()
        st = lic.status(root)
        check(st["trial"]["state"] == "active" and st["trial"]["days_left"] == 7,
              "时间倒拨 = 最多还剩 7 天", str(st["trial"]))

        # 缓存里没有天数：把 _now 往前推 2 分钟，文件不动也要变。
        write_trial(root, days=7, seconds=-120)   # 距到期还有 2 分钟
        old_now = lic._now
        try:
            check(lic.status(root)["trial"]["days_left"] == 1,
                  "到期前 2 分钟 = 还剩 1 天")
            lic._now = lambda: old_now() + 180
            check(lic.status(root)["trial"]["days_left"] == 0,
                  "过了到期时刻立刻变 0（没吃缓存）",
                  str(lic.status(root)["trial"]))
        finally:
            lic._now = old_now
            lic.clear_cache()

        # 坏文件 / 坏日期：当作没开始，不能把用户锁在外面。
        for bad in ("{oops", json.dumps({"v": 1, "started_at": "not-a-date"})):
            (root / lic.TRIAL_NAME).write_text(bad, encoding="utf-8")
            lic.clear_cache()
            st = lic.status(root)
            check(st["trial"]["state"] == "unused" and st["ai_allowed"] is True,
                  "坏文件按未开始处理", bad[:20])


# ── 3. 与授权码的关系 ────────────────────────────────────────────────
def test_license_wins() -> None:
    print("\n── 3. 与授权码的关系 ──────────────────────────────")
    old_keys = lic.PUBLIC_KEYS
    lic.PUBLIC_KEYS = TEST_KEYS
    lic.clear_cache()
    try:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)

            # 已授权：试用根本不开始。
            code = lic.issue("buyer@example.com", TEST_SEED, license_id="RC-TRIAL1")
            lic.activate(code, root)
            st = lic.status(root)
            check(st["active"] and st["trial"]["state"] == "licensed",
                  "已授权时试用状态是 licensed", str(st["trial"]))
            lic.note_ai_success(root)
            check(not (root / lic.TRIAL_NAME).exists(),
                  "已授权的人不会开始试用计时")

            # 移除授权后回落到剩余试用天数（不是直接锁死）。
            lic.deactivate(root)
            write_trial(root, days=3)
            st = lic.status(root)
            check(st["ai_allowed"] and st["trial"]["days_left"] == 4,
                  "移除授权后按剩余试用继续", str(st["trial"]))

            # 试用也过期了才真的拦。
            write_trial(root, days=9)
            expect_code(lambda: lic.require(root), "license.trial_expired",
                        "授权和试用都没了才拦住")
    finally:
        lic.PUBLIC_KEYS = old_keys
        lic.clear_cache()


# ── 4. 真实闸门与 HTTP ───────────────────────────────────────────────
def test_gate_and_http() -> None:
    print("\n── 4. 闸门与 HTTP ─────────────────────────────────")
    import run

    class Quiet(run.Handler):
        def log_message(self, *args):       # noqa: D401
            return

    old_keys, old_root = lic.PUBLIC_KEYS, store.DEFAULT_LIBRARY
    lic.PUBLIC_KEYS = TEST_KEYS
    lic.clear_cache()
    api.reset_engine()
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        store.DEFAULT_LIBRARY = root
        srv = run._Server(("127.0.0.1", 0),
                          functools.partial(Quiet, directory=str(run.WEB)))
        port = int(srv.server_address[1])
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            def get(path):
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
                try:
                    with urllib.request.urlopen(req, timeout=10) as res:
                        return res.status, json.loads(res.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode("utf-8") or "{}")

            status, st = get("/api/license")
            check(status == 200 and st["trial"]["state"] == "unused",
                  "HTTP 返回未开始的试用", str(st.get("trial")))
            check(not (root / lic.TRIAL_NAME).exists(),
                  "GET /api/license 不会开始计时")

            # 引擎构造成功才允许 AI —— 试用未开始时能拿到引擎。
            import book.engine as engine_mod
            old_factory = engine_mod.get_engine
            engine_mod.get_engine = lambda name=None: _FakeEngine()
            try:
                api.reset_engine()
                check(isinstance(api._get_engine(), _FakeEngine),
                      "试用期内能拿到引擎")
            finally:
                engine_mod.get_engine = old_factory
                api.reset_engine()

            write_trial(root, days=8)
            import book.engine as engine_mod2
            old_factory = engine_mod2.get_engine
            engine_mod2.get_engine = lambda name=None: _FakeEngine()
            try:
                api.reset_engine()
                expect_code(api._get_engine, "license.trial_expired",
                            "试用过期后拿不到引擎")
                out = api.ai_ask("t", [], "q")
                check(out.get("code") == "license.trial_expired",
                      "ai_ask 返回试用结束", str(out)[:120])
            finally:
                engine_mod2.get_engine = old_factory
                api.reset_engine()
        finally:
            srv.shutdown()
            srv.server_close()
    store.DEFAULT_LIBRARY = old_root
    lic.PUBLIC_KEYS = old_keys
    lic.clear_cache()


def main() -> int:
    test_states()
    test_clock()
    test_license_wins()
    test_gate_and_http()
    if failures:
        print(f"\n{len(failures)} 项失败：")
        for name in failures:
            print("  -", name)
        return 1
    print("\n全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
