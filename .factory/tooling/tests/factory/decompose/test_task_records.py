from __future__ import annotations

import pytest

from factory.decompose.contracts import LoadedTask
from factory.decompose.graph.task_data import normalize_task_record
from factory.decompose.graph.validation import validate_dependencies

TASK_ID = "orders-list-core-01"
JSON_FILENAME = "generated/task_result.json"


def _raw_task(task_id: str = TASK_ID, **overrides: object) -> dict[str, object]:
    slug, sequence = task_id.rsplit("-", 1)
    return {
        "id": task_id,
        "filename": f"{sequence}-{slug}.md",
        "title": "Show order list",
        "purpose": "functionality",
        "scope": "orders_list",
        "outcome": "User sees the order list",
        "affected_layers": ["domain", "data", "presentation"],
        "contract_type": "backend_api",
        "implemented": ["loading", "loaded"],
        "deferred": [],
        "parent_task": None,
        "depends_on": [],
        "blocked_by": [],
        "estimate": {"min_hours": 6, "max_hours": 8, "confidence": "medium"},
        "acceptance_ids": ["AC-01"],
        **overrides,
    }


def _records(*raw_tasks: dict[str, object]) -> dict[str, LoadedTask]:
    tasks = {}
    for raw in raw_tasks:
        task_id = raw["id"]
        assert isinstance(task_id, str)
        tasks[task_id] = normalize_task_record(task_id, raw, JSON_FILENAME)
    return tasks


@pytest.mark.level("unit")
class TestTaskRecords:
    def test_explicit_projection(self) -> None:
        tasks = _records(_raw_task())
        task = tasks[TASK_ID]

        assert task["id"] == task["source_id"] == TASK_ID
        assert task["scope"] == "orders_list"
        assert task["name"] == "Show order list"
        assert task["affected_layers"] == ["domain", "data", "presentation"]
        assert task["file"] == JSON_FILENAME
        assert "markdown_file" not in task
        assert validate_dependencies(tasks) == []

    def test_supported_purposes(self) -> None:
        functionality = _raw_task()
        technical = _raw_task(
            "orders-technical-02",
            purpose="technical_preparation",
            consumers=[TASK_ID],
        )
        research = _raw_task(
            "orders-research-03",
            purpose="research",
            research_question="How to update reliably offset?",
            timebox_hours=4,
            expected_result="Recorded decision and prototype",
        )
        tasks = _records(functionality, technical, research)

        assert {task_id: task["purpose"] for task_id, task in tasks.items()} == {
            TASK_ID: "functionality",
            "orders-technical-02": "technical_preparation",
            "orders-research-03": "research",
        }
        assert validate_dependencies(tasks) == []

    def test_purpose_diagnostics(self) -> None:
        unknown_id = "orders-unknown-purpose-01"
        missing_id = "orders-missing-purpose-02"
        missing = _raw_task(missing_id)
        del missing["purpose"]
        tasks = _records(_raw_task(unknown_id, purpose="integration"), missing, _raw_task())

        assert validate_dependencies(tasks) == [
            f"Task '{unknown_id}': purpose: Input should be "
            "'functionality', 'technical_preparation' or 'research'",
            f"Task '{missing_id}': purpose: Field required",
        ]

    def test_explicit_scope_required(self) -> None:
        raw = _raw_task()
        del raw["scope"]
        tasks = _records(raw)

        assert tasks[TASK_ID]["scope"] is None
        assert validate_dependencies(tasks) == [f"Task '{TASK_ID}': scope: Field required"]

    def test_missing_fields(self) -> None:
        missing = _raw_task()
        required = (
            "filename",
            "title",
            "outcome",
            "contract_type",
            "implemented",
            "deferred",
            "parent_task",
            "depends_on",
            "blocked_by",
            "estimate",
        )
        for field in (*required, "affected_layers"):
            del missing[field]
        optional_id = "orders-optional-02"
        optional = _raw_task(optional_id)
        del optional["affected_layers"]
        tasks = _records(missing, optional)

        assert tasks[TASK_ID]["name"] == "Untitled"
        assert tasks[optional_id]["affected_layers"] is None
        assert validate_dependencies(tasks) == [
            f"Task '{TASK_ID}': " + "; ".join(f"{field}: Field required" for field in required),
            f"🚨 Task '{TASK_ID}': filename must use format '01-slug.md'.",
        ]

    def test_malformed_field_types(self) -> None:
        invalid_id = "orders-malformed-02"
        raw = _raw_task(
            invalid_id,
            filename=[],
            title=0,
            scope=[],
            outcome=0,
            affected_layers="data",
            implemented={},
            deferred={},
            parent_task=1,
            depends_on="orders-base-00",
            blocked_by="API-1",
            estimate=[],
        )
        messages = validate_dependencies(_records(raw, _raw_task()))

        assert messages == [
            f"Task '{invalid_id}': filename: Input should be a valid string; "
            "title: Input should be a valid string; scope: Input should be a valid string; "
            "outcome: Input should be a valid string; affected_layers: Input should be a valid list; "
            "implemented: Input should be a valid list; deferred: Input should be a valid list; "
            "parent_task: Input should be a valid string; depends_on: Input should be a valid list; "
            "blocked_by: Input should be a valid list; estimate: Input should be a valid dictionary",
            f"🚨 Task '{invalid_id}': filename must use format '02-slug.md'.",
        ]

    def test_malformed_truthy_title_is_retained_for_diagnostics(self) -> None:
        tasks = _records(_raw_task(title=42))

        assert dict(tasks[TASK_ID])["name"] == 42
        assert validate_dependencies(tasks) == [
            f"Task '{TASK_ID}': title: Input should be a valid string",
        ]

    def test_legacy_requires(self) -> None:
        base = _raw_task("orders-base-01", affected_layers=["domain"])
        explicit_id = "orders-explicit-03"
        legacy = _raw_task(
            explicit_id,
            depends_on=["orders-base-01"],
            requires=["ignored-task-99"],
        )
        tasks = _records(base, legacy)

        assert tasks[explicit_id]["depends_on"] == ["orders-base-01"]
        assert validate_dependencies(tasks) == [
            f"Task '{explicit_id}': (extra field): Extra inputs are not permitted",
        ]
        del legacy["requires"]
        assert validate_dependencies(_records(base, legacy)) == []

    def test_string_estimate(self) -> None:
        tasks = _records(_raw_task(estimate="6–8 h"))
        task = tasks[TASK_ID]
        assert (task["estimate_raw"], task["estimate"], task["estimate_max_hours"]) == (
            "6–8 h",
            "0 h",
            0.0,
        )
        assert validate_dependencies(tasks) == [
            f"Task '{TASK_ID}': estimate: Input should be a valid dictionary",
        ]

    def test_estimate_diagnostics(self) -> None:
        reversed_id = "orders-estimate-reversed-01"
        negative_id = "orders-estimate-negative-02"
        text_id = "orders-estimate-text-03"
        confidence_id = "orders-estimate-confidence-04"
        tasks = _records(
            _raw_task(
                reversed_id,
                estimate={"min_hours": 20, "max_hours": 8, "confidence": "medium"},
            ),
            _raw_task(
                negative_id,
                estimate={"min_hours": -1, "max_hours": 2, "confidence": "high"},
            ),
            _raw_task(
                text_id,
                estimate={"min_hours": "one", "max_hours": 2, "confidence": "low"},
            ),
            _raw_task(confidence_id, estimate={"min_hours": 1, "max_hours": 2}),
        )

        assert validate_dependencies(tasks) == [
            f"🚨 Task '{reversed_id}': estimate.min_hours cannot exceed max_hours.",
            f"Task '{negative_id}': estimate.min_hours.*: "
            "Input should be greater than or equal to 0; "
            "estimate.min_hours.*: Input should be greater than or equal to 0",
            f"Task '{text_id}': estimate.min_hours.*: Input should be a valid integer; "
            "estimate.min_hours.*: Input should be a valid number",
        ]
        assert tasks[confidence_id]["estimate"] == "1–2 h"

    def test_technical_preparation_consumers(self) -> None:
        empty_id = "orders-tech-empty-02"
        missing_id = "orders-tech-missing-03"
        valid_id = "orders-tech-valid-04"
        consumer_id = "orders-consumer-01"
        tasks = _records(
            _raw_task(consumer_id),
            _raw_task(empty_id, purpose="technical_preparation", consumers=[]),
            _raw_task(missing_id, purpose="technical_preparation", consumers=["orders-missing-99"]),
            _raw_task(valid_id, purpose="technical_preparation", consumers=[consumer_id]),
        )

        assert validate_dependencies(tasks) == [
            f"Task '{empty_id}': consumers: List should have at least 1 item after validation, "
            "not 0",
            f"🚨 Task '{empty_id}': technical_preparation requires non-empty list consumers.",
            f"🚨 Task '{missing_id}': consumer 'orders-missing-99' "
            "not found among decomposition tasks.",
        ]

    def test_research_fields(self) -> None:
        invalid_id = "orders-research-invalid-01"
        valid_id = "orders-research-valid-02"
        tasks = _records(
            _raw_task(
                invalid_id,
                purpose="research",
                research_question="",
                timebox_hours=0,
                expected_result=None,
            ),
            _raw_task(
                valid_id,
                purpose="research",
                research_question="How to update reliably offset?",
                timebox_hours=4,
                expected_result="Recorded decision and prototype",
            ),
        )

        assert validate_dependencies(tasks) == [
            f"Task '{invalid_id}': research_question: String should match pattern '\\S'; "
            "timebox_hours: Input should be greater than 0; "
            "expected_result: Input should be a valid string",
            f"🚨 Task '{invalid_id}': research_question must be a non-empty string.",
            f"🚨 Task '{invalid_id}': expected_result must be a non-empty string.",
        ]

    def test_deferred_diagnostics(self) -> None:
        dict_id = "orders-deferred-dict-01"
        string_id = "orders-deferred-string-02"
        zero_id = "orders-deferred-zero-03"
        missing_id = "orders-deferred-missing-01"
        null_id = "orders-deferred-none-02"
        missing = _raw_task(missing_id)
        del missing["deferred"]
        tasks = _records(
            _raw_task(dict_id, deferred={}),
            _raw_task(string_id, deferred=""),
            _raw_task(zero_id, deferred=0),
            missing,
            _raw_task(null_id, deferred=None),
            _raw_task("orders-deferred-empty-06", deferred=[]),
        )

        assert [task["deferred"] for task in tasks.values()] == [{}, "", 0, [], [], []]
        assert validate_dependencies(tasks) == [
            f"Task '{task_id}': deferred: "
            + ("Field required" if task_id == missing_id else "Input should be a valid list")
            for task_id in (dict_id, string_id, zero_id, missing_id, null_id)
        ]

    def test_common_estimates(self) -> None:
        hours = (8, 12, 16, 17)
        tasks = _records(
            *(
                _raw_task(
                    f"orders-size-{value:02d}",
                    scope=f"size_{value}",
                    affected_layers=["domain"],
                    estimate={"min_hours": value, "max_hours": value, "confidence": "high"},
                )
                for value in hours
            )
        )

        assert validate_dependencies(tasks) == []
        assert [task["estimate_max_hours"] for task in tasks.values()] == list(hours)
