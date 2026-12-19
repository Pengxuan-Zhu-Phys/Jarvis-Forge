"""Canonical JSON identity for frozen execution documents.

The byte string is the same one the static compiler seals: sorted keys,
compact separators, and no non-finite numbers. A digest never includes the
``digest`` field itself.
"""

from __future__ import annotations

import hashlib
import json


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def digest_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def file_digest(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def seal(document: dict) -> dict:
    """Return a copy whose digest covers every field except ``digest``."""
    payload = {key: value for key, value in document.items() if key != "digest"}
    sealed = dict(document)
    sealed["digest"] = digest_text(canonical(payload))
    return sealed


def digest_matches(document: dict) -> bool:
    if not isinstance(document, dict) or "digest" not in document:
        return False
    payload = {key: value for key, value in document.items() if key != "digest"}
    try:
        expected = digest_text(canonical(payload))
    except (TypeError, ValueError):
        return False
    return document["digest"] == expected


def strict_loads(text: str):
    """Reject duplicate object members, non-finite numbers and invalid JSON."""
    def pairs(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("Duplicate JSON key.")
        return result

    obj = json.loads(text, object_pairs_hook=pairs)
    canonical(obj)  # rejects both NaN literals and overflows such as 1e9999
    return obj
