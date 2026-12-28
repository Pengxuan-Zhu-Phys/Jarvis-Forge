"""Read verification runs stored under a project's ``.jforge`` directory.

Listing and showing never create that directory. Suite history stays in the
Forge home and is not mixed into a project that has no playlist.
"""

from __future__ import annotations

from pathlib import Path

from .checkpoint import checked_file
from .evidence import read_result
from .errors import Diagnostic, Location, VerificationError
from .identity import strict_loads
from .project import _walk


def list_runs(cwd) -> list[dict]:
    root = project_root(cwd)
    if root is None:
        return []
    base = root / ".jforge" / "runs"
    if not base.is_dir() or base.is_symlink() or base.parent.is_symlink():
        return []
    rows = []
    for path in _dirs(base):
        rows.extend(_describe(path))
        children = path / "children"
        if children.is_dir() and not children.is_symlink():
            for child in _dirs(children):
                rows.extend(_describe(child, parent=path.name))
    return rows


def find_run(cwd, identifier: str) -> Path | None:
    root = project_root(cwd)
    if root is None or not identifier or "/" in identifier or "\\" in identifier:
        return None
    base = root / ".jforge" / "runs"
    if not base.is_dir() or base.is_symlink() or base.parent.is_symlink():
        return None
    hits = []
    for path in _dirs(base):
        choices = [path]
        children = path / "children"
        if children.is_dir() and not children.is_symlink():
            choices.extend(_dirs(children))
        for candidate in choices:
            if candidate.name == identifier or _run_id(candidate) == identifier:
                hits.append(candidate)
    if len(hits) > 1:
        raise VerificationError([Diagnostic("evidence.ambiguous",
            "More than one run matches. Use the full run id.", Location(identifier, 1, 1))])
    return hits[0] if hits else None


def show_run(cwd, identifier: str, step: str | None = None) -> dict | None:
    path = find_run(cwd, identifier)
    if path is None:
        return None
    described = _describe(path)
    if not described:
        return None
    body = described[0]
    if invocation := _json(path / "invocation.json"):
        body["invocation"] = invocation
    if (path / "completion.json").is_file():
        body["failures"] = failure_details(read_result(path), path)
    if step is None:
        return body
    log = _step_log(path, step, "stdout")
    if log is None:
        raise VerificationError([Diagnostic(
            "evidence.missing", f"No step {step!r} in this run.", Location(step, 1, 1),
        )])
    body["step"] = {"id": step, "stdout": log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""}
    return body


def log_text(cwd, identifier: str, step: str, stream: str) -> str | None:
    """Return the log text, or None when ``identifier`` is not a verification run."""
    path = find_run(cwd, identifier)
    if path is None:
        return None
    if stream not in {"stdout", "stderr"}:
        raise VerificationError([Diagnostic(
            "usage.invalid", "Stream must be stdout or stderr.", Location(stream, 1, 1),
        )])
    log = _step_log(path, step, stream)
    if log is None or not log.is_file():
        raise VerificationError([Diagnostic(
            "evidence.missing", f"Log {stream!r} for {step!r} is not in this run.", Location(step, 1, 1),
        )])
    return log.read_text(encoding="utf-8", errors="replace")


def project_root(cwd) -> Path | None:
    path = Path(cwd).absolute()
    if (path / ".jforge" / "runs").is_dir():
        return path
    owner = _walk(path)
    return owner[0] if owner and owner[1] == "forge" else None


def _dirs(path: Path) -> list[Path]:
    return sorted((item for item in path.iterdir() if item.is_dir() and not item.is_symlink()),
                  key=lambda p: (len(p.name.split("-")[0]), p.name))


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _describe(path: Path, parent: str | None = None) -> list[dict]:
    result = _json(path / "result.json")
    plan = _json(path / "plan.json")
    meta = _json(path / "metadata.json") or {}
    if result is None and plan is None and not meta:
        return []
    context = _mapping((result or {}).get("context"))
    playlist = _mapping((result or {}).get("playlist"))
    summary = _mapping((result or {}).get("summary"))
    selection = _mapping((plan or {}).get("selection"))
    complete = (path / "completion.json").is_file()
    body = {
        "run_id": (result or meta).get("run_id") or meta.get("run_id") or "",
        "directory": path.name,
        "status": summary.get("status") if complete else "incomplete",
        "record": context.get("record") or playlist.get("name") or meta.get("record") or "",
        "revision": context.get("revision") or playlist.get("revision") or meta.get("revision") or "",
        "plan": meta.get("plan") or selection.get("plan") or context.get("plan", (result or {}).get("plan")),
        "record_path": meta.get("record_path") or _mapping((plan or {}).get("record")).get("path"),
        **({"batch": selection["batch"]} if selection.get("batch") else {}),
        "diagnostic": bool(selection.get("partial") if selection else context.get("diagnostic")),
        "subject": (result or {}).get("subject") or {},
        "accepted": False,
        "summary": summary,
    }
    if parent:
        body["parent"] = parent
    if result and isinstance(result.get("members"), list):
        body["members"] = [
            {"card": item.get("card"), "run_id": item.get("run_id"), "status": item.get("status")}
            for item in result["members"] if isinstance(item, dict)
        ]
    return [body]


def failure_details(result, path):
    rows = []
    for member in result.get("members", []):
        if member.get("result") and member["status"] not in {"passed", "reported"}:
            child = checked_file(path, member["result"]).parent
            rows.extend({"card": member["card"], **item} for item in failure_details(read_result(child), child))
        rows.extend({"card": member["card"], **item} for item in member.get("diagnostics", []))
    for case in result.get("cases", []):
        if case.get("error"):
            detail = {"case": case["case"], "variant": case["variant"], **case["error"]}
            failures = [a for a in case["assertions"] if not a["passed"]]
            if failures:
                rows.extend({**detail, **assertion} for assertion in failures)
            else:
                rows.append(detail)
    return rows


def _log_path(path, name):
    try:
        return checked_file(path, name)
    except (OSError, ValueError):
        return None


def _step_log(path: Path, step: str, stream: str) -> Path | None:
    complete = (path / "completion.json").is_file()
    result = read_result(path) if complete else {}
    plan = _json(path / "plan.json")
    if isinstance(plan, dict):
        for module in plan.get("modules") or []:
            if isinstance(module, dict) and step in (module.get("instance"), module.get("directory")):
                parent = Path(module["directory"]).parent
                events = _log_path(path, "events.jsonl")
                attempt = 1
                if events:
                    for line in events.read_text(encoding="utf-8").splitlines():
                        try:
                            event = strict_loads(line)
                        except ValueError:
                            continue
                        if (isinstance(event, dict) and event.get("instance") == module["instance"]
                                and type(event.get("attempt")) is int and event["attempt"] > 0):
                            attempt = event["attempt"]
                return _log_path(path, f"{parent}/{attempt:04d}-attempt/{stream}.log")
    if isinstance(result, dict):
        for member in result.get("members") or []:
            if step == member.get("name") and isinstance(member.get("result"), str):
                name = Path(member["result"]).parent / "events.jsonl"
                return _log_path(path, name.as_posix()) if stream == "stdout" else None
    return None


def _run_id(path: Path) -> str:
    for name in ("metadata.json", "result.json"):
        document = _json(path / name)
        if isinstance(document, dict) and isinstance(document.get("run_id"), str):
            return document["run_id"]
    return ""


def _json(path: Path):
    if not path.is_file() or path.is_symlink():
        return None
    try:
        doc = strict_loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError, RecursionError):
        return None
