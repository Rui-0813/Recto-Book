"""把 ChatGPT / Claude 的导出文件变成「内部会话文件」。

数据来源是四道可替换接缝之一（见 ``sources/base.py``）。这个模块是
**入口侧**的适配器：不管外面是 Claude 的 ``chat_messages`` 还是 ChatGPT
的 ``mapping`` 树，最后都写成同一种东西 ——

    library/imports/<sid>.jsonl

    第一行  {"type":"meta", ...}      书名、对话列表、统计
    之后每行 {"id","role","text","ts"} 一条消息

之后由 ``sources/imported.py`` 当普通来源读，上层完全不知道它是导入的。

三条设计约束
------------
1. **稳定 ID**：块 ID 是 ``<消息id>:0``，标注锚在它上面。消息 id 必须
   由内容确定性算出（不能 uuid4），否则同一份文件重新导入，标注全错位。
2. **一段对话 = 一本书**（2026-11-03 修订；此前是「一份文件一本」）。
   ChatGPT 的真实导出一个 ``conversations.json`` 装全部会话，所以每段
   对话各写一本 ``library/imports/<sid>.jsonl``。旧版把多段对话合成一本
   的书仍可读，但**不再原地更新** —— 重新导入会生成独立书，旧书由用户
   自行删除。
3. **sid 内容寻址到单段对话**：``sha256(对话 key + 正文)[:32]`` ——
   同一段对话重复导入仍然判重，正文变长则 sid 变。
   续聊更新走 upsert：同一个 ``source_id`` 命中**单对话**旧书时沿用旧
   sid 原地重写，标注锚点不会失效；命中旧的多对话合并书则视为未命中。

解析是**一次性**的：导出可能有上百 MB，书架每次请求都重解析会拖垮界面。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import threading
import urllib.parse
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from . import media
from .errors import UserValueError

#: 规范化文件的格式版本。以后字段变了靠它判断。
FORMAT_VERSION = 1

#: 原始上传上限（浏览器传上来的 json / zip 字节数）。
MAX_RAW_BYTES = 256 * 1024 * 1024
#: 解压后的 JSON 上限。``json.loads`` 之后内存还要再放大数倍，
#: 所以这里不能贴着机器内存的极限来。
MAX_JSON_BYTES = 512 * 1024 * 1024
#: zip 成员数量与压缩比上限 —— 防 zip 炸弹（宁可拒绝一个正常的大包，
#: 也不要让进程被一个 42.zip 拖死）。
MAX_ZIP_ENTRIES = 5000
MAX_ZIP_RATIO = 200
#: 嵌套 zip 最多往下挖几层。Privacy Portal 是「外层 zip → 对话 zip → json」，
#: 四层足够；再深就说明是刻意构造的压缩包。
MAX_ZIP_DEPTH = 4

#: 分片文件名：``conversations-000.json`` / ``conversations_001.json``。
_SHARD_RE = re.compile(r"^conversations?[-_](\d+)\.json$", re.IGNORECASE)

#: ChatGPT 正文里夹带的私有区控制字符（U+E200–U+E204），真实导出里一定会出现：
#:   ``\ue200cite\ue202turn0search3\ue201``  引用元数据 —— 整段删掉，用户看不到
#:   ``\ue203……\ue204``                    引用高亮范围 —— 只剥壳、正文保留
#: 证据：sanand0/openai-conversations 的 private-unicode-control-characters.md
#: 与真实样本（Amazon Nova / Seoul weather）。不处理的话正文里会冒出
#: ``\ue200cite\ue202turn0search3\ue201`` 这种乱码。
_CTRL_REF_RE = re.compile("\ue200.*?\ue201", re.S)
_CTRL_HIDDEN_RE = re.compile("\ue203(.*?)\ue204", re.S)
_CTRL_ANY_RE = re.compile("[\ue200-\ue204]")

#: 只有这些接收方的消息才是读者看到的正文。真实导出里会出现发给插件的
#: 调用：``web``（搜索）、``browser``（浏览）、``dalle.text2im``（画图）、
#: ``python``（代码解释器）—— 它们的内容是 ``search("…")`` 这类指令，
#: 不是书里该有的句子。宁可漏掉一个怪插件，也别把工具调用印进书里。
_READER_RECIPIENTS = {"", "all", "assistant"}

#: 图片指针在中间表示里的写法：``![图片](asset:<scheme>://<id>)``。
#: 它只是**导入过程中的临时 token**，写盘前必须换成 ``/media/...`` 或
#: 本地化占位文字，库里不会留下 ``asset:``。
_ASSET_TOKEN_RE = re.compile(r"!\[图片\]\(asset:([^)\s]+)\)")

#: GenUI ``<AsyncImage src="asset:..."/>`` 里的图片 token（分享链接的搜图
#: 插图 / 生成图）。同一个 assets 表：找到图就换成 ``src="/media/..."``；
#: 找不到就删掉 src 属性，组件退回查询词占位框（仍可右键补图）。
_ASSET_SRC_RE = re.compile(r'src="asset:([^"\s]+)"')

#: 从 ChatGPT 导出包里最多搬多少张图。和张数一起限制总字节 ——
#: 用户可能把整本扫描版 PDF 当附件导出，不能全塞进书库。
MAX_IMPORT_IMAGES = 80
MAX_IMPORT_IMAGE_TOTAL = 48 * 1024 * 1024

#: 导出包里只有指针、没有图片字节时显示的占位（按界面语言）。
_MISSING_IMAGE = {
    "zh": "（图片没有包含在导出文件中）",
    "en": "(this image is not included in the export)",
}

#: 正文里「图片位」的写法：已经落地的本地图 ``/media/...``，或下载失败
#: 保留的远程链接。书签补图时靠它和缺图占位**按出现顺序**对齐。
_IMAGE_SLOT_RE = re.compile(r"!?\[[^\]]*\]\(((?:https?://|/media/)[^)\s]+)\)")

#: 任一种语言的缺图占位 —— 书里写的是导入当时界面语言的版本。
_MISSING_IMAGE_RE = re.compile(
    "|".join(re.escape(v) for v in _MISSING_IMAGE.values()))

#: 文件名像这些的时候，用「导入的对话」而不是拿它当书名。
_GENERIC_STEMS = {"conversations", "conversation", "chat", "chats",
                  "export", "data", "messages"}

#: 写盘串行化。两个导入请求同时写同一个 sid 时，后到的会发现文件已存在。
_WRITE_LOCK = threading.Lock()


# ── 小工具 ────────────────────────────────────────────────────────────


def _clip(text: str, n: int) -> str:
    """压掉换行与多余空白，按字数截断。"""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return s if len(s) <= n else s[:n].rstrip() + "…"


def _iso_ts(value) -> str:
    """把 epoch 数字 / ISO 字符串统一成 ``YYYY-MM-DDTHH:MM:SS.mmmZ``。

    导出文件里的时间戳形状很杂（ChatGPT 是 float epoch，Claude 是 ISO，
    用户的样本干脆没有）。解析不了就返回空串 —— 书架允许没有时间。
    """
    if value is None or value == "":
        return ""
    dt: datetime | None = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return ""
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            return ""
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return ""
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
    if dt is None:
        return ""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _role_of(value: str) -> str:
    value = str(value or "").strip().lower()
    if value in ("human", "user"):
        return "human"
    if value == "assistant":
        return "assistant"
    return ""


# ── 识别 zip / json ───────────────────────────────────────────────────


def detect_kind(head: bytes) -> str:
    """只看开头几个字节判断容器类型：``zip`` / ``json`` / 空串。"""
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        return "zip"
    if head[:3] == b"\xef\xbb\xbf":
        head = head[3:]
    stripped = head.lstrip(b" \t\r\n")
    if stripped[:1] in (b"[", b"{"):
        return "json"
    return ""


def _entry_name(info: zipfile.ZipInfo) -> str:
    """zip 成员的文件名（去掉目录，统一分隔符）。"""
    return info.filename.replace("\\", "/").rsplit("/", 1)[-1]


def _entry_dir(info: zipfile.ZipInfo) -> str:
    """成员所在的目录；根目录返回空串。

    注意 ``"a.json".rsplit("/", 1)[0]`` 会得到 ``"a.json"`` 本身 ——
    不判一下的话，根目录里的每个分片都会被当成独立目录。
    """
    name = info.filename.replace("\\", "/")
    return name.rsplit("/", 1)[0].lower() if "/" in name else ""


def _read_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    """读一个 zip 成员，带加密 / 大小 / 压缩比三道闸。"""
    if info.flag_bits & 0x1:
        raise UserValueError("import.zip_encrypted",
                             "这个压缩包有密码，无法读取")
    if info.file_size > MAX_JSON_BYTES:
        raise UserValueError("import.zip_too_large",
                             "解压后的对话文件过大", size=info.file_size)
    if info.compress_size > 0 and \
            info.file_size / info.compress_size > MAX_ZIP_RATIO:
        raise UserValueError("import.zip_too_large",
                             "压缩比异常，已拒绝解析")
    try:
        with zf.open(info) as fh:
            data = fh.read(MAX_JSON_BYTES + 1)
    except (zipfile.BadZipFile, RuntimeError, OSError, ValueError):
        raise UserValueError("import.bad_zip",
                             "压缩包里的对话文件读不出来")
    if len(data) > MAX_JSON_BYTES:
        raise UserValueError("import.zip_too_large",
                             "解压后的对话文件过大")
    return data


def _open_zip(raw: bytes) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(raw))
    except (zipfile.BadZipFile, OSError, ValueError):
        raise UserValueError("import.bad_zip",
                             "这个文件不是有效的 zip 压缩包")


def _asset_meta(zf: zipfile.ZipFile, infos: list[zipfile.ZipInfo]
                ) -> dict[str, dict]:
    """读导出包里的 ``library_files.json``，按文件 id 建索引。

    Privacy Portal 导出的 ``.dat`` 文件名不带扩展名，光看文件名分不清
    PNG 和 PDF；这张表里有 ``mime_type`` / ``file_name``，以它为准。
    文件不在或格式不认识就返回空表 —— 后面还有 magic bytes 兜底。
    """
    meta: dict[str, dict] = {}
    lookup = {_entry_name(i).lower(): i for i in infos}
    for name in ("library_files.json", "conversation_asset_file_names.json"):
        info = lookup.get(name)
        if info is None:
            continue
        try:
            data = json.loads(_read_member(zf, info).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, UserValueError, OSError):
            continue
        if name == "library_files.json":
            rows = data.get("files") if isinstance(data, dict) else data
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                key = _pointer_key(str(row.get("file_id") or ""))
                if key:
                    meta[key] = {
                        "mime": str(row.get("mime_type") or ""),
                        "name": str(row.get("file_name") or ""),
                    }
        elif isinstance(data, dict):
            # 成员名 → 原始文件名。只用来补 name，不参与类型判断。
            for member, original in data.items():
                key = _pointer_key(str(member))
                if key and key in meta and isinstance(original, str):
                    meta[key]["name"] = original
    return meta


def _collect_assets(zf: zipfile.ZipFile,
                    infos: list[zipfile.ZipInfo]) -> dict[str, dict]:
    """把 ZIP 里的图片资产读成 ``{key: {data, mime, name}}``。

    只认图片（magic bytes），PDF / 音频等一律跳过；单张 6 MB、
    总计 48 MB、最多 80 张。**不落盘** —— 写盘在 ``import_bytes``
    知道最终 sid 之后才发生。
    """
    meta = _asset_meta(zf, infos)
    assets: dict[str, dict] = {}
    total = 0
    for info in infos:
        if len(assets) >= MAX_IMPORT_IMAGES or total >= MAX_IMPORT_IMAGE_TOTAL:
            break
        name = _entry_name(info).lower()
        if not name.endswith((".dat", ".png", ".jpg", ".jpeg",
                              ".gif", ".webp")):
            continue
        key = _pointer_key(name)
        hint = meta.get(key) or {}
        mime_hint = str(hint.get("mime") or "").lower()
        if mime_hint and not mime_hint.startswith("image/"):
            continue
        if info.file_size > media.MAX_IMAGE_BYTES:
            continue
        try:
            with zf.open(info) as fh:
                head = fh.read(16)
        except (OSError, zipfile.BadZipFile, RuntimeError):
            continue
        mime = media.sniff_image_mime(head)
        if mime not in media.IMAGE_MIMES:
            continue
        if total + info.file_size > MAX_IMPORT_IMAGE_TOTAL:
            break
        try:
            data = _read_member(zf, info)
        except UserValueError:
            continue
        # 头可能是对的、后面被截断；读完再嗅一次，避免写坏图。
        mime = media.sniff_image_mime(data)
        if mime not in media.IMAGE_MIMES:
            continue
        assets[key] = {
            "data": data,
            "mime": mime,
            "name": str(hint.get("name") or ""),
        }
        total += len(data)
    return assets


def _read_zip(raw: bytes, depth: int = 0, *, with_assets: bool = False
              ) -> tuple[list[tuple[str, bytes]], dict[str, dict]]:
    """把 zip 展开成若干 ``(成员名, JSON 字节)`` —— **不解压到磁盘**。

    官方导出有三代容器，这里都认：

    * 单文件：``conversations.json``（老导出，也是 Claude 的形）
    * 分片：``conversations-000.json``、``-001.json`` …（账号大了会切）
    * 嵌套：Privacy Portal 的 ``Conversations__<id>-chatgpt-0001.zip``
      外面还套着一层，旁边并排放着 ``Ads__`` / ``Files__`` 的 zip

    分片必须**全部**读进来。只取最大的一片会静默截断用户的对话 ——
    界面显示「导入成功」，实际少了几百章，比直接报错危险得多。
    """
    zf = _open_zip(raw)
    with zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > MAX_ZIP_ENTRIES:
            raise UserValueError("import.zip_too_large",
                                 "压缩包里的文件太多，已拒绝解析",
                                 entries=len(infos))

        # 真正导入时才读图片；预览只要对话正文，别为 100 MB 的附件买单。
        assets = _collect_assets(zf, infos) if with_assets else {}

        # 1) 分片。按所在目录分组，取分片最多的一组 —— 万一包里混了
        #    两份导出，也不会把两套分片交错成一本乱书。
        by_dir: dict[str, list[tuple[int, zipfile.ZipInfo]]] = {}
        for info in infos:
            m = _SHARD_RE.match(_entry_name(info))
            if m:
                by_dir.setdefault(_entry_dir(info), []).append(
                    (int(m.group(1)), info))
        if by_dir:
            group = max(by_dir.values(),
                        key=lambda g: (len(g), -min(n for n, _ in g)))
            # 按数字排序：``-010`` 必须排在 ``-002`` 后面，字典序会反过来。
            group.sort(key=lambda pair: pair[0])
            return ([(_entry_name(info), _read_member(zf, info))
                     for _, info in group], assets)

        # 2) 老格式的单文件。
        single = next((i for i in infos
                       if _entry_name(i).lower() == "conversations.json"), None)
        if single is not None:
            return ([(_entry_name(single), _read_member(zf, single))],
                    assets)

        # 3) 嵌套 zip。名字里带 conversation 的先试 —— 同一个包里的
        #    Ads__ / Files__ 通常和对话无关，别去解压它们。
        if depth < MAX_ZIP_DEPTH:
            hint: list[zipfile.ZipInfo] = []
            rest: list[zipfile.ZipInfo] = []
            for info in infos:
                if _entry_name(info).lower().endswith(".zip"):
                    (hint if "conversation" in _entry_name(info).lower()
                     else rest).append(info)
            hint.sort(key=lambda i: i.filename.lower())
            rest.sort(key=lambda i: i.filename.lower())
            for candidates, strict in ((hint, True), (rest, False)):
                errors: list[UserValueError] = []
                for info in candidates:
                    try:
                        found, child_assets = _read_zip(
                            _read_member(zf, info), depth + 1,
                            with_assets=with_assets)
                    except UserValueError as exc:
                        errors.append(exc)
                        continue
                    if found:
                        # 子包里的图片一起带上来。
                        merged = dict(child_assets)
                        merged.update(assets)
                        return found, merged
                # 对话 zip 自己坏了就报它，别退回去把 user.json 当对话读。
                if strict and errors:
                    raise errors[0]

        # 4) 兜底：最大的那个 .json（旧行为，兼容各种非官方导出）。
        jsons = [i for i in infos
                 if _entry_name(i).lower().endswith(".json")]
        if jsons:
            info = max(jsons, key=lambda i: i.file_size)
            return ([(_entry_name(info), _read_member(zf, info))], assets)

        raise UserValueError("import.zip_missing_json",
                             "压缩包里没有找到 conversations.json")


def _load_json(raw: bytes):
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise UserValueError("import.bad_json",
                             "文件不是 UTF-8 编码的 JSON")
    if not text.lstrip():
        raise UserValueError("import.bad_json", "文件是空的")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise UserValueError("import.bad_json",
                             f"JSON 格式有误（第 {exc.lineno} 行）",
                             line=exc.lineno, col=exc.colno)


# ── 两种导出格式 → 中间表示 ───────────────────────────────────────────


def _claude_text(msg: dict) -> str:
    """Claude 导出：优先 ``text``，其次 ``content`` 里的文本片段。"""
    parts: list[str] = []
    content = msg.get("content")
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                kind = part.get("type")
                if kind == "text" and isinstance(part.get("text"), str):
                    parts.append(part["text"])
                elif kind in ("image", "image_asset_pointer"):
                    parts.append("[图片]")
    text = "\n\n".join(x.strip() for x in parts if isinstance(x, str) and x.strip())
    if not text:
        fallback = msg.get("text")
        if isinstance(fallback, str):
            text = fallback
    # Claude 导出把上传文件的抽取文本放在 attachments 里 —— 那是正文的一部分。
    atts = msg.get("attachments")
    if isinstance(atts, list):
        for att in atts:
            if not isinstance(att, dict):
                continue
            extracted = att.get("extracted_content")
            if isinstance(extracted, str) and extracted.strip():
                text += "\n\n" + extracted.strip()
    return text.strip()


def _pointer_key(pointer: str) -> str:
    """把各种写法的图片指针归一成同一个 key。

    真实导出里同一个文件至少有三种写法：

    * ``file-service://file-GkoYxmw4uhs4otr2a9qX5b``
    * ``sediment://file_00000000a5a0820cb9553d5e94d472aa``
    * 压缩包成员 ``file_00000000a5a0820cb9553d5e94d472aa.dat``

    只保留最后一段，去掉 ``-`` / ``_`` 并转小写，三种写法就能对上。

    分享链接的图片 URL 有些路径最后一段是通用的 ``file``（比如 DeepSeek
    的 ``files.deepseeksvc.com/api/file?file_id=…``），这时要用查询里的
    ``file_id`` 做 key，否则所有图都会撞成同一个 "file"。
    """
    s = str(pointer or "").strip()
    if s.lower().startswith(("http://", "https://")):
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(s).query)
        except ValueError:
            qs = {}
        for key in ("file_id", "fileId"):
            vals = qs.get(key) or []
            if vals and str(vals[0]).strip():
                s = str(vals[0]).strip()
                break
        else:
            if "://" in s:
                s = s.split("://", 1)[1]
    elif "://" in s:
        s = s.split("://", 1)[1]
    s = s.split("?", 1)[0].split("#", 1)[0].rsplit("/", 1)[-1]
    s = re.sub(r"\.(?:dat|png|jpg|jpeg|gif|webp)$", "", s, flags=re.I)
    return re.sub(r"[^A-Za-z0-9]", "", s).lower()


def _image_pointer(part) -> str:
    """从 ``image_asset_pointer`` 片段里取出可解析的指针。"""
    if not isinstance(part, dict):
        return ""
    pointer = part.get("asset_pointer")
    if not isinstance(pointer, str):
        pointer = part.get("image_asset_pointer")
    if not isinstance(pointer, str):
        return ""
    pointer = pointer.strip()
    # http(s) 指针来自 ChatGPT 分享页（图片可直接下载）；导出包里通常是
    # file-service:// / sediment://，靠 zip 里的字节落地。
    if pointer.lower().startswith(("file-service://", "sediment://",
                                   "http://", "https://")):
        return pointer
    return ""


def _asset_token(pointer: str) -> str:
    return f"![图片](asset:{pointer})"


def _image_tokens(msg: dict) -> list[str]:
    """工具消息里的图片指针（DALL·E 的图片在 ``role=tool`` 上）。"""
    content = msg.get("content")
    parts = []
    if isinstance(content, dict):
        parts = content.get("parts") or content.get("fragments") or []
    elif isinstance(content, list):
        parts = content
    out: list[str] = []
    if isinstance(parts, list):
        for part in parts:
            pointer = _image_pointer(part)
            if pointer:
                out.append(_asset_token(pointer))
    return out


def _text_pieces(value) -> list[str]:
    """把 ``parts`` / ``fragments`` 这类「片段数组」摊成文本。

    社区记载的几种容器形状都认：数组里每项是字符串，或带 ``text`` 的
    dict；图片片段给一个 ``[图片]`` 占位。单个字符串也直接收下 ——
    有些导出把 ``parts`` 写成了字符串而不是数组。
    """
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for part in value:
        if isinstance(part, str):
            out.append(part)
        elif isinstance(part, dict):
            if isinstance(part.get("text"), str):
                out.append(part["text"])
            elif part.get("content_type") in ("image_asset_pointer", "image") \
                    or part.get("type") == "image_asset_pointer":
                pointer = _image_pointer(part)
                out.append(_asset_token(pointer) if pointer else "[图片]")
    return out


def _chatgpt_text(msg: dict) -> str:
    """ChatGPT 导出：``content.parts`` 里的文本。

    ``thoughts`` 与 ``execution_output`` 是模型的内部推理 / 工具输出，
    不是用户读到的那本书；v1 跳过（需要时再当页边栏卡片处理）。

    正文容器有变体：除了官方导出的 ``content.parts``，社区还遇到过
    ``content.fragments`` 和挂在消息上的 ``fragments``。这里按
    parts → fragments → content.text 依次兜底 —— 顺序不能反，否则
    正常导出会被奇怪的字段抢先。没有真实样本，这些兜底只是
    「宁可多认一种，也不静默丢内容」。
    """
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, dict):
        content = {}
    ctype = content.get("content_type")
    if ctype in ("thoughts", "execution_output", "reasoning_recap",
                 "user_editable_context"):
        return ""
    out = _text_pieces(content.get("parts"))
    if not out:
        out = _text_pieces(content.get("fragments"))
    if not out:
        out = _text_pieces(msg.get("fragments"))
    if not out and isinstance(content.get("text"), str):
        out.append(content["text"])
    out = [_strip_ctrl(x) for x in out]
    return "\n\n".join(x.strip() for x in out if x.strip()).strip()


def _strip_ctrl(text: str) -> str:
    """去掉 ChatGPT 正文里的引用控制字符（真实导出必带）。

    ``\\ue200…\\ue201`` 是引用元数据（``cite\\ue202turn0search3``），整段删；
    ``\\ue203…\\ue204`` 包的是**可见**正文（真实样本里整段答案都在里面），
    只剥壳、内容保留。剩下的孤立控制字符一起扫掉。
    """
    text = _CTRL_REF_RE.sub("", text)
    text = _CTRL_HIDDEN_RE.sub(r"\1", text)
    return _CTRL_ANY_RE.sub("", text)


def _best_leaf(mapping: dict) -> str:
    """没有 current_node 时的兜底：取最新、且没有子节点的消息。"""
    best_id = ""
    best_ts = float("-inf")
    for node_id, node in mapping.items():
        if not isinstance(node, dict) or not isinstance(node.get("message"), dict):
            continue
        children = [c for c in (node.get("children") or []) if c in mapping]
        if children:
            continue
        ts = node["message"].get("create_time")
        try:
            ts = float(ts)
        except (TypeError, ValueError):
            ts = 0.0
        if ts > best_ts:
            best_ts, best_id = ts, node_id
    if best_id:
        return best_id
    # 连叶子都没有（数据怪）：退回 create_time 最大的节点。
    for node_id, node in mapping.items():
        if isinstance(node, dict) and isinstance(node.get("message"), dict):
            return node_id
    return ""


def _chatgpt_path(conv: dict) -> list[dict]:
    """沿 ``current_node -> parent`` 回溯到根，返回**当前分支**的消息。

    mapping 是树，用户编辑过的对话会有分叉。只有从 current_node 回溯
    的那一条是用户最终看到的；把整棵树扫一遍会导入已经被删掉的旧答案。
    """
    mapping = conv.get("mapping")
    if not isinstance(mapping, dict):
        return []
    node_id = conv.get("current_node")
    if node_id not in mapping:
        node_id = _best_leaf(mapping)

    chain: list[dict] = []
    seen: set[str] = set()
    while node_id and node_id in mapping and node_id not in seen:
        if len(chain) > 200_000:        # 防畸形数据里的环 / 超长链
            break
        seen.add(node_id)
        node = mapping[node_id]
        if isinstance(node, dict):
            chain.append(node)
            node_id = node.get("parent")
        else:
            break
    chain.reverse()

    messages: list[dict] = []
    pending_images: list[str] = []      # DALL·E 等工具节点里的图片
    last_assistant = -1
    for node in chain:
        msg = node.get("message")
        if not isinstance(msg, dict):
            continue
        metadata = msg.get("metadata")
        if isinstance(metadata, dict) and \
                metadata.get("is_visually_hidden_from_conversation"):
            continue
        author = msg.get("author")
        raw_role = author.get("role") if isinstance(author, dict) else ""
        raw_role = str(raw_role or "").strip().lower()

        # 工具节点的正文是 "DALL·E displayed 1 images..." 这类系统话，
        # 但图片指针就在它身上。先攒着，挂到下一句可见回答后面 ——
        # 真实导出里图片节点排在「Here is the map...」之前。
        if raw_role == "tool":
            pending_images.extend(_image_tokens(msg))
            continue

        role = _role_of(raw_role)
        if role not in ("human", "assistant"):
            continue
        recipient = msg.get("recipient")
        if isinstance(recipient, str) and \
                recipient.strip().lower() not in _READER_RECIPIENTS:
            continue                    # 发给 web / browser / dalle 的工具调用
        text = _chatgpt_text(msg)
        if pending_images:
            text = "\n\n".join(x for x in [text, *pending_images] if x)
            pending_images = []
        if not text:
            continue
        messages.append({
            "role": role,
            "text": text,
            "ts": _iso_ts(msg.get("create_time")),
        })
        if role == "assistant":
            last_assistant = len(messages) - 1

    # 图片节点后面没有可见回答了：挂到最后一条助手消息；连助手都没有
    # 就单独成一条，至少不丢图。
    if pending_images:
        blob = "\n\n".join(pending_images)
        if last_assistant >= 0:
            messages[last_assistant]["text"] += "\n\n" + blob
        else:
            messages.append({"role": "assistant", "text": blob, "ts": ""})
    return messages


def _claude_messages(conv: dict) -> list[dict]:
    items = conv.get("chat_messages")
    if not isinstance(items, list):
        return []
    messages: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        role = _role_of(item.get("sender") or item.get("role"))
        if role not in ("human", "assistant"):
            continue
        text = _claude_text(item)
        if not text:
            continue
        messages.append({
            "role": role,
            "text": text,
            "ts": _iso_ts(item.get("created_at") or item.get("create_time")
                          or item.get("timestamp")),
        })
    return messages


def _raw_key(item: dict) -> str:
    for key in ("conversation_id", "id", "uuid"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _conv_key(item: dict, messages: list[dict], index: int,
              used: set[str]) -> str:
    """对话的稳定键 → 消息 id 的前缀。

    导出里有 id 就用 id；没有（用户的匿名样本就没有）就用标题 + 第一句
    人话。同一文件里撞了就往输入里掺序号再算 —— 否则两段对话的消息 id
    会完全相同，块 ID 一撞，标注就串了。
    """
    raw = _raw_key(item)
    if not raw:
        title = str(item.get("name") or item.get("title") or "")
        first = next((m["text"] for m in messages if m["role"] == "human"), "")
        raw = f"{title}\x00{first}"
    seed = raw
    n = 0
    while True:
        key = hashlib.sha1(seed.encode("utf-8", "replace")).hexdigest()
        if key not in used:
            used.add(key)
            return key
        n += 1
        seed = f"{raw}\x00{n}"


def _normalize(item: dict, index: int, used: set[str]) -> tuple[dict, str] | None:
    """一条导出条目 → (对话, 格式)。形状不认识返回 None。"""
    if not isinstance(item, dict):
        return None
    if isinstance(item.get("chat_messages"), list):
        fmt, messages = "claude", _claude_messages(item)
    elif isinstance(item.get("mapping"), dict):
        fmt, messages = "chatgpt", _chatgpt_path(item)
    else:
        return None

    # 一段对话里一句人话都没有 = 空壳 / 纯系统消息，不是书的内容。
    if not any(m["role"] == "human" for m in messages):
        return None
    if not messages:
        return None

    title = str(item.get("name") or item.get("title") or "").strip()
    if not title:
        first = next((m["text"] for m in messages if m["role"] == "human"), "")
        title = _clip(first, 24) or f"对话 {index + 1}"

    key = _conv_key(item, messages, index, used)
    for i, m in enumerate(messages):
        m["id"] = f"m{key[:12]}{i:05d}"
    return {
        "key": key,
        "title": _clip(title, 60),
        "source_id": _raw_key(item),
        "messages": messages,
    }, fmt


def _unwrap(data) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        inner = data.get("conversations")
        if isinstance(inner, list):
            return inner
        return [data]            # 单个对话的 dict
    raise UserValueError("import.unknown_format",
                         "这个文件的顶层结构不是对话导出格式")


def _book_title(convs: list[dict], filename: str) -> str:
    if len(convs) == 1 and convs[0]["title"]:
        return convs[0]["title"]
    stem_raw = Path(filename or "").stem
    stem = re.sub(r"[_\-]+", " ", stem_raw).strip()
    # Privacy Portal 的下载名是``Conversations__<id>-chatgpt-0001`` ——
    # 那串是批次号，不该当书名挂在书架上。
    portal = re.match(r"(?i)^conversations?__", stem_raw)
    if stem and stem.lower() not in _GENERIC_STEMS and not portal:
        return _clip(stem, 60)
    return "导入的对话"


def title_key(title: str) -> str:
    """书名查重用的规范化键：压掉多余空白 + 忽略大小写。"""
    return " ".join(str(title or "").split()).casefold()


def unique_title(title: str, taken) -> str:
    """书名去重：重名就像文件一样加 ``（1）``、``（2）``……

    ``taken`` 是已被占用的书名（字符串或键的集合都行）。已有「X」时
    新书叫「X（1）」；「X（1）」也在了就叫「X（2）」。
    """
    base = " ".join(str(title or "").split())
    keys = {title_key(t) for t in (taken or [])}
    if title_key(base) not in keys:
        return base
    n = 1
    while True:
        candidate = f"{base}（{n}）"
        if title_key(candidate) not in keys:
            return candidate
        n += 1


def deduped_titles(convs: list[dict], taken=None,
                   keep=None) -> list[str]:
    """按输入顺序返回去重后的书名，**不修改** conv 本身。

    同名对话像文件一样加 ``（1）``、``（2）`` —— 书架上出现两本
    「新对话」很难受。``taken`` 是书架上**已有**的书名（导入的新书
    要避开它们）；``keep[i]`` 为真表示第 i 段是已有书的更新，保留
    原名、不改号（否则续聊重导会把自己的书名改掉）。
    做成纯函数是刻意的：预览和写盘必须用同一套标题，但谁都不该偷偷
    改动 ``parse_export`` 的结果（调用方可能还要拿它做别的事）。
    """
    keys = {title_key(t) for t in (taken or [])}
    out: list[str] = []
    for i, conv in enumerate(convs):
        title = str(conv.get("title") or "")
        if keep and i < len(keep) and keep[i]:
            out.append(title)
            keys.add(title_key(title))
            continue
        picked = unique_title(title, keys)
        keys.add(title_key(picked))
        out.append(picked)
    return out


def _selection_sid(convs: list[dict]) -> str:
    """选中对话的内容指纹（子集导入用）。

    同一份文件勾选同样的几段，必须得到同一个 sid，否则重复导入会多出
    一本；勾选不同的段则必须不同，否则两本书会互相判重。
    """
    h = hashlib.sha256()
    for conv in convs:
        h.update(b"\x02" + str(conv.get("key") or "").encode("utf-8"))
        for msg in conv.get("messages") or []:
            h.update(b"\x00" + msg["role"].encode("utf-8"))
            h.update(b"\x01" + msg["text"].encode("utf-8"))
    return h.hexdigest()[:32]


def select_conversations(parsed: dict, picks) -> dict:
    """按对话下标挑选要导入的部分，返回新的 ``parsed``（不改原对象）。

    ``picks=None`` = 全选（保持旧行为）；空列表 = 一个都没选，报错而不是
    悄悄导入一本空书。下标按**原文件里的顺序**，不是勾选顺序。
    """
    convs = parsed["conversations"]
    if picks is None:
        return parsed

    wanted: set[int] = set()
    for raw in picks:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if 0 <= value < len(convs):
            wanted.add(value)
    chosen = [c for i, c in enumerate(convs) if i in wanted]
    if not chosen:
        raise UserValueError("import.nothing_selected", "没有选中任何对话")
    if len(chosen) == len(convs):
        return parsed                      # 全选 = 和整份文件一样

    out = dict(parsed)
    out["conversations"] = chosen
    out["message_count"] = sum(len(c["messages"]) for c in chosen)
    out["chars"] = sum(len(m["text"]) for c in chosen for m in c["messages"])
    # 只选了一段就用它的标题；多段沿用文件名算出的书名。
    out["title"] = chosen[0]["title"] if len(chosen) == 1 else parsed["title"]
    return out


def _read_book(path: Path) -> tuple[dict, list[dict]]:
    """读一份规范化文件，返回 ``(meta, 消息列表)``。坏行直接跳过。"""
    meta: dict = {}
    messages: list[dict] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            if rec.get("type") == "meta" and not meta:
                meta = rec
            elif rec.get("id"):
                messages.append(rec)
    return meta, messages


def _split_conversations(meta: dict, messages: list[dict]
                         ) -> tuple[list[dict], list[list[dict]]]:
    """按 meta 的 ``first_block_id`` 把消息切回每段对话。

    meta 里的顺序就是写盘顺序；找不到边界时退回当前位置，宁可切歪
    也不丢消息。
    """
    convs = [c for c in (meta.get("conversations") or [])
             if isinstance(c, dict)]
    starts: list[int] = []
    cursor = 0
    for conv in convs:
        first = str(conv.get("first_block_id") or "")
        mid = first[:-2] if first.endswith(":0") else first
        found = cursor
        if mid:
            for j in range(cursor, len(messages)):
                if str(messages[j].get("id") or "") == mid:
                    found = j
                    break
        starts.append(found)
        cursor = found
    blocks: list[list[dict]] = []
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(messages)
        blocks.append(messages[start:end])
    return convs, blocks


#: 规范化 sid 的形状，和 sources/imported.py 的 SID_RE 保持一致。
_SID_RE = re.compile(r"^[0-9a-f]{32}$")


def _peek_book_meta(path: Path) -> dict | None:
    """只读一个 jsonl 的第一行 meta；文件不在/坏了返回 None。"""
    try:
        with path.open("r", encoding="utf-8") as fh:
            first = fh.readline()
    except OSError:
        return None
    if not first.strip():
        return None
    try:
        meta = json.loads(first)
    except ValueError:
        return None
    return meta if isinstance(meta, dict) else None


def _same_conversation(meta: dict, conv: dict, first_block: str) -> bool:
    """meta 是否正好就是 ``conv`` 这段对话（单对话书 + 身份吻合）。

    身份 = 稳定 ``source_id``（两边都有时必须相等）+ 首块 id。
    旧版匿名书没有 source_id，只靠首块 id 认。
    """
    convs = [c for c in (meta.get("conversations") or [])
             if isinstance(c, dict)]
    if len(convs) != 1:
        return False
    old = convs[0]
    old_src = str(old.get("source_id") or "").strip()
    new_src = str(conv.get("source_id") or "").strip()
    if old_src and new_src and old_src != new_src:
        return False
    return str(old.get("first_block_id") or "") == first_block


def source_index(imports_root: Path | str) -> dict[str, dict]:
    """``source_id → 这段对话已经在哪本导入书里``。

    续聊判重用：ChatGPT 导出每段对话带 ``id``、Claude 带 ``uuid``，
    同一个 id 再次出现就是同一段对话。没有稳定 id 的导出（匿名样本）
    不会进这张表，也就不会被误判成续聊。

    同一个 source_id 出现在多本书里时，**优先单对话书**
    （``conv_count == 1``）；都是合并书时取 mtime 最新的那本。
    """
    root = Path(imports_root)
    out: dict[str, dict] = {}
    try:
        files = [p for p in root.glob("*.jsonl") if _SID_RE.match(p.stem)]
        files.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
    except OSError:
        return out
    for path in files:
        meta = _peek_book_meta(path)
        if meta is None:
            continue
        convs = [c for c in (meta.get("conversations") or [])
                 if isinstance(c, dict)]
        if not convs:
            continue
        book_title = str(meta.get("title") or "").strip()
        for item in convs:
            src = str(item.get("source_id") or "").strip()
            if not src:
                continue
            hit = {
                "session_id": path.stem,
                "book_title": book_title,
                "conv_index": item.get("index"),
                "conv_count": len(convs),
                "first_block_id": str(item.get("first_block_id") or ""),
            }
            old = out.get(src)
            if old is None or (old["conv_count"] > 1
                               and hit["conv_count"] == 1):
                out[src] = hit
    return out


def _existing_target(conv: dict, root: Path, index: dict,
                     total: int = 0, raw_sid: str = "") -> str:
    """这段对话导入时会不会落到一本已有的书上；返回目标 sid（没有则空）。

    只用于「标题要不要改号」：续聊 / 重复导入沿用原名，不能被书架上
    的同名规则改成「X（1）」。判断口径和 ``import_bytes`` 的 upsert 一致
    （source_id 命中单对话书 / 内容 sid 命中 / 旧版整份文件 hash 命中）。
    """
    first_block = (conv["messages"][0]["id"] + ":0"
                   if conv.get("messages") else "")
    src = str(conv.get("source_id") or "").strip()
    hit = index.get(src) if src else None
    if hit and hit.get("conv_count") == 1 and first_block and \
            str(hit.get("first_block_id") or "") == first_block:
        return str(hit.get("session_id") or "")
    content_sid = _selection_sid([conv])
    meta = _peek_book_meta(root / f"{content_sid}.jsonl")
    if meta is not None and _same_conversation(meta, conv, first_block):
        return content_sid
    if total == 1 and raw_sid:
        meta = _peek_book_meta(root / f"{raw_sid}.jsonl")
        if meta is not None and _same_conversation(meta, conv, first_block):
            return raw_sid
    return ""


def _check_not_shorter(target: Path, conv: dict) -> None:
    """更新前校验「只追加」：新对话比书里短就拒绝，别静默丢后半段。

    那些被丢的消息上可能挂着用户的划线和批注 —— 宁可整批失败。
    """
    try:
        _meta, old_messages = _read_book(target)
    except OSError:
        return
    if len(conv["messages"]) < len(old_messages):
        raise UserValueError(
            "import.merge_shorter",
            f"文件里「{conv.get('title') or ''}」这段对话比书里的短，"
            "为避免丢掉后面的消息，没有更新")


def _render_asset_text(text: str, assets: dict[str, dict], sid: str,
                       media_root: Path | str, lang: str) -> str:
    """把 ``asset:`` token 换成 ``/media/...`` 或本地化占位。"""
    missing = _MISSING_IMAGE.get(lang, _MISSING_IMAGE["zh"])
    saved: dict[str, str | None] = {}

    def materialize(pointer: str) -> str | None:
        key = _pointer_key(pointer)
        if key in saved:
            return saved[key]
        asset = assets.get(key)
        if not asset:
            saved[key] = None
            return None
        if asset.get("existing"):
            # 续导图片时复用上一批已经落盘的文件，不重复写盘
            rel = f"/media/{sid}/{asset['existing']}"
            saved[key] = rel
            return rel
        try:
            path = media.save_bytes(Path(media_root) / sid,
                                    "import-" + key[:16],
                                    asset["mime"], asset["data"])
        except OSError:
            saved[key] = None
            return None
        rel = f"/media/{sid}/{path.name}"
        saved[key] = rel
        return rel

    def repl(match: re.Match) -> str:
        rel = materialize(match.group(1))
        return f"![图片]({rel})" if rel else missing

    def repl_src(match: re.Match) -> str:
        rel = materialize(match.group(1))
        return f'src="{rel}"' if rel else ""

    text = _ASSET_TOKEN_RE.sub(repl, text)
    if 'src="asset:' in text:
        text = _ASSET_SRC_RE.sub(repl_src, text)
    return text


def _materialize_assets(conv: dict, assets: dict[str, dict], sid: str,
                        media_root: Path | str, lang: str) -> dict:
    """返回一段对话的副本，消息正文里的图片 token 已落地。

    不修改入参：``parse_export`` 的结果可能还要给预览 / 下一次导入用。
    """
    out = dict(conv)
    out["messages"] = []
    for msg in conv.get("messages") or []:
        item = dict(msg)
        item["text"] = _render_asset_text(str(msg.get("text") or ""),
                                          assets or {}, sid,
                                          media_root, lang)
        out["messages"].append(item)
    return out


def _single_book(parsed: dict, conv: dict, title: str) -> dict:
    """把一段对话包成「一本书」的 parsed 结构。"""
    msgs = conv["messages"]
    return {
        "format": parsed["format"],
        "source": parsed["source"],
        "title": title or conv.get("title") or "",
        "conversations": [conv],
        "message_count": len(msgs),
        "chars": sum(len(m["text"]) for m in msgs),
        "skipped_conversations": parsed["skipped_conversations"],
    }


def _update_single(sid: str, parsed: dict, conv: dict, filename: str,
                   raw_size: int, imports_root: Path, imported_at: str
                   ) -> tuple[Path, bool, bool] | None:
    """把一段对话原地更新进**单对话**旧书；不适用时返回 ``None``。

    旧版把多段对话合成一本的书**绝不更新** —— 直接返回 None，调用方
    改写成一本独立新书。用户会自己删掉那本旧合并书。
    """
    if not _SID_RE.match(str(sid or "")):
        return None
    target = imports_root / f"{sid}.jsonl"
    if not target.is_file():
        return None
    first_block = (conv["messages"][0]["id"] + ":0"
                   if conv.get("messages") else "")
    try:
        meta, old_messages = _read_book(target)
    except OSError:
        return None
    if not _same_conversation(meta, conv, first_block):
        return None
    # 内容完全一样就是 duplicate —— 不能因为上传文件名变了就重写一遍。
    new_messages = conv["messages"]
    same_body = len(new_messages) == len(old_messages) and all(
        str(o.get("id") or "") == str(n.get("id") or "")
        and str(o.get("role") or "") == str(n.get("role") or "")
        and str(o.get("text") or "") == str(n.get("text") or "")
        for o, n in zip(old_messages, new_messages))
    if same_body and str(meta.get("title") or "") == str(
            parsed.get("title") or ""):
        return target, True, False
    # _write_jsonl 会保留旧 imported_at，并在内容没变时返回 duplicate。
    return _write_jsonl(parsed, sid, filename, raw_size, imports_root,
                        imported_at, replace_if_changed=True)


# ── 对外入口 ──────────────────────────────────────────────────────────


def _parse_kimi_export(raw: bytes, filename: str = "") -> dict | None:
    """Kimi Code 官方导出 ZIP → Recto 导入结构。

    导出包形如::

        manifest.json
        state.json
        agents/main/wire.jsonl
        logs/...

    ``wire`` 是协议事件流；这里复用 ``sources.kimi_code.parse_wire``，
    和实时来源同一套重放规则。导入层只保存正文/角色（导入格式本来就是
    ``{role,text}``）；思考与工具调用不写进书，避免把工具日志当正文。
    """
    from .sources.kimi_code import parse_wire

    zf = _open_zip(raw)
    with zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        by_name = {_entry_name(i).lower(): i for i in infos}
        wire_info = (by_name.get("wire.jsonl")
                     or next((i for i in infos
                              if i.filename.replace("\\", "/").lower()
                              .endswith("agents/main/wire.jsonl")), None))
        if wire_info is None:
            return None
        manifest_info = by_name.get("manifest.json")
        state_info = by_name.get("state.json")
        manifest: dict = {}
        state: dict = {}
        try:
            if manifest_info is not None:
                data = json.loads(_read_member(zf, manifest_info).decode("utf-8"))
                manifest = data if isinstance(data, dict) else {}
            if state_info is not None:
                data = json.loads(_read_member(zf, state_info).decode("utf-8"))
                state = data if isinstance(data, dict) else {}
            wire_text = _read_member(zf, wire_info).decode("utf-8")
        except (ValueError, UnicodeDecodeError, UserValueError, OSError):
            raise UserValueError("import.bad_zip",
                                 "Kimi Code 导出包读不出来") from None

    sid = str(state.get("id") or manifest.get("sessionId") or "").strip()
    if not sid:
        sid = Path(filename or "kimi-export").stem
    session = parse_wire(
        io.StringIO(wire_text), sid, state,
        title_hint=str(manifest.get("title") or state.get("title") or ""),
        cwd=str(manifest.get("workspaceDir") or state.get("cwd") or ""),
    )
    messages = [
        {"id": b.block_id,
         "role": "human" if b.role == "human" else "assistant",
         "text": b.text, "ts": b.timestamp}
        for b in session.blocks
        if b.kind == "text" and str(b.text or "").strip()
    ]
    if not any(m["role"] == "human" for m in messages):
        return None
    if not messages:
        return None
    title = str(manifest.get("title") or state.get("title") or "").strip()
    if not title:
        title = next((m["text"] for m in messages if m["role"] == "human"), "")
    return {
        "format": "kimi-code",
        "source": "imported",
        "title": _clip(title, 60),
        "conversations": [{
            "key": sid,
            "title": _clip(title, 60),
            "source_id": sid,
            "messages": messages,
        }],
        "message_count": len(messages),
        "chars": sum(len(m["text"]) for m in messages),
        "skipped_conversations": 0,
        "assets": {},
    }


def parse_export(raw: bytes, filename: str = "", *,
                 with_assets: bool = False) -> dict:
    """解析一份导出文件（json 或 zip 都可以）。

    zip 里可能是 ``conversations.json``、分片、或再套一层的对话 zip
    （见 :func:`_read_zip`）；所有分片会被合起来当成一份导出。

    ``with_assets=True`` 时顺便把 ZIP 里的图片字节读出来（返回的
    ``assets``），预览不要开 —— 那只是白花内存。

    返回 ``{format, source, title, conversations, message_count, chars,
    skipped_conversations, assets}``；``conversations`` 里每条带 ``messages``。
    """
    if len(raw) > MAX_RAW_BYTES:
        raise UserValueError("import.too_big", "文件太大，无法导入",
                             size=len(raw), limit=MAX_RAW_BYTES)
    kind = detect_kind(raw)
    assets: dict[str, dict] = {}
    if kind == "zip":
        # Kimi Code 官方导出是「manifest + state + wire.jsonl」的专用包；
        # 先认它，避免把 wire 当普通 conversations.json 去猜。
        kimi = _parse_kimi_export(raw, filename)
        if kimi is not None:
            return kimi
        blobs, assets = _read_zip(raw, with_assets=with_assets)
    elif kind == "json":
        blobs = [(filename, raw)]
    else:
        raise UserValueError("import.unknown_format",
                             "这个文件既不是 JSON 也不是 zip")

    # 分片 / 嵌套 zip 会产生多份 JSON，按容器给出的顺序首尾相接 ——
    # 章的顺序必须和导出里的顺序一致，不能按字典序排。
    items: list = []
    loaded = 0
    for _name, blob in blobs:
        loaded += len(blob)
        if loaded > MAX_JSON_BYTES:
            raise UserValueError("import.zip_too_large",
                                 "解压后的对话文件过大", size=loaded)
        items.extend(_unwrap(_load_json(blob)))

    convs: list[dict] = []
    formats: set[str] = set()
    skipped = 0
    used: set[str] = set()
    shape_known = False
    for index, item in enumerate(items):
        if isinstance(item, dict) and (
                isinstance(item.get("chat_messages"), list)
                or isinstance(item.get("mapping"), dict)):
            shape_known = True
        hit = _normalize(item, index, used)
        if hit is None:
            skipped += 1
            continue
        conv, fmt = hit
        formats.add(fmt)
        convs.append(conv)

    if not convs:
        # 「形状认识但里面没有内容」和「根本不是导出文件」要分开报 ——
        # 前者是空导出，后者用户拿错了文件。
        if items and not shape_known:
            raise UserValueError("import.unknown_format",
                                 "文件里没有可识别的对话结构")
        raise UserValueError("import.empty",
                             "文件里没有找到可导入的对话")

    # 标题去重交给调用方（预览/写盘）用 deduped_titles() 统一处理 ——
    # 这里不能原地改 conv，否则同一份 parsed 被复用时标题会叠序号。
    fmt = formats.pop() if len(formats) == 1 else "mixed"
    message_count = sum(len(c["messages"]) for c in convs)
    chars = sum(len(m["text"]) for c in convs for m in c["messages"])
    return {
        "format": fmt,
        "source": "chatgpt" if fmt == "chatgpt" else (
            "claude" if fmt == "claude" else "mixed"),
        "title": _book_title(convs, filename),
        "conversations": convs,
        "message_count": message_count,
        "chars": chars,
        "skipped_conversations": skipped,
        # 只在 with_assets=True 时非空；写盘时 `_materialize_assets` 会用。
        "assets": assets,
    }


def _write_jsonl(parsed: dict, sid: str, filename: str, raw_size: int,
                 imports_root: Path, imported_at: str, *,
                 replace_if_changed: bool = False
                 ) -> tuple[Path, bool, bool]:
    """原子写规范化文件。返回 ``(路径, 是否重复, 是否被更新)``。

    ``replace_if_changed`` 是书签导入用的：同一场对话**内容变了**（典型：
    这次把图片下载到了本地），就原地重写，而不是当成"已存在，什么都不做"。
    否则旧数据会永远压住新数据 —— 2026-10-24 用户反馈的正是这一点。

    重写不换 ``imported_at``（书的"导入时间"不该因为一次补图而变），
    消息 id 由调用方传进来的 ``id_key`` 决定，所以划线锚点不受影响。
    """
    imports_root.mkdir(parents=True, exist_ok=True)
    target = imports_root / f"{sid}.jsonl"
    with _WRITE_LOCK:
        existed = target.exists()
        if existed and not replace_if_changed:
            return target, True, False

        def render(at: str) -> str:
            meta = {
                "type": "meta",
                "version": FORMAT_VERSION,
                "sid": sid,
                "source": parsed["source"],
                "format": parsed["format"],
                "title": parsed["title"],
                "file": filename,
                "imported_at": at,
                "bytes": raw_size,
                "conversations": [
                    {
                        "index": i,
                        "title": conv["title"],
                        "source_id": conv["source_id"],
                        "first_block_id": (conv["messages"][0]["id"] + ":0"
                                           if conv["messages"] else ""),
                    }
                    for i, conv in enumerate(parsed["conversations"])
                ],
                "message_count": parsed["message_count"],
                "chars": parsed["chars"],
            }
            lines = [json.dumps(meta, ensure_ascii=False)]
            for conv in parsed["conversations"]:
                for msg in conv["messages"]:
                    lines.append(json.dumps(msg, ensure_ascii=False))
            return "\n".join(lines) + "\n"

        updated = False
        if existed:
            try:
                old = target.read_text(encoding="utf-8")
            except OSError:
                old = ""
            old_at = imported_at
            try:
                old_at = json.loads(old.split("\n", 1)[0]).get("imported_at") \
                    or imported_at
            except (ValueError, AttributeError):
                pass
            text = render(old_at)
            if text == old:
                return target, True, False
            updated = True
        else:
            text = render(imported_at)

        tmp = imports_root / f".{sid}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            with tmp.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        except OSError as exc:
            raise UserValueError("import.write_failed",
                                 f"写入导入文件失败：{exc}")
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return target, False, updated


def import_bytes(raw: bytes, filename: str = "", *,
                 imports_root: Path | str | None = None,
                 imported_at: str = "", picks=None,
                 media_root: Path | str | None = None,
                 lang: str = "zh",
                 extra_assets: dict[str, dict] | None = None,
                 taken_titles: list[str] | None = None) -> dict:
    """把一份文件的内容导入书库：**每段对话写成一本书**。

    重复导入不报错，逐本返回 ``duplicate`` —— 用户再次双击同一份导出
    是很自然的行为。``picks`` 是勾选的对话下标（``None`` = 全选）。
    ``taken_titles`` 是书架上已有的书名：新书重名时像文件一样加
    ``（1）``、``（2）``。

    续聊更新：同一个 ``source_id`` 命中**单对话**旧书时沿用旧 sid 原地
    重写（消息 id 不变，划线不丢）；命中旧的多对话合并书时视为未命中，
    新建一本独立书，旧书留给用户自己删。
    """
    if imports_root is None:
        from . import store
        imports_root = store.DEFAULT_LIBRARY / "imports"
    root = Path(imports_root)
    if media_root is None:
        media_root = root.parent / "media"
    # 真正写盘时才读 ZIP 里的图片字节；预览走 parse_export 的默认值。
    parsed = parse_export(raw, filename, with_assets=True)
    # 分享链接导入：图片不在 zip 里，由调用方先下载好按同样的指针 key 传来。
    if extra_assets:
        assets = dict(parsed.get("assets") or {})
        for key, asset in extra_assets.items():
            assets.setdefault(key, asset)
        parsed["assets"] = assets
    total = len(parsed["conversations"])
    index = source_index(root)
    raw_sid = hashlib.sha256(raw).hexdigest()[:32]
    # 标题去重必须在 select 之前算：预览用同一份列表，两边编号才能对上。
    # 已有书的更新行保留原名；新书避开书架上已有的书名。
    keep = [bool(_existing_target(conv, root, index, total, raw_sid))
            for conv in parsed["conversations"]]
    titles = deduped_titles(parsed["conversations"], taken=taken_titles,
                            keep=keep)
    title_by_key = {
        str(conv.get("key") or ""): titles[i]
        for i, conv in enumerate(parsed["conversations"])
    }
    parsed = select_conversations(parsed, picks)
    selected = len(parsed["conversations"])
    if not imported_at:
        now = datetime.now(timezone.utc)
        imported_at = now.strftime("%Y-%m-%dT%H:%M:%S.") + \
            f"{now.microsecond // 1000:03d}Z"

    claimed_sources: set[str] = set()
    claimed_sids: set[str] = set()
    plans: list[dict] = []

    for conv in parsed["conversations"]:
        src = str(conv.get("source_id") or "").strip()
        first_block = (conv["messages"][0]["id"] + ":0"
                       if conv.get("messages") else "")
        content_sid = _selection_sid([conv])
        target_sid = ""
        upsert = False

        # 1) 内容 sid 已存在：同一段对话重复导入（或升级前的单对话书）。
        if content_sid not in claimed_sids:
            meta = _peek_book_meta(root / f"{content_sid}.jsonl")
            if meta is not None and \
                    _same_conversation(meta, conv, first_block):
                target_sid, upsert = content_sid, True

        # 2) 稳定 source_id 命中单对话旧书：续聊 upsert。
        hit = index.get(src) if src else None
        if not target_sid and hit and hit.get("conv_count") == 1 and \
                src not in claimed_sources and \
                hit["session_id"] not in claimed_sids and \
                str(hit.get("first_block_id") or "") == first_block:
            target_sid, upsert = hit["session_id"], True

        # 3) 升级前的单对话书：sid 是整份文件的 raw hash（兼容匿名导出）。
        if not target_sid and total == 1 and raw_sid not in claimed_sids:
            meta = _peek_book_meta(root / f"{raw_sid}.jsonl")
            if meta is not None and \
                    _same_conversation(meta, conv, first_block):
                target_sid, upsert = raw_sid, True

        if target_sid:
            claimed_sids.add(target_sid)
            if src:
                claimed_sources.add(src)
        plans.append({
            "conv": conv,
            "sid": target_sid or content_sid,
            "title": title_by_key.get(str(conv.get("key") or ""),
                                      conv.get("title") or ""),
            # meta["bytes"] 用**这段对话**的正文大小，不能用整份文件的
            # 字节数：否则同文件里别的对话变长，会把没变的书也重写一遍。
            "bytes": sum(len((m.get("text") or "").encode("utf-8"))
                         for m in conv["messages"]),
            "upsert": upsert,
        })

    # 先整批校验，再写盘：避免写了前几本才报「新对话更短」。
    for plan in plans:
        if plan["upsert"]:
            _check_not_shorter(root / f"{plan['sid']}.jsonl", plan["conv"])

    books: list[dict] = []
    for plan in plans:
        # 图片要写进 ``<media_root>/<sid>/`` —— sid 到这里才最终确定。
        conv = _materialize_assets(
            plan["conv"], parsed.get("assets") or {},
            plan["sid"], media_root, lang)
        single = _single_book(parsed, conv, plan["title"])
        if plan["upsert"]:
            got = _update_single(plan["sid"], single, conv, filename,
                                 plan["bytes"], root, imported_at)
            if got is not None:
                path, duplicate, updated = got
            else:
                # 目标在两次请求之间消失/变了：退回内容 sid 新建。
                plan["sid"] = _selection_sid([conv])
                plan["upsert"] = False
        if not plan["upsert"]:
            path, duplicate, updated = _write_jsonl(
                single, plan["sid"], filename, plan["bytes"], root,
                imported_at)

        status = ("duplicate" if duplicate
                  else ("updated" if updated else "created"))
        books.append({
            "session_id": plan["sid"],
            "title": single["title"],
            "source_id": str(conv.get("source_id") or ""),
            "format": parsed["format"],
            "path": str(path),
            "conversations": 1,
            "messages": single["message_count"],
            "chars": single["chars"],
            "duplicate": duplicate,
            "updated": updated,
            "upserted": plan["upsert"],
            "status": status,
        })

    created = sum(1 for b in books if b["status"] == "created")
    updated_n = sum(1 for b in books if b["status"] == "updated")
    duplicates = sum(1 for b in books if b["status"] == "duplicate")
    out = {
        "ok": True,
        "books": books,
        "created": created,
        "updated_count": updated_n,
        "duplicates": duplicates,
        "duplicate": duplicates == len(books),
        "updated": updated_n > 0,
        "merged": any(b["upserted"] for b in books),
        "title": parsed["title"],
        "format": parsed["format"],
        "conversations": selected,
        "total_conversations": total,
        "messages": sum(b["messages"] for b in books),
        "chars": sum(b["chars"] for b in books),
        "skipped_conversations": parsed["skipped_conversations"],
        "file": filename,
    }
    # 单本导入保留旧的顶层字段（旧前端/旧测试不用先读 books[]）。
    if len(books) == 1:
        out.update({
            "session_id": books[0]["session_id"],
            "path": books[0]["path"],
            "duplicate": books[0]["duplicate"],
            "updated": books[0]["updated"],
            "status": books[0]["status"],
        })
    return out


def _clean_paste_messages(messages) -> list[dict]:
    """``[{role, text}]`` → 只留人 / AI 的非空消息。"""
    cleaned: list[dict] = []
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        role = _role_of(item.get("role"))
        text = str(item.get("text") or "").strip()
        if role not in ("human", "assistant") or not text:
            continue
        cleaned.append({"role": role, "text": text})
    return cleaned


def _merge_message_images(old_text: str, new_text: str) -> tuple[str, int]:
    """旧正文里的缺图占位 → 按「图片位」顺序换成书签抓到的图片。

    旧正文里可能已经有图片（导出包带了图，或上一次已经补过），它们和缺图
    占位一样各占一个「图片位」：按位置对齐后已有图片保持原样，只补占位，
    免得把同一张图换错位置。返回 ``(新正文, 补上的张数)``。
    """
    imgs = [m.group(0) for m in _IMAGE_SLOT_RE.finditer(new_text or "")]
    if not imgs or not old_text:
        return old_text, 0
    slots: list[tuple[int, int, bool]] = []
    for m in _MISSING_IMAGE_RE.finditer(old_text):
        slots.append((m.start(), m.end(), False))
    for m in _IMAGE_SLOT_RE.finditer(old_text):
        slots.append((m.start(), m.end(), True))
    if not slots:
        return old_text, 0
    slots.sort(key=lambda s: s[0])
    out: list[str] = []
    pos = 0
    filled = 0
    for k, (start, end, is_img) in enumerate(slots):
        out.append(old_text[pos:start])
        if not is_img and k < len(imgs):
            out.append(imgs[k])
            filled += 1
        else:
            out.append(old_text[start:end])
        pos = end
    out.append(old_text[pos:])
    return "".join(out), filled


def merge_paste_into_book(sid: str, messages: list[dict], *,
                          source_id: str,
                          filename: str = "",
                          imports_root: Path | str | None = None,
                          imported_at: str = "") -> dict | None:
    """书签抓到的消息 → 合并进同一段对话的旧书（导出导入的那本）。

    导出文件是正文的权威来源：旧消息的正文原样保留，只做两件事 ——
    1. 把导出时留下的缺图占位，按顺序换成书签刚抓到的图片；
    2. 导出之后又聊的内容（页面比书里多出来的尾部消息）追加到末尾。

    身份沿用导出路径：``key = sha1(source_id)``、消息 id =
    ``m<key[:12]><序号>``，所以旧书的块 ID 和划线锚点不受影响。
    对不上（不是单对话书 / 结构错位）返回 ``None``，调用方退回新建。
    """
    if not _SID_RE.match(str(sid or "")):
        return None
    if imports_root is None:
        from . import store
        imports_root = store.DEFAULT_LIBRARY / "imports"
    root = Path(imports_root)
    target = root / f"{sid}.jsonl"
    if not target.is_file():
        return None
    try:
        meta, old_messages = _read_book(target)
    except OSError:
        return None
    convs = [c for c in (meta.get("conversations") or [])
             if isinstance(c, dict)]
    if len(convs) != 1:
        return None
    source_id = str(source_id or "").strip()
    old_src = str(convs[0].get("source_id") or "").strip()
    if not source_id or (old_src and old_src != source_id):
        return None

    cleaned = _clean_paste_messages(messages)
    if not cleaned:
        raise UserValueError("import.paste_empty", "没有可导入的对话内容")

    # 和导出路径同一套派生：key 由 source_id 算，消息 id 只跟序号走。
    key = hashlib.sha1(source_id.encode("utf-8", "replace")).hexdigest()
    for i, m in enumerate(cleaned):
        m["id"] = f"m{key[:12]}{i:05d}"
        m["ts"] = ""
    first_block = cleaned[0]["id"] + ":0"
    if not _same_conversation(meta, {"source_id": source_id,
                                     "messages": cleaned}, first_block):
        return None

    if len(cleaned) < len(old_messages):
        raise UserValueError(
            "import.merge_shorter",
            f"页面上抓到的这段对话（{len(cleaned)} 条）比书里的"
            f"（{len(old_messages)} 条）少，可能还没滚动加载完整。"
            "请把对话滚到最上面加载完历史后再试一次。")
    for i, old in enumerate(old_messages):
        if str(old.get("role") or "") != cleaned[i]["role"]:
            raise UserValueError(
                "import.paste_mismatch",
                f"页面上的第 {i + 1} 条消息和书里的对不上，无法合并。"
                "请重新导入 ChatGPT 导出文件。")

    new_messages: list[dict] = []
    filled = 0
    for i, old in enumerate(old_messages):
        rec = dict(old)
        rec["id"] = str(old.get("id") or cleaned[i]["id"])
        rec["role"] = str(old.get("role") or cleaned[i]["role"])
        rec["ts"] = str(old.get("ts") or "")
        merged, n = _merge_message_images(str(old.get("text") or ""),
                                          cleaned[i]["text"])
        rec["text"] = merged
        filled += n
        new_messages.append(rec)
    appended = 0
    for m in cleaned[len(old_messages):]:
        new_messages.append({"id": m["id"], "role": m["role"],
                             "text": m["text"], "ts": ""})
        appended += 1

    conv_title = str(convs[0].get("title") or meta.get("title") or "")
    conv = {"key": key, "title": conv_title,
            "source_id": old_src or source_id, "messages": new_messages}
    parsed = {
        "format": str(meta.get("format") or ""),
        "source": str(meta.get("source") or "imported"),
        "title": str(meta.get("title") or conv_title),
        "conversations": [conv],
        "message_count": len(new_messages),
        "chars": sum(len(str(m.get("text") or "")) for m in new_messages),
        "skipped_conversations": 0,
    }
    if not imported_at:
        now = datetime.now(timezone.utc)
        imported_at = now.strftime("%Y-%m-%dT%H:%M:%S.") + \
            f"{now.microsecond // 1000:03d}Z"
    # meta 里的文件名 / 字节数沿用旧书：否则每次补图都会把它们改掉，
    # _write_jsonl 会误判成「内容变了」。
    old_file = str(meta.get("file") or filename or "")
    old_bytes = meta.get("bytes") if isinstance(meta.get("bytes"), int) else 0
    path, duplicate, updated = _write_jsonl(
        parsed, sid, old_file, old_bytes, root, imported_at,
        replace_if_changed=True)
    return {
        "ok": True,
        "duplicate": duplicate,
        "updated": updated,
        "session_id": sid,
        "title": parsed["title"],
        "format": parsed["format"],
        "conversations": 1,
        "messages": parsed["message_count"],
        "chars": parsed["chars"],
        "skipped_conversations": 0,
        "file": old_file,
        "path": str(path),
        "filled_images": filled,
        "appended": appended,
    }


def import_messages(messages: list[dict], title: str = "", *,
                    filename: str = "", source: str = "paste",
                    imports_root: Path | str | None = None,
                    imported_at: str = "", sid: str = "",
                    id_key: str = "", source_id: str = "",
                    taken_titles: list[str] | None = None) -> dict:
    """把**已经切好的**消息列表写成书（粘贴导入 / 书签脚本走这条）。

    和 :func:`import_bytes` 的区别只在入口：那份是解析文件，这份是解析
    已经结构化的 ``[{role, text}, ...]``。出口是同一个 ``_write_jsonl``，
    所以书架、分章、标注、搜索全都不用知道消息是从哪来的。

    ``sid`` 由**正文**算出（不是原始字节）：同一段对话从浏览器导出两次，
    中间的空白 / 时间戳可能不同，但正文相同就该判重。``source`` 只影响
    书架上的来源标签（``imported`` 适配器统一按"导入"显示）。

    ``id_key`` 是**算消息 id 用的原文**，可以和 ``messages`` 里的正文不同：
    导入时图片链接会被改写成 ``/media/...``，但 id 必须由改写前的内容算，
    否则同一场对话每次导入都换一套 id，划线全丢。

    ``source_id`` 是网页里的稳定会话 id（ChatGPT 的 ``/c/<uuid>``）。
    给了它就改用**导出路径的同一套派生**（key = sha1(source_id)）：同一段
    对话先导入 ZIP 再点书签、或反过来，块 ID 都一致，能命中同一本书。
    """
    cleaned = _clean_paste_messages(messages)
    if not cleaned:
        raise UserValueError("import.paste_empty", "没有可导入的对话内容")
    if not any(m["role"] == "human" for m in cleaned):
        # 整段都是 AI 的输出也能成书（用户可能只复制了回答），但那种情况
        # 多半是切分出错 —— 前端会先给预览，这里只做兜底。
        pass

    joined = "\x00".join(m["text"] for m in cleaned)
    raw = joined.encode("utf-8")
    source_id = str(source_id or "").strip()
    if source_id:
        key = hashlib.sha1(source_id.encode("utf-8", "replace")).hexdigest()
    else:
        # id 必须由**改写前**的原文算：图片下载成功后正文会变，但划线锚在
        # id 上，id 一变，用户之前划的线就全错位了。
        key = hashlib.sha1((id_key or joined).encode("utf-8")).hexdigest()
    for i, m in enumerate(cleaned):
        m["id"] = f"m{key[:12]}{i:05d}"
        m.setdefault("ts", "")

    if not title:
        first = next((m["text"] for m in cleaned if m["role"] == "human"), "")
        title = _clip(first, 24) or _clip(cleaned[0]["text"], 24)
    book_title = _clip(title, 60)
    if taken_titles:
        # 书架上已有同名书：新书像文件一样加（1）（2）……
        book_title = unique_title(book_title, taken_titles)

    conv = {
        "key": key,
        "title": book_title,
        "source_id": source_id,
        "messages": cleaned,
    }
    parsed = {
        "format": source,
        "source": "imported",
        "title": conv["title"],
        "conversations": [conv],
        "message_count": len(cleaned),
        "chars": sum(len(m["text"]) for m in cleaned),
        "skipped_conversations": 0,
    }

    if imports_root is None:
        from . import store
        imports_root = store.DEFAULT_LIBRARY / "imports"
    root = Path(imports_root)
    if not imported_at:
        now = datetime.now(timezone.utc)
        imported_at = now.strftime("%Y-%m-%dT%H:%M:%S.") + \
            f"{now.microsecond // 1000:03d}Z"

    #: 调用方可以指定 sid：书签导入要**先**算出 sid 才能把图片落到
    #: ``media/<sid>/``，而图片链接改写会改变正文。用原始正文算出的 sid
    #: 才能保证「同一场对话导入两次」还是同一本书。
    if not sid:
        sid = hashlib.sha256(raw).hexdigest()[:32]
    path, duplicate, updated = _write_jsonl(
        parsed, sid, filename or "", len(raw), root, imported_at,
        replace_if_changed=True)
    return {
        "ok": True,
        "duplicate": duplicate,
        "updated": updated,
        "session_id": sid,
        "title": parsed["title"],
        "format": parsed["format"],
        "conversations": 1,
        "messages": parsed["message_count"],
        "chars": parsed["chars"],
        "skipped_conversations": 0,
        "file": filename or "",
        "path": str(path),
    }


def import_path(path: Path | str, filename: str = "", *,
                imports_root: Path | str | None = None,
                picks=None, media_root: Path | str | None = None,
                lang: str = "zh",
                taken_titles: list[str] | None = None) -> dict:
    """从磁盘上的临时文件导入（HTTP 上传走这条）。"""
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError as exc:
        raise UserValueError("import.incomplete", f"上传的文件不可用：{exc}")
    if size > MAX_RAW_BYTES:
        raise UserValueError("import.too_big", "文件太大，无法导入",
                             size=size, limit=MAX_RAW_BYTES)
    return import_bytes(p.read_bytes(), filename or p.name,
                        imports_root=imports_root, picks=picks,
                        media_root=media_root, lang=lang,
                        taken_titles=taken_titles)
