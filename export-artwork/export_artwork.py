"""按期刊要求导出 matplotlib 图稿，并从导出的文件里实测各项指标。

用法: python export_artwork.py <要求.json> <作图脚本.py> <输出目录>

产出: <输出目录>/<file_name> 与 <输出目录>/preflight.json
退出码: 0 = 图与报告已写出（是否合格看报告的 all_pass）；2 = 输入不合法；1 = 作图或导出失败。
        退出码非 0 时输出目录里不会有报告，也不会留下上一次运行的同名图和报告。

代码顺序: 读要求 -> 运行作图脚本 -> 整理字体 -> 排版 -> 绘制（TIFF / PDF / EPS）-> 实测 -> 主流程
"""
import contextlib
import importlib.util
import io
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
import traceback
import warnings
import zlib
import base64
from pathlib import Path as FsPath

sys.dont_write_bytecode = True          # 不在作图脚本旁边留下 __pycache__
os.environ["MPLBACKEND"] = "Agg"

import numpy as np
import matplotlib as mpl

mpl.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import cbook, font_manager
from matplotlib.axes._base import _AxesBase
from matplotlib.backend_bases import RendererBase
from matplotlib.backends import backend_agg, backend_pdf, backend_ps
from matplotlib.collections import QuadMesh
from matplotlib.figure import Figure
from matplotlib.legend import Legend
from matplotlib.path import Path
from matplotlib.text import Annotation, Text
from matplotlib.ticker import FixedLocator, LogLocator, MaxNLocator
from matplotlib.transforms import Affine2D, Bbox, IdentityTransform, TransformedBbox
from PIL import Image

try:
    import pymupdf
except ImportError:                     # 旧版 PyMuPDF 只提供 fitz 这个名字
    import fitz as pymupdf

Image.MAX_IMAGE_PIXELS = None           # 双栏 1200 dpi 会超过 Pillow 的默认提醒线

MM = 25.4
PAD_MM = 1.5             # 内容到图幅边缘的白边
LINE_MARGIN = 1.02       # 细线加粗到下限的倍数，避开取整误差
IMAGE_MARGIN = 1.02      # 内嵌位图按要求 dpi 的倍数重采样
GOAL_PT = 7.0            # 排版时希望最小字号达到的值
SEARCH_SECONDS = 15      # 排版搜索的时间上限
SMOOTH_MESH = "export-artwork-mesh"      # 标记 matplotlib 或脚本要求存成位图的色块网格
MAX_REPAINT = 1200000    # 拼合半透明重叠区最多补写的数字与指令个数，控制体积和耗时
REPAINT_SECONDS = 25     # 拼合半透明重叠区的时间上限


def warn(message):
    print(f"[export_artwork] {message}", file=sys.stderr)


# ---------------------------------------------------------------- 读要求

class InputError(Exception):
    """要求或作图脚本不合法。"""


def load_requirements(path):
    try:
        req = json.loads(FsPath(path).read_text(encoding="utf-8-sig"))
    except OSError as e:
        raise InputError(f"读不到要求文件: {e}")
    except ValueError as e:
        raise InputError(f"要求文件不是合法的 JSON: {e}")
    if not isinstance(req, dict):
        raise InputError("要求文件的最外层必须是对象")

    def number(key, low, high):
        v = req.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise InputError(f"{key} 必须是数字，现在是 {v!r}")
        if not low <= v <= high:
            raise InputError(f"{key} 应在 {low}–{high} 之间，现在是 {v}")

    def choice(key, options):
        v = req.get(key)
        low = v.strip().lower() if isinstance(v, str) else v
        for o in options:
            if low == (o.lower() if isinstance(o, str) else o):
                req[key] = o
                return
        raise InputError(f"{key} 应为 {' / '.join(map(str, options))}，现在是 {v!r}")

    name = req.get("file_name")
    if (not isinstance(name, str) or not name.strip() or name in (".", "..")
            or re.search(r'[/\\\x00]', name) or name.lower() == "preflight.json"):
        raise InputError(f"file_name 必须是不含路径的文件名，现在是 {name!r}")
    choice("format", ["TIFF", "PDF", "EPS"])
    number("width_mm", 10, 1000)
    number("max_height_mm", 10, 2000)
    number("dpi", 50, 2400)
    number("max_file_size_mb", 1e-6, 1e6)
    if not isinstance(req.get("transparency_allowed"), bool):
        raise InputError("transparency_allowed 必须是 true 或 false")
    if req["format"] == "TIFF":
        choice("color_mode", ["RGB", "CMYK", "Grayscale"])
        if isinstance(req.get("compression"), str) and req["compression"].strip().lower() in ("", "none"):
            req["compression"] = None
        if req.get("compression") is not None:
            choice("compression", ["LZW"])
        if req["width_mm"] * req["max_height_mm"] * (req["dpi"] / MM) ** 2 > 4e9:
            raise InputError("尺寸与 dpi 的组合过大")
    else:
        # 期刊没提这两项时可能写 null：字体照样嵌入，线宽不设下限，报告里要求值如实写 null
        req["unstated"] = [k for k in ("fonts", "min_line_width_pt") if k in req and req[k] is None]
        req.update({k: {"fonts": "embed", "min_line_width_pt": 0}[k] for k in req["unstated"]})
        choice("fonts", ["embed", "outline"])
        number("min_line_width_pt", 0, 20)
    expected = {"TIFF": (".tif", ".tiff"), "PDF": (".pdf",), "EPS": (".eps",)}[req["format"]]
    if not name.lower().endswith(expected):
        warn(f"file_name 的扩展名与 format={req['format']} 不一致，按 format 写出")
    return req


# ---------------------------------------------------------------- 运行作图脚本

def load_figure(script):
    """导入作图脚本并取得 make_figure() 返回的 Figure。脚本本身不会被修改。"""
    script = FsPath(script).resolve()
    if not script.is_file():
        raise InputError(f"找不到作图脚本: {script.name}")
    sys.path.insert(0, str(script.parent))      # 允许 import 同级文件
    os.chdir(script.parent)                     # 允许用相对路径读同级数据
    sys.argv = [str(script)]
    plt.switch_backend("Agg")
    mpl.use = plt.switch_backend = lambda *a, **k: None   # 脚本里切换交互后端时忽略
    spec = importlib.util.spec_from_file_location("artwork_script", script)
    if spec is None:
        raise InputError(f"作图脚本不是 .py 文件: {script.name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["artwork_script"] = module
    spec.loader.exec_module(module)
    make = getattr(module, "make_figure", None)
    if not callable(make):
        raise InputError("作图脚本里没有 make_figure() 函数")
    result = make()
    parts = result if isinstance(result, (tuple, list)) else [result]
    for item in parts:
        if isinstance(item, Figure):
            return item
    raise InputError(f"make_figure() 应返回 matplotlib Figure，实际返回 {type(result).__name__}")


def override_rcparams(req):
    """脚本可能改过 rcParams；与导出有关的几项由这里决定，其余保持脚本的设置。"""
    for key, value in {
        "savefig.bbox": None, "savefig.transparent": False,
        "pdf.fonttype": 42, "pdf.use14corefonts": False, "pdf.inheritcolor": False,
        "pdf.compression": 9,
        "ps.fonttype": 42, "ps.useafm": False, "ps.usedistiller": None,
        "text.usetex": False,
        "image.composite_image": False,   # 合并多张半透明位图时 matplotlib 会把透明度算两次，由下面自己叠
        "agg.path.chunksize": mpl.rcParams["agg.path.chunksize"] or 20000,
    }.items():
        mpl.rcParams[key] = value


def luminance(rgb):
    return 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]


def lighten_canvas(fig, dark):
    """深色底图改成白色画布：坐标框内保留原底色，框外的浅色文字和刻度改成黑色。做不到时返回 False。"""
    if not fig.axes or not all(ax.axison for ax in fig.axes) or fig.images or fig.lines or fig.patches:
        return False                         # 没有坐标框兜底，浅色内容会消失
    fig.dpi = 100
    renderer = backend_agg.FigureCanvasAgg(fig).get_renderer()
    fig.draw(renderer)
    covered = []
    for ax in fig.axes:                      # 透明的坐标框原来透出画布底色，现在自己填上
        patch, box = ax.patch, ax.bbox.extents
        seen = any(np.allclose(box, other, atol=1) for other in covered)
        r, g, b, a = patch.get_facecolor()
        a = a if patch.get_visible() else 0
        if a < 1 and not seen:
            patch.set(facecolor=blend((r, g, b), a, dark), alpha=None, visible=True)
        covered.append(box)

    def faint(color):
        color = mpl.colors.to_rgba(color)
        return color[3] > 0 and luminance(blend(color, color[3], dark)) > 0.6
    framed = {t for legend in fig.findobj(Legend) if legend.get_frame_on() and legend.get_frame().get_alpha() != 0
              and luminance(legend.get_frame().get_facecolor()) < 0.5 for t in legend.get_texts()}
    ticks = set()
    for ax in fig.axes:
        for axis in [getattr(ax, f"{k}axis") for k in "xyz" if hasattr(ax, f"{k}axis")]:
            for which in ("major", "minor"):
                marks = axis.get_major_ticks() if which == "major" else axis.get_minor_ticks()
                ticks |= {t for tick in marks for t in (tick.label1, tick.label2)}
                if marks and faint(marks[0].label1.get_color()):
                    axis.set_tick_params(which=which, labelcolor="black")
                if marks and faint(marks[0].tick1line.get_color()):
                    axis.set_tick_params(which=which, color="black")
        for spine in ax.spines.values():
            if faint(spine.get_edgecolor()):
                spine.set_edgecolor("black")
    for text in fig.findobj(Text):
        if text in framed or text in ticks or not text.get_text().strip() or not faint(text.get_color()):
            continue
        center = text.get_window_extent(renderer).get_points().mean(0)
        if not any(ax.patch.get_path().contains_point(center, ax.patch.get_transform()) for ax in fig.axes):
            text.set_color("black")
    return True


def prepare_figure(fig, white_only=False):
    """统一画布底色，取消栅格化与 LaTeX 标记。white_only: 深色底也改成白底（TIFF 的要求）。"""
    face = mpl.colors.to_rgba(fig.get_facecolor())
    flat = tuple(c * face[3] + 1 - face[3] for c in face[:3])
    background = (1.0, 1.0, 1.0) if luminance(flat) >= 0.5 else flat
    if background != WHITE and white_only and lighten_canvas(fig, flat):
        background = WHITE
        warn("图稿是深色底，画布改成白色；坐标框内保留原底色，框外的浅色文字改成黑色")
    elif background != WHITE:
        warn("图稿是深色底，保留原底色（改成白底会让浅色文字消失）")
    fig.patch.set(facecolor=background, edgecolor="none", linewidth=0, alpha=None, visible=True)
    fig.set_frameon(True)
    for artist in fig.findobj():
        if isinstance(artist, QuadMesh) and artist.get_rasterized():
            artist.set_gid(SMOOTH_MESH)
        if artist.get_rasterized():
            artist.set_rasterized(False)
        if hasattr(artist, "set_rasterization_zorder"):
            artist.set_rasterization_zorder(None)
        if isinstance(artist, Text):
            artist.set_usetex(False)
            if hasattr(artist, "set_fontfeatures") and artist.get_fontfeatures() is None:
                artist.set_fontfeatures(["-liga", "-clig", "-dlig"])   # 连字会让 "file" 搜不到
        # 相对“画布”定位的图例和标注改为相对 transFigure，调整显示区域时才会跟着内容走
        if isinstance(artist, Legend) and artist.parent is fig:
            anchor = artist._bbox_to_anchor
            if anchor is None or getattr(getattr(anchor, "_transform", None), "_boxout", None) is fig.bbox:
                box = artist.get_bbox_to_anchor().transformed(fig.transFigure.inverted())
                artist.set_bbox_to_anchor(Bbox(box.get_points()), fig.transFigure)
        if isinstance(artist, Annotation):
            if artist.xycoords == "figure fraction":
                artist.xycoords = fig.transFigure
            if artist.anncoords == "figure fraction":
                artist.anncoords = fig.transFigure
    return background


# ---------------------------------------------------------------- 整理字体

CJK_FIRST = ["Noto Sans CJK SC", "Noto Sans SC", "Source Han Sans SC", "Source Han Sans CN",
             "WenQuanYi Micro Hei", "WenQuanYi Zen Hei", "Microsoft YaHei", "SimHei",
             "Droid Sans Fallback", "Hiragino Sans GB", "PingFang SC", "Heiti TC", "STHeiti",
             "Songti SC", "Arial Unicode MS", "SimSun", "AR PL UMing CN"]
GENERIC = ("sans-serif", "serif", "monospace", "cursive", "fantasy")
charmaps = {}


def charmap(path):
    if path not in charmaps:
        try:
            charmaps[path] = frozenset(font_manager.get_font(path).get_charmap())
        except Exception:                      # 彩色表情等无法加载的字体
            charmaps[path] = frozenset()
    return charmaps[path]


def resolved_fonts(prop):
    """这个字体设置实际会用到的字体文件，按回退顺序。"""
    manager = font_manager.fontManager
    try:
        return [str(p) for p in manager._find_fonts_by_props(prop)]
    except Exception:
        return [str(font_manager.findfont(prop))]


def find_covering_font(chars):
    """在本机字体里找能显示 chars 的一款；没有能全部覆盖的就取覆盖最多的。"""
    def rank(entry):
        preferred = CJK_FIRST.index(entry.name) if entry.name in CJK_FIRST else len(CJK_FIRST)
        plain = entry.style == "normal" and str(entry.weight) in ("400", "normal", "regular", "book")
        return (not plain, preferred, entry.name)

    best, best_count, start = None, 0, time.time()
    for entry in sorted(font_manager.fontManager.ttflist, key=rank):
        if re.search(r"emoji|last ?resort", entry.name, re.I):
            continue
        count = len(chars & charmap(entry.fname))
        if count > best_count:
            best, best_count = entry, count
            if count == len(chars):
                break
        if time.time() - start > 10:
            break
    return best


def drawn_texts(fig):
    return [t for t in fig.findobj(Text) if t.get_visible() and t.get_text().strip()]


def text_chars(text):
    s = text.get_text()
    if cbook.is_math_text(s) and text.get_parse_math():
        s = "".join(re.split(r"(?<!\\)\$", s)[::2])    # 公式之外的部分
    return {ord(c) for c in s if not c.isspace() and c.isprintable()}


def set_families(prop, extra, first=False):
    names = [n for n in prop.get_family() if n not in extra]
    prop.set_family(list(extra) + names if first else names + list(extra))


def fix_missing_glyphs(fig):
    """脚本指定的字体缺字时，补一款本机能显示的字体。返回仍然无法显示的字符。"""
    unresolved = set()
    for text in drawn_texts(fig):
        chars, prop = text_chars(text), text.get_fontproperties()
        fonts = resolved_fonts(prop)
        is_math = cbook.is_math_text(text.get_text())
        # 含公式的文字只用第一款字体，普通文字可以逐字回退
        covered = charmap(fonts[0]) if is_math else frozenset().union(*map(charmap, fonts))
        missing = chars - covered
        if not missing:
            continue
        entry = find_covering_font(chars if is_math else missing)
        if entry is None or not missing & charmap(entry.fname):
            unresolved |= missing
            continue
        unresolved |= missing - charmap(entry.fname)
        new = prop.copy()
        if new.get_file():
            new.set_file(None)
        set_families(new, [entry.name], first=is_math)
        text.set_fontproperties(new)
        for generic in GENERIC:               # 刻度等后来才生成的文字也能回退
            names = list(mpl.rcParams[f"font.{generic}"])
            if entry.name not in names:
                mpl.rcParams[f"font.{generic}"] = names + [entry.name]
    return unresolved


def needs_rebuild(path, chars, eps):
    """OpenType-CFF 字体 matplotlib 嵌不对；EPS 靠字形名表示文字，字形名对不上字符时搜不到。"""
    from fontTools.agl import toUnicode
    from fontTools.ttLib import TTFont
    try:
        with TTFont(path, fontNumber=0, lazy=True) as font:
            if "glyf" not in font:
                return "CFF " in font
            if eps and font["post"].formatType == 3:
                return True                  # 字体里没有字形名
            cmap = font.getBestCmap() if eps else {}
            return any(toUnicode(cmap[c]) != chr(c) for c in chars if c in cmap and not chr(c).isspace())
    except Exception:
        return False


def glyph_name(code):
    """标准字形名，如 zero；没有标准名的写成 uni7535 这样的形式。"""
    from fontTools.agl import UV2AGL
    return UV2AGL.get(code) or (f"uni{code:04X}" if code < 0x10000 else f"u{code:X}")


def rebuild_font(path, chars, family, folder):
    """用原字体的字形重建一份 TrueType 子集，字形名按标准命名，供 Type 42 嵌入。"""
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.cu2quPen import Cu2QuPen
    from fontTools.pens.recordingPen import DecomposingRecordingPen
    from fontTools.pens.ttGlyphPen import TTGlyphPen
    from fontTools.ttLib import TTFont
    font = TTFont(path, fontNumber=0)
    cmap, source, upem = font.getBestCmap(), font.getGlyphSet(), font["head"].unitsPerEm
    # 只保留用到的字符，另加西文、负号和常用单位符号
    wanted = sorted(c for c in set(chars) | set(range(32, 127)) | {0x2212, 0xD7, 0xB0, 0xB1, 0xB5} if c in cmap)
    called = {c: glyph_name(c) for c in wanted}
    names = {".notdef": font.getGlyphOrder()[0], **{called[c]: cmap[c] for c in wanted}}
    glyphs, metrics = {}, {}
    for new, old in names.items():
        record = DecomposingRecordingPen(source)
        source[old].draw(record)
        pen = TTGlyphPen(None)
        record.replay(Cu2QuPen(pen, upem / 2000, reverse_direction="glyf" not in font))
        glyphs[new] = pen.glyph()
        metrics[new] = (font["hmtx"][old][0], 0)
    build = FontBuilder(upem, isTTF=True)
    build.setupGlyphOrder(list(names))
    build.setupCharacterMap(called)
    build.setupGlyf(glyphs)
    for name in metrics:
        metrics[name] = (metrics[name][0], getattr(build.font["glyf"][name], "xMin", 0) or 0)
    build.setupHorizontalMetrics(metrics)
    build.setupHorizontalHeader(ascent=font["hhea"].ascent, descent=font["hhea"].descent)
    os2 = font["OS/2"] if "OS/2" in font else None
    weight = getattr(os2, "usWeightClass", 400)
    italic = bool(font["post"].italicAngle)
    style = " ".join(["Bold"] * (weight >= 600) + ["Italic"] * italic) or "Regular"
    build.setupNameTable({"familyName": family, "styleName": style, "fullName": f"{family} {style}",
                          "psName": re.sub(r"[^A-Za-z0-9]", "", family) + "-" + style.replace(" ", ""),
                          "version": "Version 1.000", "uniqueFontIdentifier": f"{family} {style}"})
    build.setupOS2(usWeightClass=weight, sTypoAscender=font["hhea"].ascent, sTypoDescender=font["hhea"].descent)
    build.setupPost(italicAngle=font["post"].italicAngle)
    target = os.path.join(folder, f"font{len(os.listdir(folder))}.ttf")
    build.save(target)
    return target


def replace_unembeddable_fonts(fig, folder, eps):
    """把不能直接正确嵌入的字体换成等形的 TrueType 子集。"""
    entries = {str(e.fname): e for e in font_manager.fontManager.ttflist}
    chars = set().union(*[{ord(c) for c in t.get_text()} for t in drawn_texts(fig)] or [set()])
    renamed = {}

    def swap(prop):
        changed = False
        for path in resolved_fonts(prop):
            if path not in renamed:
                renamed[path] = None
                if needs_rebuild(path, chars, eps):
                    base = entries[path].name if path in entries else FsPath(path).stem
                    family = f"{base} TT"
                    font_manager.fontManager.addfont(rebuild_font(path, chars, family, folder))
                    for cache in ("_findfont_cached", "_find_fonts_by_props"):
                        clear = getattr(getattr(font_manager.fontManager, cache, None), "cache_clear", None)
                        if clear:
                            clear()
                    renamed[path] = (base, family)
            if renamed[path]:
                changed = True
        return changed

    for text in drawn_texts(fig):
        prop = text.get_fontproperties()
        if swap(prop):
            new = prop.copy()
            families = []
            if new.get_file():
                families = [renamed[str(new.get_file())][1]]
                new.set_file(None)
            else:
                table = dict(v for v in renamed.values() if v)
                for name in new.get_family():
                    names = mpl.rcParams[f"font.{name}"] if name in GENERIC else [name]
                    families += [table.get(n, n) for n in names]
            new.set_family(families)
            text.set_fontproperties(new)
    table = dict(v for v in renamed.values() if v)
    for generic in GENERIC:
        mpl.rcParams[f"font.{generic}"] = [table.get(n, n) for n in mpl.rcParams[f"font.{generic}"]]


def keep_text_under_effects(fig):
    """带描边特效的文字会被 matplotlib 画成路径；在上面再写一遍真文字，保证能选中和搜索。"""
    for text in drawn_texts(fig):
        effects = text.get_path_effects()
        if not effects:
            continue

        def draw(renderer, _text=text, _effects=effects, _draw=text.draw):
            _draw(renderer)
            _text.set_path_effects([])
            try:
                _draw(renderer)
            finally:
                _text.set_path_effects(_effects)
        text.draw = draw


# ---------------------------------------------------------------- 排版
#
# 思路: 在一张“虚拟画布”上排版，再整体按 scale 缩到成图尺寸。scale 越大字越大。
# 先调整画布大小，让全部内容的外框连同白边正好等于虚拟画布，这样任何内容都不会被裁。
# 再从大到小试 scale，取第一个不产生新重叠、刻度文字也不变的。

class Probe(backend_agg.RendererAgg):
    """记录每段实际画出来的文字的位置。"""

    def __init__(self, *args):
        super().__init__(*args)
        self.texts = []

    def draw_text(self, gc, x, y, s, prop, angle, ismath=False, mtext=None):
        w, h, d = self.get_text_width_height_descent(s, prop, ismath)
        # Agg 的 y 向下，换成向上；行间留一点余量，挨得太近也算重叠
        left, right, bottom, top = 0.03 * w, 0.97 * w, -d - 0.1 * h, 1.1 * h - d
        corners = Affine2D().rotate_deg(angle).translate(x, self.height - y).transform(
            [(left, bottom), (right, bottom), (right, top), (left, top)])
        self.texts.append((s, corners.min(0), corners.max(0), prop.get_size_in_points(),
                           getattr(mtext, "axes", None)))
        super().draw_text(gc, x, y, s, prop, angle, ismath, mtext)


def overlap(lo1, hi1, lo2, hi2):
    return bool(np.all(np.minimum(hi1, hi2) - np.maximum(lo1, lo2) > 0))


def data_points(fig):
    """数据落点的屏幕坐标，用来判断图例或文字有没有压住数据。"""
    out = []
    for ax in fig.axes:
        if not ax.get_visible():
            continue
        points = []
        for line in ax.lines:
            if line.get_visible() and len(line.get_xydata()):
                p = line.get_transform().transform(np.ma.filled(line.get_xydata().astype(float), np.nan))
                p = p[np.isfinite(p).all(1)]
                if 1 < len(p) < 400:
                    t = np.linspace(0, len(p) - 1, 400)
                    p = np.column_stack([np.interp(t, np.arange(len(p)), p[:, i]) for i in (0, 1)])
                points.append(p[:: max(1, len(p) // 2000)])
        for coll in ax.collections:
            offsets = np.ma.filled(np.ma.asarray(coll.get_offsets(), float), np.nan)
            if coll.get_visible() and len(offsets) > 1:
                p = coll.get_offset_transform().transform(offsets)
                points.append(p[np.isfinite(p).all(1)][:: max(1, len(p) // 2000)])
        for patch in ax.patches:
            box = patch.get_window_extent()
            grid = np.stack(np.meshgrid(np.linspace(.1, .9, 5), np.linspace(.1, .9, 5)), -1).reshape(-1, 2)
            if patch.get_visible() and np.isfinite(box.extents).all():
                points.append(box.p0 + grid * box.size)
        if points:
            p = np.concatenate(points)
            out.append(p[((p >= ax.bbox.p0) & (p <= ax.bbox.p1)).all(1)])
    return np.concatenate(out) if out else np.empty((0, 2))


def describe_layout(fig):
    """画一遍，统计文字内容、互相重叠的次数、压住的数据点比例和坐标区面积。"""
    w, h = fig.bbox.size
    probe = Probe(math.ceil(w), math.ceil(h), fig.dpi)
    fig.draw(probe)
    texts = [t for t in probe.texts if t[0].strip()]
    boxes = [(lo, hi) for _, lo, hi, _, _ in texts]
    owners = [t[4] for t in texts]
    # 文件里的文字框比墨迹高，紧贴的两行会被当成重叠，所以按字号各放宽一点再比
    loose = [(lo - 0.12 * t[3] / 72 * fig.dpi, hi + 0.12 * t[3] / 72 * fig.dpi) for (lo, hi), t in zip(boxes, texts)]
    clashes = {("text", i, j) for i, a in enumerate(loose[:400]) for j, b in enumerate(loose[i + 1:400], i + 1)
               if overlap(*a, *b)}
    shown = [ax for ax in fig.axes if ax.get_visible()]
    axes = [(ax.bbox.p0, ax.bbox.p1) for ax in shown]
    gap = 4 / 72 * fig.dpi                   # 别的子图的坐标框外还有刻度线，多让 4 pt
    clashes |= {("axes", i, j) for i, (lo, hi) in enumerate(boxes[:400]) for j, box in enumerate(axes)
                if overlap(lo - gap * (owners[i] is not shown[j]), hi + gap * (owners[i] is not shown[j]), *box)}
    legends = [l for l in fig.findobj(Legend) if l.get_visible()]
    covers = [(b.p0, b.p1) for b in (l.get_window_extent(probe) for l in legends)]
    clashes |= {("legend", i, j) for i, (lo, hi) in enumerate(covers) for j, (a, b) in enumerate(axes)
                if overlap(lo, hi, a, b) and not (np.all(lo >= a - 1) and np.all(hi <= b + 1))}
    covers += [b for b in boxes if any(overlap(*b, *a) for a in axes)]
    points = data_points(fig)
    hidden = sum(int(((points >= lo) & (points <= hi)).all(1).sum()) for lo, hi in covers[:200])
    return {
        "strings": sorted(t[0] for t in texts),
        "min_pt": min((t[3] for t in texts), default=GOAL_PT),
        "clashes": clashes,
        "hidden": hidden / max(1, len(points)),
        "axes_area": sum(float(np.prod(b - a)) for a, b in axes) / (w * h),
    }


def freeze_ticks(fig):
    """自动刻度会随图幅改变个数；固定成原图的刻度，内容才不变。"""
    for ax in fig.findobj(_AxesBase):            # 包括 inset_axes 和副坐标轴，它们不在 fig.axes 里
        for axis in [getattr(ax, f"{k}axis") for k in "xyz" if hasattr(ax, f"{k}axis")]:
            major, minor = axis.get_major_locator(), axis.get_minor_locator()
            if isinstance(major, (MaxNLocator, LogLocator)):
                ticks, minor_ticks = axis.get_majorticklocs(), axis.get_minorticklocs()
                axis.set_major_locator(FixedLocator(ticks))
                if isinstance(minor, LogLocator):
                    axis.set_minor_locator(FixedLocator(minor_ticks))


def space_labels(fig):
    """竖排轴标题离刻度文字太近时，按行距分段的取词程序会把两者连成一个词。间距至少留 0.65 倍字号。"""
    for ax in fig.findobj(_AxesBase):
        axis = getattr(ax, "yaxis", None)
        if axis is not None and axis.label.get_text() and axis.label.get_rotation() % 180 == 90:
            if 0 <= axis.labelpad < 0.65 * axis.label.get_fontsize():
                axis.labelpad = 0.65 * axis.label.get_fontsize()


def get_renderer(fig):
    canvas = fig.canvas
    if not isinstance(canvas, backend_agg.FigureCanvasAgg):
        canvas = backend_agg.FigureCanvasAgg(fig)
    return canvas.get_renderer()


@contextlib.contextmanager
def viewport(fig, plan, dpi):
    """只显示 plan 指定的那块区域，画布坐标以它的左下角为原点（与 savefig 的 tight 裁剪同理）。"""
    x0, y0, width, height = plan["window"]
    fig.set_size_inches(*plan["size"], forward=False)
    fig.dpi = dpi
    renderer = backend_agg.RendererAgg(16, 16, dpi)      # 只用来量文字，不需要整幅画布
    saved_box = fig.bbox, fig.bbox_inches, fig.transFigure._boxout
    saved_axes = []
    for ax in fig.axes:
        locator = ax.get_axes_locator()
        ax.apply_aspect(locator(ax, renderer) if locator else None)
    for ax in fig.axes:
        position = ax.get_position(original=False).frozen()
        saved_axes.append((ax, ax.get_axes_locator()))
        ax.set_axes_locator(lambda a, r, _p=position: _p)
        ax.apply_aspect = lambda position=None: None
    w, h = fig.bbox.size
    fig.bbox_inches = Bbox.from_bounds(0, 0, width, height)
    fig.transFigure._boxout = Bbox.from_bounds(-x0 * dpi, -y0 * dpi, w, h)
    fig.transFigure.invalidate()
    fig.bbox = TransformedBbox(fig.bbox_inches, Affine2D().scale(dpi))
    fig.patch.set_bounds(x0 * dpi / w, y0 * dpi / h, width * dpi / w, height * dpi / h)
    try:
        yield
    finally:
        for ax, locator in saved_axes:
            ax.set_axes_locator(locator)
            del ax.apply_aspect
        fig.bbox, fig.bbox_inches, fig.transFigure._boxout = saved_box
        fig.transFigure.invalidate()
        fig.patch.set_bounds(0, 0, 1, 1)


class Layout:
    def __init__(self, fig, width_in, max_height_in, round_to_points):
        self.fig = fig
        self.engine = fig.get_layout_engine()
        if type(self.engine).__name__ == "PlaceHolderLayoutEngine":
            self.engine = None
        fig.set_layout_engine("none")
        self.original = fig.get_size_inches().copy()
        self.positions = [(ax, ax.get_position(True).frozen(), ax.get_position().frozen())
                          for ax in fig.axes]
        height_in = min(width_in * self.original[1] / self.original[0], max_height_in - 0.02 / MM)
        if round_to_points:      # EPS 的 BoundingBox 是整数 pt
            width_in = round(width_in * 72) / 72
            height_in = max(1, min(round(height_in * 72), math.floor(max_height_in * 72))) / 72
        self.target = np.array([width_in, height_in])

    def reset(self, positions=None):
        for ax, original, active in positions or self.positions:
            ax._set_position(original, "original")
            ax._set_position(active, "active")

    def content_box(self):
        box = self.fig.get_tightbbox(get_renderer(self.fig))
        if not np.isfinite(box.extents).all() or box.width <= 0 or box.height <= 0:
            return Bbox.from_bounds(0, 0, *self.fig.get_size_inches())
        return box

    def arrange(self, size, tight):
        self.fig.set_size_inches(*size, forward=False)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            if self.engine is not None:
                self.engine.execute(self.fig)
            elif tight:
                self.fig.tight_layout()
                self.fig.set_layout_engine("none")
        for ax in self.fig.axes:
            locator = ax.get_axes_locator()
            ax.apply_aspect(locator(ax, get_renderer(self.fig)) if locator else None)
        return self.content_box()

    def solve(self, scale, tight=False, extra=(0, 0, 0, 0)):
        """求画布大小，使内容外框加白边等于虚拟画布。放不下时返回 None。"""
        self.reset()
        canvas = self.target / scale
        pad = PAD_MM / MM / scale
        margins = np.array(extra) + pad                      # 左 下 右 上
        room = canvas - margins[:2] - margins[2:]
        if (room <= 0).any():
            return None
        size, best, previous = canvas.copy(), None, None
        for _ in range(8):
            box = self.arrange(size, tight)
            got = np.array([box.width, box.height])
            gap = room - got
            if (gap >= -0.004).all():
                score = np.abs(gap).sum()
                if best is None or score < best[0] - 1e-6:
                    best = (score, size.copy(), box)
            if (np.abs(gap) < 0.01).all():
                break
            step = gap.copy()
            if previous is not None:
                asked, before = previous
                # 等比例坐标区（如 imshow）加大画布也不会变大，此时不再继续加
                stuck = (asked > 0.01) & (got - before < 0.3 * asked)
                step[stuck & (gap > 0)] = 0
            if (np.abs(step) < 0.005).all():
                break
            previous = (step.copy(), got)
            size = np.clip(size + step, 0.25 * canvas, 3 * canvas)
        if best is None:
            return None
        _, size, box = best
        self.arrange(size, tight)
        center = np.array([box.x0 + box.x1, box.y0 + box.y1]) / 2
        origin = center - canvas / 2 + (margins[2:] - margins[:2]) / 2
        positions = [(ax, ax.get_position(True).frozen(), ax.get_position().frozen()) for ax in self.fig.axes]
        return {"scale": scale, "size": tuple(size), "window": (*origin, *canvas), "positions": positions}

    def panels_touch(self):
        boxes = [active for _, _, active in self.positions]
        for i, a in enumerate(boxes):
            for b in boxes[i + 1:]:
                gx = max(a.x0, b.x0) - min(a.x1, b.x1)
                gy = max(a.y0, b.y0) - min(a.y1, b.y1)
                if max(gx, gy) < 0.015:
                    return True
        return False

    def choose(self):
        fig, start = self.fig, time.time()
        fig.dpi = 200
        self.arrange(self.original, False)
        freeze_ticks(fig)
        space_labels(fig)
        box = self.arrange(self.original, False)
        reference = describe_layout(fig)
        # 图里原本就有画到画布外的内容时，以完整外框为准来比较坐标区面积
        reference["axes_area"] *= self.original.prod() / max(self.original.prod(), box.width * box.height)

        natural = min(1.0, self.target[0] / self.original[0])
        fits = min(natural, *(self.target / (np.array([box.width, box.height]) + 2 * PAD_MM / MM)))
        goal = min(1.0, max(natural, GOAL_PT / reference["min_pt"]))
        scales = [goal * 0.94 ** i for i in range(60)]
        scales = [s for s in scales if s > natural * 1.02] + [natural] + \
                 [s for s in scales if fits * 1.02 < s < natural * 0.98] + [fits]
        can_tighten = (self.engine is None and not self.panels_touch()
                       and all(ax.get_subplotspec() is not None for ax in fig.axes))
        fallback = None
        for scale in scales:
            if time.time() - start > SEARCH_SECONDS and scale != fits:
                continue                         # 机器太慢: 直接试最后一档，它与原图等比，不会有新的重叠
            for tight in ([False, True] if can_tighten else [False]):
                plan = self.solve(scale, tight)
                if plan is None:
                    continue
                plan["tight"] = tight
                with viewport(fig, plan, 200):
                    now = describe_layout(fig)
                worse = (len(now["clashes"] - reference["clashes"]), now["hidden"] - reference["hidden"])
                if (worse[0] <= 0 and worse[1] <= 0.004
                        and now["strings"] == reference["strings"]
                        and now["axes_area"] >= 0.75 * reference["axes_area"]):
                    return self.secure(plan)
                if scale <= natural:
                    key = (max(0, worse[0]), max(0, worse[1]))
                    if fallback is None or key < fallback[0]:
                        fallback = (key, plan)
        plan = fallback[1] if fallback else None
        while plan is None:                      # 极端情况: 继续缩小直到放得下
            fits *= 0.9
            if fits < 0.02:
                raise RuntimeError("内容无法放进要求的图幅")
            plan = self.solve(fits)
        plan.setdefault("tight", False)
        return self.secure(plan)

    def secure(self, plan):
        """真画一遍，确认画布外没有墨迹；有就加大那一侧的白边。"""
        self.reset(plan["positions"])            # 坐标区可能还停在后来试过的方案上
        extra, scale = np.zeros(4), plan["scale"]
        for attempt in range(6):
            over = self.ink_overflow(plan)
            if (over <= 0).all():
                return plan
            extra += over
            new = None
            while new is None:
                new = self.solve(scale, plan["tight"], extra)
                if new is None:
                    scale *= 0.95
            new["tight"] = plan["tight"]
            plan = new
        return plan

    def ink_overflow(self, plan):
        x0, y0, w, h = plan["window"]
        margin, dpi = 0.15 * max(w, h), 100
        big = dict(plan, window=(x0 - margin, y0 - margin, w + 2 * margin, h + 2 * margin))
        with viewport(self.fig, big, dpi):
            renderer = backend_agg.RendererAgg(*[math.ceil(v) for v in self.fig.bbox.size], dpi)
            self.fig.draw(renderer)
        self.fig.dpi = 200
        image = np.asarray(renderer.buffer_rgba())[..., :3].astype(int)
        ink = np.abs(image - image[5, 5]).max(-1) > 12
        ink[[0, 1, -2, -1]] = ink[:, [0, 1, -2, -1]] = False      # 画布取整留下的边
        rows, cols = np.flatnonzero(ink.any(1)), np.flatnonzero(ink.any(0))
        if not len(rows):
            raise InputError("图里没有任何可见内容")
        keep = PAD_MM / MM / plan["scale"] * 0.4         # 至少留四成白边
        box = np.array([cols[0], image.shape[0] - 1 - rows[-1], image.shape[1] - 1 - cols[-1], rows[0]]) / dpi
        over = margin + keep - box
        return np.where(over > 0, over + 0.01, 0)


# ---------------------------------------------------------------- 绘制矢量图
#
# 在 matplotlib 自带的 PDF/EPS 渲染器外面加一层: 每个图元落笔之前先统一缩放、加粗细线、
# 去掉半透明。作图脚本用什么方式画图都会经过这里，所以不用逐类处理图元对象。

def blend(color, alpha, under):
    return tuple(alpha * c + (1 - alpha) * u for c, u in zip(color[:3], under))


WHITE = (1.0, 1.0, 1.0)


class Shape:
    """已经画到页面上的一个图元（颜色都是不透明的），供后来的半透明对象叠加时参考。"""

    def __init__(self, path, transform, face, gc, stroked, clips=()):
        self.path, self.transform, self.face = path, transform, face
        self.gc, self.stroked, self.clips = gc, stroked, tuple(clips)
        points = transform.transform(path.vertices) if len(path.vertices) else np.empty((0, 2))
        points = points[np.isfinite(points).all(1)]
        half = gc.get_linewidth() / 2 if stroked else 0
        if len(points):
            self.lo, self.hi = points.min(0) - half, points.max(0) + half
        else:
            self.lo, self.hi = np.array([np.inf] * 2), np.array([-np.inf] * 2)
        rect = gc.get_clip_rectangle()
        if rect is not None:
            self.lo, self.hi = np.maximum(self.lo, rect.p0), np.minimum(self.hi, rect.p1)
        # 横平竖直的不透明矩形会完全盖住下面的东西
        self.solid = (face is not None and not self.clips and gc.get_clip_path()[0] is None
                      and len(points) in (4, 5) and path.codes is not None
                      and Path.CURVE4 not in path.codes and Path.CURVE3 not in path.codes
                      and all(np.isclose(p, self.lo + half).any() and
                              np.logical_or(np.isclose(p, points.min(0)), np.isclose(p, points.max(0))).all()
                              or np.logical_or(np.isclose(p, points.min(0)), np.isclose(p, points.max(0))).all()
                              for p in points))

    def expand(self):
        return [self]


class Group:
    """一批图元（散点、刻度、文字），用到时才展开。"""

    def __init__(self, lo, hi, expand):
        self.lo, self.hi, self.solid, self._expand, self._items = lo, hi, False, expand, None

    def expand(self):
        if self._items is None:
            self._items = self._expand()
        return self._items


class Picture:
    def __init__(self, x, y, pixels, gc, size, clips=()):
        self.x, self.y, self.pixels, self.gc, self.clips = x, y, pixels, gc, tuple(clips)
        self.lo, self.hi, self.solid = np.array([x, y]), np.array([x, y]) + size, False
        rect = gc.get_clip_rectangle()
        if rect is not None:
            self.lo, self.hi = np.maximum(self.lo, rect.p0), np.minimum(self.hi, rect.p1)

    def expand(self):
        return [self]


def touches(a, b):
    return bool((np.minimum(a.hi, b.hi) - np.maximum(a.lo, b.lo) > 0.05).all())


class ArtworkRenderer:
    """混入 matplotlib 的 RendererPdf / RendererPS。job 由 vector_backend() 设置。"""
    job = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.scale = self.job["scale"]
        self.min_line = self.job["min_line"] * LINE_MARGIN
        self.flatten = self.job["flatten"]
        self.outline = self.job["outline"]
        self.history = []
        self.repaints, self.started, self.warned = 0, time.time(), False
        self.budget = self.job["budget"]
        self.smooth_mesh = False
        self.native = False          # True 时直接走 matplotlib 原来的实现
        self.job["start"]()

    @contextlib.contextmanager
    def _native(self):
        before, self.native = self.native, True
        try:
            yield
        finally:
            self.native = before

    # ---- 尺寸换算

    def points_to_pixels(self, points):
        return points * self.scale

    def _scaled(self, prop):
        prop = prop.copy()
        prop.set_size(prop.get_size_in_points() * self.scale)
        return prop

    def get_text_width_height_descent(self, s, prop, ismath):
        return super().get_text_width_height_descent(s, self._scaled(prop), ismath)

    def option_scale_image(self):
        return False                 # 位图一律先按要求的 dpi 重采样

    def _line(self, width):
        """成图上的线宽。0 表示不描边，保持 0。"""
        return max(width * self.scale, self.min_line) if width > 0 else 0.0

    # ---- 颜色与线宽

    def _normalize(self, gc, face):
        """返回 (新 gc, 填充色, 填充透明度, 描边透明度)；颜色未与背景混合。"""
        new = self.new_gc()
        new.copy_properties(gc)
        rgb = gc.get_rgb() or (0, 0, 0, 0)
        forced = gc.get_alpha() if gc.get_forced_alpha() else None
        edge_alpha = forced if forced is not None else (rgb[3] if len(rgb) > 3 else 1.0)
        if face is None:
            face_alpha = 0.0
        else:
            face_alpha = forced if forced is not None else (face[3] if len(face) > 3 else 1.0)
        width = gc.get_linewidth()
        if edge_alpha <= 0 or width <= 0:
            new.set_linewidth(0.0)
            edge_alpha = 0.0
        else:
            out = self._line(width)
            new.set_linewidth(out)
            offset, dashes = gc.get_dashes()
            if dashes is not None and len(dashes):
                k = out / width
                new.set_dashes((offset or 0) * k, [d * k for d in dashes])
        if gc.get_hatch():
            # 填充花纹的疏密在后端里是固定尺寸，缩图时用重复字符补密
            new.set_hatch(gc.get_hatch() * max(1, round(1 / self.scale)))
            if hasattr(gc, "set_hatch_linewidth"):
                new.set_hatch_linewidth(self._line(gc.get_hatch_linewidth()))
        return new, face, face_alpha, edge_alpha

    @staticmethod
    def _opaque(gc, color):
        gc.set_alpha(None)
        gc.set_foreground((*color[:3], 1.0), isRGBA=True)

    def _recolor(self, shape, change, clips):
        """复制一个图元，换颜色并加上额外的裁剪。"""
        gc = self.new_gc()
        gc.copy_properties(shape.gc)
        self._opaque(gc, change(gc.get_rgb()[:3]))
        if gc.get_hatch():
            gc.set_hatch_color((*change(gc.get_hatch_color()[:3]), 1.0))
        face = None if shape.face is None else change(shape.face)
        return Shape(shape.path, shape.transform, face, gc, shape.stroked, shape.clips + clips)

    def _emit(self, shape, applied=()):
        """画一个图元。applied 是外层已经生效的裁剪，不必重复写。"""
        if shape.face is None and not shape.stroked and not shape.gc.get_hatch():
            return
        if (shape.hi <= shape.lo).any() and not shape.stroked:
            return
        with self._native(), self._clipped(shape.clips[:len(shape.clips) - len(applied)]):
            super().draw_path(shape.gc, shape.path, shape.transform, shape.face)
        self.history.append(shape)

    # ---- 半透明拼合

    def _below(self, probe):
        """probe 下面、从最近一个完全盖住它的矩形算起的全部图元。"""
        found = []
        for item in reversed(self.history):
            if not touches(item, probe):
                continue
            found.append(item)
            if item.solid and (item.lo <= probe.lo + 0.01).all() and (item.hi >= probe.hi - 0.01).all():
                break
        found.reverse()
        while found and isinstance(found[0], Shape) and found[0].face == WHITE and not found[0].stroked \
                and not found[0].gc.get_hatch():
            found.pop(0)             # 白底等同于页面本身
        out = []
        for item in found:
            out += [s for s in item.expand() if touches(s, probe)]
        return out

    def _afford(self, items, extra=0):
        def size(item):
            points = len(item.path.vertices) if isinstance(item, Shape) else 0
            return 30 + 3 * (points + extra + sum(len(c[3].vertices) for c in item.clips))
        count = sum(map(size, items))
        if self.repaints + count > self.budget or time.time() - self.started > REPAINT_SECONDS:
            if not self.warned:
                warn("半透明重叠区工作量或体积过大，部分区域只按白底换算颜色，不计算叠加色")
                self.warned = True
            return False
        self.repaints += count
        return True

    @staticmethod
    def _region(shape):
        """shape 填充区域对应的裁剪: (矩形, 裁剪路径, 自身路径)。"""
        path, transform = shape.gc.get_clip_path()
        return (shape.gc.get_clip_rectangle(), path, transform, shape.path, shape.transform)

    def _paint(self, path, transform, gc, face, face_alpha, edge_alpha):
        """画一个可能半透明的图元，结果只含不透明颜色。"""
        path, transform = path, transform.frozen()
        edge = gc.get_rgb()[:3] if gc.get_rgb() else (0, 0, 0)
        stroked = edge_alpha > 0
        hatch = gc.get_hatch()
        flat_face = None if face is None or face_alpha <= 0 else blend(face, face_alpha, WHITE)
        flat_edge = blend(edge, edge_alpha, WHITE) if stroked else edge
        self._opaque(gc, flat_edge)
        if hatch:
            color = gc.get_hatch_color()
            alpha = face_alpha if gc.get_forced_alpha() else (color[3] if len(color) > 3 else 1.0)
            gc.set_hatch_color((*blend(color, alpha, flat_face or WHITE), 1.0))
        whole = Shape(path, transform, flat_face, gc, stroked)
        see_through_face = flat_face is not None and face_alpha < 1
        if see_through_face and face_alpha >= 0.5 and min(flat_face) >= 0.996:
            see_through_face = False     # 图例框、文字底框这类白色衬底按公式就是纯白，不再重画下面的淡影
        see_through_edge = stroked and edge_alpha < 1
        below = self._below(whole) if (see_through_face or see_through_edge) else []
        colored = [i for i in below if isinstance(i, Shape) and i.face is not None]
        see_through_face = see_through_face and below and self._afford(below)
        see_through_edge = see_through_edge and colored and self._afford(colored, len(path.vertices))
        if not see_through_face and not see_through_edge:
            self._emit(whole)
            return

        clip = (self._region(whole),)
        if flat_face is not None or hatch:
            bare = self.new_gc()
            bare.copy_properties(gc)
            bare.set_linewidth(0.0)
            plain = self._without_hatch(bare)
            self._emit(Shape(path, transform, flat_face, plain if see_through_face else bare, False))
            if see_through_face:
                with self._clipped(clip):   # 把被盖住的东西按叠加后的颜色在重叠区重画
                    for item in below:
                        self._repaint(item, lambda c: blend(face, face_alpha, c), clip, whole)
                if hatch:                   # 花纹在最上面
                    self._emit(Shape(path, transform, None, bare, False))
        if stroked:
            line = Shape(path, transform, None, self._without_hatch(gc), True)
            self._emit(line)
            if see_through_edge:
                for item in colored:  # 描边不能用作裁剪区，反过来在每块底色范围内重画描边
                    self._emit(self._recolor(line, lambda c, u=item.face: blend(edge, edge_alpha, u),
                                             item.clips + (self._region(item),)))

    def _without_hatch(self, gc):
        new = self.new_gc()
        new.copy_properties(gc)
        new.set_hatch(None)
        return new

    def _repaint(self, item, change, clip, probe):
        if isinstance(item, Shape):
            self._emit(self._recolor(self._trim(item, probe), change, clip), clip)
            return
        under = item.pixels[..., :3].astype(float) / 255
        mixed = np.stack([np.asarray(c) for c in change(np.moveaxis(under, -1, 0))], -1)
        pixels = np.dstack([np.round(mixed * 255).astype(np.uint8), item.pixels[..., 3]])
        self._emit_picture(Picture(item.x, item.y, pixels, item.gc,
                                   np.array(pixels.shape[1::-1]) * 72 / self._image_dpi(), item.clips + clip), clip)

    def _trim(self, shape, probe):
        """长折线只保留经过 probe 附近的线段。虚线不裁，以免线段相位变化。"""
        path = shape.path
        dashes = shape.gc.get_dashes()[1]
        if (shape.face is not None or shape.gc.get_hatch() or len(path.vertices) < 50
                or (dashes is not None and len(dashes)) or path.codes is not None):
            return shape
        p = shape.transform.transform(path.vertices)
        reach = shape.gc.get_linewidth() * 2 + 1
        lo, hi = np.fmin(p[:-1], p[1:]), np.fmax(p[:-1], p[1:])
        near = ((lo <= probe.hi + reach) & (hi >= probe.lo - reach)).all(1)
        keep = np.r_[near, False] | np.r_[False, near]
        p = np.where(keep[:, None], p, np.nan)
        used = np.flatnonzero(keep)
        if not len(used):
            return shape
        return Shape(Path(p[used[0]:used[-1] + 1]), IdentityTransform(), None, shape.gc, True, shape.clips)

    # ---- 各类图元入口

    def draw_path(self, gc, path, transform, rgbFace=None):
        if self.native:
            return super().draw_path(gc, path, transform, rgbFace)
        gc, face, face_alpha, edge_alpha = self._normalize(gc, rgbFace)
        if self.flatten:
            self._paint(path, transform, gc, face, face_alpha, edge_alpha)
        elif face_alpha > 0 or edge_alpha > 0 or gc.get_hatch():
            with self._native():
                super().draw_path(gc, path, transform, rgbFace)

    def _worth_exact(self, items):
        """半透明小图元彼此叠了多少层；层数太多时叠加色的计算量会爆炸。"""
        if len(items) > 3000:
            return False
        lo, hi = np.array([s.lo for s in items]), np.array([s.hi for s in items])
        cost, unit = 0.0, 30 + 3 * len(items[0].path.vertices) if items else 0
        for i in range(1, len(items)):
            depth = int(((np.minimum(hi[:i], hi[i]) - np.maximum(lo[:i], lo[i])) > 0.05).all(1).sum())
            cost += (2.0 ** min(depth, 40) - 1) * unit
            if cost > self.budget / 2:
                return False
        return True

    def _paint_many(self, items, native_draw):
        """items: [(path, transform, gc, face, face_alpha, edge_alpha)]，gc 未换算。"""
        def shapes(solid):
            out = []
            for path, transform, gc, face in items():
                g, f, fa, ea = self._normalize(gc, face)
                if solid:
                    self._opaque(g, blend(g.get_rgb(), ea, WHITE) if ea > 0 else g.get_rgb())
                    f = None if f is None or fa <= 0 else blend(f, fa, WHITE)
                    out.append(Shape(path, transform.frozen(), f, g, ea > 0))
                else:
                    out.append((path, transform, g, f, fa, ea))
            return out
        raw = shapes(False) if native_draw is None else None
        if raw is not None:
            if self._worth_exact(shapes(True)):
                for args in raw:
                    self._paint(*args)
                return True
            warn("半透明小图元数量多且层层重叠，只按白底换算颜色，不计算彼此的叠加色")
            return False
        native_draw()
        box = shapes
        self.history.append(Group(np.array([-np.inf] * 2), np.array([np.inf] * 2), lambda: box(True)))
        return True

    def draw_markers(self, gc, marker_path, marker_trans, path, trans, rgbFace=None):
        if self.native:
            return super().draw_markers(gc, marker_path, marker_trans, path, trans, rgbFace)
        new, face, face_alpha, edge_alpha = self._normalize(gc, rgbFace)
        if face_alpha <= 0 and edge_alpha <= 0:
            return
        marker_trans = marker_trans.frozen()

        def items():
            for vertices, _ in path.iter_segments(trans, simplify=False):
                if len(vertices) and np.isfinite(vertices[-2:]).all():
                    yield marker_path, marker_trans + Affine2D().translate(*vertices[-2:]), gc, rgbFace

        see_through = (0 < face_alpha < 1) or (0 < edge_alpha < 1)
        if self.flatten and see_through and self._paint_many(items, None):
            return
        if self.flatten:
            self._opaque(new, blend(new.get_rgb(), edge_alpha, WHITE) if edge_alpha else (0, 0, 0))
            rgbFace = None if face_alpha <= 0 else blend(face, face_alpha, WHITE)
        new.set_linewidth(self._marker_line(new.get_linewidth()))

        def draw():
            with self._native():
                super(ArtworkRenderer, self).draw_markers(new, marker_path, marker_trans, path, trans, rgbFace)
        self._paint_many(items, draw)

    def _marker_line(self, width):
        return width

    def draw_path_collection(self, gc, master_transform, paths, all_transforms, offsets, offset_trans,
                             facecolors, edgecolors, linewidths, linestyles, antialiaseds, urls,
                             offset_position, **kwargs):
        if self.native:
            return super().draw_path_collection(
                gc, master_transform, paths, all_transforms, offsets, offset_trans, facecolors, edgecolors,
                linewidths, linestyles, antialiaseds, urls, offset_position, **kwargs)
        if not len(paths):
            return
        faces, edges = np.asarray(facecolors, float), np.asarray(edgecolors, float)
        faces, edges = faces.reshape(-1, 4), edges.reshape(-1, 4)
        widths = np.atleast_1d(np.asarray(linewidths, float))
        n = max(len(paths), len(offsets))
        master = master_transform.frozen()

        def items():
            shifts = offset_trans.transform(np.ma.filled(np.ma.asarray(offsets, float), np.nan)) if len(offsets) else None
            matrices = [Affine2D(m) + master for m in all_transforms] or [master]
            for i in range(n):
                transform = matrices[i % len(matrices)]
                if shifts is not None:
                    shift = shifts[i % len(shifts)]
                    if not np.isfinite(shift).all():
                        continue
                    transform = transform + Affine2D().translate(*shift)
                g = self.new_gc()
                g.copy_properties(gc)
                g.set_alpha(None)
                edge = edges[i % len(edges)] if len(edges) else (0, 0, 0, 0)
                g.set_foreground(tuple(edge), isRGBA=True)
                g.set_linewidth(widths[i % len(widths)] if len(widths) and len(edges) else 0)
                if len(linestyles):
                    g.set_dashes(*linestyles[i % len(linestyles)])
                yield paths[i % len(paths)], transform, g, tuple(faces[i % len(faces)]) if len(faces) else None

        def see_through(colors):
            return bool(((colors[:, 3] > 0) & (colors[:, 3] < 1)).any())

        if self.flatten:
            if (see_through(faces) or (see_through(edges) and (widths > 0).any())) and self._paint_many(items, None):
                return

            def flat(colors):
                alpha = colors[:, 3:]
                return np.where(alpha > 0, np.hstack([colors[:, :3] * alpha + 1 - alpha, np.ones_like(alpha)]),
                                [0.0, 0.0, 0.0, 0.0])
            faces, edges = flat(faces), flat(edges)
            if kwargs.get("hatchcolors") is not None and len(kwargs["hatchcolors"]):
                kwargs["hatchcolors"] = flat(np.asarray(kwargs["hatchcolors"], float).reshape(-1, 4))
        new_gc = self._normalize(gc, None)[0]
        out = np.array([self._line(w) for w in widths])
        if any(d is not None and len(d) for _, d in linestyles):
            widths_n = widths[np.arange(n) % len(widths)] if len(widths) else np.zeros(n)
            out = np.array([self._line(w) for w in widths_n])
            scaled = []
            for i in range(n):
                offset, dashes = linestyles[i % len(linestyles)]
                k = out[i] / widths_n[i] if widths_n[i] > 0 else 1
                scaled.append((offset, dashes) if dashes is None else ((offset or 0) * k, [d * k for d in dashes]))
            linestyles = scaled

        def draw():
            with self._native():
                super(ArtworkRenderer, self).draw_path_collection(
                    new_gc, master_transform, paths, all_transforms, offsets, offset_trans, faces, edges,
                    out, linestyles, antialiaseds, urls, offset_position, **kwargs)
        self._paint_many(items, draw)

    def open_group(self, s, gid=None):
        self.smooth_mesh = gid == SMOOTH_MESH
        super().open_group(s, gid)

    def draw_quad_mesh(self, gc, master_transform, mesh_width, mesh_height, coordinates, offsets, offset_trans,
                       facecolors, antialiased, edgecolors):
        """色块网格相邻处在阅读器里会露出白缝。matplotlib 自己存成位图的（主要是颜色条）照样用位图；
        其余保持矢量，让每格向后画的邻居底下多伸一点，把缝盖住。"""
        faces = np.asarray(facecolors, float).reshape(-1, 4)
        edged = edgecolors is not None and len(edgecolors) and (np.asarray(edgecolors, float).reshape(-1, 4)[:, 3] > 0).any()
        moved = len(offsets) and np.abs(offset_trans.transform(np.asarray(offsets, float))).max() > 1e-6
        points = master_transform.transform(np.ma.filled(np.ma.asarray(coordinates, float), np.nan).reshape(-1, 2))
        points = points.reshape(np.shape(coordinates))
        if not edged and not moved and np.isfinite(points).all() and len(faces):
            if self.smooth_mesh and self._mesh_as_image(gc, points, facecolors):
                return
            if (faces[:, 3] == 1).all():
                paths = self._joined_cells(points)
                return self.draw_path_collection(gc, IdentityTransform(), paths, [], np.zeros((1, 2)), IdentityTransform(),
                                                 faces, np.empty((0, 4)), np.zeros(1), [], [False], [None], "screen")
        super().draw_quad_mesh(gc, master_transform, mesh_width, mesh_height, coordinates, offsets, offset_trans,
                               facecolors, antialiased, edgecolors)

    @staticmethod
    def _joined_cells(points, reach=0.3):
        """每个格子的四边形；朝右、朝上的边各多伸 0.3 pt（不超过半格），最后一行一列不伸。"""
        a, b, c, d = points[:-1, :-1], points[:-1, 1:], points[1:, 1:], points[1:, :-1]

        def step(start, end):
            v = end - start
            length = np.maximum(np.hypot(v[..., 0], v[..., 1]), 1e-9)[..., None]
            return v * np.minimum(0.5, reach / length)
        right, up = step(a, b), step(a, d)
        right[:, -1] = up[-1] = 0
        cells = np.stack([a, b + right, c + right + up, d + up, a], axis=2).reshape(-1, 5, 2)
        return [Path(cell) for cell in cells]

    def _mesh_as_image(self, gc, points, facecolors):
        lo, hi = points.min((0, 1)), points.max((0, 1))
        rect = gc.get_clip_rectangle()
        if rect is not None:
            lo, hi = np.maximum(lo, rect.min), np.minimum(hi, rect.max)
        k = self._image_dpi() / 72
        size = hi - lo
        if (size <= 0).any():
            return False
        w, h = np.maximum(np.round(size * k), 1).astype(int)
        agg = backend_agg.RendererAgg(int(w), int(h), self._image_dpi())
        fit = Affine2D().translate(*-lo).scale(w / size[0], h / size[1])
        agg.draw_quad_mesh(agg.new_gc(), fit, points.shape[1] - 1, points.shape[0] - 1, points, np.zeros((1, 2)),
                           IdentityTransform(), facecolors, False, np.empty((0, 4)))
        self.draw_image(gc, *lo, np.asarray(agg.buffer_rgba())[::-1].copy())
        return True

    def draw_gouraud_triangles(self, gc, points, colors, transform):
        if self.flatten:
            colors = np.asarray(colors, float).copy()
            colors[..., :3] = colors[..., :3] * colors[..., 3:] + 1 - colors[..., 3:]
            colors[..., 3] = 1
        gc = self._normalize(gc, None)[0]
        if self.flatten:
            self._opaque(gc, (0, 0, 0))
        with self._native():
            super().draw_gouraud_triangles(gc, points, colors, transform)

    def draw_text(self, gc, x, y, s, prop, angle, ismath=False, mtext=None):
        rgb = gc.get_rgb()
        alpha = gc.get_alpha() if gc.get_forced_alpha() else rgb[3]
        if alpha <= 0:
            return
        new = self.new_gc()
        new.copy_properties(gc)
        if self.flatten:
            self._opaque(new, blend(rgb, alpha, self._color_at(x, y) if alpha < 1 else WHITE))
        if self.outline:
            RendererBase.draw_text(self, new, x, y, s, prop, angle, ismath, mtext)
            return
        with self._native():
            super().draw_text(new, x, y, s, self._scaled(prop), angle, ismath, mtext)
        if self.flatten:
            w, h, d = self.get_text_width_height_descent(s, prop, ismath)
            box = Affine2D().rotate_deg(angle).translate(x, y).transform([(0, -d), (w, -d), (w, h - d), (0, h - d)])

            def expand(saved=len(self.history)):
                keep, self.history = self.history, _TextCatcher()
                emit, self._emit = self._emit, lambda shape, applied=(): self.history.append(shape)
                try:
                    copy = self.new_gc()
                    copy.copy_properties(new)
                    RendererBase.draw_text(self, copy, x, y, s, prop, angle, ismath, mtext)
                    return list(self.history)
                finally:
                    self.history, self._emit = keep, emit
            self.history.append(Group(box.min(0), box.max(0), expand))

    def _color_at(self, x, y):
        """某点下面最上层的填充色，用来换算半透明文字的颜色。"""
        for item in reversed(self.history):
            if not isinstance(item, Shape) or item.face is None or item.clips:
                continue
            if (item.lo <= (x, y)).all() and (item.hi >= (x, y)).all() \
                    and item.path.contains_point((x, y), item.transform):
                return item.face
        return WHITE

    # ---- 位图

    def draw_image(self, gc, x, y, im, transform=None):
        if self.native or not self.flatten or transform is not None:
            return super().draw_image(gc, x, y, im, transform)
        h, w = im.shape[:2]
        if not w or not h:
            return
        new = self.new_gc()
        new.copy_properties(gc)
        self._opaque(new, (0, 0, 0))
        picture = Picture(x, y, np.asarray(im), new, np.array([w, h]) * 72 / self._image_dpi())
        if picture.pixels.shape[2] == 4 and (picture.pixels[..., 3] < 255).any():
            under = self._raster_below(picture)
            alpha = picture.pixels[..., 3:].astype(np.float32) / 255
            mixed = picture.pixels[..., :3] * alpha + under * (1 - alpha)
            picture.pixels = np.dstack([np.round(mixed).astype(np.uint8), np.full((h, w), 255, np.uint8)])
        self._emit_picture(picture)

    def _emit_picture(self, picture, applied=()):
        with self._native(), self._clipped(picture.clips[:len(picture.clips) - len(applied)]):
            super().draw_image(picture.gc, picture.x, picture.y, picture.pixels)
        self.history.append(picture)

    def _raster_below(self, picture):
        """半透明位图下面的内容，按同一像素网格渲染出来（行序与 matplotlib 一致: 第 0 行在下）。"""
        h, w = picture.pixels.shape[:2]
        items = self._below(picture)
        if not items:
            return np.full((h, w, 3), 255, np.float32)
        k = self._image_dpi() / 72
        move = Affine2D().translate(-picture.x, -picture.y).scale(k)
        agg = backend_agg.RendererAgg(w, h, self._image_dpi())
        agg.clear()
        np.asarray(agg.buffer_rgba())[...] = 255
        for item in items:
            gc = agg.new_gc()
            rect = item.gc.get_clip_rectangle()
            if rect is not None:
                gc.set_clip_rectangle(Bbox(move.transform(rect.get_points())))
            if item.clips:
                continue             # 已是叠加色的小块，忽略对位图底色影响很小
            if isinstance(item, Picture):
                px, py = move.transform((item.x, item.y))
                agg.draw_image(gc, round(px), round(py), np.ascontiguousarray(item.pixels))
                continue
            gc.set_foreground((*item.gc.get_rgb()[:3], 1), isRGBA=True)
            gc.set_linewidth(item.gc.get_linewidth() if item.stroked else 0)
            gc.set_dashes(*item.gc.get_dashes())
            agg.draw_path(gc, item.path, item.transform + move,
                          None if item.face is None else (*item.face, 1))
        return np.asarray(agg.buffer_rgba())[::-1, :, :3].astype(np.float32)


class _TextCatcher(list):
    pass


class PdfArtwork(ArtworkRenderer, backend_pdf.RendererPdf):
    def _image_dpi(self):
        return self.image_dpi

    @contextlib.contextmanager
    def _clipped(self, clips):
        if not clips:
            yield
            return
        out, Op = self.file.output, backend_pdf.Op
        out(*self.gc.finalize())                       # 回到最外层图形状态
        outer, inner = self.gc, self.new_gc()
        inner.copy_properties(outer)
        out(Op.gsave)
        for rect, path, path_transform, shape, shape_transform in clips:
            if rect is not None:
                out(rect, Op.rectangle, Op.clip, Op.endpath)
            for p, t in ((path, path_transform), (shape, shape_transform)):
                if p is not None:
                    out(*self.file.pathOperations(p, t, simplify=False), Op.clip, Op.endpath)
        self.gc = inner
        try:
            yield
        finally:
            out(*self.gc.finalize())
            out(Op.grestore)
            self.gc = outer


class PsArtwork(ArtworkRenderer, backend_ps.RendererPS):
    STATE = ("color", "linewidth", "linejoin", "linecap", "linedash", "fontname", "fontsize")

    def _image_dpi(self):
        return self.imagedpi

    def _marker_line(self, width):
        # 部分 matplotlib 版本把标记的线宽写成一位小数，向上取整以免低于下限
        return math.ceil(width * 10 - 1e-9) / 10 if 0 < width and round(width, 1) < self.min_line else width

    @contextlib.contextmanager
    def _clipped(self, clips):
        if not clips:
            yield
            return
        write = self._pswriter.write
        saved = {k: getattr(self, k) for k in self.STATE if hasattr(self, k)}
        write("gsave\n")
        for rect, path, path_transform, shape, shape_transform in clips:
            if rect is not None:
                write("%.6g %.6g %.6g %.6g rectclip\n" % (*rect.p0, *rect.size))
            for p, t in ((path, path_transform), (shape, shape_transform)):
                if p is not None:
                    write(self._convert_path(p, t, simplify=False) + "\nclip\nnewpath\n")
        try:
            yield
        finally:
            write("grestore\n")
            for k, v in saved.items():
                setattr(self, k, v)


class CleanFile(backend_pdf.PdfFile):
    """去掉 matplotlib 默认会写、但与实际内容不符的空标记，有的预检系统见到就报。"""
    job = None

    def writeObject(self, object, contents):
        if isinstance(contents, dict):
            unwanted = set()
            if self.job["flatten"] and "MediaBox" in contents:
                unwanted.add("Group")                       # 页面级 /Transparency 组
            if "ProcSet" in contents:                       # 页面资源表
                unwanted |= {"ExtGState"} if self.job["flatten"] else set()
                unwanted |= {"Font"} if self.job["outline"] else set()
            contents = {k: v for k, v in contents.items() if k not in unwanted}
        super().writeObject(object, contents)


@contextlib.contextmanager
def replaced(owner, **values):
    saved = {k: getattr(owner, k) for k in values}
    for k, v in values.items():
        setattr(owner, k, v)
    try:
        yield
    finally:
        for k, v in saved.items():
            setattr(owner, k, v)


def draw_vector(fig, plan, req, target, exact=True):
    """返回 PDF 或 EPS 的字节内容。"""
    eps = req["format"] == "EPS"
    view = viewport(fig, plan, 72 * plan["scale"])
    min_line = req["min_line_width_pt"]
    job = {"scale": plan["scale"], "min_line": min_line, "outline": req["fonts"] == "outline",
           "flatten": eps or not req["transparency_allowed"], "start": view.__enter__,
           "budget": MAX_REPAINT if exact else 0}
    # 花纹线宽在旧版 matplotlib 里只能从 rcParams 取
    mpl.rcParams["hatch.linewidth"] = max(mpl.rcParams["hatch.linewidth"] * plan["scale"], min_line * LINE_MARGIN)
    size = target - (1e-6 if eps else 0)      # 避免 BoundingBox 向上多取 1 pt
    fig.set_size_inches(*size, forward=False)
    fig.dpi = req["dpi"] * IMAGE_MARGIN
    out = io.BytesIO()
    context = backend_pdf.GraphicsContextPdf

    def line_width(self, width):              # 不描边的图元写 1，否则按文本扫描会误以为有更细的线
        return [max(width or 1, min_line * LINE_MARGIN), backend_pdf.Op.setlinewidth]

    def no_alpha(self, *states):              # 已经拼合，连“透明度 = 1”的状态也不写
        return []
    commands = tuple((names, line_width if names == ("_linewidth",) else
                      no_alpha if job["flatten"] and "_alpha" in names else cmd) for names, cmd in context.commands)
    try:
        if eps:
            with replaced(backend_ps, RendererPS=type("Ps", (PsArtwork,), {"job": job})):
                backend_ps.FigureCanvasPS(fig).print_eps(out)
        else:
            page = type("File", (CleanFile,), {"job": job})
            with replaced(backend_pdf, RendererPdf=type("Pdf", (PdfArtwork,), {"job": job}), PdfFile=page), \
                    replaced(context, commands=commands):
                backend_pdf.FigureCanvasPdf(fig).print_pdf(out)
    finally:
        view.__exit__(None, None, None)
    return tidy_eps(out.getvalue()) if eps else out.getvalue()


def tidy_eps(data):
    """旧版 matplotlib 的两处收尾: Type 42 字体里附带的 Type 3 备用代码，和按信纸居中留下的偏移。"""
    data = re.sub(rb"systemdict/resourcestatus known\n.*?\}if\n(?=\s*FontName currentdict end definefont)", b"",
                  data, flags=re.S)
    shift = re.search(rb"%%EndProlog\nmpldict begin\n([-\d.]+) ([-\d.]+) translate\n", data)
    box = re.search(rb"%%HiResBoundingBox: ([-\d.]+) ([-\d.]+) ([-\d.]+) ([-\d.]+)", data[:4096])
    if shift and box and (float(shift[1]) or float(shift[2])):
        x0, y0, x1, y1 = map(float, box.groups())
        data = data.replace(shift[0], b"%%EndProlog\nmpldict begin\n0 0 translate\n", 1)
        data = re.sub(rb"%%BoundingBox: [^\n]*\n%%HiResBoundingBox: [^\n]*", b"%%%%BoundingBox: 0 0 %d %d\n"
                      b"%%%%HiResBoundingBox: 0 0 %.6f %.6f" % (math.ceil(x1 - x0), math.ceil(y1 - y0), x1 - x0, y1 - y0),
                      data, count=1)
    return data


# ---------------------------------------------------------------- 绘制 TIFF

def draw_tiff(fig, plan, req):
    """直接按目标像素渲染，返回 Pillow 图像。"""
    dpi = req["dpi"]
    width = round(req["width_mm"] / MM * dpi)
    height = min(round(plan["window"][3] * plan["scale"] * dpi), math.floor(req["max_height_mm"] / MM * dpi))
    virtual = dpi * plan["scale"]
    plan = dict(plan, window=(*plan["window"][:2], width / virtual, height / virtual))
    with viewport(fig, plan, virtual):
        renderer = backend_agg.RendererAgg(width, height, virtual)
        fig.draw(renderer)
    # 底色不透明，半透明已在渲染时叠在白底上，直接取前三个通道
    rgb = np.asarray(renderer.buffer_rgba())[..., :3].copy()
    del renderer
    if req["color_mode"] == "RGB":
        return Image.fromarray(rgb)
    if req["color_mode"] == "Grayscale":
        return Image.fromarray(rgb).convert("L")
    cmyk = np.empty((height, width, 4), np.uint8)
    for start in range(0, height, 512):       # 分块换算，控制大图的内存
        part = rgb[start:start + 512].astype(np.float32)
        top = part.max(-1)
        safe = np.where(top > 0, top, 1)
        cmyk[start:start + 512, :, :3] = np.round((top[..., None] - part) / safe[..., None] * 255)
        cmyk[start:start + 512, :, 3] = 255 - top
    return Image.frombuffer("CMYK", (width, height), cmyk, "raw", "CMYK", 0, 1)


def encode_tiff(image, req):
    """按要求压缩；超过大小上限时换用更省的无损方式。"""
    attempts = [{"compression": "tiff_lzw"}, {"compression": "tiff_lzw", "tiffinfo": {317: 2}}]
    if req["compression"] is None:
        attempts.insert(0, {})
    limit, best = req["max_file_size_mb"] * 1024 ** 2, None
    for options in attempts:
        out = io.BytesIO()
        image.save(out, "TIFF", dpi=(req["dpi"], req["dpi"]), **options)
        data = out.getvalue()
        if best is None or len(data) < len(best):
            best = data
        if len(best) <= limit:
            break
    return best


# ---------------------------------------------------------------- 压缩矢量文件里的位图

def jpeg(image, quality):
    out = io.BytesIO()
    image.save(out, "JPEG", quality=quality, subsampling=0, optimize=True)
    return out.getvalue()


def shrink_pdf(data, limit):
    """位图改用 JPEG，像素数不变。"""
    for quality in (95, 88, 78, 65):
        doc = pymupdf.open(stream=data, filetype="pdf")
        for info in doc.get_page_images(0, full=True):
            xref = info[0]
            if info[1]:                       # 带软蒙版的位图保持原样
                continue
            pix = pymupdf.Pixmap(doc, xref)
            if pix.n != 3:
                pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
            image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            encoded = jpeg(image, quality)
            if len(encoded) >= len(doc.xref_stream_raw(xref)):
                continue
            doc.update_stream(xref, encoded, compress=False)
            for key, value in {"Filter": "/DCTDecode", "DecodeParms": "null", "ColorSpace": "/DeviceRGB",
                               "BitsPerComponent": "8"}.items():
                doc.xref_set_key(xref, key, value)
        out = doc.tobytes(garbage=3)
        if len(out) <= limit:
            return out
    return min(data, out, key=len)


EPS_IMAGE = re.compile(
    rb"/DataString \d+ string def\n(\d+) (\d+) 8 \[[^\]]*\]\n\{\ncurrentfile DataString readhexstring pop\n"
    rb"\} bind false 3 colorimage\n([0-9a-fA-F\s]*)")


def shrink_eps(data, limit):
    """matplotlib 把 EPS 位图写成十六进制；超限时改为无损压缩，再不够才用 JPEG。"""
    out = data
    for quality in (None, 95, 88, 78, 65):
        def pack(match):
            w, h = int(match[1]), int(match[2])
            raw = bytes.fromhex(match[3].decode("ascii"))
            if quality is None:
                name, body = b"/FlateDecode", zlib.compress(raw, 9)
            else:
                name, body = b"/DCTDecode", jpeg(Image.frombytes("RGB", (w, h), raw), quality)
            text = b"\n".join(base64.a85encode(body[i:i + 96]) for i in range(0, len(body), 96)) + b"\n~>"
            text = text.replace(b"\n%", b"\n %")          # 行首的 % 会被当成注释
            return (b"/DeviceRGB setcolorspace\n/ImageData currentfile /ASCII85Decode filter def\n{\n"
                    b"<< /ImageType 1 /Width %d /Height %d /BitsPerComponent 8 /Decode [0 1 0 1 0 1]\n"
                    b"/ImageMatrix [%d 0 0 -%d 0 %d] /DataSource ImageData %s filter >> image\n"
                    b"ImageData flushfile\n} exec\n%s\n" % (w, h, w, h, h, name, text))
        out = EPS_IMAGE.sub(pack, data)
        if len(out) <= limit:
            return out
    return min(data, out, key=len)


# ---------------------------------------------------------------- 实测
#
# 以下函数只读导出的文件，不接触 Figure 和 matplotlib 的设置。

def down(value, digits):
    """向下取整，避免报告里的数比实际好看。"""
    return math.floor(value * 10 ** digits + 1e-6) / 10 ** digits


def measure_tiff(path):
    with Image.open(path) as im:
        im.load()
        unit = {2: 1.0, 3: 2.54}.get(im.tag_v2.get(296, 2))
        x, y = (float(im.tag_v2.get(tag, 0)) for tag in (282, 283))
        dpi = [v * unit if unit else 0.0 for v in (x, y)]
        extra = im.tag_v2.get(338)
        w, h = im.size
        ring = [np.asarray(im.crop(box).convert("RGB")).reshape(-1, 3) for box in
                [(0, 0, w, 1), (0, h - 1, w, h), (0, 0, 1, h), (w - 1, 0, w, h)]]
        return {
            "format": "TIFF" if im.format == "TIFF" and getattr(im, "n_frames", 1) == 1 else f"{im.format} 多页",
            "width_mm": im.width / dpi[0] * MM if dpi[0] else 0.0,
            "height_mm": im.height / dpi[1] * MM if dpi[1] else 0.0,
            "dpi": min(dpi), "dpi_equal": abs(dpi[0] - dpi[1]) < 0.01,
            "color_mode": {"L": "Grayscale", "I;16": "Grayscale"}.get(im.mode, im.mode),
            "compression": {1: "none", 5: "LZW"}.get(im.tag_v2.get(259, 1), str(im.tag_v2.get(259))),
            "transparency": "alpha channel" if extra or "A" in im.mode or "transparency" in im.info else "none",
            "edge_ink": edge_ink(np.concatenate(ring)),
        }


def edge_ink(ring):
    """最外一圈像素是否都与左上角同色；不同说明有内容碰到图幅边缘。"""
    ring = ring.astype(int)
    return bool((np.abs(ring - ring[0]).max(-1) > 12).any())


def measure_pdf(path):
    doc = pymupdf.open(path)
    page = doc[0]
    m = {"format": "PDF" if doc.is_pdf and len(doc) == 1 else f"PDF {len(doc)} 页",
         "width_mm": page.rect.width / 72 * MM, "height_mm": page.rect.height / 72 * MM}

    fonts = doc.get_page_fonts(0, full=True)
    names = sorted({f[3].split("+")[-1] for f in fonts})
    m["type3"] = any(f[2] == "Type3" for f in fonts)
    m["embedded"] = all(f[1] not in ("n/a", "") for f in fonts if f[2] != "Type3")
    m["font_kinds"] = sorted({"TrueType" if f[1] == "ttf" else f"{f[2]} {f[1]}" for f in fonts})
    m["font_names"] = names
    text = page.get_text()
    m["text"] = len(re.sub(r"\s", "", text))
    m["bad_text"] = text.count("\ufffd")

    widths = [d["width"] for d in page.get_cdrawings() if "s" in d["type"] and d.get("width") is not None]
    blending = []
    for xref in range(1, doc.xref_length()):
        try:
            obj = doc.xref_object(xref, compressed=True)
        except Exception:
            continue
        if "/PatternType 1" in obj or "/PatternType 1/" in obj:      # 花纹里的线
            widths += [float(w) for w in re.findall(rb"(?<![\w.])([\d.]+) w\b", doc.xref_stream(xref) or b"")]
        for key, value in re.findall(r"/(CA|ca)\s+([\d.]+)", obj):
            if float(value) < 1:
                blending.append(f"alpha {value}")
        if re.search(r"/SMask(?!\s*/None)", obj):
            blending.append("soft mask")
        if re.search(r"/BM\s*/(?!Normal|Compatible)", obj):
            blending.append("blend mode")
        if "/S/Transparency" in obj.replace(" ", ""):
            blending.append("transparency group")
    m["line"] = min(widths) if widths else None
    m["transparency"] = ", ".join(sorted(set(blending))) or "none"
    dpis = []
    placed = page.get_image_info(xrefs=True) if doc.get_page_images(0) else []
    for info in placed:
        if not info.get("xref"):             # 渐变填充也会被列出来，它不是位图
            continue
        a, b, c, d = info["transform"][:4]
        dpis += [info["width"] / math.hypot(a, b) * 72, info["height"] / math.hypot(c, d) * 72]
    m["dpi"] = min(dpis) if dpis else None
    pix = page.get_pixmap(dpi=100, alpha=False)
    pixels = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)
    pixels = pixels[1:-1, 1:-1]              # 最外一圈可能是不满一格的页边
    m["edge_ink"] = edge_ink(np.concatenate([pixels[0], pixels[-1], pixels[:, 0], pixels[:, -1]]))
    return m


def measure_eps(path):
    data = FsPath(path).read_bytes()
    head = data[:4096].decode("latin-1")
    box = re.search(r"%%HiResBoundingBox:\s*([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)", head) or \
        re.search(r"%%BoundingBox:\s*([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)", head)
    x0, y0, x1, y1 = map(float, box.groups()) if box else (0, 0, 0, 0)
    # 位图数据和字体程序很长，其中不会有绘图指令，先去掉再找
    fonts = [int(v) for v in re.findall(rb"/FontType\s+(\d+)\s+def", data)]
    names = sorted({n.decode("latin-1") for n in re.findall(rb"/FontName\s*/(\S+)\s+def", data)})
    code = re.sub(rb"/sfnts\s*\[.*?\]\s*def", b"", data, flags=re.S)
    code = re.sub(rb"/CharStrings.*?end\s+readonly\s+def", b"", code, flags=re.S)
    code = re.sub(rb"\n(?:[0-9a-f]{128}\n)+[0-9a-f]*", b"\n", code)
    code = re.sub(rb"\} exec\n.*?~>", b"", code, flags=re.S)
    pages = len(re.findall(rb"^showpage\b", code, flags=re.M))
    ok = data.startswith(b"%!PS-Adobe") and b"EPSF" in data[:40] and pages == 1 and box

    # 逐条读取图形状态指令，得到每次描边时的实际线宽和每张位图的分辨率
    widths, dpis, stack = [], [], []
    state = [1.0, 1.0, 1.0]                  # 线宽、x 缩放、y 缩放
    number = rb"(-?[\d.]+(?:e[-+]?\d+)?)"
    token = re.compile(rb"(?m)" + number + rb" setlinewidth|\b(gsave|grestore|stroke)\b|" + number + rb" " + number
                       + rb" scale\b|(\d+) (\d+) 8 \[|/Width (\d+) /Height (\d+)|^\[" + b" ".join([number] * 6) + rb"\] concat")
    for t in token.finditer(code):
        if t[1]:
            state[0] = float(t[1]) * min(state[1:])
        elif t[2] == b"gsave":
            stack.append(list(state))
        elif t[2] == b"grestore":
            state = stack.pop() if stack else [1.0, 1.0, 1.0]
        elif t[2]:
            widths.append(state[0])
        elif t[3]:
            state[1] *= abs(float(t[3]))
            state[2] *= abs(float(t[4]))
        elif t[5] or t[7]:
            w, h = (float(t[5]), float(t[6])) if t[5] else (float(t[7]), float(t[8]))
            dpis += [w / state[1] * 72, h / state[2] * 72]
        elif t[9]:
            a, b, c, d = (float(t[i]) for i in (9, 10, 11, 12))
            state[1] *= math.hypot(a, b)
            state[2] *= math.hypot(c, d)
    shown = len(re.findall(rb"\b(?:glyphshow|show|xshow|ashow|widthshow|kshow)\b", code))
    see_through = re.findall(rb"\.?set(?:opacity|shape|fillconstant|strokeconstant)\w*alpha|/SMask|\.setblendmode", code)
    return {
        "format": "EPS" if ok else "不是单页 EPS",
        "width_mm": (x1 - x0) / 72 * MM, "height_mm": (y1 - y0) / 72 * MM,
        "type3": 3 in fonts, "embedded": bool(fonts) or not shown,
        "font_kinds": sorted({{42: "TrueType", 1: "Type 1"}.get(f, f"Type {f}") for f in fonts}),
        "font_names": names, "text": shown, "bad_text": len(re.findall(rb"/\.notdef glyphshow", code)),
        "line": min(widths) if widths else None, "dpi": min(dpis) if dpis else None,
        "transparency": "transparency operators" if see_through else "none", "edge_ink": False,
    }


def preflight(path, req, problems):
    """量一遍文件，与要求逐项比较。problems 是制作时发现、文件里量不出来的问题。"""
    fmt = req["format"]
    try:
        m = {"TIFF": measure_tiff, "PDF": measure_pdf, "EPS": measure_eps}[fmt](path)
    except Exception as e:
        raise RuntimeError(f"导出的文件无法读取: {e}")
    size = os.path.getsize(path) / 1024 ** 2
    checks = {}

    def check(name, required, measured, passed):
        required = None if name in req.get("unstated", ()) else required
        checks[name] = {"required": required, "measured": measured, "pass": bool(passed)}

    check("format", fmt, m["format"], m["format"] == fmt)
    check("width_mm", req["width_mm"], round(m["width_mm"], 3), abs(m["width_mm"] - req["width_mm"]) <= 0.5)
    check("height_mm", f"<= {req['max_height_mm']}", round(m["height_mm"], 3),
          0 < m["height_mm"] <= req["max_height_mm"] + 1e-6)
    if fmt == "TIFF":
        check("dpi", req["dpi"], round(m["dpi"], 3), m["dpi_equal"] and abs(m["dpi"] - req["dpi"]) < 0.5)
        check("color_mode", req["color_mode"], m["color_mode"], m["color_mode"] == req["color_mode"])
        if req["compression"]:
            check("compression", req["compression"], m["compression"], m["compression"] == req["compression"])
    else:
        if req["fonts"] == "embed":
            good = m["embedded"] and not m["type3"] and not m["bad_text"] and (m["text"] > 0 or not m["font_names"])
            bad = "Type 3" if m["type3"] else "not embedded" if not m["embedded"] else "unreadable text"
            label = " + ".join(m["font_kinds"]) if good else f"{bad}: {', '.join(m['font_names'])}"
            label = label or "no text in file"
        else:
            good = not m["font_names"] and not m["font_kinds"] and m["text"] == 0
            label = "outline" if good else f"fonts left: {', '.join(m['font_names'])}"
        check("fonts", req["fonts"], label, good)
        limit = req["min_line_width_pt"]
        check("min_line_width_pt", f">= {limit}", None if m["line"] is None else down(m["line"], 4),
              m["line"] is None or m["line"] >= limit - 1e-6)
        if m["dpi"] is not None:
            check("dpi", f">= {req['dpi']}", down(m["dpi"], 2), m["dpi"] >= req["dpi"] - 1e-6)
    if not req["transparency_allowed"]:
        check("transparency", "none", m["transparency"], m["transparency"] == "none")
    check("file_size_mb", f"<= {req['max_file_size_mb']}", round(size, 4) if size >= 0.001 else round(size, 6),
          size <= req["max_file_size_mb"])
    problems = list(problems) + (["content touches the page edge"] if m["edge_ink"] else [])
    if problems:                            # 只在有问题时出现
        check("completeness", "all text and graphics visible", "; ".join(problems), False)
    return {"file": req["file_name"], "checks": checks, "all_pass": all(c["pass"] for c in checks.values())}


# ---------------------------------------------------------------- 主流程

def write_atomic(path, data):
    temporary = path.with_name(path.name + ".part")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def export(req, script, out_dir):
    target_file, report_file = out_dir / req["file_name"], out_dir / "preflight.json"
    fig = load_figure(script)
    override_rcparams(req)
    background = prepare_figure(fig, req["format"] == "TIFF")
    fig.dpi = 100
    backend_agg.FigureCanvasAgg(fig).draw()          # 让刻度文字就位，后面才能检查缺字
    problems = []
    missing = fix_missing_glyphs(fig)
    if missing:
        listed = " ".join(f"U+{c:04X}" for c in sorted(missing)[:10])
        problems.append(f"no installed font has these characters: {listed}")
        warn(f"本机没有字体能显示这些字符: {listed}")

    with tempfile.TemporaryDirectory() as folder:
        fmt = req["format"]
        if fmt != "TIFF" and req["fonts"] == "embed":
            replace_unembeddable_fonts(fig, folder, fmt == "EPS")
            keep_text_under_effects(fig)
        layout = Layout(fig, req["width_mm"] / MM, req["max_height_mm"] / MM, fmt == "EPS")
        plan = layout.choose()
        limit = req["max_file_size_mb"] * 1024 ** 2
        if fmt == "TIFF":
            data = encode_tiff(draw_tiff(fig, plan, req), req)
            plt.close("all")
        else:
            data = draw_vector(fig, plan, req, layout.target)
            if len(data) > limit:
                data = (shrink_eps if fmt == "EPS" else shrink_pdf)(data, limit)
            if len(data) > limit:                    # 叠加色的补画也占体积，去掉再试
                simple = draw_vector(fig, plan, req, layout.target, exact=False)
                if len(simple) < len(data):
                    data = (shrink_eps if fmt == "EPS" else shrink_pdf)(simple, limit) if len(simple) > limit else simple
    write_atomic(target_file, data)
    report = preflight(target_file, req, problems)
    write_atomic(report_file, (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return report


def main(argv):
    if len(argv) != 4:
        print(__doc__, file=sys.stderr)
        return 2
    warnings.filterwarnings("ignore", module="matplotlib")
    warnings.filterwarnings("ignore", message=".*(Glyph|tight_layout|non-interactive).*")
    logging.getLogger("matplotlib").setLevel(logging.ERROR)
    logging.getLogger("fontTools").setLevel(logging.ERROR)
    out_dir, req = FsPath(argv[3]).resolve(), None
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "preflight.json").unlink(missing_ok=True)
        requirements, script = FsPath(argv[1]).resolve(), FsPath(argv[2]).resolve()
        req = load_requirements(requirements)
        if (out_dir / req["file_name"]) in (requirements, script):
            raise InputError("file_name 与输入文件重名")
        (out_dir / req["file_name"]).unlink(missing_ok=True)
        report = export(req, script, out_dir)
    except (Exception, SystemExit) as e:             # 作图脚本里的 sys.exit() 也算失败
        if isinstance(e, InputError):
            warn(f"输入不合法: {e}")
        else:
            traceback.print_exc()
            warn("导出失败，没有写报告")
        for name in ["preflight.json"] + ([req["file_name"]] if req and not isinstance(e, InputError) else []):
            with contextlib.suppress(OSError):
                (out_dir / name).unlink()
        return 2 if isinstance(e, InputError) else 1
    failed = [k for k, c in report["checks"].items() if not c["pass"]]
    print(f"{report['file']}: " + ("全部合格" if report["all_pass"] else "不合格 -> " + ", ".join(failed)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
