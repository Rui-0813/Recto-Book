"""授权码：算法、格式、存储、HTTP、AI 闸门。

跑法（项目里没有 pytest，测试都是普通脚本）：

    D:\\Myapps\\Python.3.14.6\\python.exe -X utf8 tests\\test_license.py

测试用**自己生成的临时密钥对**替换 ``license.PUBLIC_KEYS``，不依赖仓库外
那把真实私钥；结束时恢复原列表并清缓存。
"""

from __future__ import annotations

import base64
import functools
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zlib
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from book import api, ed25519  # noqa: E402
from book import license as lic  # noqa: E402
from book import store  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    print(f"[{'  OK  ' if cond else ' FAIL '}] {label}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(label)


def b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


#: 测试专用密钥（固定种子，保证可复现）。绝不用于发真码。
TEST_SEED = bytes(range(32))
TEST_PUB = ed25519.public_key(TEST_SEED)
TEST_KEYS = [("rc1", base64.b64encode(TEST_PUB).decode("ascii"))]


def craft(payload: dict, seed: bytes = TEST_SEED) -> str:
    """按授权码格式手工签一张码，用来构造各种异常载荷。"""
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    sig = ed25519.sign(seed, raw)
    return "RC1-" + b64e(zlib.compress(raw, 9)) + "." + b64e(sig)


def base_payload(**over) -> dict:
    payload = {
        "v": 1, "p": "recto", "email": "buyer@example.com",
        "edition": "pro", "issued": "2026-10-22", "id": "RC-TEST01",
    }
    payload.update(over)
    return payload


def expect_code(fn, code: str, label: str) -> None:
    try:
        fn()
        check(False, label, "没有抛异常")
    except Exception as e:                      # noqa: BLE001
        got = str(getattr(e, "err_code", "") or "")
        check(got == code, label, f"期望 {code}，实际 {got or type(e).__name__}: {e}")


def expire_trial(root, days: int = 8) -> None:
    """把试用开始时间写到 N 天前，让 7 天试用过期。

    这几个测试原本测的是「没有任何授权码时 AI 被拦住」；0.4 起新装的
    用户自带 7 天试用，所以要先把试用耗掉才是「真的拦住」。
    """
    from datetime import datetime, timedelta
    when = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    (Path(root) / lic.TRIAL_NAME).write_text(
        json.dumps({"v": 1, "started_at": when}), encoding="utf-8")
    lic.clear_cache()


# ── 1. Ed25519（RFC 8032 §7.1 TEST 1–3）──────────────────────────────
VECTORS = [
    ("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
     "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
     "",
     "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
     "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
    ("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
     "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
     "72",
     "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
     "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
    ("c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
     "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
     "af82",
     "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
     "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"),
]


def test_ed25519() -> None:
    print("\n── 1. Ed25519 官方向量 ────────────────────────────")
    for n, (sk_h, pk_h, m_h, sig_h) in enumerate(VECTORS, 1):
        sk, pk = bytes.fromhex(sk_h), bytes.fromhex(pk_h)
        msg, sig = bytes.fromhex(m_h), bytes.fromhex(sig_h)
        check(ed25519.public_key(sk) == pk, f"向量 {n} 公钥派生")
        check(ed25519.sign(sk, msg) == sig, f"向量 {n} 签名")
        check(ed25519.verify(pk, msg, sig), f"向量 {n} 验签")
        check(not ed25519.verify(pk, msg + b"x", sig), f"向量 {n} 改消息后拒绝")

    sk, pk, msg = bytes.fromhex(VECTORS[0][0]), bytes.fromhex(VECTORS[0][1]), b"hello"
    sig = ed25519.sign(sk, msg)
    bad = bytearray(sig)
    bad[10] ^= 1
    check(not ed25519.verify(pk, msg, bytes(bad)), "改签名字节后拒绝")
    s = int.from_bytes(sig[32:], "little")
    malleable = sig[:32] + (s + ed25519._Q).to_bytes(32, "little")
    check(not ed25519.verify(pk, msg, malleable), "S+L 可塑性签名被拒绝")
    check(not ed25519.verify(pk, msg, sig[:63]), "截断签名被拒绝")


# ── 2. 格式与载荷 ────────────────────────────────────────────────────
def test_format() -> None:
    print("\n── 2. 授权码格式 ──────────────────────────────────")
    old = lic.PUBLIC_KEYS
    lic.PUBLIC_KEYS = TEST_KEYS
    lic.clear_cache()
    try:
        code = lic.issue("buyer@example.com", TEST_SEED, license_id="RC-TEST01")
        payload = lic.verify(code)
        check(payload["email"] == "buyer@example.com", "签发/验签往返")
        check(payload["id"] == "RC-TEST01", "授权编号保留")

        wrapped = code[:20] + "\n  " + code[20:120] + "\r\n\t" + code[120:] + "  "
        check(lic.verify(wrapped)["email"] == "buyer@example.com",
              "换行 / 空格 / 制表符容错")
        check(lic.verify("rc1-" + code[4:])["email"] == "buyer@example.com",
              "小写前缀容错")
        check(lic.verify("\ufeff" + code + "\u200b")["email"] == "buyer@example.com",
              "BOM / 零宽字符容错")

        # 改签名区（点号之后）一定走到验签失败；改压缩数据区可能先解压失败，
        # 那也是拒绝，但错误码会是 bad_format。
        dot = code.index(".")
        tampered = code[:dot + 5] + ("A" if code[dot + 5] != "A" else "B") + code[dot + 6:]
        expect_code(lambda: lic.verify(tampered), "license.invalid", "篡改签名后验签失败")
        # 改载荷但保留旧签名（重新压缩）：签名覆盖的是 JSON 字节，必须失败。
        payload = lic.parse(code)
        payload["email"] = "attacker@example.com"
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
        stale = "RC1-" + b64e(zlib.compress(raw, 9)) + code[dot:]
        expect_code(lambda: lic.verify(stale), "license.invalid", "改载荷后验签失败")

        expect_code(lambda: lic.verify(""), "license.empty", "空码")
        expect_code(lambda: lic.verify("RC1-abc"), "license.bad_format", "缺点号")
        expect_code(lambda: lic.verify("RC1-a.b.c"), "license.bad_format", "多个点")
        expect_code(lambda: lic.verify("RC2-abc.def"),
                    "license.unsupported_version", "RC2 提示版本太新")

        expect_code(lambda: lic.verify(craft(base_payload(p="other"))),
                    "license.wrong_product", "别的产品")
        expect_code(lambda: lic.verify(craft(base_payload(v=2))),
                    "license.unsupported_version", "载荷版本过新")
        expect_code(lambda: lic.verify(craft(base_payload(email="nope"))),
                    "license.bad_format", "邮箱格式错误")
        expect_code(lambda: lic.verify(craft(base_payload(issued="昨天"))),
                    "license.bad_format", "签发日期格式错误")
        expect_code(lambda: lic.verify(craft(base_payload(exp="2000-01-01"))),
                    "license.expired", "过期码")

        bomb = "RC1-" + b64e(zlib.compress(b"\0" * 200_000, 9)) + "." + b64e(b"\0" * 64)
        expect_code(lambda: lic.verify(bomb), "license.payload_too_big", "解压炸弹被挡住")

        # 公钥列表为空：不是格式问题，而是构建配置问题。
        lic.PUBLIC_KEYS = []
        expect_code(lambda: lic.verify(code), "license.invalid", "没有可用公钥时拒绝")
        lic.PUBLIC_KEYS = TEST_KEYS
    finally:
        lic.PUBLIC_KEYS = old
        lic.clear_cache()


# ── 3. 存储与状态 ────────────────────────────────────────────────────
def test_store() -> None:
    print("\n── 3. 授权文件 ────────────────────────────────────")
    old = lic.PUBLIC_KEYS
    lic.PUBLIC_KEYS = TEST_KEYS
    lic.clear_cache()
    try:
        code = lic.issue("buyer@example.com", TEST_SEED, license_id="RC-TEST01")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            st = lic.status(root)
            check(not st["active"] and st["reason"] == "missing", "没有文件 = 未激活")
            check("code" not in st, "状态里没有授权码")
            check(st["ai_allowed"] and st["trial"]["state"] == "unused",
                  "新装用户有 7 天试用", str(st.get("trial")))

            st = lic.activate(code, root)
            check(st["active"] and st["email"] == "buyer@example.com", "激活成功")
            path = root / lic.LICENSE_NAME
            stored = json.loads(path.read_text(encoding="utf-8"))
            check(set(stored) == {"code", "activated_at"}, "只存 code 与激活时间",
                  str(sorted(stored)))
            check("code" not in st, "状态不回传授权码")

            before = path.read_bytes()
            expect_code(lambda: lic.activate("RC1-bad.code", root),
                        "license.bad_format", "无效码激活失败")
            check(path.read_bytes() == before, "无效码不覆盖已有授权")
            check(lic.status(root)["active"], "失败后旧授权仍在")

            path.write_text("{oops", encoding="utf-8")
            lic.clear_cache()
            st = lic.status(root)
            check(not st["active"] and st["reason"] == "corrupt", "损坏文件 = 未激活")

            # 改**中间**一个字符。
            #
            # 为什么不能改最后一位（2026-10-25 踩到）：签名是 64 字节 =
            # 512 bit，base64 后是 86 个字符，末位只承载 2 个有效 bit，
            # 另外 4 个是补齐位 —— 解码时会被丢掉。改末位可能只动了补齐位，
            # 解出来的签名一字不差，验签照样通过，这条断言就随机失败。
            mid = len(code) // 2
            path.write_text(json.dumps({
                "code": code[:mid]
                + ("B" if code[mid] != "B" else "C")
                + code[mid + 1:]}), encoding="utf-8")
            lic.clear_cache()
            st = lic.status(root)
            # 只要求「未激活」，别锁死具体的错误码：改中间的字符多半
            # 直接变成 bad_format（base64 连长度都对不上），未必走到验签失败。
            check(not st["active"] and st["reason"] == "invalid",
                  "文件里的码被改过 = 未激活", st.get("code", ""))

            lic.activate(code, root)
            check(lic.status(root)["active"], "重新激活后恢复")
            # 绕过缓存：外部把文件改坏，下一次 status 必须看得到。
            path.write_text("{}", encoding="utf-8")
            future = time.time() + 100
            os.utime(path, (future, future))
            check(not lic.status(root)["active"], "缓存按 mtime 失效")

            lic.deactivate(root)
            check(not lic.status(root)["active"], "移除授权")
            lic.deactivate(root)          # 重复移除不该报错
            check(True, "重复移除不报错")
    finally:
        lic.PUBLIC_KEYS = old
        lic.clear_cache()


# ── 4. AI 闸门（不需要网络）─────────────────────────────────────────
class _FakeEngine:
    def __init__(self) -> None:
        self.model = "fake"


def test_gate() -> None:
    print("\n── 4. AI 闸门 ─────────────────────────────────────")
    old_keys, old_root, old_factory = lic.PUBLIC_KEYS, store.DEFAULT_LIBRARY, None
    lic.PUBLIC_KEYS = TEST_KEYS
    lic.clear_cache()
    api.reset_engine()
    try:
        import book.engine as engine_mod
        with tempfile.TemporaryDirectory() as d:
            store.DEFAULT_LIBRARY = Path(d)
            code = lic.issue("buyer@example.com", TEST_SEED)

            # 试用没开始时 AI 是放行的（0.4 的自助试用）。
            check(lic.require(d)["ai_allowed"], "试用未开始时 AI 可用")

            expire_trial(d)
            expect_code(api._get_engine, "license.trial_expired",
                        "试用过期且未授权时拿不到引擎")
            # ai_ask 内部把异常转成 {error, code}，不向上抛。
            out = api.ai_ask("t", [], "q")
            check(out.get("code") == "license.trial_expired",
                  "ai_ask 被拦住", str(out)[:120])

            lic.activate(code, d)
            old_factory = engine_mod.get_engine
            engine_mod.get_engine = lambda name=None: _FakeEngine()
            api.reset_engine()
            check(isinstance(api._get_engine(), _FakeEngine), "授权后能拿到引擎")

            # 关键回归：引擎已经缓存，移除授权后下一次调用仍必须被拦住。
            # （试用已经过期，所以移除后没有任何兜底。）
            lic.deactivate(d)
            expect_code(api._get_engine, "license.trial_expired",
                        "停用后即使引擎已缓存也被拦住")
    finally:
        if old_factory is not None:
            engine_mod.get_engine = old_factory
        store.DEFAULT_LIBRARY = old_root
        lic.PUBLIC_KEYS = old_keys
        lic.clear_cache()
        api.reset_engine()


# ── 5. HTTP ──────────────────────────────────────────────────────────
class QuietHandler:
    """占位，实际在 run_server() 里动态继承 run.Handler。"""


def http_call(port: int, method: str, path: str, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    hdrs = {"Content-Type": "application/json"} if body is not None else {}
    hdrs.update(headers or {})
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            return res.status, json.loads(res.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw or "{}")
        except ValueError:
            return e.code, {"raw": raw}


def test_http() -> None:
    print("\n── 5. HTTP 接口 ────────────────────────────────────")
    import run

    class Quiet(run.Handler):
        def log_message(self, *args):       # noqa: D401
            return

    old_keys, old_root = lic.PUBLIC_KEYS, store.DEFAULT_LIBRARY
    lic.PUBLIC_KEYS = TEST_KEYS
    lic.clear_cache()
    with tempfile.TemporaryDirectory() as d:
        store.DEFAULT_LIBRARY = Path(d)
        srv = run._Server(("127.0.0.1", 0),
                          functools.partial(Quiet, directory=str(run.WEB)))
        port = int(srv.server_address[1])
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            code = lic.issue("buyer@example.com", TEST_SEED, license_id="RC-HTTP01")
            hdr = {"X-ACB-Action": "license"}
            expire_trial(d)          # 先耗掉自助试用，才测得到「未授权被拦」

            status, st = http_call(port, "GET", "/api/license")
            check(status == 200 and st["active"] is False, "GET 未激活")
            check("code" not in st, "GET 不泄露授权码")
            check(st["ai_allowed"] is False and st["trial"]["state"] == "expired",
                  "GET 带试用状态", str(st.get("trial")))

            status, out = http_call(port, "POST", "/api/license/activate",
                                    {"code": code})
            check(status == 403, "激活缺 CSRF 头 = 403", str(status))

            status, out = http_call(port, "POST", "/api/license/activate",
                                    {"code": "RC1-nope.nope"}, hdr)
            check(status == 200 and out["ok"] is False
                  and out["code"] == "license.bad_format",
                  "无效码 = 200 + ok:false", str(out)[:120])

            # 书内对话在未授权时应该在发响应头之前就被挡住（403，不是 502）。
            sid = "a" * 32
            status, out = http_call(port, "POST", f"/api/live/{quote(sid)}/reply", {})
            check(status == 403 and out.get("code") == "license.trial_expired",
                  "书内对话未授权 = 403 + trial_expired", str(status))

            status, out = http_call(port, "POST", "/api/license/activate",
                                    {"code": code}, hdr)
            check(status == 200 and out["ok"] and out["license"]["active"],
                  "有效码激活成功")
            status, st = http_call(port, "GET", "/api/license")
            check(st["active"] and st["email"] == "buyer@example.com",
                  "GET 已激活")

            # 已激活时贴错码：旧授权不能被说成没了。
            status, out = http_call(port, "POST", "/api/license/activate",
                                    {"code": "RC1-nope.nope"}, hdr)
            check(out["ok"] is False and out["license"]["active"] is True,
                  "贴错码不影响已有授权")

            status, out = http_call(port, "POST", "/api/license/deactivate",
                                    {}, hdr)
            check(status == 200 and out["license"]["active"] is False,
                  "移除授权")
        finally:
            srv.shutdown()
            srv.server_close()
    store.DEFAULT_LIBRARY = old_root
    lic.PUBLIC_KEYS = old_keys
    lic.clear_cache()


def main() -> int:
    test_ed25519()
    test_format()
    test_store()
    test_gate()
    test_http()

    print()
    if failures:
        print(f"{len(failures)} 项失败：")
        for name in failures:
            print("  -", name)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
