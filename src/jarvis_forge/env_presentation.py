"""Text output of every `jforge env` command. The JSON results stay in env_cli and env_transactions."""

from __future__ import annotations

from rich.text import Text

from .build_names import app_name
from .presentation import _columns, field, line, package_list, scalar

HOOK = 'eval "$(command jforge shell-init)"'
DONE = {"install": "installed", "refresh": "updated", "upgrade": "upgraded", "remove": "removed", "reuse": "up to date"}


def _table(console, headers, rows):
    """Print columns, or one block per row when the terminal is too narrow for them."""
    if _columns(console, headers, rows):
        return
    for row in rows:
        line(console, "  " + row[0], style="bold")
        for title, value in zip(headers[1:], row[1:]):
            if value:
                line(console, f"    {title}: {value}")


def _origin(row):
    source = row.get("source") or "unknown"
    return f"{source} {row['revision']}" if source == "official" and row.get("revision") else source


def _hint(console, hint, *, indent="    "):
    for text in (hint or "").splitlines():
        line(console, indent + text, style="dim")


def _troubles(console, rows):
    seen = set()
    for row in rows:
        line(console, "    " + row["message"], style="red")
        if len(row.get("dependency_path") or []) > 1:
            line(console, "    " + " → ".join(row["dependency_path"]), style="dim")
        if row.get("hint") and row["hint"] not in seen:
            seen.add(row["hint"])
            _hint(console, row["hint"])


def installed(console, values):
    rows = values["environments"]
    managed = [row for row in rows if row["kind"] != "script"]
    scripts = [row for row in rows if row["kind"] == "script"]
    if values.get("profile"):
        line(console, f"Environments · {values['profile']}", style="bold")
        _table(console, ["Name", "Profile", "State", "Source"],
               [[row["name"], row["profile"], row["status"], _origin(row)] for row in managed])
    else:
        line(console, "No profile is selected, so there are no installed environments.")
        line(console, "  jforge profile check", style="dim")
    if scripts:
        line(console)
        line(console, "Registered scripts", style="bold")
        _table(console, ["Name", "State", "Revision"],
               [[row["name"], row["status"], row["revision"] or ""] for row in scripts])
        for row in scripts:
            if row.get("description"):
                line(console, f"  {row['name']}: {row['description']}", style="dim")
    if troubled := [row for row in rows if row.get("reason")]:
        line(console)
        for row in troubled:
            line(console, f"  {row['name']} · {row['reason']}", style="red")
    for row in managed:
        if row.get("available_revision"):
            line(console, f"  {row['name']} · revision {row['available_revision']} is available: jforge env upgrade {row['name']}",
                 style="dim")
        if row.get("edited_copy"):
            line(console, f"  {row['name']} · your edited copy is not installed: {row['edited_copy']}", style="dim")
    line(console)
    selected = next((row for row in rows if row["selected"]), None)
    if selected:
        line(console, f"Selected for new shells: {selected['name']}")
    elif values.get("detached"):
        line(console, "Selected for new shells: none (detached)")
    elif values.get("selected"):
        line(console, f"Selected for new shells: {values['selected']} (not in this list)")
    if values.get("problem"):
        line(console, values["problem"], style="red")
    line(console, "Choose another one with jforge env use NAME.", style="dim")


def available(console, values):
    rows = values["environments"]
    if not values["cached"]:
        line(console, "No official environment catalog is cached.")
        line(console, "  " + values["hint"], style="dim")
        return
    if not rows:
        line(console, "No official environment matches." if values.get("query") else "The catalog has no environment for this profile.")
        return
    where = f" · {values['profile']}" if values.get("profile") else ""
    line(console, f"Official environments{where}", style="bold")
    _table(console, ["Name", "Revision", "Profiles", "State"],
           [[row["name"], row["revision"], ", ".join(row["profiles"]), "installed" if row["installed"] else "available"] for row in rows])
    for row in rows:
        if row["description"]:
            line(console, f"  {row['name']}: {row['description']}", style="dim")
    line(console)
    line(console, "Install one with jforge env install NAME.", style="dim")


def _count(rows, noun):
    return f"{len(rows)} {noun}" + ("" if len(rows) == 1 else "s")


def _app(row):
    settings = ", ".join(f"{key}={scalar(value)}" for key, value in (row.get("set") or {}).items())
    return " ".join(filter(None, [row["name"], row.get("version")])) + (f" ({settings})" if settings else "")


def _requests(console, requested):
    rows = [("package", spec) for spec in requested["packages"]]
    rows += [("app", _app(row)) for row in requested["apps"]]
    rows += [("without", name) for name in requested["exclude"]]
    rows += [("variable", f"{key}={value}") for key, value in requested["variables"].items()]
    line(console, "  Requests:" if rows else "  Requests: none")
    for kind, text in rows:
        line(console, f"    {kind} {text}")


def _loads(console, resolved):
    """Name what was requested; the rest of the graph is a count until --expanded."""
    nodes = resolved["packages"]["nodes"]
    names = {row["artifact_id"]: f"{row['name']} {row['version']}" for row in resolved["apps"]}
    line(console, f"  Loads: {_count(nodes, 'package')}, {_count(names, 'app')}" + (
        f", {_count(resolved['bundles'], 'package set')}" if resolved["bundles"] else ""))
    for row in resolved["apps"]:
        if row["root"]:
            through = [names[key] for key in row["requires"] if key in names]
            line(console, f"    {names[row['artifact_id']]}" + (" → " + ", ".join(through) if through else ""))
    for row in resolved["bundles"]:
        line(console, f"    {row['name']}: {_count(row['nodes'], 'package')}")


def details(console, values):
    row = values["environment"]
    line(console, f"{row['name']} · {row['status']}", style="bold")
    if row.get("description"):
        line(console, "  " + row["description"])
    if row.get("profile"):
        line(console, "  Profile: " + row["profile"])
    line(console, "  Source: " + _origin(row))
    if row["resolved"] is not None:
        line(console, "  Selected: " + scalar(row["selected"]))
    _requests(console, row["requested"])
    if row["resolved"] is not None:
        _loads(console, row["resolved"])
    if row.get("path"):
        line(console, "  Entry:" if row["resolved"] is not None else "  Recipe:")
        line(console, "    " + row["path"])
    if row.get("problems"):
        line(console, "  Problems:", style="bold")
        _troubles(console, row["problems"])
    if row.get("available_revision"):
        line(console, f"  Revision {row['available_revision']} is available: jforge env upgrade {row['name']}", style="dim")
    if row.get("edited_copy"):
        line(console, f"  Your edited copy is not installed: {row['edited_copy']}", style="dim")
    if failure := row.get("last_failure"):
        line(console, f"  The last {failure['action']} did not finish: {failure['error']}", style="yellow")
        line(console, "    " + failure["path"], style="dim")
    if values.get("expanded"):
        expanded(console, values["expanded"])
    if row["resolved"] is None:
        target = row["name"] if row["source"] == "official" or row.get("edited") is not None else row["path"]
        line(console, f"  See the complete plan with jforge env install {target} --dry-run", style="dim")


def expanded(console, values):
    line(console, "  Dependencies:", style="bold")
    for row in values["apps"]:
        requires = [item["name"] + (f" {item['version']}" if item.get("version") else "") if isinstance(item, dict) else item
                    for item in row.get("requires", [])]
        known = {item.get("artifact_id"): f"{item['name']} {item['version']}" for item in values["apps"]}
        requires = [known.get(item, item) for item in requires]
        mark = "" if row["state"] == "bound" else f" [{row['state']}]"
        line(console, f"    app {row['name']} {row.get('version') or ''}".rstrip() + mark
             + (" → " + ", ".join(requires) if requires else ""))
        if row.get("reason"):
            line(console, "      " + row["reason"], style="dim")
        for spec in row.get("packages", []):
            line(console, f"      package {spec}", style="dim")
    for row in values["bundles"]:
        line(console, f"    package set {row['name']}: " + ", ".join(row["packages"]))
    for row in values["packages"]:
        mark = "" if row["state"] == "bound" else f" [{row['state']}]"
        line(console, f"    package {row['name']} {row.get('version') or ''}".rstrip() + mark)


# --- plans and results ----------------------------------------------------------


def _label(row):
    return " ".join(filter(None, [row["name"], row.get("version")]))


def _row(console, title, text):
    content = Text(f"  {title:<10}")
    content.append(text)
    console.print(content, soft_wrap=True)


def _names(console, title, rows, *, label=_label):
    """One line while the names fit, else the number and one name per line."""
    names = list(dict.fromkeys(map(label, rows)))
    text = ", ".join(names)
    if len(names) > 1 and Text(text).cell_len + 12 > console.width:
        _row(console, title, str(len(names)))
        for name in names:
            line(console, "            " + name)
    elif names:
        _row(console, title, text)


def plan(console, values, *, verbose=False):
    """The same view for a preview and for the plan that is about to run."""
    for row in values["plans"]:
        line(console, f"Environment  {row['name']} · {values['profile']}", style="bold")
        if row["action"] == "remove":
            _removal(console, row)
            continue
        verb = {"install": "New", "reuse": "Ready", "refresh": "Update", "upgrade": "Upgrade"}[row["action"]]
        if row.get("reason"):
            _row(console, verb, row["reason"])
        apps = row["apps"]
        _names(console, "Reuse", [item for item in apps if item["action"] in {"reuse", "enable"}])
        for item in apps:
            if item["action"] in {"reuse", "enable"}:
                continue
            through = [name for name in item.get("required_by", []) if name != row["name"]]
            text = _label(item) + (f" (needed by {', '.join(through)})" if through else "")
            _row(console, "Build" if item["action"] == "install" else item["action"].capitalize(),
                 text + (f" · {item['reason']}" if item.get("reason") else ""))
        if row["action"] != "reuse":
            packages = row["packages"]
            title = "Reuse" if all(item.get("action") == "reuse" for item in packages) else "Requires"
            package_list(console, f"  {title:<10}", dict.fromkeys(item["request"] for item in packages),
                         verbose=verbose)
        if row["released"]:
            _names(console, "Releases", row["released"])
        if row.get("note"):
            _row(console, "Note", row["note"])
            line(console, "            " + row["hint"], style="dim")
    for root in values.get("reselected", []):
        _row(console, "Reselect", f"{root['name']} {root['version']} → {root['selected_version']}")
        for consumer in root["retained_by"]:
            _row(console, "Keep", consumer)
    changes = values["changes"]
    if any(changes.values()):
        line(console, "Packages to change", style="bold")
        for action in ("install", "rebuild", "remove"):
            package_list(console, f"  {action.capitalize():<10}", map(_label, changes.get(action, [])),
                         verbose=verbose)
    for row in values["skipped"]:
        line(console, f"Skipped  {row['name']} · {row['reason']}")
        _hint(console, row.get("hint"), indent="         ")
    for name in values["pending_recovery"]:
        line(console, f"An earlier change of {name} did not finish. The next install, upgrade or remove undoes it first.",
             style="yellow")


def _removal(console, row):
    if row.get("reason"):
        _row(console, "Damaged", row["reason"])
    free = [item for item in row["released"] if not item["used_by"]]
    kept = [item for item in row["released"] if item["used_by"]]
    _names(console, "Releases", free)
    for item in kept:
        _row(console, "In use", f"{_label(item)} · {', '.join(item['used_by'])}")
    if row["selected"]:
        _row(console, "Selection", "default takes its place")


def _shell(console, values):
    if values.get("shell") == "pending":
        line(console, "This shell loads the change when the command returns.")
    elif values.get("shell") == "unchanged":
        line(console, "Saved for new shells. This shell is unchanged.")
        line(console, f"Load the hook with: {HOOK}", style="dim")


def result(console, command, values, *, verbose=False):
    if values["dry_run"]:
        line(console, f"jforge {command}: preview", style="bold")
        plan(console, values, verbose=verbose)
        if not values["plans"]:
            line(console, "  Nothing to do.")
        line(console, "Preview only. Nothing was installed or selected.", style="dim")
        return
    done = {row["name"]: row for row in values["committed"]}
    for row in values["plans"]:
        line(console, f"{row['name']} · {DONE[row['action']]}", style="bold")
        if row["name"] in done and done[row["name"]].get("kept"):
            line(console, "  Its recipe and record are kept in " + done[row["name"]]["kept"], style="dim")
        if row.get("note"):
            line(console, "  " + row["note"])
            _hint(console, row.get("hint"), indent="  ")
    if not values["plans"]:
        line(console, "Nothing to do.")
    for row in values["skipped"]:
        line(console, f"{row['name']} · skipped · {row['reason']}")
        _hint(console, row.get("hint"), indent="  ")
    if command == "env remove":
        free = [item for row in values["plans"] for item in row["released"] if not item["used_by"]]
        if any(item["kind"] == "package" for item in free):
            line(console, "Delete unused packages with jforge apt autoremove.", style="dim")
        if any(item["kind"] == "app" for item in free):
            line(console, "Delete unused apps with jforge build autoremove.", style="dim")
    elif unselected := [row["name"] for row in values["plans"] if not row["selected"]]:
        line(console, f"Load with jforge env use {unselected[0] if len(unselected) == 1 else 'NAME'}", style="dim")
    if values.get("shell"):
        _shell(console, values)
    if values.get("cleanup_error"):
        line(console, "The change is complete. Some temporary files remain: " + str(values["cleanup_error"]), style="yellow")


def catalog(console, command, values):
    if command == "env fetch":
        verb = "would be written" if values["dry_run"] and values["changed"] else "written" if values["changed"] else "already here"
        line(console, f"{values['environment']} · revision {values['revision']} · {verb}", style="bold")
        line(console, "  " + values["path"])
        line(console, "Edit it, then run:")
        line(console, "  " + values["next"])
        return
    if values.get("dry_run"):
        line(console, "Environment catalog: preview", style="bold")
        line(console, "  " + values["source"])
        return
    line(console, f"Environment catalog · revision {values['revision']}", style="bold")
    if not values["changed"]:
        line(console, "  Already current.")
    for key in ("added", "updated", "removed"):
        if values[key]:
            line(console, f"  {key.capitalize()}: " + ", ".join(values[key]))
    for name, profiles in values["excluded"].items():
        line(console, f"  {name} is for {', '.join(profiles)}.", style="dim")


def selection(console, command, values):
    if command == "env detach":
        line(console, "Detached." if not values.get("dry_run") else "Detach: preview", style="bold")
        if values.get("previous"):
            field(console, "previous", values["previous"])
    elif command == "env drop":
        line(console, "Removed from the default environment: " + app_name(values["build_id"]), style="bold")
        field(console, "path", values["path"])
    else:
        line(console, ("Would select: " if values.get("dry_run") else "Selected environment: ") + str(values.get("selected")),
             style="bold")
        if values.get("profile"):
            field(console, "profile", values["profile"])
        if values.get("description"):
            field(console, "description", values["description"])
        field(console, "path", values["path"])
    if values.get("shell") == "pending":
        line(console, "This shell applies the change when the command returns.")
    elif values.get("shell") == "unchanged" and command == "env drop":
        line(console, "The default environment no longer loads it. This shell is unchanged.")
    elif values.get("shell") == "unchanged" and not values.get("dry_run"):
        line(console, "Saved for new shells. This shell is unchanged.")
        line(console, f"Load the hook with: {HOOK}", style="dim")


def current(console, values):
    if values["selected"] is None:
        line(console, "Detached. New shells load nothing." if values["detached"] else "No environment is selected.", style="bold")
    else:
        where = f" · {values['profile']}" if values["kind"] != "script" and values.get("profile") else ""
        line(console, f"Selected for new shells: {values['selected']}{where}", style="bold")
        line(console, "  " + values["path"])
    if loaded := values.get("loaded"):
        line(console, "Loaded in this shell: " + loaded["name"] + (f" · {loaded['profile']}" if loaded.get("profile") else ""))
    else:
        line(console, "Loaded in this shell: nothing from Forge")


def metadata(console, values):
    record, kind = values["metadata"], values["kind"]
    line(console, f"{values['name']} [{kind}]", style="bold")
    if record.get("description"):
        line(console, "  " + record["description"])
    line(console)
    field(console, "metadata", values.get("path"))
    if kind == "recipe":
        line(console, "Entry:")
        line(console, "  " + record["activation"]["entry"])
        field(console, "generation", record["generation"])
        line(console, f"Source: {_origin({'source': record['source']['kind'], 'revision': record['source'].get('revision')})}")
        _requests(console, record["requested"])
        _loads(console, record["resolved"])
        return
    if record.get("activation"):
        field(console, "activation", record["activation"])
    if record.get("profile"):
        field(console, "profile", record["profile"])
    field(console, "revision", record.get("revision"))
    if record.get("backend_activation"):
        field(console, "packages" if kind == "default" else "revision_script", record["backend_activation"])
    builds = record.get("builds") if isinstance(record.get("builds"), list) else []
    line(console, f"Builds ({len(builds)}):", style="bold")
    if not builds:
        line(console, "  none")
    for item in builds:
        if not isinstance(item, dict):
            line(console, "  " + scalar(item))
            continue
        title, output = app_name(item.get("build_id") or "build"), item.get("output")
        line(console, "  " + title + (f" · {output}" if output and output != title else ""))
        if item.get("artifact_id"):
            line(console, "    artifact " + str(item["artifact_id"]), style="dim")
        if item.get("activation"):
            line(console, "    " + item["activation"], style="dim")
    if kind == "default":
        omitted = record.get("omitted_builds")
        names = [item for item in omitted if isinstance(item, str)] if isinstance(omitted, list) else []
        line(console, f"Omitted ({len(names)}):", style="bold")
        for item in names or ["none"]:
            line(console, "  " + app_name(item))


def render(console, command, values, *, verbose=False):
    """Print one result; return False for a command that the general view shows well enough."""
    if command == "env list" and values.get("view") == "installed":
        installed(console, values)
    elif command in {"env list", "env search"} and values.get("view") == "available":
        available(console, values)
    elif command == "env show" and "resolved" in values.get("environment", {}):
        details(console, values)
    elif command in {"env install", "env upgrade", "env remove"} and "plans" in values:
        result(console, command, values, verbose=verbose)
    elif command in {"env fetch", "env update"}:
        catalog(console, command, values)
    elif command in {"env use", "env detach", "env drop"}:
        selection(console, command, values)
    elif command == "env current" and "kind" in values:
        current(console, values)
    elif command == "env metadata" and "metadata" in values:
        metadata(console, values)
    else:
        return False
    return True
