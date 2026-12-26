"""Prepare project environments and keep each execution bound to its own child process."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from pathlib import Path

from .. import apt_profiles, env_service
from ..storage import ForgeError, ForgeHome, fingerprint
from .preparation import ServiceInventory, check_changes, _drafts, _home, plan_preparation, prefixes


def _profile(home, name):
    if not isinstance(name, str) or not name or Path(name).name != name or name in {".", ".."}:
        raise ForgeError("Invalid verification profile name.")
    root = home.root / "profiles" / name
    if root.is_symlink() or not (root / "metadata.json").is_file():
        raise ForgeError(f"Profile {name} is no longer available. Run jforge profile check.")
    return ForgeHome(root)


def _load(home, profile, expected, stack, owner):
    name = expected["name"]
    if not isinstance(name, str) or not name or Path(name).name != name or name in {".", ".."}:
        raise ForgeError("Invalid environment name in the frozen plan.")
    apt_profiles.validate_active(profile)
    row = env_service.inspect(home, profile, name)
    if not row.get("ready") or row.get("identity") != expected["identity"]:
        raise ForgeError(f"Environment {name} is missing or changed. Run jforge project install.")
    if env_service.bind(home, profile, name) != expected:
        raise ForgeError(f"Environment {name} changed after preparation.")
    child = None
    if stack is not None:
        child = stack.enter_context(env_service.use(home, profile, expected, owner))
        from ..unified_profiles import record, validate_python
        validate_python(record(profile), child)
    return {"binding": expected, "process": child, "prefixes": prefixes(row), "resolved": row["resolved"]}


def _compose(main, tools):
    """Freeze every binding, without combining process variables or search paths."""
    if not tools:
        return main
    bindings = {key: child["binding"] for key, child in tools.items()}
    constituents = {"primary": main["binding"], "tools": bindings}
    return {**main, "tools": tools,
            "binding": {**constituents, "profile": main["binding"]["profile"],
                        "name": main["binding"]["name"], "identity": fingerprint(constituents)}}


def reopen(expected, home=None, *, stack=None):
    """Recover only from the caller's own Forge home. Status never sources an activation script."""
    home = _home(home)
    scope = _profile(home, expected["profile"])
    if "primary" in expected:
        main = _load(home, scope, expected["primary"], stack, "verification resume")
        tools = {key: _load(home, scope, entry, stack, "verification resume")
                 for key, entry in expected["tools"].items()}
        runtime = _compose(main, tools)
        if runtime["binding"] != expected:
            raise ForgeError("The frozen tool environments have changed.")
        return runtime
    return _load(home, scope, expected, stack, "verification resume")


@contextmanager
def provision(draft, project, *, home, profile, env, install, inventory=None, inputs_only=False, executor=None, verify=False):
    """Check the entire playlist before the first install and hold pins through dispatch."""
    home = _home(home)
    inventory = inventory or ServiceInventory(offline=not install)
    options = dict(project=project, home=home, profile=profile, env=env, install=install, inventory=inventory, inputs_only=inputs_only)
    report = plan_preparation(draft, **options)
    report.update(dry_run=False, performed=False)
    if report["blocked"]:
        yield report, {}
        return
    from .transport import prepare_inputs
    if install:
        report["performed"] = prepare_inputs(home, project, _drafts(draft))
    chosen = report["profile"]["name"]
    runtimes = {}
    records = report["records"]
    with ExitStack() as stack:
        if any(row["environment"] for row in records):
            scope = _profile(home, chosen)
            pending = {a["name"] for a in report["actions"] if a["kind"] == "environment" and a["action"] == "install"}
            if pending:
                if not install or env or not pending.issubset(inventory.targets):
                    raise ForgeError("This request may not change a fixed environment.")
                targets = [target for name, target in inventory.targets.items() if name in pending]
                # Env re-solves the entire batch under its lock and invokes the
                # guard before publishing any changed request.
                from .subject import from_draft
                demands = [req for item in _drafts(draft) for req in from_draft(item)]
                env_service.prepare_many(home, scope, targets, as_json=True,
                                         confirm=lambda plan: check_changes(plan, demands))
                report["performed"] = True
                checked = plan_preparation(draft, project=project, home=home, profile=chosen, env=env, install=False)
                if checked["blocked"]:
                    raise ForgeError(next(reason for row in checked["records"] for reason in row["reasons"]))
                records = checked["records"]
            active = {}
            for item, row in zip(_drafts(draft), records):
                name = row["environment"]
                if not name:
                    continue
                tools = row.get("tool_environments", {})
                for target in (name, *tools.values()):
                    proof = next(a["binding"] for a in row["actions"]
                                 if a["kind"] == "environment" and a["name"] == target)
                    if target not in active:
                        bound = env_service.prepare(home, scope, target, install=False)["binding"]
                        active[target] = _load(home, scope, bound, stack, f"verification {row['record']}")
                    if active[target]["binding"].get("identity") != proof.get("identity"):
                        raise ForgeError(f"Environment {target} changed while preparing the project.")
                runtime = _compose(active[name], {key: active[value] for key, value in tools.items()})
                runtimes[item["digest"]] = runtime
                row["binding"] = runtime["binding"]
        if verify and not inputs_only:
            from .binding import prepare
            for item, row in zip(_drafts(draft), records):
                runtime = runtimes.get(item["digest"])
                # Validate the actual activated process, including declared entries,
                # before reporting successful preparation of any member.
                kinds = item["execution"].get("executors") or ["local"]
                prepared = prepare(item, project, runtime=runtime, executor=executor or {"kind": kinds[0]})
                reasons = prepared["environment"]["reasons"]
                if reasons:
                    raise ForgeError(f"{row['record']}: " + " ".join(reasons))
        report["ready"] = [{key: row[key] for key in ("record", "environment", "binding") if key in row}
                           for row in records]
        yield report, runtimes
