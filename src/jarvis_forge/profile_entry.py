"""One activation chain per profile, read alike by checks, handoff, refresh and repair.

See Jarvis-Books Docs/Jarvis-Forge/ENVIRONMENTS.md, section 有效激活入口.
"""

from __future__ import annotations

from pathlib import Path
import shlex

from .storage import ForgeError, read_json, write_json, write_text

REPAIR = "jforge env repair"


def tools_text(tools):
    """The entry of a profile's tool suite, made only from its record."""
    from .unified_profiles import _runtime_dirs

    bin_dir = Path(tools["activation"]).parent / "bin"
    lines = ["#!/usr/bin/env bash", "export PATH=" + shlex.quote(str(bin_dir)) + "${PATH:+:$PATH}"]
    lines += [f"export {key}={shlex.quote(value)}" for key, value in tools["toolchain"]["drivers"].items()]
    if paths := _runtime_dirs(tools):
        lines.append("export LD_LIBRARY_PATH=" + shlex.quote(":".join(paths)) + "${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}")
    return "\n".join(lines) + "\nreturn 0\n"


def scripts(profile, data, *, exclude=None):
    """Scripts that the profile entry sources, in order. Raise when the package entry is unusable."""
    from .package_operations import environment_path
    from .unified_profiles import tools_record

    found = [Path(environment_path(profile)), Path(tools_record(profile)["activation"])]
    # External apps stay out: the user sources their workspace entry.
    for app in data.get("apps", []):
        if not app.get("enabled") or app.get("external") or (
                exclude is not None and app.get("artifact_id") == exclude):
            continue
        entry = app.get("activation")
        if not isinstance(entry, str) or not entry or not Path(entry).is_file():
            raise ForgeError(f"Missing activation for enabled app {app.get('name')}: {entry}",
                             hint=REPAIR)
        found.append(Path(entry))
    return found


def text(profile, data, found, target=None):
    from .env_entries import _activation_text

    return _activation_text(data["id"], found, managed=data, activation=target or profile.root / "activate.sh")


def _sourced(base, script, seen=()):
    """Every managed file that an app entry loads, without running it."""
    import re

    found = [script]
    for line in script.read_text(encoding="utf-8", errors="replace").splitlines():
        if not re.match(r"^\s*(?:source|\.)\s", line):
            continue
        try:
            words = shlex.split(line, comments=True)
        except ValueError:
            continue
        child = Path(words[1]) if len(words) > 1 else None
        if child and child.is_absolute() and child.is_file() and child not in (*seen, *found):
            found += [path for path in _sourced(base, child, (*seen, *found)) if path not in found]
    return found


def app_scripts(base, profile, record):
    """Entries of the apps of one environment: every output once, what it needs inside its own entry.

    Entries of early clients could load all packages of the profile. Such an app
    would bring unselected software along, so it has to be built again first.
    """
    from .app_dependencies import receipt_path
    from .shell_repair import artifact_activation

    rows = record["resolved"]["apps"]
    carried = {key for row in rows for key in row["requires"]}
    whole = (profile.root / "spack/runtime", profile.root / "runtime", profile.root / "envs", base.root / "env")
    found = []
    for row in rows:
        if not row["root"] or row["artifact_id"] in carried:
            continue
        entry = Path(artifact_activation(base, read_json(receipt_path(base, row["artifact_id"]))))
        for path in _sourced(base, entry):
            if path == profile.root / "activate.sh" or any(path.is_relative_to(root) for root in whole):
                raise ForgeError(
                    f"The entry of {row['name']} {row['version']} loads every package of profile {profile.root.name}: {path}",
                    hint=f"jforge build install {row['name']} --rebuild --yes --profile {profile.root.name}")
        found.append(entry)
    return found


def package_settings(record):
    """Package changes of one environment: its direct packages, then its package-only recipes."""
    resolved = record["resolved"]
    return [row for group in (resolved["packages"], *resolved["bundles"]) for row in group.get("modifications", [])]


def environment_text(base, profile, data, record, *, pruned=False):
    """The entry of one installed environment, made only from its record and the app receipts.

    `pruned` leaves out search directories that no longer exist.
    """
    from .env_entries import _activation_text
    from .env_instances import ENTRY, PUBLISHING, directory
    from .shell_activation import modification_script
    from .unified_profiles import tools_record

    name, folder = record["name"], directory(profile, record["name"])
    changes = package_settings(record)
    if pruned:
        from .shell_repair import existing_settings

        changes = existing_settings(changes)[0]
    return _activation_text(
        name, [Path(tools_record(profile)["activation"]), *app_scripts(base, profile, record)], managed=data,
        activation=folder / ENTRY, native=modification_script(changes) if changes else None,
        exports={**record["requested"]["variables"], "JFORGE_ENV_NAME": name, "JFORGE_ENV_REVISION": record["generation"]},
        guard=folder / PUBLISHING)


def refresh(profile, data):
    target = profile.root / "activate.sh"
    content = text(profile, data, scripts(profile, data))
    if not target.is_file() or target.read_text(encoding="utf-8") != content:
        write_text(target, content)
    return str(target)


def tools_identity(entry):
    """Keep ownership separate from content so a damaged managed entry can be regenerated."""
    info = entry.lstat()
    return {"device": info.st_dev, "inode": info.st_ino}


def _tools_match(profile, tools):
    entry = Path(tools["activation"])
    return (entry == profile.root / "tools/activate.sh" and not entry.parent.is_symlink()
            and not entry.is_symlink() and entry.is_file()
            and entry.read_bytes() == tools_text(tools).encode())


def problems(base, profile, data):
    """Everything that stops the stable entry from loading. Nothing is written or run."""
    from .build_apps import _health
    from .package_operations import environment_path
    from .unified_profiles import tools_record

    rows = []

    def add(part, message, hint):
        rows.append({"part": part, "message": message, "hint": hint, "repairable": hint == REPAIR})

    try:
        environment_path(profile)
    except ForgeError as exc:
        add("packages", str(exc), exc.hint)
    tools = tools_record(profile)
    if not _tools_match(profile, tools):
        add("tools", f"The tool entry of profile {data['id']} is missing or out of date: {tools['activation']}", REPAIR)
    verified = {}
    for app in data.get("apps", []):
        if not app.get("enabled") or app.get("external"):
            continue
        state, reason, path = _health(base, app, verified)
        if state != "ready":
            via = f" ({' → '.join(path)})" if path else ""
            add("app", f"{app['name']} {app.get('version') or ''} is {state}: {reason}{via}".replace("  ", " "),
                f"jforge build install {app['name']}")
    if not rows:
        entry = profile.root / "activate.sh"
        if (entry.is_symlink() or not entry.is_file()
                or entry.read_text(encoding="utf-8") != text(profile, data, scripts(profile, data))):
            add("entry", f"The activation entry of profile {data['id']} is missing or out of date: {entry}", REPAIR)
    return rows


def handoff(base, profile, data):
    """The one check before a profile is selected or its entry is handed to a shell.

    It reads files only: loading a profile needs neither brew nor Spack to run.
    """
    import os
    from .unified_profiles import validate_python, verify

    verify(profile, data)
    validate_python(data, os.environ)
    require(base, profile, data)


def require(base, profile, data):
    if rows := problems(base, profile, data):
        raise ForgeError(
            f"Profile {data['id']} cannot be loaded:\n" + "\n".join("- " + row["message"] for row in rows),
            hint="\n".join(dict.fromkeys(row["hint"] for row in rows if row["hint"])) or None,
            details={"problems": rows})


def _workspaces(base, data):
    """Check the workspace, its published output and the specific file before repair."""
    from . import build_workspace
    from .app_dependencies import receipt_path

    for app in data.get("apps", []):
        if not app.get("workspace"):
            continue
        directory = Path(app["workspace"])
        marker = directory / build_workspace.MARKER
        entry = directory / "activate.sh"
        if directory.resolve() != directory or marker.is_symlink():
            raise ForgeError(f"Managed workspace paths must not be symbolic links: {directory}")
        if not marker.is_file():
            continue
        recorded = read_json(marker)
        if recorded.get("profile") != data["id"] or recorded.get("artifact_id") != app.get("artifact_id"):
            continue
        if (recorded.get("home") != str(base.root) or recorded.get("kind") != "workspace"
                or recorded.get("activation") != str(entry) or build_workspace.locate(directory) != directory):
            raise ForgeError(f"Invalid workspace activation record: {marker}")
        receipt = read_json(receipt_path(base, recorded["artifact_id"]))
        if (receipt.get("workspace") != str(directory) or receipt.get("prefix") != app.get("prefix")
                or Path(receipt["activation"]).parent != directory
                or receipt.get("artifact_id") != recorded["artifact_id"]
                or receipt.get("profile_instance") != data["id"]):
            raise ForgeError(f"The installation does not match its workspace: {directory}")
        build_workspace.check_script(directory, entry)
        yield directory


def repair(base, profile, *, dry_run=False):
    """Repair the package entry, then rewrite every entry made from it; verify by reading again."""
    from . import build_workspace, homebrew_backend
    from .build_apps import locked
    from .shell_repair import repair_apt_profile
    from .unified_profiles import _check_ready_tools, record, tools_record

    def run():
        data = record(profile)
        tools = tools_record(profile)
        state = profile.root / "packages.json"
        workspaces = list(_workspaces(base, data))
        tool_entry = profile.root / "tools/activate.sh"
        if Path(tools["activation"]) != tool_entry or tool_entry.parent.is_symlink():
            raise ForgeError(f"Invalid tool entry for profile {data['id']}: {tools['activation']}")
        tool_record = tool_entry.with_name("metadata.json")
        guarded = [state, profile.root / "activate.sh", tool_entry, tool_record,
                   *(directory / name for directory in workspaces for name in ("activate.sh", build_workspace.OUTPUTS))]
        for path in guarded:
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise ForgeError(f"Cannot repair an unrecognized profile file: {path}")
        if (tool_entry.is_file() and not _tools_match(profile, tools)
                and tools.get("entry_identity") != tools_identity(tool_entry)):
            raise ForgeError(f"Unrecognized tool entry is preserved: {tool_entry}",
                             hint="Move the file aside and run jforge env repair.")
        if data["backend"] == "homebrew" and state.is_file():
            runtime = Path(read_json(state)["activation"])
            guarded += [runtime, runtime.with_name("homebrew-environment.sh")]
        saved = {path: path.read_bytes() if path.is_file() else None for path in guarded}

        def complete(report):
            written = []

            def put(path, content):
                if path.is_file() and path.read_bytes() == content.encode():
                    return
                written.append(str(path))
                if not dry_run:
                    if path.parent in workspaces:
                        build_workspace.check_script(path.parent, path)
                    write_text(path, content)
                    if path.parent in workspaces:
                        build_workspace.record_output(path.parent, path)

            entry = Path(tools["activation"])
            if not _tools_match(profile, tools):
                _check_ready_tools(tools)  # Missing tools are a fault; only their entry is rebuilt.
                put(entry, tools_text(tools))
                if not dry_run:
                    write_json(tool_record, {**tools, "entry_identity": tools_identity(entry)})
            if dry_run and report["changed"]:
                written += [str(profile.root / "activate.sh"), *(str(path / "activate.sh") for path in workspaces)]
            elif not dry_run or not report["changed"]:
                put(profile.root / "activate.sh", text(profile, data, scripts(profile, data)))
                for directory in workspaces:
                    put(directory / "activate.sh", build_workspace.entry_text(directory, profile, data))
            report = {**report, "changed": bool(report["changed"] or written),
                      "entries": list(dict.fromkeys(written))}
            if not dry_run:
                remaining = problems(base, profile, data)
                if broken := [row for row in remaining if row["repairable"]]:
                    raise ForgeError(f"Repair of profile {data['id']} did not take effect: {broken[0]['message']}",
                                     code=1)
                selected = Path(scripts(profile, data)[0])
                if report.get("activation") and Path(report["activation"]) != selected:
                    raise ForgeError(f"The entry of profile {data['id']} does not load the repaired settings.", code=1)
                report["problems"] = remaining
            else:
                report["problems"] = [row for row in problems(base, profile, data) if not row["repairable"]]
            return report

        try:
            if data["backend"] == "homebrew":
                # Entries and checks run inside the Homebrew commit, so a failure there
                # also restores the shared references.
                return homebrew_backend.repair(profile, dry_run=dry_run, finish=complete)
            return complete(repair_apt_profile(profile, dry_run=dry_run))
        except BaseException:
            if not dry_run:
                for path, content in saved.items():
                    if content is None:
                        path.unlink(missing_ok=True)
                    elif not path.is_file() or path.read_bytes() != content:
                        path.write_bytes(content)
                if (saved[tool_entry] is not None and tool_entry.is_file()
                        and tools.get("entry_identity") and tools_identity(tool_entry) != tools["entry_identity"]):
                    write_json(tool_record, {**tools, "entry_identity": tools_identity(tool_entry)})
                for directory in workspaces:
                    path = directory / "activate.sh"
                    if saved[path] is not None and not build_workspace.owns(directory, path):
                        build_workspace.record_output(directory, path)
            raise

    if dry_run:
        return run()
    with locked(profile):
        return run()
