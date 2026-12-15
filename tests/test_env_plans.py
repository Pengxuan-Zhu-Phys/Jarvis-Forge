"""Plan environments without changing anything: choices, joined requests and refusals."""

import pytest

from env_fixtures import Setting, tree
from jarvis_forge import env_instances
from jarvis_forge.storage import ForgeError, read_json


@pytest.fixture
def setting(tmp_path, monkeypatch):
    return Setting(tmp_path, monkeypatch)


@pytest.fixture
def apps(setting):
    """base <- middle <- top, and other that also needs base."""
    soft = setting.software
    soft.publish(soft.card("base", packages=["liba"], parameters={"mode": "fast"}), soft.card("middle", requires={"base": ">=1"}),
                 soft.card("top", requires={"middle": ">=1"}), soft.card("other", requires={"base": ">=1"}))
    return soft


def actions(plan):
    return {row["name"]: row["action"] for row in plan["apps"]}


def test_a_preview_names_every_app_and_package_and_changes_nothing(setting, apps):
    folder = setting.recipe("demo", packages=["libb"], apps=["top"])
    before = tree(setting.profile.root, setting.home.root / "builds")
    result = setting.preview(folder)
    plan, = result["plans"]
    assert plan["action"] == "install" and actions(plan) == {"base": "install", "middle": "install", "top": "install"}
    assert [row["name"] for row in plan["apps"]] == ["base", "middle", "top"]
    assert {row["name"]: row["required_by"] for row in plan["apps"]} == {
        "base": ["middle"], "middle": ["top"], "top": ["demo"]}
    assert {row["request"]: row["required_by"] for row in plan["packages"]} == {"libb": ["demo"], "liba": ["base"]}
    assert {row["name"] for row in result["changes"]["install"]} == {"liba", "libb", "libc", "tool"} - {"tool"}
    assert {row["name"]: row["required_by"] for row in result["changes"]["install"]}["libc"] == ["demo", "demo → base"]
    assert result["committed"] == [] and not env_instances.names(setting.profile)
    assert tree(setting.profile.root, setting.home.root / "builds") == before


def test_an_installed_environment_shares_every_app_with_the_next_one(setting, apps):
    setting.install(setting.recipe("first", apps=["top"]))
    plan, = setting.preview(setting.recipe("second", apps=["other", "top"]))["plans"]
    assert actions(plan) == {"base": "reuse", "middle": "reuse", "top": "reuse", "other": "install"}


def refused(function, *args, **options):
    with pytest.raises(ForgeError) as caught:
        function(*args, **options)
    return caught.value


def test_two_environments_of_one_command_share_one_new_build(setting, apps):
    result = setting.preview(setting.recipe("first", apps=["middle"]), setting.recipe("second", apps=["other"]))
    first, second = result["plans"]
    assert actions(first) == {"base": "install", "middle": "install"}
    assert actions(second) == {"base": "reuse", "other": "install"}
    assert next(row for row in second["apps"] if row["name"] == "base")["reason"] == "Built for first."


def test_an_installed_version_wins_over_a_newer_recipe(setting, apps):
    setting.install(setting.recipe("first", apps=["base"]))
    apps.publish(apps.card("base", "2.0", packages=["liba"], parameters={"mode": "fast"}))
    plan, = setting.preview(setting.recipe("second", apps=["base"]))["plans"]
    assert [(row["version"], row["action"]) for row in plan["apps"]] == [("1.0", "reuse")]
    exact, = setting.preview(setting.recipe("third", apps=["base@2.0"]))["plans"]
    assert [(row["version"], row["action"]) for row in exact["apps"]] == [("2.0", "install")]


def test_a_parameter_selects_the_build_that_was_made_with_it(setting, apps):
    setting.install(setting.recipe("first", apps=["base"]))
    same, = setting.preview(setting.recipe("same", apps=[{"name": "base", "set": {"mode": "fast"}}]))["plans"]
    assert actions(same) == {"base": "reuse"}
    # One profile keeps one build per version, and a healthy environment uses this one.
    error = refused(setting.preview, setting.recipe("other-mode", apps=[{"name": "base", "set": {"mode": "slow"}}]))
    assert "first" in str(error) and "base 1.0" in str(error)
    unknown = refused(setting.preview, setting.recipe("unknown", apps=[{"name": "base", "set": {"color": "red"}}]))
    assert "base has no setting color. Available: mode." in str(unknown)


def test_versions_that_contradict_each_other_name_both_requests(setting, apps):
    apps.publish(apps.card("old-user", requires={"base": "<1"}))
    error = refused(setting.preview, setting.recipe("demo", apps=["old-user", "base@1.0"]))
    assert "old-user" in str(error) and "base" in str(error)
    assert all(row["path"][0] == "demo" for row in error.details["problems"])


def test_every_problem_of_every_recipe_is_reported_together(setting, apps):
    error = refused(setting.preview, setting.recipe("first", apps=["missing-app"]),
                    setting.recipe("second", apps=["base@9.9"]))
    assert "missing-app" in str(error) and "9.9" in str(error)
    assert {row["path"][0] for row in error.details["problems"]} == {"first", "second"}
    assert len(setting.refreshed) == 1  # One refresh serves the whole command.


def test_an_excluded_app_that_is_still_needed_is_an_error(setting, apps):
    error = refused(setting.preview, setting.recipe("demo", apps=["top"], exclude=["base"]))
    assert "base is excluded, but it is needed: demo → top → middle → base." in str(error)


def test_recipes_that_need_each_other_end_with_a_message(setting, apps):
    apps.publish(apps.card("left", requires={"other": ">=1"}))
    apps.publish(apps.card("other", requires={"left": ">=1"}))
    error = refused(setting.preview, setting.recipe("demo", apps=["left"]))
    assert "need each other" in str(error)


def test_a_package_only_recipe_is_a_set_and_takes_no_version(setting, apps):
    apps.publish(apps.bundle("tools", ["tool", "libb"]))
    result = setting.preview(setting.recipe("demo", apps=["tools"]))
    plan, = result["plans"]
    assert actions(plan) == {"tools": "install"}
    assert {row["request"]: row["required_by"] for row in plan["packages"]} == {"tool": ["tools"], "libb": ["tools"]}
    error = refused(setting.preview, setting.recipe("versioned", apps=["tools@1.0"]))
    assert "has no version of its own" in str(error)


def test_packages_that_the_default_environment_has_are_not_planned_again(setting, apps):
    setting.store.transact(setting.profile, "install", ["liba"])
    result = setting.preview(setting.recipe("demo", packages=["liba", "libb"]))
    plan, = result["plans"]
    assert {row["request"]: row["action"] for row in plan["packages"]} == {"liba": "reuse", "libb": "install"}
    assert [row["name"] for row in result["changes"]["install"]] == ["libb"]


def test_the_same_recipe_again_is_ready_and_asks_no_backend(setting, apps):
    folder = setting.recipe("demo", packages=["libb"], apps=["base"])
    setting.install(folder)
    setting.store.calls.clear()
    plan, = setting.install(folder)["plans"]
    assert plan["action"] == "reuse" and setting.store.calls == []
    (folder / "env.yaml").write_text("# a note\n" + (folder / "env.yaml").read_text())
    plan, = setting.preview(folder)["plans"]
    assert plan["action"] == "refresh" and plan["reason"] == "Only the text of the recipe changed."


def test_a_lost_version_is_never_replaced_without_a_decision(setting, apps):
    """The same request keeps its version; another one needs a changed recipe or an upgrade."""
    import shutil

    folder = setting.recipe("demo", apps=["base"])
    setting.install(folder)
    record = read_json(setting.profile.root / "envs/demo/metadata.json")
    shutil.rmtree(setting.profile.root / "src/base-1.0")
    receipt, = record["resolved"]["apps"]
    from jarvis_forge.app_dependencies import receipt_path
    receipt_path(setting.home, receipt["artifact_id"]).unlink()
    apps.publish(apps.card("base", "2.0", packages=["liba"], parameters={"mode": "fast"}))
    error = refused(setting.preview, folder)
    assert "was installed with base 1.0, which is gone. base 2.0 is available." in str(error)


def test_apps_from_a_directory_of_the_user_stay_out_of_environments(setting, apps):
    from jarvis_forge import build_apps

    workspace = build_apps.fetch(setting.home, "base", setting.path / "mine", scope=setting.profile)
    build_apps.install(setting.home, str(workspace), scope=setting.profile, confirm=lambda plan: None)
    error = refused(setting.preview, setting.recipe("demo", apps=["base"]))
    assert "registered from your directory" in str(error)


def test_an_unsupported_profile_is_refused_before_any_plan(setting, apps):
    folder = setting.recipe("mac", profiles=["macos"], apps=["base"])
    error = refused(setting.preview, folder)
    assert "supports profiles macos" in str(error) and setting.store.calls == []
