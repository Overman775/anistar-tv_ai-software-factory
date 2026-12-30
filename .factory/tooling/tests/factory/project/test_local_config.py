"""Exercise the split settings and project policy without starting a runner."""

from pathlib import Path
from typing import cast

import pytest
import yaml
from examples.example_workflow import proposal

from factory.graphs.definition import load as load_definitions
from factory.locations import Installation
from factory.paths import FACTORY_ROOT
from factory.project.profile_rules import check_task, required_checks
from factory.runtime.contracts import Config, GraphTopology, State
from factory.runtime.workflow_config import check_config, freeze_project, load_config
from factory.runtime.workflow_core import Invalid, digest
from factory.tasks.contracts import TaskSelection
from factory.yaml_checks import copy_bundle

pytestmark = pytest.mark.level("integration")


def installation_at(root: Path) -> Installation:
    method = root / "factories/current"
    method.mkdir(parents=True)
    copy_bundle(FACTORY_ROOT, method)
    engine = root / "engine"
    (method / "tooling").rename(engine)
    settings = (FACTORY_ROOT / "factory.example.yaml").read_bytes()
    (method / "factory.yaml").write_bytes(settings)
    return Installation.installed(root, cli_file=engine / "factory/cli.py")


@pytest.fixture
def installed(tmp_path: Path) -> Installation:
    return installation_at(tmp_path / "install")


def project_at(root: Path, body: str = "factory: current\nid: minimal\n") -> Path:
    manifest = root / ".factory/project.yaml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(body)
    return manifest


def test_minimal_project_pins_engine_method_and_optional_instructions(
    installed: Installation, tmp_path: Path
) -> None:
    manifest = project_at(tmp_path / "app")
    workspace = manifest.parent.parent
    settings = installed.method / "factory.yaml"
    config = load_config(settings, installation=installed, workspace_root=workspace)
    graph = cast(GraphTopology, proposal())
    frozen = freeze_project(config, graph, workspace)
    assert frozen["execution"]["workspace"] == "shared"
    assert frozen["_project"]["files"].keys() == {str(manifest)}
    assert str(installed.engine / "factory/runtime/workflow_config.py") in frozen["_files"]
    assert str(installed.method / "workflow/router.md") in frozen["_files"]
    assert not (installed.method / "tooling").exists()
    assert list(workspace.rglob("*")) == [manifest.parent, manifest]
    agents = workspace / "AGENTS.md"
    assert frozen["_absent_project_documents"] == [str(agents)]
    agents.write_text("New project instructions")
    with pytest.raises(Invalid, match="Project file appeared"):
        freeze_project(frozen, graph, workspace)


def state_for(installed: Installation, config: Config, graph: GraphTopology) -> State:
    return cast(
        State,
        {
            "config": config,
            "graph": graph,
            "definitions": load_definitions(installed.method / "graphs", "implement"),
        },
    )


def test_project_freeze_and_validation_refuse_foreign_workspace(
    installed: Installation, tmp_path: Path
) -> None:
    first = project_at(tmp_path / "a").parent.parent
    second = project_at(tmp_path / "b").parent.parent
    foreign = second / "AGENTS.md"
    foreign.write_text("Instructions for another project")
    settings = installed.method / "factory.yaml"
    config = load_config(settings, installation=installed, workspace_root=first)
    graph = cast(GraphTopology, proposal())

    with pytest.raises(Invalid, match="Workspace differs from the pinned project"):
        freeze_project(config, graph, second)

    frozen = freeze_project(config, graph, first)
    state = state_for(installed, frozen, graph)
    check_config(state)
    frozen["_project_documents"] = {str(foreign): digest(foreign.read_bytes())}
    frozen["_documents"][str(foreign)] = foreign.read_text()
    with pytest.raises(Invalid, match="outside the pinned project"):
        check_config(state)


def test_active_validation_keeps_bound_models_and_rejects_other_drift(
    installed: Installation, tmp_path: Path
) -> None:
    workspace = project_at(tmp_path / "app").parent.parent
    settings = installed.method / "factory.yaml"
    config = load_config(settings, installation=installed, workspace_root=workspace)
    graph = cast(GraphTopology, proposal())
    frozen = freeze_project(config, graph, workspace)
    state = state_for(installed, frozen, graph)
    check_config(state)

    data = yaml.safe_load(settings.read_bytes())
    data["models"]["sol"]["id"] = "new-model"
    settings.write_text(yaml.safe_dump(data))
    check_config(state)
    assert frozen["models"]["sol"]["id"] != "new-model"
    assert (
        load_config(settings, installation=installed, workspace_root=workspace)["models"]["sol"][
            "id"
        ]
        == "new-model"
    )

    accepted_model_update = settings.read_bytes()
    data["execution"]["workspace"] = "worktree"
    settings.write_text(yaml.safe_dump(data))
    with pytest.raises(Invalid, match="configuration/tooling drift"):
        check_config(state)

    settings.write_bytes(accepted_model_update)
    tooling = installed.engine / "factory/cli.py"
    with tooling.open("a") as file:
        file.write("\n# changed tooling\n")
    with pytest.raises(Invalid, match="configuration/tooling drift"):
        check_config(state)


def test_project_policies_stay_distinct_and_new_loads_see_new_model_settings(
    installed: Installation, tmp_path: Path
) -> None:
    def profile(project: str) -> str:
        return f"""factory: current
id: {project}
gates:
  - id: verify
    at: [implement.verify]
    checks:
      - id: lint-{project}
        kind: static
        level: slice
        method: Lint source
        execution: {{argv: [lint-{project}], cwd: ".", timeout_seconds: 1}}
"""

    first = project_at(tmp_path / "a", profile("app-a")).parent.parent
    second = project_at(tmp_path / "b", profile("app-b")).parent.parent
    settings = installed.method / "factory.yaml"
    a = load_config(settings, installation=installed, workspace_root=first)
    b = load_config(settings, installation=installed, workspace_root=second)
    assert a["models"] == b["models"]
    assert a["_project"]["hash"] != b["_project"]["hash"]
    task: TaskSelection = {"scope": ["app.py"], "required_checks": []}
    assert [c["id"] for c in required_checks(a["_project"]["data"], task)] == ["lint-app-a"]
    assert [c["id"] for c in required_checks(b["_project"]["data"], task)] == ["lint-app-b"]
    with pytest.raises(ValueError, match="mandatory check: lint-app-a"):
        check_task(a["_project"]["data"], task)

    colleague = installation_at(tmp_path / "colleague")
    old_model = a["models"]["sol"]["id"]
    data = yaml.safe_load(settings.read_bytes())
    data["models"]["sol"]["id"] = "new-model"
    data["source"] = {
        "kind": "git",
        "repository": "https://example.invalid/repo",
        "revision": "a" * 40,
    }
    settings.write_text(yaml.safe_dump(data))
    for workspace in (first, second):
        configured = load_config(settings, installation=installed, workspace_root=workspace)
        assert configured["models"]["sol"]["id"] == "new-model"
    assert a["models"]["sol"]["id"] == b["models"]["sol"]["id"] == old_model
    separate = load_config(
        colleague.method / "factory.yaml", installation=colleague, workspace_root=second
    )
    assert separate["models"]["sol"]["id"] == old_model


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("id: example\n", "missing factory selector"),
        ("factory: other\nid: example\n", "factory"),
        ("factory: current\nid: example\nmodels: {}\n", "extra field"),
        ("factory: current\nid: example\ngate_files: [missing.yaml]\n", "missing.yaml"),
        (
            """factory: current
id: example
rules:
  coordinator:
    - {id: escape, project_file: ../escape.md}
""",
            "relative",
        ),
        (
            """factory: current
id: example
documents: {guide: {path: GUIDE.md}}
""",
            "GUIDE.md",
        ),
    ],
)
def test_invalid_project_inputs(
    installed: Installation, tmp_path: Path, body: str, message: str
) -> None:
    workspace = project_at(tmp_path / "app", body).parent.parent
    with pytest.raises(Invalid, match=message):
        load_config(
            installed.method / "factory.yaml", installation=installed, workspace_root=workspace
        )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("project", "/tmp/another/.factory/project.yaml", "extra field"),
        ("telemetry", {"headers": {"Authorization": "Bearer test-value"}}, "environment variables"),
        (
            "source",
            {
                "kind": "git",
                "repository": "https://user:pass@example.invalid/repo",
                "revision": "a" * 40,
            },
            "credential-free",
        ),
        (
            "source",
            {"kind": "git", "repository": "https://example.invalid/repo", "revision": "main"},
            "revision",
        ),
        ("source", {"kind": "local", "path": 1}, "path"),
    ],
)
def test_installed_settings_are_closed(
    installed: Installation, tmp_path: Path, field: str, value: object, message: str
) -> None:
    workspace = project_at(tmp_path / "app").parent.parent
    settings = installed.method / "factory.yaml"
    data = yaml.safe_load(settings.read_bytes())
    data[field] = value
    settings.write_text(yaml.safe_dump(data))
    with pytest.raises(Invalid, match=message):
        load_config(settings, installation=installed, workspace_root=workspace)


def test_duplicate_settings_and_legacy_document_are_refused(
    installed: Installation, tmp_path: Path
) -> None:
    workspace = project_at(tmp_path / "app").parent.parent
    settings = installed.method / "factory.yaml"
    with settings.open("a") as file:
        file.write("\nsource: {}\n")
    with pytest.raises(Invalid, match="duplicate"):
        load_config(settings, installation=installed, workspace_root=workspace)
    settings.write_bytes((FACTORY_ROOT / "factory.yaml").read_bytes())
    with pytest.raises(Invalid, match="source"):
        load_config(settings, installation=installed, workspace_root=workspace)
