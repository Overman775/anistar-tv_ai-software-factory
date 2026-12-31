"""Public command verification, recovery and independent acceptance."""

import json
import sys
from copy import deepcopy
from io import StringIO
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest

from factory.database.sqlite.adapter import use_project_store
from factory.database.sqlite.isolated_run_registry import Registry
from factory.locations import resolve_project
from factory.project.profile_io import use_project_locations
from factory.runtime import command_worker, graph_inputs, verification, workflow_cli
from factory.runtime.contracts import CommandResult, EngineVerification, Node, PendingCheck
from factory.runtime.implement_runtime import drive_managed_worktree_graph
from factory.runtime.reports.approval import bind_engine_request
from factory.runtime.run_journal import RunJournal
from factory.runtime.scheduling.intake import configure_verifier
from factory.runtime.transitions import checks
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import Invalid, digest, snapshot
from tests.factory.isolated_runs.test_public_intake import Intake
from tests.factory.project.test_local_config import installation_at
from tests.factory.runtime.commands.test_programmatic_verification import (
    CHECK,
    FILE,
    NODE,
    probe,
    ready,
)
from tests.factory.runtime.commands.test_programmatic_verification import (
    checker as checker,
)
from tests.factory.runtime.workflow_fixture import REPORT_FULL_TEST, WorkflowFixture

pytestmark = pytest.mark.level("integration")


@pytest.mark.parametrize("exit_code", [0, 7])
@pytest.mark.parametrize("paused", [False, True])
def test_returning_command_preserves_result_across_pause(
    request: pytest.FixtureRequest, tmp_path: Path, exit_code: int, paused: bool
) -> None:
    root = tmp_path / "work"
    root.mkdir()
    ledger = ready(
        root,
        request,
        tmp_path,
        reserve=False,
        execution={
            "argv": [sys.executable, "-c", f"raise SystemExit({exit_code})"],
            "cwd": ".",
            "timeout_seconds": 10,
        },
    )
    ticket = ledger.next_actions()["verification_tickets"][NODE]
    reconcile = checks.reconcile_check

    def returning(
        journal: RunJournal, rid: str, abandon_unstarted: bool = False
    ) -> CommandResult | PendingCheck:
        if paused:
            ledger.set_paused("Owner pause")
            with pytest.raises(Invalid, match="Run is not available"):
                command_worker.own(journal, rid)
            with pytest.raises(Invalid, match="Run is not available"):
                verification.prepare(journal, NODE, CHECK)
            with pytest.raises(Invalid):
                ledger.accept("accept-label")
        return reconcile(journal, rid, abandon_unstarted)

    with patch.object(checks, "reconcile_check", side_effect=returning):
        if paused:
            with pytest.raises(Invalid, match="Run is not available"):
                ledger.verify(NODE, ticket)
        else:
            ledger.verify(NODE, ticket)

    state = ledger.read()
    assert len(state["executions"]) == 1
    execution_id, receipt = next(iter(state["executions"].items()))
    assert receipt["dispatch_id"] == ticket
    assert receipt["result"] is not None
    assert receipt["result"]["exit_code"] == exit_code
    assert receipt["status"] == ("PASS" if exit_code == 0 else "FAIL")
    if paused:
        assert state["pause_reason"] == "Owner pause"
        assert state["nodes"][NODE]["status"] == "running"
        assert not any(event["event"] == "verification_finished" for event in state["events"])
        with pytest.raises(Invalid):
            ledger.verify(NODE, ticket)
        ledger.set_paused(None)
    result = cast(EngineVerification, ledger.verify(NODE, ticket))
    assert result["outcome"] == ("PASS" if exit_code == 0 else "FAIL")
    assert result["receipts"] == {CHECK: execution_id}
    assert ledger.verify(NODE, ticket) == result
    events = ledger.read()["events"]
    assert sum(event["event"] == "check_started" for event in events) == 1
    assert sum(event["event"] == "check_finished" for event in events) == 1
    assert sum(event["event"] == "verification_finished" for event in events) == 1


def test_paused_reconciliation_still_rejects_changed_inputs(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    root = tmp_path / "work"
    root.mkdir()
    ledger = ready(
        root,
        request,
        tmp_path,
        reserve=False,
        execution={"argv": [sys.executable, "-c", "pass"], "cwd": ".", "timeout_seconds": 10},
    )
    ticket = ledger.next_actions()["verification_tickets"][NODE]
    reconcile = checks.reconcile_check

    def returning(
        journal: RunJournal, rid: str, abandon_unstarted: bool = False
    ) -> CommandResult | PendingCheck:
        ledger.set_paused("Owner pause")
        (root / "lib/example.dart").write_text("changed")
        return reconcile(journal, rid, abandon_unstarted)

    with patch.object(checks, "reconcile_check", side_effect=returning):
        with pytest.raises(Invalid, match="Run is not available"):
            ledger.verify(NODE, ticket)
    state = ledger.read()
    receipt = next(iter(state["executions"].values()))
    assert receipt["status"] == "BLOCKED"
    assert receipt["error"] == "Verification inputs changed since reservation"
    assert state["nodes"][NODE]["status"] == "running"
    assert not any(event["event"] == "verification_finished" for event in state["events"])


def command(root: Path, capsys: pytest.CaptureFixture[str], *argv: str) -> dict[str, object]:
    parser = workflow_cli.build_parser()
    workflow_cli.run(parser.parse_args(["--workspace", str(root), *argv]), parser)
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    value: dict[str, object] = payload["result"]
    return value


def test_cli_resumes_after_command_completion(
    checker: Path,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    probe(checker, 1)
    ledger = ready(checker, request, tmp_path, reserve=False, risk="high")
    actions = ledger.next_actions()
    assert NODE not in actions["assignment_tickets"]
    assert "review-label" not in actions["assignment_tickets"]
    ticket = actions["verification_tickets"][NODE]

    with (
        patch.object(checks, "engine_evidence", side_effect=InterruptedError("lost coordinator")),
        pytest.raises(SystemExit, match="1"),
    ):
        command(checker, capsys, "verify", NODE, "--ticket", ticket)
    assert "lost coordinator" in capsys.readouterr().err
    after_loss = Ledger(checker).read()
    assert after_loss["nodes"][NODE]["status"] == "running"
    assert len(after_loss["executions"]) == 1
    assert next(iter(after_loss["executions"].values()))["status"] == "PASS"

    model_routes: list[str] = []
    drive_managed_worktree_graph(
        Ledger(checker),
        model_routes.append,
        stopped=lambda: Ledger(checker).read()["nodes"][NODE]["status"] == "done",
        finalize=lambda: pytest.fail("Independent acceptance has not run yet"),
    )
    assert model_routes == ["work-label"]
    result = command(checker, capsys, "verify", NODE, "--ticket", ticket)
    assert result == {
        "outcome": "PASS",
        "receipts": {CHECK: next(iter(after_loss["executions"]))},
        "blockers": {},
    }
    assert command(checker, capsys, "verify", NODE, "--ticket", ticket) == result
    state = ledger.read()
    assert state["nodes"][NODE]["status"] == "done"
    assert "assignment" not in state["nodes"][NODE]
    assert "handle" not in state["nodes"][NODE]
    assert not ledger.active_commands(state)
    assert sum(e["event"] == "check_started" for e in state["events"]) == 1
    assert sum(e["event"] == "verification_finished" for e in state["events"]) == 1
    assert not any(e["event"] == "reserved" and e.get("node") == NODE for e in state["events"])

    with pytest.raises(Invalid, match="Required work not done"):
        ledger.accept("accept-label")

    approve_and_archive(ledger)


def approve_and_archive(ledger: Ledger) -> None:
    checker = ledger.root
    actions = ledger.next_actions()
    judge = "review-label"
    ledger.claim(judge, ticket=actions["assignment_tickets"][judge])
    state = ledger.read()
    profile = state["config"]["profiles"][state["nodes"][judge]["profile"]]
    ledger.bind(
        judge,
        "fixture-judge-session",
        state["config"]["models"][profile["model"]]["id"] or "fixture",
    )
    state = ledger.read()
    task = state["graph"]["tasks"]["label"]
    observation = next(c for c in task["required_checks"] if c["kind"] == "observation")
    observation_result = {
        **observation,
        "result": "PASS",
        "evidence": "Observed the declared behavior.",
    }
    report = {
        "run_id": state["run_id"],
        "dispatch_id": state["nodes"][judge]["dispatch_id"],
        "node_id": judge,
        "task_id": "label",
        "slice_id": task["slice"],
        "source_hash": state["graph"]["sources"][task["source"]]["hash"],
        "terminal": True,
        "outcome": "PASS",
        "stage_result": "APPROVE",
        "verdict": "APPROVE",
        "summary": "The fixture label preserves the expected behavior.",
        "files": snapshot(checker, task["scope"]),
        "checks": [
            {**observation, "result": "PASS", "evidence": "Observed the declared behavior."}
        ],
    }
    with pytest.raises(Invalid, match="Required check|Missing required"):
        ledger.finish(judge, {**report, "checks": []})
    with pytest.raises(Invalid, match="assessor changed"):
        ledger.finish(
            judge,
            {**report, "checks": [{**observation_result, "assessor": "verifier"}]},
        )
    ledger.finish(judge, report)
    ledger.accept("accept-label")
    ledger.check_completion(ledger.read())
    run_id = state["run_id"]
    assert Path(ledger.archive("completed", "Independent fixture approval")).exists()
    assert ledger.history.verify_history(checker, run_id, bind=False) > 0
    assert ledger.history.archived_state(checker, run_id)["status"] == "completed"


@pytest.mark.parametrize(("status", "exit_code"), [("BLOCKED", 0), ("FAIL", 1)])
def test_required_sibling_cannot_disappear(
    checker: Path, request: pytest.FixtureRequest, tmp_path: Path, status: str, exit_code: int
) -> None:
    ledger = ready(
        checker,
        request,
        tmp_path,
        reserve=False,
        execution={
            "argv": [sys.executable, "-c", f"raise SystemExit({exit_code})"],
            "cwd": ".",
            "timeout_seconds": 10,
        },
        children=(
            {
                "id": "required-sibling",
                "kind": "static",
                "level": "slice",
                "method": "Use its required working directory",
                "execution": {
                    "argv": [sys.executable, "-c", "print(1)"],
                    "cwd": "missing-dir",
                    "timeout_seconds": 10,
                },
            },
        ),
    )
    ticket = ledger.next_actions()["verification_tickets"][NODE]
    result = ledger.verify(NODE, ticket)
    assert "outcome" in result
    terminal = cast(EngineVerification, result)
    assert terminal["outcome"] == status
    assert set(terminal["receipts"]) == {CHECK}
    assert terminal["blockers"]["required-sibling"] == "Check cwd does not exist"
    state = ledger.read()
    exact = terminal["receipts"][CHECK]
    state["executions"]["duplicate"] = state["executions"][exact].copy()
    node = next(n for n in state["graph"]["nodes"] if n["id"] == NODE)
    ambiguous = checks.engine_evidence(ledger, state, node, {})
    assert ambiguous["outcome"] == "BLOCKED"
    assert ambiguous["receipts"] == {}
    assert ambiguous["blockers"][CHECK] == "Ambiguous command receipts"
    assert not ledger.next_actions()["acceptance"]


def test_installed_propose_and_submit_pin_engine_and_independent_judge(tmp_path: Path) -> None:
    installation = installation_at(tmp_path / "install")
    intake = Intake(installation, tmp_path)
    intake.graph["tasks"]["label"]["required_checks"] = [
        {
            "id": "acceptance-observation",
            "kind": "observation",
            "assessor": "judge",
            "category": "acceptance",
            "criteria": ["AC-01"],
            "method": "Assess the behavior independently of command execution.",
        }
    ]
    intake.graph["tasks"]["label"]["risk"] = "high"
    gates = intake.gates.read_text().replace("[verify-label]", "['true']")
    intake.gates.write_text(
        gates
        + """      - id: behavior-test
        kind: tests
        level: final
        method: Run the tracked test selection.
        execution:
          argv: [make, test, 'TARGET=tests/test_label.py::test_label']
          cwd: .
          timeout_seconds: 30
          mode: filtered
          selection_files: true
          inputs: [tests/test_label.py]
"""
    )
    (intake.root / "tests").mkdir()
    (intake.root / "tests/test_label.py").write_text("def test_label():\n    assert True\n")
    intake.write()
    intake.commit()
    intake.approve()

    proposed = intake.propose()["id"]
    submitted = intake.submit(proposed)
    assert submitted["reserved"] is False
    locations = resolve_project(installation, intake.root)
    assert locations is not None
    with use_project_store(locations), use_project_locations(locations):
        registered = Registry(intake.root).get(submitted["id"])
        assert registered.intake is not None
        graph = registered.intake.graph
        stages = {node["stage"]: node for node in graph["nodes"] if node["id"] != "verifier-label"}
        assert stages["verify"]["agent"] is None
        assert stages["verify"]["depends_on"] == ["work-label"]
        assert stages["review"]["depends_on"] == ["verify-label"]
        assert stages["verify"]["resources"] == ["project-checks"]
        assert "required_check_ids" not in stages["verify"]
        assert any(
            check["id"] == "behavior-test" and check["kind"] == "tests"
            for check in graph["tasks"]["label"]["required_checks"]
        )
        assert {agent["role"] for agent in graph["agents"].values()} >= {"implementer", "judge"}
        assert all(agent["role"] != "tester" for agent in graph["agents"].values())
        loaded = graph_inputs.load_run_intake(
            intake.root, registered.config_path, registered.intake
        )
        configure_verifier(loaded, load_config(installation.method / "factory.yaml"))
        assert loaded == graph
        assert sum(n["id"] == "verifier-label" for n in loaded["nodes"]) == 1


def test_confirmed_selected_failure_repairs_original_author_once(
    checker: Path,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (checker / FILE).write_text(
        """from pathlib import Path
import pytest

pytestmark = pytest.mark.level("unit")

def test_right():
    candidate = Path(__file__).parents[4] / "lib/example.dart"
    assert candidate.read_text() == "fixed"
"""
    )
    ledger = ready(checker, request, tmp_path, reserve=False)
    handle = ledger.read()["nodes"]["work-label"]["handle"]
    red_ticket = ledger.next_actions()["verification_tickets"][NODE]
    red = command(checker, capsys, "verify", NODE, "--ticket", red_ticket)
    assert red["outcome"] == "FAIL"
    routes = ledger.next_actions()["verification_repairs"]
    assert set(routes) == {NODE}
    repair = routes[NODE]
    assert repair["node_id"] == "work-label"
    correction = graph_inputs.propose_correction(checker, repair["request"])
    result = command(checker, capsys, "correct", "work-label", correction)
    assert result["check_receipts"] == list(cast(dict[str, str], red["receipts"]).values())
    assert command(checker, capsys, "correct", "work-label", correction) == result

    author = WorkflowFixture(request.addfinalizer)
    author.root, author.ledger = checker, Ledger(checker)
    author.start("work-label", handle=handle)
    author.ledger.prepare_packet("work-label")
    reference = author.ledger.read()["nodes"]["work-label"]["packet_file"]
    chunk = author.ledger.read_packet("work-label", reference, 1, recipient=handle)
    while chunk["next"] is not None:
        chunk = author.ledger.read_packet(
            "work-label", reference, chunk["next"], chunk["acknowledgement"]
        )
    author.ledger.confirm_packet(
        "work-label", reference, chunk["acknowledgement"], chunk["materials"]
    )
    packet = author.stored_packet("work-label")
    (handoff,) = packet["correction"]["history"]
    assert handoff["check_receipts"] == result["check_receipts"]
    assert author.ledger.read()["nodes"]["work-label"]["handle"] == handle
    (checker / "lib/example.dart").write_text("fixed")
    author.ledger.finish("work-label", author.report("work-label"))
    green_ticket = author.ledger.next_actions()["verification_tickets"][NODE]
    assert red_ticket != green_ticket
    green = command(checker, capsys, "verify", NODE, "--ticket", green_ticket)
    assert green["outcome"] == "PASS"
    state = author.ledger.read()
    assert [event["role"] for event in state["events"] if event["event"] == "reserved"] == [
        "implementer",
        "implementer",
    ]
    assert [receipt["status"] for receipt in state["executions"].values()] == ["FAIL", "PASS"]
    assert len({receipt["dispatch_id"] for receipt in state["executions"].values()}) == 2
    approve_and_archive(author.ledger)


@pytest.mark.parametrize("controlled", ["prerequisite", "before-suite", "stage", "suite"])
def test_approval_defers_dependents_but_runs_independent_final(
    tmp_path: Path, request: pytest.FixtureRequest, controlled: str
) -> None:
    root = tmp_path / "owner"
    root.mkdir()
    path = "lib/allowed.dart"
    proposal = b"approved"
    direct: dict[str, object] = {
        "argv": [sys.executable, "-c", "print('ran')"],
        "cwd": ".",
        "timeout_seconds": 10,
        "mode": "full",
    }
    failure = {
        **direct,
        "argv": [
            sys.executable,
            "-c",
            f"from pathlib import Path; raise SystemExit(not Path({path!r}).exists())",
        ],
    }
    command = {"kind": "static", "level": "slice", "method": "Required", "execution": direct}
    suite = "bundle" if controlled != "suite" else CHECK
    first = CHECK if controlled == "stage" else "first"
    children: list[dict[str, object]] = [
        {
            **command,
            "id": "independent",
            "level": "slice" if controlled == "before-suite" else "final",
        },
    ]
    aggregate: dict[str, object] = {
        "argv": [],
        "cwd": ".",
        "timeout_seconds": 10,
        "stages": [first, "last"],
    }
    if controlled == "prerequisite":
        children.append({**command, "id": "dependent", "after": [CHECK]})
        expected = {CHECK, "independent"}
    else:
        if controlled != "suite":
            children.append({**command, "id": suite, "execution": aggregate})
        if controlled == "before-suite":
            children.append({**command, "id": first, "after": [CHECK]})
        elif controlled == "suite":
            children.append({**command, "id": first, "execution": failure})
        children.extend(
            [
                {**command, "id": "last"},
                {**command, "id": "dependent", "after": ["last"]},
            ]
        )
        expected = (
            {CHECK, "independent"}
            if controlled == "before-suite"
            else {suite, first, "independent"}
        )
    ledger = ready(
        root,
        request,
        tmp_path,
        reserve=False,
        execution=aggregate if controlled == "suite" else failure,
        approval={
            "approval_action": "update-example",
            "approval_path_regex": r"lib/allowed[.]dart",
        },
        children=tuple(children),
    )
    ticket = ledger.next_actions()["verification_tickets"][NODE]
    red = cast(EngineVerification, ledger.verify(NODE, ticket))
    assert red["outcome"] == "FAIL"
    assert set(red["receipts"]) == expected
    assert "dependent" in red["blockers"]
    assert ledger.next_actions()["verification_repairs"] == {}
    assert not (root / path).exists()
    bound = ledger.request_approval(
        NODE,
        ticket,
        {
            "action": "update-example",
            "execution_id": red["receipts"][CHECK],
            "evidence": "Owner reviewed the exact proposed file.",
            "files": {path: digest(proposal)},
        },
    )
    (root / path).write_bytes(proposal)
    ledger.resume_approved(NODE, bound["id"], "Owner approved this version")
    fresh = ledger.next_actions()["verification_tickets"][NODE]
    assert fresh != ticket
    green = cast(EngineVerification, ledger.verify(NODE, fresh))
    assert green["outcome"] == "PASS"
    assert set(green["receipts"]) == {CHECK, *(child["id"] for child in children)}
    assert green["receipts"]["independent"] != red["receipts"]["independent"]


def test_approval_uses_exact_failed_receipt_and_owner_candidate(
    checker: Path,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = "lib/allowed.dart"
    ledger = ready(
        checker,
        request,
        tmp_path,
        reserve=False,
        execution={
            "argv": [
                sys.executable,
                "-c",
                f"from pathlib import Path; raise SystemExit(not Path({path!r}).exists())",
            ],
            "cwd": ".",
            "timeout_seconds": 10,
        },
        approval={
            "approval_action": "update-example",
            "approval_path_regex": r"lib/allowed[.]dart",
        },
    )
    ticket = ledger.next_actions()["verification_tickets"][NODE]
    red = command(checker, capsys, "verify", NODE, "--ticket", ticket)
    assert red["outcome"] == "FAIL"
    assert ledger.next_actions()["verification_repairs"] == {}
    assert ledger.next_actions()["verification_approvals"][NODE]["request"] is None
    assert ledger.read()["counters"] == {}
    with pytest.raises(Invalid, match="requires resume-approved"):
        ledger.retry(
            "work-label",
            "recovery",
            "Reopen author",
            "Previous author finished",
            expected_dispatch=ledger.read()["nodes"]["work-label"]["dispatch_id"],
        )
    assert NODE in ledger.next_actions()["verification_approvals"]
    assert ledger.read()["counters"] == {}
    ids = cast(dict[str, str], red["receipts"])
    candidate = b"owner-approved file\n"
    proposed = {
        "action": "update-example",
        "execution_id": ids[CHECK],
        "evidence": "Owner reviewed the proposed exact file.",
        "files": {path: digest(candidate)},
    }
    with pytest.raises(Invalid, match="outside allowed scope"):
        ledger.request_approval(
            NODE, ticket, {**proposed, "files": {"lib/other.dart": digest(candidate)}}
        )
    with pytest.raises(Invalid, match="failed check"):
        ledger.request_approval(NODE, ticket, {**proposed, "execution_id": "foreign-receipt"})
    with patch("sys.stdin", StringIO(json.dumps(proposed))):
        bound = command(checker, capsys, "request-approval", NODE, "--dispatch", ticket)
    request_id = cast(str, bound["id"])
    assert bound["added_preimages"] == {path: "DELETED"}
    assert not (checker / path).exists()
    with pytest.raises(Invalid, match="do not match"):
        ledger.resume_approved(NODE, request_id, "Owner approval recorded")
    (checker / path).write_bytes(candidate)
    with pytest.raises(Invalid, match="current failed"):
        ledger.resume_approved(NODE, request_id + "-stale", "Owner approval recorded")
    ledger.resume_approved(NODE, request_id, "Owner approval recorded")
    assert path in ledger.read()["graph"]["tasks"]["label"]["scope"]
    with pytest.raises(Invalid, match="current approval"):
        ledger.resume_approved(NODE, request_id, "Owner approval already consumed")
    green_ticket = ledger.next_actions()["verification_tickets"][NODE]
    assert green_ticket != ticket
    assert command(checker, capsys, "verify", NODE, "--ticket", green_ticket)["outcome"] == "PASS"
    assert ledger.read()["counters"] == {}


def test_high_risk_full_verification_requires_a_test(
    checker: Path, request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    with pytest.raises(Invalid, match="High-risk full verification requires a registered test"):
        ready(
            checker,
            request,
            tmp_path,
            reserve=False,
            risk="high",
            execution={
                "argv": [sys.executable, "-c", "print(1)"],
                "cwd": ".",
                "timeout_seconds": 10,
            },
        )
    assert not Ledger(checker).runs.has_current(checker)


@pytest.mark.parametrize("batch", [True, False])
def test_owner_approval_survives_batch_scope_and_expires_on_revision(
    request: pytest.FixtureRequest, batch: bool
) -> None:
    f = WorkflowFixture(request.addfinalizer)
    if batch:
        f.batch()
    path = "lib/allowed.dart"
    proposal = b"approved"
    f.register_checks(
        {
            "id": "baseline",
            "kind": "tests",
            "level": "slice",
            "method": "Compare to approved baseline.",
            "approval_action": "update-example",
            "approval_path_regex": r"lib/allowed[.]dart",
            "execution": {
                "argv": [
                    sys.executable,
                    "-c",
                    f"from pathlib import Path; assert Path({path!r}).is_file(); "
                    + REPORT_FULL_TEST,
                ],
                "cwd": ".",
                "timeout_seconds": 10,
            },
        }
    )
    f.init()
    f.start("write-label")
    f.ledger.finish("write-label", f.report("write-label"))
    ticket = f.ledger.next_actions()["verification_tickets"][NODE]
    red = f.verify()
    assert red["outcome"] == "FAIL"
    raw = {
        "action": "update-example",
        "evidence": "Review this version.",
        "execution_id": red["receipts"]["baseline"],
        "files": {path: digest(proposal)},
    }
    bound = f.ledger.request_approval(NODE, ticket, raw)
    assert f.ledger.request_approval(NODE, ticket, raw) == bound
    with pytest.raises(Invalid, match="Conflicting approval"):
        f.ledger.request_approval(NODE, ticket, {**raw, "evidence": "Different request."})
    if not batch:
        graph = f.ledger.read()["graph"]
        graph["nodes"].reverse()
        f.ledger.revise(graph, "Change declaration order only")
        with pytest.raises(Invalid, match="current approval|current failed"):
            f.ledger.resume_approved(NODE, bound["id"], "Stale request")
        assert f.ledger.next_actions()["verification_approvals"][NODE]["request"] is None
        fresh = f.ledger.request_approval(NODE, ticket, raw)
        assert fresh["revision"] == bound["revision"] + 1
        assert fresh["id"] != bound["id"]
        history = [
            e["approval"] for e in f.ledger.read()["events"] if e["event"] == "approval_requested"
        ]
        assert history == [bound, fresh]
        bound = fresh
    (f.root / path).write_bytes(proposal)
    f.ledger.resume_approved(NODE, bound["id"], "Owner approved this version")
    tasks = f.ledger.read()["graph"]["tasks"]
    assert path in tasks["label"]["scope"]
    if batch:
        assert tasks["integrated"]["scope"].count(path) == 1
        assert path not in tasks["second"]["scope"]
    assert f.verify()["outcome"] == "PASS"


def test_independent_blocker_allows_recovery_before_owner_approval(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    root = tmp_path / "owner"
    root.mkdir()
    direct = {"cwd": ".", "timeout_seconds": 10}
    ledger = ready(
        root,
        request,
        tmp_path,
        reserve=False,
        execution={**direct, "argv": [sys.executable, "-c", "raise SystemExit(1)"]},
        approval={
            "approval_action": "update-example",
            "approval_path_regex": r"lib/allowed[.]dart",
        },
        children=(
            {
                "id": "independent",
                "kind": "static",
                "level": "final",
                "method": "Check a separately installed tool.",
                "execution": {**direct, "argv": [sys.executable, "-c", "print(1)"]},
            },
        ),
    )
    prepare = verification.prepare

    def unavailable(
        journal: RunJournal, node_id: str, check_id: str
    ) -> verification.VerificationOperation:
        if check_id == "independent":
            raise Invalid("Tool unavailable")
        return prepare(journal, node_id, check_id)

    ticket = ledger.next_actions()["verification_tickets"][NODE]
    with patch.object(verification, "prepare", unavailable):
        blocked = cast(EngineVerification, ledger.verify(NODE, ticket))
    assert blocked["blockers"]["independent"] == "Tool unavailable"
    assert blocked["outcome"] == "BLOCKED"
    original = blocked["receipts"][CHECK]
    actions = ledger.next_actions()
    assert not actions["verification_repairs"] and not actions["verification_approvals"]
    retry = actions["verification_retries"][NODE]
    assert retry["dispatch_id"] == ticket
    ledger.retry(
        NODE, "recovery", "Tool restored", retry["terminal_evidence"], expected_dispatch=ticket
    )
    fresh = ledger.next_actions()["verification_tickets"][NODE]
    assert fresh != ticket
    red = cast(EngineVerification, ledger.verify(NODE, fresh))
    assert red["outcome"] == "FAIL"
    assert original != red["receipts"][CHECK]
    assert ledger.read()["executions"][original]["status"] == "FAIL"
    assert not ledger.next_actions()["verification_retries"]
    bound = ledger.request_approval(
        NODE,
        fresh,
        {
            "action": "update-example",
            "execution_id": red["receipts"][CHECK],
            "evidence": "Review the exact proposed file.",
            "files": {"lib/allowed.dart": "a" * 64},
        },
    )
    assert bound["execution_id"] == red["receipts"][CHECK]


def test_composite_and_its_stage_cannot_claim_the_same_failure(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    root = tmp_path / "owner"
    root.mkdir()
    direct = {"cwd": ".", "timeout_seconds": 10}
    with pytest.raises(Invalid, match="approval.*composite.*stage"):
        ready(
            root,
            request,
            tmp_path,
            reserve=False,
            execution={**direct, "argv": [], "stages": ["first", "last"]},
            approval={"approval_action": "update-suite"},
            children=tuple(
                {
                    "id": name,
                    "kind": "static",
                    "level": "slice",
                    "method": "Check the stage.",
                    "execution": {
                        **direct,
                        "argv": [sys.executable, "-c", "raise SystemExit(1)"],
                        "mode": "full",
                    },
                    **({"approval_action": "update-stage"} if name == "first" else {}),
                }
                for name in ("first", "last")
            ),
        )
    assert not Ledger(root).runs.has_current(root)


@pytest.mark.parametrize("both_controlled", [False, True])
def test_independent_failures_only_offer_a_valid_recovery(
    checker: Path, request: pytest.FixtureRequest, tmp_path: Path, both_controlled: bool
) -> None:
    failure = {
        "argv": [sys.executable, "-c", "raise SystemExit(1)"],
        "cwd": ".",
        "timeout_seconds": 10,
    }
    ledger = ready(
        checker,
        request,
        tmp_path,
        reserve=False,
        execution=failure,
        approval={
            "approval_action": "update-example",
            "approval_path_regex": r"lib/allowed[.]dart",
        },
        children=(
            {
                "id": "ordinary",
                "kind": "static",
                "level": "slice",
                "method": "Retain the separate failure.",
                "execution": failure,
                **({"approval_action": "accept-copy"} if both_controlled else {}),
            },
        ),
    )
    ticket = ledger.next_actions()["verification_tickets"][NODE]
    terminal = cast(EngineVerification, ledger.verify(NODE, ticket))
    assert terminal["outcome"] == "FAIL"
    assert set(terminal["receipts"]) == {CHECK, "ordinary"}
    actions = ledger.next_actions()
    assert actions["verification_approvals"] == {}
    assert not actions["verification_retries"]
    assert actions["verification"][NODE]["checks"][CHECK]["receipt"] == terminal["receipts"][CHECK]
    issue = (
        "one current approval-controlled failure"
        if both_controlled
        else "independent required check"
    )
    with pytest.raises(Invalid, match=issue):
        ledger.request_approval(
            NODE,
            ticket,
            {
                "action": "update-example",
                "execution_id": terminal["receipts"][CHECK],
                "evidence": "Candidate reviewed",
                "files": {"lib/allowed.dart": "a" * 64},
            },
        )
    if both_controlled:
        assert actions["verification_repairs"] == {}
        assert "Multiple approval-controlled failures" in actions["blockers"][NODE]
        assert CHECK in actions["blockers"][NODE] and "ordinary" in actions["blockers"][NODE]
    else:
        repair = actions["verification_repairs"][NODE]["request"]
        assert repair["reason"] == "Registered check ordinary failed"
        decision = ledger.correct("work-label", repair)
        assert decision["cause"] == "static"
    assert not (checker / "lib/allowed.dart").exists()
    assert not any(event["event"] == "approval_resumed" for event in ledger.read()["events"])


def test_high_risk_static_focus_keeps_full_test_and_acceptance_obligations(
    checker: Path, request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    probe(checker, 1)
    ledger = ready(
        checker,
        request,
        tmp_path,
        reserve=False,
        risk="high",
        children=(
            {
                "id": "fast-static",
                "kind": "static",
                "level": "slice",
                "method": "Check the narrow static prerequisite first.",
                "execution": {
                    "argv": [sys.executable, "-c", "print(1)"],
                    "cwd": ".",
                    "timeout_seconds": 10,
                },
            },
        ),
    )
    graph = deepcopy(ledger.read()["graph"])
    full = next(node for node in graph["nodes"] if node["id"] == NODE)
    focused: Node = {**full, "id": "verify-static", "required_check_ids": ["fast-static"]}
    graph["nodes"].append(focused)
    full["depends_on"] = ["verify-static"]
    ledger.revise(graph, "Start with the registered fast check")
    assert set(ledger.next_actions()["verification_tickets"]) == {"verify-static"}
    ticket = ledger.next_actions()["verification_tickets"]["verify-static"]
    first = cast(EngineVerification, ledger.verify("verify-static", ticket))
    assert first["outcome"] == "PASS" and set(first["receipts"]) == {"fast-static"}
    assert not ledger.next_actions()["acceptance"]
    assert "review-label" not in ledger.next_actions()["assignment_tickets"]
    ticket = ledger.next_actions()["verification_tickets"][NODE]
    result = cast(EngineVerification, ledger.verify(NODE, ticket))
    assert result["outcome"] == "PASS" and set(result["receipts"]) == {CHECK, "fast-static"}
    assert ledger.read()["executions"][result["receipts"][CHECK]]["spec"]["kind"] == "tests"
    approve_and_archive(ledger)


def test_installed_integration_keeps_the_final_registered_gate(tmp_path: Path) -> None:
    installation = installation_at(tmp_path / "install")
    intake = Intake(installation, tmp_path)
    task = intake.graph["tasks"]["label"]
    task["required_checks"] = [
        {
            "id": "behavior",
            "category": "project",
            "criteria": ["AC-01"],
            "kind": "static",
            "method": "Verify the synthetic label value.",
            "execution": {
                "argv": ["sh", "-c", 'test "$(cat lib/example.dart)" = label'],
                "cwd": ".",
                "timeout_seconds": 10,
                "inputs": ["lib/example.dart"],
            },
        }
    ]
    integration = deepcopy(task)
    integration["kind"] = "integration"
    integration["independent_review"] = True
    integration["depends_on"] = ["label"]
    integration.pop("write_scope")
    intake.graph["tasks"]["integration"] = integration
    gates = intake.gates.read_text().replace("[verify-label]", "['true']")
    intake.gates.write_text(
        gates
        + """      - id: final-gate
        kind: static
        level: final
        method: Validate the integration.
        execution: {argv: ['true'], cwd: ., timeout_seconds: 10}
"""
    )
    intake.write()
    intake.commit()
    intake.approve()
    canonical = deepcopy(task["required_checks"][0])
    for invalid, detail in (
        ({**canonical, "criteria": ["foreign"]}, "unknown task criterion"),
        ({**canonical, "category": "acceptance"}, "missing/changed mandatory check"),
        (
            {
                **canonical,
                "execution": {
                    "argv": ["sh", "-c", "exit 0"],
                    "cwd": ".",
                    "timeout_seconds": 10,
                    "inputs": ["lib/example.dart"],
                },
            },
            "missing/changed mandatory check",
        ),
    ):
        draft = deepcopy(intake.graph)
        draft = json.loads(json.dumps(intake.graph))
        draft["tasks"]["label"]["required_checks"] = [invalid]
        intake.file.write_text(json.dumps(draft))
        assert detail in intake.propose(code=1)
    intake.write()
    submitted = intake.submit(intake.propose()["id"])
    locations = resolve_project(installation, intake.root)
    assert locations is not None
    with use_project_store(locations), use_project_locations(locations):
        registered = Registry(intake.root).get(submitted["id"])
        assert registered.intake is not None
        graph = registered.intake.graph
        nodes = {node["id"]: node for node in graph["nodes"]}
        assert nodes["verify-label"]["agent"] is None
        assert "review-label" not in nodes
        assert "verifier-label" not in nodes
        assert next(c for c in graph["tasks"]["label"]["required_checks"] if c["id"] == "behavior")[
            "criteria"
        ] == ["AC-01"]
        assert nodes["verify-integration"]["agent"] is None
        assert nodes["verify-integration"]["depends_on"] == ["accept-label"]
        assert nodes["review-integration"]["depends_on"] == ["verify-integration"]
        assert "final-gate" not in {c["id"] for c in graph["tasks"]["label"]["required_checks"]}
        assert "final-gate" in {c["id"] for c in graph["tasks"]["integration"]["required_checks"]}


def test_focused_approval_needs_current_independent_receipts(
    checker: Path, request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    path = "lib/allowed.dart"
    ordinary_input = checker / "ordinary.txt"
    ordinary_input.write_text("current")
    failure = {
        "argv": [sys.executable, "-c", "raise SystemExit(1)"],
        "cwd": ".",
        "timeout_seconds": 10,
    }
    passing = {"argv": [sys.executable, "-c", "print(1)"], "cwd": ".", "timeout_seconds": 10}
    ledger = ready(
        checker,
        request,
        tmp_path,
        reserve=False,
        execution=failure,
        approval={
            "approval_action": "update-example",
            "approval_path_regex": r"lib/allowed[.]dart",
        },
        children=(
            {
                "id": "ordinary",
                "kind": "static",
                "level": "slice",
                "method": "Independent check",
                "execution": {**passing, "inputs": ["ordinary.txt"]},
            },
            {
                "id": "dependent",
                "kind": "static",
                "level": "slice",
                "method": "Dependent check",
                "after": [CHECK],
                "execution": passing,
            },
        ),
    )
    graph = deepcopy(ledger.read()["graph"])
    full = next(node for node in graph["nodes"] if node["id"] == NODE)
    focused: Node = {**full, "id": "verify-focused", "required_check_ids": [CHECK]}
    full["depends_on"] = ["verify-focused"]
    graph["nodes"].append(focused)
    with pytest.raises(Invalid, match=r"approval-controlled check engine-probe.*ordinary"):
        ledger.revise(graph, "Try a focused check without the independent obligation")
    assert not ledger.read().get("executions")
    assert path not in ledger.read()["graph"]["tasks"]["label"]["scope"]

    focused["required_check_ids"].append("ordinary")
    ledger.revise(graph, "Include the independent check before any owner's decision")
    ticket = ledger.next_actions()["verification_tickets"]["verify-focused"]
    result = cast(EngineVerification, ledger.verify("verify-focused", ticket))
    assert result["outcome"] == "FAIL" and set(result["receipts"]) == {CHECK, "ordinary"}
    proposed = {
        "action": "update-example",
        "execution_id": result["receipts"][CHECK],
        "evidence": "Owner reviewed the proposed file.",
        "files": {path: digest(b"approved")},
    }

    incomplete = ledger.read()
    incomplete["nodes"]["verify-focused"]["engine_verification"]["receipts"].pop("ordinary")
    with pytest.raises(Invalid, match="independent required check: ordinary"):
        bind_engine_request(
            checker, incomplete, focused, incomplete["graph"]["tasks"]["label"], proposed
        )

    ordinary_input.write_text("changed")
    with pytest.raises(Invalid, match="Runner evidence invalidated"):
        ledger.request_approval("verify-focused", ticket, proposed)
    ordinary_input.write_text("current")
    bound = ledger.request_approval("verify-focused", ticket, proposed)
    assert bound["added_preimages"] == {path: "DELETED"}
    assert not (checker / path).exists()
    assert path not in ledger.read()["graph"]["tasks"]["label"]["scope"]
