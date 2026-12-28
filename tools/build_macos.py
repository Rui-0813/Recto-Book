"""打 macOS 版：icns → PyInstaller → 校验 → ad-hoc 签名 → dmg，可选冒烟。

本机是 Windows，这个脚本只能在 macOS 上跑（CI 的 macos runner 或真机）。

产物：
    dist/Recto.app
    dist/Recto-<版本>.dmg

签名说明：默认 ad-hoc（``codesign -s -``）。ad-hoc 能让 app 在本机正常
启动，但**不能公证**，别人从网上下载后首次打开需要右键 →「打开」，
或者 ``xattr -dr com.apple.quarantine /Applications/Recto.app``。

用法：
    python3 tools/build_macos.py              # 全套
    python3 tools/build_macos.py --smoke      # 打完顺手启一次服务验活
    python3 tools/build_macos.py --no-dmg     # 只出 .app
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "ai-chat-book.spec"
BUILD = ROOT / "build"
DIST = ROOT / "dist"
APP = DIST / "Recto.app"
WORK = BUILD / "pyinstaller-macos"
SMOKE_PORT = "8803"

#: 包里必须有的东西（相对 .app，PyInstaller 6 把 _internal 放在
#: Contents/Frameworks 下，所以这里用 rglob 按文件名找，不写死路径）。
REQUIRED = ("web/index.html", "web/js/main.js", "book/builtin/tutorial.json")
FORBIDDEN = ("library", "tests", "tools", "_samples", ".git")


def sh(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    print("$ " + " ".join(cmd))
    return subprocess.run(cmd, cwd=ROOT, **kw)


def clean() -> None:
    for path in (WORK, DIST / "Recto", APP):
        if path.exists():
            print("清理", path)
            shutil.rmtree(path, ignore_errors=True)


def make_icns() -> Path | None:
    """从 web/icon.png（优先）或 web/icon.ico 生成 build/Recto.icns。

    sips 撑不住时就返回 None，spec 会用默认图标，不影响功能。
    """
    out = BUILD / "Recto.icns"
    sources = [p for p in (ROOT / "web" / "icon.png", ROOT / "web" / "icon.ico")
               if p.is_file()]
    if not sources:
        print("没有图标源，跳过 icns")
        return None
    src = sources[0]
    if out.exists() and out.stat().st_mtime >= src.stat().st_mtime:
        print("复用", out)
        return out

    BUILD.mkdir(parents=True, exist_ok=True)
    png = BUILD / "_icon_src.png"
    r = subprocess.run(["sips", "-s", "format", "png", str(src), "--out", str(png)],
                       capture_output=True)
    if r.returncode != 0 or not png.exists():
        print("sips 读不了图标源，跳过 icns：", r.stderr.decode("utf-8", "replace")[:200])
        return None

    iconset = BUILD / "Recto.iconset"
    if iconset.exists():
        shutil.rmtree(iconset, ignore_errors=True)
    iconset.mkdir(parents=True)
    for size in (16, 32, 128, 256, 512):
        for scale in (1, 2):
            px = size * scale
            name = "icon_%dx%d%s.png" % (size, size, "@2x" if scale == 2 else "")
            subprocess.run(["sips", "-z", str(px), str(px), str(png),
                            "--out", str(iconset / name)], capture_output=True)
    r = subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(out)],
                       capture_output=True)
    if r.returncode != 0 or not out.exists():
        print("iconutil 失败：", r.stderr.decode("utf-8", "replace")[:200])
        return None
    print("生成", out)
    return out


def run_pyinstaller() -> None:
    sh([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--workpath", str(WORK), "--distpath", str(DIST), str(SPEC)], check=True)


def _hits(app: Path, rel: str) -> list[Path]:
    return [p for p in app.rglob(Path(rel).name)
            if p.is_file() and str(p).endswith(rel)]


def verify() -> bool:
    print("\n== 校验产物 ==")
    if not APP.is_dir():
        print("[FAIL] 没有产物：", APP)
        return False
    problems: list[str] = []

    exe = APP / "Contents" / "MacOS" / "Recto"
    print("[%s] Contents/MacOS/Recto" % ("  OK  " if exe.is_file() else " FAIL "))
    if not exe.is_file():
        problems.append("缺可执行文件 Contents/MacOS/Recto")

    for rel in REQUIRED:
        found = bool(_hits(APP, rel))
        print("[%s] %s" % ("  OK  " if found else " FAIL ", rel))
        if not found:
            problems.append("包内找不到 " + rel)

    stray = [p for p in APP.rglob("*.py") if p.is_file()]
    if stray:
        problems.append("包内出现 %d 个 .py 源码（例如 %s）"
                        % (len(stray), stray[0].name))

    for name in FORBIDDEN:
        hit = [p for p in APP.rglob(name) if p.exists()]
        if hit:
            problems.append("不应包含 %s" % name)

    if problems:
        print("\n校验失败：")
        for msg in problems:
            print("  ✗ " + msg)
        return False
    print("\n校验通过。")
    return True


def sign(identity: str = "-") -> None:
    """ad-hoc 或指定证书签名；--deep 让内嵌的 .so/.dylib 一起签。"""
    sh(["codesign", "--force", "--deep", "--sign", identity,
        "--timestamp=none", str(APP)], check=True)
    sh(["codesign", "--verify", "--deep", "--strict", str(APP)], check=True)


def dir_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def make_dmg(version: str) -> Path:
    dmg = DIST / ("Recto-%s.dmg" % version)
    if dmg.exists():
        dmg.unlink()
    sh(["hdiutil", "create", "-volname", "Recto", "-srcfolder", str(APP),
        "-ov", "-format", "UDZO", str(dmg)], check=True)
    print("dmg: %s（%.1f MB）" % (dmg, dmg.stat().st_size / 1048576))
    return dmg


def smoke() -> bool:
    """启一次冻结版，请求 /api/app/status，然后收摊。"""
    print("\n== 冒烟启动 ==")
    exe = APP / "Contents" / "MacOS" / "Recto"
    home = Path(tempfile.mkdtemp(prefix="recto-smoke-"))
    env = dict(os.environ)
    env.update({"ACB_HOME": str(home), "ACB_NO_BROWSER": "1",
                "ACB_NO_WINDOW": "1", "ACB_PORT": SMOKE_PORT})
    log = BUILD / "_smoke_macos.log"
    url = "http://127.0.0.1:%s/api/app/status" % SMOKE_PORT
    with open(log, "w", encoding="utf-8", errors="replace") as fh:
        proc = subprocess.Popen([str(exe)], env=env, stdout=fh,
                                stderr=subprocess.STDOUT)
        ok = False
        for _ in range(60):
            try:
                with urllib.request.urlopen(url, timeout=1) as resp:
                    print("HTTP", resp.status, resp.read().decode("utf-8", "replace")[:200])
                    ok = True
                    break
            except Exception:
                if proc.poll() is not None:
                    break
                time.sleep(0.25)
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
    if not ok:
        print("冒烟失败，日志：", log)
        print(log.read_text(encoding="utf-8", errors="replace")[-1500:])
    return ok


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-dmg", action="store_true", help="只出 .app")
    ap.add_argument("--smoke", action="store_true", help="打完后启一次验活")
    ap.add_argument("--keep", action="store_true", help="不清 work 目录")
    args = ap.parse_args(argv)

    if sys.platform != "darwin":
        print("只能在 macOS 上跑（当前 %s）；Windows 用 tools/build_windows.py"
              % sys.platform)
        return 2

    sys.path.insert(0, str(ROOT))
    from book import __version__ as version

    if not args.keep:
        clean()
    make_icns()
    run_pyinstaller()
    if not verify():
        return 1
    sign()
    if not args.no_dmg:
        make_dmg(version)
    if args.smoke and not smoke():
        return 1
    print("\n完成：%s（%.1f MB）" % (APP, dir_size(APP) / 1048576))
    return 0


if __name__ == "__main__":
    sys.exit(main())
