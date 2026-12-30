"""Prepare and address a run-owned Git worktree."""

import os
import subprocess
from pathlib import Path

from factory.git_environment import checkout_environment
from factory.isolated_runs import worktree_input
from factory.isolated_runs.binding import read_binding, read_terminal_intent
from factory.isolated_runs.contracts import Run
from factory.isolated_runs.probe_deadline import time_left
from factory.isolated_runs.project import git, run_directory
from factory.isolated_runs.service import (
    installed_interpreter,
    installed_launch_environment,
    protected_directory,
)
from factory.locations import CheckoutIdentity, ProjectLocations, physical_checkout
from factory.runtime.workflow_core import (
    Invalid,
    digest,
    graph_identity,
    read_json,
    relative,
    require,
)
from factory.runtime.workspace import BRANCH_PREFIX, verify_managed_terminal


class WorktreeOwnershipError(Invalid):
    """The linked checkout does not match the run's registered worktree."""


def location(root: Path, run: Run) -> Path:
    return root.with_name(f"{root.name}-factory-{run.id}")


def task_location(root: Path, run: Run, task: str) -> Path:
    parent = location(root, run)
    return parent.with_name(f"{parent.name}-task-{graph_identity(task)[:24]}")


def _branch(run: Run) -> str:
    return f"{BRANCH_PREFIX}{run.id}"


def _common(root: Path) -> Path:
    return Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()


def inspect(root: Path, run: Run) -> Path | None:
    path = location(root, run)
    if not path.exists() and not path.is_symlink():
        return None
    try:
        if run.private_input is not None:
            _inspect_private(root, path, run)
            return path
        matches = (
            not path.is_symlink()
            and path.is_dir()
            and (path / ".git").is_file()
            and not (path / ".git").is_symlink()
            and _common(root) == _common(path)
            and git(path, "branch", "--show-current") == _branch(run)
            and Path(git(path, "rev-parse", "--show-toplevel")).resolve() == path
        )
    except (OSError, Invalid) as exc:
        raise WorktreeOwnershipError(f"Worktree identity mismatch: {path}") from exc
    if not matches:
        raise WorktreeOwnershipError(f"Worktree identity mismatch: {path}")
    return path


def _inspect_private(root: Path, path: Path, run: Run) -> None:
    captured = run.private_input
    assert captured is not None
    worktree_input.verify_pin(root, captured)
    checkout = verify_linked_detached(root, path)
    if run.copy_grant is not None:
        require(run.copy_grant.checkout == checkout, "Private Worktree reservation changed")
        run.copy_grant.verify()
    head = git(path, "rev-parse", "--verify", "HEAD")
    if head != captured.commit:
        _inspect_terminal(root, path, run, head)


def verify_linked_detached(root: Path, path: Path) -> CheckoutIdentity:
    user = os.geteuid()
    protected_directory(path, user)
    checkout = physical_checkout(path)
    git_dir = checkout.git_dir.directory
    protected_directory(git_dir, user)
    owner = physical_checkout(root)
    require(
        checkout.linked
        and checkout.common_dir == owner.common_dir
        and git_dir.parent == owner.common_dir.directory / "worktrees"
        and git(path, "branch", "--show-current") == "",
        "Private Worktree Git directory or detached HEAD differs",
    )
    return checkout


def _inspect_terminal(root: Path, path: Path, run: Run, head: str) -> None:
    captured = run.private_input
    assert captured is not None
    directory = run_directory(root, run.id) / "receiver"
    binding = read_binding(directory)
    worker = binding.worker_scope
    require(
        run.copy_grant is not None
        and binding.copy_token == run.copy_grant.token
        and binding.run_id == run.id
        and binding.mode == "worktree"
        and binding.workspace == str(path)
        and binding.runtime_sha256 == (run.intake.graph_sha256 if run.intake else None)
        and binding.local_generation == run.private_generation
        and binding.base_sha == captured.commit
        and binding.review_policy_base_sha == captured.preview.head
        and binding.terminal_authority == run.terminal_authority
        and worker is not None
        and worker.address.run_id == run.id
        and worker.resource_id == str(path)
        and worker.start_attempt_id == run.start_attempt_id,
        "Private Worktree terminal binding differs from the reservation",
    )
    intent = read_terminal_intent(directory, binding)
    require(
        intent is not None
        and intent.commit == head
        and (run.result is None or run.result.accepted_sha in (None, head)),
        "Private Worktree HEAD differs from the pinned base or authorized result",
    )
    assert intent is not None
    verify_managed_terminal(path, binding, intent)


def materialize_supplemental(root: Path, workspace: Path, run: Run) -> None:
    write_supplemental(root, workspace, run)
    captured = run.private_input
    assert captured is not None
    worktree_input.verify_checkout(workspace, captured)


def write_supplemental(root: Path, workspace: Path, run: Run) -> None:
    captured = run.private_input
    assert captured is not None
    for index, entry in enumerate(captured.preview.supplemental):
        data = read_json(run_directory(root, run.id) / f"input-{index}.json")
        require(isinstance(data, str), "Private Worktree supplemental receipt changed")
        content = bytes.fromhex(data)
        require(digest(content) == entry.sha256, "Private supplemental content changed")
        destination = relative(workspace, entry.path)
        if destination.exists():
            worktree_input.read_supplemental(workspace, entry)
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(
            os.open(destination, flags, 0o700 if entry.executable else 0o600), "wb"
        ) as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        worktree_input.read_supplemental(workspace, entry)


def verify_setup_checkout(root: Path, path: Path, run: Run) -> None:
    """Recheck the physical reservation and exact prepared inputs at the setup boundary."""
    grant = run.copy_grant
    require(
        run.mode == "worktree"
        and grant is not None
        and grant.checkout.linked
        and grant.checkout.root.directory == path
        and grant.checkout.git_dir.directory.parent
        == grant.checkout.common_dir.directory / "worktrees"
        and inspect(root, run) == path,
        "Setup needs the reserved linked Worktree",
    )
    assert grant is not None and run.base is not None
    grant.verify()
    require(
        git(path, "--no-replace-objects", "rev-parse", "--verify", "HEAD") == run.base.commit,
        "Setup Worktree HEAD differs from the pinned base",
    )
    if run.private_input is not None:
        worktree_input.verify_checkout(path, run.private_input)
        extra = {entry.path for entry in run.private_input.preview.supplemental}
        untracked = set(git(path, "ls-files", "--others", "-z").split("\0")) - {""}
        require(untracked == extra, "Setup Worktree has unapproved supplemental inputs")
        return
    entries = git(path, "-c", "core.fsmonitor=false", "ls-files", "-v", "-z").split("\0")
    require(
        all(not entry or entry.startswith("H ") for entry in entries),
        "Setup Worktree index hides tracked inputs",
    )
    require(
        not git(
            path,
            "--no-replace-objects",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
            "-c",
            "core.filemode=true",
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--ignored=matching",
        ),
        "Setup Worktree differs from the pinned clean checkout",
    )


def create(root: Path, run: Run) -> Path:
    require(run.base is not None, "Run needs a pinned base")
    assert run.base is not None
    if existing := inspect(root, run):
        require(git(existing, "rev-parse", "HEAD") == run.base.commit, "Worktree base mismatch")
        return existing
    path = location(root, run)
    if run.private_input is None:
        git(root, "worktree", "add", "-b", _branch(run), "--", str(path), run.base.commit)
    else:
        worktree_input.create_detached(root, run.private_input, path)
    result = inspect(root, run)
    assert result is not None
    return result


def call(
    root: Path, argv: tuple[str, ...], *, detach: bool = False, installed: bool = False
) -> str:
    env = installed_launch_environment(root) if installed else checkout_environment()
    if detach:
        process = subprocess.Popen(
            argv,
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return str(process.pid)
    process_result = subprocess.run(
        argv,
        cwd=root,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=time_left(),
    )
    require(
        process_result.returncode == 0,
        f"Worktree {argv[0]} failed: {process_result.stderr.strip() or process_result.stdout.strip()}",
    )
    return process_result.stdout


def prepare(root: Path, profile_check: tuple[str, ...]) -> dict[str, object]:
    raise Invalid(f"Worktree setup requires the installed Factory receiver: {root}")


def receiver_command(
    action: str, path: str, *extra: str, posix: bool = False, read_only: bool = False
) -> tuple[str, ...]:
    python = (
        ".factory/.venv/Scripts/python.exe"
        if os.name == "nt" and not posix
        else ".factory/.venv/bin/python"
    )
    return (
        "/usr/bin/env",
        "PYTHONPATH=.factory/tooling",
        python,
        *(("-B",) if read_only else ()),
        "-m",
        "factory.isolated_runs.receiver",
        action,
        path,
        *extra,
    )


def installed_receiver_command(
    locations: ProjectLocations,
    generation: str,
    action: str,
    directory: Path,
    *extra: str,
    verify_origin: bool = False,
) -> tuple[str, ...]:
    installation = locations.installation
    return (
        str(installed_interpreter(installation)),
        "-I",
        "-B",
        "-c",
        (
            _READ_RECEIVER
            if verify_origin
            else "import sys; sys.path.insert(0, sys.argv.pop(1)); "
            "from factory.isolated_runs.receiver import main; main()"
        ),
        str(installation.engine),
        "--installation-home",
        str(installation.home.directory),
        "--owner-root",
        str(locations.project.checkout.root.directory),
        "--local-id",
        locations.project.local_id,
        "--generation",
        generation,
        action,
        str(directory),
        *extra,
    )


_READ_RECEIVER = """\
import sys
from pathlib import Path

engine = Path(sys.argv.pop(1)).absolute()
for name in ("factory/__init__.py", "factory/isolated_runs/__init__.py",
             "factory/isolated_runs/receiver.py"):
    member = engine / name
    if not member.is_file() or member.resolve(strict=True) != member:
        raise SystemExit("Observation requires its bound engine")
sys.path.insert(0, str(engine))
from factory.isolated_runs import receiver

if Path(receiver.__file__).resolve(strict=True) != engine / "factory/isolated_runs/receiver.py":
    raise SystemExit("Observation loaded a different receiver")
receiver.main()
"""


def source_observation_command(path: str, *extra: str) -> tuple[str, ...]:
    return (
        ".factory/.venv/bin/python",
        "-I",
        "-B",
        "-c",
        _READ_RECEIVER,
        ".factory/tooling",
        "observe",
        path,
        *extra,
    )
