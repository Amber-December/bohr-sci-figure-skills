#!/usr/bin/env python3
"""独立契约检查器: 只看图稿包 (输入) 和输出目录, 从输出文件反查, 不 import fix_figure。

用法:  python check_output.py <图稿包目录> <输出目录> [--baseline <同规格干净图稿的输出目录>] [--json]

检查项 (K1..K9) 见 SKILL.md。版面检查 (K7) 用像素做: 把每个文字元素单独栅格化, 看它的墨迹是否落在
画布之外、压在线条上、或与别的文字相交, 与修复脚本里的文字框估算互不相干。
"""
import io
import json
import os
import re
import subprocess
import sys
import tempfile

import numpy as np
from lxml import etree
from PIL import Image
import pymupdf

SVG = '{http://www.w3.org/2000/svg}'
TEMPLATE = re.compile(r'^(curve-[ab]\d+|sticks-\d+|card-\d+|name-\d+|plabel-\d+-\d+|legend-\d+|leghandle-\d+|'
                      r'xtick-[ab]\d+|[xy]label-[ab]|panel-[ab])$')
TEXT_ID = re.compile(r'^(card-\d+|name-\d+|plabel-\d+-\d+|legend-\d+|xtick-[ab]\d+|[xy]label-[ab]|panel-[ab])$')


def load(path):
    return etree.parse(path, etree.XMLParser(remove_blank_text=False, resolve_entities=False, no_network=True))


def by_id(tree):
    return dict((g.get('id'), g) for g in tree.iter(SVG + 'g') if g.get('id'))


def canon(el):
    return etree.tostring(el, method='c14n')


def style_of(el):
    out = {}
    for part in (el.get('style') or '').split(';'):
        if ':' in part:
            k, v = part.split(':', 1)
            out[k.strip()] = v.strip()
    return out


def read_text(g):
    """返回 (字符串, 下标位置集合, 正文字号, 填充色)。"""
    spans = list(g.iter(SVG + 'tspan'))
    if spans and any(sp.get('x') is None for sp in spans):
        # 另一种下标写法: <text>In<tspan baseline-shift="sub">2</tspan>O...</text>, 按文档顺序读
        t = next(g.iter(SVG + 'text'))
        st = style_of(t)
        base = float((st.get('font-size') or t.get('font-size') or '7').replace('px', '').replace('pt', ''))
        s, subs = (t.text or ''), set()
        for sp in t:
            ss = style_of(sp)
            size = float((ss.get('font-size') or sp.get('font-size') or str(base)).replace('px', '').replace('pt', ''))
            is_sub = 'sub' in (ss.get('baseline-shift') or sp.get('baseline-shift') or '') or size < base * 0.85
            for c in (sp.text or ''):
                if is_sub:
                    subs.add(len(s))
                s += c
            s += sp.tail or ''
        return s.replace('\u00a0', ' ').strip(), subs, base, st.get('fill') or t.get('fill')
    if spans:
        items = []
        for sp in spans:
            st = style_of(sp)
            items.append((float(sp.get('x').split()[0]),
                          (sp.text or '').replace('\u00a0', ' ').replace('\u2212', '-'),
                          float(st['font-size'].replace('px', '')), st.get('fill')))
        items.sort(key=lambda t: t[0])
        base = max(t[2] for t in items)
        s, subs = '', set()
        for _, ch, size, _ in items:
            for c in ch:
                if size < base * 0.85:
                    subs.add(len(s))
                s += c
        return s, subs, base, items[0][3]
    t = next(g.iter(SVG + 'text'))
    st = style_of(t)
    return (''.join(t.itertext()).replace('\u00a0', ' '), set(), float(st['font-size'].replace('px', '')),
            st.get('fill'))


def formula_subs(s):
    """期望的下标位置。返回 (必须是下标的位置, 可下标可不下标的位置)。独立于修复脚本的正则写法。"""
    must, may = set(), set()
    for m in re.finditer(r'[^\s\-/@]+', s):
        tok = m.group(0)
        if '#' in tok:
            continue
        if not re.fullmatch(r'(?:[(\[]?[A-Z][a-z]?[)\]]?(?:\d+(?:\.\d+)?)?)+', tok):
            continue
        n_el = len(re.findall(r'[A-Z][a-z]?', tok))
        nums = list(re.finditer(r'(?<=[A-Za-z)\]])\d+(?:\.\d+)?', tok))
        target = may if (n_el < 2 or any(float(x.group(0)) >= 25 for x in nums)) else must
        for x in nums:
            target.update(range(m.start() + x.start(), m.start() + x.end()))
    return must, may


def strokes(g):
    return set(style_of(p).get('stroke', '').lower() for p in g.iter(SVG + 'path')) - {''}


def render(svg_bytes, dpi=300):
    doc = pymupdf.open(stream=svg_bytes, filetype='svg')
    pm = doc[0].get_pixmap(dpi=dpi, alpha=False)
    return np.frombuffer(pm.samples, dtype=np.uint8).reshape(pm.height, pm.width, pm.n)[:, :, :3].astype(np.int16)


def layout_violations(svg_path, pad=30.0, dpi=300):
    """像素级版面检查。返回 {元素: [问题...]}。"""
    tree = load(svg_path)
    root = tree.getroot()
    vb = [float(v) for v in root.get('viewBox').split()]
    root.set('viewBox', '%g %g %g %g' % (vb[0] - pad, vb[1] - pad, vb[2] + 2 * pad, vb[3] + 2 * pad))
    root.set('width', '%gpt' % (vb[2] + 2 * pad))
    root.set('height', '%gpt' % (vb[3] + 2 * pad))
    for cp in root.iter(SVG + 'clipPath'):      # 画布外也要能看到墨迹
        pass
    ids = by_id(tree)
    text_ids = [i for i in ids if TEXT_ID.match(i)]
    holders = {}
    for tid in text_ids:
        g = ids[tid]
        holders[tid] = (g, list(g))
        for ch in list(g):
            g.remove(ch)
    blank = render(etree.tostring(tree), dpi)
    line_mask = (blank.min(axis=2) < 200)
    scale = dpi / 72.0
    p = int(round(pad * scale))
    inside = np.zeros(line_mask.shape, dtype=bool)
    inside[p:line_mask.shape[0] - p, p:line_mask.shape[1] - p] = True
    masks = {}
    for tid in text_ids:
        g, kids = holders[tid]
        for ch in kids:
            g.append(ch)
        img = render(etree.tostring(tree), dpi)
        masks[tid] = (np.abs(img - blank).max(axis=2) > 60)
        for ch in kids:
            g.remove(ch)
    out = {}
    for tid, m in masks.items():
        probs = []
        if (m & ~inside).sum() > 2:
            probs.append('超出画布')
        if (m & line_mask).sum() > 12:
            probs.append('压线')
        for oid, om in masks.items():
            if oid != tid and (m & om).sum() > 12:
                probs.append('与 %s 重叠' % oid)
        if probs:
            out[tid] = probs
    return out


def check(pkg, out, baseline=None):
    R = []      # (编号, 名称, 是否通过, 说明)

    def rec(k, name, ok, detail=''):
        R.append((k, name, bool(ok), detail))

    data = json.load(open(os.path.join(pkg, 'data.json'), encoding='utf-8'))
    files = sorted(f for f in os.listdir(out) if f != 'stdout.txt')
    rec('K1', '输出目录正好有 figure.svg / figure.png / issues.json', files == ['figure.png', 'figure.svg', 'issues.json'],
        str(files))
    # K2 issues.json 结构
    try:
        issues = json.load(open(os.path.join(out, 'issues.json'), encoding='utf-8'))
        ok = isinstance(issues, list) and all(
            isinstance(i, dict) and set(i) == {'element', 'problem', 'fix'} and
            all(isinstance(i[k], str) and i[k].strip() for k in i) for i in issues)
    except Exception as e:
        issues, ok = [], False
    rec('K2', 'issues.json 是数组, 每条正好有非空的 element/problem/fix', ok, '%d 条' % len(issues))
    reported = set(i['element'] for i in issues if isinstance(i, dict) and 'element' in i)
    tin, tout = load(os.path.join(pkg, 'figure.svg')), load(os.path.join(out, 'figure.svg'))
    rin, rout = tin.getroot(), tout.getroot()
    rec('K3', '画布尺寸不变 (width/height/viewBox)',
        all(rin.get(a) == rout.get(a) for a in ('width', 'height', 'viewBox')), rout.get('width'))
    iin, iout = by_id(tin), by_id(tout)
    n_in, n_out = len(list(tin.iter(SVG + 'text'))), len(list(tout.iter(SVG + 'text')))
    all_in = [e.get('id') for e in tin.iter() if e.get('id')]
    all_out = [e.get('id') for e in tout.iter() if e.get('id')]
    rec('K4', '全部元素 id 保留, <text> 元素个数不变', sorted(all_in) == sorted(all_out) and n_in == n_out,
        'id %d -> %d, text %d -> %d' % (len(all_in), len(all_out), n_in, n_out))
    # K5 曲线/竖线坐标不动; 改动的元素 == 报告的元素
    d_same = True
    for i in iin:
        if re.match(r'^(curve-|sticks-)', i) and i in iout:
            if [p.get('d') for p in iin[i].iter(SVG + 'path')] != [p.get('d') for p in iout[i].iter(SVG + 'path')]:
                d_same = False
    rec('K5a', '曲线和卡片竖线的坐标逐字节相同', d_same)
    changed = set(i for i in iin if TEMPLATE.match(i) and i in iout and canon(iin[i]) != canon(iout[i]))
    # 模板元素之外的部分
    def strip(tree):
        t = etree.fromstring(etree.tostring(tree))
        for g in list(t.iter(SVG + 'g')):
            if g.get('id') and TEMPLATE.match(g.get('id')):
                for ch in list(g):
                    g.remove(ch)
                g.text = None
        return etree.tostring(t, method='c14n')
    rec('K5b', '模板元素之外的内容一字未改', strip(tin) == strip(tout))
    rec('K5c', '实际改动的元素与 issues.json 报告的元素一致', changed == reported - {'figure.png'},
        '改了没报=%s 报了没改=%s' % (sorted(changed - reported), sorted(reported - {'figure.png'} - changed)))
    rec('K5d', '报告的 element 都是图中存在的 id 或 figure.png',
        all(e == 'figure.png' or e in iout for e in reported), '')
    # K6 输出图与 data.json 一致
    bad = []
    samples = data['samples']
    sizes = {}
    for i, s in enumerate(samples, 1):
        want = {'name-%d' % i: s['name'], 'legend-%d' % i: s['name']}
        if 'card' in s:
            want['card-%d' % i] = s['card']['name']
        for j, pk in enumerate(s['peaks'], 1):
            want['plabel-%d-%d' % (i, j)] = '%.1f' % pk
        for eid, w in want.items():
            if eid not in iout:
                bad.append('%s 缺失' % eid)
                continue
            txt, subs, base, fill = read_text(iout[eid])
            if txt != w and txt.replace(' ', '') == w.replace(' ', ''):
                # matplotlib 数学模式不产生空格字符: 只差空格视为一致, 把下标位置换算到 data.json 的写法上
                keep = [k for k, c in enumerate(w) if c != ' ']
                src = [k for k, c in enumerate(txt) if c != ' ']
                back = dict(zip(src, keep))
                subs = set(back[k] for k in subs if k in back)
                txt = w
            if txt != w:
                bad.append('%s 文字 %r != %r' % (eid, txt, w))
            must, may = formula_subs(w) if not eid.startswith('plabel') else (set(), set())
            if not (must <= subs <= (must | may)):
                bad.append('%s 下标位置 %s, 应为 %s' % (eid, sorted(subs), sorted(must)))
        cols = {}
        for eid in ('curve-a%d' % i, 'curve-b%d' % i, 'leghandle-%d' % i, 'sticks-%d' % i):
            if eid in iout:
                cols[eid] = strokes(iout[eid])
        for eid in ('name-%d' % i, 'card-%d' % i):
            if eid in iout:
                cols[eid] = {(read_text(iout[eid])[3] or '#000000').lower()}
        if len(set(map(frozenset, cols.values()))) != 1 or any(len(v) != 1 for v in cols.values()):
            bad.append('样品 %d 颜色不一致 %s' % (i, dict((k, sorted(v)) for k, v in cols.items())))
    for p, w in (('a', '(a)'), ('b', '(b)')):
        if read_text(iout['panel-' + p])[0] != w:
            bad.append('panel-%s != %s' % (p, w))
    rec('K6a', '样品名/图例/卡片名/峰值/分图编号与 data.json 一致, 化学式下标正确, 同一样品颜色一致', not bad, '; '.join(bad))
    bad = []
    for eid in iout:
        if TEXT_ID.match(eid):
            base = read_text(iout[eid])[2]
            sizes[eid] = base
            if not (6 - 1e-9 <= base <= 8 + 1e-9):
                bad.append('%s %.2f pt' % (eid, base))
    rec('K6b', '全部文字正文字号在 6\u20138 pt', not bad, '; '.join(bad))
    # 刻度: 用坐标框 (clipPath) 和 x_range 独立换算, 不用曲线拟合
    bad = []
    clips = [c[0] for c in tout.iter(SVG + 'clipPath')]
    for p in 'ab':
        cid = re.search(r'#([^)]+)\)', next(iout['curve-%s1' % p].iter(SVG + 'path')).get('clip-path')).group(1)
        rect = [c for c in tout.iter(SVG + 'clipPath') if c.get('id') == cid][0][0]
        left, width = float(rect.get('x')), float(rect.get('width'))
        x0, x1 = data['panels'][p]['x_range']
        for eid in sorted(i for i in iout if re.match(r'^xtick-%s\d+$' % p, i)):
            use = iout[eid].getparent().find('.//' + SVG + 'use')
            tx = float(use.get('x'))
            val = x0 + (tx - left) / width * (x1 - x0)
            txt = read_text(iout[eid])[0].replace('\u2212', '-')
            t = next(iout[eid].iter(SVG + 'text'))
            try:
                if abs(float(txt) - val) > 1e-3:
                    bad.append('%s 写 %s, 刻度线在 %.3f' % (eid, txt, val))
            except ValueError:
                bad.append('%s 不是数字: %r' % (eid, txt))
            if abs(float(t.get('x')) - tx) > 0.01:
                bad.append('%s 没对准刻度线' % eid)
    rec('K6c', '刻度数字等于刻度线在 x_range 下的数值, 且对准刻度线', not bad, '; '.join(bad))
    # K7 像素级版面
    vio = layout_violations(os.path.join(out, 'figure.svg'))
    native = {}
    if baseline:
        native = layout_violations(os.path.join(baseline, 'figure.svg'))
    new = dict((k, v) for k, v in vio.items() if not (k in native and set(v) <= set(native[k])))
    rec('K7', '没有文字越界/压线/互相重叠 (像素检查%s)' % (', 已扣除干净模板自带的 %d 处' % len(native) if baseline else ''),
        not new, '; '.join('%s: %s' % (k, '、'.join(v)) for k, v in sorted(new.items())))
    # K8 PNG
    png = os.path.join(out, 'figure.png')
    im = Image.open(png)
    dpi = im.info.get('dpi')
    w_cm = data['width_cm']
    rec('K8a', 'PNG 带 dpi 标记且 Pillow 读回 >= 300 (严格比较)', bool(dpi) and dpi[0] >= 300 and dpi[1] >= 300, str(dpi))
    if dpi:
        exact = abs(im.size[0] / dpi[0] * 2.54 - w_cm)
        rec('K8b', '像素宽 / dpi 等于成图宽度 (误差 < 1e-6 cm 记为"正好", < 1 像素记为通过)',
            abs(im.size[0] - w_cm / 2.54 * dpi[0]) <= 1.0,
            '%d px / %s dpi = %.6f cm, 差 %.2e cm%s' % (im.size[0], dpi[0], im.size[0] / dpi[0] * 2.54, exact,
                                                      ' (正好)' if exact < 1e-6 else ''))
        tool = os.path.join(pkg, 'tools', 'svg2png.py')
        with tempfile.TemporaryDirectory() as td:
            ref = os.path.join(td, 'ref.png')
            subprocess.run([sys.executable, '-I', tool, os.path.join(out, 'figure.svg'), ref, str(int(round(dpi[0])))],
                           check=True, stdout=subprocess.DEVNULL)
            a = np.asarray(Image.open(ref).convert('RGB'), dtype=np.int16)
        b = np.asarray(im.convert('RGB'), dtype=np.int16)
        same = a.shape == b.shape and int(np.abs(a - b).max()) == 0
        rec('K8c', 'PNG 与用图稿包自带 tools/svg2png.py 从输出 SVG 导出的结果逐像素相同', same, '%s vs %s' % (a.shape, b.shape))
    # K9 期望
    exp_path = os.path.join(pkg, 'expected.json')
    if os.path.isfile(exp_path):
        exp = set(json.load(open(exp_path, encoding='utf-8'))['expected'])
        rec('K9', '报告的元素集合与注入的问题一致 (无漏报、无误报)', exp == reported,
            '漏报=%s 误报=%s' % (sorted(exp - reported), sorted(reported - exp)))
    return R


if __name__ == '__main__':
    args = sys.argv[1:]
    base = None
    if '--baseline' in args:
        k = args.index('--baseline')
        base = args[k + 1]
        del args[k:k + 2]
    as_json = '--json' in args
    args = [a for a in args if a != '--json']
    res = check(args[0], args[1], base)
    if as_json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        for k, name, ok, detail in res:
            print('%-4s %-4s %s%s' % ('PASS' if ok else 'FAIL', k, name, ('  [' + detail + ']') if detail and not ok else ''))
    sys.exit(0 if all(r[2] for r in res) else 1)
