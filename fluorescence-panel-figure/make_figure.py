#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""荧光显微组图与比例尺：多页灰度 TIFF + figure.json -> figure.svg / .pdf / .png / figure_info.json

用法:
    python make_figure.py <输入目录> <输出目录> [--strict] [--case case.json]

只依赖 numpy、Pillow、matplotlib（不需要 tifffile / scikit-image）。
处理规则（与题面一一对应，全部写进输出目录的 figure_log.txt）:
  * 一行一个样品（figure.json 顺序），一列一个通道（发射波长升序），>=2 个通道时末列为 Merge。
  * 灰度图线性映射；同一通道在所有样品间共用同一组 [display_min, display_max]。
  * Merge 伪彩按发射波长分段：<490 蓝，[490,560) 绿，[560,640) 品红，>=640 灰白；各通道相加。
  * 每个样品按自己的像素尺寸画比例尺（1/2/5 x 10^n，无描边实心矩形）。
  * 图像只做等比缩放，不裁剪、不翻转、不旋转、不拉伸。
元数据读不到像素尺寸、通道对不上等情况直接报错退出（退出码 2），不猜比例尺。
"""
import argparse
import json
import math
import os
import re
import sys
import unicodedata
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image

import matplotlib

matplotlib.use("Agg")
from matplotlib.backends.backend_agg import FigureCanvasAgg  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402
from matplotlib.font_manager import FontProperties, fontManager  # noqa: E402
from matplotlib.patches import Rectangle  # noqa: E402

# ----------------------------------------------------------------------------- 常量
FONT_PT = 7.0            # 所有文字的默认字号（题面要求 6-8 pt）
FONT_MIN_PT = 6.3        # 放不下时最多缩到这里
BASE_DPI = 300           # figure.png 的分辨率；SVG/PDF 用它的整数倍保存
MAX_HEIGHT_CM = 23.0     # 整图高度上限；超过时只压低最高的行（等比缩小）
LEFT_IN, RIGHT_IN, BOTTOM_IN, GAP_IN = 0.16, 0.01, 0.01, 0.03
TITLE_PAD_PT, TITLE_LINE_PT = 2.0, 9.0
BAR_TARGET, BAR_LO, BAR_HI = 0.20, 0.10, 0.32   # 比例尺占图宽：目标与首选区间
BAR_HARD_LO, BAR_HARD_HI = 0.08, 0.40            # 题面允许的区间
LOW_PCT, HIGH_PCT = 1.0, 99.9                    # 显示范围取各样品的这两个百分位
CJK_FONTS = ["Noto Sans CJK SC", "Noto Sans SC", "Source Han Sans SC", "WenQuanYi Micro Hei",
             "WenQuanYi Zen Hei", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "SimHei",
             "Arial Unicode MS", "Droid Sans Fallback"]
UNIT_TO_UM = {"um": 1.0, "micron": 1.0, "microns": 1.0, "micrometer": 1.0, "micrometre": 1.0,
              "micrometers": 1.0, "micrometres": 1.0, "nm": 1e-3, "nanometer": 1e-3,
              "nanometre": 1e-3, "nanometers": 1e-3, "nanometres": 1e-3, "mm": 1e3, "cm": 1e4,
              "m": 1e6, "pm": 1e-6, "a": 1e-4, "angstrom": 1e-4}


class InputError(Exception):
    """输入不满足处理条件：报告原因并退出，不出图。"""


class Log:
    def __init__(self):
        self.lines, self.warnings = [], []

    def add(self, text=""):
        self.lines.append(text)

    def warn(self, text):
        self.warnings.append(text)
        sys.stderr.write("WARNING: %s\n" % text)


# ----------------------------------------------------------------------------- 小工具
def norm_key(key):
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def ci_get(mapping, *names):
    """在字典（含嵌套字典）里按“忽略大小写和分隔符”的键名取值；找不到返回 None。"""
    if not isinstance(mapping, dict):
        return None
    table = {norm_key(k): v for k, v in mapping.items()}
    for name in names:
        if name in table and table[name] is not None:
            return table[name]
    for value in mapping.values():
        if isinstance(value, dict):
            found = ci_get(value, *names)
            if found is not None:
                return found
    return None


def to_number(value, what):
    """把 0.108、"0.108"、"108 nm" 这样的值拆成 (数值, 附带单位或 None)。"""
    if isinstance(value, bool) or value is None:
        raise InputError("%s 不是数字: %r" % (what, value))
    if isinstance(value, (int, float)):
        return float(value), None
    match = re.match(r"^\s*([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s*(\S.*)?$", str(value))
    if not match:
        raise InputError("%s 不是数字: %r" % (what, value))
    return float(match.group(1)), (match.group(2) or None)


def unit_factor(unit, what):
    """长度单位 -> 换算成 µm 的系数。省略时按 OME 规范取 µm。"""
    if unit is None or str(unit).strip() == "":
        return 1.0, "µm(默认)"
    text = unicodedata.normalize("NFKC", str(unit)).strip()
    text = text.replace("Â", "").replace("\u00b5", "u").replace("\u03bc", "u").replace("\u00c5", "a")
    key = text.lower().rstrip(".")
    if key not in UNIT_TO_UM:
        raise InputError("%s 的单位无法识别: %r（可识别 nm、µm、μm、um、mm 等）" % (what, unit))
    return UNIT_TO_UM[key], str(unit)


def clean_float(value):
    return float("%.9g" % value)


def nfc(text):
    return unicodedata.normalize("NFC", text)


def find_file(directory, name):
    """按给定名字找文件；找不到时忽略大小写和 Unicode 组合形式再找一次。"""
    direct = os.path.join(directory, name)
    if os.path.isfile(direct):
        return direct
    want = nfc(name).casefold()
    base = os.path.dirname(direct) or directory
    target = nfc(os.path.basename(name)).casefold()
    if os.path.isdir(base):
        for entry in sorted(os.listdir(base)):
            if nfc(entry).casefold() == target or nfc(entry).casefold() == want:
                return os.path.join(base, entry)
    return None


# ----------------------------------------------------------------------------- 读图像
def read_pages(path):
    try:
        image = Image.open(path)
    except Exception as exc:  # noqa: BLE001
        raise InputError("无法打开 TIFF: %s (%s)" % (path, exc))
    description = None
    try:
        description = image.tag_v2.get(270)
    except Exception:  # noqa: BLE001
        description = None
    if isinstance(description, (tuple, list)):
        description = description[0] if description else None
    if isinstance(description, bytes):
        description = description.decode("utf-8", "replace")
    pages = []
    count = getattr(image, "n_frames", 1)
    for index in range(count):
        image.seek(index)
        array = np.array(image)
        if array.ndim != 2:
            raise InputError("%s 第 %d 页不是单通道灰度图（mode=%s, shape=%s）"
                             % (os.path.basename(path), index + 1, image.mode, array.shape))
        if array.dtype.byteorder == ">":
            array = array.astype(array.dtype.newbyteorder("="))
        pages.append(array)
    shapes = {p.shape for p in pages}
    if len(shapes) != 1:
        raise InputError("%s 各页尺寸不一致: %s" % (os.path.basename(path), sorted(shapes)))
    return pages, description


# ----------------------------------------------------------------------------- 读元数据
def parse_channel_wavelength(raw_value, raw_unit, what):
    value, inline_unit = to_number(raw_value, what)
    unit = raw_unit if raw_unit not in (None, "") else inline_unit
    if unit in (None, ""):
        return value
    factor, _ = unit_factor(unit, what)
    return value * factor * 1000.0  # µm -> nm


def meta_from_fields(size_raw, unit_raw, bits_raw, channels, source, size_y_raw=None, unit_y_raw=None):
    if size_raw is None:
        raise InputError("%s 里没有 PhysicalSizeX，无法计算比例尺" % source)
    size, inline_unit = to_number(size_raw, "PhysicalSizeX")
    unit = unit_raw if unit_raw not in (None, "") else inline_unit
    factor, unit_text = unit_factor(unit, "PhysicalSizeX")
    if not (size > 0 and math.isfinite(size)):
        raise InputError("%s 的 PhysicalSizeX 不是正数: %r" % (source, size_raw))
    meta = {"source": source, "size_raw": size, "unit_raw": unit_text,
            "pixel_um": clean_float(size * factor), "bits": None, "channels": channels,
            "pixel_um_y": None}
    if size_y_raw is not None:
        try:
            size_y, inline_y = to_number(size_y_raw, "PhysicalSizeY")
            unit_y = unit_y_raw if unit_y_raw not in (None, "") else (inline_y or unit)
            meta["pixel_um_y"] = clean_float(size_y * unit_factor(unit_y, "PhysicalSizeY")[0])
        except InputError:
            meta["pixel_um_y"] = None
    if bits_raw not in (None, ""):
        bits, _ = to_number(bits_raw, "SignificantBits")
        if bits != int(bits) or not 1 <= bits <= 32:
            raise InputError("%s 的 SignificantBits 不合理: %r" % (source, bits_raw))
        meta["bits"] = int(bits)
    return meta


def local(tag):
    return tag.rsplit("}", 1)[-1].lower()


def attr(element, name):
    for key, value in element.attrib.items():
        if local(key) == name.lower():
            return value
    return None


def parse_ome(description, n_pages):
    """解析 ImageDescription 里的 OME-XML；不是 OME-XML 时返回 None。"""
    if not description or "<" not in description:
        return None
    text = description.strip().strip("\x00")
    if "pixels" not in text.lower():
        return None
    if any(ord(ch) > 127 for ch in text):    # UTF-8 字节可能被按 Latin-1 解码，试着还原
        try:
            text = text.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError:
        try:
            root = ET.fromstring(re.sub(r"^<\?xml[^>]*\?>", "", text))
        except ET.ParseError as exc:
            raise InputError("ImageDescription 里的 OME-XML 解析失败: %s" % exc)
    pixels = next((el for el in root.iter() if local(el.tag) == "pixels"), None)
    if pixels is None:
        return None
    channels = []
    for element in pixels.iter():
        if local(element.tag) != "channel":
            continue
        name = attr(element, "Name") or attr(element, "Fluor")
        emission = attr(element, "EmissionWavelength")
        index = len(channels)
        if name is None:
            name = "Channel %d" % (index + 1)
        if emission is None:
            raise InputError("OME-XML 的通道 %r 没有 EmissionWavelength，无法排序和配色" % name)
        channels.append({"name": name, "page": index,
                         "wl": parse_channel_wavelength(emission, attr(element, "EmissionWavelengthUnit"),
                                                        "EmissionWavelength")})
    # TiffData 给出通道 -> 页（IFD）的对应时按它来
    mapping = {}
    for element in pixels.iter():
        if local(element.tag) == "tiffdata":
            first_c = int(attr(element, "FirstC") or 0)
            ifd = int(attr(element, "IFD") or 0)
            if (int(attr(element, "FirstZ") or 0), int(attr(element, "FirstT") or 0)) == (0, 0):
                mapping.setdefault(first_c, ifd)
    if channels and sorted(mapping.keys()) == list(range(len(channels))) \
            and sorted(mapping.values()) == list(range(len(channels))) and len(channels) == n_pages:
        for index, channel in enumerate(channels):
            channel["page"] = mapping[index]
    return meta_from_fields(attr(pixels, "PhysicalSizeX"), attr(pixels, "PhysicalSizeXUnit"),
                            attr(pixels, "SignificantBits"), channels, "OME-XML(tag 270)",
                            attr(pixels, "PhysicalSizeY"), attr(pixels, "PhysicalSizeYUnit"))


def sidecar_path(tiff_path):
    directory, name = os.path.split(tiff_path)
    stem = re.sub(r"\.tiff?$", "", name, flags=re.I)
    short = re.sub(r"\.ome$", "", stem, flags=re.I)
    for candidate in (short + ".json", stem + ".json", name + ".json"):
        found = find_file(directory, candidate)
        if found:
            return found
    return None


def parse_sidecar(path):
    try:
        with open(path, encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except Exception as exc:  # noqa: BLE001
        raise InputError("元数据文件 %s 读不了: %s" % (os.path.basename(path), exc))
    if not isinstance(data, dict):
        raise InputError("元数据文件 %s 顶层不是对象" % os.path.basename(path))
    raw_channels = ci_get(data, "channels", "channel")
    if isinstance(raw_channels, dict):
        raw_channels = [raw_channels]
    if not isinstance(raw_channels, list) or not raw_channels:
        raise InputError("元数据文件 %s 里没有 Channels 列表" % os.path.basename(path))
    channels = []
    for index, item in enumerate(raw_channels):
        if isinstance(item, str):
            raise InputError("元数据文件 %s 的通道 %r 没有 EmissionWavelength" % (os.path.basename(path), item))
        table = {norm_key(k): v for k, v in item.items()} if isinstance(item, dict) else {}
        name = next((table[k] for k in ("name", "channelname", "label", "fluor") if table.get(k) not in (None, "")),
                    "Channel %d" % (index + 1))
        emission = next((table[k] for k in ("emissionwavelength", "emissionwavelengthnm", "emission",
                                            "emwavelength", "em") if table.get(k) not in (None, "")), None)
        if emission is None:
            raise InputError("元数据文件 %s 的通道 %r 没有 EmissionWavelength，无法排序和配色"
                             % (os.path.basename(path), name))
        channels.append({"name": str(name), "page": index,
                         "wl": parse_channel_wavelength(emission, table.get("emissionwavelengthunit"),
                                                        "EmissionWavelength")})
    return meta_from_fields(ci_get(data, "physicalsizex"), ci_get(data, "physicalsizexunit"),
                            ci_get(data, "significantbits"), channels,
                            "同名 JSON(%s)" % os.path.basename(path),
                            ci_get(data, "physicalsizey"), ci_get(data, "physicalsizeyunit"))


def load_sample(directory, entry, index, strict, log):
    name = ci_get(entry, "name")
    file_name = ci_get(entry, "file", "filename", "path")
    if file_name in (None, ""):
        raise InputError("figure.json 第 %d 个样品没有 file" % index)
    if name is None:
        name = os.path.basename(str(file_name))
    path = find_file(directory, str(file_name))
    if path is None:
        raise InputError("找不到样品 %r 的图像文件: %s" % (name, file_name))
    pages, description = read_pages(path)
    ome = parse_ome(description, len(pages))
    side_path = sidecar_path(path)
    side = parse_sidecar(side_path) if (side_path and (ome is None or strict or True)) else None
    if ome is None and side is None:
        raise InputError("样品 %r（%s）既没有内嵌 OME-XML，也没有同名 .json 元数据，无法得到像素尺寸"
                         % (name, os.path.basename(path)))
    meta = ome or side
    if ome is not None and side is not None:
        if abs(ome["pixel_um"] - side["pixel_um"]) > 1e-3 * ome["pixel_um"]:
            message = ("样品 %r 的两份元数据像素尺寸不一致：OME-XML %.6g µm，同名 JSON %.6g µm；采用内嵌 OME-XML"
                       % (name, ome["pixel_um"], side["pixel_um"]))
            if strict:
                raise InputError(message.replace("；采用内嵌 OME-XML", ""))
            log.warn(message)
        else:
            log.add("  （同时存在同名 JSON，像素尺寸与 OME-XML 一致，采用 OME-XML）")
    channels = meta["channels"]
    if not channels:
        raise InputError("样品 %r 的元数据里没有通道信息" % name)
    if len(channels) != len(pages):
        raise InputError("样品 %r：TIFF 有 %d 页，元数据有 %d 个通道，对不上（本脚本不处理 Z 堆叠/时间序列）"
                         % (name, len(pages), len(channels)))
    dtype = pages[0].dtype
    container_bits = dtype.itemsize * 8
    bits = meta["bits"]
    if bits is None:
        bits = 16 if container_bits >= 16 else container_bits
        log.add("  SignificantBits 未写，取 %d" % bits)
    peak = max(float(p.max()) for p in pages)
    if np.issubdtype(dtype, np.integer) and peak > 2 ** bits - 1:
        log.warn("样品 %r 的最大灰度 %d 超过 SignificantBits=%d 能表示的 %d；位深按元数据记录，显示范围按实际像素计算"
                 % (name, int(peak), bits, 2 ** bits - 1))
    if not 0.065 * 0.999 <= meta["pixel_um"] <= 0.5 * 1.001:
        log.warn("样品 %r 的像素尺寸 %.6g µm 不在题面声明的 0.065–0.5 µm 内，仍按元数据计算比例尺"
                 % (name, meta["pixel_um"]))
    if meta["pixel_um_y"] and abs(meta["pixel_um_y"] - meta["pixel_um"]) > 1e-3 * meta["pixel_um"]:
        log.warn("样品 %r 的 X、Y 像素尺寸不同（%.6g / %.6g µm）；图像按像素等比显示，比例尺按 X 方向计算"
                 % (name, meta["pixel_um"], meta["pixel_um_y"]))
    height, width = pages[0].shape
    return {"name": str(name), "file": os.path.basename(path), "pages": pages, "width": width,
            "height": height, "pixel_um": meta["pixel_um"], "bits": int(bits), "channels": channels,
            "meta": meta, "dtype": str(dtype)}


# ----------------------------------------------------------------------------- 通道
def name_key(name):
    return re.sub(r"\s+", " ", nfc(str(name))).strip().casefold()


def order_channels(samples, log):
    """以第一个样品为准按发射波长升序定列；其余样品按通道名对应。返回列信息与每个样品的页序。"""
    first = samples[0]
    keys = [name_key(c["name"]) for c in first["channels"]]
    if len(set(keys)) != len(keys):
        raise InputError("样品 %r 里有重名通道，无法按通道名对应: %s"
                         % (first["name"], [c["name"] for c in first["channels"]]))
    columns = sorted(first["channels"], key=lambda c: (c["wl"], name_key(c["name"])))
    columns = [{"name": c["name"], "wl": c["wl"]} for c in columns]
    for sample in samples:
        exact = {c["name"]: c for c in sample["channels"]}
        loose = {}
        for channel in sample["channels"]:
            loose.setdefault(name_key(channel["name"]), []).append(channel)
        picked = []
        for column in columns:
            channel = exact.get(column["name"])
            if channel is None:
                options = loose.get(name_key(column["name"]), [])
                channel = options[0] if len(options) == 1 else None
            if channel is None:
                by_wl = [c for c in sample["channels"] if abs(c["wl"] - column["wl"]) < 1e-6]
                if len(by_wl) == 1 and len(sample["channels"]) == len(columns):
                    channel = by_wl[0]
                    log.warn("样品 %r 没有名为 %r 的通道，按发射波长 %g nm 对应到 %r"
                             % (sample["name"], column["name"], column["wl"], channel["name"]))
            if channel is None:
                raise InputError("样品 %r 缺少通道 %r（它有: %s）；各样品的通道必须是同一组"
                                 % (sample["name"], column["name"], [c["name"] for c in sample["channels"]]))
            if abs(channel["wl"] - column["wl"]) > 0.5:
                log.warn("通道 %r 在样品 %r 中的发射波长为 %g nm，与第一个样品的 %g nm 不同；列顺序和配色按第一个样品"
                         % (column["name"], sample["name"], channel["wl"], column["wl"]))
            picked.append(channel)
        if len({id(c) for c in picked}) != len(picked) or len(sample["channels"]) != len(columns):
            raise InputError("样品 %r 的通道与第一个样品不是同一组: %s 对 %s"
                             % (sample["name"], [c["name"] for c in sample["channels"]],
                                [c["name"] for c in columns]))
        sample["planes"] = [sample["pages"][c["page"]] for c in picked]
        sample["page_order"] = [c["page"] for c in picked]
    return columns


def band_color(wavelength_nm):
    if wavelength_nm < 490:
        return (0.0, 0.0, 1.0), "蓝"
    if wavelength_nm < 560:
        return (0.0, 1.0, 0.0), "绿"
    if wavelength_nm < 640:
        return (1.0, 0.0, 1.0), "品红"
    return (1.0, 1.0, 1.0), "灰白"


def display_range(planes):
    """同一通道所有样品共用的线性显示范围（原始灰度值，整数）。"""
    lows = [float(np.percentile(p, LOW_PCT)) for p in planes]
    highs = [float(np.percentile(p, HIGH_PCT)) for p in planes]
    pooled = np.concatenate([p.ravel() for p in planes])
    median, p99 = float(np.median(pooled)), float(np.percentile(pooled, 99))
    low = int(math.floor(min(min(lows), median)))
    high = int(math.ceil(max(max(highs), p99)))
    if high <= low:
        high = low + 1
    return low, high, median, p99


# ----------------------------------------------------------------------------- 比例尺
def bar_label(mantissa, exponent):
    if exponent >= 0:
        return "%d \u00b5m" % (mantissa * 10 ** exponent)
    if exponent >= -3:
        return "%d nm" % (mantissa * 10 ** (exponent + 3))
    return "%g nm" % (mantissa * 10.0 ** (exponent + 3))


def bar_candidates(width_px, pixel_um):
    """所有合法的比例尺取值（1/2/5 x 10^n，占图宽 8%–40%），按“好看”程度排序：
    先是占图宽 10%–32% 的，离 20% 越近越靠前；再是其余合法的。返回 (长度 µm, 标注, 占比)。"""
    field_um = width_px * pixel_um
    found = []
    for exponent in range(-4, 6):
        for mantissa in (1, 2, 5):
            fraction = mantissa * 10.0 ** exponent / field_um
            if BAR_HARD_LO * 1.02 <= fraction <= BAR_HARD_HI * 0.98:
                found.append((mantissa * 10.0 ** exponent, bar_label(mantissa, exponent), fraction))
    found.sort(key=lambda c: (not BAR_LO <= c[2] <= BAR_HI, abs(math.log(c[2] / BAR_TARGET))))
    return found


def choose_bar(width_px, pixel_um):
    return bar_candidates(width_px, pixel_um)[0]


# ----------------------------------------------------------------------------- 文字
class TextMeter:
    """用 Agg 渲染器量文字宽度（pt）。"""

    def __init__(self):
        self.figure = Figure(figsize=(1, 1), dpi=72)
        self.renderer = FigureCanvasAgg(self.figure).get_renderer()

    def width(self, text, size):
        w, _, _ = self.renderer.get_text_width_height_descent(text, FontProperties(size=size), ismath=False)
        return float(w)


def fit_font(meter, text, room_pt):
    size = FONT_PT
    while size > FONT_MIN_PT + 1e-9 and meter.width(text, size) > room_pt:
        size = round(size - 0.1, 2)
    return size, meter.width(text, size) <= room_pt


def setup_fonts(texts, log):
    families = ["DejaVu Sans"]
    if any(ord(ch) > 0x2E7F for text in texts for ch in text):
        available = {f.name for f in fontManager.ttflist}
        extra = [name for name in CJK_FONTS if name in available]
        if extra:
            families += extra[:2]
            log.add("文字含中日韩字符，追加字体: %s" % ", ".join(extra[:2]))
        else:
            log.warn("文字含中日韩字符，但本机没有可用的中文字体；SVG 里的文字内容正确，PNG/PDF 里这些字会显示成方框")
    matplotlib.rcParams.update({
        "font.family": families, "font.size": FONT_PT, "svg.fonttype": "none", "pdf.fonttype": 42,
        "svg.hashsalt": "make_figure", "axes.unicode_minus": False, "text.usetex": False,
        "savefig.facecolor": "white", "image.interpolation": "nearest"})
    import logging
    logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)


# ----------------------------------------------------------------------------- 版面
def make_layout(fig_w_in, sizes, n_cols, top_in, left_in, min_row_in=None):
    col_w = (fig_w_in - left_in - RIGHT_IN - (n_cols - 1) * GAP_IN) / n_cols
    if col_w <= 0.2:
        raise InputError("图宽 %.2f cm 放不下 %d 列" % (fig_w_in * 2.54, n_cols))
    natural = [col_w * h / w for w, h in sizes]
    available = MAX_HEIGHT_CM / 2.54 - top_in - BOTTOM_IN - (len(sizes) - 1) * GAP_IN
    cap = max(natural)
    if sum(natural) > available:                       # 只压低最高的行
        lo, hi = 0.0, max(natural)
        for _ in range(60):
            cap = (lo + hi) / 2
            if sum(min(n, cap) for n in natural) > available:
                hi = cap
            else:
                lo = cap
        cap = lo
    heights = [min(n, cap) for n in natural]
    widths = [ph * w / h for ph, (w, h) in zip(heights, sizes)]
    mult = max(2, max(int(math.ceil(1.02 * w / (pw * BASE_DPI))) for pw, (w, h) in zip(widths, sizes)))
    mult = min(mult, 16)
    dpi = BASE_DPI * mult

    def snap(inches):                                  # 对齐到 300 dpi 网格，用细网格单位表示
        return int(round(inches * BASE_DPI)) * mult

    col_w_d = int(math.floor(col_w * dpi))
    panels = []
    for pw, (w, h) in zip(widths, sizes):
        best = None
        start = min(col_w_d, int(math.floor(pw * dpi + 1e-6)))
        for cand in range(start, max(int(start * 0.985), 8), -1):
            cand_h = max(1, int(round(cand * h / float(w))))
            err = abs(cand_h * w / float(cand * h) - 1.0)
            if best is None or err < best[2] - 1e-12:
                best = (cand, cand_h, err)
            if err < 2e-5:
                break
        panels.append(best)
    col_x = [snap(left_in + k * (col_w + GAP_IN)) for k in range(n_cols)]
    gap_d = snap(GAP_IN)
    cursor = snap(top_in)
    row_top = []                                       # 每行图像的上边
    for index, (_, panel_h, _) in enumerate(panels):
        cell_h = panel_h                               # 行高通常等于图高；样品名放不下时把行撑高，图在行内垂直居中
        if min_row_in is not None:
            cell_h = max(panel_h, int(math.ceil(min_row_in[index] * dpi)))
        row_top.append(cursor + (cell_h - panel_h) // 2)
        cursor += cell_h + gap_d
    total = cursor - gap_d + snap(BOTTOM_IN)
    total = int(math.ceil(total / float(mult))) * mult
    return {"dpi": dpi, "mult": mult, "col_w_d": col_w_d, "col_w_in": col_w, "panels": panels,
            "col_x": col_x, "row_top": row_top, "height_d": total, "width_d": fig_w_in * dpi}


# ----------------------------------------------------------------------------- 主流程
def build(input_dir, output_dir, strict, case_path, log):
    config_path = find_file(input_dir, "figure.json")
    if config_path is None:
        raise InputError("输入目录里没有 figure.json: %s" % input_dir)
    try:
        with open(config_path, encoding="utf-8-sig") as handle:
            config = json.load(handle)
    except Exception as exc:  # noqa: BLE001
        raise InputError("figure.json 读不了: %s" % exc)
    entries = ci_get(config, "samples")
    if not isinstance(entries, list) or not entries:
        raise InputError("figure.json 里没有 samples 列表")
    width_raw = ci_get(config, "widthcm")
    if width_raw is None:
        raise InputError("figure.json 里没有 width_cm")
    width_cm, _ = to_number(width_raw, "width_cm")
    if not 2.0 <= width_cm <= 60.0:
        raise InputError("width_cm=%r 不合理" % width_raw)
    if min(abs(width_cm - 8.3), abs(width_cm - 17.1)) > 1e-6:
        log.warn("width_cm=%g 不是题面声明的 8.3 或 17.1，仍按给定宽度排版" % width_cm)
    if len(entries) > 4:
        log.warn("样品数 %d 超过题面声明的 4 个，仍照常排版" % len(entries))

    log.add("输入目录: %s" % os.path.abspath(input_dir))
    log.add("图宽: %g cm；样品 %d 个" % (width_cm, len(entries)))
    log.add("")
    log.add("== 1. 读入 ==")
    samples = []
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise InputError("figure.json 第 %d 个样品不是对象" % index)
        log.add("样品 %d:" % index)
        sample = load_sample(input_dir, entry, index, strict, log)
        meta = sample["meta"]
        log.add("  名称 %r，文件 %s，%d x %d 像素，%d 页，存储类型 %s"
                % (sample["name"], sample["file"], sample["width"], sample["height"],
                   len(sample["pages"]), sample["dtype"]))
        log.add("  元数据来源 %s；PhysicalSizeX=%g %s -> %.9g µm/像素；有效位深 %d"
                % (meta["source"], meta["size_raw"], meta["unit_raw"], sample["pixel_um"], sample["bits"]))
        log.add("  页顺序: " + "，".join("第%d页=%s(%g nm)" % (c["page"] + 1, c["name"], c["wl"])
                                     for c in sorted(sample["channels"], key=lambda c: c["page"])))
        samples.append(sample)

    columns = order_channels(samples, log)
    n_ch = len(columns)
    has_merge = n_ch >= 2
    n_cols = n_ch + (1 if has_merge else 0)
    if n_ch > 4:
        log.warn("通道数 %d 超过题面声明的 4 个，仍照常排版" % n_ch)

    log.add("")
    log.add("== 2. 通道、显示范围与伪彩（同一通道所有样品共用一组线性范围） ==")
    used_bands = {}
    for k, column in enumerate(columns):
        low, high, median, p99 = display_range([s["planes"][k] for s in samples])
        color, color_name = band_color(column["wl"])
        column.update({"low": low, "high": high, "color": color, "color_name": color_name})
        saturated = [100.0 * float(np.mean(s["planes"][k] > high)) for s in samples]
        log.add("列 %d: %s，发射 %g nm，Merge 颜色 %s%s；显示范围 [%d, %d]（合并像素中位数 %.1f，99 百分位 %.1f）；"
                "各样品高于上限的像素占比 %s"
                % (k + 1, column["name"], column["wl"], color_name, tuple(int(c) for c in color), low, high,
                   median, p99, "、".join("%.3f%%" % v for v in saturated)))
        log.add("      各样品取页: " + "，".join("%s=第%d页" % (s["name"], s["page_order"][k] + 1) for s in samples))
        if color_name in used_bands:
            log.warn("通道 %r 与 %r 落在同一颜色段（%s），Merge 里无法区分"
                     % (column["name"], used_bands[color_name], color_name))
        used_bands[color_name] = column["name"]

    # ---- 文字与版面
    setup_fonts([s["name"] for s in samples] + [c["name"] for c in columns], log)
    meter = TextMeter()
    fig_w_in = width_cm / 2.54
    titles = [c["name"] for c in columns] + (["Merge"] if has_merge else [])
    widest = max(titles, key=lambda t: meter.width(t, FONT_PT))
    sizes = [(s["width"], s["height"]) for s in samples]

    def plan(left_in, min_row_in=None):
        """给定左侧留给样品名的宽度，定列标题字号/是否错层，并排出版面。"""
        col_w_pt = (fig_w_in - left_in - RIGHT_IN - (n_cols - 1) * GAP_IN) / n_cols * 72.0
        size, fits = fit_font(meter, widest, col_w_pt - 1.0)
        two_levels, note = False, None
        if not fits and n_cols > 1:
            two_levels, size = True, FONT_PT
            room = 2 * col_w_pt + GAP_IN * 72.0 - 2.0
            if meter.width(widest, size) > room:
                size, fits2 = fit_font(meter, widest, room)
                if not fits2:
                    note = "列标题 %r 太长，在 %.1f cm 图宽下会与相邻标题重叠" % (widest, width_cm)
        elif not fits:
            note = "列标题 %r 比图还宽，会超出画布" % widest
        top = TITLE_PAD_PT + TITLE_LINE_PT + (TITLE_LINE_PT if two_levels else 0.0)
        return size, two_levels, note, make_layout(fig_w_in, sizes, n_cols, top / 72.0, left_in, min_row_in)

    # 样品名默认竖排在行左侧；只要有一个名字比它那一行的图还长，就全部改成横排并加宽左边栏
    left_in, names_horizontal, name_pt, tall_rows = LEFT_IN, False, FONT_PT, False
    title_pt, stagger, title_note, layout = plan(left_in)
    row_pts = [p[1] / float(layout["dpi"]) * 72.0 for p in layout["panels"]]
    if any(meter.width(s["name"], FONT_MIN_PT) > row_pt for s, row_pt in zip(samples, row_pts)):
        longest = max((s["name"] for s in samples), key=lambda t: meter.width(t, FONT_PT))
        name_pt, _ = fit_font(meter, longest, 0.22 * fig_w_in * 72.0)
        # 左边栏不能宽到让最矮的那行图放不下一行 6 pt 文字（约 9 pt 高）
        flattest = max(w / float(h) for w, h in sizes)
        keep_in = fig_w_in - RIGHT_IN - (n_cols - 1) * GAP_IN - n_cols * 9.0 * flattest / 72.0
        allowed_in = max(min(0.36 * fig_w_in, keep_in), LEFT_IN)
        if (meter.width(longest, name_pt) + 5.0) / 72.0 > allowed_in:
            name_pt, _ = fit_font(meter, longest, allowed_in * 72.0 - 5.0)
        band_in = (meter.width(longest, name_pt) + 5.0) / 72.0
        if band_in <= allowed_in + 1e-9:
            left_in, names_horizontal = band_in, True
            title_pt, stagger, title_note, layout = plan(left_in)
        else:
            # 横排会把图挤得太小：仍竖排，把行撑高到放得下样品名，图在行内垂直居中
            name_pt, tall_rows = FONT_MIN_PT, True
            title_pt, stagger, title_note, layout = plan(
                LEFT_IN, [(meter.width(s["name"], FONT_MIN_PT) + 2.0) / 72.0 for s in samples])
    if title_note:
        log.warn(title_note)
    # 高度多留 0.01 个细网格单位：旧版 matplotlib 用截断算 PNG 像素数，浮点误差会让整图少一行像素
    dpi, width_d, height_d = layout["dpi"], layout["width_d"], float(layout["height_d"]) + 0.01
    fig_h_in = height_d / dpi

    figure = Figure(figsize=(fig_w_in, fig_h_in), dpi=dpi, facecolor="white")
    FigureCanvasAgg(figure)

    log.add("")
    log.add("== 3. 版面 ==")
    log.add("画布 %.3f x %.3f cm；%d 行 x %d 列%s；文字 %.1f pt（列标题 %.1f pt%s）；SVG/PDF 位图按 %d dpi 嵌入，PNG 300 dpi"
            % (width_cm, fig_h_in * 2.54, len(samples), n_cols, "（末列 Merge）" if has_merge else "（单通道，不画 Merge）",
               FONT_PT, title_pt, "，上下错开两层" if stagger else "", dpi))
    log.add("样品名%s，%.1f pt" % ("横排在行左侧（有样品名比所在行的图高度更长）" if names_horizontal else
                              "竖排在行左侧（图很矮而样品名较长：行距已按样品名撑开）" if tall_rows else "竖排在行左侧", name_pt))

    # 列标题
    first_top = layout["row_top"][0]
    for k, title in enumerate(titles):
        center = layout["col_x"][k] + layout["col_w_d"] / 2.0
        raise_pt = TITLE_LINE_PT if (stagger and k % 2 == 0) else 0.0
        y_d = first_top - (TITLE_PAD_PT + raise_pt) / 72.0 * dpi
        gid = "chlabel-merge" if (has_merge and k == n_cols - 1) else "chlabel-%d" % (k + 1)
        figure.text(center / width_d, 1.0 - y_d / height_d, title, ha="center", va="bottom",
                    fontsize=title_pt, color="black", gid=gid)

    log.add("")
    log.add("== 4. 逐样品：图像与比例尺 ==")
    info_samples = []
    self_used = {}            # 每个样品实际画出的比例尺标注，图注草稿用
    downsampled = []          # 在 300 dpi PNG 里需要缩小的位图：存 PNG 前改用面积平均，避免最近邻丢细线
    for i, sample in enumerate(samples, 1):
        panel_w, panel_h, aspect_err = layout["panels"][i - 1]
        w_px, h_px = sample["width"], sample["height"]
        offset = (layout["col_w_d"] - panel_w) // 2
        top = layout["row_top"][i - 1]
        pt_per_px = panel_w / float(dpi) * 72.0 / w_px        # 成品里 1 个原图像素有多少 pt
        normalized = []
        axes_list = []
        shrink = panel_w / float(layout["mult"]) < w_px       # 300 dpi 的 PNG 里这一行的图是否比原图像素少
        for k in range(n_cols):
            left = layout["col_x"][k] + offset
            axes = figure.add_axes([left / width_d, 1.0 - (top + panel_h) / height_d,
                                    (panel_w - 1e-3) / width_d, (panel_h - 1e-3) / height_d])
            axes.set_axis_off()
            if k < n_ch:
                column = columns[k]
                plane = sample["planes"][k]
                # 线性映射在这里显式算好（无伽马、无曲线），再交给 imshow，避免绘图库内部重采样带来的舍入偏差
                norm = np.clip((plane.astype(np.float64) - column["low"])
                               / float(column["high"] - column["low"]), 0.0, 1.0)
                gray = np.round(norm * 255.0).astype(np.uint8)
                axes.imshow(np.dstack([gray, gray, gray]), interpolation="nearest", aspect="auto",
                            origin="upper", gid="img-%d-%d" % (i, k + 1))
                normalized.append(norm)
            else:
                rgb = np.zeros((h_px, w_px, 3), dtype=np.float64)
                for norm, column in zip(normalized, columns):
                    for c in range(3):
                        if column["color"][c]:
                            rgb[..., c] += norm * column["color"][c]
                merged = np.round(np.clip(rgb, 0.0, 1.0) * 255.0).astype(np.uint8)
                axes.imshow(merged, interpolation="nearest", aspect="auto", origin="upper",
                            gid="merge-%d" % i)
            if shrink:
                downsampled.append(axes.images[0])
            axes.set_xlim(-0.5, w_px - 0.5)
            axes.set_ylim(h_px - 0.5, -0.5)
            axes_list.append(axes)

        # 样品名（行左侧）
        row_y = 1.0 - (top + panel_h / 2.0) / height_d
        if names_horizontal:
            figure.text((left_in * dpi - 2.5 / 72.0 * dpi) / width_d, row_y, sample["name"], ha="right",
                        va="center", fontsize=name_pt, color="black", gid="name-%d" % i)
        else:
            row_pt = panel_h / float(dpi) * 72.0
            this_pt = name_pt if name_pt < FONT_PT else fit_font(meter, sample["name"], row_pt)[0]
            figure.text((LEFT_IN / 2.0) * dpi / width_d, row_y, sample["name"], ha="center", va="center",
                        rotation=90, fontsize=this_pt, color="black", gid="name-%d" % i)

        # 比例尺：画在第 1 个通道的灰度图里，左下/右下两角里挑更暗的一角
        panel_w_pt, panel_h_pt = w_px * pt_per_px, h_px * pt_per_px
        margin_pt = min(max(0.035 * panel_w_pt, 2.5), max(0.06 * panel_w_pt, 1.2))
        margin_px = margin_pt / pt_per_px
        thick_px = min(max(0.018 * panel_w_pt, 1.2), 2.5) / pt_per_px
        gap_px = 1.2 / pt_per_px
        # 图够高时标注写在比例尺上方；图很矮（宽幅图排进窄栏）时写在比例尺旁边，保证标注也在图内
        beside = panel_h_pt < margin_pt + thick_px * pt_per_px + 1.2 + 1.25 * FONT_PT + 1.5
        chosen = None
        for length_um, label, fraction in bar_candidates(w_px, sample["pixel_um"]):
            bar_px = length_um / sample["pixel_um"]
            room_pt = panel_w_pt - 2 * margin_pt - ((bar_px + 2 * gap_px) * pt_per_px if beside else 0.0)
            label_pt, label_fits = fit_font(meter, label, room_pt)
            if chosen is None or label_fits:
                chosen = (length_um, label, fraction, bar_px, label_pt, label_fits)
            if label_fits:
                break                                  # 第一个放得下的就是最好看的
        length_um, label, fraction, bar_px, label_pt, label_fits = chosen
        if not label_fits or panel_h_pt < 1.2 * label_pt + 1.0:
            log.warn("样品 %r 的图太小（%.1f x %.1f pt），比例尺标注 %r 可能超出图像"
                     % (sample["name"], panel_w_pt, panel_h_pt, label))
        label_px = meter.width(label, label_pt) / pt_per_px
        text_h_px = label_pt * 1.2 / pt_per_px
        self_used[sample["name"]] = label
        if beside:
            center_y = h_px - 0.5 - max(margin_px, text_h_px / 2.0 + 0.8 / pt_per_px)
            center_y = max(center_y, -0.5 + text_h_px / 2.0)
            y0 = center_y - thick_px / 2.0
            block_w, block_top = bar_px + 2 * gap_px + label_px, center_y - text_h_px / 2.0
        else:
            y0 = h_px - 0.5 - margin_px - thick_px
            block_w, block_top = max(bar_px, label_px), y0 - gap_px - text_h_px

        def corner(side):
            if side == "right":
                x0 = w_px - 0.5 - margin_px - bar_px
                block_x0 = w_px - 0.5 - margin_px - block_w
                text_x = x0 - 2 * gap_px                 # beside: 标注在比例尺左边，右对齐
            else:
                x0 = -0.5 + margin_px
                block_x0 = x0
                text_x = x0 + bar_px + 2 * gap_px        # beside: 标注在比例尺右边，左对齐
            if not beside:
                text_x = min(max(x0 + bar_px / 2.0, -0.5 + margin_px + label_px / 2.0),
                             w_px - 0.5 - margin_px - label_px / 2.0)
            ys = slice(max(int(block_top), 0), h_px)
            xs = slice(max(int(block_x0), 0), min(int(block_x0 + block_w) + 1, w_px))
            region = normalized[0][ys, xs]
            return x0, text_x, float(region.mean()) if region.size else 0.0

        right, left_corner = corner("right"), corner("left")
        side = "right" if right[2] <= left_corner[2] + 0.02 else "left"
        x0, text_x, brightness = right if side == "right" else left_corner
        bar_axes = axes_list[0]
        bar_axes.add_patch(Rectangle((x0, y0), bar_px, thick_px, facecolor="white", edgecolor="none",
                                     linewidth=0, snap=False, gid="scalebar-%d" % i))
        if beside:
            bar_axes.text(text_x, y0 + thick_px / 2.0, label, ha="right" if side == "right" else "left",
                          va="center", fontsize=label_pt, color="white", gid="scalelabel-%d" % i)
        else:
            bar_axes.text(text_x, y0 - gap_px, label, ha="center", va="bottom", fontsize=label_pt,
                          color="white", gid="scalelabel-%d" % i)
        if brightness > 0.6:
            log.warn("样品 %r 的比例尺所在角落偏亮（平均显示亮度 %.2f），白色比例尺对比度有限"
                     % (sample["name"], brightness))
        embedded_w = panel_w
        log.add("样品 %d %r: 每幅图 %.3f x %.3f cm（原图 %d x %d 像素，宽高比偏差 %.4f%%）；嵌入位图 %d 像素宽"
                "（原图 %d，成品 300 dpi 为 %.0f）"
                % (i, sample["name"], panel_w / float(dpi) * 2.54, panel_h / float(dpi) * 2.54, w_px, h_px,
                   100 * aspect_err, embedded_w, w_px, panel_w / float(dpi) * 300))
        log.add("      视野宽 %.4g µm；比例尺 %s = %.4f 像素 = 图宽的 %.2f%%，画在第 1 列（%s）%s下角，"
                "无描边实心矩形，该角平均显示亮度 %.2f"
                % (w_px * sample["pixel_um"], label, bar_px, 100 * fraction, columns[0]["name"],
                   "右" if side == "right" else "左", brightness)
                + ("；图较矮，标注写在比例尺旁边" if beside else "；标注在比例尺上方"))
        info_samples.append({
            "name": sample["name"], "pixel_size_um": sample["pixel_um"], "bit_depth": sample["bits"],
            "channels": [{"name": c["name"], "display_min": c["low"], "display_max": c["high"]}
                         for c in columns]})

    # ---- 写文件
    os.makedirs(output_dir, exist_ok=True)
    figure.savefig(os.path.join(output_dir, "figure.svg"), format="svg", dpi=dpi, metadata={"Date": None})
    figure.savefig(os.path.join(output_dir, "figure.pdf"), format="pdf", dpi=dpi,
                   metadata={"CreationDate": None})
    for artist in downsampled:
        artist.set_interpolation("antialiased")
    figure.savefig(os.path.join(output_dir, "figure.png"), format="png", dpi=BASE_DPI)
    if downsampled:
        log.add("figure.png：有 %d 幅图在 300 dpi 下像素少于原图，缩小时用抗混叠平均（显示值上的线性平均）；"
                "SVG/PDF 里的位图不缩小，仍是逐像素最近邻" % len(downsampled))
    with open(os.path.join(output_dir, "figure_info.json"), "w", encoding="utf-8") as handle:
        json.dump({"samples": info_samples}, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    log.add("")
    log.add("== 5. 图注草稿（可直接改写进图注） ==")
    parts = ["%s（%s，显示范围 %d–%d）" % (c["name"], c["color_name"], c["low"], c["high"]) for c in columns]
    log.add("各通道灰度图为线性显示，同一通道在所有样品间使用相同的显示范围：" + "；".join(parts) + "。"
            + ("合成图中颜色按括号内所示相加。" if has_merge else "")
            + "比例尺：" + "，".join("%s %s" % (s["name"], self_used[s["name"]]) for s in samples)
            + "。像素尺寸：" + "，".join("%s %.4g µm" % (s["name"], s["pixel_um"]) for s in samples)
            + "；位深：" + "，".join("%s %d 位" % (s["name"], s["bits"]) for s in samples) + "。")
    write_result(input_dir, output_dir, case_path, "success", log)
    return info_samples


def write_result(input_dir, output_dir, case_path, status, log, message=None):
    """平台 Agent 模式下输入目录会带 case.json；此时顺手写出 result.json。没有就不写。"""
    path = case_path or find_file(input_dir, "case.json")
    if not path or not os.path.isfile(path):
        return
    try:
        with open(path, encoding="utf-8-sig") as handle:
            case = json.load(handle)
    except Exception:  # noqa: BLE001
        return
    result = {"case_id": case.get("case_id") or case.get("id"), "status": status}
    contract = case.get("output_contract")
    items = contract.items() if isinstance(contract, dict) else \
        [(c.get("name") or c.get("key") or c.get("field"), c) for c in contract or [] if isinstance(c, dict)]
    for key, value in items:
        if isinstance(value, dict):
            value = value.get("value") or value.get("path") or value.get("file")
        if key and isinstance(value, str) and key not in result:
            result[key] = value
    result["files"] = sorted(f for f in ("figure.svg", "figure.pdf", "figure.png", "figure_info.json")
                             if os.path.isfile(os.path.join(output_dir, f)))
    if message:
        result["message"] = message
    os.makedirs(output_dir, exist_ok=True)
    with open(os.path.join(output_dir, "result.json"), "w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
    if log is not None:
        log.add("已按 %s 写出 result.json" % os.path.basename(path))


def main(argv=None):
    parser = argparse.ArgumentParser(description="荧光显微组图与比例尺")
    parser.add_argument("input_dir", help="输入目录（含 figure.json 与各样品 TIFF）")
    parser.add_argument("output_dir", help="输出目录")
    parser.add_argument("--strict", action="store_true", help="两份元数据互相矛盾时报错退出，而不是采用内嵌 OME-XML")
    parser.add_argument("--case", default=None, help="平台 case.json 路径；给出时额外写 result.json")
    args = parser.parse_args(argv)
    log = Log()
    try:
        if not os.path.isdir(args.input_dir):
            raise InputError("输入目录不存在: %s" % args.input_dir)
        build(args.input_dir, args.output_dir, args.strict, args.case, log)
    except InputError as exc:
        sys.stderr.write("ERROR: %s\n" % exc)
        for name in ("figure.svg", "figure.pdf", "figure.png", "figure_info.json"):
            stale = os.path.join(args.output_dir, name)
            if os.path.isfile(stale):
                os.remove(stale)
        try:
            os.makedirs(args.output_dir, exist_ok=True)
            with open(os.path.join(args.output_dir, "figure_log.txt"), "w", encoding="utf-8") as handle:
                handle.write("\n".join(log.lines + ["", "未出图。原因: %s" % exc]) + "\n")
            write_result(args.input_dir, args.output_dir, args.case, "failed", None, str(exc))
        except OSError:
            pass
        return 2
    with open(os.path.join(args.output_dir, "figure_log.txt"), "w", encoding="utf-8") as handle:
        handle.write("\n".join(log.lines) + "\n")
        handle.write("\n== 提醒 ==\n" + ("\n".join("- " + w for w in log.warnings) if log.warnings else "无") + "\n")
    print("OK: 已写出 figure.svg, figure.pdf, figure.png, figure_info.json, figure_log.txt -> %s" % args.output_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
