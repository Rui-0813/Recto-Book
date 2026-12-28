"""Claude Code 会话的本地存档。

为什么需要这一层
----------------
Recto 的 Claude Code 书是**实时引用** ``~/.claude/projects`` 的：源 JSONL
一旦被删，书就只剩标题和批注，正文没了。Claude Code 默认只保留 30 天
（``cleanupPeriodDays``），2026-11-29 就发生过一次真实事故：一批早期的
书整本消失。

这里把会话复制进 Recto 自己的书库（``library/claude-backups/``），并让
来源适配器在源文件缺失时回退到存档。复制是增量的：按 ``(mtime_ns, size)``
判断，启动时只补新文件/改动过的文件。

状态文件 ``library/claude_backup.json``
-------------------------------------
    {
      "configured": false,      # 用户是否明确选过；false 时启动弹窗询问
      "auto_backup": true,      # 默认开启；configured=false 时也按 true 执行
      "last_run": "...",
      "sessions": {"<sid>": {"mtime_ns": ..., "size": ..., "source": "..."}}
    }

``configured=false`` 是「默认状态」：行为上按开启处理，但界面仍要问一次。
用户点过「保持」或「关闭」之后才写 true，之后不再弹窗。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path

from . import overrides, store
from .sources.claude_code import default_root

log = logging.getLogger(__name__)

#: 存档目录和状态文件都放在书库里 —— 和用户数据一起备份、一起迁移。
BACKUP_DIR = "claude-backups"
STATE_NAME = "claude_backup.json"

#: 同一进程里「复制 → 更新状态」必须串行，否则两个入口会互相覆盖状态。
_LOCK = threading.RLock()


def _library(root: Path | str | None) -> Path:
    return Path(root) if root is not None else store.DEFAULT_LIBRARY


def backup_dir(root: Path | str | None = None) -> Path:
    return _library(root) / BACKUP_DIR


def state_path(root: Path | str | None = None) -> Path:
    return _library(root) / STATE_NAME


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _default_state() -> dict:
    return {
        "configured": False,
        "auto_backup": True,
        "last_run": "",
        "sessions": {},
    }


def load_state(root: Path | str | None = None) -> dict:
    """读状态。坏文件/缺字段都退回默认值，绝不让备份拖垮启动。"""
    p = state_path(root)
    raw: dict = {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            raw = data
    except (OSError, ValueError):
        raw = {}
    sessions = raw.get("sessions")
    if not isinstance(sessions, dict):
        sessions = {}
    return {
        "configured": bool(raw.get("configured", False)),
        "auto_backup": bool(raw.get("auto_backup", True)),
        "last_run": str(raw.get("last_run") or ""),
        "sessions": sessions,
    }


def save_state(state: dict, root: Path | str | None = None) -> None:
    """原子写状态（和批注一样 fsync，避免断电留下半个文件）。"""
    with _LOCK:
        store.ensure_library(_library(root))
        store._write_json(state_path(root), state)


def effective_auto(state: dict | None = None) -> bool:
    """实际是否自动备份：默认状态也按开启执行。"""
    return bool((state or load_state()).get("auto_backup", True))


def _live_files(source_root: Path | str | None = None) -> list[Path]:
    root = Path(source_root) if source_root is not None else default_root()
    try:
        return sorted(root.glob("*/*.jsonl"))
    except OSError:
        return []


def _find_live(session_id: str, source_root: Path | str | None = None) -> Path | None:
    root = Path(source_root) if source_root is not None else default_root()
    try:
        for p in root.glob(f"*/{session_id}.jsonl"):
            if p.is_file():
                return p
    except OSError:
        pass
    return None


def _backup_file(session_id: str, root: Path | str | None = None) -> Path:
    return backup_dir(root) / f"{session_id}.jsonl"


def _copy_atomic(src: Path, dst: Path) -> None:
    """复制到临时文件 → fsync → 原子改名。临时文件带 pid，免得撞车。"""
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


def _copy_one(session_id: str, src: Path, state: dict,
              root: Path | str | None) -> bool:
    """复制一个会话并更新内存里的状态；失败返回 False。"""
    dst = _backup_file(session_id, root)
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        st = src.stat()
        _copy_atomic(src, dst)
    except OSError as exc:
        log.warning("备份 Claude 会话失败 %s：%s", src, exc)
        return False
    state["sessions"][session_id] = {
        "mtime_ns": int(st.st_mtime_ns),
        "size": int(st.st_size),
        "source": str(src),
        "backed_up_at": _now(),
    }
    return True


def run_incremental(root: Path | str | None = None, *,
                    source_root: Path | str | None = None,
                    force: bool = False) -> dict:
    """增量备份所有 Claude Code 会话。返回复制/跳过/失败计数。"""
    with _LOCK:
        state = load_state(root)
        backup_dir(root).mkdir(parents=True, exist_ok=True)
        excluded = overrides.backup_excluded_sids(_library(root))
        copied = skipped = failed = 0
        errors: list[str] = []
        for src in _live_files(source_root):
            sid = src.stem
            if sid in excluded:
                continue            # 已永久删除：别再把它复制回来
            try:
                st = src.stat()
            except OSError:
                continue
            old = state["sessions"].get(sid) or {}
            same = (not force
                    and old.get("mtime_ns") == int(st.st_mtime_ns)
                    and old.get("size") == int(st.st_size)
                    and _backup_file(sid, root).is_file())
            if same:
                skipped += 1
                continue
            if _copy_one(sid, src, state, root):
                copied += 1
            else:
                failed += 1
                if len(errors) < 5:
                    errors.append(f"{sid}: {src}")
        state["last_run"] = _now()
        save_state(state, root)
        return {
            "ok": failed == 0,
            "copied": copied,
            "skipped": skipped,
            "failed": failed,
            "backed_up": len(state["sessions"]),
            "errors": errors,
        }


def pin_sessions(session_ids: list[str], root: Path | str | None = None, *,
                 source_root: Path | str | None = None) -> dict:
    """「固定某书」：立刻把指定会话复制进存档，不管自动备份开关。"""
    ids = [str(x) for x in (session_ids or []) if str(x).strip()]
    if not ids:
        return {"ok": False, "copied": 0, "skipped": 0, "missing": []}
    with _LOCK:
        state = load_state(root)
        backup_dir(root).mkdir(parents=True, exist_ok=True)
        copied = skipped = 0
        missing: list[str] = []
        for sid in dict.fromkeys(ids):
            src = _find_live(sid, source_root)
            if src is None:
                if _backup_file(sid, root).is_file():
                    skipped += 1
                else:
                    missing.append(sid)
                continue
            # 固定是用户的明确动作：即使 mtime 没变也刷新一次副本，
            # 这样“固定”之后的状态一定包含当前内容。
            if _copy_one(sid, src, state, root):
                copied += 1
            else:
                missing.append(sid)
        state["last_run"] = _now()
        save_state(state, root)
        return {
            "ok": not missing,
            "copied": copied,
            "skipped": skipped,
            "missing": missing,
            "backed_up": len(state["sessions"]),
        }


def set_auto(auto_backup: bool, root: Path | str | None = None) -> dict:
    """用户明确选择「保持 / 关闭」；之后 configured=True，不再弹窗。"""
    with _LOCK:
        state = load_state(root)
        state["configured"] = True
        state["auto_backup"] = bool(auto_backup)
        save_state(state, root)
    return status(root)


def auto_run(root: Path | str | None = None, *,
             source_root: Path | str | None = None) -> dict:
    """启动时的后台入口：只有实际开启时才跑。"""
    state = load_state(root)
    if not effective_auto(state):
        return {"ok": True, "skipped": True, "reason": "disabled"}
    result = run_incremental(root, source_root=source_root)
    log.info("Claude 会话自动备份：复制 %s / 跳过 %s / 失败 %s",
             result.get("copied"), result.get("skipped"), result.get("failed"))
    return result


def status(root: Path | str | None = None, *,
           source_root: Path | str | None = None) -> dict:
    """给设置面板 / 启动弹窗看的摘要。"""
    state = load_state(root)
    bdir = backup_dir(root)
    files = list(bdir.glob("*.jsonl")) if bdir.is_dir() else []
    total = 0
    for p in files:
        try:
            total += p.stat().st_size
        except OSError:
            pass
    return {
        "configured": bool(state.get("configured")),
        "auto_backup": bool(state.get("auto_backup", True)),
        # 默认状态下行为上也是开启的；前端据此显示“默认开启”。
        "effective": effective_auto(state),
        "last_run": str(state.get("last_run") or ""),
        "backed_up": len(files),
        "bytes": total,
        "backup_dir": str(bdir),
        "claude_dir": str(Path(source_root) if source_root is not None
                          else default_root()),
    }
