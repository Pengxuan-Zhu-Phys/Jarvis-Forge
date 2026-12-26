"""Keep key data on shared storage and provide short, private IPC paths."""

import atexit
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory

from .storage import ForgeError, write_json, write_text


def _fits(home):
    return len(os.fsencode(home / "S.gpg-agent")) < 100


def directory():
    candidates = []
    if os.environ.get("XDG_RUNTIME_DIR"):
        candidates.append(Path(os.environ["XDG_RUNTIME_DIR"]))
    candidates.append(Path("/tmp") / f"jforge-{os.getuid()}")
    for base in candidates:
        if not base.is_absolute() or base.is_symlink():
            continue
        try:
            base.mkdir(mode=0o700, exist_ok=True)
            info = base.stat()
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                continue
            target = base / f"gpg-{os.getpid()}"
            # Reserve room for a private per-keyring alias below this directory.
            if not _fits(target / "xxxxxxxx" / "k"):
                continue
            target.mkdir(mode=0o700, exist_ok=True)
            info = target.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o700
            ):
                continue
            return target
        except OSError:
            continue
    raise ForgeError("No short private socket runtime directory is available.")


def public_keyring(path):
    """Cache trust uses public keys only and never starts a private-key agent.

    Keys, trust DB and configuration remain in the managed shared keyring.
    Even with no-autostart, GnuPG can probe GNUPGHOME/S.gpg-agent when
    the login runtime directory is unavailable on a compute node.
    """
    path = Path(path)
    if path.is_symlink():
        raise ForgeError(f"Managed GnuPG keyring must not be a symbolic link: {path}")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    config = path / "gpg.conf"
    text = config.read_text() if config.is_file() else ""
    if "no-autostart" not in text.splitlines():
        write_text(config, text + "\nno-autostart\n")
    runtime = directory()
    write_json(
        path / "socket.json",
        {
            "schema_version": 1,
            "socket_directory": str(runtime),
            "keyring": str(path),
            "agent_autostart": False,
        },
    )
    return runtime


def configure_spack(gpg):
    path = os.environ.get("SPACK_GNUPGHOME")
    if path:
        runtimes = {}

        def sockets(instance):
            key = str(getattr(instance, "home", path))
            if key not in runtimes:
                runtimes[key] = public_keyring(key)
            return runtimes[key]

        # Metadata-only commands do not touch a keyring or runtime directory.
        gpg.Gpg.socket_dir = property(sockets)
        create = getattr(gpg.Gpg, "_create_gpgfn", None)
        if create is None:
            return
        aliases = {}

        def command(instance, finder):
            # Spack sets GNUPGHOME on both gpg and gpgconf independently of
            # socket_dir. Only shorten that subprocess setting, never the
            # canonical profile path or the location of the trust database.
            executable = create(instance, finder)
            if executable is None:
                return None
            home = Path(instance.home).absolute()
            runtime = sockets(instance)
            if not _fits(home):
                if home not in aliases:
                    scratch = TemporaryDirectory(prefix="", dir=runtime)
                    atexit.register(scratch.cleanup)
                    alias = Path(scratch.name) / "k"
                    if not _fits(alias):
                        raise ForgeError("No short private GnuPG home path is available.")
                    alias.symlink_to(home, target_is_directory=True)
                    aliases[home] = alias
                executable.add_default_env("GNUPGHOME", str(aliases[home]))
            return executable

        gpg.Gpg._create_gpgfn = command
