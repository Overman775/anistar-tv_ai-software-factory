from __future__ import annotations

import hashlib
import json
import subprocess
import unittest
from pathlib import Path
from typing import Any

import pytest

from factory.decompose.graph.relations import check_deferred_cycles, check_mixed_relation_cycles
from factory.decompose.graph.task_data import load_source_lock, load_tasks
from factory.decompose.graph.validation import validate_dependencies, validate_markdown_files
from factory.decompose.staging.manifest import staged_manifest
from factory.tasks.criteria import plan_criteria
from tests import CLI
from tests.factory.decompose.fixture_task_graph import TaskGraphFixture
from tests.fixture_bundle import ROOT as FIXTURE_ROOT


@pytest.mark.level("integration")
class GenerateTaskGraphTest(unittest.TestCase, TaskGraphFixture):
    def setUp(self) -> None:
        TaskGraphFixture.__init__(self, self.addCleanup)

    def test_complete_manifest_and_graph_include_the_same_nested_envelopes(self) -> None:
        first, second = self.task(), self.task("orders-history-02")
        self.write_tasks([first, second])
        regular = self.tasks_dir / "generated"
        other = self.tasks_dir / ".draft [orders]"
        other.mkdir()
        (regular / second["filename"]).rename(other / second["filename"])
        data = json.loads((regular / "task_result.json").read_bytes())
        # One producer covers a capability declared in the other envelope as well.
        data["capability_coverage"][0]["task_ids"].append(second["id"])
        card = other / second["filename"]
        card.write_text(card.read_text().replace("CAP-02", "CAP-01, CAP-02"))
        for directory, task, coverage in zip(
            (regular, other), (first, second), data["capability_coverage"], strict=True
        ):
            part = dict(
                data,
                tasks=[task],
                capability_coverage=[coverage],
                total_min_hours=6,
                total_max_hours=8,
            )
            (directory / "task_result.json").write_text(json.dumps(part))

        hashes, count = staged_manifest(self.tasks_dir)
        self.assertEqual((4, 2), (len(hashes), count))
        loaded = load_tasks(self.tasks_dir)
        self.assertEqual(set(loaded["tasks"]), {first["id"], second["id"]})
        self.assertEqual([], loaded["errors"])
        result = self.run_cli("--core-only", "--json")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(count, json.loads(result.stdout)["task_count"])

    def test_malformed_coverage_is_a_graph_failure_with_diagnostics(self) -> None:
        self.write_tasks([self.task()])
        path = self.tasks_dir / "generated/task_result.json"
        data = json.loads(path.read_bytes())
        data["capability_coverage"][0]["coverage"] = []
        path.write_text(json.dumps(data))
        result = self.run_cli("--core-only", "--json")
        self.assertEqual(1, result.returncode)
        self.assertNotIn("Traceback", result.stderr)
        proof = json.loads(result.stdout)
        self.assertEqual("FAIL", proof["status"])
        self.assertIn("coverage", str(proof["diagnostics"]))

    def test_only_one_matching_task_header_can_cross_into_implementation(self) -> None:
        task = self.task(blocked_by=["API access, including `sandbox`", "Artwork"])
        tasks = self.write_tasks([task])
        envelopes = load_tasks(self.tasks_dir)["envelopes"]
        path = self.tasks_dir / "generated" / task["filename"]
        card = path.read_text()
        for old, replacement in (
            ("orders-plan, revision 2", "other-orders-plan, revision 12"),
            ("revision 2", "revision 20"),
            ("- **ID:**", "## Example\n- **ID:**"),
            ("- **ID:**", "- **ID:** orders-list-core-01\n- **ID:**"),
            ("AC-01", "AC-01\n- **Acceptance criteria:** AC-05"),
            ("AC-01", "AC-01, XAC-03"),
            ("**Depends on:** —", "**Depends on:** orders-other-02"),
            ("**Parent task:** —", "**Parent task:** orders-other-02"),
            ("**Blocked by:** API access, including `sandbox`, Artwork", "**Blocked by:** —"),
        ):
            with self.subTest(replacement=replacement):
                self.assertIn(old, card)
                path.write_text(card.replace(old, replacement))
                self.assertTrue(validate_markdown_files(tasks, envelopes))
        path.write_text(
            card.replace("orders-plan, revision 2", "`orders-plan`, revision `2` ([plan](plan.md))")
            + "\n## Example\n- **ID:** unrelated\n"
        )
        self.assertEqual([], validate_markdown_files(tasks, envelopes))

    def test_preparation_needs_an_executable_acceptance_contract(self) -> None:
        producer, closer = self.contributor_pair()
        producer.update(purpose="technical_preparation", consumers=[closer["id"]])
        self.write_tasks([producer, closer])
        self.assertEqual(0, self.run_cli("--core-only").returncode)
        for field in ("contributes_to_acceptance_ids", "local_acceptance_criteria"):
            with self.subTest(missing=field):
                self.write_tasks([{**producer, field: []}, closer])
                result = self.run_cli("--core-only")
                self.assertEqual(1, result.returncode, result.stderr)
                self.assertIn("acceptance", result.stderr)

    def test_markdown_unreadable_after_load(self) -> None:
        for mutation in ("remove", "invalid encoding"):
            with self.subTest(mutation=mutation):
                task = self.task()
                tasks = self.write_tasks([task])
                envelopes = load_tasks(self.tasks_dir)["envelopes"]
                path = self.tasks_dir / "generated" / task["filename"]
                if mutation == "remove":
                    path.unlink()
                else:
                    path.write_bytes(b"\xff")
                errors = validate_markdown_files(tasks, envelopes)
                self.assertTrue(
                    any(
                        task["id"] in error and "Markdown cannot be read" in error
                        for error in errors
                    )
                )

    def test_graph_rejects_symlinked_staging_directory_before_loading(self) -> None:
        external = self.root / "external"
        external.mkdir()
        (external / "task_result.json").write_text("{}")
        link = self.tasks_dir / "linked"
        try:
            link.symlink_to(external, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        result = self.run_cli("--core-only")
        self.assertEqual(2, result.returncode)
        self.assertIn("unsafe entry", result.stderr)

    def test_graph_rejects_symlink_in_staging_or_source_ancestors(self) -> None:
        external = self.root / "external-state"
        (external / "tasks").mkdir(parents=True)
        (external / "source.json").write_text("{}")
        parent = self.root / "factory"
        parent.mkdir()
        link = parent / "staging"
        try:
            link.symlink_to(external, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        for option, name in (("--staging-dir", "tasks"), ("--source-lock", "source.json")):
            result = self.run_cli("--core-only", option, str(link / name))
            self.assertEqual(2, result.returncode)
            self.assertIn("Symlink in projection path", result.stderr)

    def test_empty_capability_ids_source_lock_is_rejected(self) -> None:
        _, messages = load_source_lock(str(self.source_lock))

        self.assertTrue(any("capability_ids" in message for message in messages))

    def test_source_lock_records_verifiable_git_provenance_without_guessing_dirty_head(
        self,
    ) -> None:
        plan = self.root / "plan.md"
        content = (
            "### Acceptance criteria\n| ID | Applicability | Criterion | Verification |\n"
            "| --- | --- | --- | --- |\n| AC-01 | global | Outcome | Verify |\n"
        )
        plan.write_text(content)
        lock = {
            "plan_id": "orders-plan",
            "plan_revision": 2,
            "plan_hash": "sha256:" + hashlib.sha256(content.rstrip().encode()).hexdigest(),
            "plan_content_hash": "sha256:" + hashlib.sha256(plan.read_bytes()).hexdigest(),
            "plan_path": str(plan),
            "capability_ids": ["CAP-01"],
            "acceptance_ids": ["AC-01"],
        }
        self.source_lock.write_text(json.dumps(lock))
        self.assertEqual(load_source_lock(self.source_lock)[1], [])  # no repository
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "add", "plan.md"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.root),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                "plan",
            ],
            check=True,
        )
        commit = subprocess.check_output(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True
        ).strip()
        self.assertEqual(load_source_lock(self.source_lock)[1], [])
        lock["plan_commit"] = commit
        self.source_lock.write_text(json.dumps(lock))
        self.assertEqual(load_source_lock(self.source_lock)[1], [])
        plan.write_bytes(content.replace("\n", "\r\n").encode())
        lock["plan_content_hash"] = "sha256:" + hashlib.sha256(plan.read_bytes()).hexdigest()
        self.source_lock.write_text(json.dumps(lock))
        self.assertEqual(load_source_lock(self.source_lock)[1], [])
        del lock["plan_commit"]
        self.source_lock.write_text(json.dumps(lock))
        self.assertEqual(load_source_lock(self.source_lock)[1], [])
        lock["plan_commit"] = commit
        tree = subprocess.check_output(
            ["git", "-C", str(self.root), "rev-parse", "HEAD^{tree}"], text=True
        ).strip()
        lock["plan_commit"] = tree
        self.source_lock.write_text(json.dumps(lock))
        self.assertTrue(
            any(
                "does not identify a Git commit" in m for m in load_source_lock(self.source_lock)[1]
            )
        )
        lock["plan_commit"] = "0" * 40
        self.source_lock.write_text(json.dumps(lock))
        self.assertTrue(
            any("plan_commit does not identify" in m for m in load_source_lock(self.source_lock)[1])
        )
        changed = content + "\nUncommitted change.\n"
        plan.write_text(changed)
        lock["plan_hash"] = "sha256:" + hashlib.sha256(changed.rstrip().encode()).hexdigest()
        lock["plan_content_hash"] = "sha256:" + hashlib.sha256(plan.read_bytes()).hexdigest()
        lock["plan_commit"] = commit
        self.source_lock.write_text(json.dumps(lock))
        self.assertTrue(
            any("plan_commit does not identify" in m for m in load_source_lock(self.source_lock)[1])
        )
        del lock["plan_commit"]
        self.source_lock.write_text(json.dumps(lock))
        self.assertEqual(load_source_lock(self.source_lock)[1], [])

    def run_cli(self, *options: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                *CLI,
                "decompose",
                "graph",
                "--config",
                str(FIXTURE_ROOT / "factory.yaml"),
                "--staging-dir",
                str(self.tasks_dir),
                "--output",
                str(self.root / "graph.md"),
                "--source-lock",
                str(self.source_lock),
                *options,
            ],
            check=False,
            capture_output=True,
            text=True,
        )

    def contributor_pair(self) -> tuple[dict[str, Any], dict[str, Any]]:
        producer = self.task(
            "orders-producer-01",
            acceptance_ids=[],
            contributes_to_acceptance_ids=["AC-01"],
            local_acceptance_criteria=[
                {
                    "id": "AC-01",
                    "applies_to": "global",
                    "requirement": "Bounded producer output",
                    "verification": "Observe producer output",
                }
            ],
        )
        closer = self.task(
            "orders-full-flow-02", acceptance_ids=["AC-01"], depends_on=["orders-producer-01"]
        )
        return producer, closer

    def test_functional_contributor_accepts_locally_before_dependent_full_closer(self) -> None:
        self.write_tasks(list(self.contributor_pair()))
        result = self.run_cli()
        self.assertEqual(0, result.returncode, result.stderr)

    def test_functional_contributor_requires_local_acceptance(self) -> None:
        producer, closer = self.contributor_pair()
        producer["local_acceptance_criteria"] = []
        self.write_tasks([producer, closer])
        result = self.run_cli()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("acceptance criteria", result.stderr)

    def test_full_closer_must_await_all_functional_contributors(self) -> None:
        producer, closer = self.contributor_pair()
        closer["depends_on"] = []
        self.write_tasks([producer, closer])
        result = self.run_cli()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("closer must depend on all contributors", result.stderr)

    def test_contribution_cannot_replace_full_acceptance_closer(self) -> None:
        self.write_tasks(list(self.contributor_pair()))
        task_file = self.tasks_dir / "generated/task_result.json"
        payload = json.loads(task_file.read_text())
        closer = payload["tasks"][1]
        closer["acceptance_ids"] = []
        closer["contributes_to_acceptance_ids"] = ["AC-01"]
        closer["local_acceptance_criteria"] = payload["tasks"][0]["local_acceptance_criteria"]
        task_file.write_text(json.dumps(payload))
        result = self.run_cli()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Acceptance closer coverage", result.stderr)

    def test_local_acceptance_markdown_must_preserve_envelope_meaning(self) -> None:
        producer, closer = self.contributor_pair()
        self.write_tasks([producer, closer])
        markdown = self.tasks_dir / "generated" / producer["filename"]
        markdown.write_text(
            markdown.read_text().replace("Bounded producer output", "Different local output")
        )
        result = self.run_cli()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Local acceptance Markdown differs", result.stderr)

    def test_source_lock_pins_exact_bytes_in_addition_to_normalized_hash(self) -> None:
        self.write_tasks([self.task()])
        lock = json.loads(self.source_lock.read_text())
        plan = Path(lock["plan_path"])
        plan.write_bytes(plan.read_bytes() + b"  ")
        _, messages = load_source_lock(str(self.source_lock))
        self.assertTrue(any("plan_content_hash differs" in message for message in messages))
        result = self.run_cli()
        self.assertEqual(2, result.returncode, result.stderr)
        self.assertIn("Graph gate: BLOCKED", result.stderr)
        self.assertIn("SOURCE_DRIFT", result.stderr)
        self.assertFalse((self.root / "graph.md").exists())

    def test_acceptance_missing_from_all_tasks_blocks(self) -> None:
        self.write_tasks([self.task()])
        file = self.tasks_dir / "generated/task_result.json"
        data = json.loads(file.read_text())
        data["tasks"][0]["acceptance_ids"] = []
        file.write_text(json.dumps(data))
        result = self.run_cli()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("acceptance", result.stdout.lower() + result.stderr.lower())

    def test_acceptance_source_lock_cannot_omit_plan_criterion(self) -> None:
        self.write_tasks([self.task()])
        source = json.loads(self.source_lock.read_text())
        source["acceptance_ids"] = ["AC-99"]
        self.source_lock.write_text(json.dumps(source))
        _, messages = load_source_lock(str(self.source_lock))
        self.assertTrue(any("differs from plan" in message for message in messages))

    def test_escaped_pipes_survive_plan_criteria_handoff(self) -> None:
        self.write_tasks([self.task()])
        source = json.loads(self.source_lock.read_text())
        plan_path = Path(source["plan_path"])
        plan = plan_path.read_text(encoding="utf-8").replace(
            "Visible outcome AC-01", r"Button A\|B"
        )
        plan = plan.replace("Verify the outcome", r"Check type A\|B")
        plan_path.write_text(plan, encoding="utf-8")
        source["plan_content_hash"] = "sha256:" + hashlib.sha256(plan_path.read_bytes()).hexdigest()
        source["plan_hash"] = "sha256:" + hashlib.sha256(plan.rstrip().encode()).hexdigest()
        self.source_lock.write_text(json.dumps(source))
        _, messages = load_source_lock(str(self.source_lock))
        self.assertEqual([], messages)
        self.assertEqual(
            [
                {
                    "id": "AC-01",
                    "applies_to": "global",
                    "requirement": r"Button A\|B",
                    "verification": r"Check type A\|B",
                }
            ],
            plan_criteria(plan_path.read_text(encoding="utf-8")),
        )

    def test_acceptance_visible_handoff_cannot_drop_id(self) -> None:
        self.write_tasks([self.task()])
        file = next((self.tasks_dir / "generated").glob("*.md"))
        file.write_text(
            file.read_text().replace(
                "**Acceptance criteria:** AC-01", "**Acceptance criteria:** AC-99"
            )
        )
        result = self.run_cli()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("AC-*", result.stdout + result.stderr)

    def test_incomplete_task_is_rejected_without_graph(self) -> None:
        task: dict[str, Any] = {"id": "cart-ui-01", "title": "UI"}
        self.write_tasks([task])
        result = self.run_cli()
        self.assertEqual(1, result.returncode)
        self.assertFalse((self.root / "graph.md").exists())
        violations = json.loads((self.root / "violations.json").read_text(encoding="utf-8"))
        self.assertTrue(any("Field required" in message for message in violations["violations"]))

    def test_graph_json_reports_files_and_gate_diagnostics(self) -> None:
        self.write_tasks([self.task()])
        success = self.run_cli("--json")
        self.assertEqual(0, success.returncode, success.stderr)
        value = json.loads(success.stdout)
        self.assertEqual("PASS", value["status"])
        self.assertEqual(1, value["task_count"])
        self.assertTrue(Path(value["graph"]).is_file())

        self.write_tasks([{"id": "cart-ui-01", "title": "UI"}])
        failure = self.run_cli("--json")
        self.assertEqual(1, failure.returncode, failure.stderr)
        value = json.loads(failure.stdout)
        self.assertEqual("FAIL", value["status"])
        self.assertIsNone(value["graph"])
        diagnostics = json.loads((self.root / "violations.json").read_text(encoding="utf-8"))
        self.assertEqual(diagnostics, value["diagnostics"])
        self.assertFalse((self.root / "graph.md").exists())

    def test_unknown_fields_are_rejected_without_graph(self) -> None:
        for location in ("envelope", "task"):
            with self.subTest(location=location):
                task = self.task()
                if location == "task":
                    task["unexpected"] = 2
                self.write_tasks([task])
                payload_path = self.tasks_dir / "generated/task_result.json"
                payload = json.loads(payload_path.read_text())
                if location == "envelope":
                    payload["unexpected"] = 2
                    payload_path.write_text(json.dumps(payload))
                result = self.run_cli()
                self.assertEqual(1, result.returncode)
                violations = json.loads((self.root / "violations.json").read_text())
                self.assertTrue(
                    any(
                        "Extra inputs are not permitted" in item
                        for item in violations["violations"]
                    )
                )
                self.assertFalse((self.root / "graph.md").exists())

    def test_empty_envelope_is_rejected_without_graph(self) -> None:
        self.write_payload({"tasks": []})
        result = self.run_cli()
        self.assertEqual(1, result.returncode)
        self.assertFalse((self.root / "graph.md").exists())
        violations = json.loads((self.root / "violations.json").read_text(encoding="utf-8"))
        self.assertTrue(any("must not be empty" in message for message in violations["violations"]))

    def test_rejects_non_object_task_entry_without_graph(self) -> None:
        self.write_payload({"tasks": ["not-an-object"]})

        result = self.run_cli()

        self.assertEqual(1, result.returncode)
        self.assertFalse((self.root / "graph.md").exists())
        violations = json.loads((self.root / "violations.json").read_text(encoding="utf-8"))
        self.assertTrue(any("object" in message for message in violations["violations"]))

    def test_unrecognized_old_payload_is_hard_rejected_without_graph(self) -> None:
        self.write_payload(
            {
                "primary_scope": "cart",
                "layer": "ui",
                "requires": [],
                "estimate_hours": 4,
            }
        )

        result = self.run_cli()

        self.assertEqual(1, result.returncode)
        self.assertFalse((self.root / "graph.md").exists())
        violations = json.loads((self.root / "violations.json").read_text(encoding="utf-8"))
        self.assertTrue(any("field tasks" in message for message in violations["violations"]))

    def test_missing_required_field_is_reported_with_cycle(self) -> None:
        task = self.task("orders-loop-01", depends_on=["orders-loop-01"])
        task.pop("outcome")
        self.write_tasks([task])
        result = self.run_cli()
        self.assertEqual(1, result.returncode)
        violations = json.loads((self.root / "violations.json").read_text(encoding="utf-8"))
        self.assertTrue(violations["cycles"])
        self.assertTrue(any("outcome" in message for message in violations["violations"]))

    def test_cli_hard_fails_malformed_scope_without_graph(self) -> None:
        self.write_tasks([self.task(scope=[])])

        result = self.run_cli()

        self.assertEqual(1, result.returncode)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse((self.root / "graph.md").exists())
        violations = json.loads((self.root / "violations.json").read_text(encoding="utf-8"))
        self.assertTrue(any("scope" in message for message in violations["violations"]))

    def test_cli_hard_fails_truthy_non_string_filename_without_graph(self) -> None:
        self.write_tasks([self.task(filename=1)])

        result = self.run_cli()

        self.assertEqual(1, result.returncode)
        self.assertNotIn("No tasks found", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse((self.root / "graph.md").exists())
        violations = json.loads((self.root / "violations.json").read_text(encoding="utf-8"))
        self.assertTrue(any("filename" in message for message in violations["violations"]))

    def test_cli_hard_fails_task_without_id(self) -> None:
        task = self.task()
        task.pop("id")
        self.write_tasks([task])

        result = self.run_cli()

        self.assertEqual(1, result.returncode)
        self.assertNotIn("No tasks found", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        violations = json.loads((self.root / "violations.json").read_text(encoding="utf-8"))
        self.assertTrue(
            any(
                "id" in message and "Field required" in message
                for message in violations["violations"]
            )
        )

    def test_project_prose_may_use_other_languages(self) -> None:
        # Factory headings are English; task titles and content remain project-owned.
        self.write_tasks([self.task(title="Список заказов", outcome="Пользователь видит заказы")])
        result = self.run_cli()
        self.assertEqual(0, result.returncode, result.stderr)
        rendered = (self.root / "graph.md").read_text(encoding="utf-8")
        self.assertIn("Список заказов", rendered)

    def test_cli_valid_envelope_passes_and_writes_graph(self) -> None:
        self.write_tasks([self.task()])

        result = self.run_cli()

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("Graph gate: PASS", result.stderr)
        self.assertTrue((self.root / "graph.md").is_file())
        self.assertFalse((self.root / "violations.json").exists())

    def test_cli_renders_dependency_graph_after_validation(self) -> None:
        self.write_tasks([self.task()])
        result = self.run_cli("--view", "pydantic", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        output = Path(json.loads(result.stdout)["graph"])
        self.assertIn("stateDiagram-v2", output.read_text(encoding="utf-8"))

    def test_cli_empty_staging_is_hard_failure(self) -> None:
        result = self.run_cli()

        self.assertEqual(1, result.returncode)
        self.assertIn("task_result.json", result.stderr)
        self.assertFalse((self.root / "graph.md").exists())

    def test_cli_missing_dependency_is_hard_failure(self) -> None:
        self.write_tasks([self.task(depends_on=["orders-missing-99"])])

        result = self.run_cli()

        self.assertEqual(1, result.returncode)
        self.assertIn("missing task", result.stderr)
        self.assertFalse((self.root / "graph.md").exists())

    def test_cli_invalid_contract_type_and_layer_are_hard_failure(self) -> None:
        self.write_tasks(
            [
                self.task(
                    contract_type="graphql",
                    affected_layers=["domain", "widgets"],
                )
            ]
        )

        result = self.run_cli()

        self.assertEqual(1, result.returncode)
        self.assertIn("contract_type", result.stderr)
        self.assertFalse((self.root / "graph.md").exists())

    def test_anistar_project_gate_rejects_unknown_layer(self) -> None:
        self.write_tasks([self.task(affected_layers=["widgets"])])
        result = self.run_cli()
        self.assertEqual(1, result.returncode)
        self.assertIn("anistar-task-metadata", result.stderr)
        self.assertFalse((self.root / "graph.md").exists())

    def test_anistar_project_gate_rejects_oversized_task(self) -> None:
        task = self.task()
        task["estimate"]["max_hours"] = 17
        self.write_tasks([task])
        result = self.run_cli()
        self.assertEqual(1, result.returncode)
        self.assertIn("anistar-task-metadata", result.stderr)

    def test_common_validator_does_not_require_project_layers(self) -> None:
        task = self.task(affected_layers=["custom-layer"])
        tasks = self.write_tasks([task])
        self.assertEqual([], validate_dependencies(tasks))

    def test_cli_duplicate_task_id_is_hard_failure(self) -> None:
        self.write_tasks([self.task(), self.task()])

        result = self.run_cli()

        self.assertEqual(1, result.returncode)
        self.assertIn("ID is duplicated", result.stderr)
        self.assertFalse((self.root / "graph.md").exists())

    def test_cli_duplicate_filename_is_hard_failure(self) -> None:
        shared_filename = "01-orders-shared.md"
        self.write_tasks(
            [
                self.task("orders-first-01", filename=shared_filename),
                self.task("orders-second-02", filename=shared_filename),
            ]
        )

        result = self.run_cli()

        self.assertEqual(1, result.returncode)
        self.assertIn("the same filename", result.stderr)
        self.assertFalse((self.root / "graph.md").exists())

    def test_cli_missing_markdown_is_hard_failure(self) -> None:
        task = self.task()
        self.write_tasks([task])
        (self.tasks_dir / "generated" / task["filename"]).unlink()

        result = self.run_cli()

        self.assertEqual(1, result.returncode)
        self.assertIn("Markdown-file", result.stderr)
        self.assertFalse((self.root / "graph.md").exists())

    def test_cli_visible_markdown_identity_mismatch_is_hard_failure(self) -> None:
        task = self.task()
        self.write_tasks([task])
        markdown_path = self.tasks_dir / "generated" / task["filename"]
        content = markdown_path.read_text(encoding="utf-8")
        markdown_path.write_text(
            content.replace(task["id"], "orders-wrong-99", 1),
            encoding="utf-8",
        )

        result = self.run_cli()

        self.assertEqual(1, result.returncode)
        self.assertIn("visible ID", result.stderr)
        self.assertFalse((self.root / "graph.md").exists())

    def test_cli_source_tuple_mismatch_is_hard_failure(self) -> None:
        self.write_tasks([self.task()])
        source = json.loads(self.source_lock.read_text(encoding="utf-8"))
        source["plan_revision"] += 1
        self.source_lock.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")

        result = self.run_cli()

        self.assertEqual(1, result.returncode)
        self.assertIn("source_plan does not match", result.stderr)

    def test_cli_capability_coverage_mismatch_is_hard_failure(self) -> None:
        self.write_tasks([self.task()])
        source = json.loads(self.source_lock.read_text(encoding="utf-8"))
        source["capability_ids"].append("CAP-99")
        self.source_lock.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")

        result = self.run_cli()

        self.assertEqual(1, result.returncode)
        self.assertIn("Capability coverage", result.stderr)

    def estimate_samples(self, largest_hours: int) -> list[dict[str, Any]]:
        return [
            self.task(
                f"orders-size-{sample:02d}",
                scope=f"size_{sample}",
                affected_layers=["domain"],
                estimate={"min_hours": hours, "max_hours": hours, "confidence": "high"},
            )
            for sample, hours in ((8, 8), (12, 12), (16, 16), (17, largest_hours))
        ]

    def test_core_estimates_have_no_project_hour_ceiling(self) -> None:
        self.write_tasks(self.estimate_samples(17))

        result = self.run_cli("--json")

        self.assertEqual(1, result.returncode, result.stderr)
        self.assertFalse((self.root / "graph.md").exists())
        report = json.loads(result.stdout)
        self.assertEqual("FAIL", report["status"])
        self.assertEqual(
            [
                (
                    "anistar-decomposition-ready",
                    "anistar-task-metadata",
                    "FAIL",
                    "orders-size-17: estimate_max_hours: Input should be less than or equal to 16",
                )
            ],
            [
                (gate["gate_id"], check["id"], check["status"], check["message"])
                for gate in report["project_gates"]
                for check in gate["checks"]
                if check["status"] != "PASS"
            ],
        )

    def test_project_gate_accepts_estimate_at_inclusive_hour_limit(self) -> None:
        self.write_tasks(self.estimate_samples(16))

        result = self.run_cli("--json")

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue((self.root / "graph.md").is_file())
        report = json.loads(result.stdout)
        self.assertEqual("PASS", report["status"])
        self.assertIn(
            ("anistar-decomposition-ready", "anistar-task-metadata", "PASS"),
            [
                (gate["gate_id"], check["id"], check["status"])
                for gate in report["project_gates"]
                for check in gate["checks"]
            ],
        )

    def test_data_layer_does_not_imply_backend_api_grounding(self) -> None:
        task = self.task(affected_layers=["data", "presentation"], contract_type="storage")
        tasks = self.write_tasks([task])

        self.assertEqual([], validate_dependencies(tasks))
        result = self.run_cli("--json")
        self.assertEqual(0, result.returncode, result.stderr)
        gates = json.loads(result.stdout)["project_gates"]
        checks = [check for gate in gates for check in gate["checks"]]
        self.assertTrue(
            any(
                check["id"] == "anistar-task-metadata" and check["status"] == "PASS"
                for check in checks
            )
        )
        self.assertTrue((self.root / "graph.md").is_file())

    def test_deferred_cycle_is_hard_blocked(self) -> None:
        first = self.task("orders-first-01")
        second = self.task("orders-second-02")
        first["deferred"] = [
            {
                "behavior": "second_behavior",
                "completed_by": second["id"],
                "temporary_behavior": "generic_error",
            }
        ]
        second["deferred"] = [
            {
                "behavior": "first_behavior",
                "completed_by": first["id"],
                "temporary_behavior": "generic_error",
            }
        ]
        self.write_tasks([first, second])
        tasks = load_tasks(str(self.tasks_dir))["tasks"]

        self.assertTrue(check_deferred_cycles(tasks))

        result = self.run_cli()

        self.assertEqual(1, result.returncode)
        self.assertIn("deferred behavior cycle", result.stderr.lower())

    def test_local_blocker_mixed_cycle_is_hard_blocked_with_russian_diagnostic(self) -> None:
        first = self.task(
            "orders-first-01",
            blocked_by=["orders-second-02"],
        )
        second = self.task(
            "orders-second-02",
            depends_on=[first["id"]],
        )
        self.write_tasks([first, second])
        tasks = load_tasks(str(self.tasks_dir))["tasks"]

        self.assertTrue(check_mixed_relation_cycles(tasks))

        result = subprocess.run(
            [
                *CLI,
                "decompose",
                "graph",
                "--config",
                str(FIXTURE_ROOT / "factory.yaml"),
                "--staging-dir",
                str(self.tasks_dir),
                "--output",
                str(self.root / "graph.md"),
                "--source-lock",
                str(self.source_lock),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(1, result.returncode)
        self.assertIn("mixed cycle", result.stderr.lower())

    def test_mixed_cycle_cli_diagnostic_is_russian(self) -> None:
        first = self.task("orders-first-01", depends_on=["orders-second-02"])
        second = self.task("orders-second-02", parent_task="orders-first-01")
        self.write_tasks([first, second])
        output = self.root / "graph.md"

        result = subprocess.run(
            [
                *CLI,
                "decompose",
                "graph",
                "--config",
                str(FIXTURE_ROOT / "factory.yaml"),
                "--staging-dir",
                str(self.tasks_dir),
                "--output",
                str(output),
                "--source-lock",
                str(self.source_lock),
            ],
            check=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(1, result.returncode)
        self.assertIn("mixed cycle", result.stderr.lower())

    def test_parent_task_cycle_cli_diagnostic_is_russian(self) -> None:
        first = self.task("orders-first-01", parent_task="orders-second-02")
        second = self.task("orders-second-02", parent_task="orders-first-01")
        self.write_tasks([first, second])
        output = self.root / "graph.md"

        result = subprocess.run(
            [
                *CLI,
                "decompose",
                "graph",
                "--config",
                str(FIXTURE_ROOT / "factory.yaml"),
                "--staging-dir",
                str(self.tasks_dir),
                "--output",
                str(output),
                "--source-lock",
                str(self.source_lock),
            ],
            check=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(1, result.returncode)
        self.assertIn("branch stack cycle", result.stderr.lower())

    def test_cycle_cli_diagnostic_is_russian(self) -> None:
        first = self.task("orders-first-01", depends_on=["orders-second-02"])
        second = self.task("orders-second-02", depends_on=["orders-first-01"])
        self.write_tasks([first, second])
        output = self.root / "graph.md"

        result = subprocess.run(
            [
                *CLI,
                "decompose",
                "graph",
                "--config",
                str(FIXTURE_ROOT / "factory.yaml"),
                "--staging-dir",
                str(self.tasks_dir),
                "--output",
                str(output),
                "--source-lock",
                str(self.source_lock),
            ],
            check=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(1, result.returncode)
        self.assertIn("dependency cycle", result.stderr.lower())


if __name__ == "__main__":
    unittest.main()
