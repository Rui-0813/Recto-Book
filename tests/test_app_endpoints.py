"""阶段 4：应用自身的 HTTP 契约 + 运行时杂活。

覆盖六件事：
  1. ``/api/app/status`` 的形状，且语言跟着请求走；
  2. ``/api/app/quit`` 的 CSRF 头校验，以及退出后服务**真的**停了；
  3. runtime.json 的读写，且只删自己写的那一份；
  4. 探测「端口上是不是我们」，以及 find_running 的顺序；
  5. 单实例互斥量：第二个实例拿不到；
  6. ``_bind``：本应用占端口 → 抛 _AlreadyRunning；别的程序占 → 换端口。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_app_endpoints.py
"""

from __future__ import annotations

import functools
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

import run  # noqa: E402
from book import __version__, paths, runtime  # noqa: E402
from book.sources.builtin import TUTORIAL_SID, TUTORIAL_SID_EN  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    print(f"[{'  OK  ' if cond else ' FAIL '}] {label}"
          + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class QuietHandler(run.Handler):
    def log_message(self, *args):
        pass


class ForeignHandler(SimpleHTTPRequestHandler):
    """假装成别的程序：端口能被绑定，但没有 /api/app/status。

    必须**不**继承 run.Handler —— 否则探测会成功，测不到「不是我们」
    这个分支（这正是第一版写错的地方）。
    """

    def log_message(self, *args):
        pass


@contextmanager
def home_at(path: Path):
    """把 data_home() 指到临时目录 —— 绝不写用户真实的 %APPDATA%。"""
    old = os.environ.get("ACB_HOME")
    os.environ["ACB_HOME"] = str(path)
    try:
        yield path
    finally:
        if old is None:
            os.environ.pop("ACB_HOME", None)
        else:
            os.environ["ACB_HOME"] = old


def start(handler_cls=QuietHandler):
    """在随机端口起一个真实的 run.Handler 服务器。

    用 ``run._Server`` 而不是 ThreadingHTTPServer：生产环境的端口独占
    语义（关掉 SO_REUSEADDR）也必须在测试里生效，否则 _bind 的分支
    根本触发不了。
    """
    srv = run._Server(
        ("127.0.0.1", 0),
        functools.partial(handler_cls, directory=str(run.WEB)))
    port = int(srv.server_address[1])
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, port, thread


def stop(srv, thread) -> None:
    srv.shutdown()
    thread.join(timeout=5)
    srv.server_close()


def call(base: str, path: str, method: str = "GET",
         headers: dict | None = None, body: str | None = None):
    hdrs = dict(headers or {})
    data = body.encode("utf-8") if body is not None else None
    req = urllib.request.Request(base + path, data=data, headers=hdrs,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


# ── 1. status ────────────────────────────────────────────────────────

def test_status() -> None:
    print("\n== /api/app/status ==")
    srv, port, thread = start()
    base = f"http://127.0.0.1:{port}"
    try:
        status, data = call(base, "/api/app/status")
        check(status == 200, "HTTP 200", str(status))
        check(data.get("app") == runtime.APP_ID, "app id")
        check(data.get("version") == __version__,
              "版本与 book.__version__ 一致", data.get("version"))
        check(data.get("frozen") is False, "开发模式 frozen=false")
        check(data.get("data_home") == str(paths.data_home()),
              "data_home 是当前数据根", data.get("data_home"))
        check(data.get("library") == str(paths.library_root()),
              "library 是当前书库根")
        check(data.get("first_run") == bool(paths.FIRST_RUN),
              "first_run 与 paths.FIRST_RUN 一致")
        check(data.get("port") == port, "port 是实际监听端口")
        check(data.get("url") == f"http://127.0.0.1:{port}/", "url")
        check(data.get("lang") == "zh", "默认语言 zh")

        sid = str((data.get("tutorial") or {}).get("session_id") or "")
        check(len(sid) == 32 and all(c in "0123456789abcdef" for c in sid),
              "教程 SID 是 32 位小写十六进制", sid)
        check(sid == TUTORIAL_SID, "默认是中文教程")
        check((data.get("tutorial") or {}).get("book_id", "").startswith("b-"),
              "教程书 id")

        # Accept-Language 决定教程版本 —— 和 /api/library 的规则一致。
        _, en = call(base, "/api/app/status",
                     headers={"Accept-Language": "en-US,en;q=0.9"})
        check(en.get("lang") == "en", "Accept-Language: en → lang=en")
        check((en.get("tutorial") or {}).get("session_id") == TUTORIAL_SID_EN,
              "英文请求拿到英文教程")
    finally:
        stop(srv, thread)


# ── 2. quit ──────────────────────────────────────────────────────────

def test_quit() -> None:
    print("\n== /api/app/quit ==")
    srv, port, thread = start()
    base = f"http://127.0.0.1:{port}"
    try:
        # 没有自定义头 = 跨站表单能发出来的那种请求，必须拒绝。
        status, data = call(base, "/api/app/quit", method="POST",
                            headers={"Content-Type": "application/json"},
                            body="{}")
        check(status == 403, "缺 X-ACB-Action → 403", str(status))
        check(data.get("code") == "app.quit_forbidden", "错误码 app.quit_forbidden")
        _, alive = call(base, "/api/app/status")
        check(alive.get("app") == runtime.APP_ID, "被拒之后服务仍然活着")

        status, _ = call(base, "/api/app/quit", method="POST",
                         headers={"Content-Type": "application/json",
                                  "X-ACB-Action": "no"},
                         body="{}")
        check(status == 403, "头的值不对 → 403", str(status))

        status, data = call(base, "/api/app/quit", method="POST",
                            headers={"Content-Type": "application/json",
                                     "X-ACB-Action": "quit"},
                            body="{}")
        check(status == 200 and data.get("ok") is True, "带正确头 → ok:true")
        thread.join(timeout=5)
        check(not thread.is_alive(), "serve_forever 已退出")

        srv.server_close()             # 关掉监听 socket，连接才会被拒
        refused = False
        try:
            urllib.request.urlopen(base + "/api/app/status", timeout=1)
        except (urllib.error.URLError, OSError):
            refused = True
        check(refused, "退出后端口不再接受请求")
    finally:
        if thread.is_alive():
            srv.shutdown()
            thread.join(timeout=5)
        try:
            srv.server_close()
        except OSError:
            pass


# ── 3. runtime.json ──────────────────────────────────────────────────

def test_runtime_file() -> None:
    print("\n== runtime.json ==")
    with tempfile.TemporaryDirectory() as tmp:
        with home_at(Path(tmp)):
            check(runtime.read_runtime() is None, "没有文件时返回 None")
            path = runtime.write_runtime(12345, "http://127.0.0.1:12345/")
            info = runtime.read_runtime() or {}
            check(path is not None and Path(path).is_file(), "文件已写出")
            check(info.get("app") == runtime.APP_ID, "app 字段")
            check(info.get("pid") == os.getpid(), "pid 是当前进程")
            check(info.get("port") == 12345, "port")
            check(info.get("version") == __version__, "version")

            # 别的实例写的文件：clear_runtime 绝不能删。
            (Path(tmp) / "runtime.json").write_text(
                json.dumps({"app": runtime.APP_ID, "pid": os.getpid() + 1}),
                encoding="utf-8")
            runtime.clear_runtime()
            check((Path(tmp) / "runtime.json").exists(),
                  "pid 对不上 → 不删")

            runtime.write_runtime(23456, "u")
            runtime.clear_runtime()
            check(not (Path(tmp) / "runtime.json").exists(),
                  "自己写的 → 正常删除")

            (Path(tmp) / "runtime.json").write_text("{", encoding="utf-8")
            check(runtime.read_runtime() is None, "坏 JSON 当没有")


# ── 4. 探测 / find_running ───────────────────────────────────────────

def test_probe() -> None:
    print("\n== probe / find_running ==")
    srv, port, thread = start()
    base = f"http://127.0.0.1:{port}"
    try:
        info = runtime.probe(port)
        check(bool(info), "探测到本应用")
        check((info or {}).get("port") == port, "回报的是这个端口")

        with tempfile.TemporaryDirectory() as tmp:
            with home_at(Path(tmp)):
                check(runtime.find_running(port) == f"{base}/",
                      "runtime.json 缺失时仍能按首选端口找到")
                runtime.write_runtime(port, f"{base}/")
                check(runtime.find_running(1) == f"{base}/",
                      "优先用 runtime.json 记的端口")

                # 一个刚刚释放的端口：确定没有监听。
                probe_sock = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
                free_port = int(probe_sock.server_address[1])
                probe_sock.server_close()
                check(runtime.probe(free_port, timeout=0.3) is None,
                      "关闭的端口探测不到")
                # 注意：runtime.json 还指着正在跑的那个实例，find_running
                # 会先读它 —— 想测「找不到」必须先删掉。
                runtime.clear_runtime()
                check(runtime.find_running(free_port) is None,
                      "没有任何实例时返回 None")

        # 别的程序占了端口：/api/app/status 不是我们的 JSON → 不算找到。
        foreign = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            functools.partial(ForeignHandler, directory=str(run.WEB)))
        fport = int(foreign.server_address[1])
        ft = threading.Thread(target=foreign.serve_forever, daemon=True)
        ft.start()
        try:
            check(runtime.probe(fport, timeout=0.5) is None,
                  "端口上是 HTML 而不是我们的 status → None")
        finally:
            stop(foreign, ft)
    finally:
        stop(srv, thread)


# ── 5. 单实例互斥量 ──────────────────────────────────────────────────

def test_mutex() -> None:
    print("\n== 单实例 ==")
    if os.name != "nt":
        print("      跳过：命名互斥量只在 Windows 上有意义")
        return
    old = os.environ.get("ACB_MUTEX")
    os.environ["ACB_MUTEX"] = "Local\\acb-test-%d" % os.getpid()
    try:
        check(runtime.acquire_single_instance() is True, "第一个实例拿到互斥量")
        check(runtime.acquire_single_instance() is False,
              "第二个实例拿不到（ErrorAlreadyExists）")
        runtime.release_single_instance()
        check(runtime.acquire_single_instance() is True,
              "释放之后可以重新获取")
    finally:
        runtime.release_single_instance()
        if old is None:
            os.environ.pop("ACB_MUTEX", None)
        else:
            os.environ["ACB_MUTEX"] = old


# ── 6. 端口选择 ──────────────────────────────────────────────────────

def test_preferred_port() -> None:
    print("\n== ACB_PORT ==")
    old = os.environ.pop("ACB_PORT", None)
    try:
        check(runtime.preferred_port() == runtime.DEFAULT_PORT, "默认 8765")
        os.environ["ACB_PORT"] = "9123"
        check(runtime.preferred_port() == 9123, "合法值被采用")
        os.environ["ACB_PORT"] = "abc"
        check(runtime.preferred_port() == runtime.DEFAULT_PORT, "非法值退回默认")
        os.environ["ACB_PORT"] = "70000"
        check(runtime.preferred_port() == runtime.DEFAULT_PORT, "越界退回默认")
    finally:
        if old is None:
            os.environ.pop("ACB_PORT", None)
        else:
            os.environ["ACB_PORT"] = old


def test_bind() -> None:
    print("\n== _bind ==")
    handler = functools.partial(QuietHandler, directory=str(run.WEB))

    # 本应用占着：应当识别成「已经在跑」。
    srv, port, thread = start()
    try:
        try:
            run._bind(handler, port)
            check(False, "被本应用占用时应抛 _AlreadyRunning")
        except run._AlreadyRunning as e:
            check(f"127.0.0.1:{port}" in e.url, "报出已在运行的地址", e.url)
    finally:
        stop(srv, thread)

    # 别的程序占着：换一个端口启动，绝不能误判成「已有实例」。
    foreign = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        functools.partial(ForeignHandler, directory=str(run.WEB)))
    fport = int(foreign.server_address[1])
    ft = threading.Thread(target=foreign.serve_forever, daemon=True)
    ft.start()
    try:
        server, chosen = run._bind(handler, fport)
        try:
            check(chosen != fport, "被别的程序占用 → 换端口",
                  f"{fport} → {chosen}")
            check(chosen > 0, "新端口是系统分配的")
        finally:
            server.server_close()
    finally:
        stop(foreign, ft)


def main() -> int:
    test_status()
    test_quit()
    test_runtime_file()
    test_probe()
    test_mutex()
    test_preferred_port()
    test_bind()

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
