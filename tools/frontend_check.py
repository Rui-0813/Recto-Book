"""前端模块级自测 —— 无头 Edge 打开 ``web/_livetest.html``。

这台机器没有 Node / npm（前端本来就零构建），所以用系统自带的 Edge：
起一个静态服务 → 无头打开测试页 → 等脚本跑完 → dump DOM → 看
``#out[data-result]``。

    D:\\Myapps\\Python.3.14.6\\python.exe tools\\frontend_check.py

退出码 0 = PASS。这不是完整的浏览器端到端测试，只验证模块能加载、
渲染抽取之后的函数行为一致、NDJSON 半行能拼回来。
"""

from __future__ import annotations

import functools
import subprocess
import sys
import tempfile
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

EDGE_CANDIDATES = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
)


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def find_edge() -> Path:
    for p in EDGE_CANDIDATES:
        if p.is_file():
            return p
    raise SystemExit("找不到 Edge。请手动把 msedge.exe 路径加进 EDGE_CANDIDATES。")


def main() -> int:
    edge = find_edge()
    handler = functools.partial(QuietHandler, directory=str(WEB))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    url = f"http://127.0.0.1:{port}/_livetest.html"
    try:
        with tempfile.TemporaryDirectory(prefix="edge-profile-") as profile:
            proc = subprocess.run(
                [
                    str(edge),
                    "--headless=new",
                    "--disable-gpu",
                    "--no-first-run",
                    "--no-default-browser-check",
                    f"--user-data-dir={profile}",
                    # 自测页会按需加载 5MB 的 Mermaid；8 秒在冷启动时
                    # 偶尔不够，给 12 秒余量（不影响正常测试耗时）。
                    "--virtual-time-budget=12000",
                    "--dump-dom",
                    url,
                ],
                capture_output=True,
                timeout=90,
            )
    finally:
        httpd.shutdown()
        httpd.server_close()

    out = proc.stdout.decode("utf-8", "replace")
    if 'data-result="PASS"' in out:
        print("[PASS] 前端模块自测全部通过")
        return 0

    # 失败时把页面里的结果行抠出来，别让人去翻一屏 HTML
    print("[FAIL] 前端模块自测未通过")
    if 'data-result="RUNNING"' in out:
        print("       页面脚本没有跑完（可能是模块加载失败 / 语法错误）")
    start = out.find('<pre id="out"')
    if start >= 0:
        snippet = out[start:start + 2000]
        print(snippet)
    err = proc.stderr.decode("utf-8", "replace").strip()
    if err:
        print("--- edge stderr ---")
        print(err[-3000:])
    return 1


if __name__ == "__main__":
    sys.exit(main())
