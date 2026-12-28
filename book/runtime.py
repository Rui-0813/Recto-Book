"""单实例、端口、运行时文件、启动期致命错误 —— 打包版的「外壳」杂活。

为什么单独一个模块
------------------
``run.py`` 是启动器，但它的正文已经全是 HTTP 路由。把这些东西塞进去，
路由和进程管理会缠在一起。这里只依赖标准库（和 ``paths``），不 import
api / store —— 启动顺序要求这些逻辑**先于**业务模块跑完。

四件事
------
1. **单实例**：Windows 命名互斥量。第二个实例不启动服务，只把浏览器
   指到已经在跑的那个。
2. **端口**：默认 8765，``ACB_PORT`` 可覆盖；被占时先探测「是不是我们自己」，
   是我们的人就开浏览器退出，不是就换一个空闲端口。
3. **runtime.json**：把 pid / 端口 / url 写进数据根，供下一个实例和排障使用。
   正常退出时删除；**只删自己写的那一份**（按 pid 判断）。
4. **致命错误弹窗**：``console=False`` 下没有终端，崩溃必须靠 MessageBoxW。

⚠ 互斥量名用 ``Local\\`` 前缀：``Global\\`` 要管理员权限，而且跨用户会话
   —— 同一台机器上两个 Windows 用户各开一份是合法的。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

from . import paths

#: 应用的身份标识。``/api/app/status`` 和 runtime.json 都用它，
#: 探测端口时靠它区分「我们」和「别的程序」。
APP_ID = "ai-chat-book"

DEFAULT_PORT = 8765

#: 进程启动时刻（本模块 import 时）。用于 status 和 runtime.json。
STARTED_AT = time.strftime("%Y-%m-%dT%H:%M:%S")

_log = logging.getLogger("acb.runtime")

#: 持有互斥量句柄的模块级引用 —— 一旦被 GC，句柄关闭，单实例就失效了。
_mutex_handle: Any = None


def mutex_name() -> str:
    """命名互斥量。``ACB_MUTEX`` 只给测试用：测试不该和正在跑的开发服务抢。"""
    return os.environ.get("ACB_MUTEX") or r"Local\ai-chat-book"


#: POSIX 单实例锁的句柄。和 _mutex_handle 同理，必须常驻：
#: 一旦被 GC，文件描述符关闭，锁也就跟着释放了。
_lock_file: Any = None


def _acquire_posix_lock() -> bool:
    """macOS / Linux 的单实例：给数据目录里的 app.lock 加 flock 排他锁。

    flock 随进程退出（含 SIGKILL）自动释放，不需要清理残留文件，
    也不会像 pid 文件那样被复用的 pid 骗到。
    """
    global _lock_file
    try:
        import fcntl
    except ImportError:             # 理论上进不来；真缺了就放弃单实例
        return True
    try:
        lock_path = paths.data_home() / "app.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+b")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:             # 已经被别的实例锁住
            handle.close()
            return False
        _lock_file = handle
        return True
    except Exception:               # noqa: BLE001
        _log.warning("单实例锁创建失败，按单实例放行", exc_info=True)
        return True


def acquire_single_instance() -> bool:
    """尝试成为「唯一实例」。

    返回 True 表示可以继续启动；False 表示已经有实例在跑。

    macOS / Linux 走 ``_acquire_posix_lock``（app.lock 上的 flock 排他锁）；
    锁文件不可写或没有 fcntl 时放行 —— 和 Windows 分支「宁可让用户启动」
    的取舍保持一致。
    """
    global _mutex_handle
    if os.name != "nt":
        return _acquire_posix_lock()
    import ctypes

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, True, mutex_name())
    if not handle:
        # 创建失败（权限、资源耗尽）时按「没有别的实例」处理：
        # 宁可让用户启动，也不要因为一个探测失败把程序挡在门外。
        _log.warning("创建互斥量失败，按单实例放行")
        return True
    if kernel32.GetLastError() == 183:      # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return False
    _mutex_handle = handle
    return True


def release_single_instance() -> None:
    """显式释放互斥量（测试用；正常退出由进程终止自动释放）。"""
    global _mutex_handle, _lock_file
    if _mutex_handle and os.name == "nt":
        import ctypes
        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(_mutex_handle))
    _mutex_handle = None
    if _lock_file is not None:
        try:
            _lock_file.close()
        except OSError:
            _log.warning("关闭单实例锁文件失败", exc_info=True)
        _lock_file = None


# ── runtime.json ─────────────────────────────────────────────────────

def runtime_path() -> Path:
    return paths.data_home() / "runtime.json"


def read_runtime() -> dict | None:
    """读 runtime.json；坏文件当没有。"""
    try:
        data = json.loads(runtime_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_runtime(port: int, url: str) -> Path | None:
    """原子写 runtime.json。失败只记日志 —— 它只是排障辅助，不该挡住启动。"""
    path = runtime_path()
    payload = {
        "app": APP_ID,
        "pid": os.getpid(),
        "port": int(port),
        "url": url,
        "version": _version(),
        "started_at": STARTED_AT,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(tmp, path)
        return path
    except OSError:
        _log.exception("写 runtime.json 失败：%s", path)
        return None


def clear_runtime() -> None:
    """删除 runtime.json —— **只删自己写的**。

    第二个实例可能会因为探测失败提前退出，如果它无条件删文件，
    正在跑的那个实例的记录就没了。pid 对不上就什么都不做。
    """
    info = read_runtime()
    if not info or int(info.get("pid") or -1) != os.getpid():
        return
    try:
        runtime_path().unlink(missing_ok=True)
    except OSError:
        _log.exception("删除 runtime.json 失败")


def _version() -> str:
    # 延迟 import：book/__init__ 只放版本号，没有循环风险，
    # 但 import 它的副作用比读一个常量更值得推迟。
    from . import __version__
    return __version__


# ── 探测已在运行的实例 ───────────────────────────────────────────────

def probe(port: int, timeout: float = 0.6) -> dict | None:
    """GET /api/app/status，确认那个端口上的确实是这个应用。

    只在本机 127.0.0.1 上探测。超时短是刻意的：启动时不能为了一个
    可能根本不存在的旧实例卡住。
    """
    url = "http://127.0.0.1:%d/api/app/status" % int(port)
    req = urllib.request.Request(url, headers={"Cache-Control": "no-store"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("app") != APP_ID:
        return None
    return data


def find_running(preferred: int) -> str | None:
    """找已经在跑的实例，返回它的 url。

    顺序：runtime.json 记的端口 → ``preferred``。两个都探测是因为
    runtime.json 可能被删（用户手动清理）而实例还活着。
    """
    ports: list[int] = []
    info = read_runtime()
    if info and info.get("port"):
        try:
            ports.append(int(info["port"]))
        except (TypeError, ValueError):
            pass
    if int(preferred) not in ports:
        ports.append(int(preferred))

    for port in ports:
        status = probe(port)
        if status:
            url = status.get("url") or "http://127.0.0.1:%d/" % port
            return str(url)
    return None


def wait_for_running(preferred: int, tries: int = 15,
                     delay: float = 0.2) -> str | None:
    """另一个实例刚启动、服务还没绑上端口时，等它一会儿。

    互斥量比 HTTP 服务先就位，所以第二个实例可能落在「另一个进程活着，
    但端口还没监听」的窗口里。最多等 3 秒，之后按失败处理。
    """
    for i in range(max(1, tries)):
        url = find_running(preferred)
        if url:
            return url
        if i + 1 < tries:
            time.sleep(delay)
    return None


def preferred_port() -> int:
    """``ACB_PORT`` 优先；非法值退回默认，并记一条日志。"""
    raw = os.environ.get("ACB_PORT")
    if not raw:
        return DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError:
        port = -1
    if not (1 <= port <= 65535):
        _log.warning("ACB_PORT 不是合法端口：%r，改用 %d", raw, DEFAULT_PORT)
        return DEFAULT_PORT
    return port


# ── 浏览器 / 致命错误 ────────────────────────────────────────────────

def open_browser(url: str) -> None:
    """打开浏览器。``ACB_NO_BROWSER=1`` 用于冒烟测试（冻结版验证脚本靠它）。"""
    if os.environ.get("ACB_NO_BROWSER"):
        _log.info("ACB_NO_BROWSER 已设置，不打开浏览器：%s", url)
        return
    try:
        webbrowser.open(url)
    except Exception:               # noqa: BLE001 —— 打不开浏览器不该让程序退出
        _log.exception("打开浏览器失败：%s", url)


def _osascript_alert(title: str, message: str) -> None:
    """macOS 的致命错误弹窗：走 osascript，不依赖 tkinter 是否被打进包。

    AppleScript 字符串字面量里的反斜杠和双引号必须转义，换行要压成空格
    （脚本里出现裸换行会直接语法错）。BS 用 chr(92) 拼，省得在源码里
    写一串反斜杠。
    """
    BS = chr(92)

    def esc(text: str) -> str:
        return (text.replace(BS, BS * 2).replace('"', BS + '"')
                    .replace("\r", " ").replace("\n", " "))
    try:
        import subprocess
        script = 'display alert "%s" message "%s" as critical' % (
            esc(title), esc(message))
        subprocess.run(["osascript", "-e", script], check=False, timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:               # noqa: BLE001
        _log.exception("osascript 弹窗失败")


def fatal_dialog(title: str, message: str) -> None:
    """启动期致命错误：写日志，无控制台时弹一个 MessageBox。

    只在「没有终端可看」时弹窗（frozen）。开发模式下 traceback 就在终端里，
    再弹一个模态框只会挡住它。
    """
    _log.critical("%s：%s", title, message)
    if not paths.is_frozen():
        return
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)
        except Exception:           # noqa: BLE001
            _log.exception("弹窗失败")
    elif sys.platform == "darwin":
        _osascript_alert(title, message)
