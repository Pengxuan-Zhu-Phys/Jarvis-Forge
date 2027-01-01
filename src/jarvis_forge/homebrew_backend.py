"""Use the user's Homebrew installation for audited native formulae."""

from contextlib import contextmanager
from contextvars import ContextVar
import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

from packaging.version import InvalidVersion, Version

from . import process_groups
from . import cmake, install_log
from .package_lifecycle import _discard, _remove, release_space, reserve_space
from .package_operations import _inside, locked, operation, stream_output
from .shell_activation import activation
from .paths import object_path
from .storage import ForgeError, digest, new_id, read_json, write_json, write_text


FORMULA = re.compile(r"[a-z0-9][a-z0-9+._-]*(?:@[0-9][a-z0-9.+_-]*)?")
PYTHON = re.compile(r"(?:python|cpython|pypy|micropython)(?:$|[@0-9-])")
PYTHON_TOOLS = {
    "pyenv",
    "pyenv-virtualenv",
    "pip",
    "pipx",
    "pipenv",
    "uv",
    "virtualenv",
    "conda",
    "miniconda",
    "anaconda",
    "miniforge",
    "mamba",
    "micromamba",
}
BREW_ENV = {
    "HOMEBREW_NO_AUTO_UPDATE": "1",
    "HOMEBREW_NO_INSTALL_UPGRADE": "1",
    "HOMEBREW_NO_INSTALL_CLEANUP": "1",
    "HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK": "1",
    "HOMEBREW_NO_SUDO": "1",
    "HOMEBREW_NO_ANALYTICS": "1",
    "NONINTERACTIVE": "1",
    "HOMEBREW_NO_ASK": "1",
}
# A Homebrew that outlives a killed Forge keeps the prefix lock until it stops writing.
_LOCK_FILES = ContextVar("forge_homebrew_lock_files", default=())


class UnusableKeg(ForgeError):
    """A root or its installed dependencies cannot be activated."""


class RepairableKeg(UnusableKeg):
    """A native installation, rather than Python policy, needs repair."""

    def __init__(self, formula, message):
        super().__init__(message, code=1, hint=f"Repeat jforge apt install {formula} to repair the native installation.")
        self.formula = formula


def _version_at_least(actual, required):
    """Compare numeric Brew releases/revisions; fail closed for opaque versions."""
    numeric = r"([0-9]+(?:[.-][0-9]+)*)(?:_([0-9]+))?"
    left, right = re.fullmatch(numeric, actual), re.fullmatch(numeric, required)
    if left and right:
        a = tuple(map(int, re.split(r"[.-]", left[1])))
        b = tuple(map(int, re.split(r"[.-]", right[1])))
        width = max(len(a), len(b))
        return (a + (0,) * (width - len(a)), int(left[2] or 0)) >= (
            b + (0,) * (width - len(b)), int(right[2] or 0)
        )
    try:
        return Version(actual.replace("_", ".post")) >= Version(required.replace("_", ".post"))
    except InvalidVersion:
        return actual == required


def _opt_keg(config, name):
    link = Path(config["prefix"]) / "opt" / name
    try:
        target = link.resolve(strict=True)
    except (OSError, RuntimeError):
        raise RepairableKeg(name, f"Homebrew opt link is missing or invalid: {link}") from None
    if not link.is_symlink() or target.parent != Path(config["cellar"]) / name:
        raise RepairableKeg(name, f"Homebrew opt link points outside the formula's Cellar: {link} -> {target}")
    return target


def configured(home):
    return (home.root / "homebrew.json").is_file()


def _darwin():
    if sys.platform != "darwin":
        raise ForgeError("Forge Homebrew profiles require macOS.")


@process_groups.signals()
def _invoke(brew, args, *, timeout=60, logs=None, jobs=None, forbidden=(), clean_loader=False, label="Homebrew"):
    process_groups.check()

    argv = [str(brew), *args]
    command = args[0] if args else Path(brew).name
    env = {**os.environ, **BREW_ENV}
    if clean_loader:
        env = {key: value for key, value in env.items()
               if not key.startswith("DYLD_") and key not in {"LD_PRELOAD", "LD_LIBRARY_PATH"}}
    if forbidden:
        blocked = set(env.get("HOMEBREW_FORBIDDEN_FORMULAE", "").split()) | set(forbidden)
        env["HOMEBREW_FORBIDDEN_FORMULAE"] = " ".join(sorted(blocked))
    if jobs is not None:
        env["HOMEBREW_MAKE_JOBS"] = str(jobs)
    if logs:
        write_json(logs / "brew-command.json", {"argv": argv})
    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            pass_fds=_LOCK_FILES.get(),
            start_new_session=True,
        )
    except OSError as exc:
        raise ForgeError(
            f"Cannot run the {label} launcher {brew}: {exc}", code=1
        ) from exc
    with process:
        chunks = {"stdout": bytearray(), "stderr": bytearray()}
        try:
            live = bool(logs and install_log.path())
            if live:
                install_log.note(f"{label} {command}")
            for stream, data in stream_output(process, time.monotonic(), timeout, log_output=live):
                chunks[stream].extend(data)
            out, err = chunks["stdout"], chunks["stderr"]
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            process_groups.stop(process)
            out, err = process.communicate()
            if logs:
                (logs / "brew.stdout.log").write_bytes(chunks["stdout"] + out)
                (logs / "brew.stderr.log").write_bytes(chunks["stderr"] + err)
            if isinstance(exc, KeyboardInterrupt):
                raise
            raise ForgeError(
                f"{label} {command} timed out after {timeout:g} seconds.", code=1
            ) from exc
        except BaseException:
            process_groups.stop(process)
            raise
    if logs:
        (logs / "brew.stdout.log").write_bytes(out)
        (logs / "brew.stderr.log").write_bytes(err)
    if process.returncode:
        detail = (
            err.decode(errors="replace").strip() or out.decode(errors="replace").strip()
        )
        raise ForgeError(
            f"{label} {command} failed (exit {process.returncode})."
            + (f"\n{detail}" if detail else ""),
            code=1,
        )
    return out.decode("utf-8")


def _brew_path(brew, option):
    value = Path(_invoke(brew, [option]).strip())
    if not value.is_absolute():
        raise ForgeError(f"Homebrew {option} did not return an absolute path.")
    return str(value.resolve())


def find_brew():
    brew = shutil.which("brew")
    if brew:
        return brew
    prefix = "/opt/homebrew" if os.uname().machine == "arm64" else "/usr/local"
    path = Path(prefix) / "bin/brew"
    return str(path) if path.is_file() and os.access(path, os.X_OK) else None


def discover():
    _darwin()
    brew = find_brew()
    if not brew:
        raise ForgeError(
            "Homebrew was not found on PATH.",
            hint="Make the existing brew executable available in your shell.",
        )
    # Preserve the invoked launcher path. Its target may change with a Brew update.
    brew = str(Path(brew).absolute())
    prefix = _brew_path(brew, "--prefix")
    cellar = _brew_path(brew, "--cellar")
    if not Path(prefix).is_dir() or not Path(cellar).is_relative_to(Path(prefix)):
        raise ForgeError(f"Unsupported Homebrew prefix or Cellar: {prefix}, {cellar}")
    return {"schema_version": 1, "brew": brew, "prefix": prefix, "cellar": cellar}


def settings(home, *, allow_unregistered=False):
    _darwin()
    path = _inside(home, home.root / "homebrew.json")
    if not path.is_file():
        if allow_unregistered:
            return discover()
        raise ForgeError(
            "The Homebrew profile is pending.",
            hint="Make Homebrew available, then run jforge init.",
        )
    data = read_json(path)
    if data.get("schema_version") != 1 or not all(
        isinstance(data.get(key), str) and Path(data[key]).is_absolute()
        for key in ("brew", "prefix", "cellar")
    ):
        raise ForgeError(f"Invalid Homebrew profile: {path}")
    if (
        _brew_path(data["brew"], "--prefix") != data["prefix"]
        or _brew_path(data["brew"], "--cellar") != data["cellar"]
    ):
        raise ForgeError(f"The Homebrew prefix or Cellar has changed for {home.root}.")
    return data


def current(home):
    path = _inside(home, home.root / "packages.json")
    state = read_json(path).get("homebrew") if path.is_file() else None
    if (
        not isinstance(state, dict)
        or not isinstance(state.get("roots"), list)
        or not isinstance(state.get("packages"), list)
        or not isinstance(state.get("activation"), str)
    ):
        raise ForgeError(
            f"No Homebrew environment has been published: {home.root}",
            hint="jforge init",
        )
    return state


def name_of(value):
    value = value.removeprefix("homebrew/core/")
    return value


def _formula(value):
    name = name_of(value)
    if not FORMULA.fullmatch(name):
        raise ForgeError(f"Expected an official Homebrew formula name: {value!r}")
    return name


def _forbid_python(name, root):
    if PYTHON.match(name) or name in PYTHON_TOOLS:
        raise UnusableKeg(
            f"Homebrew formula {root!r} requires {name!r}. Python belongs to pyenv.",
            hint="Choose native dependencies that work with your pyenv Python.",
        )


def _info(config, args):
    try:
        raw = _invoke(config["brew"], ["info", "--json=v2", *args])
    except ForgeError as exc:
        if re.search(
            r"No (?:available formula|formulae?|similarly named formulae)|Unknown formula",
            str(exc),
            re.IGNORECASE,
        ):
            raise ForgeError(
                str(exc), code=exc.code, hint="jforge apt search <term>"
            ) from exc
        raise
    try:
        document = json.loads(raw)
        rows = document["formulae"]
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("name"), str)
            for row in rows
        ):
            raise ValueError("invalid formula records")
    except (TypeError, KeyError, ValueError) as exc:
        raise ForgeError("Homebrew returned invalid formula metadata.", code=1) from exc
    return rows


def _installed(config):
    return _info(config, ["--installed"])


def _keg(config, formula, installed):
    version = installed.get("version")
    if (
        not isinstance(version, str)
        or not version
        or Path(version).name != version
        or version in {".", ".."}
    ):
        raise ForgeError(
            f"Invalid Homebrew installation version for {formula['name']}."
        )
    name = _formula(formula["name"])
    prefix = Path(config["cellar"]) / name / version
    receipt = prefix / "INSTALL_RECEIPT.json"
    return {
        "name": name,
        "formula": formula.get("full_name", name),
        "version": version,
        "prefix": str(prefix),
        "opt_prefix": str(Path(config["prefix"]) / "opt" / name),
        "install_id": f"{name}@{version}",
        "backend": "homebrew",
        "status": "installed",
        "receipt": str(receipt),
        "receipt_sha256": digest(receipt) if receipt.is_file() else None,
    }


def inventory(home, *, config=None):
    config = config or settings(home, allow_unregistered=True)
    state = current(home) if configured(home) else {"packages": []}
    selected = {row["install_id"]: row for row in state["packages"]}
    rows = []
    for formula in _installed(config):
        for installation in formula.get("installed", []):
            row = _keg(config, formula, installation)
            if Path(row["prefix"]).is_dir():
                active = (
                    formula.get("tap") == "homebrew/core"
                    and row["install_id"] in selected
                )
                rows.append(
                    {
                        **row,
                        "selected": active,
                        "scope": "shared",
                        "automatic": selected[row["install_id"]]["automatic"]
                        if active
                        else None,
                    }
                )
    return rows


def catalog(home, pattern="*", query=None):
    config = settings(home, allow_unregistered=True)
    installed = {row["name"]: row for row in inventory(home, config=config)}
    names = _invoke(config["brew"], ["formulae"]).splitlines()
    return [
        installed.get(
            name,
            {
                "name": name,
                "backend": "homebrew",
                "status": "available",
                "scope": "shared",
            },
        )
        for name in names
        if fnmatch.fnmatchcase(name, pattern)
        and (query is None or query.lower() in name.lower())
    ]


def details(home, name):
    config = settings(home, allow_unregistered=True)
    name = _formula(name)
    rows = _info(config, ["--formula", "homebrew/core/" + name])
    if len(rows) != 1 or rows[0].get("tap") != "homebrew/core":
        raise ForgeError(f"No official Homebrew formula: {name}")
    return rows[0]


def _core_installations(config):
    return {
        row["name"]: row
        for row in _installed(config)
        if row.get("tap") == "homebrew/core"
    }


def _selected_kegs(config, installed, names, *, roots, deferred=None, repairs=None):
    """Audit the active kegs against recorded dependency requirements."""
    packages = {}

    def visit(selection, name, root, requirement=None, consumer=None):
        name = _formula(name)
        _forbid_python(name, root)
        row = installed.get(name)
        if not row:
            raise RepairableKeg(name, f"Required Homebrew formula {name!r} is missing for {root!r}.")
        versions = row.get("installed", [])
        target = _opt_keg(config, name)
        version = target.name
        match = next((item for item in versions if item.get("version") == version), None)
        if match is None or not isinstance(match.get("runtime_dependencies"), list):
            raise RepairableKeg(name, f"Cannot audit the active Homebrew keg {name}@{version}.")
        if requirement:
            expected = requirement.get("pkg_version") or requirement.get("version")
            if not requirement.get("pkg_version") and requirement.get("revision"):
                expected = f"{expected}_{requirement['revision']}"
            if not isinstance(expected, str) or not expected:
                raise ForgeError(f"Missing Homebrew dependency version for {name!r}.")
            if not _version_at_least(version, expected):
                raise RepairableKeg(name, f"Homebrew dependency {name} requires at least {expected}; opt selects {version}.")
            required_abi = requirement.get("compatibility_version")
            receipt = target / "INSTALL_RECEIPT.json"
            source = read_json(receipt).get("source", {}) if receipt.is_file() else {}
            if not isinstance(source, dict) or not isinstance(source.get("versions", {}), dict):
                raise RepairableKeg(name, f"Invalid Homebrew installation evidence: {receipt}")
            actual_abi = source.get("versions", {}).get("compatibility_version")
            if actual_abi is None and row.get("versions", {}).get("stable") == version.split("_", 1)[0]:
                actual_abi = row.get("compatibility_version")
            if required_abi is not None and actual_abi is not None and actual_abi != required_abi:
                raise RepairableKeg(consumer or root, f"Homebrew dependency {name}@{version} has compatibility version {actual_abi}; {consumer or root} records {required_abi}.")
        if name == "node@24" and match.get("poured_from_bottle") is not True:
            raise UnusableKeg(
                "Node.js 24 requires an official Homebrew bottle.",
                hint="Replace the source-built Node 24 keg with an official Homebrew bottle, then retry.",
            )
        if name in selection:
            if selection[name]["version"] != version:
                raise UnusableKeg(
                    f"Homebrew profile requires more than one keg of {name!r}."
                )
            return
        record = _keg(config, row, match)
        prefix = Path(record["prefix"])
        if not prefix.is_dir() or not prefix.resolve().is_relative_to(Path(config["cellar"])):
            raise UnusableKeg(
                f"Missing Homebrew installation evidence for {name}@{version}."
            )
        if not record["receipt_sha256"]:
            raise RepairableKeg(name, f"Missing Homebrew installation receipt for {name}@{version}.")
        dependencies = []
        for dep in match["runtime_dependencies"]:
            if not isinstance(dep, dict) or not isinstance(dep.get("full_name"), str):
                raise ForgeError(f"Invalid Homebrew dependency record for {name!r}.")
            dependency = _formula(dep["full_name"])
            _forbid_python(dependency, root)
            dep_version = dep.get("pkg_version") or dep.get("version")
            if not isinstance(dep_version, str) or not dep_version:
                raise ForgeError(f"Missing Homebrew dependency version for {dependency!r}.")
            dependencies.append((dependency, dep))
        record["node"] = {"dependencies": [
            {"name": dep, "recorded_version": requirement.get("pkg_version") or requirement.get("version"),
             "compatibility_version": requirement.get("compatibility_version")}
            for dep, requirement in dependencies
        ]}
        record["hash"] = record["install_id"]
        selection[name] = {**record, "automatic": name not in roots}
        for dependency, requirement in dependencies:
            visit(selection, dependency, root, requirement, name)

    for name in names:
        candidate = packages.copy() if deferred is not None else packages
        try:
            visit(candidate, name, name)
            if deferred is not None:
                _runtime_checks(config, list(candidate.values()))
        except UnusableKeg as exc:
            if repairs is not None and isinstance(exc, RepairableKeg):
                repairs[exc.formula] = str(exc)
            elif deferred is not None:
                deferred[name] = str(exc)
            else:
                raise
        else:
            packages = candidate
    return list(packages.values())


def _audit_install(config, roots, *, bottle_only=False):
    audited = {}
    for name in roots:
        _forbid_python(name, name)
        target = "homebrew/core/" + name
        raw = _invoke(
            config["brew"],
            [
                "deps",
                "--formula",
                "--full-name",
                "--include-build",
                "--include-implicit",
                target,
            ],
        )
        dependencies = list(
            dict.fromkeys(_formula(dependency) for dependency in raw.splitlines())
        )
        # Node's official bottle does not use its source recipe's Python tools.
        # Retain the full list so Brew itself can veto a Python install at execution.
        runtime = dependencies
        if bottle_only or name == "node@24":
            runtime = _invoke(
                config["brew"], ["deps", "--formula", "--full-name", target]
            ).splitlines()
        for dependency in runtime:
            _forbid_python(_formula(dependency), name)
        # Explicitly check formula identity, including when brew resolved an alias.
        metadata = _info(config, ["--formula", target])
        if (
            len(metadata) != 1
            or metadata[0].get("tap") != "homebrew/core"
            or metadata[0]["name"] != name
        ):
            raise ForgeError(
                f"Cannot audit official Homebrew formula {name!r}. Use its canonical formula name."
            )
        keys = ["dependencies", "recommended_dependencies"]
        if not bottle_only and name != "node@24":
            keys.append("build_dependencies")
        else:
            dependencies = list(dict.fromkeys([
                *dependencies,
                *(_formula(dep) for dep in metadata[0].get("build_dependencies", [])),
            ]))
        for key in keys:
            for dependency in metadata[0].get(key, []):
                _forbid_python(_formula(dependency), name)
        audited[name] = dependencies
    return audited


def _brew_transaction(config, verb, names, audited, *, preview=False, bottle_only=False, **options):
    args = [verb]
    if preview:
        args.append("--dry-run")
    args.append("--formula")
    if bottle_only or "node@24" in names:
        args.append("--force-bottle")
        options["forbidden"] = PYTHON_TOOLS | {
            dep for dependencies in audited.values() for dep in dependencies if PYTHON.match(dep)
        }
    args.extend("homebrew/core/" + name for name in names)
    return _invoke(config["brew"], args, **options)


def _runtime_checks(config, packages, *, logs=None):
    """Validate actual links and declared bounded startup probes, without loader overrides."""
    policies = read_json(Path(__file__).parent / "card/homebrew_checks.json")["formulae"]
    evidence = []
    for row in packages:
        name = row["name"]
        _forbid_python(name, name)
        target = _opt_keg(config, name)
        if target != Path(row["prefix"]):
            raise RepairableKeg(name, f"Homebrew opt selects {target}; profile audit selected {row['prefix']}.")
        receipt = Path(row["receipt"])
        if not receipt.is_file() or digest(receipt) != row["receipt_sha256"]:
            raise RepairableKeg(name, f"Homebrew receipt changed during runtime verification: {receipt}")
        directory = logs / name if logs else None
        if directory:
            directory.mkdir(parents=True, exist_ok=True)
        try:
            _invoke(config["brew"], ["linkage", "--test", "homebrew/core/" + name],
                    logs=directory, clean_loader=True)
        except ForgeError as exc:
            raise RepairableKeg(name, f"Homebrew runtime linkage failed for {name}:\n{exc}") from exc
        probes = []
        for index, check in enumerate(policies.get(name, {}).get("checks", []), 1):
            executable = target / check["argv"][0]
            if not executable.is_file() or not executable.resolve().is_relative_to(target):
                raise RepairableKeg(name, f"Runtime executable is missing or leaves its keg: {executable}")
            probe_logs = directory / f"{index:04d}-check" if directory else None
            if probe_logs:
                probe_logs.mkdir(parents=True, exist_ok=True)
            try:
                output = _invoke(executable, check["argv"][1:], timeout=30, logs=probe_logs,
                                 clean_loader=True, label="Runtime check")
            except ForgeError as exc:
                raise RepairableKeg(name, f"Homebrew startup check failed for {name}:\n{exc}") from exc
            if not re.search(check.get("stdout_pattern", ""), output):
                raise RepairableKeg(name, f"Unexpected startup check output for {name}: {output.strip()}")
            probes.append({"argv": [str(executable), *check["argv"][1:]],
                           "executable_sha256": digest(executable), "stdout": output.strip()})
        evidence.append({"name": name, "opt_target": str(target), "linkage": "passed", "checks": probes})
    return evidence


def _healthy_packages(home, config, roots, directory, native, *, timeout, jobs, progress=None):
    """Repair each affected formula at most once, then verify the complete closure.

    Kegs and links that a repair may change are saved in native; the caller
    restores them if the profile commit fails.
    """
    attempted, history = set(), []
    deadline = time.monotonic() + timeout
    while True:
        installed = _core_installations(config)
        problems = {}
        packages = _selected_kegs(config, installed, roots, roots=roots, repairs=problems)
        if not problems:
            try:
                _runtime_checks(config, packages, logs=directory / "runtime-checks")
            except RepairableKeg as exc:
                problems[exc.formula] = str(exc)
        if not problems:
            return packages, history
        if attempted & problems.keys():
            raise ForgeError("Homebrew runtime repair did not restore a working installation.\n" +
                             "\n".join(problems.values()), code=1)
        targets = list(problems)
        audited = _audit_install(config, targets, bottle_only=True)
        resolved = _resolved_packages(config, targets)
        available = {row["name"]: row for row in resolved}
        _, ownership = _ownership(config)
        trusted = _verified_targets(ownership, available)
        other_refs = {prefix for scope, prefixes in ownership["references"].items()
                      if scope != str(home.root) and (Path(scope) / "packages.json").is_file()
                      for prefix in prefixes}
        affected = []
        for name in available:
            candidates = installed.get(name, {}).get("installed", [])
            if name not in targets:
                try:
                    active = _opt_keg(config, name)
                except RepairableKeg:
                    active = None
                if active is not None and _version_at_least(active.name, available[name]["version"]):
                    continue
            for item in candidates:
                record = _keg(config, installed[name], item)
                if record["prefix"] in other_refs:
                    raise ForgeError(f"Cannot automatically repair shared Homebrew formula {name}; another profile references {record['prefix']}.")
                if not _version_at_least(available[name]["version"], record["version"]):
                    raise ForgeError(f"Homebrew offers {name}@{available[name]['version']}, older than installed {record['version']}; automatic repair will not downgrade it.")
                affected.append({**record, "hash": record["install_id"]})
        from .package_lifecycle import protect_apps
        protect_apps(home, {"rebuild": affected})
        _writable(config)
        # Preserve only the native kegs that a same-version reinstall can replace.
        # New dependency kegs may remain installed after failure, as with install.
        for row in resolved:
            native.link(row["name"])
        for name in targets:
            native.keep(Path(config["cellar"]) / name / available[name]["version"])
        if progress:
            progress("Repair Homebrew runtime · " + ", ".join(targets))
        native.begin(resolved)
        attempt = directory / "native-repairs" / f"{len(history) + 1:04d}-repair"
        attempt.mkdir(parents=True, exist_ok=True)
        absent = [name for name in targets if not installed.get(name, {}).get("installed")]
        present = [name for name in targets if name not in absent]
        entry = {"formulae": targets, "reasons": problems, "install": absent,
                 "reinstall": present, "bottle_only": True}
        history.append(entry)
        write_json(directory / "native-repairs.json", history)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ForgeError("Homebrew runtime repair exceeded the operation timeout.", code=1)
        with native.recording(installed, trusted):
            for verb, batch in (("install", absent), ("reinstall", present)):
                if batch:
                    logs = attempt / verb
                    logs.mkdir()
                    _brew_transaction(config, verb, batch, audited, bottle_only=True,
                                      timeout=max(0.1, deadline - time.monotonic()), jobs=jobs, logs=logs)
        attempted.update(targets)


def _tree(root):
    """List a keg without following links, to compare a backup with its original."""
    rows = []
    for directory, folders, files in os.walk(root):
        for name in sorted([*folders, *files]):
            path = Path(directory) / name
            relative = str(path.relative_to(root))
            if path.is_symlink():
                rows.append((relative, "link", os.readlink(path)))
            elif path.is_dir():
                rows.append((relative, "directory"))
            else:
                rows.append((relative, "file", path.stat().st_size))
    return sorted(rows)


ROLLBACK = "var/jarvis-forge/rollback"
JOURNAL, FILES = "metadata.json", "files.json"
# "profile" means that the kegs are back and only the files of the profile are not.
UNFINISHED = {"installing", "publishing", "profile"}


class _Native:
    """Native state that one transaction may change: opt links and kegs a reinstall can overwrite.

    A journal next to the Cellar names each change before it happens and keeps the saved kegs
    until the profile commit finishes. A failed command undoes its own changes. After a killed
    command, the next one that takes the prefix lock does it.
    """

    def __init__(self, config, profile):
        self.config, self.profile = config, profile
        self.links = {}
        self.linked = []
        self.backups = {}
        self.previous_ownership = {}
        self.planned = {}
        self.references = None
        self.backup = None
        self.status = "prepared"
        self.restored = True  # Whether the profile has its earlier files.

    @classmethod
    def load(cls, config, backup, record):
        native = cls(config, record["profile"])
        native.backup, native.status = backup, record["status"]
        native.links = {Path(link): target for link, target in record["links"].items()}
        native.backups = {Path(prefix): Path(saved) for prefix, saved in record["kegs"].items()}
        native.previous_ownership = {Path(prefix): row for prefix, row in record["owners"].items()}
        native.linked, native.planned = record["linked"], record["planned"]
        native.references = record["references"]
        cellar, opt = Path(config["cellar"]), Path(config["prefix"]) / "opt"
        kegs = [*native.backups, *map(Path, native.planned)]
        if (any(keg.parent.parent != cellar or ".." in keg.parts for keg in kegs)
                or any(saved != backup / keg.parent.name / keg.name for keg, saved in native.backups.items())
                or any(link.parent != opt or link.name == ".." for link in native.links)):
            raise ForgeError(f"The rollback journal names files outside this Homebrew installation: {backup}",
                             code=1, hint="Forge keeps the files as they are.")
        return native

    def _note(self, status):
        """Write the journal before the step it names. The first one also keeps space for the rollback."""
        first = self.backup is None
        if first:
            parent = Path(self.config["prefix"]) / ROLLBACK
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # The prefix lock makes the next number unique.
            used = [int(path.name[:4]) for path in parent.glob("[0-9][0-9][0-9][0-9]-packages")]
            backup = parent / f"{max(used, default=0) + 1:04d}-packages"
            backup.mkdir(mode=0o700)
            self.backup = backup
        try:
            write_json(self.backup / JOURNAL, {
                "schema_version": 1,
                "kind": "homebrew-rollback",
                "status": status,
                "profile": self.profile,
                "kegs": {str(prefix): str(saved) for prefix, saved in self.backups.items()},
                "owners": {str(prefix): row for prefix, row in self.previous_ownership.items()},
                # Without a native command every later change of a link is somebody else's.
                "links": {str(link): target for link, target in self.links.items()} if self.planned else {},
                "linked": self.linked,
                "planned": self.planned,
                "references": self.references,
            })
            if first:
                reserve_space(self.backup)
        except BaseException:
            if first:
                shutil.rmtree(self.backup, ignore_errors=True)
                self.backup = None
            raise
        self.status = status

    def release(self):
        """Give the kept space to the rollback."""
        if self.backup is not None:
            release_space(self.backup)

    def link(self, name):
        link = Path(self.config["prefix"]) / "opt" / name
        if link in self.links:
            return
        if link.exists() and not link.is_symlink():
            raise ForgeError(f"Homebrew opt entry is not a symlink; preserving it: {link}")
        self.links[link] = os.readlink(link) if link.is_symlink() else None
        if self._linked(name):
            self.linked.append(name)

    def _linked(self, name):
        return (Path(self.config["prefix"]) / "var/homebrew/linked" / name).exists()

    def keep(self, prefix):
        prefix = Path(prefix)
        if prefix in self.backups or not prefix.is_dir():
            return
        if self.backup is None:
            self._note("prepared")
        if os.stat(self.backup).st_dev != os.stat(prefix).st_dev:
            raise ForgeError(f"Cannot back up {prefix}: {self.backup.parent} is on another volume.", code=1)
        saved = self.backup / prefix.parent.name / prefix.name
        try:
            shutil.copytree(prefix, saved, symlinks=True)
            if _tree(saved) != _tree(prefix):
                raise OSError("the copy differs from the original")
        except OSError as exc:
            shutil.rmtree(saved, ignore_errors=True)
            raise ForgeError(f"Cannot back up {prefix} before Homebrew changes it: {exc}", code=1) from exc
        self.backups[prefix] = saved
        _, shared = _ownership(self.config)
        if owner := _owned_kegs(shared).get(str(prefix)):
            self.previous_ownership[prefix] = owner

    def begin(self, packages):
        """Name the kegs that the next Homebrew command may add, before it starts."""
        for row in packages:
            keg = Path(self.config["cellar"]) / row["name"] / row["version"]
            self.planned.setdefault(str(keg), keg.exists())
        self._note("installing")

    @contextmanager
    def recording(self, before, trusted=()):
        """Record the kegs that Homebrew adds, also when it fails or fills the disk.

        New dependencies stay installed after a failure. Without a record Forge could not remove them.
        """
        def record():
            _remember_owned(self.config, before, _core_installations(self.config), trusted)

        try:
            yield
        except BaseException:
            self.release()
            record()
            raise
        try:
            record()
        except OSError:
            self.release()
            record()
            raise

    def publish(self, files, references):
        """Save the profile files and references before the first of them changes."""
        from .build_apps import _pack

        if self.backup is None:
            self._note("prepared")
        root = Path(self.profile)
        write_json(self.backup / FILES, {path.relative_to(root).as_posix(): _pack(data)
                                         for path, data in files.items()})
        self.references = references
        self._note("publishing")

    def commit(self):
        """From here on an interruption keeps the new state and drops the backup."""
        self._note("committed")

    def _restore_keg(self, prefix, saved):
        # The original lives in the verified backup. Without one, an earlier attempt put it back.
        waiting = saved.exists()
        if waiting and (_keg_identity(prefix) != _keg_identity(saved) or _tree(prefix) != _tree(saved)):
            _remove(prefix)
            try:
                os.rename(saved, prefix)
            except OSError:
                shutil.copytree(saved, prefix, symlinks=True)
        if previous := self.previous_ownership.get(prefix):
            if _keg_identity(prefix) == previous["identity"]:
                table, shared = _ownership(self.config)
                shared["owned"][str(prefix)] = previous
                write_json(table, shared)
            elif waiting:
                raise ForgeError(f"The restored receipt does not match {prefix}.")
        # brew reinstall moves the old keg here first and leaves it when it is killed.
        _remove(prefix.with_name(prefix.name + ".reinstall"))

    def _restore_link(self, link, target, *, later):
        """Return whether somebody else changed the link after the command stopped."""
        present = os.readlink(link) if link.is_symlink() else None
        if present == target:
            return False
        if target is None:
            # A new keg stays installed; only a dangling new link is removed.
            if link.is_symlink() and not link.exists():
                link.unlink()
            return False
        if later:
            if link.exists() and link.resolve() not in {Path(keg).resolve() for keg in self.planned}:
                return True
            if not (link.parent / target).exists():
                return False
        if link.is_symlink():
            link.unlink()
        if not link.exists():
            link.symlink_to(target)
        return False

    def restore(self, *, later=False):
        """Put back saved kegs and links. Every step can run again.

        `later` marks the recovery after a killed command. The user may have used brew since then.
        Returns what could not be restored, and the links that belong to somebody else now.
        """
        failed, kept = [], []
        for prefix, saved in self.backups.items():
            try:
                self._restore_keg(prefix, saved)
            except (OSError, ForgeError) as exc:
                failed.append(f"{prefix}: {exc}; the backup stays at {saved}")
        if later:
            for keg, existed in self.planned.items():
                # Homebrew writes a receipt into every keg, so this one is incomplete.
                if not existed and Path(keg).is_dir() and _keg_identity(keg) is None:
                    try:
                        _remove(Path(keg))
                    except OSError as exc:
                        failed.append(f"{keg}: {exc}")
        for link, target in self.links.items():
            try:
                if self._restore_link(link, target, later=later):
                    kept.append(link)
            except OSError as exc:
                failed.append(f"{link}: {exc}")
        return failed, kept

    def close(self):
        """Drop the journal after everything it names is back."""
        if self.backup is None:
            return
        try:
            self._note("restored")
            _discard(self.backup)
        except OSError:
            pass  # The next command does it again or removes the rest.

    def undo(self, error):
        self.release()
        failed, _ = self.restore()
        if not failed:
            if self.restored:
                self.close()  # Otherwise the journal holds the only copy of the profile files.
        elif isinstance(error, Exception):
            raise ForgeError(f"{error}\nForge could not restore every native change:\n" +
                             "\n".join("- " + row for row in failed), code=1,
                             hint="The next command that changes Homebrew packages tries again.") from error

    def settle(self):
        """Undo a killed command. The caller holds the prefix lock, but perhaps not that of its profile."""
        self.release()
        failed, kept = self.restore(later=True)
        if failed:
            raise ForgeError("Forge could not undo an interrupted Homebrew change:\n" +
                             "\n".join("- " + row for row in failed), code=1,
                             hint="The next command that changes Homebrew packages tries again.\n"
                             f"Rollback journal: {self.backup}")
        file, shared = _ownership(self.config)
        owned = _owned_kegs(shared)
        added = [keg for keg, existed in self.planned.items() if not existed and Path(keg).is_dir() and keg not in owned]
        notes = ["Undid an interrupted Homebrew change."]
        if self.backups:
            notes.append("Restored " + _names(self.backups) + ".")
        if added:
            notes.append(f"{_names(added)} stays installed, and Forge does not remove it.")
        if kept:
            notes.append("Kept the later selection of " + ", ".join(link.name for link in kept) + ".")
        if unlinked := [name for name in self.linked if self.planned and not self._linked(name)]:
            notes.append("To use the commands of these packages outside Forge, run brew link " + " ".join(unlinked) + ".")
        if self.status == "publishing" and self.profile:
            if self.references is None:
                shared["references"].pop(self.profile, None)
            else:
                shared["references"][self.profile] = self.references
            write_json(file, shared)
            self._note("profile")
            for item in self.backup.iterdir():
                if item.name not in {JOURNAL, FILES}:
                    _remove(item)
        else:
            # An open journal would undo the changes of this command later, so a failure stops here.
            self._note("restored")
            self.discard()
        message = " ".join(notes)
        install_log.note(message)
        print(message, file=sys.stderr, flush=True)

    def discard(self):
        """Remove the backup of a committed change; a leftover is only reported."""
        if self.backup is None:
            return []
        try:
            _discard(self.backup)
        except OSError as exc:
            return [f"Cannot remove the backup {self.backup}: {exc}"]
        return []


def _names(kegs):
    return ", ".join(sorted(f"{Path(keg).parent.name} {Path(keg).name}" for keg in kegs))


def _journals(prefix):
    rows = []
    for file in sorted((Path(prefix) / ROLLBACK).glob("*-packages/" + JOURNAL), reverse=True):
        if file.is_symlink() or file.parent.is_symlink():
            continue
        record = read_json(file)
        if record.get("kind") == "homebrew-rollback" and record.get("schema_version") == 1:
            rows.append((file.parent, record))
    return rows


def _settle(config):
    """Undo what killed commands of any profile left in the shared installation."""
    for backup, record in _journals(config["prefix"]):
        if record["status"] not in UNFINISHED:
            try:
                _discard(backup)
            except OSError:
                pass  # The change itself is complete.
        elif record["status"] != "profile":
            _Native.load(config, backup, record).settle()


def unfinished(home):
    """Journals of killed commands that belong to this profile."""
    file = home.root / "homebrew.json"
    if file.is_symlink() or not file.is_file():
        return []
    return [(backup, record) for backup, record in _journals(read_json(file)["prefix"])
            if record["profile"] == str(home.root) and record["status"] in UNFINISHED]


def recover(home, *, preview=False):
    """Settle an interrupted change of this profile. The caller holds its package lock."""
    if not unfinished(home):
        return
    if preview:
        raise ForgeError(
            "An earlier package change was interrupted, so a preview would start from incomplete packages.",
            code=1,
            hint="Run jforge env repair to restore the earlier packages, then repeat the preview.",
        )
    from .build_apps import _unpack

    with _prefix_lock(read_json(home.root / "homebrew.json")):  # Taking it restores the kegs.
        for backup, record in unfinished(home):
            _restore_files(home, {_inside(home, home.root / name): _unpack(data)
                                  for name, data in read_json(backup / FILES).items()})
            write_json(backup / JOURNAL, {**record, "status": "restored"})
            _discard(backup)


def _forget(prefix, key):
    """A removed profile needs its files no more; its native changes are still undone."""
    for backup, record in _journals(prefix):
        if record["profile"] != key:
            continue
        if record["status"] in {"installing", "publishing"}:
            write_json(backup / JOURNAL, {**record, "profile": None})
        else:
            _discard(backup)


def _commit(home, config, roots, packages, revision, finish=None, owned=None, native=None):
    """Publish one profile state: package record, runtime scripts, shared references, entry and definition.

    `owned` names the roots that only environments ask for; by default they stay as they are.
    `native` is the journal of the package change that this commit completes.
    Any failure restores the earlier files and this profile's references.
    """
    from .unified_profiles import refresh_activation, sync_definition

    if owned is None:
        owned = current(home).get("environment_roots", [])
    owned = [name for name in owned if name in roots]
    files = _profile_files(home)
    table, before = _ownership(config)
    key = str(home.root)
    journal = native or _Native(config, key)
    try:
        journal.publish(files, before["references"].get(key))
        state = _publish(home, roots, packages, revision, owned)
        _remember_reference(home, config, packages)
        if finish is None:
            refresh_activation(home)
            sync_definition(home)
        else:
            finish(state)
        journal.commit()
    except BaseException as error:
        journal.release()
        journal.restored = False
        try:
            _restore_files(home, files)
            _, latest = _ownership(config)
            if key in before["references"]:
                latest["references"][key] = before["references"][key]
            else:
                latest["references"].pop(key, None)
            write_json(table, latest)
        except OSError as exc:
            raise ForgeError(
                (f"{error}\n" if str(error) else "") + f"The profile files are not back yet: {exc}", code=1,
                hint="If the disk is full, free some space. The next command that changes this profile restores them.\n"
                f"Rollback journal: {journal.backup}",
            ) from error
        journal.restored = True
        if native is None:
            journal.close()
        raise
    if native is None:
        journal.discard()
    return state


def _referenced(home, config, packages):
    _, value = _ownership(config)
    return set(value["references"].get(str(home.root), [])) == {row["prefix"] for row in packages}


def release(config, key):
    """Drop the references of a deleted profile; its kegs stay for later collection."""
    file = Path(config["prefix"]) / "var/jarvis-forge/metadata.json"
    if not file.is_file():
        return
    with _prefix_lock(config, settle=False):
        _forget(config["prefix"], key)
        file, value = _ownership(config)
        if value["references"].pop(key, None) is not None:
            write_json(file, value)


def _activation_paths(packages):
    paths = {"CMAKE_PREFIX_PATH": [], "PKG_CONFIG_PATH": []}
    for row in packages:
        prefix = Path(row["prefix"])
        if prefix.is_dir():
            paths["CMAKE_PREFIX_PATH"].append(prefix)
        paths["PKG_CONFIG_PATH"].extend(
            path
            for path in (prefix / "lib/pkgconfig", prefix / "share/pkgconfig")
            if path.is_dir()
        )
    return {key: [str(path) for path in values] for key, values in paths.items()}


def modifications(packages):
    """The search paths of some kegs as the settings that an environment entry loads."""
    return [{"type": "PrependPath", "name": name, "value": value, "separator": ":"}
            for name, values in _activation_paths(packages).items() for value in reversed(values)]


def _loaded(state):
    """The packages of the default environment: direct requests and what they need."""
    owned = state.get("environment_roots")
    if not owned:
        return state["packages"]
    direct = {row["name"] for row in closure(state["packages"], [name for name in state["roots"] if name not in owned])}
    return [row for row in state["packages"] if row["name"] in direct]


def _marked(packages, roots, owned):
    """Show a package that only an environment asked for as an automatic one."""
    return [{**row, "automatic": row["name"] not in roots or row["name"] in owned} for row in packages] if owned else packages


def _publish(home, roots, packages, revision, owned=()):
    directory = _inside(home, home.root / "runtime")
    packages = _marked(packages, roots, owned)
    checks = _runtime_checks(config=settings(home), packages=packages)
    extra = {"environment_roots": list(owned)} if owned else {}
    paths = _activation_paths(_loaded({"roots": roots, "packages": packages, **extra}))
    adapter = cmake.write_environment(
        directory / "homebrew-environment.sh", paths=paths
    )
    entry = directory / "activate.sh"
    write_text(entry, activation(home, [adapter]))
    state = {
        "roots": roots,
        **extra,
        "packages": packages,
        "activation": str(entry),
        "paths": paths,
        "runtime_checks": checks,
        "script_sha256": {path.name: digest(path) for path in (entry, adapter)},
    }
    write_json(
        _inside(home, home.root / "packages.json"),
        {
            "schema_version": 1,
            "backend": "homebrew",
            "activation": str(entry),
            "last_operation_id": revision,
            "homebrew": state,
        },
    )
    return state


def initialize(home, base, config):
    home.initialize()
    file = _inside(home, home.root / "homebrew.json")
    if file.exists() and read_json(file) != config:
        raise ForgeError(
            f"Homebrew profile is already bound to a different installation: {home.root}"
        )
    if not file.exists() and any(record["profile"] == str(home.root) for _, record in _journals(config["prefix"])):
        release(config, str(home.root))  # An earlier profile at this path was removed without its journal.
    settings_file = _inside(home, home.root / "config.json")
    write_json(
        settings_file, {**read_json(settings_file), "apt_base_home": str(base.root)}
    )
    write_json(file, config)
    return _publish(home, [], [], "initialize")


def _activation_intact(home, state):
    try:
        entry = _inside(home, Path(state["activation"]))
    except ForgeError:
        return False
    expected = state.get("script_sha256", {})
    for name in ("activate.sh", "homebrew-environment.sh"):
        path = entry.with_name(name)
        if (
            path.is_symlink()
            or not path.is_file()
            or digest(path) != expected.get(name)
        ):
            return False
    try:
        return entry.name == "activate.sh" and state.get("paths") == _activation_paths(_loaded(state))
    except ForgeError:
        return False


def environment_path(home):
    _darwin()
    state = current(home)
    if not _activation_intact(home, state):
        raise ForgeError(
            f"Homebrew activation has changed: {state['activation']}",
            hint="jforge env repair",
        )
    for row in _loaded(state):
        check_keg(row)
    return state["activation"]


def check_keg(row):
    """Compare one recorded keg with the keg that Homebrew selects now."""
    opt = Path(row["opt_prefix"])
    if not opt.is_symlink() or opt.resolve() != Path(row["prefix"]):
        raise RepairableKeg(row["name"], f"Homebrew opt no longer selects the recorded keg: {row['prefix']}")
    receipt = Path(row["receipt"])
    if not receipt.is_file() or digest(receipt) != row["receipt_sha256"]:
        raise ForgeError(
            f"Homebrew keg has changed: {row['prefix']}", hint="jforge env repair"
        )


def closure(packages, roots):
    """Follow the recorded runtime dependencies of some formulae in one profile state."""
    known, selected, pending = {row["name"]: row for row in packages}, {}, list(roots)
    while pending:
        name = pending.pop(0)
        if name in selected:
            continue
        if name not in known:
            raise ForgeError(f"The profile has no record of the formula {name}.", hint="jforge env repair")
        selected[name] = known[name]
        pending += [edge["name"] for edge in known[name].get("node", {}).get("dependencies", [])]
    return [selected[name] for name in sorted(selected)]


def _writable(config):
    if os.geteuid() == 0:
        raise ForgeError(
            "Run Homebrew package operations as the ordinary Homebrew owner."
        )
    prefix = Path(config["prefix"])
    for directory in (prefix, Path(config["cellar"]), prefix / "bin", prefix / "opt"):
        if not os.access(
            directory if directory.exists() else directory.parent, os.W_OK | os.X_OK
        ):
            raise ForgeError(
                f"Homebrew directory is not writable by this user: {directory}"
            )


@contextmanager
def _prefix_lock(config, *, settle=True):
    """Hold the shared installation. A change that a stopped command left behind is undone first."""
    import fcntl

    directory = Path(config["prefix"]) / "var/jarvis-forge"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker = directory / "metadata.json"
    if marker.is_file() and read_json(marker).get("prefix") != config["prefix"]:
        raise ForgeError("Homebrew lock metadata belongs to another prefix.")
    if not marker.is_file():
        write_json(
            marker, {"schema_version": 1, "prefix": config["prefix"], "owned": []}
        )
    with (directory / "operation.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ForgeError(
                f"Another Forge operation is using Homebrew at {config['prefix']}.",
                code=1,
                hint="If no jforge command is running, the Homebrew process of an interrupted command is still "
                "stopping. Wait for it, then try again.",
            ) from exc
        token = _LOCK_FILES.set((lock.fileno(),))
        try:
            if settle:
                _settle(config)
            yield
        finally:
            _LOCK_FILES.reset(token)


from .package_operations import profile_write_lock


@profile_write_lock
def transact(
    home,
    action,
    requests,
    *,
    dry_run=False,
    timeout=3600,
    jobs=None,
    cache="auto",
    progress=None,
    confirm=None,
    scoped=False,
):
    """Plan or commit one change. `scoped` marks a request of a named environment."""
    from .parallelism import policy

    parallel = policy()
    jobs = (
        parallel["homebrew_make_jobs"]
        if jobs is None
        else min(jobs, parallel["homebrew_make_jobs"])
    )
    if jobs < 1:
        raise ForgeError("The internal build budget must be positive.")
    parallel["homebrew_make_jobs"] = jobs
    if action in {"upgrade", "reinstall"}:
        return _upgrade_or_rebuild(
            home,
            action,
            requests,
            dry_run=dry_run,
            timeout=timeout,
            jobs=jobs,
            cache=cache,
            progress=progress,
            confirm=confirm,
        )
    if action not in {"install", "remove", "check"}:
        raise ForgeError(f"apt {action} is unavailable for a shared Homebrew profile.")
    if cache != "auto":
        raise ForgeError("Spack cache policies do not apply to Homebrew.")
    names = list(dict.fromkeys(_formula(value) for value in requests))
    preview = dry_run or action == "check"
    config = settings(home, allow_unregistered=preview)

    def prepare():
        if progress:
            progress("[1/4] Audit Homebrew formulae and dependencies")
        before = current(home) if configured(home) else {"roots": []}
        previous = before["roots"]
        owned = before.get("environment_roots", [])
        if action == "install" and scoped:
            owned = [*owned, *(name for name in names if name not in previous)]
        elif action == "install":
            owned = [name for name in owned if name not in names]
        removals = []
        preserved = []
        if action == "remove":
            from .package_lifecycle import reverse_dependents, protect_apps

            active = current(home)["packages"]
            if any(
                name not in ({row["name"] for row in active} | set(previous))
                for name in names
            ):
                raise ForgeError("Formula is not selected in this profile.")
            removed_names = reverse_dependents(active, set(names))
            removals = [row for row in active if row["name"] in removed_names]
            _, ownership = _ownership(config)
            seen = {row["prefix"] for row in removals}
            preserved = sorted((seen & ownership["owned"].keys()) - _owned_kegs(ownership).keys())
            removals += [
                row
                for prefix, row in _owned_kegs(ownership).items()
                if row["name"] in removed_names and prefix not in seen
            ]
            protect_apps(home, {"remove": removals})
            roots = [name for name in previous if name not in removed_names]
        else:
            roots = list(dict.fromkeys([*previous, *names]))
        installed = _core_installations(config)
        deferred = {} if action == "remove" else None
        missing = (
            []
            if action == "remove"
            else [name for name in roots if name not in installed]
        )
        native_repairs = {} if action != "remove" else None
        packages = _selected_kegs(
            config,
            installed,
            [name for name in roots if name not in missing],
            roots=roots,
            deferred=deferred,
            repairs=native_repairs,
        )
        if native_repairs is not None and not native_repairs:
            try:
                _runtime_checks(config, packages)
            except RepairableKeg as exc:
                native_repairs[exc.formula] = str(exc)
        repair_rows = _resolved_packages(config, list(native_repairs)) if native_repairs else []
        if native_repairs:
            _, ownership = _ownership(config)
            _verified_targets(ownership, {row["name"] for row in repair_rows})
            repair_audit = _audit_install(config, list(native_repairs), bottle_only=True)
            _brew_transaction(config, "install", list(native_repairs), repair_audit,
                              preview=True, bottle_only=True)
        audited = _audit_install(config, missing)
        resolved = _resolved_packages(config, missing) if missing else []
        if resolved:
            _, ownership = _ownership(config)
            _verified_targets(ownership, {row["name"] for row in resolved})
        native = (
            _brew_transaction(config, "install", missing, audited, preview=True)
            if missing
            else ""
        )
        return {
            "backend": "homebrew",
            "scope": "shared",
            "roots": roots,
            **({"environment_roots": [name for name in owned if name in roots]} if owned else {}),
            "packages": packages,
            "would_install": missing,
            "would_repair": native_repairs or {},
            "audited_dependencies": audited,
            "deferred_roots": deferred or {},
            **({"preserved_kegs": preserved,
                "note": "Homebrew ownership could not be verified. Keeping " + ", ".join(preserved) + "."}
               if preserved else {}),
            "dry_run": dry_run or action == "check",
            "parallelism": parallel,
            "resolved_packages": resolved,
            "native_plan": native,
            "changes": {"install": resolved, "rebuild": repair_rows, "remove": removals},
        }

    if preview:
        recover(home, preview=True)
        return prepare()
    with (
        locked(home),
        operation(home, action, {"formulae": names, "backend": "homebrew"}) as (
            directory,
            result,
        ),
    ):
        with _prefix_lock(config):
            plan = prepare()
            write_json(directory / "plan.json", plan)
            if progress:
                progress("[2/4] Prepare shared Homebrew installation")
            before_install = _core_installations(config)
            native = _Native(config, str(home.root))
            if (
                plan["changes"]["install"]
                and confirm
                and (
                    any(row["name"] not in names for row in plan["changes"]["install"])
                )
            ):
                confirm(plan["changes"])
            if plan["changes"]["remove"]:
                if confirm is None:
                    raise ForgeError(
                        "Removal requires confirmation.",
                        hint="jforge apt remove NAME --yes",
                    )
                confirm(plan["changes"])
                # Update profile references before attempting shared Cellar cleanup.
            try:
                for row in [*plan["packages"], *plan["resolved_packages"]]:
                    native.link(row["name"])
                if plan["would_install"]:
                    _writable(config)
                    if progress:
                        progress("[3/4] Install " + ", ".join(plan["would_install"]))
                    native.begin(plan["resolved_packages"])
                    with native.recording(before_install):
                        _brew_transaction(
                            config, "install", plan["would_install"], plan["audited_dependencies"],
                            timeout=timeout,
                            logs=directory,
                            jobs=jobs,
                        )
                packages = plan["packages"]
                if action != "remove":
                    packages, native_repairs = _healthy_packages(
                        home, config, plan["roots"], directory, native,
                        timeout=timeout, jobs=jobs, progress=progress,
                    )
                    result["native_repairs"] = native_repairs
                if progress:
                    progress("[4/4] Publish Homebrew activation")
                state = _commit(home, config, plan["roots"], packages, directory.name,
                                owned=plan.get("environment_roots", []), native=native)
            except BaseException as exc:
                native.undo(exc)
                raise
            if errors := native.discard():
                result["cleanup_error"] = "\n".join(errors)
                result["note"] = "The profile is updated. The next Homebrew command removes the listed backup."
            if plan["changes"]["remove"]:
                # The commit above is final; cleanup failures are reported, never undone.
                try:
                    result["physically_removed"] = _uninstall(
                        home, config, plan["changes"]["remove"], directory
                    )
                except (ForgeError, OSError) as exc:
                    pending = getattr(exc, "pending", {"kegs": [], "records": []})
                    result["physically_removed"] = getattr(exc, "removed", [])
                    result["cleanup_error"] = "\n".join(
                        filter(None, [result.get("cleanup_error"), str(exc)]))
                    result["cleanup_pending"] = pending
                    notes = ["The packages of this profile are removed."]
                    if pending["kegs"]:
                        notes.append("These kegs are still on disk: " + ", ".join(pending["kegs"]) + ".")
                    if pending["records"]:
                        notes.append("These kegs are deleted, but the shared record still lists them: "
                                     + ", ".join(pending["records"]) + ".")
                    notes.append("Fix the cause, then run jforge apt autoremove to finish the cleanup.")
                    result["note"] = " ".join(notes)
            result.update({**plan, **state}, state_committed=True)
            return result


def update(home):
    config = settings(home)
    _writable(config)
    with (
        locked(home),
        operation(home, "update", {"backend": "homebrew"}) as (directory, result),
    ):
        with _prefix_lock(config):
            _invoke(config["brew"], ["update"], timeout=3600, logs=directory)
        result.update(backend="homebrew", scope="shared")
        return result


def repair(home, *, dry_run=False, finish=None):
    """Select the checked kegs again and publish them with this profile's shared references.

    finish runs inside the same commit, so its failure also restores the references.
    """
    config = settings(home)

    def inspect():
        state = current(home)
        roots = state["roots"]
        deferred = {}
        packages = _selected_kegs(
            config, _core_installations(config), roots, roots=roots, deferred=deferred
        )
        packages = _marked(packages, roots, state.get("environment_roots", []))
        prefixes = {pkg["prefix"] for pkg in packages}
        removed = [row for row in state["packages"] if row["prefix"] not in prefixes]
        entry = Path(state["activation"])
        stale = not _referenced(home, config, packages)
        changed = packages != state["packages"] or not _activation_intact(home, state) or stale
        report = {
            "activation": str(entry),
            "changed": changed,
            "references": stale,
            "dry_run": dry_run,
            "unchecked": 0,
            "deferred": len(deferred),
            "deferred_roots": deferred,
            "removed": len(removed),
            "settings": [
                {
                    "script": str(entry),
                    "entry": i,
                    "kind": "keg",
                    "value": row["prefix"],
                    "status": "removed",
                    "reason": "Homebrew keg is no longer selected",
                }
                for i, row in enumerate(removed, 1)
            ],
        }
        result = {}

        def complete(published):
            if published is not None:
                report["activation"] = published["activation"]
                report["report"] = str(Path(published["activation"]).parent / "report.json")
                write_json(Path(report["report"]), report)
            result["report"] = finish(report) if finish else report

        if changed and not dry_run:
            # Only registers kegs that are already installed and checked; never installs.
            _commit(home, config, roots, packages, "repair", finish=complete)
        else:
            complete(None)
        return result["report"]

    if dry_run:
        return inspect()
    with locked(home), _prefix_lock(config):
        return inspect()


def _ownership(config):
    file = Path(config["prefix"]) / "var/jarvis-forge/metadata.json"
    value = (
        read_json(file)
        if file.is_file()
        else {
            "schema_version": 1,
            "prefix": config["prefix"],
            "owned": {},
            "references": {},
        }
    )
    if not isinstance(value.get("owned"), dict):
        value["owned"] = {}
    value.setdefault("references", {})
    return file, value


def _keg_identity(prefix):
    """The install receipt that Homebrew writes into each keg, by content and time.

    A copy keeps both, so a restored backup stays the same keg; any new
    installation at the same path writes a new receipt.
    """
    receipt = Path(prefix) / "INSTALL_RECEIPT.json"
    if receipt.is_symlink() or not receipt.is_file():
        return None
    return {"receipt_sha256": digest(receipt), "receipt_mtime_ns": receipt.stat().st_mtime_ns}


def _owned_kegs(value):
    """The kegs that Forge installed and that are still those kegs; prefix -> row."""
    return {
        prefix: row
        for prefix, row in value["owned"].items()
        if row.get("identity") and not Path(prefix).is_symlink() and Path(prefix).is_dir()
        and row["identity"] == _keg_identity(prefix)
    }


def _verified_targets(value, names):
    """Check prior ownership before Brew can replace a receipt, never after the fact."""
    trusted = _owned_kegs(value)
    for prefix, row in value["owned"].items():
        if row["name"] in names and prefix not in trusted and (Path(prefix).exists() or Path(prefix).is_symlink()):
            raise ForgeError(f"Cannot verify the previous Homebrew installation at {prefix}.",
                             hint="Check the installation with Homebrew before replacing this keg.")
    return {prefix for prefix, row in trusted.items() if row["name"] in names}


def _remember_owned(config, before, after, trusted=()):
    """Refresh existing receipts only for exact kegs verified before the transaction."""
    file, value = _ownership(config)
    old = {
        str(Path(config["cellar"]) / name / item["version"])
        for name, row in before.items()
        for item in row.get("installed", [])
    }
    for name, row in after.items():
        for item in row.get("installed", []):
            prefix = str(Path(config["cellar"]) / name / item["version"])
            if prefix not in old or prefix in trusted:
                value["owned"][prefix] = {
                    "name": name,
                    "version": item["version"],
                    "prefix": prefix,
                    "hash": f"{name}@{item['version']}",
                    "identity": _keg_identity(prefix),
                }
    write_json(file, value)


def _remember_reference(home, config, packages):
    file, value = _ownership(config)
    # Keys of other homes stay, also while their volume is not mounted.
    value["references"][str(home.root)] = [row["prefix"] for row in packages]
    write_json(file, value)


def _reclaimable(home, config, candidates):
    _, value = _ownership(config)
    references = set()
    for scope, prefixes in value["references"].items():
        if scope != str(home.root) and (Path(scope) / "packages.json").is_file():
            references.update(prefixes)
    selected = {row["prefix"] for row in candidates}
    owned = _owned_kegs(value)
    inventory = _core_installations(config)
    removable = []
    for row in candidates:
        name = row["name"]
        kegs = {
            str(Path(config["cellar"]) / name / item["version"])
            for item in inventory.get(name, {}).get("installed", [])
        }
        # Brew uninstalls a formula, so an unowned or referenced alternate keg
        # prevents physical deletion of all versions of that formula.
        if (
            kegs
            and kegs.issubset(owned)
            and not kegs.intersection(references)
            and kegs.issubset(selected)
        ):
            removable.append(row)
    return removable


def _retired_kegs(home, config, candidates):
    """A retained older keg is collectible only with no native or profile user."""
    _, ownership = _ownership(config)
    references = {
        prefix
        for scope, prefixes in ownership["references"].items()
        if (Path(scope) / "packages.json").is_file()
        for prefix in prefixes
    }
    inventory = _core_installations(config)
    native_references = {
        (name_of(dep["full_name"]), dep.get("pkg_version"))
        for formula in _installed(config)
        for item in formula.get("installed", [])
        for dep in item.get("runtime_dependencies", [])
    }
    result = []
    for row in candidates:
        prefix = Path(row["prefix"])
        name = row["name"]
        version = row["version"]
        current = Path(config["prefix"]) / "opt" / name
        if str(prefix) not in _owned_kegs(ownership) or str(prefix) in references:
            continue
        if not current.exists() or current.resolve() == prefix.resolve():
            continue
        if (name, version) in native_references:
            continue
        kegs = {
            str(Path(config["cellar"]) / name / item["version"])
            for item in inventory.get(name, {}).get("installed", [])
        }
        if str(prefix) not in kegs:
            continue
        _inside(type(home)(Path(config["cellar"])), prefix)
        result.append(row)
    return result


class CleanupError(ForgeError):
    """Cleanup of the Cellar stopped; kegs still to delete and records still to drop."""

    def __init__(self, message, *, kegs, records, removed):
        super().__init__(message, code=1, hint="jforge apt autoremove --yes",
                         details={"cleanup_pending": {"kegs": kegs, "records": records}})
        self.pending = {"kegs": kegs, "records": records}
        self.removed = removed


def _uninstall(home, config, candidates, logs):
    """Delete approved kegs, then drop records of kegs that are gone or replaced.

    A record whose keg was replaced by another installation is dropped, never
    used: the keg at that path is not Forge's.
    """
    removable = _reclaimable(home, config, candidates)
    retired = _retired_kegs(home, config, candidates)
    approved = list(dict.fromkeys(row["prefix"] for row in [*removable, *retired]))
    stopped = None
    try:
        # Native uninstall checks formula dependents and may remove only the newest keg.
        for name in dict.fromkeys(row["name"] for row in removable):
            owned = [row for row in removable if row["name"] == name]
            while any(Path(row["prefix"]).exists() for row in owned):
                before = {row["prefix"] for row in owned if Path(row["prefix"]).exists()}
                _invoke(
                    config["brew"],
                    ["uninstall", "--formula", "homebrew/core/" + name],
                    logs=logs,
                )
                if before == {
                    row["prefix"] for row in owned if Path(row["prefix"]).exists()
                }:
                    raise ForgeError(
                        f"Homebrew did not remove the approved kegs of {name}.", code=1
                    )
        # Homebrew has no version-specific uninstall verb. These prefixes are owned,
        # unlinked and unreferenced; their receipts are the native installation index.
        for row in retired:
            prefix = Path(row["prefix"])
            if prefix.exists():
                shutil.rmtree(prefix)
    except (ForgeError, OSError) as exc:
        stopped = exc
    removed = [row for row in candidates if not Path(row["prefix"]).exists()]
    kegs = [prefix for prefix in approved if Path(prefix).exists()]
    file, value = _ownership(config)
    current = _owned_kegs(value)
    stale = [prefix for prefix in value["owned"] if prefix not in current]
    try:
        for prefix in stale:
            value["owned"].pop(prefix)
        if stale:
            write_json(file, value)
    except OSError as exc:
        raise CleanupError(
            "The kegs are deleted, but the shared record of Forge-owned kegs was not updated: "
            f"{exc}" + (f" Cleanup also stopped earlier: {stopped}" if stopped else ""),
            kegs=kegs, records=stale, removed=removed) from exc
    if stopped:
        raise CleanupError(f"Cellar cleanup stopped: {stopped}", kegs=kegs, records=[],
                           removed=removed) from stopped
    write_json(logs / "cellar-cleanup.json", {"removed": removed, "retired": retired})
    return removed


@profile_write_lock
def autoremove(home, *, dry_run=False, progress=None, confirm=None):
    from .env_references import released_roots
    from .package_lifecycle import protect_apps, split_unused

    config = settings(home)

    def hashes(names):
        known = {row["name"]: row.get("hash") for row in current(home)["packages"]}
        return {name: known.get(name) for name in names}

    def release(commit=None):
        """Drop the package roots that no environment needs; their kegs become candidates below."""
        state = current(home)
        released = released_roots(home, state, hashes)
        if not released:
            return [], state["packages"]
        roots = [name for name in state["roots"] if name not in released]
        keep = {row["name"] for row in closure(state["packages"], roots)}
        packages = [row for row in state["packages"] if row["name"] in keep]
        if commit:
            _commit(home, config, roots, packages, commit)
        return released, packages

    def inspect(packages=None):
        _, value = _ownership(config)
        if packages is not None:
            value["references"][str(home.root)] = [row["prefix"] for row in packages]
        references = {
            prefix
            for scope, prefixes in value["references"].items()
            if (Path(scope) / "packages.json").is_file()
            for prefix in prefixes
        }
        candidates = [
            row
            for prefix, row in _owned_kegs(value).items()
            if prefix not in references
        ]
        candidates, kept = split_unused(home, candidates)
        protect_apps(home, {"remove": candidates})
        approved = list(
            {
                row["prefix"]: row
                for row in [
                    *_reclaimable(home, config, candidates),
                    *_retired_kegs(home, config, candidates),
                ]
            }.values()
        )
        return candidates, kept, {"install": [], "rebuild": [], "remove": approved}

    if dry_run:
        recover(home, preview=True)
        released, packages = release()
        _, kept, changes = inspect(packages)
        return {"backend": "homebrew", "dry_run": True, "changes": changes, "kept": kept, "released_roots": released}
    with (
        locked(home),
        operation(home, "autoremove", {}) as (op, result),
        _prefix_lock(config),
    ):
        released, _ = release(op.name)
        candidates, kept, changes = inspect()
        if candidates and confirm is None:
            raise ForgeError(
                "Autoremove requires confirmation.", hint="jforge apt autoremove --yes"
            )
        if confirm:
            confirm(changes)
        removed = _uninstall(home, config, changes["remove"], op)
        result.update(
            backend="homebrew",
            removed=removed,
            kept=kept,
            released_roots=released,
            changes=changes,
            state_committed=True,
            activation=current(home)["activation"],
        )
        return result


def search(home, term):
    if not term or term.startswith("-") or any(char in term for char in ("\n", "\x00")):
        raise ForgeError("Supply a package search term.")
    config = settings(home, allow_unregistered=True)
    output = _invoke(config["brew"], ["search", "--desc", "--formula", term])
    rows = []
    for line in output.splitlines():
        name, separator, description = line.partition(":")
        name = name.strip().removesuffix(" ✔")
        if FORMULA.fullmatch(name):
            rows.append(
                {
                    "name": name,
                    "description": description.strip() if separator else "",
                    "backend": "homebrew",
                }
            )
    return rows


def _resolved_packages(config, roots):
    """Core's published versions and runtime dependency graph for missing kegs."""
    found = {}

    def visit(name, root):
        name = _formula(name)
        _forbid_python(name, root)
        if name in found:
            return
        rows = _info(config, ["--formula", "homebrew/core/" + name])
        if (
            len(rows) != 1
            or rows[0].get("tap") != "homebrew/core"
            or rows[0]["name"] != name
        ):
            raise ForgeError(f"Cannot audit official formula {name}.")
        row = rows[0]
        version = row.get("versions", {}).get("stable")
        if not isinstance(version, str) or not version:
            raise ForgeError(
                f"Homebrew did not report an available version for {name}."
            )
        if revision := row.get("revision", 0):
            version += "_" + str(revision)
        dependencies = list(
            dict.fromkeys(
                [*row.get("dependencies", []), *row.get("recommended_dependencies", [])]
            )
        )
        found[name] = {
            "name": name,
            "version": version,
            "external": False,
            "installed": False,
            "automatic": name not in roots,
            "node": {
                "parameters": {},
                "dependencies": [{"name": dep} for dep in dependencies],
            },
        }
        for dep in dependencies:
            visit(dep, root)

    for name in roots:
        visit(name, name)
    return list(found.values())


def _profile_files(home):
    from .env_instances import DEFAULT_FILES

    files = {}
    for path in (
        home.root / "packages.json",
        home.root / "activate.sh",
        home.root / "metadata.json",
        home.root / "profile.yaml",
        *(home.root / name for name in DEFAULT_FILES),
    ):
        files[path] = path.read_bytes() if path.is_file() else None
    for path in (home.root / "runtime").rglob("*"):
        if path.is_file():
            files[path] = path.read_bytes()
    return files


def _restore_files(home, files):
    from .build_apps import _put

    for file in (home.root / "runtime").rglob("*"):
        if file.is_file() and file not in files:
            file.unlink()
    for file, data in files.items():
        _put(file, data)


def _upgrade_or_rebuild(
    home,
    action,
    requests,
    *,
    dry_run=False,
    timeout=3600,
    jobs=None,
    cache="auto",
    progress=None,
    confirm=None,
):
    if cache != "auto":
        raise ForgeError("Spack cache policies do not apply to Homebrew.")
    config = settings(home)
    names = list(dict.fromkeys(_formula(value) for value in requests))

    def prepare():
        state = current(home)
        selected = {row["name"]: row for row in state["packages"]}
        targets = names or state["roots"]
        if missing := set(targets) - selected.keys():
            raise ForgeError("Packages are not selected: " + ", ".join(sorted(missing)))
        audited = _audit_install(config, targets)
        resolved = _resolved_packages(config, targets)
        native = (
            _brew_transaction(
                config, "upgrade" if action == "upgrade" else "install",
                targets, audited, preview=True,
            )
            if targets
            else ""
        )
        available = {row["name"]: row for row in resolved}
        changes = [
            {**available[name], "previous_version": selected[name]["version"]}
            for name in targets
            if action == "reinstall"
            or available[name]["version"] != selected[name]["version"]
        ]
        if action == "reinstall" and any(
            row["version"] != row["previous_version"] for row in changes
        ):
            raise ForgeError(
                "Homebrew cannot rebuild the selected version from the current formula.",
                hint="Use apt upgrade, or select a versioned native formula.",
            )
        _, ownership = _ownership(config)
        _verified_targets(ownership, available)
        if action == "upgrade":
            from .package_lifecycle import protect_apps

            # Homebrew selects one version of a formula for everybody, and an upgrade also
            # renews the dependencies, so every environment that loads them has to agree.
            protect_apps(home, {"rebuild": [
                {**row, "hash": row["install_id"]} for name, row in selected.items()
                if name in available and available[name]["version"] != row["version"]]})
        if action == "reinstall":
            references = {
                prefix
                for scope, prefixes in ownership["references"].items()
                if scope != str(home.root) and (Path(scope) / "packages.json").is_file()
                for prefix in prefixes
            }
            if any(
                selected[name]["prefix"] not in _owned_kegs(ownership)
                or selected[name]["prefix"] in references
                for name in targets
            ):
                raise ForgeError(
                    "Homebrew rebuilding requires Forge-owned kegs with no other profile references."
                )
            from .package_lifecycle import protect_apps

            protect_apps(
                home,
                {
                    "rebuild": [
                        {**selected[name], "hash": selected[name]["install_id"]}
                        for name in targets
                    ]
                },
            )
        return {
            "backend": "homebrew",
            "roots": state["roots"],
            "packages": state["packages"],
            "targets": targets,
            "resolved_packages": resolved,
            "native_plan": native,
            "audited_dependencies": audited,
            "dry_run": dry_run,
            "changes": {
                "install": [],
                "upgrade": changes if action == "upgrade" else [],
                "rebuild": changes if action == "reinstall" else [],
                "remove": [],
            },
        }

    if dry_run:
        recover(home, preview=True)
        return prepare()
    with (
        locked(home),
        operation(home, action, {"formulae": names, "backend": "homebrew"}) as (
            op,
            result,
        ),
        _prefix_lock(config),
    ):
        plan = prepare()
        write_json(op / "plan.json", plan)
        if any(plan["changes"].values()):
            if confirm is None:
                raise ForgeError(
                    "Homebrew upgrade/rebuilding requires confirmation.",
                    hint="Repeat with --yes after reviewing the plan.",
                )
            confirm(plan["changes"])
        native = _Native(config, str(home.root))
        before = _core_installations(config)
        _, ownership = _ownership(config)
        trusted = _verified_targets(ownership, {row["name"] for row in plan["resolved_packages"]})
        try:
            for row in [*plan["packages"], *plan["resolved_packages"]]:
                native.link(row["name"])
            if action == "reinstall":
                for row in plan["packages"]:
                    if row["name"] in plan["targets"]:
                        native.keep(row["prefix"])
            if plan["targets"]:
                if progress:
                    progress(
                        "Upgrade native Homebrew packages"
                        if action == "upgrade"
                        else "Rebuild native Homebrew packages"
                    )
                native.begin(plan["resolved_packages"])
                with native.recording(before, trusted):
                    _brew_transaction(
                        config, "upgrade" if action == "upgrade" else "reinstall",
                        plan["targets"], plan["audited_dependencies"],
                        timeout=timeout,
                        jobs=jobs,
                        logs=op,
                    )
            packages, native_repairs = _healthy_packages(
                home, config, plan["roots"], op, native, timeout=timeout, jobs=jobs, progress=progress,
            )
            result["native_repairs"] = native_repairs
            state = _commit(home, config, plan["roots"], packages, op.name, native=native)
            result.update({**plan, **state}, state_committed=True)
        except BaseException as exc:
            native.undo(exc)
            raise
        if errors := native.discard():
            # The new state is committed; a leftover backup is only reported.
            result["cleanup_error"] = "\n".join(errors)
            result["note"] = "The profile is updated. The next Homebrew command removes the listed backup."
        return result
