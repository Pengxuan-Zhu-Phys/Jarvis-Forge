"""Submit frozen records as bounded Slurm arrays. Reconnect by receipt, never by replay."""

from __future__ import annotations

from pathlib import Path
import re
import os
import shlex
import subprocess
import sys
import time

from .. import bench_exec
from ..paths import directory_lock
from ..storage import ForgeError, read_json, record_invocation, write_json, write_text
from .errors import VerificationError
from .identity import canonical, digest_text
from .layout import reserve
from .preparation import _drafts, _home
from .resume import resume_run
from .run import execute_plan
from .sessions import project_root
from .validity import assess


TERMINAL = {"passed", "reported", "failed", "cancelled", "stale", "interrupted"}
JOB = re.compile(r"[0-9]{4,}-job")
# A shared filesystem may expose the job receipt before the run directory.
VISIBILITY_GRACE = 60.0


def resolve(home, name):
    spec = bench_exec.load_executor(_home(home), name)
    public = {key: spec.get(key) for key in ("name", "kind", "machine_class")}
    public["digest"] = digest_text(canonical({k: v for k, v in spec.items() if k != "path"}))
    return spec, public


def check(spec, draft, project, detach):
    kind = spec["kind"]
    for item in _drafts(draft):
        allowed = item["execution"].get("executors")
        if allowed and kind not in allowed:
            raise ForgeError(f"{item['source']['name']} does not permit the {kind} executor.")
    if kind == "slurm":
        root = Path(spec["data_root"])
        if not root.is_absolute() or not project.resolve().is_relative_to(root.resolve()):
            raise ForgeError(f"Prepare the project under the executor's shared data_root: {root}")
    elif detach:
        raise ForgeError("--detach requires a Slurm executor.")


def _base(project):
    for folder in (project / ".jforge", project / ".jforge/jobs", project / ".jforge/runs"):
        if folder.is_symlink():
            raise ForgeError(f"Refusing a symbolic link for execution data: {folder}")
    return project / ".jforge/jobs"


def locate(cwd, job):
    project = project_root(cwd)
    if not project or not JOB.fullmatch(job):
        return None
    folder = _base(project) / job
    if folder.is_symlink() or (folder / "metadata.json").is_symlink():
        raise ForgeError(f"Invalid job directory for {job}.")
    return folder if (folder / "metadata.json").is_file() else None


def _read(folder):
    row = read_json(folder / "metadata.json")
    if row.get("schema") != "jforge.verification-job/1" or row.get("job_id") != folder.name:
        raise ForgeError(f"Invalid job record: {folder}")
    for task in row["tasks"]:
        if (not re.fullmatch(r"[0-9]{4,}-run", task["directory"])
                or (folder.parents[1] / "runs" / task["directory"]).is_symlink()):
            raise ForgeError("Invalid task directory.")
    return row


def _save(folder, row):
    write_json(folder / "metadata.json", row)


def _batch(home, project, folder, spec, tasks, after):
    start = tasks[0]["index"]
    resources = tasks[0]["resources"]
    command = ["sbatch", "--parsable", "--partition=" + spec["partition"],
               "--array=" + f"0-{len(tasks)-1}%{min(len(tasks), spec['max_queued'])}",
               "--output=" + str(folder / "%A_%a.log"),
               "--cpus-per-task=" + str(resources.get("cores", 1))]
    if after:
        command.append("--dependency=afterany:" + after)
    if spec.get("account"):
        command.append("--account=" + spec["account"])
    if "memory" in resources:
        command.append("--mem=" + resources["memory"])
    if "time" in resources:
        from ..bench_cards import duration_seconds
        seconds = duration_seconds(resources["time"])
        command.append(f"--time={seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}")
    script = folder / f"{start+1:04d}-submit.sh"
    argv = [sys.executable, "-m", "jarvis_forge", "--home", str(home.root.absolute()),
            "project", "exec-task", folder.name]
    write_text(script, "\n".join(("#!/bin/bash", "set -e", spec["preamble"],
                                 "cd " + shlex.quote(str(project.absolute())),
                                 "exec " + shlex.join(argv) + f' "$((SLURM_ARRAY_TASK_ID + {start}))"', "")))
    sent = subprocess.run([*command, str(script)], capture_output=True, text=True)
    job = sent.stdout.strip().split(";")[0]
    if sent.returncode or not re.fullmatch("[0-9]+", job):
        raise ForgeError(f"Cannot confirm Slurm submission for {folder.name}: {sent.stderr or sent.stdout}")
    return job


def submit(home, project, draft, spec, public, runtimes, *, redo=False):
    home = _home(home)
    jobs = _base(project)
    key = digest_text(canonical([draft["digest"], public, sorted((k, v["binding"]) for k, v in runtimes.items())]))
    with directory_lock(jobs, ".submit.lock"):
        for folder in sorted(jobs.glob("*-job"), reverse=True):
            if folder.is_symlink() or not (folder / "metadata.json").is_file():
                continue
            old = _read(folder)
            if old["key"] == key and old["status"] not in TERMINAL:
                if redo:
                    raise ForgeError(f"Job {folder.name} has not finished. Check jforge show {folder.name}.")
                return old
        folder = reserve(jobs, "job")
        record_invocation(folder)
        tasks = []
        for index, item in enumerate(_drafts(draft)):
            task = execute_plan(item, project=project, parent=project / ".jforge/runs",
                                runtime=runtimes.get(item["digest"]), deferred=public)
            tasks.append({**task, "index": index, "record": item["source"]["name"],
                          "resources": item["execution"].get("resources", {}), "state": "pending"})
        row = {"schema": "jforge.verification-job/1", "job_id": folder.name, "executor": public,
               "key": key, "tasks": tasks, "status": "submitting", "accepted": False}
        with directory_lock(folder):
            _save(folder, row)
            offset, after = 0, None
            try:
                while offset < len(tasks):
                    end = offset + 1
                    limit = min(spec["array_limit"], spec["max_queued"])
                    while (end < len(tasks) and end - offset < limit
                           and tasks[end]["resources"] == tasks[offset]["resources"]):
                        end += 1
                    group = tasks[offset:end]
                    after = _batch(home, project, folder, spec, group, after)
                    for slot, task in enumerate(group):
                        task.update(scheduler_id=after, slot=slot, state="queued")
                    _save(folder, row)
                    offset = end
            except (ForgeError, OSError) as exc:
                row.update(status="uncertain", error=str(exc))
                _save(folder, row)
                raise ForgeError(f"Check jforge show {folder.name} before retrying. {exc}") from exc
            row["status"] = "queued"
            _save(folder, row)
            return row


def _settle(row):
    states = {t["state"] for t in row["tasks"]}
    if states <= TERMINAL:
        row["status"] = next(s for s in ("cancelled", "stale", "interrupted", "failed", "reported", "passed") if s in states)
    elif row["status"] != "uncertain" and "running" in states:
        row["status"] = "running"


def worker(home, project, job, index):
    folder = locate(project, job)
    if not folder:
        raise ForgeError(f"Unknown verification job {job}.")
    with directory_lock(folder):
        row = _read(folder)
        if not 0 <= index < len(row["tasks"]):
            raise ForgeError("Invalid task index.")
        task = row["tasks"][index]
        if (not task.get("scheduler_id") or task["scheduler_id"] != os.environ.get("SLURM_ARRAY_JOB_ID")
                or str(task["slot"]) != os.environ.get("SLURM_ARRAY_TASK_ID")):
            raise ForgeError("The current Slurm allocation does not own this task.")
        if task["state"] != "queued":
            return task
        task["state"] = "running"
        _settle(row)
        _save(folder, row)
    message = None
    try:
        result = resume_run(project / ".jforge/runs" / task["directory"], project=project,
                            home=home, submitted=task["digest"])
        state = result["summary"]["status"]
    except (ForgeError, VerificationError, OSError) as exc:
        state, message = "stale" if isinstance(exc, VerificationError) and exc.diagnostics[0].code.startswith("identity.") else "failed", str(exc)
    with directory_lock(folder):
        row = _read(folder)
        task = row["tasks"][index]
        if task["state"] == "running":
            task.update(state=state, message=message)
        _settle(row)
        _save(folder, row)
    return task


def inspect(folder, *, home, watch=False):
    project = folder.parents[2]
    deadline = None
    while True:
        pending = None
        with directory_lock(folder):
            row = _read(folder)
            before = canonical(row)
            for task in row["tasks"]:
                run = project / ".jforge/runs" / task["directory"]
                if task["state"] in {"cancelled", "stale", "interrupted", "failed"}:
                    continue
                if (run / "completion.json").is_file():
                    view = assess(run, project=project, home=home)
                    if view["reuse"]["ok"]:
                        task["state"] = view["result"]["summary"]["status"]
                    else:
                        task.update(state="failed", reasons=view["reuse"]["reasons"])
                elif task["state"] in TERMINAL:
                    pending = f"No completion mark visible for {task['directory']}."
                elif watch and task.get("scheduler_id"):
                    job = task["scheduler_id"]
                    if not bench_exec._queued(job):
                        state = bench_exec._accounted(job, [task["slot"]]).get(task["slot"])
                        if not state or state == "COMPLETED":
                            pending = f"Waiting for evidence from Slurm job {job} ({state or 'unknown status'})."
                        elif state in bench_exec.LOST | bench_exec.FAILED_INFRA:
                            task.update(state="interrupted", message=f"{state} without complete evidence.")
            _settle(row)
            if before != canonical(row):
                _save(folder, row)
        # Never overwrite the worker's receipt with a reader's temporary inability
        # to see the result. Release the lock before waiting or reconnecting.
        if pending:
            now = time.monotonic()
            if deadline is None:
                deadline = now + VISIBILITY_GRACE
            if not watch or now >= deadline:
                return {**row, "status": "uncertain",
                        "error": f"{pending} Reconnect with jforge show {folder.name}."}
            time.sleep(min(deadline - now, max(0.25, bench_exec._poll())))
            continue
        deadline = None
        if not watch or row["status"] in TERMINAL | {"uncertain", "submitting"}:
            return row
        time.sleep(bench_exec._poll())


def cancel(folder):
    with directory_lock(folder):
        row = _read(folder)
        if row["status"] in TERMINAL:
            return row
        jobs = {t.get("scheduler_id") for t in row["tasks"] if t["state"] not in TERMINAL}
        if any(not re.fullmatch(r"[0-9]+", job or "") for job in jobs):
            raise ForgeError("Unconfirmed scheduler allocation. Check the job with Slurm before cancellation.")
        for job in sorted(jobs):
            result = subprocess.run(["scancel", job], capture_output=True, text=True)
            if result.returncode:
                raise ForgeError(f"Cannot cancel Slurm job {job}: {result.stderr}")
        for task in row["tasks"]:
            if task["state"] not in TERMINAL:
                task.update(state="cancelled")
        _settle(row)
        _save(folder, row)
        return row
