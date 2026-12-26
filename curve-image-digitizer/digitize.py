#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Recover curve / stick data from a raster plot and redraw it as an editable SVG.

Usage:
    python3 digitize.py <image.png|jpg> <meta.json> <output_dir>

Writes into <output_dir>:
    data.csv              header "series,x,y"; one row per recovered point
    figure.svg            native <text>, <polyline>/<line> vector redraw (no <image>)
    digitize_report.json  calibration, per-series coverage, interpolated spans, warnings
    result.json           status summary

Needs numpy and one image reader (Pillow preferred; OpenCV / matplotlib / imageio are
tried next). No network, no model call, deterministic.
"""
import csv
import json
import math
import os
import sys

try:
    import numpy as np
except Exception:  # pragma: no cover - reported in main()
    np = None

VERSION = "1.2"
EDGE_VERTICES = os.environ.get("DIGITIZE_NO_EDGE") is None

# ----------------------------------------------------------------------------- meta

NAMED = {
    "b": "#0000ff", "g": "#008000", "r": "#ff0000", "c": "#00bfbf", "m": "#bf00bf",
    "y": "#bfbf00", "k": "#000000", "w": "#ffffff", "black": "#000000",
    "white": "#ffffff", "red": "#ff0000", "green": "#008000", "blue": "#0000ff",
    "orange": "#ffa500", "purple": "#800080", "brown": "#a52a2a", "pink": "#ffc0cb",
    "gray": "#808080", "grey": "#808080", "olive": "#808000", "cyan": "#00ffff",
    "magenta": "#ff00ff", "yellow": "#ffff00", "navy": "#000080", "teal": "#008080",
    "lime": "#00ff00", "maroon": "#800000", "gold": "#ffd700", "crimson": "#dc143c",
    "darkblue": "#00008b", "darkgreen": "#006400", "darkred": "#8b0000",
    "darkorange": "#ff8c00", "royalblue": "#4169e1", "firebrick": "#b22222",
    "tab:blue": "#1f77b4", "tab:orange": "#ff7f0e", "tab:green": "#2ca02c",
    "tab:red": "#d62728", "tab:purple": "#9467bd", "tab:brown": "#8c564b",
    "tab:pink": "#e377c2", "tab:gray": "#7f7f7f", "tab:grey": "#7f7f7f",
    "tab:olive": "#bcbd22", "tab:cyan": "#17becf",
}
CYCLE = ["#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd", "#8c564b", "#e377c2",
         "#7f7f7f", "#bcbd22", "#17becf"]


class Num(float):
    """float that remembers how it was written in meta.json (used for tick text)."""
    raw = None


def _num(s):
    v = Num(float(s))
    v.raw = s
    return v


def tick_text(v):
    raw = getattr(v, "raw", None)
    if raw:
        return raw
    if float(v) == int(v) and abs(v) < 1e15:
        return str(int(v))
    return repr(float(v))


def parse_color(c, idx=0):
    """-> (r, g, b) 0..255 floats, svg colour string."""
    if c is None:
        c = CYCLE[idx % len(CYCLE)]
    if isinstance(c, (list, tuple)) and len(c) >= 3:
        v = [float(x) for x in c[:3]]
        if max(v) <= 1.0:
            v = [x * 255.0 for x in v]
        return tuple(v), "#%02x%02x%02x" % tuple(int(round(x)) for x in v)
    s = str(c).strip()
    low = s.lower()
    if len(low) == 2 and low[0] == "c" and low[1].isdigit():
        low = CYCLE[int(low[1])]
    if low in NAMED:
        low = NAMED[low]
    if low.startswith("rgb"):
        parts = low[low.index("(") + 1:low.rindex(")")].split(",")
        v = [float(p.strip().rstrip("%")) for p in parts[:3]]
        return tuple(v), "#%02x%02x%02x" % tuple(int(round(x)) for x in v)
    if low.startswith("#"):
        h = low[1:]
        if len(h) in (3, 4):
            h = "".join(ch * 2 for ch in h[:3])
        if len(h) >= 6:
            v = tuple(float(int(h[i:i + 2], 16)) for i in (0, 2, 4))
            svg = s if len(s) == 7 else "#" + h[:6]
            return v, svg
    raise ValueError("cannot parse colour %r" % (c,))


def _first(d, keys, default=None):
    for k in keys:
        if isinstance(d, dict) and k in d and d[k] is not None:
            return d[k]
    return default


def load_meta(path):
    with open(path, "r", encoding="utf-8-sig") as fh:
        raw = json.loads(fh.read(), parse_float=_num, parse_int=_num)
    if not isinstance(raw, dict):
        raise ValueError("meta.json must be a JSON object")
    m = dict(raw)
    for nest in ("axes", "axis", "meta", "figure", "plot"):
        if isinstance(raw.get(nest), dict):
            for k, v in raw[nest].items():
                m.setdefault(k, v)
    out = {"warnings": []}
    for ax in ("x", "y"):
        sub = _first(m, [ax + "_axis", ax + "axis", ax]) if isinstance(
            _first(m, [ax + "_axis", ax + "axis", ax]), dict) else {}
        ticks = _first(m, [ax + "_ticks", ax + "ticks", ax + "_tick_values", ax + "_tick"])
        if ticks is None:
            ticks = _first(sub, ["ticks", "tick_values", "values"], [])
        scale = _first(m, [ax + "_scale", ax + "scale", ax + "_type", ax + "_axis_type"])
        if scale is None:
            scale = _first(sub, ["scale", "type"], "linear")
        label = _first(m, [ax + "label", ax + "_label", ax + "_name", ax + "_title",
                           ax + "_axis_label"])
        if label is None:
            label = _first(sub, ["label", "name", "title"], "")
        tk = []
        for t in ticks or []:
            try:
                tk.append(t if isinstance(t, Num) else _num(str(t)))
            except Exception:
                out["warnings"].append("ignored non-numeric %s tick %r" % (ax, t))
        scale = str(scale).strip().lower()
        if scale in ("log", "log10", "logarithmic", "semilog", "semilogy"):
            scale = "log"
        elif scale in ("fraction", "relative", "frame", "normalized", "none", "frac"):
            scale = "fraction"
        else:
            scale = "linear"
        if ax == "y" and len(tk) == 0:
            scale = "fraction"
        if scale == "log" and any(float(t) <= 0 for t in tk):
            out["warnings"].append("%s log axis has non-positive ticks; treated as linear" % ax)
            scale = "linear"
        out[ax] = {"ticks": tk, "scale": scale, "label": "" if label is None else str(label)}
    title = _first(m, ["title", "figure_title", "suptitle"], "")
    out["title"] = "" if title is None else str(title)
    series = _first(m, ["series", "curves", "lines", "datasets", "traces"], [])
    if isinstance(series, dict):
        series = [dict(v, name=k) if isinstance(v, dict) else {"name": k, "color": v}
                  for k, v in series.items()]
    out["series"] = []
    for i, s in enumerate(series or []):
        if not isinstance(s, dict):
            s = {"name": str(s)}
        name = _first(s, ["name", "label", "id", "title"], "series_%d" % (i + 1))
        kind = str(_first(s, ["kind", "type", "chart_type", "style", "plot_type"], "line")).lower()
        if any(w in kind for w in ("stick", "bar", "stem", "vline", "spike", "impulse")):
            kind = "sticks"
        else:
            kind = "line"
        try:
            rgb, svg = parse_color(_first(s, ["color", "colour", "c", "stroke"]), i)
        except Exception as e:
            out["warnings"].append("series %r: %s; using default cycle colour" % (name, e))
            rgb, svg = parse_color(None, i)
        out["series"].append({"name": str(name), "kind": kind, "rgb": rgb, "svg": svg})
    if not out["series"]:
        out["warnings"].append("meta.json lists no series; assuming one black line")
        out["series"].append({"name": "series_1", "kind": "line", "rgb": (0.0, 0.0, 0.0),
                              "svg": "#000000"})
    return out


# ----------------------------------------------------------------------------- image

def load_image(path):
    errs = []
    try:
        from PIL import Image
        im = Image.open(path)
        im = im.convert("RGBA")
        a = np.asarray(im, dtype=np.float32)
        al = a[..., 3:4] / 255.0
        return a[..., :3] * al + 255.0 * (1 - al)
    except Exception as e:
        errs.append("PIL: %s" % e)
    try:
        import cv2
        a = cv2.imread(path, cv2.IMREAD_UNCHANGED)
        if a is None:
            raise IOError("cv2.imread returned None")
        a = a.astype(np.float32)
        if a.ndim == 2:
            a = np.stack([a] * 3, -1)
        if a.shape[2] == 4:
            al = a[..., 3:4] / 255.0
            a = a[..., :3] * al + 255.0 * (1 - al)
        return a[..., ::-1].copy()
    except Exception as e:
        errs.append("cv2: %s" % e)
    for modname in ("matplotlib.image", "imageio.v3", "imageio"):
        try:
            mod = __import__(modname, fromlist=["imread"])
            a = np.asarray(mod.imread(path)).astype(np.float32)
            if a.max() <= 1.0:
                a = a * 255.0
            if a.ndim == 2:
                a = np.stack([a] * 3, -1)
            if a.shape[2] == 4:
                al = a[..., 3:4] / 255.0
                a = a[..., :3] * al + 255.0 * (1 - al)
            return a[..., :3]
        except Exception as e:
            errs.append("%s: %s" % (modname, e))
    raise IOError("no image reader could open %s (%s)" % (path, "; ".join(errs)))


def background_color(img):
    h, w, _ = img.shape
    b = max(2, min(h, w) // 50)
    border = np.concatenate([img[:b].reshape(-1, 3), img[-b:].reshape(-1, 3),
                             img[:, :b].reshape(-1, 3), img[:, -b:].reshape(-1, 3)])
    bg = np.median(border, axis=0)
    if bg.mean() < 128:  # dark theme is outside the stated scope; fall back to white
        bg = np.array([255.0, 255.0, 255.0])
    return bg


# ----------------------------------------------------------------------------- frame

def _longest_runs(mask):
    """per row: (longest run length, start index)."""
    h, w = mask.shape
    pad = np.zeros((h, w + 2), dtype=np.int8)
    pad[:, 1:-1] = mask
    d = np.diff(pad, axis=1)
    ln = np.zeros(h, dtype=int)
    st = np.zeros(h, dtype=int)
    for r in np.flatnonzero(mask.any(axis=1)):
        s = np.flatnonzero(d[r] == 1)
        e = np.flatnonzero(d[r] == -1)
        k = int((e - s).argmax())
        ln[r] = e[k] - s[k]
        st[r] = s[k]
    return ln, st


def _groups(idx):
    """consecutive integer groups -> list of (first, last)."""
    out = []
    for i in idx:
        if out and i == out[-1][1] + 1:
            out[-1][1] = i
        else:
            out.append([i, i])
    return [(a, b) for a, b in out]


def _line_groups(dark, dn, min_len):
    ln, st = _longest_runs(dark)
    res = []
    for a, b in _groups(np.flatnonzero(ln >= min_len)):
        rows = np.arange(a, b + 1)
        k = rows[ln[rows].argmax()]
        s, e = int(st[k]), int(st[k] + ln[k] - 1)
        wts = np.array([dn[r, s:e + 1].sum() for r in rows])
        if wts.sum() <= 0:
            continue
        res.append({"lo": a, "hi": b, "center": float((rows * wts).sum() / wts.sum()) + 0.5,
                    "start": s, "end": e, "len": int(ln[k]),
                    "dark": float(wts.max() / max(1, ln[k]))})
    return res


def find_frame(dn, warnings):
    """dn: neutral darkness 0..1 (HxW). Returns frame dict (pixel-edge coordinates)."""
    h, w = dn.shape
    fr = None
    for thr in (0.5, 0.3, 0.15, 0.07):
        dark = dn > thr
        rows = _line_groups(dark, dn, int(0.3 * w))
        cols = _line_groups(dark.T, dn.T, int(0.3 * h))
        if not rows or not cols:
            continue
        bottom = None
        left = None
        # the bottom spine and the left spine meet at a corner
        best = None
        for rg in rows:
            for cg in cols:
                dx = abs(cg["center"] - rg["start"])
                dy = abs(rg["center"] - cg["end"])
                if dx <= 6 + 0.01 * w and dy <= 6 + 0.01 * h:
                    score = rg["len"] + cg["len"]
                    if best is None or score > best[0]:
                        best = (score, rg, cg)
        if best is not None:
            bottom, left = best[1], best[2]
        else:
            bottom, left = rows[-1], cols[0]
            warnings.append("axis spines do not meet at a corner; using lowest/leftmost long lines")
        top = None
        for rg in rows:
            if rg["center"] < bottom["center"] - 0.15 * h and \
                    abs(rg["start"] - bottom["start"]) <= 4 and abs(rg["end"] - bottom["end"]) <= 4:
                top = rg
                break
        right = None
        for cg in reversed(cols):
            if cg["center"] > left["center"] + 0.15 * w and \
                    abs(cg["start"] - left["start"]) <= 4 and abs(cg["end"] - left["end"]) <= 4:
                right = cg
                break
        fr = {"bottom": bottom, "left": left, "top": top, "right": right}
        fr["x0"] = left["center"]
        fr["y1"] = bottom["center"]
        fr["x1"] = right["center"] if right else float(bottom["end"]) + 1.0
        fr["y0"] = top["center"] if top else float(left["start"])
        fr["has_top"] = top is not None
        fr["has_right"] = right is not None
        fr["thr"] = thr
        break
    if fr is None:
        raise RuntimeError("could not find the left and bottom axis lines")
    return fr


# ----------------------------------------------------------------------------- ticks

def _strip_candidates(strip, max_width, level=0.2, drop_full=False):
    """strip: (L, n) darkness, row 0 nearest the spine. -> list of (pos, strength)."""
    L, n = strip.shape
    s = strip - np.median(strip, axis=1, keepdims=True)
    on = s > level
    run = np.zeros(n, dtype=int)
    alive = np.ones(n, dtype=bool)
    for i in range(L):
        alive &= on[i]
        run += alive
    mass = np.zeros(n)
    for c in np.flatnonzero(run > 0):
        mass[c] = s[:run[c], c].sum()
    cands = []
    for a, b in _groups(np.flatnonzero((run >= 2) | (mass >= 1.1))):
        if b - a + 1 > max_width:
            continue
        if drop_full and run[a:b + 1].max() >= L:
            continue  # runs on beyond the strip: a curve, stick or grid line, not a tick
        cols = np.arange(a, b + 1)
        wts = mass[cols]
        cands.append((float((cols * wts).sum() / wts.sum()) + 0.5, float(run[cols].max())))
    return cands


def _merge_cands(a, b):
    out = list(a)
    for c in b:
        near = [k for k, o in enumerate(out) if abs(o[0] - c[0]) <= 1.5]
        if not near:
            out.append(c)
        elif c[1] > out[near[0]][1]:
            out[near[0]] = c
    return sorted(out)


def _grid_candidates(gray, lo_frac=0.3):
    """gray: (rows, n) bool of light neutral ink inside the frame -> positions along n."""
    frac = gray.mean(axis=0)
    if gray.shape[0] < 8:
        return []
    base = np.median(frac)
    cands = []
    for a, b in _groups(np.flatnonzero(frac >= max(lo_frac, base + 0.2))):
        if b - a + 1 > 5:
            continue
        cols = np.arange(a, b + 1)
        wts = frac[cols]
        cands.append((float((cols * wts).sum() / wts.sum()) + 0.5, 3.0 + 10 * float(wts.max())))
    return cands


def _match(cands, tv, span_px, f0, f1, blocked=None):
    """Assign tick values to tick marks.
    cands: [(pos, strength)] in the direction of increasing value; tv: ascending tick
    values (already log10 for a log axis); [f0, f1]: the frame in the same coordinate.
    Tick values are evenly spaced, so the marks must be collinear in value: every pair
    (mark i, mark j) x (tick k1, tick k2) gives a candidate map pos = a*t + b, scored by
      - long ("major") marks inside the frame that it leaves unexplained   (-2 each)
      - ticks it predicts inside the frame where no mark exists            (-2 each,
        -0.5 when data ink covers the spot)
      - ticks it has to place outside the frame                            (-1 each)
      - ticks it puts on short ("minor") marks when long ones exist        (-1 each)
    then by the number of ticks matched. -> dict or None."""
    n = len(tv)
    if n < 2 or len(cands) < 2:
        return None
    if len(cands) > 40:
        cands = sorted(sorted(cands, key=lambda c: -c[1])[:40])
    pos = np.array([c[0] for c in cands])
    stg = np.array([c[1] for c in cands])
    tv = np.asarray(tv, dtype=float)
    tol = max(1.3, 0.004 * span_px)
    m = len(pos)
    ar = np.arange(n)
    # major ticks are longer than minor ones: split the strengths if clearly two-level
    major = np.ones(m, dtype=bool)
    ss = np.sort(stg[stg >= 1.0])  # weak stand-ins (frame ends) do not count
    if len(ss) >= 3:
        ratio = ss[1:] / np.maximum(ss[:-1], 1e-6)
        g = int(ratio.argmax())
        if ratio[g] >= 1.35 and len(ss) - (g + 1) >= 2:
            major = stg >= ss[g + 1] - 1e-9
    inner = (pos > f0 + tol + 1.0) & (pos < f1 - tol - 1.0)
    best = None

    def trial(i, j, k1, k2):
        a = (pos[j] - pos[i]) / (tv[k2] - tv[k1])
        if a <= 0 or a * (tv[-1] - tv[0]) < 0.15 * span_px:
            return None
        pred = pos[i] + a * (tv - tv[k1])
        d = np.abs(pred[:, None] - pos[None, :])
        k = d.argmin(axis=1)
        dm = d[ar, k]
        ok = dm <= tol
        cnt = int(ok.sum())
        if cnt < 2 or len(set(k[ok].tolist())) != cnt:
            return None
        inside = (pred >= f0 + tol + 1.0) & (pred <= f1 - tol - 1.0)
        exc = unexc = 0
        for q in pred[inside & ~ok]:
            if blocked is not None and blocked(q):
                exc += 1
            else:
                unexc += 1
        if unexc > n // 4 or exc > n // 2:
            return None
        hit = np.zeros(m, dtype=bool)
        hit[k[ok]] = True
        unexpl = int((~hit & major & inner).sum())
        nout = int(((pred < f0 - tol) | (pred > f1 + tol)).sum())
        over = float(np.maximum(f0 - pred, pred - f1).clip(min=0).max())
        nminor = int((~major[k[ok]] & (stg[k[ok]] >= 1.0)).sum())
        key = (-2.0 * unexpl - 2.0 * unexc - 0.5 * exc - 1.0 * nout - 1.0 * nminor, cnt, -over,
               float(stg[k[ok]].sum()), -float(dm[ok].sum()))
        return key, k, ok, (unexpl, exc, unexc, nout)

    for i in range(m):
        for j in range(i + 1, m):
            r = trial(i, j, 0, n - 1)
            if r is not None and (best is None or r[0] > best[0]):
                best = r
    if best is None or best[0][1] < n or best[0][0] < 0:
        for k1 in range(n):
            for k2 in range(k1 + 1, n):
                if k1 == 0 and k2 == n - 1:
                    continue
                for i in range(m):
                    for j in range(i + 1, m):
                        r = trial(i, j, k1, k2)
                        if r is not None and (best is None or r[0] > best[0]):
                            best = r
    if best is None:
        return None
    key, k, ok, (unexpl, exc, unexc, nout) = best
    t = tv[ok]
    p = pos[k[ok]]
    a, b = np.polyfit(t, p, 1)
    resid = float(np.abs(a * t + b - p).max())
    return {"a": float(a), "b": float(b), "n": int(ok.sum()), "resid": resid,
            "strength": key[3], "pix": [float(x) for x in p], "unexplained": unexpl,
            "hidden": exc, "missing": unexc, "outside": nout, "nmajor": int(major.sum())}


def _label_candidates(strip, skip):
    """centres of tick-label text blobs in the outward strip (fallback, lower accuracy)."""
    L, n = strip.shape
    ink = strip > 0.3
    depth = ink.any(axis=1)
    i = skip
    while i < L and not depth[i]:
        i += 1
    j = i
    while j < L and depth[j]:
        j += 1
    if j - i < 3:
        return []
    prof = ink[i:j].any(axis=0)
    idx = np.flatnonzero(prof)
    if len(idx) == 0:
        return []
    gap = max(3, int(0.45 * (j - i))) if n > 0 else 3
    groups = [[idx[0], idx[0]]]
    for c in idx[1:]:
        if c - groups[-1][1] > gap:
            groups.append([c, c])
        else:
            groups[-1][1] = c
    return [((a + b + 1) / 2.0, 1.0) for a, b in groups]


def snap_offset(prof, centres):
    """Renderers of the matplotlib/Agg kind snap thin axis-aligned lines (ticks, axis
    lines, grid lines) to whole pixels, while curves are drawn at their true sub-pixel
    position. A snapped line of odd pixel width is centred on a pixel centre,
    round(p) + 0.5: on average half a pixel beyond its true position p. One of even width
    is centred on a pixel edge, round(p): no average shift. The cross-section of each line
    at `centres` (indices into prof) tells which: its centroid falls on a whole pixel index
    (odd, snapped), half-way between two (even, snapped) or anywhere (not snapped).
    -> (offset in px to subtract from the fitted positions, share of lines that agree)"""
    odd = even = tot = 0
    n = len(prof)
    for c in centres:
        i = int(round(c))
        lo, hi = max(0, i - 4), min(n, i + 5)
        w = np.clip(prof[lo:hi], 0, None)
        if w.size < 3 or w.max() <= 0:
            continue
        w = np.where(w >= 0.08 * w.max(), w, 0.0)
        cen = float((np.arange(lo, hi) * w).sum() / w.sum())
        frac = abs(cen - round(cen))
        tot += 1
        if frac < 0.09:
            odd += 1
        elif frac > 0.41:
            even += 1
    if tot < 2:
        return 0.0, 0.0
    if odd >= 0.7 * tot:
        return 0.5, odd / float(tot)
    return 0.0, even / float(tot)


def tf(scale, v):
    return math.log10(v) if scale == "log" else float(v)


def calibrate_axis(axis, meta_ax, dn, fr, warnings, colored=None):
    """-> dict(scale, a, b, method, resid) with pixel = a * t(value) + b."""
    h, w = dn.shape
    scale = meta_ax["scale"]
    x0, x1, y0, y1 = fr["x0"], fr["x1"], fr["y0"], fr["y1"]
    if scale == "fraction":
        a = (y0 - y1)
        lo, hi = fr["bottom"]["lo"], fr["bottom"]["hi"]
        r0s = max(0, lo - 4)
        prof = dn[r0s:hi + 5, int(x0) + 6:max(int(x0) + 7, int(x1) - 6)]
        prof = np.median(prof, axis=1) if prof.size else np.zeros(1)
        off, share = snap_offset(prof, [0.5 * (lo + hi) - r0s] * 2)
        return {"scale": "fraction", "a": a, "b": y1 - off, "method": "frame-height fraction",
                "resid": 0.0, "n": 0, "snap_offset_px": off}
    vals = sorted(set(float(t) for t in meta_ax["ticks"]))
    tv = [tf(scale, v) for v in vals]
    L = int(min(18, max(5, round(0.03 * max(h, w)))))
    deep = int(max(L + 4, round(0.12 * (h if axis == "x" else w))))
    if axis == "x":
        lo, hi = fr["bottom"]["lo"], fr["bottom"]["hi"]
        c0, c1 = max(0, int(x0) - 4), min(w, int(math.ceil(x1)) + 4)
        out = dn[hi + 1:hi + 1 + deep, c0:c1]
        out_s = dn[hi:hi + L, c0:c1]
        inn = dn[max(0, lo - L):lo, c0:c1][::-1]
        inn_s = dn[max(0, lo - L + 1):lo + 1, c0:c1][::-1]
        r0, r1 = int(y0) + 3, lo - 2
        inner = dn[r0:r1, c0:c1]
        cstrip = colored[max(0, lo - L):lo, c0:c1].any(axis=0) if colored is not None else None
        off, span, sign = c0, x1 - x0, 1.0
        f0, f1 = x0 - off, x1 - off
    else:
        lo, hi = fr["left"]["lo"], fr["left"]["hi"]
        r0, r1 = max(0, int(y0) - 4), min(h, int(math.ceil(y1)) + 4)
        out = dn[r0:r1, max(0, lo - deep):lo][:, ::-1].T
        out_s = dn[r0:r1, max(0, lo - L + 1):lo + 1][:, ::-1].T
        inn = dn[r0:r1, hi + 1:hi + 1 + L].T
        inn_s = dn[r0:r1, hi:hi + L].T
        c0i, c1i = hi + 3, int(x1) - 2
        inner = dn[r0:r1, c0i:c1i].T
        cstrip = colored[r0:r1, hi + 1:hi + 1 + L].any(axis=1) if colored is not None else None
        off, span, sign = r0, y1 - y0, -1.0
        f0, f1 = -(y1 - off), -(y0 - off)
    maxw = max(6, int(0.015 * max(h, w)))
    src = []
    spine = fr["bottom"] if axis == "x" else fr["left"]
    level = max(0.06, min(0.2, 0.5 * spine["dark"]))
    # At very low resolution the axis line is smeared over two pixel rows and a tick is
    # barely longer than that: also read strips that begin on the line's own outer row
    # (the line's level is removed row by row, so only the ticks stand out).
    src.append(("outward tick marks", _strip_candidates(out[:L], maxw, level)))
    # an inward tick on the frame edge is hidden by the frame line itself, and the frame
    # corners look like ticks: replace whatever sits on the two ends by weak stand-ins
    e0, e1 = (x0 - off, x1 - off) if axis == "x" else (y0 - off, y1 - off)
    inw = [c for c in _strip_candidates(inn, maxw, level, True)
           if abs(c[0] - e0) > 3 and abs(c[0] - e1) > 3]
    full_len = [c[0] for c in _strip_candidates(inn, maxw, level) if c[1] >= inn.shape[0]]
    src.append(("inward tick marks", inw + [(e0, 0.5), (e1, 0.5)] if len(inw) >= 2 else inw))
    gray = (inner > 0.05) & (inner < 0.75)
    src.append(("grid lines", [c for c in _grid_candidates(gray)
                               if abs(c[0] - e0) > 3 and abs(c[0] - e1) > 3]))
    src.append(("tick marks + grid", src[0][1] + src[1][1] + src[2][1]))
    src.append(("outward tick marks (from the axis line row)", _strip_candidates(out_s, maxw, level)))
    src.append(("inward tick marks (from the axis line row)", [
        c for c in _strip_candidates(inn_s, maxw, level, True)
        if abs(c[0] - e0) > 3 and abs(c[0] - e1) > 3]))
    src.append(("tick label positions", _label_candidates(out, L // 2)))
    def cross(strip, rows):
        q = strip[rows[0]:rows[1]]
        if q.size == 0:
            return None
        q = q.mean(axis=0)
        return q - np.median(q)
    profs = {"outward tick marks": cross(out, (0, 2)), "inward tick marks": cross(inn, (0, 2)),
             "grid lines": cross(inner, (0, inner.shape[0])),
             "outward tick marks (from the axis line row)": cross(out_s, (1, 3)),
             "inward tick marks (from the axis line row)": cross(inn_s, (1, 3))}
    best = None
    for name, cands in src:
        if sign > 0:
            cc = sorted(cands)
        else:
            cc = sorted([(-p, s) for p, s in cands])
        blk = None
        if cstrip is not None and name.startswith("inward tick marks"):
            def blk(q, cs=cstrip, sg=sign, fl=full_len):
                i = int(round(sg * q - 0.5))
                return bool(cs[max(0, i - 2):i + 3].any()) or any(abs(sg * q - f) <= 3 for f in fl)
        m = _match(cc, tv, span, f0, f1, blk)
        if m is None:
            continue
        m["method"] = name
        full = (m["n"] >= 3 and m["missing"] == 0 and m["unexplained"] <= (m["n"] - 2) // 2) or \
            (m["n"] == 2 and m["unexplained"] == 0 and m["missing"] == 0 and m["nmajor"] == 2)
        if name == "tick label positions" and (m["n"] < len(tv) or (
                best is not None and best["n"] >= 3)):
            continue
        if full and name != "tick label positions":
            best = m
            break
        rank = (-m["unexplained"] - m["missing"], m["n"])
        if best is None or rank > (-best["unexplained"] - best["missing"], best["n"]):
            best = m
    if best is not None and best["n"] >= (len(tv) + 1) // 2 and (
            best["n"] >= 3 or (best["n"] == 2 and (len(tv) == 2 or best["unexplained"] == 0))):
        a = sign * best["a"]
        b = sign * best["b"] + off
        if best["n"] < len(tv):
            warnings.append("%s axis: %d of %d meta ticks located (%s); %d taken to lie outside "
                            "the frame, %d hidden behind data" % (
                                axis, best["n"], len(tv), best["method"], best["outside"],
                                best["hidden"] + best["missing"]))
        if best["method"] == "tick label positions":
            warnings.append("%s axis: calibrated from tick-label positions, accuracy about "
                            "+-2 px" % axis)
        off_px = 0.0
        prof = profs.get(best["method"])
        if prof is not None:
            off_px, share = snap_offset(prof, [sign * q - 0.5 for q in best["pix"]])
        return {"scale": scale, "a": float(a), "b": float(b) - off_px, "method": best["method"],
                "resid": best["resid"], "n": best["n"], "snap_offset_px": off_px}
    # last resort: first and last tick sit on the frame edges
    warnings.append("%s axis: tick marks not found; ASSUMED first/last tick at the frame "
                    "edges (low confidence)" % axis)
    if len(tv) < 2:
        raise RuntimeError("%s axis needs at least two ticks" % axis)
    if axis == "x":
        a = (x1 - x0) / (tv[-1] - tv[0])
        b = x0 - a * tv[0]
    else:
        a = (y0 - y1) / (tv[-1] - tv[0])
        b = y1 - a * tv[0]
    return {"scale": scale, "a": float(a), "b": float(b), "method": "frame edges (assumed)",
            "resid": float("nan"), "n": 0}


def to_value(cal, pix):
    t = (np.asarray(pix, dtype=float) - cal["b"]) / cal["a"]
    return np.power(10.0, t) if cal["scale"] == "log" else t


def to_pixel(cal, val):
    v = np.asarray(val, dtype=float)
    t = np.log10(np.maximum(v, 1e-300)) if cal["scale"] == "log" else v
    return cal["a"] * t + cal["b"]


# ----------------------------------------------------------------------------- colour masks

MIXED = []   # set by series_alpha(): mask of blended ink, see there


def series_alpha(img, bg, series, interior, keep_mixed=False):
    """-> list of HxW float arrays: coverage of each series' ink (0 outside the interior)."""
    r0, r1, c0, c1 = interior
    sub = img[r0:r1, c0:c1]
    d = bg[None, None, :] - sub
    inks = [bg - np.array(s["rgb"], dtype=np.float32) for s in series]
    neutral = [np.linalg.norm(k - k.mean()) < 30 for k in inks]
    extra = []
    if not any(neutral):
        extra.append(bg - np.array([0.0, 0.0, 0.0], dtype=np.float32))
    al, rs = [], []
    dnorm = np.linalg.norm(d, axis=2)
    chroma = np.linalg.norm(d - d.mean(axis=2, keepdims=True), axis=2)
    for kk, k in enumerate(inks + extra):
        n2 = float((k * k).sum())
        if n2 < 30 ** 2:
            al.append(np.zeros(sub.shape[:2], dtype=np.float32))
            rs.append(np.full(sub.shape[:2], 1e9, dtype=np.float32))
            continue
        a = (d * k).sum(axis=2) / n2
        ac = np.clip(a, 0.0, 1.0)
        res = np.linalg.norm(d - ac[..., None] * k, axis=2)
        res = res + 0.12 * math.sqrt(n2) * np.abs(a - 1.0) * (a > 0.5)
        if kk >= len(inks):
            # the "axis/grid/text" pseudo-ink: JPEG desaturates thin coloured lines, so
            # only pixels with almost no chroma are handed to it
            res = np.where(chroma > 12.0 + 0.06 * dnorm, 1e9, res)
        al.append(ac.astype(np.float32))
        rs.append(res.astype(np.float32))
    R = np.stack(rs)
    A = np.stack(al)
    fit_any = R[:len(inks)].min(axis=0)   # how well the best single series ink explains a pixel
    # neutral inks compete from very low coverage on, so that faint gray (text halos,
    # light grid lines) is not mistaken for a light-coloured series
    isneu = list(neutral) + [True] * len(extra)
    thr = np.array([0.04 if q else 0.18 for q in isneu], dtype=np.float32)[:, None, None]
    R = np.where(A >= thr, R, 1e9)
    win = R.argmin(axis=0)
    rmin = R.min(axis=0)
    out = []
    taken = np.zeros(sub.shape[:2], dtype=bool)
    nnear = np.zeros(sub.shape[:2], dtype=np.int8)
    for i, s in enumerate(series):
        tol = 28.0 + 0.22 * float(np.linalg.norm(inks[i])) * A[i]
        m = (win == i) & (rmin <= tol) & (A[i] >= 0.18)
        taken |= m
        nnear += _dilate(m, 2)
        full = np.zeros(img.shape[:2], dtype=np.float32)
        full[r0:r1, c0:c1] = np.where(m, A[i], 0.0)
        out.append(full)
    # Ink that fits no single series and lies within two pixels of the ink of two
    # different series: both blended in one pixel (the soft edge of a stick lying across
    # a curve; two complementary colours blend to gray). It may hide a line.
    mixed = np.zeros(img.shape[:2], dtype=bool)
    if len(series) > 1:
        mixed[r0:r1, c0:c1] = (~taken) & (nnear >= 2) & (
            (dnorm > 60.0) | ((dnorm > 30.0) & (fit_any > 20.0)))
    if keep_mixed:
        unexpl = np.zeros(img.shape[:2], dtype=bool)
        unexpl[r0:r1, c0:c1] = (~taken) & ((dnorm > 60.0) | ((dnorm > 30.0) & (fit_any > 20.0)))
        MIXED.clear()
        MIXED.append(mixed)
        MIXED.append(unexpl)   # ink no single series explains, wherever it is
    return out, neutral


def remove_grid(alpha, interior, is_row=True):
    """for neutral (black/gray) series: drop thin straight lines spanning most of the
    frame. Only pixels about as faint as the grid line itself go; a dark curve crossing or
    running along the grid line keeps its pixels."""
    r0, r1, c0, c1 = interior
    sub = alpha[r0:r1, c0:c1]
    on = sub > 0
    removed = 0
    for axis in (1, 0):
        frac = on.mean(axis=axis)
        for a, b in _groups(np.flatnonzero(frac > 0.45)):
            if b - a + 1 > 4:
                continue
            blk = sub[a:b + 1, :] if axis == 1 else sub[:, a:b + 1]
            vals = blk[blk > 0]
            level = float(np.median(vals)) if len(vals) else 0.3
            if level > 0.8:
                continue  # as dark as the series itself: a flat stretch of the curve
            cut = min(0.9, level + 0.2)
            blk[blk < cut] = 0.0
            removed += 1
    return removed


def remove_halos(alphas):
    """The soft edge of an upright object (a stick) is a column of faint blended pixels.
    Some blends land near another series' colour and would be read as a tall faint piece
    of that series standing right beside the stick. Remove faint vertical runs that lie
    directly beside strong ink of another series. -> number of pixels removed."""
    if len(alphas) < 2:
        return 0
    removed = 0
    strong = [a > 0.5 for a in alphas]
    for i, al in enumerate(alphas):
        other = np.zeros(al.shape, dtype=bool)
        for j, st in enumerate(strong):
            if j != i:
                other |= st
        beside = np.zeros(al.shape, dtype=bool)
        beside[:, 1:] |= other[:, :-1]
        beside[:, :-1] |= other[:, 1:]
        cand = (al > 0) & (al < 0.45) & beside
        if not cand.any():
            continue
        for x in np.flatnonzero(cand.any(axis=0)):
            rr = np.flatnonzero(cand[:, x])
            for a, b in _groups(rr.tolist()):
                # the whole run of this series' ink in the column must be that faint edge
                lo, hi = a, b
                while lo - 1 >= 0 and al[lo - 1, x] > 0:
                    lo -= 1
                while hi + 1 < al.shape[0] and al[hi + 1, x] > 0:
                    hi += 1
                if b - a + 1 >= 5 and (b - a + 1) >= 0.8 * (hi - lo + 1):
                    al[lo:hi + 1, x] = 0.0
                    removed += hi - lo + 1
    return removed


def find_legend_boxes(dn, ink, interior):
    """light-gray rectangular outlines inside the frame -> list of (r0, r1, c0, c1).
    ink: where any series has ink. A curve or stick passing behind the legend tints the
    outline where it crosses; such a short break does not end the edge."""
    r0, r1, c0, c1 = interior
    sub = dn[r0:r1, c0:c1]
    g = (sub > 0.06) & (sub < 0.6)
    hh, ww = g.shape
    ln, st = _longest_runs(g)
    if ink is not None:
        gi = g | ink[r0:r1, c0:c1]
        ln2, st2 = _longest_runs(gi)
        for r in np.flatnonzero(ln2 > ln):
            a, b = int(st2[r]), int(st2[r] + ln2[r])
            idx = np.flatnonzero(g[r, a:b])
            if len(idx) < 20:
                continue
            a, b = a + int(idx[0]), a + int(idx[-1]) + 1
            if b - a > ln[r] and g[r, a:b].mean() >= 0.75:
                ln[r], st[r] = b - a, a
    # a legend edge keeps a margin to the frame; a grid line runs from side to side
    rows = [(r, int(st[r]), int(st[r] + ln[r] - 1)) for r in range(hh)
            if ln[r] >= 20 and (ln[r] < 0.75 * ww or (st[r] >= 3 and st[r] + ln[r] <= ww - 3))]
    boxes = []
    used = set()
    for i, (ra, sa, ea) in enumerate(rows):
        if i in used:
            continue
        for j in range(len(rows) - 1, i, -1):
            rb, sb, eb = rows[j]
            if rb - ra < 12 or abs(sa - sb) > 3 or abs(ea - eb) > 3:
                continue
            # vertical sides must also be mostly light-gray
            lc = g[ra:rb + 1, max(0, sa - 3):sa + 2].any(axis=1).mean()
            rc = g[ra:rb + 1, ea - 1:ea + 4].any(axis=1).mean()
            probes = [g[max(0, ra - 1):ra + 2, max(0, sa - 9):max(0, sa - 4)],
                      g[max(0, ra - 1):ra + 2, ea + 5:ea + 10],
                      g[max(0, rb - 1):rb + 2, max(0, sa - 9):max(0, sa - 4)],
                      g[max(0, rb - 1):rb + 2, ea + 5:ea + 10],
                      g[max(0, ra - 9):max(0, ra - 4), max(0, sa - 2):sa + 2],
                      g[rb + 5:rb + 10, max(0, sa - 2):sa + 2],
                      g[max(0, ra - 9):max(0, ra - 4), ea - 1:ea + 3],
                      g[rb + 5:rb + 10, ea - 1:ea + 3]]
            # a line "runs on" when the probe holds a stretch along the edge direction
            runs_on = 0
            for qi, q in enumerate(probes):
                if not q.size:
                    continue
                along = q.sum(axis=1) if qi < 4 else q.sum(axis=0)
                if along.max() >= 4:
                    runs_on += 1
            if lc > 0.7 and rc > 0.7 and runs_on <= 5:
                boxes.append((r0 + ra, r0 + rb + 1, c0 + max(0, sa - 3), c0 + min(ww, ea + 4)))
                used.update(k for k, (r, _, _) in enumerate(rows) if ra <= r <= rb)
                break
    return boxes


def remove_swatches(alphas, interior, boxes):
    """Legend without a frame: the sample lines of the series are flat, equally long and
    stacked above each other. Remove them (needs >= 2 series to be sure)."""
    r0, r1, c0, c1 = interior
    if len(alphas) < 2:
        return 0
    cands = []
    for i, al in enumerate(alphas):
        on = al[r0:r1, c0:c1] > 0
        br = on.copy()
        for sft in range(1, 5):
            br[:, sft:] |= on[:, :-sft]
        ln, st = _longest_runs(br)
        rows = np.flatnonzero((ln >= 16) & (ln <= 0.25 * (c1 - c0) + 4))
        for a, b in _groups(rows.tolist()):
            if b - a + 1 > 8:
                continue
            k = a + int(ln[a:b + 1].argmax())
            s0, e0 = int(st[k]), int(st[k] + ln[k] - 1) - 4
            # must be isolated left and right (a curve continues, a swatch does not)
            lft = on[max(0, a - 3):b + 4, max(0, s0 - 4):s0].any()
            rgt = on[max(0, a - 3):b + 4, e0 + 1:e0 + 5].any()
            if lft or rgt:
                continue
            cands.append((i, a, b, s0, e0))
    removed = 0
    for n, (i, a, b, s0, e0) in enumerate(cands):
        mates = [c for c in cands if c[0] != i and abs(c[3] - s0) <= 3 and abs(c[4] - e0) <= 3
                 and abs(c[1] - a) >= 6]
        if not mates:
            continue
        h = 6
        alphas[i][r0 + max(0, a - h):r0 + b + h + 1, c0 + max(0, s0 - 1):c0 + e0 + 2] = 0.0
        removed += 1
    return removed


def _dilate(mask, n):
    m = mask.copy()
    for _ in range(n):
        q = m.copy()
        q[1:, :] |= m[:-1, :]
        q[:-1, :] |= m[1:, :]
        q[:, 1:] |= m[:, :-1]
        q[:, :-1] |= m[:, 1:]
        m = q
    return m


def under_legend(img, bg, series, box, face_alpha=0.8):
    """matplotlib draws the legend face with 80 % opacity, so ink behind it keeps 20 % of
    its contrast. Undo that for the faint pixels; full-strength pixels are legend content."""
    q0, q1, q2, q3 = box[0] + 2, box[1] - 2, box[2] + 2, box[3] - 2
    if q1 - q0 < 4 or q3 - q2 < 4:
        return None
    sub = img[q0:q1, q2:q3]
    diff = np.abs(bg[None, None, :] - sub).max(axis=2)
    strong = _dilate(diff > 64, 1)
    un = bg[None, None, :] + (sub - bg[None, None, :]) / (1.0 - face_alpha)
    un = np.clip(un, 0, 255)
    un[strong] = bg
    tmp = img.copy()
    tmp[q0:q1, q2:q3] = un
    al, _ = series_alpha(tmp, bg, series, (q0, q1, q2, q3))
    return al, (q0, q1, q2, q3), strong


# ----------------------------------------------------------------------------- line tracing

def _column_runs(col, occ=None, legend=None):
    """col: 1-D alpha. -> list of [top, bot, centroid, mass]. Holes of one pixel are
    bridged, and so are holes that are completely covered by another object (occ)."""
    idx = np.flatnonzero(col > 0)
    if len(idx) == 0:
        return []
    runs = []
    a = b = idx[0]
    through = False   # stitched across an occluder with only a scrap of ink on one side
    piece = 1         # length of the current unbroken piece
    weak = False
    for i in idx[1:]:
        if i - b <= 2:
            b = i
            piece += 1
        elif occ is not None and occ[b + 1:i].all():
            # Behind legend text both pieces are the same line. Across another series
            # the far piece is often just that series' edge pixels: do not trust it.
            if piece < 3 or legend is None or not legend[b + 1:i].all():
                weak = True
            b = i
            piece = 1
            through = True
        else:
            runs.append((a, b, through and (weak or piece < 3)))
            a = b = i
            through = weak = False
            piece = 1
    runs.append((a, b, through and (weak or piece < 3)))
    out = []
    for a, b, through in runs:
        wts = col[a:b + 1]
        m = float(wts.sum())
        out.append([int(a), int(b), float((np.arange(a, b + 1) * wts).sum() / m), m, through])
    return out


def build_tracks(alpha, c0, c1, occ=None, legend=None):
    tracks = []
    active = []  # indices of tracks whose last column is x-1
    for x in range(c0, c1):
        runs = _column_runs(alpha[:, x], None if occ is None else occ[:, x],
                            None if legend is None else legend[:, x])
        new_active = []
        if runs:
            touch = {}
            for ri, r in enumerate(runs):
                for ti in active:
                    last = tracks[ti]["runs"][-1]
                    if r[0] <= last[1] + 2 and last[0] <= r[1] + 2:
                        touch.setdefault(ri, []).append(ti)
            cnt = {}
            for ri, tis in touch.items():
                for ti in tis:
                    cnt[ti] = cnt.get(ti, 0) + 1
            for ri, r in enumerate(runs):
                tis = touch.get(ri, [])
                if len(tis) == 1 and cnt[tis[0]] == 1:
                    tracks[tis[0]]["runs"].append(r)
                    tracks[tis[0]]["x1"] = x
                    new_active.append(tis[0])
                else:
                    tracks.append({"x0": x, "x1": x, "runs": [r]})
                    new_active.append(len(tracks) - 1)
        active = new_active
    return tracks


def _end_slope(tr, at_end):
    rs = tr["runs"]
    n = min(len(rs), 6)
    if n < 3:
        return 0.0
    seg = rs[-n:] if at_end else rs[:n]
    return (seg[-1][2] - seg[0][2]) / (n - 1)


def choose_chain(tracks, thickness, boxes=(), occ=None):
    """maximum-coverage chain of tracks that stays continuous."""
    order = sorted(range(len(tracks)), key=lambda i: (tracks[i]["x0"], tracks[i]["x1"]))
    reach = max(6.0, 4.0 * thickness + 2.0)
    # a dotted / short-dashed line: most of its ink sits in short separate pieces
    # (fragments recovered from behind a legend do not count)
    def boxed(t):
        r = t["runs"][0]
        return any(b[0] <= r[2] < b[1] and b[2] <= t["x0"] < b[3] for b in boxes)
    free = [t for t in tracks if not boxed(t)]
    tot = sum(len(t["runs"]) for t in free)
    short = sorted([t for t in free if len(t["runs"]) <= reach], key=lambda t: t["x0"])
    # ...and it has no long unbroken stretch (slivers of a solid curve that peeks out
    # from under another one come with long visible stretches elsewhere)
    longest = max([len(t["runs"]) for t in free] or [0])
    dotted = bool(len(short) >= 8 and sum(len(t["runs"]) for t in short) > 0.55 * tot
                  and longest <= 5 * reach)
    inbox = [boxed(t) for t in tracks]
    best = {}
    prev = {}
    for oi, i in enumerate(order):
        ti = tracks[i]
        gain = (ti["x1"] - ti["x0"] + 1)
        mass = sum(r[3] for r in ti["runs"]) / max(1.0, thickness)
        gain = 0.5 * gain + 0.5 * min(mass, 2.0 * gain)
        b, p = gain, None
        fi = ti["runs"][0]
        for oj in range(oi):
            j = order[oj]
            tj = tracks[j]
            ov = tj["x1"] - ti["x0"] + 1
            if ov > 0:
                # a steep line cut in two by a crossing object: tracks overlap a few columns
                if ov > 8 or ov >= len(ti["runs"]) or ov >= len(tj["runs"]) or ti["x1"] <= tj["x1"] \
                        or ti["x0"] <= tj["x0"]:
                    continue
                lj = tj["runs"][-ov - 1]
                gap = 0
            else:
                ov = 0
                gap = ti["x0"] - tj["x1"] - 1
                lj = tj["runs"][-1]
            if fi[0] > lj[1]:
                dy, g0, g1 = fi[0] - lj[1], lj[1] + 1, fi[0]
            elif lj[0] > fi[1]:
                dy, g0, g1 = lj[0] - fi[1], fi[1] + 1, lj[0]
            else:
                dy, g0, g1 = 0.0, 0, 0
            # steep at the break: by the slope of the centroids, or (next to a turning
            # point, where centroids hardly move) by a run several line widths tall
            steep = max(abs(_end_slope(tj, True)), abs(_end_slope(ti, False))) >= 2.0 or max(
                lj[1] - lj[0] + 1, fi[1] - fi[0] + 1) >= 3.0 * thickness + 2.0
            if dy > 2 and gap <= 12 and occ is not None and steep:
                # a steep line whose middle is hidden by something standing in these
                # columns (a stick, a crossing curve): the vertical break is not a jump.
                # Every column in between must be covered over the whole height of the
                # break, and so must one of the two end columns when they are adjacent.
                def covered(xc):
                    seg = occ[g0:g1, xc]
                    return bool(seg.size and seg.mean() >= 0.8)
                mid = [covered(xc) for xc in range(tj["x1"] + 1, ti["x0"])]
                if (mid and all(mid)) or (not mid and (covered(tj["x1"]) or covered(ti["x0"]))):
                    dy = 0.0
            sl = max(abs(_end_slope(tj, True)), abs(_end_slope(ti, False)))
            allow = 2.0 + (1.0 + 1.5 * sl) * (gap + ov)
            pieces = dotted and len(ti["runs"]) <= reach and len(tj["runs"]) <= reach \
                and not inbox[i] and not inbox[j]
            if pieces and gap < reach:
                # two short pieces of a dotted or dashed line: the next one lies within
                # reach in any direction
                allow = max(allow, math.sqrt(reach * reach - gap * gap))
            excess = max(0.0, dy - allow)
            per_col = 0.25
            if 3 < gap <= 150 and occ is not None and not dotted and excess == 0.0:
                # the straight path across the gap lies behind something: cheap to bridge
                qq = np.arange(1, gap + 1)
                yy = np.rint(lj[2] + (fi[2] - lj[2]) * qq / float(gap + 1)).astype(int)
                yy = np.clip(yy, 1, occ.shape[0] - 2)
                xx = tj["x1"] + qq
                hid = int((occ[yy - 1, xx] | occ[yy, xx] | occ[yy + 1, xx]).sum())
                if hid >= 0.7 * gap:
                    per_col = 0.05
            cost = (0.15 + 0.12 * gap if pieces else 0.3 + per_col * gap) + 2.5 * excess + 0.8 * ov
            v = best[j] + gain - cost
            if v > b:
                b, p = v, j
        best[i] = b
        prev[i] = p
    if not best:
        return []
    i = max(best, key=lambda k: best[k])
    chain = []
    while i is not None:
        chain.append(i)
        i = prev[i]
    return chain[::-1]


def marker_vertices(cols, thick):
    """Markers sit on the vertices of the plotted polyline and thicken the ink there.
    For each marker, fit the clean line on both sides and intersect: that is the vertex.
    -> ({column: [(x, y), ...]}, number of markers). Columns mapped to [] are dropped."""
    n = len(cols)
    if n < 20:
        return {}, 0
    xs = np.array([c[0] for c in cols])
    top = np.array([c[1][0] for c in cols], dtype=float)
    bot = np.array([c[1][1] for c in cols], dtype=float)
    cen = np.array([c[1][2] for c in cols], dtype=float) + 0.5
    mass = np.array([c[1][3] for c in cols], dtype=float)
    contig = np.diff(xs) == 1
    sl = np.zeros(n)
    for i in range(n):
        a, b = max(0, i - 3), min(n - 1, i + 3)
        if xs[b] - xs[a] == b - a and b > a:
            sl[i] = (cen[b] - cen[a]) / (b - a)
    excess = mass - thick * np.sqrt(1 + sl ** 2)
    flag = excess > max(1.5, 0.9 * thick)
    idx = np.flatnonzero(flag)
    groups = []
    for i in idx:
        if groups and i - groups[-1][1] <= 2 and xs[i] - xs[groups[-1][1]] == i - groups[-1][1]:
            groups[-1][1] = i
        else:
            groups.append([i, i])
    marks = []
    for a, b in groups:
        wdt = b - a + 1
        if wdt < max(4, 2 * thick + 1) or wdt > 60:
            continue
        la, rb = a - 1, b + 1
        if la >= 0 and rb < n and xs[rb] - xs[la] == rb - la:
            chord = cen[la] + (cen[rb] - cen[la]) * (np.arange(a, b + 1) - la) / float(rb - la)
        elif la >= 0 and xs[b] - xs[la] == b - la:
            chord = np.full(wdt, cen[la])
        elif rb < n and xs[rb] - xs[a] == rb - a:
            chord = np.full(wdt, cen[rb])
        else:
            continue
        above = chord - top[a:b + 1] - thick / 2.0
        below = bot[a:b + 1] + 1 - chord - thick / 2.0
        need = max(1.0, 0.5 * thick)
        ext = float(np.median(above) + np.median(below) + thick)
        if np.median(above) >= need and np.median(below) >= need and ext <= 1.6 * wdt + 2:
            marks.append((a, b))
    if len(marks) < 3:
        return {}, 0
    wd = np.array([b - a + 1 for a, b in marks], dtype=float)
    if wd.std() > 0.5 * wd.mean() + 1.0:
        return {}, 0
    inmark = np.zeros(n, dtype=bool)
    for a, b in marks:
        inmark[max(0, a - 1):b + 2] = True
    fixed = {}

    def side_fit(i0, step):
        px, py = [], []
        i = i0
        while 0 <= i < n and len(px) < 9:
            if inmark[i] or abs(xs[i] - xs[i0]) != abs(i - i0):
                break
            px.append(xs[i] + 0.5)
            py.append(cen[i])
            i += step
        if len(px) >= 3:
            return np.polyfit(px, py, 1)
        return None

    for a, b in marks:
        cx = (xs[a] + xs[b] + 1) / 2.0
        lf = side_fit(a - 2, -1) if a - 2 >= 0 else None
        rf = side_fit(b + 2, 1) if b + 2 < n else None
        lo, hi = max(0, a - 1), min(n - 1, b + 1)
        cy = float(np.median(cen[a:b + 1]))
        if lf is not None and rf is not None:
            if abs(lf[0] - rf[0]) > 1e-3:
                vx = (rf[1] - lf[1]) / (lf[0] - rf[0])
            else:
                vx = cx
            if not (xs[a] - 1 <= vx <= xs[b] + 2):
                vx = cx
                vy = 0.5 * (np.polyval(lf, vx) + np.polyval(rf, vx))
            else:
                vy = float(np.polyval(lf, vx))
            for i in range(lo, hi + 1):
                xc = xs[i] + 0.5
                pts = [(xc, float(np.polyval(lf if xc < vx else rf, xc)))]
                if xs[i] <= vx < xs[i] + 1:
                    pts.append((float(vx), float(vy)))
                    pts.sort()
                fixed[int(xs[i])] = pts
        elif (lf is None and rf is not None and a <= 2) or (rf is None and lf is not None and b >= n - 3):
            # first / last marker of the series: the data start (end) at the marker's own
            # centre, taken as the ink centroid of the blob; from there a straight line to
            # the first clean column
            first = lf is None
            mm = mass[a:b + 1]
            vx = float(((xs[a:b + 1] + 0.5) * mm).sum() / mm.sum())
            vy = float((cen[a:b + 1] * mm).sum() / mm.sum())
            kc = b + 2 if first else a - 2
            if not (0 <= kc < n):
                continue
            xc0, yc0 = xs[kc] + 0.5, cen[kc]
            rng_ = range(0, kc) if first else range(kc + 1, n)
            for i in rng_:
                xc = xs[i] + 0.5
                if (first and xc < vx) or (not first and xc > vx):
                    fixed[int(xs[i])] = []
                else:
                    fixed[int(xs[i])] = [(xc, vy + (yc0 - vy) * (xc - vx) / (xc0 - vx))]
            kv = int(np.clip(np.searchsorted(xs, int(math.floor(vx))), 0, n - 1))
            fixed.setdefault(int(xs[kv]), []).append((vx, vy))
    for k in fixed:
        fixed[k] = sorted(fixed[k])
    return fixed, len(marks)


def _side(r, o, thick):
    """where the neighbouring column's ink sits relative to this column's run."""
    if o is None:
        return None
    hgt = r[1] - r[0] + 1
    if hgt <= thick + 3.5:
        return "flat"
    mid = (r[0] + r[1] + 1) / 2.0
    oc = (o[0] + o[1] + 1) / 2.0
    if abs(oc - mid) < 0.3 * (hgt / 2.0):
        return "mid"
    return "bot" if oc >= mid else "top"


def spike_apexes(cols, thick, fixed):
    """Column centroids, joined linearly, already follow a steep monotone line. Only a
    turning point narrower than a few columns needs help: there each centroid sits at
    mid-height of a tall run and the peak would be cut short. A peak shows as a short
    plateau in the upper ink envelope with the envelope dropping on both sides (a valley:
    the same on the lower envelope); its apex goes half a line width inside the envelope.
    -> ({col: (x, y) or None, replacing the centroid}, {col: (x, y) added after it})"""
    n = len(cols)
    apex, after = {}, {}
    if n < 5:
        return apex, after
    xs = [c[0] for c in cols]
    half = thick / 2.0
    wmax = int(max(4, 2 * thick + 3))
    step = thick + 2.5
    for sign in (1, -1):
        # env: upper envelope for peaks; mirrored lower envelope for valleys
        env = [c[1][0] if sign == 1 else -(c[1][1]) for c in cols]
        for c in range(1, n - 1):
            e = env[c]
            if env[c - 1] < e or env[c + 1] <= e:
                continue  # not the first lowest column of a local extremum
            i = c
            while i - 1 >= 1 and xs[i - 1] == xs[i] - 1 and e <= env[i - 1] <= e + step:
                i -= 1
            j = c
            while j + 1 < n - 1 and xs[j + 1] == xs[j] + 1 and e <= env[j + 1] <= e + step:
                j += 1
            if env[i - 1] < e or env[j + 1] < e:
                continue
            ok = (j - i + 1 <= wmax and xs[i - 1] == xs[i] - 1 and xs[j + 1] == xs[j] + 1
                  and env[i - 1] - e > step and env[j + 1] - e > step
                  and not any(xs[k] in fixed for k in range(i, j + 1))
                  # a run stitched together across another object says nothing about
                  # where the line turns
                  and not all(len(cols[k][1]) > 4 and cols[k][1][4] for k in range(i, j + 1)))
            if not ok:
                continue
            y = (e + half) if sign == 1 else (-e + 1 - half)
            cen = float(np.mean([cols[k][1][2] for k in range(i, j + 1)])) + 0.5
            if abs(cen - y) <= 1.5:
                continue
            ks = [k for k in range(i, j + 1) if env[k] <= e + 1
                  and not (len(cols[k][1]) > 4 and cols[k][1][4])] or \
                [k for k in range(i, j + 1) if env[k] <= e + 1]
            xa = float(np.mean([xs[k] for k in ks])) + 0.5
            if len(ks) == 1:
                apex[xs[ks[0]]] = (xa, y)
            else:
                kk = max(k for k in ks if xs[k] + 0.5 <= xa)
                after[xs[kk]] = (xa, y)
                for k in ks:
                    if abs(xs[k] + 0.5 - xa) < 0.75:
                        apex[xs[k]] = None
    return apex, after


def edge_vertices(cols, thick, skip, occ=None, boxes=()):
    """A column centroid is the centre line at the middle of its column. Joined linearly,
    centroids cut the corner wherever the slope changes within about one column: the foot
    and the shoulder of a sharp peak. The ink mass of a column gives the slope there
    (mass = thickness * sqrt(1 + slope^2)), so every clean column also says where the
    line crosses its left and right edge.
    -> {col: y (pixel-index units) on the boundary between col and col+1}, only where
    that differs from the straight join of the two centroids."""
    n = len(cols)
    est = {}
    for k in range(1, n - 1):
        x, r = cols[k]
        if cols[k - 1][0] != x - 1 or cols[k + 1][0] != x + 1 or x in skip:
            continue
        if len(r) > 4 and r[4]:
            continue
        if occ is not None and occ[max(0, r[0] - 1):r[1] + 2, x].any():
            continue
        if any(c <= x <= d and r[0] <= b and r[1] >= a for a, b, c, d in boxes):
            continue
        a, b, cen = cols[k - 1][1][2], cols[k + 1][1][2], r[2]
        if (cen - a) * (b - cen) < 0:
            continue  # turning point: handled by spike_apexes
        ratio = r[3] / thick
        s = math.sqrt(max(0.0, ratio * ratio - 1.0))
        s = min(s, float(r[1] - r[0] + 1), 2.0 * max(abs(cen - a), abs(b - cen)))
        sg = 1.0 if b >= a else -1.0
        est[k] = (cen - sg * s / 2.0, cen + sg * s / 2.0, s)
    out = {}
    for k in range(n - 1):
        x = cols[k][0]
        if cols[k + 1][0] != x + 1 or x in skip or cols[k + 1][0] in skip:
            continue
        c = []
        if k in est:
            c.append((est[k][1], est[k][2]))
        if k + 1 in est:
            c.append((est[k + 1][0], est[k + 1][2]))
        if not c or (len(c) == 1 and c[0][1] < 1.0):
            continue
        ya, yb = cols[k][1][2], cols[k + 1][1][2]
        y = float(np.clip(np.mean([v for v, _ in c]), min(ya, yb), max(ya, yb)))
        if abs(y - (ya + yb) / 2.0) > 0.3:
            out[x] = y
    return out


def clean_crossings(cols, occ, thick):
    """Where another object crosses, a few stray pixels can pull a column's centroid off
    the line. In such columns, if the centroid leaves the straight line between the clean
    columns on both sides, use that line instead. Edits cols in place; -> count."""
    if occ is None or len(cols) < 5:
        return 0
    n = len(cols)
    hh = occ.shape[0]
    flag = np.zeros(n, dtype=bool)
    for k, (x, r) in enumerate(cols):
        flag[k] = bool(occ[max(0, r[0] - 1):min(hh, r[1] + 2), x].any())
    count = 0
    k = 0
    while k < n:
        if not flag[k]:
            k += 1
            continue
        j = k
        while j + 1 < n and flag[j + 1]:
            j += 1
        if j - k + 1 <= 12 and k >= 2 and j + 2 < n and cols[j + 2][0] - cols[k - 2][0] == j - k + 4:
            xa = 0.5 * (cols[k - 1][0] + cols[k - 2][0])
            ya = 0.5 * (cols[k - 1][1][2] + cols[k - 2][1][2])
            xb = 0.5 * (cols[j + 1][0] + cols[j + 2][0])
            yb = 0.5 * (cols[j + 1][1][2] + cols[j + 2][1][2])
            dev = []
            for q in range(k, j + 1):
                x = cols[q][0]
                yi = ya + (yb - ya) * (x - xa) / (xb - xa)
                if abs(cols[q][1][2] - yi) > max(2.0, thick):
                    dev.append((q, x, yi))
            # one or two columns jumping out is stray ink; more than that is a real feature
            # of the curve (a peak with something crossing it) and is left alone
            if len(dev) <= 2:
                for q, x, yi in dev:
                    h2 = max(1, int(round(thick / 2.0)))
                    cols[q] = (x, [int(round(yi)) - h2 + 1, int(round(yi)) + h2 - 1 if h2 > 1
                                   else int(round(yi)), float(yi), float(thick), False])
                    count += 1
        k = j + 1
    return count


def _hidden_peak(cols, n, occ, half):
    """cols[n] and cols[n+1] are the last and first visible columns around a short break.
    If the line rises steeply into the break from both sides (or falls into it from both
    sides) and the break is covered by another object at that level, the turning point is
    hidden there. -> (x, y) of the estimated turning point, or None.
    The estimate is the parabola through both ends with the gentler of the two end slopes,
    never beyond the edge of the covering object (past it the line would be visible)."""
    if occ is None or n < 2 or n + 3 >= len(cols):
        return None
    xa, xb = cols[n][0], cols[n + 1][0]
    if cols[n - 2][0] != xa - 2 or cols[n + 3][0] != xb + 2 or xb - xa < 2:
        return None
    ya, yb = cols[n][1][2], cols[n + 1][1][2]
    sa = (ya - cols[n - 2][1][2]) / 2.0        # rows per column, towards the break
    sb = (cols[n + 3][1][2] - yb) / 2.0        # away from the break
    for sign in (1.0, -1.0):                   # 1: a peak (rows decrease upwards), -1: a valley
        if not (sign * sa < -1.5 and sign * sb > 1.5):
            continue
        rise = min(abs(sa), abs(sb)) * (xb - xa) / 4.0
        tip = (min(ya, yb) - rise) if sign > 0 else (max(ya, yb) + rise)
        lim = None
        hh = occ.shape[0]
        for x in range(xa + 1, xb):
            r = int(round(min(ya, yb) if sign > 0 else max(ya, yb)))
            r = min(max(r, 0), hh - 1)
            # the covering object must be there at the level where the line disappears
            k = r
            while 0 <= k < hh and not occ[k, x] and abs(k - r) < 6:
                k += 1 if sign > 0 else -1
            if not (0 <= k < hh) or not occ[k, x]:
                return None
            while 0 <= k - int(sign) < hh and occ[k - int(sign), x]:
                k -= int(sign)
            edge = k + (half if sign > 0 else 1.0 - half)
            lim = edge if lim is None else (min(lim, edge) if sign > 0 else max(lim, edge))
        if lim is None:
            return None
        tip = max(tip, lim) if sign > 0 else min(tip, lim)
        if (sign > 0 and tip >= min(ya, yb) - 1.0) or (sign < 0 and tip <= max(ya, yb) + 1.0):
            return None
        # where the two end tangents meet, kept inside the break
        den = sa - sb
        xt = (xa + xb) / 2.0 if abs(den) < 1e-6 else ((yb - ya) + sa * xa - sb * xb) / den
        xt = min(max(xt, xa + 0.75), xb - 0.75)
        return (float(xt) + 0.5, float(tip) + 0.5)
    return None


def trace_line(alpha, interior, report, occ=None, boxes=(), legend=None):
    """-> (xs_pix, ys_pix, open_gaps) in continuous pixel-edge coordinates, sorted by x.
    Short breaks (dashes, a crossing line) are bridged linearly; longer ones are returned
    in open_gaps [(col_from, col_to)] for resolve_gaps()."""
    r0, r1, c0, c1 = interior
    tracks = build_tracks(alpha, c0, c1, occ, legend)
    if not tracks:
        return np.array([]), np.array([]), []
    ms = np.array([r[3] for t in tracks if len(t["runs"]) >= 8 for r in t["runs"][2:-2]],
                  dtype=float)
    if len(ms) < 10:
        ms = np.array([r[3] for t in tracks for r in t["runs"]], dtype=float)
    thick = float(max(0.8, np.percentile(ms, 20)))
    chain = choose_chain(tracks, thick, boxes, occ)
    bycol = {}
    for ti in chain:
        t = tracks[ti]
        for k, r in enumerate(t["runs"]):
            x = t["x0"] + k
            if x in bycol:
                q = bycol[x]
                m = q[3] + r[3]
                bycol[x] = [min(q[0], r[0]), max(q[1], r[1]), (q[2] * q[3] + r[2] * r[3]) / m, m,
                            True]
            else:
                bycol[x] = r
    cols = sorted(bycol.items())
    fixed_cross = clean_crossings(cols, occ, thick)
    if fixed_cross:
        report["columns_corrected_at_crossings"] = fixed_cross
    report["line_width_px"] = thick
    fixed, nmark = marker_vertices(cols, thick)
    if nmark:
        report["markers_detected"] = nmark
    xs, ys = [], []
    open_gaps, bridged = [], 0
    inferred = []
    half = thick / 2.0
    apex, apex_after = spike_apexes(cols, thick, fixed)
    skip = set(fixed) | set(apex) | set(apex_after)
    edges = edge_vertices(cols, thick, skip, occ, boxes) if EDGE_VERTICES else {}
    if edges:
        report["edge_vertices_added"] = len(edges)
    short = max(6.0, 4.0 * thick + 2.0)
    for n, (x, r) in enumerate(cols):
        top, bot, cen = r[0], r[1], r[2]
        hgt = bot - top + 1
        pr = cols[n - 1][1] if n > 0 and cols[n - 1][0] == x - 1 else None
        nx = cols[n + 1][1] if n + 1 < len(cols) and cols[n + 1][0] == x + 1 else None
        if x in fixed:
            for fx, fy in fixed[x]:
                xs.append(fx)
                ys.append(fy)
        else:
            if x in apex:
                if apex[x] is not None:
                    xs.append(apex[x][0])
                    ys.append(apex[x][1])
            else:
                xs.append(x + 0.5)
                ys.append(cen + 0.5)
            if x in apex_after:
                xs.append(apex_after[x][0])
                ys.append(apex_after[x][1])
        if x in edges:
            xs.append(x + 1.0)
            ys.append(edges[x] + 0.5)
        if n + 1 < len(cols) and cols[n + 1][0] > x + 1:
            xa, xb = x, cols[n + 1][0]
            if xb - xa - 1 <= short:
                ya, yb = ys[-1], cols[n + 1][1][2] + 0.5
                bridged += 1
                cap = _hidden_peak(cols, n, occ, half)
                if cap is not None:
                    # the line climbs into an occluder from both sides: its turning
                    # point is behind it. Estimated, and reported as such.
                    xs.append(cap[0])
                    ys.append(cap[1])
                    inferred.append(cap[0])
                else:
                    for g in range(xa + 1, xb):
                        xs.append(g + 0.5)
                        ys.append(ya + (yb - ya) * (g - xa) / float(xb - xa))
            else:
                open_gaps.append((xa + 1, xb - 1))
    report["observed_columns"] = len(cols)
    report["short_breaks_bridged"] = bridged
    if inferred:
        report["peaks_inferred_behind_other_series_px"] = [round(float(v), 1) for v in inferred]
    o = np.argsort(np.array(xs), kind="stable")
    return np.array(xs)[o], np.array(ys)[o], open_gaps


def _slope_at(px, py, x, lo, hi):
    m = (px >= x + lo) & (px <= x + hi)
    if m.sum() < 3:
        return None
    return float(np.polyfit(px[m], py[m], 1)[0])


def resolve_gaps(traces, alphas, boxes, interior, reports):
    """Fill what can be justified, leave the rest open.
    traces: {i: [px, py, open_gaps, width]} for line series. A span where series i has no
    ink but both ends sit on series j is taken to run underneath j (j was drawn on top)."""
    r0, r1, c0, c1 = interior
    for i, tr in traces.items():
        px, py, gaps, wi = tr
        notes = []
        if len(px) < 4:
            continue
        addx, addy, still = [], [], []

        def on_other(j, x, y):
            qx, qy, _, wj = traces[j]
            if len(qx) < 4 or x < qx[0] or x > qx[-1]:
                return False
            return abs(float(np.interp(x, qx, qy)) - y) <= 1.5 + 0.5 * (wi + wj)

        for (a, b) in gaps:
            ia = int(np.searchsorted(px, a)) - 1
            ib = int(np.searchsorted(px, b + 1))
            if ia < 0 or ib >= len(px):
                still.append((a, b))
                continue
            done = False
            for j in traces:
                if j == i:
                    continue
                if on_other(j, px[ia], py[ia]) and on_other(j, px[ib], py[ib]):
                    qx, qy = traces[j][0], traces[j][1]
                    par = True
                    for xe, lo_, hi_ in ((px[ia], -4.2, 0), (px[ib], 0, 4.2)):
                        s1 = _slope_at(px, py, xe, lo_, hi_)
                        s2 = _slope_at(qx, qy, xe, lo_, hi_)
                        if s1 is None or s2 is None or abs(math.atan(s1) - math.atan(s2)) > 0.35:
                            par = False
                    if not par:
                        continue
                    m = (qx > px[ia]) & (qx < px[ib])
                    if m.sum() >= 0.5 * (b - a + 1):
                        addx.extend(qx[m].tolist())
                        addy.extend(qy[m].tolist())
                        notes.append((a, b, "taken from series %r, which is drawn on top of it"
                                      % reports[j]["name"]))
                        done = True
                        break
            if done:
                continue
            hidden = 0
            for g in range(a, b + 1):
                yy = py[ia] + (py[ib] - py[ia]) * (g + 0.5 - px[ia]) / (px[ib] - px[ia])
                ri = int(min(max(yy, r0), r1 - 1))
                occ = any(alphas[j][max(r0, ri - 2):ri + 3, g].any() for j in range(len(alphas)) if j != i)
                occ = occ or any(bx[0] <= ri < bx[1] and bx[2] <= g < bx[3] for bx in boxes)
                hidden += 1 if occ else 0
            if (b - a + 1) <= 40 and hidden >= 0.5 * (b - a + 1):
                for g in range(a, b + 1):
                    addx.append(g + 0.5)
                    addy.append(py[ia] + (py[ib] - py[ia]) * (g + 0.5 - px[ia]) / (px[ib] - px[ia]))
                notes.append((a, b, "straight-line interpolation across a span hidden by another object"))
            else:
                still.append((a, b))
                notes.append((a, b, "NOT filled: no ink visible"))
        # ends: the curve emerges from underneath another series. Either its first visible
        # point already lies on the other curve, or - when the other one is thick or carries
        # markers - its own direction, continued for a few pixels, runs into the other curve.
        for end in (0, -1):
            x, y = px[end], py[end]
            sgn = -1.0 if end == 0 else 1.0
            lo, hi = (0, 4.2) if end == 0 else (-4.2, 0)
            si_ = _slope_at(px, py, x, lo, hi)
            for j in traces:
                if j == i:
                    continue
                qx, qy, wj = traces[j][0], traces[j][1], traces[j][3]
                if len(qx) < 4 or si_ is None:
                    continue
                mx = my = None
                if on_other(j, x, y):
                    sj_ = _slope_at(qx, qy, x, lo, hi)
                    if sj_ is not None and abs(math.atan(si_) - math.atan(sj_)) <= 0.35:
                        mx, my = x, y
                else:
                    sl_ = _slope_at(px, py, x, *((0, 8.5) if end == 0 else (-8.5, 0)))
                    for d in range(1, 11):
                        xe = x + sgn * d
                        ye = y + (sl_ if sl_ is not None else si_) * sgn * d
                        if xe < qx[0] or xe > qx[-1]:
                            break
                        yj = float(np.interp(xe, qx, qy))
                        if abs(yj - ye) <= 1.5 + 0.5 * (wi + wj):
                            sj_ = _slope_at(qx, qy, xe, -4.2, 4.2)
                            if sj_ is not None and abs(math.atan(si_) - math.atan(sj_)) <= 0.6:
                                mx, my = xe, yj
                            break
                if mx is None:
                    continue
                m = (qx < mx - 0.5) if end == 0 else (qx > mx + 0.5)
                if m.sum() < 5:
                    continue
                # Only a long hidden stretch is inferred. A short one cannot be told apart
                # from a curve that simply ends where it meets the other one.
                reach = float(qx[m].max() - qx[m].min())
                if reach < max(30.0, 0.08 * (c1 - c0)):
                    continue
                if mx != x:
                    for d in range(1, int(abs(mx - x)) + 1):
                        addx.append(x + sgn * d)
                        addy.append(y + (my - y) * d / abs(mx - x))
                addx.extend(qx[m].tolist())
                addy.extend(qy[m].tolist())
                span = (int(qx[m].min()), int(qx[m].max()))
                notes.append((span[0], span[1], "INFERRED: no ink of this colour; assumed to run "
                              "underneath series %r, from which it emerges" % reports[j]["name"]))
                break
        if addx:
            ax_ = np.concatenate([px, np.array(addx)])
            ay_ = np.concatenate([py, np.array(addy)])
            o = np.argsort(ax_, kind="stable")
            tr[0], tr[1] = ax_[o], ay_[o]
        tr[2] = still
        reports[i]["gaps_px"] = notes


def scatter_points(alpha, interior):
    """isolated marker blobs -> centroids; None when the ink is not a set of blobs."""
    r0, r1, c0, c1 = interior
    on = alpha[r0:r1, c0:c1] > 0
    hh, ww = on.shape
    lab = np.zeros((hh, ww), dtype=np.int32)
    nlab = 0
    comps = []
    ys, xs = np.nonzero(on)
    for y, x in zip(ys.tolist(), xs.tolist()):
        if lab[y, x]:
            continue
        nlab += 1
        if nlab > 400:
            return None
        stack = [(y, x)]
        lab[y, x] = nlab
        pts = []
        while stack:
            cy, cx = stack.pop()
            pts.append((cy, cx))
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    ny, nxp = cy + dy, cx + dx
                    if 0 <= ny < hh and 0 <= nxp < ww and on[ny, nxp] and not lab[ny, nxp]:
                        lab[ny, nxp] = nlab
                        stack.append((ny, nxp))
        comps.append(np.array(pts))
    comps = [c for c in comps if len(c) >= 4]
    if len(comps) < 4:
        return None
    sizes = np.array([len(c) for c in comps], dtype=float)
    wd = np.array([c[:, 1].max() - c[:, 1].min() + 1 for c in comps], dtype=float)
    ht = np.array([c[:, 0].max() - c[:, 0].min() + 1 for c in comps], dtype=float)
    med = np.median(sizes)
    ok = (sizes > 0.5 * med) & (sizes < 2.0 * med) & (wd < 3 * ht) & (ht < 3 * wd)
    if ok.mean() < 0.8 or np.median(wd) > 0.08 * ww:
        return None
    px, py = [], []
    for c, good in zip(comps, ok):
        if not good:
            continue
        wts = alpha[r0 + c[:, 0], c0 + c[:, 1]]
        px.append(float((c[:, 1] * wts).sum() / wts.sum()) + c0 + 0.5)
        py.append(float((c[:, 0] * wts).sum() / wts.sum()) + r0 + 0.5)
    o = np.argsort(px)
    return np.array(px)[o], np.array(py)[o]


# ----------------------------------------------------------------------------- sticks

def trace_sticks(alpha, interior, others, base_pix, report, legend_ink=None, boxes=()):
    """-> (xs_pix, tops_pix, baseline_pix, width_px)."""
    r0, r1, c0, c1 = interior
    on = alpha > 0
    other_on = np.zeros_like(on)
    for o in others:
        other_on |= o > 0
    if legend_ink is not None:
        other_on |= legend_ink  # legend text and swatches hide what is behind them
    # bottom-most ink per column
    cols = np.flatnonzero(on[r0:r1, c0:c1].any(axis=0)) + c0
    if len(cols) == 0:
        return np.array([]), np.array([]), base_pix, 1.5
    bots = []
    tallb, tallh = [], []
    for x in cols:
        rr = np.flatnonzero(on[r0:r1, x]) + r0
        bots.append(rr.max())
        k = len(rr) - 1
        while k > 0 and rr[k - 1] == rr[k] - 1:
            k -= 1
        if len(rr) - k >= 4:
            tallb.append(rr.max())
            tallh.append(len(rr) - k)
    bots = np.array(bots)
    ref = np.array(tallb) if len(tallb) >= 3 else bots
    # Every column votes for the row its ink stands on, with the height of that ink as
    # its weight: a legend swatch without a box is many columns wide but only a few
    # pixels high, the sticks are few columns but tall.
    wts = np.array(tallh, dtype=float) if len(tallb) >= 3 else np.ones(len(bots))
    vals, inv = np.unique(ref, return_inverse=True)
    counts = np.bincount(inv, weights=wts)
    brow = int(vals[counts.argmax()])
    for prior in (base_pix - 1.0, r1 - 1.0):
        near = np.abs(ref - prior) <= 2
        if wts[near].sum() >= 0.5 * counts.max():
            vv, ii = np.unique(ref[near], return_inverse=True)
            cc = np.bincount(ii, weights=wts[near])
            brow = int(vv[cc.argmax()])
            break
    if brow >= r1 - 3:
        baseline = None  # sticks run into the bottom axis line
    else:
        baseline = brow + 1.0
    stick_cols = cols[np.abs(bots - brow) <= 2]
    groups = _groups(stick_cols.tolist())
    widths = np.array([b - a + 1 for a, b in groups], dtype=float)
    medw = float(np.median(widths)) if len(widths) else 1.0
    xs, tops = [], []
    behind = []
    unsure = []
    merged = 0
    for a, b in groups:
        parts = 1
        wdt = b - a + 1
        if medw <= 6 and wdt >= 2 * medw + 1:
            parts = int(round(wdt / (medw + 1.0)))
            parts = max(parts, 1)
        if parts > 1:
            merged += 1
        edges = np.linspace(a, b + 1, parts + 1)
        for p in range(parts):
            ca, cb = int(round(edges[p])), int(round(edges[p + 1]))
            if cb <= ca:
                continue
            band = alpha[:, ca:cb]
            oband = other_on[:, ca:cb]
            row = brow
            top = brow
            miss = 0
            hidden = False
            seen = 0
            while row >= r0:
                if band[row].max() > 0:
                    # after a stretch hidden behind another series the stick only counts
                    # as re-emerging when it shows for several rows (not a stray edge pixel)
                    seen += 1
                    if not hidden or seen >= 3:
                        top = row
                        hidden = False
                    miss = 0
                elif oband[row].any():
                    hidden = True
                    seen = 0
                else:
                    seen = 0
                    miss += 1
                    if miss > 2:
                        break
                row -= 1
            body = band[top:brow + 1].max(axis=1)
            abody = float(np.median(body[body > 0])) if (body > 0).any() else 1.0
            a_top = float(band[top].max())
            y_top = top + 1.0 - min(1.0, a_top / max(abody, 1e-6))
            # A stick lying behind a steep line shows, beside that line, as a column of
            # blended ink (see series_alpha) running on above its last clean pixel: the
            # stick ends where that column ends.
            if len(MIXED) > 1 and cb - ca <= 6:   # thin sticks only: a bar keeps clean columns
                mb = MIXED[1][:, ca:cb]
                nb = other_on[:, max(0, ca - 2):cb + 2]
                k = top - 1
                while k >= r0 and mb[k].any() and nb[k].any() and band[k].max() <= 0:
                    k -= 1
                if top - 1 - k >= 3:
                    unsure.append((len(xs), float(y_top), float(k + 1)))
                    y_top = float(k + 1)
            # stem marker at the top: wider than the body
            wrow = (band[top:brow + 1] > 0).sum(axis=1)
            mass_c = band[top:brow + 1].sum(axis=0)
            if mass_c.sum() <= 0 or (brow + 1 - y_top) < 1.2:
                continue
            xs.append(float((np.arange(ca, cb) * mass_c).sum() / mass_c.sum()) + 0.5)
            tops.append(y_top)
            if any(b[2] <= ca < b[3] and b[0] <= top + 2 and top - 3 < b[1] for b in boxes):
                behind.append(len(xs) - 1)
            del wrow
    # sticks are thin axis-aligned lines too: when all of them sit exactly on pixel centres
    # they were snapped there, half a pixel beyond their true position (see snap_offset)
    if len(xs) >= 3:
        fr_ = np.abs(np.array(xs) - 0.5 - np.round(np.array(xs) - 0.5))
        if (fr_ < 0.09).mean() >= 0.7:
            xs = [v - 0.5 for v in xs]
            report["stick_snap_offset_px"] = 0.5
    report["sticks_found"] = len(xs)
    report["sticks_behind_legend_idx"] = behind
    if unsure:
        report["stick_ends_read_through_blend_px"] = [
            {"index": int(i), "clean_end_row": round(a, 1), "end_row_used": round(b, 1)}
            for i, a, b in unsure]
    if merged:
        report.setdefault("notes", []).append(
            "%d wide column group(s) were split into neighbouring sticks" % merged)
    if baseline is None:
        baseline = base_pix
    return np.array(xs), np.array(tops), float(baseline), medw


# ----------------------------------------------------------------------------- svg

def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def fnum(v):
    s = "%.2f" % float(v)
    return s.rstrip("0").rstrip(".") if "." in s else s


def write_svg(path, W, H, fr, calx, caly, meta, results):
    used = set(s["svg"].lower() for s in meta["series"])
    ink = next(c for c in ("#262626", "#333333", "#1a1a1a", "#404040") if c not in used)
    gridc = next(c for c in ("#d9d9d9", "#cfcfcf", "#e0e0e0") if c not in used)
    fs = max(8.0, min(20.0, 0.03 * H))
    x0, x1, y0, y1 = fr["x0"], fr["x1"], fr["y0"], fr["y1"]
    tl = max(3.0, 0.3 * fs)
    o = []
    o.append('<?xml version="1.0" encoding="UTF-8"?>')
    o.append('<svg xmlns="http://www.w3.org/2000/svg" version="1.1" width="%d" height="%d" '
             'viewBox="0 0 %d %d" font-family="Arial, Helvetica, DejaVu Sans, sans-serif" '
             'font-size="%s">' % (W, H, W, H, fnum(fs)))
    o.append('<desc>Editable redraw produced by digitize.py %s. Data are estimates read '
             'from the raster image; see data.csv and digitize_report.json.</desc>' % VERSION)
    o.append('<rect id="background" x="0" y="0" width="%d" height="%d" fill="#ffffff"/>' % (W, H))
    xt = [t for t in meta["x"]["ticks"]]
    yt = [t for t in meta["y"]["ticks"]] if caly["scale"] != "fraction" else []
    if fr.get("grid"):
        o.append('<g id="grid" stroke="%s" stroke-width="0.8" fill="none">' % gridc)
        for t in xt:
            px = float(to_pixel(calx, float(t)))
            o.append('<line x1="%s" y1="%s" x2="%s" y2="%s"/>' % (fnum(px), fnum(y0), fnum(px), fnum(y1)))
        for t in yt:
            py = float(to_pixel(caly, float(t)))
            o.append('<line x1="%s" y1="%s" x2="%s" y2="%s"/>' % (fnum(x0), fnum(py), fnum(x1), fnum(py)))
        o.append('</g>')
    # data
    o.append('<g id="data">')
    for si, (s, res) in enumerate(zip(meta["series"], results)):
        col = esc(s["svg"])
        o.append('<g id="series-%d" class="series %s" data-series="%s">' % (
            si + 1, s["kind"], esc(s["name"])))
        px = to_pixel(calx, res["x"]) if len(res["x"]) else []
        py = to_pixel(caly, res["y"]) if len(res["y"]) else []
        if s["kind"] == "sticks":
            base = res.get("baseline_pix", y1)
            sw = max(1.0, res.get("width_px", 1.5))
            for a, b in zip(px, py):
                o.append('<line x1="%s" y1="%s" x2="%s" y2="%s" stroke="%s" stroke-width="%s" '
                         'fill="none"/>' % (fnum(a), fnum(base), fnum(a), fnum(b), col, fnum(sw)))
        elif res.get("mode") == "markers":
            rad = max(1.5, res.get("width_px", 4.0) / 2.0)
            for a, b in zip(px, py):
                o.append('<circle cx="%s" cy="%s" r="%s" fill="%s" stroke="%s"/>' % (
                    fnum(a), fnum(b), fnum(rad), col, col))
        else:
            sw = max(1.0, min(12.0, res.get("width_px", 1.5)))
            for seg in res.get("segments", [(0, len(px))]):
                pts = " ".join("%s,%s" % (fnum(a), fnum(b))
                               for a, b in zip(px[seg[0]:seg[1]], py[seg[0]:seg[1]]))
                if pts:
                    o.append('<polyline points="%s" fill="none" stroke="%s" stroke-width="%s" '
                             'stroke-linejoin="round" stroke-linecap="round"/>' % (pts, col, fnum(sw)))
        o.append('</g>')
    o.append('</g>')
    # axes
    o.append('<g id="axes" stroke="%s" stroke-width="1" fill="none">' % ink)
    if fr["has_top"] and fr["has_right"]:
        o.append('<rect id="frame" x="%s" y="%s" width="%s" height="%s"/>' % (
            fnum(x0), fnum(y0), fnum(x1 - x0), fnum(y1 - y0)))
    else:
        o.append('<line id="x-axis-line" x1="%s" y1="%s" x2="%s" y2="%s"/>' % (
            fnum(x0), fnum(y1), fnum(x1), fnum(y1)))
        o.append('<line id="y-axis-line" x1="%s" y1="%s" x2="%s" y2="%s"/>' % (
            fnum(x0), fnum(y0), fnum(x0), fnum(y1)))
        if fr["has_top"]:
            o.append('<line x1="%s" y1="%s" x2="%s" y2="%s"/>' % (fnum(x0), fnum(y0), fnum(x1), fnum(y0)))
        if fr["has_right"]:
            o.append('<line x1="%s" y1="%s" x2="%s" y2="%s"/>' % (fnum(x1), fnum(y0), fnum(x1), fnum(y1)))
    for t in xt:
        px = float(to_pixel(calx, float(t)))
        o.append('<line class="x-tick-mark" x1="%s" y1="%s" x2="%s" y2="%s"/>' % (
            fnum(px), fnum(y1), fnum(px), fnum(y1 + tl)))
    for t in yt:
        py = float(to_pixel(caly, float(t)))
        o.append('<line class="y-tick-mark" x1="%s" y1="%s" x2="%s" y2="%s"/>' % (
            fnum(x0 - tl), fnum(py), fnum(x0), fnum(py)))
    o.append('</g>')
    o.append('<g id="x-tick-labels" fill="%s" text-anchor="middle">' % ink)
    for t in xt:
        px = float(to_pixel(calx, float(t)))
        o.append('<text class="x-tick-label" x="%s" y="%s">%s</text>' % (
            fnum(px), fnum(y1 + tl + fs), esc(tick_text(t))))
    o.append('</g>')
    maxlen = 0
    o.append('<g id="y-tick-labels" fill="%s" text-anchor="end">' % ink)
    for t in yt:
        py = float(to_pixel(caly, float(t)))
        txt = tick_text(t)
        maxlen = max(maxlen, len(txt))
        o.append('<text class="y-tick-label" x="%s" y="%s" dominant-baseline="central">%s</text>' % (
            fnum(x0 - tl - 0.3 * fs), fnum(py), esc(txt)))
    o.append('</g>')
    o.append('<g id="labels" fill="%s" text-anchor="middle">' % ink)
    if meta["x"]["label"]:
        o.append('<text id="x-label" x="%s" y="%s" font-size="%s">%s</text>' % (
            fnum((x0 + x1) / 2), fnum(min(H - 0.4 * fs, y1 + tl + 2.4 * fs)), fnum(fs * 1.1),
            esc(meta["x"]["label"])))
    if meta["y"]["label"]:
        lx = max(fs, x0 - tl - (0.62 * maxlen + 1.2) * fs)
        ly = (y0 + y1) / 2
        o.append('<text id="y-label" x="%s" y="%s" font-size="%s" transform="rotate(-90 %s %s)">%s</text>' % (
            fnum(lx), fnum(ly), fnum(fs * 1.1), fnum(lx), fnum(ly), esc(meta["y"]["label"])))
    if meta["title"]:
        o.append('<text id="title" x="%s" y="%s" font-size="%s">%s</text>' % (
            fnum((x0 + x1) / 2), fnum(max(1.2 * fs, y0 - 0.7 * fs)), fnum(fs * 1.2), esc(meta["title"])))
    o.append('</g>')
    # legend in the emptiest corner
    names = [s["name"] for s in meta["series"]]
    lw = (max(len(n) for n in names) * 0.6 + 3.4) * fs
    lh = (len(names) * 1.35 + 0.5) * fs
    allx = np.concatenate([to_pixel(calx, r["x"]) for r in results if len(r["x"])] or [np.array([])])
    ally = np.concatenate([to_pixel(caly, r["y"]) for r in results if len(r["y"])] or [np.array([])])
    best = None
    pad = 0.5 * fs
    for cx, cy in ((x1 - pad - lw, y0 + pad), (x0 + pad, y0 + pad), (x1 - pad - lw, y1 - pad - lh),
                   (x0 + pad, y1 - pad - lh), ((x0 + x1 - lw) / 2, y0 + pad)):
        n = int(((allx >= cx) & (allx <= cx + lw) & (ally >= cy) & (ally <= cy + lh)).sum()) \
            if len(allx) else 0
        if best is None or n < best[0]:
            best = (n, cx, cy)
    _, gx, gy = best
    o.append('<g id="legend">')
    o.append('<rect x="%s" y="%s" width="%s" height="%s" fill="#ffffff" fill-opacity="0.85" '
             'stroke="%s" stroke-width="0.8"/>' % (fnum(gx), fnum(gy), fnum(lw), fnum(lh), gridc))
    for i, s in enumerate(meta["series"]):
        yy = gy + (0.95 + 1.35 * i) * fs
        if s["kind"] == "sticks":
            # not a <line>: every <line> in a stick colour is one stick of the data
            o.append('<text class="legend-swatch" x="%s" y="%s" text-anchor="middle" '
                     'dominant-baseline="central" font-weight="bold" fill="%s">|</text>' % (
                         fnum(gx + 1.3 * fs), fnum(yy), esc(s["svg"])))
        else:
            o.append('<line class="legend-swatch" x1="%s" y1="%s" x2="%s" y2="%s" stroke="%s" stroke-width="2"/>' % (
                fnum(gx + 0.5 * fs), fnum(yy), fnum(gx + 2.1 * fs), fnum(yy), esc(s["svg"])))
        o.append('<text class="legend-label" x="%s" y="%s" dominant-baseline="central" fill="%s">%s</text>' % (
            fnum(gx + 2.6 * fs), fnum(yy), ink, esc(s["name"])))
    o.append('</g>')
    o.append('</svg>')
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(o) + "\n")


# ----------------------------------------------------------------------------- main

def fmt(v):
    return "%.6g" % float(v)


def write_csv(path, meta, results):
    with open(path, "w", encoding="utf-8", newline="") as fh:
        wr = csv.writer(fh, lineterminator="\n")
        wr.writerow(["series", "x", "y"])
        for s, res in zip(meta["series"], results):
            for a, b in zip(res["x"], res["y"]):
                wr.writerow([s["name"], fmt(a), fmt(b)])


def run(image_path, meta_path, out_dir):
    warnings = []
    report = {"version": VERSION, "image": os.path.basename(image_path), "series": []}
    meta = load_meta(meta_path)
    warnings.extend(meta.pop("warnings"))
    img = load_image(image_path)
    H, W, _ = img.shape
    report["image_size"] = [W, H]
    bg = background_color(img)
    lum = img.mean(axis=2)
    sat = img.max(axis=2) - img.min(axis=2)
    bgl = float(bg.mean())
    dn = np.clip((bgl - lum) / max(bgl, 1.0), 0, 1) * (sat < 70)
    fr = find_frame(dn, warnings)
    colored = (sat >= 70) & (lum < bgl - 25)
    calx = calibrate_axis("x", meta["x"], dn, fr, warnings, colored)
    caly = calibrate_axis("y", meta["y"], dn, fr, warnings, colored)
    report["frame_px"] = {k: round(float(fr[k]), 2) for k in ("x0", "x1", "y0", "y1")}
    report["frame_px"]["has_top"] = fr["has_top"]
    report["frame_px"]["has_right"] = fr["has_right"]
    report["calibration"] = {
        "x": {k: calx.get(k) for k in ("scale", "a", "b", "method", "resid", "n", "snap_offset_px")},
        "y": {k: caly.get(k) for k in ("scale", "a", "b", "method", "resid", "n", "snap_offset_px")}}
    # the axis lines are snapped like the ticks: their true position is offset the same way
    ox, oy = calx.get("snap_offset_px", 0.0), caly.get("snap_offset_px", 0.0)
    xlim = sorted(float(v) for v in to_value(calx, [fr["x0"] - ox, fr["x1"] - ox]))
    ylim = sorted(float(v) for v in to_value(caly, [fr["y1"] - oy, fr["y0"] - oy]))
    report["axis_range"] = {"x": xlim, "y": ylim}
    tb = fr["bottom"]["hi"] - fr["bottom"]["lo"] + 1
    tlf = fr["left"]["hi"] - fr["left"]["lo"] + 1
    r0 = int(math.floor(fr["y0"])) + (tb + 1 if fr["has_top"] else 0)
    r1 = fr["bottom"]["lo"] - 1
    c0 = fr["left"]["hi"] + 2
    c1 = int(math.ceil(fr["x1"])) - (tlf + 1 if fr["has_right"] else 0)
    r0 = max(0, min(r0, H - 2))
    interior = (r0, max(r0 + 1, r1), c0, max(c0 + 1, c1))
    # the axes face may be tinted (style sheets): measure the background inside the frame
    inner_px = img[interior[0]:interior[1], interior[2]:interior[3]].reshape(-1, 3)
    bg_in = np.median(inner_px, axis=0) if len(inner_px) else bg
    if np.abs(bg_in - bg).max() < 6 or bg_in.mean() < 150:
        bg_in = bg
    else:
        report["axes_background"] = [float(v) for v in bg_in]
    alphas, neutral = series_alpha(img, bg_in, meta["series"], interior, keep_mixed=True)
    gray_in = (dn[interior[0]:interior[1], interior[2]:interior[3]] > 0.05)
    gx = _grid_candidates(gray_in & (dn[interior[0]:interior[1], interior[2]:interior[3]] < 0.75))
    # a grid is redrawn only if the faint lines really sit on the x ticks
    tpx = [float(to_pixel(calx, float(t))) - interior[2] for t in meta["x"]["ticks"]]
    fr["grid"] = sum(1 for g in gx if any(abs(g[0] - t) <= 2.0 for t in tpx)) >= max(2, len(tpx) // 2)
    halo = remove_halos(alphas)
    if halo:
        report["halo_pixels_removed"] = halo
    anyink = np.zeros((H, W), dtype=bool)
    for al in alphas:
        anyink |= al > 0
    boxes = find_legend_boxes(dn, anyink, interior)
    report["legend_boxes_px"] = [list(map(int, b)) for b in boxes]
    legend_ink = np.zeros((H, W), dtype=bool)
    for b in boxes:
        # legend: its swatches and text are not data; a curve passing behind the
        # semi-transparent legend face is still faintly visible and is recovered here
        rec = under_legend(img, bg_in, meta["series"], b)
        for i in range(len(alphas)):
            alphas[i][b[0]:b[1], b[2]:b[3]] = 0.0
            if rec is not None:
                q0, q1, q2, q3 = rec[1]
                alphas[i][q0:q1, q2:q3] = rec[0][i][q0:q1, q2:q3]
        legend_ink[b[0]:b[1], b[2]:b[3]] = True
        if rec is not None:
            q0, q1, q2, q3 = rec[1]
            legend_ink[q0:q1, q2:q3] = rec[2]
    for i, s in enumerate(meta["series"]):
        if neutral[i]:
            remove_grid(alphas[i], interior)
    sw = remove_swatches(alphas, interior, boxes)
    if sw:
        report["legend_swatches_removed"] = sw
    results = []
    traces = {}
    status = "success"
    for i, s in enumerate(meta["series"]):
        rep = {"name": s["name"], "kind": s["kind"], "color": s["svg"]}
        others = [alphas[j] for j in range(len(alphas)) if j != i]
        res = {"x": np.array([]), "y": np.array([])}
        try:
            if s["kind"] == "sticks":
                if caly["scale"] == "log":
                    base_pix = fr["y1"]
                else:
                    zero = float(to_pixel(caly, 0.0))
                    base_pix = zero if fr["y0"] < zero <= fr["y1"] + 1 else fr["y1"]
                px, py, base, wd = trace_sticks(alphas[i], interior, others, base_pix, rep,
                                                legend_ink, boxes)
                if abs(base - base_pix) <= 2.5:
                    base = base_pix
                res.update(baseline_pix=base, width_px=wd)
                rep["baseline_value"] = float(to_value(caly, base))
            else:
                occ = legend_ink.copy()
                for o in others:
                    occ |= o > 0
                if MIXED:
                    occ |= MIXED[0]
                px, py, og = trace_line(alphas[i], interior, rep, occ, boxes, legend_ink)
                res["width_px"] = rep.get("line_width_px", 1.5)
                span = interior[3] - interior[2]
                if rep.get("observed_columns", 0) < 0.25 * span:
                    sc = scatter_points(alphas[i], interior)
                    if sc is not None and len(sc[0]) >= 4:
                        px, py = sc
                        og = []
                        res["mode"] = "markers"
                        rep["mode"] = "isolated markers (no connecting line visible)"
                if res.get("mode") != "markers":
                    traces[i] = [px, py, og, res["width_px"]]
            res["px"], res["py"] = px, py
        except Exception as e:  # keep the other series
            status = "partial"
            warnings.append("series %r failed: %s: %s" % (s["name"], type(e).__name__, e))
        results.append(res)
        report["series"].append(rep)
    try:
        resolve_gaps(traces, alphas, boxes, interior, report["series"])
    except Exception as e:
        warnings.append("gap resolution failed: %s: %s" % (type(e).__name__, e))
    for i, s in enumerate(meta["series"]):
        rep = report["series"][i]
        res = results[i]
        try:
            px, py = res.pop("px", np.array([])), res.pop("py", np.array([]))
            if i in traces:
                px, py = traces[i][0], traces[i][1]
                segs = []
                start = 0
                for a, b in traces[i][2]:
                    k = int(np.searchsorted(px, a))
                    segs.append((start, k))
                    start = k
                segs.append((start, len(px)))
                res["segments"] = segs
            if len(px):
                res["x"] = to_value(calx, px)
                res["y"] = to_value(caly, py)
            rep["points"] = int(len(px))
            if i in traces and len(px) and boxes:
                pyv = np.asarray(py)
                beh = np.zeros(len(px), dtype=bool)
                for b in boxes:
                    beh |= (px >= b[2]) & (px < b[3]) & (pyv >= b[0]) & (pyv < b[1])
                if beh.sum() >= 3:
                    xb = to_value(calx, px[beh])
                    rep["behind_legend_x"] = [float(np.min(xb)), float(np.max(xb))]
                    warnings.append("series %r: between x = %.4g and %.4g the curve runs behind the "
                                    "legend and was read through the legend face (less certain)"
                                    % (s["name"], float(np.min(xb)), float(np.max(xb))))
            bi = rep.pop("sticks_behind_legend_idx", [])
            if bi:
                rep["sticks_top_behind_legend_x"] = [float(res["x"][k]) for k in bi if k < len(px)]
                warnings.append("series %r: %d stick(s) end behind the legend; their top was read "
                                "through the legend face and is less certain (x listed in the "
                                "report)" % (s["name"], len(bi)))
            hp = rep.pop("peaks_inferred_behind_other_series_px", [])
            if hp:
                rep["turning_points_estimated_behind_other_series_x"] = [
                    float(to_value(calx, v)) for v in hp]
                warnings.append("series %r: %d turning point(s) are hidden behind another series "
                                "and were ESTIMATED from the visible flanks (x listed in the "
                                "report)" % (s["name"], len(hp)))
            he = rep.pop("stick_ends_read_through_blend_px", [])
            if he:
                rep["stick_ends_behind_other_series_x"] = [
                    float(res["x"][q["index"]]) for q in he if q["index"] < len(px)]
                warnings.append("series %r: %d stick(s) end behind another series; their end was "
                                "read from the blended edge beside it and is less certain (x "
                                "listed in the report)" % (s["name"], len(he)))
            if len(px) == 0:
                status = "partial"
                warnings.append("series %r: no ink of colour %s found inside the axes" % (
                    s["name"], s["svg"]))
            else:
                rep["x_range"] = [float(np.min(res["x"])), float(np.max(res["x"]))]
                rep["y_range"] = [float(np.min(res["y"])), float(np.max(res["y"]))]
            gaps = rep.get("gaps_px", [])
            rep["gaps"] = [{"x_from": float(to_value(calx, a)), "x_to": float(to_value(calx, b + 1)),
                            "treatment": why} for a, b, why in gaps]
            rep.pop("gaps_px", None)
            if any(g["treatment"].startswith("NOT") for g in rep["gaps"]):
                status = "partial"
                warnings.append("series %r: part of the curve is not visible and was left out "
                                "(see gaps in digitize_report.json)" % s["name"])
            if any(g["treatment"].startswith("INFERRED") for g in rep["gaps"]):
                warnings.append("series %r: part of the curve has no ink of its own colour and "
                                "was inferred to lie under another series (see report)" % s["name"])
        except Exception as e:  # keep the other series
            status = "partial"
            warnings.append("series %r failed: %s: %s" % (s["name"], type(e).__name__, e))
    # a curve that is mostly covered by another one shows only a sliver of its width:
    # do not draw it thinner than its neighbours
    lws = [r["width_px"] for r, s in zip(results, meta["series"])
           if s["kind"] == "line" and r.get("mode") != "markers" and "width_px" in r and len(r["x"])]
    if len(lws) >= 2:
        med = float(np.median(lws))
        for r, s in zip(results, meta["series"]):
            if s["kind"] == "line" and r.get("mode") != "markers" and "width_px" in r:
                r["width_px"] = max(r["width_px"], 0.8 * med)
    write_csv(os.path.join(out_dir, "data.csv"), meta, results)
    write_svg(os.path.join(out_dir, "figure.svg"), W, H, fr, calx, caly, meta, results)
    report["warnings"] = warnings
    report["status"] = status
    return report


def placeholder(out_dir, meta_path, err):
    """outputs that say plainly nothing was recovered (no invented data)."""
    with open(os.path.join(out_dir, "data.csv"), "w", encoding="utf-8", newline="") as fh:
        fh.write("series,x,y\n")
    with open(os.path.join(out_dir, "figure.svg"), "w", encoding="utf-8") as fh:
        fh.write('<?xml version="1.0" encoding="UTF-8"?>\n<svg xmlns="http://www.w3.org/2000/svg" '
                 'width="640" height="120" viewBox="0 0 640 120"><text x="20" y="60" '
                 'font-family="Arial, sans-serif" font-size="14">digitize.py could not recover '
                 'this figure: %s</text></svg>\n' % esc(err)[:300])


def main(argv):
    if len(argv) != 4:
        sys.stderr.write(__doc__)
        return 2
    image_path, meta_path, out_dir = argv[1], argv[2], argv[3]
    os.makedirs(out_dir, exist_ok=True)
    try:
        if np is None:
            raise RuntimeError("numpy is not installed")
        report = run(image_path, meta_path, out_dir)
        code = 0
    except Exception as e:
        import traceback
        traceback.print_exc()
        report = {"version": VERSION, "status": "failed",
                  "warnings": ["%s: %s" % (type(e).__name__, e)], "series": []}
        placeholder(out_dir, meta_path, "%s: %s" % (type(e).__name__, e))
        code = 1
    with open(os.path.join(out_dir, "digitize_report.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1, default=float)
    result = {"status": report["status"], "data_csv": "data.csv", "figure_svg": "figure.svg",
              "report": "digitize_report.json", "warnings": report.get("warnings", []),
              "series": [{"name": s.get("name"), "points": s.get("points", 0)}
                         for s in report.get("series", [])]}
    try:
        with open("/input/case.json", "r", encoding="utf-8") as fh:
            case = json.load(fh)
        if isinstance(case, dict) and "case_id" in case:
            result["case_id"] = case["case_id"]
    except Exception:
        pass
    with open(os.path.join(out_dir, "result.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1, default=float)
    for wmsg in report.get("warnings", []):
        sys.stderr.write("WARNING: %s\n" % wmsg)
    print("status=%s series=%s" % (report["status"], ", ".join(
        "%s:%s" % (s.get("name"), s.get("points", 0)) for s in report.get("series", []))))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
