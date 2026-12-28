"""i18n 体检：字典完整性 + 前端残留中文扫描。

这台机器没有 Node，所以用 Python 做静态检查：

    D:\\Myapps\\Python.3.14.6\\python.exe tools\\i18n_check.py           # 报告
    D:\\Myapps\\Python.3.14.6\\python.exe tools\\i18n_check.py --list    # 逐条列出
    D:\\Myapps\\Python.3.14.6\\python.exe tools\\i18n_check.py --strict  # 有残留就失败

它检查四件事：
  1. zh.json / en.json 都能解析，且**键集合完全一致**（漏翻 = 少键）。
  2. 代码里 t('...') 引用的键都存在于字典（拼错键名会显示成键本身）。
  3. 前端 JS 里还有多少**中文字符串字面量**。
  4. 有没有局部变量把导入的 t 遮蔽掉。

为什么不用正则找字符串
----------------------
第一版用 `['\"](...)[g]` 匹配，结果跨行配对错乱：一个字符串的收尾引号
接到了几百行之后的另一个引号上，中间的真实字面量全被"吞掉"，
于是**漏报**（实际 25 条只报 7 条）。扫描器错得比不扫更危险，所以这里
按字符走一个真正的 tokenizer：注释、单双引号、模板字符串（含 `${}` 嵌套）
都单独处理。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
LOCALES = WEB / "locales"

CJK = re.compile(r"[\u4e00-\u9fff]")
T_CALL = re.compile(r"""\bt\(\s*['"]([^'"]+)['"]""")
SHADOW_T = re.compile(r"\b(?:const|let|var)\s+t\s*=")


def scan_strings(text: str, base_line: int = 1) -> list[tuple[int, str]]:
    """返回 [(行号, 字符串内容)]，跳过注释和代码本身。

    模板字符串里的 `${...}` 会递归扫描 —— 它内部可能还有字符串（例如
    `` `${t('x')}` ``）。递归出来的行号是相对的，加回 base_line。
    """
    out: list[tuple[int, str]] = []
    i, n = 0, len(text)
    line = base_line
    prev = ""          # 上一个"有意义的"代码字符，用来判断 / 是除号还是正则
    while i < n:
        c = text[i]
        if c == "\n":
            line += 1
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            end = n if j < 0 else j + 2
            line += text.count("\n", i, end)
            i = end
            continue
        # 正则字面量：`/[&<>"]/g` 里的引号不是字符串的开始。
        # 不处理它，扫描器会从引号开始一路配到几百行之后（第一版就栽在这）。
        if c == "/" and (prev == "" or prev in "(,=:[!&|?{};+-*%<>~^"):
            j = i + 1
            in_class = False
            while j < n:
                ch = text[j]
                if ch == "\\":
                    j += 2
                    continue
                if ch == "[":
                    in_class = True
                elif ch == "]":
                    in_class = False
                elif ch == "/" and not in_class:
                    break
                elif ch == "\n":
                    break
                j += 1
            i = j + 1
            prev = "/"
            continue
        if c in "'\"`":
            quote = c
            start_line = line
            i += 1
            buf: list[str] = []
            while i < n:
                ch = text[i]
                if ch == "\\":
                    buf.append(text[i:i + 2])
                    i += 2
                    continue
                if ch == quote:
                    i += 1
                    break
                if quote == "`" and ch == "$" and i + 1 < n and text[i + 1] == "{":
                    depth = 0
                    j = i + 1
                    while j < n:
                        if text[j] == "{":
                            depth += 1
                        elif text[j] == "}":
                            depth -= 1
                            if depth == 0:
                                break
                        elif text[j] == "\n":
                            line += 1
                        j += 1
                    for sub_line, sub in scan_strings(text[i + 2:j], start_line):
                        out.append((sub_line, sub))
                    i = j + 1
                    buf.append(" ")
                    continue
                if ch == "\n":
                    line += 1
                buf.append(ch)
                i += 1
            out.append((start_line, "".join(buf)))
            prev = ")"
            continue
        if not c.isspace():
            prev = c
        i += 1
    return out


def chinese_literals(path: Path) -> list[tuple[int, str]]:
    text = path.read_text(encoding="utf-8")
    return [(ln, s) for ln, s in scan_strings(text) if CJK.search(s)]


def main() -> int:
    strict = "--strict" in sys.argv
    show_list = "--list" in sys.argv
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass

    problems: list[str] = []

    zh = json.loads((LOCALES / "zh.json").read_text(encoding="utf-8"))
    en = json.loads((LOCALES / "en.json").read_text(encoding="utf-8"))
    only_zh = sorted(set(zh) - set(en))
    only_en = sorted(set(en) - set(zh))
    if only_zh:
        problems.append(f"en.json 缺少 {len(only_zh)} 个键: {', '.join(only_zh[:8])}")
    if only_en:
        problems.append(f"zh.json 缺少 {len(only_en)} 个键: {', '.join(only_en[:8])}")
    print(f"字典: zh {len(zh)} 条 / en {len(en)} 条")

    # 带单复数变体（`key.one` / `key.other`）时，代码里写的是基名 `key`。
    effective = set(zh) | {
        k.rsplit(".", 1)[0] for k in zh if k.endswith((".one", ".other"))
    }

    files = sorted((WEB / "js").glob("*.js"))
    missing_refs: dict[str, set[str]] = {}
    for p in files:
        for key in T_CALL.findall(p.read_text(encoding="utf-8")):
            if key not in effective:
                missing_refs.setdefault(p.name, set()).add(key)
    for name, keys in sorted(missing_refs.items()):
        problems.append(f"{name} 引用了不存在的键: {', '.join(sorted(keys))}")

    for p in files:
        if "from './i18n.js" in p.read_text(encoding="utf-8") and SHADOW_T.search(
            p.read_text(encoding="utf-8")
        ):
            problems.append(f"{p.name} 里的局部变量 t 遮蔽了导入的翻译函数")

    total = 0
    print("\n前端剩余中文字符串字面量:")
    for p in files:
        lits = chinese_literals(p)
        if not lits:
            continue
        total += len(lits)
        print(f"  {len(lits):4d}  {p.relative_to(ROOT)}")
        if show_list:
            for ln, s in lits:
                print(f"        {ln:5d}| {s[:100]}")
    print(f"  合计 {total} 条")

    if problems:
        print("\n问题:")
        for msg in problems:
            print("  ✗ " + msg)
    if strict and total:
        problems.append(f"还有 {total} 条中文字面量没抽出来")
    if problems:
        print(f"\nFAIL（{len(problems)} 个问题）")
        return 1
    print("\nPASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
