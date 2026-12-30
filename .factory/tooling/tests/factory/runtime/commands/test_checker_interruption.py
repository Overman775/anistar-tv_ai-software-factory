"""Interrupted checker diagnostics survive report retention failures."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from factory.checks import factory_check
from factory.checks.command import Execution
from factory.runtime import command_worker
from factory.runtime.commands import verification
from factory.runtime.commands.process import ProcessResult


@pytest.mark.level("integration")
@pytest.mark.parametrize("handler", ["full", "filtered"])
@pytest.mark.parametrize("interrupted", [True, False])
def test_retention_failure_keeps_process_error_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handler: str, interrupted: bool
) -> None:
    execution: Execution = {
        "argv": ["make", "test", "TARGET=test_demo.py"],
        "cwd": ".",
        "timeout_seconds": 1,
        "inputs": ["test_demo.py"],
        "mode": "filtered",
        "selection_files": True,
    }
    raw: ProcessResult = {
        "exit_code": None if interrupted else 0,
        "error": "TimeoutExpired: checker timed out" if interrupted else None,
    }
    monkeypatch.setattr(factory_check, "identify_subject", Mock(return_value={}))
    monkeypatch.setattr(factory_check, "runner_digest", Mock(return_value="a" * 64))
    monkeypatch.setattr(factory_check, "file_sha256", Mock(return_value="b" * 64))
    monkeypatch.setattr(verification, "file_sha256", Mock(return_value="b" * 64))
    monkeypatch.setattr(factory_check, "declared_stages", Mock(return_value=["testcov"]))
    monkeypatch.setattr(factory_check, "check_argv", Mock(return_value=["make", "all"]))
    monkeypatch.setattr(command_worker, "make_for_project", Mock(return_value="make"))

    def launch(reports: Path) -> ProcessResult:
        leftover = reports / "leftover"
        leftover.mkdir()
        (leftover / "private.txt").write_text("private", encoding="utf-8")
        return raw

    if handler == "full":

        def full_launch(
            *args: object, writable: tuple[Path, ...], **kwargs: object
        ) -> ProcessResult:
            return launch(writable[0])

        monkeypatch.setattr(command_worker, "timed_process", full_launch)
        result, report = command_worker._run_factory_check(
            tmp_path / "marker",
            "attempt",
            "check",
            execution,
            tmp_path,
            tmp_path / "check.log",
            project_root=tmp_path,
        )
        assert report is None
    else:
        result, selection, observations = verification.run_filtered_make(
            execution,
            tmp_path,
            tmp_path / "check.log",
            lambda argv, env, reports: launch(reports),
            resolve_make=lambda env: "make",
            retain=factory_check.retain_report,
        )
        assert selection is None
        assert observations == []

    assert result["exit_code"] == raw["exit_code"]
    error = result["error"] or ""
    prefix = (
        "Could not retain factory check report: "
        if handler == "full"
        else "Filtered Make evidence could not be verified: "
    )
    if interrupted:
        assert error.startswith("TimeoutExpired: checker timed out\nSecondary: " + prefix)
        error = error.removeprefix("TimeoutExpired: checker timed out\nSecondary: ")
    assert error.startswith(prefix)
    assert error.removeprefix(prefix).strip()
    assert not list(tmp_path.rglob("private.txt"))
