"""无头 Edge 打开「导入的对话」—— 验证前端接线。

不联网、不碰真实书库：临时 library + 真实导入入口 + 真 ThreadingHTTPServer。

检查：
    · 书架上有「导入的对话」组和**两本书**（一段对话一本）
    · 书架工具栏有「导入…」按钮
    · 每本书只有自己那段正文、一章；页眉书名 = 对话标题
    · 结构编辑没有把导入书当成普通书（body 不带 is-live）

    D:\\Myapps\\Python.3.14.6\\python.exe tools\\import_ui_check.py
"""

from __future__ import annotations

import functools
import json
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
from book import api  # noqa: E402
from book.sources.imported import ImportedSource  # noqa: E402
from book.sources.registry import SourceRegistry  # noqa: E402

EDGE_CANDIDATES = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
)

EXPORT = [
    {"name": "第一段对话", "chat_messages": [
        {"sender": "human", "text": "第一章的问"},
        {"sender": "assistant", "text": (
            "第一章的答\n\n"
            "$$\\int_0^1 x^2\\,dx = \\frac{1}{3}$$\n\n"
            "行内公式 $x^2$ 也要能渲染。\n\n"
            "<box border radius=\"lg\" padding={3}>\n"
            "  <title size=\"lg\">组件标题</title>\n"
            "  <slider min={0} max={10} value={5}/>\n"
            "</box>\n\n"
            "<AsyncImage query=\"教材封面\" />"
        )},
    ]},
    {"name": "第二段对话", "chat_messages": [
        {"sender": "human", "text": "第二章的问"},
        {"sender": "assistant", "text": "第二章的答"},
    ]},
]

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    print(f"[{'  OK  ' if cond else ' FAIL '}] {label}"
          + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class QuietHandler(run.Handler):
    def log_message(self, *args):
        pass


def find_edge() -> Path:
    for p in EDGE_CANDIDATES:
        if p.is_file():
            return p
    raise SystemExit("找不到 Edge")


def attr_tag(html: str, tag_id: str) -> str:
    m = re.search(r"<[^>]*\bid=\"" + re.escape(tag_id) + r"\"[^>]*>", html)
    return m.group(0) if m else ""


def dump(url: str) -> str:
    with tempfile.TemporaryDirectory(prefix="edge-profile-") as profile:
        proc = subprocess.run(
            [str(find_edge()), "--headless=new", "--disable-gpu",
             "--no-first-run", "--no-default-browser-check",
             f"--user-data-dir={profile}",
             "--virtual-time-budget=10000", "--dump-dom", url],
            capture_output=True, timeout=90)
    return proc.stdout.decode("utf-8", "replace")


def main() -> int:
    old_source = api._source
    old_ov, old_arr = api.overrides.load, api.arrange.load
    old_anns = api.store.load_annotations

    with tempfile.TemporaryDirectory(prefix="import-ui-") as tmp:
        root = Path(tmp)
        imports_root = root / "imports"

        upload = root / "upload.json"
        upload.write_text(json.dumps(EXPORT, ensure_ascii=False),
                          encoding="utf-8")

        api._source = SourceRegistry([ImportedSource(imports_root)])
        api._cache.clear()
        api._library_cache = None
        api.overrides.load = lambda: {}
        api.arrange.load = lambda: {"books": []}
        api.store.load_annotations = lambda root=None: []

        result = api.import_export(upload, "我的导出.json",
                                   root=imports_root)

        handler = functools.partial(QuietHandler, directory=str(run.WEB))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{port}"
        try:
            shelf = dump(base + "/")
            book1 = dump(base + "/?book=" + result["books"][0]["book_id"])
            book2 = dump(base + "/?book=" + result["books"][1]["book_id"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            api._source = old_source
            api.overrides.load, api.arrange.load = old_ov, old_arr
            api.store.load_annotations = old_anns
            api._cache.clear()
            api._library_cache = None

    print(f"       书架 {len(shelf)} 字符 · 两本书页 "
          f"{len(book1)} / {len(book2)} 字符")

    check("导入的对话" in shelf, "书架有「导入的对话」组")
    check("第一段对话" in shelf and "第二段对话" in shelf,
          "书架上两段对话各成一本书")
    check("id=\"import-file-btn\"" in shelf, "书架有「导入…」按钮")
    check("id=\"import-file\"" in shelf, "隐藏的文件选择器存在")

    for i, (book, want) in enumerate(
            ((book1, "第一段对话"), (book2, "第二段对话")), 1):
        body = re.search(r"<body[^>]*>", book)
        body_tag = body.group(0) if body else ""
        check("is-live" not in body_tag, f"第 {i} 本不是 live 模式")
        check(book.count('class="chapter-start"') == 1,
              f"第 {i} 本只有一章",
              str(book.count('class="chapter-start"')))
        title = re.search(r'id="book-title"[^>]*>([^<]*)<', book)
        check(bool(title) and want in title.group(1),
              f"第 {i} 本页眉书名是对话标题",
              title.group(1) if title else "")

    check("第一章的问" in book1 and "第一章的答" in book1, "第一段正文在第一本")
    check("第二章的问" not in book1, "第一本不含第二段正文")
    check("第二章的问" in book2 and "第二章的答" in book2, "第二段正文在第二本")
    check("第一章的问" not in book2, "第二本不含第一段正文")
    check(book1.count('class="katex"') >= 2,
          "行内 + 块级公式都被 KaTeX 渲染",
          f"{book1.count('class=\"katex\"')} 处")
    # KaTeX 会在 MathML 的 <annotation> 里保留 TeX 原文（给读屏和复制用），
    # 所以不能断言 \int 消失；要断言的是**可见的 $$ 分隔符**没有了。
    check("$$" not in book1, "页面上不再出现 $$ 分隔符")
    check('class="katex-html"' in book1, "KaTeX 的可视层已生成")
    # 组件 DSL：正文渲染成组件，不再是一堆 <box> 原文。
    # 隐藏的「源码」<pre> 里当然还有原文，断言只看剥掉它之后的正文。
    b1_body = re.sub(r'<pre class="md-widget__raw"[\s\S]*?</pre>', '', book1)
    check('class="md-widget"' in book1, "组件块渲染成 .md-widget")
    check('class="w-slider"' in book1, "slider 渲染成 range")
    check("组件标题" in b1_body, "组件标题进入正文")
    check("&lt;box" not in b1_body, "正文里不再出现转义的 <box>")
    check("w-image--fillable" in book1, "AsyncImage 占位可绑定")
    check("右键绑定/切换图片" in book1, "绑定提示出现在导入书里")
    check("右键绑定/切换图片" not in book2 and "w-image--fillable" not in book2,
          "没有占位的书不出现绑定入口")

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败")
        return 1
    print("[PASS] 导入书的界面状态正确")
    return 0


if __name__ == "__main__":
    sys.exit(main())
