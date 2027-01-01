"""Exercise real controllers, locks and writers. No external build or scheduler."""
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest
import yaml

from jarvis_forge import process_groups
from jarvis_forge.storage import ForgeHome
from jarvis_forge.verification import create_local_project, read_result


# Survive graceful shutdown, including when the group leader exits first.
_WRITER = """
import os, signal, sys, time
from pathlib import Path
for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(sig, signal.SIG_IGN)
root = Path(sys.argv[1])
with (root / 'writes').open('ab', buffering=0) as output:
    (root / ('writer-' + str(os.getpid()))).write_text(str(os.getpgrp()))
    for _ in range(3000):
        output.write(b'x')
        time.sleep(.01)
"""

_BUILD = """
from pathlib import Path
import sys
from jarvis_forge import homebrew_backend, package_operations as packages
from jarvis_forge.storage import ForgeHome
root = Path.cwd()
home = ForgeHome(root / 'forge')
(root / 'env.sh').write_text(':')
try:
    with packages.locked(home), packages.operation(home, 'fixture', {}) as (logs, result):
        command = [sys.executable, str(root / 'leader.py')]
        if sys.argv[1] == 'brew':
            homebrew_backend._invoke(command[0], command[1:], logs=logs)
        else:
            packages.run_command(command, root, root / 'env.sh', logs, 1, 30)
except KeyboardInterrupt:
    sys.exit(130)
"""


def controller(root, entry, env):
    home = ForgeHome(root / "forge")
    home.initialize()
    cli = [sys.executable, "-m", "jarvis_forge", "--home", str(home.root), "--json"]
    writer = root / "writer.py"
    writer.write_text(_WRITER)
    leader = root / "leader.py"
    leader.write_text(
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, {str(writer)!r}, {str(root)!r}])\n"
        "time.sleep(30)\n"
    )
    if entry in ("build", "brew"):
        return [sys.executable, "-c", _BUILD, entry], "forge/locks/apt.lock"
    if entry == "bench":
        card = root / "bench.yaml"
        card.write_text(yaml.safe_dump({
            "kind": "bench", "name": "parallel", "cases": {"matrix": {"n": [1, 2]}, "name": "c${n}"},
            "steps": [{"name": "produce", "commands": [[sys.executable, str(leader)]]}],
        }))
        return [*cli, "bench", "run", str(card), "--jobs", "2"], "forge/bench/data/**/produce.lock"
    project = root / "validation"
    if entry == "checker":
        tests = root / "original" / "tests"
        tests.mkdir(parents=True)
        # Force the nested controller to escalate instead of finishing on TERM.
        leader.write_text("import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" + leader.read_text())
        (tests / "test_sample.py").write_text(
            "def test_sample():\n    import runpy\n" + f"    runpy.run_path({str(leader)!r})\n")
        path = tests / "checker.yaml"
        path.write_text("""schema_version: 2
kind: checker
id: local
project: ..
groups: [{id: unit, match: [tests/test_sample.py], cache: false}]
""")
        created = subprocess.run([*cli, "project", "create", project.name, "--from", str(path)],
                                 env=env, cwd=root, capture_output=True, timeout=20)
        assert created.returncode == 0, created.stdout
        path, = (project / "bin").glob("*.yaml")
        return [*cli, "run", str(path)], "forge/checker/locks/**/operation.lock"
    path = create_local_project(project) / "bin/arithmetic.yaml"
    card = yaml.safe_load(path.read_text())
    card["modules"]["sum"] = {"type": "command.run", "uses": {"program": "subject"},
                               "inputs": {"argv": [str(leader)]}}
    card["modules"]["verify"]["inputs"] = {"actual": "${sum.exit}", "expected": 0}
    card["cases"]["addition"].pop("observe")
    path.write_text(json.dumps(card))
    return [*cli, "run", str(path)], "validation/.jforge/runs/*-run"


def available(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True
    finally:
        os.close(fd)


def running(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A reparented Linux zombie cannot write and cannot be reaped by this test.
    if sys.platform == "linux":
        try:
            return Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1][:1] != b"Z"
        except FileNotFoundError:
            return False
    return True


@pytest.mark.parametrize("entry", ["record", "build", "brew", "checker", "bench"])
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP], ids=lambda sig: sig.name)
def test_controller_signal(tmp_path, entry, sig):
    env = dict(os.environ, PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
               PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src") + os.pathsep + os.environ.get("PYTHONPATH", ""))
    argv, pattern = controller(tmp_path, entry, env)
    expected = 2 if entry == "bench" else 1
    process = subprocess.Popen(argv, env=env, cwd=tmp_path, start_new_session=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 30
        while len(list(tmp_path.glob("writer-*"))) != expected:
            if process.poll() is not None:
                pytest.fail(str(process.communicate()))
            assert time.monotonic() < deadline, "writer did not start"
            time.sleep(.02)
        pids = [int(p.name.partition("-")[2]) for p in tmp_path.glob("writer-*")]
        locks = list(tmp_path.glob(pattern))
        assert len(locks) == expected and not any(map(available, locks))
        process.send_signal(sig)
        # A second signal must not interrupt reaping and unlock early.
        again = time.monotonic() + .1 if sig == signal.SIGTERM else None
        while process.poll() is None:
            if again and time.monotonic() >= again:
                process.send_signal(sig)
                again = None
            if all(map(available, locks)):
                assert not any(map(running, pids)), "locks released before writer shutdown"
            assert time.monotonic() < deadline
            time.sleep(.01)
        out, err = process.communicate(timeout=3)
        assert process.returncode == 130, (out, err)
        assert all(map(available, locks)) and not any(map(running, pids))
        size = (tmp_path / "writes").stat().st_size
        time.sleep(.1)
        assert (tmp_path / "writes").stat().st_size == size
        if entry in ("record", "checker"):
            folder, = tmp_path.glob("validation/.jforge/runs/*-run")
            assert read_result(folder)["summary"]["status"] == "cancelled"
        if entry in ("build", "brew"):
            result, = tmp_path.glob("forge/operations/*/result.json")
            assert json.loads(result.read_text())["status"] == "interrupted"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        for marker in tmp_path.glob("writer-*"):
            pid = int(marker.name.partition("-")[2])
            if running(pid) and os.getpgid(pid) == int(marker.read_text()):
                os.killpg(os.getpgid(pid), signal.SIGKILL)


def test_signal_scope_restores_handlers():
    before = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    with pytest.raises(KeyboardInterrupt):
        with process_groups.signals() as outer, process_groups.signals() as inner:
            os.kill(os.getpid(), signal.SIGHUP)
            assert outer.is_set() and inner.is_set()
            process_groups.check()
    assert before == {s: signal.getsignal(s) for s in before}


@pytest.mark.parametrize("mode", ["timeout", "cancel", "leader-exit", "observer-error"])
def test_writer_cleanup(tmp_path, mode):
    writer = tmp_path / "writer.py"
    writer.write_text(_WRITER)
    code = """
import pathlib, subprocess, sys, time
subprocess.Popen([sys.executable, "writer.py", "."])
while not list(pathlib.Path.cwd().glob("writer-*")):
    time.sleep(.01)
if sys.argv[1] != "leader-exit":
    time.sleep(30)
"""
    with process_groups.signals() as cancel:
        child = subprocess.Popen([sys.executable, "-c", code, mode], cwd=tmp_path, start_new_session=True)
        try:
            deadline = time.monotonic() + 10
            while not list(tmp_path.glob("writer-*")):
                assert child.poll() is None and time.monotonic() < deadline
                time.sleep(.01)
            marker, = tmp_path.glob("writer-*")
            pid = int(marker.name.partition("-")[2])
            if mode == "cancel":
                cancel.request()
            if mode == "observer-error":
                def fail():
                    raise RuntimeError("observer failed")

                with pytest.raises(RuntimeError, match="observer failed"):
                    process_groups.wait_for(child, 5, cancel, observe=fail)
            else:
                result = process_groups.wait_for(child, .05 if mode == "timeout" else 5, cancel)
                assert result["killed"] == {"timeout": "interrupted", "cancel": "cancelled"}.get(mode)
            assert child.returncode is not None
            assert not running(pid)
        finally:
            if child.poll() is None:
                process_groups.stop(child)
