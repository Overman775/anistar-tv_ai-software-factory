"""Data-only project policy and gate rules."""

from __future__ import annotations

import unittest
from collections.abc import Callable
from copy import deepcopy
from typing import Any

import pytest

from factory.project.contracts import ProjectData
from factory.project.profile_rules import (
    check_task,
    matches,
    registered_check,
    required_checks,
    select_rules,
    validate,
)
from factory.runtime.contracts import ContextNode
from factory.runtime.reports.transition_gates import evaluate
from factory.tasks.contracts import TaskSelection
from tests.factory.project.fixture_policy import check, fixture_profile, policy


@pytest.mark.level("unit")
def test_project_check_projection_matches_for_required_and_registered_checks() -> None:
    command = check()
    profile = validate(
        policy(
            [
                command,
                {
                    "id": "inspect",
                    "level": "slice",
                    "kind": "observation",
                    "method": "Inspect the result",
                },
            ]
        )
    )
    scope = ["src/app.py"]
    static, observation = required_checks(profile, {"scope": scope})

    assert static == registered_check(profile, "lint", scope)
    assert static["kind"] == "static"
    assert static["execution"] == command.get("execution")
    assert observation == registered_check(profile, "inspect", scope)
    assert observation == {
        "id": "inspect",
        "kind": "observation",
        "method": "Inspect the result",
        "category": "project",
        "criteria": [],
        "assessor": "judge",
    }


@pytest.mark.level("unit")
class PolicyRuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data = fixture_profile()

    def test_backend_frontend_and_joint_slice_keep_one_universal_role(self) -> None:
        policy = {"data": validate(self.data)}
        for scope, expected in [
            (["services/api/app.py"], {"server"}),
            (["apps/web/app.ts"], {"browser"}),
            (["services/api/app.py", "apps/web/app.ts"], {"server", "browser"}),
        ]:
            for role in ["implementer", "judge"]:
                rules = select_rules(
                    policy["data"],
                    process="implement",
                    audience="worker",
                    role=role,
                    stage="work",
                    scope=scope,
                )
                self.assertEqual(expected, {r["id"] for r in rules})
                self.assertNotIn("Flutter", str(rules))
                self.assertNotIn("coordinator", str(rules))

    def test_unknown_scope_retains_rules_and_empty_or_invalid_scope_is_error(self) -> None:
        self.assertEqual(
            2,
            len(
                select_rules(
                    self.data,
                    process="implement",
                    audience="worker",
                    role="implementer",
                    scope=None,
                )
            ),
        )
        for scope, message in [
            ([], "scope must be a nonempty"),
            (["../outside"], "unsafe relative path"),
            (["a.py", "a.py"], "duplicate scope"),
        ]:
            with self.assertRaisesRegex(ValueError, message):
                select_rules(
                    self.data,
                    process="implement",
                    audience="worker",
                    role="implementer",
                    scope=scope,
                )

    def test_rule_groups_reject_legacy_shapes_and_recipient_overrides(self) -> None:
        invalid: list[object] = [
            [],
            None,
            {"workers": []},
            {"worker": {}},
            {"worker": [{"id": "old", "audience": ["worker"], "file": "backend.md"}]},
            {
                "coordinator": [
                    {"id": "role", "for": {"roles": ["implementer"]}, "file": "backend.md"}
                ]
            },
            {
                "worker": [{"id": "same", "file": "backend.md"}],
                "coordinator": [{"id": "same", "file": "backend.md"}],
            },
        ]
        validate(self.data)
        for rules, message in zip(
            invalid,
            [
                "rules:",
                "rules:",
                "rules.",
                "rules.",
                "extra field",
                "coordinator rules",
                "duplicate rules",
            ],
            strict=True,
        ):
            with self.subTest(rules=rules), self.assertRaisesRegex(ValueError, message):
                validate({"id": "fixture", "rules": rules})

    def test_exact_glob_semantics(self) -> None:
        for pattern, path, expected in [
            ("a/*.py", "a/x/y.py", False),
            ("a/**/x.py", "a/x.py", True),
            ("a/**", "ab/x.py", False),
            ("**/*.py", "x.py", True),
            ("a/*.py", "a/x.py", True),
        ]:
            self.assertEqual(
                expected, matches({"paths_any": [pattern]}, process="implement", scope=[path])
            )

    def test_unknown_fields_duplicate_ids_bad_selectors_and_cycles_rejected(self) -> None:
        changes: list[Callable[[Any], object]] = [
            lambda d: d.update(include=["other.yaml"]),
            lambda d: d.update(support_files=[]),
            lambda d: d.update(support_files=["backend.md"]),
            lambda d: d["rules"]["worker"].append(deepcopy(d["rules"]["worker"][0])),
            lambda d: d["rules"]["worker"][0]["for"].update(roles=["backend-implementer"]),
            lambda d: d["rules"]["worker"][0]["for"].update(paths_any=[]),
            lambda d: d["rules"]["worker"][0].update(file="../outside"),
            lambda d: d["rules"]["worker"][0].update(forbidden="ignored"),
            lambda d: d["rules"]["worker"][0].update(audience=["coordinator"]),
            lambda d: d.update(decomposition={}),
            lambda d: d["gates"].append(
                {
                    "id": "review",
                    "at": ["code-review.complete"],
                    "criteria": [
                        {"id": "SYS-INTENT", "lens": "system-design", "question": "override"}
                    ],
                }
            ),
        ]
        validate(self.data)
        for change, message in zip(
            changes,
            [
                "extra field",
                "extra field",
                "extra field",
                "duplicate rules",
                "unknown roles",
                "paths_any",
                "unsafe relative path",
                "extra field",
                "extra field",
                "extra field",
                "universal review",
            ],
            strict=True,
        ):
            data = deepcopy(self.data)
            change(data)
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, message):
                validate(data)
        data = deepcopy(self.data)
        data["gates"] = [
            {
                "id": "verify",
                "at": ["implement.verify"],
                "checks": [
                    {
                        "id": c,
                        "kind": "observation",
                        "level": "slice",
                        "method": "observe",
                        "after": [other],
                    }
                    for c, other in [("a", "b"), ("b", "a")]
                ],
            }
        ]
        with self.assertRaisesRegex(ValueError, "cycle"):
            validate(data)

    def test_document_catalog_rejects_bad_references_and_legacy_schema(self) -> None:
        self.data["documents"] = {"api": {"path": "backend.md"}}
        self.data["rules"] = {"worker": [{"id": "read", "documents": ["api"]}]}
        mutations_525: list[Callable[[Any], object]] = [
            lambda d: d.update(discovery=[]),
            lambda d: d["documents"].update(api="backend.md"),
            lambda d: d["documents"]["api"].update(path="../escape"),
            lambda d: d["documents"]["api"].update(category=[]),
            lambda d: d["rules"]["worker"][0].update(document="api"),
            lambda d: d["rules"]["worker"][0].update(documents=[]),
            lambda d: d["rules"]["worker"][0].update(documents=["unknown"]),
            lambda d: d["rules"]["worker"][0].update(documents=["api", "api"]),
        ]
        validate(self.data)
        for change, message in zip(
            mutations_525,
            [
                "extra field",
                "documents.",
                "unsafe relative path",
                "category",
                "extra field",
                "rule documents",
                "unknown document",
                "duplicate rule documents",
            ],
            strict=True,
        ):
            data = deepcopy(self.data)
            change(data)
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, message):
                validate(data)

    def test_schema_rejects_unsupported_boundaries_types_and_cross_boundary_dependency(
        self,
    ) -> None:
        mutations_188: list[Callable[[Any], object]] = [
            lambda d: d.update(checks=[]),
            lambda d: d["gates"][0].update(at=["planning.complete"]),
            lambda d: d["gates"][0].update(at=["implement.review"]),
            lambda d: d["gates"][0].update(checks=[]),
            lambda d: d["gates"][0]["checks"][0].update(level="final"),
            lambda d: d["gates"][0]["checks"][0].update(after=["elsewhere"]),
        ]
        validate(policy())
        for change, message in zip(
            mutations_188,
            [
                "extra field",
                "unsupported gate",
                "unsupported gate",
                "checks",
                "final checks",
                "dependency missing",
            ],
            strict=True,
        ):
            data = policy()
            change(data)
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, message):
                validate(data)

    def test_review_no_unexplained_na_duplicates_or_unrun_criteria(self) -> None:
        data: ProjectData = {
            "id": "fixture",
            "gates": [
                {
                    "id": "review",
                    "at": ["implement.review"],
                    "criteria": [
                        {"id": "API", "lens": "system-design", "question": "Compatibility?"}
                    ],
                }
            ],
        }
        node: ContextNode = {"id": "review-task", "stage": "review"}
        task: TaskSelection = {"scope": ["api.py"]}
        for records, message in zip(
            [
                [],
                [{"id": "API", "result": "NOT_APPLICABLE", "evidence": "outside"}],
                [{"id": "API", "result": "NOT_RUN", "evidence": "later"}],
                [{"id": "API", "result": "PASS", "evidence": "file"}] * 2,
            ],
            ["Missing required review", "reason", "discriminator", "duplicate"],
            strict=True,
        ):
            with self.subTest(records=records), self.assertRaisesRegex(ValueError, message):
                evaluate(data, node, task, {"review_checks": records})
        result = evaluate(
            data,
            node,
            task,
            {
                "review_checks": [
                    {
                        "id": "API",
                        "result": "NOT_APPLICABLE",
                        "evidence": "No external consumers in scoped change",
                        "reason": "Internal-only contract",
                    }
                ]
            },
        )
        self.assertEqual("PASS", result[0]["status"])

    def test_empty_rule_groups(self) -> None:
        groups: list[dict[str, list[object]]] = [{}, {"worker": []}, {"coordinator": []}]
        for rules in groups:
            data = validate({"id": "fixture", "rules": rules})
            self.assertEqual([], select_rules(data, process="planning", audience="coordinator"))
            self.assertEqual(
                [], select_rules(data, process="implement", audience="worker", role="implementer")
            )

    def test_extra_inputs_cannot_weaken_command(self) -> None:
        data = policy()
        registered = data["gates"][0]["checks"][0]
        assert registered["kind"] != "observation"
        execution = registered["execution"]
        execution["inputs"] = ["base.txt"]
        validate(data)
        task: TaskSelection = {"scope": ["api.py"]}
        task["required_checks"] = required_checks(data, task)
        command = task["required_checks"][0]
        assert command["kind"] != "observation"
        command["execution"]["inputs"].append("extra.txt")
        check_task(data, task)
        for inputs, message in [
            ([], "missing/changed"),
            (["base.txt", "../outside"], "unsafe relative path"),
            (["base.txt", "extra.txt", "extra.txt"], "duplicate"),
        ]:
            changed = deepcopy(task)
            check = changed["required_checks"][0]
            assert check["kind"] != "observation"
            check["execution"]["inputs"] = inputs
            with self.subTest(inputs=inputs), self.assertRaisesRegex(ValueError, message):
                check_task(data, changed)
