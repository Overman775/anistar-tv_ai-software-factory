"""D1 controls for correction selection, reservation and technical recovery."""

import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from typing import cast
from unittest.mock import patch

import pytest

from factory.runtime.contracts import EscalationPolicy, ExecutionPolicy
from factory.runtime.implement_runtime import (
    JournalUnstartedObserver,
    _attempt_address,
    record_pilot_cessation,
)
from factory.runtime.scheduling import escalation
from factory.runtime.scheduling.escalation_policy import RepairBudget, correction_decision
from factory.runtime.scheduling.orchestrator_graph import assignment_ticket
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid
from tests.factory.runtime.workflow_fixture import REPORT_FULL_TEST, WorkflowFixture

AUTHOR = "write-label"
TEST = "verify-label"
JUDGE = "review-label"


@pytest.fixture
def factory(request: pytest.FixtureRequest) -> WorkflowFixture:
    fixture = WorkflowFixture(request.addfinalizer)
    fixture.g["agents"]["author"]["profile"] = "middle-implementer"
    fixture.config["_defaults"]["implementer"] = "middle-implementer"
    fixture.config["profiles"]["middle-implementer"]["escalation"] = {
        "to": "senior-implementer",
        "after_failed_attempts": 2,
    }
    fixture.require_fixture_review()
    (command,) = fixture.verification_commands
    fixture.register_checks(
        {
            **command,
            "execution": {
                **command["execution"],
                "argv": [
                    sys.executable,
                    "-c",
                    "from pathlib import Path; "
                    "assert not Path('lib/example.dart').read_text().startswith('red'); "
                    + REPORT_FULL_TEST,
                ],
            },
        }
    )
    return fixture


def check_candidate(
    fixture: WorkflowFixture, revision: int, outcome: str
) -> escalation.CorrectionRequest | None:
    fixture.start(AUTHOR)
    (fixture.root / "lib/example.dart").write_text(f"{outcome} {revision}")
    fixture.ledger.finish(AUTHOR, fixture.report(AUTHOR))
    verification = fixture.verify()
    if outcome == "red":
        assert verification["outcome"] == "FAIL"
        route = escalation.engine_repair(
            fixture.ledger.read(), next(node for node in fixture.g["nodes"] if node["id"] == TEST)
        )
        assert route is not None and route[0] == AUTHOR
        return route[1]
    assert verification["outcome"] == "PASS"
    fixture.start(JUDGE)
    if outcome == "green":
        fixture.ledger.finish(JUDGE, fixture.report(JUDGE, verdict="APPROVE", findings=[]))
        return None
    fixture.ledger.finish(JUDGE, fixture.report(JUDGE, "FAIL", verdict="NEEDS_WORK", findings=[]))
    state = fixture.ledger.read()
    return {
        "author_dispatch_id": state["nodes"][AUTHOR]["dispatch_id"],
        "evidence_node": JUDGE,
        "evidence_dispatch_id": state["nodes"][JUDGE]["dispatch_id"],
        "cause": "review",
        "kind": "quality",
        "reason": "Judge rejected the changed fixture candidate",
        "terminal_evidence": state["nodes"][JUDGE]["report_ref"]["sha256"],
        "handoff": "Repair the witnessed product failure.",
    }


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("kind", "target", "threshold", "failures", "used", "limit", "expected"),
    [
        ("quality", "senior", 2, 1, 0, 5, ("middle", "retry")),
        ("quality", "senior", 2, 2, 1, 5, ("senior", "escalate")),
        ("quality", "human", 1, 4, 4, 5, ("middle", "retry")),
        ("quality", None, 2, 4, 4, 5, ("middle", "retry")),
        ("quality", "senior", 2, 1, 0, 0, ("human", "human")),
        ("quality", "senior", 8, 3, 2, 2, ("human", "human")),
        ("environment", "senior", 2, 4, 1, 1, ("middle", "blocked")),
        ("requirements", "senior", 2, 4, 5, 5, ("middle", "blocked")),
    ],
)
def test_correction_policy(
    kind: str,
    target: str | None,
    threshold: int,
    failures: int,
    used: int,
    limit: int,
    expected: tuple[str, str],
) -> None:
    policy: EscalationPolicy | None = (
        {"to": target, "after_failed_attempts": threshold} if target is not None else None
    )
    assert correction_decision(kind, "middle", policy, failures, used, limit) == expected


@pytest.mark.level("integration")
@pytest.mark.parametrize("accept", (True, False))
def test_five_repairs_across_checks_judge_and_profiles(
    factory: WorkflowFixture, accept: bool
) -> None:
    factory.init()
    for revision in range(6):
        wanted = "green" if accept and revision == 5 else "judge" if revision % 2 else "red"
        request = check_candidate(factory, revision, wanted)
        saved = factory.ledger.read()
        assert RepairBudget(saved, "label").used == revision
        assert saved["nodes"][AUTHOR]["profile"] == (
            "middle-implementer" if revision < 2 else "senior-implementer"
        )
        if request is None:
            factory.ledger.accept("accept-label")
            factory.ledger.archive("completed", "Verified final candidate")
            archived = factory.ledger.history.archived_state(factory.root, saved["run_id"])
            assert archived["status"] == "completed"
            assert RepairBudget(archived, "label").used == 5
            return
        choice = factory.ledger.correct(AUTHOR, request)
        assert choice["decision"] == (
            "human" if revision == 5 else "escalate" if revision == 1 else "retry"
        )
        assert RepairBudget(factory.ledger.read(), "label").used == revision
        assert factory.ledger.correct(AUTHOR, request) == choice
    stop = factory.ledger.next_actions()["task_stops"]["label"]
    assert stop["decision"] == "human" and stop["budget_exhausted"] is True
    with pytest.raises(Invalid, match="Task stopped|Already dispatched"):
        factory.ledger.claim(AUTHOR)
    with pytest.raises(Invalid, match="Budget exhausted"):
        factory.ledger.resume_task("label", "No further correction allowance")


@pytest.mark.level("integration")
def test_competing_claims_and_proven_nonexecution(factory: WorkflowFixture) -> None:
    cast(ExecutionPolicy, factory.config["execution"])["max_repairs"] = 1
    factory.init()
    request = check_candidate(factory, 0, "red")
    assert request is not None
    factory.ledger.correct(AUTHOR, request)
    resumed = Ledger(factory.root)
    state = resumed.read()
    ticket = assignment_ticket(state["run_id"], state["revision"], AUTHOR, 2)
    assert RepairBudget(state, "label").used == 0
    with patch.object(resumed, "save", side_effect=OSError("reservation not persisted")):
        with pytest.raises(OSError, match="not persisted"):
            resumed.claim(AUTHOR, ticket=ticket)
    assert Ledger(factory.root).read() == state

    ready = Barrier(2)

    def compete() -> dict[str, object]:
        ledger = Ledger(factory.root)
        ready.wait(timeout=5)
        return ledger.claim(AUTHOR, ticket=ticket)

    with ThreadPoolExecutor(max_workers=2) as threads:
        first, second = threads.submit(compete), threads.submit(compete)
        claims = [first.result(timeout=10), second.result(timeout=10)]
    assert sum("delivery" in claim for claim in claims) == 1
    assert sum(claim.get("replayed") is True for claim in claims) == 1
    restarted = Ledger(factory.root)
    assert restarted.claim(AUTHOR, ticket=ticket)["replayed"] is True
    restarted.unknown(AUTHOR, "Launch interrupted", expected_dispatch=ticket)
    assert RepairBudget(Ledger(factory.root).read(), "label").used == 1
    with pytest.raises(Invalid, match="previous assignment|retry a live"):
        restarted.retry(AUTHOR, "recovery", "Resume repair", "No evidence yet")
    address = _attempt_address(restarted, AUTHOR)
    with restarted.locked():
        proof = JournalUnstartedObserver(restarted).observe(address)
        assert proof is not None and proof.kind == "not_created"
        record_pilot_cessation(restarted, restarted.read(), proof, stopped=False)
    reconciled = Ledger(factory.root).read()
    assert reconciled["nodes"][AUTHOR]["status"] == "blocked"
    assert RepairBudget(reconciled, "label").used == 0
    restarted.retry(AUTHOR, "recovery", "Resume the same repair", proof.proof_id)
    assert RepairBudget(Ledger(factory.root).read(), "label").used == 0
    factory.claim(AUTHOR)
    reclaimed = Ledger(factory.root).read()
    assert RepairBudget(reclaimed, "label").used == 1
    same_intent = [
        event["repair"]["author_dispatch_id"]
        for event in reclaimed["events"]
        if event["event"] == "reserved" and "repair" in event
    ]
    assert same_intent == [request["author_dispatch_id"]] * 2
    assert reclaimed["counters"] == {"label:recovery": 1}


@pytest.mark.level("integration")
@pytest.mark.parametrize("revision", ("revise", "reintake"))
@pytest.mark.parametrize("allowance", (0, 1))
def test_instruction_revision_cannot_reopen_rejected_author(
    factory: WorkflowFixture, revision: str, allowance: int
) -> None:
    cast(ExecutionPolicy, factory.config["execution"])["max_repairs"] = allowance
    factory.init()
    request = check_candidate(factory, 0, "red")
    assert request is not None
    before = factory.ledger.read()
    graph = deepcopy(before["graph"])
    writer = next(node for node in graph["nodes"] if node["id"] == AUTHOR)
    writer["read"] = [*writer.get("read", []), "AGENTS.md"]
    if revision == "revise":
        factory.ledger.revise(graph, "Add the repository guidance to the author brief")
    else:
        factory.ledger.reintake(graph, "Refresh author guidance", "Owner approved revision")
    revised = factory.ledger.read()
    assert revised["nodes"][AUTHOR] == before["nodes"][AUTHOR]
    assert revised["nodes"][TEST] == before["nodes"][TEST]
    with pytest.raises(Invalid, match="Already dispatched|Attempt already issued"):
        factory.claim(AUTHOR)
    decision = factory.ledger.correct(AUTHOR, request)
    assert RepairBudget(factory.ledger.read(), "label").used == 0
    if allowance == 0:
        assert decision["decision"] == "human"
        assert factory.ledger.next_actions()["task_stops"]["label"]["budget_exhausted"]
        return
    assert decision["decision"] == "retry"
    pending = factory.ledger.read()
    factory.ledger.reintake(pending["graph"], "Refresh while repair is pending", "Owner approved")
    assert factory.ledger.read()["nodes"][AUTHOR]["repair"] == pending["nodes"][AUTHOR]["repair"]
    factory.claim(AUTHOR)
    assigned = factory.ledger.read()
    assert (
        assigned["nodes"][AUTHOR]["repair"]["author_dispatch_id"] == request["author_dispatch_id"]
    )
    assert RepairBudget(assigned, "label").used == 1


@pytest.mark.level("integration")
def test_gate_only_revision_rechecks_without_reopening_rejected_author(
    factory: WorkflowFixture,
) -> None:
    factory.init()
    assert check_candidate(factory, 0, "red") is not None
    rejected = factory.ledger.read()
    factory.ledger.expand_scope("label", ["lib/evidence.txt"], "Expand the verification scope")
    pending = factory.ledger.read()
    assert pending["nodes"][TEST]["status"] == "pending"
    graph = deepcopy(pending["graph"])
    writer = next(node for node in graph["nodes"] if node["id"] == AUTHOR)
    writer["read"] = [*writer.get("read", []), "AGENTS.md"]
    factory.ledger.revise(graph, "Add guidance while gate recheck is pending")
    assert factory.ledger.read()["nodes"][AUTHOR] == rejected["nodes"][AUTHOR]
    assert factory.verify()["outcome"] == "FAIL"
    assert RepairBudget(factory.ledger.read(), "label").used == 0


@pytest.mark.level("integration")
def test_ambiguous_check_preserves_both_assignments_of_one_author(
    factory: WorkflowFixture,
) -> None:
    cast(ExecutionPolicy, factory.config["execution"])["max_repairs"] = 0
    writer = next(node for node in factory.g["nodes"] if node["id"] == AUTHOR)
    second = "write-more"
    path = "lib/more.dart"
    factory.g["nodes"].append({**writer, "id": second, "owns": [path]})
    next(node for node in factory.g["nodes"] if node["id"] == TEST)["depends_on"].append(second)
    factory.g["tasks"]["label"]["scope"].append(path)
    (factory.root / path).write_text("original")
    factory.init()
    for node in (AUTHOR, second):
        factory.start(node)
        (factory.root / ("lib/example.dart" if node == AUTHOR else path)).write_text(f"red {node}")
        factory.ledger.finish(node, factory.report(node))
    assert factory.verify()["outcome"] == "FAIL"
    previous = factory.ledger.read()
    assert TEST not in factory.ledger.next_actions()["verification_repairs"]
    graph = deepcopy(previous["graph"])
    for graph_node in graph["nodes"]:
        if graph_node["id"] in (AUTHOR, second):
            graph_node["read"] = ["AGENTS.md"]
    factory.ledger.revise(graph, "Refresh author context while attribution is unresolved")
    saved = factory.ledger.read()
    for node in (AUTHOR, second):
        assert saved["nodes"][node] == previous["nodes"][node]
        with pytest.raises(Invalid, match="Already dispatched|Attempt already issued"):
            factory.claim(node)
    assert not saved.get("corrections") and not saved.get("escalation_stops")
    assert RepairBudget(saved, "label").used == 0


@pytest.mark.level("integration")
@pytest.mark.parametrize("failed_task", ("integrated", "second"))
def test_rejected_gate_preserves_only_writers_in_its_candidate(
    factory: WorkflowFixture, failed_task: str
) -> None:
    cast(ExecutionPolicy, factory.config["execution"])["max_repairs"] = 0
    factory.batch()
    factory.g["agents"]["second-author"] = deepcopy(factory.g["agents"]["author"])
    second = next(node for node in factory.g["nodes"] if node["id"] == "write-second")
    second.update(agent="second-author", owns=["lib/second.dart"])
    factory.g["tasks"]["second"].update(scope=["lib/second.dart"], independent_review=False)
    factory.g["tasks"]["integrated"]["scope"].append("lib/second.dart")
    (factory.root / "lib/second.dart").write_text("original")
    (command,) = factory.verification_commands
    factory.register_checks(
        {
            **command,
            "execution": {
                **command["execution"],
                "argv": [
                    sys.executable,
                    "-c",
                    "from pathlib import Path; assert not Path('verification-fails').exists(); "
                    + REPORT_FULL_TEST,
                ],
            },
        }
    )
    factory.init()
    assert check_candidate(factory, 0, "green") is None
    factory.ledger.accept("accept-label")
    factory.start("write-second")
    factory.ledger.finish("write-second", factory.report("write-second"))
    if failed_task == "integrated":
        assert factory.verify("verify-second")["outcome"] == "PASS"
        factory.ledger.accept("accept-second")
    gate = "verify-all" if failed_task == "integrated" else "verify-second"
    (factory.root / "verification-fails").touch()
    assert factory.verify(gate)["outcome"] == "FAIL"
    previous = factory.ledger.read()
    if failed_task == "integrated":
        assert gate not in factory.ledger.next_actions()["verification_repairs"]
    graph = deepcopy(previous["graph"])
    for graph_node in graph["nodes"]:
        if graph_node["id"] in (AUTHOR, "write-second"):
            graph_node["read"] = ["AGENTS.md"]
    factory.ledger.revise(graph, "Update guidance without assigning the gate failure")
    saved = factory.ledger.read()
    for node in (AUTHOR, "write-second"):
        if node == AUTHOR and failed_task == "second":
            assert saved["nodes"][node]["status"] == "pending"
            continue
        assert saved["nodes"][node] == previous["nodes"][node]
        with pytest.raises(Invalid, match="Already dispatched|Attempt already issued"):
            factory.claim(node)
    assert not saved.get("corrections")
