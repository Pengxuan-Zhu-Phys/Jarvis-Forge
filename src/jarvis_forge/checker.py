"""Declared-input regression selection with successful evidence reuse."""

from pathlib import Path
import math
import shutil
import sys

import yaml

from . import cmake, builds, env_runtime
from .package_operations import run_command
from .paths import record_path
from .paths import named_path
from .storage import ForgeError, digest, identifier, new_id, now, read_json, write_request, write_json
from .recipe_values import UniqueLoader


CHECK_FIELDS = frozenset({"id", "inputs", "needs", "argv", "build", "workflow", "check", "uses",
                          "parameters", "cache", "timeout_seconds", "artifacts"})
SCHEMA2_FIELDS = frozenset({"groups", "profiles", "default_profile", "coverage"})


def validate_checks(checks, *, extra_fields=frozenset(), standard=None):
    """Validate check entries in place and return their IDs in card order."""
    if standard is None:
        from .standard_checks import validate as standard
    ids = []
    for check in checks:
        if not isinstance(check, dict) or set(check) - CHECK_FIELDS - set(extra_fields):
            raise ForgeError("Invalid checker check fields.")
        ids.append(identifier(check.get("id", "")))
        if sum(key in check for key in ("argv", "build", "workflow", "check", "uses")) != 1:
            raise ForgeError("Each check selects argv, build, a standard check, or uses.")
        if "workflow" in check:
            check["build"] = check.pop("workflow")
        if "check" in check:
            standard(check["check"])
        if "uses" in check:
            _validate_uses(check["uses"])
            check["cache"] = False
        if "argv" in check and (not isinstance(check["argv"], list) or not check["argv"] or not all(isinstance(x, str) for x in check["argv"])):
            raise ForgeError("Checker argv must be a nonempty string list.")
        if check.get("cache", "check" not in check) and not check.get("inputs"):
            raise ForgeError("Cached checks must declare inputs globs; use cache: false for external/always-run checks.")
        for field in ("inputs", "needs", "artifacts"):
            if not isinstance(check.get(field, []), list) or not all(isinstance(x, str) for x in check.get(field, [])):
                raise ForgeError(f"Check {field} must be a list of strings.")
        for pattern in [*check.get("inputs", []), *check.get("artifacts", [])]:
            if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
                raise ForgeError("Checker inputs/artifacts must be relative to project.")
        timeout = check.get("timeout_seconds", 3600)
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ForgeError("Checker timeout must be finite and positive.")
    if len(ids) != len(set(ids)):
        raise ForgeError("Checker check IDs must be unique.")
    return ids


def _validate_uses(uses):
    if not isinstance(uses, dict) or set(uses) != {"bench", "profile"}:
        raise ForgeError("uses accepts exactly bench and profile.")
    bench_path = uses.get("bench")
    if not isinstance(bench_path, str) or not bench_path or Path(bench_path).is_absolute():
        raise ForgeError("uses.bench must be a path relative to the test card.")
    identifier(uses.get("profile", ""))


def validate_environment(environment):
    if not isinstance(environment, dict) or set(environment) - {"name", "shell", "revision", "variables"}:
        raise ForgeError("Invalid checker environment.")
    if environment.get("name") and environment.get("shell"):
        raise ForgeError("Select an environment name or shell, not both.")
    if "name" in environment:
        env_runtime.validate_reference(environment["name"])
    return environment


def load(path):
    path = Path(path).expanduser().resolve()
    try:
        text = path.read_text()
        config = yaml.load(text, Loader=UniqueLoader)
    except (OSError, yaml.YAMLError) as exc:
        raise ForgeError(f"Cannot read checker configuration: {exc}") from exc
    if isinstance(config, dict) and config.get("kind") == "checker" and config.get("schema_version") == 2:
        raise ForgeError("Checker schema 2 cards are read by jforge test.", hint=f"jforge test validate {path}")
    if not isinstance(config, dict) or config.get("kind") != "checker" or config.get("schema_version") != 1:
        raise ForgeError("Checker YAML requires kind: checker and schema_version: 1.")
    if set(config) & SCHEMA2_FIELDS:
        raise ForgeError("Fields " + ", ".join(sorted(set(config) & SCHEMA2_FIELDS)) + " require schema_version: 2.")
    if set(config) - {"schema_version", "kind", "id", "project", "environment", "checks"}:
        raise ForgeError("Unknown checker configuration fields.")
    identifier(config.get("id", ""))
    project = (path.parent / config.get("project", ".")).resolve()
    if not project.is_dir():
        raise ForgeError(f"Checker project directory missing: {project}")
    checks = config.get("checks")
    if not isinstance(checks, list) or not checks:
        raise ForgeError("Checker requires a nonempty checks list.")
    validate_checks(checks)
    pending, ordered, done = list(checks), [], set()
    while pending:
        ready = [c for c in pending if set(c.get("needs", [])) <= done]
        if not ready:
            raise ForgeError("Checker dependency cycle or unknown prerequisite.")
        for check in ready:
            pending.remove(check)
            done.add(check["id"])
            ordered.append(check)
    validate_environment(config.get("environment", {}))
    return {"config": config, "text": text, "path": str(path), "project": str(project), "ordered": ordered}


def input_manifest(project, patterns):
    records = {}
    for pattern in patterns:
        matches = []
        for path in sorted(project.glob(pattern)):
            if path.is_file():
                if not path.resolve().is_relative_to(project.resolve()):
                    raise ForgeError(f"Checker input symlink escapes project: {path}")
                matches.append((str(path.relative_to(project)), digest(path)))
        records[pattern] = matches  # Keep empty matches and deletions visible.
    return records


def prepare_environment(home, directory, environment_config, card_dir, environment_name=None, *,
                        expected_binding=None, previous_origin=None, run=None):
    """Capture the selected environment once per run; return (environment, observed, origin, script, name)."""
    name = environment_name or environment_config.get("name")
    profile = shell = None
    origin = {"inherited": True}
    if name:
        revision = env_runtime.card_revision(environment_config, name)
        profile = env_runtime.resolve(home, name, revision)
        origin = env_runtime.binding(name, profile)
    elif environment_config.get("shell"):
        shell = (Path(card_dir) / environment_config["shell"]).resolve()
        origin = {"shell": str(shell), "sha256": digest(shell)}
    if expected_binding is not None:
        env_runtime.check(expected_binding, builds.fingerprint(origin))
    if previous_origin is not None and (previous_origin.get("identity") or origin.get("identity")):
        env_runtime.check(previous_origin, origin)
    if profile and run is not None:
        captured = run.activate(name, profile, revision=revision)
    elif profile:
        captured = env_runtime.capture(home, name, profile, revision=revision)
    else:
        if run is not None:
            run.inherit()
        captured = cmake.capture(shell)
    variables = environment_config.get("variables", {})
    # Never persist the whole caller environment. Keep explicit exports even
    # when their values happen to match the caller's.
    allowed = set(variables)
    if profile and env_runtime.managed(profile):
        allowed.update(profile.get("variable_names", ()))
    environment = builds.safe_environment({**captured, **variables}, allowed)
    # Nested checks can import modules from the same immutable archive.
    # Carry only the flag, never an arbitrary ambient value or a cache path.
    if captured.get("PYTHONDONTWRITEBYTECODE"):
        environment.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    observed = cmake.tools(environment)
    script = None
    if directory is not None:
        write_json(directory / "environment.json", {"variables": environment, "tools": observed, "source": origin})
        script = cmake.write_environment(directory / "environment.sh", base=environment)
    return environment, observed, origin, script, name


def run_check(home, check, context, step_dir, *, cached, prerequisites, full, run_id, progress=None,
              event=None, executors=None):
    """Run or reuse one argv, build or standard check.

    prerequisites maps each need to (status, token). Returns (record, token, slot): slot is the
    new success slot, or None; a None slot with a reused record keeps the old slot.
    """
    check_id, project = check["id"], Path(context["project"])
    record = {"id": check_id, "started_at": now(), "status": "running"}
    inputs = input_manifest(project, check.get("inputs", []))
    target = build_graph = None
    if check.get("build"):
        from .build_catalog import resolve
        target = resolve(home, check["build"], Path(context["card_dir"]))
        build_graph = builds.graph(home, str(target), parameters=check.get("parameters"))
    executor = (executors or {}).get(next(iter(check["check"]))) if "check" in check else None
    standard = digest(Path(__file__).with_name("standard_checks.py")) if "check" in check else None
    if executor is not None:
        standard = executor["digest"]
    signature = builds.fingerprint({"check": check, "inputs": inputs, "build": build_graph,
        "standard_checks": standard,
        "environment": context["environment"], "environment_origin": context["environment_origin"],
        "tools": context["observed"], "acceptance": context.get("acceptance"),
        "prerequisites": {n: token for n, (_, token) in prerequisites.items()}})
    token, slot = signature, None
    write_json(step_dir / "inputs.json", {"fingerprint": signature, "inputs": inputs})
    cacheable = check.get("cache", "check" not in check)
    can_reuse = bool(cacheable and not full and cached and cached["fingerprint"] == signature)
    if can_reuse:
        for filename, sha in cached.get("evidence", {}).items():
            if not Path(filename).is_file() or digest(Path(filename)) != sha:
                can_reuse = False
        for artifact_id in cached.get("build_artifacts", []):
            try:
                builds.artifact(home, artifact_id)
            except ForgeError:
                can_reuse = False
    if any(status not in {"passed", "reused"} for status, _ in prerequisites.values()):
        record.update(status="blocked", reason="A prerequisite did not pass.")
    elif can_reuse:
        record.update(status="reused", reused_from=cached["run_id"], reason="Declared inputs, commands, dependencies and environment unchanged.")
        token = cached.get("dependency_token", signature)
    else:
        if event is not None:
            event(f"Check {check_id}: running")
        try:
            evidence, artifact_ids, output_hashes = {}, [], []
            if build_graph:
                child = builds.execute(home, str(target), parameters=check.get("parameters"),
                                       environment_name=context["environment_name"], jobs=context["jobs"], progress=progress)
                record["build_run_id"] = child["run_id"]
                if child["status"] != "passed":
                    raise ForgeError(child.get("error", "Build check failed."), code=1)
                artifact_ids = [v["artifact_id"] for v in child.get("outputs", {}).values()]
                child_result = Path(child["path"]) / "result.json"
                evidence[str(child_result)] = digest(child_result)
            else:
                python = context["observed"].get("python", {}).get("path", "python3")
                bindings = {"project": str(project), "card_dir": str(context["card_dir"]), "python": python,
                            "project_python": python, "controller_python": sys.executable,
                            "run_dir": str(context["run_dir"]), "step_dir": str(step_dir)}
                def invoke(argv):
                    return run_command(argv, project, context["env_script"], step_dir, "1",
                                       check.get("timeout_seconds", 3600), progress=progress,
                                       process_env=context["environment"])
                try:
                    if executor is not None:
                        executor["run"](check["check"], context, step_dir)
                        evidence[str(step_dir / "checks.json")] = digest(step_dir / "checks.json")
                    elif "check" in check:
                        from .standard_checks import execute
                        execute(check["check"], bindings["python"], invoke, step_dir)
                        evidence[str(step_dir / "checks.json")] = digest(step_dir / "checks.json")
                    elif "uses" in check:
                        from . import bench
                        target = (Path(context["card_dir"]) / check["uses"]["bench"]).resolve()
                        value = bench.acceptance_check(home, target, profile=check["uses"]["profile"])
                        record["bench"] = value
                        write_json(step_dir / "bench.json", value)
                        evidence[str(step_dir / "bench.json")] = digest(step_dir / "bench.json")
                    else:
                        invoke(builds.interpolate(check["argv"], bindings))
                finally:
                    for stream in ("stdout", "stderr"):
                        source = step_dir / ("command-1." + stream + ".log")
                        if source.is_file():
                            shutil.copyfile(source, step_dir / (stream + ".log"))
                for artifact in check.get("artifacts", []):
                    file = project / artifact
                    if not file.resolve().is_relative_to(project) or not file.is_file():
                        raise ForgeError(f"Missing checker output: {file}", code=1)
                    destination = step_dir / "artifacts" / artifact
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(file, destination)
                    evidence[str(destination)] = digest(destination)
                    output_hashes.append((artifact, digest(destination)))
                for stream in ("stdout", "stderr"):
                    file = step_dir / (stream + ".log")
                    if file.is_file() or (executor is None and "uses" not in check):
                        evidence[str(file)] = digest(file)
            # A check that rewrites its declared inputs cannot cache its old result.
            unchanged = inputs == input_manifest(project, check.get("inputs", []))
            record.update(status="passed", inputs_unchanged=unchanged)
            if unchanged:
                token = builds.fingerprint({"signature": signature, "outputs": output_hashes,
                    "execution": run_id if not cacheable else None})
                slot = {"fingerprint": signature, "run_id": run_id, "evidence": evidence,
                        "build_artifacts": artifact_ids, "dependency_token": token}
            else:
                token = builds.fingerprint({"signature": signature, "execution": run_id})
        except ForgeError as exc:
            record.update(status="failed", error=str(exc))
    return record, token, slot


def run(home, path, *, full=False, selected=(), environment_name=None, jobs=1, progress=None):
    home.require_initialized()
    loaded = load(path)
    config = loaded["config"]
    wanted = set(selected) if selected else {c["id"] for c in loaded["ordered"]}
    ids = {c["id"] for c in loaded["ordered"]}
    if wanted - ids:
        raise ForgeError("Unknown checker IDs: " + ", ".join(sorted(wanted - ids)))
    for check in reversed(loaded["ordered"]):
        if check["id"] in wanted:
            wanted.update(check.get("needs", []))
    run_id = new_id("checker", root=home.root / "runs")
    directory = home.root / "runs" / run_id
    directory.mkdir(parents=True)
    request = {"kind": "checker", "run_id": run_id, "suite_id": config["id"], "started_at": now(), "full": full}
    write_request(directory, request)
    (directory / "checker.yaml").write_text(loaded["text"])
    with env_runtime.Run(home, f"checker {run_id}") as run:
        return _execute(home, loaded, wanted, request, directory, jobs, progress, environment_name, run)


def _execute(home, loaded, wanted, request, directory, jobs, progress, environment_name, run):
    config, project = loaded["config"], Path(loaded["project"])
    run_id, full = request["run_id"], request["full"]
    environment, observed, origin, env_script, name = prepare_environment(
        home, directory, config.get("environment", {}), Path(loaded["path"]).parent, environment_name, run=run)
    context = {"project": project, "card_dir": Path(loaded["path"]).parent, "environment": environment,
               "environment_origin": origin, "observed": observed, "env_script": env_script,
               "environment_name": name, "jobs": jobs, "run_dir": directory}
    key = builds.fingerprint({"id": config["id"], "project": str(project)})
    state_object = record_path(home.root / "checker/state", "card", {"key": key}, create=True)
    state_file = state_object / "state.json"
    result = {**request, "path": str(directory), "status": "running", "steps": []}
    write_json(directory / "result.json", result)

    from .build_logging import ProcessLog
    event = ProcessLog(directory / "checker.log", "Jarvis-Forge.Checker", progress)

    with builds.file_lock(state_object / "operation.lock"):
        baseline = read_json(state_file) if state_file.exists() else {"checks": {}}
        fingerprints, statuses = {}, {}
        try:
            for check in loaded["ordered"]:
                check_id = check["id"]
                if check_id not in wanted:
                    continue
                step_dir = named_path(directory / "steps", check_id, create=True)
                step_dir.mkdir(parents=True)
                record, token, slot = run_check(
                    home, check, context, step_dir, cached=baseline["checks"].get(check_id),
                    prerequisites={n: (statuses[n], fingerprints[n]) for n in check.get("needs", [])},
                    full=full, run_id=run_id, progress=progress, event=event)
                fingerprints[check_id] = token
                if slot is not None:
                    baseline["checks"][check_id] = slot
                elif record["status"] != "reused":
                    baseline["checks"].pop(check_id, None)
                record["finished_at"] = now()
                statuses[check_id] = record["status"]
                result["steps"].append(record)
                write_json(step_dir / "result.json", record)
                write_json(state_file, baseline)
                write_json(directory / "result.json", result)
                event(f"Check {check_id}: {record['status']}",
                      level="ERROR" if record["status"] == "failed" else "WARNING" if record["status"] == "blocked" else "INFO")
            result["status"] = "passed" if all(s in {"passed", "reused"} for s in statuses.values()) else "failed"
        except KeyboardInterrupt:
            result.update(status="interrupted", error="Interrupted.")
        except (ForgeError, OSError, ValueError) as exc:
            result.update(status="failed", error=str(exc))
        finally:
            result["finished_at"] = now()
            result["executed"] = sum(s["status"] in {"passed", "failed"} for s in result["steps"])
            result["reused"] = sum(s["status"] == "reused" for s in result["steps"])
            write_json(directory / "result.json", result)
    return result
