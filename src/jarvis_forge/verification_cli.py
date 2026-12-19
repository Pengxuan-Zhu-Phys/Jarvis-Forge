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
from .verification import commands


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


@project_app.command("create")
def create(ctx: typer.Context,
           name: str = typer.Argument(..., help="New project directory name.", metavar="<name>")):
    """Create a runnable project with one example record."""
    _finish(ctx, "project create", commands.create_command(name, cwd=Path.cwd()))


@project_app.command("fetch")
def fetch(ctx: typer.Context,
          name: str = typer.Argument(..., help="Official project name.", metavar="<name>"),
          catalog: Optional[str] = typer.Option(None, "--catalog", help="Local catalog directory.", metavar="<dir>")):
    """Fetch one project from a local catalog and publish it atomically."""
    _finish(ctx, "project fetch", commands.fetch_command(name, cwd=Path.cwd(), catalog=_catalog(catalog)))


@project_app.command("list")
def list_projects(ctx: typer.Context,
                  available: bool = typer.Option(False, "--available", help="List the local official catalog."),
                  catalog: Optional[str] = typer.Option(None, "--catalog", help="Local catalog directory.", metavar="<dir>")):
    """List records in the current project, or projects in a local catalog."""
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
          no_install: bool = typer.Option(False, "--no-install", help="Use only software and inputs that are already local.")):
    """Run each selected record's check plan. A missing check plan is refused."""
    dry = dry_run or ctx.obj.dry_run
    _finish(ctx, "check", commands.check_target(
        target, cwd=Path.cwd(), dry_run=dry, no_install=no_install,
        progress=None if dry else lambda: print("check", file=sys.stderr),
    ))


@verification_app.command("run", rich_help_panel="Verification")
def run(ctx: typer.Context,
        target: Optional[str] = typer.Argument(None, help="Project, playlist, or record.", metavar="[target]"),
        plan: Optional[str] = typer.Option(None, "--plan", help="Run this declared plan.", metavar="<name>"),
        case: Optional[list[str]] = typer.Option(None, "--case", help="Run one declared case.", metavar="<id>"),
        dry_run: bool = typer.Option(False, "--dry-run", help="Show the plan without running it."),
        no_install: bool = typer.Option(False, "--no-install", help="Use only software and inputs that are already local."),
        resume: Optional[str] = typer.Option(None, "--resume", help="Continue one frozen run.", metavar="<id>")):
    """Run a record or playlist in the prepared local environment."""
    dry = dry_run or ctx.obj.dry_run
    _finish(ctx, "run", commands.run_command(
        target, cwd=Path.cwd(), plan=plan, cases=case, dry_run=dry, no_install=no_install, resume=resume,
        progress=None if dry or resume else lambda: print("run", file=sys.stderr),
    ))


@verification_app.command("status", rich_help_panel="Verification")
def status(ctx: typer.Context,
           target: Optional[str] = typer.Argument(None, help="Project, playlist, or record.", metavar="[target]"),
           plan: Optional[str] = typer.Option(None, "--plan", help="Inspect this plan instead of acceptance.", metavar="<name>")):
    """Show whether recorded evidence still satisfies the requested gate."""
    _finish(ctx, "status", commands.status_target(target, cwd=Path.cwd(), plan=plan))


@verification_app.command("compare", rich_help_panel="Verification")
def compare(ctx: typer.Context,
            older: str = typer.Argument(..., help="Older run id or directory.", metavar="<old>"),
            newer: str = typer.Argument(..., help="Newer run id or directory.", metavar="<new>"),
            check: bool = typer.Option(False, "--check", help="Fail unless the runs are comparable and passed.")):
    """Compare two archived runs without executing them again."""
    _finish(ctx, "compare", commands.compare_command(older, newer, cwd=Path.cwd(), check=check))
