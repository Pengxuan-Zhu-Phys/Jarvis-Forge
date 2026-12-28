"""User-owned directories and plain-file records; reads never initialize state."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import uuid


class ForgeError(Exception):
    def __init__(self, message: str, *, code: int = 2, hint: str | None = None, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.hint = hint
        self.details = details or {}  # Extra facts for the JSON error object.


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str, *, root=None) -> str:
    if root is not None:
        from .paths import sequence
        return sequence(root, prefix)
    # A JSON-only project identity, never a physical directory name.
    return uuid.uuid4().hex


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def file_record(path):
    """Digest plus the identity that lets a later check skip an unchanged file."""
    info = path.stat()
    return {
        "sha256": digest(path),
        "stat": [info.st_size, info.st_mtime_ns, info.st_ctime_ns],
    }


def unchanged(path, record):
    """Hash a file only when its size or timestamps differ from the record."""
    if path.is_symlink() or not path.is_file():
        return False
    info = path.stat()
    if record.get("stat") == [info.st_size, info.st_mtime_ns, info.st_ctime_ns]:
        return True
    return digest(path) == record["sha256"]


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ForgeError(f"Cannot read record {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ForgeError(f"Expected a JSON object in {path}.")
    return value


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=".write-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def record_invocation(directory: Path):
    """Keep CLI provenance out of the sealed plan, inputs and reusable evidence."""
    from .cli_request import receipt
    if data := receipt():
        write_json(directory / "invocation.json", data)


def write_request(directory: Path, request: dict):
    record_invocation(directory)
    write_json(directory / "request.json", request)


def write_text(path: Path, content: str, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=".write-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            if mode != 0o600:
                os.fchmod(stream.fileno(), mode)
            stream.write(content)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def identifier(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", value):
        raise ForgeError(f"Invalid identifier: {value!r}.")
    return value


def package_name(value: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9+._-]*", value):
        raise ForgeError(f"Invalid package name: {value!r}.")
    return value


def default_home_file() -> Path:
    """Keep the remembered data root outside every individual Forge home."""
    private = os.environ.get("JFORGE_CONFIG_HOME")
    if private and not Path(private).is_absolute():
        raise ForgeError("JFORGE_CONFIG_HOME must be an absolute path.")
    configured = private or os.environ.get("XDG_CONFIG_HOME")
    base = Path(configured).expanduser() if configured else Path.home() / ".config"
    if not base.is_absolute():
        base = Path.home() / ".config"
    return base / "jarvis-forge" / "default-home.json"


@dataclass(frozen=True)
class ForgeHome:
    root: Path

    @classmethod
    def resolve(cls, explicit: str | None = None, *, read_default: bool = True) -> ForgeHome:
        selected = explicit or os.environ.get("JFORGE_HOME")
        if not selected and read_default:
            preference = default_home_file()
            if preference.exists() or preference.is_symlink():
                hint = "Run jforge init --home /absolute/path to reset the remembered default."
                try:
                    saved = read_json(preference)
                except ForgeError as exc:
                    raise ForgeError(f"Cannot read the remembered Forge home: {preference}", hint=hint) from exc
                selected = saved.get("default_home")
                if (saved.get("schema_version") != 1 or not isinstance(selected, str)
                        or not selected or not Path(selected).is_absolute()):
                    raise ForgeError(f"Invalid remembered Forge home: {preference}", hint=hint)
        return cls(Path(selected or "~/.jarvis-forge").expanduser().resolve())

    def remember_default(self) -> Path:
        """Called by explicit CLI init, never by automatic home initialization."""
        self.require_initialized()
        preference = default_home_file()
        try:
            write_json(preference, {"schema_version": 1, "default_home": str(self.root.resolve())})
        except OSError as exc:
            raise ForgeError(f"Initialized {self.root}, but could not save its default location to {preference}: {exc}",
                             code=1, hint="Fix the user configuration directory permissions and repeat jforge init.") from exc
        return preference

    def paths(self) -> dict:
        if self.root.parent.name == "profiles" or (self.root.name == "tools" and self.root.parent.parent.name == "profiles"):
            names = ('spack', 'pkg', 'operations', 'history', 'cache', 'locks', 'src', 'build', 'apps')
        else:
            names = ('environments', 'suites', 'operations', 'runs', 'comparisons', 'services',
                     'profiles', 'spack', 'cache', 'work', 'locks')
        return {"home": str(self.root), **{n: str(self.root / n) for n in names}}

    def initialize(self) -> dict:
        config = self.root / "config.json"
        if config.exists():
            self.require_initialized()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        for name, path in self.paths().items():
            if name != "home":
                Path(path).mkdir(exist_ok=True, mode=0o700)
        if not config.exists():
            # Exclusive creation also preserves identity under concurrent init.
            try:
                with config.open("x", encoding="utf-8") as stream:
                    os.chmod(config, 0o600)
                    json.dump({"schema_version": 1, "layout_version": 4, "host_id": uuid.uuid4().hex,
                               "created_at": now()}, stream, indent=2)
                    stream.write("\n")
            except FileExistsError:
                pass
        return self.require_initialized()

    def require_initialized(self) -> dict:
        path = self.root / "config.json"
        if not path.exists():
            raise ForgeError(f"Forge home is not initialized: {self.root}",
                             hint=f"jforge --home {self.root} init")
        config = read_json(path)
        if config.get("schema_version") != 1 or not isinstance(config.get("host_id"), str):
            raise ForgeError(f"Invalid Forge home configuration: {path}")
        if config.get('layout_version') != 4:
            raise ForgeError(f'Unsupported Forge layout: {self.root}',hint='Create a fresh Forge home: jforge init --home /path/to/new-forge')
        return config

    def packages(self, name: str | None = None) -> list[dict]:
        if name is not None:
            package_name(name)
        state=self.root/'packages.json'
        active=read_json(state).get('spack',read_json(state).get('homebrew',{})).get('packages',[]) if state.is_file() else []
        records={row['hash'] if 'hash' in row else row['install_id']:row for row in active}
        for file in (self.root/'pkg').glob('*/metadata.json'):
            row=read_json(file)
            if row.get('kind')=='package' and row.get('hash') not in records:
                records[row['hash']]={**row,'active':False,'prefix_exists':file.parent.is_dir()}
        return [row for row in records.values() if name is None or row['name']==name]

    def run_path(self, run_id: str) -> Path:
        identifier(run_id)
        path = self.root / "runs" / run_id
        if not path.is_dir() or not (path / "request.json").is_file():
            raise ForgeError(f"Run not found: {run_id}", hint="jforge history")
        return path

    def show(self, run_id: str) -> dict:
        path = self.run_path(run_id)
        request = read_json(path / "request.json")
        invocation = path / "invocation.json"
        if invocation.is_file() and not invocation.is_symlink():
            request["invocation"] = read_json(invocation)
        final = path / "result.json"
        return {**request, **(read_json(final) if final.exists() else
                              {"status": "unknown", "reason": "No final result recorded."}),
                "path": str(path)}

    def history(self, suite: str | None = None) -> list[dict]:
        records = []
        for path in sorted((self.root / "runs").glob("*/request.json"), reverse=True):
            item = self.show(path.parent.name)
            if suite is None or item.get("suite_id") == suite:
                records.append(item)
        return sorted(records, key=lambda item: (item.get("started_at", ""), item["run_id"]), reverse=True)

