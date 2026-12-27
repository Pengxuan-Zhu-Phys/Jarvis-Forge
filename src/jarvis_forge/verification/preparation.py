"""Read-only preparation plan for a compiled verification closure.

``check``, ``run`` and ``project install`` call ``plan_preparation``.
The function asks ``env_service`` what it would reuse, install or build. It
does not install, download, switch a profile, pin software, or write a run.
Python is probed and never installed.

Jarvis-Books Docs/Jarvis-Forge/VERIFICATION_DESIGN.md, section 自动准备环境.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os
import re
import shutil

from .. import env_recipes, env_service
from ..storage import ForgeError, ForgeHome, read_json
from .binding import _bind_tool, _bind_resource, executable, _probe_package, _probe_python, _version_ok
from .identity import file_digest
from .subject import NATIVE_KINDS, Requirement, from_draft, native

ACTIONS = ("reuse", "install", "build", "download", "blocked")
_PERFORMED = {"install", "build", "download"}


def check_changes(report, requirements):
    # The env service also calls this guard with a raw nested apt plan
    # when a build would introduce an additional rebuild or removal.
    changes = report.get("changes", report if "plans" not in report else {}) or {}
    unsafe = [name for name, rows in changes.items() if rows and name not in ("install", "reuse")]
    if unsafe:
        raise ForgeError("Verification would change existing packages: " + ", ".join(unsafe)
                         + ". Review the profile and prepare a compatible environment.")
    for row in changes.get("install", []):
        if not isinstance(row, dict):
            continue
        for item in requirements:
            if item.kind != "package" or item.name != row.get("name"):
                continue
            wanted = item.detail.get("version")
            if wanted and not _version_ok(str(row.get("version") or ""), wanted):
                raise ForgeError(f"{item.name} {row.get('version')} does not satisfy {wanted}. "
                                 "Set a compatible native package specification in the record.")
    for plan in report.get("plans", []):
        if plan.get("action") not in {"install", "refresh", "reuse"} or any(
                app["action"] == "rebuild" for app in plan.get("apps", [])):
            raise ForgeError(f"Review changes to {plan['name']} with jforge env show before running.")


class ServiceInventory:
    """The read-only half of ``env_service``. Tests can replace one method."""

    def __init__(self, *, offline=False):
        self.targets = {}
        self.offline = offline

    def declare(self, name, origin, **needs):
        return env_service.declare(name, origin, **needs)

    def remember(self, target):
        previous = self.targets.setdefault(target.name, target)
        if (previous.source != target.source or previous.recipe.identity != target.recipe.identity):
            raise ForgeError(f"Multiple declarations would own environment {target.name}. "
                             "Use distinct record, plan and tool names.")

    def inspect(self, home, profile, target):
        try:
            row = env_service.inspect(home, profile, target)
            if row.get("ready"):
                from ..app_dependencies import receipt_path
                for app in row["resolved"]["apps"]:
                    app["receipt"] = str(receipt_path(home, app["artifact_id"]))
            return row
        except (ForgeError, ValueError, TypeError, OSError, KeyError) as exc:
            name = getattr(target, "name", None) or str(target)
            return {
                "name": name, "profile": profile.root.name, "installed": True,
                "ready": False, "status": "broken", "problems": [_problem(str(exc))],
            }

    def unmet(self, home, profile, name, target):
        try:
            return list(env_service.unmet(home, profile, name, target))
        except ForgeError as exc:
            return [str(exc)]

    def plan(self, home, profile, targets):
        if self.offline:
            return {"status": "blocked", "error": "The environment is not ready. Run jforge project install first."}
        try:
            return env_service.plan(home, profile, targets)
        except ForgeError as exc:
            return {
                "status": "blocked", "dry_run": True, "profile": profile.root.name,
                "plans": [], "error": str(exc), "hint": exc.hint, "problems": exc.details.get("problems", []),
                "requests": exc.details.get("requests", []),
            }

    def visible(self, home, profile, target):
        row = self.inspect(home, profile, target)
        # Compare direct requests only. Linked libraries and required upstream
        # applications are part of the declared roots, never extra requests.
        requested = row.get("requested") or {}
        return [*(_spec_name(spec) for spec in requested.get("packages", [])),
                *(app["name"] for app in requested.get("apps", []))]

    def prefixes(self, home, profile, target):
        if not target:
            return []
        row = self.inspect(home, profile, target)
        return prefixes(row) if row.get("ready") else []


def prefixes(row):
    resolved = row.get("resolved") or {}
    nodes = list(resolved.get("apps", []))
    for group in [resolved.get("packages", {}), *resolved.get("bundles", [])]:
        nodes.extend(group.get("nodes", []))
    return [item["prefix"] for item in nodes if item.get("prefix") and not item.get("external")]


def plan_preparation(draft, *, project, home, profile=None, env=None, install=True, inventory=None, inputs_only=False) -> dict:
    """Plan the selected closure. ``install`` false records gaps and performs nothing either way."""
    project = Path(project)
    home = _home(home)
    inventory = inventory or ServiceInventory(offline=not install)
    drafts = _drafts(draft)
    groups = [(item, from_draft(item)) for item in drafts]
    if inputs_only:
        groups = [(item, [r for r in needs if r.kind == "resource"]) for item, needs in groups]
        profile = env = None
    probed = _probe_default(groups)
    selection = _select_profile(
        home, explicit=profile, groups=groups, probed=probed, fixed=env,
    )
    native_plans = [
        [(key, _collect_native(item, part, project=project, home=home, selection=selection,
                               env_name=env, inventory=inventory, suffix=key))
         for key, part in _process_groups(item, needs, env)]
        for item, needs in groups
    ]
    pending = {row.name: row.target for group in native_plans for _, row in group if isinstance(row, _Pending)}
    report = inventory.plan(home, selection["chosen"]["profile"], list(pending.values())) if pending else None
    records = []
    for (item, requirements), group in zip(groups, native_plans):
        actions, tools = [], {}
        for key, row in group:
            if isinstance(row, _Pending):
                try:
                    row = _actions_from_plan(item, report, row.packages, row.apps, row.excludes, row.name, row.source)
                except ForgeError as exc:
                    row = [_gap("blocked", "environment", row.name, str(exc), row.source, item, code="environment.unmet")]
            actions.extend(row)
            if key and (name := _record_environment(row)):
                tools[key] = name
        record = _record_plan(item, requirements, actions=actions, project=project, home=home, selection=selection,
                              env_name=env, install=install, inventory=inventory, probed=probed)
        if tools:
            record["tool_environments"] = tools
        records.append(record)
    actions = _merge([row for record in records for row in record["actions"]])
    blocked = any(record["blocked"] for record in records)
    environment = _environment_summary(records)
    return {
        "schema": "jforge.preparation/1",
        "dry_run": True,
        "performed": False,
        "blocked": blocked,
        "profile": selection["public"],
        "environment": environment,
        "actions": actions,
        "records": records,
    }


def _home(home):
    if home is None:
        return ForgeHome.resolve()
    if isinstance(home, ForgeHome):
        return home
    return ForgeHome(Path(home))


def _drafts(draft) -> list[dict]:
    if draft.get("schema") == "jforge.verification.playlist-draft/1":
        return [member["plan"] for member in draft.get("members") or [] if member.get("status") == "planned"]
    return [draft]


def _probe_default(groups) -> dict | None:
    """ABI and version of the external interpreter, when any selected record uses Python."""
    if not any(item.kind == "python" for _, requirements in groups for item in requirements):
        return None
    found = _probe_python("python3", {"python": {}, "variables": {}}, set())
    return found


def _select_profile(home, *, explicit, groups, probed, fixed) -> dict:
    native_groups = [requirements for _, requirements in groups if fixed or native(requirements)]
    allowed = _allowed(native_groups)
    specs = [
        item.detail["version"]
        for requirements in native_groups
        for item in requirements
        if item.kind == "python" and item.detail.get("kind") != "python" and item.detail.get("version")
    ]
    try:
        rows = _profile_rows(home) if native_groups or explicit else []
        saved = _saved_profile(home) if not explicit and native_groups else None
        error = None
    except ForgeError as exc:
        rows, saved, error = [], None, str(exc)
    described = [_describe(row, allowed, specs, probed) for row in rows]
    by_name = {row["name"]: (row, item) for row, item in zip(rows, described)}

    def publish(status, reason, chosen=None):
        return {
            "status": status,
            "reason": reason,
            "chosen": chosen,
            "public": {
                "name": None if chosen is None else chosen["name"],
                "status": status,
                "reason": reason,
                "candidates": [
                    {key: item[key] for key in ("name", "compatible", "reason", "target", "python", "abi")}
                    for item in described
                ],
            },
        }

    if error:
        return publish("blocked", error)
    if not native_groups and not explicit:
        return publish("unneeded", "No native dependency requires a Forge profile.")
    if allowed is not None and not allowed:
        return publish("incompatible", "The selected records do not accept a common profile.")
    if explicit:
        pair = by_name.get(explicit)
        if pair is None:
            return publish("unknown", f"Profile {explicit} is not in this Forge home. Run jforge profile check.")
        row, item = pair
        if not item["compatible"]:
            return publish("incompatible", item["reason"], row)
        return publish("explicit", f"Using profile {explicit} without changing the saved selection.", row)
    compatible = [row for row, item in zip(rows, described) if item["compatible"]]
    saved_row = next((row for row in compatible if row["name"] == saved), None)
    if saved and saved_row is None:
        row, detail = by_name.get(saved, (None, {}))
        return publish("incompatible", detail.get("reason") or f"Selected profile {saved} is missing. Run jforge profile check.", row)
    if saved_row is not None:
        return publish("selected", f"Using the current profile {saved_row['name']} without changing it.", saved_row)
    if len(compatible) == 1:
        row = compatible[0]
        return publish("unique", f"Profile {row['name']} is the only compatible profile. The saved selection is unchanged.", row)
    if len(compatible) > 1:
        names = ", ".join(row["name"] for row in compatible)
        return publish("ambiguous", f"Several profiles fit this closure: {names}. Pass --profile NAME. The saved selection is unchanged.")
    if not rows:
        return publish("absent", "No Forge profile is available. Run jforge profile check, then jforge profile create.")
    return publish("absent", "No compatible profile is available. Run jforge profile check.")


def _allowed(groups):
    lists = []
    for requirements in groups:
        for item in requirements:
            if item.kind == "profile":
                lists.append(set(item.detail.get("profiles") or []))
    if not lists:
        return None
    found = lists[0]
    for other in lists[1:]:
        found &= other
    return found


def _profile_rows(home):
    from ..unified_profiles import _instances, compatible, host

    current = host()
    rows = []
    for profile, data in _instances(home):
        host_problem = None
        try:
            compatible(data, current)
        except (ForgeError, KeyError, ValueError, TypeError) as exc:
            host_problem = f"Profile {data['id']} host or CPU target {data.get('target')}: {exc}"
        python = data.get("python") if isinstance(data.get("python"), dict) else {}
        target = data.get("target")
        machine = current.get("machine")
        reasons = []
        if host_problem:
            reasons.append(host_problem)
        if current["platform"] != "linux" and target and target != machine:
            reasons.append(f"CPU target {target} is not available on this host ({machine}).")
        if not host_problem:
            try:
                reasons.extend(_backend_problems(profile, data))
            except (ForgeError, KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
                reasons.append(f"Profile {data['id']} failed validation: {exc}")
        rows.append({
            "name": data["id"],
            "profile": profile,
            "data": data,
            "target": target,
            "preset": data.get("preset") or data["id"],
            "python": python,
            "reasons": reasons,
        })
    return rows


def _describe(row, allowed, specs, probed):
    reasons = list(row["reasons"])
    if allowed is not None and row["name"] not in allowed and row["preset"] not in allowed:
        reasons.append(
            "Profile " + row["name"] + " is outside the record constraint " + ", ".join(sorted(allowed)) + "."
        )
    version = (row["python"] or {}).get("version")
    for spec in specs:
        if not version or not _version_ok(str(version), spec):
            reasons.append(f"Profile Python {version or 'unknown'} does not satisfy {spec}.")
    # A package-only closure has no interpreter to compare. ABI applies only
    # when the selected closure actually probes Python.
    abi = (row["python"] or {}).get("abi")
    if probed is not None and abi:
        actual = probed.get("abi")
        if not actual:
            reasons.append(f"Profile Python ABI {abi} cannot be compared with the selected interpreter.")
        elif abi != actual:
            reasons.append(f"Profile Python ABI {abi} does not match the selected interpreter ABI {actual}.")
    unique = list(dict.fromkeys(reasons))
    return {
        "name": row["name"],
        "compatible": not unique,
        "reason": "; ".join(unique) if unique else "The profile host, backend, CPU target and Python binding match.",
        "target": row["target"],
        "python": version,
        "abi": abi or None,
    }


def _backend_problems(profile, data) -> list[str]:
    if data.get("status") != "ready":
        return [f"Profile {data['id']} is {data.get('status') or 'not ready'}."]
    backend = data.get("backend")
    marker = profile.root / ("homebrew.json" if backend == "homebrew" else "spack/backend.json")
    state_path = profile.root / "packages.json"
    if not marker.is_file() or not state_path.is_file():
        return [f"Package backend is incomplete for profile {data['id']}."]
    try:
        state = read_json(state_path)
    except ForgeError as exc:
        return [str(exc)]
    activation = state.get("activation")
    if not state.get(backend) or not isinstance(activation, str) or not Path(activation).is_file():
        return [f"Package activation is missing for profile {data['id']}."]
    from ..apt_profiles import validate_active
    if backend not in ("spack", "homebrew") or not (profile.root / "activate.sh").is_file():
        return [f"Invalid backend or missing profile activation for {data['id']}."]
    validate_active(profile)
    return []


def _saved_profile(home):
    from ..unified_profiles import selection

    return (selection(home) or {}).get("id")


def _profile_code(status: str) -> str:
    if status in {"ambiguous", "unknown", "incompatible", "blocked"}:
        return f"profile.{status}"
    return "profile.absent"


@dataclass
class _Pending:
    target: object
    packages: list
    apps: list
    excludes: list
    name: str
    source: str


def _process_groups(draft, requirements, fixed):
    """Split independent executable tools only. Explicit environments remain indivisible.

    A tool sharing a module with any other use is never isolated from that
    module's other dependencies. Explicit record-wide requirements apply to
    every subprocess. One joint solve still covers the underlying inventory.
    """
    if fixed or draft.get("environment", {}).get("form") != "inline":
        return [(None, requirements)]
    apps = [r for r in requirements if r.kind == "app" and r.detail.get("id")]
    if not any(r.detail.get("role") == "subject" for r in apps):
        return [(None, requirements)]
    groups = []
    for app in apps:
        key = app.detail["id"]
        if app.detail.get("role") != "tool":
            continue
        uses = [node["uses"] for node in draft["nodes"]
                if any(u["tool"] == key for u in node["uses"])]
        if uses and all(len(row) == 1 and row[0]["capability"] == "command" for row in uses):
            common = [r for r in requirements if not r.detail.get("id") and r.kind in NATIVE_KINDS]
            groups.append((key, [*common, app]))
    isolated = {key for key, _ in groups}
    main = [r for r in requirements if r.detail.get("id") not in isolated]
    return [(None, main), *groups]


def _collect_native(draft, requirements, *, project, home, selection, env_name, inventory, suffix=None):
    actions = []
    chosen = selection["chosen"]
    profile = None if chosen is None else chosen["profile"]
    managed = native(requirements) or bool(env_name)
    usable = selection["status"] in {"explicit", "selected", "unique"}
    # An explicit profile that does not fit is not a place to install software.
    # A pure-Python closure still reports that rejection instead of ignoring it.
    if not usable and (managed or selection["status"] != "unneeded"):
        reason = selection["reason"]
        code = _profile_code(selection["status"])
        actions.append(_gap(
            "blocked", "profile", selection["public"]["name"] or "profile",
            reason, _source(draft, "environment"), draft, code=code,
        ))
        for item in requirements:
            if item.kind not in {"package", "app", "exclude", "environment"}:
                continue
            actions.append(_gap(
                "blocked", _public_kind(item), item.name, reason, item.source, draft, code=code,
            ))
    elif managed and profile is not None:
        try:
            return _native_actions(draft, requirements, project=project, home=home, profile=profile,
                                   env_name=env_name, inventory=inventory, suffix=suffix)
        except ForgeError as exc:
            actions.append(_gap("blocked", "environment", env_name or draft["environment"].get("recipe", "environment"),
                                str(exc), _source(draft, "environment"), draft, code="environment.unmet"))
    return actions


def _record_plan(draft, requirements, *, actions, project, home, selection, env_name, install, inventory, probed):
    chosen = selection["chosen"]
    profile = None if chosen is None else chosen["profile"]
    managed = native(requirements) or bool(env_name)
    usable = selection["status"] in {"explicit", "selected", "unique"}
    actions.extend(_external_actions(
        draft, requirements, project=project, managed=managed, pending=any(item["action"] in ("build", "install") for item in actions),
        home=home, profile=profile if usable else None, env_name=env_name or _record_environment(actions), inventory=inventory, probed=probed,
    ))
    actions = _dedupe(actions)
    blocked = _blocked(actions, install=install)
    reasons = []
    for item in actions:
        if item["action"] == "blocked" or (not install and item["action"] in _PERFORMED):
            if item["reason"] not in reasons:
                reasons.append(item["reason"])
    return {
        "record": draft["source"]["name"],
        "plan": draft["selection"]["plan"],
        "cases": list(draft["selection"].get("cases") or []),
        "modules": list(draft.get("order") or []),
        "dependencies": [
            {"source": edge["source"], "target": edge["target"]}
            for edge in draft.get("edges") or []
        ],
        "tools": _tool_rows(draft, actions),
        "resources": _resource_rows(actions),
        "profile": None if chosen is None else chosen["name"],
        "environment": _record_environment(actions),
        "actions": actions,
        "blocked": blocked,
        "reasons": reasons,
    }


def _native_actions(draft, requirements, *, project, home, profile, env_name, inventory, suffix=None):
    packages = [item for item in requirements if item.kind == "package"]
    apps = [item for item in requirements if item.kind == "app"]
    excludes = [item for item in requirements if item.kind == "exclude"]
    recipe = next((item for item in requirements if item.kind == "environment" and item.detail.get("form") == "recipe"), None)
    variables = next((item for item in requirements if item.kind == "environment" and "variables" in item.detail), None)
    origin = str((project / draft["source"]["path"]).resolve())
    named = None
    if recipe:
        from .. import env_catalog, env_instances, env_transactions
        if reason := env_recipes.check_name(recipe.name):
            raise ForgeError(f"{recipe.name}: {reason}")
        if env_instances.exists(profile, recipe.name):
            record = env_instances.load(home, profile, recipe.name)
            base = env_transactions._accepted(profile, record)
            source = record["source"]
        elif getattr(inventory, "offline", False):
            source = env_catalog.entry(home, recipe.name, profile)
            base = env_catalog.recipe(home, source)
            source = {**source, "kind": "official"}
        else:
            base, source = env_catalog.source(home, profile, recipe.name)
        if source.get("kind") != "official":
            raise ForgeError(f"{recipe.name} is not the official environment requested by the record.")
        expected = recipe.detail.get("revision")
        if expected and expected != source.get("revision"):
            raise ForgeError(f"{recipe.name} requires revision {expected}, found {source.get('revision')}.")
        env_transactions._supported(profile, base)
        if not packages and not apps and not env_name:
            named = env_service.Declaration(base, source)
        for spec in base.packages:
            packages.append(Requirement("package", spec, recipe.source, recipe.record, {"spec": spec}))
        for app in base.apps:
            apps.append(Requirement("app", app["name"], recipe.source, recipe.record, app))
        for name in base.exclude:
            excludes.append(Requirement("exclude", name, recipe.source, recipe.record, {}))
        variables = Requirement("environment", "variables", recipe.source, recipe.record, {"variables": base.variables})
    if env_name:
        if env_name != "default":
            if problem := env_recipes.check_name(env_name):
                raise ForgeError(f"Invalid fixed environment name. {problem}")
        return _fixed_environment(
            draft, packages, apps, excludes, variables, home=home, profile=profile,
            env_name=env_name, origin=origin, inventory=inventory,
        )
    name = named.name if named else _env_name(draft["source"]["name"], draft["selection"]["plan"], suffix)
    return _planned_target(
        draft, name, packages=packages, apps=apps, excludes=excludes, variables=variables,
        home=home, profile=profile, origin=origin, inventory=inventory, named=named, tool=suffix,
    )


def _fixed_environment(draft, packages, apps, excludes, variables, *, home, profile, env_name, origin, inventory):
    """``--env`` is a fixed target. Gaps are blocked and the named environment is not edited."""
    source = _source(draft, "environment")
    record = draft["source"]["name"]
    try:
        declaration = _declaration(
            "verification-request", origin, packages, apps, excludes, variables, inventory=inventory,
        )
    except ForgeError as exc:
        return [_gap("blocked", "environment", env_name, str(exc), source, draft, code="environment.unmet")]
    row = inventory.inspect(home, profile, env_name)
    messages = [item["message"] for item in row.get("problems") or [] if item.get("message")]
    if not row.get("installed"):
        messages.append(f"Environment {env_name} is not installed in profile {profile.root.name}.")
    if row.get("ready") and declaration is not None:
        messages.extend(inventory.unmet(home, profile, env_name, declaration))
    if row.get("ready") and (packages or apps or excludes):
        messages.extend(_visibility_messages(draft, excludes, packages, apps, home, profile, env_name, inventory))
    if not row.get("ready") or messages:
        reason = " ".join(dict.fromkeys(messages)) or f"Environment {env_name} is not ready."
        actions = [_gap("blocked", "environment", env_name, reason, source, draft, code="environment.unmet")]
        for item in (*packages, *apps, *excludes):
            actions.append(_gap("blocked", _public_kind(item), item.name, reason, item.source, draft, code="environment.unmet"))
        return actions
    actions = [_item("reuse", "environment", env_name, f"Environment {env_name} already satisfies this record.", source, record, _env_binding(row), code="environment.ready")]
    actions.extend(_reused_software(draft, packages, apps, row))
    for item in excludes:
        actions.append(_item(
            "reuse", "exclude", item.name, f"{item.name} is not visible in {env_name}.",
            item.source, record, {"environment": env_name}, code="environment.ready",
        ))
    return actions


def _planned_target(draft, name, *, packages, apps, excludes, variables, home, profile, origin, inventory, named, tool):
    source = _source(draft, "environment")
    record = draft["source"]["name"]
    target = named or _declaration(name, origin, packages, apps, excludes, variables, inventory=inventory)
    if target is None:
        return _fixed_environment(draft, packages, apps, excludes, variables, home=home, profile=profile,
                                  env_name="default", origin=origin, inventory=inventory)
    if isinstance(inventory, ServiceInventory):
        if not named:
            # A readable, bounded name is not proof of ownership.
            owner = {"record": record, "plan": draft["selection"]["plan"], "tool": tool}
            target = env_service.Declaration(target.recipe, {**target.source, "binding": owner})
        inventory.remember(target)
    row = inventory.inspect(home, profile, target)
    changed = (row.get("installed") and row.get("source") == "project" and row.get("status") == "ready"
               and row.get("problems") and all(p.get("part") == "recipe" for p in row["problems"]))
    if row.get("installed") and not row.get("ready") and not changed:
        reason = " ".join(item["message"] for item in row.get("problems") or [] if item.get("message"))
        reason = reason or f"Environment {name} is installed but its record or activation entry is not usable."
        return [_gap("blocked", "environment", getattr(target, "name", name), reason, source, draft, code="environment.damaged")]
    if row.get("ready"):
        gaps = inventory.unmet(home, profile, getattr(target, "name", name), target)
        gaps.extend(_visibility_messages(draft, excludes, packages, apps, home, profile, target, inventory))
        if gaps:
            reason = " ".join(dict.fromkeys(gaps))
            return [_gap("blocked", "environment", getattr(target, "name", name), reason, source, draft, code="environment.unmet")]
        proven, missing = _prove(packages, apps, row)
        if not missing:
            actions = [_item(
                "reuse", "environment", getattr(target, "name", name),
                "The installed environment already meets this closure.",
                source, record, _env_binding(row), code="environment.ready",
            )]
            actions.extend(proven)
            return actions
        reason = "Recorded software has no usable prefix or receipt: " + ", ".join(missing) + "."
        return [_gap("blocked", "environment", getattr(target, "name", name), reason, source, draft, code="environment.damaged")]
    return _Pending(target, packages, apps, excludes, name, source)


def _declaration(name, origin, packages, apps, excludes, variables, *, inventory):
    """Inline needs for ``env_service.declare``.

    A record's ``environment.profiles`` list chooses a Forge profile. It is
    not copied here: ``declare`` only accepts built-in preset names, and the
    profile has already been selected.
    """
    needs = {}
    if packages:
        needs["packages"] = list(dict.fromkeys(item.detail.get("spec") or item.name for item in packages))
    if apps:
        combined = {}
        for item in apps:
            entry = combined.setdefault(item.name, {"name": item.name})
            for key in ("version", "set"):
                # A package selector constrains the member at binding time.
                if key == "version" and item.detail.get("package"):
                    continue
                if value := item.detail.get(key):
                    if entry.setdefault(key, value) != value:
                        raise ForgeError(f"Conflicting {key} requirements for {item.name}.")
        needs["apps"] = list(combined.values())
    if excludes:
        needs["exclude"] = list(dict.fromkeys(item.name for item in excludes))
    if variables is not None:
        needs["variables"] = variables.detail.get("variables") or {}
    if not any(needs.get(key) for key in ("packages", "apps", "variables")):
        return None
    return inventory.declare(name, origin, **needs)


def _actions_from_plan(draft, report, packages, apps, excludes, name, source):
    record = draft["source"]["name"]
    if not isinstance(report, dict) or report.get("error") or report.get("status") == "blocked" or not report.get("plans"):
        reason = ""
        if isinstance(report, dict):
            reason = report.get("error") or ""
            if report.get("hint"):
                reason = (reason + " " + report["hint"]).strip()
        reason = reason or "The environment planner could not produce a plan."
        problems = (report or {}).get("problems") or []
        paths = [p for p in problems if p.get("path") and p["path"][0] == name]
        if paths:
            reason = " ".join(dict.fromkeys(p["message"] for p in paths))
        elif problems:
            reason = f"{name} was not evaluated because another request stopped the batch."
        actions = [_gap("blocked", "environment", name, reason, source, draft, code="planner.unavailable")]
        for item in (*packages, *apps):
            related = [p for p in paths if item.name in p["path"][1:]]
            if related:
                detail = " ".join(dict.fromkeys(p["message"] for p in related))
                code = "planner.unavailable" if any(p["path"][-1] == item.name for p in related) else "planner.upstream"
            else:
                detail = f"{item.name} has no independent result because the environment plan stopped."
                code = "planner.unevaluated"
            actions.append(_gap("blocked", _public_kind(item), item.name, detail, item.source, draft, code=code))
        return actions
    plan = next((p for p in report["plans"] if p.get("name") == name), None)
    if plan is None:
        raise ForgeError(f"Missing environment plan for {name}.")
    check_changes({**report, "plans": [plan]}, packages)
    package_rows = {row.get("request"): row for row in plan.get("packages") or []}
    app_rows = {row.get("name"): row for row in plan.get("apps") or []}
    actions = []
    env_action = plan.get("action")
    if env_action == "reuse":
        actions.append(_item(
            "reuse", "environment", plan.get("name") or name,
            plan.get("reason") or "The installed environment already meets this closure.",
            source, record, {"name": plan.get("name") or name, "profile": report.get("profile")},
            code="environment.ready",
        ))
    elif env_action in ("install", "refresh"):
        actions.append(_item(
            "install", "environment", plan.get("name") or name,
            plan.get("reason") or "The environment is not installed. Preparing it would install this declaration.",
            source, record, None, code="environment.install",
            constraint={"source": plan.get("source")},
        ))
    else:
        actions.append(_gap(
            "blocked", "environment", plan.get("name") or name,
            plan.get("reason") or f"Environment action {env_action!r} is not a reuse or install.",
            source, draft, code="planner.unavailable",
        ))
    for item in packages:
        actions.append(_map_package(draft, item, package_rows.get(item.name) or package_rows.get(item.detail.get("spec"))))
    for item in apps:
        actions.append(_map_app(draft, item, app_rows.get(item.name)))
    for item in excludes:
        actions.append(_item(
            "reuse", "exclude", item.name,
            f"{item.name} is excluded from the planned environment.",
            item.source, record, None, code="environment.ready",
        ))
    return actions


def _map_package(draft, item, row):
    if not row:
        return _gap("blocked", "package", item.name, f"Package {item.name} is not in the environment plan.", item.source, draft, code="planner.unavailable")
    action = row.get("action")
    if action == "reuse":
        binding = {key: row[key] for key in ("request", "required_by") if key in row}
        prefix = row.get("prefix")
        if prefix and not Path(prefix).is_dir():
            return _gap("blocked", "package", item.name, f"Package {item.name} is marked reused but {prefix} is not a directory.", item.source, draft, code="environment.damaged")
        if prefix:
            binding["prefix"] = prefix
        return _item("reuse", "package", item.name, row.get("reason") or f"Package {item.name} is already installed.", item.source, draft["source"]["name"], binding or None, code="package.ready")
    if action == "install":
        return _item(
            "install", "package", item.name,
            row.get("reason") or f"Package {item.name} would be installed for this closure.",
            item.source, draft["source"]["name"],
            {"required_by": row.get("required_by") or []}, code="package.install",
        )
    return _gap("blocked", "package", item.name, row.get("reason") or f"Package action {action!r} is not reuse or install.", item.source, draft, code="planner.unavailable")


def _map_app(draft, item, row):
    if not row:
        return _gap("blocked", "app", item.name, f"App {item.name} is not in the environment plan.", item.source, draft, code="planner.unavailable")
    action = row.get("action")
    if action in {"reuse", "enable"}:
        root = row.get("prefix") or (row.get("root") if isinstance(row.get("root"), str) else None)
        if root and not Path(root).is_dir():
            return _gap("blocked", "app", item.name, f"App {item.name} is marked reused but {root} is not a directory.", item.source, draft, code="environment.damaged")
        binding = {key: row[key] for key in ("version", "artifact_id", "required_by") if row.get(key) is not None}
        if root:
            binding["root"] = root
        return _item("reuse", "app", item.name, row.get("reason") or f"App {item.name} already has a receipt.", item.source, draft["source"]["name"], binding or None, code="app.ready")
    if action in {"build", "rebuild", "resume", "install"}:
        # Version stays in the constraint so two versions do not collapse.
        # required_by is binding detail; the merged row still names every record.
        return _item(
            "build", "app", item.name,
            row.get("reason") or f"App {item.name} would be built for this closure.",
            item.source, draft["source"]["name"],
            {"required_by": row.get("required_by") or []}, code="app.build",
            constraint={"version": row.get("version")} if row.get("version") else None,
        )
    return _gap("blocked", "app", item.name, row.get("reason") or f"App action {action!r} is not reuse or build.", item.source, draft, code="planner.unavailable")


def _reused_software(draft, packages, apps, row):
    proven, missing = _prove(packages, apps, row)
    actions = list(proven)
    for name in missing:
        kind = "app" if any(item.name == name for item in apps) else "package"
        source = next(item.source for item in (*packages, *apps) if item.name == name)
        actions.append(_gap(
            "blocked", kind, name, f"{name} is not proven by a prefix or receipt in the selected environment.",
            source, draft, code="environment.damaged",
        ))
    return actions


def _bundle_binding(resolved, item):
    """Bind an environment's package set, never an implicit executable or app version."""
    if any(item.detail.get(key) for key in ("kind", "entry", "version", "package")):
        return None
    rows = [b for b in resolved.get("bundles", []) if b["name"] == item.name]
    if len(rows) != 1:
        return None
    bundle, = rows
    if not bundle.get("run_id") or not bundle.get("recipe_sha256") or not bundle.get("requests"):
        return None
    # The environment inventory has already verified the native closure.
    # Prove the direct requests against this set alone, including their hashes.
    nodes = {node["hash"]: node for node in bundle["nodes"] if node.get("hash")}
    if len(nodes) != len(bundle["nodes"]):
        return None
    roots = {}
    for request in bundle["requests"]:
        node = nodes.get(request.get("hash"))
        if (not node or node["name"] != request.get("name") or not node.get("prefix")
                or roots.get(node["name"], node["hash"]) != node["hash"]
                or not Path(node["prefix"]).is_dir()):
            return None
        roots[node["name"]] = node["hash"]
    return {"run_id": bundle["run_id"], "recipe_sha256": bundle["recipe_sha256"], "packages": roots}


def _prove(packages, apps, row):
    resolved = row.get("resolved") or {}
    nodes = []
    for group in [resolved.get("packages") or {}, *(resolved.get("bundles") or [])]:
        nodes.extend(group.get("nodes") or [])
    installed = {node.get("name"): node for node in nodes if node.get("name")}
    app_rows = {item.get("name"): item for item in resolved.get("apps") or [] if item.get("name")}
    proven, missing = [], []
    for item in packages:
        node = installed.get(item.name) or installed.get(_spec_name(item.name))
        prefix = None if node is None else node.get("prefix") or node.get("path")
        if node is None or not prefix or not Path(prefix).is_dir():
            missing.append(item.name)
            continue
        if item.detail.get("entry") and not executable(prefix, item.detail["entry"]):
            missing.append(item.name)
            continue
        if item.detail.get("version") and not _version_ok(str(node.get("version") or ""), item.detail["version"]):
            missing.append(item.name)
            continue
        proven.append(_item(
            "reuse", "package", item.name,
            f"Package {item.name} is installed at {prefix}.",
            item.source, item.record,
            {"prefix": prefix, "version": node.get("version"), "name": node.get("name")},
            code="package.ready",
        ))
    for item in apps:
        if member := item.detail.get("package"):
            from .binding import bundle_member
            node = bundle_member(resolved, item.name, member)
            prefix = (node or {}).get("prefix")
            if (not prefix or not Path(prefix).is_dir()
                    or item.detail.get("entry") and not executable(prefix, item.detail["entry"])
                    or item.detail.get("version") and not _version_ok(node.get("version", ""), item.detail["version"])):
                missing.append(item.name)
            else:
                proven.append(_item("reuse", "app", item.name, f"Bundle {item.name} provides {member}.",
                                    item.source, item.record, {"prefix": prefix, "package": member}, code="app.ready"))
            continue
        found = app_rows.get(item.name)
        if found is None and (binding := _bundle_binding(resolved, item)):
            proven.append(_item("reuse", "app", item.name, f"Package set {item.name} is verified.",
                                item.source, item.record, binding, code="app.ready"))
            continue
        root = None if found is None else found.get("prefix") or (found.get("root") if isinstance(found.get("root"), str) else None)
        receipt = found.get("receipt") if found else None
        artifact = found.get("artifact_id") if found else None
        if found is None or not root or not Path(root).is_dir():
            missing.append(item.name)
            continue
        if item.detail.get("entry") and not executable(root, item.detail["entry"]):
            missing.append(item.name)
            continue
        if not artifact or not (receipt and Path(receipt).is_file()):
            missing.append(item.name)
            continue
        if item.detail.get("version") and found.get("version") != item.detail["version"]:
            missing.append(item.name)
            continue
        proven.append(_item(
            "reuse", "app", item.name,
            f"App {item.name} is installed at {root}.",
            item.source, item.record,
            {"root": root, "version": found.get("version"), "artifact_id": artifact, "receipt": receipt},
            code="app.ready",
        ))
    return proven, missing


def _visibility_messages(draft, excludes, packages, apps, home, profile, target, inventory):
    visible = inventory.visible(home, profile, target)
    if visible is None:
        return []
    declared = {_spec_name(item.name) for item in packages}
    declared.update(item.name for item in apps)
    messages = []
    for item in excludes:
        if item.name in visible:
            messages.append(f"{item.name} is excluded but visible in the selected environment.")
    for name in sorted(set(visible) - declared - {item.name for item in excludes}):
        messages.append(f"{name} is visible in the selected environment but this record does not declare it.")
    return messages


def _external_actions(draft, requirements, *, project, managed, pending, home, profile, env_name, inventory, probed):
    actions = []
    python_items = [item for item in requirements if item.kind == "python"]
    modules = [item for item in requirements if item.kind == "module"]
    if python_items or modules:
        interpreters = [item for item in python_items if item.detail.get("kind") == "command"]
        requirements_only = [item for item in python_items if not item.detail.get("kind")]
        for interpreter in interpreters or [None]:
            candidates = requirements_only + ([interpreter] if interpreter else [])
            selected = [item for item in modules if not item.detail.get("tool") or (
                interpreter and item.detail["tool"] == interpreter.detail["id"])]
            if candidates:
                actions.extend(_python_actions(draft, candidates, selected, probed))
        for item in python_items:
            if item.detail.get("kind") != "python":
                continue
            tool = next(row for row in draft["tools"] if row["id"] == item.detail["id"])
            found = _bind_tool(tool, draft, project)
            reason = found.get("message") or next(iter(found.get("unavailable", {}).values()), "")
            actions.append(_item("blocked" if reason else "reuse", "python", item.name,
                                 reason or f"Verified distribution {item.name} {found['version']}.",
                                 item.source, item.record, _python_binding(found),
                                 code=found.get("code", "python.module" if reason else "python.ready")))
    for item in requirements:
        if item.kind == "command":
            actions.append(_command_action(
                draft, item, managed=managed, pending=pending, home=home, profile=profile,
                env_name=env_name, inventory=inventory,
            ))
        elif item.kind == "distribution":
            actions.append(_distribution_action(draft, item, project))
        elif item.kind == "resource":
            actions.append(_resource_action(draft, item, project))
        elif item.kind == "source":
            actions.append(_gap(
                "blocked", "source", item.name,
                "A source checkout is not prepared by the inventory.",
                item.source, draft, code="software.unsupported",
            ))
        elif item.kind == "archive":
            tool = next(row for row in draft["tools"] if row["id"] == item.detail["id"])
            found = _bind_tool(tool, draft, project)
            code = found.get("code", "software.ready")
            action = "reuse" if found.get("status") == "verified" else (
                "download" if code == "resource.download" else "blocked")
            actions.append(_item(action, "archive", item.name,
                                 found.get("message") or "Verified archive and entry.",
                                 item.source, item.record, found if action == "reuse" else None, code=code))
    return actions


def _python_actions(draft, python_items, modules, probed):
    record = draft["source"]["name"]
    command = "python3"
    for item in python_items:
        if item.detail.get("kind") == "command":
            command = item.name
            break
    requested = {item.name for item in modules}
    for item in python_items:
        requested.update(item.detail.get("modules") or [])
    specs = [item.detail["version"] for item in python_items if item.detail.get("version")]
    env = {"python": {"version": specs[0] if len(specs) == 1 else None, "modules": []}, "variables": {}}
    # Required modules stay in the optional probe set so a missing import does
    # not hide the interpreter that was actually selected.
    found = probed if command == "python3" and probed is not None else _probe_python(command, env, set())
    source = python_items[0].source if python_items else (modules[0].source if modules else _source(draft, "python"))
    if found.get("executable") is None and found.get("status") != "verified":
        reason = found.get("message") or f"Command {command!r} was not found."
        actions = [_gap("blocked", "python", command, reason, source, draft, code="python.missing")]
        for item in modules:
            actions.append(_gap("blocked", "module", item.name, reason, item.source, draft, code="python.module"))
        return actions
    unavailable = dict(found.get("unavailable") or {})
    # Probe the requested modules against this interpreter without installing them.
    if requested:
        checked = _probe_python(command, env, requested)
        if checked.get("executable"):
            found = {**found, **{key: checked[key] for key in checked if key in {"sources", "unavailable", "abi", "version", "executable", "interpreter_digest", "digest"}}}
            unavailable = dict(checked.get("unavailable") or {})
        elif checked.get("message"):
            for name in requested:
                unavailable.setdefault(name, checked["message"])
    binding = _python_binding(found)
    version_reason = None
    for spec in specs:
        actual = found.get("python_version") or found.get("version")
        if not actual or not _version_ok(str(actual), spec):
            version_reason = found.get("message") or f"Python version {actual} does not satisfy {spec}."
    if version_reason:
        python_action = _gap("blocked", "python", command, version_reason, source, draft, code="python.version", binding=binding)
    else:
        python_action = _item(
            "reuse", "python", command,
            f"Selected interpreter {binding.get('executable')} {binding.get('version')} satisfies this closure.",
            source, record, binding, code="python.ready",
        )
    actions = [python_action]
    for item in modules:
        origin = (found.get("sources") or {}).get(item.name)
        if item.name in unavailable or not origin:
            actions.append(_gap(
                "blocked", "module", item.name,
                unavailable.get(item.name) or f"Module {item.name!r} is not installed in the selected interpreter.",
                item.source, draft, code="python.module",
                binding={"executable": binding.get("executable")},
            ))
        else:
            actions.append(_item(
                "reuse", "module", item.name,
                f"Module {item.name} comes from {origin.get('origin')}.",
                item.source, record,
                {"origin": origin.get("origin"), "digest": origin.get("digest"), "executable": binding.get("executable")},
                code="python.ready",
            ))
    return actions


def _python_binding(found) -> dict:
    keys = ("executable", "version", "python_version", "prefix", "abi", "interpreter_digest", "digest", "path")
    return {key: found[key] for key in keys if found.get(key)}


def _command_action(draft, item, *, managed, pending, home, profile, env_name, inventory):
    if item.detail.get("version"):
        return _gap(
            "blocked", "command", item.name,
            f"Command {item.name!r} has a version constraint that a matching name does not prove.",
            item.source, draft, code="command.unproven",
        )
    if not managed:
        found = shutil.which(item.name)
        if not found:
            return _gap("blocked", "command", item.name, f"Command {item.name!r} was not found on PATH.", item.source, draft, code="command.missing")
        return _item(
            "reuse", "command", item.name,
            f"External command {item.name} is {found}.",
            item.source, draft["source"]["name"],
            {"path": found, "digest": _safe_digest(found)},
            code="command.ready",
        )
    prefixes = inventory.prefixes(home, profile, env_name) if profile is not None else None
    if pending and not prefixes:
        return _item("install", "command", item.name, "Verify this command after preparing the declared software.",
                     item.source, item.record, None, code="command.pending")
    if not prefixes:
        outside = shutil.which(item.name)
        reason = f"Command {item.name!r} is not published by the selected environment."
        if outside:
            reason += f" {outside} is on PATH and does not count."
        return _gap("blocked", "command", item.name, reason, item.source, draft, code="command.outside")
    found = _command_in(item.name, prefixes)
    outside = shutil.which(item.name)
    if found is None:
        reason = f"Command {item.name!r} is not in the selected environment."
        if outside:
            reason += f" {outside} is on PATH and does not count."
        return _gap("blocked", "command", item.name, reason, item.source, draft, code="command.outside")
    path = str(found)
    return _item(
        "reuse", "command", item.name,
        f"Command {item.name} is {path} in the selected environment.",
        item.source, draft["source"]["name"],
        {"path": path, "digest": _safe_digest(path)},
        code="command.ready",
    )


def _command_in(name, prefixes):
    if Path(name).name != name:
        return None
    for prefix in prefixes:
        root = Path(prefix)
        for candidate in (root / name, root / "bin" / name):
            if candidate.is_file() and os.access(candidate, os.X_OK) and candidate.resolve().is_relative_to(root.resolve()):
                return candidate
    return None


def _distribution_action(draft, item, project):
    tool = {
        "name": item.name,
        "package": item.detail.get("package"),
        "version": item.detail.get("version"),
    }
    found = _probe_package(tool, project)
    if found.get("status") == "verified":
        binding = {
            key: found[key]
            for key in ("version", "digest", "origin", "prefix", "editable", "entries", "modules")
            if key in found
        }
        return _item(
            "reuse", "package", item.name,
            f"Distribution {item.name} {found.get('version')} is at {found.get('origin') or found.get('prefix')}.",
            item.source, draft["source"]["name"], binding, code="package.ready",
            constraint={"scope": "project"},
        )
    return _gap(
        "blocked", "package", item.name,
        found.get("message") or f"Distribution {item.name} is not in the project.",
        item.source, draft, code=found.get("code") or "software.missing",
        constraint={"scope": "project"},
    )


def _resource_action(draft, item, project):
    found = _bind_resource(item.detail, project)
    if found.get("status") == "verified":
        artifact = found["artifact"]
        return _item("reuse", "resource", item.name, f"Resource {item.name} matches the declared bytes.",
                     item.source, item.record, {"path": artifact["path"], "digest": found["digest"],
                     "size": artifact["size"]}, code="resource.ready")
    if found.get("code") == "resource.download":
        form = item.detail["form"]
        return _item("download", "resource", item.name, found["message"], item.source, item.record,
                     None, code="resource.download", constraint={"form": form, "locator": item.detail[form],
                     "sha256": item.detail.get("sha256")})
    return _gap("blocked", "resource", item.name, found["message"], item.source, draft,
                code=found["code"], binding={"digest": found["digest"]} if found.get("digest") else None)


def _env_binding(row) -> dict:
    binding = {"name": row.get("name"), "status": row.get("status"), "identity": row.get("identity")}
    return {key: value for key, value in binding.items() if value}


def _spec_name(spec: str) -> str:
    return re.split(r"[@+~% ]", spec, maxsplit=1)[0]


def _env_name(record: str, plan: str, suffix: str | None = None) -> str:
    """Keep each component visible, sharing space between long components."""
    parts = [re.sub(r"[^a-z0-9]+", "-", part.lower()).strip("-")
             for part in (record, plan, suffix) if part]
    parts = list(filter(None, parts))
    if not parts or not parts[0][0].isalpha() or "-".join(parts) in env_recipes.RESERVED:
        parts.insert(0, "plan")
    budget = env_recipes.MAX_NAME_LENGTH - (len(parts) - 1)
    # Accommodate short names first. Preserve both ends of long identifiers
    # so roles differing at the end of a common stem stay distinguishable.
    for remaining, index in enumerate(sorted(range(len(parts)), key=lambda i: len(parts[i]))):
        limit = budget // (len(parts) - remaining)
        part = parts[index]
        if len(part) > limit:
            left = limit // 2
            parts[index] = part[:left].rstrip("-") + "-" + part[-(limit - left - 1):].lstrip("-")
        budget -= len(parts[index])
    return "-".join(parts)


def _source(draft, field):
    return f"{draft['source'].get('path') or draft['source']['name']}#{field}"


def _public_kind(item: Requirement) -> str:
    if item.kind == "distribution":
        return "package"
    return item.kind


def _gap(action, kind, name, reason, source, draft, *, code, binding=None, constraint=None):
    record = draft["source"]["name"] if isinstance(draft, dict) else draft
    return _item(action, kind, name, reason, source, record, binding, code=code, constraint=constraint)


def _item(action, kind, name, reason, source, record, binding, *, code, constraint=None):
    if action not in ACTIONS:
        raise ValueError(f"Unknown preparation action {action!r}.")
    row = {
        "action": action,
        "kind": kind,
        "name": name,
        "reason": reason,
        "source": source,
        "record": record,
        "code": code,
        "binding": binding,
    }
    if constraint:
        row["constraint"] = constraint
    return row


def _dedupe(actions):
    merged, seen = [], set()
    for item in actions:
        key = (item["action"], item["kind"], item["name"], item["source"], item["reason"])
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return merged


def _merge(actions):
    merged, index = [], {}
    for item in actions:
        key = (
            item["action"], item["kind"], item["name"], item["reason"],
            _stable(item.get("constraint")),
        )
        current = index.get(key)
        if current is None:
            current = {
                **item,
                "sources": [item["source"]],
                "records": [item["record"]],
            }
            index[key] = current
            merged.append(current)
            continue
        if item["source"] not in current["sources"]:
            current["sources"].append(item["source"])
        if item["record"] not in current["records"]:
            current["records"].append(item["record"])
        current["source"] = "; ".join(current["sources"])
    return merged


def _stable(value):
    if not value:
        return ""
    import json
    return json.dumps(value, sort_keys=True, default=str)


def _blocked(actions, *, install: bool) -> bool:
    for item in actions:
        if item["action"] == "blocked":
            return True
        if not install and item["action"] in _PERFORMED:
            return True
    return False


def _tool_rows(draft, actions):
    rows = []
    for tool in draft.get("tools") or []:
        matched = [item for item in actions if item["source"].endswith(f"#tools/{tool['id']}")]
        status = "verified" if matched and all(item["action"] == "reuse" for item in matched) else "blocked"
        rows.append({"name": tool["name"], "status": status})
    return rows


def _resource_rows(actions):
    rows = []
    for item in actions:
        if item["kind"] != "resource":
            continue
        rows.append({
            "id": item["name"],
            "status": "verified" if item["action"] == "reuse" else "blocked",
            "code": None if item["action"] == "reuse" else item["code"],
        })
    return rows


def _record_environment(actions):
    for item in actions:
        if item["kind"] == "environment":
            return item["name"]
    return None


def _environment_summary(records):
    names = [record["environment"] for record in records if record.get("environment")]
    unique = list(dict.fromkeys(names))
    if not unique:
        return {"name": None, "form": "unspecified", "status": "unneeded", "reason": "This closure declares no managed environment."}
    if len(unique) == 1:
        return {"name": unique[0], "form": "planned", "status": "checked", "reason": f"Environment {unique[0]} is planned for the selected closure."}
    return {
        "name": None, "form": "planned", "status": "per-record",
        "reason": "Each record keeps its own environment: " + ", ".join(unique) + ".",
    }


def _problem(message):
    return {"part": "record", "state": "broken", "message": message, "hint": None}


def _safe_digest(path):
    try:
        return file_digest(path)
    except OSError:
        return None
