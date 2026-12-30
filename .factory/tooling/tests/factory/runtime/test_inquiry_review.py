"""Final Review is inapplicable only to a clean explicit no-write inquiry."""

import hashlib
import json
import subprocess
from copy import deepcopy
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from factory.runtime import verifier
from factory.runtime.contracts import State
from factory.runtime.workflow_core import Invalid
from tests.factory.runtime.workflow_fixture import WorkflowFixture


def inquiry_state() -> State:
    return cast(
        State,
        {
            "final_review": {"launch": "auto", "base_sha": "base"},
            "graph": {
                "tasks": {"inspect": {"inquiry": "research", "required_checks": []}},
                "nodes": [{"id": "verifier", "task": "inspect", "stage": "review", "owns": []}],
            },
        },
    )


@pytest.mark.level("unit")
def test_only_explicit_no_write_auto_inquiry_skips_review() -> None:
    state = inquiry_state()
    with patch.object(verifier, "_inquiry_checkout_clean", return_value=True):
        assert verifier.accepted_review(Path("."), state, "verifier") == set()
        cases: list[State] = []
        implicit = deepcopy(state)
        implicit["graph"]["tasks"]["inspect"].pop("inquiry")
        cases.append(implicit)
        manual = deepcopy(state)
        manual["final_review"]["launch"] = "manual"
        cases.append(manual)
        writer = deepcopy(state)
        writer["graph"]["nodes"].append(
            cast(Any, {"id": "writer", "task": "inspect", "stage": "work", "owns": []})
        )
        cases.append(writer)
        owned = deepcopy(state)
        owned["graph"]["nodes"][0]["owns"] = ["changed"]
        cases.append(owned)
        scoped = deepcopy(state)
        scoped["graph"]["tasks"]["inspect"]["write_scope"] = ["changed"]
        cases.append(scoped)
        mixed = deepcopy(state)
        mixed["graph"]["tasks"]["other"] = cast(Any, {"required_checks": []})
        cases.append(mixed)
        generated = deepcopy(state)
        generated["graph"]["tasks"]["inspect"]["required_checks"] = cast(Any, [{"kind": "codegen"}])
        cases.append(generated)
        bound = deepcopy(state)
        bound["review_bindings"] = cast(Any, {"verifier": {}})
        cases.append(bound)
        for candidate in cases:
            with pytest.raises(Invalid, match="Synchronize the final Code Review"):
                verifier.accepted_review(Path("."), candidate, "verifier")
    with patch.object(verifier, "_inquiry_checkout_clean", return_value=False):
        with pytest.raises(Invalid, match="Inquiry checkout changed"):
            verifier.accepted_review(Path("."), state, "verifier")


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.mark.level("integration")
def test_inquiry_ledger_keeps_judge_checks_and_rechecks_checkout(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = WorkflowFixture(request.addfinalizer)
    f.enable_verifier()
    f.g = {
        "sources": {
            "request": {
                "text": "Inspect README.md startup.",
                "acceptance": [
                    {
                        "id": "AC-01",
                        "applies_to": "global",
                        "requirement": "Cite startup",
                        "verification": "Read README",
                    }
                ],
            }
        },
        "tasks": {
            "inspect": {
                "slice": "startup",
                "source": "request",
                "outcome": "Identify startup",
                "reason": "Find instructions",
                "risk": "low",
                "kind": "task",
                "inquiry": "research",
                "independent_review": False,
                "scope": ["README.md"],
                "depends_on": [],
                "acceptance_ids": ["AC-01"],
                "required_checks": [],
                "project_check_inputs": {},
            }
        },
        "nodes": [],
        "agents": {},
    }
    f.register_checks(
        {
            "id": "readme-nonempty",
            "kind": "static",
            "level": "slice",
            "method": "Read README",
            "execution": {
                "argv": ["test", "-s", "README.md"],
                "cwd": ".",
                "timeout_seconds": 10,
                "inputs": ["README.md"],
            },
        }
    )
    f.g["tasks"]["inspect"]["required_checks"].append(
        {
            "id": "inspect-readme",
            "category": "acceptance",
            "kind": "observation",
            "criteria": ["AC-01"],
            "method": "Read README",
            "assessor": "judge",
        }
    )
    monkeypatch.chdir(f.root)
    readme = f.root / "README.md"
    readme.write_text("# Demo\n\n## Startup\n\nRun make start.\n")
    git(f.root, "init", "-q", "-b", "main")
    git(f.root, "add", "lib", "README.md", "AGENTS.md", "fixture-project.yaml")
    git(
        f.root,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@invalid",
        "-c",
        "commit.gpgSign=false",
        "commit",
        "-qm",
        "base",
    )
    base = git(f.root, "rev-parse", "HEAD")
    state = f.init()
    f.start("explore-inspect")
    f.ledger.finish(
        "explore-inspect",
        f.report(
            "explore-inspect", stage_result="ANALYSIS_READY", summary="README startup: make start"
        ),
    )
    verified = f.verify("verify-inspect")
    assert verified["outcome"] == "PASS"
    f.start("review-inspect")
    obligation = next(
        c
        for c in state["graph"]["tasks"]["inspect"]["required_checks"]
        if c["id"] == "inspect-readme"
    )
    f.ledger.finish(
        "review-inspect",
        f.report(
            "review-inspect",
            stage_result="APPROVED",
            verdict="APPROVE",
            findings=[],
            checks=[{**obligation, "result": "PASS", "evidence": "README startup"}],
        ),
    )
    assert "verifier-inspect" in f.ledger.next_actions()["assignment_tickets"]
    f.start("verifier-inspect")
    packet = f.ledger.packet("verifier-inspect")
    assert "review_report" not in packet
    dependencies = packet["dependency_results"]
    receipts = dependencies["verify-inspect"]["verification_receipts"]
    assert receipts
    receipt = next(item for item in receipts if item["id"] == "readme-nonempty")
    assert receipt["result"] == "PASS"
    execution_id = receipt["execution_id"]
    assert execution_id == verified["receipts"]["readme-nonempty"]
    judge = dependencies["review-inspect"]["report"]
    assert judge["checks"]
    observation = next(item for item in judge["checks"] if item["id"] == "inspect-readme")
    assert observation["result"] == "PASS"
    assert observation["evidence"] == "README startup"
    assessments: dict[str, Any] = {
        key: {
            "source": row["source"],
            "status": "confirmed",
            "observation": "Read startup",
            "evidence": [execution_id, observation["evidence"]],
        }
        for key, row in packet["verifier_requirements"].items()
    }
    f.ledger.finish(
        "verifier-inspect", f.report("verifier-inspect", verifier_assessments=assessments)
    )
    late = f.root / "outside-scope"
    late.write_text("unexpected")
    with pytest.raises(Invalid):
        f.ledger.accept("accept-inspect")
    late.unlink()
    readme.write_text("unexpected")
    with pytest.raises(Invalid):
        f.ledger.accept("accept-inspect")
    git(f.root, "checkout", "--", "README.md")
    f.ledger.accept("accept-inspect")
    assert git(f.root, "rev-parse", "HEAD") == base
    assert not git(f.root, "status", "--porcelain", "--untracked-files=no")


@pytest.mark.level("integration")
def test_inquiry_rejects_all_git_changes(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "-b", "main")
    tracked = tmp_path / "tracked"
    tracked.write_text("base")
    git(tmp_path, "add", "tracked")
    git(
        tmp_path,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@invalid",
        "commit",
        "-qm",
        "base",
    )
    state = inquiry_state()
    state["final_review"]["base_sha"] = git(tmp_path, "rev-parse", "HEAD")
    assert verifier.accepted_review(tmp_path, state, "verifier") == set()
    memory = tmp_path / ".factory/memory"
    memory.mkdir(parents=True)
    (memory / "workflow.sqlite3").write_text("runtime")
    assert verifier.accepted_review(tmp_path, state, "verifier") == set()
    (memory / "unexpected").write_text("user data")
    with pytest.raises(Invalid):
        verifier.accepted_review(tmp_path, state, "verifier")
    (memory / "unexpected").unlink()
    tracked.write_text("changed")
    with pytest.raises(Invalid):
        verifier.accepted_review(tmp_path, state, "verifier")
    git(tmp_path, "restore", "--", "tracked")
    for flag in ("assume-unchanged", "skip-worktree"):
        git(tmp_path, "update-index", "--" + flag, "--", "tracked")
        tracked.write_text("hidden change")
        with pytest.raises(Invalid):
            verifier.accepted_review(tmp_path, state, "verifier")
        git(tmp_path, "update-index", "--no-" + flag, "--", "tracked")
        git(tmp_path, "restore", "--", "tracked")
    tracked.write_text("changed")
    git(tmp_path, "add", "tracked")
    with pytest.raises(Invalid):
        verifier.accepted_review(tmp_path, state, "verifier")
    git(tmp_path, "reset", "--hard", "-q", "HEAD")
    (tmp_path / "new").write_text("untracked")
    with pytest.raises(Invalid):
        verifier.accepted_review(tmp_path, state, "verifier")
    (tmp_path / "new").unlink()
    git(
        tmp_path,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@invalid",
        "commit",
        "--allow-empty",
        "-qm",
        "new head",
    )
    with pytest.raises(Invalid, match="Inquiry checkout changed"):
        verifier.accepted_review(tmp_path, state, "verifier")


@pytest.mark.level("integration")
@pytest.mark.parametrize("suffix", [".factory-check", ".filtered-make"])
@pytest.mark.parametrize("composite", [False, True])
def test_inquiry_accepts_only_owned_checker_reports(
    tmp_path: Path, suffix: str, composite: bool
) -> None:
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "tracked").write_text("base")
    git(tmp_path, "add", "tracked")
    git(
        tmp_path,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@invalid",
        "commit",
        "-qm",
        "base",
    )
    base = git(tmp_path, "rev-parse", "HEAD")
    state = inquiry_state()
    state["run_id"] = "run-fixture"
    output = ".factory/memory/history/run-fixture/checks/example.log"
    log = tmp_path / output
    log.parent.mkdir(parents=True)
    folder = log.with_suffix(suffix)
    folder.mkdir()
    stages = (
        ["lint", "typecheck", "imports", "yaml", "testcov", "test-installed"]
        if suffix == ".factory-check"
        else ["test"]
    )
    report = json.dumps({"stages": [{"stage": name} for name in stages]}).encode()
    (folder / "result.json").write_bytes(report)
    checksum = hashlib.sha256(report).hexdigest()
    marker = (
        "FACTORY_CHECK_REPORT "
        + json.dumps({"report": folder.name + "/result.json", "report_sha256": checksum})
        if suffix == ".factory-check"
        else "FACTORY_FILTERED_REPORT " + checksum
    )
    log.write_text(marker + "\n")
    spec = (
        {"runner": "factory-check"}
        if suffix == ".factory-check"
        else {"argv": ["make", "test", "TARGET=test.py"], "cwd": ".", "mode": "filtered"}
    )
    execution = cast(
        Any,
        {
            "output": output,
            "output_hash": hashlib.sha256(log.read_bytes()).hexdigest(),
            "spec": {"execution": spec},
            "status": "PASS",
        },
    )
    expected = {"result.json", *(name + ".log" for name in stages)}
    expected.update(name + ".xml" for name in stages if name.startswith("test"))
    expected.update(
        {"mypy-files.txt", "coverage.json"} if suffix == ".factory-check" else {"test.outcomes"}
    )
    for name in expected - {"result.json"}:
        (folder / name).write_text("checker output")
    state["executions"] = cast(Any, {"example": execution})
    if composite:
        execution["composite_parent"] = "parent"
        parent_output = ".factory/memory/history/run-fixture/checks/parent.log"
        (tmp_path / parent_output).write_text("parent")
        state["executions"]["parent"] = cast(
            Any,
            {
                "output": parent_output,
                "status": "PASS",
                "output_hash": "unused",
                "spec": {"execution": {"stages": ["child"]}},
                "composite_stages": [{"output": output}],
            },
        )
    allowed = verifier._inquiry_report_files(tmp_path, state, execution)
    assert allowed == {str((folder / name).relative_to(tmp_path)) for name in expected}
    assert verifier._inquiry_checkout_clean(tmp_path, base, state)
    (folder / "unrelated.md").write_text("unrelated")
    assert not verifier._inquiry_checkout_clean(tmp_path, base, state)
    (folder / "unrelated.md").unlink()
    log.write_text("changed")
    assert not verifier._inquiry_report_files(tmp_path, state, execution)
