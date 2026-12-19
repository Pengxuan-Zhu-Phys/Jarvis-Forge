"""Shared command operations for the CLI and the Python API.

``validate`` only compiles. ``check`` and ``run`` use the same binder,
scheduler, and evidence writer as ``run_target``.
"""

from __future__ import annotations

from pathlib import Path

from .adapters import adapter_for
from .binding import prepare
from .delivery import create_project, fetch_project, list_catalog, list_project
from .discovery import discover
from .errors import Diagnostic, Diagnostics, Location, VerificationError
from .planning import compile_target
from .project import locate
from .resume import resume_run
from .run import run_target
from .sessions import failure_details, find_run, list_runs, project_root
from .validity import assess, compare_results


def validate_target(target=None, *, cwd) -> dict:
    try:
        draft = compile_target(_target(target, cwd), cwd=cwd)
    except VerificationError as exc:
        return _error(exc, 2)
    if draft.get("ok") is False:
        return _invalid_playlist(draft)
    return {"exit": 0, "payload": {"status": "valid", "discovery": discover(draft),
                                  "notices": draft.get("notices", []), **_draft_brief(draft)}}


def check_target(target=None, *, cwd, dry_run=False, no_install=False, progress=None) -> dict:
    return _execute(
        target, cwd=cwd, plan="check", dry_run=dry_run, no_install=no_install,
        progress=progress,
    )


def run_command(target=None, *, cwd, plan=None, cases=None, dry_run=False, no_install=False, resume=None, progress=None) -> dict:
    if resume:
        if plan is not None or cases or dry_run or target:
            return _message(2, "resume.conflict", "Resume keeps the frozen plan and selection.")
        return _resume(cwd=cwd, resume=resume, no_install=no_install)
    return _execute(
        target, cwd=cwd, plan=plan, cases=cases, dry_run=dry_run,
        no_install=no_install, progress=progress,
    )


def status_target(target=None, *, cwd, plan=None) -> dict:
    try:
        found = _located(target, cwd)
        rows = list_runs(found.root)
        if found.kind == "record":
            return _record_status(found.root, found.logical, rows, plan)
        draft = compile_target(found.path, cwd=found.root)
    except VerificationError as exc:
        return _error(exc, 2)
    if not draft["ok"] or not draft["members"]:
        return _invalid_playlist(draft)
    checks = [_record_status(found.root, member["card"], rows, plan) for member in draft["members"]]
    records = [item["payload"] for item in checks]
    passed = bool(records) and all(item["exit"] == 0 for item in checks)
    reasons = [{"card": record["card"], **reason} for record in records for reason in record["reasons"]]
    return {"exit": 0 if passed else 1, "payload": {
        "accepted": passed and all(record["accepted"] for record in records),
        "plan": plan or "acceptance", "records": records, "reasons": reasons,
        "status": "passed" if passed else "failed",
        "reuse": {"ok": bool(records) and all(item["reuse"]["ok"] for item in records),
                  "reasons": [r for item in records for r in item["reuse"]["reasons"]]},
    }}


def _record_status(root, card, rows, plan):
    requested = plan or "acceptance"
    gate = requested in {"acceptance", "release"}
    history = [item for item in rows if item.get("record_path") == card]
    matching = [item for item in history if item.get("plan") == requested]
    full = [item for item in matching if not item["diagnostic"]]
    candidates = full or matching or (history if plan is None else [])
    if not candidates:
        reasons = [_reason("evidence.incomplete", "No matching run is recorded for this target.")]
        return {"exit": 1, "payload": {
            "card": card, "accepted": False, "status": "missing", "plan": requested,
            "reasons": reasons, "reuse": {"ok": False, "reasons": reasons},
        }}
    latest = candidates[-1]
    directory = root / ".jforge" / "runs"
    if latest.get("parent"):
        directory = directory / latest["parent"] / "children"
    view = assess(directory / latest["directory"], project=root)
    result = view["result"] or {}
    status = result.get("summary", {}).get("status", latest["status"])
    accepted = gate and bool(full) and view["acceptance"]["ok"]
    reasons = view["acceptance"]["reasons"] if gate else view["reuse"]["reasons"]
    if gate and not matching:
        reasons = [_reason("acceptance.undefined", f"No full {requested} run is recorded for {card}.")]
    passed = accepted if gate else view["reuse"]["ok"] and status in {"passed", "reported"}
    return {"exit": 0 if passed else 1, "payload": {
        "card": card, "accepted": accepted, "status": status, "plan": latest["plan"],
        "run_id": latest["run_id"], "directory": latest["directory"], "subject": latest["subject"],
        "reasons": reasons, "reuse": view["reuse"],
    }}


def compare_command(older, newer, *, cwd, check=False) -> dict:
    try:
        left, right = _resolve_run(cwd, older), _resolve_run(cwd, newer)
    except VerificationError as exc:
        return _error(exc, 2)
    report = compare_results(left, right)
    failed = any(item.get("old") == "failed" or item.get("new") == "failed" for item in report["cases"])
    incomplete = not report["cases"] or any((report[k] or {}).get("status") not in {"passed", "reported"} for k in ("old", "new"))
    exit_code = 1 if check and (not report["comparable"] or failed or incomplete) else 0
    return {"exit": exit_code, "payload": report}


def create_command(name, *, cwd) -> dict:
    if not isinstance(name, str) or "/" in name or "\\" in name:
        return _message(2, "project.name", f"Project name {name!r} must be one path segment.")
    try:
        path = create_project(Path(cwd) / name)
    except VerificationError as exc:
        return _error(exc, 2)
    return {"exit": 0, "payload": {"name": path.name, "path": path.name}}


def fetch_command(name, *, cwd, catalog) -> dict:
    if not catalog:
        return _message(2, "catalog.missing", "Set --catalog or JFORGE_CATALOG to a local catalog.")
    try:
        path = fetch_project(name, Path(cwd) / name, catalog)
    except VerificationError as exc:
        return _error(exc, _usage_code(exc.diagnostics[0].code))
    return {"exit": 0, "payload": {"name": path.name, "path": path.name, "catalog": Path(catalog).name}}


def list_command(*, cwd, available=False, catalog=None) -> dict:
    try:
        if available:
            if not catalog:
                return _message(2, "catalog.missing", "Set --catalog or JFORGE_CATALOG to a local catalog.")
            return {"exit": 0, "payload": {"available": list_catalog(catalog)}}
        return {"exit": 0, "payload": list_project(cwd)}
    except VerificationError as exc:
        return _error(exc, _usage_code(exc.diagnostics[0].code))


def _execute(target, *, cwd, plan, dry_run, no_install, cases=None, progress=None) -> dict:
    try:
        draft = compile_target(_target(target, cwd), plan=plan, cases=cases, cwd=cwd)
    except VerificationError as exc:
        return _error(exc, 2)
    if "members" in draft and (not draft["ok"] or not draft["members"]):
        return _invalid_playlist(draft)
    found = _located(target, cwd)
    if dry_run:
        return _preview(draft, found.root, no_install=no_install)
    if progress is not None:
        progress()
    try:
        result = run_target(
            _target(target, cwd), plan=plan, cases=cases, cwd=cwd,
            root=found.root / ".jforge" / "runs",
        )
    except VerificationError as exc:
        return _error(exc, _usage_code(exc.diagnostics[0].code))
    status = result.get("summary", {}).get("status", "failed")
    code = 130 if status in {"cancelled", "interrupted"} else 0 if status in {"passed", "reported"} else 1
    directory = Path(result["directory"])
    try:
        relative = directory.relative_to(found.root).as_posix()
    except ValueError:
        relative = directory.name
    payload = {
        "run_id": result.get("run_id"),
        "status": status,
        "accepted": False,
        "plan": (result.get("context") or {}).get("plan", result.get("plan")),
        "directory": relative,
        "summary": result.get("summary"),
        "records": _result_records(result),
        "failures": failure_details(result, directory),
    }
    if no_install:
        payload["install"] = False
    return {"exit": code, "payload": payload}


def _preview(draft, project: Path, *, no_install: bool) -> dict:
    rows = []
    if draft.get("schema") == "jforge.verification.playlist-draft/1":
        plans = [member["plan"] for member in draft.get("members") or [] if member.get("status") == "planned"]
    else:
        plans = [draft]
    for item in plans:
        prepared = prepare(item, project)
        reasons = list(prepared["environment"]["reasons"])
        for node in item["nodes"]:
            adapter = adapter_for(node["capability"])
            if adapter is None:
                reasons.append(f"No installed adapter for {node['capability']}.")
                continue
            implementation = adapter.implementation(node, prepared["bindings"])
            if implementation.get("problem"):
                reasons.append(implementation["problem"]["message"])
        blocked = bool(reasons or prepared.get("block")) or prepared["environment"]["status"] != "verified"
        rows.append({
            "record": item["source"]["name"],
            "plan": item["selection"]["plan"],
            "cases": item["selection"]["cases"],
            "tools": [{"name": row["name"], "status": row["status"]} for row in prepared["bindings"].values()],
            "modules": item["order"],
            "dependencies": [{"source": e["source"], "target": e["target"]} for e in item["edges"]],
            "blocked": blocked,
            "reasons": list(dict.fromkeys(reasons)),
            "resources": [
                {"id": row.get("id"), "status": row.get("status"), "code": row.get("code")}
                for row in prepared["resources"]
            ],
        })
    blocked = any(row["blocked"] for row in rows)
    return {"exit": 1 if blocked else 0, "payload": {
        "dry_run": True, "install": False if no_install else None, "records": rows,
    }}


def _resume(*, cwd, resume, no_install) -> dict:
    root = project_root(cwd)
    if root is None:
        return _message(2, "project.missing", "Resume needs the project that owns the run.")
    directory = find_run(root, resume)
    if directory is None:
        return _message(2, "evidence.missing", f"No verification run {resume!r}.")
    try:
        result = resume_run(directory, project=root)
    except VerificationError as exc:
        return _error(exc, 1 if exc.diagnostics[0].code.startswith("identity.") else _usage_code(exc.diagnostics[0].code))
    status = result.get("summary", {}).get("status", "failed")
    code = 130 if status in {"cancelled", "interrupted"} else 0 if status in {"passed", "reported"} else 1
    return {"exit": code, "payload": {
        "run_id": result.get("run_id"),
        "status": status,
        "accepted": False,
        "resumed": bool(result.get("resumed")),
        "failures": failure_details(result, directory),
        "directory": directory.name,
        "install": False if no_install else None,
        "summary": result.get("summary"),
    }}


def _target(target, cwd):
    if target is None or target == "":
        return Path(cwd)
    return target


def _located(target, cwd):
    diagnostics = Diagnostics()
    found = locate(_target(target, cwd), Path(cwd), diagnostics)
    if found is None:
        diagnostics.raise_if_any()
    return found


def _resolve_run(cwd, identifier: str) -> Path:
    candidate = Path(identifier)
    if not candidate.is_absolute():
        candidate = Path(cwd) / candidate
    if candidate.is_dir() and ((candidate / "result.json").is_file() or (candidate / "plan.json").is_file()):
        return candidate
    found = find_run(cwd, identifier)
    if found is None:
        raise VerificationError([Diagnostic(
            "evidence.missing", f"No run {identifier!r}.", Location(str(identifier), 1, 1),
        )])
    return found


def _invalid_playlist(draft):
    diagnostics = _member_diagnostics(draft)
    message = diagnostics[0]["message"] if diagnostics else "The playlist selection is invalid."
    return {"exit": 2, "error": {"message": message, "diagnostics": diagnostics}}


def _draft_brief(draft: dict) -> dict:
    if draft.get("schema") == "jforge.verification.playlist-draft/1":
        return {
            "playlist": draft["source"]["name"],
            "records": [
                {"card": item.get("card"), "name": item.get("name"), "status": item.get("status")}
                for item in draft.get("members") or []
            ],
        }
    return {
        "record": draft["source"]["name"],
        "revision": draft["source"]["revision"],
        "plan": draft["selection"]["plan"],
        "cases": draft["selection"]["cases"],
    }


def _result_records(result: dict) -> list:
    if result.get("schema") == "jforge.playlist-result/1":
        return [
            {"card": item.get("card"), "run_id": item.get("run_id"), "status": item.get("status")}
            for item in result.get("members") or []
        ]
    context = result.get("context") or {}
    return [{"record": context.get("record"), "status": result.get("summary", {}).get("status")}]


def _member_diagnostics(draft: dict) -> list:
    rows = []
    for member in draft.get("members") or []:
        for item in member.get("diagnostics") or []:
            rows.append(item)
    return rows or list(draft.get("notices") or [])


def _error(exc: VerificationError, code: int) -> dict:
    return {
        "exit": code,
        "error": {
            "message": str(exc),
            "diagnostics": [item.to_dict() for item in exc.diagnostics],
        },
    }


def _message(code: int, error: str, message: str) -> dict:
    return {"exit": code, "error": {"message": message, "diagnostics": [_reason(error, message)]}}


def _reason(code: str, message: str) -> dict:
    return {"code": code, "message": message}


def _usage_code(code: str) -> int:
    if code in {"module.cancelled"} or code.endswith(".cancelled"):
        return 130
    prefixes = ("select.", "schema.", "path.", "project.", "yaml.", "record.", "catalog.", "graph.", "plan.")
    if code.startswith(prefixes) or code in {"resume.conflict", "evidence.missing", "evidence.invalid", "evidence.incomplete"}:
        return 2 if not code.startswith("evidence.") else 1
    return 1
