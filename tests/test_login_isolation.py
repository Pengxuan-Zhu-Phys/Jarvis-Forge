"""No test may reach the login files of the person who runs it."""

import os
from pathlib import Path
import pwd

import pytest

from jarvis_forge import shell_hook


@pytest.mark.parametrize("shell", ["zsh", "bash"])
def test_login_files_belong_to_the_test(tmp_path, monkeypatch, shell):
    monkeypatch.setenv("SHELL", "/bin/" + shell)
    real = Path(pwd.getpwuid(os.getuid()).pw_dir)
    files = [path for path, _ in shell_hook.startup_files()]
    assert files and all(path.is_relative_to(tmp_path) for path in files)
    assert not any(path.parent == real for path in files)
