"""Read a local Forge status snapshot and re-validate every sealed archive."""

import ast
import json
import os
import re
import sys
from functools import lru_cache
from pathlib import Path

import yaml
from jarvis_forge.storage import ForgeHome
from jarvis_forge.verification.commands import status_target
from jarvis_forge.verification.evidence import read_result
from jarvis_forge.verification.handoff import pin
from jarvis_forge.verification.record_report import Evidence
from jarvis_forge.verification.sessions import find_run

root = Path(__file__).resolve().parent
shelf = Path(sys.argv[1]).resolve()

os.chdir(shelf)


def card(p):
    return yaml.safe_load(Path(p).read_text())


def save(p, x):
    p = root / p
    p.parent.mkdir(exist_ok=True, parents=True)
    p.write_text(json.dumps(x, indent=2, ensure_ascii=False) + "\n")


scope = pin(shelf, "acceptance")["digest"]
st = status_target(
    shelf / "jarvis.forge.yaml", cwd=shelf, home=ForgeHome.resolve(), plan="acceptance"
)["payload"]
if not st.get("records"):
    raise ValueError(str(st.get("reasons", "No records")))
if not st["accepted"] and not all(
    r.get("accepted")
    or (
        r.get("status") == "failed"
        and {v["code"] for v in r["reasons"]} == {"execution.failed"}
    )
    for r in st["records"]
):
    raise ValueError(
        f"Acceptance records missing, stale or incomplete: {st.get('reasons')}"
    )
manifest = card("jarvis.forge.yaml")
if st["plan"] != "acceptance" or [r["card"] for r in st["records"]] != [
    r["card"] for r in manifest["records"]
]:
    raise ValueError("Playlist selection mismatch")
sty = card("report.yaml")["records"]


@lru_cache(None)
def parsed(f):
    src = Path("data/native/Jarvis-HEP", f).resolve()
    if not src.is_relative_to((shelf / "data/native/Jarvis-HEP").resolve()):
        raise ValueError(f)
    raw = src.read_text()
    tree = ast.parse(raw)
    funcs = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for t in node.body:
                if isinstance(t, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    funcs[(node.name, t.name)] = t
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs[("", node.name)] = node
    return funcs, raw


def source(nodeid):
    f, *names = nodeid.split("[")[0].split("::")
    funcs, txt = parsed(f)
    fn = funcs.get((names[-2] if len(names) > 1 else "", names[-1]))
    if not fn:
        return {"file": f}
    ops = []
    for nd in ast.walk(fn):
        if isinstance(nd, ast.Assert) or (
            isinstance(nd, ast.Call)
            and (
                ast.unparse(nd.func).split(".")[-1].startswith("assert")
                or ast.unparse(nd.func)
                in ("pytest.raises", "pytest.warns", "pytest.fail")
            )
        ):
            ops.append([nd.lineno, ast.unparse(nd)])
    return dict(
        file=f,
        line=fn.lineno,
        end=fn.end_lineno,
        doc=ast.get_docstring(fn) or "",
        checks=sorted(ops),
        source="\n".join(txt.splitlines()[fn.lineno - 1 : fn.end_lineno]),
    )


groups = {}
found = []
for r in st["records"]:
    d = find_run(shelf, r["run_id"])
    if d is None:
        raise ValueError("No matching run for " + r["card"])
    x = read_result(d)
    rec = card(r["card"])
    name = rec["name"]
    s = sty.get(name, {})
    if not (
        x["run_id"] == r["run_id"]
        and x["context"]["plan"] == "acceptance"
        and x["context"]["record"] == name
        and not x["context"].get("diagnostic")
    ):
        raise ValueError(f"Not a complete acceptance record: {name}")
    if not (
        set(c["case"] for c in x["cases"]) == set(rec["plans"]["acceptance"])
        and len(x["cases"]) == len(rec["plans"]["acceptance"])
    ):
        raise ValueError(f"Expected all acceptance cases for {name}")
    ev = Evidence(d, dict(x, source_digest=x["digest"]))
    src = []
    metrics = ev.metrics(s, src)
    meta = dict(
        title=rec["title"],
        run=x["run_id"],
        digest=x["digest"],
        plan=x["plan_digest"],
        file=r["card"],
        cases=[],
    )
    groups[name] = meta
    save(
        "receipts/" + name + ".json",
        dict(
            run=x["run_id"],
            context=x["context"],
            cases=x["cases"],
            files=src,
            digest=x["digest"],
        ),
    )
    for c in x["cases"]:
        key = c["case"]
        spec = rec["cases"][key]
        native = "pytest" in spec.get("tags", [])
        a = next(iter(c.get("assertions", [])), {})
        nid = spec["native"] if native else key
        rule = s.get("cases", {}).get(nid, {})
        timing = ev.case_timing(c)
        if native:
            if a and a.get("id") != nid:
                raise ValueError("Native test ID mismatch")
            found.append((nid, "slow" in spec["tags"]))
        entry = dict(
            key=key,
            id=nid,
            pytest=native,
            slow="slow" in spec.get("tags", []),
            title=rule.get("title", spec["title"]),
            definition=rule,
            source=source(nid) if native else {},
            timing=timing,
            status=(
                "skipped"
                if a.get("actual") == "skipped" and a.get("passed")
                else ("passed" if c["verdict"] == "passed" else "failed")
            ),
            errors=c.get("error", {}),
            checks=c["assertions"],
            metrics=metrics.get((key, c["variant"]), {}),
            observations=c["observations"],
        )
        meta["cases"].append(entry)
        if not native and c["execution"] == "succeeded":
            if "artifact" in rule:
                rel = next(i["path"] for i in src if i["case"] == key)
                save(
                    "measurements/" + name + "/" + key + ".json",
                    json.loads(ev.read(rel)),
                )
            if c["observations"] and any(
                "compare" in o for o in c["observations"].values()
            ):
                steps = ev.variants[(key, c["variant"])][1]["instances"]
                matches = [
                    f
                    for f in ev.files
                    if any(
                        f.startswith(ev.paths[ins] + "/")
                        for ins in steps.values()
                        if ins in ev.paths
                    )
                    and re.search(r"/work/[^/]+\.json$", f)
                ]
                if len(matches) != 1:
                    raise ValueError(
                        f"Expected one scan artifact for {key}, found {matches}"
                    )
                payload = json.loads(ev.read(matches[0]))
                scan = payload["task"]["Sampling"]["Method"]
                if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", scan):
                    raise ValueError(scan)
                entry["example"] = scan
                save("measurements/scans/" + scan + ".json", payload)
if len(found) != len(set(n for n, _ in found)):
    raise ValueError("Duplicate pytest node")
if pin(shelf, "acceptance")["digest"] != scope:
    raise ValueError("Acceptance inputs changed during export")
revs = set(
    re.findall(
        r"Collected from Jarvis-HEP at revision ([a-f0-9]+)",
        Path("report.yaml").read_text(),
    )
)
if len(revs) > 1:
    raise ValueError("Conflicting revisions in project")
inv = dict(
    source=next(iter(revs), "Unavailable"),
    total=len(found),
    slow=sum(slow for _, slow in found),
)
print("Verified", len(found), "pytest cases and", len(groups), "archives")
save(
    "suite.json",
    dict(inventory=inv, revision=manifest["revision"], scope=scope, records=groups),
)
