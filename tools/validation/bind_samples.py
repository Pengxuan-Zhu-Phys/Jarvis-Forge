"""Pin local sample placeholders to a verified run. Only read Forge control documents."""

import argparse
from copy import deepcopy
from pathlib import Path
import re

import yaml

from jarvis_forge.verification.checkpoint import checked_file
from jarvis_forge.verification.evidence import read_result
from jarvis_forge.verification.identity import digest_matches, strict_loads
from jarvis_forge.verification.yamlutil import load_yaml


def resources(run, point):
    """Index archived file handles by logical sample path, independent of the generator."""
    result = read_result(run)
    plan = strict_loads(checked_file(run, "plan.json").read_text())
    modules = {
        m["instance"]
        for m in plan["modules"]
        if (m["provider"], m["capability"]) == ("events", "collect")
    }
    artifacts = set(result["artifacts"])
    found = {}
    for relative in sorted(artifacts):
        if not re.fullmatch(
            r"modules/[0-9]+-module/[0-9]+-attempt/response.json", relative
        ):
            continue
        response = strict_loads(checked_file(run, relative).read_text())
        if response["instance"] not in modules or response["status"] != "succeeded":
            continue
        collection = response["outputs"]["collection"]
        if collection["schema"] != "events.collection/1" or not digest_matches(
            collection
        ):
            raise ValueError("Invalid event collection")
        if collection["point"] != point:
            continue
        for group in collection["groups"]:
            for sample in group["samples"]:
                for row in sample["evidence"].values():
                    handle = row.get("file")
                    if not handle or handle["kind"] != "file":
                        continue
                    if handle["path"] not in artifacts:
                        raise ValueError(
                            "File is outside the verified artifact inventory"
                        )
                    path = checked_file(run, handle["path"])
                    key = f"samples/{group['name']}/{sample['id']}/{path.name}"
                    if key in found:
                        raise ValueError(f"Ambiguous sample path {key}")
                    found[key] = dict(
                        url=path.as_uri(), sha256=handle["sha256"], size=handle["size"]
                    )
    return found


def bind(template, run):
    card = deepcopy(load_yaml(template).data)
    index = resources(run.resolve(strict=True), card["parameters"]["point"])
    names = set()
    for key, item in card["inputs"].items():
        name = item.get("path", "")
        if not name.startswith("samples/"):
            continue
        if name not in index or name in names:
            raise ValueError(f"Missing or repeated sample input {name}")
        names.add(name)
        source = index[name]
        for field in ("sha256", "size"):
            if field in item and item[field] != source[field]:
                raise ValueError(f"Archive {field} differs for {name}")
        del item["path"]
        item.update(source)
    if not names:
        raise ValueError("No sample inputs in the record template")
    return card


class CardDumper(yaml.SafeDumper):
    """Preserve quoted schema versions even when a version looks like a label."""


CardDumper.add_representer(
    str, lambda d, s: d.represent_scalar("tag:yaml.org,2002:str", s, style='"')
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("template", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    card = bind(args.template, args.run)
    text = yaml.dump(card, Dumper=CardDumper, allow_unicode=True, sort_keys=False)
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(text)


if __name__ == "__main__":
    main()
