"""Use two local repositories and a local bare remote to verify PR routing and exact diff."""

import json
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from factory.database.provider import current_database
from factory.processes import improvement_delivery as delivery
from factory.processes import improvement_patch as changes
from factory.processes import improvement_selection as selection
from factory.processes.records import ProcessRun, ProcessState
from factory.runtime.retro.models import AttemptUpdate, FileVersion, FindingDecision
from factory.runtime.workflow_core import Invalid, digest

from .retro.test_registry import VARIANT, assignment, observation, report, source


@pytest.mark.level("integration")
class DeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.lines = [f"unchanged {i}\n" for i in range(32)]

    def repository(self, name: str, branch: str) -> tuple[Path, str]:
        repo = self.root / name
        repo.mkdir()
        changes.git(repo, "init", "-b", branch)
        changes.git(repo, "config", "user.name", "Fixture")
        changes.git(repo, "config", "user.email", "factory@example.invalid")
        (repo / "procedure.txt").write_text("".join(self.lines))
        changes.git(repo, "add", "--", "procedure.txt")
        changes.git(repo, "commit", "-m", "fixture")
        return repo, changes.git(repo, "rev-parse", "HEAD").decode().strip()

    @contextmanager
    def no_publication(self) -> Iterator[None]:
        actual_git = changes.git

        def local_git(repo: Path, *args: str, **kwargs: Any) -> bytes:
            self.assertNotIn(args[0], {"ls-remote", "fetch", "push", "commit-tree", "update-ref"})
            return actual_git(repo, *args, **kwargs)

        with (
            patch.object(changes, "git", side_effect=local_git),
            patch.object(delivery, "_gh", side_effect=AssertionError("unexpected external call")),
        ):
            yield

    def test_project_and_lab_destinations_are_resolved_per_tested_installation(self) -> None:
        for project, branch in (("AniStar", "release"), ("OverFactory-Lab", "main")):
            repo, base = self.repository(project, branch)
            no_remote = delivery.pin_repository(repo, None, None)
            self.assertIsNone(no_remote["github"])
            self.assertIsNone(no_remote["branch"])
            owner = "fixture/" + project
            changes.git(repo, "remote", "add", "origin", f"git@github.com:{owner}.git")
            changes.git(repo, "config", "factory.targetBranch", branch)
            pin = delivery.pin_repository(repo, None, None)
            self.assertEqual(
                (str(repo), branch, base, owner),
                (pin["root"], pin["branch"], pin["base"], pin["github"]),
            )

    def test_local_diff_without_a_base_commit_can_be_applied(self) -> None:
        from subprocess import run

        for name in ("no-git", "unborn"):
            repo = self.root / name
            repo.mkdir()
            if name == "unborn":
                changes.git(repo, "init", "-b", "main")
            source = repo / "procedure.txt"
            blobs = self.root / "blobs"
            source.write_text("original\n")
            before = changes.capture(repo, [source.name], blobs)
            source.write_text("checked\n")
            after = changes.capture(repo, [source.name], blobs)
            delta = changes.diff(repo, None, before, after, blobs)
            source.write_text("original\n")
            run(["git", "apply", "-"], cwd=repo, input=delta, check=True)
            self.assertEqual(source.read_text(), "checked\n")
            self.assertEqual((repo / ".git").exists(), name == "unborn")

    def test_local_diff_leaves_repository_metadata_untouched_with_split_index_and_hook(
        self,
    ) -> None:
        repo, base = self.repository("read only object store", "main")
        changes.git(repo, "config", "core.splitIndex", "true")
        hook = repo / ".git/hooks/post-index-change"
        hook.write_text("#!/bin/sh\nprintf 'hook called\\n' > .git/hook-was-run\n")
        hook.chmod(0o755)
        source = repo / "procedure.txt"
        storage = self.root / "blobs"
        source.write_text("uncommitted starting bytes\n")
        before = changes.capture(repo, [source.name], storage)
        source.write_text("verified final bytes\n")
        after = changes.capture(repo, [source.name], storage)

        def git_files() -> dict[Path, bytes]:
            return {p: p.read_bytes() for p in (repo / ".git").rglob("*") if p.is_file()}

        original_git_files = git_files()
        data = changes.diff(repo, base, before, after, storage)
        self.assertEqual(set(original_git_files), set(git_files()))
        self.assertEqual(original_git_files, git_files())
        changes.git(repo, "apply", "--reverse", "--check", "-", data=data)
        self.assertIn(b"-uncommitted starting bytes", data)
        self.assertIn(b"+verified final bytes", data)

    def test_exact_diff_excludes_other_same_file_work_and_resumes_after_pr_creation(self) -> None:
        repo, base = self.repository("AniStar", "main")
        url = "git@github.com:fixture/AniStar.git"
        changes.git(repo, "remote", "add", "origin", url)
        pin = delivery.pin_repository(repo, "main", base)
        bare = self.root / "mock-origin.git"
        changes.git(repo, "init", "--bare", str(bare))
        changes.git(repo, "push", str(bare), "main")
        other = self.root / "wrong-origin.git"
        changes.git(repo, "init", "--bare", str(other))
        changes.git(repo, "push", str(other), "main")
        changes.git(
            repo, "config", f"url.{other}.insteadOf", "https://github.com/fixture/AniStar.git"
        )
        self.lines[2] = "unrelated feature\n"
        path = repo / "procedure.txt"
        path.write_text("".join(self.lines))
        storage = self.root / "blobs"
        before = changes.capture(repo, ["procedure.txt"], storage)
        self.lines[24] = "verified fix\n"
        path.write_text("".join(self.lines))
        after = changes.capture(repo, ["procedure.txt"], storage)
        data = changes.diff(repo, base, before, after, storage)
        self.assertNotIn(b"unrelated feature", data)
        tree = delivery._publication_tree(repo, base, data)
        content = changes.git(repo, "show", tree + ":procedure.txt")
        self.assertIn(b"verified fix", content)
        self.assertNotIn(b"unrelated feature", content)
        self.assertIn("unrelated feature", path.read_text())
        # Git changes objects, refs and the bare fixture. The GitHub transport never leaves this process.
        actual_git = changes.git
        created: list[dict[str, str | dict[str, str]]] = []

        def local_git(directory: Path, *args: str, **kwargs: Any) -> bytes:
            if args[0] in {"ls-remote", "push"} and args[2] == "origin":
                option = ("--push",) if args[0] == "push" else ()
                effective = (
                    actual_git(repo, "remote", "get-url", *option, "origin").decode().strip()
                )
                self.assertEqual(url, effective)
                args = (*args[:2], str(bare), *args[3:])
            return actual_git(directory, *args, **kwargs)

        def fake_gh(directory: Path, *args: str) -> str:
            self.assertEqual(args[args.index("--repo") + 1], "github.com/fixture/AniStar")
            if args[1] == "list":
                return json.dumps(created)
            commit = (
                actual_git(bare, "rev-parse", "refs/heads/codex/factory-incident").decode().strip()
            )
            created.append(
                {
                    "baseRefName": "main",
                    "headRefOid": commit,
                    "url": "https://github.com/fixture/AniStar/pull/1",
                    "headRepositoryOwner": {"login": "fixture"},
                    "headRepository": {"name": "AniStar"},
                    "state": "OPEN",
                }
            )
            raise OSError("lost response")

        with (
            patch.object(changes, "git", side_effect=local_git),
            patch.object(delivery, "_gh", side_effect=fake_gh),
        ):
            with self.assertRaisesRegex(Invalid, "same run to reconcile publication"):
                delivery._publish(repo, "incident", pin, data)
            head = "refs/heads/codex/factory-incident"
            commit = actual_git(bare, "rev-parse", head).decode().strip()
            actual_git(bare, "update-ref", "refs/heads/main", commit, base)
            actual_git(repo, "update-ref", "refs/remotes/origin/main", commit)
            recovered = delivery._publish(repo, "incident", pin, data)
        self.assertEqual(recovered["pr"], created[0]["url"])
        self.assertEqual(1, len(created))
        self.assertEqual(b"", actual_git(other, "for-each-ref", head))
        self.assertEqual(
            actual_git(repo, "show", "-s", "--format=%T %P", recovered["commit"]).decode().strip(),
            f"{tree} {base}",
        )
        self.assertEqual(base, actual_git(repo, "rev-parse", "HEAD").decode().strip())

    def test_target_moved_during_lookup_stops_before_remote_write(self) -> None:
        repo, base = self.repository("AniStar", "main")
        changes.git(repo, "remote", "add", "origin", "https://github.com/fixture/AniStar.git")
        changes.git(repo, "config", "factory.targetBranch", "main")
        run = self.checked_run(repo, base, allow_pr=True)
        actual_git = changes.git
        target = [base]
        writes = []

        def git_transport(directory: Path, *args: str, **kwargs: Any) -> bytes:
            if args[0] == "ls-remote":
                return (
                    (target[0] + "\trefs/heads/main\n").encode()
                    if args[-1] == "refs/heads/main"
                    else b""
                )
            if args[0] == "push":
                writes.append("push")
                return b""
            return actual_git(directory, *args, **kwargs)

        def github(directory: Path, *args: str) -> str:
            if args[1] == "list":
                target[0] = "f" * 40
                return "[]"
            writes.append(args[1])
            return ""

        with (
            patch.object(changes, "git", side_effect=git_transport),
            patch.object(delivery, "_gh", side_effect=github),
            self.assertRaisesRegex(Invalid, "Remote target moved"),
        ):
            delivery.advance(repo, run, {"action": "publish"})
        self.assertEqual(writes, [])
        self.assertNotIn("delivery", run.state.facts)

    def test_rejects_effective_push_destination_changed_by_git_config(self) -> None:
        repo, base = self.repository("AniStar", "main")
        origin = "git@github.com:fixture/AniStar.git"
        changes.git(repo, "remote", "add", "origin", origin)
        changes.git(repo, "config", "factory.targetBranch", "main")
        run = self.checked_run(repo, base, allow_pr=True)
        changes.git(repo, "config", "url.https://github.com/fixture/Lab.git.pushInsteadOf", origin)
        self.assertEqual("fixture/Lab", delivery.pin_repository(repo, "main", base)["push_github"])
        with (
            self.no_publication(),
            self.assertRaisesRegex(Invalid, "Repository, target or base changed"),
        ):
            delivery.advance(repo, run, {"action": "publish"})

    def test_recurrence_before_publication_blocks_new_push_and_pr(self) -> None:
        from factory.runtime.retro.models import VersionEvidence

        repo, base = self.repository("AniStar", "main")
        changes.git(repo, "remote", "add", "origin", "https://github.com/fixture/AniStar.git")
        changes.git(repo, "config", "factory.targetBranch", "main")
        run = self.checked_run(repo, base, allow_pr=True)
        attempt = delivery._delivery_attempt(repo, run)
        registry = current_database().retro
        history = registry.show(repo, VARIANT, attempt.finding_id)
        assert history is not None
        episode = source("repeat")
        version = VersionEvidence(
            ref="repeat/files", files={k: v.after for k, v in attempt.checked_files.items()}
        )
        finding = report(
            "recurrence",
            observation(
                "repeat",
                "episode",
                finding_id=attempt.finding_id,
                expected_revision=history.finding.revision,
                comparable=True,
                version_evidence=version.ref,
            ),
        )
        registry.import_report(
            repo,
            assignment(
                finding,
                episode.model_copy(
                    update={"versions": (version,), "evidence": (*episode.evidence, version.ref)}
                ),
            ),
            finding,
        )
        actual_git = changes.git

        def local_git(directory: Path, *args: str, **kwargs: Any) -> bytes:
            if args[0] == "ls-remote":
                return f"{base}\trefs/heads/main\n".encode()
            self.assertNotEqual(args[0], "push")
            return actual_git(directory, *args, **kwargs)

        with (
            patch.object(changes, "git", side_effect=local_git),
            patch.object(delivery, "_gh", return_value="[]") as gh,
        ):
            with self.assertRaisesRegex(Invalid, "recurred"):
                delivery.advance(repo, run, {"action": "publish"})
            self.assertTrue(all(call.args[1:3] == ("pr", "list") for call in gh.call_args_list))

    def test_initially_ambiguous_push_target_returns_checked_patch(self) -> None:
        repo, base = self.repository("AniStar", "main")
        changes.git(repo, "remote", "add", "origin", "https://github.com/fixture/AniStar.git")
        changes.git(repo, "config", "factory.targetBranch", "main")
        changes.git(repo, "config", "remote.origin.pushurl", "git@github.com:fixture/Other.git")
        self.assertEqual("fixture/Other", delivery.pin_repository(repo, None, None)["push_github"])
        changes.git(
            repo, "config", "--add", "remote.origin.pushurl", "git@github.com:fixture/AniStar.git"
        )
        run = self.checked_run(repo, base, allow_pr=True)
        self.assertIsNone(run.subject["repository_pin"]["push_github"])
        with self.no_publication():
            handoff = delivery.advance(repo, run, {"action": "publish"})
        self.assertEqual(handoff["method"], "local")
        self.assertIn("destination", handoff["reason"])
        self.assertEqual(digest(Path(handoff["patch"]).read_bytes()), handoff["sha256"])

    def test_unavailable_remote_yields_verified_local_handoff_before_first_write_only(self) -> None:
        repo, base = self.repository("AniStar", "main")
        changes.git(repo, "remote", "add", "origin", "https://github.com/fixture/AniStar.git")
        changes.git(repo, "config", "factory.targetBranch", "main")
        run = self.checked_run(repo, base, allow_pr=True)
        actual_git = changes.git

        def offline(directory: Path, *args: str, **kwargs: Any) -> bytes:
            if args[0] == "ls-remote":
                raise Invalid("fixture remote unavailable")
            if args[0] == "push":
                raise AssertionError("unexpected push")
            return actual_git(directory, *args, **kwargs)

        ref = "refs/factory/self-improvement/" + run.run_id
        with (
            patch.object(changes, "git", side_effect=offline),
            patch.object(delivery, "_gh", side_effect=AssertionError("unexpected GitHub call")),
        ):
            handoff = delivery.advance(repo, run, {"action": "publish"})
        self.assertEqual("local", handoff["method"])
        self.assertIn("unavailable before publication", handoff["reason"])
        self.assertEqual(digest(Path(handoff["patch"]).read_bytes()), handoff["sha256"])
        self.assertIsNone(changes.optional_git(repo, "rev-parse", "--verify", ref))

        # Simulate interruption between recording the local handoff and saving the process state.
        run.state.phase, run.state.terminal = "delivery", None
        del run.state.facts["delivery"]
        with patch.object(
            delivery, "_publish", side_effect=AssertionError("local handoff recorded")
        ):
            replay = delivery.advance(repo, run, {"action": "publish"})
        self.assertEqual(handoff["patch"], replay["patch"])
        self.assertEqual(handoff["sha256"], replay["sha256"])

    def test_lost_pr_confirmation_blocks_local_handoff_and_recovers_when_transport_returns(
        self,
    ) -> None:
        repo, base = self.repository("AniStar", "main")
        changes.git(repo, "remote", "add", "origin", "https://github.com/fixture/AniStar.git")
        changes.git(repo, "config", "factory.targetBranch", "main")
        run = self.checked_run(repo, base, allow_pr=True)
        actual_git = changes.git
        made: list[dict[str, Any]] = []

        def git_transport(directory: Path, *args: str, **kwargs: Any) -> bytes:
            if args[0] == "ls-remote":
                return (
                    (base + "\trefs/heads/main\n").encode()
                    if args[-1] == "refs/heads/main"
                    else b""
                )
            if args[0] == "push":
                return b""
            return actual_git(directory, *args, **kwargs)

        def github_transport(directory: Path, *args: str) -> str:
            if made:
                raise OSError("fixture connection lost")
            if args[1] == "list":
                return "[]"
            commit = (
                actual_git(repo, "rev-parse", "refs/factory/self-improvement/selection")
                .decode()
                .strip()
            )
            made.append(
                {
                    "baseRefName": "main",
                    "headRefOid": commit,
                    "state": "OPEN",
                    "url": "https://github.com/fixture/AniStar/pull/1",
                    "headRepositoryOwner": {"login": "fixture"},
                    "headRepository": {"name": "AniStar"},
                }
            )
            raise OSError("fixture response lost")

        with (
            patch.object(changes, "git", side_effect=git_transport),
            patch.object(delivery, "_gh", side_effect=github_transport),
        ):
            for action in ("publish", "publish", "local"):
                with self.subTest(action=action), self.assertRaisesRegex(Invalid, "same run"):
                    delivery.advance(repo, run, {"action": action})
        self.assertNotIn("delivery", run.state.facts)
        self.assertEqual(1, len(made))
        changed = repo / run.state.facts["child"]["approved_files"][0]
        changed.write_text("Subsequent unrelated work on the already published file.")
        with (
            patch.object(changes, "git", side_effect=git_transport),
            patch.object(delivery, "_gh", return_value="[]") as lookup,
            self.assertRaisesRegex(Invalid, "Candidate or verified patch changed"),
        ):
            delivery.advance(repo, run, {"action": "publish"})
        self.assertEqual(lookup.call_count, 1)
        actual_git(repo, "update-ref", "refs/remotes/origin/main", made[0]["headRefOid"])
        with (
            patch.object(changes, "git", side_effect=git_transport),
            patch.object(delivery, "_gh", return_value=json.dumps(made)) as github,
        ):
            handoff = delivery.advance(repo, run, {"action": "publish"})
        github.assert_called_once()
        self.assertEqual(made[0]["url"], handoff["pr"])

    def checked_run(self, repo: Path, base: str, *, allow_pr: bool = False) -> ProcessRun:
        payload = report("retro", observation("release", "episode"))
        store = current_database().retro
        receipt = store.import_report(repo, assignment(payload, source("release")), payload)
        found = receipt.observations[0].finding_id
        attempt = store.reserve_attempt(repo, VARIANT, found, "selection")
        output = repo / ".factory/memory/verified"
        blobs = output / "blobs"
        files = ["procedure.txt"]
        before = changes.capture(repo, files, blobs)
        (repo / files[0]).write_text("Corrected text.\n")
        after = changes.capture(repo, files, blobs)
        # This fixture starts from a clean base; the exact-diff scenario exercises snapshot overlays.
        delta = changes.git(
            repo,
            "-c",
            "core.quotePath=true",
            "diff",
            "--no-color",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "--unified=3",
            "--binary",
            "--full-index",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            base,
            "--",
            *files,
        )
        target = output / "checked.patch"
        target.write_bytes(delta)
        store.update_attempt(
            repo,
            VARIANT,
            found,
            attempt.attempt_id,
            AttemptUpdate(
                request_id="verified",
                status="verified",
                evidence="engine verification and final judge",
                files={
                    k: FileVersion(before=v["sha256"], after=after[k]["sha256"])
                    for k, v in before.items()
                },
            ),
        )
        return ProcessRun(
            run_id="selection",
            process="self-improvement",
            revision=1,
            handlers={},
            definitions={},
            subject={
                "variant": VARIANT,
                "intake": {
                    "repository": str(repo),
                    "target_branch": None,
                    "base": None,
                    "allow_pr": allow_pr,
                },
                "repository_pin": delivery.pin_repository(repo, None, None),
            },
            state=ProcessState(
                phase="delivery",
                facts={
                    "effect": {
                        "outcome": "verified",
                        "patch": str(target.relative_to(repo)),
                        "sha256": digest(delta),
                        "after": after,
                    },
                    "child": {
                        "approved_files": files,
                        "finding": found,
                        "attempt": attempt.attempt_id,
                    },
                },
            ),
        )

    def test_closed_pr_is_reported_on_replay_and_on_the_original_source_overview(self) -> None:
        from .test_improvement_overview import ManualOverviewTests

        overview = ManualOverviewTests()
        overview.setUp()
        self.addCleanup(overview.doCleanups)
        source_root = overview.root
        repo, base = self.repository("AniStar", "main")
        changes.git(repo, "remote", "add", "origin", "https://github.com/fixture/AniStar.git")
        changes.git(repo, "config", "factory.targetBranch", "main")
        overview.root = repo
        args = ["--variant", VARIANT, "--source-workspace", str(source_root)]
        empty = overview.call("init", *args, "--request", "initial")
        db = current_database()
        initial = db.processes.get(repo, empty["run_id"])
        run = self.checked_run(repo, base, allow_pr=True)
        run.subject = {
            **initial.subject,
            **run.subject,
            "intake": {**initial.subject["intake"], **run.subject["intake"], "scope": "targeted"},
        }
        run.definitions, run.handlers = initial.definitions, initial.handlers
        db.processes.create(repo, run)
        link = "https://github.com/fixture/AniStar/pull/1"
        stored = {"pr": link, "commit": "f" * 40, "pr_state": "CLOSED"}
        publish = [
            "delivery",
            "--run",
            run.run_id,
            "--payload",
            overview.json_file("publish.json", {"action": "publish"}),
        ]
        with patch.object(delivery, "_publish", return_value=stored) as publisher:
            self.assertEqual("CLOSED", overview.call(*publish, "--request", "pub")["pr_state"])
            for request_id in ("pub", "new-request"):
                repeated = overview.call(*publish, "--request", request_id)
                self.assertEqual(("CLOSED", link), (repeated["pr_state"], repeated["pr"]))
            publisher.assert_called_once()
        general = overview.call("init", *args, "--request", "after")
        self.assertEqual("no-new-events", general["outcome"])
        child = run.state.facts["child"]
        self.assertEqual(
            [
                {
                    "run_id": run.run_id,
                    "pr": link,
                    "pr_outcome": "closed-unmerged",
                    "finding": child["finding"],
                    "attempt": child["attempt"],
                }
            ],
            general["closed_prs"],
        )
        self.assertEqual(
            [], delivery.closed_prs(repo, VARIANT, str(repo), initial.subject["project"])
        )

        retro = report("wait-for-pr", observation("retro", "waiting finding"))
        item = db.retro.import_report(repo, assignment(retro, source("retro")), retro).observations[
            0
        ]
        waiting = db.retro.show(repo, VARIANT, item.finding_id)
        assert waiting is not None
        db.retro.record_decision(
            repo,
            VARIANT,
            item.finding_id,
            waiting.finding.revision,
            FindingDecision(
                run_id=run.run_id,
                request_id="wait-for-pr",
                decision="waiting-related-pr",
                reason="Depends on the checked fix",
                related_finding_id=child["finding"],
            ),
        )
        self.assertEqual([item.finding_id], selection.ready(repo, VARIANT))
        for state in ("OPEN", "CLOSED", "OPEN", "MERGED"):
            view = {
                "url": link,
                "state": state,
                "mergedAt": "2026-11-28" if state == "MERGED" else None,
                "headRefOid": stored["commit"],
                "baseRefName": "main",
            }
            with (
                self.subTest(state=state),
                patch.object(delivery, "_gh", return_value=json.dumps(view)),
            ):
                for _ in range(2):
                    self.assertEqual(
                        state, overview.call("pr-status", "--run", run.run_id)["pr_state"]
                    )
                replayed = overview.call(*publish, "--request", "pub")
                self.assertEqual((state, link), (replayed["pr_state"], replayed["pr"]))
                self.assertEqual(
                    [] if state == "OPEN" else [item.finding_id], selection.ready(repo, VARIANT)
                )
        history = db.retro.show(repo, VARIANT, child["finding"])
        assert history is not None
        self.assertEqual("merged", history.attempts[0].status)
        self.assertEqual(
            ["delivered", "closed-unmerged", "pr-open", "closed-unmerged", "pr-open", "merged"],
            [update.status for update in history.attempts[0].updates if update.reference == link],
        )

    def test_pr_and_runtime_observation_remain_independent_in_both_orders(self) -> None:
        from factory.processes import improvement_selection as selection
        from factory.runtime.retro.models import FindingDecision, VersionEvidence
        from tests.factory.runtime.retro.test_registry import source

        for closed_first in (True, False):
            repo, base = self.repository("join" + str(closed_first), "main")
            changes.git(repo, "remote", "add", "origin", "https://github.com/fixture/AniStar.git")
            changes.git(repo, "config", "factory.targetBranch", "main")
            run = self.checked_run(repo, base, allow_pr=True)
            store = current_database().retro
            fid = run.state.facts["child"]["finding"]
            url = "https://github.com/fixture/AniStar/pull/3"
            commit = "f" * 40
            with patch.object(
                delivery, "_publish", return_value={"commit": commit, "pr": url, "pr_state": "OPEN"}
            ):
                delivery.advance(repo, run, {"action": "publish"})

            def pr(
                status: str,
                *,
                url: str = url,
                commit: str = commit,
                repo: Path = repo,
                run: ProcessRun = run,
            ) -> None:
                body = {
                    "url": url,
                    "headRefOid": commit,
                    "baseRefName": "main",
                    "state": status,
                    "mergedAt": "2026-11-28" if status == "MERGED" else None,
                }
                with patch.object(delivery, "_gh", return_value=json.dumps(body)):
                    self.assertEqual(delivery.reconcile_pr(repo, run)["pr_state"], status)

            if closed_first:
                pr("CLOSED")
            h = store.show(repo, VARIANT, fid)
            assert h is not None
            original = h.observations[0].report
            evidence = source("later")
            version = VersionEvidence(
                ref="later/files",
                files={k: v.after for k, v in h.attempts[0].checked_files.items()},
            )
            evidence = evidence.model_copy(
                update={"versions": (version,), "evidence": (*evidence.evidence, version.ref)}
            )
            item = original.model_copy(
                update={
                    "source_id": "later",
                    "episode": "later",
                    "evidence": evidence.evidence[0],
                    "outcome": "failure",
                    "version_evidence": version.ref,
                    "comparable": True,
                    "finding_id": fid,
                    "expected_revision": h.finding.revision,
                }
            )
            event = report("later-ticket", item)
            store.import_report(repo, assignment(event, evidence), event)
            store.reserve_attempt(repo, VARIANT, fid, "later-active-correction")
            other = report("dependent-ticket", observation("later", "needs upstream"))
            waiting = store.import_report(
                repo, assignment(other, source("later")), other
            ).observations[0]
            store.record_decision(
                repo,
                VARIANT,
                waiting.finding_id,
                waiting.revision,
                FindingDecision(
                    run_id="waiting-cycle",
                    request_id="wait",
                    decision="waiting-related-pr",
                    reason="Needs the originally proposed change",
                    related_finding_id=fid,
                ),
            )
            if not closed_first:
                pr("CLOSED")
            self.assertEqual([a.finding_id for a in store.closed_pr_attempts(repo, VARIANT)], [fid])
            pr("OPEN")
            self.assertEqual(store.closed_pr_attempts(repo, VARIANT), ())
            self.assertEqual(selection.ready(repo, VARIANT), [])
            pr("MERGED")
            self.assertEqual(selection.ready(repo, VARIANT), [waiting.finding_id])
            h = store.show(repo, VARIANT, fid)
            assert h is not None
            self.assertEqual(
                (h.finding.status, h.attempts[0].status, h.observations[-1].effect),
                ("reopened", "reopened", "reopened"),
            )
            self.assertEqual(delivery.recorded_delivery(repo, run)["pr_state"], "MERGED")

    def test_recovered_merged_pr_is_recorded_immediately(self) -> None:
        repo, base = self.repository("AniStar", "main")
        changes.git(repo, "remote", "add", "origin", "https://github.com/fixture/AniStar.git")
        changes.git(repo, "config", "factory.targetBranch", "main")
        run = self.checked_run(repo, base, allow_pr=True)
        link = "https://github.com/fixture/AniStar/pull/1"
        with patch.object(
            delivery,
            "_publish",
            return_value={"pr": link, "commit": "f" * 40, "pr_state": "MERGED"},
        ):
            handoff = delivery.advance(repo, run, {"action": "publish"})
        child = run.state.facts["child"]
        self.assertEqual(
            (child["finding"], child["attempt"], "merged", link),
            (handoff["finding"], handoff["attempt"], handoff["pr_outcome"], handoff["pr"]),
        )

    def test_no_publication_without_authority_or_known_target_and_no_candidate_drift(self) -> None:
        origin = "https://github.com/fixture/AniStar.git"
        for name, permitted in (
            ("authorized-no-remote", True),
            ("known-no-consent", False),
            ("ambiguous-branch", True),
        ):
            with self.subTest(name=name):
                repo, base = self.repository(name, "main")
                if name != "authorized-no-remote":
                    changes.git(repo, "remote", "add", "origin", origin)
                if name != "ambiguous-branch":
                    changes.git(repo, "config", "factory.targetBranch", "main")
                if name == "known-no-consent":
                    changes.git(repo, "config", "remote.origin.pushurl", origin)
                run = self.checked_run(repo, base, allow_pr=permitted)
                pin = run.subject["repository_pin"]
                target = "fixture/AniStar" if name != "authorized-no-remote" else None
                branch, pinned_base = (None, None) if name == "ambiguous-branch" else ("main", base)
                self.assertEqual(
                    (branch, pinned_base, target, target),
                    (pin["branch"], pin["base"], pin["github"], pin["push_github"]),
                )
                if name == "authorized-no-remote":
                    changes.git(repo, "remote", "add", "unexpected", origin)
                with self.no_publication():
                    if name == "known-no-consent":
                        registry = current_database().retro
                        finding = run.state.facts["child"]["finding"]
                        verified = registry.show(repo, VARIANT, finding)
                        self.assertIsNotNone(verified)
                        procedure = repo / "procedure.txt"
                        correct = procedure.read_bytes()
                        procedure.write_text("Unverified change")
                        with self.assertRaisesRegex(Invalid, "Candidate or verified patch changed"):
                            delivery.advance(repo, run, {"action": "publish"})
                        procedure.write_bytes(correct)

                        changes.git(
                            repo,
                            "remote",
                            "set-url",
                            "origin",
                            "https://github.com/fixture/Lab.git",
                        )
                        with self.assertRaisesRegex(Invalid, "Repository, target or base"):
                            delivery.advance(repo, run, {"action": "publish"})
                        changes.git(repo, "remote", "set-url", "origin", origin)
                        self.assertNotIn("delivery", run.state.facts)
                        self.assertEqual(verified, registry.show(repo, VARIANT, finding))

                    local = delivery.advance(repo, run, {"action": "publish"})
                self.assertEqual(local["method"], "local")
                self.assertEqual(
                    local["sha256"], sha256(Path(local["patch"]).read_bytes()).hexdigest()
                )
                self.assertEqual(b"", changes.git(repo, "for-each-ref", "refs/factory/"))
                self.assertEqual(base, changes.git(repo, "rev-parse", "HEAD").decode().strip())
