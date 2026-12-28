"""把用户发上来的文件**解析成文字** —— 只认字节，不认扩展名。

为什么单独一层
--------------
``live_files.py`` 管「这个文件能不能收、存到哪」；这里只管
「字节 → 一段可供模型阅读的文字」。两者失败方式不同：那边是**输入问题**
（太大、太多、类型不对），这边是**内容问题**（加密、损坏、扫描件、
Office 压缩包结构奇怪）。

三条现实约束
------------
1. **不引第三方 Office 库**：docx / xlsx / pptx 本质都是 zip + XML，
   标准库 ``zipfile`` + ``ElementTree`` 足够。代价是要自己处理命名空间、
   共享字符串、单元格坐标这些细节。
2. **PDF 用 pypdfium2**（Chrome 的 PDFium 引擎）：中文和数学符号的抽取
   明显好于纯 Python 的 pypdf，许可证 Apache-2.0 / BSD-3 可闭源分发。
   它是**惰性导入**的 —— 没装时其他类型照常可用，只有 PDF 报明确错误。
3. **公式会被压平成一行**：PDF 里公式是一堆独立定位的字形，抽取工具
   只能按坐标顺序把它们串起来。分式、长根号、矩阵必然失真。我们的责任是
   **如实标注**（``note="math"``），而不是假装能还原 LaTeX。

信任边界和 ``media.py`` 一致：客户端给的 mime / 扩展名只是提示，
真正决定用哪个解析器的是**文件头**。
"""

from __future__ import annotations

import io
import re
import zipfile
from xml.etree import ElementTree as ET

from .errors import UserValueError

#: 保存/回传给模型的文字上限。再长的文档对对话没有帮助，只烧 token。
TEXT_LIMIT = 500_000

#: PDF 最多读多少页。整本教材几百页，300 页已经足够回答「总结第 2 章」。
PDF_MAX_PAGES = 300

#: 一份 PDF 最多挑几页转成图片发给视觉模型。用户定的上限是 12；
#: 而且只有「公式密集 / 没有文字层」的页才会被挑中，正常文档一页都不转。
MAX_PAGE_IMAGES = 12

#: 单页被判定为「公式页」的门槛：至少 5 个公式记号，且每万字 ≥ 60 个。
#: 实测一份数分讲义：公式页是 5–16 个记号 / 214–643 字，全部命中；
#: 纯文字页 0–2 个，不会误伤。
PAGE_MATH_HITS = 5
PAGE_MATH_DENSITY = 60

#: 一张表最多读多少格 —— 防止一份几十万行的导出表把内存吃光。
XLSX_MAX_CELLS = 200_000

#: Office 压缩包的安全上限。和 ``importer.py`` 的 zip 炸弹防护同一思路：
#: 条目数、单成员大小、压缩比、总解压量，四条都要卡。
ZIP_MAX_ENTRIES = 2000
ZIP_MEMBER_MAX = 64 * 1024 * 1024
ZIP_TOTAL_MAX = 256 * 1024 * 1024
ZIP_MAX_RATIO = 200

#: 扩展名 → 解析器种类。**白名单**：不在表里的一律拒收。
#: 故意不收 .html / .svg / .exe —— 它们要么能在浏览器里执行，
#: 要么根本不是文字。
KIND_OF_EXT: dict[str, str] = {
    # 纯文本
    "txt": "text", "md": "text", "markdown": "text",
    "csv": "text", "tsv": "text", "json": "text", "jsonl": "text",
    "log": "text", "xml": "text", "yaml": "text", "yml": "text",
    "ini": "text", "toml": "text", "tex": "text",
    # 代码
    "py": "text", "js": "text", "mjs": "text", "ts": "text",
    "tsx": "text", "jsx": "text", "java": "text", "c": "text",
    "cc": "text", "cpp": "text", "h": "text", "hpp": "text",
    "cs": "text", "go": "text", "rs": "text", "rb": "text",
    "php": "text", "swift": "text", "kt": "text", "sql": "text",
    "sh": "text", "bat": "text", "ps1": "text",
    # 文档
    "pdf": "pdf", "docx": "docx", "xlsx": "xlsx", "pptx": "pptx",
}

#: 扩展名 → 存盘/回传用的 MIME。
MIME_OF_EXT: dict[str, str] = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument"
            ".wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument"
            ".spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument"
            ".presentationml.presentation",
}

#: docx / xlsx / pptx 各自的「主目录」。用来确认这确实是一个 Office 文件，
#: 而不是恰好叫 .docx 的任意 zip。
OOXML_MAIN = {
    "docx": "word/document.xml",
    "xlsx": "xl/workbook.xml",
    "pptx": "ppt/presentation.xml",
}


def ext_of(name: str) -> str:
    """取小写扩展名；没有扩展名返回空串。"""
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base else ""


def kind_of(name: str) -> str:
    """按扩展名判断解析器；不支持返回空串。**只用于选路**，不用于信任。"""
    return KIND_OF_EXT.get(ext_of(name), "")


def sniff(name: str, data: bytes) -> str:
    """按**文件头**确认类型；对不上就抛 ``live.file_bad_type``。

    扩展名只决定「想用哪个解析器」，真正的门槛在这里：
    把 exe 改名成 .pdf 会在这一步被挡住。
    """
    kind = kind_of(name)
    if not kind:
        raise UserValueError(
            "live.file_bad_type",
            "不支持的文件类型：%s" % (ext_of(name) or "（无扩展名）"),
            name=str(name or ""), ext=ext_of(name))

    if kind == "text":
        if b"\x00" in data[:8192]:
            raise UserValueError(
                "live.file_bad_type",
                "%s 看起来不是文本文件" % str(name or ""), name=str(name or ""))
        return kind

    if kind == "pdf":
        # PDF 规范允许文件头前有少量垃圾字节，但 %PDF- 必须在前 1KB 内。
        if b"%PDF-" not in data[:1024]:
            raise UserValueError(
                "live.file_bad_type",
                "%s 不是有效的 PDF" % str(name or ""), name=str(name or ""))
        return kind

    # OOXML：必须是 zip，且带 [Content_Types].xml 与本类型的主目录。
    if data[:4] != b"PK\x03\x04" and data[:4] != b"PK\x05\x06":
        raise UserValueError(
            "live.file_bad_type",
            "%s 不是有效的 Office 文件" % str(name or ""), name=str(name or ""))
    try:
        with _zip(data) as zf:
            names = set(zf.namelist())
    except UserValueError:
        raise
    if "[Content_Types].xml" not in names or OOXML_MAIN[kind] not in names:
        raise UserValueError(
            "live.file_bad_type",
            "%s 不是有效的 %s 文件" % (str(name or ""), ext_of(name)),
            name=str(name or ""))
    return kind


def extract(name: str, data: bytes) -> dict:
    """解析一个文件，返回::

        {"text": str, "chars": int, "pages": int,
         "note": "" | "scanned" | "math", "truncated": bool,
         "candidate_pages": [int]}

    ``note`` 是给界面和提示词用的**机器可读标记**，不是人话句子：
    界面按语言翻译，模型侧由 ``chat.py`` 补一句说明。

    ``candidate_pages`` 只对 PDF 有意义：这些页的文字「不可信」或
    「根本没有」，应该渲染成图片交给视觉模型（见 ``pdf_pages.py``）。
    """
    kind = sniff(name, data)

    pages = 0
    candidates: list[int] = []
    if kind == "text":
        text = _decode_text(data)
    elif kind == "pdf":
        text, pages, candidates = _pdf_text(data)
    elif kind == "docx":
        text = _docx_text(data)
    elif kind == "xlsx":
        text = _xlsx_text(data)
    elif kind == "pptx":
        text = _pptx_text(data)
    else:                                   # sniff() 已经挡住了，防御性兜底
        raise UserValueError("live.file_bad_type",
                             "不支持的文件类型", name=str(name or ""))

    text = _clean(text)
    note = ""
    if kind == "pdf":
        # 文字层几乎为空的 PDF 基本可以断定是扫描件 —— 里面是整页图片，
        # 任何文本抽取都拿不到东西。如实告诉用户，别让模型瞎猜。
        if pages > 0 and len(text) < 50:
            note = "scanned"
        elif _looks_mathematical(text):
            note = "math"
    elif kind in OOXML_MAIN:
        # 整份 Office 文档几乎抽不出字：多半是整页截图或公式图片拼的
        # PPT（实测发现数学课件的幻灯片就是这种）。和扫描件同一种提示。
        if len(text) < 50 and len(data) > 10 * 1024:
            note = "scanned"
        elif _looks_mathematical(text):
            note = "math"

    truncated = len(text) > TEXT_LIMIT
    if truncated:
        text = text[:TEXT_LIMIT]
    return {
        "text": text,
        "chars": len(text),
        "pages": pages,
        "note": note,
        "truncated": truncated,
        "candidate_pages": candidates,
    }


# ── 纯文本 ────────────────────────────────────────────────────────────


def _decode_text(data: bytes) -> str:
    """UTF-8 优先，其次 GB18030。

    中文 Windows 上的 txt / csv 很多是 GBK 系编码（Excel 导出的 CSV 尤其），
    只试 UTF-8 会让一批「看起来正常」的文件报「不是文本」。
    """
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", errors="replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("gb18030")
    except UnicodeDecodeError:
        # 两种都失败：按 UTF-8 宽松解码 —— 保留能读的部分，别整份丢掉。
        return data.decode("utf-8", errors="replace")


# ── Office：先安全地打开 zip ──────────────────────────────────────────


def _zip(data: bytes) -> zipfile.ZipFile:
    """打开 zip 并做炸弹防护；不合格抛 ``live.file_corrupt``。"""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        infos = zf.infolist()
    except (zipfile.BadZipFile, OSError, ValueError):
        raise UserValueError("live.file_corrupt",
                             "这个 Office 文件的结构是坏的") from None

    if len(infos) > ZIP_MAX_ENTRIES:
        raise UserValueError("live.file_corrupt",
                             "文件里的条目太多（%d）" % len(infos))

    total = 0
    for info in infos:
        if info.flag_bits & 0x1:
            raise UserValueError("live.file_encrypted",
                                 "这个文件有密码保护，读不了")
        if info.file_size > ZIP_MEMBER_MAX:
            raise UserValueError("live.file_corrupt", "文件里有超大条目")
        if info.compress_size and info.file_size / info.compress_size > ZIP_MAX_RATIO:
            raise UserValueError("live.file_corrupt", "文件压缩比异常")
        total += info.file_size
        if total > ZIP_TOTAL_MAX:
            raise UserValueError("live.file_corrupt", "解压后的体积超限")
    return zf


def _member(zf: zipfile.ZipFile, name: str) -> bytes | None:
    """读一个成员；不存在返回 ``None``。"""
    try:
        return zf.read(name)
    except KeyError:
        return None
    except (zipfile.BadZipFile, OSError, ValueError):
        return None


def _xml(raw: bytes | None):
    """宽容地解析 XML：坏文档返回 ``None``，不炸整条消息。"""
    if not raw:
        return None
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        return None


def _local(tag: str) -> str:
    """``{namespace}tag`` → ``tag``。Office 各版本命名空间不同，只认本地名。"""
    return tag.rsplit("}", 1)[-1]


# ── docx ──────────────────────────────────────────────────────────────


def _docx_text(data: bytes) -> str:
    with _zip(data) as zf:
        parts = ["word/document.xml"]
        # 页眉页脚、脚注尾注也是正文的一部分（论文里的参考文献常在尾注）。
        names = set(zf.namelist())
        for prefix in ("word/footnotes", "word/endnotes"):
            if prefix + ".xml" in names:
                parts.append(prefix + ".xml")
        for name in sorted(names):
            if re.match(r"word/(header|footer)\d*\.xml$", name):
                parts.append(name)

        out: list[str] = []
        for name in parts:
            root = _xml(_member(zf, name))
            if root is None:
                continue
            out.append(_walk_word(root))
        return "\n\n".join(x for x in out if x.strip())


def _walk_word(root) -> str:
    """按 XML 顺序走一遍，把 WordprocessingML 的文本节点拼成段落。

    表格用 `` | `` 分隔单元格、段落之间空一行 —— 这是纯文本里最能
    保留表格骨架的写法，模型也读得懂。

    为什么用递归而不是 ``iter()`` 平铺：``iter()`` 是**前序**，
    拿不到「一个段落结束」的时刻，段落分隔符会插到文字前面，
    表格单元格里的换行还会把 ``Alpha | Beta`` 拆开。
    """
    out: list[str] = []

    def walk(node, in_cell: bool = False) -> None:
        tag = _local(node.tag)
        if tag == "t":
            if node.text:
                out.append(node.text)
            return
        if tag == "tab":
            out.append("\t")
            return
        if tag in ("br", "cr"):
            out.append(" " if in_cell else "\n")
            return
        if tag == "tc":
            # 单元格内部的段落用空格连起来，整体以 `` | `` 结尾
            texts = [t.text or "" for t in node.iter() if _local(t.tag) == "t"]
            joined = " ".join(x for x in texts if x.strip())
            if joined:
                out.append(joined)
            out.append(" | ")
            return
        if tag == "tr":
            for child in node:
                walk(child, in_cell)
            out.append("\n")
            return
        if tag == "p":
            for child in node:
                walk(child, in_cell)
            out.append(" " if in_cell else "\n\n")
            return
        for child in node:
            walk(child, in_cell)

    walk(root)
    return "".join(out)


# ── xlsx ──────────────────────────────────────────────────────────────


def _xlsx_text(data: bytes) -> str:
    with _zip(data) as zf:
        shared = _shared_strings(_member(zf, "xl/sharedStrings.xml"))
        sheets = _sheet_parts(zf)
        out: list[str] = []
        cells = 0
        for title, path in sheets:
            raw = _member(zf, path)
            root = _xml(raw)
            if root is None:
                continue
            lines, used = _sheet_rows(root, shared, XLSX_MAX_CELLS - cells)
            cells += used
            out.append("## Sheet: %s\n%s" % (title, "\n".join(lines)))
            if cells >= XLSX_MAX_CELLS:
                out.append("…（表格太大，后面的行已省略）")
                break
        return "\n\n".join(out)


def _shared_strings(raw: bytes | None) -> list[str]:
    root = _xml(raw)
    if root is None:
        return []
    out: list[str] = []
    for si in root:
        if _local(si.tag) != "si":
            continue
        out.append("".join(t.text or "" for t in si.iter()
                           if _local(t.tag) == "t"))
    return out


def _sheet_parts(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    """``[(sheet 名, zip 内路径)]``，顺序按工作簿里的标签顺序。"""
    book = _xml(_member(zf, "xl/workbook.xml"))
    rels = _xml(_member(zf, "xl/_rels/workbook.xml.rels"))
    if book is None or rels is None:
        return []

    targets: dict[str, str] = {}
    for rel in rels:
        if _local(rel.tag) != "Relationship":
            continue
        rid = rel.get("Id") or ""
        target = (rel.get("Target") or "").replace("\\", "/")
        if target.startswith("/"):
            path = target.lstrip("/")
        else:
            path = "xl/" + target
        targets[rid] = path

    out: list[tuple[str, str]] = []
    for node in book.iter():
        if _local(node.tag) != "sheet":
            continue
        rid = ""
        for key, value in node.attrib.items():
            if _local(key) == "id":
                rid = value
        path = targets.get(rid)
        if path:
            out.append((node.get("name") or path, path))
    return out


_CELL_REF = re.compile(r"^([A-Z]+)")


def _col_index(ref: str) -> int:
    """``C12`` → 2（从 0 起）。拿不到就返回 -1。"""
    hit = _CELL_REF.match(str(ref or "").upper())
    if not hit:
        return -1
    n = 0
    for ch in hit.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _sheet_rows(root, shared: list[str], budget: int) -> tuple[list[str], int]:
    lines: list[str] = []
    used = 0
    for row in root.iter():
        if _local(row.tag) != "row":
            continue
        if used >= budget:
            break
        cells: dict[int, str] = {}
        auto = 0
        for cell in row:
            if _local(cell.tag) != "c":
                continue
            idx = _col_index(cell.get("r") or "")
            if idx < 0:
                idx = auto
            auto = idx + 1
            cells[idx] = _cell_value(cell, shared)
            used += 1
            if used >= budget:
                break
        if cells:
            width = max(cells) + 1
            lines.append("\t".join(cells.get(i, "") for i in range(width)))
    return lines, used


def _cell_value(cell, shared: list[str]) -> str:
    kind = cell.get("t") or "n"
    if kind == "inlineStr":
        return "".join(t.text or "" for t in cell.iter()
                       if _local(t.tag) == "t")
    raw = ""
    for node in cell:
        if _local(node.tag) == "v":
            raw = node.text or ""
            break
    if kind == "s":
        try:
            return shared[int(raw)]
        except (ValueError, IndexError):
            return ""
    if kind == "b":
        return "TRUE" if raw == "1" else "FALSE"
    return raw


# ── pptx ──────────────────────────────────────────────────────────────


def _pptx_text(data: bytes) -> str:
    with _zip(data) as zf:
        names = zf.namelist()
        slides = sorted(
            (n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)),
            key=_slide_no)
        notes = sorted(
            (n for n in names if re.match(r"ppt/notesSlides/notesSlide\d+\.xml$", n)),
            key=_slide_no)
        out: list[str] = []
        for name in slides:
            root = _xml(_member(zf, name))
            if root is None:
                continue
            out.append("--- Slide %d ---\n%s"
                       % (_slide_no(name), _walk_drawing(root)))
        for name in notes:
            root = _xml(_member(zf, name))
            if root is None:
                continue
            body = _walk_drawing(root).strip()
            if body:
                out.append("--- Notes %d ---\n%s" % (_slide_no(name), body))
        return "\n\n".join(out)


def _slide_no(name: str) -> int:
    hit = re.search(r"(\d+)\.xml$", name)
    return int(hit.group(1)) if hit else 0


def _walk_drawing(root) -> str:
    """DrawingML 的正文在 ``a:p`` / ``a:t`` 里，一张幻灯片按段落换行。"""
    out: list[str] = []
    for node in root.iter():
        tag = _local(node.tag)
        if tag == "t" and node.text:
            out.append(node.text)
        elif tag == "br":
            out.append("\n")
        elif tag == "p":
            out.append("\n")
    return "".join(out)


# ── PDF ───────────────────────────────────────────────────────────────


def _pdf_text(data: bytes) -> tuple[str, int, list[int]]:
    """PDF → 文字。返回 ``(text, 页数, 建议转图片的页码)``。

    加密 / 损坏都变成带码的人话；单页坏了只跳过那一页。
    """
    try:
        import pypdfium2 as pdfium          # 惰性导入：没装时别的类型照常
    except Exception as exc:                # noqa: BLE001  冻结版缺 DLL 也走这里
        raise UserValueError(
            "live.file_pdf_unsupported",
            "这台机器上的 PDF 引擎不可用（%s）" % exc) from None

    try:
        doc = pdfium.PdfDocument(data)
    except Exception as exc:                # noqa: BLE001
        message = str(exc).lower()
        if "password" in message or "encrypt" in message:
            raise UserValueError("live.file_encrypted",
                                 "这个 PDF 有密码保护，读不了") from None
        raise UserValueError("live.file_corrupt",
                             "这个 PDF 打不开") from None

    try:
        pages = len(doc)
        if pages <= 0:
            raise UserValueError("live.file_corrupt", "这个 PDF 没有页面")
        limit = min(pages, PDF_MAX_PAGES)
        page_texts: list[str] = []
        for i in range(limit):
            try:
                textpage = doc[i].get_textpage()
            except Exception:               # noqa: BLE001  单页坏了不放弃整份
                page_texts.append("")
                continue
            try:
                count = textpage.count_chars()
                page_texts.append(textpage.get_text_range(0, count))
            except Exception:               # noqa: BLE001
                page_texts.append("")
        return ("\n".join(page_texts), pages, _candidate_pages(page_texts))
    finally:
        try:
            doc.close()
        except Exception:                   # noqa: BLE001
            pass


def _candidate_pages(page_texts: list[str]) -> list[int]:
    """挑出「应该让模型看图」的页码（1 起）。

    两判据，对应两种文字失效的情况：

    1. **整份没有文字层**（扫描件）→ 前面的页整页转图。
    2. **单页文字不可信**：公式记号多且密。注意公式不是「没有文字」——
       它们是有文字的，只是顺序和符号乱掉了，所以必须按**记号密度**
       判断，而不是按「有没有字」判断。

    只取前 ``MAX_PAGE_IMAGES`` 页（按阅读顺序），不按密度排序 ——
    「总结第 2 节」这类问题需要的是靠前的页，不是最花的那几页。
    """
    if not page_texts:
        return []
    total_chars = sum(len(t.strip()) for t in page_texts)
    if total_chars < 50:
        return list(range(1, min(len(page_texts), MAX_PAGE_IMAGES) + 1))

    out: list[int] = []
    for i, text in enumerate(page_texts, 1):
        if len(text) < 40:
            continue
        hits = len(_MATH_TOKEN.findall(text))
        if (hits >= PAGE_MATH_HITS
                and hits / len(text) * 10000 >= PAGE_MATH_DENSITY):
            out.append(i)
            if len(out) >= MAX_PAGE_IMAGES:
                break
    return out


# ── 统一的清洗与公式检测 ──────────────────────────────────────────────


def _clean(text: str) -> str:
    """换行归一、去控制字符、压缩空行、去每行尾空白。"""
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch if ch == "\n" or ch == "\t"
                   else (ch if ch.isprintable() else "")
                   for ch in text)
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


#: 公式里的典型记号。**为什么不用「希腊字母比例」**：实测一份数分讲义
#: 里希腊字母只占 0.6%，公式主要是拉丁字母和括号（``A f x x ( )``），
#: 按字母比例判断会漏掉。而积分号、极限、微分号、减号这些在正文里几乎
#: 不出现 —— 实测同一批样本：数分 PDF 每万字 86 个，演讲稿和笔记 0 个。
_MATH_TOKEN = re.compile(
    r"[∫∑∏√≤≥≠≈∞∂∇−±×÷∈∉⊂⊆∪∩⇒⇔]|\blim\b|\bd[xyzt]\b")


def _looks_mathematical(text: str) -> bool:
    """每万字出现 10 个以上公式记号，就认为这是一份带公式的文档。

    用途只是**提示**（卡片上写一句「公式可能被压平」），不参与正确性判断。
    阈值取得很宽：正文里偶尔出现 ± 或「dx」不会触发。
    """
    if len(text) < 200:                     # 太短的文件不下结论
        return False
    hits = len(_MATH_TOKEN.findall(text))
    return hits / len(text) * 10000 >= 10
