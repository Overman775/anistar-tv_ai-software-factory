"""Run the installed Harness against a Local draft using the Codex CLI's permission profile."""

import asyncio
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pydantic_ai.workspaces import CommandResult, WorkspaceCommand

# Use Codex's workspace policy without the host's global temp directory or account.
_PROFILE = (
    'permissions.factory-writer={extends=":workspace",'
    'filesystem={":root"="deny",":minimal"="read",":slash_tmp"="deny",":tmpdir"="write",'
    '":workspace_roots"={"."="write",".factory"="deny",".git"="deny",".codex"="deny"}},'
    "network={enabled=false}}"
)
_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


def _sandbox(
    draft: Path, scratch: Path, search_path: str | None = None
) -> tuple[list[str], dict[str, str]]:
    executable = shutil.which("codex", path=search_path)
    if not executable or os.geteuid() == 0:
        raise ValueError("Pydantic Local tools need codex sandbox under a regular user")
    home = scratch / "cli"
    temp = scratch / "tools"
    home.mkdir(mode=0o700)
    temp.mkdir(mode=0o700)
    env = {"HOME": str(home), "CODEX_HOME": str(home), "TMPDIR": str(temp), "PATH": _PATH}
    prefix = [
        str(Path(executable).resolve()),
        "sandbox",
        "-P",
        "factory-writer",
        "-c",
        _PROFILE,
        "-C",
        str(draft),
        "--",
        "/usr/bin/env",
        "-i",
        f"PATH={_PATH}",
        f"HOME={temp}",
        f"TMPDIR={temp}",
    ]
    return prefix, env


def check_workspace(search_path: str | None = None) -> None:
    """Check the actual Local tool boundary without login or a model request."""
    with tempfile.TemporaryDirectory() as root:
        scratch = Path(root).resolve()
        draft = scratch / "draft"
        draft.mkdir()
        (draft / ".factory").mkdir()
        (draft / ".factory/probe").touch()
        (scratch / "outside").touch()
        prefix, env = _sandbox(draft, scratch, search_path)
        probe = (
            'set -e; echo ok > probe; echo ok > "$TMPDIR/probe"; '
            "if cat .factory/probe || cat ../outside; then exit 1; fi"
        )
        try:
            result = subprocess.run(
                [*prefix, "/bin/sh", "-c", probe],
                cwd=draft,
                env=env,
                timeout=15,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise ValueError("Codex sandbox preflight timed out") from None
        if (
            result.returncode
            or not (draft / "probe").is_file()
            or not (scratch / "tools/probe").is_file()
        ):
            raise ValueError("Codex sandbox cannot enforce the Local writer profile")


class DraftWorkspace:
    """Expose only commands. Harness file operations then cross the same sandbox."""

    def __init__(self, draft: Path, scratch: Path) -> None:
        from pydantic_ai.workspaces import WorkspaceRef

        self._prefix, self._env = _sandbox(draft, scratch)
        self._draft = draft
        self.active: set[int] = set()
        self.ref = WorkspaceRef(provider="codex-sandbox", id=str(draft))

    async def working_dir(self) -> str:
        return str(self._draft)

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> CommandResult:
        from pydantic_ai.workspaces import (
            CommandResult,
            WorkspaceOutputLimitError,
            WorkspaceTimeoutError,
        )

        from factory.isolated_runs.macos_worker import _stop_owned_group

        if shell != isinstance(command, str):
            raise TypeError("Use shell=True only for a shell string")
        if env:
            raise ValueError("Local writer tools cannot override the execution environment")
        argv = ["/bin/sh", "-c", command] if isinstance(command, str) else list(command)

        # Keep the session leader unreaped until the group is stopped, even on success.
        # A shell may return while a background writer still holds its output open.
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            limit = 10 * 1024 * 1024
            with subprocess.Popen(
                [*self._prefix, *argv],
                cwd=self._draft,
                env=self._env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=True,
            ) as child:
                self.active.add(child.pid)
                try:
                    async with asyncio.timeout(timeout):
                        while not os.waitid(
                            os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT
                        ):
                            if out.tell() + err.tell() > limit:
                                raise WorkspaceOutputLimitError(
                                    "Local tool output too large", limit=limit
                                )
                            await asyncio.sleep(0.01)
                except TimeoutError as exc:
                    raise WorkspaceTimeoutError("Local tool timed out") from exc
                finally:
                    try:
                        _stop_owned_group(child)
                    except PermissionError:
                        # Darwin killpg1 excludes zombies and returns EPERM for an empty
                        # group. Only accept it once the unreaped leader has exited.
                        if sys.platform != "darwin" or not os.waitid(
                            os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT
                        ):
                            raise
                    self.active.remove(child.pid)
            out.seek(0)
            err.seek(0)
            stdout = out.read(limit + 1)
            stderr = err.read(max(0, limit + 1 - len(stdout)))
            if len(stdout) + len(stderr) > limit:
                raise WorkspaceOutputLimitError("Local tool output too large", limit=limit)
            return CommandResult(
                exit_code=child.returncode,
                stdout=stdout.decode(errors="replace"),
                stderr=stderr.decode(errors="replace"),
            )


@contextmanager
def private_workspace(operation: str, invocation: Path, draft: Path) -> Iterator[DraftWorkspace]:
    from factory.isolated_runs.macos_worker import _atomic_write

    if (
        draft.resolve(strict=True) != draft
        or not draft.is_dir()
        or (draft / ".factory").is_symlink()
        or not re.fullmatch("[0-9a-f]{64}", operation)
    ):
        raise ValueError("Pydantic requires a private Local worker draft")
    state = draft / ".pydantic-ai-harness"
    if state.exists() or state.is_symlink():
        raise ValueError("Project uses the reserved Harness state directory")
    with tempfile.TemporaryDirectory() as root:
        workspace = DraftWorkspace(draft, Path(root).resolve())
        try:
            yield workspace
        finally:
            if workspace.active:
                raise RuntimeError("Local writer command cessation is unproved")
            if state.exists() or state.is_symlink():
                shutil.rmtree(state)
            _atomic_write(
                invocation / "workspace-stopped", operation.encode("ascii"), create_only=True
            )
