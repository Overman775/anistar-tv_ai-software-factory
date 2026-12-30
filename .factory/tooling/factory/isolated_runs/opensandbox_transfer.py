"""Prepare the verified Git base and receiver in a single remote workspace."""

import io
import json
import re
import tarfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from factory.isolated_runs.binding import Binding, overlay_path
from factory.isolated_runs.docker import RUNTIME, SCRATCH, WORKSPACE
from factory.isolated_runs.git_archive import _secret_path
from factory.isolated_runs.opensandbox_contracts import (
    OpenSandboxCommandError,
    OpenSandboxPolicyError,
    SandboxRuntime,
)
from factory.runtime.workflow_core import Invalid
from factory.runtime.workspace import BRANCH_PREFIX

if TYPE_CHECKING:
    from factory.isolated_runs.opensandbox import OpenSandboxAdapter, SandboxResource

_CLI = ".factory/tooling/bin/cli"
_RUNTIME = f"{SCRATCH}/runtime"
_RUNTIME_PYTHON = "/opt/factory-runtime/bin/python"
_RUNTIME_LOCK = "/opt/factory-runtime/requirements.txt"
_SHA = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_REF = re.compile(r"refs/[a-zA-Z0-9/_-]+")
_MAKE_PARENTS = """\
cd "$1"
shift
for component; do
    test ! -L "$component"
    if [ ! -e "$component" ]; then mkdir -- "$component"; fi
    cd "$component"
done
"""
_CHECKOUT = """\
if [ ! -e .git ]; then git init -q --object-format="$1"; fi
test "$(git rev-parse --show-object-format)" = "$1"
current=$(git rev-parse --verify -q HEAD || :)
if [ -z "$current" ]; then
    git bundle verify "$2"
    test "$(git bundle list-heads "$2")" = "$4 $3"
    git -c core.hooksPath=/dev/null fetch --no-tags --no-write-fetch-head "$2" "$3"
    test "$(git rev-parse --verify "$4^{commit}")" = "$4"
    git -c core.hooksPath=/dev/null checkout -q -B "$6" "$4"
fi
test "$(git rev-parse HEAD)" = "$4"
test "$(git rev-parse 'HEAD^{tree}')" = "$5"
test "$(git branch --show-current)" = "$6"
rm -f -- "$2"
"""
_PREPARE_SCRATCH = """\
test ! -L "$1"
if [ ! -e "$1" ]; then mkdir -m 700 -- "$1"; fi
test -d "$1"
test "$(realpath -e -- "$1")" = "$1"
test "$(stat -c '%u:%a' -- "$1")" = "$(id -u):700"
"""
_CHECK_IMAGE_RUNTIME = """\
test -x "$1" && test -f "$2" && test ! -L "$2"
test "$(sha256sum -- "$2" | cut -d ' ' -f 1)" = "$3"
"""
_INSTALL_RUNTIME = """\
umask 077
archive="$1"
runtime="$2"
mode="$3"
stage=$(mktemp -d -- "$(dirname -- "$runtime")/.runtime.XXXXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
test ! -L "$archive"
tar -xf "$archive" -C "$stage" --no-same-owner --same-permissions
if [ "$mode" = 755 ]; then
    test -z "$(find "$stage" -type f -perm /022 -print -quit)"
    find "$stage" -type d -exec chmod 755 -- {} +
fi
if [ ! -e "$runtime" ]; then mv -nT -- "$stage" "$runtime"; fi
test -d "$runtime"
test "$(realpath -e -- "$runtime")" = "$runtime"
test "$(stat -c '%u:%a' -- "$runtime")" = "$(id -u):$mode"
if [ -d "$stage" ]; then
    diff -qr --no-dereference -- "$stage" "$runtime"
    tar -df "$archive" -C "$runtime"
fi
rm -- "$archive"
"""
_LOADED_RECEIVER = """\
import sys
from pathlib import Path

engine = Path(sys.argv.pop(1))
identity = sys.argv.pop(1)
if (engine.parent / "payload.sha256").read_text(encoding="ascii") != identity:
    raise SystemExit("OpenSandbox Runtime payload identity differs from this start")
sys.path.insert(0, str(engine))
from factory.isolated_runs import receiver

if Path(receiver.__file__).resolve(strict=True) != engine / "factory/isolated_runs/receiver.py":
    raise SystemExit("OpenSandbox Runtime loaded a different receiver")
receiver.main()
"""


def runtime_receiver_command(
    payload_sha256: str, *args: str, installed: bool = False
) -> tuple[str, ...]:
    """Invoke the already-prepared runtime with the pinned, image-owned interpreter."""
    return (
        _RUNTIME_PYTHON,
        "-I",
        "-B",
        "-c",
        _LOADED_RECEIVER,
        f"{RUNTIME if installed else _RUNTIME}/engine",
        payload_sha256,
        *args,
    )


def _runtime_archive(runtime: SandboxRuntime) -> bytes:
    output = io.BytesIO()
    try:
        with tarfile.open(fileobj=output, mode="w") as archive:
            marker = runtime.payload.sha256.encode("ascii")
            identity = tarfile.TarInfo("payload.sha256")
            identity.size, identity.mode = len(marker), 0o600
            archive.addfile(identity, io.BytesIO(marker))
            for entry, data in runtime.payload.verified_files(runtime.installation_root):
                member = tarfile.TarInfo(entry.path)
                member.mode, member.size = entry.mode, len(data)
                archive.addfile(member, io.BytesIO(data))
    except (Invalid, OSError) as exc:
        raise OpenSandboxPolicyError(
            "OpenSandbox Runtime installation payload is unavailable or changed"
        ) from exc
    return output.getvalue()


def _install_runtime(
    adapter: OpenSandboxAdapter,
    resource: SandboxResource,
    runtime: SandboxRuntime,
    archive: bytes,
    checkpoint: Callable[[], None],
    *,
    installed: bool = False,
) -> None:
    checkpoint()
    lock = next(
        (
            entry.sha256
            for entry in runtime.payload.files
            if entry.path == "engine/requirements.txt"
        ),
        None,
    )
    if lock is None:
        raise OpenSandboxPolicyError("OpenSandbox Runtime payload has no dependency lock")
    try:
        adapter.call(
            resource,
            ("sh", "-ec", _CHECK_IMAGE_RUNTIME, "sh", _RUNTIME_PYTHON, _RUNTIME_LOCK, lock),
            cwd="/",
            checkpoint=checkpoint,
        )
    except OpenSandboxCommandError as exc:
        raise OpenSandboxPolicyError(
            "OpenSandbox image lacks the pinned Runtime interpreter or dependency lock"
        ) from exc
    adapter.call(
        resource, ("sh", "-ec", _PREPARE_SCRATCH, "sh", SCRATCH), cwd="/", checkpoint=checkpoint
    )
    path = f"{SCRATCH}/runtime.tar"
    adapter.write_file(resource, path, archive, checkpoint=checkpoint)
    adapter.call(
        resource,
        (
            "sh",
            "-ec",
            _INSTALL_RUNTIME,
            "sh",
            path,
            RUNTIME if installed else _RUNTIME,
            "755" if installed else "700",
        ),
        cwd="/",
        timeout=60,
        checkpoint=checkpoint,
    )
    adapter.call(
        resource,
        runtime_receiver_command(runtime.payload.sha256, "--help", installed=installed),
        cwd="/",
        timeout=30,
        checkpoint=checkpoint,
    )


def install_base(
    adapter: OpenSandboxAdapter,
    resource: SandboxResource,
    bundle: Path,
    *,
    base_commit: str,
    base_tree: str,
    bundle_ref: str,
    config_path: str,
    binding: Binding,
    credentials: dict[str, str],
    checkpoint: Callable[[], None],
    record: Callable[[dict[str, object]], None] | None,
    overlay: Mapping[str, bytes] | None,
    runtime: SandboxRuntime | None,
) -> dict[str, object]:
    config = PurePosixPath(config_path)
    if (
        not _SHA.fullmatch(base_commit)
        or not _SHA.fullmatch(base_tree)
        or len(base_commit) != len(base_tree)
        or not _REF.fullmatch(bundle_ref)
        or config.is_absolute()
        or ".." in config.parts
        or str(config) != config_path
        or binding.config_path != config_path
    ):
        raise ValueError("Invalid pinned OpenSandbox checkout")
    detached = binding.opensandbox_runtime_sha256
    if detached is not None and (
        runtime is None
        or detached != runtime.payload.sha256
        or not binding.opensandbox
        or not binding.sandbox_worker_groups
        or binding.docker_runtime_sha256 is not None
        or overlay is not None
    ):
        raise OpenSandboxPolicyError("OpenSandbox detached preparation differs from its payload")
    if binding.worker_scope is not None and credentials:
        raise ValueError("OpenSandbox Runtime credentials must stay with its qualified supervisor")
    if binding.worker_scope is None and not credentials.get("OPENAI_API_KEY"):
        raise ValueError("Remote Codex requires OPENAI_API_KEY in the approved model credentials")
    for name in overlay or ():
        path = PurePosixPath(name)
        if (
            not overlay_path(name)
            or path.is_absolute()
            or str(path) != name
            or ".." in path.parts
            or _secret_path(name)
            or ".git" in path.parts
            or name.lower() == ".factory/hosts.local.yaml"
            or name.lower().startswith(".factory/ca/")
        ):
            raise ValueError("Remote overlay contains a forbidden path")
    timings: dict[str, object] = {}

    def confirmed(stage: str, **values: object) -> None:
        values["last_preparation_stage"] = stage
        timings.update(values)
        if record is not None:
            record(values)

    if runtime is None:
        checkpoint()
        adapter.call(
            resource, ("install", "-d", "-m", "700", SCRATCH), cwd="/", checkpoint=checkpoint
        )
    else:
        _install_runtime(
            adapter,
            resource,
            runtime,
            _runtime_archive(runtime),
            checkpoint,
            installed=detached is not None,
        )
        confirmed("runtime", runtime_payload_sha256=runtime.payload.sha256)
    adapter.call(resource, ("mkdir", "-p", WORKSPACE), cwd="/", checkpoint=checkpoint)
    archive = f"{SCRATCH}/base.bundle"
    began = time.monotonic()
    checkpoint()
    adapter.upload(resource, bundle, archive, checkpoint=checkpoint)
    adapter.call(
        resource,
        (
            "sh",
            "-ec",
            _CHECKOUT,
            "sh",
            "sha1" if len(base_commit) == 40 else "sha256",
            archive,
            bundle_ref,
            base_commit,
            base_tree,
            f"{BRANCH_PREFIX}{resource.run_id}",
        ),
        timeout=120,
        checkpoint=checkpoint,
    )
    confirmed("checkout", checkout_seconds=time.monotonic() - began, checkout_ready_at=time.time())
    for name, data in sorted((overlay or {}).items()):
        adapter.call(
            resource,
            (
                "sh",
                "-ec",
                _MAKE_PARENTS,
                "sh",
                WORKSPACE,
                *PurePosixPath(name).parts[:-1],
            ),
            cwd="/",
            checkpoint=checkpoint,
        )
        checkpoint()
        adapter.write_file(resource, f"{WORKSPACE}/{name}", data, checkpoint=checkpoint)
    if detached is None:
        adapter.call(resource, ("test", "-f", config_path))
    if runtime is None:
        from_image = (
            adapter.call(
                resource,
                ("sh", "-ec", 'if [ -x .factory/.venv/bin/python ]; then printf "yes\\n"; fi'),
            )
            == "yes\n"
        )
        setup_seconds = None
        if not from_image:
            began = time.monotonic()
            adapter.call(resource, (_CLI, "setup"), timeout=180, checkpoint=checkpoint)
            setup_seconds = time.monotonic() - began
        confirmed("venv", setup_seconds=setup_seconds, venv_ready_from_image=from_image)
        began = time.monotonic()
        adapter.call(resource, (_CLI, "help", "--json"))
        confirmed("environment-check", environment_check_seconds=time.monotonic() - began)
    adapter.verify_egress(resource)
    checkpoint()
    adapter.write_file(
        resource,
        f"{SCRATCH}/start.json",
        binding.model_dump_json().encode(),
        checkpoint=checkpoint,
    )
    checkpoint()
    if credentials:
        adapter.write_file(
            resource,
            f"{SCRATCH}/model-env.json",
            json.dumps(credentials).encode(),
            checkpoint=checkpoint,
        )
    began = time.monotonic()
    checkpoint()
    preflight = (
        (
            "/usr/bin/env",
            "PYTHONPATH=.factory/tooling",
            ".factory/.venv/bin/python",
            "-m",
            "factory.isolated_runs.receiver",
            "remote-preflight",
            SCRATCH,
        )
        if runtime is None
        else runtime_receiver_command(
            runtime.payload.sha256,
            *(("--detached-runtime", detached) if detached is not None else ()),
            "remote-preflight",
            SCRATCH,
            installed=detached is not None,
        )
    )
    adapter.call(resource, preflight, timeout=30, checkpoint=checkpoint)
    confirmed("profile-check", profile_check_seconds=time.monotonic() - began)
    return timings
