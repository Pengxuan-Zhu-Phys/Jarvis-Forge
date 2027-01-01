"""CLI owned by Forge; hosts can call main(argv, prog='Jarvis forge')."""

from __future__ import annotations

from contextlib import redirect_stdout
from contextvars import ContextVar
from io import StringIO
from dataclasses import dataclass
from difflib import get_close_matches
import errno
from functools import cached_property
from importlib.resources import files
import json
import os
from pathlib import Path
import platform
import sys
import time
import traceback
from typing import Optional

from rich.console import Console
import typer

# New Typer releases own a bundled Click implementation. Its exceptions are
# distinct from those in an independently installed click package.
try:
    from typer._click import ClickException
except ImportError:
    from click import ClickException

from . import __version__, cli_request
from .presentation import render, line, error as render_error
from .comparison import compare
from .environment import inspect_environment
from .environment_registry import show as registered_environment
from .runner import execute
from .storage import ForgeError, ForgeHome, default_home_file, identifier, read_json
from .suite import load_suite, make_plan


help_requested = ContextVar('forge_help_requested', default=False)

app = typer.Typer(add_completion=False, pretty_exceptions_enable=False,
                  context_settings={"help_option_names": ["-h", "--help"]},
                  help="Prepare user environments and run scientific software.\n\n"
                       "Environment: jforge profile, jforge apt, jforge build, jforge env.\n"
                       "Verification: jforge validate, check, run, status and compare.\n"
                       "Acceptance: jforge test, bench, suite and playlist.\n"
                       "Runs: jforge history, jforge show, jforge logs.\n"
                       "Setup: jforge init, jforge doctor, jforge shell-init.\n\n"
                       "Command help: jforge COMMAND -h")

suite_app = typer.Typer(help="Write, check, plan, run and compare acceptance suites.",
                        context_settings={"help_option_names": ["-h", "--help"]})


@dataclass
class Settings:
    explicit_home: str | None
    as_json: bool
    user_home: ForgeHome | None = None
    verbose: bool = False
    profile_name: str | None = None
    yes: bool = False
    dry_run: bool = False

    @cached_property
    def home(self) -> ForgeHome:
        return ForgeHome.resolve(self.explicit_home)


def _console(stderr=False) -> Console:
    return Console(stderr=stderr, no_color=bool(os.environ.get("NO_COLOR")), highlight=False)


def emit(ctx: typer.Context, command: str, *, ok=True, **values):
    from . import install_log

    result = {"ok": ok, "command": command, **values}
    if invocation := cli_request.receipt():
        result["request_invocation" if "invocation" in result else "invocation"] = invocation
    if not ok and not isinstance(result.get("error"), dict):
        result["error"] = {"type": "VerificationFailed", "hint": None,
                           "message": str(result.get("error") or
                                          f"{command} completed with status {result.get('status', 'failed')}.")}
    if log := install_log.path():
        result["install_log"] = log
        if not ok:
            install_log.note(result["error"]["message"])
    if ctx.obj.as_json:
        print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    else:
        render(_console(), command, values, verbose=ctx.obj.verbose)
    if ok:
        from .shell_handoff import for_result
        for_result(ctx, command, values)
    return result


@app.callback(invoke_without_command=True)
def root(ctx: typer.Context,
         home: Optional[str] = typer.Option(None, "--home", help="Use this Forge user directory; init remembers it.", metavar="<path>"),
         as_json: bool = typer.Option(False, "--json", help="Output one JSON object."),
         config_file: Optional[Path] = typer.Option(None, "--config", help="Read a command, arguments and options from a YAML file."),
         profile_name: Optional[str] = typer.Option(None,"--profile",help="Select a software profile without changing the default."),
         yes: bool = typer.Option(False,"--yes","-y",help="Confirm the displayed changes."),
         dry_run: bool = typer.Option(False,"--dry-run",help="Preview a supported command without executing it."),
         version: bool = typer.Option(False, "--version", "-v", help="Show the version and exit.", is_eager=True),
         verbose: bool = typer.Option(False, "--verbose", help="Show commands and raw installation output alongside the package plan."),
         debug: bool = typer.Option(False, "--debug", "-d", help="Show diagnostic tracebacks.")):
    ctx.obj = Settings(home, as_json, verbose=verbose or debug,profile_name=profile_name,yes=yes,dry_run=dry_run)
    if version:
        if as_json:
            emit(ctx, "version", name="Jarvis-Forge", version=__version__)
        else:
            print(f"Jarvis-Forge {__version__}")
        raise typer.Exit()
    if profile_name:
        from .apt_profiles import PROFILE_OVERRIDE
        from .unified_profiles import presets
        if profile_name not in presets():
            raise ForgeError(f"Unknown software profile: {profile_name}.",
                             hint="Use jforge profile list for software or --plan NAME for a test plan.")
        token=PROFILE_OVERRIDE.set(identifier(profile_name))
        ctx.call_on_close(lambda:PROFILE_OVERRIDE.reset(token))
    if ctx.invoked_subcommand is None:
        if as_json:
            emit(ctx, "help", commands=sorted(ctx.command.commands))
        else:
            typer.echo(ctx.get_help())


def init(ctx: typer.Context):
    """Initialize user directories and remember this default location."""
    from .apt_profiles import initialize_profile

    config = ctx.obj.home.initialize()
    profile = initialize_profile(ctx.obj.home)
    preference = ctx.obj.home.remember_default()
    emit(ctx, "init", **ctx.obj.home.paths(), host_id=config["host_id"],
         default_saved=True, default_home_file=str(preference), apt_profile=profile)


def _emit_paths(ctx: typer.Context):
    """Show resolved paths without creating directories."""
    from .apt_profiles import active_home
    selected = active_home(ctx.obj.home)
    reported = ctx.obj.home.paths()
    reported["apt_home"] = str(selected.root)
    if selected != ctx.obj.home:
        reported.update(apt_home=str(selected.root), packages=str(selected.root / "pkg"), apt=str(selected.root / "spack"),
                        apt_environment=str(selected.root / "spack"))
    from .spack_backend import configured as spack_configured, root as spack_root, store_root
    from . import homebrew_backend
    if spack_configured(selected):
        reported.update(spack=str(spack_root(selected)), spack_store=str(store_root(selected)),
                        spack_environments=str(spack_root(selected)))
    elif homebrew_backend.configured(selected):
        brew = homebrew_backend.settings(selected)
        reported.update(homebrew=brew["prefix"], homebrew_cellar=brew["cellar"],
                        packages=brew["cellar"], apt_environment=str(selected.root / "runtime"))
    emit(ctx, "doctor", **reported, default_home_file=str(default_home_file()))


def doctor(ctx: typer.Context,
           env: Optional[str] = typer.Option(None, "--env", help="Inspect this registered environment.", metavar="<name>"),
           shell: Optional[Path] = typer.Option(None, "--shell", help="Source this user-selected environment script.", metavar="<path>"),
           timeout: float = typer.Option(60, "--timeout", min=0.1, help="Limit activation and inspection time.", metavar="<seconds>"),
           paths: bool = typer.Option(False, "--paths", help="Show resolved paths without creating directories.")):
    """Report resolved paths, or the user's active compilers and Python."""
    if paths and (shell is not None or env is not None):
        raise ForgeError("--paths cannot be combined with --shell or --env.")
    if paths:
        _emit_paths(ctx)
        return
    if shell is not None and env is not None:
        raise ForgeError("--shell and --env are mutually exclusive.")
    profile = registered_environment(ctx.obj.home, env, strict=True) if env else None
    if profile:
        shell = Path(profile["activation"])
    environment = inspect_environment(shell, timeout)
    if profile:
        environment["environment_profile"] = profile
    if ctx.obj.as_json:
        emit(ctx, "doctor", system=platform.system(), machine=platform.machine(),
             python=sys.executable, python_version=platform.python_version(),
             tools=environment["tools"], environment=environment)
        return
    targets = {}
    for name, target in environment["pythons"].items():
        observed = {key: target[key] for key in ("status", "executable", "version", "prefix", "base_prefix", "error") if key in target}
        if "packages" in target:
            packages = {item["name"].lower(): item["version"] for item in target["packages"]}
            observed["packages"] = {key: packages.get(key, "missing") for key in ("pyyaml", "pybind11")}
        targets[name] = observed
    render(_console(), "doctor", {
        "controller_python": sys.executable,
        "controller_python_version": platform.python_version(),
        "environment_script": environment["environment_shell"]["path"] if shell else "inherited environment",
        "tools": [{"name": name, "path": tool.get("path"), "version": tool.get("version"), "status": tool["status"]}
                  for name, tool in {**environment["compilers"], **environment["tool_details"]}.items()],
        "pythons": targets,
        "variables": {key: environment["variables"].get(key) for key in ("PYENV_ROOT", "PYENV_VERSION", "VIRTUAL_ENV", "LOADEDMODULES")},
        "pyenv_selection": environment["pyenv"].get("selection"),
    })
    for stream, content in environment["activation_output"].items():
        if content:
            line(_console(stderr=True), f"Activation {stream}:\n{content}")


@suite_app.command()
def example(ctx: typer.Context,
            output: Path = typer.Option(..., "--output", "-o", help="Write the bundled smoke suite.", metavar="<path>")):
    """Write a small runnable acceptance suite without overwriting files."""
    content = files("jarvis_forge").joinpath("examples/smoke.yaml").read_text()
    output = output.expanduser().resolve()
    if output.exists():
        raise ForgeError(f"Output already exists: {output}")
    output.write_text(content, encoding="utf-8")
    emit(ctx, "suite example", path=str(output))


@suite_app.command()
def validate(ctx: typer.Context,
             suite: Path = typer.Argument(..., help="Acceptance YAML file.", metavar="<suite_yaml>"),
             env: Optional[str] = typer.Option(None, "--env", help="Explicitly select a registered environment.", metavar="<name>")):
    """Validate schema, dependencies, input paths and placeholders."""
    loaded = load_suite(suite)
    plan = make_plan(loaded, ctx.obj.home.root / "runs" / "planned-run", ctx.obj.home, env)
    emit(ctx, "suite validate", suite_id=plan["suite_id"], steps=len(plan["steps"]), path=loaded["path"])


@suite_app.command()
def plan(ctx: typer.Context,
         suite: Path = typer.Argument(..., help="Acceptance YAML file.", metavar="<suite_yaml>"),
        env: Optional[str] = typer.Option(None, "--env", help="Explicitly select a registered environment.", metavar="<name>")):
    """Show a plan without executing commands or creating user state."""
    emit(ctx, "suite plan", **make_plan(load_suite(suite), ctx.obj.home.root / "runs" / "planned-run", ctx.obj.home, env))


@suite_app.command()
def run(ctx: typer.Context,
        suite: Path = typer.Argument(..., help="Acceptance YAML file.", metavar="<suite_yaml>"),
        env: Optional[str] = typer.Option(None, "--env", help="Explicitly select a registered environment.", metavar="<name>")):
    """Execute every configured step and preserve a new run record."""
    def progress(event):
        from .build_logging import format_record
        suffix = f" {event['step_id']}" if "step_id" in event else ""
        if "status" in event:
            suffix += f" {event['status']}"
        line(_console(stderr=True), format_record(f"[{event['run_id']}] {event['event']}{suffix}", module="Jarvis-Forge.Calculator").rstrip("\n"))

    result = execute(ctx.obj.home, suite, progress=progress, environment_name=env)
    emit(ctx, "suite run", ok=result["status"] == "passed", **result)
    raise typer.Exit(0 if result["status"] == "passed" else 130 if result["status"] == "interrupted" else 1)


def history(ctx: typer.Context,
            legacy: Optional[str] = typer.Option(None, "--legacy", help="Look up an original ID without granting acceptance."),
            record: Optional[str] = typer.Option(None, "--record", help="Filter verification runs by record name."),
            step: Optional[str] = typer.Option(None, "--step", help="Read metrics for one module instance."),
            projects: Optional[list[Path]] = typer.Option(None, "--project", help="Include a local project. Repeat to combine histories."),
            plan: Optional[str] = typer.Option(None, "--plan", help="Filter verification runs by plan."),
            case: Optional[str] = typer.Option(None, "--case", help="Select one recorded case."),
            item: Optional[str] = typer.Option(None, "--item", help="Show the history of one observation."),
            suite: Optional[str] = typer.Option(None, "--suite", help="Filter by stable suite ID.", metavar="<str>")):
    """List all runs, including failed or unfinished runs."""
    if legacy is not None:
        if any(v is not None for v in (suite, record, plan, case, item, step, projects)):
            raise ForgeError("Use --legacy ID separately from current result filters.")
        from .verification.legacy import lookup
        emit(ctx, "history", **lookup(ctx.obj.home, Path.cwd(), legacy))
        return
    if any(arg is not None for arg in (record, plan, case, item, step, projects)):
        if suite is not None:
            raise ForgeError("Use verification filters separately from --suite.")
        from .verification import library
        rows = []
        for path in dict.fromkeys(p.resolve() for p in projects or [Path.cwd()]):
            for row in library.history(path, record=record, plan=plan, case=case, item=item, step=step, home=ctx.obj.home):
                rows.append({**row, "project": str(path)} if projects else row)
        emit(ctx, "history", runs=rows)
        return
    runs = ctx.obj.home.history(suite)
    if suite is None:
        from .verification.sessions import list_runs
        runs = [*runs, *list_runs(Path.cwd())]
    emit(ctx, "history", runs=runs)


def show(ctx: typer.Context,
         run_id: str = typer.Argument(..., help="Exact run ID.", metavar="<run_id>"),
         report: bool = typer.Option(False, "--report", help="Read and verify the archived case results."),
         case: Optional[str] = typer.Option(None, "--case", help="Filter the report to this case."),
         fmt: Optional[str] = typer.Option(None, "--format", help="Report format: json, md, csv, jplot or pdf."),
         out: Optional[Path] = typer.Option(None, "--out", help="Parent directory for new report exports."),
         template: Optional[Path] = typer.Option(None, "--template", help="Select an export template."),
         comparison: Optional[Path] = typer.Option(None, "--comparison", help="Add a comparison JSON file."),
         watch: bool = typer.Option(False, "--watch", help="Follow a submitted verification job."),
         step: Optional[str] = typer.Option(None, "--step", help="Show one step record.", metavar="<str>")):
    """Show a run or one completed step."""
    export = fmt in ("jplot", "pdf")
    if any((out, template, comparison)) and not (report and export):
        raise ForgeError("Use export options with --report --format jplot or pdf.")
    if report:
        if watch or step or ctx.obj.as_json and fmt not in (None, "json", "pdf", "jplot"):
            raise ForgeError("Use --report without --watch or --step. Use JSON output with --json.")
        from .verification import library
        view = library.report(Path.cwd(), run_id, case=case)
        if export:
            from .verification import plot_report
            receipt = plot_report.export(Path.cwd(), view, render=fmt == "pdf", out=out,
                                         template_path=template, comparison=comparison)
            if ctx.obj.as_json:
                emit(ctx, "show", export=receipt)
            else:
                for name in receipt["files"]:
                    typer.echo(str(Path(receipt["directory"]) / name))
        elif ctx.obj.as_json:
            emit(ctx, "show", report=view)
        else:
            typer.echo(library.render(view, fmt or "md"))
        return
    if case is not None or fmt is not None:
        raise ForgeError("Select --report to use --case or --format.")
    from .verification import queue
    if folder := queue.locate(Path.cwd(), run_id):
        data = queue.inspect(folder, home=ctx.obj.home, watch=watch)
        emit(ctx, "show", **data)
        return
    if watch:
        raise ForgeError("Use show --watch with a verification job ID.")
    try:
        result = ctx.obj.home.show(run_id)
    except ForgeError as original:
        from .verification.errors import VerificationError
        from .verification.sessions import show_run
        try:
            found = show_run(Path.cwd(), run_id, step)
        except VerificationError as exc:
            raise ForgeError(str(exc), details={"diagnostics": [item.to_dict() for item in exc.diagnostics]}) from exc
        if found is None:
            raise original
        emit(ctx, "show", **found)
        return
    if step is not None:
        identifier(step)
        if result.get("kind") in {"build", "workflow"}:
            from .builds import step_path
            record = step_path(ctx.obj.home, run_id, step) / "result.json"
        else:
            record = ctx.obj.home.run_path(run_id) / "steps" / step / "result.json"
        if not record.exists():
            raise ForgeError(f"No completed step record for {step!r}.")
        emit(ctx, "show", run_id=run_id, step=read_json(record))
    else:
        if result.get("kind") in {"build", "workflow"}:
            from .builds import summary
            result = summary(result)
        emit(ctx, "show", **result)


def logs(ctx: typer.Context,
         run_id: str = typer.Argument(..., help="Exact run ID.", metavar="<run_id>"),
         step: str = typer.Option(..., "--step", help="Step ID.", metavar="<str>"),
         stream: str = typer.Option("stdout", "--stream", help="Select stdout or stderr.", metavar="<stdout|stderr>"),
         follow: bool = typer.Option(False, "--follow", help="Follow until the run has a final record.")):
    """Read one archived stdout or stderr stream."""
    if stream not in {"stdout", "stderr"} or (follow and ctx.obj.as_json):
        raise ForgeError("Use --stream stdout|stderr; --follow and --json are mutually exclusive.")
    from .verification.errors import VerificationError
    from .verification.sessions import log_text
    try:
        owned = log_text(Path.cwd(), run_id, step, stream)
    except VerificationError as exc:
        raise ForgeError(str(exc), details={"diagnostics": [item.to_dict() for item in exc.diagnostics]}) from exc
    if owned is not None:
        if ctx.obj.as_json:
            emit(ctx, "logs", run_id=run_id, step=step, stream=stream, text=owned)
        else:
            sys.stdout.write(owned)
        return
    identifier(step)
    run_dir = ctx.obj.home.run_path(run_id)
    run = ctx.obj.home.show(run_id)
    if run.get("kind") in {"build", "workflow"}:
        from .builds import step_path
        path = step_path(ctx.obj.home, run_id, step, pending=follow and run["status"] == "running") / f"{stream}.log"
    else:
        path = run_dir / "steps" / step / f"{stream}.log"
    while follow and not path.is_file() and ctx.obj.home.show(run_id)["status"] == "running":
        time.sleep(0.2)
    if not path.is_file():
        raise ForgeError(f"Log is not available: {path}")
    if ctx.obj.as_json:
        emit(ctx, "logs", run_id=run_id, step=step, stream=stream,
             text=path.read_text(encoding="utf-8", errors="replace"))
        return
    with path.open("r", encoding="utf-8", errors="replace") as log:
        while True:
            text = log.read()
            if text:
                sys.stdout.write(text)
                sys.stdout.flush()
            if not follow or ctx.obj.home.show(run_id)["status"] in {"passed", "failed", "interrupted"}:
                if follow:
                    sys.stdout.write(log.read())
                    sys.stdout.flush()
                break
            time.sleep(0.2)


@suite_app.command("compare")
def compare_runs(ctx: typer.Context,
                 older: str = typer.Argument(..., help="Older run ID.", metavar="<old_run>"),
                 newer: str = typer.Argument(..., help="Newer run ID.", metavar="<new_run>"),
                 check: bool = typer.Option(False, "--check", help="Fail if evidence differs, is missing, or did not pass.")):
    """Compare archived evidence without executing tests."""
    result = compare(ctx.obj.home, older, newer)
    ok = result["check_passed"] if check else True
    emit(ctx, "suite compare", ok=ok, **result)
    if not ok:
        raise typer.Exit(1)


from .apt_cli import app as apt_app
from .env_cli import app as env_app
from .build_cli import app as build_app
from .testing_cli import app as testing_app
from .bench_cli import app as bench_app
from .playlist_cli import app as playlist_app
from .dashboard_cli import app as dashboard_app

# Leaf commands are merged from unnamed groups so the help panels follow
# this registration order. Named groups are emitted before root commands.
runs_app = typer.Typer(context_settings={"help_option_names": ["-h", "--help"]})
runs_app.command("history", rich_help_panel="Runs")(history)
runs_app.command("show", rich_help_panel="Runs")(show)
runs_app.command("logs", rich_help_panel="Runs")(logs)
setup_app = typer.Typer(context_settings={"help_option_names": ["-h", "--help"]})
setup_app.command("init", rich_help_panel="Setup")(init)
setup_app.command("doctor", rich_help_panel="Setup")(doctor)
from .apt_cli import shell_init
setup_app.command("shell-init",rich_help_panel="Setup")(shell_init)

app.add_typer(apt_app, name="apt", rich_help_panel="Environment")
from .profile_cli import app as profile_app
app.add_typer(profile_app,name='profile',rich_help_panel='Environment')
app.add_typer(env_app, name="env", rich_help_panel="Environment")
app.add_typer(build_app, name="build", rich_help_panel="Environment")
app.add_typer(testing_app, name="test", rich_help_panel="Acceptance")
app.add_typer(bench_app, name="bench", rich_help_panel="Acceptance")
app.add_typer(suite_app, name="suite", rich_help_panel="Acceptance")
app.add_typer(playlist_app, name="playlist", rich_help_panel="Acceptance")
app.add_typer(dashboard_app, name="dashboard", rich_help_panel="Acceptance")
from .verification_cli import register as register_verification
register_verification(app)
app.add_typer(runs_app)
app.add_typer(setup_app)


def _globals(argv: list[str]) -> list[str]:
    """Share native-package options without consuming test/bench profile flags."""
    common,rest=[],[]
    cursor=0
    while cursor<len(argv) and argv[cursor].startswith('-'):
        cursor+=2 if argv[cursor] in {'--home','--profile'} else 1
    native=cursor<len(argv) and argv[cursor] in {'apt','build','profile','env'}
    software = native or cursor < len(argv) and (
        argv[cursor] in {"check", "run"} or argv[cursor:cursor+2] == ["project", "install"])
    index=0
    while index<len(argv):
        arg=argv[index]
        if arg=='--':rest.extend(argv[index:]);break
        if arg in {'--json','--debug','-d','--verbose','--version','-v','-V','--dry-run'} or native and arg in {'--yes','-y'}:
            common.append('--version' if arg=='-V' else arg)
        elif arg=='--home' or software and arg=='--profile':
            if index+1>=len(argv) or argv[index+1].startswith('-'):raise ForgeError(f'{arg} requires a value.')
            common.extend(argv[index:index+2]);index+=1
        elif arg.startswith('--home=') or software and arg.startswith('--profile='):common.append(arg)
        else:rest.append(arg)
        index+=1
    return common+rest


_REPLACED={
    ('apt','check'):'apt install --dry-run',('apt','satisfy'):'apt install',('apt','reinstall'):'apt install --rebuild NAME',
    ('apt','full-upgrade'):'apt upgrade',('apt','instances'):'apt list',('apt','prefix'):'apt show NAME --path',
    ('apt','env'):'profile show --path',('apt','edit-sources'):'apt sources',('apt','import'):'profile create ubuntu24',
    ('apt','switch'):'profile use NAME',('apt','profile'):'profile',('apt','toolchain'):'profile show NAME',
    ('apt','compilers'):'profile show NAME',('apt','shell-init'):'shell-init',('build','plan'):'build install --dry-run',
    ('build','validate'):'build install --dry-run',('build','run'):'build install',('build','resume'):'build install APP',
    ('build','artifacts'):'build list',('build','env'):'build show APP --path',
    ('env','switch'):'env use NAME'}


def _reject_replaced(args):
    index=0
    while index<len(args) and args[index].startswith('-'):
        index+=2 if args[index] in {'--home','--profile'} else 1
    if index+1>=len(args):return
    pair=tuple(args[index:index+2])
    if pair in _REPLACED:
        replacement=_REPLACED[pair]
        if pair==('apt','profile') and index+2<len(args):
            action=args[index+2]
            if action=='check':replacement='profile check'
            elif action=='build' or '--create' in args:replacement='profile create ubuntu24'
            elif action=='apps':replacement='build list / jforge build install APP / jforge build remove APP'
            elif action=='global' or not action.startswith('-'):replacement='profile use NAME'
        if pair==('env','switch') and index+2<len(args) and not args[index+2].startswith('-'):
            replacement='env use '+('default' if args[index+2]=='apt' else args[index+2])
        raise ForgeError('Command replaced: jforge '+' '.join(pair)+'.',hint='Use jforge '+replacement)
    if pair in {('apt','list'),('build','list')} and '--upgradable' in args:
        raise ForgeError('--upgradable has been replaced.',hint='jforge '+pair[0]+' upgrade --dry-run')
    if pair[0] in {'apt','build'} and '--archived' in args:raise ForgeError('Old layouts are unsupported; use a fresh Forge home.')


def entrypoint() -> int:
    """Standalone console entry. Embedded hosts call main directly."""
    from .process_groups import standalone
    return standalone(main)


def main(argv: Optional[list[str]] = None, prog: str = "jforge") -> int:
    """Public standalone/host entry point; no dependency on Jarvis-HEP."""
    args = list(sys.argv[1:] if argv is None else argv)
    options = args[:args.index("--")] if "--" in args else args
    as_json = "--json" in options
    debug = "--debug" in options or "-d" in options
    active = cli_request.current.set(None)
    try:
        token = help_requested.set(any(flag in options for flag in ("-h", "--help")))
        try:
            request, args = cli_request.read(args)
            tree = typer.main.get_command(app) if request or "--dry-run" in options else None
            invoke = tree.main if tree is not None else app
            if request:
                cli_request.current.set(request)
                for section in ("options", "globals"):
                    supplied = request.data.get(section)
                    if isinstance(supplied, dict):
                        as_json = as_json or supplied.get("json") is True
                        debug = debug or supplied.get("debug") is True
                args = cli_request.select_command(tree, args, request)
            resolved=_globals(args)
            _reject_replaced(resolved[:resolved.index("--")] if "--" in resolved else resolved)
            defaults = cli_request.defaults(tree, resolved, request)
            if request:
                as_json = "--json" in options or defaults.get("as_json", False)
                debug = any(flag in options for flag in ("-d", "--debug")) or defaults.get("debug", False)
            if as_json:
                # Some Typer versions print implicit group help before raising a usage error.
                # Keep one machine-readable response even for help and parser failures.
                with redirect_stdout(StringIO()) as output:
                    try:
                        result = invoke(args=resolved, prog_name=prog, standalone_mode=False, default_map=defaults)
                    except ClickException:
                        if not output.getvalue().strip().startswith("Usage:"):
                            raise
                        result = 0
                text = output.getvalue()
                if text.strip().startswith("Usage:"):
                    print(json.dumps({"ok": True, "command": "help", "help": text.strip()}))
                else:
                    sys.stdout.write(text)
            else:
                result = invoke(args=resolved, prog_name=prog, standalone_mode=False, default_map=defaults)
        finally:
            cli_request.current.reset(active)
            help_requested.reset(token)
        return result if isinstance(result, int) else 0
    except typer.Exit as exc:
        return exc.exit_code
    except (KeyboardInterrupt, typer.Abort):
        exc = ForgeError("Interrupted.", code=130)
    except ForgeError as error:
        exc = error
    except ClickException as error:
        exc = _usage_error(error, prog)
    except OSError as error:
        full = error.errno in {errno.ENOSPC, errno.EDQUOT}
        exc = ForgeError(str(error), code=1, hint="Free some space, then repeat the command." if full else None)
    except Exception as error:
        if debug:
            traceback.print_exc()
        exc = ForgeError(f"Unexpected error: {error}", code=1)
    if as_json:
        print(json.dumps({"ok": False, "command": "error", "error": {
            "type": type(exc).__name__, "message": str(exc), "hint": exc.hint, **exc.details}}, indent=2))
    else:
        render_error(_console(stderr=True), prog, str(exc), exc.hint)
    return 2 if 400 <= exc.code < 500 else 1 if 500 <= exc.code < 600 else exc.code


def _usage_error(error, prog):
    """Own unknown-command suggestions; some Typer versions append theirs twice."""
    import re

    message = error.format_message() or "Choose a subcommand."
    unknown = re.match(r"No such command ['\"](.+?)['\"]\.", message)
    if not unknown:
        return ForgeError(message, hint=f"{prog} -h")
    name = unknown[1]
    context = getattr(error, "ctx", None)
    prefix = context.command_path if context is not None else prog
    commands = getattr(getattr(context, "command", None), "commands", {})
    choices = [key for key, command in commands.items() if not command.hidden]
    if prefix == prog and name == "list":
        hint = f"{prog} apt list / {prog} build list"
    else:
        matches = get_close_matches(name, choices, n=1, cutoff=0.45)
        hint = f"Did you mean: {prefix} {matches[0]}?" if matches else f"{prefix} -h"
    return ForgeError(f"Unknown command: {prefix} {name}.", hint=hint)
