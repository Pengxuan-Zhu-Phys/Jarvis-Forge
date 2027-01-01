"""Run one record or one playlist in an already prepared local environment.

``compile_target`` stays read-only. This module consumes its draft, freezes
an execution plan, and dispatches that plan. A record file and a playlist
use the same record runner. An explicit plan is applied to every playlist
member before anything starts, and is never replaced with another plan.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import uuid

from .. import process_groups
from ..storage import record_invocation
from .adapters import adapter_for
from .binding import freeze, prepare
from .checkpoint import exclusive_run
from .errors import Diagnostic, Diagnostics, Location, VerificationError
from .identity import digest_matches, seal
from .layout import reserve
from .observers import member_event_status, playlist_summary
from .evidence import EventLog, build_result, commit_result, write_json
from .planning import compile_target
from .plan_links import DEFAULT_TIMEOUT_SECONDS
from .project import locate
from .schedule import dispatch
from .schemaio import audit_plan, validate_execution


def run_target(target, *, plan=None, cases=None, cwd=None, root=None,
               timeout=None, cancel=None, limits=None) -> dict:
    """Compile ``target`` and execute the selected plan locally.

    ``root`` is the directory that will contain the run. When it is omitted,
    a temporary directory is created. The call does not install software,
    import the target function, or switch the process environment.
    """
    base = Path(cwd) if cwd is not None else None
    diagnostics = Diagnostics()
    found = locate(target, base, diagnostics)
    if found is None:
        diagnostics.raise_if_any()
    draft = compile_target(target, plan=plan, cases=cases, cwd=cwd, limits=limits)
    parent = Path(root) if root is not None else Path(tempfile.mkdtemp(prefix="jforge-run-"))
    parent = parent.absolute()
    return run_compiled(draft, project=found.root, parent=parent, plan=plan, timeout=timeout, cancel=cancel)


@process_groups.cancellable
def run_compiled(draft, *, project, parent, plan=None, timeout=None, cancel=None, runtimes=None, force=False, home=None, notify=None):
    """Consume exactly the selection that was checked by the project planner."""
    if draft["schema"] == "jforge.verification.playlist-draft/1":
        return _run_playlist(
            draft, project=project, parent=parent, requested=plan, notify=notify, runtimes=runtimes, force=force, home=home,
            timeout=timeout, cancel=cancel,
        )
    result = execute_plan(
        draft, project=project, parent=parent, notify=notify, force=force, home=home, runtime=(runtimes or {}).get(draft["digest"]),
        timeout=timeout, cancel=cancel,
    )
    return result


def execute_plan(draft: dict, *, project, parent, timeout=None, cancel=None, runtime=None, deferred=None, force=False, home=None, notify=None) -> dict:
    """Bind, freeze, and dispatch one plan draft. The draft is audited first."""
    if not digest_matches(draft):
        raise VerificationError([Diagnostic(
            "plan.internal",
            "Plan draft digest does not match its contents.",
            Location(draft.get("source", {}).get("path", "plan"), 1, 1),
        )])
    problems = audit_plan(draft)
    if problems:
        raise VerificationError([Diagnostic(
            "plan.internal",
            "Plan draft failed its audit: " + problems[0],
            Location(draft.get("source", {}).get("path", "plan"), 1, 1),
        )])
    project = Path(project)
    prepared = prepare(draft, project, runtime=runtime, executor=deferred, cancelled=cancel is not None and cancel.is_set())
    if prepared["builtin"] is None:
        raise VerificationError([Diagnostic(
            "plan.internal",
            "The packaged module descriptor could not be loaded.",
            Location(draft.get("source", {}).get("path", "plan"), 1, 1),
        )])
    implementations = {}
    for node in draft["nodes"]:
        adapter = adapter_for(node)
        implementations[node["path"]] = (
            adapter.implementation(node, prepared["bindings"]) if adapter is not None else {"id": "unsupported"}
        )
    prepared["timeout_default_seconds"] = DEFAULT_TIMEOUT_SECONDS if timeout is None else timeout
    prepared["implementations"] = implementations
    prepared["force"] = force
    prepared["project"] = str(project)
    prepared["home"] = home
    from .references import snapshot, freeze_values
    prepared["references"] = snapshot(project, {"selection": draft["selection"], "record": draft["source"],
                                               "plan": draft["selection"]["plan"]})
    frozen = freeze(draft, prepared, implementations)
    if pinned := freeze_values(project, frozen):
        prepared["reference_values"] = pinned
        frozen = freeze(draft, prepared, implementations)
    problems = validate_execution(frozen, "execution-plan")
    if problems:
        raise VerificationError([Diagnostic(
            "plan.internal",
            "Frozen plan failed its schema: " + problems[0],
            Location("plan.json", 1, 1),
        )])
    if deferred and prepared["environment"]["status"] != "verified":
        raise VerificationError([Diagnostic("execution.unprepared", prepared["environment"]["reasons"][0],
                                             Location(draft["source"]["path"], 1, 1))])
    return start(draft, frozen, prepared, parent=parent, project=project, cancel=cancel, deferred=deferred, notify=notify)


def start(draft, frozen, prepared, *, parent, project, cancel=None, deferred=None, notify=None) -> dict:
    """Dispatch one frozen plan in a new run directory."""
    run_id = uuid.uuid4().hex
    run_dir = reserve(parent, "run")
    with exclusive_run(run_dir):
        record_invocation(run_dir)
        write_json(run_dir / "metadata.json", {
            "schema": "jforge.run-metadata/1",
            "run_id": run_id,
            "plan_digest": frozen["digest"],
            "record": draft["source"]["name"],
            "record_path": draft["source"]["path"],
            "revision": draft["source"]["revision"],
            "plan": draft["selection"]["plan"],
        })
        write_json(run_dir / "plan.json", frozen)
        events = EventLog(run_dir / "events.jsonl", run_id)
        if deferred:
            return {"run_id": run_id, "directory": run_dir.name, "digest": frozen["digest"]}
        if notify:
            notify(draft, run_id, run_dir, None)
        graph = dispatch(
            draft, prepared, run_dir, events,
            plan=frozen, cancel=cancel,
        )
        from .references import finalize
        result = build_result(draft, frozen, graph, run_id=run_id, run_dir=run_dir)
        commit_result(run_dir, result, frozen["digest"])
        finalize(project, run_dir, frozen, result)
        if notify:
            notify(draft, run_id, run_dir, result)
    delivered = dict(result)
    delivered["directory"] = str(run_dir)
    return delivered


def _run_playlist(draft: dict, *, project, parent, requested, timeout, cancel, runtimes=None, force=False, home=None, notify=None) -> dict:
    run_id = uuid.uuid4().hex
    run_dir = reserve(parent, "playlist")
    record_invocation(run_dir)
    events = EventLog(run_dir / "events.jsonl", run_id)
    if notify:
        notify(draft, run_id, run_dir, None)
    members = []
    explicit = requested is not None
    refused = (not draft.get("members")) or (explicit and not draft.get("ok"))
    if refused:
        for member in draft.get("members") or []:
            members.append(_unstarted(member))
        if not draft.get("members"):
            members.append({
                "card": "",
                "status": "invalid",
                "diagnostics": draft.get("notices") or [{
                    "code": "project.empty-playlist",
                    "message": "Playlist has no records.",
                }],
            })
    else:
        for member in draft["members"]:
            if cancel is not None and cancel.is_set():
                members.append({**_unstarted(member), "status": "cancelled"})
                continue
            if member.get("status") != "planned":
                members.append(_unstarted(member))
                events.emit(
                    instance=member.get("name") or member.get("card") or "member",
                    attempt=0, status="failed", origin="scheduler", code="record.invalid",
                )
                continue
            events.emit(instance=member["name"], attempt=0, status="running", origin="scheduler")
            try:
                child = execute_plan(
                    member["plan"], project=project, force=force, home=home, runtime=(runtimes or {}).get(member["plan"]["digest"]),
                    parent=run_dir / "children", notify=notify,
                    timeout=timeout, cancel=cancel,
                )
            except VerificationError as exc:
                members.append({
                    "card": member["card"],
                    "name": member.get("name", ""),
                    "revision": member.get("revision", ""),
                    "status": "failed",
                    "diagnostics": [item.to_dict() for item in exc.diagnostics],
                })
                events.emit(instance=member["name"], attempt=0, status="failed", origin="controller")
                continue
            relative = Path(child["directory"]).relative_to(run_dir) / "result.json"
            members.append({
                "card": member["card"],
                "name": member["name"],
                "revision": member["revision"],
                "status": child["summary"]["status"],
                "run_id": child["run_id"],
                "plan_digest": child["plan_digest"],
                "result": relative.as_posix(),
                "result_digest": child["digest"],
            })
            events.emit(
                instance=member["name"], attempt=0, status=member_event_status(child["summary"]["status"]),
                origin="controller",
            )
    result = _playlist_result(draft, run_id, requested, members)
    commit_result(run_dir, result)
    delivered = dict(result)
    delivered["directory"] = str(run_dir)
    return delivered


def _playlist_result(draft: dict, run_id: str, requested, members: list) -> dict:
    return seal({
        "schema": "jforge.playlist-result/1",
        "run_id": run_id,
        "playlist": {
            "name": draft["source"]["name"],
            "revision": draft["source"]["revision"],
            "path": draft["source"]["path"],
            "digest": draft["source"]["digest"],
        },
        "plan": requested,
        "members": members,
        "summary": playlist_summary(members),
        "artifacts": ["events.jsonl", "result.json"],
    })


def _unstarted(member: dict) -> dict:
    body = {
        "card": member.get("card", ""),
        "status": "invalid" if member.get("status") != "planned" else "blocked",
        "diagnostics": member.get("diagnostics") or [],
    }
    if member.get("name"):
        body["name"] = member["name"]
    if member.get("revision"):
        body["revision"] = member["revision"]
    return body
