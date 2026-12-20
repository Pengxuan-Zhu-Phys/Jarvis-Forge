"""Rebuildable case pages. Only the immutable inventory or job snapshot is authoritative."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
import tempfile

from .builds import file_lock
from .storage import ForgeError
from .test_report_runtime import atomic
from .verification.identity import digest_matches, seal

WIDTH = 256


def family(row):
    return (row.get("project_id"), row.get("step_id"), row.get("target_id"), row.get("adapter"),
            row.get("definition_id") or row.get("native_id", "").split("[", 1)[0])


def add_facets(facets, row):
    if row.get("component"):
        facets["component"].add(row["component"])
    if row.get("metadata_status"):
        facets["metadata"].add(row["metadata_status"])
    facets["tag"].update(row.get("tags", []))


def facets():
    return {"component": set(), "metadata": set(), "tag": set()}


def _stamp(path):
    if path.is_symlink() or not path.is_file():
        raise ForgeError("Case data is not available.", code=410)
    st = path.stat()
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def _build(source, stamp, load):
    rows, revision, confirmed = load()
    counts = Counter(family(row) for row in rows)
    values = facets()
    entries = []
    with tempfile.NamedTemporaryFile(dir=source.parent, delete=False) as f:
        scratch = Path(f.name)
    try:
        with scratch.open("wb") as stream:
            for start in range(0, len(rows), WIDTH):
                block = []
                for row in rows[start:start + WIDTH]:
                    add_facets(values, row)
                    block.append({**row, "variant_count": counts[family(row)]})
                data = json.dumps(block, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
                entries.append([stream.tell(), len(data), hashlib.sha256(data).hexdigest()])
                stream.write(data)
        if _stamp(source) != stamp:
            raise ForgeError("Case data changed. Request the first page again.", code=409)
        meta = seal({"schema": 1, "source": stamp, "total": len(rows), "revision": revision,
                     "confirmed": confirmed, "entries": entries, "width": WIDTH,
                     "facets": {name: sorted(items) for name, items in values.items()}})
        scratch.replace(source.parent / "cases.pages")
        atomic(source.parent / "pages.json", meta)
        return meta
    finally:
        scratch.unlink(missing_ok=True)


def _read(path, meta, start, limit):
    stop = min(start + limit, meta["total"])
    if start >= stop:
        return []
    rows = []
    with path.open("rb") as f:
        for index in range(start // WIDTH, (stop - 1) // WIDTH + 1):
            offset, size, expected = meta["entries"][index]
            f.seek(offset)
            data = f.read(size)
            if hashlib.sha256(data).hexdigest() != expected:
                raise ValueError("Damaged page.")
            first = index * WIDTH
            rows.extend(json.loads(data)[max(0, start - first): stop - first])
    if len(rows) != stop - start:
        raise ValueError("Incomplete page.")
    return rows


def page(source, query, load):
    """Seek directly for plain requests. Filtered reads stream one page at a time."""
    from .test_report_api import window, response, matches

    path = source.parent / "pages.json"
    data = source.parent / "cases.pages"
    lock = source.parent / "pages.lock"
    if any(p.is_symlink() for p in (path, data, lock, source.parent)):
        raise ForgeError("Invalid case index location.", code=409)
    with file_lock(lock, blocking=True):
        stamp = _stamp(source)
        try:
            meta = json.loads(path.read_bytes())
            if (not digest_matches(meta) or meta["source"] != stamp
                    or meta["schema"] != 1 or meta["width"] != WIDTH):
                meta = None
        except (ValueError, KeyError, OSError):
            meta = None
        for attempt in range(2):
            if meta is None:
                meta = _build(source, stamp, load)
            revision = meta["revision"]
            values, start, limit = window(revision, query)
            try:
                if values:
                    result, total = [], 0
                    for at in range(0, meta["total"], WIDTH):
                        for row in _read(data, meta, at, WIDTH):
                            if matches(row, values):
                                if start <= total < start + limit:
                                    result.append(row)
                                total += 1
                else:
                    total = meta["total"]
                    result = _read(data, meta, start, limit)
                if _stamp(source) != stamp:
                    raise ForgeError("Case data changed. Request the first page again.", code=409)
                return response(revision, values, start + limit, result, total, meta["facets"], meta["confirmed"])
            except (ValueError, KeyError, IndexError, OSError, TypeError) as exc:
                if attempt:
                    raise ForgeError("Cannot recover case index.", code=410) from exc
                meta = None
