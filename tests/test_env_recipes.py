"""Parse environment recipes without running, downloading or writing anything."""

from pathlib import Path

import pytest

from jarvis_forge import env_recipes
from jarvis_forge.storage import ForgeError


CBS = """
schema_version: 1
kind: environment
name: cbs-analysis
description: ColliderBit standalone analysis with event generation
profiles: [ubuntu24, ubuntu26]
packages:
  - redis
  - tree
apps:
  - cbs
  - mg5-pythia8
variables:
  OMP_NUM_THREADS: 8
"""
GAMBIT = """
kind: environment
name: gambit-dev
profiles: [ubuntu24, ubuntu26]
apps: [gambit]
exclude: [rivet]
variables:
  OMP_NUM_THREADS: 8
"""
NODE = """
kind: environment
name: node-dev
profiles: [macos]
packages: ["node@24"]
"""
ROOT = """
kind: environment
name: root-study
profiles: [ubuntu24]
apps:
  - name: root
    version: "6.40.04"
    set:
      cxx_standard: 17
"""


def parse(text, **options):
    return env_recipes.parse(text, "env.yaml", **options)


def minimal(extra="", *, name="study", packages="[gsl]"):
    return f"kind: environment\nname: {name}\npackages: {packages}\n{extra}"


def problems(text, **options):
    with pytest.raises(ForgeError) as caught:
        parse(text, **options)
    return caught.value


def test_design_samples_become_one_normalized_request():
    recipe = parse(CBS)
    assert recipe.name == "cbs-analysis" and recipe.profiles == ("ubuntu24", "ubuntu26")
    assert recipe.packages == ("redis", "tree")
    assert recipe.apps == (
        {"name": "cbs", "version": None, "set": {}},
        {"name": "mg5-pythia8", "version": None, "set": {}},
    )
    assert recipe.variables == {"OMP_NUM_THREADS": "8"}
    assert parse(GAMBIT).exclude == ("rivet",)
    assert parse(NODE).packages == ("node@24",)
    assert parse(ROOT).apps == ({"name": "root", "version": "6.40.04", "set": {"cxx_standard": 17}},)


def test_comments_and_description_do_not_change_the_request():
    first = parse(CBS)
    second = parse(CBS.replace("ColliderBit standalone", "Other words for") + "# a note\n")
    assert first.digest != second.digest and first.identity == second.identity
    assert parse(CBS.replace("8\n", "16\n")).identity != first.identity
    assert parse(CBS.replace("- tree", "- tmux")).identity != first.identity


def test_short_and_long_app_forms_are_the_same_request():
    short = parse(minimal("apps: ['root@6.40.04']"))
    long = parse(minimal("apps: [{name: ROOT, version: '6.40.04'}]"))
    assert short.identity == long.identity


def test_equal_requests_do_not_depend_on_the_order_of_unordered_fields():
    one = parse(minimal("profiles: [ubuntu24, macos]\nvariables: {A: 1, B: 2}\nexclude: [x, y]"))
    two = parse(minimal("exclude: [y, x]\nvariables: {B: 2, A: 1}\nprofiles: [macos, ubuntu24]"))
    assert one.identity == two.identity


@pytest.mark.parametrize("version", ["2", "true", "'1'", "1.0"])
def test_unknown_schema_versions_stop(version):
    error = problems(minimal(f"schema_version: {version}"))
    assert error.details["problems"][0]["field"] == "schema_version"


@pytest.mark.parametrize(
    "name", ["default", "apt", "Study", "a--b", "-a", "a-", "../a", "a/b", "a.b", "1a", "x" * 65]
)
def test_invalid_or_reserved_names_stop(name):
    error = problems(minimal(name=f"'{name}'"))
    assert error.details["problems"][0]["field"] == "name"


def test_a_recipe_needs_something_to_provide():
    assert "at least one" in str(problems("kind: environment\nname: empty\n"))
    assert "at least one" in str(problems("kind: environment\nname: empty\nexclude: [rivet]\n"))
    assert parse("kind: environment\nname: vars\nvariables: {A: 1}\n").variables == {"A": "1"}


def test_the_generated_default_may_be_empty_but_no_recipe_can_take_its_name():
    recipe = env_recipes.default([], [])
    assert recipe.name == "default" and not recipe.packages and not recipe.apps
    assert env_recipes.parse(recipe.text, "default", builtin=True).identity == recipe.identity


@pytest.mark.parametrize(
    "text, field, words",
    [
        (minimal("extra: 1"), "extra", "Unknown field"),
        (minimal("apps: [{name: root, source: ./x}]"), "apps[0].source", "Unknown field"),
        (minimal("shell: run.sh"), "shell", "Unknown field"),
        (minimal(packages="gsl"), "packages", "list"),
        (minimal(packages="[gsl, 1]"), "packages[1]", "string"),
        (minimal(packages="[gsl, gsl]"), "packages[1]", "already"),
        (minimal("apps: [root, ROOT]"), "apps[1]", "already"),
        (minimal("apps: ['root@6.38.0', {name: root, version: '6.40.0'}]"), "apps[1]", "already"),
        (minimal("apps: ['root@latest']"), "apps[0]", "version"),
        (minimal("apps: ['root@']"), "apps[0]", "version"),
        (minimal("apps: ['root@>=6']"), "apps[0]", "version"),
        (minimal("apps: [{name: root, version: 6.40}]"), "apps[0].version", "Quote"),
        (minimal("apps: [{version: '6.40'}]"), "apps[0].name", "Required"),
        (minimal("apps: [./root]"), "apps[0]", "name"),
        (minimal("apps: ['root/../x']"), "apps[0]", "name"),
        (minimal("apps: [{name: root, set: {cxx_standard: [17]}}]"), "apps[0].set.cxx_standard", "value"),
        (minimal("apps: [root]\nexclude: [root]"), "exclude[0]", "apps"),
        (minimal("exclude: [rivet, rivet]"), "exclude[1]", "already"),
        (minimal("profiles: []"), "profiles", "at least one"),
        (minimal("profiles: [debian]"), "profiles[0]", "ubuntu24"),
        (minimal("description: |\n  two\n  lines\n"), "description", "one line"),
        (minimal("name: other"), "name", "twice"),
        (minimal("variables: {A: 1, A: 2}"), "variables.A", "twice"),
        (minimal("variables: {A: }"), "variables.A", "string or an integer"),
        (minimal("variables: {A: 1.5}"), "variables.A", "Quote"),
        (minimal("variables: {A: true}"), "variables.A", "Quote"),
        (minimal("variables: {A: 1:30}"), "variables.A", "Quote"),
        (minimal("variables: {A: 010}"), "variables.A", "Quote"),
        (minimal('variables: {A: "one\\ntwo"}'), "variables.A", "one line"),
        (minimal('variables: {A: "nul\\0"}'), "variables.A", "one line"),
        (minimal("variables: {'A B': 1}"), "variables.A B", "shell"),
        (minimal("variables: {'A=$(id)': 1}"), "variables.A=$(id)", "shell"),
        (minimal("base: &x {A: 1}\nvariables: {<<: *x}"), "variables", "merge"),
        (minimal("variables: !!python/dict {A: 1}"), "variables", "tag"),
        (minimal("apps: &x [*x]"), "apps[0]", "refers to itself"),
        ("- a\n- b\n", "", "mapping"),
        ("", "", "mapping"),
    ],
)
def test_errors_name_the_source_the_line_and_the_field(text, field, words):
    error = problems(text)
    found = next(row for row in error.details["problems"] if row["field"] == field)
    assert words in found["message"] and found["source"] == "env.yaml"
    assert "env.yaml" in str(error) and field in str(error)
    if field:
        assert found["line"] >= 1 and f"env.yaml:{found['line']}" in str(error)


def test_every_problem_is_reported_at_once():
    error = problems(minimal("profiles: [debian]\nvariables: {PATH: x}\nextra: 1"))
    assert {row["field"] for row in error.details["problems"]} == {"profiles[0]", "variables.PATH", "extra"}


@pytest.mark.parametrize(
    "name",
    ["HOME", "SHELL", "PWD", "PATH", "path", "fpath", "CMAKE_PREFIX_PATH", "PYTHONHOME", "PYTHONSTARTUP",
     "PYENV_VERSION", "VIRTUAL_ENV", "CONDA_PREFIX", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "CC", "CXX", "FC",
     "BASH_ENV", "ENV", "SHELLOPTS", "IFS", "JFORGE_HOME", "_JFORGE_ACTIVE", "SPACK_ROOT", "HOMEBREW_PREFIX",
     "ROOTSYS", "PROMPT_COMMAND", "PS1", "ZDOTDIR", "BASHOPTS", "status"],
)
def test_control_variables_are_refused(name):
    error = problems(minimal(f"variables: {{{name}: x}}"))
    assert error.details["problems"][0]["field"] == f"variables.{name}"


def test_variable_values_stay_literal():
    text = "a $HOME `id` $(id) ${X} 'q' \"d\" \\ *"
    recipe = parse(minimal("variables:\n  A: " + __import__("json").dumps(text)))
    assert recipe.variables == {"A": text}


def test_several_documents_and_foreign_encodings_stop():
    assert "one document" in str(problems(minimal() + "---\nkind: environment\n"))
    with pytest.raises(ForgeError, match="UTF-8"):
        env_recipes.parse(minimal().encode("utf-16"), "env.yaml")


def test_alias_expansion_and_input_size_are_limited():
    bomb = minimal("extra:\n" + "".join(
        f"  a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * 9) if i else 'x'}]\n" for i in range(9)))
    assert "too large" in str(problems(bomb))
    assert "too large" in str(problems(minimal("# " + "x" * env_recipes.MAXIMUM_SIZE)))


def test_a_plain_alias_is_only_a_shorthand():
    recipe = parse(minimal("apps: [{name: root, version: &v '6.40.0'}, {name: cbs, version: *v}]"))
    assert [row["version"] for row in recipe.apps] == ["6.40.0", "6.40.0"]


def test_official_recipes_must_list_their_profiles():
    error = problems(NODE.replace("profiles: [macos]\n", ""), official=True)
    assert error.details["problems"][0]["field"] == "profiles"


def test_package_rules_come_from_the_backend_of_the_profile():
    recipe = parse(minimal(packages="['boost@1.82:', 'hdf5~mpi', 'gsl>=2.7']"))
    assert env_recipes.packages(recipe, "spack") == {
        "boost@1.82:": "boost", "hdf5~mpi": "hdf5", "gsl>=2.7": "gsl"}
    assert env_recipes.packages(parse(NODE), "homebrew") == {"node@24": "node@24"}
    for text, backend, field in [
        ("['boost@1.82:']", "homebrew", "packages[0]"),
        ("[gsl, --all]", "spack", "packages[1]"),
        ("[python]", "spack", "packages[0]"),
        ("[python@3.13]", "homebrew", "packages[0]"),
        ("[gsl, 'gsl@2.8']", "spack", "packages[1]"),
    ]:
        with pytest.raises(ForgeError) as caught:
            env_recipes.packages(parse(minimal(packages=text)), backend)
        assert caught.value.details["problems"][0]["field"] == field


def test_a_reference_is_a_path_by_its_shape_only():
    assert not env_recipes.is_path("cbs-analysis") and not env_recipes.is_path("script:old")
    for reference in ("./cbs", "a/b", ".", "..", "~/x", "study.yaml", "study.YML", ".hidden", "/a"):
        assert env_recipes.is_path(reference)


def test_a_directory_reference_reads_only_its_own_env_yaml(tmp_path, monkeypatch):
    (tmp_path / "env.yaml").write_text(CBS)
    recipe = env_recipes.load(str(tmp_path))
    assert recipe.origin == str(tmp_path / "env.yaml") and recipe.name == "cbs-analysis"
    with pytest.raises(ForgeError, match="env.yaml"):
        env_recipes.load(str(tmp_path / "missing"))
    (tmp_path / "empty").mkdir()
    with pytest.raises(ForgeError, match="env.yaml"):
        env_recipes.load(str(tmp_path / "empty"))


def test_parsing_has_no_side_effects(tmp_path, monkeypatch):
    import socket
    import subprocess

    def refuse(*args, **kwargs):
        pytest.fail("Parsing must not run a command or open a connection.")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.chdir(tmp_path)
    before = sorted(tmp_path.rglob("*"))
    recipe = parse(CBS)
    env_recipes.packages(recipe, "spack")
    assert sorted(tmp_path.rglob("*")) == before
    assert Path.cwd() == tmp_path
