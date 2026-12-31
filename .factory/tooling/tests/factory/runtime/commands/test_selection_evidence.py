"""Selected pytest evidence through the physical command and Verify handoff."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.database.sqlite.adapter import storage_file
from factory.project.profile_io import load_profile
from factory.project.profile_rules import required_checks
from factory.runtime.commands.evidence import check_receipts
from factory.runtime.contracts import CommandResult
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid
from tests import CLI
from tests.factory.runtime.workflow_fixture import WorkflowFixture

NODE = "verify-label"
TEST_PATH = "test_focused.py"
PRODUCER = """
import json
import pytest

print("CHECK_START focused", flush=True)

class Producer:
    def pytest_collection_finish(self, session):
        self.items = session.items

    def pytest_runtest_logreport(self, report):
        if report.when == 'call' and (report.passed or report.failed):
            self.completed += 1

producer = Producer()
producer.completed = 0
code = pytest.main(['-q', 'test_focused.py::test_value'], plugins=[producer])
if code in (0, 1) and CASE != 'no-record':
    result = {
        'mode': 'full' if CASE == 'wrong-mode' else 'filtered',
        'selected': len(producer.items),
        'files': [item.path.name for item in producer.items],
    }
    if CASE != 'no-completion':
        result['completed'] = producer.completed
    if CASE == 'excess':
        result['tests'] = ['test_value', 'test_other']
    if CASE == 'overlap':
        result.update(selected=2, skipped=1, tests=['test_value'], skipped_tests=['test_value'])
    line = 'FACTORY_TEST_SELECTION ' + json.dumps(result)
    print(line)
    if CASE == 'duplicate':
        print(line)
raise SystemExit(code)
"""


def check_starts(f: WorkflowFixture) -> list[str]:
    observed: list[str] = []
    for record in f.ledger.read().get("executions", {}).values():
        log = storage_file(f.root, record["output"])
        if log.is_file():
            observed.extend(
                line.removeprefix("CHECK_START ")
                for line in log.read_text().splitlines()
                if line.startswith("CHECK_START ")
            )
    return observed


def registered_fixture(f: WorkflowFixture, case: str) -> None:
    (f.root / TEST_PATH).write_text(
        "import os\nfrom pathlib import Path\n\ndef test_value():\n"
        "    assert Path.cwd() == Path(__file__).resolve().parent\n"
        "    assert 'OLDPWD' not in os.environ\n"
        "    assert os.environ.get('TZ') != 'Pacific/Honolulu'\n"
    )
    (f.root / "declared-policy.txt").write_text("original")
    (f.root / "command.py").write_text(f"CASE = {case!r}\n" + PRODUCER)
    (f.root / "local-gate.yaml").write_text(
        json.dumps(
            {
                "gates": [
                    {
                        "id": "selected-tests",
                        "at": ["implement.verify"],
                        "checks": [
                            {
                                "id": "focused",
                                "kind": "tests",
                                "method": "Run test_focused.py::test_value",
                                "level": "final",
                                "execution": {
                                    "argv": [sys.executable, "command.py"],
                                    "cwd": ".",
                                    "timeout_seconds": 20,
                                    "mode": "filtered",
                                    "selection_files": True,
                                    "inputs": [TEST_PATH, "command.py", "declared-policy.txt"],
                                },
                            }
                        ],
                    }
                ]
            }
        )
    )
    f.fixture_profile.write_text(f.fixture_policy + "gate_files: [local-gate.yaml]\n")
    f.config["_project"] = load_profile(f.fixture_profile)
    f.config["_files"].update(f.config["_project"]["files"])
    task = f.g["tasks"]["label"]
    [focused] = required_checks(f.config["_project"]["data"], task, final=True)
    task["required_checks"] = [{**focused, "criteria": task["acceptance_ids"]}]
    f.require_fixture_review()
    f.init()
    f.start("write-label")
    f.ledger.finish("write-label", f.report("write-label"))


def run_selected(
    f: WorkflowFixture, *, expected_exit: int = 0, caller: Path | None = None
) -> CommandResult:
    ledger = Ledger(f.root)
    status = ledger.next_actions()
    dispatch = (
        status["verification_tickets"].get(NODE) or ledger.read()["nodes"][NODE]["dispatch_id"]
    )
    if caller is None:
        outcome = ledger.verify(NODE, dispatch)
    else:
        returned = subprocess.check_output(
            [
                *CLI,
                "workflow",
                "--workspace",
                str(f.root),
                "verify",
                NODE,
                "--ticket",
                dispatch,
                "--json",
            ],
            cwd=caller,
        )
        outcome = json.loads(returned)["result"]
    assert "outcome" in outcome
    state = ledger.read()
    [record] = [r for r in state["executions"].values() if r["dispatch_id"] == dispatch]
    assert record["spec"]["id"] == "focused"
    result = record["result"]
    assert result["exit_code"] == expected_exit
    log = storage_file(f.root, record["output"])
    assert ("1 failed" if expected_exit else "1 passed") in log.read_text()
    assert check_starts(f) == ["focused"]
    return result


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    ("case", "detail"),
    [
        ("no-record", "missing FACTORY_TEST_SELECTION"),
        ("no-completion", "completed"),
        ("wrong-mode", "expected filtered mode"),
        ("duplicate", "duplicate FACTORY_TEST_SELECTION"),
        ("excess", "inconsistent completed and skipped IDs"),
        ("overlap", "inconsistent completed and skipped IDs"),
    ],
)
def test_green_pytest_without_valid_selection_blocks(
    case: str, detail: str, request: pytest.FixtureRequest
) -> None:
    f = WorkflowFixture(request.addfinalizer)
    registered_fixture(f, case)
    result = run_selected(f)
    assert result["result"] == "BLOCKED"
    ledger = Ledger(f.root)
    record = ledger.read()["executions"][result["execution_id"]]
    assert detail in (record["error"] or "")
    with pytest.raises(Invalid, match="not passed"):
        check_receipts(f.root, ledger.read(), NODE, [result], complete=False, engine=True)


@pytest.mark.level("integration")
def test_filtered_file_receipt_survives_short_handoff_and_restart(
    request: pytest.FixtureRequest,
) -> None:
    f = WorkflowFixture(request.addfinalizer)
    registered_fixture(f, "valid")
    result = run_selected(f)
    assert result["result"] == "PASS"
    ledger = Ledger(f.root)
    state = ledger.read()
    record = state["executions"][result["execution_id"]]
    assert record["selection"] == {
        "mode": "filtered",
        "selected": 1,
        "completed": 1,
        "files": [TEST_PATH],
    }
    assert record["mode"] == "filtered"
    with patch.dict(os.environ, {"TERM_SESSION_ID": "new-terminal-session"}):
        reopened = Ledger(f.root)
        check_receipts(f.root, reopened.read(), NODE, [result], complete=False, engine=True)
        assert run_selected(f) == result

    f.start("review-label")
    dependencies = ledger.packet("review-label")["dependency_results"]
    assert dependencies[NODE]["verification_receipts"] == [result]
    assert "report" not in dependencies[NODE]

    # Each changed input independently invalidates the same current receipt.
    for path in (TEST_PATH, "declared-policy.txt", "lib/example.dart", result["evidence"]):
        p = f.root / path
        original = p.read_bytes()
        p.write_bytes(original + b"\nchanged")
        with pytest.raises(Invalid, match="invalidated|output missing or changed"):
            check_receipts(f.root, ledger.read(), NODE, [result], complete=False, engine=True)
        p.write_bytes(original)
    with patch.dict(os.environ, {"PATH": os.environ.get("PATH", "") + os.pathsep + "/unmeasured"}):
        with pytest.raises(Invalid, match="environment changed"):
            check_receipts(f.root, ledger.read(), NODE, [result], complete=False, engine=True)
    for change in ("blocked", "wrong-scope", "reported-failure"):
        altered = ledger.read()
        observed = altered["executions"][result["execution_id"]]["verification"][0]
        if change == "blocked":
            observed["result"] = "BLOCKED"
        elif change == "wrong-scope":
            observed.update({"complete": True, "scope": "full"})
        else:
            observed["counts"].update(passed=1, failures=1)
        with pytest.raises(
            Invalid, match="evidence incomplete or inconsistent|scope differs|failures"
        ):
            check_receipts(f.root, altered, NODE, [result], complete=False, engine=True)
    altered = ledger.read()
    node = next(n for n in altered["graph"]["nodes"] if n["id"] == NODE)
    assigned = next(
        check
        for check in altered["graph"]["tasks"][node["task"]]["required_checks"]
        if check["kind"] != "observation" and check["id"] == "focused"
    )
    assigned["execution"]["argv"].append("different-selector")
    with pytest.raises(Invalid, match="mismatched runner receipt"):
        check_receipts(f.root, altered, NODE, [result], complete=False, engine=True)
    assert check_starts(f) == ["focused"]


@pytest.mark.level("integration")
@pytest.mark.parametrize(("producer", "expected"), [("valid", "FAIL"), ("no-record", "BLOCKED")])
def test_changed_project_environment_blocks_prior_pass_and_separates_failures(
    producer: str,
    expected: str,
    request: pytest.FixtureRequest,
) -> None:
    if producer == "valid":
        original = WorkflowFixture(request.addfinalizer)
        registered_fixture(original, producer)
        with patch.dict(os.environ, {"TZ": "UTC"}):
            successful = run_selected(original)
            assert successful["result"] == "PASS"
            state = original.ledger.read()
            check_receipts(original.root, state, NODE, [successful], complete=False, engine=True)
            context = state["executions"][successful["execution_id"]]["environment"]
            assert context.pop("focused:environment_sha256")
            assert '"TZ"' not in json.dumps(context)
            with pytest.raises(Invalid, match="grant or source is stale"):
                check_receipts(
                    original.root, state, NODE, [successful], complete=False, engine=True
                )
        with patch.dict(os.environ, {"TZ": "Pacific/Honolulu"}):
            with pytest.raises(Invalid, match="environment changed"):
                check_receipts(
                    original.root,
                    original.ledger.read(),
                    NODE,
                    [successful],
                    complete=False,
                    engine=True,
                )

    f = WorkflowFixture(request.addfinalizer)
    registered_fixture(f, producer)
    with patch.dict(os.environ, {"TZ": "Pacific/Honolulu"}):
        result = run_selected(f, expected_exit=1)
        state = f.ledger.read()
        assert result["result"] == expected
        record = state["executions"][result["execution_id"]]
        check_receipts(
            f.root,
            state,
            NODE,
            [result],
            complete=False,
            engine=True,
            require_pass=False,
        )
        if expected == "FAIL":
            assert record["selection"]["completed"] == 1
            assert record["error"] is None
        else:
            assert "missing FACTORY_TEST_SELECTION" in (record["error"] or "")


@pytest.mark.level("e2e")
def test_cli_caller_directory_does_not_invalidate_registered_cwd(
    request: pytest.FixtureRequest,
) -> None:
    f = WorkflowFixture(request.addfinalizer)
    registered_fixture(f, "valid")
    with patch.dict(os.environ, {"PWD": str(f.root), "OLDPWD": str(f.root.parent)}):
        result = run_selected(f, caller=f.root)
    assert result["result"] == "PASS"
    caller = f.root / "lib"
    with patch.dict(os.environ, {"PWD": str(caller), "OLDPWD": str(f.root)}):
        assert run_selected(f, caller=caller) == result
    assert check_starts(f) == ["focused"]
