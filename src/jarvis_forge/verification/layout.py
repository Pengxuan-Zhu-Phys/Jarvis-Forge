"""Short, allocated paths for local execution. Logical names stay in JSON."""

from pathlib import Path

from ..paths import sequence


def reserve(parent, action):
    parent = Path(parent).absolute()
    path = parent / sequence(parent, action)
    path.mkdir()
    return path


def attempt_name(index: int) -> str:
    return f"modules/{index:04d}-module/0001-attempt"


def attempt_path(first, attempt):
    return Path(first).with_name(f"{attempt:04d}-attempt")
