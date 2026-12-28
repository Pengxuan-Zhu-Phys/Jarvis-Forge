"""Installed environments, official recipes and registered shell scripts behind one command group.

The contract is Jarvis-Books Docs/Jarvis-Forge/CLI_DESIGN.md, section env 配方命令.
"""

import os
from pathlib import Path
from typing import Optional

import typer

from . import env_catalog as catalog, env_instances as instances, env_recipes, install_log
from .cli import emit
from .environment_registry import add, repair, scripts, show
from .storage import ForgeError, ForgeHome


app = typer.Typer(invoke_without_command=True, no_args_is_help=False, add_completion=False, pretty_exceptions_enable=False,
                  context_settings={"help_option_names": ["-h", "--help"]},
                  help="Install, choose and repair the environment a shell loads.\n\n"
                       "jforge env install <name|dir> installs what one env.yaml declares.\n"
                       "jforge env use <name> selects it; env use default returns to the profile.\n"
                       "jforge profile use <name> selects the package profile.\n\n"
                       "Command help: jforge env COMMAND -h")


@app.callback()
def group(ctx: typer.Context):
    if ctx.invoked_subcommand is None:
        if ctx.obj.as_json:
            emit(ctx, "env help", commands=sorted(ctx.command.commands))
        else:
            typer.echo(ctx.get_help())


def _target(ctx):
    """The profile in scope, or None. A selection that cannot be read stops the command."""
    return instances.target(ctx.obj.home)


def _needed(ctx):
    profile = _target(ctx)
    if profile is None:
        if ctx.obj.profile_name:
            raise ForgeError(f"Profile {ctx.obj.profile_name} is not installed.",
                             hint=f"jforge profile create {ctx.obj.profile_name}")
        raise ForgeError("No profile is selected.", hint="jforge profile check\njforge profile create NAME")
    return profile


def _dry(ctx, dry_run):
    return dry_run or ctx.obj.dry_run


def _script_row(record):
    return {"kind": "script", "name": record["name"], "profile": None, "source": "script", "revision": record["revision"],
            "status": record["status"], "reason": record.get("reason"), "path": record.get("entry") or record["activation"],
            "description": record.get("description") or ""}


def _choice(ctx):
    """The saved selection for display. A selection that cannot be read is reported, not raised."""
    try:
        return instances.choice(ctx.obj.home), None
    except ForgeError as exc:
        return {"type": None, "name": None, "profile": None}, str(exc)


def _is_selected(choice, row):
    return choice["type"] == row["kind"] and choice["name"] == row["name"] and (
        row["kind"] == "script" or choice["profile"] == row["profile"])


@app.command("add")
def add_environment(ctx: typer.Context,
                    name: str = typer.Argument(..., help="User-selected environment name.", metavar="<name>"),
                    shell: Path = typer.Option(..., "--shell", help="Copy this Bash environment script.", metavar="<path>"),
                    replace: bool = typer.Option(False, "--replace", help="Save a new revision of an existing script."),
                    description: Optional[str] = typer.Option(None, "--description", help="Describe this script.", metavar="<str>")):
    """Register a private copy of your own script without loading it."""
    emit(ctx, "env add", environment=add(ctx.obj.home, name, shell, replace=replace, description=description))


@app.command("list")
def list_environment(ctx: typer.Context,
                     available: bool = typer.Option(False, "--available", help="List the official recipes instead.")):
    """List the environments of the profile and the registered scripts."""
    from .apt_profiles import profiles

    if available:
        _emit_available(ctx, "env list", None)
        return
    choice, problem = _choice(ctx)
    try:
        profile = _target(ctx)
    except ForgeError as exc:
        profile, problem = None, problem or str(exc)
    rows = []
    if profile:
        verified = {}
        rows = [instances.describe(ctx.obj.home, profile, name, verified=verified)
                for name in (instances.DEFAULT, *instances.names(profile))]
        for row in rows:
            row.pop("problems", None)
            row.update(_update_note(ctx.obj.home, profile, row))
    rows += [_script_row(record) for record in scripts(ctx.obj.home)]
    for row in rows:
        row["selected"] = _is_selected(choice, row)
    emit(ctx, "env list", view="installed", environments=rows, profiles=profiles(ctx.obj.home),
         profile=profile.root.name if profile else None, selected=choice["name"], detached=choice["type"] == "detached",
         problem=problem)


def _update_note(home, profile, row):
    """Say that newer input exists. It never makes a working environment unusable."""
    notes = {}
    if row["source"] == "official":
        newer = next((item for item in catalog.entries(home) if item["id"] == row["name"]), None)
        if newer and newer["revision"] != row["revision"]:
            notes["available_revision"] = newer["revision"]
    if row["kind"] == "recipe" and (copy := catalog.working_copy(profile, row["name"])) and copy["edited"]:
        notes["edited_copy"] = copy["path"]
    return notes


def _emit_available(ctx, command, term):
    profile = None
    try:
        profile = _target(ctx)
    except ForgeError:
        pass  # The catalog of this platform does not depend on the saved profile.
    if ctx.obj.profile_name and profile is None:
        _needed(ctx)
    home = ctx.obj.home
    rows = catalog.visible(home, profile) if term is None else catalog.search(home, term, profile)
    present = set(instances.names(profile)) if profile else set()
    emit(ctx, command, view="available", query=term, profile=profile.root.name if profile else None,
         environments=[{"kind": "recipe", "name": row["id"], "source": "official", "revision": row["revision"],
                        "profiles": row["profiles"], "description": row.get("description", ""),
                        "installed": row["id"] in present} for row in rows],
         cached=catalog.index(home) is not None, hint=None if catalog.index(home) else catalog.UPDATE)


@app.command("search")
def search(ctx: typer.Context, term: str = typer.Argument(..., metavar="<term>")):
    """Search the cached official recipes by name and description."""
    _emit_available(ctx, "env search", term)


@app.command("metadata")
def show_metadata(ctx: typer.Context,
                  name: Optional[str] = typer.Argument(None, help="Environment name. Defaults to the selected one.", metavar="[name]")):
    """Show one environment's metadata file."""
    from .env_entries import directory, load_metadata

    home = ctx.obj.home
    if name is None:
        choice = instances.choice(home)
        if choice["type"] is None:
            choice = {"type": instances.DEFAULT, "name": instances.DEFAULT}
        if choice["name"] is None:
            raise ForgeError("No environment is selected.", hint="jforge env use default")
        kind, name = choice["type"], choice["name"]
        profile = _needed(ctx) if kind == "recipe" else None
    else:
        try:
            profile = _target(ctx)
        except ForgeError:
            profile = None
        kind, name = instances.resolve(home, profile, name)
    if kind == "recipe":
        record, file = instances.load(home, profile, name), instances.directory(profile, name) / instances.METADATA
    elif kind == instances.DEFAULT:
        record = load_metadata(home, "apt")
        profile = _target(ctx)
        file = profile.root / "metadata.json" if profile else directory(home, "apt") / "env.json"
    else:
        record, file = load_metadata(home, name), directory(home, name) / "env.json"
    emit(ctx, "env metadata", kind=kind, name=name, path=str(file), metadata=record)


def _recipe_view(recipe, *, source, path, revision=None, profile=None):
    return {"kind": "recipe", "name": recipe.name, "profile": profile, "source": source, "revision": revision,
            "status": "available" if source == "official" else "not installed", "reason": None, "path": path,
            "selected": False, "description": recipe.description, "requested": recipe.request, "resolved": None, "problems": []}


def _find(ctx, reference):
    """Describe what REF means: a path, an installed environment, an editable copy, the catalog or a script."""
    home = ctx.obj.home
    if env_recipes.is_path(reference):
        recipe = env_recipes.load(reference)
        return _recipe_view(recipe, source="local", path=recipe.origin)
    try:
        profile = _target(ctx)
    except ForgeError:
        if reference in {instances.DEFAULT, "apt"}:
            raise
        profile = None
    kind, name = instances.resolve(home, profile, reference)
    if kind == instances.DEFAULT and profile is None:
        _needed(ctx)
    if kind in {instances.DEFAULT, "recipe"}:
        return instances.describe(home, profile, name, details=True)
    if reference.startswith(instances.SCRIPT) or instances.script_exists(home, name):
        return None
    if profile and (copy := catalog.working_copy(profile, name)):
        recipe = env_recipes.load(copy["path"])
        revision = copy["record"].get("source", {}).get("revision")
        return {**_recipe_view(recipe, source="local" if copy["edited"] else "official", path=copy["path"], revision=revision,
                               profile=profile.root.name), "status": "not installed", "edited": copy["edited"]}
    try:
        row = catalog.entry(home, name, profile)
    except ForgeError as exc:
        if exc.details.get("supported_profiles"):
            raise
        raise ForgeError(f"Environment not found: {name}", hint="jforge env list\n" + (exc.hint or "")) from exc
    recipe = catalog.recipe(home, row)
    return _recipe_view(recipe, source="official", path=str(catalog._cached(home, row)), revision=row["revision"])


@app.command("show")
def show_environment(ctx: typer.Context,
                     name: str = typer.Argument(..., help="Environment, official recipe, script:NAME, directory or env.yaml.", metavar="<ref>"),
                     revision: Optional[str] = typer.Option(None, "--revision", help="Read a retained revision of a script.", metavar="<revision>"),
                     expanded: bool = typer.Option(False, "--expanded", help="Show every bound or declared dependency."),
                     path: bool = typer.Option(False, "--path", help="Print only the checked activation script path.")):
    """Show an environment or a recipe without executing or installing anything."""
    if path and (ctx.obj.as_json or expanded):
        raise ForgeError("--path cannot be combined with --json or --expanded.")
    home = ctx.obj.home
    if revision is not None or path:
        if env_recipes.is_path(name):
            raise ForgeError(f"{name} is a recipe, not an installed environment.", hint=f"jforge env install {name}")
        result = show(home, name, revision, strict=path)
        if path:
            print(result["activation"] if revision else result.get("entry") or result["activation"])
        else:
            emit(ctx, "env show", environment=result)
        return
    found = _find(ctx, name)
    if found is None:
        emit(ctx, "env show", environment=show(home, name), expanded=None)
        return
    choice, _ = _choice(ctx)
    found["selected"] = _is_selected(choice, found) and found["resolved"] is not None
    if found["resolved"] is not None:
        profile = _needed(ctx)
        found.update(_update_note(home, profile, found))
        from .env_transactions import last_failure

        found["last_failure"] = last_failure(profile, found["name"], found.get("updated_at"))
        record = show(home, name)
        # Earlier clients read these fields of every environment.
        found.update({key: record[key] for key in ("activation", "entry", "files", "builds", "backend_activation", "home",
                                                   "schema_version", "managed_by") if key in record})
    emit(ctx, "env show", environment=found, expanded=_expanded(ctx, found) if expanded else None)


def _expanded(ctx, found):
    """List the known dependencies. An unresolved request stays marked; nothing is solved here."""
    if found["resolved"] is not None:
        resolved = found["resolved"]
        return {"packages": [{"name": row["name"], "version": row.get("version"), "prefix": row.get("prefix"), "state": "bound"}
                             for row in resolved["packages"]["nodes"]],
                "apps": [{"name": row["name"], "version": row["version"], "requested": row["root"], "state": "bound",
                          "requires": row["requires"], "artifact_id": row["artifact_id"]} for row in resolved["apps"]],
                "bundles": [{"name": row["name"], "state": "bound",
                             "packages": [node["name"] for node in row["nodes"]]} for row in resolved["bundles"]]}
    from .env_plans import declared

    return declared(ctx.obj.home, _target(ctx), found["requested"])


@app.command("fetch")
def fetch(ctx: typer.Context,
          name: str = typer.Argument(..., help="Official environment.", metavar="<name>"),
          directory: Optional[Path] = typer.Argument(None, help="Write DIR/env.yaml instead of the profile's copy.", metavar="[dir]"),
          dry_run: bool = typer.Option(False, "--dry-run", help="Check the target without writing the copy.")):
    """Copy an official recipe to a place where you can edit it."""
    profile = _target(ctx) if directory is not None else _needed(ctx)
    emit(ctx, "env fetch", **catalog.fetch(ctx.obj.home, profile, name, directory, dry_run=_dry(ctx, dry_run)))


@app.command("update")
def update(ctx: typer.Context,
           source: str = typer.Option(catalog.INDEX_URL, "--source", help="Environment index to read.", metavar="<url>"),
           dry_run: bool = typer.Option(False, "--dry-run", help="Show the source without reading it.")):
    """Refresh the official recipes. Installed environments stay as they are."""
    if _dry(ctx, dry_run):
        emit(ctx, "env update", dry_run=True, status="planned", source=source, changed=False)
        return
    emit(ctx, "env update", **catalog.update(ctx.obj.home, source))


def _options(ctx, dry_run):
    """Progress and plan output shared by every command that changes environments."""
    from .cli import _console
    from .env_presentation import plan as show_plan
    from .presentation import line, package_change_plan

    def confirm(plan):
        render = show_plan if "plans" in plan else package_change_plan
        install_log.plan(render, plan)
        if not ctx.obj.as_json:
            from .apt_progress import current_progress

            active = current_progress()
            render(active.console if active else _console(stderr=True), plan, verbose=ctx.obj.verbose)

    return {"dry_run": dry_run, "confirm": confirm, "verbose": ctx.obj.verbose, "as_json": ctx.obj.as_json,
            "progress": lambda text: line(_console(stderr=True), text)}


@app.command("install")
def install(ctx: typer.Context,
            references: list[str] = typer.Argument(..., help="Official names, directories or env.yaml files.", metavar="<ref>..."),
            yes: bool = typer.Option(False, "--yes", "-y", help="Accept the displayed plan."),
            reselect: Optional[list[str]] = typer.Option(None, "--reselect", metavar="<package>",
                help="Allow a different build of this environment-only Spack root. Preserve existing consumers."),
            dry_run: bool = typer.Option(False, "--dry-run", help="Solve and show the plan without installing.")):
    """Install what recipes declare. Repeat the same command to continue or to check."""
    from .env_transactions import install as run

    profile = _needed(ctx)
    with install_log.recording(ctx, "env install", dry_run=dry_run):
        _finish(ctx, "env install", run(ctx.obj.home, profile, references, reselect=reselect or (), **_options(ctx, _dry(ctx, dry_run))))


@app.command("upgrade")
def upgrade(ctx: typer.Context,
            names: Optional[list[str]] = typer.Argument(None, help="Official environments. Default: all of them.", metavar="[name]..."),
            yes: bool = typer.Option(False, "--yes", "-y", help="Accept the displayed plan."),
            dry_run: bool = typer.Option(False, "--dry-run", help="Show what would change.")):
    """Move official environments to the refreshed recipes."""
    from .env_transactions import upgrade as run

    profile = _needed(ctx)
    with install_log.recording(ctx, "env upgrade", dry_run=dry_run):
        _finish(ctx, "env upgrade", run(ctx.obj.home, profile, names or [], **_options(ctx, _dry(ctx, dry_run))))


@app.command("remove")
def remove(ctx: typer.Context,
           names: list[str] = typer.Argument(..., help="Installed recipe environments.", metavar="<name>..."),
           yes: bool = typer.Option(False, "--yes", "-y", help="Accept the displayed plan."),
           dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be released.")):
    """Unregister environments and release their packages and apps. Nothing is uninstalled."""
    from .env_transactions import remove as run

    _finish(ctx, "env remove", run(ctx.obj.home, _needed(ctx), names, **_options(ctx, _dry(ctx, dry_run))))


def _finish(ctx, command, result):
    if result.pop("reload", None):
        result["shell"] = _shell_effect(ctx, applies=True)
    emit(ctx, command, **result)


@app.command("repair")
def repair_environment(ctx: typer.Context,
                       name: Optional[str] = typer.Argument(None, help="Repair only this environment or script.", metavar="<name>"),
                       shell: Optional[Path] = typer.Option(None, "--shell", help="Repair only this activation file.", metavar="<path>"),
                       dry_run: bool = typer.Option(False, "--dry-run", help="Check and report settings without writing files."),
                       hook: bool = typer.Option(False, "--hook", help="Register the Forge hook in the Bash or Zsh startup files.")):
    """Discover and repair Forge-managed shell environments. Nothing is installed or downloaded."""
    if name is not None and shell is not None:
        raise ForgeError("Choose either an environment name or --shell.")
    if hook and (name is not None or shell is not None):
        raise ForgeError("--hook applies to managed environment repair without a name or --shell.")
    dry_run = _dry(ctx, dry_run)
    if name == "apt":
        raise ForgeError("The package environment is now called default.", hint="jforge env repair default")
    if name is not None:
        home = ctx.obj.home
        try:
            profile = _target(ctx)
        except ForgeError:
            if not (name.startswith(instances.SCRIPT) or instances.script_exists(home, name)):
                raise
            profile = None
        kind, name = instances.resolve(home, profile, name)
        if kind == "script":
            report = repair(home, name, dry_run=dry_run)
        else:
            report = _repair_managed(ctx, home, profile, kind, name, dry_run)
    elif shell is not None:
        from .shell_repair import repair_file

        report = repair_file(shell, dry_run=dry_run)
    else:
        from .managed_envs import repair_managed

        only = _needed(ctx) if ctx.obj.profile_name else None
        report = repair_managed(ctx.obj.home, dry_run=dry_run, install_hook=hook, only=only)
        if report["errors"]:
            emit(ctx, "env repair", ok=False, error={
                "type": "ShellRepairFailed", "message": "Some managed environments could not be repaired.",
                "hint": None,
            }, **report)
            if not ctx.obj.as_json:
                from .cli import _console
                from .presentation import line

                console = _console(stderr=True)
                for failure in report["errors"]:
                    line(console, f"{failure['kind']} {failure['name']} · {failure['message']}", style="red")
            raise typer.Exit(1)
    emit(ctx, "env repair", **report)


def _repair_managed(ctx, home, profile, kind, name, dry_run):
    from . import env_transactions, homebrew_backend
    from .apt_profiles import active_home
    from .profile_entry import repair as repair_profile
    from .shell_repair import repair_apt

    if kind == "recipe":
        report = env_transactions.repair(home, profile, name, dry_run=dry_run)
        title = f"Environment {name}"
    elif profile is not None:
        report, title = repair_profile(home, profile, dry_run=dry_run), "The profile"
    else:
        selected = active_home(home)
        return (homebrew_backend.repair(selected, dry_run=dry_run) if homebrew_backend.configured(selected)
                else repair_apt(home, dry_run=dry_run))
    if report["problems"] and not dry_run:
        raise ForgeError(
            f"{title} still cannot be loaded:\n" + "\n".join("- " + row["message"] for row in report["problems"]),
            hint="\n".join(dict.fromkeys(row["hint"] for row in report["problems"] if row["hint"])) or None,
            code=1, details={"problems": report["problems"], "repair": report})
    return report


def _shell_effect(ctx, *, applies):
    """Say whether the loaded shell hook will apply this command in the current shell."""
    if applies and os.environ.get("_JFORGE_HOOK_LOADED") == "1" and not ctx.obj.as_json:
        return "pending"
    return "unchanged"


def selected_entry(home):
    """The checked entry of the saved choice, or None when nothing should be loaded."""
    choice = instances.choice(home)
    if choice["type"] in {None, "detached"}:
        if choice["type"] is None and (home.root / "packages.json").is_file():
            choice = {"type": instances.DEFAULT, "name": instances.DEFAULT, "profile": None}
        else:
            return choice, None
    if choice["type"] == "script":
        record = show(home, "script:" + choice["name"], strict=True)
        return choice, record.get("entry") or record["activation"]
    if choice["profile"] is None:
        try:
            return choice, show(home, instances.DEFAULT, strict=True)["activation"]
        except ForgeError:
            return choice, None  # Before a profile exists there is nothing to load.
    profile = ForgeHome(home.root / "profiles" / choice["profile"])
    return choice, str(instances.handoff(home, profile, choice["name"]))


def _current_path(home):
    return selected_entry(home)[1]


def _loaded():
    """What this process inherited. It can differ from the saved choice until a shell reloads."""
    names = {"profile": "JFORGE_PROFILE_INSTANCE", "name": "JFORGE_ENV_NAME", "generation": "JFORGE_ENV_REVISION"}
    found = {key: os.environ[variable] for key, variable in names.items() if os.environ.get(variable)}
    return {"name": instances.DEFAULT, **found} if found else None


@app.command("current")
def current_environment(ctx: typer.Context,
                        path: bool = typer.Option(False, "--path", help="Print only the activation script path.")):
    """Show the environment selected for new shells, and what this shell has loaded."""
    if path and ctx.obj.as_json:
        raise ForgeError("--path and --json are mutually exclusive.")
    home = ctx.obj.home
    choice, entry = selected_entry(home)
    if path:
        if entry:
            print(entry)
        return
    shared = {"detached": choice["type"] == "detached", "kind": choice["type"], "profile": choice["profile"], "loaded": _loaded()}
    if entry is None:
        emit(ctx, "env current", selected=None, **shared)
        return
    name = ("script:" if choice["type"] == "script" else "") + choice["name"]
    emit(ctx, "env current", selected=choice["name"], path=entry, environment=show(home, name), **shared)


@app.command("use")
def use(ctx: typer.Context,
        name: str = typer.Argument(..., help="Environment to load: default, a recipe environment or a script.", metavar="<name>"),
        dry_run: bool = typer.Option(False, "--dry-run", help="Preview the selection without switching.")):
    """Save the environment new shells load. The Forge hook also loads it in this shell."""
    from .apt_profiles import PROFILE_OVERRIDE
    from .unified_profiles import selection

    home = ctx.obj.home
    if ctx.obj.profile_name:
        row = selection(home)
        if not row or row["id"] != ctx.obj.profile_name:
            raise ForgeError("env use works in the selected profile only.", hint=f"jforge profile use {ctx.obj.profile_name}")
    dry_run = _dry(ctx, dry_run)
    token = PROFILE_OVERRIDE.set(None)
    try:
        record = show(home, name, strict=True)
        if record["kind"] == "recipe" or record["kind"] == instances.DEFAULT:
            profile = _needed(ctx)

            def check():
                instances.handoff(home, profile, record["name"])
        else:
            def check():
                show(home, "script:" + record["name"], strict=True)
        if not dry_run:
            instances.choose(home, record["kind"], record["name"], check=check)
    finally:
        PROFILE_OVERRIDE.reset(token)
    emit(ctx, "env use", selected=record["name"], kind=record["kind"], profile=record.get("profile"), dry_run=dry_run,
         path=record.get("entry") or record["activation"], description=record.get("description"),
         shell=_shell_effect(ctx, applies=not dry_run))


@app.command("detach")
def detach_environment(ctx: typer.Context,
                       dry_run: bool = typer.Option(False, "--dry-run", help="Preview unloading the environment.")):
    """Unload the selected environment. The environment files stay in place."""
    previous, _ = _choice(ctx)
    dry_run = _dry(ctx, dry_run)
    if not dry_run:
        instances.choose(ctx.obj.home, "detached")
    emit(ctx, "env detach", detached=True, previous=previous["name"], dry_run=dry_run,
         shell=_shell_effect(ctx, applies=not dry_run))


@app.command("drop")
def drop_environment_build(ctx: typer.Context,
                           build_id: str = typer.Argument(..., help="App to switch off. The installation stays on disk.", metavar="<app>")):
    """Switch one app off in the default environment."""
    from .apt_profiles import active_home
    from .env_entries import drop_build

    home = ctx.obj.home
    choice = instances.choice(home)
    if choice["type"] == "recipe":
        raise ForgeError(
            f"Environment {choice['name']} is selected. drop changes only the default environment.",
            hint=f"jforge env use default\nTo change {choice['name']}, edit its env.yaml and install that file again.")
    record = drop_build(home, active_home(home), build_id)
    emit(ctx, "env drop", build_id=build_id, path=record["activation"],
         description=record["description"], builds=record["builds"],
         shell=_shell_effect(ctx, applies=choice["type"] == instances.DEFAULT))
