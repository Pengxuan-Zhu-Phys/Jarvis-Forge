"""Dispatch a frozen graph without naming cases, functions, or projects.

Leaves run when every predecessor has succeeded. A composite boundary is not
a process: its public ports are published together after the internal leaves
succeed. A failed predecessor blocks only the nodes that depend on it.
"""

from __future__ import annotations

from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import time

from .adapters import adapter_for
from .adapters.protocol import invocation, request_document, verify_response
from .checkpoint import load_outcome, refuse, save_outcome
from .reuse import Archives, carry, key_for, restore, stamp
from .layout import attempt_name, attempt_path
from .plan_links import DEFAULT_TIMEOUT_SECONDS, boundary_members, module_timeouts
from .values import input_problems, output_problems, resolve_inputs


_TERMINAL = {"succeeded", "failed", "blocked", "cancelled", "interrupted"}


def groups_for(path, nodes, boundaries, members):
    groups = set(nodes[path].get("exclusive", []))
    for name, group in members.items():
        if path in group:
            groups.update(boundaries[name].get("exclusive", []))
    return groups


def dispatch(draft: dict, prepared: dict, run_dir: Path, events, *, plan, cancel, legacy_timeout=DEFAULT_TIMEOUT_SECONDS,
             reused=None, active=None, settled=None, attempts=None) -> dict:
    nodes = {node["path"]: node for node in draft["nodes"]}
    boundaries = {item["path"]: item for item in draft.get("boundaries") or []}
    members = boundary_members(draft)
    predecessors = _predecessors(draft, members)
    directories = {node["path"]: attempt_name(i) for i, node in enumerate(draft["nodes"], 1)}
    reused = reused or {}
    active = active or {}
    attempts = attempts or {}
    if "timeout_default_seconds" in plan:
        budgets = {m["instance"]: m for m in plan["modules"]}
    else:
        budgets = module_timeouts(draft, legacy_timeout)
    limit = draft["execution"].get("timeout_seconds")
    deadline = time.monotonic() + limit if limit else None
    states: dict[str, dict] = {}
    boundary_state: dict[str, dict] = dict(settled or {})
    published = dict(prepared["published"])
    remaining = list(draft["order"])
    prepared["predecessors"] = predecessors
    prepared["archives"] = Archives(prepared.get("project"), draft["source"]["path"])
    while remaining:
        _publish_boundaries(draft, members, remaining, states, boundary_state, published, events)
        ready = [path for path in remaining if _ready(predecessors[path], states, boundary_state, nodes, boundaries)]
        if not ready:
            for path in remaining:
                _settle(nodes[path], states, events, status="blocked", diagnostics=[{
                    "code": "graph.schedule",
                    "message": f"Instance {path!r} has unfinished predecessors.",
                }])
            break
        wave, occupied = [], set()
        for path in ready:
            groups = groups_for(path, nodes, boundaries, members)
            if groups & occupied:
                continue
            occupied.update(groups)
            wave.append(path)
            remaining.remove(path)
            if len(wave) >= min(draft["execution"].get("max_concurrency", 1), 64):
                break

        def execute(path):
            if path in reused:
                state = reused[path]
                states[path] = state
                for name, value in (state.get("outputs") or {}).items():
                    published[(path, name)] = value
                return
            attempt = attempts.get(path, 1)
            while True:
                _dispatch_one(
                    run_dir / attempt_path(directories[path], attempt), deadline,
                    nodes[path], draft, prepared, predecessors[path], states, boundary_state,
                    published, run_dir, events, timeout=budgets[path]["timeout_seconds"],
                    cancel=cancel, plan_digest=plan["digest"],
                    attempt=attempt, pending=active.get(path) == attempt,
                )
                if not states[path].get("retry"):
                    break
                attempt += 1

        if len(wave) == 1:
            execute(wave[0])
        else:
            with ThreadPoolExecutor(max_workers=len(wave)) as pool:
                list(pool.map(execute, wave))
            # Assertions and summaries use plan order regardless of finish order.
            states = {p: states[p] for p in draft["order"] if p in states}
    _publish_boundaries(draft, members, [], states, boundary_state, published, events)
    return {"nodes": states, "boundaries": boundary_state, "published": published}


def _dispatch_one(attempt_dir, deadline, node, draft, prepared, preds, states, boundary_state, published, run_dir, events, *, timeout, cancel, plan_digest, attempt, pending):
    path = node["path"]
    capability_name = node["capability"]
    if "restart" in prepared and cancel is not None and cancel.is_set():
        # The scheduler may requeue the allocation. Leave a resumable prefix.
        raise KeyboardInterrupt
    if not pending and cancel is not None and cancel.is_set():
        _settle(node, states, events, status="cancelled", diagnostics=[{
            "code": "module.cancelled",
            "message": "Dispatch stopped because the run was cancelled.",
        }])
        return
    cause = _unsuccessful(preds, states, boundary_state)
    if cause is not None:
        status = "cancelled" if _status(cause, states, boundary_state) == "cancelled" else "blocked"
        _settle(node, states, events, status=status, blocked_by=_root(cause, states, boundary_state), diagnostics=[{
            "code": "module.blocked" if status == "blocked" else "module.cancelled",
            "message": f"Blocked by {_root(cause, states, boundary_state)}.",
            "source": _root(cause, states, boundary_state),
        }])
        return
    problem = prepared.get("block") or prepared["implementations"][path].get("problem")
    if problem:
        _settle(node, states, events, status="blocked", diagnostics=[problem])
        return
    for use in node["uses"]:
        binding = prepared["bindings"].get(use["tool"])
        if binding is None or binding.get("status") != "verified":
            _settle(node, states, events, status="blocked", diagnostics=[{
                "code": (binding or {}).get("code", "software.missing"),
                "message": (binding or {}).get("message", f"Tool {use['tool']!r} is not bound."),
            }])
            return
    from .adapters import descriptor_for
    builtin = descriptor_for(node, prepared["builtin"])
    capability = builtin.capabilities.get(capability_name) if builtin is not None else None
    if capability is None or node["descriptor_digest"] != builtin.digest:
        _settle(node, states, events, status="failed", diagnostics=[{
            "code": "module.contract",
            "message": f"Capability {capability_name!r} does not match the packaged descriptor.",
        }])
        return
    adapter = adapter_for(node)
    if adapter is None:
        _settle(node, states, events, status="failed", diagnostics=[{
            "code": "module.unsupported",
            "message": f"Capability {capability_name!r} has no local adapter.",
        }])
        return
    values, origins, diagnostic = resolve_inputs(node["inputs"], published)
    if diagnostic is not None:
        _settle(node, states, events, status="failed", diagnostics=[diagnostic])
        return
    if hasattr(adapter, "specialize"):
        capability = adapter.specialize(capability, values["layout"])
    problems = input_problems(capability, values)
    if problems:
        _settle(node, states, events, status="failed", diagnostics=problems[:4], inputs=values)
        return
    runtime = adapter.bind_runtime(node["uses"], prepared["bindings"])
    if runtime.get("diagnostic"):
        _settle(node, states, events, status="blocked", diagnostics=[runtime["diagnostic"]], inputs=values)
        return
    remaining = timeout
    if deadline is not None and not pending:
        remaining = min(remaining, deadline - time.monotonic())
        if remaining <= 0:
            _settle(node, states, events, status="interrupted", diagnostics=[{
                "code": "module.timeout", "message": "The run exceeded its time limit before dispatch.",
            }])
            return
    call = {
        **invocation(node, prepared["implementations"][path], values, origins, events.run_id, plan_digest, attempt),
        "directory": str(attempt_dir),
        "run_dir": str(run_dir),
        "timeout": remaining,
        "home": prepared.get("home"), "plan": draft["selection"]["plan"],
        "process": prepared.get("processes", {}).get(node["path"], prepared.get("process")),
        "variables": draft["environment"].get("variables", {}),
        "cancel": cancel,
        "project": prepared.get("project"),
        "resources": prepared["published"],
    }
    for key, value in runtime.items():
        if key != "diagnostic":
            call[key] = value
    # Build the request digest the same way the adapter will, so a receipt can be checked
    # even when the adapter rejects the call before writing a file.
    request = request_document(call)
    rejection = adapter.reject(call)
    if rejection is not None:
        _settle(node, states, events, status="failed", diagnostics=[rejection], inputs=values)
        return
    if not pending:
        events.emit(instance=path, attempt=attempt, status="running", origin="scheduler")
    outcome = None
    if pending and attempt_dir.exists():
        outcome = load_outcome(attempt_dir, request)
        if prepared.get("restart") and outcome.get("killed") == "cancelled":
            # Only a verified, stopped command can be replaced. Unknown side
            # effects (no valid outcome) still block replay on a newer worker.
            archive = attempt_dir.parent / f"{prepared['restart']:04d}-preempted"
            attempt_dir.rename(archive)
            outcome = None
    if outcome is None:
        try:
            key = key_for(call, node, draft, prepared, preds, states, prepared["predecessors"], timeout=timeout)
            if not pending and prepared.get("follows"):
                outcome = carry(call, request, draft, prepared["follows"], preds)
            if outcome is None and key and not pending and not prepared.get("force"):
                outcome = restore(call, request, draft, key, prepared["archives"])
            if outcome is None:
                outcome = adapter.execute(call)
                stamp(outcome, attempt_dir, key)
        except OSError as exc:
            if attempt_dir.exists():
                refuse("resume.uncertain", f"Cannot confirm whether the command finished: {exc}", attempt_dir)
            outcome = {"started": False, "diagnostics": [{
                "code": "module.start", "message": f"Could not start the module: {exc}",
            }]}
        save_outcome(attempt_dir, request, outcome)
    if "restart" in prepared and outcome.get("killed") == "cancelled" and cancel.is_set():
        raise KeyboardInterrupt
    retries = node.get("retries", draft["execution"].get("retries", 0))
    _accept(
        {**node, "retry_limit": retries}, capability, call, request, outcome, attempt_dir, run_dir,
        states, published, events, inputs=values,
    )


def _accept(node, capability, call, request, outcome, attempt_dir, run_dir, states, published, events, *, inputs):
    path = node["path"]
    log = _log(attempt_dir, run_dir)
    started = bool(outcome.get("started"))
    if not started:
        _settle(
            node, states, events, status="failed", attempt=call["attempt"], started=False, log=log,
            diagnostics=outcome.get("diagnostics") or [{
                "code": "module.port",
                "message": f"Instance {path!r} was rejected before it started.",
            }],
            inputs=inputs,
        )
        return
    if outcome.get("killed") in {"cancelled", "interrupted"}:
        status = outcome["killed"]
        code = "module.cancelled" if status == "cancelled" else "module.timeout"
        message = "The module was cancelled." if status == "cancelled" else "The module exceeded its time limit."
        _settle(
            node, states, events, status=status, attempt=call["attempt"], started=True,
            returncode=outcome.get("returncode"), diagnostics=[{"code": code, "message": message}],
            inputs=inputs, log=log,
        )
        return
    returncode = outcome.get("returncode")
    if returncode not in (0, None):
        _settle(
            node, states, events, status="failed", attempt=call["attempt"], started=True, returncode=returncode,
            diagnostics=[{
                "code": "module.exit",
                "message": f"The module process exited with status {returncode}.",
            }],
            inputs=inputs, log=log,
        )
        return
    problems = verify_response(outcome.get("response"), request)
    if problems:
        _settle(
            node, states, events, status="failed", attempt=call["attempt"], started=True, returncode=returncode,
            diagnostics=problems, inputs=inputs, log=log,
        )
        return
    response = outcome["response"]
    if response["status"] != "succeeded":
        _settle(
            node, states, events, status="failed", attempt=call["attempt"], started=True, returncode=returncode,
            diagnostics=response.get("diagnostics") or [{
                "code": "module.failed",
                "message": f"Instance {path!r} failed.",
            }],
            inputs=inputs, log=log,
        )
        return
    port_problems = output_problems(capability, response.get("outputs") or {})
    if port_problems:
        _settle(
            node, states, events, status="failed", attempt=call["attempt"], started=True, returncode=returncode,
            diagnostics=port_problems[:4], inputs=inputs, log=log,
        )
        return
    outputs = {}
    for name, value in response["outputs"].items():
        published[(path, name)] = value
        outputs[name] = value
    state = _settle(
        node, states, events, status="succeeded", attempt=call["attempt"], started=True, returncode=returncode,
        diagnostics=response.get("diagnostics") or [], inputs=inputs, outputs=outputs, log=log,
    )
    if response.get("origin"):
        state["origin"] = response["origin"]


def _publish_boundaries(draft, members, remaining, states, boundary_state, published, events):
    pending = set(remaining)
    exports = draft.get("output_maps") or []
    for boundary in draft.get("boundaries") or []:
        path = boundary["path"]
        if path in boundary_state:
            continue
        internal = [name for name in draft["order"] if name in members[path]]
        if any(name in pending or name not in states for name in internal):
            continue
        failed = next((name for name in internal if states[name]["status"] != "succeeded"), None)
        owned = [item for item in exports if item["boundary"] == path]
        source = path
        code = "module.blocked"
        if not internal:
            message = f"Boundary {path!r} has no internal instances."
        elif failed:
            source = _root(failed, states, boundary_state)
            message = f"Boundary {path!r} is blocked by {source}."
        elif any((item["source"], item["source_port"]) not in published for item in owned):
            code = "module.port"
            message = f"Boundary {path!r} is missing an exported port."
        else:
            for item in owned:
                published[path, item["port"]] = published[item["source"], item["source_port"]]
            message = None
        _settle(
            {"path": path, "capability": "boundary"}, boundary_state, events,
            status="blocked" if message else "succeeded", blocked_by=source if message else None,
            diagnostics=[{"code": code, "message": message, "source": source}] if message else [],
        )


def _predecessors(draft: dict, members: dict) -> dict[str, list[str]]:
    found = {path: [] for path in draft["order"]}
    for edge in draft["edges"]:
        target = edge["target"]
        if target not in found:
            continue
        # Only consumers outside the producer's boundary wait for its public
        # commit. An edge entering a composite must wait for the actual source.
        source = edge["source"]
        via = edge.get("via")
        if via and source in members[via]:
            source = via
        if source not in found[target]:
            found[target].append(source)
    for node in draft["nodes"]:
        for need in node.get("needs") or []:
            if need not in found[node["path"]]:
                found[node["path"]].append(need)
    return found


def _ready(preds, states, boundary_state, nodes, boundaries) -> bool:
    for pred in preds:
        if pred in nodes and (pred not in states or states[pred]["status"] not in _TERMINAL):
            return False
        if pred in boundaries and pred not in boundary_state:
            return False
        if pred not in nodes and pred not in boundaries:
            return False
    return True


def _unsuccessful(preds, states, boundary_state):
    for pred in preds:
        if _status(pred, states, boundary_state) != "succeeded":
            return pred
    return None


def _status(name, states, boundary_state):
    if name in states:
        return states[name]["status"]
    if name in boundary_state:
        return boundary_state[name]["status"]
    return None


def _root(name, states, boundary_state):
    state = states.get(name) or boundary_state.get(name) or {}
    return state.get("blocked_by") or name


def retryable(diagnostics):
    return bool(diagnostics and diagnostics[0]["code"] in {
        "module.start", "module.exit", "module.exception", "command.exit",
    })


def _settle(node, states, events, *, status, diagnostics, attempt=0, started=False,
           returncode=None, inputs=None, outputs=None, blocked_by=None, log=None):
    state = {
        "instance": node["path"],
        "capability": node["capability"],
        "status": status,
        "attempt": attempt,
        "started": started,
        "returncode": returncode,
        "diagnostics": diagnostics,
        "inputs": inputs or {},
        "outputs": outputs or {},
        "log": log,
    }
    if blocked_by:
        state["blocked_by"] = blocked_by
    states[node["path"]] = state
    fields = {
        "instance": node["path"],
        "attempt": attempt,
        "status": status,
        "origin": "scheduler" if node["capability"] == "boundary" else "controller",
    }
    if status == "failed" and 0 < attempt <= node.get("retry_limit", 0) and retryable(diagnostics):
        state["retry"] = fields["retry"] = True
    if returncode is not None:
        fields["returncode"] = returncode
    if diagnostics:
        fields["diagnostics"] = diagnostics
    if diagnostics and diagnostics[0].get("code"):
        fields["code"] = diagnostics[0]["code"]
    if blocked_by:
        fields["source"] = blocked_by
    if log:
        fields["log"] = log
    events.emit(**fields)
    return state


def _log(attempt_dir: Path, run_dir: Path) -> str | None:
    stdout = attempt_dir / "stdout.log"
    if not stdout.is_file():
        return None
    try:
        return stdout.relative_to(run_dir).as_posix()
    except ValueError:
        return None
