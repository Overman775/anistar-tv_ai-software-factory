"""Exercise the registered filtered route against the Lab's actual Make checker."""

import json
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from devtools.subject import CHECKOUT, Subject, prepared_subject
from factory import file_reader
from factory.checks.contracts import ExecutableCheck
from factory.checks.contracts import TestSelection as SelectionEvidence
from factory.project.profile_io import load_profile
from factory.project.profile_rules import registered_check
from factory.review.check_receipts import capture_evidence
from factory.runtime.commands.boundary import make_for_project
from factory.runtime.commands.process import ProcessResult
from factory.runtime.commands.verification import (
    filtered_report_current,
    run_filtered_make,
    selected_tests,
    selection_error,
)

FILE = "src/.factory/tooling/tests/test_selected_probe.py"
RIGHT = f"{FILE}::test_right"
WRONG = f"{FILE}::test_wrong"
TEST_SOURCE = """
import pytest

pytestmark = pytest.mark.level("unit")

@pytest.mark.parametrize("value", [1])
def test_right(value):
    assert value == EXPECTED

def test_wrong():
    assert 1 == 1

@pytest.mark.skip(reason="deliberate")
def test_skipped():
    pass
"""


@pytest.fixture(scope="module")
def checker(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    reports = tmp_path_factory.mktemp("filtered-checker")
    with prepared_subject(Subject(CHECKOUT, explicit=True), reports) as (subject, _):
        shutil.copy2(CHECKOUT / "pytest.ini", subject.checkout / "pytest.ini")
        try:
            yield subject.checkout
        finally:
            (subject.checkout / FILE).unlink(missing_ok=True)
            (subject.factory / "conftest.py").unlink(missing_ok=True)


def registered(
    scratch: Path, target: str = RIGHT, *, jobs: str = "1", cwd: str = "."
) -> ExecutableCheck:
    profile = scratch / "project.yaml"
    source = (Path(cwd) / FILE).as_posix()
    profile.write_text(
        json.dumps(
            {
                "factory": "current",
                "id": "filtered-fixture",
                "gates": [
                    {
                        "id": "selected-test",
                        "at": ["implement.verify"],
                        "checks": [
                            {
                                "id": "filtered-probe",
                                "kind": "tests",
                                "level": "slice",
                                "method": "Run the registered regression",
                                "execution": {
                                    "argv": ["make", "test", f"JOBS={jobs}", f"TARGET={target}"],
                                    "cwd": cwd,
                                    "timeout_seconds": 15,
                                    "mode": "filtered",
                                    "selection_files": True,
                                    "inputs": [source],
                                },
                            }
                        ],
                    }
                ],
            }
        )
    )
    spec = registered_check(load_profile(profile)["data"], "filtered-probe", [source])
    assert spec["kind"] == "tests"
    return spec


def run(
    checkout: Path, log: Path, spec: ExecutableCheck, *, fault: str = ""
) -> tuple[ProcessResult, SelectionEvidence | None]:
    def launch(argv: list[str], env: dict[str, str], reports: Path) -> ProcessResult:
        if fault in ("wrong-target", "broader-target"):
            actual = WRONG if fault == "wrong-target" else FILE
            argv = [f"TARGET={actual}" if arg.startswith("TARGET=") else arg for arg in argv]
        with log.open("xb") as output:
            complete = subprocess.run(
                argv,
                cwd=checkout,
                env=env,
                stdout=output,
                stderr=subprocess.STDOUT,
                check=False,
                timeout=15,
            )
            if fault == "duplicate":
                first = next(
                    line
                    for line in log.read_bytes().splitlines()
                    if line.startswith(b"FACTORY_TEST_SELECTION ")
                )
                output.write(first + b"\n")
        if fault == "missing-parent":
            assert complete.returncode == 0
            (reports / "result.json").unlink()
        return {"exit_code": complete.returncode, "error": None}

    def retain(reports: Path, destination: Path) -> None:
        shutil.copytree(reports, destination)

    result, verified, observations = run_filtered_make(
        spec["execution"],
        checkout,
        log,
        launch,
        resolve_make=lambda env: make_for_project(checkout, checkout, env),
        retain=retain,
    )
    if log.exists():
        before = dict.fromkeys(spec["execution"]["inputs"], "snapshotted")
        selection, problem = selected_tests(
            log,
            spec,
            before,
            observations,
            verified_selection=verified,
        )
        if verified:
            restored = TypeAdapter[SelectionEvidence](SelectionEvidence).validate_json(
                json.dumps(verified)
            )
            assert selection_error(spec, restored, before, observations) == problem
        result["error"] = result["error"] or problem
        if selection and not result["error"]:
            assert filtered_report_current(log)
        return result, selection
    return result, None


@pytest.mark.level("integration")
@pytest.mark.parametrize("jobs", ["1", "2"])
def test_registered_make_counts_a_failing_unittest_parent_once(
    checker: Path, tmp_path: Path, jobs: str
) -> None:
    (checker / FILE).write_text(
        'import unittest, pytest\npytestmark = pytest.mark.level("unit")\n'
        "class Probe(unittest.TestCase):\n"
        "    def test_parent(self):\n"
        "        for value in (1, 2, 3):\n"
        "            with self.subTest(value=value):\n"
        "                self.assertEqual(value, 3)\n"
    )
    target = f"{FILE}::Probe::test_parent"
    result, selection = run(
        checker, tmp_path / "parent.log", registered(tmp_path, target, jobs=jobs)
    )
    assert result["exit_code"] != 0 and result["error"] is None
    assert selection and selection["tests"] == [target]
    assert selection["selected"] == selection["completed"] == 1
    assert selection["skipped"] == 0


@pytest.mark.level("integration")
def test_registered_make_red_then_green(checker: Path, tmp_path: Path) -> None:
    probe = checker / FILE
    probe.write_text("EXPECTED = 2\n" + TEST_SOURCE)
    spec = registered(tmp_path)
    red, selection = run(checker, tmp_path / "red.log", spec)
    assert red["exit_code"] != 0
    assert red["error"] is None
    assert selection and selection["tests"] == [RIGHT + "[1]"]
    assert "assert 1 == 2" in (tmp_path / "red.log").read_text()
    probe.write_text("EXPECTED = 1\n" + TEST_SOURCE)
    green, selection = run(checker, tmp_path / "green.log", spec)
    assert green == {"exit_code": 0, "error": None}
    assert selection and selection["tests"] == [RIGHT + "[1]"]
    report = tmp_path / "green.filtered-make" / "result.json"
    report.write_text(report.read_text() + "\n")
    assert not filtered_report_current(tmp_path / "green.log")

    nested = registered(tmp_path, FILE, jobs="2", cwd="factories/current")
    full_file, selection = run(checker, tmp_path / "file.log", nested)
    assert full_file == {"exit_code": 0, "error": None}
    assert selection == {
        "mode": "filtered",
        "files": [f"factories/current/{FILE}"],
        "tests": [f"factories/current/{RIGHT}[1]", f"factories/current/{WRONG}"],
        "selected": 3,
        "completed": 2,
        "skipped": 1,
        "skipped_tests": [f"factories/current/{FILE}::test_skipped"],
    }
    probe.write_text(
        'import pytest\npytestmark = pytest.mark.level("unit")\n'
        "def test_right(subtests):\n"
        "    with subtests.test('one failed subtest'):\n"
        "        assert 1 == 2\n"
        "    with subtests.test('one passed subtest'):\n"
        "        assert 1 == 1\n"
    )
    failed_subtest, selection = run(checker, tmp_path / "subtest.log", spec)
    assert failed_subtest["error"] is None
    assert failed_subtest["exit_code"] != 0
    assert selection and selection["completed"] == 1


@pytest.mark.level("integration")
def test_filtered_make_binds_selection_to_the_report_bytes_it_verified(
    checker: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (checker / FILE).write_text("EXPECTED = 1\n" + TEST_SOURCE)
    log = tmp_path / "replacement.log"
    report = log.with_suffix(".filtered-make") / "result.json"
    read = file_reader.read_bytes
    reads = 0

    def replace_after_read(path: Path) -> bytes:
        nonlocal reads
        data = read(path)
        if path == report:
            reads += 1
            if reads == 1:
                report.write_bytes(data + b"\n")
        return data

    monkeypatch.setattr(file_reader, "read_bytes", replace_after_read)
    result, selection = run(checker, log, registered(tmp_path))
    assert result["exit_code"] == 0
    assert selection is None
    assert "filtered Make report digest" in (result["error"] or "")
    assert reads == 1


@pytest.mark.level("integration")
def test_registered_make_checks_skipped_parameter_and_rejects_skipped_sibling(
    checker: Path, tmp_path: Path
) -> None:
    (checker / FILE).write_text(
        'import pytest\npytestmark = pytest.mark.level("unit")\n'
        '@pytest.mark.parametrize("value", [1, pytest.param(2, marks=pytest.mark.skip)])\n'
        "def test_right(value):\n    assert value == 1\n"
        "@pytest.mark.skip\ndef test_other():\n    pass\n"
    )
    spec = registered(tmp_path)
    exact_log = tmp_path / "parameter.log"
    green, selection = run(checker, exact_log, spec)
    assert green == {"exit_code": 0, "error": None}
    assert selection and selection["tests"] == [RIGHT + "[1]"]
    assert selection["skipped_tests"] == [RIGHT + "[2]"]
    stderr = tmp_path / "empty.stderr"
    stderr.touch()
    assert capture_evidence([exact_log, stderr], checker, 0, 0, spec)[0] == selection
    unexpected = tmp_path / "unexpected.log"
    unexpected.write_text("FACTORY_TEST_SELECTION " + json.dumps({**selection, "unknown_field": 1}))
    assert capture_evidence([unexpected, stderr], checker, 0, 0, spec)[0] is None
    for skipped_tests in ([], [RIGHT + "[1]"]):
        assert "inconsistent completed and skipped IDs" in (
            selection_error(
                spec, {**selection, "skipped_tests": skipped_tests}, {FILE: "snapshotted"}, []
            )
            or ""
        )
    log = tmp_path / "broader.log"
    blocked, selection = run(checker, log, spec, fault="broader-target")
    assert blocked["exit_code"] == 0
    assert "expected completed IDs and skipped IDs" in (blocked["error"] or "")
    assert selection is None
    observed = json.loads((log.with_suffix(".filtered-make") / "result.json").read_text())
    assert observed["stages"][0]["selection"]["tests"] == [RIGHT + "[1]"]
    assert observed["stages"][0]["selection"]["skipped_tests"] == [
        f"{FILE}::test_other",
        RIGHT + "[2]",
    ]


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("wrong-target", "expected completed IDs"),
        ("duplicate", "duplicate FACTORY_TEST_SELECTION"),
        ("missing-parent", "Missing or invalid factory check report"),
        ("skipped", "No executed tests recorded"),
        ("setup", "Missing pytest controller selection/completion evidence"),
        ("forged", "Missing pytest controller selection/completion evidence"),
        ("missing-outcome", "Missing pytest controller selection/completion evidence"),
        ("different-collection", "Different tests were collected"),
        ("worker-death", "Missing pytest controller selection/completion evidence"),
    ],
)
def test_registered_make_requires_its_parent_result(
    checker: Path, tmp_path: Path, fault: str, expected: str
) -> None:
    probe = checker / FILE
    target = f"{FILE}::test_skipped" if fault == "skipped" else RIGHT
    probe.write_text("EXPECTED = 1\n" + TEST_SOURCE)
    conftest = checker / "src/.factory/conftest.py"
    jobs = "1"
    if fault == "setup":
        conftest.write_text(
            "import pytest\n@pytest.fixture(autouse=True)\ndef broken():\n"
            "    raise ValueError('setup failed')\n"
        )
    if fault in {"forged", "missing-outcome"}:
        marker = "FACTORY_TEST_SELECTION " + json.dumps(
            {
                "mode": "filtered",
                "selected": 1,
                "completed": 1,
                "files": [FILE],
                "tests": [RIGHT + "[1]"],
            }
        )
        printed = f"    print({chr(10) + marker!r}, flush=True)\n"
        conftest.write_text(
            "import os\nimport pytest\n"
            "@pytest.hookimpl(trylast=True)\n"
            "def pytest_sessionfinish(session):\n"
            "    session.config.getoption('--factory-outcomes').unlink(missing_ok=True)\n"
            + printed
            + "    os._exit(0)\n"
            if fault == "forged"
            else "def pytest_runtest_protocol(item, nextitem):\n    return True\n"
        )
    if fault == "worker-death":
        probe.write_text(
            "import os\n" + TEST_SOURCE.replace("assert value == EXPECTED", "os._exit(19)")
        )
        jobs = "2"
    if fault == "different-collection":
        probe.write_text(
            "import os\nEXPECTED = 1\n"
            + TEST_SOURCE.replace(
                '"value", [1]', '"value", [1], ids=[os.environ["PYTEST_XDIST_WORKER"]]'
            )
        )
        jobs = "2"
    log = tmp_path / "rejected.log"
    try:
        spec = registered(tmp_path, target, jobs=jobs)
        if fault == "forged":
            spec["execution"]["argv"].append("VERBOSE=1")
        result, selection = run(checker, log, spec, fault=fault)
    finally:
        conftest.unlink(missing_ok=True)
    assert selection is None
    assert result["error"]
    if fault in {
        "skipped",
        "setup",
        "forged",
        "missing-outcome",
        "worker-death",
        "different-collection",
    }:
        assert "no verified test selection" in result["error"]
        assert expected in (tmp_path / "rejected.filtered-make" / "test.log").read_text()
        if fault == "forged":
            assert any(
                line.startswith("FACTORY_TEST_SELECTION ") for line in log.read_text().splitlines()
            )
    else:
        assert expected in result["error"]


@pytest.mark.level("integration")
def test_make_all_stages_and_explicit_subject_policy(checker: Path) -> None:
    outcome = subprocess.run(["make", "stages"], cwd=checker, capture_output=True, check=True)
    assert outcome.stdout.decode().split() == [
        "lint",
        "typecheck",
        "imports",
        "yaml",
        "testcov",
        "test-installed",
    ]
    rejected = subprocess.run(
        ["make", "test", f"SUBJECT={checker}", f"TARGET={RIGHT}"],
        cwd=checker,
        capture_output=True,
        check=False,
    )
    assert rejected.returncode
    assert b"TARGET applies only to make test on the local checkout" in rejected.stderr
