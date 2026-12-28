"""数据根与日志 —— 决定「程序装在哪」和「用户数据放哪」。

为什么不能一直用仓库里的 ``library/``
--------------------------------------
开发时 ``python run.py``，源码和书库在同一个目录，改完立刻能跑，很舒服。
但打包成 exe 之后，程序目录在 ``Program Files`` / ``LocalAppData`` 下，
通常**不可写**，而且升级会整目录替换 —— 用户的书不能放在那儿。

所以规则只有一条：**只有 frozen（PyInstaller 打出来的 exe）才切换数据根**。
开发模式照旧用仓库里的 ``library/``，一个字节都不动。

    frozen      %APPDATA%\\ai-chat-book\\library
    development <仓库>/library

程序资源（``web/``、以后的 ``book/builtin/``）跟着 exe 走，是只读的；
用户数据（书、标注、设置、图片、日志）放在数据根，是可写的。两者分开，
升级时只替换程序资源，书库原封不动。

⚠ 这个模块**只依赖标准库，绝不 import store**：store 需要 import 它来计算
默认书库路径，反过来 import 会成环。
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import logging.handlers
import os
import shutil
import sys
import time
import traceback
from pathlib import Path

APP_DIR_NAME = "ai-chat-book"

#: 这些文件里任何一个存在，就说明用户已经有数据，**不是首启**。
#:
#: settings.json / ai_usage.json 也算：它们只会在用户改过设置或真的用过 AI
#: 之后出现，不是安装包能带来的。宁可把老用户误判成老用户，也不能把
#: 老用户误判成首启 —— 后者会让教程抢走他们的书架。
ARTIFACT_FILES = (
    "content.json",
    "structure.json",
    "shelf.json",
    "chapters.json",
    "overrides.json",
    "annotations.json",
    "settings.json",
    "ai_usage.json",
    # 用户点过「更新价目」才会出现；有它说明这台机器已经用过一段时间，
    # 不该再被当成首启去抢开教程。
    "prices.json",
    # 激活过授权码的机器显然已经用过一段时间，同样不是首启。
    "license.json",
)

#: 有内容的子目录同样是「用户已有数据」的证据。
ARTIFACT_DIRS = ("live", "media", "imports")


def is_frozen() -> bool:
    """当前是不是 PyInstaller 打出来的可执行文件。"""
    return bool(getattr(sys, "frozen", False))


def bundle_root() -> Path:
    """程序资源根目录（只读）。

    onedir 模式下 PyInstaller 会把 ``web/`` 解到 ``sys._MEIPASS``；
    取不到时退回 exe 所在目录，至少比仓库路径靠谱。
    """
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _env_path(name: str) -> Path | None:
    """读一个「目录」环境变量；空值当没设。"""
    raw = os.environ.get(name)
    if not raw:
        return None
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    return p


def data_home() -> Path:
    """应用数据总目录。

    优先 ``ACB_HOME``（测试 / 便携模式），其次 macOS 的
    ``~/Library/Application Support``、Windows 的 ``%APPDATA%``，
    最后退回 home 目录（APPDATA 缺失时的兜底）。
    """
    override = _env_path("ACB_HOME")
    if override is not None:
        return override

    if sys.platform == "darwin":
        # 苹果的规矩：用户数据放 Library/Application Support，
        # 不要建 ~/.ai-chat-book 这种点目录（Finder 里看不见，也不合规范）。
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME

    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / APP_DIR_NAME
    return Path.home() / (".%s" % APP_DIR_NAME)


def library_root() -> Path:
    """书库根目录。

    ``ACB_LIBRARY`` 优先级最高，测试和「便携模式」都靠它。注意它覆盖的是
    **整个数据根的使用者**，不只是读取侧：store / overrides / live /
    providers 的默认参数全部从这里取。
    """
    override = _env_path("ACB_LIBRARY")
    if override is not None:
        return override

    if is_frozen():
        return data_home() / "library"
    return bundle_root() / "library"


def has_user_artifacts(root: Path | str) -> bool:
    """目录里有没有用户留下的东西（判断首启用）。

    读不了目录时返回 True —— 保守方向必须是「像老用户」，否则一次权限
    错误就会让教程在别人的书架上跳出来。
    """
    root = Path(root)
    try:
        for name in ARTIFACT_FILES:
            if (root / name).is_file():
                return True
        for name in ARTIFACT_DIRS:
            d = root / name
            if d.is_dir() and any(d.iterdir()):
                return True
    except OSError:
        return True
    return False


#: **在迁移之前**算出来的首启标记。
#:
#: 迁移会把安装目录里的书库复制进数据根；如果事后再算，刚从安装目录
#: 搬进来的老用户会被误判成首启。所以模块 import 时就定下来。
FIRST_RUN = not has_user_artifacts(library_root())

#: 日志文件上限 5 MB，留 3 份历史。用户只会看到最后这些。
_LOG_MAX_BYTES = 5 * 1024 * 1024
_LOG_BACKUP_COUNT = 3
_logging_configured = False


class _LogStream(io.TextIOBase):
    """没有控制台时替代 ``sys.stdout`` / ``sys.stderr``。

    PyInstaller 的 ``console=False`` 下这两个是 ``None``，任何一处
    ``print()`` 或 ``sys.stderr.write()`` 都会抛 ``AttributeError``。
    这里把它们接到 logging，既不会崩，又能在 app.log 里看到。
    """

    def __init__(self, name: str) -> None:
        super().__init__()
        self._name = name
        self._logger = logging.getLogger("acb.%s" % name)

    def write(self, text: str) -> int:  # type: ignore[override]
        for line in str(text).splitlines():
            if line.strip():
                self._logger.info(line)
        return len(text)

    def flush(self) -> None:      # logging 每条 already flush
        return None

    def isatty(self) -> bool:
        return False

    @property
    def encoding(self) -> str:    # type: ignore[override]
        return "utf-8"


def _log_dir() -> Path:
    return data_home() / "logs"


def setup_frozen_logging() -> Path | None:
    """frozen 模式下把日志落到 ``%APPDATA%/ai-chat-book/logs/app.log``。

    开发模式什么都不做：终端里的报错本来就看得见，再写一份只是噪音。
    返回日志文件路径；开发模式或失败时返回 None。

    失败不抛异常 —— 打不开日志目录时程序还得能启动。
    """
    global _logging_configured
    if not is_frozen() or _logging_configured:
        return None

    try:
        log_dir = _log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            log_dir / "app.log",
            maxBytes=_LOG_MAX_BYTES,
            backupCount=_LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
    except OSError:
        return None

    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)

    if sys.stdout is None:
        sys.stdout = _LogStream("stdout")      # type: ignore[assignment]
    if sys.stderr is None:
        sys.stderr = _LogStream("stderr")      # type: ignore[assignment]

    def _excepthook(exc_type, exc, tb):
        logging.getLogger("acb.crash").critical(
            "未捕获异常", exc_info=(exc_type, exc, tb))
        # 终端模式留一份完整回溯；frozen 下 stderr 是 _LogStream，等价于再记一次。
        if sys.stderr is not None:
            traceback.print_exception(exc_type, exc, tb)

    sys.excepthook = _excepthook
    _logging_configured = True

    logging.getLogger("acb.startup").info(
        "启动：frozen=%s 数据根=%s 首启=%s",
        is_frozen(), data_home(), FIRST_RUN)
    return log_dir / "app.log"


# ── 迁移：把安装目录里的旧书库复制进 %APPDATA% ────────────────────────

def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _relative_files(root: Path) -> list[Path]:
    """递归列出文件（相对路径，排序稳定）。不跟随符号链接。"""
    out: list[Path] = []
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in filenames:
            out.append((base / name).relative_to(root))
    return sorted(out)


def _is_empty_dir(path: Path) -> bool:
    try:
        with os.scandir(path) as it:
            return next(it, None) is None
    except OSError:
        return False


def _write_report(report: dict) -> Path | None:
    """迁移报告写进 logs/，出错也不影响迁移本身。"""
    try:
        log_dir = _log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = log_dir / ("migration-%s-%d.json" % (stamp, os.getpid()))
        path.write_text(
            json.dumps(report, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        return path
    except OSError:
        logging.getLogger("acb.migrate").exception("写迁移报告失败")
        return None


def _migration_source() -> Path | None:
    """便携 / 安装目录里可能带一份现成的 ``library/``。

    只在 frozen 下有意义：开发模式的书库就是仓库里的，不需要搬家。
    """
    if not is_frozen():
        return None
    candidate = Path(sys.executable).resolve().parent / "library"
    return candidate if candidate.is_dir() else None


def migrate_library(source: Path | str, target: Path | str) -> dict:
    """把 ``source`` 复制到 ``target``，逐文件校验后再原子改名。

    四条硬规则（每一条都对应一次可能的数据事故）：

    1. **只复制，不移动** —— 源目录原样保留，复制坏了还能重来。
    2. **先写暂存目录，校验通过再改名** —— 绝不让半份书库出现在正式路径上。
    3. **目标非空就跳过** —— 绝不合并、绝不覆盖。哪怕只多一个文件。
    4. **逐文件比对大小 + SHA-256** —— 复制成功不等于内容一致。

    ``target`` 不存在或为空才会动手。返回报告 dict；跳过时 ``ok`` 仍为
    True，但 ``skipped`` 说明原因。
    """
    source = Path(source)
    target = Path(target)
    report: dict = {
        "source": str(source),
        "target": str(target),
        "ok": False,
        "skipped": None,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "files": [],
        "file_count": 0,
        "byte_count": 0,
        "verified": False,
        "error": None,
        "staging": None,
    }
    log = logging.getLogger("acb.migrate")

    if not source.is_dir():
        report.update(ok=True, skipped="源目录不存在，无需迁移")
        return report
    try:
        if target.exists() and source.samefile(target):
            report.update(ok=True, skipped="源和目标相同")
            return report
    except OSError:
        pass

    if target.exists():
        if target.is_file() or not _is_empty_dir(target):
            report.update(ok=True, skipped="目标已有数据，绝不合并或覆盖")
            log.warning("迁移跳过：%s 非空，源 %s 保留", target, source)
            return report

    # 暂存目录带 pid + 时间，避免上次崩溃留下的同名目录被误用。
    staging = target.with_name(
        "%s.migrating-%d-%s" % (target.name, os.getpid(),
                                time.strftime("%Y%m%d%H%M%S")))
    report["staging"] = str(staging)

    try:
        shutil.copytree(source, staging, copy_function=shutil.copy2)
    except OSError as e:
        report["error"] = "复制失败：%s" % e
        log.exception("复制书库失败：%s → %s", source, staging)
        _write_report(report)
        return report

    files: list[dict] = []
    verified = True
    total = 0
    for rel in _relative_files(source):
        src_file = source / rel
        dst_file = staging / rel
        try:
            src_hash = _sha256(src_file)
            dst_hash = _sha256(dst_file) if dst_file.is_file() else None
            src_size = src_file.stat().st_size
            dst_size = dst_file.stat().st_size if dst_file.is_file() else -1
            ok = (dst_hash == src_hash and dst_size == src_size)
        except OSError as e:
            src_size = dst_size = -1
            src_hash = dst_hash = None
            ok = False
            log.exception("校验失败：%s", rel)
            report["error"] = "校验失败：%s (%s)" % (rel, e)
        if not ok:
            verified = False
        total += max(src_size, 0)
        files.append({
            "path": rel.as_posix(),
            "bytes": src_size,
            "sha256": src_hash,
            "copied_sha256": dst_hash,
            "ok": ok,
        })

    report.update(
        files=files,
        file_count=len(files),
        byte_count=total,
        verified=verified,
    )
    if not verified:
        report["error"] = report["error"] or "有文件校验不一致，未启用迁移副本"
        log.error("迁移校验失败，暂存目录保留：%s", staging)
        _write_report(report)
        return report

    try:
        if target.exists():
            target.rmdir()          # 上面确认过是空目录
        os.replace(staging, target)
    except OSError as e:
        report["error"] = "改名失败：%s" % e
        log.exception("迁移暂存目录改名失败：%s", staging)
        _write_report(report)
        return report

    report["ok"] = True
    report_path = _write_report(report)
    log.info("书库迁移完成：%s → %s（%d 个文件，%d 字节）报告：%s",
             source, target, len(files), total, report_path)
    return report


def prepare_data() -> Path:
    """启动时准备好数据根：迁移（仅 frozen）→ 建目录。

    返回书库根目录。迁移失败不会抛异常 —— 用户可以照常启动，只是
    看不到旧数据，日志里有原因。
    """
    target = library_root()
    # 暂存目录是 target 的同级目录，父目录必须先存在，否则 copytree 无处落笔。
    target.parent.mkdir(parents=True, exist_ok=True)
    if is_frozen():
        source = _migration_source()
        if source is not None:
            migrate_library(source, target)
    target.mkdir(parents=True, exist_ok=True)
    return target
