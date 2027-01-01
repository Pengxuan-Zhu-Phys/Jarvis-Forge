"""A volume without free space, for tests of rollbacks."""

import builtins
import errno
import io
import os
from pathlib import Path

import pytest


class Disk:
    """While it is full it refuses new data, new names and renames, as APFS does. Deletions work."""

    def __init__(self, root):
        self.root, self.full, self.kept = root, False, []

    def fill(self, *, for_good=False):
        """The space that Forge kept becomes free with its file, unless another program takes that too."""
        self.kept = [] if for_good else list(self.root.rglob("reserve"))
        self.full = True

    def free(self):
        self.full = False

    def check(self, path):
        if (self.full and isinstance(path, (str, Path)) and Path(path).is_relative_to(self.root)
                and (not self.kept or any(file.exists() for file in self.kept))):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(path))


@pytest.fixture
def disk(tmp_path, monkeypatch):
    volume = Disk(tmp_path)

    def guard(module, name, writes):
        original = getattr(module, name)

        def call(path, *args, **options):
            if writes(path, *args, **options):
                volume.check(path)
            return original(path, *args, **options)
        monkeypatch.setattr(module, name, call)

    def absent(path, *_, **__):  # An existing directory, lock or log needs no space.
        return not os.path.exists(path)

    def opens(path, mode="r", *_, **__):
        return "w" in mode or "r" not in mode and absent(path)

    guard(os, "open", lambda path, flags, *_, **__: flags & os.O_TRUNC or flags & os.O_CREAT and absent(path))
    for module in (io, builtins, Path):  # Python 3.10 binds the functions of os and io inside Path.
        guard(module, "open", opens)
    for module in (os, Path):
        guard(module, "mkdir", absent)
        for name in ("rename", "replace"):
            guard(module, name, lambda *_, **__: True)
    return volume
