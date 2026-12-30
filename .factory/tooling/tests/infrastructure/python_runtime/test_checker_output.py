"""Verify console summaries against actual pytest reports from small local subjects."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from devtools import checks
from devtools.pytest_plugin import ExecutionEvidence, Worker, WorkerResult
from devtools.subject import Subject


@pytest.fixture
def probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Subject, Path, Path]:
    subject = Subject(tmp_path / "workspace")
    subject.installed_tests.mkdir(parents=True)
    test_file = subject.tools / "tests/test_console_probe.py"
    test_file.parent.mkdir(parents=True)
    monkeypatch.setenv("TARGET", str(test_file))
    monkeypatch.setenv("JOBS", "1")
    monkeypatch.setenv("DURATIONS", "2")
    monkeypatch.delenv("VERBOSE", raising=False)
    return subject, test_file, tmp_path / "reports"


@pytest.mark.level("integration")
@pytest.mark.parametrize("verbose", [False, True])
def test_success_counts_and_optional_live_output(
    probe: tuple[Subject, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    verbose: bool,
) -> None:
    subject, test_file, reports = probe
    if verbose:
        monkeypatch.setenv("VERBOSE", "1")
    test_file.write_text(
        "import pytest\n\n"
        'pytestmark = pytest.mark.level("unit")\n\n'
        "def test_passes():\n"
        "    assert 3 * 7 == 21\n\n"
        '@pytest.mark.skip(reason="fixture prerequisite unavailable")\n'
        "def test_skipped():\n"
        '    raise AssertionError("must be skipped")\n',
        encoding="utf-8",
    )

    assert checks.check(["test"], reports, subject) == 0

    console = capsys.readouterr().out
    assert "test: START" in console
    for label in ("test: PASS", "TOTAL: PASS"):
        line = next(line for line in console.splitlines() if label in line)
        assert all(count in line for count in ("2 collected", "1 executed", "1 skipped"))
    assert ("test session starts" in console) is verbose
    assert str(reports / "result.json") in console
    log = (reports / "test.log").read_text(encoding="utf-8")
    assert "test session starts" in log
    assert "slowest 2 durations" in log
    assert "1 passed, 1 skipped" in log
    assert (reports / "test.xml").is_file()
    result = json.loads((reports / "result.json").read_text(encoding="utf-8"))
    assert result["status"] == "PASS"
    assert result["stages"][0]["tests"] == {"collected": 2, "executed": 1, "skipped": 1}
    assert result["stages"][0]["selection"] == {
        "mode": "filtered",
        "selected": 2,
        "completed": 1,
        "skipped": 1,
        "files": ["src/.factory/tooling/tests/test_console_probe.py"],
        "tests": ["src/.factory/tooling/tests/test_console_probe.py::test_passes"],
        "skipped_tests": ["src/.factory/tooling/tests/test_console_probe.py::test_skipped"],
    }


@pytest.mark.level("integration")
def test_compact_failure_keeps_full_junit_and_log(
    probe: tuple[Subject, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    subject, test_file, reports = probe
    parameters = ("red", "orange", "yellow", "green", "blue")
    test_file.write_text(
        "import pytest\n\n"
        'pytestmark = pytest.mark.level("unit")\n\n'
        f'@pytest.mark.parametrize("color", {parameters!r})\n'
        "def test_broken(color):\n"
        '    pytest.fail(f"failed for {color}\\n" + "verbose fixture detail\\n" * 200)\n',
        encoding="utf-8",
    )

    assert checks.check(["test"], reports, subject) != 0

    console = capsys.readouterr().out
    assert "test session starts" not in console
    assert "test: FAIL" in console
    assert "TOTAL: FAIL" in console
    assert str(reports / "result.json") in console
    human = "\n".join(line for line in console.splitlines() if not line.startswith("FACTORY_"))
    shown = [color for color in parameters if f"test_broken[{color}]" in human]
    assert 0 < len(shown) <= 3
    assert all(f"failed for {color}" in console for color in shown)
    assert f"{test_file.name}:" in console
    assert len(console.splitlines()) < 50
    log = (reports / "test.log").read_text(encoding="utf-8")
    assert "verbose fixture detail" in log
    junit = (reports / "test.xml").read_text(encoding="utf-8")
    assert all(f"test_broken[{color}]" in junit for color in parameters)
    result = json.loads((reports / "result.json").read_text(encoding="utf-8"))
    assert result["status"] == "FAIL"
    assert result["stages"][0]["exit_code"] == pytest.ExitCode.TESTS_FAILED
    assert result["stages"][0]["selection"]["completed"] == len(parameters)


@pytest.mark.level("integration")
def test_collection_error_omits_failed_stage_and_combined_counts(
    probe: tuple[Subject, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    subject, test_file, reports = probe
    (subject.installed_tests / "test_installed_probe.py").write_text(
        "import pytest\n\n"
        'pytestmark = pytest.mark.level("unit")\n\n'
        "def test_installed_probe():\n"
        "    assert 3 * 7 == 21\n",
        encoding="utf-8",
    )
    test_file.write_text(
        'raise ImportError("cannot load console probe dependency")\n', encoding="utf-8"
    )

    assert checks.check(["test-installed", "test"], reports, subject) != 0

    console = capsys.readouterr().out
    assert "cannot load console probe dependency" in console
    installed = next(line for line in console.splitlines() if "test-installed: PASS" in line)
    assert "1 executed" in installed
    for label in ("test: FAIL", "TOTAL: FAIL"):
        line = next(line for line in console.splitlines() if label in line)
        assert all(count not in line for count in ("collected", "executed", "skipped"))
    junit = (reports / "test.xml").read_text(encoding="utf-8")
    assert 'message="collection failure"' in junit
    assert "cannot load console probe dependency" in junit


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("worker_error", "expected"),
    [(None, pytest.ExitCode.OK), ("late disconnect", pytest.ExitCode.TESTS_FAILED)],
)
def test_worker_exit_is_checked_after_all_test_outcomes(
    worker_error: str | None, expected: pytest.ExitCode, capsys: pytest.CaptureFixture[str]
) -> None:
    nodeid = "test_probe.py::test_passed"
    evidence = ExecutionEvidence()
    evidence.pytest_xdist_node_collection_finished([nodeid])
    evidence.pytest_runtest_logreport(
        pytest.TestReport(
            nodeid=nodeid,
            location=("test_probe.py", 0, "test_passed"),
            keywords={},
            outcome="passed",
            longrepr=None,
            when="call",
        )
    )
    worker_output = WorkerResult(exitstatus=0, factory_collection=[(nodeid, "unit")])
    worker = cast(Worker, SimpleNamespace(workeroutput=worker_output))
    config = Mock(spec=pytest.Config)
    config.getoption.return_value = False
    session = Mock(spec=pytest.Session, config=config, exitstatus=pytest.ExitCode.OK)

    evidence.pytest_testnodedown(worker, worker_error)
    evidence.pytest_sessionfinish(cast(pytest.Session, session))

    assert session.exitstatus == expected
    stderr = capsys.readouterr().err
    assert ("late disconnect" in stderr) == (worker_error is not None)
