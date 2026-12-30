"""Native command receipts for a pinned final Review and its shared resource."""

import base64
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import chdir, contextmanager, suppress
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import patch

import pytest
import yaml

from factory.paths import FACTORY_ROOT, TOOLS
from factory.project.profile_io import load_profile, snapshot
from factory.project.project import review_snapshot
from factory.review import (
    check_failure_origin,
    command_execution,
    local_snapshot,
    review_run,
    subject,
)
from factory.review.check_receipt_contract import CheckSelection
from factory.review.command_plan import (
    command_inputs,
    receipt_errors,
    scenario_is_covered,
    selection_error,
    stages_for,
)
from factory.review.protocol.evidence import validate_tool_results
from factory.review.protocol.plan import prepare
from factory.review.protocol.shapes import CommandResult
from factory.review.run_tool_checks import run_command
from factory.runtime.command_worker import project_check_resource
from factory.runtime.final_review import require_manual_plan
from factory.runtime.workflow_core import snapshot as file_snapshot
from tests.factory.review.cycle_fixture import ReviewCycleFixture


class RecordedCheck:
    """Count real command starts from the host-owned output, rather than a writable counter."""

    def __init__(self, root: Path, directory: Path) -> None:
        self.root = root
        self.directory = directory.resolve()
        self.directory.mkdir(parents=True)

    def argv(self, stage: str) -> list[str]:
        return [
            sys.executable,
            "-B",
            "-c",
            "import sys\nfrom pathlib import Path\n"
            "print('fixture check: ' + sys.argv[1], flush=True)\n"
            "if Path(sys.argv[2]).is_file(): sys.exit(1)",
            stage,
            str(self.directory / stage),
        ]

    def runs(self) -> list[str]:
        paths = sorted(self.root.rglob("stdout.log"), key=lambda path: path.stat().st_mtime_ns)
        return [
            line.removeprefix("fixture check: ")
            for path in paths
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.startswith("fixture check: ")
        ]

    def fail_next(self, stage: str) -> None:
        (self.directory / stage).touch()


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
        self.commands = RecordedCheck(self.root, folder / "flags")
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
    @unittest.skipUnless(shutil.which("make") and os.name == "posix", "requires POSIX Make")
    @pytest.mark.level("integration")
    def test_factory_check_uses_accepted_make_and_replays_with_the_same_environment(self) -> None:
        with fixture() as f, chdir(f.root):
            baseline = f.candidate
            checkout = f.root / "variant"
            tools = checkout / "src/.factory/tooling"
            devtools = checkout / "devtools"
            installed = checkout / "tests"
            live = checkout / "integration_tests"
            for directory in (tools / "factory", devtools, installed, live):
                directory.mkdir(parents=True)
            for name in (
                "pyproject.toml",
                "imports.ini",
                "yamllint.yaml",
                "requirements.txt",
                "requirements-dev.txt",
                "bootstrap.py",
            ):
                (tools / name).write_text(name, encoding="utf-8")
            ocr = checkout / "src/.factory/integrations/ocr/integration.yaml"
            ocr.parent.mkdir(parents=True)
            ocr.write_text("fixture\n", encoding="utf-8")
            payload = tools / "factory/fixture.py"
            payload.write_text("factory value\n", encoding="utf-8")
            sibling = installed / "test_fixture.py"
            sibling.write_text("valid installed test\n", encoding="utf-8")
            live_test = live / "test_probe.py"
            live_test.write_text("valid live test\n", encoding="utf-8")
            python = shlex.quote(sys.executable)
            makefile = checkout / "Makefile"
            (checkout / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
            makefile.write_text(
                f'all:\n\t{python} devtools/run.py "$(SUBJECT)" "$(REPORT_DIR)"\n'
                "stages:\n\t@echo lint testcov test-installed\n",
                encoding="utf-8",
            )
            (devtools / "run.py").write_text(
                f"""import sys
import json
from pathlib import Path

sys.path.insert(0, {str(TOOLS)!r})
from factory.checks.factory_check import identify_subject

source, output = map(Path, sys.argv[1:])
lint_ok = (source / "src/.factory/tooling/factory/fixture.py").read_text() == "factory value\\n"
installed_ok = (source / "tests/test_fixture.py").read_text() == "valid installed test\\n"
stages = []
for name, passed in (("lint", lint_ok), ("testcov", True), ("test-installed", installed_ok)):
    stage = dict(stage=name, status="PASS" if passed else "FAIL", exit_code=int(not passed),
                 commands=[["fixture", name]])
    if name != "lint":
        stage["tests"] = dict(collected=1, executed=1, skipped=0)
    stages.append(stage)
passed = lint_ok and installed_ok
(output / "result.json").write_text(json.dumps(dict(
    source=str(source / "src/.factory"), source_unchanged=True, status="PASS" if passed else "FAIL",
    python=sys.version, executable=sys.executable, stages=stages, **identify_subject(source),
)))
raise SystemExit(not passed)
""",
                encoding="utf-8",
            )
            profile = f.root / ".factory/project/project.yaml"
            profile.write_text(
                """\
id: fixture-delivery
gates:
  - id: delivery
    at: [implement.verify]
    checks:
      - id: delivery
        kind: static
        level: final
        method: Run the full factory check
        execution:
          runner: factory-check
          argv: [make, all]
          cwd: variant
          timeout_seconds: 30
          inputs: [variant/Makefile]
""",
                encoding="utf-8",
            )
            baseline._git("add", "--", "variant", ".factory/project/project.yaml")
            baseline._git(
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                "Accepted Make recipes",
            )
            accepted = baseline.head_sha()
            makefile.write_text("all:\n\t@true\n", encoding="utf-8")
            payload.write_text("candidate regression\n", encoding="utf-8")
            sibling.write_text("candidate installed test regression\n", encoding="utf-8")
            live_test.write_text("changed live test\n", encoding="utf-8")
            paths = sorted(
                [
                    *baseline.scope,
                    *(
                        str(path.relative_to(f.root))
                        for path in (makefile, payload, sibling, live_test)
                    ),
                ]
            )
            local = local_snapshot.capture(f.root, base=accepted, scope=paths)
            f.manifest = prepare(
                {
                    **f.manifest,
                    "base_sha": accepted,
                    "head_sha": accepted,
                    "snapshot_id": local["id"],
                    "local_snapshot": local,
                    "scope_files": paths,
                    "diff_sha256": local["diff_sha256"],
                    "project_policy": review_snapshot(f.root, accepted),
                }
            )
            runtime = checkout / "src/.factory/.venv/bin/python"
            runtime.parent.mkdir(parents=True)
            runtime.symlink_to(sys.executable)
            (runtime.parent.parent / ".factory-ready.json").write_text(
                "fixture ready\n", encoding="utf-8"
            )
            with (
                patch.object(subject, "prepared_python", return_value=runtime),
                patch.dict(
                    os.environ,
                    {"MAKEFLAGS": "--touch", "MAKEFILES": str(makefile), "TARGET": "bad-target"},
                ),
            ):
                with command_execution.project_checks(
                    f.root, f.manifest, "delivery", "original"
                ) as marker:
                    receipt = command_execution.run_check(
                        f.root,
                        f.manifest,
                        "delivery",
                        "original",
                        revision=accepted,
                        marker=marker,
                    )
                self.assertEqual(receipt["status"], "FAIL", receipt)
                stage = receipt["stages"][0]
                self.assertEqual(
                    dict((item["id"], item["status"]) for item in stage["observations"]),
                    {"lint": "FAIL", "testcov": "PASS", "test-installed": "FAIL"},
                )
                provenance = stage["provenance"]
                self.assertEqual(provenance["runner_revision"], accepted)
                self.assertEqual(
                    provenance["makefile_sha256"], sha256(makefile.read_bytes()).hexdigest()
                )
                self.assertEqual(
                    sha256(Path(provenance["report_path"]).read_bytes()).hexdigest(),
                    provenance["report_sha256"],
                )
                comparison = check_failure_origin.compare(f.root, f.manifest, "delivery", receipt)
                self.assertEqual(comparison["baseline_status"], "PASS", comparison)
                self.assertEqual(comparison["next_action"], "repair_candidate")
                self.assertEqual(
                    comparison["baseline_provenance"]["runner_sha256"],
                    provenance["runner_sha256"],
                )
                self.assertNotEqual(
                    comparison["baseline_provenance"]["integration_tests_sha256"],
                    provenance["integration_tests_sha256"],
                )
                self.assertEqual(
                    comparison,
                    check_failure_origin.compare(f.root, f.manifest, "delivery", receipt),
                )
                Path(provenance["report_path"]).write_text("{}", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "unavailable or invalid"):
                    command_execution.validate_receipt(f.manifest, "delivery", "original", receipt)

    @unittest.skipIf(sys.platform == "win32", "fixture uses a POSIX executable")
    @pytest.mark.level("integration")
    def test_targeted_unittest_imports_selected_subject(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            runtime = root / "runtime"
            python = runtime / ".factory/.venv/bin/python"
            python.parent.mkdir(parents=True)
            python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
            python.chmod(0o755)
            (python.parent.parent / ".factory-ready.json").write_text(
                json.dumps(
                    {
                        "environment": str(python.parent.parent),
                        "python": list(sys.version_info[:3]),
                        "requirements": sha256(
                            (TOOLS / "requirements.txt").read_bytes()
                        ).hexdigest(),
                        "development": False,
                    }
                )
            )
            for side, value in (("candidate", "broken"), ("baseline", "good")):
                tools = root / side / "nested/.factory/tooling"
                (tools / "factory").mkdir(parents=True)
                (root / side / "nested/json.py").write_text("raise RuntimeError('cwd shadow')\n")
                shutil.copyfile(TOOLS / "requirements.txt", tools / "requirements.txt")
                (tools / "factory/__init__.py").write_text(f"VALUE = {value!r}\n")
                (tools / "test_subject.py").write_text(
                    "import unittest, factory\n"
                    "class SubjectTest(unittest.TestCase):\n"
                    "    def test_value(self): self.assertEqual(factory.VALUE, 'good')\n"
                    "    def test_subtests(self):\n"
                    "        for value in range(2):\n"
                    "            with self.subTest(value=value): self.skipTest('subtest')\n"
                    "    @unittest.skip('whole test')\n"
                    "    def test_skipped(self): pass\n"
                )
                argv = subject.subject_unittest(
                    [
                        ".factory/.venv/bin/python",
                        "-E",
                        "-s",
                        "-B",
                        "-m",
                        "unittest",
                        "discover",
                        "-s",
                        ".factory/tooling",
                        "-p",
                        "test_subject.py",
                    ],
                    "nested",
                    root / side,
                    runtime,
                    selection_mode="filtered",
                )
                assert argv is not None
                result = subprocess.run(
                    argv, cwd=root / side / "nested", capture_output=True, text=True, check=False
                )
                self.assertEqual(result.returncode, 1 if side == "candidate" else 0, result.stderr)
                self.assertIn("test_value", result.stderr if result.returncode else "test_value")
                selection_line = next(
                    line
                    for line in result.stdout.splitlines()
                    if line.startswith("FACTORY_TEST_SELECTION ")
                )
                selection = cast(
                    CheckSelection,
                    json.loads(selection_line.removeprefix("FACTORY_TEST_SELECTION ")),
                )
                self.assertEqual(
                    selection["tests"],
                    [
                        "test_subject.SubjectTest.test_subtests",
                        "test_subject.SubjectTest.test_value",
                    ],
                )
                self.assertEqual(
                    (selection["selected"], selection["completed"], selection["skipped"]), (3, 2, 1)
                )
                filtered = {
                    "argv": argv,
                    "cwd": "nested",
                    "mode": "filtered",
                    "timeout_seconds": 10,
                }
                self.assertIsNone(selection_error({"execution": filtered}, selection))
                full_selection: CheckSelection = {**selection, "mode": "full"}
                self.assertEqual(
                    selection_error({"execution": {**filtered, "mode": "full"}}, full_selection),
                    "Missing valid full test selection/completion evidence: inconsistent selected, "
                    "completed or skipped counts",
                )
                self.assertTrue(
                    check_failure_origin._same_selection(root, root, selection, selection)
                )
                self.assertIn(str((tools / "factory/__init__.py").resolve()), result.stdout)

    @pytest.mark.level("integration")
    def test_feature_cannot_replace_the_project_profile_with_an_untracked_profile(self) -> None:
        with fixture() as f, chdir(f.root):
            f.use_mode("feature")
            other = f.root.parent / "unrelated.yaml"
            other.write_text("id: unrelated\n", encoding="utf-8")
            supplied = snapshot(load_profile(other), source=f"git:{f.candidate.base_sha}")
            raw = {**f.manifest, "project_policy": supplied}
            with self.assertRaisesRegex(ValueError, "Feature review policy differs"):
                subject.capture(raw, FACTORY_ROOT)

    @pytest.mark.level("integration")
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

    @pytest.mark.level("integration")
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

    @pytest.mark.level("integration")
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
            for stage in check["stages"]:
                self.assertTrue(stage["launched"])
                self.assertLessEqual(stage["timing"]["start"], stage["timing"]["end"])
            reversed_clock = deepcopy(check)
            reversed_clock["stages"][0]["timing"] = {"start": 2.0, "end": 1.0}
            self.assertIn(
                "format: invalid physical stage timing", receipt_errors(f.manifest, reversed_clock)
            )
            self.assertNotEqual(
                check["stages"][0]["execution_id"], check["stages"][1]["execution_id"]
            )
            self.assertEqual(check["stages"][1]["selection"]["selected"], 1)
            self.assertEqual(check["stages"][1]["selection"]["completed"], 1)
            self.assertEqual(
                validate_tool_results(receipts, f.manifest)[1:],
                ({"check": 2, "e2e": 1, "build": 1}, [], []),
            )

    @pytest.mark.level("integration")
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

    @pytest.mark.level("integration")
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

    @pytest.mark.level("integration")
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
            self.assertIn("timing", stopped["stages"][0])
            self.assertNotIn("timing", stopped["stages"][1])
            self.assertNotIn("timing", retry["stages"][0])
            self.assertIn("timing", retry["stages"][1])
            self.assertEqual(f.commands.runs(), ["format", "unit", "unit"])
            with suppress(FileNotFoundError):
                Path(retry["commands"][0]["stdout_path"]).unlink()
            with self.assertRaisesRegex(ValueError, "unavailable or invalid"):
                f.run("check", "explicit-retry")

    @pytest.mark.level("integration")
    def test_prelaunch_resolution_failure_releases_resource_and_replays_receipt(self) -> None:
        with fixture() as f:
            with patch(
                "factory.review.command_execution.subject.command_arguments",
                side_effect=ValueError("accepted interpreter missing"),
            ):
                receipt = f.run("check", "missing")
            self.assertEqual(receipt["status"], "BLOCKED")
            self.assertFalse(receipt["stages"][0]["launched"])
            self.assertIsNone(receipt["commands"][0]["exit_code"])
            self.assertIn("accepted interpreter missing", receipt["stages"][0]["reason"])
            self.assertEqual(f.commands.runs(), [])
            self.assertEqual(receipt, f.run("check", "missing"))
            self.assertEqual(f.run("check", "next")["status"], "PASS")

    @pytest.mark.level("integration")
    def test_result_replay_releases_own_marker_after_interrupted_publication(self) -> None:
        with fixture() as f:
            original_unlink = Path.unlink
            interrupted = False

            def unlink(path: Path, *args: Any, **kwargs: Any) -> None:
                nonlocal interrupted
                if not interrupted and path.name == "project-checks-owner.json":
                    interrupted = True
                    raise OSError("interrupted before release")
                original_unlink(path, *args, **kwargs)

            with patch.object(Path, "unlink", unlink):
                with self.assertRaisesRegex(OSError, "interrupted before release"):
                    f.run("check", "publish")
            self.assertTrue(interrupted)
            self.assertEqual(f.run("check", "publish")["status"], "PASS")
            self.assertEqual(f.run("check", "next")["status"], "PASS")

    @pytest.mark.level("integration")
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
                "unit: Missing valid full test selection/completion evidence: expected full mode",
                receipt_errors(f.manifest, wrong),
            )
