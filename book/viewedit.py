"""手动编辑布局的**纯函数**（阶段 4）。

为什么单独一个模块
------------------
"把某一章移到另一本书"听上去只是一个界面动作，实际是**区间代数**：
一本书是一串有序的 `(会话, 起始块, 结束块)`，移走一章 = 把某个 segment
切成"前 / 中 / 后"三段，中间那段追加到目标书。切错的后果不是报错，
而是内容重复或消失 —— 所以这部分必须能脱离 HTTP、用合成数据反复测。

三条不变量（测试盯着它们）
--------------------------
1. **块 ID 是唯一坐标**：切点只从块 ID 求单元下标，不用书内章号
   （章号会随分章变化漂移，块 ID 不会）。
2. **不向外吸附**：切点在哪就从哪切；起点落在章中间时由 `assemble`
   补「（续）」章首，绝不把相邻章一起吞进来。
3. **删除只记 `hidden_ranges`**：不碰 `parts.hidden`、不碰标注、不删源文件。

`prune()` 是"手动布局快照"的出口：当前的生效布局（AI / 目录 / 手动）
被剪掉动态的「未归置」组之后，原样存进 `overrides.layout`。之后所有
结构编辑都以这份快照为准。
"""

from __future__ import annotations

import copy

from . import layout as layout_mod
from .errors import UserValueError


# ── 布局的查找与剪裁 ──────────────────────────────────────────────


def find_group(layout: dict, group_id: str) -> dict | None:
    for g in layout.get("groups") or []:
        if g.get("id") == group_id:
            return g
    return None


def find_book(layout: dict, book_id: str) -> tuple[dict, dict] | None:
    for g in layout.get("groups") or []:
        for b in g.get("books") or []:
            if b.get("id") == book_id:
                return g, b
    return None


def is_unplaced_group(group: dict) -> bool:
    return bool(group.get("unplaced")
                or group.get("id") == layout_mod.UNPLACED_GROUP_ID)


def prune(layout: dict) -> dict:
    """把生效布局剪成**可落盘的手动布局**。

    · 「未归置」是每次现算的视图，不能存进去 —— 存了它就把当时的
      未归置冻结成永久的书；
    · 被删除（hidden）的书/组**保留**：它们仍然算"覆盖"，内容因此
      不会掉进未归置，将来也能恢复；
    · 显式创建的**空书/空组**（`empty_ok`）保留，否则"新建一本书"的
      动作刚存盘就会消失。
    """
    groups: list[dict] = []
    for g in layout.get("groups") or []:
        if is_unplaced_group(g):
            continue
        books: list[dict] = []
        for b in g.get("books") or []:
            if b.get("unplaced"):
                continue
            if not b.get("segments") and not b.get("empty_ok"):
                continue
            books.append(copy.deepcopy(b))
        gg = {k: copy.deepcopy(v) for k, v in g.items() if k != "unplaced"}
        gg["books"] = books
        if books or gg.get("empty_ok"):
            groups.append(gg)
    return {"groups": groups}


def new_group_id(layout: dict) -> str:
    used = {g.get("id") for g in layout.get("groups") or []}
    n = 1
    while f"g-manual-{n}" in used:
        n += 1
    return f"g-manual-{n}"


def new_book_id(layout: dict) -> str:
    used = set()
    for g in layout.get("groups") or []:
        for b in g.get("books") or []:
            used.add(b.get("id"))
    n = 1
    while f"b-manual-{n}" in used:
        n += 1
    return f"b-manual-{n}"


def add_group(layout: dict, title: str) -> dict:
    group = {
        "id": new_group_id(layout),
        "title": title,
        "summary": "",
        "hidden": False,
        "empty_ok": True,      # 空组先存在，右键"新建一本书"才有地方落
        "books": [],
    }
    layout.setdefault("groups", []).append(group)
    return group


def add_book(layout: dict, group: dict, title: str,
             *, empty_ok: bool = True) -> dict:
    book = {
        "id": new_book_id(layout),
        "title": title,
        "note": "",
        "hidden": False,
        "segments": [],
        "empty_ok": empty_ok,
    }
    group.setdefault("books", []).append(book)
    return book


def move_book(layout: dict, book_id: str, group_id: str,
              index: int | None = None) -> dict:
    """把整本书换一个分组。`index` 是插到目标组的第几个位置。"""
    hit = find_book(layout, book_id)
    if not hit:
        raise UserValueError("view.book_missing",
                             "找不到这本书（书架可能刚被重新归置过，请刷新）")
    src, book = hit
    dst = find_group(layout, group_id)
    if not dst:
        raise UserValueError("view.group_missing", "找不到目标分组")
    if is_unplaced_group(dst):
        raise UserValueError(
            "view.unplaced_target",
            "不能把书移进「未归置」—— 未归置是自动算出来的视图")
    src_books = src.get("books") or []
    if book in src_books:
        src_books.remove(book)
    # 「未归置」的书是每次现算的临时对象，带着 `unplaced` 标记。
    # 搬进正常分组后必须摘掉：`prune()` 会把带这个标记的书当作动态
    # 视图剪掉，否则移书"成功"了、存盘时却被丢掉，刷新后又回到未归置
    # —— 界面看起来就是点了没反应。
    book.pop("unplaced", None)
    dst_books = dst.setdefault("books", [])
    if index is None or index < 0 or index > len(dst_books):
        dst_books.append(book)
    else:
        dst_books.insert(index, book)
    return book


def remove_book(layout: dict, book_id: str) -> dict | None:
    hit = find_book(layout, book_id)
    if not hit:
        return None
    group, book = hit
    (group.get("books") or []).remove(book)
    return book


def drop_if_empty(group: dict, book: dict) -> None:
    """移空的书从视图里拿掉；用户显式创建的空书（empty_ok）留着。"""
    if not book.get("segments") and not book.get("empty_ok"):
        books = group.get("books") or []
        if book in books:
            books.remove(book)


def add_hidden_range(data: dict, seg: dict) -> None:
    """把一段区间记进 `hidden_ranges`（删除书/组时用）。

    只写区间，不碰 `parts`、不碰标注、不删源文件 —— 这是阶段 4 的
    硬约束：删除是**视图隐藏**，不是数据销毁。
    """
    item = {
        "session_id": str(seg.get("session_id") or ""),
        "from_block": str(seg.get("from_block") or ""),
        "to_block": str(seg.get("to_block") or ""),
    }
    if not item["session_id"]:
        return
    ranges = data.setdefault("hidden_ranges", [])
    if item not in ranges:
        ranges.append(item)


# ── 区间切分 ──────────────────────────────────────────────────────


def _units_of(readings, sid: str) -> tuple[list[dict], list[dict]]:
    try:
        units, chapters, _hidden = readings(sid)
    except (OSError, ValueError) as e:
        raise UserValueError("view.source_session_missing",
                             f"找不到源会话 {sid[:8]}：{e}",
                             session=sid[:8]) from e
    return units, chapters


def _unit_of(units: list[dict], block_id: str) -> int | None:
    """块 ID → 单元下标。块 ID 一律先剥视图前缀（`<会话前8位>:`）。"""
    raw = layout_mod.raw_block_id(str(block_id or ""))
    if not raw:
        return None
    for i, u in enumerate(units):
        if u.get("block_id") == raw:
            return i
    return None


def _hints(units: list[dict], chapters: list[dict],
           a: int, b: int) -> tuple[int, int]:
    """给切出来的 segment 补 `from_index` / `to_index` 提示。

    这两个字段**不参与正常定位**（块 ID 优先），只在源会话重分章、
    旧块 ID 找不到时兜底。所以按"起点落在第几章"来算就够。
    """
    fi = 0
    for i, c in enumerate(chapters):
        if int(c.get("start_index") or 0) <= a:
            fi = i
        else:
            break
    ti = len(chapters)
    for i, c in enumerate(chapters):
        if int(c.get("start_index") or 0) >= b:
            ti = i
            break
    return fi, ti


def _piece(sid: str, units: list[dict], chapters: list[dict],
           a: int, b: int) -> dict:
    fi, ti = _hints(units, chapters, a, b)
    return {
        "session_id": sid,
        "from_block": str(units[a].get("block_id") or ""),
        # 开区间；到会话末尾时留空，这样之后追加的内容会自动包含进来
        "to_block": (str(units[b].get("block_id") or "")
                     if b < len(units) else ""),
        "from_index": fi,
        "to_index": ti,
    }


def _split_segments(book: dict, readings, sid: str,
                    fu: int, tu: int) -> tuple[list[dict], list[dict]]:
    """把书里属于 `sid`、落在单元区间 `[fu,tu)` 的部分切出来。

    `tu == None` 表示到这场会话末尾。返回 `(留下的, 移走的)`。
    """
    units, chapters = _units_of(readings, sid)
    if tu is None:
        tu = len(units)
    if tu <= fu:
        raise UserValueError("view.empty_range", "要移动的区间是空的")

    kept: list[dict] = []
    moved: list[dict] = []
    for seg in book.get("segments") or []:
        if seg.get("session_id") != sid:
            kept.append(copy.deepcopy(seg))
            continue
        span = layout_mod.resolve_span(units, chapters, seg)
        if not span:
            kept.append(copy.deepcopy(seg))
            continue
        a, b = span
        x, y = max(a, fu), min(b, tu)
        if x >= y:
            kept.append(copy.deepcopy(seg))
            continue
        if a < x:
            kept.append(_piece(sid, units, chapters, a, x))
        moved.append(_piece(sid, units, chapters, x, y))
        if y < b:
            kept.append(_piece(sid, units, chapters, y, b))
    return kept, moved


def cut_chapter(book: dict, readings, sid: str, from_block: str,
                to_block: str = "") -> tuple[list[dict], list[dict]]:
    """从书里切出「一章」（或若干章）：`[from_block, to_block)`。

    `to_block` 为空 = 这场源会话的末尾。
    """
    units, _chapters = _units_of(readings, sid)
    fu = _unit_of(units, from_block)
    if fu is None:
        raise UserValueError("view.start_missing",
                             "找不到要移动的起点（源会话可能已经变化）")
    tu = None
    if to_block:
        tu = _unit_of(units, to_block)
        if tu is None:
            raise UserValueError("view.end_missing",
                                 "找不到要移动的终点（源会话可能已经变化）")
    kept, moved = _split_segments(book, readings, sid, fu, tu)
    if not moved:
        raise UserValueError("view.range_not_in_book", "这本书里没有这一段内容")
    return kept, moved


def split_from(book: dict, readings, sid: str,
               block_id: str) -> tuple[list[dict], list[dict]]:
    """从某一章起，把**这本书剩下的全部内容**切出来。

    与 `cut_chapter` 的区别：这个动作按**书内 segment 顺序**切，所以
    后面的其他源会话也一起走 —— 这正是「从这一章起拆成新书」的语义。
    """
    units, chapters = _units_of(readings, sid)
    bu = _unit_of(units, block_id)
    if bu is None:
        raise UserValueError("view.chapter_missing",
                             "找不到这一章（源会话可能已经变化）")

    kept: list[dict] = []
    moved: list[dict] = []
    seen = False

    for seg in book.get("segments") or []:
        if seen:
            moved.append(copy.deepcopy(seg))
            continue
        if seg.get("session_id") != sid:
            kept.append(copy.deepcopy(seg))
            continue
        span = layout_mod.resolve_span(units, chapters, seg)
        if not span:
            kept.append(copy.deepcopy(seg))
            continue
        a, b = span
        if bu >= b:
            kept.append(copy.deepcopy(seg))
            continue
        seen = True
        if bu <= a:
            moved.append(_piece(sid, units, chapters, a, b))
        else:
            kept.append(_piece(sid, units, chapters, a, bu))
            moved.append(_piece(sid, units, chapters, bu, b))

    if not seen:
        raise UserValueError(
            "view.chapter_out_of_range",
            "这一章不在这本书的区间里（书架可能刚被重新归置过）")
    return kept, moved


def merge_into(source: dict, target: dict) -> None:
    """把 `source` 的全部区间追加到 `target` 末尾。"""
    target.setdefault("segments", []).extend(
        copy.deepcopy(seg) for seg in source.get("segments") or [])
    target["empty_ok"] = False
