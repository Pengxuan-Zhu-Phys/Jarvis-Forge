"""Turn a finished target into a case execution, assertion, and verdict.

The scheduler does not know these rules. An assertion adapter records the
comparison; every other capability only reports whether the call finished.
"""

from __future__ import annotations


class _Generic:
    def execution(self, state: dict) -> str:
        status = state.get("status")
        return "succeeded" if status == "succeeded" else (status or "failed")

    def assertions(self, state: dict) -> list:
        del state
        return []


class _AssertEqual:
    capability = "assert.equal"

    def execution(self, state: dict) -> str:
        if state.get("status") == "succeeded" or _code(state) == "assert.unequal":
            return "succeeded"
        return state.get("status") or "failed"

    def assertions(self, state: dict) -> list:
        diagnostic = _diagnostic(state, "assert.unequal")
        inputs = state.get("inputs") or {}
        if state.get("status") == "succeeded":
            return [{
                "op": "equal",
                "actual": inputs.get("actual"),
                "expected": inputs.get("expected"),
                "passed": True,
            }]
        if diagnostic is None:
            return []
        return [{
            "op": "equal",
            "actual": diagnostic.get("actual", inputs.get("actual")),
            "expected": diagnostic.get("expected", inputs.get("expected")),
            "passed": False,
        }]


def evaluate(execution, assertions, require, observations, missing_evidence, references=None):
    """Keep the state of the executed target separate from the case verdict."""
    from .comparison import expected_assertion, required_assertion

    # Preserve every difference even when the first metric or a native assertion fails.
    native = list(assertions)
    expected = {}
    for name, obs in observations.items():
        rule = obs.get("compare")
        if rule == "required":
            expected[name] = required_assertion(name, obs)
        elif isinstance(rule, dict) and rule["reference"] == "expected":
            expected[name] = expected_assertion(name, obs)
    assertions.extend(expected.values())
    if execution != "succeeded":
        return "failed", None
    for item in native:
        if not item["passed"]:
            if item["op"] == "native":
                return "failed", {"code": "native.verdict", "message": f"{item['id']}: {item['actual']}."}
            return "failed", {"code": "assert.unequal", "message": "actual and expected differ."}
    for name, obs in observations.items():
        if obs.get("missing") and obs.get("compare") != "required":
            return "failed", {"code": "case.observation", "message": f"Missing observation {name!r}."}
        if name in expected:
            if not expected[name]["passed"]:
                state = expected[name]["verdict"]
                return "failed", {"code": "case.comparison", "message": f"Benchmark {name!r}: {state}."}
            continue
        if isinstance(obs.get("compare"), dict):
            from .comparison import compare_value
            key = obs["compare"]["reference"]
            baseline = (references or {}).get(key, {}).get(name)
            if baseline is None:
                return "failed", {"code": "case.reference",
                                  "message": f"No verified reference for observation {name!r}."}
            diff = compare_value(baseline, obs, reference=key)
            ok = diff["verdict"] == "passed"
            assertion = {"op": "compare", "id": name, "actual": obs["value"], "expected": baseline["value"],
                         "reference": key, "passed": ok, "limit": diff.get("limit")}
            if "combine" in obs["compare"]:
                assertion.update({k: diff[k] for k in ("verdict", "absolute", "relative", "combine", "reason")
                                  if k in diff})
            assertions.append(assertion)
            if not ok:
                return "failed", {"code": "case.comparison", "message": f"{name!r} differs from {key}."}
    if missing_evidence:
        return "failed", {"code": "case.evidence", "message": "A declared evidence port is missing."}
    if assertions:
        return "passed", None
    if require == "complete":
        return "reported", None
    return "failed", {"code": "case.no-criterion", "message": "A passing verdict requires a checked assertion."}


def aggregate(statuses):
    """Combine record and playlist outcomes without turning reports into failures."""
    if not statuses:
        return "failed"
    for status in ("cancelled", "interrupted", "invalid", "failed", "blocked", "reported"):
        if status in statuses:
            return "failed" if status in ("invalid", "blocked") else status
    return "passed" if all(item == "passed" for item in statuses) else "failed"


class _Exit(_Generic):
    def assertions(self, state):
        return [{"op": "native", "id": state["capability"], "actual": "passed",
                 "expected": "passed", "passed": True}] if state["status"] == "succeeded" else []


class _Native(_Generic):
    def assertions(self, state):
        rows = state.get("outputs", {}).get("results", {})
        return [{"op": "native", "id": name, "actual": item["status"],
                 "expected": "allowed skip" if item.get("allowed") else "passed",
                 "passed": item["status"] == "passed" or item.get("allowed") is True}
                for name, item in sorted(rows.items())]


def observer_for(capability: str):
    if capability in {"suite.step", "performance.run", "checker.run"}:
        return _Exit()
    if capability in {"ctest.run", "pytest.run"}:
        return _Native()
    if capability == _AssertEqual.capability:
        return _AssertEqual()
    return _Generic()


def _code(state: dict) -> str:
    diagnostics = state.get("diagnostics") or []
    if not diagnostics:
        return ""
    return diagnostics[0].get("code", "")


def _diagnostic(state: dict, code: str):
    for item in state.get("diagnostics") or []:
        if item.get("code") == code:
            return item
    return None


def playlist_summary(members):
    statuses = [item["status"] for item in members]
    return {
        "status": aggregate(statuses),
        "members": sum(bool(item["card"]) for item in members),
        "started": sum("run_id" in item for item in members),
        **{status: statuses.count(status) for status in (
            "passed", "reported", "failed", "cancelled", "interrupted", "invalid", "blocked"
        )},
    }


def member_event_status(status):
    if status in {"passed", "reported"}:
        return "succeeded"
    if status in {"cancelled", "interrupted"}:
        return status
    return "failed"
