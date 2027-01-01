"""Submit frozen records as bounded Slurm arrays. Reconnect by receipt, never by replay."""

from __future__ import annotations

from pathlib import Path
import re
import shlex
import sys
import time

from .. import bench_exec, slurm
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
VISIBILITY_GRACE = slurm.VISIBILITY_GRACE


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
    return [*command, str(script)]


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
                    raise ForgeError(f"Job {folder.name} has not finished. Check jforge show {folder.name}.",
                                     hint=f"jforge playlist cancel {folder.name}")
                return resume(folder, home=home)
        folder = reserve(jobs, "job")
        record_invocation(folder)
        tasks = []
        for index, item in enumerate(_drafts(draft)):
            task = execute_plan(item, project=project, parent=project / ".jforge/runs",
                                runtime=runtimes.get(item["digest"]), deferred=public)
            tasks.append({**task, "index": index, "record": item["source"]["name"],
                          "resources": item["execution"].get("resources", {}), "state": "pending"})
        row = {"schema": "jforge.verification-job/1", "job_id": folder.name, "executor": public,
               "submission_version": 1, "key": key, "tasks": tasks, "status": "submitting", "accepted": False}
        with directory_lock(folder):
            _save(folder, row)
            return _dispatch(home, folder, row, spec)


def _accept(row, intent, job):
    for slot, index in enumerate(intent["indexes"]):
        row["tasks"][index].update(scheduler_id=job, slot=slot, state="queued", token=intent["token"])
    row.pop("error", None)
    row["status"] = "submitting" if any(t["state"] == "pending" for t in row["tasks"]) else "queued"


def _advice(folder, row):
    token = row.get("submitting", {}).get("token")
    check = f"squeue --me --name={token}" if token else "squeue --me"
    return f"If {check} shows no job, run jforge playlist cancel {folder.name} --abandon."


def _recover(folder, row):
    if not slurm.recover(row, lambda: _save(folder, row), _accept):
        row.update(status="uncertain", error="Waiting for a confirmed Slurm submission. " + _advice(folder, row))
        return False
    return True


def _dispatch(home, folder, row, spec):
    tasks = row["tasks"]
    offset = next((t["index"] for t in tasks if t["state"] == "pending"), len(tasks))
    after = tasks[offset - 1].get("scheduler_id") if offset else None
    limit = min(spec["array_limit"], spec["max_queued"])
    while offset < len(tasks):
        end = offset + 1
        while (end < len(tasks) and end - offset < limit
               and tasks[end]["resources"] == tasks[offset]["resources"]):
            end += 1
        argv = _batch(home, folder.parents[2], folder, spec, tasks[offset:end], after)
        row.update(status="submitting")
        row.pop("error", None)
        try:
            after = slurm.dispatch(row, {"indexes": list(range(offset, end)), "slots": list(range(end - offset))}, argv,
                                   lambda: _save(folder, row), _accept)
        except ForgeError as exc:
            refused = bool(row.get("rejected"))
            row.update(status="rejected" if refused else "uncertain",
                       error=str(exc) if refused else f"{exc}. {_advice(folder, row)}")
            _save(folder, row)
            break
        offset = end
    _settle(row)
    _save(folder, row)
    return row


def resume(folder, *, home):
    """Continue only unsent batches of the same frozen job and executor."""
    with directory_lock(folder):
        row = _read(folder)
        if row["status"] in TERMINAL or not _recover(folder, row):
            return row
        if not any(t["state"] == "pending" for t in row["tasks"]):
            return row
        if row["status"] in {"uncertain", "submitting"} and not row.get("rejected") and "submission_version" not in row:
            # A pre-journal controller may already have sent this batch.
            return {**row, "status": "uncertain"}
        spec, public = resolve(home, row["executor"]["name"])
        if public != row["executor"]:
            raise ForgeError("The submitted executor has changed. Restore it before resuming.")
        return _dispatch(_home(home), folder, row, spec)


def _settle(row):
    states = {t["state"] for t in row["tasks"]}
    if states <= TERMINAL:
        row["status"] = next(s for s in ("cancelled", "stale", "interrupted", "failed", "reported", "passed") if s in states)
    elif "pending" not in states and "running" in states:
        row["status"] = "running"


def worker(home, project, job, index):
    folder = locate(project, job)
    if not folder:
        raise ForgeError(f"Unknown verification job {job}.")
    if index < 0:
        raise ForgeError("Invalid task index.")
    # Serialize only this element, including the gap before taking the run lock.
    # Never wait for a worker under the job metadata lock.
    with directory_lock(folder, f".task-{index}.lock"):
        return _execute(home, project, folder, index)


def _execute(home, project, folder, index):
    generation = slurm.generation()
    with directory_lock(folder):
        row = _read(folder)
        if index >= len(row["tasks"]):
            raise ForgeError("Invalid task index.")
        task = row["tasks"][index]
        intent = row.get("submitting", {})
        if index in intent.get("indexes", []):
            slurm.recover(row, lambda: _save(folder, row), _accept, worker=True,
                          slot=intent["indexes"].index(index))
        slurm.require_allocation(task.get("scheduler_id"), task.get("slot"))
        if task["state"] == "running" and generation <= task.get("generation", 0):
            raise ForgeError("Stale Slurm worker generation.", code=1)
        if task["state"] not in {"queued", "running"}:
            return task
        task.update(state="running", generation=generation)
        _settle(row)
        _save(folder, row)
    message = None
    try:
        result = resume_run(project / ".jforge/runs" / task["directory"], project=project,
                            home=home, submitted=task["digest"], restart=generation)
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
        snapshot = slurm.Snapshot()
        with directory_lock(folder):
            row = _read(folder)
            before = canonical(row)
            _recover(folder, row)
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
                    state = snapshot.state(job, task["slot"])
                    if state in {slurm.UNKNOWN, "COMPLETED"}:
                        pending = (f"Waiting for evidence from Slurm job {job} ({state}). If it has ended, "
                                   f"run jforge playlist cancel {folder.name}.")
                    elif state in slurm.FAILED | slurm.RESOURCE_FAILURE:
                        try:
                            with directory_lock(folder, f".task-{task['index']}.lock", blocking=False):
                                if not (run / "completion.json").is_file():
                                    task.update(state="interrupted", message=f"{state} without complete evidence.")
                        except BlockingIOError:
                            pass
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
            time.sleep(min(deadline - now, max(0.25, slurm.poll_interval())))
            continue
        deadline = None
        if not watch or row["status"] in TERMINAL | {"uncertain", "submitting", "rejected"}:
            return row
        time.sleep(slurm.poll_interval())


def cancel(folder, *, abandon=False):
    """Stop confirmed jobs. Only the user can close work that Slurm does not account for."""
    with directory_lock(folder):
        row = _read(folder)
        if row["status"] in TERMINAL:
            return row
        confirmed = _recover(folder, row)
        jobs = {t.get("scheduler_id") for t in row["tasks"] if t["state"] not in TERMINAL | {"pending"}}
        known = {job for job in jobs if re.fullmatch(r"[0-9]+", job or "")}
        if "submission_version" not in row and any(t["state"] == "pending" for t in row["tasks"]):
            confirmed = False  # A pre-journal controller may already have sent this batch.
        if not abandon and (not confirmed or jobs != known):
            raise ForgeError("Unconfirmed scheduler allocation. Check Slurm before cancellation.",
                             hint=_advice(folder, row))
        failed = slurm.cancel(known)
        if failed and not abandon:
            raise ForgeError("Cannot cancel Slurm job " + "; ".join(f"{k}: {v}" for k, v in failed.items()), code=1,
                             hint=f"If the job has ended, run jforge playlist cancel {folder.name} --abandon.")
        slurm.abandon(row, failed)
        row.pop("error", None)
        for task in row["tasks"]:
            if task["state"] not in TERMINAL:
                task.update(state="cancelled")
        _settle(row)
        _save(folder, row)
        return row
