"""用户对书的「编辑」—— 改名、删除（隐藏）。

为什么要单独一个文件
--------------------
`library/shelf.json` 和 `library/chapters.json` 都是**可以让 AI 重算的缓存**：
重排一次书架、重新分一次章，整个文件就会被覆盖。如果用户的改名直接写进
那两个文件，下一次 AI 重算就全丢了。

所以用户编辑单独存在 `library/overrides.json`，和 `annotations.json` 一样
属于**用户数据，永不自动重建**。AI 重算完之后，这里面的记录再盖回去：

    缓存（可重建） + overrides（用户决定） = 最终看到的内容

删除 = 隐藏
-----------
「删除」在界面上就是消失，但底层只记一个 `hidden: true`。原因：

· 原始对话在 `~/.claude/projects/*.jsonl`，那是 Claude Code 自己的历史，
  书只是它的一个视图，不该去销毁源文件；
· 标注是用户一条条划出来的，不该被「删一个无意义短章」顺带抹掉；
· 记一个标记让以后加「恢复」功能时不用改数据。

数据结构
--------
    {
      "parts":      {"<session_id>": {"title": "自定义名", "hidden": true}},
      "books":      {"<key>": {"title": "自定义书名", "sessions": [...]}},
      "chapters":   {"<session_id>": [{"start_index": 2, "block_id": "…",
                                       "title": "…", "hidden": true}]},
      "composites": {"composite-xxx": {"title": "…", "sessions": [...],
                                       "book_key": "…", "note": "…"}},
      "imported_groups": {"<导入会话 session_id>": "<目标分组 id>"},
      "organize":   {"dimension": "按项目", "allow_new": true}
    }

导入书的归属
------------
`imported_groups` 只记「这本导入书被 AI/用户放进哪个分组」。导入书本身
仍然由文件内容 hash 决定身份，**不写进 `layout`** —— 它是只读视图，
不该被冻进用户结构里。分组不存在时，书自动回落到合成的「导入的对话」。

AI 归置的设置
-------------
`organize.dimension` 是用户第一次归置时定下的**分类轴**（例如「按项目」
「按工作目录」）。下次归置直接沿用它，不再问 —— 换轴只影响以后的归置，
不会批量重排已经分好的组。`allow_new` 决定 AI 能不能自己新建分组；
关掉后没有合适归属的书留在原处。这两项属于用户的决定，所以和改名、
删除一样存在 overrides 里，AI 重算碰不到。

复合书（composites）
--------------------
「把几场会话的章节按时间顺序编成一本」不是复制内容 —— 源会话仍然是源会话，
这里只记**视图定义**：有哪些会话、放进哪个分组。渲染时现场拼接，
块 id 会加上会话前缀，免得不同会话的锚点撞车。

书的 key 由它包含的会话 id 集合算出（见 `canonical`）。AI 重新归置后如果
分组变了，旧 key 就匹配不上，**改名不会误套到另一本书上** —— 宁可丢了
自定义名，也不要张冠李戴。
"""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

from . import store

#: 串行化「读 → 改 → 写」。
#:
#: `run.py` 是 ThreadingHTTPServer，两个请求同时改 overrides 时，
#: 各自 load 一份旧数据、再各自 save，后写的会把先写的整段覆盖。
#: 这是 RLock：save() 自己也会进来，同一个线程重入不会死锁。
WRITE_LOCK = threading.RLock()


def _path(root: Path | str = store.DEFAULT_LIBRARY) -> Path:
    return Path(root) / "overrides.json"


def canonical(session_ids: list[str]) -> str:
    """一本书的稳定 key：它会话集合的指纹。

    用集合而不是顺序 —— 同一本书里的部分调整顺序仍然是同一本书。
    """
    ids = sorted({s for s in (session_ids or []) if isinstance(s, str) and s})
    return hashlib.md5("\n".join(ids).encode("utf-8")).hexdigest()[:12]


def _empty() -> dict:
    return {
        "parts": {},
        "books": {},
        "chapters": {},
        "composites": {},
        # 导入书 → 目标分组。导入书的身份是文件内容 hash，不能写进 layout；
        # 这里只记归属，布局每次按它现算。
        "imported_groups": {},
        # AI 归置沿用的设置：分类轴 + 是否允许 AI 新建分组。
        # dimension 为空 = 还没定过（或用户清空了），下次归置时再问/让 AI 推断。
        "organize": {"dimension": "", "allow_new": True},
        # 新的三级布局（手动）。None = 还没手动编辑过，用 AI/目录布局。
        "layout": None,
        # 被 AI 覆盖过的旧手动布局，归档而不是删除。
        "layout_archive": [],
        # 用户删除的书/分组覆盖的章节区间 —— 从书架和未归置里都排除。
        "hidden_ranges": [],
        # 回收站：删除书籍时保存一份快照，界面上进「已删除」，可恢复或永久删除。
        # 每条记 book（删除前的完整对象）、分组信息和删除时加的 hidden_ranges。
        "trash": [],
        # 永久删除时记下源会话 id：自动备份要跳过它们，否则下次启动
        # 又会把刚删掉的存档重新复制回来。仍被别的可见书引用时不跳过。
        "purged_sessions": [],
    }


def load(root: Path | str = store.DEFAULT_LIBRARY) -> dict:
    p = _path(root)
    data = _empty()
    if not p.exists():
        return data
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return data

    if not isinstance(raw, dict):
        return data
    for key in ("parts", "books", "chapters", "composites"):
        val = raw.get(key)
        if isinstance(val, dict):
            data[key] = val

    # ⚠ 这几个 key 必须在这里显式放行。
    # 少了这一步，load → save 会把它们静默抹掉 —— 不报错，只是下次打开
    # 发现手动布局没了。新增任何顶层字段都要同步这里和 _empty()。
    layout = raw.get("layout")
    if isinstance(layout, dict):
        data["layout"] = layout
    archive = raw.get("layout_archive")
    if isinstance(archive, list):
        data["layout_archive"] = archive
    hidden = raw.get("hidden_ranges")
    if isinstance(hidden, list):
        data["hidden_ranges"] = hidden
    trash = raw.get("trash")
    if isinstance(trash, list):
        data["trash"] = [x for x in trash if isinstance(x, dict)]
    purged = raw.get("purged_sessions")
    if isinstance(purged, list):
        data["purged_sessions"] = [str(x) for x in purged
                                   if isinstance(x, str) and x]
    placements = raw.get("imported_groups")
    if isinstance(placements, dict):
        data["imported_groups"] = {
            str(sid): str(gid) for sid, gid in placements.items()
            if isinstance(sid, str) and isinstance(gid, str) and sid and gid
        }
    org = raw.get("organize")
    if isinstance(org, dict):
        dim = org.get("dimension")
        if isinstance(dim, str):
            # 维度是一句短标签，不是自由长文：折叠空白并截断，
            # 免得有人把整段提示词写进输入框再灌进 AI。
            data["organize"]["dimension"] = " ".join(dim.split())[:60]
        allow = org.get("allow_new")
        if isinstance(allow, bool):
            data["organize"]["allow_new"] = allow
    return data


def save(data: dict, root: Path | str = store.DEFAULT_LIBRARY) -> None:
    """原子写：先写临时文件再改名，和 store 里的其他写入保持一致。"""
    with WRITE_LOCK:
        root = store.ensure_library(root)
        p = _path(root)
        store.backup_file(p)          # 改名/删除也是用户数据，覆盖前留一份
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(p)


def mtime(root: Path | str = store.DEFAULT_LIBRARY) -> float:
    p = _path(root)
    return p.stat().st_mtime if p.exists() else 0.0


def backup_excluded_sids(root: Path | str = store.DEFAULT_LIBRARY) -> set[str]:
    """自动备份要跳过的会话：已永久删除、且没有被别的可见书引用。

    永久删除会删存档；如果源会话还在，下一次自动备份会把文件又复制回来。
    所以记一份 purged 名单。但同一场会话可能被拆进别的书 —— 那些书还
    可见时必须继续备份，不能因为另一本书被永久删了就停掉。
    """
    data = load(root)
    purged = set(data.get("purged_sessions") or [])
    if not purged:
        return set()
    used: set[str] = set()
    for group in (data.get("layout") or {}).get("groups") or []:
        if group.get("hidden"):
            continue
        for book in group.get("books") or []:
            if book.get("hidden"):
                continue
            for seg in book.get("segments") or []:
                sid = str(seg.get("session_id") or "")
                if sid:
                    used.add(sid)
    return purged - used
