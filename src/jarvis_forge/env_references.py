"""Packages that only named environments asked for, and when nobody needs them any more.

Removing an environment removes its record, not shared software. The package
request it added stays a root of the profile until `apt autoremove` finds that
no environment and no enabled app loads that package.
"""

from . import app_dependencies


def released_roots(home, state, hashes):
    """Environment roots without a user. `hashes` maps the roots to packages of the state.

    An unreadable record proves nothing, so then every root stays.
    """
    owned = [spec for spec in state.get("environment_roots", []) if spec in state["roots"]]
    if not owned:
        return []
    usage = app_dependencies.usage(home)
    if usage.unknown_packages:
        return []
    packages = {row["hash"]: row for row in state["packages"]}
    wanted = hashes(owned)
    return [spec for spec in owned
            if wanted[spec] not in packages or not usage.of(packages[wanted[spec]])]


def remaining(state, released, hashes):
    """The packages that the other roots still load, for a preview that changes nothing."""
    roots = [spec for spec in state["roots"] if spec not in released]
    if not roots:
        return set()
    return {node["hash"] for node in app_dependencies.closure(state["packages"], hashes(roots).values())[0]}
