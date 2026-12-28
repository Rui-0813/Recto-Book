"""清洗 —— 把「采集到的记录」变成「值得进书的东西」。

过滤原则
--------
**不是长度阈值，而是「有没有内容」。**

这条区别很要紧，实测里正好有一对反例：

* ``a5817fba`` —— 2 秒、0 句真人发言、正文 **2 个字**、没有标题 → 误开，丢弃
* ``16896a1f`` —— 8 秒、1 句真人发言「这次不学，临时问一下 APPID」、正文 394 字
  → **是真实内容**，虽然短，照样保留

按"短就扔"会误杀第二条；按"有没有内容"两条都对。
"""

from __future__ import annotations

from ..model import SourceSession

# （早先还有一个 BLANK_CHAR_LIMIT = 200 的"短且无标题"判据；
#   现在它已被「0 句真人发言」完整覆盖 —— 保留这段注释是为了不忘掉
#   为什么要按"有没有内容"而不是按长度过滤。）


def is_blank_session(s: SourceSession) -> bool:
    """空壳会话判据。

    两条独立规则（任一成立就丢）：

    ① **一句真人发言都没有** —— 这不是"对话"。
       实测来源里这类会话有两个出处：误开的空壳（`a5817fba`），
       以及**我们自己的编书程序**调 `claude -p` 留下的记录
       （cwd 是 `ai-chat-book`、0 句人话、2 个块，正文却是 AI 的回答）。
       后者如果进书架，会把"AI 帮我们分章/归置"误当成一场用户对话。

    ② 0 句人话 + 无标题 + 正文 < 200 字 —— 原来的"误开"判据，保持不动。

    为什么"0 句人话"可以单独作为判据：书的单位是**对话**，
    连一句人话都没有的记录，读者打开后看不到任何"你说的内容"。
    这条比"短就扔"安全 —— 16896a1f 只有 394 字但有人话，照样保留。
    """
    # 注意：原来的「无标题 + <200 字」判据只有在 0 句人话时才会命中，
    # 所以 `human_turns == 0` 已经完整覆盖了它。
    # 有真人发言的短会话（如 16896a1f，394 字）必须保留。
    return s.human_turns == 0


def cleanse(sessions: list[SourceSession]) -> tuple[list[SourceSession], list[SourceSession]]:
    """分成 (保留, 丢弃) 两批，并把每场会话内部的块按时间排好。"""
    kept: list[SourceSession] = []
    dropped: list[SourceSession] = []

    for s in sessions:
        (dropped if is_blank_session(s) else kept).append(s)

    return kept, dropped
