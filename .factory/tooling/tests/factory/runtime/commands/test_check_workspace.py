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
from factory.project.profile_rules import required_checks, trusted_local_checks, validate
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
        {"refresh_input_mtime": []},
        {"refresh_input_mtime": ["not-pinned"]},
        {"system_info": []},
        {"system_info": ["other"]},
        {"system_info": ["cpu_brand", "cpu_brand"]},
        {"local_udp": True},
        {"local_services": True, "local_udp": False},
        {"local_services": True, "local_udp": 1},
        {"hide_checkout_and_home": True},
        {"hide_checkout_and_home": False, "writable": ["out"]},
        {"writable_parents": True},
        {"writable": ["out"], "writable_parents": False},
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


@pytest.mark.level("unit")
def test_report_contract_is_declared_by_the_project() -> None:
    policy = {"root": "artifacts", "suites": ["build", "run"], "tests": ["run"]}
    check: dict[str, Any] = dict(
        id="api",
        kind="tests",
        level="slice",
        method="run",
        execution=dict(BASE, result_format=policy),
    )
    gate = dict(id="checks", at=["implement.verify"], checks=[check])
    validate({"id": "backend", "gates": [gate]})
    for invalid in (
        "old-project",
        {"root": "reports", "suites": ["build"]},
        {**policy, "root": "../private"},
        {**policy, "suites": ["run", "run"]},
        {**policy, "tests": ["missing"]},
        {**policy, "aggregate": "both"},
        {**policy, "tests": ["build", "run"], "aggregate": "run"},
    ):
        check["execution"]["result_format"] = invalid
        with pytest.raises(ValueError):
            validate({"id": "backend", "gates": [gate]})
    with pytest.raises(ValueError):
        validate_execution({**BASE, "selection_files": True, "result_format": policy})


@pytest.mark.level("unit")
def test_check_defaults_only_cover_registered_physical_commands() -> None:
    check = dict(id="test", kind="static", level="slice", method="test", execution=BASE)
    baseline = {**check, "id": "baseline", "approval_action": "update-baseline"}
    gate = dict(
        id="checks",
        at=["code-review.complete"],
        checks=[
            check,
            baseline,
            {**check, "id": "private", "execution": {**BASE, "sandbox": {"writable": ["build"]}}},
            {
                **check,
                "id": "checker",
                "execution": {**BASE, "argv": ["make", "all"], "runner": "factory-check"},
            },
        ],
    )
    work = dict(id="setup", at=["implement.work"], checks=[{**check, "id": "work"}])
    profile = validate({"id": "example", "gates": [gate, work]})
    assert trusted_local_checks(profile) == {"test": check, "baseline": baseline}
    with pytest.raises(ValueError):
        validate({**profile, "local_checks": {"sandbox": "trusted-local"}})


@pytest.mark.level("unit")
@pytest.mark.parametrize("boundary", ["implement.verify", "code-review.complete"])
def test_review_cannot_reuse_an_inactive_local_command(boundary: str) -> None:
    extra = dict(id="build", method="build", kind="static", execution=BASE)
    check = {**extra, "level": "slice", "for": {"paths_any": ["src/main"]}}
    gate = dict(id="checks", at=[boundary], checks=[check])
    profile = validate({"id": "example", "gates": [gate]})
    request = {"scope_files": ["docs/index"], "additional_checks": [extra]}
    with pytest.raises(ValueError, match="Inapplicable registered"):
        review_checks(request, profile=profile)


@pytest.mark.level("integration")
def test_final_review_keeps_registered_permissions(request: pytest.FixtureRequest) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    fixture.enable_verifier()
    fixture.config["implement"] = {"review_launch": "disabled"}
    state = fixture.init()
    task = state["graph"]["tasks"]["label"]
    node = next(item for item in state["graph"]["nodes"] if item["id"] == "verifier-label")
    execution = {**BASE, "inputs": ["package.lock"]}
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
    definitions[0]["execution"] = {**execution, "sandbox": {"writable": ["build"]}}
    definitions[1]["after"] = ["slice"]
    definitions[1]["execution"] = {**execution, "sandbox": {"home": "isolated"}}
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
    assert accepted[0]["execution"]["sandbox"] == {"writable": ["build"]}
    assert accepted[1]["execution"]["sandbox"] == {"home": "isolated"}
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
            {"sandbox": {"local_services": True, "local_udp": True}},
            {"sandbox": {"system_info": ["cpu_brand"]}},
            {"sandbox": {"system_info": ["cpu_count"]}},
            {"sandbox": {"writable": ["out"], "hide_checkout_and_home": True}},
            {"sandbox": {"system_info": ["network_interfaces"]}},
            {"sandbox": {"writable": ["out"], "writable_parents": True}},
            {"inputs": ["lock"], "sandbox": {"refresh_input_mtime": ["lock"]}},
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
def test_refresh_only_pinned_private_file_time(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "project"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    manifest = root / "manifest"
    lock = root / "dependencies.lock"
    for path, stamp in ((lock, 100), (manifest, 200)):
        path.write_bytes(b"pinned")
        path.chmod(0o640)
        os.utime(path, (stamp, stamp))
    names = [lock.name, manifest.name]
    execution = validate_execution(
        {
            **BASE,
            "inputs": names,
            "sandbox": {"refresh_input_mtime": [lock.name]},
            "argv": ["/usr/bin/touch", lock.name],
        }
    )
    with check_workspace(root, root, execution["sandbox"], names) as view:
        assert isinstance(view, PrivateWorkspace)
        copied = view.cwd / lock.name
        stamp = copied.stat().st_mtime_ns
        assert stamp > manifest.stat().st_mtime_ns == (view.cwd / manifest.name).stat().st_mtime_ns
        assert copied.stat().st_mode == lock.stat().st_mode
        log = tmp_path / "log"
        result = run_project_process(execution, view.cwd, log, project_root=root, workspace=view)
        assert result["exit_code"] == 1 and "Operation not permitted" in log.read_text()
        assert copied.stat().st_mtime_ns == stamp and copied.read_bytes() == b"pinned"
    assert lock.stat().st_mtime == 100 and lock.read_bytes() == b"pinned"
    lock.unlink()
    with (
        pytest.raises(ValueError, match="regular"),
        check_workspace(root, root, execution["sandbox"], names),
    ):
        pytest.fail("cannot refresh a missing input")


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
@pytest.mark.parametrize("enabled", [False, True])
def test_private_build_permissions(tmp_path: Path, enabled: bool) -> None:
    root = tmp_path.resolve()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "app").mkdir()
    source = root / "app/input"
    source.write_text("sealed")
    code = """
import os, socket, sys
from pathlib import Path
enabled = sys.argv[1] == "True"
assert os.access("app", os.W_OK) == enabled
Path("app/build/output").touch()
for target in ("app/input", "app/other", sys.argv[2]):
    try: Path(target).write_text("forbidden")
    except PermissionError: pass
    else: raise AssertionError(target)
with socket.socket(type=socket.SOCK_DGRAM) as local:
    try: local.bind(("127.0.0.1", 0))
    except PermissionError:
        assert not enabled
    else:
        assert enabled
        local.settimeout(2)
        local.sendto(b"test", local.getsockname())
        assert local.recv(4) == b"test"
"""
    options: dict[str, object] = {"writable": ["app/build"], "local_services": True}
    if enabled:
        options.update(local_udp=True, writable_parents=True)
    execution = validate_execution(
        {
            **BASE,
            "argv": [sys.executable, "-c", code, str(enabled), str(source)],
            "sandbox": options,
        }
    )
    with check_workspace(root, root, execution["sandbox"], ["app/input"]) as view:
        assert isinstance(view, PrivateWorkspace)
        log = root / "log"
        result = run_project_process(execution, view.cwd, log, project_root=root, workspace=view)
        assert result["exit_code"] == 0, log.read_text()
        assert (view.cwd / "app/input").read_text() == "sealed"
    assert source.read_text() == "sealed" and not (root / "app/build").exists()


@pytest.mark.level("integration")
@macos
@pytest.mark.parametrize("reading", ["cpu_brand", "cpu_count", "network_interfaces"])
def test_declared_system_info_only(tmp_path: Path, reading: str) -> None:
    root = tmp_path.resolve()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    code = """
import ctypes as c, sys
lib = c.CDLL(None)
head = c.c_void_p()
found = lib.getifaddrs(c.byref(head)) == 0
if found:
    lib.freeifaddrs(head)
assert found == (sys.argv[1] == 'network_interfaces')
for key, name in [('cpu_brand', b'machdep.cpu.brand_string'), ('cpu_count', b'hw.ncpu')]:
    size = c.c_size_t()
    ok = lib.sysctlbyname(name, None, c.byref(size), None, 0) == 0
    assert ok == (sys.argv[1] == key)
"""
    execution = validate_execution(
        {
            **BASE,
            "argv": [sys.executable, "-c", code, reading],
            "sandbox": {"system_info": [reading]},
        }
    )
    with check_workspace(root, root, execution["sandbox"], []) as view:
        log = root / "out"
        result = run_project_process(execution, root, log, project_root=root, workspace=view)
        assert result["exit_code"] == 0, log.read_text()


@pytest.mark.level("integration")
@macos
def test_launch_requires_matching_workspace(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    with check_workspace(root, root, {"local_services": True}, []) as view:
        for index, options in enumerate(({}, {"sandbox": {"system_info": ["cpu_count"]}})):
            log = root / str(index)
            result = run_project_process(
                {**BASE, **options, "argv": ["/bin/echo", "started"]},
                root,
                log,
                project_root=root,
                workspace=view,
            )
            assert result["exit_code"] is None
            assert "differs from registered sandbox" in str(result["error"])
            assert "started" not in log.read_text()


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


PRIVATE_BUILD = {
    "writable": ["build"],
    "writable_parents": True,
    "local_services": True,
    "local_udp": True,
    "system_info": ["cpu_brand", "cpu_count", "network_interfaces"],
}


@pytest.mark.level("integration")
@macos
def test_private_host_reads_and_receipt(
    tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, home = tmp_path / "project", tmp_path / "developer"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    home.mkdir()
    (home / "marker").write_text("synthetic")
    monkeypatch.setenv("HOME", str(home))
    execution = {
        **BASE,
        "argv": [
            "/bin/sh",
            "-ec",
            'test "$(cat lib/example.dart)" = candidate; '
            'for file in "$@"; do if cat "$file" >/dev/null 2>&1; then exit 1; fi; done',
            "check",
            str(home / "marker"),
            str(root / "lib/example.dart"),
        ],
        "sandbox": {**PRIVATE_BUILD, "hide_checkout_and_home": True},
    }
    ledger = ready(root, request, tmp_path, execution=execution)
    outcome = verification.execute(ledger, verification.prepare(ledger, NODE, CHECK))
    assert outcome["result"] == "PASS"
    assert_receipt(ledger, outcome["execution_id"])
    monkeypatch.setenv("HOME", str(tmp_path / "replacement"))
    with pytest.raises(Invalid, match="environment changed"):
        assert_receipt(ledger, outcome["execution_id"])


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
            "result_format": {"root": "build/quality", "suites": ["analyze"]},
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
            "result_format": {"root": "build/quality", "suites": ["analyze"]},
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
@pytest.mark.parametrize("ran", [False, True])
def test_verify_test_exit(tmp_path: Path, request: pytest.FixtureRequest, ran: bool) -> None:
    root = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    code = """
import json
from datetime import UTC, datetime
from pathlib import Path
directory = Path("build/e2e/run").resolve()
directory.mkdir(parents=True)
report = dict(suite="smoke", phase="tests", scope="full", exit_code=1,
              started_at=datetime.now(UTC).isoformat(), completed_test_count=1, passed=0,
         skipped_test_count=0, errors=0, failures=1, event_stream_complete=True)
(directory / "summary.json").write_text(json.dumps(report))
print("FAIL suite=smoke scope=full report=" + str(directory))
raise SystemExit(1)
"""
    ledger = ready(
        root,
        request,
        tmp_path,
        kind="tests",
        execution={
            **BASE,
            "argv": [
                sys.executable,
                "-c",
                code if ran else "print('SDK unavailable'); raise SystemExit(65)",
            ],
            "sandbox": {"writable": ["build"]},
            "result_format": {"root": "build/e2e", "suites": ["smoke"], "tests": ["smoke"]},
        },
    )
    result = verification.execute(ledger, verification.prepare(ledger, NODE, CHECK))
    record = ledger.read()["executions"][result["execution_id"]]
    if ran:
        assert result["result"] == "FAIL" and record["result"]["exit_code"] == 1
        assert record["verification"][0]["counts"]["failures"] == 1
    else:
        assert result["result"] == "BLOCKED" and record["result"]["exit_code"] == 65
        assert "exited with code 65" in str(record["error"])
        assert "SDK unavailable" in command_worker.artifact(root, record, "").read_text()


@pytest.mark.level("integration")
@macos
@pytest.mark.parametrize("missing", ["home", "sdk"])
def test_missing_home_blocks_verify_before_launch(
    tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path.resolve()))
    policy: dict[str, object] = {"home": "prepared"}
    if missing == "sdk":
        (tmp_path / ".factory/check-homes/prepared").mkdir(parents=True)
        policy["home_links"] = {".tools/sdk": "versions/pinned"}
    root = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    ledger = ready(
        root,
        request,
        tmp_path,
        execution={
            **BASE,
            "argv": [sys.executable, "-c", "print('must not run')"],
            "sandbox": policy,
        },
    )
    result = verification.execute(ledger, verification.prepare(ledger, NODE, CHECK))
    assert result["result"] == "BLOCKED"
    record = ledger.read()["executions"][result["execution_id"]]
    log = command_worker.artifact(root, record, "").read_text()
    reason = "owner-provisioned" if missing == "home" else "Invalid private tool directory"
    assert reason in log and "must not run" not in log


class ReportCheck(CheckFixture):
    policy: object = {**PRIVATE_BUILD, "home": "sdk"}
    suites: tuple[str, ...] = ("analyze",)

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
            result_format={"root": "build/quality", "suites": list(self.suites)},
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
def test_review_enforces_the_project_suite_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class TwoStages(ReportCheck):
        policy = "trusted-local"
        suites = ("analyze", "second")

    monkeypatch.setenv("HOME", str(tmp_path.resolve()))
    fixture = TwoStages(tmp_path, overrides={"format": [sys.executable, "-c", REPORT]})
    check = fixture.run("check", "missing")
    assert check["status"] == "BLOCKED"
    assert receipt_errors(fixture.manifest, check) == []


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
