#!/usr/bin/env python3
"""资料库整理：清点 → 候选 → 复核 → 归档 → 演练恢复 → 交付。用法见 SKILL.md。
start --case case.json --out 输出目录 --work 工作目录；之后用它打印的短命令 $LIB：
  $LIB cards [F03 F04]                 看卡片（不写编号时给出下一批待复核的）
  $LIB decide '{"ok":["F03-F09"],"fix":{"F10":{"year":null,"tags":["词"]}},"relations":[["F05","preprint_of","F06","依据"]]}'
  $LIB apply '{"dir":"{root}/{type}","name":"{author}-{year}-{title}","unknown":"unknown"}'
  $LIB find 词…   |   $LIB show F07 1 60   |   $LIB status
  $LIB answer '[{"id":"Q1","answer":"…","quotes":[["F06","原文逐字摘录"]]}]'
  $LIB set 字段 '<JSON>'               填程序不认识的契约字段
  $LIB finish                          写出 result.json 并列出未完成项
JSON 含引号或换行时改用标准输入：$LIB decide <<'J' … J"""
import collections, contextlib, csv, difflib, io, json, os, re, shutil, stat, sys, time, unicodedata
sys.dont_write_bytecode = True; sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import extract as E, library_tool as T
sq, nfc = E.squash, E.nfc
META = ("title", "authors", "year", "doi")
S = {}; IN = OUT = WORK = ""
def zh(): return S["lang"] == "zh"
def tr(a, b): return b if zh() else a
def P(*a): print(*a)
def dump(p, o, **k):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w", encoding="utf-8") as f: json.dump(o, f, ensure_ascii=False, indent=1, **k)
    os.replace(p + ".tmp", p)
def table(p, rows, cols):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, cols, extrasaction="ignore"); w.writeheader()
        for r in rows: w.writerow({k: "; ".join(map(str, v)) if isinstance(v, list) else json.dumps(v, ensure_ascii=False) if isinstance(v, dict) else v for k, v in r.items()})
    os.replace(p + ".tmp", p)
def save(): dump(os.path.join(WORK, "state.json"), S)
def load(w):
    global S, IN, OUT, WORK
    WORK = w; S = json.load(open(os.path.join(w, "state.json"), encoding="utf-8")); IN, OUT = S["in"], S["out"]
def F(i): return S["files"][i]
def lib(): return [i for i, f in S["files"].items() if f["role"] == "library"]
def heads(): return [i for i in lib() if F(i)["head"] == i]
def D(i): return S["dec"].get(F(i)["head"], {})
def stdin_json(a=()):
    t = " ".join(a).strip() or sys.stdin.read()  # 标准输入或参数都可以
    try: return json.loads(t)
    except ValueError as e: sys.exit("JSON not accepted, nothing changed: %s" % e)

# ------------------------------------------------------------ 清点
TASKF = re.compile(r"^(case|task|questions?|quer(y|ies)|问题|任务)[^/]*\.(json|md|txt|ya?ml)$", re.I)
ADMIN = re.compile(r"(^|/)(admin|administration|管理|_?records?|meta)/|(^|/)(alias|version[_ -]?(note|log|hist)|metadata|catalog|index|manifest|changelog|migration|别名|版本(记录|说明)|元数据|索引|迁移|目录表|台账)[^/]*$", re.I)
def start(a):
    global S, IN, OUT, WORK
    g = lambda k, d: os.path.abspath(a[a.index(k) + 1]) if k in a else d
    cp = g("--case", "/input/case.json"); IN = g("--in", os.path.dirname(cp)); OUT = g("--out", "/app/output"); WORK = os.path.join(g("--work", "/app/work"), "library")
    os.makedirs(OUT, exist_ok=True); os.makedirs(os.path.join(WORK, "text"), exist_ok=True)
    if os.path.exists(os.path.join(WORK, "state.json")) and "--again" not in a: load(WORK); P("Resuming: earlier work found."); return status()
    case = json.load(open(cp, encoding="utf-8")) if os.path.exists(cp) else {}
    tk = os.path.join(os.path.dirname(cp), "task.md"); task = open(tk, encoding="utf-8").read() if os.path.exists(tk) else json.dumps(case, ensure_ascii=False)
    con = case.get("output_contract") or {}; con = {k: {} for k in con} if isinstance(con, list) else con
    con = {k: v if isinstance(v, dict) else {"type": v} for k, v in con.items()}
    S = dict({"in": IN, "out": OUT}, case_id=case.get("case_id"), lang="zh" if len(E.HAN.findall(task)) > .15 * len(task) else "en", contract=con, files={}, cand={}, guess={}, dec={}, rel=[], rules={}, answers=[], sets={}, alias={}, applied=False, drill=None)
    skeleton(); allp = []
    for d, ds, fs in os.walk(IN):
        ds.sort()
        if os.path.abspath(d).startswith((OUT, WORK)): ds[:] = []; continue
        allp += [os.path.relpath(os.path.join(d, x), IN) for x in fs]
    allp.sort(key=nfc); w = max(2, len(str(len(allp)))); seen = {}
    for n, p in enumerate(allp, 1):
        i = "F%0*d" % (w, n); q = os.path.join(IN, p); f = dict(path=nfc(p), raw=p, role="task" if "/" not in p and TASKF.match(p) else "admin" if ADMIN.search(p) else "library")
        try:
            if os.path.islink(q): f["link"] = os.readlink(q)
            st = os.stat(q); f.update(size=st.st_size, mode=stat.filemode(st.st_mode), mtime=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st.st_mtime)))
            b = open(q, "rb").read(); f["sha256"] = T.sha(q); r = E.read(b, p)
        except OSError as e: b = None; r = dict(kind="?", status="no-permission" if isinstance(e, PermissionError) else "unreadable:" + type(e).__name__, lines=[], embedded={}, big=[], pages=None, encoding=None); f.setdefault("size", None); f.setdefault("mode", "?"); f["sha256"] = None
        f.update({k: r.get(k) for k in ("kind", "status", "pages", "encoding", "mismatch") if r.get(k)}); S["files"][i] = f
        f["head"] = seen.setdefault((f["sha256"], f["role"]), i) if f["sha256"] and f["size"] else i
        C = E.candidates(p, r); S["cand"][i] = C; S["guess"][i] = E.guess_type(p, r, C)
        with open(os.path.join(WORK, "text", i + ".txt"), "w", encoding="utf-8") as o: o.writelines("%s\t%s\n" % (x, t.replace("\n", " ")) for x, t in r["lines"])
    adm = "\n".join(t for i, f in S["files"].items() if f["role"] == "admin" for _, t in text(i)); G = collections.defaultdict(list); [G[f["head"]].append(i) for i, f in S["files"].items()]
    cost = lambda i: (F(i)["path"] not in adm, len(re.findall(r"\(\d+\)|copy|副本", os.path.basename(F(i)["path"]), re.I)), bool(re.search(r"备份|backup|bak|(^|/)(old|旧)", F(i)["path"], re.I)), F(i)["path"].count("/"), i)
    for g in G.values(): h = min(g, key=cost); [F(i).__setitem__("head", h) for i in g]  # 代表文件：管理记录点名的、不像副本的优先
    tables(); mentions()
    for i in heads(): S["dec"][i] = auto(i)
    relate()
    for r in S["rel"]:  # 补充材料、勘误自己没有关键词时，用正文里也出现在它文中的标签
        d, p = S["dec"][r["from"]], S["dec"][r["to"]]
        if r["relation"] in ("supplement_to", "correction_to") and not d["tags"]: d["tags"] = [dict(tag=t["tag"], at=w[0]) for t in p["tags"] for w in [locate(r["from"], t["tag"])] if w][:4]
    log("inventory", dict(id="ALL", source="", target=""), "%d files listed with SHA-256, permissions, size and time; %d library files read" % (len(allp), len(lib())))
    save(); fill(); sh = os.path.join(WORK, "lib")
    with open(sh, "w") as o: o.write("#!/bin/sh\nexec '%s' -B '%s' --state '%s' \"$@\"\n" % (sys.executable, os.path.abspath(__file__), WORK))
    os.chmod(sh, 0o755); L = lib(); c = collections.Counter(F(i)["status"] for i in L)
    P("COMMAND: %s   (write LIB=%s first, then $LIB cards …)" % (sh, sh))
    if len(L) < 3000 and sum(F(i)["size"] or 0 for i in L) < 3e9:  # 先按候选值归档一版，中途停下也有真实可用的交付
        try:
            with contextlib.redirect_stdout(io.StringIO()): apply(["{}"])
            S["applied"] = "draft"; save(); fill(); P("A first copy is already filed from the unreviewed candidates and marked partial; your decisions and `apply` will correct it.")
        except OSError as e: P("first filing skipped: %s" % e)
    P("library files %d, distinct %d, status %s; result.json skeleton with every contract field is already saved." % (len(L), len(heads()), dict(c)))
    P("contract: " + ", ".join("%s:%s" % (k, v.get("type", "?")) for k, v in con.items()))
    x = {k: v for k, v in case.items() if k not in ("input_files", "output_contract", "output_root", "case_id", "title")}
    if x: P("case.json also says: " + json.dumps(x, ensure_ascii=False)[:5000])
    for i, f in S["files"].items():
        if f["role"] != "library" and f["path"] not in ("case.json", "task.md"):
            t = text(i); P("\n[%s] %s (%s)" % (i, f["path"], f["role"])); P("\n".join("  %s %s" % (x, y[:300]) for x, y in t[:45])); len(t) > 45 and P("  … %d more lines: show %s 46" % (len(t) - 45, i))
    if S["moves"]: P("\nMOVE LOG checked against the real files:"); [P("  op %s logged=%s → actual: %s" % (m["op_id"], m["logged_status"], m["actual_status"])) for m in S["moves"][:40]]
    if S["alias"]: P("\nNAMES IN ALIAS/INDEX TABLES:"); [P("  %s → %s: %s" % (k, v["stated"], v["status"] + (" → " + v["resolved_to"] if v["resolved_to"] else "") + (" (%s)" % v["reason"] if v["reason"] else ""))) for k, v in list(S["alias"].items())[:40]]
    P(""); cards([])
def text(i):
    with open(os.path.join(WORK, "text", i + ".txt"), encoding="utf-8") as f: return [x.rstrip("\n").split("\t", 1) for x in f if "\t" in x]
PATHS = {}
def resolve(v):
    """表格里写的路径 → 实际文件。返回 (文件号, 'exact'|'moved'|'missing'|None)"""
    v = nfc(str(v)).strip(); v = re.sub(r"^(/?input/|\./)", "", v); A = PATHS.get("all")
    if not A or PATHS["n"] != sum(f["role"] != "task" for f in S["files"].values()): A = PATHS["all"] = {f["path"]: i for i, f in S["files"].items() if f["role"] != "task"}; PATHS["n"] = len(A); PATHS["base"] = collections.defaultdict(list); [PATHS["base"][os.path.basename(p)].append((p, i)) for p, i in A.items()]
    if v in A: return A[v], "exact"
    x = [i for p, i in PATHS["base"].get(os.path.basename(v), []) if p.endswith("/" + v)]
    if len(x) == 1: return x[0], "exact"
    if len(x) > 1: return x, "several"
    if not re.search(r"\.\w{1,5}$", v) or len(v) > 200 or re.search(r"\s{2}|^https?:", v): return None, None
    x = [i for _, i in PATHS["base"].get(os.path.basename(v), [])]; x = [i for i in x if F(i)["role"] == "library"] or x
    return (x[0], "moved") if len(x) == 1 else (x, "several") if x else (None, "missing")
def rows_of(i):
    f = F(i); t = [y for _, y in text(i)]
    try:
        if f["kind"] == "json":
            o = json.loads("\n".join(t))
            if isinstance(o, dict): o = next((v for v in o.values() if isinstance(v, list) and v and isinstance(v[0], dict)), None) or [dict(v, name=k) if isinstance(v, dict) else dict(name=k, value=v) for k, v in o.items()]
            return [r for r in o if isinstance(r, dict)]
        if f["kind"] in ("csv", "tsv"): return list(csv.DictReader([x for x in t if not x.startswith("#")], delimiter="\t" if f["kind"] == "tsv" else ","))
    except (ValueError, csv.Error): pass
    return []
SRC, DST = re.compile(r"^(from|source|src|old|before|原|旧|来源)", re.I), re.compile(r"^(to|target|dest|dst|new|after|新|目标)", re.I)
def line_of(i, n, r):
    T0 = text(i)
    if F(i)["kind"] == "json" and len(T0) < 3: return tr("item %d", "第 %d 条") % n
    if F(i)["kind"] in ("csv", "tsv"): T0 = [x for x in T0 if not x[1].startswith("#")]; return T0[n][0] if n < len(T0) else "row %d" % n
    v = next((str(x) for x in r.values() if isinstance(x, str) and len(x) > 3), None); return next((at for at, t in T0 if v and v in t), "item %d" % n)
def tables():
    S["moves"], S["alias"], S["meta_rows"] = [], {}, []
    where = lambda p: os.path.join(IN, re.sub(r"^(/?input/|\./)", "", str(p)))
    adm = sorted((i for i, f in S["files"].items() if f["role"] == "admin"), key=lambda i: not re.search(r"log|日志|migrat|迁移|move", F(i)["path"], re.I))
    for i in adm:
        f = F(i)
        for n, r in enumerate(rows_of(i), 1):
            r = {str(k).strip(): v for k, v in r.items() if k}; a, b = next((k for k in r if SRC.match(k)), None), next((k for k in r if DST.match(k)), None); at = "%s %s" % (f["path"], line_of(i, n, r))
            if a and b and any(re.search(r"stat|状态|result", k, re.I) for k in r):
                h = next((str(v).lower() for v in r.values() if re.match(r"^[0-9a-fA-F]{64}$", str(v))), None); s, d = where(r[a]), where(r[b]); hs, hd = (T.sha(x) if os.path.isfile(x) else None for x in (s, d)); want = h or hs
                same = [g["path"] for g in S["files"].values() if h and g["sha256"] == h]
                k, z = ("done", tr("target exists and its hash matches the log", "目标处文件存在，哈希与日志一致")) if hd and hd == h and not hs else ("copied_source_still_present", tr("both places hold the logged content", "两处都是日志记录的内容")) if hd and hd == want and hs == want else ("target_exists_unverified", tr("target exists; the log has no hash", "目标存在，日志没有哈希可比")) if hd and not h and not hs else \
                    ("not_done_target_conflict", tr("source still in place; the target path holds different content, moving would overwrite it", "原文件仍在旧位置；目标处是另一份不同内容，直接移动会覆盖它") if hs else tr("the target path holds different content and the source is gone", "目标处内容不同，原文件已不在")) if hd else ("not_done", tr("file is still at the source path", "文件仍在旧位置") + (tr(", hash matches the log", "，哈希与日志一致") if h and hs == h else tr(", content differs from the logged hash", "，内容与日志哈希不符") if h else "")) if hs else ("found_elsewhere", tr("logged content is now at ", "日志记录的内容现在位于 ") + ", ".join(same)) if same else ("lost", tr("neither path exists and no file has the logged hash", "两处都没有该文件，全库也找不到相同哈希的文件"))
                S["moves"].append(dict(op_id=str(next((v for q, v in r.items() if re.search(r"id|编号|序号|^no", q, re.I)), n)), source=r[a], target=r[b], logged_status=str(next(v for q, v in r.items() if re.search(r"stat|状态|result", q, re.I))), actual_status=k, evidence=tr("%s; checked paths and SHA-256. %s", "%s；已核对路径和 SHA-256。%s") % (at, z))); continue
            pk = [(k, v) + resolve(v) for k, v in r.items() if isinstance(v, str) and v and resolve(v)[1]]
            if not pk: continue
            k, v, hit, how = pk[0]
            if isinstance(hit, list) and len({F(q)["head"] for q in hit}) == 1 and all(F(q)["role"] == "library" for q in hit): hit, how = F(hit[0])["head"], "exact"  # 几处都是同一份内容
            m = {x: r[y] for x, rx in (("title", "^(title|标题|题名)"), ("authors", "author|作者"), ("year", "year|年"), ("doi", "doi")) for y in r if re.search(rx, y, re.I) and r[y] not in (None, "")}
            if m or re.search("meta|元数据", f["path"], re.I): S["meta_rows"].append(dict(file=hit if isinstance(hit, str) else None, stated=v, at=at, values=m)); continue
            nm = next((str(x) for y, x in r.items() if y != k and isinstance(x, str) and x), None)
            if nm:
                o = S["alias"].get(nm); x = dict(stated=v, at=at, status={"exact": "ok", "several": "ambiguous", "missing": "unresolved"}.get(how, how), resolved_to=F(hit)["path"] if isinstance(hit, str) else None, reason="", source=f["path"], candidates=[F(q)["path"] for q in ([hit] if isinstance(hit, str) else hit or [])])
                m = next((m for m in S["moves"] if nfc(v) in (nfc(m["source"]), nfc(m["target"]))), None)
                if m and how != "exact":
                    now = {"done": m["target"], "copied_source_still_present": m["target"], "not_done": m["source"], "not_done_target_conflict": m["source"]}.get(m["actual_status"]); g2 = resolve(now) if now else (None, None)
                    x.update(status="moved" if now else "unresolved", resolved_to=F(g2[0])["path"] if isinstance(g2[0], str) else None, candidates=[F(g2[0])["path"]] if isinstance(g2[0], str) else [], reason=tr("move log op %s, actually %s", "迁移日志第 %s 条，实际状态 %s") % (m["op_id"], m["actual_status"]))
                if o and o["source"] == x["source"] and o["stated"] != v: o.update(status="ambiguous", stated=o["stated"] + " | " + v, candidates=o["candidates"] + x["candidates"], resolved_to=None)
                elif not o: S["alias"][nm] = x
def mentions():
    S["ment"], S["refs"] = {}, []; base = collections.Counter(os.path.basename(F(i)["path"]) for i in lib())
    src = [(i, text(i)) for i, f in S["files"].items() if f["role"] == "admin" or f["role"] == "library" and f["kind"] in ("md", "text", "docx", "json")]
    whole = {j: "\n".join(t for _, t in L) for j, L in src}; dot = re.compile(r"\.[A-Za-z]\w{1,4}\b"); src2 = [(j, L) for j, L in src if dot.search(whole[j])]
    for i in lib():
        p = F(i)["path"]; b = os.path.basename(p); par = p.split("/")[-2] + "/" + b if "/" in p else b
        for j, L in src2:
            if b not in whole[j] or j == i or F(j)["path"].endswith((".csv", ".json")) and F(j)["role"] == "admin": continue
            for at, t in L:
                if p in t or par in t or base[b] == 1 and re.search(r"(?<![\w/])" + re.escape(b), t): S["ment"].setdefault(i, []).append([j, at, t[:180]])
    rx = re.compile(r"\]\(<?([^)>\s]+)>?\)|(?<![\w/.])((?:[\w\-.一-鿿]+/)*[\w\-.一-鿿]+\.(?:md|pdf|csv|tsv|xlsx|docx|pptx|txt|json|png|bib))\b")
    for i, L in src:  # 文档里引用的本库文件：还在不在、在哪里
        for at, t in L if F(i)["role"] == "library" else []:
            for m in rx.finditer(t):
                v = m.group(1) or m.group(2)
                if re.match(r"https?:|mailto:|#", v): continue
                rel = nfc(os.path.normpath(os.path.join(os.path.dirname(F(i)["path"]), v))); h, how = resolve(rel) if any(f["path"] == rel for f in S["files"].values()) else resolve(v)
                if how == "exact" and "/" in v and F(h)["path"] not in (rel, nfc(v)): how = "moved"
                if how: S["refs"].append(dict(id=i, at=at, written=v, status={"exact": "ok", "several": "ambiguous", "missing": "broken"}.get(how, how) if m.group(1) or "/" in v or how != "moved" else "ok", to=h if isinstance(h, str) else None))
def auto(i):
    C, g = S["cand"][i], S["guess"][i]; d = dict(type=g[0], type_basis=g[1], type_at=g[2], ev={}, checked=False, tags=[], note="")
    for k in META:
        c = C[k][0] if C[k] and (g[0] != "unreadable" or C[k][0]["at"].startswith("xmp:")) else None; d[k] = c["value"] if c else None
        if c: d["ev"][k] = [c["at"], c["quote"]]
    if C["parent_doi"]:
        c = C["parent_doi"][0]; d["related_doi"] = c["value"]
        if g[0] in ("supplementary", "correction") and not d["doi"]: d["doi"] = c["value"]; d["ev"]["doi"] = [c["at"], c["quote"]]
    if g[0] in ("supplementary", "correction") and d["doi"]: d["related_doi"] = d["doi"]
    d["tags"] = [dict(tag=c["value"], at=c["at"]) for c in C["tags"]][:8]; d["version"] = C["version"][0]["value"] if C["version"] else None
    return d

# ------------------------------------------------------------ 版本关系
REL = "preprint_of supplement_to correction_to earlier_version_of same_text_other_format same_name_different_content related_undetermined damaged_copy_of".split()
def relate():
    """程序给出的关系；人工（模型）确认过的 confirmed 关系保留。"""
    keep = [r for r in S["rel"] if r.get("by") == "review"]; no = {tuple(x) for x in S.get("norel", [])}; R = []; H = heads(); n = {}; done = {frozenset((r["from"], r["to"])) for r in keep}
    def add(a, b, k, why):
        if frozenset((a, b)) not in done and (a, b) not in no and (b, a) not in no: done.add(frozenset((a, b))); R.append({"from": a, "to": b, "relation": k, "evidence": why, "by": "program"})
    live = [i for i in H if D(i)["type"] != "unreadable"]; ti = {i: sq(D(i)["title"]) for i in live}; at = lambda i, k: "%s %s" % (F(i)["path"], (D(i)["ev"].get(k) or ["-"])[0])
    for i in H:  # 打不开、但内嵌信息里 DOI 相同的，是某篇的残本
        if F(i)["status"] == "damaged" and D(i)["doi"]:
            for j in live:
                if sq(D(j)["doi"]) == sq(D(i)["doi"]) and D(j)["type"] not in ("supplementary", "correction"): add(i, j, "damaged_copy_of", tr("same DOI %s in the embedded metadata of the damaged file (%s)", "损坏文件的内嵌元数据里 DOI 相同：%s（%s）") % (D(i)["doi"], at(i, "doi")))
    num = {i: re.findall(r"\d+", str(D(i)["title"])) for i in live}; full = {}
    def body(i):
        if i not in full: full[i] = sq(" ".join(t for _, t in text(i)))
        return full[i]
    gram = {i: {ti[i][k:k + 3] for k in range(len(ti[i]) - 2)} for i in live}; post = collections.defaultdict(list); [post[ti[i]].append(i) for i in live]; near = {i: set(post[ti[i]]) - {i} for i in live}
    rare = collections.Counter(g for i in live for g in gram[i]); idx = collections.defaultdict(list)
    for i in live:  # 只比较共享少见字串的标题，上千个文件也不必两两比较
        c = {j for g in sorted(gram[i], key=lambda g: rare[g])[:max(4, len(gram[i]) // 5)] for j in idx[g]}
        for j in c:  # 只差编号的不算同一标题
            if ti[i] != ti[j] and min(len(ti[i]), len(ti[j])) > 12 and num[i] == num[j] and len(gram[i] & gram[j]) > .7 * max(len(gram[i]), len(gram[j])) and difflib.SequenceMatcher(None, ti[i], ti[j]).ratio() > .94: near[i].add(j); near[j].add(i)
        for g in gram[i]: idx[g].append(i)
    alike = lambda i, j: j in near[i]
    main = [i for i in live if D(i)["type"] in ("journal_article", "conference_paper", "thesis", "report")] ; allm = main + [i for i in live if i not in main]
    top = {i: sq(" ".join(t for _, t in text(i)[:15])) for i in live}
    for i in live:
        d = D(i); same = [j for j in sorted(near[i], key=lambda j: (j not in main, j)) if len(ti[j]) > 5]
        if d["type"] in ("supplementary", "correction"):
            q = [j for j in allm if j != i and d.get("related_doi") and str(D(j)["doi"]).lower() == d["related_doi"].lower()] or [j for j in allm if j != i and D(j)["type"] != d["type"] and len(ti[j]) > 8 and ti[j] in top[i]]
            if q: add(i, q[0], "supplement_to" if d["type"] == "supplementary" else "correction_to", tr("%s states DOI %s, the DOI of %s", "%s 写明 DOI %s，即 %s 的 DOI") % (F(i)["path"], d["related_doi"], at(q[0], "doi")) if d.get("related_doi") and D(q[0])["doi"] else tr("%s names the title of %s in its first lines", "%s 开头写有 %s 的标题") % (F(i)["path"], F(q[0])["path"]))
        elif d["type"] == "preprint":
            q = [j for j in same if D(j)["type"] in ("journal_article", "conference_paper")]
            if q: add(i, q[0], "preprint_of", tr("same title (%s; %s); %s says “%s”", "标题相同（%s；%s）；%s 写有“%s”") % (at(i, "title"), at(q[0], "title"), d["type_at"], d["type_basis"][:60]))
    vk = lambda i: tuple(int(x) for x in re.findall(r"\d+", str(D(i).get("version") or "")))
    base = collections.defaultdict(list); [base[os.path.basename(F(i)["path"])].append(i) for i in live if D(i)["type"] == "dataset"]; num_ = {i: n for n, i in enumerate(live)}
    for i in live:
        for j in sorted((set(base[os.path.basename(F(i)["path"])]) if D(i)["type"] == "dataset" else near[i]) - {i}, key=num_.get):
            if num_[j] < num_[i]: continue
            a, b = D(i), D(j); pi, pj = F(i)["path"], F(j)["path"]
            if a["type"] != b["type"] or a["type"] in ("supplementary", "correction"): continue
            if a["type"] == "dataset":
                if os.path.basename(pi) != os.path.basename(pj): continue
                A, B = [t for _, t in text(i)], [t for _, t in text(j)]; df = tr("%d vs %d lines, %d in common%s", "%d 行对 %d 行，其中 %d 行相同%s") % (len(A), len(B), len(set(A) & set(B)), tr(", same header", "，表头相同") if A[:1] == B[:1] else tr(", different header", "，表头不同")); nm, by = tr("same file name, ", "文件名相同，") + df, tr("; only the folder name suggests which one is older", "；仅凭文件夹名推断先后")
                if A[:1] != B[:1]: add(i, j, "same_name_different_content", nm); continue
                old = lambda p: bool(re.search(r"(^|/)[^/]*(旧|old|archive|备份|backup|bak)[^/]*(/|$)", p, re.I))
                (add(i, j, "earlier_version_of", nm + by) if old(pi) and not old(pj) else add(j, i, "earlier_version_of", nm + by) if old(pj) and not old(pi) else add(i, j, "same_name_different_content", nm + tr("; no statement of which is current", "；没有写明哪份是现行"))); continue
            if len(ti[i]) < 6 or not alike(i, j): continue
            if body(i) == body(j): add(i, j, "same_text_other_format", tr("text is identical, bytes differ", "文字完全相同，字节不同")); continue
            u, v = vk(i), vk(j); w = "version"
            if u == v or not u or not v: u, v, w = a["year"] or 0, b["year"] or 0, "year"
            if u and v and u != v: o, c = (i, j) if u < v else (j, i); add(o, c, "earlier_version_of", tr("same title; %s %s in %s, %s %s in %s", "标题相同；%s %s 见 %s，%s %s 见 %s") % (w, D(o).get(w), F(o)["path"], w, D(c).get(w), F(c)["path"]))
            else: add(i, j, "related_undetermined", tr("same title, order not stated", "标题相同，没有写明先后"))
    S["rel"] = keep + R; new = {F(r["from"])["path"]: F(r["to"])["path"] for r in S["rel"] if r["relation"] == "earlier_version_of" and r["to"] in S["files"]}
    for v in S["alias"].values():
        if v.get("by") == "review": continue
        if v["status"] == "ok" and v["resolved_to"] in new: v.update(status="points_to_older_version", reason=tr("a later version exists: ", "已有更新的版本：") + new[v["resolved_to"]])
        elif v["status"] == "ambiguous" and any(new.get(c) in v["candidates"] for c in v["candidates"]): v["reason"] = tr("the candidates are versions of one document; latest: ", "候选是同一文档的不同版本，最新的是 ") + next(new[c] for c in v["candidates"] if new.get(c) in v["candidates"])

def differences(a, b, n=5):
    """两个版本里对应但不同的句子（旧、新各一句），只取有实质差别的前几处"""
    def sent(i):
        o = []
        for at, t in text(i):
            for x in re.split(r"(?<=[.!?])\s+(?=[A-Z])|(?<=[。；])", t):
                if len(sq(x)) > 3: o.append((at, E.clean(x)))
        return o[:600]
    A, B = sent(a), sent(b); m = difflib.SequenceMatcher(None, [sq(x) for _, x in A], [sq(x) for _, x in B], autojunk=False); o = []
    for op, i1, i2, j1, j2 in m.get_opcodes():
        if op == "equal" or i2 - i1 > 12 or j2 - j1 > 12: continue
        used = set()
        for p, x in A[i1:i2]:
            q = max(B[j1:j2], key=lambda z: difflib.SequenceMatcher(None, x, z[1]).ratio(), default=None)
            if not q or difflib.SequenceMatcher(None, x, q[1]).ratio() <= .6: o.append(dict(from_text="%s %s" % (p, x[:140]), to_text=tr("(not there)", "（没有）"))); continue
            used.add(q); sq(x) != sq(q[1]) and o.append(dict(from_text="%s %s" % (p, x[:140]), to_text="%s %s" % (q[0], q[1][:140])))
        o += [dict(from_text=tr("(not there)", "（没有）"), to_text="%s %s" % (p, x[:140])) for p, x in B[j1:j2] if (p, x) not in used]
    pair = [x for x in o if not x["from_text"].startswith(("(not", "（没")) and not x["to_text"].startswith(("(not", "（没"))]; return (pair + [x for x in o if x not in pair])[:n]  # 对得上的先列
# ------------------------------------------------------------ 复核
def nxt():
    if S["applied"] is True: P("Next: `$LIB apply '{}'` again to bring the files in line, then `$LIB finish`"); return
    V = collections.Counter(canon(t["tag"]) for i in heads() for t in D(i)["tags"])
    if len(V) > 1 and not S.get("merge"): P("Tags in use: " + "; ".join("%s×%d" % x if x[1] > 1 else x[0] for x in V.most_common(90))); P("If some mean the same thing (other language, abbreviation, singular/plural), merge them first, only true synonyms:  $LIB decide '{\"merge_tags\":{\"kept tag\":[\"variant\",\"variant\"]}}'")
    P("Next: file the copies. Adjust dir, name and unknown to the task's wording, nothing else is needed:\n  $LIB apply '{\"dir\":\"{root}/{type}\",\"name\":\"{author}-{year}-{title}\",\"unknown\":\"unknown\"}'\n  {root} is output/%s; each {…} is filled from the reviewed values; exact copies go to a duplicates/ subfolder." % root())
def cards(a):
    big = len(heads()) > 45 and not a; KEEP = 40 if big else 15  # 每批卡片数
    todo = [F(x)["head"] for x in a if x in S["files"]] if a else [i for i in heads() if not D(i)["checked"]]
    if a:
        [P("%s is not a library file; read it with: $LIB show %s" % (i, i)) for i in todo if not D(i)]; todo = [i for i in todo if D(i)]
        if not todo: return
    names = collections.defaultdict(list); [names[os.path.basename(F(i)["path"])].append(i) for i in heads()]
    if not todo: P("All files are reviewed."); nxt(); return
    if not a: P("REVIEW %d of %d waiting. Values below are program candidates with their location." % (min(KEEP, len(todo)), len(todo)))
    n = 0; S["shown"] = sorted(set(S.get("shown", [])) | set(todo[:KEEP])); save()
    for i in todo[:KEEP]:
        f, d, C = F(i), D(i), S["cand"][i]
        if big and f["status"] == "ok" and not warn(i, names) and d["title"] and d["tags"] and d["year"] and (d["authors"] or d["type"] == "protocol"):  # 文件多时，没有疑点的只占一行
            k = sum(F(j)["head"] == i for j in lib()) - 1; P("%s %s | %s ← “%s” | %s | %s | %s | %s | %s%s" % (i, f["path"], d["type"], d["type_basis"][:36], d["title"], "; ".join(d["authors"] or []) or "null", d["year"], d["doi"] or "null", ", ".join(t["tag"] for t in d["tags"][:5]), " | %d exact copies" % k if k else "")); continue
        cp = [F(j)["path"] for j in lib() if j != i and F(j)["head"] == i]; n += 1
        P("\n%s %s [%s, %s B%s]" % (i, f["path"], f["kind"], f["size"], ", %d p" % f["pages"] if f.get("pages") else "") + (" = exact copy: " + " | ".join(cp) if cp else ""))
        P("  type %s ← %s “%s”" % (d["type"], d["type_at"], d["type_basis"][:70]))
        if f["status"] not in ("ok", "ocr"): P("  cannot be read: %s%s" % (f["status"], "; readable part: " + " / ".join(t[:80] for _, t in text(i)[:3]) if text(i) else "")); continue
        nul = [k for k in META if d[k] is None and not C[k]]; nul and P("  not stated: " + ", ".join(nul))
        for k in META:
            if k in nul: continue
            v = d[k]; o = [c for c in C[k] if c["value"] != v][:2]; P("  %s: %s%s" % (k, "; ".join(v) if isinstance(v, list) else v if v is not None else "null", " ← " + d["ev"][k][0] if d["ev"].get(k) else "") + ("   (also seen: %s)" % "; ".join("%s ← %s" % ("; ".join(c["value"]) if isinstance(c["value"], list) else str(c["value"])[:90], c["at"]) for c in o) if o else ""))
        P("  tags: " + ("; ".join(t["tag"] for t in d["tags"]) or "none found — choose 2-4 terms that occur in the text"))
        W = warn(i, names); W and P("  CHECK: " + " | ".join(W))
        for j, at, t in S["ment"].get(i, [])[:3]: P("  mentioned in %s %s: %s" % (F(j)["path"], at, t[:140]))
        ab = next((k for k, (_, t) in enumerate(text(i)) if E.ABS.match(t)), None); L = text(i); body = " / ".join(t for _, t in (L[ab:ab + 4] if ab is not None else L[1:6])); P("  text: " + body[:260 if n < 40 else 120])
    H = {i for i in todo[:KEEP]}; R = [r for r in S["rel"] if r["from"] in H or r["to"] in H]
    if R: P("\nRELATIONS proposed:"); [(P("  %s %s %s — %s" % (r["from"], r["relation"], r["to"], r["evidence"][:170])), [P("      differs: %s  ⇢  %s" % (x["from_text"][:90], x["to_text"][:90])) for x in differences(r["from"], r["to"], 3)] if len(R) < 7 and r["relation"] in ("preprint_of", "earlier_version_of", "same_name_different_content") else 0) for r in R]
    P("\nRelation names: " + ", ".join(REL[:5] + REL[6:]) + ". Files that only share a name are reported automatically."); P("Now: decide  {\"ok\":[ids that are right as shown],\"fix\":{\"F03\":{\"type\":…,\"title\":…,\"authors\":[…],\"year\":…,\"doi\":null,\"tags\":[…],\"category\":…,\"note\":…}},\"relations\":[[\"F01\",\"preprint_of\",\"F02\",\"evidence\"]],\"drop_relations\":[[\"F01\",\"F02\"]]%s}" % (",\"aliases\":{\"name\":{\"resolved_to\":\"F12\",\"status\":\"resolved\",\"reason\":…}}" if S["alias"] else ""))
def warn(i, names=None):
    f, d = F(i), D(i); W = [f["mismatch"]] if f.get("mismatch") else []; b = os.path.basename(f["path"]); y = re.findall(r"(?<!\d)(?:19|20)\d\d(?![\d]|\.\d)", b)
    if y and d["year"] and int(y[0]) != d["year"]: W.append(tr("file name says %s, document says %s", "文件名写 %s，正文写 %s") % (y[0], d["year"]))
    w = [x for x in re.findall(r"[a-z]{4,}|[\u4e00-\u9fff]{2,}", os.path.splitext(b)[0].lower()) if x not in ("paper", "final", "article", "thesis", "survey", "投稿", "修改稿", "download", "main", "copy", "preprint", "file", "journal", "draft", "supp", "data", "results", "export", "sheet", "thesis", "conf", "corr", "notes", "readme", "protocol", "副本", "论文", "终稿", "定稿", "附件", "旧稿", "最终", "毕业", "总结", "备份", "扫描")]
    body = sq(" ".join(t for _, t in text(i)[:80]))
    hit = lambda x: sq(x) in body or bool(E.HAN.search(x)) and any(x[k:k + 2] in body for k in range(len(x) - 1))
    if w and d["type"] not in ("unreadable", "dataset") and not any(hit(x) for x in w): W.append(tr("file name words (%s) do not occur in the document", "文件名里的词（%s）在正文里没有出现") % ", ".join(w[:3]))
    if names and len(names[b]) > 1: W.append(tr("same name, different content: ", "同名但内容不同：") + ", ".join("%s %s" % (j, F(j)["path"]) for j in names[b] if j != i))
    for r in S["meta_rows"]:
        if r["file"] == i: W += [tr("%s gives %s=%s; the document gives %s", "%s 写的 %s=%s，正文是 %s") % (r["at"], k, str(v)[:60], ("; ".join(d[k]) if isinstance(d.get(k), list) else d.get(k)) and "%s (%s)" % ("; ".join(d[k]) if isinstance(d[k], list) else d[k], (d["ev"].get(k) or ["-"])[0]) or tr("none", "没有写明")) for k, v in r["values"].items() if differs(k, v, d)]
    return W
def differs(k, v, d):
    if k == "authors":
        A = [sq(x.split(",")[0].split()[-1]) for x in (v if isinstance(v, list) else re.split(r"[;；、]", str(v))) if x.strip()]; B = [sq(x) for x in d.get(k) or []]
        return any(not any(a in b for b in B) for a in A) or bool(B) and len(A) != len(B)
    return sq(v) != sq(d.get(k))
def expand(L):  # F03-F09 这样的范围按顺序展开
    o = []
    for x in L if isinstance(L, list) else [L]:
        m = re.match(r"^(F\d+)\s*[-–:]\s*(F\d+)$", str(x)); K = list(S["files"])
        o += [k for k in K[K.index(m.group(1)):K.index(m.group(2)) + 1] if F(k)["role"] == "library"] if m and m.group(1) in K and m.group(2) in K else [k for k in heads() if k in S.get("shown", [])] if x == "all" else [x]
    return o
def locate(i, v):
    """值在原文里的位置；跨行的值也能找到。找不到返回 None。"""
    q = sq(v); L = text(i)
    if not q: return None
    for at, t in L:
        if q in sq(t): return [at, t[:160]]
    J, pos = "", []
    for at, t in L[:400]: pos.append((len(J), at, t)); J += sq(t)
    k = J.find(q)
    if k >= 0: at, t = [(a, t) for p, a, t in pos if p <= k][-1]; return [at, t[:160]]
def decide(a):
    j = stdin_json(a); bad = []; ok = expand(j.get("ok", []))
    for i in ok:
        if i not in S["files"] or not D(i): bad.append("%s: no such library file" % i)
        elif F(i)["head"] not in S.get("shown", []): bad.append("%s: its card has not been shown yet" % i)
        else: D(i)["checked"] = True
    for x in j.get("open", []):
        x = x if isinstance(x, dict) else dict(detail=str(x)); x = dict(kind=x.get("kind", "review_note"), files=[F(z)["path"] if z in S["files"] else z for z in x.get("files", [])], detail=x.get("detail", ""), handling=x.get("handling", "")); S["extra_open"] = [z for z in S.get("extra_open", []) if z["detail"] != x["detail"]] + [x]
    for k, v in (j.get("merge_tags") or {}).items():
        T1 = {sq(t["tag"]) for i in lib() for t in D(i)["tags"]}; v = v if isinstance(v, list) else [v]; no = [x for x in v if sq(x) not in T1]
        S.setdefault("merge", {})[k] = sorted(set(S.get("merge", {}).get(k, [])) | {x for x in v if x not in no}); no and bad.append("merge_tags %s: not used as tags: %s" % (k, ", ".join(no)))
    for i, r in (j.get("roles") or {}).items():
        if i in S["files"] and r in ("library", "admin", "task"):
            F(i)["role"] = r; mentions()
            if r == "library" and F(i)["head"] not in S["dec"]: S["dec"][F(i)["head"]] = auto(F(i)["head"])
        else: bad.append("roles: %s must be library, admin or task" % i)
    for i, x in (j.get("fix") or {}).items():
        if i not in S["files"] or not D(i): bad.append("%s: no such library file" % i); continue
        i = F(i)["head"]; d = D(i); d["checked"] = True
        for k, v in x.items():
            if k in ("category", "note", "version", "type"):
                if k == "type" and v != d["type"]: d["type_basis"] = str(x.get("why") or "set in review (program suggested %s)" % d["type"]); d["type_at"] = "review"
                d[k] = v
            elif k == "tags":
                T0 = []
                for t in v if isinstance(v, list) else re.split(r"\s*[;；,，]\s*", str(v)):
                    t, q = (t[0], t[1]) if isinstance(t, list) and len(t) > 1 else (t, t); w = locate(i, q)
                    if w: T0.append(dict(tag=str(t), at=w[0]))
                    else: bad.append("%s tag “%s” left out: not in the text; use the document's own term or [tag, exact quote]" % (i, t))
                d["tags"] = T0
            elif k in META:
                if v in (None, "", [], "null", "unknown", "未知"): d[k] = None; d["ev"].pop(k, None); continue
                if k == "authors" and isinstance(v, str): v = [z for z in re.split(r"\s*[;；、]\s*", v) if z]
                if k == "year": v = int(re.search(r"\d{4}", str(v)).group()) if re.search(r"\d{4}", str(v)) else None
                w = [locate(i, z) for z in (v if k == "authors" else [v])] if k != "year" else [next(([at, t[:160]] for at, t in text(i) if re.search(r"(?<![\d._])%s(?![\d.]*\d)" % v, E.DOI.sub(" ", t))), None)]; c = next((c for c in S["cand"][i][k] if sq(c["value"]) == sq(v)), None)
                if c: d[k] = v; d["ev"][k] = [c["at"], c["quote"]]
                elif all(w): d[k] = v; d["ev"][k] = w[0]
                else: bad.append("%s %s=%s refused: not stated in the document, kept %s (put outside knowledge into note)" % (i, k, v, d[k]))
            elif k != "why": bad.append("%s: unknown key %s" % (i, k))
    for r in j.get("drop_relations", []): S.setdefault("norel", []).append([F(r[0])["head"], F(r[1])["head"]]); S["rel"] = [z for z in S["rel"] if {z["from"], z["to"]} != {F(r[0])["head"], F(r[1])["head"]}]
    for r in j.get("relations", []):
        r = [r.get("from"), r.get("relation"), r.get("to"), r.get("evidence", "")] if isinstance(r, dict) else list(r) + [""]
        if r[0] not in S["files"] or r[2] not in S["files"]: bad.append("relation %s: unknown file" % r[:3]); continue
        u, v = F(r[0])["head"], F(r[2])["head"]; S["rel"] = [z for z in S["rel"] if {z["from"], z["to"]} != {u, v}] + [{"from": u, "to": v, "relation": r[1], "evidence": r[3] or "set in review", "by": "review"}]
    for k, v in (j.get("aliases") or {}).items():
        v = v if isinstance(v, dict) else dict(resolved_to=v); h = S["files"].get(str(v.get("resolved_to")), {}).get("path") or v.get("resolved_to"); g = resolve(h)[0] if h else None
        if h and not isinstance(g, str): bad.append("alias %s: %s is not a library file" % (k, h)); continue
        S["alias"].setdefault(k, dict(stated=None, at="review", source=None, candidates=[])).update(resolved_to=F(g)["path"] if g else None, status=v.get("status") or ("resolved" if g else "unresolved"), reason=v.get("reason", ""), by="review")
    relate(); save(); fill(); [P("! " + b) for b in bad]; w = [i for i in heads() if not D(i)["checked"]]
    P("saved; %d of %d files reviewed." % (len(heads()) - len(w), len(heads()))); (cards([]) if w and (ok or j.get("fix")) else nxt())

# ------------------------------------------------------------ 命名与归档
BADCH = re.compile(r"[\x00-\x1f<>:\"/\\|?*%\u200b-\u200f]"); RES = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)$", re.I)
STOP = set("a an the of in on for and or to by with from at as its is are using via into".split())
def safe(s, n=80):
    s = re.sub(r"\s+", "-", BADCH.sub(" ", nfc(s)).strip()); s = re.sub(r"[-_]{2,}", "-", s).strip("-. "); cutoff = len(s.encode()) > n
    while len(s.encode()) > n: s = s[:-1]
    if cutoff and "-" in s[n // 2:] and not E.HAN.search(s): s = s[:s.rindex("-")]
    s = s.strip("-. "); return s + "_" if RES.match(s) else s
def short(t):
    if not t: return ""
    if len(E.HAN.findall(t)) > 3: return safe(re.sub(r"[，。、；：:（）()《》“”\s]+", "-", t)[:24])
    A = re.findall(r"[^\s/,:;()\[\]“”\"]+", t); w = [x for x in A if x.lower() not in STOP] if len(A) > 4 else A; return safe("-".join(w[:8]), 80)
def surname(d):
    a = (d["authors"] or [None])[0]
    if not a: return None
    if E.HAN.search(a): return safe(a, 40)
    return safe(a.split(",")[0].split()[-1] if "," in a else a.split()[-1], 40)
def root():
    k = next((k for k, v in S["contract"].items() if kind(k, v) == "library"), None); v = S["contract"].get(k, {}).get("value"); return str(v or k or "library").strip("/").removeprefix("app/output/") if hasattr(str, "removeprefix") else str(v or k or "library").strip("/").replace("app/output/", "")
DULL = re.compile(r"^(新建.*|未命名.*|汇总|数据|表格?|结果|sheet|data|export|tmp|temp|new|untitled|book|results?|run|file|table|x|a)([ _-]*(final|copy|\d+|\(\d+\)))*$", re.I)
def plan():
    R = dict(dir="{root}/{type}", name="{author}-{year}-{title}", unknown="unknown", duplicates="duplicates", types={}, category="uncategorised"); R.update(S["rules"]); used = {}; pl = []
    for i in sorted(lib(), key=lambda i: (F(i)["head"] != i, i)):
        f, d = F(i), D(i); u = R["unknown"]; stem, ext = os.path.splitext(os.path.basename(f["path"])); ext = ext.lower()
        if f.get("mismatch") and f["kind"] in ("pdf", "docx", "xlsx", "html"): ext = "." + f["kind"]
        gen = not d["title"]; t = short(re.sub(r"^\s*%s\s*(年度|年)?" % (d["year"] or "-"), "", d["title"]) if "{year}" in R["name"] else d["title"]) if not gen else safe(stem, 60)
        if gen and d["type"] != "unreadable" and d["tags"] and DULL.match(stem): t = safe("-".join(x["tag"] for x in d["tags"][:3]), 60)  # “新建文本文档”这类名字换成内容词
        par = next((r["to"] for r in S["rel"] if r["from"] == f["head"] and r["relation"] in ("supplement_to", "correction_to")), None)
        if par and D(par)["title"] and sq(D(par)["title"])[:12] not in sq(d["title"]): t = safe(t[:40] + "-for-" + short(D(par)["title"]), 110)
        V = collections.defaultdict(lambda: u, root=root(), type=R["types"].get(d["type"], d["type"]), author=surname(d) or u, year=str(d["year"] or u), title=t or safe(stem, 60) or f["head"], doi=safe(d["doi"] or u), id=f["head"], version=safe(str(d.get("version") or u)), stem=safe(stem, 60), category=safe(d.get("category") or R["category"]), folder="/".join(safe(x) for x in os.path.dirname(f["path"]).split("/") if x), tag=safe(d["tags"][0]["tag"]) if d["tags"] else u, ext=ext.lstrip("."))
        base = R["dir"].format_map(V).strip("/"); nm = safe(R["name"].format_map(V), 160); why = ""
        if nm.lower().endswith(ext): nm = nm[:-len(ext)]
        if f["head"] != i:
            if R["duplicates"] == "skip": pl.append(dict(id=i, source=f["path"], target="", note="duplicate of %s, not copied by rule" % F(f["head"])["path"])); continue
            if R["duplicates"] != "same": base += "/" + R["duplicates"]
        tg = "%s/%s%s" % (base, nm, ext); n = 1
        while nfc(tg).lower() in used:
            o = used[nfc(tg).lower()]; why = tr("name already taken by %s (%s)", "名字已被 %s 占用（%s）") % (F(o)["path"], tr("identical content", "内容相同") if F(o)["head"] == f["head"] else tr("different content", "内容不同")); n += 1; v = d.get("version"); fo = tr("older", "旧版") if any(r["from"] == f["head"] and r["relation"] == "earlier_version_of" for r in S["rel"]) else safe(os.path.basename(os.path.dirname(f["path"]))); tg = "%s/%s-%s%s" % (base, nm, "v" + safe(str(v)) if v and n == 2 else fo if fo and n == 2 else str(n), ext)
        used[nfc(tg).lower()] = i; pl.append(dict(id=i, source=f["path"], target=tg, note=why))
    return pl
def log(act, r, res):
    S["seq"] = S.get("seq", 0) + 1; e = dict(seq=S["seq"], time=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), action=act, id=r["id"], source=r["source"], target=r["target"], sha256=F(r["id"])["sha256"] if r["id"] in S["files"] else "", result=res)
    with open(os.path.join(WORK, "journal.jsonl"), "a", encoding="utf-8") as f: f.write(json.dumps(e, ensure_ascii=False) + "\n")
def journal():
    p = os.path.join(WORK, "journal.jsonl"); return [json.loads(x) for x in open(p, encoding="utf-8") if x.endswith("}\n")] if os.path.exists(p) else []
def raw(i): return os.path.join(IN, F(i)["raw"])
def dest(t):
    p = os.path.realpath(os.path.join(OUT, t))
    if not p.startswith(os.path.realpath(OUT) + os.sep): sys.exit("target leaves the output directory: " + t)
    return os.path.join(OUT, t)
def do_copy(pl):
    c = collections.Counter()
    for r in pl:
        if not r["target"]: c["skipped"] += 1; r["result"] = "skipped"; log("skip", r, r["note"]); continue
        if not F(r["id"])["sha256"]: r["result"] = "failed: source cannot be read"; log("copy", r, r["result"]); c["failed"] += 1; continue
        s = r["result"] = T.place(raw(r["id"]), dest(r["target"]), F(r["id"])["sha256"]); c[s.split(":")[0]] += 1
        if s != "unchanged": log("copy", r, s)
    return c
def intact(): return [F(i)["path"] for i in S["files"] if F(i)["sha256"] and (not os.path.isfile(raw(i)) or T.sha(raw(i)) != F(i)["sha256"])]
def apply(a):
    if a or not sys.stdin.isatty():
        t = " ".join(a) if a else sys.stdin.read()
        if t.strip():
            try: S["rules"].update(json.loads(t))
            except ValueError as e: sys.exit("rules must be JSON, nothing changed: %s" % e)
    old = {r["target"]: r for r in S.get("plan", []) if r["target"]}; relate(); pl = plan(); new = {r["target"]: r for r in pl if r["target"]}; gone = 0
    for t, r in old.items():  # 只清理自己放过、且内容没变的副本
        if (t not in new or F(new[t]["id"])["sha256"] != F(r["id"])["sha256"]) and os.path.isfile(dest(t)) and T.sha(dest(t)) == F(r["id"])["sha256"]: os.remove(dest(t)); log("undo_copy", r, "removed, plan changed"); gone += 1
    S["plan"] = pl; save(); c = do_copy(pl); rt = os.path.join(OUT, root())
    if gone and os.path.isdir(rt): T.prune(rt, OUT)
    S["applied"] = True; support(); drill(); save(); fill()
    P("filed: %s%s; originals changed: %d" % (dict(c), ", %d earlier copies re-placed" % gone if gone else "", len(intact()))); P("recovery test: " + ("passed" if S["drill"]["passed"] else "FAILED") + " — " + "; ".join("%s %s" % (x["step"], x["result"]) for x in S["drill"]["steps"]))
    for r in pl[:40]: P("  %s → %s%s" % (r["id"], r["target"] or "(not copied)", "  ! " + (r["note"] or r["result"]) if r["note"] or r["result"].startswith(("conf", "fail")) else ""))
    if len(pl) > 40: P("  … %d more in catalog.csv" % (len(pl) - 40)); [P("  %s → %s  ! %s" % (r["id"], r["target"], r["note"] or r["result"])) for r in pl[40:] if r["note"] or r["result"].startswith(("conf", "fail"))]
    P("Next: " + ("answer the questions (find / show / answer), then " if [i for i in S["files"] if F(i)["role"] == "task" and re.search("quer|quest|问题", F(i)["path"], re.I)] else "") + "finish")
def support():
    """随交付附带的清单、索引和独立工具"""
    R = os.path.join(OUT, "recovery"); os.makedirs(R, exist_ok=True); shutil.copyfile(T.__file__, os.path.join(R, "library_tool.py"))
    table(os.path.join(R, "manifest.csv"), [dict(id=r["id"], source_path=F(r["id"])["raw"], target_path=r["target"], sha256=F(r["id"])["sha256"], size=F(r["id"])["size"], permissions=F(r["id"])["mode"], modified=F(r["id"]).get("mtime")) for r in S["plan"] if F(r["id"])["sha256"]], ["id", "source_path", "target_path", "sha256", "size", "permissions", "modified"])
    tg = {r["id"]: r["target"] for r in S["plan"]}
    if S["refs"]: table(os.path.join(R, "references.csv"), [dict(document=F(r["id"])["path"], location=r["at"], written=r["written"], status=r["status"], original_file=F(r["to"])["path"] if r["to"] else "", new_path=tg.get(r["to"], "")) for r in S["refs"]], ["document", "location", "written", "status", "original_file", "new_path"])
    ix = dict(documents={}, terms={}); tg = {r["id"]: r["target"] for r in S["plan"]}
    for i in heads():
        d = D(i); G = list(dict.fromkeys(canon(t["tag"]) for t in d["tags"])); ix["documents"][i] = dict(target_path=tg.get(i), source_path=F(i)["path"], title=d["title"], type=d["type"], year=d["year"], tags=G)
        for at, t in ([["metadata", " ".join([d["title"] or ""] + (d["authors"] or []) + [str(d["year"] or ""), d["doi"] or ""] + [t["tag"] for t in d["tags"]] + G)], ["file name", os.path.basename(F(i)["path"])]] + text(i)[:3000]):
            for w in set(T.terms(t)):
                p = ix["terms"].setdefault(w, {}).setdefault(i, [])
                if len(p) < 12: p.append(at)
    ix["terms"] = {k: ix["terms"][k] for k in sorted(ix["terms"])}
    with open(os.path.join(R, "search_index.json"), "w", encoding="utf-8") as f: json.dump(ix, f, ensure_ascii=False)
def drill():
    """真的撤销一次再恢复：撤销 → 核对原件与残留 → 只恢复一半当作中断 → 续跑 → 核对；另把整理后的库按原路径还原到临时目录比对。"""
    R = T.rows(os.path.join(OUT, "recovery")); st = []; good = True; S["runs"] = S.get("runs", 0) + 1  # 每次归档后都重做一遍
    def step(n, ok, res): nonlocal good; good &= bool(ok); st.append(dict(step=n, result=res, ok=bool(ok), time=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))); log("recovery_test", dict(id="ALL", source="", target=root()), "run %d, %s: %s" % (S["runs"], n, res))
    if not R: S["drill"] = dict(passed=False, steps=[dict(step="none", result="nothing was filed", ok=False)]); return
    n = len(R); v = list(T.verify(R, OUT).values()); step("verify", v.count("ok") == n, "%d/%d hashes match" % (v.count("ok"), n))
    big = sum(int(r["size"]) for r in R) > 2e9; tmp = os.path.join(WORK, "rebuilt")
    if not big:
        shutil.rmtree(tmp, ignore_errors=True); e = T.export(R, OUT, tmp); k = sum(os.path.isfile(os.path.join(tmp, r["source_path"])) and T.sha(os.path.join(tmp, r["source_path"])) == r["sha256"] for r in R); shutil.rmtree(tmp, ignore_errors=True); step("rebuild original tree from the organised copy", k == n, "%d/%d original paths rebuilt with matching hashes" % (k, n))
    v = T.undo(R, OUT); left = sum(os.path.exists(os.path.join(OUT, r["target_path"])) for r in R); step("undo", not left and not intact(), "%d copies removed, %d left, originals unchanged" % (list(v.values()).count("removed"), left))
    h = T.redo(R[:n // 2], OUT, IN); step("redo, stopped half-way", all(x == "copied" for x in h.values()), "%d/%d restored" % (len(h), n))
    v = list(T.redo(R, OUT, IN).values()); step("resume", v.count("copied") + v.count("unchanged") == n, "%d restored, %d already there" % (v.count("copied"), v.count("unchanged")))
    v = list(T.verify(R, OUT).values()); step("verify again", v.count("ok") == n, "%d/%d hashes match" % (v.count("ok"), n)); S["drill"] = dict(passed=good, steps=st)

# ------------------------------------------------------------ 检索与问答
def find(a):
    p = os.path.join(OUT, "recovery", "search_index.json")
    if not os.path.exists(p): sys.exit("run apply first (it builds the index)")
    q = " ".join(a); H = T.search(json.load(open(p, encoding="utf-8")), q, 5); S.setdefault("searches", []).append(dict(query=q, hits=[h[1]["id"] for h in H])); save()
    for s, d, at in H:
        L = dict(map(tuple, text(d["id"]))); P("%s %s  score %s" % (d["id"], d["source_path"], s)); [P("   %s: %s" % (x, L[x][:240])) for x in at if x in L]
    H or P("no hit; that is evidence the library does not contain it (also try synonyms)")
def show(a):
    L = text(a[0]); s = int(a[1]) if len(a) > 1 else 1; n = int(a[2]) if len(a) > 2 else 40; P(F(a[0])["path"], "lines %d-%d of %d" % (s, min(s + n - 1, len(L)), len(L))); [P("  %s %s" % (x, t[:400])) for x, t in L[s - 1:s - 1 + min(n, 120)]]
def answer(a):
    bad = []
    for x in stdin_json(a):
        e = []
        for q in x.get("quotes", []):
            i, t = q[0], q[1]; w = locate(i, t) if i in S["files"] else None
            if w: e.append(dict(source=F(i)["path"], location=w[0], quote=str(t)[:300], target=next((r["target"] for r in S.get("plan", []) if r["id"] == i), None)))
            else: bad.append("%s: quote not found in %s: %s" % (x.get("id"), i, str(t)[:80]))
        S["answers"] = [y for y in S["answers"] if y["id"] != x["id"]] + [dict(id=x["id"], answer=x.get("answer"), found=x.get("found", bool(e)), evidence=e, note=x.get("note", ""))]
    S["answers"].sort(key=lambda y: str(y["id"])); save(); fill(); [P("! " + b) for b in bad]; P("answers saved: %s. Next: finish" % ", ".join("%s(%s)" % (y["id"], "%d quotes" % len(y["evidence"]) if y["evidence"] else "no evidence") for y in S["answers"]))
def setf(a): S["sets"][a[0]] = stdin_json(a[1:]); save(); fill(); P("saved field " + a[0] + ("" if a[0] in S["contract"] else " (note: not a contract field)"))

# ------------------------------------------------------------ 交付
KIND = [("reconcile", r"reconcil|migration|迁移"), ("duplicates", r"dup|重复"), ("aliases", r"alias|别名"), ("answers", r"answer|quer|question|search_result|retrieval|qa\b|问答"), ("versions", r"version|relation|lineage|版本"), ("tags", r"tag|vocab|keyword|标签"), ("index", r"index|索引"),
        ("unresolved", r"unresol|unproc|not_proc|pending|open_|conflict|skip|fail|exception|issue|uncertain|limitation|未处理|冲突"), ("operations", r"operation|change|(^|_)logs?(_|$)|action|journal|操作|日志"), ("report", r"report|readme|guide|handover|handoff|summary"), ("records", r"inventory|catalog|record|metadata|manifest|document|file|table|清单")]
def kind(k, v):
    t = str(v.get("type", "")).lower()
    if t in ("path", "string", "str", "directory", "dir", "") and re.search(r"librar|^lib|repo(?!rt)|root|folder|director|organi[sz]ed|归档|目录", k, re.I) and not re.search(r"index|log|operation|manifest", k, re.I): return "library"
    if re.search(r"recover|rollback|undo|restor|revert|恢复|回滚|撤销", k, re.I): return "recovery"
    if re.search(r"status|状态", k, re.I): return "status"
    return next((n for n, rx in KIND if re.search(rx, k, re.I)), None)
def skeleton():
    e = {"list": [], "array": [], "object": {}, "dict": {}}; r = {"case_id": S["case_id"]}; r.update({k: e.get(str(v.get("type")).lower()) for k, v in S["contract"].items()})
    for k, v in S["contract"].items():
        if kind(k, v) == "status": r[k] = dict(state="in_progress", not_done=["all steps; nothing has been filed yet"])
    dump(os.path.join(OUT, "result.json"), r)
def rename(d): m = S["rules"].get("fields") or {}; return {m.get(k, k): v for k, v in d.items()}
def unread(st):
    W = {"locked": ("encrypted; an empty password was tried and refused, no password was provided", "加密；用空密码试过，打不开，也没有提供密码"), "damaged": ("the reader could not parse it: damaged or incomplete file", "读取程序无法解析：文件损坏或不完整"), "empty": ("empty file, 0 bytes", "空文件，0 字节"),
         "no-text": ("image only, no text layer; " + ("OCR gave nothing" if shutil.which("tesseract") else "no OCR program is installed here"), "只有图像，没有文本层；" + ("OCR 没有得到文字" if shutil.which("tesseract") else "这台机器没有装 OCR 程序")),
         "no-permission": ("no read permission", "没有读取权限"), "unsupported": ("format cannot be read here", "当前环境读不了这种格式"), "no-pdf-tool": ("no PDF reader available", "没有可用的 PDF 读取工具")}
    return tr(*W.get(st, (st, st)))
def canon(t): return next((k for k, v in S.get("merge", {}).items() if sq(t) in map(sq, v)), t)
def conflicts():
    U = []; tg = {r["id"]: r for r in S.get("plan", [])}; nm = collections.defaultdict(list); [nm[os.path.basename(F(i)["path"]).lower()].append(i) for i in heads()]
    add = lambda k, fs, what, act: U.append(dict(kind=k, files=[F(x)["path"] for x in fs], detail=what, handling=act))
    for i in lib():
        f = F(i); d = D(i)
        if f["status"] not in ("ok", "ocr"): add("unreadable", [i], unread(f["status"]), tr("filed unchanged; metadata only from embedded fields, otherwise unknown; get a readable copy" if f["sha256"] else "not copied", "原样归档，元数据只取内嵌信息，没有就留空；需要重新获取可读版本" if f["sha256"] else "未复制"))
        if f["status"] == "ocr": add("ocr_text", [i], tr("text comes from OCR", "文字来自 OCR 识别"), tr("check by eye", "需人工核对"))
        if f.get("mismatch") and f["kind"] != "empty": add("extension_mismatch", [i], f["mismatch"], tr("typed by content", "按内容判断类型"))
        if f["head"] == i:
            for w in warn(i):
                if w == f.get("mismatch"): continue
                add("metadata_table_conflict" if re.search(r" (gives|写的) \w+=", w) else "file_name_hint" if re.search("do not occur|没有出现", w) else "misleading_file_name", [i], w, tr("only a hint, may be harmless", "只是提示，不一定有问题") if re.search("do not occur|没有出现", w) else tr("document text was used", "以文件正文为准"))
            mis = [k for k in META if d[k] is None and (k != "doi" or d["type"] == "journal_article")] if d["type"] in ("journal_article", "conference_paper", "thesis", "preprint", "report") else []
            if mis: add("missing_metadata", [i], tr("not stated in the document: ", "文件里没有写明：") + ", ".join(mis), tr("left null", "填 null"))
            if d.get("note"): add("note", [i], d["note"], "")
        r = tg.get(i, {})
        if str(r.get("result", "")).startswith(("conflict", "failed")): add("filing_failed", [i], r["result"], tr("not filed", "未归档"))
        elif r.get("note"): add("name_collision", [i], r["note"], tr("suffix added, nothing overwritten", "加后缀区分，没有覆盖"))
    for n, x in nm.items():
        if len(x) > 1: add("same_name_different_content", x, tr("same file name, different SHA-256", "文件名相同，SHA-256 不同"), tr("both kept", "都保留"))
    x = [i for i in heads() if D(i)["type"] in ("notes", "protocol", "other") and not D(i)["year"]]
    if x: add("missing_metadata", x, tr("no year stated in the document", "文件里没有写年份"), tr("left null", "填 null"))
    for r in S["rel"]:
        if r["relation"] == "related_undetermined" or re.search("only the folder name|仅凭文件夹名", r["evidence"]): add("version_order_uncertain", [r["from"], r["to"]], r["evidence"], tr("both kept, order needs a person", "都保留，先后顺序待人确认"))
    for r in S["rel"]:
        if r["relation"] == "correction_to" and corrected(r["from"]): add("correction_applies", [r["from"], r["to"]], " / ".join(corrected(r["from"])), tr("the article still holds the uncorrected text; read both together", "正文文件仍是更正前的内容，两份要一起看"))
    for r in S["refs"]:
        if r["status"] != "ok": add("reference_" + r["status"], [r["id"]], "%s: %s" % (r["at"], r["written"]), tr("now ", "现为 ") + F(r["to"])["path"] if r["to"] else tr("no such file in the library", "资料库里没有这个文件"))
    for r in S["meta_rows"]:
        if not r["file"]: add("metadata_row_without_file", [], "%s: %s" % (r["at"], r["stated"]), tr("no single matching file", "找不到唯一对应的文件"))
    seen = {F(r["file"])["head"] for r in S["meta_rows"] if r["file"]}; lack = [i for i in heads() if i not in seen]
    if seen and lack: add("not_in_metadata_table", lack, tr("the metadata table has no row for these files", "元数据表没有收录这些文件"), tr("see catalog.csv for the values read from the documents", "从正文读出的值见 catalog.csv"))
    for y in S["answers"]:
        if not y["found"]: U.append(dict(kind="question_without_answer", files=[], detail="%s: %s" % (y["id"], y["answer"]), handling=y["note"]))
    U += S.get("extra_open", [])
    for k, v in S["alias"].items():
        if v["status"] not in ("ok", "resolved"): U.append(dict(kind="alias_" + v["status"], files=v["candidates"], detail="%s → %s (%s)" % (k, v["stated"], v["at"]), handling=v["reason"] or (tr("now at ", "现在位于 ") + v["resolved_to"] if v["resolved_to"] else tr("left unresolved", "未能对应"))))
    for m in S["moves"]:
        if m["actual_status"] != "done": U.append(dict(kind="migration_" + m["actual_status"], files=[m["source"], m["target"]], detail=tr("op %s logged as %s: %s", "第 %s 条，日志写 %s：%s") % (m["op_id"], m["logged_status"], m["evidence"]), handling=tr("original left as is; the organised copy holds every surviving file", "原件未动；整理后的副本包含所有现存文件") if m["actual_status"] != "lost" else tr("file is missing; restore it from backup", "文件缺失，需从备份找回")))
    return U
def corrected(i): return ["%s %s" % (at, t[:240]) for at, t in text(i) if re.search(r"应为|改为|更正为|误写|should (read|be)|instead of|corrected (to|value)|incorrect|was (wrong|misprinted)", t, re.I)][:6]
def blocks():
    pl = {r["id"]: r for r in S.get("plan", [])}; path = lambda i: F(i)["path"]; B = {}; rec = []
    for i in lib():
        f, d, p = F(i), D(i), pl.get(i, {}); done = p.get("result") in ("copied", "unchanged"); x = dict(id=i, source_path=f["path"], sha256=f["sha256"], target_path=p.get("target") if done else None, doc_type=d["type"], title=d["title"], authors=d["authors"] or [], year=d["year"], doi=d["doi"], tags=list(dict.fromkeys(canon(t["tag"]) for t in d["tags"])))
        if d.get("related_doi"): x["related_doi"] = d["related_doi"]; x["doi_note"] = tr("the document states the DOI of its main article", "文件写的是正文论文的 DOI")
        if d.get("version"): x["version"] = d["version"]
        if d.get("category"): x["category"] = d["category"]
        x["evidence"] = dict({k: "%s “%s”" % (v[0], v[1][:70]) for k, v in d["ev"].items()}, doc_type="%s “%s”" % (d["type_at"], d["type_basis"][:70]), **({"tags": ", ".join(dict.fromkeys(t["at"] for t in d["tags"]))} if d["tags"] else {}))
        if f["status"] not in ("ok", "ocr"): x["evidence"]["doc_type"] = unread(f["status"]) + ("; " + f["mismatch"] if f.get("mismatch") else "") + ("; " + " / ".join(t[:80] for _, t in text(i)[:2]) if text(i) else "")
        if f["head"] != i: x["duplicate_of"] = path(f["head"])
        x.update(file_type=f["kind"], size=f["size"], permissions=f["mode"], modified=f.get("mtime"), read_status=f["status"], status=("filed" if done else p.get("result") or "not_filed") + ("" if d["checked"] else ", metadata not reviewed")); rec.append(rename(x))
    B["records"] = rec; G = collections.defaultdict(list); [G[F(i)["head"]].append(i) for i in lib()]
    B["duplicates"] = [dict(files=[path(j) for j in g], keep=path(h), sha256=F(h)["sha256"], basis=tr("identical SHA-256; copies are kept in a duplicates folder, nothing deleted", "SHA-256 相同；副本放在 duplicates 文件夹，没有删除")) for h, g in G.items() if len(g) > 1]
    B["versions"] = [{"from": path(r["from"]), "to": path(r["to"]), "relation": r["relation"], "evidence": r["evidence"], "decided_by": r["by"], **({"corrected_text": x} if r["relation"] == "correction_to" and (x := corrected(r["from"])) else {}), **({"differences": x} if r["relation"] in ("preprint_of", "earlier_version_of", "same_name_different_content", "related_undetermined") and (x := differences(r["from"], r["to"])) else {})} for r in S["rel"]]
    if not any(kind(k, v) == "duplicates" for k, v in S["contract"].items()): B["versions"] += [{"from": path(i), "to": path(F(i)["head"]), "relation": "exact_duplicate_of", "evidence": "SHA-256 " + F(i)["sha256"], "decided_by": "program"} for i in lib() if F(i)["head"] != i]
    B["aliases"] = [dict(alias=k, stated_path=v["stated"], resolved_to=v["resolved_to"], status=v["status"], candidates=v["candidates"], reason=v["reason"] or "%s: %s" % (v["at"], {"ok": tr("the stated path exists", "表中写的路径存在"), "moved": tr("nothing at the stated path; the only file with that name is elsewhere", "表中写的路径没有文件，同名文件只有另一处这一份"), "ambiguous": tr("several files fit", "有几个文件都对得上"), "unresolved": tr("nothing at the stated path and no file with that name", "表中写的路径没有文件，全库也没有同名文件")}.get(v["status"], v["status"])), target_path=next((r["target"] for r in S.get("plan", []) if F(r["id"])["path"] == v["resolved_to"]), None)) for k, v in S["alias"].items()]
    B["answers"] = [dict(id=y["id"], answer=y["answer"], source=y["evidence"][0]["source"] if y["evidence"] else None, location=y["evidence"][0]["location"] if y["evidence"] else None, evidence=y["evidence"], found_in_library=y["found"], note=y["note"]) for y in S["answers"]]
    V = {}
    for i in lib():
        for t in D(i)["tags"]: c = canon(t["tag"]); e = V.setdefault(sq(c), dict(tag=c, files=[], merged_from=[])); path(i) in e["files"] or e["files"].append(path(i)); t["tag"] != e["tag"] and t["tag"] not in e["merged_from"] and e["merged_from"].append(t["tag"])
    B["tags"] = sorted(V.values(), key=lambda e: (-len(e["files"]), e["tag"])); B["reconcile"] = S["moves"]; B["unresolved"] = conflicts()
    B["operations"] = journal(); dr = S["drill"] or dict(passed=False, steps=[])
    B["recovery"] = dict(tested=bool(S["drill"]), passed=dr["passed"], steps=dr["steps"], originals_unchanged=S["applied"] and not intact(), manifest="recovery/manifest.csv", tool="recovery/library_tool.py", how_to=dict(check="python3 recovery/library_tool.py verify", undo="python3 recovery/library_tool.py undo", redo="python3 recovery/library_tool.py redo --source <input directory>", rebuild_original_tree="python3 recovery/library_tool.py export <new directory>"))
    B["index"] = json.load(open(os.path.join(OUT, "recovery", "search_index.json"), encoding="utf-8")) if S["applied"] else {}; n = len(rec); fl = sum(r.get("result") in ("copied", "unchanged") for r in pl.values()); rv = sum(D(i)["checked"] for i in lib()); q = [i for i in S["files"] if F(i)["role"] == "task" and re.search("quer|quest|问题", F(i)["path"], re.I)]
    nq = sum(len(rows_of(i)) for i in q); todo = [m for ok, m in ((fl == n, tr("%d of %d files are not filed", "%d / %d 个文件没有归档") % (n - fl, n)), (rv == n, tr("%d files carry unreviewed program candidates", "%d 个文件的元数据是程序候选，未复核") % (n - rv)), (dr["passed"], tr("recovery test not passed", "恢复演练未通过")), (len(S["answers"]) >= nq, tr("%d of %d questions answered", "%d / %d 个问题已回答") % (len(S["answers"]), nq))) if not ok]
    nr = [path(i) for i in lib() if F(i)["status"] not in ("ok", "ocr")]; lost = [m["source"] for m in S["moves"] if m["actual_status"] == "lost"]
    exc = ([tr("content not read, filed as is: ", "内容没有读出，原样归档：") + ", ".join(nr[:20])] if nr else []) + ([tr("missing from the library, not recovered: ", "资料库里已丢失，没有找回：") + ", ".join(lost)] if lost else [])
    B["status"] = dict(state="partial" if todo else "complete_with_open_items" if B["unresolved"] else "complete", done=[tr("%d files listed with SHA-256, permissions and size", "%d 个文件已清点（SHA-256、权限、大小）") % n, tr("%d files filed and hash-checked", "%d 个文件已归档并核对哈希") % fl] + ([tr("undo, interrupted redo and resume were run on the real output", "在真实输出上做过撤销、中断续做和恢复")] if dr["passed"] else []), not_done=todo + exc, content_not_read=[path(i) for i in lib() if F(i)["status"] not in ("ok", "ocr")], open_items=len(B["unresolved"]), originals_changed=len(intact()))
    B["library"] = root(); B["report"] = "README.md"; return B
def fill():
    B = blocks(); r = {"case_id": S["case_id"]}; miss = []; C = S["contract"] or {k: {} for k in ("library", "inventory", "duplicates", "version_relations", "operation_log", "recovery", "unresolved", "result_status")}
    cols = dict(records=list(dict.fromkeys(k for x in B["records"] for k in x)), operations=["seq", "time", "action", "id", "source", "target", "sha256", "result"])
    for k, v in C.items():
        t = str(v.get("type", "")).lower(); kd = kind(k, v); b = B.get(kd)
        if k in S["sets"]: r[k] = S["sets"][k]; continue
        if kd is None or b is None: r[k] = [] if t in ("list", "array") else {} if t in ("object", "dict") else None; miss.append(k); continue
        if kd in ("library", "report"): r[k] = b if t not in ("object", "dict", "list", "array") else ({"path": b, "files": len(B["records"])} if t[0] in "od" else [b])
        elif t in ("path", "string", "str", "file"):
            val = str(v.get("value") or "%s.%s" % (k, "csv" if kd in cols else "json")).replace("/app/output/", "").strip("/"); p = dest(val); r[k] = val
            table(p, b, cols[kd]) if val.endswith(".csv") and kd in cols else dump(p, b)
        elif t in ("list", "array"): r[k] = b if isinstance(b, list) else [b]
        elif t in ("object", "dict"): r[k] = b if isinstance(b, dict) else {"items": b, "count": len(b)}
        else: r[k] = b
        if b in ([], {}) and kd in ("answers", "aliases") and k not in miss: miss.append(k)
    for k, v in S["sets"].items(): r.setdefault(k, v)
    if miss:
        for k, v in C.items():
            if kind(k, v) == "status" and k not in S["sets"]: r[k] = dict(r[k], state="partial", not_done=r[k]["not_done"] + [tr("fields still empty: ", "仍为空的字段：") + ", ".join(miss)])
    J = lambda x: json.dumps(x, ensure_ascii=False)
    with open(os.path.join(OUT, "result.json.tmp"), "w", encoding="utf-8") as f: f.write("{\n" + ",\n".join(" %s: %s" % (J(k), "[\n  " + ",\n  ".join(map(J, v)) + "\n ]" if isinstance(v, list) and v else J(v)) for k, v in r.items()) + "\n}\n")
    os.replace(os.path.join(OUT, "result.json.tmp"), os.path.join(OUT, "result.json")); table(os.path.join(OUT, "catalog.csv"), B["records"], cols["records"]); readme(B, r); return B, miss, r
def readme(B, r):
    c = collections.Counter(x.get("doc_type", x.get((S["rules"].get("fields") or {}).get("doc_type"))) for x in B["records"]); st = B["status"]; L = ["# " + tr("Library handover", "资料库交接说明"), "", tr("State: ", "状态：") + st["state"], ""] + ["- " + x for x in st["done"]] + ["- " + tr("NOT done: ", "未完成：") + x for x in st["not_done"]]
    L += ["", "## " + tr("Contents", "内容"), "", tr("| type | files |", "| 类型 | 文件数 |"), "|-|-|"] + ["| %s | %d |" % x for x in sorted(c.items(), key=lambda x: (-x[1], str(x[0])))]
    L += ["", tr("`catalog.csv` lists every file: original path, new path, hash, metadata and where each value was read.", "`catalog.csv` 逐个列出文件：原路径、新路径、哈希、元数据和每个值的出处。"), tr("Naming rule: ", "命名规则：") + "`%s/%s`" % (S["rules"].get("dir", "{root}/{type}"), S["rules"].get("name", "{author}-{year}-{title}")) + tr("; missing values are written as ", "；缺失值写作 ") + "`%s`" % S["rules"].get("unknown", "unknown")]
    L += ["", "## " + tr("Versions and duplicates", "版本与重复"), ""] + ["- %s — **%s** → %s (%s)" % (x["from"], x["relation"], x["to"], x["evidence"][:140]) for x in B["versions"][:60]] + ["- %s: %s" % (tr("identical", "完全相同"), " = ".join(x["files"])) for x in B["duplicates"][:60]]
    L += ["", "## " + tr("Open items", "待处理与冲突"), ""] + ["- [%s] %s %s%s" % (x.get("kind", "note"), ", ".join(x.get("files", [])), x.get("detail", ""), " → " + x["handling"] if x.get("handling") else "") for x in B["unresolved"][:80]]
    L += ["", "## " + tr("Check, undo, search", "核对、撤销、检索"), "", "```", *B["recovery"]["how_to"].values(), "python3 recovery/library_tool.py search <words>", "```", ""]
    with open(os.path.join(OUT, "README.md"), "w", encoding="utf-8") as f: f.write("\n".join(L))
def status(): w = [i for i in heads() if not D(i)["checked"]]; P("command: %s; files %d, to review %d, applied %s, answers %d" % (os.path.join(WORK, "lib"), len(lib()), len(w), S["applied"], len(S["answers"]))); cards([]) if w else nxt()
def finish(a):
    if S["applied"]: relate(); stale = S["applied"] is not True or [(r["id"], r["target"]) for r in S["plan"]] != [(r["id"], r["target"]) for r in plan()]; stale and (P("filing again so the library matches the decisions"), apply(["{}"]))
    save(); B, miss, r = fill(); s = next((r[k] for k, v in S["contract"].items() if kind(k, v) == "status"), B["status"]); P("result.json saved, state: %s" % s.get("state")); [P("  not done: " + x) for x in s.get("not_done", [])]
    if miss: P("EMPTY FIELDS, fill each with: set FIELD <JSON → " + ", ".join(miss))
    P("files %d, duplicates %d groups, relations %d, open items %d, tags %d, originals changed %d" % (len(B["records"]), len(B["duplicates"]), len(B["versions"]), len(B["unresolved"]), len(B["tags"]), len(intact())))
    [P("  open: [%s] %s %s" % (x.get("kind"), ", ".join(x.get("files", []))[:120], x.get("detail", "")[:140])) for x in B["unresolved"][:25]]
def main(a):
    if {"-h", "--help"} & set(a): print(__doc__); return
    if a and a[0] == "start": return start(a[1:])
    w = os.environ.get("RESLIB_STATE") or "/app/work/library"
    if a and a[0] == "--state": w = a[1]; a = a[2:]
    C = dict(cards=cards, decide=decide, apply=apply, find=find, show=show, answer=answer, set=setf, finish=finish, status=lambda a: status())
    if not a or a[0] not in C: sys.exit(__doc__)
    if not os.path.exists(os.path.join(w, "state.json")): sys.exit("run start first")
    load(w); C[a[0]](a[1:])
if __name__ == "__main__": main(sys.argv[1:])
