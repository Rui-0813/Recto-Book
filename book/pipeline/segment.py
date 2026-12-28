"""切段 —— 把扁平的块序列分成「进正文的」和「进页边栏的」。

为什么不需要在单条消息内部拆块
------------------------------
实测：**一条 assistant 记录 = 一个块**。
（tool_use 985 + thinking 796 + text 539 ≈ 2307 条记录）
所以消息流本来就是扁平的块序列，切段只是给每个块决定去处。

四个去处
--------
prose   排进正文
card    折叠成页边栏卡片（代码 / 文件改动 / 网络）
folded  默认折叠或隐藏 —— 是噪音，但保留着以便追溯
event   结构事件 —— AI 反过来问用户的时刻，相当于书里的分岔点
"""

from __future__ import annotations

from ..model import (BLOCK_FILE, BLOCK_IMAGE, BLOCK_TEXT, BLOCK_THINKING,
                     BLOCK_TOOL, Block, SourceSession)

PLACE_PROSE = "prose"
PLACE_CARD = "card"
PLACE_FOLDED = "folded"
PLACE_EVENT = "event"

#: 工具名 -> (去处, 卡片种类)
TOOL_ROUTES: dict[str, tuple[str, str]] = {
    # 真实产出，必须看得见
    "Bash": (PLACE_CARD, "command"),
    "PowerShell": (PLACE_CARD, "command"),
    "Edit": (PLACE_CARD, "file"),
    "Write": (PLACE_CARD, "file"),
    "NotebookEdit": (PLACE_CARD, "file"),
    "WebSearch": (PLACE_CARD, "web"),
    "WebFetch": (PLACE_CARD, "web"),

    # 只是「读了个文件 / 搜了个东西」，在书里是噪音 —— 折叠掉。
    # 但仍然给一个卡片种类，这样细线上能写出「读了哪个文件、第几行」。
    "Read": (PLACE_FOLDED, "read"),
    "Glob": (PLACE_FOLDED, "search"),
    "Grep": (PLACE_FOLDED, "search"),

    # AI 反过来问用户 —— 这不是一次普通工具调用，是书里的**分岔点**
    "AskUserQuestion": (PLACE_EVENT, "ask"),

    # 流程开关，不是内容
    "EnterPlanMode": (PLACE_FOLDED, ""),
    "ExitPlanMode": (PLACE_FOLDED, ""),
    "Skill": (PLACE_FOLDED, ""),
    "Agent": (PLACE_FOLDED, ""),
    "TaskStop": (PLACE_FOLDED, ""),
}

DEFAULT_TOOL = (PLACE_CARD, "other")


def route(block: Block) -> tuple[str, str]:
    """决定一个块去哪儿，返回 ``(placement, card_kind)``。"""
    if block.kind == BLOCK_TEXT:
        return PLACE_PROSE, ""
    if block.kind == BLOCK_IMAGE:
        return PLACE_CARD, "image"
    if block.kind == BLOCK_FILE:
        return PLACE_CARD, "attachment"
    if block.kind == BLOCK_THINKING:
        return PLACE_FOLDED, "thinking"
    if block.kind == BLOCK_TOOL:
        return TOOL_ROUTES.get(block.tool_name, DEFAULT_TOOL)
    return PLACE_FOLDED, ""


def human_turn_starts(units: list[dict]) -> list[int]:
    """可以开一个新章节的单元下标 —— **每条人话消息的第一个单元**。

    文字块占 ``:0``、图片块从 ``:1`` 起、文件接在图片后面，所以
    「纯图 / 纯文件消息」根本没有 prose 单元。章节边界必须认「这条消息的
    第一个块」，否则一条只发了图或文件的消息永远不会开章，用户会看到
    两轮对话挤在同一章里。

    复合书的块 id 带 ``<sid8>:`` 前缀，``rsplit(':', 1)[0]`` 同样能取到
    「会话内的消息 id」，不需要为两种形状写两套规则。
    """
    seen: set[str] = set()
    out: list[int] = []
    for i, u in enumerate(units):
        if u.get("role") != "human":
            continue
        if (u.get("placement") != "prose"
                and u.get("kind") not in ("image", "file")):
            continue
        mid = str(u.get("block_id") or "").rsplit(":", 1)[0]
        if mid in seen:
            continue
        seen.add(mid)
        out.append(i)
    return out


def as_reading_units(session: SourceSession) -> list[dict]:
    """把一场会话切成「阅读单元」，直接给前端用（纯 dict，JSON 友好）。

    每个单元都带着 ``block_id`` —— 前端拿它当锚，标注就挂在上面。
    """
    units: list[dict] = []

    for b in session.blocks:
        placement, card = route(b)
        if placement == PLACE_FOLDED and b.kind == BLOCK_TOOL:
            # 折叠的工具就不给正文看了，但保留一条细线，让读者知道这里发生过事
            units.append({
                "block_id": b.block_id,
                "kind": b.kind,
                "role": b.role,
                "placement": placement,
                "card": card,
                "text": f"（{b.tool_name}）",
                "tool": b.tool_name,
                "input": _slim_input(b),
                "result": "",
                "result_data": b.tool_result_data,
                "images": b.result_images,
                "ts": b.timestamp,
            })
            continue

        units.append({
            "block_id": b.block_id,
            "kind": b.kind,
            "role": b.role,
            "placement": placement,
            "card": card,
            "text": b.text,
            "tool": b.tool_name,
            "input": _slim_input(b),
            "result": _clip(b.tool_result),
            "result_data": b.tool_result_data,
            "images": b.result_images,
            # 图片类块：落盘后的 URL。没有数据时是空串（仍保留位置）。
            "image_url": b.image_url,
            "image_mime": b.image_mime,
            # >0 = 这是 PDF 第 N 页的渲染图（不是用户自己发的截图）
            "image_page": b.image_page,
            # 文件附件：原件 URL + 元信息。抽取出的文字**不在这里** ——
            # 几十万字会把书架 payload 撑爆，卡片点开时再单独取。
            "file_name": b.file_name,
            "file_mime": b.file_mime,
            "file_size": b.file_size,
            "file_url": b.file_url,
            "file_text_id": b.file_text_id,
            "file_chars": b.file_chars,
            "file_pages": b.file_pages,
            "file_note": b.file_note,
            "file_truncated": b.file_truncated,
            # 图注：内置教程的图片会把说明写进 block.text；
            # Claude Code 的图片只有占位符 “[图片]”，那边不把它当图注。
            # 文件同理：只有「纯文件消息」才把文件名当图注。
            "caption": (b.text if b.kind in (BLOCK_IMAGE, BLOCK_FILE)
                        and b.text and b.text != "[图片]" else ""),
            "ts": b.timestamp,
        })

    return units


def _slim_input(b: Block) -> dict:
    """工具的入参原样给前端，但把明显巨大的字段截掉。"""
    if not b.tool_input:
        return {}
    slim: dict = {}
    for k, v in b.tool_input.items():
        if isinstance(v, str) and len(v) > 4000:
            slim[k] = v[:4000] + f"\n…（已截断，原长 {len(v)} 字）"
        else:
            slim[k] = v
    return slim


def _clip(s: str, limit: int = 8000) -> str:
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n…（已截断，原长 {len(s)} 字）"


def stats(units: list[dict]) -> dict:
    """给界面用的统计：正文多少段、卡片多少张。"""
    out = {"prose": 0, "card": 0, "folded": 0, "event": 0}
    for u in units:
        out[u["placement"]] = out.get(u["placement"], 0) + 1
    return out
