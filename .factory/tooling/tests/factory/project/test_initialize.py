"""Exercise project attachment through the downloaded and installed launchers."""

import json
import os
import runpy
import subprocess
from pathlib import Path
from typing import Any

import pytest

from factory.integrations import visibility
from factory.integrations.contracts import load_card
from factory.integrations.graphify import launcher_path, shared_python_path, skill_directory
from factory.locations import Installation, resolve_project
from factory.ocr import isolated_environment
from factory.project.profile_io import (
    configured_policy,
    fingerprint,
    sha,
    snapshot,
    use_project_locations,
)
from tests.factory.integrations.test_install_home import download as download
from tests.factory.integrations.test_install_home import execute
from tests.factory.integrations.test_install_home import offline as offline
from tests.factory.test_locations import git

pytestmark = pytest.mark.level("integration")


def _revision(root: Path) -> None:
    git(root, "add", ".")
    git(root, "commit", "-qm", "Fixture profile")


def _clean(root: Path) -> None:
    result = subprocess.run(
        ["git", "--no-optional-locks", "status", "--porcelain"],
        cwd=root,
        env=isolated_environment(root),
        capture_output=True,
        check=True,
    )
    assert not result.stdout


def _init(factory: Path, env: dict[str, str], root: Path, *args: str) -> Any:
    response, _ = execute(factory, env, "project", "--workspace", str(root), "init", *args)
    return response["result"]


def _approve(factory: Path, env: dict[str, str], root: Path) -> Any:
    review = _init(factory, env, root, "--preview")
    assert review["status"] == "trust_required"
    return _init(factory, env, root, "--trust", review["policy_sha256"])


def test_project_init_registers_locally_and_requires_reviewed_inputs(
    offline: tuple[Path, Path, dict[str, str], Path],
) -> None:
    launcher, home, env, asset = offline
    execute(launcher, env, "install", "--ocr-asset", str(asset))
    factory = home / ".factory/bin/factory"
    a, b, c = (home.parent / name for name in ("Project A", "Project B", "Project C"))
    a.mkdir()
    git(a, "init", "-q", "-b", "main")
    head_error, _ = execute(factory, env, "project", "--workspace", str(a), "init", passes=False)
    assert "Commit the initial project" in str(head_error)
    (a / "README.md").write_text("Fixture\n")
    _revision(a)
    assert _init(factory, env, a)["status"] == "choices_required"
    preview = _init(factory, env, a, "--preview", "--id", "fixture")
    assert not (a / ".factory").exists()
    created = _init(factory, env, a, "--id", "fixture")
    assert created["create"] == preview["create"]
    assert list((home / ".factory/projects").iterdir()) == []
    manifest = a / ".factory/project.yaml"
    review = _init(factory, env, a)
    assert review["uncommitted_inputs"] == [".factory/project.yaml"]
    error, _ = execute(
        factory,
        env,
        "project",
        "--workspace",
        str(a),
        "init",
        "--trust",
        review["policy_sha256"],
        passes=False,
    )
    assert "commit" in str(error)
    _revision(a)
    for clone in (b, c):
        git(a, "clone", "-q", "--local", str(a), str(clone))

    specialist = "factory-project-specialist"
    skill = a / ".factory/skills" / specialist / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(f"---\nname: {specialist}\ndescription: Test only\n---\n")
    manifest.write_text(
        manifest.read_text()
        + f"skills:\n  {specialist}: skills/{specialist}/SKILL.md\n"
        + """
gates:
  - id: fixture-verify
    at: [implement.verify]
    checks:
      - id: fixture-command
        kind: static
        level: slice
        method: Fixture validation
        execution: {argv: [./check.sh], cwd: ., timeout_seconds: 10}
"""
    )
    command = a / "check.sh"
    command.write_text("#!/bin/sh\nexit 0\n")
    command.chmod(0o755)
    _revision(a)
    review = _init(factory, env, a, "--preview")
    assert review["trusted_local_checks"] == ["fixture-command"]
    assert "user" in review["next_action"]
    files = {name: sha((a / name).read_bytes()) for name in review["files"]}
    assert review["policy_sha256"] == fingerprint(
        {"files": files, "trusted_local_checks": ["fixture-command"]}
    )
    refused, _ = execute(
        factory,
        env,
        "project",
        "--workspace",
        str(a),
        "init",
        "--trust",
        fingerprint(files),
        passes=False,
    )
    assert "does not match" in str(refused)
    initial = _approve(factory, env, a)
    assert initial["status"] == "ready"
    assert [check["id"] for check in initial["checks"]] == ["fixture-command"]

    host_names = (".agents", ".claude")
    # An interruption may leave a correct-looking link without a recorded identity.
    # The next write must refuse it, preserve it and leave the first checkout alone.
    link = b / ".agents/skills/factory-implement"
    link.parent.mkdir(parents=True)
    first_link = a / ".agents/skills/factory-implement"
    link.symlink_to(os.readlink(first_link))
    first_identity = first_link.lstat()
    forged = _init(factory, env, b, "--preview")
    args = ("project", "--workspace", str(b), "init", "--trust", forged["policy_sha256"])
    collision, _ = execute(factory, env, *args, passes=False)
    assert "collision" in str(collision)
    assert os.readlink(link) == os.readlink(first_link)
    assert first_link.lstat() == first_identity
    link.unlink()
    second = _approve(factory, env, b)
    assert initial["local_id"] != second["local_id"]
    assert initial["profiles"] == second["profiles"]
    for host in host_names:
        assert (a / host / "skills" / specialist / "SKILL.md").resolve() == skill
        assert not (b / host / "skills" / specialist).exists()
        for project in (a, b):
            standard = project / host / "skills/factory-implement/SKILL.md"
            assert standard.resolve().is_relative_to(home / ".factory/factories/current")
    assert _init(factory, env, a)["local_id"] == initial["local_id"]
    assert first_link.lstat() == first_identity
    _clean(a)
    _clean(b)
    _project_reads(factory, env, a, b, home.parent)

    command.write_text("#!/bin/sh\nexit 1\n")
    _revision(a)
    error, _ = execute(
        factory,
        env,
        "runs",
        "--workspace",
        str(a),
        "propose",
        "--file",
        str(a / "absent"),
        passes=False,
    )
    assert "approved Git profile" in str(error)
    assert not (home / ".factory/projects" / initial["local_id"] / "memory").exists()
    command.write_text("#!/bin/sh\nexit 0\n")
    _revision(a)

    other_home = home.parent / "other user"
    other_home.mkdir()
    other_env = {**env, "HOME": str(other_home)}
    execute(launcher, other_env, "install", "--ocr-asset", str(asset))
    other_factory = other_home / ".factory/bin/factory"
    settings = other_home / ".factory/factories/current/factory.yaml"
    settings.write_text(
        settings.read_text().replace(
            "default_profile: middle-implementer", "default_profile: junior-implementer"
        )
    )
    third = _approve(other_factory, other_env, c)
    assert third["local_id"] not in {initial["local_id"], second["local_id"]}
    assert third["policy_sha256"] == second["policy_sha256"]
    assert (c / ".agents/skills/factory-implement").resolve().is_relative_to(other_home)
    assert third["profiles"]["implementer"] == "junior-implementer"
    assert second["profiles"]["implementer"] == "middle-implementer"
    _clean(c)
    _graphify_discovery(home, a, b, env)


def _graphify_discovery(home: Path, a: Path, b: Path, env: dict[str, str]) -> None:
    """Prove the generated hook honors the installed checkout receipt and physical cwd."""
    install = home / ".factory"
    installed = Installation.installed(install, cli_file=install / "engine/factory/cli.py")
    target = install / "integrations/graphify/installed"
    skill = skill_directory(target)
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Fixture Graphify")
    method = installed.method / "integrations/graphify"
    hook = runpy.run_path(str(method / "hooks/bind_skill.py"))
    hook["write_project_env"](target, target)
    for program in (launcher_path(target), shared_python_path(target)):
        program.parent.mkdir(exist_ok=True)
        program.write_text('#!/bin/sh\nprintf "%s\\n" "$PWD"\n')
        program.chmod(0o755)

    card = load_card(method / "integration.yaml")
    for project in (a, b):
        locations = resolve_project(installed, project)
        assert locations is not None
        with use_project_locations(locations):
            assert visibility.sync(project, "graphify", card, skill)["visible"] is True
        _clean(project)
        assert _init(install / "bin/factory", env, project)["status"] == "ready"
        _clean(project)

    def from_link(discovery: Path, cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "/bin/bash",
                "-c",
                '. "${GRAPHIFY_SKILL_FILE%/*}/scripts/project-env.sh" || exit $?; "$GRAPHIFY_CLI"',
            ],
            cwd=cwd,
            env={**env, "GRAPHIFY_SKILL_FILE": str(discovery)},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    for host in (".agents", ".claude"):
        first = a / host / "skills/graphify/SKILL.md"
        second = b / host / "skills/graphify/SKILL.md"
        for root, discovery in ((a, first), (b, second)):
            result = from_link(discovery, root)
            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == str(root)
        stolen = from_link(first, b)
        assert stolen.returncode != 0
        assert not stolen.stdout
        second.parent.unlink()
        second.parent.symlink_to(os.readlink(first.parent), target_is_directory=True)
        forged = from_link(second, b)
        assert forged.returncode != 0
        assert not forged.stdout

    assert _init(install / "bin/factory", env, b)["status"] == "ready"
    dirty = subprocess.run(
        ["git", "--no-optional-locks", "status", "--porcelain", "--untracked-files=all"],
        cwd=b,
        env=isolated_environment(b),
        capture_output=True,
        check=True,
        text=True,
    )
    assert set(dirty.stdout.splitlines()) == {
        f"?? {host}/skills/graphify" for host in (".agents", ".claude")
    }
    _clean(a)

    powershell = (skill / "scripts/project-env.ps1").read_text()
    assert "project --workspace $GRAPHIFY_PROJECT skill $discovery" in powershell


def _project_reads(factory: Path, env: dict[str, str], a: Path, b: Path, scratch: Path) -> None:
    def read(root: Path, *args: str, passes: bool = True) -> Any:
        result = subprocess.run(
            [str(factory), "project", *args, "--json"],
            env=env,
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
            timeout=25,
        )
        assert (result.returncode == 0) is passes, (result.stdout, result.stderr)
        assert not result.stderr
        return json.loads(result.stdout)

    command = ("context", "--process", "implement", "--audience", "coordinator")
    a_context, b_context = read(a, *command), read(b, *command)
    assert a_context["policy_hash"] != b_context["policy_hash"]
    assert [check["id"] for check in a_context["checks"]] == ["fixture-command"]
    assert b_context["checks"] == []
    task = scratch / "selected task.json"
    task.write_text('{"scope": ["check.sh"]}')
    assert [check["id"] for check in read(a, "checks", str(task))] == ["fixture-command"]
    assert read(b, "checks", str(task)) == []
    _installed_project_help(factory, env, a)
    foreign_config = read(a, "--config", str(b / ".factory/project.yaml"), *command, passes=False)
    assert "selected method settings" in foreign_config["error"]["message"]
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=a, text=True, env=isolated_environment(a)
    ).strip()
    accepted = read(a, "review-policy", "--revision", revision)
    pin = scratch / "review-policy.json"
    pin.write_text(json.dumps(accepted))
    review = (
        "context",
        "--process",
        "code-review",
        "--audience",
        "coordinator",
        "--policy-snapshot",
    )
    assert read(a, *review, str(pin))["policy_hash"] == accepted["sha256"]

    # Change working policy and construct a well-formed snapshot purporting to be from HEAD.
    manifest = a / ".factory/project.yaml"
    original = manifest.read_bytes()
    manifest.write_bytes(original.replace(b"id: fixture", b"id: unreviewed"))
    settings = factory.parent.parent / "factories/current/factory.yaml"
    install = Installation.installed(
        factory.parent.parent, cli_file=factory.parent.parent / "engine/factory/cli.py"
    )
    try:
        working = configured_policy(settings, a, installation=install)
        counterfeited = snapshot(
            working,
            source="git:" + revision,
            documents=accepted["documents"],
            withheld_materials=accepted.get("withheld_materials", []),
        )
        fake = scratch / "fake-review-policy.json"
        fake.write_text(json.dumps(counterfeited))
        rejected = read(a, *review, str(fake), passes=False)
        assert "differs from accepted Git revision" in rejected["error"]["message"]
        assert read(a, "review-policy", "--revision", revision) == accepted
        assert read(a, *review, str(pin))["policy_hash"] == accepted["sha256"]
        assert "approved Git profile" in read(a, *command, passes=False)["error"]["message"]
    finally:
        manifest.write_bytes(original)
    for root in (a, b):
        _clean(root)
        locations = resolve_project(install, root)
        assert locations is not None
        assert not (root / ".factory/diagnostics").exists()
        assert not (locations.control_state / "diagnostics").exists()


def _installed_project_help(factory: Path, env: dict[str, str], root: Path) -> None:
    for action, example_args in (
        ("context", "--process implement --audience coordinator"),
        ("checks", "task.json"),
        ("review-policy", "--revision FULL_COMMIT_SHA"),
    ):
        command = [str(factory), "project", action, "--help"]
        example = f"factory project {action} {example_args}"
        text = subprocess.check_output(command, env=env, cwd=root, text=True, timeout=25)
        assert example in text
        assert ".factory/tooling/bin/cli" not in text
        catalog = json.loads(
            subprocess.check_output([*command, "--json"], env=env, cwd=root, text=True, timeout=25)
        )
        assert catalog["commands"][0]["examples"] == [example]
        assert catalog["commands"][0]["effects"]["may_write"] == []
