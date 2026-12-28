"""内置教程测试 —— 只读、置顶、可标注、不可编辑。

为什么不碰真实书库
------------------
这里把 ``api._source`` 换成一个**只含教程**的注册表，再清掉书架缓存。
于是整条链路（SourceSession → segment → 临时分章 → layout → payload）
用的都是真实代码，但输入只有打包的那份 JSON —— 不会扫用户的
Claude Code 记录，也不会写 overrides / annotations。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_builtin_source.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import api  # noqa: E402
from book.sources.builtin import (  # noqa: E402
    TUTORIAL_SID, TUTORIAL_SID_EN, TUTORIAL_TITLE, BuiltinSource,
)
from book.sources.registry import SourceRegistry  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def load_api() -> None:
    """让 api 只看得到内置教程，并清掉所有进程级缓存。"""
    api._source = SourceRegistry([BuiltinSource()])
    api._cache.clear()
    api._library_cache = None


def minimal_tutorial() -> dict:
    return {
        "title": "测试教程",
        "chapters": [{
            "id": "01",
            "question": "第一问？",
            "blocks": [
                {"type": "prose", "text": "第一段回答。"},
                {"type": "thinking", "text": "想一下再回答。"},
                {"type": "image", "src": "/tutorial/x.png", "caption": "图"},
                {"type": "tool", "tool": "Bash", "input": {"command": "ls"},
                 "result": "ok", "result_data": {"stdout": "ok"}},
            ],
        }],
    }


def main() -> int:
    print("── 1. 资源解析与块 ID ─────────────────────────────")
    src = BuiltinSource()
    check(bool(re.fullmatch(r"[0-9a-f]{32}", TUTORIAL_SID)),
          "教程 sid 是 32 位小写十六进制", TUTORIAL_SID)
    sessions = src.list_sessions()
    check(sessions == [(TUTORIAL_SID, TUTORIAL_TITLE),
                       (TUTORIAL_SID_EN, "Getting Started")],
          "中英两本教程都在清单里（中文在前）", repr(sessions))
    check(bool(re.fullmatch(r"[0-9a-f]{32}", TUTORIAL_SID_EN)),
          "英文教程 sid 也是 32 位小写十六进制", TUTORIAL_SID_EN)

    session = src.read_session(TUTORIAL_SID)
    check(session.human_turns >= 1, "至少有一句人话",
          f"{session.human_turns} 句")
    check(all(u.role == "human" for u in session.blocks
              if u.block_id.endswith("-q:0")),
          "每个问题块都是 human")
    bad = [b.block_id for b in session.blocks
           if re.match(r"^[0-9a-f]{8}:", b.block_id)]
    check(not bad, "块 ID 不以 8 位十六进制开头（不会被误当前缀剥掉）",
          repr(bad[:3]))

    stamp = src.mtime_of(TUTORIAL_SID)
    check(isinstance(stamp, tuple) and len(stamp) == 2 and stamp != (0, 0),
          "教程戳是稳定的非零二元组", repr(stamp))
    check(src.mtime_of("0" * 32) == (0, 0), "别的 sid 返回 (0, 0)")

    print("\n── 2. 损坏资源不拖垮书架 ──────────────────────────")
    with tempfile.TemporaryDirectory(prefix="builtin-test-") as tmp:
        p = Path(tmp) / "tutorial.json"
        p.write_text("{ 这不是 JSON", encoding="utf-8")
        broken = BuiltinSource(p)
        check(broken.list_sessions() == [], "坏 JSON → 空清单，不抛异常")
        try:
            broken.read_session(TUTORIAL_SID)
            check(False, "坏资源 read_session 应报找不到")
        except FileNotFoundError:
            check(True, "坏资源 read_session 报 FileNotFoundError")

        p.write_text(json.dumps(minimal_tutorial(), ensure_ascii=False),
                     encoding="utf-8")
        small = BuiltinSource(p)
        s2 = small.read_session(TUTORIAL_SID)
        check(len(s2.blocks) == 5, "prose / thinking / image / tool 四种块都解析",
              f"{[b.kind for b in s2.blocks]}")
        img = next(b for b in s2.blocks if b.kind == "image")
        th = next(b for b in s2.blocks if b.kind == "thinking")
        tool = next(b for b in s2.blocks if b.kind == "tool_use")
        check(th.text == "想一下再回答。", "思考块的正文保留", repr(th.text))
        check(img.image_url == "/tutorial/x.png", "预置图片 URL 原样保留")
        check(tool.tool_name == "Bash" and tool.tool_result_data == {"stdout": "ok"},
              "工具块的入参/结构化结果都保留")

    print("\n── 3. 书架：置顶、不进未归置 ──────────────────────")
    load_api()
    lib = api.library_payload()
    groups = lib.get("groups") or []
    check(bool(groups) and groups[0].get("id") == "g-tutorial",
          "教程组排在第一个", repr([g.get("id") for g in groups]))
    check(groups[0].get("synthetic") and groups[0].get("builtin"),
          "教程组是合成 + 内置")
    tut = lib.get("tutorial") or {}
    check(tut.get("session_id") == TUTORIAL_SID, "payload.tutorial 带会话 id")
    check(bool(tut.get("book_id")), "payload.tutorial 带书 id", tut.get("book_id"))
    check(all(TUTORIAL_SID not in (g.get("sessions") or [])
              for g in groups if g.get("unplaced")),
          "教程不在「未归置」里")
    check(lib.get("first_run") is False or lib.get("first_run") is True,
          "payload 带 first_run 布尔值")

    print("\n── 4. 打开教程 ────────────────────────────────────")
    p = api.book_payload(tut["book_id"])
    check(p.get("builtin") is True, "book_payload.builtin = true")
    check(p.get("live") is False, "教程不是 live 书")
    check(len(p["chapters"]) == src.read_session(TUTORIAL_SID).human_turns,
          "一章一问", f"{len(p['chapters'])} 章")
    starts = {c["start_index"] for c in p["chapters"]}
    check(all(p["units"][i]["role"] == "human" for i in starts),
          "每一章都从 human 块开始")
    est = p.get("rechapter_estimate") or {}
    check(est.get("eligible_sessions") == 0
          and all(not i.get("eligible") for i in est.get("items") or []),
          "教程不参与 AI 重新分章计价")
    check(p.get("book", {}).get("title") == TUTORIAL_TITLE,
          "书名是《新手教程》", p.get("book", {}).get("title"))

    print("\n── 5. 只读守卫 ────────────────────────────────────")
    bid = tut["book_id"]
    bodies = [
        {"action": "rename_part", "session_id": TUTORIAL_SID, "title": "x"},
        {"action": "delete_part", "session_id": TUTORIAL_SID},
        {"action": "rename_book", "sessions": [TUTORIAL_SID], "title": "x",
         "key": "k"},
        {"action": "rename_chapter", "session_id": TUTORIAL_SID,
         "start_index": 0, "title": "x"},
        {"action": "rename_view_book", "book_id": bid, "title": "x"},
        {"action": "move_view_book", "book_id": bid, "group_id": "g-1"},
        {"action": "move_chapter", "book_id": "b-other",
         "session_id": TUTORIAL_SID, "target_book_id": bid},
    ]
    for body in bodies:
        out = api.edit(body)
        check(bool(out.get("error")), f"{body['action']} 被拒绝",
              out.get("error", ""))

    try:
        api.ai_rechapter(book_id=bid)
        check(False, "AI 重新分章应拒绝教程")
    except ValueError as e:
        check(True, "AI 重新分章拒绝教程", str(e))

    check(api._annotation_book_ok(TUTORIAL_SID),
          "教程可以挂标注（只读不等于不能划线）")

    print("\n── 6. 四条示例标注 ────────────────────────────────")
    demo = BuiltinSource().demo_annotations()
    check(len(demo) == 4, "四档各一条", str(len(demo)))
    check([d["color"] for d in demo]
          == ["important", "todo", "question", "material"],
          "颜色顺序与教程正文一致", str([d["color"] for d in demo]))
    check(all(d["ann_id"].startswith("tut-demo-") for d in demo),
          "id 都带只读前缀")
    check(all(d["book"] == TUTORIAL_SID for d in demo), "归属是教程会话")
    check(all(d["demo"] is True and d["length"] == len(d["quote"]["exact"])
              for d in demo), "长度与引文一致，并带 demo 标记")
    check(all(d["anchor"].startswith("tut-04-a:0.") for d in demo),
          "锚点落在第四章的回答段", str([d["anchor"] for d in demo]))

    print("\n── 7. 英文版：独立身份与语言选择 ─────────────────")
    en_src = BuiltinSource()
    en = en_src.read_session(TUTORIAL_SID_EN)
    check(en.title == "Getting Started", "英文书名", en.title)
    check(en.cwd == "Built-in tutorial", "英文来源落款", en.cwd)
    check(en.human_turns == 14, "英文教程 14 章", str(en.human_turns))
    check(all(b.block_id.startswith("tut-en-") for b in en.blocks),
          "英文块 ID 用 tut-en- 前缀，不和中文撞车")
    check(not any(b.block_id.startswith("tut-en-") and
                  re.match(r"^[0-9a-f]{8}:", b.block_id) for b in en.blocks),
          "英文块 ID 不会被误当成视图前缀")

    en_demo = en_src.demo_annotations("en")
    check(len(en_demo) == 4, "英文四档示例标注", str(len(en_demo)))
    check(all(d["ann_id"].startswith("tut-demo-en-") for d in en_demo),
          "英文示例 id 带语言段")
    check(all(d["book"] == TUTORIAL_SID_EN for d in en_demo),
          "英文示例归属英文教程")
    check(all(d["anchor"].startswith("tut-en-04-a:0.") for d in en_demo),
          "英文示例锚点落在第四章", str([d["anchor"] for d in en_demo]))

    lib_en = api.library_payload("en")
    group = (lib_en.get("groups") or [{}])[0]
    check(group.get("title") == "Getting Started", "英文书架组名",
          str(group.get("title")))
    check(group.get("summary") == "Read this one first", "英文组摘要",
          str(group.get("summary")))
    check(len(group.get("books") or []) == 1, "英文书架只显示一本教程")
    check(lib_en["tutorial"]["session_id"] == TUTORIAL_SID_EN,
          "payload.tutorial 指向英文会话",
          lib_en["tutorial"]["session_id"])

    lib_zh = api.library_payload("zh")
    check((lib_zh.get("groups") or [{}])[0].get("title") == "开始使用",
          "切回中文仍是中文组名")
    check(lib_zh["tutorial"]["session_id"] == TUTORIAL_SID,
          "中文 payload.tutorial 指向中文会话")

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
