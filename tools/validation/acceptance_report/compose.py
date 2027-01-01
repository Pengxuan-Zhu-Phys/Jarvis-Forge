"""Build an explicit, numbered JarvisPLOT book from re-verified Forge records."""

import csv
import datetime as dt
import json
import os
import re
import shutil
import sys
import textwrap
from importlib.resources import files
from pathlib import Path

from jarvisplot.report.fonts import load_font_book

from case_templates import resolve_cases
from prepare_frame import prepare

base = Path(__file__).resolve().parent
library = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else base / "templates"
os.chdir(base)


def load(path):
    return json.loads(Path(path).read_text())


def write(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n")


suite = load("suite.json")
records = suite["records"]
inv = suite["inventory"]
n_templates = resolve_cases(records, library, base / "templates")
if n_templates != inv["total"]:
    raise ValueError("Missing pytest templates")
print("Selected", n_templates, "individual pytest templates")
stock = files("jarvisplot") / "cards/report/report-components"
single = load(stock / "report.json")
single["frame"] = "frame/a4-frame.json"
versions = Path("measurements/hep-runtime/distribution.json")
version = (
    load(versions)["versions"]["Jarvis-HEP"] if versions.is_file() else "Unavailable"
)
catalog = load(stock / "catalog.json")
dest = Path("formats")
(dest / "cards").mkdir(exist_ok=True, parents=True)
for p in catalog["cards"].values():
    shutil.copyfile(stock / p, dest / p)
fonts = load_font_book()


def size(text, face="Body", pt=9):
    return sum(
        fonts.width(f, face, pt, registered=reg) for f, reg in fonts.runs(text, face)
    )


def scrub(v):
    return (
        " ".join(
            str(v)
            .translate(
                str.maketrans(
                    {
                        "“": '"',
                        "”": '"',
                        "’": "'",
                        "–": "-",
                        "×": "x",
                        "≤": "<=",
                        "≥": ">=",
                    }
                )
            )
            .replace("\u00a0", " ")
            .replace("\u200b", "")
            .split()
        )
        .encode("ascii", "backslashreplace")
        .decode()
    )


def fit(v, span):
    t = scrub(v)
    if size(t) <= span * 43 - 6:
        return t
    while t and size(t + "...") > span * 43 - 6:
        t = t[:-1]
    return t.rstrip() + "..."


def plain(s):
    return " ".join(
        part
        for token in scrub(s).split()
        for part in textwrap.wrap(token, 72, break_on_hyphens=False)
    )


def dtime(t):
    return dt.datetime.fromisoformat(t)


def clock(t):
    return dtime(t).strftime("%H:%M:%S.%f")[:-3]


def num(x):
    if isinstance(x, bool):
        return str(x).lower()
    if isinstance(x, float):
        if 0 < abs(x - 1) < 1e-12:
            return repr(x)
        return f"{x:.7g}"
    return str(x)


def stats(cases):
    return [str(len(cases))] + [
        str(sum(c["status"] == s for c in cases))
        for s in ["passed", "skipped", "failed"]
    ]


def cat(c):
    return (
        "pytest"
        if c["pytest"]
        else "Scan"
        if c["rec"] == "hep-basic"
        else "Runtime"
        if c["rec"] == "hep-runtime"
        else "Probe"
    )


def status(c):
    return c["status"].upper()


def clean_title(c):
    s = c["title"]
    s = re.sub(
        r"\b(Csv|Yaml|Cli|Hdf5|Json|Sdk|Api|Mcmc|Sqlite|Tcp|Http|Uuid|Pid|Io|Gmfit|Sigint|Sigterm)\b",
        lambda m: {"sqlite": "SQLite", "gmfit": "GMFit"}.get(
            m[0].lower(), m[0].upper()
        ),
        s,
        flags=re.I,
    )
    s = s.replace(" [", "[").replace("[", " [")
    return scrub(s)


groups = []
used = []
allcases = []
pages = []
page = 2
for i, (title, which, desc) in enumerate(
    list(csv.reader(Path("groups.txt").read_text().splitlines(), delimiter="|"))[1:], 1
):
    recs = ["hep-" + which.split(":")[0]]
    used.extend(recs)
    entries = [
        dict(c, rec=r)
        for r in recs
        for c in records[r]["cases"]
        if ":" not in which or c["pytest"] == which.endswith(":pytest")
    ]
    group = dict(
        id=i, title=title, records=recs, summary=desc, start=page, cases=entries
    )
    groups.append(group)
    group["index"] = (len(entries) + 23) // 24
    page += group["index"]
    for j, c in enumerate(entries, 1):
        c.update(
            number=f"{i}.{j}",
            page=page,
            group=title,
            index=group["start"] + (j - 1) // 24,
            run=records[c["rec"]]["run"],
        )
        c["name"] = clean_title(c)
        c["kind"] = cat(c)
        page += 1
        allcases.append(c)
if not (
    set(used) == set(records)
    and len(allcases)
    == len(set((c["rec"], c["key"]) for c in allcases))
    == sum(len(g["cases"]) for g in records.values())
    and len({c["id"] for c in allcases if c["pytest"]}) == inv["total"]
):
    raise ValueError("Functional index must cover every case exactly once")
dates = sorted({c["timing"]["start"][:10] for c in allcases if c["timing"]})
date = dates[-1] if dates else "Unavailable"
total, good, skipped, failed = map(int, stats(allcases))
assert total == good + skipped + failed
meta = dict(
    title="Jarvis-HEP Acceptance Report",
    record=f"FULL SUITE   ({total:,} CASES IN {len(groups)} FUNCTIONAL AREAS)",
    result=f"{good:,} PASSED" if not failed else f"{failed:,} FAILED",
    scope=f"{skipped} skipped, {failed} failed"
    if not failed
    else f"{good} passed, {skipped} skipped",
    footer=[
        dict(id=k, label=label_text, value=v)
        for k, label_text, v in [
            ("version", "HEP VERSION", version),
            ("source", "GIT COMMIT", inv["source"][:12]),
            ("date", "LAST RUN (UTC)" if len(dates) > 1 else "DATE (UTC)", date),
            ("plan", "PLAYLIST REV.", suite["revision"]),
            ("scope", "SCOPE ID", suite["scope"][:12]),
        ]
    ],
)
write("acceptance.json", meta)
prepare(base)
doc = {k: single[k] for k in ("schema", "ruler", "frame")}
doc.update(
    title=meta["title"],
    report_id="hep-acceptance",
    formats="formats/catalog.json",
    sources={
        p.stem: dict(kind="publication_pdf", card=str(p), view="artwork")
        for p in sorted(Path("figures").glob("*.pdf"))
        if "_plot" not in p.name
    },
    pages=pages,
)
nav = []


def new(title, kind, **opts):
    global blocks
    blocks = []
    pages.append(dict(title=title, blocks=blocks))
    nav.append(dict(title=title, kind=kind, page=len(pages), **opts))


def add(kind, text=None, **kw):
    b = dict(cid=f"B{len(blocks) + 1:03}", type=kind, **kw)
    if text is not None:
        b["text"] = plain(text)
    blocks.append(b)
    return b


def cap(t):
    add("caption", t)


def label(t):
    add("label", t)


def para(t):
    add("paragraph", t)


def tab(header, rows, widths=None, compact=False):
    if not widths:
        widths = [2] * 6
    assert sum(widths) == 12
    fmt = "table.axes"
    if widths != [2] * 6:
        fmt = ("table.condensed-" if compact else "table.columns-") + "".join(
            str(i) for i in widths
        )
        if fmt not in catalog["cards"]:
            template = load(
                stock / catalog["cards"]["table.compact" if compact else "table.axes"]
            )
            template["style"]["columns"] = widths
            path = "cards/" + fmt + ".json"
            catalog["cards"][fmt] = path
            write(dest / path, template)
    for name, width in zip(header, widths, strict=True):
        assert size(name, "Title") < 43 * width - 3, (name, width)
    return add(
        "table",
        header=header,
        rows=[
            [fit(val, w) for val, w in zip(row, widths, strict=True)] for row in rows
        ],
        format=fmt,
    )


def marker(key):
    nav[-1]["table"] = key["cid"]


def metrics_page(c):
    return [
        c["kind"],
        status(c),
        clock(c["timing"]["start"]),
        clock(c["timing"]["end"]),
        f"{c['timing']['active']:.6f} s",
        c["run"][:12],
    ]


def info(c):
    if c["timing"] is None:
        cap("No case timing recorded. Forge run " + c["run"])
        return
    if len(dates) > 1:
        cap("Date (UTC) " + c["timing"]["start"][:10])
    tab(
        ["Source", "Outcome", "Start (UTC)", "End (UTC)", "Active time", "Forge run"],
        [metrics_page(c)],
    )


def summary():
    new("Acceptance overview", "overview")
    add("heading_1", "Acceptance overview")
    native = [c for c in allcases if c["pytest"]]
    scans = [c for c in allcases if c["kind"] == "Scan"]
    other = [c for c in allcases if c["kind"] == "Probe"]
    runtime = [c for c in allcases if c["kind"] == "Runtime"]
    rows = [
        ["pytest", *stats(native)],
        ["Eggbox scan checks", *stats(scans)],
        ["Installed runtime", *stats(runtime)],
        ["CLI and worker probes", *stats(other)],
        ["All cases", *stats(allcases)],
    ]
    tab(["Evidence", "Cases", "Passed", "Skipped", "Failed"], rows, [4, 2, 2, 2, 2])
    scanfiles = [load(f) for f in sorted(Path("measurements/scans").glob("*.json"))]
    observations = []
    if scans and scanfiles and all(c["status"] == "passed" for c in scans):
        observations.append(
            f"{len(scanfiles)} Eggbox scans produced {sum(x['count'] for x in scanfiles)} points and {sum(x['checks'] for x in scanfiles)} value comparisons."
        )
    for row in runtime:
        m = row["metrics"]
        if "Observed speedup" in m:
            observations.append(
                f"Two workers reached {m['Observed speedup']:.2f}x speedup."
            )
        if "Matched" in m and "Budget" in m:
            observations.append(
                f"Recovery matched {m['Matched']} of {m['Budget']} samples."
            )
    if observations:
        para(" ".join(observations))
    exceptions = [c["number"] for c in allcases if c["status"] != "passed"]
    cap(
        f"Totals combine {len(records)} acceptance records."
        + (
            " Exceptions: "
            + ", ".join(exceptions[:6])
            + (" and others." if len(exceptions) > 6 else ".")
            if exceptions
            else ""
        )
    )
    label("FUNCTION INDEX")
    marker(
        tab(
            ["No.", "Function", "Cases", "Pass", "Skip", "Fail", "Page"],
            [[g["id"], g["title"], *stats(g["cases"]), g["start"]] for g in groups],
            [1, 6, 1, 1, 1, 1, 1],
            True,
        )
    )
    nav[-1]["targets"] = [g["start"] for g in groups]
    cap(
        "Select a function for its case list. Use the PDF bookmarks to go directly to a test. The release gate is separate."
    )


def index(g, offset):
    n = g["id"]
    cases = g["cases"]
    chunk = cases[offset : offset + 24]
    number = 1 + offset // 24
    assert len(pages) + 1 == g["start"] + number - 1
    new(f"{n} {g['title']}" + (f" ({number})" if offset else ""), "index", group=n)
    if not offset:
        add("heading_1", f"{n}   {g['title']}")
        para(g["summary"])
        tab(
            ["Cases", "Passed", "Skipped", "Failed", "pytest", "Independent"],
            [
                [
                    *stats(cases),
                    sum(c["pytest"] for c in cases),
                    sum(not c["pytest"] for c in cases),
                ]
            ],
        )
        if any(c["status"] == "skipped" for c in cases):
            cap("The case pages record the reasons for skipped tests.")
    else:
        label(f"FUNCTION {n}    {g['title'].upper()}")
    label(f"CASE LIST    {number} of {g['index']}")
    marker(
        tab(
            ["Case", "Purpose", "Result", "Page"],
            [
                [
                    c["number"],
                    c["name"],
                    dict(passed="Pass", skipped="Skip", failed="Fail")[c["status"]],
                    c["page"],
                ]
                for c in chunk
            ],
            [1, 9, 1, 1],
        )
    )
    nav[-1]["targets"] = [c["page"] for c in chunk]
    cap(
        "Select a case to open its test record. Select this line to return to the acceptance overview."
    )


def native(c):
    src = c["source"]
    rule = c["definition"]
    for part in c["presentation"]["sections"]:
        if part == "location":
            if "line" in src:
                cap(f"{src['file']}    Lines {src['line']} to {src['end']}")
                cap("  ::  ".join(c["id"].split("::")[1:]))
            else:
                cap(c["id"])
        elif part == "run":
            info(c)
            if c["status"] == "skipped":
                label("EXCEPTION")
                para(
                    "Allowed skip. "
                    + (c["checks"][0].get("reason") or "No reason supplied")[:220]
                )
        elif part == "method" and rule.get("method"):
            label("TEST METHOD")
            para(rule["method"])
        elif part == "criterion":
            if rule.get("criterion"):
                label("EXPECTED BEHAVIOUR")
                para(rule["criterion"])
            elif src.get("doc"):
                label("TEST DOCSTRING")
                para(textwrap.shorten(scrub(src["doc"]), width=240, placeholder="..."))
        elif part == "result":
            if c["status"] == "failed":
                failure(c)
            else:
                label("RECORDED RESULT")
                a = c["checks"][0]
                tab(
                    ["Check", "Expected", "Observed"],
                    [["pytest outcome", a["expected"], a["actual"]]],
                    [4, 4, 4],
                )
        elif part == "checks" and "line" in src:
            source_checks(c, src, c["presentation"]["max_checks"])
        elif part == "evidence":
            cap(f"Evidence    {c['rec']}    {c['key']}")


def failure(c):
    label("FAILURE")
    para(scrub(str(c.get("errors") or c["checks"] or "No case-level diagnostic"))[:400])


def source_checks(c, src, limit):
    defs = src["checks"]
    if defs:
        label(
            "CHECKS IN THE TEST SOURCE"
            if c["status"] != "skipped"
            else "SOURCE ONLY    TEST SKIPPED"
        )
        tab(["Line", "Assertion or exception check"], defs[:limit], [1, 11])
        cap(
            f"Source excerpts: {min(limit, len(defs))} of {len(defs)} checks. Individual assertion values were not captured."
        )
    else:
        label("TEST SOURCE")
        tb = [
            [src["line"] + j, s.strip()]
            for j, s in enumerate(src["source"].splitlines())
            if j and s.strip() and not s.strip().startswith("#")
        ]
        if tb:
            tab(["Line", "Test body excerpt"], tb[:limit], [1, 11])
        cap(
            "The runner recorded the outcome of this test. Calls to helpers are shown as source, without inferred assertion results."
        )


def observed(c):
    t = c["definition"].get("observed", "")
    for k, v in c["metrics"].items():
        if k == "Samples" and isinstance(v, list):
            continue
        t = t.replace("{" + k + "}", num(v))
    return t


def details(c):
    rule = c["definition"]
    info(c)
    label("METHOD")
    para(rule["method"])
    label("ACCEPTANCE CRITERION")
    para(rule["criterion"])
    label("RECORDED RESULT")
    if "example" in c:
        key = c["example"]
        d = load("measurements/scans/" + key + ".json")
        assert d["count"] == len(d["samples"])
        data = d["task"]
        pars = data["Sampling"]["Bounds"]
        env = data["EnvReqs"]["V2"]
        cap(
            f"{key}    {env['workers']} workers, batch size {env['batch_size']}. "
            + ", ".join(k + " = " + str(v) for k, v in pars.items())
            + "."
        )
        fields = {
            "max_distance": "Displacement",
            "outside": "Out of bounds",
            "count": "Sample count",
            "unmatched": "Unmatched",
            "duplicates": "Duplicates",
            "shortfall": "Shortfall",
            "radius_deficit": "Radius deficit",
            "max_error": "Max. error",
        }
        checks = [
            [
                fields.get(a["id"], a["id"]),
                num(a["expected"]) if not a["limit"] else "<= " + num(a["limit"]),
                num(a["actual"]),
            ]
            for a in c["checks"]
        ]
        if "series" not in rule:
            add(
                "columns",
                children=[
                    dict(
                        blocks=[
                            dict(
                                type="table",
                                cid="L001",
                                header=["Check", "Expected", "Observed"],
                                rows=checks,
                            ),
                            dict(
                                type="caption",
                                cid="L002",
                                text=f"{d['completed']} points archived. Reference: {c['checks'][0]['revision']}.",
                            ),
                        ]
                    ),
                    dict(
                        blocks=[
                            dict(type="figure", cid="R001", source=key.lower()),
                            dict(
                                type="caption",
                                cid="R002",
                                text=f"{key} sample positions from the measured archive. Colour shows LogL.",
                            ),
                        ]
                    ),
                ],
            )
        else:
            assert c["metrics"]["Samples"] == d["samples"]
            para(
                f"All {d['checks']} values checked across {d['count']} samples. Maximum absolute error: {num(d['max_error'])}."
            )
            tab(
                ["x", "y", "Theory", "z", "LogL_Z", "LogL"],
                [
                    [f"{r[k]:.7g}" for k in ["x", "y", "theory", "z", "LogL_Z", "LogL"]]
                    for r in d["samples"]
                ],
            )
            cap(
                "Displayed values are rounded. Residuals use the stored precision. Reference: "
                + c["checks"][0]["revision"]
                + "."
            )
        cap("Evidence    measurements/scans/" + key + ".json")
    else:
        if observed(c):
            para(observed(c))
        rows = [[k, num(v)] for k, v in c["metrics"].items()]
        if rows:
            tab(["Measurement", "Recorded value"], rows, [5, 7])
        if rule.get("note"):
            cap(rule["note"])
        cap(
            "Evidence    "
            + c["rec"]
            + "    "
            + c["key"]
            + "    "
            + rule.get("artifact", rule.get("step", ""))
        )


def testcase(c):
    assert len(pages) + 1 == c["page"]
    new(
        c["number"] + " " + c["name"],
        "case",
        number=c["number"],
        index=c["index"],
        record=c["rec"],
        key=c["key"],
        status=c["status"],
    )
    label(
        "BACK TO CASE LIST    "
        + str(c["number"].split(".")[0])
        + "   "
        + c["group"].upper()
    )
    add("heading_2", c["number"] + "   " + c["name"])
    if c["pytest"]:
        native(c)
    elif c["status"] == "failed":
        info(c)
        failure(c)
        cap("Evidence    " + c["rec"] + "    " + c["key"])
    elif not c["pytest"] and (
        not c["definition"].get("method") or not c["definition"].get("criterion")
    ):
        info(c)
        label("RECORDED CHECKS")
        for a in c["checks"][:6]:
            para(scrub(a)[:150])
    else:
        details(c)


summary()
for g in groups:
    for off in range(0, len(g["cases"]), 24):
        index(g, off)
    for c in g["cases"]:
        testcase(c)
assert len(pages) == page - 1
assert sum(b["type"] == "heading_2" for p in pages for b in p["blocks"]) == total
write(dest / "catalog.json", catalog)
write("report.json", doc)
write("navigation.json", nav)
with open("case-index.csv", "w", newline="") as f:
    writer = csv.writer(f)
    writer.writerow(
        [
            "number",
            "function",
            "case",
            "type",
            "page",
            "record",
            "run_id",
            "status",
            "start_utc",
            "end_utc",
            "active_seconds",
            "node_or_key",
            "source_line",
            "template",
        ]
    )
    for c in allcases:
        writer.writerow(
            [
                c["number"],
                c["group"],
                c["name"],
                c["kind"],
                c["page"],
                c["rec"],
                c["run"],
                c["status"],
                *[(c["timing"] or {}).get(k, "") for k in ["start", "end", "active"]],
                c["id"],
                c["source"].get("line", ""),
                c.get("template", ""),
            ]
        )
print("Groups", len(groups), "Cases", total, "Pages", len(pages))
