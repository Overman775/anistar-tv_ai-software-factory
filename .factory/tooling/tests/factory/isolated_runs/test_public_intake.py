"""The installed parser qualifies and registers inputs without a running Host."""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from examples.example_workflow import proposal

from factory.database.provider import current_database
from factory.database.sqlite.adapter import use_project_store
from factory.database.sqlite.isolated_run_registry import Registry
from factory.git_environment import checkout_environment
from factory.isolated_runs.contracts import Result
from factory.isolated_runs.project import SUBMIT_OPERATOR
from factory.locations import Installation, bind_runtime, resolve_project
from factory.processes.engine import start
from factory.processes.publication import identity
from factory.project.initialize import initialize
from factory.project.profile_io import use_project_locations
from factory.runtime.graph_inputs import load_run_intake
from factory.runtime.workflow_config import METHOD_CONFIG
from factory.runtime.workflow_core import digest
from tests.factory.planning.fixture_plan import PLAN
from tests.factory.project.test_local_config import installed as installed
from tests.factory.project.test_local_config import project_at
from tests.factory.test_locations import git

pytestmark = pytest.mark.level("integration")


class Intake:
    def __init__(self, home: Installation, directory: Path) -> None:
        self.home = home
        self.root = directory / "project"
        self.profile = project_at(
            self.root, "factory: current\nid: intake\ngate_files: [gates.yaml]\n"
        )
        self.gates = self.profile.with_name("gates.yaml")
        self.gates.write_text(
            """gates:
  - id: project-regression
    at: [implement.verify]
    checks:
      - id: label-check
        kind: static
        level: slice
        method: Check the configured project label.
        execution: {argv: [verify-label], cwd: ., timeout_seconds: 10}
      - id: behavior
        kind: static
        level: slice
        method: Verify the synthetic label value.
        execution:
          argv: [sh, -c, 'test "$(cat lib/example.dart)" = label']
          cwd: .
          timeout_seconds: 10
          inputs: [lib/example.dart]
"""
        )
        (self.root / "lib").mkdir()
        (self.root / "lib/example.dart").write_text("label\n")
        git(self.root, "init", "-q", "-b", "main")
        self.commit()
        self.file = directory / "proposal.json"
        self.graph = proposal()
        # Criteria evidence and mandatory registered command use distinct schema entries.
        check = self.graph["tasks"]["label"]["required_checks"][0]
        self.graph["tasks"]["label"]["required_checks"] = [
            {
                "id": "acceptance-observation",
                "kind": "observation",
                "assessor": "judge",
                "category": "acceptance",
                "criteria": check["criteria"],
                "method": check["method"],
            }
        ]
        self.graph["tasks"]["label"].pop("policy_decisions", None)
        self.graph["tasks"]["label"]["write_scope"] = ["lib/example.dart"]
        self.graph["agents"].clear()
        self.graph["nodes"].clear()
        self.write()

    def approve(self) -> None:
        args = argparse.Namespace(workspace=self.root, preview=True, id=None, trust=None)
        args.trust = initialize(self.home, args)["policy_sha256"]
        args.preview = False
        assert initialize(self.home, args)["status"] == "ready"

    def commit(self) -> None:
        git(self.root, "add", ".")
        git(self.root, "commit", "--allow-empty", "-qm", "Fixture")

    def write(self) -> None:
        self.file.write_text(json.dumps(self.graph))

    def register_factory_checker(self, cwd: str, *, path_pattern: str | None = None) -> None:
        selector = (
            f"        for: {{paths_any: [{json.dumps(path_pattern)}]}}\n" if path_pattern else ""
        )
        self.gates.write_text(
            self.gates.read_text()
            + f"""\
      - id: delivery-checker
        kind: static
        level: final
        method: Run the full Factory checker.
        execution:
          runner: factory-check
          argv: [make, all]
          cwd: {json.dumps(cwd)}
          timeout_seconds: 10
"""
            + selector
        )

    def invoke(self, *args: str, code: int = 0, wake_host: bool = False) -> Any:
        # This fixture exercises proposal and registration in isolation.
        # test_home_receiver uses the real launcher and Host.
        imports = (
            ""
            if wake_host
            else (
                "from contextlib import nullcontext; from factory.isolated_runs import cli; "
                "cli.installed_registration = lambda _root: nullcontext(); "
            )
        )
        command = [
            sys.executable,
            "-E",
            "-s",
            "-B",
            "-c",
            "import sys; from pathlib import Path; "
            "sys.path.insert(0, sys.argv[1]); from factory.cli import main; "
            + imports
            + "sys.exit(main(sys.argv[3:], installation_home=Path(sys.argv[2])))",
            str(self.home.engine),
            str(self.home.home.directory),
            "runs",
            "--workspace",
            str(self.root),
            *args,
            "--json",
        ]
        completed = subprocess.run(
            command,
            cwd=self.root,
            env=checkout_environment(),
            capture_output=True,
            text=True,
            check=False,
            timeout=45,
        )
        assert completed.returncode == code, (completed.stdout, completed.stderr)
        response = json.loads(completed.stdout)
        assert response["ok"] is (code == 0), response
        return response["result"] if code == 0 else response["error"]["message"]

    def propose(self, *args: str, code: int = 0) -> Any:
        return self.invoke("propose", "--file", str(self.file), *args, code=code)

    def submit(self, proposal_id: str, *, key: str = "owner", code: int = 0) -> Any:
        return self.invoke(
            "submit", "--accept-local-commit", "--task", proposal_id, "--key", key, code=code
        )


@pytest.mark.parametrize("explicit_nodes", [False, True])
def test_generator_proposal_requires_a_reserved_writer(
    installed: Installation, tmp_path: Path, explicit_nodes: bool
) -> None:
    intake = Intake(installed, tmp_path)
    if explicit_nodes:
        explicit = proposal()
        intake.graph["agents"] = explicit["agents"]
        intake.graph["nodes"] = explicit["nodes"]
        observation = intake.graph["tasks"]["label"]["required_checks"][0]
        assert observation["kind"] == "observation"
        observation["assessor"] = "verifier"
        intake.write()
    intake.gates.write_text(
        intake.gates.read_text()
        + """  - id: write-label
    at: [implement.work]
    checks:
      - id: generate-label
        kind: codegen
        level: slice
        method: Produce the configured label.
        execution: {argv: [generate], cwd: ., outputs: [lib/example.dart], timeout_seconds: 10}
"""
    )
    intake.commit()
    intake.approve()
    if explicit_nodes:
        assert intake.propose()["id"]
    else:
        error = intake.propose(code=1)
        assert "project-checks reservation" in error, error
    assert intake.invoke("list") == []
    assert (intake.root / "lib/example.dart").read_text() == "label\n"


def test_installed_intake_registers_once_and_replays_after_head_moves(
    installed: Installation, tmp_path: Path
) -> None:
    intake = Intake(installed, tmp_path)
    intake.gates.write_text(intake.gates.read_text().replace("[verify-label]", "[make, all]"))
    intake.register_factory_checker("tools/delivery", path_pattern="tools/src/**")
    intake.commit()
    assert intake.invoke("list") == []
    assert not installed.projects.exists()

    intake.approve()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(intake.propose)
        second = pool.submit(intake.propose)
        proposal_id = first.result()["id"]
        assert second.result()["id"] == proposal_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(intake.submit, proposal_id)
        two = pool.submit(intake.submit, proposal_id)
        original = one.result()
        assert two.result() == original

    assert original["reason"] == "Awaiting installed Control host"
    assert original["reserved"] is False
    expected = "launcher unavailable" if os.name == "posix" else "requires POSIX"
    assert expected in intake.invoke("serve", code=1, wake_host=True)
    assert intake.invoke("status", original["id"]) == original
    assert intake.invoke("list") == [original]
    assert not (intake.root / ".factory/memory").exists()
    location = resolve_project(installed, intake.root)
    assert location is not None
    database = location.control_state / "memory/workflow.sqlite3"
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as db:
        assert db.execute("SELECT COUNT(*) FROM graph_documents").fetchone() == (1,)
        assert db.execute("SELECT COUNT(*) FROM isolated_runs").fetchone() == (1,)
        assert db.execute("SELECT COUNT(*) FROM worker_requests").fetchone() == (0,)
    with use_project_store(location), use_project_locations(location):
        registry = Registry(intake.root)
        run = registry.get(original["id"])
        assert run.intake is not None
        assert run.base is not None
        assert run.config_path == METHOD_CONFIG
        checks = {
            check["id"]: check for check in run.intake.graph["tasks"]["label"]["required_checks"]
        }
        observation = checks["acceptance-observation"]
        assert observation["kind"] == "observation" and observation["assessor"] == "judge"
        verification = next(node for node in run.intake.graph["nodes"] if node["stage"] == "verify")
        assert verification["agent"] is None
        independent = next(
            node for node in run.intake.graph["nodes"] if node["id"] == "review-label"
        )
        assert independent["agent"] == "judge-label"
        assert independent["depends_on"] == [verification["id"]]
        ordinary = checks["label-check"]
        assert ordinary["kind"] == "static"
        assert ordinary["execution"]["argv"] == ["make", "all"]
        assert "runner" not in ordinary["execution"]
        assert "delivery-checker" not in checks
        worktree = tmp_path / "managed"
        git(intake.root, "worktree", "add", "--detach", str(worktree), run.base.commit)
        managed = bind_runtime(location, worktree, run.id)
        registry.change(
            run.id,
            lambda current: current.model_copy(
                update={
                    "finished_at": time.time(),
                    "result": Result(outcome="completed", reason="Fixture terminal result"),
                }
            ),
        )
    with use_project_store(managed), use_project_locations(managed):
        loaded = load_run_intake(worktree, run.config_path, run.intake)
        assert loaded["tasks"] == run.intake.graph["tasks"]
    closed = intake.invoke("status", run.id)
    intake.commit()
    before_retry = database.read_bytes()
    assert intake.submit(proposal_id) == closed
    assert database.read_bytes() == before_retry
    assert not (location.control_state / "memory/isolated-runs/host.log").exists()


def test_installed_intake_applies_owner_and_source_gates(
    installed: Installation, tmp_path: Path
) -> None:
    intake = Intake(installed, tmp_path)
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        git(intake.root, "config", "--local", SUBMIT_OPERATOR, str(os.geteuid() + 1))
        assert "designated operator" in intake.propose(code=1)
        assert not installed.projects.exists()
        git(intake.root, "config", "--local", "--unset", SUBMIT_OPERATOR)
    assert "project init" in intake.submit("a" * 64, code=1)

    intake.approve()
    original = intake.propose()["id"]
    assert "Unknown graph input" in intake.submit("a" * 64, code=1)
    original_gates = intake.gates.read_text()
    intake.gates.write_text(original_gates.replace("configured project label", "new project label"))
    intake.commit()
    assert "approved Git profile" in intake.submit(original, code=1)
    intake.approve()
    assert "SOURCE_DRIFT" in intake.submit(original, code=1)
    new = intake.propose()["id"]
    assert new != original

    rules = installed.method / "review-rules/review-rules.yaml"
    rules.write_bytes(rules.read_bytes() + b"\n# Changed method Review rules\n")
    assert "SOURCE_DRIFT" in intake.submit(new, code=1)
    assert intake.invoke("list") == []
    review = intake.propose()["id"]
    assert review != new

    dependency = installed.engine / "factory/runtime/workflow_graph.py"
    dependency.write_bytes(dependency.read_bytes() + b"\n# Engine digest control\n")
    assert "SOURCE_DRIFT" in intake.submit(review, code=1)
    current = intake.propose()["id"]
    assert intake.invoke("list") == []
    accepted = intake.submit(current)
    assert "different inputs" in intake.submit(original, code=1)
    assert intake.invoke("list") == [accepted]


def test_installed_worktree_requires_ignored_policy_files_in_its_git_base(
    installed: Installation, tmp_path: Path
) -> None:
    intake = Intake(installed, tmp_path)
    (intake.root / ".gitignore").write_text("AGENTS.md\nlocal-notes.md\n")
    intake.commit()
    (intake.root / "AGENTS.md").write_text("Local instructions\n")
    (intake.root / "local-notes.md").write_text("Assigned reading\n")
    graph = proposal()
    intake.graph["agents"] = {
        "author": graph["agents"]["author"],
        "judge-label": {"role": "judge", "profile": "judge"},
    }
    intake.graph["nodes"] = graph["nodes"]
    task = intake.graph["tasks"]["label"]
    task["independent_review"] = True
    writer = next(node for node in intake.graph["nodes"] if node["stage"] == "work")
    writer["read"] = ["local-notes.md"]
    verify = next(node for node in intake.graph["nodes"] if node["stage"] == "verify")
    verify["agent"] = None
    accept = next(node for node in intake.graph["nodes"] if node["stage"] == "accept")
    accept["depends_on"] = ["review-label"]
    intake.graph["nodes"].append(
        {
            "id": "review-label",
            "task": "label",
            "stage": "review",
            "agent": "judge-label",
            "depends_on": [verify["id"]],
            "owns": [],
            "resources": [],
        }
    )
    intake.write()
    intake.approve()
    proposed = intake.propose()["id"]
    args = (
        "submit",
        "--accept-local-commit",
        "--task",
        proposed,
        "--key",
        "tracked",
        "--mode",
        "worktree",
    )
    assert intake.invoke(*args, code=1).endswith("run base: AGENTS.md, local-notes.md")
    assert intake.invoke("list") == []
    git(intake.root, "add", "-f", "AGENTS.md")
    intake.commit()
    assert intake.invoke(*args, code=1).endswith("run base: local-notes.md")
    assert intake.invoke("list") == []
    git(intake.root, "add", "-f", "local-notes.md")
    intake.commit()
    assert intake.invoke(*args)["mode"] == "worktree"


def test_installed_intake_preserves_explicit_plan_approval(
    installed: Installation, tmp_path: Path
) -> None:
    intake = Intake(installed, tmp_path)
    intake.graph["sources"].clear()
    intake.write()
    plan = intake.root / "docs/plans/label.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(PLAN)
    intake.approve()
    args = (
        "--plan",
        "docs/plans/label.md",
        "--source-id",
        "request",
        "--scope",
        "CAP-01",
        "--ac",
        "AC-01",
    )
    refusal = intake.propose(*args, code=1)
    assert "BLOCKED_NO_APPROVED_PLAN" in refusal
    assert "PHASE_STATUS_MISMATCH: approved revision required" in refusal
    assert intake.invoke("list") == []
    plan.write_text(
        PLAN.replace("status: draft", "status: approved").replace(
            "approved_revision: none", "approved_revision: 1"
        )
    )
    tasks = intake.root / "tasks"
    tasks.mkdir()
    task = tasks / "inherited.md"
    task.write_text("# A separately published task\n")
    intake.commit()
    location = resolve_project(installed, intake.root)
    assert location is not None
    with use_project_store(location), use_project_locations(location):
        decompose = start(
            intake.root,
            "decompose",
            "fixture",
            {"source_lock": {"plan_content_hash": "sha256:" + digest(plan.read_bytes())}},
            installed.method / "graphs",
        )
        decompose.state.terminal = "completed"
        decompose.state.phase = "published"
        decompose.state.facts = {
            "publication": {"destination": "tasks", "owned": identity(tasks)},
            "gate": {
                "tasks": {
                    "inherited": {
                        "path": "tasks/inherited.md",
                        "snapshot": task.read_text(),
                        "content_hash": digest(task.read_bytes()),
                        "depends_on": [],
                        "blocked_by": [],
                        "acceptance_ids": ["AC-01"],
                        "contributes_to_acceptance_ids": [],
                        "local_acceptance_criteria": [],
                        "outcome": "Verify the approved outcome",
                    }
                }
            },
        }
        current_database().processes.save(
            intake.root, decompose, "publish", "fixture", "publish", {}
        )
    assert "Missing execution design for decomposed tasks: ['inherited']" in intake.propose(
        *args, "--decomposition", decompose.run_id, code=1
    )
    assert intake.invoke("list") == []
    proposed = intake.propose(*args)["id"]
    submission = intake.submit(proposed)
    locations = resolve_project(installed, intake.root)
    assert locations is not None
    with use_project_store(locations):
        run = Registry(intake.root).get(submission["id"])
        assert run.intake is not None
        source = run.intake.graph["sources"]["request"]
        assert source["kind"] == "approved_plan"
        assert source["plan_revision"] == 1
        assert source["selected_acceptance_ids"] == ["AC-01"]
