"""阶段 4 的结构编辑测试：区间切分、拆书、移书、删除记录。

为什么不用真实书库
------------------
这里断言的是**区间代数的不变量**：

    · 切完之后 留下的 ∪ 移走的 = 原来的内容，且两两不重叠
    · 切点只认块 ID；块 ID 失效时明确报错，不猜
    · 删除只写 hidden_ranges，不碰 parts / 标注

真书库会随聊天不断变长，把测试绑在时钟上没有意义。

零第三方依赖，直接跑：

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_viewedit.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from book import overrides, viewedit  # noqa: E402

A = "aaaa1111-0000-4000-8000-000000000001"
B = "bbbb2222-0000-4000-8000-000000000002"

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def mk(sid: str, n: int, starts: tuple[int, ...], tag: str):
    units = []
    for i in range(n):
        prose = i % 2 == 0
        units.append({
            "block_id": f"{sid[:8]}-m{i}:0",
            "placement": "prose" if prose else "card",
            "role": "human" if prose else "assistant",
            "text": f"{tag}{i}",
        })
    chapters = [{
        "index": j,
        "title": f"{tag} 第 {j + 1} 章",
        "start_index": s,
        "block_id": units[s]["block_id"],
    } for j, s in enumerate(starts)]
    return units, chapters


UNITS_A, CH_A = mk(A, 6, (0, 3), "A")
UNITS_B, CH_B = mk(B, 4, (0, 2), "B")
READ = {A: (UNITS_A, CH_A, []), B: (UNITS_B, CH_B, [])}


def readings(sid: str):
    if sid not in READ:
        raise ValueError(f"no session {sid}")
    return READ[sid]


def full(sid: str) -> dict:
    units, chapters = readings(sid)[:2]
    return {
        "session_id": sid,
        "from_block": units[0]["block_id"],
        "to_block": "",
        "from_index": 0,
        "to_index": len(chapters),
    }


def book(bid: str, title: str, segs: list[dict], **kw) -> dict:
    out = {"id": bid, "title": title, "note": "", "hidden": False,
           "segments": segs}
    out.update(kw)
    return out


def texts(segs: list[dict]) -> list[str]:
    """把若干 segment 还原成单元文本 —— 用来断言"并集不变、不重叠"。"""
    out: list[str] = []
    for seg in segs:
        units, chapters = readings(seg["session_id"])[:2]
        from book import layout  # 局部导入，测试里用它的区间解析
        span = layout.resolve_span(units, chapters, seg)
        if not span:
            raise AssertionError(f"区间解析失败：{seg}")
        a, b = span
        out.extend(u["text"] for u in units[a:b])
    return out


def main() -> int:
    print("── 1. prune：剪掉未归置，保留隐藏与显式空书 ──")
    lay = {"groups": [
        {"id": "g1", "title": "组", "books": [
            book("b1", "有内容", [full(A)]),
            book("b2", "已删除", [full(B)], hidden=True),
            book("b3", "空书", [], empty_ok=True),
            book("b4", "空壳", []),
        ]},
        {"id": "g2", "title": "空组", "books": [], "empty_ok": True},
        {"id": "g-unplaced", "title": "未归置", "unplaced": True,
         "books": [book("u1", "临时", [full(B)], unplaced=True)]},
    ]}
    out = viewedit.prune(lay)
    ids = [b["id"] for g in out["groups"] for b in g["books"]]
    check(ids == ["b1", "b2", "b3"], "未归置被剪掉；隐藏/空书/空壳保留", str(ids))
    check([g["id"] for g in out["groups"]] == ["g1", "g2"],
          "显式空组保留，未归置组不进手动布局")

    print("\n── 2. 移书：跨分组移动不复制、不改内容 ──")
    lay = {"groups": [
        {"id": "g1", "title": "一", "books": [book("b1", "书一", [full(A)]),
                                               book("b2", "书二", [full(B)])]},
        {"id": "g2", "title": "二", "books": []},
    ]}
    viewedit.move_book(lay, "b2", "g2", 0)
    check([b["id"] for b in lay["groups"][0]["books"]] == ["b1"], "源分组少一本")
    check([b["id"] for b in lay["groups"][1]["books"]] == ["b2"], "目标分组多一本")
    check(texts(lay["groups"][1]["books"][0]["segments"])
          == [u["text"] for u in UNITS_B], "内容一个字没动")

    print("\n── 3. cut_chapter：切一个区间，前后两截都留下 ──")
    ab = book("ab", "A+B", [full(A), full(B)])
    kept, moved = viewedit.cut_chapter(ab, readings, A, UNITS_A[3]["block_id"])
    check(texts(moved) == ["A3", "A4", "A5"], "切走的是第 2 章", str(texts(moved)))
    check(texts(kept) == ["A0", "A1", "A2", "B0", "B1", "B2", "B3"],
          "留下的是第 1 章 + 整场 B", str(texts(kept)))
    check(sorted(texts(kept) + texts(moved))
          == sorted([u["text"] for u in UNITS_A + UNITS_B]),
          "并集 = 原内容，不丢不重")

    kept, moved = viewedit.cut_chapter(
        ab, readings, A, UNITS_A[0]["block_id"], UNITS_A[3]["block_id"])
    check(texts(moved) == ["A0", "A1", "A2"], "用 to_block 只切第 1 章")
    check(texts(kept) == ["A3", "A4", "A5", "B0", "B1", "B2", "B3"],
          "后一截原样留下")

    print("\n── 4. cut_chapter：块 ID 失效 → 明确报错，不猜 ──")
    try:
        viewedit.cut_chapter(ab, readings, A, "no-such-block:9")
        check(False, "失效块 ID 应该报错")
    except ValueError as e:
        check("找不到" in str(e), "报错信息说明找不到起点", str(e))
    try:
        viewedit.cut_chapter(ab, readings, B, UNITS_A[3]["block_id"])
        check(False, "跨会话的块 ID 应该报错")
    except ValueError:
        check(True, "块 ID 属于另一场会话时报错")

    print("\n── 5. split_from：从这一章起，后面的全部一起走 ──")
    kept, moved = viewedit.split_from(ab, readings, B, UNITS_B[2]["block_id"])
    check(texts(kept) == ["A0", "A1", "A2", "A3", "A4", "A5", "B0", "B1"],
          "A 全留下，B 只留前半", str(texts(kept)))
    check(texts(moved) == ["B2", "B3"], "B 的后半拆出去")

    kept, moved = viewedit.split_from(ab, readings, A, UNITS_A[3]["block_id"])
    check(texts(moved) == ["A3", "A4", "A5", "B0", "B1", "B2", "B3"],
          "从 A 第 2 章起：后面的 B 也一起走")

    print("\n── 6. split_from：起点在章中间要精确切，不吸附 ──")
    half = book("h", "A 的后半", [{
        "session_id": A,
        "from_block": UNITS_A[1]["block_id"],     # 第 1 章中间
        "to_block": "",
        "from_index": 0,
        "to_index": 2,
    }])
    kept, moved = viewedit.split_from(half, readings, A, UNITS_A[3]["block_id"])
    check(texts(kept) == ["A1", "A2"], "章中间起始的区间，前半只到切点", str(texts(kept)))
    check(texts(moved) == ["A3", "A4", "A5"], "后半从切点开始")

    print("\n── 7. 删除记录：只写 hidden_ranges，不碰 parts ──")
    data = overrides._empty()
    data["parts"][A] = {"title": "用户改的名字", "hidden": True}
    data["chapters"][A] = [{"start_index": 3, "hidden": True}]
    before_parts = repr(data["parts"])
    before_chapters = repr(data["chapters"])
    seg = {"session_id": A, "from_block": UNITS_A[3]["block_id"], "to_block": ""}
    viewedit.add_hidden_range(data, seg)
    viewedit.add_hidden_range(data, seg)
    check(len(data["hidden_ranges"]) == 1, "同一个区间只记一次")
    check(repr(data["parts"]) == before_parts, "parts 字节级不变")
    check(repr(data["chapters"]) == before_chapters, "chapters 字节级不变")

    print("\n── 8. 合并：追加区间，不复制内容 ──")
    src = book("s", "源", [full(B)])
    dst = book("d", "目标", [full(A)])
    viewedit.merge_into(src, dst)
    check([s["session_id"] for s in dst["segments"]] == [A, B],
          "源区间追加在目标末尾")
    check(texts(dst["segments"]) == [u["text"] for u in UNITS_A + UNITS_B],
          "合并后的内容顺序正确")

    print("\n── 9. 新建空书/空组：id 不撞、能保留 ──")
    lay = {"groups": [{"id": "g-manual-1", "title": "组", "books": []}]}
    g = viewedit.add_group(lay, "新组")
    check(g["id"] == "g-manual-2", "分组 id 顺延")
    b1 = viewedit.add_book(lay, g, "空书 1")
    b2 = viewedit.add_book(lay, g, "空书 2")
    check(b1["id"] == "b-manual-1" and b2["id"] == "b-manual-2",
          "空书 id 顺延", f"{b1['id']}, {b2['id']}")
    pruned = viewedit.prune(lay)
    # 第一个组是空的且没有 empty_ok —— prune 会把它剪掉，所以按 id 找新组，
    # 不能用固定下标（这正是本项目反复踩过的"测试自己写错了"）。
    new_group = next(x for x in pruned["groups"] if x["id"] == g["id"])
    check(new_group["books"][0]["id"] == "b-manual-1",
          "空书能被存进手动布局")

    print("\n── 10. 从「未归置」移出：标记要摘掉，落盘后仍在 ──")
    # 未归置的书是动态生成的，带 unplaced=True。移到正常分组后如果
    # 还留着这个标记，prune() 会把它当临时视图剪掉 —— 书"移成功"了，
    # 存盘却没有，刷新后又回到未归置（界面表现为点了没反应）。
    lay = {"groups": [
        {"id": "g1", "title": "组", "books": []},
        {"id": "g-unplaced", "title": "未归置", "unplaced": True,
         "books": [book("u1", "没归置的章", [full(A)], unplaced=True)]},
    ]}
    viewedit.move_book(lay, "u1", "g1")
    check("unplaced" not in lay["groups"][0]["books"][0],
          "搬出未归置后 unplaced 标记已清除")
    pruned = viewedit.prune(lay)
    check(any(b["id"] == "u1" for g in pruned["groups"] for b in g["books"]),
          "移出的书能存进手动布局", str([b["id"] for g in pruned["groups"]
                                          for b in g["books"]]))
    check(all(g["id"] != "g-unplaced" for g in pruned["groups"]),
          "未归置组本身仍不进手动布局")

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项未通过：")
        for f in failures:
            print(f"    - {f}")
        return 1
    print("[ OK ] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
