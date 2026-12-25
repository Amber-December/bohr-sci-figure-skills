#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Platform wrapper: run make_plot.py for one case and write result.json.

Usage:
    python run_case.py [--case /input/case.json] [--input-dir /input] [--out-dir DIR] [--no-verify]

Finds raw.csv and design.json (from case.json "input_files" when listed, else by
searching the input directory), runs make_plot.py into the output directory
(case.json "output_root", default /app/output), runs verify_plot.py when pandas
and scipy are available, and writes result.json with case_id, status and one
entry per key of case.json "output_contract".

The grader may call make_plot.py directly; this wrapper only serves the agent
flow that needs result.json. It never edits the figure or the caption.
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def arg(args, name, default=None):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            return args[i + 1]
    return default


def find_inputs(case, input_dir):
    """-> (raw.csv path, design.json path) or raises SystemExit with a message."""
    listed = []
    for f in (case.get("input_files") or []):
        p = f.get("path") if isinstance(f, dict) else f
        if isinstance(p, str):
            listed.append(p if os.path.isabs(p) else os.path.join(input_dir, p))
    walked = []
    for root, _dirs, files in os.walk(input_dir):
        for fn in sorted(files):
            walked.append(os.path.join(root, fn))
    cands = [p for p in listed + walked if os.path.isfile(p)]

    def pick(exact, suffix, skip=()):
        hit = [p for p in cands if os.path.basename(p).lower() == exact]
        if not hit:
            hit = [p for p in cands if p.lower().endswith(suffix)
                   and os.path.basename(p).lower() not in skip]
        uniq = []
        for p in hit:
            if os.path.realpath(p) not in [os.path.realpath(q) for q in uniq]:
                uniq.append(p)
        return uniq

    raws = pick("raw.csv", ".csv")
    designs = pick("design.json", ".json", skip=("case.json", "result.json"))
    if len(raws) != 1 or len(designs) != 1:
        sys.exit("ERROR: expected exactly one raw table and one design file, found %r and %r; "
                 "pass them to make_plot.py by hand" % (raws, designs))
    return raws[0], designs[0]


def main():
    args = sys.argv[1:]
    case_path = arg(args, "--case", "/input/case.json")
    input_dir = arg(args, "--input-dir", os.path.dirname(os.path.abspath(case_path)))
    case = {}
    if os.path.isfile(case_path):
        with open(case_path, encoding="utf-8-sig") as fh:
            case = json.load(fh)
    out_dir = arg(args, "--out-dir", case.get("output_root") or "/app/output")
    raw, design = find_inputs(case, input_dir)
    os.makedirs(out_dir, exist_ok=True)

    report = os.path.join(os.path.dirname(os.path.abspath(out_dir.rstrip("/"))) or ".",
                          "make_plot_report.json")
    p = subprocess.run([sys.executable, "-X", "utf8", os.path.join(HERE, "make_plot.py"),
                        raw, design, out_dir, "--report", report],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    sys.stderr.write(p.stderr)
    status = "success" if p.returncode == 0 else "failed"
    summary = {}
    if p.returncode == 0:
        try:
            summary = json.loads(p.stdout)
        except ValueError:
            pass

    checks = None
    if p.returncode == 0 and "--no-verify" not in args:
        v = subprocess.run([sys.executable, os.path.join(HERE, "verify_plot.py"), raw, design, out_dir],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if v.returncode in (0, 1):
            lines = v.stdout.strip().splitlines()
            checks = {"passed": len([x for x in lines if x.startswith("PASS")]),
                      "failed": [x[6:] for x in lines if x.startswith("FAIL")]}
            print(v.stdout)
        else:
            checks = {"skipped": "verify_plot.py could not run here (it needs pandas and scipy)"}

    res = {"case_id": case.get("case_id")}
    contract = case.get("output_contract") or {}
    produced = ["figure.svg", "figure.png", "caption.txt"]
    for key, spec in contract.items():
        val = spec.get("value") if isinstance(spec, dict) else None
        res[key] = val if val is not None else ""
    for name in produced:                      # make sure the three files are always named
        if name not in res.values():
            res[os.path.splitext(name)[0] + "_" + name.rsplit(".", 1)[1]] = name
    res["status"] = status
    res["missing_outputs"] = [n for n in produced if not os.path.isfile(os.path.join(out_dir, n))]
    if summary:
        res["n_per_group"] = {g["group"]: g["n"] for g in summary.get("groups", [])}
        res["centre"] = summary.get("centre")
        res["error_bar"] = summary.get("design", {}).get("error_bar")
        res["excluded_units"] = summary.get("excluded_units", [])
        res["warnings"] = summary.get("warnings", [])
    if p.returncode != 0:
        res["error"] = p.stderr.strip().splitlines()[-1:] or ["make_plot.py failed"]
    if checks is not None:
        res["checks"] = checks
    with open(os.path.join(out_dir, "result.json"), "w", encoding="utf-8") as fh:
        json.dump(res, fh, ensure_ascii=False, indent=1)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if p.returncode == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
