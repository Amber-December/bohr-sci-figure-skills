#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Battery charge/discharge curves + cycling performance figure.

Usage:
    python plot_cycles.py <data.csv> <request.json> <output_dir>

Writes into <output_dir>:
    figure.svg          the figure (text kept as text, elements carry gid)
    figure.png          preview (best effort)
    cycle_summary.csv   per-cycle capacities, Coulombic efficiency, retention
    plot_report.json    what was recognised, what was skipped, warnings

Only numpy and matplotlib are required.
Exit code 0 = figure written; 2 = input problem (message on stderr, no figure).
"""
from __future__ import print_function

import csv
import io
import json
import logging
import math
import os
import re
import sys

import numpy as np

REST, CHG, DCHG = 0, 1, 2
SIDE_NAME = {CHG: "charge", DCHG: "discharge"}
DEFAULT_CYCLES = [1, 2, 5, 10, 20, 50, 100, 200, 500]

# Colours for the selected cycles: far apart in hue and lightness, all dark
# enough to be read as text on white.
CYCLE_COLORS = [
    "#000000",  # black
    "#D62728",  # red
    "#1F77B4",  # blue
    "#2CA02C",  # green
    "#FF7F0E",  # orange
    "#9467BD",  # purple
    "#17BECF",  # cyan
    "#8C564B",  # brown
    "#E377C2",  # pink
    "#7F7F7F",  # grey
    "#BCBD22",  # olive
]
RET_COLOR = "#1F4E9C"
CE_COLOR = "#D55E00"


class InputError(Exception):
    """A problem with the input files that the user has to fix."""


# --------------------------------------------------------------------------
# Reading the request
# --------------------------------------------------------------------------

def _norm_token(s):
    return re.sub(r"[\s_\-]+", "", str(s).strip().lower())


def read_request(path, warnings):
    try:
        with io.open(path, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
    except (IOError, OSError) as e:
        raise InputError("cannot read request file %s: %s" % (path, e))
    except ValueError as e:
        raise InputError("request file %s is not valid JSON: %s" % (path, e))
    if not isinstance(raw, dict):
        raise InputError("request JSON must be an object with fields such as active_mass")

    req = {}

    # active mass ----------------------------------------------------------
    if raw.get("active_mass") is None:
        raise InputError("request is missing 'active_mass'; specific capacity cannot be computed")
    try:
        mass = float(raw["active_mass"])
    except (TypeError, ValueError):
        raise InputError("'active_mass' must be a number, got %r" % (raw["active_mass"],))
    if not (mass > 0) or math.isinf(mass):
        raise InputError("'active_mass' must be a positive number, got %r" % (raw["active_mass"],))
    unit = raw.get("active_mass_unit")
    if unit is None:
        unit = "mg"
        warnings.append("active_mass_unit missing; assumed mg")
    u = _norm_token(unit).replace(u"\u03bc", "u").replace(u"\u00b5", "u")
    factors = {"mg": 1e-3, "g": 1.0, "ug": 1e-6, "kg": 1e3}
    if u not in factors:
        raise InputError("'active_mass_unit' must be \"mg\" or \"g\", got %r" % (unit,))
    req["active_mass"] = mass
    req["active_mass_unit"] = u
    req["mass_g"] = mass * factors[u]

    # cycles ---------------------------------------------------------------
    cyc = raw.get("cycles")
    if cyc is None:
        cyc = list(DEFAULT_CYCLES)
        warnings.append("cycles missing; used the default list %s" % DEFAULT_CYCLES)
    if not isinstance(cyc, (list, tuple)):
        cyc = [cyc]
    cycles = []
    for c in cyc:
        try:
            fc = float(c)
        except (TypeError, ValueError):
            raise InputError("'cycles' must be a list of cycle numbers, got %r" % (c,))
        if fc != int(fc):
            raise InputError("'cycles' must contain whole numbers, got %r" % (c,))
        if int(fc) not in cycles:
            cycles.append(int(fc))
    req["cycles"] = sorted(cycles)

    # retention ------------------------------------------------------------
    base = raw.get("retention_base_cycle")
    if base is None:
        base = 1
        warnings.append("retention_base_cycle missing; assumed 1")
    try:
        fb = float(base)
        if fb != int(fb):
            raise ValueError
    except (TypeError, ValueError):
        raise InputError("'retention_base_cycle' must be a whole number, got %r" % (base,))
    req["retention_base_cycle"] = int(fb)

    rof = raw.get("retention_of")
    if rof is None:
        rof = "discharge"
        warnings.append("retention_of missing; assumed discharge")
    r = _norm_token(rof)
    if r in ("discharge", "dchg", "dis"):
        req["retention_of"] = "discharge"
    elif r in ("charge", "chg"):
        req["retention_of"] = "charge"
    else:
        raise InputError("'retention_of' must be \"discharge\" or \"charge\", got %r" % (rof,))

    # coulombic efficiency -------------------------------------------------
    ce = raw.get("coulombic_efficiency")
    if ce is None:
        ce = "discharge/charge"
        warnings.append("coulombic_efficiency missing; assumed discharge/charge")
    c = _norm_token(ce)
    if c in ("discharge/charge", "dchg/chg"):
        req["coulombic_efficiency"] = "discharge/charge"
    elif c in ("charge/discharge", "chg/dchg"):
        req["coulombic_efficiency"] = "charge/discharge"
    else:
        raise InputError("'coulombic_efficiency' must be \"discharge/charge\" or "
                         "\"charge/discharge\", got %r" % (ce,))

    # width ----------------------------------------------------------------
    w = raw.get("width_cm")
    if w is None:
        w = 8.3
        warnings.append("width_cm missing; assumed 8.3")
    try:
        w = float(w)
    except (TypeError, ValueError):
        raise InputError("'width_cm' must be a number, got %r" % (raw.get("width_cm"),))
    if not (4.0 <= w <= 40.0):
        raise InputError("'width_cm' must be a figure width in cm (8.3 or 17.1), got %r" % (w,))
    if abs(w - 8.3) > 1e-6 and abs(w - 17.1) > 1e-6:
        warnings.append("width_cm=%g is not one of 8.3 / 17.1; drawn at the requested width" % w)
    req["width_cm"] = w
    return req


# --------------------------------------------------------------------------
# Reading the table and recognising columns
# --------------------------------------------------------------------------

VOLT_UNITS = {"v": 1.0, "mv": 1e-3, "uv": 1e-6}
CURR_UNITS = {"a": 1.0, "ma": 1e-3, "ua": 1e-6}
CAP_UNITS = {"ah": 1000.0, "mah": 1.0, "uah": 1e-3}   # -> mAh


def _norm_unit(u):
    u = u.strip().lower()
    u = u.replace(u"\u03bc", "u").replace(u"\u00b5", "u")
    u = re.sub(r"[\s\.\u00b7\*\u22c5]", "", u)
    return u


def split_header(h):
    """Return (name, unit) from a header such as 'Capacity(mAh)' or 'Ewe/V'."""
    s = h.replace(u"\ufeff", "").strip()
    s = s.replace(u"\uff08", "(").replace(u"\uff09", ")")
    s = s.replace(u"\u3010", "[").replace(u"\u3011", "]")
    m = re.search(r"[\(\[]\s*([^\(\)\[\]]*?)\s*[\)\]]\s*$", s)
    if m:
        return s[:m.start()].strip(), _norm_unit(m.group(1))
    if "/" in s:
        name, unit = s.rsplit("/", 1)
        nu = _norm_unit(unit)
        if nu in VOLT_UNITS or nu in CURR_UNITS or nu in CAP_UNITS:
            return name.strip(), nu
    m = re.search(r"[\s_]([A-Za-z\u03bc\u00b5\.]{1,5})$", s)
    if m:
        nu = _norm_unit(m.group(1))
        if nu in ("mv", "ma", "mah", "ah", "uah", "ua"):
            return s[:m.start()].strip(), nu
    return s, ""


def _norm_name(name):
    n = name.strip().lower()
    n = re.sub(r"[_\-\.<>]+", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def read_table(path):
    try:
        with io.open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
            text = f.read()
    except (IOError, OSError) as e:
        raise InputError("cannot read data file %s: %s" % (path, e))
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise InputError("data file %s has no data rows" % path)
    head = lines[0]
    delim = ","
    best = head.count(",")
    for d in (";", "\t"):
        if head.count(d) > best:
            delim, best = d, head.count(d)
    rows = list(csv.reader(lines, delimiter=delim))
    headers = [h.strip() for h in rows[0]]
    ncol = len(headers)
    cols = [[] for _ in range(ncol)]
    for r in rows[1:]:
        if len(r) < ncol:
            r = r + [""] * (ncol - len(r))
        for j in range(ncol):
            cols[j].append(r[j].strip())
    return headers, cols


def _to_float(values):
    out = np.empty(len(values), dtype=float)
    for i, s in enumerate(values):
        try:
            out[i] = float(s)
        except ValueError:
            try:
                out[i] = float(s.replace(",", ""))
            except ValueError:
                out[i] = np.nan
    return out


def classify_step_text(s):
    """Map a step-type label to CHG / DCHG / REST, or None if unknown."""
    t = s.strip().lower()
    if not t:
        return None
    # discharge first: 'discharge' contains 'charge', 'dchg' contains 'chg'
    if re.search(r"dis|dchg|d[\s_\-]chg|\u653e\u7535|\u653e", t):
        return DCHG
    if re.search(r"rest|pause|idle|ocv|relax|wait|open|\u9759\u7f6e|\u6401\u7f6e|\u4f11\u7720|\u6682\u505c", t):
        return REST
    if re.search(r"chg|cha|\u5145\u7535|\u5145", t):
        return CHG
    return None


def _cap_side(name):
    n = _norm_name(name)
    if re.search(r"dis|dchg|d chg|\u653e\u7535|\u653e", n):
        return DCHG
    if re.search(r"chg|charge|cha |\u5145\u7535|\u5145", n):
        return CHG
    return None


def identify_columns(headers, cols, warnings):
    info = []
    for j, h in enumerate(headers):
        name, unit = split_header(h)
        info.append({"index": j, "header": h, "name": _norm_name(name), "unit": unit})

    def numeric_fraction(j):
        vals = cols[j]
        n = len(vals)
        step = max(1, n // 2000)
        sample = vals[::step]
        ok = 0
        for s in sample:
            try:
                float(s)
                ok += 1
            except ValueError:
                pass
        return ok / float(max(1, len(sample)))

    found = {}

    # ---- cycle column ----
    cands = []
    for c in info:
        n = c["name"]
        if re.search(r"cycle|\u5faa\u73af|\u5708", n) and not re.search(
                r"time|\u65f6\u95f4|cap|\u5bb9\u91cf|energy|\u80fd\u91cf|life|efficien|\u6548\u7387", n):
            if c["unit"] in VOLT_UNITS or c["unit"] in CURR_UNITS or c["unit"] in CAP_UNITS:
                continue
            if numeric_fraction(c["index"]) > 0.9:
                cands.append(c)
    if cands:
        found["cycle"] = cands[0]

    # ---- step type column ----
    best = None
    for c in info:
        if numeric_fraction(c["index"]) > 0.5:
            continue
        vals = cols[c["index"]]
        uniq = set(vals)
        if len(uniq) > 200:
            continue
        known = dict((u, classify_step_text(u)) for u in uniq)
        hit = sum(1 for v in vals if known[v] is not None)
        frac = hit / float(max(1, len(vals)))
        name_hit = bool(re.search(r"step|type|state|status|mode|\u5de5\u6b65|\u72b6\u6001|\u7c7b\u578b", c["name"]))
        score = frac + (0.5 if name_hit else 0.0)
        if frac >= 0.6 and (best is None or score > best[0]):
            best = (score, c)
    if best:
        found["step"] = best[1]

    # ---- voltage ----
    vc = [c for c in info if c["unit"] in VOLT_UNITS]
    named = [c for c in vc if re.search(
        r"volt|\u7535\u538b|ewe|ecell|potential|\u7535\u4f4d|^u$|^v$|^e$", c["name"])]
    if not named:
        named = [c for c in info if not c["unit"] and re.search(r"volt|\u7535\u538b", c["name"])
                 and numeric_fraction(c["index"]) > 0.9]
    if named:
        pref = [c for c in named if re.search(r"volt|\u7535\u538b", c["name"])]
        found["voltage"] = (pref or named)[0]
    elif len(vc) == 1:
        found["voltage"] = vc[0]

    # ---- current ----
    cc = [c for c in info if c["unit"] in CURR_UNITS]
    named = [c for c in cc if re.search(r"curr|\u7535\u6d41|^i$", c["name"])]
    if not named:
        named = [c for c in info if not c["unit"] and re.search(r"current|\u7535\u6d41", c["name"])
                 and numeric_fraction(c["index"]) > 0.9]
    if named:
        found["current"] = named[0]
    elif len(cc) == 1:
        found["current"] = cc[0]

    # ---- capacity ----
    capc = []
    for c in info:
        if c["unit"] not in CAP_UNITS:
            continue
        if re.search(r"energy|\u80fd\u91cf|dq|specific|\u6bd4\u5bb9\u91cf", c["name"]):
            continue
        capc.append(c)
    if not capc:
        # capacity columns without a readable unit
        for c in info:
            if c["unit"]:
                continue
            if re.search(r"capacity|\u5bb9\u91cf", c["name"]) and not re.search(
                    r"specific|\u6bd4\u5bb9\u91cf|energy|retention|\u4fdd\u6301", c["name"]) \
                    and numeric_fraction(c["index"]) > 0.9:
                capc.append(c)
        if capc:
            warnings.append("capacity column(s) %s carry no unit in the header; assumed mAh"
                            % [c["header"] for c in capc])
    chg = [c for c in capc if _cap_side(c["name"]) == CHG]
    dchg = [c for c in capc if _cap_side(c["name"]) == DCHG]
    neutral = [c for c in capc if _cap_side(c["name"]) is None]
    if chg and dchg:
        found["cap_chg"], found["cap_dchg"] = chg[0], dchg[0]
        found["cap_mode"] = "two columns (charge / discharge)"
    elif neutral:
        found["cap_chg"] = found["cap_dchg"] = neutral[0]
        found["cap_mode"] = "one column"
    elif chg or dchg:
        if chg:
            found["cap_chg"] = chg[0]
        if dchg:
            found["cap_dchg"] = dchg[0]
        found["cap_mode"] = "one-sided column"
        warnings.append("only a %s capacity column was found" % ("charge" if chg else "discharge"))
    return found, info


# --------------------------------------------------------------------------
# From rows to half-cycles
# --------------------------------------------------------------------------

def load_half_cycles(csv_path, warnings):
    headers, cols = read_table(csv_path)
    found, info = identify_columns(headers, cols, warnings)
    nrow = len(cols[0]) if cols else 0

    listing = ", ".join(repr(h) for h in headers)
    if "voltage" not in found:
        raise InputError("no voltage column recognised (need a header with unit V or mV); "
                         "columns are: " + listing)
    if "cap_chg" not in found and "cap_dchg" not in found:
        raise InputError("no capacity column recognised (need a header with unit mAh or Ah); "
                         "columns are: " + listing)
    if "step" not in found and "current" not in found:
        raise InputError("neither a step-type column nor a current column was recognised, "
                         "so charge and discharge cannot be told apart; columns are: " + listing)

    # voltage ------------------------------------------------------------
    vcol = found["voltage"]
    volt = _to_float(cols[vcol["index"]])
    vunit = vcol["unit"]
    if vunit in VOLT_UNITS:
        volt = volt * VOLT_UNITS[vunit]
    else:
        med = np.nanmedian(np.abs(volt)) if np.isfinite(volt).any() else 0.0
        if med > 20:
            volt = volt * 1e-3
            vunit = "mv (guessed from magnitude)"
        else:
            vunit = "v (guessed from magnitude)"
        warnings.append("voltage column %r has no unit; %s" % (vcol["header"], vunit))

    # current ------------------------------------------------------------
    cur = None
    if "current" in found:
        cur = _to_float(cols[found["current"]["index"]])

    # step kind per row ---------------------------------------------------
    kind = np.zeros(nrow, dtype=int)
    how = ""
    unknown_labels = set()
    if "step" in found:
        vals = cols[found["step"]["index"]]
        cache = {}
        for i, s in enumerate(vals):
            k = cache.get(s, -1)
            if k == -1:
                k = classify_step_text(s)
                cache[s] = k
            if k is None:
                unknown_labels.add(s)
                kind[i] = -1
            else:
                kind[i] = k
        how = "step-type column %r" % found["step"]["header"]
        if unknown_labels:
            if cur is not None:
                thr = _current_threshold(cur)
                for i in np.where(kind == -1)[0]:
                    kind[i] = CHG if cur[i] > thr else (DCHG if cur[i] < -thr else REST)
                warnings.append("step labels %s were not recognised; classified those rows by "
                                "the sign of the current" % sorted(unknown_labels)[:8])
            else:
                kind[kind == -1] = REST
                warnings.append("step labels %s were not recognised; those rows were left out"
                                % sorted(unknown_labels)[:8])
    else:
        thr = _current_threshold(cur)
        kind[cur > thr] = CHG
        kind[cur < -thr] = DCHG
        how = "sign of current column %r (negative = discharge, zero = rest)" % found["current"]["header"]
        if not (kind == DCHG).any() and (kind == CHG).any():
            warnings.append("no step-type column and the current is never negative: "
                            "discharge cannot be recognised in this file")

    # cycle number per row ------------------------------------------------
    if "cycle" in found:
        cyc_f = _to_float(cols[found["cycle"]["index"]])
        cyc_how = "column %r" % found["cycle"]["header"]
    else:
        cyc_f = _infer_cycles(kind)
        cyc_how = "inferred from the charge/discharge sequence (no cycle column found)"
        warnings.append("no cycle-number column recognised; cycles were " + cyc_how)

    # capacity ------------------------------------------------------------
    caps = {}
    cap_units = {}
    for side, key in ((CHG, "cap_chg"), (DCHG, "cap_dchg")):
        if key in found:
            c = found[key]
            arr = np.abs(_to_float(cols[c["index"]]))
            factor = CAP_UNITS.get(c["unit"], 1.0)
            caps[side] = arr * factor
            cap_units[side] = c["unit"] or "mah (assumed)"

    half = {}        # (cycle, side) -> dict(q=mAh cumulative, v=V)
    running_total = {}
    for side in (CHG, DCHG):
        if side not in caps:
            continue
        ok = (kind == side) & np.isfinite(cyc_f) & np.isfinite(caps[side]) & np.isfinite(volt)
        idx = np.where(ok)[0]
        if idx.size == 0:
            continue
        cyc_i = np.round(cyc_f[idx]).astype(int)
        groups = {}
        order = []
        for pos, c in zip(idx, cyc_i):
            if c not in groups:
                groups[c] = []
                order.append(c)
            groups[c].append(pos)
        # does this column keep counting across cycles instead of restarting?
        firsts = [caps[side][groups[c][0]] for c in order]
        lasts = [caps[side][groups[c][-1]] for c in order]
        cont = 0
        for k in range(1, len(order)):
            if lasts[k - 1] > 0 and firsts[k] >= 0.9 * lasts[k - 1]:
                cont += 1
        running = len(order) >= 3 and cont >= 0.8 * (len(order) - 1)
        running_total[side] = running
        if running:
            warnings.append("%s capacity keeps counting across cycles instead of restarting; "
                            "each half-cycle was re-zeroed at its first sample"
                            % SIDE_NAME[side])
        for c in order:
            rows = np.array(groups[c], dtype=int)
            q = caps[side][rows].astype(float)
            if running:
                q = q - q[0]
            q = _stitch(q)
            half[(int(c), side)] = {"q": q, "v": volt[rows].astype(float)}

    if not half:
        raise InputError("no charge or discharge rows were found in the data "
                         "(steps recognised from %s)" % how)

    meta = {
        "rows": nrow,
        "columns": {
            "cycle": found["cycle"]["header"] if "cycle" in found else None,
            "step_type": found["step"]["header"] if "step" in found else None,
            "voltage": found["voltage"]["header"],
            "current": found["current"]["header"] if "current" in found else None,
            "charge_capacity": found["cap_chg"]["header"] if "cap_chg" in found else None,
            "discharge_capacity": found["cap_dchg"]["header"] if "cap_dchg" in found else None,
        },
        "units": {
            "voltage": vunit,
            "charge_capacity": cap_units.get(CHG),
            "discharge_capacity": cap_units.get(DCHG),
        },
        "capacity_layout": found.get("cap_mode"),
        "steps_recognised_by": how,
        "cycles_recognised_by": cyc_how,
        "rows_charge": int((kind == CHG).sum()),
        "rows_discharge": int((kind == DCHG).sum()),
        "rows_rest_or_other": int(nrow - (kind == CHG).sum() - (kind == DCHG).sum()),
    }
    return half, meta


def _current_threshold(cur):
    a = np.abs(cur[np.isfinite(cur)])
    a = a[a > 0]
    if a.size == 0:
        return 0.0
    return 5e-4 * float(np.percentile(a, 95))


def _infer_cycles(kind):
    """Cycle numbers when the file has no cycle column: a new cycle starts each
    time the first kind of half-cycle comes round again."""
    out = np.full(len(kind), np.nan)
    first = None
    cyc = 0
    seen_other = True
    for i, k in enumerate(kind):
        if k in (CHG, DCHG):
            if first is None:
                first = k
            if k == first and seen_other:
                cyc += 1
                seen_other = False
            elif k != first:
                seen_other = True
        out[i] = max(cyc, 1)
    return out


def _stitch(q):
    """Join steps whose counters restart at zero (e.g. CC then CV charge) into
    one cumulative capacity."""
    if q.size == 0:
        return q
    out = np.empty_like(q)
    offset = 0.0
    out[0] = q[0]
    for i in range(1, q.size):
        if q[i] < q[i - 1] - (1e-9 + 1e-7 * abs(q[i - 1])):
            offset += q[i - 1]
        out[i] = q[i] + offset
    return out


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------

def compute_metrics(half, req):
    mass_g = req["mass_g"]
    cycles = sorted(set(c for (c, _s) in half))
    spec = {}
    for (c, s), h in half.items():
        spec[(c, s)] = float(np.max(h["q"])) / mass_g      # mAh g^-1
    rside = DCHG if req["retention_of"] == "discharge" else CHG
    base = spec.get((req["retention_base_cycle"], rside))
    rows = []
    for c in cycles:
        qc = spec.get((c, CHG))
        qd = spec.get((c, DCHG))
        ce = None
        if qc is not None and qd is not None:
            num, den = (qd, qc) if req["coulombic_efficiency"] == "discharge/charge" else (qc, qd)
            if den > 0:
                ce = 100.0 * num / den
        ret = None
        qr = spec.get((c, rside))
        if qr is not None and base is not None and base > 0:
            ret = 100.0 * qr / base
        rows.append({"cycle": c, "charge": qc, "discharge": qd, "ce": ce, "retention": ret})
    return rows, base


# --------------------------------------------------------------------------
# Figure
# --------------------------------------------------------------------------

def _nice_ticks(lo, hi, nbins, integer=False, floor=None):
    from matplotlib.ticker import MaxNLocator
    loc = MaxNLocator(nbins=nbins, steps=[1, 2, 2.5, 5, 10], integer=integer)
    ticks = [float(t) for t in loc.tick_values(lo, hi)]
    eps = 1e-9 * max(1.0, abs(hi - lo))
    ticks = [t for t in ticks if lo - eps <= t <= hi + eps]
    if floor is not None:
        ticks = [t for t in ticks if t >= floor - eps]
    return ticks


def _fmt_ticks(ticks):
    """Plain decimal labels with one shared number of decimals."""
    dec = 0
    for d in range(0, 7):
        if all(abs(t - round(t, d)) < 1e-9 * max(1.0, abs(t)) for t in ticks):
            dec = d
            break
    labels = []
    for t in ticks:
        v = round(t, dec)
        if v == 0:
            v = 0.0
        labels.append(("%." + str(dec) + "f") % v)
    return labels


def make_figure(half, rows, req, out_dir, warnings):
    import warnings as _pywarn
    # Arial has no superscript-minus glyph. The SVG keeps the character as
    # text, so the missing-glyph notice from layout passes is irrelevant.
    _pywarn.filterwarnings("ignore", message=".*[Gg]lyph.*")
    import matplotlib
    matplotlib.use("Agg")
    logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    from matplotlib.ticker import FixedLocator, FixedFormatter, NullLocator

    FS = 7.0        # axis labels, panel letters
    FS_S = 6.0      # tick labels, legends
    plt.rcParams.update({
        "svg.fonttype": "none",
        "font.family": ["Arial"],
        "font.size": FS,
        "axes.unicode_minus": False,
        "axes.linewidth": 0.5,
        "path.simplify": False,
        "svg.hashsalt": "plot_cycles",
        "xtick.direction": "out",
        "ytick.direction": "out",
        "xtick.major.width": 0.5,
        "ytick.major.width": 0.5,
        "xtick.major.size": 2.5,
        "ytick.major.size": 2.5,
        "pdf.fonttype": 42,
    })

    mass_g = req["mass_g"]
    data_cycles = sorted(set(c for (c, _s) in half))
    plotted = [c for c in req["cycles"] if c in data_cycles]
    skipped = [c for c in req["cycles"] if c not in data_cycles]

    # ---- layout (inches) -------------------------------------------------
    W = req["width_cm"] / 2.54
    wide = req["width_cm"] > 12.0
    L, R = 0.47, 0.10            # left / right margins around each axes
    TOP, BOT = 0.40, 0.36        # room for legend rows / x label
    if wide:
        AH = 1.95
        H = TOP + AH + BOT
        gap = 0.30
        AW = (W - 2 * L - 2 * R - gap) / 2.0
        boxes = [(L, BOT, AW, AH), (L + AW + R + gap + L, BOT, AW, AH)]
    else:
        AH = 1.75
        H = 2 * (TOP + AH + BOT)
        AW = W - L - R
        boxes = [(L, BOT + AH + TOP + BOT, AW, AH), (L, BOT, AW, AH)]
    fig = plt.figure(figsize=(W, H))
    axes = [fig.add_axes([x / W, y / H, w / W, h / H]) for (x, y, w, h) in boxes]
    ax1, ax2 = axes
    for ax in axes:
        ax.set_xscale("linear")
        ax.set_yscale("linear")
        for sp in ("top", "right"):
            ax.spines[sp].set_visible(True)
        ax.tick_params(labelsize=FS_S, pad=2, top=False, right=False)
        ax.xaxis.set_minor_locator(NullLocator())
        ax.yaxis.set_minor_locator(NullLocator())

    # ---- panel a: voltage profiles ---------------------------------------
    handles, labels, label_colors = [], [], []
    qmax, vmin, vmax = 0.0, np.inf, -np.inf
    drawn = []
    for k, c in enumerate(plotted):
        color = CYCLE_COLORS[k % len(CYCLE_COLORS)]
        any_line = False
        for side, prefix in ((CHG, "chg"), (DCHG, "dchg")):
            h = half.get((c, side))
            if h is None:
                continue
            x = h["q"] / mass_g
            y = h["v"]
            ax1.plot(x, y, "-", color=color, lw=0.9, gid="%s-%d" % (prefix, c),
                     solid_joinstyle="round", solid_capstyle="butt", clip_on=False)
            drawn.append("%s-%d" % (prefix, c))
            qmax = max(qmax, float(np.max(x)))
            vmin = min(vmin, float(np.min(y)))
            vmax = max(vmax, float(np.max(y)))
            any_line = True
        if any_line:
            handles.append(Line2D([], [], color=color, lw=1.2))
            labels.append("%d" % c)
            label_colors.append(color)

    if drawn:
        if qmax <= 0:
            qmax = 1.0
        ax1.set_xlim(-0.035 * qmax, 1.045 * qmax)
        span = vmax - vmin
        pad = 0.06 * span if span > 0 else 0.1
        ax1.set_ylim(vmin - pad, vmax + pad)
    else:
        ax1.set_xlim(-1, 100)
        ax1.set_ylim(0, 5)
        warnings.append("none of the requested cycles %s exists in the data; "
                        "the voltage-profile panel is empty" % req["cycles"])
    xl, yl = ax1.get_xlim(), ax1.get_ylim()
    xt = _nice_ticks(xl[0], xl[1], 5, floor=0.0)
    yt = _nice_ticks(yl[0], yl[1], 5, floor=0.0 if vmin >= 0 else None)
    ax1.xaxis.set_major_locator(FixedLocator(xt))
    ax1.xaxis.set_major_formatter(FixedFormatter(_fmt_ticks(xt)))
    ax1.yaxis.set_major_locator(FixedLocator(yt))
    ax1.yaxis.set_major_formatter(FixedFormatter(_fmt_ticks(yt)))
    ax1.set_xlim(xl)
    ax1.set_ylim(yl)
    ax1.set_xlabel(u"Specific capacity (mAh g\u207b\u00b9)", fontsize=FS, labelpad=2)
    ax1.set_ylabel("Voltage (V)", fontsize=FS, labelpad=2)

    if handles:
        # Legend above the plot area, first entry is the word "Cycle".
        # One row when it fits the panel width, otherwise two rows with the
        # numbers reading left to right.
        blank = Line2D([], [], linestyle="none")

        def build(two_rows):
            if not two_rows:
                eh, el, ei = [blank] + handles, ["Cycle"] + labels, [None] + list(range(len(labels)))
                ncol = len(el)
            else:
                per = int(math.ceil(len(labels) / 2.0))
                eh, el, ei = [blank, blank], ["Cycle", ""], [None, None]
                for col in range(per):          # legend fills column by column
                    for i in (col, col + per):
                        if i < len(labels):
                            eh.append(handles[i]); el.append(labels[i]); ei.append(i)
                        else:
                            eh.append(blank); el.append(""); ei.append(None)
                ncol = per + 1
            leg = ax1.legend(eh, el, loc="lower left", bbox_to_anchor=(0.0, 1.01), ncol=ncol,
                             frameon=False, fontsize=FS_S, handlelength=1.3,
                             handletextpad=0.4, columnspacing=0.9, labelspacing=0.25,
                             borderaxespad=0.0, borderpad=0.2)
            for i, txt in zip(ei, leg.get_texts()):
                if i is not None:
                    txt.set_gid("cyclabel-%s" % labels[i])
                    txt.set_color(label_colors[i])
            return leg

        leg = build(False)
        try:
            fig.canvas.draw()
            rend = fig.canvas.get_renderer()
            too_wide = leg.get_window_extent(rend).x1 > fig.bbox.x1 - 2.0
        except Exception:
            too_wide = len(labels) > 5
        if too_wide and len(labels) > 1:
            leg.remove()
            build(True)

    # ---- panel b: cycling performance ------------------------------------
    rx = [r["cycle"] for r in rows if r["retention"] is not None]
    ry = [r["retention"] for r in rows if r["retention"] is not None]
    cx = [r["cycle"] for r in rows if r["ce"] is not None]
    cy = [r["ce"] for r in rows if r["ce"] is not None]
    npts = max(len(rx), len(cx), 1)
    ms = 3.0 if npts <= 60 else (2.2 if npts <= 200 else 1.4)
    ax2.plot(rx, ry, linestyle="none", marker="o", ms=ms, mfc=RET_COLOR, mec=RET_COLOR,
             mew=0.4, gid="retention", clip_on=False, label="Capacity retention")
    ax2.plot(cx, cy, linestyle="none", marker="s", ms=ms, mfc="white", mec=CE_COLOR,
             mew=0.5, gid="ce", clip_on=False, label="Coulombic efficiency")

    c_lo, c_hi = min(data_cycles), max(data_cycles)
    cpad = max(0.6, 0.04 * (c_hi - c_lo))
    ax2.set_xlim(min(c_lo, 1) - cpad, c_hi + cpad)
    allv = ry + cy
    if allv:
        lo, hi = min(allv), max(allv)
        pad = max(0.08 * (hi - lo), 1.0)
        ax2.set_ylim(lo - pad, hi + pad)
    else:
        ax2.set_ylim(0, 110)
    xl, yl = ax2.get_xlim(), ax2.get_ylim()
    xt = _nice_ticks(xl[0], xl[1], 6, integer=True, floor=0.0)
    yt = _nice_ticks(yl[0], yl[1], 5, floor=0.0 if (not allv or min(allv) >= 0) else None)
    ax2.xaxis.set_major_locator(FixedLocator(xt))
    ax2.xaxis.set_major_formatter(FixedFormatter(_fmt_ticks(xt)))
    ax2.yaxis.set_major_locator(FixedLocator(yt))
    ax2.yaxis.set_major_formatter(FixedFormatter(_fmt_ticks(yt)))
    ax2.set_xlim(xl)
    ax2.set_ylim(yl)
    ax2.set_xlabel("Cycle number", fontsize=FS, labelpad=2)
    ax2.set_ylabel("Capacity retention /\nCoulombic efficiency (%)", fontsize=FS, labelpad=2,
                   linespacing=1.1)
    ax2.legend(loc="lower left", bbox_to_anchor=(0.0, 1.01), ncol=2, frameon=False,
               fontsize=FS_S, handlelength=1.0, handletextpad=0.3, columnspacing=1.2,
               borderaxespad=0.0, borderpad=0.2, numpoints=1, markerscale=3.0 / ms)

    # ---- panel letters ---------------------------------------------------
    for ax, letter, (bx, by, bw, bh) in zip(axes, "ab", boxes):
        fig.text((bx - L + 0.03) / W, (by + bh + 0.10) / H, letter, fontsize=FS,
                 fontweight="bold", ha="left", va="bottom")

    # ---- save ------------------------------------------------------------
    svg_path = os.path.join(out_dir, "figure.svg")
    try:
        fig.savefig(svg_path, format="svg", metadata={"Date": None})
    except TypeError:
        fig.savefig(svg_path, format="svg")
    layout = _self_check(fig, axes, req)
    try:
        # the PNG is rasterised, so write the exponent with mathtext there
        plt.rcParams["mathtext.default"] = "regular"
        ax1.set_xlabel(r"Specific capacity (mAh g$^{-1}$)", fontsize=FS, labelpad=2)
        fig.savefig(os.path.join(out_dir, "figure.png"), format="png", dpi=300)
    except Exception as e:  # preview only
        warnings.append("PNG preview not written: %s" % e)
    plt.close(fig)
    return {
        "plotted_cycles": plotted,
        "requested_cycles_not_in_data": skipped,
        "curve_gids": drawn,
        "retention_points": len(rx),
        "ce_points": len(cx),
        "layout_check": layout,
    }


def _self_check(fig, axes, req):
    """Measure the drawn figure: width, text sizes, cycle labels vs curves."""
    out = {}
    try:
        from matplotlib.text import Text
        fig.canvas.draw()
        rend = fig.canvas.get_renderer()
        out["width_cm"] = round(fig.get_figwidth() * 2.54, 3)
        out["width_ok"] = abs(out["width_cm"] - req["width_cm"]) < 0.01
        texts = [t for t in fig.findobj(Text) if t.get_visible() and t.get_text().strip()]
        sizes = sorted(set(round(t.get_fontsize(), 2) for t in texts))
        out["font_sizes_pt"] = sizes
        out["font_sizes_ok"] = all(5.0 <= s <= 7.0 for s in sizes)
        boxes = [(t, t.get_window_extent(rend)) for t in texts]
        overlaps = []
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i][1], boxes[j][1]
                if a.width <= 0 or b.width <= 0:
                    continue
                if a.x0 < b.x1 and b.x0 < a.x1 and a.y0 < b.y1 and b.y0 < a.y1:
                    overlaps.append([boxes[i][0].get_text(), boxes[j][0].get_text()])
        out["text_overlaps"] = overlaps
        ax1 = axes[0]
        abox = ax1.get_window_extent(rend)
        inside = []
        for t, b in boxes:
            gid = t.get_gid() or ""
            if gid.startswith("cyclabel-") and b.x0 < abox.x1 and abox.x0 < b.x1 \
                    and b.y0 < abox.y1 and abox.y0 < b.y1:
                inside.append(gid)
        out["cycle_labels_inside_plot_area"] = inside
        figbox = fig.bbox
        outside = [t.get_text() for t, b in boxes
                   if b.x0 < figbox.x0 - 0.5 or b.x1 > figbox.x1 + 0.5
                   or b.y0 < figbox.y0 - 0.5 or b.y1 > figbox.y1 + 0.5]
        out["text_cut_by_figure_edge"] = outside
    except Exception as e:
        out["error"] = "%s: %s" % (type(e).__name__, e)
    return out


# --------------------------------------------------------------------------
# Outputs besides the figure
# --------------------------------------------------------------------------

def write_summary(rows, out_dir):
    path = os.path.join(out_dir, "cycle_summary.csv")
    with io.open(path, "w", encoding="utf-8", newline="") as f:
        f.write(u"cycle,charge_capacity_mAh_per_g,discharge_capacity_mAh_per_g,"
                u"coulombic_efficiency_percent,capacity_retention_percent\n")
        for r in rows:
            def fmt(v):
                return u"" if v is None else u"%.6g" % v
            f.write(u"%d,%s,%s,%s,%s\n" % (r["cycle"], fmt(r["charge"]), fmt(r["discharge"]),
                                           fmt(r["ce"]), fmt(r["retention"])))


def _plain(o):
    """numpy scalars -> plain Python for JSON."""
    if isinstance(o, np.bool_):
        return bool(o)
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.floating):
        return float(o)
    return str(o)


def write_report(out_dir, report):
    path = os.path.join(out_dir, "plot_report.json")
    with io.open(path, "w", encoding="utf-8") as f:
        f.write(json.dumps(report, ensure_ascii=False, indent=2, default=_plain))
        f.write(u"\n")


def _ranges(nums):
    """[1,2,3,7,9,10] -> '1-3, 7, 9-10'"""
    nums = sorted(nums)
    parts = []
    i = 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        parts.append("%d" % nums[i] if i == j else "%d-%d" % (nums[i], nums[j]))
        i = j + 1
    return ", ".join(parts)


def run(csv_path, json_path, out_dir):
    warnings = []
    req = read_request(json_path, warnings)
    half, meta = load_half_cycles(csv_path, warnings)
    rows, base = compute_metrics(half, req)

    data_cycles = [r["cycle"] for r in rows]
    full = set(range(min(min(data_cycles), 1), max(data_cycles) + 1))
    missing = sorted(full - set(data_cycles))
    only_chg = [r["cycle"] for r in rows if r["discharge"] is None]
    only_dchg = [r["cycle"] for r in rows if r["charge"] is None]
    if base is None:
        warnings.append("retention base cycle %d has no %s capacity in the data, so no "
                        "capacity-retention point is drawn (the base cycle was not replaced)"
                        % (req["retention_base_cycle"], req["retention_of"]))

    fig_info = make_figure(half, rows, req, out_dir, warnings)
    try:
        write_summary(rows, out_dir)
    except Exception as e:      # the figure is the deliverable; keep going
        warnings.append("cycle_summary.csv not written: %s" % e)

    report = {
        "status": "ok",
        "figure": "figure.svg",
        "request_used": dict((k, req[k]) for k in (
            "active_mass", "active_mass_unit", "cycles", "retention_base_cycle",
            "retention_of", "coulombic_efficiency", "width_cm")),
        "data": meta,
        "cycles_in_data": {"count": len(data_cycles), "first": min(data_cycles),
                           "last": max(data_cycles)},
        "missing_cycles": missing,
        "cycles_with_charge_only": only_chg,
        "cycles_with_discharge_only": only_dchg,
        "retention_base_specific_capacity_mAh_per_g": base,
        "figure_content": fig_info,
        "warnings": warnings,
    }
    try:
        write_report(out_dir, report)
    except Exception as e:
        print("warning: plot_report.json not written: %s" % e)

    # short human-readable summary
    print("figure.svg written to %s" % out_dir)
    print("cycles in data: %d (%s)" % (len(data_cycles), _ranges(data_cycles)))
    if missing:
        print("missing cycles: %s" % _ranges(missing))
    if only_chg:
        print("charge only: %s" % _ranges(only_chg))
    if only_dchg:
        print("discharge only: %s" % _ranges(only_dchg))
    print("curves drawn for cycles: %s; requested but absent: %s"
          % (fig_info["plotted_cycles"], fig_info["requested_cycles_not_in_data"]))
    print("points: retention %d, coulombic efficiency %d"
          % (fig_info["retention_points"], fig_info["ce_points"]))
    for w in warnings:
        print("warning: " + w)
    return 0


def main(argv):
    if len(argv) != 4:
        sys.stderr.write("usage: python plot_cycles.py <data.csv> <request.json> <output_dir>\n")
        return 2
    csv_path, json_path, out_dir = argv[1], argv[2], argv[3]
    try:
        if not os.path.isdir(out_dir):
            os.makedirs(out_dir)
    except OSError as e:
        sys.stderr.write("error: cannot create output directory %s: %s\n" % (out_dir, e))
        return 2
    try:
        return run(csv_path, json_path, out_dir)
    except InputError as e:
        sys.stderr.write("error: %s\n" % e)
        try:
            write_report(out_dir, {"status": "error", "error": str(e)})
        except Exception:
            pass
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
