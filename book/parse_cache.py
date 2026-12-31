"""会话解析结果的磁盘缓存 —— 让冷启动不用把每场会话重新解析一遍。

为什么需要
----------
冷启动要构建书架，就得把 190 场会话全部解析一遍（本机约 5 秒）：
Claude Code / DeepSeek 的文件动辄几十 MB，每次启动都要重新
json.loads / zstd 解压。但两次启动之间绝大多数会话根本没变。

这里把解析好的 ``SourceSession`` 按「来源文件戳」存进一个 pickle 文件：

    library/cache/sessions.pkl   { sid: (stamp, SourceSession) }

· 读：单个文件（本机约 137 MB）反序列化 0.5 秒；逐个文件反而要 3.8 秒
  —— Windows 上每次 open 都要过杀毒软件（约 2 毫秒），190 次就是 0.4 秒，
  大头是零碎磁盘读。
· 写：后台线程防抖 1.5 秒后整包重写（约 0.4 秒），不挡首屏。
· 失效：命中前仍由 ``api.get_session`` 比较来源文件戳；解析代码或版本
  变了，``_rev()`` 不同，整包作废重建。
· 只在默认来源注册表下启用：测试会替换 ``api._source``（内存来源等），
  那些会话不该和真实书库的缓存混在一起。

缓存里的会话**已经过 media.materialize**：image_data 清空、只剩 URL。
如果某场会话的图片目录被整个删了，命中时当作失效、重新解析源文件。
"""

from __future__ import annotations

import os
import pickle
import threading
import time
from pathlib import Path

from . import store

#: 缓存格式版本。改动 pickle 存的东西（形状）时加一。
_SCHEMA = 1

#: 影响 ``read_session`` 输出的模块：任何一个的源码变了，旧缓存就不可信。
_PARSE_MODULES = (
    "model", "media",
    "sources.base", "sources.claude_code", "sources.codex_cli",
    "sources.deepseek_harness", "sources.gemini_cli", "sources.imported",
    "sources.kimi_code", "sources.live", "sources.builtin",
    "sources.registry",
)

#: 防抖：整包重写 137 MB，不该每解析一场会话就写一次。
_SAVE_DELAY = 1.5

_LOCK = threading.RLock()
_DATA: dict | None = None
_LOADED = False
_REV: tuple | None = None
_SAVE_TIMER: threading.Timer | None = None
_SAVING = False
_DIRTY = False
#: 最近一次真正写盘的时间 —— 只给调试/日志看。
LAST_SAVE_AT = 0.0


def _cache_path() -> Path:
    return store.DEFAULT_LIBRARY / "cache" / "sessions.pkl"


def _rev() -> tuple:
    """解析器指纹：版本 + 各解析模块的 (mtime_ns, size)。

    frozen 包里模块是 PYZ 归档、磁盘上没有 .py，stat 失败 —— 退回只认
    ``__version__``（每次发版都会变）。开发模式下改任何一个解析模块都会
    立刻换指纹，不会拿旧对象糊弄自己。
    """
    global _REV
    if _REV is not None:
        return _REV
    import importlib
    from . import __version__

    parts: list = [_SCHEMA, __version__]
    for name in _PARSE_MODULES:
        try:
            mod = importlib.import_module("." + name, "book")
            f = getattr(mod, "__file__", "") or ""
            st = os.stat(f)
            parts.append((name, st.st_mtime_ns, st.st_size))
        except Exception:
            parts.append((name, 0, 0))
    _REV = tuple(parts)
    return _REV


def _ensure_loaded() -> dict:
    global _DATA, _LOADED
    if _LOADED and _DATA is not None:
        return _DATA
    data: dict = {}
    path = _cache_path()
    try:
        with path.open("rb") as fh:
            payload = pickle.load(fh)
        if (isinstance(payload, tuple) and len(payload) == 2
                and payload[0] == _rev() and isinstance(payload[1], dict)):
            data = payload[1]
    except FileNotFoundError:
        data = {}
    except Exception:              # 坏文件 / 版本不匹配 / 类结构变了
        data = {}
    _DATA = data
    _LOADED = True
    return data


def lookup(session_id: str, stamp) -> object | None:
    """戳一致就返回缓存的 SourceSession，否则 ``None``。"""
    from . import media

    with _LOCK:
        data = _ensure_loaded()
        hit = data.get(session_id)
    if not isinstance(hit, tuple) or len(hit) != 2:
        return None
    if hit[0] != stamp:
        return None
    session = hit[1]
    # 图片目录被整个删掉的话，缓存里的 URL 全是坏的 —— 当作失效重新解析，
    # 解析时会把 base64 重新落盘。
    try:
        for b in getattr(session, "blocks", []) or []:
            if getattr(b, "image_url", "") or getattr(b, "result_images", None):
                if not (Path(media.MEDIA_ROOT) / session_id).is_dir():
                    return None
                break
    except OSError:
        return None
    return session


def remember(session_id: str, stamp, session) -> None:
    """记下刚解析出的会话，并安排一次防抖写盘。"""
    global _DIRTY
    with _LOCK:
        data = _ensure_loaded()
        data[session_id] = (stamp, session)
        _DIRTY = True
        _schedule_save()


def prune(known_ids: set[str]) -> None:
    """丢掉来源里已经不存在的会话，免得缓存随时间无限长。"""
    global _DIRTY
    with _LOCK:
        data = _ensure_loaded()
        dead = [sid for sid in data if sid not in known_ids]
        for sid in dead:
            data.pop(sid, None)
        if dead:
            _DIRTY = True
            _schedule_save()


def _schedule_save() -> None:
    global _SAVE_TIMER
    if _SAVE_TIMER is not None:
        _SAVE_TIMER.cancel()
    timer = threading.Timer(_SAVE_DELAY, _save_now)
    timer.daemon = True
    _SAVE_TIMER = timer
    timer.start()


def _save_now() -> None:
    global _SAVING, _DIRTY, LAST_SAVE_AT
    with _LOCK:
        if _SAVING or not _DIRTY or _DATA is None:
            return
        _SAVING = True
        _DIRTY = False
        payload = (_rev(), dict(_DATA))
    tmp = None
    try:
        path = _cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(
            ".%s.%d.%d.tmp" % (path.name, os.getpid(), threading.get_ident()))
        with tmp.open("wb") as fh:
            pickle.dump(payload, fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, path)
        LAST_SAVE_AT = time.time()
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    finally:
        with _LOCK:
            _SAVING = False
