#!/usr/bin/env python3
"""figedit.py - local, version-safe figure editing helpers.

Subcommands: inspect, diff, crop, recolor, paste, resize, protect, verify, compare, result, check.
Depends only on Pillow and numpy.
"""
import argparse
import hashlib
import json
import os
import sys

try:
    import numpy as np
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
except ImportError:  # pragma: no cover
    sys.stderr.write("need Pillow + numpy: pip install pillow numpy\n")
    raise


def parse_box(s):
    v = [int(round(float(x))) for x in s.split(",")]
    if len(v) != 4:
        raise SystemExit(f"bad box {s!r}; expected x0,y0,x1,y1")
    x0, y0, x1, y1 = v
    return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)


def parse_color(s):
    s = s.strip().lstrip("#")
    if "," in s:
        return tuple(int(x) for x in s.split(",")[:3])
    return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))


def load(path):
    return Image.open(path).convert("RGBA")


def save(img, path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    img.save(path)
    print(f"wrote {path} size={img.size}")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def box_mask(size, boxes, feather=0):
    m = Image.new("L", size, 0)
    d = ImageDraw.Draw(m)
    for b in boxes:
        d.rectangle(b, fill=255)
    if feather > 0:
        m = m.filter(ImageFilter.GaussianBlur(feather))
    return m


def cmd_inspect(a):
    case = json.load(open(a.case))
    print("== case_id:", case.get("case_id"), "|", case.get("title"))
    print("== output_root:", case.get("output_root", "/app/output"))
    print("== output_contract:", json.dumps(case.get("output_contract"), ensure_ascii=False))
    for f in case.get("input_files", []):
        p = f["path"]
        if not os.path.exists(p):
            print(f"-- MISSING {p}")
            continue
        ok = sha256(p) == f.get("sha256") if f.get("sha256") else None
        info = ""
        if p.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff")):
            im = Image.open(p)
            info = f"image {im.size} mode={im.mode}"
        print(f"-- {p} bytes={os.path.getsize(p)} sha_ok={ok} {info}")
        if p.lower().endswith((".json", ".md", ".txt", ".yaml", ".yml")):
            print(open(p, encoding="utf-8", errors="replace").read()[:6000])
    # other files in /input not listed
    d = os.path.dirname(a.case)
    listed = {f["path"] for f in case.get("input_files", [])}
    for n in sorted(os.listdir(d)):
        p = os.path.join(d, n)
        if p not in listed and p != a.case:
            print(f"-- (unlisted) {p}")


def cmd_diff(a):
    """Where do two versions differ? Prints bounding boxes of changed blobs (row/col projection grouping)."""
    A = load(a.a).convert("RGB"); B = load(a.b).convert("RGB")
    if A.size != B.size:
        print(json.dumps({"same_size": False, "a": A.size, "b": B.size})); return
    ch = np.abs(np.asarray(A).astype(np.int16) - np.asarray(B).astype(np.int16)).max(-1) > a.thr
    n = int(ch.sum())
    boxes = []
    if n:
        # group changed pixels: dilate by --gap via a coarse grid, then flood-fill grid cells
        g = max(1, a.gap)
        H, W = ch.shape
        gh, gw = (H + g - 1) // g, (W + g - 1) // g
        grid = np.zeros((gh, gw), bool)
        ys, xs = np.nonzero(ch)
        grid[ys // g, xs // g] = True
        seen = np.zeros_like(grid)
        for cy, cx in zip(*np.nonzero(grid)):
            if seen[cy, cx]:
                continue
            stack = [(cy, cx)]; seen[cy, cx] = True; cells = []
            while stack:
                y, x = stack.pop(); cells.append((y, x))
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        yy, xx = y + dy, x + dx
                        if 0 <= yy < gh and 0 <= xx < gw and grid[yy, xx] and not seen[yy, xx]:
                            seen[yy, xx] = True; stack.append((yy, xx))
            cy_, cx_ = zip(*cells)
            x0, y0 = min(cx_) * g, min(cy_) * g
            x1, y1 = min(W - 1, (max(cx_) + 1) * g - 1), min(H - 1, (max(cy_) + 1) * g - 1)
            sub = ch[y0:y1 + 1, x0:x1 + 1]
            yy, xx = np.nonzero(sub)
            boxes.append([x0 + int(xx.min()), y0 + int(yy.min()), x0 + int(xx.max()), y0 + int(yy.max()), int(sub.sum())])
        boxes.sort(key=lambda b: -b[4])
    print(json.dumps({"same_size": True, "changed_pixels": n,
                      "changed_ratio": round(n / ch.size, 6),
                      "blobs": [{"box_arg": ",".join(map(str, b[:4])), "pixels": b[4]} for b in boxes[: a.top]]}, indent=1))


def cmd_crop(a):
    im = load(a.image)
    c = im.crop(parse_box(a.box))
    if a.scale and a.scale != 1:
        c = c.resize((c.width * a.scale, c.height * a.scale), Image.NEAREST)
    save(c, a.out)


def cmd_findcolor(a):
    """Bounding box of pixels near a colour (optionally inside a search box), padded."""
    im = load(a.image)
    arr = np.asarray(im)[..., :3].astype(np.float32)
    H, W = arr.shape[:2]
    sx0, sy0, sx1, sy1 = parse_box(a.within) if a.within else (0, 0, W, H)
    sub = arr[sy0:sy1, sx0:sx1]
    m = np.sqrt(((sub - np.array(parse_color(a.color), np.float32)) ** 2).sum(-1)) <= a.tol
    n = int(m.sum())
    if n == 0:
        print(json.dumps({"found": False}))
        return
    ys, xs = np.nonzero(m)
    p = a.pad
    box = [max(0, int(xs.min()) + sx0 - p), max(0, int(ys.min()) + sy0 - p),
           min(W - 1, int(xs.max()) + sx0 + p), min(H - 1, int(ys.max()) + sy0 + p)]
    edge = []
    if a.within:
        if xs.min() == 0 and sx0 > 0: edge.append("left")
        if ys.min() == 0 and sy0 > 0: edge.append("top")
        if xs.max() == sub.shape[1] - 1 and sx1 < W: edge.append("right")
        if ys.max() == sub.shape[0] - 1 and sy1 < H: edge.append("bottom")
    out = {"found": True, "pixels": n, "box": box, "box_arg": ",".join(map(str, box))}
    if edge:
        out["warning"] = ("matches touch the --within edge(s) " + ",".join(edge) +
                          ": the object is probably cut off; widen --within on that side and rerun")
    print(json.dumps(out))


def cmd_palette(a):
    """Most common colours inside a box - helps pick --src for recolor/findcolor."""
    im = load(a.image).convert("RGB")
    if a.box:
        im = im.crop(parse_box(a.box))
    q = np.asarray(im).reshape(-1, 3) // 8 * 8
    vals, cnt = np.unique(q, axis=0, return_counts=True)
    order = np.argsort(-cnt)[: a.top]
    for i in order:
        r, g, b = (int(v) for v in vals[i])
        print(f"#{r:02x}{g:02x}{b:02x}  {cnt[i]}")


def cmd_recolor(a):
    im = load(a.image)
    arr = np.asarray(im).astype(np.float32)
    src = np.array(parse_color(a.src), np.float32)
    dst = np.array(parse_color(a.dst), np.float32)
    x0, y0, x1, y1 = parse_box(a.box)
    region = arr[y0:y1, x0:x1, :3]
    dist = np.sqrt(((region - src) ** 2).sum(-1))
    # weight 1 at exact match, fading to 0 at tol -> keeps anti-aliased edges
    w = np.clip(1 - dist / max(a.tol, 1e-6), 0, 1)[..., None]
    # shift colour by the same offset so shading/texture is preserved
    new = np.clip(region + (dst - src) * w, 0, 255)
    arr[y0:y1, x0:x1, :3] = new
    changed = int((w[..., 0] > 0).sum())
    save(Image.fromarray(arr.astype(np.uint8), "RGBA"), a.out)
    print(f"recolored pixels(weight>0)={changed}")


def cmd_paste(a):
    base = load(a.base)
    src = load(a.src)
    sb = parse_box(a.src_box)
    piece = src.crop(sb)
    if a.dst_size:
        w, h = (int(x) for x in a.dst_size.split(","))
        piece = piece.resize((w, h), Image.LANCZOS)
    x, y = (int(v) for v in a.dst_xy.split(","))
    out = base.copy()
    out.paste(piece, (x, y), piece if a.alpha else None)
    save(out, a.out)


def cmd_resize(a):
    im = load(a.image)
    like = Image.open(a.like)
    save(im.resize(like.size, Image.LANCZOS), a.out)


def cmd_protect(a):
    base = load(a.base)
    ed = load(a.edited)
    if ed.size != base.size:
        print(f"resizing edited {ed.size} -> {base.size}")
        ed = ed.resize(base.size, Image.LANCZOS)
    boxes = [parse_box(b) for b in a.box]
    m = box_mask(base.size, boxes, a.feather)
    # hard guarantee: nothing outside the (unfeathered) boxes changes
    hard = box_mask(base.size, boxes, 0)
    m = Image.fromarray(np.minimum(np.asarray(m), np.asarray(hard)))
    out = Image.composite(ed, base, m)
    fmt_src = Image.open(a.base)
    if fmt_src.mode in ("RGB", "P", "L"):
        out = out.convert("RGB")
    save(out, a.out)


def diff_stats(base, ed, boxes, keep_boxes, thr):
    b = np.asarray(base.convert("RGB")).astype(np.int16)
    e = np.asarray(ed.convert("RGB")).astype(np.int16)
    changed = np.abs(b - e).max(-1) > thr
    inside = np.zeros(changed.shape, bool)
    for x0, y0, x1, y1 in boxes:
        inside[y0:y1 + 1, x0:x1 + 1] = True
    res = {
        "size": list(base.size),
        "threshold": thr,
        "inside_pixels": int(inside.sum()),
        "inside_changed": int((changed & inside).sum()),
        "outside_pixels": int((~inside).sum()),
        "outside_changed": int((changed & ~inside).sum()),
    }
    res["inside_changed_ratio"] = round(res["inside_changed"] / max(1, res["inside_pixels"]), 6)
    res["outside_changed_ratio"] = round(res["outside_changed"] / max(1, res["outside_pixels"]), 6)
    ks = []
    for kb in keep_boxes:
        x0, y0, x1, y1 = kb
        ks.append({"box": list(kb), "changed": int(changed[y0:y1 + 1, x0:x1 + 1].sum())})
    res["keep_boxes"] = ks
    res["protected_ok"] = res["outside_changed_ratio"] <= 0.001 and all(k["changed"] == 0 for k in ks)
    res["target_changed"] = res["inside_changed"] > 0
    return res


def cmd_verify(a):
    base = load(a.base)
    ed = load(a.edited)
    if ed.size != base.size:
        raise SystemExit(f"size mismatch {ed.size} vs {base.size}")
    res = diff_stats(base, ed, [parse_box(b) for b in a.box], [parse_box(b) for b in (a.keep_box or [])], a.thr)
    print(json.dumps(res, indent=1))
    if a.json:
        os.makedirs(os.path.dirname(os.path.abspath(a.json)), exist_ok=True)
        json.dump(res, open(a.json, "w"), indent=1)


def _font(size):
    for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/System/Library/Fonts/Helvetica.ttc"):
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def cmd_compare(a):
    b = load(a.before).convert("RGB")
    f = load(a.after).convert("RGB")
    if f.size != b.size:
        f = f.resize(b.size, Image.LANCZOS)
    boxes = [parse_box(x) for x in (a.box or [])]
    W, H = b.size
    pad = max(10, W // 80)
    head = max(36, H // 18)
    canvas = Image.new("RGB", (W * 2 + pad * 3, H + head + pad * 2), "white")
    canvas.paste(b, (pad, head + pad))
    canvas.paste(f, (W + pad * 2, head + pad))
    d = ImageDraw.Draw(canvas)
    lw = max(2, W // 300)
    for off in (pad, W + pad * 2):
        for x0, y0, x1, y1 in boxes:
            d.rectangle([x0 + off - lw, y0 + head + pad - lw, x1 + off + lw, y1 + head + pad + lw], outline=(230, 0, 0), width=lw)
    ft = _font(max(14, head // 2))
    d.text((pad, pad // 2), a.before_label, fill="black", font=ft)
    d.text((W + pad * 2, pad // 2), a.after_label, fill="black", font=ft)
    save(canvas, a.out)


def cmd_result(a):
    case = json.load(open(a.case))
    contract = case.get("output_contract", {})
    res = {"case_id": case.get("case_id")}
    for k, spec in contract.items():
        v = spec.get("value") if isinstance(spec, dict) else None
        res[k] = v if v is not None else ""
    res["status"] = a.status
    if a.base_version:
        res["base_version"] = a.base_version
    if a.notes:
        res["changes_summary"] = a.notes
    vj = os.path.join(os.path.dirname(a.out_dir.rstrip("/")) or ".", "work", "verify.json")
    for cand in (a.verify_json, vj, "/app/work/verify.json"):
        if cand and os.path.exists(cand):
            res["checks"] = json.load(open(cand))
            break
    res["outputs_sha256"] = {}
    for k, spec in contract.items():
        v = spec.get("value") if isinstance(spec, dict) else None
        p = os.path.join(a.out_dir, v) if v else None
        if p and os.path.exists(p):
            res["outputs_sha256"][v] = sha256(p)
    out = os.path.join(a.out_dir, "result.json")
    json.dump(res, open(out, "w"), ensure_ascii=False, indent=1)
    print(open(out).read())


def cmd_check(a):
    case = json.load(open(a.case))
    ok = True
    rp = os.path.join(a.out_dir, "result.json")
    r = json.load(open(rp)) if os.path.exists(rp) else {}
    if r.get("case_id") != case.get("case_id"):
        print("FAIL result.json case_id"); ok = False
    for k, spec in case.get("output_contract", {}).items():
        if k not in r:
            print(f"FAIL result.json missing field {k}"); ok = False
        req = spec.get("required", True) if isinstance(spec, dict) else True
        if isinstance(spec, dict) and spec.get("type") == "path":
            p = os.path.join(a.out_dir, spec.get("value", ""))
            if req and (not os.path.exists(p) or os.path.getsize(p) == 0):
                print(f"FAIL missing output {p}"); ok = False
            elif p.lower().endswith(".png"):
                try:
                    Image.open(p).verify()
                except Exception as e:  # noqa
                    print(f"FAIL unreadable image {p}: {e}"); ok = False
    print("CHECK", "OK" if ok else "FAILED")
    sys.exit(0 if ok else 1)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    s = p.add_subparsers(dest="cmd", required=True)
    x = s.add_parser("inspect"); x.add_argument("--case", default="/input/case.json"); x.set_defaults(f=cmd_inspect)
    x = s.add_parser("diff"); x.add_argument("--a", required=True); x.add_argument("--b", required=True); x.add_argument("--thr", type=int, default=8); x.add_argument("--gap", type=int, default=16); x.add_argument("--top", type=int, default=20); x.set_defaults(f=cmd_diff)
    x = s.add_parser("crop"); x.add_argument("--image", required=True); x.add_argument("--box", required=True); x.add_argument("--scale", type=int, default=1); x.add_argument("--out", required=True); x.set_defaults(f=cmd_crop)
    x = s.add_parser("findcolor"); x.add_argument("--image", required=True); x.add_argument("--color", required=True); x.add_argument("--tol", type=float, default=40); x.add_argument("--within"); x.add_argument("--pad", type=int, default=6); x.set_defaults(f=cmd_findcolor)
    x = s.add_parser("palette"); x.add_argument("--image", required=True); x.add_argument("--box"); x.add_argument("--top", type=int, default=12); x.set_defaults(f=cmd_palette)
    x = s.add_parser("recolor"); x.add_argument("--image", required=True); x.add_argument("--box", required=True); x.add_argument("--src", required=True); x.add_argument("--dst", required=True); x.add_argument("--tol", type=float, default=60); x.add_argument("--out", required=True); x.set_defaults(f=cmd_recolor)
    x = s.add_parser("paste"); x.add_argument("--base", required=True); x.add_argument("--src", required=True); x.add_argument("--src-box", required=True); x.add_argument("--dst-xy", required=True); x.add_argument("--dst-size"); x.add_argument("--alpha", action="store_true"); x.add_argument("--out", required=True); x.set_defaults(f=cmd_paste)
    x = s.add_parser("resize"); x.add_argument("--image", required=True); x.add_argument("--like", required=True); x.add_argument("--out", required=True); x.set_defaults(f=cmd_resize)
    x = s.add_parser("protect"); x.add_argument("--base", required=True); x.add_argument("--edited", required=True); x.add_argument("--box", action="append", required=True); x.add_argument("--feather", type=float, default=2); x.add_argument("--out", required=True); x.set_defaults(f=cmd_protect)
    x = s.add_parser("verify"); x.add_argument("--base", required=True); x.add_argument("--edited", required=True); x.add_argument("--box", action="append", required=True); x.add_argument("--keep-box", action="append"); x.add_argument("--thr", type=int, default=8); x.add_argument("--json"); x.set_defaults(f=cmd_verify)
    x = s.add_parser("compare"); x.add_argument("--before", required=True); x.add_argument("--after", required=True); x.add_argument("--box", action="append"); x.add_argument("--before-label", default="Before (base version)"); x.add_argument("--after-label", default="After (this round)"); x.add_argument("--out", required=True); x.set_defaults(f=cmd_compare)
    x = s.add_parser("result"); x.add_argument("--case", default="/input/case.json"); x.add_argument("--out-dir", default="/app/output"); x.add_argument("--status", default="success"); x.add_argument("--base-version"); x.add_argument("--notes"); x.add_argument("--verify-json"); x.set_defaults(f=cmd_result)
    x = s.add_parser("check"); x.add_argument("--case", default="/input/case.json"); x.add_argument("--out-dir", default="/app/output"); x.set_defaults(f=cmd_check)
    a = p.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
