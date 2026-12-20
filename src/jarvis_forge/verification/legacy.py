"""Look up original evidence without changing a single source file or granting a gate."""
from __future__ import annotations

from pathlib import Path

from ..storage import ForgeError
from .identity import digest_matches, file_digest, strict_loads
from .sessions import project_root
from .paths import contained


def _mapping(cwd):
    root = project_root(cwd)
    if not root:
        return []
    path, error = contained(root, "data/migration.json")
    if error or path.is_symlink():
        raise ForgeError("Invalid migration map location.")
    if not path.is_file():
        return []
    try:
        data = strict_loads(path.read_text(encoding="utf8"))
        if not digest_matches(data) or data["schema"] != "jforge.migration/1":
            raise ValueError("Invalid migration digest.")
        for name, expected in data["files"].items():
            source, error = contained(root, name)
            if error or source.is_symlink() or file_digest(source) != expected:
                raise ValueError(f"Migrated input changed: {name}.")
        return data["records"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ForgeError(f"Cannot verify migration map. {exc}") from exc


def _sources(root):
    # IDs are matched as data, never substituted into a filename.
    for pattern, kind in (("checker/reports/*.json", "acceptance"), ("runs/*/request.json", "run"),
                          ("playlists/*/jobs/*/state.json", "playlist")):
        for path in sorted(root.glob(pattern)):
            relative = path.relative_to(root)
            if any((root / parent).is_symlink() for parent in (relative, *relative.parents)):
                continue
            if path.is_file():
                yield path, kind


def lookup(home, cwd, old_id):
    if not old_id or "\\" in old_id or "\x00" in old_id or any(part in ("", ".", "..") for part in old_id.split("/")):
        raise ForgeError("Select an original ID, not a file path.")
    records = _mapping(cwd)
    rows = []
    # Only inspect small request headers unless the exact report ID is requested.
    for path, kind in _sources(home.root):
        if kind == "acceptance" and path.stem != old_id:
            continue
        try:
            header = strict_loads(path.read_text(encoding="utf8"))
            if kind == "acceptance":
                key = header["acceptance_id"]
                sources = [row["suite_id"] for row in header["entries"]]
            elif kind == "playlist":
                key = header["id"]
                sources = [header.get("playlist"), *(case["id"] for case in header.get("cases", []))]
            else:
                key = header["run_id"]
                sources = [header.get("suite_id")]
                kind = header.get("kind", "suite")
            if old_id not in (key, *sources):
                continue
            native = path
            if path.name == "request.json":
                for name in ("report.json", "result.json", "state.json"):
                    result = path.with_name(name)
                    if not result.is_symlink() and result.is_file():
                        observed = strict_loads(result.read_text(encoding="utf8"))
                        if observed.get("run_id", key) != key:
                            raise ValueError("Mismatched run ID.")
                        native = result
                        break
            rows.append({"kind": kind, "run_id": key, "source_ids": sources,
                         "path": str(native), "sha256": file_digest(native),
                         "records": [r["card"] for r in records
                                     if r["source"] in sources or (r.get("playlist") and r["playlist"] in sources)]})
        except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
            if old_id in (path.parent.name, path.stem):
                raise ForgeError(f"Cannot read original evidence {path}. {exc}") from exc
    mapping = []
    for record in records:
        match = old_id in {record["record"], record["source"], record.get("playlist"), record.get("prefix")}
        cases = [c for c in record["cases"] if match or c["old_id"] == old_id or (
            record.get("prefix") and old_id == record["prefix"] + "/" + c["old_id"])]
        native = [n for n in record["native"] if match or old_id in (n["id"], n.get("selector"))]
        if cases or native:
            mapping.append({"card": record["card"], "record": record["record"], "cases": cases, "native": native})
    if not rows and not mapping:
        raise ForgeError(f"No original record or mapping for {old_id}.")
    return {"legacy_id": old_id, "evidence": rows, "mapping": mapping, "accepted": False}
