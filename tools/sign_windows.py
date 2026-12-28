"""给 Windows 产物做 Authenticode 签名。

为什么要单独一个工具
--------------------
签名必须发生在**两个不同的时刻**：PyInstaller 出 exe 之后、Inno 打包之前
（安装包里装的是这个 exe）；以及 Inno 出安装包之后。放在构建脚本里内联，
测试时不好单独跑；拆出来就能拿任意 exe 验证流程。

证书从哪来
----------
只接受两种来源，**密码只走环境变量**，不出现在命令行或日志里：

    # 证书已装进 Windows 证书库（USB Key / 导入 PFX 后都是这样）
    python tools\\sign_windows.py --thumbprint <SHA1> dist\\...\\ai-chat-book.exe

    # 手里是 PFX（密码放环境变量）
    set ACB_PFX_PASSWORD=...
    python tools\\sign_windows.py --pfx cert.pfx --password-env ACB_PFX_PASSWORD ...

    # 自签名测试：证书不受信任，加 --allow-untrusted 只验证「签名写进去了」
    python tools\\sign_windows.py --thumbprint <SHA1> --no-timestamp --allow-untrusted x.exe

⚠ 自签名**不会**消除 SmartScreen 警告，它只证明签名流程是通的。
   要真正让发布者显示成你的名字，必须买 CA 签发的代码签名证书。

    D:\\Myapps\\Python.3.14.6\\python.exe tools\\sign_windows.py --help
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

#: PowerShell 的 Authenticode 实现。用系统自带的能力，不要求装 Windows SDK。
#: 参数全部走环境变量：路径里有空格/引号也不会被拼接坏，密码也不进命令行。
_PS = r"""
$ErrorActionPreference = 'Stop'
$files = @($env:ACB_SIGN_FILES | ConvertFrom-Json)

if ($env:ACB_SIGN_PFX) {
    $sec = ConvertTo-SecureString $env:ACB_SIGN_PASSWORD -AsPlainText -Force
    $cert = Get-PfxCertificate -FilePath $env:ACB_SIGN_PFX -Password $sec
} else {
    $cert = Get-ChildItem Cert:\CurrentUser\My, Cert:\LocalMachine\My `
        -ErrorAction SilentlyContinue |
        Where-Object { $_.Thumbprint -eq $env:ACB_SIGN_THUMBPRINT } |
        Select-Object -First 1
}
if (-not $cert) {
    Write-Host '[FAIL] code-signing certificate not found'
    exit 2
}
Write-Host "certificate: $($cert.Subject) (expires $($cert.NotAfter.ToString('yyyy-MM-dd')))"

$failed = 0
foreach ($f in $files) {
    $params = @{
        FilePath = $f
        Certificate = $cert
        HashAlgorithm = 'SHA256'
    }
    if ($env:ACB_SIGN_TIMESTAMP) {
        $params.TimestampServer = $env:ACB_SIGN_TIMESTAMP
    }
    try {
        $sig = Set-AuthenticodeSignature @params
    } catch {
        Write-Host "[FAIL] $f -> $($_.Exception.Message)"
        $failed++
        continue
    }

    $signed = $null -ne $sig.SignerCertificate
    $trusted = $sig.Status -eq 'Valid'
    $ok = $signed -and ($trusted -or $env:ACB_SIGN_ALLOW_UNTRUSTED -eq '1')
    if (-not $ok) {
        Write-Host "[FAIL] $f -> $($sig.Status): $($sig.StatusMessage)"
        $failed++
        continue
    }
    $stamp = if ($sig.TimeStamperCertificate) { ' | timestamped' } else { '' }
    $note = if ($trusted) { '' } else { ' | untrusted (self-signed test)' }
    Write-Host "[ OK ] $f -> $($sig.Status)$stamp$note"
}
exit $failed
"""


def _powershell() -> str:
    return shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe"


def sign_files(
    files: list[Path],
    *,
    thumbprint: str = "",
    pfx: str = "",
    password_env: str = "ACB_PFX_PASSWORD",
    timestamp: str = "http://timestamp.digicert.com",
    allow_untrusted: bool = False,
) -> bool:
    """签一批 PE 文件；返回是否全部成功。"""
    env = os.environ.copy()
    env["ACB_SIGN_FILES"] = json.dumps([str(Path(f).resolve()) for f in files])
    env["ACB_SIGN_THUMBPRINT"] = thumbprint
    env["ACB_SIGN_PFX"] = pfx
    env["ACB_SIGN_PASSWORD"] = os.environ.get(password_env, "")
    env["ACB_SIGN_TIMESTAMP"] = timestamp
    env["ACB_SIGN_ALLOW_UNTRUSTED"] = "1" if allow_untrusted else ""

    proc = subprocess.run(
        [_powershell(), "-NoProfile", "-NonInteractive",
         "-ExecutionPolicy", "Bypass", "-Command", _PS],
        env=env,
    )
    return proc.returncode == 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="给 exe/dll 做 Authenticode 签名")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--thumbprint", help="证书指纹（证书已装进 Windows 证书库）")
    src.add_argument("--pfx", help="PFX 文件路径")
    ap.add_argument("--password-env", default="ACB_PFX_PASSWORD",
                    help="存 PFX 密码的环境变量名（默认 ACB_PFX_PASSWORD）")
    ap.add_argument("--timestamp", default="http://timestamp.digicert.com",
                    help="时间戳服务器；传空字符串表示不加时间戳")
    ap.add_argument("--no-timestamp", action="store_true", help="不加时间戳（离线测试）")
    ap.add_argument("--allow-untrusted", action="store_true",
                    help="允许不受信任的证书（只用于自签名流程测试）")
    ap.add_argument("files", nargs="+", help="要签的 exe/dll")
    args = ap.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass

    files = [Path(f) for f in args.files]
    missing = [str(f) for f in files if not f.is_file()]
    if missing:
        print("文件不存在：" + "，".join(missing))
        return 2
    if args.pfx and not Path(args.pfx).is_file():
        print(f"PFX 不存在：{args.pfx}")
        return 2
    if args.pfx and not os.environ.get(args.password_env):
        print(f"环境变量 {args.password_env} 没有设置（PFX 密码）")
        return 2

    stamp = "" if args.no_timestamp else args.timestamp
    print(f"签名 {len(files)} 个文件…")
    ok = sign_files(
        files,
        thumbprint=args.thumbprint or "",
        pfx=args.pfx or "",
        password_env=args.password_env,
        timestamp=stamp,
        allow_untrusted=args.allow_untrusted,
    )
    print("全部签名成功。" if ok else "有文件签名失败。")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
