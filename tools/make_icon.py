"""生成应用图标：六个候选 + 选定后的正式资源。

为什么要有这样一个工具
----------------------
图标一旦打了包就换不动了 —— exe 属性、开始菜单快捷方式、安装包、
浏览器标签页四处共用同一份 ``web/icon.ico``，改了就得重新打包。
所以流程分成两步：先出六联对照图让人挑，**选定之后**才写正式资源。

    D:\\Myapps\\Python.3.14.6\\python.exe tools\\make_icon.py --preview
    D:\\Myapps\\Python.3.14.6\\python.exe tools\\make_icon.py --render G2

``--preview`` 只写 ``tools/icon-candidates.png``，不碰 ``web/``。
``--render X`` 才写 ``web/icon.ico``（16/24/32/48/64/128/256 七档）
和 ``web/icon-192.png``。

绘制约定
--------
- 全部在 1024×1024 上画（PIL 没有原生抗锯齿，靠超采样 + LANCZOS 缩小），
  小尺寸的平滑由缩小算法负责，不需要手写循环。
- 配色直接取 ``web/css/tokens.css`` 的浅色令牌，图标与界面同一套视觉语言。
- **不依赖中文字体**：所有图形都是几何路径，换一台构建机结果一样。
  「书」字也是按笔画画的，不是文字渲染。
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
# 每轮单独一张：一是方便和上一轮对比，二是 Windows 上被看图器打开的文件
# 不能覆盖 —— 覆盖会直接报 Errno 22，而不是"写入失败"
PREVIEW = ROOT / "tools" / "icon-final-compare.png"

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

S = 1024                      # 母版边长；所有坐标都按这个尺子写
RADIUS = 196                  # 圆角方底，约占边长 19%（Windows 11 风格）

# ── 配色：与 tokens.css 的浅色令牌一致 ────────────────────────────────
BG = "#f4f2ee"                # 纸背灰
PAPER = "#ffffff"
INK = "#23201c"
ACCENT = "#8a6d3b"            # 印章金
FAINT = "#cfc9bf"             # 假文字线
FOLD = "#e8e0cf"              # 折角背面
DARK = "#16181c"              # 深色底（只给 F 做对照）


# ── 绘图小工具 ──────────────────────────────────────────────────────

def _canvas(fill: str = BG) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    """圆角方底的透明画布。四角留透明，任务栏/浏览器里才不会是个死方块。"""
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, S - 1, S - 1), RADIUS, fill=fill)
    return img, d


def _stroke(d, pts, fill, width: float) -> None:
    """折线 + 圆头。PIL 的 line 只有 joint、没有 cap，端点自己补圆。"""
    d.line(pts, fill=fill, width=int(width), joint="curve")
    r = width / 2
    for x, y in (pts[0], pts[-1]):
        d.ellipse((x - r, y - r, x + r, y + r), fill=fill)


def _quad(p0, control, p1, steps: int = 40) -> list[tuple[float, float]]:
    """二次贝塞尔采样点。书页的弧边靠它，否则只会画长方形。"""
    out = []
    for i in range(steps + 1):
        t = i / steps
        u = 1 - t
        out.append((
            u * u * p0[0] + 2 * u * t * control[0] + t * t * p1[0],
            u * u * p0[1] + 2 * u * t * control[1] + t * t * p1[1],
        ))
    return out


def _poly(d, pts, fill=None, outline=None, width: int = 0) -> None:
    if fill is not None:
        d.polygon(pts, fill=fill)
    if outline is not None and width:
        d.line(list(pts) + [pts[0]], fill=outline, width=width, joint="curve")


def _open_book() -> tuple[list, list]:
    """摊开的书：两页关于中线镜像，上下沿各一段很浅的弧。

    中线在 x=512：书脊顶端 (512,520)、底端 (512,750)；
    外侧上沿 (230,576)、下沿 (230,806)。
    控制点都落在端点连线的**同侧**：偏一点点才是自然的纸页弧度，
    拱到另一侧会把边缘翻成"蝴蝶结"。
    """
    left = (
        _quad((512, 520), (360, 556), (230, 576))
        + _quad((230, 806), (360, 770), (512, 750))
    )
    right = [(S - x, y) for x, y in left]
    return left, right


def _shu(d, box, color: str, w: float) -> None:
    """「书」的几何笔画版（长竖 / 上横 / 中横 / 右竖钩 / 右上点）。

    比例是照着字形量出来的，但**不是字体渲染** —— 打包机缺字库也不会变形。
    """
    x0, y0, x1, y1 = box
    gw, gh = x1 - x0, y1 - y0

    def P(u: float, v: float) -> tuple[float, float]:
        return (x0 + u * gw, y0 + v * gh)

    _stroke(d, [P(0.44, 0.03), P(0.44, 0.97)], color, w)          # 长竖
    _stroke(d, [P(0.06, 0.22), P(0.72, 0.22)], color, w)          # 上横
    _stroke(d, [P(0.02, 0.52), P(0.86, 0.52)], color, w)          # 中横
    _stroke(d, [P(0.72, 0.20), P(0.72, 0.80)]                     # 右竖 + 钩
            + _quad(P(0.72, 0.80), P(0.72, 0.88), P(0.58, 0.89), 20),
            color, w)
    _stroke(d, [P(0.78, 0.06), P(0.97, 0.23)], color, w * 1.1)    # 右上点


def _arc(cx, cy, rx, ry, a0, a1, steps: int = 56) -> list[tuple[float, float]]:
    """椭圆弧采样。角度按数学约定（0°=右、逆时针为正），屏幕 y 轴翻转。"""
    pts = []
    for i in range(steps + 1):
        a = math.radians(a0 + (a1 - a0) * i / steps)
        pts.append((cx + rx * math.cos(a), cy - ry * math.sin(a)))
    return pts


def _arc_tube(d, cx, cy, rx, ry, a0, a1, color: str, w: float,
              steps: int = 72) -> None:
    """粗圆弧：外弧 + 内弧反向围成一个闭合环再填充。

    不能用 ``line(joint="curve")`` 画密集折线 —— 段与段的接缝会漏出白点，
    放大看是一排小孔。填充多边形是"一次成形"，没有接缝。
    """
    outer = _arc(cx, cy, rx + w / 2, ry + w / 2, a0, a1, steps)
    inner = _arc(cx, cy, rx - w / 2, ry - w / 2, a0, a1, steps)[::-1]
    d.polygon(outer + inner, fill=color)
    mid = _arc(cx, cy, rx, ry, a0, a1, 1)                  # 两个端头的圆帽
    for px, py in mid:
        d.ellipse((px - w / 2, py - w / 2, px + w / 2, py + w / 2), fill=color)


def _glyph_g(d, box, color: str, w: float) -> None:
    """几何 G：从右上开口逆时针绕一圈到右侧中线，再收一段中横。

    曲线从 58° 起绕到 360°，缺口留在右上方 —— 这正是 G 和 C 的唯一区别。
    """
    x0, y0, x1, y1 = box
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    rx, ry = (x1 - x0) / 2 - w / 2, (y1 - y0) / 2 - w / 2
    _arc_tube(d, cx, cy, rx, ry, 58, 360, color, w)
    _stroke(d, [(cx + rx, cy), (cx - rx * 0.15, cy)], color, w)


def _glyph_r(d, box, color: str, w: float) -> None:
    """几何 R：左竖 + 椭圆碗 + 一条斜腿。

    碗只占字高的 44%（半径 22%）：碗一旦太大，腿就只剩一点点垂直空间，
    会摊成一条横杠 —— 看起来像 P 而不是 R。腿从碗的 4 点钟方向出发。
    """
    x0, y0, x1, y1 = box
    stem = x0 + w / 2
    _stroke(d, [(stem, y0 + w / 2), (stem, y1 - w / 2)], color, w)

    ry = (y1 - y0) * 0.26
    rx = min(ry * 1.20, (x1 - x0) * 0.55)                  # 碗略宽于高才不显瘦
    cy = y0 + w / 2 + ry
    _arc_tube(d, stem, cy, rx, ry, 90, -90, color, w)       # 碗：上→右→下
    _stroke(d, [(stem + rx * 0.70, cy + ry * 0.70),
                (x1 - w / 2, y1 - w / 2)], color, w)        # 腿


def _glyph(letter: str, d, box, color: str, w: float) -> None:
    (_glyph_g if letter == "G" else _glyph_r)(d, box, color, w)


# ── 候选图形 ────────────────────────────────────────────────────────
# 每个函数只负责在已铺好底的画布上画图形；底色和圆角由 _canvas 统一处理。

def _open_book_draw(d) -> None:
    left, right = _open_book()
    for page in (left, right):
        _poly(d, page, fill=PAPER, outline=INK, width=20)
    _stroke(d, [(512, 520), (512, 750)], INK, 22)          # 装订缝


def draw_a(d) -> None:
    """A：摊开的书 ＋ 对话气泡。最直白的一版：书在下、聊在上。

    气泡故意**偏右上**：居中压在大书上，48px 的剪影会变成"头 + 肩"的人形。
    """
    _open_book_draw(d)
    d.rounded_rectangle((470, 156, 852, 390), 110, fill=ACCENT)
    d.polygon([(548, 374), (660, 374), (520, 476)], fill=ACCENT)
    for cx in (556, 661, 766):
        d.ellipse((cx - 24, 249, cx + 24, 297), fill=PAPER)


def draw_b(d) -> None:
    """B：合起的书 ＋ 气泡形书签带。书是实体，书签是"对话"的替身。"""
    d.rounded_rectangle((232, 206, 792, 812), 56, fill=PAPER, outline=INK, width=20)
    _stroke(d, [(336, 246), (336, 772)], INK, 16)          # 书脊线
    d.rounded_rectangle((476, 182, 548, 590), 40, fill=ACCENT)
    d.rounded_rectangle((398, 560, 626, 744), 92, fill=ACCENT)
    d.polygon([(430, 716), (520, 716), (398, 812)], fill=ACCENT)   # 尾巴留在封面内
    d.ellipse((454, 626, 502, 674), fill=PAPER)
    d.ellipse((522, 626, 570, 674), fill=PAPER)


def draw_c(d) -> None:
    """C：圆角方印「书」＋ 气泡尾。印章与气泡合成一个形状。"""
    d.rounded_rectangle((206, 168, 818, 780), 132, fill=ACCENT)
    d.polygon([(318, 742), (500, 742), (276, 900)], fill=ACCENT)   # 气泡尾
    d.rounded_rectangle((250, 212, 774, 736), 96, outline=PAPER, width=12)
    _shu(d, (300, 268, 700, 690), PAPER, 52)


def draw_d(d) -> None:
    """D：纸页折角 ＋ 对话气泡。比"书本"更像"一张纸"，最轻。"""
    page = [(262, 156), (566, 156), (754, 344), (754, 852), (262, 852)]
    _poly(d, page, fill=PAPER, outline=INK, width=18)
    d.polygon([(566, 156), (754, 344), (566, 344)], fill=FOLD)
    _stroke(d, [(566, 156), (566, 344), (754, 344)], INK, 14)
    for y, x1 in ((416, 700), (484, 640), (552, 672)):
        d.rounded_rectangle((314, y, x1, y + 24), 12, fill=FAINT)
    d.rounded_rectangle((466, 556, 862, 744), 92, fill=ACCENT)
    d.polygon([(548, 720), (636, 720), (486, 832)], fill=ACCENT)
    for cx in (516, 572, 628):
        d.ellipse((cx - 20, 630, cx + 20, 670), fill=PAPER)


def _book_e(d, *, lines: bool = True, dot: bool = True,
            bands: tuple[int, ...] = (340, 470, 600)) -> None:
    """E 的底子：金色书脊 + 层叠书页。字母版都从它长出来，保证同一副骨架。"""
    # 后面再露一页，才有"层叠"的意思；只露出上沿与右沿
    d.rounded_rectangle((356, 184, 836, 788), 36, fill=PAPER, outline=INK, width=18)
    d.rounded_rectangle((332, 208, 812, 812), 36, fill=PAPER, outline=INK, width=18)
    d.rounded_rectangle((196, 208, 372, 812), 36, fill=ACCENT)
    for y in bands:                                         # 书脊竹节
        _stroke(d, [(214, y), (354, y)], PAPER, 14)
    if lines:
        for y, x1 in ((368, 700), (436, 644), (504, 680)):
            d.rounded_rectangle((432, y, x1, y + 22), 11, fill=FAINT)
    if dot:
        d.ellipse((666, 636, 774, 744), fill=ACCENT)        # 批注点


def draw_e(d) -> None:
    """E：金色书脊 ＋ 书页 ＋ 一枚批注点。三色都在，最"产品化"。"""
    _book_e(d)


# ── 字母版：E 的骨架 × 一个字母 ─────────────────────────────────────

def _letter_spine(letter: str):
    """字母烫在书脊上 —— 精装书脊印字。竹节挪到上下两端给它让位。"""
    def draw(d) -> None:
        _book_e(d, bands=(286, 700))
        # R 横向占位比 G 大（竖 + 碗 + 腿），同一个框会把它挤成椭圆
        box = (212, 392, 356, 626) if letter == "G" else (204, 386, 362, 632)
        _glyph(letter, d, box, PAPER, 28)
    return draw


def _letter_cover(letter: str):
    """字母占据封面 —— 整枚图标就是一个字母 + 一本书的边框。"""
    def draw(d) -> None:
        _book_e(d, lines=False)
        box = (400, 306, 740, 646) if letter == "G" else (420, 296, 730, 700)
        _glyph(letter, d, box, INK, 66)
    return draw


def _letter_badge(letter: str):
    """金圆徽章里放字母 —— 保住 E 的剪影，只把批注点换成品牌。"""
    def draw(d) -> None:
        _book_e(d, dot=False)
        d.ellipse((604, 574, 824, 794), fill=ACCENT)
        box = (638, 608, 790, 760) if letter == "G" else (650, 612, 786, 760)
        _glyph(letter, d, box, PAPER, 26)
    return draw


def _line_art(d, color: str) -> None:
    """纯线稿：书页轮廓 + 装订缝 + 气泡轮廓 + 气泡尾。没有填充、没有点。"""
    left, right = _open_book()
    for page in (left, right):
        _poly(d, page, outline=color, width=38)
    _stroke(d, [(512, 520), (512, 750)], color, 38)
    d.rounded_rectangle((470, 156, 852, 390), 110, outline=color, width=38)
    _stroke(d, [(548, 374), (520, 476), (660, 374)], color, 38)   # 气泡尾


def draw_f(d) -> None:
    """F：单色线稿，深底白线。缩到 16px 反而是最干净的一版。"""
    _line_art(d, PAPER)


def draw_f_light(d) -> None:
    """F 的亮色版：**同一张线稿**，只把白线换成墨线、深底换成纸底。"""
    _line_art(d, INK)


# ── A / F 骨架上加字母 ──────────────────────────────────────────────

def _letter_in_bubble(letter: str):
    """字母写在气泡里 —— 原来那三个点就是"话"，换成字母信息量不变。"""
    def draw(d) -> None:
        _open_book_draw(d)
        d.rounded_rectangle((470, 156, 852, 390), 110, fill=ACCENT)
        d.polygon([(548, 374), (660, 374), (520, 476)], fill=ACCENT)
        box = (591, 203, 731, 343) if letter == "G" else (592, 206, 724, 338)
        _glyph(letter, d, box, PAPER, 26)
    return draw


def _letter_on_page(letter: str):
    """字母印在右页上 —— 像书里的大字标题。没有气泡，构图最干净。

    书页是向右下斜的平行四边形，方形框直接往里塞会顶到右上角：
    字母框要缩小并往视觉中心挪。
    """
    def draw(d) -> None:
        _open_book_draw(d)
        box = (566, 588, 728, 750) if letter == "G" else (586, 580, 726, 750)
        _glyph(letter, d, box, INK, 36)
    return draw


def _letter_dark(letter: str):
    """深色线稿 + 气泡里的白字母：F 的骨架，字母填白（描边会碎）。"""
    def draw(d) -> None:
        left, right = _open_book()
        for page in (left, right):
            _poly(d, page, outline=PAPER, width=38)
        _stroke(d, [(512, 520), (512, 750)], PAPER, 38)
        d.rounded_rectangle((470, 156, 852, 390), 110, outline=PAPER, width=38)
        _stroke(d, [(548, 374), (520, 476), (660, 374)], PAPER, 38)
        box = (599, 211, 723, 335) if letter == "G" else (592, 207, 724, 339)
        _glyph(letter, d, box, PAPER, 26)
    return draw


SHAPES = {
    "A": ("摊开的书 ＋ 对话气泡", draw_a, BG),
    "B": ("合起的书 ＋ 气泡书签", draw_b, BG),
    "C": ("圆角方印「书」＋ 气泡尾", draw_c, BG),
    "D": ("纸页折角 ＋ 对话气泡", draw_d, BG),
    "E": ("金色书脊 ＋ 批注点", draw_e, BG),
    "F": ("线稿 · 深底白线", draw_f, DARK),
    "FL": ("线稿 · 纸底墨线", draw_f_light, BG),
    "G1": ("G · 书脊烫字", _letter_spine("G"), BG),
    "G2": ("G · 封面大字", _letter_cover("G"), BG),
    "G3": ("G · 金色徽章", _letter_badge("G"), BG),
    "R1": ("R · 书脊烫字", _letter_spine("R"), BG),
    "R2": ("R · 封面大字", _letter_cover("R"), BG),
    "R3": ("R · 金色徽章", _letter_badge("R"), BG),
    "AG": ("G · 气泡里的字母", _letter_in_bubble("G"), BG),
    "AR": ("R · 气泡里的字母", _letter_in_bubble("R"), BG),
    "AG2": ("G · 印在书页上", _letter_on_page("G"), BG),
    "AR2": ("R · 印在书页上", _letter_on_page("R"), BG),
    "FG": ("G · 深色线稿", _letter_dark("G"), DARK),
    "FR": ("R · 深色线稿", _letter_dark("R"), DARK),
}

NOTES = {"F": "浅色任务栏更跳", "FL": "深色任务栏更跳"}

# 预览只画当前这一轮；其余候选仍可用 --render，只是不再占验收图的位置
PREVIEW_KEYS = ["F", "FL"]


def render_candidate(key: str) -> Image.Image:
    key = key.upper()
    if key not in SHAPES:
        raise SystemExit(
            f"没有这个候选：{key}（可选 {', '.join(SHAPES)}）")
    _name, fn, bg = SHAPES[key]
    img, d = _canvas(bg)
    fn(d)
    return img


# ── 验收图 ──────────────────────────────────────────────────────────

def _font(size: int, bold: bool = False):
    """预览图上的文字用系统字体即可 —— 它不进入任何产物，只是给人看的。"""
    for name in (("msyhbd.ttc", "msyh.ttc") if bold else ("msyh.ttc",)):
        p = Path("C:/Windows/Fonts") / name
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size)
            except OSError:
                pass
    return ImageFont.load_default(size)


def build_preview() -> Path:
    cell = 512
    gap = 48
    margin = 72
    title_h = 132
    label_h = 104
    cols = min(3, len(PREVIEW_KEYS))
    rows = math.ceil(len(PREVIEW_KEYS) / cols)
    width = margin * 2 + cols * cell + (cols - 1) * gap
    height = margin + title_h + rows * (cell + label_h) + (rows - 1) * (gap + 8) + margin

    sheet = Image.new("RGB", (width, height), "#ffffff")
    d = ImageDraw.Draw(sheet)

    d.text((margin, margin - 8), "Recto · 最终对比：同一张线稿，两套配色",
           font=_font(42, bold=True), fill=INK)
    d.text((margin, margin + 56),
           "图形完全一致（无填充、无省略号），只换颜色   ——   右侧小图是 48 / 24 / 16 px 的实际大小",
           font=_font(22), fill="#6d6862")

    top = margin + title_h
    for i, key in enumerate(PREVIEW_KEYS):
        name, fn, bg = SHAPES[key]
        col, row = i % cols, i // cols
        x = margin + col * (cell + gap)
        y = top + row * (cell + label_h + gap + 8)

        img, dd = _canvas(bg)
        fn(dd)
        icon = img.resize((cell, cell), Image.Resampling.LANCZOS)
        sheet.paste(icon, (x, y), icon)        # 用 alpha 贴，四角透明

        key_font = _font(40, bold=True)
        d.text((x, y + cell + 6), key, font=key_font, fill=ACCENT)
        # 编号有 A / G1 / FL 三种宽度，间距要量出来，不能写死
        offset = d.textlength(key, font=key_font) + 18
        d.text((x + offset, y + cell + 14), name, font=_font(28), fill=INK)
        if key in NOTES:
            d.text((x, y + cell + 58), NOTES[key], font=_font(22), fill="#6d6862")

        # 小尺寸实拍：图标的验收标准是"最小还认得出"，不是 512 好看
        thumb_x = x + cell
        for size in (16, 24, 48):
            t = icon.resize((size, size), Image.Resampling.LANCZOS)
            sheet.paste(t, (thumb_x - size, y + cell + 30), t)
            thumb_x -= size + 12

    sheet.save(PREVIEW)
    return PREVIEW


# ── 正式资源 ────────────────────────────────────────────────────────

SIZES = (16, 24, 32, 48, 64, 128, 256)


def render_assets(key: str) -> list[Path]:
    img = render_candidate(key)
    ico = WEB / "icon.ico"
    # Pillow 会对每一档单独做 LANCZOS 缩略，喂一张 1024 母版即可
    img.save(ico, format="ICO", sizes=[(s, s) for s in SIZES])
    png = WEB / "icon-192.png"
    img.resize((192, 192), Image.Resampling.LANCZOS).save(png)
    return [ico, png]


def main(argv: list[str]) -> int:
    args = argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if args[0] == "--preview":
        out = build_preview()
        print(f"候选图：{out}")
        print("尺寸：" + " / ".join(f"{s}px" for s in SIZES) + "（仅 --render 时写入）")
        return 0
    if args[0] == "--render" and len(args) >= 2:
        outs = render_assets(args[1])
        for p in outs:
            print(f"已写入：{p}")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
