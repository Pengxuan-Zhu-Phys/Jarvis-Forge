"""Slurm execution, prefetch, coverage and uses: bench."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile

import pytest
import yaml

from jarvis_forge import bench, bench_exec, testing_run
from jarvis_forge.cli import main
from jarvis_forge.storage import ForgeError, ForgeHome, read_json


FAKE_SLURM = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

root = Path(os.environ["JFORGE_FAKE_SLURM"])
state_path = root / "state.json"
name = Path(sys.argv[0]).name


def load():
    if state_path.is_file():
        return json.loads(state_path.read_text())
    return {"next": 1, "jobs": {}, "submits": 0}


def save(state):
    state_path.write_text(json.dumps(state))


def job_id(argv):
    if "-j" in argv:
        return argv[argv.index("-j") + 1]
    return argv[-1]


if name == "sbatch":
    script = Path(sys.argv[-1])
    text = script.read_text()
    indexes = [0]
    array = False
    for line in text.splitlines():
        if line.startswith("#SBATCH --array="):
            array = True
            indexes = []
            for part in line.split("=", 1)[1].split(","):
                if "-" in part:
                    start, end = part.split("-", 1)
                    indexes.extend(range(int(start), int(end) + 1))
                else:
                    indexes.append(int(part))
    state = load()
    job = str(state["next"])
    state["next"] += 1
    state["submits"] = state.get("submits", 0) + 1
    mode = os.environ.get("JFORGE_FAKE_SLURM_MODE", "inline")
    run_now = mode == "inline"
    slurm_state = "COMPLETED"
    queued = False
    if mode == "hold":
        run_now, slurm_state, queued = False, "PENDING", True
    elif mode == "timeout":
        run_now, slurm_state = False, "TIMEOUT"
    elif mode == "oom":
        run_now, slurm_state = False, "OUT_OF_MEMORY"
    elif mode == "node_fail":
        run_now, slurm_state = False, "NODE_FAIL"
    elif mode == "node_fail_once":
        if state["submits"] == 1:
            run_now, slurm_state = False, "NODE_FAIL"
        else:
            run_now, slurm_state = True, "COMPLETED"
    state["jobs"][job] = {"state": slurm_state, "queued": queued, "indexes": indexes, "array": array}
    save(state)
    if run_now:
        command = next(line[len("exec "):] for line in text.splitlines() if line.startswith("exec "))
        for index in indexes:
            env = os.environ.copy()
            env["SLURM_JOB_ID"] = job
            if array:
                env["SLURM_ARRAY_JOB_ID"] = job
                env["SLURM_ARRAY_TASK_ID"] = str(index)
            rendered = command.replace("${SLURM_ARRAY_TASK_ID}", str(index))
            # A real worker can start before sbatch returns, then wait for its receipt.
            with (root / f"{job}_{index}.log").open("w") as output:
                subprocess.Popen(shlex.split(rendered), env=env, stdin=subprocess.DEVNULL,
                                 stdout=output, stderr=output)
    print(job)
elif name == "squeue":
    state = load()
    info = state["jobs"].get(job_id(sys.argv[1:]))
    if info and info.get("queued"):
        print(job_id(sys.argv[1:]))
elif name == "sacct":
    state = load()
    job = job_id(sys.argv[1:])
    info = state["jobs"].get(job)
    if info:
        if info.get("array"):
            for index in info["indexes"]:
                print(f"{job}_{index}|{info['state']}")
        else:
            print(f"{job}|{info['state']}")
elif name == "scancel":
    state = load()
    job = sys.argv[-1]
    info = state["jobs"].get(job)
    if info:
        info["queued"] = False
        info["state"] = "CANCELLED"
        save(state)
'''


@pytest.fixture
def home(tmp_path):
    value = ForgeHome(tmp_path / "home")
    value.initialize()
    return value


@pytest.fixture
def slurm(tmp_path, monkeypatch):
    bindir = tmp_path / "fake-bin"
    bindir.mkdir()
    script = bindir / "slurm.py"
    script.write_text(FAKE_SLURM)
    script.chmod(0o755)
    for command in ("sbatch", "squeue", "scancel", "sacct"):
        (bindir / command).symlink_to(script)
    state = tmp_path / "slurm-state"
    state.mkdir()
    src = str(Path(__file__).resolve().parents[1] / "src")
    for key in ("SLURM_ARRAY_JOB_ID", "SLURM_ARRAY_TASK_ID", "SLURM_JOB_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("JFORGE_FAKE_SLURM", str(state))
    monkeypatch.setenv("JFORGE_FAKE_SLURM_MODE", "inline")
    monkeypatch.setenv("JFORGE_BENCH_POLL", "0")
    monkeypatch.setenv("PYTHONPATH", src + os.pathsep + os.environ.get("PYTHONPATH", ""))
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    return state


def _dump(path, payload):
    path.write_text(yaml.safe_dump(payload, sort_keys=False))


def _card(root, *, repeats=1, retries=1, labels=("demo",), reuse=False, extra=None):
    root.mkdir(parents=True, exist_ok=True)
    payload = {
        "kind": "bench",
        "name": "demo",
        "default_profile": "smoke",
        "profiles": {"smoke": {"cases": ["*"]}},
        "cases": {"matrix": {"label": list(labels)}, "name": "${label}"},
        "steps": [{
            "name": "work",
            "repeat": repeats,
            "retries": retries,
            "reuse": reuse,
            "resources": {"cores": 2, "memory": "1G", "time": "1h"},
            "commands": [[sys.executable, "-c", "from pathlib import Path; Path('out.txt').write_text('ok')"]],
            "outputs": {"out": "out.txt"},
        }],
    }
    if extra:
        payload.update(extra)
    path = root / "bench.yaml"
    _dump(path, payload)
    return path


def _executor(home, tmp_path, *, queued=10, array_limit=1000):
    data = tmp_path / "scratch"
    data.mkdir(exist_ok=True)
    source = tmp_path / "site.yaml"
    _dump(source, {
        "kind": "slurm",
        "partition": "skylake",
        "account": "a1234",
        "max_queued": queued,
        "array_limit": array_limit,
        "data_root": str(data),
        "preamble": "echo site-preamble",
        "machine_class": "phoenix-test",
    })
    bench_exec.add_executor(home, "hpc", source)
    return data


def _jobs(run_dir):
    return read_json(run_dir / "slurm.json")["jobs"]


def _scripts(run_dir):
    return sorted((run_dir / "slurm").glob("*.sh"))


# Prefetch and coverage


def test_prefetch_is_required_and_its_digest_is_an_input(home, tmp_path):
    payload = tmp_path / "note.txt"
    payload.write_text("hello-fetch\n")
    archive = tmp_path / "sample.tar.gz"
    with tarfile.open(archive, "w:gz") as package:
        package.add(payload, arcname="note.txt")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    root = tmp_path / "card"
    root.mkdir()
    card = root / "bench.yaml"
    body = {
        "kind": "bench", "name": "fetched", "default_profile": "smoke",
        "profiles": {"smoke": {"cases": ["*"]}},
        "cases": {"matrix": {"label": ["demo"]}, "name": "${label}"},
        "fetch": [{"id": "sample", "url": archive.as_uri(), "sha256": digest, "unpack": True}],
        "steps": [{
            "name": "read", "reuse": True,
            "env": {"SAMPLE": "${fetch.sample.path}/note.txt"},
            "commands": [[sys.executable, "-c",
                          "import os; from pathlib import Path; Path('out.txt').write_text(Path(os.environ['SAMPLE']).read_text())"]],
            "outputs": {"out": "out.txt"},
        }],
    }
    _dump(card, body)
    with pytest.raises(ForgeError, match="not in the cache") as caught:
        bench.plan(home, card)
    assert "prefetch" in caught.value.hint
    first = bench_exec.prefetch(home, card)
    assert Path(first["fetched"][0]["path"], "note.txt").read_text() == "hello-fetch\n"
    again = bench_exec.prefetch(home, card)
    assert again["fetched"][0]["path"] == first["fetched"][0]["path"]
    result = bench.run(home, card)
    assert result["status"] == "reported"
    slot = home.root / "bench" / "data" / "fetched" / "smoke" / "demo" / "read" / "0001-repeat"
    assert (slot / "out.txt").read_text() == "hello-fetch\n"
    done = read_json(slot / ".jforge" / "done.json")
    assert done["inputs"]["fetch"]["sample"] == digest

    payload.write_text("changed\n")
    with tarfile.open(archive, "w:gz") as package:
        package.add(payload, arcname="note.txt")
    body["fetch"][0]["sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
    _dump(card, body)
    bench_exec.prefetch(home, card)
    with pytest.raises(ForgeError, match="fetch"):
        bench.run(home, card)


def test_coverage_gaps_fail_and_a_gate_requires_the_command(home, tmp_path):
    root = tmp_path / "card"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    listed = scripts / "list_cases.py"
    listed.write_text("#!/usr/bin/env python3\nprint('demo')\nprint('other')\n")
    listed.chmod(0o755)
    card = _card(root, extra={"coverage": {"list": ["scripts/list_cases.py"], "exclude": {"other": "held out"}}})
    loaded = bench.validate(card)
    assert loaded["coverage"] == "checked"
    listed.write_text("#!/usr/bin/env python3\nprint('missing-case')\n")
    with pytest.raises(ForgeError, match="Coverage gap"):
        bench.validate(card)
    gap = root / "gap.yaml"
    _dump(gap, {
        "kind": "bench", "name": "gap", "cases": {"matrix": {"label": ["demo"]}, "name": "${label}"},
        "steps": [{"name": "work", "commands": ["python3 -c \"open('out.txt','w').write('ok')\""], "outputs": {"out": "out.txt"}}],
        "profiles": {"gate": {"cases": ["*"], "require": "passed"}},
        "coverage": {"list": ["scripts/missing-tool"]},
    })
    assert bench.validate(gap)["coverage"] == "not checked"
    with pytest.raises(ForgeError, match="Coverage command"):
        bench.run(home, gap, profile="gate")


# Slurm


def test_slurm_submits_one_array_and_keeps_the_site_settings(home, tmp_path, slurm):
    data = _executor(home, tmp_path, array_limit=2)
    card = _card(tmp_path / "work", repeats=3)
    result = bench.run(home, card, executor="hpc")
    assert result["status"] == "reported"
    report = read_json(Path(result["path"]) / "report.json")
    assert report["machine_class"] == "phoenix-test"
    scripts = [path.read_text() for path in _scripts(Path(result["path"]))]
    assert any("--array=0,1" in text for text in scripts)
    assert any("--array=2" in text for text in scripts)
    assert all("--partition=skylake" in text and "--cpus-per-task=2" in text for text in scripts)
    assert all("--mem=1G" in text and "--time=01:00:00" in text and "echo site-preamble" in text for text in scripts)
    assert all("bench exec-task" in text for text in scripts)
    for index in range(3):
        assert (data / "demo" / "smoke" / "demo" / "work" / f"{index+1:04d}-repeat" / "out.txt").read_text() == "ok"
    assert not (home.root / "bench" / "data" / "demo").exists()


def test_detach_stays_running_until_status_and_watch(home, tmp_path, slurm):
    _executor(home, tmp_path)
    card = _card(tmp_path / "work")
    detached = bench.run(home, card, executor="hpc", detach=True)
    assert detached["detached"] is True and detached["status"] == "running"
    assert read_json(Path(detached["path"]) / "result.json")["status"] == "running"
    watched = bench_exec.watch(home, detached["run_id"])
    assert watched["status"] == "reported"
    code = main(["--home", str(home.root), "bench", "status", detached["run_id"]])
    assert code == 0


def test_max_queued_submits_one_wave_and_cancel_scancels(home, tmp_path, slurm, monkeypatch):
    monkeypatch.setenv("JFORGE_FAKE_SLURM_MODE", "hold")
    _executor(home, tmp_path, queued=1)
    card = _card(tmp_path / "work", labels=("one", "two"))
    detached = bench.run(home, card, executor="hpc", detach=True)
    jobs = _jobs(Path(detached["path"]))
    assert len(jobs) == 1
    assert jobs[0]["case"] in {"one", "two"}
    with pytest.raises(ForgeError, match="--yes"):
        bench_exec.cancel(home, detached["run_id"])
    cancelled = bench_exec.cancel(home, detached["run_id"], yes=True)
    assert cancelled["status"] == "cancelled"
    state = json.loads((slurm / "state.json").read_text())
    assert state["jobs"][jobs[0]["id"]]["state"] == "CANCELLED"
    status = bench.card_status(home, card)
    assert status["accepted"] is False
    code = main(["--home", str(home.root), "bench", "executor", "show", "hpc"])
    assert code == 0


def test_lost_jobs_are_resubmitted_and_resource_failures_are_not(home, tmp_path, slurm, monkeypatch):
    _executor(home, tmp_path)
    card = _card(tmp_path / "work")
    monkeypatch.setenv("JFORGE_FAKE_SLURM_MODE", "node_fail_once")
    recovered = bench.run(home, card, executor="hpc")
    assert recovered["status"] == "reported"
    assert len(_jobs(Path(recovered["path"]))) == 2

    monkeypatch.setenv("JFORGE_FAKE_SLURM_MODE", "node_fail")
    lost = bench.run(home, card, executor="hpc")
    assert lost["status"] == "error"
    assert len(_jobs(Path(lost["path"]))) == 2
    failed = read_json(Path(lost["path"]) / "tasks" / "demo" / "work.0" / "state.json")
    assert failed["error"] == "lost after retries"

    monkeypatch.setenv("JFORGE_FAKE_SLURM_MODE", "timeout")
    timed = bench.run(home, card, executor="hpc")
    assert timed["status"] == "error"
    assert len(_jobs(Path(timed["path"]))) == 1
    reason = read_json(Path(timed["path"]) / "tasks" / "demo" / "work.0" / "state.json")["error"]
    assert "TIMEOUT" in reason and "resources" in reason

    monkeypatch.setenv("JFORGE_FAKE_SLURM_MODE", "oom")
    exhausted = bench.run(home, card, executor="hpc")
    assert len(_jobs(Path(exhausted["path"]))) == 1
    assert "OUT_OF_MEMORY" in read_json(Path(exhausted["path"]) / "tasks" / "demo" / "work.0" / "state.json")["error"]


def test_resume_retries_a_lost_detached_job(home, tmp_path, slurm, monkeypatch):
    _executor(home, tmp_path)
    card = _card(tmp_path / "work")
    monkeypatch.setenv("JFORGE_FAKE_SLURM_MODE", "node_fail")
    detached = bench.run(home, card, executor="hpc", detach=True)
    assert detached["status"] == "running"
    monkeypatch.setenv("JFORGE_FAKE_SLURM_MODE", "inline")
    resumed = bench.resume(home, detached["run_id"])
    assert resumed["status"] == "reported"
    assert len(_jobs(Path(resumed["path"]))) == 2


def test_executor_file_requires_a_partition(home, tmp_path):
    source = tmp_path / "site.yaml"
    source.write_text("kind: slurm\ndata_root: /scratch\nmachine_class: test\n")
    with pytest.raises(ForgeError, match="partition"):
        bench_exec.add_executor(home, "hpc", source)


# uses: bench


def _git(root, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=root,
                   check=True, capture_output=True)


def _shell(tmp_path):
    bindir = tmp_path / "pybin"
    bindir.mkdir()
    wrapper = bindir / "python3"
    wrapper.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    wrapper.chmod(0o755)
    shell = tmp_path / "env.sh"
    shell.write_text(f'export PATH="{bindir}:$PATH"\n')
    return shell


def test_uses_bench_follows_the_recorded_run_and_the_subject(home, tmp_path):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "lib.py").write_text("VALUE = 1\n")
    _dump(root / "bench.yaml", {
        "kind": "bench", "name": "demo", "subject": "code",
        "default_profile": "smoke", "profiles": {"smoke": {"cases": ["*"]}},
        "software": {"code": {"source": "src"}},
        "cases": {"matrix": {"label": ["demo"]}, "name": "${label}"},
        "steps": [{
            "name": "work", "software": ["code"], "reuse": False,
            "commands": [[sys.executable, "-c", "from pathlib import Path; Path('out.txt').write_text('ok')"]],
            "outputs": {"out": "out.txt"},
        }],
    })
    test_card = root / "tests" / "jforge-tests.yaml"
    _dump(test_card, {
        "schema_version": 2, "kind": "checker", "id": "demo", "project": "..",
        "environment": {"shell": str(_shell(tmp_path))},
        "checks": [{"id": "sample", "uses": {"bench": "../bench.yaml", "profile": "smoke"}}],
        "profiles": {"acceptance": ["sample"]}, "default_profile": "acceptance",
    })
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init", "--allow-empty")
    with pytest.raises(ForgeError, match="relative"):
        from jarvis_forge.checker import validate_checks
        validate_checks([{"id": "bad", "uses": {"bench": "/tmp/bench.yaml", "profile": "smoke"}}])

    early = testing_run.run(home, test_card, profile="acceptance")
    assert early["status"] == "failed"
    assert "No bench run covers" in early["runs"][0]["steps"][0]["error"]

    bench.run(home, root / "bench.yaml")
    accepted = testing_run.run(home, test_card, profile="acceptance")
    assert accepted["status"] == "passed"
    assert accepted["summary"]["accepted"] is True
    assert main(["--home", str(home.root), "test", "status", str(test_card), "--profile", "acceptance"]) == 0

    (root / "src" / "lib.py").write_text("VALUE = 2\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "edit")
    changed = testing_run.run(home, test_card, profile="acceptance")
    assert changed["status"] == "failed"
    assert "software changed" in changed["runs"][0]["steps"][0]["error"]
    assert main(["--home", str(home.root), "test", "status", str(test_card), "--profile", "acceptance"]) == 1

    bench.run(home, root / "bench.yaml")
    (root / "src" / "lib.py").write_text("VALUE = 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "restore")
    restored = testing_run.run(home, test_card, profile="acceptance")
    assert restored["status"] == "failed"
    assert "software changed" in restored["runs"][0]["steps"][0]["error"]


@pytest.mark.parametrize("queue,accounting", [
    ("exit 1", "echo '1|NODE_FAIL'"),
    ("exit 0", "echo '1|NODE_FAIL'; exit 1"),
    ("exit 0", "exit 0"),
    ("exit 0", "echo '1|COMPLETED'"),
    ("exit 0", "echo '1.batch|FAILED'; echo '2|NODE_FAIL'"),
    ("exit 0", "echo '1|FAILED'; echo '1|RUNNING'"),
])
def test_slurm_absence_does_not_authorize_retry(home, tmp_path, slurm, monkeypatch, queue, accounting):
    """Repeated status calls cannot consume a retry or free capacity on a query error."""
    monkeypatch.setenv("JFORGE_FAKE_SLURM_MODE", "hold")
    _executor(home, tmp_path, queued=1)
    card = _card(tmp_path / "work", labels=("one", "two"))
    run = bench.run(home, card, executor="hpc", detach=True)
    folder = Path(run["path"])
    initial = read_json(folder / "slurm.json")
    for name, command in [("squeue", queue), ("sacct", accounting)]:
        tool = tmp_path / "fake-bin" / name
        tool.unlink()
        tool.write_text("#!/bin/sh\n" + command + "\n")
        tool.chmod(0o755)
    for _ in range(2):
        assert bench.status(home, run["run_id"])["status"] == "running"
        assert read_json(folder / "slurm.json") == initial
    assert json.loads((slurm / "state.json").read_text())["submits"] == 1


def test_slurm_receipt_before_next_wave(home, tmp_path, slurm, monkeypatch):
    """A later batch losing its acknowledgement cannot erase an earlier allocation."""
    _executor(home, tmp_path, array_limit=1)
    card = _card(tmp_path / "work", repeats=2)
    script = tmp_path / "fake-bin/sbatch"
    script.unlink()
    script.write_text('#!/bin/sh\necho submit >> "$JFORGE_FAKE_SLURM/calls"\n'
                      'if [ "$(wc -l < "$JFORGE_FAKE_SLURM/calls")" -eq 1 ]; then echo "42;site"; else echo bad; fi\n')
    script.chmod(0o755)
    with pytest.raises(ForgeError, match="Cannot confirm"):
        bench.run(home, card, executor="hpc", detach=True)
    folder, = (home.root / "runs").glob("*-bench")
    receipt = read_json(folder / "slurm.json")
    assert receipt["tasks"]["demo/work/0"]["job"] == "42"
    assert receipt["submitting"]["indexes"] == [1]
    with pytest.raises(ForgeError, match="Unconfirmed"):
        bench.status(home, folder.name)
    assert (slurm / "calls").read_text().splitlines() == ["submit", "submit"]


def test_slurm_preserves_live_array_slots(home, tmp_path, slurm, monkeypatch):
    """An array parent, another slot or a job step cannot stand in for the requested slot."""
    monkeypatch.setenv("JFORGE_FAKE_SLURM_MODE", "hold")
    _executor(home, tmp_path)
    card = _card(tmp_path / "work", repeats=3)
    run = bench.run(home, card, executor="hpc", detach=True)
    folder = Path(run["path"])
    for name, command in [("squeue", "exit 0"), ("sacct", "echo '1|FAILED'; echo '1_0.batch|FAILED'; echo '1_1|NODE_FAIL'; echo '1_2|RUNNING'")]:
        tool = tmp_path / "fake-bin" / name
        tool.unlink()
        tool.write_text('#!/bin/sh\necho ' + name + ' >> "$JFORGE_FAKE_SLURM/queries"\n' + command + '\n')
        tool.chmod(0o755)
    assert bench.status(home, run["run_id"])["status"] == "running"
    assert (slurm / "queries").read_text().splitlines() == ["squeue", "sacct"]
    assert [r["indexes"] for r in _jobs(folder)] == [[0, 1, 2], [1]]
    monkeypatch.setenv("SLURM_ARRAY_JOB_ID", "1")
    monkeypatch.setenv("SLURM_ARRAY_TASK_ID", "1")
    with pytest.raises(ForgeError, match="does not own"):
        bench_exec.exec_task(folder, "demo/work/1")
    monkeypatch.setenv("SLURM_ARRAY_JOB_ID", "2")
    monkeypatch.setenv("SLURM_ARRAY_TASK_ID", "0")
    with pytest.raises(ForgeError, match="does not own"):
        bench_exec.exec_task(folder, "demo/work/1")


def test_slurm_duplicate_worker_and_independent_slots(home, tmp_path, slurm, monkeypatch):
    """Real worker processes race for one repeat while its sibling must still run."""
    import time

    monkeypatch.setenv("JFORGE_FAKE_SLURM_MODE", "hold")
    data = _executor(home, tmp_path)
    card = _card(tmp_path / "work", repeats=2)
    config = yaml.safe_load(card.read_text())
    program = """
import os, time
from pathlib import Path
root = Path(os.environ["JFORGE_FAKE_SLURM"])
i = os.environ["REPEAT_INDEX"]
with (root / "entered").open("a") as trace:
    trace.write(i + "\\n")
if i == "0":
    for _ in range(600):
        if (root / "release").exists():
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("controller failed to release worker")
Path("out.txt").write_text(i)
"""
    config["steps"][0]["commands"] = [[sys.executable, "-c", program]]
    _dump(card, config)
    run = bench.run(home, card, executor="hpc", detach=True)
    folder = Path(run["path"])
    def launch(index):
        env = dict(os.environ, SLURM_ARRAY_JOB_ID="1", SLURM_ARRAY_TASK_ID=str(index))
        return subprocess.Popen([sys.executable, "-m", "jarvis_forge", "bench", "exec-task", str(folder),
                                 f"demo/work/{index}"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    first = launch(0)
    try:
        for _ in range(200):
            if (slurm / "entered").exists() or first.poll() is not None:
                break
            time.sleep(0.05)
        assert (slurm / "entered").is_file(), first.communicate(timeout=1)
        duplicate = launch(0)
        other = launch(1)
        out, err = duplicate.communicate(timeout=15)
        assert duplicate.returncode != 0 and b"writer" in err, (out, err)
        out, err = other.communicate(timeout=15)
        assert other.returncode == 0, (out, err)
        assert first.poll() is None
        # Even a stale failure response cannot reassign the live writer.
        state = json.loads((slurm / "state.json").read_text())
        state["jobs"]["1"].update(queued=False, state="NODE_FAIL")
        (slurm / "state.json").write_text(json.dumps(state))
        assert bench.status(home, run["run_id"])["status"] == "running"
        assert len(_jobs(folder)) == 1
    finally:
        (slurm / "release").touch()
        out, err = first.communicate(timeout=15)
    assert first.returncode == 0, (out, err)
    assert (slurm / "entered").read_text().splitlines() == ["0", "1"]
    assert bench.status(home, run["run_id"])["status"] == "reported"
    for i in range(2):
        slot = data / "demo" / "smoke" / "demo" / "work" / f"{i+1:04d}-repeat"
        assert (slot / "out.txt").read_text() == str(i)
        assert bench._read_done(slot)["run"] == run["run_id"]


@pytest.mark.parametrize("terminal", ["NODE_FAIL", "COMPLETED"])
def test_slurm_late_receipt_and_scalar_identity(home, tmp_path, slurm, monkeypatch, terminal):
    """A completed scheduler row does not prove success and a later worker can still finish."""
    data = _executor(home, tmp_path)
    monkeypatch.setenv("JFORGE_FAKE_SLURM_MODE", "hold")
    card = _card(tmp_path / "work", reuse=True)
    run = bench.run(home, card, executor="hpc", detach=True)
    folder = Path(run["path"])
    state = json.loads((slurm / "state.json").read_text())
    state["jobs"]["1"].update(state="COMPLETED", queued=False)
    (slurm / "state.json").write_text(json.dumps(state))
    monkeypatch.setattr(bench_exec.slurm, "VISIBILITY_GRACE", 0)
    assert bench_exec.watch(home, run["run_id"])["status"] == "uncertain"
    assert read_json(folder / "result.json")["status"] == "running"
    assert bench.status(home, run["run_id"])["waiting_for"] == ["1"]
    for job in (None, "99"):
        if job:
            monkeypatch.setenv("SLURM_JOB_ID", job)
        with pytest.raises(ForgeError, match="does not own"):
            bench_exec.exec_task(folder, "demo/work/0")
    monkeypatch.setenv("SLURM_JOB_ID", "1")
    root = data / "demo/smoke/demo/work"
    existing = root / "0001-repeat.partial"
    existing.mkdir(parents=True)
    (existing / "old").write_text("prior attempt")
    bench_exec.exec_task(folder, "demo/work/0")
    bench_exec.exec_task(folder, "demo/work/0")
    assert (existing / "old").read_text() == "prior attempt"
    assert bench._read_done(root / "0001-repeat")["allocation"] == {"job": "1", "slot": None}
    # Simulate a process dying immediately after publishing the completed directory.
    (folder / "tasks/demo/work.0/state.json").unlink()
    state["jobs"]["1"]["state"] = terminal
    (slurm / "state.json").write_text(json.dumps(state))
    assert bench_exec.watch(home, run["run_id"])["status"] == "reported"
    assert len(_jobs(folder)) == 1


def test_slurm_corrupt_orphan_is_not_a_receipt(home, tmp_path, slurm, monkeypatch):
    """An orphaned directory cannot restore a task after same-size output corruption."""
    data = _executor(home, tmp_path)
    monkeypatch.setenv("JFORGE_FAKE_SLURM_MODE", "hold")
    run = bench.run(home, _card(tmp_path / "work", reuse=True), executor="hpc", detach=True)
    folder = Path(run["path"])
    monkeypatch.setenv("SLURM_JOB_ID", "1")
    bench_exec.exec_task(folder, "demo/work/0")
    receipt = folder / "tasks/demo/work.0/state.json"
    receipt.unlink()
    output = data / "demo/smoke/demo/work/0001-repeat/out.txt"
    stat = output.stat()
    output.write_text("no")
    os.utime(output, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    with pytest.raises(ForgeError, match="does not match its receipt"):
        bench.status(home, run["run_id"])
    assert not receipt.exists() and len(_jobs(folder)) == 1
    assert read_json(folder / "result.json")["status"] == "running"


@pytest.mark.parametrize("failure", [FileNotFoundError(), subprocess.TimeoutExpired("squeue", 1)])
def test_slurm_unavailable_queries_are_inconclusive(monkeypatch, failure):
    def unavailable(*args, **kwargs):
        raise failure
    monkeypatch.setattr(subprocess, "run", unavailable)
    snapshot = bench_exec.slurm.Snapshot()
    assert snapshot.state("42", 0) == bench_exec.slurm.UNKNOWN
    assert snapshot.waiting == {"42"}


def test_bench_refusal_resume(home, tmp_path, slurm):
    """An explicit refusal is retryable only on resume, never by passive polling."""
    _executor(home, tmp_path)
    script = tmp_path / "fake-bin/sbatch"
    target = script.readlink()
    script.unlink()
    script.write_text("#!/bin/sh\necho rejected >&2; exit 1\n")
    script.chmod(0o700)
    with pytest.raises(bench_exec.slurm.Rejected):
        bench.run(home, _card(tmp_path / "card"), executor="hpc", detach=True)
    folder, = (home.root / "runs").glob("*-bench")
    script.unlink()
    script.symlink_to(target)
    with pytest.raises(ForgeError, match="rejected"):
        bench.status(home, folder.name)
    assert not (slurm / "state.json").exists()
    assert bench.resume(home, folder.name)["status"] == "reported"
    assert read_json(slurm / "state.json")["submits"] == 1


def _tool(tmp_path, name, body):
    tool = tmp_path / "fake-bin" / name
    tool.unlink(missing_ok=True)
    tool.write_text("#!/bin/sh\n" + body + "\n")
    tool.chmod(0o755)


PURGED = "echo 'slurm_load_jobs error: Invalid job id specified' >&2; exit 1"


def test_purged_job_is_retried_from_accounting(home, tmp_path, slurm, monkeypatch):
    """Slurm forgets a finished job, but accounting still authorizes the declared retry."""
    monkeypatch.setenv("JFORGE_FAKE_SLURM_MODE", "node_fail_once")
    _executor(home, tmp_path)
    run = bench.run(home, _card(tmp_path / "card"), executor="hpc", detach=True)
    _tool(tmp_path, "squeue", PURGED)
    # Without an accounting answer the same allocation stays in place.
    source = (tmp_path / "fake-bin/sacct").readlink()
    _tool(tmp_path, "sacct", "exit 1")
    assert bench.status(home, run["run_id"])["waiting_for"] == ["1"]
    assert read_json(slurm / "state.json")["submits"] == 1
    (tmp_path / "fake-bin/sacct").unlink()
    (tmp_path / "fake-bin/sacct").symlink_to(source)
    bench.status(home, run["run_id"])
    assert read_json(slurm / "state.json")["submits"] == 2


def test_cancel_a_purged_job(home, tmp_path, slurm, monkeypatch):
    """A job that left the controller needs no signal. An unreachable controller proves nothing."""
    monkeypatch.setenv("JFORGE_FAKE_SLURM_MODE", "hold")
    _executor(home, tmp_path)
    run = bench.run(home, _card(tmp_path / "card"), executor="hpc", detach=True)
    _tool(tmp_path, "scancel", "echo 'Unable to contact slurm controller' >&2; exit 1")
    _tool(tmp_path, "squeue", "echo 'Unable to contact slurm controller' >&2; exit 1")
    with pytest.raises(ForgeError, match="Cannot cancel Slurm job 1") as caught:
        bench_exec.cancel(home, run["run_id"], yes=True)
    assert "--abandon" in caught.value.hint
    assert bench.status(home, run["run_id"])["status"] == "running"
    _tool(tmp_path, "squeue", PURGED)
    assert bench_exec.cancel(home, run["run_id"], yes=True)["status"] == "cancelled"
    assert "abandoned" not in read_json(Path(run["path"]) / "slurm.json")


def test_bench_abandons_a_lost_submission(home, tmp_path, slurm, monkeypatch):
    """Only an explicit choice closes a lost receipt, and its late worker cannot write."""
    _executor(home, tmp_path)
    card = _card(tmp_path / "card")
    script = (tmp_path / "fake-bin/sbatch").readlink()
    _tool(tmp_path, "sbatch", "echo 'sbatch: error: Batch job submission failed: "
                              "Socket timed out on send/recv operation' >&2; exit 1")
    with pytest.raises(ForgeError, match="Cannot confirm"):
        bench.run(home, card, executor="hpc", detach=True)
    folder, = (home.root / "runs").glob("*-bench")
    token = read_json(folder / "slurm.json")["submitting"]["token"]
    for call in (lambda: bench.status(home, folder.name), lambda: bench_exec.cancel(home, folder.name, yes=True)):
        with pytest.raises(ForgeError, match="Unconfirmed") as caught:
            call()
        assert token in caught.value.hint and "--abandon" in caught.value.hint
    with pytest.raises(ForgeError, match="--yes"):
        bench_exec.cancel(home, folder.name, abandon=True)
    assert bench_exec.cancel(home, folder.name, yes=True, abandon=True)["status"] == "cancelled"
    record = read_json(folder / "slurm.json")
    assert "submitting" not in record and record["abandoned"][0]["token"] == token
    monkeypatch.setenv("SLURM_JOB_NAME", token)
    monkeypatch.setenv("SLURM_JOB_ID", "9")
    with pytest.raises(ForgeError, match="No confirmed Slurm allocation"):
        bench_exec.exec_task(folder, "demo/work/0")
    monkeypatch.delenv("SLURM_JOB_NAME")
    monkeypatch.delenv("SLURM_JOB_ID")
    (tmp_path / "fake-bin/sbatch").unlink()
    (tmp_path / "fake-bin/sbatch").symlink_to(script)
    assert bench.run(home, card, executor="hpc")["status"] == "reported"
    assert read_json(slurm / "state.json")["submits"] == 1


def test_bench_worker_confirms_lost_array(home, tmp_path, slurm, monkeypatch):
    """Confirm an array by its ticket and slot, then fence a stale worker after requeue."""
    _executor(home, tmp_path)
    script = tmp_path / "fake-bin/sbatch"
    script.unlink()
    script.write_text("#!/bin/sh\necho 22; exit 1\n")
    script.chmod(0o700)
    with pytest.raises(ForgeError, match="Cannot confirm"):
        bench.run(home, _card(tmp_path / "card", repeats=2), executor="hpc", detach=True)
    folder, = (home.root / "runs").glob("*-bench")
    intent = read_json(folder / "slurm.json")["submitting"]
    monkeypatch.setenv("SLURM_JOB_NAME", intent["token"])
    monkeypatch.setenv("SLURM_ARRAY_JOB_ID", "22")
    monkeypatch.setenv("SLURM_ARRAY_TASK_ID", "0")
    monkeypatch.setenv("SLURM_RESTART_COUNT", "0")
    key = "demo/work/1"
    with pytest.raises(ForgeError, match="does not own"):
        bench_exec.exec_task(folder, key)
    assert read_json(folder / "slurm.json")["submitting"] == intent
    monkeypatch.setenv("SLURM_ARRAY_TASK_ID", "1")
    with monkeypatch.context() as patch:
        def crash(*args, **kwargs):
            raise KeyboardInterrupt
        patch.setattr(bench, "_run_repeat", crash)
        with pytest.raises(KeyboardInterrupt):
            bench_exec.exec_task(folder, key)
    with pytest.raises(ForgeError, match="generation"):
        bench_exec.exec_task(folder, key)
    monkeypatch.setenv("SLURM_RESTART_COUNT", "1")
    bench_exec.exec_task(folder, key)
    monkeypatch.setenv("SLURM_ARRAY_TASK_ID", "0")
    bench_exec.exec_task(folder, "demo/work/0")
    assert bench.status(home, folder.name)["status"] == "reported"
    jobs = read_json(folder / "slurm.json")
    assert len(jobs["jobs"]) == 1 and jobs["tasks"][key]["attempts"] == 1
