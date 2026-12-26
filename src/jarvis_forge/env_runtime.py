"""Bind explicit test, bench and playlist environments without changing shell selection."""

from __future__ import annotations

from contextlib import ExitStack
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


def installation_id(row):
    """Benchmarks select the published installation. Dependency edges use its graph key."""
    key = row.get("install_id") or row.get("hash")
    if not key:
        raise ForgeError(f"Missing installation identity for package {row.get('name')}.")
    return key


def _packages(profile, data, requested):
    """Revalidate concrete selections and include only their runtime dependencies."""
    from . import app_dependencies, env_instances

    if not requested:
        return {"nodes": [], "requests": []}
    rows = env_instances.package_state(profile, data)["packages"]
    graph = [{**row, "hash": row.get("hash") or installation_id(row)} for row in rows]
    known = {(row["name"], row["prefix"], installation_id(row)): row for row in graph}
    roots = []
    for key in requested:
        if key not in known:
            raise ForgeError(f"Package {key[0]} changed after the task was prepared.", code=1)
        roots.append(known[key])
    if data["backend"] == "homebrew":
        from .homebrew_backend import closure
        nodes = closure(graph, [row["name"] for row in roots])
    else:
        nodes = app_dependencies.closure(graph, [row["hash"] for row in roots])[0]
    return {"nodes": nodes, "requests": [{"hash": row["hash"]} for row in roots]}


class Run(ExitStack):
    """Keep the actual bindings while a consumer executes, including its child processes."""

    def __init__(self, home, owner):
        super().__init__()
        self.home = home
        job = os.environ.get("JFORGE_PLAYLIST_JOB")
        self.owner = f"playlist {job} / {owner}" if job else owner

    def activate(self, name, record, *, revision=None):
        """Recheck and pin managed software before capture. Scripts keep their own revision."""
        from . import env_service
        from .apt_profiles import active_home

        if not managed(record):
            self.inherit()
            return capture(self.home, name, record, revision=revision)
        return self.enter_context(env_service.use(self.home, active_home(self.home), binding(name, record), self.owner))

    def software(self, name, packages, artifacts, *, profile_root=None):
        """Hold direct package and build selections even when no recipe was selected."""
        from . import builds, env_instances, env_pins, unified_profiles
        from .apt_profiles import active_home

        if not packages and not artifacts:
            return
        profile = active_home(self.home)
        if profile_root:
            check(profile_root, str(profile.root))
        if not unified_profiles.record(profile):
            return
        with env_pins.registering(self, profile):
            data = unified_profiles.record(profile)
            for artifact in artifacts:
                manifest = builds.artifact(self.home, artifact)
                check(manifest.get("profile_instance"), data["id"])
            resolved = {"packages": _packages(profile, data, packages),
                        "apps": env_instances.app_rows(self.home, artifacts), "bundles": []}
            self.enter_context(env_pins.hold(profile, {"name": name, "resolved": resolved}, self.owner))

    def inherit(self):
        """Protect an already sourced Forge entry without sourcing it again or consulting login selection."""
        from . import env_instances as instances, env_pins, unified_profiles
        from .storage import ForgeHome

        snapshot = os.environ.get("_JFORGE_PROFILE_BUILD_ENV")
        if not snapshot or not os.environ.get("JFORGE_PROFILE_INSTANCE"):
            return
        _, loaded = build_environment.activation_snapshot(os.environ)
        profile = ForgeHome(self.home.root / "profiles" / identifier(loaded["JFORGE_PROFILE_INSTANCE"]))
        if profile.root.is_symlink() or not unified_profiles.record(profile):
            return  # This process can have inherited a shell from a different Forge home.
        name = loaded.get("JFORGE_ENV_NAME") or instances.DEFAULT
        with env_pins.registering(self, profile):
            if name == instances.DEFAULT:
                record, _ = instances.default_record(self.home, profile)
                if record["unresolved"]:
                    raise ForgeError("The inherited default environment cannot be verified.", hint="Reload the profile.")
            else:
                record = instances.load(self.home, profile, identifier(name))
                check(loaded.get("JFORGE_ENV_REVISION"), str(record["generation"]))
            self.enter_context(env_pins.hold(profile, record, self.owner))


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
