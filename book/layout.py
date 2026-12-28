"""三级布局：分组 → 书 → 章节区间。

为什么单独一个模块
------------------
`api.py` 已经 1000 多行，而“书不再等于一整场会话”会同时影响书架、阅读、
搜索、待办、标注。把这些逻辑抽出来，才能脱离 HTTP 用纯函数测试。

**不直接 import api**：布置逻辑需要会话内容，但 `api` 又会 import 本模块。
所以读取会话通过 `readings(sid)` 回调注入，由 `api.py` 提供。

书的最小单位
------------
    分组（group） → 书（book） → 有序的章节区间（segment）

一个 segment 只看**块 ID**：

    {"session_id": "…", "from_block": "uuid:2", "to_block": "uuid:5"}

`from_block` / `to_block` 是开区间；`to_block` 为空 = 到会话末尾。
`from_index` / `to_index` 只是为了“块 ID 在重分章/删章后找不到”时兜底，
不参与正常定位 —— 索引会漂，块 ID 不会。
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Callable

from . import overrides, store
from .errors import UserValueError
from .model import BLOCK_TEXT, SourceSession
from .pipeline import arrange, chapterize, organize

#: 拼接书里块 ID 的前缀：`<会话 id 前 8 位>:`
_PREFIX_RE = re.compile(r"^[0-9a-f]{8}:")

#: readings(sid) -> (units, chapters, hidden_block_ids)
Readings = Callable[[str], tuple[list[dict], list[dict], list[str]]]

COMPOSITE_PREFIX = "composite-"
UNPLACED_GROUP_ID = "g-unplaced"


def raw_block_id(block_id: str) -> str:
    """去掉视图前缀，得到全局唯一的原始块 ID。

    标注永远存原始 ID —— 同一段内容在源会话视图和拼接书视图里必须
    是同一个锚点。前缀只用于 DOM，不进入用户数据。
    """
    return _PREFIX_RE.sub("", str(block_id or ""))


def prefixed_block_id(session_id: str, block_id: str) -> str:
    return f"{str(session_id)[:8]}:{block_id}"


def _hash_id(prefix: str, payload) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return f"{prefix}-{hashlib.md5(raw.encode('utf-8')).hexdigest()[:10]}"


def _unique_id(used: set[str], base: str) -> str:
    """同一批数据里 id 撞了就加后缀，别让两本书共用一个 id。"""
    if base not in used:
        used.add(base)
        return base
    n = 2
    while f"{base}-{n}" in used:
        n += 1
    out = f"{base}-{n}"
    used.add(out)
    return out


# ── 区间解析 ──────────────────────────────────────────────────────


def _chapter_at(units: list[dict], chapters: list[dict], unit_index: int) -> int:
    """unit_index 落在第几章（章是左闭右开）。"""
    idx = 0
    for i, c in enumerate(chapters):
        if int(c.get("start_index") or 0) <= unit_index:
            idx = i
        else:
            break
    return idx


def resolve_span(units: list[dict], chapters: list[dict],
                 seg: dict) -> tuple[int, int] | None:
    """把一个 segment 解析成单元下标区间 ``[from, to)``。

    规则（计划里定死的那套）：
    1. 块 ID 优先；
    2. 块 ID 找不到才用章索引兜底；
    3. 终点是开区间，**不向外吸附** —— 吸附会让相邻区间重复同一章；
    4. 起点落在章中间时，调用方会补一个「章名（续）」章首；
    5. 解析不出来返回 None，调用方跳过并记 warning，内容落进未归置。
    """
    if not units:
        return None

    block_to_unit = {u.get("block_id"): i for i, u in enumerate(units)}
    n = len(units)

    # ── 起点
    from_unit = None
    fb = seg.get("from_block") or ""
    if fb and fb in block_to_unit:
        from_unit = block_to_unit[fb]
    else:
        fi = seg.get("from_index")
        if isinstance(fi, int) and 0 <= fi < len(chapters):
            from_unit = int(chapters[fi].get("start_index") or 0)
        elif fi == 0:
            from_unit = 0                 # 第 0 章之前的卡片/图片也要带上

    # ── 终点（开区间）
    to_unit = None
    tb = seg.get("to_block") or ""
    if tb and tb in block_to_unit:
        to_unit = block_to_unit[tb]
    else:
        ti = seg.get("to_index")
        if isinstance(ti, int) and 0 <= ti < len(chapters):
            to_unit = int(chapters[ti].get("start_index") or 0)
        elif ti is None or (isinstance(ti, int) and ti >= len(chapters)):
            to_unit = n
        elif not tb and not isinstance(ti, int):
            to_unit = n

    if from_unit is None or to_unit is None:
        return None
    from_unit = max(0, min(n, from_unit))
    to_unit = max(0, min(n, to_unit))
    if from_unit >= to_unit:
        return None
    return from_unit, to_unit


def covered_chapters(units: list[dict], chapters: list[dict],
                     seg: dict) -> set[int]:
    """这个 segment 覆盖了哪几章。解析失败返回空集。"""
    span = resolve_span(units, chapters, seg)
    if not span:
        return set()
    a, b = span
    out: set[int] = set()
    for i, c in enumerate(chapters):
        s = int(c.get("start_index") or 0)
        nxt = (int(chapters[i + 1].get("start_index") or 0)
               if i + 1 < len(chapters) else len(units))
        if s < b and nxt > a:          # 与 [a,b) 有交集
            out.add(i)
    return out


# ── 布局构造 ──────────────────────────────────────────────────────


def _segment_for_all(sid: str, units: list[dict],
                     chapters: list[dict]) -> dict:
    """一场会话“全部章”的区间。"""
    from_block = units[0]["block_id"] if units else ""
    return {
        "session_id": sid,
        "from_index": 0,
        "to_index": len(chapters),
        "from_block": from_block,
        "to_block": "",
    }


def _book_id_for_session(sid: str, suffix: str = "") -> str:
    return _hash_id("b", {"session": sid, "suffix": suffix})


def _group_id_for(title: str, sessions: list[str]) -> str:
    return _hash_id("g", {"title": title, "sessions": sorted(set(sessions))})


def _session_title(s: SourceSession | None, sid: str) -> str:
    if s and (s.title or "").strip():
        return s.title.strip()
    return sid[:8]


def migrate_v1(shelf: dict, sessions_by_id: dict[str, SourceSession],
               readings: Readings, ov: dict) -> dict:
    """把 v1 的 ``books[].parts[].session_id`` 在内存里迁移成 v2。

    关键事实（实测）：v1 的一本“书” = 新的**分组**；v1 的一个 part =
    新的**书**。复合书的 ``book_key`` 匹配的是 v1 分组里**全部 part 的
    会话集合**，不是复合书自己的源会话集合。
    """
    part_ov = ov.get("parts") or {}
    book_ov = ov.get("books") or {}
    composites = ov.get("composites") or {}

    groups: list[dict] = []
    used_g: set[str] = set()
    used_b: set[str] = set()

    for v1 in shelf.get("books") or []:
        parts = [p for p in (v1.get("parts") or [])
                 if isinstance(p, dict) and p.get("session_id")]
        all_sids = [p["session_id"] for p in parts]
        title = (v1.get("title") or "").strip() or "（未命名）"
        rename = book_ov.get(overrides.canonical(all_sids)) or {}
        if isinstance(rename, dict) and (rename.get("title") or "").strip():
            title = rename["title"].strip()

        gid = _unique_id(used_g, _group_id_for(title, all_sids))
        books: list[dict] = []

        for p in parts:
            sid = p["session_id"]
            if sid.startswith(COMPOSITE_PREFIX):
                continue              # 复合书单独插入，见下
            try:
                units, chapters, _hidden = readings(sid)
            except (OSError, ValueError):
                continue
            s = sessions_by_id.get(sid)
            book_title = _session_title(s, sid)
            edit = part_ov.get(sid) or {}
            if isinstance(edit, dict) and (edit.get("title") or "").strip():
                book_title = edit["title"].strip()

            bid = _unique_id(used_b, _book_id_for_session(sid))
            books.append({
                "id": bid,
                "title": book_title,
                "note": (p.get("note") or "").strip(),
                "segments": [_segment_for_all(sid, units, chapters)],
                # v1 里 standalone 条目被 hidden 的，迁移后仍 hidden；
                # 但它如果是复合书的来源，复合书自己仍是显式的、可见的。
                "hidden": bool(edit.get("hidden")),
            })

        # 复合书：插在它第一场源会话原来的位置
        mine = [(cid, c) for cid, c in composites.items()
                if isinstance(c, dict) and c.get("book_key") == overrides.canonical(all_sids)]
        if mine:
            order = {sid: i for i, sid in enumerate(all_sids)}
            for cid, comp in mine:
                sources = [x for x in (comp.get("sessions") or [])
                           if isinstance(x, str) and x in sessions_by_id]
                if not sources:
                    continue
                segs = []
                for src in sources:
                    try:
                        units, chapters, _h = readings(src)
                    except (OSError, ValueError):
                        continue
                    segs.append(_segment_for_all(src, units, chapters))
                if not segs:
                    continue
                at = min((order.get(x, len(order)) for x in sources), default=len(books))
                at = sum(1 for x in all_sids[:at] if not x.startswith(COMPOSITE_PREFIX))
                bid = _unique_id(used_b, _hash_id("b", {"composite": cid}))
                books.insert(min(at, len(books)), {
                    "id": bid,
                    "title": (comp.get("title") or "").strip() or "（合并书）",
                    "note": (comp.get("note") or "").strip(),
                    "segments": segs,
                    "hidden": False,
                    "explicit": True,     # 显式拼出来的书，不因 parts.hidden 消失
                    "composite_id": cid,
                })

        if books:
            groups.append({
                "id": gid,
                "title": title,
                "summary": (v1.get("summary") or "").strip(),
                # 旧 `rename_book` 用的 key：v1 那本书全部 part 的 canonical。
                # 分组改名要按它匹配，不能用“当前可见书的来源并集”重算 ——
                # 清洗/删除会让集合变短，key 就对不上了。
                "key": overrides.canonical(all_sids),
                "books": books,
            })

    return {"groups": groups}


def _dir_layout(sessions: list[SourceSession], readings: Readings,
                lang: str = "zh") -> dict:
    """没有 shelf.json 时的兜底：按工作目录分组。"""
    shelf = organize.build(sessions, lang)
    groups: list[dict] = []
    used_g: set[str] = set()
    used_b: set[str] = set()
    for g in shelf.groups:
        books = []
        for b in g.books:
            try:
                units, chapters, _h = readings(b.session_id)
            except (OSError, ValueError):
                continue
            bid = _unique_id(used_b, _book_id_for_session(b.session_id))
            books.append({
                "id": bid,
                "title": b.title,
                "note": "",
                "segments": [_segment_for_all(b.session_id, units, chapters)],
                "hidden": False,
            })
        if books:
            ids = [x["segments"][0]["session_id"] for x in books]
            groups.append({
                "id": _unique_id(used_g, _group_id_for(g.name, ids)),
                "title": g.name,
                "summary": g.cwd or "",
                "key": overrides.canonical(ids),
                "books": books,
            })
    return {"groups": groups}


def effective_layout(sessions: list[SourceSession], readings: Readings,
                     *, ov: dict | None = None, shelf: dict | None = None,
                     root: Path | str = store.DEFAULT_LIBRARY,
                     lang: str = "zh") -> dict:
    """算出当前生效的布局（含动态「未归置」组）。

    优先级：手动 layout > shelf v2 > shelf v1 迁移 > 目录分组。
    """
    ov = ov if ov is not None else overrides.load(root)
    shelf = shelf if shelf is not None else arrange.load(root)
    by_id = {s.session_id: s for s in sessions}

    manual = ov.get("layout")
    if isinstance(manual, dict) and isinstance(manual.get("groups"), list):
        layout = {"groups": copy.deepcopy(manual["groups"])}
        mode = "manual"
    elif isinstance(shelf.get("groups"), list):
        layout = {"groups": copy.deepcopy(shelf["groups"])}
        mode = "ai"
    elif isinstance(shelf.get("books"), list):
        layout = migrate_v1(shelf, by_id, readings, ov)
        mode = "ai"
    else:
        layout = _dir_layout(sessions, readings, lang)
        mode = "dir"

    _normalize(layout)
    # 手动布局里的书名是用户**此刻**的决定。`parts.title` 是更早的改名，
    # 再盖一次会把阶段 4 的 rename_view_book 静默冲掉。
    if mode != "manual":
        _apply_part_titles(layout, ov, readings)

    # 目录兜底布局里“一本书 = 一场会话”，所以 parts.hidden 直接作用在书上。
    # AI/手动布局的书是显式区间：被隐藏的会话若仍被写进某本书，它照样显示
    #（实测 composite-landing2 的 5 场来源会话全是 hidden，不能因此变空）。
    if mode == "dir":
        hidden = _hidden_sessions(ov)
        for g in layout.get("groups") or []:
            for b in g.get("books") or []:
                srcs = _book_sources(b)
                if len(srcs) == 1 and srcs[0] in hidden:
                    b["hidden"] = True

    _attach_unplaced(layout, sessions, readings, ov)
    layout["mode"] = mode
    return layout


def _normalize(layout: dict) -> None:
    """补 id、去掉空书/空组、给 segment 补字段。直接在 layout 上改。"""
    used_g: set[str] = set()
    used_b: set[str] = set()
    groups = []
    for g in layout.get("groups") or []:
        if not isinstance(g, dict):
            continue
        gid = str(g.get("id") or "").strip()
        if not gid:
            gid = _group_id_for(g.get("title") or "", [])
        g["id"] = _unique_id(used_g, gid)
        books = []
        for b in g.get("books") or []:
            if not isinstance(b, dict):
                continue
            segs = []
            for seg in b.get("segments") or []:
                if not isinstance(seg, dict):
                    continue
                sid = str(seg.get("session_id") or "").strip()
                if not sid:
                    continue
                segs.append({
                    "session_id": sid,
                    "from_block": str(seg.get("from_block") or ""),
                    "to_block": str(seg.get("to_block") or ""),
                    "from_index": seg.get("from_index"),
                    "to_index": seg.get("to_index"),
                })
            # 空书（segments 为空）默认丢掉 —— 它多半是删除/移动留下的空壳。
            # 但用户**显式新建**的书（empty_ok）要留着，等他把章节移进来。
            if not segs and not b.get("empty_ok"):
                continue
            b["segments"] = segs
            bid = str(b.get("id") or "").strip()
            if not bid:
                bid = _hash_id("b", {"title": b.get("title") or "", "segments": segs})
            b["id"] = _unique_id(used_b, bid)
            b.setdefault("title", "（未命名）")
            b.setdefault("note", "")
            b.setdefault("hidden", False)
            books.append(b)
        # 与空书同理：显式新建的空分组要留着，否则「＋ 新建分组」刚存盘
        # 就会被下一次 load 静默删掉。
        if books or g.get("empty_ok"):
            g["books"] = books
            g.setdefault("title", "（未命名）")
            g.setdefault("summary", "")
            g.setdefault("hidden", False)
            groups.append(g)
    layout["groups"] = groups


def _book_sources(book: dict) -> list[str]:
    out = []
    for seg in book.get("segments") or []:
        sid = seg.get("session_id")
        if isinstance(sid, str) and sid not in out:
            out.append(sid)
    return out


def covers_whole_session(book: dict, readings: Readings) -> str | None:
    """这本书是否恰好是“一场会话的全部章”？是就返回会话 id。

    判断依据是**章覆盖**，不是单元区间：第一章可能从第 3 个单元才开始
    （前面是卡片/图片），那种情况也算覆盖了整场会话。
    """
    srcs = _book_sources(book)
    if len(srcs) != 1:
        return None
    sid = srcs[0]
    segs = [s for s in book.get("segments") or []
            if s.get("session_id") == sid]
    if len(segs) != 1:
        return None
    try:
        units, chapters, _hidden = readings(sid)
    except (OSError, ValueError):
        return None
    if not chapters:
        return None
    return sid if len(covered_chapters(units, chapters, segs[0])) == len(chapters) else None


def _apply_part_titles(layout: dict, ov: dict, readings: Readings) -> None:
    """把旧的 ``parts.title`` 盖到“整场会话恰好是一本书”上。

    跨多场会话或只覆盖部分章的书不能用它 —— 那会把半本书叫成整场的名字。
    """
    titles = {sid: (v.get("title") or "").strip()
              for sid, v in (ov.get("parts") or {}).items()
              if isinstance(v, dict) and (v.get("title") or "").strip()}
    if not titles:
        return
    for g in layout.get("groups") or []:
        for b in g.get("books") or []:
            sid = covers_whole_session(b, readings)
            if sid and sid in titles:
                b["title"] = titles[sid]


def _hidden_sessions(ov: dict) -> set[str]:
    return {sid for sid, v in (ov.get("parts") or {}).items()
            if isinstance(v, dict) and v.get("hidden")}


def _hidden_range_chapters(units: list[dict], chapters: list[dict],
                           ov: dict, sid: str) -> set[int]:
    """`hidden_ranges` 里属于这场会话的章。"""
    out: set[int] = set()
    for item in ov.get("hidden_ranges") or []:
        if not isinstance(item, dict) or item.get("session_id") != sid:
            continue
        out |= covered_chapters(units, chapters, item)
    return out


def _attach_unplaced(layout: dict, sessions: list[SourceSession],
                     readings: Readings, ov: dict) -> None:
    """算出每场会话里没被任何书覆盖的章，拼成动态「未归置」。

    - **所有书**（包括 hidden 的书）都算覆盖 —— 删掉的书不会让内容
      掉进未归置；
    - `parts.hidden` 的会话整场不参与；
    - `hidden_ranges` 覆盖的章不参与。
    """
    hidden_sids = _hidden_sessions(ov)
    covered: dict[str, set[int]] = {}
    for g in layout.get("groups") or []:
        for b in g.get("books") or []:
            for seg in b.get("segments") or []:
                sid = seg.get("session_id")
                if not sid:
                    continue
                try:
                    units, chapters, _h = readings(sid)
                except (OSError, ValueError):
                    continue
                covered.setdefault(sid, set()).update(
                    covered_chapters(units, chapters, seg))

    books: list[dict] = []
    for s in sessions:
        sid = s.session_id
        if sid in hidden_sids:
            continue
        try:
            units, chapters, _h = readings(sid)
        except (OSError, ValueError):
            continue
        if not chapters:
            continue
        # 每段内容的开始时间：取第一章第一个单元的 ts。场次会持续好几天，
        # 只看 session.started_at 会把「昨晚续聊的旧会话」排到很下面。
        ts_of = {str(u.get("block_id") or ""): str(u.get("ts") or "")
                 for u in units}
        skip = covered.get(sid, set()) | _hidden_range_chapters(units, chapters, ov, sid)
        runs: list[tuple[int, int]] = []
        start = None
        for i in range(len(chapters)):
            if i in skip:
                if start is not None:
                    runs.append((start, i))
                    start = None
            elif start is None:
                start = i
        if start is not None:
            runs.append((start, len(chapters)))

        for a, b in runs:
            from_block = (units[0]["block_id"] if a == 0 and units
                          else str(chapters[a].get("block_id") or ""))
            to_block = (str(chapters[b].get("block_id") or "")
                        if b < len(chapters) else "")
            title = str(chapters[a].get("title") or "").strip() or f"第 {a + 1} 章"
            if b - a > 1:
                title = f"{title} …"
            books.append({
                "id": _hash_id("b", {"unplaced": sid, "from": from_block, "to": to_block}),
                "title": title,
                "note": "",
                # 排序用；没有块时间戳就退回会话开始时间（两者都缺则排最后）。
                "started_at": ts_of.get(from_block) or s.started_at or "",
                "segments": [{
                    "session_id": sid,
                    "from_block": from_block,
                    "to_block": to_block,
                    "from_index": a,
                    "to_index": b,
                }],
                "hidden": False,
                "unplaced": True,
            })

    # 来源扫描顺序（目录 / 文件枚举）没有时间语义 —— 不排的话书架看着是乱的。
    # 和 `pipeline/organize.py` 的「新会话在前」保持一致：最新的在最上面。
    # 稳定排序：同一场会话里的几段顺序不变（它们本来就按章排好了）。
    books.sort(key=lambda b: b["started_at"], reverse=True)

    if books:
        layout["groups"].append({
            "id": UNPLACED_GROUP_ID,
            "title": "未归置",
            "summary": "没有被任何一本书收走的章节",
            "hidden": False,
            "books": books,
            "unplaced": True,
        })


# ── 查找与拼装 ────────────────────────────────────────────────────


def find_book(layout: dict, book_id: str) -> tuple[dict, dict] | None:
    for g in layout.get("groups") or []:
        for b in g.get("books") or []:
            if b.get("id") == book_id:
                return g, b
    return None


def pseudo_book_for_session(sid: str, readings: Readings) -> dict:
    """未知 id 兼容：当成“这一整场会话”的临时书。"""
    try:
        units, chapters, _h = readings(sid)
    except (OSError, ValueError):
        raise UserValueError("book.not_found",
                             f"找不到这本书：{sid}", book=sid) from None
    return {
        "id": sid,
        "title": sid[:8],
        "note": "",
        "segments": [_segment_for_all(sid, units, chapters)],
        "hidden": False,
    }


def pseudo_book_for_composite(comp: dict, readings: Readings) -> dict:
    segs = []
    for sid in comp.get("sessions") or []:
        if not isinstance(sid, str):
            continue
        try:
            units, chapters, _h = readings(sid)
        except (OSError, ValueError):
            continue
        segs.append(_segment_for_all(sid, units, chapters))
    return {
        "id": "",
        "title": comp.get("title") or "（合并书）",
        "note": comp.get("note") or "",
        "segments": segs,
        "hidden": False,
        "explicit": True,
    }


def _excluded_spans(units: list[dict], chapters: list[dict],
                    ov: dict, sid: str) -> list[tuple[int, int]]:
    """`hidden_ranges` 里属于这场会话、且在单元坐标下的区间。"""
    spans: list[tuple[int, int]] = []
    for item in ov.get("hidden_ranges") or []:
        if not isinstance(item, dict) or item.get("session_id") != sid:
            continue
        span = resolve_span(units, chapters, item)
        if span:
            spans.append(span)
    return spans


def _visible_runs(a: int, b: int,
                  excluded: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """``[a,b)`` 减去若干区间，返回剩下要显示的那几段。"""
    runs: list[tuple[int, int]] = []
    cur = a
    for x, y in sorted(excluded):
        x, y = max(a, x), min(b, y)
        if x >= y:
            continue
        if cur < x:
            runs.append((cur, x))
        cur = max(cur, y)
    if cur < b:
        runs.append((cur, b))
    return runs


def _emit_run(units: list[dict], chapters: list[dict], a: int, b: int,
              seg_i: int, sid: str, base: int,
              units_out: list[dict], chapters_out: list[dict]) -> None:
    """把源会话的 ``[a,b)`` 追加到拼接结果里。

    **不向外吸附**：起点在哪就从哪开始；起点落在章中间时补一个
    「章名（续）」章首，内容只出现一次。
    """
    px = sid[:8] + ":"
    for u in units[a:b]:
        v = dict(u)
        v["block_id"] = px + str(u.get("block_id") or "")
        units_out.append(v)

    seg_chapters: list[tuple[int, dict]] = []
    for c in chapters:
        cs = int(c.get("start_index") or 0)
        if a <= cs < b:
            seg_chapters.append((cs, c))

    # 起点不在章首，且确实落在某一章内部 → 合成一个「（续）」章首。
    # 若起点在第一章开始之前（卡片/图片），那不是“章中间”，不合成。
    first_start = int(chapters[0].get("start_index") or 0) if chapters else 0
    if not any(cs == a for cs, _ in seg_chapters) and a >= first_start:
        ci = _chapter_at(units, chapters, a)
        c = chapters[ci]
        seg_chapters.insert(0, (a, {
            "index": int(c.get("index") or ci),
            "title": f"{str(c.get('title') or '续').strip()}（续）",
            "intro": c.get("intro") or "",
            "start_index": int(c.get("start_index") or 0),
            "block_id": c.get("block_id") or "",
            "continued": True,
        }))

    for cs, c in seg_chapters:
        nc = dict(c)
        nc["start_index"] = base + (cs - a)
        if nc.get("block_id"):
            nc["block_id"] = px + str(nc["block_id"])
        nc["source_session"] = sid
        nc["source_block_id"] = c.get("block_id") or ""
        nc["source_index"] = int(c.get("index") or 0)
        # 源坐标系下的章起点 —— 前端改章名/删章时要用它兜底。
        # 不能用 `source_index`：那是章序号，不是单元下标。
        nc["source_start_index"] = int(c.get("start_index") or 0)
        nc["segment_index"] = seg_i
        nc["index"] = len(chapters_out)
        chapters_out.append(nc)


def assemble(book: dict, readings: Readings,
             sessions_by_id: dict[str, SourceSession] | None = None,
             *, ov: dict | None = None) -> dict:
    """把一本书的章节区间拼成可渲染的 units/chapters。

    块 ID 统一加 ``<会话 id 前 8 位>:`` 前缀；所有索引都以**这本书**为坐标系。
    """
    sessions_by_id = sessions_by_id or {}
    ov = ov if ov is not None else overrides.load()
    units_out: list[dict] = []
    chapters_out: list[dict] = []
    hidden: list[str] = []
    sources: list[str] = []
    warnings: list[str] = []
    cwd = ""
    started: list[str] = []
    ended: list[str] = []

    for seg_i, seg in enumerate(book.get("segments") or []):
        sid = str(seg.get("session_id") or "")
        if not sid:
            continue
        try:
            units, chapters, shidden = readings(sid)
        except (OSError, ValueError) as e:
            warnings.append(f"{sid[:8]}: {e}")
            continue
        span = resolve_span(units, chapters, seg)
        if not span:
            warnings.append(f"{sid[:8]}: 区间解析失败，已跳过")
            continue
        a, b = span
        px = sid[:8] + ":"
        hidden.extend(px + str(x) for x in shidden)
        if sid not in sources:
            sources.append(sid)
        s = sessions_by_id.get(sid)
        if s:
            if not cwd and s.cwd:
                cwd = s.cwd
            if s.started_at:
                started.append(s.started_at)
            if s.ended_at:
                ended.append(s.ended_at)

        # 用户删掉的书/分组记在 hidden_ranges 里：那些章既不出现在书里，
        # 也不进未归置。一个区间可能被切成几段 —— 每段各补自己的章首。
        excluded = _excluded_spans(units, chapters, ov, sid)
        for ra, rb in _visible_runs(a, b, excluded):
            _emit_run(units, chapters, ra, rb, seg_i, sid,
                      len(units_out), units_out, chapters_out)

    chapters_out.sort(key=lambda c: c["start_index"])
    for i, c in enumerate(chapters_out):
        c["index"] = i

    marks = {c["start_index"]: i for i, c in enumerate(chapters_out)}
    ci = 0
    for i, u in enumerate(units_out):
        if i in marks:
            ci = marks[i]
        u["chapter"] = ci

    total = sum(len(u.get("text") or "") for u in units_out
                if u.get("placement") == "prose")
    return {
        "units": units_out,
        "chapters": chapters_out,
        "hidden_blocks": hidden,
        "sources": sources,
        "warnings": warnings,
        "stats": _stats(units_out),
        "total_chars": total,
        "cwd": cwd,
        "started_at": min(started) if started else "",
        "ended_at": max(ended) if ended else "",
    }


def _stats(units: list[dict]) -> dict:
    out = {"prose": 0, "card": 0, "folded": 0, "event": 0}
    for u in units:
        p = u.get("placement")
        out[p] = out.get(p, 0) + 1
    return out


def block_index(layout: dict, readings: Readings,
                *, ov: dict | None = None) -> dict[str, list[str]]:
    """原始块 ID → 包含它的书 id 列表。

    搜索、待办、标注可见性共用这一份索引。同一个块出现在两本书里就
    映射到两个书 id —— 它确实在两边都可见。

    ⚠ 传了 ``ov`` 就应用 ``hidden_ranges``（被删区间里的块不在任何书里）。
    不传时只看区间本体 —— 调用方如果要用“可见”语义，必须传。
    """
    out: dict[str, list[str]] = {}
    for g in layout.get("groups") or []:
        if g.get("hidden"):
            continue
        for b in g.get("books") or []:
            if b.get("hidden"):
                continue
            bid = b.get("id")
            if not bid:
                continue
            for seg in b.get("segments") or []:
                sid = seg.get("session_id")
                if not sid:
                    continue
                try:
                    units, chapters, _h = readings(sid)
                except (OSError, ValueError):
                    continue
                span = resolve_span(units, chapters, seg)
                if not span:
                    continue
                a, b2 = span
                excluded = (_excluded_spans(units, chapters, ov, sid)
                            if ov is not None else [])
                for ra, rb in _visible_runs(a, b2, excluded):
                    for u in units[ra:rb]:
                        raw = raw_block_id(u.get("block_id") or "")
                        if raw:
                            out.setdefault(raw, [])
                            if bid not in out[raw]:
                                out[raw].append(bid)
    return out
