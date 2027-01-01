"""Shared command operations for the CLI and the Python API.

``validate`` only compiles. ``check`` and ``run`` use the same binder,
scheduler, and evidence writer as ``run_target``.
"""

from __future__ import annotations

from pathlib import Path

from . import checker_bridge
from .delivery import create_project, fetch_project, list_catalog, list_project
from .discovery import discover
from .errors import Diagnostic, Diagnostics, Location, VerificationError
from .planning import compile_target
from .project import locate
from .resume import resume_run
from .run import run_compiled
from ..storage import ForgeError
from .sessions import failure_details, find_run, list_runs, project_root
from .validity import assess, compare_results


def validate_target(target=None, *, cwd) -> dict:
    if path := checker_bridge.target_path(target, cwd):
        return checker_bridge.validate(path)
    try:
        draft = compile_target(_target(target, cwd), cwd=cwd)
    except VerificationError as exc:
        return _error(exc, 2)
    if draft.get("ok") is False:
        return _invalid_playlist(draft)
    return {"exit": 0, "payload": {"status": "valid", "discovery": discover(draft),
                                  "notices": draft.get("notices", []), **_draft_brief(draft)}}


def check_target(target=None, *, cwd, dry_run=False, no_install=False, progress=None,
                 home=None, profile=None, env=None, inventory=None) -> dict:
    return _execute(
        target, cwd=cwd, plan="check", dry_run=dry_run, no_install=no_install,
        progress=progress, home=home, profile=profile, env=env, inventory=inventory,
    )


def run_command(target=None, *, cwd, plan=None, cases=None, dry_run=False, no_install=False, resume=None, progress=None,
                executor=None, detach=False, redo=False,
                home=None, profile=None, env=None, inventory=None) -> dict:
    if resume:
        if plan is not None or cases or dry_run or target or profile or env or executor or redo:
            return _message(2, "resume.conflict", "Resume keeps the frozen plan and selection.")
        from . import queue
        if folder := queue.locate(cwd, resume):
            try:
                job = queue.resume(folder, home=home)
                if job["status"] not in {"uncertain", "rejected", "submitting"} and not detach:
                    job = queue.inspect(folder, home=home, watch=True)
                return _job_result(job)
            except (ForgeError, OSError) as exc:
                return _message(1, "resume.failed", str(exc))
        if detach:
            return _message(2, "resume.conflict", "Only a scheduled job can be detached.")
        return _resume(cwd=cwd, resume=resume, no_install=no_install, home=home)
    return _execute(
        target, cwd=cwd, plan=plan, cases=cases, dry_run=dry_run,
        no_install=no_install, progress=progress, home=home, profile=profile,
        env=env, inventory=inventory, executor=executor, detach=detach, redo=redo,
    )


def _job_result(row):
    ok = row["status"] in {"passed", "reported", "queued", "running"}
    return {"exit": 0 if ok else 1, "payload": row}


def status_target(target=None, *, cwd, plan=None, home=None, acceptance_id=None) -> dict:
    from .gates import scope_error
    try:
        path = checker_bridge.target_path(target, cwd)
        found = None if path else _located(target, cwd)
        if problem := scope_error(home, path or found.path, plan or "acceptance"):
            return {"exit": 1, "payload": {"status": "failed", "accepted": False,
                                           "reasons": [_reason("acceptance.scope", problem)]}}
        if path:
            return checker_bridge.status(path, home, plan, acceptance_id)
        rows = list_runs(found.root)
        if acceptance_id:
            if found.kind != "record":
                return _message(2, "select.invalid", "Select one record to check its batches.")
            from .gates import batch_status
            return batch_status(found, rows, plan or "acceptance", acceptance_id, home)
        if found.kind == "record":
            return _record_status(found.root, found.logical, rows, plan, home)
        draft = compile_target(found.path, cwd=found.root)
    except VerificationError as exc:
        return _error(exc, 2)
    if not draft["ok"] or not draft["members"]:
        return _invalid_playlist(draft)
    checks = [_record_status(found.root, member["card"], rows, plan, home) for member in draft["members"]]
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


def _record_status(root, card, rows, plan, home):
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
    view = assess(directory / latest["directory"], project=root, home=home)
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


def verify_command(target=None, *, cwd, home, plan=None, step=None):
    """Independently reconstruct the last archive, including upstream and control edges."""
    try:
        found = _located(target, cwd)
        draft = compile_target(found.path, plan=plan, cwd=found.root)
    except VerificationError as exc:
        return _error(exc, 2)
    if draft.get("ok") is False:
        return _invalid_playlist(draft)
    from .preparation import _drafts
    history = list_runs(found.root)
    checks = []
    for card in _drafts(draft):
        if step and step not in card["order"]:
            return _message(2, "select.step", f"No module {step!r} in {card['source']['name']}.")
        matched = next((row for row in reversed(history) if not row["diagnostic"] and
                        row["record_path"] == card["source"]["path"] and row["plan"] == card["selection"]["plan"]), None)
        if not matched:
            return _message(1, "evidence.missing", f"No complete selection for {card['source']['path']}.")
        run = find_run(found.root, matched["run_id"])
        if run is None:
            return _message(1, "evidence.missing", "The selected archive is missing.")
        reuse = assess(run, project=found.root, home=home)["reuse"]
        checks.append({"record": card["source"]["name"], "run_id": matched["run_id"], **reuse})
    passed = bool(checks) and all(row["ok"] for row in checks)
    return {"exit": 0 if passed else 1, "payload": {
        "verified": passed, "step": step, "records": checks, "accepted": False}}


def compare_command(older, newer, *, cwd, check=False, rules=None, strict_files=False, allow_subject_change=False) -> dict:
    try:
        right = _resolve_run(cwd, newer)
        if older in {"daily", "golden"}:
            from .references import resolve
            from .sessions import project_root
            project = project_root(cwd)
            if project is None:
                raise ForgeError("Select a reference inside a verification project.")
            left = resolve(project, right, older, current=True)
        else:
            left = _resolve_run(cwd, older)
        policies = None
        if rules is not None:
            from .comparison import policies as parse_policies
            from .yamlutil import load_yaml
            document = load_yaml(Path(cwd) / rules)
            policies = parse_policies(document)
    except (ForgeError, OSError) as exc:
        return _message(1, "comparison.reference", str(exc))
    except ValueError as exc:
        return _message(2, "comparison.policy", str(exc))
    except VerificationError as exc:
        return _error(exc, 2)
    report = compare_results(left, right, policies=policies, strict_files=strict_files,
                             allow_subject_change=allow_subject_change)
    if rules is not None:
        report["rules_digest"] = document.digest
    failed = any(item.get("old") == "failed" or item.get("new") == "failed" for item in report["cases"])
    failed |= any(not entry["same"] for entry in report["files"])
    failed |= any(measure["verdict"] not in {"passed", "recorded"}
                  for case in report["cases"] for measure in case["observations"].values())
    incomplete = not report["cases"] or any((report[k] or {}).get("status") not in {"passed", "reported"} for k in ("old", "new"))
    exit_code = 1 if check and (not report["comparable"] or failed or incomplete) else 0
    return {"exit": exit_code, "payload": report}


def create_command(name, *, cwd, source=None, plan=None, preview=False, expected=None, home=None) -> dict:
    if not isinstance(name, str) or "/" in name or "\\" in name:
        return _message(2, "project.name", f"Project name {name!r} must be one path segment.")
    try:
        if source:
            from .migration import migrate
            receipt = migrate(Path(cwd) / source, Path(cwd) / name, plan=plan, home=home,
                              preview=preview, expected=expected)
            return {"exit": 0, "payload": {"name": name, "path": name, "dry_run": preview,
                                           "migration": receipt}}
        elif plan or expected is not None or preview:
            raise ForgeError("Use --plan, --dry-run and --digest with --from.")
        else:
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


def list_cases(target, *, cwd, plan, collect, home, profile, env) -> dict:
    """List selected cases or explicitly collect an already prepared native suite."""
    from .discovery import native_inventory
    from .managed import provision
    from .preparation import _drafts
    from .queue import check

    if path := checker_bridge.target_path(target, cwd):
        return checker_bridge.list_cases(path, home, plan, env, collect)
    try:
        draft = compile_target(target, cwd=cwd, plan=plan)
        if draft.get("ok") is False:
            return _invalid_playlist(draft)
        members = _drafts(draft)
        records = [{"record": card["source"]["name"], "plan": card["selection"]["plan"],
                    "cases": [{"id": case["id"], "variants": [v["key"] for v in case["variants"]]}
                              for case in card["cases"]]} for card in members]
        if not collect:
            return {"exit": 0, "payload": {"records": records}}
        root = _located(target, cwd).root
        check({"kind": "local"}, draft, root, False)
        with provision(draft, root, home=home, profile=profile, env=env, install=False) as (report, runtimes):
            if report["blocked"]:
                return {"exit": 1, "payload": report}
            for card, row in zip(members, records):
                row["native"] = native_inventory(card, root, runtimes.get(card["digest"]))
        items = [item for row in records for item in row["native"]]
        if not items:
            return _message(2, "discover.unavailable", "No native discoverer for this selection. Omit --discover.")
        exact = all(not item["missing"] and not item["unexpected"] for item in items)
        return {"exit": int(not exact), "payload": {"records": records, "status": "matched" if exact else "mismatch"}}
    except VerificationError as exc:
        return _error(exc, 2)
    except (ForgeError, OSError, ValueError, TypeError, KeyError) as exc:
        return _message(1, "discover.failed", str(exc))


def list_command(*, cwd, available=False, catalog=None) -> dict:
    try:
        if available:
            if not catalog:
                return _message(2, "catalog.missing", "Set --catalog or JFORGE_CATALOG to a local catalog.")
            return {"exit": 0, "payload": {"available": list_catalog(catalog)}}
        return {"exit": 0, "payload": list_project(cwd)}
    except VerificationError as exc:
        return _error(exc, _usage_code(exc.diagnostics[0].code))


def install_command(target=None, *, cwd, plan=None, cases=None, dry_run=False, no_install=False,
                    home=None, profile=None, env=None, inputs_only=False, executor=None):
    return _execute(target, cwd=cwd, plan=plan, cases=cases, dry_run=dry_run, no_install=no_install,
                    home=home, profile=profile, env=env, prepare_only=True, inputs_only=inputs_only, executor=executor)


def _execute(target, *, cwd, plan, dry_run, no_install, cases=None, progress=None, prepare_only=False, inputs_only=False,
             executor=None, detach=False, redo=False,
             home=None, profile=None, env=None, inventory=None) -> dict:
    if path := checker_bridge.target_path(target, cwd):
        return checker_bridge.execute(path, home, plan=plan, cases=cases, env=env, preview=dry_run or prepare_only,
                                      full=redo, executor=executor, detach=detach, inputs_only=inputs_only)
    try:
        draft = compile_target(_target(target, cwd), plan=plan, cases=cases, cwd=cwd)
    except VerificationError as exc:
        return _error(exc, 2)
    if "members" in draft and (not draft["ok"] or not draft["members"]):
        return _invalid_playlist(draft)
    found = _located(target, cwd)
    from . import queue
    try:
        spec, public = queue.resolve(home, executor) if executor else ({"kind": "local"}, None)
        if not prepare_only or executor:
            queue.check(spec, draft, found.root, detach)
    except (ForgeError, OSError) as exc:
        return _message(2, "execution.invalid", str(exc))
    if dry_run:
        preview = _preview(
            draft, found.root, no_install=no_install, home=home, profile=profile,
            env=env, inventory=inventory, inputs_only=inputs_only,
        )
        if public:
            preview["payload"]["executor"] = public
        return preview
    from .managed import provision
    try:
        if not inputs_only:
            queue._base(found.root)
        with provision(draft, found.root, home=home, profile=profile, env=env,
                       install=not no_install, inventory=inventory, inputs_only=inputs_only, executor=public, verify=prepare_only) as (report, runtimes):
            if public:
                report["executor"] = public
            if report["blocked"] or prepare_only:
                return {"exit": int(report["blocked"]), "payload": report}
            if progress is not None:
                progress()
            if spec["kind"] == "slurm":
                job = queue.submit(home, found.root, draft, spec, public, runtimes, redo=redo)
            else:
                result = run_compiled(draft, project=found.root, plan=plan, runtimes=runtimes, force=redo, home=home,
                                      parent=found.root / ".jforge" / "runs")
        if spec["kind"] == "slurm":
            if not detach and job["status"] in {"queued", "running"}:
                job = queue.inspect(queue.locate(found.root, job["job_id"]), home=home, watch=True)
            return _job_result(job)
    except (ForgeError, OSError) as exc:
        return _message(1, "preparation.failed", str(exc) + (f" {exc.hint}" if getattr(exc, "hint", None) else ""))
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
        **_continuation(result),
    }
    if (directory / "comparison.json").is_file():
        from .references import _read
        review = _read(directory, "comparison.json")
        payload["regression"] = {"review": review["review"], "path": relative + "/comparison.json"}
    if no_install:
        payload["install"] = False
    return {"exit": code, "payload": payload}


def _preview(draft, project: Path, *, no_install: bool, home=None, profile=None, env=None, inventory=None, inputs_only=False) -> dict:
    from ..storage import ForgeHome
    from .preparation import plan_preparation

    if home is None:
        home = ForgeHome.resolve()
    planned = plan_preparation(
        draft, project=project, home=home, profile=profile, env=env,
        install=not no_install, inventory=inventory, inputs_only=inputs_only,
    )
    return {"exit": 1 if planned["blocked"] else 0, "payload": {
        "install": False if no_install else None,
        **planned,
    }}


def _resume(*, cwd, resume, no_install, home=None) -> dict:
    root = project_root(cwd)
    if root is None:
        return _message(2, "project.missing", "Resume needs the project that owns the run.")
    directory = find_run(root, resume)
    if directory is None:
        return _message(2, "evidence.missing", f"No verification run {resume!r}.")
    try:
        result = resume_run(directory, project=root, home=home)
    except VerificationError as exc:
        return _error(exc, 1 if exc.diagnostics[0].code.startswith("identity.") else _usage_code(exc.diagnostics[0].code))
    directory = Path(result["directory"])
    status = result.get("summary", {}).get("status", "failed")
    code = 130 if status in {"cancelled", "interrupted"} else 0 if status in {"passed", "reported"} else 1
    return {"exit": code, "payload": {
        "run_id": result.get("run_id"),
        "status": status,
        "accepted": False,
        "resumed": bool(result.get("resumed")),
        **({"resumed_from": result["resumed_from"]} if "resumed_from" in result else {}),
        **_continuation(result),
        "failures": failure_details(result, directory),
        "directory": directory.name,
        "install": False if no_install else None,
        "summary": result.get("summary"),
    }}


def _continuation(result):
    """Name the command that continues a cancelled record."""
    environment = result.get("environment") or {}  # A playlist has none. Its members continue separately.
    if result["summary"]["status"] != "cancelled" or environment.get("status") != "verified" or environment.get("executor"):
        return {}
    return {"error": {"type": "VerificationFailed", "message": "The run was cancelled.",
                      "hint": f"Continue with jforge run --resume {result['run_id']}."}}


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
