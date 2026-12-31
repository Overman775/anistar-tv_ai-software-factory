#!/usr/bin/env python3
"""Deterministic validator for Factory Planning draft and approved plans."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, with_config
from typing_extensions import TypedDict

from factory import file_reader
from factory.gates.catalog import core_result
from factory.gates.gate_contract import EvidenceText, GateResult, digest, evidence
from factory.planning.plan_rules import validate
from factory.validation import validation_message


@with_config(ConfigDict(strict=True, extra="forbid"))
class CompletionReview(TypedDict):
    plan_hash: str
    policy_hash: str
    coordinator_id: EvidenceText
    verdict: Literal["APPROVE", "NEEDS_WORK", "BLOCKED"]
    evidence: Annotated[list[EvidenceText], Field(min_length=1)]
    approval_evidence: Annotated[list[EvidenceText], Field(min_length=1)]


@with_config(ConfigDict(strict=True, extra="forbid"))
class PlanIssue(TypedDict):
    code: str
    message: str


@with_config(ConfigDict(strict=True, extra="forbid"))
class PlanResult(TypedDict):
    ok: bool
    errors: list[PlanIssue]
    plan_hash: str
    gate_result: GateResult


COMPLETION_REVIEW = TypeAdapter[CompletionReview](CompletionReview)
PLAN_RESULT = TypeAdapter[PlanResult](PlanResult)


def build_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    parser = parser or argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--phase", choices=("draft", "approved"), default="draft")
    parser.add_argument("--previous", type=Path)
    parser.add_argument(
        "--change-kind", choices=("auto", "semantic", "nonsemantic"), default="auto"
    )
    parser.add_argument(
        "--change-evidence",
        default="",
        help="Coordinator classification rationale; required for explicit kind",
    )
    parser.add_argument(
        "--completion-review",
        type=Path,
        help="Coordinator review/approval evidence; without it only machine preflight runs",
    )
    return parser


def run(args: argparse.Namespace) -> int:

    text = file_reader.read_bytes(args.plan).decode("utf-8")
    previous = file_reader.read_bytes(args.previous).decode("utf-8") if args.previous else None
    errors = validate(
        text,
        phase=args.phase,
        previous_text=previous,
        change_kind=args.change_kind,
        change_evidence=args.change_evidence,
    )
    policy_hash = digest(
        {
            p.name: file_reader.read_text(p, encoding="utf-8")
            for p in Path(__file__).parent.glob("*.py")
        }
    )
    records = [
        evidence(
            "plan-contract",
            "FAIL" if errors else "PASS",
            str(errors) if errors else "Plan contract validated",
            [str(args.plan)],
        )
    ]
    if args.completion_review:
        try:
            review = COMPLETION_REVIEW.validate_json(file_reader.read_bytes(args.completion_review))
            if review["plan_hash"] != digest(text) or review["policy_hash"] != policy_hash:
                raise ValueError("Stale coordinator review")
            records.append(
                evidence(
                    "plan-review",
                    {"APPROVE": "PASS", "NEEDS_WORK": "FAIL", "BLOCKED": "BLOCKED"}[
                        review["verdict"]
                    ],
                    review["verdict"],
                    review["evidence"],
                )
            )
            records.append(
                evidence(
                    "approval",
                    "PASS" if args.phase == "approved" else "BLOCKED",
                    "Approval applies only to approved plan phase",
                    review["approval_evidence"],
                )
            )
        except ValidationError as exc:
            records.append(
                evidence(
                    "plan-review",
                    "BLOCKED",
                    validation_message("Invalid coordinator review", exc, COMPLETION_REVIEW),
                    [str(args.completion_review)],
                )
            )
        except (ValueError, TypeError, KeyError, OSError) as exc:
            records.append(
                evidence("plan-review", "BLOCKED", str(exc), [str(args.completion_review)])
            )
    gate = core_result(
        "planning.complete",
        str(args.plan.absolute()) + ":" + args.phase,
        policy_hash,
        digest({"plan": text, "previous": previous}),
        records,
    )
    print(
        json.dumps(
            PLAN_RESULT.validate_python(
                {"ok": not errors, "errors": errors, "plan_hash": digest(text), "gate_result": gate}
            ),
            ensure_ascii=False,
            indent=2,
        )
    )
    return (
        (0 if gate["status"] == "PASS" else 1 if gate["status"] == "FAIL" else 2)
        if args.completion_review
        else (0 if not errors else 1)
    )


def main() -> int:
    parser = build_parser()
    return run(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
