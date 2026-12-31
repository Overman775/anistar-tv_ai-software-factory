"""Exercise isolated request identity and PR delivery through the public CLI."""

import asyncio
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout, suppress
from functools import cached_property
from pathlib import Path
from threading import Barrier, Event
from typing import Any
from unittest.mock import patch

import pytest

from factory.cli import main
from factory.contracts.runs import CallContext, RunAddress, RunEvent, RunUpdate
from factory.control.observations import Observations
from factory.database.sqlite.isolated_run_registry import Registry
from factory.database.sqlite.workflow_db import DATABASE, database
from factory.environment import settings, use_environment
from factory.isolated_runs import receiver_transfer, worktree
from factory.isolated_runs.archive_files import ResultReceipt
from factory.isolated_runs.binding import CONTROL, Binding
from factory.isolated_runs.contracts import (
    Base,
    CollectReceipt,
    CollectRequest,
    JournalStatus,
    PilotQuestionView,
    Question,
    Request,
    Result,
    Run,
    WaitSpan,
)
from factory.isolated_runs.diagnostics import live_status
from factory.isolated_runs.environment import Environment, Resource
from factory.isolated_runs.history import (
    accept_result,
    open_verified_closure,
    prepare_closure,
    ready_result,
    terminal_payloads_for_release,
    verify_predecessor,
)
from factory.isolated_runs.host import Host
from factory.isolated_runs.hosts import connection_material
from factory.isolated_runs.project import SUBMIT_OPERATOR, git, run_directory
from factory.isolated_runs.receiver_read import observe, observe_view
from factory.isolated_runs.receiver_records import Observation, ObservationView
from factory.paths import FACTORY_ROOT
from factory.runtime import graph_inputs
from factory.runtime.scheduling import lifecycle_graph
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid, atomic_json, digest
from tests import CLI, CLI_TIMEOUT
from tests.factory.control.fixtures import saved_facts
from tests.factory.runtime.workflow_fixture import WorkflowFixture

CONFIG = ".factory/factory.yaml"
ALTERNATE = ".factory/alternate.yaml"
PR_URL = "https://github.example/owner/project/pull/42"


@pytest.mark.level("integration")
class RunsListArgumentTests(unittest.TestCase):
    def test_list_limit_rejects_invalid_arguments_in_both_modes(self) -> None:
        with patch("factory.isolated_runs.cli._owner_root") as owner_root:
            for value in ((), ("",), ("0",), ("-1",), ("1.5",), ("text",)):
                for json_mode in (False, True):
                    with self.subTest(value=value, json_mode=json_mode):
                        output, errors = io.StringIO(), io.StringIO()
                        args = ["runs", "list", "--limit", *value]
                        if json_mode:
                            args.append("--json")
                        with (
                            redirect_stdout(output),
                            redirect_stderr(errors),
                            self.assertRaises(SystemExit) as caught,
                        ):
                            main(args)
                        self.assertEqual(caught.exception.code, 2)
                        if json_mode:
                            payload = json.loads(output.getvalue())
                            self.assertIs(payload["ok"], False)
                            self.assertEqual(payload["error"]["code"], "usage_error")
                            self.assertIn("--limit", payload["error"]["message"])
                            self.assertEqual(errors.getvalue(), "")
                        else:
                            self.assertIn("--limit", errors.getvalue())
                            self.assertEqual(output.getvalue(), "")
            owner_root.assert_not_called()

    def test_list_limit_help(self) -> None:
        with patch("factory.isolated_runs.cli._owner_root") as owner_root:
            for json_mode in (False, True):
                with self.subTest(json_mode=json_mode):
                    output, errors = io.StringIO(), io.StringIO()
                    args = ["runs", "list", "--help"] + (["--json"] if json_mode else [])
                    with (
                        redirect_stdout(output),
                        redirect_stderr(errors),
                        self.assertRaises(SystemExit) as caught,
                    ):
                        main(args)
                    self.assertEqual(caught.exception.code, 0)
                    self.assertEqual(errors.getvalue(), "")
                    if json_mode:
                        command = json.loads(output.getvalue())["commands"][0]
                        limit = next(arg for arg in command["arguments"] if arg["name"] == "limit")
                        self.assertIn("positive integer", limit["description"])
                        self.assertTrue(
                            any("--limit 2" in example for example in command["examples"])
                        )
                    else:
                        self.assertIn("--limit N", output.getvalue())
                        self.assertIn("positive integer", output.getvalue())
                        self.assertIn("--limit 2", output.getvalue())
            owner_root.assert_not_called()


@pytest.mark.level("integration")
class RunsOwnerRoutingTests(unittest.TestCase):
    def test_owner_routes_reject_an_untrusted_entry_before_opening_the_registry(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        git(root, "init", "-b", "main")
        with (
            patch(
                "factory.isolated_runs.cli.require_owner", side_effect=Invalid("Access denied")
            ) as require_owner,
            patch("factory.isolated_runs.cli.Registry") as registry,
            patch("factory.isolated_runs.cli.wake") as wake,
        ):
            run_id = "run-000000000001"
            for command in (
                ("submit", "--accept-local-commit", "--key", "k", "--task", "task"),
                ("list", "--limit", "1"),
                ("status", run_id),
                ("result", run_id),
                ("result", run_id, "--check", "registered"),
                ("apply", run_id, "--key", "return", "--preview", "a" * 64),
                ("watch", run_id),
                ("answer", run_id, "question", "text"),
                ("stop", run_id, "reason"),
            ):
                with self.subTest(command=command):
                    require_owner.reset_mock()
                    output = io.StringIO()
                    args = [
                        "runs",
                        "--workspace",
                        str(root),
                        "--config",
                        CONFIG,
                        *command,
                        "--json",
                    ]
                    with redirect_stdout(output):
                        self.assertEqual(main(args), 1)
                    payload = json.loads(output.getvalue())
                    self.assertIs(payload["ok"], False)
                    self.assertEqual(payload["error"]["message"], "Access denied")
                    require_owner.assert_called_once_with(root)
            registry.assert_not_called()
            wake.assert_not_called()


@pytest.mark.level("integration")
class IsolatedRunsCliTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary).resolve() / "project"
        self.root.mkdir()
        self.registry = Registry(self.root)
        git(self.root, "init", "-b", "main")
        git(self.root, "config", "maintenance.auto", "false")
        git(self.root, "config", "user.name", "Run fixture")
        git(self.root, "config", "user.email", "run@example.invalid")
        self.fixture = WorkflowFixture(self.addCleanup)
        config = self.fixture.config_file(lambda _: None)
        shutil.move(config.parent, self.root / ".factory")
        shutil.copyfile(self.root / CONFIG, self.root / ALTERNATE)
        shutil.copyfile(self.fixture.root / "AGENTS.md", self.root / "AGENTS.md")
        (self.root / ".gitignore").write_text(".factory/memory/\n.factory/diagnostics/\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "fixture")
        self.wake = self.enterContext(patch("factory.isolated_runs.cli.wake"))

    @cached_property
    def proposal(self) -> str:
        return graph_inputs.propose(
            self.root, graph_inputs.PROPOSAL.validate_python(self.fixture.g)
        )

    def args(self, *args: str, config: str = CONFIG) -> list[str]:
        return ["runs", "--workspace", str(self.root), "--config", config, *args, "--json"]

    def command(self, *args: str, config: str = CONFIG, code: int = 0) -> dict[str, Any]:
        output = io.StringIO()
        with redirect_stdout(output):
            actual = main(self.args(*args, config=config))
        payload = json.loads(output.getvalue())
        self.assertEqual(actual, code, payload)
        result = payload["result"] if actual == 0 else payload["error"]
        assert isinstance(result, dict)
        return result

    def subprocess_json(self, *args: str, cwd: Path | None = None, code: int = 0) -> Any:
        completed = subprocess.run(
            [*CLI, "runs", *args, "--json"],
            cwd=cwd or self.root,
            text=True,
            capture_output=True,
            timeout=CLI_TIMEOUT,
            check=False,
        )
        self.assertEqual(completed.returncode, code, (completed.stdout, completed.stderr))
        result = json.loads(completed.stdout)
        self.assertIs(result["ok"], code == 0)
        return result["result"] if code == 0 else result["error"]

    def submit(self, key: str, *options: str) -> str:
        result = self.command(
            "submit",
            "--accept-local-commit",
            "--key",
            key,
            "--task",
            self.proposal,
            "--mode",
            "worktree",
            *options,
        )
        return str(result["id"])

    @unittest.skipUnless(
        hasattr(os, "geteuid") and os.geteuid() != 0, "requires non-root POSIX uid"
    )
    def test_cutover_submit_policy_survives_clean_start_and_rejects_retries(self) -> None:
        uid = str(os.geteuid())
        other = str(os.geteuid() + 1)
        git(self.root, "config", "--local", SUBMIT_OPERATOR, other)
        request = (
            "submit",
            "--accept-local-commit",
            "--key",
            "control",
            "--task",
            "f" * 64,
            "--mode",
            "worktree",
        )
        database = self.root / ".factory/memory/workflow.sqlite3"
        with patch.object(Registry, "existing", side_effect=AssertionError("opened registry")):
            denied = self.command(*request, code=1)
        self.assertIn("restricted to the designated operator", denied["message"])
        self.assertFalse(database.exists())
        self.wake.assert_not_called()

        self.command("serve")
        factory_id = self.registry.project_id()
        self.assertIsNotNone(factory_id)
        self.command("serve")
        self.assertEqual(Registry(self.root).project_id(), factory_id)
        denied = self.command(*request, code=1)
        self.assertIn("restricted to the designated operator", denied["message"])
        self.assertEqual(self.registry.list(), [])

        git(self.root, "config", "--local", "--replace-all", SUBMIT_OPERATOR, uid)
        request = (
            "submit",
            "--accept-local-commit",
            "--key",
            "control",
            "--task",
            self.proposal,
            "--mode",
            "worktree",
        )
        first = self.command(*request)
        self.assertEqual(first["address"]["factory_id"], factory_id)
        git(self.root, "config", "--local", "--replace-all", SUBMIT_OPERATOR, other)
        self.wake.reset_mock()
        denied = self.command(*request, code=1)
        self.assertIn("restricted to the designated operator", denied["message"])
        self.wake.assert_not_called()
        self.assertEqual([run.id for run in self.registry.list()], [first["id"]])
        git(self.root, "config", "--local", "--unset-all", SUBMIT_OPERATOR)
        self.assertEqual(self.command(*request), first)
        self.assertEqual([run.id for run in self.registry.list()], [first["id"]])
        self.assertNotEqual(self.submit("after-cutover"), first["id"])

    def test_invalid_cutover_policy_fails_closed_before_registry_initialization(self) -> None:
        request = (
            "submit",
            "--accept-local-commit",
            "--key",
            "control",
            "--task",
            "f" * 64,
            "--mode",
            "worktree",
        )
        for values in (("",), ("operator",), ("0",), ("992", "992")):
            with self.subTest(values=values):
                git(self.root, "config", "--local", "--replace-all", SUBMIT_OPERATOR, values[0])
                for value in values[1:]:
                    git(self.root, "config", "--local", "--add", SUBMIT_OPERATOR, value)
                error = self.command(*request, code=1)
                self.assertIn("Invalid Control SubmitRun operator UID", error["message"])
                self.assertFalse((self.root / ".factory/memory/workflow.sqlite3").exists())
        self.wake.assert_not_called()

    def test_normal_submit_rejects_unqualified_sources_in_each_mode(self) -> None:
        for mode in ((), ("--mode", "worktree"), ("--mode", "container")):
            for task in ("Not yet qualified", "factory-pilot:sha256:" + "a" * 64):
                with self.subTest(mode=mode, task=task):
                    error = self.command(
                        "submit",
                        "--accept-local-commit",
                        "--key",
                        "draft",
                        "--task",
                        task,
                        *mode,
                        code=1,
                    )
                    self.assertIn("SOURCE_QUALIFICATION_REQUIRED", error["message"])
        self.assertFalse((self.root / ".factory/memory/workflow.sqlite3").exists())
        self.wake.assert_not_called()

    def container_config(self) -> None:
        config = self.root / CONFIG
        config.write_text(
            config.read_text().replace(
                "execution:\n",
                "execution:\n  answer_timeout: 28800\n"
                "  container: {image: example.invalid/test:fixture}\n",
            )
        )
        git(self.root, "add", CONFIG)
        git(self.root, "commit", "-m", "container configuration")

    def host_config(self, raw: str) -> None:
        git(self.root, "config", "core.excludesFile", "/dev/null")
        exclude = self.root / ".git/info/exclude"
        if ".factory/hosts.local.yaml" not in exclude.read_text():
            with exclude.open("a", encoding="utf-8") as stream:
                stream.write("\n.factory/hosts.local.yaml\n.factory/.env\n")
        (self.root / ".factory/hosts.local.yaml").write_text(raw)

    def test_pilot_answer_public_entry_is_idempotent_and_addressed(self) -> None:
        run_id = self.submit("pilot-answer")
        question = PilotQuestionView(
            id="question-one",
            text="Choose",
            purpose="choice",
            dispatch_id="a" * 32,
            epoch=1,
            delivery="open",
        )
        self.registry.change(
            run_id,
            lambda run: run.model_copy(
                update={
                    "questions": (question,),
                }
            ),
        )
        first = self.command("answer", run_id, question.id, "Continue")
        self.assertEqual(first["state"], "recorded")
        self.assertNotIn("answer", first)
        self.assertEqual(first, self.command("answer", run_id, question.id, "Continue"))
        self.command("answer", run_id, question.id, "Changed", code=1)
        self.command("answer", run_id, "other-question", "Continue", code=1)

    def test_pilot_owner_question_uses_public_answer_and_retains_idempotence(self) -> None:
        run_id = self.submit("pilot-owner-answer")
        question = Question(id="owner-one", text="Restore readiness?")
        self.registry.change(
            run_id,
            lambda run: run.model_copy(update={"question": question, "stage": "waiting"}),
        )
        status = self.command("status", run_id)
        self.assertEqual(question.id, status["question"]["id"])
        ambiguous = PilotQuestionView(
            id=question.id,
            text="Other",
            purpose="choice",
            dispatch_id="a" * 32,
            epoch=1,
            delivery="open",
        )
        self.registry.change(run_id, lambda run: run.model_copy(update={"questions": (ambiguous,)}))
        self.command("answer", run_id, question.id, "Investigate", code=1)
        self.assertIsNone(self.registry.get(run_id).answer)
        self.registry.change(run_id, lambda run: run.model_copy(update={"questions": ()}))
        first = self.command("answer", run_id, question.id, "Investigate")
        self.assertNotIn("answer", first)
        saved = self.registry.get(run_id).answer
        assert saved is not None
        self.assertEqual("Investigate", saved.text)
        self.registry.change(
            run_id, lambda run: run.model_copy(update={"question": None, "stage": "observe"})
        )
        self.command("answer", run_id, question.id, "Investigate")
        self.command("answer", run_id, question.id, "Changed", code=1)
        self.command("answer", run_id, "other-question", "Investigate", code=1)

    def test_prior_owner_answer_replays_after_new_question_and_registry_reopen(self) -> None:
        run_id = self.submit("pilot-owner-history")
        first = Question(id="owner-first", text="End?", purpose="final-failure")
        self.registry.change(
            run_id,
            lambda run: run.model_copy(update={"question": first, "stage": "waiting"}),
        )
        recorded = self.command("answer", run_id, first.id, "Proceed", "--authorize-failure")
        self.assertEqual(recorded["answer_receipt"]["state"], "recorded")
        self.assertEqual({}, self.registry.get(run_id).owner_answer_history)
        second = Question(id="owner-second", text="Restore?", purpose="choice")
        self.registry.change(
            run_id, lambda run: run.model_copy(update={"question": second, "stage": "waiting"})
        )
        self.command("answer", run_id, second.id, "Investigate")
        self.registry.change(
            run_id, lambda run: run.model_copy(update={"question": None, "stage": "observe"})
        )
        self.registry = Registry(self.root)
        before = self.registry.get(run_id)
        self.assertEqual({first.id}, set(before.owner_answer_history))
        self.assertNotIn("owner_answer_history", before.public())
        self.assertNotIn("owner_answer_history", self.command("status", run_id))
        factory_id = self.registry.project_id()
        assert factory_id is not None
        reader = CallContext(factory_id=factory_id, actions=frozenset({"read"}))
        address = RunAddress(factory_id=factory_id, run_id=run_id)
        events = Observations(self.registry).events(reader, address)
        self.wake.reset_mock()
        displaced = self.command("answer", run_id, first.id, "Proceed", "--authorize-failure")
        self.assertEqual(
            displaced["answer_receipt"]["command_id"], recorded["answer_receipt"]["command_id"]
        )
        self.assertEqual(displaced["answer_receipt"]["state"], "unknown")
        self.wake.assert_not_called()
        self.assertEqual(before, self.registry.get(run_id))
        self.command("answer", run_id, first.id, "Changed", "--authorize-failure", code=1)
        self.command("answer", run_id, first.id, "Proceed", code=1)
        self.assertEqual(before, self.registry.get(run_id))
        self.assertEqual(events, Observations(self.registry).events(reader, address))
        other = self.submit("other-owner-history")
        other_before = self.registry.get(other)
        self.command("answer", other, first.id, "Proceed", "--authorize-failure", code=1)
        self.assertEqual(other_before, self.registry.get(other))
        collision = PilotQuestionView(
            id=first.id,
            text="Worker",
            purpose="choice",
            dispatch_id="a" * 32,
            epoch=1,
            delivery="open",
        )
        self.registry.change(run_id, lambda run: run.model_copy(update={"questions": (collision,)}))
        ambiguous = self.registry.get(run_id)
        self.command("answer", run_id, first.id, "Proceed", "--authorize-failure", code=1)
        self.assertEqual(ambiguous, self.registry.get(run_id))

    def test_pending_owner_answer_replay_wakes_host_after_commit_interruption(self) -> None:
        run_id = self.submit("pilot-owner-pending")
        question = Question(id="owner-pending", text="Restore?", purpose="choice")
        self.registry.change(
            run_id,
            lambda run: run.model_copy(update={"question": question, "stage": "waiting"}),
        )
        self.wake.side_effect = OSError("fixture interruption after commit")
        self.command("answer", run_id, question.id, "Investigate", code=1)
        self.wake.side_effect = None
        self.registry = Registry(self.root)
        before = self.registry.get(run_id)
        self.assertIsNotNone(before.answer)
        factory_id = self.registry.project_id()
        assert factory_id is not None
        reader = CallContext(factory_id=factory_id, actions=frozenset({"read"}))
        address = RunAddress(factory_id=factory_id, run_id=run_id)
        events = Observations(self.registry).events(reader, address)
        self.wake.reset_mock()
        self.command("answer", run_id, question.id, "Investigate")
        self.wake.assert_called_once_with(self.root)
        self.assertEqual(before, self.registry.get(run_id))
        self.assertEqual(events, Observations(self.registry).events(reader, address))
        self.wake.reset_mock()
        self.command("answer", run_id, question.id, "Changed", code=1)
        self.wake.assert_not_called()
        self.assertEqual(before, self.registry.get(run_id))
        self.assertEqual(events, Observations(self.registry).events(reader, address))
        self.registry.change(
            run_id,
            lambda run: run.model_copy(
                update={
                    "journal_status": JournalStatus(
                        revision=1, status="active", nodes={}, answers={question.id: "Investigate"}
                    )
                }
            ),
        )
        acknowledged = self.registry.get(run_id)
        self.wake.reset_mock()
        ledger_recorded = self.command("answer", run_id, question.id, "Investigate")
        self.wake.assert_called_once_with(self.root)
        self.assertEqual(acknowledged, self.registry.get(run_id))
        self.assertEqual(ledger_recorded["answer_receipt"]["state"], "ledger_recorded")
        status = self.command("status", run_id)
        self.assertNotIn("answer", status)
        self.assertNotIn("answers", status["journal_status"])
        self.registry.change(
            run_id, lambda run: run.model_copy(update={"question": None, "stage": "observe"})
        )
        settled = self.registry.get(run_id)
        self.wake.reset_mock()
        self.command("answer", run_id, question.id, "Investigate")
        self.wake.assert_not_called()
        self.assertEqual(settled, self.registry.get(run_id))

    def test_watch_launcher_streams_progress_and_one_final_json(self) -> None:
        run_id = self.submit("watch")
        factory_id = self.registry.project_id()
        assert factory_id is not None
        reader = CallContext(factory_id=factory_id, actions=frozenset({"read"}))
        writer = CallContext(factory_id=factory_id, actions=frozenset({"publish"}))
        address = RunAddress(factory_id=factory_id, run_id=run_id)
        observations = Observations(self.registry)
        initial = observations.events(reader, address)[-1].cursor

        def stop_watch(watcher: subprocess.Popen[bytes]) -> None:
            if os.name == "posix":
                with suppress(ProcessLookupError):
                    os.killpg(watcher.pid, signal.SIGKILL)
            elif watcher.poll() is None:
                subprocess.run(
                    ["taskkill", "/PID", str(watcher.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=10,
                    check=True,
                )
            watcher.wait(timeout=10)

        def start_watch(cursor: str) -> subprocess.Popen[bytes]:
            watcher = self.enterContext(
                subprocess.Popen(
                    [*CLI, *self.args("watch", run_id, "--after", cursor)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=os.name == "posix",
                )
            )

            def cleanup() -> None:
                if watcher.poll() is None:
                    stop_watch(watcher)

            self.addCleanup(cleanup)
            return watcher

        def read_watch(watcher: subprocess.Popen[bytes], *, prefix: bool = False) -> bytes:
            assert watcher.stderr is not None
            with ThreadPoolExecutor(max_workers=1) as executor:
                chunk = (
                    executor.submit(watcher.stderr.read, 1)
                    if prefix
                    else executor.submit(watcher.stderr.readline)
                )
                try:
                    return chunk.result(timeout=CLI_TIMEOUT)
                except TimeoutError:
                    stop_watch(watcher)
                    raise

        def drain_watch(watcher: subprocess.Popen[bytes]) -> tuple[bytes, bytes]:
            try:
                return watcher.communicate(timeout=CLI_TIMEOUT)
            except subprocess.TimeoutExpired:
                stop_watch(watcher)
                raise

        def publish(source_id: str, text: str, at: float) -> RunEvent:
            update = RunUpdate(
                source_id=source_id,
                kind="question",
                data={
                    "text": text,
                    "at": at,
                    "resource_id": "fixture-resource",
                    "answer": "fixture-owner-answer",
                },
            )
            return observations.publish(writer, address, update)

        def public_fact(event: RunEvent) -> RunEvent:
            return event.model_copy(
                update={"data": {"text": event.data["text"], "at": event.data["at"]}}
            )

        first = publish("first-question", "First?", 1797169502.3516836)
        second = publish("second-question", "Second?", 1797169502.5)
        snapshot = self.registry.get(run_id)
        history_reader = start_watch(initial)
        saved_cursors = []
        for expected in (first, second):
            observed = RunEvent.model_validate_json(read_watch(history_reader))
            self.assertEqual(observed, public_fact(expected))
            saved_cursors.append(observed.cursor)
        stop_watch(history_reader)
        drain_watch(history_reader)
        self.assertEqual(self.registry.get(run_id), snapshot)

        foreign_id = self.submit("other-watch")
        foreign = RunAddress(factory_id=factory_id, run_id=foreign_id)
        foreign_cursor = observations.events(reader, foreign)[-1].cursor
        rejected = start_watch(foreign_cursor)
        stdout, stderr = drain_watch(rejected)
        self.assertEqual(rejected.returncode, 1)
        self.assertEqual(stderr, b"")
        self.assertIn("Invalid run cursor", json.loads(stdout)["error"]["message"])

        # An over-capacity last history record blocks both writers before their next read.
        tail = publish("history-tail", "x" * (2 * 1024 * 1024), 1797169502.75)
        watchers = [start_watch(cursor) for cursor in saved_cursors]
        prefixes = [read_watch(watcher, prefix=True) for watcher in watchers]
        self.assertEqual(prefixes, [b"{", b"{"])
        boundary = publish("boundary-question", "Choose?", 1797169503.3125)
        self.assertEqual(publish("boundary-question", "Choose?", 1797169503.3125), boundary)

        received: list[list[RunEvent]] = []
        expected_streams = ((second, tail, boundary), (tail, boundary))
        for watcher, prefix, expected_stream in zip(
            watchers, prefixes, expected_streams, strict=True
        ):
            first_event = RunEvent.model_validate_json(prefix + read_watch(watcher))
            self.assertEqual(first_event, public_fact(expected_stream[0]))
            events = [first_event]
            for next_event in expected_stream[1:]:
                observed = RunEvent.model_validate_json(read_watch(watcher))
                self.assertEqual(observed, public_fact(next_event))
                events.append(observed)
            received.append(events)
        self.assertEqual(self.registry.get(run_id), snapshot)
        self.registry.change(run_id, lambda run: run.model_copy(update={"finished_at": 2.0}))
        for watcher, cursor, events in zip(watchers, saved_cursors, received, strict=True):
            stdout, stderr = drain_watch(watcher)
            self.assertEqual(watcher.returncode, 0, stderr)
            events.extend(RunEvent.model_validate_json(line) for line in stderr.splitlines())
            self.assertEqual(
                [(event.source_id, event.cursor) for event in events],
                [
                    (event.source_id, event.cursor)
                    for event in observations.events(reader, address, cursor)
                ],
            )
            self.assertEqual(len({event.source_id for event in events}), len(events))
            result = json.loads(stdout)
            self.assertEqual(result, {"ok": True, "result": {"cursor": events[-1].cursor}})

    def test_pilot_worker_tool_receives_and_acknowledges_public_answer(self) -> None:
        self._pilot_worker_receives_public_answer(acknowledge=True)

    def test_pilot_worker_without_ack_leaves_dependent_waiting(self) -> None:
        self._pilot_worker_receives_public_answer(acknowledge=False)

    def test_protected_worker_ask_uses_only_its_assignment_channel(self) -> None:
        channel = self.root / "worker.sock"
        dispatch = "d" * 32
        with (
            patch.dict(
                os.environ,
                {
                    "FACTORY_PILOT_REPORT_SOCKET": str(channel),
                    "FACTORY_PILOT_NODE": "writer",
                    "FACTORY_PILOT_DISPATCH": dispatch,
                },
            ),
            patch("factory.isolated_runs.cli.ask_worker_question") as ask,
            patch("factory.isolated_runs.cli.acknowledge_worker_answer") as ack,
        ):
            ask.return_value = {"question": "q", "answer": "Continue"}
            self.command("ask", "Choose", "--node", "other", "--dispatch", dispatch, code=1)
            ask.assert_not_called()
            self.assertEqual(
                self.command("ask", "Choose", "--node", "writer", "--dispatch", dispatch),
                ask.return_value,
            )
            ask.assert_called_once_with(channel, "writer", dispatch, "Choose", final_failure=False)
            ack.return_value = {"question": "q", "delivery": "accepted"}
            self.assertEqual(
                self.command(
                    "ack-answer",
                    "q",
                    "command",
                    "--proof-file",
                    "/tmp/proof",
                    "--node",
                    "writer",
                    "--dispatch",
                    dispatch,
                ),
                ack.return_value,
            )
            ack.assert_called_once_with(channel, "writer", dispatch, "q", "command", "/tmp/proof")

    def _pilot_worker_receives_public_answer(self, *, acknowledge: bool) -> None:
        fixture = WorkflowFixture(self.addCleanup)
        if not acknowledge:
            fixture.batch()
            fixture.g["agents"]["other-author"] = {"role": "implementer", "profile": "implementer"}
            fixture.g["tasks"]["second"].update(depends_on=[], scope=["lib/second.dart"])
            fixture.g["tasks"]["integrated"]["scope"].append("lib/second.dart")
            other = next(node for node in fixture.g["nodes"] if node["id"] == "write-second")
            other.update(agent="other-author", depends_on=[], owns=["lib/second.dart"])
            (fixture.root / "lib/second.dart").write_text("before")
        checksum = "b" * 64
        state = fixture.ledger.init(fixture.g, fixture.config, pilot_bundle_sha256=checksum)
        fixture.start("write-label")
        run_id = state["run_id"]
        dispatch = fixture.ledger.read()["nodes"]["write-label"]["dispatch_id"]
        request = Request(key="pilot-live", task="fixture")
        definition = (FACTORY_ROOT / "graphs/isolated-run.yaml").read_text()
        run = Run(
            id=run_id,
            request=request,
            definition=definition,
            definition_sha256=digest(definition.encode()),
            pilot_bundle_sha256=checksum,
            config_path=CONFIG,
            mode="worktree",
            stage="queued",
            created_at=1.0,
            base=Base(commit="a" * 40, branch="main"),
        )
        self.registry.submit(request, CONFIG, lambda: run)
        directory = self.root / "control"
        directory.mkdir()
        binding = Binding(
            run_id=run_id,
            workspace=str(fixture.root),
            config_path=CONFIG,
            task="factory-pilot:sha256:" + checksum,
            mode="worktree",
            pilot_bundle_sha256=checksum,
        )
        atomic_json(directory / "start.json", binding.model_dump(mode="json"))
        env = {
            **os.environ,
            CONTROL: str(directory),
            "FACTORY_PILOT_NODE": "write-label",
            "FACTORY_PILOT_DISPATCH": dispatch,
        }
        worker = subprocess.Popen(
            [
                *CLI,
                "runs",
                "--workspace",
                str(fixture.root),
                "ask",
                "Choose",
                "--node",
                "write-label",
                "--dispatch",
                dispatch,
                "--json",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        def stop_worker() -> None:
            if worker.poll() is None:
                worker.kill()
                worker.wait()

        self.addCleanup(stop_worker)
        deadline = time.monotonic() + CLI_TIMEOUT
        while True:
            if (status := worker.poll()) is not None:
                self.fail(f"runs ask exited with status {status} before receiving an answer")
            questions = fixture.ledger.read().get("pilot_questions", {})
            if questions:
                break
            if time.monotonic() >= deadline:
                self.fail(f"runs ask did not publish a question within {CLI_TIMEOUT}s")
            # Each read reconstructs the workflow graph while the launcher starts.
            time.sleep(0.1)
        self.assertEqual(len(questions), 1)
        question = next(iter(questions.values()))
        view = PilotQuestionView(
            id=question["id"],
            text=question["text"],
            purpose="choice",
            dispatch_id=dispatch,
            epoch=question["epoch"],
            delivery="open",
        )
        self.registry.change(
            run_id, lambda current: current.model_copy(update={"questions": (view,)})
        )
        command = self.command("answer", run_id, question["id"], "Continue")
        Host(self.root).apply_pilot_answers(run, directory)
        stdout, stderr = worker.communicate(timeout=10)
        self.assertEqual(worker.returncode, 0, stdout + stderr)
        result = json.loads(stdout)["result"]
        self.assertEqual(result["command"], command["command_id"])
        self.assertEqual(result["answer"], "Continue")
        [issued] = observe(directory).questions
        self.assertEqual(issued.delivery, "unknown")
        self.assertEqual(issued.command_id, command["command_id"])
        proof = Path(result["proof_file"])
        self.addCleanup(lambda: proof.unlink(missing_ok=True))
        if not acknowledge:
            self._assert_unacknowledged_answer_waits(fixture, run, directory, question["id"])
            return
        self.assertEqual(stat.S_IMODE(proof.stat().st_mode), 0o600)
        secret = proof.read_text(encoding="utf-8")
        self.assertNotIn(secret, stdout + stderr)
        ack = subprocess.run(
            [
                *CLI,
                "runs",
                "ack-answer",
                result["question"],
                result["command"],
                "--node",
                "write-label",
                "--dispatch",
                dispatch,
                "--proof-file",
                str(proof),
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=CLI_TIMEOUT,
            check=False,
        )
        self.assertEqual(ack.returncode, 0, ack.stderr)
        self.assertNotIn(secret, ack.stdout + ack.stderr)
        self.assertEqual(json.loads(ack.stdout)["result"]["delivery"], "accepted")
        self.assertFalse(proof.exists())

        saved = fixture.ledger.read()["pilot_questions"][question["id"]]
        self.assertEqual(saved["delivery"], "accepted")
        before_publication = self.command("answer", run_id, question["id"], "Continue")
        self.assertEqual(before_publication["state"], "unknown")
        receiver = subprocess.run(
            [sys.executable, "-m", "factory.isolated_runs.receiver", "observe", str(directory)],
            cwd=fixture.root,
            env={**env, "PYTHONPATH": str(FACTORY_ROOT / "tooling")},
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        observation = Observation.model_validate_json(receiver.stdout)
        [observed] = observation.questions
        self.assertEqual(observed.delivery, "accepted")
        self.assertEqual(observed.command_id, saved["command_id"])

        missing_id = Observation.model_validate_json(
            observation.model_dump_json(exclude={"questions": {"__all__": {"command_id"}}})
        )
        wrong_id = observation.model_copy(
            update={"questions": [observed.model_copy(update={"command_id": "wrong-command"})]}
        )
        wrong_run = observation.model_copy(update={"run_id": "run-000000000000"})
        host = Host(self.root)
        for unbound in (missing_id, wrong_id, wrong_run):
            host._reconcile_pilot_answers(run, unbound)
            self.assertEqual(
                self.command("answer", run_id, question["id"], "Continue")["state"], "unknown"
            )
        self.assertFalse(
            any(fact.kind == "answer_accepted" for _, fact in saved_facts(self.registry, run_id))
        )

        for _ in range(2):
            run = host.apply_view(run, observation)
            host._reconcile_pilot_answers(run, observation)
        accepted = self.command("answer", run_id, question["id"], "Continue")
        self.assertEqual(accepted["state"], "accepted")
        self.assertEqual(accepted["command_id"], command["command_id"])
        published = [
            fact.data["command_id"]
            for _, fact in saved_facts(self.registry, run_id)
            if fact.kind == "answer_accepted"
        ]
        self.assertEqual(published, [command["command_id"]])

    def _assert_unacknowledged_answer_waits(
        self, fixture: WorkflowFixture, run: Run, directory: Path, question_id: str
    ) -> None:
        host = Host(self.root)
        observation = observe(directory)
        run = host.apply_view(run, observation)
        host._reconcile_pilot_answers(run, observation)
        first = self.command("answer", run.id, question_id, "Continue")
        self.assertEqual(first["state"], "unknown")
        # An unresolved writer owns this physical copy even with disjoint file scopes.
        with self.assertRaisesRegex(Invalid, "QUEUED_COPY"):
            fixture.start("write-second")
        self.assertEqual(first, self.command("answer", run.id, question_id, "Continue"))
        host.apply_pilot_answers(run, directory)
        host._reconcile_pilot_answers(run, observe(directory))

        state = fixture.ledger.read()
        self.assertEqual(state["pilot_questions"][question_id]["delivery"], "unknown")
        self.assertEqual(state["nodes"]["verify-label"]["attempt"], 0)
        self.assertNotIn("verify-label", fixture.ledger.next_actions()["assignment_tickets"])
        self.assertEqual(state["nodes"]["write-second"]["status"], "pending")
        self.assertEqual(state["nodes"]["write-second"]["attempt"], 0)
        self.assertEqual((fixture.root / "lib/second.dart").read_text(), "before")
        tracked = {
            ("write-label", "finished"),
            ("verify-label", "reserved"),
            ("write-second", "reserved"),
            ("write-second", "finished"),
        }
        effects = [
            (event["event"], event.get("dispatch_id"))
            for event in state["events"]
            if (event.get("node"), event["event"]) in tracked
        ]
        self.assertEqual(effects, [])
        answer_kinds = {"answer_command_recorded", "answer_ledger_recorded", "answer_accepted"}
        answer_facts = [
            (fact.kind, fact.data["command_id"])
            for _, fact in saved_facts(self.registry, run.id)
            if fact.kind in answer_kinds
        ]
        command_id = first["command_id"]
        self.assertEqual(
            answer_facts,
            [("answer_command_recorded", command_id), ("answer_ledger_recorded", command_id)],
        )
        delivery_requests = [
            event.get("request_id")
            for event in state["events"]
            if event["event"] == "pilot_answer_delivery_requested"
        ]
        self.assertEqual(delivery_requests, [command_id])

    def test_list_limit_returns_registration_order_prefix_in_both_modes(self) -> None:
        def listing(*options: str, json_mode: bool) -> list[dict[str, Any]]:
            output = io.StringIO()
            args = ["runs", "--workspace", str(self.root), "list", *options]
            if json_mode:
                args.append("--json")
            with redirect_stdout(output):
                self.assertEqual(main(args), 0)
            payload = json.loads(output.getvalue())
            self.assertEqual(set(payload), {"ok", "result"})
            self.assertTrue(payload["ok"])
            result = payload["result"]
            assert isinstance(result, list)
            return result

        for mode in (False, True):
            self.assertEqual(listing("--limit", "2", json_mode=mode), [])
        ids = [self.submit(key) for key in ("first", "second", "third")]
        for mode in (False, True):
            full = listing(json_mode=mode)
            self.assertEqual([row["id"] for row in full], ids)
            for limit in (1, 2, 3, 4):
                with self.subTest(json_mode=mode, limit=limit):
                    self.assertEqual(listing("--limit", str(limit), json_mode=mode), full[:limit])

    def test_watch_refuses_a_linked_worktree_as_controlling_checkout(self) -> None:
        run_id = self.submit("addressed")
        branch = self.root.parent / "linked"
        git(self.root, "worktree", "add", "-b", "linked", str(branch))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                main(["runs", "--workspace", str(branch), "watch", run_id, "--json"]), 1
            )
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["error"]["message"], "Use the controlling checkout")

    def test_list_limit_maintenance_counts_runs_outside_prefix(self) -> None:
        self.container_config()
        self.host_config(
            "hosts:\n  rack:\n    provider: opensandbox\n"
            "    endpoint: https://rack.example.invalid\n    api_key_env: FIXTURE_KEY\n"
        )
        ids = [
            str(
                self.command(
                    "submit",
                    "--accept-local-commit",
                    "--key",
                    key,
                    "--task",
                    self.proposal,
                    "--mode",
                    "container",
                    "--host",
                    "rack",
                )["id"]
            )
            for key in ("first", "second")
        ]
        self.registry.change(ids[1], lambda run: run.model_copy(update={"reserved": True}))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(self.args("list", "--limit", "1")), 0)
        rows = json.loads(output.getvalue())["result"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], ids[0])
        self.assertEqual(rows[0]["maintenance"]["reserved_runs"], 1)

    def test_list_limit_help_and_example(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(self.args("list", "--limit", "2")), 0)
        self.assertEqual(json.loads(output.getvalue())["result"], [])

    def test_remote_submit_pins_private_target_and_reconciles_original_arguments(self) -> None:
        self.container_config()
        host = (
            "hosts:\n  rack:\n    provider: opensandbox\n"
            "    endpoint: https://RACK.example.invalid:443/\n    api_key_env: FIXTURE_KEY\n"
            "    egress_targets: [Models.example.invalid]\n"
            "  other: {provider: opensandbox, endpoint: null}\n"
        )
        self.host_config(host)
        args = (
            "submit",
            "--accept-local-commit",
            "--key",
            "remote-test",
            "--task",
            self.proposal,
            "--mode",
            "container",
        )
        answer = self.command(*args, "--host", "rack")
        run = self.registry.get(str(answer["id"]))
        assert run.target is not None
        self.assertEqual(run.target.origin, "https://rack.example.invalid")
        self.assertEqual(run.target.egress_targets, ("models.example.invalid",))
        self.assertEqual(answer["request"]["host"], "rack")
        self.assertEqual(answer["answer_timeout"], 28800)
        self.assertNotIn("target", answer)
        self.assertNotIn("FIXTURE_KEY", json.dumps(answer))
        self.assertNotIn(
            "example.invalid", json.dumps(answer).replace("example.invalid/test:fixture", "")
        )
        (self.root / ".factory/.env").write_text("FIXTURE_KEY=from-file\n")
        with use_environment({"FIXTURE_KEY": "from-process"}):
            first = connection_material(self.root, run.target)
            self.assertEqual(first.api_key, "from-process")
        with use_environment({}):
            second = connection_material(self.root, run.target)
            self.assertEqual(second.api_key, "from-file")
        self.assertNotEqual(first.generation, second.generation)
        with use_environment({"FIXTURE_KEY": ""}), self.assertRaisesRegex(ValueError, "API key"):
            connection_material(self.root, run.target)
        self.host_config(
            host.replace("RACK.example.invalid", "new.example.invalid").replace(
                "Models.example.invalid", "replacement.example.invalid"
            )
        )
        git(self.root, "commit", "--allow-empty", "-m", "move base")
        self.assertEqual(self.command(*args, "--host", "rack"), answer)
        error = self.command(*args, "--host", "other", code=1)
        self.assertIn("different inputs", error["message"])
        self.assertIn("different inputs", self.command(*args, code=1)["message"])
        self.assertEqual(self.registry.list(), [run])

    def test_remote_submit_rejects_missing_and_nonpositive_or_noninteger_timeout(self) -> None:
        self.container_config()
        self.host_config(
            "hosts:\n  rack:\n    provider: opensandbox\n"
            "    endpoint: https://rack.example.invalid\n    api_key_env: FIXTURE_KEY\n"
        )
        args = (
            "submit",
            "--accept-local-commit",
            "--key",
            "timeout",
            "--task",
            self.proposal,
            "--mode",
            "container",
        )
        path = self.root / CONFIG
        initial = path.read_text()
        setting = "  answer_timeout: 28800\n"
        for value, expected in (
            ("", "Set execution.answer_timeout for OpenSandbox"),
            ('  answer_timeout: "10"\n', "answer_timeout"),
        ):
            with self.subTest(value=value):
                path.write_text(initial.replace(setting, value))
                git(self.root, "add", CONFIG)
                git(self.root, "commit", "-m", "timeout fixture")
                error = self.command(*args, "--host", "rack", code=1)
                self.assertIn(expected, error["message"])
                self.assertEqual(self.registry.list(), [])
                self.wake.assert_not_called()

    def test_remote_submit_rejects_egress_rules_outside_the_trusted_host_contract(self) -> None:
        self.container_config()
        args = (
            "submit",
            "--accept-local-commit",
            "--key",
            "remote-test",
            "--task",
            self.proposal,
            "--mode",
            "container",
        )
        for value, expected in (
            (
                "*.example.invalid",
                "Sandbox egress targets must be unique fully qualified DNS names",
            ),
            (
                "other.example.invalid",
                "Sandbox egress cannot include an OpenSandbox management host",
            ),
        ):
            with self.subTest(value=value):
                self.host_config(
                    "hosts:\n  rack:\n    provider: opensandbox\n"
                    "    endpoint: https://rack.example.invalid\n    api_key_env: FIXTURE_KEY\n"
                    f"    egress_targets: ['{value}']\n"
                    "  other: {provider: opensandbox, endpoint: https://other.example.invalid, "
                    "api_key_env: OTHER_KEY}\n"
                )
                problem = self.command(*args, "--host", "rack", code=1)
                self.assertEqual(expected, problem["message"])
                self.assertNotIn("example.invalid", problem["message"])
                self.assertEqual(self.registry.list(), [])
                self.wake.assert_not_called()

    def test_rejected_remote_submit_creates_no_requests_or_reservations(self) -> None:
        self.container_config()
        args = ("submit", "--accept-local-commit", "--key", "remote-test", "--task", self.proposal)
        self.host_config(
            "hosts:\n  k8s: {provider: kubernetes-sandbox, ca_file: '/untrusted.pem'}\n"
            "  incomplete: {provider: opensandbox, endpoint: null}\n"
            "  origin: {provider: opensandbox, endpoint: 'https://x.example.invalid:443/'}\n"
            "  duplicate: {provider: opensandbox, endpoint: 'https://X.example.invalid', "
            "api_key_env: CREDENTIAL}\n"
        )
        for name, mode, expected in (
            ("k8s", "container", "not supported"),
            ("absent", "container", "Unknown sandbox host"),
            ("incomplete", "container", "Invalid selected"),
            ("duplicate", "container", "unique normalized origin"),
            ("k8s", "worktree", "requires container"),
        ):
            with self.subTest(name=name, mode=mode):
                problem = self.command(*args, "--mode", mode, "--host", name, code=1)
                self.assertIn(expected, problem["message"])
                self.assertNotIn("untrusted.pem", problem["message"])
        self.assertEqual(self.registry.list(), [])
        self.wake.assert_not_called()

    def test_host_graph_rejects_missing_duplicate_and_unusable_outcomes_before_submit(self) -> None:
        self.container_config()
        self.host_config(
            "hosts:\n  rack: {provider: opensandbox, endpoint: https://rack.example.invalid, "
            "api_key_env: FIXTURE_KEY}\n"
        )
        path = self.root / ".factory/graphs/isolated-run.yaml"
        base = path.read_text()
        route = "      - {outcome: opensandbox, target: cleanup}\n"
        for replacement, expected in (
            ("", "missing outcomes"),
            (route + route, "duplicate outcome opensandbox"),
            (route.replace("}", ", requires: [docker]}"), "outcome opensandbox cannot match"),
            (route.replace("cleanup", "finalize"), "wrong target for outcome opensandbox"),
        ):
            with self.subTest(expected=expected):
                path.write_text(base.replace(route, replacement))
                git(self.root, "add", str(path))
                git(self.root, "commit", "-m", "graph fixture")
                error = self.command(
                    "submit",
                    "--accept-local-commit",
                    "--key",
                    "graph",
                    "--task",
                    self.proposal,
                    "--mode",
                    "container",
                    "--host",
                    "rack",
                    code=1,
                )
                self.assertIn(expected, error["message"])
        self.assertEqual(self.registry.list(), [])
        self.wake.assert_not_called()

    def test_same_key_requires_same_config_even_when_head_changes(self) -> None:
        request = (
            "submit",
            "--accept-local-commit",
            "--key",
            "same",
            "--task",
            self.proposal,
            "--mode",
            "worktree",
        )
        original = self.command(*request)
        git(self.root, "commit", "--allow-empty", "-m", "move HEAD")
        self.assertEqual(self.command(*request, config=str(self.root / CONFIG)), original)
        error = self.command(*request, config=ALTERNATE, code=1)
        self.assertIn("different inputs", error["message"])
        self.assertEqual([run.id for run in self.registry.list()], [original["id"]])
        self.assertEqual(self.wake.call_count, 2)
        self.assertFalse((self.root.parent / f"project-factory-{original['id']}").exists())

    def test_concurrent_same_key_for_different_configs_registers_once(self) -> None:
        proposal = self.proposal
        checked = Barrier(2, timeout=10)
        existing: Callable[..., Run | None] = Registry.existing

        def overlap(registry: Registry, request: Request, *config: str) -> Run | None:
            prior = existing(registry, request, *config)
            checked.wait()
            return prior

        def submit(config: str) -> int:
            return main(
                self.args(
                    "submit",
                    "--accept-local-commit",
                    "--key",
                    "same",
                    "--task",
                    proposal,
                    "--mode",
                    "worktree",
                    config=config,
                )
            )

        with (
            patch.object(Registry, "existing", autospec=True, side_effect=overlap),
            patch("factory.isolated_runs.cli.emit_json"),
            patch("factory.cli.emit_error") as error,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            codes = sorted(pool.map(submit, (CONFIG, ALTERNATE)))
        self.assertEqual(codes, [0, 1], error.call_args_list)
        self.assertIn("different inputs", str(error.call_args))
        self.assertEqual(len(self.registry.list()), 1)
        self.wake.assert_called_once()
        self.assertFalse(list(self.root.parent.glob("project-factory-*")))

    def finish(self, run_id: str, *, retry_report: bool = False) -> str:
        """Complete the run with a fixture Ledger and submit it to Control."""
        self.registry.admit(
            lambda _: 1,
            verify_predecessor=lambda candidate: verify_predecessor(self.root, candidate),
        )
        run = self.registry.get(run_id)
        self.assertTrue(run.reserved)
        assert run.base is not None
        fixture = WorkflowFixture(self.addCleanup)
        (fixture.root / "AGENTS.md").unlink()
        output = fixture.root / "lib/example.dart"
        output.unlink()
        git(fixture.root, "init")
        git(fixture.root, "fetch", "--no-tags", str(self.root), run.base.commit)
        git(fixture.root, "switch", "--detach", "FETCH_HEAD")
        with (fixture.root / ".git/info/exclude").open("a", encoding="utf-8") as stream:
            stream.write("\n/.factory/\n/AGENTS.md\n/fixture-project.yaml\n/lib/\n")
        with output.open("a", encoding="utf-8") as stream:
            stream.write(f"// Accepted fixture run {run_id}\n")
        git(fixture.root, "add", "-f", "lib/example.dart")
        git(
            fixture.root,
            "-c",
            "user.name=Run fixture",
            "-c",
            "user.email=run@example.invalid",
            "commit",
            "-m",
            "accepted",
        )
        accepted = git(fixture.root, "rev-parse", "HEAD")
        result = Result(outcome="completed", reason="fixture", accepted_sha=accepted)
        self.accept_fixture(run_id, fixture, result, retry_report=retry_report)
        return accepted

    def accept_fixture(
        self, run_id: str, fixture: WorkflowFixture, result: Result, *, retry_report: bool = False
    ) -> ResultReceipt:
        cancelled = result.outcome == "cancelled"
        run = self.registry.change(
            run_id,
            lambda record: record.model_copy(
                update={
                    "stage": "archive",
                    "result": result,
                    "prepared_at": 1.0,
                    "started_at": 2.0 if cancelled else record.started_at,
                    "journal": DATABASE,
                    "resource_id": str(fixture.root),
                }
            ),
        )
        environment = Environment(self.root, run)
        environment.directory.mkdir(mode=0o700, parents=True)
        atomic_json(
            environment.directory / "start.json",
            Binding(
                run_id=run_id,
                workspace=str(fixture.root),
                config_path=fixture.config["_path"],
                task="fixture",
                mode="worktree",
                source_branch=run.source_branch,
                profile_id=run.profile_id,
                collection=run.collection,
            ).model_dump(mode="json"),
        )
        with (
            use_environment({**settings(), CONTROL: str(environment.directory)}),
            patch("factory.runtime.workflow.request_worker"),
        ):
            fixture.init()
            if retry_report:
                node = "write-label"
                fixture.start(node)
                fixture.ledger.finish(node, fixture.report(node, "FAIL", evidence="retry fixture"))
                fixture.ledger.retry(node, "tests", "correct the fixture", "author stopped")
            if not cancelled:
                fixture.complete()
            lifecycle_graph.archive(
                fixture.ledger,
                "cancelled" if cancelled else "completed",
                result.reason,
                None,
                accepted_sha=result.accepted_sha,
            )

        async def captured(
            resource: Resource, request: CollectRequest, _deadline: float, _operation: object
        ) -> CollectReceipt:
            self.assertEqual(fixture.root, resource)
            self.assertEqual(result, request.result)
            return receiver_transfer.collect(environment.directory, request)

        def stopped_view(_: Resource, *, terminal: bool = False) -> ObservationView:
            view = observe_view(environment.directory, terminal=terminal)
            return view.model_copy(update={"process": "exited"}) if cancelled else view

        with (
            patch.object(environment, "observe", side_effect=stopped_view),
            patch.object(environment, "_collect_receipt", side_effect=captured) as receiver,
        ):
            asyncio.run(prepare_closure(self.root, run, environment, fixture.root))
            with open_verified_closure(self.root, run) as prepared:
                receipt = accept_result(self.root, run, prepared, environment, fixture.root)
        first_request = receiver.await_args_list[0].args[1]
        self.assertEqual(
            (run_id, "closure"), (first_request.source.address.run_id, first_request.purpose)
        )
        self.assertEqual(receipt.result, result)
        self.assertEqual(ready_result(self.root, run_id), receipt)
        self.registry.finalize(run_id)
        return receipt

    def submit_develop_parent(self) -> str:
        git(self.root, "switch", "-c", "develop")
        git(self.root, "commit", "--allow-empty", "-m", "develop only")
        parent = self.submit("develop-parent")
        git(self.root, "switch", "main")
        return parent

    def observe_prs(self) -> list[tuple[str, str, str]]:
        """Use local Git for pushes and an in-memory GitHub CLI for PR receipts."""
        remote = self.root.parent / "remote.git"
        git(self.root, "init", "--bare", str(remote))
        git(self.root, "remote", "add", "origin", str(remote))
        branches = git(
            self.root, "for-each-ref", "--format=%(refname:short)", "refs/heads"
        ).splitlines()
        git(self.root, "push", "origin", *branches)
        records: list[tuple[str, str, str]] = []

        def gh(_root: Path, action: str, *args: str) -> subprocess.CompletedProcess[str]:
            head = args[args.index("--head") + 1]
            if action == "create":
                base = args[args.index("--base") + 1]
                sha = git(remote, "rev-parse", f"refs/heads/{head}")
                records.append((head, base, sha))
                return subprocess.CompletedProcess([], 0, PR_URL, "")
            receipts = [
                {
                    "url": PR_URL,
                    "baseRefName": base,
                    "headRefName": ref,
                    "headRefOid": sha,
                    "isCrossRepository": False,
                }
                for ref, base, sha in records
                if ref == head
            ]
            return subprocess.CompletedProcess([], 0, json.dumps(receipts), "")

        self.enterContext(
            patch(
                "factory.isolated_runs.delivery._github_repository",
                return_value="github.example/owner/project",
            )
        )
        self.enterContext(patch("factory.isolated_runs.delivery._gh", side_effect=gh))
        return records

    def assert_explicit_delivery(
        self, child: str, accepted: str, records: list[tuple[str, str, str]]
    ) -> None:
        first = self.command("pr", child, "--base", "develop")
        self.assertEqual(first["accepted_sha"], accepted)
        self.assertEqual(first["delivery"], PR_URL)
        self.assertEqual(self.command("pr", child, "--base", "develop"), first)
        self.assertEqual(records, [(f"factory/isolated/{child}", "develop", accepted)])

    def test_cross_branch_dependency_blocks_requested_pr_until_owner_selects_base(self) -> None:
        parent = self.submit_develop_parent()
        self.finish(parent)
        records = self.observe_prs()
        child = self.submit("cross-branch", "--after", parent, "--pr")
        accepted = self.finish(child)
        with patch("factory.isolated_runs.host.time.sleep"):
            self.command("serve")
        self.assertEqual(records, [])
        error = self.command("status", child)["delivery_error"]
        self.assertIn("--base", error or "")
        self.assertEqual(git(self.root, "ls-remote", "origin", "refs/heads/factory/*"), "")
        self.assert_explicit_delivery(child, accepted, records)
        status = self.command("status", child)
        self.assertTrue(status["requested_delivery_done"])
        self.assertIsNone(status["delivery_error"])
        self.assertFalse(self.registry.pending_publication())

    def test_retargeted_dependency_blocks_manual_pr_before_any_push(self) -> None:
        develop = self.submit_develop_parent()
        self.finish(develop)
        same_branch = self.submit("main-parent")
        child = self.submit("retargeted", "--after", same_branch)
        self.command("after", child, develop)
        self.registry.stop(same_branch, "No longer a dependency")
        accepted = self.finish(child)
        records = self.observe_prs()
        error = self.command("pr", child, code=1)
        self.assertIn("--base", error["message"])
        self.assertEqual(records, [])
        self.assertEqual(git(self.root, "ls-remote", "origin", "refs/heads/factory/*"), "")
        self.assert_explicit_delivery(child, accepted, records)

    def test_independent_run_uses_the_recorded_branch(self) -> None:
        git(self.root, "switch", "-c", "develop")
        isolated = self.submit("independent")
        accepted = self.finish(isolated)
        git(self.root, "switch", "main")
        records = self.observe_prs()
        published = self.command("pr", isolated)
        self.assertEqual(published["accepted_sha"], accepted)
        self.assertEqual(records, [(f"factory/isolated/{isolated}", "develop", accepted)])

    def test_deeper_cross_branch_dependency_requires_explicit_base_at_submission(self) -> None:
        develop = self.submit_develop_parent()
        self.finish(develop)
        main = self.submit("middle", "--after", develop)
        self.finish(main)
        records = self.observe_prs()
        child = self.submit("last", "--after", main, "--pr", "--base", "develop")
        accepted = self.finish(child)
        run = self.registry.get(child)
        with patch(
            "factory.database.sqlite.isolated_run_registry.database", wraps=database
        ) as open_database:
            self.assertIsNone(self.registry.inferred_pr_base(run))
            open_database.assert_called_once_with(self.root, control=True)
        missing = "run-000000000000"
        with self.assertRaisesRegex(Invalid, f"^Unknown isolated run: {missing}$"):
            self.registry.inferred_pr_base(run.model_copy(update={"predecessor": missing}))
        self.assertIn("--base", self.command("pr", child, code=1)["message"])
        self.assertEqual(records, [])
        with (
            patch("factory.isolated_runs.host.time.sleep"),
            patch.object(
                Registry, "inferred_pr_base", autospec=True, side_effect=Registry.inferred_pr_base
            ) as infer,
        ):
            self.command("serve")
            self.assertEqual(records, [(f"factory/isolated/{child}", "develop", accepted)])
            status = self.command("status", child)
            self.assertEqual(status["deliveries"], {"pr:origin:develop": PR_URL})
            self.assertTrue(status["requested_delivery_done"])
            self.assert_explicit_delivery(child, accepted, records)
            infer.assert_not_called()

    def test_retarget_to_same_branch_allows_automatic_pr(self) -> None:
        develop = self.submit_develop_parent()
        main = self.submit("main-parent")
        records = self.observe_prs()
        child = self.submit("retargeted", "--after", develop, "--pr")
        self.command("after", child, main)
        self.registry.stop(develop, "No longer a dependency")
        self.finish(main)
        accepted = self.finish(child)
        with patch("factory.isolated_runs.host.time.sleep"):
            self.command("serve")
        self.assertEqual(records, [(f"factory/isolated/{child}", "main", accepted)])
        self.assertTrue(self.command("status", child)["requested_delivery_done"])

    def test_pr_recipient_is_pinned_before_publish_despite_origin_and_pushurl_changes(self) -> None:
        original = "https://github.example/team/original.git"
        changed = "https://github.example/team/changed.git"
        git(self.root, "remote", "add", "origin", original)
        run_id = self.submit("recipient", "--pr")
        self.finish(run_id)
        with patch("factory.isolated_runs.publication.deliver_pr") as publish:
            git(self.root, "remote", "set-url", "origin", changed)
            self.assertIn("original GitHub remote", self.command("pr", run_id, code=1)["message"])
            git(self.root, "remote", "set-url", "origin", original)
            git(self.root, "remote", "set-url", "--push", "origin", changed)
            self.assertIn("different repositories", self.command("pr", run_id, code=1)["message"])
            publish.assert_not_called()
        self.assertNotIn("pr_recipient", self.command("status", run_id))

    def test_usage_reads_wait_evidence_from_verified_terminal_archive(self) -> None:
        run_id = self.submit("usage-archive")
        self.registry.change(
            run_id,
            lambda current: current.model_copy(
                update={
                    "waits": (WaitSpan(reason="dependency", began_at=10.0, ended_at=12.0),),
                    "provider_waits": {"dispatch": (WaitSpan(reason="provider", began_at=14.0),)},
                }
            ),
        )
        self.finish(run_id)
        self.assertEqual(self.command("verify", run_id)["registry_match"], "matched")
        result = self.command("usage", run_id)
        self.assertEqual(result["outcomes"], {run_id: "completed"})
        self.assertIsNone(result["token_usage"]["tokens"])
        self.assertEqual(
            result["waits"],
            {
                run_id: {
                    "run": {"dependency": {"measured_seconds": 2.0, "incomplete": 0}},
                    "workers": {
                        "dispatch": {"provider": {"measured_seconds": None, "incomplete": 1}}
                    },
                },
            },
        )
        self.assertEqual(self.command("usage", run_id), result)

    def test_bound_reports_and_artifacts_require_exact_originals(self) -> None:
        run_id = self.submit("exact-reports")
        pending = self.subprocess_json("status", run_id)
        self.assertEqual(pending["intake"], "pending")
        self.assertNotIn("result_id", pending)
        self.assertEqual(pending["project_id"], self.registry.get(run_id).profile_id)
        self.subprocess_json("verify", run_id, code=1)
        self.subprocess_json("artifacts", run_id, code=1)
        self.finish(run_id, retry_report=True)
        status = self.subprocess_json("status", run_id)
        self.assertEqual(status["intake"], "accepted")
        run = self.registry.get(run_id)
        self.assertIsNotNone(run.terminal_input_id)
        payloads = terminal_payloads_for_release(self.root, run)
        self.assertGreater(len(payloads), 1)
        self.assertEqual(payloads[-1].path.parent.name, "journal")
        self.assertTrue(all(item.path.is_file() for item in payloads))

        rows = self.subprocess_json("artifacts", run_id)
        reports = [
            row for row in rows if row["kind"] == "report" and row["node_id"] == "write-label"
        ]
        by_outcome = {}
        for row in reports:
            report = self.subprocess_json("report", run_id, row["node_id"], row["dispatch_id"])
            self.assertEqual({key: report[key] for key in row}, row)
            self.assertEqual(report["report"]["dispatch_id"], row["dispatch_id"])
            self.assertEqual(report["assignment"]["node"]["id"], row["node_id"])
            by_outcome[report["report"]["outcome"]] = report
        self.assertEqual(set(by_outcome), {"FAIL", "PASS"})
        self.assertEqual(by_outcome["FAIL"]["report"]["evidence"], "retry fixture")
        kept = by_outcome["PASS"]
        self.subprocess_json("report", run_id, "verify-label", kept["dispatch_id"], code=1)
        self.subprocess_json("report", run_id, "write-label", "f" * 32, code=1)
        self.subprocess_json("artifacts", "run-000000000000", code=1)
        unbound = self.root.parent / "unbound"
        unbound.mkdir()
        git(unbound, "init", "-b", "main")
        self.subprocess_json("artifacts", run_id, cwd=unbound, code=1)
        self.assertFalse((unbound / ".factory/memory/workflow.sqlite3").exists())

        path = kept["path"]
        output = self.root.parent / "evidence-copy"
        self.subprocess_json("export-artifact", run_id, "./" + path, str(output), code=1)
        self.subprocess_json("export-artifact", run_id, "../../secret", str(output), code=1)
        self.subprocess_json("export-artifact", run_id, path + ".missing", str(output), code=1)
        self.assertFalse(output.exists())
        self.subprocess_json("export-artifact", run_id, path, str(output))
        data = output.read_bytes()
        self.assertEqual((len(data), digest(data)), (kept["bytes"], kept["sha256"]))
        self.subprocess_json("export-artifact", run_id, path, str(output), code=1)
        self.assertEqual(output.read_bytes(), data)

        with database(self.root) as db:
            db.execute(
                "UPDATE artifact_blobs SET body=? WHERE sha256=?",
                (bytes([data[0] ^ 1]) + data[1:], kept["sha256"]),
            )
        self.subprocess_json("report", run_id, "write-label", kept["dispatch_id"], code=1)
        self.subprocess_json("verify", run_id, code=1)
        refused = self.root.parent / "refused"
        self.subprocess_json("export-artifact", run_id, path, str(refused), code=1)
        self.assertFalse(refused.exists())

    def test_loss_verification_preserves_gaps_without_opening_a_private_prefix(self) -> None:
        run_id = self.submit("lost")
        self.registry.admit(lambda _: 1)
        run = self.registry.change(
            run_id,
            lambda current: current.model_copy(
                update={
                    "stage": "archive",
                    "result": Result(outcome="cancelled", reason="fixture resource loss"),
                    "lost_resource": True,
                }
            ),
        )
        receipt = accept_result(self.root, run, None, None, None)
        bound = self.command("verify", run_id)
        self.assertEqual(bound["registry_match"], "matched")
        self.assertEqual(bound["coverage"], "lost")
        self.assertEqual(bound["integrity"], "valid")
        self.assertEqual(bound["checks"], [])
        self.assertEqual([gap["kind"] for gap in bound["missing"]], ["journal", "git", "events"])
        self.command("artifacts", run_id, code=1)
        exported = self.root.parent / "loss"
        listing = self.command("export", run_id, "--output", str(exported))
        detached = self.command("verify", run_id, "--archive", str(exported))
        for view in (listing, detached):
            self.assertEqual(view["result_id"], receipt.result_id)
            self.assertEqual(view["coverage"], "lost")
            self.assertEqual(view["missing"], bound["missing"])
            self.assertEqual(view["members"], [])
        self.assertEqual(detached["registry_match"], "not_checked")

    def test_verify_archive_is_read_only_and_uses_one_verified_snapshot(self) -> None:
        run_id = self.submit("verified")
        self.registry.admit(lambda _: 1)
        path = worktree.create(self.root, self.registry.get(run_id))
        self.addCleanup(git, self.root, "worktree", "remove", "--force", str(path))
        (path / "lib").mkdir()
        (path / "lib/example.dart").write_text("unverified preparation output")
        result = Result(outcome="cancelled", reason="fixture")
        run = self.registry.change(
            run_id,
            lambda current: current.model_copy(
                update={
                    "stage": "archive",
                    "result": result,
                    "prepared_at": 1.0,
                    "resource_id": str(path),
                }
            ),
        )
        environment = Environment(self.root, run)
        receipt = accept_result(self.root, run, None, environment, path)
        self.assertEqual(accept_result(self.root, run, None, None, None), receipt)
        self.assertEqual(receipt.git.kind, "recovery")
        assert receipt.git.kind == "recovery"
        self.assertEqual(receipt.git.tree, git(self.root, "rev-parse", "HEAD^{tree}"))
        self.assertEqual(git(self.root, "ls-tree", receipt.git.head, "--", "lib/example.dart"), "")
        self.registry.finalize(run_id)
        db = self.root / ".factory/memory/workflow.sqlite3"
        before = db.read_bytes()
        refs = git(self.root, "for-each-ref")
        bound = self.command("verify", run_id)
        self.assertEqual(bound["registry_match"], "matched")
        self.assertEqual(bound["coverage"], "before_start")
        self.assertEqual(bound["outcome"], "cancelled")
        self.assertEqual(bound["missing"], [gap.model_dump(mode="json") for gap in receipt.missing])
        directory = self.root.parent / "export"
        exported = self.subprocess_json("export", run_id, "--output", str(directory))
        self.assertEqual(exported["result_id"], receipt.result_id)
        self.assertEqual(exported["coverage"], "before_start")
        self.assertEqual(exported["output"], str(directory))
        self.assertEqual([member["name"] for member in exported["members"]], ["result.bundle"])
        self.subprocess_json("export", run_id, "--output", str(directory), code=1)
        detached = self.root.parent / "detached"
        detached.mkdir()
        copy = detached / "result"
        shutil.copytree(directory, copy)
        with patch("factory.isolated_runs.cli.control_root") as control:
            self.command("verify", run_id, "--archive", str(copy))
            control.assert_not_called()
        offline = self.subprocess_json("verify", run_id, "--archive", str(copy), cwd=detached)
        self.assertEqual(offline["registry_match"], "not_checked")
        self.assertEqual(offline["integrity"], "valid")
        self.assertEqual(offline["result_id"], bound["result_id"])
        self.assertEqual(sorted(path.name for path in detached.iterdir()), ["result"])
        self.subprocess_json("branch", run_id, "untrusted", cwd=detached, code=1)
        self.assertEqual(db.read_bytes(), before)
        self.assertEqual(git(self.root, "for-each-ref"), refs)
        path = copy / "manifest.json"
        manifest = json.loads(path.read_bytes())
        self.assertEqual(manifest["format"], 1)
        for version in (2, 3, 99):
            with self.subTest(version=version):
                atomic_json(path, {**manifest, "format": version})
                self.assertIn("portable", self.raw_verify(run_id, copy)["message"].lower())
        atomic_json(path, manifest)
        backup = detached / "different.json"
        path.rename(backup)
        if getattr(os, "mkfifo", None) is not None:
            os.mkfifo(path)
            self.assertEqual(self.raw_verify(run_id, copy)["code"], "invalid_operation")
            path.unlink()
        os.link(backup, path)
        self.assertEqual(self.raw_verify(run_id, copy)["code"], "invalid_operation")

    def test_verified_dirty_archive_can_be_committed_as_new_remote_base(self) -> None:
        self.container_config()
        self.host_config(
            "hosts:\n  rack:\n    provider: opensandbox\n"
            "    endpoint: https://rack.example.invalid\n    api_key_env: FIXTURE_KEY\n"
        )
        self.fixture.g["tasks"]["label"]["scope"].append("recovered.txt")
        author = next(node for node in self.fixture.g["nodes"] if node["id"] == "write-label")
        author["owns"].append("recovered.txt")
        run_id = self.submit("expired")
        self.registry.admit(lambda _: 1)
        path = worktree.create(self.root, self.registry.get(run_id))
        self.addCleanup(git, self.root, "worktree", "remove", "--force", str(path))
        (path / "recovered.txt").write_text("uncommitted after the question\n")
        (path / "excluded.txt").write_text("outside the archived task scope\n")
        fixture = self.fixture
        fixture.root = path
        fixture.ledger = Ledger(path)
        receipt = self.accept_fixture(
            run_id,
            fixture,
            Result(outcome="cancelled", reason="fixture question expiry"),
        )
        self.assertEqual(receipt.git.kind, "recovery")
        self.assertEqual(receipt.evidence.kind, "journal")
        self.assertEqual(self.command("verify", run_id)["registry_match"], "matched")
        directory = self.root.parent / "export"
        self.command("export", run_id, "--output", str(directory))
        manifest = json.loads((directory / "manifest.json").read_bytes())["receipt"]
        self.assertIsNone(manifest["result"]["accepted_sha"])
        retained = manifest["git"]
        self.assertEqual(git(self.root, "status", "--porcelain"), "")
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), retained["base"])
        git(self.root, "fetch", str(directory / "result.bundle"), "refs/factory/archive/result")
        self.assertEqual(git(self.root, "rev-parse", "FETCH_HEAD"), retained["head"])
        self.assertEqual(git(self.root, "ls-tree", retained["head"], "--", "excluded.txt"), "")
        git(self.root, "read-tree", "--reset", "-u", retained["head"])
        self.assertEqual(git(self.root, "write-tree"), retained["tree"])
        git(self.root, "commit", "-m", "Pin the verified recovered work")
        recovered = git(self.root, "rev-parse", "HEAD")
        result = self.command(
            "submit",
            "--accept-local-commit",
            "--key",
            "continuation",
            "--task",
            self.proposal,
            "--mode",
            "container",
            "--host",
            "rack",
        )
        self.assertNotEqual(result["id"], run_id)
        self.assertEqual(result["base"]["commit"], recovered)
        self.assertEqual(git(self.root, "rev-parse", f"{recovered}^{{tree}}"), retained["tree"])
        self.assertEqual(
            git(self.root, "show", f"{recovered}:recovered.txt"),
            "uncommitted after the question",
        )

    def raw_verify(self, run_id: str, directory: Path) -> dict[str, Any]:
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(self.args("verify", run_id, "--archive", str(directory)))
        self.assertEqual(code, 1)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["ok"])
        result = payload["error"]
        assert isinstance(result, dict)
        return result

    def test_queued_live_status_is_read_only_and_does_not_initialize_receiver(self) -> None:
        run_id = self.submit("queued")
        directory = run_directory(self.root, run_id)
        database = self.root / ".factory/memory/workflow.sqlite3"
        before = database.read_bytes()
        self.assertNotIn("live", self.command("status", run_id))
        with patch("factory.isolated_runs.diagnostics.Environment") as environment:
            for _ in range(2):
                reading = self.command("status", run_id, "--live")["live"]
                self.assertEqual(reading["resource_state"], "not_created")
                self.assertEqual(reading["probe"], "not_checked")
                self.assertEqual(reading["assessment"], "waiting")
            environment.assert_not_called()
        self.assertFalse(directory.exists())
        self.assertEqual(database.read_bytes(), before)

    def test_live_status_reports_wrong_worktree_branch_as_an_ownership_mismatch(self) -> None:
        run_id = self.submit("other-branch")
        self.registry.admit(lambda _: 1)
        path = worktree.create(self.root, self.registry.get(run_id))
        self.addCleanup(git, self.root, "worktree", "remove", "--force", str(path))
        self.registry.change(
            run_id,
            lambda run: run.transition("ready", resource_id=str(path), prepared_at=1.0),
        )
        git(path, "switch", "-c", "unrelated-fixture-branch")
        before = (self.root / ".factory/memory/workflow.sqlite3").read_bytes()
        with patch("factory.isolated_runs.environment.Environment.observe") as observe:
            live = self.command("status", run_id, "--live")["live"]
            observe.assert_not_called()
        self.assertEqual(live["probe"], "ownership_mismatch")
        self.assertEqual(live["recommendation"], "inspect")
        self.assertEqual((self.root / ".factory/memory/workflow.sqlite3").read_bytes(), before)

    def test_live_status_deadline_stops_the_worktree_observer_process(self) -> None:
        run_id = self.submit("probe-deadline")
        self.registry.admit(lambda _: 1)
        checkout = worktree.create(self.root, self.registry.get(run_id))
        self.addCleanup(git, self.root, "worktree", "remove", "--force", str(checkout))
        run = self.registry.change(
            run_id,
            lambda value: value.transition("ready", resource_id=str(checkout), prepared_at=1),
        )
        entered, finished = Event(), Event()
        call = worktree.call

        def traced(*args: Any, **kwargs: Any) -> str:
            entered.set()
            try:
                return call(*args, **kwargs)
            finally:
                finished.set()

        command = (sys.executable, "-c", "import time; time.sleep(4)")
        with (
            patch.object(worktree, "receiver_command", return_value=command),
            patch.object(worktree, "call", side_effect=traced),
        ):
            live = live_status(self.root, run, timeout=1)["live"]
            self.assertTrue(entered.is_set())
            self.assertTrue(finished.wait(2), "Diagnostic subprocess outlived its deadline")
        assert isinstance(live, dict)
        self.assertEqual(
            (live["resource_state"], live["probe_layer"], live["probe"]),
            ("present", "observer", "timeout"),
        )
        self.assertEqual(self.registry.get(run_id), run)

    def test_live_status_discards_process_facts_when_cleanup_changes_checkpoint(self) -> None:
        run_id = self.submit("cleanup-race")
        self.registry.admit(lambda _: 1)
        self.registry.change(
            run_id, lambda run: run.transition("ready", resource_id="fixture", prepared_at=1.0)
        )

        def measure(_root: Path, _run: Run, replies: Any) -> None:
            replies.put(
                {
                    "resource_state": "stopped",
                    "probe": "ok",
                    "probe_layer": "observer",
                    "exit_code": 42,
                    "oom_killed": True,
                    "last_event": "previous-process",
                    "last_progress_at": "2000-01-01T00:00:00Z",
                    "active_commands": [{"stage": "previous-process"}],
                    "routes": [{"profile": "previous-process"}],
                }
            )
            self.registry.change(
                run_id, lambda run: run.model_copy(update={"cleanup_requested": True})
            )
            replies.put({})

        with patch("factory.isolated_runs.diagnostics._measure", side_effect=measure):
            live = self.command("status", run_id, "--live")["live"]
        self.assertEqual((live["probe"], live["probe_layer"]), ("stale", "registry"))
        self.assertIsNone(live["exit_code"])
        self.assertIsNone(live["oom_killed"])
        self.assertEqual(live["last_event"], "prepared")
        self.assertEqual(live["progress_source"], "registry")
        self.assertNotIn("active_commands", live)
        self.assertNotIn("routes", live)
