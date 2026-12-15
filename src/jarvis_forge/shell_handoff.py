"""NUL-delimited shell actions on fd 9, separate from stdout and JSON results."""

import os
from pathlib import Path
import sys

from .storage import ForgeError


def requested():
    return os.environ.get("_JFORGE_SHELL_HANDOFF") == "1"


def send(action, argument=""):
    if action not in {"source", "build", "detach", "hook"}:
        raise ValueError(f"Unknown shell handoff action: {action}")
    if "\0" in str(argument):
        raise ValueError("Shell handoff paths cannot contain NUL")
    with open(9, "wb", closefd=False) as stream:
        stream.write(os.fsencode(action) + b"\0" + os.fsencode(argument) + b"\0")
    return True


def for_result(ctx, command, values):
    """Commands decide their shell effect after successful execution, never the hook."""
    if not requested() or ctx.obj.as_json or values.get("dry_run") or ctx.params.get("dry_run"):
        return
    commands = {"env detach", "env use", "env drop", "env repair", "env install", "env upgrade", "env remove",
                "profile use", "profile create"}
    apt_change=command.startswith('apt ') and values.get('state_committed')
    build_change=command in {'build install','build remove','build autoremove','build upgrade'} and values.get('status')=='passed' and not values.get('no_activate')
    if getattr(ctx.obj,'profile_name',None) and os.environ.get('JFORGE_PROFILE_INSTANCE')!=ctx.obj.profile_name and command!='profile use':return
    if command not in commands and not apt_change and not build_change:
        return
    if command == "env repair" and (ctx.params.get("name") or ctx.params.get("shell") is not None):
        return
    base = ctx.obj.user_home or ctx.obj.home
    try:
        if command == "env detach":
            send("detach")
        elif command == "env use":
            send("source", values["path"])
        elif command in {"env drop", "env install", "env upgrade", "env remove"}:
            # Only a change of the selected environment concerns this shell.
            from .env_cli import _current_path
            if values.get("shell") == "pending" and (path := _current_path(base)):
                send("source", path)
        elif command == "env repair" and not ctx.params.get("name") and ctx.params.get("shell") is None:
            send("hook", str(base.root))
        elif (apt_change or build_change) and not _loads_profile(base, values):
            return  # The selected environment does not contain direct requests.
        elif build_change and values.get('activation'):
            send('build' if command=='build install' else 'source',values['activation'])
        elif apt_change:
            _apt(base, values)
        elif command == "profile use" or (
            command == "profile create" and values.get("selected")
        ):
            send("source", values["activation"])
    except (OSError, ValueError, ForgeError) as exc:
        print(f"jforge: Command succeeded. Could not pass the shell activation: {exc}", file=sys.stderr)


def _loads_profile(base, values):
    """Direct apt and build work reaches this shell only while the default environment is selected.

    The entry of an external workspace is the user's own choice, so it still loads.
    """
    from .env_instances import DEFAULT, choice

    if values.get("activation") and Path(values["activation"]).parent.joinpath("build.yaml").is_file():
        return True
    return choice(base)["type"] in {None, DEFAULT}


def _apt(base, values, *, only_current=False):
    activation = values.get("environment_activation")
    if not activation:
        from .environment_registry import show
        activation = show(base, "default", strict=True)["activation"]
    if only_current and os.environ.get("_JFORGE_SHELL_ENTRY") != activation:
        return
    send("source", activation)


HOOK = r'''# Add eval "$(command jforge shell-init)" to your shell startup file.
jforge() {
    local _jf_file _jf_status _jf_action _jf_value _jf_hook
    case $- in
        *i*) ;;
        *) command jforge "$@"; return $? ;;
    esac
    if ! _jf_file=$(mktemp "${TMPDIR:-/tmp}/jforge-shell.XXXXXXXX"); then
        printf '%s\n' 'jforge: Could not prepare shell activation.' >&2
        command jforge "$@"
        return $?
    fi
    if _JFORGE_SHELL_HANDOFF=1 _JFORGE_SHELL_ENTRY="${_JFORGE_ACTIVE_APT_ENTRY-}" command jforge "$@" 9>"$_jf_file"; then
        _jf_status=0
        while IFS= read -r -d '' _jf_action && IFS= read -r -d '' _jf_value; do
            case "$_jf_action" in
                source|build)
                    if source "$_jf_value" >&2; then
                        if [ "$_jf_action" = build ]; then
                            printf '%s\n' 'jforge: Build environment activated.' >&2
                        fi
                    else
                        printf 'jforge: Command succeeded. Could not activate %s\n' "$_jf_value" >&2
                    fi
                    ;;
                detach)
                    if typeset -f _jforge_env_restore >/dev/null 2>&1; then
                        _jforge_env_restore || printf '%s\n' 'jforge: Could not unload the selected environment.' >&2
                    elif typeset -f _jforge_apt_restore >/dev/null 2>&1; then
                        _jforge_apt_restore || printf '%s\n' 'jforge: Could not unload the selected environment.' >&2
                    fi
                    ;;
                hook)
                    _jf_hook=$(command jforge --home "$_jf_value" shell-init) || _jf_hook=''
                    if [ -z "$_jf_hook" ] || ! eval "$_jf_hook"; then
                        printf '%s\n' 'jforge: Could not refresh the shell hook.' >&2
                    fi
                    ;;
                *) printf '%s\n' 'jforge: Ignored an unknown shell activation action.' >&2 ;;
            esac
        done < "$_jf_file"
    else
        _jf_status=$?
    fi
    command rm -- "$_jf_file" 2>/dev/null || :
    return "$_jf_status"
}
_jforge_env_initial=$(command jforge__JFORGE_HOME_ARGS__ env current --path 2>/dev/null) || _jforge_env_initial=''
if [ -n "$_jforge_env_initial" ] && ! source "$_jforge_env_initial" >&2; then
    printf '%s\n' 'jforge: Could not load the selected environment.' >&2
fi
unset _jforge_env_initial
export _JFORGE_HOOK_LOADED=1
'''
