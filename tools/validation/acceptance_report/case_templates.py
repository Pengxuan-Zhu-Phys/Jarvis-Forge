"""One editable, data-free document per collected node. Never use page order as identity."""

import hashlib
import json
import re
from pathlib import Path

PARTS = ("location", "run", "method", "criterion", "result", "checks", "evidence")
REQUIRED = {"location", "run", "result"}
FIELDS = ("title", "method", "criterion")


def relative_path(nodeid):
    # Keep the readable name short and include pytest's entire parameter ID in the digest.
    stem, *parts = nodeid.split("[", 1)[0].split("::")

    def slug(s):
        return re.sub(r"[^a-zA-Z0-9_-]+", "-", s).strip("-")[:78] or "case"

    suffix = hashlib.sha256(nodeid.encode()).hexdigest()[:16]
    return Path(
        "pytest",
        slug(Path(stem).stem),
        *(slug(x) for x in parts[:-1]),
        slug(parts[-1]) + "--" + suffix + ".json",
    )


def default(nodeid):
    return dict(
        schema=1,
        nodeid=nodeid,
        title=None,
        method=None,
        criterion=None,
        sections=list(PARTS),
        max_checks=9,
    )


def read_case(folder, nodeid):
    rel = relative_path(nodeid)
    path = folder / rel
    if path.is_symlink() or not path.resolve().is_relative_to(folder.resolve()):
        raise ValueError(f"Template path outside the library: {path}")
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf8") as stream:
            json.dump(default(nodeid), stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    doc = json.loads(path.read_text(encoding="utf8"))
    if (
        not isinstance(doc, dict)
        or set(doc) != set(default(nodeid))
        or doc.get("schema") != 1
        or doc.get("nodeid") != nodeid
    ):
        raise ValueError(f"Invalid template or node identity: {path}")
    parts = doc["sections"]
    if (
        not isinstance(parts, list)
        or not all(isinstance(x, str) for x in parts)
        or not REQUIRED <= set(parts) <= set(PARTS)
        or len(parts) != len(set(parts))
    ):
        raise ValueError(f"Invalid or repeated case section: {path}")
    if type(doc["max_checks"]) is not int or doc["max_checks"] < 1:
        raise ValueError(f"Expected a positive max_checks: {path}")
    for name in FIELDS:
        val = doc[name]
        if val is not None and (not isinstance(val, str) or not val.strip()):
            raise ValueError(f"Expected a non-empty {name} or null: {path}")
    return rel, doc


def resolve_cases(records, library, snapshot):
    selected = set()
    for record in records.values():
        for case in record["cases"]:
            if not case["pytest"]:
                continue
            rel, doc = read_case(library, case["id"])
            if rel in selected:
                raise ValueError(f"Duplicate pytest template: {rel}")
            selected.add(rel)
            dest = snapshot / rel
            if dest.resolve() != (library / rel).resolve():
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(
                    json.dumps(doc, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf8",
                )
            case["template"] = rel.as_posix()
            case["presentation"] = doc
            if doc["title"] is not None:
                case["title"] = doc["title"]
            for name in ("method", "criterion"):
                if doc[name] is not None:
                    case["definition"][name] = doc[name]
    return len(selected)
