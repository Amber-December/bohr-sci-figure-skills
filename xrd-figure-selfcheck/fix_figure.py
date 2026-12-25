#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""XRD 双面板图稿自查与修复。

用法:  python fix_figure.py <图稿包目录> <输出目录>

输入  <图稿包目录>/figure.svg, figure.png, data.json
输出  <输出目录>/figure.svg   只改有问题的元素, 其余字节保持原样
      <输出目录>/figure.png   从输出的 figure.svg 重新导出 (381 dpi, 像素宽 / dpi 正好等于成图宽度)
      <输出目录>/issues.json  [{"element","problem","fix"}, ...]

只依赖 Python 标准库 + numpy + Pillow + pymupdf。不联网, 不调用模型。
设计原则: 每条修改都能追溯到 data.json 或任务书里的排版要求;
拿不准的不报、不改, 只写到标准输出的"未处理提示"里。
"""
import html
import json
import math
import os
import re
import sys
from collections import Counter

# ----------------------------------------------------------------------------
# 可调常量 (全部来自任务书或对公开示例的测量, 见 references/rules.md)
# ----------------------------------------------------------------------------
EXPORT_DPI = 381            # 381 dpi = 15000 px/m: 8.3 cm -> 1245 px, 17.1 cm -> 2565 px, 都是整数
MIN_DPI = 300.0
FONT_MIN, FONT_MAX = 6.0, 8.0
SUB_SCALE = 0.7             # matplotlib mathtext 的下标字号比例
SUB_DROP = 0.298688         # 下标基线下移量 / 字号
SUB_PRE = 0.017424          # 进入下标前的间距 / 字号
SUB_POST = 0.049781         # 离开下标后的间距 / 字号
BASE_OY = {6.0: 0.625, 7.0: 0.90625, 8.0: 0.171875}   # mathtext 盒底到基线的距离
PLABEL_GAP = 1.6            # 峰值标签基线在峰顶上方的距离 (pt)
NAME_GAP = 2.5              # 样品名基线在曲线右端上方的距离 (pt)
CARD_GAP = 2.0              # 卡片名基线在最高竖线上方的距离 (pt)
INSET_FRAC = 0.01           # 样品名/卡片名距坐标框左右边的距离 (占框宽比例)
XLABEL_DY = 19.9975         # 横轴标题基线到坐标框下沿
YLABEL_DX = 4.473281        # 纵轴标题基线到坐标框左沿
PANEL_DX, PANEL_DY = 14.0, 4.0
LEG_DX, LEG_DY = 5.6, 2.45  # 图例文字相对图例线段右端
POS_TOL = 0.3               # 位置判定容差 (pt)
OVERLAP_MARGIN = 0.3        # 判定重叠前文字框向内收缩 (pt)
XLABEL_TEXT = '2\u03b8 (\u00b0)'
YLABEL_TEXT = 'Intensity (a.u.)'
CHECK_PNG_CONTENT = False   # 是否核对输入 PNG 的画面与输入 SVG 一致 (任务书未列此类问题, 且结果依赖运行环境的渲染器版本, 默认关闭)
SPACE_GAP = 0.26            # 数学模式文字里, 相邻字形间多出这么多 (x 字号) 的空隙视为一个空格
PANEL_FONT_FIX = 'clamp'    # 分图编号字号超限时: clamp = 收到最近的合规边界

ELEMENTS = set('''H He Li Be B C N O F Ne Na Mg Al Si P S Cl Ar K Ca Sc Ti V Cr Mn Fe Co Ni Cu Zn Ga Ge As Se Br Kr
Rb Sr Y Zr Nb Mo Tc Ru Rh Pd Ag Cd In Sn Sb Te I Xe Cs Ba La Ce Pr Nd Pm Sm Eu Gd Tb Dy Ho Er Tm Yb Lu Hf Ta W Re
Os Ir Pt Au Hg Tl Pb Bi Po At Rn Fr Ra Ac Th Pa U Np Pu Am Cm'''.split())
UNI_SUB = {'\u2080': '0', '\u2081': '1', '\u2082': '2', '\u2083': '3', '\u2084': '4',
           '\u2085': '5', '\u2086': '6', '\u2087': '7', '\u2088': '8', '\u2089': '9'}

# Arial (与 Helvetica 度量兼容) 字形度量, 单位 1/1000 em: 字符 -> (步进, 最低, 最高)
METRICS = {
    ' ':(278,0,0),'!':(278,0,716),'"':(355,462,716),'#':(556,-12,728),'$':(556,-103,782),'%':(889,-26,728),
    '&':(667,-17,728),"'":(191,462,716),'(':(333,-210,728),')':(333,-210,728),'*':(389,423,728),
    '+':(584,116,589),',':(278,-142,100),'-':(333,215,303),'.':(278,0,100),'/':(278,-12,728),'0':(556,-12,719),
    '1':(556,0,719),'2':(556,0,719),'3':(556,-13,719),'4':(556,0,716),'5':(556,-12,706),'6':(556,-12,719),
    '7':(556,0,707),'8':(556,-12,719),'9':(556,-12,719),':':(278,0,519),';':(278,-142,519),'<':(584,110,595),
    '=':(584,204,503),'>':(584,110,595),'?':(556,0,728),'@':(1015,-210,729),'A':(667,0,716),'B':(667,0,716),
    'C':(722,-12,728),'D':(722,0,716),'E':(667,0,716),'F':(611,0,716),'G':(778,-12,728),'H':(722,0,716),
    'I':(278,0,716),'J':(500,-12,716),'K':(667,0,716),'L':(556,0,716),'M':(833,0,716),'N':(722,0,716),
    'O':(778,-12,729),'P':(667,0,716),'Q':(778,-56,729),'R':(722,0,716),'S':(667,-12,728),'T':(611,0,716),
    'U':(722,-12,716),'V':(667,0,716),'W':(944,0,716),'X':(667,0,716),'Y':(667,0,716),'Z':(611,0,716),
    '[':(278,-199,716),'\\':(278,-12,728),']':(278,-199,716),'^':(469,337,728),'_':(556,-199,-135),
    '`':(333,583,720),'a':(556,-12,530),'b':(556,-12,716),'c':(500,-12,530),'d':(556,-12,716),
    'e':(556,-12,530),'f':(278,0,728),'g':(556,-210,530),'h':(556,0,716),'i':(222,0,716),'j':(222,-210,716),
    'k':(500,0,716),'l':(222,0,716),'m':(833,0,530),'n':(556,0,530),'o':(556,-12,530),'p':(556,-199,530),
    'q':(556,-199,530),'r':(333,0,530),'s':(500,-12,530),'t':(278,-7,700),'u':(556,-12,519),'v':(500,0,519),
    'w':(722,0,519),'x':(500,0,519),'y':(500,-210,519),'z':(500,0,519),'{':(334,-210,728),'|':(260,-210,728),
    '}':(334,-210,728),'~':(584,272,432),'θ':(556,-12,728),'°':(400,457,728),'·':(333,311,411),
    '–':(556,224,294),'—':(1000,224,294),'×':(584,141,566),'α':(578,-12,530),'β':(575,-199,728),
    'γ':(500,-199,519),'δ':(557,-12,716),'λ':(500,0,716),'μ':(576,-199,519),'π':(690,0,519),'±':(549,0,600),
    '′':(188,462,716),'″':(354,462,716),'Å':(667,0,869),
}
DEFAULT_METRIC = (556, -210, 728)


class Abort(Exception):
    """输入不合法, 无法给出可信结果。"""


def log(msg):
    print(msg, flush=True)


def fnum(v):
    """与 matplotlib SVG 后端相同的数字写法: 最多 6 位小数, 去掉多余的 0。"""
    s = ('%.6f' % v).rstrip('0').rstrip('.')
    return '0' if s in ('-0', '') else s


def metric(ch):
    return METRICS.get(ch, DEFAULT_METRIC)


# ----------------------------------------------------------------------------
# 化学式识别: 哪些字符应当是下标
# ----------------------------------------------------------------------------
def _parse_formula(tok):
    """整段 tok 能解析为化学式时返回 (下标掩码, 元素个数, 是否含计量数), 否则 None。"""
    n = len(tok)
    mask = [False] * n
    best = [None]

    def number_at(i):
        m = re.match(r'\d+(?:\.\d+)?', tok[i:])
        return len(m.group(0)) if m else 0

    def walk(i, depth, n_el, has_num, marks):
        if best[0] is not None:
            return
        if i == n:
            if depth == 0 and n_el > 0:
                best[0] = (list(marks), n_el, has_num)
            return
        c = tok[i]
        if c in '([':
            walk(i + 1, depth + 1, n_el, has_num, marks)
            return
        if c in ')]':
            if depth == 0:
                return
            k = number_at(i + 1)
            if k:
                walk(i + 1 + k, depth - 1, n_el, True, marks + [(i + 1, i + 1 + k)])
            walk(i + 1, depth - 1, n_el, has_num, marks)
            return
        for ln in (2, 1):
            sym = tok[i:i + ln]
            if len(sym) == ln and sym in ELEMENTS:
                j = i + ln
                k = number_at(j)
                if k:
                    walk(j + k, depth, n_el + 1, True, marks + [(j, j + k)])
                walk(j, depth, n_el + 1, has_num, marks)

    walk(0, 0, 0, False, [])
    if best[0] is None:
        return None
    marks, n_el, has_num = best[0]
    for a, b in marks:
        for k in range(a, b):
            mask[k] = True
    return mask, n_el, has_num


def subscript_mask(text, with_unsure=False):
    """按化学式惯例给出 text 每个字符是否应为下标。卡片号 (PDF#...) 等非化学式片段一律不是下标。

    with_unsure=True 时另外返回"拿不准"的掩码: 单元素记号 (N2、S1) 和计量数大得不像化学式的
    记号 (NC800) 既可能是化学式也可能是样品代号, 由调用方结合图中其他元素的写法决定。
    """
    mask = [False] * len(text)
    unsure = [False] * len(text)
    for m in re.finditer(r'[^\s\-/@+,;:_|\u00b7\u2013\u2014\u2212]+', text):
        tok = m.group(0)
        if '#' in tok or not re.search(r'\d', tok) or not re.search(r'[A-Z]', tok):
            continue
        res = _parse_formula(tok)
        if res is None:
            continue
        tmask, n_el, has_num = res
        if not has_num:
            continue
        counts = re.findall(r'\d+(?:\.\d+)?', ''.join(c if v else ' ' for c, v in zip(tok, tmask)))
        doubtful = n_el < 2 or any(float(c) >= 25 for c in counts)
        target = unsure if doubtful else mask
        for k, v in enumerate(tmask):
            target[m.start() + k] = v
    if with_unsure:
        return mask, unsure
    return mask


# ----------------------------------------------------------------------------
# SVG 文字元素模型
# ----------------------------------------------------------------------------
ANCHOR_BY_KIND = {'name': 'end', 'card': 'start', 'legend': 'start', 'plabel': 'middle',
                  'xtick': 'middle', 'xlabel': 'middle', 'ylabel': 'middle', 'panel': 'start'}


def kind_of(eid):
    return eid.split('-')[0]


def _attrs(tag):
    return dict((k, html.unescape(v)) for k, v in re.findall(r'([\w:.-]+)="([^"]*)"', tag))


def _style(s):
    out = {}
    for part in (s or '').split(';'):
        if ':' in part:
            k, v = part.split(':', 1)
            out[k.strip()] = v.strip()
    return out


def _color(c):
    if c is None:
        return None
    c = c.strip().lower()
    if re.fullmatch(r'#[0-9a-f]{3}', c):
        c = '#' + ''.join(ch * 2 for ch in c[1:])
    return c


def layout_runs(chars, fs):
    """模拟 matplotlib mathtext 的排版。chars = [(字符, 是否下标)] -> ([(字符, 字号, x, dy)], 宽度)。"""
    out = []
    x = 0.0
    prev = False
    for ch, sub in chars:
        if sub and not prev:
            x += SUB_PRE * fs
        if prev and not sub:
            x += SUB_POST * fs
        size = fs * SUB_SCALE if sub else fs
        out.append((ch, size, x, SUB_DROP * fs if sub else 0.0))
        x += metric(ch)[0] * size / 1000.0
        prev = sub
    if prev:
        x += SUB_POST * fs
    return out, x


def base_oy(fs):
    key = round(fs, 3)
    if key in BASE_OY:
        return BASE_OY[key]
    d = SUB_DROP * fs
    return math.ceil(d) - d


class TextEl(object):
    """一个带 id 的文字元素。anchor 点 (x, y) 是对齐参考点和基线。"""

    def __init__(self, eid):
        self.id = eid
        self.kind = kind_of(eid)
        self.span = None        # 在 SVG 字符串中需要替换的区间
        self.inner_span = None  # <text>..</text> 或内层 <g>..</g> 的区间
        self.indent = ''
        self.form = 'A'         # A = 单个 <text>;  B = matplotlib mathtext 的 <g><text><tspan>...
        self.chars = []         # [(字符, 是否下标)]
        self.fs = 7.0
        self.fill = None
        self.anchor = 'start'
        self.x = 0.0
        self.y = 0.0
        self.rot = 0.0
        self.family = "'Arial'"
        self.raw = ''
        self.tx = self.ty = 0.0
        self.glyphs = None      # B 形式: 原始字形 [(字符, 字号, x, y)] (相对 translate)
        self.dirty = set()

    @property
    def text(self):
        return ''.join(c for c, _ in self.chars)

    @property
    def mask(self):
        return [s for _, s in self.chars]

    def clone(self):
        o = TextEl(self.id)
        o.__dict__.update(self.__dict__)
        o.chars = list(self.chars)
        o.dirty = set(self.dirty)
        return o

    def width(self):
        return layout_runs(self.chars, self.fs)[1]

    def box_width(self):
        # matplotlib 在 100 pt 下量盒宽并向上取整, 再按字号缩放
        return math.ceil(self.width() * 100.0 / self.fs - 1e-6) * self.fs / 100.0

    def bbox(self):
        """墨迹外框 (x0, y0, x1, y1), SVG 坐标 (y 向下)。"""
        if not self.chars:
            return (self.x, self.y, self.x, self.y)
        if self.form == 'B' and self.glyphs is not None and not self.dirty:
            pts = [(self.tx + gx, self.ty + gy, ch, size) for ch, size, gx, gy in self.glyphs]
        else:
            runs, w = layout_runs(self.chars, self.fs)
            if any(self.mask):
                bw = self.box_width()
                x0 = self.x - (bw if self.anchor == 'end' else bw / 2.0 if self.anchor == 'middle' else 0.0)
                yb = self.y - base_oy(self.fs)
            else:
                x0 = self.x - (w if self.anchor == 'end' else w / 2.0 if self.anchor == 'middle' else 0.0)
                yb = self.y
            pts = [(x0 + gx, yb + dy, ch, size) for ch, size, gx, dy in runs]
        xs0, xs1, ys0, ys1 = [], [], [], []
        for gx, gy, ch, size in pts:
            adv, lo, hi = metric(ch)
            if ch == ' ':
                continue
            xs0.append(gx)
            xs1.append(gx + adv * size / 1000.0)
            ys0.append(gy - hi * size / 1000.0)
            ys1.append(gy - lo * size / 1000.0)
        if not xs0:
            return (self.x, self.y, self.x, self.y)
        box = (min(xs0), min(ys0), max(xs1), max(ys1))
        if abs(self.rot) > 1e-6:
            ang = math.radians(self.rot)
            ca, sa = math.cos(ang), math.sin(ang)
            cx, cy = self.x, self.y
            corners = [(box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3])]
            rx = [cx + (px - cx) * ca - (py - cy) * sa for px, py in corners]
            ry = [cy + (px - cx) * sa + (py - cy) * ca for px, py in corners]
            box = (min(rx), min(ry), max(rx), max(ry))
        return box


TEXT_KINDS = ('name', 'card', 'legend', 'plabel', 'xtick', 'xlabel', 'ylabel', 'panel')


class Svg(object):
    def __init__(self, raw):
        self.raw = raw
        m = re.search(r'<svg\b[^>]*>', raw)
        if not m:
            raise Abort('figure.svg 里没有 <svg> 根元素')
        a = _attrs(m.group(0))
        vb = [float(v) for v in re.split(r'[\s,]+', a.get('viewBox', '').strip()) if v]
        if len(vb) == 4:
            self.W, self.H = vb[2], vb[3]
        else:
            self.W = float(re.sub(r'[a-z]+$', '', a.get('width', '0')))
            self.H = float(re.sub(r'[a-z]+$', '', a.get('height', '0')))
        self.width_attr = a.get('width', '')
        self.ids = {}
        for g in re.finditer(r'<g id="([^"]+)"[^>]*>', raw):
            self.ids.setdefault(g.group(1), (g.start(), g.end()))
        self.clips = {}
        for c in re.finditer(r'<clipPath id="([^"]+)">\s*<rect([^>]*)/>', raw):
            a = _attrs(c.group(2))
            try:
                self.clips[c.group(1)] = (float(a['x']), float(a['y']), float(a['width']), float(a['height']))
            except (KeyError, ValueError):
                pass
        self.texts = {}
        self.edits = []     # (start, end, replacement)

    # ---- 元素块定位 -------------------------------------------------------
    def block(self, eid):
        """返回 <g id=eid> ... </g> 的 (开标签结束位置, 闭标签开始位置)。"""
        if eid not in self.ids:
            return None
        start, body = self.ids[eid]
        depth = 1
        for m in re.compile(r'<g\b[^>]*?(/?)>|</g>').finditer(self.raw, body):
            if m.group(0) == '</g>':
                depth -= 1
                if depth == 0:
                    return body, m.start()
            elif m.group(1) != '/':
                depth += 1
        return None

    def parse_text(self, eid):
        blk = self.block(eid)
        if blk is None:
            return None
        b0, b1 = blk
        body = self.raw[b0:b1]
        el = TextEl(eid)
        mB = re.match(r'(\s*)((?:<!--.*?-->\s*)?)(<g\b([^>]*)>\s*<text\b[^>]*>(.*?)</text>\s*</g>)', body, re.S)
        mA = re.match(r'(\s*)((?:<!--.*?-->\s*)?)(<text\b([^>]*)>(.*?)</text>)', body, re.S)
        if mA and '<tspan' not in mA.group(5):
            el.form = 'A'
            el.indent = mA.group(1)
            el.span = (b0 + mA.start(2), b0 + mA.end(3))
            el.raw = mA.group(3)
            a = _attrs('<text ' + mA.group(4) + '>')
            st = _style(a.get('style'))
            content = html.unescape(re.sub(r'<[^>]+>', '', mA.group(5))).replace('\u00a0', ' ')
            el.chars = [(UNI_SUB.get(c, c), c in UNI_SUB) for c in content]
            el.fs = float(re.sub(r'[a-z%]+$', '', st.get('font-size', a.get('font-size', '7'))))
            el.fill = _color(st.get('fill', a.get('fill')))
            el.anchor = st.get('text-anchor', a.get('text-anchor', 'start'))
            el.family = st.get('font-family', "'Arial'")
            el.x = float(a.get('x', '0'))
            el.y = float(a.get('y', '0'))
            mr = re.search(r'rotate\(\s*(-?[\d.]+)', a.get('transform', ''))
            el.rot = float(mr.group(1)) if mr else 0.0
            if abs(el.rot) < 1e-9:
                el.rot = 0.0
            return el
        if mB or mA:
            m = mB or mA
            el.form = 'B'
            el.indent = m.group(1)
            el.span = (b0 + m.start(2), b0 + m.end(3))
            el.raw = m.group(3)
            el.comment = m.group(2)
            ga = _attrs('<g ' + m.group(4) + '>') if mB else _attrs('<text ' + m.group(4) + '>')
            gst = _style(ga.get('style'))
            tr = ga.get('transform', '')
            mt = re.search(r'translate\(\s*(-?[\d.eE+-]+)[\s,]+(-?[\d.eE+-]+)\s*\)', tr)
            el.tx, el.ty = (float(mt.group(1)), float(mt.group(2))) if mt else (0.0, 0.0)
            mr = re.search(r'rotate\(\s*(-?[\d.]+)', tr)
            el.rot = float(mr.group(1)) if mr else 0.0
            glyphs = []
            fill = _color(gst.get('fill'))
            fam = None
            for t in re.finditer(r'<tspan\b([^>]*)>(.*?)</tspan>', m.group(5), re.S):
                ta = _attrs('<tspan ' + t.group(1) + '>')
                ts = _style(ta.get('style'))
                size = float(re.sub(r'[a-z%]+$', '', ts.get('font-size', '7')))
                gx = float(ta.get('x', '0').split()[0])
                gy = float(ta.get('y', '0').split()[0])
                fill = _color(ts.get('fill')) or fill
                fam = fam or ts.get('font-family')
                txt = html.unescape(t.group(2)).replace('\u00a0', ' ')
                for k, ch in enumerate(txt):
                    glyphs.append((ch, size, gx + k * 0.001, gy))
            if not glyphs:
                return None
            glyphs.sort(key=lambda g: g[2])
            el.fs = max(g[1] for g in glyphs)
            # matplotlib 的数学模式会把连字符写成数学减号 U+2212, 把 "\\ " 写成一段空隙而不产生字符;
            # 这里还原成 data.json 里的写法 (连字符、空格), 字形原样保留在 el.glyphs 里供定位用
            chars = []
            prev = None
            for g in glyphs:
                sub = (g[1] < el.fs * 0.85) or g[0] in UNI_SUB
                if prev is not None:
                    end = prev[2] + metric(prev[0])[0] * prev[1] / 1000.0
                    if prev[4] and not sub:
                        end += SUB_POST * el.fs
                    if g[2] - end > SPACE_GAP * el.fs and ' ' not in (g[0], prev[0]) \
                            and '\u2212' not in (g[0], prev[0]) and not sub:
                        chars.append((' ', False))
                ch = '-' if g[0] == '\u2212' else UNI_SUB.get(g[0], g[0])
                chars.append((ch, sub))
                prev = (g[0], g[1], g[2], g[3], sub)
            el.chars = chars
            el.glyphs = glyphs
            last = glyphs[-1]
            real_w = last[2] + metric(last[0])[0] * last[1] / 1000.0 + (SUB_POST * el.fs if prev[4] else 0.0)
            el.real_bw = math.ceil(real_w * 100.0 / el.fs - 1e-6) * el.fs / 100.0
            el.fill = fill
            el.family = fam or "'Arial'"
            el.anchor = ANCHOR_BY_KIND.get(el.kind, 'start')
            bw = el.real_bw
            el.x = el.tx + (bw if el.anchor == 'end' else bw / 2.0 if el.anchor == 'middle' else 0.0)
            el.y = el.ty
            return el
        return None

    # ---- 输出 -------------------------------------------------------------
    def render(self, el, orig):
        """把修正后的文字元素写回 SVG 片段。"""
        has_sub = any(el.mask)
        if not has_sub and orig.form == 'A':
            s = orig.raw
            if 'text' in el.dirty:
                s = re.sub(r'>(.*?)</text>', lambda m: '>' + html.escape(el.text, quote=False) + '</text>', s, 1, re.S)
            if 'size' in el.dirty:
                s = re.sub(r'font-size:\s*[\d.]+(px|pt)?', 'font-size: %spx' % fnum(el.fs), s, 1)
            if 'anchor' in el.dirty:
                if 'text-anchor' in s:
                    s = re.sub(r'text-anchor:\s*[a-z]+', 'text-anchor: ' + el.anchor, s, 1)
                else:
                    s = re.sub(r'style="([^"]*)"', lambda m: 'style="%s; text-anchor: %s"' % (m.group(1), el.anchor), s, 1)
            if 'fill' in el.dirty and el.fill:
                if re.search(r'fill:\s*[^;"]+', s):
                    s = re.sub(r'fill:\s*[^;"]+', 'fill: ' + el.fill, s, 1)
                else:
                    s = re.sub(r'style="([^"]*)"', lambda m: 'style="%s; fill: %s"' % (m.group(1), el.fill), s, 1)
            if 'pos' in el.dirty:
                s = re.sub(r'\bx="[^"]*"', 'x="%s"' % fnum(el.x), s, 1)
                s = re.sub(r'\by="[^"]*"', 'y="%s"' % fnum(el.y), s, 1)
                s = re.sub(r'rotate\(\s*(-?[\d.]+)[^)]*\)',
                           lambda m: 'rotate(%s %s %s)' % (m.group(1), fnum(el.x), fnum(el.y)), s, 1)
            return s
        if orig.form == 'B' and el.dirty <= {'fill', 'pos', 'anchor'}:
            # 只改颜色或位置: 保留 matplotlib 原来的逐字排版, 只动 fill 和 translate
            s = getattr(orig, 'comment', '') + orig.raw
            if 'fill' in el.dirty and el.fill:
                if re.search(r'fill:\s*#[0-9a-fA-F]{3,8}', s):
                    s = re.sub(r'fill:\s*#[0-9a-fA-F]{3,8}', 'fill: ' + el.fill, s)
                else:
                    s = re.sub(r'<g\b', '<g style="fill: %s"' % el.fill, s, 1)
                    s = re.sub(r'(<tspan\b[^>]*style="[^"]*)"', lambda m: m.group(1) + '; fill: %s"' % el.fill, s)
            if 'pos' in el.dirty:
                nx, ny = orig.tx + (el.x - orig.x), orig.ty + (el.y - orig.y)
                s = re.sub(r'translate\([^)]*\)', 'translate(%s %s)' % (fnum(nx), fnum(ny)), s, 1)
            return s
        ind = el.indent.replace('\r', '').split('\n')[-1]
        if not has_sub:
            style = "font-size: %spx; font-family: %s; text-anchor: %s" % (fnum(el.fs), el.family, el.anchor)
            if el.fill:
                style += '; fill: ' + el.fill
            rot = '-90' if abs(el.rot + 90) < 1e-6 else '-0'
            return '<text style="%s" x="%s" y="%s" transform="rotate(%s %s %s)">%s</text>' % (
                style, fnum(el.x), fnum(el.y), rot, fnum(el.x), fnum(el.y), html.escape(el.text, quote=False))
        runs, _ = layout_runs(el.chars, el.fs)
        bw = el.box_width()
        tx = el.x - (bw if el.anchor == 'end' else bw / 2.0 if el.anchor == 'middle' else 0.0)
        oy = base_oy(el.fs)
        fill = ('; fill: ' + el.fill) if el.fill else ''
        tr = 'translate(%s %s)' % (fnum(tx), fnum(el.y))
        if abs(el.rot) > 1e-6:
            tr += ' rotate(%s)' % fnum(el.rot)
        lines = ['<g %stransform="%s">' % (('style="fill: %s" ' % el.fill) if el.fill else '', tr),
                 ind + ' <text>']
        for ch, size, gx, dy in runs:
            lines.append('%s  <tspan x="%s" y="%s" style="font-size: %spx; font-family: %s%s">%s</tspan>' % (
                ind, fnum(gx), fnum(dy - oy), fnum(size), el.family, fill,
                '&#160;' if ch == ' ' else html.escape(ch, quote=False)))
        lines.append(ind + ' </text>')
        lines.append(ind + '</g>')
        return '\n'.join(lines)

    def apply(self):
        out = self.raw
        for start, end, rep in sorted(self.edits, key=lambda e: -e[0]):
            out = out[:start] + rep + out[end:]
        return out


def path_points(d):
    import numpy as np
    nums = re.findall(r'[ML]\s*(-?[\d.eE+-]+)[\s,]+(-?[\d.eE+-]+)', d)
    return np.array([(float(a), float(b)) for a, b in nums], dtype=float).reshape(-1, 2)


def seg_hits_box(p, q, box):
    """线段 p->q (N x 2 数组成对) 是否穿过矩形 box; 返回布尔数组。Liang-Barsky。"""
    import numpy as np
    x0, y0, x1, y1 = box
    dx = q[:, 0] - p[:, 0]
    dy = q[:, 1] - p[:, 1]
    t0 = np.zeros(len(p))
    t1 = np.ones(len(p))
    ok = np.ones(len(p), dtype=bool)
    for pp, qq in ((-dx, p[:, 0] - x0), (dx, x1 - p[:, 0]), (-dy, p[:, 1] - y0), (dy, y1 - p[:, 1])):
        par = np.abs(pp) < 1e-12
        ok &= ~(par & (qq < 0))
        with np.errstate(divide='ignore', invalid='ignore'):
            r = np.where(par, 0.0, qq / np.where(par, 1.0, pp))
        t0 = np.where((~par) & (pp < 0), np.maximum(t0, r), t0)
        t1 = np.where((~par) & (pp > 0), np.minimum(t1, r), t1)
    return ok & (t0 <= t1)


def shrink(box, m):
    x0, y0, x1, y1 = box
    mx = min(m, max(0.0, (x1 - x0) / 2.0 - 1e-6))
    my = min(m, max(0.0, (y1 - y0) / 2.0 - 1e-6))
    return (x0 + mx, y0 + my, x1 - mx, y1 - my)


def boxes_overlap(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


# ----------------------------------------------------------------------------
# 自查与修复
# ----------------------------------------------------------------------------
class Fixer(object):
    def __init__(self, pkg):
        import numpy as np
        self.np = np
        self.pkg = pkg
        svg_path = os.path.join(pkg, 'figure.svg')
        data_path = os.path.join(pkg, 'data.json')
        for p in (svg_path, data_path):
            if not os.path.isfile(p):
                raise Abort('缺少输入文件: ' + p)
        try:
            with open(data_path, encoding='utf-8-sig') as f:
                self.data = json.load(f)
        except ValueError as e:
            raise Abort('data.json 不是合法 JSON: %s' % e)
        with open(svg_path, encoding='utf-8', newline='') as f:
            raw = f.read()
        self.svg = Svg(raw)
        if not isinstance(self.data, dict):
            raise Abort('data.json 顶层不是对象')
        self.samples = self.data.get('samples')
        if not isinstance(self.samples, list) or not self.samples or \
                not all(isinstance(s, dict) for s in self.samples):
            raise Abort('data.json 缺少 samples, 或 samples 里有不是对象的条目')
        self.curves, self.axes, self.sticks, self.handles, self.xmap = {}, {}, {}, {}, {}
        self.issues = []
        self.notes = []
        self.orig = {}
        self.cur = {}
        self.path_edits = {}

    # ---- 工具 -------------------------------------------------------------
    def note(self, msg):
        self.notes.append(msg)

    def add(self, element, problem, fix):
        self.issues.append({'element': element, 'problem': problem, 'fix': fix})

    def load_texts(self):
        want = []
        for i, s in enumerate(self.samples, 1):
            want += ['name-%d' % i, 'legend-%d' % i]
            if isinstance(s.get('card'), dict):
                want.append('card-%d' % i)
            want += ['plabel-%d-%d' % (i, j) for j in range(1, len(s.get('peaks') or []) + 1)]
        want += ['xlabel-a', 'xlabel-b', 'ylabel-a', 'ylabel-b', 'panel-a', 'panel-b']
        want += sorted((k for k in self.svg.ids if re.fullmatch(r'xtick-[ab]\d+', k)),
                       key=lambda k: (k[6], int(k[7:])))
        for eid in want:
            el = None
            try:
                el = self.svg.parse_text(eid)
            except Exception as e:      # 单个元素解析失败不影响其余检查
                self.note('元素 %s 解析失败 (%s), 未检查' % (eid, e))
            if el is None:
                if eid in self.svg.ids:
                    self.note('元素 %s 里没有可识别的文字, 未检查' % eid)
                else:
                    self.note('图中找不到元素 %s (按任务书不增删文字, 未处理)' % eid)
                continue
            self.orig[eid] = el
            self.cur[eid] = el.clone()
        for eid in self.svg.ids:
            if kind_of(eid) in TEXT_KINDS and re.search(r'-', eid) and eid not in self.orig and eid not in want:
                self.note('图中的元素 %s 在 data.json 里没有对应数据, 未处理' % eid)

    def load_geometry(self):
        np = self.np
        self.curves = {}
        self.axes = {}
        self.sticks = {}
        self.handles = {}
        for eid in self.svg.ids:
            m = re.fullmatch(r'curve-([ab])(\d+)', eid)
            if m:
                b0, b1 = self.svg.block(eid)
                body = self.svg.raw[b0:b1]
                md = re.search(r'\bd="([^"]*)"', body)
                if md:
                    self.curves[eid] = path_points(md.group(1))
                mc = re.search(r'clip-path="url\(#([^)]+)\)"', body)
                if mc and mc.group(1) in self.svg.clips and m.group(1) not in self.axes:
                    x, y, w, h = self.svg.clips[mc.group(1)]
                    self.axes[m.group(1)] = (x, y, x + w, y + h)
            m = re.fullmatch(r'sticks-(\d+)', eid)
            if m:
                b0, b1 = self.svg.block(eid)
                segs = [path_points(d) for d in re.findall(r'\bd="([^"]*)"', self.svg.raw[b0:b1])]
                self.sticks[eid] = [s for s in segs if len(s) >= 2]
            m = re.fullmatch(r'leghandle-(\d+)', eid)
            if m:
                b0, b1 = self.svg.block(eid)
                md = re.search(r'\bd="([^"]*)"', self.svg.raw[b0:b1])
                if md:
                    self.handles[eid] = path_points(md.group(1))
        # 横坐标映射: 优先用曲线的实际位置拟合, 退而用 x_range + 坐标框
        self.xmap = {}
        panels = self.data.get('panels') or {}
        for p in 'ab':
            fit = None
            for i, s in enumerate(self.samples, 1):
                pts = self.curves.get('curve-%s%d' % (p, i))
                tt = np.asarray(s.get('two_theta') or [], dtype=float)
                if pts is None or len(tt) < 2:
                    continue
                rng = (panels.get(p) or {}).get('x_range')
                if len(pts) != len(tt) and rng:
                    tt = tt[(tt >= rng[0] - 1e-9) & (tt <= rng[1] + 1e-9)]
                if len(pts) == len(tt) and len(tt) >= 2 and tt[-1] > tt[0]:
                    k = (pts[-1, 0] - pts[0, 0]) / (tt[-1] - tt[0])
                    c = pts[0, 0] - k * tt[0]
                    if k > 0 and np.max(np.abs(k * tt + c - pts[:, 0])) < 0.05:
                        fit = (k, c)
                        break
            rng = (panels.get(p) or {}).get('x_range')
            box = self.axes.get(p)
            nominal = None
            if rng and box and rng[1] > rng[0]:
                k = (box[2] - box[0]) / float(rng[1] - rng[0])
                nominal = (k, box[0] - k * rng[0])
            if fit and nominal and (abs(fit[0] - nominal[0]) * abs(rng[1] - rng[0]) > 0.2 or abs(
                    fit[0] * rng[0] + fit[1] - box[0]) > 0.2):
                self.note('分图 (%s) 曲线的实际横向位置与 data.json 的 x_range 不一致; 曲线坐标不允许改动, 未处理' % p)
            self.xmap[p] = fit or nominal

    def tt_of_curve(self, i):
        """返回样品 i 在分图 (a) 中的 (2θ 数组, y 数组)。"""
        np = self.np
        pts = self.curves.get('curve-a%d' % i)
        if pts is None or len(pts) == 0:
            return None, None
        tt = np.asarray(self.samples[i - 1].get('two_theta') or [], dtype=float)
        if len(tt) != len(pts):
            if not self.xmap.get('a'):
                return None, None
            k, c = self.xmap['a']
            tt = (pts[:, 0] - c) / k
        return tt, pts[:, 1]

    # ---- 1. 文字内容 ------------------------------------------------------
    def check_content(self):
        for i, s in enumerate(self.samples, 1):
            name = str(s.get('name', ''))
            for eid, what in (('name-%d' % i, '样品名'), ('legend-%d' % i, '图例文字')):
                self._expect_text(eid, name, what, 'data.json 中样品 %d 的名称' % i)
            card = s.get('card')
            if isinstance(card, dict) and card.get('name') is not None:
                self._expect_text('card-%d' % i, str(card['name']), '卡片名', 'data.json 中样品 %d 的卡片名' % i)
            for j, pk in enumerate(s.get('peaks') or [], 1):
                eid = 'plabel-%d-%d' % (i, j)
                el = self.cur.get(eid)
                if el is None:
                    continue
                try:
                    pk = float(pk)
                except (TypeError, ValueError):
                    continue
                exp = '%.1f' % pk
                ok = {exp, '%.1f' % (math.floor(pk * 10 + 0.5 + 1e-9) / 10.0)}
                if el.text.strip() not in ok or any(el.mask):
                    self.add(eid, '峰值标签写成了 %s, data.json 中该峰为 %s, 保留一位小数应为 %s' % (el.text, repr(pk), exp),
                             '改为 %s' % exp)
                    el.chars = [(c, False) for c in exp]
                    el.dirty.add('text')
        for p, exp in (('a', '(a)'), ('b', '(b)')):
            self._expect_text('panel-%s' % p, exp, '分图编号', '分图编号须按 (a)、(b) 顺序')
        for kind, exp in (('xlabel', XLABEL_TEXT), ('ylabel', YLABEL_TEXT)):
            a, b = self.cur.get(kind + '-a'), self.cur.get(kind + '-b')
            if a is None or b is None or a.text == b.text:
                if a is not None and b is not None and a.text != exp:
                    self.note('两个分图的%s都是 "%s", 与模板常见写法 "%s" 不同; data.json 没有给出轴标题, 未改动' % (
                        '横轴标题' if kind == 'xlabel' else '纵轴标题', a.text, exp))
                continue
            for el, other in ((a, b), (b, a)):
                if el.text != exp and other.text == exp:
                    self.add(el.id, '轴标题写成了 "%s", 与另一分图和模板的 "%s" 不一致' % (el.text, exp), '改为 "%s"' % exp)
                    el.chars = [(c, False) for c in exp]
                    el.dirty.add('text')
        self.check_ticks()

    def _expect_text(self, eid, exp, what, source):
        el = self.cur.get(eid)
        if el is None:
            return
        if el.text == exp:
            return
        if el.form == 'B' and el.text.replace(' ', '') == exp.replace(' ', ''):
            # 只差空格 (数学模式不产生空格字符): 内容一致, 按 data.json 的写法对齐字符, 不算问题
            marks = [s for c, s in el.chars if c != ' ']
            it = iter(marks)
            aligned = [(c, False if c == ' ' else next(it)) for c in exp]
            el.chars = list(aligned)
            self.orig[eid].chars = list(aligned)
            return
        self.add(eid, '%s写成了 "%s", 与%s "%s" 不一致' % (what, el.text, source, exp), '改为 "%s"' % exp)
        el.chars = [(c, False) for c in exp]
        el.dirty.add('text')
        el.retexted = True

    def tick_x(self, eid):
        """刻度数字对应的刻度线横坐标。"""
        start = self.svg.ids[eid][0]
        prev = self.svg.raw.rfind('<g id="xtick_', 0, start)
        if prev < 0:
            return None
        m = None
        for m in re.finditer(r'<use\b[^>]*\bx="(-?[\d.eE+-]+)"', self.svg.raw[prev:start]):
            pass
        return float(m.group(1)) if m else None

    def check_ticks(self):
        self.tick_marks = {}
        for p in 'ab':
            ids = sorted((k for k in self.cur if re.fullmatch(r'xtick-%s\d+' % p, k)), key=lambda k: int(k[7:]))
            mp = self.xmap.get(p)
            if not ids or not mp:
                continue
            k, c = mp
            vals = {}
            for eid in ids:
                tx = self.tick_x(eid)
                if tx is None:
                    tx = self.orig[eid].x
                self.tick_marks[eid] = tx
                vals[eid] = (tx - c) / k
            dec = None
            for d in range(0, 4):
                if all(abs(v * 10 ** d - round(v * 10 ** d)) < 2e-3 * 10 ** d for v in vals.values()):
                    dec = d
                    break
            if dec is None:
                self.note('分图 (%s) 的刻度线不在整齐的数值上, 无法判断刻度数字, 未处理' % p)
                continue
            good_dec = []
            bad = []
            for eid in ids:
                txt = self.cur[eid].text.strip().replace('\u2212', '-')
                try:
                    num = float(txt)
                except ValueError:
                    num = None
                if num is not None and abs(num - vals[eid]) < 10 ** -(dec + 1) * 0.5 + 2e-3:
                    good_dec.append(len(txt.split('.')[1]) if '.' in txt else 0)
                else:
                    bad.append(eid)
            use_dec = Counter(good_dec).most_common(1)[0][0] if good_dec else dec
            use_dec = max(use_dec, dec)
            for eid in bad:
                el = self.cur[eid]
                v = round(vals[eid], use_dec)
                exp = ('%.' + str(use_dec) + 'f') % (v + 0.0)
                if exp.startswith('-'):
                    exp = '\u2212' + exp[1:]
                self.add(eid, '刻度数字写成了 %s, 但该刻度线按曲线的实际位置对应 2\u03b8 = %s' % (el.text, exp), '改为 %s' % exp)
                el.chars = [(ch, False) for ch in exp]
                el.dirty.add('text')

    # ---- 2. 化学式下标 ----------------------------------------------------
    def check_subscripts(self):
        for i, s in enumerate(self.samples, 1):
            name = str(s.get('name', ''))
            sure, unsure = subscript_mask(name, True)
            pair = [self.orig.get('name-%d' % i), self.orig.get('legend-%d' % i)]
            same = [e for e in pair if e is not None and e.text == name]
            if not any(sure) and not any(unsure) and len(same) == 2 and any(same[0].mask) \
                    and same[0].mask == same[1].mask:
                self.note('样品 %d 的名称 "%s" 未被识别为化学式, 但样品名和图例的下标写法一致, 保持原样' % (i, name))
                continue
            # 拿不准的记号 (N2、S1): 图里有一处排了下标就按化学式处理, 都没排就按样品代号处理
            as_formula = any(e.mask[k] for e in same for k, u in enumerate(unsure) if u)
            if any(unsure):
                self.note('样品 %d 的名称 "%s" 含拿不准的记号, 依据图中现有写法按%s处理' % (
                    i, name, '化学式' if as_formula else '样品代号 (不排下标)'))
            for eid in ('name-%d' % i, 'legend-%d' % i):
                self._fix_sub(eid, as_formula)
            if isinstance(s.get('card'), dict):
                self._fix_sub('card-%d' % i, None)

    def _fix_sub(self, eid, as_formula):
        """as_formula: True/False = 拿不准的记号是否按化学式处理; None = 保持图中现状。"""
        el, orig = self.cur.get(eid), self.orig.get(eid)
        if el is None:
            return

        def resolve(text, shown):
            sure, unsure = subscript_mask(text, True)
            out = list(sure)
            for k, u in enumerate(unsure):
                if u:
                    out[k] = (shown[k] if shown is not None and k < len(shown) else False) \
                        if as_formula is None else as_formula
            return out

        shown_want = resolve(orig.text, orig.mask)
        want = shown_want if el.text == orig.text else resolve(el.text, None)
        missing = [k for k, w in enumerate(shown_want) if w and not orig.mask[k]]
        extra = [k for k, w in enumerate(shown_want) if not w and orig.mask[k]]
        if missing:
            self.add(eid, '"%s" 中化学式的计量数 %s 没有排成下标' % (orig.text, self._pick(orig.text, missing)),
                     '把化学式计量数改为下标 (卡片号等其余字符保持正常字号)')
        if extra:
            self.add(eid, '"%s" 中的 %s 不是化学式计量数, 却被排成了下标' % (orig.text, self._pick(orig.text, extra)),
                     '恢复为正常字号, 只保留化学式计量数为下标')
        if el.mask != want:
            el.chars = [(c, w) for (c, _), w in zip(el.chars, want)]
            el.dirty.add('text')

    @staticmethod
    def _pick(text, idx):
        out, cur, last = [], '', None
        for k in idx:
            if last is not None and k != last + 1:
                out.append(cur)
                cur = ''
            cur += text[k]
            last = k
        if cur:
            out.append(cur)
        return '、'.join(out)

    # ---- 3. 字号 ----------------------------------------------------------
    def check_fonts(self):
        ok = lambda v: FONT_MIN - 1e-6 <= v <= FONT_MAX + 1e-6
        sizes = [el.fs for el in self.orig.values() if ok(el.fs)]
        mode = Counter(round(v, 3) for v in sizes).most_common(1)[0][0] if sizes else 7.0
        for eid, el in self.cur.items():
            if ok(el.fs):
                continue
            peers = [o.fs for k, o in self.orig.items() if o.kind == el.kind and ok(o.fs)]
            if peers:
                new = Counter(round(v, 3) for v in peers).most_common(1)[0][0]
            elif el.kind == 'panel' and PANEL_FONT_FIX == 'clamp':
                new = FONT_MAX if el.fs > FONT_MAX else FONT_MIN
            else:
                new = mode
            self.add(eid, '字号为 %s pt, 超出期刊要求的 %g\u2013%g pt' % (fnum(el.fs), FONT_MIN, FONT_MAX),
                     '字号改为 %s pt' % fnum(new))
            el.fs = float(new)
            el.dirty.add('size')

    # ---- 4. 颜色 ----------------------------------------------------------
    def _strokes(self, eid):
        blk = self.svg.block(eid)
        if blk is None:
            return None
        body = self.path_edits.get(eid, self.svg.raw[blk[0]:blk[1]])
        return [_color(c) for c in re.findall(r'stroke:\s*(#[0-9a-fA-F]{3,8}|[a-zA-Z]+)', body)]

    def check_colors(self):
        for i, s in enumerate(self.samples, 1):
            members = []
            for eid in ('curve-a%d' % i, 'curve-b%d' % i, 'leghandle-%d' % i, 'sticks-%d' % i):
                st = self._strokes(eid)
                if st:
                    members.append((eid, Counter(st).most_common(1)[0][0], st))
            for eid in ('name-%d' % i, 'card-%d' % i):
                el = self.cur.get(eid)
                if el is not None:
                    members.append((eid, el.fill or '#000000', None))
            if len(members) < 2:
                continue
            cnt = Counter(c for _, c, _ in members)
            top = cnt.most_common()
            truth = top[0][0]
            if len(top) > 1 and top[0][1] == top[1][1]:
                first = dict((e, c) for e, c, _ in members).get('curve-a%d' % i)
                tied = [c for c, n in top if n == top[0][1]]
                if first in tied:
                    truth = first
                else:
                    self.note('样品 %d 各元素颜色不一致且无法判断哪个正确, 未处理' % i)
                    continue
            label = {'curve': '曲线', 'leghandle': '图例线段', 'sticks': '卡片竖线', 'name': '样品名', 'card': '卡片名'}
            for eid, c, strokes in members:
                bad = (c != truth) if strokes is None else any(x != truth for x in strokes)
                if not bad:
                    continue
                self.add(eid, '%s颜色为 %s, 与样品 %d 其余元素的颜色 %s 不一致' % (label[kind_of(eid)], c, i, truth),
                         '颜色改为 %s' % truth)
                if strokes is None:
                    self.cur[eid].fill = truth
                    self.cur[eid].dirty.add('fill')
                else:
                    blk = self.svg.block(eid)
                    body = self.path_edits.get(eid, self.svg.raw[blk[0]:blk[1]])
                    self.path_edits[eid] = re.sub(r'(stroke:\s*)(#[0-9a-fA-F]{3,8}|[a-zA-Z]+)',
                                                  lambda m: m.group(1) + truth, body)

    # ---- 5. 位置 ----------------------------------------------------------
    def expected_pos(self, eid):
        """按模板规则给出 (x, [可接受的 y], 推荐 y, 对齐方式); 没有把握时返回 None。"""
        np = self.np
        el = self.cur[eid]
        kind = el.kind
        anchor = ANCHOR_BY_KIND[kind]
        m = re.fullmatch(r'plabel-(\d+)-(\d+)', eid)
        if m:
            i, j = int(m.group(1)), int(m.group(2))
            mp = self.xmap.get('a')
            tt, ys = self.tt_of_curve(i)
            try:
                pk = float(self.samples[i - 1]['peaks'][j - 1])
            except (IndexError, KeyError, TypeError, ValueError):
                return None
            if not mp or tt is None:
                return None
            cands = []
            for w in (0.3, 0.15, 0.2, 0.25, 0.4, 0.5, 0.75, 1.0):
                sel = np.abs(tt - pk) <= w + 1e-9
                if sel.any():
                    cands.append(float(ys[sel].min()) - PLABEL_GAP)
            if not cands:
                return None
            return mp[0] * pk + mp[1], cands, cands[0], anchor
        m = re.fullmatch(r'name-(\d+)', eid)
        if m:
            i = int(m.group(1))
            box = self.axes.get('a')
            tt, ys = self.tt_of_curve(i)
            if not box or tt is None:
                return None
            x = box[2] - INSET_FRAC * (box[2] - box[0])
            span = tt[-1] - tt[0]
            k = self.xmap['a'][0] if self.xmap.get('a') else None
            cands = []
            fracs = [0.04] + [f / 200.0 for f in range(2, 31)]
            if k:
                fracs.insert(0, max(0.04, (el.width() / k + INSET_FRAC * span) / span))
            for f in fracs:
                sel = tt >= tt[-1] - f * span - 1e-9
                if sel.any():
                    cands.append(float(ys[sel].min()) - NAME_GAP)
            return x, cands, min(cands[0], cands[1]) if len(cands) > 1 else cands[0], anchor
        m = re.fullmatch(r'card-(\d+)', eid)
        if m:
            box = self.axes.get('a')
            segs = self.sticks.get('sticks-' + m.group(1))
            if not box or not segs:
                return None
            top = min(float(s[:, 1].min()) for s in segs)
            return box[0] + INSET_FRAC * (box[2] - box[0]), [top - CARD_GAP], top - CARD_GAP, anchor
        m = re.fullmatch(r'xtick-([ab])(\d+)', eid)
        if m:
            p = m.group(1)
            sib = [o.y for k2, o in self.orig.items() if re.fullmatch(r'xtick-%s\d+' % p, k2)]
            if eid not in getattr(self, 'tick_marks', {}) or len(sib) < 2:
                return None
            y = Counter(round(v, 3) for v in sib).most_common(1)[0][0]
            return self.tick_marks[eid], [y], y, anchor
        m = re.fullmatch(r'(xlabel|ylabel|panel)-([ab])', eid)
        if m:
            kind, p = m.group(1), m.group(2)
            q = 'b' if p == 'a' else 'a'
            box, obox = self.axes.get(p), self.axes.get(q)
            other = self.orig.get('%s-%s' % (kind, q))
            if not box:
                return None
            if kind == 'xlabel':
                x = (box[0] + box[2]) / 2.0
                ys = [box[3] + XLABEL_DY]
                if other is not None and obox:
                    ys.append(box[3] + other.y - obox[3])
                return x, ys, self._prefer(ys, el.y), anchor
            if kind == 'ylabel':
                y = (box[1] + box[3]) / 2.0
                xs = [box[0] - YLABEL_DX]
                if other is not None and obox:
                    xs.append(box[0] + other.x - obox[0])
                # 纵轴标题: 这里把"可接受集合"放在 x 上
                return ('xs', xs, self._prefer(xs, el.x)), [y], y, anchor
            xs = [box[0] - PANEL_DX]
            ys = [box[1] - PANEL_DY]
            if other is not None and obox:
                xs.append(box[0] + other.x - obox[0])
                ys.append(box[1] + other.y - obox[1])
            return ('xs', xs, self._prefer(xs, el.x)), ys, self._prefer(ys, el.y), anchor
        m = re.fullmatch(r'legend-(\d+)', eid)
        if m:
            h = self.handles.get('leghandle-' + m.group(1))
            if h is None or len(h) == 0:
                return None
            offs = []
            for k2, o in self.orig.items():
                mm = re.fullmatch(r'legend-(\d+)', k2)
                hh = self.handles.get('leghandle-' + mm.group(1)) if mm else None
                if hh is not None and len(hh):
                    offs.append((round(o.x - float(hh[:, 0].max()), 3), round(o.y - float(hh[-1, 1]), 3)))
            dx, dy = LEG_DX, LEG_DY
            if len(offs) >= 3:
                (dx, dy), n = Counter(offs).most_common(1)[0]
                if n < 2:
                    dx, dy = LEG_DX, LEG_DY
            return float(h[:, 0].max()) + dx, [float(h[-1, 1]) + dy], float(h[-1, 1]) + dy, anchor
        return None

    @staticmethod
    def _prefer(cands, actual):
        """默认值在前; 若另一分图给出的偏移与默认值不同, 以另一分图为准。"""
        if len(cands) > 1 and abs(cands[0] - cands[1]) > POS_TOL:
            return cands[1]
        return cands[0]

    def violations(self, eid, boxes):
        """文字框是否越界 / 压线 / 与其他文字重叠。返回 [(类型, 对象)]。"""
        np = self.np
        out = []
        box = boxes[eid]
        if box[0] < -POS_TOL or box[1] < -POS_TOL or box[2] > self.svg.W + POS_TOL or box[3] > self.svg.H + POS_TOL:
            out.append(('canvas', None))
        sb = shrink(box, OVERLAP_MARGIN)
        for cid, pts in self.curves.items():
            if len(pts) >= 2 and seg_hits_box(pts[:-1], pts[1:], sb).any():
                out.append(('curve', cid))
        for sid, segs in self.sticks.items():
            for s in segs:
                if seg_hits_box(s[:-1], s[1:], sb).any():
                    out.append(('sticks', sid))
                    break
        for oid, ob in boxes.items():
            if oid != eid and boxes_overlap(sb, shrink(ob, OVERLAP_MARGIN)):
                out.append(('text', oid))
        return out

    def check_positions(self):
        boxes = dict((eid, el.bbox()) for eid, el in self.cur.items())
        plan = {}
        for eid, el in self.cur.items():
            try:
                exp = self.expected_pos(eid)
            except Exception as e:
                self.note('元素 %s 的模板位置计算失败 (%s)' % (eid, e))
                exp = None
            vio = self.violations(eid, boxes)
            if exp is None:
                if vio:
                    self.note('元素 %s 可能存在版面问题 %s, 但没有可靠的模板位置可依据, 未处理' % (eid, self._vio_text(vio)))
                continue
            ex, ys, ey, anchor = exp
            if isinstance(ex, tuple):
                xs, ex = ex[1], ex[2]
            else:
                xs = [ex]
            # 数学模式文字的锚点要靠字宽反推, 下标数字可能是别的字体, 横向容差放宽到 1 pt
            tol_x = 1.0 if (el.form == 'B' and anchor != 'start') else POS_TOL
            dx = min(abs(el.x - v) for v in xs) > tol_x
            dy = min(abs(el.y - v) for v in ys) > POS_TOL
            bad_anchor = el.form == 'A' and el.anchor != anchor
            plan[eid] = (dx, dy, bad_anchor, vio, ex, ey, anchor)
        for eid, (dx, dy, bad_anchor, vio, ex, ey, anchor) in plan.items():
            el = self.cur[eid]
            moved = dx or dy or bad_anchor
            exact_x = el.kind in ('plabel', 'xtick') and (dx or bad_anchor)
            if not moved:
                if vio:
                    self.note('元素 %s 处在模板位置, 但检测到 %s; 属于模板自身的版面, 未改动' % (eid, self._vio_text(vio)))
                continue
            if not (vio or exact_x):
                continue
            reasons = []
            if vio:
                reasons.append(self._vio_text(vio))
            if exact_x and el.kind == 'plabel':
                reasons.append('没有标在对应峰的正上方 (横向偏离 %.1f pt)' % abs(el.x - ex) if dx else '对齐方式不是居中')
            if exact_x and el.kind == 'xtick':
                reasons.append('刻度数字没有对准刻度线 (横向偏离 %.1f pt)' % abs(el.x - ex) if dx else '对齐方式不是居中')
            where = {'plabel': '峰顶正上方', 'name': '曲线右端上方 (右对齐)', 'card': '卡片竖线上方',
                     'xtick': '刻度线正下方', 'xlabel': '横轴下方居中', 'ylabel': '纵轴左侧居中',
                     'panel': '分图左上角', 'legend': '图例线段右侧'}[el.kind]
            self.add(eid, '文字位置不对: ' + '; '.join(reasons), '移回模板位置 (%s)' % where)
            el.x, el.y, el.anchor = ex, ey, anchor
            el.dirty.update(('pos', 'anchor') if bad_anchor else ('pos',))
        # 复查
        boxes = dict((eid, el.bbox()) for eid, el in self.cur.items())
        for eid in plan:
            if 'pos' in self.cur[eid].dirty:
                vio = self.violations(eid, boxes)
                if vio:
                    self.note('元素 %s 移回模板位置后仍检测到 %s, 请人工复核' % (eid, self._vio_text(vio)))

    @staticmethod
    def _vio_text(vio):
        parts = []
        for kind, obj in vio:
            parts.append({'canvas': '超出画布', 'curve': '压在曲线 %s 上' % obj, 'sticks': '压在卡片竖线 %s 上' % obj,
                          'text': '与 %s 重叠' % obj}[kind])
        seen = []
        for p in parts:
            if p not in seen:
                seen.append(p)
        return '、'.join(seen)

    # ---- 6. 位图 ----------------------------------------------------------
    def check_png(self):
        """返回导出时使用的 dpi。"""
        path = os.path.join(self.pkg, 'figure.png')
        width_cm = self.data.get('width_cm')
        col = self.data.get('column')
        nominal = {'single': 8.3, 'double': 17.1}.get(col)
        if not isinstance(width_cm, (int, float)) or width_cm <= 0:
            width_cm = nominal or self.svg.W / 72.0 * 2.54
        elif nominal and abs(width_cm - nominal) > 1e-6:
            self.note('data.json 的 column=%s 与 width_cm=%s 不一致, 按 width_cm 处理' % (col, width_cm))
        if abs(self.svg.W / 72.0 * 2.54 - width_cm) > 0.02:
            self.note('SVG 画布宽 %.3f cm 与 data.json 的 %.1f cm 不一致; 任务书要求画布尺寸不变, 未处理' % (
                self.svg.W / 72.0 * 2.54, width_cm))
        self.width_cm = width_cm
        problems = []
        dpi_ok = None
        if not os.path.isfile(path):
            problems.append('图稿包里没有 figure.png')
        else:
            try:
                from PIL import Image
                with Image.open(path) as im:
                    im.load()
                    w, h = im.size
                    dpi = im.info.get('dpi')
                    fmt = im.format
                    rgb = im.convert('RGB')
            except Exception as e:
                problems.append('figure.png 无法读取 (%s)' % e)
                dpi = None
                w = h = 0
                rgb = None
                fmt = None
            if rgb is not None:
                if fmt != 'PNG':
                    problems.append('figure.png 实际不是 PNG 格式 (%s)' % fmt)
                real = w / (width_cm / 2.54)
                if not dpi or dpi[0] <= 0:
                    problems.append('PNG 没有 dpi 标记 (像素宽 %d, 按成图宽 %.1f cm 折合仅 %.0f dpi)' % (w, width_cm, real)
                                    if real < MIN_DPI - 0.5 else 'PNG 没有 dpi 标记')
                else:
                    dx, dyv = float(dpi[0]), float(dpi[1])
                    if abs(dx - dyv) > 0.5:
                        problems.append('PNG 横纵 dpi 标记不一致 (%.0f / %.0f)' % (dx, dyv))
                    if dx < MIN_DPI - 0.01:
                        problems.append('PNG 分辨率 %.0f dpi, 低于 300 dpi' % dx)
                    if abs(w - width_cm / 2.54 * dx) > 1.0 + 1e-6:
                        problems.append('PNG 像素宽 %d \u00f7 %.0f dpi = %.2f cm, 不等于成图宽度 %.1f cm' % (
                            w, dx, w / dx * 2.54, width_cm))
                    elif dx >= MIN_DPI - 0.01 and abs(dx - dyv) <= 0.5 and fmt == 'PNG':
                        dpi_ok = int(round(dx))
                if CHECK_PNG_CONTENT and not problems:
                    try:
                        diff = self._png_differs(rgb, dpi_ok)
                        if diff:
                            problems.append('PNG 的画面与 figure.svg 不一致 (不是由当前 SVG 导出的)')
                    except Exception as e:
                        self.note('PNG 画面核对未完成 (%s)' % e)
        if problems:
            self.add('figure.png', '; '.join(problems),
                     '从修复后的 figure.svg 以 %d dpi 重新导出并写入 dpi 标记 (像素宽 \u00f7 dpi 正好等于 %.1f cm)' % (
                         EXPORT_DPI, width_cm))
        elif dpi_ok and dpi_ok != EXPORT_DPI:
            self.note('输入 PNG (%d dpi) 合规, 不计为问题; 输出仍统一按 %d dpi 导出, 使像素宽 \u00f7 dpi 正好等于成图宽度' % (
                dpi_ok, EXPORT_DPI))
        return EXPORT_DPI

    def _png_differs(self, rgb, dpi):
        np = self.np
        ref = render_svg(self.svg.raw, dpi)
        a = np.asarray(rgb, dtype=np.int16)
        b = np.frombuffer(ref.samples, dtype=np.uint8).reshape(ref.height, ref.width, ref.n)[:, :, :3].astype(np.int16)
        if a.shape != b.shape:
            if abs(a.shape[0] - b.shape[0]) > 1 or abs(a.shape[1] - b.shape[1]) > 1:
                return True
            hh, ww = min(a.shape[0], b.shape[0]), min(a.shape[1], b.shape[1])
            a, b = a[:hh, :ww], b[:hh, :ww]
        d = np.abs(a - b).max(axis=2).astype(np.float64)
        if d.max() < 48:
            return False
        win = max(4, int(round(dpi / 50.0)))
        c = np.cumsum(np.cumsum(np.pad(d, ((1, 0), (1, 0))), axis=0), axis=1)
        s = c[win:, win:] - c[:-win, win:] - c[win:, :-win] + c[:-win, :-win]
        return bool(s.size and s.max() / (win * win) > 30.0)

    # ---- 汇总 -------------------------------------------------------------
    def run(self):
        self.load_texts()
        try:
            self.load_geometry()
        except Exception as e:
            self.note('曲线/坐标框解析出错 (%s: %s), 依赖几何的检查可能不完整' % (type(e).__name__, e))
        for step in (self.check_content, self.check_subscripts, self.check_fonts, self.check_colors,
                     self.check_positions):
            try:
                step()
            except Exception as e:      # 某一类检查出错时保留其余检查的结果
                self.note('检查步骤 %s 出错 (%s: %s), 该类问题未检查' % (step.__name__, type(e).__name__, e))
        dpi = EXPORT_DPI
        try:
            dpi = self.check_png()
        except Exception as e:
            self.note('PNG 检查出错 (%s), 按 %d dpi 重新导出' % (e, EXPORT_DPI))
        for eid, el in self.cur.items():
            if el.dirty:
                orig = self.orig[eid]
                self.svg.edits.append((orig.span[0], orig.span[1], self.svg.render(el, orig)))
        for eid, body in self.path_edits.items():
            b0, b1 = self.svg.block(eid)
            self.svg.edits.append((b0, b1, body))
        return self.svg.apply(), dpi


def merge_issues(issues):
    """一处一条: 同一个元素的多个问题合并成一条, 问题和修法各自用分号连接。"""
    out, pos = [], {}
    for it in issues:
        k = it['element']
        if k not in pos:
            pos[k] = len(out)
            out.append({'element': k, 'problem': it['problem'], 'fix': it['fix']})
        else:
            o = out[pos[k]]
            o['problem'] += '; ' + it['problem']
            if it['fix'] not in o['fix']:
                o['fix'] += '; ' + it['fix']
    return out


def render_svg(svg_text, dpi):
    """与图稿包 tools/svg2png.py 相同的导法: 按 SVG 物理尺寸栅格化并写入 dpi。"""
    import warnings
    warnings.simplefilter('ignore')
    import pymupdf
    data = svg_text.replace('<svg ', '<svg stroke-linejoin="round" ', 1)
    doc = pymupdf.open(stream=data.encode('utf-8'), filetype='svg')
    pm = doc[0].get_pixmap(dpi=int(dpi), alpha=False)
    pm.set_dpi(int(dpi), int(dpi))
    return pm


def main(argv):
    if len(argv) != 3:
        sys.stderr.write('用法: python fix_figure.py <图稿包目录> <输出目录>\n')
        return 2
    pkg, out = argv[1], argv[2]
    if not os.path.isdir(pkg):
        sys.stderr.write('错误: 图稿包目录不存在: %s\n' % pkg)
        return 2
    try:
        fx = Fixer(pkg)
        new_svg, dpi = fx.run()
    except Abort as e:
        sys.stderr.write('错误: %s\n' % e)
        return 2
    except Exception as e:      # 未预料的错误: 不输出可能有误的图
        import traceback
        traceback.print_exc()
        sys.stderr.write('错误: 处理失败 (%s: %s), 未写出任何文件\n' % (type(e).__name__, e))
        return 3
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, 'figure.svg'), 'w', encoding='utf-8', newline='') as f:
        f.write(new_svg)
    fx.issues = merge_issues(fx.issues)
    with open(os.path.join(out, 'issues.json'), 'w', encoding='utf-8') as f:
        json.dump(fx.issues, f, ensure_ascii=False, indent=2)
        f.write('\n')
    rc = 0
    try:
        pm = render_svg(new_svg, dpi)
        pm.save(os.path.join(out, 'figure.png'))
        log('figure.png: %d x %d px, %d dpi, 宽 %.4f cm' % (pm.width, pm.height, dpi, pm.width / float(dpi) * 2.54))
    except Exception as e:
        sys.stderr.write('错误: PNG 导出失败 (%s: %s); figure.svg 与 issues.json 已写出\n' % (type(e).__name__, e))
        rc = 1
    log('发现并修复 %d 处问题:' % len(fx.issues))
    for it in fx.issues:
        log('  [%s] %s -> %s' % (it['element'], it['problem'], it['fix']))
    if fx.notes:
        log('未处理提示 (不写入 issues.json):')
        for n in fx.notes:
            log('  - ' + n)
    return rc


if __name__ == '__main__':
    sys.exit(main(sys.argv))
