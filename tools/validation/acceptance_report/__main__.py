"""Build a full acceptance book from a source-backed Jarvis-HEP playlist."""

import argparse
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "playlist",
        type=Path,
        help="Directory containing jarvis.forge.yaml and completed runs",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="New output directory. Defaults to a timestamped sibling.",
    )
    parser.add_argument(
        "--templates",
        type=Path,
        help="Shared case library. Default: report-templates inside the playlist.",
    )
    args = parser.parse_args()
    shelf = args.playlist.resolve()
    if shelf.is_file():
        shelf = shelf.parent
    if not (shelf / "jarvis.forge.yaml").is_file():
        parser.error("Expected a Forge playlist")
    library = (args.templates or shelf / "report-templates").resolve()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    output = (args.out or (shelf.parent / (shelf.name + "-report-" + stamp))).absolute()
    if output.exists():
        parser.error("Choose a new directory to preserve previous reports")
    output.parent.mkdir(exist_ok=True, parents=True)
    here = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        dest = Path(tmp) / "book"
        (dest / "figures").mkdir(parents=True)
        for name in [
            "groups.txt",
            "collect.py",
            "case_templates.py",
            "plots.py",
            "prepare_frame.py",
            "compose.py",
            "render.py",
            "assemble.py",
        ]:
            shutil.copyfile(here / name, dest / name)
        shutil.copyfile(here / "scatter.yaml", dest / "figures/base.yaml")
        for script, params in [
            ("collect", [shelf]),
            ("plots", []),
            ("compose", [library]),
            ("render", []),
            ("assemble", []),
        ]:
            subprocess.run(
                [sys.executable, "-B", script + ".py", *params], cwd=dest, check=True
            )
        shutil.rmtree(dest / "segments")
        dest.rename(output)
    print(output / "Jarvis-HEP-Acceptance.pdf")


if __name__ == "__main__":
    main()
