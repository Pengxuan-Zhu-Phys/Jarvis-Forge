"""One CLI installation log and the terminal-only summary of its work."""

import io
from pathlib import Path
import shlex
import sys
from types import SimpleNamespace

import pytest
from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

from jarvis_forge import homebrew_backend, install_log
from jarvis_forge.cli import Settings
from jarvis_forge.cmake_progress import BuildCounters, build_bar
from jarvis_forge.package_operations import run_command
from jarvis_forge.presentation import package_list, render


@pytest.mark.parametrize("command", ["env install", "apt install", "build install"])
@pytest.mark.parametrize("width", [32, 80, 120])
@pytest.mark.parametrize("verbose", [False, True])
def test_long_dependency_plans_show_every_package(command, width, verbose):
    packages = [{"name": f"lib-{i}", "version": "1.0"} for i in range(125)]
    changes = {"install": packages, "remove": [{"name": "obsolete", "version": "1"}]}
    values = {"dry_run": True, "changes": changes}
    if command == "env install":
        requested = [{"request": row["name"]} for row in packages[:35]]
        values.update(profile="ubuntu24", pending_recovery=[], skipped=[], plans=[{
            "name": "example", "action": "install", "apps": [], "released": [], "packages": requested,
        }])
    elif command == "build install":
        values.update(plans=[{"changes": changes}])

    console = Console(width=width, color_system=None)
    with console.capture() as capture:
        render(console, command, values, verbose=verbose)
    summary = capture.get()
    assert "--verbose" not in summary and "obsolete" in summary
    before, table = summary.split("125 packages\n")
    rows = [line for line in table.splitlines() if "lib-" in line]
    separator = " " if command == "env install" else "@"
    assert " ".join(" ".join(rows).split()) == " ".join(f"· lib-{i}{separator}1.0" for i in range(125))
    assert all(cell_len(line) <= width for line in rows)
    assert len(rows) < 125
    if command == "env install":
        requests = before.split("35 packages\n")[1].split("Packages to change")[0]
        assert " ".join(requests.split()) == " ".join(f"· {row['request']}" for row in requested)


def test_package_grid_preserves_long_specs_and_display_width():
    console = Console(width=48, color_system=None)
    long = "compiler-wrapper@" + "1" * 55
    specs = ["工具", "two", "three", long, "a", "b", "c", "openblas+shared"]
    with console.capture() as capture:
        package_list(console, "Install: ", specs)
    rows = capture.get().splitlines()[1:]
    assert " ".join(" ".join(rows).split()) == " ".join(f"· {spec}" for spec in specs)
    assert rows[1].strip() == "· " + long
    assert cell_len(rows[0].split("two")[0]) == cell_len(rows[2].split("b")[0])
    assert all(cell_len(row) <= console.width for row in rows if long not in row)
    narrow = Console(width=12, color_system=None)
    with narrow.capture() as capture:
        package_list(narrow, "Install: ", specs)
    assert [row.strip() for row in capture.get().splitlines()[1:]] == ["· " + spec for spec in specs]


@pytest.mark.parametrize("names", [["node@24"], ["gsl 2.8", "node@24", "llvm 22.1.5", "openblas+shared"]])
def test_package_palette_and_plain_text(names):
    def display(no_color):
        console = Console(width=60, force_terminal=True, color_system="truecolor", no_color=no_color)
        with console.capture() as capture:
            package_list(console, "Install: ", names)
        return capture.get()

    color, plain = display(False), display(True)
    assert Text.from_ansi(color).plain == plain
    assert "\x1b" not in plain and plain.count("· ") == len(names)
    assert "· node@24" in plain
    assert "\x1b[38;2;47;127;216mnode\x1b[0m" in color
    assert "\x1b[1;38;2;246;211;63m24\x1b[0m" in color
    if len(names) > 1:
        assert "\x1b[38;2;47;127;216mopenblas+shared\x1b[0m" in color
        assert "\x1b[1;38;2;246;211;63m2.8\x1b[0m" in color


@pytest.mark.parametrize("backend", ["command", "brew"])
def test_live_log_is_visible_to_running_child(tmp_path, capsys, backend):
    ctx = SimpleNamespace(obj=Settings(str(tmp_path / "forge user's home"), False))
    script = tmp_path / "environment.sh"
    script.write_text("true\n")

    with install_log.recording(ctx, "env install"):
        path = Path(install_log.path())
        assert shlex.split(capsys.readouterr().err.partition("tail -f ")[2]) == [str(path)]
        assert "Starting jforge env install" in path.read_text()
        # The child exits successfully only if both streams reach disk *before* it returns.
        argv = [sys.executable, "-c", """
from pathlib import Path
import sys, time
print("normal-output", flush=True)
print("diagnostic-output", file=sys.stderr, flush=True)
for _ in range(300):
    text = Path(sys.argv[1]).read_text()
    if "normal-output" in text and "diagnostic-output" in text:
        break
    time.sleep(.01)
else:
    sys.exit(1)
""", str(path)]
        if backend == "brew":
            homebrew_backend._invoke(argv[0], argv[1:], logs=tmp_path, timeout=10)
        else:
            run_command(argv, tmp_path, script, tmp_path, "1", 10)
    assert install_log.path() is None
    assert "Completed jforge env install" in path.read_text()


def test_cmake_counters_follow_generator_output():
    updates = []
    counters = BuildCounters(updates.append)
    counters.output("stdout", b"[  9")
    counters.output("stderr", b"[ 1/0] invalid\nnoise [60%]\n")
    counters.output("stdout", b"%] Building\n\x1b[32m[ 23%]\x1b[0m Linking\r[1/")
    counters.output("stdout", b"2] Building\n[46%] late\n[100%] linking")
    counters.output("stderr", b"[3/4] Building\n[5/4] invalid\n[4/4] Linking\n")
    assert updates == [9, 23, 50, 75]


def test_cmake_bar_requires_a_terminal_and_success(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "dumb")
    with build_bar(True, console=Console(file=io.StringIO(), force_terminal=True)) as sink:
        assert sink is None
    monkeypatch.setenv("TERM", "xterm-256color")
    console = Console(file=io.StringIO(), force_terminal=True, width=80)
    with build_bar(False, console=console) as sink:
        assert sink is None
    with build_bar(True, console=Console(file=io.StringIO())) as sink:
        assert sink is None
    monkeypatch.setenv("NO_COLOR", "1")
    with build_bar(True, console=console) as sink:
        assert sink is None
    assert not console.file.getvalue()
    monkeypatch.delenv("NO_COLOR")
    with pytest.raises(RuntimeError), build_bar(True, console=console) as sink:
        sink.output("stdout", b"[ 30%] Building\n[100%] Linking\n")
        raise RuntimeError("link failed")
    screen = console.file.getvalue()
    assert "CMake build" in screen and "stopped" in screen and "30%" in screen and "100%" not in screen
    with build_bar(True, console=console) as sink:
        sink.output("stdout", b"no counters here\n")
        assert sink.percent == -1
    assert "100%" in console.file.getvalue()
