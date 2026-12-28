"""AI 归置 —— 把一堆会话组织成几本书（书架）。

为什么**一次调用**就够，而不是每场会话先做概要
------------------------------------------------
归置要回答的是"整体怎么切"，不是"逐场理解"。所以第一遍只要免费信号：

    · ai-title        来源自己生成的标题        —— 零成本
    · cwd / 字数 / 句数                           —— 本地就有
    · 开场白前 200 字                             —— 本地截取

这些加起来一次就能分组。**先粗后细** ——
哪本书真要细看，再单独为它花钱做概要。

三层"单位"的关系（容易混）
--------------------------
    会话（采集单位）   ← 存储的产物，不是内容边界
    书  （语义单位）   ← 一本讲一件事，可能横跨几场会话
    章  （结构单位）   ← 在一场会话内部切（见 chapterize.py）

所以一本书 = 若干「部分」，每个部分指向一场会话 + 一句话说明它在这本书里起什么作用。
"""

from __future__ import annotations

import json
from pathlib import Path

from .. import store
from ..engine.base import Engine
from ..model import BLOCK_TEXT, SourceSession

#: 开场白给 AI 看多少字
OPENING = 200


def info_of(s: SourceSession) -> dict:
    """把一场会话压成 AI 归置需要的那点信息（全部零成本）。"""
    opening = ""
    for b in s.blocks:
        if b.kind == BLOCK_TEXT and b.role == "human":
            opening = " ".join(b.text.split())[:OPENING]
            break
    return {
        "id": s.session_id,
        "title": s.title or "",
        "dir": Path(s.cwd).name if s.cwd else "",
        "chars": s.char_count,
        "turns": s.human_turns,
        "opening": opening,
    }


PROMPT = """下面是一个书架上的 {n} 场 AI 对话。请把它们组织成 **3–6 本"书"**。

每场对话的信息：
[编号] 标题 | 目录 | 正文N字 | 你说过N句
    开场白：……

规则：
- **同一件事拆在几场对话里的，必须合到同一本书**（这是重点）
- 每本书里，部分按时间先后排
- 一本书讲一件事，书名要具体，别用"杂项""其他"这种兜底词
- 单场对话也能独立成书，只要它确实是一件事
- 每本书写一句话说明它讲什么；每个部分也写一句它在这本书里的作用
- 目录相同的对话不一定同主题，标题相同的意思也不一定——**看内容**
- 只输出 JSON，不要任何解释

格式：
{{"books": [
  {{"title": "书名",
    "summary": "一句话说明这本书讲什么",
    "parts": [{{"id": "会话编号", "note": "这一部分讲什么"}}]}}
]}}

对话：
{lines}
"""


def build(engine: Engine, infos: list[dict]) -> dict:
    """让 AI 归置。返回 {books, cost}。"""
    lines = []
    for i, s in enumerate(infos):
        lines.append("[%d] %s | %s | 正文%d字 | 你说过%d句" % (
            i, s["title"] or "（无标题）", s["dir"] or "?", s["chars"], s["turns"]))
        if s["opening"]:
            lines.append("    开场白：%s" % s["opening"])

    prompt = PROMPT.format(n=len(infos), lines="\n".join(lines))

    cost = 0.0
    if hasattr(engine, "ask_with_cost"):
        raw, cost = engine.ask_with_cost(prompt)
    else:
        raw = engine.ask(prompt)

    from ..engine.base import extract_json
    data = extract_json(raw)

    by_index = {i: s for i, s in enumerate(infos)}
    books: list[dict] = []
    used: set[str] = set()

    for b in data.get("books") or []:
        parts = []
        for p in b.get("parts") or []:
            try:
                n = int(p.get("id"))
            except (TypeError, ValueError):
                continue
            s = by_index.get(n)
            if not s or s["id"] in used:
                continue          # 编号不合法，或这场已经被前面的书用掉了
            used.add(s["id"])
            parts.append({
                "session_id": s["id"],
                "note": (p.get("note") or "").strip()[:80],
            })
        if parts:
            books.append({
                "title": (b.get("title") or "").strip()[:30] or "（未命名）",
                "summary": (b.get("summary") or "").strip()[:120],
                "parts": parts,
            })

    # 没被任何一本书收走的会话 —— **不丢**，单独列出来
    unplaced = [s["id"] for s in infos if s["id"] not in used]
    return {"books": books, "unplaced": unplaced, "cost": cost}


# ── 缓存 ──────────────────────────────────────────────────────────


def _path(root: Path | str = store.DEFAULT_LIBRARY) -> Path:
    return Path(root) / "shelf.json"


def load(root: Path | str = store.DEFAULT_LIBRARY) -> dict:
    p = _path(root)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def save(data: dict, root: Path | str = store.DEFAULT_LIBRARY) -> None:
    store.ensure_library(root)
    p = _path(root)
    # shelf.json 虽然可重建，但一次 AI 归置要花钱；覆盖前留一份，
    # 让“刚跑完发现不如原来”的后悔有退路。
    store.backup_file(p)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
