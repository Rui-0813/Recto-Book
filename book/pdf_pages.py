"""把 PDF 页面渲染成 PNG —— 给「公式页 / 扫描页按图片读」用。

为什么单独一个模块
------------------
``file_text.py`` 负责「从 PDF 里抽文字」；这里负责「把页面变成像素」。
两者的失败方式不同：抽文字失败通常是扫描件（不是错误，是事实），
渲染失败才是真的出错。分开放，调用方可以选择只要文字、不要图片。

为什么自己写 PNG 编码
--------------------
打包版一直把 Pillow 排除在外（安装包能少几 MB）。而 OpenAI 兼容的
视觉接口只认 PNG/JPEG/WebP/GIF，不认 BMP。用标准库 ``zlib`` + 手写
几个 PNG 分块（IHDR / IDAT / IEND）就够了 —— 一百行，零依赖。

渲染出来的图主要给模型「看公式」和「看扫描页」，所以：
  · 最长边封顶 1600px（再大 token 涨得比清晰度快）
  · 缩放不超过 2 倍（原尺寸的 2 倍已经不糊）
"""

from __future__ import annotations

import struct
import zlib
from typing import Iterable

#: 渲染后图片的最长边。实测一页幻灯片 1080×810 的 PNG 约 166KB。
MAX_SIDE = 1600

#: 相对 PDF 原始尺寸的最大放大倍数。
MAX_SCALE = 2.0


def _chunk(tag: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


def encode_png(width: int, height: int, buffer, stride: int,
               channels: int) -> bytes:
    """BGR / BGRA 像素缓冲 → PNG（RGB，8 位）。

    PDFium 给的字节顺序是 BGR（或 BGRA），而 PNG 的彩色类型 2 要求
    RGB —— 每一行都要换一下首尾两个字节。用切片赋值比逐像素循环快
    一个数量级。
    """
    rows = bytearray()
    rgb = bytearray(width * 3)
    for y in range(height):
        base = y * stride
        row = buffer[base:base + width * channels]
        if channels >= 3:
            rgb[0::3] = row[2::3]
            rgb[1::3] = row[1::3]
            rgb[2::3] = row[0::3]
        else:                               # 灰度（理论上不会走到）
            rgb[0::3] = row
            rgb[1::3] = row
            rgb[2::3] = row
        rows.append(0)                      # 每行的 filter 类型：None
        rows += rgb

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n"
            + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(bytes(rows), 6))
            + _chunk(b"IEND", b""))


def render_pages(data: bytes, pages: Iterable[int],
                 max_side: int = MAX_SIDE) -> list[dict]:
    """把指定页码（1 起）渲染成 PNG。

    返回 ``[{"page": 3, "data": b"...png", "w": 1600, "h": 1200}]``。
    单页渲染失败只跳过这一页 —— 一页坏图不该让整条消息失败。
    pypdfium2 缺失时抛 ``ImportError``，由调用方决定要不要提示。
    """
    import pypdfium2 as pdfium         # 惰性导入，理由见 file_text._pdf_text

    out: list[dict] = []
    doc = pdfium.PdfDocument(data)
    try:
        total = len(doc)
        for page_no in pages:
            index = int(page_no) - 1
            if index < 0 or index >= total:
                continue
            try:
                page = doc[index]
                width_pt, height_pt = page.get_size()
                longest = max(width_pt, height_pt, 1.0)
                scale = min(MAX_SCALE, max_side / longest)
                bitmap = page.render(scale=scale)
                try:
                    png = encode_png(bitmap.width, bitmap.height,
                                     bitmap.buffer, bitmap.stride,
                                     bitmap.n_channels)
                    size = (bitmap.width, bitmap.height)
                finally:
                    bitmap.close()
                out.append({"page": int(page_no), "data": png,
                            "w": size[0], "h": size[1]})
            except Exception:           # noqa: BLE001  单页失败不放弃整份
                continue
    finally:
        try:
            doc.close()
        except Exception:               # noqa: BLE001
            pass
    return out
