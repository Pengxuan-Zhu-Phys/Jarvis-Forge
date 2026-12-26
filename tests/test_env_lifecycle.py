"""Exercise the public CLI over one continuous history, including an existing profile."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from env_fixtures import Setting, tree
from jarvis_forge import cmake
from jarvis_forge.storage import ForgeHome
from test_env_catalog import Release
from test_env_commands import Commands


@pytest.fixture
def session(tmp_path, monkeypatch, capsys):
    base = ForgeHome(tmp_path / "forge")
    cli = Commands(SimpleNamespace(home=base), capsys)
    assert not base.root.exists()
    cli.data("init")
    setting = Setting(tmp_path, monkeypatch)
    soft = setting.software
    soft.publish(soft.card("core", packages=["liba"]), soft.card("solver", requires={"core": ">=1"}))
    return setting, cli


def test_catalog_and_local_copies_share_builds_but_upgrade_independently(session, tmp_path):
    setting, cli = session
    release = Release(tmp_path / "catalog")
    release.rows.clear()
    release.add("analysis", "Analysis", ["ubuntu24"], "apps: [solver]\nvariables: {MODE: first}")
    assert cli.data("env", "update", "--source", release.index())["added"] == ["analysis"]
    assert cli.data("env", "search", "anal")["environments"][0]["name"] == "analysis"
    project = tmp_path / "local study"
    cli.text("env", "fetch", "analysis", project, "--dry-run")
    assert not project.exists()
    file = Path(cli.data("env", "fetch", "analysis", project)["path"])
    request = yaml.safe_load(file.read_text())
    request.update(name="experiment", packages=["libb"], variables={"MODE": "own"})
    file.write_text(yaml.safe_dump(request))
    own = file.read_bytes()
    assert "differs" in cli.text("env", "fetch", "analysis", project, code=2)
    before = tree(setting.profile.root)
    first, second = cli.data("env", "install", "analysis", project, "--dry-run")["plans"]
    assert {row["action"] for row in first["apps"]} == {"install"}
    assert {row["action"] for row in second["apps"]} == {"reuse"}
    assert tree(setting.profile.root) == before
    installed = cli.data("env", "install", "analysis", project)
    assert [row["name"] for row in installed["committed"]] == ["analysis", "experiment"]
    assert "up to date" in cli.text("env", "install", "analysis", project)
    assert cli.data("env", "current")["selected"] == "default"
    cli.text("env", "use", "experiment")
    path = Path(cli.text("env", "current", "--path").strip())
    assert path.is_file() and cli.text("env", "show", "experiment", "--path") == str(path) + "\n"
    assert cmake.capture(path)["MODE"] == "own"
    path.unlink()
    assert cli.data("env", "repair", "experiment", "--dry-run")["changed"] and not path.exists()
    assert cli.data("env", "repair", "experiment")["changed"] and cmake.capture(path)["MODE"] == "own"
    cli.text("env", "use", "analysis")
    release.add("analysis", "Analysis v2", ["ubuntu24"], "apps: [solver]\nvariables: {MODE: second}", revision="2")
    cli.text("env", "update", "--source", release.index())
    official = Path(cli.text("env", "current", "--path").strip())
    preview = cli.data("env", "upgrade", "--dry-run")
    assert preview["plans"][0]["action"] == "upgrade" and cmake.capture(official)["MODE"] == "first"
    assert "env install" in cli.data("env", "upgrade", "experiment", code=2)["error"]["hint"]
    cli.text("env", "upgrade", "analysis")
    assert cmake.capture(official)["MODE"] == "second" and cmake.capture(path)["MODE"] == "own"
    assert cli.data("env", "metadata", "analysis")["metadata"]["source"]["revision"] == "2"
    assert cli.data("env", "remove", "analysis", "--dry-run")["dry_run"] and official.exists()
    cli.text("env", "remove", "analysis", "experiment")
    assert cli.data("env", "current")["selected"] == "default"
    assert not path.exists() and not official.exists() and file.read_bytes() == own
    assert cli.data("env", "remove", "experiment", code=2)["error"]["message"]


def test_existing_script_and_direct_installs_remain_independent(session, tmp_path):
    setting, cli = session
    script = tmp_path / "site.sh"
    script.write_text("export SITE_SETTING=old\n")
    original = cli.data("env", "add", "site", "--shell", script)["environment"]
    cli.text("env", "use", "script:site")
    entry = Path(cli.text("env", "current", "--path").strip())
    assert cmake.capture(entry)["SITE_SETTING"] == "old"
    cli.text("apt", "install", "unrelated", "--yes")
    cli.text("build", "install", "core", "--yes")
    project = setting.recipe("study", packages=["libb"], apps=["solver"])
    cli.text("env", "install", project)
    assert cli.data("env", "current")["selected"] == "site"
    assert cli.data("env", "add", "study", "--shell", script, code=2)["error"]
    cli.text("env", "use", "study")
    cli.text("apt", "install", "tool", "--yes")
    assert cli.data("env", "current")["selected"] == "study"
    selected = cmake.capture(Path(cli.text("env", "current", "--path").strip()))
    assert selected["LIBB_DIR"] and "UNRELATED_DIR" not in selected and "SITE_SETTING" not in selected
    assert "env use default" in cli.data("env", "drop", "core", code=2)["error"]["hint"]
    cli.text("env", "remove", "study")
    default = cmake.capture(Path(cli.text("env", "current", "--path").strip()))
    assert default["UNRELATED_DIR"] and "LIBB_DIR" not in default
    cli.text("env", "drop", "core")
    cli.text("env", "use", "script:site")
    assert cli.data("env", "show", "script:site")["environment"]["revision"] == original["revision"]
    assert cmake.capture(entry)["SITE_SETTING"] == "old"
    assert cli.data("env", "detach")["detached"]
    assert not cli.text("env", "current", "--path").strip()


def test_command_help_and_invalid_requests_do_not_change_the_profile(session):
    setting, cli = session
    before = tree(setting.profile.root)
    bad_index = setting.path / "bad.json"
    bad_index.write_text("{}")
    commands = ("add", "list", "search", "show", "metadata", "fetch", "install", "upgrade", "update",
                "current", "use", "remove", "repair", "detach", "drop")
    for command in commands:
        assert "Usage:" in cli.text("env", command, "--help")
    assert cli.text("env", "detach", "unexpected", code=2)
    for args in (("show", "missing", "--path"), ("current", "--path"), ("repair", "study", "--hook"),
                 ("use", "missing"), ("metadata", "missing"), ("remove", "default"), ("install", "./missing"),
                 ("drop", "missing"), ("upgrade", "missing"), ("update", "--source", bad_index.as_uri())):
        assert cli.data("env", *args, code=2)["error"]["message"]
    for args in (("list", "--available"), ("search", "study")):
        assert cli.data("--profile", "missing", "env", *args, code=2)["error"]["message"]
    assert tree(setting.profile.root) == before
