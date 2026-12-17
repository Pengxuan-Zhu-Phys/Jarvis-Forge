"""Bind explicit test, bench and playlist environments without changing shell selection."""

from __future__ import annotations

import os
from pathlib import Path

from . import build_environment, cmake, environment_registry
from .storage import ForgeError, digest, fingerprint, identifier


def validate_reference(value):
    """Only environment references accept the explicit script:NAME form."""
    from .env_instances import SCRIPT

    if not isinstance(value, str):
        raise ForgeError("An environment reference must be a name or script:NAME.")
    identifier(value.removeprefix(SCRIPT))
    return value


def managed(record):
    return record.get("kind") in {"default", "recipe"} and bool(record.get("identity"))


def binding(name, record):
    """Only effective changes invalidate a recipe. Scripts retain their exact revision."""
    if managed(record):
        return {"name": name, "kind": record["kind"], "profile": record["profile"],
                "identity": record["identity"]}
    return {"name": name, "kind": record["kind"], "revision": record["revision"],
            "files": "sha256:" + fingerprint(record.get("files") or {})}


def check(expected, current):
    if current != expected:
        raise ForgeError("The environment changed after the task was prepared.",
                         hint="Check the selected profile and environment, then submit a new run.", code=1)


def resolve(home, name, revision=None):
    return environment_registry.show(home, name, revision, strict=True)


def capture(home, name, record, *, revision=None):
    """Source the selected entry once. Do not overlay it on the caller's active profile."""
    if not managed(record):
        return cmake.capture(record["activation"])
    caller = build_environment.clean(home, os.environ)
    loaded = cmake.capture(record["activation"], environment=caller)
    check(binding(name, record), binding(name, resolve(home, name, revision)))
    if loaded.get("JFORGE_PROFILE_INSTANCE") != record["profile"] or (
        record["kind"] == "recipe" and loaded.get("JFORGE_ENV_NAME") != record["name"]
    ):
        raise ForgeError(f"The activation entry for {name} loaded another environment.", code=1)
    return loaded


def card_revision(config, name):
    return config.get("revision") if config.get("name") == name else None


def queued_binding(home, name, config, card_dir):
    """Do not run a user script while queuing a job."""
    name = name or config.get("name")
    if name:
        return binding(name, resolve(home, name, card_revision(config, name)))
    if config.get("shell"):
        path = (Path(card_dir) / config["shell"]).resolve()
        if not path.is_file():
            raise ForgeError(f"Environment script not found: {path}")
        return {"shell": str(path), "sha256": digest(path)}
    return None
