"""无头 Edge 验证内置教程 —— 置顶、只读、首次自动打开且只开一次。

不碰真实书库：``api._source`` 换成只含教程的注册表，overrides / arrange /
annotations 全部替换成空实现。页面本身走真实的 ``run.py`` 静态服务。

两次 Edge 启动共用同一个 user-data-dir：
  第一次  first_run=True  → 教程自动打开
  第二次  已看过教程      → 回到书架，教程组排第一

    D:\\Myapps\\Python.3.14.6\\python.exe tools\\tutorial_ui_check.py
"""

from __future__ import annotations

import functools
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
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
from book.sources.builtin import BuiltinSource, TUTORIAL_SID  # noqa: E402
from book.sources.registry import SourceRegistry  # noqa: E402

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


class SilentDict(dict):
    """overrides.load() 替身：只读、永远是空配置。"""


def find_edge() -> Path:
    for p in EDGE_CANDIDATES:
        if p.is_file():
            return p
    raise SystemExit("找不到 Edge")


def dump_dom(edge: Path, url: str, profile: str) -> str:
    proc = subprocess.run(
        [str(edge), "--headless=new", "--disable-gpu",
         "--no-first-run", "--no-default-browser-check",
         f"--user-data-dir={profile}",
         "--virtual-time-budget=10000", "--dump-dom", url],
        capture_output=True, timeout=90)
    return proc.stdout.decode("utf-8", "replace")


def attr_tag(html: str, tag_id: str) -> str:
    m = re.search(r"<[^>]*\bid=\"" + re.escape(tag_id) + r"\"[^>]*>", html)
    return m.group(0) if m else ""


def body_tag(html: str) -> str:
    m = re.search(r"<body[^>]*>", html)
    return m.group(0) if m else ""


def main() -> int:
    lang = "en" if "--lang" in sys.argv and "en" in sys.argv else "zh"
    expect = {
        "zh": {"cookies": "", "q": "页边栏", "title": "新手教程",
               "first_q": "这是什么软件？", "chapters": 14,
               "prefix": "7c1a9e4d:", "live": "我的对话",
               "thinking": "读者问的是「三栏分别做什么」"},
        "en": {"cookies": "acb.lang=en", "q": "rail",
               "title": "Getting Started", "first_q": "What is this app?",
               "chapters": 14, "prefix": "9f2c7b6a:", "live": "My conversations",
               "thinking": "The reader is asking what each pane is for"},
    }[lang]

    def headers() -> dict:
        return {"Cookie": expect["cookies"]} if expect["cookies"] else {}

    old_source = api._source
    old_ov, old_arr = api.overrides.load, api.arrange.load
    old_anns = api.store.load_annotations
    old_first_run = api.paths.FIRST_RUN

    with tempfile.TemporaryDirectory(prefix="tutorial-ui-") as tmp:
        api._source = SourceRegistry([BuiltinSource()])
        api._cache.clear()
        api._library_cache = None
        api.overrides.load = lambda: SilentDict()
        api.arrange.load = lambda: {"books": []}
        api.store.load_annotations = lambda root=None: []
        api.paths.FIRST_RUN = True          # 模拟全新安装

        # 静态目录复制一份：加一个只在测试里用的页面，用来模拟用户
        # 「回到书架」（showShelf 会删掉 KEY_BOOK）。同源才共享 localStorage。
        web = Path(tmp) / "web"
        shutil.copytree(run.WEB, web)
        (web / "_test_clear.html").write_text(
            "<script>localStorage.removeItem('acb.book');"
            "location.replace('/');</script>", encoding="utf-8")
        # 语言必须在应用启动前写进 localStorage（同源页面共享）。
        (web / "_test_lang.html").write_text(
            f"<script>localStorage.setItem('acb.lang','{lang}');"
            "location.replace('/');</script>", encoding="utf-8")

        handler = functools.partial(QuietHandler, directory=str(web))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{port}"

        lib = json.load(urllib.request.urlopen(
            urllib.request.Request(base + "/api/library", headers=headers())))
        tut = lib.get("tutorial") or {}
        book_id = tut.get("book_id") or ""

        # ── 后端契约：教程只读，但能搜索 ──
        print(f"── 1. HTTP 契约（{lang}）───────────────────────────")
        check(lib.get("first_run") is True, "首启标记为 true")
        req = urllib.request.Request(
            base + "/api/search?q=" + urllib.parse.quote(expect["q"]),
            headers=headers())
        hit = json.load(urllib.request.urlopen(req))
        titles = [g.get("book_title") for g in hit.get("groups") or []]
        check(expect["title"] in titles, f"搜索「{expect['q']}」命中教程",
              repr(titles))

        # ── 1b. 教程引用的截图都能真的打开 ──
        # 图片是教程里唯一「缺失也不报错」的资源：路径写错只会显示破图。
        # 这里同时覆盖「JSON 引用了不存在的文件」与「静态路由断了」两种坏法。
        data_file = "tutorial.json" if lang == "zh" else "tutorial.en.json"
        raw_json = (ROOT / "book" / "builtin" / data_file).read_text(
            encoding="utf-8")
        imgs = sorted(set(re.findall(r'/tutorial/[^"]+\.png', raw_json)))
        bad_imgs: list[str] = []
        for src in imgs:
            try:
                with urllib.request.urlopen(base + src, timeout=10) as resp:
                    ctype = resp.headers.get("Content-Type", "")
                    ok = resp.status == 200 and ctype.startswith("image/")
            except urllib.error.HTTPError as e:
                ok, ctype = False, f"HTTP {e.code}"
            if not ok:
                bad_imgs.append(f"{src} ({ctype or '无类型'})")
        check(bool(imgs) and not bad_imgs, "教程截图都能打开",
              f"{len(imgs)} 张" + (f"；坏图：{', '.join(bad_imgs)}" if bad_imgs else ""))

        edit_headers = {"Content-Type": "application/json", **headers()}
        edit_req = urllib.request.Request(
            base + "/api/edit",
            data=json.dumps({"action": "rename_view_book",
                             "book_id": book_id, "title": "改名试试"}).encode(),
            headers=edit_headers, method="POST")
        try:
            urllib.request.urlopen(edit_req)
            edit_status, edit_body = 200, ""
        except urllib.error.HTTPError as e:
            edit_status, edit_body = e.code, e.read().decode("utf-8", "replace")
        check(edit_status >= 400
              and ("内置" in edit_body or "builtin_readonly" in edit_body),
              "改名教程被 HTTP 拒绝", f"{edit_status} {edit_body[:60]}")

        edge = find_edge()
        with tempfile.TemporaryDirectory(prefix="edge-tutorial-") as profile:
            # ── 第一次打开：教程自动出现 ──
            print("\n── 2. 首次启动自动打开 ───────────────────────────")
            # 先经过一个同源小页把语言写进 localStorage，再跳回应用。
            first = dump_dom(edge, base + "/_test_lang.html", profile)
            check("is-builtin" in body_tag(first), "body 带 is-builtin")
            check("is-shelf" not in body_tag(first), "没有停在书架")
            check(expect["first_q"] in first, "教程第一章已渲染")
            check(first.count('class="chapter-start"') == expect["chapters"],
                  f"{expect['chapters']} 章都在",
                  f"{first.count('class=\"chapter-start\"')} 章")
            check("hidden" in attr_tag(first, "read-tools"),
                  "「AI 重新分章」隐藏")
            check("composer" in first
                  and "hidden" in attr_tag(first, "composer"),
                  "教程没有对话输入框")
            check(f'data-block-id="{expect["prefix"]}' in first,
                  "块 id 带教程视图前缀", expect["prefix"])
            check("chip" in first, "示例卡片（文件 / 命令）已渲染")
            # 文件能取到 ≠ 页面画出来了：图片块要在 DOM 里变成 <figure>。
            figs = first.count('class="fig"')
            check(figs == len(imgs), "教程截图都渲染成了图",
                  f"{figs}/{len(imgs)} 张")
            # 教程里的「思考示例」必须是真实的可展开块，不是图片占位。
            check('class="thinking"' in first, "思考样例已渲染（默认收起）")
            check(expect["thinking"] in first,
                  "思考样例的正文在 DOM 里（点开可读）")

            # ── 第二次：用户先回到书架（清掉 KEY_BOOK）→ 不再被劫持 ──
            print("\n── 3. 看过之后再启动，回到书架 ───────────────────")
            second = dump_dom(edge, base + "/_test_clear.html", profile)
            check("is-shelf" in body_tag(second), "回到书架")
            check(expect["first_q"] not in second, "没有再次自动打开教程")
            check(expect["title"] in second, f"书架上有《{expect['title']}》")
            check('data-group="g-tutorial"' in second,
                  "教程组的合成身份写进 DOM")
            check(second.find(expect["title"]) < second.find(expect["live"])
                  or expect["live"] not in second,
                  f"教程组排在「{expect['live']}」之前")

            # ── 显式打开：右键菜单不出现（菜单是运行时创建的，
            #    DOM 里没有菜单节点即说明没有被点击；这里只验证只读标记）──
            third = dump_dom(edge, base + "/?book=" + book_id, profile)
            check("is-builtin" in body_tag(third), "深链打开也进入教程模式")
            check("data-builtin" in third or "is-builtin" in body_tag(third),
                  "书架/书页带只读标记")

        httpd.shutdown()
        httpd.server_close()
        api._source = old_source
        api.overrides.load, api.arrange.load = old_ov, old_arr
        api.store.load_annotations = old_anns
        api.paths.FIRST_RUN = old_first_run
        api._cache.clear()
        api._library_cache = None

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败")
        return 1
    print("[PASS] 内置教程的界面状态正确")
    return 0


if __name__ == "__main__":
    sys.exit(main())
