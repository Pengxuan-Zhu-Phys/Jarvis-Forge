"""Trial commands for a verification project.

These commands call the shared verification services. They do not replace
``test``, ``bench``, or ``suite``.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys
from typing import Optional

import typer

from .storage import ForgeError
from .executor_cli import app as executor_app
from .verification import commands
from .verification.selection import options as select_cases


def register(app: typer.Typer) -> None:
    app.add_typer(project_app, name="project", rich_help_panel="Acceptance")
    app.add_typer(verification_app)


project_app = typer.Typer(
    help="Create or fetch a verification project.",
    context_settings={"help_option_names": ["-h", "--help"]},
)
verification_app = typer.Typer(
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Check and run a verification project.",
)


def _finish(ctx: typer.Context, command: str, outcome: dict) -> None:
    from .cli import emit

    payload = outcome.get("payload") or {}
    if outcome["exit"] == 0:
        emit(ctx, command, **payload)
        return
    error = outcome.get("error") or {}
    if payload:
        emit(ctx, command, ok=False, **payload)
        raise typer.Exit(code=outcome["exit"])
    raise ForgeError(
        error.get("message") or f"{command} failed.",
        code=outcome["exit"],
        details={"diagnostics": error.get("diagnostics") or []},
    )


def _catalog(value: Optional[str]) -> str | None:
    return value or os.environ.get("JFORGE_CATALOG")


project_app.add_typer(executor_app, name="executor")


@project_app.command("verify")
def verify(ctx: typer.Context,
           target: Optional[str] = typer.Argument(None, help="Project, playlist, or record.", metavar="[target]"),
           plan: Optional[str] = typer.Option(None, "--plan", help="Select a plan.", metavar="<name>"),
           step: Optional[str] = typer.Option(None, "--step", help="Require a specific module.", metavar="<id>")):
    """Recheck archived outputs, inputs and dependencies without running the project."""
    _finish(ctx, "project verify", commands.verify_command(
        target, cwd=Path.cwd(), home=ctx.obj.home, plan=plan, step=step,
    ))


@project_app.command("exec-task", hidden=True)
def exec_task(ctx: typer.Context, job: str, index: int):
    """Run one frozen record inside its scheduled allocation."""
    from .verification.queue import worker
    task = worker(ctx.obj.home, Path.cwd(), job, index)
    _finish(ctx, "project exec-task", {"exit": 0 if task["state"] in {"passed", "reported"} else 1,
                                       "payload": task})


@project_app.command("register")
def register_scope(ctx: typer.Context,
                   target: Path = typer.Argument(..., help="Complete project or card to protect."),
                   plan: str = typer.Option("acceptance", "--plan", help="Formal plan to protect."),
                   revision: int = typer.Option(0, "--revision", min=0, help="Current registration revision.")):
    """Pin the full selection outside a project so editing its list cannot shrink the gate."""
    from .verification import gates
    from .verification.errors import VerificationError
    if ctx.obj.dry_run:
        raise ForgeError("Omit --dry-run to register an acceptance scope.")
    try:
        row = gates.register(ctx.obj.home, target, plan, revision)
    except (VerificationError, ValueError, OSError) as exc:
        raise ForgeError(str(exc)) from exc
    _finish(ctx, "project register", {"exit": 0, "payload": row})


def _pin(target, plan, expected):
    from .verification.errors import VerificationError
    from .verification.handoff import pin
    try:
        receipt = pin(target or ".", plan or "acceptance")
    except VerificationError as exc:
        raise ForgeError(str(exc)) from exc
    if expected is not None and receipt["digest"] != expected:
        raise ForgeError("The project does not match the approved CI digest.", code=1)
    return receipt


@project_app.command("audit")
def audit(ctx: typer.Context,
          target: Path = typer.Argument(..., help="Source checkout or external Forge project."),
          out: Optional[Path] = typer.Option(None, "--out", help="Save a reviewed source inventory outside the checkout."),
          expected: Optional[str] = typer.Option(None, "--digest", help="Require the reviewed inventory or project digest."),
          plan: Optional[str] = typer.Option(None, "--plan", help="Pin a complete acceptance or release playlist.")):
    """Inventory migration inputs or calculate a portable CI pin without running tests."""
    from .verification.handoff import audit as inspect
    if plan is not None:
        if out:
            raise ForgeError("Use --out only for a source inventory.")
        result = _pin(target, plan, expected)
    else:
        if out and ctx.obj.dry_run:
            raise ForgeError("Omit --out to preview the inventory.")
        result = inspect(target, out=out, expected=expected)
    _finish(ctx, "project audit", {"exit": 0, "payload": {"audit": result, "saved": str(out) if out else None}})


@project_app.command("create")
def create(ctx: typer.Context,
           name: str = typer.Argument(..., help="New project directory name.", metavar="<name>"),
           source: Optional[Path] = typer.Option(None, "--from", help="Import a checker, catalog, suite, benchmark or playlist."),
           preview: bool = typer.Option(False, "--dry-run", help="Review the conversion without publishing files."),
           expected: Optional[str] = typer.Option(None, "--digest", help="Require this exact preview digest."),
           plan: Optional[str] = typer.Option(None, "--plan", help="Select a benchmark plan or the default checker profile.")):
    """Create a standalone project from an example or an existing card."""
    _finish(ctx, "project create", commands.create_command(
        name, cwd=Path.cwd(), source=source, plan=plan, preview=preview or ctx.obj.dry_run,
        expected=expected, home=ctx.obj.home))


@project_app.command("fetch")
def fetch(ctx: typer.Context,
          name: str = typer.Argument(..., help="Official project name.", metavar="<name>"),
          catalog: Optional[str] = typer.Option(None, "--catalog", help="Local catalog directory.", metavar="<dir>")):
    """Fetch one project from a local catalog and publish it atomically."""
    _finish(ctx, "project fetch", commands.fetch_command(name, cwd=Path.cwd(), catalog=_catalog(catalog)))


@project_app.command("install")
def install(ctx: typer.Context,
            target: Optional[str] = typer.Argument(None, help="Project, playlist, or record.", metavar="[target]"),
            plan: Optional[str] = typer.Option(None, "--plan", help="Prepare this declared plan.", metavar="<name>"),
            case: Optional[list[str]] = typer.Option(None, "--case", help="Prepare one declared case.", metavar="<id>"),
            tag: Optional[list[str]] = typer.Option(None, "--tag", help="Run cases with this tag."),
            feature: Optional[list[str]] = typer.Option(None, "--feature", help="Select a complete feature."),
            feature_set: Optional[str] = typer.Option(None, "--feature-set", help="Select a declared set of features."),
            batch: Optional[str] = typer.Option(None, "--batch", help="Select case batch K/N."),
            acceptance_id: Optional[str] = typer.Option(None, "--acceptance-id", help="Identify one series of batches."),
            dry_run: bool = typer.Option(False, "--dry-run", help="Preview without installing."),
            no_install: bool = typer.Option(False, "--no-install", help="Require local software and inputs."),
            executor: Optional[str] = typer.Option(None, "--executor", help="Check this executor.", metavar="<name>"),
            inputs_only: bool = typer.Option(False, "--inputs-only", help="Prepare only the selected input files."),
            env: Optional[str] = typer.Option(None, "--env", help="Require this installed environment.", metavar="<name>")):
    """Prepare the selected dependencies and inputs without running tests."""
    _finish(ctx, "project install", commands.install_command(
        target, cwd=Path.cwd(), plan=plan, cases=select_cases(case, tag, feature, feature_set, batch, acceptance_id), dry_run=dry_run or ctx.obj.dry_run,
        home=ctx.obj.home, profile=ctx.obj.profile_name, env=env, no_install=no_install, inputs_only=inputs_only, executor=executor,
    ))


@project_app.command("list")
def list_projects(ctx: typer.Context,
                  cases: Optional[str] = typer.Option(None, "--cases", help="List cases in a record or playlist."),
                  plan: Optional[str] = typer.Option(None, "--plan", help="Select the plan to list."),
                  discover: bool = typer.Option(False, "--discover", help="Collect native tests without running them."),
                  env: Optional[str] = typer.Option(None, "--env", help="Use a prepared environment for discovery."),
                  available: bool = typer.Option(False, "--available", help="List the local official catalog."),
                  catalog: Optional[str] = typer.Option(None, "--catalog", help="Local catalog directory.", metavar="<dir>")):
    """List records in the current project, or projects in a local catalog."""
    if cases is not None:
        if catalog or available or (env and not discover):
            raise ForgeError("Use --cases separately from catalog options. --env requires --discover.")
        if discover and ctx.obj.dry_run:
            raise ForgeError("Omit --discover for static inspection.")
        _finish(ctx, "project list", commands.list_cases(
            cases, cwd=Path.cwd(), plan=plan, collect=discover, home=ctx.obj.home,
            profile=ctx.obj.profile_name, env=env))
        return
    if discover or plan or env:
        raise ForgeError("Select a verification target with --cases.")
    _finish(ctx, "project list", commands.list_command(
        cwd=Path.cwd(), available=available, catalog=_catalog(catalog),
    ))


@verification_app.command("validate", rich_help_panel="Verification")
def validate(ctx: typer.Context,
             target: Optional[str] = typer.Argument(None, help="Project, playlist, or record.", metavar="[target]")):
    """Statically check a project or one record. This does not import or run code."""
    _finish(ctx, "validate", commands.validate_target(target, cwd=Path.cwd()))


@verification_app.command("check", rich_help_panel="Verification")
def check(ctx: typer.Context,
          target: Optional[str] = typer.Argument(None, help="Project, playlist, or record.", metavar="[target]"),
          dry_run: bool = typer.Option(False, "--dry-run", help="Show the check plan without running it."),
          no_install: bool = typer.Option(False, "--no-install", help="Use only software and inputs that are already local."),
          env: Optional[str] = typer.Option(None, "--env", help="Require this installed environment.", metavar="<name>")):
    """Run each selected record's check plan. A missing check plan is refused."""
    dry = dry_run or ctx.obj.dry_run
    _finish(ctx, "check", commands.check_target(
        target, cwd=Path.cwd(), dry_run=dry, no_install=no_install,
        home=ctx.obj.home, profile=ctx.obj.profile_name, env=env,
        progress=None if dry else lambda: print("check", file=sys.stderr),
    ))


@verification_app.command("run", rich_help_panel="Verification")
def run(ctx: typer.Context,
        target: Optional[str] = typer.Argument(None, help="Project, playlist, or record.", metavar="[target]"),
        expected: Optional[str] = typer.Option(None, "--digest", help="Require a complete pinned project plan."),
        plan: Optional[str] = typer.Option(None, "--plan", help="Run this declared plan.", metavar="<name>"),
        case: Optional[list[str]] = typer.Option(None, "--case", help="Run one declared case.", metavar="<id>"),
        tag: Optional[list[str]] = typer.Option(None, "--tag", help="Run cases with this tag."),
        feature: Optional[list[str]] = typer.Option(None, "--feature", help="Select a complete feature."),
        feature_set: Optional[str] = typer.Option(None, "--feature-set", help="Select a declared set of features."),
        batch: Optional[str] = typer.Option(None, "--batch", help="Select case batch K/N."),
        acceptance_id: Optional[str] = typer.Option(None, "--acceptance-id", help="Identify one series of batches."),
        dry_run: bool = typer.Option(False, "--dry-run", help="Show the plan without running it."),
        no_install: bool = typer.Option(False, "--no-install", help="Use only software and inputs that are already local."),
        env: Optional[str] = typer.Option(None, "--env", help="Require this installed environment.", metavar="<name>"),
        executor: Optional[str] = typer.Option(None, "--executor", help="Choose a stored executor.", metavar="<name>"),
        detach: bool = typer.Option(False, "--detach", help="Return after Slurm confirms submission."),
        redo: bool = typer.Option(False, "--redo", "--full", help="Execute producers again instead of reusing previous results."),
        resume: Optional[str] = typer.Option(None, "--resume", help="Continue one frozen run.", metavar="<id>")):
    """Prepare and run a record or playlist. Use status to verify formal acceptance."""
    dry = dry_run or ctx.obj.dry_run
    if expected is not None:
        if not plan or any((case, tag, feature, feature_set, batch, acceptance_id, resume, detach)):
            raise ForgeError("Use --digest with a complete --plan acceptance or --plan release.")
        target = str(Path(target or ".").absolute())
        _pin(target, plan, expected)
    result = commands.run_command(
        target, cwd=Path.cwd(), plan=plan, cases=select_cases(case, tag, feature, feature_set, batch, acceptance_id), dry_run=dry, no_install=no_install, resume=resume,
        executor=executor, detach=detach, redo=redo,
        home=ctx.obj.home, profile=ctx.obj.profile_name, env=env,
        progress=None if dry or resume else lambda: print("run", file=sys.stderr),
    )
    if expected is not None and not result["exit"]:
        _pin(target, plan, expected)
        result["payload"]["scope_digest"] = expected
    _finish(ctx, "run", result)


@verification_app.command("status", rich_help_panel="Verification")
def status(ctx: typer.Context,
           target: Optional[str] = typer.Argument(None, help="Project, playlist, or record.", metavar="[target]"),
           expected: Optional[str] = typer.Option(None, "--digest", help="Require a complete pinned project plan."),
           acceptance_id: Optional[str] = typer.Option(None, "--acceptance-id", help="Verify one series of batches."),
           plan: Optional[str] = typer.Option(None, "--plan", help="Inspect this plan instead of acceptance.", metavar="<name>")):
    """Show whether recorded evidence still satisfies the requested gate."""
    if expected is not None:
        if acceptance_id:
            raise ForgeError("Use --digest with the complete playlist, without --acceptance-id.")
        target = str(Path(target or ".").absolute())
        _pin(target, plan, expected)
    result = commands.status_target(target, cwd=Path.cwd(), plan=plan, home=ctx.obj.home, acceptance_id=acceptance_id)
    if expected is not None and not result["exit"]:
        _pin(target, plan, expected)
        result["payload"]["scope_digest"] = expected
    _finish(ctx, "status", result)


@verification_app.command("compare", rich_help_panel="Verification")
def compare(ctx: typer.Context,
            older: str = typer.Argument(..., help="Older run id or directory.", metavar="<old>"),
            newer: str = typer.Argument(..., help="Newer run id or directory.", metavar="<new>"),
            rules: Optional[Path] = typer.Option(None, "--rules", help="Apply a comparison YAML to two record runs."),
            allow_subject_change: bool = typer.Option(False, "--allow-subject-change",
                                                      help="Compare revisions of the same subject with fixed tools and inputs."),
            strict_files: bool = typer.Option(False, "--bytes", help="Compare declared output files byte for byte."),
            check: bool = typer.Option(False, "--check", help="Fail unless the runs are comparable and passed.")):
    """Compare two archived runs without executing them again."""
    if all(Path(key).name == key and (ctx.obj.home.root / "runs" / key / "suite.snapshot.yaml").is_file()
           for key in (older, newer)):
        if rules or allow_subject_change:
            raise ForgeError("Select record runs for policy or subject overrides.")
        from .comparison import compare as compare_archived
        row = compare_archived(ctx.obj.home, older, newer, persist=False)
        _finish(ctx, "compare", {"exit": int(check and not row["check_passed"]), "payload": row})
        return
    _finish(ctx, "compare", commands.compare_command(older, newer, cwd=Path.cwd(), check=check,
                                                      rules=rules, strict_files=strict_files,
                                                      allow_subject_change=allow_subject_change))


@project_app.command("reference")
def reference(ctx: typer.Context, run: str = typer.Argument(..., help="Complete record run ID."),
              revision: Optional[int] = typer.Option(None, "--revision", min=0, help="Approve against this revision."),
              reason: Optional[str] = typer.Option(None, "--reason", help="Reason for a maintainer approval."),
              rules: Optional[Path] = typer.Option(None, "--rules", help="Explicit rules for automatic daily review.")):
    """Inspect references or approve a golden result interactively."""
    from .verification.references import review
    from .verification.errors import VerificationError

    try:
        result = review(Path.cwd(), run, revision=revision, reason=reason, rules=rules)
    except (OSError, ValueError, KeyError, VerificationError) as exc:
        raise ForgeError(f"Cannot review this reference. {exc}") from exc
    _finish(ctx, "project reference", {"exit": 0, "payload": result})
