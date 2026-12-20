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


def _registration(home, target, plan):
    from pathlib import Path
    from ..storage import ForgeError
    from .identity import digest_text
    source = Path(target).resolve()
    if source.is_dir():
        source = source / "jarvis.forge.yaml"
    base = home.root / "verification"
    scope = base / "coverage"
    if base.is_symlink() or scope.is_symlink():
        raise ForgeError("Invalid coverage registry.")
    # Full identities stay in JSON. Directory names are short sequence numbers.
    return source, scope, digest_text(str(source) + "\n" + plan)


def _revision(scope, key):
    from ..storage import ForgeError
    from .identity import digest_matches
    revision = None
    for row in sorted(scope.glob("*-scope"), key=lambda p: int(p.name.split("-")[0])):
        if row.is_symlink():
            raise ForgeError("Invalid coverage registry entry.")
        entry = strict_loads(checked_file(row, "metadata.json").read_text())
        if not digest_matches(entry):
            raise ForgeError("The registered verification scope is damaged.")
        if entry["key"] == key:
            if entry["previous"] != (revision or {}).get("digest"):
                raise ForgeError("The coverage revision chain is incomplete.")
            revision = entry
    return revision


def _manifest(path, plan):
    from .. import testing
    from ..storage import ForgeError
    from .checker_bridge import target_path
    from .identity import file_digest
    from .project import locate
    from .errors import Diagnostics
    if target_path(path, path.parent):
        testing.validate(path)
        return [{"card": entry["id"], "digest": file_digest(entry["path"]),
                 "cases": testing.select(entry["card"], profile=plan)["ids"]}
                for entry in testing.load_target(path)["entries"]]
    diagnostics = Diagnostics()
    found = locate(path, path.parent, diagnostics)
    diagnostics.raise_if_any()
    if found.kind == "playlist":
        draft = compile_target(path, cwd=found.root)
        if not draft["ok"] or not draft["members"]:
            raise ForgeError("Use a complete playlist for coverage registration.")
        cards = [entry["card"] for entry in draft["members"]]
    else:
        cards = [found.logical]
    manifest = []
    for card in cards:
        record = compile_target(found.root / card, cwd=found.root, plan=plan)
        manifest.append({"card": card, "digest": record["digest"], "cases": [
            [case["id"], variant["key"]] for case in record["cases"] for variant in case["variants"]]})
    return manifest


def register(home, target, plan, revision):
    import tempfile
    from pathlib import Path
    from ..storage import ForgeError, write_json
    from .checkpoint import exclusive_run
    from .identity import seal

    if plan not in {"acceptance", "release"}:
        raise ForgeError("Register an acceptance or release plan.")
    source, scope, key = _registration(home, target, plan)
    manifest = _manifest(source, plan)
    scope.mkdir(parents=True, exist_ok=True)
    with exclusive_run(scope):
        previous = _revision(scope, key) or {}
        if revision != previous.get("revision", 0):
            raise ForgeError(f"Review the registered scope before replacing revision {previous['revision']}.")
        row = seal({"key": key, "source": str(source), "plan": plan, "manifest": manifest,
                    "revision": revision + 1, "previous": previous.get("digest")})
        with tempfile.TemporaryDirectory(dir=scope) as scratch:
            write_json(Path(scratch) / "metadata.json", row)
            number = 1 + len(list(scope.glob("*-scope")))
            Path(scratch).rename(scope / f"{number:04d}-scope")
    return row


def scope_error(home, path, plan):
    if not home or plan not in {"acceptance", "release"}:
        return None
    from ..storage import ForgeError
    from .errors import VerificationError
    try:
        source, scope, key = _registration(home, path, plan)
        original = _revision(scope, key)
        if original and original["manifest"] != _manifest(source, plan):
            return f"The current {plan} selection differs from registered revision {original['revision']}."
    except (OSError, ValueError, KeyError, TypeError, ForgeError, VerificationError) as exc:
        return f"Cannot verify the registered scope. {exc}"
    return None
