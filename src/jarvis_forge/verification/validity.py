"""Decide whether a saved run can be reused, compared, or accepted.

These three answers are separate. An ordinary passing run is evidence of
execution. It is not formal acceptance unless the plan is ``acceptance``
or ``release`` and every identity still matches.
"""

from __future__ import annotations

from pathlib import Path

from .adapters import adapter_for
from .binding import prepare
from .comparison import align
from .errors import VerificationError
from .evidence import read_result
from .planning import compile_target
from .paths import contained
from .identity import file_digest, strict_loads


def assess(directory, *, project, home=None) -> dict:
    """Read one archive and compare it with the project as it is now."""
    directory = Path(directory)
    project = Path(project)
    opened = _open(directory)
    reasons = list(opened["reasons"])
    result = opened["result"]
    if result is not None and result.get("schema") != "jforge.playlist-result/1":
        reasons.extend(identity_reasons(opened["plan"], project, home=home))
        if any(node["capability"] == "checker.run" for node in opened["plan"]["modules"]):
            from .adapters.checker import verify
            from .library import step_results
            from ..storage import ForgeError
            try:
                for row in step_results(directory, result, capability="checker.run"):
                    verify(home, project, row["receipt"], opened["plan"]["plan"] in ("acceptance", "release"))
            except (ForgeError, ValueError, OSError, TypeError, KeyError) as exc:
                reasons.append(_reason("identity.checker", str(exc)))
    elif result is not None:
        reasons.extend(_playlist_reasons(result, project))
        for member in result["members"]:
            if member.get("result"):
                child = assess((directory / member["result"]).parent, project=project, home=home)
                reasons.extend(child["reuse"]["reasons"])
    if result and result["summary"]["status"] not in {"passed", "reported"}:
        reasons.append(_reason("execution.failed", "The run was not successful."))
    reasons = _unique(reasons)
    return {
        "reuse": {"ok": not reasons, "reasons": reasons},
        "comparable": {"ok": not reasons, "reasons": reasons},
        "acceptance": _acceptance(result, reasons),
        "result": result,
    }


def identity_reasons(plan: dict, project: Path, *, prepared=None, home=None, stack=None) -> list[dict]:
    """Name each identity that no longer matches ``plan``. One change, one code."""
    if not isinstance(plan, dict) or "record" not in plan:
        return [_reason("identity.record", "The frozen plan has no record identity.")]
    record, code = contained(project, plan["record"]["path"])
    if code or record is None or not record.is_file() or file_digest(record) != plan["record"].get("digest"):
        return [_reason("identity.record", "The record file no longer matches the frozen plan.")]
    draft = plan["draft"]
    from .selection import original_cases
    selection = draft["selection"]
    try:
        current = compile_target(record, cwd=project, plan=selection["plan"],
                                 cases=original_cases(selection))
    except VerificationError as exc:
        code = exc.diagnostics[0].code
        reason = "identity.input" if code.startswith(("resource.", "path.")) else "identity.implementation"
        return [_reason(reason, str(exc))]
    if current["digest"] != draft["digest"]:
        return [_reason("identity.implementation", "A module definition or its expanded plan changed.")]
    runtime = None
    if expected := plan.get("environment", {}).get("managed"):
        from ..storage import ForgeError
        from .managed import reopen
        try:
            runtime = reopen(expected, home, stack=stack)
        except (ForgeError, OSError, KeyError, ValueError, TypeError) as exc:
            return [_reason("identity.environment", str(exc))]
    executor = plan.get("environment", {}).get("executor")
    if executor:
        from .queue import resolve
        from ..storage import ForgeError
        try:
            if resolve(home, executor["name"])[1] != executor:
                return [_reason("identity.executor", "The executor configuration changed.")]
        except (ForgeError, OSError, KeyError, TypeError, ValueError) as exc:
            return [_reason("identity.executor", str(exc))]
    fresh = prepare(current, project, runtime=runtime, executor=executor)
    if prepared is not None:
        prepared.update(fresh)
    reasons = []
    reasons.extend(_binding_reasons(plan.get("bindings") or {}, fresh["bindings"]))
    reasons.extend(_resource_reasons(plan.get("inputs") or [], fresh["resources"]))
    reasons.extend(_implementation_reasons(plan, fresh))
    if not reasons and plan["environment"] != fresh["environment"]:
        reasons.append(_reason("identity.environment", "The selected environment has changed."))
    return _unique(reasons)


def _declared_files(directory, run, plan):
    from .checkpoint import checked_file
    from .layout import attempt_path

    # Collect only declared files from successful command receipts. Controller
    # timestamps, generated protocol ids and unrelated working files are excluded.
    root = Path(directory)
    artifacts = set(run["artifacts"])
    outputs = {}
    for module in plan["modules"]:
        if "files" not in module["outputs"]:
            continue
        number = 1
        while True:
            path = attempt_path(module["directory"], number)
            if (path / "outcome.json").as_posix() not in artifacts:
                break
            name = (path / "response.json").as_posix()
            number += 1
            if name not in artifacts:
                continue
            response = strict_loads(checked_file(root, name).read_text(encoding="utf-8"))
            if response["status"] != "succeeded":
                continue
            for item, info in response["outputs"]["files"].items():
                filename = (path / "work" / item).as_posix()
                if filename not in artifacts or file_digest(checked_file(root, filename)) != info["sha256"]:
                    raise ValueError(f"File {item!r} no longer matches its declared digest.")
                outputs[(module["instance"], item)] = info["sha256"]
    return outputs


def _performance_context(directory, result):
    from .library import step_results
    return {row["instance"]: [row["measurements"].get(k) for k in
                              ("mode", "host", "method", "scope", "interval", "cost")]
            for row in step_results(Path(directory), result, capability="performance.run")}


def compare_results(older, newer, *, policies=None, strict_files=False, allow_subject_change=False) -> dict:
    """Compare two archives without executing either one."""
    left, right = _open(older), _open(newer)
    reasons = [*left["reasons"], *right["reasons"]]
    cases = []
    files = []
    a, b = left["result"], right["result"]
    if a and b and a["schema"] != b["schema"]:
        reasons.append(_reason("identity.record", "Select two records or two playlists."))
    elif a and b and "members" in a:
        if policies:
            reasons.append(_reason("comparison.scope", "Choose a pair of record runs to apply measurement rules."))
        by_card = {m["card"]: m for m in b["members"]}
        if {m["card"] for m in a["members"]} != set(by_card):
            reasons.append(_reason("identity.selection", "The playlists select different cards."))
        for member in a["members"]:
            card = member["card"]
            other = by_card.get(card, {})
            if not member.get("result") or not other.get("result"):
                reasons.append(_reason("evidence.incomplete", f"Missing result for {card}."))
                continue
            pair = compare_results((Path(older) / member["result"]).parent, (Path(newer) / other["result"]).parent, strict_files=strict_files,
                                   allow_subject_change=allow_subject_change)
            reasons.extend({**item, "card": card} for item in pair["reasons"])
            cases.extend({**item, "card": card} for item in pair["cases"])
            files.extend({**item, "card": card} for item in pair["files"])
    elif a and b:
        before, after = left["plan"], right["plan"]
        from .references import same_measurements
        if not same_measurements(before, after):
            if before["record"]["digest"] != after["record"]["digest"]:
                reasons.append(_reason("identity.record", "The two runs froze different record bytes."))
            elif before["draft"]["selection"] != after["draft"]["selection"]:
                reasons.append(_reason("identity.selection", "The runs select different cases or plans."))
            else:
                reasons.append(_reason("identity.implementation", "The expanded definitions differ."))
        if _input_digest(before) != _input_digest(after):
            reasons.append(_reason("identity.input", "The two runs used different input bytes."))
        if _performance_context(older, a) != _performance_context(newer, b):
            reasons.append(_reason("identity.measurement", "Machine, build mode or measurement scope changed."))
        reasons.extend(_binding_difference(before, after, allow_subject_change=allow_subject_change))
        reasons.extend(_implementation_difference(before, after))
        if before["environment"] != after["environment"] and not reasons:
            reasons.append(_reason("identity.environment", "The bound environments differ."))
        first, second = ({(c["case"], c["variant"]): c for c in r["cases"]} for r in (a, b))
        if first.keys() != second.keys():
            reasons.append(_reason("identity.selection", "The case or variant sets differ."))
        if strict_files:
            try:
                x = _declared_files(older, a, before)
                y = _declared_files(newer, b, after)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                reasons.append(_reason("evidence.invalid", str(exc)))
            else:
                for key in sorted(x.keys() | y.keys()):
                    files.append({"module": key[0], "path": key[1], "old": x.get(key), "new": y.get(key),
                                  "same": x.get(key) == y.get(key)})
        for unknown in sorted(set(policies or {}) - {k[0] for k in first}):
            reasons.append(_reason("comparison.scope", f"No such case in the reference run: {unknown}."))
        for key in dict.fromkeys([*first, *second]):
            old, new = first.get(key, {}), second.get(key, {})
            x, y = old.get("observations", {}), new.get("observations", {})
            aliases = {k for k, row in after.get("references", {}).items()
                       if row["run_id"] == a["run_id"] and row["result_digest"] == a["digest"]}
            measurements = align(x, y, reference=a["run_id"], policies=(policies or {}).get(key[0]), aliases=aliases)
            for name, item in measurements.items():
                if item["verdict"] in ("incomparable", "missing"):
                    reasons.append(_reason("identity.observation", f"{key[0]}/{key[1]}/{name}: {item['reason']}"))
            cases.append({
                "case": key[0], "variant": key[1],
                "old": old.get("verdict"), "new": new.get("verdict"),
                "observations": measurements,
                "assertions": {"old": old.get("assertions"), "new": new.get("assertions")},
            })
    if strict_files and not files:
        reasons.append(_reason("evidence.missing", "No declared command outputs for byte comparison."))
    if not cases and not reasons:
        reasons.append(_reason("evidence.incomplete", "No comparable cases were recorded."))
    return {
        "schema": "jforge.comparison/1",
        "allow_subject_change": allow_subject_change,
        "comparable": not reasons,
        "files": files,
        "review": bool(reasons) or any(not f["same"] for f in files) or any(c["old"] == "failed" or c["new"] == "failed" or
                   any(v["review"] for v in c["observations"].values()) for c in cases),
        "reasons": _unique(reasons),
        "cases": cases,
        "old": _brief(left["result"]),
        "new": _brief(right["result"]),
    }


def _open(directory) -> dict:
    directory = Path(directory)
    plan = None
    plan_path = directory / "plan.json"
    if plan_path.is_file():
        try:
            plan = strict_loads(plan_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            plan = None
    try:
        result = read_result(directory)
    except VerificationError as exc:
        return {
            "plan": plan,
            "result": None,
            "reasons": [_reason(exc.diagnostics[0].code, exc.diagnostics[0].message)],
        }
    return {"plan": plan, "result": result, "reasons": []}


def _acceptance(result, reasons) -> dict:
    if result is None:
        return {"ok": False, "reasons": reasons or [_reason("evidence.incomplete", "The run has no readable evidence.")]}
    if result.get("schema") == "jforge.playlist-result/1":
        return {"ok": False, "reasons": [_reason(
            "acceptance.undefined", "A playlist run is not an acceptance gate for every card.",
        )]}
    plan = result.get("context", {}).get("plan")
    if plan not in {"acceptance", "release"}:
        return {"ok": False, "reasons": [_reason(
            "acceptance.undefined", f"Plan {plan!r} has no acceptance gate.",
        )]}
    if result.get("context", {}).get("diagnostic"):
        return {"ok": False, "reasons": [_reason(
            "acceptance.ordinary", "A partial selection is not formal acceptance.",
        )]}
    if reasons:
        return {"ok": False, "reasons": reasons}
    if result["environment"]["status"] != "verified":
        return {"ok": False, "reasons": [_reason("identity.environment", "Environment was not verified.")]}
    if result.get("summary", {}).get("status") != "passed":
        return {"ok": False, "reasons": [_reason("acceptance.failed", "The acceptance run did not pass.")]}
    return {"ok": True, "reasons": []}


def _playlist_reasons(result: dict, project: Path) -> list[dict]:
    playlist = result.get("playlist") or {}
    path = project / playlist.get("path", "jarvis.forge.yaml")
    if not path.is_file() or file_digest(path) != playlist.get("digest"):
        return [_reason("identity.playlist", "The playlist file no longer matches this run.")]
    return []


def _binding_reasons(old: dict, new: dict) -> list[dict]:
    reasons = []
    for name, before in old.items():
        after = new.get(name) or {}
        if _tool_signature(before) == _tool_signature(after):
            continue
        code = _tool_code(before, after)
        reasons.append(_reason(code, f"Tool {name!r} no longer matches the frozen binding."))
    for name in new:
        if name not in old:
            reasons.append(_reason("identity.subject", f"Tool {name!r} was not part of the frozen binding."))
    return reasons


def _tool_code(before: dict, after: dict) -> str:
    if before.get("kind") == "package":
        same_name = before.get("name") == after.get("name") and before.get("version") == after.get("version")
        if same_name and before.get("digest") != after.get("digest"):
            return "identity.content"
        return "identity.subject"
    python_keys = ("interpreter_digest", "python_version", "status")
    if "interpreter_digest" in before or "python_version" in before:
        if any(before.get(key) != after.get(key) for key in python_keys):
            return "identity.environment"
    return "identity.subject"


def _tool_signature(binding: dict):
    sources = binding.get("sources") or {}
    return (
        binding.get("status"), binding.get("kind"), binding.get("name"), binding.get("version"),
        binding.get("digest"), binding.get("interpreter_digest"), binding.get("python_version"),
        binding.get("origin") if binding.get("kind") == "package" else None,
        binding.get("editable"), binding.get("outside"),
        tuple(binding.get("entries") or ()),
        tuple(binding.get("modules") or ()),
        tuple(sorted((key, (value or {}).get("digest")) for key, value in sources.items())),
        binding.get("code"),
    )


def _resource_identity(row):
    return row.get("digest"), (row.get("artifact") or {}).get("layout_sha256")


def _resource_reasons(old: list, new: list) -> list[dict]:
    fresh = {item.get("id"): item for item in new}
    reasons = []
    for item in old:
        current = fresh.get(item.get("id")) or {}
        if item.get("status") != current.get("status") or _resource_identity(item) != _resource_identity(current):
            reasons.append(_reason("identity.input", f"Input {item.get('id')!r} content changed."))
    return reasons


def _implementation_reasons(plan: dict, fresh: dict) -> list[dict]:
    reasons = []
    nodes = {node["path"]: node for node in plan["draft"]["nodes"]}
    recorded = {item["instance"]: item.get("implementation") or {} for item in plan.get("modules") or []}
    for path, node in nodes.items():
        adapter = adapter_for(node)
        if adapter is None:
            reasons.append(_reason("identity.implementation", f"No registered implementation for {path!r}."))
            continue
        current = adapter.implementation(node, fresh["bindings"])
        if _implementation_signature(recorded.get(path) or {}) != _implementation_signature(current):
            reasons.append(_reason("identity.implementation", f"Implementation of {path!r} changed."))
    return reasons


def _implementation_signature(implementation: dict):
    """Identify the adapter and its target source.

    Interpreter and distribution bytes belong to the environment and subject
    bindings. Copying them into the implementation must not add a second reason.
    """
    source = implementation.get("source") if isinstance(implementation.get("source"), dict) else {}
    return (
        implementation.get("id"),
        implementation.get("digest"),
        source.get("digest"),
    )


def _input_digest(plan: dict):
    return tuple((item.get("id"), _resource_identity(item)) for item in plan.get("inputs") or [])


def _binding_difference(older: dict, newer: dict, *, allow_subject_change=False) -> list[dict]:
    left = older.get("bindings") or {}
    right = newer.get("bindings") or {}
    if set(left) != set(right):
        return [_reason("identity.subject", "The two runs bound different tools.")]
    reasons = []
    for name in left:
        if (allow_subject_change and left[name]["role"] == right[name]["role"] == "subject"
                and left[name]["kind"] == right[name]["kind"] and left[name]["name"] == right[name]["name"]
                and left[name]["status"] == right[name]["status"] == "verified"
                and _tool_code(left[name], right[name]) != "identity.environment"):
            continue
        if _tool_signature(left[name]) == _tool_signature(right[name]):
            continue
        reasons.append(_reason(
            _tool_code(left[name], right[name]),
            f"Tool {name!r} differs between the two runs.",
        ))
    return reasons


def _implementation_difference(older: dict, newer: dict) -> list[dict]:
    left = {item.get("instance"): item.get("implementation") or {} for item in older.get("modules") or []}
    right = {item.get("instance"): item.get("implementation") or {} for item in newer.get("modules") or []}
    if set(left) != set(right):
        return [_reason("identity.implementation", "The two runs used different module instances.")]
    reasons = []
    for name in left:
        if _implementation_signature(left[name]) != _implementation_signature(right[name]):
            reasons.append(_reason("identity.implementation", f"Implementation of {name!r} differs between the two runs."))
    return reasons


def _brief(result):
    if not result:
        return None
    context = result.get("context") or {}
    return {
        "run_id": result.get("run_id"),
        "digest": result.get("digest"),
        "status": (result.get("summary") or {}).get("status"),
        "record": context.get("record") or (result.get("playlist") or {}).get("name"),
        "plan": context.get("plan", result.get("plan")),
    }


def _reason(code: str, message: str) -> dict:
    return {"code": code, "message": message}


def _unique(reasons: list[dict]) -> list[dict]:
    found = []
    seen = set()
    for item in reasons:
        key = (item.get("card"), item["code"], item["message"])
        if key in seen:
            continue
        seen.add(key)
        found.append(item)
    return found
