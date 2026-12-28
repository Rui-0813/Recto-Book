"""三个 JSON 文件的读写 —— **物理隔离「可重建的」和「不可重建的」**。

    library/content.json       内容层：导入时生成，不可变
    library/structure.json     结构层：AI 可整体重算，丢了能重建
    library/annotations.json   标注层：**用户数据，永不自动重建**

为什么要拆成三个文件
--------------------
因为它们的**保命程度不一样**。

内容层可以从原始记录重新导入；结构层可以让 AI 重算一遍；
但标注层是你一个一个划出来的 —— 丢了就是真丢了。

放在不同文件里，AI 重排书架时**物理上碰不到标注**。
这比"写代码的时候小心一点"可靠得多。
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, fields
from pathlib import Path

from . import paths
from .errors import UserRuntimeError
from .model import Annotation, Library, SourceSession

#: 默认书库位置：开发模式是仓库里的 library/，frozen 是
#: %APPDATA%\ai-chat-book\library。见 paths.py。
#:
#: 所有模块的默认参数（store / overrides / chapterize / arrange /
#: providers / pricing / layout / media / live）都在 import 时从这里取值，
#: 所以**不要再在 import 之后改它** —— 那会让一部分模块继续写旧数据根，
#: 是这次改动最该避免的失败模式。
DEFAULT_LIBRARY = paths.library_root()

#: 标注的「读 → 合并 → 写」必须串行。
#:
#: 两个标签页（或同一页的两次快速保存）同时提交时，各自基于旧文件
#: 合并再写回，后写的会抹掉先写的新增。2026-10-17 的整批覆盖事故
#: 是同一个模式；锁不能替代“加载集合 = 提交集合”的契约，但能挡住并发。
ANNOTATIONS_LOCK = threading.RLock()


def ensure_library(root: Path | str = DEFAULT_LIBRARY) -> Path:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    return root


def _write_json(path: Path, payload) -> None:
    """原子写：先写临时文件再改名，避免写一半把旧数据毁了。

    临时文件名带**进程号 + 线程号**：两个进程同时写同一个文件时，如果共用
    一个 ``.tmp``，它们会往同一个文件里交错写，改名后落地的就是一段**语法
    坏掉的 JSON**。进程内还有 ANNOTATIONS_LOCK 兜着，进程之间只能靠文件名分开。

    写完必须 ``flush + fsync`` 再改名：只 rename 不落盘的话，断电/蓝屏时
    目录项可能已经指向新文件、内容却还在系统缓存里 —— 文件会变成 0 字节。
    批注是**不可重建**的用户数据，这一下不能省。
    """
    tmp = path.with_suffix(
        path.suffix + ".%d.%d.tmp" % (os.getpid(), threading.get_ident()))
    text = json.dumps(payload, ensure_ascii=False, indent=1)
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(path)
    # 目录项也刷一次（Windows 不支持对目录 fsync，跳过即可）。
    if os.name != "nt":
        try:
            dfd = os.open(path.parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dfd)
        except OSError:
            pass                 # 目录 fsync 只是额外保险，失败不影响本次写入
        finally:
            os.close(dfd)


def _read_json(path: Path, default, strict: bool = False):
    """读 JSON。文件不存在 → ``default``。

    解析失败时：``strict=False`` 退回 ``default``（可重建的数据，坏了大不了
    重算）；``strict=True`` **抛错**（用户数据，绝不能把"读不出来"当成"没有"）。

    为什么 ``strict`` 是必须的
    --------------------------
    2026-10-26 批注第二次丢失时，能解释那条链路只有这一环：文件读失败 →
    静默当成空列表 → 紧接着的保存把「磁盘上原有的」全当成「用户删掉的」，
    一次坏读放大成一次全量丢失。读不出来就明说，宁可不保存。
    """
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        if strict:
            raise UserRuntimeError(
                "store.corrupt",
                f"{path.name} 读不出来（{exc.msg}，第 {exc.lineno} 行）。"
                f"为避免覆盖已有数据，这次没有保存。文件：{path}",
                file=path.name,
                line=exc.lineno,
            ) from exc
        return default


def backup_file(path: Path, keep: int = 50) -> bool:
    """覆盖用户数据之前，先把**旧版本**存一份带时间戳的备份。

    为什么必须做：2026-10-17 发生过一次真实的数据事故 —— 前端把
    "当前这本书的标注"当成全量写回，`annotations.json` 从 2832 字节
    被覆盖成 578 字节，其他书的标注全部丢失，而且**原子写没有留旧版本**。
    原子写只保证"不会写坏"，不保证"写错了还能回去"。

    备份放在 `library/backups/`，只保留最近 `keep` 份（用户数据很小）。

    返回 ``False`` 表示**该备份但没备份成**（目录建不了、读不了、写不了）。
    调用方必须据此决定要不要继续覆盖 —— 批注的保存会直接中止；其他
    可重建的数据可以忽略返回值。原文件本来就不存在时返回 ``True``：
    没有旧版本可备份，不算失败。
    """
    if not path.exists():
        return True
    try:
        old = path.read_text(encoding="utf-8")
    except OSError:
        return False

    bdir = path.parent / "backups"
    try:
        bdir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = bdir / f"{path.stem}-{stamp}{path.suffix}"
    if target.exists():                       # 同一秒内多次保存
        target = bdir / f"{path.stem}-{stamp}-{time.time_ns() % 1_000_000}{path.suffix}"
    try:
        with target.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(old)
            fh.flush()
            os.fsync(fh.fileno())
    except OSError:
        return False

    try:
        old_files = sorted(
            bdir.glob(f"{path.stem}-*{path.suffix}"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for f in old_files[keep:]:
            f.unlink(missing_ok=True)
    except OSError:
        pass
    return True


# ── 内容层 ────────────────────────────────────────────────────────────


def _block_dict(b) -> dict:
    """Block → JSON 字典，**但绝不含 base64 图片数据**。

    图片是二进制资产，落盘在 library/media/ 里，正文只引用 URL。
    构建脚本若在 media.materialize() 之前调用 save_content，
    asdict() 会把几百 KB 的 base64 写进 content.json —— 这里物理挡掉。
    """
    d = asdict(b)
    d.pop("image_data", None)
    d["result_images"] = [
        {k: v for k, v in im.items() if k != "data"}
        for im in (d.get("result_images") or []) if isinstance(im, dict)
    ]
    return d


def save_content(sessions: list[SourceSession], root: Path | str = DEFAULT_LIBRARY) -> Path:
    root = ensure_library(root)
    path = root / "content.json"
    _write_json(path, {
        "sessions": [
            {
                "session_id": s.session_id,
                "title": s.title,
                "cwd": s.cwd,
                "started_at": s.started_at,
                "ended_at": s.ended_at,
                "blocks": [_block_dict(b) for b in s.blocks],
            }
            for s in sessions
        ]
    })
    return path


def load_content(root: Path | str = DEFAULT_LIBRARY) -> list[SourceSession]:
    from .model import Block

    raw = _read_json(Path(root) / "content.json", {"sessions": []})
    out: list[SourceSession] = []
    for s in raw.get("sessions", []):
        blocks = [Block(**b) for b in s.get("blocks", [])]
        out.append(SourceSession(
            session_id=s["session_id"],
            title=s.get("title", ""),
            cwd=s.get("cwd", ""),
            started_at=s.get("started_at", ""),
            ended_at=s.get("ended_at", ""),
            blocks=blocks,
        ))
    return out


# ── 结构层 ────────────────────────────────────────────────────────────


def save_structure(lib: Library, root: Path | str = DEFAULT_LIBRARY) -> Path:
    root = ensure_library(root)
    path = root / "structure.json"
    _write_json(path, asdict(lib))
    return path


def load_structure(root: Path | str = DEFAULT_LIBRARY) -> Library:
    from .model import Book, Section

    raw = _read_json(Path(root) / "structure.json", {"books": [], "unplaced": []})
    books = []
    for b in raw.get("books", []):
        sections = [Section(**sec) for sec in b.get("sections", [])]
        books.append(Book(
            book_id=b["book_id"],
            title=b.get("title", ""),
            session_ids=b.get("session_ids", []),
            sections=sections,
            summary=b.get("summary", ""),
        ))
    return Library(books=books, unplaced=raw.get("unplaced", []))


# ── 标注层 ────────────────────────────────────────────────────────────


def save_annotations(anns: list[Annotation], root: Path | str = DEFAULT_LIBRARY) -> Path:
    with ANNOTATIONS_LOCK:
        root = ensure_library(root)
        path = root / "annotations.json"
        # 覆盖前必须先留下旧版本。备份失败就**不保存** —— 批注是用户数据，
        # 宁可这次保存失败让用户重试，也不能让"写错就回不去"重演。
        if not backup_file(path):
            raise UserRuntimeError(
                "store.backup_failed",
                f"无法备份 {path.name}（备份目录不可写）。"
                f"为避免覆盖后无法恢复，这次没有保存。文件：{path}",
                file=path.name,
            )
        _write_json(path, {"annotations": [asdict(a) for a in anns]})
        return path


#: Annotation 的合法字段。旧文件里可能有已经删掉的字段（AI 批注时代的
#: ``author`` / ``angle``），读的时候按这张表过滤 —— 不能让一段历史数据
#: 把整个标注文件读崩。标注是用户数据，宁可忽略一个陌生字段，也不能丢文件。
_ANN_FIELDS = {f.name for f in fields(Annotation)}


def load_annotations(root: Path | str = DEFAULT_LIBRARY) -> list[Annotation]:
    # strict：批注是用户数据。读不出来时必须报错，**不能**当成空列表 ——
    # 否则调用方（保存路径）会把"读失败"理解成"用户全删了"。
    raw = _read_json(Path(root) / "annotations.json", {"annotations": []},
                     strict=True)
    return [
        Annotation(**{k: v for k, v in a.items() if k in _ANN_FIELDS})
        for a in raw.get("annotations", [])
        if isinstance(a, dict)
    ]


def annotations_version(root: Path | str = DEFAULT_LIBRARY) -> str:
    """标注文件的版本号 —— 用「mtime_ns + 字节数」当乐观锁的令牌。

    为什么不用内容 hash：这是前端每次保存都会带上的值，要便宜。
    mtime_ns 的精度足够区分同一秒内的两次写入；字节数兜住
    「内容改了但大小恰好一样、mtime 又被文件系统截断」的极端情况。

    文件不存在时返回 "0-0" —— 第一次划线也能正常走「版本一致」这条路径。
    """
    p = Path(root) / "annotations.json"
    try:
        st = p.stat()
    except OSError:
        return "0-0"
    return f"{st.st_mtime_ns}-{st.st_size}"
