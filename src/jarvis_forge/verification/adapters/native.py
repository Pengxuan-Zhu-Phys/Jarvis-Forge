"""Discover and reconcile native tests inside one private copy of a bound tree."""

from __future__ import annotations

from collections import Counter
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import tempfile
from xml.etree import ElementTree

from ..identity import file_digest, strict_loads
from ..paths import contained, relative_parts
from .process import wait_for
from .protocol import request_document, result_document, write_json


def _unique(names):
    if not names or any(not isinstance(name, str) or not name.strip() for name in names):
        raise ValueError("Expected a nonempty list of native test ids.")
    if len(set(names)) != len(names):
        raise ValueError("Duplicate native test id.")
    return names


def _scope(names, expected):
    if set(_unique(names)) != set(_unique(expected)):
        raise ValueError("Native test ids differ from the declared scope.")


def junit_cases(data, expected, disabled=()):
    """Reconcile a complete CTest JUnit file, including disabled and skipped items."""
    text = data.decode("utf-8")
    if "<!" in text:
        raise ValueError("Unexpected XML declaration in the test report.")
    root = ElementTree.fromstring(text)
    if root.tag != "testsuite":
        raise ValueError("Expected one CTest testsuite.")
    items = root.findall("testcase")
    _scope([case.get("name") for case in items], expected)
    rows = {}
    for case in items:
        name = case.get("name")
        markers = [tag for tag in ("failure", "error", "skipped") for _ in case.findall(tag)]
        state = case.get("status")
        if len(markers) > 1:
            raise ValueError("Contradictory native test outcome.")
        if name in disabled:
            if state != "disabled" or markers:
                raise ValueError("Disabled test changed after discovery.")
            result = "disabled"
        elif markers == ["skipped"] and state == "notrun":
            result = "skipped"
        elif markers in (["failure"], ["error"]) and state in {"fail", "notrun", "error"}:
            result = "failed" if markers == ["failure"] else "error"
        elif not markers and state == "run":
            result = "passed"
        else:
            raise ValueError(f"Incomplete outcome for {name!r}.")
        rows[name] = {"status": result, "log": case.findtext("system-out")}
        if markers:
            rows[name]["reason"] = case.find(markers[0]).get("message", "")
    counts = Counter(item["status"] for item in rows.values())
    for tag, count in (("tests", len(rows)), ("failures", counts["failed"]), ("errors", counts["error"]),
                       ("skipped", counts["skipped"]), ("disabled", counts["disabled"])):
        if int(root.get(tag, "0")) != count:
            raise ValueError(f"JUnit {tag} count differs from the observed cases.")
    return rows


def _receipts(directory, expected, rows, skips):
    """Never infer a native result from the batch exit or an empty log."""
    files = {}
    progress = directory / "items.jsonl"
    with progress.open("x", encoding="utf-8") as events:
        for i, name in enumerate(expected, 1):
            row = rows[name]
            if row["status"] == "skipped" and name in skips and skips[name] == row.get("reason"):
                row["allowed"] = True
            folder = directory / "items" / f"{i:04d}-test"
            folder.mkdir(parents=True)
            logs = {}
            if "phases" in row:
                # pytest reports cumulative capture on the final phase.
                for key in ("stdout", "stderr"):
                    logs[key] = row["phases"][-1].get(key)
            else:
                logs["stdout"] = row.get("log")
            for kind, text in logs.items():
                if text is not None:
                    (folder / f"{kind}.log").write_text(text, encoding="utf-8")
            write_json(folder / "result.json", {"id": name, **row})
            for file in folder.iterdir():
                files[file.relative_to(directory).as_posix()] = file_digest(file)
            print(json.dumps({"id": name, "completed": i, "total": len(rows), "status": row["status"]}),
                  file=events, flush=True)
    files[progress.name] = file_digest(progress)
    return files


class CTest:
    capability = "ctest.run"
    tool = "command"
    failure_code = 8
    report = "result.xml"

    def implementation(self, node, bindings):
        return {"id": f"forge.{self.capability}", "protocol": "jforge.module.request/1",
                "digest": file_digest(Path(__file__))}

    def bind_runtime(self, uses, bindings):
        for use in uses:
            if use["capability"] != self.tool:
                continue
            entry = bindings.get(use["tool"]) or {}
            executable = entry.get("executable")
            if executable and entry.get("status") == "verified" and file_digest(Path(executable)) == entry["digest"]:
                for module in getattr(self, "python_modules", ()):
                    source = entry.get("sources", {}).get(module)
                    if not source or file_digest(Path(source["origin"])) != source["digest"]:
                        return {"diagnostic": {"code": "software.missing",
                                               "message": f"Cannot verify native runner module {module}."}}
                return {"program": executable}
        return {"diagnostic": {"code": "software.missing", "message": f"Cannot verify {self.capability} runner."}}

    def reject(self, call):
        try:
            tests = _unique(call["inputs"]["tests"])
            for name, reason in call["inputs"].get("allow_skips", {}).items():
                if name not in tests or not isinstance(reason, str) or not reason.strip():
                    raise ValueError("Declare an exact skip reason for a known native test.")
        except ValueError as exc:
            return {"code": "native.scope", "message": str(exc)}
        return None

    def command(self, path, discover):
        return ["--show-only=json-v1"] if discover else ["--output-junit", str(path)]

    def discover(self, path, stdout):
        info = strict_loads(stdout.read_text(encoding="utf-8"))
        if info["version"]["major"] != 1 or info["kind"] != "ctestInfo":
            raise ValueError("Unknown CTest discovery format.")
        write_json(path, info)
        return [test["name"] for test in info["tests"]]

    def read(self, payload, discovery, expected):
        disabled = {test["name"] for test in discovery["tests"] if any(
            p["name"] == "DISABLED" and p["value"] is True for p in test.get("properties", []))}
        return junit_cases(payload, expected, disabled)

    @staticmethod
    def _stage(call, work):
        from ..binding import _content_identity

        tree = call["inputs"]["tree"]
        source, error = contained(Path(call["project"]), tree["path"])
        if error or not source or not source.is_dir() or work.resolve().is_relative_to(source.resolve()):
            raise ValueError("Expected a separate, bound native test directory.")
        shutil.copytree(source, work, symlinks=True)
        if _content_identity(work, "tree") != (tree["sha256"], tree["size"]):
            raise ValueError("Native test input changed before dispatch.")

    def _launch(self, call, path, work, stdout, stderr, deadline, *, discover):
        if path.exists() or path.is_symlink():
            raise ValueError("A native report already exists before dispatch.")
        argv = [call["program"], *self.command(path, discover)]
        if self.capability == "pytest.run":
            inputs = call["inputs"]
            if "project" in inputs:
                work, error = contained(work, inputs["project"])
                if error or not work.is_dir():
                    raise ValueError("Expected a project directory within the native tree.")
            if inputs.get("select"):
                tests = _unique(inputs["tests"])
                for test in tests:
                    filename = test.partition("::")[0]
                    if (not relative_parts(filename) or not filename.endswith(".py")
                            or filename.startswith(("@", "-")) or not contained(work, filename)[0]):
                        raise ValueError("Invalid native test path.")
                argv.append(json.dumps(tests, ensure_ascii=False))
        if time.monotonic() >= deadline:
            raise ValueError("Time limit reached before native execution.")
        with stdout.open("ab") as out, stderr.open("ab") as err:
            proc = subprocess.Popen(argv, cwd=work, stdout=out, stderr=err, start_new_session=True,
                                    env={**(call.get("process") or os.environ), **call["variables"]})
            return wait_for(proc, deadline - time.monotonic(), call.get("cancel"))

    def inventory(self, call):
        """Run just the native collection command in an isolated copy."""
        with tempfile.TemporaryDirectory(prefix="forge-discovery-") as scratch:
            directory = Path(scratch)
            path, work = directory / "discovery.json", directory / "work"
            stdout, stderr = directory / "stdout.log", directory / "stderr.log"
            deadline = time.monotonic() + call["timeout"]
            self._stage(call, work)
            outcome = self._launch(call, path, work, stdout, stderr, deadline, discover=True)
            if outcome["killed"] or outcome["returncode"]:
                detail = stderr.read_text(encoding="utf-8", errors="replace").strip()[-512:]
                raise ValueError(f"Native discovery failed ({outcome['returncode']}). {detail}")
            return _unique(self.discover(path, stdout))

    def execute(self, call):
        directory = Path(call["directory"])
        directory.mkdir(parents=True, exist_ok=True)
        request = request_document(call)
        write_json(directory / "request.json", request)
        stdout, stderr = directory / "stdout.log", directory / "stderr.log"
        stdout.touch()
        stderr.touch()
        files = {}
        work = directory / "work"
        discovery, report = directory / "discovery.json", directory / self.report
        deadline = time.monotonic() + call["timeout"]
        try:
            inputs = call["inputs"]
            expected = _unique(inputs["tests"])
            self._stage(call, work)
            for path in (discovery, report):
                outcome = self._launch(call, path, work, stdout, stderr, deadline, discover=path == discovery)
                if outcome["killed"]:
                    return {**outcome, "artifacts": files}
                code = outcome["returncode"]
                if path == discovery:
                    if code:
                        raise ValueError(f"Native discovery exited {code}.")
                    _scope(self.discover(discovery, stdout), expected)
                if path.is_symlink() or not path.is_file():
                    raise ValueError(f"Missing native test evidence {path.name}.")
                files[path.name] = file_digest(path)
            if files[discovery.name] != file_digest(discovery):
                raise ValueError("Native test inventory changed during execution.")
            rows = self.read(report.read_bytes(), strict_loads(discovery.read_text(encoding="utf-8")), expected)
            failed = any(item["status"] in {"failed", "error"} for item in rows.values())
            if code != (self.failure_code if failed else 0):
                raise ValueError(f"Native process exit {code} contradicts its report.")
            if self.capability == "pytest.run":
                progress = directory / "progress.jsonl"
                if progress.is_symlink() or not progress.is_file():
                    raise ValueError("Missing native completion events.")
                events = [strict_loads(line) for line in progress.read_text().splitlines()]
                _scope([e["id"] for e in events], expected)
                if any(e["completed"] != n or e["total"] != len(expected) for n, e in enumerate(events, 1)):
                    raise ValueError("Invalid native completion events.")
                files[progress.name] = file_digest(progress)
            files.update(_receipts(directory, expected, rows, inputs.get("allow_skips", {})))
            response = result_document(request, "succeeded", {"exit": code, "results": rows}, [])
        except (OSError, ValueError, TypeError, AttributeError, KeyError, ElementTree.ParseError) as exc:
            response = result_document(request, "failed", {}, [{"code": "native.report", "message": str(exc)}])
        write_json(directory / "response.json", response)
        return {"started": True, "returncode": 0, "killed": None, "response": response, "artifacts": files}


# This string is executed only by the selected interpreter. Forge does not
# import pytest, a user's conftest or a target distribution into its own process.
_PYTEST = """
import json, os, pathlib, sys
# Load the runner before including the test directory in import resolution.
sys.path[:] = [p for p in sys.path if p and pathlib.Path(p).resolve() != pathlib.Path.cwd()]
os.environ['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] = "1"
os.environ.pop("PYTEST_ADDOPTS", None)
os.environ.pop("PYTEST_PLUGINS", None)
import pytest
sys.path.insert(0, str(pathlib.Path.cwd()))
path = pathlib.Path(sys.argv[1])
discover = sys.argv[2] == "collect"
selected = set(json.loads(sys.argv[3])) if len(sys.argv) > 3 else set()
items, phases = [], {}
class Capture:
    completed = 0
    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, items):
        if selected:
            items[:] = [item for item in items if item.nodeid in selected]
    def pytest_collection_finish(self, session):
        items.extend(item.nodeid for item in session.items)
    def pytest_runtest_logreport(self, report):
        if report.when == "teardown":
            self.completed += 1
            with (path.parent / "progress.jsonl").open("a", encoding="utf-8") as progress:
                print(json.dumps({"completed": self.completed,
                                  "total": len(items), "id": report.nodeid}), file=progress)
        phases.setdefault(report.nodeid, []).append({
            "when": report.when, "outcome": report.outcome,
            "subtest": type(report).__name__ == "SubtestReport",
            "start": report.start, "stop": report.stop, "duration": report.duration,
            "reason": (str(report.longrepr[2]).removeprefix("Skipped: ")
                       if report.skipped and isinstance(report.longrepr, tuple)
                       else str(report.longrepr) if report.longrepr else ""),
            "stdout": report.capstdout, "stderr": report.capstderr})
args = ["-p", "no:cacheprovider", "-q"]
if discover:
    args += ["--collect-only"]
if selected:
    args += ["-o", "addopts=", "--", *sorted({name.split("::")[0] for name in selected})]
rc = pytest.main(args, plugins=[Capture()])
with path.open("x", encoding="utf-8") as fp:
    json.dump({"tests": items, "phases": phases, "version": pytest.__version__}, fp)
sys.exit(rc)
"""


class Pytest(CTest):
    capability = "pytest.run"
    tool = "python-interpreter"
    python_modules = ("pytest", "_pytest._version")
    failure_code = 1
    report = "native.json"

    def command(self, path, discover):
        return ["-B", "-c", _PYTEST, str(path), "collect" if discover else "run"]

    def discover(self, path, stdout):
        if path.is_symlink() or not path.is_file():
            raise ValueError("Missing pytest collection evidence.")
        return strict_loads(path.read_text(encoding="utf-8"))["tests"]

    def read(self, payload, discovery, expected):
        document = strict_loads(payload.decode("utf-8"))
        if discovery["version"] != document["version"]:
            raise ValueError("pytest changed after discovery.")
        _scope(document["tests"], expected)
        _scope(list(document["phases"]), expected)
        rows = {}
        for name, stages in document["phases"].items():
            order = [item["when"] for item in stages if not item.get("subtest")]
            outcomes = [item["outcome"] for item in stages]
            if (order not in (["setup", "call", "teardown"], ["setup", "teardown"])
                    or any(s.get("subtest") and (s["when"] != "call" or len(order) != 3
                                                 or not 0 < i < len(stages) - 2)
                           for i, s in enumerate(stages))
                    or (len(order) == 3) != (outcomes[0] == "passed")
                    or set(outcomes) - {"passed", "failed", "skipped"}):
                raise ValueError(f"Incomplete pytest phases for {name}.")
            status = "failed" if "failed" in outcomes else "skipped" if "skipped" in outcomes else "passed"
            rows[name] = {"status": status, "phases": stages}
            if status == "skipped":
                rows[name]["reason"] = next(p["reason"] for p in stages if p["outcome"] == "skipped")
        return rows
