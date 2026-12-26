"""Install, upgrade, release and repair environments. Each one is committed on its own.

The order of locks and the recovery rules are in Jarvis-Books
Docs/Jarvis-Forge/ENV_RECIPE_DESIGN.md, section 事务与恢复.
"""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path

from . import app_dependencies, build_apps, build_checks, builds
from . import env_catalog as catalog, env_instances as instances, env_pins, env_plans, env_recipes, env_requests
from . import unified_profiles as profiles
from .package_operations import _inside, operation
from .paths import directory_lock
from .storage import ForgeError, digest, fingerprint, now, read_json, write_json, write_text

JOURNAL = "transaction.json"
ACTIONS = ("env-install", "env-upgrade", "env-remove")


# --- which environments a command means ---------------------------------------


def _accepted(profile, record):
    """The recipe that was accepted at installation. An edited copy is the user's text, so it stops here."""
    name, file = record["name"], instances.directory(profile, record["name"]) / instances.RECIPE
    if file.is_symlink() or file.exists() and (not file.is_file() or digest(file) != record["source"]["sha256"]):
        raise ForgeError(
            f"The managed recipe of {name} was edited: {file}. Your text is kept.",
            hint=f"Copy it to a directory of your own, run jforge env remove {name}{instances.option(profile)}, "
                 "then install your copy.")
    recipe = env_recipes.parse(record["source"].get("text", "").encode("utf-8"), file)
    if recipe.digest != record["source"]["sha256"]:
        raise ForgeError(f"The record of environment {name} does not contain its recipe.", code=1,
                         hint=f"jforge env remove {name}{instances.option(profile)}")
    return recipe


def _supported(profile, recipe):
    data = profiles.record(profile)
    preset = data.get("preset") or data["name"]
    if recipe.profiles and preset not in recipe.profiles:
        raise ForgeError(f"Environment {recipe.name} supports profiles {', '.join(recipe.profiles)}. "
                         f"The current profile is {profile.root.name}.",
                         details={"supported_profiles": list(recipe.profiles)})


def _with_text(recipe, source):
    return {**source, "sha256": recipe.digest, "request": recipe.identity, "text": recipe.text}


def _waiting(profile, name):
    """The row of an environment whose last change is half done; its files say nothing until they are restored."""
    return {"name": name, "reason": "An earlier change did not finish.",
            "hint": "The next install, upgrade or remove without --dry-run undoes it first."}


def _install_target(base, profile, reference):
    from .env_service import Declaration

    if isinstance(reference, Declaration):
        return _named_target(base, profile, reference.recipe, reference.source)
    reference = str(reference)
    if reference in interrupted(profile):
        return _waiting(profile, reference)
    if not env_recipes.is_path(reference) and instances.exists(profile, reference):
        record = instances.load(base, profile, reference)
        return env_plans.Target(_accepted(profile, record), dict(record["source"]), record)
    if not env_recipes.is_path(reference) and instances.script_exists(base, reference):
        raise ForgeError(f"{reference} is a registered shell script. There is nothing to install.",
                         hint=f"jforge env use {reference}")
    return _named_target(base, profile, *catalog.source(base, profile, reference))


def _named_target(base, profile, recipe, source):
    """Join one recipe and its source with the environment that is installed under its name."""
    _supported(profile, recipe)
    if recipe.name in interrupted(profile):
        return _waiting(profile, recipe.name)
    record = None
    if instances.exists(profile, recipe.name):
        record = instances.load(base, profile, recipe.name)
        _accepted(profile, record)
        instances.check_source(profile, record, source)
    else:
        instances.check_new_recipe(base, recipe.name)
        folder = instances.directory(profile, recipe.name)
        if folder.exists() and any(folder.iterdir()):
            raise ForgeError(f"{folder} holds files that no environment owns. They are kept.",
                             hint="Move them away, then run the same command again.")
    return env_plans.Target(recipe, _with_text(recipe, source), record)


def _collect(references, find):
    """Resolve every name first, so one answer lists everything that is wrong."""
    problems, found = [], {}
    for reference in references:
        try:
            target = find(reference)
        except ForgeError as exc:
            problems.append(build_checks.failure((getattr(reference, "name", None) or str(reference),), exc))
            continue
        name = target.recipe.name if isinstance(target, env_plans.Target) else target["name"]
        if name in found:
            problems.append(build_checks.Problem((str(reference),), f"Environment {name} is listed twice in this command."))
        found[name] = target
    build_checks.report(problems)
    return list(found.values())


def _known(profile, name):
    """Explain a name that upgrade and remove cannot work on."""
    if name in {instances.DEFAULT, "apt"}:
        raise ForgeError("default follows the direct apt and build requests of the profile.",
                         hint="Use jforge apt upgrade, jforge build upgrade, jforge apt remove or jforge build remove.")
    if name.startswith(instances.SCRIPT) or not instances.exists(profile, name):
        if name.startswith(instances.SCRIPT) or instances.script_exists(profiles.base_home(profile), name):
            raise ForgeError(f"{name} is a registered shell script, not an installed environment.",
                             hint=f"jforge env add {name.removeprefix(instances.SCRIPT)} --shell FILE --replace")
        raise ForgeError(f"No environment named {name} is installed in profile {profile.root.name}.",
                         hint=f"jforge env list{instances.option(profile)}")


def _upgrade_target(base, profile, name, *, named):
    if name in interrupted(profile):
        return _waiting(profile, name)
    _known(profile, name)
    record = instances.load(base, profile, name)
    source = record["source"]
    if source["kind"] == "project":
        if named:
            raise ForgeError(f"{name} belongs to a verification project: {source['path']}.",
                             hint="Change the project file and run the project again.")
        return {"name": name, "reason": "Its verification project updates it.", "hint": None}
    if source["kind"] != "official":
        own = f"jforge env install {source.get('path')}{instances.option(profile)}"
        if named:
            raise ForgeError(f"{name} is installed from your own recipe. Upgrade reads the official catalog.", hint=own)
        return {"name": name, "reason": "Installed from your own recipe.", "hint": own}
    if catalog.index(base) is not None and name not in {row["id"] for row in catalog.entries(base)}:
        return {"name": name, "reason": "The official catalog no longer lists it. It stays installed.", "hint": None}
    _accepted(profile, record)
    recipe, row = catalog.acquire(base, name, profile)
    return env_plans.Target(recipe, _with_text(recipe, {
        "kind": "official", "name": name, "revision": row["revision"], "path": str(catalog._cached(base, row)),
        "resources": catalog.check_resources(base, profile, row)}), record, upgrade=True)


# --- install and upgrade -------------------------------------------------------


def install(base, profile, references, **options):
    return _apply(base, profile, "env-install",
                  lambda: _collect(references, lambda item: _install_target(base, profile, item)), **options)


def upgrade(base, profile, names, **options):
    return _apply(base, profile, "env-upgrade", lambda: _collect(
        names or instances.names(profile), lambda item: _upgrade_target(base, profile, item, named=bool(names))), **options)


def _plans(base, profile, targets, *, reselect=(), stack=None):
    """Plan every target against the same inventory, then report all problems at once."""
    planner, plans, changes = _compatible(base, profile, targets, reselect)
    if stack is not None:
        stack.enter_context(planner.batch.executing())
    if reselect and plans:
        plans[0].reselected = planner.batch.result.get("reselected", [])
    return plans, changes


def _compatible(base, profile, targets, reselect):
    """Try alternative application bindings only on evidence of incompatibility."""
    from collections import deque

    pending = deque([{}])
    visited = set()
    first = None
    while pending:
        excluded = pending.popleft()
        planner = env_plans.Planner(base, profile)
        planner.excluded = excluded
        plans = [plan for target in targets if (plan := planner.plan(target))]
        if first is not None and (planner.problems or len(plans) != len(targets)):
            continue
        planner.report()
        state = tuple((p.name, env_plans.signature(p.choices)) for p in plans)
        if state in visited:
            continue
        if len(visited) >= 32:
            raise ForgeError("Application search stopped after 32 combinations.",
                             hint="Select explicit versions in the environment recipe.",
                             details=first.details) from first
        visited.add(state)
        try:
            changes = planner.packages(plans, reselect=reselect)
            planner.report()
            return planner, plans, changes
        except ForgeError as exc:
            # A transport failure, missing evidence or solver crash cannot
            # justify silently choosing a different release.
            if not planner.problems and not exc.details.get("locked_differences"):
                raise
            first = first or exc
        for name, choice in state:
            if choice:
                pending.append({**excluded, name: {*excluded.get(name, ()), choice}})
    raise first


def _notes(profile, plan):
    """An edited working copy never changes an installed environment by itself."""
    if plan.target.record is None or plan.target.upgrade:
        return {}
    copy = catalog.working_copy(profile, plan.name)
    used = plan.target.source.get("path") == copy["path"] if copy else True
    if copy and copy["edited"] and (not used or digest(Path(copy["path"])) != plan.target.source["sha256"]):
        return {"note": f"Your edited copy is not installed: {copy['path']}",
                "hint": f"jforge env install {Path(copy['path']).parent}{instances.option(profile)}"}
    return {}


def _selected(base, profile, name):
    """Tell whether new shells of this host load this environment."""
    try:
        choice = instances.choice(base)
    except ForgeError:
        return False
    return choice["type"] == "recipe" and choice["name"] == name and choice["profile"] == profile.root.name


def _apply(base, profile, command, gather, *, dry_run=False, confirm=None, verbose=False, as_json=False,
           progress=None, reselect=()):
    from .apt_profiles import using_profile, validate_active

    validate_active(profile)
    with using_profile(base, profile):
        if not dry_run and interrupted(profile):
            with build_apps.locked(profile):
                recover(base, profile)
        found = gather()  # A missing catalog is downloaded here, before any lock is taken.
        env_plans.fetch_recipes(base, profile, _targets(found))
        if dry_run:
            plans, changes = _plans(base, profile, _targets(found), reselect=reselect)
            return _report(base, profile, plans, changes, _skipped(found), dry_run=True)
        with build_apps.locked(profile), ExitStack() as stack:
            recover(base, profile)
            found = gather()
            plans, changes = _plans(base, profile, _targets(found), reselect=reselect, stack=stack)
            report = _report(base, profile, plans, changes, _skipped(found), dry_run=False)
            active = [plan for plan in plans if plan.action != "reuse"]
            if not active:
                return report
            if confirm:
                confirm(report)
            rows = [row for plan in active for row in plan.builds]
            build_apps._preflight(base, profile, rows, minimum=1 if any(changes.values()) else 2)
            show = _Deviations(changes, rows, confirm)
            committed = report["committed"]
            for index, plan in enumerate(active):
                try:
                    if index:  # The environments before this one changed the inventory.
                        planner = env_plans.Planner(base, profile)
                        planner.expected = plan.choices
                        plan = planner.plan(plan.target)
                        planner.report()
                    row = _install(base, profile, command, plan, changes, show,
                                   verbose=verbose, as_json=as_json, progress=progress)
                except ForgeError as exc:
                    raise _after(base, profile, exc, committed, [item.name for item in active[index + 1:]], report)
                committed.append(row)
                report["reload"] = report["reload"] or row.pop("reload")
                if row["cleanup_error"]:
                    report["cleanup_error"] = row["cleanup_error"]
            return report


def _targets(found):
    return [item for item in found if isinstance(item, env_plans.Target)]


def _skipped(found):
    return [item for item in found if not isinstance(item, env_plans.Target)]


def _report(base, profile, plans, changes, skipped, *, dry_run):
    entry = None
    if len(plans) == 1:
        entry = str(instances.directory(profile, plans[0].name) / instances.ENTRY)
    return {"status": "planned" if dry_run else "passed", "dry_run": dry_run, "profile": profile.root.name,
            "plans": [{**plan.report(), **_notes(profile, plan), "selected": _selected(base, profile, plan.name)}
                      for plan in plans],
            "changes": changes, "skipped": skipped, "committed": [], "activation": entry, "cleanup_error": None,
            "reselected": [row for plan in plans for row in plan.reselected],
            "pending_recovery": interrupted(profile), "reload": False}


class _Deviations:
    """Show a nested plan only when it replaces or removes something the displayed plan did not name."""

    def __init__(self, changes, rows, confirm):
        self.known = {(row["name"], row["version"]) for key in ("rebuild", "remove") for row in changes[key]}
        self.known |= {(row["name"], row["version"]) for row in rows if row["action"] in {"rebuild", "resume"}}
        self.confirm = confirm

    def __call__(self, plan):
        extra = [row for key in ("rebuild", "remove") for row in plan.get(key, [])
                 if (row["name"], row.get("version")) not in self.known]
        if extra and self.confirm:
            self.confirm(plan)


def _after(base, profile, error, committed, pending, report):
    """Say what is already committed. Finished packages and apps are found again by the same command."""
    option = instances.option(profile)
    names = [row["name"] for row in committed]
    error.details = {**error.details, "committed_envs": names, "pending_envs": pending}
    hints = [error.hint] if error.hint else []
    if names:
        hints.append("These environments are already updated: " + ", ".join(names) + ".")
    if report["reload"]:
        hints.append(f"Load the updated environment: jforge env use {instances.choice(base)['name']}")
    hints.append(f"Run the same command again to continue. Finished packages and apps are used again ({option.strip()}).")
    error.hint = "\n".join(hints)
    return error


def _install(base, profile, command, plan, changes, show, *, verbose, as_json, progress):
    """Prepare the software of one environment, bind it and publish the result."""
    name, record = plan.name, plan.target.record
    request = {"environment": name, "source": {key: value for key, value in plan.target.source.items() if key != "text"},
               "recipe": plan.target.recipe.request, "previous_generation": record["generation"] if record else None}
    with operation(profile, command, request) as (directory, result):
        result["environment"] = name
        write_json(directory / "plan.json", {"schema_version": 1, **plan.report(), "changes": changes})
        with env_requests.requested_by(plan.request):
            packages = _packages(profile, plan, show, result, verbose=verbose, as_json=as_json)
            bundles = _build(base, profile, plan, show, result, verbose=verbose, as_json=as_json, progress=progress)
        candidate = _bind(base, profile, plan, packages, bundles, directory)
        if rows := instances.binding_problems(base, profile, candidate):
            raise ForgeError(f"Environment {name} does not hold after its installation:\n"
                             + "\n".join("- " + row["message"] for row in rows), code=1, details={"problems": rows})
        published = _publish(base, profile, directory, candidate, record)
        result.update(generation=candidate["generation"], identity=candidate["identity"])
        published["cleanup_error"] = _describe(profile) or published["cleanup_error"]
        changed = record is None or record["identity"] != candidate["identity"] or published["restored"]
        return {"name": name, "action": plan.action, "generation": candidate["generation"],
                "identity": candidate["identity"], "path": str(instances.directory(profile, name) / instances.ENTRY),
                "operation": directory.name, "cleanup_error": published["cleanup_error"],
                "reload": changed and _selected(base, profile, name)}


def _describe(profile):
    """Write the readable profile description; the commit before it stays valid whatever happens here."""
    try:
        profiles.sync_definition(profile)
    except (ForgeError, OSError) as exc:
        return f"profile.yaml: {exc}"
    return None


def _packages(profile, plan, show, result, *, verbose, as_json):
    """Install the direct packages and return exactly what their requests selected."""
    specs = [row["request"] for row in plan.packages if row["direct"]]
    if not specs:
        return {"requests": [], "nodes": [], "modifications": []}
    from . import homebrew_backend, spack_backend
    from .apt_progress import AptProgress, progress_context
    from .cli import _console

    homebrew = profiles.record(profile)["backend"] == "homebrew"
    display = AptProgress(_console(stderr=True), verbose=verbose, as_json=as_json)
    done = False
    try:
        with progress_context(display):
            if homebrew:
                installed = homebrew_backend.transact(profile, "install", specs, scoped=True, progress=display, confirm=show)
            else:
                installed = spack_backend.transact(profile, "install", specs, scoped=True, select=True,
                                                   progress=display, confirm=show)
        done = True
    finally:
        display.close(success=done)
    result["packages_operation"] = installed.get("operation_id")
    if not homebrew:
        native = app_dependencies.bind(installed["packages"], installed["selection"])
        return {"requests": native["requests"], "nodes": native["packages"], "modifications": native["modifications"]}
    names = {spec: homebrew_backend._formula(spec) for spec in specs}
    nodes = homebrew_backend.closure(instances.package_state(profile, profiles.record(profile))["packages"], list(names.values()))
    hashes = {row["name"]: row["hash"] for row in nodes}
    return {"requests": [{"request": spec, "name": name, "hash": hashes[name]} for spec, name in names.items()],
            "nodes": nodes, "modifications": homebrew_backend.modifications(nodes)}


def _build(base, profile, plan, show, result, *, verbose, as_json, progress):
    """Build what is missing, what others need first. Return the package-only recipes."""
    result["runs"], installed = [], []
    for row in plan.builds:
        choice = plan.choices[row["name"]]
        try:
            built = build_apps._install(
                base, str(choice.source), scope=profile, parameters=plan.request.parameters[row["name"]],
                rebuild=False, progress=progress, confirm=show, verbose=verbose, as_json=as_json)
        except ForgeError as exc:
            raise build_apps._after(exc, installed)
        result["runs"] += [run["run_id"] for run in built["runs"]]
        if built["status"] != "passed":
            run = built["runs"][-1]
            error = KeyboardInterrupt if built["status"] == "interrupted" else None
            if error:
                raise error()
            raise build_apps._after(ForgeError(
                f"{choice.label()} failed: " + str(built.get("error") or "build failed"), code=1,
                hint="\n".join(filter(None, [built.get("hint"), run.get("hint"),
                                             "Build log: " + str(Path(run["attempt"]) / "build.log") if run.get("attempt") else None])),
            ), installed)
        installed.append(built)
    bundles = []
    for row in plan.rows:
        choice = plan.choices.get(row["name"])
        if choice is None or choice.document or choice.outputs:
            continue
        record = choice.bundle if row["action"] == "reuse" else None
        record = record or _bundle(base, profile, choice)
        if record is None:
            raise ForgeError(f"The packages and checks of {choice.name} are not proven after its installation.", code=1,
                             hint=f"jforge build show {choice.name}{instances.option(profile)}")
        bundles.append(record)
    return bundles


def _bundle(base, profile, choice):
    workspace = profile.root / "src" / build_apps.semantic_name(choice.name, choice.version)
    source = workspace / "build.yaml"
    if not source.is_file():
        return None
    node, _ = build_apps._request(base, source, None)
    return env_plans.bundle_record(base, profile, str(workspace), node)


def _bind(base, profile, plan, packages, bundles, directory):
    """Describe the environment that is about to be published."""
    recipe, previous = plan.target.recipe, plan.target.record
    data = profiles.record(profile)
    roots = [plan.request.apps[app["name"]] for app in recipe.apps if app["name"] in plan.request.apps]
    apps = instances.app_rows(base, roots)
    app_dependencies.conflicts([
        ("the package requests", packages["nodes"]),
        *((row["name"], app_dependencies.load(base, read_json(app_dependencies.receipt_path(base, row["artifact_id"])))
           ["native"]["packages"]) for row in apps),
        *((row["name"], row["nodes"]) for row in bundles)])
    record = {
        "schema_version": 1, "kind": "environment", "name": recipe.name, "generation": 1,
        "description": recipe.description, "owner": instances.owner(base, profile, data), "source": plan.target.source,
        "requested": recipe.request, "resolved": {"packages": packages, "apps": apps, "bundles": bundles},
        "conditions": instances.conditions(data),
        "activation": {"format": 1, "entry": str(instances.directory(profile, recipe.name) / instances.ENTRY),
                       "variables": sorted(recipe.variables)},
        "operation": directory.name, "created_at": now(), "updated_at": now(),
    }
    record["identity"] = instances.identity(record)
    if previous:
        record["created_at"] = previous.get("created_at") or record["created_at"]
        content = ("description", "owner", "source", "requested", "resolved", "conditions")
        same = fingerprint([previous.get(key) for key in content]) == fingerprint([record[key] for key in content])
        record["generation"] = previous["generation"] + (not same)
    return record


# --- publish and recover -------------------------------------------------------


def _state(file):
    """What is at one managed path now: the digest of a regular file, or None."""
    if file.is_symlink() or file.exists() and not file.is_file():
        raise ForgeError(f"{file} was replaced by something that Forge did not write. It is kept.", code=1)
    return digest(file) if file.exists() else None


def _identity(folder):
    info = folder.lstat()
    return {"device": info.st_dev, "inode": info.st_ino}


def _publish(base, profile, operation_directory, record, previous):
    """Replace the three files of one environment, or keep the previous ones."""
    from .profile_entry import environment_text

    name, folder = record["name"], instances.directory(profile, record["name"])
    data = profiles.record(profile)
    entry = environment_text(base, profile, data, record)
    content = {instances.ENTRY: entry, instances.RECIPE: record["source"]["text"]}
    changed = previous is None or previous["generation"] != record["generation"]
    restored = [file for file, text in content.items()
                if not (folder / file).is_file() or (folder / file).read_text(encoding="utf-8") != text]
    if not changed and not restored:
        return {"cleanup_error": None, "restored": False}
    if changed:
        content[instances.METADATA] = None  # Written as JSON; the digest is taken from the staged file.
    stage = operation_directory / "candidate"
    stage.mkdir()
    for file, text in content.items():
        write_json(stage / file, record) if text is None else write_text(stage / file, text)
    current = instances.load(base, profile, name) if instances.exists(profile, name) else None
    if (current or {}).get("generation") != (previous or {}).get("generation"):
        raise ForgeError(f"Environment {name} was changed by another command.", code=1,
                         hint="Run the same command again.")
    cleanup_error = _replace(profile, operation_directory, name,
                             {file: (stage / file).read_bytes() for file in content},
                             check=lambda: _verify(base, profile, record))
    return {"cleanup_error": cleanup_error, "restored": bool(restored) and not changed}


def _verify(base, profile, record):
    # The marker of this very change is still in place.
    rows = [row for row in instances.file_problems(base, profile, record) if row["part"] != "record"]
    if not rows and instances.load(base, profile, record["name"])["identity"] != record["identity"]:
        rows = [{"message": "Its record is not the one that was prepared."}]
    if rows:
        raise ForgeError(f"The files of environment {record['name']} are not complete: {rows[0]['message']}", code=1)


def _replace(profile, operation_directory, name, content, *, check=None, selection=None):
    """Commit new file contents; None removes a file. Return what could not be cleaned up.

    `selection` maps host rows to the environment before and after this change.
    """
    folder = instances.directory(profile, name)
    created = not folder.is_dir()
    before = {file: _state(folder / file) for file in content} if not created else dict.fromkeys(content)
    saved = operation_directory / "previous"
    saved.mkdir(exist_ok=True)
    for file, known in before.items():
        if known is not None:
            (saved / file).write_bytes((folder / file).read_bytes())
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    journal = {"schema_version": 1, "kind": "environment-transaction", "environment": name, "state": "prepared",
               "directory": {"path": str(folder), "created": created, **_identity(folder)}, "before": before,
               "after": {file: _digest(text) for file, text in content.items()}, "selection": selection}
    write_json(operation_directory / JOURNAL, journal)
    marker = folder / instances.PUBLISHING
    write_json(marker, {"schema_version": 1, "operation": operation_directory.name})
    try:
        journal["state"] = "publishing"
        write_json(operation_directory / JOURNAL, journal)
        if selection:
            profiles.swap_choices(profiles.base_home(profile), selection)
        for file, text in content.items():
            if text is None:
                (folder / file).unlink(missing_ok=True)
            else:
                write_text(folder / file, text.decode("utf-8"))
        if check:
            check()
        journal["state"] = "committed"
        write_json(operation_directory / JOURNAL, journal)
    except BaseException:
        _restore(profile, operation_directory, journal)
        raise
    return _finish(operation_directory, journal)


def _digest(content):
    import hashlib

    return None if content is None else hashlib.sha256(content).hexdigest()


def _restore(profile, operation_directory, journal):
    """Put the previous files back. Anything that this operation did not write stops it."""
    folder = Path(journal["directory"]["path"])
    stuck = f"Interrupted operation: {operation_directory}"
    if folder.is_symlink() or not folder.is_dir() or any(
            _identity(folder)[key] != journal["directory"][key] for key in ("device", "inode")):
        raise ForgeError(f"{folder} was replaced while environment {journal['environment']} was changed. It is kept.",
                         code=1, hint=stuck)
    for file, known in journal["before"].items():
        if _state(folder / file) not in (known, journal["after"][file]):
            raise ForgeError(f"{folder / file} was changed by something else during an update. It is kept.", code=1, hint=stuck)
        if known is not None and digest(operation_directory / "previous" / file) != known:
            raise ForgeError(f"The saved copy of {folder / file} is damaged.", code=1, hint=stuck)
    for file, known in journal["before"].items():
        if known is None:
            (folder / file).unlink(missing_ok=True)
        elif _state(folder / file) != known:
            write_text(folder / file, (operation_directory / "previous" / file).read_text(encoding="utf-8"))
    if selection := journal.get("selection"):
        profiles.swap_choices(profiles.base_home(profile), selection, undo=True)
    journal["state"] = "restored"
    write_json(operation_directory / JOURNAL, journal)
    _finish(operation_directory, journal)


def _finish(operation_directory, journal):
    """Clean up after a decision that is already recorded; a failure here changes nothing."""
    import shutil

    folder = Path(journal["directory"]["path"])
    try:
        (folder / instances.PUBLISHING).unlink(missing_ok=True)
        if folder.is_dir() and not folder.is_symlink() and not any(folder.iterdir()):
            folder.rmdir()
        if (operation_directory / "candidate").is_dir():
            shutil.rmtree(operation_directory / "candidate")
    except OSError as exc:
        return f"{folder}: {exc}"
    return None


def interrupted(profile):
    """Environments whose last change did not finish."""
    return sorted(path.parent.name for path in (profile.root / "envs").glob("*/" + instances.PUBLISHING))


def recover(base, profile):
    """Finish or undo interrupted changes. The caller holds the app lock of the profile."""
    env_pins.clean(profile)
    recovered = []
    for name in interrupted(profile):
        marker = instances.directory(profile, name) / instances.PUBLISHING
        row = {} if marker.is_symlink() else read_json(marker)
        directory = profile.root / "operations" / Path(str(row.get("operation", ""))).name
        journal = directory / JOURNAL
        if not row.get("operation") or directory.is_symlink() or not journal.is_file():
            raise ForgeError(f"The interrupted change of environment {name} has no record: {marker}", code=1,
                             hint=f"Look at {directory.parent}. Forge keeps the files as they are.")
        value = read_json(journal)
        if value.get("environment") != name or Path(value["directory"]["path"]) != marker.parent:
            raise ForgeError(f"The record of the interrupted change of {name} belongs to another environment: {journal}", code=1)
        if value["state"] in {"committed", "restored"}:
            _finish(directory, value)
        else:
            _restore(profile, _inside(profile, directory), value)
        recovered.append(name)
    return recovered


# --- remove ---------------------------------------------------------------------


def _remove_target(base, profile, name):
    if name in interrupted(profile):
        return _waiting(profile, name)
    _known(profile, name)
    others = [row["host"] for row in instances.users(base, profile, name) if not row["current"]]
    if others:
        raise ForgeError(f"Environment {name} is still selected on another host: {', '.join(others)}.",
                         hint="Run jforge env use default on that host first.", details={"hosts": others})
    try:
        record, problem = instances.load(base, profile, name), None
    except instances.Damaged as exc:
        record, problem = None, str(exc)
    selected = [row["host"] for row in instances.users(base, profile, name) if row["current"]]
    if selected:
        try:
            instances.handoff(base, profile, instances.DEFAULT)
        except ForgeError as exc:
            raise ForgeError(f"{name} is selected, and the default environment cannot replace it: {exc}",
                             hint=exc.hint or f"jforge env repair default{instances.option(profile)}", code=exc.code,
                             details=exc.details) from exc
    return {"name": name, "record": record, "problem": problem, "selected": selected}


def _released(profile, removed):
    """List what the removed environments asked for and who still uses it."""
    names = {row["name"] for row in removed}
    usage = app_dependencies.usage(profile)
    enabled = {row["artifact_id"] for row in build_apps.registered(profile) if row.get("enabled")}

    def users(rows):
        return list(dict.fromkeys(row.get("run") or row.get("environment") or f"{row['app']} {row['version']}" for row in rows
                                  if row.get("run") or row.get("environment") not in names))

    plans = []
    for row in removed:
        released, record = [], row["record"]
        if record:
            for app in record["resolved"]["apps"]:
                used = users(usage.apps.get(app["artifact_id"], []))
                if app["artifact_id"] in enabled:
                    used.insert(0, instances.DEFAULT)
                released.append({"kind": "app", "name": app["name"], "version": app["version"], "used_by": used})
            direct = set(instances.direct_roots(instances.package_state(profile, profiles.record(profile))))
            for group in (record["resolved"]["packages"], *record["resolved"]["bundles"]):
                nodes = {node["hash"]: node for node in group["nodes"]}
                for request in group["requests"]:
                    node = nodes.get(request.get("hash"))
                    used = users(usage.of(node)) if node else []
                    if request["request"] in direct:
                        used.insert(0, instances.DEFAULT)
                    released.append({"kind": "package", "name": node["name"] if node else request["request"],
                                     "version": node["version"] if node else None, "used_by": used})
        plans.append({"name": row["name"], "action": "remove", "reason": row["problem"], "source": None, "packages": [],
                      "apps": [], "released": released, "selected": bool(row["selected"])})
    return plans


def remove(base, profile, names, *, dry_run=False, confirm=None, verbose=False, as_json=False, progress=None):
    """Unregister environments. Packages, apps and the user's own recipes stay where they are."""
    del verbose, as_json, progress  # The same options as install; removal runs no long step.

    def gather():
        return _collect(names, lambda name: _remove_target(base, profile, name))

    def report(rows):
        return {"status": "planned" if dry_run else "passed", "dry_run": dry_run, "profile": profile.root.name,
                "plans": _released(profile, [row for row in rows if "record" in row]),
                "changes": {"install": [], "rebuild": [], "remove": []}, "skipped": [row for row in rows if "record" not in row],
                "committed": [], "activation": str(profile.root / instances.ENTRY), "cleanup_error": None,
                "pending_recovery": interrupted(profile), "reload": False}

    if dry_run:
        return report(gather())
    # A changed selection needs the lock of all profiles, which always comes before the app lock.
    with directory_lock(base.root / "profiles", ".profiles.lock"), build_apps.locked(profile):
        recover(base, profile)
        rows = gather()
        result = report(rows)
        if confirm:
            confirm(result)
        for index, row in enumerate(rows):
            try:
                with operation(profile, "env-remove", {"environment": row["name"]}) as (directory, record):
                    record["environment"] = row["name"]
                    selection = {key: [{"type": "recipe", "name": row["name"]},
                                       {"type": instances.DEFAULT, "name": instances.DEFAULT}] for key in row["selected"]}
                    error = _replace(profile, directory, row["name"], dict.fromkeys(instances.FILES), selection=selection)
                    result["committed"].append({"name": row["name"], "action": "remove", "operation": directory.name,
                                                "kept": str(directory / "previous")})
                    result["cleanup_error"] = result["cleanup_error"] or error
                    result["reload"] = result["reload"] or bool(row["selected"])
            except ForgeError as exc:
                raise _after(base, profile, exc, result["committed"], [item["name"] for item in rows[index + 1:]], result)
        result["cleanup_error"] = _describe(profile) or result["cleanup_error"]
    return result


# --- diagnosis and repair --------------------------------------------------------


def last_failure(profile, name, since=None):
    """The newest unfinished or failed change of one environment after its last commit."""
    rows = []
    for action in ACTIONS:
        for directory in (profile.root / "operations").glob("*-" + action):
            try:
                request = read_json(directory / "request.json")
                if request.get("request", {}).get("environment") != name or since and request["started_at"] < since:
                    continue
                file = directory / "result.json"
                result = read_json(file) if file.is_file() else {"status": "interrupted", "error": "The command did not finish."}
            except (ForgeError, KeyError):
                continue
            if result.get("status") in {"failed", "interrupted"}:
                rows.append({"action": action.removeprefix("env-"), "status": result["status"], "error": result.get("error"),
                             "started_at": request["started_at"], "path": str(directory)})
    return max(rows, key=lambda row: row["path"], default=None)


def repair(base, profile, name, *, dry_run=False):
    """Write the derived files of one environment again. The record decides; nothing is installed or bound anew."""
    from .profile_entry import environment_text, package_settings
    from .shell_repair import Repair, existing_settings

    folder = instances.directory(profile, name)

    def run():
        pending = name in interrupted(profile)
        if pending and not dry_run:
            recover(base, profile)
        record = instances.load(base, profile, name)
        data = profiles.record(profile)
        entry, recipe = folder / instances.ENTRY, folder / instances.RECIPE
        findings = Repair(entry, folder, dry_run)
        wanted = {}
        if not instances.binding_problems(base, profile, record):
            # Only a record that still holds may produce an entry.
            findings.items = existing_settings(package_settings(record), folder / instances.METADATA)[1]
            wanted[entry] = environment_text(base, profile, data, record, pruned=True)
        if not recipe.exists() and not recipe.is_symlink():
            wanted[recipe] = record["source"].get("text", "")
        written = []
        for path, text in wanted.items():
            if path.is_symlink() or path.exists() and not path.is_file():
                raise ForgeError(f"{path} is not a regular file. It is kept.", hint="Move it away, then repair again.")
            if not path.is_file() or path.read_text(encoding="utf-8") != text:
                written.append(str(path))
                if not dry_run:
                    write_text(path, text)
        report = findings.report(changed=bool(written or pending), name=name, entries=written)
        rows = instances.problems(base, profile, name)
        report["problems"] = [row for row in rows if not row["repairable"]] if dry_run else rows
        return report

    if dry_run:
        return run()
    with build_apps.locked(profile):
        return run()
