"""An installed receiver binds its profile and store to one fresh checkout proof."""

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from factory import locations
from factory.database.sqlite.adapter import (
    project_store,
    use_detached_store,
    use_installed_project,
    workflow_database_path,
)
from factory.locations import (
    ProjectLocations,
    attach_project,
    bind_runtime,
    copy_grant,
    resolve_project,
    resolve_runtime,
)
from factory.project.profile_io import (
    bound_project_locations,
    use_detached_project,
)
from factory.runtime.workflow_core import Invalid
from tests.factory.test_locations import checkout as checkout
from tests.factory.test_locations import git, make_installation

pytestmark = pytest.mark.level("integration")


@pytest.fixture
def runtime(checkout: Path) -> ProjectLocations:
    control = attach_project(make_installation(checkout.parent / "home"), checkout)
    workspace = checkout.parent / "linked"
    git(checkout, "worktree", "add", "-q", "--detach", str(workspace))
    return bind_runtime(control, workspace, "run-000000000001")


@pytest.mark.skipif(os.name != "posix", reason="Installed Local copy grants require POSIX")
def test_installed_scope_authenticates_each_checkout_once_per_entry(
    runtime: ProjectLocations,
) -> None:
    root = runtime.project.checkout.root.directory
    workspace = runtime.workspace.root.directory
    run_id = runtime.run_id
    assert run_id is not None
    grant = copy_grant(runtime, runtime.workspace, run_id)
    assert grant.acquire()
    try:
        with patch.object(subprocess, "run", wraps=subprocess.run) as commands:
            control = resolve_project(runtime.installation, root)
            assert control is not None
            with use_installed_project(control):
                assert bound_project_locations(root) == project_store(root) == control
                grant.verify()
            selected = resolve_runtime(control, workspace, run_id)
            with use_installed_project(selected):
                assert bound_project_locations(workspace) == project_store(workspace) == runtime
                assert workflow_database_path(workspace).is_relative_to(runtime.state_home)
                assert workflow_database_path(root, control=True).is_relative_to(control.state_home)
        calls = [c.args[0] for c in commands.call_args_list if c.args[0][0] == "git"]
        assert [Path(argv[argv.index("-C") + 1]) for argv in calls] == [
            root,
            root,
            workspace,
            root,
            workspace,
            root,
            workspace,
        ]
        assert project_store(root) is bound_project_locations() is None
    finally:
        grant.release()


@pytest.mark.parametrize("record", ["control", "runtime", "marker", "backlink"])
def test_identical_replacement_during_git_cannot_bind_a_profile(
    runtime: ProjectLocations, record: str
) -> None:
    workspace = runtime.workspace.root.directory
    path = {
        "control": runtime.control_state / "binding.json",
        "runtime": runtime.state_home / "binding.json",
        "marker": workspace / ".git",
        "backlink": runtime.workspace.git_dir.directory / "gitdir",
    }[record]

    def replace(control: ProjectLocations, root: Path, run_id: str) -> ProjectLocations:
        verified = resolve_runtime(control, root, run_id)
        other = path.with_name("replacement")
        other.write_bytes(path.read_bytes())
        other.replace(path)
        return verified

    with (
        patch.object(locations, "resolve_runtime", replace),
        pytest.raises(Invalid, match="Storage authority changed"),
        use_installed_project(runtime),
    ):
        pytest.fail("A changed binding was accepted")
    assert project_store(workspace) is bound_project_locations() is None
    with use_installed_project(runtime):
        assert project_store(workspace) == bound_project_locations(workspace) == runtime


@pytest.mark.skipif(os.name != "posix", reason="Detached storage requires POSIX ownership")
def test_nested_and_detached_scopes_cannot_mix_installations(runtime: ProjectLocations) -> None:
    workspace = runtime.workspace.root.directory
    root = runtime.project.checkout.root.directory
    control = resolve_project(runtime.installation, root)
    assert control is not None
    with use_installed_project(control):
        with (
            pytest.raises(ValueError, match="Conflicting project location"),
            use_installed_project(runtime),
        ):
            pytest.fail("A nested Runtime replaced the Control selection")
        assert project_store(root) == bound_project_locations(root) == control
    with (
        use_detached_project(runtime.installation, workspace),
        pytest.raises(ValueError, match="Conflicting detached project"),
        use_installed_project(runtime),
    ):
        pytest.fail("A detached profile accepted an installed selection")
    scratch = root.parent / "scratch"
    scratch.mkdir(mode=0o700)
    with (
        use_detached_store(runtime.installation, workspace, scratch),
        pytest.raises(Invalid, match="Conflicting detached storage"),
        use_installed_project(runtime),
    ):
        pytest.fail("A detached store accepted an installed selection")
    assert project_store(root) is bound_project_locations() is None
