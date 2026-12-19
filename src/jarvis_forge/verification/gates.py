"""Read-only reconciliation for a complete, current, explicitly named series."""
from __future__ import annotations

from collections import Counter

from .checkpoint import checked_file
from .identity import strict_loads
from .planning import compile_target
from .validity import assess


def batch_status(found, rows, plan, series, home):
    """Require one and only one current receipt per shard and per variant."""
    current = compile_target(found.path, plan=plan, cwd=found.root)
    expected = Counter((case["id"], v["key"]) for case in current["cases"] for v in case["variants"])
    observed, slots = Counter(), Counter()
    reasons = []
    counts, scopes, contexts = set(), set(), set()
    runs = []

    def reject(code, message):
        reasons.append({"code": code, "message": message})

    if plan not in {"acceptance", "release"}:
        reject("acceptance.ordinary", "Only acceptance and release have a formal gate.")
    for row in rows:
        batch = row.get("batch")
        if (not isinstance(batch, dict) or batch.get("id") != series
                or row.get("record_path") != found.logical):
            continue
        if row.get("plan") != plan:
            reject("acceptance.mixed", "This acceptance id was used for different plans.")
            continue
        root = found.root / ".jforge/runs"
        if row.get("parent"):
            root = root / row["parent"] / "children"
        path = root / row["directory"]
        view = assess(path, project=found.root, home=home)
        body = view.get("result")
        if not body or not view["reuse"]["ok"]:
            reasons.extend(view["reuse"]["reasons"])
            continue
        frozen = strict_loads(checked_file(path, "plan.json").read_text(encoding="utf-8"))
        selection = frozen["draft"]["selection"]
        if (selection.get("batch") != batch or selection["plan"] != plan
                or body["run_id"] != row["run_id"] or not selection.get("partial")
                or body["environment"]["status"] != "verified"):
            reject("acceptance.mixed", "The batch receipt does not match its frozen plan.")
            continue
        if body["summary"]["status"] != "passed" or not body["context"].get("diagnostic"):
            reject("acceptance.failed", f"Batch {row['directory']} did not pass.")
            continue
        # A single record has one managed environment. Reject mixing generations
        # even if the caller can still access both. Pure external runs use None.
        environment = frozen["environment"]
        contexts.add(((environment.get("managed") or {}).get("identity"),
                      (environment.get("executor") or {}).get("digest")))
        counts.add(batch["count"])
        scopes.add(batch["scope"])
        slots[batch["index"]] += 1
        runs.append({"index": batch["index"], "run_id": body["run_id"], "digest": body["digest"]})
        observed.update((case["case"], case["variant"]) for case in body["cases"])
    if len(scopes) > 1 or len(contexts) > 1 or len(counts) > 1:
        reject("acceptance.mixed", "Batches do not share the same scope and environment.")
    if any(n > 1 for n in slots.values()):
        reject("acceptance.duplicate", "A batch occurs more than once. Start a new series.")
    if not counts or len(slots) != max(counts) or observed != expected or not expected:
        reject("acceptance.incomplete", "The batches do not cover every declared case and variant exactly once.")
    return {"exit": int(bool(reasons)), "payload": {
        "accepted": not reasons, "status": "failed" if reasons else "passed",
        "plan": plan, "card": found.logical, "acceptance_id": series,
        "batches": sorted(runs, key=lambda row: row["index"]), "reasons": reasons,
        "reuse": {"ok": not reasons, "reasons": reasons},
    }}
