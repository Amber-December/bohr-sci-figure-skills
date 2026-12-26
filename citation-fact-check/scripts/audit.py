#!/usr/bin/env python3
"""引用与事实核验 · 辅助脚本（只用 Python 标准库，>=3.8；PDF 抽取会借用环境里已有的 pdftotext / PyMuPDF / pypdf）。

程序做机械活：抽全文、列数字疑点、合并条目、生成报告、标注摘录能否逐字找到。它不判断语义，也从不退回条目。

  prep [--text NAME=TXT]    抽取全部输入为带页码行号的文本，列出数字与引用疑点，写一份 partial 的 result.json
  next                      合并已写的 part*.json 更新 result.json，再给出稿件的下一段（附该段表格与疑点）
  build [PART.json ...]     按顺序合并各部分（缺省为工作目录旁的 part*.json）（字段名用任务契约里的），写 result.json 与契约要求的报告，并核对摘录
  find "文字" [...]          查一段文字在哪个文件、哪一页哪一行；找不到时给出最接近的一行
  eval EXPR [EXPR…]         计算算式，含 pval_t(t,df) pval_f(F,df1,df2) pval_chi2(x,df) pval_r(r,df) pval_z(z)
  lookup DOI                联网查 Crossref 题录与更正/撤稿记录，保存快照（失败如实记录）
"""
import argparse, ast, datetime, gzip, hashlib, html, json, math, operator, os, re, shutil
import subprocess, sys, time, unicodedata, urllib.error, urllib.parse, urllib.request, zipfile

DOI = re.compile(r"10\.\d{4,9}/[^\s\"'<>，。；、）)\]}|]+", re.I)

SRC = re.compile(r"(^|[/_\-.])(refs?|references?|sources?|cited|evidence|文献|来源)([/_\-.\d]|$)", re.I)


class Err(Exception):
    pass


# ---------- 文本抽取 ----------
def norm(s):
    """只统一空白、兼容字符、引号与连字符；不改动文字和数字。"""
    s = unicodedata.normalize("NFKC", s)
    s = s.translate({0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"', 0x2010: "-", 0x2011: "-",
                     0x2012: "-", 0x2013: "-", 0x2014: "-", 0x2212: "-", 0xAD: None, 0x200B: None, 0xFEFF: None})
    return s


def squash(s):
    return re.sub(r"\s+", "", norm(s))


def strip_tags(s):
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)</t[dh]>", " | ", s)
    s = re.sub(r"(?i)<(br|/p|/div|/tr|/h\d|/li|/title|/sec)[^>]*>", "\n", s)
    return html.unescape(re.sub(r"<[^>]+>", "", s))


def run(cmd):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)
        return p.stdout.decode("utf-8", "replace") if p.returncode == 0 else ""
    except Exception:
        return ""


def read_pdf(path):
    if shutil.which("pdftotext"):
        t = run(["pdftotext", "-enc", "UTF-8", path, "-"])  # 按阅读顺序，避免双栏交错；表格另取 -layout 版
        if len(t.strip()) > 200:
            return t.split("\f"), "pdftotext"
    for mod in ("fitz", "pypdf", "PyPDF2"):
        try:
            m = __import__(mod)
            pages = ([p.get_text() for p in m.open(path)] if mod == "fitz"
                     else [p.extract_text() or "" for p in m.PdfReader(path).pages])
            if sum(map(len, pages)) > 200:
                return pages, mod
        except Exception:
            pass
    if shutil.which("pdftoppm") and shutil.which("tesseract"):
        import tempfile, glob
        d = tempfile.mkdtemp()
        run(["pdftoppm", "-r", "200", "-png", "-l", "40", path, os.path.join(d, "p")])
        langs = run(["tesseract", "--list-langs"])
        lang = "+".join(x for x in ("chi_sim", "eng") if x in langs) or "eng"
        pages = [run(["tesseract", f, "-", "-l", lang]) for f in sorted(glob.glob(os.path.join(d, "*.png")))]
        shutil.rmtree(d, ignore_errors=True)
        if sum(map(len, pages)) > 100:
            return pages, "tesseract-ocr"
    return [], "failed"


def extract(path):
    """返回 (页列表, 方法)。非 PDF 只有一页。"""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        return read_pdf(path)
    if ext == ".docx":
        try:
            x = zipfile.ZipFile(path).read("word/document.xml").decode("utf-8", "replace")
            x = re.sub(r"</w:tc>", " | ", re.sub(r"</w:p>|</w:tr>", "\n", x))
            return [html.unescape(re.sub(r"<[^>]+>", "", x))], "docx"
        except Exception:
            return [], "failed"
    raw = open(path, "rb").read()
    if b"\0" in raw[:4096]:
        return [], "binary"
    for enc in ("utf-8-sig", "gb18030", "latin-1"):
        try:
            t = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if ext in (".html", ".htm", ".xml", ".nxml"):
        t = strip_tags(t)
    if ext == ".json":
        try:
            t = json.dumps(json.loads(t), ensure_ascii=False, indent=1).replace("\\n", "\n").replace('\\"', '"')
        except ValueError:
            pass
    return [t], enc


HEAD = re.compile(r"^(#{1,6}\s+\S.*|(?:\d+(?:\.\d+)*\.?|[一二三四五六七八九十]+、)\s*[A-Z\u4e00-\u9fff][^。.!?;；]{0,70}|"
                  r"(?:abstract|introduction|(?:materials and )?methods?|results?(?: and discussion)?|discussion|conclusions?|"
                  r"references|摘\s*要|引言|方法|结果|讨论|结论|参考文献))\s*$", re.I)
TABLE = re.compile(r"^\W{0,4}((?:supplementary |extended data )?(?:table|fig(?:ure)?\.?)\s*[A-Z]?\d+[a-z]?|[图表]\s*\d+)", re.I)


def rewrap(page):
    """PDF 抽取常按版面折行：把未完的长行接到下一行，标题、表题和表格行除外。"""
    lines = [x.strip() for x in page.replace("\r", "").split("\n")]
    wide = sorted(map(len, lines))[int(len(lines) * .8)] if lines else 0
    out = []
    for ln in lines:
        prev = out[-1] if out else ""
        if ln and prev and len(prev.split("\0")[-1]) > .6 * wide and not re.search(r"[.!?。！？:：]$", prev) \
                and not HEAD.match(prev) and not HEAD.match(ln) and not TABLE.match(ln) and "|" not in prev + ln:
            hy = re.search(r"[a-z]-$", prev) and re.match(r"[a-z]", ln)
            out[-1] = (prev[:-1] if hy else prev + ("" if re.search(r"[\u4e00-\u9fff]$", prev) else " ")) + "\0" + ln
        else:
            out.append(ln)
    return "\n".join(out).replace("\0", "")


def paragraphs(pages, is_pdf):
    out, sec, label = [], "", ""
    if is_pdf:
        pages = [rewrap(x) for x in pages]
    for pn, page in enumerate(pages, 1):
        # 纯文本常按行折行：有空行时用空行分段，表格行单独成段
        lines, buf = page.replace("\r", "").split("\n"), []
        blank = sum(1 for x in lines if not x.strip()) > len(lines) * 0.08 and max(map(len, lines), default=0) < 200
        chunks = []
        begin = 0
        for no, ln in enumerate(lines + [""], 1):
            tab = ln.count("|") >= 2 or "\t" in ln.strip()
            if not ln.strip() or tab or HEAD.match(ln.strip()) or not blank:
                if buf:
                    chunks.append((begin, " ".join(buf)))
                    buf = []
                if ln.strip():
                    chunks.append((no, ln.strip()))
            else:
                begin = begin if buf else no
                buf.append(ln.strip())
        for no, c in chunks:
            if HEAD.match(c):
                sec, label = c.lstrip("# ").strip(), ""
            m = TABLE.match(c)
            row = "|" in c or "\t" in c
            if m:
                label = re.sub(r"\s+", " ", m.group(1))
            elif not row and label and not re.match(r"(?i)\W*(note|注)", c):
                label = ""
            out.append({"p": len(out) + 1 if is_pdf else no, "page": pn if is_pdf else None, "section": sec,
                        "label": label if (m or row or label) else "", "text": c})
    return out


# ---------- 工作区 ----------
class WS:
    def __init__(self, a):
        self.work, self.out, self.case_path = a.work, a.out, a.case
        self.path = os.path.join(a.work, ".state.gz")
        self.s = json.loads(gzip.open(self.path, "rt", encoding="utf-8").read()) if os.path.exists(self.path) else None

    def need(self):
        if not self.s:
            raise Err("请先运行 prep")
        return self.s

    def save(self):
        os.makedirs(self.work, exist_ok=True)
        tmp = self.path + ".tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(self.s, f, ensure_ascii=False)
        os.replace(tmp, self.path)

    def doc(self, name):
        d = self.need()["docs"]
        if name in d:
            return name, d[name]
        hit = [k for k in d if os.path.basename(k) == os.path.basename(name or "") or (name and name in k)]
        if len(hit) == 1:
            return hit[0], d[hit[0]]
        raise Err("找不到文件 %r；可用文件：%s" % (name, ", ".join(d)))


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def num(s):
    s = norm(s).strip().replace(" ", "")
    s = re.sub(r"(?<=\d),(?=\d{3}(\D|$))", "", s) if re.search(r"\d{1,3},\d{3}", s) and not re.match(r"-?[01],\d{3}$", s) else s.replace(",", ".")
    m = re.match(r"^[<>=≤≥~]*(-?\d*\.?\d+(?:[eE]-?\d+)?)%?\*{0,3}$", s)
    return float(m.group(1)) if m else None


def betai(a, b, x):
    if x <= 0 or x >= 1:
        return 0.0 if x <= 0 else 1.0
    if x > (a + 1) / (a + b + 2):
        return 1 - betai(b, a, 1 - x)
    lb = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1 - x)
    f, c, d = 1.0, 1.0, 0.0
    for i in range(300):
        m = i // 2
        n = 1.0 if i == 0 else (m * (b - m) * x / ((a + 2 * m - 1) * (a + 2 * m)) if i % 2 == 0
                                else -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 2 * m + 1)))
        d = 1 + n * d
        d = 1 / (d if abs(d) > 1e-30 else 1e-30)
        c = 1 + n / c if abs(c) > 1e-30 else 1e-30
        f *= c * d
        if abs(1 - c * d) < 1e-10:
            break
    return math.exp(lb) * (f - 1) / a


def chi2sf(x, k):
    a, x = k / 2.0, x / 2.0
    if x <= 0:
        return 1.0
    t = s = 1.0 / a
    n = a
    for _ in range(3000):
        n += 1
        t *= x / n
        s += t
        if t < s * 1e-13:
            break
    return max(0.0, 1 - s * math.exp(-x + a * math.log(x) - math.lgamma(a)))


def pval(kind, v, d1, d2=None):
    if kind == "t":
        return betai(d1 / 2.0, 0.5, d1 / (d1 + v * v))
    if kind == "r":
        return pval("t", v * math.sqrt(d1 / max(1e-12, 1 - v * v)), d1)
    if kind == "F":
        return betai(d2 / 2.0, d1 / 2.0, d2 / (d2 + d1 * v))
    if kind == "z":
        return math.erfc(abs(v) / math.sqrt(2))
    return chi2sf(v, d1)


NUM = r"[-−–]?\d*[.,]?\d+"
STAT = re.compile(r"(?<![A-Za-z])(?:(t|r|F|χ2|χ²|chi2|X2)\s*\(\s*(\d+\.?\d*)\s*(?:,\s*(?:N\s*=\s*)?(\d+\.?\d*))?\s*\)|(z))\s*=\s*(" + NUM +
                  r")\s*[,;，；]\s*(?:[^,;，；()]{0,40}[,;，；]\s*)?p\s*([<>=])\s*(\d*\.\d+)", re.I)
CIP = re.compile(r"(?P<pre>[^;；。]{0,160}?)(?:95\s*%\s*(?:CI|置信区间|confidence interval)|CI\s*95\s*%)\s*[:：;,=]?\s*[\[(（]?\s*(?P<lo>" + NUM +
                 r")\s*(?:to|,|;|~|至|–|—|-)\s*(?P<hi>" + NUM + r")\s*[\])）]?[^.。]{0,25}?\bp\s*(?P<op>[<>=])\s*(?P<p>\d*[.,]?\d+)", re.I)
RATIO = re.compile(r"\b(OR|HR|RR|IRR|aOR|aHR|odds|hazard|risk ratio|relative risk|rate ratio)\b|比值比|风险比", re.I)


def dec(s):
    m = re.search(r"[.,](\d+)", s)
    return len(m.group(1)) if m else 0


def cells(t):
    if "\t" in t and "|" not in t:
        return [x.strip() for x in t.split("\t")]
    t = t.strip()
    return [x.strip() for x in (t[1:-1] if len(t) > 1 and t[0] == t[-1] == "|" else t).split("|")]


def tables(doc):
    """[(label, [(段, 单元格)])]：连续的表格行归为一张表。"""
    res, cur, lab = [], [], ""
    for x in doc["pars"] + [{"text": "", "label": "", "p": 0}]:
        row = "|" in x["text"] or "\t" in x["text"]
        if TABLE.match(x["text"]) and not row:
            lab = x["label"]
        if row and not re.match(r"^[|\s:\-]+$", x["text"]):
            cur.append((x, cells(x["text"])))
            lab = x["label"] or lab
        elif cur and not row:
            res.append((lab, cur))
            cur, lab = [], x["label"]
    return res


def hints(s):
    C = []

    def hit(name, x, kind, msg, quote):
        C.append({"id": "N%02d" % (len(C) + 1), "file": name, "p": x["p"], "label": x["label"], "check": kind, "msg": msg, "quote": quote[:300]})

    def ci(name, x, est, lo, hi, op, p, null, q):
        if lo > hi:
            hit(name, x, "ci-order", "CI 下限 %g 大于上限 %g" % (lo, hi), q)
        elif est is not None and not lo - 1e-9 <= est <= hi + 1e-9:
            hit(name, x, "ci-estimate", "点估计 %g 不在区间 [%g, %g] 内" % (est, lo, hi), q)
        if p is not None and lo <= hi:
            cross = lo <= null <= hi
            if cross and op in "=<" and p < 0.05:
                hit(name, x, "ci-p", "95%% CI [%g, %g] 含 %g，但 p%s%g" % (lo, hi, null, op, p), q)
            if not cross and op == "=" and p > 0.05:
                hit(name, x, "ci-p", "95%% CI [%g, %g] 不含 %g，但 p=%g" % (lo, hi, null, p), q)

    for name, d in s["docs"].items():
        if d["role"] != "material":
            continue
        odds = bool(re.search(r"\bodds|\bhazard|\brisk ratio|relative risk|\bOR ?\(95|比值比|风险比", " ".join(x["text"] for x in d["pars"]), re.I))
        for x in d["pars"]:
            t = norm(x["text"])
            for m in STAT.finditer(t):
                k = m.group(4) and "z" or {"t": "t", "r": "r", "f": "F"}.get(m.group(1).lower(), "chi2")
                v, d1, d2 = num(m.group(5)), float(m.group(2) or 0), float(m.group(3) or 0)
                if v is None or (k in "tr" and not d1) or (k == "F" and not d2) or (k == "r" and abs(v) >= 1):
                    continue
                h = 0.5 * 10 ** -dec(m.group(5))
                ps = sorted(pval(k, w, d1, d2) for w in (max(abs(v) - h, 0), abs(v) + h))
                rep, op, hp = float(m.group(7)), m.group(6), 0.5 * 10 ** -dec(m.group(7))
                bad = (op == "=" and not (ps[0] - hp <= rep <= ps[1] + hp)) or (op == "<" and ps[0] >= rep) or (op == ">" and ps[1] <= rep)
                if bad:
                    flip = (ps[0] > .05) != (rep > .05 or (op == ">" and rep >= .05))
                    hit(name, x, "p-recalc", "由统计量重算双侧 p≈%.4g，报告 p%s%g%s；若为单侧或校正检验则另论" % (pval(k, v, d1, d2), op, rep, "；显著性结论翻转" if flip else ""), m.group(0))
            for m in CIP.finditer(t):
                pre = re.findall(r"(?<![\d.])" + NUM, m.group("pre")[-40:])
                ci(name, x, num(pre[-1]) if pre and re.search(re.escape(pre[-1]) + r"\s*[\[(（;,:：，；]*\s*$", m.group("pre")) else None,
                   num(m.group("lo")), num(m.group("hi")), m.group("op"), num(m.group("p")), 1.0 if RATIO.search(m.group("pre")) else 0.0, m.group(0).strip())
            triples(name, x, t, hit, odds)
            for m in re.finditer(r"(\d[\d,]*)\s*(?:/|of(?: the)?|out of)\s*(\d[\d,]*)[^\d.;]{0,40}[(（]\s*(\d+\.?\d*)\s*%", t):
                n, N, pc = float(m.group(1).replace(",", "")), float(m.group(2).replace(",", "")), float(m.group(3))
                if N and n <= N and abs(100 * n / N - pc) > 0.5 * 10 ** -dec(m.group(3)) + 0.051:
                    hit(name, x, "percent", "%g/%g = %.2f%%，报告 %g%%" % (n, N, 100 * n / N, pc), m.group(0))
            for m in re.finditer(r"(\d+)\s*[名例人篇个项]?[^\d，。；]{0,8}中[^\d，。；]{0,10}(\d+)\s*[名例人篇个项]?[^\d，。；]{0,12}[(（]\s*(\d+\.?\d*)\s*%", t):
                N, n, pc = float(m.group(1)), float(m.group(2)), float(m.group(3))
                if N and n <= N and abs(100 * n / N - pc) > 0.5 * 10 ** -dec(m.group(3)) + 0.051:
                    hit(name, x, "percent", "%g/%g = %.2f%%，报告 %g%%" % (n, N, 100 * n / N, pc), m.group(0))
        for lab, rows in tables(d):
            Ns = {}
            for x, c in rows:
                for i, v in enumerate(c):
                    m = re.search(r"\bn\s*=\s*(\d+)", v, re.I)
                    if m:
                        Ns[i] = float(m.group(1))
            pcol = any(re.match(r"(?i)p\b|p[- ]?值", norm(c[-1])) for _, c in rows[:3])
            odd, seen = {}, set()
            for x, c in rows:
                q, vals = x["text"], [num(v) for v in c]
                if pcol and len(c) >= 5 and None not in vals[-4:]:
                    ci(name, x, vals[-4], vals[-3], vals[-2], "<" if "<" in c[-1] else "=", vals[-1], 1.0 if RATIO.search(q) else 0.0, q)
                for i, v in enumerate(c):
                    m = re.match(r"^(\d+)\s*\((\d+\.?\d*)\s*%?\)$", v)
                    if m and i in Ns and float(m.group(1)) <= Ns[i]:
                        seen.add(id(x))
                        r = 100 * float(m.group(1)) / Ns[i]
                        if abs(r - float(m.group(2))) > 0.5 * 10 ** -dec(m.group(2)) + 0.06:
                            odd.setdefault(id(x), (x, []))[1].append("%s/%g=%.1f%%≠%s%%" % (m.group(1), Ns[i], r, m.group(2)))
                sd = [(float(m.group(1)), float(m.group(2))) for m in (re.match(r"^(-?\d+\.?\d*)\s*±\s*(\d+\.?\d*)$", norm(v)) for v in c) if m]
                if len(sd) >= 2:
                    ss = sorted(z[1] for z in sd)
                    if ss[0] > 0 and ss[-1] / ss[len(ss) // 2 - 1 if len(ss) == 2 else len(ss) // 2] > 20:
                        hit(name, x, "sd-outlier", "同一行的 SD 相差 20 倍以上，疑似漏小数点", q)
            for x, msgs in odd.values() if len(odd) <= max(3, len(seen) / 2) else []:  # 多数行都不符，多半是列没对齐
                hit(name, x, "percent", "百分比与列首 n 不符：%s（分母可能是子集，需核对是否说明）" % "；".join(msgs), x["text"])
        if any(isinstance(x["p"], str) for x in d["pars"]):
            continue
        ab = [x for x in d["pars"] if re.search(r"abstract|摘\s*要", x["section"], re.I)]
        if not ab:
            i = next((k for k, x in enumerate(d["pars"]) if re.search(r"(?i)introduction|引言|前言", x["section"]) and k), 0)
            ab = d["pars"][:i] if i < 25 else []
        last = max((x["p"] for x in ab), default=0)
        body = " ".join(norm(x["text"]) for x in d["pars"] if x["p"] > last)
        bset = set(re.findall(r"\d+(?:\.\d+)?", body.replace(",", "")))
        for x in ab if len(body) > 3000 else []:
            miss = [v for v in re.findall(r"(?<![\w.])\d+(?:\.\d+)?(?![\w.]*\d)", norm(x["text"]).replace(",", "")) if v not in bset]
            if miss:
                hit(name, x, "abstract", "摘要中的数字在正文和表格里找不到：%s（可能是四舍五入，也可能不一致）" % ", ".join(dict.fromkeys(miss)), x["text"])
    return C


TRI = re.compile(r"(?<![\d.])(-?\d*\.?\d+)\s*[(\[]\s*(?:95\s*%\s*CI\s*[:,]?\s*)?(-?\d*\.?\d+)\s*(?:-|to|,|;)\s*(-?\d*\.?\d+)\s*[)\]]\s*[,;|]?\s*(?:p\s*(?:-?value)?\s*)?([<>=]?)\s*(\d*\.\d+)?")


def triples(name, x, t, hit, odds):
    """“估计值(下限–上限), p”：点估计是否在区间内，由区间反推的 p 与报告的 p 是否相容。"""
    for m in TRI.finditer(t):
        try:
            e, lo, hi = (float(m.group(i)) for i in (1, 2, 3))
            p = float(m.group(5)) if m.group(5) else None
        except ValueError:
            continue
        if not lo < hi or hi - lo > 1e4:
            continue
        if not lo <= e <= hi:
            if "." in m.group(1) and "." in m.group(2) and max(lo - e, e - hi) < hi - lo:
                hit(name, x, "ci-estimate", "点估计 %g 不在区间 [%g, %g] 内" % (e, lo, hi), m.group(0))
            continue
        if odds and p is not None and 0 < lo and .05 < e < 20 and m.group(4) != ">" and (lo > 1 or hi < 1) != (p < .05) and abs(p - .05) > .002:
            hit(name, x, "ci-p", "若为比值，区间 [%g, %g] %s 1，报告 p=%g，两者不一致" % (lo, hi, "不含" if lo > 1 or hi < 1 else "含", p), m.group(0))
            continue
        ratio = lo > 0 and abs(math.log(max(e, 1e-9)) - (math.log(lo) + math.log(hi)) / 2) < .15 * math.log(hi / lo)
        if p is None or p > 1 or not (ratio or abs(e - (lo + hi) / 2) < .15 * (hi - lo)):
            continue
        z = math.log(e) / (math.log(hi / lo) / 3.92) if ratio else e / ((hi - lo) / 3.92)
        q = pval("z", z, 0)
        if m.group(4) in ("", "=") and ((q < .04) != (p < .05) and (q > .06) != (p > .05)):
            hit(name, x, "ci-p", "由区间反推双侧 p≈%.2g，报告 p=%g，显著性结论不同" % (q, p), m.group(0))


def flip(e, lo, hi, p):
    """试着改一个界的正负号：改后点估计居中且 p 吻合，就说明是哪个界印错。"""
    for a, b, w in ((-lo, hi, "下限 %g 应为 %g" % (lo, -lo)), (lo, -hi, "上限 %g 应为 %g" % (hi, -hi))):
        if a < b and abs(e - (a + b) / 2) < .04 * (b - a):
            q = pval("z", e / ((b - a) / 3.92), 0)
            if abs(q - p) < .02 or .7 < (q + 1e-9) / (p + 1e-9) < 1.43:
                return "；把%s后点估计居中、反推 p≈%.2g 与报告吻合，应是漏印或多印负号，显著性以改正后的区间为准" % (w, q)
    return ""


def recount(rows, ints):
    """表格页的程序复算：哪些已经对得上、哪些对不上，免得模型逐格心算。rows 是段落列表，ints 是全文出现过的整数。"""
    out, tabs = [], {}
    for x in rows:
        tabs.setdefault((x["page"], x["label"]), []).append([norm(z).strip() for z in x["text"].split("|")])
    for (_, lab), rs in tabs.items():
        short, col, cis = re.sub(r"\s+", " ", lab)[:9].strip(" .") or "表", {}, []
        for c in rs:
            name = c[0][:28]
            np = [(int(m.group(1)), m.group(2)) for v in c for m in re.finditer(r"(?<![\d.])(\d{1,6}) ?\((\d+\.?\d*) ?%?\)", v)]
            for i, z in enumerate(np):
                col.setdefault(i, []).append((name,) + z)
            v = [num(z) for z in c]
            for i in range(len(v) - 3):
                e, lo, hi, p = v[i:i + 4]
                if None not in (e, lo, hi, p) and lo < hi and 0 <= p <= 1 and any("." in z for z in c[i:i + 3]) and "<" not in c[i + 3]:
                    if not lo <= e <= hi:
                        cis.append((name, "点估计 %g 不在 [%g, %g] 内%s" % (e, lo, hi, flip(e, lo, hi, p))))
                    elif abs(e - (lo + hi) / 2) < .2 * (hi - lo):
                        q = pval("z", e / ((hi - lo) / 3.92), 0)
                        far = abs(q - p) > .03 and not .6 < (q + 1e-9) / (p + 1e-9) < 1.67
                        cis.append((name, "由区间反推 p≈%.2g，报告 %g%s" % (q, p, flip(e, lo, hi, p)) if far or (q < .045) != (p < .05) or ((lo > 0 or hi < 0) and p > .055) else ""))
                    else:
                        cis.append((name, "点估计 %g 明显偏在区间 [%g, %g] 一侧，p=%g%s" % (e, lo, hi, p, flip(e, lo, hi, p) or "（某个界可能印错）")))
        for i, z in col.items():
            ok = lambda N, n, pc: n <= N and abs(100 * n / N - float(pc)) <= .5 * 10 ** -dec(pc) + .06
            z = [w for w in z if float(w[2]) <= 100]
            if len(z) < 4:
                continue
            N = max(ints, key=lambda N: (sum(ok(N, n, pc) for _, n, pc in z), -N), default=0)
            k = sum(ok(N, n, pc) for _, n, pc in z) if N else 0
            if k >= max(4, .6 * len(z)):
                bad = ["%s %d (%s) 应为 %.1f，反推分母约 %.0f" % (a, n, pc, 100 * n / N, 100 * n / max(float(pc), .01)) for a, n, pc in z if not ok(N, n, pc)]
                out.append("%s 第 %d 列百分比按分母 %d 复算：%d 格对得上%s" % (short, i + 1, N, k, "；对不上：" + "；".join(bad) if bad else ""))
            else:
                T = sum(w[1] for w in z[:2])
                out.append("%s 第 %d 列百分比：%d 格找不到共同分母，最好的是 %d（只对上 %d 格）。核对表头说的分母是什么，例如 %s %d (%s)" % ((short, i + 1, len(z), N, k) + z[0]))
        if len(cis) >= 2:
            bad = ["%s：%s" % z for z in cis if z[1]]
            out.append("%s 逐行核对估计值、区间与 p：%d 行相容%s" % (short, len(cis) - len(bad), "；不相容：" + "；".join(bad) if bad else ""))
    return out


OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv, ast.Pow: operator.pow,
       ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Gt: operator.gt, ast.Lt: operator.lt, ast.GtE: operator.ge,
       ast.LtE: operator.le, ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Mod: operator.mod}
FUN = {"abs": abs, "min": min, "max": max, "round": round, "sqrt": math.sqrt, "log": math.log, "exp": math.exp, "sum": lambda *z: sum(z),
       "pval_t": lambda t, df: pval("t", t, df), "pval_r": lambda r, df: pval("r", r, df), "pval_f": lambda f, a, b: pval("F", f, a, b),
       "t2": lambda m1, s1, n1, m2, s2, n2: (m1 - m2) / math.sqrt(((n1 - 1) * s1 ** 2 + (n2 - 1) * s2 ** 2) / (n1 + n2 - 2) * (1 / n1 + 1 / n2)),
       "t2_welch": lambda m1, s1, n1, m2, s2, n2: (m1 - m2) / math.sqrt(s1 ** 2 / n1 + s2 ** 2 / n2),
       "pval_chi2": lambda x, df: pval("chi2", x, df), "pval_z": lambda z: pval("z", z, 0)}


def calc(expr, env=None):
    def ev(n):
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in OPS:
            l, r = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Pow) and abs(r) > 64:
                raise Err("指数过大")
            return OPS[type(n.op)](l, r)
        if isinstance(n, ast.UnaryOp) and type(n.op) in OPS:
            return OPS[type(n.op)](ev(n.operand))
        if isinstance(n, ast.Compare) and len(n.ops) == 1 and type(n.ops[0]) in OPS:
            return OPS[type(n.ops[0])](ev(n.left), ev(n.comparators[0]))
        if isinstance(n, ast.BoolOp):
            v = [ev(z) for z in n.values]
            return all(v) if isinstance(n.op, ast.And) else any(v)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in FUN:
            return FUN[n.func.id](*[ev(z) for z in n.args])
        if isinstance(n, ast.Name) and env and n.id in env:
            if env[n.id] is None:
                raise Err("非数字")
            return env[n.id]
        raise Err("算式只支持数字、四则、比较和 %s" % "/".join(FUN) + "")
    try:
        return ev(ast.parse(norm(expr).replace("^", "**").replace("×", "*").replace("÷", "/"), mode="eval").body)
    except (SyntaxError, ZeroDivisionError, ValueError, TypeError, OverflowError) as e:
        raise Err("算式无法计算 %r：%s" % (expr, e))


def cmd_eval(ws, a):
    for x in a.exprs:
        try:
            v = calc(x)
            print("%s = %s" % (x, v if isinstance(v, bool) else "%.6g" % v))
        except Err as e:
            print("%s → %s" % (x, e))


def expand(s):
    out = []
    for part in re.split(r"[,，;；]", norm(s)):
        m = re.match(r"\s*(\d+)\s*(?:-\s*(\d+))?\s*$", part)
        if not m:
            return []
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        if b - a > 60 or b < a:
            return []
        out += range(a, b + 1)
    return out


def split_sent(t):
    return [x.strip() for x in re.split(r"(?<=[。！？；])|(?<=[.!?])(?<!al\.)(?<!e\.g\.)(?<!i\.e\.)(?<!vs\.)(?<!Fig\.)\s+(?=[A-Z\[(])", t) if x and x.strip()]


def cite_scan(d):
    refs, start, inref = {}, None, False
    for x in d["pars"]:
        if re.search(r"^(references|bibliography|参考文献)", x["section"], re.I):
            inref = True
            start = start or x["p"]
            m = re.match(r"^\W*(\d{1,3})\s*[\].、)]", norm(x["text"]))
            if m:
                refs[int(m.group(1))] = x["text"]
        elif inref:
            inref = False
    used, sents = {}, []
    body = [x["text"] for x in d["pars"] if not start or x["p"] < start]
    sup = bool(refs) and not any(re.search(r"\[\d", t) for t in body)  # 上标编号抽取后粘在词尾
    for x in d["pars"]:
        if start and x["p"] >= start and re.search(r"^(references|bibliography|参考文献)", x["section"], re.I):
            continue
        for sent in split_sent(x["text"]):
            ids = []
            for m in re.finditer(r"\[(\d[\d,，;；\s\-–—]*)\]", sent):
                ids += expand(m.group(1))
            if sup and "|" not in sent:
                for m in re.finditer(r"(?:[a-z]{3}|[a-z]\)|[a-z]{2}[.,])(\d{1,3}(?:[,\-–]\d{1,3})*)(?![\w%])", sent):
                    got = expand(m.group(1))
                    ids += got if got and set(got) <= set(refs) else []
            ay = re.findall(r"(?!(?:January|February|March|April|May|June|July|August|September|October|November|December)\b)[A-Z][\w'’\-]+(?: et al\.?| (?:and|&) [A-Z][\w'’\-]+)?,? ?\(?(?:19|20)\d\d[a-z]?\b", sent)
            if ids or ay or re.search(r"[（(][^（）()]*(?:19|20)\d\d[a-z]?[）)]", sent):
                sents.append({"p": x["p"], "ids": ids, "ay": ay, "text": sent})
            for i in ids:
                used.setdefault(i, []).append(x["p"])
    return refs, used, sents


# ---------- 摘录核对 ----------
def key(t):
    """比对用：去空白，字母间的连字符也忽略（PDF 断词）。数字、负号、文字都不放宽。"""
    return re.sub(r"(?<=[A-Za-z])-(?=[A-Za-z])", "", squash(t)).replace("|", "").strip("\"'")


def index(d):
    if "_k" not in d:
        d["_k"] = [key(x["text"]) for x in d["pars"]]
        d["_full"], d["_st"], n = "".join(d["_k"]), [], 0
        for t in d["_k"]:
            d["_st"].append(n)
            n += len(t)
    return d


def loc(name, x):
    return "%s%s L%d%s%s" % (name, " p.%d" % x["page"] if x["page"] else "", x["p"], " §%s" % x["section"][:60] if x["section"] and not x["page"] else "", " [%s]" % x["label"] if x["label"] else "")


def locate(s, text):
    """返回 (全部片段都找到?, [定位], 最接近的一行)。用省略号连接的摘录逐段查。"""
    parts = [p for p in (key(z) for z in re.split(r"\[?…+\]?|\[?\.{3,}\]?", str(text))) if len(p) >= 4]
    if not parts:
        return None, [], ""
    locs, near = [], ""
    for k in parts:
        got = None
        for name, d in s["docs"].items():
            if d["role"] == "instruction":
                continue
            i = index(d)["_full"].find(k)
            if i >= 0:
                j = max(j for j, st in enumerate(d["_st"]) if st <= i)
                got = loc(name, d["pars"][j])
                break
        if not got:
            g = {k[i:i + 5] for i in range(max(1, len(k) - 4))}
            best = max(((sum(z in t for z in g) / len(g), name, i) for name, d in s["docs"].items() if d["role"] != "instruction"
                        for i, t in enumerate(index(d)["_k"])), default=(0, "", 0))
            if best[0] > .5:
                x = s["docs"][best[1]]["pars"][best[2]]
                near = "%s：%s" % (loc(best[1], x), x["text"][:200])
            return False, locs, near
        if got not in locs:
            locs.append(got)
    return True, locs, ""


QUOTE = re.compile(r"quot|excerpt|verbatim|original_text|snippet|摘录|原文|引文", re.I)
LOCK = re.compile(r"locat|locator|position|anchor|位置|定位", re.I)


def quotes(o, on=False):
    """条目里所有“摘录”性质的字符串；{file,text} 形式的嵌套也算。"""
    if isinstance(o, dict):
        for k, v in o.items():
            if k != "quote_check":
                yield from quotes(v, bool(QUOTE.search(k)) or (k == "text" and ("file" in o or "location" in o or on)))
    elif isinstance(o, list):
        for v in o:
            yield from quotes(v, on)
    elif on and isinstance(o, str) and len(key(o)) >= 4:
        yield o


def unpipe(o, on=False):
    """摘录里的“ | ”是排版时加的列分隔，不是原文，去掉。"""
    if isinstance(o, dict):
        for k, v in o.items():
            t = bool(QUOTE.search(k)) or (k == "text" and on)
            if isinstance(v, str) and t:
                o[k] = re.sub(r"\s*\|\s*", " ", v).strip()
            elif k != "quote_check":
                unpipe(v, t)
    elif isinstance(o, list):
        for i, v in enumerate(o):
            if isinstance(v, str) and on:
                o[i] = re.sub(r"\s*\|\s*", " ", v).strip()
            else:
                unpipe(v, on)


# ---------- 命令 ----------
def dump(ws, name, d, upto=None):
    """写成带 [页 行] 前缀的文本；长段折行，避免阅读工具截断。"""
    fn = os.path.join(ws.work, re.sub(r"[/\\]", "__", name) + ".txt")
    L = []
    for x in d["pars"][:upto]:
        t, pre = x["text"], "[%sL%d] " % ("p%d " % x["page"] if x["page"] else "", x["p"])
        while len(t) > 900:
            i = max(t.rfind(z, 300, 900) for z in (". ", "。", "; ", "；", " "))
            i = i + 1 if i > 0 else 900
            L.append(pre + t[:i])
            t = t[i:]
        L.append(pre + t)
    with open(fn, "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")
    return fn


def cmd_prep(ws, a):
    try:
        case = json.load(open(a.case, encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        case = {}
        print("! case.json 无法读取：%s" % e)
    base = os.path.dirname(os.path.abspath(a.case))
    s = {"case": case, "docs": {}, "missing": [], "lookups": (ws.s or {}).get("lookups", []), "t0": (ws.s or {}).get("t0") or time.time()}
    given = dict(z.split("=", 1) for z in a.text or [])
    todo, seen = [], set()
    for f in (case.get("input_files") or case.get("files") or []):
        p = f.get("path") or f.get("file") or f.get("name") if isinstance(f, dict) else f
        if isinstance(p, str):
            todo.append((p, f.get("sha256") if isinstance(f, dict) else None))
    for root, _, fs in os.walk(base):
        todo += [(os.path.join(root, f), None) for f in sorted(fs) if not f.startswith(".")]
    for p, want in todo:
        cand = [p, os.path.join(base, p.lstrip("/")), os.path.join(base, re.sub(r"^/?input/", "", p)), os.path.join(base, os.path.basename(p))]
        real = next((os.path.abspath(c) for c in cand if os.path.isfile(c)), None)
        if not real:
            s["missing"].append({"path": p, "reason": "file listed in case.json is not present"})
            continue
        if real in seen:
            continue
        seen.add(real)
        name = os.path.relpath(real, base)
        if want and sha(real) != want:
            s["missing"].append({"path": p, "reason": "sha256 differs from case.json; the actual file was audited"})
        role = "instruction" if name in ("task.md", "case.json", "capability_scope.json") else "source" if SRC.search(name) else "material"
        ext = given.get(name) or given.get(os.path.basename(name))
        pages, how = (open(ext, encoding="utf-8", errors="replace").read().split("\f"), "supplied text") if ext else extract(real)
        pars = paragraphs(pages, real.lower().endswith(".pdf"))
        s["docs"][name] = {"path": real, "sha256": sha(real), "method": how, "role": role, "pars": pars}
        if not pars:
            s["missing"].append({"path": p, "reason": "no text could be extracted (%s)" % how})
    if not any(d["role"] == "material" for d in s["docs"].values()):
        for d in s["docs"].values():
            d["role"] = "material" if d["role"] == "source" else d["role"]
    task = "".join(x["text"] for x in s["docs"].get("task.md", {}).get("pars", []))
    s["lang"] = "zh" if len(re.findall(r"[\u4e00-\u9fff]", task)) > 0.12 * max(1, len(task)) else "en"
    ws.s = s
    ws.save()
    os.makedirs(ws.out, exist_ok=True)
    print("== 已抽取的文本（[页 行] 前缀不是原文，摘录时去掉）")
    for name, d in s["docs"].items():
        if d["role"] == "instruction":
            continue
        n = sum(len(x["text"]) for x in d["pars"])
        if d["role"] == "source":
            print("  被引来源 %s  %d 字  抽取方式 %s" % (dump(ws, name, d), n, d["method"]))
            continue
        if d["path"].lower().endswith(".pdf"):
            d["tab"] = layout_pars(layout(d["path"]))
        print("  稿件 %s  %d 字  抽取方式 %s（全文由 next 分段给出，读完后才写成文件；中途查原文用 find）" % (name, n, d["method"]))
    for m in s["missing"]:
        print("  ! %s：%s" % (m["path"], m["reason"]))
    if any("no text" in m["reason"] for m in s["missing"]):
        print("  抽取失败时：换别的工具或 OCR 得到文本后运行 prep --text 文件名=文本路径（分页用换页符）。")
    C = hints(s)
    tab = {n: dict(d, pars=d["tab"]) for n, d in s["docs"].items() if d.get("tab")}
    if tab:
        have = {re.sub(r"\s", "", c["quote"]) for c in C}
        C += [c for c in hints({"docs": tab}) if re.sub(r"\s", "", c["quote"]) not in have]
    s["chunks"], s["pos"] = chunks(s, C), 0
    print("  稿件分 %d 段；表格按版面重排、%d 处数字疑点，都随所在段落给出。" % (len(s["chunks"]), len(C)))
    for name, d in s["docs"].items():
        if d["role"] == "material":
            refs, used, _ = cite_scan(d)
            if refs and used and len(refs) >= .7 * max(used):  # 参考文献表抽不全时不报，免得误导
                print("  %s 参考文献 %d 条；文内引用但表中没有：%s" % (name, len(refs), sorted(set(used) - set(refs)) or "无"))
    sh = os.path.join(ws.work, "a")
    q = lambda z: "'" + str(z).replace("'", "'\\''") + "'"
    with open(sh, "w", encoding="utf-8") as f:
        f.write("#!/bin/sh\nexec %s %s --case %s --out %s --work %s \"$@\"\n" % tuple(map(q, (sys.executable or "python3", os.path.abspath(__file__), os.path.abspath(a.case), os.path.abspath(ws.out), os.path.abspath(ws.work)))))
    os.chmod(sh, 0o755)
    print("\n== 之后的命令都用这个（路径已写好）：\n  %s next      取稿件下一段\n  %s build     合并 %s/part*.json 并核对" % (sh, sh, os.path.dirname(os.path.abspath(ws.work))))
    print("\n== output_contract（result.json 要有这些字段，外加 case_id）")
    print(json.dumps(case.get("output_contract"), ensure_ascii=False))
    if not os.path.exists(os.path.join(ws.out, "result.json")):
        write(ws, {}, False)
    ws.save()
    print("\n>> 现在运行 %s next 取第 1 段。读一段、写一段；一次读完全文再长篇推演会撑到回复上限，任务会被直接终止。" % sh)


def layout(path):
    """带表题的页按版面重排；没有可用工具就返回空。"""
    pages = []
    if shutil.which("pdftotext"):
        pages = run(["pdftotext", "-layout", "-enc", "UTF-8", path, "-"]).split("\f")
    else:
        try:
            import pypdf
            pages = [p.extract_text(extraction_mode="layout") or "" for p in pypdf.PdfReader(path).pages]
        except Exception:
            return ""
    out = ""
    for i, p in enumerate(pages, 1):
        if re.search(r"(?im)^\W{0,4}(table\s*\d|表\s*\d)", p):
            out += "===== page %d\n" % i + "\n".join(re.sub(r"(?<=\S) {2,}(?=\S)", " | ", x.strip()) for x in p.split("\n") if x.strip()) + "\n"
    return out


def layout_pars(text):
    """版面文本逐行成段，只供数字检查使用，不参与摘录核对。"""
    out, lab, pn = [], "", None
    for ln in text.split("\n"):
        m = re.match(r"===== page (\d+)", ln)
        if m:
            pn, lab = int(m.group(1)), ""
            continue
        m = TABLE.match(ln)
        lab = re.sub(r"\s+", " ", m.group(1)) if m else lab
        out.append({"p": "p%s" % pn, "page": pn, "section": "", "label": lab, "text": ln if out and out[-1]["page"] == pn else "[p%s]\n%s" % (pn, ln)})
    return out


def contract(s):
    oc = s["case"].get("output_contract")
    oc = oc if isinstance(oc, dict) else {k: {} for k in oc if isinstance(k, str)} if isinstance(oc, list) else {}
    if set(oc) & {"fields", "required", "properties"} and not any(isinstance(z, dict) and "type" in z for z in oc.values()):
        f = oc.get("properties") or oc.get("fields") or oc.get("required")
        oc = f if isinstance(f, dict) else {(k.get("name") if isinstance(k, dict) else k): (k if isinstance(k, dict) else {}) for k in f}
    out = {}
    for k, v in oc.items():
        v = v if isinstance(v, dict) else {"type": v if isinstance(v, str) else ""}
        val = v.get("value") or v.get("path")
        t = str(v.get("type", "")).lower()
        out[k] = {"type": "path" if t in ("path", "file") or (not t and isinstance(val, str) and re.search(r"\.\w{2,5}$", val)) else t, "value": val}
    return out


def item_id(x):
    return next((str(x[k]) for k in x if re.fullmatch(r"(?i)(\w*_)?id|编号", k) and isinstance(x[k], (str, int))), None) if isinstance(x, dict) else None


def merge(a, b):
    for k, v in b.items():
        if isinstance(v, list) and isinstance(a.get(k), list):
            pos = {item_id(x): i for i, x in enumerate(a[k]) if item_id(x)}
            for x in v:
                i = pos.get(item_id(x)) if item_id(x) else None
                if i is not None:
                    a[k][i] = x
                elif x not in a[k]:
                    a[k].append(x)
        elif isinstance(v, dict) and isinstance(a.get(k), dict):
            merge(a[k], v)
        else:
            a[k] = v
    return a


def parts(ws):
    d = os.path.dirname(os.path.abspath(ws.work))
    n = lambda f: [int(z) if z.isdigit() else z for z in re.split(r"(\d+)", f)]
    return [os.path.join(d, f) for f in sorted((f for f in os.listdir(d) if re.fullmatch(r"part.*\.json", f)), key=n)]


PART = 2600  # 每段约多少 token


def chunks(s, C):
    """把稿件切成小段：读一段写一段，单次回复就不会撑到上限。PDF 里含表格的页另按版面排好，单独成段。"""
    size = lambda t: sum(1 if ord(c) > 0x2e80 else .25 for c in t)

    def pack(xs, limit):
        out, buf, n, left = [], [], 0, sum(size(x["text"]) for x in xs)
        for x in xs:
            w = size(x["text"])
            if buf and n + w > limit and left > limit / 3:  # 剩得很少就并进这一段
                out.append(buf)
                buf, n = [], 0
            buf.append(x)
            n += w
            left -= w
        return out + [buf] if buf else out

    out = []
    for name, d in s["docs"].items():
        if d["role"] != "material":
            continue
        cut = next((i for i, x in enumerate(d["pars"]) if i > len(d["pars"]) / 3 and (re.match(r"(?i)\s*(references|bibliography|参考文献)\s*($|[\[\d:：])", x["text"].lstrip("# "))
                    or re.match(r"(?i)(references|bibliography|参考文献)", x["section"]))), len(d["pars"]))
        if len(d["pars"]) - cut < 12:  # 参考文献很短就一起给
            cut = len(d["pars"])
        tab, body = d.get("tab") or [], d["pars"][:cut]
        rows = squash(" ".join(t["text"].replace("|", "") for t in tab if t["text"].count(" | ") >= 2))
        if rows:  # PDF 正文里的表格行顺序是乱的，已有排好版的表格就不重复给
            tp, num_re = {t["page"] for t in tab}, r"\d+(?:[.,]\d+)?"
            have = set(re.findall(num_re, norm(" ".join(t["text"] for t in tab))))

            def dup(x):
                if x["page"] not in tp:
                    return False
                q, z = squash(x["text"]), re.findall(num_re, norm(x["text"]))
                if q in rows and (z or len(q) < 40):
                    return True
                return len(z) >= 6 and sum(v in have for v in z) >= .9 * len(z) and sum(map(len, z)) > .2 * len(q)

            body = [x for x in body if not dup(x)]
        part = [("正文", b) for b in pack(body, PART)]
        if tab:
            at = next((n for n, (_, b) in enumerate(part) if any(x["page"] == tab[0]["page"] for x in b)), len(part))
            part[at:at] = [("表格页（按版面排好，| 分列；其中夹带的正文后面还会给）", b) for b in pack(tab, PART * 1.3)]
        for kind, b in part:
            ls = {y["p"] for y in b}
            ints = {int(v) for v in re.findall(r"(?<![\d.,])\d{2,5}(?![\d,]*\.?\d)", norm(" ".join(y["text"] for y in d["pars"][:cut])))} - set(range(1950, 2031))
            out.append({"file": name, "kind": kind, "calc": recount(b, ints) if any(" | " in y["text"] for y in b) else [],
                        "text": "\n".join(y["text"] if isinstance(y["p"], str) else "[%sL%d] %s" % ("p%d " % y["page"] if y["page"] else "", y["p"], y["text"]) for y in b),
                        "hints": ["%s [%s] %s ｜ %s" % (c["label"] or c["p"], c["check"], c["msg"], c["quote"][:150].replace("\n", " ")) for c in C if c["file"] == name and c["p"] in ls]})
    return out


def ref_start(d):
    n = len(d["pars"])
    return next((i for i, x in enumerate(d["pars"]) if i > n / 3 and (re.match(r"(?i)\s*(references|bibliography|参考文献)\s*($|[\[\d:：])", x["text"].lstrip("# ")) or re.match(r"(?i)(references|bibliography|参考文献)", x["section"]))), n)


WORD = re.compile(r"[a-z]{5,}|[\u4e00-\u9fff]{2}")
COMMON = set("study studie resea analy effec resul using based among betwe assoc relat facto revie syste model metho evalu asses compa invis perfo devel appro diffe journ signi incre preva patie previ repor these their which there where other found shown".split())


def odd_refs(d, cap=5):
    """引用句与文献题目几乎没有共同实词的几对。只比字面，供人判断，不是结论。"""
    at = ref_start(d)
    txt = " ".join(x["text"] for x in d["pars"][at:])
    refs, pos, k = {}, 0, 1
    while True:  # 按 1、2、3… 顺序切开，断行和 DOI 里的数字不会误切
        m = re.compile(r"(?:^|(?<=[\s\]]))\[?%d(?:\]|\.|、)\s*(?=[A-Z\u4e00-\u9fff])" % k).search(txt, pos)
        if not m:
            break
        if k > 1:
            refs[k - 1] = txt[pos:m.start()]
        pos, k = m.end(), k + 1
    if k > 1:
        refs[k - 1] = txt[pos:pos + 400]
    if len(refs) < 8:
        return []
    stem = lambda t: {w[:5] for w in WORD.findall(t.lower())} - COMMON
    R = {i: stem(t[:320]) for i, t in refs.items()}
    df = {}
    for z in R.values():
        for w in z:
            df[w] = df.get(w, 0) + 1
    topic = {w for w, k in df.items() if k > max(3, .15 * len(R))}  # 全篇共有的主题词，只算半个共同点
    out = []
    for x in d["pars"][:at]:
        S = split_sent(x["text"])
        for j, t in enumerate(S):
            for m in re.finditer(r"\[(\d[\d,，;；\s\-–—]*)\]", t):
                ids = expand(m.group(1))
                ctx = stem((S[j - 1] if j else "") + " " + t)
                bad = [i for i in ids if i in R and len(R[i]) >= 4 and len(R[i] & ctx) < 2 and not (R[i] & ctx) - topic]
                if bad and len(ids) <= 3 and len(stem(t)) >= 4:
                    out += [(len(R[i] & ctx), len(ids) - len(bad), -len(stem(t)), x, t, i) for i in bad]
    out.sort(key=lambda z: z[:3])
    seen, L = set(), []
    for _, _, _, x, t, i in out:
        if i not in seen and len(L) < cap:
            seen.add(i)
            L.append("  [%sL%d] %s\n      ↔ [%d] %s" % ("p%d " % x["page"] if x["page"] else "", x["p"], re.sub(r"\s+", " ", t)[-220:], i, re.sub(r"\s+", " ", refs[i])[:190]))
    return L


STRONG = re.compile(r"(?i)\b(prov(?:e|es|ed|en)|demonstrat\w+|confirm\w*|caus(?:e|es|ed|al|ing)|lead(?:s|ing)? to|led to|due to|result(?:s|ed|ing)? in|responsible for|because of|impacts?|affect(?:s|ed)?|"
                    r"effective(?:ness)?|superior|outperform\w*|better than|lower than|higher than|improve[sd]?|most important|best|first|no previous|not been|all|any|always|only|"
                    r"no (?:significant )?(?:difference|correlation|effect|association)|not (?:statistically )?significant(?:ly)?|similar|equivalent|non-?inferior\w*|times (?:more|higher|as)|more likely|should be|recommend\w*|cost-effective)\b"
                    r"|证明|证实|导致|造成|引起|由于|归因|显著|优于|最重要|首次|尚无|所有|任何|唯一|均|没有差异|无差异|相当|倍|应当|应该|必须|建议|推荐")
DESIGN = re.compile(r"(?i)\b(random(?:i[sz]ed|ly|i[sz]ation)?|blind\w*|open-label|mask\w*|cross-sectional|retrospective|cohort|conveni\w+ sampl\w+|purposive\w*|recruit\w*|exclu(?:ded|sion)|inclusion criteria|"
                    r"dropp?ed? ?out|lost to|withdr\w+|follow-up|intention-to-treat|per-protocol|sample size|primary (?:outcome|endpoint)|margin|adjust(?:ed|ing) for|cross-validation|training set|test set|validation set|multiple (?:comparison|testing)|limitation\w*)\b"
                    r"|随机|盲法|抽样|便利|目的性|横断面|回顾性|纳入|排除|失访|随访|样本量|主要终点|界值|调整了|交叉验证|训练集|验证集|局限|编码")


def worksheet(s):
    """跨段补查用的对照单：摘要与结论里口气重的句子、设计事实、效应方向。只摘原句，不下判断。"""
    out = []
    for name, d in s["docs"].items():
        if d["role"] != "material":
            continue
        n = len(d["pars"])
        end = ref_start(d)
        S = [(i, x, t) for i, x in enumerate(d["pars"][:end]) if x["text"].count("|") < 2 for t in split_sent(x["text"]) if 30 < len(t) or re.search(r"[\u4e00-\u9fff]{12}", t)]

        def pick(rx, cap, ok):
            z = sorted(((len(set(m.group(0).lower() for m in rx.finditer(t))) + ok(i, x), -k, i, x, t) for k, (i, x, t) in enumerate(S) if rx.search(t) and ok(i, x) >= 0), key=lambda q: q[:2], reverse=True)[:cap]
            return ["  [%sL%d] %s" % ("p%d " % x["page"] if x["page"] else "", x["p"], re.sub(r"\s+", " ", t)[:260]) for _, _, i, x, t in sorted(z, key=lambda q: q[2])]

        a = pick(STRONG, 16, lambda i, x: 2 if i < end * .08 or i > end * .86 or re.search(r"(?i)abstract|conclusion|摘要|结论", x["section"]) else 1 if i > end * .6 else 0)
        b = pick(DESIGN, 9, lambda i, x: 0)
        out += (["== %s：口气重的主张（原句）" % name] + a if a else []) + (["== 设计与局限（原句）"] + b if b else [])
        o = [] if any(z["role"] == "source" for z in s["docs"].values()) else odd_refs(d)
        if o:
            out += ["== 引用句与文献题目字面上最不搭的几对（只比字面，多数可能没问题）。只看这几对：题目讲的明显是另一个对象或主题的，合并写成一条，判“无法判定”或“部分支持”；看不准就跳过。其余参考文献不看，在“未检查”里写一句"] + o
        g = {"大于 1 且显著": [], "小于 1 且显著": [], "不显著": []}
        for x in d.get("tab") or d["pars"]:
            c = [z.strip() for z in norm(x["text"]).split("|")]
            for m in TRI.finditer(" ".join(c)) if len(c) > 2 else []:
                e, lo, hi = (num(m.group(i)) for i in (1, 2, 3))
                if None not in (e, lo, hi) and 0 < lo < hi and lo <= e <= hi and e < 100 and (RATIO.search(" ".join(y["text"][:300] for y in (d.get("tab") or d["pars"]) if y["label"] == x["label"]))):
                    g["大于 1 且显著" if lo > 1 else "小于 1 且显著" if hi < 1 else "不显著"].append("%s %g" % (c[0][:26], e))
        ns, seen = [], set()
        for x in d.get("tab") or []:
            c = [z.strip() for z in norm(x["text"]).split("|")]
            m = re.fullmatch(r"(?:p\s*=\s*)?(0?\.\d{2,4})", c[-1]) if len(c) > 2 else None
            if m and float(m.group(1)) >= .05 and re.search(r"[A-Za-z\u4e00-\u9fff]{3}", c[0]) and c[0] not in seen:
                seen.add(c[0])
                ns.append("%s p=%s" % (c[0][:40], m.group(1)))
        if ns:
            out += ["== 表里 p≥0.05 的行（正文若把好处归因于这些行，或把它们说成“相同”，就是问题）", "  " + "；".join(ns[:24])]
        if any(g.values()):
            out += ["== 比值类效应的方向（程序按区间是否含 1 分组；同名两行多为调整前后）"] + ["  %s：%s" % (k, "；".join(v[:16])) for k, v in g.items() if v]
    return out


ASK = """对着上面的原句逐问过，每问只想一次。**逐问留下答案**：在 part 文件里加一个键 "_q"，如 {"1": "F21", "2": "F22", "3": "没有：未作因果表述", …}，写条目编号或一句理由（只供自查，不进结果）：
  1 谁的数据：抽样、招募或排除方式会不会让结果偏高偏低；结论说的人群、材料、区间是不是比数据宽。
  2 怎么量的：有没有设盲；主观指标、不同测量方式、随访长短会不会影响结论；作者说了没有。
  3 因果方向：横断面或观察性数据有没有写成“导致、影响、更易患”；反过来说得通吗。
  4 支撑它的那项结果显著吗：把好处归因于某一项时，查那一项的 p 或区间；调整后还显著吗。
  5 “不显著”有没有被当成“相同、无影响、可比”；差了几个百分点、样本够不够，只能说没有发现差异。
  6 方向反常的效应（与引言、常识或同表其他行相反）正文报告了吗、解释了吗。
  7 比值比有没有写成“几倍可能”；结局常见时两者差很多。
  8 “首次、尚无、所有、任何、最”这类话：稿内有没有反例，有没有引用。
  9 与别人的数字比较：数据集、人群、方法相同吗。
 10 规范：伦理机构与编号、资助、利益冲突、数据可得性，含糊或缺失就是规范问题，不算通过。
 11 检验了多少个结局、分域或亚组，有没有校正或说明；只有个别项显著时，结论是不是只靠它们。
 12 分组基线有没有明显不平衡，正文怎么说的；样本量按所写的假设算得出来吗。"""


def clash(s, res):
    """同一行原文既有“支持/通过”又有其他判定的条目，提醒收口时统一口径。"""
    good, bad = {}, {}
    for v in res.values():
        for x in v if isinstance(v, list) else []:
            if isinstance(x, dict) and x.get("quote_check"):
                w = " ".join(str(z) for z in x.values() if isinstance(z, str) and len(z) < 30).lower()
                ok = bool(re.search(r"(?<!un)(?<!not )\bsupported\b|no_issue|(?<!不)(?<!部分)支持", w)) and not re.search(r"partial|unsupported|不支持|部分支持", w)
                for l in x["quote_check"]["found_at"][:1]:
                    (good if ok else bad).setdefault(l, []).append(item_id(x))
    return ["%s 与 %s（%s）" % ("、".join(map(str, good[l])), "、".join(map(str, bad[l])), l) for l in good if l in bad]


def cmd_next(ws, a):
    s = ws.need()
    ps, k, ch = parts(ws), s.get("pos", 0), s["chunks"]
    if time.time() - s["t0"] > 420:
        print("（已用 %d 秒。后面只写重要的，每条依据一两句；到 700 秒就直接收口。）" % (time.time() - s["t0"]))
    if ps:
        a.parts = ps
        cmd_build(ws, a, k >= len(ch))
        s = ws.s
    d = os.path.dirname(os.path.abspath(ws.work))
    if k and k <= len(ch) and not os.path.exists("%s/part%d.json" % (d, k)):
        print("先把第 %d 段的问题写进 %s/part%d.json 再取下一段（确实没有就写 {}）。读一段写一段，才不会在一次长思考里撑到回复上限、丢掉全部结果。" % (k, d, k))
        return
    if k < len(ch):
        c = ch[k]
        print("== 第 %d/%d 段  %s  %s\n%s" % (k + 1, len(ch), c["file"], c["kind"], c["text"]))
        if c.get("calc"):
            print("\n== 程序已复算（对得上的不必再算；没列出的均值加权、标准差等只在明显离谱时才写）\n  " + "\n  ".join(c["calc"]))
        if c["hints"]:
            print("\n== 本段数字疑点（线索，自己核对后再写）\n  " + "\n  ".join(c["hints"]))
        print("\n>> 现在：六类问题（事实、引用、方法、统计、论证、规范）逐类看本段，大小问题都写进 %s/part%d.json，每条写全；同一次回复里接着运行 next。"
              "想清一条写一条；同一个疑点最多推算一次，推不出就写成待核对；要算的交给脚本。严重度别压低：被摘要、正文或结论用到的数字错了、显著性说反了，至少第二档。" % (d, k + 1))
        if k + 1 == len(ch):
            for name, x in s["docs"].items():
                if x["role"] == "material":
                    src = any(z["role"] == "source" for z in s["docs"].values())
                    print(("   参考文献列表和全文在 %s，供 grep。" if src else "   正文全文在 %s，供 grep。没有提供来源全文，参考文献由程序在下一步挑出可疑的几条，不要自己去翻。") % dump(ws, name, x, None if src else ref_start(x)))
        s["pos"] = k + 1
        ws.save()
    elif k == len(ch):
        res = json.load(open(os.path.join(ws.out, "result.json"), encoding="utf-8"))
        print("== 稿件已读完。已记录的条目（不用重抄）")
        for v in res.values():
            for x in v if isinstance(v, list) else []:
                if isinstance(x, dict) and list(quotes(x)):
                    print("  %s %s" % (item_id(x), " ".join(str(next((x[f] for f in x if re.search(p, f)), ""))[:80] for p in ("(?i)severity|严重", "(?i)loc|位置", "(?i)claim|basis|主张|依据"))))
        print("\n" + "\n".join(worksheet(s)))
        print("\n>> 第一步，跨段补查。" + ASK)
        print("再看一眼摘要↔结果↔结论、正文↔表格，并补几条“查过、没问题”的重要主张。只写新增的，最多 %d 条，放进 %s/part%d.json，然后运行 next。已记录的不要重新推演；已有条目讲过的写它的编号，不要另立一条。" % (5 if time.time() - s["t0"] > 480 else 12, d, k + 1))
        s["pos"] = k + 1
        ws.save()
    else:
        if not os.path.exists("%s/part%d.json" % (d, k)):
            print("先把跨段补查的结果写进 %s/part%d.json（没有就写 {}）。" % (d, k))
            return
        if not s.get("asked") and not s.get("nagged"):
            s["nagged"] = True
            ws.save()
            print("part%d.json 里还没有 \"_q\"。上一步的 12 个问题没有逐问作答，漏掉的多是方法和论证问题：把答案和由此发现的新条目补进去，再运行一次 next。" % k)
            return
        c = clash(s, json.load(open(os.path.join(ws.out, "result.json"), encoding="utf-8")))
        if c:
            print("== 这些条目摘的是同一行，判定却不同；确认不矛盾，矛盾就用相同编号改写：\n  " + "\n  ".join(c[:8]))
        print(">> 第二步，收口：只写这些还没有内容的契约字段，放进 %s/part%d.json，然后运行 build：\n  %s" % (d, k + 1, "\n  ".join(s.get("todo") or ["（没有，直接 build）"])))


def cmd_build(ws, a, talk=True):
    s, res = ws.need(), {}
    for p in a.parts or parts(ws):
        try:
            d = json.loads(open(p, encoding="utf-8-sig").read())
        except (OSError, ValueError) as e:
            print("! %s 读不出来（%s）；其余部分照常合并，改好后重跑" % (p, e))
            continue
        if isinstance(d, list):
            k = next((k for k, v in contract(s).items() if v["type"] in ("list", "array")), "findings")
            d = {k: d}
        merge(res, d)
    for k in [k for k in res if k.startswith("_")]:
        s["asked"] = res.pop(k)
    write(ws, res, talk)


def write(ws, res, talk):
    s, oc = ws.s, contract(ws.s)
    todo, checked, bad, noloc = [], 0, [], 0
    for k, v in res.items():
        if isinstance(v, list):
            res[k] = [x for x in v if not (isinstance(x, dict) and x.get("drop") is True)]
    res = dict({"case_id": s["case"].get("case_id")}, **{k: v for k, v in res.items() if k != "case_id"})
    for lst in [v for v in res.values() if isinstance(v, list)]:
        for x in lst:
            if not isinstance(x, dict):
                continue
            unpipe(x)
            qs = list(quotes(x))
            r = [(q,) + locate(s, q) for q in qs]
            r = [z for z in r if z[1] is not None]
            if not r:
                continue
            checked += len(r)
            miss = [z for z in r if not z[1]]
            L = list(dict.fromkeys(l for z in r for l in z[2]))
            x["quote_check"] = {"verbatim": not miss, "found_at": L}
            if miss:
                x["quote_check"]["not_found"] = [z[0][:160] for z in miss]
                bad += [(item_id(x), z[0], z[3]) for z in miss]
            for k in x:  # 任务要了位置字段而条目留空时，用程序定位补上
                if LOCK.search(k) and not x[k] and L:
                    x[k] = "; ".join(L)
    for k, v in oc.items():
        if v["type"] == "path":
            fn = str(res.get(k) or v["value"] or k + ".md")
            fn = re.sub(r"^.*?/app/output/", "", fn).lstrip("/")
            if ".." in fn.split("/") or fn == "result.json":
                fn = re.sub(r"\W+", "_", k) + ".md"
            p, res[k] = os.path.join(ws.out, fn), fn
            mine = s.setdefault("made", {}).get(fn)
            if os.path.splitext(fn)[1].lower() in (".md", ".txt", ""):
                if not os.path.exists(p) or sha(p) == mine:  # 模型自己写的报告不覆盖
                    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
                    s["made"][fn] = None
                    v["render"] = p
            elif not os.path.exists(p):
                todo.append("契约字段 %s 要求文件 %s，请自行生成" % (k, fn))
        elif res.get(k) in (None, "", [], {}):
            todo.append("契约字段 %s（%s）还没有内容" % (k, v["type"] or "?"))
            res.setdefault(k, {"list": [], "array": [], "object": {}, "dict": {}}.get(v["type"], ""))
        elif (v["type"] in ("list", "array") and not isinstance(res[k], list)) or (v["type"] in ("object", "dict") and not isinstance(res[k], dict)) or (v["type"] in ("string", "str") and not isinstance(res[k], str)):
            todo.append("契约字段 %s 应为 %s" % (k, v["type"]))
    items = [x for v in res.values() if isinstance(v, list) for x in v if isinstance(x, dict) and list(quotes(x))]
    open_ids = [item_id(x) for x in items if re.search(r"(?i)undetermin|needs?[_ -]?review|unverif|cannot|无法判定|待复核|待核对", " ".join(str(v) for v in x.values() if isinstance(v, str) and len(v) < 40))]
    unread = ["segment %d of %d" % (i + 1, len(s.get("chunks", []))) for i in range(s.get("pos", 0), len(s.get("chunks", [])))]
    for k, v in oc.items():  # 汇总字段先按已有条目代填，中途停下也不缺；模型写了就以模型的为准
        if items and res.get(k) in ("", [], {}, None) and v["type"] != "path":
            if v["type"] in ("object", "dict"):
                res[k] = {"status": "partial", "items": len(items), "needs_review": open_ids} if re.search(r"(?i)status|state|结论|状态", k) else {"sources_used": [n for n, d in s["docs"].items() if d["role"] != "instruction"], "not_checked": unread, "needs_review": open_ids}
                res[k]["note"] = "filled by the script from the recorded items"
            elif re.search(r"(?i)facet|answer|checklist|dimension|检查项|作答", k) and any(re.search(r"(?i)facet|dimension|检查项", q) for x in items for q in x):
                by = {}
                for x in items:
                    q = next((q for q in x if re.search(r"(?i)facet|dimension|检查项", q)), None)
                    if q:
                        by.setdefault((q, str(x[q])), []).append(item_id(x))
                res[k] = [{q: f, "answer": "%d item(s) recorded; see the listed findings (filled by the script)" % len(i), "finding_ids": i} for (q, f), i in sorted(by.items())]
            elif re.search(r"(?i)review|open|复核", k):
                res[k] = [{"item": i, "note": "marked undetermined in the findings"} for i in open_ids]
            elif k == "status":
                res[k] = "partial"
    s["todo"] = todo
    if "status" not in oc:
        res["status"] = "partial" if todo else res.get("status") or "complete"
    res["verification"] = {"method": "excerpts matched against the extracted input text by script; whitespace, quote marks and word-break hyphens ignored",
                           "excerpts_checked": checked, "excerpts_not_verbatim": [{"item": i, "excerpt": q[:160]} for i, q, _ in bad],
                           "sources": [{"file": n, "sha256": d["sha256"], "text_extraction": d["method"]} for n, d in s["docs"].items() if d["role"] != "instruction"],
                           "input_problems": s["missing"], "online_lookups": s["lookups"], "open_gaps": todo, "generated_at": now()}
    for k, v in oc.items():
        if v.get("render"):
            open(v["render"], "w", encoding="utf-8").write(render(res, oc, s))
            s["made"][res[k]] = sha(v["render"])
    tmp = os.path.join(ws.out, ".result.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    os.replace(tmp, os.path.join(ws.out, "result.json"))
    for d in s["docs"].values():
        for k in ("_k", "_full", "_st"):
            d.pop(k, None)
    ws.save()
    if talk:
        n = {k: len(v) for k, v in res.items() if isinstance(v, list)}
        print("已写 result.json（%d KB）；各清单条数 %s；摘录 %d 段，逐字找到 %d 段。" % (os.path.getsize(os.path.join(ws.out, "result.json")) // 1024, n, checked, checked - len(bad)))
        for i, q, near in bad[:12]:
            print("  摘录对不上 %s：%r%s" % (i, q[:110], "\n      最接近 " + near if near else ""))
        for t in todo:
            print("  待补：" + t)
        print("用时 %d 秒（自 prep 起）。%s" % (time.time() - s["t0"], "交付已完整。" if not todo and not bad else "对不上的摘录已在条目里标注；有时间就改正，没有也可以结束。" if not todo else ""))


RANK = [r"critical|致命|关键", r"major|high|严重|重大|高", r"moderate|medium|中", r"minor|low|轻|低|小"]


def overview(res, zh):
    """报告开头的汇总：按严重度排的问题表，再列查过没问题的。"""
    get = lambda x, rx: next((str(x[k]) for k in x if re.search(rx, k, re.I) and isinstance(x[k], (str, int)) and str(x[k]).strip()), "")
    cut = lambda t, n: (lambda z: z if len(z) <= n else z[:n].rsplit(" ", 1)[0] + "…")(re.sub(r"\s+", " ", t).replace("|", "/"))
    bad, good = [], []
    for v in res.values():
        for x in v if isinstance(v, list) else []:
            if isinstance(x, dict) and x.get("quote_check"):
                sev, ver, typ = get(x, r"severity|严重"), get(x, r"verdict|judg|判定"), get(x, r"^type$|issue_type|finding_type|类型") or get(x, r"category|类别|facet")
                r = next((i for i, z in enumerate(RANK) if re.search(z, sev, re.I)), 4)
                ok = re.search(r"(?i)^(supported|支持|pass|no_issue|ok)$", ver.strip()) or re.search(r"(?i)no_issue", typ)
                (good if ok else bad).append((r, item_id(x) or "-", sev, " · ".join(z for z in (typ, ver) if z), get(x, r"locat|位置"), get(x, r"claim|主张|title|summary|issue$|basis|依据"), get(x, r"revis|suggest|fix|recommend|修改|建议|改法")))
    if not bad:
        return []
    bad.sort(key=lambda z: z[0])
    H = ("编号", "严重度", "判定", "位置", "涉及的主张", "怎么改") if zh else ("ID", "Severity", "Verdict", "Location", "Claim at issue", "Revision")
    L = ["## " + ("问题汇总" if zh else "Overview"), "", ("共 %d 条问题%s。每类内按严重度排列，详情见后文同编号条目。" if zh else "%d problems%s. Sorted by severity within each group; details follow under the same IDs.") % (len(bad), (("，另有 %d 条查过没有问题" if zh else "; %d further claims were checked and hold") % len(good)) if good else ""), ""]
    G = [("建议", "Suggestions", r"suggest|建议|recommendation"), ("规范问题", "Norm problems", r"norm|规范|ethic|report(ing)?_"), ("证据不足", "Insufficient evidence", r"insuffic|evidence|不足|undetermin|无法|overreach|limitation|argument|method|论证|方法"), ("事实与数字错误", "Factual errors", r"")]
    box = [[] for _ in G]
    for z in bad:
        box[next(i for i, q in enumerate(G) if re.search(q[2], z[3], re.I))].append(z)
    for q, zs in list(zip(G, box))[::-1]:
        if zs:
            L += ["### " + q[0 if zh else 1], "", "| " + " | ".join(H) + " |", "|" + "-|" * 6] + ["| %s | %s | %s | %s | %s | %s |" % (i, a, b, cut(c, 80), cut(d, 220), cut(e, 280)) for _, i, a, b, c, d, e in zs] + [""]
    if good:
        L += ["**" + ("查过、没有问题" if zh else "Checked, no problem") + "**", ""] + ["- %s: %s" % (z[1], cut(z[5], 150)) for z in good] + [""]
    return L


def render(res, oc, s):
    """把 result.json 的内容排成可读报告；字段名沿用任务契约。"""
    zh = s["lang"] == "zh"
    L = ["# " + ("引用与事实核验报告" if zh else "Citation and fact audit report"), "", "case_id: %s" % res.get("case_id"), ""]

    def flat(v):
        if isinstance(v, dict):
            return "; ".join("%s: %s" % (k, flat(z)) for k, z in v.items() if z not in (None, "", [], {}))
        return " / ".join(flat(z) for z in v) if isinstance(v, list) else str(v)

    L += overview(res, zh)
    for k, v in res.items():
        if k in ("case_id", "verification") or oc.get(k, {}).get("type") == "path" or v in (None, "", [], {}):
            continue
        L += ["## " + k, ""]
        if isinstance(v, list):
            for x in v:
                if isinstance(x, dict):
                    i = item_id(x)
                    if len(x) > 4:
                        L += ["### " + (i or "-"), ""] + ["- **%s**: %s" % (q, flat(z)) for q, z in x.items() if z not in (None, "", [], {}) and str(z) != i and q != "quote_check"]
                        qc = x.get("quote_check")
                        if qc:
                            L.append("- **%s**: %s" % ("摘录核对" if zh else "excerpt check", "; ".join(qc["found_at"]) + ("" if qc["verbatim"] else (" ｜ 未能逐字找到，需人工核对" if zh else " | not verbatim, check by hand"))))
                        L.append("")
                    else:
                        L.append("- " + flat({q: z for q, z in x.items() if q != "quote_check"}))
                else:
                    L.append("- " + str(x))
            L.append("")
        elif isinstance(v, dict):
            L += ["- **%s**: %s" % (q, flat(z)) for q, z in v.items()] + [""]
        else:
            L += [str(v), ""]
    ver = res["verification"]
    L += ["## " + ("程序核对" if zh else "Verification"), "", ("摘录 %d 段，未能逐字找到 %d 段。" if zh else "%d excerpts checked, %d not verbatim.") % (ver["excerpts_checked"], len(ver["excerpts_not_verbatim"]))]
    L += ["- %s (sha256 %s…, %s)" % (z["file"], z["sha256"][:12], z["text_extraction"]) for z in ver["sources"]] + ["- %s: %s" % (z["path"], z["reason"]) for z in ver["input_problems"]]
    return "\n".join(L) + "\n"


def cmd_find(ws, a):
    for t in a.texts:
        ok, L, near = locate(ws.need(), t)
        print("%s → %s" % (t[:80], "; ".join(L) if ok else "找不到。最接近 " + near if near else "找不到"))


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cmd_lookup(ws, a):
    s = ws.need()
    doi = DOI.search(a.doi)
    if not doi:
        raise Err("不是有效的 DOI")
    doi = doi.group(0).rstrip(".")
    rec = {"doi": doi, "url": "https://api.crossref.org/works/" + urllib.parse.quote(doi), "accessed": now()}
    try:
        req = urllib.request.Request(rec["url"], headers={"User-Agent": "citation-check-skill"})
        m = json.load(urllib.request.urlopen(req, timeout=12))["message"]
        snap = {k: m.get(k) for k in ("DOI", "title", "container-title", "type", "publisher", "issued", "published-online",
                                      "updated-by", "update-to", "relation", "abstract", "volume", "page")}
        snap["authors"] = ["%s %s" % (z.get("given", ""), z.get("family", z.get("name", ""))) for z in m.get("author", [])[:8]]
        if snap["abstract"]:
            snap["abstract"] = strip_tags(snap["abstract"]).strip()
        name = "lookup/" + re.sub(r"\W+", "_", doi) + ".json"
        path = os.path.join(ws.out, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, indent=1)
        pages, how = extract(path)
        s["docs"][name] = {"path": os.path.abspath(path), "sha256": sha(path), "method": how, "role": "lookup", "pars": paragraphs(pages, False)}
        rec.update(ok=True, file=name)
        print(json.dumps(snap, ensure_ascii=False, indent=1)[:3500])
        print("快照：%s（可以摘录引用）。没有 updated-by 只说明 Crossref 未登记更正或撤稿。" % name)
    except urllib.error.HTTPError as e:
        rec.update(ok=False, error="HTTP %d" % e.code)
        print("查询失败：HTTP %d%s" % (e.code, "（Crossref 无此 DOI；也可能登记在其他机构，需人工确认）" if e.code == 404 else ""))
    except Exception as e:
        rec.update(ok=False, error=type(e).__name__)
        print("联网失败（%s）。相关条目判“无法判定”，不要凭记忆补写出版或撤稿状态。" % type(e).__name__)
    s["lookups"].append(rec)
    ws.save()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--case", default=os.environ.get("AUDIT_CASE", "/input/case.json"))
    ap.add_argument("--out", default=os.environ.get("AUDIT_OUT", "/app/output"))
    ap.add_argument("--work", default=os.environ.get("AUDIT_WORK", "/app/work/audit"))
    sp = ap.add_subparsers(dest="cmd", required=True)
    q = sp.add_parser("prep"); q.add_argument("--text", action="append")
    sp.add_parser("next")
    q = sp.add_parser("build"); q.add_argument("parts", nargs="*")
    q = sp.add_parser("find"); q.add_argument("texts", nargs="+")
    q = sp.add_parser("eval"); q.add_argument("exprs", nargs="+")
    q = sp.add_parser("lookup"); q.add_argument("doi")
    a = ap.parse_args(argv)
    try:
        return globals()["cmd_" + a.cmd](WS(a), a) or 0
    except Err as e:
        print("错误：%s" % e)
        return 2


if __name__ == "__main__":
    for st in (sys.stdout, sys.stderr):
        if hasattr(st, "reconfigure"):
            st.reconfigure(encoding="utf-8")
    sys.exit(main())
