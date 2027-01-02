"""Review and attach a physical project to an installed Factory."""

import argparse
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path, PurePosixPath

import yaml

from factory.git_environment import checkout_environment
from factory.integrations import visibility
from factory.locations import (
    CheckoutIdentity,
    Installation,
    ProjectLocations,
    attach_project,
    installation_lock,
    physical_checkout,
    resolve_project,
)
from factory.project.contracts import Policy, ProjectCommand
from factory.project.profile_io import (
    configured_policy,
    fingerprint,
    load_installed_profile,
    parse_yaml,
    project_path,
    project_skills,
    safe_path,
    sha,
)
from factory.project.profile_rules import project_checks, trusted_local_checks
from factory.review.review_policy import INSTALLED_PROFILE
from factory.runtime.workflow_config import expand_profiles, validate_installed_settings
from factory.runtime.workflow_core import atomic_json, require


def arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--preview", action="store_true", help="Show changes without writing")
    parser.add_argument("--id", help="Stable identifier for a new project profile")
    parser.add_argument("--trust", metavar="SHA256", help="Approve the exact reviewed policy hash")


def _git(root: Path, *args: str) -> bytes:
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", "--no-replace-objects", "--literal-pathspecs", *args],
            cwd=root,
            env={**checkout_environment(), "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
            capture_output=True,
            check=True,
        ).stdout
    except subprocess.SubprocessError:
        raise ValueError(
            "Required committed project Git objects are unavailable locally."
        ) from None


def _head(root: Path) -> str:
    try:
        return _git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    except ValueError:
        raise ValueError(
            "Commit the initial project contents before running project init."
        ) from None


def _inputs(
    root: Path, policy: Policy, *, read_declared: Callable[[str], bytes] | None = None
) -> tuple[list[ProjectCommand], dict[str, str]]:
    hashes = {
        Path(name).relative_to(root).as_posix(): value for name, value in policy["files"].items()
    }
    executables: set[str] = set()
    if setup := policy["data"].get("worktree_setup"):
        executable = PurePosixPath(setup[0])
        if not executable.is_absolute() and "/" in setup[0]:
            executables.add(executable.as_posix())
    checks: list[ProjectCommand] = []
    declared: set[str] = set()
    for check in project_checks(policy["data"]):
        if check["kind"] == "observation":
            continue
        checks.append(check)
        execution = check["execution"]
        argv = execution["argv"]
        declared.update(execution.get("inputs", []))
        if argv and not PurePosixPath(argv[0]).is_absolute() and "/" in argv[0]:
            executables.add((PurePosixPath(execution["cwd"]) / argv[0]).as_posix())
    for name in sorted(declared | executables):
        if read_declared is None or name in executables:
            hashes[name] = sha(project_path(root, name).read_bytes())
        elif name not in hashes:
            hashes[name] = sha(read_declared(name))
    return checks, hashes


def _matches_commit(root: Path, head: str, files: dict[str, str]) -> list[str]:
    from factory.review.review_policy import git_reader

    read = git_reader(root, head, run=_git)
    changed = []
    for name, value in sorted(files.items()):
        accepted = read(name)
        if accepted is None or sha(accepted) != value:
            changed.append(name)
    require(_head(root) == head, "Git HEAD changed during project review. Run project init again.")
    return changed


def _approval_hash(policy: Policy, files: dict[str, str]) -> str:
    return fingerprint(
        {"files": files, "trusted_local_checks": sorted(trusted_local_checks(policy["data"]))}
    )


def _project_policy(installation: Installation, root: Path) -> Policy:
    return configured_policy(installation.method / "factory.yaml", root, installation=installation)


def _trust_record(locations: ProjectLocations) -> Path:
    return safe_path(locations.control_state, "project-trust.json", exists=False)


def _trusted(locations: ProjectLocations, policy: str) -> bool:
    receipt = _trust_record(locations)
    return visibility.receipt_bytes(receipt) == _trust_bytes(policy)


def _trust_bytes(policy: str) -> bytes:
    # The same format as workflow_core.atomic_json for a scalar.
    return f'"{policy}"\n'.encode()


def require_trust(locations: ProjectLocations) -> Policy:
    root = locations.project.checkout.root.directory
    profile = safe_path(root, INSTALLED_PROFILE, exists=False)
    require(profile.is_file(), "Run project init, review and commit the project profile first.")
    head = _head(root)
    policy = _project_policy(locations.installation, root)
    _require_approved_inputs(locations, root, head, policy)
    return policy


def require_run_command_trust(locations: ProjectLocations, approved_base: str) -> None:
    """Verify the retained approval while checking a candidate's command policy and executables."""
    from factory.review.review_policy import git_reader

    root = locations.workspace.root.directory
    read = git_reader(root, approved_base, run=_git)

    def approved_input(name: str) -> bytes:
        content = read(name)
        require(
            content is not None, f"Approved command input is absent from the pinned base: {name}"
        )
        assert content is not None
        return content

    policy = load_installed_profile(locations.installation, root)
    _, hashes = _inputs(root, policy, read_declared=approved_input)
    require(
        _trusted(locations, _approval_hash(policy, hashes)),
        "Project policy or executable command inputs differ from the approval for the pinned base",
    )


def require_worktree_setup(locations: ProjectLocations, base: str, argv: tuple[str, ...]) -> None:
    """Check the exact setup and executable inputs in the bound runtime copy."""
    root = locations.workspace.root.directory
    policy = load_installed_profile(locations.installation, root)
    require(
        tuple(policy["data"].get("worktree_setup", ())) == argv,
        "Worktree setup differs from the approved project policy",
    )
    _require_approved_inputs(locations, root, base, policy)


def _require_approved_inputs(
    locations: ProjectLocations, root: Path, base: str, policy: Policy
) -> None:
    _, hashes = _inputs(root, policy)
    require(
        not _matches_commit(root, base, hashes)
        and _trusted(locations, _approval_hash(policy, hashes)),
        "Project policy or command inputs differ from the approved Git profile. "
        "Review and commit them, then run project init --trust with the new policy hash.",
    )


def _settings(installation: Installation, root: Path) -> dict[str, str]:
    require(
        not root.is_relative_to(installation.home.directory)
        and not installation.home.directory.is_relative_to(root),
        "Use a project checkout separate from the Factory installation.",
    )
    settings = validate_installed_settings(
        parse_yaml((installation.method / "factory.yaml").read_bytes())
    )
    _, defaults = expand_profiles(settings)
    return {PurePosixPath(role).stem: profile for role, profile in defaults.items()}


def _skills(installation: Installation, policy: Policy) -> dict[str, Path]:
    root = installation.method / "skills"
    standard = {
        entry.name: safe_path(root, f"{entry.name}/SKILL.md").parent
        for entry in root.iterdir()
        if entry.is_dir()
    }
    return {**standard, **{name: path.parent for name, path in project_skills(policy).items()}}


def _register(locations: ProjectLocations, policy_hash: str) -> dict[str, str]:
    checkout = locations.project.checkout
    root = checkout.root.directory
    installation = locations.installation
    with installation_lock(installation), visibility.discovery_lock(checkout.git_dir.directory):
        require(resolve_project(installation, root) == locations, "Project changed during init.")
        policy = _project_policy(installation, root)
        _, files = _inputs(root, policy)
        require(
            _approval_hash(policy, files) == policy_hash
            and not _matches_commit(root, _head(root), files),
            "Project policy changed after review. Run project init again.",
        )
        receipt = safe_path(locations.control_state, "skill-links.json", exists=False)
        states = visibility.register_project(
            root, checkout.git_dir.directory, _skills(installation, policy), receipt, write=True
        )
        if not _trusted(locations, policy_hash):
            atomic_json(_trust_record(locations), policy_hash)
        return states


def initialize(installation: Installation, args: argparse.Namespace) -> dict[str, object]:
    try:
        checkout = physical_checkout(Path(args.workspace))
    except (OSError, ValueError) as error:
        raise ValueError("Choose an existing Git checkout root with --workspace.") from error
    root = checkout.root.directory
    require(
        not checkout.linked, "Run project init in the main checkout, outside a linked worktree."
    )
    selected = _settings(installation, root)
    locations = resolve_project(installation, root)
    profile = safe_path(root, INSTALLED_PROFILE, exists=False)
    legacy = root / ".factory/factory.yaml"
    require(
        not (legacy.exists() or legacy.is_symlink()),
        "Legacy checkout installation detected. Use the controlled transition before onboarding.",
    )
    head = _head(root)
    display: dict[str, object] = {
        "project": str(root),
        "local_id": locations.project.local_id if locations is not None else None,
        "method": "current",
        "profiles": selected,
    }
    if not profile.exists():
        return {**display, **_new_profile(checkout, profile, args)}
    require(profile.is_file(), f"Expected a project profile file at {profile}.")
    require(args.id is None, "The existing profile owns the project ID. Remove --id.")
    policy = _project_policy(installation, root)
    commands, files = _inputs(root, policy)
    changed = _matches_commit(root, head, files)
    policy_hash = _approval_hash(policy, files)
    local = sorted(trusted_local_checks(policy["data"]))
    targets = _skills(installation, policy)
    receipt = locations.control_state / "skill-links.json" if locations is not None else None
    states = visibility.register_project(
        root, checkout.git_dir.directory, targets, receipt, write=False
    )
    display.update(
        {
            "policy": INSTALLED_PROFILE,
            "files": sorted(files),
            "checks": commands,
            "trusted_local_checks": local,
            "policy_sha256": policy_hash,
            "skills": states,
            "uncommitted_inputs": changed,
        }
    )
    if changed:
        require(args.trust is None, "Review and commit the listed policy and command inputs first.")
        return {
            **display,
            "status": "review_required",
            "next_action": "Review and commit the listed inputs, then run project init --preview.",
        }
    if args.trust is not None:
        require(
            args.trust == policy_hash, "The reviewed policy hash does not match current inputs."
        )
    trusted = locations is not None and _trusted(locations, policy_hash)
    if args.trust is None and not trusted:
        warning = (
            "Listed trusted_local_checks run as your user in Shared and Worktree. "
            "Project code can access personal files and the network. "
            if local
            else ""
        )
        return {
            **display,
            "status": "trust_required",
            "next_action": (
                f"{warning}Review the commands and run factory project init --trust {policy_hash}."
            ),
        }
    if args.preview:
        return {**display, "status": "preview"}
    _writable(root, checkout.git_dir.directory)
    require(
        "conflict" not in states.values(),
        "Skill discovery collision; examine project init --preview.",
    )
    locations = attach_project(installation, root)
    states = _register(locations, policy_hash)
    return {**display, "status": "ready", "local_id": locations.project.local_id, "skills": states}


def _writable(root: Path, git_dir: Path) -> None:
    require(
        os.access(root, os.W_OK) and os.access(git_dir, os.W_OK),
        "The project is read-only. Select a writable project checkout before onboarding.",
    )


def _new_profile(
    checkout: CheckoutIdentity, path: Path, args: argparse.Namespace
) -> dict[str, object]:
    require(
        args.trust is None, "Create, review and commit the proposed profile before trusting it."
    )
    if args.id is None:
        return {
            "status": "choices_required",
            "next_action": "Choose a stable project ID using factory project init --preview --id ID.",
        }
    require(
        re.fullmatch(r"[a-z][a-z0-9-]*", args.id), "Use a lower-case project ID such as my-app."
    )
    contents = yaml.safe_dump({"factory": "current", "id": args.id})
    if not args.preview:
        _writable(checkout.root.directory, checkout.git_dir.directory)
        path.parent.mkdir(exist_ok=True)
        with path.open("x", encoding="utf-8") as handle:
            handle.write(contents)
    return {
        "status": "preview" if args.preview else "review_required",
        "create": {INSTALLED_PROFILE: contents},
        "next_action": "Review the project check definitions and commit the profile and its inputs.",
    }
