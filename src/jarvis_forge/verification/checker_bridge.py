"""Run checker definitions through their original evidence and isolation services.

Never infer a checker for a record or an unrelated Jarvis project. This layer
maps selectors only, so an old installed-package or feature gate cannot turn
into a passing subprocess exit code.
"""
from __future__ import annotations

from pathlib import Path

import yaml

from .. import testing
from ..recipe_values import UniqueLoader
from ..storage import ForgeError
from .selection import Selection


def target_path(target, cwd):
    if not target:
        return None
    path = Path(cwd) / target
    if not path.is_file() or path.is_symlink() or path.suffix not in (".yaml", ".yml"):
        return None
    try:
        # Never construct a foreign extension or execute a recipe during routing.
        text = path.read_text(encoding="utf-8")
        if not ("checker" in text or "test-catalog" in text):
            return None
        raw = yaml.load(text, Loader=UniqueLoader)
    except (ForgeError, ValueError, TypeError, OSError, yaml.YAMLError, RecursionError):
        return None
    if isinstance(raw, dict) and raw.get("kind") in ("checker", "test-catalog"):
        return path
    return None


def validate(path):
    return {"exit": 0, "payload": {**testing.validate(path), "status": "valid"}}


def list_cases(path, home, plan, env, collect):
    from ..test_discovery import discover_card
    records = []
    for entry in testing.load_target(path)["entries"]:
        card = entry["card"]
        selection = testing.select(card, profile=plan)
        row = {"record": card["id"], "plan": selection["profile"],
               "cases": [{"id": name} for name in selection["ids"]]}
        if collect:
            row["native"] = discover_card(home, card["path"], profile=plan,
                                          environment_name=env or entry["env"])
        records.append(row)
    return {"exit": int(any(r.get("native") and not r["native"]["confirmed"] for r in records)),
            "payload": {"records": records}}


def execute(path, home, *, plan, cases, env, preview, full, executor, detach, inputs_only):
    from .. import testing_run
    if executor or detach or inputs_only:
        raise ForgeError("Select a record to prepare remote execution or external inputs.")
    options = {"profile": plan, "groups": cases or ()}
    acceptance_id = None
    if isinstance(cases, Selection):
        if cases.tags:
            raise ForgeError("Use --feature or --case for a checker.")
        options.update(groups=(), features=cases.features, feature_set=cases.feature_set, batch=cases.batch)
        acceptance_id = cases.acceptance_id
        if bool(cases.batch) != bool(acceptance_id):
            raise ForgeError("Use --batch and --acceptance-id together.")
    if plan == "check" and all(entry["card"]["schema_version"] == 1 for entry in testing.load_target(path)["entries"]):
        options["profile"] = None
    elif plan == "check":
        if not all("check" in entry["card"]["profiles"] for entry in testing.load_target(path)["entries"]):
            raise ForgeError("This checker has no check plan. Choose a declared plan with run.")
    testing.validate(path)
    if preview:
        return {"exit": 0, "payload": {**testing.plan(path, **options), "performed": False, "dry_run": True}}
    result = testing_run.run(home, path, **options, environment_name=env, full=full,
                             acceptance_id=acceptance_id)
    if acceptance_id and result["status"] != "interrupted":
        result["summary"] = testing_run.summarize(home, acceptance_id, missing_ok=True)
    result["accepted"] = False
    return {"exit": {"passed": 0, "interrupted": 130}.get(result["status"], 1), "payload": result}


def status(path, home, plan, series):
    from .. import testing_run
    testing.validate(path)
    result = testing_run.status(home, path, profile=plan or "acceptance", acceptance_id=series)
    return {"exit": int(not result["accepted"]), "payload": result}
