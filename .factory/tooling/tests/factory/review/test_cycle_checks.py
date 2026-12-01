"""Native command receipts for a pinned final Review and its shared resource."""

import base64
import json
import subprocess
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import chdir, contextmanager, suppress
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal
from unittest.mock import patch

import yaml

from factory.paths import FACTORY_ROOT
from factory.project.profile_io import load_profile, snapshot
from factory.project.project import review_snapshot
from factory.review import command_execution, local_snapshot, review_run, subject
from factory.review.command_plan import (
    command_inputs,
    receipt_errors,
    scenario_is_covered,
    stages_for,
)
from factory.review.protocol.evidence import validate_tool_results
from factory.review.protocol.plan import prepare
from factory.review.protocol.shapes import CommandResult
from factory.review.run_tool_checks import run_command
from factory.runtime.command_worker import project_check_resource
from factory.runtime.final_review import require_manual_plan
from factory.runtime.workflow_core import snapshot as file_snapshot
from tests.factory.review.cycle_fixture import RecordedCheck, ReviewCycleFixture


class CheckFixture:
    def __init__(
        self,
        folder: Path,
        *,
        zero: bool = False,
        scenario: str = "late response",
        overrides: dict[str, list[str]] | None = None,
        timeout: int = 10,
    ) -> None:
        self.root = folder / "project"
        self.commands = RecordedCheck(folder / "logs")
        profile = self.root / ".factory/project/project.yaml"
        profile.parent.mkdir(parents=True)
        profile.write_text(
            yaml.safe_dump(
                {
                    "id": "unit-fixture",
                    "gates": [
                        {
                            "id": "final-fixture",
                            "at": ["implement.verify"],
                            "checks": self._declarations(zero, scenario, overrides or {}, timeout),
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        (self.root / "AGENTS.md").write_text("Fixture project rules.\n", encoding="utf-8")
        self.candidate = ReviewCycleFixture(
            self.root, baseline_paths=[str(profile.relative_to(self.root)), "AGENTS.md"]
        )
        local = local_snapshot.capture(
            self.root, base=self.candidate.base_sha, scope=self.candidate.scope
        )
        self.manifest = prepare(
            {
                "review_id": "final-command-fixture",
                "mode": "local",
                "target": "Run accepted final project gates",
                "base_sha": local["base_sha"],
                "head_sha": local["head_sha"],
                "snapshot_id": local["id"],
                "local_snapshot": local,
                "scope_files": self.candidate.scope,
                "diff_sha256": local["diff_sha256"],
                "project_policy": snapshot(
                    load_profile(profile), source=f"git:{local['base_sha']}"
                ),
                "context": {
                    "sources": [],
                    "requirements": [],
                    "limitations": ["Fixture"],
                    "pr": None,
                },
                "command_selection_reason": "Final project gates for edited Dart code.",
            }
        )

    def _declarations(
        self,
        zero: bool,
        scenario: str,
        overrides: dict[str, list[str]],
        timeout: int,
    ) -> list[dict[str, Any]]:
        def spec(
            key: str, kind: str, *, stages: list[str] | None = None, after: list[str] | None = None
        ) -> dict[str, Any]:
            argv = [] if stages else self.commands.argv(key)
            if key in overrides:
                argv = overrides[key]
            elif kind == "tests":
                selected = int(not zero or key != "unit")
                result = {"mode": "full", "selected": selected, "completed": selected}
                if selected:
                    result.update(
                        files=[self.candidate_path],
                        tests=[scenario if key == "unit" else "loaded screen"],
                    )
                argv[3] += f"\nprint('FACTORY_TEST_SELECTION ' + {json.dumps(result)!r})"
            return {
                "id": key,
                "kind": kind,
                "method": key,
                "level": "final",
                "after": after or [],
                "execution": {
                    "argv": argv,
                    "cwd": ".",
                    "timeout_seconds": timeout,
                    **({"stages": stages} if stages else {}),
                },
            }

        return [
            spec("check", "static", stages=["format", "unit"]),
            spec("format", "static"),
            spec("unit", "tests", after=["format"]),
            spec("e2e", "tests", after=["unit"]),
            spec("build", "build", after=["e2e"]),
        ]

    def use_mode(self, mode: Literal["branch", "pr", "feature"]) -> None:
        raw = dict(self.manifest)
        local = raw.pop("local_snapshot")
        raw.update(mode=mode, candidate_checkout=str(self.root.resolve()))
        if mode == "feature":
            raw.update(base_sha=None, diff_sha256=None, scope_files=[self.candidate_path])
            raw["source_sha256"] = file_snapshot(self.root, raw["scope_files"])
        else:
            patch_file = self.root.parent / "candidate.diff"
            patch_file.write_bytes(base64.b64decode(local["diff_base64"]))
            raw["diff_file"] = str(patch_file)
            subprocess.run(["git", "add", "-A"], cwd=self.root, capture_output=True, check=True)
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    "-c",
                    "core.hooksPath=.git/unused-hooks",
                    "commit",
                    "-qm",
                    "Branch and PR candidate",
                ],
                cwd=self.root,
                capture_output=True,
                check=True,
            )
            raw["head_sha"] = self.candidate.head_sha()
            if mode == "pr":
                raw["context"] = {
                    **raw["context"],
                    "pr": {
                        "url": "https://example.invalid/fixture/pull/1",
                        "title": "Review candidate",
                        "body": "Fixture",
                        "head_sha": raw["head_sha"],
                        "captured_at": "fixture",
                    },
                }
        raw.pop("snapshot_id")
        self.manifest = prepare(raw)

    @property
    def candidate_path(self) -> str:
        return ReviewCycleFixture.edited_path

    def run(self, key: str, request: str, *, prior: dict[str, Any] | None = None) -> dict[str, Any]:
        with command_execution.project_checks(self.root, self.manifest, key, request) as marker:
            return command_execution.run_check(
                self.root, self.manifest, key, request, marker=marker, prior=prior
            )


@contextmanager
def fixture(**options: Any) -> Iterator[CheckFixture]:
    with tempfile.TemporaryDirectory() as temporary:
        yield CheckFixture(Path(temporary), **options)


class ReviewCheckTests(unittest.TestCase):
    def test_feature_cannot_replace_the_project_profile_with_an_untracked_profile(self) -> None:
        with fixture() as f, chdir(f.root):
            f.use_mode("feature")
            other = f.root.parent / "unrelated.yaml"
            other.write_text("id: unrelated\n", encoding="utf-8")
            supplied = snapshot(load_profile(other), source=f"git:{f.candidate.base_sha}")
            raw = {**f.manifest, "project_policy": supplied}
            with self.assertRaisesRegex(ValueError, "Feature review policy differs"):
                subject.capture(raw, FACTORY_ROOT)

    def test_feature_failure_sets_a_terminal_diagnostic_limit(self) -> None:
        with fixture() as f, chdir(f.root):
            f.use_mode("feature")
            raw = dict(f.manifest)
            raw["project_policy"] = review_snapshot(f.root, f.candidate.base_sha)
            run_id = review_run.initialize_request(raw, "failed-feature")["run_id"]
            f.commands.fail_next("format")
            failed = review_run.check(run_id, "check", "feature-failure")
            self.assertEqual(failed["status"], "FAIL")
            recorded = review_run.diagnose_check(review_run.record(run_id), "check", None)
            self.assertTrue(recorded["settled"])
            self.assertEqual(recorded["next_action"], "diagnose_failure")
            self.assertEqual(
                recorded, review_run.diagnose_check(review_run.record(run_id), "check", None)
            )
            self.assertEqual(f.commands.runs(), ["format"])

    def test_child_inputs_are_pinned_and_manual_review_cannot_omit_them(self) -> None:
        with fixture() as f, chdir(f.root):
            inputs = "unit-settings.txt"
            (f.root / inputs).write_text("frozen unit settings\n", encoding="utf-8")
            stage = stages_for(f.manifest, "check")[1]
            strengthened = {
                "id": stage["id"],
                "kind": stage["kind"],
                "method": stage["method"],
                "after": stage["after"],
                "execution": {**stage["execution"], "inputs": [inputs]},
            }
            task_check = {
                "id": "required-task",
                "kind": "static",
                "method": "Check requested behavior",
                "execution": {"argv": f.commands.argv("required-task")},
            }
            raw = {
                key: f.manifest[key]
                for key in (
                    "review_id",
                    "mode",
                    "target",
                    "scope_files",
                    "context",
                    "command_selection_reason",
                )
            }
            expected = {**raw, "additional_checks": [strengthened, task_check]}
            for additional in ([strengthened], [task_check]):
                proposed = subject.capture({**raw, "additional_checks": additional}, FACTORY_ROOT)
                with self.assertRaisesRegex(ValueError, "Implement command plan"):
                    require_manual_plan(proposed["manifest"], expected)
            captured = subject.capture(expected, FACTORY_ROOT)
            manifest = captured["manifest"]
            require_manual_plan(manifest, expected)
            self.assertIn(inputs, command_inputs(manifest, "check"))
            self.assertEqual(stages_for(manifest, "check")[1]["after"], ["format"])
            (f.root / inputs).write_text("changed settings\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "review source drift"):
                subject.fresh(captured)

    def test_final_plan_reserves_resource_and_runs_nested_unit_once(self) -> None:
        with fixture() as f:
            self.assertEqual(
                [item["id"] for item in f.manifest["checks"]], ["check", "e2e", "build"]
            )
            self.assertEqual(
                [item["after"] for item in f.manifest["checks"]], [[], ["check"], ["e2e"]]
            )
            with project_check_resource(f.root, "implement-command"):
                with self.assertRaisesRegex(ValueError, "Ledger locked"):
                    f.run("check", "full")
                self.assertEqual(f.commands.runs(), [])
            receipts = [f.run(key, key) for key in ("check", "e2e", "build")]
            self.assertEqual([value["status"] for value in receipts], ["PASS", "PASS", "PASS"])
            self.assertEqual(f.commands.runs(), ["format", "unit", "e2e", "build"])
            check = receipts[0]
            self.assertEqual(check, f.run("check", "check"))
            self.assertEqual(f.commands.runs().count("unit"), 1)
            self.assertEqual([s["id"] for s in check["stages"]], ["format", "unit"])
            self.assertNotEqual(
                check["stages"][0]["execution_id"], check["stages"][1]["execution_id"]
            )
            self.assertEqual(check["stages"][1]["selection"]["selected"], 1)
            self.assertEqual(check["stages"][1]["selection"]["completed"], 1)
            self.assertEqual(
                validate_tool_results(receipts, f.manifest)[1:],
                ({"check": 2, "e2e": 1, "build": 1}, [], []),
            )

    def test_branch_pr_and_feature_use_the_same_audited_plan(self) -> None:
        for mode in ("branch", "pr", "feature"):
            with self.subTest(mode=mode), fixture() as f:
                expected = f.manifest["checks"]
                f.use_mode(mode)
                self.assertEqual(f.manifest["checks"], expected)
                receipt = f.run("check", "full")
                self.assertEqual(receipt["status"], "PASS")
                self.assertEqual(receipt["snapshot_id"], f.manifest["snapshot_id"])
                self.assertEqual(f.commands.runs(), ["format", "unit"])
                self.assertEqual(validate_tool_results([receipt], f.manifest)[1], {"check": 2})
                (f.root / f.candidate_path).write_text("drifted\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "(checkout|feature inputs) drifted"):
                    f.run("e2e", "drift")
                self.assertEqual(f.commands.runs(), ["format", "unit"])

    def test_red_stage_skips_dependents_and_zero_selection_blocks(self) -> None:
        with fixture() as f:
            f.commands.fail_next("format")
            check = f.run("check", "red")
            self.assertEqual(check["status"], "FAIL")
            self.assertEqual([s["status"] for s in check["stages"]], ["FAIL", "NOT_RUN"])
            self.assertEqual(f.commands.runs(), ["format"])
            self.assertEqual(check["stages"][1]["command_index"], None)
        with fixture(zero=True) as f:
            check = f.run("check", "empty")
            self.assertEqual(check["status"], "BLOCKED")
            self.assertEqual(f.commands.runs(), ["format", "unit"])
            zero = check["stages"][1]
            self.assertEqual(zero["selection"]["completed"], 0)
            self.assertEqual(zero["reason"], "Zero executed tests")
            self.assertEqual(check["commands"][1]["exit_code"], 0)
            self.assertIn(
                "tool check: unit: Zero executed tests",
                validate_tool_results([check], f.manifest)[2],
            )

    def test_confirmed_stop_preserves_passed_stage_and_retry_cannot_double_execute(self) -> None:
        with fixture() as f:

            def interrupted(*args: Any, **kwargs: Any) -> CommandResult:
                result = run_command(*args, **kwargs)
                if len(f.commands.runs()) == 2:
                    raise RuntimeError("lost before stage commit")
                return result

            with patch("factory.review.command_execution.run_command", side_effect=interrupted):
                with self.assertRaisesRegex(RuntimeError, "lost before stage commit"):
                    f.run("check", "original")
            self.assertEqual(f.commands.runs(), ["format", "unit"])
            with self.assertRaisesRegex(ValueError, "unresolved owner"):
                with project_check_resource(f.root, "other-command"):
                    self.fail("unexpected reservation")
            self.assertIsNone(command_execution.reconcile(f.root, f.manifest, "check", "original"))
            with self.assertRaisesRegex(ValueError, "unknown outcome"):
                f.run("check", "original")
            stopped = command_execution.reconcile(
                f.root, f.manifest, "check", "original", stopped="Observed the process group exit"
            )
            assert stopped is not None
            self.assertEqual(stopped["status"], "BLOCKED")
            self.assertIsNone(stopped["commands"][1]["exit_code"])
            self.assertIn("FACTORY_TEST_SELECTION", stopped["commands"][1]["stdout_excerpt"])
            self.assertEqual(
                set(stopped["stages"][1]["log_hashes"]), {"stdout_path", "stderr_path"}
            )
            self.assertEqual(stopped, f.run("check", "original"))
            retry = f.run("check", "explicit-retry", prior=stopped)
            self.assertEqual(retry["status"], "PASS")
            self.assertEqual(
                retry["stages"][0]["reused_from"], stopped["stages"][0]["execution_id"]
            )
            self.assertEqual(f.commands.runs(), ["format", "unit", "unit"])
            with suppress(FileNotFoundError):
                Path(retry["commands"][0]["stdout_path"]).unlink()
            with self.assertRaisesRegex(ValueError, "unavailable or invalid"):
                f.run("check", "explicit-retry")

    def test_equal_command_name_covers_only_the_recorded_test_identity(self) -> None:
        with fixture(scenario="ordinary exit") as f:
            observed = f.run("check", "neighbor")
            self.assertFalse(scenario_is_covered(observed, "unit", "late response"))
            self.assertTrue(scenario_is_covered(observed, "unit", "ordinary exit"))
        with fixture() as f:
            observed = f.run("check", "target")
            self.assertTrue(scenario_is_covered(observed, "unit", "late response"))
            summary_only = deepcopy(observed)
            summary_only["stages"][1]["selection"].pop("tests")
            self.assertFalse(scenario_is_covered(summary_only, "unit", "late response"))
            wrong = deepcopy(observed)
            wrong["stages"][1]["selection"]["mode"] = "filtered"
            self.assertIn(
                "unit: Test selection differs from the required mode or completion",
                receipt_errors(f.manifest, wrong),
            )
