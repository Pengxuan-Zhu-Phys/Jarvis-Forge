import copy
import csv
import json
import os
import subprocess
from importlib.resources import files
from pathlib import Path

import fitz
import yaml
from jarvisplot.report.geometry import load_frame

os.chdir(Path(__file__).resolve().parent)
p = files("jarvisplot") / "cards/report"
frame, _ = load_frame(p / "a4-frame.json")
cat = json.loads((p / "report-components/catalog.json").read_text())
style = json.loads((p / "report-components" / cat["cards"]["figure"]).read_text())[
    "style"
]
base = yaml.safe_load(Path("figures/base.yaml").read_text())
os.chdir("figures")
draw = {
    "version": base["version"],
    "DataSet": [],
    "Figures": [],
    "output": dict(dir=".", formats=["pdf"]),
}
for f in sorted(Path("../measurements/scans").glob("*.json")):
    key = f.stem.lower()
    info = json.loads(f.read_text())
    rows = info["samples"]
    if len(rows) != info["count"]:
        raise ValueError(f"Mismatch in sample count for {key}")
    with open(key + ".csv", "w") as stream:
        writer = csv.DictWriter(stream, ["x", "y", "LogL"], extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    draw["DataSet"].append(dict(name=key, path=key + ".csv", type="csv"))
    fig = copy.deepcopy(base["Figures"][0])
    fig["name"] = key + "_plot"
    fig["layers"][0]["data"][0]["source"] = key
    for v in ("xlim", "ylim"):
        fig["frame"]["ax"][v] = [-0.055, 1.055]
    draw["Figures"].append(fig)
Path("scans.yaml").write_text(yaml.safe_dump(draw, sort_keys=False))
if draw["Figures"]:
    subprocess.run(["jplot", "scans.yaml"], check=True)
for spec in draw["DataSet"]:
    key = spec["name"]
    with fitz.open(key + "_plot.pdf") as src, fitz.open() as dst:
        page = dst.new_page(
            width=frame.column_width(style["span"]),
            height=frame.figure_height(style["cells_high"]),
        )
        page.show_pdf_page(page.rect, src, 0, keep_proportion=True)
        dst.save(key + ".pdf", deflate=True)
