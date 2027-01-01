"""Render bounded batches via JarvisPLOT with global folios. No changes to the renderer."""

import json
import os
import sys
from pathlib import Path

from jarvisplot.report.api import _prepare, load_reports
from jarvisplot.report.diagnostics import ReportFailure
from jarvisplot.report.render.pdf import render_pages

os.chdir(Path(__file__).resolve().parent)
book = json.loads(Path("report.json").read_text())
nav = json.loads(Path("navigation.json").read_text())
out = Path("segments")
out.mkdir(exist_ok=True)
parts = book.pop("pages")
books = {}
errors = []


def subset(lo, hi):
    f = Path("part-%04d.json" % lo)
    f.write_text(json.dumps(dict(book, pages=parts[lo:hi])))
    try:
        docs = load_reports(f.resolve())
    finally:
        f.unlink()
    plans = []
    links = []
    for i, doc in enumerate(docs, lo):
        try:
            plan = _prepare(doc, ("print", "design"), i + 1, len(parts), books)
        except ReportFailure as e:
            print("ERR", i + 1, str(e)[:240], str(vars(e))[:460], flush=True)
            errors.append(i)
            continue
        plans.append(plan)
        item = nav[i]
        link = []
        if item["kind"] in ["overview", "index"]:
            b = next(b for b in plan.blocks if b.cid == item["table"])
            cell = b.h / (len(item["targets"]) + 1)
            for j, target in enumerate(item["targets"], 1):
                link.append([b.x, b.y + j * cell, b.w, cell, target])
            if item["kind"] == "index":
                b = plan.blocks[-1]
                link.append([b.x, b.y, b.w, b.h, 1])
        else:
            b = plan.blocks[0]
            link.append([b.x, b.y, b.w, b.h, item["index"]])
        links.append(
            [
                [x + plan.frame.margin_x, y + plan.frame.margin_y, w, h, t]
                for x, y, w, h, t in link
            ]
        )
    if len(plans) != len(docs):
        return
    for mode in ("Print", "Design"):
        pdf = render_pages(plans, design=(mode == "Design"), title=book["title"])
        (out / f"{lo:04}-{mode}.pdf").write_bytes(pdf)
    (out / f"{lo:04}.json").write_text(json.dumps(links))
    print(lo, hi, flush=True)


if __name__ == "__main__":
    for a in range(0, len(parts), 80):
        if len(sys.argv) == 1 or str(a) in sys.argv[1:]:
            subset(a, min(a + 80, len(parts)))
    if errors:
        sys.exit(1)
