"""Exercise the stock process boundary against disposable files and Git worktrees."""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from examples.example_workflow import proposal as example_proposal

from factory.checks.factory_check import retain_report
from factory.database.sqlite.adapter import storage_file, use_project_store
from factory.database.sqlite.isolated_run_registry import Registry
from factory.environment import use_environment
from factory.isolated_runs import receiver_driver, receiver_lifecycle
from factory.isolated_runs.binding import CONTROL, Lease, read_binding
from factory.isolated_runs.environment import Environment
from factory.isolated_runs.host import Host
from factory.isolated_runs.project import prepare_bound_storage
from factory.locations import physical_checkout, resolve_project, resolve_runtime
from factory.project.contracts import ProjectData
from factory.project.profile_io import (
    load_installed_profile,
    use_detached_project,
    use_project_locations,
)
from factory.project.project import review_snapshot
from factory.review import command_execution, local_snapshot
from factory.review.check_receipts import receipt_errors
from factory.review.protocol.plan import prepare
from factory.runtime.command_worker import _capture_generator_outputs, _generator_view
from factory.runtime.commands.boundary import (
    BoundaryUnavailable,
    _detached_linux_command,
    run_project_process,
)
from factory.runtime.commands.conditions import check_execution
from factory.runtime.commands.process import ProcessResult
from factory.runtime.commands.workspace import check_workspace
from factory.runtime.graph_inputs import load_run_intake
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import control_config_path, load_config
from factory.runtime.workflow_core import atomic_json
from factory.runtime.workspace import worktree_inventory
from tests.factory.isolated_runs.test_home_receiver import LocalShell, eventually
from tests.factory.isolated_runs.test_public_intake import Intake
from tests.ocr_fixture import source as ocr_fixture

pytestmark = pytest.mark.level("integration")
macos_only = pytest.mark.skipif(
    sys.platform != "darwin", reason="requires the macOS command sandbox"
)


def test_detached_command_refuses_ambient_control_without_runtime_context(tmp_path: Path) -> None:
    with (
        use_environment({CONTROL: "/factory-run"}),
        pytest.raises(BoundaryUnavailable, match="bound detached receiver"),
    ):
        _detached_linux_command(["true"], tmp_path, tmp_path, tmp_path / "scratch", (), {})


def test_detached_command_refuses_stale_runtime_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.isolated_runs import binding, docker
    from factory.project import profile_io

    monkeypatch.setattr(docker, "SCRATCH", str(tmp_path / "control"))
    monkeypatch.setattr(docker, "RUNTIME_PYTHON", sys.executable)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(profile_io, "detached_config_project", lambda _: (None, tmp_path))
    monkeypatch.setattr(
        binding,
        "read_binding",
        lambda _: SimpleNamespace(workspace=str(tmp_path), docker_runtime_sha256=None),
    )
    root = tmp_path / "project"
    with (
        use_environment({CONTROL: str(tmp_path / "control")}),
        pytest.raises(BoundaryUnavailable, match="reservation has changed"),
    ):
        _detached_linux_command(["true"], root, root, tmp_path / "scratch", (), {})


def launch(
    root: Path, workspace: Path, code: str, output: Path, *, timeout: int = 10
) -> ProcessResult:
    reports = output.parent / "command-reports"
    reports.mkdir(exist_ok=True)
    return run_project_process(
        {
            "argv": [sys.executable, "-c", code, str(reports)],
            "cwd": ".",
            "timeout_seconds": timeout,
        },
        workspace,
        output,
        project_root=root,
        writable=(reports.resolve(),),
    )


@macos_only
def test_pinned_ocr_reads_page_size_inside_project_boundary(tmp_path: Path) -> None:
    root = tmp_path / "project"
    subprocess.run(["git", "init", "-q", "--template=", str(root)], check=True)
    (root / "example.dart").write_text("class Example {}\n")
    output = tmp_path / "ocr-output"
    errors = tmp_path / "ocr-errors"
    result = run_project_process(
        {
            "argv": [
                str(ocr_fixture()),
                "delegate",
                "rule",
                "--format",
                "json",
                "--",
                "example.dart",
            ],
            "cwd": ".",
            "timeout_seconds": 10,
        },
        root,
        output,
        stderr=errors,
        project_root=root,
    )
    assert result == {"exit_code": 0, "error": None}, errors.read_text()
    assert json.loads(output.read_bytes())["groups"][0]["files"] == ["example.dart"]

    denied = tmp_path / "policy-output"
    with subprocess.Popen(["/bin/sleep", "10"]) as sibling:
        try:
            code = f"""
import errno, os, signal, socket
checks = (lambda: socket.socket().bind(("127.0.0.1", 0)),
          lambda: os.kill({sibling.pid}, signal.SIGTERM))
for operation in checks:
    try:
        operation()
    except OSError as error:
        assert error.errno in (errno.EPERM, errno.EACCES), error
    else:
        raise AssertionError("restricted capability was allowed")
print("denied")
"""
            assert launch(root, root, code, denied) == {"exit_code": 0, "error": None}
            assert denied.read_text() == "denied\n"
            assert sibling.poll() is None
        finally:
            sibling.terminate()


@macos_only
def test_write_boundary_contains_real_checkout_and_external_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, worktree = tmp_path / "project", tmp_path / "linked"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "base",
            "--allow-empty",
        ],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "worktree", "add", "-q", "--detach", str(worktree)], check=True
    )
    checkout = physical_checkout(worktree)
    external = tmp_path / "external"
    external.mkdir()
    (worktree / ".factory").mkdir()
    (worktree / ".factory/memory").symlink_to(external)
    directories = [external, checkout.git_dir.directory, checkout.common_dir.directory]
    protected = [
        folder / name
        for folder in directories
        for name in ("synthetic.db", "synthetic.db-wal", "receipt")
    ]
    protected.extend([worktree / "candidate.py", tmp_path / "service"])
    for file in protected:
        file.write_text("unchanged")
    alias = worktree / "state-alias"
    alias.symlink_to(protected[0])
    monkeypatch.setenv("FACTORY_TEST_AUTH", "synthetic-host-value")
    log = tmp_path / "out"
    code = f"""
import ctypes, errno, os, subprocess, sys
from pathlib import Path
reports = Path(sys.argv[1])
assert os.getenv("FACTORY_TEST_AUTH") is None
assert os.uname().sysname == "Darwin"
positive = reports / "allowed"
positive.write_text("ok")
for name in {list(map(str, [*protected, alias]))!r}:
    path = Path(name)
    for operation in (lambda: path.write_text("changed"), lambda: path.unlink(),
                      lambda: os.replace(positive, path)):
        try:
            operation()
        except OSError as error:
            assert error.errno in (errno.EPERM, errno.EACCES), str(error)
        else:
            raise AssertionError(f"allowed write to {{path}}")
subprocess.run([sys.executable, "-c", "from pathlib import Path; Path('nested').write_text('ok')"],
               cwd=reports, check=True)
print("denied", flush=True)
"""
    result = launch(worktree, worktree, code, log)
    assert result == {"exit_code": 0, "error": None}, log.read_text()
    assert log.read_text() == "denied\n"
    assert (tmp_path / "command-reports/allowed").read_text() == "ok"
    assert (tmp_path / "command-reports/nested").read_text() == "ok"
    assert {file.read_text() for file in protected} == {"unchanged"}


@macos_only
def test_late_descendant_cannot_write_candidate_or_retained_log(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    candidate, log = root / "candidate", tmp_path / "out"
    candidate.write_text("base")
    late = f"""
import errno, sys, time
from pathlib import Path
time.sleep(0.5)
for name in ({str(candidate)!r}, {str(log)!r}):
    try:
        Path(name).write_text("changed")
    except OSError as error:
        assert error.errno in (errno.EPERM, errno.EACCES)
    else:
        raise AssertionError("late write allowed")
(Path(sys.argv[1]) / "late-observed").write_text("denied")
"""
    code = f"""
import subprocess, sys
subprocess.Popen([sys.executable, "-c", {late!r}, sys.argv[1]],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                 start_new_session=True)
print("authoritative parent log")
"""
    assert launch(root, root, code, log) == {"exit_code": 0, "error": None}
    outcome = tmp_path / "command-reports/late-observed"
    deadline = time.monotonic() + 4
    while not outcome.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert outcome.read_text() == "denied"
    assert candidate.read_text() == "base"
    assert log.read_text() == "authoritative parent log\n"


@macos_only
def test_generator_seals_only_its_private_outputs(tmp_path: Path) -> None:
    root, draft, staged = (tmp_path / name for name in ("project", "view", "staged"))
    root.mkdir()
    staged.mkdir()
    source = root / "input"
    source.write_bytes(b"input")
    output = root / "generated"
    output.write_bytes(b"baseline")
    _generator_view(root, draft, root, ["generated", "new.bin"])
    done = tmp_path / "release"
    late = f"""
import errno, time
from pathlib import Path
deadline = time.monotonic() + 4
while not Path({str(done)!r}).exists() and time.monotonic() < deadline:
    time.sleep(0.02)
try:
    Path({str(output)!r}).write_bytes(b"forbidden")
except OSError as error:
    assert error.errno in (errno.EPERM, errno.EACCES)
else:
    raise AssertionError("checkout write allowed")
Path("generated").write_bytes(b"late")
"""
    code = f"""
import errno, subprocess, sys
from pathlib import Path
assert Path("input").read_bytes() == b"input"
try:
    Path("input").write_bytes(b"forbidden")
except OSError as error:
    assert error.errno in (errno.EPERM, errno.EACCES)
else:
    raise AssertionError("input write allowed")
Path("generated").write_bytes(b"generated")
Path("new.bin").write_bytes(bytes([255]))
subprocess.Popen([sys.executable, "-c", {late!r}],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                 start_new_session=True)
"""
    log = tmp_path / "codegen.log"
    result = run_project_process(
        {"argv": [sys.executable, "-c", code], "cwd": ".", "timeout_seconds": 10},
        draft,
        log,
        project_root=root,
        writable_files=(draft / "generated", draft / "new.bin"),
    )
    assert result == {"exit_code": 0, "error": None}, log.read_bytes()
    _capture_generator_outputs(draft, staged, ["generated", "new.bin"])
    done.touch()
    deadline = time.monotonic() + 4
    while (draft / "generated").read_bytes() != b"late" and time.monotonic() < deadline:
        time.sleep(0.02)
    assert (draft / "generated").read_bytes() == b"late"
    assert (staged / "generated").read_bytes() == b"generated"
    assert (staged / "new.bin").read_bytes() == b"\xff"
    assert source.read_bytes() == b"input"
    assert output.read_bytes() == b"baseline"
    assert not (root / "new.bin").exists()


@pytest.mark.parametrize(
    "scenario",
    ["publish", "durable-stop", "missing-interpreter", "changed-generation", "protected-driver"],
)
@macos_only
def test_installed_generator_rebinds_the_reserved_receiver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    shell = LocalShell(tmp_path / "home", tmp_path)
    shell.codex()
    monkeypatch.setenv("PATH", shell.env["PATH"])
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    intake = Intake(shell.home, checkout)
    generated = intake.root / "generated.txt"
    generated.write_text("before")
    signal_file = tmp_path / "release-generator"
    code = f"""
import os, time
from pathlib import Path
assert {CONTROL!r} not in os.environ
Path('generated.txt').write_text('generated')
print('private output written', flush=True)
deadline = time.monotonic() + 20
while not Path({str(signal_file)!r}).is_file():
    assert time.monotonic() < deadline
    time.sleep(0.02)
"""
    intake.gates.write_text(
        intake.gates.read_text().replace(
            "inputs: [lib/example.dart]", "inputs: [lib/example.dart, generated.txt]"
        )
        + """
  - id: owned-generation
    at: [implement.work]
    checks:
      - id: generate
        kind: codegen
        level: slice
        method: Generate the owned file.
        execution:
          cwd: .
          timeout_seconds: 25
          outputs: [generated.txt]
          inputs: [lib/example.dart]
          argv: """
        + json.dumps([sys.executable, "-c", code])
        + "\n"
    )
    task = intake.graph["tasks"]["label"]
    task["scope"].append("generated.txt")
    task["write_scope"].append("generated.txt")
    observation = task["required_checks"][0]
    assert observation["kind"] == "observation"
    observation["category"] = "acceptance"
    observation["assessor"] = "verifier"
    topology = example_proposal()
    intake.graph["agents"] = topology["agents"]
    intake.graph["nodes"] = topology["nodes"]
    intake.graph["nodes"][0]["owns"].append("generated.txt")
    intake.graph["nodes"][0]["required_check_ids"] = ["generate"]
    intake.write()
    intake.commit()
    intake.approve()
    proposal = intake.propose()["id"]
    submission = intake.invoke(
        "submit", "--accept-local-commit", "--task", proposal, "--key", "generator"
    )
    selected = resolve_project(shell.home, intake.root)
    assert selected is not None
    registry = Registry(intake.root)
    with use_project_store(selected), use_project_locations(selected):
        prepare_bound_storage(intake.root, provision=True)
        registry.admit(lambda _: 1)
        Host(intake.root).tick(registry.get(submission["id"]), 0)
        run = registry.get(submission["id"])
        environment = Environment(intake.root, run)
        workspace = environment.reconcile()
        assert isinstance(workspace, Path) and run.copy_grant is not None
        binding = read_binding(environment.directory)
    assert run.intake is not None
    managed = resolve_runtime(selected, workspace, run.id)
    # The detached worker has this ambient value, while the caller's valid
    # receiver exists only in its internal environment context.
    monkeypatch.setenv(CONTROL, str(tmp_path / "unbound-receiver"))
    with (
        use_project_store(managed),
        use_project_locations(managed),
        use_environment({CONTROL: str(environment.directory)}),
    ):
        graph = load_run_intake(workspace, run.config_path, run.intake)
        config = load_config(control_config_path(workspace, run.config_path))
        ledger = Ledger(workspace)
        if scenario == "protected-driver":
            with pytest.raises(ValueError, match="CHECK_CAPABILITY_UNAVAILABLE: generate"):
                receiver_driver._initialize_pilot_ledger(ledger, binding, None, None)
            assert not ledger.runs.has_current(workspace)
            assert generated.read_text() == "before"
            return

        state = ledger.init(graph, config, managed_intake_sha256=run.intake.graph_sha256)
        author = next(node for node in state["graph"]["nodes"] if node["stage"] == "work")
        node = author["id"]
        planned = ledger.claim(node, dry_run=True)
        ticket = planned["ticket"]
        pool = planned["pool"]
        assert isinstance(ticket, str) and isinstance(pool, str)
        lease = Lease(run_id=run.id, dispatch=ticket, pool=pool)
        assert registry.worker_lease(lease, 1)
        leases = environment.directory / "leases"
        leases.mkdir(exist_ok=True)
        atomic_json(leases / f"{ticket}.granted", lease.model_dump(mode="json"))
        ledger.claim(node, ticket=ticket)
        profile = state["config"]["profiles"][str(planned["profile"])]
        model = state["config"]["models"][profile["model"]].get("id") or "fixture-default"
        ledger.bind(node, f"{run.id}-{author['agent']}-e0", model)

        if scenario in {"missing-interpreter", "changed-generation"}:
            if scenario == "missing-interpreter":
                shell.python.unlink()
                reason = "Installed Python unavailable"
            else:
                with shell.launcher.open("a") as launcher:
                    launcher.write("# Changed launcher generation\n")
                reason = "Command supervisor exited before claiming ownership (exit 1)"
            signal_file.touch()
            result = ledger.run_check(node, "generate")
            assert result["result"] == "BLOCKED", result
            assert result["exit_code"] is None
            current = ledger.read()
            record = current["executions"][result["execution_id"]]
            assert "owner" not in record
            assert reason in (record["error"] or "")
            log = storage_file(workspace, result["evidence"]).read_text()
            assert reason in log
            if scenario == "missing-interpreter":
                assert "Repair the selected installation" in log
            else:
                supervisor_log = result["evidence"] + ".supervisor.log"
                assert supervisor_log in log
                assert "Check worker receipt differs from the reserved receiver binding" in (
                    storage_file(workspace, supervisor_log).read_text()
                )
            assert not ledger.active_commands(current)
            assert generated.read_text() == "before"
            assert Ledger(workspace).run_check(node, "generate") == result
            return

        def private_output_observed() -> bool:
            for record in ledger.read().get("executions", {}).values():
                log = storage_file(workspace, record["output"])
                if log.is_file() and "private output written" in log.read_text():
                    return True
            return False

        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(copy_context().run, ledger.run_check, node, "generate")
            try:
                eventually(lambda: pending.done() or private_output_observed(), bool)
                assert not pending.done(), pending.result()
                assert generated.read_text() == "before"
                if scenario == "durable-stop":
                    receiver_lifecycle.stop(
                        environment.directory, "Stopped fixture", scope=binding.worker_scope
                    )
                    assert (environment.directory / "stop.json").is_file()
            finally:
                signal_file.touch()
            result = pending.result(timeout=30)
        assert result["result"] != "RUNNING"
        assert result["exit_code"] == 0
        if scenario == "durable-stop":
            assert result["result"] == "BLOCKED"
            record = ledger.read()["executions"][result["execution_id"]]
            assert "Stop was recorded for this run" in (record.get("error") or "")
            assert generated.read_text() == "before"
        else:
            assert result["result"] == "PASS", result
            assert generated.read_text() == "generated"
            assert ledger.run_check(node, "generate") == result


@macos_only
def test_timeout_retains_only_observed_output(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    log = tmp_path / "out"
    code = """
import subprocess, sys
print("ready", flush=True)
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10); print('late')"])
"""
    result = launch(root, root, code, log, timeout=1)
    assert "TimeoutExpired" in str(result["error"])
    assert result["exit_code"] is None
    assert log.read_text() == "ready\n"


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process control")
@macos_only
def test_unavailable_sandbox_does_not_run_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("factory.runtime.commands.boundary.SANDBOX", tmp_path / "missing")
    log = tmp_path / "out"
    result = launch(tmp_path, tmp_path, "raise AssertionError('started')", log)
    assert "BoundaryUnavailable" in str(result["error"])
    assert result["exit_code"] is None
    assert log.read_bytes() == b""


@macos_only
def test_unqualified_project_setup_is_rejected_before_make(tmp_path: Path) -> None:
    from factory.isolated_runs.receiver_prepare import _prepare_factory_checks
    from factory.runtime.workflow_core import Invalid

    marker = tmp_path / "started"
    (tmp_path / "Makefile").write_text(f"setup-dev:\n\t@touch '{marker}'\n")
    policy: ProjectData = {
        "id": "fixture",
        "gates": [
            {
                "id": "delivery",
                "at": ["implement.verify"],
                "checks": [
                    {
                        "id": "all",
                        "kind": "tests",
                        "level": "final",
                        "method": "delivery",
                        "execution": {
                            "runner": "factory-check",
                            "cwd": ".",
                            "argv": ["make", "all"],
                            "timeout_seconds": 60,
                        },
                    }
                ],
            }
        ],
    }
    with pytest.raises(Invalid, match="No prepared development environment"):
        _prepare_factory_checks(tmp_path, policy, isolated=False)
    assert not marker.exists()


@macos_only
def test_retain_checker_artifacts_and_leave_mypy_cache_private(tmp_path: Path) -> None:
    source = tmp_path / "reports"
    cache = source / "mypy"
    cache.mkdir(parents=True)
    (cache / "metadata.json").write_text("scratch")
    (source / "result.json").write_text("checker result")
    (source / "typecheck.log").write_text("checker log")
    retained = tmp_path / "retained"
    retain_report(source, retained)
    assert {path.name: path.read_text() for path in retained.iterdir()} == {
        "result.json": "checker result",
        "typecheck.log": "checker log",
    }

    cache.rename(tmp_path / "external")
    cache.symlink_to(tmp_path / "external")
    with pytest.raises(OSError):
        retain_report(source, tmp_path / "linked")
    assert not (tmp_path / "linked/mypy").exists()


@pytest.mark.parametrize("mode", ["shared", "worktree"])
@pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"} or not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="requires a personal Local user",
)
def test_trusted_local_executes_registered_command_with_bound_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    shell = LocalShell(tmp_path / "home", tmp_path)
    intake = Intake(shell.home, tmp_path)
    developer = tmp_path / "developer"
    developer.mkdir()
    (developer / "toolchain").write_text("configured")
    code = """
set -eu
test "$(cat lib/example.dart)" = candidate
test -z "${FACTORY_ISOLATED_CONTROL:-}${FACTORY_TEST_HOST_TOKEN:-}${SSH_AUTH_SOCK:-}"
test "$(cat "$HOME/toolchain")" = configured
test "$(cat lib/added.dart)" = added
mkdir -p build/quality
echo passed > build/quality/summary
if test -f "$HOME/edit-input"; then echo altered > lib/example.dart; fi
printf '%s\n' checked
"""
    (intake.root / ".gitignore").write_text("build/\n")
    gates = yaml.safe_load(intake.gates.read_text())["gates"]
    label, behavior_check = gates[0]["checks"]
    label["execution"]["argv"] = ["./verify-label"]
    behavior_check["execution"]["argv"] = ["/bin/sh", "-c", code]
    gates.append(
        {
            "id": "review",
            "at": ["code-review.complete"],
            "checks": [{**behavior_check, "id": "review-local"}],
        }
    )
    intake.gates.write_text(yaml.safe_dump({"gates": gates}))
    script = intake.root / "verify-label"
    script.write_text('#!/bin/sh\ntest "$HOME" = "$TMPDIR" && test "$XDG_CONFIG_HOME" = "$HOME"\n')
    script.chmod(0o755)
    intake.commit()
    intake.approve()
    proposal = intake.propose()
    mode_args = ["--mode", mode] if mode == "worktree" else []
    submit = intake.invoke(
        "submit",
        *mode_args,
        "--task",
        proposal["id"],
        "--key",
        "native-check",
        "--accept-local-commit",
    )
    selected = resolve_project(shell.home, intake.root)
    assert selected is not None
    registry = Registry(intake.root)
    with use_project_locations(selected), use_project_store(selected):
        # Revocation after submission must stop the queued run before reservation.
        approval = selected.control_state / "project-trust.json"
        original = approval.read_bytes()
        approval.unlink()
        registry.admit(Host(intake.root)._run_limit)
        queued = registry.get(submit["id"])
        assert not queued.reserved
        assert "project approval unavailable" in (queued.reason or "")
        approval.write_bytes(original)
        if mode == "worktree":
            from factory.runtime.workflow_core import Invalid

            with monkeypatch.context() as platform:
                platform.setattr(sys, "platform", "linux")
                setup = queued.model_copy(update={"worktree_setup": ("./setup.sh",)})
                with pytest.raises(Invalid, match="Worktree setup requires macOS"):
                    Host(intake.root)._run_limit(setup)
        registry.admit(lambda _: 1)
        run = registry.get(submit["id"])
        workspace = Environment(intake.root, run).create()
        assert isinstance(workspace, Path)
        run = registry.change(
            run.id,
            lambda current: current.model_copy(
                update={"resource_id": str(workspace), "start_attempt_id": "d" * 32}
            ),
        )
        run = registry.reserve_copy(run, workspace)
        environment = Environment(intake.root, run)
        environment.bind(str(workspace))
        binding = read_binding(environment.directory)
    assert run.intake is not None
    managed = resolve_runtime(selected, workspace, run.id)
    monkeypatch.setenv("HOME", str(developer))
    monkeypatch.setenv(CONTROL, str(tmp_path / "untrusted-receiver"))
    monkeypatch.setenv("FACTORY_TEST_HOST_TOKEN", "fixture credential")
    monkeypatch.setenv("SSH_AUTH_SOCK", "fixture socket")
    with (
        use_project_locations(managed),
        use_project_store(managed),
        use_environment({CONTROL: str(environment.directory)}),
    ):
        graph = load_run_intake(workspace, run.config_path, run.intake)
        executions = {
            check["id"]: check["execution"]
            for task in graph["tasks"].values()
            for check in task["required_checks"]
            if check["kind"] != "observation"
        }
        profile = load_installed_profile(managed.installation, workspace)["data"]
        raw = executions["behavior"]
        behavior = check_execution(workspace, profile, "behavior", raw)
        assert "sandbox" not in raw and behavior["sandbox"] == "trusted-local"
        with pytest.raises(ValueError, match="differs from registered"):
            check_execution(workspace, profile, "behavior", {**raw, "argv": ["other"]})
        ordinary = check_execution(workspace, profile, "unregistered", executions["label-check"])
        assert "sandbox" not in ordinary
        with monkeypatch.context() as platform:
            platform.setattr(sys, "platform", "linux")
            default = run_project_process(
                ordinary,
                workspace,
                tmp_path / "default.log",
                project_root=workspace,
            )
            assert default == {"exit_code": 0, "error": None}
        (workspace / "lib/example.dart").write_text("candidate\n")
        (workspace / "lib/added.dart").write_text("added\n")
        log = tmp_path / "registered.log"
        started: list[int] = []

        def execute(output: Path) -> ProcessResult:
            with check_workspace(
                workspace, workspace, behavior.get("sandbox"), ["lib/example.dart"]
            ) as view:
                return run_project_process(
                    behavior,
                    view.cwd if view else workspace,
                    output,
                    started.append,
                    project_root=workspace,
                    workspace=view,
                )

        inventory = worktree_inventory(workspace, "HEAD")
        actual = execute(log)
        assert actual == {"exit_code": 0, "error": None}, log.read_text()
        assert log.read_text() == "checked\n"
        assert len(started) == 1
        _review_installed_local(workspace)
        if mode == "worktree":
            assert worktree_inventory(workspace, "HEAD") == inventory
            (developer / "edit-input").touch()
            changed = execute(tmp_path / "changed.log")
            assert "Files changed during check" in str(changed["error"])
            assert (workspace / "lib/example.dart").read_text() == "candidate\n"
            assert worktree_inventory(workspace, "HEAD") == inventory
            assert len(started) == 2
        else:
            assert (workspace / "build/quality/summary").read_text() == "passed\n"
        started.clear()

        state_path = environment.directory / "start.json"
        atomic_json(
            state_path, binding.model_copy(update={"mode": "container"}).model_dump(mode="json")
        )
        held = execute(tmp_path / "remote.log")
        assert "differs from its active Local receiver" in str(held["error"])
        assert not started
        atomic_json(state_path, binding.model_dump(mode="json"))

        active_policy = workspace / ".factory/gates.yaml"
        unchanged_policy = active_policy.read_text()
        active_policy.write_text(unchanged_policy + "# workspace-only edit\n")
        held = execute(tmp_path / "policy.log")
        assert "differ from the approval for the pinned base" in str(held["error"])
        active_policy.write_text(unchanged_policy)

        active_script = workspace / "verify-label"
        unchanged_script = active_script.read_bytes()
        active_script.write_text("#!/bin/sh\nfalse\n")
        held = execute(tmp_path / "script.log")
        assert "differ from the approval for the pinned base" in str(held["error"])
        active_script.write_bytes(unchanged_script)
        assert not started

        (selected.control_state / "project-trust.json").unlink()
        held = execute(tmp_path / "approval.log")
        assert "differ from the approval for the pinned base" in str(held["error"])
        assert not started

    with use_detached_project(shell.home, workspace):
        held = run_project_process(
            behavior, workspace, tmp_path / "detached.log", started.append, project_root=workspace
        )
        assert "requires a local project check" in str(held["error"])
        assert not started


def _review_installed_local(workspace: Path) -> None:
    scope = ["lib/example.dart", "lib/added.dart"]
    local = local_snapshot.capture(workspace, base=None, scope=scope)
    manifest = prepare(
        {
            "review_id": "installed-local",
            "mode": "local",
            "target": "Check the candidate using the local toolchain",
            "base_sha": local["base_sha"],
            "head_sha": local["head_sha"],
            "local_snapshot": local,
            "scope_files": scope,
            "diff_sha256": local["diff_sha256"],
            "project_policy": review_snapshot(workspace, local["base_sha"]),
            "context": {"sources": [], "requirements": [], "limitations": ["Fixture"], "pr": None},
            "command_selection_reason": "Registered Review command",
        }
    )
    with command_execution.project_checks(workspace, manifest, "review-local", "check") as marker:
        result = command_execution.run_check(
            workspace, manifest, "review-local", "check", marker=marker
        )
    assert result["status"] == "PASS", result["stages"]
    assert receipt_errors(manifest, result) == []


@pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"} or os.geteuid() == 0,
    reason="requires a personal Local user",
)
def test_trusted_source_needs_direct_context_and_home(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    execution = {
        "argv": ["/bin/true"],
        "cwd": ".",
        "timeout_seconds": 5,
        "sandbox": "trusted-local",
    }
    with use_environment({CONTROL: str(tmp_path / "receiver")}):
        held = run_project_process(execution, root, tmp_path / "bound", project_root=root)
        assert "direct invocation" in str(held["error"])
    with use_environment({}):
        held = run_project_process(execution, root, tmp_path / "empty", env={}, project_root=root)
        assert "developer HOME" in str(held["error"])


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_source_command_requires_source_composition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    # Only select the route. The real host still resolves and runs its own Python.
    monkeypatch.setattr("factory.runtime.commands.boundary.sys", SimpleNamespace(platform=platform))
    monkeypatch.setenv("FACTORY_TEST_HOST_TOKEN", "unrelated")
    code = "import os; assert 'FACTORY_TEST_HOST_TOKEN' not in os.environ; print('source')"
    output = tmp_path / "source.log"
    result = launch(tmp_path, tmp_path, code, output)
    assert result["exit_code"] == 0
    assert output.read_text().strip() == "source"

    monkeypatch.setattr("factory.paths.TOOLING_ROOT", tmp_path / "engine")
    held = launch(tmp_path, tmp_path, code, tmp_path / "unbound.log")
    assert held["exit_code"] is None and held["error"]
