# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包描述 —— onedir（目录版）+ 无控制台。

为什么是 onedir 而不是 onefile
------------------------------
onefile 每次启动都要把几十 MB 解压到临时目录，首屏慢 1–3 秒，而且杀毒
软件对"C 盘临时目录里冒出来的 python"更敏感。目录版启动快、文件可查，
适合装在 LocalAppData 里的桌面程序。

数据分两类，绝不能混
--------------------
    web/            程序资源（界面、教程截图、KaTeX）→ 跟着 exe 走
    book/builtin/   内置教程 JSON（中英两本）        → 跟着 exe 走
    library/        用户的书、标注、设置             → **不进包**，
                                                      运行时在 %APPDATA%
                                                      （macOS: Application Support）

``library/`` 一旦被打进去，用户会看到"安装包里预装了我的书"；更糟的是
开发机的书库会跟着安装包发给别人。

平台分支
--------
Windows：``dist/ai-chat-book/ai-chat-book.exe``
macOS：  ``dist/Recto.app``（BUNDLE 包一层，图标必须是 .icns，
         由 tools/build_macos.py 从 web/icon.ico 现生成）

用法（不要直接跑这个文件）：
    D:\\Myapps\\Python.3.14.6\\python.exe tools\\build_windows.py
    python3 tools/build_macos.py
"""

import sys
from pathlib import Path

ROOT = Path(SPECPATH)
WEB = ROOT / "web"
BUILTIN = ROOT / "book" / "builtin"
VERSION_FILE = ROOT / "build" / "version_info.txt"

IS_MAC = sys.platform == "darwin"
APP_NAME = "Recto" if IS_MAC else "ai-chat-book"

sys.path.insert(0, str(ROOT))
from book import __version__ as VERSION          # noqa: E402

if IS_MAC:
    _icns = ROOT / "build" / "Recto.icns"
    icon = str(_icns) if _icns.exists() else None
else:
    icon = str(WEB / "icon.ico")

# 整个 web/ 目录（含 locales、tutorial、vendor/katex、vendor/mermaid）原样进包。
datas = [
    (str(WEB), "web"),
    (str(BUILTIN), "book/builtin"),
]

a = Analysis(
    ["run.py"],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    # 都是静态 import，PyInstaller 本来就能跟到；列出来是为了以后有人
    # 改成按需 import 时不至于悄悄少模块。
    hiddenimports=[
        # 启动窗（冻结版才有）用标准库 tkinter；顺手把 ttk 也列上，
        # 免得哪天改成在函数里按需 import 时被漏掉。
        "tkinter",
        "tkinter.ttk",
        "book.startup_window",
        "book.ed25519",
        "book.license",
        # PDF 解析是**惰性 import**（没装时其它文件类型照常可用），
        # 所以必须显式列出来，否则打包时会被悄悄漏掉。
        "pypdfium2",
        "pypdfium2_raw",
        "book.file_text",
        "book.live_files",
        "book.pdf_pages",
        "book.engine",
        "book.engine.cli_claude",
        "book.engine.openai_compat",
        "book.engine.providers",
        "book.sources.builtin",
        "book.sources.claude_code",
        "book.sources.imported",
        "book.sources.live",
        "book.sources.registry",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "unittest",
        "pytest",
        "numpy",
        "pandas",
        "matplotlib",
        "PIL",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,                    # UPX 压缩过的 exe 更容易被误判成病毒
    console=False,                # 双击不弹黑窗口；日志进数据目录/logs
    icon=icon,
    # 版本文件由 tools/build_windows.py 生成；单独跑 spec 时允许缺省。
    # macOS 不读这个参数（版本号走 info_plist）。
    version=str(VERSION_FILE) if (not IS_MAC and VERSION_FILE.exists()) else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name=APP_NAME,
)

if IS_MAC:
    # 签名不在这里做：ad-hoc 签名必须落在整个 .app 上，由
    # tools/build_macos.py 打包完成后统一 codesign，否则会被 COLLECT 覆盖。
    app = BUNDLE(
        coll,
        name="Recto.app",
        icon=icon,
        bundle_identifier="com.recto.app",
        version=VERSION,
        info_plist={
            "CFBundleName": "Recto",
            "CFBundleDisplayName": "Recto",
            "CFBundleShortVersionString": VERSION,
            "CFBundleVersion": VERSION,
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
            "LSApplicationCategoryType": "public.app-category.productivity",
            "NSRequiresAquaSystemAppearance": False,
        },
    )
