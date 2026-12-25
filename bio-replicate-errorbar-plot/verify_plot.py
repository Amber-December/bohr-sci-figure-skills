#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Independent check of make_plot.py output, read back from the files.

Usage:
    python verify_plot.py <raw.csv> <design.json> <output_dir> [--json report.json]

It does not import make_plot.py. Expected numbers are recomputed from the raw
table with pandas/scipy (groupby, gmean, sem, t.interval), and the drawn
numbers are measured from figure.svg the way a reader with a ruler would:
tick labels -> axis calibration -> y value of every tagged element.

Prints one line per check. FAIL = a requirement of the task statement is not
met (exit code 1). NOTE = stricter house rule not met (does not change the
exit code). Pair lines may be one polyline per unit or one segment per unit
and adjacent pair of groups; markers may be <use> references or outlines.
Text extents are estimated from font metrics, so the overlap check is an
approximation (it is run with Arial-like and with DejaVu Sans metrics).
"""
import json
import math
import os
import re
import struct
import sys
import xml.etree.ElementTree as ET

import numpy as np
import pandas as pd
from scipy import stats as st

SVG = "{http://www.w3.org/2000/svg}"
XLINK = "{http://www.w3.org/1999/xlink}"
NA_TOKENS = ["", "NA", "na", "nan", "NaN", "NAN", "N/A", "n/a", "#N/A", "null", "NULL",
             "None", "none", "ND", "nd", "-", "--", "."]


# ----------------------------------------------------------------------------
# expected values (pandas / scipy)
# ----------------------------------------------------------------------------
def expected(raw_path, design):
    cols = design["columns"]
    df = pd.read_csv(raw_path, dtype=str, keep_default_na=False, encoding="utf-8-sig",
                     skip_blank_lines=True)
    df.columns = [str(c).strip() for c in df.columns]
    gcol, ucol, vcol = cols["group"].strip(), cols["unit"].strip(), cols["value"].strip()
    d = pd.DataFrame({
        "g": df[gcol].str.strip(),
        "u": df[ucol].str.strip(),
        "v": pd.to_numeric(df[vcol].str.strip().replace(NA_TOKENS, np.nan), errors="coerce"),
    })
    groups = [g.strip() for g in design["groups"]]
    d = d[d["g"].isin(groups) & ~d["u"].isin(NA_TOKENS)]
    d = d[np.isfinite(d["v"])]
    log = design.get("scale", "linear") == "log"
    if log:
        d = d[d["v"] > 0]
    paired = bool(design.get("paired", False))

    if log:
        per_unit = d.groupby(["g", "u"], sort=False)["v"].agg(lambda x: st.gmean(x.to_numpy()))
    else:
        per_unit = d.groupby(["g", "u"], sort=False)["v"].mean()
    per_unit = per_unit.reset_index()
    if paired:
        wide = per_unit.pivot(index="u", columns="g", values="v").reindex(columns=groups)
        wide = wide.dropna(axis=0, how="any")
        unit_vals = {g: wide[g].to_numpy(dtype=float) for g in groups}
        pair_ids = list(wide.index)
        pair_matrix = wide.to_numpy(dtype=float)
    else:
        unit_vals = {g: per_unit.loc[per_unit["g"] == g, "v"].to_numpy(dtype=float) for g in groups}
        pair_ids, pair_matrix = [], None

    out = {}
    eb = design["error_bar"]
    for g in groups:
        x = unit_vals[g]
        n = len(x)
        y = np.log10(x) if log else x
        centre = lo = hi = None
        if n >= 1:
            centre = float(st.gmean(x)) if log else float(np.mean(x))
        if n >= 2:
            m = float(np.mean(y))
            if eb == "SD":
                h = float(st.tstd(y))
                a, b = m - h, m + h
            elif eb == "SEM":
                h = float(st.sem(y, ddof=1))
                a, b = m - h, m + h
            else:
                a, b = st.t.interval(0.95, n - 1, loc=m, scale=st.sem(y, ddof=1))
            lo, hi = (10 ** a, 10 ** b) if log else (a, b)
        out[g] = {"n": n, "units": np.sort(x), "centre": centre, "lo": lo, "hi": hi}
    return groups, out, pair_ids, pair_matrix


# ----------------------------------------------------------------------------
# reading the SVG
# ----------------------------------------------------------------------------
def style_dict(el):
    out = {}
    for part in (el.get("style") or "").split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def font_of(st_):
    fam, size = st_.get("font-family"), st_.get("font-size")
    if "font" in st_ and (fam is None or size is None):
        m = re.search(r"([\d.]+)px\s+(.*)$", st_["font"])
        if m:
            size = size or m.group(1) + "px"
            fam = fam or m.group(2)
    size = float(re.sub(r"[^\d.]", "", size)) if size else None
    fams = [f.strip().strip("'\"") for f in fam.split(",")] if fam else []
    return fams, size


def parse_transform(tr):
    """-> (tx, ty, angle_deg) for translate()/rotate() chains written by matplotlib."""
    tx = ty = ang = 0.0
    for name, args in re.findall(r"(\w+)\(([^)]*)\)", tr or ""):
        a = [float(v) for v in re.split(r"[ ,]+", args.strip()) if v]
        if name == "translate":
            tx += a[0]
            ty += a[1] if len(a) > 1 else 0.0
        elif name == "rotate":
            ang = a[0]
    return tx, ty, ang


class TextItem(object):
    def __init__(self, s, x, y, angle, size, fams, anchor, sub_sizes, parent_id):
        self.s, self.x, self.y, self.angle = s, x, y, angle
        self.size, self.fams, self.anchor = size, fams, anchor
        self.sub_sizes, self.parent_id = sub_sizes, parent_id


def collect_texts(root):
    """Every <text>, with position, rotation, font; tspans are joined and
    smaller tspans are recorded as superscripts."""
    parent = {c: p for p in root.iter() for c in p}
    items = []
    for t in root.iter(SVG + "text"):
        stl = style_dict(t)
        fams, size = font_of(stl)
        anchor = stl.get("text-anchor", "start")
        x = float(t.get("x") or 0)
        y = float(t.get("y") or 0)
        tx, ty, ang = parse_transform(t.get("transform"))
        # matplotlib >= 3.9: x/y + rotate(a x y); older: translate(x y) rotate(a)
        px, py = x + tx, y + ty
        p = parent.get(t)
        pid = None
        while p is not None:
            if p.tag == SVG + "g" and p.get("transform"):
                gx, gy, gang = parse_transform(p.get("transform"))
                px, py = px + gx, py + gy
                ang = ang or gang
            if pid is None and p.get("id"):
                pid = p.get("id")
            p = parent.get(p)
        spans = list(t.iter(SVG + "tspan"))
        sub = []
        if spans:
            sizes, fam_all = [], []
            for sp in spans:
                f2, s2 = font_of(style_dict(sp))
                sizes.append(s2)
                fam_all += f2
            size = max(s for s in sizes if s)
            base = "".join((sp.text or "") for sp, s in zip(spans, sizes) if s and s >= size - 1e-6)
            sup = "".join((sp.text or "") for sp, s in zip(spans, sizes) if s and s < size - 1e-6)
            sub = [s for s in sizes if s and s < size - 1e-6]
            s = base + ("^" + sup if sup else "")
            fams = fams or sorted(set(fam_all))
        else:
            s = "".join(t.itertext())
        items.append(TextItem(s, px, py, ang, size, fams, anchor, sub, pid))
    return items


def path_points(d):
    nums = re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", d or "")
    v = [float(n) for n in nums]
    return list(zip(v[0::2], v[1::2]))


def tick_value(label):
    s = label.replace("\u2212", "-").replace(",", "").strip()
    m = re.match(r"^10\^(-?\d+)$", s)
    if m:
        return 10.0 ** int(m.group(1))
    m = re.match(r"^(\d+(?:\.\d+)?)\s*[\u00d7x*]\s*10\^(-?\d+)$", s)
    if m:
        return float(m.group(1)) * 10.0 ** int(m.group(2))
    try:
        return float(s)
    except ValueError:
        return None


def read_svg(path):
    root = ET.parse(path).getroot()
    info = {}
    def to_pt(v):
        m = re.match(r"([\d.]+)\s*(pt|px|in|cm|mm)?", v)
        f = {"pt": 1.0, None: 1.0, "px": 0.75, "in": 72.0, "cm": 72 / 2.54, "mm": 7.2 / 2.54}
        return float(m.group(1)) * f[m.group(2)]
    info["w_pt"], info["h_pt"] = to_pt(root.get("width")), to_pt(root.get("height"))
    byid = {el.get("id"): el for el in root.iter() if el.get("id")}
    parent = {c: p for p in root.iter() for c in p}
    info["texts"] = collect_texts(root)

    # axes rectangle = the path of axes background (patch_2)
    ax_patch = byid.get("patch_2")
    pts = path_points(ax_patch.find(SVG + "path").get("d"))
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    info["axes"] = (min(xs), min(ys), max(xs), max(ys))

    def ticks(prefix, coord):
        out = []
        for el in root.iter(SVG + "g"):
            if (el.get("id") or "").startswith(prefix):
                use = next(iter(el.iter(SVG + "use")), None)
                pos = float(use.get(coord)) if use is not None else None
                labels = [it for te in el.iter(SVG + "text") for it in info["texts_by_el"].get(te, [])]
                out.append((pos, labels))
        return out

    # map <text> element -> TextItem (same order as collect_texts)
    info["texts_by_el"] = {}
    for te, it in zip(root.iter(SVG + "text"), info["texts"]):
        info["texts_by_el"].setdefault(te, []).append(it)
    info["xticks"] = ticks("xtick_", "x")
    info["yticks"] = ticks("ytick_", "y")

    def tagged(prefix):
        out = []
        for el in root.iter(SVG + "g"):
            gid = el.get("id") or ""
            if gid.startswith(prefix):
                uses = [(float(u.get("x")), float(u.get("y"))) for u in el.iter(SVG + "use")]
                paths = [path_points(p.get("d")) for p in el.iter(SVG + "path")
                         if parent.get(p) is not None and parent[p].tag != SVG + "defs"]
                paths = [p for p in paths if p]
                radius = None
                if prefix == "pts" and not uses:
                    # marker written as an absolute outline instead of <use>: centre of its box
                    for p in paths:
                        xs_, ys_ = [q[0] for q in p], [q[1] for q in p]
                        uses.append(((min(xs_) + max(xs_)) / 2.0, (min(ys_) + max(ys_)) / 2.0))
                        radius = (max(xs_) - min(xs_)) / 2.0
                out.append({"id": gid, "uses": uses, "paths": paths, "radius": radius})
        return out
    for pre in ("pts", "mean", "err", "pair"):
        info[pre] = tagged(pre)
    # marker radius from the scatter marker path
    rad = 0.0
    for el in info["pts"][:1]:
        if el.get("radius"):
            rad = el["radius"]
            break
        g = byid[el["id"]]
        for p in g.iter(SVG + "path"):
            pp = path_points(p.get("d"))
            if pp:
                rad = max(max(abs(a), abs(b)) for a, b in pp)
    info["marker_r"] = rad
    return info


def read_png(path):
    with open(path, "rb") as fh:
        data = fh.read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    w, h = struct.unpack(">II", data[16:24])
    i, dpi = 8, None
    while i < len(data):
        ln, typ = struct.unpack(">I4s", data[i:i + 8])
        if typ == b"pHYs":
            px, py, unit = struct.unpack(">IIB", data[i + 8:i + 17])
            dpi = (px * 0.0254, py * 0.0254) if unit == 1 else None
            break
        if typ == b"IDAT":
            break
        i += 12 + ln
    return w, h, dpi


# ----------------------------------------------------------------------------
# text extents (estimate)
# ----------------------------------------------------------------------------
def text_boxes(texts, family):
    """Axis-aligned boxes (svg coords) using font metrics of `family`."""
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib.textpath import TextPath
    from matplotlib.font_manager import FontProperties
    boxes = []
    for t in texts:
        if not t.s.strip():
            continue
        fp = FontProperties(family=family, size=t.size)
        base = t.s.split("^")[0]
        w = TextPath((0, 0), base, prop=fp).get_extents().x1
        if "^" in t.s:
            w += TextPath((0, 0), t.s.split("^")[1],
                          prop=FontProperties(family=family, size=t.size * 0.7)).get_extents().x1 + 1
        asc, desc = 0.74 * t.size, 0.21 * t.size
        if "^" in t.s:
            asc += 0.25 * t.size
        x0 = {"start": 0.0, "middle": -w / 2.0, "end": -w}[t.anchor]
        a = math.radians(-t.angle)   # svg rotate(-90) = counter-clockwise on screen
        corners = [(x0, -asc), (x0 + w, -asc), (x0 + w, desc), (x0, desc)]
        rot = [(t.x + cx * math.cos(a) + cy * math.sin(a), t.y - cx * math.sin(a) + cy * math.cos(a))
               for cx, cy in corners]
        xs, ys = [p[0] for p in rot], [p[1] for p in rot]
        boxes.append((t.s, min(xs), min(ys), max(xs), max(ys)))
    return boxes


# ----------------------------------------------------------------------------
# checks
# ----------------------------------------------------------------------------
class Report(object):
    def __init__(self):
        self.rows = []

    def add(self, name, ok, detail="", advisory=False):
        """advisory=True: stricter than the task statement; reported as NOTE, never as FAIL."""
        self.rows.append({"check": name, "ok": bool(ok), "detail": detail, "advisory": advisory})

    @property
    def failed(self):
        return [r for r in self.rows if not r["ok"] and not r["advisory"]]

    @property
    def notes(self):
        return [r for r in self.rows if not r["ok"] and r["advisory"]]


def verify(raw_path, design_path, out_dir):
    R = Report()
    with open(design_path, encoding="utf-8-sig") as fh:
        design = json.load(fh)
    groups, exp, pair_ids, pair_matrix = expected(raw_path, design)
    log = design.get("scale", "linear") == "log"
    paired = bool(design.get("paired", False))
    k = len(groups)

    # ---- files ------------------------------------------------------------------
    files = sorted(os.listdir(out_dir))
    R.add("three output files, nothing else", files == ["caption.txt", "figure.png", "figure.svg"],
          ", ".join(files), advisory=True)
    for f in ("figure.svg", "figure.png", "caption.txt"):
        if not os.path.isfile(os.path.join(out_dir, f)) or os.path.getsize(os.path.join(out_dir, f)) == 0:
            R.add("file %s present" % f, False)
            return R, design
    S = read_svg(os.path.join(out_dir, "figure.svg"))
    w_cm, h_cm = S["w_pt"] / 72 * 2.54, S["h_pt"] / 72 * 2.54
    R.add("svg width = width_cm +-0.05", abs(w_cm - float(design["width_cm"])) <= 0.05,
          "%.3f cm vs %s" % (w_cm, design["width_cm"]))
    R.add("svg height <= 8 cm", h_cm <= 8.0 + 1e-3, "%.3f cm" % h_cm)
    png = read_png(os.path.join(out_dir, "figure.png"))
    R.add("png is 600 dpi", png is not None and png[2] is not None and
          all(abs(v - 600) < 1 for v in png[2]), str(png))
    if png:
        R.add("png pixel width matches width_cm at 600 dpi",
              abs(png[0] / 600 * 2.54 - float(design["width_cm"])) <= 0.05 and png[1] / 600 * 2.54 <= 8.0 + 0.01,
              "%dx%d px" % (png[0], png[1]))

    # ---- text: font, size, labels ---------------------------------------------------
    texts = [t for t in S["texts"] if t.s.strip()]
    raw_svg = open(os.path.join(out_dir, "figure.svg"), encoding="utf-8").read()
    R.add("text kept as text (svg.fonttype none)", len(texts) > 0 and "<text" in raw_svg)
    bad_font = [t.s for t in texts if not t.fams or t.fams[0] != "Arial"]
    R.add("font family Arial on every text", not bad_font, repr(bad_font[:5]))
    sizes = sorted(set(round(t.size, 2) for t in texts))
    R.add("all text 6-8 pt", all(6 <= s <= 8 for s in sizes), "sizes %r" % sizes)

    xt = sorted([(p, labs) for p, labs in S["xticks"] if p is not None], key=lambda a: a[0])
    def name_of(labs):
        lines = [t.s.strip() for t in labs if not re.fullmatch(r"n\s*=\s*\d+", t.s.strip())]
        return lines
    xlines = [name_of(labs) for _, labs in xt]
    xlabels = [ln[0] if ln else "" for ln in xlines]
    joined = [" ".join(ln) for ln in xlines]
    squeezed = ["".join(ln) for ln in xlines]
    same = len(xlines) == k and all(g in (a, b, c) for g, a, b, c in zip(groups, xlabels, joined, squeezed))
    R.add("x tick labels = groups in order (a name may wrap onto several lines)", same, repr(joined))
    R.add("each group name on a single line", xlabels == groups, repr(xlabels), advisory=True)
    xpos = [p for p, _ in xt]
    slot = (xpos[-1] - xpos[0]) / (k - 1) if k > 1 and len(xpos) == k else S["axes"][2] - S["axes"][0]

    def group_of(x):
        j = int(np.argmin([abs(x - p) for p in xpos]))
        return j, abs(x - xpos[j]) / slot

    ylab = [t for t in texts if t.s == design["y_label"].strip()]
    R.add("y label = y_label verbatim", len(ylab) == 1, "%d match(es)" % len(ylab))

    n_items = [(t, re.fullmatch(r"n\s*=\s*(\d+)", t.s.strip())) for t in texts]
    n_items = [(t, int(m.group(1))) for t, m in n_items if m]
    got_n = {}
    for t, v in n_items:
        b = text_boxes([t], "DejaVu Sans")[0]
        cx = (b[1] + b[3]) / 2.0 if abs(t.angle) < 1 else t.x
        j, dist = group_of(cx)
        if dist < 0.5:
            got_n.setdefault(j, []).append(v)
    R.add("one 'n = <int>' label at each group",
          all(len(got_n.get(j, [])) == 1 for j in range(k)), repr(got_n))
    R.add("n labels equal recomputed n",
          all(got_n.get(j, [None])[0] == exp[g]["n"] for j, g in enumerate(groups)),
          "expected %r" % [exp[g]["n"] for g in groups])

    # ---- axis calibration from tick labels ---------------------------------------------
    cal = []
    for p, labs in S["yticks"]:
        if p is None or not labs:
            continue
        v = tick_value(labs[0].s)
        if v is not None:
            cal.append((p, v))
    R.add(">= 2 labelled y ticks that parse as numbers", len(cal) >= 2, repr(cal))
    if len(cal) < 2:
        return R, design
    # an axis multiplier such as "1e7" or "x10^7" printed at the end of the axis
    tick_texts = set(id(it) for _, labs in S["yticks"] + S["xticks"] for it in labs)
    mult = 1.0
    for t in texts:
        if id(t) in tick_texts:
            continue
        m = re.fullmatch(r"(?:[\u00d7x]\s*)?1e([+\-\u2212]?\d+)", t.s.strip()) or \
            re.fullmatch(r"(?:[\u00d7x]\s*)?10\^([+\-\u2212]?\d+)", t.s.strip())
        if m:
            mult = 10.0 ** int(m.group(1).replace("\u2212", "-"))
    R.add("y axis has no separate multiplier text", mult == 1.0, "multiplier %g" % mult, advisory=True)
    py = np.array([c[0] for c in cal])
    vy = np.array([c[1] for c in cal]) * mult
    if log:
        R.add("log axis: tick labels are powers of ten", bool(np.all(vy > 0)))
        vy_t = np.log10(vy)
    else:
        vy_t = vy
    slope, icpt = np.polyfit(py, vy_t, 1)
    resid = float(np.max(np.abs(slope * py + icpt - vy_t)))
    tol_cal = 2e-4 * abs(slope) * (S["axes"][3] - S["axes"][1])
    R.add("tick labels are equally spaced on the %s scale" % ("log10" if log else "linear"),
          resid <= tol_cal, "max residual %.3g" % resid)

    def yval(pix):
        v = slope * pix + icpt
        return 10 ** v if log else v
    # tolerance: 0.02 pt on the page, in axis units (analysis scale)
    tol = abs(slope) * 0.02

    def close(a, b):
        if a is None or b is None:
            return a is None and b is None
        if log:
            return abs(math.log10(a) - math.log10(b)) <= tol
        return abs(a - b) <= tol

    ax0, ay0, ax1, ay1 = S["axes"]
    r = S["marker_r"]

    # ---- points -------------------------------------------------------------------------
    pts = [u for el in S["pts"] for u in el["uses"]]
    R.add("each pts-gid element holds one point", all(len(el["uses"]) == 1 for el in S["pts"]),
          "%d elements, %d markers" % (len(S["pts"]), len(pts)), advisory=True)
    by_g = {j: [] for j in range(k)}
    maxjit = 0.0
    for x, y in pts:
        j, dist = group_of(x)
        maxjit = max(maxjit, dist)
        by_g[j].append((x, y))
    R.add("points stay within their own group's slot", maxjit < 0.5, "max offset %.3f" % maxjit)
    R.add("points stay within 0.25 of the group spacing", maxjit <= 0.25,
          "max offset %.3f" % maxjit, advisory=True)
    ok_n, ok_v, det = True, True, []
    for j, g in enumerate(groups):
        got = np.sort([yval(y) for _, y in by_g[j]])
        if len(got) != exp[g]["n"]:
            ok_n = False
            det.append("%s: %d drawn vs n=%d" % (g, len(got), exp[g]["n"]))
        elif not all(close(a, b) for a, b in zip(got, exp[g]["units"])):
            ok_v = False
            det.append("%s: drawn %r vs expected %r" % (g, got.tolist(), exp[g]["units"].tolist()))
    R.add("number of points per group = n (biological units)", ok_n, "; ".join(det))
    R.add("point values = per-unit aggregate of technical replicates", ok_n and ok_v, "; ".join(det))
    inside = all(ax0 <= x - r and x + r <= ax1 and ay0 <= y - r and y + r <= ay1 for x, y in pts)
    R.add("every point fully inside the axes", inside)
    # hidden points: two markers of the same group closer than half a radius
    hidden = 0
    for j in range(k):
        P = by_g[j]
        for a in range(len(P)):
            for b in range(a + 1, len(P)):
                if math.hypot(P[a][0] - P[b][0], P[a][1] - P[b][1]) < 0.5 * r:
                    hidden += 1
    R.add("no point hidden under another", hidden == 0 or paired,
          "%d near-coincident pair(s)" % hidden, advisory=True)

    # ---- mean ------------------------------------------------------------------------------
    means = {}
    for el in S["mean"]:
        for p in el["paths"]:
            j, _ = group_of(np.mean([q[0] for q in p]))
            means.setdefault(j, []).append(p)
    ok, det = True, []
    for j, g in enumerate(groups):
        want = exp[g]["centre"]
        got = means.get(j, [])
        if want is None:
            ok &= len(got) == 0
            continue
        if len(got) != 1:
            ok = False
            det.append("%s: %d mean marks" % (g, len(got)))
            continue
        ys = [q[1] for q in got[0]]
        flat = max(ys) - min(ys) < 1e-6
        v = yval(np.mean(ys))
        if not (flat and close(v, want)):
            ok = False
            det.append("%s: drawn %.6g vs %s %.6g" % (g, v, "geometric mean" if log else "mean", want))
        if not (ay0 <= min(ys) and max(ys) <= ay1 and ax0 <= min(q[0] for q in got[0])
                and max(q[0] for q in got[0]) <= ax1):
            ok = False
            det.append("%s: mean mark outside axes" % g)
    R.add("one mean mark per group at the %s" % ("geometric mean" if log else "arithmetic mean"),
          ok, "; ".join(det))

    # ---- error bars ---------------------------------------------------------------------------
    errs = {}
    for el in S["err"]:
        for p in el["paths"]:
            j, _ = group_of(np.mean([q[0] for q in p]))
            errs.setdefault(j, []).append(p)
    ok, det = True, []
    for j, g in enumerate(groups):
        got = errs.get(j, [])
        if exp[g]["lo"] is None:
            if got:
                R.add("no error bar where n < 2 (%s)" % g, False, advisory=True)
            continue
        if len(got) != 1:
            ok = False
            det.append("%s: %d error bars" % (g, len(got)))
            continue
        xs = [q[0] for q in got[0]]
        ys = [q[1] for q in got[0]]
        lo, hi = yval(max(ys)), yval(min(ys))
        if slope > 0:
            lo, hi = hi, lo
        vertical = max(xs) - min(xs) < 1e-6 and abs(xs[0] - xpos[j]) < 0.02 * slot
        if not (vertical and close(lo, exp[g]["lo"]) and close(hi, exp[g]["hi"])):
            ok = False
            det.append("%s: drawn [%.6g, %.6g] vs %s [%.6g, %.6g]"
                       % (g, lo, hi, design["error_bar"], exp[g]["lo"], exp[g]["hi"]))
        if not (ay0 <= min(ys) and max(ys) <= ay1):
            ok = False
            det.append("%s: error bar leaves the axes" % g)
    R.add("error bars = %s on the %s scale" % (design["error_bar"], "log10" if log else "linear"),
          ok, "; ".join(det))

    # ---- pair lines ---------------------------------------------------------------------------
    lines = [p for el in S["pair"] for p in el["paths"]]
    if not paired:
        R.add("no pair lines in an unpaired design", len(lines) == 0, "%d found" % len(lines))
    else:
        # accepted forms: one polyline per unit, or one segment per unit and adjacent pair
        n_pair = exp[groups[0]]["n"]
        on_pts = all(min(math.hypot(x - a, y - b) for a, b in pts) < 0.05
                     for ln in lines for x, y in ln) if pts and lines else False
        R.add("every pair-line vertex sits exactly on a point", on_pts)
        edges, adjacent = [], True
        for ln in lines:
            for (x1, y1), (x2, y2) in zip(ln, ln[1:]):
                g1, g2 = group_of(x1)[0], group_of(x2)[0]
                if abs(g1 - g2) != 1:
                    adjacent = False
                    continue
                if g1 > g2:
                    g1, g2, y1, y2 = g2, g1, y2, y1
                edges.append((g1, yval(y1), yval(y2)))
        R.add("pair lines only join adjacent groups", adjacent and len(edges) > 0)
        want = []
        if pair_matrix is not None:
            for row in pair_matrix.tolist():
                for g1 in range(k - 1):
                    want.append((g1, row[g1], row[g1 + 1]))
        ok = len(edges) == len(want)
        if ok:
            for (ga, a1, a2), (gb, b1, b2) in zip(sorted(edges), sorted(want)):
                if ga != gb or not close(a1, b1) or not close(a2, b2):
                    ok = False
                    break
        R.add("pair lines join the two values of the same unit, once per unit and adjacent pair", ok,
              "%d drawn vs %d expected (n=%d x %d gaps)" % (len(edges), len(want), n_pair, k - 1))

    # ---- layout of text -----------------------------------------------------------------------
    from matplotlib import font_manager
    fams = []
    for cand in ("Arial", "Liberation Sans", "Arimo", "Helvetica"):
        try:
            font_manager.findfont(cand, fallback_to_default=False)
            fams.append(cand)
            break
        except Exception:
            pass
    fams.append("DejaVu Sans")
    for fam in fams:
        boxes = text_boxes(texts, fam)
        off = [b[0] for b in boxes if b[1] < 0 or b[2] < 0 or b[3] > S["w_pt"] or b[4] > S["h_pt"]]
        adv = fam == "DejaVu Sans" and len(fams) > 1
        R.add("text inside the page (%s metrics)" % fam, not off, repr(off), advisory=adv)
        ov = []
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                if a[1] < b[3] and b[1] < a[3] and a[2] < b[4] and b[2] < a[4]:
                    ov.append((a[0], b[0]))
        R.add("no overlapping text (%s metrics)" % fam, not ov, repr(ov[:4]), advisory=adv)

    # ---- caption --------------------------------------------------------------------------------
    cap = open(os.path.join(out_dir, "caption.txt"), encoding="utf-8").read().strip()
    R.add("caption: one paragraph, ASCII English", "\n" not in cap and len(cap) > 80
          and all(ord(c) < 128 for c in cap.replace(design["y_label"], "")
                  .replace(design["unit_name"], "").translate({ord(ch): None for g in groups for ch in g})),
          "%d chars" % len(cap), advisory=True)
    has = {"SD": bool(re.search(r"\bSD\b|standard deviation|s\.d\.", cap, re.I)),
           "SEM": bool(re.search(r"\bSEM\b|\bs\.e\.m\.|standard error", cap, re.I)),
           "CI95": bool(re.search(r"95\s*%\s*CI|confidence interval|\bCI\b", cap, re.I))}
    scrub = cap
    for g in sorted(groups + [design["y_label"]], key=len, reverse=True):
        scrub = re.sub(r"(?<![A-Za-z0-9])" + re.escape(g) + r"(?![A-Za-z0-9])", " ", scrub)
    has_scrub = {"SD": bool(re.search(r"\bSD\b|standard deviation", scrub, re.I)),
                 "SEM": bool(re.search(r"\bSEM\b|standard error", scrub, re.I)),
                 "CI95": bool(re.search(r"95\s*%\s*CI|confidence interval|\bCI\b", scrub, re.I))}
    want_eb = design["error_bar"]
    R.add("caption names exactly one error-bar type (%s)" % want_eb,
          has[want_eb] and [k_ for k_, v in has_scrub.items() if v] == [want_eb],
          "found %r" % [k_ for k_, v in has_scrub.items() if v])
    if log:
        R.add("caption says geometric mean", re.search(r"geometric means?", cap, re.I) is not None)
    else:
        R.add("caption names the mean", re.search(r"\bmeans?\b", cap, re.I) is not None)
        R.add("caption does not say geometric on a linear scale", "geometric" not in scrub.lower())
    R.add("caption contains unit_name", design["unit_name"].strip() in cap)
    cap_n = [int(v) for v in re.findall(r"\bn\s*=\s*(\d+)", cap)]
    R.add("caption n values agree with recomputed n", set(cap_n) <= set(exp[g]["n"] for g in groups),
          repr(cap_n))
    R.add("caption lists n for every group in order",
          cap_n[:k] == [exp[g]["n"] for g in groups], repr(cap_n), advisory=True)
    tech = design["columns"].get("technical")
    if tech:
        R.add("caption explains technical replicates", "technical replicates" in cap.lower())
    else:
        R.add("caption does not mention technical replicates", "technical" not in scrub.lower(),
              advisory=True)
    if paired:
        R.add("caption explains pairing lines and exclusion",
              all(re.search(p_, cap, re.I) for p_ in (r"line|connect", r"exclu|omit|remov|dropp")))
        R.add("caption uses the words paired and missing",
              all(re.search(p_, cap, re.I) for p_ in (r"paired", r"missing")), advisory=True)
    else:
        R.add("caption does not claim pairing", not re.search(r"paired|connect", scrub, re.I),
              advisory=True)
    return R, design


def main(argv):
    args = list(argv[1:])
    out_json = None
    if "--json" in args:
        i = args.index("--json")
        out_json = args[i + 1]
        del args[i:i + 2]
    if len(args) != 3:
        sys.stderr.write("usage: python verify_plot.py <raw.csv> <design.json> <output_dir> [--json r.json]\n")
        return 2
    R, _ = verify(*args)
    for r in R.rows:
        tag = "PASS" if r["ok"] else ("NOTE" if r["advisory"] else "FAIL")
        print("%s  %s%s" % (tag, r["check"],
                            ("  [" + r["detail"] + "]") if r["detail"] and not r["ok"] else ""))
    print("%d checks, %d failed, %d notes (stricter than the task statement)"
          % (len(R.rows), len(R.failed), len(R.notes)))
    if out_json:
        with open(out_json, "w", encoding="utf-8") as fh:
            json.dump(R.rows, fh, ensure_ascii=False, indent=1)
    return 1 if R.failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
