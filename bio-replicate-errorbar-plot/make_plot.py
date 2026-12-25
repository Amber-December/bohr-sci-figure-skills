#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Dot plot with mean and error bars from a long-format raw table and a design file.

Usage:
    python make_plot.py <raw.csv> <design.json> <output_dir> [--report stats.json]

Writes exactly three files into <output_dir>:
    figure.svg   vector figure (text kept as text, elements tagged with gid)
    figure.png   600 dpi bitmap of the same figure
    caption.txt  one-paragraph English caption

A JSON summary of what was counted, excluded and drawn is printed to stdout
(and saved to --report if given). Warnings go to stderr. Exit code 0 on
success, 2 when the input cannot be plotted (nothing is written then).

Statistics (all taken from design.json, nothing is chosen by the script):
  * technical replicates are averaged per biological unit first;
    n, points, centre and error bars are all per biological unit;
  * paired design: a unit lacking a valid value in any plotted group is
    dropped from every group;
  * scale "log": every raw value -> log10, all averaging and SD/SEM/CI on
    the log10 scale, back-transformed for display (geometric mean,
    asymmetric bars, logarithmic y axis);
  * error_bar: SD (ddof=1), SEM (SD/sqrt(n)), CI95 (t, df=n-1).

Only numpy and matplotlib are required; scipy is used for the t quantile
when present, otherwise a built-in routine gives the same value.
"""
import csv
import io
import json
import logging
import math
import os
import re
import sys
import unicodedata

import numpy as np

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib import font_manager, ticker  # noqa: E402

logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)

MISSING = {"", "na", "nan", "n/a", "#n/a", "null", "none", "nd", "n.d.", "-", "--", "."}
PALETTE = ["#0072B2", "#D55E00", "#009E73", "#CC79A7", "#E69F00", "#56B4E9"]
ARIAL_LIKE = ["Arial", "Liberation Sans", "Arimo", "Helvetica", "Nimbus Sans", "FreeSans"]
CJK_FONTS = ["PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", "Noto Sans SC",
             "Source Han Sans SC", "WenQuanYi Micro Hei", "WenQuanYi Zen Hei",
             "Microsoft YaHei", "SimHei", "Arial Unicode MS", "Heiti TC"]
MAX_HEIGHT_PT = 7.9 / 2.54 * 72.0     # hard requirement is 8 cm
WARNINGS = []


class InputError(Exception):
    pass


def warn(msg):
    WARNINGS.append(msg)
    sys.stderr.write("WARNING: %s\n" % msg)


# ----------------------------------------------------------------------------
# input
# ----------------------------------------------------------------------------
def clean(s):
    if s is None:
        return ""
    return unicodedata.normalize("NFC", str(s)).replace("\ufeff", "").strip()


def is_missing(s):
    return clean(s).lower() in MISSING


def load_design(path):
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            d = json.load(fh)
    except (OSError, ValueError) as exc:
        raise InputError("cannot read design.json: %s" % exc)
    if not isinstance(d, dict):
        raise InputError("design.json must be a JSON object")
    cols = d.get("columns")
    if not isinstance(cols, dict):
        raise InputError("design.json: 'columns' is missing")
    for key in ("group", "unit", "value"):
        if not isinstance(cols.get(key), str) or not clean(cols.get(key)):
            raise InputError("design.json: columns.%s is missing" % key)
    tech = cols.get("technical")
    if tech is not None and (not isinstance(tech, str) or is_missing(tech)):
        tech = None

    groups = d.get("groups")
    if groups is not None:
        if not isinstance(groups, list) or not groups:
            raise InputError("design.json: 'groups' must be a non-empty list")
        seen, out = set(), []
        for g in groups:
            g = clean(g)
            if g and g not in seen:
                seen.add(g)
                out.append(g)
        groups = out
    else:
        warn("design.json has no 'groups'; using every group in the table in order of appearance")

    paired = d.get("paired", False)
    if isinstance(paired, str):
        paired = paired.strip().lower() in ("true", "1", "yes", "y")
    paired = bool(paired)

    eb_raw = d.get("error_bar")
    eb = re.sub(r"[^A-Z0-9]", "", str(eb_raw).upper())
    eb = {"SD": "SD", "STD": "SD", "SEM": "SEM", "SE": "SEM", "CI95": "CI95",
          "95CI": "CI95", "CI": "CI95"}.get(eb)
    if eb is None:
        raise InputError("design.json: error_bar must be SD, SEM or CI95 (got %r)" % (eb_raw,))

    sc_raw = d.get("scale", "linear")
    sc = {"linear": "linear", "lin": "linear", "log": "log", "log10": "log"}.get(
        str(sc_raw).strip().lower())
    if sc is None:
        raise InputError("design.json: scale must be linear or log (got %r)" % (sc_raw,))
    if "scale" not in d:
        warn("design.json has no 'scale'; using linear")

    width = d.get("width_cm", None)
    try:
        width = float(width)
        if not (2.0 <= width <= 60.0):
            raise ValueError
    except (TypeError, ValueError):
        if width is not None:
            warn("width_cm=%r is not usable; using 8.3" % (d.get("width_cm"),))
        else:
            warn("design.json has no 'width_cm'; using 8.3")
        width = 8.3

    y_label = d.get("y_label")
    if not isinstance(y_label, str) or not y_label.strip():
        y_label = clean(cols["value"])
        warn("design.json has no 'y_label'; using the value column name")
    unit_name = d.get("unit_name")
    if not isinstance(unit_name, str) or not unit_name.strip():
        unit_name = "biological units"
        warn("design.json has no 'unit_name'; using 'biological units'")

    return {"group_col": cols["group"], "unit_col": cols["unit"], "tech_col": tech,
            "value_col": cols["value"], "groups": groups, "paired": paired,
            "error_bar": eb, "scale": sc, "y_label": y_label,
            "unit_name": " ".join(unit_name.split()), "width_cm": width}


def read_table(path):
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise InputError("cannot read raw table: %s" % exc)
    text = None
    for enc in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            text = raw.decode(enc)
            if enc != "utf-8-sig":
                warn("raw table is not UTF-8; decoded as %s" % enc)
            break
        except UnicodeError:
            continue
    if text is None:
        text = raw.decode("latin-1")
        warn("raw table is not UTF-8; decoded as latin-1")
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    delim = ","
    if first.count(",") == 0:
        for cand in ("\t", ";", "|"):
            if first.count(cand) > 0:
                delim = cand
                warn("raw table uses %r as delimiter" % cand)
                break
    rows = [r for r in csv.reader(io.StringIO(text, newline=""), delimiter=delim)]
    rows = [r for r in rows if any(clean(c) for c in r)]
    if not rows:
        raise InputError("raw table is empty")
    return [clean(c) for c in rows[0]], rows[1:]


def find_column(header, name, role):
    name_c = clean(name)
    hits = [i for i, h in enumerate(header) if h == name_c]
    if not hits:
        hits = [i for i, h in enumerate(header) if h.casefold() == name_c.casefold()]
        if not hits:
            def norm(s):
                return re.sub(r"[\s_\-]+", "", s).casefold()
            hits = [i for i, h in enumerate(header) if norm(h) == norm(name_c)]
        if len(hits) == 1:
            warn("column %r (%s) matched table header %r after ignoring case/spacing"
                 % (name, role, header[hits[0]]))
    if not hits:
        raise InputError("column %r (%s) not found in raw table; header is %r"
                         % (name, role, header))
    if len(hits) > 1:
        warn("column %r (%s) occurs %d times; using the first" % (name, role, len(hits)))
    return hits[0]


def parse_value(s):
    s = clean(s)
    if s.lower() in MISSING:
        return None, "missing"
    try:
        v = float(s)
    except ValueError:
        return None, "nonnumeric"
    if not math.isfinite(v):
        return None, "missing" if math.isnan(v) else "nonfinite"
    return v, ""


def collect(design, header, rows):
    """Return per-unit values (already on the analysis scale) and bookkeeping."""
    gi = find_column(header, design["group_col"], "group")
    ui = find_column(header, design["unit_col"], "unit")
    vi = find_column(header, design["value_col"], "value")
    ti = find_column(header, design["tech_col"], "technical") if design["tech_col"] else None
    log = design["scale"] == "log"

    table_groups = []
    for r in rows:
        g = clean(r[gi]) if gi < len(r) else ""
        if g and g not in table_groups:
            table_groups.append(g)
    groups = design["groups"] if design["groups"] is not None else \
        [g for g in table_groups if not is_missing(g)]
    if not groups:
        raise InputError("no groups to plot")

    # exact match after strip(); a tolerant match is used only for a design
    # group that has no exact match at all, and is reported.
    alias = {g: g for g in groups}
    def loose(s):
        return " ".join(s.split()).casefold()
    for g in groups:
        if g not in table_groups:
            cands = [t for t in table_groups if t not in alias and loose(t) == loose(g)]
            if len(cands) >= 1:
                for t in cands:
                    alias[t] = g
                warn("group %r has no exact match in the table; using %r (case/inner spaces differ)"
                     % (g, cands))

    info = {"rows_total": len(rows), "rows_other_group": 0, "rows_no_group": 0,
            "rows_no_unit": 0, "values_missing": 0, "values_nonnumeric": 0,
            "values_nonpositive_on_log": 0, "other_groups": []}
    paired = design["paired"]
    odd = []         # examples of unreadable value tokens, for the warning
    vals = {}        # key -> {group: [transformed values]}
    order = []       # keys in order of first appearance (valid or not)
    seen_units = {}  # key -> set of groups in which the unit has any row
    for r in rows:
        g = clean(r[gi]) if gi < len(r) else ""
        u = clean(r[ui]) if ui < len(r) else ""
        vs = r[vi] if vi < len(r) else ""
        if not g or is_missing(g):
            info["rows_no_group"] += 1
            continue
        if g not in alias:
            info["rows_other_group"] += 1
            if g not in info["other_groups"]:
                info["other_groups"].append(g)
            continue
        g = alias[g]
        if is_missing(u):
            info["rows_no_unit"] += 1
            continue
        key = u if paired else (g, u)
        if key not in vals:
            vals[key] = {}
            seen_units[key] = set()
            order.append(key)
        seen_units[key].add(g)
        v, why = parse_value(vs)
        if v is None:
            info["values_missing" if why == "missing" else "values_nonnumeric"] += 1
            if why != "missing" and len(odd) < 5 and clean(vs) not in odd:
                odd.append(clean(vs))
            continue
        if log:
            if v <= 0:
                info["values_nonpositive_on_log"] += 1
                continue
            v = math.log10(v)
        vals[key].setdefault(g, []).append(v)

    if info["values_nonnumeric"]:
        warn("%d measurement(s) are not finite numbers and were treated as missing, e.g. %s "
             "(numbers written like 1,250 are ambiguous and are not guessed)"
             % (info["values_nonnumeric"], ", ".join(repr(o) for o in odd)))
    if info["values_nonpositive_on_log"]:
        warn("%d measurement(s) <= 0 cannot be log-transformed and were excluded"
             % info["values_nonpositive_on_log"])
    if info["rows_no_unit"]:
        warn("%d row(s) in plotted groups have no unit id and were skipped" % info["rows_no_unit"])
    if ti is None:
        multi = sum(1 for k in vals for g in vals[k] if len(vals[k][g]) > 1)
        if multi:
            warn("columns.technical is null but %d unit(s) have several rows per group; "
                 "they were averaged per unit" % multi)

    excluded = []   # [{unit, group, reason}]
    per_group = {g: [] for g in groups}   # g -> [(unit_id, value, n_tech)]
    if paired:
        for key in order:
            have = [g for g in groups if vals[key].get(g)]
            if len(have) == len(groups):
                for g in groups:
                    x = vals[key][g]
                    per_group[g].append((key, float(np.mean(x)), len(x)))
            else:
                lacking = [g for g in groups if g not in have]
                excluded.append({"unit": key, "reason": "no valid value in: " + ", ".join(lacking)})
    else:
        for key in order:
            g, u = key
            x = vals[key].get(g)
            if x:
                per_group[g].append((u, float(np.mean(x)), len(x)))
            else:
                excluded.append({"unit": u, "group": g, "reason": "all measurements missing"})
    info["excluded_units"] = excluded
    return groups, per_group, info


# ----------------------------------------------------------------------------
# statistics
# ----------------------------------------------------------------------------
def _t_cdf(t, df):
    """Student t CDF for t >= 0 by Simpson integration of the density."""
    if t <= 0:
        return 0.5
    c = math.exp(math.lgamma((df + 1) / 2.0) - math.lgamma(df / 2.0)) / math.sqrt(df * math.pi)
    # substitute x = t*s to keep the grid on [0, 1]
    m = 20000
    s = np.linspace(0.0, 1.0, m + 1)
    f = (1.0 + (t * s) ** 2 / df) ** (-(df + 1) / 2.0)
    w = np.ones(m + 1)
    w[1:-1:2] = 4.0
    w[2:-1:2] = 2.0
    return 0.5 + c * t * float(np.sum(w * f)) / (3.0 * m)


def t_crit(df, p=0.975):
    try:
        from scipy import stats as _st
        return float(_st.t.ppf(p, df))
    except Exception:
        return t_crit_builtin(df, p)


def t_crit_builtin(df, p=0.975):
    lo, hi = 0.0, 2.0
    while _t_cdf(hi, df) < p:
        hi *= 2.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if _t_cdf(mid, df) < p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def summarise(values, error_bar):
    """values on the analysis scale -> (n, centre, half_width or None)."""
    x = np.asarray(values, dtype=float)
    n = int(x.size)
    if n == 0:
        return 0, None, None
    m = float(np.mean(x))
    if n < 2:
        return n, m, None
    sd = float(np.std(x, ddof=1))
    if error_bar == "SD":
        h = sd
    elif error_bar == "SEM":
        h = sd / math.sqrt(n)
    else:
        h = t_crit(n - 1) * sd / math.sqrt(n)
    return n, m, h


# ----------------------------------------------------------------------------
# figure helpers
# ----------------------------------------------------------------------------
def installed(name):
    try:
        return font_manager.findfont(name, fallback_to_default=False)
    except Exception:
        return None


class Fonts(object):
    """Arial is always the family written into the SVG. For measuring and
    for the bitmap, the first installed Arial-compatible face is used."""

    def __init__(self):
        self.primary = None
        self.path = None
        for name in ARIAL_LIKE:
            p = installed(name)
            if p:
                self.primary, self.path = name, p
                break
        if self.primary is None:
            self.primary = "DejaVu Sans"
            self.path = font_manager.findfont("DejaVu Sans")
        if self.primary != "Arial":
            warn("Arial is not installed here; figure.svg still names Arial, "
                 "figure.png is drawn with %s" % self.primary)
        try:
            from matplotlib.ft2font import FT2Font
            self.charmap = set(FT2Font(self.path).get_charmap().keys())
        except Exception:
            self.charmap = None
        self.extra = None

    def fallback_for(self, text):
        """Extra family for glyphs the primary face lacks (e.g. CJK group names)."""
        if self.charmap is None or all(ord(ch) in self.charmap or ch.isspace() for ch in text):
            return None
        if self.extra is None:
            cjk = any(ord(ch) >= 0x2E80 for ch in text)
            cands = (CJK_FONTS if cjk else []) + ["DejaVu Sans"] + CJK_FONTS
            self.extra = next((c for c in cands if installed(c)), "DejaVu Sans")
            warn("some characters are not in %s; %s is added as a fallback font for those labels"
                 % (self.primary, self.extra))
        return self.extra

    def family(self, text, for_svg):
        head = "Arial" if for_svg else self.primary
        extra = self.fallback_for(text)
        return [head, extra] if extra and extra != head else [head]


def no_math(t):
    try:
        t.set_parse_math(False)
    except AttributeError:      # very old matplotlib
        t.set_text(t.get_text().replace("$", r"\$"))
    return t


class Measurer(object):
    """Text width in points under the primary face and under DejaVu Sans;
    layout uses the larger one so the page also holds with a wider font."""

    def __init__(self, fig, fonts):
        self.fig, self.fonts = fig, fonts
        self.cache = {}

    def _w(self, text, size, family):
        key = (text, size, tuple(family))
        if key not in self.cache:
            t = no_math(self.fig.text(0, 0, text, fontsize=size, family=family))
            bb = t.get_window_extent(self.fig.canvas.get_renderer())
            t.remove()
            self.cache[key] = bb.width * 72.0 / self.fig.dpi
        return self.cache[key]

    def actual(self, text, size):
        return max(self._w(ln, size, self.fonts.family(ln, False)) for ln in text.split("\n"))

    def wide(self, text, size):
        w = max(self._w(ln, size, ["DejaVu Sans"]) for ln in text.split("\n"))
        # also cover a reader that estimates 0.6 em per character (1 em for CJK)
        est = max(sum(1.0 if ord(ch) >= 0x2E80 else 0.6 for ch in ln) for ln in text.split("\n")) * size
        return max(w, est, self.actual(text, size))


class PlainFormatter(ticker.Formatter):
    """Full decimal tick labels: no offset text, no 1eN multiplier, ASCII minus."""

    def format_ticks(self, values):
        vals = [float(v) for v in values]
        uniq = sorted(set(vals))
        steps = [b - a for a, b in zip(uniq, uniq[1:]) if b > a]
        step = min(steps) if steps else (abs(uniq[0]) if uniq and uniq[0] else 1.0)
        dec = int(min(15, max(0, 2 - math.floor(math.log10(step)))))
        out = []
        for v in vals:
            s = np.format_float_positional(round(v, dec), precision=dec, unique=True, trim="-")
            if s in ("-0", "-0.", "0."):
                s = "0"
            out.append(s)
        return out

    def __call__(self, x, pos=None):
        return self.format_ticks([x])[0]


def linear_limits(lo, hi):
    span = hi - lo
    if span <= 0:
        span = abs(hi) * 0.2 if hi != 0 else 1.0
    pad = 0.08 * span
    top = hi + pad
    if lo >= 0:
        if lo >= 0.1 * hi and lo <= 0.6 * hi:
            bottom = 0.0                      # quantities: start at zero when zero is near
        elif lo < 0.1 * hi:
            bottom = -0.045 * hi if hi > 0 else -pad   # keep markers at ~0 fully visible
        else:
            bottom = lo - pad
    else:
        bottom = lo - pad
    return bottom, top


def log_limits(lo, hi):
    """lo, hi are log10 of the smallest/largest drawn value. At least two
    labelled decade ticks must lie inside the axis so values can be read."""
    span = hi - lo
    pad = max(0.08 * span, 0.06)
    a, b = lo - pad, hi + pad
    def decades(a, b):
        return int(math.floor(b + 1e-12) - math.ceil(a - 1e-12) + 1)
    while decades(a, b) < 2:
        down = a - (math.floor(a - 1e-9) if a != math.floor(a) else a - 1)
        up = (math.ceil(b + 1e-9) if b != math.ceil(b) else b + 1) - b
        if down <= up:
            a = math.floor(a - 1e-9) - 0.04
        else:
            b = math.ceil(b + 1e-9) + 0.04
    return 10.0 ** a, 10.0 ** b


def swarm_offsets(y_pt, diam, max_off):
    """Deterministic beeswarm: x offsets (pt) so markers of diameter `diam`
    do not hide each other; offsets never exceed +-max_off."""
    n = len(y_pt)
    order = sorted(range(n), key=lambda i: (y_pt[i], i))
    placed = []
    off = [0.0] * n
    step = diam * 0.5
    cands = [0.0]
    k = 1
    while k * step <= max_off + 1e-9:
        cands += [k * step, -k * step]
        k += 1
    need = diam * 1.08
    for i in order:
        best, best_d = 0.0, -1.0
        for c in cands:
            d = min([math.hypot(c - px, y_pt[i] - py) for px, py in placed] or [1e9])
            if d >= need:
                best, best_d = c, d
                break
            if d > best_d + 1e-9:
                best, best_d = c, d
        off[i] = best
        placed.append((best, y_pt[i]))
    return off


def safe_id(s, used):
    base = re.sub(r"[^A-Za-z0-9_.\-]+", "_", str(s)).strip("_") or "unit"
    name, k = base, 2
    while name in used:
        name = "%s_%d" % (base, k)
        k += 1
    used.add(name)
    return name


def wrap_two_lines(text):
    words = text.split(" ")
    if len(words) < 2:
        mid = len(text) // 2
        return text[:mid] + "\n" + text[mid:]
    best, best_len = None, None
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        m = max(len(a), len(b))
        if best_len is None or m < best_len:
            best, best_len = a + "\n" + b, m
    return best


# ----------------------------------------------------------------------------
# figure
# ----------------------------------------------------------------------------
def draw(design, groups, stats, out_dir):
    plt.rcParams.update({
        "svg.fonttype": "none", "font.family": "Arial", "font.size": 7,
        "axes.unicode_minus": False, "svg.hashsalt": "make_plot",
        "axes.linewidth": 0.6, "xtick.major.width": 0.6, "ytick.major.width": 0.6,
        "ytick.minor.width": 0.4, "xtick.major.size": 2.5, "ytick.major.size": 2.5,
        "ytick.minor.size": 1.5, "xtick.major.pad": 2.0, "ytick.major.pad": 2.0,
        "mathtext.default": "regular", "path.simplify": False,
        "pdf.fonttype": 42, "figure.dpi": 600, "savefig.dpi": 600,
    })
    fonts = Fonts()
    log = design["scale"] == "log"
    paired = design["paired"]
    k = len(groups)
    fig_w = design["width_cm"] / 2.54 * 72.0

    def disp(v):
        return 10.0 ** v if log else v

    # Layout is measured at 600 dpi: at 72 dpi glyph hinting makes text look
    # up to 7 % narrower than it is drawn in the final files.
    DPI = 600.0
    PX = DPI / 72.0
    fig = plt.figure(figsize=(fig_w / 72.0, 3.0), dpi=DPI)
    ax = fig.add_axes([0.2, 0.2, 0.7, 0.7])
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ms = Measurer(fig, fonts)

    # ---- y range from everything that will be drawn -------------------------
    drawn = []
    for g in groups:
        s = stats[g]
        drawn += [v for _, v, _ in s["units"]]
        if s["centre"] is not None:
            drawn.append(s["centre"])
        if s["half"] is not None:
            drawn += [s["centre"] - s["half"], s["centre"] + s["half"]]
    lo, hi = min(drawn), max(drawn)
    if log:
        ax.set_yscale("log")
        y0, y1 = log_limits(lo, hi)
        ax.yaxis.set_major_locator(ticker.LogLocator(base=10.0, numticks=12))
        ax.yaxis.set_minor_formatter(ticker.NullFormatter())
    else:
        y0, y1 = linear_limits(lo, hi)
        ax.yaxis.set_major_locator(ticker.MaxNLocator(nbins=5, steps=[1, 2, 2.5, 5, 10]))
        ax.yaxis.set_major_formatter(PlainFormatter())
    ax.set_ylim(y0, y1)
    ax.set_xlim(-0.5, k - 0.5)
    ax.set_xticks(list(range(k)))

    # ---- constants (pt) -------------------------------------------------------
    OUT, TICK, TPAD, LPAD, GAP = 3.0, 2.5, 2.0, 3.0, 2.5
    fs_y = 7.0
    ylab_text = design["y_label"]

    def ytick_width():
        fig.canvas.draw()
        ws = []
        a, b = ax.get_ylim()
        for tk in ax.yaxis.get_major_ticks():
            lab = tk.label1
            if not lab.get_text() or not (min(a, b) <= tk.get_loc() <= max(a, b)):
                continue
            w = lab.get_window_extent().width / PX
            ws.append(w * 1.18 if log else max(w, ms.wide(lab.get_text(), lab.get_fontsize())))
        return max(ws) if ws else 10.0

    n_texts = ["n = %d" % stats[g]["n"] for g in groups]

    def fits_row(texts, size, left, slot, stride=1):
        """Centred labels in consecutive slots: no overlap (with the wider
        font estimate) and nothing past the canvas edge."""
        for i, t in enumerate(texts):
            c = left + slot * (i + 0.5)
            start = c - ms.actual(t, size) / 2.0
            end = start + ms.wide(t, size)
            if start < 1.0 or end > fig_w - 1.0:
                return False
            if i + stride < len(texts):
                c2 = left + slot * (i + stride + 0.5)
                if end + GAP > c2 - ms.actual(texts[i + stride], size) / 2.0:
                    return False
        return True

    layout = {}
    notes = set()
    for _ in range(3):
        left = OUT + fs_y * 1.25 * (1 + ylab_text.count("\n")) + LPAD + ytick_width() + TPAD + TICK
        right = OUT + 1.0
        axes_w = fig_w - left - right
        if axes_w < 30:
            raise InputError("width_cm is too small to hold the axis labels")
        slot = axes_w / k

        # group names: horizontal 7 pt -> horizontal 6 pt -> vertical 7/6 pt
        names = list(groups)
        if fits_row(names, 7, left, slot):
            x_mode, fs_x = "h", 7.0
        elif fits_row(names, 6, left, slot):
            x_mode, fs_x = "h", 6.0
        else:
            x_mode, fs_x = "v", 7.0
        # n labels: 7 pt -> 6 pt -> two staggered rows at 6 pt
        if fits_row(n_texts, 7, left, slot):
            fs_n, n_rows = 7.0, 1
        elif fits_row(n_texts, 6, left, slot):
            fs_n, n_rows = 6.0, 1
        else:
            fs_n, n_rows = 6.0, 2
        top = OUT + n_rows * fs_n * 1.25 + 2.0

        def bottom_for(names, size, mode, measure=ms.wide):
            if mode == "h":
                return TICK + TPAD + size * 1.25 + OUT
            return TICK + TPAD + max(measure(nm, size) for nm in names) + 1.0 + OUT

        axes_h = 4.0 / 2.54 * 72.0
        bottom = bottom_for(names, fs_x, x_mode)
        if x_mode == "v" and top + bottom + 80.0 > MAX_HEIGHT_PT:
            fs_x = 6.0
            bottom = bottom_for(names, fs_x, x_mode)
            if top + bottom + 60.0 > MAX_HEIGHT_PT:
                # keep each name intact on one line: size the margin with the
                # metrics of the font actually used instead of the wider estimate
                tight = bottom_for(names, fs_x, x_mode, ms.actual)
                if top + tight + 50.0 <= MAX_HEIGHT_PT or slot < 2 * 6 * 1.25 + GAP:
                    bottom = tight
                    notes.add("group names are very long; the bottom margin is sized with the "
                              "metrics of the installed font only")
                else:
                    names = [wrap_two_lines(nm) if ms.actual(nm, 6) > 90 else nm for nm in names]
                    bottom = bottom_for(names, fs_x, x_mode, ms.actual)
                    notes.add("group names are too long for one line; the longest were wrapped "
                              "onto two lines")
        if top + axes_h + bottom > MAX_HEIGHT_PT:
            axes_h = max(40.0, MAX_HEIGHT_PT - top - bottom)
        fig_h = top + axes_h + bottom

        # y label must fit inside the page height
        need = ms.wide(ylab_text, fs_y) + 2 * OUT
        if need > fig_h and fs_y > 6.0:
            fs_y = 6.0
            continue
        if need > fig_h:
            grow = min(need, MAX_HEIGHT_PT) - fig_h
            if grow > 0:
                axes_h += grow
                fig_h += grow
            if need > fig_h and "\n" not in ylab_text:
                if ms.actual(ylab_text, fs_y) + 2 * OUT <= fig_h:
                    notes.add("y_label nearly fills the page height")
                else:
                    ylab_text = wrap_two_lines(ylab_text)
                    notes.add("y_label is longer than the page height; it was wrapped onto two lines")
                    continue
        fig.set_size_inches(fig_w / 72.0, fig_h / 72.0)
        ax.set_position([left / fig_w, bottom / fig_h, axes_w / fig_w, axes_h / fig_h])
        layout = dict(left=left, right=right, top=top, bottom=bottom, axes_w=axes_w,
                      axes_h=axes_h, fig_h=fig_h, slot=slot, x_mode=x_mode, fs_x=fs_x,
                      fs_n=fs_n, n_rows=n_rows, names=names)
    L = layout
    for msg in sorted(notes):
        warn(msg)

    def ytick_boxes():
        fig.canvas.draw()
        a, b = ax.get_ylim()
        return sorted((lab.get_window_extent().y0, lab.get_window_extent().y1)
                      for lab in (tk.label1 for tk in ax.yaxis.get_major_ticks()
                                  if min(a, b) <= tk.get_loc() <= max(a, b)) if lab.get_text())

    def crowded(bx):
        return any(q[0] < p[1] + 1.0 * PX for p, q in zip(bx, bx[1:]))

    # a short axis (very long group names) cannot hold every tick label
    for step in ((8, 6, 5, 4, 3, 2) if log else (4, 3, 2)):
        if not crowded(ytick_boxes()):
            break
        prev = ax.yaxis.get_major_locator()
        ax.yaxis.set_major_locator(ticker.LogLocator(base=10.0, numticks=step) if log else
                                   ticker.MaxNLocator(nbins=step, steps=[1, 2, 2.5, 5, 10]))
        if len(ytick_boxes()) < 2:
            ax.yaxis.set_major_locator(prev)
            break
    if L["fig_h"] > 8.0 / 2.54 * 72.0:
        warn("figure height %.2f cm exceeds 8 cm; labels are too long for this layout"
             % (L["fig_h"] / 72 * 2.54))

    # ---- texts ------------------------------------------------------------------
    texts = []
    ax.tick_params(axis="both", labelsize=7)
    if L["x_mode"] == "h":
        labs = ax.set_xticklabels(L["names"], fontsize=L["fs_x"])
    else:
        labs = ax.set_xticklabels(L["names"], fontsize=L["fs_x"], rotation=90,
                                  ha="center", va="top", multialignment="center")
    for lab in labs:
        no_math(lab)
        texts.append(lab)
    yl = no_math(ax.set_ylabel(ylab_text, fontsize=fs_y, multialignment="center",
                               ha="center", va="center"))
    # centre on the axes, but keep the whole label on the page (also with a wider font)
    half = ms.wide(ylab_text, fs_y) / 2.0
    if 2 * half + 2 * OUT > L["fig_h"]:
        half = ms.actual(ylab_text, fs_y) / 2.0
    ax_c = L["bottom"] + L["axes_h"] / 2.0
    c = min(max(ax_c, OUT + half), L["fig_h"] - OUT - half)
    n_lines = 1 + ylab_text.count("\n")
    ax.yaxis.set_label_coords((OUT + fs_y * 0.625 * n_lines - L["left"]) / L["axes_w"],
                              (c - L["bottom"]) / L["axes_h"])
    texts.append(yl)
    for i, t in enumerate(n_texts):
        row = (i % 2) if L["n_rows"] == 2 else 0
        y_pt = L["axes_h"] + 2.5 + row * L["fs_n"] * 1.25
        tx = ax.text(i, y_pt / L["axes_h"], t, transform=ax.get_xaxis_transform(),
                     ha="center", va="bottom", fontsize=L["fs_n"])
        texts.append(no_math(tx))

    # ---- data ---------------------------------------------------------------------
    fig.canvas.draw()
    diam = 3.4
    area = diam ** 2
    xs_by_group = {}
    for gi_, g in enumerate(groups):
        s = stats[g]
        ys = [disp(v) for _, v, _ in s["units"]]
        if paired or not ys:
            xs = [float(gi_)] * len(ys)
        else:
            y_pt = [ax.transData.transform((gi_, y))[1] * 72.0 / fig.dpi for y in ys]
            offs = swarm_offsets(y_pt, diam, 0.2 * L["slot"])
            xs = [gi_ + o / L["slot"] for o in offs]
        xs_by_group[g] = xs
        color = PALETTE[gi_ % len(PALETTE)]
        for j, (x, y) in enumerate(zip(xs, ys)):
            ax.scatter([x], [y], s=area, facecolor=color, edgecolor="white", linewidth=0.3,
                       zorder=3, gid="pts-%d-%d" % (gi_ + 1, j + 1))
        if s["centre"] is not None:
            if s["half"] is not None:
                ax.plot([gi_, gi_], [disp(s["centre"] - s["half"]), disp(s["centre"] + s["half"])],
                        color="black", linewidth=0.8, solid_capstyle="butt", zorder=5,
                        gid="err-%d" % (gi_ + 1))
            m = disp(s["centre"])
            ax.plot([gi_ - 0.3, gi_ + 0.3], [m, m], color="black", linewidth=1.0,
                    solid_capstyle="butt", zorder=4, gid="mean-%d" % (gi_ + 1))
    if paired and k > 1:
        # one straight segment per unit and per pair of adjacent groups; both
        # ends are the exact coordinates of that unit's two points
        used = set()
        n_units = len(stats[groups[0]]["units"])
        for j in range(n_units):
            uid = safe_id(stats[groups[0]]["units"][j][0], used)
            for a in range(k - 1):
                ga, gb = groups[a], groups[a + 1]
                ax.plot([xs_by_group[ga][j], xs_by_group[gb][j]],
                        [disp(stats[ga]["units"][j][1]), disp(stats[gb]["units"][j][1])],
                        color="#8c8c8c", linewidth=0.5, zorder=2, solid_capstyle="round",
                        gid="pair-%s-%d" % (uid, a + 1))

    # ---- self-check on the rendered page ---------------------------------------------
    checks = page_checks(fig, ax, texts, L, log)

    # ---- save: SVG names Arial; the bitmap uses the installed compatible face -----------
    os.makedirs(out_dir, exist_ok=True)
    all_text = texts + [tk.label1 for tk in ax.yaxis.get_major_ticks()]
    for t in all_text:
        t.set_family(fonts.family(t.get_text(), True) if not t.get_text().startswith("$") else ["Arial"])
    svg_path = os.path.join(out_dir, "figure.svg")
    fig.savefig(svg_path, format="svg")
    force_arial(svg_path)
    if fonts.primary != "Arial":
        plt.rcParams["font.family"] = [fonts.primary]
        for t in all_text:
            t.set_family(fonts.family(t.get_text(), False) if not t.get_text().startswith("$")
                         else [fonts.primary])
    fig.savefig(os.path.join(out_dir, "figure.png"), format="png", dpi=600)
    plt.close(fig)
    checks["width_cm"] = round(fig_w / 72 * 2.54, 4)
    checks["height_cm"] = round(L["fig_h"] / 72 * 2.54, 4)
    checks["x_labels"] = {"h": "horizontal", "v": "vertical"}[L["x_mode"]] + " %g pt" % L["fs_x"]
    checks["n_labels"] = "%d row(s) %g pt" % (L["n_rows"], L["fs_n"])
    return checks, xs_by_group


def force_arial(svg_path):
    """Exponent labels on a log axis are typeset by mathtext, which writes the
    name of whatever font file it found. Where Arial is not installed that
    would be another family, so every font declaration is rewritten to lead
    with Arial (a no-op where Arial is installed)."""
    with open(svg_path, "r", encoding="utf-8") as fh:
        svg = fh.read()

    def fam(m):
        names = m.group(2).strip()
        if names.startswith("'Arial'") or names.startswith("Arial"):
            return m.group(0)
        keep = [n for n in (x.strip() for x in names.split(","))
                if n.strip("'\"") in CJK_FONTS]
        return m.group(1) + ", ".join(["'Arial'"] + keep)

    svg = re.sub(r"(font-family:\s*)([^;\"]+)", fam, svg)
    svg = re.sub(r"(font:\s*[^;\"]*?[\d.]+px\s+)([^;\"]+)", fam, svg)
    with open(svg_path, "w", encoding="utf-8") as fh:
        fh.write(svg)


def page_checks(fig, ax, texts, L, log):
    fig.canvas.draw()
    r = fig.canvas.get_renderer()
    items = [(t.get_text(), t.get_window_extent(r), t.get_fontsize()) for t in texts]
    a, b = ax.get_ylim()
    n_ylab = 0
    for tk in ax.yaxis.get_major_ticks():
        lab = tk.label1
        if lab.get_text() and min(a, b) <= tk.get_loc() <= max(a, b):
            items.append((lab.get_text(), lab.get_window_extent(r), lab.get_fontsize()))
            n_ylab += 1
    W, H = fig.get_size_inches() * fig.dpi
    off_page = [t for t, bb, _ in items if bb.x0 < 0 or bb.y0 < 0 or bb.x1 > W or bb.y1 > H]
    overlap = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            p, q = items[i][1], items[j][1]
            if p.x0 < q.x1 and q.x0 < p.x1 and p.y0 < q.y1 and q.y0 < p.y1:
                overlap.append([items[i][0], items[j][0]])
    sizes = sorted(set(round(float(s), 2) for _, _, s in items))
    res = {"text_off_page": off_page, "text_overlap": overlap, "font_sizes_pt": sizes,
           "labelled_y_ticks": n_ylab}
    if off_page:
        warn("text outside the page: %r" % off_page)
    if overlap:
        warn("overlapping text: %r" % overlap)
    if n_ylab < 2:
        warn("fewer than two labelled y ticks")
    if any(s < 6 or s > 8 for s in sizes):
        warn("font size outside 6-8 pt: %r" % sizes)
    return res


# ----------------------------------------------------------------------------
# caption
# ----------------------------------------------------------------------------
def join_names(names):
    names = list(names)
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def build_caption(design, groups, stats, info):
    unit = design["unit_name"]
    log = design["scale"] == "log"
    eb = design["error_bar"]
    centre = "geometric mean" if log else "mean"
    p = []
    p.append("%s in the %s groups." % (" ".join(design["y_label"].split()), join_names(groups)))

    if design["tech_col"]:
        counts = [c for g in groups for _, _, c in stats[g]["units"]]
        rng = ""
        if counts:
            rng = ("%d" % min(counts)) if min(counts) == max(counts) else \
                ("%d-%d" % (min(counts), max(counts)))
            rng = " (%s valid technical replicate%s per individual)" % (
                rng, "" if rng == "1" else "s")
        if log:
            how = "the geometric mean of its technical replicates%s, averaged on the log10 scale" % rng
        else:
            how = "the arithmetic mean of its technical replicates%s" % rng
        p.append("Each point represents one individual among the %s and is %s; technical "
                 "replicates were combined before any group statistics were calculated." % (unit, how))
    else:
        p.append("Each point represents one individual among the %s." % unit)

    err = {"SD": "SD (sample standard deviation with the n - 1 denominator)",
           "SEM": "SEM (standard error of the mean)",
           "CI95": "the 95% CI of the mean (two-sided, Student's t distribution with "
                   "n - 1 degrees of freedom)"}[eb]
    if log:
        p.append("Horizontal bars show the geometric mean and error bars show %s; these were "
                 "calculated across %s on log10-transformed values and back-transformed to the "
                 "original units, so the error bars are asymmetric on the logarithmic axis."
                 % (err, unit))
    else:
        p.append("Horizontal bars show the %s and error bars show %s, calculated across %s."
                 % (centre, err, unit))

    ns = "; ".join("%s, n = %d" % (g, stats[g]["n"]) for g in groups)
    tail = " (n counts %s, not technical replicates)" % unit if design["tech_col"] else ""
    p.append("Number of %s per group%s: %s." % (unit, tail, ns))

    if design["paired"]:
        n_ex = len(info["excluded_units"])
        if n_ex == 0:
            ex = "none had to be excluded here"
        else:
            ex = "%d excluded here" % n_ex
        p.append("The design is paired: each line connects the two points of the same individual "
                 "in adjacent groups, and %s missing a valid measurement in any group were "
                 "excluded from all groups, so n is identical across groups (%s)." % (unit, ex))

    lone = [g for g in groups if stats[g]["n"] == 1]
    empty = [g for g in groups if stats[g]["n"] == 0]
    if lone:
        p.append("No error bar is drawn for %s because n = 1." % join_names(lone))
    if empty:
        p.append("No valid data were available for %s." % join_names(empty))
    if info.get("values_nonpositive_on_log"):
        p.append("%d measurement%s at or below zero could not be log-transformed and %s excluded."
                 % (info["values_nonpositive_on_log"],
                    "" if info["values_nonpositive_on_log"] == 1 else "s",
                    "was" if info["values_nonpositive_on_log"] == 1 else "were"))
    return " ".join(p)


# ----------------------------------------------------------------------------
# main
# ----------------------------------------------------------------------------
def run(raw_path, design_path, out_dir, report=None):
    design = load_design(design_path)
    header, rows = read_table(raw_path)
    groups, per_group, info = collect(design, header, rows)
    log = design["scale"] == "log"

    stats = {}
    for g in groups:
        units = per_group[g]
        n, m, h = summarise([v for _, v, _ in units], design["error_bar"])
        stats[g] = {"n": n, "centre": m, "half": h, "units": units}
        if n == 0:
            warn("group %r has no valid unit; it is left empty and labelled n = 0" % g)
        elif n == 1:
            warn("group %r has n = 1; no error bar can be drawn" % g)
    if all(stats[g]["n"] == 0 for g in groups):
        raise InputError("no valid measurement in any plotted group")
    if design["paired"] and len({stats[g]["n"] for g in groups}) != 1:
        raise InputError("internal error: paired groups ended with different n")

    checks, xs = draw(design, groups, stats, out_dir)
    caption = build_caption(design, groups, stats, info)
    with open(os.path.join(out_dir, "caption.txt"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(caption + "\n")

    def back(v):
        return None if v is None else (10.0 ** v if log else v)

    summary = {
        "design": {"paired": design["paired"], "error_bar": design["error_bar"],
                   "scale": design["scale"], "technical_column": design["tech_col"],
                   "unit_name": design["unit_name"], "width_cm": design["width_cm"]},
        "centre": "geometric mean" if log else "arithmetic mean",
        "groups": [{
            "group": g, "n": stats[g]["n"], "centre": back(stats[g]["centre"]),
            "error_low": back(None if stats[g]["half"] is None else stats[g]["centre"] - stats[g]["half"]),
            "error_high": back(None if stats[g]["half"] is None else stats[g]["centre"] + stats[g]["half"]),
            "units": [{"id": u, "value": back(v), "technical_n": c} for u, v, c in stats[g]["units"]],
        } for g in groups],
        "rows": {key: info[key] for key in ("rows_total", "rows_other_group", "rows_no_group",
                                             "rows_no_unit", "values_missing", "values_nonnumeric",
                                             "values_nonpositive_on_log")},
        "other_groups_not_plotted": info["other_groups"],
        "excluded_units": info["excluded_units"],
        "page_checks": checks,
        "warnings": WARNINGS,
        "outputs": ["figure.svg", "figure.png", "caption.txt"],
    }
    text = json.dumps(summary, ensure_ascii=False, indent=1)
    if report:
        with open(report, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    try:
        sys.stdout.buffer.write((text + "\n").encode("utf-8"))
        sys.stdout.flush()
    except Exception:
        pass
    return summary


def main(argv):
    args = list(argv[1:])
    report = None
    if "--report" in args:
        i = args.index("--report")
        if i + 1 >= len(args):
            sys.stderr.write("ERROR: --report needs a path\n")
            return 2
        report = args[i + 1]
        del args[i:i + 2]
    if len(args) != 3:
        sys.stderr.write("usage: python make_plot.py <raw.csv> <design.json> <output_dir> "
                         "[--report stats.json]\n")
        return 2
    try:
        run(args[0], args[1], args[2], report)
    except InputError as exc:
        sys.stderr.write("ERROR: %s\n" % exc)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
