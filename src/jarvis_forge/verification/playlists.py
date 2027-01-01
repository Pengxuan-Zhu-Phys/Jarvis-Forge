"""Resolve local albums without consulting the runtime environment."""

from __future__ import annotations

from pathlib import Path
import re

import yaml

from ..builds import file_lock
from ..storage import ForgeError, digest, read_json, write_json, write_text
from .errors import Diagnostics, VerificationError
from .identity import digest_bytes
from .layout import reserve
from .planning import compile_target
from .project import _walk
from .schemaio import validate_document
from .yamlutil import load_yaml, load_yaml_bytes

MANIFEST = "jarvis.forge.yaml"
CARD = re.compile(r"bin/[A-Za-z][A-Za-z0-9_-]*\.yaml")


def current():
    match = _walk(Path.cwd())
    return match[0] if match and match[1] == "forge" else None


def _document(path):
    if path.is_symlink():
        raise ForgeError(f"Use a regular playlist file: {path}")
    try:
        doc = load_yaml(path)
        checks = Diagnostics()
        if not validate_document(doc, "playlist", checks):
            checks.raise_if_any()
        return doc
    except VerificationError as exc:
        raise ForgeError(str(exc)) from exc


def standalone(root):
    path = root.resolve() / MANIFEST
    doc = _document(path).data
    project = {"id": doc["name"], "title": doc["title"], "root": str(path.parent),
               "shelf": "records", "sources": [{"kind": "forge", "id": "records", "path": MANIFEST}]}
    return {"id": doc["name"], "title": doc["title"], "path": str(path), "standalone": True,
            "projects": [project], "shelves": [{"id": "records", "title": "Verification"}]}


def state_root(home, selected, create):
    """Two checkouts with the same title must not share queued jobs."""
    base = home.root / "playback"
    path = selected["path"]
    def lookup():
        for item in base.glob("*-project/metadata.json"):
            if not item.is_symlink() and not item.parent.is_symlink() and read_json(item).get("manifest") == path:
                return item.parent
        return None
    found = lookup()
    if found or not create:
        return found or base / "unbound"
    with file_lock(base / "register.lock", blocking=True):
        if found := lookup():
            return found
        folder = reserve(base, "project")
        write_json(folder / "metadata.json", {"manifest": path})
        return folder


def sources(home, selected):
    from ..playlist_library import projects
    for project in projects(home, selected):
        for source in project["sources"]:
            if source["kind"] == "forge":
                yield project, source


def album_id(project, source):
    return project["id"] + "/" + source["id"]


def root_for(project, source):
    if not project["available"]:
        raise ForgeError(f"Register a checkout for {project['id']}.")
    root = Path(project["root"]).resolve()
    path = root / source["path"]
    if path.name != MANIFEST or not path.resolve().is_relative_to(root) or path.is_symlink():
        raise ForgeError(f"Invalid Forge playlist: {source['path']}")
    return path.parent.resolve()


def select(home, selected, name=None):
    for project, source in sources(home, selected):
        if name == album_id(project, source) or (selected.get("standalone") and name in
                                                 (None, ".", selected["id"], MANIFEST)):
            return project, source, root_for(project, source)
    if selected.get("standalone"):
        raise ForgeError(f"Unknown playlist {name!r}. Try jforge playlist list.")
    return None


def compile_album(root, *, card=None, plan=None, cases=None):
    if card and (not isinstance(card, str) or not CARD.fullmatch(card)):
        raise ForgeError("Select a bin/NAME.yaml record.")
    try:
        return compile_target(root / (card or MANIFEST), plan=plan, cases=cases)
    except VerificationError as exc:
        raise ForgeError(str(exc)) from exc


def describe(root, draft):
    source = draft["source"]
    path = root / source["path"]
    try:
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise ForgeError("Use a regular record inside the playlist.")
        definition = load_yaml(path)
    except VerificationError as exc:
        raise ForgeError(str(exc)) from exc
    if definition.digest != source["digest"]:
        raise ForgeError("Record changed while loading the playlist. Refresh it.", code=409)
    return {"record_id": source["name"], "revision": source["revision"], "card": source["path"],
            "title": definition.data.get("title") or source["name"], "plans": list(definition.data.get("plans", {})),
            "digest": source["digest"], "plan_digest": draft["digest"], "available": True,
            "plan": draft["selection"]["plan"], "tools": list(draft["tools"]),
            "environment": draft["environment"],
            "cases": [{"id": case["id"], "title": case["title"],
                       "variants": [v["key"] for v in case["variants"]]} for case in draft["cases"]]}


def inventory(project, source):
    from .sessions import list_runs
    root = root_for(project, source)
    doc = _document(root / MANIFEST)
    draft = compile_album(root)
    key = album_id(project, source)
    records, rows, errors = [], [], []
    latest = {(r["record_path"], r["record"]): r for r in list_runs(root)
              if r.get("record_path") and not r["diagnostic"] and r["status"] != "incomplete"}
    for entry in draft["members"]:
        if entry["status"] != "planned":
            message = entry["diagnostics"][0]["message"]
            errors.append(f"{entry['card']}: {message}")
            records.append({"card": entry["card"], "available": False, "problem": message})
            continue
        record = describe(root, entry["plan"])
        archived = latest.get((record["card"], record["record_id"]))
        if archived:
            record["latest"] = {k: archived[k] for k in ("plan", "run_id", "status", "revision")}
        records.append(record)
        for case in record["cases"]:
            rows.append({"id": f"{key}/{record['record_id']}/{case['id']}", "project": project["id"],
                         "source": source["id"], "shelf": project["shelf"], "subjects": [],
                         "kind": "record", "profiles": [], "plan": record["plan"], "card": record["card"],
                         "record_id": record["record_id"], "title": case["title"], "variants": case["variants"]})
    album = {"id": key, "kind": "forge", "stored": True,
             "entries": [{"case": r["card"]} for r in records],
             "engine": "Forge records",
             "environment": " · ".join(dict.fromkeys(str(r["environment"].get("name") or
                              r["environment"]["form"]) for r in records if r["available"])),
             "description": " · ".join(f"{r['card']} ({r.get('plan', 'unavailable')})" for r in records), "project": project["id"], "shelf": project["shelf"],
             "title": doc.data["title"], "revision": doc.data["revision"], "name": doc.data["name"],
             "members": [row["id"] for row in rows], "records": records,
             "digest": doc.digest, "plan_digest": draft["digest"], "problem": "; ".join(errors) or None}
    return album, rows, errors


class _ManifestDumper(yaml.SafeDumper):
    def represent_mapping(self, tag, mapping, flow_style=None):
        node = super().represent_mapping(tag, mapping, flow_style)
        for key, value in node.value:
            if key.value in {"revision", "version"}:
                value.style = '"'
        return node


def edit(root, op, card, *, plan=None, expected=None):
    """Serialize the read/check/replace transaction, preserving the record files."""
    if not isinstance(card, str) or not CARD.fullmatch(card) or op not in ("add", "remove"):
        raise ForgeError("Choose add or remove and a relative bin/NAME.yaml path.")
    path = root / MANIFEST
    before = expected or digest(path)
    from .queue import _base
    _base(root)
    with file_lock(root / ".jforge/playlist.lock", blocking=True):
        if before != digest(path):
            raise ForgeError("The playlist has changed. Refresh before editing.", code=409)
        data = _document(path).data
        members = data["records"]
        present = next((m for m in members if m["card"] == card), None)
        if op == "remove":
            if not present:
                raise ForgeError(f"{card} is not a member.")
            members.remove(present)
        else:
            if present:
                raise ForgeError(f"{card} is already a member.")
            compiled = compile_album(root, card=card, plan=plan)
            if any(row.get("name") == compiled["source"]["name"] for row in compile_album(root)["members"]):
                raise ForgeError(f"Duplicate record {compiled['source']['name']}.")
            members.append({"card": card, **({"plan": plan} if plan else {})})
        text = yaml.dump(data, Dumper=_ManifestDumper, sort_keys=False, allow_unicode=True)
        diagnostics = Diagnostics()
        candidate = load_yaml_bytes(text.encode(), MANIFEST)
        if not validate_document(candidate, "playlist", diagnostics):
            raise ForgeError("Invalid playlist entry.")
        if before != digest(path):
            raise ForgeError("The playlist has changed. Refresh before editing.", code=409)
        write_text(path, text, mode=path.stat().st_mode & 0o777)
        return digest_bytes(text.encode())
