"""Exercise isolated request identity and PR delivery through the public CLI."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from threading import Barrier, Event
from typing import Any
from unittest.mock import patch

from factory.cli import main
from factory.database.sqlite.isolated_run_registry import Registry
from factory.environment import use_environment
from factory.isolated_runs import worktree
from factory.isolated_runs.contracts import Request, Result, Run
from factory.isolated_runs.diagnostics import live_status
from factory.isolated_runs.git_archive import capture_git
from factory.isolated_runs.history import Manifest
from factory.isolated_runs.hosts import connection_material
from factory.isolated_runs.project import git, run_directory
from factory.paths import FACTORY_ROOT
from factory.runtime.workflow_core import atomic_json, digest

CONFIG = ".factory/factory.yaml"
ALTERNATE = ".factory/alternate.yaml"
PR_URL = "https://github.example/owner/project/pull/42"


class IsolatedRunsCliTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary).resolve() / "project"
        self.root.mkdir()
        self.registry = Registry(self.root)
        git(self.root, "init", "-b", "main")
        git(self.root, "config", "user.name", "Run fixture")
        git(self.root, "config", "user.email", "run@example.invalid")
        (self.root / ".factory/graphs").mkdir(parents=True)
        source = FACTORY_ROOT / "tooling/tests/data/factory.yaml"
        for name in (CONFIG, ALTERNATE):
            shutil.copyfile(source, self.root / name)
        shutil.copyfile(
            FACTORY_ROOT / "graphs/isolated-run.yaml",
            self.root / ".factory/graphs/isolated-run.yaml",
        )
        (self.root / ".gitignore").write_text(".factory/memory/\n.factory/diagnostics/\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "fixture")
        self.wake = self.enterContext(patch("factory.isolated_runs.cli.wake"))

    def args(self, *args: str, config: str = CONFIG) -> list[str]:
        return ["runs", "--workspace", str(self.root), "--config", config, *args, "--json"]

    def command(self, *args: str, config: str = CONFIG, code: int = 0) -> dict[str, Any]:
        output = io.StringIO()
        with redirect_stdout(output):
            actual = main(self.args(*args, config=config))
        payload = json.loads(output.getvalue())
        self.assertEqual(actual, code, payload)
        result = payload["result"] if actual == 0 else payload["error"]
        assert isinstance(result, dict)
        return result

    def submit(self, key: str, *options: str) -> str:
        result = self.command(
            "submit", "--key", key, "--task", "fixture", "--mode", "worktree", *options
        )
        return str(result["id"])

    def container_config(self) -> None:
        config = self.root / CONFIG
        config.write_text(
            config.read_text().replace(
                "execution:\n", "execution:\n  container: {image: example.invalid/test:fixture}\n"
            )
        )
        git(self.root, "add", CONFIG)
        git(self.root, "commit", "-m", "container configuration")

    def host_config(self, raw: str) -> None:
        git(self.root, "config", "core.excludesFile", "/dev/null")
        exclude = self.root / ".git/info/exclude"
        if ".factory/hosts.local.yaml" not in exclude.read_text():
            with exclude.open("a", encoding="utf-8") as stream:
                stream.write("\n.factory/hosts.local.yaml\n.factory/.env\n")
        (self.root / ".factory/hosts.local.yaml").write_text(raw)

    def test_remote_submit_pins_private_target_and_reconciles_original_arguments(self) -> None:
        self.container_config()
        host = (
            "hosts:\n  rack:\n    provider: opensandbox\n"
            "    endpoint: https://RACK.example.invalid:443/\n    api_key_env: FIXTURE_KEY\n"
            "    egress_targets: [Models.example.invalid]\n"
            "  other: {provider: opensandbox, endpoint: null}\n"
        )
        self.host_config(host)
        args = ("submit", "--key", "remote-test", "--task", "fixture", "--mode", "container")
        answer = self.command(*args, "--host", "rack")
        run = self.registry.get(str(answer["id"]))
        assert run.target is not None
        self.assertEqual(run.target.origin, "https://rack.example.invalid")
        self.assertEqual(run.target.egress_targets, ("models.example.invalid",))
        self.assertEqual(answer["request"]["host"], "rack")
        self.assertNotIn("target", answer)
        self.assertNotIn("FIXTURE_KEY", json.dumps(answer))
        self.assertNotIn(
            "example.invalid", json.dumps(answer).replace("example.invalid/test:fixture", "")
        )
        (self.root / ".factory/.env").write_text("FIXTURE_KEY=from-file\n")
        with use_environment({"FIXTURE_KEY": "from-process"}):
            first = connection_material(self.root, run.target)
            self.assertEqual(first.api_key, "from-process")
        with use_environment({}):
            second = connection_material(self.root, run.target)
            self.assertEqual(second.api_key, "from-file")
        self.assertNotEqual(first.generation, second.generation)
        with use_environment({"FIXTURE_KEY": ""}), self.assertRaisesRegex(ValueError, "API key"):
            connection_material(self.root, run.target)
        self.host_config(
            host.replace("RACK.example.invalid", "new.example.invalid").replace(
                "Models.example.invalid", "replacement.example.invalid"
            )
        )
        git(self.root, "commit", "--allow-empty", "-m", "move base")
        self.assertEqual(self.command(*args, "--host", "rack"), answer)
        error = self.command(*args, "--host", "other", code=1)
        self.assertIn("different inputs", error["message"])
        self.assertIn("different inputs", self.command(*args, code=1)["message"])
        self.assertEqual(self.registry.list(), [run])

    def test_remote_submit_rejects_egress_rules_outside_the_trusted_host_contract(self) -> None:
        self.container_config()
        args = ("submit", "--key", "remote-test", "--task", "fixture", "--mode", "container")
        for value, expected in (
            ('["*.example.invalid"]', "fully qualified DNS names"),
            ('["https://models.example.invalid"]', "fully qualified DNS names"),
            ('["models.example.invalid:443"]', "fully qualified DNS names"),
            ('["models.example.invalid", "Models.example.invalid"]', "fully qualified DNS names"),
            ('["rack.example.invalid"]', "management host"),
            ('["other.example.invalid"]', "management host"),
        ):
            with self.subTest(value=value):
                self.host_config(
                    "hosts:\n  rack:\n    provider: opensandbox\n"
                    "    endpoint: https://rack.example.invalid\n    api_key_env: FIXTURE_KEY\n"
                    f"    egress_targets: {value}\n"
                    "  other: {provider: opensandbox, endpoint: https://other.example.invalid}\n"
                )
                problem = self.command(*args, "--host", "rack", code=1)
                self.assertIn(expected, problem["message"])
                self.assertNotIn("example.invalid", problem["message"])
        self.assertEqual(self.registry.list(), [])
        self.wake.assert_not_called()

    def test_rejected_remote_submit_creates_no_requests_or_reservations(self) -> None:
        self.container_config()
        args = ("submit", "--key", "remote-test", "--task", "fixture")
        self.host_config(
            "hosts:\n  k8s: {provider: kubernetes-sandbox, ca_file: '/untrusted.pem'}\n"
            "  incomplete: {provider: opensandbox, endpoint: null}\n"
            "  origin: {provider: opensandbox, endpoint: 'https://x.example.invalid:443/'}\n"
            "  duplicate: {provider: opensandbox, endpoint: 'https://X.example.invalid', "
            "api_key_env: CREDENTIAL}\n"
        )
        for name, mode, expected in (
            ("k8s", "container", "not supported"),
            ("absent", "container", "Unknown sandbox host"),
            ("incomplete", "container", "Invalid selected"),
            ("duplicate", "container", "unique normalized origin"),
            ("k8s", "worktree", "requires container"),
        ):
            with self.subTest(name=name, mode=mode):
                problem = self.command(*args, "--mode", mode, "--host", name, code=1)
                self.assertIn(expected, problem["message"])
                self.assertNotIn("untrusted.pem", problem["message"])
        self.assertEqual(self.registry.list(), [])
        self.wake.assert_not_called()

    def test_host_graph_rejects_missing_duplicate_and_unusable_outcomes_before_submit(self) -> None:
        self.container_config()
        self.host_config(
            "hosts:\n  rack: {provider: opensandbox, endpoint: https://rack.example.invalid, "
            "api_key_env: FIXTURE_KEY}\n"
        )
        path = self.root / ".factory/graphs/isolated-run.yaml"
        base = path.read_text()
        route = "      - {outcome: opensandbox, target: cleanup}\n"
        for replacement, expected in (
            ("", "missing outcomes"),
            (route + route, "duplicate outcome opensandbox"),
            (route.replace("}", ", requires: [docker]}"), "outcome opensandbox cannot match"),
            (route.replace("cleanup", "finalize"), "wrong target for outcome opensandbox"),
        ):
            with self.subTest(expected=expected):
                path.write_text(base.replace(route, replacement))
                git(self.root, "add", str(path))
                git(self.root, "commit", "-m", "graph fixture")
                error = self.command(
                    "submit",
                    "--key",
                    "graph",
                    "--task",
                    "fixture",
                    "--mode",
                    "container",
                    "--host",
                    "rack",
                    code=1,
                )
                self.assertIn(expected, error["message"])
        self.assertEqual(self.registry.list(), [])
        self.wake.assert_not_called()

    def test_same_key_requires_same_config_even_when_head_changes(self) -> None:
        request = ("submit", "--key", "same", "--task", "fixture", "--mode", "worktree")
        original = self.command(*request)
        git(self.root, "commit", "--allow-empty", "-m", "move HEAD")
        self.assertEqual(self.command(*request, config=str(self.root / CONFIG)), original)
        error = self.command(*request, config=ALTERNATE, code=1)
        self.assertIn("different inputs", error["message"])
        self.assertEqual([run.id for run in self.registry.list()], [original["id"]])
        self.assertEqual(self.wake.call_count, 2)
        self.assertFalse((self.root.parent / f"project-factory-{original['id']}").exists())

    def test_concurrent_same_key_for_different_configs_registers_once(self) -> None:
        checked = Barrier(2, timeout=10)
        existing: Callable[..., Run | None] = Registry.existing

        def overlap(registry: Registry, request: Request, *config: str) -> Run | None:
            prior = existing(registry, request, *config)
            checked.wait()
            return prior

        def submit(config: str) -> int:
            return main(
                self.args(
                    "submit",
                    "--key",
                    "same",
                    "--task",
                    "fixture",
                    "--mode",
                    "worktree",
                    config=config,
                )
            )

        with (
            patch.object(Registry, "existing", autospec=True, side_effect=overlap),
            patch("factory.isolated_runs.cli.emit_json"),
            patch("factory.cli.emit_error") as error,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            codes = sorted(pool.map(submit, (CONFIG, ALTERNATE)))
        self.assertEqual(codes, [0, 1])
        self.assertIn("different inputs", str(error.call_args))
        self.assertEqual(len(self.registry.list()), 1)
        self.wake.assert_called_once()
        self.assertFalse(list(self.root.parent.glob("project-factory-*")))

    def finish(self, run_id: str) -> str:
        """Supply an accepted commit and a real Git bundle in place of a live Implement."""
        self.registry.admit(lambda _: 1)
        run = self.registry.get(run_id)
        self.assertTrue(run.reserved)
        assert run.base is not None
        branch = git(self.root, "branch", "--show-current")
        git(self.root, "switch", "--detach", run.base.commit)
        (self.root / "result.txt").write_text(run_id)
        git(self.root, "add", "result.txt")
        git(self.root, "commit", "-m", "accepted")
        accepted = git(self.root, "rev-parse", "HEAD")
        archive = run_directory(self.root, run_id) / "archive"
        evidence = capture_git(self.root, run_id, run.base.commit, accepted, archive)
        git(self.root, "switch", branch)
        result = Result(outcome="completed", reason="fixture", accepted_sha=accepted)
        manifest = Manifest(
            run_id=run_id, result=result, git=evidence, journal_sha256=None, metrics={}
        )
        atomic_json(archive / "manifest.json", manifest.model_dump(mode="json"))
        self.registry.change(
            run_id,
            lambda record: record.model_copy(
                update={"result": result, "archive": archive.relative_to(self.root).as_posix()}
            ),
        )
        self.registry.finalize(run_id)
        return accepted

    def develop_parent(self) -> str:
        git(self.root, "switch", "-c", "develop")
        git(self.root, "commit", "--allow-empty", "-m", "develop only")
        parent = self.submit("develop-parent")
        self.finish(parent)
        git(self.root, "switch", "main")
        return parent

    def observe_prs(self) -> list[tuple[str, str, str]]:
        """Use local Git for pushes and an in-memory GitHub CLI for PR receipts."""
        remote = self.root.parent / "remote.git"
        git(self.root, "init", "--bare", str(remote))
        git(self.root, "remote", "add", "origin", str(remote))
        branches = git(
            self.root, "for-each-ref", "--format=%(refname:short)", "refs/heads"
        ).splitlines()
        git(self.root, "push", "origin", *branches)
        records: list[tuple[str, str, str]] = []

        def gh(_root: Path, action: str, *args: str) -> subprocess.CompletedProcess[str]:
            head = args[args.index("--head") + 1]
            if action == "create":
                base = args[args.index("--base") + 1]
                sha = git(remote, "rev-parse", f"refs/heads/{head}")
                records.append((head, base, sha))
                return subprocess.CompletedProcess([], 0, PR_URL, "")
            receipts = [
                {
                    "url": PR_URL,
                    "baseRefName": base,
                    "headRefName": ref,
                    "headRefOid": sha,
                    "isCrossRepository": False,
                }
                for ref, base, sha in records
                if ref == head
            ]
            return subprocess.CompletedProcess([], 0, json.dumps(receipts), "")

        self.enterContext(
            patch(
                "factory.isolated_runs.delivery._github_repository",
                return_value="github.example/owner/project",
            )
        )
        self.enterContext(patch("factory.isolated_runs.delivery._gh", side_effect=gh))
        return records

    def assert_explicit_delivery(
        self, child: str, accepted: str, records: list[tuple[str, str, str]]
    ) -> None:
        first = self.command("pr", child, "--base", "develop")
        self.assertEqual(first["accepted_sha"], accepted)
        self.assertEqual(first["delivery"], PR_URL)
        self.assertEqual(self.command("pr", child, "--base", "develop"), first)
        self.assertEqual(records, [(f"factory/isolated/{child}", "develop", accepted)])

    def test_cross_branch_dependency_blocks_requested_pr_until_owner_selects_base(self) -> None:
        parent = self.develop_parent()
        records = self.observe_prs()
        child = self.submit("cross-branch", "--after", parent, "--pr")
        accepted = self.finish(child)
        with patch("factory.isolated_runs.host.time.sleep"):
            self.command("serve")
        self.assertEqual(records, [])
        error = self.command("status", child)["delivery_error"]
        self.assertIn("--base", error or "")
        self.assertEqual(git(self.root, "ls-remote", "origin", "refs/heads/factory/*"), "")
        self.assert_explicit_delivery(child, accepted, records)
        status = self.command("status", child)
        self.assertTrue(status["requested_delivery_done"])
        self.assertIsNone(status["delivery_error"])
        self.assertFalse(self.registry.pending_publication())

    def test_retargeted_dependency_blocks_manual_pr_before_any_push(self) -> None:
        develop = self.develop_parent()
        same_branch = self.submit("main-parent")
        self.finish(same_branch)
        child = self.submit("retargeted", "--after", same_branch)
        self.command("after", child, develop)
        accepted = self.finish(child)
        records = self.observe_prs()
        error = self.command("pr", child, code=1)
        self.assertIn("--base", error["message"])
        self.assertEqual(records, [])
        self.assertEqual(git(self.root, "ls-remote", "origin", "refs/heads/factory/*"), "")
        self.assert_explicit_delivery(child, accepted, records)

    def test_independent_run_uses_the_recorded_branch(self) -> None:
        git(self.root, "switch", "-c", "develop")
        isolated = self.submit("independent")
        accepted = self.finish(isolated)
        git(self.root, "switch", "main")
        records = self.observe_prs()
        published = self.command("pr", isolated)
        self.assertEqual(published["accepted_sha"], accepted)
        self.assertEqual(records, [(f"factory/isolated/{isolated}", "develop", accepted)])

    def test_deeper_cross_branch_dependency_requires_explicit_base_at_submission(self) -> None:
        develop = self.develop_parent()
        main = self.submit("middle", "--after", develop)
        self.finish(main)
        records = self.observe_prs()
        child = self.submit("last", "--after", main, "--pr", "--base", "develop")
        accepted = self.finish(child)
        self.assertIn("--base", self.command("pr", child, code=1)["message"])
        self.assertEqual(records, [])
        with patch("factory.isolated_runs.host.time.sleep"):
            self.command("serve")
        self.assert_explicit_delivery(child, accepted, records)
        self.assertTrue(self.command("status", child)["requested_delivery_done"])

    def test_retarget_to_same_branch_allows_automatic_pr(self) -> None:
        develop = self.develop_parent()
        main = self.submit("main-parent")
        self.finish(main)
        records = self.observe_prs()
        child = self.submit("retargeted", "--after", develop, "--pr")
        self.command("after", child, main)
        accepted = self.finish(child)
        with patch("factory.isolated_runs.host.time.sleep"):
            self.command("serve")
        self.assertEqual(records, [(f"factory/isolated/{child}", "main", accepted)])
        self.assertTrue(self.command("status", child)["requested_delivery_done"])

    def test_pr_recipient_is_pinned_before_publish_despite_origin_and_pushurl_changes(self) -> None:
        original = "https://github.example/team/original.git"
        changed = "https://github.example/team/changed.git"
        git(self.root, "remote", "add", "origin", original)
        run_id = self.submit("recipient", "--pr")
        self.finish(run_id)
        with patch("factory.isolated_runs.publication.deliver_pr") as publish:
            git(self.root, "remote", "set-url", "origin", changed)
            self.assertIn("original GitHub remote", self.command("pr", run_id, code=1)["message"])
            git(self.root, "remote", "set-url", "origin", original)
            git(self.root, "remote", "set-url", "--push", "origin", changed)
            self.assertIn("different repositories", self.command("pr", run_id, code=1)["message"])
            publish.assert_not_called()
        self.assertNotIn("pr_recipient", self.command("status", run_id))

    def test_verify_archive_is_read_only_and_uses_one_verified_snapshot(self) -> None:
        run_id = self.submit("verified")
        self.registry.admit(lambda _: 1)
        run = self.registry.get(run_id)
        result = Result(outcome="cancelled", reason="fixture")
        directory = run_directory(self.root, run_id) / "archive"
        manifest = Manifest(
            run_id=run_id,
            result=result,
            git=None,
            journal_sha256=None,
            metrics={},
            format_version=2,
        )
        directory.mkdir(parents=True)
        path = directory / "manifest.json"
        previous = manifest.model_dump(
            mode="json", exclude={"run_wait_intervals", "worker_wait_intervals"}
        )
        atomic_json(path, previous)
        previous.pop("metrics")
        previous_hash = digest(json.dumps(previous, sort_keys=True, separators=(",", ":")).encode())
        self.assertEqual(manifest.identity, previous_hash)
        self.registry.change(
            run_id,
            lambda current: current.model_copy(
                update={
                    "archive": directory.relative_to(self.root).as_posix(),
                    "archive_sha256": previous_hash,
                    "result": result,
                }
            ),
        )
        self.registry.finalize(run_id)
        db = self.root / ".factory/memory/workflow.sqlite3"
        before = db.read_bytes()
        self.assertEqual(self.command("verify", run_id)["registry_match"], "matched")
        with patch("factory.isolated_runs.cli.control_root") as control:
            offline = self.command("verify", run_id, "--archive", str(directory))
            control.assert_not_called()
        self.assertEqual(offline["registry_match"], "not_checked")
        self.assertEqual(db.read_bytes(), before)
        backup = directory / "different.json"
        path.rename(backup)
        if getattr(os, "mkfifo", None) is not None:
            os.mkfifo(path)
            payload = self.raw_verify(run.id, directory)
            self.assertEqual(payload["integrity"], "invalid")
            path.unlink()
        os.link(backup, path)
        self.assertEqual(self.raw_verify(run_id, directory)["integrity"], "invalid")

    def raw_verify(self, run_id: str, directory: Path) -> dict[str, Any]:
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(self.args("verify", run_id, "--archive", str(directory)))
        self.assertEqual(code, 1)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["ok"])
        result = payload["result"]
        assert isinstance(result, dict)
        return result

    def test_queued_live_status_is_read_only_and_does_not_initialize_receiver(self) -> None:
        run_id = self.submit("queued")
        directory = run_directory(self.root, run_id)
        database = self.root / ".factory/memory/workflow.sqlite3"
        before = database.read_bytes()
        self.assertNotIn("live", self.command("status", run_id))
        with patch("factory.isolated_runs.diagnostics.Environment") as environment:
            for _ in range(2):
                reading = self.command("status", run_id, "--live")["live"]
                self.assertEqual(reading["resource_state"], "not_created")
                self.assertEqual(reading["probe"], "not_checked")
                self.assertEqual(reading["assessment"], "waiting")
            environment.assert_not_called()
        self.assertFalse(directory.exists())
        self.assertEqual(database.read_bytes(), before)

    def test_live_status_reports_wrong_worktree_branch_as_an_ownership_mismatch(self) -> None:
        run_id = self.submit("other-branch")
        self.registry.admit(lambda _: 1)
        path = worktree.create(self.root, self.registry.get(run_id))
        self.addCleanup(git, self.root, "worktree", "remove", "--force", str(path))
        self.registry.change(
            run_id,
            lambda run: run.transition("ready", resource_id=str(path), prepared_at=1.0),
        )
        git(path, "switch", "-c", "unrelated-fixture-branch")
        before = (self.root / ".factory/memory/workflow.sqlite3").read_bytes()
        with patch("factory.isolated_runs.environment.Environment.observe") as observe:
            live = self.command("status", run_id, "--live")["live"]
            observe.assert_not_called()
        self.assertEqual(live["probe"], "ownership_mismatch")
        self.assertEqual(live["recommendation"], "inspect")
        self.assertEqual((self.root / ".factory/memory/workflow.sqlite3").read_bytes(), before)

    def test_live_status_deadline_stops_the_worktree_observer_process(self) -> None:
        run_id = self.submit("probe-deadline")
        self.registry.admit(lambda _: 1)
        checkout = worktree.create(self.root, self.registry.get(run_id))
        self.addCleanup(git, self.root, "worktree", "remove", "--force", str(checkout))
        run = self.registry.change(
            run_id,
            lambda value: value.transition("ready", resource_id=str(checkout), prepared_at=1),
        )
        entered, finished = Event(), Event()
        call = worktree.call

        def traced(*args: Any, **kwargs: Any) -> str:
            entered.set()
            try:
                return call(*args, **kwargs)
            finally:
                finished.set()

        command = (sys.executable, "-c", "import time; time.sleep(4)")
        with (
            patch.object(worktree, "receiver_command", return_value=command),
            patch.object(worktree, "call", side_effect=traced),
        ):
            live = live_status(self.root, run, timeout=1)["live"]
            self.assertTrue(entered.is_set())
            self.assertTrue(finished.wait(2), "Diagnostic subprocess outlived its deadline")
        assert isinstance(live, dict)
        self.assertEqual(
            (live["resource_state"], live["probe_layer"], live["probe"]),
            ("present", "observer", "timeout"),
        )
        self.assertEqual(self.registry.get(run_id), run)

    def test_live_status_discards_process_facts_when_cleanup_changes_checkpoint(self) -> None:
        run_id = self.submit("cleanup-race")
        self.registry.admit(lambda _: 1)
        self.registry.change(
            run_id, lambda run: run.transition("ready", resource_id="fixture", prepared_at=1.0)
        )

        def measure(_root: Path, _run: Run, replies: Any) -> None:
            replies.put(
                {
                    "resource_state": "stopped",
                    "probe": "ok",
                    "probe_layer": "observer",
                    "exit_code": 42,
                    "oom_killed": True,
                    "last_event": "previous-process",
                    "last_progress_at": "2000-01-01T00:00:00Z",
                    "active_commands": [{"stage": "previous-process"}],
                    "routes": [{"profile": "previous-process"}],
                }
            )
            self.registry.change(
                run_id, lambda run: run.model_copy(update={"cleanup_requested": True})
            )
            replies.put({})

        with patch("factory.isolated_runs.diagnostics._measure", side_effect=measure):
            live = self.command("status", run_id, "--live")["live"]
        self.assertEqual((live["probe"], live["probe_layer"]), ("stale", "registry"))
        self.assertIsNone(live["exit_code"])
        self.assertIsNone(live["oom_killed"])
        self.assertEqual(live["last_event"], "prepared")
        self.assertEqual(live["progress_source"], "registry")
        self.assertNotIn("active_commands", live)
        self.assertNotIn("routes", live)
