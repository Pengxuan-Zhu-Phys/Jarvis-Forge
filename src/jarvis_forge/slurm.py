"""Shared Slurm receipts and conservative, per-poll scheduler observations."""

from __future__ import annotations

import os
import re
import subprocess
import uuid

from .paths import LOCK_RETRY_MAX
from .storage import ForgeError

ACTIVE = {"RUNNING", "PENDING", "CONFIGURING", "COMPLETING", "SUSPENDED", "REQUEUED", "REQUEUE_FED", "REQUEUE_HOLD", "RESIZING"}
FAILED = {"NODE_FAIL", "PREEMPTED", "BOOT_FAIL", "CANCELLED", "FAILED", "DEADLINE"}
RESOURCE_FAILURE = {"OUT_OF_MEMORY", "TIMEOUT"}
UNKNOWN = "UNKNOWN"
QUERY_TIMEOUT = 15
VISIBILITY_GRACE = 60.0


def poll_interval():
    try:
        # Leave a contending worker a full retry window before the next
        # observation can re-acquire the controller lock.
        return max(2 * LOCK_RETRY_MAX, float(os.environ.get("JFORGE_BENCH_POLL", "2")))
    except ValueError:
        return 2.0


class Rejected(ForgeError):
    """The client did not start, or the scheduler explicitly refused the request."""


# sbatch prints controller refusals and lost connections behind this same prefix.
# Only the message after it tells whether a job can exist.
_FAILED = re.compile(r"(?:sbatch: )?(?:error: )?Batch job submission failed: (.+)", re.I)
_SBATCH = re.compile(r"sbatch: (?:error: )?(.+)", re.I)
_REFUSAL = re.compile("(?:" + "|".join((
    # Option errors. The client stops before it contacts the controller.
    r"unrecognized option", r"invalid option", r"invalid --[\w-]+ specification", r"invalid numeric value",
    r"unable to open file",
    # Site and plugin wording.
    r"rejected", r"(?:job|submission) (?:rejected|denied)",
    # Messages of the controller, from slurm_errno.c. Anything absent stays unconfirmed.
    r"access(?:/permission)? denied", r"job violates", r"job dependency problem", r"circular job dependency",
    r"invalid (?:partition|account|qos|wckey|license|reservation|constraint|feature|preferred feature|time|node|"
    r"job array|user id|generic resource|gres|trackable resource|or unknown association)",
    r"requested (?:nodes?|partition|time limit|reservation|account|operation|topology|gres)",
    r"required (?:node|partition) not available", r"memory required by task is not available",
    r"licenses currently unavailable",
    r"(?:node|cpu|task) count specification invalid", r"task distribution specification invalid",
    r"more processors requested than permitted", r"maxjobcount limit reached", r"no partition specified",
    r"user's group not permitted", r"only batch jobs are accepted", r"job size specification needs",
    r"job cannot be submitted without", r"partition in down state", r"system submissions disabled",
    r"multiple partition job request not supported", r"duplicate generic resource",
)) + r")(?!\w)", re.I)


def _refused(detail):
    """Whether the reply proves that no job exists. A lost connection does not."""
    lines = [line.strip() for line in detail.splitlines() if line.strip()]
    # The reason can follow a policy name, a partial diagnosis or a site banner.
    final = [match[1] for match in map(_FAILED.match, lines) if match]
    if final:
        return all(_REFUSAL.match(text) for text in final)
    own = [match[1] for match in map(_SBATCH.match, lines) if match]
    return any(_REFUSAL.match(text) for text in own or lines[:1])


def submit(argv):
    """A timeout, broken transport or malformed response can hide a live job."""
    try:
        sent = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except (FileNotFoundError, PermissionError) as exc:
        raise Rejected(f"Cannot start sbatch: {exc}", code=1) from exc
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise ForgeError(f"Cannot confirm Slurm submission: {exc}", code=1) from exc
    match = re.fullmatch(r"([1-9][0-9]*)(?:;[^;\s]+)?", sent.stdout.strip())
    if not sent.returncode and match:
        return match[1]
    detail = sent.stderr.strip() or sent.stdout.strip() or f"sbatch exit {sent.returncode}"
    # A nonzero exit by itself (e.g. a killed client or lost RPC) is not a refusal.
    if sent.returncode > 0 and not sent.stdout.strip() and _refused(detail):
        raise Rejected(f"Slurm rejected submission: {detail}", code=1)
    raise ForgeError(f"Cannot confirm Slurm submission: {detail}", code=1)


def dispatch(record, scope, argv, save, accept):
    """Caller holds the controller lock. Commit one intent before any external effect."""
    if record.get("submitting"):
        raise ForgeError("Unconfirmed Slurm submission. Reconnect before retrying.", code=1)
    intent = {**scope, "token": "jf-" + uuid.uuid4().hex}
    record.pop("rejected", None)
    record["submitting"] = intent
    save()
    try:
        job = submit([*argv[:-1], "--job-name=" + intent["token"], argv[-1]])
    except Rejected as exc:
        record["rejected"] = {**record.pop("submitting"), "reason": str(exc)}
        save()
        raise
    accept(record, intent, job)
    del record["submitting"]
    save()
    return job


def _lookup(token, slots):
    # --array expands compressed slots. Only the exact unique job name, never
    # a prefix or a task's numeric job ID, can reconnect a lost acknowledgment.
    output = _query(["squeue", "--me", "--array", "-h", "--name=" + token, "-o", "%i|%j"])
    if output is None:
        return None
    if not output.strip():
        output = _query(["sacct", "-X", "-n", "-P", "--name=" + token, "--format=JobID,JobName%48"])
    matches = set()
    for line in (output or "").splitlines():
        if not line.strip():
            continue
        job, _, name = line.strip().partition("|")
        match = re.fullmatch(r"([1-9][0-9]*)(?:_([0-9]+))?", job.strip())
        if not match or name.strip() != token:
            return None
        if (int(match[2]) if match[2] is not None else None) not in slots:
            return None
        matches.add(match[1])
    return matches.pop() if len(matches) == 1 else None


def recover(record, save, accept, *, worker=False, slot=None):
    """Attach an existing allocation only. Never call sbatch on this path."""
    intent = record.get("submitting")
    if not intent:
        return True
    token = intent.get("token", "")
    if not re.fullmatch("jf-[a-f0-9]{32}", token):
        return False
    if worker:
        if os.environ.get("SLURM_JOB_NAME") != token:
            return False
        job = os.environ.get("SLURM_JOB_ID" if slot is None else "SLURM_ARRAY_JOB_ID")
        require_allocation(job, slot)
    else:
        job = _lookup(token, set(intent["slots"]))
        if not job:
            return False
    accept(record, intent, job)
    del record["submitting"]
    save()
    return True


def abandon(record, unstopped):
    """Close an unconfirmed submission, and jobs that scancel could not reach, on the user's word.

    A worker of a closed submission finds no matching ticket and stops before it writes.
    """
    lost = [record.pop("submitting")] if record.get("submitting") else []
    lost += [{"job": job, "reason": reason} for job, reason in unstopped.items()]
    if lost:
        record.setdefault("abandoned", []).extend(lost)


def cancel(jobs):
    """Stop confirmed allocations. Return those that Slurm may still hold, each with its reason."""
    failed = {}
    for job in sorted(jobs):
        result = _call(["scancel", job], timeout=60)
        # An error for a job that already left the queue needs no further action.
        if (result is None or result.returncode) and _queued(job) is not False:
            failed[job] = (result.stderr.strip() if result else "") or "no answer from scancel"
    return failed


def generation():
    value = os.environ.get("SLURM_RESTART_COUNT", "0")
    if not re.fullmatch(r"[0-9]{1,10}", value):
        raise ForgeError("Invalid Slurm restart count.", code=1)
    return int(value)


def require_allocation(job, slot):
    """A scalar allocation and element zero of an array are distinct."""
    if slot is None:
        owned = (not os.environ.get("SLURM_ARRAY_JOB_ID") and not os.environ.get("SLURM_ARRAY_TASK_ID")
                 and os.environ.get("SLURM_JOB_ID") == job)
    else:
        owned = (os.environ.get("SLURM_ARRAY_JOB_ID") == job
                 and os.environ.get("SLURM_ARRAY_TASK_ID") == str(slot))
    if not owned or not re.fullmatch("[1-9][0-9]*", job or ""):
        raise ForgeError("The current Slurm allocation does not own this task.", code=1)


def _call(argv, *, timeout=None):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout or QUERY_TIMEOUT)
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return None


def _query(argv):
    result = _call(argv)
    return result.stdout if result and result.returncode == 0 else None


def _queued(job):
    """Whether the controller still holds a confirmed job. None means it did not say."""
    result = _call(["squeue", "-h", "-j", job, "-o", "%i"])
    if result is None:
        return None
    if result.returncode == 0:
        return bool(result.stdout.strip())
    # The controller answered. It forgets a finished job after MinJobAge.
    if not result.stdout.strip() and re.search(r"\binvalid job id specified\b", result.stderr, re.I):
        return False
    return None


def _observe(job):
    queued = _queued(job)
    if queued is None:
        return UNKNOWN, {}
    if queued:
        # Slurm may compress a live array. Wait for the entire allocation.
        return "RUNNING", {}
    data = _query(["sacct", "-n", "-P", "-j", job, "--format=JobID,State"])
    states = {}
    for line in (data or "").splitlines():
        ident, _, value = line.partition("|")
        match = re.fullmatch(re.escape(job) + r"(?:_([0-9]+))?", ident.strip())
        if not match:
            continue  # other jobs and steps such as 42_3.batch
        slot = int(match[1]) if match[1] is not None else None
        state = value.strip().partition(" ")[0]
        if state not in ACTIVE | FAILED | RESOURCE_FAILURE | {"COMPLETED"}:
            state = UNKNOWN
        if states.setdefault(slot, state) != state:
            states[slot] = UNKNOWN
    return UNKNOWN, states


class Snapshot:
    """Share queries inside a single reconciliation only. Absence never implies failure."""

    def __init__(self):
        self._jobs = {}
        self.waiting = set()

    def state(self, job, slot):
        if job not in self._jobs:
            self._jobs[job] = _observe(job)
        default, states = self._jobs[job]
        state = states.get(slot, default)
        if state in {UNKNOWN, "COMPLETED"}:
            self.waiting.add(job)
        return state
