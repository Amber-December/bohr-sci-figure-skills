#!/usr/bin/env python3
"""Regenerate the example input image from input_data.json (needs matplotlib).

    python3 make_input.py out.png
"""
import json
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

here = os.path.dirname(os.path.abspath(__file__))
data = json.load(open(os.path.join(here, "input_data.json"), encoding="utf-8"))
meta = json.load(open(os.path.join(here, "meta.json"), encoding="utf-8"))
color = {s["name"]: s["color"] for s in meta["series"]}

fig = plt.figure(figsize=(6.4, 4.8))
ax = fig.add_subplot(111)
for s in data["series"]:
    if s["kind"] == "line":
        ax.plot(s["x"], s["y"], "-", color=color[s["name"]], lw=1.5, label=s["name"])
    else:
        ax.vlines(s["x"], data["ylim"][0], s["y"], colors=color[s["name"]], lw=1.5, label=s["name"])
ax.set_xlim(*data["xlim"])
ax.set_ylim(*data["ylim"])
ax.set_xticks(meta["x_ticks"])
ax.set_yticks(meta["y_ticks"])
ax.grid(True)
ax.set_xlabel(meta["xlabel"])
ax.set_ylabel(meta["ylabel"])
ax.set_title(meta["title"])
ax.legend(loc="lower left")
fig.savefig(sys.argv[1] if len(sys.argv) > 1 else "example.png", dpi=100)
