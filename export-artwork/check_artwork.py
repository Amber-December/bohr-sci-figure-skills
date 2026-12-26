"""独立复查一份已经导出的图稿，不依赖 export_artwork.py，也不需要作图脚本。

用法: python check_artwork.py <要求.json> <图文件> [--report preflight.json] [--preview 预览.png]

逐项打印实测值；--report 会再核对预检报告写的数与这里量到的是否一致；
--preview 把文件渲染成 PNG（EPS 也可以，不需要 Ghostscript）。全部合格时退出码为 0，否则为 1。

与导出脚本的测量方法刻意不同:
  TIFF  直接解析文件头里的标签，不经过 Pillow 的字段
  PDF   用 pypdf 逐条执行页面内容流，自己跟踪坐标变换和线宽
  EPS   内置一个小型 PostScript 解释器，真正执行文件里的程序。它只认识科研绘图常用的操作符，
        遇到不认识的会直接报错；它不是 Ghostscript，不能证明文件在其他软件里的表现
"""
import argparse
import base64
import io
import json
import math
import os
import re
import struct
import sys
import zlib

MM = 25.4


# ---------------------------------------------------------------- TIFF

def read_tiff(path):
    data = open(path, "rb").read()
    order = {b"II": "<", b"MM": ">"}.get(data[:2])
    if order is None or struct.unpack(order + "H", data[2:4])[0] != 42:
        return {"format": "不是 TIFF"}
    sizes = {1: ("B", 1), 2: ("s", 1), 3: ("H", 2), 4: ("I", 4), 5: ("II", 8), 7: ("B", 1)}
    position, pages = struct.unpack(order + "I", data[4:8])[0], []
    while position:
        count, tags = struct.unpack(order + "H", data[position:position + 2])[0], {}
        for i in range(count):
            entry = data[position + 2 + 12 * i:position + 14 + 12 * i]
            tag, kind, number = struct.unpack(order + "HHI", entry[:8])
            if kind not in sizes:
                continue
            code, size = sizes[kind]
            raw = entry[8:12] if size * number <= 4 else data[struct.unpack(order + "I", entry[8:12])[0]:]
            values = struct.unpack(order + code * number, raw[:size * number]) if kind != 2 else ()
            tags[tag] = [a / b if b else 0 for a, b in zip(values[::2], values[1::2])] if kind == 5 else values
        pages.append(tags)
        end = position + 2 + 12 * count
        position = struct.unpack(order + "I", data[end:end + 4])[0]
    t = pages[0]
    unit = {2: 1.0, 3: 2.54}.get(t.get(296, (2,))[0], 0)
    dpi = [t.get(k, [0])[0] * unit for k in (282, 283)]
    samples, photo = t.get(277, (1,))[0], t.get(262, (None,))[0]
    mode = {(1, 1): "Grayscale", (0, 1): "Grayscale", (2, 3): "RGB", (5, 4): "CMYK"}.get(
        (photo, samples), f"photometric {photo}, {samples} 通道")
    extra = {(2, 4): 1, (1, 2): 1, (0, 2): 1, (5, 5): 1}.get((photo, samples))
    return {
        "format": "TIFF" if len(pages) == 1 else f"TIFF {len(pages)} 页",
        "width_mm": t[256][0] / dpi[0] * MM if dpi[0] else 0,
        "height_mm": t[257][0] / dpi[1] * MM if dpi[1] else 0,
        "dpi": min(dpi), "color_mode": mode,
        "compression": {1: "none", 5: "LZW"}.get(t.get(259, (1,))[0], str(t.get(259))),
        "transparency": "alpha channel" if extra or 338 in t else "none",
    }


# ---------------------------------------------------------------- PDF

def matmul(a, b):
    """先 a 后 b。"""
    return (a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3],
            a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3],
            a[4] * b[0] + a[5] * b[2] + b[4], a[4] * b[1] + a[5] * b[3] + b[5])


def thinnest(m):
    """变换 m 把单位长度缩得最短的那个方向的长度，乘线宽得到最细处的实际宽度。"""
    a, b, c, d = m[:4]
    s, det = a * a + b * b + c * c + d * d, a * d - b * c
    return math.sqrt(max(0.0, (s - math.sqrt(max(0.0, s * s - 4 * det * det))) / 2))


def read_pdf(path):
    from pypdf import PdfReader
    from pypdf.generic import ContentStream
    if not open(path, "rb").read(5).startswith(b"%PDF-"):
        return {"format": "不是 PDF"}
    try:                                       # 新版 pypdf 默认限制内容流长度
        from pypdf import overwrite_configuration
        overwrite_configuration(stream_parsing_work_maximum_count=10 ** 9)
    except (ImportError, TypeError):
        pass
    reader = PdfReader(path)
    page = reader.pages[0]
    box = page.cropbox
    out = {"format": "PDF" if len(reader.pages) == 1 else f"PDF {len(reader.pages)} 页",
           "width_mm": float(box.width) / 72 * MM, "height_mm": float(box.height) / 72 * MM}
    widths, set_widths, dpis, fonts, blending, shown, strokes = [], [], [], {}, set(), [0], [0]

    def get(obj, key):
        value = obj.get(key) if obj is not None else None
        return value.get_object() if value is not None and hasattr(value, "get_object") else value

    def look_at_font(font):
        base = get(font, "/BaseFont") or "unnamed"
        kind = get(font, "/Subtype")
        inner = get(font, "/DescendantFonts")
        holder = inner[0].get_object() if inner else font
        info = get(holder, "/FontDescriptor") or {}
        embedded = any(k in info for k in ("/FontFile", "/FontFile2", "/FontFile3")) or kind == "/Type3"
        fonts[str(base)] = (str(kind), embedded)

    def run(stream, resources, matrix, seen):
        state, stack = [matrix, 1.0], []
        resources = resources or {}
        for name, item in (get(resources, "/Pattern") or {}).items():
            pattern = item.get_object()
            if pattern.get("/PatternType") == 1 and id(pattern) not in seen:
                m = tuple(map(float, pattern.get("/Matrix", (1, 0, 0, 1, 0, 0))))
                run(pattern, get(pattern, "/Resources"), m, seen | {id(pattern)})
        for operands, op in ContentStream(stream, reader).operations:
            if op == b"q":
                stack.append(list(state))
            elif op == b"Q":
                state = stack.pop()
            elif op == b"cm":
                state[0] = matmul(tuple(map(float, operands)), state[0])
            elif op == b"w":
                state[1] = float(operands[0])
                set_widths.append(state[1])
            elif op in (b"S", b"s", b"B", b"B*", b"b", b"b*"):
                strokes[0] += 1
                widths.append(state[1] * thinnest(state[0]))
            elif op == b"gs":
                g = get(resources, "/ExtGState")[operands[0]].get_object()
                if "/LW" in g:
                    state[1] = float(g["/LW"])
                for key in ("/CA", "/ca"):
                    if key in g and float(g[key]) < 1:
                        blending.add(f"alpha {float(g[key]):g}")
                if g.get("/SMask", "/None") != "/None":
                    blending.add("soft mask")
                if g.get("/BM", "/Normal") not in ("/Normal", "/Compatible"):
                    blending.add("blend mode")
            elif op in (b"Tj", b"TJ", b"'", b'"'):
                shown[0] += 1
            elif op == b"Tf":
                look_at_font(get(resources, "/Font")[operands[0]].get_object())
            elif op == b"INLINE IMAGE":
                d = operands["settings"]
                m = state[0]
                dpis.extend((float(d["/W"]) / math.hypot(*m[:2]) * 72, float(d["/H"]) / math.hypot(*m[2:4]) * 72))
            elif op == b"Do":
                x = get(resources, "/XObject")[operands[0]].get_object()
                if x["/Subtype"] == "/Image":
                    m = state[0]
                    dpis.extend((x["/Width"] / math.hypot(*m[:2]) * 72, x["/Height"] / math.hypot(*m[2:4]) * 72))
                    if "/SMask" in x or "/Mask" in x:
                        blending.add("image mask")
                elif id(x) not in seen:
                    if get(get(x, "/Group"), "/S") == "/Transparency":
                        blending.add("transparency group")
                    m = matmul(tuple(map(float, x.get("/Matrix", (1, 0, 0, 1, 0, 0)))), state[0])
                    run(x, get(x, "/Resources") or resources, m, seen | {id(x)})

    contents = page.get("/Contents")
    if contents is not None:
        run(contents.get_object(), get(page, "/Resources"), (1, 0, 0, 1, 0, 0), frozenset())
    for font in (get(get(page, "/Resources"), "/Font") or {}).values():
        look_at_font(font.get_object())
    if get(get(page, "/Group"), "/S") == "/Transparency":
        out["note"] = "页面级 /Group 是透明组声明"
    text = page.extract_text() or ""
    out.update(line=min(widths) if widths else None, raw_line=min(set_widths) if set_widths else None,
               dpi=min(dpis) if dpis else None, transparency=", ".join(sorted(blending)) or "none",
               fonts=fonts, shown=shown[0], text=text, strokes=strokes[0])
    return out


# ---------------------------------------------------------------- EPS: 小型 PostScript 解释器

class PSError(Exception):
    pass


class Name(str):
    """字面名字 /x"""


class Op(str):
    """可执行名字 x"""


class Proc(list):
    pass


class Filter:
    """currentfile 上叠加的解码过滤器。"""

    def __init__(self, source, kind):
        self.source, self.kind = source, kind


MARK = object()


class PostScript:
    def __init__(self, data):
        self.data, self.pos = data, 0
        self.stack, self.dicts = [], [{}, {}]
        self.fonts, self.glyph_cache = {}, {}
        self.out, self.images = [], []
        self.widths, self.dpis, self.chars, self.missing = [], [], [], []
        self.used_fonts, self.pages = set(), 0
        self.state = {"ctm": (1, 0, 0, 1, 0, 0), "lw": 1.0, "color": (0, 0, 0), "cap": 0, "join": 0,
                      "dash": ([], 0), "font": None, "path": [], "pattern": None, "clips": 0}
        self.saved = []
        self.ink = [math.inf, math.inf, -math.inf, -math.inf]

    # ---- 词法

    def token(self):
        d, n = self.data, len(self.data)
        while self.pos < n:
            c = d[self.pos:self.pos + 1]
            if c in b" \t\r\n\f\0":
                self.pos += 1
            elif c == b"%":
                end = d.find(b"\n", self.pos)
                self.pos = n if end < 0 else end + 1
            else:
                break
        if self.pos >= n:
            return None
        c = d[self.pos:self.pos + 1]
        two = d[self.pos:self.pos + 2]
        if two in (b"<<", b">>"):
            self.pos += 2
            return Op(two.decode())
        if c in b"{}[]":
            self.pos += 1
            return Op(c.decode())
        if c == b"(":
            depth, i, buf = 1, self.pos + 1, bytearray()
            while depth:
                ch = d[i]
                if ch == 92:
                    i += 1
                    if d[i:i + 1].isdigit():
                        octal = re.match(rb"[0-7]{1,3}", d[i:i + 3])[0]
                        buf.append(int(octal, 8) & 255)
                        i += len(octal) - 1
                    else:
                        buf += {b"n": b"\n", b"r": b"\r", b"t": b"\t"}.get(d[i:i + 1], d[i:i + 1])
                else:
                    depth += (ch == 40) - (ch == 41)
                    if depth:
                        buf.append(ch)
                i += 1
            self.pos = i
            return bytes(buf)
        if c == b"<":
            end = d.index(b">", self.pos)
            text = re.sub(rb"\s", b"", d[self.pos + 1:end])
            self.pos = end + 1
            return bytes.fromhex((text + b"0" * (len(text) % 2)).decode())
        m = re.compile(rb"/{0,2}[^\s()<>\[\]{}/%]*").match(d, self.pos)
        self.pos = m.end()
        word = m[0].decode("latin-1")
        if word.startswith("/"):
            return Name(word.lstrip("/"))
        if not word:
            raise PSError(f"无法识别的字符 {c!r}")
        try:
            return int(word)
        except ValueError:
            try:
                return float(word)
            except ValueError:
                return Op(word)

    def procedure(self):
        body = Proc()
        while True:
            t = self.token()
            if t is None:
                raise PSError("过程没有结束")
            if t == "}" and isinstance(t, Op):
                return body
            body.append(self.procedure() if t == "{" and isinstance(t, Op) else t)

    # ---- 执行

    def run(self):
        while True:
            t = self.token()
            if t is None:
                return self
            if isinstance(t, Op) and t == "{":
                self.stack.append(self.procedure())
            else:
                self.step(t)

    def step(self, t):
        if not isinstance(t, Op):
            self.stack.append(t)
            return
        for d in reversed(self.dicts):
            if t in d:
                value = d[t]
                if isinstance(value, Proc):
                    self.call(value)
                else:
                    self.step(value) if isinstance(value, Op) else self.stack.append(value)
                return
        method = OPERATORS.get(str(t))
        if method is None:
            raise PSError(f"不认识的操作符 {t!r}")
        method(self)

    def call(self, proc):
        for t in proc:
            if isinstance(t, Proc):
                self.stack.append(t)
            else:
                self.step(t)

    def pop(self, n=None):
        if n is None:
            return self.stack.pop()
        if n > len(self.stack):
            raise PSError("操作数不够")
        values = self.stack[len(self.stack) - n:]
        del self.stack[len(self.stack) - n:]
        return values

    # ---- 图形

    def at(self, x, y):
        a, b, c, d, e, f = self.state["ctm"]
        return a * x + c * y + e, b * x + d * y + f

    def path_text(self, path=None):
        path = self.state["path"] if path is None else path
        return " ".join(" ".join("%.4f" % v for v in p[1:]) + " " + p[0] for p in path)

    def touch(self, grow=0.0, path=None):
        if self.state["clips"] > 1:            # 有额外裁剪时，墨迹范围不好界定，跳过
            return
        for p in (self.state["path"] if path is None else path):
            for x, y in zip(p[1::2], p[2::2]):
                self.ink = [min(self.ink[0], x - grow), min(self.ink[1], y - grow),
                            max(self.ink[2], x + grow), max(self.ink[3], y + grow)]

    def fill(self, rule="f"):
        path = self.state["path"]
        if path:
            if self.state["pattern"]:
                self.fill_pattern(path)
            else:
                self.out.append("%.5f %.5f %.5f rg %s %s" % (*self.state["color"], self.path_text(), rule))
            self.touch()
        self.state["path"] = []

    def fill_pattern(self, path):
        spec, matrix = self.state["pattern"]
        xs = [v for p in path for v in p[1::2]]
        ys = [v for p in path for v in p[2::2]]
        kept, self.state = self.state, dict(self.state, pattern=None, clips=9)
        self.out.append("q %s W n" % self.path_text(path))
        sx, sy = spec["XStep"], spec["YStep"]
        ox, oy = matrix[4], matrix[5]
        for i in range(math.floor((min(xs) - ox) / sx), math.ceil((max(xs) - ox) / sx)):
            for j in range(math.floor((min(ys) - oy) / sy), math.ceil((max(ys) - oy) / sy)):
                self.state["ctm"] = matmul((1, 0, 0, 1, i * sx, j * sy), matrix)
                self.state["path"] = []
                self.out.append("q")
                self.stack.append(spec)
                self.call(spec["PaintProc"])
                self.out.append("Q")
        self.out.append("Q")
        self.state = kept

    def stroke(self):
        s = self.state
        if s["path"]:
            width = s["lw"] * thinnest(s["ctm"])
            self.widths.append(width)
            k = math.sqrt(abs(s["ctm"][0] * s["ctm"][3] - s["ctm"][1] * s["ctm"][2]))
            dash = " ".join("%.4f" % (v * k) for v in s["dash"][0])
            self.out.append("%.5f %.5f %.5f RG %.5f w %d J %d j [%s] %.4f d %s S" % (
                *s["color"], s["lw"] * k, s["cap"], s["join"], dash, s["dash"][1] * k, self.path_text()))
            self.touch(width / 2)
        s["path"] = []

    def glyph(self, name):
        font, matrix = self.state["font"]
        self.used_fonts.add(font["FontName"])
        if font["FontType"] != 42:          # 不画这个字；字体一项会判不合格
            return
        key = (id(font), name)
        if key not in self.glyph_cache:
            if "_tt" not in font:
                from fontTools.ttLib import TTFont
                blob = b"".join(s[:-1] if len(s) % 2 else s for s in font["sfnts"])
                font["_tt"] = TTFont(io.BytesIO(blob), lazy=False)
            from fontTools.pens.recordingPen import DecomposingRecordingPen
            from fontTools.pens.basePen import decomposeQuadraticSegment
            tt = font["_tt"]
            gid = font["CharStrings"].get(name)
            if gid is None or (gid == 0 and name != ".notdef"):
                self.missing.append(name)
                gid = 0
            pen = DecomposingRecordingPen(tt.getGlyphSet())
            tt.getGlyphSet()[tt.getGlyphName(gid)].draw(pen)
            upem, items, last = tt["head"].unitsPerEm, [], (0, 0)
            for op, args in pen.value:
                if op == "moveTo":
                    items.append(("m", args[0]))
                    last = args[0]
                elif op == "lineTo":
                    items.append(("l", args[0]))
                    last = args[0]
                elif op == "qCurveTo":
                    if args[-1] is None:         # 全部是控制点的闭合轮廓
                        start = tuple((a + b) / 2 for a, b in zip(args[-2], args[0]))
                        items.append(("m", start))
                        last, args = start, (*args[:-1], start)
                    for c, e in decomposeQuadraticSegment(args):
                        c1 = tuple(p + 2 / 3 * (q - p) for p, q in zip(last, c))
                        c2 = tuple(p + 2 / 3 * (q - p) for p, q in zip(e, c))
                        items.append(("c", c1, c2, e))
                        last = e
                elif op == "closePath":
                    items.append(("h",))
            advance = tt["hmtx"][tt.getGlyphName(gid)][0] / upem
            self.glyph_cache[key] = ([(i[0], *[(p[0] / upem, p[1] / upem) for p in i[1:]]) for i in items], advance)
        items, advance = self.glyph_cache[key]
        if not self.state["path"]:
            raise PSError("显示文字前没有当前点")
        px, py = self.state["path"][-1][-2:]
        ctm = self.state["ctm"]
        base = (*ctm[:4], px, py)
        m = matmul(matrix, base)
        path = []
        for item in items:
            path.append((item[0], *[v for p in item[1:] for v in
                                    (m[0] * p[0] + m[2] * p[1] + m[4], m[1] * p[0] + m[3] * p[1] + m[5])]))
        if path:
            self.out.append("%.5f %.5f %.5f rg %s f" % (*self.state["color"], self.path_text(path)))
            self.touch(path=path)
        self.chars.append(name)
        self.state["path"] = [("m", m[0] * advance + m[4], m[1] * advance + m[5])]

    def image(self, w, h, matrix, pixels):
        if [abs(a - b) > 1e-6 for a, b in zip(matrix, (w, 0, 0, -h, 0, h))].count(True):
            raise PSError(f"没见过的位图方向 {matrix}")
        if len(pixels) != w * h * 3:
            raise PSError(f"位图数据长度不对: {len(pixels)} != {w * h * 3}")
        m = self.state["ctm"]
        self.dpis += [w / math.hypot(*m[:2]) * 72, h / math.hypot(*m[2:4]) * 72]
        self.out.append("q %.6f %.6f %.6f %.6f %.6f %.6f cm /Im%d Do Q" % (*m, len(self.images)))
        self.images.append((w, h, pixels))
        self.touch(path=[("m", *self.at(0, 0)), ("l", *self.at(1, 1))])

    def read_source(self, source, size):
        """从程序文本中读取位图数据。"""
        if isinstance(source, Proc):            # currentfile <字符串> readhexstring pop
            m = re.compile(rb"\s*([0-9A-Fa-f\s]*)").match(self.data, self.pos)
            text = re.sub(rb"\s", b"", m[1])[:size * 2]
            if len(text) < size * 2:
                raise PSError("位图数据不完整")
            seen = 0
            for piece in re.compile(rb"[0-9A-Fa-f]+").finditer(self.data, self.pos):
                if seen + len(piece[0]) >= size * 2:
                    self.pos = piece.start() + size * 2 - seen
                    break
                seen += len(piece[0])
            return bytes.fromhex(text.decode())
        kinds = []
        while isinstance(source, Filter):
            kinds.append(source.kind)
            source = source.source
        if source != "currentfile" or kinds[-1] != "ASCII85Decode":
            raise PSError(f"没见过的数据来源 {kinds}")
        end = self.data.index(b"~>", self.pos)
        blob = base64.a85decode(self.data[self.pos:end])
        self.pending = end + 2
        for kind in reversed(kinds[:-1]):
            if kind == "FlateDecode":
                blob = zlib.decompress(blob)
            elif kind == "DCTDecode":
                from PIL import Image
                blob = Image.open(io.BytesIO(blob)).convert("RGB").tobytes()
            else:
                raise PSError(f"没见过的过滤器 {kind}")
        return blob

    def to_pdf(self, width, height):
        import pymupdf
        doc = pymupdf.open()
        page = doc.new_page(width=width, height=height)
        names = []
        for i, (w, h, pixels) in enumerate(self.images):
            xref = doc.get_new_xref()
            doc.update_object(xref, f"<</Type/XObject/Subtype/Image/Width {w}/Height {h}"
                                    "/ColorSpace/DeviceRGB/BitsPerComponent 8>>")
            doc.update_stream(xref, pixels)
            names.append(f"/Im{i} {xref} 0 R")
        doc.xref_set_key(page.xref, "Resources", f"<</XObject<<{' '.join(names)}>>>>")
        contents = doc.get_new_xref()
        doc.update_object(contents, "<<>>")
        doc.update_stream(contents, "\n".join(self.out).encode())
        doc.xref_set_key(page.xref, "Contents", f"{contents} 0 R")
        return doc


OPERATORS = {}


def operator(*names):
    def add(f):
        for n in names:
            OPERATORS[n] = f
        return f
    return add


def simple(name, count, f):
    def run(ps):
        ps.stack.append(f(*ps.pop(count)))
    OPERATORS[name] = run


for _n, _c, _f in [
    ("add", 2, lambda a, b: a + b), ("sub", 2, lambda a, b: a - b), ("mul", 2, lambda a, b: a * b),
    ("div", 2, lambda a, b: a / b), ("neg", 1, lambda a: -a), ("eq", 2, lambda a, b: a == b),
    ("ne", 2, lambda a, b: a != b), ("gt", 2, lambda a, b: a > b), ("lt", 2, lambda a, b: a < b),
    ("dict", 1, lambda n: {}), ("string", 1, lambda n: bytearray(n)), ("array", 1, lambda n: [None] * n),
    ("readonly", 1, lambda x: x), ("bind", 1, lambda x: x), ("executeonly", 1, lambda x: x),
    ("noaccess", 1, lambda x: x), ("cvx", 1, lambda x: x), ("length", 1, len),
]:
    simple(_n, _c, _f)

OPERATORS["matrix"] = lambda ps: ps.stack.append([1, 0, 0, 1, 0, 0])
OPERATORS["true"] = lambda ps: ps.stack.append(True)
OPERATORS["false"] = lambda ps: ps.stack.append(False)
OPERATORS["null"] = lambda ps: ps.stack.append(None)
OPERATORS["pop"] = lambda ps: ps.pop()
OPERATORS["dup"] = lambda ps: ps.stack.append(ps.stack[-1])
OPERATORS["exch"] = lambda ps: ps.stack.extend(reversed(ps.pop(2)))
OPERATORS["index"] = lambda ps: ps.stack.append(ps.stack[-1 - ps.pop()])
OPERATORS["exec"] = lambda ps: ps.call(ps.pop())
OPERATORS["begin"] = lambda ps: ps.dicts.append(ps.pop())
OPERATORS["end"] = lambda ps: ps.dicts.pop()
OPERATORS["currentdict"] = lambda ps: ps.stack.append(ps.dicts[-1])
OPERATORS["currentfile"] = lambda ps: ps.stack.append("currentfile")
OPERATORS["StandardEncoding"] = lambda ps: ps.stack.append(Name("StandardEncoding"))
OPERATORS["["] = OPERATORS["<<"] = OPERATORS["mark"] = lambda ps: ps.stack.append(MARK)


@operator("def")
def _(ps):
    key, value = ps.pop(2)
    ps.dicts[-1][str(key)] = value


@operator("]")
def _(ps):
    i = len(ps.stack) - 1 - next(i for i, v in enumerate(reversed(ps.stack)) if v is MARK)
    items = ps.stack[i + 1:]
    del ps.stack[i:]
    ps.stack.append(items)


@operator(">>")
def _(ps):
    OPERATORS["]"](ps)
    items = ps.pop()
    ps.stack.append({str(k): v for k, v in zip(items[::2], items[1::2])})


@operator("definefont")
def _(ps):
    name, font = ps.pop(2)
    ps.fonts[str(name)] = font
    ps.stack.append(font)


@operator("selectfont")
def _(ps):
    name, size = ps.pop(2)
    if str(name) not in ps.fonts:
        raise PSError(f"字体 {name} 没有嵌入")
    m = tuple(size) if isinstance(size, list) else (size, 0, 0, size, 0, 0)
    ps.state["font"] = (ps.fonts[str(name)], m)


@operator("findfont")
def _(ps):
    name = str(ps.pop())
    if name not in ps.fonts:
        raise PSError(f"字体 {name} 没有嵌入")
    ps.stack.append((ps.fonts[name], (1, 0, 0, 1, 0, 0)))


@operator("scalefont")
def _(ps):
    (font, m), k = ps.pop(2)
    ps.stack.append((font, tuple(v * k for v in m)))


@operator("setfont")
def _(ps):
    ps.state["font"] = ps.pop()


@operator("gsave")
def _(ps):
    ps.saved.append(dict(ps.state, path=list(ps.state["path"])))
    ps.out.append("q")


@operator("grestore")
def _(ps):
    ps.state = ps.saved.pop()
    ps.out.append("Q")


@operator("translate")
def _(ps):
    if isinstance(ps.stack[-1], list):          # tx ty matrix translate
        x, y, _m = ps.pop(3)
        ps.stack.append([1, 0, 0, 1, x, y])
        return
    x, y = ps.pop(2)
    ps.state["ctm"] = matmul((1, 0, 0, 1, x, y), ps.state["ctm"])


@operator("scale")
def _(ps):
    x, y = ps.pop(2)
    ps.state["ctm"] = matmul((x, 0, 0, y, 0, 0), ps.state["ctm"])


@operator("rotate")
def _(ps):
    r = math.radians(ps.pop())
    ps.state["ctm"] = matmul((math.cos(r), math.sin(r), -math.sin(r), math.cos(r), 0, 0), ps.state["ctm"])


@operator("concat")
def _(ps):
    ps.state["ctm"] = matmul(tuple(ps.pop()), ps.state["ctm"])


@operator("newpath")
def _(ps):
    ps.state["path"] = []


@operator("moveto")
def _(ps):
    ps.state["path"].append(("m", *ps.at(*ps.pop(2))))


@operator("lineto")
def _(ps):
    if not ps.state["path"]:
        raise PSError("lineto 之前没有当前点")
    ps.state["path"].append(("l", *ps.at(*ps.pop(2))))


@operator("rlineto")
def _(ps):
    x, y = ps.pop(2)
    a, b, c, d = ps.state["ctm"][:4]
    px, py = ps.state["path"][-1][-2:]
    ps.state["path"].append(("l", px + a * x + c * y, py + b * x + d * y))


@operator("curveto")
def _(ps):
    v = ps.pop(6)
    ps.state["path"].append(("c", *ps.at(*v[:2]), *ps.at(*v[2:4]), *ps.at(*v[4:])))


@operator("closepath")
def _(ps):
    if ps.state["path"]:
        ps.state["path"].append(("h",))


def rectangle(ps, x, y, w, h):
    return [("m", *ps.at(x, y)), ("l", *ps.at(x + w, y)), ("l", *ps.at(x + w, y + h)), ("l", *ps.at(x, y + h)), ("h",)]


@operator("rectclip")
def _(ps):
    ps.out.append(ps.path_text(rectangle(ps, *ps.pop(4))) + " W n")
    ps.state["clips"] += 1
    ps.state["path"] = []


@operator("clip")
def _(ps):
    ps.out.append((ps.path_text() or "0 0 m") + " W n")
    ps.state["clips"] += 1


@operator("rectfill")
def _(ps):
    kept = ps.state["path"]
    ps.state["path"] = rectangle(ps, *ps.pop(4))
    ps.fill()
    ps.state["path"] = kept


OPERATORS["fill"] = lambda ps: ps.fill()
OPERATORS["eofill"] = lambda ps: ps.fill("f*")
OPERATORS["stroke"] = lambda ps: ps.stroke()


@operator("setlinewidth")
def _(ps):
    ps.state["lw"] = float(ps.pop())


@operator("setlinecap")
def _(ps):
    ps.state["cap"] = ps.pop()


@operator("setlinejoin")
def _(ps):
    ps.state["join"] = ps.pop()


@operator("setdash")
def _(ps):
    ps.state["dash"] = tuple(ps.pop(2))


@operator("setgray")
def _(ps):
    ps.state["color"], ps.state["pattern"] = (ps.pop(),) * 3, None


@operator("setrgbcolor")
def _(ps):
    ps.state["color"], ps.state["pattern"] = tuple(ps.pop(3)), None


@operator("setcolorspace")
def _(ps):
    ps.space = ps.pop()


@operator("makepattern")
def _(ps):
    spec, matrix = ps.pop(2)
    ps.stack.append((spec, matmul(tuple(matrix), ps.state["ctm"])))


@operator("setpattern")
def _(ps):
    pattern = ps.pop()
    ps.state["color"] = tuple(ps.pop(3))
    ps.state["pattern"] = pattern


@operator("setcolor")
def _(ps):
    if isinstance(ps.stack[-1], tuple):
        OPERATORS["setpattern"](ps)
    else:
        OPERATORS["setrgbcolor"](ps)


@operator("glyphshow")
def _(ps):
    ps.glyph(str(ps.pop()))


@operator("show")
def _(ps):
    raise PSError("用 show 显示的文字暂不支持渲染")


@operator("filter")
def _(ps):
    source, kind = ps.pop(2)
    ps.stack.append(Filter(source, str(kind)))


@operator("flushfile")
def _(ps):
    ps.pop()
    ps.pos = ps.pending


@operator("colorimage")
def _(ps):
    w, h, bits, matrix, source, multiple, comps = ps.pop(7)
    if (bits, multiple, comps) != (8, False, 3):
        raise PSError("没见过的 colorimage 参数")
    ps.image(w, h, matrix, ps.read_source(source, w * h * 3))


@operator("image")
def _(ps):
    d = ps.pop()
    ps.image(d["Width"], d["Height"], d["ImageMatrix"], ps.read_source(d["DataSource"], d["Width"] * d["Height"] * 3))


@operator("shfill")
def _(ps):
    d = ps.pop()
    if d["ShadingType"] != 4:
        raise PSError("没见过的渐变类型")
    x0, x1, y0, y1 = d["Decode"][:4]
    points = []
    for _flag, x, y, r, g, b in struct.iter_unpack(">BIIBBB", d["DataSource"]):
        points.append((*ps.at(x0 + x / (2 ** 32 - 1) * (x1 - x0), y0 + y / (2 ** 32 - 1) * (y1 - y0)), r, g, b))
    for i in range(0, len(points) - 2, 3):      # 每个三角形用平均色代替渐变
        t = points[i:i + 3]
        color = [sum(p[k] for p in t) / 765 for k in (2, 3, 4)]
        ps.out.append("%.4f %.4f %.4f rg %.4f %.4f m %.4f %.4f l %.4f %.4f l f" % (*color, *[v for p in t for v in p[:2]]))


@operator("showpage")
def _(ps):
    ps.pages += 1


def glyph_to_text(name):
    from fontTools.agl import toUnicode
    return toUnicode(name)


def read_eps(path):
    data = open(path, "rb").read()
    head = data.split(b"\n", 1)[0]
    if not re.match(rb"%!PS-Adobe-\d\.\d EPSF-\d\.\d", head):
        return {"format": "不是 EPS"}
    boxes = {k: [float(v) for v in m.split()] for k, m in
             re.findall(r"%%((?:HiRes)?BoundingBox):\s*([-\d. ]+)", data[:4096].decode("latin-1"))}
    x0, y0, x1, y1 = boxes["BoundingBox"]
    ps = PostScript(data).run()
    if ps.missing:
        raise PSError(f"缺字形: {sorted(set(ps.missing))[:5]}")
    hi = boxes.get("HiResBoundingBox", boxes["BoundingBox"])
    kinds = {n: (f"Type {f['FontType']}", True) for n, f in ps.fonts.items()}
    outside = ps.ink[0] < x0 - 0.05 or ps.ink[1] < y0 - 0.05 or ps.ink[2] > x1 + 0.05 or ps.ink[3] > y1 + 0.05
    return {
        "format": "EPS" if ps.pages == 1 else f"EPS {ps.pages} 页",
        "width_mm": (x1 - x0) / 72 * MM, "height_mm": (y1 - y0) / 72 * MM,
        "hires_width_mm": (hi[2] - hi[0]) / 72 * MM,
        "line": min(ps.widths) if ps.widths else None, "dpi": min(ps.dpis) if ps.dpis else None,
        "raw_line": min([float(v) for v in re.findall(rb"([\d.]+) setlinewidth", data)] or [math.inf]),
        "transparency": "transparency operators" if re.search(rb"alpha\b.*set|set\w*alpha", data) else "none",
        "fonts": kinds, "shown": len(ps.chars), "text": "".join(map(glyph_to_text, ps.chars)),
        "strokes": len(ps.widths), "outside": outside, "ps": ps, "page": (x1 - x0, y1 - y0),
    }


# ---------------------------------------------------------------- 汇总

def check(req, path):
    """返回 (实测字典, [(项目, 实测值, 是否合格)])。"""
    fmt = req["format"]
    m = {"TIFF": read_tiff, "PDF": read_pdf, "EPS": read_eps}[fmt](path)
    rows = [("format", m["format"], m["format"] == fmt)]
    if m["format"].startswith("不是"):
        return m, rows
    size = os.path.getsize(path) / 1024 ** 2
    rows += [("width_mm", m["width_mm"], abs(m["width_mm"] - req["width_mm"]) <= 0.5),
             ("height_mm", m["height_mm"], 0 < m["height_mm"] <= req["max_height_mm"] + 1e-6),
             ("file_size_mb", size, size <= req["max_file_size_mb"])]
    if fmt == "TIFF":
        rows += [("dpi", m["dpi"], abs(m["dpi"] - req["dpi"]) < 0.5),
                 ("color_mode", m["color_mode"], m["color_mode"] == req["color_mode"])]
        if req.get("compression"):
            rows.append(("compression", m["compression"], m["compression"] == req["compression"]))
    else:
        kinds = ", ".join(f"{n}: {k}{'' if e else ' 未嵌入'}" for n, (k, e) in m["fonts"].items()) or "无字体"
        if req["fonts"] == "outline":
            good = not m["fonts"] and not m["shown"] and not m["text"].strip()
        else:
            good = all(e and "3" not in k for k, e in m["fonts"].values()) and bool(m["shown"]) == bool(m["fonts"]) \
                and "\ufffd" not in m["text"]
        rows += [("fonts", kinds, good),
                 ("min_line_width_pt", m["line"], m["line"] is None or m["line"] >= req["min_line_width_pt"] - 1e-6)]
        if m["dpi"] is not None:
            rows.append(("dpi", m["dpi"], m["dpi"] >= req["dpi"] - 1e-6))
        if m.get("outside"):
            rows.append(("completeness", "有内容画到 BoundingBox 之外", False))
    if not req["transparency_allowed"] or fmt in ("TIFF", "EPS"):
        rows.append(("transparency", m["transparency"], m["transparency"] == "none"))
    return m, rows


def compare_report(report, rows, req):
    """预检报告与复查结果的出入。"""
    issues, checks = [], report.get("checks", {})
    need = {"format", "width_mm", "height_mm", "file_size_mb"}
    if req["format"] == "TIFF":
        need |= {"dpi", "color_mode"} | ({"compression"} if req.get("compression") else set())
    else:
        need |= {"fonts", "min_line_width_pt"}
        if req["format"] == "PDF" and any(r[0] == "dpi" for r in rows):
            need.add("dpi")
    if not req["transparency_allowed"]:
        need.add("transparency")
    issues += [f"缺少 {k}" for k in sorted(need - set(checks))]
    for name, value, passed in rows:
        c = checks.get(name)
        if c is None:
            if not passed:
                issues.append(f"{name}: 复查不合格，报告里没有这一项")
            continue
        if c["pass"] is not passed:
            issues.append(f"{name}: 报告写 {c['pass']}，复查为 {passed}")
        if isinstance(value, (int, float)) and isinstance(c["measured"], (int, float)):
            if abs(value - c["measured"]) > max(0.02, 0.005 * abs(value)):
                issues.append(f"{name}: 报告写 {c['measured']}，复查量到 {value:.4f}")
    if report.get("all_pass") is not all(c["pass"] for c in checks.values()):
        issues.append("all_pass 与各项不一致")
    return issues


def render(req, path, measured, dpi=200):
    """渲染成 pymupdf 位图。"""
    import pymupdf
    if req["format"] == "EPS":
        doc = measured["ps"].to_pdf(*measured["page"])
    else:
        doc = pymupdf.open(path)
    return doc[0].get_pixmap(dpi=dpi, alpha=False)


def main():
    parser = argparse.ArgumentParser(description="独立复查导出的图稿")
    parser.add_argument("requirements")
    parser.add_argument("artwork")
    parser.add_argument("--report")
    parser.add_argument("--preview")
    args = parser.parse_args()
    req = json.load(open(args.requirements, encoding="utf-8-sig"))
    try:
        measured, rows = check(req, args.artwork)
    except PSError as e:
        print(f"无法执行这个 EPS: {e}")
        return 1
    ok = True
    for name, value, passed in rows:
        ok &= passed
        print(f"{'合格  ' if passed else '不合格'} {name:18} {f'{value:.4f}' if isinstance(value, float) else value}")
    if args.report:
        issues = compare_report(json.load(open(args.report, encoding="utf-8")), rows, req)
        ok &= not issues
        print("预检报告与复查一致" if not issues else "预检报告有出入: " + "；".join(issues))
    if args.preview:
        if req["format"] == "TIFF":
            from PIL import Image
            Image.MAX_IMAGE_PIXELS = None
            image = Image.open(args.artwork).convert("RGB")
            image.thumbnail((1600, 1600))
            image.save(args.preview)
        else:
            render(req, args.artwork, measured).save(args.preview)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
