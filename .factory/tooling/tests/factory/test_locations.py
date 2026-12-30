from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from factory.git_environment import checkout_environment
from factory.locations import (
    CheckoutIdentity,
    DirectoryIdentity,
    Installation,
    ProjectBinding,
    _select_project,
    attach_project,
    bind_runtime,
    physical_checkout,
    resolve_project,
    resolve_runtime,
)
from factory.paths import PACKAGE
from factory.runtime.workflow_core import Invalid
from factory.runtime.workspace import controlling_checkout
from tests import CLI


def git(root: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Factory Test",
            "-c",
            "user.email=factory@example.invalid",
            "-c",
            "commit.gpgSign=false",
            *args,
        ],
        env=checkout_environment(),
        check=True,
        capture_output=True,
    )


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = (tmp_path / "first checkout").resolve()
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    profile = root / ".factory" / "project.yaml"
    profile.parent.mkdir()
    profile.write_text("id: same\n", encoding="utf-8")
    git(root, "add", ".factory/project.yaml")
    git(root, "commit", "--no-verify", "-qm", "Fixture")
    return root


def make_installation(home: Path, *, package: bool = False) -> Installation:
    cli = home / "engine" / "factory" / "cli.py"
    if package:
        shutil.copytree(PACKAGE, cli.parent, ignore=shutil.ignore_patterns("__pycache__"))
    else:
        cli.parent.mkdir(parents=True)
        cli.touch()
    method = home / "factories" / "current"
    method.mkdir(parents=True)
    return Installation.installed(home, cli_file=cli)


@pytest.fixture
def installation(tmp_path: Path) -> Installation:
    return make_installation(tmp_path.resolve() / "factory home")


@pytest.mark.level("unit")
def test_lookup_rejects_same_physical_directory_moved_or_owned_by_another_home() -> None:
    home = DirectoryIdentity(path="/factory", device=1, inode=1)
    root = DirectoryIdentity(path="/project", device=1, inode=2)
    git_dir = DirectoryIdentity(path="/project/.git", device=1, inode=3)
    checkout = CheckoutIdentity(root=root, git_dir=git_dir, common_dir=git_dir)
    binding = ProjectBinding(local_id="a" * 32, installation=home, checkout=checkout)
    moved = checkout.model_copy(update={"root": root.model_copy(update={"path": "/moved"})})
    with pytest.raises(Invalid, match="Conflicting or moved"):
        _select_project(home, moved, [binding])
    with pytest.raises(Invalid, match="another installation"):
        _select_project(home.model_copy(update={"inode": 4}), checkout, [binding])


@pytest.mark.level("integration")
def test_same_remote_branch_and_profile_get_independent_state(
    tmp_path: Path, installation: Installation, checkout: Path
) -> None:
    remote = tmp_path / "shared origin"
    git(tmp_path, "clone", "-q", "--bare", str(checkout), str(remote))
    git(checkout, "remote", "add", "origin", str(remote))
    clone = tmp_path / "second checkout"
    git(tmp_path, "clone", "-q", str(remote), str(clone))
    assert resolve_project(installation, checkout) is None
    assert not installation.projects.exists()
    first = attach_project(installation, checkout)
    second = attach_project(installation, clone)
    assert first.control_state != second.control_state
    assert first.workspace.git_dir.physical_key != second.workspace.git_dir.physical_key
    assert resolve_project(installation, checkout) == first
    assert resolve_project(installation, clone) == second
    moved = checkout.rename(tmp_path / "moved checkout")
    with pytest.raises(Invalid, match="Conflicting or moved"):
        resolve_project(installation, moved)
    assert len(list(installation.projects.iterdir())) == 2


@pytest.mark.level("integration")
def test_alias_and_concurrent_first_attach_publish_one_receipt(
    tmp_path: Path, installation: Installation, checkout: Path
) -> None:
    alias = tmp_path / "same checkout"
    try:
        alias.symlink_to(checkout, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Directory symlinks unavailable: {exc}")
    ready = Barrier(2)

    def register(path: Path) -> str:
        command = [
            sys.executable,
            "-E",
            "-s",
            "-B",
            "-c",
            "import sys; from pathlib import Path; "
            "from factory.locations import Installation, attach_project; "
            "home = Path(sys.argv[1]); "
            "installation = Installation.installed(home, cli_file=home / 'engine/factory/cli.py'); "
            "print('ready', flush=True); input(); "
            "print(attach_project(installation, Path(sys.argv[2])).project.local_id)",
            installation.home.path,
            str(path),
        ]
        with subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as job:
            try:
                assert job.stdout is not None
                assert job.stdout.readline().strip() == "ready"
                ready.wait(timeout=10)
                output, error = job.communicate("\n", timeout=10)
                assert job.returncode == 0, error
                return output.strip()
            finally:
                if job.poll() is None:
                    job.kill()
                    job.communicate()

    with ThreadPoolExecutor(max_workers=2) as workers:
        a = workers.submit(register, checkout)
        b = workers.submit(register, alias)
        assert a.result(timeout=15) == b.result(timeout=15)
    assert len(list(installation.projects.glob("*/binding.json"))) == 1
    assert physical_checkout(alias).git_dir == physical_checkout(checkout).git_dir
    assert not list(installation.projects.rglob("*.sqlite3"))


@pytest.mark.level("integration")
def test_managed_link_requires_verified_binding_and_rejects_substitution(
    tmp_path: Path, installation: Installation, checkout: Path
) -> None:
    controller = attach_project(installation, checkout)
    working = tmp_path / "linked checkout"
    git(checkout, "worktree", "add", "-q", "--detach", str(working))
    assert controlling_checkout(working) == checkout
    assert resolve_project(installation, working) is None
    assert physical_checkout(working).common_dir == controller.workspace.git_dir
    assert physical_checkout(working).git_dir != controller.workspace.git_dir
    run_id = "run-" + "a" * 12
    with pytest.raises(Invalid, match="missing binding"):
        resolve_runtime(controller, working, run_id)
    runtime = bind_runtime(controller, working, run_id)
    assert runtime.state_home == controller.control_state / "runs" / run_id
    assert runtime.workspace.root.directory == working
    assert resolve_runtime(controller, working, run_id) == runtime
    assert bind_runtime(controller, working, run_id) == runtime

    impostor = tmp_path / "other linked checkout"
    git(checkout, "worktree", "add", "-q", "--detach", str(impostor))
    marker = working / ".git"
    try:
        link = working / ".replacement"
        link.symlink_to(impostor / ".git")
    except OSError as exc:
        pytest.skip(f"File symlinks unavailable: {exc}")
    link.replace(marker)
    with pytest.raises(Invalid, match="marker is a symlink"):
        resolve_runtime(controller, working, run_id)


@pytest.mark.level("integration")
def test_explicit_cli_selects_its_engine_and_read_only_commands_do_not_attach(
    tmp_path: Path, checkout: Path, installation: Installation
) -> None:
    opt = make_installation(tmp_path.resolve() / "test installation", package=True)
    command = [
        sys.executable,
        "-E",
        "-s",
        "-B",
        "-c",
        "import sys; from pathlib import Path; "
        "sys.path.insert(0, sys.argv[1]); from factory.cli import main; "
        "sys.exit(main(sys.argv[3:], installation_home=Path(sys.argv[2])))",
        str(opt.engine),
    ]

    def invoke(home: Path, *args: str) -> tuple[int, dict[str, object]]:
        proc = subprocess.run(
            [*command, str(home), *args, "--json"],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(installation.engine)},
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode, json.loads(proc.stdout)

    result = subprocess.run(
        [*CLI, "help", "--json"], cwd=tmp_path, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["commands"]
    assert invoke(opt.home.directory, "help")[0] == 0
    assert invoke(installation.home.directory, "help")[0] == 1
    assert invoke(opt.home.directory, "runs", "--workspace", str(checkout), "list") == (
        0,
        {"ok": True, "result": []},
    )
    assert not opt.projects.exists()
    selected = attach_project(opt, checkout)
    preview = ["workflow", "--workspace", str(checkout)]
    selection = ["prepare-workspace", "--dry-run"]
    expected = (
        0,
        {
            "ok": True,
            "result": {
                "mode": "shared",
                "workspace": str(checkout),
                "config": str(opt.method / "factory.yaml"),
                "would_create": False,
            },
        },
    )
    assert invoke(opt.home.directory, *preview, *selection) == expected
    assert (
        invoke(
            opt.home.directory, *preview, "--config", str(opt.method / "factory.yaml"), *selection
        )
        == expected
    )
    assert (
        invoke(
            opt.home.directory,
            *preview,
            "--config",
            str(installation.method / "factory.yaml"),
            *selection,
        )[0]
        == 1
    )
    assert sorted(path.name for path in selected.state_home.iterdir()) == ["binding.json"]
    assert not (checkout / ".factory" / "memory").exists()


@pytest.mark.level("integration")
def test_bootstrap_preflight_needs_only_stdlib(tmp_path: Path) -> None:
    # No site-packages are available before setup installs the locked dependencies.
    result = subprocess.run(
        [
            sys.executable,
            "-E",
            "-S",
            "-B",
            "-c",
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
            "from bootstrap import main; sys.exit(main(['setup', '--help']))",
            str(PACKAGE.parent),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    preflight = subprocess.run(
        [
            sys.executable,
            "-E",
            "-S",
            "-B",
            "-c",
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
            "from factory.database.provider import current_database; "
            "assert not current_database().has_active_workflow(Path.cwd() / '.factory')",
            str(PACKAGE.parent),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert preflight.returncode == 0, preflight.stderr
    assert not (tmp_path / ".factory").exists()


@pytest.mark.level("integration")
def test_case_alias_uses_git_top_level_spelling(checkout: Path, installation: Installation) -> None:
    alias = checkout.with_name(checkout.name.upper())
    if not alias.exists():
        pytest.skip("Case-sensitive filesystem")
    assert alias.samefile(checkout)
    attached = attach_project(installation, checkout)
    assert resolve_project(installation, alias) == attached
    assert attach_project(installation, alias) == attached
    assert len(list(installation.projects.glob("*/binding.json"))) == 1


@pytest.mark.level("integration")
def test_relative_git_backlink_is_checked_from_per_worktree_git_directory(
    tmp_path: Path, checkout: Path, installation: Installation
) -> None:
    usage = subprocess.run(
        ["git", "-C", str(checkout), "worktree", "add", "-h"],
        env=checkout_environment(),
        capture_output=True,
        check=False,
    )
    if b"relative-paths" not in usage.stdout + usage.stderr:
        pytest.skip("Git does not support relative worktree metadata")
    controller = attach_project(installation, checkout)
    working = tmp_path / "relative linked checkout"
    git(checkout, "worktree", "add", "--relative-paths", "-q", "--detach", str(working))
    run_id = "run-" + "c" * 12
    runtime = bind_runtime(controller, working, run_id)
    backlink = runtime.workspace.git_dir.directory / "gitdir"
    assert not Path(backlink.read_text(encoding="utf-8").strip()).is_absolute()
    assert resolve_runtime(controller, working, run_id) == runtime

    # A different existing marker is still a mismatch after resolving the relative path.
    backlink.write_text(
        os.path.relpath(checkout / ".git", backlink.parent) + "\n", encoding="utf-8"
    )
    with pytest.raises(Invalid, match="does not own its checkout marker"):
        resolve_runtime(controller, working, run_id)
