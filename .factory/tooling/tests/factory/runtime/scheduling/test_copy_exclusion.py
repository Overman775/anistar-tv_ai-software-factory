"""Control and Ledger serialize a physical copy across independent processes."""

import multiprocessing
import os
from multiprocessing.connection import Connection
from pathlib import Path
from uuid import uuid4

import pytest

from factory.contracts.admission import WorkerBinding, WorkerEvidence, WorkerScope
from factory.contracts.runs import RunAddress
from factory.database.sqlite import isolated_run_registry
from factory.database.sqlite.adapter import use_project_store
from factory.database.sqlite.isolated_run_registry import Registry
from factory.database.sqlite.workflow_db import database, request_worker_slot
from factory.isolated_runs.binding import Lease, worker_ticket
from factory.isolated_runs.host import Host
from factory.isolated_runs.receiver_driver import _hold_task_checkout
from factory.locations import ProjectLocations, attach_project, copy_grant, resolve_project
from factory.project.profile_io import use_project_locations
from factory.runtime.workflow_core import Invalid
from tests.factory.isolated_runs.test_public_intake import Intake
from tests.factory.isolated_runs.test_registry import bind_fixture_receipt
from tests.factory.project.test_local_config import installation_at
from tests.factory.runtime.store_fixture import overwrite
from tests.factory.runtime.workflow_fixture import WorkflowFixture

pytestmark = pytest.mark.level("integration")


def _admit(
    locations: ProjectLocations, run_id: str, channel: Connection, record: Path, worker: bool
) -> None:
    root = locations.workspace.root.directory
    with channel, use_project_store(locations), use_project_locations(locations):
        registry = Registry(root)
        channel.send("ready")
        assert channel.recv() == "admit"
        registry.admit(lambda _: 1)
        admitted = registry.get(run_id).reserved
        if admitted:
            if worker:
                generation = "a" * 32
                factory_id = registry.project_id(create=True)
                assert factory_id is not None
                registry.change(
                    run_id,
                    lambda run: run.model_copy(
                        update={"resource_id": str(root), "start_attempt_id": generation}
                    ),
                )
                scope = WorkerScope(
                    address=RunAddress(factory_id=factory_id, run_id=run_id),
                    resource_id=str(root),
                    start_attempt_id=generation,
                )
                ticket = worker_ticket(
                    scope, Lease(run_id=run_id, dispatch="b" * 32, pool="native")
                )
                assert registry.request_worker_slot(ticket, 1)
                binding = WorkerBinding(node_id="writer", handle="synthetic", generation=0)
                registry.confirm_worker_binding(ticket, binding)
                registry.reconcile_worker(
                    WorkerEvidence(ticket=ticket, status="unknown", binding=binding)
                )
            record.write_text("started", encoding="utf-8")
        channel.send(admitted)
        assert channel.recv() == "finish"
        if admitted:
            record.write_text("finished", encoding="utf-8")


def _read(channel: Connection) -> object:
    assert channel.poll(20), "No admission checkpoint from child"
    return channel.recv()


@pytest.mark.skipif(os.name != "posix", reason="Installed Local requires POSIX")
def test_alias_and_restart_preserve_the_physical_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    first = installation_at(tmp_path / "first")
    second = installation_at(tmp_path / "second")
    intake = Intake(first, source)
    intake.approve()
    one = intake.submit(intake.propose()["id"], key="first")["id"]
    canonical = intake.root
    alias = tmp_path / "same-physical-copy"
    alias.symlink_to(canonical, target_is_directory=True)
    intake.home, intake.root = second, alias
    assert "project init to attach and approve" in intake.propose(code=1)
    first_copy = resolve_project(first, canonical)
    assert first_copy is not None
    # Exercise Registry admission below the public trust boundary. The first
    # installation owns host discovery for this checkout; the second only
    # gets an independent fixture Registry for the same physical copy.
    second_copy = attach_project(second, alias)
    assert first_copy.control_state != second_copy.control_state
    assert first_copy.workspace == second_copy.workspace
    with use_project_store(first_copy), use_project_locations(first_copy):
        queued = Registry(canonical).get(one)
    request = queued.request.model_copy(update={"key": "second"})
    rival = queued.model_copy(update={"id": "run-" + uuid4().hex[:12], "request": request})
    with use_project_store(second_copy), use_project_locations(second_copy):
        two = Registry(canonical).submit(request, rival.config_path, lambda: rival).id

    distinct = tmp_path / "independent"
    distinct.mkdir()
    independent = Intake(second, distinct)
    independent.approve()
    independent_id = independent.submit(independent.propose()["id"], key="independent")["id"]
    other_copy = attach_project(second, independent.root)
    ctx = multiprocessing.get_context("spawn")
    pairs = [ctx.Pipe() for _ in range(3)]
    locs = [first_copy, second_copy, other_copy]
    runs = [one, two, independent_id]
    records = [tmp_path / f"effects-{i}" for i in range(3)]
    children = [
        ctx.Process(target=_admit, args=(loc, run_id, pipe[1], record, i != 2))
        for i, (loc, run_id, pipe, record) in enumerate(
            zip(locs, runs, pairs, records, strict=True)
        )
    ]
    try:
        for child, pipe in zip(children, pairs, strict=True):
            child.start()
            pipe[1].close()
        for pipe in pairs:
            assert _read(pipe[0]) == "ready"
        for pipe in pairs:
            pipe[0].send("admit")
        outcomes = [_read(pipe[0]) for pipe in pairs]
        assert outcomes[2] is True and sum(outcome is True for outcome in outcomes[:2]) == 1
        winner, loser = (0, 1) if outcomes[0] else (1, 0)
        assert records[winner].read_text() == "started"
        assert not records[loser].exists()
        assert records[2].read_text() == "started"
        children[winner].kill()
        children[winner].join(10)
        assert not children[winner].is_alive() and children[winner].exitcode

        def pending() -> bool:
            with use_project_store(locs[loser]), use_project_locations(locs[loser]):
                registry = Registry(canonical)
                registry.admit(lambda _: 1)
                return not registry.get(runs[loser]).reserved

        assert pending()
        with use_project_store(locs[winner]), use_project_locations(locs[winner]):
            host = Host(canonical)
            run = host.registry.get(runs[winner])
            assert run.reserved and run.copy_grant is not None
            [admission] = run.worker_admissions.values()
            assert admission.evidence is not None and admission.evidence.status == "unknown"
            stopped = host.registry.stop(run.id, "Dispose of synthetic reservation")
            assert stopped.reserved and stopped.stop_reason is not None
            run.copy_grant.verify()
            for _ in range(2):
                host.tick(host.registry.get(run.id), 0)
            with pytest.raises(Invalid, match="Run receipt is missing"):
                host.registry.finalize(run.id)
            archived = host.registry.get(run.id)
            assert archived.operation == "archive" and archived.result is not None
            receipt = bind_fixture_receipt(canonical, archived.transition("retained"))
            recorded = host.registry.get(run.id)
            assert recorded.result_id == receipt.result_id
            with pytest.raises(Invalid, match="await verified reconciliation"):
                host.registry.finalize(run.id)
            run.copy_grant.verify()
            evidence = WorkerEvidence(
                ticket=admission.ticket,
                status="effects_stopped",
                binding=admission.binding,
                operation_key="c" * 64,
                proof_id="fixture confirms the only synthetic effect process exited",
            )
            host.registry.reconcile_worker(evidence)
            host.registry.release_worker_slot(evidence)
            finished = host.registry.finalize(run.id, observed=recorded)
            assert finished.finished_at is not None and finished.result_id == receipt.result_id
        with monkeypatch.context() as failed_commit:

            def interrupted(*args: object) -> None:
                raise RuntimeError("Controller interrupted before SQLite commit")

            failed_commit.setattr(isolated_run_registry, "_store", interrupted)
            with pytest.raises(RuntimeError, match="before SQLite commit"):
                pending()
        with use_project_store(locs[loser]), use_project_locations(locs[loser]):
            assert not Registry(canonical).get(runs[loser]).reserved
        assert not copy_grant(
            locs[winner], locs[winner].workspace, "different-reservation"
        ).acquire()
        assert not pending()
        assert records[winner].read_text() == "started"
        assert not records[loser].exists()
        assert records[2].read_text() == "started"
        pairs[2][0].send("finish")
        children[2].join(10)
        assert children[2].exitcode == 0 and records[2].read_text() == "finished"
    finally:
        for child, pair in zip(children, pairs, strict=True):
            if child.is_alive():
                child.kill()
            if child.pid is not None:
                child.join(10)
            pair[0].close()
            pair[1].close()


def test_ledger_keeps_unknown_writer_until_reconciled(request: pytest.FixtureRequest) -> None:
    fixture = WorkflowFixture(request.addfinalizer, programmatic=True)
    fixture.parallel_graph()
    fixture.init()
    fixture.claim("worker0")
    fixture.ledger.unknown("worker0", "No response from the previous assignment")
    with pytest.raises(Invalid, match="QUEUED_COPY"):
        fixture.claim("worker1")
    fixture.ledger.resolve("worker0", "blocked", "Fixture confirms no effects were delivered")
    fixture.claim("worker1")
    assert fixture.ledger.read()["nodes"]["worker1"]["status"] == "reserved"


def test_checkout_revalidation_holds_only_the_affected_task(request: pytest.FixtureRequest) -> None:
    fixture = WorkflowFixture(request.addfinalizer, programmatic=True)
    fixture.parallel_graph()
    fixture.init()
    _hold_task_checkout(fixture.ledger, "worker0", "Reconcile task checkout to its pinned input")
    next_actions = fixture.ledger.next_actions()["assignment_tickets"]
    assert "worker0" not in next_actions and "worker1" in next_actions
    assert fixture.ledger.read()["nodes"]["worker0"]["attempt"] == 0
    fixture.ledger.resume_task("task0", "Confirmed the retained copy matches the new input")
    assert "worker0" in fixture.ledger.next_actions()["assignment_tickets"]


def test_acceptance_waits_for_an_independent_writer(request: pytest.FixtureRequest) -> None:
    fixture = WorkflowFixture(request.addfinalizer, programmatic=True)
    fixture.batch()
    fixture.g["tasks"]["second"].update(scope=["lib/second.dart"], depends_on=[])
    fixture.g["tasks"]["integrated"]["scope"].append("lib/second.dart")
    writer = next(node for node in fixture.g["nodes"] if node["id"] == "write-second")
    writer.update(owns=["lib/second.dart"], depends_on=[])
    fixture.init()
    fixture.start("write-label")
    fixture.ledger.finish("write-label", fixture.report("write-label"))
    verification = fixture.verify()
    assert verification["outcome"] == "PASS" and verification["receipts"]
    fixture.claim("write-second")
    assert "accept-label" not in fixture.ledger.next_actions()["acceptance"]
    with pytest.raises(Invalid, match="QUEUED_SNAPSHOT"):
        fixture.ledger.accept("accept-label")
    fixture.ledger.unknown("write-second", "Delivery unresolved")
    fixture.ledger.resolve("write-second", "blocked", "Fixture confirms no effects were delivered")
    fixture.ledger.accept("accept-label")


def test_writer_waits_for_open_review(request: pytest.FixtureRequest) -> None:
    fixture = WorkflowFixture(request.addfinalizer, programmatic=True)
    fixture.require_fixture_review()
    state = fixture.init()
    state["review_bindings"] = {
        "review-label": {
            "key": "pending-review",
            "snapshot_id": "a" * 64,
            "obligations": "fixture",
            "review_id": "code-review-" + "a" * 28,
        }
    }
    overwrite(fixture.ledger, state)
    with pytest.raises(Invalid, match="QUEUED_SNAPSHOT"):
        fixture.claim("write-label")
    binding = state["review_bindings"]["review-label"]
    binding["report"] = {
        "review_id": binding["review_id"],
        "version": 1,
        "snapshot_id": "a" * 64,
        "sha256": "b" * 64,
    }
    overwrite(fixture.ledger, state)
    fixture.claim("write-label")


def test_engine_reservation_keeps_existing_pool_grant(request: pytest.FixtureRequest) -> None:
    fixture = WorkflowFixture(request.addfinalizer, programmatic=True)
    fixture.init()
    fixture.start("write-label")
    fixture.ledger.finish("write-label", fixture.report("write-label"))
    before = fixture.ledger.read()
    node = "verify-label"
    actions = fixture.ledger.next_actions()
    assert node not in actions["assignment_tickets"]
    dispatch = actions["verification_tickets"][node]
    with database(fixture.root) as db:
        assert request_worker_slot(db, before["run_id"], dispatch, "native", "shared", 3)
        expected = db.execute(
            "SELECT dispatch_id,pool,status FROM worker_requests ORDER BY seq"
        ).fetchall()
    assert (dispatch, "native", "granted") in expected
    before["nodes"][node] = {"status": "reserved", "attempt": 1, "dispatch_id": dispatch}
    fixture.ledger.save(before, "reserved", node=node, dispatch_id=dispatch)
    with database(fixture.root) as db:
        assert (
            db.execute(
                "SELECT dispatch_id,pool,status FROM worker_requests ORDER BY seq"
            ).fetchall()
            == expected
        )
