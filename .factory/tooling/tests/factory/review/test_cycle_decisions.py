"""Review depth contracts from approved plan rev 53."""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase

import pytest

from factory.processes.records import ProcessRun, ProcessState
from factory.review import decisions
from factory.review.protocol.evidence import validate_tool_results
from tests.factory.review.fixture_protocol import ProtocolFixture


def choice(value: str, alternatives: tuple[str, ...], reason: str) -> dict[str, Any]:
    return {
        "choice": value,
        "probabilities": {option: 0.9 if option == value else 0.05 for option in alternatives},
        "confidence": 0.85,
        "source": "agent:fixture; Jev choice formula",
        "reason": reason,
    }


def impact(value: str, reason: str) -> dict[str, Any]:
    return choice(value, ("minor", "material", "critical"), reason)


def verification(value: str, reason: str) -> dict[str, Any]:
    return choice(value, ("direct", "trace", "cross-check"), reason)


def submit(
    run: ProcessRun, impact_choice: dict[str, Any], verification_choice: dict[str, Any]
) -> decisions.DecisionRoute:
    return decisions.record_decisions(
        run,
        run.subject["manifest"],
        {
            "answers": {
                decisions.PRODUCT_IMPACT: impact_choice,
                decisions.VERIFICATION_SCOPE: verification_choice,
            }
        },
    )


def review_run(fixture: ProtocolFixture, **subject: Any) -> ProcessRun:
    return ProcessRun(
        run_id=fixture.manifest["review_id"],
        process="code-review",
        subject={"manifest": fixture.manifest, **subject},
        definitions={},
        handlers={},
        state=ProcessState(phase="review-intake"),
        revision=1,
    )


class ReviewDecisionTests(TestCase):
    def fixture(self, path: str) -> ProtocolFixture:
        directory = self.enterContext(TemporaryDirectory())
        return ProtocolFixture(Path(directory), mode="branch", path=path)

    @pytest.mark.level("integration")
    def test_resolution_and_floor_across_project_shapes(self) -> None:
        examples = (
            ("lib/sample.dart", "minor", "direct", "low"),
            ("worker/consumer.go", "material", "direct", "medium"),
            ("src/consumer.ts", "minor", "trace", "medium"),
            ("worker/retention.go", "critical", "direct", "high"),
        )
        for path, category, method, depth in examples:
            with self.subTest(path=path):
                fixture = self.fixture(path)
                run = review_run(fixture)
                route = submit(
                    run,
                    impact(category, "Named consumer and bounds of its observed failure"),
                    verification(method, "Named reference and observation"),
                )
                self.assertEqual(depth, route["depth"])
                self.assertEqual(category, route["impact"]["value"] if route["impact"] else "")
                self.assertEqual(
                    method, route["verification"]["value"] if route["verification"] else ""
                )

    @pytest.mark.level("integration")
    def test_pinned_and_requested_floors_can_raise_depth(self) -> None:
        fixture = self.fixture("README-ops.md")
        for floor, requested, reason in [
            ("high", "medium", "pinned review.mode sets a high floor"),
            ("low", "high", "owner request sets a high floor"),
        ]:
            with self.subTest(floor=floor, requested=requested):
                run = review_run(fixture, review_mode=floor, review_depth=requested)
                route = submit(
                    run,
                    impact("minor", "The caption change preserves the operator's workflow."),
                    verification("direct", "Compare changed caption against L-07."),
                )
                self.assertEqual("low", route["impact_minimum"])
                self.assertEqual("high", route["depth"])
                self.assertIn(reason, route["reason"])

    @pytest.mark.level("integration")
    def test_k51_accepts_direct_and_keeps_unknown_impact_open(self) -> None:
        fixture = self.fixture("compat.toml")
        run = review_run(fixture)
        manifest = fixture.manifest
        verification_estimate = verification("direct", "Compare the encoding setting with C-18.")
        submission = {
            "answers": {decisions.VERIFICATION_SCOPE: verification_estimate},
            "unresolved": {
                decisions.PRODUCT_IMPACT: {
                    "reason": "The receiving workflow is unknown.",
                    "missing": ["receiver", "supported encodings", "ability to replay the file"],
                }
            },
        }
        route = decisions.record_decisions(run, manifest, submission)
        self.assertIsNone(route["depth"])
        self.assertIsNone(route["impact"])
        self.assertEqual("direct", route["verification"]["value"] if route["verification"] else "")
        self.assertEqual([], list(route["errors"]))
        packet = decisions.decision_packet(run, manifest)
        self.assertCountEqual([decisions.PRODUCT_IMPACT], packet["pending"])
        self.assertEqual(
            ["receiver", "supported encodings", "ability to replay the file"],
            packet["route"]["unresolved"][decisions.PRODUCT_IMPACT]["missing"],
        )
        restored = ProcessRun.model_validate_json(run.model_dump_json())
        self.assertEqual(route, decisions.decision_route(restored))
        self.assertEqual(
            route, decisions.record_decisions(restored, manifest, deepcopy(submission))
        )
        history = restored.state.facts["review_decisions"]["rounds"]
        self.assertEqual([submission], history[0]["submissions"])

    @pytest.mark.level("integration")
    def test_tie_error_and_recovery_are_distinct(self) -> None:
        fixture = self.fixture("worker/retention.go")
        run = review_run(fixture)
        tied = impact("minor", "Indeterminate scope")
        tied["probabilities"] = {"minor": 0.5, "material": 0.5, "critical": 0}
        route = decisions.record_decisions(
            run,
            fixture.manifest,
            {
                "answers": {decisions.PRODUCT_IMPACT: tied},
                "errors": {
                    decisions.VERIFICATION_SCOPE: {
                        "reason": "Evaluator connection lost",
                        "source": "agent:fixture",
                    }
                },
            },
        )
        self.assertIn("tied options", route["unresolved"][decisions.PRODUCT_IMPACT]["reason"])
        self.assertIn("connection lost", route["errors"][decisions.VERIFICATION_SCOPE]["reason"])
        self.assertIsNone(route["depth"])
        broken = impact("critical", "The worker can delete records.")
        broken["probabilities"] = {"minor": 0.1, "critical": 0.9}
        route = decisions.record_decisions(
            run, fixture.manifest, {"answers": {decisions.PRODUCT_IMPACT: broken}}
        )
        self.assertIn(
            "invalid decision probabilities", route["errors"][decisions.PRODUCT_IMPACT]["reason"]
        )
        route = submit(
            run,
            impact("critical", "Deletion of the sole copy survives rollback."),
            verification("direct", "Compare dry-run IDs against R-04."),
        )
        self.assertEqual("high", route["depth"])
        self.assertFalse(route["errors"])
        self.assertFalse(route["unresolved"])
        self.assertEqual(3, len(run.state.facts["review_decisions"]["rounds"][0]["submissions"]))

    @pytest.mark.level("integration")
    def test_reintake_preserves_other_choice_history_and_replays_by_fact_id(self) -> None:
        fixture = self.fixture("src/selector.ts")
        client = "src/legacy-client.ts"
        source = "localStorage.setItem('selected', String(index));\n"
        fixture.manifest["source_evidence"] = {
            client: {"content": source, "sha256": sha256(source.encode()).hexdigest()}
        }
        fixture.rebind()
        run = review_run(fixture)
        self.assertEqual([], validate_tool_results(fixture.tools, fixture.manifest)[2])
        run.state.facts["checks"] = {receipt["tool_id"]: [receipt] for receipt in fixture.tools}
        prior_checks = deepcopy(run.state.facts["checks"])
        first = submit(
            run,
            impact("minor", "Only the label appears affected."),
            verification("direct", "Compare the label against the approved expectation."),
        )
        self.assertEqual("low", first["depth"])
        with self.assertRaisesRegex(ValueError, "Changed Choice requires re-intake"):
            submit(
                run,
                impact("material", "A legacy consumer persists an index."),
                verification("trace", "Trace old client selection and persistence."),
            )
        self.assertEqual(first, decisions.decision_route(run))
        fact = {
            "id": "old-index-persistence",
            "criterion_id": "SYS-CONTRACTS",
            "description": "Old client persists and restores the selected index.",
            "evidence": [{"kind": "inspection", "path": client, "line": 1}],
            "decisions": [decisions.PRODUCT_IMPACT, decisions.VERIFICATION_SCOPE],
        }
        reopened = decisions.record_reintake(run, fixture.manifest, fact)
        self.assertIsNone(reopened["depth"])
        self.assertEqual(2, reopened["revision"])
        self.assertEqual(fact, decisions.decision_packet(run, fixture.manifest)["reintake"])
        with self.assertRaisesRegex(ValueError, "superseded intake revision"):
            decisions.record_decisions(
                run,
                fixture.manifest,
                {
                    "revision": 1,
                    "answers": {
                        decisions.PRODUCT_IMPACT: impact(
                            "minor", "Only the label appears affected."
                        )
                    },
                },
            )
        reassessed = submit(
            run,
            impact("material", "The old client selects another row after saving a changed index."),
            verification("trace", "Trace index persistence and reopening the old client."),
        )
        self.assertEqual("medium", reassessed["depth"])
        self.assertEqual(
            reassessed, decisions.record_reintake(run, fixture.manifest, deepcopy(fact))
        )
        self.assertEqual(prior_checks, run.state.facts["checks"])
        original, revised = run.state.facts["review_decisions"]["rounds"]
        self.assertEqual("minor", original["accepted"][decisions.PRODUCT_IMPACT]["value"])
        self.assertEqual(fact["id"], revised["reintake"]["id"])
        with self.assertRaisesRegex(ValueError, "ID already binds different evidence"):
            decisions.record_reintake(
                run, fixture.manifest, {**fact, "description": "Different material"}
            )
        pending = decisions.record_reintake(
            run,
            fixture.manifest,
            {
                **fact,
                "id": "old-index-rollback",
                "description": "The saved index remains after a rollback.",
                "decisions": [decisions.PRODUCT_IMPACT],
            },
        )
        self.assertIsNone(pending["impact"])
        self.assertEqual(reassessed["verification"], pending["verification"])
