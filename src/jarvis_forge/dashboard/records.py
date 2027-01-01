"""Read-only projection of frozen Forge runs for the existing report reader."""

from html import escape
import json
from pathlib import Path

from .. import playlist_jobs as jobs, test_report_api as api
from ..storage import ForgeError, read_json
from ..test_report_runtime import count
from ..verification import playback
from ..verification.checkpoint import checked_file
from ..verification.errors import VerificationError
from ..verification.evidence import read_result
from ..verification.preparation import _drafts
from ..verification.sessions import find_run

MAX_BYTES = 2 * 1024 * 1024


def _row(case, job=None):
    status = case.get("status", "queued")
    state = {"cancelled": "interrupted", "executed": "running"}.get(status,
            status if status in {"running", "queued", "not_run", "interrupted"} else "finished")
    native = f"{case['record_id']}/{case['case_id']}[{case['variant']}]"
    return {**case, "adapter": "forge", "native_id": native, "variant_key": case["variant"],
            "file": case["card"], "component": case["record_id"], "metadata_status": "declared",
            "definition_id": case["id"], "project_id": case["project"], "target_id": case["record_id"],
            "step_id": case["id"], "job_id": job, "state": state,
            "outcome": status if status in ("passed", "failed") else "error" if status == "blocked" else None,
            "purpose": case["title"], "scenario": {"action": case.get("target"), "inputs": case["variant"],
            "preconditions": case.get("plan")}, "attempt": case.get("attempt") or 1,
            "execution_mode": "reused" if case.get("reused") else "executed",
            "report_status": "provisional" if state in ("queued", "running") else "ready"}


def inventory(album):
    return {"id": "forge-" + api.key([album["id"], album["plan_digest"]]), "source": "jarvis.forge.yaml",
            "status": "failed" if album.get("problem") else "completed", "freshness": "current",
            "environment": " · ".join(r["plan"] for r in album["records"] if r["available"])}


def editor_catalog(data, home, selected):
    """The legacy entry picker edits whole cards. Discovery keeps the case rows."""
    from ..verification import playlists
    albums = [a for a in data["playlists"] if a.get("kind") == "forge"]
    if not albums:
        return data
    members = {key for album in albums for key in album["members"]}
    choices = [row for row in data["cases"] if row["id"] not in members]
    edited = {}
    for album in albums:
        key = album["id"]
        project, source, root = playlists.select(home, selected, key)
        if selected.get("standalone") and (root / "report.yaml").is_file():
            from ..verification.plot_report import project_style
            try:
                style = project_style(root)
                if style.get("records"):
                    data = dict(data, projects=[dict(p, title=style["title"]) if p["id"] == project["id"] else p
                                                for p in data["projects"]])
            except ForgeError as exc:
                data = dict(data, messages=[*data["messages"], str(exc)])
        cards = {r["card"]: r for r in album["records"]}
        ids = [f"{key}/{card}" for card in cards]
        edited[key] = dict(album, members=ids, entries=[{"case": path} for path in ids])
        folder = root / "bin"
        if not folder.is_symlink():
            for path in sorted(folder.glob("*.yaml")):
                card = "bin/" + path.name
                if card not in cards and playlists.CARD.fullmatch(card) and not path.is_symlink() and path.is_file():
                    cards[card] = {}
        for card, item in cards.items():
            choices.append({"id": f"{key}/{card}", "kind": "record", "card": card,
                            "project": project["id"], "source": source["id"], "shelf": project["shelf"],
                            "title": item.get("record_id") or card, "subjects": [], "profiles": []})
    return dict(data, cases=choices, playlists=[edited.get(a["id"], a) for a in data["playlists"]])


def inventory_page(data, name, query):
    for album in data["playlists"]:
        if album.get("kind") != "forge" or inventory(album)["id"] != name:
            continue
        members = set(album["members"])
        def instances():
            index = 0
            for entry in data["cases"]:
                if entry["id"] in members:
                    for variant in entry["variants"]:
                        index += 1
                        yield _row(dict(entry, case_id=entry["id"].split("/")[-1], variant=variant,
                                        instance_id=str(index)))
        return api.page(instances(), name, query)
    raise ForgeError("The playlist changed. Refresh the inventory.", code=409)


def details(directory, job, instance):
    case = next((c for c in job["cases"] if c["instance_id"] == instance), None)
    if not case:
        raise ForgeError("Unknown case instance.", code=404)
    row = _row(case, job["id"])
    spec = playback.request(directory, job)
    draft = next(d for d in _drafts(spec["draft"]) if d["source"]["name"] == case["record_id"])
    variant = next(v for c in draft["cases"] if c["id"] == case["case_id"]
                   for v in c["variants"] if v["key"] == case["variant"])
    paths = set(variant["instances"].values())
    modules = [{"path": node["path"], "type": node["capability"],
                "ports": [{k: v for k, v in port.items() if k in {"port", "origin", "ref"}}
                          for port in node["inputs"]]} for node in draft["nodes"] if node["path"] in paths]
    result = {"instance": row, "modules": modules, "assets": []}
    if not row.get("run_id") or row["report_status"] != "ready":
        return result, None
    try:
        root = find_run(Path(spec["root"]), row["run_id"])
        if not root or root.is_symlink():
            raise ValueError("No run directory.")
        body = read_result(root)
        plan = read_json(checked_file(root, "plan.json"))
        if (body["run_id"] != row["run_id"] or plan["draft"]["digest"] != draft["digest"]
                or body["digest"] != case.get("result_digest")):
            raise ValueError("Different evidence.")
        observed = next(c for c in body["cases"] if (c["case"], c["variant"]) ==
                        (case["case_id"], case["variant"]))
        result.update(observed=observed, digest=body["digest"], context=body["context"])
        for module in plan["modules"]:
            if module["instance"] not in paths:
                continue
            prefix = str(Path(module["directory"]).parent) + "/"
            for name in body["artifacts"]:
                if not name.startswith(prefix):
                    continue
                parts = name[len(prefix):].split("/", 1)
                if len(parts) != 2 or not (parts[1] in ("stdout.log", "stderr.log") or
                                          parts[1].startswith("work/") and Path(name).suffix in
                                          {".txt", ".csv", ".json", ".log", ".png", ".jpg", ".pdf"}):
                    continue
                size = checked_file(root, name).stat().st_size
                result["assets"].append({"path": name, "module": module["instance"], "file": parts[1],
                                         "attempt": int(parts[0].split("-")[0]), "bytes": size})
    except (OSError, KeyError, TypeError, ValueError, StopIteration, VerificationError) as exc:
        raise ForgeError("Run evidence is missing or has changed.", code=410) from exc
    return result, root


def attachment(report, root, index):
    if root is None or not index.isdecimal() or len(index) > 9 or int(index) >= len(report["assets"]):
        raise ForgeError("Unknown case attachment.", code=404)
    item = report["assets"][int(index)]
    if item["bytes"] > MAX_BYTES:
        raise ForgeError("Attachment exceeds the browser limit.", code=413)
    return checked_file(root, item["path"])


def html(report):
    row = report["instance"]
    out = ['<!doctype html><html lang="en"><meta charset="utf-8"><title>Verification report</title>',
           '<style>body{font:16px/1.6 system-ui;max-width:64rem;padding:3%;margin:auto;color:#172542;background:#fff}'
           'pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f1f6fc;padding:1rem;border-radius:8px}'
           'h2{color:#245895}p{overflow-wrap:anywhere}</style>',
           f"<h1>{escape(row['title'])}</h1><p>{escape(row['native_id'])} · {escape(row['status'])}</p>"]
    for title, value in [("Execution", row), ("Observations and evidence", report.get("observed")),
                         ("Modules and input sources", report["modules"])]:
        if value:
            out.append(f"<h2>{title}</h2><pre>{escape(json.dumps(value, ensure_ascii=False, indent=2))}</pre>")
    for i, item in enumerate(report["assets"]):
        label = escape(f"{item['module']} · {item['attempt']} · {item['file']}")
        out.append(f'<p><a href="attachments/{i}">{label}</a> ({item["bytes"]} bytes)</p>')
    return "".join(out).encode()


def _log(report, root, query):
    if set(query) - {"attempt", "offset", "limit", "stream"}:
        raise ForgeError("Unknown log option.")
    stream = query.get("stream", ["stdout"])[0]
    if stream not in {"stdout", "stderr", "logging", "traceback"}:
        raise ForgeError("Unknown log stream.")
    offset = api._number(query, "offset", 0)
    limit = api._number(query, "limit", 65536, 262144)
    attempt = api._number(query, "attempt", report["instance"]["attempt"])
    if not 1 <= attempt <= report["instance"]["attempt"] or offset > MAX_BYTES:
        raise ForgeError("Invalid attempt or offset.", code=416)
    data = bytearray()
    for item in report["assets"]:
        if item["file"] == stream + ".log" and item["attempt"] == attempt and item["bytes"]:
            data.extend(f"\n[{item['module']}]\n".encode())
            with checked_file(root, item["path"]).open("rb") as src:
                data.extend(src.read(max(0, MAX_BYTES + 1 - len(data))))
        if len(data) > MAX_BYTES:
            break
    end = min(len(data), offset + limit, MAX_BYTES)
    if offset > end:
        raise ForgeError("Log offset is outside the available range.", code=416)
    while end < len(data) and end > offset and data[end] & 0xc0 == 0x80:
        end -= 1
    if end <= offset < len(data):
        raise ForgeError("Choose a larger log page.", code=416)
    return {"api_version": 1, "text": data[offset:end].decode(errors="replace"), "scope": "step",
            "next_offset": end, "available": root is not None, "truncated": len(data) > MAX_BYTES,
            "eof": end >= min(len(data), MAX_BYTES) and report["instance"]["report_status"] == "ready"}


def _events(directory, job, query):
    from ..test_report_runtime import event_records
    revision = job["request_digest"]
    offset = seq = 0
    if query.get("after", [""])[0]:
        last = api.decode_cursor(query["after"][0])
        offset, seq = last.get("offset"), last.get("seq")
        if (last.get("revision") != revision or last.get("job") != job["id"]
                or type(offset) is not int or not 0 <= offset <= job["event_offset"]
                or type(seq) is not int or not 0 <= seq <= job["revision"]):
            raise ForgeError("Invalid event cursor.", code=409)
    limit = api._number(query, "limit", 100, 500)
    events = []
    for event, end in event_records(directory, offset):
        if end > job["event_offset"]:
            break
        if event["seq"] != seq + 1:
            raise ForgeError("The event cursor is stale.", code=409)
        seq += 1
        events.append(event)
        offset = end
        if len(events) == limit:
            break
    cursor = api.cursor({"job": job["id"], "revision": revision, "offset": offset, "seq": seq})
    return {"api_version": 1, "items": events, "next_cursor": cursor}


def read(home, selected, job_id, tail, query):
    if tail == ["test-cases"]:
        from .. import case_index
        source = jobs._directory(home, selected, job_id) / "state.json"
        # Only finished jobs have a stable case table. The first read builds a disposable index.
        if (source.parent / "pages.json").exists() or read_json(source)["status"] not in playback.ACTIVE:
            def load():
                job = read_json(source)
                if job.get("schema") != playback.SCHEMA or job["status"] in playback.ACTIVE:
                    raise ForgeError("Expected a finished record job.", code=409)
                return ([_row(case, job_id) for case in job["cases"]],
                        api.key([job_id, job["request_digest"]]), True)
            return case_index.page(source, query, load)
    job = jobs.get(home, selected, job_id)
    if job.get("schema") != playback.SCHEMA:
        raise ForgeError("This archive uses the original job API.", code=409)
    rows = [_row(case, job_id) for case in job["cases"]] if tail and tail[0] in {"test-cases", "progress", "log"} else []
    revision = api.key([job_id, job["request_digest"]])
    if not tail:
        return {"job": job}
    if tail == ["events"]:
        return _events(jobs._directory(home, selected, job_id), job, query)
    if tail == ["progress"]:
        return {"api_version": 1, "job_id": job_id, "status": job["status"], "collection_status": "completed",
                "summaries": [{**count(rows), "adapter": "forge", "progress": "case_events"}],
                "current_test": next((row for row in rows if row["state"] == "running"), None),
                "steps": [], "progress": job["progress"], "revision": job.get("revision", 0),
                "updated_at": job.get("updated_at", job["submitted_at"])}
    if tail == ["test-cases"]:
        return api.page(rows, revision, query)
    if tail == ["artifacts"]:
        return {"artifacts": []}
    if tail == ["log"]:
        case = query.get("case", [""])[0]
        tail = ["test-cases", next((r["instance_id"] for r in rows if r["id"] == case), ""), "log"]
        query = {}
    if len(tail) in (2, 3) and tail[0] == "test-cases":
        directory = jobs._directory(home, selected, job_id)
        if len(tail) == 2:
            row = next((r for r in rows if r["instance_id"] == tail[1]), None)
            if not row:
                raise ForgeError("Unknown test.", code=404)
            return {"api_version": 1, "test_case": row}
        report, root = details(directory, job, tail[1])
        if tail[2] == "log":
            return _log(report, root, query)
        if tail[2] == "report":
            row = report["instance"]
            base = f"/api/jobs/{job_id}/test-cases/{tail[1]}"
            return {"api_version": 1, "report": {**report, "status": row["report_status"],
                    "html_href": base + "/report.html" if row["report_status"] == "ready" else None,
                    "json_href": base + "/report"}}
    raise ForgeError("Unknown record endpoint.", code=404)


def _report_view(home, selected, job_id, run_id=None):
    """Bind a report to the selected playback job and its exact archived evidence."""
    from ..verification import library, playlists
    directory = jobs._directory(home, selected, job_id)
    job = read_json(directory / "state.json")
    if (job.get("schema") != playback.SCHEMA or job["id"] != job_id or
            job["status"] in playback.ACTIVE or not job.get("run_id")):
        raise ForgeError("Choose a finished record or playlist run.", code=409)
    spec = playback.request(directory, job)
    found = playlists.select(home, selected, job["playlist"])
    if not found or str(found[2]) != spec["root"]:
        raise ForgeError("The project location changed. Use the original library.", code=409)
    root = found[2]
    if run_id is not None:
        # Check the requested child independently. A damaged sibling must not
        # make the remaining records unreadable or trigger a latest-run fallback.
        matches = [r for r in job["records"] if r.get("run_id") == run_id]
        if len(matches) != 1:
            raise ForgeError("This record does not belong to the playback job.", code=404)
        record = matches[0]
        cases = [c for c in job["cases"] if c["record_id"] == record["record_id"]]
        view = library.report(root, run_id)
        if ("members" in view or view["run_id"] != run_id or not cases
                or view["context"]["record"] != record["record_id"]
                or view["context"]["plan"] != record["plan"]
                or [(c["case"], c["variant"]) for c in view["cases"]] !=
                   [(c["case_id"], c["variant"]) for c in cases]
                or any(c.get("run_id") != run_id or c.get("result_digest") != view["source_digest"] for c in cases)):
            raise ForgeError("The selected record does not match the archived run.", code=409)
        return root, view
    view = library.report(root, job["run_id"])
    expected = [(r["record_id"], r.get("run_id")) for r in job["records"]]
    actual = ([(m.get("name"), m.get("run_id")) for m in view["members"]] if "members" in view
              else [(view["context"]["record"], view["run_id"])])
    if actual != expected or view["run_id"] != job["run_id"]:
        raise ForgeError("The archived run does not match the playback job.", code=409)
    digests = ({m["run_id"]: m["result_digest"] for m in view["members"] if "run_id" in m}
               if "members" in view else {view["run_id"]: view["source_digest"]})
    for case in job["cases"]:
        if case.get("run_id") and (not case.get("result_digest")
                                   or digests.get(case["run_id"]) != case["result_digest"]):
            raise ForgeError("The recorded case belongs to different evidence.", code=409)
    return root, view


def _archive(home, selected, run_id):
    """Resolve CLI evidence only in a current library member. Never accept a client path."""
    from ..verification import library, playlists
    if not isinstance(run_id, str) or len(run_id) != 32 or any(c not in "0123456789abcdef" for c in run_id):
        raise ForgeError("Invalid archived run ID.", code=404)
    roots = set()
    for project, source in playlists.sources(home, selected):
        if project["available"]:
            root = playlists.root_for(project, source)
            path = find_run(root, run_id)
            if path and (path / "plan.json").is_file():
                cards = playlists._document(root / playlists.MANIFEST).data["records"]
                plan = read_json(checked_file(path, "plan.json"))
                if plan["record"]["path"] in {card["card"] for card in cards}:
                    roots.add(root)
    if len(roots) != 1:
        raise ForgeError("Unknown or ambiguous archive.", code=404)
    root = roots.pop()
    view = library.report(root, run_id)
    if view["run_id"] != run_id or "members" in view:
        raise ForgeError("Select an archived record.", code=409)
    return root, view


def export_pdf(home, selected, job_id, body):
    """The client can select a member, never a filesystem path or renderer."""
    from ..verification import plot_report
    if (type(body.get("api_version")) is not int or body["api_version"] != 2
            or set(body) - {"api_version", "record_run_id"}
            or ("record_run_id" in body and (not isinstance(body["record_run_id"], str) or not body["record_run_id"]))):
        raise ForgeError("Use record API version 2 and an optional record run ID.", code=409)
    run = body.get("record_run_id")
    root, view = _archive(home, selected, run) if job_id is None else _report_view(home, selected, job_id, run)
    receipt = plot_report.export(root, view, render=True)
    return checked_file(Path(receipt["directory"]), "pdf/JarvisPLOT-Flow-Print.pdf")


def dispatch(service, selected, method, path, query, body):
    from ..playlist_library import _fields, _text
    from ..verification import playlists
    home = service.home
    parts = path.split("/")
    if parts[:3] == ["", "api", "v2"]:
        action = parts[3:]
        if method != "GET":
            if type(body.get("api_version")) is not int or body["api_version"] != 2:
                raise ForgeError("Request the supported record API version before writing.", code=409)
            body = {k: v for k, v in body.items() if k != "api_version"}
        if method == "GET" and action == ["capabilities"]:
            return {"api_version": 2, "features": ["records", "preview", "edit", "jobs", "reports", "pdf", "record_reports"]}
        if method == "GET" and action == ["playlists"]:
            items = [i for i in service.catalog(selected)["playlists"] if i.get("kind") == "forge"]
            return {"api_version": 2, "playlists": items}
        if method == "POST" and action in (["preview"], ["jobs"]):
            submit = action == ["jobs"]
            _fields(body, "Playback", ["playlist"] + (["request_id", "digest"] if submit else []),
                    ["plan", "card", "cases"] + (["fresh", "no_install"] if submit else []))
            options = {k: _text(body[k], k) for k in ("card", "plan") if k in body}
            if "cases" in body:
                from ..playlist_library import _strings
                options["cases"] = _strings(body["cases"], "cases", nonempty=True)
            name = _text(body["playlist"], "playlist")
            if not submit:
                return {"api_version": 2, **playback.preview(home, selected, name, **options)}
            if not playlists.select(home, selected, name):
                raise ForgeError("The playlist does not use the record API.", code=409)
            for key in ("fresh", "no_install"):
                if key in body:
                    if type(body[key]) is not bool:
                        raise ForgeError(f"{key} must be a boolean.")
                    options[key] = body[key]
            job = jobs.submit(home, selected, name=name, expected=_text(body["digest"], "digest"),
                              request_id=_text(body["request_id"], "request_id"), **options)
            return {"api_version": 2, "job": job}
        if method == "PUT" and action == ["playlists"]:
            _fields(body, "Edit", ["playlist", "op", "card", "digest"], ["plan"])
            found = playlists.select(home, selected, _text(body["playlist"], "playlist"))
            if not found:
                raise ForgeError("Only a Forge playlist may be edited here.", code=409)
            if "plan" in body:
                _text(body["plan"], "plan")
            value = playlists.edit(found[2], body["op"], body["card"], plan=body.get("plan"),
                                   expected=_text(body["digest"], "digest"))
            service.invalidate()
            return {"api_version": 2, "digest": value}
        if method == "GET" and action == ["jobs"]:
            return {"api_version": 2, "jobs": [j for j in jobs.list_jobs(home, selected)
                                               if j.get("schema") == playback.SCHEMA]}
        if method == "GET" and len(action) == 3 and action[0] == "archives" and action[2] == "report":
            from ..verification import plot_report
            root, view = _archive(home, selected, action[1])
            return {"api_version": 2, "report": plot_report.record_reading(root, view)}
        if len(action) >= 2 and action[0] == "jobs" and action[1].endswith("-play"):
            if method == "GET" and len(action) == 5 and action[2] == "records" and action[4] == "report":
                from ..verification import plot_report
                root, view = _report_view(home, selected, action[1], action[3])
                return {"api_version": 2, "report": plot_report.record_reading(root, view)}
            if method == "GET":
                return {**read(home, selected, action[1], action[2:], query), "api_version": 2}
            if method == "POST" and action[2:] == ["cancel"] and not body:
                return {"api_version": 2, "job": jobs.cancel(home, selected, action[1])}
        raise ForgeError("Unsupported record API operation.", code=404)
    if (method == "GET" and parts[:3] == ["", "api", "jobs"] and len(parts) >= 5
            and parts[3].endswith("-play")):
        return read(home, selected, parts[3], parts[4:], query)
    if path == "/api/capabilities" and method == "GET":
        caps = api.capabilities(home, selected)
        caps["record_api"] = 2
        if not any(s["kind"] == "forge" for p in selected.get("projects", []) for s in p["sources"]):
            return caps
        for item in service.catalog(selected)["playlists"]:
            if item.get("kind") == "forge":
                caps["inventories"][item["id"]] = inventory(item)
        return caps
    if parts[:3] == ["", "api", "test-discoveries"]:
        if method == "POST" and body.get("playlist") and playlists.select(home, selected, body["playlist"]):
            service.invalidate()
            item = next((i for i in service.catalog(selected)["playlists"] if i["id"] == body["playlist"]), None)
            if not item:
                raise ForgeError("Unknown record inventory.", code=404)
            return {"api_version": 1, "discovery": inventory(item)}
        if method == "GET" and len(parts) >= 4 and parts[3].startswith("forge-"):
            data = service.catalog(selected)
            if parts[4:] == ["test-cases"]:
                return inventory_page(data, parts[3], query)
            for item in data["playlists"]:
                if item.get("kind") == "forge" and inventory(item)["id"] == parts[3]:
                    return {"api_version": 1, "discovery": inventory(item)}
            raise ForgeError("The inventory has changed.", code=409)
    return None
