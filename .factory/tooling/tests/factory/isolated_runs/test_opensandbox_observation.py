"""Project fresh, safe facts from receiver receipts without creating a journal."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from factory.environment import settings
from factory.isolated_runs.binding import CONTROL, Binding
from factory.isolated_runs.receiver import RoleRoute, observe
from factory.runtime.workflow_core import atomic_json

_RUN = "run-123456789abc"
_NODE = "check-node"
_DISPATCH = "1" * 32
_EXECUTION = "2" * 64
_INTENT_ONLY = "3" * 64
_HANDLE = "private-session-handle"
_WIRE_SESSION = "wire-session"
_PROMPT = {
    "jsonrpc": "2.0",
    "id": 7,
    "method": "session/prompt",
    "params": {"sessionId": _WIRE_SESSION},
}
_RESULT = {"jsonrpc": "2.0", "id": 7, "result": {"stopReason": "end_turn"}}


def _retry(retry: object, *, session: str = _WIRE_SESSION) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": session,
            "update": {
                "sessionUpdate": "session_info_update",
                "_meta": {"opencode/retry": retry},
            },
        },
    }


_PAUSE = _retry({"error": {"type": "provider.rate-limit"}})
_CLEAR = _retry(None)


class ObservationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        binding = Binding(
            run_id=_RUN,
            workspace=str(self.directory),
            config_path=".factory/factory.yaml",
            mode="container",
            task="fixture",
            resource_id="sandbox-fixture",
        )
        atomic_json(self.directory / "start.json", binding.model_dump())

    def _state(
        self,
        *,
        requested_model: str = "gpt-requested",
        confirmed_model: str = "gpt-confirmed",
        harness: str = "codex",
    ) -> dict[str, object]:
        command = {
            "run_id": _RUN,
            "node_id": _NODE,
            "dispatch_id": _DISPATCH,
            "status": "RUNNING",
            "started_at": 13.0,
            "spec": {
                "id": "lint-app",
                "kind": "static",
                "execution": {
                    "argv": ["private-argv", "/private/host-path"],
                    "timeout_seconds": 5,
                },
            },
            "output": "/private/log-path",
            "error": "private-raw-provider-error",
        }
        return {
            "run_id": _RUN,
            "revision": 9,
            "status": "active",
            "nodes": {
                _NODE: {
                    "status": "running",
                    "attempt": 1,
                    "dispatch_id": _DISPATCH,
                    "role": "implementer",
                    "profile": "build-worker",
                    "handle": _HANDLE,
                }
            },
            "config": {
                "profiles": {
                    "build-worker": {
                        "model": "selected",
                        "harness": harness,
                        "runner": "acpx",
                        "connection": "connection-a",
                    }
                },
                "models": {"selected": {"id": requested_model}},
            },
            "executions": {
                _EXECUTION: {
                    **command,
                    "owner": {"execution_id": _EXECUTION, "process_group": 5, "platform": "posix"},
                },
                _INTENT_ONLY: command,
            },
            "events": [
                {
                    "event": "bound",
                    "node": _NODE,
                    "dispatch_id": _DISPATCH,
                    "handle": _HANDLE,
                    "model": confirmed_model,
                    "at": 11.0,
                },
                {"event": "packet_confirmed", "node": _NODE, "dispatch_id": _DISPATCH, "at": 12.0},
                {"event": "check_process", "node": _NODE, "execution_id": _EXECUTION, "at": 14.0},
                {"event": "poll", "at": 20.0},
                {"event": "session_replaced", "at": 30.0, "reason": "private-raw-provider-error"},
            ],
        }

    def test_fresh_progress_uses_confirmed_event_and_current_dispatch(self) -> None:
        with (
            patch("factory.isolated_runs.receiver._journal", return_value=self._state()),
            patch("factory.isolated_runs.receiver.command_worker.active_timing", return_value=None),
        ):
            first = observe(self.directory)
            self.assertEqual(observe(self.directory), first)
        self.assertEqual((first.last_event, first.last_progress_at), ("check_process", 14.0))
        self.assertEqual([command.execution_id for command in first.active_commands], [_EXECUTION])
        (command,) = first.active_commands
        self.assertEqual(command.stage, "static")
        self.assertIsNone(command.remaining_seconds)
        self.assertIsNone(command.overdue)
        (route,) = first.role_routes
        self.assertEqual((route.role, route.profile), ("implementer", "build-worker"))
        self.assertEqual(
            (route.requested_model, route.confirmed_model), ("gpt-requested", "gpt-confirmed")
        )
        self.assertEqual(
            (route.requested_runner, route.requested_connection), ("acpx", "connection-a")
        )
        self.assertIsNone(route.confirmed_runner)
        self.assertIsNone(route.confirmed_provider)
        output = first.model_dump_json()
        for secret in (_HANDLE, "/private/", "private-argv", "private-raw-provider-error"):
            self.assertNotIn(secret, output)

    def test_provider_qualified_model_keeps_the_requested_and_confirmed_ids(self) -> None:
        model = "openrouter/z-ai/glm-5.3"
        with (
            patch(
                "factory.isolated_runs.receiver._journal",
                return_value=self._state(requested_model=model, confirmed_model=model),
            ),
            patch("factory.isolated_runs.receiver.command_worker.active_timing", return_value=None),
        ):
            (route,) = observe(self.directory).role_routes
        self.assertEqual((route.requested_model, route.confirmed_model), (model, model))

    def test_model_ids_exclude_paths_urls_and_credential_markers(self) -> None:
        for model in (
            "https://private.example/model",
            "/private/model",
            r"C:\private\model",
            "provider/../private",
            "provider/./model",
            "provider//model",
            "openrouter/Sk-proj-fixture-marker",
            "openrouter/github_pat_fixture_marker",
        ):
            with (
                self.subTest(model=model),
                patch(
                    "factory.isolated_runs.receiver._journal",
                    return_value=self._state(requested_model=model, confirmed_model=model),
                ),
                patch(
                    "factory.isolated_runs.receiver.command_worker.active_timing",
                    return_value=None,
                ),
            ):
                (route,) = observe(self.directory).role_routes
                self.assertIsNone(route.requested_model)
                self.assertIsNone(route.confirmed_model)

    def test_active_deadline_requires_comparable_physical_receipt(self) -> None:
        timings = iter((("lint-app", 2.5), ("lint-app", -1.25), ("/private/checks", -6.0)))
        previous = settings().get(CONTROL)

        def timing(root: Path, execution_id: str, receipt: object) -> tuple[str, float]:
            self.assertEqual(settings().get(CONTROL), str(self.directory))
            self.assertEqual((root, execution_id), (self.directory, _EXECUTION))
            return next(timings)

        with (
            patch(
                "factory.isolated_runs.receiver._journal",
                return_value=self._state(confirmed_model="sk-unexpected-model-credential"),
            ),
            patch(
                "factory.isolated_runs.receiver.command_worker.active_timing",
                side_effect=timing,
            ),
        ):
            before, after, invalid = (observe(self.directory) for _ in range(3))
        self.assertEqual(settings().get(CONTROL), previous)
        (command,) = before.active_commands
        self.assertEqual(
            (command.stage, command.remaining_seconds, command.overdue), ("lint-app", 2.5, False)
        )
        (command,) = after.active_commands
        self.assertEqual(
            (command.stage, command.remaining_seconds, command.overdue), ("lint-app", -1.25, True)
        )
        (command,) = invalid.active_commands
        self.assertEqual(
            (command.stage, command.remaining_seconds, command.overdue), ("static", None, None)
        )
        self.assertIsNone(before.role_routes[0].confirmed_model)

    def test_observation_with_no_journal_leaves_checkout_untouched(self) -> None:
        before = sorted(self.directory.iterdir())
        status = observe(self.directory)
        self.assertEqual(sorted(self.directory.iterdir()), before)
        self.assertIsNone(status.journal)
        self.assertIsNone(status.last_event)
        self.assertIsNone(status.last_progress_at)
        self.assertEqual(status.active_commands, [])

    def test_provider_pause_is_projected_for_the_current_opencode_dispatch_only(self) -> None:
        active = self._state(harness="opencode")
        with (
            patch("factory.isolated_runs.receiver._journal", side_effect=[active, self._state()]),
            patch("factory.isolated_runs.receiver.command_worker.active_timing", return_value=None),
            patch(
                "factory.isolated_runs.receiver.current_provider_pause_observation",
                return_value=SimpleNamespace(
                    pause={
                        "kind": "rate_limit",
                        "resume_after": 60.0,
                        "raw": "private-provider-text",
                    },
                    ended=False,
                ),
            ) as read_pause,
        ):
            paused = observe(self.directory)
            ordinary = observe(self.directory)
        read_pause.assert_called_once_with(self.directory, active, _DISPATCH)
        (route,) = paused.role_routes
        self.assertEqual(route.provider_pause, {"kind": "rate_limit", "resume_after": 60.0})
        self.assertEqual(route.confirmed_runner, "acpx")
        self.assertIsNone(ordinary.role_routes[0].provider_pause)
        self.assertNotIn("private-provider-text", paused.model_dump_json())

    def _wire(self, stream: str, *frames: object, complete: bool = True) -> None:
        path = self.directory / stream
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "\n".join(json.dumps(frame) for frame in frames)
        path.write_text(text + ("\n" if complete else ""), encoding="utf-8")

    def _route(
        self,
        stream: str,
        *events: dict[str, object],
        registered: bool = True,
        additional_streams: tuple[str, ...] = (),
    ) -> RoleRoute:
        state = self._state(harness="opencode")
        state["transport_artifacts"] = [stream, *additional_streams] if registered else []
        requested = {
            "event": "transport_requested",
            "at": 40.0,
            "operation": "prompt",
            "dispatch_id": _DISPATCH,
            "node": _NODE,
            "session": _HANDLE,
            "stdout": stream,
        }
        state["events"] = [requested, *events]
        with (
            patch("factory.isolated_runs.receiver._journal", return_value=state),
            patch("factory.isolated_runs.receiver.command_worker.active_timing", return_value=None),
        ):
            (route,) = observe(self.directory).role_routes
        return route

    def test_matching_explicit_clear_ends_only_the_same_prompt_pause(self) -> None:
        stream = ".factory/memory/state/first.stdout"
        self._wire(stream, _PROMPT, _PAUSE, _retry(None, session="other-session"))
        paused = self._route(stream)
        self.assertEqual(paused.provider_pause, {"kind": "rate_limit", "resume_after": None})
        self.assertFalse(paused.provider_pause_ended)
        self._wire(stream, _PROMPT, _PAUSE, _CLEAR, _CLEAR)
        ended = self._route(stream)
        self.assertTrue(ended.provider_pause_ended)
        self.assertIsNone(ended.provider_pause)
        self._wire(stream, _PROMPT, _PAUSE, _CLEAR, _PAUSE)
        self.assertFalse(self._route(stream).provider_pause_ended)
        self._wire(stream, _PROMPT, _PAUSE, _CLEAR, _PROMPT)
        self.assertFalse(self._route(stream).provider_pause_ended)

    def test_old_end_evidence_does_not_follow_a_new_prompt_on_the_same_dispatch(self) -> None:
        stream = ".factory/memory/state/first.stdout"
        other = ".factory/memory/state/second.stdout"
        self._wire(stream, _PROMPT, _PAUSE, _CLEAR)
        self.assertTrue(self._route(stream).provider_pause_ended)
        self._wire(other, {**_PROMPT, "id": 8}, _CLEAR)
        requested = {
            "event": "transport_requested",
            "at": 50.0,
            "operation": "prompt",
            "dispatch_id": _DISPATCH,
            "node": _NODE,
            "session": _HANDLE,
            "stdout": other,
        }
        self.assertFalse(
            self._route(stream, requested, additional_streams=(other,)).provider_pause_ended
        )

    def test_terminal_end_requires_matching_successful_transport_and_complete_file(self) -> None:
        stream = ".factory/memory/state/prompt.stdout"
        returned = {
            "event": "transport_returned",
            "at": 45.0,
            "operation": "prompt",
            "dispatch_id": _DISPATCH,
            "node": _NODE,
            "session": _HANDLE,
            "stdout": stream,
            "exit_code": 0,
        }
        self._wire(stream, _PROMPT, _PAUSE, _RESULT)
        self.assertTrue(self._route(stream, returned).provider_pause_ended)
        self.assertFalse(self._route(stream).provider_pause_ended)
        self.assertFalse(self._route(stream, returned, registered=False).provider_pause_ended)
        for wrong in (
            {"status": "stale"},
            {"event": "transport_interrupted"},
            {"exit_code": 1},
            {"dispatch_id": "a" * 32},
            {"session": "different-handle"},
            {"stdout": ".factory/memory/state/other.stdout"},
        ):
            with self.subTest(wrong=wrong):
                self.assertFalse(self._route(stream, {**returned, **wrong}).provider_pause_ended)
        self._wire(stream, _PROMPT, _PAUSE, {**_RESULT, "id": 8})
        self.assertFalse(self._route(stream, returned).provider_pause_ended)
        self._wire(stream, _PROMPT, _PAUSE, _CLEAR)
        interrupted = {**returned, "event": "transport_interrupted"}
        self.assertFalse(self._route(stream, interrupted).provider_pause_ended)
        self._wire(
            stream,
            _PROMPT,
            _PAUSE,
            {
                "jsonrpc": "2.0",
                "id": 7,
                "error": {
                    "code": -32000,
                    "message": "private response",
                    "data": {"errorName": "provider.rate-limit", "retryAfterMs": 1000},
                },
            },
        )
        terminal_pause = self._route(stream, {**returned, "exit_code": 1})
        self.assertEqual(
            terminal_pause.provider_pause, {"kind": "rate_limit", "resume_after": 46.0}
        )
        self.assertFalse(terminal_pause.provider_pause_ended)
        self._wire(stream, _PROMPT, _PAUSE, _CLEAR, complete=False)
        self.assertFalse(self._route(stream).provider_pause_ended)
        (self.directory / stream).unlink()
        self.assertFalse(self._route(stream, returned).provider_pause_ended)
