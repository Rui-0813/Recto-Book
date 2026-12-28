"""辅导模式的可变状态 —— **不碰 HTTP，也不碰书的内容层**。

为什么单独一个文件
------------------
live 会话的 ``<sid>.jsonl`` 是**只能追加**的：一轮说完就写死，事后不能
改。而学习计划天生要被修订（勾掉一步、重新规划），所以它不能写进正文。

这里把它放在会话旁边：``<sid>.plan.json``。内容层一个字节都不动。

为什么状态要每轮重新注入
------------------------
``chat.HISTORY_MESSAGES = 20``、``HISTORY_CHARS = 30000`` 意味着聊到第 25
轮时，最开始说的「我零基础、想三周学会」已经被截掉了。计划不能指望
历史记住，只能每轮重新塞进系统提示词 —— 这也是本模块存在的理由。

写盘的约定
----------
1. 先写临时文件、fsync，再 ``os.replace`` —— 不会留下半截 JSON；
2. 读写都在同一把进程锁里 —— 「AI 刚生成完计划」和「用户正在勾选」
   不会互相覆盖；
3. 文件坏了就当没有计划（返回 ``None``），不让一本坏文件拖垮整个会话。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from datetime import datetime
from pathlib import Path

from . import store
from .sources.live import check_sid

#: 唯一的辅导模式标记。没有它的一律按普通对话处理。
MODE_TUTOR = "tutor"

#: 开场信息最多保留几条用户消息。
INTAKE_MAX = 3

#: 单条开场信息最多多少字。原话通常很短，这里只是防止粘一整篇文档进来。
INTAKE_CHARS = 2000

#: 一个计划最多几步。模型偶尔会列十几条，超过这个数就不是「一次 20～40
#: 分钟能完成」的计划了。
ITEMS_MAX = 12

#: 任务列表行：允许 0～3 个前导空格，顶层 `- [ ]` / `* [x]` / `+ [ ]`。
_TASK_RE = re.compile(r"^[ \t]{0,3}[-*+][ \t]+\[([ xX])\][ \t]+(.+?)[ \t]*$")

#: 模型常见的步骤前缀，「第 1 步：」「Step 2 -」。注入时会统一编号，
#: 这里先剥掉，避免出现「1. 第 1 步：……」这种重复。
_STEP_PREFIX = re.compile(
    r"^(?:(?:第\s*\d+\s*步|step\s*\d+)\s*[:：.)、\-—]?\s*"
    r"|\d+\s*[.、．:：)）\-—]\s*)", re.IGNORECASE)

#: 判断一段回答像不像「学习计划」。少于 3 条时必须有这些词，避免把
#: 普通的练习清单误当成计划。
_PLAN_WORD = re.compile(r"计划|学习路径|课程安排|roadmap|\bplan\b",
                        re.IGNORECASE)

_lock = threading.RLock()


def _root(root: Path | str | None = None) -> Path:
    """计划文件和 live 会话放在同一层目录。

    默认值和 ``LiveSource`` 保持一致；测试里传临时目录。
    """
    return Path(root) if root else store.DEFAULT_LIBRARY / "live"


def path_of(sid: str, root: Path | str | None = None) -> Path:
    """``<root>/<sid>.plan.json``。sid 必须先过 ``check_sid``。"""
    return _root(root) / f"{check_sid(sid)}.plan.json"


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def empty(mode: str = MODE_TUTOR) -> dict:
    return {
        "version": 1,
        "mode": mode,
        "intake": [],
        "items": [],
        "notes": "",
        "source_block_id": "",
        "updated_at": _now(),
    }


def create(sid: str, *, root: Path | str | None = None,
           mode: str = MODE_TUTOR) -> dict:
    """建一份空计划。已存在就原样返回，**不覆盖**。"""
    with _lock:
        current = read(sid, root=root)
        if current is not None:
            return current
        plan = empty(mode)
        _write(sid, plan, root=root)
        return plan


def read(sid: str, *, root: Path | str | None = None) -> dict | None:
    """读计划；不存在、坏了、或不是辅导模式，一律返回 ``None``。

    坏文件不删除：它可能是用户唯一的学习进度，留给人工排查。
    """
    path = path_of(sid, root)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        plan = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(plan, dict) or plan.get("mode") != MODE_TUTOR:
        return None
    if not isinstance(plan.get("intake"), list):
        plan["intake"] = []
    if not isinstance(plan.get("items"), list):
        plan["items"] = []
    return plan


def exists(sid: str, *, root: Path | str | None = None) -> bool:
    return path_of(sid, root).is_file()


def write(sid: str, plan: dict, *, root: Path | str | None = None) -> dict:
    """整体覆盖写。调用方负责先读、再改、再写（锁在这里面）。"""
    with _lock:
        _write(sid, plan, root=root)
    return plan


def _write(sid: str, plan: dict, *, root: Path | str | None = None) -> None:
    path = path_of(sid, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(plan, ensure_ascii=False, indent=2)

    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                               dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def append_intake(sid: str, text: str, *,
                  root: Path | str | None = None) -> dict | None:
    """把用户最初说的几句话存下来，最多 ``INTAKE_MAX`` 条。

    不做字段解析（goal / level / minutes）：原话比正则可靠。模型每轮
    看到的就是用户自己说的「我零基础，每天 30 分钟」。
    """
    line = " ".join(str(text or "").split())
    if not line:
        return None

    with _lock:
        plan = read(sid, root=root)
        if plan is None:
            return None
        intake = [str(x) for x in (plan.get("intake") or []) if str(x).strip()]
        if len(intake) >= INTAKE_MAX:
            return plan
        intake.append(line[:INTAKE_CHARS])
        plan["intake"] = intake
        plan["updated_at"] = _now()
        _write(sid, plan, root=root)
        return plan


def set_done(sid: str, item_id: str, done: bool, *,
             root: Path | str | None = None) -> dict | None:
    """勾选 / 取消一步，返回更新后的计划。

    找不到会话、计划坏了、或没有这一项时返回 ``None`` —— 调用方据此回滚
    前端那一格复选框，而不是假装保存成功。

    为什么整份重写：``.plan.json`` 本来就是一个可变的小状态文件，条目最多
    十几条；读-改-写比维护「按 id 打补丁」的日志简单得多，也不会出现
    「文件里少写一个字段」的半截状态。
    """
    want = str(item_id or "").strip()
    if not want:
        return None
    with _lock:
        plan = read(sid, root=root)
        if plan is None:
            return None
        for item in plan.get("items") or []:
            if str(item.get("id")) == want:
                item["done"] = bool(done)
                plan["updated_at"] = _now()
                _write(sid, plan, root=root)
                return plan
        return None


def sync_done(sid: str, items: list[dict], *,
              root: Path | str | None = None) -> dict | None:
    """把回答里复述的任务列表勾选状态并回计划。

    模型每轮会看到注入的当前计划；讲完一步时，提示词要求它在回答末尾
    用任务列表复述整份计划（已完成的标 ``[x]``）。这里按**归一化标题**
    只更新**已有**条目的 ``done``：

    · 不新增条目、不改标题、不改顺序 —— 那是 ``replan`` 的职责；
    · 一个标题都没匹配上时原样返回，防止模型随手写的练习清单把计划改坏；
    · **只勾上、不取消**：取消勾选是用户的动作。模型复述里漏写一个
      ``[x]`` 不该把用户手动勾好的进度抹掉；
    · 返回更新后的计划（没有变化时也是同一份）。

    没有计划的会话返回 ``None``。
    """
    by_title = {}
    with _lock:
        plan = read(sid, root=root)
        if plan is None:
            return None
        for item in plan.get("items") or []:
            if not isinstance(item, dict):
                continue
            key = _norm_title(item.get("title"))
            if key:
                by_title[key] = item

        matched = 0
        changed = False
        for it in items or []:
            if not isinstance(it, dict):
                continue
            key = _norm_title(it.get("title"))
            old = by_title.get(key) if key else None
            if old is None:
                continue
            matched += 1
            # 只处理「模型说这步完成了」；没写 [x] 的保持原状。
            if it.get("done") and not old.get("done"):
                old["done"] = True
                changed = True

        if not matched or not changed:
            return plan
        plan["updated_at"] = _now()
        _write(sid, plan, root=root)
        return plan


def _norm_title(text: str) -> str:
    """比较标题用的归一化：去掉空白、标点和下划线，大小写不敏感。

    模型重新规划时几乎不会一字不差地重复旧标题 ——「条件与循环：写一个
    猜数字」下一版可能变成「条件与循环（猜数字）」。保留标点做精确匹配，
    用户勾过的进度就会白丢。
    """
    return re.sub(r"[\s\W_]+", "", str(text or "")).lower()


def merge(old_items: list[dict], new_items: list[dict]) -> list[dict]:
    """重新规划时，按归一化标题把 ``done`` 从旧计划继承到新计划。

    · 新计划里匹配上的步骤保留新标题，继承旧勾选；
    · 匹配不上的旧步骤追加在末尾（最多 ``ITEMS_MAX`` 条）—— 模型可能
      只是把某一步换了名字，直接抹掉会让人觉得进度没了；
    · 不修改入参，返回一份新列表。
    """
    old = [it for it in (old_items or []) if isinstance(it, dict)]
    matchable: dict[str, dict] = {}
    for it in old:
        key = _norm_title(it.get("title"))
        if key:
            matchable.setdefault(key, it)

    merged: list[dict] = []
    used: set[str] = set()
    for n, it in enumerate(new_items or []):
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        key = _norm_title(title)
        prev = matchable.get(key)
        if prev is not None:
            used.add(key)
        merged.append({
            "id": str(it.get("id") or f"p{len(merged) + 1}"),
            "title": title[:240],
            "done": bool(it.get("done")) or bool(prev and prev.get("done")),
        })
        if len(merged) >= ITEMS_MAX:
            return merged

    for it in old:
        if len(merged) >= ITEMS_MAX:
            break
        key = _norm_title(it.get("title"))
        if not key or key in used:
            continue
        used.add(key)
        merged.append({
            "id": f"p{len(merged) + 1}",
            "title": str(it.get("title") or "")[:240],
            "done": bool(it.get("done")),
        })
    return merged


def delete(sid: str, *, root: Path | str | None = None) -> bool:
    """删掉计划文件。返回是否真的删了。

    内容层（``.jsonl``）不在这里处理：删书是 layout 层的事，计划只是跟着
    走。文件本来就不存在时也当作成功（幂等）。
    """
    with _lock:
        try:
            path_of(sid, root).unlink()
        except FileNotFoundError:
            return False
        return True


def parse_items(text: str, *, require_plan_word: bool = True) -> list[dict]:
    """从一段回答里提取顶层任务列表，返回 ``[{id,title,done}]``。

    ``- [ ] 第 1 步：……`` → ``{"id": "p1", "title": "……", "done": False}``

    少于 2 条不算计划；只有 2 条时还要求正文里出现「计划 / plan」之类的
    词，避免把一道题的两个小问当成学习计划。

    ``require_plan_word=False`` 用于「同步已有计划」：那里会用标题和
    现有条目逐一匹配，本身就是一道校验，不需要再靠关键词猜。
    """
    items: list[dict] = []
    for line in str(text or "").splitlines():
        m = _TASK_RE.match(line)
        if not m:
            continue
        title = m.group(2).strip()
        # 模型常把整步写成粗体：`**第 2 步**：……`。先拆掉外层粗体，
        # 再剥步骤前缀，否则前缀匹配不到。
        title = re.sub(r"^\*\*(.+?)\*\*\s*", r"\1", title).strip()
        title = _STEP_PREFIX.sub("", title).strip()
        title = title.strip("*_` ").strip()
        if not title:
            continue
        items.append({
            "id": f"p{len(items) + 1}",
            "title": title[:240],
            "done": m.group(1).lower() == "x",
        })
        if len(items) >= ITEMS_MAX:
            break

    if len(items) < 2:
        return []
    if (require_plan_word and len(items) < 3
            and not _PLAN_WORD.search(str(text or ""))):
        return []
    return items


def set_items(sid: str, items: list[dict], *,
              source_block_id: str = "",
              root: Path | str | None = None,
              replace: bool = False) -> dict | None:
    """写入学习计划。

    ``replace=False`` 时**只在还没有计划时**写入 —— 第一版用它防止
    一道练习题的清单覆盖真正的学习计划。重新规划（阶段 3）会传 True。
    """
    clean: list[dict] = []
    for it in (items or [])[:ITEMS_MAX]:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        clean.append({
            "id": str(it.get("id") or f"p{len(clean) + 1}"),
            "title": title[:240],
            "done": bool(it.get("done")),
        })
    if len(clean) < 2:
        return None

    with _lock:
        plan = read(sid, root=root)
        if plan is None:
            return None
        if plan.get("items") and not replace:
            return plan
        plan["items"] = clean
        plan["source_block_id"] = str(source_block_id or "")
        plan["updated_at"] = _now()
        _write(sid, plan, root=root)
        return plan


def replan(sid: str, new_items: list[dict], *,
           source_block_id: str = "",
           root: Path | str | None = None) -> dict | None:
    """重新规划：把 ``new_items`` 合进当前计划，**保留已勾选进度**。

    为什么单独一个函数
    ------------------
    ``merge()`` 要先读旧计划，``set_items()`` 再写新计划。这两步之间如果
    用户在另一个标签页勾了一下，后写的会把那次勾选覆盖掉。把它们放进
    同一把 ``RLock``（``RLock`` 可重入，``set_items`` 内部还会再加一次锁）
    才能保证「读旧 → 合并 → 写新」是一个原子操作。

    返回合并后的计划；会话没有计划时返回 ``None``。
    """
    with _lock:
        plan = read(sid, root=root)
        if plan is None:
            return None
        merged = merge(plan.get("items") or [], new_items)
        return set_items(sid, merged, source_block_id=source_block_id,
                         root=root, replace=True)
