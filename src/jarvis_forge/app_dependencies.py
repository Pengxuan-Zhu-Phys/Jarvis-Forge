"""What one published app output was built from, and whether that still holds.

Each receipt in ``builds/artifacts/<id>`` owns a ``dependencies.json``. Its facts
come from the final native graph and the steps the output really consumed. Later
checks compare those facts with the packages and receipts on disk; they never
read the profile-wide lock or runtime files, which every package commit rewrites.
"""

from dataclasses import dataclass, field
import os
import re
import sys
from pathlib import Path

from .build_names import app_name
from .storage import (
    ForgeError,
    digest,
    file_record,
    fingerprint,
    read_json,
    unchanged,
    write_json,
)

FILE = "dependencies.json"
RUNTIME = {"link", "run"}


class Unusable(ForgeError):
    """A published output that must not be reused, with the first broken dependency."""

    def __init__(self, message, *, state, path=(), hint=None):
        super().__init__(message, code=1, hint=hint)
        self.state = state
        self.path = list(path)


def _broken(message, **options):
    return Unusable(message, state="broken", **options)


def _stale(message, **options):
    return Unusable(message, state="stale", **options)


def _label(node):
    return f"{node['name']}@{node['version']}"


def _native_record(prefix):
    return Path(prefix) / ".spack/spec.json"


def _types(edge, owner):
    types = edge.get("parameters", {}).get("deptypes")
    if not edge.get("hash") or not types:
        raise ForgeError(
            f"The package graph is incomplete: {owner} has an untyped dependency on {edge.get('name')}.",
            code=1,
        )
    return set(types)


def closure(packages, roots):
    """Follow link and run edges from the selected roots of one concrete graph.

    Returns the runtime nodes and the tools reached only through build or test
    edges. A missing node or type stops the caller: a partial graph proves nothing.
    """
    graph = {row["hash"]: row for row in packages}
    selected, tools = {}, {}
    pending = [(key, "requested", "the request") for key in roots]
    while pending:
        key, use, owner = pending.pop(0)
        if key not in graph:
            raise ForgeError(
                f"The package graph is incomplete: {key[:12]}, needed by {owner}, is missing.",
                code=1,
            )
        row = graph[key]
        if key in selected:
            selected[key]["uses"] = sorted({*selected[key]["uses"], use})
            continue
        edges = []
        for edge in row.get("node", {}).get("dependencies", []):
            types = _types(edge, _label(row))
            edges.append(
                {"name": edge["name"], "hash": edge["hash"], "types": sorted(types)}
            )
        selected[key] = {
            "name": row["name"],
            "version": row["version"],
            "hash": key,
            "prefix": os.path.normpath(row["prefix"]),
            "external": bool(row.get("external")),
            "uses": [use],
            "dependencies": sorted(edges, key=lambda edge: (edge["name"], edge["hash"])),
        }
        for edge in edges:
            runtime = RUNTIME.intersection(edge["types"])
            for kind in sorted(runtime):
                pending.append((edge["hash"], kind, _label(row)))
            if not runtime:
                tools.setdefault(edge["hash"], edge)
    # One node can be both a tool and a runtime library; keep every use of it.
    for node in selected.values():
        for edge in node["dependencies"]:
            if edge["hash"] in selected:
                other = selected[edge["hash"]]
                other["uses"] = sorted({*other["uses"], *edge["types"]})
    return (
        sorted(selected.values(), key=lambda row: (row["name"], row["hash"])),
        sorted(
            (
                {"name": edge["name"], "hash": key, "types": edge["types"]}
                for key, edge in tools.items()
                if key not in selected
            ),
            key=lambda row: (row["name"], row["hash"]),
        ),
    )


def bind(packages, selection):
    """Turn one native install into the facts its app step may rely on."""
    roots = [row["hash"] for row in selection["requests"]]
    nodes, tools = closure(packages, roots)
    for node in nodes:
        if node["external"]:
            continue
        record = _native_record(node["prefix"])
        if not record.is_file():
            raise ForgeError(
                f"Package {_label(node)} has no native installation record in {node['prefix']}.",
                code=1,
            )
        node["record_sha256"] = digest(record)
    return {
        "requests": selection["requests"],
        "packages": nodes,
        "tools": tools,
        "modifications": selection["modifications"],
    }


def check_package(node):
    """Compare one recorded node with the package that occupies its prefix now."""
    prefix = Path(node["prefix"])
    if not prefix.is_dir():
        raise _broken(
            f"Package {_label(node)} is missing from {prefix}.", path=[_label(node)]
        )
    if node["external"]:
        return
    record = _native_record(prefix)
    if not record.is_file():
        raise _broken(
            f"Package {_label(node)} lost its native installation record: {record}.",
            path=[_label(node)],
        )
    if digest(record) != node["record_sha256"]:
        raise _stale(
            f"Package {_label(node)} at {prefix} was replaced by another build.",
            path=[_label(node)],
        )
    if "libraries" in node and "library_directories" not in node:
        # Older receipts skipped aliased directories completely. Their contents
        # cannot be inferred from the current installation.
        for name in ("lib", "lib64"):
            if (prefix / name).is_symlink():
                raise _stale(f"The library directory of {_label(node)} was not recorded: {prefix / name}.",
                             path=[_label(node)])
    for name, expected in node.get("library_directories", {}).items():
        if _directory(prefix, prefix / name) != expected:
            raise _broken(
                f"A library directory of {_label(node)} is missing or changed: {prefix / name}.",
                path=[_label(node)],
            )
    for name, expected in node.get("library_links", {}).items():
        link = prefix / name
        hops, target = _follow(prefix, link)
        if hops != expected["hops"] or target != expected["target"]:
            changed = link
            for before, now in zip(expected["hops"], hops):
                if before != now:
                    break
                changed = Path(os.path.normpath(changed.parent / before))
            via = f" (via {link})" if changed != link else ""
            raise _broken(
                f"A library link of {_label(node)} is missing or changed: {changed}{via}.",
                path=[_label(node)],
            )
    for name, expected in node.get("libraries", {}).items():
        if not unchanged(prefix / name, expected):
            raise _broken(
                f"A library of {_label(node)} is missing or modified: {prefix / name}.",
                path=[_label(node)],
            )


LINK_HOPS = 40  # As many as a loader follows; a longer chain is treated as a loop.


def _follow(prefix, path):
    """Return the link values from path to its final file and that file's key.

    The key is relative to the prefix when the file is inside it. A missing
    file, a loop or an overlong chain gives a target of None.
    """
    hops, current = [], path
    while current.is_symlink():
        if len(hops) == LINK_HOPS:
            return hops, None
        value = os.readlink(current)
        hops.append(value)
        current = Path(os.path.normpath(current.parent / value))
    if not current.is_file():
        return hops, None
    return hops, str(current.relative_to(prefix)) if current.is_relative_to(prefix) else str(current)


def _directory(prefix, path):
    """Follow every directory link inside the prefix, including intermediate components."""
    hops, current, pending = [], prefix, [path.name]
    while pending:
        name = pending.pop(0)
        if name == "..":
            if current == prefix:
                return None
            current = current.parent
            continue
        current /= name
        if current.is_symlink():
            if len(hops) >= LINK_HOPS:
                return None
            value = os.readlink(current)
            hops.append(value)
            target = Path(value)
            if target.is_absolute():
                if not target.is_relative_to(prefix):
                    return None
                current, target = prefix, target.relative_to(prefix)
            else:
                current = current.parent
            pending[:0] = target.parts
        elif not current.is_dir():
            return None
    if current == prefix:
        return None
    return {"hops": hops, "target": str(current.relative_to(prefix))}


def _libraries(node):
    """Shared libraries an app can load from this package, and the links that name them.

    A loader opens a library by the name in the program, which is often a link.
    Each link keeps its chain of values and its final file; aliases of one file
    share that file's digest. Links that lead nowhere at build time are left out.
    """
    prefix = Path(node["prefix"])
    files, links, directories = {}, {}, {}
    scanned = set()
    for folder in ("lib", "lib64"):
        path = prefix / folder
        if not path.is_symlink() and not path.is_dir():
            continue
        entry = _directory(prefix, path)
        if entry is None:
            raise _broken(f"Cannot verify library directory inside {_label(node)}: {path}.",
                          path=[_label(node)])
        directories[folder] = entry
        if entry["target"] in scanned:
            continue
        scanned.add(entry["target"])
        for file in sorted((prefix / entry["target"]).glob("lib*")):
            if ".so" not in file.name and ".dylib" not in file.name:
                continue
            name = str(file.relative_to(prefix))
            if file.is_symlink():
                hops, target = _follow(prefix, file)
                if target is not None:
                    links[name] = {"hops": hops, "target": target}
                    if target not in files:
                        files[target] = file_record(prefix / target)
            elif name not in files and file.is_file():
                files[name] = file_record(file)
    return files, links, directories


def command_libraries(packages, member, *, inspect_installed=False):
    """Directories for children compiled by one package command without an embedded rpath.

    Published receipts supply recorded library names. For a direct package
    selection the caller supplies the live concrete runtime graph instead.
    """
    if not sys.platform.startswith("linux") or not member.get("hash"):
        return []
    nodes = {row["hash"]: row for row in packages if row.get("hash")}
    pending, seen, paths = [member["hash"]], set(), []
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        seen.add(key)
        row = nodes[key]
        pending.extend(edge["hash"] for edge in row.get("dependencies", [])
                       if RUNTIME.intersection(edge["types"]) and edge["hash"] in nodes)
        if row.get("external"):
            continue
        prefix = Path(row["prefix"]).resolve()
        if inspect_installed:
            libraries, _, directories = _libraries(row)
        else:
            libraries, directories = row.get("libraries", {}), row.get("library_directories", {})
        for directory in directories.values():
            target = directory["target"]
            if not any(str(Path(name).parent) == target for name in libraries):
                continue
            path = (prefix / target).resolve()
            if path.is_relative_to(prefix) and path.is_dir() and str(path) not in paths:
                paths.append(str(path))
    return paths


def command_environment(environment, libraries):
    """Limit loader overrides to this child, retaining the caller's path order."""
    if not libraries:
        return environment
    inherited = environment.get("LD_LIBRARY_PATH", "").split(os.pathsep)
    paths = dict.fromkeys([*libraries, *filter(None, inherited)])
    return {**environment, "LD_LIBRARY_PATH": os.pathsep.join(paths)}


def consumed(steps, records, producer):
    """Trace an output back through the steps and requirements it really used.

    `needs` only orders steps. An option that names another step, requirement or
    package prefix consumes it even when `dependencies` leaves it out.
    """
    options = {step["id"]: step["with"] for step in steps}
    order, requires, pending = [], [], [producer]
    while pending:
        name = pending.pop(0)
        if name.startswith("requires."):
            if name[9:] not in requires:
                requires.append(name[9:])
            continue
        if name in order:
            continue
        order.append(name)
        pending.extend(options[name].get("dependencies", []))
        for kind, reference in re.findall(
            r"\$\{(requires|steps|packages)\.([^}]+)\.prefix\}", str(options[name])
        ):
            if kind == "packages":
                pending.extend(
                    key
                    for key, record in records.items()
                    if any(row["name"] == reference for row in record.get("packages", []))
                )
            else:
                pending.append(("requires." if kind == "requires" else "") + reference)
    return order, requires


def bound(steps, records, step, contents, conditions):
    """Identify everything a step compiles against, including builds that share one path."""
    used, requires = consumed(steps, records, step)
    return fingerprint(
        {
            "packages": sorted(
                {
                    (node["hash"], node.get("record_sha256") or node["prefix"])
                    for name in used
                    for node in (records.get(name, {}).get("native") or {}).get("packages", [])
                }
            ),
            "apps": {alias: contents[alias] for alias in requires},
            **conditions,
        }
    )


def verify_steps(records):
    """Compare every package step with the store again; a drift stops publication."""
    for step, record in records.items():
        for node in record.get("native", {}).get("packages", []):
            try:
                check_package(node)
            except Unusable as exc:
                raise ForgeError(
                    f"The packages of step {step} changed during this build. {exc}",
                    code=1,
                    hint="Run the same install command again.",
                ) from exc


def native(records, used):
    """Merge the package bindings of the consumed steps, keeping every origin."""
    nodes, tools, sources = {}, {}, []
    for step in (name for name in records if name in used):
        record = records[step].get("native")
        if record is None:
            continue
        sources.append(
            {key: record[key] for key in ("requests", "modifications")} | {"step": step}
        )
        for node in record["packages"]:
            known = nodes.setdefault(node["hash"], {**node, "uses": [], "steps": []})
            known["uses"] = sorted({*known["uses"], *node["uses"]})
            known["steps"].append(step)
        for tool in record["tools"]:
            tools[tool["hash"]] = tool
    for node in nodes.values():
        if not node["external"]:
            node["libraries"], node["library_links"], node["library_directories"] = _libraries(node)
    return {
        "steps": sources,
        "packages": sorted(nodes.values(), key=lambda row: (row["name"], row["hash"])),
        "tools": sorted(
            (tool for key, tool in tools.items() if key not in nodes),
            key=lambda row: (row["name"], row["hash"]),
        ),
    }


def checks(steps, used):
    """Steps that only tested the output are evidence, not dependencies."""
    return [
        {
            "step": step["id"],
            "uses": step["uses"],
            "dependencies": step["with"].get("dependencies", []),
        }
        for step in steps
        if step["id"] not in used
    ]


def receipt_path(home, artifact_id):
    return home.root / "builds/artifacts" / artifact_id / "manifest.json"


def upstream(alias, requirement, manifest, content):
    """Bind a consumer to the content of one upstream receipt, not just its version."""
    return {
        "alias": alias,
        "app": manifest["build_id"],
        "output": manifest["output"],
        "artifact_id": manifest["artifact_id"],
        "manifest_sha256": content,
        "contract": manifest["contract"],
        "version": manifest["version"],
        "features": manifest.get("features", []),
        "cxx_standard": manifest["context"]["cxx_standard"],
        "required": {
            key: requirement[key]
            for key in ("version", "features", "contract")
            if key in requirement
        },
    }


def publish(directory, document):
    """Write the record first; the manifest then pins its name and digest."""
    path = directory / FILE
    write_json(path, document)
    return {"file": FILE, "sha256": digest(path)}


def load(home, manifest):
    """Read the record of one receipt after checking its digest and owner."""
    pin = manifest.get("dependency_record") or {}
    path = receipt_path(home, manifest["artifact_id"]).with_name(FILE)
    if pin.get("file") != FILE or not path.is_file() or path.is_symlink():
        raise _broken(
            f"The dependency record of {manifest['build_id']} is missing: {path}."
        )
    if digest(path) != pin.get("sha256"):
        raise _broken(
            f"The dependency record of {manifest['build_id']} was modified: {path}."
        )
    document = read_json(path)
    owner = document.get("owner", {})
    if (
        document.get("schema_version") != 1
        or owner.get("home") != str(home.root)
        or owner.get("profile") != manifest.get("profile_instance")
        or owner.get("artifact_id") != manifest["artifact_id"]
        or owner.get("output") != manifest["output"]
    ):
        raise _broken(
            f"The dependency record of {manifest['build_id']} belongs to another installation: {path}."
        )
    return document


PYTHON = ("version", "prefix", "base_prefix", "abi")


def check(home, manifest, visit):
    """Verify the runtime facts of one receipt; `visit` checks an upstream receipt."""
    from .unified_profiles import record
    from .storage import ForgeHome

    document = load(home, manifest)
    app = manifest["build_id"]
    built = document["conditions"]["python"]
    current = (record(ForgeHome(Path(document["owner"]["profile_root"]))) or {}).get("python")
    if current and any(built.get(key) != current.get(key) for key in PYTHON):
        raise _stale(
            f"{app} was built for Python {built['version']} in {built['prefix']}. "
            f"The profile now uses Python {current['version']} in {current['prefix']}.",
            path=["python"],
        )
    for node in document["native"]["packages"]:
        check_package(node)
    for row in document["apps"]:
        name = f"{row['app']}@{row['version']}"
        path = receipt_path(home, row["artifact_id"])
        if not path.is_file():
            raise _broken(f"The required app {name} is no longer installed.", path=[name])
        value = read_json(path)
        if value.get("profile_instance") != manifest.get("profile_instance"):
            raise _broken(f"The required app {name} belongs to another profile.", path=[name])
        if digest(path) != row["manifest_sha256"]:
            raise _stale(f"The required app {name} was rebuilt after {app}.", path=[name])
        try:
            visit(row["artifact_id"])
        except Unusable as exc:
            raise Unusable(
                f"The required app {name} cannot be used. {exc}",
                state=exc.state,
                path=[name, *exc.path],
            ) from exc
    return document


def runtime(home, native_packages, apps):
    """Every native runtime node of an output, including those of its upstream apps."""
    nodes, pending, seen = {}, list(apps), set()
    rows = list(native_packages)
    while pending:
        key = pending.pop()["artifact_id"]
        if key in seen:
            continue
        seen.add(key)
        document = load(home, read_json(receipt_path(home, key)))
        rows.extend(document["native"]["packages"])
        pending.extend(document["apps"])
    for row in rows:
        nodes[row["hash"]] = {
            key: row[key] for key in ("name", "version", "hash", "prefix", "external")
        }
    return sorted(nodes.values(), key=lambda row: (row["name"], row["hash"]))


@dataclass
class Usage:
    """Who needs what among the enabled apps and installed environments of one profile.

    Each entry pairs a consumer with the names from it down to the object, so a
    consumer behind several other apps is as visible as a direct one. Consumers without
    complete records are listed apart, because nothing proves what they need.
    """

    packages: dict = field(default_factory=dict)
    apps: dict = field(default_factory=dict)
    unknown_packages: list = field(default_factory=list)
    unknown_apps: list = field(default_factory=list)

    def of(self, package):
        """Return the users of exactly this build at this prefix, never of a namesake."""
        if package.get("external"):
            return []
        return [
            row
            for row in self.packages.get(os.path.realpath(package["prefix"]), [])
            if not package.get("hash") or row["hash"] == package["hash"]
        ]


def usage(scope):
    """Look up the recorded dependencies in reverse, from every enabled app, installed environment and run."""
    from . import env_instances, env_pins
    from .unified_profiles import base_home

    marker = scope.root / "metadata.json"
    base, result = base_home(scope), Usage()

    def packages(consumer, nodes):
        for node, path in nodes:
            if not node["external"]:
                result.packages.setdefault(os.path.realpath(node["prefix"]), []).append(
                    {**consumer, "hash": node["hash"], "dependency_path": path}
                )

    def apps(consumer, pending):
        seen = set()
        while pending:
            key, path = pending.pop(0)
            if key in seen:
                continue
            seen.add(key)
            file = receipt_path(base, key)
            if not file.is_file():
                lost = {**consumer, "reason": f"The receipt of {path[-1]} is missing: {file}."}
                result.unknown_apps.append(lost)
                result.unknown_packages.append(lost)
                continue
            manifest, names = read_json(file), {}
            try:
                document = load(base, manifest)
            except ForgeError as exc:
                result.unknown_packages.append({**consumer, "reason": str(exc)})
            else:
                names = {row["artifact_id"]: row for row in document["apps"]}
                packages(consumer, [(node, [*path, f"{node['name']} {node['version']}"])
                                    for node in document["native"]["packages"]])
            for upstream_id in manifest.get("dependencies", []):
                row = names.get(upstream_id) or {}
                if not row and receipt_path(base, upstream_id).is_file():
                    value = read_json(receipt_path(base, upstream_id))
                    row = {"app": value["build_id"], "version": value["version"]}
                label = f"{app_name(row['app'])} {row['version']}" if row else upstream_id
                step = [*path, label]
                result.apps.setdefault(upstream_id, []).append(
                    {**consumer, "dependency_path": step}
                )
                pending.append((upstream_id, step))

    for app in (read_json(marker) if marker.is_file() else {}).get("apps", []):
        if not app.get("enabled", True):
            continue
        consumer = {
            "app": app["name"],
            "version": app.get("version"),
            "artifact_id": app["artifact_id"],
        }
        apps(consumer, [(app["artifact_id"], [f"{app['name']} {app.get('version')}"])])
    records = []
    for name in env_instances.names(scope):
        consumer = {"app": None, "version": None, "artifact_id": None, "environment": name}
        try:
            record = env_instances.load(base, scope, name)
        except ForgeError as exc:
            lost = {**consumer, "reason": str(exc)}
            result.unknown_apps.append(lost)
            result.unknown_packages.append(lost)
            continue
        records.append((consumer, record))
    records += [({"app": None, "version": None, "artifact_id": None, "environment": row["environment"], "run": row["name"]}, row)
                for row in env_pins.active(scope)]
    for consumer, record in records:
        packages(consumer, env_instances.package_paths(record))
        roots = []
        for row in record["resolved"]["apps"]:
            if row["root"]:
                path = [record["name"], f"{row['name']} {row['version']}"]
                result.apps.setdefault(row["artifact_id"], []).append({**consumer, "dependency_path": path})
                roots.append((row["artifact_id"], path))
        apps(consumer, roots)
    return result


def chains(rows):
    """Print each consumer once, as the longest path it appears in."""
    paths = {tuple(row["dependency_path"]) for row in rows}
    return [
        " → ".join(path)
        for path in sorted(paths)
        if not any(other != path and other[-len(path) :] == path for other in paths)
    ]


def blocking(users, **subject):
    """Describe the users of one object as plain records for the JSON error."""
    return [
        {**subject, **{key: user[key] for key in ("app", "version", "environment", "run", "dependency_path") if key in user}}
        for user in users
    ]


def _consumers(rows, text):
    """Name the kinds of consumers that a message is about."""
    environments = [row for row in rows if row.get("environment")]
    if not environments:
        return text
    kinds = "environments" if len(environments) == len(rows) else "enabled apps and environments"
    return text.replace("Enabled apps", kinds.capitalize()).replace("enabled apps", kinds)


def blocked(scope, rows, message):
    """Explain which enabled apps and environments stop a change and how to look at them."""
    actions = {}
    for row in rows:
        actions.setdefault((row["action"], row["dependency_path"][-1]), []).append(row)
    lines = [
        f"  {action.capitalize()} {label}: {chain}"
        for (action, label), found in actions.items()
        for chain in chains(found)
    ]
    names = list(dict.fromkeys(row["app"] for row in rows if row["app"]))
    environments = list(dict.fromkeys(row["environment"] for row in rows if row.get("environment") and not row.get("run")))
    runs = list(dict.fromkeys(row["run"] for row in rows if row.get("run")))
    option = f" --profile {scope.root.name}"
    hints = [f"jforge build show {name}{option}" for name in names]
    hints += [f"jforge env show {name}{option}" for name in environments]
    if names:
        hints.append("Remove these apps first if you no longer need them: "
                     f"jforge build remove {' '.join(names)}{option}")
    if runs:
        hints.append("Wait until this run ends: " + ", ".join(runs))
    if environments:
        hints.append("Remove these environments first if you no longer need them: "
                     f"jforge env remove {' '.join(environments)}{option}")
    return ForgeError(
        "\n".join([_consumers(rows, message), *lines]),
        hint="\n".join(hints),
        details={"blocked_by": rows},
    )


def unverified(scope, rows, what):
    """Refuse a change that could break a consumer whose records are incomplete."""
    option = f" --profile {scope.root.name}"
    unique = {(row.get("environment"), row["artifact_id"]): row for row in reversed(rows)}
    rows = [{key: row[key] for key in ("app", "version", "environment", "reason") if key in row}
            for row in reversed(unique.values())]

    def label(row):
        return f"environment {row['environment']}" if row.get("environment") else f"{row['app']} {row['version']}"

    return ForgeError(
        _consumers(rows, f"The {what} of some enabled apps cannot be checked: ")
        + "; ".join(f"{label(row)} ({row['reason']})" for row in rows),
        hint="\n".join(f"jforge env show {row['environment']}{option}" if row.get("environment")
                       else f"jforge build install {row['app']}{option}" for row in rows),
        details={"unverified_apps": rows},
    )


def conflicts(used):
    """Two builds of one library must not meet in the same process."""
    owners = {}
    for label, packages in used:
        for package in packages:
            key = package["prefix"] if package.get("external") else package["hash"]
            owners.setdefault(package["name"], {}).setdefault(key, (label, package))
    for name, found in sorted(owners.items()):
        if len(found) > 1:
            first, second = list(found.values())[:2]
            raise ForgeError(
                f"Conflicting dependency instances for {name}: "
                + "; ".join(
                    f"{label} uses {package['version']} ({package['hash'][:7]})"
                    for label, package in (first, second)
                )
                + ".",
                code=1,
                hint="Rebuild the older app against the current packages: jforge build install APP --rebuild",
            )


def toolchain_identity(toolchain):
    return {
        **{key: toolchain.get(key) for key in ("id", "version", "target", "prefix")},
        "sha256": fingerprint(toolchain),
    }
