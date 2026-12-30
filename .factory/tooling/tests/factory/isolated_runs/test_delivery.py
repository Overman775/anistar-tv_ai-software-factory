from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import call, create_autospec, patch

import pytest
import yaml

from factory.cli import main
from factory.contracts.admission import WorkerScope
from factory.database.provider import current_database
from factory.database.sqlite import isolated_run_history, workflow_db
from factory.database.sqlite.isolated_run_registry import (
    Registry,
    _bind_result,
    _receipt_authority,
    _store,
)
from factory.environment import settings, use_environment
from factory.isolated_runs.archive_files import (
    JournalEvidence,
    ReceiptGit,
    ReceiptWaits,
    ResultReceipt,
)
from factory.isolated_runs.binding import CONTROL, Lease, read_binding, worker_ticket
from factory.isolated_runs.contracts import (
    Base,
    CollectionGrant,
    PullRequestRecipient,
    Request,
    Result,
    Run,
)
from factory.isolated_runs.delivery import DeliveryError, RemoteDestination, deliver_pr
from factory.isolated_runs.docker import WORKSPACE
from factory.isolated_runs.environment import Environment
from factory.isolated_runs.git_archive import retain_local_git, verify_retained_git
from factory.isolated_runs.host import Host, _lock_path
from factory.isolated_runs.hosts import HostTarget
from factory.isolated_runs.opensandbox import OpenSandboxAdapter, SandboxResource
from factory.isolated_runs.project import submit
from factory.isolated_runs.receiver_commands import worktree_grant
from factory.isolated_runs.scheduler import Reachability
from factory.paths import FACTORY_ROOT
from factory.processes.engine import start
from factory.processes.publication import identity
from factory.runtime import graph_inputs
from factory.runtime.scheduling import lifecycle_graph
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import Invalid, digest, lock
from tests import CLI
from tests.factory.planning.fixture_plan import PLAN
from tests.factory.runtime.workflow_fixture import WorkflowFixture


def git(root: Path, *argv: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *argv],
        capture_output=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()


@pytest.mark.level("integration")
class DeliveryTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.remote = self.root / "remote.git"
        self.checkout = self.root / "checkout"
        git(self.root, "init", "--bare", str(self.remote))
        git(self.root, "init", "--initial-branch=main", str(self.checkout))
        git(self.checkout, "config", "user.name", "Test")
        git(self.checkout, "config", "user.email", "test@example.invalid")
        git(self.checkout, "remote", "add", "origin", str(self.remote))
        git(self.checkout, "commit", "--allow-empty", "-m", "base")
        self.base = git(self.checkout, "rev-parse", "HEAD")
        git(self.checkout, "push", "origin", "main")
        git(self.checkout, "commit", "--allow-empty", "-m", "accepted")
        self.accepted = git(self.checkout, "rev-parse", "HEAD")
        self.ref = "refs/heads/factory/isolated/one"
        self.target = RemoteDestination(
            PullRequestRecipient(remote="origin", repository="github.example/owner/project"),
            str(self.remote),
        )

    def test_lost_pull_request_receipt_recovers_existing_immutable_result(self) -> None:
        url = "https://github.example/owner/project/pull/42"
        receipt = subprocess.CompletedProcess(
            [],
            0,
            json.dumps(
                [
                    {
                        "url": url,
                        "baseRefName": "main",
                        "headRefName": "factory/isolated/one",
                        "headRefOid": self.accepted,
                        "isCrossRepository": False,
                    }
                ]
            ),
            "",
        )
        missing = subprocess.CompletedProcess([], 0, "[]", "")
        lost = subprocess.CompletedProcess([], 1, "", "lost response")
        with patch(
            "factory.isolated_runs.delivery._gh", side_effect=[missing, lost, receipt, receipt]
        ) as gh:
            self.assertEqual(
                deliver_pr(self.checkout, "one", self.accepted, "main", self.target), url
            )
            self.assertEqual(
                deliver_pr(self.checkout, "one", self.accepted, "main", self.target), url
            )
        lookup = call(
            self.checkout,
            "list",
            "--repo",
            "github.example/owner/project",
            "--state",
            "all",
            "--head",
            "factory/isolated/one",
            "--base",
            "main",
            "--json",
            "url,headRefOid,headRefName,baseRefName,isCrossRepository",
            "--limit",
            "100",
        )
        create = call(
            self.checkout,
            "create",
            "--repo",
            "github.example/owner/project",
            "--head",
            "factory/isolated/one",
            "--base",
            "main",
            "--title",
            "accepted",
            "--body",
            f"OverFactory run `one` accepted commit `{self.accepted}`.",
        )
        self.assertEqual(gh.call_args_list, [lookup, create, lookup, lookup])
        self.assertEqual(git(self.remote, "rev-parse", self.ref), self.accepted)
        self.assertEqual(git(self.checkout, "for-each-ref", self.ref), "")
        self.assertEqual(git(self.checkout, "symbolic-ref", "--short", "HEAD"), "main")

    def test_changed_head_during_local_create_checkpoint_stops_before_gh_create(self) -> None:
        missing = subprocess.CompletedProcess([], 0, "[]", "")

        def move_head() -> None:
            git(self.remote, "update-ref", self.ref, self.base, self.accepted)

        with patch("factory.isolated_runs.delivery._gh", return_value=missing) as gh:
            with self.assertRaisesRegex(DeliveryError, "head changed before pull request"):
                deliver_pr(
                    self.checkout,
                    "one",
                    self.accepted,
                    "main",
                    self.target,
                    before_create=move_head,
                )
            with self.assertRaisesRegex(DeliveryError, "Cannot prove the previous"):
                deliver_pr(
                    self.checkout,
                    "one",
                    self.accepted,
                    "main",
                    self.target,
                    reconcile_only=True,
                )
        self.assertEqual([record.args[1] for record in gh.call_args_list], ["list", "list"])
        self.assertEqual(git(self.remote, "rev-parse", self.ref), self.base)

    def test_changed_head_inside_gh_create_remains_unconfirmed_on_retry(self) -> None:
        created = False

        def boundary(_root: Path, command: str, *_args: str) -> subprocess.CompletedProcess[str]:
            nonlocal created
            if command == "create":
                self.assertFalse(created)
                created = True
                git(self.remote, "update-ref", self.ref, self.base, self.accepted)
                return subprocess.CompletedProcess([], 1, "", "response lost")
            receipt = (
                [
                    {
                        "url": "https://github.example/owner/project/pull/42",
                        "baseRefName": "main",
                        "headRefName": "factory/isolated/one",
                        "headRefOid": self.base,
                        "isCrossRepository": False,
                    }
                ]
                if created
                else []
            )
            return subprocess.CompletedProcess([], 0, json.dumps(receipt), "")

        with patch("factory.isolated_runs.delivery._gh", side_effect=boundary) as gh:
            for reconcile_only in (False, True):
                with self.assertRaisesRegex(DeliveryError, "different head"):
                    deliver_pr(
                        self.checkout,
                        "one",
                        self.accepted,
                        "main",
                        self.target,
                        reconcile_only=reconcile_only,
                    )
        self.assertEqual(
            [record.args[1] for record in gh.call_args_list], ["list", "create", "list", "list"]
        )
        self.assertEqual(git(self.remote, "rev-parse", self.ref), self.base)

    def test_remote_branch_conflict_is_preserved_without_creating_pr(self) -> None:
        git(self.checkout, "push", "origin", f"{self.base}:{self.ref}")
        missing = subprocess.CompletedProcess([], 0, "[]", "")
        with patch("factory.isolated_runs.delivery._gh", return_value=missing) as gh:
            with self.assertRaisesRegex(DeliveryError, "different commit"):
                deliver_pr(self.checkout, "one", self.accepted, "main", self.target)
        self.assertEqual([call.args[1] for call in gh.call_args_list], ["list"])
        self.assertEqual(git(self.remote, "rev-parse", self.ref), self.base)

    def test_explicit_pr_delivery_respects_the_repositories_pre_push_hook(self) -> None:
        hooks = self.checkout / ".git/hooks"
        hook = hooks / "pre-push"
        hook.write_text(
            "#!/bin/sh\nprintf 'push blocked by fixture\\n' >&2\nexit 1\n", encoding="utf-8"
        )
        hook.chmod(0o755)
        missing = subprocess.CompletedProcess([], 0, "[]", "")
        with patch("factory.isolated_runs.delivery._gh", return_value=missing) as gh:
            with self.assertRaisesRegex(DeliveryError, "pre-push hook"):
                deliver_pr(self.checkout, "one", self.accepted, "main", self.target)
        self.assertEqual([call.args[1] for call in gh.call_args_list], ["list"])
        self.assertEqual(git(self.remote, "for-each-ref", self.ref), "")


@pytest.mark.level("integration")
class IntakeTest(unittest.TestCase):
    CONFIG = ".factory/factory.yaml"

    def setUp(self) -> None:
        self.fixture = WorkflowFixture(self.addCleanup, programmatic=True)
        self.root = self.fixture.root

        def control_roles(raw: dict[str, object]) -> None:
            workers = raw["agent_workers"]
            assert isinstance(workers, dict)
            workers["implementer"]["capabilities"]["web"] = False

        config = self.fixture.config_file(control_roles)
        (config.parent / "project/fixture.yaml").write_text(self.fixture.profile_text())
        config.parent.rename(self.root / ".factory")
        (self.root / ".gitignore").write_text(".factory/memory/*\n!.factory/memory/USER.md\n")
        git(self.root, "init", "--initial-branch=main")
        git(self.root, "config", "user.name", "Test")
        git(self.root, "config", "user.email", "test@example.invalid")

    def commit(self) -> None:
        git(self.root, "add", ".")
        git(self.root, "commit", "--allow-empty", "-m", "input")

    def test_source_opensandbox_prepares_a_public_predecessor_without_its_transfer(self) -> None:
        self.commit()
        base = git(self.root, "rev-parse", "HEAD")
        (self.root / "accepted.txt").write_text("predecessor\n")
        self.commit()
        accepted = git(self.root, "rev-parse", "HEAD")
        definition = (FACTORY_ROOT / "graphs/isolated-run.yaml").read_text()
        registry = Registry(self.root)
        parent_id = "run-000000000001"
        request = Request(key="parent", task="fixture", mode="worktree")
        parent = Run(
            id=parent_id,
            request=request,
            definition=definition,
            definition_sha256=digest(definition.encode()),
            config_path=self.CONFIG,
            mode="worktree",
            profile_id="unit-fixture",
            collection=CollectionGrant(allowed=False, policy_sha256="0" * 64),
            source_branch="main",
            base=Base(commit=base, branch="main"),
            created_at=1,
            stage="finalize",
            finished_at=2,
            result=Result(
                outcome="completed",
                reason="fixture",
                accepted_sha=accepted,
            ),
        )
        registry.submit(request, parent.config_path, lambda: parent)
        retained = retain_local_git(self.root, parent.id, self.root, base, accepted, scope=None)
        with workflow_db.database(self.root, control=True) as db:
            db.execute("BEGIN IMMEDIATE")
            owner, inputs = _receipt_authority(db, parent)
            assert parent.result is not None
            receipt = ResultReceipt(
                owner=owner,
                input=inputs,
                result=parent.result,
                evidence=JournalEvidence(
                    seal="a" * 64,
                    inventory_digest="b" * 64,
                    packet_digest="c" * 64,
                    lessons_digest="d" * 64,
                ),
                git=ReceiptGit(kind="accepted", base=base, head=accepted, tree=retained.tree_sha),
                waits=ReceiptWaits(run_intervals=(), worker_intervals_by_dispatch={}),
            )
            _store(db, _bind_result(db, parent, receipt))
        target = HostTarget(
            name="rack", origin="https://rack.example.invalid", key_env="FIXTURE_KEY"
        )
        child_request = Request(
            key="child",
            mode="container",
            host=target.name,
            task="fixture",
            predecessor=parent.id,
        )
        child = Run(
            id="run-000000000002",
            request=child_request,
            definition=definition,
            definition_sha256=parent.definition_sha256,
            config_path=self.CONFIG,
            mode="container",
            predecessor=parent.id,
            source_branch="main",
            target=target,
            image="fixture:one",
            created_at=3,
            stage="queued",
        )
        registry.submit(child_request, child.config_path, lambda: child)
        remote = self.root / "sandbox"
        remote.mkdir()
        git(remote, "init", "--quiet")
        transport: list[Path] = []

        def verify(candidate: Run) -> None:
            # The installed Worktree tests exercise the real sealed-journal reader.
            assert candidate.predecessor == parent.id
            assert candidate.predecessor_result_id == receipt.result_id
            assert candidate.base is not None and candidate.base.commit == accepted
            assert verify_retained_git(self.root, parent.id, retained, scope=None) == retained
            registry.require_public_base(accepted)

        def prepare(_resource: SandboxResource, bundle: Path, **inputs: Any) -> dict[str, object]:
            transport.append(bundle)
            git(remote, "fetch", "--no-tags", str(bundle), inputs["bundle_ref"])
            self.assertEqual(git(remote, "rev-parse", "FETCH_HEAD"), accepted)
            self.assertEqual(git(remote, "rev-parse", "FETCH_HEAD^{tree}"), retained.tree_sha)
            self.assertEqual(git(remote, "show", "FETCH_HEAD:accepted.txt"), "predecessor")
            return {"last_preparation_stage": "profile-check"}

        resource = SandboxResource(id="fixture", run_id=child.id, image="fixture:one")
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        adapter.prepare.side_effect = prepare
        with (
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
            use_environment({**settings(), "FIXTURE_KEY": "fixture-only"}),
        ):
            registry.admit(
                lambda _run: 1,
                {target.connection: Reachability()},
                verify_predecessor=verify,
            )
            child = registry.get(child.id)
            self.assertTrue(child.reserved)
            self.assertEqual(child.predecessor_result_id, receipt.result_id)
            child = registry.change(
                child.id,
                lambda run: run.model_copy(
                    update={"resource_id": resource.id, "start_attempt_id": "e" * 32}
                ),
            )
            environment = Environment(self.root, child)
            with self.assertRaisesRegex(Invalid, "Predecessor custody was not verified"):
                environment.prepare(resource, checkpoint=lambda: None)
            environment.prepare(resource, checkpoint=lambda: None, verify_predecessor=verify)
            self.assertEqual(len(transport), 1)
            self.assertFalse(transport[0].exists())
            accepted_ref = f"refs/factory/runs/{parent.id}/accepted"
            git(self.root, "update-ref", accepted_ref, base, accepted)
            with self.assertRaisesRegex(ValueError, "Git retention ref"):
                environment.prepare(resource, checkpoint=lambda: None, verify_predecessor=verify)
            self.assertEqual(adapter.prepare.call_count, 1)

    def test_queued_remote_submission_uses_pinned_timeout_after_configuration_edit(self) -> None:
        base_config = self.root / self.CONFIG
        config = base_config.with_name("remote.yaml")
        hosts = config.with_name("hosts.local.yaml")
        with (self.root / ".gitignore").open("a") as ignored:
            ignored.write(".factory/remote.yaml\n.factory/hosts.local.yaml\n")
        hosts.write_text(
            "hosts:\n  rack:\n    provider: opensandbox\n"
            "    endpoint: https://rack.example.invalid\n    api_key_env: FIXTURE_KEY\n"
        )
        policy = yaml.safe_load(base_config.read_text())
        policy["execution"].update(
            container={"image": "fixture:one"},
            answer_timeout=7,
            max_parallel_runs=2,
        )
        config.write_text(yaml.safe_dump(policy))
        self.commit()
        proposal = graph_inputs.propose(
            self.root, graph_inputs.PROPOSAL.validate_python(self.fixture.g)
        )
        request = Request(
            accept_local_commit=True, key="old", task=proposal, mode="container", host="rack"
        )
        first = submit(self.root, str(config), request)
        self.assertEqual(first.operation, "queue")
        policy["execution"]["answer_timeout"] = 12
        config.write_text(yaml.safe_dump(policy))
        self.assertEqual(submit(self.root, str(config), request), first)
        second = submit(self.root, str(config), request.model_copy(update={"key": "new"}))
        self.assertEqual((first.answer_timeout, second.answer_timeout), (7, 12))
        assert first.target is not None
        registry = Registry(self.root)
        registry.admit(Host(self.root)._run_limit, {first.target.connection: Reachability()})
        expected = ((first.id, 7), (second.id, 12))
        with patch.dict(os.environ, {"FIXTURE_KEY": "fixture-only"}):
            for run_id, timeout in expected:
                with self.subTest(timeout=timeout):
                    admitted = registry.change(
                        run_id,
                        lambda run: run.model_copy(
                            update={
                                "resource_id": "fixture",
                                "start_attempt_id": "a" * 32,
                            }
                        ),
                    )
                    self.assertEqual(admitted.operation, "preparation")
                    adapter = create_autospec(OpenSandboxAdapter, instance=True)
                    resource = SandboxResource(id="fixture", run_id=run_id, image="fixture:one")
                    with patch(
                        "factory.isolated_runs.environment.sandbox_adapter",
                        return_value=adapter,
                    ):
                        environment = Environment(self.root, admitted)
                        environment.prepare(resource, checkpoint=lambda: None)
                        overlay = adapter.prepare.call_args.kwargs["overlay"]
                        selected = config.relative_to(self.root).as_posix()
                        self.assertEqual(
                            yaml.safe_load(overlay[selected])["execution"]["answer_timeout"],
                            timeout,
                        )
                        self.assertEqual(
                            adapter.prepare.call_args.kwargs["binding"].answer_timeout,
                            timeout,
                        )
                        policy["execution"]["max_parallel_runs"] = 3
                        config.write_text(yaml.safe_dump(policy))
                        with self.assertRaisesRegex(Invalid, "Remote profile input changed"):
                            environment.prepare(resource, checkpoint=lambda: None)
                        self.assertEqual(adapter.prepare.call_count, 1)
                        policy["execution"]["max_parallel_runs"] = 2
                        config.write_text(yaml.safe_dump(policy))

    def test_shared_admission_checks_the_initial_route_before_later_profiles(self) -> None:
        config_path = self.root / self.CONFIG
        config = yaml.safe_load(config_path.read_text())
        config["execution"]["workspace"] = "shared"
        self.fixture.require_fixture_review()
        config["agent_workers"]["judge"].update(model="glm-5-3", mcp=[])
        client = Path(self.enterContext(tempfile.TemporaryDirectory())) / "later-acpx"
        config["acpx"]["command"] = str(client)
        config_path.write_text(yaml.safe_dump(config))
        for name in (".factory/memory", ".factory/diagnostics"):
            (self.root / name).mkdir(mode=0o700, exist_ok=True)
        self.commit()
        proposal = graph_inputs.propose(
            self.root, graph_inputs.PROPOSAL.validate_python(self.fixture.g)
        )
        run = submit(
            self.root,
            self.CONFIG,
            Request(accept_local_commit=True, key="shared-native-first", task=proposal),
        )
        host = Host(self.root)
        host.registry.admit(host._run_limit)
        self.assertFalse(client.exists())
        self.assertTrue(host.registry.get(run.id).reserved)

    def test_shared_proposal_has_exclusive_checkout_and_atomic_assignment(self) -> None:
        config_path = self.root / self.CONFIG
        settings_yaml = yaml.safe_load(config_path.read_text())
        settings_yaml["execution"]["workspace"] = "shared"
        client = Path(self.enterContext(tempfile.TemporaryDirectory())) / "fixture-acpx"
        settings_yaml["acpx"]["command"] = str(client)
        settings_yaml["agent_workers"]["implementer"]["profiles"]["implementer"]["model"] = (
            "glm-5-3"
        )
        config_path.write_text(yaml.safe_dump(settings_yaml))
        self.commit()
        proposal = graph_inputs.propose(
            self.root, graph_inputs.PROPOSAL.validate_python(self.fixture.g)
        )
        request = Request(accept_local_commit=True, key="shared", task=proposal)
        for name in (".", ".git", ".factory"):
            (self.root / name).chmod(0o755)
        for name in (".factory/memory", ".factory/diagnostics"):
            directory = self.root / name
            directory.mkdir(mode=0o700, exist_ok=True)
            directory.chmod(0o700)
        for name in (".factory/memory", ".factory/diagnostics"):
            directory = self.root / name
            directory.chmod(0o755)
            with self.assertRaisesRegex(ValueError, "Shared checkout requires protected directory"):
                submit(self.root, self.CONFIG, request)
            directory.chmod(0o700)
        first = submit(self.root, self.CONFIG, request)
        second = submit(self.root, self.CONFIG, request.model_copy(update={"key": "queued"}))
        self.assertEqual(first.mode, "shared")
        self.assertEqual(first, submit(self.root, self.CONFIG, request))
        host = Host(self.root)
        registry = host.registry
        registry.admit(host._run_limit)
        self.assertFalse(registry.get(first.id).reserved)
        self.assertFalse(registry.get(second.id).reserved)
        self.assertEqual(registry.get(first.id).reason, f"Executable unavailable: {client}")
        client.write_text("#!/bin/sh\nexit 97\n")
        registry.admit(host._run_limit)
        self.assertFalse(registry.get(first.id).reserved)
        client.chmod(0o700)
        registry.admit(host._run_limit)
        reserved = registry.get(first.id)
        self.assertTrue(reserved.reserved)
        reopened = Registry(self.root)
        reopened.admit(lambda _: 2)
        self.assertFalse(reopened.get(second.id).reserved)
        self.assertIn("Shared checkout", str(reopened.get(second.id).reason))
        ledger = Ledger(self.root)
        assert first.intake is not None and first.base is not None
        graph = graph_inputs.load_run_intake(self.root, self.CONFIG, first.intake)
        with self.assertRaisesRegex(Invalid, "Shared checkout is reserved"):
            ledger.init(graph, load_config(config_path))
        started = registry.change(
            first.id,
            lambda run: run.model_copy(
                update={"resource_id": str(self.root), "start_attempt_id": "a" * 32},
            ),
        )
        environment = Environment(self.root, started)
        environment.bind(str(self.root))
        scope = read_binding(environment.directory).worker_scope
        assert isinstance(scope, WorkerScope)
        lease = Lease(
            run_id=first.id, dispatch="b" * 32, pool="native", review_id="code-review-" + "c" * 28
        )
        self.assertFalse(started.start_confirmed)
        self.assertTrue(registry.request_worker_slot(worker_ticket(scope, lease), 1))
        wrong_scope = scope.model_copy(update={"start_attempt_id": "d" * 32})
        with self.assertRaisesRegex(Invalid, "earlier or different run binding"):
            registry.request_worker_slot(worker_ticket(wrong_scope, lease), 1)
        registry.release_workers(first.id, [lease.dispatch])
        with use_environment({**settings(), CONTROL: str(environment.directory)}):
            state = ledger.init(
                graph,
                load_config(config_path),
                accepted_sources=first.intake.graph["sources"],
                managed_intake_sha256=first.intake.graph_sha256,
            )
            self.assertEqual(state["run_id"], first.id)
            self.assertTrue(state.get("isolated_workers"))
            node = "write-label"
            ticket = ledger.next_actions()["assignment_tickets"][node]
            with self.assertRaisesRegex(Invalid, "QUEUED_CAPACITY"):
                ledger.claim(node, ticket=ticket)
            self.assertEqual(ledger.read()["nodes"][node]["status"], "pending")
            worker_request = environment.directory / "leases" / f"{ticket}.request"
            worker = worker_ticket(scope, Lease.model_validate_json(worker_request.read_bytes()))
            self.assertTrue(registry.request_worker_slot(worker, 1))
            self.assertEqual(worktree_grant(environment.directory, worker), worker)
            ledger.claim(node, ticket=ticket)
            self.assertEqual(ledger.read()["nodes"][node]["dispatch_id"], ticket)
            ledger.unknown(node, "fixture worker interruption", expected_dispatch=ticket)
            ledger.resolve(node, "blocked", "fixture cessation proof", expected_dispatch=ticket)
            lifecycle_graph.archive(ledger, "cancelled", "fixture stop", None)
        collect_request = environment.collection_request(
            self.root, result=Result(outcome="cancelled", reason="fixture stop")
        )
        with workflow_db.read_only(), workflow_db.database(self.root, control=True) as db:
            db.execute("BEGIN")
            closed = isolated_run_history.capture_closed_journal(db, self.root, collect_request)
        isolated_run_history.verify_closed_journal(closed)
        self.assertEqual(first.id, closed.state["run_id"])
        self.assertNotIn("isolated_runs", closed.model_dump())
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), first.base.commit)

    def test_opensandbox_proposal_admits_only_the_confirmed_remote_worker_scope(self) -> None:
        config_path = self.root / self.CONFIG
        config = yaml.safe_load(config_path.read_text())
        config["execution"].update(container={"image": "fixture:one"}, answer_timeout=9)
        config_path.write_text(yaml.safe_dump(config))
        with (self.root / ".gitignore").open("a") as ignored:
            ignored.write(".factory/hosts.local.yaml\n")
        (config_path.parent / "hosts.local.yaml").write_text(
            "hosts:\n  rack:\n    provider: opensandbox\n"
            "    endpoint: https://rack.example.invalid\n    api_key_env: FIXTURE_KEY\n"
        )
        self.commit()
        proposal = graph_inputs.propose(
            self.root, graph_inputs.PROPOSAL.validate_python(self.fixture.g)
        )
        run = submit(
            self.root,
            self.CONFIG,
            Request(
                accept_local_commit=True, key="remote", task=proposal, mode="container", host="rack"
            ),
        )
        assert run.target is not None and run.intake is not None
        host = Host(self.root)
        registry = host.registry
        registry.admit(host._run_limit, {run.target.connection: Reachability()})
        resource = SandboxResource(id="remote", run_id=run.id, image="fixture:one")
        run = registry.change(
            run.id,
            lambda state: state.model_copy(
                update={"resource_id": resource.id, "start_attempt_id": "a" * 32}
            ),
        )
        with patch.dict(os.environ, {"FIXTURE_KEY": "fixture-only"}):
            binding = Environment(self.root, run).binding(WORKSPACE, resource_id=resource.id)
        assert binding.worker_scope is not None
        self.assertTrue(binding.opensandbox)
        self.assertEqual(binding.intake, run.intake)
        self.assertEqual(binding.answer_timeout, 9)
        request = Lease(run_id=run.id, dispatch="b" * 32, pool="native")
        ticket = worker_ticket(binding.worker_scope, request)
        with self.assertRaisesRegex(Invalid, "earlier or different run binding"):
            registry.request_worker_slot(ticket, 1)
        registry.change(run.id, lambda state: state.model_copy(update={"start_confirmed": True}))
        self.assertTrue(registry.request_worker_slot(ticket, 1))

    @unittest.skipUnless(
        os.name == "posix", "Managed Worktree ownership and permissions require POSIX"
    )
    def test_source_worktree_refuses_preparation_without_installed_receiver(self) -> None:
        proposal = graph_inputs.propose(
            self.root, graph_inputs.PROPOSAL.validate_python(self.fixture.g)
        )
        self.commit()
        run = submit(
            self.root,
            self.CONFIG,
            Request(accept_local_commit=True, key="worktree", task=proposal, mode="worktree"),
        )
        registry = Registry(self.root)
        registry.admit(Host(self.root)._run_limit)
        checkout = Environment(self.root, registry.get(run.id)).create()
        assert isinstance(checkout, Path)
        self.addCleanup(shutil.rmtree, checkout, True)
        run = registry.change(
            run.id,
            lambda state: state.model_copy(
                update={"resource_id": str(checkout), "start_attempt_id": "a" * 32}
            ),
        )
        environment = Environment(self.root, run)
        before = git(checkout, "status", "--porcelain", "--untracked-files=all")
        with patch(
            "factory.isolated_runs.worktree.subprocess", wraps=subprocess
        ) as worktree_commands:
            worktree_commands.Popen.side_effect = AssertionError("Legacy setup launched")
            worktree_commands.run.side_effect = AssertionError("Legacy setup launched")
            with self.assertRaisesRegex(Invalid, "requires the installed Factory receiver"):
                environment.prepare(checkout)
        worktree_commands.Popen.assert_not_called()
        worktree_commands.run.assert_not_called()
        self.assertFalse((checkout / ".factory/memory").exists())
        self.assertFalse((checkout / ".factory/diagnostics").exists())
        self.assertEqual(git(checkout, "status", "--porcelain", "--untracked-files=all"), before)

    def submit_cli(self, task: str, *, code: int = 0) -> dict[str, object]:
        with redirect_stdout(io.StringIO()) as output:
            actual = main(
                [
                    "runs",
                    "--workspace",
                    str(self.root),
                    "--config",
                    self.CONFIG,
                    "submit",
                    "--accept-local-commit",
                    "--key",
                    "freeform",
                    "--task",
                    task,
                    "--mode",
                    "worktree",
                    "--json",
                ]
            )
        payload = json.loads(output.getvalue())
        self.assertEqual(actual, code, payload)
        result = payload["result"] if actual == 0 else payload["error"]
        assert isinstance(result, dict)
        return result

    def installed_submit(self, task: str, *, key: str, code: int = 0) -> dict[str, object]:
        call = subprocess.run(
            [
                *CLI,
                "runs",
                "--workspace",
                str(self.root),
                "--config",
                self.CONFIG,
                "submit",
                "--accept-local-commit",
                "--key",
                key,
                "--task",
                task,
                "--mode",
                "worktree",
                "--json",
            ],
            cwd=self.root,
            capture_output=True,
            encoding="utf-8",
            check=False,
            timeout=30,
        )
        self.assertEqual(call.returncode, code, call.stderr or call.stdout)
        payload = json.loads(call.stdout)
        result = payload["result"] if code == 0 else payload["error"]
        assert isinstance(result, dict)
        return result

    def controlled_writer(self, run: Run) -> Ledger:
        assert run.intake is not None and run.base is not None
        checkout = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "admitted"
        git(self.root, "clone", "--quiet", str(self.root), str(checkout))
        git(checkout, "checkout", "--quiet", "--detach", run.base.commit)
        graph = graph_inputs.load_run_intake(checkout, self.CONFIG, run.intake)
        ledger = Ledger(checkout)
        ledger.init(
            graph, load_config(checkout / self.CONFIG), accepted_sources=run.intake.graph["sources"]
        )
        node = "write-label"
        ledger.claim(node, ticket=ledger.next_actions()["assignment_tickets"][node])
        packet = ledger.packet(node)
        self.assertEqual(packet["role"], "implementer")
        self.assertEqual(packet["node"]["owns"], ["lib/example.dart"])
        self.assertEqual(
            packet["profile"]["capabilities"],
            {"read": True, "edit": True, "commands": True, "web": False},
        )
        source = run.intake.graph["sources"]["request"]
        self.assertEqual(packet["source"]["hash"], source["hash"])
        self.assertEqual(packet["source"]["snapshot"], source["snapshot"])
        return ledger

    def test_agent_qualified_freeform_text_replays_through_cli(self) -> None:
        original = "Replace the empty label with 'No history yet'. Leave the action unchanged."
        self.commit()
        proposal = self.fixture.g
        proposal["sources"]["request"]["text"] = original
        proposal["tasks"]["label"]["write_scope"] = ["lib/example.dart"]
        proposal["nodes"] = []
        proposal["agents"] = {}
        with (
            patch("factory.isolated_runs.project.require_owner", return_value=True),
            patch("factory.isolated_runs.cli.wake") as wake,
        ):
            self.assertIn("SOURCE_QUALIFICATION_REQUIRED", str(self.submit_cli(original, code=1)))
            self.assertEqual(Registry(self.root).list(), [])
            wake.assert_not_called()
            published = graph_inputs.propose(
                self.root, graph_inputs.PROPOSAL.validate_python(proposal)
            )
            first = self.submit_cli(published)
            [run] = Registry(self.root).list()
            assert run.intake is not None
            self.assertEqual(run.intake.graph["sources"]["request"]["snapshot"], original)
            self.assertIn("work-label", [node["id"] for node in run.intake.graph["nodes"]])
            self.commit()
            self.assertEqual(self.submit_cli(published)["id"], first["id"])
            self.assertEqual(self.submit_cli(published)["base"], first["base"])
            proposal["sources"]["request"]["text"] = "Use a different label."
            changed = graph_inputs.propose(
                self.root, graph_inputs.PROPOSAL.validate_python(proposal)
            )
            calls = wake.call_count
            self.assertIn("different inputs", str(self.submit_cli(changed, code=1)))
            self.assertEqual(wake.call_count, calls)
            self.assertEqual(Registry(self.root).list(), [run])

    def test_lost_qualified_response_replays_after_service_activation(self) -> None:
        self.commit()
        proposal = graph_inputs.propose(
            self.root, graph_inputs.PROPOSAL.validate_python(self.fixture.g)
        )
        with (
            patch("factory.isolated_runs.project.require_owner", side_effect=[False, True]),
            patch("factory.isolated_runs.cli.wake"),
        ):
            first = self.submit_cli(proposal)
            self.commit()
            self.assertEqual(self.submit_cli(proposal)["id"], first["id"])
        self.assertEqual(len(Registry(self.root).list()), 1)

    def test_changed_config_or_role_bytes_conflict_on_replay(self) -> None:
        self.commit()
        proposal = graph_inputs.propose(
            self.root, graph_inputs.PROPOSAL.validate_python(self.fixture.g)
        )
        request = Request(
            accept_local_commit=True, key="pin-policy", task=proposal, mode="worktree"
        )
        first = submit(self.root, self.CONFIG, request)
        for filename in (self.CONFIG, ".factory/roles/implementer.md"):
            with self.subTest(filename=filename):
                path = self.root / filename
                original = path.read_bytes()
                path.write_bytes(original + b"\n# changed policy\n")
                self.commit()
                with self.assertRaisesRegex(Invalid, "different inputs"):
                    submit(self.root, self.CONFIG, request)
                path.write_bytes(original)
                self.commit()
        self.assertEqual(submit(self.root, self.CONFIG, request), first)
        self.assertEqual(Registry(self.root).list(), [first])

    def test_direct_task_replay_keeps_original_address_and_rejects_changed_source(self) -> None:
        source = self.root / "task.md"
        source.write_text("Rename the empty label.\n")
        proposal = self.fixture.g
        proposal["sources"]["request"].pop("text")
        proposal["sources"]["request"]["path"] = "task.md"
        self.commit()
        published = graph_inputs.propose(self.root, graph_inputs.PROPOSAL.validate_python(proposal))
        request = Request(accept_local_commit=True, key="first", task=published, mode="worktree")
        first = submit(self.root, self.CONFIG, request)
        self.assertIsNotNone(first.intake)
        assert first.intake is not None
        self.assertEqual(first.intake.graph["sources"]["request"]["snapshot"], source.read_text())
        self.assertNotIn("intake", first.public(detail=True))
        self.assertEqual(
            graph_inputs.load_run_intake(self.root, self.CONFIG, first.intake)["nodes"],
            first.intake.graph["nodes"],
        )
        self.commit()
        assert first.base is not None
        self.assertNotEqual(git(self.root, "rev-parse", "HEAD"), first.base.commit)
        self.assertEqual(submit(self.root, self.CONFIG, request), first)
        source.write_text("Change the scope.\n")
        self.commit()
        with self.assertRaisesRegex(Invalid, "different inputs"):
            submit(self.root, self.CONFIG, request)
        self.assertEqual(Registry(self.root).list(), [first])

    @unittest.skipUnless(os.name == "posix", "The installed local Control launcher requires POSIX")
    def test_approved_plan_is_bound_and_an_unapproved_plan_cannot_enter_as_task(self) -> None:
        self.enterContext(lock(_lock_path(self.root)))
        plan = self.root / "plan.md"
        plan.write_text(PLAN)
        self.commit()
        proposal = self.fixture.g
        proposal["sources"]["request"].pop("text")
        proposal["sources"]["request"]["path"] = "plan.md"
        unapproved = graph_inputs.propose(
            self.root, graph_inputs.PROPOSAL.validate_python(proposal)
        )
        self.assertIn(
            "BLOCKED_NO_APPROVED_PLAN", str(self.installed_submit(unapproved, key="plan", code=1))
        )
        self.assertEqual(Registry(self.root).list(), [])

        plan.write_text(
            PLAN.replace("status: draft", "status: approved").replace(
                "approved_revision: none", "approved_revision: 1"
            )
        )
        self.commit()
        approved = graph_inputs.propose_plan(self.root, proposal, "request", "plan.md")
        first = self.installed_submit(approved, key="plan")
        registry = Registry(self.root)
        [run] = registry.list()
        self.addCleanup(registry.stop, run.id, "Controlled CLI fixture finished")
        self.assertEqual(first["id"], run.id)
        self.commit()
        self.assertEqual(self.installed_submit(approved, key="plan"), first)
        assert run.intake is not None
        source = run.intake.graph["sources"]["request"]
        self.assertEqual(source["approved_revision"], 1)
        self.assertEqual(source["snapshot"], plan.read_text())
        ledger = self.controlled_writer(run)
        before = ledger.read()

        plan.write_text(plan.read_text() + "\nChanged after submission.\n")
        self.assertIn("different inputs", str(self.installed_submit(approved, key="plan", code=1)))
        self.assertEqual(registry.list(), [run])
        self.assertFalse(run.worker_admissions)
        self.assertEqual(ledger.read(), before)

    @unittest.skipUnless(os.name == "posix", "The installed local Control launcher requires POSIX")
    def test_decompose_acceptance_and_dependencies_survive_without_controlling_database(
        self,
    ) -> None:
        self.enterContext(lock(_lock_path(self.root)))
        self.fixture.batch()
        plan = PLAN.replace("status: draft", "status: approved").replace(
            "approved_revision: none", "approved_revision: 1"
        )
        (self.root / "plan.md").write_text(plan)
        published = self.root / "tasks"
        published.mkdir()
        companion = published / "README.md"
        companion.write_text("Published task inventory\n")
        tasks = {}
        for task_id, parents in (("label", []), ("second", ["label"])):
            text = f"# {task_id}\n"
            path = f"tasks/{task_id}.md"
            (self.root / path).write_text(text)
            tasks[task_id] = {
                "path": path,
                "snapshot": text,
                "content_hash": digest(text.encode()),
                "blocked_by": [],
                "depends_on": parents,
                "acceptance_ids": ["AC-01"],
                "contributes_to_acceptance_ids": [],
                "local_acceptance_criteria": [],
                "outcome": self.fixture.g["tasks"][task_id]["outcome"],
            }
        self.commit()
        decompose = start(
            self.root,
            "decompose",
            "checked",
            {"source_lock": {"plan_content_hash": "sha256:" + digest(plan.encode())}},
            self.root / ".factory/graphs",
        )
        decompose.state.terminal = "completed"
        decompose.state.phase = "published"
        decompose.state.facts = {
            "publication": {"destination": "tasks", "owned": identity(published)},
            "gate": {"tasks": tasks},
        }
        current_database().processes.save(
            self.root, decompose, "publish", "test-checked-input", "publish", {}
        )
        proposal = graph_inputs.propose_plan(
            self.root, self.fixture.g, "request", "plan.md", decomposition_run=decompose.run_id
        )
        first = self.installed_submit(proposal, key="decomposition")
        registry = Registry(self.root)
        [run] = registry.list()
        self.addCleanup(registry.stop, run.id, "Controlled CLI fixture finished")
        self.assertEqual(first["id"], run.id)
        self.commit()
        self.assertEqual(self.installed_submit(proposal, key="decomposition"), first)
        ledger = self.controlled_writer(run)
        state = ledger.read()
        self.assertEqual(state["graph"]["tasks"]["second"]["depends_on"], ["label"])
        self.assertEqual(
            state["graph"]["sources"]["request"]["decomposition_run"], decompose.run_id
        )
        self.assertNotIn("write-second", ledger.next_actions()["runnable"])
        moved = self.root / "tasks/new.md"
        moved.write_text("Unexpected new companion\n")
        self.assertIn(
            "different inputs", str(self.installed_submit(proposal, key="decomposition", code=1))
        )
        moved.unlink()
        companion.write_text("Changed companion\n")
        self.assertIn(
            "different inputs", str(self.installed_submit(proposal, key="decomposition", code=1))
        )
        self.assertEqual(registry.list(), [run])
        self.assertFalse(run.worker_admissions)
        self.assertEqual(ledger.read(), state)
