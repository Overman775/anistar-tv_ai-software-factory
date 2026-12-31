"""Focused regression checks for the local macOS Q2 worker boundary."""

import hashlib
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest

from factory.environment import ISOLATED_CONTROL, use_environment
from factory.isolated_runs import macos_worker
from factory.isolated_runs.macos_worker import (
    MacosCessationObserver,
    MacProfile,
    SnapshotRejected,
    _changes,
    _codex_argv,
    _digest_json,
    _has_revocation,
    _OutputStream,
    _publish_files,
    _read_transport,
    _rollback_publication,
    _verify_snapshot,
    process_started,
    read_result,
    release_attempt,
    revoke_attempt,
    snapshot_tree,
    validate_native_codex_profile,
    validate_native_local_routes,
    verify_process_identity,
)
from factory.runtime.implement_runtime import AttemptAddress

SOURCE = Path(__file__).resolve().parents[3] / "factory/isolated_runs/macos_worker.py"


def _address(run_id: str) -> dict[str, object]:
    return {
        "run_id": run_id,
        "node_id": "work-test",
        "dispatch_id": uuid4().hex,
        "operation_key": "a" * 64,
        "handle": f"{run_id}-implementer-test-e0",
        "generation": 0,
    }


def _script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _invoke(
    base: Path,
    script: Path,
    *,
    prompt: bytes = b"prompt\n",
    address: dict[str, object] | None = None,
) -> tuple[Path, dict[str, object], dict[str, object] | None]:
    target_address = address or _address(f"run-{uuid4().hex[:12]}")
    invocation = base / "macos" / str(target_address["dispatch_id"])
    draft = base / "draft"
    (draft / "work/owned").mkdir(parents=True, mode=0o700)
    (draft / "work/outside").mkdir(parents=True, mode=0o700)
    (draft / "work/owned/allowed.txt").write_text("seed\n", encoding="utf-8")
    (draft / "work/owned/delete-me.txt").write_text("delete\n", encoding="utf-8")
    (draft / "work/outside/target.txt").write_text("outside\n", encoding="utf-8")
    invocation.mkdir(parents=True, mode=0o700)
    base_entries, base_digest = snapshot_tree(draft)
    (invocation / "base.json").write_text(
        json.dumps({"entries": base_entries, "manifest_sha256": base_digest}),
        encoding="utf-8",
    )
    (invocation / "base.json").chmod(0o600)
    prompt_path = invocation / "prompt.md"
    prompt_path.write_bytes(prompt)
    request = {
        "address": target_address,
        "invocation": str(invocation),
        "draft": str(draft),
        "snapshot": str(invocation / "snapshot"),
        "prompt": {"path": str(prompt_path), "sha256": hashlib.sha256(prompt).hexdigest()},
        "argv": [sys.executable, str(script)],
        "environment": {"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    }
    request_path = invocation / "request.json"
    request_path.write_text(json.dumps(request), encoding="utf-8")
    request_path.chmod(0o600)
    subprocess.run(
        [sys.executable, "-I", str(SOURCE), "--invoke", str(request_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    result = read_result(invocation, target_address)
    return invocation, target_address, result


def _profile_for_result(
    base: Path, invocation: Path, address: dict[str, object], owns: tuple[str, ...]
) -> MacProfile:
    return MacProfile(
        control=base,
        invocation=invocation,
        target=base / "target",
        draft=base / "draft",
        snapshot=invocation / "snapshot",
        socket=base / "socket",
        base_sha="b" * 40,
        run_id=str(address["run_id"]),
        node_id=str(address["node_id"]),
        dispatch_id=str(address["dispatch_id"]),
        operation_key=str(address["operation_key"]),
        handle=str(address["handle"]),
        generation=int(str(address["generation"])),
        owns=owns,
        model="fixture-model",
        effort="high",
        codex="codex",
    )


def _git(target: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(target), *args],
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        },
    )
    return result.stdout.strip()


def _git_repo(base: Path) -> tuple[Path, str]:
    target = base / "target"
    target.mkdir()
    (target / "work/owned").mkdir(parents=True)
    (target / "work/outside").mkdir(parents=True)
    (target / "work/owned/allowed.txt").write_text("seed\n", encoding="utf-8")
    (target / "work/owned/delete-me.txt").write_text("delete\n", encoding="utf-8")
    (target / "work/owned/run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (target / "work/owned/run.sh").chmod(0o755)
    (target / "work/outside/target.txt").write_text("outside\n", encoding="utf-8")
    _git(target, "init", "--template=", "-b", "main")
    _git(target, "config", "user.name", "Fixture")
    _git(target, "config", "user.email", "fixture@example.invalid")
    _git(target, "add", ".")
    _git(target, "commit", "-m", "base")
    return target, _git(target, "rev-parse", "HEAD")


@pytest.mark.level("integration")
class MacosWorkerTests(unittest.TestCase):
    def test_output_read_failure_does_not_observe_eof(self) -> None:
        class FailedRead(io.BytesIO):
            def readline(self, size: int | None = -1, /) -> bytes:
                raise OSError("synthetic original-channel read failure")

        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        failed, ended = _OutputStream(), _OutputStream()
        _read_transport(FailedRead(), base / "error.log", {}, threading.Lock(), failed)
        _read_transport(io.BytesIO(), base / "eof.log", {}, threading.Lock(), ended)
        self.assertFalse(failed.eof)
        self.assertIn("original-channel", str(failed.error))
        self.assertTrue(ended.eof)
        self.assertIsNone(ended.error)

    def test_transport_order_through_real_log_reader(self) -> None:
        thread = {"type": "thread.started", "thread_id": "one"}
        start = {"type": "turn.started"}
        complete = {"type": "turn.completed", "usage": {}}
        cases = (
            ("valid", (thread, start, complete), None, "one", 1, 1),
            ("duplicate-thread", (thread, thread), "extra_thread_started", "one", 0, 0),
            (
                "duplicate-completion",
                (thread, start, complete, complete),
                "out_of_order_turn_completed",
                "one",
                1,
                2,
            ),
            ("early-start", (start,), "out_of_order_turn_started", None, 1, 0),
            ("invalid-json", (b"not-json",), "invalid_event", None, 0, 0),
        )
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name, events, error, thread_id, starts, completions in cases:
            with self.subTest(name=name):
                raw = b"".join(
                    (event if isinstance(event, bytes) else json.dumps(event).encode()) + b"\n"
                    for event in events
                )
                parsed: dict[str, object] = {
                    "thread_started": False,
                    "thread_id": None,
                    "turn_started": 0,
                    "turn_completed": 0,
                    "tools": [],
                    "usage": None,
                    "protocol_error": None,
                }
                state = _OutputStream()
                log = base / f"{name}.log"
                _read_transport(io.BytesIO(raw), log, parsed, threading.Lock(), state)
                self.assertTrue(state.eof)
                self.assertIsNone(state.error)
                self.assertEqual(log.read_bytes(), raw)
                self.assertEqual(parsed["protocol_error"], error)
                self.assertEqual(parsed["thread_id"], thread_id)
                self.assertEqual(parsed["turn_started"], starts)
                self.assertEqual(parsed["turn_completed"], completions)
                if name == "valid":
                    self.assertTrue(parsed["thread_started"])
                    self.assertEqual(parsed["usage"], {})

    def test_helper_records_verified_completed_result_and_snapshot(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        script = _script(
            base / "child.py",
            """
import json
import sys
from pathlib import Path
sys.stdin.buffer.read()
Path("work/owned/allowed.txt").write_text("changed\\n", encoding="utf-8")
Path("work/owned/created.txt").write_text("created\\n", encoding="utf-8")
Path("work/owned/delete-me.txt").unlink(missing_ok=True)
print(json.dumps({"type": "thread.started", "thread_id": "thread-1"}), flush=True)
print(json.dumps({"type": "turn.started"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "status": "completed", "exit_code": 0}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 3}}), flush=True)
""",
        )
        invocation, address, result = _invoke(base, script)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["thread_id"], "thread-1")
        self.assertEqual(result["turn_completed"], 1)
        self.assertTrue(result["channel_eof"])
        profile = _profile_for_result(
            base,
            invocation,
            address,
            (
                "work/owned/allowed.txt",
                "work/owned/created.txt",
                "work/owned/delete-me.txt",
            ),
        )
        _manifest, digest, changed = _verify_snapshot(profile, result)
        self.assertEqual(
            changed,
            ["work/owned/allowed.txt", "work/owned/created.txt", "work/owned/delete-me.txt"],
        )
        self.assertFalse((base / "draft/work/owned/delete-me.txt").exists())
        self.assertFalse((invocation / "snapshot/work/owned/delete-me.txt").exists())
        self.assertEqual(
            (invocation / "snapshot/work/outside/target.txt").read_text(encoding="utf-8"),
            "outside\n",
        )
        self.assertEqual(len(digest), 64)
        first_release = release_attempt(profile, str(result["proof_id"]))
        second_release = release_attempt(profile, str(result["proof_id"]))
        self.assertTrue(first_release)
        self.assertFalse(second_release)
        observer = MacosCessationObserver()
        attempt = AttemptAddress(
            profile.run_id,
            profile.node_id,
            profile.dispatch_id,
            profile.operation_key,
            profile.handle,
            profile.generation,
        )
        with use_environment({ISOLATED_CONTROL: str(base)}):
            publication = invocation / "publication.json"
            publication.touch()
            self.assertFalse(observer.release(attempt))
            publication.unlink()
            self.assertTrue(observer.release(attempt))
            self.assertTrue(observer.release(attempt))
        with self.assertRaisesRegex(ValueError, "conflicts"):
            release_attempt(profile, "f" * 64)
        # Late private-draft writes cannot change the protected snapshot.
        (base / "draft/work/owned/allowed.txt").write_text("late\n", encoding="utf-8")
        _manifest_after, digest_after, changed_after = _verify_snapshot(profile, result)
        self.assertEqual(digest_after, digest)
        self.assertEqual(changed_after, changed)

    def test_early_completion_with_broken_input_never_reports_success(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        script = _script(
            base / "child.py",
            """
import json
print(json.dumps({"type": "thread.started", "thread_id": "thread-1"}), flush=True)
print(json.dumps({"type": "turn.started"}), flush=True)
print(json.dumps({"type": "turn.completed"}), flush=True)
""",
        )
        _invocation, _address_value, result = _invoke(base, script, prompt=b"p" * (512 * 1024))
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(result["channel_eof"])
        self.assertEqual(result["turn_completed"], 1)
        self.assertFalse(result["input_complete"])
        self.assertIsNotNone(result["input_error"])

    def test_nonzero_exit_and_spawn_failure_are_non_publishing(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        script = _script(
            base / "child.py",
            """
import json
import sys
sys.stdin.buffer.read()
print(json.dumps({"type": "thread.started", "thread_id": "thread-1"}), flush=True)
print(json.dumps({"type": "turn.started"}), flush=True)
raise SystemExit(7)
""",
        )
        failed_invocation, failed_address, result = _invoke(base, script)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 7)
        self.assertTrue(result["channel_eof"])
        missing_eof = {key: value for key, value in result.items() if key != "proof_id"}
        missing_eof["channel_eof"] = False
        missing_eof["proof_id"] = _digest_json(missing_eof)
        (failed_invocation / "result.json").write_text(json.dumps(missing_eof), encoding="utf-8")
        self.assertIsNone(read_result(failed_invocation, failed_address))

        invocation = base / "not-started"
        invocation.mkdir(mode=0o700)
        draft = base / "missing-draft"
        draft.mkdir(mode=0o700)
        prompt = invocation / "prompt.md"
        prompt.write_bytes(b"prompt\n")
        address = _address(f"run-{uuid4().hex[:12]}")
        request = {
            "address": address,
            "invocation": str(invocation),
            "draft": str(draft),
            "snapshot": str(invocation / "snapshot"),
            "prompt": {
                "path": str(prompt),
                "sha256": hashlib.sha256(b"prompt\n").hexdigest(),
            },
            "argv": [str(base / "missing-executable")],
            "environment": {"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        }
        path = invocation / "request.json"
        path.write_text(json.dumps(request), encoding="utf-8")
        path.chmod(0o600)
        subprocess.run(
            [sys.executable, "-I", str(SOURCE), "--invoke", str(path)],
            capture_output=True,
            check=False,
            timeout=30,
        )
        failure = read_result(invocation, address)
        self.assertIsNotNone(failure)
        assert failure is not None
        self.assertEqual(failure["status"], "not_started")
        self.assertTrue(failure["ended"])

    @unittest.skipIf(os.name == "nt", "POSIX process start identity fixture")
    def test_process_identity_refuses_reuse_and_unavailable_start_without_signal(self) -> None:
        with subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as witness:
            started = process_started(witness.pid)
            self.assertIsNotNone(started)
            self.assertTrue(verify_process_identity(witness.pid, started))
            self.assertFalse(verify_process_identity(witness.pid, "wrong-start"))
            self.assertFalse(verify_process_identity(witness.pid, None))
            self.assertIsNone(process_started(-1))
            self.assertIsNone(witness.poll())
            assert witness.stdin is not None
            witness.stdin.close()
            os.waitid(os.P_PID, witness.pid, os.WEXITED | os.WNOWAIT)
            self.assertIsNone(process_started(witness.pid))
            self.assertFalse(verify_process_identity(witness.pid, started))
            self.assertEqual(macos_worker._process_start(witness.pid, unreaped_child=True), started)

    @unittest.skipIf(os.name == "nt", "POSIX executable mode fixture")
    def test_apply_transfers_only_verified_snapshot_paths(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        target, base_sha = _git_repo(base)
        modes = {
            "work/owned/allowed.txt": 0o600,
            "work/owned/delete-me.txt": 0o644,
            "work/owned/run.sh": 0o700,
            "work/outside/target.txt": 0o664,
        }
        for name, mode in modes.items():
            (target / name).chmod(mode)
        draft = base / "draft"
        draft.mkdir(mode=0o700)
        base_entries = macos_worker._load_base_into_draft(target, base_sha, draft)
        for name, mode in modes.items():
            self.assertEqual(base_entries[name]["mode"], mode)
            self.assertEqual(stat.S_IMODE((draft / name).stat().st_mode), mode)
        invocation = base / "invocation"
        invocation.mkdir(mode=0o700)
        snapshot_dir = invocation / "snapshot"
        (snapshot_dir / "work/owned").mkdir(parents=True, mode=0o700)
        (snapshot_dir / "work/owned/sub").mkdir(parents=True, mode=0o700)
        (snapshot_dir / "work/outside").mkdir(parents=True, mode=0o700)
        (snapshot_dir / "work/owned/allowed.txt").write_text("changed\n", encoding="utf-8")
        (snapshot_dir / "work/owned/allowed.txt").chmod(0o644)
        (snapshot_dir / "work/owned/created.txt").write_text("created\n", encoding="utf-8")
        (snapshot_dir / "work/owned/sub/moved.txt").write_text("moved\n", encoding="utf-8")
        (snapshot_dir / "work/owned/run.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        (snapshot_dir / "work/owned/run.sh").chmod(0o755)
        (snapshot_dir / "work/outside/target.txt").write_text("outside\n", encoding="utf-8")
        (snapshot_dir / "work/outside/target.txt").chmod(0o664)
        snapshot_entries, _ = snapshot_tree(snapshot_dir)
        owns = (
            "work/owned/allowed.txt",
            "work/owned/created.txt",
            "work/owned/sub/moved.txt",
            "work/owned/delete-me.txt",
            "work/owned/run.sh",
        )
        changed = _changes(base_entries, snapshot_entries, owns)
        profile = MacProfile(
            control=base,
            invocation=invocation,
            target=target,
            draft=draft,
            snapshot=snapshot_dir,
            socket=base / "socket",
            base_sha=base_sha,
            run_id=f"run-{uuid4().hex[:12]}",
            node_id="work-test",
            dispatch_id="b" * 32,
            operation_key="c" * 64,
            handle="run-test-e0",
            generation=0,
            owns=owns,
            model="fixture-model",
            effort="high",
            codex="codex",
        )
        macos_worker._atomic_json(
            invocation / "base.json",
            {"entries": base_entries, "manifest_sha256": _digest_json(base_entries)},
        )
        macos_worker._atomic_json(invocation / "snapshot-manifest.json", snapshot_entries)
        result: dict[str, object] = {
            "proof_id": "test-verified-result",
            "snapshot": {
                "path": str(snapshot_dir),
                "manifest_sha256": _digest_json(snapshot_entries),
            },
        }
        staged = invocation / "publication-stage"
        replace_file = os.replace

        def lose_publisher(src: str | Path, dst: str | Path) -> None:
            if Path(dst) == target / changed[1] and Path(src).is_file():
                os.kill(os.getpid(), signal.SIGKILL)
            replace_file(src, dst)

        def interrupt_while_staged() -> None:
            pid = os.fork()
            if pid == 0:
                try:
                    with patch.object(os, "replace", side_effect=lose_publisher):
                        _publish_files(profile, result)
                finally:
                    os._exit(1)
            _, status = os.waitpid(pid, 0)
            self.assertTrue(os.WIFSIGNALED(status))
            self.assertEqual(os.WTERMSIG(status), signal.SIGKILL)
            self.assertEqual((target / changed[0]).read_text(), "changed\n")
            self.assertFalse((target / changed[1]).exists())
            self.assertTrue(staged.is_file())
            self.assertTrue((invocation / "publication.json").is_file())
            self.assertFalse((invocation / "applied.json").exists())

        private = target / changed[0]
        private.chmod(0o640)
        with self.assertRaisesRegex(SnapshotRejected, "conflict"):
            _publish_files(profile, result)
        self.assertFalse((invocation / "publication.json").exists())
        private.chmod(0o600)
        interrupt_while_staged()
        private.chmod(0o644)
        for recover in (_publish_files, _rollback_publication):
            with self.assertRaisesRegex(SnapshotRejected, "conflict"):
                recover(profile, result)
        private.chmod(0o600)
        _publish_files(profile, result)
        applied = (invocation / "applied.json").read_bytes()
        _publish_files(profile, result)
        self.assertEqual((invocation / "applied.json").read_bytes(), applied)
        self.assertFalse(staged.exists())
        self.assertEqual((target / "work/owned/allowed.txt").read_text(), "changed\n")
        self.assertEqual((target / "work/owned/created.txt").read_text(), "created\n")
        self.assertEqual((target / "work/owned/sub/moved.txt").read_text(), "moved\n")
        self.assertFalse((target / "work/owned/delete-me.txt").exists())
        self.assertEqual((target / "work/outside/target.txt").read_text(), "outside\n")
        self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((target / "work/owned/run.sh").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((target / "work/outside/target.txt").stat().st_mode), 0o664)
        _, published, _, _ = macos_worker._publication_data(profile, result)
        copied, _ = macos_worker._snapshot_copy(
            snapshot_dir,
            base / "continued",
            file_modes={name: int(str(entry["mode"])) for name, entry in published.items()},
        )
        self.assertEqual(copied, published)
        self.assertEqual(
            stat.S_IMODE((base / "continued/work/owned/allowed.txt").stat().st_mode), 0o600
        )
        self.assertEqual(_git(target, "rev-parse", "HEAD"), base_sha)
        edited = target / "work/owned/allowed.txt"
        edited.write_text("owner edit\n", encoding="utf-8")
        with self.assertRaisesRegex(SnapshotRejected, "conflict"):
            _rollback_publication(profile, result)
        self.assertEqual(edited.read_text(), "owner edit\n")
        edited.write_text("changed\n", encoding="utf-8")
        _rollback_publication(profile, result)
        self.assertEqual(edited.read_text(), "seed\n")
        self.assertEqual(_git(target, "status", "--porcelain"), "")

        interrupt_while_staged()
        owner_file = target / "work/owned/.factory-apply-owner"
        owner_file.write_text("unrelated owner file\n", encoding="utf-8")
        for recover in (_publish_files, _rollback_publication):
            with self.assertRaisesRegex(SnapshotRejected, "outside the interrupted publication"):
                recover(profile, result)
            self.assertEqual(owner_file.read_text(), "unrelated owner file\n")
            self.assertTrue(staged.is_file())
        owner_file.unlink()
        _rollback_publication(profile, result)
        self.assertEqual(edited.read_text(), "seed\n")
        self.assertEqual(_git(target, "status", "--porcelain"), "")
        self.assertFalse(staged.exists())
        self.assertFalse((invocation / "publication.json").exists())

    @unittest.skipIf(os.name == "nt", "POSIX executable mode fixture")
    def test_draft_requires_physical_bytes_and_executable_class_from_pinned_tree(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        target, head = _git_repo(base)
        draft = base / "draft"
        draft.mkdir(mode=0o700)
        tree = _git(target, "rev-parse", "HEAD^{tree}")
        tracked = target / "work/owned/allowed.txt"
        tracked.write_text("unwanted target edit\n", encoding="utf-8")
        with self.assertRaisesRegex(SnapshotRejected, "entry differs.*allowed.txt"):
            macos_worker._load_base_into_draft(target, head, draft, tree=tree)
        tracked.write_text("seed\n", encoding="utf-8")
        tracked.chmod(0o700)
        draft = base / "next-draft"
        draft.mkdir(mode=0o700)
        with self.assertRaisesRegex(SnapshotRejected, "mode differs.*allowed.txt"):
            macos_worker._load_base_into_draft(target, head, draft, tree=tree)

    def test_native_draft_distinguishes_edits_from_engine_verification(self) -> None:
        base = Path("/private/draft-fixture")
        for owns in ((), ("subject.py",)):
            profile = _profile_for_result(base, base / "invocation", _address("run-source"), owns)
            prompt = macos_worker._prompt_bytes(b"read packet", profile).decode()
            self.assertTrue(prompt.startswith("read packet"))
            self.assertIn(str(profile.target), prompt)
            self.assertIn(str(profile.draft), prompt)
            self.assertIn("submit_report", prompt)
            self.assertIn("receipt_ids", prompt)
            if owns:
                self.assertIn("engine", prompt)
                self.assertIn("tests", prompt)
                self.assertIn("caches", prompt)
            else:
                self.assertIn("read-only", prompt)

    def test_codex_argv_scopes_tool_approval_without_relaxing_policy(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        profile = MacProfile(
            control=base / "control",
            invocation=base / "invocation",
            target=base / "target",
            draft=base / "draft",
            snapshot=base / "invocation/snapshot",
            socket=base / "socket",
            base_sha="b" * 40,
            run_id="run-" + "a" * 12,
            node_id="work-test",
            dispatch_id="b" * 32,
            operation_key="c" * 64,
            handle="run-test-e0",
            generation=0,
            owns=("work/owned/allowed.txt",),
            model="gpt-6.1-terra",
            effort="high",
            codex="codex",
            protected=(base / "common.git", base / "linked.git", base / "external-state"),
        )
        argv = _codex_argv(profile)
        self.assertIn("--ephemeral", argv)
        self.assertIn('approval_policy="never"', argv)
        self.assertIn(
            'mcp_servers.factory.tools.factory_dispatch.approval_mode="approve"',
            argv,
        )
        self.assertFalse(
            any("default_tools_approval_mode" in item for item in argv),
            "Only the single assignment-scoped report tool may be pre-approved",
        )
        permissions = next(item for item in argv if item.startswith("permissions."))
        self.assertIn(f'{json.dumps(str(profile.target / ".factory"))}="deny"', permissions)
        for path in (profile.control, *profile.protected, profile.target / ".git"):
            self.assertIn(f'{json.dumps(str(path))}="deny"', permissions)

    def test_detached_linux_worker_uses_system_shell_when_shell_is_unset(self) -> None:
        with patch.object(sys, "platform", "linux"), patch.dict(os.environ, {}, clear=True):
            self.assertEqual(macos_worker._minimal_environment()["SHELL"], "/bin/sh")

    def test_revocation_is_durable_and_routes_fail_closed(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        invocation = base / "invocation"
        invocation.mkdir()
        profile = MacProfile(
            control=base,
            invocation=invocation,
            target=base / "target",
            draft=base / "draft",
            snapshot=invocation / "snapshot",
            socket=base / "socket",
            base_sha="b" * 40,
            run_id=f"run-{uuid4().hex[:12]}",
            node_id="work-test",
            dispatch_id="b" * 32,
            operation_key="c" * 64,
            handle="run-test-e0",
            generation=0,
            owns=("work/owned/allowed.txt",),
            model="fixture-model",
            effort="high",
            codex="codex",
        )
        self.assertFalse(_has_revocation(profile))
        revoke_attempt(profile, "stop requested")
        self.assertTrue(_has_revocation(profile))
        revoke_attempt(profile, "stop requested")
        self.assertTrue((invocation / "revoked.json").is_file())

        profile_value = {"runner": "native", "harness": "codex", "enforcement": "instructions"}
        self.assertEqual(
            validate_native_codex_profile(profile_value, {"id": "gpt-6.1-terra", "effort": "high"}),
            ("gpt-6.1-terra", "high"),
        )
        with self.assertRaisesRegex(ValueError, "native Codex"):
            validate_native_codex_profile(
                {**profile_value, "runner": "acpx"}, {"id": "x", "effort": "high"}
            )
        with self.assertRaisesRegex(ValueError, "model ID"):
            validate_native_codex_profile(profile_value, {"id": None, "effort": "high"})
        config: dict[str, Any] = {
            "implement": {"review_launch": "auto"},
            "profiles": {"implementer": {**profile_value, "model": "terra"}},
            "models": {"terra": {"id": "gpt-6.1-terra", "effort": "high"}},
            "_defaults": {"verifier": "implementer"},
        }
        graph: dict[str, Any] = {
            "agents": {"author": {"role": "implementer", "profile": "implementer"}},
        }
        with self.assertRaisesRegex(ValueError, "default reviewer"):
            validate_native_local_routes(graph, config, platform="darwin")
        config["_defaults"].update(reviewer="implementer", judge="implementer")
        with patch(
            "factory.isolated_runs.macos_worker.codex_executable", return_value="/bin/codex"
        ):
            for platform in ("darwin", "linux"):
                self.assertEqual(
                    validate_native_local_routes(graph, config, platform=platform), "/bin/codex"
                )
        with self.assertRaisesRegex(ValueError, "unavailable"):
            validate_native_local_routes(graph, config, platform="win32")
        config["implement"]["review_launch"] = "disabled"
        with patch(
            "factory.isolated_runs.macos_worker.codex_executable", return_value="/bin/codex"
        ):
            validate_native_local_routes(graph, config, platform="darwin")
        config["profiles"]["implementer"]["runner"] = "acpx"
        with patch(
            "factory.isolated_runs.macos_worker.codex_executable", return_value="/bin/codex"
        ) as executable:
            with self.assertRaisesRegex(ValueError, "native Codex"):
                validate_native_local_routes(graph, config, platform="darwin")
            executable.assert_not_called()

    def test_snapshot_digest_is_order_independent_and_tracks_file_content(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        first, second = base / "first", base / "second"
        for root, names in ((first, ("a", "b")), (second, ("b", "a"))):
            (root / "nested").mkdir(parents=True)
            for name in names:
                (root / "nested" / name).write_bytes(name.encode())
        first_entries, first_digest = snapshot_tree(first)
        second_entries, second_digest = snapshot_tree(second)
        self.assertEqual(set(first_entries), {"nested/a", "nested/b"})
        self.assertEqual(first_entries, second_entries)
        self.assertEqual(first_digest, second_digest)
        (second / "nested/a").write_bytes(b"z")
        changed_entries, changed_digest = snapshot_tree(second)
        self.assertEqual(
            changed_entries["nested/a"]["sha256"],
            "594e519ae499312b29433b7dd8a97ff068defcba9755b6d5d00e84c524d67b06",
        )
        self.assertNotEqual(first_entries["nested/a"], changed_entries["nested/a"])
        self.assertEqual(first_entries["nested/b"], changed_entries["nested/b"])
        self.assertNotEqual(first_digest, changed_digest)


if __name__ == "__main__":
    unittest.main()
