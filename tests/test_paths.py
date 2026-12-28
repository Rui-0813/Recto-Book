"""阶段 1：数据根、首启判断、迁移。

为什么必须在**子进程**里验证
----------------------------
``paths.FIRST_RUN`` 和 ``store.DEFAULT_LIBRARY`` 都是 import 时算一次的
模块级常量（这正是设计要的：import 之后改环境变量不应该改变数据根）。
所以在同一个进程里 import 两次也测不出区别 —— 每次都要新起一个 Python。

迁移测试则相反：直接调 ``migrate_library``，两端都用临时目录，
绝不碰真实书库。

零第三方依赖，直接跑：

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_paths.py
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import paths  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@contextmanager
def home_at(path: Path):
    """把 data_home() 指到临时目录。

    迁移成功会往 ``data_home()/logs`` 写报告 —— 不隔离的话，测试会往
    用户真实的 ``%APPDATA%\\ai-chat-book`` 里留下垃圾。
    """
    old = os.environ.get("ACB_HOME")
    os.environ["ACB_HOME"] = str(path)
    try:
        yield path
    finally:
        if old is None:
            os.environ.pop("ACB_HOME", None)
        else:
            os.environ["ACB_HOME"] = old


def run_snippet(code: str, env_extra: dict[str, str]) -> subprocess.CompletedProcess:
    """在干净的子进程里跑一段代码，环境变量 = 当前环境 + 覆盖项。"""
    env = os.environ.copy()
    env.update(env_extra)
    env["PYTHONPATH"] = str(REPO)
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, encoding="utf-8", env=env,
    )


def test_env_overrides(tmp: Path) -> None:
    lib = tmp / "custom-library"
    home = tmp / "custom-home"
    proc = run_snippet(
        "from book import paths, store\n"
        "print(paths.library_root())\n"
        "print(store.DEFAULT_LIBRARY)\n"
        "print(paths.data_home())\n",
        {"ACB_LIBRARY": str(lib), "ACB_HOME": str(home)},
    )
    check(proc.returncode == 0, "环境变量覆盖时能 import", proc.stderr[-300:])
    lines = proc.stdout.splitlines()
    check(lines[:1] == [str(lib)], "ACB_LIBRARY 优先于一切", repr(lines[:1]))
    check(lines[1:2] == [str(lib)], "store.DEFAULT_LIBRARY 跟随 ACB_LIBRARY")
    check(lines[2:3] == [str(home)], "ACB_HOME 决定数据总目录")


def test_development_mode(tmp: Path) -> None:
    proc = run_snippet(
        "from book import paths, store\n"
        "assert not paths.is_frozen()\n"
        "print(paths.bundle_root())\n"
        "print(paths.library_root())\n"
        "print(store.DEFAULT_LIBRARY)\n",
        {"ACB_LIBRARY": "", "ACB_HOME": ""},
    )
    lines = proc.stdout.splitlines()
    check(proc.returncode == 0, "开发模式 import 正常", proc.stderr[-300:])
    check(lines[:1] == [str(REPO)], "开发模式 bundle_root 是仓库根")
    check(lines[1:2] == [str(REPO / "library")], "开发模式书库仍是仓库 library/")


def test_frozen_resolution(tmp: Path) -> None:
    home = tmp / "appdata"
    proc = run_snippet(
        "import sys\n"
        "sys.frozen = True\n"
        "sys._MEIPASS = %r\n"
        "from book import paths\n"
        "print(paths.is_frozen())\n"
        "print(paths.bundle_root())\n"
        "print(paths.library_root())\n" % str(REPO),
        {"ACB_HOME": str(home), "ACB_LIBRARY": ""},
    )
    lines = proc.stdout.splitlines()
    check(proc.returncode == 0, "frozen 模式 import 正常", proc.stderr[-300:])
    check(lines[0] == "True", "is_frozen 认 sys.frozen")
    check(lines[1] == str(REPO), "bundle_root 用 sys._MEIPASS")
    check(lines[2] == str(home / "library"), "frozen 书库落在 ACB_HOME/library")


def test_has_user_artifacts(tmp: Path) -> None:
    root = tmp / "lib-check"
    root.mkdir()
    check(not paths.has_user_artifacts(root), "空目录 = 首启")

    (root / "media").mkdir()
    check(not paths.has_user_artifacts(root), "空 media/ 不算用户数据")

    (root / "media" / "a.png").write_bytes(b"x")
    check(paths.has_user_artifacts(root), "media/ 里有图 = 老用户")

    for name in paths.ARTIFACT_FILES:
        r = tmp / ("lib-" + name)
        r.mkdir()
        (r / name).write_text("{}", encoding="utf-8")
        check(paths.has_user_artifacts(r), "%s 存在 = 老用户" % name)


def test_migration(tmp: Path) -> None:
    """迁移：复制、校验、源保留、暂存目录清理。"""
    src = tmp / "migrate-src"
    (src / "media" / "sid").mkdir(parents=True)
    (src / "live").mkdir()
    payloads = {
        "content.json": '{"a":1}',
        "annotations.json": "标注" * 500,
        "media/sid/p.png": "PNG-PAYLOAD",
        "live/x.jsonl": '{"role":"human","text":"你好"}\n',
    }
    for rel, text in payloads.items():
        (src / rel).write_text(text, encoding="utf-8")

    target = tmp / "migrate-dst" / "library"
    target.parent.mkdir()
    with home_at(tmp / "fake-appdata"):
        report = paths.migrate_library(src, target)

    check(report["ok"] is True, "迁移成功", str(report.get("error")))
    check(report["verified"] is True, "逐文件校验通过")
    check(report["file_count"] == len(payloads), "文件数一致",
          str(report["file_count"]))
    check(target.is_dir(), "目标目录已就位")
    check(src.is_dir(), "源目录保留（只复制不移动）")
    check(not list(target.parent.glob("library.migrating-*")), "暂存目录已改名")
    check(all((target / rel).read_text(encoding="utf-8") == text
              for rel, text in payloads.items()), "目标文件内容逐字节一致")

    files = {f["path"]: f for f in report["files"]}
    check(files["content.json"]["sha256"] == sha(src / "content.json"),
          "报告里记录源哈希")
    check(files["content.json"]["copied_sha256"] == files["content.json"]["sha256"],
          "报告里记录副本哈希且一致")

    # 第二次启动：目标非空，绝不重复复制/覆盖
    before = {rel: (target / rel).read_bytes() for rel in payloads}
    (target / "content.json").write_text("已被用户改过", encoding="utf-8")
    report2 = paths.migrate_library(src, target)
    check(report2["ok"] is True and report2["skipped"], "目标非空时跳过")
    check((target / "content.json").read_text(encoding="utf-8") == "已被用户改过",
          "目标内容不被覆盖")
    check(before["annotations.json"] == (target / "annotations.json").read_bytes(),
          "其余文件原样保留")


def test_migration_into_empty_existing_dir(tmp: Path) -> None:
    src = tmp / "m-src"
    src.mkdir(parents=True)
    (src / "shelf.json").write_text("{}", encoding="utf-8")
    target = tmp / "m-dst"
    target.mkdir()                       # 已经存在但是空的
    with home_at(tmp / "fake-appdata"):
        report = paths.migrate_library(src, target)
    check(report["ok"] is True, "目标为空目录时仍可迁移", str(report.get("error")))
    check((target / "shelf.json").is_file(), "内容落进目标目录")


def test_first_run_before_migration(tmp: Path) -> None:
    """FIRST_RUN 必须在迁移前算：刚搬进来的老用户不能算首启。"""
    install = tmp / "install"
    (install / "library" / "media").mkdir(parents=True)
    (install / "library" / "content.json").write_text("{}", encoding="utf-8")
    (install / "library" / "media" / "p.png").write_bytes(b"img")
    home = tmp / "fresh-appdata"

    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "sys.frozen = True\n"
        "sys._MEIPASS = %r\n"
        "sys.executable = %r\n"
        "from book import paths\n"
        "print('first_run', paths.FIRST_RUN)\n"
        "print('before', paths.library_root().exists())\n"
        "paths.prepare_data()\n"
        "print('after', paths.library_root().exists())\n"
        "print('content', (paths.library_root() / 'content.json').is_file())\n"
        "print('media', (paths.library_root() / 'media' / 'p.png').is_file())\n"
        "print('first_run_after', paths.FIRST_RUN)\n"
        "print('src_kept', (Path(%r) / 'library' / 'content.json').is_file())\n"
        "print('staging', list(paths.library_root().parent.glob('library.migrating-*')))\n"
    ) % (str(REPO), str(install / "app.exe"), str(install))

    proc = run_snippet(code, {"ACB_HOME": str(home), "ACB_LIBRARY": ""})
    check(proc.returncode == 0, "frozen 启动+迁移不抛异常", proc.stderr[-500:])
    out = dict(line.split(" ", 1) for line in proc.stdout.splitlines() if " " in line)
    check(out.get("first_run") == "True", "迁移前：目标为空 → 首启")
    check(out.get("before") == "False", "迁移前目标目录还不存在")
    check(out.get("content") == "True" and out.get("media") == "True",
          "旧书库已复制进数据根")
    check(out.get("first_run_after") == "True",
          "FIRST_RUN 不因迁移改变（import 时就定下）")
    check(out.get("src_kept") == "True", "安装目录里的源书库保留")
    check(out.get("staging") == "[]", "没有留下暂存目录")


def test_frozen_logging(tmp: Path) -> None:
    """console=False 时 stdout/stderr 是 None，日志重定向必须兜住。"""
    home = tmp / "log-home"
    code = (
        "import sys\n"
        "orig = sys.stdout\n"
        "sys.frozen = True\n"
        "sys._MEIPASS = %r\n"
        "sys.executable = %r\n"
        "sys.stdout = None\n"
        "sys.stderr = None\n"
        "from book import paths\n"
        "log = paths.setup_frozen_logging()\n"
        "print('一条 stdout')\n"
        "sys.stderr.write('一条 stderr\\n')\n"
        "try:\n"
        "    raise ValueError('boom')\n"
        "except ValueError:\n"
        "    sys.excepthook(*sys.exc_info())\n"
        "sys.stdout = orig\n"
        "print('log', log)\n"
        "print('streams', type(sys.stdout).__name__, type(sys.stderr).__name__)\n"
        "print('encoding', sys.stderr.encoding)\n"
    ) % (str(REPO), str(tmp / "app.exe"))
    with home_at(home):
        proc = run_snippet(code, {"ACB_HOME": str(home), "ACB_LIBRARY": ""})
    check(proc.returncode == 0, "frozen 下日志初始化不崩", proc.stderr[-400:])
    log_file = home / "logs" / "app.log"
    check(log_file.is_file(), "app.log 已创建", str(log_file))
    text = log_file.read_text(encoding="utf-8") if log_file.is_file() else ""
    check("一条 stdout" in text, "print 被写进 app.log")
    check("一条 stderr" in text, "stderr.write 被写进 app.log")
    check("boom" in text and "ValueError" in text, "未捕获异常被记录")
    check("启动：" in text, "启动信息被记录")
    check("utf-8" in proc.stdout, "_LogStream.encoding 可用")


def test_report_file(tmp: Path) -> None:
    home = tmp / "report-home"
    with home_at(home):
        src = tmp / "r-src"
        src.mkdir(parents=True)
        (src / "overrides.json").write_text("{}", encoding="utf-8")
        target = tmp / "r-dst"
        target.parent.mkdir(exist_ok=True)
        paths.migrate_library(src, target)
    reports = list((home / "logs").glob("migration-*.json"))
    check(len(reports) == 1, "迁移报告写进 data_home/logs/", str(reports))
    data = json.loads(reports[0].read_text(encoding="utf-8"))
    check(data["ok"] and data["verified"], "报告记录了校验结果")
    check(data["file_count"] == 1, "报告文件数正确")


def main() -> int:
    print("=" * 60)
    with tempfile.TemporaryDirectory(prefix="acb-paths-") as td:
        tmp = Path(td)
        test_env_overrides(tmp)
        test_development_mode(tmp)
        test_frozen_resolution(tmp)
        test_has_user_artifacts(tmp)
        test_migration(tmp / "m1")
        test_migration_into_empty_existing_dir(tmp / "m2")
        test_first_run_before_migration(tmp / "m3")
        test_frozen_logging(tmp / "m4")
        test_report_file(tmp / "m5")
    print("=" * 60)
    if failures:
        print(f"失败 {len(failures)} 项：")
        for name in failures:
            print("  -", name)
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
