"""One live, append-only log for a CLI installation and all its nested operations."""

from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import shlex
import sys

from .paths import sequence
from .storage import ForgeError, now

_current = ContextVar("install_log", default=None)


def path():
    log = _current.get()
    return str(log.name) if log is not None else None


def note(message):
    log = _current.get()
    if log is not None:
        log.write(f"[{now()}] {message}\n".encode("utf-8", "replace"))
        log.flush()


def output(data):
    """Append each pipe read immediately. Per-command stream archives stay independent."""
    log = _current.get()
    if log is not None:
        log.write(data)
        log.flush()


def plan(render, values):
    if _current.get() is not None:
        from rich.console import Console

        console = Console(force_terminal=False, color_system=None, width=120, highlight=False)
        with console.capture() as captured:
            render(console, values, verbose=True)
        output(captured.get().encode("utf-8", "replace"))


@contextmanager
def recording(ctx, command, *, dry_run=False):
    """Begin after CLI validation and share one sink across nested operations."""
    if dry_run or ctx.obj.dry_run or _current.get() is not None:
        yield
        return
    from typer import Abort, Exit

    home = ctx.obj.user_home or ctx.obj.home
    folder = home.root / "logs"
    name = sequence(folder, command.replace(" ", "-"))
    file = folder / f"{name}.log"
    with open(file, "xb", opener=lambda p, flags: os.open(p, flags, 0o600)) as log:
        token = _current.set(log)
        try:
            note(f"Starting jforge {command}")
            from .cli_request import receipt
            if invocation := receipt():
                note(json.dumps({"invocation": invocation}, ensure_ascii=False))
            if not ctx.obj.as_json:
                print("Follow: tail -f " + shlex.quote(str(file)), file=sys.stderr, flush=True)
            yield
        except (KeyboardInterrupt, Abort):
            note("Interrupted")
            raise
        except Exit as exc:
            note(f"Exit {exc.exit_code}")
            raise
        except Exception as exc:
            note(f"Failed: {exc}")
            if isinstance(exc, ForgeError):
                exc.details["install_log"] = str(file)
                if exc.hint:
                    note(exc.hint)
            raise
        else:
            note(f"Completed jforge {command}")
        finally:
            _current.reset(token)
