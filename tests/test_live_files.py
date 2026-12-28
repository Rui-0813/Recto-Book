"""书内对话发文件：解析、校验、落盘、块切分、提示词。

不联网、不碰真实书库，全部在临时目录里跑。Office 文件用 zipfile 现场拼，
PDF 用手写的最小 PDF —— 测试不依赖用户机器上的任何样本文件。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_live_files.py
"""

from __future__ import annotations

import base64
import io
import os
import struct
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import chat, file_text, live_files  # noqa: E402
from book.errors import UserValueError  # noqa: E402
from book.model import BLOCK_FILE, BLOCK_TEXT  # noqa: E402
from book.sources.live import LiveSource  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def code_of(fn) -> str:
    try:
        fn()
    except UserValueError as e:
        return str(getattr(e, "err_code", "") or "")
    return ""


def zipped(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


CT = b'<?xml version="1.0"?><Types/>'

DOCX = zipped({
    "[Content_Types].xml": CT,
    "word/document.xml": (
        b'<?xml version="1.0"?>'
        b'<w:document xmlns:w="http://schemas.openxmlformats.org/'
        b'wordprocessingml/2006/main"><w:body>'
        b'<w:p><w:r><w:t>Hello docx</w:t></w:r></w:p>'
        b'<w:p><w:r><w:t>Second</w:t></w:r><w:r><w:tab/><w:t>line</w:t></w:r></w:p>'
        b'<w:tbl><w:tr>'
        b'<w:tc><w:p><w:r><w:t>Alpha</w:t></w:r></w:p></w:tc>'
        b'<w:tc><w:p><w:r><w:t>Beta</w:t></w:r></w:p></w:tc>'
        b'</w:tr></w:tbl>'
        b'</w:body></w:document>'
    ),
})

XLSX = zipped({
    "[Content_Types].xml": CT,
    "xl/workbook.xml": (
        b'<?xml version="1.0"?>'
        b'<workbook xmlns:r="http://schemas.openxmlformats.org/'
        b'officeDocument/2006/relationships"><sheets>'
        b'<sheet name="Sheet1" sheetId="1" r:id="rId1"/>'
        b'</sheets></workbook>'
    ),
    "xl/_rels/workbook.xml.rels": (
        b'<?xml version="1.0"?><Relationships>'
        b'<Relationship Id="rId1" Target="worksheets/sheet1.xml" '
        b'Type="worksheet"/></Relationships>'
    ),
    "xl/sharedStrings.xml": (
        b'<?xml version="1.0"?><sst>'
        b'<si><t>Name</t></si><si><t>Alice</t></si></sst>'
    ),
    "xl/worksheets/sheet1.xml": (
        b'<?xml version="1.0"?><worksheet><sheetData>'
        b'<row r="1"><c r="A1" t="s"><v>0</v></c>'
        b'<c r="B1" t="s"><v>1</v></c></row>'
        b'<row r="2"><c r="A2"><v>42</v></c></row>'
        b'</sheetData></worksheet>'
    ),
})

PPTX = zipped({
    "[Content_Types].xml": CT,
    "ppt/presentation.xml": b'<?xml version="1.0"?><presentation/>',
    "ppt/slides/slide1.xml": (
        b'<?xml version="1.0"?>'
        b'<p:sld xmlns:p="p" xmlns:a="a"><p:cSld><p:spTree><p:sp>'
        b'<p:txBody><a:p><a:r><a:t>First slide</a:t></a:r></a:p>'
        b'</p:txBody></p:sp></p:spTree></p:cSld></p:sld>'
    ),
    "ppt/slides/slide2.xml": (
        b'<?xml version="1.0"?>'
        b'<p:sld xmlns:p="p" xmlns:a="a"><p:cSld><p:spTree><p:sp>'
        b'<p:txBody><a:p><a:r><a:t>Second slide</a:t></a:r></a:p>'
        b'</p:txBody></p:sp></p:spTree></p:cSld></p:sld>'
    ),
})


def make_pdf(text: str = "Hello PDF, this is a normal text page "
                          "with no formulas at all.") -> bytes:
    """手写一个合法的单页 PDF（Helvetica，ASCII 正文）。

    默认正文要超过 50 字 —— 低于这个数会被当成「没有文字层」的扫描件。
    """
    content = ("BT /F1 24 Tf 72 700 Td (%s) Tj ET" % text).encode("latin-1")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref_at = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += (b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
            % (len(objs) + 1, xref_at))
    return bytes(out)


#: 一页「公式密集」的 PDF：lim + 4 个微分记号，够触发整页转图。
MATH_PDF = make_pdf(
    "lim f(x) dx dt dy dz where f is continuous on the interval")


def test_text() -> None:
    print("\n── 1. 纯文本解码 ──────────────────────────────────")
    got = file_text.extract("a.txt", "中文 UTF-8".encode("utf-8"))
    check(got["text"] == "中文 UTF-8", "UTF-8 原样读出")

    got = file_text.extract("b.txt", b"\xef\xbb\xbfBOM text")
    check(got["text"] == "BOM text", "UTF-8 BOM 被剥掉")

    got = file_text.extract("c.csv", "姓名,年龄\n葛睿,20".encode("gb18030"))
    check(got["text"].startswith("姓名,年龄"), "GB18030 能回退解码", got["text"][:12])

    got = file_text.extract("d.md", b"# Title\n\nbody")
    check(got["text"].startswith("# Title"), "Markdown 原样保留")

    code = code_of(lambda: file_text.extract("bad.txt", b"abc\x00def"))
    check(code == "live.file_bad_type", "含 NUL 的伪文本被拒", code)

    code = code_of(lambda: file_text.extract("x.exe", b"MZ\x90\x00"))
    check(code == "live.file_bad_type", "不支持的扩展名被拒", code)


def test_office() -> None:
    print("\n── 2. Office 三件套 ───────────────────────────────")
    got = file_text.extract("a.docx", DOCX)
    check("Hello docx" in got["text"], "docx 正文能抽出来")
    check("Second\tline" in got["text"], "docx 的 tab 保留成制表符")
    check("Alpha | Beta" in got["text"], "docx 表格按 | 分隔")

    got = file_text.extract("a.xlsx", XLSX)
    check("## Sheet: Sheet1" in got["text"], "xlsx 带上 sheet 名")
    check("Name\tAlice" in got["text"], "共享字符串 + 制表符行列")
    check("42" in got["text"], "数字单元格")

    got = file_text.extract("a.pptx", PPTX)
    check(got["text"].index("First slide") < got["text"].index("Second slide"),
          "pptx 按幻灯片顺序输出")
    check("--- Slide 1 ---" in got["text"] and "--- Slide 2 ---" in got["text"],
          "pptx 有页分隔标题")

    # 扩展名对、内容不对：必须按文件头拒绝
    code = code_of(lambda: file_text.extract("fake.docx", b"not a zip at all"))
    check(code == "live.file_bad_type", "伪 docx 被文件头挡住", code)

    # 是 zip，但没有 Office 主目录
    only = zipped({"[Content_Types].xml": CT, "hello.txt": b"x"})
    code = code_of(lambda: file_text.extract("wrong.docx", only))
    check(code == "live.file_bad_type", "缺主目录的 zip 不算 docx", code)


def test_pdf() -> None:
    print("\n── 3. PDF ─────────────────────────────────────────")
    try:
        import pypdfium2  # noqa: F401
        have = True
    except Exception:
        have = False
    if not have:
        print("  （跳过：这台机器没装 pypdfium2）")
        return

    got = file_text.extract("a.pdf", make_pdf())
    check("Hello PDF" in got["text"], "PDF 正文能抽出来", repr(got["text"][:40]))
    check(got["pages"] == 1, "页数正确")
    check(got["candidate_pages"] == [], "纯文字页不需要转图片",
          str(got["candidate_pages"]))

    # 1 页、没有文字 → 扫描件标记
    empty = make_pdf("")
    got = file_text.extract("scan.pdf", empty)
    check(got["note"] == "scanned", "没有文字层的 PDF 标成扫描件", got["note"])
    check(got["candidate_pages"] == [1], "扫描件整页转图",
          str(got["candidate_pages"]))

    got = file_text.extract("math.pdf", MATH_PDF)
    check(got["candidate_pages"] == [1], "公式密集页被挑出来",
          str(got["candidate_pages"]))

    code = code_of(lambda: file_text.extract("bad.pdf", b"%PDF-1.4\n nonsense"))
    check(code in ("live.file_corrupt", "live.file_encrypted"),
          "坏 PDF 变成带码的人话", code)

    code = code_of(lambda: file_text.extract("fake.pdf", b"plain text"))
    check(code == "live.file_bad_type", "没有 %PDF- 头被拒", code)


def test_validate() -> None:
    print("\n── 4. 校验（数量/大小/类型/base64）───────────────")
    def item(raw: bytes, name: str, **extra) -> dict:
        out = {"data": b64(raw), "name": name}
        out.update(extra)
        return out

    got = live_files.validate_files([item(b"hello", "a.txt")])
    check(len(got) == 1 and got[0]["text"] == "hello", "正常文件能通过")
    check(got[0]["mime"] == "text/plain", "文本 MIME 正确")

    got = live_files.validate_files(None)
    check(got == [], "缺失 files 返回空列表")

    many = [item(b"x", "a%d.txt" % i) for i in range(4)]
    code = code_of(lambda: live_files.validate_files(many))
    check(code == "live.file_too_many", "超过 3 个文件被拒", code)

    code = code_of(lambda: live_files.validate_files([{"name": "a.txt"}]))
    check(code == "live.file_decode", "没有内容 → file_decode", code)

    code = code_of(lambda: live_files.validate_files(
        [{"data": "!!!not base64!!!", "name": "a.txt"}]))
    check(code == "live.file_decode", "坏 base64 → file_decode", code)

    old = live_files.MAX_FILE_BYTES
    try:
        live_files.MAX_FILE_BYTES = 4
        code = code_of(lambda: live_files.validate_files([item(b"12345", "a.txt")]))
    finally:
        live_files.MAX_FILE_BYTES = old
    check(code == "live.file_too_big", "单文件超限 → file_too_big", code)

    code = code_of(lambda: live_files.validate_files([item(b"x", "a.exe")]))
    check(code == "live.file_bad_type", "不支持的类型 → file_bad_type", code)

    # 公式页：校验阶段就把页面渲染成 PNG
    got = live_files.validate_files([item(MATH_PDF, "math.pdf")])
    pages = got[0]["page_images"]
    check(len(pages) == 1, "校验阶段渲染出页面图", str(len(pages)))
    png = pages[0]["data"]
    check(png[:8] == b"\x89PNG\r\n\x1a\n", "页面图是 PNG")
    width, height = struct.unpack(">II", png[16:24])
    check(width > 0 and height > 0, "PNG 的 IHDR 宽高有效",
          "%dx%d" % (width, height))
    check(pages[0]["page"] == 1 and width >= 200, "渲染的是第 1 页且尺寸合理")

    got = live_files.validate_files([item(MATH_PDF, "math.pdf")],
                                    allow_pages=False)
    check(got[0]["page_images"] == [], "模型不能看图时不渲染页面")


def test_save(tmp: Path) -> None:
    print("\n── 5. 落盘与清理 ──────────────────────────────────")
    media_root = tmp / "media"
    sid = "a" * 32
    prepared = [{
        "data": b"hello bytes", "name": "报告.txt", "ext": "txt",
        "kind": "text", "mime": "text/plain", "text": "抽出来的文字",
        "chars": 6, "pages": 0, "note": "", "truncated": False,
    }]
    recs = live_files.save_files(media_root, sid, "b" * 32, prepared)
    check(recs[0]["file"] == "b" * 32 + "-f1.txt", "原件文件名：<消息id>-f1.ext",
          recs[0]["file"])
    check(recs[0]["text_file"] == "b" * 32 + "-f1.text.txt",
          "抽取文字用 .text.txt 后缀（避免覆盖原件）", recs[0]["text_file"])
    path = live_files.file_path(media_root, sid, recs[0]["file"])
    check(path is not None and path.read_bytes() == b"hello bytes",
          "原件按原字节写盘")
    tpath = live_files.text_path(media_root, sid, recs[0]["text_file"])
    check(tpath is not None and tpath.read_text(encoding="utf-8") == "抽出来的文字",
          "抽取文字单独存 .txt")

    # 路径穿越 / 非法扩展名一律拒绝
    check(live_files.file_path(media_root, sid, "../x.txt") is None, "拒绝 ../ 穿越")
    check(live_files.file_path(media_root, sid, "x.exe") is None, "拒绝未白名单扩展名")
    check(live_files.text_path(media_root, sid, "x.pdf") is None, "text_path 只收 .txt")

    live_files.delete_files(media_root, sid, recs)
    check(not path.exists() and not tpath.exists(), "delete_files 两份都删掉")


def test_blocks(tmp: Path) -> None:
    print("\n── 6. 记录 → 块 ───────────────────────────────────")
    src = LiveSource(tmp / "live")
    sid = src.create_session()
    media_root = tmp / "media2"
    msg_id = "c" * 32
    rendered = live_files.validate_files(
        [{"data": b64(MATH_PDF), "name": "paper.pdf"}])[0]
    prepared = [{
        "data": b"%PDF-1.4 test", "name": "paper.pdf", "ext": "pdf",
        "kind": "pdf", "mime": "application/pdf", "text": "公式 内容",
        "chars": 4, "pages": 3, "note": "math", "truncated": False,
        "page_images": rendered["page_images"],
    }]
    recs = live_files.save_files(media_root, sid, msg_id, prepared)
    src.append_message(sid, "human", "", id=msg_id, files=recs)

    session = src.read_session(sid)
    files = [b for b in session.blocks if b.kind == BLOCK_FILE]
    check(len(files) == 1, "文件变成一个 file 块")
    f = files[0]
    check(f.block_id == msg_id + ":1", "纯文件消息从 :1 起", f.block_id)
    check(f.file_url == "/media/%s/%s" % (sid, recs[0]["file"]), "file_url 指向原件")
    check(f.file_text_id == recs[0]["text_file"], "带上 .txt 文件名")
    check(f.file_chars == 4 and f.file_pages == 3 and f.file_note == "math",
          "字数 / 页数 / 标记都带上了")
    check(session.title.startswith("paper"), "标题回落到文件名", session.title)

    page_blocks = [b for b in session.blocks
                   if b.kind == "image" and b.image_page]
    check(len(page_blocks) == 1, "页面渲染图变成 image 块")
    check(page_blocks[0].block_id == msg_id + ":2", "页面图接在文件后面")
    check(page_blocks[0].image_page == 1, "image_page 记录页码")
    check(page_blocks[0].image_url.startswith("/media/")
          and page_blocks[0].image_url.endswith(".png"), "页面图有 URL")

    # 文字 + 图片 + 文件：编号必须是 :0 / :1 / :2（+ 页面图 :3）
    src2 = LiveSource(tmp / "live2")
    sid2 = src2.create_session()
    mid = "d" * 32
    img = [{"file": mid + "-1.png", "mime": "image/png", "name": "shot.png",
            "w": 10, "h": 10, "size": 5}]
    docs = live_files.save_files(tmp / "media3", sid2, mid, prepared)
    rec2 = src2.append_message(sid2, "human", "看这个", id=mid,
                               images=img, files=docs)
    blocks = src2.read_session(sid2).blocks
    ids = [b.block_id for b in blocks]
    check(ids == [mid + ":0", mid + ":1", mid + ":2", mid + ":3"],
          "文字 :0 / 图片 :1 / 文件 :2 / 页面图 :3", str(ids))
    check([b.kind for b in blocks] == [BLOCK_TEXT, "image", BLOCK_FILE,
                                       "image"],
          "块类型顺序正确")

    # 增量路径（刚发完、还没重新打开书）必须和整本渲染给出同样的块
    import run as run_mod  # noqa: E402  导入较重，放在这里按需加载
    inc = run_mod.Handler._live_record_blocks(sid2, rec2)
    check([b["kind"] for b in inc] == ["text", "image", "file", "image"],
          "增量渲染的块顺序一致", str([b["kind"] for b in inc]))
    check(inc[-1].get("image_page") == 1 and inc[-1].get("card") == "image",
          "增量路径带上 image_page", str(inc[-1]))

    # 盘上被人改过：文件名不以消息 id 开头 → 读侧丢掉，不毁整条消息
    bad = src2._path_of(sid2)
    import json
    line = json.loads(bad.read_text(encoding="utf-8").splitlines()[-1])
    line["files"][0]["file"] = "evil.txt"
    bad.write_text(json.dumps(line, ensure_ascii=False) + "\n", encoding="utf-8")
    again = [b for b in src2.read_session(sid2).blocks if b.kind == BLOCK_FILE]
    check(again == [], "非法文件名在读取时被丢掉")


def test_chat(tmp: Path) -> None:
    print("\n── 7. 发给模型的附件正文 ──────────────────────────")
    src = LiveSource(tmp / "live3")
    sid = src.create_session()
    media_root = tmp / "media4"
    mid = "e" * 32
    prepared = [{
        "data": b"%PDF-1.4", "name": "note.pdf", "ext": "pdf", "kind": "pdf",
        "mime": "application/pdf", "text": "这是附件正文。",
        "chars": 7, "pages": 2, "note": "", "truncated": False,
    }]
    recs = live_files.save_files(media_root, sid, mid, prepared)
    src.append_message(sid, "human", "总结一下", id=mid, files=recs)

    msgs = chat.build_messages(src.read_session(sid), lang="zh",
                               media_root=media_root)
    body = msgs[-1]["content"]
    check("【附件 1：note.pdf" in body, "附件头带序号和文件名", body[:40])
    check("这是附件正文。" in body, "附件正文进了用户消息")
    check("【附件 1 结束】" in body, "附件有结束标记")

    msgs_en = chat.build_messages(src.read_session(sid), lang="en",
                                  media_root=media_root)
    check("[Attachment 1: note.pdf" in msgs_en[-1]["content"],
          "英文界面用英文包装")

    # 预算：单文件只带前 3 字
    old_per, old_total = chat.FILE_CHARS_PER_FILE, chat.FILE_CHARS_TOTAL
    try:
        chat.FILE_CHARS_PER_FILE = 3
        chat.FILE_CHARS_TOTAL = 3
        body = chat.build_messages(src.read_session(sid), lang="zh",
                                   media_root=media_root)[-1]["content"]
    finally:
        chat.FILE_CHARS_PER_FILE, chat.FILE_CHARS_TOTAL = old_per, old_total
    check("这是附" in body and "以下为前 3 字" in body,
          "超出单文件预算时截断并注明", body[:60])

    # 旧附件被省略：两轮各带一个文件，总预算只够最新一份
    src2 = LiveSource(tmp / "live4")
    sid2 = src2.create_session()
    root2 = tmp / "media5"
    for i, name in enumerate(("old.txt", "new.txt")):
        mid2 = ("f" if i == 0 else "0") * 32
        prep = [{
            "data": b"x", "name": name, "ext": "txt", "kind": "text",
            "mime": "text/plain", "text": "内容%d" % i,
            "chars": 3, "pages": 0, "note": "", "truncated": False,
        }]
        recs2 = live_files.save_files(root2, sid2, mid2, prep)
        src2.append_message(sid2, "human", "第%d次" % i, id=mid2, files=recs2)
        src2.append_message(sid2, "assistant", "回答%d" % i,
                            id=("1" if i == 0 else "2") * 32)
    try:
        chat.FILE_CHARS_PER_FILE = 3
        chat.FILE_CHARS_TOTAL = 3
        msgs2 = chat.build_messages(src2.read_session(sid2), lang="zh",
                                    media_root=root2)
    finally:
        chat.FILE_CHARS_PER_FILE, chat.FILE_CHARS_TOTAL = old_per, old_total
    # 这一场以 AI 回答结尾：旧附件在**前一条**用户消息里，最新一条在最后
    users = [m for m in msgs2 if m["role"] == "user"]
    check("正文已省略" in users[0]["content"],
          "更旧的文件只留一行占位", users[0]["content"][:80])
    check("内容1" in users[-1]["content"], "最新一份文件完整带上")

    # 页面渲染图：最多 12 张、按页码排序、文字里注明
    rendered = live_files.validate_files(
        [{"data": b64(MATH_PDF), "name": "math.pdf"}])[0]
    one = rendered["page_images"][0]["data"]
    srcp = LiveSource(tmp / "live5")
    sidp = srcp.create_session()
    rootp = tmp / "media6"
    midp = "2" * 32
    prep = [{
        "data": b"%PDF-1.4", "name": "math.pdf", "ext": "pdf",
        "kind": "pdf", "mime": "application/pdf", "text": "公式",
        "chars": 2, "pages": 15, "note": "math", "truncated": False,
        "page_images": [{"page": i, "data": one, "w": 1600, "h": 1200}
                        for i in range(1, 16)],
    }]
    recs = live_files.save_files(rootp, sidp, midp, prep)
    srcp.append_message(sidp, "human", "看公式", id=midp, files=recs)
    msgs3 = chat.build_messages(srcp.read_session(sidp), lang="zh",
                                media_root=rootp)
    content = msgs3[-1]["content"]
    check(isinstance(content, list), "带页面图时 content 变成数组")
    imgs = [p for p in content if p.get("type") == "image_url"]
    check(len(imgs) == 12, "最多只发 12 页", str(len(imgs)))
    body_text = "".join(p.get("text") or "" for p in content
                        if p.get("type") == "text")
    check("第 1, 2, 3" in body_text and "以图片附上" in body_text,
          "提示词里列出页码", body_text[-60:])


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="live-files-test-") as raw:
        tmp = Path(raw)
        test_text()
        test_office()
        test_pdf()
        test_validate()
        test_save(tmp / "s5")
        (tmp / "s5").mkdir(parents=True, exist_ok=True)
        test_blocks(tmp / "s6")
        test_chat(tmp / "s7")

    print()
    if failures:
        print("[FAIL] %d 项失败：" % len(failures))
        for name in failures:
            print("  -", name)
        return 1
    print("[PASS] 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
