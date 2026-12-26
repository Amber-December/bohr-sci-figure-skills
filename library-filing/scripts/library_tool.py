#!/usr/bin/env python3
"""整理后的资料库附带的工具：核对、撤销、重做、还原原目录、检索。只用标准库，不依赖 Skill。
和 manifest.csv、search_index.json 放在同一目录；manifest.csv 的 source_path 相对资料库原目录，target_path 相对交付目录（默认是本目录的上一级）。

  python3 library_tool.py verify                 核对每个目标文件的哈希
  python3 library_tool.py undo                   删除整理出的副本；内容被人改过的不删，只报告
  python3 library_tool.py redo --source 原目录    按清单重新归档，可在中断后重复执行
  python3 library_tool.py export 新目录           用整理后的库按原路径、原文件名重建一份原目录
  python3 library_tool.py search 关键词 …         检索，返回文件和位置"""
import csv, hashlib, json, os, re, shutil, sys, unicodedata
HERE = os.path.dirname(os.path.abspath(__file__))
def sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""): h.update(b)
    return h.hexdigest()
def rows(here=HERE):
    with open(os.path.join(here, "manifest.csv"), encoding="utf-8-sig", newline="") as f: return [r for r in csv.DictReader(f) if r["target_path"]]
def place(src, dst, want):
    """复制一个文件：先写临时文件，核对哈希后才换成正式名字；目标已有别的内容时绝不覆盖。"""
    if os.path.lexists(dst):
        return "unchanged" if os.path.isfile(dst) and sha(dst) == want else "conflict: target exists with other content, left as is"
    if not os.path.isfile(src): return "failed: source missing"
    os.makedirs(os.path.dirname(dst), exist_ok=True); tmp = os.path.join(os.path.dirname(dst), ".part-" + want[:16])
    try:
        shutil.copyfile(src, tmp)
        if sha(tmp) != want: os.remove(tmp); return "failed: content differs from the recorded hash"
        st = os.stat(src); os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns)); os.replace(tmp, dst); return "copied"
    except OSError as e:
        if os.path.exists(tmp): os.remove(tmp)
        return "failed: " + type(e).__name__
def prune(root, keep):
    for d, _, _ in sorted(os.walk(root), reverse=True):
        if os.path.abspath(d) != os.path.abspath(keep) and not os.listdir(d): os.rmdir(d)
def verify(R, out): return {r["target_path"]: "ok" if os.path.isfile(os.path.join(out, r["target_path"])) and sha(os.path.join(out, r["target_path"])) == r["sha256"] else "missing" if not os.path.exists(os.path.join(out, r["target_path"])) else "changed" for r in R}
def undo(R, out):
    v = verify(R, out)
    for t, s in v.items():
        if s == "ok": os.remove(os.path.join(out, t)); v[t] = "removed"
        elif s == "changed": v[t] = "kept: content was changed after filing"
    for top in {t.split("/")[0] for t in v}:
        if os.path.isdir(os.path.join(out, top)): prune(os.path.join(out, top), out)
    return v
def redo(R, out, source): return {r["target_path"]: place(os.path.join(source, r["source_path"]), os.path.join(out, r["target_path"]), r["sha256"]) for r in R}
def export(R, out, dest): return {r["source_path"]: place(os.path.join(out, r["target_path"]), os.path.join(dest, r["source_path"]), r["sha256"]) for r in R}
def terms(s):
    s = unicodedata.normalize("NFKC", s).lower(); w = re.findall(r"[a-z0-9][a-z0-9.\-+]*[a-z0-9]|[a-z0-9]", s)
    for h in re.findall(r"[\u4e00-\u9fff]+", s): w += [h[i:i + 2] for i in range(len(h) - 1)] or [h]
    return w
def search(ix, q, n=8):
    """按命中的不同词数、词的稀有程度排序；返回 [(分数, 文件条目, [位置…])]"""
    import math
    T = list(dict.fromkeys(terms(q))); N = max(1, len(ix["documents"])); S = {}
    for t in T:
        P = ix["terms"].get(t, {})
        for d, at in P.items(): s = S.setdefault(d, [0, {}]); w = math.log(1 + N / len(P)); s[0] += w; [s[1].__setitem__(a, s[1].get(a, 0) + w) for a in at]
    return [(round(s, 2), dict(ix["documents"][d], id=d), sorted(A, key=lambda a: -A[a])[:5]) for d, (s, A) in sorted(S.items(), key=lambda x: (-x[1][0], x[0]))[:n]]
def main(a):
    if not a or a[0] not in ("verify", "undo", "redo", "export", "search"): print(__doc__); return 2
    out = os.path.dirname(HERE)
    if a[0] == "search":
        for s, d, at in search(json.load(open(os.path.join(HERE, "search_index.json"), encoding="utf-8")), " ".join(a[1:])): print("%.2f  %s  (%s)  at %s" % (s, d["target_path"], d["title"], ", ".join(at)))
        return 0
    R = rows(); v = verify(R, out) if a[0] == "verify" else undo(R, out) if a[0] == "undo" else redo(R, out, a[a.index("--source") + 1]) if a[0] == "redo" else export(R, out, a[1])
    c = {}
    for k, s in v.items():
        c[s] = c.get(s, 0) + 1
        if s not in ("ok", "removed", "copied", "unchanged"): print(s, k)
    print(json.dumps(c, ensure_ascii=False)); return 0 if set(c) <= {"ok", "removed", "copied", "unchanged"} else 1
if __name__ == "__main__": sys.exit(main(sys.argv[1:]))
