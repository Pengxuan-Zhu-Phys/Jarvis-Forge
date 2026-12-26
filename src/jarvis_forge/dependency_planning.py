"""One native decision for the selected work, with a separate closure per step."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from .storage import ForgeError, digest, read_json

_ACTIVE = ContextVar("forge_native_plan", default=None)


def project_lock(lock, specs):
    """Keep Spack's concrete DAG, including build edges, only below these roots."""
    from .spack_backend import name_of

    requested = []
    available = {}
    for row in lock["roots"]:
        available.setdefault(name_of(row["spec"]), set()).add(row["hash"])
    for spec in specs:
        hashes = available.get(name_of(spec), ())
        # The caller verifies the original declarations. Spack normalizes
        # whitespace and variant order when it writes a concrete lock.
        if len(hashes) != 1 or not any(row["spec"] == spec for row in lock["roots"]):
            raise ForgeError(f"No unique planned root for {spec}. Recompute the whole request.")
        requested.append({"spec": spec, "hash": next(iter(hashes))})
    pending = [row["hash"] for row in requested]
    nodes = {}
    while pending:
        key = pending.pop()
        if key in nodes:
            continue
        node = lock["concrete_specs"].get(key)
        if not node:
            raise ForgeError(f"The planned Spack graph is incomplete at {key}.")
        nodes[key] = node
        pending.extend(edge["hash"] for edge in node.get("dependencies", []))
    return {**lock, "roots": requested, "concrete_specs": nodes}


@dataclass
class Batch:
    profile: Path
    requests: list
    result: dict
    lock: dict | None = None
    previous: str | None = None
    reselect: tuple = ()

    def owners(self):
        """Follow concrete edges. The same package name can occur in several DAGs."""
        paths = {}
        if self.lock:
            for row in self.requests:
                graph = project_lock(self.lock, [row["request"]])
                for key in graph["concrete_specs"]:
                    labels = paths.setdefault(key, [])
                    labels.extend(label for label in row["required_by"] if label not in labels)
        return paths

    def view(self, labels):
        """Only show changes reachable from the requested top-level build."""
        if not self.lock:
            return self.result
        paths = self.owners()
        changes = {}
        for kind, rows in self.result["changes"].items():
            changes[kind] = []
            for row in rows:
                owners = paths.get(row.get("hash"), [])
                if not owners or labels.intersection(owners):
                    changes[kind].append({**row, "required_by": owners})
        return {**self.result, "changes": changes}

    def check_order(self, profile, steps, *, scoped):
        """Check each proposed commit before any of the steps can write."""
        if not self.lock:
            return
        from . import spack_backend as backend
        before = backend.current(profile)
        for requests in steps:
            if not requests:
                continue
            translated = list(dict.fromkeys(map(backend.normalize, requests)))
            roots = backend._requested_roots(before, "install", translated, scoped)
            graph, _ = self.step(profile, before, roots, translated)
            before = {
                "roots": roots,
                "environment_roots": backend._environment_roots(before, "install", translated, roots, scoped),
                "packages": [{"name": backend.name_of(row["spec"]), "root": True, "hash": row["hash"]}
                             for row in graph["roots"]],
            }

    @contextmanager
    def executing(self):
        token = _ACTIVE.set(self)
        try:
            yield
        finally:
            _ACTIVE.reset(token)

    def step(self, profile, before, roots, translated):
        from .spack_backend import name_of
        if profile.root != self.profile or not self.lock:
            raise ForgeError("A native step has no matching batch plan.")
        if not set(translated) <= {row["request"] for row in self.requests}:
            raise ForgeError("Native requirements changed after planning. Recompute the whole request.")
        if _revision(profile) != self.previous:
            raise ForgeError("The committed Spack lock changed after planning. Recompute the whole request.")
        # Do not change an owner merely because this step happened to run first.
        allowed = {name_of(spec) for spec in translated} & set(self.reselect)
        graph = project_lock(self.lock, roots)
        selected = {name_of(row["spec"]): row["hash"] for row in graph["roots"]}
        for row in before["packages"]:
            if (row.get("root") and row["name"] not in allowed
                    and row["name"] in selected and selected[row["name"]] != row["hash"]):
                raise ForgeError(f"Step would change the unselected root {row['name']}.")
        return graph, allowed

    def can_resume(self, profile, specs, native, *, scoped):
        """Skipping an install must preserve the batch DAG and root ownership."""
        from . import spack_backend as backend

        if not self.lock:
            return False
        translated = list(dict.fromkeys(map(backend.normalize, specs)))
        before = backend.current(profile)
        roots = backend._requested_roots(before, "install", translated, scoped)
        # Run the same stale-plan and unselected-root guards as a real commit.
        graph, _ = self.step(profile, before, roots, translated)
        owned = backend._environment_roots(before, "install", translated, roots, scoped)
        if set(roots) != set(before["roots"]) or set(owned) != set(before.get("environment_roots", ())):
            return False
        active = {row["hash"] for row in before["packages"] if row.get("root")}
        if active != {row["hash"] for row in graph["roots"]}:
            return False
        # A Spack root hash identifies the entire concrete dependency graph.
        selected = project_lock(self.lock, translated)
        expected = [(row["spec"], row["hash"]) for row in selected["roots"]]
        return expected == [(row.get("request"), row.get("hash")) for row in native.get("requests", ())]


def _revision(profile):
    lock = profile.root / "spack/spack.lock"
    return digest(lock) if lock.is_file() else None


def explain(profile, before, differences, error):
    """Keep native failures distinct from directly observed mismatches."""
    from .app_dependencies import chains, usage
    users = usage(profile)
    installed = {row["hash"]: row for row in before["packages"]}
    details = []
    for item in differences:
        if item["hash"] not in installed:
            continue
        paths = chains(users.of(installed[item["hash"]]))
        item["retained_by"] = paths
        details.append(f"{item['request']} does not match locked {item['name']} {item['version']}"
                       + (" (" + ", ".join(item["differences"]) + ")" if item["differences"] else "")
                       + (". Used by " + ", ".join(paths) if paths else ""))
    if not details:
        return error
    return ForgeError("Spack could not resolve this request with the current lock.\n" + "\n".join(details),
                      code=error.code, hint=error.hint,
                      details={**error.details, "locked_differences": differences, "backend_error": str(error)})


def reselection(profile, before, translated, names):
    """An opt-in relaxation of concrete identities, never of declared constraints."""
    from .app_dependencies import chains, usage
    from .spack_backend import name_of
    owned = set(before.get("environment_roots", []))
    direct = {name_of(spec) for spec in before["roots"] if spec not in owned}
    candidates = {name_of(spec) for spec in translated} & {name_of(spec) for spec in owned}
    if set(names) - (candidates - direct):
        raise ForgeError("Only explicitly requested environment-only roots can be reselected: "
                         + ", ".join(sorted(set(names) - (candidates - direct))))
    users = usage(profile)
    if users.unknown_packages:
        raise ForgeError("Cannot reselect roots while existing consumers are unverified.")
    result = []
    for name in sorted(set(names)):
        found = [row for row in before["packages"] if row["name"] == name and row.get("root")]
        if len(found) != 1 or found[0]["external"]:
            raise ForgeError(f"No unique managed root to reselect for {name}.")
        row = found[0]
        result.append({**{key: row[key] for key in ("name", "version", "hash", "prefix")},
                       "retained_by": chains(users.of(row))})
    return result


def check_prefixes(packages, protected, reselected):
    """An explicit root may be rebuilt in place only without live consumers.

    The package transaction still verifies inventory, asks for confirmation,
    rechecks reverse references and backs up each replacement before building.
    """
    permitted = {(r["prefix"], r["hash"], r["name"], r["selected_hash"]): r
                 for r in reselected}
    for row in packages:
        old = protected.get(row["prefix"])
        if row["external"] or old is None or old == row["hash"]:
            continue
        choice = permitted.get((row["prefix"], old, row["name"], row["hash"]))
        if choice and not choice["retained_by"]:
            continue
        users = ", ".join(choice["retained_by"]) if choice else ""
        raise ForgeError(f"Incremental installation would replace the active package "
                         f"{row['name']} at {row['prefix']}." + (f" Used by {users}." if users else ""))


def current():
    return _ACTIVE.get()


def _compare(profile, driver, specs, error, previous):
    """A counterfactual dry run never commits or authorizes execution."""
    differences = error.details["locked_differences"]
    names = sorted({item["name"] for item in differences})
    if not names or previous != _revision(profile):
        return
    try:
        result = driver.transact(profile, "install", specs, dry_run=True, scoped=True, reselect=names)
    except ForgeError as trial:
        error.details["comparison"] = {"status": "undetermined", "roots": names, "reason": str(trial)}
        return
    if previous != _revision(profile) or not result.get("reselected"):
        return
    error.details["comparison"] = {"status": "planned", "roots": result["reselected"],
                                   "changes": result["changes"], "state_committed": False}
    flags = " ".join("--reselect " + name for name in names)
    error.hint = (f"A separate plan succeeds when reselecting {', '.join(names)}. "
                  f"Review it with jforge env install ENV {flags} --dry-run."
                  + (f"\n{error.hint}" if error.hint else ""))


def solve(profile, requirements, *, scoped=False, progress=None, reselect=()):
    """Requirements are (original backend spec, owner path) pairs, including aliases."""
    from . import homebrew_backend, spack_backend, unified_profiles
    spack = unified_profiles.record(profile)["backend"] == "spack"
    driver = spack_backend if spack else homebrew_backend
    owners = {}
    for spec, path in requirements:
        key = driver.normalize(spec) if spack else spec
        labels = owners.setdefault(key, [])
        if path not in labels:
            labels.append(path)
    requests = [{"request": spec, "required_by": paths} for spec, paths in owners.items()]
    empty = {"changes": {"install": [], "rebuild": [], "remove": []}}
    if reselect and (not spack or not scoped):
        raise ForgeError("Reselection requires a named environment with pending Spack requests.")
    if not owners:
        return Batch(profile.root, [], empty)
    previous = _revision(profile) if spack else None
    options = {"scoped": True} if scoped else {}
    if reselect:
        options["reselect"] = tuple(reselect)
    if progress is not None:
        options["progress"] = progress
    try:
        result = driver.transact(profile, "install", list(owners), dry_run=True, **options)
    except ForgeError as exc:
        exc.details["requests"] = requests
        if spack and scoped and not reselect and exc.details.get("locked_differences"):
            _compare(profile, driver, list(owners), exc, previous)
        raise
    batch = Batch(profile.root, requests, result, previous=previous, reselect=tuple(reselect))
    if spack and result.get("lockfile"):
        if previous != _revision(profile):
            raise ForgeError("The profile changed during planning. Retry the whole request.")
        from .spack_backend import _requested_hashes
        path = Path(result["lockfile"])
        lock = read_json(path)
        # Only translate requests accepted together by the original solve.
        specs = list(dict.fromkeys([*result["roots"], *owners]))
        hashes = _requested_hashes(path, specs)
        lock["roots"] = [{"spec": spec, "hash": hashes[spec]} for spec in specs]
        batch.lock = project_lock(lock, specs)
    return batch
