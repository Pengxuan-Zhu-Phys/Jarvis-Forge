"""Enabled apps protect the packages and apps they were built with."""
import json
from pathlib import Path

import pytest
import yaml

from jarvis_forge import build_apps
from jarvis_forge.cli import main
from jarvis_forge.package_lifecycle import protect_apps, split_unused
from jarvis_forge.storage import ForgeError, read_json, write_json
from test_app_dependencies import edit, home, install, request, scope, store
from test_project_builds import projects


def accept(plan):
    """Agree to a displayed plan, as the command line does."""


def refused(function, **options):
    with pytest.raises(ForgeError) as caught:
        function(**options)
    return caught.value


def files(home, scope):
    return {str(path): path.read_bytes() for folder in (scope.root / "apps", home.root / "builds/artifacts")
            for path in folder.rglob("*") if path.is_file()} | {
                name: (scope.root / name).read_bytes() for name in ("metadata.json", "activate.sh", "profile.yaml")
                if (scope.root / name).is_file()}


def test_a_real_build_protects_its_runtime_packages_but_not_its_tools(home, scope, store, projects):
    producer, consumer = projects
    request(producer, "liba")
    install(home, consumer)
    for name in ("liba", "libc"):
        for action in ("rebuild", "remove"):
            error = refused(lambda: protect_apps(scope, {action: [store.row(scope, name)]}))
            assert f"{action.capitalize()} {name} 1.0: consumer 1.0 → tiny 1.0 → {name} 1.0" in str(error)
            assert {tuple(row["dependency_path"]) for row in error.details["blocked_by"]} == {
                ("consumer 1.0", "tiny 1.0", f"{name} 1.0"), ("tiny 1.0", f"{name} 1.0")}
    others = [store.row(scope, name) for name in ("tool", "toollib", "unrelated")]
    protect_apps(scope, {"rebuild": others, "remove": others})
    free, kept = split_unused(scope, [store.row(scope, name) for name in ("liba", "unrelated")])
    assert [row["name"] for row in free] == ["unrelated"]
    assert {row["package"]["name"] for row in kept} == {"liba"}


@pytest.mark.parametrize("change", ["remove", "rebuild", "switch"])
def test_preview_and_execution_refuse_the_same_app_change(home, scope, store, projects, capsys, change):
    producer, consumer = projects
    install(home, consumer)
    if change == "switch":
        edit(producer, lambda config: config["steps"][0]["with"]["export"].update(version="1.1"))
    if change == "remove":
        command = lambda **options: build_apps.remove(home, ["tiny"], **options)
        argv = ["build", "remove", "tiny"]
    else:
        command = lambda **options: build_apps.install(home, str(producer), rebuild=change == "rebuild", **options)
        argv = ["build", "install", str(producer), *(["--rebuild"] if change == "rebuild" else [])]
    before = files(home, scope)
    preview, execution = refused(command, dry_run=True), refused(command, confirm=accept)
    action = {"switch": "disable"}.get(change, change)
    assert str(preview) == str(execution) and preview.details == execution.details
    assert f"{action.capitalize()} tiny 1.0: consumer 1.0 → tiny 1.0" in str(execution)
    assert files(home, scope) == before
    assert main(["--home", str(home.root), "--json", *argv]) == 2
    shown = json.loads(capsys.readouterr().out)["error"]
    row, = shown["blocked_by"]
    assert row["action"] == action and row["app"] == "consumer" and row["required"]["name"] == "tiny"
    assert row["dependency_path"] == ["consumer 1.0", "tiny 1.0"]
    assert "jforge build show consumer --profile default" in shown["hint"]


def test_remove_names_consumers_behind_other_apps(home, scope, store, projects, tmp_path):
    producer, consumer = projects
    install(home, consumer)
    script = yaml.safe_load(consumer.read_text())
    script.update(id="top", requires={"consumer": {"build": str(consumer), "output": "installation"}})
    source = Path(script["sources"]["consumer"]["path"]).with_name("top-src")
    source.mkdir()
    (source / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.20)\nproject(Top LANGUAGES CXX)\ninstall(FILES note.txt DESTINATION .)\n")
    (source / "note.txt").write_text("top\n")
    script["sources"] = {"top": {"path": str(source)}}
    script["steps"] = [{"id": "top", "uses": "cmake.project", "with": {
        "source": "${sources.top}", "dependencies": ["requires.consumer"], "cache": script["steps"][0]["with"]["cache"],
        "export": {"package": "Top", "version": "1.0"}}}]
    script["outputs"] = {"installation": {"step": "top", "publish_after": ["top"]}}
    top = tmp_path / "top.yaml"
    top.write_text(yaml.safe_dump(script))
    install(home, top)
    error = refused(build_apps.remove, base=home, references=["tiny"], confirm=accept)
    assert "Remove tiny 1.0: top 1.0 → consumer 1.0 → tiny 1.0" in str(error)
    assert {row["app"] for row in error.details["blocked_by"]} == {"top", "consumer"}
    # Removing the whole chain in one command leaves nobody behind.
    removed = build_apps.remove(home, ["tiny", "consumer", "top"], confirm=accept)
    assert {row["name"] for row in removed["apps"]} == {"tiny", "consumer", "top"}


def test_autoremove_keeps_a_disabled_version_that_an_enabled_app_was_built_with(home, scope, store, projects, capsys):
    producer, consumer = projects
    install(home, producer)
    pinned, = build_apps.installed(home)
    edit(consumer, lambda config: config.update(requires={
        "tiny": {"build": str(producer), "artifact": pinned["artifact_id"], "output": "installation"}}))
    for version in ("1.1", "1.2"):
        edit(producer, lambda config: config["steps"][0]["with"]["export"].update(version=version))
        install(home, producer)
    install(home, consumer)
    # Building against a pinned version does not switch the profile to it.
    assert [(row["name"], row["version"]) for row in build_apps.registered(scope) if row["enabled"]] == [
        ("consumer", "1.0"), ("tiny", "1.2")]
    for options in ({"dry_run": True}, {"confirm": accept}):
        result = build_apps.autoremove(home, **options)
        assert [row["version"] for row in result["apps"]] == ["1.1"]
        assert [row["dependency_path"] for row in result["kept"]] == [["consumer 1.0", "tiny 1.0"]]
    assert {(row["name"], row["version"], row["status"]) for row in build_apps.installed(home)} == {
        ("tiny", "1.0", "ready"), ("tiny", "1.2", "ready"), ("consumer", "1.0", "ready")}
    assert main(["--home", str(home.root), "build", "autoremove", "--dry-run"]) == 0
    assert "Kept for consumer 1.0 → tiny 1.0" in capsys.readouterr().out


def test_unknown_consumers_stop_a_removal_until_they_are_repaired(home, scope, store, projects):
    producer, consumer = projects
    install(home, consumer)
    data = read_json(scope.root / "metadata.json")
    row = next(row for row in data["apps"] if row["name"] == "consumer")
    receipt = home.root / "builds/artifacts" / row["artifact_id"] / "manifest.json"
    saved = receipt.read_bytes()
    receipt.unlink()
    error = refused(build_apps.remove, base=home, references=["tiny"], confirm=accept)
    assert "required apps of some enabled apps cannot be checked: consumer 1.0" in str(error)
    assert error.details["unverified_apps"][0]["app"] == "consumer"
    assert "jforge build install consumer --profile default" in error.hint
    receipt.write_bytes(saved)
    # The broken app itself can always go.
    receipt.unlink()
    assert build_apps.remove(home, ["consumer"], confirm=accept)["status"] == "passed"
    assert build_apps.remove(home, ["tiny"], confirm=accept)["status"] == "passed"


def test_turning_an_app_off_asks_for_its_consumers_too(home, scope, store, projects):
    from jarvis_forge.env_entries import drop_build
    _, consumer = projects
    install(home, consumer)
    assert "Disable tiny 1.0: consumer 1.0 → tiny 1.0" in str(refused(lambda: drop_build(home, scope, "tiny")))
    drop_build(home, scope, "consumer")
    drop_build(home, scope, "tiny")
    assert not any(row["enabled"] for row in build_apps.registered(scope))


def pinned_consumer(home, scope, producer, consumer):
    """consumer is built against tiny 1.0 by artifact while tiny 1.2 is the enabled version."""
    install(home, producer)
    pinned, = build_apps.installed(home)
    edit(consumer, lambda config: config.update(requires={
        "tiny": {"build": str(producer), "artifact": pinned["artifact_id"], "output": "installation"}}))
    edit(producer, lambda config: config["steps"][0]["with"]["export"].update(version="1.2"))
    install(home, producer)
    install(home, consumer)
    assert {(row["name"], row["version"]): row["enabled"] for row in build_apps.registered(scope)} == {
        ("tiny", "1.0"): False, ("tiny", "1.2"): True, ("consumer", "1.0"): True}
    return pinned


def runs(scope):
    """consumer loads the library through its own recorded activation, in a new process."""
    import subprocess
    row = next(row for row in build_apps.registered(scope) if row["name"] == "consumer")
    script = 'export JFORGE_PROFILE_INSTANCE=default && source "$1" && "$2"'
    return subprocess.run(["bash", "--noprofile", "--norc", "-c", script, "bash", row["activation"],
                           str(scope.root / "apps/consumer-1.0/bin/consumer")], capture_output=True).returncode == 0


def test_a_disabled_version_that_an_enabled_app_uses_is_not_rebuilt(home, scope, store, projects, capsys):
    producer, consumer = projects
    pinned_consumer(home, scope, producer, consumer)
    assert runs(scope)
    before = files(home, scope)
    command = lambda **options: build_apps.install(home, "tiny@1.0", rebuild=True, **options)
    preview, execution = refused(command, dry_run=True), refused(command, confirm=accept)
    assert str(preview) == str(execution) and preview.details == execution.details
    assert "Rebuild tiny 1.0: consumer 1.0 → tiny 1.0" in str(execution)
    for options in (["--dry-run"], ["--yes"]):
        assert main(["--home", str(home.root), "--json", "build", "install", "tiny@1.0", "--rebuild", *options]) == 2
        row, = json.loads(capsys.readouterr().out)["error"]["blocked_by"]
        assert (row["action"], row["app"], row["dependency_path"]) == ("rebuild", "consumer", ["consumer 1.0", "tiny 1.0"])
        assert row["required"]["version"] == "1.0"
    assert files(home, scope) == before and runs(scope)
    # The version nobody uses can still be rebuilt.
    assert build_apps.install(home, "tiny@1.2", rebuild=True, dry_run=True)["status"] == "planned"


def two_versions_and_a_consumer(home, scope, producer, consumer, tmp_path):
    """tiny 1.0 and 1.2 are installed; consumer needs ==1.2; other needs ==1.0. No pinned artifacts."""
    install(home, producer)
    edit(producer, lambda config: config["steps"][0]["with"]["export"].update(version="1.2"))
    install(home, producer)
    edit(consumer, lambda config: config["requires"]["tiny"].update(version="==1.2"))
    install(home, consumer)
    other = tmp_path / "other.yaml"
    config = yaml.safe_load(consumer.read_text())
    config["id"] = "other-build"
    config["requires"]["tiny"]["version"] = "==1.0"
    config["steps"][0]["with"]["export"].update(package="Other")
    other.write_text(yaml.safe_dump(config))
    return other


def test_an_implicit_switch_of_a_required_app_is_refused_before_anything_starts(
        home, scope, store, projects, tmp_path, capsys):
    producer, consumer = projects
    other = two_versions_and_a_consumer(home, scope, producer, consumer, tmp_path)
    before, calls = files(home, scope), list(store.calls)
    command = lambda **options: build_apps.install(home, str(other), **options)
    preview, execution = refused(command, dry_run=True), refused(command, confirm=accept)
    assert str(preview) == str(execution) and preview.details == execution.details
    assert "Disable tiny 1.2: consumer 1.0 → tiny 1.2" in str(execution)
    row, = execution.details["blocked_by"]
    assert (row["action"], row["app"], row["dependency_path"]) == ("disable", "consumer", ["consumer 1.0", "tiny 1.2"])
    for options in (["--dry-run"], ["--yes"]):
        assert main(["--home", str(home.root), "--json", "build", "install", str(other), *options]) == 2
        assert json.loads(capsys.readouterr().out)["error"]["blocked_by"] == execution.details["blocked_by"]
    assert files(home, scope) == before and store.calls == calls
    assert not (scope.root / "src/other-1.0").exists()
    assert {(row["name"], row["version"]) for row in build_apps.registered(scope) if row["enabled"]} == {
        ("tiny", "1.2"), ("consumer", "1.0")}
    # Removing the consumer lifts the conflict; the switch then happens.
    build_apps.remove(home, ["consumer"], confirm=accept)
    install(home, other)
    assert {(row["name"], row["version"]) for row in build_apps.registered(scope) if row["enabled"]} == {
        ("tiny", "1.0"), ("other", "1.0")}
