"""布局测试 —— 区间解析、v1 迁移、未归置、拼接阅读。

为什么用合成数据而不是真书库
----------------------------
这些测试要断言的是**不变量**，不是某一天书架长什么样：

    · 每个有内容的章，恰好被一个 segment 覆盖，或落在未归置
    · 拼接后块 ID 唯一、索引单调、内容不重复
    · 区间是开区间，不向外吸附

真书库会随着用户聊天不断变长（连写这段测试的会话自己也会被读进来），
拿它做断言等于把测试绑在时钟上。所以这里用两支 6~10 个单元的假会话。

零第三方依赖，直接跑：

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_layout.py
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from book import layout, overrides  # noqa: E402

A = "aaaa1111-0000-4000-8000-000000000001"
B = "bbbb2222-0000-4000-8000-000000000002"

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def mk(sid: str, n: int, starts: tuple[int, ...], tag: str):
    """造一场会话的 (units, chapters)。块 ID 用 ``<sid前8位>-m<i>:0``。"""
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

SESSIONS = {
    A: SimpleNamespace(session_id=A, title="会话 A", cwd="/a",
                       started_at="2026-01-01T00:00:00",
                       ended_at="2026-01-01T01:00:00",
                       char_count=60, human_turns=3),
    B: SimpleNamespace(session_id=B, title="会话 B", cwd="/b",
                       started_at="2026-02-01T00:00:00",
                       ended_at="2026-02-01T01:00:00",
                       char_count=40, human_turns=2),
}


def readings(sid: str):
    if sid not in READ:
        raise ValueError(f"no session {sid}")
    return READ[sid]


def seg(sid: str, fb: str = "", tb: str = "", fi=None, ti=None) -> dict:
    return {"session_id": sid, "from_block": fb, "to_block": tb,
            "from_index": fi, "to_index": ti}


def full(sid: str) -> dict:
    units, chapters = READ[sid][0], READ[sid][1]
    return seg(sid, units[0]["block_id"], "", 0, len(chapters))


def book(bid: str, title: str, segs: list[dict]) -> dict:
    return {"id": bid, "title": title, "note": "", "segments": segs,
            "hidden": False}


def main() -> int:
    print("── 1. 区间解析：块 ID 优先、开区间、不吸附 ──────────")
    span = layout.resolve_span(UNITS_A, CH_A,
                               seg(A, UNITS_A[1]["block_id"], UNITS_A[4]["block_id"]))
    check(span == (1, 4), "按块 ID 求区间", str(span))

    span = layout.resolve_span(UNITS_A, CH_A, seg(A, UNITS_A[2]["block_id"], ""))
    check(span == (2, 6), "to_block 为空 = 到会话末尾", str(span))

    # 起点落在第 2 章内部（start_index=3）→ 从 3 开始，不能往回吸到章首。
    span = layout.resolve_span(UNITS_A, CH_A,
                               seg(A, "", UNITS_A[5]["block_id"], fi=1))
    check(span == (3, 5), "块 ID 找不到时用章索引兜底", str(span))

    span = layout.resolve_span(UNITS_A, CH_A, seg(A, "", "", 1, 2))
    check(span == (3, 6), "索引兜底不向外吸附", str(span))

    check(layout.resolve_span(UNITS_A, CH_A, seg(A, "没这个块", "", None, None)) is None,
          "解析不出来返回 None（调用方跳过并记 warning）")

    print("\n── 2. v1 → v2 迁移：v1 书 = 分组，part = 书 ─────")
    v1 = {"books": [{"title": "旧分组", "summary": "说明",
                     "parts": [{"session_id": A}, {"session_id": B}]}]}
    ov = overrides._empty()
    out = layout.migrate_v1(v1, SESSIONS, readings, ov)

    check(len(out["groups"]) == 1, "v1 的一本书变成一个分组")
    g = out["groups"][0]
    check(len(g["books"]) == 2, "每个 part 变成一本书", str(len(g["books"])))
    check(g["books"][0]["id"].startswith("b-")
          and g["books"][0]["segments"][0]["session_id"] == A,
          "书有稳定 b- id 和区间")
    check(out["groups"][0]["id"].startswith("g-"), "分组有稳定 g- id")

    out2 = layout.migrate_v1(v1, SESSIONS, readings, overrides._empty())
    check([b["id"] for b in g["books"]] == [b["id"] for b in out2["groups"][0]["books"]],
          "同一份输入生成同一批 id（可重建）")

    print("\n── 3. 复合书按 v1 分组的 canonical 匹配 ────────────")
    ov = overrides._empty()
    ov["composites"] = {"composite-x": {
        "title": "合并书", "sessions": [A, B],
        "book_key": overrides.canonical([A, B]),
    }}
    out = layout.migrate_v1(v1, SESSIONS, readings, ov)
    comps = [b for b in out["groups"][0]["books"] if b.get("composite_id")]
    check(len(comps) == 1, "复合书被插入原分组")
    check(len(comps[0]["segments"]) == 2, "复合书每个来源会话一个区间")
    check(comps[0].get("explicit"), "显式拼出的书不会被 parts.hidden 吞掉")

    print("\n── 4. 未归置按「章」算，不按整场会话 ─────────────")
    # 只收 A 的第 1 章；A 的第 2 章必须出现在未归置里。
    shelf = {"groups": [{"id": "g1", "title": "组", "books": [
        book("b1", "只收一半", [seg(A, CH_A[0]["block_id"],
                                  CH_A[1]["block_id"], 0, 1)]),
        book("b2", "全收 B", [full(B)]),
    ]}]}
    lay = layout.effective_layout(list(SESSIONS.values()), readings,
                                  ov=overrides._empty(), shelf=shelf)
    unplaced = [g for g in lay["groups"] if g.get("id") == layout.UNPLACED_GROUP_ID]
    check(len(unplaced) == 1, "生成了未归置组")
    ub = unplaced[0]["books"]
    check(len(ub) == 1 and ub[0]["segments"][0]["session_id"] == A,
          "半场会话的第二部分仍可见", str([b["title"] for b in ub]))
    check(ub[0]["segments"][0]["from_block"] == CH_A[1]["block_id"],
          "未归置从第 2 章章首开始")
    check(not any(b["segments"][0]["session_id"] == B for b in ub),
          "已收全的会话不重复出现在未归置")

    print("\n── 4b. 未归置按内容时间倒序（最新在最上面）───────")
    # 来源扫描顺序没有时间语义：A 比 B 旧，却排在前面。未归置必须自己排。
    def timed(sid: str):
        units, chapters, hidden = readings(sid)
        base = "2026-01" if sid == A else "2026-02"
        units = [dict(u, ts=f"{base}-{i + 1:02d}T00:00:00")
                 for i, u in enumerate(units)]
        return units, chapters, hidden

    shelf = {"groups": [{"id": "g1", "title": "组", "books": [
        book("b1", "A 第 1 章", [seg(A, UNITS_A[0]["block_id"],
                                     CH_A[1]["block_id"], 0, 1)]),
        book("b2", "B 第 1 章", [seg(B, UNITS_B[0]["block_id"],
                                     CH_B[1]["block_id"], 0, 1)]),
    ]}]}
    lay = layout.effective_layout(list(SESSIONS.values()), timed,
                                  ov=overrides._empty(), shelf=shelf)
    ub = [g for g in lay["groups"]
          if g.get("id") == layout.UNPLACED_GROUP_ID][0]["books"]
    check([b["segments"][0]["session_id"] for b in ub] == [B, A],
          "新会话（B）排在旧会话（A）上面", str([b["title"] for b in ub]))
    stamps = [b["started_at"] for b in ub]
    check(stamps == sorted(stamps, reverse=True), "按时间倒序", str(stamps))

    print("\n── 5. 跨会话拼接：连续、唯一、单调 ───────────────")
    x = book("bx", "A+B", [full(A), full(B)])
    asm = layout.assemble(x, readings, SESSIONS)
    texts = [u["text"] for u in asm["units"]]
    ids = [u["block_id"] for u in asm["units"]]
    starts = [c["start_index"] for c in asm["chapters"]]
    idx = [c["index"] for c in asm["chapters"]]

    check(texts == [f"A{i}" for i in range(6)] + [f"B{i}" for i in range(4)],
          "units 按区间顺序连续", str(texts[:3]) + "…")
    check(len(ids) == len(set(ids)), "块 ID 唯一（跨会话也唯一）")
    check(all(u["block_id"].startswith((A[:8] + ":", B[:8] + ":"))
              for u in asm["units"]),
          "块 ID 统一带会话前缀")
    check(starts == [0, 3, 6, 8], "章起点按拼接后的坐标系", str(starts))
    check(idx == list(range(len(idx))), "章 index 单调 0..n")
    check([c["source_session"] for c in asm["chapters"]] == [A, A, B, B],
          "每章带来源会话")
    check(asm["sources"] == [A, B], "来源列表完整")
    check(asm["total_chars"] == 10, "正文字数只算 prose", str(asm["total_chars"]))

    print("\n── 6. 相邻区间不重复、不丢 ──────────────────────")
    y = book("by", "切成两段", [
        seg(A, UNITS_A[0]["block_id"], UNITS_A[2]["block_id"]),
        seg(A, UNITS_A[2]["block_id"], ""),
    ])
    asm = layout.assemble(y, readings, SESSIONS)
    got = [u["text"] for u in asm["units"]]
    check(got == [f"A{i}" for i in range(6)], "内容只出现一次", str(got))
    check(len(got) == len(set(got)), "相邻区间没有重复单元")
    check(asm["chapters"][1].get("continued"), "起点落在章中间 → 合成「（续）」章首")
    check(asm["chapters"][1]["start_index"] == 2,
          "续章首插在这个单元之前", str(asm["chapters"][1]["start_index"]))

    # 跨会话 + 起点在章中间：续章首、B 的章首都要落在正确的书内坐标上。
    # 从 A4 开始：A 第 2 章（start_index=3）被拦腰截断，必须补续章首。
    z = book("bz2", "A 的后半 + B", [
        seg(A, UNITS_A[4]["block_id"], ""), full(B),
    ])
    asm = layout.assemble(z, readings, SESSIONS)
    check([u["text"] for u in asm["units"]]
          == ["A4", "A5", "B0", "B1", "B2", "B3"],
          "跨会话 + 中段起点内容不丢不重")
    check([c["start_index"] for c in asm["chapters"]] == [0, 2, 4],
          "章起点以拼接书为坐标系", str([c["start_index"] for c in asm["chapters"]]))
    check(asm["chapters"][0].get("continued")
          and asm["chapters"][0]["source_block_id"] == CH_A[1]["block_id"],
          "续章首指向原第 2 章")

    print("\n── 7. parts.title 只作用于整场会话的书 ───────────")
    ov = overrides._empty()
    ov["parts"] = {A: {"title": "改名后的 A"}}
    whole = book("bw", "原标题", [full(A)])
    half = book("bh", "半本", [seg(A, CH_A[0]["block_id"], CH_A[1]["block_id"])])
    check(layout.covers_whole_session(whole, readings) == A, "整场书识别为整场")
    check(layout.covers_whole_session(half, readings) is None, "半本书不识别为整场")
    shelf = {"groups": [{"id": "g1", "title": "组", "books": [whole, half]}]}
    lay = layout.effective_layout([SESSIONS[A]], readings, ov=ov, shelf=shelf)
    by_id = {b["id"]: b["title"] for b in lay["groups"][0]["books"]}
    check(by_id["bw"] == "改名后的 A", "整场书采用 parts.title")
    check(by_id["bh"] == "半本", "半本书保留自己的标题，不被整场名覆盖")

    print("\n── 8. hidden_ranges：删掉的内容不进书、不进未归置 ──")
    ov = overrides._empty()
    ov["hidden_ranges"] = [{"session_id": A,
                            "from_block": UNITS_A[3]["block_id"],
                            "to_block": ""}]
    full_book = book("bz", "A", [full(A)])
    asm = layout.assemble(full_book, readings, SESSIONS, ov=ov)
    check([u["text"] for u in asm["units"]] == ["A0", "A1", "A2"],
          "被隐藏的章从书里剔除", str([u["text"] for u in asm["units"]]))
    check(len(asm["chapters"]) == 1, "只剩第 1 章", str(len(asm["chapters"])))

    shelf = {"groups": [{"id": "g1", "title": "组", "books": [full_book]}]}
    lay = layout.effective_layout([SESSIONS[A]], readings, ov=ov, shelf=shelf)
    check(not any(g.get("id") == layout.UNPLACED_GROUP_ID for g in lay["groups"]),
          "被删的章不落入未归置（不会复活）")

    print("\n── 9. block_index：块 → 书（搜索按书分组的基础） ──")
    x = book("bx", "A+B", [full(A), full(B)])
    y = book("by", "A 的前半", [seg(A, UNITS_A[0]["block_id"],
                                  UNITS_A[3]["block_id"])])
    lay = {"groups": [{"id": "g1", "title": "组", "books": [x, y]}]}
    idx = layout.block_index(lay, readings, ov=overrides._empty())
    check(set(idx.get(UNITS_A[0]["block_id"], [])) == {"bx", "by"},
          "同一块同时在两本书里")
    check(idx.get(UNITS_B[0]["block_id"]) == ["bx"], "B 的块只属于 bx")
    check(UNITS_A[5]["block_id"] not in idx or "by" not in idx[UNITS_A[5]["block_id"]],
          "y 的区间外块不归到 y")

    ov = overrides._empty()
    ov["hidden_ranges"] = [{"session_id": A,
                            "from_block": UNITS_A[3]["block_id"],
                            "to_block": ""}]
    idx = layout.block_index(lay, readings, ov=ov)
    check(UNITS_A[3]["block_id"] not in idx
          and UNITS_A[5]["block_id"] not in idx,
          "传 ov 时 hidden_ranges 的块不索引（搜索不会复活已删内容）")
    check(UNITS_A[2]["block_id"] in idx, "隐藏区间之前的块仍在")

    hidden_book = {**x, "hidden": True}
    idx = layout.block_index(
        {"groups": [{"id": "g1", "title": "组", "books": [hidden_book]}]},
        readings, ov=overrides._empty())
    check(UNITS_B[0]["block_id"] not in idx, "隐藏的书不进索引")

    print("\n── 10. 块 ID 归一化 ─────────────────────────────")
    check(layout.raw_block_id(f"{A[:8]}:abcd-1:2") == "abcd-1:2", "剥掉视图前缀")
    check(layout.raw_block_id("abcd-1:2") == "abcd-1:2", "无前缀时不变")
    check(layout.prefixed_block_id(A, "abcd-1:2") == f"{A[:8]}:abcd-1:2",
          "加前缀可逆")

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
