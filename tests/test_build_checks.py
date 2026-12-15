"""One build request is checked as a whole before anything is created, installed or enabled."""
import json
from pathlib import Path

import pytest
import yaml

from jarvis_forge import build_apps, builds, unified_profiles as profiles
from jarvis_forge.cli import main
from jarvis_forge.storage import ForgeError, ForgeHome, read_json, write_json
from profile_fixtures import project_profile
from test_app_dependencies import edit, home, install, request, scope, store
from test_project_builds import projects, save


def command(home, capsys, *argv):
    code = main(["--home", str(home.root), "--json", *argv])
    return code, json.loads(capsys.readouterr().out)


def footprint(home):
    """List what a refused request must leave alone."""
    scope = home.root / "profiles/default"
    return ((scope / "metadata.json").read_bytes(), (scope / "activate.sh").read_bytes(),
            sorted(str(path) for area in ("src", "build", "apps", "pkg") for path in (scope / area).glob("*")),
            sorted(path.name for path in (home.root / "runs").glob("*")),
            sorted(path.name for path in (home.root / "builds/workspaces").glob("*")))


def simple(path, name, *, requires=None, **config):
    """A command-only recipe; `requires` maps aliases to recipe paths."""
    return save(path / f"{name}.yaml", id=name, steps=[
        {"id": "x", "uses": "command", "with": {"argv": ["true"]}}],
        **({"requires": {alias: {"build": str(target), "output": "installation"} for alias, target in requires.items()}}
           if requires else {}), **config)


@pytest.mark.parametrize("mode", [["--yes"], ["--dry-run"]])
def test_unsupported_consumer_is_refused_before_its_dependency_is_built(home, scope, projects, capsys, mode):
    producer, consumer = projects
    edit(consumer, lambda config: config.update(profiles=["ubuntu26"]))
    before = footprint(home)
    code, result = command(home, capsys, "build", "install", str(consumer), *mode)
    assert code == 2 and not result["ok"]
    assert "Build consumer-build supports profiles ubuntu26. Current profile is ubuntu24." in result["error"]["message"]
    assert result["error"]["problems"] == [{
        "app": "consumer", "path": ["consumer"], "hint": "jforge profile create ubuntu26; jforge profile use ubuntu26",
        "message": "Build consumer-build supports profiles ubuntu26. Current profile is ubuntu24."}]
    assert footprint(home) == before


@pytest.mark.parametrize("mode", [["--yes"], ["--dry-run"]])
def test_every_problem_of_a_batch_is_reported_at_once(home, scope, projects, tmp_path, capsys, mode):
    producer, consumer = projects
    other = simple(tmp_path, "elsewhere", profiles=["ubuntu26"])
    edit(consumer, lambda config: config["requires"]["tiny"].update(version=">=3"))
    nested = simple(tmp_path, "nested", requires={"elsewhere": other})
    before = footprint(home)
    code, result = command(home, capsys, "build", "install", str(producer), str(consumer), str(nested), *mode)
    assert code == 2
    found = {tuple(row["path"]): row["message"] for row in result["error"]["problems"]}
    assert set(found) == {("consumer",), ("nested",), ("nested", "elsewhere")}
    assert "consumer needs tiny >=3, but tiny provides 1.0" in found[("consumer",)]
    assert "does not provide" in found[("nested",)] and "supports profiles ubuntu26" in found[("nested", "elsewhere")]
    assert "nested → elsewhere" in result["error"]["message"]
    assert footprint(home) == before


def test_fitting_batch_still_installs_in_order(home, scope, projects, capsys):
    producer, consumer = projects
    code, result = command(home, capsys, "build", "install", str(producer), str(consumer), "--yes")
    assert code == 0 and result["actions"] == ["installed", "installed"], result
    assert {row["name"] for row in build_apps.installed(home)} == {"tiny", "consumer"}


def test_request_names_the_apps_that_it_already_installed(home, scope, projects, tmp_path, monkeypatch, capsys):
    producer, _ = projects
    last = simple(tmp_path, "last")
    prepared = build_apps._dependencies
    def fail(base, scope, node, *args):
        if node["config"]["id"] == "last":
            raise ForgeError("The disk is full.", hint="Free some space.")
        return prepared(base, scope, node, *args)
    monkeypatch.setattr(build_apps, "_dependencies", fail)
    code, result = command(home, capsys, "build", "install", str(producer), str(last), "--yes")
    assert code == 2 and result["error"]["installed"] == [{"name": "tiny", "version": "1.0"}]
    assert result["error"]["hint"] == "Free some space. This command already installed tiny 1.0."


@pytest.mark.parametrize("change,message", [
    (lambda config: config["requires"]["tiny"].update(output="headers"), "needs output headers of tiny"),
    (lambda config: config["requires"]["tiny"].update(features=["mpi"]), "needs tiny with mpi"),
])
def test_output_contract_is_compared_before_the_dependency_is_built(home, scope, projects, change, message):
    _, consumer = projects
    edit(consumer, change)
    before = footprint(home)
    with pytest.raises(ForgeError, match=message):
        build_apps.install(home, str(consumer), confirm=lambda plan: None)
    assert footprint(home) == before


def test_standard_that_the_dependency_cannot_follow_is_refused(home, scope, projects):
    producer, consumer = projects
    def standard(config):
        config["parameters"]["cxx_standard"] = 20
    edit(consumer, standard)
    def fixed(config):
        config.pop("parameters")
        config["steps"][0]["with"]["cache"] = {}
    edit(producer, fixed)
    before = footprint(home)
    with pytest.raises(ForgeError, match="consumer uses C\\+\\+ standard 20, but tiny uses unspecified"):
        build_apps.install(home, str(consumer), confirm=lambda plan: None)
    assert footprint(home) == before


def test_dependency_is_built_with_the_standard_of_its_consumer(home, scope, projects):
    _, consumer = projects
    edit(consumer, lambda config: config["parameters"].update(cxx_standard=20))
    install(home, consumer)
    rows = {row["name"]: builds.artifact(home, row["artifact_id"]) for row in build_apps.installed(home)}
    assert rows["tiny"]["context"]["cxx_standard"] == rows["consumer"]["context"]["cxx_standard"] == "20"
    again = build_apps.install(home, str(consumer), confirm=lambda plan: pytest.fail("Nothing changed."))
    assert again["action"] == "reused"


@pytest.mark.parametrize("present", [False, True])
def test_exclusion_names_the_whole_way_to_the_excluded_app(home, scope, projects, tmp_path, capsys, present):
    """The way is found in recipes and in the records of installed apps."""
    producer, middle = projects
    if present:
        install(home, middle)
    top = save(tmp_path / "top.yaml", id="top", parameters={"cxx_standard": 17}, environment={"outputs_off": ["forgetiny"]},
               requires={"middle": {"build": str(middle), "output": "installation"}},
               steps=[{"id": "x", "uses": "command", "with": {"argv": ["true"], "dependencies": ["requires.middle"]}}])
    before = footprint(home)
    code, result = command(home, capsys, "build", "install", str(top), "--yes")
    assert code == 2 and "top excludes tiny" in result["error"]["message"]
    assert "top → consumer → tiny" in result["error"]["message"]
    assert footprint(home) == before


def test_exclusion_finds_a_native_package_behind_an_installed_app(home, scope, store, projects, tmp_path):
    producer, _ = projects
    request(producer, "liba")
    install(home, producer)
    top = save(tmp_path / "top.yaml", id="top", parameters={"cxx_standard": 17}, environment={"outputs_off": ["libc"]},
               requires={"tiny": {"build": str(producer), "output": "installation"}},
               steps=[{"id": "x", "uses": "command", "with": {"argv": ["true"], "dependencies": ["requires.tiny"]}}])
    with pytest.raises(ForgeError, match="top excludes libc.*top → tiny → libc"):
        build_apps.install(home, str(top), confirm=lambda plan: None)


def test_exclusion_concerns_only_the_app_that_declares_it(home, scope, projects, tmp_path):
    """A dependency can exclude an app that its consumer also needs."""
    producer, _ = projects
    plain = save(tmp_path / "plain.yaml", id="plain", parameters={"cxx_standard": 17}, environment={"outputs_off": ["tiny"]},
                 sources=yaml.safe_load(producer.read_text())["sources"], steps=[
                     {**yaml.safe_load(producer.read_text())["steps"][0]}],
                 outputs={"installation": {"step": "tiny", "publish_after": ["tiny"]}})
    edit(plain, lambda config: config["steps"][0]["with"]["export"].update(package="Plain"))
    top = save(tmp_path / "top.yaml", id="top", parameters={"cxx_standard": 17},
               requires={"plain": {"build": str(plain), "output": "installation"},
                         "tiny": {"build": str(producer), "output": "installation"}},
               steps=[{"id": "x", "uses": "command", "with": {"argv": ["true"]}}])
    result = builds.execute(home, top)
    assert result["status"] == "passed", result


def test_pinned_artifact_is_checked_with_the_request(home, scope, projects):
    producer, consumer = projects
    install(home, producer)
    row, = build_apps.installed(home)
    edit(consumer, lambda config: config["requires"]["tiny"].update(artifact=row["artifact_id"], version=">=2"))
    before = footprint(home)
    with pytest.raises(ForgeError, match="consumer needs tiny >=2, but tiny provides 1.0"):
        build_apps.install(home, str(consumer), confirm=lambda plan: None)
    other = project_profile(home, "second", select=False)
    edit(consumer, lambda config: config["requires"]["tiny"].pop("version"))
    with pytest.raises(ForgeError, match="belongs to another profile"):
        build_apps.install(home, str(consumer), scope=other, confirm=lambda plan: None)
    assert footprint(home) == before


def test_cycle_and_occupied_directory_stop_the_whole_batch(home, scope, projects, tmp_path, capsys):
    producer, _ = projects
    first = simple(tmp_path, "first", requires={"second": tmp_path / "second.yaml"})
    simple(tmp_path, "second", requires={"first": first})
    occupied = simple(tmp_path, "occupied")
    (scope.root / "apps/occupied-dev").mkdir(parents=True)
    (scope.root / "apps/occupied-dev/keep").touch()
    before = footprint(home)
    code, result = command(home, capsys, "build", "install", str(producer), str(first), str(occupied), "--yes")
    assert code == 2
    messages = [row["message"] for row in result["error"]["problems"]]
    assert any("cycle: first -> second -> first" in text for text in messages), messages
    assert any("Unregistered app directory is preserved" in text for text in messages), messages
    assert footprint(home) == before


def test_protected_consumer_at_the_end_of_a_batch_keeps_the_first_app_out(home, scope, projects, tmp_path, capsys):
    producer, consumer = projects
    install(home, consumer)
    edit(producer, lambda config: config["steps"][0]["with"]["export"].update(version="2.0"))
    extra = simple(tmp_path, "extra")
    before = footprint(home)
    code, result = command(home, capsys, "build", "install", str(extra), str(producer), "--yes")
    assert code == 2 and "consumer" in result["error"]["message"], result
    assert footprint(home) == before


def test_upgrade_checks_all_new_recipes_first(home, scope, projects, tmp_path, monkeypatch, capsys):
    producer, _ = projects
    source = yaml.safe_load(producer.read_text())
    other = save(tmp_path / "other.yaml", **{**source, "id": "other", "steps": [
        {**source["steps"][0], "with": {**source["steps"][0]["with"], "export": {"package": "Other", "version": "1.0"}}}]})
    install(home, producer)
    install(home, other)
    recipes = {"tiny": producer, "other": other}
    monkeypatch.setattr(build_apps.build_catalog, "acquire", lambda base, name, **options: recipes[name])
    edit(producer, lambda config: config["steps"][0]["with"]["export"].update(version="2.0"))
    def unsupported(config):
        config["steps"][0]["with"]["export"].update(version="2.0")
        config["profiles"] = ["ubuntu26"]
    edit(other, unsupported)
    before = footprint(home)
    for mode in (["--yes"], ["--dry-run"]):
        code, result = command(home, capsys, "build", "upgrade", "tiny", "other", *mode)
        assert code == 2 and "supports profiles ubuntu26" in result["error"]["message"], result
        assert footprint(home) == before


def test_project_checks_of_the_whole_request_run_before_the_first_build(home, scope, projects, tmp_path):
    """The card's own `checks.before` scripts count, also for the last app of the request."""
    producer, _ = projects
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/host.py").write_text("import sys\nprint('no such accelerator', file=sys.stderr)\nsys.exit(3)\n")
    card = tmp_path / "card.yaml"
    card.write_text(yaml.safe_dump({
        "name": "card", "requires": {"tiny": {"build": str(producer)}}, "build": {
            "name": "Card", "version": "1.0", "source": str(tmp_path / "producer-src"), "cmake": {"options": {"CMAKE_CXX_STANDARD": 17}}},
        "checks": {"before": {"tools": ["cmake"], "scripts": ["scripts/host.py"]}}}))
    before = footprint(home)
    with pytest.raises(ForgeError, match="no such accelerator"):
        build_apps.install_all(home, [str(producer), str(card)], confirm=lambda plan: None)
    assert footprint(home) == before


def test_preview_does_not_run_project_checks(home, scope, projects, tmp_path):
    producer, _ = projects
    marker = tmp_path / "ran"
    card = tmp_path / "card.yaml"
    card.write_text(yaml.safe_dump({
        "name": "card", "requires": {"tiny": {"build": str(producer)}}, "build": {
            "name": "Card", "version": "1.0", "source": str(tmp_path / "producer-src"), "cmake": {"options": {"CMAKE_CXX_STANDARD": 17}}},
        "checks": {"before": [["touch", str(marker)]]}}))
    result = build_apps.install(home, str(card), dry_run=True)
    assert [row["action"] for row in result["apps"]] == ["install", "install"]
    assert not marker.exists()


def test_execution_checks_the_same_graph(home, scope, projects, tmp_path):
    """A benchmark builds a recipe directly; it gets the same answers without a run."""
    _, consumer = projects
    edit(consumer, lambda config: config.update(environment={"outputs_off": ["tiny"]}, profiles=["ubuntu26"]))
    with pytest.raises(ForgeError) as error:
        builds.execute(home, consumer)
    assert [row["app"] for row in error.value.details["problems"]] == ["consumer", "consumer"]
    assert not list((home.root / "runs").iterdir())


def test_nested_failures_name_every_installed_app_once():
    from jarvis_forge import build_apps
    error = ForgeError("The consumer build failed.", hint="Fix the source.")
    build_apps._after(error, [{"apps": [{"name": "tiny", "version": "1.0"}]}])  # required app
    build_apps._after(error, [{"apps": [{"name": "first", "version": "2.0"}]}])  # earlier request
    build_apps._after(error, [])
    assert error.details["installed"] == [{"name": "first", "version": "2.0"}, {"name": "tiny", "version": "1.0"}]
    assert error.hint == "Fix the source. This command already installed first 2.0, tiny 1.0."


def test_a_batch_with_an_implicit_conflict_installs_none_of_its_apps(home, scope, store, projects, tmp_path):
    from test_app_protection import accept, files, refused, two_versions_and_a_consumer
    producer, consumer = projects
    other = two_versions_and_a_consumer(home, scope, producer, consumer, tmp_path)
    source = tmp_path / "first-src"
    source.mkdir()
    (source / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.20)\nproject(First NONE)\n"
                                           "install(FILES note.txt DESTINATION .)\n")
    (source / "note.txt").write_text("first\n")
    first = save(tmp_path / "first.yaml", id="first-build", sources={"first": {"path": str(source)}},
                 steps=[{"id": "first", "uses": "cmake.project", "with": {
                     "source": "${sources.first}", "export": {"package": "First", "version": "1.0"}}}],
                 outputs={"installation": {"step": "first", "publish_after": ["first"]}})
    before, calls = files(home, scope), list(store.calls)
    error = refused(build_apps.install_all, base=home, references=[str(first), str(other)], confirm=accept)
    assert "Disable tiny 1.2: consumer 1.0 → tiny 1.2" in str(error)
    assert files(home, scope) == before and store.calls == calls
    assert not (scope.root / "src/first-1.0").exists() and not (scope.root / "src/other-1.0").exists()
