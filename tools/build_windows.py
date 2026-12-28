"""打 Windows 目录版：清理 → 版本信息 → PyInstaller → 校验 → portable zip。

为什么构建脚本要自己做校验
--------------------------
PyInstaller 的失败方式很"安静"：少一个 datas 目录照样出包，运行时才
``FileNotFoundError``；多打进一个 ``library/`` 也没人拦。用户装上才发现。
所以这里在打包之后逐项检查**必须有**和**绝不能有**的东西。

    D:\\Myapps\\Python.3.14.6\\python.exe tools\\build_windows.py
    ... tools\\build_windows.py --no-zip     # 只要目录版，不打压缩包
    ... tools\\build_windows.py --keep       # 不清理，增量构建（调试用）

签名（可选，证书装进 Windows 证书库后）：
    ... tools\\build_windows.py --installer --sign-thumbprint <SHA1>
    ... tools\\build_windows.py --installer --sign-pfx cert.pfx --sign-allow-untrusted

    **顺序很重要**：app exe 必须在 Inno 打包前签（安装包里装的是它），
    安装包本身在 ISCC 之后签；portable zip 在签名之后压，才会带上签好的 exe。

产物：
    dist\\ai-chat-book\\ai-chat-book.exe
    dist\\Recto-<版本>-portable.zip
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
APP = DIST / "ai-chat-book"
WORK = ROOT / "build" / "pyinstaller"
VERSION_FILE = ROOT / "build" / "version_info.txt"
SPEC = ROOT / "ai-chat-book.spec"

#: 包内**必须**有的文件。路径相对于 ``dist/ai-chat-book``；PyInstaller 6
#: 的 onedir 把 datas 放在 ``_internal`` 下（``sys._MEIPASS`` 指的就是它）。
REQUIRED = (
    "ai-chat-book.exe",
    "_internal/web/index.html",
    "_internal/web/icon.ico",
    "_internal/web/js/main.js",
    "_internal/web/js/settings.js",
    # 交互组件运行时。缺了它导入的 ChatGPT 组件会退回源码显示。
    "_internal/web/js/genui.js",
    "_internal/web/locales/zh.json",
    "_internal/web/locales/en.json",
    "_internal/web/vendor/katex/katex.min.js",
    # 富输出：Mermaid 图表。缺了它回答里的流程图/图表会退化成原始代码。
    "_internal/web/vendor/mermaid/mermaid.min.js",
    "_internal/web/tutorial/en/03-import.png",
    # 第 11 章新增的两张图，缺了就是破图。
    "_internal/web/tutorial/11-import-image.png",
    "_internal/web/tutorial/en/11-import-quiz.png",
    "_internal/book/builtin/tutorial.json",
    "_internal/book/builtin/tutorial.en.json",
    # PDF 引擎的 DLL。hooks-contrib 用 collect_dynamic_libs 收集，
    # 落在 _internal/pypdfium2_raw/ 下；缺了它发 PDF 会报
    # live.file_pdf_unsupported —— 所以必须在打包阶段就拦住。
    "_internal/pypdfium2_raw/pdfium.dll",
)

#: 包内**绝不能**出现的东西（用户数据、开发用文件、源码树）。
FORBIDDEN_NAMES = ("library", "tests", "tools", ".git", "_samples")


def read_version() -> str:
    sys.path.insert(0, str(ROOT))
    from book import __version__
    return __version__


def version_quad(version: str) -> tuple[int, int, int, int]:
    """``0.1.0`` → ``(0, 1, 0, 0)``。Windows 版本资源要求四段。"""
    nums = [int(x) for x in re.findall(r"\d+", version)][:4]
    nums += [0] * (4 - len(nums))
    return tuple(nums)  # type: ignore[return-value]


def write_version_info(version: str) -> None:
    """生成 PyInstaller 的 ``version=`` 文件。

    元数据用英文：版本资源是给 SmartScreen / 文件属性看的，
    非 ASCII 在部分工具里会显示成乱码。产品英文名已定为 Recto；
    中文界面名另议（暂未替换中文文案）。
    """
    a, b, c, d = version_quad(version)
    VERSION_FILE.parent.mkdir(parents=True, exist_ok=True)
    VERSION_FILE.write_text(f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers=({a}, {b}, {c}, {d}),
    prodvers=({a}, {b}, {c}, {d}),
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable('040904B0', [
        StringStruct('FileDescription', 'Recto'),
        StringStruct('FileVersion', '{a}.{b}.{c}.{d}'),
        StringStruct('InternalName', 'ai-chat-book'),
        StringStruct('OriginalFilename', 'ai-chat-book.exe'),
        StringStruct('ProductName', 'Recto'),
        StringStruct('ProductVersion', '{a}.{b}.{c}.{d}')
      ])
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
""", encoding="utf-8")


def clean() -> None:
    for path in (WORK, APP):
        if path.exists():
            print(f"清理 {path}")
            shutil.rmtree(path, ignore_errors=True)


def run_pyinstaller() -> None:
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--workpath", str(WORK),
        "--distpath", str(DIST),
        str(SPEC),
    ]
    print("$ " + " ".join(cmd))
    subprocess.run(cmd, cwd=ROOT, check=True)


def verify() -> bool:
    print("\n== 校验产物 ==")
    problems: list[str] = []

    if not APP.is_dir():
        print(f"[FAIL] 没有产物目录：{APP}")
        return False

    for rel in REQUIRED:
        ok = (APP / rel).is_file()
        print(f"[{'  OK  ' if ok else ' FAIL '}] {rel}")
        if not ok:
            problems.append(f"缺少 {rel}")

    for name in FORBIDDEN_NAMES:
        for base in (APP, APP / "_internal"):
            hit = base / name
            if hit.exists():
                problems.append(f"不应包含 {hit.relative_to(APP)}")

    # 源码不该进包：PyInstaller 只带 .pyc（打进 exe/pyz），datas 里也
    # 只有 web/ 和 book/builtin/。出现 .py 说明 datas 写错了。
    stray = [p for p in APP.rglob("*.py") if p.is_file()]
    if stray:
        problems.append(f"包内出现 {len(stray)} 个 .py 源文件（例如 "
                        f"{stray[0].relative_to(APP)}）")

    if problems:
        print("\n校验失败：")
        for msg in problems:
            print("  ✗ " + msg)
        return False
    print("\n校验通过。")
    return True


def dir_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def make_zip(version: str) -> Path:
    """目录版压成 portable zip：解压即用，不写注册表。

    压缩包内顶层目录用产品名 ``Recto/``：解压后不会把几十个文件撒到
    下载目录里，也不要求用户认识内部的 ai-chat-book.exe 文件名。
    """
    out = DIST / f"Recto-{version}-portable.zip"
    if out.exists():
        out.unlink()
    print(f"\n打 portable zip：{out.name}")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(APP.rglob("*")):
            if f.is_file():
                z.write(f, Path("Recto") / f.relative_to(APP))
    return out


def find_iscc() -> Path | None:
    """找 Inno Setup 的命令行编译器。

    顺序：``ISCC`` 环境变量 → PATH → 两个常见安装位置。winget 的
    per-user 安装会落在 ``%LOCALAPPDATA%\\Programs\\Inno Setup 6``。
    """
    env = os.environ.get("ISCC")
    if env and Path(env).is_file():
        return Path(env)
    for name in ("ISCC", "iscc"):
        hit = shutil.which(name)
        if hit:
            return Path(hit)
    candidates = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "Programs" / "Inno Setup 6" / "ISCC.exe")
    candidates += [
        Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
        Path(r"C:\Program Files\Inno Setup 6\ISCC.exe"),
    ]
    return next((p for p in candidates if p.is_file()), None)


def build_installer(version: str) -> Path | None:
    iscc = find_iscc()
    if not iscc:
        print("\n没找到 ISCC.exe（Inno Setup）。")
        print("安装：winget install --id JRSoftware.InnoSetup -e --scope user")
        return None
    iss = ROOT / "installer" / "ai-chat-book.iss"
    cmd = [str(iscc), f"/DAppVersion={version}", str(iss)]
    print("\n== 安装包 ==")
    print("$ " + " ".join(cmd))
    subprocess.run(cmd, cwd=ROOT, check=True)
    out = DIST / "installer" / f"Recto-Setup-{version}.exe"
    if not out.is_file():
        print(f"[FAIL] 没找到 {out}")
        return None
    return out


def sign_paths(files: list[Path], args: argparse.Namespace) -> None:
    """调用独立的签名工具；证书参数从命令行透传，密码只走环境变量。"""
    cmd = [sys.executable, str(ROOT / "tools" / "sign_windows.py")]
    if args.sign_thumbprint:
        cmd += ["--thumbprint", args.sign_thumbprint]
    else:
        cmd += ["--pfx", args.sign_pfx,
                "--password-env", args.sign_password_env]
    if args.sign_no_timestamp:
        cmd += ["--no-timestamp"]
    else:
        cmd += ["--timestamp", args.sign_timestamp]
    if args.sign_allow_untrusted:
        cmd += ["--allow-untrusted"]
    cmd += [str(f) for f in files]
    print("\n== 签名 ==")
    print("$ " + " ".join(cmd))
    subprocess.run(cmd, cwd=ROOT, check=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-zip", action="store_true", help="不生成 portable zip")
    ap.add_argument("--keep", action="store_true", help="不清理旧产物")
    ap.add_argument("--installer", action="store_true",
                    help="再用 Inno Setup 打安装包（需要 ISCC.exe）")
    sign = ap.add_mutually_exclusive_group()
    sign.add_argument("--sign-thumbprint", default="",
                      help="证书指纹（证书已装进 Windows 证书库）")
    sign.add_argument("--sign-pfx", default="",
                      help="PFX 证书路径（密码放环境变量）")
    ap.add_argument("--sign-password-env", default="ACB_PFX_PASSWORD",
                    help="存 PFX 密码的环境变量名")
    ap.add_argument("--sign-timestamp", default="http://timestamp.digicert.com",
                    help="时间戳服务器")
    ap.add_argument("--sign-no-timestamp", action="store_true",
                    help="不加时间戳（离线测试）")
    ap.add_argument("--sign-allow-untrusted", action="store_true",
                    help="允许自签名证书（只用于流程测试）")
    args = ap.parse_args()

    signing = bool(args.sign_thumbprint or args.sign_pfx)
    if signing and args.sign_pfx and not os.environ.get(args.sign_password_env):
        print(f"环境变量 {args.sign_password_env} 没有设置（PFX 密码）")
        return 2

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass

    version = read_version()
    print(f"Recto {version}")

    if not args.keep:
        clean()
    write_version_info(version)
    run_pyinstaller()

    if not verify():
        return 1

    # 先签 app exe，再压缩/打安装包 —— 顺序反了，包里装的就是未签名的 exe。
    if signing:
        sign_paths([APP / "ai-chat-book.exe"], args)

    size = dir_size(APP) / (1024 * 1024)
    print(f"\n目录版：{APP}")
    print(f"体积：{size:.1f} MB")

    if not args.no_zip:
        z = make_zip(version)
        print(f"压缩包：{z}（{z.stat().st_size / (1024 * 1024):.1f} MB）")

    if args.installer:
        setup = build_installer(version)
        if setup is None:
            return 1
        if signing:
            # 安装包本身也要签：用户双击的是这个文件，SmartScreen 先看它。
            sign_paths([setup], args)
        print(f"安装包：{setup}（{setup.stat().st_size / (1024 * 1024):.1f} MB）")
    else:
        print("\n未打安装包：加 --installer 走 Inno Setup（installer\\ai-chat-book.iss）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
