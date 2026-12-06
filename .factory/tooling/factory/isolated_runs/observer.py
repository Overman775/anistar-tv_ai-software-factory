"""Read a prepared workspace without creating it."""

from factory.isolated_runs.worktree import receiver_command

_WORKSPACE_UNAVAILABLE = "overfactory-observer:workspace-unavailable"
_ENTER_WORKSPACE = """\
if ! cd "$1" 2>/dev/null; then
    printf '%s\\n' "$2"
    exit 0
fi
shift 2
exec "$@"
"""


class ObserverWorkspaceUnavailable(ValueError):
    """The provider is reachable but the prepared workspace cannot be entered."""


def observer_command(workspace: str, control_directory: str) -> tuple[str, ...]:
    argv = receiver_command("observe", control_directory, posix=True, read_only=True)
    return ("sh", "-ec", _ENTER_WORKSPACE, "sh", workspace, _WORKSPACE_UNAVAILABLE, *argv)


def check_observer_output(output: str) -> str:
    if output.strip() == _WORKSPACE_UNAVAILABLE:
        raise ObserverWorkspaceUnavailable("Cannot enter the prepared workspace")
    return output
