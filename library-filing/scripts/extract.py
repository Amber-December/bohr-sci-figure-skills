"""读文件、找元数据候选。每个候选值都带出处（页、行、段或内嵌字段）；这里不做最终判断。
只用标准库即可处理 txt/md/csv/json/html/docx/xlsx/pptx；PDF 依次尝试 pymupdf、pypdf、pdftotext；图像页可选用 tesseract。"""
import html, io, json, os, re, shutil, subprocess, tempfile, unicodedata, zipfile

nfc = lambda s: unicodedata.normalize("NFC", str(s))
def squash(s):
    """比较用：全半角、大小写、空白、标点和重音都不计。"""
    s = unicodedata.normalize("NFKD", str(s or "")).lower()
    return re.sub(r"[\W_]+", "", "".join(c for c in s if not unicodedata.combining(c)))
clean = lambda s: re.sub(r"\s+", " ", re.sub(r"[\x00-\x08\x0b-\x1f\u200b\ufeff]", "", nfc(s))).strip()
HAN = re.compile(r"[\u4e00-\u9fff]")

# ------------------------------------------------------------ 读取
def sniff(b, name):
    ext = os.path.splitext(name)[1].lower().lstrip(".")
    if not b: return "empty"
    if b[:1024].lstrip()[:5] == b"%PDF-": return "pdf"
    if b[:4] == b"PK\x03\x04":
        try: n = set(zipfile.ZipFile(io.BytesIO(b)).namelist())
        except Exception: return "damaged-zip"
        for k, v in (("word/document.xml", "docx"), ("xl/workbook.xml", "xlsx"), ("ppt/presentation.xml", "pptx")):
            if k in n: return v
        return "zip"
    if b[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1": return "ole"
    for m, k in ((b"\x89PNG", "image"), (b"\xff\xd8\xff", "image"), (b"GIF8", "image"), (b"II*\0", "image"), (b"MM\0*", "image"), (b"\x1f\x8b", "gzip")):
        if b.startswith(m): return k
    if decode(b)[0] is None: return "binary"
    if re.match(rb"\s*(<!doctype html|<html)", b[:300], re.I): return "html"
    return ext if ext in ("md", "csv", "tsv", "json", "bib", "ris", "tex", "xml", "yaml", "yml") else "text"
def decode(b):
    if b[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try: return b.decode("utf-16"), "utf-16"
        except UnicodeDecodeError: pass
    if b"\0" in b[:4000]: return None, None
    for e in ("utf-8-sig", "gb18030", "latin-1"):
        try: t = b.decode(e)
        except UnicodeDecodeError: continue
        if e == "latin-1" and sum(c.isprintable() or c in "\r\n\t" for c in t[:4000]) < .95 * len(t[:4000]): return None, None
        return t, e.replace("-sig", "")
    return None, None
def xml_text(x): return clean(html.unescape(re.sub(r"<[^>]+>", "", x)))
def read_docx(b):
    z = zipfile.ZipFile(io.BytesIO(b)); x = z.read("word/document.xml").decode("utf-8", "replace"); L = []
    for i, p in enumerate(re.findall(r"<w:p[ >].*?</w:p>", x, re.S), 1):
        t = xml_text(re.sub(r"<w:(tab|br)/>", " ", "".join(re.findall(r"<w:t[ >].*?</w:t>|<w:tab/>|<w:br/>", p, re.S))))
        if t: L.append(["para%d" % i, t])
    return L, core(z)
def core(z):
    try: c = z.read("docProps/core.xml").decode("utf-8", "replace")
    except KeyError: return {}
    g = lambda k: (re.findall(r"<%s[^>]*>(.*?)</%s>" % (k, k), c, re.S) or [""])[0]
    return {k: xml_text(v) for k, v in dict(title=g("dc:title"), author=g("dc:creator"), subject=g("dc:subject"), keywords=g("cp:keywords")).items() if v}
def read_xlsx(b):
    z = zipfile.ZipFile(io.BytesIO(b)); n = z.namelist(); S = []
    if "xl/sharedStrings.xml" in n: S = [xml_text(x) for x in re.findall(r"<si>(.*?)</si>", z.read("xl/sharedStrings.xml").decode("utf-8", "replace"), re.S)]
    names = re.findall(r"<sheet [^>]*name=\"([^\"]*)\"", z.read("xl/workbook.xml").decode("utf-8", "replace")); L = []
    for i, s in enumerate(sorted((x for x in n if re.match(r"xl/worksheets/sheet\d+\.xml", x)), key=lambda x: int(re.findall(r"\d+", x)[0]))):
        for r, row in enumerate(re.findall(r"<row[ >].*?</row>", z.read(s).decode("utf-8", "replace"), re.S)[:5000], 1):
            c = []
            for a, v in re.findall(r"<c ([^>]*?)>(.*?)</c>", row, re.S):
                q = (re.findall(r"<v>(.*?)</v>", v, re.S) or [None])[0]
                c.append(S[int(q)] if q is not None and 't="s"' in a and int(q) < len(S) else html.unescape(q) if q is not None else xml_text(v))
            if any(c): L.append(["%s!row%d" % (html.unescape(names[i]) if i < len(names) else "sheet%d" % (i + 1), r), "\t".join(c)])
    return L, core(z)
def read_pptx(b):
    z = zipfile.ZipFile(io.BytesIO(b)); L = []
    for s in sorted((x for x in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml", x)), key=lambda x: int(re.findall(r"\d+", x)[0])):
        for i, p in enumerate(re.findall(r"<a:p>.*?</a:p>", z.read(s).decode("utf-8", "replace"), re.S), 1):
            t = xml_text("".join(re.findall(r"<a:t>.*?</a:t>", p, re.S)))
            if t: L.append(["slide%s:%d" % (re.findall(r"\d+", s)[0], i), t])
    return L, core(z)
def ocr(png):
    if not shutil.which("tesseract"): return []
    try:
        langs = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=20).stdout.split()
        r = subprocess.run(["tesseract", "stdin", "stdout", "-l", "+".join([x for x in ("eng", "chi_sim") if x in langs] or ["eng"])], input=png, capture_output=True, timeout=60)
        return [clean(x) for x in r.stdout.decode("utf-8", "replace").splitlines() if clean(x)]
    except Exception: return []
def read_pdf(b, maxpages=40):
    """返回 行、内嵌元数据、最大字号的标题行、状态、页数"""
    whole = b"%%EOF" in b[-2048:]
    try: import pymupdf as M
    except ImportError:
        try: import fitz as M
        except ImportError: M = None
    if M:
        try: M.TOOLS.mupdf_display_errors(False)
        except Exception: pass
        try: d = M.open(stream=b, filetype="pdf")
        except Exception: d = None
        if d is not None:
            if d.needs_pass and not d.authenticate(""): return [], {}, [], "locked", 0
            L, big, n = [], [], d.page_count; imgs = 0
            for i in range(min(n, maxpages)):
                try: D = d[i].get_text("dict")
                except Exception: continue
                k = 0; S = []
                for bl in D["blocks"]:
                    if bl["type"] == 1: imgs += 1
                    for ln in bl.get("lines", []):
                        t = clean("".join(s["text"] for s in ln["spans"]))
                        if t: k += 1; S.append((max(s["size"] for s in ln["spans"] if s["text"].strip()), k, t)); L.append(["p%d:%d" % (i + 1, k), t])
                if i == 0 and S: big = S
            m = {k: clean(v) for k, v in (d.metadata or {}).items() if k in ("title", "author", "subject", "keywords") and v}
            if L: return L, m, big, "ok" if whole else "damaged", n
            if n and whole:
                o = []
                for i in range(min(n, 3)):
                    try: o += [["p%d:ocr%d" % (i + 1, j), t] for j, t in enumerate(ocr(d[i].get_pixmap(dpi=200).tobytes("png")), 1)]
                    except Exception: pass
                return o, m, [], "ocr" if o else "no-text", n
            return [], m, [], "damaged", n
    try: import pypdf
    except ImportError: pypdf = None
    if pypdf:
        import logging; logging.getLogger("pypdf").setLevel(logging.CRITICAL)
        try:
            r = pypdf.PdfReader(io.BytesIO(b))
            if r.is_encrypted and not r.decrypt(""): return [], {}, [], "locked", 0
            L, big = [], []
            for i, p in enumerate(r.pages[:maxpages]):
                sz = {}
                def v(t, cm, tm, fd, fs):
                    if t.strip(): sz[squash(t)[:30]] = abs(fs * (tm[0] or tm[1] or 1) * (cm[0] or 1))
                T = [clean(x) for x in (p.extract_text(visitor_text=v) if i == 0 else p.extract_text()).splitlines() if clean(x)]
                L += [["p%d:%d" % (i + 1, k), t] for k, t in enumerate(T, 1)]
                if i == 0: big = [(max([z for q, z in sz.items() if q and (squash(t).startswith(q[:20]) or q.startswith(squash(t)[:20]))] or [0]), k, t) for k, t in enumerate(T, 1)]
            m = {k: clean(getattr(r.metadata, k, "") or "") for k in ("title", "author", "subject")} if r.metadata else {}
            return L, {k: v for k, v in m.items() if v}, big, ("ok" if whole else "damaged") if L else ("no-text" if whole else "damaged"), len(r.pages)
        except Exception: return [], {}, [], "damaged", 0
    if shutil.which("pdftotext"):
        with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
            f.write(b); f.flush(); r = subprocess.run(["pdftotext", "-layout", "-l", str(maxpages), f.name, "-"], capture_output=True)
        if r.returncode: return [], {}, [], "locked" if b"assword" in r.stderr else "damaged", 0
        P = r.stdout.decode("utf-8", "replace").split("\f"); L = [["p%d:%d" % (i, k), clean(t)] for i, p in enumerate(P, 1) for k, t in enumerate(p.splitlines(), 1) if clean(t)]
        return L, {}, [], ("ok" if whole else "damaged") if L else "no-text", len(P)
    return [], {}, [], "no-pdf-tool", 0
def xmp(b):
    """打不开的 PDF 里若还留着内嵌元数据（XMP），取出标题、作者、DOI、日期，写成带标记的行"""
    t = b.decode("utf-8", "ignore"); t = t[t.find("<rdf:RDF"):t.find("</rdf:RDF>") + 1] if "<rdf:RDF" in t else ""; o = []
    li = lambda k: [clean(html.unescape(x)) for m in re.findall(r"<dc:%s>(.*?)</dc:%s>" % (k, k), t, re.S)[:1] for x in re.findall(r"<rdf:li[^>]*>(.*?)</rdf:li>", m, re.S) if clean(x)]
    d = DOI.search(" ".join(re.findall(r"<(?:prism:doi|dc:identifier|crossmark:DOI|pdfx:doi)>(.*?)<", t))); y = re.search(r"<(?:prism:publicationDate|prism:coverDate|crossmark:MajorVersionDate|dc:date)>\s*(?:<[^>]*>\s*)*((?:19|20)\d\d[-\d]*)", t)
    if li("title"): o.append(["xmp:title", "Title: " + li("title")[0]])
    if li("creator"): o.append(["xmp:creator", "Authors: " + ", ".join(li("creator"))])
    if d: o.append(["xmp:doi", "DOI: " + fixdoi(d.group())])
    if y: o.append(["xmp:date", "Published: " + y.group(1)])
    return o if len(o) > 1 else []
def read(b, name):
    """返回 dict(kind, status, lines, embedded, big, pages, encoding)"""
    k = sniff(b, name); r = dict(kind=k, status="ok", lines=[], embedded={}, big=[], pages=None, encoding=None)
    try:
        if k == "pdf": r["lines"], r["embedded"], r["big"], r["status"], r["pages"] = read_pdf(b)
        elif k in ("docx", "xlsx", "pptx"): r["lines"], r["embedded"] = dict(docx=read_docx, xlsx=read_xlsx, pptx=read_pptx)[k](b); r["status"] = "ok" if r["lines"] else "no-text"
        elif k == "image": r["lines"] = [["ocr%d" % i, t] for i, t in enumerate(ocr(b), 1)]; r["status"] = "ocr" if r["lines"] else "no-text"
        elif k in ("empty", "binary", "ole", "zip", "gzip", "damaged-zip"): r["status"] = {"empty": "empty", "damaged-zip": "damaged"}.get(k, "unsupported")
        else:
            t, r["encoding"] = decode(b)
            if k == "html": t = re.sub(r"(?is)<(script|style).*?</\1>", "", t); t = html.unescape(re.sub(r"<[^>]+>", " ", t))
            r["lines"] = [["L%d" % i, x.rstrip() if k in ("csv", "tsv", "text") else clean(x)] for i, x in enumerate(t.splitlines(), 1) if x.strip()]
            if not r["lines"]: r["status"] = "empty"
    except Exception as e: r["status"] = "damaged"; r["error"] = type(e).__name__
    if k == "pdf" and r["status"] == "damaged" and not r["lines"]: r["lines"] = xmp(b)
    ext = os.path.splitext(name)[1].lower().lstrip(".")
    if ext in ("pdf", "docx", "xlsx", "pptx", "png", "jpg", "jpeg") and k not in (ext, "image", "empty"): r["mismatch"] = "extension .%s but content is %s" % (ext, k); r["status"] = r["status"] if k in ("pdf", "docx", "xlsx", "pptx") else "damaged"
    return r

# ------------------------------------------------------------ 候选
BANNER = re.compile(r"^(research article|original (article|paper)|article|open access|review( article)?|preprint|[a-z' ]*thesis|硕士学位论文|博士学位论文|学位论文|研究论文|综述)$", re.I)
GENERIC = re.compile(r"^(untitled|microsoft word|document\d*|新建|无标题|.*\.(docx?|pdf|tex|indd)$)", re.I)
NOBODY = re.compile(r"^(admin(istrator)?|user|owner|author|unknown|python-docx|微软用户|用户|作者)$", re.I)
STOPHAN = set("摘要 引言 勘误 目录 前言 附录 结论 结果 方法 讨论 致谢 更正 说明 正文 报告 记录".split())
LAB = lambda w: re.compile(r"^[#*\s]*(?:%s)\s*[*]*\s*[:：]\s*[*]*\s*(.+)$" % w, re.I)
L_TITLE, L_AUTH, L_KEY = LAB("title|题目|标题|题名|论文题目"), LAB(r"authors?|written by|prepared by|compiled by|作者|编写|编制|制定|报告人|撰写|整理人|姓名"), LAB(r"key ?words?|index terms|关键词|关键字")
DOI = re.compile(r"\b10\.\d{4,9}/[^\s\"'<>，。；、（）]+", re.I)
ABS = re.compile(r"^[#*\s\d.]*(abstract|summary|introduction|摘\s*要|引言|一、|1\.? introduction)", re.I)
REF = re.compile(r"^[#*\s\d.]*(references|bibliography|参考文献)\s*[:：]?$", re.I)
fixdoi = lambda d: re.sub(r"[.,;:)\]}*]+$", "", d)
def names(s):
    """把一行拆成人名；任何一段不像人名就返回空。"""
    s = re.sub(r"^by\s+", "", clean(s), flags=re.I); s = re.sub(r"(?<=[a-zÀ-ÿ])ID\b", "", s); s = re.sub(r"[\d*†‡§¶☯#]+(?:\s*,\s*[\d*†‡§¶☯]+)*", ",", s)
    P = [x.strip(" .·") for x in re.split(r"\s*(?:[,;，；、]|\band\b|&|\s和\s)\s*", s) if x.strip(" .·")]
    if not P: return []
    for x in P:
        if HAN.search(x):
            if not re.match(r"^[\u4e00-\u9fff]{2,4}$|^[\u4e00-\u9fff]{1,8}·[\u4e00-\u9fff]{1,8}$", x) or x in STOPHAN or re.search(r"[的与及了在]|学报|大学|研究|版本", x): return []
        else:
            w = x.split()
            if not 2 <= len(w) <= 5 or not all(re.match(r"^(?:[^\W\d_a-z][\w'’.\-]*|de|da|del|van|von|der|den|la|le|al|bin|El)$", q) for q in w) or re.search(r"\b(University|Institute|Department|Journal|Press|School|College|Laboratory|Methods|Letters|Reviews?|Note|Data|Protocol|Table|Figure)\b", x): return []
    return P
def people(rows):
    """标题下面的作者块：跨行拼接，去掉上标和单位编号，遇到第一个不像人名的片段停止。返回 (人名, 起始位置)"""
    J, at0 = "", None
    for at, t in rows[:9]:
        if ABS.match(t) or re.match(r"^[\s*†☯¶]*\d*\s*(department|division|school|faculty|institute|university|college|laborator|centre|center|\*)", t, re.I): break
        if re.search(r"@|https?:|\b(19|20)\d\d\b", t): break
        J = J[:-1] + "-" + t if J.endswith("-") else (J + " " + t).strip(); at0 = at0 or at
    J = re.sub(r"\s*[´`¨˜](?=\w)", "", J); J = re.sub(r"(?<=[a-zÀ-ÿ])ID\b", "", J); J = re.sub(r"[*†‡§¶☯#]", " ", J); J = re.sub(r"(?<=\D)\s*\d+(\s*,\s*\d+)*\s*", " , ", J + " ")
    o = []
    for x in re.split(r"\s*(?:[,;，；、]|\band\b|&)\s*", J):
        x = x.strip(" .")
        if not x: continue
        n = names(x)
        if not n: break
        o += n
    return o, at0
def fields(r):
    """JSON 文档或 YAML 头信息里写明的字段：{字段: (值, 位置, 原文)}"""
    O = {}; L = r["lines"]
    if r["kind"] == "json":
        try: o = json.loads("\n".join(t for _, t in L))
        except ValueError: return O
        o = next((o[k] for k in ("metadata", "meta", "record") if isinstance(o, dict) and isinstance(o.get(k), dict)), o)
        if isinstance(o, dict): src = {str(k).lower(): (v, next((at for at, t in L if '"%s"' % k in t), "L1")) for k, v in o.items()}
        else: return O
    elif L and L[0][1].strip() == "---":
        src = {}
        for at, t in L[1:40]:
            if t.strip() == "---": break
            m = re.match(r"^([\w\- ]+?)\s*:\s*(.+)$", t)
            if m: src[m.group(1).lower()] = (m.group(2).strip("\"' "), at)
    else: return O
    for k, ks in (("title", ("title", "标题", "题名")), ("authors", ("authors", "author", "creators", "作者")), ("year", ("year", "date", "published", "年份")), ("doi", ("doi",)), ("tags", ("keywords", "tags", "关键词")), ("type", ("type", "doc_type", "document_type", "类型")), ("version", ("version", "版本"))):
        q = next((src[x] for x in ks if x in src and src[x][0] not in (None, "", [], "null")), None)
        if q: O[k] = q
    return O
UNIT = r"(?i)(?<=\w)_(mah_g|[mu]?g_k?g|ma_cm2|m2_g|s_cm|w_mk|g_l|mg_l|g_cm3|um|nm|mm|cm|km|kg|mg|ug|kpa|mpa|gpa|pa|ev|mv|ma|hz|pct|percent|ppm|ppb|min|deg|[cksvhgmwa])$"
SECOND = re.compile(r"^[#*\s]*(correction|erratum|corrigend|supplement|supporting|勘误|更正|补充)", re.I)
SUPP = re.compile(r"^(electronic )?(supplement\w*|supporting)( (material|information|info|data|note|file|text|methods|table)s?)?( \w?\d*)?$|^(补充材料|补充信息|附加材料|支持信息)\s*\w?\d*$", re.I)
def candidates(name, r):
    """返回 {title, authors, year, doi, venue, tags, version: [{value, at, quote, how}]}，按可信程度排序。"""
    L = r["lines"]; C = {k: [] for k in ("title", "authors", "year", "doi", "parent_doi", "tags", "version")}; flat = None
    def add(k, v, at, q, how):
        if v and all(squash(c["value"]) != squash(v) for c in C[k]): C[k].append(dict(value=v, at=at, quote=clean(q)[:160], how=how))
    if not L: return C
    tab = r["kind"] in ("csv", "tsv", "xlsx") or tabular(L); head = L[:60]; cut = next((i for i, (_, t) in enumerate(head) if ABS.match(t)), None)
    if r["pages"]: head = [x for x in L if x[0].startswith("p1:")][:80]; cut = next((i for i, (_, t) in enumerate(head) if ABS.match(t)), None)
    for k, (v, at) in fields(r).items():
        q = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        if k in ("title", "version"): add(k, clean(v), at, q, "field in the document")
        elif k == "doi" and DOI.search(str(v)): add(k, fixdoi(DOI.search(str(v)).group()), at, q, "field in the document")
        elif k == "year" and re.search(r"(19|20)\d\d", str(v)): add(k, int(re.search(r"(19|20)\d\d", str(v)).group()), at, q, "field in the document")
        elif k in ("authors", "tags"):
            v = [x.get("name") or " ".join(filter(None, (x.get("given"), x.get("family")))) if isinstance(x, dict) else str(x) for x in v] if isinstance(v, list) else [x.strip(" \"'") for x in re.split(r"[;；、]|,(?!\s*\w\.)" if k == "authors" else r"[;；、,，]", v.strip("[]"))]
            v = [clean(x) for x in v if clean(x)]; [add(k, x, at, q, "field in the document") for x in v] if k == "tags" else add(k, v, at, q, "field in the document")
    E = r["embedded"]; page1 = squash(" ".join(t for _, t in L[:120])); top = head[:cut] if cut else head[:14]; ti = -1
    if tab:
        for at, t in head[:6]:
            if t.startswith("#"): add("title", clean(t.lstrip("# ")), at, t, "comment line"); [add("parent_doi", fixdoi(d), at, t, "comment line") for d in DOI.findall(t)]
        dy = [m.group(1) for _, t in L[1:200] for m in [re.search(r"(?:^|[\t,;\s\"'])((?:19|20)\d\d)[-/.年]\d{1,2}(?!\d)", t)] if m]
        if len(dy) > 1 and len(set(dy)) == 1 and len(dy) >= .8 * len(L[1:200]): add("year", int(dy[0]), L[1][0], L[1][1], "dates in the data")
        at, t = next((x for x in L if not x[1].startswith("#")), L[0])  # 表头里的变量名作标签候选
        for x in re.split(r"[\t,;]", t):
            x = clean(re.sub(r"\s*[(（\[].*$", "", x.strip("\"' "))); x = re.sub(UNIT, "", x).replace("_", " ").strip()
            if len(x) > (1 if HAN.search(x) else 2) and not re.search(r"^-?[\d.]+$|(^|_)(id|index|no|name)$|^(sample|time|date|unit|编号|序号|样品|样品编号|日期)$", x, re.I) and len(C["tags"]) < 4: add("tags", x, at, t, "column header")
        c1 = [re.match(r"\W*([A-Za-z\u4e00-\u9fff][\w\u4e00-\u9fff .-]{2,}?)[-_ ]?\d+[\t,;]", x) for _, x in L[1:40] if not x.startswith("#")]
        if len(c1) > 2 and all(c1) and len({m.group(1) for m in c1}) == 1: x = c1[0].group(1); add("tags", clean(x), L[1][0], L[1][1], "sample name shared by the rows"); C["tags"].insert(0, C["tags"].pop())
    else:
        for i, (at, t) in enumerate(top):
            m = L_TITLE.match(t)
            if m: add("title", clean(m.group(1)), at, t, "labelled"); ti = i
        e = E.get("title", "")
        if e and not GENERIC.match(e) and squash(e) in page1: add("title", e, "embedded:Title", e, "embedded field, also on page 1")
        if r["big"]:
            mx = max((s for s, k, t in r["big"][:40] if len(squash(t)) > 1), default=0); pos = {t: i for i, (_, t) in reversed(list(enumerate(head)))}; B0 = [x for x in r["big"] if pos.get(x[2], 99) < (cut or 25) and len(squash(x[2])) > 1 and not re.match(r"^(plos one|scientific reports|nature|open access)\b", x[2], re.I) and not BANNER.match(x[2])]; mx = max((s for s, _, _ in B0), default=0); G = [(k, t) for s, k, t in B0 if s >= mx * .97 and mx]
            if G and mx > 1.15 * sorted(s for s, _, _ in r["big"])[len(r["big"]) // 2]:
                run = [G[0]]
                for g in G[1:]:
                    if g[0] - run[-1][0] <= 1: run.append(g)
                    else: break
                v = clean(" ".join(t for _, t in run)); v = re.sub(r"(?<=\w)- (?=[a-z0-9])", "-", v); v = re.sub(r"(?<=[\u4e00-\u9fff]) (?=[\u4e00-\u9fff])", "", v)
                if not BANNER.match(v): add("title", v, "p1:%d" % run[0][0], v, "largest type on page 1")
        for i, (at, t) in enumerate(top):
            if not BANNER.match(t.strip("# ")) and len(squash(t)) > 2:
                add("title", clean(re.sub(r"^#+\s*", "", t)).strip("*"), at, t, "heading" if t.startswith("#") else "first line"); break
        if r["pages"] and not any(c["how"].startswith(("largest", "embedded", "label")) for c in C["title"]):  # 没有字号信息：标题取到作者行之前
            for k in range(2, min(5, len(top))):
                if (names(top[k][1]) or people(top[k:k + 3])[0]) and not any(names(t) for _, t in top[1:k]):
                    v = " ".join(t for _, t in top[:k]); v = re.sub(r"(?<=[\u4e00-\u9fff]) (?=[\u4e00-\u9fff])", "", v); C["title"].insert(0, dict(value=clean(v), at=top[0][0], quote=clean(v)[:160], how="lines above the authors")); break
        if C["title"] and SUPP.match(C["title"][0]["value"]):  # “Supplementary Material”后面接着写的正文标题并进来，否则看不出属于哪篇
            k = next((i for i, (_, t) in enumerate(top) if squash(t) and squash(t) == squash(C["title"][0]["quote"].strip("# *"))), None); more = []
            for at, t in top[k + 1:k + 4] if k is not None else []:
                t = clean(re.sub(r"^(for|to|for the article|原文|正文)\s*[:：]\s*", "", t.strip("# *"), flags=re.I))
                if names(t) or DOI.search(t) or L_AUTH.match(t) or re.match(r"^(table|figure|fig|表|图|\|)", t, re.I) or t.endswith((".", "。")): break
                more.append(t)
            v = clean(" ".join(more))
            if len(v.split()) > 3 or len(HAN.findall(v)) > 6: C["title"].insert(0, dict(value=C["title"][0]["value"] + ("：" if HAN.search(v) else ": ") + v, at=top[k][0], quote=(top[k][1] + " / " + v)[:160], how="heading and the title below it"))
        if ti < 0 and C["title"]:
            v = squash(C["title"][0]["value"]); ti = next((i for i in range(len(top) - 1, -1, -1) if len(squash(top[i][1])) > 3 and squash(top[i][1]) in v), 0)
        for at, t in head + (L[-6:] if len(L) > 66 else []):
            m = L_AUTH.match(t)
            if m and names(m.group(1)): add("authors", names(m.group(1)), at, t, "labelled")
        e = re.split(r"\s*[;,，；、]\s*", E.get("author", "")) if E.get("author") else []; e = [x for x in e if x and not NOBODY.match(x)]
        if e and squash(e[0].split()[-1]) in page1: add("authors", e, "embedded:Author", E["author"], "embedded field, first author on page 1")
        got, at0, raw = [], None, []
        for at, t in top[ti + 1: ti + 7]:
            n = names(t)
            if n: got += n; at0 = at0 or at; raw.append(t)
            elif got: break
        if r["pages"] and not HAN.search(" ".join(t for _, t in top[:3])):  # 英文论文的作者常跨行并带上标
            for k in range(ti + 1, min(ti + 5, len(top))):
                g2, a2 = people(top[k:])
                if len(g2) > len(got): got, at0, raw = g2, a2, [t for at, t in top[k:k + 9] if at == a2]
                if g2: break
        if got: add("authors", got, at0, " / ".join(raw), "lines below the title")
    Y = []
    for i, (at, t) in enumerate(head + ([x for x in L if x[0].startswith("p2:")][:40] if r["pages"] else [])):
        if tab and not t.startswith("#"): break
        if REF.match(t): break
        if i > (cut or 99) + 3 and not re.search(r"publish|出版|citation|copyright|©", t, re.I) and r["pages"]: continue
        for m in re.finditer(r"(?<![\d./_])((?:19|20)\d\d)(?!\d)", re.sub(r"10\.\d{4,9}/\S+", lambda z: " " * len(z.group()), t)):
            y = int(m.group(1)); b = t[max(0, m.start() - 40):m.end() + 8]; s = 9
            if y > 2035 or y < 1900: continue
            if SECOND.match(" ".join(x for _, x in head[:3])) and re.search(r"thesis|dissertation|article|paper|original|refers? to|correct(ion|s|ed)? (to|of|in)|原文|论文|正文|\bdoi\b", t, re.I) and not re.search(r"^[#*\s]*(published|publication date|posted)|出版|发表|公开", t, re.I): continue
            if re.search(r"^[#*\s]*(published|publication date)|出版|发表|posted|公开", t, re.I): s = 0
            elif re.search(r"received|accepted|收稿", b, re.I): s = 8
            elif re.search(r"replac|替代|supersed|since", b, re.I): s = 7
            elif re.search(r"effective|执行|起使用|date|日期|完成时间|revision|dated|版本|version", t, re.I): s = 2
            elif (cut is None or i < cut) and re.search(r"\(%d\)|journal|proceedings|symposium|conference|university|学报|研究|通讯|大学|期|vol" % y, t, re.I): s = 1
            elif i < (cut or 12): s = 3
            if s < 9: Y.append((s, i, y, at, t))
    for s, _, y, at, t in sorted(Y): add("year", y, at, t, {0: "publication date", 1: "venue line", 2: "dated line", 8: "received/accepted date"}.get(s, "near the title"))
    for at, t in (head if not r["pages"] else [x for x in L if re.match(r"p[12]:", x[0])]):
        if REF.match(t): break
        if tab: break
        if re.search(r"10\.\d{4,9}/\S*[./\-]$", t): t = t + next((y for (_, x), (_, y) in zip(L, L[1:]) if x == t), "").split(" ")[0]  # DOI 在行末断开
        for d in DOI.findall(t):
            par = re.search(r"(article|original|for|parent|原文|正文|refers? to|supplement\w* to)\b[^.]*$", t[:t.find(d)], re.I) or "（DOI" in t
            add("parent_doi" if par else "doi", fixdoi(d), at, t, "DOI of a related article" if par else "DOI on the first pages")
    C["doi"] = [c for c in C["doi"] if not any(o is not c and o["value"].lower().startswith(c["value"].lower()) for o in C["doi"])]
    if r["pages"] and len(C["doi"]) > 1: C["doi"].sort(key=lambda c: -sum(c["value"].lower() in t.lower() for _, t in L))
    for i, (at, t) in enumerate(L[:150]):
        m = L_KEY.match(t)
        if m:
            for x in re.split(r"\s*[;,，；、|]\s*", m.group(1).rstrip(".。 ")):
                if 1 < len(x) < 60: add("tags", clean(x), at, t, "keyword line")
    for at, t in head[:25]:
        m = re.search(r"\b(?:version|revision|rev\.?|v)\s*[:：]?\s*(\d+(?:\.\d+)*)\b|版本\s*[:：]?\s*(\d+(?:\.\d+)*)|第\s*(\d+)\s*版", t, re.I)
        if m and (m.start() < 3 or len(squash(t)) < 40) and not re.search(r"replac|替代|supersed|protocol|procedure|software|according|using|规程|按照|采用|使用|软件", t[:m.start()], re.I): add("version", next(x for x in m.groups() if x), at, t, "stated")
    return C
def tabular(L):
    X = [t for _, t in L if not t.startswith("#")][:30]
    return len(X) >= 3 and any(min(t.count(d) for t in X) >= 1 and len({t.count(d) for t in X}) == 1 and sum(bool(re.search(r"(^|%s)\s*-?\d+(\.\d+)?\s*(%s|$)" % (re.escape(d), re.escape(d)), t)) for t in X) >= len(X) - 1 for d in ("\t", ",", ";"))
def guess_type(name, r, C):
    """返回 (类型, 依据, 出处)。规则从最明确的写起。"""
    if r["status"] not in ("ok", "ocr"): return "unreadable", r["status"], "file"
    f = fields(r).get("type"); K = (("supplement", "supplementary"), ("preprint", "preprint"), ("corr", "correction"), ("errat", "correction"), ("thes", "thesis"), ("dissert", "thesis"), ("conf", "conference_paper"), ("proceed", "conference_paper"), ("article", "journal_article"), ("journal", "journal_article"), ("data", "dataset"), ("protocol", "protocol"), ("report", "report"), ("note", "notes"))
    if f: t = next((v for k, v in K if k in str(f[0]).lower()), None)
    if f and t: return t, str(f[0]), f[1]
    L = r["lines"]; H = L[:25]; T = " ".join((C["title"] or [{"value": ""}])[0]["value"].split())
    def hit(rx, rows): return next(((at, t) for at, t in rows if re.search(rx, t, re.I)), None)
    for typ, rx, rows in (("correction", r"^[#*\s]*(correction|erratum|corrigend|勘误|更正)", H[:4]), ("supplementary", r"^[#*\s]*(supplement|supporting (info|table|mat)|electronic supp|补充材料|补充信息|附加材料)", H[:4]),
                          ("dataset", None, None), ("thesis", r"\bthesis\b|dissertation|学位论文", H[:14]), ("preprint", r"preprint|not (yet )?(been )?peer[- ]reviewed|\barxiv:\d|biorxiv|medrxiv|预印本|未经同行评议|尚未录用|投稿修改稿|submitted manuscript", H[:14]),
                          ("conference_paper", r"proceedings|symposium|\bconference\b|workshop|会议论文集|学术会议", H[:10]), ("protocol", r"protocol|operating procedure|\bSOP\b|规程|操作流程|流程$|试验方案|实验方案", [("title", T)] + H[:2])):
        if typ == "dataset":
            if r["kind"] in ("csv", "tsv", "xlsx") or tabular(L): return typ, clean(next((t for _, t in L if not t.startswith("#")), L[0][1]))[:80], next((at for at, t in L if not t.startswith("#")), L[0][0])
            continue
        h = hit(rx, rows)
        if h: return typ, clean(h[1])[:80], C["title"][0]["at"] if h[0] == "title" else h[0]
    if re.search(r"进展报告|总结报告|开题|年度.*报告|\breport\b", T + " " + H[0][1], re.I): return "report", clean(H[0][1])[:80], H[0][0]
    v = hit(r"\bjournal\b|letters|reviews? in|\bresearch\s+\d|^plos one|学报|通讯.*期|研究，.*\d|\bacta\b|\d+\s*[(,]\s*\d+[^a-z]*\d+\s*[-–]\s*\d+", H)
    if (C["doi"] or v) and (C["authors"] or v): return ("journal_article",) + ((clean(v[1])[:80], v[0]) if v else (C["doi"][0]["quote"][:80], C["doi"][0]["at"]))
    if hit(r"notes?\b|说明|记录|to do|待办|draft", H[:3]): return "notes", clean(H[0][1])[:80], H[0][0]
    return "other", "no rule matched", H[0][0]
