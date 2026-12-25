#!/usr/bin/env python3
"""Read figure.svg back and check it against the numbers written next to it.

    python verify_figure.py --from-output <request.json> <output_dir>

<output_dir> is the directory plot_cycles.py wrote (figure.svg,
cycle_summary.csv, plot_report.json). This file shares no code with
plot_cycles.py: pixel positions in the SVG are converted back to data values
through the tick marks and tick labels of the axes that contains the element,
then compared with cycle_summary.csv. The last line is RESULT: PASS or FAIL.

    python verify_figure.py <request.json> <truth.json> <figure.svg>

compares against a reference file instead (per cycle and half-cycle the
recorded capacity and the sampled curve), which is how the test cases
described in SUBMISSION.md were checked.

Checks:
  svg.width      figure width equals width_cm
  svg.text       text kept as <text>; font Arial; sizes within 5-7 pt
  axes.linear    tick labels are plain numbers on a linear scale
  axes.labels    axis labels name quantity and unit
  curves.set     exactly the expected chg-n / dchg-n elements exist
  curves.data    curve vertices (or, without a reference curve, the end capacity) match
  curves.zero    each half-cycle starts at zero specific capacity
  labels.set     one cyclabel-n per plotted cycle, none for absent cycles
  labels.clear   cycle labels do not touch curves or other text
  colors         cycles far apart in colour; charge/discharge of a cycle share one colour
  retention      points = expected cycles and values, all inside the axes
  ce             same for Coulombic efficiency
"""
import json
import math
import re
import sys
import xml.etree.ElementTree as ET

SVG = "{http://www.w3.org/2000/svg}"
XLINK = "{http://www.w3.org/1999/xlink}href"


def num_list(s):
    return [float(x) for x in re.findall(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?", s)]


def path_vertices(d):
    """Vertices of an M/L-only path (what matplotlib writes for a plain line)."""
    pts = []
    for cmd, body in re.findall(r"([MLmlHhVvCcQqZz])([^MLmlHhVvCcQqZz]*)", d):
        if cmd in "ML":
            n = num_list(body)
            for i in range(0, len(n) - 1, 2):
                pts.append((n[i], n[i + 1]))
        elif cmd in "Zz":
            pass
        else:
            raise ValueError("unexpected path command %r" % cmd)
    return pts


def style_of(el):
    st = {}
    for part in (el.get("style") or "").split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            st[k.strip()] = v.strip()
    return st


def hex_rgb(h):
    h = h.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def lab(rgb):
    def f(u):
        u = u / 255.0
        return ((u + 0.055) / 1.055) ** 2.4 if u > 0.04045 else u / 12.92
    r, g, b = [f(u) for u in rgb]
    x = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883

    def g_(t):
        return t ** (1 / 3.0) if t > 0.008856 else 7.787 * t + 16 / 116.0
    return (116 * g_(y) - 16, 500 * (g_(x) - g_(y)), 200 * (g_(y) - g_(z)))


def delta_e(a, b):
    la, lb = lab(a), lab(b)
    return math.sqrt(sum((p - q) ** 2 for p, q in zip(la, lb)))


class Fig(object):
    def __init__(self, path):
        self.tree = ET.parse(path)
        self.root = self.tree.getroot()
        self.parent = dict((c, p) for p in self.root.iter() for c in p)
        self.by_id = {}
        for el in self.root.iter():
            i = el.get("id")
            if i:
                self.by_id.setdefault(i, []).append(el)
        self.axes = {}
        for el in self.root.iter(SVG + "g"):
            i = el.get("id") or ""
            if re.match(r"axes_\d+$", i):
                self.axes[i] = self._axes_info(el)

    # -- helpers ----------------------------------------------------------
    def ancestor_axes(self, el):
        while el is not None:
            i = el.get("id") or ""
            if re.match(r"axes_\d+$", i):
                return i
            el = self.parent.get(el)
        return None

    def _axes_info(self, g):
        info = {"el": g, "xt": [], "yt": [], "bbox": None}
        # background patch: first path directly under a patch_ group
        for sub in g:
            if (sub.get("id") or "").startswith("patch_"):
                p = sub.find(SVG + "path")
                if p is not None:
                    v = path_vertices(p.get("d"))
                    xs, ys = [a for a, _ in v], [b for _, b in v]
                    info["bbox"] = (min(xs), min(ys), max(xs), max(ys))
                    break
        for sub in g.iter(SVG + "g"):
            i = sub.get("id") or ""
            m = re.match(r"(x|y)tick_\d+$", i)
            if not m:
                continue
            use = sub.find(".//" + SVG + "use")
            txt = sub.find(".//" + SVG + "text")
            if use is None or txt is None:
                continue
            label = "".join(txt.itertext()).strip()
            pos = float(use.get("x")) if m.group(1) == "x" else float(use.get("y"))
            info[m.group(1) + "t"].append((pos, label))
        for k in ("xt", "yt"):
            info[k + "_fit"] = self._fit(info[k])
        return info

    @staticmethod
    def _fit(ticks):
        """least-squares value = a*pos + b; returns (a, b, max residual, plain?)"""
        pts = []
        plain = True
        for pos, label in ticks:
            if not re.match(r"^-?\d+(\.\d+)?$", label):
                plain = False
                continue
            pts.append((pos, float(label)))
        if len(pts) < 2:
            return None
        n = float(len(pts))
        sx = sum(p for p, _ in pts)
        sy = sum(v for _, v in pts)
        sxx = sum(p * p for p, _ in pts)
        sxy = sum(p * v for p, v in pts)
        a = (n * sxy - sx * sy) / (n * sxx - sx * sx)
        b = (sy - a * sx) / n
        res = max(abs(a * p + b - v) for p, v in pts)
        span = max(v for _, v in pts) - min(v for _, v in pts)
        return {"a": a, "b": b, "res": res, "span": span, "plain": plain, "n": len(pts)}

    def fit_for(self, axes_id, key):
        """Tick calibration of an axes; a twin axes without its own ticks on one
        side borrows them from the axes drawn over the same rectangle."""
        ax = self.axes[axes_id]
        if ax[key] is not None:
            return ax[key]
        for other in self.axes.values():
            if other is not ax and other[key] is not None and ax["bbox"] and other["bbox"] and \
                    all(abs(p - q) < 0.5 for p, q in zip(ax["bbox"], other["bbox"])):
                return other[key]
        return None

    def to_data(self, axes_id, x, y):
        fx, fy = self.fit_for(axes_id, "xt_fit"), self.fit_for(axes_id, "yt_fit")
        return fx["a"] * x + fx["b"], fy["a"] * y + fy["b"]

    def texts(self):
        out = []
        for t in self.root.iter(SVG + "text"):
            st = style_of(t)
            size, fam = None, None
            if "font" in st:
                m = re.search(r"([\d.]+)px\s+(.*)$", st["font"])
                if m:
                    size, fam = float(m.group(1)), m.group(2)
            if "font-size" in st:
                size = float(re.sub(r"[a-z]+$", "", st["font-size"]))
            if "font-family" in st:
                fam = st["font-family"]
            x = float(t.get("x") or 0)
            y = float(t.get("y") or 0)
            tr = t.get("transform") or ""
            rot = 0.0
            m = re.search(r"translate\(([^)]*)\)", tr)
            if m:
                n = num_list(m.group(1))
                x += n[0]
                y += n[1] if len(n) > 1 else 0.0
            m = re.search(r"rotate\(([^)]*)\)", tr)
            if m:
                n = num_list(m.group(1))
                rot = n[0]
                if len(n) == 3 and not re.search(r"translate", tr):
                    x, y = n[1], n[2]
            content = "".join(t.itertext())
            anchor = st.get("text-anchor", "start")
            lines = content.split("\n")
            w = 0.62 * (size or 7) * max(len(s) for s in lines)
            h = 1.0 * (size or 7) * len(lines)
            if abs(abs(rot) - 90) < 1:
                # vertical text: anchor runs along y
                if anchor == "middle":
                    box = (x - h, y - w / 2, x + 0.25 * h, y + w / 2)
                elif anchor == "end":
                    box = (x - h, y, x + 0.25 * h, y + w)
                else:
                    box = (x - h, y - w, x + 0.25 * h, y)
            else:
                if anchor == "middle":
                    x0 = x - w / 2
                elif anchor == "end":
                    x0 = x - w
                else:
                    x0 = x
                box = (x0, y - 0.8 * h, x0 + w, y + 0.25 * h)
            gid = None
            p = self.parent.get(t)
            if p is not None:
                gid = p.get("id")
            out.append({"text": content, "size": size, "family": fam, "box": box, "gid": gid,
                        "fill": st.get("fill"), "el": t})
        return out


def seg_hits_box(p, q, box):
    """does segment p-q touch the rectangle?"""
    x0, y0, x1, y1 = box
    if max(p[0], q[0]) < x0 or min(p[0], q[0]) > x1 or max(p[1], q[1]) < y0 or min(p[1], q[1]) > y1:
        return False
    if x0 <= p[0] <= x1 and y0 <= p[1] <= y1:
        return True
    if x0 <= q[0] <= x1 and y0 <= q[1] <= y1:
        return True

    def cross(a, b, c, d):
        def o(u, v, w):
            return (v[0] - u[0]) * (w[1] - u[1]) - (v[1] - u[1]) * (w[0] - u[0])
        return o(a, b, c) * o(a, b, d) < 0 and o(c, d, a) * o(c, d, b) < 0
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    return any(cross(p, q, corners[i], corners[(i + 1) % 4]) for i in range(4))


def expected(req, truth):
    """Reference values from the recorded half-cycles and the request."""
    mass_g = truth["mass_g"]
    cyc = dict((int(k), v) for k, v in truth["cycles"].items())
    want = req.get("cycles")
    if want is None:
        want = [1, 2, 5, 10, 20, 50, 100, 200, 500]
    plotted = sorted(c for c in set(int(c) for c in want) if c in cyc and cyc[c])
    of = "dchg" if req.get("retention_of", "discharge") == "discharge" else "chg"
    base_c = int(req.get("retention_base_cycle", 1))
    base = cyc.get(base_c, {}).get(of, {}).get("Q_mAh")
    ce_def = req.get("coulombic_efficiency", "discharge/charge")
    ret, ce = {}, {}
    for c, h in cyc.items():
        if of in h and base:
            ret[c] = 100.0 * h[of]["Q_mAh"] / base
        if "chg" in h and "dchg" in h:
            qc, qd = h["chg"]["Q_mAh"], h["dchg"]["Q_mAh"]
            ce[c] = 100.0 * (qd / qc if ce_def == "discharge/charge" else qc / qd)
    curves = {}
    for c in plotted:
        for side in ("chg", "dchg"):
            if side in cyc[c]:
                h = cyc[c][side]
                if "q_mAh" in h:
                    curves["%s-%d" % (side, c)] = ([q / mass_g for q in h["q_mAh"]], h["v"])
                else:       # only the end capacity is known (reference = cycle_summary.csv)
                    curves["%s-%d" % (side, c)] = (None, h["Q_mAh"] / mass_g)
    return plotted, curves, ret, ce


def check(req, truth, svg_path):
    res = []

    def add(name, ok, detail=""):
        res.append({"check": name, "pass": bool(ok), "detail": detail})

    fig = Fig(svg_path)
    plotted, curves, ret, ce = expected(req, truth)

    # ---- width ---------------------------------------------------------
    w = fig.root.get("width") or ""
    m = re.match(r"([\d.]+)pt$", w)
    width_cm = float(m.group(1)) / 72.0 * 2.54 if m else None
    want_w = float(req.get("width_cm", 8.3))
    add("svg.width", width_cm is not None and abs(width_cm - want_w) < 0.02,
        "%.3f cm, wanted %.1f" % (width_cm or -1, want_w))

    # ---- text ----------------------------------------------------------
    texts = fig.texts()
    bad = [t["text"] for t in texts if t["size"] is None or not (5.0 <= t["size"] <= 7.0)]
    notarial = [t["text"] for t in texts if not t["family"] or
                not re.match(r"^['\"]?Arial['\"]?\s*(,|$)", t["family"].strip())]   # Arial first in the list
    glyph_paths = [e for e in fig.root.iter(SVG + "g") if (e.get("id") or "").startswith("text_")
                   and e.find(".//" + SVG + "text") is None]
    add("svg.text", texts and not bad and not notarial and not glyph_paths,
        "%d text elements; sizes %s; out of range %s; not Arial %s; converted to outlines %d" % (
            len(texts), sorted(set(t["size"] for t in texts)), bad[:3], notarial[:3], len(glyph_paths)))

    # ---- axes ----------------------------------------------------------
    fit_ok, det = True, []
    used = set()
    for i in fig.by_id:
        if re.match(r"(d?chg-\d+|retention|ce)$", i):
            a_ = fig.ancestor_axes(fig.by_id[i][0])
            if a_:
                used.add(a_)
    for aid in sorted(used):
        for k in ("xt_fit", "yt_fit"):
            f = fig.fit_for(aid, k)
            if f is None or not f["plain"] or f["res"] > 1e-3 * max(f["span"], 1e-9):
                fit_ok = False
            det.append("%s.%s n=%s res=%.2g%s" % (aid, k[:2], f and f["n"], f["res"] if f else -1,
                                                  "" if fig.axes[aid][k] is not None else " (borrowed)"))
    add("axes.linear", fit_ok and len(used) >= 2, "; ".join(det))

    alltext = " | ".join(t["text"].replace("\n", " ") for t in texts)
    flat = alltext.replace(u"\u2212", "-")
    need = {"mAh g-1": bool(re.search(u"mAh\\s*g\\s*(\u207b\u00b9|-\\s*1)|mAh\\s*/\\s*g", flat)),
            "voltage (V)": bool(re.search(r"\(\s*V\s*\)|/\s*V\b", flat)),
            "cycle": bool(re.search(u"[Cc]ycle|\u5faa\u73af|\u5708", flat)),
            "retention": bool(re.search(u"[Rr]etention|\u4fdd\u6301\u7387", flat)),
            "efficiency": bool(re.search(u"[Ee]fficiency|\\bCE\\b|\u5e93\u4ed1\u6548\u7387", flat)),
            "%": "%" in flat}
    add("axes.labels", all(need.values()), ", ".join(k for k, v in need.items() if not v) or "all present")

    # ---- curves --------------------------------------------------------
    have = sorted(i for i in fig.by_id if re.match(r"d?chg-\d+$", i))
    add("curves.set", sorted(curves) == have and all(len(fig.by_id[i]) == 1 for i in have),
        "expected %s, found %s" % (sorted(curves), have))

    worst_x = worst_v = worst0 = 0.0
    ok_data, ok_zero, det = True, True, []
    colors = {}
    polylines = {}
    curve_axes = None
    for gid, (xq, vq) in sorted(curves.items()):
        if gid not in fig.by_id:
            ok_data = False
            continue
        g = fig.by_id[gid][0]
        paths = [p for p in g.iter(SVG + "path") if fig.parent.get(p) is g]
        if len(paths) != 1:
            ok_data = False
            det.append("%s: %d paths" % (gid, len(paths)))
            continue
        aid = fig.ancestor_axes(g)
        curve_axes = aid
        ax = fig.axes[aid]
        px = path_vertices(paths[0].get("d"))
        polylines[gid] = px
        colors[gid] = style_of(paths[0]).get("stroke")
        if xq is None:
            # summary mode: largest capacity on the curve must equal the table value
            end = max(fig.to_data(aid, x, y)[0] for x, y in px)
            start = min(fig.to_data(aid, x, y)[0] for x, y in px)
            worst_x = max(worst_x, abs(end - vq) / max(vq, 1e-9))
            worst0 = max(worst0, abs(start))
            if abs(start) > 0.02 * max(vq, 1e-9):
                ok_zero = False
            continue
        if len(px) != len(xq):
            ok_data = False
            det.append("%s: %d vertices, %d samples" % (gid, len(px), len(xq)))
            continue
        xspan = max(max(curves[k][0]) for k in curves)
        vspan = max(max(curves[k][1]) for k in curves) - min(min(curves[k][1]) for k in curves)
        bx0, by0, bx1, by1 = ax["bbox"]
        for (x, y), q, v in zip(px, xq, vq):
            dx, dv = fig.to_data(aid, x, y)
            worst_x = max(worst_x, abs(dx - q) / xspan)
            worst_v = max(worst_v, abs(dv - v) / vspan)
            # a vertex on the axis line itself (capacity 0 at x-limit 0) still counts as inside
            if not (bx0 - 0.05 <= x <= bx1 + 0.05 and by0 - 0.05 <= y <= by1 + 0.05):
                ok_data = False
                det.append("%s: vertex outside axes" % gid)
                break
        d0, _ = fig.to_data(aid, px[0][0], px[0][1])
        worst0 = max(worst0, abs(d0 - xq[0]))
        if abs(d0 - xq[0]) > 2e-3 * xspan:
            ok_zero = False
    if worst_x > 1e-3 or worst_v > 1e-3:
        ok_data = False
    add("curves.data", ok_data, "max deviation: capacity %.2g, voltage %.2g of the plotted span; %s"
        % (worst_x, worst_v, "; ".join(det[:4])))
    add("curves.zero", ok_zero, "largest start offset %.3g mAh/g" % worst0)

    # ---- cycle labels --------------------------------------------------
    lab_ids = sorted(i for i in fig.by_id if i.startswith("cyclabel-"))
    want_ids = sorted("cyclabel-%d" % c for c in plotted)
    lab_texts = dict((t["gid"], t) for t in texts if t["gid"] and t["gid"].startswith("cyclabel-"))
    content_ok = all(k in lab_texts and re.findall(r"\d+", lab_texts[k]["text"]) == [k.split("-")[1]]
                     for k in want_ids)
    leads = sorted(i for i in fig.by_id if i.startswith("cyclead-"))
    lead_ok = all(("cyclabel-" + i.split("-")[1]) in want_ids for i in leads)
    add("labels.set", lab_ids == want_ids and content_ok and lead_ok,
        "expected %s, found %s" % (want_ids, lab_ids))

    hits = []
    for k, t in lab_texts.items():
        for gid, px in polylines.items():
            for a, b in zip(px[:-1], px[1:]):
                if seg_hits_box(a, b, t["box"]):
                    hits.append("%s on %s" % (k, gid))
                    break
        for o in texts:
            if o["el"] is t["el"]:
                continue
            a, b = t["box"], o["box"]
            if a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]:
                hits.append("%s over text %r" % (k, o["text"]))
    add("labels.clear", not hits, "; ".join(hits[:5]) or "no label touches a curve or other text")

    # ---- colours -------------------------------------------------------
    cyc_col, col_ok, det = {}, True, []
    for c in plotted:
        cs = set(colors.get("%s-%d" % (s, c)) for s in ("chg", "dchg") if "%s-%d" % (s, c) in colors)
        if len(cs) != 1 or None in cs:
            col_ok = False
            det.append("cycle %d colours %s" % (c, cs))
            continue
        cyc_col[c] = hex_rgb(cs.pop())
        t = lab_texts.get("cyclabel-%d" % c)
        if t is not None and t["fill"] and hex_rgb(t["fill"]) != cyc_col[c]:
            col_ok = False
            det.append("label %d colour differs from its curve" % c)
    dmin = None
    ks = sorted(cyc_col)
    for i in range(len(ks)):
        for j in range(i + 1, len(ks)):
            d = delta_e(cyc_col[ks[i]], cyc_col[ks[j]])
            if dmin is None or d < dmin[0]:
                dmin = (d, ks[i], ks[j])
    if dmin and dmin[0] < 25:
        col_ok = False
    add("colors", col_ok, ("closest pair: cycles %d/%d, dE=%.0f" % (dmin[1], dmin[2], dmin[0]) if dmin else
                           "single cycle") + ("; " + "; ".join(det) if det else ""))

    # ---- retention / CE ------------------------------------------------
    for gid, want in (("retention", ret), ("ce", ce)):
        els = fig.by_id.get(gid, [])
        if len(els) != 1:
            add(gid, False, "%d elements with id %s" % (len(els), gid))
            continue
        g = els[0]
        aid = fig.ancestor_axes(g)
        ax = fig.axes[aid]
        uses = [u for u in g.iter(SVG + "use")]
        got = {}
        inside = True
        dup = False
        bx0, by0, bx1, by1 = ax["bbox"]
        for u in uses:
            x, y = float(u.get("x")), float(u.get("y"))
            cx, cv = fig.to_data(aid, x, y)
            n = int(round(cx))
            if abs(cx - n) > 0.25:      # a point that does not sit on a whole cycle number
                inside = False
            if n in got:
                dup = True
            got[n] = cv
            if not (bx0 < x < bx1 and by0 < y < by1):
                inside = False
        extra = sorted(set(got) - set(want))
        lost = sorted(set(want) - set(got))
        yf = fig.fit_for(aid, "yt_fit")
        tol = max(0.02, 0.003 * abs(yf["span"])) if yf else 0.05
        worst = max([abs(got[c] - want[c]) for c in got if c in want] or [0.0])
        ok = not extra and not lost and not dup and inside and worst <= tol and len(uses) == len(want)
        add(gid, ok, "%d points, expected %d; extra %s; missing %s; max deviation %.3g %% (tolerance %.2g); "
            "all inside axes: %s; axes %s (panel of curves: %s)" % (
                len(uses), len(want), extra[:5], lost[:5], worst, tol, inside, aid, curve_axes))
    return res


def truth_from_summary(path):
    """Reference built from cycle_summary.csv (specific capacities per cycle)."""
    import csv
    cycles = {}
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            e = {}
            if r["charge_capacity_mAh_per_g"]:
                e["chg"] = {"Q_mAh": float(r["charge_capacity_mAh_per_g"])}
            if r["discharge_capacity_mAh_per_g"]:
                e["dchg"] = {"Q_mAh": float(r["discharge_capacity_mAh_per_g"])}
            cycles[r["cycle"]] = e
    return {"mass_g": 1.0, "cycles": cycles}


def main(argv):
    if len(argv) >= 4 and argv[1] == "--from-output":
        # python <this file> --from-output <request.json> <output_dir>
        import os
        req = json.load(open(argv[2], encoding="utf-8-sig"))
        rep = os.path.join(argv[3], "plot_report.json")
        if os.path.exists(rep):      # use the request as the script understood it (defaults filled in)
            req = json.load(open(rep, encoding="utf-8")).get("request_used", req)
        truth = truth_from_summary(os.path.join(argv[3], "cycle_summary.csv"))
        res = check(req, truth, os.path.join(argv[3], "figure.svg"))
        ok = all(r["pass"] for r in res)
        for r in res:
            print("%-5s %-13s %s" % ("ok" if r["pass"] else "FAIL", r["check"], r["detail"]))
        print("RESULT: %s" % ("PASS" if ok else "FAIL"))
        return 0 if ok else 1
    out_json = None
    if "--json" in argv:
        i = argv.index("--json")
        out_json = argv[i + 1]
        argv = argv[:i] + argv[i + 2:]
    req = json.load(open(argv[1], encoding="utf-8-sig"))
    truth = json.load(open(argv[2], encoding="utf-8"))
    res = check(req, truth, argv[3])
    ok = all(r["pass"] for r in res)
    for r in res:
        print("%-5s %-13s %s" % ("ok" if r["pass"] else "FAIL", r["check"], r["detail"]))
    print("RESULT: %s" % ("PASS" if ok else "FAIL"))
    if out_json:
        with open(out_json, "w", encoding="utf-8") as f:
            json.dump({"pass": ok, "checks": res}, f, ensure_ascii=False, indent=1)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
