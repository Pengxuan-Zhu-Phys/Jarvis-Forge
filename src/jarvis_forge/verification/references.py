"""Project-local, append-only evidence revisions and offline regression review."""
from __future__ import annotations

from datetime import datetime, timezone
import getpass
from pathlib import Path
import shutil
import tempfile

from ..storage import ForgeError
from .checkpoint import checked_file, exclusive_run
from .evidence import read_result, write_json
from .errors import VerificationError
from .identity import digest_matches, seal, strict_loads
from .sessions import find_run, project_root


def _read(path, name):
    return strict_loads(checked_file(path, name).read_text("utf-8"))


def _directory(project):
    base = Path(project) / ".jforge"
    ledger = base / "references"
    if base.is_symlink() or ledger.is_symlink():
        raise ForgeError("Invalid verification reference directory.")
    return ledger


def _scope(plan):
    return [plan["record"]["path"], plan["record"]["name"], plan["plan"]]


def _read_revision(root, number):
    path = root / f"{number:04d}-reference"
    if path.is_symlink():
        raise ForgeError("Invalid reference directory.")
    row = _read(path, "revision.json")
    if not digest_matches(row) or row["number"] != number:
        raise ForgeError("Reference history is damaged.")
    return row


def history(project, scope):
    root = _directory(project)
    rows = []
    if root.exists():
        for number, path in enumerate(sorted(root.glob("*-reference"), key=lambda x: int(x.name.split("-")[0])), 1):
            row = _read_revision(root, number)
            if row["scope"] != scope:
                continue
            previous = rows[-1]["digest"] if rows else None
            if row["previous"] != previous or row["revision"] != len(rows) + 1:
                raise ForgeError("Reference revision chain is incomplete.")
            rows.append(row)
    return rows


def _source(project, row):
    root = _directory(project)
    if _read_revision(root, row["number"]) != row:
        raise ForgeError("The pinned reference revision changed.")
    src = root / f"{row['number']:04d}-reference"
    body = read_result(src)
    if row["run_id"] != body["run_id"] or row["result_digest"] != body["digest"]:
        raise ForgeError("Reference no longer identifies the approved result.")
    return src


def snapshot(project, plan):
    if plan["selection"].get("partial"):
        return {}
    rows = history(project, _scope(plan))
    if not rows:
        return {}
    gold = next(r for r in reversed(rows) if r["kind"] == "golden")
    return {"golden": gold, "daily": rows[-1]}


def same_measurements(a, b):
    """A change to comparison bounds alone must not change the measured experiment."""
    from copy import deepcopy
    def semantics(plan):
        draft = deepcopy(plan["draft"])
        draft.pop("digest")
        draft["source"].pop("digest")
        for case in draft["cases"]:
            for variant in (case, *case["variants"]):
                for spec in variant.get("observe", []):
                    spec.pop("compare", None)
        return draft
    return semantics(a) == semantics(b)


def freeze_values(project, plan):
    """Include only observations actually needed by in-card comparison rules."""
    from .validity import _input_digest, _binding_difference, _implementation_difference
    requested = {s["compare"]["reference"] for case in plan["draft"]["cases"]
                 for variant in case["variants"] for s in variant["observe"] if isinstance(s.get("compare"), dict)}
    pinned = {}
    for name, row in plan.get("references", {}).items():
        if name not in requested:
            continue
        location = _source(project, row)
        other = _read(location, "plan.json")
        if (not same_measurements(plan, other) or _binding_difference(plan, other)
                or _implementation_difference(plan, other) or _input_digest(plan) != _input_digest(other)
                or plan["environment"] != other["environment"]):
            continue
        pinned[name] = [{"case": item["case"], "variant": item["variant"], "observations": item["observations"]}
                        for item in read_result(location)["cases"]]
    return pinned


def candidate(cwd, identifier):
    root = project_root(cwd)
    src = find_run(cwd, identifier)
    if not src or root is None:
        raise ForgeError(f"No record run {identifier!r} in this project.")
    result = read_result(src)
    if ("members" in result or result["context"].get("diagnostic")
            or result["environment"].get("status") != "verified"
            or result["summary"]["status"] not in {"passed", "reported"}):
        raise ForgeError("A reference requires a complete, successful record.")
    return root, src, _read(src, "plan.json"), result


def _append(project, src, result, plan, kind, previous, reason, rules):
    root = _directory(project)
    root.mkdir(exist_ok=True)
    with exclusive_run(root):
        scope = _scope(plan)
        rows = history(project, scope)
        if len(rows) != previous:
            raise ForgeError("The reference changed. Review the new revision before retrying.")
        if rows and rows[-1]["run_id"] == result["run_id"] and kind == "daily":
            return rows[-1]
        number = 1 + len(list(root.glob("*-reference")))
        row = seal({"schema": "jforge.reference/1", "kind": kind, "scope": scope,
                    "number": number, "revision": previous + 1, "run_id": result["run_id"],
                    "result_digest": result["digest"], "rules": rules,
                    "previous": rows[-1]["digest"] if rows else None, "reason": reason,
                    "actor": getpass.getuser() if kind == "golden" else "policy",
                    "time": datetime.now(timezone.utc).isoformat()})
        # Retain exactly the sealed archive, independently of run cleanup.
        with tempfile.TemporaryDirectory(dir=root) as staging:
            copy = Path(staging) / "record"
            for name in {"plan.json", "completion.json", "metadata.json", *result["artifacts"]}:
                origin = checked_file(src, name)
                destination = copy / name
                destination.parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(origin, destination)
            if read_result(copy)["digest"] != row["result_digest"]:
                raise ForgeError("Run changed during review.")
            write_json(copy / "revision.json", row)
            copy.rename(root / f"{number:04d}-reference")
    return row


def review(cwd, identifier, *, revision=None, reason=None, rules=None):
    """Only the interactive maintainer path is allowed to publish a golden record."""
    import sys
    project, src, plan, result = candidate(cwd, identifier)
    rows = history(project, _scope(plan))
    if revision is None:
        if reason or rules:
            raise ForgeError("Specify the expected --revision for approval.")
        return {"references": rows, "revision": len(rows)}
    if not reason or not reason.strip() or not sys.stdin.isatty() or not sys.stderr.isatty():
        raise ForgeError("Approval requires a maintainer at a terminal and a nonempty --reason.")
    if len(rows) != revision:
        raise ForgeError("The reference changed. Inspect the current revision.")
    policy = None
    if rules:
        from .comparison import policies
        from .yamlutil import load_yaml
        from .validity import compare_results
        policy = policies(load_yaml(Path(cwd) / rules))
        check = compare_results(src, src, policies=policy)
        if not check["comparable"] or check["review"]:
            raise ForgeError("These comparison rules do not match the proposed reference.")
    print(f"Approve {plan['record']['name']} / {plan['plan']} at revision {revision}. "
          f"Type the full run ID {result['run_id']} to confirm.", file=sys.stderr)
    if sys.stdin.readline().strip() != result["run_id"]:
        raise ForgeError("The reference was not changed.")
    return {"reference": _append(project, src, result, plan, "golden", revision, reason.strip(), policy)}


def resolve(project, src, kind, *, current=False):
    plan = _read(src, "plan.json")
    refs = snapshot(project, plan) if current else plan.get("references", {})
    if kind not in refs:
        raise ForgeError(f"No {kind} reference for this plan.")
    return _source(project, refs[kind])


def finalize(project, src, plan, result):
    """Check both pinned baselines. Never turn an execution result into an approval."""
    from .validity import compare_results
    refs = plan.get("references")
    if not refs:
        return
    review = {"schema": "jforge.review/1", "run_id": result["run_id"], "result_digest": result["digest"],
              "references": refs, "comparisons": {}, "review": True}
    try:
        rules = refs["golden"]["rules"]
        for name, row in refs.items():
            baseline = _source(project, row)
            diff = compare_results(baseline, src, policies=rules)
            review["comparisons"][name] = diff
        review["review"] = any(diff["review"] for diff in review["comparisons"].values())
        if (rules and not review["review"] and result["summary"]["status"] in {"passed", "reported"}
                and not result["context"].get("diagnostic")):
            review["advanced"] = _append(project, src, result, plan, "daily",
                                         refs["daily"]["revision"], "Within both recorded limits.", rules)
    except (ValueError, KeyError, OSError, ForgeError, VerificationError) as exc:
        review.update(review=True, reason=str(exc))
    write_json(src / "comparison.json", seal(review))
