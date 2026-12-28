"""书内对话发图片：校验、落盘、块切分、提示词。

不联网、不碰真实书库，全部在临时目录里跑。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_live_images.py
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import chat, live_media, media  # noqa: E402
from book.errors import UserValueError  # noqa: E402
from book.model import BLOCK_IMAGE, BLOCK_TEXT  # noqa: E402
from book.sources.live import LiveSource  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 40
GIF = b"GIF89a" + b"\x00" * 40
WEBP = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"\x00" * 40


def b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def one_item(raw: bytes = PNG, **extra) -> dict:
    item = {"data": b64(raw), "name": "shot.png", "w": 800, "h": 600}
    item.update(extra)
    return item


def code_of(fn) -> str:
    try:
        fn()
    except UserValueError as e:
        return str(getattr(e, "err_code", "") or "")
    return ""


def test_validate() -> None:
    print("── 1. 校验 ────────────────────────────────────────")
    got = live_media.validate_images([one_item(PNG), one_item(JPEG),
                                      one_item(GIF), one_item(WEBP)])
    check([g["mime"] for g in got] == ["image/png", "image/jpeg",
                                       "image/gif", "image/webp"],
          "四种类型都能过，且按文件头认类型",
          str([g["mime"] for g in got]))
    check(got[0]["name"] == "shot.png" and got[0]["w"] == 800,
          "文件名与宽高保留")

    check(live_media.validate_images(None) == [], "缺省 images → 空列表")
    check(code_of(lambda: live_media.validate_images("x")) == "live.bad_images",
          "images 不是数组 → live.bad_images")
    check(code_of(lambda: live_media.validate_images([{"data": "!!!"}]))
          == "live.image_decode", "坏 base64 → live.image_decode")
    check(code_of(lambda: live_media.validate_images(
        [{"data": b64(b"hello world")}])) == "live.image_bad_type",
          "不是图片 → live.image_bad_type")
    check(code_of(lambda: live_media.validate_images(
        [{"data": b64(b"<svg></svg>")}])) == "live.image_bad_type",
          "SVG 被拒（能带脚本）")
    check(code_of(lambda: live_media.validate_images(
        [one_item()] * (live_media.MAX_IMAGES_PER_MESSAGE + 1)))
          == "live.image_too_many", "超过张数上限 → live.image_too_many")

    old = media.MAX_IMAGE_BYTES
    try:
        media.MAX_IMAGE_BYTES = 30     # 比样本（48 字节）小
        check(code_of(lambda: live_media.validate_images([one_item()]))
              == "live.image_too_big", "单张超限 → live.image_too_big")
    finally:
        media.MAX_IMAGE_BYTES = old


def test_save(tmp: Path) -> None:
    print("── 2. 落盘 ────────────────────────────────────────")
    root = tmp / "media"
    prepared = live_media.validate_images(
        [one_item(PNG), one_item(JPEG, name="../evil name.jpg")])
    written = live_media.save_images(root, "a" * 32, "b" * 32, prepared)
    names = [w["file"] for w in written]
    check(names == ["b" * 32 + "-1.png", "b" * 32 + "-2.jpg"],
          "文件名 = 消息 id + 序号", str(names))
    check((root / ("a" * 32) / names[0]).is_file(), "第一张真的在盘上")
    check(written[1]["name"] == "evil name.jpg",
          "显示名只留 basename", written[1]["name"])
    leftovers = list((root / ("a" * 32)).glob("*.part*"))
    check(not leftovers, "没有残留的临时文件", str(leftovers))

    live_media.delete_images(root, "a" * 32, written)
    check(not (root / ("a" * 32) / names[0]).exists(), "清理能删掉文件")
    live_media.delete_images(root, "a" * 32, written)   # 再删一次不该报错
    check(True, "重复清理不报错")

    blocker = tmp / "blocker"
    blocker.write_bytes(b"x")
    check(code_of(lambda: live_media.save_images(
        blocker, "a" * 32, "c" * 32, prepared)) == "live.image_write_failed",
          "磁盘写不进去 → live.image_write_failed")


def test_record_and_blocks(tmp: Path) -> str:
    print("── 3. 记录与块切分 ────────────────────────────────")
    live = LiveSource(tmp / "live")
    sid = live.create_session()
    prepared = live_media.validate_images([one_item(PNG)])
    mid = "1" * 32
    written = live_media.save_images(tmp / "media", sid, mid, prepared)

    rec = live.append_message(sid, "human", "你看这个报错", id=mid, images=written)
    check(rec.get("images") and rec["images"][0]["file"].startswith(mid + "-"),
          "记录里带 images")

    # 纯图消息：text 为空必须允许
    mid2 = "2" * 32
    written2 = live_media.save_images(tmp / "media", sid, mid2, prepared)
    live.append_message(sid, "human", "", id=mid2, images=written2)
    live.append_message(sid, "assistant", "我看到了")

    try:
        live.append_message(sid, "human", "   ")
        check(False, "文字图片都空 → 拒绝")
    except ValueError:
        check(True, "文字图片都空 → 拒绝")

    s = live.read_session(sid)
    kinds = [(b.block_id, b.kind) for b in s.blocks]
    check(kinds[0] == (mid + ":0", BLOCK_TEXT), "文字占 :0", str(kinds[0]))
    check(kinds[1] == (mid + ":1", BLOCK_IMAGE), "图片从 :1 起", str(kinds[1]))
    check(kinds[2] == (mid2 + ":1", BLOCK_IMAGE),
          "纯图消息没有 :0，图片仍是 :1", str(kinds[2]))

    img = s.blocks[1]
    check(img.image_url == "/media/%s/%s" % (sid, img.image_id),
          "图片 URL 由 sid + 文件名拼出", img.image_url)
    check(s.title == "你看这个报错", "标题取第一条有文字的人话", s.title)
    return sid


def test_title_image_only(tmp: Path) -> None:
    print("── 4. 纯图消息的标题 ──────────────────────────────")
    live = LiveSource(tmp / "live-title")
    sid = live.create_session()
    prepared = live_media.validate_images([one_item(PNG, name="screenshot.png")])
    written = live_media.save_images(tmp / "media", sid, "4" * 32, prepared)
    live.append_message(sid, "human", "", id="4" * 32, images=written)
    s = live.read_session(sid)
    check(s.title == "screenshot.png", "没有文字就用文件名当标题", s.title)


def test_build_messages(tmp: Path) -> None:
    print("── 5. 发给模型 ────────────────────────────────────")
    live = LiveSource(tmp / "live-msgs")
    sid = live.create_session()
    prepared = live_media.validate_images([one_item(PNG)])
    mid = "5" * 32
    written = live_media.save_images(tmp / "media", sid, mid, prepared)
    live.append_message(sid, "human", "看图", id=mid, images=written)
    live.append_message(sid, "assistant", "看到了")
    s = live.read_session(sid)
    msgs = chat.build_messages(s, media_root=tmp / "media", vision_status="yes")

    user = msgs[1]
    check(isinstance(user["content"], list) and len(user["content"]) == 2,
          "带图的人话 → 多模态数组", str(type(user["content"])))
    check(user["content"][0] == {"type": "text", "text": "看图"},
          "文字部分在前")
    check(user["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"),
          "图片部分是 data URL")
    check(msgs[2] == {"role": "assistant", "content": "看到了"},
          "AI 回答仍是字符串")

    # 纯图消息：数组里不能出现空的 text 部分
    live2 = LiveSource(tmp / "live-msgs2")
    sid2 = live2.create_session()
    mid2 = "6" * 32
    w2 = live_media.save_images(tmp / "media", sid2, mid2, prepared)
    live2.append_message(sid2, "human", "", id=mid2, images=w2)
    s2 = live2.read_session(sid2)
    msgs2 = chat.build_messages(s2, media_root=tmp / "media", vision_status="yes")
    parts = msgs2[1]["content"]
    check(parts == [{"type": "image_url",
                     "image_url": {"url": parts[0]["image_url"]["url"]}}],
          "纯图消息只有 image_url 部分", str(parts))

    # 明确不支持的模型：最新带图消息 → 直接报错
    try:
        chat.build_messages(s, media_root=tmp / "media",
                            vision_status="no", model_name="deepseek-v4-pro")
        check(False, "不支持图片的模型 → 抛错")
    except UserValueError as e:
        check(e.err_code == "live.vision_unsupported",
              "不支持图片的模型 → live.vision_unsupported", e.err_code)

    # 图片文件丢了：不崩，退回占位文字
    s.blocks[1].image_id = "missing.png"
    msgs3 = chat.build_messages(s, media_root=tmp / "media", vision_status="yes")
    check(msgs3[1]["content"] == "看图",
          "文件缺失时保留文字、不发坏 URL", str(msgs3[1]["content"]))


def test_image_history_budget(tmp: Path) -> None:
    print("── 6. 图片历史预算 ────────────────────────────────")
    live = LiveSource(tmp / "live-budget")
    sid = live.create_session()
    prepared = live_media.validate_images([one_item(PNG, name="a.png")])
    for n in range(5):
        mid = ("7" * 31) + str(n)
        w = live_media.save_images(tmp / "media", sid, mid, prepared)
        live.append_message(sid, "human", "", id=mid, images=w)
        live.append_message(sid, "assistant", "ok %d" % n)
    s = live.read_session(sid)
    msgs = chat.build_messages(s, media_root=tmp / "media", vision_status="yes")

    image_parts = sum(
        1 for m in msgs if isinstance(m.get("content"), list)
        for p in m["content"] if p.get("type") == "image_url")
    check(image_parts == chat.IMAGE_HISTORY_TURNS,
          "只带最近 %d 条带图消息" % chat.IMAGE_HISTORY_TURNS, str(image_parts))
    placeholders = [m for m in msgs if m.get("content") == "（较早的图片已省略）"]
    check(len(placeholders) == 2,
          "更早的纯图消息用占位文字，不发空 content", str(len(placeholders)))


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_validate()
        test_save(tmp)
        test_record_and_blocks(tmp / "a")
        test_title_image_only(tmp / "b")
        test_build_messages(tmp / "c")
        test_image_history_budget(tmp / "d")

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
