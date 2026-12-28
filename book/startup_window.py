"""冻结版的启动窗口 —— 让「双击图标」真的出现一个界面。

为什么需要它
------------
界面在浏览器里，但 Microsoft Store 认证有一条是「启动后要有界面」。
一个只起本地服务、再弹出浏览器的进程，从审核员的角度看是"闪一下就没有了"，
容易被判成没有 UI 的启动器。

这个窗口是**最小的原生窗口**：只用标准库 ``tkinter``，零新依赖、零新构建步骤。

职责边界（很重要）
------------------
它只做三件事：**显示状态、打开界面、退出程序**。不承载任何业务 ——
书、标注、设置仍然全在本地服务里，关掉窗口不会丢数据（每次改动都已落盘）。

只在冻结版出现：开发模式有终端、有 Ctrl+C，多一个窗口只是碍事。
设置 ``ACB_NO_WINDOW=1`` 也能关掉（``tools/verify_frozen.py`` 这类
无人值守的冒烟测试会用它）。

线程模型
--------
Windows 上 Tk 必须在**主线程**里创建和跑 ``mainloop()``，所以启动顺序要反过来：
                                  开发模式          冻结版（本模块）
    主线程                        serve_forever     Tk mainloop
    后台线程                      —                 serve_forever
两个线程通过 ``threading.Event`` 和 80ms 轮询交接 —— **不跨线程碰 Tk**。
"""

from __future__ import annotations

import os
import sys
import threading

from book import __version__, paths, runtime

#: 界面文字一律中英并列：这个窗口出现在浏览器之前，
#: 那时还读不到界面语言（语言存在浏览器的 localStorage 里）。
TITLE = "Recto"


def enabled() -> bool:
    """冻结版 + Windows + tkinter 可用 + 没被 ``ACB_NO_WINDOW`` 关掉。

    任何一条不满足都退回老的终端模式：**窗口是加分项，绝不能变成启动阻塞**。
    """
    if os.environ.get("ACB_NO_WINDOW"):
        return False
    if not (paths.is_frozen() and sys.platform == "win32"):
        return False
    try:
        import tkinter  # noqa: F401
    except Exception:               # noqa: BLE001 —— 缺 tcl/tk 就当没有窗口
        return False
    return True


class StartupWindow:
    """一个不可缩放的小窗口：状态 + 地址 + 两个按钮。"""

    #: 主线程轮询间隔。80ms 肉眼已经算"立刻"，又不会白烧 CPU。
    TICK_MS = 80

    def __init__(self, server, url: str,
                 warm: threading.Thread | None = None) -> None:
        import tkinter as tk
        from tkinter import ttk

        self._server = server
        self._url = url
        self._warm = warm
        self._stopped = threading.Event()
        self._closing = False
        self._ready = False
        self._opened = False

        root = self._root = tk.Tk()
        root.title(TITLE)
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", self.quit)
        self._set_icon(root, tk)

        body = ttk.Frame(root, padding=(18, 14, 18, 12))
        body.grid(row=0, column=0)

        head = ttk.Frame(body)
        head.grid(row=0, column=0, sticky="ew")
        ttk.Label(head, text=TITLE,
                  font=("Microsoft YaHei UI", 15, "bold")).grid(
            row=0, column=0, sticky="w")
        head.columnconfigure(0, weight=1)
        ttk.Label(head, text=f"v{__version__}",
                  foreground="#6b6b76").grid(row=0, column=1, sticky="e")

        self._status = tk.StringVar(value="正在启动… / Starting…")
        ttk.Label(body, textvariable=self._status,
                  font=("Microsoft YaHei UI", 10)).grid(
            row=1, column=0, sticky="w", pady=(12, 4))

        # 只读但**可以选中复制**的地址框
        entry = ttk.Entry(body, width=42, font=("Consolas", 9))
        entry.insert(0, url)
        entry.configure(state="readonly")
        entry.grid(row=2, column=0, sticky="ew")

        row = ttk.Frame(body)
        row.grid(row=3, column=0, sticky="e", pady=(16, 0))
        ttk.Button(row, text="打开界面 / Open",
                   command=self.open_ui, width=17).grid(row=0, column=0)
        ttk.Button(row, text="退出程序 / Quit",
                   command=self.quit, width=17).grid(row=0, column=1, padx=(8, 0))

        self._center(root)

    # ── 外观 ─────────────────────────────────────────────────────
    @staticmethod
    def _set_icon(root, tk) -> None:
        """任务栏图标。拿不到就算了 —— 图标不值得让启动失败。"""
        try:
            ico = paths.bundle_root() / "web" / "icon.ico"
            if ico.is_file():
                root.iconbitmap(default=str(ico))
        except Exception:           # noqa: BLE001
            pass

    @staticmethod
    def _center(root) -> None:
        """窗口居中偏上：竖直方向放 1/3 处比正中更符合"刚启动"的视觉重心。"""
        root.update_idletasks()
        w = root.winfo_reqwidth()
        h = root.winfo_reqheight()
        x = max(0, (root.winfo_screenwidth() - w) // 2)
        y = max(0, (root.winfo_screenheight() - h) // 3)
        root.geometry(f"+{x}+{y}")

    # ── 动作 ─────────────────────────────────────────────────────
    def open_ui(self) -> None:
        """打开（或重新打开）浏览器界面。重复点只是再开一个标签页。"""
        runtime.open_browser(self._url)
        self._opened = True

    def quit(self) -> None:
        """退出程序：先请求服务停下，再等它真的停下才销毁窗口。

        点窗口的 X 也走这里 —— 桌面软件的常规预期就是"关窗口 = 退出"。
        这时候浏览器里那个标签页会打不开，这是有意为之：
        数据每次改动都已落盘，不存在"还没保存"的东西。
        """
        if self._closing:
            return
        self._closing = True
        self._status.set("正在退出… / Quitting…")
        threading.Thread(target=self._server.shutdown, name="win-quit",
                         daemon=True).start()

    # ── 主循环 ───────────────────────────────────────────────────
    def _serve(self) -> None:
        try:
            self._server.serve_forever()
        finally:
            self._stopped.set()

    def _tick(self) -> None:
        if self._stopped.is_set():
            self._root.destroy()
            return

        if not self._closing and not self._ready:
            # warm 是书库预热线程；它跑完就说明首屏数据已经就位。
            if self._warm is None or not self._warm.is_alive():
                self._ready = True
                self._status.set("已就绪 / Ready")
                if not self._opened:
                    self.open_ui()

        self._root.after(self.TICK_MS, self._tick)

    def run(self) -> None:
        """起服务线程 → 跑 Tk 主循环。**返回即代表服务已停**。"""
        threading.Thread(target=self._serve, name="http", daemon=True).start()
        self._root.after(self.TICK_MS, self._tick)
        self._root.mainloop()


def run(server, url: str, warm: threading.Thread | None = None) -> None:
    """``run.py`` 用的入口：建窗、跑起来、阻塞到服务停止。

    单独留一个模块级函数，是因为 ``run.py`` 只该知道"有没有窗口"和
    "跑完收工"这两件事，不该自己 new 一个窗口对象。
    """
    StartupWindow(server, url, warm).run()
