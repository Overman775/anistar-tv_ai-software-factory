"""Registered workspace capabilities, physical containment and sealed observations."""

import os
import subprocess
import sys
from contextlib import chdir
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from factory.checks.command import validate_execution
from factory.environment import ISOLATED_CONTROL, use_environment
from factory.isolated_runs.binding import Binding
from factory.project.profile_rules import required_checks, validate
from factory.project.project import review_snapshot
from factory.review import review_run
from factory.review.check_receipts import receipt_errors
from factory.review.command_execution import stale_evidence
from factory.review.protocol.plan import review_checks
from factory.runtime import command_worker, final_review, verification
from factory.runtime.commands.boundary import (
    BoundaryUnavailable,
    run_project_process,
    sandbox_command,
)
from factory.runtime.commands.conditions import VerificationEnvironment
from factory.runtime.commands.workspace import PrivateWorkspace, check_workspace, home_identity
from factory.runtime.transitions import checks
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid, atomic_json
from tests.factory.review.test_cycle_checks import CheckFixture
from tests.factory.runtime.commands.test_programmatic_verification import (
    CHECK,
    NODE,
    assert_receipt,
    ready,
)
from tests.factory.runtime.workflow_fixture import WorkflowFixture

macos = pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS Seatbelt")
local = pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"} or os.geteuid() == 0,
    reason="requires a personal Local user",
)
BASE = {"argv": ["tool"], "cwd": ".", "timeout_seconds": 10}


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    "sandbox",
    [
        {},
        "host",
        {"home": "../real"},
        {"home": "/tmp"},
        {"home_links": {"sdk": "cache"}},
        {"home": "tool", "home_links": {"sdk": "../cache"}},
        {"home": "tool", "home_links": {"sdk": "bin"}, "writable": ["SDK/lib"]},
        {"local_services": "true"},
        {"local_services": 1},
        {"local_services": False},
        {"writable": [""]},
        {"writable": ["."]},
        {"writable": ["../escape"]},
        {"writable": ["/tmp"]},
        {"writable": [".Git/objects"]},
        {"writable": [".factory/memory"]},
        {"writable": ["out", "out/sub"]},
        {"writable": ["out/", "out"]},
        {"writable_files": ["build/output"], "writable": ["build"]},
        {"writable_files": ["../file"]},
        {"writable_files": [".factory/history"]},
        {"env": {"HOME": "/"}},
    ],
)
def test_invalid_options(sandbox: object) -> None:
    with pytest.raises(ValueError):
        validate_execution({**BASE, "sandbox": sandbox})


@pytest.mark.level("unit")
@pytest.mark.parametrize("policy", [{"writable": ["build"]}, "trusted-local"])
def test_sandbox_requires_registered_physical_check(policy: object) -> None:
    execution = {**BASE, "sandbox": policy}
    for other in (
        {"runner": "factory-check", "argv": ["make", "all"]},
        {"outputs": ["product"]},
        {"stages": ["child"], "argv": []},
        {"mode": "update"},
        {"mode": "filtered", "argv": ["make", "test"]},
    ):
        with pytest.raises(ValueError, match="physical"):
            validate_execution({**execution, **other})
    check = dict(id="test", kind="tests", level="slice", method="test", execution=execution)
    gate = dict(id="tests", at=["implement.verify"], checks=[check])
    validate({"id": "project", "gates": [gate]})
    with pytest.raises(ValueError, match="registered Verify"):
        validate({"id": "project", "gates": [{**gate, "at": ["implement.work"]}]})


@pytest.mark.level("integration")
def test_final_review_keeps_registered_permissions(request: pytest.FixtureRequest) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    fixture.enable_verifier()
    fixture.config["implement"] = {"review_launch": "disabled"}
    state = fixture.init()
    task = state["graph"]["tasks"]["label"]
    node = next(item for item in state["graph"]["nodes"] if item["id"] == "verifier-label")
    execution = {**BASE, "sandbox": {"writable": ["build"]}, "inputs": ["package.lock"]}
    definitions: list[dict[str, Any]] = [
        {
            "id": level,
            "level": level,
            "method": "check",
            "kind": "static",
            "for": {"paths_any": task["scope"]},
            "execution": execution,
        }
        for level in ("slice", "final")
    ]
    definitions[1]["after"] = ["slice"]
    profile = validate(
        {
            "id": "profile",
            "gates": [{"id": "commands", "at": ["implement.verify"], "checks": definitions}],
        }
    )
    state["config"]["_project"]["data"] = profile
    task["required_checks"] = required_checks(profile, task, final=True)
    raw = final_review.request(state, node)
    raw["local_snapshot"] = {"observed": dict.fromkeys(raw["scope_files"])}
    raw["scope_files"] = []
    first = raw["additional_checks"][0]
    first["execution"]["inputs"] = ["package.lock", "script"]
    accepted = review_checks(raw, profile=profile)
    assert [check["id"] for check in accepted] == ["slice", "final"]
    assert accepted[0]["execution"] == first["execution"]
    assert accepted[1]["after"] == ["slice"]
    first["execution"]["sandbox"] = "trusted-local"
    with pytest.raises(ValueError, match="changes registered"):
        review_checks(raw, profile=profile)
    first["id"] = "invented"
    with pytest.raises(ValueError, match="require a registered"):
        review_checks(raw, profile=profile)


@pytest.mark.level("integration")
@macos
def test_conditions_distinguish_sandboxes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path.resolve()))
    observed = VerificationEnvironment(tmp_path)
    policies = [
        observed.conditions(tmp_path, validate_execution({**BASE, **extra}), launcher="tool")
        for extra in (
            {},
            {"sandbox": {"writable": ["out"]}},
            {"sandbox": {"local_services": True}},
            {"sandbox": {"home": "prepared"}},
        )
    ]
    assert len({str(p["boundary"]) for p in policies}) == len(policies)
    tool = tmp_path / ".factory/check-homes/prepared/bin/tool"
    tool.parent.mkdir(parents=True)
    for version in ("one", "two"):
        tool.write_text(version)
        current = VerificationEnvironment(tmp_path).conditions(
            tmp_path, validate_execution({**BASE, "sandbox": {"home": "prepared"}}), launcher="tool"
        )
        assert current != policies[-1]
        policies.append(current)


@pytest.mark.level("integration")
@macos
def test_home_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path.resolve()))
    seed = tmp_path / ".factory/check-homes/sdk"
    seed.mkdir(parents=True)
    link = seed / "current"
    link.symlink_to("one")
    initial = home_identity("sdk")
    assert initial != "unavailable"
    link.unlink()
    link.symlink_to("two")
    assert home_identity("sdk") != initial


@pytest.mark.level("integration")
@macos
def test_declared_check_inputs_cannot_be_silently_omitted(tmp_path: Path) -> None:
    root = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    private = "nested/.factory/module.py"
    (root / private).parent.mkdir(parents=True)
    (root / private).write_text("raise RuntimeError()")
    with (
        pytest.raises(ValueError, match="protected check input"),
        check_workspace(root, root, {"writable": ["build"]}, [private]),
    ):
        pytest.fail("a discovery check would miss a required file")
    with (
        pytest.raises(ValueError, match="overlaps pinned input"),
        check_workspace(root, root, {"writable": ["out"]}, ["OUT/deleted.py"]),
    ):
        pytest.fail("a deleted pinned file must stay deleted")


@pytest.mark.level("integration")
@macos
def test_launcher_must_match_original_path_and_bytes(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "project"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for path in ("first/check", "second/check"):
        launcher = root / path
        launcher.parent.mkdir()
        launcher.write_text("#!/bin/sh\nexit 0\n")
        launcher.chmod(0o755)
    with check_workspace(root, root, {"writable": ["build"]}, ["second/check"]) as view:
        assert isinstance(view, PrivateWorkspace)
        scratch = tmp_path.resolve() / "scratch"
        scratch.mkdir()
        sandbox_command(["./second/check"], view.cwd, scratch, workspace=view)
        with pytest.raises(BoundaryUnavailable, match="launcher differs"):
            sandbox_command(
                ["check"], view.cwd, scratch, env={"PATH": "first:second"}, workspace=view
            )
        (view.cwd / "second/check").write_text("#!/bin/sh\nexit 1\n")
        with pytest.raises(BoundaryUnavailable, match="launcher differs"):
            sandbox_command(["./second/check"], view.cwd, scratch, workspace=view)


@pytest.mark.level("integration")
@macos
def test_private_home_does_not_grant_network(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    execution = validate_execution(
        {
            **BASE,
            "argv": [
                sys.executable,
                "-c",
                """
import socket
with socket.socket() as server:
    try: server.bind(('127.0.0.1', 0))
    except PermissionError: pass
    else: raise AssertionError('implicit network permission')
""",
            ],
            "sandbox": {"writable": ["build"]},
        }
    )
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    with check_workspace(root, root, execution["sandbox"], []) as view:
        assert view is not None
        log = root / "output"
        result = run_project_process(execution, view.cwd, log, project_root=root, workspace=view)
        assert result["exit_code"] == 0, log.read_text()


@pytest.mark.level("integration")
@macos
def test_private_toolchain_and_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp_path = tmp_path.resolve()
    root = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PRIVATE_TEST_VARIABLE", "host")
    seed = tmp_path / ".factory/check-homes/sdk1"
    seed.mkdir(parents=True)
    (seed / "tools").mkdir()
    (seed / "tools/sdk").write_text("original")
    (root / "app").mkdir()
    (root / "app/source").write_text("base")
    subprocess.run(["git", "add", "app/source"], cwd=root, check=True)
    (root / "app/source").write_text("candidate")
    (root / "app/untracked").write_text("new")
    (root / "app/build").mkdir()
    (root / "app/build/old").touch()
    state = root / ".factory/memory"
    state.mkdir(parents=True)
    (state / "private").touch()
    code = """
import os, socket, subprocess, sys
from pathlib import Path
assert 'PRIVATE_TEST_VARIABLE' not in os.environ
assert Path('source').read_text() == 'candidate' and Path('untracked').read_text() == 'new'
assert not Path('build/old').exists()
sdk = Path('local/sdk')
assert sdk.resolve() == Path.home() / 'tools/sdk'
assert sdk.read_text() == 'original'
sdk.write_text('changed')
Path('build/log').write_text('written')
assert not Path('generated/file').exists()
Path('generated/file').write_text('generated')
for target in [Path('source'), Path(sys.argv[1]) / 'app/build/host', Path(sys.argv[2]), Path('generated/other')]:
    try: target.write_text('forbidden')
    except PermissionError: pass
    else: raise AssertionError(target)
try: (Path(sys.argv[1]) / '.factory/memory/private').read_bytes()
except PermissionError: pass
else: raise AssertionError('control state exposed')
with socket.socket() as server:
    server.bind(('127.0.0.1', 0))
    server.listen()
    with socket.create_connection(server.getsockname(), timeout=2) as client, server.accept()[0] as peer:
        client.sendall(b'local')
        assert peer.recv(5) == b'local'
with subprocess.Popen([sys.executable,'-c','import time;time.sleep(5)']) as child:
    child.terminate()
    assert child.wait(timeout=2) < 0
print('completed')
"""
    execution = validate_execution(
        {
            **BASE,
            "cwd": "app",
            "argv": [sys.executable, "-c", code, str(root), str(seed / "tools/sdk")],
            "sandbox": {
                "home": "sdk1",
                "home_links": {"app/local": "tools"},
                "writable": ["app/build"],
                "writable_files": ["app/generated/file"],
                "local_services": True,
            },
        }
    )
    log = tmp_path / "output"
    with check_workspace(root, root / "app", execution["sandbox"], ["app/untracked"]) as view:
        assert isinstance(view, PrivateWorkspace)
        result = run_project_process(execution, view.cwd, log, project_root=root, workspace=view)
        assert result == {"exit_code": 0, "error": None}, log.read_text()
        assert (view.cwd / "build/log").read_text() == "written"
        assert (view.cwd / "generated/file").read_text() == "generated"
    assert not view.home.exists() and not view.cwd.exists()
    assert log.read_text().strip() == "completed"
    assert (seed / "tools/sdk").read_text() == "original"
    assert (root / "app/source").read_text() == "candidate"
    assert not (root / "app/build/host").exists()
    assert not (root / "app/generated").exists()
    for opts in ({"writable": ["app"]}, {"home": "missing"}, {"writable_files": ["app/source"]}):
        with (
            pytest.raises((ValueError, OSError)),
            check_workspace(
                root, root, validate_execution({**BASE, "sandbox": opts})["sandbox"], []
            ),
        ):
            pytest.fail("must refuse before execution")


REPORT = """
import json
from datetime import datetime, timezone
from pathlib import Path
directory = Path('build/quality/run').resolve()
directory.mkdir(parents=True)
report = dict(suite='analyze',scope='full',phase='analyze',exit_code=0,
              started_at=datetime.now(timezone.utc).isoformat())
(directory/'summary.json').write_text(json.dumps(report))
print('OK suite=analyze scope=full report=' + str(directory))
"""


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    "policy",
    [
        pytest.param({"writable": ["build"]}, marks=macos),
        pytest.param("trusted-local", marks=local),
    ],
)
@pytest.mark.parametrize("stale", [False, True])
def test_verify_registered_reports(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    stale: bool,
    policy: object,
) -> None:
    root = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    code = (
        REPORT.replace("datetime.now(timezone.utc)", "datetime.fromtimestamp(0,timezone.utc)")
        if stale
        else REPORT
    )
    home = tmp_path / "developer"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FACTORY_TEST_HOST_TOKEN", "synthetic")
    if policy == "trusted-local":
        (home / "tool").write_text("ready")
        code = (
            """
import os
from pathlib import Path
assert "FACTORY_TEST_HOST_TOKEN" not in os.environ
assert (Path.home() / "tool").read_text() == "ready"
(Path.home() / "cache").write_text("built")
"""
            + code
        )
    ledger = ready(
        root,
        request,
        tmp_path,
        execution={
            **BASE,
            "argv": [sys.executable, "-c", code],
            "result_format": "anistar-quality",
            "sandbox": policy,
        },
    )
    operation = verification.prepare(ledger, NODE, CHECK)
    result = verification.execute(ledger, operation)
    record = ledger.read()["executions"][result["execution_id"]]
    assert result["result"] == ("BLOCKED" if stale else "PASS"), (
        record.get("error"),
        command_worker.artifact(root, record, "").read_text(),
    )
    assert (root / "build").exists() == (policy == "trusted-local")
    assert (home / "cache").exists() == (policy == "trusted-local")
    assert verification.execute(Ledger(root), operation) == result
    if not stale:
        assert_receipt(ledger, result["execution_id"])


@pytest.mark.level("integration")
@local
def test_managed_source_cannot_launch_direct_verify(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.delenv(ISOLATED_CONTROL, raising=False)
    ledger = ready(
        root,
        request,
        tmp_path,
        execution={
            **BASE,
            "argv": ["/usr/bin/touch", "unexpected"],
            "sandbox": "trusted-local",
        },
    )
    receiver = tmp_path / "receiver"
    receiver.mkdir()
    atomic_json(
        receiver / "start.json",
        Binding(
            run_id=ledger.read()["run_id"],
            workspace=str(root),
            config_path=".factory/project.yaml",
            task="fixture",
            mode="worktree",
        ).model_dump(mode="json"),
    )
    with use_environment({ISOLATED_CONTROL: str(receiver)}):
        result = verification.execute(ledger, verification.prepare(ledger, NODE, CHECK))
    assert not (root / "unexpected").exists()
    assert result["result"] == "BLOCKED"
    record = ledger.read()["executions"][result["execution_id"]]
    assert "direct invocation" in str(record.get("error"))


@pytest.mark.level("integration")
@macos
@pytest.mark.parametrize("change", ["ctime", "content", "permissions"])
def test_verify_reconciles_private_toolchain(
    tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path.resolve()))
    stamp = tmp_path / ".factory/check-homes/sdk/engine.stamp"
    stamp.parent.mkdir(parents=True)
    stamp.write_text("one")
    root = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    code = "from pathlib import Path\nassert (Path.home() / 'engine.stamp').read_text() == 'one'\n"
    ledger = ready(
        root,
        request,
        tmp_path,
        execution={
            **BASE,
            "argv": [sys.executable, "-c", code + REPORT],
            "result_format": "anistar-quality",
            "sandbox": {"home": "sdk", "writable": ["build"]},
        },
    )
    operation = verification.prepare(ledger, NODE, CHECK)
    # Pause only the caller after the real worker has captured a passing private report.
    with (
        patch.object(checks, "reconcile_check", side_effect=InterruptedError),
        pytest.raises(InterruptedError),
    ):
        verification.execute(ledger, operation)
    (rid,) = ledger.read()["executions"]
    before = stamp.stat()
    if change == "content":
        stamp.write_text("two")
        os.utime(stamp, ns=(before.st_atime_ns, before.st_mtime_ns))
    else:
        stamp.chmod(before.st_mode ^ 0o100)
        if change == "ctime":
            stamp.chmod(before.st_mode)
    assert stamp.stat().st_ctime_ns != before.st_ctime_ns
    assert stamp.stat().st_mtime_ns == before.st_mtime_ns
    outcome = checks.reconcile_check(Ledger(root), rid)
    record = ledger.read()["executions"][rid]
    assert record["verification"][0]["result"] == "PASS"
    if change == "ctime":
        assert outcome["result"] == "PASS", record.get("error")
        assert_receipt(Ledger(root), rid)
        stamp.write_text("two")
        os.utime(stamp, ns=(before.st_atime_ns, before.st_mtime_ns))
        with pytest.raises(Invalid, match="environment changed"):
            assert_receipt(Ledger(root), rid)
    else:
        assert outcome["result"] == "BLOCKED"
        assert record["error"] == "Verification environment changed"


@pytest.mark.level("integration")
@macos
def test_missing_home_blocks_verify_before_launch(
    tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path.resolve()))
    root = tmp_path / "project"
    root.mkdir()
    ledger = ready(
        root,
        request,
        tmp_path,
        execution={
            **BASE,
            "argv": [sys.executable, "-c", "print('must not run')"],
            "sandbox": {"home": "missing"},
        },
    )
    result = verification.execute(ledger, verification.prepare(ledger, NODE, CHECK))
    assert result["result"] == "BLOCKED"
    record = ledger.read()["executions"][result["execution_id"]]
    log = command_worker.artifact(root, record, "").read_text()
    assert "owner-provisioned" in log and "must not run" not in log


class ReportCheck(CheckFixture):
    policy: object = {"home": "sdk", "writable": ["build"]}

    def _declarations(
        self,
        zero: bool,
        scenario: str,
        overrides: dict[str, list[str]],
        timeout: int,
    ) -> list[dict[str, Any]]:
        checks = super()._declarations(zero, scenario, overrides, timeout)
        checks[1]["execution"].update(
            sandbox=self.policy,
            result_format="anistar-quality",
        )
        return checks


@pytest.mark.level("integration")
@macos
def test_invalid_template_finishes_unstarted_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path.resolve()))
    seed = tmp_path / ".factory/check-homes/sdk"
    seed.mkdir(parents=True)
    os.mkfifo(seed / "pipe")
    fixture = ReportCheck(tmp_path)
    with chdir(fixture.root):
        fixture.use_mode("feature")
        raw = dict(fixture.manifest)
        raw["project_policy"] = review_snapshot(fixture.root, fixture.candidate.base_sha)
        run = review_run.initialize_request(raw, "template")["run_id"]
        review_run.check(run, "check", "invalid-home")
        facts = review_run.record(run).state.facts
        assert not facts.get("executing")
        stage = facts["checks"]["check"][-1]["stages"][0]
        assert stage["status"] == "BLOCKED" and stage["launched"] is False
        assert "Unsupported check home entry" in stage["reason"]
        assert not fixture.commands.runs()


@pytest.mark.level("integration")
@macos
def test_review_private_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path.resolve()))
    tool = tmp_path / ".factory/check-homes/sdk/tool"
    tool.parent.mkdir(parents=True)
    tool.write_text("one")

    fixture = ReportCheck(tmp_path, overrides={"format": [sys.executable, "-c", REPORT]})
    check = fixture.run("check", "private")
    assert check["status"] == "PASS", check["stages"]
    assert check["stages"][0]["observations"][0]["id"] == "analyze"
    assert receipt_errors(fixture.manifest, check) == []
    assert not (fixture.root / "build").exists()
    assert fixture.run("check", "private") == check
    before = tool.stat()
    tool.chmod(before.st_mode)
    assert not stale_evidence(fixture.root, fixture.manifest, None, {"check": check})
    tool.write_text("two")
    os.utime(tool, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert "check" in stale_evidence(fixture.root, fixture.manifest, None, {"check": check})


@pytest.mark.level("integration")
@local
def test_review_trusted_local_binds_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class LocalCheck(ReportCheck):
        policy = "trusted-local"

    monkeypatch.setenv("HOME", str(tmp_path.resolve()))
    fixture = LocalCheck(tmp_path, overrides={"format": [sys.executable, "-c", REPORT]})
    check = fixture.run("check", "local")
    assert check["status"] == "PASS", check["stages"]
    assert (fixture.root / "build/quality/run/summary.json").is_file()
    assert receipt_errors(fixture.manifest, check) == []
    monkeypatch.setenv("HOME", str(fixture.root))
    assert "check" in stale_evidence(fixture.root, fixture.manifest, None, {"check": check})
