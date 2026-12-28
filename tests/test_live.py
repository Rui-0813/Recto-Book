"""书内对话（LiveSource）的测试 —— 零第三方依赖、不碰真实书库。

只验证第 1 步的四件事：**写进去、读出来、缓存戳、非法输入**。
每一步都用临时目录，跑完即删。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_live.py
"""

from __future__ import annotations

import os
import json
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Windows 控制台默认 GBK，中文在别的终端里会变乱码；统一按 UTF-8 输出。
try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book.model import BLOCK_TEXT  # noqa: E402
from book.sources.live import LiveSource  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def test_create_and_append(src: LiveSource, root: Path) -> str:
    print("── 1. 懒创建 + 追加 ────────────────────────────────")
    sid = src.create_session()
    check(len(sid) == 32 and all(c in "0123456789abcdef" for c in sid),
          "create_session 返回 32 位小写十六进制", sid)
    check(not (root / f"{sid}.jsonl").exists(),
          "create_session 不碰磁盘（不会留下空书）")

    first = src.append_message(sid, "human", "你好，世界\n第二行")
    check(first["role"] == "human" and len(first["id"]) == 32,
          "第一条消息落盘并带回 id", first["id"])
    check((root / f"{sid}.jsonl").is_file(), "第一条消息才创建文件")

    second = src.append_message(sid, "assistant", "我听见了。",
                                id="a" * 32)
    check(second["id"] == "a" * 32, "显式传入的消息 id 被采用")
    return sid


def test_read(src: LiveSource, sid: str) -> None:
    print("\n── 2. 读回 SourceSession ───────────────────────────")
    s = src.read_session(sid)
    check(len(s.blocks) == 2, "两条消息 → 两个块", f"{len(s.blocks)} 个")
    check(s.blocks[0].block_id.endswith(":0"), "块 id 遵守 <消息id>:0",
          s.blocks[0].block_id)
    check(s.blocks[0].role == "human" and s.blocks[1].role == "assistant",
          "角色翻译正确")
    check(all(b.kind == BLOCK_TEXT for b in s.blocks), "正文块类型")
    check(s.blocks[0].text == "你好，世界\n第二行", "中文与换行原样保留")
    check(s.title == "你好，世界 第二行", "标题取第一条人话", s.title)
    check(s.cwd == "我的对话", "cwd 标成「我的对话」", s.cwd)
    check(bool(s.started_at) and bool(s.ended_at), "起止时间非空")
    check(s.human_turns == 1, "human_turns 统计正确")


def test_title_rules(src: LiveSource) -> None:
    print("\n── 3. 标题规则 ─────────────────────────────────────")
    long_sid = src.create_session()
    long_text = "这是一个很长很长很长很长很长很长的用户第一句话，还要再说一点"
    src.append_message(long_sid, "human", long_text)
    title = src.read_session(long_sid).title
    check(title.endswith("…") and len(title) == 25,
          "超过 24 字加省略号", f"{title}（{len(title)} 字）")

    silent_sid = src.create_session()
    src.append_message(silent_sid, "assistant", "只有 AI 说了话")
    check(src.read_session(silent_sid).title == "新对话",
          "没有人类发言时标题为「新对话」")

    try:
        src.read_session(src.create_session())
        check(False, "尚未落盘的会话应报找不到")
    except FileNotFoundError:
        check(True, "尚未落盘的会话报 FileNotFoundError（懒创建没有空书）")


def test_stamp(src: LiveSource, sid: str) -> None:
    print("\n── 4. 缓存戳 ───────────────────────────────────────")
    stamp = src.mtime_of(sid)
    check(isinstance(stamp, tuple) and len(stamp) == 2,
          "mtime_of 返回 (mtime_ns, size)", repr(stamp))
    check(stamp[0] > 0 and stamp[1] > 0, "戳的两个分量都有效")
    check(src.mtime_of("f" * 32) == (0, 0),
          "不存在的会话返回 (0, 0)")
    check(not (src.root / ("f" * 32 + ".jsonl")).exists(),
          "查询不存在的会话不会创建文件")

    old = stamp
    src.append_message(sid, "assistant", "追加了更长的一句话，文件大小一定变化。")
    check(src.mtime_of(sid) != old, "追加后缓存戳变化")


def test_bad_tail(src: LiveSource) -> None:
    print("\n── 5. 坏尾行 ───────────────────────────────────────")
    sid = src.create_session()
    src.append_message(sid, "human", "前半句")
    path = src.root / f"{sid}.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"id": "deadbeef", "role": "human", "text": "写了一半')  # 无换行

    check(len(src.read_session(sid).blocks) == 1, "半截尾行被跳过")

    src.append_message(sid, "assistant", "崩溃之后还能继续写")
    s = src.read_session(sid)
    check(len(s.blocks) == 2, "坏尾行之后的追加仍然可读", f"{len(s.blocks)} 块")
    check(s.blocks[-1].text == "崩溃之后还能继续写", "新消息没有粘在半截 JSON 上")


def test_bad_sid(src: LiveSource) -> None:
    print("\n── 6. 非法 sid ─────────────────────────────────────")
    for bad in ("../content", "ABCDEF" + "0" * 26, "short", ""):
        try:
            src.append_message(bad, "human", "x")
            check(False, f"非法 sid 被拒绝：{bad!r}")
        except ValueError:
            check(True, f"非法 sid 被拒绝：{bad!r}")

    try:
        src.read_session("../content")
        check(False, "read_session 拒绝路径穿越")
    except ValueError:
        check(True, "read_session 拒绝路径穿越")
    except FileNotFoundError:
        check(False, "read_session 先校验 sid，而不是去找文件")

    check(src.mtime_of("../../content") == (0, 0),
          "mtime_of 对非法 sid 返回 (0, 0)")


def test_list(src: LiveSource, sid: str) -> None:
    print("\n── 7. 书架清单 ─────────────────────────────────────")
    items = dict(src.list_sessions())
    check(sid in items, "列出的会话包含刚创建的", f"{len(items)} 场")
    check(items.get(sid) == "你好，世界 第二行", "清单里的标题正确", items.get(sid))

    (src.root / "not-a-session.txt").write_text("x", encoding="utf-8")
    check(all(len(k) == 32 for k in dict(src.list_sessions())),
          "非会话文件被忽略")


def test_concurrent(src: LiveSource) -> None:
    print("\n── 8. 并发追加 ─────────────────────────────────────")
    sid = src.create_session()
    threads = [
        threading.Thread(target=src.append_message,
                         args=(sid, "human", f"并发消息 {i}"))
        for i in range(20)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    s = src.read_session(sid)
    check(len(s.blocks) == 20, "20 条并发追加全部落盘", f"{len(s.blocks)} 条")
    check(len({b.text for b in s.blocks}) == 20, "没有互相覆盖或拼行")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="live-test-") as tmp:
        root = Path(tmp) / "live"
        src = LiveSource(root)
        sid = test_create_and_append(src, root)
        test_read(src, sid)
        test_title_rules(src)
        test_stamp(src, sid)
        test_bad_tail(src)
        test_bad_sid(src)
        test_list(src, sid)
        test_concurrent(src)

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败：")
        for f in failures:
            print("  -", f)
        return 1
    print("[PASS] 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
