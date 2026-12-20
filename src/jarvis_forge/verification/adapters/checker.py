"""Preserve the native checker proof separately from the module exit code."""
from __future__ import annotations

from pathlib import Path

from ... import testing, testing_run
from ...storage import ForgeError
from ...test_metadata import project_metadata
from ..checkpoint import checked_file
from ..identity import file_digest, strict_loads


def definition(card, env):
    metadata = project_metadata(Path(card["project"]))
    return {"id": card["id"], "card": file_digest(card["path"]), "env": env,
            "metadata": metadata["digest"], "definitions": metadata["definitions"]}


def _source(root, document):
    location = checked_file(Path(root), ".jforge/sources/" + document["name"] + ".json")
    path = Path(strict_loads(location.read_text())["path"])
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ForgeError("Select the original local checker source.")
    card = testing.load_card(path)
    if document != {"name": document["name"], **definition(card, document["env"])}:
        raise ForgeError("The original checker or test metadata changed. Refresh the project definition.")
    return path


def execute(ctx, definition, profiles):
    document = strict_loads(ctx.source(definition).read_text())
    path = _source(ctx.call["project"], document)
    home = ctx.call.get("home")
    if home is None:
        raise ForgeError("Set a Forge home for the checker runner.")
    home.require_initialized()
    profile = profiles[ctx.call["plan"]] or None
    gate = ctx.call["plan"] in ("acceptance", "release")
    if gate and profile != ctx.call["plan"]:
        raise ForgeError("The checker must run the complete matching gate.")
    args = ["-B", "-m", "jarvis_forge", "--home", str(home.root), "--json", "run", str(path), "--full"]
    if isinstance(profile, list):
        selection = testing.select(testing.load_card(path), groups=profile)
        if selection["ids"] != profile:
            raise ForgeError("The checker selection or its dependencies changed.")
        for group in profile:
            args.extend(["--case", group])
    elif profile:
        args.extend(["--plan", profile])
    if document["env"]:
        args.extend(["--env", document["env"]])
    code = ctx.invoke(args, accepted=(0, 1))
    payload = strict_loads((ctx.directory / "stdout.log").read_text())
    identifier = payload["acceptance_id"]
    report = checked_file(home.root / "checker/reports", identifier + ".json")
    receipt = {"definition": document, "profile": profile, "acceptance_id": identifier,
               "digest": file_digest(report)}
    if code or payload["status"] != "passed":
        raise ForgeError(f"The original checker failed. Inspect report {identifier}.")
    verify(home, ctx.call["project"], receipt, gate)
    (ctx.work / "checker.json").write_bytes(report.read_bytes())
    if ctx.publish("checker.json")["sha256"] != receipt["digest"]:
        raise ForgeError("Checker evidence changed during archival.")
    return {"receipt": receipt, "exit": code}


def verify(home, root, receipt, gate):
    document = receipt["definition"]
    path = _source(root, document)
    identifier = receipt["acceptance_id"]
    if not home or file_digest(checked_file(home.root / "checker/reports", identifier + ".json")) != receipt["digest"]:
        raise ForgeError("Missing or changed checker report.")
    if gate:
        current = testing_run.status(home, path, profile=receipt["profile"], acceptance_id=identifier,
                                     environment_name=document["env"])
        if not current["accepted"]:
            raise ForgeError(f"Checker report {identifier} does not satisfy this gate.")
