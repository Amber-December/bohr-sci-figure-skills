#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立核对器：只看输出文件和原始输入，反查组图是否符合题面契约。

用法:
    python check_figure.py <输入目录> <输出目录> [--json 报告.json]

不 import make_figure.py，元数据解析、显示映射、伪彩、比例尺换算全部在这里另写一遍：
  * 从 figure.svg 按 id 取出每幅位图、比例尺、文字，量外框（pt）；
  * 把嵌入位图解码，逐像素与“原始 TIFF 按 figure_info.json 的范围线性映射”的结果比较；
  * 比例尺：外框宽 / 图像外框宽 x 原图像素宽 x 像素尺寸，与标注数值比较；并在 300 dpi PNG 上数白色像素复核。
全部通过退出码 0，否则 1。只依赖 numpy 与 Pillow。
"""
import argparse
import base64
import html
import io
import json
import math
import os
import re
import sys
import unicodedata
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image

SVG = "{http://www.w3.org/2000/svg}"
XLINK = "{http://www.w3.org/1999/xlink}href"
CHAR_EM = {" ": 0.318, "m": 0.974, "n": 0.634, "\u00b5": 0.636, ".": 0.318}   # DejaVu Sans 字宽（em）


class Report:
    def __init__(self):
        self.rows = []

    def add(self, code, ok, text):
        self.rows.append({"check": code, "ok": bool(ok), "detail": text})

    @property
    def passed(self):
        return all(r["ok"] for r in self.rows)


# ----------------------------------------------------------------------------- 真值（从输入独立解析）
def lower_keys(obj):
    if isinstance(obj, dict):
        return {str(k).lower(): lower_keys(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [lower_keys(v) for v in obj]
    return obj


def name_key(name):
    """通道名对应时忽略大小写和首尾空白（列标题仍以第一个样品的写法为准）。"""
    return str(name).strip().casefold()


def to_um(value, unit):
    unit = unicodedata.normalize("NFKC", html.unescape(unit or "\u00b5m")).strip().lower()
    unit = unit.replace("\u00b5", "u").replace("\u03bc", "u")
    if unit == "nm":
        return float(value) / 1000.0
    if unit == "um":
        return float(value)
    raise ValueError("unknown unit %r" % unit)


def xml_attr(tag_text, name):
    match = re.search(r'\b%s\s*=\s*"([^"]*)"' % name, tag_text)
    return html.unescape(match.group(1)) if match else None


def read_truth(input_dir):
    with open(os.path.join(input_dir, "figure.json"), encoding="utf-8-sig") as handle:
        config = lower_keys(json.load(handle))
    samples = []
    for entry in config["samples"]:
        path = os.path.join(input_dir, entry["file"])
        if not os.path.isfile(path):                      # 文件名大小写与 figure.json 不一致时
            path = next(os.path.join(input_dir, f) for f in sorted(os.listdir(input_dir))
                        if f.casefold() == entry["file"].casefold())
        image = Image.open(path)
        desc = image.tag_v2.get(270) or ""
        if isinstance(desc, bytes):
            desc = desc.decode("utf-8", "replace")
        if re.search(r"[^\x00-\x7f]", desc):
            try:
                desc = desc.encode("latin-1").decode("utf-8")
            except UnicodeError:
                pass
        pages = []
        for index in range(image.n_frames):
            image.seek(index)
            pages.append(np.array(image).astype(np.float64))
        pixels = re.search(r"<(?:\w+:)?Pixels\b[^>]*>", desc)
        if pixels:
            tag = pixels.group(0)
            pixel_um = to_um(xml_attr(tag, "PhysicalSizeX"), xml_attr(tag, "PhysicalSizeXUnit"))
            bits = int(xml_attr(tag, "SignificantBits") or 16)
            channels = [(xml_attr(t, "Name"), float(xml_attr(t, "EmissionWavelength")))
                        for t in re.findall(r"<(?:\w+:)?Channel\b[^>]*>", desc)]
            order = list(range(len(channels)))
            for t in re.findall(r"<(?:\w+:)?TiffData\b[^>]*>", desc):
                c, ifd = int(xml_attr(t, "FirstC") or 0), int(xml_attr(t, "IFD") or 0)
                if c < len(order):
                    order[c] = ifd
            source = "ome"
        else:
            stem = re.sub(r"\.ome$", "", re.sub(r"\.tiff?$", "", os.path.basename(path), flags=re.I), flags=re.I)
            with open(os.path.join(input_dir, stem + ".json"), encoding="utf-8-sig") as handle:
                meta = lower_keys(json.load(handle))
            pixel_um = to_um(meta["physicalsizex"], meta.get("physicalsizexunit"))
            bits = int(meta.get("significantbits", 16))
            channels = [(c["name"], float(c["emissionwavelength"])) for c in meta["channels"]]
            order = list(range(len(channels)))
            source = "json"
        by_name = {name_key(name): (wl, pages[order[idx]]) for idx, (name, wl) in enumerate(channels)}
        if not samples:
            first_names = [name for name, _ in channels]
        samples.append({"name": entry["name"], "pixel_um": pixel_um, "bits": bits, "by_name": by_name,
                        "shape": pages[0].shape, "source": source})
    first = samples[0]["by_name"]
    names = sorted(first_names, key=lambda n: first[name_key(n)][0])
    return {"width_cm": float(config["width_cm"]), "samples": samples, "channels": names,
            "wavelengths": [first[name_key(n)][0] for n in names]}


def merge_color(wavelength):
    if wavelength < 490:
        return (0, 0, 1)
    if wavelength < 560:
        return (0, 1, 0)
    if wavelength < 640:
        return (1, 0, 1)
    return (1, 1, 1)


# ----------------------------------------------------------------------------- SVG 几何
def parse_transform(text):
    matrix = np.eye(3)
    for name, args in re.findall(r"(matrix|translate|scale|rotate)\s*\(([^)]*)\)", text or ""):
        v = [float(x) for x in re.split(r"[\s,]+", args.strip()) if x]
        m = np.eye(3)
        if name == "matrix":
            m = np.array([[v[0], v[2], v[4]], [v[1], v[3], v[5]], [0, 0, 1]])
        elif name == "translate":
            m[0, 2], m[1, 2] = v[0], (v[1] if len(v) > 1 else 0.0)
        elif name == "scale":
            m[0, 0], m[1, 1] = v[0], (v[1] if len(v) > 1 else v[0])
        elif name == "rotate":
            a = math.radians(v[0])
            rot = np.array([[math.cos(a), -math.sin(a), 0], [math.sin(a), math.cos(a), 0], [0, 0, 1]])
            if len(v) == 3:
                t1, t2 = np.eye(3), np.eye(3)
                t1[0, 2], t1[1, 2], t2[0, 2], t2[1, 2] = v[1], v[2], -v[1], -v[2]
                rot = t1 @ rot @ t2
            m = rot
        matrix = matrix @ m
    return matrix


class Svg:
    def __init__(self, path):
        self.root = ET.parse(path).getroot()
        self.parent = {child: parent for parent in self.root.iter() for child in parent}
        self.width_pt = float(re.match(r"([\d.]+)", self.root.get("width")).group(1))
        self.height_pt = float(re.match(r"([\d.]+)", self.root.get("height")).group(1))
        self.unit = self.root.get("width")[len(re.match(r"([\d.]+)", self.root.get("width")).group(1)):]
        self.viewbox = [float(x) for x in self.root.get("viewBox").split()]
        self.by_id = {}
        for element in self.root.iter():
            if element.get("id"):
                self.by_id.setdefault(element.get("id"), []).append(element)

    def matrix(self, element):
        chain = []
        while element is not None:
            chain.append(parse_transform(element.get("transform")))
            element = self.parent.get(element)
        total = np.eye(3)
        for m in reversed(chain):
            total = total @ m
        return total

    def style(self, element):
        merged = {}
        chain = []
        while element is not None:
            chain.append(element)
            element = self.parent.get(element)
        for el in reversed(chain):
            for key in ("fill", "stroke", "stroke-width", "opacity", "font-size"):
                if el.get(key):
                    merged[key] = el.get(key)
            for part in (el.get("style") or "").split(";"):
                if ":" in part:
                    k, v = part.split(":", 1)
                    merged[k.strip()] = v.strip()
        return merged


def box_of(points):
    pts = np.array(points)
    return pts[:, 0].min(), pts[:, 1].min(), pts[:, 0].max(), pts[:, 1].max()


def image_geometry(svg, element):
    x, y = float(element.get("x", 0)), float(element.get("y", 0))
    w, h = float(element.get("width")), float(element.get("height"))
    m = svg.matrix(element)
    corners = [(m @ np.array([px, py, 1.0]))[:2] for px, py in ((x, y), (x + w, y), (x + w, y + h), (x, y + h))]
    data = element.get(XLINK).split(",", 1)[1]
    pixels = np.array(Image.open(io.BytesIO(base64.b64decode(data))).convert("RGBA"))
    return {"box": box_of(corners), "matrix": m, "local": (x, y, w, h), "pixels": pixels}


def sample_embedded(geo, shape):
    """在每个原图像素中心的位置（按“正放、不翻转”的假设）到嵌入位图里取最近的像素。"""
    rows, cols = shape
    x0, y0, x1, y1 = geo["box"]
    cc, rr = np.meshgrid(np.arange(cols), np.arange(rows))
    page = np.stack([x0 + (cc + 0.5) / cols * (x1 - x0), y0 + (rr + 0.5) / rows * (y1 - y0),
                     np.ones_like(cc, dtype=float)], axis=-1)
    local = page @ np.linalg.inv(geo["matrix"]).T
    lx, ly, lw, lh = geo["local"]
    eh, ew = geo["pixels"].shape[:2]
    u = np.clip(np.floor((local[..., 0] - lx) / lw * ew).astype(int), 0, ew - 1)
    v = np.clip(np.floor((local[..., 1] - ly) / lh * eh).astype(int), 0, eh - 1)
    return geo["pixels"][v, u].astype(np.float64)


def path_box(svg, group):
    """比例尺图元的可见外框（含描边）。支持 path 的 M/L/H/V/Z、rect、line。"""
    points, grow, butt = [], 0.0, False
    for element in group.iter():
        tag = element.tag.replace(SVG, "")
        m = svg.matrix(element)
        local = []
        if tag == "path":
            tokens = re.findall(r"[MLHVZmlhvz]|-?\d*\.?\d+(?:e-?\d+)?", element.get("d", ""))
            cmd, i, cur = None, 0, [0.0, 0.0]
            while i < len(tokens):
                if re.match(r"[A-Za-z]", tokens[i]):
                    cmd = tokens[i]
                    i += 1
                    continue
                if cmd in "ML":
                    cur = [float(tokens[i]), float(tokens[i + 1])]
                    i += 2
                elif cmd == "H":
                    cur = [float(tokens[i]), cur[1]]
                    i += 1
                elif cmd == "V":
                    cur = [cur[0], float(tokens[i])]
                    i += 1
                else:
                    raise ValueError("比例尺路径里有本核对器不认识的命令 %r" % cmd)
                local.append(tuple(cur))
        elif tag == "rect":
            x, y = float(element.get("x", 0)), float(element.get("y", 0))
            w, h = float(element.get("width")), float(element.get("height"))
            local = [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
        elif tag == "line":
            local = [(float(element.get("x1")), float(element.get("y1"))),
                     (float(element.get("x2")), float(element.get("y2")))]
        if not local:
            continue
        style = svg.style(element)
        stroke = style.get("stroke", "none")
        if stroke not in ("none", ""):
            width = float(re.match(r"[\d.]+", style.get("stroke-width", "1")).group(0))
            grow = max(grow, width / 2.0 * math.sqrt(abs(np.linalg.det(m[:2, :2]))))
            if style.get("stroke-linecap", "butt") == "butt" and tag in ("path", "line") and len(local) == 2:
                butt = True                       # 平头线段：描边只加粗，不加长
        points += [(m @ np.array([px, py, 1.0]))[:2] for px, py in local]
    if not points:
        return None, None
    x0, y0, x1, y1 = box_of(points)
    fill = None
    for element in group.iter():
        fill = svg.style(element).get("fill", fill)
    if butt and (x1 - x0) >= (y1 - y0):
        return (x0, y0 - grow, x1, y1 + grow), fill
    return (x0 - grow, y0 - grow, x1 + grow, y1 + grow), fill


def text_info(svg, group):
    texts = [el for el in group.iter() if el.tag == SVG + "text"]
    content = "".join("".join(el.itertext()) for el in texts)
    if not texts:
        return None
    el = texts[0]
    anchor = (svg.matrix(el) @ np.array([float(el.get("x", 0)), float(el.get("y", 0)), 1.0]))[:2]
    return {"text": content, "anchor": anchor, "size": font_size(svg, el), "style": svg.style(el)}


def font_size(svg, element):
    style = svg.style(element)
    for key in ("font", "font-size"):
        match = re.search(r"([\d.]+)\s*(px|pt)", style.get(key, ""))
        if match:
            return float(match.group(1))
    return None


def white_run(png, y, x_from, x_to):
    """在 PNG 第 y 行、[x_from, x_to) 范围内量一段纯白线条的长度（像素，可带小数）。

    纯白像素各算 1；两端各有一个抗锯齿的过渡像素，按它相对外侧相邻像素的亮度比例折算。
    """
    line = png[y].min(axis=1)
    x_from, x_to = max(x_from, 2), min(x_to, len(line) - 2)
    white = np.where(line[x_from:x_to] >= 254.0)[0]
    if white.size == 0:
        return 0.0
    middle = x_from + int(white[white.size // 2])
    a = b = middle
    while a - 1 >= 1 and line[a - 1] >= 254.0:
        a -= 1
    while b + 1 <= len(line) - 2 and line[b + 1] >= 254.0:
        b += 1
    total = float(b - a + 1)
    for edge, outer in ((a - 1, a - 2), (b + 1, b + 2)):
        base = line[outer]
        if base < 254.0:
            total += float(np.clip((line[edge] - base) / (255.0 - base), 0.0, 1.0))
    return total


def off_fraction(got, want, radius=1):
    """got 与 want（同形状，0–255）不相符的像素占比。

    “相符”= got 落在 want 的邻域取值范围内（上下各放宽 2 个灰阶）。邻域半径 radius 取
    “原图像素数 / 嵌入位图像素数”向上取整（嵌入位图不比原图小时为 1）。这样最近邻、双线性、
    抗混叠等任何正常的重采样都算相符，而换显示范围、加伽马、翻转、错通道会让大片像素不相符。
    """
    if want.ndim == 2:
        want, got = want[..., None], got[..., None]
    low, high = want, want
    for axis in (0, 1):                                   # 最小/最大值滤波可分离：先按行再按列
        size = want.shape[axis]
        pad = [(0, 0)] * 3
        pad[axis] = (radius, radius)
        lo_p, hi_p = np.pad(low, pad, mode="edge"), np.pad(high, pad, mode="edge")
        take = lambda arr, k: arr[k:k + size] if axis == 0 else arr[:, k:k + size]  # noqa: E731
        low = np.min([take(lo_p, k) for k in range(2 * radius + 1)], axis=0)
        high = np.max([take(hi_p, k) for k in range(2 * radius + 1)], axis=0)
    return float(np.mean(((got < low - 2.0) | (got > high + 2.0)).any(axis=-1)))


def inside(inner, outer, tol=0.01):
    return inner[0] >= outer[0] - tol and inner[1] >= outer[1] - tol and \
        inner[2] <= outer[2] + tol and inner[3] <= outer[3] + tol


# ----------------------------------------------------------------------------- 核对
def run_checks(input_dir, output_dir):
    rep = Report()
    truth = read_truth(input_dir)
    names, wls = truth["channels"], truth["wavelengths"]
    n_s, n_c = len(truth["samples"]), len(names)
    merge = n_c >= 2

    files = ["figure.svg", "figure.pdf", "figure.png", "figure_info.json"]
    missing = [f for f in files if not os.path.isfile(os.path.join(output_dir, f))
               or os.path.getsize(os.path.join(output_dir, f)) == 0]
    rep.add("G1 四个输出文件齐全", not missing, "缺: %s" % missing if missing else "svg/pdf/png/json 均存在且非空")
    if missing:
        return rep, truth

    # ---- figure_info.json
    with open(os.path.join(output_dir, "figure_info.json"), encoding="utf-8") as handle:
        info = json.load(handle)
    ok = isinstance(info, dict) and list(info.keys()) == ["samples"] and len(info["samples"]) == n_s
    ok = ok and all(sorted(s.keys()) == ["bit_depth", "channels", "name", "pixel_size_um"] and
                    all(sorted(c.keys()) == ["display_max", "display_min", "name"] for c in s["channels"])
                    for s in info["samples"])
    rep.add("G2 figure_info.json 结构", ok, "键名与层级与题面 6.5 一致" if ok else "结构不符")
    if not ok:
        return rep, truth
    got = [s["name"] for s in info["samples"]]
    rep.add("G2 samples 顺序同 figure.json", got == [s["name"] for s in truth["samples"]], str(got))
    bad = [(s["name"], s["pixel_size_um"], t["pixel_um"]) for s, t in zip(info["samples"], truth["samples"])
           if abs(s["pixel_size_um"] - t["pixel_um"]) > 1e-6 * t["pixel_um"]]
    rep.add("B6 pixel_size_um 换算", not bad,
            "；".join("%s=%.6g µm" % (s["name"], s["pixel_size_um"]) for s in info["samples"]) if not bad else str(bad))
    bad = [(s["name"], s["bit_depth"], t["bits"]) for s, t in zip(info["samples"], truth["samples"])
           if s["bit_depth"] != t["bits"]]
    rep.add("B7 bit_depth", not bad, str([s["bit_depth"] for s in info["samples"]]) if not bad else str(bad))
    bad = [s["name"] for s in info["samples"] if [c["name"] for c in s["channels"]] != names]
    rep.add("C1 channels 按发射波长升序", not bad, "%s (%s nm)" % (names, wls) if not bad else "不符: %s" % bad)
    if bad:
        return rep, truth
    ranges = []
    for k, name in enumerate(names):
        pairs = {(s["channels"][k]["display_min"], s["channels"][k]["display_max"]) for s in info["samples"]}
        rep.add("D2 同通道显示范围一致 [%s]" % name, len(pairs) == 1, str(sorted(pairs)))
        low, high = sorted(pairs)[0]
        ranges.append((low, high))
        pooled = np.concatenate([t["by_name"][name_key(name)][1].ravel() for t in truth["samples"]])
        median, p99 = float(np.median(pooled)), float(np.percentile(pooled, 99))
        rep.add("D3 范围覆盖主要信号 [%s]" % name, low <= median and high >= p99 and high > low,
                "min %g <= 中位数 %g；max %g >= 99 百分位 %g" % (low, median, high, p99))

    # ---- SVG
    svg = Svg(os.path.join(output_dir, "figure.svg"))
    width_cm = svg.width_pt / 72.0 * 2.54
    rep.add("C5 画布宽度", svg.unit == "pt" and abs(width_cm - truth["width_cm"]) < 0.01 and
            abs(svg.viewbox[2] - svg.width_pt) < 1e-3,
            "SVG 宽 %.4f cm（要求 %.1f），高 %.3f cm" % (width_cm, truth["width_cm"], svg.height_pt / 72 * 2.54))
    expected = ["img-%d-%d" % (i, k) for i in range(1, n_s + 1) for k in range(1, n_c + 1)]
    expected += ["name-%d" % i for i in range(1, n_s + 1)] + ["scalebar-%d" % i for i in range(1, n_s + 1)]
    expected += ["scalelabel-%d" % i for i in range(1, n_s + 1)] + ["chlabel-%d" % k for k in range(1, n_c + 1)]
    if merge:
        expected += ["merge-%d" % i for i in range(1, n_s + 1)] + ["chlabel-merge"]
    pattern = re.compile(r"^(img-|merge-|chlabel-|name-|scalebar-|scalelabel-)")
    present = {key: len(v) for key, v in svg.by_id.items() if pattern.match(key)}
    wrong = [e for e in expected if present.get(e) != 1] + [p for p in present if p not in expected]
    rep.add("F 必填 gid 各出现一次且无多余", not wrong,
            "%d 个 id 齐全%s" % (len(expected), "" if merge else "（单通道：无 merge / chlabel-merge）")
            if not wrong else "有问题的 id: %s" % wrong)
    if wrong:
        return rep, truth
    n_images = len(svg.root.findall(".//" + SVG + "image"))
    rep.add("每幅图一次 imshow", n_images == n_s * (n_c + (1 if merge else 0)), "SVG 里共 %d 个 <image>" % n_images)

    sizes = [(font_size(svg, el), "".join(el.itertext())) for el in svg.root.iter(SVG + "text")]
    bad = [s for s in sizes if s[0] is None or not 6.0 <= s[0] <= 8.0]
    glyph_paths = [k for k in svg.by_id if re.match(r"^(DejaVu|glyph)", k)]
    rep.add("C4 文字 6–8 pt 且保留为文字", not bad and not glyph_paths and len(sizes) == len(expected) - n_images - n_s,
            "%d 段 <text>，字号 %s pt" % (len(sizes), sorted({s[0] for s in sizes})) if not bad else "越界: %s" % bad)

    geo = {}
    for i, sample in enumerate(truth["samples"], 1):
        for k in list(range(1, n_c + 1)) + (["m"] if merge else []):
            key = "merge-%d" % i if k == "m" else "img-%d-%d" % (i, k)
            element = svg.by_id[key][0]
            if element.tag != SVG + "image":
                element = element.find(".//" + SVG + "image")
            geo[key] = image_geometry(svg, element)

    boxes = {k: g["box"] for k, g in geo.items()}
    out = [k for k, b in boxes.items() if not inside(b, (0, 0, svg.width_pt, svg.height_pt))]
    overlap = []
    keys = sorted(boxes)
    for a in range(len(keys)):
        for b in range(a + 1, len(keys)):
            p, q = boxes[keys[a]], boxes[keys[b]]
            if min(p[2], q[2]) - max(p[0], q[0]) > 0.01 and min(p[3], q[3]) - max(p[1], q[1]) > 0.01:
                overlap.append((keys[a], keys[b]))
    rep.add("C6 图不重叠、不出画布", not out and not overlap, "%d 幅图两两不相交，均在画布内" % len(keys)
            if not (out or overlap) else "出界 %s 重叠 %s" % (out, overlap))

    order_ok = True
    for i in range(1, n_s + 1):
        row = [boxes["img-%d-%d" % (i, k)] for k in range(1, n_c + 1)] + ([boxes["merge-%d" % i]] if merge else [])
        order_ok &= all(row[j][2] <= row[j + 1][0] + 0.01 for j in range(len(row) - 1))
        order_ok &= all(abs(r[1] - row[0][1]) < 0.01 for r in row)
        if i > 1:
            order_ok &= boxes["img-%d-1" % (i - 1)][3] <= row[0][1] + 0.01
    for k in range(1, n_c + 1):
        centers = [(boxes["img-%d-%d" % (i, k)][0] + boxes["img-%d-%d" % (i, k)][2]) / 2 for i in range(1, n_s + 1)]
        order_ok &= max(centers) - min(centers) < 0.6
    rep.add("C1 行列顺序", order_ok, "行自上而下按样品顺序，列自左而右按波长，Merge 在末列" if order_ok else "顺序不符")

    worst_aspect, worst_res, worst_gray, worst_merge, off_gray, off_merge = 0.0, None, 0.0, 0.0, 0.0, 0.0
    res_ok, alpha_ok, gray_ok = True, True, True
    for i, sample in enumerate(truth["samples"], 1):
        rows, cols = sample["shape"]
        norms = []
        for k, name in enumerate(names, 1):
            g = geo["img-%d-%d" % (i, k)]
            x0, y0, x1, y1 = g["box"]
            worst_aspect = max(worst_aspect, abs(((x1 - x0) / (y1 - y0)) / (cols / float(rows)) - 1.0))
            need = min(cols, (x1 - x0) / 72.0 * 300.0)
            have = g["pixels"].shape[1]
            res_ok &= have >= need - 1e-6
            if worst_res is None or have / need < worst_res[0] / worst_res[1]:
                worst_res = (have, need)
            low, high = ranges[k - 1]
            norm = np.clip((sample["by_name"][name_key(name)][1] - low) / float(high - low), 0, 1)
            norms.append(norm)
            got_px = sample_embedded(g, (rows, cols))
            gray_ok &= bool(np.all(got_px[..., 0] == got_px[..., 1]) and np.all(got_px[..., 1] == got_px[..., 2]))
            alpha_ok &= bool(np.all(got_px[..., 3] == 255))
            worst_gray = max(worst_gray, float(np.abs(got_px[..., 0] - norm * 255.0).max()))
            off_gray = max(off_gray, off_fraction(got_px[..., 0], norm * 255.0, max(1, int(math.ceil(cols / float(have))))))
        if merge:
            g = geo["merge-%d" % i]
            x0, y0, x1, y1 = g["box"]
            worst_aspect = max(worst_aspect, abs(((x1 - x0) / (y1 - y0)) / (cols / float(rows)) - 1.0))
            res_ok &= g["pixels"].shape[1] >= min(cols, (x1 - x0) / 72.0 * 300.0) - 1e-6
            rgb = np.zeros((rows, cols, 3))
            for norm, wl in zip(norms, wls):
                for c, on in enumerate(merge_color(wl)):
                    rgb[..., c] += norm * on
            got_px = sample_embedded(g, (rows, cols))
            alpha_ok &= bool(np.all(got_px[..., 3] == 255))
            worst_merge = max(worst_merge, float(np.abs(got_px[..., :3] - np.clip(rgb, 0, 1) * 255.0).max()))
            off_merge = max(off_merge, off_fraction(got_px[..., :3], np.clip(rgb, 0, 1) * 255.0, max(1, int(math.ceil(cols / float(g["pixels"].shape[1]))))))
    rep.add("C7 宽高比（<1%）", worst_aspect < 0.01, "最大偏差 %.4f%%" % (100 * worst_aspect))
    rep.add("C8 嵌入位图分辨率", res_ok, "最紧的一幅：嵌入 %d 像素宽，需要 >= %.1f" % worst_res)
    rep.add("D1 灰度图 = 原始数据按记录范围线性映射（也排除翻转/旋转/裁剪）",
            gray_ok and alpha_ok and off_gray <= 0.005,
            "不相符像素占比最大 %.3f%%（允许 0.5%%，已容许各种重采样）；逐像素最大偏差 %.2f / 255；R=G=B %s；不透明 %s"
            % (100 * off_gray, worst_gray, gray_ok, alpha_ok))
    if merge:
        colors = "，".join("%s(%g nm)->%s" % (n, w, merge_color(w)) for n, w in zip(names, wls))
        rep.add("D4 合成图 = 各通道按波段颜色相加", off_merge <= 0.005,
                "不相符像素占比最大 %.3f%%（允许 0.5%%）；逐像素最大偏差 %.2f / 255；%s" % (100 * off_merge, worst_merge, colors))

    # ---- 文字
    scale = 300.0 / 72.0
    png_gray = np.array(Image.open(os.path.join(output_dir, "figure.png")).convert("L")).astype(np.float64)
    first_row_top = min(b[1] for b in boxes.values())
    for k in list(range(1, n_c + 1)) + (["merge"] if merge else []):
        key = "chlabel-%s" % k
        t = text_info(svg, svg.by_id[key][0])
        col_box = boxes["merge-1"] if k == "merge" else boxes["img-1-%d" % k]
        want = "Merge" if k == "merge" else names[k - 1]
        ok = t is not None and t["text"] == want and col_box[0] <= t["anchor"][0] <= col_box[2] \
            and t["anchor"][1] <= first_row_top + 0.01
        rep.add("C3 列标题 %s" % key, ok, "%r，位于该列正上方" % (t["text"] if t else None))
    # 行标签：文字内容看 SVG；位置用“SVG 锚点 + PNG 墨迹”一起核对。
    # 每个标签占的纵向区间：竖排时以本行图的中线为中心、一端在锚点；横排时是锚点基线上下一个字高。
    spans, label_ok = [], True
    for i, sample in enumerate(truth["samples"], 1):
        t = text_info(svg, svg.by_id["name-%d" % i][0])
        row = boxes["img-%d-1" % i]
        if t is None or t["text"] != sample["name"]:
            rep.add("C3 行标签 name-%d" % i, False, "文字不符: %r" % (t["text"] if t else None))
            label_ok = False
            continue
        m = svg.matrix([el for el in svg.by_id["name-%d" % i][0].iter() if el.tag == SVG + "text"][0])
        vertical = abs(m[0, 0]) < 0.5
        if vertical:
            middle = (row[1] + row[3]) / 2.0
            half = abs(t["anchor"][1] - middle)
            span = (middle - half, middle + half)
        else:
            span = (t["anchor"][1] - 0.80 * t["size"], t["anchor"][1] + 0.26 * t["size"])
        spans.append((span, vertical, t, row))
    if label_ok:
        band = png_gray[:, :max(int(min(b[0] for b in boxes.values()) * scale) - 1, 1)]
        first_top_px = min(b[1] for b in boxes.values()) * scale
        ink = np.where((band < 128).any(axis=1))[0]
        ink = ink[ink > first_top_px - 3 * scale]            # 列标题那一段不算
        covered = np.zeros(len(ink), dtype=bool)
        for i, (span, vertical, t, row) in enumerate(spans, 1):
            lo, hi = span[0] * scale - 3, span[1] * scale + 3
            mine = ink[(ink >= lo) & (ink <= hi)]
            covered |= (ink >= lo) & (ink <= hi)
            centre_ok = row[1] - 0.5 <= (span[0] + span[1]) / 2.0 <= row[3] + 0.5
            apart = i == 1 or span[0] >= spans[i - 2][0][1] - 0.2
            in_canvas = span[0] >= -0.2 and span[1] <= svg.height_pt + 0.2
            rep.add("C3 行标签 name-%d" % i, mine.size > 0 and centre_ok and apart and in_canvas and t["anchor"][0] < row[0] + 0.5,
                    "%r，%s排，在本行图左侧并对准本行；占纵向 %.1f–%.1f pt（本行图 %.1f–%.1f pt），与上一行标签不相碰"
                    % (t["text"], "竖" if vertical else "横", span[0], span[1], row[1], row[3]))
        rep.add("C3 行标签墨迹都落在各自区间内", bool(covered.all()),
                "左边栏有墨迹的 %d 行像素全部落在上述区间内" % len(ink) if covered.all()
                else "有 %d 行墨迹在区间外（标签比估计的长或位置不对）" % int((~covered).sum()))

    # ---- 比例尺
    png = np.array(Image.open(os.path.join(output_dir, "figure.png")).convert("RGB")).astype(np.float64)
    png_info = Image.open(os.path.join(output_dir, "figure.png"))
    dpi = png_info.info.get("dpi", (0, 0))
    rep.add("G1 figure.png 为 300 dpi", abs(dpi[0] - 300) < 0.5 and abs(png.shape[1] - svg.width_pt / 72 * 300) <= 1.0
            and abs(png.shape[0] - svg.height_pt / 72 * 300) <= 1.0,
            "%d x %d 像素，dpi 标记 %.1f；按画布应为 %.1f x %.1f"
            % (png.shape[1], png.shape[0], dpi[0], svg.width_pt / 72 * 300, svg.height_pt / 72 * 300))
    scale = 300.0 / 72.0
    for i, sample in enumerate(truth["samples"], 1):
        rows, cols = sample["shape"]
        bar, fill = path_box(svg, svg.by_id["scalebar-%d" % i][0])
        label = text_info(svg, svg.by_id["scalelabel-%d" % i][0])
        if bar is None or label is None:
            rep.add("E1 样品 %d 有比例尺和标注" % i, False, "缺图元")
            continue
        homes = [k for k, b in boxes.items() if (k.startswith("img-%d-" % i) or k == "merge-%d" % i) and inside(bar, b)]
        rep.add("E2 比例尺在本样品某幅图内 [%d]" % i, len(homes) == 1, "所在图: %s" % homes)
        if not homes:
            continue
        home = boxes[homes[0]]
        match = re.match(r"^(\d+(?:\.\d+)?) (\u00b5m|nm)$", label["text"])
        rep.add("E6 标注写法 [%d]" % i, bool(match), repr(label["text"]))
        if not match:
            continue
        value_um = float(match.group(1)) * (1.0 if match.group(2) == "\u00b5m" else 1e-3)
        mant = value_um / 10 ** math.floor(math.log10(value_um) + 1e-9)
        rep.add("E3 取值 1/2/5×10^n [%d]" % i, min(abs(mant - m) for m in (1, 2, 5)) < 1e-6
                and float(match.group(1)) == int(float(match.group(1))), "%s -> %g µm" % (label["text"], value_um))
        fraction = (bar[2] - bar[0]) / (home[2] - home[0])
        rep.add("E4 占图宽 8%%–40%% [%d]" % i, 0.08 <= fraction <= 0.40, "%.2f%%" % (100 * fraction))
        measured = fraction * cols * sample["pixel_um"]
        err = measured / value_um - 1.0
        rep.add("E5 SVG 可见长度与标注相差 <1%% [%d]" % i, abs(err) < 0.01,
                "量得 %.4f µm，标注 %g µm，偏差 %+.3f%%（像素尺寸 %.6g µm，原图宽 %d）"
                % (measured, value_um, 100 * err, sample["pixel_um"], cols))
        # 标注落在图内（按 DejaVu Sans 字宽估算）
        width = sum(CHAR_EM.get(ch, 0.636) for ch in label["text"]) * label["size"]
        anchor = label["style"].get("text-anchor", "start")
        left = label["anchor"][0] - (width / 2 if anchor == "middle" else width if anchor == "end" else 0)
        descent = 0.24 if "\u00b5" in label["text"] else 0.0
        text_box = (left, label["anchor"][1] - 0.76 * label["size"], left + width, label["anchor"][1] + descent * label["size"])
        apart = text_box[3] <= bar[1] + 0.3 or text_box[2] <= bar[0] + 0.3 or text_box[0] >= bar[2] - 0.3
        rep.add("E2 标注在同一幅图内且不压比例尺 [%d]" % i, inside(text_box, home, 0.5) and apart,
                "标注估算外框 x %.1f–%.1f, y %.1f–%.1f pt；图 x %.1f–%.1f, y %.1f–%.1f pt"
                % (text_box[0], text_box[2], text_box[1], text_box[3], home[0], home[2], home[1], home[3]))
        # PNG 复核：沿比例尺中线累加“白色覆盖度”
        y_mid = int(round((bar[1] + bar[3]) / 2 * scale - 0.5))
        coverage = white_run(png, y_mid, int(bar[0] * scale) - 4, int(math.ceil(bar[2] * scale)) + 4)
        png_um = coverage / ((home[2] - home[0]) * scale) * cols * sample["pixel_um"]
        rep.add("E5 PNG 上数白色像素复核（<1%%）[%d]" % i, abs(png_um / value_um - 1) < 0.01,
                "%.2f 个像素 -> %.4f µm，偏差 %+.3f%%" % (coverage, png_um, 100 * (png_um / value_um - 1)))

    # ---- PNG 与 PDF
    worst_png = 0.0
    for i, sample in enumerate(truth["samples"], 1):
        rows, cols = sample["shape"]
        for k, name in enumerate(names, 1):
            if k == 1:
                continue                      # 第 1 列上有比例尺，留给上面的专项检查
            x0, y0, x1, y1 = [int(round(v * scale)) for v in boxes["img-%d-%d" % (i, k)]]
            low, high = ranges[k - 1]
            want = np.clip((sample["by_name"][name_key(name)][1] - low) / float(high - low), 0, 1) * 255.0
            # 把“应有的显示图”按面积平均缩放到 PNG 里这幅图的像素数，再与 PNG 比（去掉最外一圈像素）
            small = np.array(Image.fromarray(want.astype(np.float32), mode="F").resize(
                (x1 - x0, y1 - y0), Image.BOX if (x1 - x0) < cols else Image.NEAREST))
            crop = png[y0:y1, x0:x1, 0]
            worst_png = max(worst_png, float(np.mean(np.abs(crop[1:-1, 1:-1] - small[1:-1, 1:-1]))))
    if n_c > 1:
        rep.add("figure.png 与 SVG 内容一致", worst_png < 4.0,
                "各灰度图与按面积平均缩放后的应有显示图相比，平均偏差最大 %.2f / 255" % worst_png)
    with open(os.path.join(output_dir, "figure.pdf"), "rb") as handle:
        pdf = handle.read()
    n_pdf_images = len(re.findall(rb"/Subtype\s*/Image", pdf))
    has_font = b"/FontFile2" in pdf or b"/Type /Font" in pdf
    box = re.search(rb"/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)", pdf)
    pdf_w = float(box.group(1)) if box else 0.0
    rep.add("G3 figure.pdf：位图保留、文字为字体、宽度一致", pdf.startswith(b"%PDF") and n_pdf_images >= n_images
            and has_font and abs(pdf_w - svg.width_pt) < 0.5,
            "%d 个位图对象，含字体 %s，页宽 %.2f pt" % (n_pdf_images, has_font, pdf_w))
    return rep, truth


def main(argv=None):
    parser = argparse.ArgumentParser(description="荧光显微组图契约核对")
    parser.add_argument("input_dir")
    parser.add_argument("output_dir")
    parser.add_argument("--json", default=None, help="把核对结果另存为 JSON")
    args = parser.parse_args(argv)
    try:
        rep, _ = run_checks(args.input_dir, args.output_dir)
    except Exception as exc:  # noqa: BLE001
        print("核对器无法完成: %s: %s" % (type(exc).__name__, exc))
        return 1
    for row in rep.rows:
        print("%s  %s  —  %s" % ("PASS" if row["ok"] else "FAIL", row["check"], row["detail"]))
    failed = [r for r in rep.rows if not r["ok"]]
    print("\n合计 %d 项，通过 %d 项，未通过 %d 项" % (len(rep.rows), len(rep.rows) - len(failed), len(failed)))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump({"passed": rep.passed, "checks": rep.rows}, handle, ensure_ascii=False, indent=2)
    return 0 if rep.passed else 1


if __name__ == "__main__":
    sys.exit(main())
