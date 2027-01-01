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
        patch.setattr(queue.slurm.Snapshot, "state", lambda self, job, slot: "COMPLETED")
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


def test_uncertain_scheduler_preserves_worker_receipt(scheduler, monkeypatch):
    """Unrelated, ambiguous and missing scheduler responses cannot supersede an array allocation."""
    home, project, log, cli = scheduler
    job = cli(*SUBMIT)
    folder = queue.locate(project, job["job_id"])
    monkeypatch.setattr(queue, "VISIBILITY_GRACE", 0)
    for query, account in [
        ("exit 1", "echo '4321_0|FAILED'"),
        ("exit 0", "echo '4321_0|NODE_FAIL'; exit 1"),
        ("exit 0", "echo '4321|CANCELLED'; echo '4321_1|FAILED'; echo '4321_0.batch|FAILED'"),
        ("exit 0", "exit 0"),
    ]:
        for name, body in (("squeue", query), ("sacct", account)):
            (log.parent / "commands" / name).write_text("#!/bin/sh\n" + body + "\n")
        assert queue.inspect(folder, home=home, watch=True)["status"] == "uncertain"
        assert queue._read(folder)["status"] == "queued"
        assert cli(*SUBMIT)["job_id"] == job["job_id"]
    monkeypatch.setenv("SLURM_ARRAY_JOB_ID", "4321")
    monkeypatch.setenv("SLURM_ARRAY_TASK_ID", "1")
    with pytest.raises(queue.ForgeError, match="does not own"):
        queue.worker(home, project, job["job_id"], 0)
    monkeypatch.setenv("SLURM_ARRAY_TASK_ID", "0")
    assert queue.worker(home, project, job["job_id"], 0)["state"] == "passed"
    assert len(log.read_text().splitlines()) == 1


def test_resume_refused_wave(scheduler):
    """Retry only the refused suffix, preserving the first wave and its dependency."""
    home, project, log, cli = scheduler
    other = project / "bin/second.yaml"
    other.write_text((project / "bin/arithmetic.yaml").read_text().replace("name: arithmetic", "name: second"))
    manifest = project / "jarvis.forge.yaml"
    manifest.write_text(manifest.read_text() + "  - card: bin/second.yaml\n    plan: daily\n")
    script = log.parent / "commands/sbatch"
    script.write_text("""#!/bin/sh
echo "$@" >> "$LOG"
case $(wc -l < "$LOG" | tr -d ' ') in
1) echo 101 ;;
2) echo 'sbatch: error: Batch job submission failed: Invalid partition name specified' >&2; exit 1 ;;
*) echo 102 ;;
esac
""")
    row = cli("run", "--executor", "cluster", "--detach", code=1)
    assert row["status"] == "rejected" and row["rejected"]["indexes"] == [1]
    assert row["tasks"][0]["scheduler_id"] == "101"
    key = row["job_id"]
    assert cli("show", key)["status"] == "rejected"
    resumed = cli("run", "--resume", key, "--detach")
    assert resumed["status"] == "queued" and "rejected" not in resumed
    assert [t["scheduler_id"] for t in resumed["tasks"]] == ["101", "102"]
    assert cli("run", "--resume", key, "--detach")["job_id"] == key
    lines = log.read_text().splitlines()
    assert len(lines) == 3 and "--dependency=afterany:101" in lines[2]


def test_lost_receipt_reconnect(scheduler, monkeypatch):
    """A timeout needs a unique matching allocation before any more work is sent."""
    home, project, log, cli = scheduler
    with monkeypatch.context() as patch:
        def lost(cmd, **kwargs):
            if cmd[0] == "sbatch":
                log.write_text("sent")
                raise subprocess.TimeoutExpired(cmd, 60)
            return original(cmd, **kwargs)
        original = subprocess.run
        patch.setattr(subprocess, "run", lost)
        row = cli(*SUBMIT, code=1)
    token = row["submitting"]["token"]
    key = row["job_id"]
    assert row["status"] == "uncertain"
    for reply in ["", "50_0|unrelated", f"50|{token}", f"50_7|{token}", f"50_0|{token}\n51_0|{token}"]:
        (log.parent / "commands/squeue").write_text(f"#!/bin/sh\necho '{reply}'\n")
        assert cli(*SUBMIT, code=1)["status"] == "uncertain"
    (log.parent / "commands/squeue").write_text(f"#!/bin/sh\necho '50_0|{token}'\n")
    row = cli("run", "--resume", key, "--detach")
    assert row["tasks"][0]["scheduler_id"] == "50" and "submitting" not in row
    assert log.read_text() == "sent"


def test_worker_recovers_and_requeues(scheduler, monkeypatch):
    """Only the matching worker can repair a lost receipt or resume a crashed generation."""
    home, project, log, cli = scheduler
    (log.parent / "commands/sbatch").write_text('#!/bin/sh\necho sent >> "$LOG"; echo malformed\n')
    row = cli(*SUBMIT, code=1)
    key = row["job_id"]
    monkeypatch.setenv("SLURM_ARRAY_JOB_ID", "88")
    monkeypatch.setenv("SLURM_JOB_NAME", "other")
    with pytest.raises(queue.ForgeError):
        queue.worker(home, project, key, 0)
    monkeypatch.setenv("SLURM_JOB_NAME", row["submitting"]["token"])
    monkeypatch.setenv("SLURM_RESTART_COUNT", "0")
    with monkeypatch.context() as patch:
        def crashed(*args, **kwargs):
            raise KeyboardInterrupt
        patch.setattr(queue, "resume_run", crashed)
        with pytest.raises(KeyboardInterrupt):
            queue.worker(home, project, key, 0)
    with pytest.raises(queue.ForgeError, match="generation"):
        queue.worker(home, project, key, 0)
    monkeypatch.setenv("SLURM_RESTART_COUNT", "1")
    completed = queue.worker(home, project, key, 0)
    assert completed["state"] == "passed" and completed["generation"] == 1
    assert queue.worker(home, project, key, 0) == completed
    assert cli("show", key)["status"] == "passed" and log.read_text() == "sent\n"


REFUSED = [
    "sbatch: error: QOSMaxSubmitJobPerUserLimit\nsbatch: error: Batch job submission failed: "
    "Job violates accounting/QOS policy (job submit limit, user's size and/or time limits)",
    "sbatch: error: AssocMaxSubmitJobLimit\nsbatch: error: Batch job submission failed: "
    "Job violates accounting/QOS policy (job submit limit, user's size and/or time limits)",
    "sbatch: error: Memory specification can not be satisfied\n"
    "sbatch: error: Batch job submission failed: Requested node configuration is not available",
    "Welcome to the cluster.\nMaintenance on Friday.\n"
    "sbatch: error: Batch job submission failed: Invalid account or account/partition combination specified",
    "sbatch: error: Batch job submission failed: Requested time limit is invalid (missing or exceeds some limit)",
    "sbatch: error: Batch job submission failed: Invalid generic resource (gres) specification",
    "sbatch: error: Batch job submission failed: Access/permission denied",
    "sbatch: error: Slurm job queue full, sleeping and retrying\n"
    "sbatch: error: Batch job submission failed: MaxJobCount limit reached",
    "sbatch: unrecognized option '--constrain'\nTry \"sbatch --help\" for more information",
    "sbatch: error: Invalid --time specification",
]
LOST = [
    "sbatch: error: Batch job submission failed: Socket timed out on send/recv operation",
    "sbatch: error: Batch job submission failed: Unable to contact slurm controller (connect failure)",
    "sbatch: error: Batch job submission failed: Unexpected message received",
    "sbatch: error: Batch job submission failed: Unspecified error",
    # A refusal quoted elsewhere cannot override the final reply.
    "Invalid partition names are rejected here.\nsbatch: error: Invalid account\n"
    "sbatch: error: Batch job submission failed: Unable to contact slurm controller (receive failure)",
    "Access denied to idle sessions after an hour.\nsbatch: error: Connection reset by peer",
]


@pytest.mark.parametrize("reply", REFUSED)
def test_controller_refusal_is_not_a_lost_receipt(monkeypatch, reply):
    """A policy name, a partial diagnosis or a site banner can precede the refusal."""
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(
        args, 1, stdout="", stderr=reply + "\n"))
    with pytest.raises(queue.slurm.Rejected):
        queue.slurm.submit(["sbatch", "--parsable", "test.sh"])


def test_submission_diagnostics_are_not_receipts(monkeypatch):
    """Neither a broken transport nor a nonzero exit carrying a job ID is safe to replay."""
    for code, output, error in [(1, "", "sbatch: error: Invalid response received"),
                                (1, "45", "rejected"), (-15, "", "rejected"), (0, "45\n46", ""),
                                *((1, "", reply) for reply in LOST)]:
        monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(
            args, code, stdout=output, stderr=error))
        with pytest.raises(queue.ForgeError, match="Cannot confirm"):
            queue.slurm.submit(["sbatch", "--parsable", "test.sh"])


def test_requeue_interrupted_command(scheduler, monkeypatch):
    """A stopped process can restart, but a completed step must remain published once."""
    import time
    home, project, log, cli = scheduler
    path = project / "bin/arithmetic.yaml"
    card = yaml.safe_load(path.read_text())
    card["modules"]["sum"]["inputs"] = {"function": "subprocess.call", "args": [["sleep", "2"]]}
    card["parameters"]["expected"] = 0
    path.write_text(json.dumps(card))
    job = cli(*SUBMIT)
    key = job["job_id"]
    script = queue.locate(project, key) / "0001-submit.sh"
    run = project / ".jforge/runs" / job["tasks"][0]["directory"]
    monkeypatch.setenv("SLURM_ARRAY_JOB_ID", "4321")
    monkeypatch.setenv("SLURM_RESTART_COUNT", "0")
    with subprocess.Popen(["bash", str(script)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as first:
        try:
            for _ in range(300):
                if list(run.glob("modules/**/stdout.log")) or first.poll() is not None:
                    break
                time.sleep(.05)
        finally:
            first.terminate()
            first.wait(timeout=15)
    assert not (run / "completion.json").exists()
    receipt, = run.glob("modules/**/outcome.json")
    assert json.loads(receipt.read_text())["process"]["killed"] == "cancelled"
    monkeypatch.setenv("SLURM_RESTART_COUNT", "1")
    assert queue.worker(home, project, key, 0)["state"] == "passed"
    assert len(list(run.glob("modules/*/*-preempted/outcome.json"))) == 1
    assert cli("show", key)["status"] == "passed"
    assert len(log.read_text().splitlines()) == 1


PURGED = "echo 'slurm_load_jobs error: Invalid job id specified' >&2; exit 1"


def command(log, name, body):
    (log.parent / "commands" / name).write_text("#!/bin/sh\n" + body + "\n")


def test_policy_limit_can_be_retried(scheduler):
    """Freed quota must not leave a refused record job stuck."""
    home, project, log, cli = scheduler
    command(log, "sbatch", "echo 'sbatch: error: QOSMaxSubmitJobPerUserLimit' >&2\n"
            "echo \"sbatch: error: Batch job submission failed: Job violates accounting/QOS policy\" >&2; exit 1")
    row = cli(*SUBMIT, code=1)
    assert row["status"] == "rejected"
    command(log, "sbatch", 'echo "$@" >> "$LOG"; echo 4321')
    again = cli(*SUBMIT)
    assert again["job_id"] == row["job_id"] and again["status"] == "queued"
    assert len(log.read_text().splitlines()) == 1


def test_purged_job_uses_accounting(scheduler):
    """The controller forgets finished jobs. Accounting still confirms the lost node."""
    home, project, log, cli = scheduler
    job = cli(*SUBMIT)
    command(log, "squeue", PURGED)
    command(log, "sacct", "echo '4321_0|NODE_FAIL'")
    assert cli("show", job["job_id"], "--watch")["status"] == "interrupted"
    assert cli(*SUBMIT, "--redo")["job_id"] != job["job_id"]


def test_purged_job_without_accounting_can_be_cancelled(scheduler, monkeypatch):
    """A site without accounting leaves the outcome open until the user closes the job."""
    home, project, log, cli = scheduler
    job = cli(*SUBMIT)
    folder = queue.locate(project, job["job_id"])
    command(log, "squeue", PURGED)
    command(log, "sacct", "echo 'Slurm accounting storage is disabled' >&2; exit 1")
    with monkeypatch.context() as patch:
        patch.setattr(queue, "VISIBILITY_GRACE", 0)
        view = queue.inspect(folder, home=home, watch=True)
    assert view["status"] == "uncertain" and f"playlist cancel {job['job_id']}" in view["error"]
    assert cli(*SUBMIT)["job_id"] == job["job_id"]
    command(log, "scancel", "echo 'scancel: error: Kill job error on job id 4321: Invalid job id specified' >&2; exit 1")
    assert cli("playlist", "cancel", job["job_id"])["status"] == "cancelled"
    assert cli(*SUBMIT)["job_id"] != job["job_id"]


def test_only_the_user_closes_an_unconfirmed_submission(scheduler, monkeypatch):
    """Closing a lost receipt frees the record and locks out a worker that still arrives."""
    home, project, log, cli = scheduler
    command(log, "sbatch", 'echo sent >> "$LOG"\n'
            "echo 'sbatch: error: Batch job submission failed: Socket timed out on send/recv operation' >&2; exit 1")
    row = cli(*SUBMIT, code=1)
    key, token = row["job_id"], row["submitting"]["token"]
    assert row["status"] == "uncertain"
    assert token in row["error"]["message"] and "--abandon" in row["error"]["message"]
    refused = cli("playlist", "cancel", key, code=2)
    assert "--abandon" in refused["error"]["hint"]
    assert cli("show", key)["status"] == "uncertain"
    closed = cli("playlist", "cancel", key, "--abandon")
    assert closed["status"] == "cancelled" and closed["abandoned"][0]["token"] == token
    assert "submitting" not in closed and "error" not in closed
    monkeypatch.setenv("SLURM_ARRAY_JOB_ID", "77")
    monkeypatch.setenv("SLURM_JOB_NAME", token)
    with pytest.raises(queue.ForgeError, match="does not own"):
        queue.worker(home, project, key, 0)
    assert not list((project / ".jforge/runs").glob("*/modules"))
    command(log, "sbatch", 'echo sent >> "$LOG"; echo 78')
    assert cli(*SUBMIT)["job_id"] != key
    assert log.read_text() == "sent\nsent\n"


def test_abandon_an_unreachable_job(scheduler):
    """A broken scancel is reported first. The user can still close the job with a record of it."""
    home, project, log, cli = scheduler
    job = cli(*SUBMIT)
    command(log, "scancel", "echo 'Unable to contact slurm controller' >&2; exit 1")
    command(log, "squeue", "echo 'Unable to contact slurm controller' >&2; exit 1")
    assert "--abandon" in cli("playlist", "cancel", job["job_id"], code=1)["error"]["hint"]
    assert cli("show", job["job_id"])["status"] == "queued"
    closed = cli("playlist", "cancel", job["job_id"], "--abandon")
    assert closed["status"] == "cancelled"
    assert closed["abandoned"] == [{"job": "4321", "reason": "Unable to contact slurm controller"}]
    cli("playlist", "cancel", "0099-job", "--abandon", code=2)


def test_cancel_text_output(scheduler, capsys):
    home, _, _, cli = scheduler
    job = cli(*SUBMIT)
    assert main(["--home", str(home.root), "playlist", "cancel", job["job_id"]]) == 0
    shown = capsys.readouterr().out
    assert job["job_id"] in shown and "Status: cancelled" in shown
