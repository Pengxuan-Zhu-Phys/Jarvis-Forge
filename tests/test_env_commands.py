"""Run the env commands as a user does: text for people, JSON for programs, exit codes for both."""

import json
from pathlib import Path

import pytest

from env_fixtures import Setting, tree
from jarvis_forge import env_instances as instances
from jarvis_forge.cli import main
from test_env_catalog import Release


def _fields(value):
    """Collect every field name in a nested error report."""
    if isinstance(value, dict):
        if "field" in value:
            yield value["field"]
        value = value.values()
    elif not isinstance(value, (list, tuple)):
        return
    for item in value:
        yield from _fields(item)


class Commands:
    def __init__(self, setting, capsys):
        self.setting, self.capsys = setting, capsys

    def text(self, *argv, code=0):
        found = main(["--home", str(self.setting.home.root), *map(str, argv)])
        out, err = self.capsys.readouterr()
        assert found == code, out + err
        return out + err

    def data(self, *argv, code=0):
        found = main(["--home", str(self.setting.home.root), "--json", *map(str, argv)])
        out, err = self.capsys.readouterr()
        assert found == code, out + err
        return json.loads(out or err)


@pytest.fixture
def setting(tmp_path, monkeypatch):
    monkeypatch.setenv("COLUMNS", "120")
    setting = Setting(tmp_path, monkeypatch)
    soft = setting.software
    soft.publish(soft.card("root", packages=["liba"]), soft.card("cbs", "1.2", requires={"root": ">=1"}),
                 soft.bundle("tools", ["tool"]))
    return setting


@pytest.fixture
def jforge(setting, capsys):
    return Commands(setting, capsys)


@pytest.fixture
def catalog(setting, tmp_path):
    release = Release(tmp_path / "release")
    release.rows.clear()
    release.add("cbs-analysis", "ColliderBit analysis", ["ubuntu24"],
                "apps: [cbs, tools]\npackages: [libb]\nvariables: {OMP_NUM_THREADS: 8}")
    return release


def test_official_environment_from_the_catalog_to_removal(setting, jforge, catalog):
    assert "jforge env update" in jforge.text("env", "list", "--available")
    assert jforge.data("env", "update", "--source", catalog.index())["added"] == ["cbs-analysis"]
    row, = jforge.data("env", "search", "cbs")["environments"]
    assert (row["name"], row["revision"], row["installed"]) == ("cbs-analysis", "1", False)
    assert "available" in jforge.text("env", "list", "--available")

    before = tree(setting.profile.root)
    preview = jforge.data("env", "install", "cbs-analysis", "--dry-run")
    assert "install_log" not in preview and not list((setting.home.root / "logs").glob("*.log"))
    assert preview["dry_run"] and tree(setting.profile.root) == before
    assert {row["name"]: row["action"] for row in preview["plans"][0]["apps"]} == dict.fromkeys(("root", "cbs", "tools"), "install")

    done = jforge.data("env", "install", "cbs-analysis")
    log = Path(done["install_log"])
    assert list((setting.home.root / "logs").glob("*.log")) == [log]
    text = log.read_text()
    assert "cbs-analysis" in text and "libb" in text
    assert text.count("CMake build") == 2 and text.count("CMake install") == 2
    assert "-- Installing:" in text and "Completed jforge env install" in text
    assert [row["name"] for row in done["committed"]] == ["cbs-analysis"]
    assert jforge.data("env", "current")["selected"] != "cbs-analysis", "An installation never selects."
    assert "up to date" in jforge.text("env", "install", "cbs-analysis")
    listed = {row["name"]: row for row in jforge.data("env", "list")["environments"]}
    assert listed["cbs-analysis"]["status"] == "ready" and not listed["cbs-analysis"]["selected"]

    details = jforge.data("env", "show", "cbs-analysis")["environment"]
    assert details["requested"]["variables"] == {"OMP_NUM_THREADS": "8"} and details["problems"] == []
    assert details["origin"]["kind"] == "official"
    assert "2 packages, 2 apps, 1 package set\n" in jforge.text("env", "show", "cbs-analysis")
    entry = setting.profile.root / "envs/cbs-analysis/activate.sh"
    assert jforge.text("env", "show", "cbs-analysis", "--path") == f"{entry}\n"

    jforge.text("env", "use", "cbs-analysis")
    assert jforge.text("env", "current", "--path") == f"{entry}\n"
    plan, = jforge.data("env", "remove", "cbs-analysis", "--dry-run")["plans"]
    assert "libb" in {row["name"] for row in plan["released"]} and entry.is_file()
    jforge.text("env", "remove", "cbs-analysis")
    assert not entry.exists() and instances.choice(setting.home)["type"] == "default"
    assert "No environment named cbs-analysis" in jforge.text("env", "remove", "cbs-analysis", code=2)


def test_fetched_recipe_becomes_an_own_environment(setting, jforge, catalog, tmp_path, monkeypatch):
    jforge.text("env", "update", "--source", catalog.index())
    jforge.text("env", "install", "cbs-analysis")
    study = tmp_path / "study"
    study.mkdir()
    monkeypatch.chdir(study)
    assert jforge.data("env", "fetch", "cbs-analysis", ".")["path"] == str(study / "env.yaml")
    assert "Give the recipe another name" in jforge.text("env", "install", ".", code=2)
    recipe = study / "env.yaml"
    recipe.write_text(recipe.read_text().replace("name: cbs-analysis", "name: my-study").replace("libb", "unrelated"))
    plan, = jforge.data("env", "install", ".", "--dry-run")["plans"]
    assert {row["action"] for row in plan["apps"]} == {"reuse"}, "Both environments use the same builds."
    jforge.text("env", "install", ".")
    skipped, = jforge.data("env", "upgrade")["skipped"][-1:]
    assert skipped["name"] == "my-study" and str(recipe) in skipped["hint"]


def test_failures_exit_with_a_hint_and_change_nothing(setting, jforge, catalog):
    jforge.text("env", "update", "--source", catalog.index())
    before = tree(setting.profile.root / "envs")
    assert "jforge env update" in jforge.text("env", "install", "nothing-here", code=2)
    broken = setting.recipe("broken", packages=["libb"], variables={"PATH": "/x"}, software=["root"])
    problems = jforge.data("env", "install", broken, code=2)["error"]["problems"]
    assert {"variables.PATH", "software"} <= {field for row in problems for field in _fields(row)}
    assert "env use default" in jforge.text("env", "switch", "default", code=2)
    assert jforge.text("env", "use", "nothing-here", code=2)
    assert tree(setting.profile.root / "envs") == before


def test_software_of_an_environment_is_protected_from_apt_and_build(setting, jforge):
    jforge.text("env", "install", setting.recipe("study", apps=["cbs"]))
    error = jforge.data("build", "remove", "root", "--yes", code=2)["error"]
    assert {row["environment"] for row in error["blocked_by"]} == {"study"}
    assert "study → cbs 1.2 → root 1.0" in error["message"]
    jforge.text("env", "remove", "study")
    jforge.text("build", "remove", "cbs", "root", "--yes")


def test_profile_commands_report_their_environments(setting, jforge):
    jforge.text("env", "install", setting.recipe("study", packages=["libb"]))
    jforge.text("env", "use", "study")
    from jarvis_forge import unified_profiles as profiles

    effects = profiles.remove(setting.home, "default", dry_run=True)
    assert [row["name"] for row in effects["environments"]] == ["study"] and len(effects["selected_by"]) == 1
    assert profiles._chosen_environment(setting.home, setting.profile)["problems"] == []
    (setting.profile.root / "envs/study/activate.sh").write_text("echo changed\n")
    chosen = profiles._chosen_environment(setting.home, setting.profile)
    assert chosen["name"] == "study" and chosen["status"] != "ready" and chosen["reason"]


def test_repair_without_a_name_covers_recipe_environments(setting, jforge, tmp_path, monkeypatch):
    jforge.text("env", "install", setting.recipe("study", packages=["libb"]))
    entry = setting.profile.root / "envs/study/activate.sh"
    entry.unlink()
    for dry_run in (True, False):
        report = jforge.data("env", "repair", *(["--dry-run"] if dry_run else []), code=1)  # The stand-in store has no tools.
        assert {(row["kind"], row["name"]) for row in report["targets"]} == {("environment", "default/study")}
        assert entry.exists() is not dry_run
    assert instances.describe(setting.home, setting.profile, "study")["status"] == "ready"
    assert not jforge.data("env", "repair", "study")["changed"]


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_a_build_ignores_the_environment_that_is_loaded(setting, jforge, shell):
    import os
    import shutil
    import subprocess

    from jarvis_forge import build_environment

    program = shutil.which(shell) or pytest.skip(f"{shell} is not installed.")
    jforge.text("env", "install", setting.recipe("study", packages=["libb"], apps=["root"],
                                                 variables={"OMP_NUM_THREADS": 8, "MODE": "env"}))
    entry = setting.profile.root / "envs/study/activate.sh"
    options = ["--noprofile", "--norc"] if shell == "bash" else ["-f"]
    printed = subprocess.run([program, *options, "-c", 'source "$1" && export MINE=1 && env -0', "test", str(entry)],
                             env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "MODE": "caller"},
                             capture_output=True, check=True).stdout.decode()
    loaded = dict(row.split("=", 1) for row in printed.split("\0") if row)
    assert loaded["OMP_NUM_THREADS"] == "8" and loaded["MODE"] == "env" and loaded["LIBB_DIR"]
    cleaned = build_environment.clean(setting.home, loaded)
    assert not {"OMP_NUM_THREADS", "LIBB_DIR", "JFORGE_ENV_NAME"} & cleaned.keys()
    assert cleaned["MODE"] == "caller" and cleaned["MINE"] == "1"


def test_only_changes_of_the_selected_environment_reach_the_shell(setting, jforge, monkeypatch):
    from jarvis_forge import shell_handoff

    sent = []
    monkeypatch.setenv("_JFORGE_SHELL_HANDOFF", "1")  # Both markers come from the loaded hook.
    monkeypatch.setenv("_JFORGE_HOOK_LOADED", "1")
    monkeypatch.setattr(shell_handoff, "send", lambda action, argument="": sent.append((action, str(argument))) or True)

    def reached(*argv):
        sent.clear()
        jforge.text(*argv)
        return list(sent)

    entry = str(setting.profile.root / "envs/study/activate.sh")
    study = setting.recipe("study", packages=["libb"])
    assert reached("env", "install", study) == []
    assert reached("env", "use", "study") == [("source", entry)]
    assert reached("env", "install", study) == [], "Nothing changed."
    setting.recipe("study", packages=["libb"], variables={"MODE": "2"})
    assert reached("env", "install", study, "--dry-run") == []
    assert reached("env", "install", study) == [("source", entry)]
    assert reached("env", "install", setting.recipe("other", packages=["liba"])) == []
    assert reached("build", "install", "root", "--yes") == [], "Direct builds belong to the default environment."
    assert reached("env", "remove", "other") == []
    (action, path), = reached("env", "remove", "study")
    assert action == "source" and path != entry and path.startswith(str(setting.profile.root))
