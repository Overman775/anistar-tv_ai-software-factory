"""Exercise the shared SQLite admission and persistent request identity."""

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import yaml

from factory.database.provider import current_database
from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs.binding import Binding, Lease
from factory.isolated_runs.contracts import (
    Answer,
    Base,
    BranchDelivery,
    JournalStatus,
    NodeStatus,
    Request,
    Result,
    Run,
)
from factory.isolated_runs.host import Host, serve, wake
from factory.isolated_runs.receiver import Observation, settled_review_workers
from factory.paths import FACTORY_ROOT
from factory.processes.records import Attempt, ProcessRun, ProcessState
from factory.runtime.workflow_core import Invalid, atomic_json, digest
from tests.factory.runtime.workflow_fixture import WorkflowFixture

BASE = "a" * 40
ACCEPTED = "b" * 40
GRAPH = (FACTORY_ROOT / "graphs" / "isolated-run.yaml").read_text(encoding="utf-8")


class RegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(scratch)
        self.registry = Registry(self.root)

    def request(self, number: int, *, predecessor: str | None = None) -> Run:
        request = Request(key=str(number), task="task", predecessor=predecessor)
        return Run(
            id=f"run-{number:012x}",
            request=request,
            definition=GRAPH,
            definition_sha256=digest(GRAPH.encode("utf-8")),
            config_path=".factory/factory.yaml",
            mode="container" if number % 2 else "worktree",
            stage="queued",
            created_at=float(number),
            base=Base(commit=BASE, branch="main") if predecessor is None else None,
            predecessor=predecessor,
        )

    def submit(self, run: Run) -> Run:
        return self.registry.submit(run.request, run.config_path, lambda: run)

    def test_request_is_replayed_before_mutable_inputs_are_read(self) -> None:
        run = self.request(1)

        def unexpected() -> Run:
            self.fail("Retry recaptured mutable inputs")

        self.assertFalse(self.registry.list())
        self.assertFalse((self.root / ".factory").exists())
        self.assertEqual(self.submit(run), run)
        self.assertEqual(Registry(self.root).submit(run.request, run.config_path, unexpected), run)
        with self.assertRaisesRegex(Invalid, "different inputs"):
            self.registry.submit(
                run.request.model_copy(update={"task": "different"}), run.config_path, unexpected
            )
        self.assertEqual(self.registry.list(), [run])

    def test_one_slot_for_both_modes_with_two_concurrent_admissions(self) -> None:
        one, two = [self.submit(self.request(number)) for number in (1, 2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: Registry(self.root).admit(lambda _config: 1), range(2)))
        self.assertTrue(self.registry.get(one.id).reserved)
        self.assertFalse(self.registry.get(two.id).reserved)
        self.registry.admit(lambda _config: 2)
        self.assertTrue(self.registry.get(two.id).reserved)

    def test_submission_during_idle_handoff_is_observed_by_a_host(self) -> None:
        run = self.request(1)
        passes: list[Host] = []

        def idle_pass(host: Host) -> None:
            passes.append(host)
            if len(passes) == 1:
                self.submit(run)
                wake(self.root, start=lambda *_args, **_kwargs: serve(self.root))
            else:
                self.registry.stop(run.id, "idle handoff fixture settled")

        with patch.object(Host, "serve", new=idle_pass):
            serve(self.root)
        self.assertEqual(len(passes), 2)
        self.assertIsNotNone(self.registry.get(run.id).finished_at)

    def test_host_status_retains_the_original_ticket_and_acknowledged_answer(self) -> None:
        run = self.submit(self.request(1))
        reply = Answer(question="previous-question", text="Proceed")
        progress = JournalStatus(
            revision=3,
            status="active",
            nodes={"write": NodeStatus(status="running", attempt=1, dispatch_id="a" * 32)},
            answers={reply.question: reply.text},
        )
        run = self.registry.change(
            run.id, lambda current: current.model_copy(update={"answer": reply})
        )
        Host(self.root).observe_facts(run, Observation(process="alive", journal_status=progress))
        saved = Registry(self.root).get(run.id)
        self.assertEqual(saved.public(detail=True)["journal_status"], progress.model_dump())
        self.assertEqual(saved.public(detail=True)["answer"], reply.model_dump())
        summary = saved.public()["journal_status"]
        assert isinstance(summary, dict)
        self.assertNotIn("answers", summary)
        self.assertNotIn("answer", saved.public())

    def test_dependency_blocks_only_that_request_and_uses_pinned_accepted_sha(self) -> None:
        parent = self.submit(self.request(1))
        child = self.submit(self.request(2, predecessor=parent.id))
        unrelated = self.submit(self.request(3))
        for _ in range(3):
            self.registry.admit(lambda _config: 2)
        self.assertFalse(self.registry.get(child.id).reserved)
        self.assertTrue(self.registry.get(unrelated.id).reserved)
        self.registry.change(
            parent.id,
            lambda run: run.model_copy(
                update={
                    "reserved": False,
                    "finished_at": 4.0,
                    "result": Result(outcome="completed", reason="accepted", accepted_sha=ACCEPTED),
                }
            ),
        )
        self.registry.admit(lambda _config: 2)
        admitted = self.registry.get(child.id)
        self.assertTrue(admitted.reserved)
        self.assertIsNotNone(admitted.base)
        assert admitted.base is not None
        self.assertEqual(admitted.base.commit, ACCEPTED)

    def test_queue_cancel_and_retarget_cycle_leave_no_environment(self) -> None:
        parent = self.submit(self.request(1))
        child = self.submit(self.request(2, predecessor=parent.id))
        grandchild = self.submit(self.request(3, predecessor=child.id))
        with self.assertRaisesRegex(Invalid, "cycle"):
            self.registry.retarget(child.id, grandchild.id)
        cancelled = self.registry.stop(child.id, "owner stop")
        self.assertEqual(self.registry.stop(child.id, "repeat"), cancelled)
        self.assertEqual(cancelled.result, Result(outcome="cancelled", reason="owner stop"))
        self.assertFalse(cancelled.reserved)
        self.assertIsNone(cancelled.resource_id)

    def test_worker_limits_are_shared_per_pool_and_do_not_overbook_on_retry(self) -> None:
        one, two = [self.submit(self.request(number)) for number in (1, 2)]
        self.registry.admit(lambda _config: 2)
        self.registry.admit(lambda _config: 2)
        native_one = Lease(run_id=one.id, dispatch="c" * 32, pool="native")
        native_two = Lease(run_id=two.id, dispatch="d" * 32, pool="native")
        acp_two = Lease(run_id=two.id, dispatch="e" * 32, pool="acpx:remote")
        self.assertTrue(self.registry.worker_lease(native_one, 1))
        registry = Registry(self.root)
        self.assertTrue(registry.worker_lease(native_one, 1))
        self.assertFalse(registry.worker_lease(native_two, 1))
        self.assertTrue(registry.worker_lease(acp_two, 1))
        registry.release_workers(one.id, [native_one.dispatch])
        self.assertFalse(registry.worker_lease(native_one, 1))
        self.assertTrue(registry.worker_lease(native_two, 1))

    def test_shared_claim_cannot_overtake_isolated_lease_after_preview(self) -> None:
        shared = WorkflowFixture(self.addCleanup)
        shared.config["_limits"]["native"] = 2
        shared.init()
        selected = shared.ledger.root / ".factory/factory.yaml"
        selected.parent.mkdir(exist_ok=True)
        policy = yaml.safe_load(Path(shared.config["_path"]).read_text(encoding="utf-8"))
        policy["native"]["max_parallel_agents"] = 1
        selected.write_text(yaml.safe_dump(policy), encoding="utf-8")
        registry = Registry(shared.ledger.root)
        run = self.request(1)
        registry.submit(run.request, run.config_path, lambda: run)
        registry.admit(lambda _config: 1)
        lease = Lease(run_id=run.id, dispatch="b" * 32, pool="native")
        next_lease = Lease(run_id=run.id, dispatch="c" * 32, pool="native")
        available = shared.ledger.worker_pool_available

        def grant_between_preview_and_save(pool: str, profile_limit: int) -> bool:
            allowed = available(pool, profile_limit)
            self.assertTrue(registry.worker_lease(lease, 1))
            return allowed

        with (
            patch.object(shared.ledger, "worker_pool_available", grant_between_preview_and_save),
            self.assertRaisesRegex(Invalid, "QUEUED_CAPACITY"),
        ):
            shared.claim("write-label")
        self.assertEqual(shared.ledger.read()["nodes"]["write-label"]["status"], "pending")
        self.assertFalse(available("native", 2))
        registry.release_workers(run.id, [lease.dispatch])
        shared.claim("write-label")
        self.assertFalse(available("native", 2))
        self.assertFalse(registry.worker_lease(next_lease, 1))

    def test_review_worker_holds_the_same_pool_until_a_terminal_observation(self) -> None:
        owner, neighbor = [self.submit(self.request(number)) for number in (1, 2)]
        self.registry.admit(lambda _config: 2)
        self.registry.admit(lambda _config: 2)
        review_id = "code-review-" + "a" * 28
        review_worker = Lease(
            run_id=owner.id, dispatch="b" * 32, pool="native", review_id=review_id
        )
        next_worker = Lease(run_id=neighbor.id, dispatch="c" * 32, pool="native")
        binding = Binding(
            run_id=owner.id,
            workspace=str(self.root),
            config_path=".factory/factory.yaml",
            task="task",
            mode="container",
        )
        control = self.root / "control"
        leases = control / "leases"
        leases.mkdir(parents=True)
        atomic_json(control / "start.json", binding.model_dump(mode="json"))
        for suffix in ("request", "granted"):
            (leases / f"{review_worker.dispatch}.{suffix}").write_text(
                review_worker.model_dump_json(), encoding="utf-8"
            )
        attempt = Attempt(
            role="reviewer", node="reviewer", dispatch=review_worker.dispatch, number=1
        )
        repository = current_database().processes
        review = repository.create(
            self.root,
            ProcessRun(
                run_id=review_id,
                process="code-review",
                subject={},
                definitions={},
                handlers={},
                state=ProcessState(phase="review", attempts={"reviewer": [attempt]}),
                revision=0,
            ),
        )
        self.assertTrue(self.registry.worker_lease(review_worker, 1))
        self.assertFalse(self.registry.worker_lease(next_worker, 1))
        self.assertEqual(settled_review_workers(control, binding), [])
        review.state.attempts["reviewer"][0].status = "done"
        repository.save(self.root, review, "receipt", "submit", "finished", {})
        settled = settled_review_workers(control, binding)
        self.assertEqual(settled, [review_worker.dispatch])
        self.registry.release_workers(owner.id, settled)
        self.assertTrue(self.registry.worker_lease(next_worker, 1))

    def test_admission_follows_the_definition_pinned_to_each_request(self) -> None:
        first = self.submit(self.request(1))
        revised = GRAPH.replace("admitted, target: prepare", "admitted, target: preflight")
        revised = revised.replace("  prepare:\n", "  preflight:\n")
        second = self.submit(
            self.request(2).model_copy(
                update={"definition": revised, "definition_sha256": digest(revised.encode())}
            )
        )
        self.registry.admit(lambda _config: 2)
        self.registry.admit(lambda _config: 2)
        snapshots = Registry(self.root)
        self.assertEqual(snapshots.get(first.id).stage, "prepare")
        self.assertEqual(snapshots.get(second.id).stage, "preflight")
        self.assertEqual(snapshots.get(second.id).operation, "preparation")

    def test_requested_publication_survives_slot_release_and_registry_reopen(self) -> None:
        original = self.request(1)
        destination = BranchDelivery(branch="feature/fixture")
        request = original.request.model_copy(update={"delivery": destination})
        run = self.submit(original.model_copy(update={"request": request}))
        self.assertFalse(self.registry.pending_publication())
        self.registry.change(
            run.id,
            lambda record: record.model_copy(
                update={
                    "result": Result(outcome="completed", reason="accepted", accepted_sha=ACCEPTED),
                    "archive": "archive",
                    "reserved": True,
                    "stage": "finalize",
                }
            ),
        )
        self.registry.finalize(run.id)
        registry = Registry(self.root)
        self.assertEqual(registry.pending_publication()[0].request.delivery, destination)
        self.assertFalse(registry.get(run.id).reserved)
        registry.change(
            run.id, lambda record: record.model_copy(update={"requested_delivery_done": True})
        )
        self.assertFalse(registry.pending_publication())
