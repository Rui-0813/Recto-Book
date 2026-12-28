"""归置 —— 把会话摆成书架。

这一版**一个 token 都不花**：只用来源自带的标题 + 会话所在的目录。

为什么先用目录
--------------
它是**机械的、确定性的**信号，而且确实是真的：同一个项目通常在同一个
目录下开会话。所以它能立刻把 17 场会话收成几个能一眼扫完的组。

但它**不是内容边界** —— 这一点实测过：
  · 《对话成书》横跨两场会话（`5b6f289d` + `f96a5117`），但它们不在同一目录
  · `Lenovo` 家目录下混着好几件互不相干的事（聊书、查文件消失、临时问个事）
  · `D:/Myprojects` 下的 `create-wechat-miniprogram` 其实是小程序主题，不在小程序目录里

所以这是**临时分组**：先把书架立起来，让你能切会话；
M5 会用 AI 读概要把这些**打散重组**，那时才是真的按「话题」分书。

顺带说明一个原则：**分组的依据（目录）和标题的来源（来源自己生成的
`ai-title`）都是捡来的，没有重跑一遍 AI。** 能捡现成的就不重算。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..i18n import tr
from ..model import SourceSession


def display_name(cwd: str, lang: str = "zh") -> str:
    """把一个工作目录变成一个能看的组名。

    主目录特殊对待 —— 它不是一个"项目"，而是"没归到任何项目里的东西"。
    组名要跟界面语言走，所以这里走 ``i18n.tr("home.group")``。
    """
    if not cwd:
        return "（没有目录信息）"

    p = Path(cwd)
    try:
        if p == Path.home():
            return tr(lang, "home.group")
    except OSError:
        pass
    return p.name or cwd


@dataclass
class ShelfBook:
    """书架上的一本书 —— 目前就是一场会话。"""

    session_id: str
    title: str
    started_at: str
    chars: int          # 正文字数
    turns: int          # 真人说了几句


@dataclass
class ShelfGroup:
    """一组书。目前一组 = 一个工作目录。"""

    name: str
    cwd: str
    books: list[ShelfBook] = field(default_factory=list)

    @property
    def latest(self) -> str:
        return max((b.started_at for b in self.books), default="")


@dataclass
class Shelf:
    groups: list[ShelfGroup] = field(default_factory=list)
    total: int = 0


def build(sessions: list[SourceSession], lang: str = "zh") -> Shelf:
    """把会话摆成书架。``lang`` 只影响主目录那个组名。"""
    buckets: dict[str, ShelfGroup] = {}

    for s in sessions:
        cwd = s.cwd or ""
        g = buckets.get(cwd)
        if g is None:
            g = buckets[cwd] = ShelfGroup(name=display_name(cwd, lang), cwd=cwd)

        g.books.append(ShelfBook(
            session_id=s.session_id,
            title=s.title or "（无标题）",
            started_at=s.started_at,
            chars=s.char_count,
            turns=s.human_turns,
        ))

    groups = list(buckets.values())

    # 组内：新会话在前
    for g in groups:
        g.books.sort(key=lambda b: b.started_at, reverse=True)

    # 组间：最近有活动的在前。这样你常去的地方总在最上面。
    groups.sort(key=lambda g: g.latest, reverse=True)

    return Shelf(groups=groups, total=len(sessions))
