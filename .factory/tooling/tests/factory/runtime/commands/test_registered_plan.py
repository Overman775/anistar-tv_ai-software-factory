"""Installed command contracts from a real profile through execution receipts."""

import sys
from copy import deepcopy
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest
import yaml

from factory.checks.command import literal_make_target, validate_execution
from factory.checks.contracts import ExecutableCheck
from factory.checks.contracts import TestSelection as SelectionEvidence
from factory.checks.ordering import command_dependencies
from factory.database.sqlite.adapter import storage_file
from factory.project.profile_rules import required_checks
from factory.review.command_plan import ordered_commands as review_commands
from factory.runtime import verification
from factory.runtime.commands.verification import selection_error
from factory.runtime.contracts import EngineVerification
from factory.runtime.reports.finish_requirements import command_plan, for_node
from factory.runtime.scheduling.intake import configure_verifier
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import Invalid
from factory.runtime.workflow_graph import expand_intake_checks, validate_graph
from tests.factory.project.test_local_config import installation_at, project_at
from tests.factory.runtime.commands.test_selection_evidence import PRODUCER, TEST_PATH, check_starts
from tests.factory.runtime.workflow_fixture import WorkflowFixture


@pytest.fixture
def project(request: pytest.FixtureRequest, tmp_path: Path) -> WorkflowFixture:
    f = WorkflowFixture(request.addfinalizer)
    installation = installation_at(tmp_path / "installed")
    profile = project_at(f.root)
    (f.root / TEST_PATH).write_text(
        "def test_value():\n    assert 1 == 1\ndef test_other():\n    assert 1 == 2\n"
    )
    (f.root / "selected.py").write_text("CASE = 'normal'\n" + PRODUCER)
    (f.root / "status.txt").write_text("red")
    (f.root / "commands.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        "import pytest\n"
        "check = sys.argv[1]\n"
        "print('CHECK_START ' + check, flush=True)\n"
        "if check == 'static':\n"
        "    raise SystemExit(Path('status.txt').read_text() != 'green')\n"
        "raise SystemExit(pytest.main(['-q', 'test_focused.py']))\n"
    )

    def definition(
        cid: str, kind: str, argv: list[str], inputs: list[str], **fields: object
    ) -> dict[str, object]:
        return {
            "id": cid,
            "kind": kind,
            "level": "final" if cid == "final" else "slice",
            "method": f"Registered {cid}",
            "execution": {"argv": argv, "cwd": ".", "timeout_seconds": 20, "inputs": inputs},
            **fields,
        }

    focused = definition(
        "focused",
        "tests",
        [sys.executable, "selected.py"],
        [TEST_PATH, "selected.py"],
        after=["static"],
    )
    assert isinstance(focused["execution"], dict)
    focused["execution"].update(mode="filtered", selection_files=True)
    final = definition(
        "final",
        "tests",
        [sys.executable, "commands.py", "final"],
        ["commands.py", TEST_PATH],
        after=["static"],
    )
    static = definition(
        "static",
        "static",
        [sys.executable, "commands.py", "static"],
        ["commands.py", "status.txt"],
    )
    gates = [final, focused, static]
    if getattr(request, "param", None) == "composite":
        assert isinstance(static["execution"], dict)
        static["execution"]["mode"] = "full"
        composite = definition("composite", "static", [], [])
        assert isinstance(composite["execution"], dict)
        composite["execution"]["stages"] = ["static"]
        gates.append(composite)
    review = definition("review-extra", "static", [sys.executable, "-V"], [])
    profile.write_text(
        yaml.safe_dump(
            {
                "factory": "current",
                "id": "registered-fixture",
                "gates": [
                    {
                        "id": "verify",
                        "at": ["implement.verify"],
                        "checks": gates,
                    },
                    {"id": "review-only", "at": ["code-review.complete"], "checks": [review]},
                ],
            }
        )
    )
    f.config = load_config(
        installation.method / "factory.yaml", installation=installation, workspace_root=f.root
    )
    # Exercise the Implement runner here. The independent Review route has its own gate.
    f.config["_defaults"].pop("verifier", None)
    f.config.pop("implement", None)
    next(node for node in f.g["nodes"] if node["stage"] == "verify")["agent"] = None
    for agent in f.g["agents"].values():
        agent["profile"] = f.config["_defaults"][agent["role"]]
    task = f.g["tasks"]["label"]
    task["required_checks"][0].pop("execution")
    task["required_checks"][0].update(kind="observation", category="acceptance", assessor="judge")
    f.require_fixture_review()
    task["project_check_inputs"] = {"focused": ["extra.txt"]}
    (f.root / "extra.txt").write_text("extra input strengthens snapshot")
    return f


@pytest.mark.level("integration")
def test_pinned_intake_and_execution(project: WorkflowFixture) -> None:
    f = project
    f.g.update(agents={}, nodes=[])
    task = f.g["tasks"]["label"]
    task["scope"].append("status.txt")
    task["write_scope"] = list(task["scope"])
    state = f.ledger.init(f.g, f.config)
    node = next(node for node in state["graph"]["nodes"] if node["id"] == "verify-label")
    policy = state["config"]["_project"]["data"]
    checks = for_node(state, node)["allowed_checks"]
    assert list(command_plan(policy, checks)) == ["static", "focused", "final"]
    f.start("work-label")
    f.ledger.finish("work-label", f.report("work-label"))
    node_id = "verify-label"
    ticket = f.ledger.next_actions()["verification_tickets"][node_id]
    rejected = cast(EngineVerification, f.ledger.verify(node_id, ticket))
    assert rejected["outcome"] == "FAIL"
    assert set(rejected["receipts"]) == {"static"}
    assert set(rejected["blockers"]) == {"static", "focused", "final"}
    assert check_starts(f) == ["static"]

    decision = f.ledger.next_actions()["verification_repairs"][node_id]
    f.ledger.correct(decision["node_id"], decision["request"])
    f.start("work-label")
    (f.root / "status.txt").write_text("green")
    f.ledger.finish("work-label", f.report("work-label"))
    ticket = f.ledger.next_actions()["verification_tickets"][node_id]
    result = cast(EngineVerification, f.ledger.verify(node_id, ticket))
    assert result["outcome"] == "FAIL"
    records = f.ledger.read()["executions"]
    assert {cid: records[receipt]["status"] for cid, receipt in result["receipts"].items()} == {
        "static": "PASS",
        "focused": "PASS",
        "final": "FAIL",
    }
    assert f.ledger.verify(node_id, ticket) == result
    assert check_starts(f) == ["static", "static", "focused", "final"]


@pytest.mark.level("unit")
def test_review_suite_cannot_replace_full_tests_with_filtered_selection() -> None:
    suite = {"id": "all", "kind": "tests", "execution": {"argv": [], "stages": ["unit"]}}
    unit = {"id": "unit", "kind": "tests", "execution": {"argv": ["run"]}}
    assert [c["id"] for c in review_commands([suite, unit])] == ["all"]
    with pytest.raises(ValueError, match="full"):
        review_commands([suite, {**unit, "execution": {"argv": ["run"], "mode": "filtered"}}])


@pytest.mark.level("integration")
@pytest.mark.parametrize("project", ["composite"], indirect=True)
@pytest.mark.parametrize("process", ["review", "implement"])
@pytest.mark.parametrize("error", ["out of order", "test stage"])
def test_invalid_composite_fails_at_planning(
    project: WorkflowFixture, process: str, error: str
) -> None:
    policy = project.config["_project"]["data"]
    checks = next(gate for gate in policy["gates"] if gate["id"] == "verify")["checks"]
    if error == "test stage":
        suite = next(check for check in checks if check["id"] == "composite")
        assert suite["kind"] == "static"
        suite["kind"] = "tests"
    else:
        first = next(check for check in checks if check["id"] == "static")
        first["after"] = ["composite"]
    with pytest.raises(ValueError, match=error):
        if process == "review":
            review_commands([dict(check) for check in checks])
        else:
            graph = expand_intake_checks(project.g, project.config)
            validate_graph(graph, project.config, project.root)
    assert not project.ledger.runs.has_current(project.root)


@pytest.mark.level("integration")
@pytest.mark.parametrize("project", ["composite"], indirect=True)
def test_composite_child_cannot_launch_as_a_standalone_command(project: WorkflowFixture) -> None:
    f = project
    f.ledger.init(f.g, f.config)
    f.start("write-label")
    f.ledger.finish("write-label", f.report("write-label"))
    node = "verify-label"
    ticket = f.ledger.next_actions()["verification_tickets"][node]
    with (
        patch.object(verification, "prepare", side_effect=RuntimeError("caller interrupted")),
        pytest.raises(RuntimeError, match="caller interrupted"),
    ):
        f.ledger.verify(node, ticket)
    (f.root / "status.txt").write_text("green")
    with pytest.raises(Invalid, match="Check belongs to a registered composite: static"):
        verification.prepare(f.ledger, node, "static")
    assert not check_starts(f)
    root = verification.execute(f.ledger, verification.prepare(f.ledger, node, "composite"))
    assert root["result"] == "PASS"
    assert check_starts(f) == ["static"]
    assert [result["id"] for result in f.ledger.check_results(root["execution_id"])] == [
        "composite",
        "static",
    ]
    with pytest.raises(Invalid, match="Check belongs to a registered composite: static"):
        verification.prepare(f.ledger, node, "static")
    # A dependency on the child needs the successful enclosing run, too.
    log = storage_file(f.root, root["evidence"])
    original = log.read_bytes()
    log.write_bytes(b"stale composite summary")
    with pytest.raises(Invalid, match="output missing or changed"):
        verification.prepare(f.ledger, node, "focused")
    log.write_bytes(original)
    focused = verification.execute(f.ledger, verification.prepare(f.ledger, node, "focused"))
    assert focused["result"] == "PASS"
    assert check_starts(f) == ["static", "focused"]


@pytest.mark.level("integration")
def test_explicit_graph_cannot_expand_authority(project: WorkflowFixture) -> None:
    f = project
    policy = f.config["_project"]["data"]
    original = deepcopy(f.g)
    task = original["tasks"]["label"]
    task.pop("project_check_inputs")
    task["required_checks"].extend(required_checks(policy, task, final=True))
    for mutation, detail in (
        ("argv", "missing/changed mandatory check"),
        ("unknown", "Unregistered or inapplicable"),
        ("review-extra", "Unregistered or inapplicable"),
        ("omitted", "missing/changed mandatory check"),
        ("not_applicable", "missing/changed mandatory check"),
        ("node-id", "Named verification checks"),
        ("node-edges", "Missing registered prerequisites"),
    ):
        graph = deepcopy(original)
        entries = graph["tasks"]["label"]["required_checks"]
        focus = next(c for c in entries if c["id"] == "focused")
        verify = next(node for node in graph["nodes"] if node["id"] == "verify-label")
        if mutation == "argv":
            focus["execution"]["argv"].append("unregistered")
        elif mutation in {"unknown", "review-extra"}:
            entries.append(
                {**focus, "id": mutation, "category": "acceptance", "criteria": ["AC-01"]}
            )
        elif mutation == "omitted":
            entries.remove(focus)
        elif mutation == "not_applicable":
            focus.pop("execution")
            focus["kind"] = "observation"
        else:
            verify["required_check_ids"] = ["focused" if mutation == "node-edges" else "unknown"]
        with pytest.raises(Invalid, match=detail):
            f.ledger.init(graph, f.config)
    assert not list(f.root.glob(".factory/memory/history/*/checks/*.log"))


@pytest.mark.level("integration")
def test_verifier_intake_keeps_focused_prerequisites(project: WorkflowFixture) -> None:
    f = project
    f.config["_defaults"]["verifier"] = f.config["_roles"]["verifier"][0]
    f.config["implement"] = {"review_launch": "disabled"}
    graph = expand_intake_checks(f.g, f.config)
    configure_verifier(graph, f.config)
    nodes = validate_graph(graph, f.config, f.root)
    assert "required_check_ids" not in nodes["verify-label"]
    assert nodes["verify-label"]["agent"] is None
    assert nodes["verifier-label"]["depends_on"] == ["review-label"]

    policy = f.config["_project"]["data"]
    gate = next(gate for gate in policy["gates"] if gate["id"] == "verify")
    final = next(check for check in gate["checks"] if check["id"] == "final")
    final["after"] = ["focused"]
    graph = expand_intake_checks(f.g, f.config)
    configure_verifier(graph, f.config)
    nodes = validate_graph(graph, f.config, f.root)
    specifications = f.ledger.finish_requirements(
        f.ledger.init(graph, f.config), nodes["verify-label"]
    )["required_checks"]
    assert list(command_plan(policy, specifications)) == ["static", "focused", "final"]


@pytest.mark.level("unit")
def test_stage_dependencies_apply_to_the_whole_command() -> None:
    stages = {"use": [], "bundle": ["build", "run"], "build": [], "run": [], "prepare": []}
    after = {"run": ["build", "prepare"], "use": ["run", "build", "bundle"]}
    assert command_dependencies(stages, after, test_modes={}) == {
        "use": ["bundle"],
        "bundle": ["prepare"],
        "prepare": [],
    }
    for invalid in ({"build": ["run"]}, {"bundle": ["build"]}, {"run": ["missing"]}):
        with pytest.raises(ValueError):
            command_dependencies(stages, invalid, test_modes={})
    for invalid_parts in (["build"], ["bundle"], ["use"], ["missing"]):
        with pytest.raises(ValueError):
            command_dependencies({**stages, "use": invalid_parts}, after, test_modes={})


@pytest.mark.level("unit")
def test_lab_target_must_be_literal_and_pinned() -> None:
    execution = {
        "argv": ["make", "test", "JOBS=1", "TARGET=test_focused.py::test_value"],
        "cwd": ".",
        "timeout_seconds": 10,
        "inputs": [TEST_PATH],
        "mode": "filtered",
        "selection_files": True,
    }
    assert literal_make_target(validate_execution(execution)) == f"{TEST_PATH}::test_value"
    for invalid in (
        ["TARGET=test_focused.py::$(recipe)"],
        ["TARGET=../test_focused.py::test_value"],
        ["TARGET=test_focused.py::test_value other.py"],
        ["TARGET=test_focused.py", "TARGET=test_focused.py::test_value"],
        ["TARGET=another.py::test_value"],
        [],
    ):
        with pytest.raises(ValueError, match="literal TARGET"):
            literal_make_target(
                validate_execution({**execution, "argv": ["make", "test", *invalid]})
            )


@pytest.mark.level("unit")
def test_exact_node_evidence_cannot_be_replaced_with_counts_or_sibling() -> None:
    spec: ExecutableCheck = {
        "id": "focused",
        "kind": "tests",
        "category": "project",
        "criteria": [],
        "method": "Prove one registered regression",
        "execution": {
            "argv": ["make", "test", f"TARGET={TEST_PATH}::test_value"],
            "cwd": "tooling",
            "timeout_seconds": 10,
            "inputs": [f"tooling/{TEST_PATH}"],
            "mode": "filtered",
            "selection_files": True,
        },
    }
    file = f"tooling/{TEST_PATH}"
    before = {file: "content"}
    result: SelectionEvidence = {"mode": "filtered", "files": [file], "selected": 1, "completed": 1}
    for tests in ([], [f"{file}::test_other"]):
        wrong: SelectionEvidence = {**result, "tests": tests} if tests else result
        assert "expected completed IDs" in (selection_error(spec, wrong, before, []) or "")
    for test in (f"{file}::test_value", f"{file}::test_value[case-1]"):
        matched: SelectionEvidence = {**result, "tests": [test]}
        assert selection_error(spec, matched, before, []) is None
    spec["execution"]["argv"][-1] = f"TARGET={TEST_PATH}"
    assert selection_error(spec, result, before, []) is None
