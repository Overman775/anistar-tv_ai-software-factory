"""Parent termination and maintenance share the exact persisted Review reservations."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from factory.database.provider import current_database
from factory.database.sqlite import review_db
from factory.database.sqlite.adapter import use_project_store
from factory.locations import Installation, ProjectLocations
from factory.maintenance import blockers
from factory.processes import engine
from factory.processes.records import ProcessRun, ProcessState
from factory.project.profile_io import fingerprint, use_project_locations
from factory.review import review_run
from factory.review.report_versions import evidence_requests, origin_identity, versioned_report
from factory.runtime.contracts import State
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid
from tests.factory.cli_invocation import invoke_cli
from tests.factory.integrations.test_shared_tools import installed as installed
from tests.factory.integrations.test_shared_tools import projects as projects
from tests.factory.runtime.workflow_fixture import WorkflowFixture

pytestmark = pytest.mark.level("integration")


def create_review(
    root: Path,
    owner: review_run.ManagedReviewOwner,
    *,
    pending: bool = False,
    parent: str | None = None,
    completed: bool = False,
) -> None:
    facts: dict[str, Any] = {
        "final": [
            {
                "result": {
                    "pipeline_status": "COMPLETE" if completed else "INCOMPLETE",
                    "snapshot_id": owner.snapshot_id,
                }
            }
        ]
    }
    if pending:
        facts["executing"] = {"behavior": {"request": "original-check"}}
    current_database().processes.create(
        root,
        ProcessRun(
            run_id=owner.review_id,
            process="code-review",
            subject={
                "manifest": {"snapshot_id": owner.snapshot_id},
                "workspace": str(root),
                "implement_parent": parent or owner.run_id,
            },
            definitions={},
            handlers={},
            state=ProcessState(phase="reading", facts=facts),
            revision=0,
        ),
    )

    if completed:

        def publish(run: ProcessRun, _selected: engine.Offer) -> dict[str, Any]:
            run.state.terminal = "completed"
            run.state.phase = "archived"
            return {"terminal": "completed"}

        engine.change(root, "code-review", owner.review_id, "publish", "stopped", {}, publish)


def _stop(root: Path, owner: review_run.ManagedReviewOwner) -> None:
    def settle(run: ProcessRun, _selected: engine.Offer) -> dict[str, Any]:
        del run.state.facts["executing"]
        return {"request": "original-check", "outcome": "stopped"}

    engine.change(
        root, "code-review", owner.review_id, "stop:original-check", "stopped", {}, settle
    )


def _link(state: State, owner: review_run.ManagedReviewOwner) -> None:
    state.setdefault("review_bindings", {})[owner.node_id] = {
        "key": owner.key,
        "obligations": owner.obligations,
        "review_id": owner.review_id,
        "snapshot_id": owner.snapshot_id,
    }
    state["events"].append(
        {
            "event": "review_reserved",
            "at": 1.0,
            "node": owner.node_id,
            "review_snapshot_id": owner.snapshot_id,
            "review_obligations": owner.obligations,
            "request_id": owner.key,
        }
    )


def test_parent_cannot_archive_until_the_original_review_check_stops(
    request: pytest.FixtureRequest,
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    fixture.init()
    root = fixture.root
    ledger = fixture.ledger
    state = ledger.read()
    state["final_review"] = {"launch": "auto", "mode": "auto", "base_sha": "c" * 40}
    owner = review_run.ManagedReviewOwner(state["run_id"], "verify-review", "a" * 64, "b" * 64)
    unrelated = review_run.ManagedReviewOwner("run-ffffffffffff", owner.node_id, "a" * 64, "b" * 64)
    _link(state, owner)
    ledger.save(state, "fixture_linked")
    create_review(root, owner, pending=True)
    create_review(root, unrelated)
    repo = current_database().processes

    with pytest.raises(Invalid, match=f"{owner.review_id}.*original-check"):
        ledger.archive("cancelled", "Owner stopped")
    with pytest.raises(Invalid, match=f"{owner.review_id}.*original-check"):
        ledger.archive("completed", "Claimed success")
    assert ledger.read()["status"] == "active"
    assert repo.get(root, owner.review_id).state.facts["executing"]["behavior"]["request"] == (
        "original-check"
    )
    assert repo.history(root, owner.review_id) == []

    # Reopen the Ledger and settle the original reservation, then retry the same operation.
    ledger = Ledger(root)
    _stop(root, owner)
    with pytest.raises(Invalid, match="has no completed outcome"):
        ledger.archive("completed", "Claimed success")
    assert ledger.read()["status"] == "active"
    first = ledger.archive("cancelled", "Owner stopped")
    assert Ledger(root).archive("cancelled", "Owner stopped") == first
    archived = ledger.read()
    outcomes = [e for e in archived["events"] if e["event"] == "review_reconciled"]
    assert [(e["handoff"], e["status"]) for e in outcomes] == [(owner.review_id, "cancelled")]
    assert [e["event"] for e in repo.history(root, owner.review_id)] == ["stopped", "cancel"]
    assert repo.get(root, unrelated.review_id).state.terminal is None


def test_missing_link_and_wrong_parent_hold_without_changing_review(
    request: pytest.FixtureRequest,
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    fixture.init()
    root, ledger = fixture.root, fixture.ledger
    state = ledger.read()
    state["final_review"] = {"launch": "auto", "mode": "auto", "base_sha": "c" * 40}
    owner = review_run.ManagedReviewOwner(state["run_id"], "verify-review", "a" * 64, "b" * 64)
    _link(state, owner)
    ledger.save(state, "fixture_linked")
    with pytest.raises(Invalid, match=f"missing Review record.*{owner.review_id}"):
        ledger.archive("cancelled", "Scoped stop")
    create_review(root, owner, parent="run-ffffffffffff")
    repo = current_database().processes
    with pytest.raises(Invalid, match="differs from the owned snapshot"):
        ledger.archive("cancelled", "Scoped stop")
    assert repo.get(root, owner.review_id).state.terminal is None
    assert repo.history(root, owner.review_id) == []


def test_complete_requires_the_exact_linked_report(request: pytest.FixtureRequest) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    fixture.init()
    fixture.complete()
    root, ledger = fixture.root, fixture.ledger
    state = ledger.read()
    state["final_review"] = {"launch": "auto", "mode": "auto", "base_sha": "c" * 40}
    owner = review_run.ManagedReviewOwner(state["run_id"], "verify-review", "a" * 64, "b" * 64)
    _link(state, owner)
    create_review(root, owner, completed=True)
    run = current_database().processes.get(root, owner.review_id)
    correct, _ = versioned_report(run)
    binding = state["review_bindings"][owner.node_id]
    binding["report"] = {**correct, "sha256": "f" * 64}
    ledger.save(state, "fixture_linked")
    with pytest.raises(Invalid, match="exact report"):
        ledger.archive("completed", "Accepted")
    state = ledger.read()
    state["review_bindings"][owner.node_id]["report"] = correct
    ledger.save(state, "fixture_synchronized")
    assert ledger.archive("completed", "Accepted") == Ledger(root).archive("completed", "Accepted")
    outcomes = [e for e in ledger.read()["events"] if e["event"] == "review_reconciled"]
    assert [(e["handoff"], e["status"]) for e in outcomes] == [(owner.review_id, "completed")]


def test_project_review_status_and_maintenance_use_the_same_reservation(
    installed: Installation,
    projects: tuple[ProjectLocations, ProjectLocations],
) -> None:
    first, second = projects
    owner = review_run.ManagedReviewOwner("run-111111111111", "verify-review", "a" * 64, "b" * 64)
    root = first.workspace.root.directory
    other_root = second.workspace.root.directory
    with use_project_store(first), use_project_locations(first):
        create_review(root, owner, pending=True)
        listed = invoke_cli(["review", "run", "list"], cwd=root)
        assert listed.returncode == 0, listed
        status = review_run.saved_status(
            root, *current_database().inspect_processes(root, "code-review", owner.review_id)[0]
        )
        assert status["project"] == first.project.local_id
        assert status["parent"] == owner.run_id and not status["handlers_match"]
        assert status["outstanding_work"] == [
            {
                "kind": "check",
                "operation": "behavior",
                "id": "original-check",
                "status": "unsettled",
            }
        ]
    with use_project_store(second), use_project_locations(second):
        assert not current_database().inspect_processes(other_root, "code-review")
        create_review(other_root, owner)
        review_run.cancel_managed_review(other_root, owner, owner.review_id, "Done independently")

    busy = blockers(installed, frozenset({"ocr"}))
    assert [(item.project, item.id) for item in busy] == [(first.project.local_id, owner.review_id)]
    assert "original-check" in busy[0].reason
    with use_project_store(first), use_project_locations(first):
        _stop(root, owner)
        review_run.cancel_managed_review(root, owner, owner.review_id, "Reconciled")
    assert not blockers(installed, frozenset({"ocr"}))


def test_reconciliation_retains_cancel_after_the_selected_incomplete_report(
    request: pytest.FixtureRequest,
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    fixture.init()
    root, ledger = fixture.root, fixture.ledger
    state = ledger.read()
    state["final_review"] = {"launch": "auto", "mode": "auto", "base_sha": "c" * 40}
    owner = review_run.ManagedReviewOwner(state["run_id"], "verify-review", "a" * 64, "b" * 64)
    not_started = review_run.ManagedReviewOwner(
        state["run_id"], "never-started", "c" * 64, "d" * 64
    )
    _link(state, owner)
    _link(state, not_started)
    state["review_bindings"][not_started.node_id].pop("review_id")
    policy: dict[str, Any] = {"grouping": {"max_files": 4}}
    repo = current_database().processes
    repo.create(
        root,
        ProcessRun(
            run_id=owner.review_id,
            process="code-review",
            subject={
                "manifest": {"snapshot_id": owner.snapshot_id},
                "workspace": str(root),
                "implement_parent": owner.run_id,
                "rules_policy": {**policy, "id": fingerprint(policy)},
            },
            definitions={"code-review": "name: original"},
            handlers={},
            state=ProcessState(phase="intake"),
            revision=0,
        ),
    )
    for rev in range(1, 19):
        child = repo.get(root, owner.review_id)
        if rev == 17:
            child.state.facts["final"] = [
                {
                    "result": {
                        "pipeline_status": "INCOMPLETE",
                        "snapshot_id": owner.snapshot_id,
                        "rules_policy_id": fingerprint(policy),
                    }
                }
            ]
        repo.save(root, child, f"review-{rev}", f"command-{rev}", "fixture", {})
    child = repo.get(root, owner.review_id)
    ref, _ = versioned_report(child)
    state["review_bindings"][owner.node_id]["report"] = ref
    ledger.save(
        state,
        "review_linked",
        node=owner.node_id,
        handoff=owner.review_id,
        request_id=owner.key,
        sha256=ref["sha256"],
        review_origin_id=origin_identity(child),
        review_report=ref,
    )
    ledger.archive("cancelled", "Owner stopped")
    closed = ledger.read()
    events = {
        event["handoff"]: event
        for event in closed["events"]
        if event["event"] == "review_reconciled"
    }
    assert events[not_started.review_id]["status"] == "not_started"
    assert "review_revision" not in events[not_started.review_id]
    assert "review_state_id" not in events[not_started.review_id]
    terminal = events[owner.review_id]
    assert terminal["status"] == "cancelled" and terminal["review_revision"] == 19
    assert terminal["review_state_id"] == repo.history(root, owner.review_id)[-1]["state_id"]
    requests, unseen = evidence_requests(closed)
    assert unseen == {not_started.review_id}
    source = review_db.database_path(root)
    target = root / "review-cut.sqlite3"
    review_db.project_cuts(source, target, requests, unseen, lambda _, __: {})
    with closing(sqlite3.connect(target)) as detached:
        detached.execute("BEGIN")
        key = review_db.cut_ids(detached)[owner.review_id]
        selected = review_db.read_cut(detached, owner.review_id, key, requests[owner.review_id])
        assert selected.publications[0].revision == 17
        assert selected.transitions[-1].revision == 19
        historical, _ = review_db.read_publication(detached, selected, ref)
        assert historical.state.terminal is None
        expected = requests[owner.review_id]
        assert expected.closure is not None
        with pytest.raises(Invalid, match="parent or reconciliation"):
            review_db.read_cut(
                detached,
                owner.review_id,
                key,
                replace(
                    expected, closure=expected.closure.model_copy(update={"state_id": "e" * 64})
                ),
            )
    with review_db.database(root, write=True) as db:
        db.execute(
            "DELETE FROM process_transitions WHERE run_id=? AND revision=19", (owner.review_id,)
        )
    fresh = root / "missing-reconciliation.sqlite3"
    with pytest.raises(Invalid, match="Missing accepted Review boundary"):
        review_db.project_cuts(source, fresh, requests, unseen, lambda _, __: {})
    assert not fresh.exists()
