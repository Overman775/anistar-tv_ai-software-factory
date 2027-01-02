"""Shared execution preserves output and never confuses interruption with success."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from typing import Any, NoReturn
from unittest.mock import call, patch

import pytest

from factory.runtime.commands.process import ProcessResult, require_group_exit, run_process


@pytest.mark.level("unit")
@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
@pytest.mark.parametrize(
    ("platform", "responses", "error", "signals"),
    [
        ("darwin", [ProcessLookupError], None, [0]),
        ("darwin", [PermissionError, ProcessLookupError], None, [0, 0]),
        ("darwin", [PermissionError, PermissionError], ValueError, [0, 0]),
        ("darwin", [PermissionError, None], ValueError, [0, 0]),
        ("darwin", [None, None], ValueError, [0, 9]),  # SIGKILL on a visible group
        ("linux", [PermissionError], PermissionError, [0]),
    ],
)
def test_reaped_group_requires_confirmed_exit(
    platform: str,
    responses: list[type[OSError] | None],
    error: type[Exception] | None,
    signals: list[int],
) -> None:
    with (
        patch.object(sys, "platform", platform),
        patch.object(os, "killpg", side_effect=responses) as probe,
        patch("factory.runtime.commands.process.time") as clock,
    ):
        clock.monotonic.side_effect = [0, 0, 1]
        with pytest.raises(error) if error else nullcontext():
            require_group_exit(123)
        assert probe.call_args_list == [call(123, value) for value in signals]


class CommandProcessTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out, self.err = self.root / "out", self.root / "err"

    def run_script(self, code: str, *, timeout_seconds: int = 1, **kwargs: Any) -> ProcessResult:
        execution: dict[str, Any] = {
            "argv": [sys.executable, "-c", code],
            "cwd": ".",
            "timeout_seconds": timeout_seconds,
        }
        return run_process(execution, self.root, self.out, stderr=self.err, **kwargs)

    @pytest.mark.level("integration")
    def test_large_stdin_and_binary_output_are_not_truncated_or_deadlocked(self) -> None:
        payload = b"\xff" * (256 * 1024)
        result = self.run_script(
            'import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stderr.write("diagnostic"); sys.exit(7)',
            input_bytes=payload,
            timeout_seconds=10,
        )
        self.assertEqual({"exit_code": 7, "error": None}, result)
        self.assertEqual(payload, self.out.read_bytes())
        self.assertEqual("diagnostic", self.err.read_text())

    @pytest.mark.level("integration")
    def test_unavailable_executable_retains_empty_logs_and_reports_error(self) -> None:
        execution: dict[str, Any] = {
            "argv": [str(self.root / "missing")],
            "cwd": ".",
            "timeout_seconds": 1,
        }
        result = run_process(execution, self.root, self.out, stderr=self.err)
        self.assertIsNone(result["exit_code"])
        self.assertIn("FileNotFoundError", result["error"] or "")
        self.assertTrue(self.out.is_file() and self.err.is_file())

    @pytest.mark.level("integration")
    def test_deadline_belongs_to_a_started_process(self) -> None:
        calls: list[tuple[object, ...]] = []

        def started(pid: int, deadline: float) -> None:
            calls.append(("deadline", pid, deadline))

        class StartedProcess:
            pid = 1234

            def wait(self, timeout: float | None = None) -> int:
                calls.append(("wait", timeout))
                return 0

            def kill(self) -> None:
                raise AssertionError("Completed process must not be killed")

        def spawn(*args: Any, **kwargs: Any) -> StartedProcess:
            calls.append(("spawn", clock.call_count))
            return StartedProcess()

        with patch(
            "factory.runtime.commands.process.time.monotonic", side_effect=(10.0, 10.25)
        ) as clock:
            result = self.run_script("pass", popen=spawn, on_deadline=started)
        self.assertEqual(result, {"exit_code": 0, "error": None})
        self.assertEqual(calls, [("spawn", 0), ("deadline", 1234, 11.0), ("wait", 0.75)])

    @pytest.mark.level("integration")
    def test_invalid_command_or_existing_output_never_spawns(self) -> None:
        execution: dict[str, Any] = {"argv": ["unused"], "cwd": ".", "timeout_seconds": 0}

        def forbidden(*args: Any, **kwargs: Any) -> NoReturn:
            self.fail("Unexpected spawn")

        with self.assertRaises(ValueError):
            run_process(execution, self.root, self.out, popen=forbidden)
        self.assertFalse(self.out.exists())
        execution["timeout_seconds"] = 1
        self.out.write_text("previous evidence")
        with self.assertRaises(FileExistsError):
            run_process(execution, self.root, self.out, popen=forbidden)
        self.assertEqual("previous evidence", self.out.read_text())

    @pytest.mark.level("integration")
    def test_composite_execution_never_creates_logs_or_spawns(self) -> None:
        def forbidden(*args: Any, **kwargs: Any) -> NoReturn:
            self.fail("Unexpected spawn")

        with self.assertRaisesRegex(ValueError, "Composite execution"):
            run_process(
                {"argv": [], "cwd": ".", "timeout_seconds": 1, "stages": ["check"]},
                self.root,
                self.out,
                stderr=self.err,
                popen=forbidden,
            )
        self.assertFalse(self.out.exists())
        self.assertFalse(self.err.exists())

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    @pytest.mark.level("integration")
    def test_timeout_stops_descendants_and_retains_partial_logs(self) -> None:
        listener = self.enterContext(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(10)
        child = f"import socket, time; conn = socket.create_connection({listener.getsockname()!r}); time.sleep(20)"
        code = (
            'import subprocess,sys,time; subprocess.Popen([sys.executable,"-c",'
            + repr(child)
            + ']); print("started",flush=True); time.sleep(20)'
        )
        connections: list[socket.socket] = []

        def wait_for_child(_pid: int) -> None:
            connection, _ = listener.accept()
            connections.append(self.enterContext(connection))

        result = self.run_script(code, on_started=wait_for_child)
        self.assertIsNone(result["exit_code"])
        self.assertIn("TimeoutExpired", result["error"] or "")
        self.assertEqual("started\n", self.out.read_text())
        self.assertEqual(len(connections), 1)
        connection = connections[0]
        connection.settimeout(5)
        self.assertEqual(connection.recv(1), b"", "Grandchild survived the command timeout")

    @unittest.skipUnless(os.name == "posix", "POSIX PID check")
    @pytest.mark.level("integration")
    def test_receipt_callback_failure_reaps_started_process(self) -> None:
        pids = []

        def broken(pid: int) -> NoReturn:
            pids.append(pid)
            raise ValueError("receipt cannot be persisted")

        with self.assertRaisesRegex(ValueError, "receipt"):
            self.run_script("import time; time.sleep(20)", on_started=broken)
        with self.assertRaises(ProcessLookupError):
            os.kill(pids[0], 0)

    @unittest.skipUnless(os.name == "posix", "POSIX PID check")
    @pytest.mark.level("integration")
    def test_timeout_without_separate_group_reaps_direct_process(self) -> None:
        pids: list[int] = []
        result = self.run_script(
            "import time; time.sleep(20)", on_started=pids.append, separate_group=False
        )
        self.assertIn("TimeoutExpired", result["error"] or "")
        with self.assertRaises(ProcessLookupError):
            os.kill(pids[0], 0)

    @pytest.mark.level("integration")
    def test_injected_process_owns_termination_and_is_reaped(self) -> None:
        def check(failure: BaseException, missing: bool) -> None:
            events: list[str] = []

            class FakeProcess:
                pid = 987654321

                def wait(self, timeout: float | None = None) -> int:
                    events.append("wait" if timeout is not None else "reap")
                    if timeout is not None:
                        raise failure
                    return -1

                def kill(self) -> None:
                    events.append("kill")
                    if missing:
                        raise ProcessLookupError()

            def spawn(*args: Any, **kwargs: Any) -> FakeProcess:
                return FakeProcess()

            output = self.root / f"{type(failure).__name__}-{missing}"
            result = run_process(
                {"argv": ["fake"], "cwd": ".", "timeout_seconds": 1},
                self.root,
                output,
                lambda pid: events.append(f"pid:{pid}"),
                popen=spawn,
            )
            self.assertEqual(["pid:987654321", "wait", "kill", "reap"], events)
            self.assertIn(type(failure).__name__, result["error"] or "")
            self.assertIsNone(result["exit_code"])

        for failure in (subprocess.TimeoutExpired("fake", 1), KeyboardInterrupt()):
            for missing in (False, True):
                with self.subTest(failure=type(failure).__name__, missing=missing):
                    check(failure, missing)


class ImportIsolationTests(unittest.TestCase):
    def run_import_check(self, body: str) -> None:
        root = Path(__file__).resolve().parents[4]
        setup = f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(root)!r})
expected = Path({str(root / "factory" / "__init__.py")!r}).resolve()
def check_origin():
    actual = Path(factory.__file__).resolve()
    assert actual == expected, f"origin mismatch: {{actual}} != {{expected}}"
"""
        try:
            result = subprocess.run(
                [sys.executable, "-B", "-c", setup + body], check=True, capture_output=True
            )
        except subprocess.CalledProcessError as exc:
            raise AssertionError(exc.stderr.decode(errors="replace")) from exc
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"")

    @pytest.mark.level("integration")
    def test_library_imports_do_not_execute_work_or_mutate_host_state(self) -> None:
        self.run_import_check("""
import importlib, os, pkgutil, socket, subprocess
from unittest.mock import patch
before = (list(sys.path), sys.dont_write_bytecode, dict(os.environ), os.getcwd())
with patch.object(subprocess, "Popen", side_effect=AssertionError("process during import")), \
     patch.object(os, "system", side_effect=AssertionError("shell during import")), \
     patch.object(socket, "socket", side_effect=AssertionError("network during import")), \
     patch.object(Path, "write_text", side_effect=AssertionError("write during import")), \
     patch.object(Path, "write_bytes", side_effect=AssertionError("write during import")), \
     patch.object(Path, "mkdir", side_effect=AssertionError("mkdir during import")):
    import factory
    check_origin()
    for module in pkgutil.walk_packages(factory.__path__, factory.__name__ + "."):
        importlib.import_module(module.name)
assert before == (list(sys.path), sys.dont_write_bytecode, dict(os.environ), os.getcwd())
""")

    @pytest.mark.level("integration")
    def test_context_import_does_not_load_runtime_transition_modules(self) -> None:
        self.run_import_check("""
import factory
check_origin()
import factory.context.context
assert not ({"factory.runtime.scheduling.escalation", "factory.runtime.workflow", "factory.runtime.workflow_graph", "factory.runtime.reports.review_findings"} & set(sys.modules))
""")

    @pytest.mark.level("integration")
    def test_task_criteria_import_does_not_load_runtime(self) -> None:
        self.run_import_check("""
import factory
check_origin()
import factory.tasks.criteria
assert not any(name == "factory.runtime" or name.startswith("factory.runtime.") for name in sys.modules)
""")
