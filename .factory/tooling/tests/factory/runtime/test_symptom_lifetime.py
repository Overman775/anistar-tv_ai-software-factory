import json
import sys
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.runtime.contracts import EngineVerification
from factory.runtime.implement_runtime import (
    correct_managed_worktree_failure,
    drive_managed_worktree_graph,
)
from factory.runtime.reports import role_material
from factory.runtime.scheduling.escalation_policy import RecoveryBudget, RepairBudget
from factory.runtime.transitions.checks import engine_evidence
from factory.runtime.workflow import Invalid, Ledger
from factory.runtime.workflow_core import graph_identity
from tests.factory.cli_invocation import invoke_cli
from tests.factory.runtime.workflow_fixture import WorkflowFixture

pytestmark = pytest.mark.level("integration")
AUTHOR = "write-label"
VERIFY = "verify-label"
LABEL = "lib/example.dart"


def _counted_fixture(
    request: pytest.FixtureRequest, *, last_profile: bool = False
) -> WorkflowFixture:
    f = WorkflowFixture(request.addfinalizer)
    if last_profile:
        f.config["profiles"]["implementer"]["escalation"] = {
            "to": "human",
            "after_failed_attempts": 1,
        }
    (f.root / "significant.txt").write_text("data")
    (f.root / "label_check.py").write_text(
        "from pathlib import Path\n"
        "print('executed label regression', flush=True)\n"
        "print('FACTORY_TEST_SELECTION "
        '{"mode":"filtered","selected":1,"completed":1}\', flush=True)\n'
        "assert Path('significant.txt').read_text(), 'missing label configuration'\n"
        "assert Path('lib/example.dart').read_text() == 'fixed', 'label differs'\n"
    )
    f.register_checks(
        {
            "id": "behavior",
            "kind": "tests",
            "level": "slice",
            "method": "Execute the single label regression",
            "execution": {
                "argv": [sys.executable, "label_check.py"],
                "cwd": ".",
                "mode": "filtered",
                "inputs": ["label_check.py", "significant.txt"],
                "timeout_seconds": 10,
            },
        }
    )
    f.init()
    return f


def _author(f: WorkflowFixture, content: str) -> str:
    f.start(AUTHOR)
    (f.root / LABEL).write_text(content)
    f.ledger.finish(AUTHOR, f.report(AUTHOR))
    return f.ledger.read()["nodes"][AUTHOR]["dispatch_id"]


@pytest.mark.parametrize(
    ("runner", "source", "outcome", "exit_code"),
    [
        (
            "pytest",
            "import pytest\ndef test_label():\n    pytest.skip('missing equipment')\n",
            "BLOCKED",
            0,
        ),
        ("pytest", "def test_label():\n    assert True\n", "BLOCKED", 0),
        ("pytest", "def test_label():\n    assert False\n", "FAIL", 1),
        (
            "unittest",
            "import unittest\n"
            "class Label(unittest.TestCase):\n"
            "    def test_label(self):\n"
            "        self.assertEqual(1, 1)\n"
            "    @unittest.skip('optional equipment')\n"
            "    def test_optional(self):\n"
            "        pass\n",
            "PASS",
            0,
        ),
    ],
    ids=["all-skipped", "no-proof", "actual-failure", "completed-with-skip"],
)
def test_full_suite_requires_actual_completion(
    request: pytest.FixtureRequest, runner: str, source: str, outcome: str, exit_code: int
) -> None:
    f = WorkflowFixture(request.addfinalizer)
    path = "test_label.py"
    (f.root / path).write_text(source)
    args = ["-q", "-p", "no:cacheprovider", path] if runner == "pytest" else ["test_label"]
    f.register_checks(
        {
            "id": "behavior",
            "kind": "tests",
            "level": "slice",
            "method": "Run the registered label suite",
            "execution": {
                "argv": [sys.executable, "-m", runner, *args],
                "cwd": ".",
                "inputs": [path],
                "timeout_seconds": 20,
            },
        }
    )
    f.init()
    _author(f, "fixed")
    result = f.verify()
    assert result["outcome"] == outcome
    state = f.ledger.read()
    record = state["executions"][result["receipts"]["behavior"]]
    assert record["result"]["exit_code"] == exit_code
    if outcome == "BLOCKED":
        assert "full test selection/completion" in (record.get("error") or "")
    if outcome == "PASS":
        assert record["selection"] == {"mode": "full", "selected": 2, "completed": 1, "skipped": 1}
        node = next(item for item in state["graph"]["nodes"] if item["id"] == VERIFY)
        assert engine_evidence(f.ledger, state, node, {})["outcome"] == "PASS"
        record.pop("selection")
        assert engine_evidence(f.ledger, state, node, {})["outcome"] == "BLOCKED"


def _reservations(ledger: Ledger) -> list[str]:
    return [event["role"] for event in ledger.read()["events"] if event["event"] == "reserved"]


@pytest.mark.parametrize("repair", ["fixed", "broken", "different wrong label"])
def test_obvious_failed_selected_check_assigns_one_repair(
    request: pytest.FixtureRequest, repair: str
) -> None:
    f = _counted_fixture(request)
    writer = _author(f, "broken")
    ticket = f.ledger.next_actions()["verification_tickets"][VERIFY]
    failed = f.ledger.verify(VERIFY, ticket)
    assert failed.get("outcome") == "FAIL", _command_output(f)
    f.ledger = Ledger(f.root)
    assert failed == f.ledger.verify(VERIFY, ticket)
    assert _physical_invocations(f) == 1

    def drive(node: str) -> None:
        state = f.ledger.read()
        if state["nodes"][node]["status"] == "pending":
            assert node == AUTHOR
            _author(f, repair if len(state["corrections"]) == 1 else "fixed")

    with patch(
        "factory.runtime.implement_runtime._managed_stop_proof", return_value="writer stopped"
    ):
        drive_managed_worktree_graph(f.ledger, drive, stopped=lambda: False, finalize=lambda: None)
    state = f.ledger.read()
    changed_failure = repair not in {"fixed", "broken"}
    assert state["corrections"][0]["identity"][1] == writer
    assert _reservations(f.ledger) == ["implementer"] * (3 if changed_failure else 2)
    assert RepairBudget(state, "label").used == (2 if changed_failure else 1)
    assert _physical_invocations(f) == (3 if changed_failure else 2)
    statuses = [receipt["status"] for receipt in state["executions"].values()]
    expected = (
        ["FAIL", "FAIL", "PASS"]
        if changed_failure
        else ["FAIL", "PASS" if repair == "fixed" else "FAIL"]
    )
    assert statuses == expected
    assert state["nodes"][VERIFY]["status"] == ("blocked" if repair == "broken" else "done")
    if repair == "broken":
        assert f.ledger.next_actions()["verification_repairs"] == {}


def _block(f: WorkflowFixture, symptom: str, stage: str = "UNKNOWN_CAUSE") -> str:
    f.start(AUTHOR)
    f.ledger.finish(
        AUTHOR,
        f.report(AUTHOR, "BLOCKED", stage_result=stage, summary=symptom, evidence=symptom),
    )
    return f.ledger.read()["nodes"][AUTHOR]["dispatch_id"]


def _command_output(f: WorkflowFixture) -> list[str]:
    return [(f.root / row["output"]).read_text() for row in f.ledger.read()["executions"].values()]


def _physical_invocations(f: WorkflowFixture) -> int:
    return sum(
        output.splitlines().count("executed label regression") for output in _command_output(f)
    )


def _confirm_diagnosis(f: WorkflowFixture, diagnosis: str) -> tuple[str, EngineVerification]:
    diagnostic_ticket = f.ledger.read()["nodes"][diagnosis]["dispatch_id"]
    role_material.note(
        f.ledger,
        diagnosis,
        diagnostic_ticket,
        "repro",
        {
            "kind": "request-check",
            "checks": ["behavior"],
            "paths": [LABEL],
            "observation": "Reproduce the output discrepancy",
        },
    )
    probe = role_material.authorize_check(f.ledger, diagnosis, diagnostic_ticket, "repro")[
        "verification_node"
    ]
    result = f.verify(probe)
    assert result["outcome"] == "FAIL"
    f.ledger.finish(
        diagnosis,
        f.report(
            diagnosis,
            stage_result="ROOT_CAUSE_FOUND",
            role_material=[
                {
                    "kind": "reproduction",
                    "observation": "Read the label from the supplied candidate",
                    "paths": [LABEL],
                },
                {
                    "kind": "cause",
                    "observation": "The label producer writes the placeholder value",
                    "paths": [LABEL],
                    "receipts": [result["receipts"]["behavior"]],
                },
            ],
        ),
    )
    return probe, result


def _refresh_stale_diagnosis(f: WorkflowFixture, diagnosis: str, symptom: str) -> None:
    f.ledger = Ledger(f.root)
    before = f.ledger.read()
    reference = before["nodes"][diagnosis]["report_ref"]
    assert "significant.txt" not in before["graph"]["tasks"]["label"]["scope"]
    with pytest.raises(Invalid, match="probe evidence is current"):
        f.ledger.retry(
            diagnosis,
            "recovery",
            "Check freshness",
            reference["sha256"],
            expected_dispatch=reference["dispatch_id"],
        )
    (f.root / "significant.txt").write_text("new probe configuration")
    assert not correct_managed_worktree_failure(f.ledger, f.ledger.read())
    questions: list[str] = []
    drive_managed_worktree_graph(
        f.ledger,
        lambda _: None,
        stopped=lambda: False,
        finalize=lambda: None,
        escalate=questions.append,
    )
    assert len(questions) == 1
    assert "stale probe" in questions[0] and f"workflow retry {diagnosis} recovery" in questions[0]
    with pytest.raises(Invalid, match="stale probe"):
        f.ledger.correct(
            AUTHOR,
            {
                "author_dispatch_id": symptom,
                "evidence_node": AUTHOR,
                "evidence_dispatch_id": symptom,
                "diagnosis_dispatch_id": reference["dispatch_id"],
                "cause": "tests",
                "kind": "quality",
                "reason": "Repair the confirmed defect",
                "terminal_evidence": "Writer stopped",
                "handoff": "Correct the label",
            },
        )
    assert f.ledger.read() == before
    f.ledger.retry(
        diagnosis,
        "recovery",
        "Check the changed probe input",
        reference["sha256"],
        expected_dispatch=reference["dispatch_id"],
    )
    f.ledger = Ledger(f.root)
    state = f.ledger.read()
    assert f.ledger.next_actions()["runnable"] == [diagnosis]
    assert state["report_index"][reference["dispatch_id"]] == reference
    assert RepairBudget(state, "label").used == 0
    assert RecoveryBudget.for_task(state, "label").used == 1


@pytest.mark.parametrize("drift_before_repair", [False, True])
def test_diagnosis_binds_one_symptom_and_survives_later_work(
    request: pytest.FixtureRequest, drift_before_repair: bool
) -> None:
    f = _counted_fixture(request)
    first = _block(f, "Label producer yields conflicting observations")
    response = invoke_cli(
        [
            "workflow",
            "--workspace",
            str(f.root),
            "--config",
            f.config["_path"],
            "status",
            "--json",
        ],
        cwd=Path.cwd(),
    )
    assert response.returncode == 0, response.stderr + response.stdout
    actions = json.loads(response.stdout)["result"]
    assert "bound BugHunter diagnosis" in actions["blockers"][AUTHOR]
    assert AUTHOR not in actions["repair_routes"]
    assert AUTHOR not in actions["corrections"]
    with pytest.raises(Invalid, match="requires diagnosis before retry"):
        f.ledger.retry(AUTHOR, "recovery", "Skip the diagnosis", "Author stopped")
    with pytest.raises(Invalid, match="bound BugHunter diagnosis"):
        f.ledger.correct(
            AUTHOR,
            {
                "author_dispatch_id": first,
                "evidence_node": AUTHOR,
                "evidence_dispatch_id": first,
                "cause": "tests",
                "kind": "environment",
                "reason": "Treat this as a technical failure",
                "terminal_evidence": "Author stopped",
                "handoff": "Try again",
            },
        )
    with patch(
        "factory.runtime.implement_runtime._managed_stop_proof", return_value="worker stopped"
    ):
        assert correct_managed_worktree_failure(f.ledger, f.ledger.read())
        f.ledger = Ledger(f.root)
        diagnosis = "diagnose-" + first
        assert not correct_managed_worktree_failure(f.ledger, f.ledger.read())
        f.start(diagnosis)
        packet = f.ledger.packet(diagnosis)
        [evidence] = packet["correction"]["verification_failures"]
        assert evidence["report"]["dispatch_id"] == first
        probe, probe_result = _confirm_diagnosis(f, diagnosis)
        if drift_before_repair:
            _refresh_stale_diagnosis(f, diagnosis, first)
            f.start(diagnosis)
            new_probe, new_result = _confirm_diagnosis(f, diagnosis)
            assert new_probe != probe and new_result != probe_result
            assert f.ledger.read()["nodes"][probe]["engine_verification"] == probe_result
        f.ledger = Ledger(f.root)
        done = f.ledger.read()["nodes"][diagnosis]["dispatch_id"]
        assert correct_managed_worktree_failure(f.ledger, f.ledger.read())
        [record] = f.ledger.read()["corrections"]
        assert record["diagnosis_report_ref"]["dispatch_id"] == done
        _author(f, "fixed")
        assert f.verify()["outcome"] == "PASS"
        green = f.ledger.read()["nodes"][VERIFY]["dispatch_id"]

        # A later authorized change reruns verification, with the solved
        # investigation retained at its original dispatch.
        proposal = deepcopy(f.ledger.read()["graph"])
        writer_node = next(node for node in proposal["nodes"] if node["id"] == AUTHOR)
        writer_node["handoff_inputs"] = [LABEL]
        f.ledger.revise(proposal, "Authorize the next input in the writer handoff")
        (f.root / "significant.txt").write_text("new check input")
        _author(f, "fixed")
        assert f.verify()["outcome"] == "PASS"
        after = f.ledger.read()
        assert after["nodes"][VERIFY]["dispatch_id"] != green
        assert after["nodes"][diagnosis]["dispatch_id"] == done
        assert after["nodes"][probe]["engine_verification"] == probe_result
        assert _physical_invocations(f) == (4 if drift_before_repair else 3)
        assert diagnosis not in f.ledger.next_actions()["runnable"]
        assert "accept-label" in f.ledger.next_actions()["acceptance"]

        proposal = deepcopy(after["graph"])
        writer_node = next(node for node in proposal["nodes"] if node["id"] == AUTHOR)
        del writer_node["handoff_inputs"]
        f.ledger.revise(proposal, "Revisit contradictory evidence")
        other = _block(f, "The downstream reader now contradicts the producer observation")
        assert correct_managed_worktree_failure(f.ledger, f.ledger.read())
        assert f.ledger.next_actions()["runnable"] == ["diagnose-" + other]
        assert f.ledger.read()["nodes"][diagnosis]["dispatch_id"] == done
    assert _reservations(f.ledger).count("bug-hunter") == (2 if drift_before_repair else 1)


def test_technical_report_does_not_start_diagnosis_or_debit(
    request: pytest.FixtureRequest,
) -> None:
    f = _counted_fixture(request, last_profile=True)
    _block(f, "Command is unavailable in the selected profile", "BLOCKED_TOOL_ERROR")
    state = f.ledger.read()
    assert not correct_managed_worktree_failure(f.ledger, state)
    assert f.ledger.read() == state
    assert "repair" not in state["nodes"][AUTHOR]
    assert not state.get("escalation_stops")
    assert _reservations(f.ledger) == ["implementer"]


def test_same_ticket_revalidates_passed_receipt_after_metadata_revision(
    request: pytest.FixtureRequest,
) -> None:
    f = _counted_fixture(request)
    _author(f, "fixed")
    ticket = f.ledger.next_actions()["verification_tickets"][VERIFY]
    result = f.ledger.verify(VERIFY, ticket)
    assert result.get("outcome") == "PASS", _command_output(f)
    proposal = deepcopy(f.ledger.read()["graph"])
    accept = next(node for node in proposal["nodes"] if node["stage"] == "accept")
    accept["handoff_inputs"] = [LABEL]
    f.ledger.revise(proposal, "Clarify the acceptance handoff")
    f.ledger = Ledger(f.root)
    assert f.ledger.verify(VERIFY, ticket) == result
    assert _physical_invocations(f) == 1
    (f.root / "significant.txt").write_text("different declared input")
    with pytest.raises(Invalid, match="stale engine verification"):
        f.ledger.verify(VERIFY, ticket)
    assert _physical_invocations(f) == 1
    f.ledger.retry(
        VERIFY,
        "recovery",
        "Refresh stale data input",
        graph_identity(result),
        expected_dispatch=ticket,
    )
    assert f.verify()["outcome"] == "PASS"
    assert _physical_invocations(f) == 2
