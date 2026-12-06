"""Prepare the verified Git base and receiver in a single remote workspace."""

import json
import re
import time
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from factory.isolated_runs.binding import Binding, overlay_path
from factory.isolated_runs.docker import SCRATCH, WORKSPACE
from factory.isolated_runs.git_archive import _secret_path
from factory.runtime.workspace import BRANCH_PREFIX

if TYPE_CHECKING:
    from factory.isolated_runs.opensandbox import OpenSandboxAdapter, SandboxResource

_CLI = ".factory/tooling/bin/cli"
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
    if not credentials.get("OPENAI_API_KEY"):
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

    checkpoint()
    adapter.call(resource, ("install", "-d", "-m", "700", SCRATCH), cwd="/", checkpoint=checkpoint)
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
    adapter.call(resource, ("test", "-f", config_path))
    from_image = (
        adapter.call(
            resource, ("sh", "-ec", 'if [ -x .factory/.venv/bin/python ]; then printf "yes\\n"; fi')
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
    adapter.write_file(
        resource,
        f"{SCRATCH}/model-env.json",
        json.dumps(credentials).encode(),
        checkpoint=checkpoint,
    )
    began = time.monotonic()
    checkpoint()
    adapter.call(
        resource,
        (
            "/usr/bin/env",
            "PYTHONPATH=.factory/tooling",
            ".factory/.venv/bin/python",
            "-m",
            "factory.isolated_runs.receiver",
            "remote-preflight",
            SCRATCH,
        ),
        timeout=30,
        checkpoint=checkpoint,
    )
    confirmed("profile-check", profile_check_seconds=time.monotonic() - began)
    return timings
