"""Continue a verified prefix of the ordinary local execution path."""

from pathlib import Path

from .. import process_groups
from .archive import _json, _reconstruct, check_metadata, check_plan, read_events
from .checkpoint import exclusive_run, refuse
from .evidence import EventLog, build_result, commit_result, read_result
from .layout import attempt_path
from .plan_links import DEFAULT_TIMEOUT_SECONDS
from .run import start
from .schedule import dispatch
from .validity import identity_reasons


@process_groups.cancellable
def resume_run(directory, *, project, home=None, submitted=None, restart=0, timeout: float = DEFAULT_TIMEOUT_SECONDS, cancel=None) -> dict:
    root = Path(directory).absolute()
    if not root.is_dir() or root.is_symlink() or not (root / "plan.json").is_file():
        refuse("evidence.incomplete", "Resume requires a record with a frozen plan.", root)
    try:
        from contextlib import ExitStack
        with exclusive_run(root), ExitStack() as stack:
            return _continue(root, Path(project).absolute(), timeout, cancel, home, stack, submitted, restart)
    except (ValueError, OSError, IndexError, KeyError, TypeError, RecursionError) as exc:
        refuse("evidence.invalid", f"Cannot resume incomplete or inconsistent evidence: {exc}", root)


def _continue(root, project, timeout, cancel, home, stack, submitted, restart):
    plan = _json(root, "plan.json")
    meta = _json(root, "metadata.json")
    if not isinstance(meta, dict) or not isinstance(meta.get("run_id"), str) or not meta["run_id"]:
        refuse("evidence.invalid", "Missing run identity.", root)
    check_plan(plan, meta)
    draft = plan["draft"]
    run_id = meta["run_id"]
    check_metadata(meta, plan, run_id)
    if (root / "completion.json").is_symlink():
        refuse("evidence.invalid", "Invalid completion mark.", root)
    completed = (root / "completion.json").exists()
    cancelled = False
    if completed:
        result = read_result(root)
        cancelled = result["summary"]["status"] == "cancelled" and not plan["environment"].get("executor")
    if not completed and plan["environment"].get("executor") and submitted != plan["digest"]:
        refuse("execution.queued", "Use the submitting job ID to resume this scheduled run.", root)
    if cancelled and plan["environment"]["status"] != "verified":
        refuse("resume.unprepared", "The run was cancelled before its software was ready. Start it again.", root)
    prepared = {}
    reasons = identity_reasons(plan, project, prepared=prepared, home=home, stack=None if completed and not cancelled else stack)
    if reasons:
        refuse(reasons[0]["code"], reasons[0]["message"], plan["record"]["path"])
    if cancelled:
        return _follow(root, result, plan, prepared, project, home, cancel)
    if completed:
        return {**result, "directory": str(root), "resumed": False}

    prefix = _reconstruct(root, plan, read_events(root, run_id), run_id, partial=True)
    # A resumed run may only recover work from its own confirmed prefix.
    # Never import a new producer into a previously frozen --full run.
    prepared.update(project=str(project), home=home, published=prefix["published"], force=True,
                    implementations={m["instance"]: m["implementation"] for m in plan["modules"]})
    if submitted:
        prepared["restart"] = restart
    graph = dispatch(
        draft, prepared, root, EventLog(root / "events.jsonl", run_id, resume=True),
        plan=plan, cancel=cancel, legacy_timeout=timeout,
        reused=prefix["nodes"], settled=prefix["boundaries"], active=prefix["active"],
        attempts=prefix["attempts"],
    )
    result = build_result(draft, plan, graph, run_id=run_id, run_dir=root)
    commit_result(root, result, plan["digest"])
    from .references import finalize
    finalize(project, root, plan, result)
    return {**result, "directory": str(root), "resumed": True}


def _follow(root, result, plan, prepared, project, home, cancel):
    """Continue a cancelled run in a new one. The sealed archive keeps its verdict.

    Both runs use the same frozen plan. Steps that the first run confirmed are
    copied with their origin. The interrupted step and the rest are executed.
    """
    modules = {module["instance"]: module for module in plan["modules"]}
    finished = {event["instance"]: attempt_path(modules[event["instance"]]["directory"], event["attempt"])
                for event in read_events(root, result["run_id"])
                if event["status"] == "succeeded" and event["instance"] in modules}
    prepared.update(project=str(project), home=home, force=True,
                    implementations={name: module["implementation"] for name, module in modules.items()},
                    follows={"root": root, "result": result, "finished": finished, "carried": {}})
    # A member of a sealed playlist cannot gain another child.
    parent = root.parents[2] if root.parent.name == "children" else root.parent
    return {**start(plan["draft"], plan, prepared, parent=parent, project=project, cancel=cancel),
            "resumed": True, "resumed_from": result["run_id"]}
