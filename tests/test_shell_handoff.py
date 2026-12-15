"""The command owns shell changes; the hook only replays successful handoffs."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from jarvis_forge import shell_handoff
from jarvis_forge.cli import main
from jarvis_forge.environment_registry import add
from jarvis_forge.storage import ForgeHome


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_real_cli_switch_and_detach_use_fd_handoff_and_preserve_python(tmp_path, monkeypatch, capsys, shell):
    if not shutil.which(shell):
        pytest.skip("shell is not installed")
    home = ForgeHome(tmp_path / "forge")
    home.initialize()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "preferences"))
    script = tmp_path / "user's environment.sh"
    script.write_text("export FIXTURE_HANDOFF=enabled\n")
    add(home, "example", script)
    assert main(["--home", str(home.root), "shell-init"]) == 0
    hook = capsys.readouterr().out
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / "jforge"
    launcher.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -m jarvis_forge \"$@\"\n")
    launcher.chmod(0o700)
    options = ["--noprofile", "--norc"] if shell == "bash" else ["-f"]
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src"), "TMPDIR": str(tmp_path)}
    code = r'''
export PATH="$1:$PATH"
eval "$3"
before=$(command -v python3)
jforge env use example --home "$2"
printf 'switch %s\n' "${FIXTURE_HANDOFF-unset}"
jforge --home="$2" env detach
printf 'detach %s\n' "${FIXTURE_HANDOFF-unset}"
test "$before" = "$(command -v python3)" || exit 31
jforge --home "$2" --json env use example
printf 'json %s\n' "${FIXTURE_HANDOFF-unset}"
'''
    result = subprocess.run([shell, *options, "-ic", code, "test", str(bin_dir), str(home.root), hook],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert "switch enabled\n" in result.stdout and "detach unset\n" in result.stdout
    assert result.stdout.endswith("json unset\n")
    start = result.stdout.index('{\n  "ok"')
    payload = json.loads(result.stdout[start:result.stdout.rindex("\njson unset")])
    assert payload["ok"] and payload["selected"] == "example"
    assert not list(tmp_path.glob("jforge-shell.*"))


@pytest.mark.parametrize("mode", ["json", "dry-run", "read", "targeted-repair", "app-list"])
def test_non_mutating_result_never_resolves_home_or_hands_off(monkeypatch, mode):
    monkeypatch.setenv("_JFORGE_SHELL_HANDOFF", "1")
    class Settings:
        as_json = mode == "json"
        @property
        def home(self):
            pytest.fail("a read/preview resolved the Forge home for shell activation")
    ctx = SimpleNamespace(obj=Settings(), params={"dry_run": mode == "dry-run",
                          "shell": "/external/activate.sh" if mode == "targeted-repair" else None})
    command = {"read": "version", "targeted-repair": "env repair", "app-list": "apt profile apps"}.get(mode, "env detach")
    shell_handoff.for_result(ctx, command, {})


def test_create_hands_off_only_when_it_selects(monkeypatch):
    monkeypatch.setenv("_JFORGE_SHELL_HANDOFF", "1")
    sent = []
    monkeypatch.setattr(shell_handoff, "send", lambda action, argument="": sent.append((action, argument)) or True)
    ctx = SimpleNamespace(
        obj=SimpleNamespace(as_json=False, profile_name=None, user_home=None, home=None),
        params={},
    )
    shell_handoff.for_result(ctx, "profile create", {"selected": True, "activation": "/profiles/ubuntu24/activate.sh"})
    assert sent == [("source", "/profiles/ubuntu24/activate.sh")]
    sent.clear()
    shell_handoff.for_result(ctx, "profile create", {"selected": False, "activation": "/profiles/ubuntu26/activate.sh"})
    assert sent == []
    ctx.obj.profile_name = "ubuntu26"
    monkeypatch.setenv("JFORGE_PROFILE_INSTANCE", "ubuntu24")
    shell_handoff.for_result(ctx, "profile create", {"selected": True, "activation": "/profiles/ubuntu24/activate.sh"})
    assert sent == []


def test_hook_has_no_argument_interpretation():
    # Replay language is separate from the native command argv. A new command
    # needs no corresponding shell branch or package-name special case.
    assert 'for _jf_arg in "$@"' not in shell_handoff.HOOK
    assert "--dry-run" not in shell_handoff.HOOK and "--json" not in shell_handoff.HOOK
    assert "build:run" not in shell_handoff.HOOK and "apt install" not in shell_handoff.HOOK


def _older_quote_reuse(path):
    """f-string fields that hold an enclosing quote or a backslash: Python < 3.12 rejects both."""
    import io
    import tokenize

    if not hasattr(tokenize, "FSTRING_START"):
        return []  # An older interpreter already compiled the module to import it.
    found, stack = [], []
    for token in tokenize.generate_tokens(io.StringIO(path.read_text(encoding="utf-8")).readline):
        # Literal parts and the closing quote belong to the innermost f-string; the rest sits in its fields.
        literal = token.type in {tokenize.FSTRING_MIDDLE, tokenize.FSTRING_END}
        enclosing = stack[:-1] if literal else stack
        if any(quote in token.string for quote in enclosing) or (enclosing and not literal and "\\" in token.string):
            found.append(f"{path}:{token.start[0]}")
        if token.type == tokenize.FSTRING_START:
            stack.append(token.string.lstrip("rRfFbBuU"))
        elif token.type == tokenize.FSTRING_END:
            stack.pop()
    return found


def test_sources_parse_on_every_supported_python():
    root = Path(__file__).resolve().parents[1] / "src/jarvis_forge"
    files = sorted(root.rglob("*.py"))
    assert [hit for path in files for hit in _older_quote_reuse(path)] == []
    # Compile with each older interpreter on this host. The scan above covers the rest.
    script = ("import sys\nfrom pathlib import Path\n"
              "for p in sorted(Path(sys.argv[1]).rglob('*.py')):\n"
              "    compile(p.read_bytes(), str(p), 'exec')\n")
    for name in ("python3.10", "python3.11"):
        if interpreter := shutil.which(name):
            result = subprocess.run([interpreter, "-B", "-c", script, str(root)], capture_output=True, text=True)
            assert result.returncode == 0, (name, result.stderr)


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_generated_path_edits_keep_one_argument_per_value(tmp_path, shell):
    from jarvis_forge.shell_activation import modification_script

    if not shutil.which(shell):
        pytest.skip(f"{shell} is not installed")
    rows = [
        {"type": "RemovePath", "name": "DEMO_PATH", "value": "/opt/with space"},
        {"type": "RemovePath", "name": "DEMO_PATH", "value": "/opt/it's"},
        {"type": "PruneDuplicatePaths", "name": "DEMO_PATH"},
        {"type": "DeprioritizeSystemPaths", "name": "DEMO_PATH"},
        {"type": "RemovePath", "name": "DEMO_EMPTY", "value": ""},
        {"type": "PruneDuplicatePaths", "name": "DEMO_EMPTY"},
    ]
    script = tmp_path / "edit.sh"
    script.write_text(modification_script(rows), encoding="utf-8")
    start = "/usr/bin:/a b:/opt/with space:/a b:/opt/it's:/c"
    command = (f"DEMO_PATH={shlex.quote(start)}; DEMO_EMPTY=':x::x'; . {shlex.quote(str(script))}; "
               "printf '%s\\n%s\\n' \"$DEMO_PATH\" \"$DEMO_EMPTY\"; "
               "typeset -f _jforge_path_edit >/dev/null 2>&1 && echo leaked || true")
    result = subprocess.run([shell, "-c", command], capture_output=True, text=True, env={"PATH": os.environ["PATH"]})
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["/a b:/c:/usr/bin", "x"]
