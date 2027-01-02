"""Execute engine-owned commands from the durable Ledger with the real worker."""

import json
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from time import monotonic, sleep
from typing import Literal
from unittest.mock import patch

import pytest

from devtools.subject import CHECKOUT, Subject, prepared_subject
from factory.runtime import command_worker, verification
from factory.runtime.commands.evidence import check_output, check_receipts
from factory.runtime.commands.execution import CheckExecution
from factory.runtime.contracts import CommandResult, ExecutionReceipt, PendingCheck
from factory.runtime.run_journal import RunJournal
from factory.runtime.scheduling.orchestrator_graph import assignment_ticket
from factory.runtime.transitions import checks
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import Invalid
from tests.factory.project.test_local_config import installation_at
from tests.factory.runtime.workflow_fixture import WorkflowFixture

FILE = "src/.factory/tooling/tests/test_engine_probe.py"
TEST = f"{FILE}::test_right"
NODE = "verify-label"
CHECK = "engine-probe"
pytestmark = pytest.mark.level("integration")


@pytest.fixture
def checker(tmp_path: Path) -> Iterator[Path]:
    with prepared_subject(Subject(CHECKOUT, explicit=True), tmp_path) as (subject, _):
        shutil.copy2(CHECKOUT / "pytest.ini", subject.checkout / "pytest.ini")
        makefile = subject.checkout / "Makefile"
        original = makefile.read_bytes()
        try:
            yield subject.checkout
        finally:
            makefile.write_bytes(original)
            (subject.checkout / FILE).unlink(missing_ok=True)


def ready(
    root: Path,
    request: pytest.FixtureRequest,
    temporary: Path,
    *,
    execution: dict[str, object] | None = None,
    kind: Literal["static", "tests"] = "static",
    children: tuple[dict[str, object], ...] = (),
    reserve: bool = True,
    approval: dict[str, str] | None = None,
    risk: Literal["low", "high"] = "low",
) -> Ledger:
    f = WorkflowFixture(request.addfinalizer)
    installation = installation_at(temporary / "install")
    (root / "lib").mkdir()
    (root / "lib/example.dart").write_text("candidate")
    (root / "AGENTS.md").write_text("Disposable verification fixture.")
    label = f.g["tasks"]["label"]
    label["risk"] = risk
    label["required_checks"][0].pop("execution")
    label["required_checks"][0]["kind"] = "observation"
    label["required_checks"][0]["category"] = "acceptance"
    label["required_checks"][0]["assessor"] = "judge"
    root.joinpath(".factory").mkdir(exist_ok=True)
    profile = root / ".factory/project.yaml"
    profile.write_text(
        json.dumps(
            {
                "factory": "current",
                "id": "engine-fixture",
                "gates": [
                    {
                        "id": "engine-checks",
                        "at": ["implement.verify"],
                        "checks": [
                            {
                                "id": CHECK,
                                "kind": "tests" if execution is None else kind,
                                "level": "slice",
                                "method": "Check the selected behavior",
                                **(approval or {}),
                                "execution": (
                                    {
                                        "argv": [
                                            "make",
                                            "test",
                                            "JOBS=1",
                                            f"TARGET={TEST}",
                                        ],
                                        "cwd": ".",
                                        "timeout_seconds": 30,
                                        "inputs": [FILE],
                                        "mode": "filtered",
                                        "selection_files": True,
                                    }
                                    if execution is None
                                    else execution
                                ),
                            },
                            *children,
                        ],
                    }
                ],
            }
        )
    )
    f.root, f.ledger = root, Ledger(root)
    f.config = load_config(
        installation.method / "factory.yaml", installation=installation, workspace_root=root
    )
    f.config["_defaults"].pop("verifier", None)
    f.config.pop("implement", None)
    f.g.update(agents={}, nodes=[])
    label["write_scope"] = label["scope"]
    label["project_check_inputs"] = {}
    f.init()
    f.start("work-label")
    f.ledger.finish("work-label", f.report("work-label"))
    if reserve:
        advance_attempt(f.ledger)
    return f.ledger


def advance_attempt(ledger: Ledger) -> None:
    # V6 owns scheduling. Persist the scheduler's attempt identity without
    # a profile, model, worker reservation or prompt.
    with ledger.locked(wait=True):
        state = ledger.read()
        attempt = state["nodes"][NODE]["attempt"] + 1
        state["nodes"][NODE] = {
            "status": "running",
            "attempt": attempt,
            "dispatch_id": assignment_ticket(state["run_id"], state["revision"], NODE, attempt),
        }
        ledger.save(state, "verification_fixture", node=NODE)


def probe(root: Path, expected: int) -> None:
    (root / FILE).write_text(
        """
import pytest

pytestmark = pytest.mark.level("unit")

@pytest.mark.parametrize("value", [1])
def test_right(value):
    assert value == EXPECTED

def test_other():
    assert False
""".lstrip().replace("EXPECTED", str(expected))
    )


def assert_receipt(ledger: Ledger, execution_id: str) -> None:
    state = ledger.read()
    receipt = state["executions"][execution_id]
    check_receipts(
        ledger.root,
        state,
        NODE,
        [receipt["result"]],
        complete=False,
        require_pass=False,
        engine=True,
    )


def test_selected_red_green_and_reopen(
    checker: Path, request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    probe(checker, 2)
    ledger = ready(checker, request, tmp_path)
    red_op = verification.prepare(ledger, NODE, CHECK)
    red = verification.execute(ledger, red_op)
    assert red["result"] == "FAIL"
    reopened = Ledger(checker)
    assert verification.execute(reopened, red_op) == red
    assert_receipt(reopened, red["execution_id"])
    red_state = reopened.read()
    receipt = red_state["executions"][red["execution_id"]]
    assert receipt["selection"]["tests"] == [TEST + "[1]"]
    assert "assert 1 == 2" in command_worker.artifact(checker, receipt, "").read_text()

    receipt["verification"][0]["result"] = "PASS"
    with pytest.raises(Invalid, match="failing stage"):
        check_output(checker, red_state, receipt)

    probe(checker, 1)
    with pytest.raises(Invalid, match="inputs changed"):
        verification.execute(reopened, red_op)
    advance_attempt(reopened)
    green_op = verification.prepare(reopened, NODE, CHECK)
    with pytest.raises(Invalid, match="stale run or attempt"):
        verification.execute(reopened, red_op)
    with (
        patch.object(checks, "reconcile_check", side_effect=InterruptedError("lost caller")),
        pytest.raises(InterruptedError, match="lost caller"),
    ):
        verification.execute(reopened, green_op)
    reopened = Ledger(checker)
    state = reopened.read()
    returned = [r for r in state["executions"].values() if r["status"] == "RUNNING"]
    assert len(returned) == 1 and returned[0]["process_facts"]["stages"]
    assert verification.prepare(reopened, NODE, CHECK) == green_op
    with patch.object(command_worker, "launch", side_effect=AssertionError("duplicate")):
        green = verification.execute(reopened, green_op)
        assert green["result"] == "PASS"
        assert verification.execute(reopened, green_op) == green
    assert_receipt(reopened, green["execution_id"])
    state = reopened.read()
    assert state["executions"][green["execution_id"]]["selection"] == {
        "mode": "filtered",
        "selected": 1,
        "completed": 1,
        "files": [FILE],
        "tests": [TEST + "[1]"],
        "skipped": 0,
        "skipped_tests": [],
    }
    assert [
        event["execution_id"] for event in state["events"] if event["event"] == "check_process"
    ] == [
        red["execution_id"],
        green["execution_id"],
    ]
    with pytest.raises(Invalid, match="model assignment"):
        reopened.run_check(NODE, CHECK)
    with pytest.raises(Invalid, match="result changed"):
        forged = state["executions"][green["execution_id"]]["result"].copy()
        forged["exit_code"] = 42
        check_receipts(checker, state, NODE, [forged], complete=False, engine=True)
    stripped = reopened.read()
    stripped["executions"][green["execution_id"]].pop("verification")
    with pytest.raises(Invalid, match="Filtered Make.*evidence"):
        check_receipts(checker, stripped, NODE, [green], complete=False, engine=True)
    changed = reopened.read()
    altered = changed["executions"][green["execution_id"]]
    altered["verification"][0]["counts"]["selected"] = 7
    with pytest.raises(Invalid, match="inconsistent"):
        check_output(checker, changed, altered)
    green_record = state["executions"][green["execution_id"]]
    assert "process_facts" not in receipt and "process_facts" not in green_record
    retained = command_worker.artifact(checker, green_record, "").with_suffix(".filtered-make")
    report = retained / "result.json"
    report.write_text(report.read_text() + "\n")
    with pytest.raises(Invalid, match="Filtered Make report missing or changed"):
        verification.execute(Ledger(checker), green_op)


@pytest.mark.parametrize("fault", ["wrong", "missing"])
def test_filtered_make_incomplete_evidence_stays_blocked(
    checker: Path, request: pytest.FixtureRequest, tmp_path: Path, fault: str
) -> None:
    probe(checker, 1)
    ledger = ready(checker, request, tmp_path)
    makefile = checker / "Makefile"
    original = makefile.read_text()
    if fault == "wrong":
        makefile.write_text(f"override TARGET := {FILE}::test_other\n" + original)
    else:
        makefile.write_text(f"test:\n\t./src/.factory/.venv/bin/python -m pytest -q {TEST}\n")
    operation = verification.prepare(ledger, NODE, CHECK)
    result = verification.execute(ledger, operation)
    assert result["result"] == "BLOCKED"
    assert result["exit_code"] == (2 if fault == "wrong" else 0)
    assert verification.execute(Ledger(checker), operation) == result
    error = ledger.read()["executions"][result["execution_id"]]["error"]
    assert error and ("selection" in error.lower() or "report" in error.lower())


def test_timeout_remains_technical_and_retains_both_streams(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    root = tmp_path / "work"
    root.mkdir()
    ledger = ready(
        root,
        request,
        tmp_path,
        execution={
            "argv": [
                sys.executable,
                "-c",
                "import sys,time; print('stdout-ready', flush=True); "
                "print('stderr-ready', file=sys.stderr, flush=True); time.sleep(20)",
            ],
            "cwd": ".",
            "timeout_seconds": 2,
        },
    )
    operation = verification.prepare(ledger, NODE, CHECK)
    result = verification.execute(ledger, operation)
    assert result["result"] == "BLOCKED"
    assert verification.execute(Ledger(root), operation) == result
    record = ledger.read()["executions"][result["execution_id"]]
    assert "timed out" in (record["error"] or "").lower()
    log = command_worker.artifact(root, record, "").read_text()
    assert "stdout-ready" in log and "stderr-ready" in log


@pytest.mark.parametrize("interrupted", [False, True])
def test_reopened_pending_worker_retains_single_effect(
    request: pytest.FixtureRequest, tmp_path: Path, interrupted: bool
) -> None:
    root = tmp_path / "work"
    root.mkdir()
    code = (
        "from pathlib import Path\nimport time\nprint('one-start', flush=True)\n"
        "while not Path('release-probe').is_file(): time.sleep(0.02)\n"
        "print('one-finish', flush=True)\n"
    )
    ledger = ready(
        root,
        request,
        tmp_path,
        execution={"argv": [sys.executable, "-c", code], "cwd": ".", "timeout_seconds": 15},
    )
    operation = verification.prepare(ledger, NODE, CHECK)
    rid = CheckExecution.request_key(
        operation.run_id, NODE, operation.dispatch_id, "engine:" + CHECK
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending_worker = pool.submit(verification.execute, ledger, operation)
        try:
            deadline = monotonic() + 10
            while monotonic() < deadline:
                record = ledger.read().get("executions", {}).get(rid)
                if record:
                    log = command_worker.artifact(root, record, "")
                    if log.is_file() and log.read_text() == "one-start\n":
                        break
                sleep(0.02)
            else:
                pytest.fail("Physical worker did not start")
            with patch.object(command_worker, "launch", side_effect=AssertionError("duplicate")):
                assert verification.execute(Ledger(root), operation)["result"] == "RUNNING"
            if interrupted:
                assert record
                os.killpg(record["owner"]["process_group"], signal.SIGKILL)
        finally:
            (root / "release-probe").touch()
        result = pending_worker.result(timeout=10)
    reopened = Ledger(root)
    assert verification.execute(reopened, operation) == result
    assert result["result"] == ("BLOCKED" if interrupted else "PASS")
    assert log.read_text() == ("one-start\n" if interrupted else "one-start\none-finish\n")


def test_stale_or_revoked_operation_reserves_no_command(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "work"
    root.mkdir()
    ledger = ready(
        root,
        request,
        tmp_path,
        execution={
            "argv": [sys.executable, "-c", "print('would execute')"],
            "cwd": ".",
            "timeout_seconds": 5,
        },
    )
    operation = verification.prepare(ledger, NODE, CHECK)
    with patch.object(command_worker, "launch", side_effect=AssertionError("unauthorized")):
        with pytest.raises(Invalid, match="Unknown assigned command"):
            verification.execute(ledger, replace(operation, check_id="arbitrary"))
        with pytest.raises(Invalid, match="grant changed"):
            verification.execute(ledger, replace(operation, grant="forged"))
        with monkeypatch.context() as environment:
            environment.setenv("TZ", "Etc/GMT+11")
            with pytest.raises(Invalid, match="inputs, environment or grant changed"):
                verification.execute(ledger, operation)
        (root / "lib/example.dart").write_text("modified candidate")
        with pytest.raises(Invalid, match="inputs, environment or grant changed"):
            verification.execute(ledger, operation)
        with ledger.locked(wait=True):
            state = ledger.read()
            state["pause_reason"] = "Owner paused this fixture"
            ledger.save(state, "verification_fixture", node=NODE)
        with pytest.raises(Invalid, match="Run is not available"):
            verification.execute(ledger, operation)
    assert not ledger.read().get("executions")


@pytest.mark.parametrize("fault", ["preparation", "spawn", "early-exit", "unknown"])
def test_supervisor_without_owner_distinguishes_known_exit_from_lost_caller(
    request: pytest.FixtureRequest, tmp_path: Path, fault: str
) -> None:
    root = tmp_path / "work"
    root.mkdir()
    ledger = ready(
        root,
        request,
        tmp_path,
        execution={
            "argv": [sys.executable, "-c", "raise AssertionError('must not run')"],
            "cwd": ".",
            "timeout_seconds": 3,
        },
    )
    operation = verification.prepare(ledger, NODE, CHECK)
    real_launch = command_worker.launch

    def launch(root: Path, execution_id: str, record: ExecutionReceipt) -> subprocess.Popen[bytes]:
        if fault == "preparation":
            with patch.object(
                command_worker,
                "project_store",
                side_effect=Invalid("Check worker workspace differs from its binding"),
            ):
                return real_launch(root, execution_id, record)
        if fault == "spawn":
            with patch.object(subprocess, "Popen", side_effect=OSError("synthetic spawn refused")):
                return real_launch(root, execution_id, record)
        if fault == "unknown":
            with (
                patch.object(command_worker, "artifact") as artifact,
                patch.object(subprocess, "Popen") as spawned,
            ):
                artifact.return_value.open.return_value.__exit__.side_effect = OSError(
                    "lost acknowledgement after spawn"
                )
                try:
                    return real_launch(root, execution_id, record)
                finally:
                    spawned.assert_called_once()
        return subprocess.Popen([sys.executable, "-c", "raise SystemExit(17)"])

    with patch.object(command_worker, "launch", side_effect=launch) as launched:
        if fault == "unknown":
            with pytest.raises(RuntimeError, match="start acknowledgement was lost"):
                verification.execute(ledger, operation)
        else:
            result = verification.execute(ledger, operation)
            assert result["result"] == "BLOCKED"
        reopened = Ledger(root)
        replay = verification.execute(reopened, operation)
        assert launched.call_count == 1
    record = reopened.read()["executions"][replay["execution_id"]]
    assert "owner" not in record
    if fault == "unknown":
        assert replay["result"] == "RUNNING"
        assert replay["execution_id"] in reopened.active_commands(reopened.read())
        assert (
            reopened.reconcile_check(replay["execution_id"], abandon_unstarted=True)["result"]
            == "BLOCKED"
        )
    else:
        assert replay == result
        expected = {
            "preparation": "Check worker workspace differs from its binding",
            "spawn": "synthetic spawn refused",
            "early-exit": "exited before claiming ownership (exit 17)",
        }[fault]
        assert expected in (record["error"] or "")
        assert not reopened.active_commands(reopened.read())
        assert expected in (root / record["output"]).read_text()
        verdict = reopened.verify(NODE, operation.dispatch_id)
        assert verdict.get("outcome") == "BLOCKED"
        sealed = reopened.read()["nodes"][NODE]["engine_verification"]
        assert expected in sealed["blockers"][CHECK]


@pytest.mark.parametrize("fault", [None, "missing", "changed"])
def test_composite_requires_each_real_child_receipt_on_reopen(
    request: pytest.FixtureRequest, tmp_path: Path, fault: str | None
) -> None:
    root = tmp_path / "work"
    root.mkdir()
    child_id = "physical-child"
    ledger = ready(
        root,
        request,
        tmp_path,
        execution={"argv": [], "cwd": ".", "timeout_seconds": 3, "stages": [child_id]},
        children=(
            {
                "id": child_id,
                "kind": "static",
                "level": "slice",
                "method": "Observe the child",
                "execution": {
                    "argv": [sys.executable, "-c", "print('physical-child ran')"],
                    "cwd": ".",
                    "timeout_seconds": 3,
                    "mode": "full",
                },
            },
        ),
    )
    operation = verification.prepare(ledger, NODE, CHECK)
    reconciler = checks.reconcile_check

    def reconcile(journal: RunJournal, rid: str) -> CommandResult | PendingCheck:
        record = journal.read()["executions"][rid]
        child = record["composite_stages"][0]
        log = root / child["output"]
        assert log.read_text() == "physical-child ran\n"
        if fault == "missing":
            log.unlink()
        elif fault == "changed":
            log.write_text("changed after supervisor exit")
        return reconciler(journal, rid)

    with patch.object(checks, "reconcile_check", side_effect=reconcile):
        parent = verification.execute(ledger, operation)
    reopened = Ledger(root)
    assert verification.execute(reopened, operation) == parent
    parent_result, child_result = reopened.check_results(parent["execution_id"])
    state = reopened.read()
    parent_record = state["executions"][parent["execution_id"]]
    child_record = state["executions"][child_result["execution_id"]]
    assert parent_result == parent and parent["result"] == child_result["result"]
    if fault is None:
        assert parent["result"] == "PASS"
        assert parent_record["output_hash"] != child_record["output_hash"]
        grant = child_record.pop("engine_grant")
        for result in (parent_result, child_result):
            with pytest.raises(Invalid, match="composite"):
                check_receipts(root, state, NODE, [result], complete=False, engine=True)
        child_record["engine_grant"] = grant
        (root / child_record["output"]).unlink()
        with pytest.raises(Invalid, match="Runner output missing or changed"):
            verification.execute(reopened, operation)
    else:
        assert parent["result"] == "BLOCKED"
        assert "output_hash" not in child_record
        assert f"Composite stage {child_id}" in (parent_record["error"] or "")
        assert "missing or changed before reconciliation" in (child_record["error"] or "")
