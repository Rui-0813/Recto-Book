"""把 PyInstaller one-folder 产物打成 MSIX 实验包。

红线（见 docs/msix-store.md）
------------------------------
只写 ``dist-msix/``，**绝不碰 ``dist/``**——那里是已发布的 Inno 产物。
脚本只清空自己建的 ``dist-msix/stage``，不会删别的目录。

用法::

    D:\\Myapps\\Python.3.14.6\\python.exe -X utf8 tools\\build_msix.py

依赖 ``makeappx.exe``（Windows SDK 的 BuildTools，不需要装整个 SDK）。
默认找 ``D:\\Myapps\\_downloads\\msix-buildtools`` 里解出来的那份，也可以用
环境变量 ``ACB_MAKEAPPX`` 或 ``--makeappx`` 指定。

注意：这里打出来的是**未签名**的包，只能用来检查结构。SAC 开启的机器上
自签包也可能装不上（见文档「风险」一节）；真正的验证在 Store 认证之后。
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_MAKEAPPX = Path(
    r"D:\Myapps\_downloads\msix-buildtools\extracted\bin\10.0.28000.0\x64\makeappx.exe"
)

#: Store 里这个值由 Partner Center 分配；本地实验用自签证书时，
#: 这里的 Publisher 必须和证书主题**逐字一致**，否则装不上。
DEFAULT_PUBLISHER = "CN=Recto Dev"
DEFAULT_IDENTITY = "RectoTools.RectoDev"
#: 包内的应用显示名。Store 会拿它和「已保留的应用名称」逐字比对。
DEFAULT_DISPLAY_NAME = "Recto"

MANIFEST = """<?xml version="1.0" encoding="utf-8"?>
<Package
    xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10"
    xmlns:uap="http://schemas.microsoft.com/appx/manifest/uap/windows10"
    xmlns:rescap="http://schemas.microsoft.com/appx/manifest/foundation/windows10/restrictedcapabilities"
    xmlns:desktop7="http://schemas.microsoft.com/appx/manifest/desktop/windows10/7"
    IgnorableNamespaces="uap rescap desktop7">

  <Identity Name="{identity}" Publisher="{publisher}"
            Version="{version}" ProcessorArchitecture="x64" />

  <Properties>
    <DisplayName>{display_name}</DisplayName>
    <PublisherDisplayName>Recto</PublisherDisplayName>
    <Logo>Assets\\StoreLogo.png</Logo>
  </Properties>

  <Dependencies>
    <TargetDeviceFamily Name="Windows.Desktop" MinVersion="10.0.17763.0"
                        MaxVersionTested="10.0.22621.0" />
  </Dependencies>

  <Resources>
    <Resource Language="zh-CN" />
    <Resource Language="en-US" />
  </Resources>

  <Applications>
    <Application Id="App" Executable="ai-chat-book.exe"
                 EntryPoint="Windows.FullTrustApplication">
      <uap:VisualElements
          DisplayName="{display_name}"
          Description="Turn AI conversations into a book you can browse, mark and search."
          BackgroundColor="transparent"
          Square150x150Logo="Assets\\Square150x150Logo.png"
          Square44x44Logo="Assets\\Square44x44Logo.png" />
      <!-- 安装时由系统在用户桌面创建快捷方式、卸载时移除。
           只认 Windows 11（schema 最低 build 19645）；Win10 靠 IgnorableNamespaces
           忽略整段声明（不会创建快捷方式）。File 只能是 $(Desktop)/(Programs)/
           (Common Programs) 下的 .lnk；包内不用放 .lnk。 -->
      <Extensions>
        <desktop7:Extension Category="windows.shortcut">
          <desktop7:Shortcut
              File="$(Desktop)\\Recto Book.lnk"
              Icon="ai-chat-book.exe"
              Description="Recto Book" />
        </desktop7:Extension>
      </Extensions>
    </Application>
  </Applications>

  <Capabilities>
    <rescap:Capability Name="runFullTrust" />
  </Capabilities>
</Package>
"""


def app_version() -> str:
    text = (ROOT / "book" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not match:
        raise SystemExit("读不到 book/__init__.py 里的 __version__")
    parts = (match.group(1).split(".") + ["0", "0", "0"])[:4]
    return ".".join(str(int(p)) if p.isdigit() else "0" for p in parts)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="把 one-folder 产物打成 MSIX 实验包")
    ap.add_argument("--source", default=str(ROOT / "dist" / "ai-chat-book"),
                    help="PyInstaller 目录（默认 %(default)s）")
    ap.add_argument("--out", default=str(ROOT / "dist-msix"),
                    help="输出目录（默认 %(default)s）")
    ap.add_argument("--makeappx", default=str(DEFAULT_MAKEAPPX))
    ap.add_argument("--publisher", default=DEFAULT_PUBLISHER)
    ap.add_argument("--identity", default=DEFAULT_IDENTITY)
    #: 必须与 Partner Center「应用名称」里**已保留**的名字逐字一致，
    #: 否则上传时报 "uses a display name that you have not reserved"。
    ap.add_argument("--display-name", default=DEFAULT_DISPLAY_NAME,
                    help="包内应用显示名（须已在 Partner Center 保留）")
    args = ap.parse_args(argv)

    # 默认值是**本地实验身份**，上传商店会被四个校验错误挡回来
    # （包身份 / 包族名 / Publisher / DisplayName 全对不上）。
    # 2026-10-26 就打了一个这样的包去传，白跑一轮，所以这里先说清楚。
    if args.identity == DEFAULT_IDENTITY or args.publisher == DEFAULT_PUBLISHER:
        print("[!] 正在使用实验身份（RectoTools.RectoDev / CN=Recto Dev）。")
        print("    这个包**不能上传商店**。上架请用：")
        print('    --identity Recto.Recto-AIChatBook \\')
        print('    --publisher "CN=537D3B5E-D570-4EC3-916F-A92273D8A3C5" \\')
        print('    --display-name "Recto Book"')

    source = Path(args.source).resolve()
    out = Path(args.out).resolve()
    makeappx = Path(args.makeappx)

    if not source.is_dir():
        print(f"[FAIL] 找不到目录版产物：{source}")
        print("       先运行 tools/build_windows.py（只打包、不装 Inno 也可以）")
        return 2
    if out == source or source in out.parents or out in source.parents:
        print("[FAIL] 输出目录和源目录有重叠，拒绝执行（红线：不碰 dist/）")
        return 2
    if not makeappx.is_file():
        print(f"[FAIL] 找不到 makeappx.exe：{makeappx}")
        print("       见 docs/msix-store.md「如何拿到 makeappx」一节")
        return 2

    stage = out / "stage"
    if stage.exists():
        shutil.rmtree(stage)          # 只删自己建的暂存目录
    stage.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, stage)
    print(f"[1/3] 已复制目录版：{source.name} → {stage}")

    assets = ROOT / "installer" / "msix"
    if not assets.is_dir():
        print(f"[FAIL] 缺少 MSIX 图标资源：{assets}")
        return 2
    dest_assets = stage / "Assets"
    dest_assets.mkdir(exist_ok=True)
    for png in assets.glob("*.png"):
        shutil.copy2(png, dest_assets / png.name)

    version = app_version()
    (stage / "AppxManifest.xml").write_text(
        MANIFEST.format(identity=args.identity, publisher=args.publisher,
                        version=version, display_name=args.display_name),
        encoding="utf-8",
    )
    print(f"[2/3] 已写 AppxManifest.xml（版本 {version}，Publisher {args.publisher}）")

    package = out / f"Recto-{version.rsplit('.', 1)[0]}-test.msix"
    if package.exists():
        package.unlink()              # /o 也能覆盖，显式删掉更清楚
    result = subprocess.run(
        [str(makeappx), "pack", "/d", str(stage), "/p", str(package), "/o"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if result.returncode != 0:
        print("[FAIL] MakeAppx 打包失败：")
        print((result.stdout or "") + (result.stderr or ""))
        return 1

    size = package.stat().st_size / (1024 * 1024)
    print(f"[3/3] 已生成：{package}（{size:.1f} MB）")
    print(f"       SHA256 {sha256(package)}")
    print("       这是未签名包，只能检查结构；安装测试见 docs/msix-store.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
