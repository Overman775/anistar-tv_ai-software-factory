"""Budget and provenance controls for the shared pair of behavioral trials."""

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import pytest

from factory.processes import improvement_trials as trials
from factory.runtime.workflow_core import Invalid, digest


@pytest.mark.level("integration")
class TrialBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.editions = {
            arm: {"role.md": {"sha256": digest(arm.encode()), "mode": "100644"}}
            for arm in ("baseline", "candidate")
        }
        self.child: dict[str, Any] = {}
        self.reset_child()
        self.profile = {
            "executor": {"model": "gpt-6.1-terra", "effort": "medium", "adapter": "codex"},
            "judge": {"model": "gpt-6.1-sol", "effort": "high", "adapter": "codex"},
        }

    def reset_child(self) -> None:
        self.child.clear()
        self.child.update(approved_files=["role.md"], before=self.editions["baseline"])

    def run_slot(
        self,
        number: int,
        arm: str,
        sample: str,
        spent: int | None,
        pair: int = 100,
        *,
        actual_snapshot: str | None = None,
        criterion_status: str | None = None,
        options_override: dict[str, Any] | None = None,
        other: bool = False,
        installed_override: str | None = None,
    ) -> dict[str, Any]:
        attempt_id = "attempt-" + str(number)
        file = f"trial-{number}.json"
        opts = dict(
            report_file=file,
            case_id=sample,
            attempt_id=attempt_id,
            arm=arm,
            sample=sample,
            criterion="behavior",
            control_criterion="neighbor" if sample == "combined" else None,
        )
        tree = {"role.md": ["file", self.editions[arm]["role.md"]["sha256"], False]}
        if other:
            tree["unrelated.md"] = ["file", digest(b"other"), False]
        pin = digest(json.dumps(tree, sort_keys=True, separators=(",", ":")).encode())
        attempt: dict[str, Any] = {"status": "QUEUED", "attempt_id": attempt_id}
        report: dict[str, Any] = {
            "cases": {sample: {"attempts": [attempt], "companion_trials": []}},
            "profile": self.profile,
            "factory_hash": pin,
            "factory_records": tree,
            "factory_source": str(self.root),
            "environment": {"system": "test"},
            "dataset_sha256": "dataset",
            "fixtures_sha256": "fixtures",
            "evaluator_sha256": "rubric",
            "run_id": "run-" + str(number),
            "options": {"budget_tokens": 20, "timeout": 5} | (options_override or {}),
            "summary": {"observed_tokens": spent or 0},
        }
        path = self.root / file
        path.write_text(json.dumps(report))
        request = trials.Reserve.model_validate(
            {**opts, "action": "reserve-trial", "token_cap": 20, "pair_budget": pair}
        )
        grant = trials.reserve(self.root, self.child, request)
        if "attempt" not in grant:
            return grant
        self.assertEqual(grant, trials.reserve(self.root, self.child, request))
        outcome = "FAIL" if arm == "baseline" and sample != "control" else "PASS"
        attempt.update(
            status=outcome,
            factory_hash=actual_snapshot or pin,
            installed_factory_records=tree
            if installed_override is None
            else {"role.md": ["file", digest(installed_override.encode()), False]},
            criteria={
                "behavior": {"status": criterion_status or outcome},
                "neighbor": {"status": "PASS"},
            },
            actual=self.profile["executor"],
            session_id=attempt_id,
            native_workers={"native_complete": True},
            usage={} if spent is None else {"input_tokens": spent, "output_tokens": 0},
        )
        path.write_text(json.dumps(report))
        settle = trials.Result.model_validate({**opts, "action": "trial-result"})
        result = trials.result(self.root, self.child, settle)
        self.assertEqual(result, trials.result(self.root, self.child, settle))
        return result

    def test_four_executors_total_and_no_zero_for_missing_usage(self) -> None:
        unknown = self.run_slot(1, "baseline", "problem", None)
        self.assertIsNone(unknown["budget"]["observed_tokens"])
        self.assertEqual(80, unknown["budget"]["remaining"])
        self.run_slot(2, "baseline", "control", 4)
        self.run_slot(3, "candidate", "problem", 7)
        last = self.run_slot(4, "candidate", "control", 9)
        self.assertEqual(20, last["budget"]["observed_tokens"])
        self.assertTrue(trials.matched(self.child, self.editions["candidate"]))
        stop = self.run_slot(5, "candidate", "control", 1)
        self.assertEqual(("budget-exhausted", 4), (stop["action"], stop["budget"]["attempts"]))

    def test_insufficient_pair_budget_and_candidate_without_baseline(self) -> None:
        stopped = self.run_slot(1, "baseline", "combined", 5, pair=30)
        self.assertEqual((30, 0), (stopped["budget"]["remaining"], stopped["budget"]["attempts"]))
        self.reset_child()
        with self.assertRaisesRegex(Invalid, "baseline"):
            self.run_slot(2, "candidate", "combined", 5)

    def test_same_or_changed_factory_and_unrelated_failure_do_not_prove_effect(self) -> None:
        self.run_slot(1, "baseline", "combined", 5, criterion_status="PASS")
        with self.assertRaisesRegex(Invalid, "matching executed baseline"):
            self.run_slot(2, "candidate", "combined", 5)
        self.reset_child()
        self.run_slot(1, "baseline", "combined", 5)
        with self.assertRaisesRegex(Invalid, "same case, criteria and limits"):
            self.run_slot(2, "candidate", "combined", 5, options_override={"timeout": 8})
        with self.assertRaisesRegex(Invalid, "outside the checked scope"):
            self.run_slot(2, "candidate", "combined", 5, other=True)
        with self.assertRaisesRegex(Invalid, "different factory snapshot"):
            self.run_slot(2, "candidate", "combined", 5, actual_snapshot="older")
        self.assertFalse(trials.matched(self.child, self.editions["candidate"]))
        with self.assertRaisesRegex(Invalid, "Settle the previously reserved"):
            self.run_slot(3, "candidate", "combined", 5)
        with self.assertRaisesRegex(Invalid, "workspace does not contain"):
            self.run_slot(2, "candidate", "combined", 5, installed_override="overlay")
        self.run_slot(2, "candidate", "combined", 5)
        self.assertFalse(trials.matched(self.child, self.editions["baseline"]))
        self.assertTrue(trials.matched(self.child, self.editions["candidate"]))
        self.reset_child()
        self.editions["candidate"] = self.editions["baseline"]
        self.run_slot(1, "baseline", "combined", 5)
        with self.assertRaisesRegex(Invalid, "distinct tested factory snapshots"):
            self.run_slot(2, "candidate", "combined", 5)

    def test_unknown_retains_hold_and_prelaunch_not_applicable_releases_it(self) -> None:
        self.run_slot(1, "baseline", "combined", 5)
        self.reset_child()
        path = self.root / "trial-1.json"
        report = json.loads(path.read_bytes())
        attempt = report["cases"]["combined"]["attempts"][0]
        attempt.clear()
        attempt.update(status="QUEUED", attempt_id="attempt-1")
        path.write_text(json.dumps(report))
        options = {
            "report_file": str(path.resolve()),
            "case_id": "combined",
            "attempt_id": "attempt-1",
            "arm": "baseline",
            "sample": "combined",
            "criterion": "behavior",
            "control_criterion": "neighbor",
        }
        reserve = trials.Reserve.model_validate(
            options | {"action": "reserve-trial", "token_cap": 20, "pair_budget": 100}
        )
        self.assertEqual(trials.reserve(self.root, self.child, reserve)["budget"]["remaining"], 80)
        settle = trials.Result.model_validate(options | {"action": "trial-result"})
        attempt.update(status="UNKNOWN")
        path.write_text(json.dumps(report))
        with self.assertRaisesRegex(Invalid, "Await terminal"):
            trials.result(self.root, self.child, settle)
        self.assertEqual(trials.budget_status(self.child["trials"])["open"], ["attempt-1"])
        attempt.update(status="NOT_APPLICABLE", reason="Case disabled on this factory")
        path.write_text(json.dumps(report))
        done = trials.result(self.root, self.child, settle)
        self.assertEqual(done, trials.result(self.root, self.child, settle))
        budget = done["budget"]
        self.assertEqual(
            (budget["attempts"], budget["observed_tokens"], budget["remaining"], budget["open"]),
            (0, 0, 100, []),
        )

    def test_companions_are_reserved_and_partial_measurements_keep_the_budget_hold(self) -> None:
        self.run_slot(1, "baseline", "combined", 5)
        path = self.root / "trial-1.json"
        report = json.loads(path.read_bytes())
        entry = report["cases"]["combined"]
        attempt = entry["attempts"][0]
        options = dict(
            report_file=path.name,
            case_id="combined",
            attempt_id=attempt["attempt_id"],
            arm="baseline",
            sample="combined",
            criterion="behavior",
            control_criterion="neighbor",
        )
        reserve = trials.Reserve.model_validate(
            {**options, "action": "reserve-trial", "token_cap": 20, "pair_budget": 100}
        )
        settle = trials.Result.model_validate({**options, "action": "trial-result"})
        attempt["status"] = "QUEUED"
        entry["companion_trials"] = ["control", "treatment"]
        path.write_text(json.dumps(report))
        self.reset_child()
        self.assertEqual(
            "budget-exhausted", trials.reserve(self.root, self.child, reserve)["action"]
        )
        entry["companion_trials"] = ["control"]
        path.write_text(json.dumps(report))
        self.reset_child()
        self.assertEqual(2, trials.reserve(self.root, self.child, reserve)["budget"]["attempts"])
        attempt.update(
            status="FAIL",
            companion_arms={
                "control": {
                    "actual": attempt["actual"],
                    "installed_factory_records": attempt["installed_factory_records"],
                    "session_id": "second-session",
                    "usage": {"input_tokens": 2},
                    "native_workers": {"native_complete": False, "missing": ["unmeasured"]},
                }
            },
        )
        path.write_text(json.dumps(report))
        self.assertEqual(80, trials.result(self.root, self.child, settle)["budget"]["remaining"])
        receipt = self.child["trials"]["slots"][attempt["attempt_id"]]
        self.assertEqual(
            (1, 3, False),
            (
                receipt["coverage_measured"],
                receipt["coverage_total"],
                receipt["complete_measurement"],
            ),
        )

    def test_changed_runner_budget_cannot_settle_or_replace_a_receipt(self) -> None:
        self.run_slot(1, "baseline", "combined", 10)
        path = self.root / "trial-1.json"
        report = json.loads(path.read_bytes())
        report["options"]["budget_tokens"] = 200
        path.write_text(json.dumps(report))
        args = trials.Result.model_validate(
            dict(
                action="trial-result",
                report_file=path.name,
                case_id="combined",
                attempt_id="attempt-1",
                arm="baseline",
                sample="combined",
                criterion="behavior",
                control_criterion="neighbor",
            )
        )
        with self.assertRaisesRegex(Invalid, "not bound"):
            trials.result(self.root, self.child, args)
        self.assertEqual(self.child["trials"]["slots"]["attempt-1"]["observed_tokens"], 10)
