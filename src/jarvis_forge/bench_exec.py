"""Slurm executor, offline prefetch and coverage for bench cards.

The controller submits one array job per case and step. Each array task runs
``python -m jarvis_forge bench exec-task``. Job state is read back from
``state.json`` and published output receipts. Slurm can confirm a failed
allocation but cannot establish successful execution.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from pathlib import Path
import shlex
import shutil
import subprocess
import time

import yaml

from .package_operations import verified_archive
from . import slurm
from .paths import directory_lock, record_path, metadata
from .storage import ForgeError, identifier, now, read_json, write_json, write_text
from .recipe_values import UniqueLoader


EXECUTOR_FIELDS = {"kind", "partition", "account", "max_queued", "array_limit", "data_root",
                   "preamble", "machine_class"}


def load_executor(home, name):
    """The named executor, or the built-in local one when no file is stored."""
    name = name or "local"
    identifier(name)
    path = home.root / "executors" / f"{name}.yaml"
    if not path.is_file():
        if name != "local":
            raise ForgeError(f"Executor not found: {name}", hint="jforge bench executor add NAME --file site.yaml")
        return {"name": "local", "kind": "local", "machine_class": None, "data_root": None}
    try:
        raw = yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueLoader)
    except (OSError, yaml.YAMLError) as exc:
        raise ForgeError(f"Cannot read executor {path}: {exc}") from exc
    spec = _validate_executor(raw, name)
    spec["name"] = name
    spec["path"] = str(path)
    return spec


def add_executor(home, name, source):
    home.require_initialized()
    identifier(name)
    source = Path(source).expanduser()
    try:
        raw = yaml.load(source.read_text(encoding="utf-8"), Loader=UniqueLoader)
    except (OSError, yaml.YAMLError) as exc:
        raise ForgeError(f"Cannot read {source}: {exc}") from exc
    spec = _validate_executor(raw, name)
    target = home.root / "executors" / f"{name}.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    write_text(target, yaml.safe_dump(spec, sort_keys=False))
    return {"name": name, "kind": spec["kind"], "path": str(target),
            "text": f"{name}: {spec['kind']}\n"}


def list_executors(home):
    home.require_initialized()
    root = home.root / "executors"
    rows = []
    if root.is_dir():
        for path in sorted(root.glob("*.yaml")):
            spec = load_executor(home, path.stem)
            rows.append({"name": spec["name"], "kind": spec["kind"], "machine_class": spec.get("machine_class")})
    lines = [f"{row['name']}  {row['kind']}  {row['machine_class'] or ''}".rstrip() for row in rows]
    return {"executors": rows, "text": ("\n".join(lines) + "\n") if lines else "No executors.\n"}


def show_executor(home, name):
    spec = load_executor(home, name)
    text = yaml.safe_dump({key: spec[key] for key in ("kind", "partition", "account", "max_queued", "array_limit",
                                                      "data_root", "preamble", "machine_class") if spec.get(key) not in (None, "")},
                          sort_keys=False)
    return {"name": name, "executor": spec, "text": text}


def cached_fetch(home, card):
    """Paths of fetched items. Missing items fail preflight."""
    found = {}
    for item in card.get("fetch") or []:
        path = _fetch_path(home, item)
        if path is None:
            raise ForgeError(f"Fetch {item['id']} is not in the cache.",
                             hint="jforge bench prefetch CARD")
        found[item["id"]] = {"path": str(path), "sha256": item["sha256"]}
    return found


def prefetch(home, path):
    """Download every fetch item into the shared download cache and unpack it."""
    from . import bench_cards
    home.require_initialized()
    card = bench_cards.load(path)
    if not card["fetch"]:
        return {"fetched": [], "text": "No fetch items.\n"}
    rows = []
    logs = home.root / "cache" / "fetch-logs"
    logs.mkdir(parents=True, exist_ok=True)
    for item in card["fetch"]:
        archive = verified_archive(home, {"url": item["url"], "sha256": item["sha256"]}, logs / item["id"])
        if item.get("unpack"):
            target = record_path(home.root / "cache/fetch", "fetch-"+item["id"], {"sha256": item["sha256"]}, create=True)
            marker = target / ".jforge-fetch"
            from .builds import file_lock
            from .downloads import unpack

            with file_lock(target.with_suffix(".lock"), blocking=True):
                if not marker.is_file():
                    if target.exists():
                        shutil.rmtree(target)
                    unpack(archive, target)
                    metadata(target,'record','fetch-'+item['id'],identity={'sha256':item['sha256']})
                    marker.write_text(item["sha256"] + "\n")
            stored = target
        else:
            stored = archive
        rows.append({"id": item["id"], "path": str(stored), "sha256": item["sha256"]})
    lines = [f"{row['id']}  {row['path']}" for row in rows]
    return {"fetched": rows, "text": "\n".join(lines) + "\n"}


def coverage_report(card, *, required):
    """Run the coverage list. A gap is an error. A missing program is an error only for a gate."""
    spec = card.get("coverage")
    if not spec:
        return None
    from . import bench_cards

    root = bench_cards.card_root(card)
    argv = bench_cards.command_argv(card, spec["list"])
    if shutil.which(argv[0]) is None and not Path(argv[0]).is_file():
        if required:
            raise ForgeError(f"Coverage command is not runnable: {argv[0]}")
        return {"status": "not checked", "reason": f"cannot run {argv[0]}"}
    result = subprocess.run(argv, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if result.returncode != 0:
        raise ForgeError(f"Coverage command failed (exit {result.returncode}).\n{result.stdout}")
    names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    cases = {item["name"] for item in bench_cards._discover(card)}
    exclude = spec.get("exclude") or {}
    missing = [name for name in names if name not in cases and name not in exclude]
    if missing:
        raise ForgeError("Coverage gap: " + ", ".join(missing),
                         hint="Add a case or an exclude reason.")
    return {"status": "checked", "names": names, "excluded": sorted(exclude)}


def run_slurm(home, directory, prepared, *, detach, progress=None, retry_failed=False, resume=False):
    """Submit ready tasks. Detach returns after the first wave; otherwise wait."""
    deadline = None
    while True:
        try:
            outcome = reconcile(home, directory, prepared, progress=progress, retry_failed=retry_failed, resume=resume)
            retry_failed = resume = False
        except KeyboardInterrupt:
            outcome = _public_running(directory, prepared)
            outcome["interrupted"] = True
            return outcome
        if outcome["status"] != "running" or detach:
            if detach and outcome["status"] == "running":
                outcome["detached"] = True
            return outcome
        if outcome.get("waiting_for"):
            now = time.monotonic()
            if deadline is None:
                deadline = now + slurm.VISIBILITY_GRACE
            if now >= deadline:
                return {**outcome, "status": "uncertain",
                        "text": outcome["text"] + f"Reconnect with jforge bench watch {directory.name}. If the job "
                                f"has ended, run jforge bench cancel {directory.name} --yes.\n"}
        else:
            deadline = None
        time.sleep(slurm.poll_interval())


def _advice(directory, record):
    token = record["submitting"].get("token")
    check = f"squeue --me --name={token}" if token else "squeue --me"
    return f"If {check} shows no job, run jforge bench cancel {directory.name} --yes --abandon."


def _controller(directory):
    return directory_lock(directory, "run.lock")


def initialize(directory):
    _save_jobs(directory, {"jobs": [], "tasks": {}})


def reconcile(home, directory, prepared, progress=None, *, retry_failed=False, resume=False):
    """Serialize controller decisions and never carry a retry authorization across polls."""
    from . import bench
    with _controller(directory):
        current = read_json(directory / "result.json")
        if current["status"] != "running" and not retry_failed:
            return bench._public_result(directory, current["status"])
        record = _load_jobs(directory)
        if not slurm.recover(record, lambda: _save_jobs(directory, record), _accept):
            raise ForgeError(f"Unconfirmed Slurm submission in {directory}. Check Slurm before retrying.", code=1,
                             hint=_advice(directory, record))
        if record.get("rejected") and not resume:
            raise ForgeError(record["rejected"]["reason"], code=1, hint=f"jforge bench resume {directory.name}")
        if retry_failed:
            _forget_failed(directory, record)
            write_json(directory / "result.json", {**current, "status": "running"})
        snapshot = slurm.Snapshot()
        active, retries = _collect(prepared, directory, record, snapshot)
        _skip_after_failure(prepared)
        _run_ready_compares(home, directory, prepared)
        _skip_after_failure(prepared)
        if _finished(prepared):
            status = bench._finish(home, directory, prepared, None)
            return bench._public_result(directory, status)
        _submit_ready(directory, prepared, record, progress, active, retries)
        result = _public_running(directory, prepared)
        if snapshot.waiting:
            result["waiting_for"] = sorted(snapshot.waiting)
            result["text"] += "Waiting for Slurm evidence: " + ", ".join(result["waiting_for"]) + "\n"
        return result


def _allocations(record):
    """Index the latest confirmed allocation of each task once per poll."""
    result = {}
    for job in record["jobs"]:
        for index in job["indexes"]:
            key = _task_key(job["case"], job["step"], index)
            if record["tasks"].get(key, {}).get("job") == job["id"]:
                # _sbatch uses a scalar allocation only for the sole first repeat.
                result[key] = (job["id"], None if job["indexes"] == [0] else index)
    if result.keys() != record["tasks"].keys():
        raise ForgeError("Incomplete Slurm allocation records. Check slurm.json.", code=1)
    return result


def _admit(directory, key):
    """Called under the controller lock both before planning and at the write boundary."""
    record = _load_jobs(directory)
    intent = record.get("submitting")
    if intent:
        for index in intent["indexes"]:
            if key == _task_key(intent["case"], intent["step"], index):
                slot = None if intent["indexes"] == [0] else index
                if not slurm.recover(record, lambda: _save_jobs(directory, record), _accept, worker=True, slot=slot):
                    raise ForgeError("Unconfirmed Slurm allocation.", code=1)
                break
    assignment = _allocations(record).get(key)
    if assignment is None:
        raise ForgeError(f"No confirmed Slurm allocation for {key}.", code=1)
    slurm.require_allocation(*assignment)
    if read_json(directory / "result.json")["status"] != "running":
        raise ForgeError("This bench run has already ended.", code=1)
    case, step, raw = key.split("/")
    if _task_state(directory, case, step, int(raw)):
        return None
    return assignment


@contextmanager
def _writer(root, index):
    """Local bench and whole-step publication take the same step lock exclusively."""
    with directory_lock(root.parent, root.name + ".lock", shared=True, blocking=False):
        with directory_lock(root.parent, f".{root.name}.{index}.writer.lock", blocking=False):
            yield


def exec_task(run_dir, task_id):
    """Claim a registered repeat once, releasing the controller lock before computing."""
    from . import bench, env_runtime
    from .storage import ForgeHome
    run_dir = Path(run_dir).resolve()
    home = ForgeHome(run_dir.parent.parent)
    request = read_json(run_dir / "bench.json")
    if request.get("executor_kind") != "slurm":
        raise ForgeError("Expected a Slurm bench run.")
    with _controller(run_dir):
        if not _admit(run_dir, task_id):
            return
    case_name, step_name, index_text = task_id.split("/")
    index = int(index_text)
    # Planning can be expensive. It must not serialize independent workers.
    prepared = bench._prepare_saved(home, request)
    prepared["run_id"] = run_dir.name
    case = next(item for item in prepared["cases"] if item["name"] == case_name)
    step = _step(prepared, step_name)
    unit = next(item for item in prepared["units"] if item["case"] == case_name and item["step"] == step_name)
    repeat = next(item for item in unit["repeats"] if item["index"] == index)
    root = bench._step_dir(prepared, case_name, step_name)
    with ExitStack() as stack:
        with _controller(run_dir):
            assignment = _admit(run_dir, task_id)
            if not assignment:
                return
            job, slot = assignment
            try:
                stack.enter_context(_writer(root, index))
            except BlockingIOError as exc:
                raise ForgeError(f"Bench repeat already has a writer: {task_id}", code=1) from exc
            if _recover_published(run_dir, root, unit, repeat, assignment):
                return
            record = _load_jobs(run_dir)
            info = record["tasks"][task_id]
            generation = slurm.generation()
            if generation <= info.get("generation", -1):
                raise ForgeError("Stale Slurm worker generation.", code=1)
            info["generation"] = generation
            _save_jobs(run_dir, record)
            work_root = bench._variant(root, ".new", create=True) if unit["replace"] else root
        with env_runtime.Run(home, f"bench {run_dir.name} / {task_id}") as run:
            env = bench._base_environment(prepared, run)
            status = bench._run_repeat(home, run_dir, prepared, case, step, unit, repeat, work_root, env, None,
                                       allocation={"job": job, "slot": slot})
    if status != "passed":
        raise SystemExit(1)


def watch(home, run_id, progress=None):
    from . import bench
    directory = bench._run_dir(home, run_id)
    request = read_json(directory / "bench.json")
    if read_json(directory / "result.json").get("status") != "running":
        return bench.status(home, run_id)
    prepared = bench._prepare_saved(home, request)
    prepared["run_id"] = run_id
    return run_slurm(home, directory, prepared, detach=False, progress=progress)


def cancel(home, run_id, *, yes=False, abandon=False):
    from . import bench
    if not yes:
        raise ForgeError("Refusing to cancel a bench run without --yes.")
    directory = bench._run_dir(home, run_id)
    with _controller(directory):
        return _cancel(home, directory, run_id, abandon)


def _cancel(home, directory, run_id, abandon):
    from . import bench
    request = read_json(directory / "bench.json")
    result = read_json(directory / "result.json")
    if result.get("status") != "running":
        raise ForgeError(f"Run is not running: {run_id}")
    record = _load_jobs(directory)
    if not slurm.recover(record, lambda: _save_jobs(directory, record), _accept) and not abandon:
        raise ForgeError("Unconfirmed scheduler allocation. Check Slurm before cancellation.",
                         hint=_advice(directory, record))
    jobs = set()
    for key, task in record["tasks"].items():
        case, step, index = key.split("/")
        if not _task_state(directory, case, step, int(index)):
            jobs.add(task["job"])
    failed = slurm.cancel(jobs)
    if failed and not abandon:
        raise ForgeError("Cannot cancel Slurm job " + "; ".join(f"{k}: {v}" for k, v in failed.items()), code=1,
                         hint=f"If the job has ended, run jforge bench cancel {run_id} --yes --abandon.")
    slurm.abandon(record, failed)
    _save_jobs(directory, record)
    prepared = bench._prepare_saved(home, request)
    status = bench._finish(home, directory, prepared, "cancelled")
    return bench._public_result(directory, status)


def _forget_failed(directory, record):
    """Drop failed task state so resume --retry-failed can submit those tasks again."""
    tasks = directory / "tasks"
    if tasks.is_dir():
        for case_dir in tasks.iterdir():
            if not case_dir.is_dir():
                continue
            for task in case_dir.iterdir():
                state_path = task / "state.json"
                if not state_path.is_file():
                    continue
                state = read_json(state_path)
                if state.get("status") != "failed":
                    continue
                state_path.unlink()
                step, _, index = task.name.rpartition(".")
                if not index.isdigit():
                    continue
                key = f"{case_dir.name}/{step}/{int(index)}"
                (record.get("tasks") or {}).pop(key, None)
    _save_jobs(directory, record)


def _validate_executor(raw, name):
    if not isinstance(raw, dict):
        raise ForgeError(f"Executor {name} must be a mapping.")
    unknown = set(raw) - EXECUTOR_FIELDS
    if unknown:
        raise ForgeError("Unknown executor fields: " + ", ".join(sorted(unknown)))
    kind = raw.get("kind", "local")
    if kind not in {"local", "slurm"}:
        raise ForgeError(f"Executor kind must be local or slurm: {kind}")
    spec = {"kind": kind, "machine_class": raw.get("machine_class"), "data_root": raw.get("data_root"),
            "partition": raw.get("partition"), "account": raw.get("account"), "preamble": raw.get("preamble") or "",
            "max_queued": raw.get("max_queued", 400), "array_limit": raw.get("array_limit", 1000)}
    if spec["machine_class"] is not None and (not isinstance(spec["machine_class"], str) or not spec["machine_class"].strip()):
        raise ForgeError("machine_class must be a string.")
    if spec["data_root"] is not None and (not isinstance(spec["data_root"], str) or not spec["data_root"]):
        raise ForgeError("data_root must be a path.")
    if not isinstance(spec["preamble"], str):
        raise ForgeError("preamble must be a string.")
    for key in ("max_queued", "array_limit"):
        if isinstance(spec[key], bool) or not isinstance(spec[key], int) or spec[key] < 1:
            raise ForgeError(f"{key} must be a positive integer.")
    if kind == "slurm":
        if not isinstance(spec["partition"], str) or not spec["partition"]:
            raise ForgeError("A Slurm executor needs a partition.")
        if not spec["data_root"]:
            raise ForgeError("A Slurm executor needs data_root on the shared filesystem.")
        if not spec["machine_class"]:
            raise ForgeError("A Slurm executor needs machine_class.")
    return spec


def _fetch_path(home, item):
    from .package_operations import archive_path
    archive = archive_path(home, item)
    if item.get("unpack"):
        target = record_path(home.root / "cache/fetch", "fetch-"+item["id"], {"sha256": item["sha256"]})
        if target and (target / ".jforge-fetch").is_file() and archive and archive.is_file():
            return target
        return None
    return archive if archive and archive.is_file() else None


def _completed_repeat(directory, unit, repeat, slot, root, assignment):
    from . import bench
    done = bench._read_done(slot)
    if unit["replace"] and done is None:
        # A previous poll may already have promoted the whole step.
        slot = root / slot.name
        done = bench._read_done(slot)
    if not done or (done.get("run"), done.get("case"), done.get("step"), done.get("repeat")) != (
            directory.name, unit["case"], unit["step"], repeat["index"]):
        return False
    job, index = assignment
    if "allocation" in done and done["allocation"] != {"job": job, "slot": index}:
        raise ForgeError(f"Wrong Slurm allocation in {slot}.", code=1)
    repeat.update(directory=str(slot), done=done)
    return True


def _publish_step(root, unit):
    from . import bench
    with directory_lock(root.parent, root.name + ".lock"):
        staging = bench._variant(root, ".new")
        source = staging if staging.is_dir() else root
        for repeat in unit["repeats"]:
            slot = source / f"{repeat['index']+1:04d}-repeat"
            if bench._read_done(slot) != repeat["done"]:
                raise ForgeError(f"Bench output changed before publication: {slot}", code=1)
        bench._commit_new(root)
        for repeat in unit["repeats"]:
            repeat["directory"] = str(root / f"{repeat['index']+1:04d}-repeat")


def _recover_published(directory, root, unit, repeat, assignment):
    """The worker can die between publishing the repeat and saving state.json."""
    from . import bench
    index = repeat["index"]
    parent = bench._variant(root, ".new") if unit["replace"] else root
    slot = parent / f"{index+1:04d}-repeat"
    done = bench._read_done(slot)
    if not done or done.get("run") != directory.name:
        return False
    job, position = assignment
    if done.get("allocation") != {"job": job, "slot": position}:
        return False
    if (done.get("case"), done.get("step"), done.get("repeat")) != (unit["case"], unit["step"], index):
        raise ForgeError(f"Invalid task identity in {slot}.", code=1)
    if not bench._outputs_present(done, slot, True, update=False):
        raise ForgeError(f"Published Slurm output does not match its receipt: {slot}.", code=1)
    bench._record_task(directory, unit["case"], unit["step"], index, "passed", slot)
    return True


def _failure(directory, root, unit, repeat, assignment, outcome, can_retry):
    """A live writer or a receipt arriving during the query vetoes reassignment."""
    try:
        with _writer(root, repeat["index"]):
            if _task_state(directory, unit["case"], unit["step"], repeat["index"]):
                return "pending"
            if _recover_published(directory, root, unit, repeat, assignment):
                return "pending"
            if outcome in slurm.RESOURCE_FAILURE:
                _fail_task(directory, unit, repeat, f"{outcome}: adjust resources")
            elif can_retry:
                return "retry"
            else:
                _fail_task(directory, unit, repeat, "lost after retries")
            return "failed"
    except BlockingIOError:
        return "pending"


def _collect(prepared, directory, record, snapshot):
    """Read receipts before consulting Slurm. All retry decisions expire after this poll."""
    from . import bench
    active, retries = set(), set()
    allocations = _allocations(record)
    for unit in prepared["units"]:
        if unit.get("compare") or unit.get("status") == "passed":
            continue
        case, step = unit["case"], unit["step"]
        root = bench._step_dir(prepared, case, step)
        statuses = []
        for repeat in unit["repeats"]:
            index = repeat["index"]
            key = _task_key(case, step, index)
            slot = _slot(prepared, unit, index)
            state = _task_state(directory, case, step, index)
            assignment = allocations.get(key)
            if state and state["status"] == "failed":
                statuses.append("failed")
                continue
            if assignment is None:
                done = bench._read_done(slot) if repeat["action"] in {"reuse", "keep"} else None
                if done:
                    repeat.update(directory=str(slot), done=done)
                    bench._record_task(directory, case, step, index, "reused", slot)
                statuses.append("reused" if done else "pending")
                continue
            job, position = assignment
            # A published result can outlive both the worker and Slurm accounting.
            if not state and (slot / ".jforge/done.json").is_file():
                try:
                    with _writer(root, index):
                        state = _task_state(directory, case, step, index)
                        if not state and _recover_published(directory, root, unit, repeat, assignment):
                            state = _task_state(directory, case, step, index)
                except BlockingIOError:
                    pass  # An active worker still owns publication.
            if state and state["status"] == "passed":
                if _completed_repeat(directory, unit, repeat, slot, root, assignment):
                    statuses.append("passed")
                    continue
                snapshot.waiting.add(job)
            else:
                outcome = snapshot.state(job, position)
                if outcome in slurm.FAILED | slurm.RESOURCE_FAILURE:
                    attempts = record["tasks"][key]["attempts"]
                    status = _failure(directory, root, unit, repeat, assignment, outcome,
                                      attempts <= _step(prepared, step).get("retries", 1))
                    if status == "retry":
                        retries.add(key)
                    if status != "pending":
                        statuses.append(status)
                        continue
            active.add(job)
            statuses.append("pending")
        if statuses and all(item in {"passed", "reused"} for item in statuses):
            if unit["replace"]:
                _publish_step(root, unit)
            unit["status"] = "passed"
        elif "failed" in statuses and not {"pending", "retry"}.intersection(statuses):
            unit["status"] = "failed"
        else:
            unit["status"] = None
    return active, retries


def _submit_ready(directory, prepared, record, progress, active, retries):
    spec = prepared["executor_spec"]
    tasks = record.setdefault("tasks", {})
    for unit in prepared["units"]:
        if unit.get("compare") or unit.get("status") in {"passed", "failed", "skipped"}:
            continue
        if not _upstream_done(prepared, unit):
            continue
        pending = []
        for repeat in unit["repeats"]:
            key = _task_key(unit["case"], unit["step"], repeat["index"])
            if key in tasks and key not in retries:
                continue
            if key not in retries and repeat["action"] not in {"run", "mismatch"}:
                continue
            if not _task_state(directory, unit["case"], unit["step"], repeat["index"]):
                pending.append(repeat["index"])
        if not pending:
            continue
        chunks = [pending[start:start + spec["array_limit"]] for start in range(0, len(pending), spec["array_limit"])]
        for indexes in chunks:
            if len(active) >= spec["max_queued"]:
                return
            scope = {"case": unit["case"], "step": unit["step"], "indexes": indexes,
                     "slots": [None] if indexes == [0] else indexes}
            argv = _sbatch(directory, prepared, unit, indexes)
            job_id = slurm.dispatch(record, scope, argv, lambda: _save_jobs(directory, record), _accept)
            active.add(job_id)
            if progress:
                progress(f"submitted {unit['case']} {unit['step']} job {job_id} ({len(indexes)} tasks)")


def _accept(record, intent, job):
    record["jobs"].append({**intent, "id": job, "submitted_at": now()})
    for index in intent["indexes"]:
        key = _task_key(intent["case"], intent["step"], index)
        attempts = record["tasks"].get(key, {}).get("attempts", 0)
        record["tasks"][key] = {"job": job, "attempts": attempts + 1, "resubmit": False}


def _sbatch(directory, prepared, unit, indexes):
    spec = prepared["executor_spec"]
    step = _step(prepared, unit["step"])
    script = directory / "slurm" / f"{unit['case']}-{unit['step']}-{indexes[0]}.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    lines = ["#!/bin/bash", f"#SBATCH --job-name=jforge-{unit['case']}-{unit['step']}",
             f"#SBATCH --partition={spec['partition']}", f"#SBATCH --cpus-per-task={step['resources']['cores']}"]
    if spec.get("account"):
        lines.append(f"#SBATCH --account={spec['account']}")
    memory = step["resources"].get("memory")
    if memory:
        lines.append(f"#SBATCH --mem={memory}")
    from . import bench_cards
    seconds = bench_cards.duration_seconds(step["resources"].get("time"))
    if seconds:
        hours, rest = divmod(seconds, 3600)
        minutes, secs = divmod(rest, 60)
        lines.append(f"#SBATCH --time={hours:02d}:{minutes:02d}:{secs:02d}")
    if step["resources"].get("gpus"):
        lines.append(f"#SBATCH --gpus={step['resources']['gpus']}")
    if len(indexes) > 1 or indexes != [0]:
        lines.append("#SBATCH --array=" + ",".join(str(index) for index in indexes))
        task = f"{unit['case']}/{unit['step']}/${{SLURM_ARRAY_TASK_ID}}"
    else:
        task = f"{unit['case']}/{unit['step']}/{indexes[0]}"
    log_dir = directory / "slurm"
    if (directory / "logs").is_dir():
        log_dir = (directory / "logs").resolve() / "slurm"
        log_dir.mkdir(exist_ok=True)
    lines.append(f"#SBATCH --output={shlex.quote(str(log_dir / '%A_%a.out'))}")
    lines.append(f"#SBATCH --error={shlex.quote(str(log_dir / '%A_%a.err'))}")
    if spec.get("preamble"):
        lines.append(spec["preamble"].rstrip())
    import sys
    # The task id stays unquoted so bash expands SLURM_ARRAY_TASK_ID.
    lines.append(f"exec {shlex.quote(sys.executable)} -m jarvis_forge bench exec-task {shlex.quote(str(directory))} {task}")
    write_text(script, "\n".join(lines) + "\n")
    script.chmod(0o700)
    return ["sbatch", "--parsable", str(script)]


def _run_ready_compares(home, directory, prepared):
    from . import bench
    produced = {}
    for unit in prepared["units"]:
        produced.setdefault(unit["case"], {})[unit["step"]] = unit
    for unit in prepared["units"]:
        if not unit.get("compare") or unit.get("status") in {"passed", "failed"}:
            continue
        if not _upstream_done(prepared, unit):
            continue
        case = next(item for item in prepared["cases"] if item["name"] == unit["case"])
        step = _step(prepared, unit["step"])
        bench._run_compare(directory, prepared, case, step, unit, produced[unit["case"]])


def _upstream_done(prepared, unit):
    step = _step(prepared, unit["step"])
    for name in step["after"]:
        upstream = next(item for item in prepared["units"] if item["case"] == unit["case"] and item["step"] == name)
        if upstream.get("status") != "passed":
            return False
    return True


def _skip_after_failure(prepared):
    for case in {unit["case"] for unit in prepared["units"]}:
        failed = False
        for unit in prepared["units"]:
            if unit["case"] != case:
                continue
            if failed and unit.get("status") not in {"passed", "failed"}:
                unit["status"] = "skipped"
            if unit.get("status") == "failed":
                failed = True


def _finished(prepared):
    return all(unit.get("status") in {"passed", "failed", "skipped"} for unit in prepared["units"])


def _fail_task(directory, unit, repeat, reason):
    from . import bench
    task_dir = directory / "tasks" / unit["case"] / f"{unit['step']}.{repeat['index']}"
    task_dir.mkdir(parents=True, exist_ok=True)
    bench.write_json(task_dir / "state.json", {"schema": bench.TASK_SCHEMA, "status": "failed", "error": reason})


def _task_state(directory, case, step, index):
    path = directory / "tasks" / case / f"{step}.{index}" / "state.json"
    if not path.is_file():
        return None
    return read_json(path)


def _slot(prepared, unit, index):
    from . import bench
    root = bench._step_dir(prepared, unit["case"], unit["step"])
    if unit["replace"] and unit.get("status") != "passed":
        root = bench._variant(root, ".new")
    return root / f"{index+1:04d}-repeat"


def _step(prepared, name):
    return next(item for item in prepared["card"]["steps"] if item["name"] == name)


def _task_key(case, step, index):
    return f"{case}/{step}/{index}"


def _load_jobs(directory):
    return read_json(directory / "slurm.json")


def _save_jobs(directory, record):
    write_json(directory / "slurm.json", record)


def _public_running(directory, prepared):
    text = f"{prepared['card']['name']} {prepared['profile']['name']} running\n"
    return {"run_id": directory.name, "status": "running", "path": str(directory), "cases": [], "text": text}
