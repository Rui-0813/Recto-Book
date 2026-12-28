"""冒烟测试打出来的 exe：数据落点、单实例、日志、退出。

为什么非要用**临时 APPDATA**
----------------------------
冻结版的书库在 ``%APPDATA%\\ai-chat-book\\library``。测试若直接用真实
APPDATA，就会把用户的书、教程"已读"标记和设置搅在一起。这里给子进程
换一个 APPDATA，跑完整个目录删掉 —— 用户的数据一个字节都不动。

检查清单：
  1. 启动后 ``/api/app/status`` 可访问，``frozen=true``；
  2. 数据根 = 临时 APPDATA，书库目录被创建，``first_run=true``；
  3. 安装目录里**没有**冒出 ``library/``；
  4. 第二个实例立刻退出（exit 0），第一个仍在服务；
  5. 退出接口关掉服务、删 runtime.json、进程 exit 0；
  6. ``logs/app.log`` 有启动记录（无控制台时这是唯一的错误出口）。

    D:\\Myapps\\Python.3.14.6\\python.exe tools\\verify_frozen.py
    ... tools\\verify_frozen.py --keep   # 保留临时数据根，便于排查
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXE = ROOT / "dist" / "ai-chat-book" / "ai-chat-book.exe"

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    print(f"[{'  OK  ' if cond else ' FAIL '}] {label}"
          + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def wait_status(port: int, timeout: float = 60.0) -> dict | None:
    """等 exe 把服务绑上端口。首次启动要解包/建目录，给足 60 秒。"""
    url = f"http://127.0.0.1:{port}/api/app/status"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as r:
                return json.load(r)
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(0.25)
    return None


def child_env(appdata: Path, port: int, mutex: str) -> dict:
    env = os.environ.copy()
    env["APPDATA"] = str(appdata)
    env["ACB_NO_BROWSER"] = "1"
    env["ACB_PORT"] = str(port)
    env["ACB_MUTEX"] = mutex
    # 父进程可能带着开发用的覆盖项，不能漏给冻结版。
    env.pop("ACB_HOME", None)
    env.pop("ACB_LIBRARY", None)
    return env


def quit_app(port: int) -> bool:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/app/quit", data=b"{}", method="POST",
        headers={"Content-Type": "application/json", "X-ACB-Action": "quit"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.load(r).get("ok") is True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass

    if not EXE.is_file():
        print(f"找不到 {EXE}\n先跑 tools\\build_windows.py")
        return 1

    keep = "--keep" in sys.argv
    tmp = Path(tempfile.mkdtemp(prefix="acb-verify-"))
    home = tmp / "ai-chat-book"
    port = free_port()
    mutex = f"Local\\acb-verify-{os.getpid()}"
    env = child_env(tmp, port, mutex)
    proc = None

    print(f"exe     {EXE}")
    print(f"临时根  {tmp}")
    print(f"端口    {port}\n")

    try:
        proc = subprocess.Popen([str(EXE)], env=env, cwd=str(EXE.parent))
        status = wait_status(port)
        print("\n== 启动与数据根 ==")
        check(status is not None, "服务起来了")
        status = status or {}
        check(status.get("app") == "ai-chat-book", "app id")
        check(status.get("frozen") is True, "frozen=true")
        check(status.get("data_home") == str(home),
              "数据根 = 临时 APPDATA", status.get("data_home"))
        check(status.get("first_run") is True, "空目录 → first_run=true")
        check((home / "library").is_dir(), "library/ 已创建")
        check(not (EXE.parent / "library").exists(),
              "安装目录里没有冒出 library/")

        print("\n== 单实例 ==")
        t0 = time.time()
        second = subprocess.run([str(EXE)], env=env, cwd=str(EXE.parent),
                                capture_output=True, timeout=60)
        elapsed = time.time() - t0
        check(second.returncode == 0, "第二个实例正常退出",
              f"exit={second.returncode}, {elapsed:.1f}s")
        check(elapsed < 30, "没有自己再起一个服务", f"{elapsed:.1f}s")
        again = wait_status(port, timeout=5)
        check(bool(again), "第一个实例仍在服务")

        print("\n== 退出 ==")
        check(quit_app(port), "退出接口返回 ok:true")
        try:
            code = proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            code = None
        check(code == 0, "进程正常退出", f"exit={code}")
        check(not (home / "runtime.json").exists(), "runtime.json 已删除")

        print("\n== 日志 ==")
        log = home / "logs" / "app.log"
        text = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
        check(log.is_file() and text.strip() != "", "logs/app.log 有内容")
        check("frozen=True" in text, "启动日志记录了 frozen=True")
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        if keep:
            print(f"\n保留临时数据根：{tmp}")
        else:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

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
