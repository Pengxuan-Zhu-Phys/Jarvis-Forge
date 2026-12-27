"""Local Slurm command doubles run the real worker and evidence reader."""

import json
import os
from pathlib import Path
import subprocess

import pytest
import yaml

from jarvis_forge.cli import main
from jarvis_forge.storage import ForgeHome
from jarvis_forge.verification import commands, queue
from jarvis_forge.verification.delivery import create_project


@pytest.fixture
def scheduler(tmp_path, monkeypatch, capsys):
    project = create_project(tmp_path / "demo")
    home = ForgeHome(tmp_path / "forge")
    home.initialize()
    scripts = tmp_path / "commands"
    scripts.mkdir()
    for name, code in {
        "sbatch": 'echo "$@" >> "$LOG"; echo 4321',
        "scancel": 'echo "cancel $1" >> "$LOG"',
        "squeue": "exit 0",
        "sacct": "echo '4321_0|CANCELLED'",
    }.items():
        binary = scripts / name
        binary.write_text("#!/bin/sh\n" + code + "\n")
        binary.chmod(0o700)
    monkeypatch.chdir(project)
    monkeypatch.setenv("PATH", str(scripts) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("SLURM_ARRAY_TASK_ID", "0")
    log = tmp_path / "scheduler.log"
    monkeypatch.setenv("LOG", str(log))
    settings = tmp_path / "cluster.yaml"
    settings.write_text(yaml.safe_dump({"kind": "slurm", "partition": "test", "machine_class": "fixture",
                                        "array_limit": 1, "data_root": str(tmp_path)}))
    def cli(*args, code=0):
        rc = main(["--home", str(home.root), "--json", *args])
        output = capsys.readouterr()
        assert rc == code, (output.out, output.err)
        return json.loads(output.out)
    cli("project", "executor", "add", "cluster", "--file", str(settings))
    return home, project, log, cli


SUBMIT = ("run", "arithmetic.yaml", "--executor", "cluster", "--detach")


def test_frozen_worker_and_disconnect(scheduler, monkeypatch):
    """Submit once, reconnect before the worker starts, then execute the generated script and verify the archive."""
    home, project, log, cli = scheduler
    assert cli(*SUBMIT, "--dry-run")["executor"]["kind"] == "slurm"
    assert not log.exists()
    job = cli(*SUBMIT)
    assert job["status"] == "queued" and not job["accepted"]
    key = job["job_id"]
    assert cli(*SUBMIT)["job_id"] == key
    assert cli("run", "--resume", key, "--detach")["job_id"] == key
    assert len(log.read_text().splitlines()) == 1
    cli("run", "--resume", job["tasks"][0]["run_id"], code=1)
    monkeypatch.setenv("SLURM_ARRAY_JOB_ID", "4321")
    monkeypatch.setenv("SLURM_ARRAY_TASK_ID", "0")
    worker = queue.locate(project, key) / "0001-submit.sh"
    result = subprocess.run(["bash", str(worker)], text=True, capture_output=True, timeout=40)
    assert result.returncode == 0, (result.stdout, result.stderr)
    # Simulate a different client seeing the job file before the completion mark.
    folder = worker.parent
    mark = project / ".jforge/runs" / job["tasks"][0]["directory"] / "completion.json"
    hidden = mark.rename(mark.with_suffix(".pending"))
    assert queue.inspect(folder, home=home)["status"] == "uncertain"
    with monkeypatch.context() as patch:
        patch.setattr(queue, "VISIBILITY_GRACE", 0)
        assert queue.inspect(folder, home=home, watch=True)["status"] == "uncertain"
    assert queue._read(folder)["tasks"][0]["state"] == "passed"
    with monkeypatch.context() as patch:
        patch.setattr(queue.time, "sleep", lambda seconds: hidden.rename(mark))
        assert queue.inspect(folder, home=home, watch=True)["status"] == "passed"
    assert len(log.read_text().splitlines()) == 1
    assert cli("show", key, "--watch")["status"] == "passed"
    assert cli("project", "verify", "arithmetic.yaml", "--step", "sum")["verified"]
    assert cli("run", "--resume", key)["status"] == "passed"
    assert cli(*SUBMIT, "--redo")["job_id"] != key


def test_queue_rejects_change_between_submission_and_execution(scheduler, monkeypatch):
    """Invalidate pending work after a card edit and keep completed evidence tied to its executor."""
    home, project, log, cli = scheduler
    monkeypatch.setenv("SLURM_ARRAY_JOB_ID", "4321")
    job = cli(*SUBMIT)
    card = project / "bin/arithmetic.yaml"
    card.write_text(card.read_text() + "\n")
    assert queue.worker(home, project, job["job_id"], 0)["state"] == "stale"
    assert not list((project / ".jforge/runs").glob("*/modules"))
    second = cli(*SUBMIT)
    assert queue.worker(home, project, second["job_id"], 0)["state"] == "passed"
    (home.root / "executors/cluster.yaml").write_text("kind: local\n")
    stale = cli("project", "verify", "arithmetic.yaml", code=1)
    assert stale["records"][0]["reasons"][0]["code"] == "identity.executor"


def test_cancel_and_lost_job_do_not_dispatch_twice(scheduler, monkeypatch):
    """Cancel through the existing playlist command and reconcile jobs without a completed result."""
    home, project, log, cli = scheduler
    cli("run", "--detach", code=2)
    cli("run", "--executor", "missing", code=2)
    job = cli(*SUBMIT)
    assert cli("playlist", "cancel", job["job_id"])["status"] == "cancelled"
    monkeypatch.setenv("SLURM_ARRAY_JOB_ID", "4321")
    assert queue.worker(home, project, job["job_id"], 0)["state"] == "cancelled"
    assert log.read_text().splitlines()[-1] == "cancel 4321"
    later = cli(*SUBMIT)
    with monkeypatch.context() as patch:
        patch.setattr(queue, "VISIBILITY_GRACE", 0)
        patch.setattr(queue.bench_exec, "_accounted", lambda job, slots: {0: "COMPLETED"})
        folder = queue.locate(project, later["job_id"])
        assert queue.inspect(folder, home=home, watch=True)["status"] == "uncertain"
        assert queue._read(folder)["status"] == "queued"
    assert cli("show", later["job_id"], "--watch")["status"] == "interrupted"
    assert not list((project / ".jforge/runs").glob("*/modules"))


def test_queue_waves_and_rejected_submission(scheduler):
    """Respect the site array limit and retain ambiguous receipts so retries do not duplicate a submission."""
    home, project, log, cli = scheduler
    other = project / "bin/second.yaml"
    other.write_text((project / "bin/arithmetic.yaml").read_text().replace("name: arithmetic", "name: second"))
    manifest = project / "jarvis.forge.yaml"
    manifest.write_text(manifest.read_text() + "  - card: bin/second.yaml\n    plan: daily\n")
    result = cli("run", "--executor", "cluster", "--detach")
    first, second = log.read_text().splitlines()
    assert "--array=0-0%1" in first
    assert "--array=0-0%1" in second and "--dependency=afterany:4321" in second
    assert len(result["tasks"]) == 2
    assert result["tasks"][1]["slot"] == 0
    script = queue.locate(project, result["job_id"]) / "0002-submit.sh"
    env = dict(os.environ, SLURM_ARRAY_JOB_ID="4321")
    launched = subprocess.run(["bash", str(script)], text=True, capture_output=True, timeout=40, env=env)
    assert launched.returncode == 0, launched
    row = cli("show", result["job_id"])
    assert [t["state"] for t in row["tasks"]] == ["queued", "passed"]
    (log.parent / "commands/sbatch").write_text('#!/bin/sh\necho "unknown" >> "$LOG"\nexit 1\n')
    cli(*SUBMIT, code=1)
    assert cli(*SUBMIT, code=1)["status"] == "uncertain"
    assert log.read_text().splitlines().count("unknown") == 1
