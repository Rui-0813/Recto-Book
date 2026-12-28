"""导入书 AsyncImage 手动补图：sidecar、注入、接口校验。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_manual_images.py

不联网、不碰真实书库，全部在临时目录里跑。
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import api, manualimg, media  # noqa: E402
from book.errors import UserValueError  # noqa: E402
from book.sources.imported import ImportedSource  # noqa: E402

failures: list[str] = []

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def expect_error(code: str, label: str, fn) -> None:
    try:
        fn()
    except UserValueError as exc:
        check(exc.err_code == code, label, f"code={exc.err_code}")
    except Exception as exc:                       # noqa: BLE001
        check(False, label, f"{type(exc).__name__}: {exc}")
    else:
        check(False, label, "没有抛错")


def write_book(root: Path, sid: str) -> str:
    mid = "m" + "1" * 13
    text = ('第一张 <AsyncImage query="封面" aspectRatio="16:9" /> '
            '第二张 <AsyncImage query="封面" aspectRatio="16:9" />')
    lines = [
        json.dumps({"type": "meta", "version": 1, "sid": sid,
                    "source": "chatgpt", "format": "chatgpt",
                    "title": "补图测试", "conversations": [
                        {"index": 0, "title": "补图测试",
                         "source_id": "conv-1",
                         "first_block_id": mid + ":0"}],
                    "message_count": 2, "chars": len(text)},
                   ensure_ascii=False),
        json.dumps({"role": "human", "text": "看图", "id": "m" + "0" * 13,
                    "ts": ""}, ensure_ascii=False),
        json.dumps({"role": "assistant", "text": text, "id": mid, "ts": ""},
                   ensure_ascii=False),
    ]
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{sid}.jsonl").write_text("\n".join(lines) + "\n",
                                       encoding="utf-8")
    return mid


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="manual-img-") as tmp:
        library = Path(tmp) / "library"
        imports = library / "imports"
        media_root = library / "media"
        sid = "4" * 32
        mid = write_book(imports, sid)
        block_id = f"{sid[:8]}:{mid}:0"
        before = (imports / f"{sid}.jsonl").read_bytes()

        old_source = api.imported_source
        api.imported_source = lambda: types.SimpleNamespace(root=imports)
        try:
            print("── 1. 补第二张（两张 query 相同，靠 occurrence 区分）──")
            got = api.set_imported_image(
                block_id, occurrence=1, query="封面",
                data_b64=base64.b64encode(PNG).decode(),
                root=imports)
            check(got.get("ok") is True and got.get("src", "").startswith(
                f"/media/{sid}/"), "接口返回 /media src", str(got))
            check((imports / f"{sid}.jsonl").read_bytes() == before,
                  "正文 JSONL 一个字节都没改")
            side = imports / f"{sid}.manual-images.json"
            check(side.is_file(), "sidecar 已写")
            saved = json.loads(side.read_text(encoding="utf-8"))
            check(len(saved["images"]) == 1
                  and saved["images"][0]["occurrence"] == 1,
                  "记录 occurrence=1", str(saved))
            check(list((media_root / sid).glob("*.png")),
                  "图片落到 media/<sid>/")

            src = ImportedSource(imports)
            blocks = src.read_session(sid).blocks
            assistant = [b for b in blocks if b.role == "assistant"][0]
            check('data-occ="0"' in assistant.text
                  and 'data-occ="1"' in assistant.text,
                  "两张都拿到服务端写死的 data-occ")
            check(assistant.text.count('src="/media/') == 1,
                  "只有补过的那张有 src", assistant.text)
            check(f'src="/media/{sid}/' in assistant.text,
                  "src 指向正确的媒体目录")

            print("\n── 2. 重开 / 覆盖 / 换扩展名 ─────────────────────")
            again = ImportedSource(imports).read_session(sid)
            text2 = [b for b in again.blocks if b.role == "assistant"][0].text
            check(text2 == assistant.text, "新建适配器仍能注入（模拟重启）")

            got2 = api.set_imported_image(
                block_id, occurrence=1, query="封面",
                data_b64=base64.b64encode(JPG).decode(),
                root=imports)
            check(got2["src"].endswith(".jpg"), "换格式后文件名跟着变",
                  got2["src"])
            check(not list((media_root / sid).glob("*.png")),
                  "旧的 .png 被清理")
            saved = json.loads(side.read_text(encoding="utf-8"))
            check(len(saved["images"]) == 1,
                  "同一位置覆盖，不重复记录", str(saved))

            print("\n── 3. 校验 ─────────────────────────────────────")
            expect_error("import.bad_image_query", "occurrence 越界",
                         lambda: api.set_imported_image(
                             block_id, occurrence=9, query="封面",
                             data_b64=base64.b64encode(PNG).decode(),
                             root=imports))
            expect_error("import.bad_image_query", "query 不匹配",
                         lambda: api.set_imported_image(
                             block_id, occurrence=0, query="别的",
                             data_b64=base64.b64encode(PNG).decode(),
                             root=imports))
            expect_error("import.image_bad_type", "不是图片",
                         lambda: api.set_imported_image(
                             block_id, occurrence=0, query="封面",
                             data_b64=base64.b64encode(b"hello").decode(),
                             root=imports))
            expect_error("import.bad_image_target", "块 id 不合法",
                         lambda: api.set_imported_image(
                             "nope", occurrence=0, query="封面",
                             data_b64=base64.b64encode(PNG).decode(),
                             root=imports))
            expect_error("import.bad_image_target", "sid 前缀对不上",
                         lambda: api.set_imported_image(
                             f"{'9' * 8}:{mid}:0", occurrence=0,
                             query="封面",
                             data_b64=base64.b64encode(PNG).decode(),
                             root=imports))

            old_max = media.MAX_IMAGE_BYTES
            media.MAX_IMAGE_BYTES = 32
            try:
                expect_error("import.image_too_big", "超过图片上限",
                             lambda: api.set_imported_image(
                                 block_id, occurrence=0, query="封面",
                                 data_b64=base64.b64encode(PNG).decode(),
                                 root=imports))
            finally:
                media.MAX_IMAGE_BYTES = old_max
        finally:
            api.imported_source = old_source

        print("\n── 4. 纯函数 ───────────────────────────────────")
        check(manualimg.occurrences(
            'a <AsyncImage query="甲"/> b <AsyncImage query=\'乙\' />')
              == ["甲", "乙"], "按文本顺序取 query")
        check(manualimg.inject("<p>没有组件</p>", sid=sid,
                               message_id=mid) == "<p>没有组件</p>",
              "没有 AsyncImage 时原样返回")
        check(manualimg.strip_injected(
            f'<AsyncImage query="甲" data-occ="0" '
            f'src="/media/{sid}/a.png"/>') == '<AsyncImage query="甲"/>',
            "strip_injected 还原注入前的标签")
        remote = '<AsyncImage query="甲" src="https://example.com/a.png"/>'
        check(manualimg.strip_injected(remote) == remote,
              "strip_injected 不动正文自己的远程 src")

    print()
    if failures:
        print(f"FAILED {len(failures)}:")
        for f in failures:
            print("  -", f)
        return 1
    print("手动补图测试全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
