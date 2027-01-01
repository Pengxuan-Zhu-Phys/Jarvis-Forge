"""Persistent local queue entries using the same compiler and runner as jforge run."""

from pathlib import Path
import json

from ..storage import ForgeError, new_id, now, read_json, write_request, write_json
from .case_history import outcome
from .errors import VerificationError
from .identity import digest_matches, seal
from .playlists import album_id, compile_album, describe, select
from .preparation import _drafts
from .queue import _base, check

SCHEMA = "jforge.playback/2"
ACTIVE = {"queued", "running"}


def selection(home, selected, name, *, card=None, cases=None, plan=None, expected=None):
    found = select(home, selected, name)
    if not found:
        raise ForgeError("Select a Forge project.")
    project, source, root = found
    prefix = album_id(project, source) + "/"
    if cases and len(cases) == 1 and cases[0].startswith(prefix + "bin/") and cases[0].endswith(".yaml"):
        if card:
            raise ForgeError("Choose a record or a case selection.")
        card, cases = cases[0].removeprefix(prefix), None
    if cases and any("/" in key for key in cases):
        from .playlists import inventory
        album, rows, _ = inventory(project, source)
        by_id = {r["id"]: r for r in rows}
        if not all(key in by_id for key in cases) or len({by_id[k]["card"] for k in cases}) != 1:
            raise ForgeError("Select cases from one record or play the whole playlist.")
        card = by_id[cases[0]]["card"]
        plan = plan or by_id[cases[0]]["plan"]
        cases = [key.rsplit("/", 1)[1] for key in cases]
    draft = compile_album(root, card=card, cases=cases, plan=plan)
    if expected and expected != draft["digest"]:
        raise ForgeError("Playlist or record changed. Preview it again.", code=409)
    if draft.get("ok") is False:
        raise ForgeError(next(m["diagnostics"][0]["message"] for m in draft["members"] if "diagnostics" in m))
    if not _drafts(draft):
        raise ForgeError("The playlist is empty. Add a record before playing it.")
    check({"kind": "local"}, draft, root, False)
    return album_id(project, source), root, draft


def preview(home, selected, name, **options):
    key, root, draft = selection(home, selected, name, **options)
    return {"playlist": key, "plan_digest": draft["digest"],
            "records": [describe(root, d) for d in _drafts(draft)]}


def submit(home, selected, base, name, *, card=None, cases=None, plan=None, expected=None,
           request_id=None, fresh=False, env=None, no_install=False, profile=None):
    from ..playlist_jobs import enqueue, _state
    if request_id is not None and (not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 160):
        raise ForgeError("Use a nonempty request ID of at most 160 characters.")
    options = dict(name=name, card=card, cases=list(cases or ()), plan=plan, expected=expected,
                   fresh=fresh, env=env, no_install=no_install, profile=profile)
    if request_id:
        for path in base.glob("*-play/state.json"):
            existing = read_json(path)
            if existing.get("request_id") == request_id:
                if request(path.parent, existing)["options"] != options:
                    raise ForgeError("Request ID already used for another selection.", code=409)
                return _state(path.parent)
    key, root, draft = selection(home, selected, name, card=card, cases=cases, plan=plan, expected=expected)
    entries = []
    for item in _drafts(draft):
        record = item["source"]["name"]
        for case in item["cases"]:
            for v in case["variants"]:
                entries.append({"id": f"{key}/{record}/{case['id']}", "record_id": record,
                                "instance_id": str(len(entries) + 1), "variant": v["key"],
                                "card": item["source"]["path"], "plan": item["selection"]["plan"],
                                "case_id": case["id"], "title": case["title"], "target": v["target"],
                                "status": "queued", "project": key.split("/")[0], "kind": "record"})
    job = new_id("play", root=base)
    folder = base / job
    spec = seal({"schema": SCHEMA, "root": str(root), "options": options, "draft": draft})
    initial = {"schema": SCHEMA, "id": job, "job_id": job, "label": draft["source"]["name"],
               "status": "queued", "submitted_at": now(), "playlist": key, "request_id": request_id,
               "plan_digest": draft["digest"], "request_digest": spec["digest"], "cases": entries,
               "records": [{"record_id": d["source"]["name"], "plan": d["selection"]["plan"],
                            "revision": d["source"]["revision"], "digest": d["digest"], "status": "queued"}
                           for d in _drafts(draft)]}
    write_request(folder, spec)
    return enqueue(home, folder, initial, lambda: save(folder, initial))


def request(directory, state):
    spec = read_json(directory / "request.json")
    if (not digest_matches(spec) or spec["digest"] != state["request_digest"]
            or spec["draft"]["digest"] != state["plan_digest"] or not digest_matches(spec["draft"])):
        raise ForgeError("The playback request has changed.", code=409)
    return spec


def progress(state):
    cases = state["cases"]
    state["progress"] = {
        "total": len(cases), "completed": sum(c["status"] not in ACTIVE | {"not_run", "cancelled"} for c in cases),
        "failed": sum(c["status"] in {"failed", "blocked"} for c in cases),
        "active": [c["instance_id"] for c in cases if c["status"] == "running"],
        "records": len(state["records"]),
        "finished_records": sum(r["status"] not in ACTIVE | {"not_run", "cancelled"} for r in state["records"]),
    }
    return state


def save(directory, state):
    path = directory / "state.json"
    before = read_json(path) if path.exists() else {}
    prior = {c["instance_id"]: c["status"] for c in before.get("cases", [])}
    seq = before.get("revision", 0)
    state["updated_at"] = now()
    events = []
    for item in state["cases"]:
        if prior.get(item["instance_id"]) != item["status"]:
            seq += 1
            events.append({"seq": seq, "event_type": "case_" + item["status"],
                           "job_id": state["id"], "instance_id": item["instance_id"],
                           "status": item["status"], "time": state["updated_at"]})
    state["revision"] = seq
    with (directory / "events.jsonl").open("ab") as stream:
        # A previous writer may have stopped between the append and the atomic snapshot.
        stream.truncate(before.get("event_offset", 0))
        stream.seek(0, 2)
        for event in events:
            stream.write((json.dumps(event) + "\n").encode())
        state["event_offset"] = stream.tell()
    write_json(path, progress(state))


def finish(directory, state, status, reason=None):
    for item in [*state["records"], *state["cases"]]:
        if item["status"] in ACTIVE:
            item.update(status=status if status in {"cancelled", "interrupted"} else "not_run", reason=reason)
    state.update(status=status, finished_at=now(), reason=reason)
    save(directory, state)


class Cancellation:
    def __init__(self, directory):
        self.path = directory / "cancel"

    def is_set(self):
        return self.path.exists()


def run(home, directory, state):
    from .. import process_groups
    from .managed import provision
    from .run import run_compiled

    spec = request(directory, state)
    root, draft, options = Path(spec["root"]), spec["draft"], spec["options"]
    _base(root)
    cancel = Cancellation(directory)
    records = {r["record_id"]: r for r in state["records"]}

    def notify(card, run_id, path, result):
        if "members" in card:
            state["run_id"] = run_id
        else:
            name = card["source"]["name"]
            if "members" not in draft:
                state["run_id"] = run_id
            record = records[name]
            record.update(run_id=run_id, status=result["summary"]["status"] if result else "running")
            results = {(c["case"], c["variant"]): c for c in result["cases"]} if result else {}
            for c in state["cases"]:
                if c["record_id"] != name:
                    continue
                c.update(run_id=run_id, status="running")
                if result:
                    row = results[c["case_id"], c["variant"]]
                    status = outcome(row)
                    c.update(status=status, attempt=row["origin"]["attempt"],
                             result_digest=result["digest"], reused=bool(row["origin"].get("reused")),
                             reason=row.get("error", {}).get("message"))
        save(directory, state)

    # The root manifest can change while queued. Only the frozen members matter.
    for card in _drafts(draft):
        latest = compile_album(root, card=card["source"]["path"], cases=card["selection"]["cases"] if card["selection"].get("partial") else None,
                               plan=card["selection"]["plan"])
        if latest["digest"] != card["digest"]:
            raise ForgeError(f"Queued record changed: {card['source']['name']}. Preview a new run.")
    if cancel.is_set():
        return finish(directory, state, "cancelled")
    with provision(draft, root, home=home, profile=options["profile"], env=options["env"],
                   install=not options["no_install"]) as (report, runtimes):
        if report["blocked"]:
            reasons = [s for row in report["records"] for s in row["reasons"]]
            raise ForgeError(" ".join(reasons) or "Required software is unavailable.")
        result = run_compiled(draft, project=root, parent=root / ".jforge/runs", plan=options["plan"],
                              runtimes=runtimes, home=home, cancel=cancel, force=options["fresh"], notify=notify)
    process_groups.check()
    for member in result.get("members", []):
        if member.get("diagnostics"):
            records[member["name"]].update(status=member["status"], reason=member["diagnostics"][0]["message"])
    status = "cancelled" if cancel.is_set() else result["summary"]["status"]
    finish(directory, state, status)


def live(directory, state):
    """Read events for the active record. Count target instances, never internal nodes."""
    if state.get("schema") != SCHEMA or state["status"] != "running":
        return state
    from .sessions import find_run
    for record in state["records"]:
        if record["status"] != "running":
            continue
        try:
            path = find_run(Path(request(directory, state)["root"]), record["run_id"])
            if not path or (path / "events.jsonl").is_symlink():
                continue
            latest = {}
            with (path / "events.jsonl").open(encoding="utf8") as stream:
                for line in stream:
                    if line.endswith("\n"):
                        event = json.loads(line)
                        latest[event["instance"]] = event
        except (OSError, VerificationError, ValueError, KeyError):
            continue
        for row in state["cases"]:
            if row.get("run_id") == record["run_id"]:
                event = latest.get(row["target"], {})
                row["status"] = {"succeeded": "executed"}.get(event.get("status"), event.get("status", "running"))
                row["attempt"] = event.get("attempt", 0)
    return progress(state)
