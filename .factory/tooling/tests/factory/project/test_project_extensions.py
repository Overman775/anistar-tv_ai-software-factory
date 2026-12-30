"""Project extensions through the installed policy readers and bound worker packets."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from examples.example_workflow import proposal

from factory.context.context import build
from factory.database.sqlite.adapter import use_project_store
from factory.environment import use_environment
from factory.gates import catalog
from factory.isolated_runs.binding import CONTROL, Binding
from factory.locations import (
    Installation,
    ProjectLocations,
    attach_project,
    bind_runtime,
    copy_grant,
)
from factory.processes import cli
from factory.processes.records import Process
from factory.project.profile_io import (
    configured_policy,
    material_entries,
    project_skills,
    review_materials,
    use_project_locations,
)
from factory.project.profile_rules import check_task, required_checks
from factory.project.project import review_snapshot
from factory.runtime.contracts import Config
from factory.runtime.scheduling.assignment import implement_packet
from factory.runtime.scheduling.orchestrator_graph import assignment_ticket
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import METHOD_CONFIG, load_config
from factory.runtime.workflow_core import atomic_json
from factory.runtime.workflow_graph import parse_graph, validate_graph
from tests.factory.planning.fixture_plan import PLAN
from tests.factory.project.test_local_config import installed as installed
from tests.factory.project.test_local_config import project_at
from tests.factory.test_locations import git

EXTENSIONS = """\
factory: current
id: app-a
skills:
  factory-project-build-apk: skills/factory-project-build-apk/SKILL.md
specializations:
  flutter-implementer: implementer
documents:
  flutter: {path: docs/flutter.md}
  review: {path: docs/review.md}
rules:
  worker:
    - id: flutter-implementation
      for:
        processes: [implement]
        roles: [flutter-implementer]
        paths_any: ["lib/**"]
      documents: [flutter]
    - id: flutter-decomposition
      for: {processes: [decompose], roles: [task-decomposer]}
      documents: [flutter]
    - id: flutter-review
      for: {processes: [code-review], roles: [reviewer]}
      documents: [review]
gate_files: [gates.yaml]
"""
GATES = """\
gates:
  - id: flutter-check
    at: [implement.verify]
    checks:
      - id: flutter-build
        kind: static
        level: slice
        method: Compile Flutter APK.
        execution: {argv: [flutter, build, apk], cwd: ., timeout_seconds: 30}
  - id: flutter-review
    at: [code-review.complete]
    criteria:
      - id: APK
        lens: runtime-safety
        question: Is Android package configuration consistent?
"""


def write(root: Path, name: str, content: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def checkout(installation: Installation, root: Path, *, extended: bool) -> ProjectLocations:
    project_at(root, EXTENSIONS if extended else "factory: current\nid: app-b\n")
    write(root, "AGENTS.md", "Project conventions")
    if extended:
        write(root, ".factory/gates.yaml", GATES)
        write(root, "docs/flutter.md", "Flutter build details")
        write(root, "docs/review.md", "Check Android build provenance")
        write(
            root,
            ".factory/skills/factory-project-build-apk/SKILL.md",
            "---\nname: factory-project-build-apk\n---\nBuild the APK.",
        )
    git(root, "init", "-q", "-b", "main")
    git(root, "add", ".")
    git(root, "commit", "-qm", "Project")
    return attach_project(installation, root)


def operate(
    root: Path, settings: Path, process: Process, action: str, *extra: str
) -> dict[str, Any]:
    args = cli.build_parser().parse_args(
        [action, "--workspace", str(root), "--config", str(settings), *extra]
    )
    return cli.operate(args, process)


@pytest.mark.level("integration")
def test_project_extends_only_the_selected_role_and_checkout(
    installed: Installation, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a = tmp_path / "a"
    b = tmp_path / "b"
    attached_a = checkout(installed, a, extended=True)
    attached_b = checkout(installed, b, extended=False)
    settings = installed.method / "factory.yaml"
    with use_project_locations(attached_a):
        config = load_config(settings)
        policy = config["_project"]
        skill = a / ".factory/skills/factory-project-build-apk/SKILL.md"
        assert project_skills(policy) == {"factory-project-build-apk": skill}
        assert str(skill) in policy["files"]
        inputs = dict(
            source={"kind": "fixture"}, task={"scope": ["lib/main.dart"]}, node={"stage": "work"}
        )
        packet = build(
            config,
            a,
            config["_defaults"]["implementer"],
            "flutter-implementer",
            "implement",
            inputs,
        )
        base = build(
            config, a, config["_defaults"]["implementer"], "implementer", "implement", inputs
        )
        assert packet["role"] == base["role"] == "implementer"
        assert packet["profile"] == base["profile"]
        assert packet["model"] == base["model"]
        assert packet["specialization"] == "flutter-implementer"
        assert packet["instructions"] == [
            *base["instructions"][:-1],
            next(
                entry
                for entry in packet["instructions"]
                if entry["content"] == "Flutter build details"
            ),
            base["instructions"][-1],
        ]
        with pytest.raises(ValueError, match="pinned project"):
            build(
                config,
                b,
                config["_defaults"]["implementer"],
                "flutter-implementer",
                "implement",
                inputs,
            )
        with pytest.raises(ValueError, match="profile not allowed"):
            build(config, a, "judge", "flutter-implementer", "implement", inputs)
        assert not material_entries(policy, a, process="decompose", audience="coordinator")
        with pytest.raises(ValueError, match="missing/changed mandatory check: flutter-build"):
            check_task(policy["data"], {"scope": ["lib/main.dart"], "required_checks": []})
        catalog.run(catalog.build_parser().parse_args(["--config", str(settings)]))
        assert any(row["id"] == "flutter-check" for row in json.loads(capsys.readouterr().out))
    with use_project_locations(attached_b):
        policy = configured_policy(settings, b)
        assert not project_skills(policy)
        assert "specializations" not in policy["data"]
        assert not policy["data"].get("gates")
        assert not material_entries(
            policy, b, process="decompose", audience="worker", role="task-decomposer"
        )
        with pytest.raises(ValueError, match="bound project checkout"):
            configured_policy(settings, a)

    revision = subprocess.check_output(
        ["git", "-C", str(a), "rev-parse", "HEAD"], text=True
    ).strip()
    (a / "docs/review.md").write_text("Candidate attempts to drop the review rule")
    (a / ".factory/project.yaml").write_text("factory: current\nid: app-a\n")
    pinned = review_snapshot(a, revision, ".factory/project.yaml")
    assert any(
        entry["content"] == "Check Android build provenance"
        for entry in review_materials(pinned, installed.method, a, role="reviewer")
    )
    assert "APK" in {
        c["id"] for gate in pinned["profile"]["gates"] for c in gate.get("criteria", [])
    }


@pytest.mark.level("integration")
@pytest.mark.parametrize("drift", ["guide", "gate"])
def test_real_decompose_packet_and_resume_block_selected_policy_drift(
    installed: Installation, tmp_path: Path, drift: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "app"
    attached = checkout(installed, root, extended=True)
    write(
        root,
        "plan.md",
        PLAN.replace("revision: 1", "revision: 2")
        .replace("status: draft", "status: approved")
        .replace("approved_revision: none", "approved_revision: 2"),
    )
    settings = installed.method / "factory.yaml"
    process: Process = "decompose"
    with use_project_locations(attached), use_project_store(attached):
        result = operate(
            root,
            settings,
            process,
            "init",
            "--request",
            "init",
            "--plan",
            "plan.md",
            "--destination",
            "tasks",
            "--authorization",
            "owner",
        )
        run = ["--run", result["run_id"]]
        claim = operate(root, settings, process, "claim", *run, "--request", "claim")
        dispatch = claim["dispatch"]
        worker = ["--dispatch", dispatch, "--handle", "fixture-handle"]
        operate(root, settings, process, "bind", *run, *worker, "--request", "bind")
        packet = operate(root, settings, process, "packet", *run, *worker)
        assert any(
            entry["content"] == "Flutter build details"
            for entry in packet["context"]["instructions"]
        )
        guide = root / "docs/flutter.md"
        original = load_config

        def changed_before_packet(config: Path) -> Config:
            guide.write_text("Edited after freshness check")
            return original(config)

        with monkeypatch.context() as changes:
            changes.setattr(cli, "load_config", changed_before_packet)
            with pytest.raises(ValueError, match="Packet material drift.*docs/flutter.md"):
                operate(root, settings, process, "packet", *run, *worker)
        guide.write_text("Flutter build details")
        operate(
            root, settings, process, "pause", *run, "--request", "pause", "--evidence", "fixture"
        )
    if drift == "guide":
        (root / "docs/flutter.md").write_text("Changed after admission")
        reason = "Selected decomposition instructions changed"
    else:
        (root / ".factory/gates.yaml").unlink()
        reason = "missing file: gates.yaml"
    with use_project_locations(attached), use_project_store(attached):
        with pytest.raises(ValueError, match=reason):
            operate(root, settings, process, "resume", *run, "--request", "resume")
        status = operate(root, settings, process, "status", *run)
        assert status["action"] == "resume"
        assert not (root / ".factory/memory").exists()


@pytest.mark.level("integration")
def test_scheduled_implementer_uses_an_explicit_project_specialization(
    installed: Installation, tmp_path: Path
) -> None:
    root = tmp_path / "app"
    attached = checkout(installed, root, extended=True)
    write(root, "lib/example.dart", "before")
    with use_project_locations(attached), use_project_store(attached):
        config = load_config(installed.method / "factory.yaml")
        graph = proposal()
        task = graph["tasks"]["label"]
        task.pop("policy_decisions", None)
        task.pop("project_check_inputs", None)
        checks = required_checks(config["_project"]["data"], task)
        for check in checks:
            check["criteria"] = list(task["acceptance_ids"])
        task["required_checks"] = checks
        graph["agents"]["author"]["specialization"] = "foreign-implementer"
        with pytest.raises(ValueError, match="Invalid project specialization: foreign-implementer"):
            validate_graph(graph, config, root)
        graph["nodes"][1]["agent"] = None
        graph["agents"] = {"author": graph["agents"]["author"]}
        graph["agents"]["judge"] = {
            "role": "judge",
            "profile": "judge",
            "specialization": "flutter-implementer",
        }
        graph["nodes"].append(
            {
                "id": "review-label",
                "task": "label",
                "stage": "review",
                "agent": "judge",
                "depends_on": ["verify-label"],
                "owns": [],
                "resources": [],
            }
        )
        graph["nodes"][2]["depends_on"] = ["review-label"]
        with pytest.raises(ValueError, match="Invalid project specialization: flutter-implementer"):
            validate_graph(
                {
                    **graph,
                    "agents": {
                        **graph["agents"],
                        "author": {"role": "implementer", "profile": "middle-implementer"},
                    },
                },
                config,
                root,
            )
        del graph["agents"]["judge"]["specialization"]
        graph["agents"]["author"]["specialization"] = "flutter-implementer"
    launcher = installed.home.directory / "bin/factory"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\nexit 99\n")
    launcher.chmod(0o700)
    run_id = "run-f12345678901"
    runtime = bind_runtime(attached, root, run_id)
    grant = copy_grant(runtime, runtime.workspace, run_id)
    control = tmp_path / "control"
    control.mkdir()
    atomic_json(
        control / "start.json",
        Binding(
            run_id=run_id,
            workspace=str(root),
            config_path=METHOD_CONFIG,
            task="Exercise installed specialization",
            mode="shared",
            local_generation="f" * 64,
            copy_token=grant.token,
        ).model_dump(mode="json"),
    )
    assert grant.acquire()
    try:
        with (
            use_project_store(runtime),
            use_project_locations(runtime),
            use_environment({CONTROL: str(control)}),
        ):
            ledger = Ledger(root)
            opened = ledger.init(parse_graph(graph), config)
            ticket = assignment_ticket(opened["run_id"], opened["revision"], "write-label", 1)
            ledger.claim("write-label", ticket=ticket)
            state = ledger.read()
            assert str(root / "docs/flutter.md") in state["config"]["_project_documents"]
            packet = implement_packet(state, "write-label")
            assert packet["role"] == "implementer"
            assert packet["specialization"] == "flutter-implementer"
            assert str(launcher) in packet["report_command"]
            assert any(
                entry["content"] == "Flutter build details" for entry in packet["instructions"]
            )
    finally:
        grant.release()


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    ("manifest", "message"),
    [
        (
            EXTENSIONS.replace("flutter-implementer: implementer", "judge: implementer"),
            "shadows a built-in role",
        ),
        (
            EXTENSIONS.replace("flutter-implementer: implementer", "flutter-implementer: judge"),
            "ineligible specialization base",
        ),
        (EXTENSIONS.replace("docs/flutter.md", "docs/Flutter.md"), "case or Unicode alias"),
        (EXTENSIONS.replace("docs/flutter.md", "../foreign.md"), "unsafe relative path"),
    ],
)
def test_invalid_project_extensions_fail_before_any_effect(
    installed: Installation, tmp_path: Path, manifest: str, message: str
) -> None:
    root = tmp_path / "app"
    attach = checkout(installed, root, extended=True)
    (root / ".factory/project.yaml").write_text(manifest)
    with use_project_locations(attach), pytest.raises(ValueError, match=message):
        configured_policy(installed.method / "factory.yaml", root)
