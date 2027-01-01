"""Shared package I/O: locking, evidence, verified archives and command logs.

This module does not resolve dependencies or build packages; Spack owns those.
"""

from __future__ import annotations
from contextlib import contextmanager, ExitStack, suppress
from contextvars import ContextVar
import fcntl
import json
import os
import re
from pathlib import Path
import selectors
import shlex
import shutil
import socket
import subprocess
import sys
import time
from . import __version__, install_log, process_groups
from .downloads import fetch
from .paths import object_path
from .storage import ForgeError, ForgeHome, digest, new_id, now, read_json, write_json


def profile_write_lock(function):
    """Serialize package and app mutations against the same profile snapshot."""
    from functools import wraps
    @wraps(function)
    def invoke(home,*args,**kwargs):
        from .unified_profiles import record
        if kwargs.get('dry_run') or not record(home):return function(home,*args,**kwargs)
        from .build_apps import locked as app_locked
        with app_locked(home):return function(home,*args,**kwargs)
    return invoke


def key_for(record):
    return record["manifest_key"]


def _inside(home, path):
    if not path.resolve().is_relative_to(home.root.resolve()):
        raise ForgeError(f"Managed path escapes the Forge home: {path}")
    for candidate in (path, *path.parents):
        if candidate == home.root:
            break
        if candidate.is_symlink():
            raise ForgeError(
                f"Managed paths must not contain symbolic links: {candidate}"
            )
    return path


# An engine that outlives a killed Forge keeps the package lock until it stops writing.
_LOCK_FILES = ContextVar("forge_package_lock_files", default=())


@contextmanager
def locked(home: ForgeHome, *, unfinished="restore"):
    """Hold the package lock. A change that a stopped process left behind is undone first.

    A preview passes "refuse", because it must not change packages. The removal
    of the whole profile passes "ignore".
    """
    from .package_lifecycle import recover
    from .scope_locks import lease

    with lease(home):
        with _locked(home):
            if unfinished != "ignore":
                recover(home, preview=unfinished == "refuse")
            yield


@contextmanager
def _locked(home: ForgeHome):
    if os.name != "posix":
        raise ForgeError(
            "The user-prefix package manager requires POSIX; use WSL on Windows."
        )
    # Check existing path components before initialization can follow a symlink.
    for name in (
        "spack",
        "pkg",
        "src",
        "build",
        "apps",
        "environments",
        "operations",
        "cache",
        "work",
        "locks",
    ):
        _inside(home, home.root / name)
    home.initialize()
    lock = _inside(home, home.root / "locks/apt.lock")
    with lock.open("a+", encoding="utf-8") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ForgeError(
                f"Another package operation holds {lock}.",
                hint="If no jforge command is running, the package engine of an interrupted command is still "
                "stopping. Wait for it, then try again.",
            ) from exc
        token = _LOCK_FILES.set((*_LOCK_FILES.get(), stream.fileno()))
        try:
            stream.seek(0)
            stream.truncate()
            stream.write(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "hostname": socket.gethostname(),
                        "started_at": now(),
                    }
                )
            )
            stream.flush()
            yield
        finally:
            _LOCK_FILES.reset(token)
            fcntl.flock(stream, fcntl.LOCK_UN)


@contextmanager
def operation(home, action, request):
    operation_id = new_id(action.removeprefix("spack-"), root=home.root / "operations")
    directory = _inside(home, home.root / "operations" / operation_id)
    directory.mkdir(mode=0o700)
    write_json(
        directory / "request.json",
        {
            "schema_version": 1,
            "operation_id": operation_id,
            "action": action,
            "request": request,
            "started_at": now(),
            "forge_version": __version__,
        },
    )
    result = {"operation_id": operation_id, "path": str(directory)}
    try:
        yield directory, result
        result["status"] = "passed"
    except BaseException as exc:
        result.update(
            status="interrupted" if isinstance(exc, KeyboardInterrupt) else "failed",
            error=str(exc),
        )
        if isinstance(exc, ForgeError):
            exc.operation_path = str(directory)
            exc.hint = (
                exc.hint + "\n" if exc.hint else ""
            ) + f"Operation logs: {directory}"
        with suppress(OSError):  # A full disk must not hide the failure itself.
            write_json(directory / "result.json", {**result, "finished_at": now()})
        raise
    write_json(directory / "result.json", {**result, "finished_at": now()})


def stream_output(process, started, timeout, *, log_stdout=True, log_output=True):
    """Drain both pipes concurrently, teeing each read before the child exits."""
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ, "stdout")
        selector.register(process.stderr, selectors.EVENT_READ, "stderr")
        while selector.get_map():
            process_groups.check()
            if process.returncode is None and process.poll() is not None:
                # A background child can keep both pipes open after its leader exits.
                process_groups.finish(process)
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, timeout)
            for key, _ in selector.select(min(remaining, 0.1)):
                data = os.read(key.fileobj.fileno(), 65536)
                if not data:
                    selector.unregister(key.fileobj)
                    continue
                if log_output and (log_stdout or key.data == "stderr"):
                    install_log.output(data)
                yield key.data, data
        if process.returncode is None:
            process_groups.wait(process, max(0, timeout - (time.monotonic() - started)))
        process_groups.check()


@process_groups.signals()
def run_command(argv, cwd, environment_script, logs, number, timeout, progress=None, *, process_env=None,
                combined_logs=None, log_stdout=True):
    process_groups.check()

    script = logs / f"command-{number}.sh"
    probe = logs / f"command-{number}.json"
    requested_argv = list(argv)
    record = {
        "argv": argv,
        "requested_argv": requested_argv,
        "cwd": str(cwd),
        "environment": str(environment_script),
        "started_at": now(),
        "timeout_seconds": timeout,
        "status": "running",
        "stdin": "devnull",
    }
    write_json(probe, record)
    script_lines = [
        "set -e",
        "set -o pipefail",
        "source " + shlex.quote(str(environment_script)),
    ]
    script.write_text("\n".join(script_lines) + '\nexec "$@"\n')
    bash = shutil.which("bash")
    if not bash:
        raise ForgeError("Spack commands require Bash on PATH.")
    started = time.monotonic()
    process, passed = None, False
    try:
        with (
            ExitStack() as stack,
            (logs / f"command-{number}.stdout.log").open("wb") as out,
            (logs / f"command-{number}.stderr.log").open("wb") as err,
        ):
            combined = {} if combined_logs is None else {
                out: stack.enter_context((combined_logs / "stdout.log").open("ab")),
                err: stack.enter_context((combined_logs / "stderr.log").open("ab")),
            }
            # Separate pipes preserve the original log files; display both on stderr
            # so the final --json result on stdout remains machine-readable.
            process = subprocess.Popen(
                [bash, "--noprofile", "--norc", str(script), *argv],
                cwd=cwd,
                # The detached session cannot own the caller's SSH terminal.
                # Spack commands are noninteractive; CLI confirmations happen first.
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                pass_fds=_LOCK_FILES.get(),
                env=process_env,
            )
            try:
                for stream, data in stream_output(process, started, timeout, log_stdout=log_stdout):
                    target = out if stream == "stdout" else err
                    target.write(data)
                    target.flush()
                    if combined:
                        combined[target].write(data)
                        combined[target].flush()
                    if progress is not None:
                        output = getattr(progress, "output", None)
                        if output is not None:
                            output(stream, data)
                        elif hasattr(sys.stderr, "buffer"):
                            sys.stderr.buffer.write(data)
                            sys.stderr.buffer.flush()
                        else:
                            sys.stderr.write(data.decode("utf-8", errors="replace"))
                            sys.stderr.flush()
                code = process.returncode
                record.update(
                    exit_code=code, status="passed" if code == 0 else "failed"
                )
            except subprocess.TimeoutExpired as exc:
                process_groups.stop(process)
                record.update(status="timeout", exit_code=process.returncode)
                raise ForgeError(
                    f"Build/check command timed out: {argv[0]}", code=1
                ) from exc
            except BaseException:
                process_groups.stop(process)
                record.update(status="interrupted", exit_code=process.returncode)
                raise
            finally:
                for pipe in (process.stdout, process.stderr):
                    if pipe is not None:
                        pipe.close()
        if code:
            failure = getattr(progress, "command_failure", None)
            raise ForgeError(
                failure(number, code, logs / f"command-{number}.stderr.log") if failure else
                f"Package command failed with exit {code}: {shlex.join(argv)}; logs: {logs}",
                code=1,
            )
        passed = True
    except OSError as exc:
        if process is None:
            record.update(status="failed", error=str(exc))
            raise ForgeError(f"Cannot start package command: {exc}", code=1) from exc
        record.update(status="interrupted", error=str(exc))
        raise ForgeError(f"Stopped the package command, because its output could not be saved: {exc}", code=1) from exc
    finally:
        finished = getattr(progress, "output_finished", None)
        if finished is not None:
            finished()
        record.update(finished_at=now(), elapsed_seconds=time.monotonic() - started)
        try:
            write_json(probe, record)
        except OSError:
            if passed:
                raise


def archive_name(source):
    from urllib.parse import urlparse
    from .paths import semantic_name
    file=Path(urlparse(source.get('url','source')).path).name
    extension=next((ext for ext in ('.tar.gz','.tar.xz','.tar.bz2','.tgz','.zip','.tar') if file.endswith(ext)),'.tar')
    stem=file[:-len(extension)] if file.endswith(extension) else file
    stem=re.sub(r'[._-](?:source|src|orig)$','',stem)
    match=re.match(r'(.+?)[_-]v?(\d[0-9A-Za-z_.-]*)$',stem)
    name=source.get('name') or (match[1] if match else stem) or 'source'
    version=source.get('version') or (match[2] if match else 'dev')
    if re.fullmatch(r'[a-f0-9]{7,}',name):name='source'
    return semantic_name(name,version)+extension


def archive_path(home, source, *, create=False):
    from .unified_profiles import base_home
    parent=_inside(base_home(home),base_home(home).root/'cache/downloads')
    return parent/archive_name(source)


def verified_archive(home, source, log_path, *, progress=None):
    from .paths import directory_lock
    archive=archive_path(home,source)
    with directory_lock(archive.parent,'.downloads.lock'):
        marker=archive.parent/'metadata.json'
        index=read_json(marker) if marker.is_file() else {'schema_version':1,'kind':'downloads','archives':{}}
        previous=index['archives'].get(archive.name)
        if not archive.is_file() or digest(archive)!=source['sha256']:
            import tempfile
            descriptor,name=tempfile.mkstemp(prefix='.download-',suffix='.part',dir=archive.parent)
            os.close(descriptor)
            temporary=Path(name)
            try:
                options={}
                if source.get('timeout_seconds'):options['timeout']=source['timeout_seconds']
                if progress is not None:options['progress']=progress
                fetch(source['url'],temporary,log_path,**options)
                if digest(temporary)!=source['sha256']:raise ForgeError(f'SHA-256 mismatch for source archive: {source["url"]}',code=1)
                os.replace(temporary,archive)
            finally:temporary.unlink(missing_ok=True)
        index['archives'][archive.name]=source
        write_json(marker,index)
    return archive


def environment_path(home):
    from . import homebrew_backend
    from .apt_profiles import backend_name

    if backend_name(home) == "homebrew":
        return homebrew_backend.environment_path(home)
    file = home.root / "packages.json"
    state = read_json(file) if file.exists() else {}
    if not state.get("spack"):
        from .apt_profiles import recreate_hint

        raise ForgeError("No Spack package environment is available.", hint=recreate_hint(home))
    path = state.get("activation")
    if not path:
        from .apt_profiles import recreate_hint

        raise ForgeError("The Spack activation script is missing.", hint=recreate_hint(home))
    from .spack_backend import _validate_external_python, check_entry, refresh_runtime_environment
    from .unified_profiles import record

    _validate_external_python(home, state["spack"].get("packages", ()))
    activation = check_entry(home, state)
    if state.get("activation_repair") or record(home):
        return str(activation)
    return str(refresh_runtime_environment(activation))
