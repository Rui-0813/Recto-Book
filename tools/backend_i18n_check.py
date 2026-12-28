"""后端错误的双语文案体检 —— 前端 i18n_check 查不到的那一半。

`tools/i18n_check.py` 只扫 `web/`：它保证界面里没有硬编码中文，却看不见
**后端发回来的错误句**。后端的约定是「中文兜底句 + 稳定错误码 + 参数」
（见 `book/errors.py`）：前端拿 `code` 去 `locales/*.json` 里找
`err.<code>`。所以只要后端新增了一个码、却忘了加翻译，英文界面就会
悄悄退回中文 —— 而且现有检查一条都报不出来。

这个脚本补上那一半，检查三件事：

  1. `book/` 与 `run.py` 里出现的每个错误码，中英字典都有 `err.<code>`；
  2. `en.json` 里所有 `err.*` 的值**不含中文**（漏翻最典型的形态）；
  3. 中英字典的 `err.*` 键集合一致。

另外把「带中文、却没有 code 的错误载荷」列成提示 —— 静态分析认不准
多行写法，所以只提醒不判失败。

    D:\\Myapps\\Python.3.14.6\\python.exe tools\\backend_i18n_check.py
    D:\\Myapps\\Python.3.14.6\\python.exe tools\\backend_i18n_check.py --list
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCALES = ROOT / "web" / "locales"

CJK = re.compile(r"[\u4e00-\u9fff]")

#: 一条错误码可能出现在这些写法里。故意都要求「码」是一个字符串字面量：
#: 动态拼出来的码（f-string）本来就该被这里抓出来，逼它改成静态值。
CODE_PATTERNS = (
    r'(?:UserValueError|UserRuntimeError|UserError|CodedError|SettingsError'
    r'|AnnotationConflict)\(\s*["\']([\w.]+)',
    r'["\']code["\']\s*:\s*["\']([\w.]+)',
    r'error_payload\([A-Za-z_][\w.]*\s*,\s*["\']([\w.]+)["\']',
    r'_send_error\([A-Za-z_][\w.]*\s*,\s*\d+\s*,\s*["\']([\w.]+)["\']',
)


def source_files() -> list[Path]:
    files = sorted((ROOT / "book").rglob("*.py"))
    files.append(ROOT / "run.py")
    return files


def scan_codes() -> dict[str, set[str]]:
    """返回 ``{错误码: {出现位置}}``。"""
    found: dict[str, set[str]] = {}
    for path in source_files():
        text = path.read_text(encoding="utf-8")
        rel = str(path.relative_to(ROOT))
        for pattern in CODE_PATTERNS:
            for m in re.finditer(pattern, text):
                line = text.count("\n", 0, m.start()) + 1
                found.setdefault(m.group(1), set()).add(f"{rel}:{line}")
    return found


def load_locale(name: str) -> dict:
    return json.loads((LOCALES / f"{name}.json").read_text(encoding="utf-8"))


def scan_uncoded_errors() -> list[str]:
    """带中文、同行又没有 ``code`` 的 ``"error":`` 载荷 —— 只做提示。"""
    hints: list[str] = []
    for path in source_files():
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if '"error"' not in line or not CJK.search(line):
                continue
            if "code" in line:
                continue
            hints.append(f"{path.relative_to(ROOT)}:{i}  {line.strip()[:100]}")
    return hints


def main() -> int:
    ap = argparse.ArgumentParser(description="后端错误码双语文案体检")
    ap.add_argument("--list", action="store_true", help="逐条列出错误码")
    args = ap.parse_args()

    codes = scan_codes()
    zh, en = load_locale("zh"), load_locale("en")
    zh_err = {k for k in zh if k.startswith("err.")}
    en_err = {k for k in en if k.startswith("err.")}

    failures: list[str] = []

    missing = sorted(c for c in codes if f"err.{c}" not in zh_err)
    for code in missing:
        where = ", ".join(sorted(codes[code]))
        failures.append(f"zh 缺少 err.{code}（{where}）")
    missing_en = sorted(c for c in codes if f"err.{c}" not in en_err)
    for code in missing_en:
        where = ", ".join(sorted(codes[code]))
        failures.append(f"en 缺少 err.{code}（{where}）")

    chinese = sorted(k for k in en_err if CJK.search(str(en[k])))
    for key in chinese:
        failures.append(f"en 的 {key} 里还有中文：{str(en[key])[:60]}")

    only_zh = sorted(zh_err - en_err)
    only_en = sorted(en_err - zh_err)
    if only_zh or only_en:
        failures.append(f"err.* 键集合不一致：zh-only={only_zh[:5]} en-only={only_en[:5]}")

    print(f"后端错误码：{len(codes)} 个；字典 err.*：zh {len(zh_err)} / en {len(en_err)} 条")
    if args.list:
        for code in sorted(codes):
            print(f"  {code:42} {', '.join(sorted(codes[code]))}")

    hints = scan_uncoded_errors()
    if hints:
        print(f"\n提示：{len(hints)} 处带中文的错误载荷没有同行 code（静态分析可能误报）：")
        for hint in hints:
            print("  " + hint)

    if failures:
        print("\n[FAIL]")
        for item in failures:
            print("  × " + item)
        return 1
    print("\n[PASS] 所有后端错误码都有中英翻译，英文文案里没有中文")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass
    raise SystemExit(main())
