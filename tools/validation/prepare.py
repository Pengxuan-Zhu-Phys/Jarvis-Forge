"""Prepare a portable copy of a reviewed checker and its external test data."""
from __future__ import annotations

import argparse
import gzip
import json
import os
from pathlib import Path
import tarfile
import tempfile

import yaml

from jarvis_forge import testing
from jarvis_forge.verification.identity import file_digest


def pack(root, output, *, prefix=None):
    """Pack regular inputs only, without finder metadata, uid or wall-clock time."""
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"Unexpected link in verification input: {path}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError(f"Expected a regular file: {path}")
        name = path.relative_to(root)
        if prefix:
            name = Path(prefix) / name
        member = tarfile.TarInfo(name.as_posix())
        with path.open("rb") as data:
            info = os.fstat(data.fileno())
            member.size = info.st_size
            member.mode = 0o755 if info.st_mode & 0o111 else 0o644
            output.addfile(member, data)


def prepare(source, spec, project, output):
    from reference import review, snapshot

    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    review(source, project, spec)
    if any(output.is_relative_to(root) for root in (source, project)):
        raise ValueError("Choose a new directory outside both projects")
    with tempfile.TemporaryDirectory(dir=output.parent) as folder:
        staging = Path(folder)
        directory = staging / "bundle"
        directory.mkdir()
        root, siblings = snapshot(source, spec, directory, True)
        original = root / spec["checker"]
        card = yaml.safe_load(original.read_text())
        if (file_digest(original) != spec["inputs"][spec["checker"]]
                or (original.parent / card.get("project", ".")).resolve() != root
                or card.get("subject") or card.get("card_inputs") or card.get("environment")):
            raise ValueError("Expected a reviewed source card without external card-relative bindings")
        archive = directory / "source.tar"
        with tarfile.open(archive, "w") as stream:
            pack(root, stream, prefix=root.name)
        card["project"] = root.name
        card["subject"] = {"archive": archive.name, "sha256": file_digest(archive)}
        if any(any(char in name for char in "*?[") for name in siblings):
            raise ValueError("External file names must be literal checker input paths")
        card["card_inputs"] = sorted(siblings)
        for group in card.get("groups", []):
            if group.get("isolate", "source") == "source":
                group["isolate"] = "workspace"
        path = directory / "checker.yaml"
        path.write_text(yaml.safe_dump(card, sort_keys=False))
        testing.validate(path)
        original_card = testing.load_card(original)
        bound = testing.load_card(path)
        plans = {}
        for name in sorted(testing.GATE_PROFILES):
            if name in original_card["profiles"]:
                plans[name] = testing.select(original_card, profile=name)["ids"]
                if testing.select(bound, profile=name)["ids"] != plans[name]:
                    raise ValueError(f"Gate selection changed: {name}")
        if not plans:
            raise ValueError("The original checker does not define any full gate")
        manifest = {"commit": spec["commit"], "original": file_digest(original),
                    "card": file_digest(path), "subject": card["subject"],
                    "inputs": siblings, "plans": plans}
        (directory / "binding.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        if output.name.endswith(".tar.gz"):
            payload = staging / "portable"
            with payload.open("xb") as dest, gzip.GzipFile(filename="", fileobj=dest, mode="wb", mtime=0) as gzip_out:
                with tarfile.open(fileobj=gzip_out, mode="w|") as stream:
                    pack(directory, stream, prefix=directory.name)
            os.link(payload, output)
        else:
            directory.rename(output)
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("policy", "source", "project", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    result = prepare(args.source.resolve(), yaml.safe_load(args.policy.read_text()),
                     args.project.resolve(), args.output.resolve())
    print(json.dumps(result["plans"]))
