"""Terminal display driven by CMake's Make and Ninja build counters."""

from contextlib import contextmanager
import os
import re

from rich.progress import BarColumn, Progress, TaskProgressColumn, TextColumn, TimeElapsedColumn


_COUNTER = re.compile(rb"^\s*\[\s*(\d{1,9})\s*(?:%|/\s*(\d{1,9}))\s*\]")
_ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]")


class BuildCounters:
    """Read only line prefixes. Pipe reads can split counters or combine many lines."""

    def __init__(self, update):
        self.update = update
        self.prefix = {}
        self.percent = -1

    def output(self, stream, data):
        lines = re.split(rb"[\r\n]+", data)
        lines[0] = self.prefix.get(stream, b"") + lines[0]
        self.prefix[stream] = lines[-1][:256]
        for line in lines:
            match = _COUNTER.match(_ANSI.sub(b"", line[:256]))
            if not match:
                continue
            done, total = int(match[1]), int(match[2] or 100)
            # A final link may still fail after the generator has printed 100%.
            if 0 <= done < total:
                percent = 100 * done // total
                if percent > self.percent:
                    self.percent = percent
                    self.update(percent)


@contextmanager
def build_bar(enabled, *, console=None):
    """Keep the ordinary phase line for pipes, JSON, verbose and plain terminals."""
    if not enabled or os.environ.get("NO_COLOR"):
        yield None
        return
    if console is None:
        from .cli import _console
        console = _console(stderr=True)
    if not console.is_terminal or console.is_dumb_terminal:
        yield None
        return

    with Progress(
        TextColumn("{task.description}", markup=False), BarColumn(bar_width=None),
        TaskProgressColumn(), TimeElapsedColumn(), console=console,
        redirect_stdout=False, redirect_stderr=False,
    ) as progress:
        task = progress.add_task("  CMake build", total=None)
        try:
            yield BuildCounters(lambda percent: progress.update(task, total=100, completed=percent))
        except BaseException:
            progress.update(task, description="  CMake build · stopped")
            raise
        else:
            progress.update(task, total=100, completed=100)
