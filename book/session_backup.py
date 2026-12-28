"""Claude Code 之外，其它 AI 来源的会话存档。

为什么需要
----------
Claude Code 有 30 天清理，Recto 已经有 ``claude_backup`` 专门处理它。
但 Codex CLI / Kimi Code / Gemini CLI / DeepSeek Harness 也一样：会话文件
在 ``~/.codex``、``~/.kimi-code``、``~/.gemini``、``~/.dsh`` 里，用户重装
客户端、清缓存、或者客户端自己轮转历史时，书同样会只剩标题和批注。

这一层按**适配器自己列的清单**复制会话文件：

    library/session-backups/<来源名>/<session_id>/<文件名>

和 Claude 的存档分开，是因为每个来源的文件数量/形状不同：Kimi 是
``state.json + wire.jsonl`` 一组，Gemini 是一个 jsonl，DeepSeek 是一个
zstd。适配器在 ``backup_files()`` 里说明哪些文件属于一场会话，源文件
缺失时再从同一目录回退读取。

只备份**会话文件本身**。DeepSeek 的图片是内容寻址的独立附件仓库；
书第一次打开时 Recto 已经把图片落进 ``library/media``，所以这里不再
重复复制整个附件库。

增量判断不额外记状态文件：复制时保留源文件的 mtime，下次比较
``(mtime_ns, size)`` 就知道要不要重拷。状态文件坏了也不会拖垮恢复。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from . import overrides, store
from .sources.codex_cli import CodexSource
from .sources.deepseek_harness import DeepSeekSource
from .sources.gemini_cli import GeminiSource
from .sources.kimi_code import KimiCodeSource

BACKUP_DIR = "session-backups"


def _library(root: Path | str | None) -> Path:
    return Path(root) if root is not None else store.DEFAULT_LIBRARY


def backup_root(root: Path | str | None = None) -> Path:
    return _library(root) / BACKUP_DIR


def default_adapters() -> list:
    """会自带 ``backup_files()`` 的来源。新增来源时加到这里。"""
    return [CodexSource(), KimiCodeSource(), GeminiSource(), DeepSeekSource()]


def _copy_atomic(src: Path, dst: Path) -> None:
    """复制到临时文件 → fsync → 原子改名；临时文件带 pid 免得撞车。"""
    tmp = dst.with_suffix(dst.suffix + f".{os.getpid()}.tmp")
    try:
        with src.open("rb") as r, tmp.open("wb") as w:
            shutil.copyfileobj(r, w, length=1024 * 1024)
            w.flush()
            os.fsync(w.fileno())
        os.replace(tmp, dst)
        try:
            shutil.copystat(src, dst)
        except OSError:
            pass
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _up_to_date(src: Path, dst: Path) -> bool:
    try:
        a = src.stat()
        b = dst.stat()
    except OSError:
        return False
    return (a.st_size == b.st_size
            and int(a.st_mtime_ns) == int(b.st_mtime_ns))


def _copy_one(src: Path, dst: Path, *, force: bool) -> str:
    """返回 ``copied`` / ``skipped`` / ``failed``。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not force and _up_to_date(src, dst):
        return "skipped"
    try:
        _copy_atomic(src, dst)
        return "copied"
    except OSError:
        return "failed"


def _entries(adapter) -> dict[str, list[tuple[str, Path]]]:
    fn = getattr(adapter, "backup_files", None)
    if not callable(fn):
        return {}
    try:
        out = fn()
    except OSError:
        return {}
    return out if isinstance(out, dict) else {}


def run_incremental(root: Path | str | None = None, *,
                    adapters: list | None = None,
                    force: bool = False) -> dict:
    """增量备份所有支持的来源。返回复制/跳过/失败计数。"""
    adapters = adapters if adapters is not None else default_adapters()
    root_dir = backup_root(root)
    root_dir.mkdir(parents=True, exist_ok=True)
    excluded = overrides.backup_excluded_sids(_library(root))
    copied = skipped = failed = 0
    errors: list[str] = []

    for adapter in adapters:
        name = str(getattr(adapter, "name", "source") or "source")
        for sid, files in _entries(adapter).items():
            if sid in excluded:
                continue            # 已永久删除：别再把它复制回来
            dest_dir = root_dir / name / str(sid)
            for rel, src in files:
                state = _copy_one(Path(src), dest_dir / str(rel), force=force)
                if state == "copied":
                    copied += 1
                elif state == "skipped":
                    skipped += 1
                else:
                    failed += 1
                    if len(errors) < 5:
                        errors.append(f"{name}/{sid}: {src}")

    return {
        "ok": failed == 0,
        "copied": copied,
        "skipped": skipped,
        "failed": failed,
        "backed_up": count_sessions(root),
        "errors": errors,
    }


def pin_sessions(session_ids: list[str], root: Path | str | None = None,
                 *, adapters: list | None = None) -> dict:
    """「固定这本书」：立刻备份这些 sid，不管自动备份开关。"""
    ids = [str(x) for x in (session_ids or []) if str(x).strip()]
    if not ids:
        return {"ok": False, "copied": 0, "skipped": 0, "missing": []}
    adapters = adapters if adapters is not None else default_adapters()
    root_dir = backup_root(root)
    root_dir.mkdir(parents=True, exist_ok=True)
    copied = skipped = 0
    missing: list[str] = []

    for sid in dict.fromkeys(ids):
        found = False
        for adapter in adapters:
            files = _entries(adapter).get(sid)
            if not files:
                continue
            found = True
            name = str(getattr(adapter, "name", "source") or "source")
            for rel, src in files:
                state = _copy_one(Path(src), root_dir / name / sid / str(rel),
                                  force=True)
                if state == "copied":
                    copied += 1
                elif state == "skipped":
                    skipped += 1
        if not found:
            missing.append(sid)

    return {"ok": not missing, "copied": copied, "skipped": skipped,
            "missing": missing}


def count_sessions(root: Path | str | None = None) -> int:
    """存档里有多少场会话（每个 sid 一个目录）。"""
    base = backup_root(root)
    if not base.is_dir():
        return 0
    try:
        return sum(1 for source in base.iterdir() if source.is_dir()
                   for sid in source.iterdir() if sid.is_dir())
    except OSError:
        return 0


def status(root: Path | str | None = None) -> dict:
    """给设置面板看的摘要：会话数 + 占用字节。"""
    base = backup_root(root)
    total_files = total_bytes = 0
    if base.is_dir():
        try:
            for p in base.rglob("*"):
                if p.is_file():
                    total_files += 1
                    try:
                        total_bytes += p.stat().st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return {
        "backed_up": count_sessions(root),
        "files": total_files,
        "bytes": total_bytes,
        "backup_dir": str(base),
    }
