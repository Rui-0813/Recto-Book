"""无头 Edge 打开一本真实的 live 书 —— 验证 main.js 的接线。

不联网、不碰真实书库：临时 library + 假引擎 + 真 ThreadingHTTPServer。
检查的是「打开后应该长什么样」：

    · body 带 is-live，输入框可见
    · 翻页被关掉（live 强制滚动）
    · 阅读工具条可见（live 书也支持 AI 重新分章）
    · 正文里有问答、目录里有章
    · 块 id 带 `<sid8>:` 视图前缀（和后端 assemble 一致）

    D:\\Myapps\\Python.3.14.6\\python.exe tools\\live_ui_check.py
"""

from __future__ import annotations

import base64
import functools
import re
import subprocess
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

import run  # noqa: E402
from book import api, live_files, plan as plan_mod  # noqa: E402
from book.engine.base import Engine  # noqa: E402
from book.sources.live import LiveSource  # noqa: E402
from book.sources.registry import SourceRegistry  # noqa: E402

#: 1×1 的合法 PNG —— 只为让页面渲染图能被浏览器解码，不关心内容。
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
    "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")

EDGE_CANDIDATES = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
)

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    print(f"[{'  OK  ' if cond else ' FAIL '}] {label}"
          + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class QuietHandler(run.Handler):
    def log_message(self, *args):
        pass


class NoEngine(Engine):
    """打开书不会用引擎；万一用了就明确失败。"""

    name = "none"

    def ask(self, prompt, *, timeout=180):
        raise RuntimeError("UI 检查不应该调用 AI")

    def stream_events(self, messages, *, include_usage=True, timeout=180):
        raise RuntimeError("UI 检查不应该调用 AI")
        yield


def find_edge() -> Path:
    for p in EDGE_CANDIDATES:
        if p.is_file():
            return p
    raise SystemExit("找不到 Edge")


def attr_tag(html: str, tag_id: str) -> str:
    """把带某个 id 的开始标签抠出来，便于检查 hidden / disabled。"""
    m = re.search(r"<[^>]*\bid=\"" + re.escape(tag_id) + r"\"[^>]*>", html)
    return m.group(0) if m else ""


def main() -> int:
    old_source = api._source
    old_engine = api._get_engine
    old_ov, old_arr = api.overrides.load, api.arrange.load
    old_anns = api.store.load_annotations

    with tempfile.TemporaryDirectory(prefix="live-ui-") as tmp:
        live = LiveSource(Path(tmp) / "live")
        sid = live.create_session()
        live.append_message(sid, "human", "第一问：什么是书？")
        live.append_message(sid, "assistant", "书是一种容器。\n\n它把话收起来。")
        live.append_message(sid, "human", "第二问：那对话呢？")
        live.append_message(sid, "assistant", "对话是书的原料。")

        # 第三轮带一个文件附件：验证正文里真的渲染成文件小条。
        # 附一张 1×1 的页面渲染图，验证它被收进折叠组而不是摊在正文里。
        doc_mid = "1" * 32
        recs = live_files.save_files(
            Path(tmp) / "media", sid, doc_mid,
            [{"data": b"hello file", "name": "笔记.txt", "ext": "txt",
              "kind": "text", "mime": "text/plain", "text": "hello file",
              "chars": 10, "pages": 0, "note": "", "truncated": False,
              "page_images": [{"page": 3, "data": TINY_PNG,
                               "w": 1, "h": 1}]}])
        live.append_message(sid, "human", "看一下这个文件", id=doc_mid,
                            files=recs)
        live.append_message(sid, "assistant", "收到。")

        # 富输出：任务清单 / 折叠答案 / Mermaid。这一条只验证前端渲染，
        # 不经过模型，所以用固定的 Markdown 原文。
        live.append_message(sid, "assistant", (
            "- [x] 第一步\n"
            "- [ ] 第二步\n\n"
            "<details><summary>答案</summary>\n\n"
            "**42**\n\n"
            "</details>\n\n"
            "```mermaid\n"
            "flowchart LR\n"
            "A[问题] --> B[答案]\n"
            "```"
        ))

        # 另一场辅导会话：打开它时左栏顶部应该出现计划面板。
        tsid = live.create_session()
        live.append_message(tsid, "human", "我想三周学会 Python")
        live.append_message(tsid, "assistant", "先问你三个问题。")
        plan_mod.create(tsid, root=live.root)
        plan_mod.append_intake(tsid, "我想三周学会 Python", root=live.root)
        plan_mod.set_items(tsid, [
            {"id": "p1", "title": "变量与类型", "done": True},
            {"id": "p2", "title": "条件与循环", "done": False},
        ], root=live.root)

        api._source = SourceRegistry([live])
        api._get_engine = lambda: NoEngine()
        api._cache.clear()
        api._library_cache = None
        api.overrides.load = lambda: {}
        api.arrange.load = lambda: {"books": []}
        api.store.load_annotations = lambda root=None: []

        handler = functools.partial(QuietHandler, directory=str(run.WEB))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        book_id = api.live_book_id(sid)
        url = f"http://127.0.0.1:{port}/?book={book_id}"
        tutor_url = f"http://127.0.0.1:{port}/?book={api.live_book_id(tsid)}"

        def render_page(target: str):
            with tempfile.TemporaryDirectory(prefix="edge-profile-") as profile:
                return subprocess.run(
                    [str(find_edge()), "--headless=new", "--disable-gpu",
                     "--no-first-run", "--no-default-browser-check",
                     f"--user-data-dir={profile}",
                     "--virtual-time-budget=12000", "--dump-dom", target],
                    capture_output=True, timeout=90)

        try:
            proc = render_page(url)
            tutor_proc = render_page(tutor_url)
        finally:
            httpd.shutdown()
            httpd.server_close()
            api._source = old_source
            api._get_engine = old_engine
            api.overrides.load, api.arrange.load = old_ov, old_arr
            api.store.load_annotations = old_anns
            api._cache.clear()
            api._library_cache = None

    html = proc.stdout.decode("utf-8", "replace")
    print(f"       页面大小 {len(html)} 字符")

    body = re.search(r"<body[^>]*>", html)
    body_tag = body.group(0) if body else ""
    check("is-live" in body_tag, "body 带 is-live")

    composer = attr_tag(html, "composer")
    check(bool(composer) and "hidden" not in composer, "输入框可见")
    check("id=\"composer-input\"" in html, "输入框元素存在")
    check("id=\"composer-attach\"" in html, "发图片按钮存在")
    check("id=\"composer-file\"" in html and "multiple" in attr_tag(html, "composer-file"),
          "文件选择器支持多选")
    check("id=\"composer-attachments\"" in html, "缩略图条存在")
    check("id=\"composer-hint\"" in html, "模型能力提示位存在")

    mode = attr_tag(html, "mode-toggle")
    check("disabled" in mode, "翻页按钮被禁用", )
    page_nav = attr_tag(html, "page-nav")
    check("hidden" in page_nav, "翻页导航隐藏")

    # 0.3.0 起 live 书也支持「AI 重新分章」（后端按快照 + 新内容续接），
    # 所以 read-tools 不再对 live 书隐藏。只有内置教程才隐藏。
    read_tools = attr_tag(html, "read-tools")
    check("hidden" not in read_tools, "live 书的阅读工具条可见")

    check("第一问：什么是书？" in html, "用户第一问排进正文")
    check("书是一种容器。" in html, "AI 回答排进正文")
    check("第二问：那对话呢？" in html, "用户第二问排进正文")
    check("对话是书的原料。" in html, "AI 第二答排进正文")

    check(html.count("chapter-start") >= 3, "三轮对话各有一章",
          )
    check(f'data-block-id="{sid[:8]}:' in html, "块 id 带视图前缀")

    # 文件附件在正文里渲染成小条（chip--file），不是一段空文字
    check("chip--file" in html, "文件块渲染成文件小条")
    check("笔记.txt" in html, "文件小条上显示文件名")

    # 富输出：任务清单、折叠答案、Mermaid 容器
    check(html.count('class="md-task') >= 2, "任务清单渲染成复选框",
          str(html.count('class="md-task')))
    check("md-tasklist" in html, "任务清单列表有专用样式")
    check("md-details" in html, "折叠答案渲染成 details")
    check("md-details__summary" in html and "答案" in html,
          "折叠块标题正确")
    check("md-mermaid" in html, "Mermaid 块有渲染容器")

    # PDF 页面渲染图：收进默认收起的折叠组，不在正文里摊开
    check("page-figs" in html, "页面图渲染成折叠组")
    check("PDF 第 3 页" in html, "折叠组里有页码图注")
    hit = re.search(r'<details class="page-figs"([^>]*)>', html)
    check(bool(hit) and "open" not in hit.group(1), "折叠组默认收起",
          hit.group(1) if hit else "")

    title = re.search(r'id="book-title"[^>]*>([^<]*)<', html)
    check(bool(title) and "第一问" in title.group(1),
          "页眉书名取第一条人话", title.group(1) if title else "")

    # 普通对话不该出现计划面板
    check("hidden" in attr_tag(html, "tutor-plan"),
          "普通对话不显示计划面板")

    # ── 辅导书：左栏顶部常驻学习计划 ───────────────────────────────
    tutor_html = tutor_proc.stdout.decode("utf-8", "replace")
    print(f"       辅导页面大小 {len(tutor_html)} 字符")
    panel = attr_tag(tutor_html, "tutor-plan")
    check(bool(panel) and "hidden" not in panel, "辅导书显示计划面板")
    check(tutor_html.count("tutor-plan__item") >= 2,
          "面板渲染出计划步骤",
          str(tutor_html.count("tutor-plan__item")))
    check("变量与类型" in tutor_html and "条件与循环" in tutor_html,
          "步骤文字来自 plan.json")
    check("1/2" in tutor_html, "面板显示进度 1/2")
    check("我想三周学会 Python" in tutor_html,
          "副标题取 intake[0]")
    check("tutor-plan__replan" in tutor_html and "重新规划" in tutor_html,
          "面板有「重新规划」按钮")

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败")
        err = proc.stderr.decode("utf-8", "replace").strip()
        if err:
            print("--- edge stderr ---")
            print(err[-2000:])
        return 1
    print("[PASS] live 书打开后的界面状态正确")
    return 0


if __name__ == "__main__":
    sys.exit(main())
