"""Read local evidence without executing code or consulting the current environment."""

from __future__ import annotations

from pathlib import Path
import re

from .adapters.protocol import invocation, request_document, verify_response
from .binding import freeze
from .checkpoint import checked_file as _file, load_outcome
from .layout import attempt_path
from .errors import Diagnostic, Location, VerificationError
from .identity import canonical, digest_matches, file_digest, strict_loads
from .observers import member_event_status, playlist_summary
from .plan_links import boundary_members
from .schemaio import audit_plan, validate_execution
from .values import resolve_inputs


COPIED = ("jforge-reuse:", "jforge-resume:")  # Origins of a step that another run executed.


def _check(condition, reason):
    if not condition:
        raise ValueError(reason)


def _json(root, name):
    return strict_loads(_file(root, name).read_text(encoding="utf-8"))


def archive_files(root, result):
    """Seal logs, events and receipts alongside the two document digests."""
    return {p: file_digest(_file(root, p)) for p in result["artifacts"] if p != "result.json"}


def load_archive(root: Path, build_result, *, children=None):
    if not (root / "completion.json").is_file():
        raise VerificationError([Diagnostic(
            "evidence.incomplete", "The run has no completion mark.", Location(str(root), 1, 1),
        )])
    try:
        return _load(root, build_result, children=children)
    except (OSError, ValueError, TypeError, KeyError, IndexError, RecursionError) as exc:
        raise VerificationError([Diagnostic(
            "evidence.invalid", f"Invalid run evidence: {exc}", Location(str(root), 1, 1),
        )]) from exc


def _load(root, build_result, *, child=False, pending=None, children=None):
    result = _json(root, "result.json")
    _check(digest_matches(result), "Invalid result digest.")
    playlist = result["schema"] == "jforge.playlist-result/1"
    _check(not (child and playlist), "A playlist cannot contain a playlist.")
    errors = validate_execution(result, "playlist-result" if playlist else "execution-result")
    if errors:
        raise ValueError(errors[0])
    run = result["run_id"]
    mark = pending or _json(root, "completion.json")
    _check(isinstance(mark, dict) and mark.get("schema") == "jforge.completion/1"
           and mark.get("run_id") == run and mark.get("result_digest") == result["digest"]
           and mark.get("plan_digest") == result.get("plan_digest"), "Completion does not match the run.")
    _check(mark.get("files") == archive_files(root, result), "Run files changed after completion.")
    events = read_events(root, run)
    if playlist:
        _check_playlist(root, result, events, build_result, children)
    else:
        plan = _json(root, "plan.json")
        check_plan(plan, result)
        check_metadata(_json(root, "metadata.json"), plan, run)
        graph = _reconstruct(root, plan, events, run)
        expected = build_result(plan["draft"], plan, graph, run_id=run, run_dir=root)
        _check(expected["digest"] == result["digest"], "Result disagrees with the plan or module evidence.")
    return result


def read_events(root, run):
    events = []
    for line in _file(root, "events.jsonl").read_text(encoding="utf-8").splitlines():
        event = strict_loads(line)
        _check(not validate_execution(event, "execution-event") and event["run"] == run
               and event["seq"] == len(events) + 1, "Invalid event or sequence.")
        events.append(event)
    return events


def _check_playlist(root, result, events, build_result, verified=None):
    _check(result["artifacts"] == ["events.jsonl", "result.json"], "Invalid playlist files.")
    _check(playlist_summary(result["members"]) == result["summary"], "Invalid playlist summary.")
    started = []
    children = set()
    for member in result["members"]:
        if "run_id" not in member:
            continue
        relative = member["result"]
        _check(re.fullmatch(r"children/[0-9]{4,}-run/result\.json", relative)
               and relative not in children, "Invalid or repeated child path.")
        children.add(relative)
        child = _load(_file(root, relative).parent, build_result, child=True)
        _check(child["run_id"] == member["run_id"] and child["digest"] == member["result_digest"]
               and child["plan_digest"] == member["plan_digest"]
               and child["context"]["record"] == member["name"]
               and child["context"]["revision"] == member["revision"]
               and child["summary"]["status"] == member["status"], "Child run does not match its member.")
        if verified is not None:
            verified[relative] = child
        started.extend([(member["name"], "running"), (member["name"], member_event_status(member["status"]))])
    names = {m["name"] for m in result["members"] if "run_id" in m}
    actual = [(e["instance"], e["status"]) for e in events if e["instance"] in names]
    _check(actual == started, "Playlist events disagree with its children.")


def check_metadata(meta, plan, run):
    expected = {"schema": "jforge.run-metadata/1", "run_id": run,
                "plan_digest": plan["digest"], "record": plan["record"]["name"],
                "record_path": plan["record"]["path"], "revision": plan["revision"], "plan": plan["plan"]}
    _check(meta == expected, "Run metadata disagrees with the frozen plan.")


def check_plan(plan, result):
    _check(digest_matches(plan) and plan["digest"] == result["plan_digest"], "Invalid plan digest.")
    _check(not validate_execution(plan, "execution-plan"), "Invalid execution plan.")
    draft = plan["draft"]
    _check(digest_matches(draft) and not audit_plan(draft), "Invalid embedded draft.")
    impl = {m["instance"]: m["implementation"] for m in plan["modules"]}
    bindings = plan["bindings"]
    _check(set(bindings) == {tool["id"] for tool in draft["tools"]}, "Incorrect software bindings.")
    for tool in draft["tools"]:
        _check(all(bindings[tool["id"]][k] == tool[k] for k in ("id", "role", "kind", "name")),
               "Software identity changed.")
    projection = freeze(draft, {"bindings": bindings, "resources": plan["inputs"],
                                "timeout_default_seconds": plan.get("timeout_default_seconds"),
                                "environment": plan["environment"], "references": plan.get("references"),
                                "reference_values": plan.get("reference_values")}, impl)
    _check(projection["digest"] == plan["digest"], "Execution plan disagrees with the draft.")


def _reconstruct(root, plan, events, run, *, partial=False):
    """Rebuild only published ports, using the recorded attempts and their dependency order."""
    draft = plan["draft"]
    nodes = {node["path"]: node for node in draft["nodes"]}
    modules = {module["instance"]: module for module in plan["modules"]}
    members = boundary_members(draft)
    published = {("inputs", r["id"]): r["artifact"] for r in plan["inputs"] if r["status"] == "verified"}
    states, boundaries, active, attempts = {}, {}, {}, {}
    from .schedule import _predecessors, retryable, groups_for
    composites = {b["path"]: b for b in draft.get("boundaries", [])}
    predecessors = _predecessors(draft, members)
    for event in events:
        path, status = event["instance"], event["status"]
        _check(path not in states and path not in boundaries, f"Duplicate terminal event for {path}.")
        if path in members:
            _check(event["attempt"] == 0 and status in {"blocked", "succeeded"}
                   and members[path] <= states.keys(), f"Invalid composite event for {path}.")
            if status == "succeeded":
                _check(all(states[p]["status"] == "succeeded" for p in members[path]), "Incomplete composite.")
                for item in draft["output_maps"]:
                    if item["boundary"] == path:
                        published[path, item["port"]] = published[item["source"], item["source_port"]]
            boundaries[path] = _state(event, "boundary")
            continue
        node = nodes[path]
        number = event["attempt"]
        if status == "running":
            locks = groups_for(path, nodes, composites, members)
            _check(path not in active and number == attempts.get(path, 1)
                   and len(active) < min(draft["execution"].get("max_concurrency", 1), 64)
                   and not any(locks & groups_for(p, nodes, composites, members) for p in active),
                   f"Invalid attempt for {path}.")
            for dep in predecessors[path]:
                parent = states.get(dep) or boundaries.get(dep)
                _check(parent and parent["status"] == "succeeded", f"Unfinished dependency {dep}.")
            active[path] = number
            continue
        _check(status in {"failed", "blocked", "succeeded", "interrupted", "cancelled"}
               and number == active.get(path, 0), f"Inconsistent attempt for {path}.")
        state = _state(event, node["capability"])
        if path in active:
            active.pop(path)
            _check_attempt(root, modules[path], node, published, run, plan["digest"], state, event.get("retry"))
        else:
            _check(status != "succeeded" and "log" not in event, f"Missing attempt for {path}.")
        if event.get("retry"):
            limit = node.get("retries", draft["execution"].get("retries", 0))
            _check(status == "failed" and 0 < number <= limit and retryable(state["diagnostics"]), "Unexpected retry.")
            attempts[path] = number + 1
        else:
            states[path] = state
    if not partial:
        _check(not active and states.keys() == nodes.keys() and boundaries.keys() == members.keys(),
               "Run is missing terminal events.")
    else:
        # An existing attempt without its matching start event must never be run again.
        for path in nodes.keys() - states.keys():
            relative = attempt_path(modules[path]["directory"], attempts.get(path, 1))
            _check(not (root / relative).is_symlink() and not (root / relative.parent).is_symlink()
                   and not (root / "modules").is_symlink(), "Invalid attempt directory.")
            _check(path in active or not (root / relative).exists(), "Attempt has no running event.")
    states = {p: states[p] for p in draft["order"] if p in states}
    return {"nodes": states, "boundaries": boundaries, "published": published,
            "active": active, "attempts": attempts}


def _state(event, capability):
    return {"status": event["status"], "capability": capability, "attempt": event["attempt"],
            "diagnostics": event.get("diagnostics", []), "blocked_by": event.get("source"),
            "log": event.get("log"), "returncode": event.get("returncode")}


def _check_attempt(root, module, node, published, run, plan_digest, state, retry):
    number = state["attempt"]
    directory = attempt_path(module["directory"], number)
    _file(root, (directory / "outcome.json").as_posix())
    values, origins, diagnostic = resolve_inputs(node["inputs"], published)
    _check(not diagnostic, "Inputs do not match published outputs.")
    expected = request_document(invocation(node, module["implementation"], values, origins, run, plan_digest, number))
    outcome = load_outcome(root / directory, expected)
    _check(outcome.get("returncode") == state["returncode"], "Exit status changed.")
    if state["log"] is not None:
        _check(state["log"] == (directory / "stdout.log").as_posix(), "Wrong attempt directory.")
    state["inputs"] = values
    response = outcome["response"]
    if retry:
        _check(not outcome.get("killed"), "Interrupted attempts cannot be retried.")
        if not outcome.get("started"):
            _check(state["diagnostics"] == outcome["diagnostics"], "Missing start failure.")
        elif outcome.get("returncode"):
            _check(state["diagnostics"][0]["code"] == "module.exit", "Invalid process failure.")
        else:
            _check(not verify_response(response, expected) and response["status"] == "failed"
                   and response["diagnostics"] == state["diagnostics"], "Unconfirmed retry.")
    if state["status"] != "succeeded":
        return
    _check(state["log"] and outcome["started"] and not outcome.get("killed")
           and state["returncode"] == 0 and not verify_response(response, expected)
           and response["status"] == "succeeded" and set(response["outputs"]) == set(node["outputs"]),
           "Success does not match the worker receipt.")
    if response.get("origin", "").startswith(COPIED):
        proof = _json(root, (directory / "reuse.json").as_posix())
        # Continuing a run by name needs no declaration. Reuse across runs does.
        _check(proof.get("origin") == response["origin"] and proof.get("schema") == "jforge.reuse/1"
               and (node.get("reuse") is True or response["origin"].startswith("jforge-resume:")),
               "Invalid reuse provenance.")
        state["origin"] = response["origin"]
    state["outputs"] = response["outputs"]
    for port, value in response["outputs"].items():
        published[node["path"], port] = value
