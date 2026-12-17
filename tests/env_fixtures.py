"""Local stand-ins for environment tests: small real builds, a recipe catalog and env.yaml files.

No network, package manager or user shell takes part.
"""

import hashlib
import json
from pathlib import Path

import yaml

from jarvis_forge import build_catalog, env_transactions, release_catalog, spack_backend
from jarvis_forge.storage import ForgeHome
from profile_fixtures import NativeStore, project_profile

LIBRARIES = {
    "liba": ("1.0", {"libc": ["build", "link"], "tool": ["build"]}),
    "libb": ("1.0", {"libc": ["link"]}),
    "libc": ("1.0", {}),
    "tool": ("1.0", {}),
    "unrelated": ("1.0", {}),
}


class Software:
    """Publish small CMake projects as catalog recipes; every build is real and installs one header."""

    def __init__(self, home, directory):
        self.home, self.directory, self.rows = home, directory, {}
        directory.mkdir()

    def card(self, name, version="1.0", *, requires=None, packages=(), parameters=None, check=None, content="one", **extra):
        """Describe an app. `requires` maps apps to version ranges; `check` is a shell test after the build."""
        source = self.directory / f"{name}-{version}-src"
        source.mkdir(exist_ok=True)
        (source / f"{name}.txt").write_text(content)
        (source / "CMakeLists.txt").write_text(
            f"cmake_minimum_required(VERSION 3.20)\nproject({name} LANGUAGES NONE)\n"
            f"install(FILES {name}.txt DESTINATION share)\n")
        depends = [f"requires.{alias}" for alias in requires or {}] + (["packages"] if packages else [])
        build = {"id": "project", "uses": "cmake.project", "with": {
            "source": "${sources.project}",
            "cache": {"SETTING_" + key: {"type": "STRING", "value": "${parameters." + key + "}"} for key in parameters or {}},
            "export": {"package": name.title(), "version": version, "cmake_dir": "share"}}}
        if depends:
            build["with"]["dependencies"] = depends
        if packages:
            build["needs"] = ["packages"]
        steps = [{"id": "packages", "uses": "apt.install", "with": {"specs": list(packages)}}] if packages else []
        steps.append(build)
        last = "project"
        if check:
            steps.append({"id": "check", "uses": "command", "needs": ["project"],
                          "with": {"argv": ["/bin/sh", "-c", check], "dependencies": ["project"]}})
            last = "check"
        return {"schema_version": 1, "kind": "build", "id": name, "parameters": parameters or {},
                "sources": {"project": {"path": str(source)}},
                **({"requires": {alias: {"build": alias, "output": "installation", "version": wanted}
                                 for alias, wanted in requires.items()}} if requires else {}),
                "steps": steps, "outputs": {"installation": {"step": "project", "publish_after": [last]}}, **extra}

    def bundle(self, name, packages, check="true"):
        """A recipe that only installs packages and checks them, as a set of tools does."""
        return {"schema_version": 1, "kind": "build", "id": name, "steps": [
            {"id": "packages", "uses": "apt.install", "with": {"specs": list(packages)}},
            {"id": "check", "uses": "command", "needs": ["packages"],
             "with": {"argv": ["/bin/sh", "-c", check], "dependencies": ["packages"]}}]}

    def publish(self, *cards):
        """Add or replace recipes and refresh the local catalog, as `jforge build update` does."""
        for card in cards:
            text = yaml.safe_dump(card, sort_keys=False).encode()
            sha256 = hashlib.sha256(text).hexdigest()
            file = self.directory / f"{card['id']}-{sha256[:8]}.yaml"
            file.write_bytes(text)
            self.rows[card["id"]] = {"id": card["id"], "revision": sha256[:8], "url": file.as_uri(), "sha256": sha256}
        index = self.directory / "builds.json"
        index.write_text(json.dumps({"schema_version": 1, "revision": str(len(self.rows)), "requires_forge": ">=1.2",
                                     "builds": list(self.rows.values())}))
        build_catalog.update(self.home, index.as_uri())


class Setting:
    """One Forge home with a profile, a package store and local recipes."""

    def __init__(self, tmp_path, monkeypatch, libraries=LIBRARIES):
        self.path = tmp_path
        self.home = ForgeHome(tmp_path / "forge")
        self.profile = project_profile(self.home)
        self.store = NativeStore(libraries)
        monkeypatch.setattr(spack_backend, "transact", self.store.transact)
        # An unknown app refreshes the catalog; here that reads the local index again.
        self.refreshed = []
        monkeypatch.setattr(build_catalog, "update", lambda home, *url, update=build_catalog.update:
                            self.refreshed.append(url) if not url else update(home, *url))
        self.software = Software(self.home, tmp_path / "software")

        def local_only(url, *args, fetch=release_catalog.fetch, **options):
            assert str(url).startswith("file:"), f"A test may not download {url}."
            return fetch(url, *args, **options)

        monkeypatch.setattr(release_catalog, "fetch", local_only)

    def recipe(self, name, **content):
        """Write projects/NAME/env.yaml and return its directory."""
        folder = self.path / "projects" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "env.yaml").write_text(yaml.safe_dump(
            {"kind": "environment", "name": name, "profiles": ["ubuntu24"], **content}, sort_keys=False))
        return folder

    def install(self, *references, **options):
        return env_transactions.install(self.home, self.profile, [str(item) for item in references],
                                        **{"confirm": lambda plan: None, **options})

    def preview(self, *references):
        return env_transactions.install(self.home, self.profile, [str(item) for item in references], dry_run=True)


def tree(*roots):
    """Every file below some directories with its content, so a preview can be compared with itself."""
    found = {}
    for root in roots:
        for path in sorted(Path(root).rglob("*")):
            if path.is_symlink():
                found[str(path)] = "-> " + str(path.readlink())
            elif path.is_file():
                found[str(path)] = path.read_bytes()
    return found
