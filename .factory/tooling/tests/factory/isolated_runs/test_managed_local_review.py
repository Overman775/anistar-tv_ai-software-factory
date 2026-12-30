"""Drive protected native Review with a private repo, real store and fixture model output."""

import json
import sys
from contextlib import ExitStack, chdir
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import Mock, patch

import pytest
import yaml

from factory.database.sqlite.adapter import storage_file
from factory.environment import use_environment
from factory.isolated_runs import macos_worker, receiver_lifecycle, receiver_reviews
from factory.isolated_runs.binding import CONTROL, Binding
from factory.paths import FACTORY_ROOT
from factory.processes import engine
from factory.project.profile_io import load_profile
from factory.review import command_execution, followup_checks, review_run, subject
from factory.review.protocol.contracts import wire_identity
from factory.review.report_versions import versioned_report
from factory.review.run_tool_checks import run_command
from factory.runtime import final_review, verifier
from factory.runtime.contracts import ExecutionReceipt, ReviewBinding, StageFacts, State
from factory.runtime.run_journal import RunJournal
from factory.runtime.transitions import checks
from factory.runtime.workflow_core import atomic_json, digest, lock
from tests.factory.review.cycle_fixture import ReviewCycleFixture
from tests.factory.review.test_followup_registry import CASE, SCRIPT
from tests.factory.review.test_followup_registry import profile as followup_profile
from tests.factory.review.test_review_cycle import assessment_for, lens_results
from tests.factory.runtime.workflow_fixture import WorkflowFixture

_FIXTURE_TURN = """\
import json, pathlib, socket, sys
channel, reply, thread, mode = sys.argv[1:]
sys.stdin.buffer.read()
def event(value):
    print(json.dumps(value), flush=True)
event({"type": "thread.started", "thread_id": thread})
event({"type": "turn.started"})
with socket.socket(socket.AF_UNIX) as client:
    client.connect(channel)
    request = json.loads(reply)
    client.sendall(json.dumps({**request, "handle": "other"}).encode() + b"\\n")
    assert json.loads(client.makefile("rb").readline())["ok"] is False
with socket.socket(socket.AF_UNIX) as client:
    client.connect(channel)
    client.sendall(reply.encode() + b"\\n")
    assert json.loads(client.makefile("rb").readline())["ok"] is True
with socket.socket(socket.AF_UNIX) as client:
    client.connect(channel)
    client.sendall(reply.encode() + b"\\n")
    assert json.loads(client.makefile("rb").readline())["ok"] is True
if mode == "edit":
    pathlib.Path("lib/reader-write.txt").write_text("reader")
if mode == "interrupted":
    sys.exit(2)
event({"type": "turn.completed"})
"""


@pytest.mark.level("integration")
@pytest.mark.skipif(sys.platform != "darwin", reason="Native macOS Review worker")
@pytest.mark.parametrize(
    ("workspace_mode", "outcome"),
    [
        ("shared", "approved"),
        ("worktree", "approved"),
        ("worktree", "edit"),
        ("shared", "interrupted"),
        ("shared", "returned"),
        ("shared", "followup"),
        ("shared", "command"),
        ("shared", "stop-reserved-check"),
        ("shared", "stop-unknown-check"),
        ("shared", "stop-completed-check"),
        ("shared", "stop-reserved-followup"),
        ("shared", "stop-unknown-followup"),
        ("shared", "reserved"),
        ("shared", "bound"),
    ],
)
def test_local_review_uses_bound_reader_and_cessation(
    tmp_path: Path, workspace_mode: Literal["shared", "worktree"], outcome: str
) -> None:
    root = (tmp_path / "project").resolve()
    profile = root / ".factory/project/project.yaml"
    profile.parent.mkdir(parents=True)
    baseline_paths = ["AGENTS.md", profile.relative_to(root).as_posix()]
    command_fixture = outcome in {"command", "followup"} or outcome.startswith("stop-")
    if command_fixture:
        profile.write_text(yaml.safe_dump(followup_profile(tmp_path / "selection.jsonl")))
        (root / "check_player.py").write_text(SCRIPT)
        baseline_paths.append("check_player.py")
    else:
        profile.write_text("id: fixture\n")
    (root / "AGENTS.md").write_text("Fixture policy.\n")
    fixture = ReviewCycleFixture(root, baseline_paths=baseline_paths)
    policy_base = fixture.base_sha
    if workspace_mode == "worktree":
        (root / "owner.txt").write_text("Private owner input\n")
        fixture._git("add", "owner.txt")
        fixture._git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "Synthetic Worktree start",
        )
    start = fixture.head_sha()
    control = tmp_path / "control"
    control.mkdir()
    parent = "run-" + root.name.encode().hex()[:4] + macos_worker._digest(str(root).encode())[:8]
    binding = Binding(
        run_id=parent,
        workspace=str(root),
        config_path=".factory/factory.yaml",
        task="Review the fixture change",
        mode=workspace_mode,
        base_sha=start,
        review_policy_base_sha=policy_base if start != policy_base else None,
    )
    (control / "start.json").write_text(binding.model_dump_json())
    model_profile = {
        "runner": "native",
        "harness": "codex",
        "enforcement": "instructions",
        "model": "fixture",
    }
    with use_environment({CONTROL: str(control)}), chdir(root):
        request: dict[str, Any] = {
            "mode": "local",
            "target": "Independent fixture review",
            "command_selection_reason": "The fixture exercises the native Review assignment.",
            "base_sha": start,
            "scope_files": [*fixture.scope, "owner.txt"] if start != policy_base else fixture.scope,
            **({"policy_base_sha": policy_base} if start != policy_base else {}),
            "context": {
                "sources": [
                    {
                        "id": "request",
                        "locator": "user:request",
                        "content": "Record the return",
                        "captured_at": "fixture",
                    }
                ],
                "requirements": [
                    {"id": "AC1", "source_id": "request", "text": "Record the return"}
                ],
                "limitations": [],
                "pr": None,
            },
        }
        if command_fixture:
            request["additional_checks"] = [
                {
                    "id": "ordinary",
                    "kind": "tests",
                    "method": "Check the neighboring scenario.",
                    "execution": {
                        "argv": [
                            sys.executable,
                            "-B",
                            "check_player.py",
                            "PlayerTests.test_ordinary_exit",
                        ],
                        "cwd": ".",
                        "timeout_seconds": 20,
                        "mode": "filtered",
                        "inputs": ["check_player.py"],
                    },
                }
            ]
        if start != policy_base:
            with pytest.raises(ValueError, match="trusted Worktree binding"):
                subject.capture({**request, "policy_base_sha": start}, root / ".factory")
        candidate, _ = subject.capture_local(
            root,
            FACTORY_ROOT,
            base=start,
            scope=request["scope_files"],
            profile=None,
            policy_base=binding.review_policy_base_sha,
        )
        owner = review_run.ManagedReviewOwner(
            parent, "verifier-fixture", candidate["id"], "obligations"
        )
        opened = review_run.initialize_request(request, owner.key, candidate=candidate)
        review_id = opened["run_id"]
        review_binding: ReviewBinding = {
            "key": owner.key,
            "snapshot_id": candidate["id"],
            "obligations": owner.obligations,
            "review_id": review_id,
        }
        ledger = Mock()
        ledger.root = root
        state = cast(
            State,
            {
                "run_id": parent,
                "workspace": str(root),
                "status": "active",
                "revision": 1,
                "nodes": {},
                "events": [],
                "final_review": {"launch": "auto"},
                "review_bindings": {owner.node_id: review_binding},
                "config": {
                    "_defaults": {"judge": "reader", "reviewer": "reader"},
                    "profiles": {"reader": model_profile},
                    "models": {"fixture": {"id": "fixture", "effort": "low"}},
                },
            },
        )
        ledger.read.return_value = state
        ledger.active_commands.return_value = {}
        run = review_run.record(review_id)
        manifest = run.subject["manifest"]
        assert run.subject["tool_revision"] == policy_base
        assert manifest["local_snapshot"]["base_sha"] == start
        assert fixture.added_path in manifest["local_snapshot"]["files"]
        assert "owner.txt" not in manifest["local_snapshot"]["files"]
        draft_seed = tmp_path / "candidate"
        draft_seed.mkdir()
        for name in fixture.scope:
            if (root / name).is_file():
                path = draft_seed / name
                path.parent.mkdir(exist_ok=True)
                path.write_bytes((root / name).read_bytes())
        entries, _ = macos_worker.snapshot_tree(draft_seed)
        seed = macos_worker.PublishedCandidate(draft_seed, entries, fixture.scope)

        launches = []

        def fixture_argv(profile: macos_worker.MacProfile) -> list[str]:
            job = review_run.managed_review_job(root, parent, review_id)
            assert job is not None and profile.review is not None
            assert not profile.owns
            packet = review_run.managed_review_packet(root, job)
            action = profile.review["submission"]
            if action == "decision-submit":
                value = assessment_for(packet)
            elif job.node == "reviewer-main":
                value = lens_results(packet, fixture.deleted_path)
                if outcome.endswith("followup"):
                    value["questions"] = [_history_question()]
            elif job.node == "reviewer-targeted:history":
                assert packet["session"]["mode"] == "isolated"
                receipt = packet["followup_check_receipt"]
                assert receipt["status"] == "PASS"
                assert receipt["stages"][0]["selection"]["tests"] == [CASE]
                value = {
                    "question_id": "history",
                    "criterion_id": "AC1",
                    "status": "established",
                    "reason": "The registered test confirmed the exit behavior.",
                    "evidence": [{"kind": "tool", "tool_id": "late-response", "command_index": 0}],
                }
            else:
                value = {**wire_identity(manifest), "code_verdict": "APPROVE"}
                if outcome == "returned":
                    value.update(
                        code_verdict="RETHINK",
                        semantic_gap="The intended return needs an owner decision.",
                    )
            request = macos_worker._mcp_tool_request(
                {"action": "submit_review", "value": value},
                profile.node_id,
                profile.dispatch_id,
                profile.review,
            )
            launches.append(job.dispatch)
            return [
                sys.executable,
                "-c",
                _FIXTURE_TURN,
                str(profile.socket),
                json.dumps(request),
                job.dispatch,
                outcome if action == "finish" else "approved",
            ]

        with (
            patch.object(macos_worker, "_codex_argv", side_effect=fixture_argv),
            patch.object(macos_worker, "codex_executable", return_value="fixture"),
            patch.object(macos_worker, "_published_candidate", return_value=seed),
            patch.object(review_run, "review_worker_slot"),
            patch.object(command_execution, "run_command", wraps=run_command) as physical,
        ):
            if outcome.startswith("stop-"):
                if outcome.endswith("followup"):
                    for _ in range(2):
                        assert (
                            receiver_reviews.drive_local_review(ledger, control, binding, review_id)
                            == "progress"
                        )
                _stop_review_check(ledger, control, binding, review_id, outcome, physical)
                assert len(launches) == (2 if outcome.endswith("followup") else 0)
                return
            original = _recover_before_review(
                ledger, control, binding, review_id, outcome, physical
            )
            assert not launches
            for _ in range(2):
                assert (
                    receiver_reviews.drive_local_review(ledger, control, binding, review_id)
                    == "progress"
                )
            if outcome == "followup":
                _recover_command_result(ledger, control, binding, review_id, followup=True)
                assert physical.call_count == 2
                assert (
                    receiver_reviews.drive_local_review(ledger, control, binding, review_id)
                    == "progress"
                )
            if workspace_mode == "worktree" and outcome == "approved":
                with (
                    patch.object(macos_worker, "_seal_review", side_effect=OSError("Lost seal")),
                    pytest.raises(OSError, match="Lost seal"),
                ):
                    receiver_reviews.drive_local_review(ledger, control, binding, review_id)
                assert "final" not in review_run.record(review_id).state.facts
            assert (
                receiver_reviews.drive_local_review(ledger, control, binding, review_id)
                == "progress"
            )
            assert (
                receiver_reviews.drive_local_review(ledger, control, binding, review_id) == "held"
            )

        saved = review_run.record(review_id)
        assert original in {None, launches[0]}
        assert len(set(launches)) == len(launches) == (4 if outcome == "followup" else 3)
        assert not list(control.rglob("applied.json"))
        assert fixture.head_sha() == start
        assert not (root / "lib/reader-write.txt").exists()
        if outcome in {"approved", "followup", "command", "reserved", "bound"}:
            verifier._require_native_review_identity(state, saved, review_binding)
            reference, report = versioned_report(saved)
            assert reference["snapshot_id"] == candidate["id"]
            assert report["code_verdict"] == "APPROVE"
            assert len(saved.state.facts["final"]) == 1
            if outcome == "followup":
                assert set(saved.state.facts["followup_receipts"]) == {"history"}
                assert len(saved.state.attempts["reviewer-targeted:history"]) == 1
            state["nodes"]["author"] = {
                "status": "done",
                "attempt": 1,
                "dispatch_id": "a" * 32,
                "handle": saved.state.attempts["reviewer-main"][-1].handle or "",
            }
            with pytest.raises(ValueError, match="independent verdict"):
                verifier._require_native_review_identity(state, saved, review_binding)
            fixture.change_bytes()
            with pytest.raises(ValueError, match="snapshot drift"):
                subject.fresh(saved.subject)
        elif outcome == "returned":
            _, report = versioned_report(saved)
            assert report["code_verdict"] == "RETHINK"
            assert verifier.blocks_approval(report)
        else:
            assert saved.state.terminal is None
            assert "final" not in saved.state.facts
            assert saved.state.facts["managed_review_blocker"]["dispatch"] == launches[-1]


def _stop_review_check(
    ledger: Mock, control: Path, binding: Binding, review_id: str, outcome: str, physical: Mock
) -> None:
    root = ledger.root
    followup = outcome.endswith("followup")
    check_id = "history" if followup else "ordinary"
    pending = "followup_executing" if followup else "executing"
    reason = "Cancelled while the original Review check was unsettled"
    change = engine.change
    calls_before = physical.call_count

    def lose_result(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if args[4] == "check":
            raise OSError("Lost check result")
        return change(*args, **kwargs)

    with ExitStack() as stack:
        if outcome.startswith("stop-reserved-"):
            stack.enter_context(
                patch.object(
                    command_execution, "run_check", side_effect=OSError("Lost reservation")
                )
            )
        elif outcome.startswith("stop-unknown-"):
            physical.side_effect = OSError("Lost physical launch evidence")
        else:
            stack.enter_context(patch.object(engine, "change", side_effect=lose_result))
        with pytest.raises(OSError, match="Lost "):
            receiver_reviews.drive_local_review(ledger, control, binding, review_id)
    physical.side_effect = None
    before = review_run.record(review_id)
    request = before.state.facts[pending][check_id]["request"]
    physical_count = physical.call_count
    assert physical_count - calls_before == (0 if outcome.startswith("stop-reserved-") else 1)
    atomic_json(control / "stop.json", {"reason": reason})

    # A pre-existing caller can own the reservation while about to launch. Stop
    # must leave it alone until the original launch lock is free.
    with (
        lock(review_run.check_lock(root, review_id, check_id)),
        lock(control / "receiver.lock"),
        pytest.raises(ValueError, match="Ledger locked"),
    ):
        receiver_reviews.settle_owned_reviews(root, ledger.read(), reason, native_local=True)
    assert review_run.record(review_id) == before

    with lock(control / "receiver.lock"):
        settled = receiver_reviews.settle_owned_reviews(
            root, ledger.read(), reason, native_local=True
        )
    after = review_run.record(review_id)
    if outcome.startswith("stop-unknown-"):
        assert not settled and after == before
        assert receiver_reviews.managed_review_pending(root, ledger.read())
    else:
        assert settled and after.state.terminal == "cancelled"
        assert not after.state.facts[pending]
        receipt = (
            after.state.facts["followup_receipts"][check_id]
            if followup
            else after.state.facts["check_reconciliations"][request]
        )
        completed = outcome == "stop-completed-check"
        assert receipt["status"] == ("PASS" if completed else "BLOCKED")
        assert receipt["stages"][0]["launched"] is completed
    if not followup:
        with pytest.raises(ValueError, match="Stop was recorded"):
            review_run.check(review_id, check_id, request, managed=True)
    assert physical.call_count == physical_count


def _recover_before_review(
    ledger: Mock, control: Path, binding: Binding, review_id: str, outcome: str, physical: Mock
) -> str | None:
    if outcome in {"reserved", "bound"}:
        return _recover_unlaunched_review(ledger, control, binding, review_id, outcome)
    if outcome == "command":
        _recover_command_result(ledger, control, binding, review_id, followup=False)
        assert physical.call_count == 1
    return None


def _recover_unlaunched_review(
    ledger: Mock, control: Path, binding: Binding, review_id: str, outcome: str
) -> str:
    reserve = review_run.managed_review_job
    foreign = binding.model_copy(update={"run_id": "run-ffffffffffff"})
    with (
        patch.object(review_run, "managed_review_job") as rejected_reserve,
        pytest.raises(ValueError, match="Review belongs to another local Runtime"),
    ):
        receiver_reviews.drive_local_review(ledger, control, foreign, review_id)
    rejected_reserve.assert_not_called()

    def interrupted_reservation(*args: Any) -> None:
        assert reserve(*args) is not None
        raise OSError("Lost after reservation")

    cut = (
        patch.object(review_run, "managed_review_job", side_effect=interrupted_reservation)
        if outcome == "reserved"
        else patch.object(
            macos_worker, "prepare_invocation", side_effect=OSError("Lost after bind")
        )
    )
    with cut, pytest.raises(OSError, match="Lost after"):
        receiver_reviews.drive_local_review(ledger, control, binding, review_id)
    [worker] = review_run.record(review_id).state.attempts["managed-review-decision"]
    assert worker.status == ("reserved" if outcome == "reserved" else "running")
    assert not any("managed_prompt" in row for row in worker.evidence)
    assert receiver_reviews.managed_review_pending(ledger.root, ledger.read())

    # Contradictory physical evidence must defeat the unlaunched classification.
    invocation = macos_worker._invocation_path(control, worker.dispatch)
    invocation.mkdir(mode=0o700, parents=True)
    started = invocation / "helper.json"
    started.write_text("{}")
    with pytest.raises(ValueError, match="requires confirmed cessation"):
        receiver_lifecycle._verify_managed_recovery(ledger, binding, native_reviews=control)
    started.unlink()
    receiver_reviews.recover_local_reviews(ledger, control, binding)
    receiver_lifecycle._verify_managed_recovery(ledger, binding, native_reviews=control)
    [same] = review_run.record(review_id).state.attempts["managed-review-decision"]
    assert same == worker
    return worker.dispatch


def _recover_command_result(
    ledger: Mock, control: Path, binding: Binding, review_id: str, *, followup: bool
) -> None:
    change = engine.change
    action = "followup-check" if followup else "check"
    pending_field = "followup_executing" if followup else "executing"
    check_id = "history" if followup else "ordinary"

    def lose_result(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if args[4] == action:
            raise OSError("Lost command publication")
        return change(*args, **kwargs)

    if followup:
        with (
            patch.object(command_execution, "run_check") as launch,
            pytest.raises(followup_checks.FollowupOutcomeUnknown, match="No original"),
        ):
            followup_checks.execute(
                ledger.root, review_run.record(review_id), check_id, None, reconcile_only=True
            )
        launch.assert_not_called()

    with (
        patch.object(engine, "change", side_effect=lose_result),
        pytest.raises(OSError, match="Lost command publication"),
    ):
        receiver_reviews.drive_local_review(ledger, control, binding, review_id)
    before = review_run.record(review_id)
    stalled = receiver_lifecycle._local_recovery_checkpoint(ledger.root, ledger.read())
    request = before.state.facts[pending_field][check_id]["request"]
    with patch.object(command_execution, "reconcile", return_value=None):
        receiver_reviews.recover_local_reviews(ledger, control, binding)
    with pytest.raises(ValueError, match="requires confirmed cessation"):
        receiver_lifecycle._verify_managed_recovery(ledger, binding, native_reviews=control)
    assert review_run.record(review_id) == before
    assert receiver_lifecycle._local_recovery_checkpoint(ledger.root, ledger.read()) == stalled
    receiver_reviews.recover_local_reviews(ledger, control, binding)
    receiver_lifecycle._verify_managed_recovery(ledger, binding, native_reviews=control)
    after = review_run.record(review_id)
    assert receiver_lifecycle._local_recovery_checkpoint(ledger.root, ledger.read()) != stalled
    assert after.state.attempts == before.state.attempts
    assert not after.state.facts[pending_field]
    if followup:
        assert after.state.facts["followup_receipts"][check_id]["status"] == "PASS"
    else:
        assert after.state.facts["check_reconciliations"][request]["status"] == "PASS"


def _history_question() -> dict[str, object]:
    return {
        "question": {
            "id": "history",
            "criterion_id": "AC1",
            "question": "Does the exited player ignore a late response?",
            "expected_evidence": "The registered late-response assertion completed.",
            "method": "direct",
            "critical": False,
            "evidence": [],
            "test_subject": {
                "check_id": "ordinary",
                "stage_id": "ordinary",
                "test": CASE,
                "followup_check_id": "late-response",
            },
        },
        "assessment": {
            "question_id": "history",
            "criterion_id": "AC1",
            "status": "open",
            "reason": "The initial check did not exercise late responses.",
            "need": "execution",
            "evidence": [],
        },
    }


def _record_checker_fixture(
    journal: RunJournal, state: State, execution_id: str, record: ExecutionReceipt
) -> None:
    # Exercise the normal protected receipt binder with fixture physical evidence.
    assert record["spec"]["id"] in {"delivery-checker", "engine-followup"}
    output = storage_file(journal.root, record["output"])
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("Fixture full checker result\n")
    state.setdefault("executions", {})[execution_id] = record
    journal.save(state, "check_started", node=record["node_id"], execution_id=execution_id)
    observed: StageFacts = {
        "output_hash": digest(output.read_bytes()),
        "input_scope": record["input_scope"],
        "files": record["files"],
        "after_files": record["files"],
        "exit_code": 0,
        "error": None,
    }
    if record["spec"]["id"] == "delivery-checker":
        observed["selection"] = {"mode": "full", "selected": 1, "completed": 1, "skipped": 0}
        observed["verification"] = [
            {
                "suite": "testcov",
                "scope": "full",
                "phase": "check",
                "result": "PASS",
                "counts": {"selected": 1, "completed_test_count": 1, "skipped_test_count": 0},
                "failures": [],
                "diagnostics": [],
                "complete": True,
            }
        ]
    checks._finish_check(journal, state, execution_id, record, {execution_id: observed}, None)


@pytest.mark.level("integration")
def test_automatic_review_keeps_full_check_after_filtered_prerequisite(
    request: pytest.FixtureRequest,
) -> None:
    workflow = WorkflowFixture(request.addfinalizer)
    workflow.enable_verifier()
    focused = followup_profile(workflow.root / "selection.json")["gates"][0]["checks"][0]
    workflow.register_checks(
        focused,
        {**workflow.verification_commands[0], "level": "final", "after": [focused["id"]]},
    )
    extra = workflow.root / "check_player.py"
    extra.write_text(SCRIPT)
    fixture = ReviewCycleFixture(
        workflow.root, baseline_paths=["AGENTS.md", workflow.fixture_profile.name, extra.name]
    )
    (workflow.root / fixture.edited_path).write_bytes(b"before\n")
    workflow.init()
    workflow.start("write-label")
    (workflow.root / fixture.edited_path).write_bytes(b"Authored candidate\n")
    workflow.ledger.finish("write-label", workflow.report("write-label"))
    evidence = workflow.verify()
    assert evidence["outcome"] == "PASS"
    assert set(evidence["receipts"]) == {focused["id"], "behavior"}

    result = workflow.ledger.sync_review("verifier-label")
    with chdir(workflow.root):
        manifest = review_run.record(result["run_id"]).subject["manifest"]
    assert manifest["implement_verified_checks"] == [focused["id"]]
    assert [item["id"] for item in manifest["checks"]] == ["behavior"]
    assert not manifest["checks"][0].get("after")
    assert any(
        evidence["receipts"][focused["id"]] in source["content"]
        for source in manifest["context"]["sources"]
    )
    extra.write_text(SCRIPT + "\n")
    with pytest.raises(ValueError, match="boundary is not ready|stale engine verification"):
        workflow.ledger.sync_review("verifier-label")


@pytest.mark.level("integration")
@pytest.mark.parametrize("independent_gate", [False, True])
def test_automatic_review_uses_current_full_engine_gate_evidence(
    request: pytest.FixtureRequest, independent_gate: bool
) -> None:
    workflow = WorkflowFixture(request.addfinalizer, programmatic=True)
    workflow.enable_verifier()
    workflow.register_checks(
        {
            "id": "delivery-checker",
            "kind": "tests",
            "level": "final",
            "method": "Run the full Factory checker",
            "execution": {
                "runner": "factory-check",
                "argv": ["make", "all"],
                "cwd": "tools",
                "timeout_seconds": 20,
            },
        },
        {
            "id": "engine-followup",
            "kind": "static",
            "level": "slice",
            "method": "Check the delivery metadata after the full checker",
            "after": ["delivery-checker"],
            "execution": {
                "argv": [sys.executable, "-c", "pass"],
                "cwd": ".",
                "timeout_seconds": 20,
            },
        },
    )
    profile = yaml.safe_load(workflow.fixture_profile.read_text())
    review_command = {
        "kind": "static",
        "level": "slice",
        "method": "Inspect the fixture",
        "execution": {"argv": [sys.executable, "-c", "pass"], "cwd": ".", "timeout_seconds": 20},
    }
    profile["gates"].append(
        {
            "id": "reading",
            "at": ["code-review.complete"],
            "checks": [
                {**review_command, "id": "review-prep"},
                {**review_command, "id": "review-consistency", "after": ["review-prep"]},
            ],
        }
    )
    if independent_gate:
        profile["gates"][-1]["checks"].append(
            {**profile["gates"][0]["checks"][0], "id": "review-delivery-checker", "level": "slice"}
        )
    workflow.fixture_profile.write_text(yaml.safe_dump(profile))
    workflow.config["_project"] = load_profile(workflow.fixture_profile)
    workflow.config["_files"].update(workflow.config["_project"]["files"])
    (workflow.root / "tools").mkdir()
    fixture = ReviewCycleFixture(
        workflow.root, baseline_paths=["AGENTS.md", workflow.fixture_profile.name]
    )
    (workflow.root / fixture.edited_path).write_bytes(b"before\n")
    workflow.init()
    workflow.start("write-label")
    (workflow.root / fixture.edited_path).write_bytes(b"Authored candidate\n")
    workflow.ledger.finish("write-label", workflow.report("write-label"))

    state = workflow.ledger.read()
    verifier_node = next(node for node in state["graph"]["nodes"] if node["id"] == "verifier-label")
    raw = final_review.request(state, verifier_node)
    raw["additional_checks"] = []
    with chdir(workflow.root):
        with pytest.raises(ValueError, match="Implement verification evidence requires automatic"):
            review_run.initialize_request(
                {**raw, "implement_verified_checks": ["delivery-checker"]}, "standalone-override"
            )
        with pytest.raises(
            ValueError, match="CHECK_CAPABILITY_UNAVAILABLE: delivery-checker in tools"
        ):
            review_run.initialize_request(raw, "standalone-full-checker")

    with pytest.raises(ValueError, match="boundary is not ready"):
        workflow.ledger.sync_review("verifier-label")
    with patch.object(checks, "_reserve_and_launch", side_effect=_record_checker_fixture) as launch:
        evidence = workflow.verify()
        assert evidence["outcome"] == "PASS"
        assert [call.args[-1]["spec"]["id"] for call in launch.call_args_list] == [
            "delivery-checker",
            "engine-followup",
        ]

    if independent_gate:
        with pytest.raises(
            ValueError, match="CHECK_CAPABILITY_UNAVAILABLE: review-delivery-checker in tools"
        ):
            workflow.ledger.sync_review("verifier-label")
        return

    result = workflow.ledger.sync_review("verifier-label")
    with chdir(workflow.root):
        manifest = review_run.record(result["run_id"]).subject["manifest"]
    assert manifest["implement_verified_checks"] == ["delivery-checker"]
    assert [item["id"] for item in manifest["additional_checks"]] == ["engine-followup"]
    assert {item["id"]: item.get("after", []) for item in manifest["checks"]} == {
        "engine-followup": [],
        "review-prep": [],
        "review-consistency": ["review-prep"],
    }
    check_ids = [item["id"] for item in manifest["checks"]]
    assert check_ids.index("review-prep") < check_ids.index("review-consistency")
    assert any(
        evidence["receipts"]["delivery-checker"] in source["content"]
        for source in manifest["context"]["sources"]
    )
    (workflow.root / fixture.edited_path).write_bytes(b"Changed after verification\n")
    with pytest.raises(ValueError, match="boundary is not ready|stale engine verification"):
        workflow.ledger.sync_review("verifier-label")
    assert "verifier-label" not in workflow.ledger.next_actions()["assignment_tickets"]
