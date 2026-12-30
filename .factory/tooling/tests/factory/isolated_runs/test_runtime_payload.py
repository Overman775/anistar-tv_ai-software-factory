"""Detached runtime selection at the actual installation file boundary."""

import os
from pathlib import Path

import pytest
import yaml

from factory.install_source import OwnedFile
from factory.installation import write_receipt
from factory.isolated_runs.runtime_payload import detached_runtime_settings, select_runtime_payload
from factory.locations import DirectoryIdentity, Installation
from factory.paths import FACTORY_ROOT, LOCAL_METHOD
from factory.runtime.workflow_core import Invalid, digest


@pytest.mark.level("unit")
def test_detached_runtime_settings_exclude_source_location_comments_and_connections() -> None:
    settings = yaml.safe_load((FACTORY_ROOT / "factory.example.yaml").read_bytes())
    settings["telemetry"] = {
        "enabled": True,
        "endpoint": "https://traces.invalid/v1/traces",
        "headers": {"Authorization": "Bearer ${env:HOST_TRACE_MARKER}"},
    }
    settings["logs"] = {
        "enabled": True,
        "endpoint": "https://logs.invalid/v1/logs",
        "headers": {"Authorization": "Bearer ${env:HOST_LOG_MARKER}"},
    }
    settings["acpx"] = {
        "command": "/opt/docker-journey/acpx",
        "connections": {
            "image-acp": {"command": "/opt/docker-journey/backend", "max_parallel_agents": 1},
        },
    }
    settings["source"] = {"kind": "local", "path": "/private/host-checkout"}
    raw = b"# private owner note\n" + yaml.safe_dump(settings).encode()
    selected = detached_runtime_settings(raw)
    assert b"private owner note" not in selected
    assert b"private/host-checkout" not in selected
    assert b".invalid" not in selected and b"HOST_" not in selected
    assert not {"telemetry", "logs"}.intersection(yaml.safe_load(selected))
    settings["telemetry"]["enabled"] = False
    assert detached_runtime_settings(yaml.safe_dump(settings).encode()) == selected
    assert detached_runtime_settings(selected) == selected
    settings["acpx"]["connections"]["image-acp"]["args"] = ["private argument"]
    with pytest.raises(Invalid, match="backend arguments belong to the image"):
        detached_runtime_settings(yaml.safe_dump(settings).encode())


@pytest.mark.level("integration")
@pytest.mark.skipif(os.name != "posix", reason="POSIX installed runtime manifest")
def test_detached_payload_binds_owned_runtime_and_policy_without_local_state(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve() / "installation"
    home.mkdir(mode=0o700)
    method = home / LOCAL_METHOD
    paths = (
        "engine/factory/isolated_runs/receiver.py",
        "engine/factory/isolated_runs/receiver_commands.py",
        "engine/factory/isolated_runs/receiver_driver.py",
        "engine/factory/isolated_runs/receiver_lifecycle.py",
        "engine/factory/isolated_runs/receiver_prepare.py",
        "engine/factory/isolated_runs/receiver_reviews.py",
        "engine/factory/isolated_runs/receiver_read.py",
        "engine/factory/isolated_runs/receiver_records.py",
        "engine/factory/isolated_runs/receiver_transfer.py",
        "engine/factory/isolated_runs/observation_reader.py",
        "engine/factory/isolated_runs/observation_stream.py",
        "engine/factory/isolated_runs/observation_transport.py",
        "engine/requirements.txt",
        "engine/bootstrap.py",
        "factories/current/graphs/implement.yaml",
        "factories/current/integrations/acpx/integration.yaml",
        "factories/current/integrations/ocr/integration.yaml",
    )
    owned = {}
    for name in paths:
        file = home / name
        file.parent.mkdir(parents=True, exist_ok=True)
        data = name.encode()
        file.write_bytes(data)
        file.chmod(0o644)
        owned[name] = OwnedFile(name, 0o644, digest(data))
    for name in (
        "projects/other/state.sqlite3",
        "cache/acpx-package",
        "integrations/acpx/auth.json",
        "factories/current/factory.yaml",
        "bin/.factory-python",
    ):
        file = home / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("private data", encoding="utf-8")
    info = home.stat()
    key = (info.st_dev, info.st_ino)
    write_receipt(
        home,
        {
            "version": 1,
            "origin": {"kind": "fixture"},
            "source_sha256": "a" * 64,
            "home": str(home),
            "directory": key,
            "ready": True,
            "files": owned,
        },
    )
    location = Installation(
        DirectoryIdentity(path=str(home), device=key[0], inode=key[1]),
        home / "engine",
        method,
        False,
    )
    payload = select_runtime_payload(
        location, graph_sha256="b" * 64, policy_sha256="c" * 64, integrations=("acpx",)
    )
    assert {entry.path for entry, _ in payload.verified_files(home)} == set(paths[:-1])
    different = select_runtime_payload(
        location, graph_sha256="b" * 64, policy_sha256="d" * 64, integrations=("acpx",)
    )
    assert payload.sha256 != different.sha256
    detached = tmp_path.resolve() / "detached"
    for entry, content in payload.verified_files(home):
        target = detached / entry.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        target.chmod(entry.mode)
    assert list(payload.verified_files(home)) == list(payload.verified_files(detached))

    for member in paths[1:12]:
        target = detached / member
        original = target.read_bytes()
        target.unlink()
        with pytest.raises(Invalid, match=f"Missing detached runtime member: {member}"):
            list(payload.verified_files(detached))
        target.write_bytes(original)
        target.chmod(owned[member].mode)

    target = detached / paths[0]
    target.write_text("different runtime code", encoding="utf-8")
    with pytest.raises(Invalid, match="Changed detached runtime member"):
        list(payload.verified_files(detached))
    target.unlink()
    target.symlink_to(home / paths[0])
    with pytest.raises(Invalid, match="Invalid detached runtime member"):
        list(payload.verified_files(detached))

    target.unlink()
    target.write_bytes(owned[paths[0]].path.encode())
    extra = target.parent / "injected.py"
    extra.write_text("unowned runtime code", encoding="utf-8")
    with pytest.raises(Invalid, match="Unowned detached runtime member"):
        list(payload.verified_files(detached))
