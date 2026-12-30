"""Installed Control profile decisions without a checkout, provider or launcher."""

import asyncio
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
import yaml

from factory.contracts.runs import FactSource, RunAddress
from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs import binding, environment, host, project, service
from factory.isolated_runs.contracts import (
    Base,
    BranchDelivery,
    CollectionGrant,
    DetachedApproval,
    DockerApproval,
    FrozenIntake,
    ObserverReservation,
    Request,
    Run,
)
from factory.isolated_runs.docker import Container
from factory.isolated_runs.hosts import (
    QUALIFICATION_ORIGIN,
    HostTarget,
    SandboxQualificationProfile,
)
from factory.isolated_runs.observation_stream import ObservationError, ObservationRequest
from factory.isolated_runs.opensandbox_contracts import SandboxResource
from factory.isolated_runs.runtime_payload import RuntimePayload
from factory.paths import FACTORY_ROOT
from factory.runtime.contracts import Config, LockedGraph
from factory.runtime.workflow_config import METHOD_CONFIG
from factory.runtime.workflow_core import Invalid, digest, graph_identity

pytestmark = pytest.mark.level("unit")

IMAGE = "sha256:" + "a" * 64
ENDPOINT = "unix:///run/user/1000/docker.sock"
GENERATION = "f" * 64
TARGET = HostTarget(
    name="lab",
    origin=QUALIFICATION_ORIGIN,
    key_env="UNUSED",
    ca_path="stand.pem",
    qualification=SandboxQualificationProfile(exchange_root="/stand", image=IMAGE, image_id=IMAGE),
)
GRAPH: LockedGraph = {
    "nodes": [],
    "tasks": {},
    "agents": {},
    "sources": {},
    "after_archive": "teacher",
}
PAYLOAD = RuntimePayload((), graph_identity(GRAPH), "b" * 64, ("acpx",))


def _run(remote: bool) -> Run:
    definition = (FACTORY_ROOT / "graphs/isolated-run.yaml").read_text(encoding="utf-8")
    request = Request(
        key="fixture", task="d" * 64, mode="container", host=TARGET.name if remote else None
    )
    approval = DetachedApproval(
        generation=GENERATION,
        runtime_sha256=PAYLOAD.sha256,
        owner_policy_sha256="c" * 64,
        integrations=PAYLOAD.integrations,
    )
    return Run(
        id="run-" + "a" * 12,
        request=request,
        definition=definition,
        definition_sha256=digest(definition.encode()),
        intake=FrozenIntake(
            proposal_id=request.task,
            graph=GRAPH,
            graph_sha256=PAYLOAD.graph_sha256,
            policy_sha256=PAYLOAD.policy_sha256,
            source_files={},
        ),
        config_path=METHOD_CONFIG,
        profile_id="fixture",
        collection=CollectionGrant(allowed=False, policy_sha256=approval.owner_policy_sha256),
        mode="container",
        image=IMAGE,
        target=TARGET if remote else None,
        answer_timeout=28800 if remote else None,
        sandbox_approval=approval if remote else None,
        docker_approval=None
        if remote
        else DockerApproval(**approval.model_dump(), endpoint=ENDPOINT),
        base=Base(commit="a" * 40, branch="main"),
        original_head="a" * 40,
        stage="queued",
        created_at=1.0,
    )


@pytest.fixture
def method(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path.resolve() / "factory.yaml"
    settings = yaml.safe_load((FACTORY_ROOT / "factory.example.yaml").read_bytes())
    settings["execution"]["container"] = {"image": IMAGE}
    settings["acpx"] = {
        "command": "/image/acpx",
        "connections": {"image-acp": {"command": "/image/backend", "max_parallel_agents": 1}},
    }
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    locations = SimpleNamespace(installation=SimpleNamespace(method=path.parent))
    monkeypatch.setattr(binding, "sys", SimpleNamespace(platform="linux"))
    for module in project, host, environment:
        monkeypatch.setattr(module, "bound_project_locations", lambda root: locations)
    monkeypatch.setattr(project, "launch_generation", lambda installation: GENERATION)
    monkeypatch.setattr(project, "select_runtime_payload", Mock(return_value=PAYLOAD))
    return path


def test_local_binding_checks_owner_scope_and_generation_before_ready(method: Path) -> None:
    root = method.parent
    grant = Mock(token="e" * 64)
    grant.checkout.root.directory = root
    original = _run(False)
    run = original.model_copy(
        update={
            "request": original.request.model_copy(update={"mode": "worktree"}),
            "mode": "worktree",
            "image": None,
            "docker_approval": None,
            "copy_grant": grant,
            "resource_id": str(root),
            "start_attempt_id": "c" * 32,
        }
    )
    binding.require_installed_local_run(run)
    with pytest.raises(Invalid, match="EXECUTION_ROUTE_UNAVAILABLE"):
        binding.require_installed_local_run(original)

    local = environment.Environment(root, run)
    locations = local.locations
    assert locations is not None
    with (
        patch.object(binding, "copy_grant", return_value=grant) as owner,
        patch.object(service, "launch_generation", return_value=GENERATION) as generation,
        patch.object(Registry, "project_id", return_value="factory") as project_id,
    ):
        expected = local.binding(str(root))
        assert expected.copy_token == grant.token and expected.local_generation == GENERATION
        assert expected.worker_scope is not None
        assert expected.worker_scope.address == RunAddress(factory_id="factory", run_id=run.id)
        assert expected.worker_scope.start_attempt_id == run.start_attempt_id
        assert expected.worker_scope.resource_id == str(root)
        grant.verify.assert_called_once_with()
        generation.assert_called_once_with(locations.installation)
        stale = run.model_copy(update={"private_input": object(), "private_generation": "0" * 64})
        with pytest.raises(Invalid, match="installed generation"):
            binding.receiver_binding(stale, str(root), locations=locations, project_id=project_id)
        owner.return_value = None
        with pytest.raises(Invalid, match="reservation owner"):
            binding.receiver_binding(run, str(root), locations=locations, project_id=project_id)


@pytest.mark.parametrize("remote", [False, True])
def test_non_detached_inputs_rejected_before_host_selection(method: Path, remote: bool) -> None:
    request = _run(remote).request
    with patch.object(project, "select_host") as select, patch.object(project, "git") as git:
        for changes in (
            {"predecessor": "run-" + "0" * 12},
            {"delivery": BranchDelivery(branch="out")},
        ):
            with pytest.raises(Invalid, match="EXECUTION_ROUTE_UNAVAILABLE"):
                project._submit(
                    method.parent, method, request.model_copy(update=changes), request.task
                )
        settings = yaml.safe_load(method.read_bytes())
        for container_fields in (
            {"credential_env": ["UNUSED"]},
            {"codex_auth_file_env": "UNUSED"},
            {"image": "image:latest"},
        ):
            settings["execution"]["container"] = {"image": IMAGE, **container_fields}
            method.write_text(yaml.safe_dump(settings), encoding="utf-8")
            with pytest.raises(Invalid, match="EXECUTION_ROUTE_UNAVAILABLE"):
                project._submit(method.parent, method, request, request.task)
        select.assert_not_called()
        git.assert_not_called()


def test_named_host_requires_the_dedicated_profile(method: Path) -> None:
    request = _run(True).request
    profile = TARGET.qualification
    assert profile is not None
    for changes in (
        {"qualification": None},
        {"ca_path": None},
        {"origin": "https://other.invalid"},
        {"qualification": profile.model_copy(update={"codex_lease": "/unused"})},
        {"qualification": profile.model_copy(update={"image_id": "sha256:" + "b" * 64})},
    ):
        with (
            patch.object(project, "select_host", return_value=TARGET.model_copy(update=changes)),
            patch.object(project, "git") as git,
            pytest.raises(Invalid, match="EXECUTION_ROUTE_UNAVAILABLE"),
        ):
            project._submit(method.parent, method, request, request.task)
        git.assert_not_called()


@pytest.mark.parametrize("remote", [False, True])
def test_admission_preflights_only_the_approved_provider(method: Path, remote: bool) -> None:
    run = _run(remote)
    with (
        patch.object(host, "config_location", return_value=method),
        patch.object(host, "load_config", return_value={"execution": {"max_parallel_runs": 3}}),
        patch.object(host, "load_run_intake") as intake,
        patch.object(host, "read_graph", return_value=run.definition),
        patch("factory.isolated_runs.docker.DockerAdapter") as docker,
        patch("factory.isolated_runs.sandbox_qualification.SandboxQualification") as sandbox,
        patch.object(host, "require_installed_runtime_qualification") as native,
    ):
        control = host.Host(method.parent)
        assert control._run_limit(run) == 3
        assert [call.args[2].policy_sha256 for call in intake.call_args_list] == [
            "b" * 64,
            "c" * 64,
        ]
        assert intake.call_args_list[0].kwargs["detached_runtime"]
        native.assert_not_called()
        if remote:
            sandbox.assert_called_once_with(method.parent, TARGET, TARGET.qualification)
            probe = sandbox.return_value.require_installed_image
            probe.assert_called_once_with(IMAGE)
            docker.assert_not_called()
        else:
            probe = docker.return_value.require_detached_image
            probe.assert_called_once_with(IMAGE, expected_endpoint=ENDPOINT)
            sandbox.assert_not_called()
        probe.side_effect = Invalid("stand unavailable")
        with pytest.raises(Invalid, match="stand unavailable"):
            control._run_limit(run)
        with pytest.raises(Invalid, match="EXECUTION_ROUTE_UNAVAILABLE"):
            binding.require_installed_local_mode(run.mode, remote=remote)


@pytest.mark.parametrize("remote", [False, True])
def test_stale_approval_blocks_retry_admission_and_resume(method: Path, remote: bool) -> None:
    root = method.parent
    run = _run(remote)
    field = "sandbox_approval" if remote else "docker_approval"
    approval = run.detached_approval
    assert approval is not None
    with (
        patch.object(project, "require_owner"),
        patch.object(project, "require_submit_operator"),
        patch.object(project, "config_location", return_value=method),
        patch.object(project, "Registry") as registry,
        patch.object(host, "config_location") as config,
        patch.object(environment, "connection_material") as connection,
        patch.object(environment, "DockerAdapter") as docker,
    ):
        register = Mock(return_value=nullcontext())
        for changes in (
            {field: None},
            {field: approval.model_copy(update={"generation": "9" * 64})},
            {field: approval.model_copy(update={"runtime_sha256": "9" * 64})},
            {"image": "sha256:" + "9" * 64},
            {"credential_names": ("UNUSED",)},
        ):
            candidate = run.model_copy(update=changes)
            registry.return_value.existing.return_value = candidate
            with pytest.raises(Invalid):
                project.submit(root, None, run.request, registration=register)
            with pytest.raises(Invalid):
                host.Host(root)._run_limit(candidate)
            with pytest.raises(Invalid):
                environment.Environment(root, candidate.model_copy(update={"reserved": True}))
        register.assert_not_called()
        config.assert_not_called()
        connection.assert_not_called()
        docker.assert_not_called()


@pytest.mark.parametrize("remote", [False, True])
def test_observation_requires_current_permit_and_identity(method: Path, remote: bool) -> None:
    run = _run(remote)
    source = FactSource(
        address=RunAddress(factory_id="a" * 32, run_id=run.id),
        resource_id="b" * 64,
        generation=PAYLOAD.sha256,
        start_attempt_id="c" * 32,
    )
    request = ObservationRequest(source=source, next_fact=0, lease_ms=1000)
    permit = ObserverReservation(source=source, nonce="1" * 32, no_transfer_authorized=True)
    resource = (
        SandboxResource(source.resource_id, run.id, IMAGE, image_id=IMAGE)
        if remote
        else Container(run.id, source.resource_id, IMAGE, True, "running", None, False)
    )
    run = run.model_copy(
        update={
            "observer_pending": permit,
            "resource_id": source.resource_id,
            "start_attempt_id": source.start_attempt_id,
            "image_id": IMAGE,
            "reserved": True,
        }
    )
    with (
        patch.object(environment, "run_directory", return_value=method.parent),
        patch.object(environment, "Registry") as registry,
        patch.object(environment, "connection_material"),
        patch.object(environment, "sandbox_adapter") as sandbox,
        patch.object(environment, "DockerAdapter") as docker,
        patch.object(environment.Environment, "_docker_runtime"),
        patch.object(environment, "read_binding") as read_binding,
        patch.object(environment.Environment, "binding", return_value=read_binding.return_value),
        patch.object(environment, "pipe_receiver") as pipe,
    ):
        registry.return_value.project_id.return_value = source.address.factory_id
        sandbox.return_value.project_id = source.address.factory_id
        route = environment.Environment(method.parent, run)
        engine = docker.return_value

        async def read(record: bool = True) -> None:
            async with route.open_observation(
                resource, request, record_execution=AsyncMock() if record else None
            ) as reader:
                await reader.receive()

        registry.return_value.get.return_value = run
        with pytest.raises(ObservationError, match="observation-binding"):
            asyncio.run(read(False))
        route.run = run.model_copy(
            update={"observer_pending": permit.model_copy(update={"no_transfer_authorized": False})}
        )
        registry.return_value.get.return_value = route.run
        with pytest.raises(ObservationError, match="observation-binding"):
            asyncio.run(read())
        route.run = run
        registry.return_value.get.return_value = run.model_copy(
            update={"observer_pending": permit.model_copy(update={"nonce": "2" * 32})}
        )
        with pytest.raises(ObservationError, match="observation-binding"):
            asyncio.run(read())
        engine.observation_inspection.assert_not_called()
        if not remote:
            registry.return_value.get.return_value = run
            for inspection in (None, SimpleNamespace(endpoint="unix:///other")):
                engine.observation_inspection.return_value = inspection
                with pytest.raises(ObservationError, match="observation-binding"):
                    asyncio.run(read())
            assert engine.observation_inspection.call_count == 2
        engine.observation_argv.assert_not_called()
        engine.bound_observation_argv.assert_not_called()
        sandbox.return_value.follow_observation.assert_not_called()
        pipe.assert_not_awaited()


@pytest.mark.parametrize("remote", [False, True])
def test_retry_uses_original_provider_and_stops_before_registration(
    method: Path, remote: bool
) -> None:
    run = _run(remote)
    register = Mock(return_value=nullcontext())
    with (
        patch.object(project, "require_owner"),
        patch.object(project, "require_submit_operator"),
        patch.object(project, "config_location", return_value=method),
        patch.object(project, "Registry") as registry,
        patch.object(project, "select_host") as select,
        patch.object(project, "_check_intake_retry"),
        patch.object(project, "load_config"),
        patch("factory.isolated_runs.docker.DockerAdapter") as docker,
        patch("factory.isolated_runs.sandbox_qualification.SandboxQualification") as sandbox,
    ):
        registry.return_value.existing.return_value = run
        probe = (
            sandbox.return_value.require_installed_image
            if remote
            else docker.return_value.require_detached_image
        )
        probe.side_effect = Invalid("provider changed")
        with pytest.raises(Invalid, match="provider changed"):
            project.submit(method.parent, None, run.request, registration=register)
        select.assert_not_called()
        register.assert_not_called()
        if remote:
            sandbox.assert_called_once_with(method.parent, TARGET, TARGET.qualification)
            probe.assert_called_once_with(IMAGE)
        else:
            probe.assert_called_once_with(IMAGE, expected_endpoint=ENDPOINT)


def test_unsupported_acp_connection_rejected_before_host_selection(method: Path) -> None:
    request = _run(True).request
    settings = yaml.safe_load(method.read_bytes())
    settings["acpx"]["connections"]["image-acp"]["args"] = ["unsupported"]
    method.write_text(yaml.safe_dump(settings), encoding="utf-8")
    with (
        patch.object(project, "select_host") as select,
        pytest.raises(Invalid, match="EXECUTION_ROUTE_UNAVAILABLE"),
    ):
        project._submit(method.parent, method, request, request.task)
    select.assert_not_called()


@pytest.mark.parametrize("selection", ["unused", "primary", "escalation", "review"])
def test_only_selected_worker_routes_must_match_the_image(selection: str) -> None:
    graph: LockedGraph = {
        **GRAPH,
        "agents": {"v": {"profile": "verify", "role": "verifier"}},
        "nodes": [
            {"id": "review", "task": "unit", "stage": "review", "depends_on": [], "agent": "v"}
        ],
    }
    profile = {
        "runner": "acpx",
        "model": "test",
        "connection": "image-acp",
        "capabilities": {"read": True, "edit": False, "web": False},
    }
    native = {**profile, "runner": "native"}
    config = cast(
        Config,
        {
            "models": {"test": {"id": "test", "effort": "high"}},
            "profiles": {"verify": dict(profile), "native": native, "review": dict(profile)},
            "_defaults": {"judge": "review", "reviewer": "review"},
        },
    )
    if selection == "primary":
        graph["agents"]["v"]["profile"] = "native"
    elif selection == "escalation":
        config["profiles"]["verify"]["escalation"] = {"to": "native", "after_failed_attempts": 1}
    elif selection == "review":
        config["_defaults"]["judge"] = "native"
    if selection == "unused":
        binding.require_image_workers(graph, config, remote=False)
    else:
        with pytest.raises(Invalid, match="EXECUTION_ROUTE_UNAVAILABLE"):
            binding.require_image_workers(graph, config, remote=False)
