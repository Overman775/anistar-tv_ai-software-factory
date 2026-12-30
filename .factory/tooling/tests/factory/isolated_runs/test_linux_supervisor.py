"""Tests for the Linux managed-Worktree worker boundary."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, chdir, nullcontext
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml

from factory.adapters.acpx_adapter import assignment, build_command, run_operation
from factory.diagnostics.records import error_code
from factory.environment import settings, use_environment
from factory.isolated_runs import receiver_driver
from factory.isolated_runs.binding import CONTROL, Binding
from factory.isolated_runs.linux_supervisor import (
    _DOCKER_GROUPS_SOCKET,
    Attempt,
    PilotConfig,
    ReviewToolBinding,
    _bound_before_prompt,
    _create_operation_key,
    _operation_result,
    _pilot_command,
    _pilot_environment,
    _pilot_mcp_request,
    _pilot_mcp_stdio,
    _pilot_request,
    _pin_review_tool,
    _prove_docker_uncreated,
    _read_codex_auth,
    _usage_from_worker_home,
    execute_pilot_step,
    group_identity,
    launch_worker,
    prepare_group,
    release_group,
    seal_and_stop,
    stop_group,
)
from factory.isolated_runs.receiver_driver import (
    PilotReceiver,
    _freeze_pilot_writer_scope,
    _grant_pilot_writer_scope,
    _pilot_transport_step,
)
from factory.isolated_runs.receiver_prepare import (
    _prepare_detached_acp_registry,
    _require_detached_output_files,
)
from factory.isolated_runs.receiver_reviews import _review_tool_fields
from factory.review.review_run import ManagedReviewJob, managed_review_reply
from factory.runtime.contracts import PilotQuestion
from factory.runtime.implement_runtime import (
    AttemptAddress,
    _attempt_address,
    acknowledge_worker_answer,
    ask_worker_question,
    execute_worker_check,
    issue_pilot_answer,
    record_pilot_answer,
    submit_worker_draft,
    submit_worker_review,
    worker_report_ingress,
)
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import atomic_json, digest, graph_identity
from tests.factory.runtime.workflow_fixture import WorkflowFixture


@pytest.mark.level("unit")
def test_pre_prompt_stop_needs_exact_create_proof_and_no_prompt_intent(tmp_path: Path) -> None:
    attempt = Attempt("run-123456abcdef", "work", "a" * 32, "b" * 64, "session", 0)
    creation = replace(attempt, operation_key=_create_operation_key(attempt))
    state = tmp_path / f"{attempt.dispatch_id}.{creation.operation_key}.create.filter.json"
    assert not _bound_before_prompt(tmp_path, attempt, "group")
    atomic_json(
        state, {"attempt": asdict(creation), "group_identity": "group", "status": "filter_loaded"}
    )
    assert _bound_before_prompt(tmp_path, attempt, "group")
    assert not _bound_before_prompt(tmp_path, attempt, "other-group")
    assert not _bound_before_prompt(tmp_path, replace(attempt, handle="other"), "group")
    (tmp_path / f"{attempt.dispatch_id}.{attempt.operation_key}.prompt.intent.json").touch()
    assert not _bound_before_prompt(tmp_path, attempt, "group")


@pytest.mark.level("unit")
def test_supervised_packet_uses_bound_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = tmp_path / "state"
    memory.mkdir()
    packet = memory / "packet.md"
    packet.write_text("synthetic packet", encoding="utf-8")
    storage = MagicMock(return_value=memory)
    monkeypatch.setattr(receiver_driver, "storage_directory", storage)
    argv = ["acpx", "image-acp", "prompt", "-s", "session", "--file", str(packet)]
    assert _pilot_transport_step(
        tmp_path, argv, "session", connection="image-acp", effort=None
    ) == ("prompt", "synthetic packet")
    storage.assert_called_once_with(tmp_path, ".factory/memory")
    argv[-1] = str(tmp_path / "packet.md")
    with pytest.raises(ValueError, match="outside its protected memory"):
        _pilot_transport_step(tmp_path, argv, "session", connection="image-acp", effort=None)


@pytest.mark.level("integration")
def test_detached_acp_registry_is_private_generated_git_state(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout

    git("init", "-q", "--template=")
    registry = tmp_path / ".acpxrc.json"
    expected = {"agents": {"image-acp": {"argv": ["/opt/image/agent"]}}}

    def install(*_args: object, dry_run: bool = False) -> dict[str, object]:
        if not dry_run:
            atomic_json(registry, expected)
        return {"argv": ["/opt/image/agent"], "would_write": True}

    with patch(
        "factory.adapters.acpx_adapter.install_connection", side_effect=install
    ) as installer:
        _prepare_detached_acp_registry(tmp_path, MagicMock())
        (tmp_path / "unrelated").touch()
        assert git("status", "--porcelain", "--untracked-files=all") == "?? unrelated\n"
        assert (tmp_path / ".git/info/exclude").read_text().splitlines()[-1] == "/.acpxrc.json"
        git("add", "-f", ".acpxrc.json")
        with pytest.raises(ValueError, match="tracked Docker ACP registry differs"):
            _prepare_detached_acp_registry(tmp_path, MagicMock())
        assert installer.call_args.kwargs == {"dry_run": True}
        assert json.loads(registry.read_bytes()) == expected


@pytest.mark.level("integration")
def test_detached_owns_require_exact_approved_regular_files(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q", "--template=")
    nested = tmp_path / "nested"
    nested.mkdir()
    pinned = nested / "value.txt"
    pinned.write_text("approved", encoding="utf-8")
    git("add", "nested/value.txt")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "base",
    )
    base = git("rev-parse", "HEAD")
    _require_detached_output_files(tmp_path, base, frozenset({"nested/value.txt"}))
    for name in ("missing.txt", "nested"):
        with pytest.raises(ValueError, match=f"approved base: {name}"):
            _require_detached_output_files(tmp_path, base, frozenset({"nested/value.txt", name}))
    pinned.write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="differs from the approved base"):
        _require_detached_output_files(tmp_path, base, frozenset({"nested/value.txt"}))


class PilotProfileTests(unittest.TestCase):
    @pytest.mark.level("integration")
    @unittest.skipUnless(os.name == "posix", "POSIX writer ownership")
    def test_named_session_transport_consumes_only_its_original_operation_receipt(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        fixture.fake_acp()
        fixture.init()
        node = "write-label"
        fixture.claim(node)
        state = fixture.ledger.read()
        dispatch = state["nodes"][node]["dispatch_id"]
        _, profile, _, session = assignment(state, node)
        connection = profile["connection"]
        model = state["config"]["models"][profile["model"]]
        model_id = model["id"]
        assert model_id is not None
        control = fixture.root / "offline-supervisor"
        control.mkdir()
        binding = Binding(
            run_id=state["run_id"],
            workspace=str(fixture.root),
            config_path=str(state["config"]["_path"]),
            task="Offline full named session",
            mode="worktree",
        )
        receiver = PilotReceiver(
            fixture.ledger,
            control,
            binding,
            (
                control / "supervisor.sock",
                0,
                {
                    "connection": connection,
                    "model": model_id,
                    "effort": model.get("effort"),
                    "worker_gid": os.getegid(),
                    "worker_uid": os.geteuid(),
                    "factory_tool_enabled": False,
                    "report_socket": str(control / "worker.sock"),
                },
            ),
            {},
        )
        starts: list[tuple[str, Attempt]] = []
        stale = False

        def supervisor(_socket: Path, _uid: int, request: dict[str, Any]) -> object:
            attempt = Attempt(**request["attempt"])
            attempt.validate()
            action = request["action"]
            if action == "prepare":
                return {"group_identity": "fixture-group"}
            step = request["step"]
            if action == "start":
                starts.append((step, attempt))
                packet = request["prompt"]
                bound = replace(attempt, operation_key="e" * 64) if stale else attempt
                atomic_json(
                    control / f"{attempt.dispatch_id}.{attempt.operation_key}.{step}.result.json",
                    {
                        "attempt": asdict(bound),
                        "step": step,
                        "tool_enabled": False,
                        "prompt_sha256": digest(packet.encode()) if packet is not None else None,
                        "exit_code": 0,
                        "stdout": step,
                        "stderr": "",
                    },
                )
                return {"started": True}
            assert action == "result"
            return _operation_result(control, attempt, step)

        def run(*args: str) -> str:
            out, err = io.StringIO(), io.StringIO()
            result = receiver.transport(
                node, [connection, *args], cwd=fixture.root, stdout=out, stderr=err, check=False
            )
            self.assertEqual(result.returncode, 0)
            return out.getvalue()

        with (
            patch(
                "factory.isolated_runs.linux_supervisor.supervisor_request", side_effect=supervisor
            ),
            patch.object(
                receiver_driver, "worker_report_ingress", return_value=nullcontext()
            ) as ingress,
        ):
            self.assertEqual(run("sessions", "new", "--name", session), "create")
            self.assertEqual(run("sessions", "show", session), "show")
            fixture.ledger.bind(node, session, model_id, expected_dispatch=dispatch)
            key = graph_identity([state["run_id"], dispatch, "prompt"])
            with fixture.ledger.locked():
                current = fixture.ledger.read()
                current["nodes"][node]["prompt_submitted"] = True
                fixture.ledger.save(
                    current,
                    "transport_requested",
                    node=node,
                    dispatch_id=dispatch,
                    operation="prompt",
                    session=session,
                    operation_key=key,
                )
            prompt = fixture.root / ".factory" / "memory" / "offline-prompt"
            prompt.parent.mkdir(parents=True, exist_ok=True)
            prompt.write_text("synthetic")
            self.assertEqual(run("prompt", "-s", session, "--file", str(prompt)), "prompt")
            ingress.assert_called_once()
            self.assertEqual(ingress.call_args.args[1].operation_key, key)
            self.assertEqual([step for step, _ in starts], ["create", "show", "prompt"])
            self.assertEqual(starts[-1][1].operation_key, key)
            self.assertEqual({attempt.dispatch_id for _, attempt in starts}, {dispatch})
            self.assertEqual({attempt.handle for _, attempt in starts}, {session})
            stale = True
            with self.assertRaisesRegex(ValueError, "belongs to another operation"):
                run("sessions", "show", session)

    @pytest.mark.level("integration")
    def test_runtime_rejects_unqualified_profile_and_archives_active_profile_after_drift(
        self,
    ) -> None:
        fixture = WorkflowFixture(self.addCleanup)

        def configure(raw: dict[str, Any]) -> None:
            raw["models"]["glm-5-3"]["effort"] = "max"
            raw["agent_workers"]["implementer"]["profiles"]["implementer"]["model"] = "glm-5-3"

        config_path = fixture.config_file(configure)
        fixture.ledger.init(fixture.g, load_config(config_path))
        node = "write-label"
        fixture.claim(node)
        reserved = fixture.ledger.read()
        dispatch = reserved["nodes"][node]["dispatch_id"]
        _, profile, _, session = assignment(reserved, node)
        pinned = reserved["config"]["models"][profile["model"]]
        model_id = pinned["id"]
        assert model_id is not None
        self.assertEqual(pinned["effort"], "max")
        binding = Binding(
            run_id=reserved["run_id"],
            workspace=str(fixture.root),
            config_path=config_path.relative_to(fixture.root).as_posix(),
            task="scoped profile fixture",
            mode="worktree",
        )
        receiver = PilotReceiver(
            fixture.ledger,
            fixture.root,
            binding,
            (
                fixture.root / "supervisor.sock",
                0,
                {"connection": profile["connection"], "model": pinned["id"], "effort": "medium"},
            ),
            {},
        )
        with (
            patch("factory.isolated_runs.linux_supervisor.supervisor_request") as supervisor,
            self.assertRaisesRegex(
                ValueError, "Pilot profile differs from the qualified supervisor"
            ),
        ):
            receiver.transport(
                node, [], cwd=fixture.root, stdout=io.StringIO(), stderr=io.StringIO(), check=False
            )
        supervisor.assert_not_called()
        self.assertEqual(fixture.ledger.read(), reserved)

        fixture.ledger.bind(node, session, model_id, expected_dispatch=dispatch)
        raw = yaml.safe_load(config_path.read_text())
        raw["agent_workers"]["implementer"]["profiles"]["implementer"]["model"] = "sol"
        config_path.write_text(yaml.safe_dump(raw))
        replacement = load_config(config_path)
        self.assertEqual(replacement["profiles"]["implementer"]["model"], "sol")
        launch = MagicMock()
        with self.assertRaisesRegex(ValueError, "configuration/tooling drift"):
            run_operation(fixture.ledger, node, "prompt", run=launch, expected_dispatch=dispatch)
        launch.assert_not_called()
        self.assertEqual(fixture.ledger.read()["nodes"][node]["status"], "running")
        fixture.ledger.unknown(node, "fixture worker stopped", expected_dispatch=dispatch)
        fixture.ledger.resolve(
            node, "blocked", "fixture cessation proof", expected_dispatch=dispatch
        )
        fixture.ledger.archive("cancelled", "fixture archive")
        archived = fixture.ledger.history.archived_state(fixture.root, reserved["run_id"])
        _, archived_profile, _, _ = assignment(archived, node)
        self.assertEqual(archived_profile, profile)
        self.assertEqual(archived["nodes"][node]["dispatch_id"], dispatch)
        self.assertEqual(archived["config"]["models"][archived_profile["model"]], pinned)

    @pytest.mark.level("integration")
    def test_codex_counts_only_exact_native_model_responses_for_the_bound_acp_session(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        dispatch = "b" * 32
        session = "11111111-1111-1111-1111-111111111111"
        home = base / dispatch
        records = home / ".acpx/sessions"
        records.mkdir(parents=True)
        record = records / "fixture.json"
        record.write_text(
            json.dumps(
                {
                    "schema": "acpx.session.v1",
                    "name": "expected",
                    "cwd": "/checkout",
                    "acp_session_id": session,
                    "request_token_usage": {"prompt": {"input_tokens": 900}},
                    "messages": [],
                }
            )
        )
        record.chmod(0o600)
        directory = home / "codex/sessions/2026/12/13"
        directory.mkdir(parents=True)
        rollout = directory / f"rollout-2026-12-13T01-02-03-{session}.jsonl"
        event_payload: dict[str, object] = {
            "thread_id": session,
            "response_id": "first",
            "usage": {"input_tokens": 80, "cached_input_tokens": 40, "output_tokens": 7},
        }
        event = {"type": "token_usage_record", "payload": event_payload}
        rows = (
            {"type": "session_meta", "payload": {"id": session, "cwd": "/checkout"}},
            event,
            event,
            {"type": "token_usage_record", "payload": {**event_payload, "thread_id": "foreign"}},
            {"type": "token_usage_record", "payload": {**event_payload, "response_id": "next"}},
        )
        rollout.write_text("".join(f"{json.dumps(row)}\n" for row in rows))
        result = _usage_from_worker_home(base, dispatch, "expected", "/checkout", "codex-pilot")
        self.assertEqual(result["collection"], "ok")
        self.assertEqual(result["model_calls"], 2)
        self.assertEqual(result["tool_calls"], 0)
        self.assertEqual(result["counter_scope"], "model_response")
        self.assertEqual(result["basis"], "codex")
        self.assertEqual(
            result["request_token_usage"],
            {
                digest(response.encode()): {
                    "input_tokens": 80,
                    "cache_read_input_tokens": 40,
                    "output_tokens": 7,
                }
                for response in ("first", "next")
            },
        )
        rollout.rename(rollout.with_suffix(".hidden"))
        self.assertEqual(
            _usage_from_worker_home(base, dispatch, "expected", "/checkout", "codex-pilot")[
                "collection"
            ],
            "unavailable",
        )

    @pytest.mark.level("integration")
    def test_worker_usage_exports_only_actual_numeric_counters_for_one_record(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        dispatch = "b" * 32
        store = base / dispatch / ".acpx" / "sessions"
        store.mkdir(parents=True)
        record = store / "fixture.json"
        source = {
            "schema": "acpx.session.v1",
            "name": "expected",
            "cwd": "/checkout",
            "prompt": "private",
            "acp_session_id": "private-session",
            "acpx_record_id": "private-record",
            "acpx": {
                "current_model_id": "fixture-model",
                "config_options": [{"id": "reasoning_effort", "currentValue": "medium"}],
            },
            "messages": [
                {
                    "Agent": {
                        "content": [
                            {"ToolUse": {"id": "one", "input": "private"}},
                            {"ToolUse": {"id": "one", "input": "private"}},
                            {"ToolUse": {"id": "two", "input": "private"}},
                        ]
                    }
                },
            ],
            "request_token_usage": {
                "opaque": {
                    "input_tokens": 100,
                    "output_tokens": 7,
                    "cache_read_input_tokens": 31,
                    "thought_tokens": True,
                    "extra_private": "private",
                },
            },
        }
        record.write_text(json.dumps(source))
        record.chmod(0o600)
        unrelated = store / "unrelated.json"
        unrelated.write_text(json.dumps({**source, "cwd": "/other"}))
        unrelated.chmod(0o600)
        observed = _usage_from_worker_home(base, dispatch, "expected", "/checkout")
        self.assertEqual(observed["collection"], "ok")
        self.assertEqual(observed["acpxRecordId"], digest(b"private-record"))
        self.assertEqual(observed["acpSessionId"], digest(b"private-session"))
        self.assertEqual(observed["tool_calls"], 2)
        self.assertEqual(observed["effective_model"], "fixture-model")
        self.assertEqual(observed["effective_effort"], "medium")
        self.assertIsNone(observed["model_calls"])
        self.assertNotIn("private", json.dumps(observed))
        self.assertEqual(
            observed["request_token_usage"],
            {
                digest(b"opaque"): {
                    "input_tokens": 100,
                    "output_tokens": 7,
                    "cache_read_input_tokens": 31,
                }
            },
        )
        record.rename(base / "private.json")
        record.symlink_to(base / "private.json")
        self.assertEqual(
            _usage_from_worker_home(base, dispatch, "expected", "/checkout"),
            {"collection": "unavailable"},
        )

    @pytest.mark.level("integration")
    def test_docker_noncreation_proof_releases_even_without_local_active_marker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            control = Path(directory)
            attempt = Attempt("run-" + "a" * 12, "writer", "b" * 32, "c" * 64, "session", 0)
            scope: dict[str, object] = {"fixture": "scope"}
            broker_reply = {"kind": "not_created", "proof_id": "d" * 64}
            with patch(
                "factory.isolated_runs.linux_supervisor._docker_group_request",
                return_value=broker_reply,
            ) as broker:
                self.assertEqual(_prove_docker_uncreated(scope, control, attempt), broker_reply)
                self.assertEqual(_prove_docker_uncreated(scope, control, attempt), broker_reply)
            broker.assert_called_once_with(
                scope, "verify-uncreated", attempt, socket_path=_DOCKER_GROUPS_SOCKET
            )
            for _ in range(2):
                release_group(
                    control,
                    control,
                    attempt,
                    worker_uid=1001,
                    worker_gid=1001,
                    home=control,
                    handoff=control,
                    docker_scope=scope,
                )
            self.assertTrue((control / f"{attempt.dispatch_id}.released.json").is_file())

    @pytest.mark.level("integration")
    @unittest.skipUnless(hasattr(os, "O_DIRECTORY"), "Directory descriptors are required")
    def test_review_tool_is_pinned_before_launch_and_on_resume(self) -> None:
        job = ManagedReviewJob(
            "run-" + "a" * 12,
            "code-review-" + "b" * 28,
            "c" * 64,
            "reviewer-main",
            "d" * 32,
            "reviewer",
            0,
        )
        attempt = Attempt(
            job.parent, job.transport_node, job.dispatch, job.operation("create"), job.handle, 0
        )
        info: dict[str, object] = {"connection": "codex-pilot", "factory_tool_enabled": True}
        fields = _review_tool_fields(job, info, [], bound=False)
        review = ReviewToolBinding(job.review_id, job.node, job.role, job.dispatch, job.handle)
        self.assertEqual(fields, {"tool_enabled": True, "review_tool": asdict(review)})
        resumed: list[dict[str, object]] = [{"managed_create": fields}, {"managed_show": fields}]
        self.assertEqual(fields, _review_tool_fields(job, info, resumed, bound=True))
        with self.assertRaisesRegex(ValueError, "different transport binding"):
            _review_tool_fields(
                job, info, [{"managed_create": {}}, {"managed_show": {}}], bound=True
            )
        with self.assertRaisesRegex(ValueError, "different transport binding"):
            _review_tool_fields(job, {**info, "factory_tool_enabled": False}, resumed, bound=True)
        with self.assertRaisesRegex(ValueError, "no original transport evidence"):
            _review_tool_fields(job, info, [], bound=True)
        control = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with self.assertRaisesRegex(ValueError, "pinned before session creation"):
            _pin_review_tool(control, attempt, "prompt", asdict(review))
        _pin_review_tool(control, attempt, "create", asdict(review))
        for step in ("show", "set-effort", "prompt"):
            _pin_review_tool(control, attempt, step, asdict(review))
        with self.assertRaisesRegex(ValueError, "pinned for this session"):
            _pin_review_tool(control, attempt, "prompt", None)
        with self.assertRaisesRegex(ValueError, "receipt conflicts"):
            _pin_review_tool(control, attempt, "show", asdict(replace(review, role="judge")))
        with self.assertRaisesRegex(ValueError, "another assignment"):
            replace(review, review_id="code-review-" + "e" * 28).validate(
                job.transport_node, job.dispatch
            )

    @pytest.mark.level("unit")
    def test_review_stdio_advertises_only_the_bound_reply(self) -> None:
        job = ManagedReviewJob(
            "run-" + "a" * 12,
            "code-review-" + "b" * 28,
            "c" * 64,
            "managed-review-qa",
            "d" * 32,
            "judge",
            0,
        )
        review = ReviewToolBinding(job.review_id, job.node, job.role, job.dispatch, job.handle)
        stdin = MagicMock(buffer=io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'))
        stdout = io.StringIO()
        with patch("sys.stdin", stdin), patch("sys.stdout", stdout):
            _pilot_mcp_stdio("/pilot/report.sock", job.transport_node, job.dispatch, review)
        [tool] = json.loads(stdout.getvalue())["result"]["tools"]
        self.assertEqual(tool["name"], "factory_dispatch")
        self.assertEqual(tool["inputSchema"]["properties"]["action"]["enum"], ["submit_review"])
        with patch("factory.isolated_runs.linux_supervisor.socket.socket") as socket:
            for arguments in (
                {"action": "submit_report", "draft": {}, "receipt_ids": []},
                {"action": "run_check", "check_id": "checks", "request_id": "id"},
                {"action": "submit_review", "value": {}, "handle": "other"},
            ):
                with self.assertRaisesRegex(ValueError, "Invalid Review tool request"):
                    _pilot_mcp_request(
                        "/pilot/report.sock",
                        job.transport_node,
                        job.dispatch,
                        arguments,
                        review=review,
                    )
            socket.assert_not_called()

    @pytest.mark.level("integration")
    def test_review_tool_start_and_result_reject_another_session_binding(self) -> None:
        control = Path(self.enterContext(tempfile.TemporaryDirectory()))
        job = ManagedReviewJob(
            "run-" + "a" * 12,
            "code-review-" + "b" * 28,
            "c" * 64,
            "managed-review-decision",
            "d" * 32,
            "judge",
            0,
        )
        attempt = Attempt(
            job.parent, job.transport_node, job.dispatch, job.operation("create"), job.handle, 0
        )
        review = ReviewToolBinding(job.review_id, job.node, job.role, job.dispatch, job.handle)
        config = MagicMock(
            control=str(control),
            connection="codex-pilot",
            factory_tool_enabled=True,
            docker_scope=None,
        )
        request = {
            "action": "start",
            "attempt": asdict(attempt),
            "step": "create",
            "prompt": None,
            "tool_enabled": True,
            "review_tool": asdict(review),
        }

        def send_start() -> dict[str, object]:
            return _pilot_request(config, control, json.dumps(request).encode() + b"\n")

        with patch("factory.isolated_runs.linux_supervisor._start_operation") as start:
            send_start()
            start.assert_called_once_with(
                config, control, attempt, "create", None, True, review_tool=review
            )
            wrong = replace(review, handle=job.handle.removesuffix("-e0") + "-e1")
            request["review_tool"] = asdict(wrong)
            with self.assertRaisesRegex(ValueError, "launched session"):
                send_start()
            request["review_tool"] = asdict(review)
            config.factory_tool_enabled = False
            with self.assertRaisesRegex(ValueError, "Invalid pilot tool request"):
                send_start()
            config.factory_tool_enabled = True
            self.assertEqual(start.call_count, 1)
        result = {
            "attempt": asdict(attempt),
            "step": "create",
            "prompt_sha256": None,
            "tool_enabled": True,
            "review_tool": asdict(review),
        }
        atomic_json(
            control / f"{attempt.dispatch_id}.{attempt.operation_key}.create.result.json", result
        )
        self.assertEqual(
            result,
            execute_pilot_step(
                config, attempt, "create", None, tool_enabled=True, review_tool=review
            ),
        )
        with self.assertRaisesRegex(ValueError, "another operation"):
            execute_pilot_step(config, attempt, "create", None, tool_enabled=True)

    @pytest.mark.level("unit")
    def test_stdio_advertises_one_tool_and_sanitizes_socket_failure(self) -> None:
        incoming = (
            b"\n".join(
                json.dumps(row).encode()
                for row in [
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26"},
                    },
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "factory_dispatch",
                            "arguments": {
                                "action": "submit_report",
                                "draft": {},
                                "receipt_ids": [],
                            },
                        },
                    },
                ]
            )
            + b"\n"
        )
        stdin = MagicMock(buffer=io.BytesIO(incoming))
        stdout = io.StringIO()
        with (
            patch("sys.stdin", stdin),
            patch("sys.stdout", stdout),
            patch(
                "factory.isolated_runs.linux_supervisor._pilot_mcp_request",
                side_effect=OSError("secret path"),
            ),
        ):
            _pilot_mcp_stdio("/pilot/report.sock", "work", "a" * 32)
        responses = [json.loads(row) for row in stdout.getvalue().splitlines()]
        tools = responses[1]["result"]["tools"]
        self.assertEqual(["factory_dispatch"], [tool["name"] for tool in tools])
        self.assertTrue(responses[2]["result"]["isError"])
        self.assertNotIn("secret path", stdout.getvalue())

    @pytest.mark.level("integration")
    def test_selected_backend_requires_exact_profile_and_effort_option(self) -> None:
        config = PilotConfig(
            cgroup_root="/pilot/group",
            control="/pilot/control",
            socket="/pilot/supervisor.sock",
            report_socket="/pilot/report.sock",
            handoff="/pilot/handoff",
            controller="/pilot/project",
            home="/pilot/home",
            boot_id="fixture",
            host_ipc_inode=1,
            supervisor_sha256="a" * 64,
            python_sha256="b" * 64,
            acpx="/pilot/acpx",
            acpx_sha256="c" * 64,
            node="/pilot/node",
            node_sha256="d" * 64,
            registry_sha256="e" * 64,
            model="openrouter/deepseek/deepseek-v4.1-flash-1214",
            effort="max",
            operator_uid=10,
            operator_gid=10,
            worker_uid=20,
            worker_gid=20,
            opencode="/pilot/opencode",
            opencode_sha256="c577783eacf7d1e66661fc7fd904b7646761497b687ff8f8f82ebe4f2f3ea425",
        )
        codex = replace(
            config,
            connection="codex-pilot",
            model="gpt-6.2-sol",
            effort="medium",
            opencode=None,
            opencode_sha256=None,
            codex_acp="/pilot/bridge/index.js",
            codex_acp_sha256="fad029f0229c40d5e471bdc011045fa28db80afcd41ff919dbf052a2768ce3cc",
            codex_acp_lock="/pilot/bridge/package-lock.json",
            codex="/pilot/codex",
            codex_sha256="84ca8a7c07da3efff57c517d4e7936b73c6297d6be744c2281acebcd48de82f8",
            codex_auth_file="/pilot/private/auth.json",
        )
        config.require_qualified_model()
        for wrong in (
            replace(config, model=config.model.replace("1214", "1017")),
            replace(config, effort="high"),
        ):
            with self.assertRaisesRegex(ValueError, "Invalid pinned Linux pilot model or effort"):
                wrong.require_qualified_model()
        self.assertEqual(["/pilot/opencode", "acp"], config.backend_argv())
        self.assertEqual(["/pilot/node", "/pilot/bridge/index.js"], codex.backend_argv())
        for unsupported in (
            replace(codex, connection="codex"),
            replace(codex, codex_sha256="f" * 64),
            replace(codex, codex_acp_sha256="f" * 64),
            replace(codex, opencode="/pilot/opencode"),
        ):
            with self.assertRaisesRegex(ValueError, "Invalid pinned Linux pilot backend"):
                unsupported.backend_files()
        for unqualified in (replace(codex, model=config.model), replace(codex, effort="max")):
            self.assertEqual(unqualified.effort_option, "reasoning_effort")
            with self.assertRaisesRegex(ValueError, "Invalid pinned Linux pilot model or effort"):
                unqualified.require_qualified_model()
        run_id = "run-" + "a" * 12
        attempt = Attempt(run_id, "writer", "b" * 32, "c" * 64, f"{run_id}-writer-e0", 0)
        with patch.object(PilotConfig, "workspace_for", return_value=Path("/pilot/worktree")):
            for selected in (config, codex):
                hello = _pilot_request(selected, Path(selected.control), b'{"action":"hello"}\n')
                self.assertEqual(selected.connection, hello["connection"])
                self.assertIs(hello["factory_tool_enabled"], False)
                self.assertNotIn("shared_checkout", hello)
                self.assertEqual(hello["registry_sha256"], selected.registry_sha256)
                self.assertEqual(hello["acpx_sha256"], selected.acpx_sha256)
                self.assertEqual(hello["backend_argv"], selected.backend_argv())
                self.assertNotIn("codex_auth_file", hello)
                argv = _pilot_command(selected, attempt, "set-effort", None)
                self.assertNotIn("--mcp-config", argv)
                self.assertEqual(
                    ["set", selected.effort_option, selected.effort, "-s", attempt.handle],
                    argv[-5:],
                )
                self.assertEqual(
                    ("set-effort", None),
                    _pilot_transport_step(
                        Path("/pilot/worktree"),
                        argv,
                        attempt.handle,
                        connection=selected.connection,
                        effort=selected.effort,
                    ),
                )
            with self.assertRaisesRegex(ValueError, "pinned ACPX connection"):
                _pilot_transport_step(
                    Path("/pilot/worktree"),
                    argv,
                    attempt.handle,
                    connection="opencode",
                    effort="medium",
                )
            environment = _pilot_environment(codex, attempt)
            enabled = _pilot_command(codex, attempt, "create", None, Path("/pilot/mcp.json"))
            self.assertEqual("/pilot/mcp.json", enabled[enabled.index("--mcp-config") + 1])
            start = (
                json.dumps(
                    {
                        "action": "start",
                        "attempt": {
                            "run_id": attempt.run_id,
                            "node_id": attempt.node_id,
                            "dispatch_id": attempt.dispatch_id,
                            "operation_key": attempt.operation_key,
                            "handle": attempt.handle,
                            "generation": attempt.generation,
                        },
                        "step": "create",
                        "prompt": None,
                        "tool_enabled": True,
                    }
                ).encode()
                + b"\n"
            )
            with self.assertRaisesRegex(ValueError, "Invalid pilot tool request"):
                _pilot_request(codex, Path(codex.control), start)
            opted_in = replace(codex, factory_tool_enabled=True)
            hello = _pilot_request(opted_in, Path(opted_in.control), b'{"action":"hello"}\n')
            self.assertIs(hello["factory_tool_enabled"], True)
        self.assertEqual("/pilot/codex", environment["CODEX_PATH"])
        self.assertEqual(f"/pilot/home/{attempt.dispatch_id}/codex", environment["CODEX_HOME"])
        self.assertNotIn("OPENROUTER_API_KEY", environment)
        self.assertNotIn("codex_auth", environment)

    @pytest.mark.level("integration")
    def test_codex_effort_mapping_is_bound_to_the_pilot(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        fixture.fake_acp()
        state = fixture.ledger.init(fixture.g, fixture.config, pilot_bundle_sha256="a" * 64)
        config = state["config"]
        profile = config["profiles"][state["graph"]["agents"]["author"]["profile"]]
        profile["connection"] = "codex-pilot"
        profile["harness"] = "codex"
        config["acpx"]["connections"]["codex-pilot"] = config["acpx"]["connections"]["zcode"]
        model = config["models"][profile["model"]]
        model["id"] = "fixture-codex-model"
        model["effort"] = "high"
        argv = build_command(state, "write-label", "set-effort")
        self.assertIn("fixture-codex-model", argv)
        self.assertEqual(["codex-pilot", "set", "reasoning_effort", "high"], argv[-6:-2])
        state.pop("pilot_bundle_sha256")
        with self.assertRaisesRegex(ValueError, "needs a confirmed backend-specific mapping"):
            build_command(state, "write-label", "set-effort")


@pytest.mark.level("integration")
@unittest.skipUnless(sys.platform == "linux", "Linux seccomp required")
class LinuxWorkerFilterTests(unittest.TestCase):
    @unittest.skipIf(
        sys.platform == "linux" and os.getuid() == 0, "A non-root worker UID is required"
    )
    def test_bound_worker_asks_and_acknowledges_over_authenticated_ingress(self) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        checksum = "a" * 64
        fixture.ledger.init(fixture.g, fixture.config, pilot_bundle_sha256=checksum)
        node = "write-label"
        fixture.start(node)
        with fixture.ledger.locked(wait=True):
            state = fixture.ledger.read()
            dispatch = state["nodes"][node]["dispatch_id"]
            fixture.ledger.save(
                state,
                "transport_requested",
                node=node,
                dispatch_id=dispatch,
                operation="prompt",
                operation_key=graph_identity([state["run_id"], dispatch, "prompt"]),
            )
        address = _attempt_address(fixture.ledger, node)
        with (
            tempfile.TemporaryDirectory(prefix="worker-question-") as temporary,
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            control = Path(temporary)
            control.chmod(0o710)
            binding = Binding(
                run_id=address.run_id,
                workspace=str(fixture.root),
                config_path=".factory/factory.yaml",
                task="factory-pilot:sha256:" + checksum,
                mode="worktree",
                pilot_bundle_sha256=checksum,
            )
            atomic_json(control / "start.json", binding.model_dump(mode="json"))
            path = control / "report.sock"
            with (
                use_environment({**settings(), CONTROL: str(control)}),
                worker_report_ingress(
                    fixture.ledger,
                    address,
                    path,
                    worker_uid=os.getuid(),
                    worker_gid=os.getgid(),
                ),
            ):
                with self.assertRaisesRegex(ValueError, "Worker request rejected"):
                    ask_worker_question(path, node, "f" * 32, "Foreign")
                self.assertFalse(fixture.ledger.read().get("pilot_questions"))
                poll_started = Event()
                release_poll = Event()
                lock_requested = Event()
                requested_wait: list[bool] = []
                original_lock = fixture.ledger.locked

                def pause_poll(
                    ledger: Ledger, question: str, *, address: AttemptAddress
                ) -> tuple[PilotQuestion, str] | None:
                    poll_started.set()
                    self.assertTrue(release_poll.wait(10))
                    return issue_pilot_answer(ledger, question, address=address)

                def record_lock(*, wait: bool = False) -> AbstractContextManager[None]:
                    requested_wait.append(wait)
                    lock_requested.set()
                    return original_lock(wait=wait)

                with patch(
                    "factory.runtime.implement_runtime.issue_pilot_answer", side_effect=pause_poll
                ):
                    waiting = executor.submit(ask_worker_question, path, node, dispatch, "Choose")
                    self.assertTrue(poll_started.wait(10))
                    with (
                        original_lock(wait=True),
                        patch.object(fixture.ledger, "locked", side_effect=record_lock),
                    ):
                        release_poll.set()
                        self.assertTrue(lock_requested.wait(10))
                        self.assertEqual(requested_wait, [True])
                        self.assertFalse(waiting.done())
                (question_id,) = fixture.ledger.read()["pilot_questions"]
                command_id = "e" * 32
                record_pilot_answer(
                    fixture.ledger,
                    question_id,
                    command_id,
                    "Continue",
                    False,
                    dispatch,
                    address.generation,
                )
                delivery = waiting.result(timeout=10)
                assert isinstance(delivery, dict)
                self.assertEqual(delivery["answer"], "Continue")
                self.assertEqual(delivery["command"], command_id)
                proof = Path(delivery["proof_file"])
                self.addCleanup(lambda: proof.unlink(missing_ok=True))
                self.assertEqual(
                    acknowledge_worker_answer(
                        path, node, dispatch, question_id, command_id, str(proof)
                    ),
                    {"question": question_id, "delivery": "accepted"},
                )
                self.assertFalse(proof.exists())

    def test_codex_handoff_requires_private_regular_login_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory).resolve() / "auth.json"
            path.write_text('{"fixture":"synthetic"}', encoding="utf-8")
            path.chmod(0o600)
            self.assertEqual('{"fixture":"synthetic"}', _read_codex_auth(path))
            alias = path.with_name("linked.json")
            alias.symlink_to(path)
            with self.assertRaisesRegex(ValueError, "not protected"):
                _read_codex_auth(alias)
            path.chmod(0o640)
            with self.assertRaisesRegex(ValueError, "not protected"):
                _read_codex_auth(path)

    def test_writer_scope_grant_and_freeze_only_owned_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.txt"
            source.write_text("original", encoding="utf-8")
            source.chmod(0o644)
            neighbor = root / "neighbor.txt"
            neighbor.write_text("untouched", encoding="utf-8")
            neighbor.chmod(0o644)
            attempt = {"status": "reserved", "dispatch_id": "a" * 32}
            ledger = MagicMock(spec=Ledger)
            ledger.root = root
            ledger.locked.side_effect = nullcontext
            ledger.read.return_value = {
                "graph": {"nodes": [{"id": "writer", "owns": ["source.txt"]}]},
                "nodes": {"writer": attempt},
            }
            _grant_pilot_writer_scope(ledger, "writer", os.getgid(), "a" * 32)
            self.assertEqual(0o660, source.stat().st_mode & 0o777)
            self.assertEqual(0o644, neighbor.stat().st_mode & 0o777)
            attempt["status"] = "done"
            _freeze_pilot_writer_scope(ledger, "writer")
            self.assertEqual(0o640, source.stat().st_mode & 0o777)
            self.assertEqual(0o644, neighbor.stat().st_mode & 0o777)

    @unittest.skipIf(
        sys.platform == "linux" and os.getuid() == 0, "A non-root worker UID is required"
    )
    def test_ingress_rejects_foreign_dispatch_and_replays_same_submission(self) -> None:
        address = AttemptAddress("run-" + "a" * 12, "writer", "b" * 32, "c" * 64, "session", 3)
        draft = {
            "run_id": address.run_id,
            "node_id": address.node_id,
            "dispatch_id": address.dispatch_id,
        }
        ledger = MagicMock()
        observed_environments: list[dict[str, str]] = []

        def prepare_report(*_args: object, **_kwargs: object) -> dict[str, str]:
            observed_environments.append(dict(settings()))
            return {"dispatch_id": address.dispatch_id}

        ledger.prepare_report.side_effect = prepare_report
        environment = {"FACTORY_ISOLATED_CONTROL": "/fixture/control"}
        with tempfile.TemporaryDirectory() as directory:
            Path(directory).chmod(0o710)
            path = Path(directory) / "reports.sock"
            with (
                use_environment(environment),
                worker_report_ingress(
                    ledger, address, path, worker_uid=os.getuid(), worker_gid=os.getgid()
                ),
            ):
                with self.assertRaisesRegex(ValueError, "rejected"):
                    submit_worker_draft(path, {**draft, "dispatch_id": "f" * 32}, [])
                self.assertEqual(0, ledger.prepare_report.call_count)
                first = submit_worker_draft(path, draft, [])
                self.assertEqual(first, submit_worker_draft(path, draft, []))
        self.assertEqual(2, ledger.prepare_report.call_count)
        self.assertEqual([environment, environment], observed_environments)
        self.assertEqual(3, ledger.prepare_report.call_args.kwargs["expected_generation"])
        self.assertEqual(address.handle, ledger.prepare_report.call_args.kwargs["expected_handle"])
        self.assertEqual(
            address.operation_key, ledger.prepare_report.call_args.kwargs["expected_operation_key"]
        )

    @unittest.skipIf(
        sys.platform == "linux" and os.getuid() == 0, "A non-root worker UID is required"
    )
    def test_report_ingress_returns_bounded_actionable_errors(self) -> None:
        address = AttemptAddress("run-" + "a" * 12, "verifier", "b" * 32, "c" * 64, "session", 3)
        draft = {
            "run_id": address.run_id,
            "node_id": address.node_id,
            "dispatch_id": address.dispatch_id,
        }
        ledger = MagicMock()
        with tempfile.TemporaryDirectory() as directory:
            Path(directory).chmod(0o710)
            path = Path(directory) / "reports.sock"
            with worker_report_ingress(
                ledger, address, path, worker_uid=os.getuid(), worker_gid=os.getgid()
            ):
                failures = (
                    (
                        subprocess.CalledProcessError(
                            1, ["git", "/sensitive/checkout"], stderr="private-stderr"
                        ),
                        "invalid_operation",
                    ),
                    (
                        ValueError("Verifier assessment source changed for private-key"),
                        "invalid_report_draft",
                    ),
                    (ValueError("Missing required review criteria"), "invalid_report_draft"),
                    (OSError("/private/path"), "invalid_operation"),
                )
                for failure, code in failures:
                    with self.subTest(code=code):
                        ledger.prepare_report.side_effect = failure
                        with self.assertRaises(ValueError) as caught:
                            submit_worker_draft(path, draft, [])
                        self.assertEqual(code, error_code(caught.exception))
                        self.assertNotIn("private", str(caught.exception))
                        self.assertNotIn("sensitive", str(caught.exception))

    @unittest.skipIf(
        sys.platform == "linux" and os.getuid() == 0, "A non-root worker UID is required"
    )
    def test_review_ingress_returns_specific_test_context_feedback(self) -> None:
        address = AttemptAddress(
            "run-" + "a" * 12, "reviewer-main", "b" * 32, "c" * 64, "session", 0
        )
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        directory.chmod(0o710)
        path = directory / "review.sock"
        reply = MagicMock(
            side_effect=[
                ValueError("Invalid managed Review test context"),
                ValueError("Missing managed Review test reading receipts"),
            ]
        )
        with worker_report_ingress(
            MagicMock(),
            address,
            path,
            worker_uid=os.getuid(),
            worker_gid=os.getgid(),
            review_delivery=reply,
        ):
            with self.assertRaisesRegex(ValueError, "top-level test_context.*operation numbers"):
                submit_worker_review(path, {})
            with self.assertRaisesRegex(ValueError, "Missing Review test reading receipts"):
                submit_worker_review(path, {})

    @unittest.skipIf(
        sys.platform == "linux" and os.getuid() == 0, "A non-root worker UID is required"
    )
    def test_review_stdio_reaches_exact_protected_ingress_for_each_reply_kind(self) -> None:
        from factory.paths import FACTORY_ROOT
        from factory.review import review_run, subject
        from tests.factory.review.fixture_protocol import ProtocolFixture

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        directory.chmod(0o710)
        path = directory / "review.sock"
        fixture = ProtocolFixture(directory)
        with chdir(directory):
            snapshot = subject.capture(fixture.manifest, FACTORY_ROOT)["manifest"]["snapshot_id"]
            owner = review_run.ManagedReviewOwner(
                "run-" + "a" * 12, "review-change", snapshot, "b" * 64
            )
            review_run.initialize_request(fixture.manifest, owner.key, owner=owner)
        for node, role, action in (
            ("managed-review-decision", "judge", "decision-submit"),
            ("reviewer-main", "reviewer", "submit"),
            ("managed-review-qa", "judge", "finish"),
        ):
            with self.subTest(action=action):
                job = ManagedReviewJob(
                    owner.run_id, owner.review_id, owner.snapshot_id, node, "d" * 32, role, 0
                )
                review = ReviewToolBinding(
                    job.review_id, job.node, job.role, job.dispatch, job.handle
                )
                address = AttemptAddress(
                    job.parent,
                    job.transport_node,
                    job.dispatch,
                    job.operation("prompt"),
                    job.handle,
                    job.generation,
                )
                value = {"fixture_reply": action}
                with (
                    patch(
                        "factory.review.review_run.managed_review_checkpoint",
                        return_value={"dispatch": job.dispatch},
                    ) as checkpoint,
                    worker_report_ingress(
                        MagicMock(),
                        address,
                        path,
                        worker_uid=os.getuid(),
                        worker_gid=os.getgid(),
                        review_delivery=partial(managed_review_reply, directory, job),
                    ),
                ):
                    self.assertEqual(
                        {"dispatch": job.dispatch},
                        _pilot_mcp_request(
                            str(path),
                            job.transport_node,
                            job.dispatch,
                            {"action": "submit_review", "value": value},
                            review=review,
                        ),
                    )
                    self.assertEqual(action, review.submission)
                    checkpoint.assert_called_once_with(directory, job, "reply", value)

    @unittest.skipIf(
        sys.platform == "linux" and os.getuid() == 0, "A non-root worker UID is required"
    )
    def test_ingress_forwards_only_the_bound_check_identity(self) -> None:
        address = AttemptAddress("run-" + "a" * 12, "verify", "b" * 32, "c" * 64, "session", 3)
        ledger = MagicMock()
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("factory.runtime.implement_runtime.run_check") as execute,
        ):
            Path(directory).chmod(0o710)
            path = Path(directory) / "checks.sock"
            execute.return_value = {"execution_id": "fixture-receipt", "result": "PASS"}
            with worker_report_ingress(
                ledger, address, path, worker_uid=os.getuid(), worker_gid=os.getgid()
            ):
                with self.assertRaisesRegex(ValueError, "rejected"):
                    execute_worker_check(path, address.node_id, "d" * 32, "unit", "request")
                execute.assert_not_called()
                self.assertEqual(
                    execute.return_value,
                    execute_worker_check(
                        path, address.node_id, address.dispatch_id, "unit", "request"
                    ),
                )
            execute.assert_called_once_with(
                ledger,
                address.node_id,
                "unit",
                "request",
                expected_dispatch=address.dispatch_id,
                pilot_prompt={
                    "operation_key": address.operation_key,
                    "handle": address.handle,
                    "generation": address.generation,
                },
            )

    @patch("factory.isolated_runs.linux_supervisor._is_cgroup_v2", return_value=True)
    def test_receipt_replay_is_bound_to_attempt_and_group(self, _filesystem: object) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            group = root / "group"
            group.mkdir()
            kill = group / "cgroup.kill"
            kill.write_text("", encoding="ascii")
            (group / "cgroup.events").write_text("populated 0\n", encoding="ascii")
            identity = group_identity(group)
            attempt = Attempt("run-" + "a" * 12, "writer", "b" * 32, "c" * 64, "session", 1)
            receipt = root / f"{attempt.dispatch_id}.stopped.json"
            with self.assertRaisesRegex(ValueError, "identity"):
                stop_group(group, "foreign", attempt, receipt, timeout=1)
            self.assertEqual("", kill.read_text(encoding="ascii"))
            first = stop_group(group, identity, attempt, receipt, timeout=1)
            kill.write_text("untouched", encoding="ascii")
            self.assertEqual(first, stop_group(group, identity, attempt, receipt, timeout=1))
            with self.assertRaisesRegex(ValueError, "conflicts"):
                stop_group(group, identity, replace(attempt, generation=2), receipt, timeout=1)
            self.assertEqual("untouched", kill.read_text(encoding="ascii"))
            kill.unlink()
            (group / "cgroup.events").unlink()
            group.rmdir()
            self.assertEqual(first, stop_group(group, identity, attempt, receipt, timeout=1))
            self.assertEqual(
                first, seal_and_stop(root, root, attempt, identity, step="prompt", timeout=1)
            )
            with self.assertRaisesRegex(ValueError, "conflicts"):
                seal_and_stop(root, root, attempt, "foreign", step="prompt", timeout=1)

    @patch("factory.isolated_runs.linux_supervisor._is_cgroup_v2", return_value=True)
    @patch("factory.isolated_runs.linux_supervisor._validate_service_boundary")
    def test_local_noncreation_seals_prepare_and_replays_only_the_exact_attempt(
        self, service: MagicMock, filesystem: MagicMock
    ) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        control = root / "control"
        control.mkdir(mode=0o700)
        cgroup = root / "cgroup"
        cgroup.mkdir(mode=0o700)
        config = MagicMock(spec=PilotConfig)
        config.docker_scope = None
        config.control = str(control)
        config.cgroup_root = str(cgroup)
        config.worker_uid = os.geteuid() + 1
        config._checkout_for.return_value = root / "qualified-checkout"
        run_id = "run-" + "a" * 12
        dispatch = "b" * 32
        attempt = Attempt(
            run_id,
            "writer",
            dispatch,
            graph_identity([run_id, dispatch, "create"]),
            f"{run_id}-author-e0",
            0,
        )

        def request(
            action: str, address: Attempt = attempt, *, directory: Path = control
        ) -> dict[str, object]:
            payload = json.dumps({"action": action, "attempt": asdict(address)}).encode() + b"\n"
            return _pilot_request(config, directory, payload)

        stopped = control / f"{dispatch}.stopped.json"
        release = control / f"{dispatch}.released.json"
        with self.assertRaisesRegex(ValueError, "receipt is unavailable"):
            request("release")
        with self.assertRaisesRegex(ValueError, "another attempt or supervisor"):
            request("stop", replace(attempt, operation_key="c" * 64))
        with self.assertRaisesRegex(ValueError, "another attempt or supervisor"):
            request("stop", directory=root)
        filesystem.return_value = False
        with self.assertRaisesRegex(ValueError, "dedicated worker or cgroup root"):
            request("stop")
        filesystem.return_value = True
        group = cgroup / dispatch
        group.mkdir()
        with self.assertRaisesRegex(ValueError, "cgroup or operation evidence"):
            request("stop")
        group.rmdir()
        group_record = control / f"{dispatch}.group.json"
        group_record.touch()
        with self.assertRaisesRegex(ValueError, "Invalid worker group record"):
            request("stop")
        group_record.unlink()
        for partial_receipt in (
            control / f"{dispatch}.sealed.json",
            control / f"{dispatch}.{attempt.operation_key}.create.intent.json",
            control / f"{dispatch}.{attempt.operation_key}.create.filter.json",
            control / f"{dispatch}.{attempt.operation_key}.create.failed.json",
        ):
            with self.subTest(partial=partial_receipt.name):
                partial_receipt.touch()
                try:
                    with self.assertRaisesRegex(ValueError, "cgroup or operation evidence"):
                        request("stop")
                finally:
                    partial_receipt.unlink()
        active = control / "active.json"
        active.touch()
        with self.assertRaisesRegex(ValueError, "reservation prevents"):
            request("stop")
        active.unlink()
        self.assertFalse(stopped.exists())

        proof = request("stop")
        self.assertEqual(proof["kind"], "not_created")
        self.assertEqual(proof, request("stop"))
        self.assertEqual(proof, request("receipt"))
        record = json.loads(stopped.read_bytes())
        self.assertEqual(record["delegated_root"], group_identity(cgroup))
        self.assertEqual(record["workspace"], str(root / "qualified-checkout"))
        with self.assertRaisesRegex(ValueError, "conflicts"):
            request("stop", replace(attempt, handle=f"{run_id}-other-e0"))
        replacement = root / "replacement-cgroup"
        replacement.mkdir(mode=0o700)
        config.cgroup_root = str(replacement)
        with self.assertRaisesRegex(ValueError, "conflicts"):
            request("release")
        config.cgroup_root = str(cgroup)
        with self.assertRaisesRegex(ValueError, "sealed"):
            prepare_group(cgroup, control, attempt, worker_uid=config.worker_uid)
        self.assertFalse(group.exists())
        self.assertFalse(active.exists())
        self.assertEqual(request("release"), {"released": True})
        self.assertEqual(request("release"), {"released": True})
        self.assertEqual(stopped.read_bytes(), release.read_bytes())
        service.assert_called_with(config)

    @patch("factory.isolated_runs.linux_supervisor._is_cgroup_v2", return_value=True)
    def test_prelaunch_failure_can_be_stopped_without_a_filter_receipt(self, _fs: object) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            attempt = Attempt("run-" + "a" * 12, "writer", "b" * 32, "c" * 64, "session", 0)
            group = root / attempt.dispatch_id
            group.mkdir()
            identity = group_identity(group)
            session = {
                name: value for name, value in asdict(attempt).items() if name != "operation_key"
            }
            prefix = f"{attempt.dispatch_id}.{attempt.operation_key}.create"
            (root / "active.json").write_text(json.dumps(session))
            (root / f"{attempt.dispatch_id}.group.json").write_text(
                json.dumps({"session": session, "identity": identity})
            )
            (root / f"{prefix}.failed.json").write_text(
                json.dumps({"attempt": asdict(attempt), "step": "create"})
            )
            intent = root / f"{prefix}.intent.json"
            intent.touch()
            kill = group / "cgroup.kill"
            kill.touch()
            (group / "cgroup.events").write_text("populated 0\n")
            with self.assertRaisesRegex(ValueError, "binding differs"):
                seal_and_stop(root, root, attempt, identity, step="create", timeout=1)
            self.assertEqual("", kill.read_text())
            intent.unlink()
            (root / f"{prefix}.failed.json").unlink()
            proof = seal_and_stop(root, root, attempt, identity, step="create", timeout=1)
            self.assertEqual("1", kill.read_text())
            self.assertEqual(
                proof, seal_and_stop(root, root, attempt, identity, step="create", timeout=1)
            )

    @patch("factory.isolated_runs.linux_supervisor._is_cgroup_v2", return_value=True)
    def test_stop_after_initial_launcher_exits_without_filter_receipt(self, _fs: object) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            attempt = Attempt("run-" + "a" * 12, "writer", "b" * 32, "c" * 64, "session", 0)
            group = root / attempt.dispatch_id
            group.mkdir()
            identity = group_identity(group)
            session = {
                key: value for key, value in asdict(attempt).items() if key != "operation_key"
            }
            atomic_json(root / "active.json", session)
            atomic_json(
                root / f"{attempt.dispatch_id}.group.json",
                {
                    "session": session,
                    "identity": identity,
                },
            )
            launcher = MagicMock(spec=subprocess.Popen)
            launcher.stdin = io.BytesIO()
            launcher.wait.return_value = 126
            with (
                patch(
                    "factory.isolated_runs.linux_supervisor.subprocess.Popen", return_value=launcher
                ),
                self.assertRaisesRegex(ValueError, "acknowledgement is unknown"),
            ):
                launch_worker(
                    root,
                    root,
                    attempt,
                    identity,
                    worker_uid=1001,
                    worker_gid=1001,
                    executable=Path("/pinned/client"),
                    argv=["/pinned/client"],
                    cwd=root,
                    environment={},
                    step="create",
                )
            launcher.wait.assert_called_once_with(timeout=2)
            prefix = f"{attempt.dispatch_id}.{attempt.operation_key}.create"
            witness = root / f"{prefix}.launcher-exited.json"
            intent = root / f"{prefix}.intent.json"
            self.assertTrue(intent.is_file())
            self.assertEqual(
                json.loads(witness.read_bytes()),
                {
                    "attempt": asdict(attempt),
                    "group_identity": identity,
                    "status": "launcher_exited_before_filter",
                    "exit_code": 126,
                },
            )
            kill = group / "cgroup.kill"
            kill.touch()
            (group / "cgroup.events").write_text("populated 0\n")
            config = MagicMock(cgroup_root=str(root), docker_scope=None)
            payload = json.dumps({"action": "stop", "attempt": asdict(attempt)}).encode() + b"\n"
            with patch(
                "factory.isolated_runs.linux_supervisor._retain_worker_usage", return_value=None
            ):
                foreign = json.loads(witness.read_bytes())
                atomic_json(witness, {**foreign, "group_identity": "different"})
                with self.assertRaises(ValueError):
                    _pilot_request(config, root, payload)
                self.assertEqual(kill.read_text(), "")
                atomic_json(witness, foreign)
                for conflicting in (
                    root / f"{prefix}.filter.json",
                    root / f"{prefix}.result.json",
                    root / f"{attempt.dispatch_id}.{'d' * 64}.prompt.intent.json",
                ):
                    with self.subTest(conflicting=conflicting.name):
                        conflicting.write_text("{}")
                        with self.assertRaises(ValueError):
                            _pilot_request(config, root, payload)
                        self.assertEqual(kill.read_text(), "")
                        conflicting.unlink()
                events = group / "cgroup.events"
                events.write_text("populated 1\n")
                with self.assertRaisesRegex(TimeoutError, "remains populated"):
                    seal_and_stop(root, root, attempt, identity, step="create", timeout=0.01)
                self.assertFalse((root / f"{attempt.dispatch_id}.stopped.json").exists())
                events.write_text("populated 0\n")
                proof = _pilot_request(config, root, payload)
                self.assertEqual(proof, _pilot_request(config, root, payload))
            self.assertEqual(kill.read_text(), "1")
            self.assertTrue((root / f"{attempt.dispatch_id}.sealed.json").is_file())

    @patch("factory.isolated_runs.linux_supervisor._is_cgroup_v2", return_value=True)
    def test_unconfirmed_initial_launcher_never_records_a_stop_witness(self, _fs: object) -> None:
        for outcome in (-9, subprocess.TimeoutExpired("launcher", 2)):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                attempt = Attempt("run-" + "a" * 12, "writer", "b" * 32, "c" * 64, "session", 0)
                group = root / attempt.dispatch_id
                group.mkdir()
                identity = group_identity(group)
                session = {
                    key: value for key, value in asdict(attempt).items() if key != "operation_key"
                }
                atomic_json(root / "active.json", session)
                atomic_json(
                    root / f"{attempt.dispatch_id}.group.json",
                    {
                        "session": session,
                        "identity": identity,
                    },
                )
                launcher = MagicMock(spec=subprocess.Popen)
                launcher.stdin = io.BytesIO()
                launcher.wait.side_effect = [outcome]
                prefix = f"{attempt.dispatch_id}.{attempt.operation_key}.create"
                with (
                    patch(
                        "factory.isolated_runs.linux_supervisor.subprocess.Popen",
                        return_value=launcher,
                    ),
                    self.assertRaises((ValueError, TimeoutError)),
                ):
                    launch_worker(
                        root,
                        root,
                        attempt,
                        identity,
                        worker_uid=1001,
                        worker_gid=1001,
                        executable=Path("/pinned/client"),
                        argv=["/pinned/client"],
                        cwd=root,
                        environment={},
                        step="create",
                    )
                launcher.wait.assert_called_once_with(timeout=2)
                self.assertTrue((root / f"{prefix}.intent.json").is_file())
                self.assertFalse((root / f"{prefix}.launcher-exited.json").exists())
                with self.assertRaisesRegex(ValueError, "binding differs"):
                    seal_and_stop(root, root, attempt, identity, step="create", timeout=1)

    def test_filter_is_inherited_across_exec(self) -> None:
        source = """
import ctypes, os, sys
from factory.isolated_runs.linux_supervisor import install_worker_filter
libc = ctypes.CDLL(None, use_errno=True)
if libc.prctl(38, 1, 0, 0, 0):
    raise OSError(ctypes.get_errno(), 'PR_SET_NO_NEW_PRIVS')
install_worker_filter()
os.execv(sys.executable, [sys.executable, '-c', '''
import errno, socket
a, b = socket.socketpair()
try:
    a.sendmsg([b'x'])
except OSError as exc:
    if exc.errno != errno.EPERM:
        raise
else:
    raise AssertionError('sendmsg permitted after exec')
'''])
"""
        result = subprocess.run(
            [sys.executable, "-c", source], capture_output=True, text=True, check=False, timeout=20
        )
        self.assertEqual(0, result.returncode, result.stderr)
