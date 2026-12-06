"""Select a project and capture the inputs of an isolated run."""

import subprocess
import time
import uuid
from pathlib import Path

from factory.database.sqlite.isolated_run_registry import Registry
from factory.git_environment import checkout_environment
from factory.isolated_runs.contracts import (
    Base,
    PullRequestDelivery,
    Request,
    Run,
    WaitSpan,
    graph,
    read_graph,
)
from factory.isolated_runs.delivery import remote_destination
from factory.isolated_runs.hosts import control_key_names, select_host
from factory.isolated_runs.probe_deadline import time_left
from factory.project.profile_io import parse_yaml
from factory.runtime.contracts import Config
from factory.runtime.workflow_config import load_config, validate_settings
from factory.runtime.workflow_core import Invalid, digest, graph_identity, relative, require
from factory.runtime.workspace import controlling_checkout

MEMORY = ".factory/memory/isolated-runs"
LAUNCHER = ".factory/tooling/bin/cli"


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), *args],
        env=checkout_environment(),
        text=True,
        capture_output=True,
        check=False,
        timeout=time_left(),
    )
    require(result.returncode == 0, f"Git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.rstrip("\r\n")


def control_root(workspace: str) -> Path:
    root = Path(workspace).resolve()
    require(controlling_checkout(root) == root, "Use the controlling checkout")
    require(Path(git(root, "rev-parse", "--show-toplevel")).resolve() == root, "Use the Git root")
    return root


def config_location(root: Path, config: str) -> Path:
    path = Path(config)
    if path.is_absolute():
        require(path.is_relative_to(root), "Configuration must belong to the controlling checkout")
        path = path.relative_to(root)
    require(path.is_relative_to(".factory"), "Select a configuration under .factory")
    return relative(root, path.as_posix())


def run_limit(root: Path, config_path: str) -> int:
    return load_config(config_location(root, config_path))["execution"].get("max_parallel_runs", 1)


def overlay_digest(root: Path, config: Config) -> str:
    return graph_identity(overlay_checksums(root, config))


def overlay_checksums(root: Path, config: Config) -> dict[str, str]:
    files = {
        Path(path).relative_to(root).as_posix(): checksum
        for path, checksum in config["_files"].items()
    }
    for folder in ("project", "review-rules"):
        for file in (root / ".factory" / folder).rglob("*"):
            if file.is_file() and "__pycache__" not in file.parts:
                name = file.relative_to(root).as_posix()
                files[name] = digest(relative(root, name).read_bytes())
    if (root / "AGENTS.md").is_file():
        files["AGENTS.md"] = digest(relative(root, "AGENTS.md").read_bytes())
    return files


def _submit(root: Path, path: Path, request: Request) -> Run:
    relative_config = path.relative_to(root).as_posix()
    raw = parse_yaml(path.read_text(encoding="utf-8"))
    require(isinstance(raw, dict), "Invalid controlling configuration")
    assert isinstance(raw, dict)
    execution = raw.get("execution")
    if isinstance(execution, dict):
        # A temporary invalid run limit blocks admission without discarding the request.
        execution.pop("max_parallel_runs", None)
    cfg = validate_settings(raw)["execution"]
    mode = request.mode if request.mode is not None else cfg.get("workspace", "shared")
    if mode not in ("worktree", "container"):
        raise Invalid("Select an isolated mode: worktree or container")
    require(request.host is None or mode == "container", "Sandbox host requires container mode")
    target = select_host(root, request.host) if request.host is not None else None
    container = cfg.get("container")
    image = container["image"] if container is not None else None
    require(mode != "container" or image, "Set execution.container.image in the controlling YAML")
    before = git(root, "rev-parse", "--verify", "HEAD")
    branch = git(root, "branch", "--show-current") or None
    require(
        not git(root, "status", "--porcelain", "--untracked-files=normal"),
        "Isolated runs require a clean checkout",
    )
    require(git(root, "rev-parse", "--verify", "HEAD") == before, "HEAD changed during submission")
    overlay = None
    if not git(root, "ls-files", "--", relative_config):
        require(mode == "container", "Worktree runs require a tracked factory configuration")
        overlay = overlay_digest(root, load_config(path))
    definition = read_graph(path, remote=target is not None)
    credentials = tuple(container.get("credential_env", ())) if container else ()
    auth_file = container.get("codex_auth_file_env") if container else None
    if target is not None:
        require(
            not control_key_names(root).intersection((*credentials, auth_file)),
            "Sandbox control credentials cannot be supplied to the project profile",
        )
    recipient = (
        remote_destination(root, request.delivery.remote).recipient
        if isinstance(request.delivery, PullRequestDelivery)
        else None
    )
    created_at = time.time()
    return Run(
        id="run-" + uuid.uuid4().hex[:12],
        request=request,
        definition=definition,
        definition_sha256=digest(definition.encode("utf-8")),
        config_path=relative_config,
        mode=mode,
        target=target,
        pr_recipient=recipient,
        image=image if mode == "container" else None,
        credential_names=credentials,
        codex_auth_file_env=auth_file,
        overlay_sha256=overlay,
        base=Base(commit=before, branch=branch) if request.predecessor is None else None,
        source_branch=branch,
        predecessor=request.predecessor,
        stage=graph(definition, remote=target is not None).entry,
        created_at=created_at,
        reason="Awaiting admission",
        wait_reason="admission",
        waits=(WaitSpan(reason="admission", began_at=created_at),),
    )


def submit(root: Path, config: str, request: Request) -> Run:
    require(request.key.strip() and request.task.strip(), "Request key and task must not be blank")
    path = config_location(root, config)
    config_path = path.relative_to(root).as_posix()
    registry = Registry(root)
    already = registry.existing(request, config_path)
    if already is not None:
        return already
    return registry.submit(request, config_path, lambda: _submit(root, path, request))


def run_directory(root: Path, run_id: str) -> Path:
    return relative(root, f"{MEMORY}/{run_id}")
