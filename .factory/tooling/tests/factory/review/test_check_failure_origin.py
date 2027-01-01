"""Compare native Review failures against an isolated read-only Git baseline."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import chdir, nullcontext
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from factory.project.project import review_snapshot
from factory.review import check_failure_origin, command_execution, local_snapshot
from factory.review.path_policy import PathPolicy, Patterns
from factory.review.protocol.plan import prepare
from factory.review.protocol.shapes import CommandResult
from factory.review.run_tool_checks import run_command
from factory.runtime.command_worker import project_check_resource
from factory.runtime.workflow_core import read_json
from tests.factory.review.cycle_fixture import ReviewCycleFixture

_CHECK = """
from pathlib import Path
import json
import os
import sys

rule, name = sys.argv[1:]
current = Path.cwd()
content = (current / "lib/example.dart").read_text(encoding="utf-8").strip()
if rule == "pwd":
    if content == "before":
        assert Path(os.environ["PWD"]).resolve() == Path(os.environ["OLDPWD"]).resolve() == current
    else:
        assert "PWD" not in os.environ and "OLDPWD" not in os.environ
state = Path(".factory/memory/fixture-state").is_file()
print("fixture check: " + json.dumps([name, content, state]), flush=True)
if name == "unit":
    if rule == "private":
        assert Path("AGENTS.md").is_file()
        Path("build/result").write_text(content, encoding="utf-8")
    scenario = "another operation" if rule == "selection-change" and content == "before" else "return history"
    print("FACTORY_TEST_SELECTION " + json.dumps(
        {"mode":"full","selected":1,"completed":1,"tests":[scenario]}
    ))
    if content != "before" or rule == "both-red":
        raise SystemExit(7)
"""


class FailureFixture:
    def __init__(self, folder: Path, rule: str = "normal") -> None:
        self.root = folder / "project"
        self.observed_runs: list[list[Any]] = []
        profile = self.root / ".factory/project/project.yaml"
        profile.parent.mkdir(parents=True)
        memory = self.root / ".factory/memory/fixture-state"
        memory.parent.mkdir(parents=True)
        memory.write_text(
            "Factory state never belongs in the baseline checkout.\n", encoding="utf-8"
        )
        (self.root / "AGENTS.md").write_text("Accepted fixture policy.\n", encoding="utf-8")
        inputs = [ReviewCycleFixture.edited_path]
        if rule == "missing-input":
            inputs.append("local-setup.cfg")
        profile.write_text(
            yaml.safe_dump(
                {
                    "id": "failure-fixture",
                    "gates": [
                        {
                            "id": "required-fixture",
                            "at": ["implement.verify"],
                            "checks": [
                                {
                                    "id": "check",
                                    "kind": "static",
                                    "method": "Mandatory fixture aggregate",
                                    "level": "final",
                                    "execution": {
                                        "argv": [],
                                        "cwd": ".",
                                        "timeout_seconds": 10,
                                        "stages": ["prepare", "unit", "finalize"],
                                    },
                                },
                                *[
                                    {
                                        "id": name,
                                        "kind": "tests" if name == "unit" else "static",
                                        "method": name,
                                        "level": "final",
                                        "execution": {
                                            "argv": [
                                                sys.executable,
                                                "-c",
                                                _CHECK,
                                                rule,
                                                name,
                                            ],
                                            "cwd": ".",
                                            "timeout_seconds": 10,
                                            "inputs": inputs if name == "unit" else [],
                                            **(
                                                {"sandbox": {"writable": ["build"]}}
                                                if rule == "private" and name == "unit"
                                                else {}
                                            ),
                                        },
                                    }
                                    for name in ("prepare", "unit", "finalize")
                                ],
                            ],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.fixture = ReviewCycleFixture(
            self.root,
            baseline_paths=[
                "AGENTS.md",
                profile.relative_to(self.root).as_posix(),
                memory.relative_to(self.root).as_posix(),
            ],
        )
        if rule == "missing-input":
            (self.root / "local-setup.cfg").write_text(
                "candidate-only fixture input\n", encoding="utf-8"
            )
        self.base_sha = self.fixture.base_sha
        if rule in {"clean-start", "local-start"}:
            self.fixture._git("restore", "--", self.fixture.edited_path, self.fixture.deleted_path)
            (self.root / self.fixture.added_path).unlink()
            if rule == "local-start":
                (self.root / self.fixture.edited_path).write_bytes(b"already failing\n")
            start = self.fixture.improvement_start(self.fixture.scope)
            self.fixture.write_candidate()
            self.local = local_snapshot.capture_filtered(
                self.root,
                head=self.base_sha,
                base=self.base_sha,
                scope=self.fixture.scope,
                policy=PathPolicy(Patterns(), Patterns()),
                improvement_start=start,
            )
        else:
            self.local = local_snapshot.capture(
                self.root, base=self.base_sha, scope=self.fixture.scope
            )
        self.manifest = prepare(
            {
                "review_id": "check-origin-fixture",
                "mode": "local",
                "target": "Reproduce the required test on the accepted baseline",
                "candidate_checkout": str(self.root),
                "base_sha": self.base_sha,
                "head_sha": self.local["head_sha"],
                "snapshot_id": self.local["id"],
                "local_snapshot": self.local,
                **({"selection": self.local["selection"]} if "selection" in self.local else {}),
                "scope_files": sorted(self.local["files"]),
                "diff_sha256": self.local["diff_sha256"],
                "project_policy": review_snapshot(self.root, self.base_sha),
                "context": {
                    "sources": [],
                    "requirements": [],
                    "limitations": ["Fixture"],
                    "pr": None,
                },
                "command_selection_reason": "Run all mandatory project gates.",
            }
        )

    def fail(self) -> dict[str, Any]:
        with (
            chdir(self.root),
            command_execution.project_checks(
                self.root, self.manifest, "check", "candidate"
            ) as marker,
        ):
            return command_execution.run_check(
                self.root,
                self.manifest,
                "check",
                "candidate",
                marker=marker,
                revision=self.base_sha,
            )

    def runs(self) -> list[list[Any]]:
        return self.observed_runs


class FailureComparisonTests(unittest.TestCase):
    def case(self, rule: str = "normal") -> FailureFixture:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        fixture = FailureFixture(Path(temporary.name).resolve(), rule)

        def record_stdout(*args: Any, **kwargs: Any) -> CommandResult:
            result = run_command(*args, **kwargs)
            fixture.observed_runs.extend(
                json.loads(line.removeprefix("fixture check: "))
                for line in result["stdout_excerpt"].splitlines()
                if line.startswith("fixture check: ")
            )
            return result

        observer = patch.object(command_execution, "run_command", side_effect=record_stdout)
        observer.start()
        self.addCleanup(observer.stop)
        return fixture

    @pytest.mark.level("integration")
    def test_git_can_only_attribute_failure_for_a_matching_child_start(self) -> None:
        for rule, status, action, expected in (
            ("clean-start", "PASS", "repair_candidate", ["prepare", "unit", "unit"]),
            ("local-start", "UNAVAILABLE", "diagnose_failure", ["prepare", "unit"]),
        ):
            with self.subTest(rule=rule):
                fixture = self.case(rule)
                result = check_failure_origin.compare(
                    fixture.root, fixture.manifest, "check", fixture.fail()
                )
                self.assertEqual(result["baseline_status"], status)
                self.assertEqual(result["next_action"], action)
                self.assertEqual([run[0] for run in fixture.runs()], expected)

    @pytest.mark.level("integration")
    @pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS Seatbelt")
    def test_private_check_uses_exported_baseline_files(self) -> None:
        fixture = self.case("private")
        result = check_failure_origin.compare(
            fixture.root, fixture.manifest, "check", fixture.fail()
        )
        self.assertEqual(result["baseline_status"], "PASS", result)
        self.assertEqual(result["next_action"], "repair_candidate")
        self.assertFalse((fixture.root / "build").exists())

    @pytest.mark.level("integration")
    def test_green_baseline_confirms_candidate_regression_once(self) -> None:
        fixture = self.case()
        git = fixture.fixture.git_read_only() if os.name == "posix" else nullcontext()
        with git:
            with patch.dict(os.environ, {"CODEX_TOOL_CALL_ID": "candidate-call"}):
                candidate = fixture.fail()
            with patch.dict(os.environ, {"CODEX_TOOL_CALL_ID": "comparison-call"}):
                result = check_failure_origin.compare(
                    fixture.root, fixture.manifest, "check", candidate
                )
            with patch.dict(os.environ, {"CODEX_TOOL_CALL_ID": "replay-call"}):
                repeated = check_failure_origin.compare(
                    fixture.root, fixture.manifest, "check", candidate
                )
        self.assertEqual(result, repeated)
        self.assertEqual(result["baseline_status"], "PASS")
        self.assertEqual(result["next_action"], "repair_candidate")
        self.assertEqual(result["snapshot_id"], fixture.local["id"])
        self.assertEqual(result["baseline_sha"], fixture.base_sha)
        self.assertEqual(result["candidate_stage_id"], candidate["stages"][1]["execution_id"])
        self.assertEqual(result["candidate_selection"], result["baseline_selection"])
        self.assertEqual(result["stage"], "unit")
        self.assertEqual(result["candidate_exit_code"], 7)
        self.assertEqual(result["baseline_exit_code"], 0)
        self.assertEqual(
            fixture.runs(),
            [
                ["prepare", "Approved label", True],
                ["unit", "Approved label", True],
                ["unit", "before", False],
            ],
        )
        self.assertEqual(fixture.fixture.head_sha(), fixture.base_sha)
        self.assertTrue(local_snapshot.matches_checkout(fixture.local, fixture.root))

    @pytest.mark.level("integration")
    def test_red_baseline_and_incomparable_green_stay_in_diagnosis(self) -> None:
        for case, status in (("both-red", "FAIL"), ("selection-change", "PASS")):
            with self.subTest(case=case):
                fixture = self.case(case)
                candidate = fixture.fail()
                result = check_failure_origin.compare(
                    fixture.root, fixture.manifest, "check", candidate
                )
                self.assertEqual(result["baseline_status"], status)
                self.assertEqual(result["next_action"], "diagnose_failure")
                self.assertEqual([run[0] for run in fixture.runs()], ["prepare", "unit", "unit"])

    @pytest.mark.level("integration")
    def test_missing_accepted_declared_input_fails_closed(self) -> None:
        fixture = self.case("missing-input")
        candidate = fixture.fail()
        result = check_failure_origin.compare(fixture.root, fixture.manifest, "check", candidate)
        self.assertEqual(result["baseline_status"], "UNAVAILABLE")
        self.assertEqual(result["next_action"], "diagnose_failure")
        self.assertIsNone(result["baseline_stage_id"])
        self.assertEqual([run[0] for run in fixture.runs()], ["prepare", "unit"])

    @pytest.mark.level("integration")
    def test_stale_snapshot_and_different_command_are_rejected(self) -> None:
        fixture = self.case()
        candidate = fixture.fail()
        substituted = deepcopy(candidate)
        substituted["commands"][1]["argv"] = [sys.executable, "-c", "pass"]
        with self.assertRaisesRegex(ValueError, "differs from the pinned command plan"):
            check_failure_origin.compare(fixture.root, fixture.manifest, "check", substituted)
        with self.assertRaisesRegex(ValueError, "mandatory command"):
            check_failure_origin.compare(fixture.root, fixture.manifest, "unit", candidate)
        fixture.fixture.change_bytes()
        with self.assertRaisesRegex(ValueError, "candidate drifted"):
            check_failure_origin.compare(fixture.root, fixture.manifest, "check", candidate)
        self.assertEqual([run[0] for run in fixture.runs()], ["prepare", "unit"])

    @pytest.mark.level("integration")
    def test_competing_resource_does_not_consume_baseline_attempt(self) -> None:
        fixture = self.case()
        candidate = fixture.fail()
        with project_check_resource(fixture.root, "concurrent-check"):
            blocked = check_failure_origin.compare(
                fixture.root, fixture.manifest, "check", candidate
            )
        self.assertEqual("BLOCKED", blocked["baseline_status"])
        self.assertFalse(blocked["settled"])
        self.assertEqual([run[0] for run in fixture.runs()], ["prepare", "unit"])
        recovered = check_failure_origin.compare(fixture.root, fixture.manifest, "check", candidate)
        self.assertTrue(recovered["settled"])
        self.assertEqual(blocked["baseline_attempt_id"], recovered["baseline_attempt_id"])
        self.assertEqual("repair_candidate", recovered["next_action"])
        self.assertEqual([run[0] for run in fixture.runs()], ["prepare", "unit", "unit"])

    @pytest.mark.level("integration")
    def test_checkout_bound_working_environment_is_relocated(self) -> None:
        fixture = self.case("pwd")
        with patch.dict(os.environ, {"PWD": str(fixture.root), "OLDPWD": str(fixture.root)}):
            candidate = fixture.fail()
            result = check_failure_origin.compare(
                fixture.root, fixture.manifest, "check", candidate
            )
        self.assertEqual("repair_candidate", result["next_action"])
        self.assertEqual(fixture.runs()[-1], ["unit", "before", False])

    @pytest.mark.level("integration")
    def test_baseline_prelaunch_failure_releases_resource(self) -> None:
        fixture = self.case()
        candidate = fixture.fail()
        with patch(
            "factory.review.check_failure_origin.command_execution._physical_stage",
            side_effect=command_execution.PreparationFailed("interpreter missing"),
        ):
            result = check_failure_origin.compare(
                fixture.root, fixture.manifest, "check", candidate
            )
        self.assertEqual(result["baseline_status"], "BLOCKED")
        self.assertIn("interpreter missing", result["reason"])
        self.assertEqual(
            result, check_failure_origin.compare(fixture.root, fixture.manifest, "check", candidate)
        )
        with project_check_resource(fixture.root, "next-project-check"):
            pass

    @pytest.mark.level("integration")
    def test_lost_baseline_result_does_not_launch_another_physical_attempt(self) -> None:
        fixture = self.case()
        candidate = fixture.fail()
        with (
            patch(
                "factory.review.check_failure_origin._observed",
                side_effect=RuntimeError("lost reply"),
            ),
            self.assertRaisesRegex(RuntimeError, "lost reply"),
        ):
            check_failure_origin.compare(fixture.root, fixture.manifest, "check", candidate)
        result = check_failure_origin.compare(
            fixture.root, fixture.manifest, "check", candidate, stopped="Observed stopped process"
        )
        self.assertEqual(result["baseline_status"], "BLOCKED")
        self.assertEqual(result["next_action"], "diagnose_failure")
        self.assertEqual([run[0] for run in fixture.runs()], ["prepare", "unit", "unit"])

    @pytest.mark.level("integration")
    def test_missing_scratch_requires_confirmed_stop_before_releasing_resource(self) -> None:
        fixture = self.case()
        candidate = fixture.fail()
        with (
            patch(
                "factory.review.check_failure_origin._observed",
                side_effect=RuntimeError("lost reply"),
            ),
            self.assertRaisesRegex(RuntimeError, "lost reply"),
        ):
            check_failure_origin.compare(fixture.root, fixture.manifest, "check", candidate)
        folder = command_execution._directory(
            fixture.root, fixture.manifest, candidate["attempt_id"]
        )
        journal = folder / "baseline-comparison.json"
        shutil.rmtree(Path(read_json(journal)["scratch"]))
        pending = check_failure_origin.compare(fixture.root, fixture.manifest, "check", candidate)
        self.assertFalse(pending["settled"])
        with self.assertRaisesRegex(ValueError, "unresolved owner"):
            with project_check_resource(fixture.root, "next-project-check"):
                self.fail("An unknown baseline still owns the resource")
        result = check_failure_origin.compare(
            fixture.root,
            fixture.manifest,
            "check",
            candidate,
            stopped="Observed original process stopped",
        )
        self.assertTrue(result["settled"])
        self.assertEqual(result["baseline_status"], "BLOCKED")
        self.assertEqual([run[0] for run in fixture.runs()], ["prepare", "unit", "unit"])
