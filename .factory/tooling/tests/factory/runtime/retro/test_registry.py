"""Registry controls through the project launcher and repository contract."""

import json
import sqlite3
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest

from factory.database.provider import current_database
from factory.database.sqlite.retro_schema import DATABASE
from factory.runtime.retro.models import (
    Attempt,
    AttemptUpdate,
    FileVersion,
    FindingDecision,
    RetroAssignment,
    RetroError,
    RetroObservation,
    RetroReceipt,
    RetroReport,
    RetroSource,
    VersionEvidence,
)
from factory.runtime.workflow_core import digest
from tests import CLI

VARIANT = "fixture-draft"
PROCESS = "implement"
ROLE = ".factory/roles/implementer.md"
CONTRACT = ".factory/contracts/implementer.md"


def assignment(report: RetroReport, *sources: RetroSource) -> RetroAssignment:
    return RetroAssignment(
        dispatch=report.dispatch, mode=report.mode, variant=report.variant, sources=sources
    )


def observation(source: str, key: str, **updates: Any) -> RetroObservation:
    return RetroObservation(
        **{
            "source_id": source,
            "episode": key,
            "evidence": f"workflow:{source}#summary",
            "process": PROCESS,
            "operation": "retry-check",
            "condition": "Повтор проверки после согласования",
            "symptom": "Лишний запуск",
            "rationale": "The source describes this outcome for the same scenario",
            "outcome": "failure",
            **updates,
        }
    )


def report(dispatch: str, *items: RetroObservation, **updates: Any) -> RetroReport:
    return RetroReport(
        **{
            "dispatch": dispatch,
            "variant": VARIANT,
            "mode": "record",
            "summary": "Observed retry during the selected workflow",
            "observations": items,
            **updates,
        }
    )


def source(source_id: str, *, process: str = PROCESS) -> RetroSource:
    return RetroSource(
        source_id=source_id, process=process, evidence=(f"workflow:{source_id}#summary",)
    )


@pytest.mark.level("unit")
class AttemptAttributionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.before = {ROLE: digest(b"before role"), CONTRACT: digest(b"before contract")}
        self.after = {ROLE: digest(b"after role"), CONTRACT: digest(b"after contract")}
        self.active = Attempt(
            attempt_id="attempt-1",
            finding_id="finding-1",
            run_id="parent",
            status="active",
            started_at="2026-12-22T00:00:00Z",
        )
        self.verified = self.active.with_update(
            AttemptUpdate(
                request_id="verified",
                status="verified",
                evidence="Pinned comparison",
                files={
                    path: FileVersion(before=before, after=self.after[path])
                    for path, before in self.before.items()
                },
            )
        )

    def test_presence_requires_a_complete_matching_version(self) -> None:
        self.assertEqual(self.verified.presence(None), "unknown")
        for files, expected in (
            (self.before, "absent"),
            ({ROLE: self.after[ROLE]}, "unknown"),
            ({**self.after, ROLE: digest(b"third role")}, "unknown"),
            ({**self.after, ROLE: self.before[ROLE]}, "unknown"),
            ({**self.after, "lib/example.dart": digest(b"unrelated")}, "present"),
        ):
            with self.subTest(files=files):
                archived = VersionEvidence(ref="workflow:example#pinned-factory-files", files=files)
                self.assertEqual(self.verified.presence(archived), expected)

    def test_delivery_and_comparable_observations_have_distinct_effects(self) -> None:
        delivery = "https://example.test/pull/22"
        delivered = self.verified.with_update(
            AttemptUpdate(
                request_id="delivered", status="delivered", evidence=delivery, reference=delivery
            )
        )
        with self.assertRaisesRegex(RetroError, "Deployment needs evidence distinct from delivery"):
            delivered.with_update(
                AttemptUpdate(request_id="invalid", status="deployed", evidence=delivery)
            )
        self.assertEqual(delivered.status, "delivered")
        self.assertEqual(delivered.updates[-1].reference, delivery)

        archive = VersionEvidence(ref="workflow:first#pinned-factory-files", files=self.after)
        item = observation(
            "first", "outside-comparison", outcome="success", version_evidence=archive.ref
        )
        deployed, presence, effect = delivered.observe(
            item, archive, "obs-first", same_operation=True
        )
        self.assertEqual((deployed.status, presence, effect), ("deployed", "present", "unknown"))
        self.assertEqual(deployed.updates[-1].evidence, archive.ref)

        archive = VersionEvidence(ref="workflow:second#pinned-factory-files", files=self.after)
        item = observation(
            "second", "confirmed", outcome="success", comparable=True, version_evidence=archive.ref
        )
        confirmed, presence, effect = deployed.observe(
            item, archive, "obs-second", same_operation=True
        )
        self.assertEqual((confirmed.status, presence, effect), ("confirmed", "present", "verified"))

        archive = VersionEvidence(ref="workflow:later#pinned-factory-files", files=self.after)
        item = observation(
            "later", "recurrence", outcome="failure", comparable=True, version_evidence=archive.ref
        )
        reopened, presence, effect = confirmed.observe(
            item, archive, "obs-later", same_operation=True
        )
        self.assertEqual((reopened.status, presence, effect), ("reopened", "present", "reopened"))
        for attempt in (self.verified, delivered, deployed, confirmed, reopened):
            self.assertEqual(attempt.attempt_id, self.active.attempt_id)


class RetroRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="retro-control-")))
        self.path = self.root / DATABASE
        self.registry = current_database().retro

    def launch(self, *argv: str, variant: str = VARIANT) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*CLI, "retro", "--workspace", str(self.root), "--variant", variant, *argv],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    def execute(self, *argv: str, status: int = 0, variant: str = VARIANT) -> Any:
        process = self.launch(*argv, "--json", variant=variant)
        self.assertEqual(process.returncode, status, (process.stdout, process.stderr))
        self.assertEqual(process.stderr, "")
        result = json.loads(process.stdout)
        self.assertIs(result["ok"], status == 0)
        return result["result" if status == 0 else "error"]

    def submit(self, report: RetroReport, *sources: RetroSource) -> RetroReceipt:
        self.registry.register_assignment(self.root, assignment(report, *sources))
        path = self.root / "retro report.json"
        path.write_text(report.model_dump_json(), encoding="utf-8")
        result = self.execute("submit", "--dispatch", report.dispatch, "--report", str(path))
        return RetroReceipt.model_validate_json(json.dumps(result))

    def start_finding(self) -> RetroReceipt:
        return self.submit(
            report("dispatch-first", observation("initial-run", "retry-after-approval")),
            source("initial-run"),
        )

    @pytest.mark.level("integration")
    def test_new_group_counts_distinct_episodes_and_requires_revalidation_on_reuse(self) -> None:
        keys = ("west", "south", "east")
        items = [observation(k, k, new_group="lookup") for k in keys]
        sources = [source(k) for k in keys]
        first = self.submit(report("first", *items), *sources)
        self.assertEqual(1, len({row.finding_id for row in first.observations}))
        fid = first.observations[0].finding_id
        self.assertEqual(
            first.observations, self.submit(report("replay", *items), *sources).observations
        )
        for local_name in ("different-name", None):
            renamed = [item.model_copy(update={"new_group": local_name}) for item in items]
            replay = self.submit(report(f"rename-{local_name}", *renamed), *sources)
            self.assertEqual(first.observations, replay.observations)
        existing = self.registry.show(self.root, VARIANT, fid)
        assert existing is not None
        self.assertEqual(3, len(existing.observations))

        another = observation("fourth", "fourth", new_group="lookup")
        for rows in ([*items, another], [another, *items]):
            payload = report("mixed", *rows)
            with self.assertRaises(RetroError):
                self.registry.import_report(
                    self.root, assignment(payload, *sources, source("fourth")), payload
                )
            self.assertIsNone(self.registry.find_episode(self.root, VARIANT, "fourth", "fourth"))
        outsider = self.submit(report("other", another), source("fourth"))
        self.assertNotEqual(fid, outsider.observations[0].finding_id)

    @pytest.mark.level("integration")
    def test_different_operations_cannot_be_grouped_in_one_transaction(self) -> None:
        data = report(
            "invalid",
            observation("first", "first", new_group="key"),
            observation("second", "second", new_group="key", operation="unrelated"),
        )
        with self.assertRaisesRegex(RetroError, "same process and operation"):
            self.registry.import_report(
                self.root, assignment(data, source("first"), source("second")), data
            )
        self.assertIsNone(self.registry.find_episode(self.root, VARIANT, "first", "first"))

    @pytest.mark.level("integration")
    def test_unconfirmed_episode_requires_its_own_evidence_backed_selection(self) -> None:
        item = observation("source", "blocked-report", outcome="unknown")
        [episode] = self.submit(report("typed", item), source("source")).observations
        reserve = self.registry.reserve_attempt
        args = (self.root, VARIANT, episode.finding_id)
        with self.assertRaisesRegex(RetroError, "not ready"):
            reserve(*args, "parent")
        choice = FindingDecision(
            run_id="parent",
            request_id="judge",
            decision="selected",
            reason="Reproduce the missing contract",
            evidence=item.evidence,
            observation_ids=(episode.observation_id,),
        )
        self.registry.record_decision(*args, episode.revision, choice)
        with self.assertRaisesRegex(RetroError, "not ready"):
            reserve(*args, "other-parent")
        attempt = reserve(*args, "parent")
        self.assertEqual(attempt, reserve(*args, "parent"))
        self.assertEqual(attempt.status, "active")

    @pytest.mark.level("integration")
    def test_help_registers_four_commands_and_read_only_effects(self) -> None:
        text = self.launch("submit", "--help")
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("recover the original receipt", text.stdout)
        self.assertIn("--dispatch", text.stdout)
        command = self.launch("submit", "--help", "--json")
        self.assertEqual(command.returncode, 0, command.stderr)
        details = json.loads(command.stdout)["commands"][0]
        self.assertEqual(details["effects"]["may_write"], ["retro-registry"])
        guide = subprocess.run(
            [*CLI, "help", "agents"],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        self.assertEqual(guide.returncode, 0, guide.stderr)
        self.assertIn("retro submit --dispatch DISPATCH --report FILE", guide.stdout)
        catalog = subprocess.run(
            [*CLI, "help", "--json"],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        self.assertEqual(catalog.returncode, 0, catalog.stderr)
        commands = {
            row["path"][-1]: row
            for row in json.loads(catalog.stdout)["commands"]
            if row["path"][:1] == ["retro"]
        }
        self.assertEqual(set(commands), {"retro", "list", "search", "show", "submit"})
        for operation in ("list", "search", "show"):
            self.assertEqual(commands[operation]["effects"]["may_write"], [])
        self.assertEqual(list(self.root.iterdir()), [])

    @pytest.mark.level("integration")
    def test_missing_corrupt_and_unsupported_registry_are_distinct(self) -> None:
        self.assertEqual(self.execute("list"), [])
        self.assertEqual(self.execute("search", "ошибка"), [])
        self.assertEqual(self.execute("show", "missing", status=1)["code"], "retro_not_found")
        self.assertFalse(self.path.exists())
        self.path.parent.mkdir(parents=True)
        corrupt = b"not a SQLite database" * 100
        self.path.write_bytes(corrupt)
        self.assertEqual(self.execute("list", status=1)["code"], "database_corrupt")
        self.assertEqual(self.path.read_bytes(), corrupt)
        self.path.unlink()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE obsolete(revision TEXT)")
        original = self.path.read_bytes()
        self.assertEqual(self.execute("search", "", status=1)["code"], "database_schema")
        with self.assertRaisesRegex(RetroError, "Unsupported retro registry"):
            self.registry.import_report(
                self.root, assignment(report("import-control")), report("original-control")
            )
        self.assertEqual(self.path.read_bytes(), original)

    @pytest.mark.level("integration")
    def test_submission_identity_replay_scope_and_rollback(self) -> None:
        first = self.start_finding()
        registered = self.root / "retro report.json"
        # Ignore the first result like a caller interrupted before it could close the assignment.
        again = self.execute("submit", "--dispatch", first.dispatch, "--report", str(registered))
        self.assertEqual(again, first.model_dump(mode="json"))
        exact = first.observations[0]
        self.assertEqual(
            self.execute("show", "--source", exact.source_id, "--episode", exact.episode),
            exact.model_dump(mode="json"),
        )
        self.assertEqual(self.registry.receipt(self.root, VARIANT, first.dispatch), first)

        other = report("different-draft", observation("foreign-run", "retry"))
        self.registry.register_assignment(self.root, assignment(other, source("foreign-run")))
        self.assertEqual(
            self.execute(
                "submit", "--dispatch", other.dispatch, "--report", str(registered), status=1
            )["code"],
            "retro_assignment",
        )
        self.assertEqual(
            self.execute(
                "submit",
                "--dispatch",
                first.dispatch,
                "--report",
                str(registered),
                status=1,
                variant="different-variant",
            )["code"],
            "retro_assignment",
        )

        registered.write_text(
            report(
                first.dispatch, observation("initial-run", exact.episode), summary="Changed"
            ).model_dump_json(),
            encoding="utf-8",
        )
        self.assertEqual(
            self.execute(
                "submit", "--dispatch", first.dispatch, "--report", str(registered), status=1
            )["code"],
            "retro_conflict",
        )

        invalid = report(
            other.dispatch,
            observation("foreign-run", "valid-first"),
            observation("foreign-run", "broken", version_evidence="unassigned snapshot"),
        )
        registered.write_text(invalid.model_dump_json(), encoding="utf-8")
        self.assertEqual(
            self.execute(
                "submit", "--dispatch", invalid.dispatch, "--report", str(registered), status=1
            )["code"],
            "retro_scope",
        )
        self.assertIsNone(
            self.registry.find_episode(self.root, VARIANT, "foreign-run", "valid-first")
        )

        stale_package = report(
            other.dispatch,
            observation("foreign-run", "rolled-back"),
            observation(
                "foreign-run",
                "later",
                finding_id=exact.finding_id,
                expected_revision=2,
            ),
        )
        registered.write_text(stale_package.model_dump_json(), encoding="utf-8")
        error = self.execute(
            "submit", "--dispatch", other.dispatch, "--report", str(registered), status=1
        )
        self.assertEqual(error["code"], "retro_revision_conflict")
        self.assertEqual((error["finding_id"], error["current_revision"]), (exact.finding_id, 1))
        self.assertIsNone(
            self.registry.find_episode(self.root, VARIANT, "foreign-run", "rolled-back")
        )

        self.registry.revoke_assignment(self.root, other.dispatch)
        self.assertEqual(
            self.execute(
                "submit", "--dispatch", other.dispatch, "--report", str(registered), status=1
            )["code"],
            "retro_assignment",
        )
        self.registry.revoke_assignment(self.root, first.dispatch)
        original = report(first.dispatch, observation("initial-run", exact.episode))
        registered.write_text(original.model_dump_json(), encoding="utf-8")
        self.assertEqual(
            self.execute("submit", "--dispatch", first.dispatch, "--report", str(registered)), again
        )
        registered.write_text('{"unknown_secret_key":"sensitive data"}', encoding="utf-8")
        invalid_error = self.execute(
            "submit", "--dispatch", first.dispatch, "--report", str(registered), status=1
        )
        self.assertEqual(invalid_error["code"], "retro_report")
        self.assertNotIn("sensitive data", str(invalid_error))
        self.assertNotIn("unknown_secret_key", str(invalid_error))

    @pytest.mark.level("integration")
    def test_analysis_only_and_concurrent_import_and_reservation(self) -> None:
        original = report(
            "analysis-dispatch", observation("original", "episode"), mode="analysis-only"
        )
        self.registry.register_assignment(self.root, assignment(original, source("original")))
        file = self.root / "analysis.json"
        file.write_text(original.model_dump_json(), encoding="utf-8")
        error = self.execute(
            "submit", "--dispatch", original.dispatch, "--report", str(file), status=1
        )
        self.assertEqual(error["code"], "retro_read_only")
        forged = original.model_copy(update={"mode": "record"})
        file.write_text(forged.model_dump_json(), encoding="utf-8")
        self.assertEqual(
            self.execute(
                "submit", "--dispatch", original.dispatch, "--report", str(file), status=1
            )["code"],
            "retro_assignment",
        )
        self.assertFalse(self.path.exists())
        permit = assignment(report("import-dispatch"), source("original"))
        barrier = Barrier(2)

        def import_or_reserve(run: str) -> tuple[RetroReceipt, str]:
            barrier.wait(timeout=5)
            receipt = self.registry.import_report(self.root, permit, original)
            active = self.registry.reserve_attempt(
                self.root,
                VARIANT,
                receipt.observations[0].finding_id,
                run,
            )
            return receipt, active.attempt_id

        with ThreadPoolExecutor(max_workers=2) as pool:
            left, right = pool.map(import_or_reserve, ("parent-one", "parent-two"))
        self.assertEqual(left, right)
        accepted = left[0].observations[0]
        later_dispatch = original.model_copy(
            update={"dispatch": "second-retro", "summary": "New wording"}
        )
        later = self.registry.import_report(self.root, permit, later_dispatch)
        self.assertEqual(later.observations, (accepted,))
        self.assertEqual(self.registry.import_report(self.root, permit, original), left[0])
        conflicting = report(
            "conflicting-retro", observation("original", "episode", outcome="unknown")
        )
        with self.assertRaisesRegex(RetroError, "source episode"):
            self.registry.import_report(self.root, permit, conflicting)
        history = self.execute("show", accepted.finding_id)
        self.assertEqual(len(history["observations"]), 1)
        self.assertEqual([attempt["status"] for attempt in history["attempts"]], ["active"])
        self.assertEqual(history["attempts"][0]["attempt_id"], left[1])

    @pytest.mark.level("integration")
    def test_fts_cyrillic_tie_scope_and_rebuild(self) -> None:
        ids = []
        for index in range(5):
            run = f"run-{index}"
            process = PROCESS if index != 3 else "planning"
            variant = VARIANT if index != 4 else "different-variant"
            item = observation(
                run,
                "retry",
                process=process,
                symptom="Сбо\u0438\u0306 повторяется после согласования",
            )
            submitted = report(f"dispatch-{index}", item, variant=variant)
            self.registry.register_assignment(
                self.root, assignment(submitted, source(run, process=process))
            )
            receipt = self.registry.submit(
                self.root, submitted.dispatch, submitted, variant=variant
            )
            if process == PROCESS and variant == VARIANT:
                ids.append(receipt.observations[0].finding_id)
        rows = self.execute("search", '"СБОЙ" + сбой OR', "--process", PROCESS)
        self.assertEqual([row["finding"]["finding_id"] for row in rows], sorted(ids))
        self.assertTrue(all("Сбой" in row["snippet"] for row in rows))
        duplicate = self.execute("search", "сбои\u0306", "--process", PROCESS)
        self.assertEqual(rows, duplicate)
        all_matches = self.execute("search", "сбой", "--limit", "20")
        self.assertEqual(len(all_matches), 4)
        self.assertEqual(len(self.execute("search", "сбой", variant="different-variant")), 1)
        self.assertEqual(
            self.execute("list", "--limit", "1", "--offset", "2", "--process", PROCESS)[0][
                "finding_id"
            ],
            ids[0],
        )
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM retro_terms WHERE finding_id=?", (ids[0],))
        self.assertEqual(len(self.execute("search", "сбой", "--process", PROCESS)), 2)
        self.assertEqual(self.registry.rebuild_index(self.root, VARIANT), 4)
        self.assertEqual(self.execute("search", "сбой", "--process", PROCESS), rows)
        self.assertEqual(len(self.execute("search", "сбой", variant="different-variant")), 1)

    def archived_source(self, role: str, contract: str, *, partial: bool = False) -> RetroSource:
        from factory.runtime.workflow_config import load_config
        from tests.factory.runtime.workflow_fixture import WorkflowFixture

        fixture = WorkflowFixture(self.addCleanup)
        configuration = fixture.config_file(lambda raw: None).resolve()
        for file, value in ((ROLE, role), (CONTRACT, contract)):
            (configuration.parent / file.removeprefix(".factory/")).write_text(
                value, encoding="utf-8"
            )
        (fixture.root / "lib/example.dart").write_text("unrelated feature update", encoding="utf-8")
        fixture.config = load_config(configuration)
        run = fixture.init()["run_id"]
        fixture.ledger.archive("cancelled", "Fixture episode, separate controller history")
        fixture.ledger.clean()
        db = current_database()
        self.assertFalse(db.runs.has_current(fixture.root))
        archived = db.history.archived_state(fixture.root, run)
        file_hashes = archived["config"]["_files"]
        files = {
            file: file_hashes[str(configuration.parent / file.removeprefix(".factory/"))]
            for file in ((ROLE,) if partial else (ROLE, CONTRACT))
        }
        self.assertEqual(files[ROLE], digest(role.encode()))
        ref = f"workflow:{run}#pinned-factory-files"
        return RetroSource(
            source_id=run,
            process=PROCESS,
            evidence=(f"workflow:{run}#summary", ref),
            versions=(VersionEvidence(ref=ref, files=files),),
        )

    @pytest.mark.level("integration")
    def test_archive_attribution_survives_cleanup_pr_and_unrelated_files(self) -> None:
        receipt = self.start_finding().observations[0]
        finding_id = receipt.finding_id
        active = self.registry.reserve_attempt(self.root, VARIANT, finding_id, "parent")
        files = {
            ROLE: FileVersion(before=digest(b"before role"), after=digest(b"after role")),
            CONTRACT: FileVersion(
                before=digest(b"before contract"), after=digest(b"after contract")
            ),
        }
        self.registry.update_attempt(
            self.root,
            VARIANT,
            finding_id,
            active.attempt_id,
            AttemptUpdate(
                request_id="verified", status="verified", evidence="Pinned comparison", files=files
            ),
        )
        delivery = "https://example.test/pull/22"
        self.registry.update_attempt(
            self.root,
            VARIANT,
            finding_id,
            active.attempt_id,
            AttemptUpdate(
                request_id="delivered", status="delivered", evidence=delivery, reference=delivery
            ),
        )
        with self.assertRaisesRegex(RetroError, "Deployment needs evidence distinct"):
            self.registry.update_attempt(
                self.root,
                VARIANT,
                finding_id,
                active.attempt_id,
                AttemptUpdate(request_id="bad-deployment", status="deployed", evidence=delivery),
            )
        self.assertEqual(self.execute("list", "--status", "awaiting-check"), [])

        cases = (
            (
                "before",
                "before role",
                "before contract",
                False,
                "failure",
                True,
                "absent",
                "unknown",
                "prepared",
            ),
            (
                "incomplete",
                "after role",
                "after contract",
                True,
                "failure",
                True,
                "unknown",
                "unknown",
                "prepared",
            ),
            (
                "third",
                "third role",
                "after contract",
                False,
                "failure",
                True,
                "unknown",
                "unknown",
                "prepared",
            ),
            (
                "mixed",
                "before role",
                "after contract",
                False,
                "failure",
                True,
                "unknown",
                "unknown",
                "prepared",
            ),
            (
                "skipped",
                "after role",
                "after contract",
                False,
                "skipped",
                False,
                "present",
                "unknown",
                "awaiting-check",
            ),
            (
                "success",
                "after role",
                "after contract",
                False,
                "success",
                True,
                "present",
                "verified",
                "verified",
            ),
            (
                "repeat",
                "after role",
                "after contract",
                False,
                "failure",
                True,
                "present",
                "reopened",
                "reopened",
            ),
        )
        revision = self.execute("show", finding_id)["finding"]["revision"]
        for key, role, contract, partial, outcome, comparable, presence, effect, status in cases:
            with self.subTest(key=key):
                src = self.archived_source(role, contract, partial=partial)
                item = observation(
                    src.source_id,
                    key,
                    finding_id=finding_id,
                    expected_revision=revision,
                    version_evidence=src.versions[0].ref,
                    outcome=outcome,
                    comparable=comparable,
                )
                self.submit(report(f"retro-{key}", item), src)
                result = self.execute("show", finding_id)
                revision = result["finding"]["revision"]
                self.assertEqual(result["finding"]["status"], status)
                self.assertEqual(result["observations"][-1]["presence"], presence)
                self.assertEqual(result["observations"][-1]["effect"], effect)
                self.assertEqual(result["observations"][-1]["attempt_id"], active.attempt_id)
                self.assertEqual(len(result["attempts"]), 1)
        history = self.execute("show", finding_id)
        self.assertEqual(len(history["observations"]), 8)
        updates = history["attempts"][0]["updates"]
        self.assertEqual(updates[1]["reference"], delivery)
        self.assertEqual(updates[2]["status"], "deployed")
        self.assertEqual(updates[2]["evidence"], history["observations"][5]["version"]["ref"])
        self.assertEqual(self.execute("list", "--status", "reopened")[0]["finding_id"], finding_id)

    @pytest.mark.level("integration")
    def test_two_observations_share_initial_revision_and_keep_decision_history(self) -> None:
        exact = self.start_finding().observations[0]
        decision = FindingDecision(
            request_id="wait-on-decision",
            run_id="parent",
            decision="awaiting-evidence",
            reason="Read the original check artifact",
        )
        result = self.registry.record_decision(
            self.root, VARIANT, exact.finding_id, exact.revision, decision
        )
        items = tuple(
            observation(
                f"source-{index}",
                f"episode-{index}",
                finding_id=exact.finding_id,
                expected_revision=result.revision,
            )
            for index in range(2)
        )
        receipt = self.submit(report("linked", *items), source("source-0"), source("source-1"))
        self.assertEqual([item.revision for item in receipt.observations], [3, 4])
        history = self.execute("show", exact.finding_id)
        self.assertEqual(history["decisions"], [decision.model_dump(mode="json")])
        self.assertEqual(
            self.execute("list", "--decision", "awaiting-evidence")[0]["finding_id"],
            exact.finding_id,
        )
        self.assertEqual(
            self.registry.record_decision(self.root, VARIANT, exact.finding_id, 1, decision),
            result,
        )

    @pytest.mark.level("integration")
    def test_current_archive_itself_proves_deployment_and_reopens_with_or_without_pr(self) -> None:
        for delivered in (False, True):
            with self.subTest(delivered=delivered):
                suffix = "pr" if delivered else "local"
                finding = self.submit(
                    report(f"initial-{suffix}", observation(f"initial-{suffix}", "episode")),
                    source(f"initial-{suffix}"),
                ).observations[0]
                attempt = self.registry.reserve_attempt(
                    self.root, VARIANT, finding.finding_id, f"parent-{suffix}"
                )
                self.registry.update_attempt(
                    self.root,
                    VARIANT,
                    finding.finding_id,
                    attempt.attempt_id,
                    AttemptUpdate(
                        request_id="verified",
                        status="verified",
                        evidence="Comparative check",
                        files={
                            ROLE: FileVersion(
                                before=digest(b"before role"), after=digest(b"after role")
                            )
                        },
                    ),
                )
                expected = ["verified"]
                if delivered:
                    delivery = "https://example.test/pull/22"
                    self.registry.update_attempt(
                        self.root,
                        VARIANT,
                        finding.finding_id,
                        attempt.attempt_id,
                        AttemptUpdate(
                            request_id="delivered",
                            status="delivered",
                            evidence=delivery,
                            reference=delivery,
                        ),
                    )
                    expected.append("delivered")
                original = self.execute("show", finding.finding_id)
                self.assertEqual(original["finding"]["status"], "prepared")
                self.assertEqual(
                    [update["status"] for update in original["attempts"][0]["updates"]],
                    expected,
                )
                src = self.archived_source("after role", "original contract")
                occurrence = observation(
                    src.source_id,
                    f"repeat-{suffix}",
                    finding_id=finding.finding_id,
                    expected_revision=original["finding"]["revision"],
                    version_evidence=src.versions[0].ref,
                    comparable=True,
                )
                result = self.submit(report(f"retro-{suffix}", occurrence), src)
                self.assertEqual(result.observations[0].finding_id, finding.finding_id)
                history = self.execute("show", finding.finding_id)
                self.assertEqual(history["finding"]["status"], "reopened")
                self.assertEqual(history["observations"][-1]["presence"], "present")
                self.assertEqual(history["observations"][-1]["effect"], "reopened")
                updates = history["attempts"][0]["updates"]
                self.assertEqual([update["status"] for update in updates], [*expected, "deployed"])
                self.assertEqual(updates[-1]["evidence"], src.versions[0].ref)
                if delivered:
                    self.assertEqual(updates[-2]["reference"], delivery)
                else:
                    handoff = AttemptUpdate(
                        request_id="late-delivery",
                        status="delivered",
                        reference="checked.patch",
                        evidence="Verified patch digest",
                    )
                    self.registry.update_attempt(
                        self.root, VARIANT, finding.finding_id, attempt.attempt_id, handoff
                    )
                    latest = self.execute("show", finding.finding_id)
                    self.assertEqual(latest["finding"]["status"], "reopened")
                    self.assertEqual(latest["attempts"][0]["status"], "reopened")
                    self.assertEqual(
                        latest["attempts"][0]["updates"][-1]["reference"], "checked.patch"
                    )

    @pytest.mark.level("integration")
    def test_list_rejects_offsets_outside_sqlite_integer_range(self) -> None:
        self.start_finding()
        self.assertEqual(self.execute("list", "--offset", str(2**63 - 1)), [])
        for offset in ("-1", str(2**63)):
            with self.subTest(offset=offset):
                error = self.execute("list", "--offset", offset, status=1)
                self.assertEqual(error["code"], "retro_arguments")
