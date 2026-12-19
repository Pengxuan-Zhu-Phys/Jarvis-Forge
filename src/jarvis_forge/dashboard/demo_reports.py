"""Render the independent browser demo's report URLs without running a test."""

from base64 import b64encode
from functools import lru_cache
from html import escape
from importlib.resources import files
import json
from string import Template


@lru_cache(maxsize=2)
def _template(version):
    source = files(__package__).joinpath("demo", version + ".html").read_text(encoding="utf-8")
    return Template("".join(source.splitlines()))


def _render(version, *, artifacts, reuse="", **fields):
    # Only the fixed markup below is trusted. Scenario data is always text.
    values = {key: escape(str(value)) for key, value in fields.items()}
    return _template(version).substitute(values, artifacts=artifacts, reuse=reuse).encode("utf-8")


def _plot(relative_url, alt):
    # Sandboxed frames cannot rely on the Dashboard cookie for subresources.
    # Keep the relative fallback and make the downloaded HTML self-contained.
    image = files(__package__).joinpath("static", "fixtures", "v1", "example-plot.svg")
    data = b64encode(image.read_bytes()).decode("ascii")
    return f'<img src="{relative_url}" srcset="data:image/svg+xml;base64,{data} 1x" alt="{alt}">'


@lru_cache(maxsize=1)
def _cases():
    inventory = files(__package__).joinpath("static", "fixtures", "v1", "test-cases.json")
    return {row["report_href"]: row for row in json.loads(inventory.read_bytes())["items"]}


def _case_report(row):
    failed = row["fixture_outcome"] == "failed"
    artifacts = "<p>No artifacts registered for this fixture.</p>"
    if row["case_id"] == "fixture-03-1":
        plot = _plot("example-plot.svg", "Illustrative sine curve plot artifact")
        artifacts = f"<figure>{plot}<figcaption>Controlled Demo image · relative asset reference.</figcaption></figure>"
    return _render(
        "v1", title=row["title"], native_id=row["native_id"], case_id=row["case_id"],
        component=row["component"], adapter=row["adapter"], purpose=row["purpose"],
        inputs=row["scenario"]["inputs"], action=row["scenario"]["action"],
        expected=row["criteria"][0]["expected"], failure_class="failed" if failed else "",
        badge=f'{row["fixture_outcome"].capitalize()} · {row["variant_key"]}',
        result=("The controlled failure fixture records a mismatched SVG label." if failed
                else "The controlled fixture records a passed test outcome."),
        stream="traceback" if failed else "stdout",
        log=("AssertionError: expected axis label “Time”, observed “t”\n"
             "  at tests/test_savefig.py:42\n  assert observed_label == expected_label"
             if failed else "No additional output."),
        artifacts=artifacts,
    )


# Each outcome is one downloadable attempt. Missing reports (renderer failure
# and cleaned evidence) deliberately have no URL, even in the demo.
_SCENARIOS = {
    "states-1": ("passed", "passed"),
    "states-2": ("failed", "failed"),
    "states-3": ("setup-error", "error"),
    "states-4": ("teardown-error", "error"),
    "states-5": ("skipped", "skipped"),
    "states-6": ("xfailed", "xfailed"),
    "states-7": ("xpassed", "xpassed"),
    "states-8": ("reused", "passed"),
    "states-9": ("not_run", "not_run"),
    "states-10": ("interrupted", "interrupted"),
    "states-11": ("missing", "passed"),
    "states-14": ("attempts", "failed", "passed"),
    "states-15": ("ctest", "passed"),
    "states-16": ("ci", "passed"),
    "final-only-1": ("final-only", "running"),
    "logs-1": ("logs", "passed", "passed"),
    "reconnect-1": ("reconnect", "running", "running"),
}


@lru_cache(maxsize=1)
def _attempts():
    reports = {}
    for instance, (kind, *outcomes) in _SCENARIOS.items():
        for attempt, outcome in enumerate(outcomes, 1):
            path = f"/fixtures/v2/{instance}-attempt-{attempt}.html"
            reports[path] = (instance, kind, attempt, outcome)
    for number in range(1, 636):
        outcome = "passed" if number < 10 else {10: "failed", 11: "running"}.get(number, "queued")
        reports[f"/fixtures/v2/large-{number}-attempt-1.html"] = (f"large-{number}", "large", 1, outcome)
    return reports


def _scenario_report(instance, kind, attempt, outcome):
    scenario, _, number = instance.rpartition("-")
    index = int(number) - 1
    title = f"{kind} · controlled report scenario"
    if kind == "large":
        title = f"Reference test {number}" + (" · long parameter name " * 12 if index == 0 else "")
    group = "export" if index >= 600 else "model"
    phase = {"setup-error": "setup", "teardown-error": "teardown"}.get(kind, "call")
    log = "No additional output."
    if kind in {"failed", "setup-error", "teardown-error", "logs", "reconnect"}:
        log = f"DEMO · {phase} phase · attempt {attempt}\nAssertionError: controlled {kind} fixture\n"
    source = {"location": "isolated browser fixture"}
    if kind == "ci":
        source = {"repository": "fixture/repository", "commit": "fixture-commit", "workflow": "acceptance",
                  "job": "linux", "runner": "isolated-fixture"}
    reuse = ""
    if kind == "reused":
        original = {"job_id": "scenario-states", "instance_id": "states-1", "attempt": 1}
        reference = escape(json.dumps(original, separators=(",", ":")))
        reuse = f"<p>Reused from {reference}; no new execution is claimed.</p>"
    return _render(
        "v2", instance=instance, scenario=scenario, kind=kind, index=index, title=title,
        outcome=outcome, phase=phase, attempt=attempt, log=log, reuse=reuse,
        status="provisional" if outcome in {"running", "queued"} else "ready",
        native_id=("geometry::mesh_convergence" if kind == "ctest" else
                   f"tests/{group}/test_{number}.py::test_{kind}[scenario-{number}]"),
        adapter={"ctest": "ctest", "final-only": "command"}.get(kind, "pytest"),
        target="ci-python-3.12-linux" if kind == "ci" else "browser-fixture",
        component=kind if kind in {"ctest", "ci"} else group,
        metadata="missing" if kind == "missing" or index == 610 else "complete",
        inputs=json.dumps({"kind": kind, "index": index}, indent=2), source=json.dumps(source, indent=2),
        artifacts=('<p>Illustrative relative image; not an artifact from a local execution.</p>'
                   + _plot("../v1/example-plot.svg", "Controlled Demo plot")
                   if kind in {"ctest", "ci"} else "<p>No artifacts registered in this fixture.</p>"),
    )


def report(path):
    """Look up an exact public URL. Never treat a request path as a filename."""
    if path.startswith("/fixtures/v1/") and path in _cases():
        return _case_report(_cases()[path])
    if path.startswith("/fixtures/v2/") and path in _attempts():
        return _scenario_report(*_attempts()[path])
    return None
