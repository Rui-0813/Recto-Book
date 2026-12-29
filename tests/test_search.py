"""搜索：片段边界 + 逐条事件（NDJSON 的源头）—— 临时书库，不联网。

覆盖：
    - 命中落在公式内部时，片段不能切出半截 LaTeX
    - 对照用的 _para_excerpt 同样避开公式/行内代码
    - search_events 先逐条产出 hit，最后一条是 done，统计口径和 search() 一致

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_search.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

import run  # noqa: E402
from book import api  # noqa: E402
from book.sources.live import LiveSource  # noqa: E402
from book.sources.registry import SourceRegistry  # noqa: E402


class QuietHandler(run.Handler):
    def log_message(self, *args):
        pass

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


FORMULA = (
    "图像：区间 [1,2] 上是递增抛物线 $y=\\frac{3}{7}x^2$，"
    "另有\n\n"
    "\\[ f(x)=\\begin{cases} \\frac{3}{7}x^2 & 1\\le x\\le 2 \\\\ "
    "0 & 其他 \\end{cases} \\]\n\n"
    "这两段都在说明同一个函数。"
)


def main() -> int:
    old_source = api._source
    try:
        with tempfile.TemporaryDirectory(prefix="search-test-") as tmp:
            live = LiveSource(Path(tmp) / "live")
            api._source = SourceRegistry([live])
            api._cache.clear()
            api._library_cache = None

            sid = live.create_session()
            live.append_message(sid, "human", "帮我看看这个分布")
            live.append_message(sid, "assistant", FORMULA)

            print("── 1. 片段边界不让公式断在中间 ─────────────────────")
            text = FORMULA
            at = text.find("frac")
            a, b, lo, hi = api._safe_window(text, at, len("frac"))
            snippet = text[lo:hi]
            check(snippet.startswith("$") and snippet.endswith("$"),
                  "命中在 $…$ 内：整条公式作为 match", snippet[:40])
            check(text[a:b].startswith("图像"), "窗口仍从段落里开始",
                  text[a:b][:20])

            at2 = text.find("begin")
            a2, b2, lo2, hi2 = api._safe_window(text, at2, len("begin"))
            check(text[lo2:hi2].startswith("\\["),
                  "命中在 \\[…\\] 内：整条公式作为 match",
                  text[lo2:hi2][:30])
            check("d{cases}" not in text[a2:b2][:2],
                  "窗口不从公式中间开始", text[a2:b2][:20])

            print("\n── 2. 对照段落避开公式切点 ─────────────────────────")
            excerpt = api._para_excerpt(text, at2, len("begin"))
            check(excerpt.startswith("\\["),
                  "excerpt 从公式开头起", excerpt[:20])
            check(excerpt.rstrip().endswith("\\]"),
                  "excerpt 在公式结尾收", excerpt[-20:])

            print("\n── 3. search_events 逐条产出 ───────────────────────")
            events = list(api.search_events("frac"))
            check(events and events[-1][0] == "done",
                  "最后一条是 done", str(events[-1][0] if events else None))
            hits = [e for e in events if e[0] == "hit"]
            check(bool(hits), "至少产出一条 hit", str(len(hits)))
            check(all(e[1].get("book_title") for e in hits),
                  "hit 事件带书信息")
            done_groups, total = events[-1][1], events[-1][2]
            check(total == len(hits),
                  "total 与 hit 事件数一致（每书一条）",
                  f"{total} / {len(hits)}")
            check(bool(done_groups), "done 带分组")

            # 同一次搜索：一次性接口和流式接口口径一致
            full = api.search("frac")
            check(full["total"] == total, "search() 的 total 一致",
                  f"{full['total']} / {total}")
            check(sum(len(g["hits"]) for g in full["groups"]) == total,
                  "分组命中数之和 = total")

            print("\n── 4. 命中在正文时不受影响 ─────────────────────────")
            events2 = list(api.search_events("同一个函数"))
            hits2 = [e for e in events2 if e[0] == "hit"]
            check(bool(hits2), "普通文字能搜到")
            if hits2:
                hit = hits2[0][2]
                check(hit["match"] == "同一个函数",
                      "普通命中不被扩成公式", hit["match"])

            print("\n── 4b. 搜索范围（书 + 章）───────────────────────────")
            # 再聊一轮，让这场会话至少有两章（live 会话：一轮一章）。
            live.append_message(sid, "human", "第二个问题")
            live.append_message(sid, "assistant",
                                "第二个回答里有独一无二的词 zzunique")
            api._search_scope_cache = None
            tree = api.search_scope_payload()
            all_books = [b for g in tree["groups"] for b in g["books"]]
            live_book = next((b for b in all_books
                              if len(b["chapters"]) >= 2), None)
            check(live_book is not None, "范围树有书且至少有 2 章",
                  str([(b["title"], len(b["chapters"])) for b in all_books]))
            bid = live_book["id"] if live_book else ""
            chaps = [c["index"] for c in (live_book or {}).get("chapters", [])]

            zz = [e for e in api.search_events("zzunique") if e[0] == "hit"]
            check(len(zz) >= 1, "全范围能搜到 zzunique", str(len(zz)))
            zz_ch = zz[0][2]["chapter"] if zz else -1
            other_ch = next((c for c in chaps if c != zz_ch), -1)

            in_ch = list(api.search_events(
                "zzunique", scope={bid: {zz_ch}}))
            check(sum(1 for e in in_ch if e[0] == "hit") == len(zz),
                  "只勾命中那一章 → 照样搜到")
            out_ch = list(api.search_events(
                "zzunique", scope={bid: {other_ch}}))
            check(not any(e[0] == "hit" for e in out_ch)
                  and out_ch[-1][2] == 0,
                  "只勾别的章 → 搜不到 zzunique")
            none = list(api.search_events("zzunique", scope={}))
            check(not any(e[0] == "hit" for e in none)
                  and none[-1][2] == 0,
                  "scope 为空集 → 没有结果")
            unknown = list(api.search_events(
                "zzunique", scope={"b-nope": {0}}))
            check(not any(e[0] == "hit" for e in unknown),
                  "范围指向不存在的书 → 没有结果")

            frac_all = api.search("frac")
            frac_ch0 = api.search("frac", scope={bid: {chaps[0]}})
            check(0 < frac_ch0["total"] <= frac_all["total"],
                  "按章筛选的结果不超过全书架", f"{frac_ch0['total']} / {frac_all['total']}")
            check(all(g["book_id"] == bid for g in frac_ch0["groups"]),
                  "筛选后只剩勾选的书")

            parsed = api.parse_search_scope(f"{bid}:0-1,3;b-other:2")
            check(parsed == {bid: {0, 1, 3}, "b-other": {2}},
                  "parse_search_scope 解析区间", str(parsed))
            check(api.parse_search_scope("") is None, "空 scope = 不限")
            check(api.parse_search_scope("none") == {}, "none = 空集")

            print("\n── 5. /api/search/stream 真 HTTP ───────────────────")
            httpd = ThreadingHTTPServer(
                ("127.0.0.1", 0),
                partial(QuietHandler, directory=str(run.WEB)))
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            host, port = httpd.server_address[:2]
            try:
                url = (f"http://{host}:{port}/api/search/stream?q="
                       + urllib.parse.quote("frac"))
                with urllib.request.urlopen(url, timeout=10) as res:
                    check(res.status == 200, "流式搜索返回 200", str(res.status))
                    ctype = res.headers.get("Content-Type", "")
                    check("ndjson" in ctype, "Content-Type 是 NDJSON", ctype)
                    lines = [json.loads(x.decode("utf-8"))
                             for x in res if x.strip()]
                types = [e.get("type") for e in lines]
                check(types and types[-1] == "done",
                      "逐行到达，最后一条是 done", str(types))
                check(types.count("hit") >= 1, "中间有 hit 事件")
                done = lines[-1]
                check(done.get("total") == types.count("hit"),
                      "done.total 与 hit 数一致",
                      f"{done.get('total')} / {types.count('hit')}")
                check(bool(done.get("groups")), "done 带最终分组顺序")

                # 范围筛选走 HTTP：/api/search/scope + 带 scope 的搜索
                base = f"http://{host}:{port}"
                with urllib.request.urlopen(base + "/api/search/scope",
                                            timeout=10) as res:
                    stree = json.loads(res.read().decode("utf-8"))
                check(any(g.get("books") for g in stree.get("groups", [])),
                      "/api/search/scope 返回分组/书/章")
                sc = urllib.parse.quote(f"{bid}:{zz_ch}")
                url2 = (base + "/api/search/stream?q="
                        + urllib.parse.quote("zzunique") + "&scope=" + sc)
                with urllib.request.urlopen(url2, timeout=10) as res:
                    lines2 = [json.loads(x.decode("utf-8"))
                              for x in res if x.strip()]
                check(any(e.get("type") == "hit" for e in lines2),
                      "带 scope 的流式搜索按范围过滤")
                url3 = (base + "/api/search?q="
                        + urllib.parse.quote("zzunique") + "&scope=none")
                with urllib.request.urlopen(url3, timeout=10) as res:
                    none_json = json.loads(res.read().decode("utf-8"))
                check(none_json.get("total") == 0, "scope=none 一次性接口 → 0")

                # 书架结构搜索接口：分组 / 书名 / 章节名
                any_book = next((b for g in stree.get("groups", [])
                                 for b in g.get("books", [])), None)
                btitle = (any_book or {}).get("title") or ""
                with urllib.request.urlopen(
                        base + "/api/shelf/search?q="
                        + urllib.parse.quote(btitle), timeout=10) as res:
                    sres = json.loads(res.read().decode("utf-8"))
                check(any(x.get("id") == any_book.get("id")
                          for x in sres.get("books", [])),
                      "/api/shelf/search 能搜到书名", str(sres)[:120])
            finally:
                httpd.shutdown()
                httpd.server_close()

            print("\n── 6. 搜索拆词兜底（始终跟在精确命中后）───────────")
            sid2 = live.create_session()
            live.append_message(sid2, "human", "问内燃机")
            live.append_message(
                sid2, "assistant",
                "内燃机的工作原理包含进气、压缩、做功、排气四个冲程，并配有图片说明。")
            sid3 = live.create_session()
            live.append_message(sid3, "human", "另一个问题")
            live.append_message(sid3, "assistant", "内燃机 原理（带空格的原句）")
            api._cache.clear()
            api._library_cache = None
            api._search_scope_cache = None
            api._shelf_title_tree_cache = None

            exact = api.search("内燃机的工作原理")
            check(exact["total"] > 0, "整句能搜到时精确命中", str(exact["total"]))
            events = list(api.search_events("内燃机 原理"))
            hits = [e for e in events if e[0] == "hit"]
            flags = [bool(e[2].get("fallback")) for e in hits]
            check(any(not f for f in flags) and any(flags),
                  "精确命中 + 拆词命中同时返回", str(flags))
            check(flags == sorted(flags),
                  "拆词命中排在精确命中之后", str(flags))
            fb = [e[2] for e in hits if e[2].get("fallback")]
            check(bool(fb) and bool(fb[0].get("terms_matched")),
                  "拆词命中带 matched terms 信息",
                  str(fb[0].get("terms_matched") if fb else None))
            check(events[-1][2] == len(hits),
                  "done.total 包含精确和拆词命中", f"{events[-1][2]} / {len(hits)}")
            check(api.search("zzz-not-exist").get("total") == 0,
                  "完全无关的词仍然 0 命中")
            check(api._split_search_terms("内燃机 原理")
                  == ["内燃", "燃机", "原理"],
                  "拆词：中文 2-gram + 空格切词", str(api._split_search_terms("内燃机 原理")))

            print("\n── 7. 书架搜索：分组 / 书名 / 章节名 ───────────────")
            tree = api.search_scope_payload()
            some_group = next((g for g in tree["groups"] if g.get("books")), {})
            some_book = (some_group.get("books") or [{}])[0]
            some_chapter = (some_book.get("chapters") or [{}])[0]
            res_g = api.shelf_search(some_group.get("title") or "")
            check(any(x.get("id") == some_group.get("id")
                      for x in res_g["groups"])
                  or any(x.get("title") == some_group.get("title")
                         for x in res_g["groups"]),
                  "能搜到分组名", str(res_g["groups"])[:120])
            res_b = api.shelf_search(some_book.get("title") or "")
            check(any(x.get("id") == some_book.get("id")
                      for x in res_b["books"]),
                  "能搜到书名", str(res_b["books"])[:120])
            ctitle = some_chapter.get("title") or ""
            res_c = api.shelf_search(ctitle)
            check(any(x.get("book_id") == some_book.get("id")
                      and x.get("index") == some_chapter.get("index")
                      for x in res_c["chapters"]),
                  "能搜到章节名", f"{ctitle!r} -> {len(res_c['chapters'])}")
            empty = api.shelf_search("完全不存在的东西zzz")
            check(empty["total"] == 0 and not empty["groups"]
                  and not empty["books"] and not empty["chapters"],
                  "书架搜索无结果返回空")
            # 拆词兜底：把书名拆成两段、中间加空格
            bt = some_book.get("title") or ""
            if len(bt) >= 4:
                qsplit = bt[:2] + " " + bt[-2:]
                res_split = api.shelf_search(qsplit)
                check(any(x.get("id") == some_book.get("id")
                          for x in res_split["books"]),
                      "书架搜索同样支持拆词兜底", f"{qsplit!r}")
    finally:
        api._source = old_source
        api._cache.clear()
        api._library_cache = None
        api._search_scope_cache = None
        api._shelf_title_tree_cache = None

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败：")
        for f in failures:
            print("  -", f)
        return 1
    print("[PASS] 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
