"""Data-only profile expansion and validation."""

from __future__ import annotations

import re
import unittest
from collections.abc import Callable
from copy import deepcopy
from typing import Any

import pytest
from pydantic import ValidationError

from factory.runtime.workflow_config import (
    FACTORY_CONFIG,
    expand_profiles,
    validate_installed_settings,
    validate_settings,
)
from factory.runtime.workflow_core import Invalid


def fixture_settings() -> dict[str, Any]:
    caps = {"read": True, "edit": True, "commands": True, "web": False}
    raw: dict[str, Any] = {
        "project": "project.yaml",
        "router": "router.md",
        "orchestration": "orchestration.md",
        "execution": {
            "max_repairs": 5,
            "retry_budgets": {"recovery": 1},
            "on_budget_exhausted": "human",
        },
        "native": {"max_parallel_agents": 2},
        "acpx": {
            "command": "acpx",
            "connections": {"zcode": {"command": "zcode", "max_parallel_agents": 2}},
        },
        "adapters": {
            "codex": {
                "instructions": "a.md",
                "worker_instructions": "b.md",
                "harness": "codex",
                "runner": "native",
            },
            "zcode": {
                "instructions": "a.md",
                "worker_instructions": "b.md",
                "harness": "zcode",
                "runner": "acpx",
                "connection": "zcode",
            },
        },
        "models": {
            "terra": {"id": "a", "adapter": "codex"},
            "luna": {"id": "b", "adapter": "zcode"},
            "sol": {"id": "c", "adapter": "codex"},
        },
        "agent_workers": {
            "implementer": {
                "role": "roles/implementer.md",
                "contract": "contracts/implementer.md",
                "capabilities": caps,
                "mcp": ["context7.query-docs"],
                "default_profile": "middle-implementer",
                "profiles": {
                    "middle-implementer": {
                        "model": "terra",
                        "escalation": {"to": "junior-implementer", "after_failed_attempts": 1},
                    },
                    "junior-implementer": {
                        "model": "luna",
                        "escalation": {"to": "human", "after_failed_attempts": 2},
                    },
                },
            },
            "reviewer": {
                "role": "roles/reviewer.md",
                "contract": "contracts/reviewer.md",
                "capabilities": caps,
                "model": "sol",
            },
            "judge": {"capabilities": caps, "mcp": ["context7.query-docs"], "model": "luna"},
        },
    }
    for group in raw["agent_workers"].values():
        group["enforcement"] = "instructions"
    raw["agent_workers"]["reviewer"]["mcp"] = ["context7.query-docs"]
    return raw


class ProfileRuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.raw = fixture_settings()

    @pytest.mark.level("unit")
    def test_active_execution_settings_use_canonical_paths_and_reject_legacy(self) -> None:
        source = self.raw
        source["execution"]["workspace"] = "shared"
        installed = {key: deepcopy(value) for key, value in source.items() if key != "project"}
        installed["source"] = {"kind": "local", "path": "/method"}
        for validate, raw in (
            (validate_settings, source),
            (validate_installed_settings, installed),
        ):
            with self.subTest(validate=validate):
                self.assertEqual("shared", validate(raw)["execution"]["workspace"])
                invalid = deepcopy(raw)
                invalid["execution"]["workspace"] = "invalid"
                with self.assertRaisesRegex(Invalid, r"execution\.workspace:") as error:
                    validate(invalid)
                self.assertNotIn("max_repairs", str(error.exception))
                legacy = deepcopy(raw)
                legacy["execution"].pop("max_repairs")
                legacy["execution"]["retry_budgets"].update(
                    static=1, tests=2, docs=3, review={"feature": 4, "other": 5}
                )
                with self.assertRaisesRegex(Invalid, r"Set execution\.max_repairs"):
                    validate(legacy)
                legacy["execution"]["max_repairs"] = 5
                with self.assertRaisesRegex(Invalid, r"execution\.retry_budgets\.\(extra field\):"):
                    validate(legacy)

    @pytest.mark.level("unit")
    def test_expansion_preserves_named_profiles_and_copies_mutable_policy(self) -> None:
        parsed = validate_settings(self.raw)
        original = deepcopy(parsed)
        profiles, defaults = expand_profiles(parsed)
        self.assertEqual("middle-implementer", defaults["roles/implementer.md"])
        self.assertEqual(
            ("roles/implementer.md", "contracts/implementer.md", "terra", "codex"),
            tuple(
                profiles["middle-implementer"][field]
                for field in ("role", "contract", "model", "adapter")
            ),
        )
        self.assertEqual(
            ("roles/reviewer.md", "contracts/reviewer.md", "sol", "codex"),
            tuple(
                profiles["reviewer"][field] for field in ("role", "contract", "model", "adapter")
            ),
        )
        self.assertEqual("terra", profiles["middle-implementer"]["model"])
        self.assertEqual("luna", profiles["junior-implementer"]["model"])
        self.assertEqual("zcode", profiles["junior-implementer"]["adapter"])
        profiles["middle-implementer"]["capabilities"]["edit"] = False
        profiles["middle-implementer"]["mcp"].clear()
        policy = profiles["middle-implementer"]["escalation"]
        assert policy is not None
        policy["to"] = "reviewer"
        self.assertTrue(profiles["junior-implementer"]["capabilities"]["edit"])
        self.assertTrue(profiles["junior-implementer"]["mcp"])
        self.assertEqual(
            {"to": "human", "after_failed_attempts": 2},
            profiles["junior-implementer"]["escalation"],
        )
        self.assertEqual(original, parsed)

    @pytest.mark.level("unit")
    def test_omitted_paths_preserve_profiles_and_defaults(self) -> None:
        original = deepcopy(self.raw["agent_workers"])
        expected = expand_profiles(validate_settings(self.raw))
        for omitted in (("role", "contract"), ("role",), ("contract",)):
            groups = deepcopy(original)
            for group in groups.values():
                for field in omitted:
                    group.pop(field, None)
            with self.subTest(omitted=omitted):
                self.assertEqual(
                    expected,
                    expand_profiles(validate_settings({**self.raw, "agent_workers": groups})),
                )

    @pytest.mark.level("unit")
    def test_omitted_policy_keeps_runtime_fields_and_independent_tool_lists(self) -> None:
        groups = self.raw["agent_workers"]
        for group in groups.values():
            group.pop("enforcement")
        groups["implementer"].pop("mcp")
        groups["reviewer"].pop("mcp")
        groups["reviewer"]["enforcement"] = "required"
        profiles, _ = expand_profiles(validate_settings(self.raw))
        middle = profiles["middle-implementer"]
        junior = profiles["junior-implementer"]
        self.assertEqual("instructions", middle["enforcement"])
        self.assertEqual("required", profiles["reviewer"]["enforcement"])
        self.assertEqual([], middle["mcp"])
        self.assertEqual([], junior["mcp"])
        middle["mcp"].append("extra.tool")
        self.assertEqual([], junior["mcp"])
        self.assertTrue(profiles["judge"]["mcp"])
        groups["reviewer"].pop("capabilities")
        with self.assertRaisesRegex(Invalid, r"capabilities.*required"):
            validate_settings(self.raw)

    @pytest.mark.level("unit")
    def test_group_boundaries_reject_overrides_duplicates_and_bad_defaults(self) -> None:
        changes: list[Callable[[Any], object]] = [
            lambda g: g["implementer"].pop("default_profile"),
            lambda g: g["implementer"].update(default_profile="reviewer"),
            lambda g: g["implementer"].update(default_profile=[]),
            lambda g: g["implementer"].update(profiles={}),
            lambda g: g["implementer"].update(role=None),
            lambda g: g["implementer"].update(contract=None),
            lambda g: g["implementer"].update(role="roles/reviewer.md"),
            lambda g: g["implementer"].update(contract="contracts/reviewer.md"),
            lambda g: g["implementer"]["profiles"]["middle-implementer"].update(
                capabilities={"edit": False}
            ),
            lambda g: g["implementer"]["profiles"]["middle-implementer"].update(mcp=[]),
            lambda g: g["implementer"]["profiles"]["middle-implementer"].update(
                enforcement="required"
            ),
            lambda g: g["implementer"]["profiles"]["middle-implementer"].update(model=[]),
            lambda g: g["implementer"]["profiles"].update(reviewer={"model": "sol"}),
        ]
        expected = [
            "default_profile is required with multiple profiles",
            "default_profile must name a profile",
            "default_profile: Input should be a valid string",
            "profiles: Dictionary should have at least 1 item",
            "role: Input should be a valid string",
            "contract: Input should be a valid string",
            "Profile group and role/contract must identify the same specialty",
            "Profile group and role/contract must identify the same specialty",
            "profiles.*.(extra field)",
            "profiles.*.(extra field)",
            "profiles.*.(extra field)",
            "model: Input should be a valid string",
            "Invalid or duplicate profile name: reviewer",
        ]
        profiles, defaults = expand_profiles(validate_settings(self.raw))
        self.assertEqual(defaults["roles/implementer.md"], "middle-implementer")
        self.assertEqual(profiles["middle-implementer"]["model"], "terra")
        for index, (change, reason) in enumerate(zip(changes, expected, strict=True)):
            groups = deepcopy(self.raw["agent_workers"])
            change(groups)
            data = {**self.raw, "agent_workers": groups}
            with self.subTest(row=index), self.assertRaisesRegex(Invalid, re.escape(reason)):
                expand_profiles(validate_settings(data))
            if index in (8, 9, 10):
                self.assert_extra_field(data, ("capabilities", "mcp", "enforcement")[index - 8])
        groups = deepcopy(self.raw["agent_workers"])
        groups["implementer"]["profiles"]["human"] = {"model": "sol"}
        with self.assertRaisesRegex(Invalid, "Invalid or duplicate profile name: human"):
            expand_profiles(validate_settings({**self.raw, "agent_workers": groups}))
        flat, _ = expand_profiles(validate_settings(self.raw))
        with self.assertRaises(Invalid):
            expand_profiles(validate_settings({**self.raw, "agent_workers": flat}))

    @pytest.mark.level("unit")
    def test_inline_and_named_fields_are_exclusive(self) -> None:
        changes: list[tuple[Callable[[Any], object], str]] = [
            (lambda g: g["reviewer"].pop("model"), "model is required"),
            (
                lambda g: g["reviewer"].update(default_profile="reviewer"),
                "default_profile requires named profiles",
            ),
            (lambda g: g["implementer"].update(model="sol"), "choose an inline model"),
            (lambda g: g["implementer"].update(escalation=None), "choose an inline model"),
        ]
        for change, message in changes:
            groups = deepcopy(self.raw["agent_workers"])
            change(groups)
            with self.subTest(message=message), self.assertRaisesRegex(Invalid, message):
                expand_profiles(validate_settings({**self.raw, "agent_workers": groups}))

    @pytest.mark.level("unit")
    def test_worker_adapter_overrides_are_rejected_even_when_they_match(self) -> None:
        changes: list[Callable[[Any], object]] = [
            lambda g: g["reviewer"].update(adapter="codex"),
            lambda g: g["implementer"]["profiles"]["middle-implementer"].update(adapter="codex"),
        ]
        for change in changes:
            groups = deepcopy(self.raw["agent_workers"])
            change(groups)
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(Invalid, r"agent_workers.*extra field"),
            ):
                validate_settings({**self.raw, "agent_workers": groups})

    def assert_extra_field(self, data: dict[str, Any], field: str) -> None:
        with self.assertRaises(Invalid):
            validate_settings(data)
        with self.assertRaises(ValidationError) as caught:
            FACTORY_CONFIG.validate_python(data)
        self.assertTrue(
            any(
                error["loc"][-1] == field and error["type"] == "extra_forbidden"
                for error in caught.exception.errors()
            )
        )

    @pytest.mark.level("unit")
    def test_legacy_variants_and_default_are_rejected(self) -> None:
        validate_settings(self.raw)
        for keys in (("variants",), ("variants", "default"), ("profiles", "default")):
            data = deepcopy(self.raw)
            group = data["agent_workers"]["implementer"]
            choices = group.pop("profiles")
            default = group.pop("default_profile")
            group[keys[0]] = {"implementer": choices[default]}
            if len(keys) == 2:
                group[keys[1]] = "implementer"
            for key in keys:
                if key != "profiles":
                    with self.subTest(keys=keys, key=key):
                        self.assert_extra_field(data, key)

    @pytest.mark.level("unit")
    def test_unknown_fields_rejected_before_runtime_use(self) -> None:
        validate_settings(self.raw)
        changes: list[tuple[Callable[[Any], object], str]] = [
            (lambda c: c.update(routing={"defaults": {}}), "routing"),
            (lambda c: c.update(profiles={}), "profiles"),
            (lambda c: c.update(profiles=c.pop("agent_workers")), "profiles"),
            (
                lambda c: c["agent_workers"]["implementer"].update(
                    default_profiel="middle-implementer"
                ),
                "default_profiel",
            ),
            (
                lambda c: c["agent_workers"]["implementer"]["profiles"][
                    "middle-implementer"
                ].update(effort="high"),
                "effort",
            ),
            (lambda c: c["models"]["terra"].update(efort="high"), "efort"),
            (lambda c: c["adapters"]["codex"].update(runerr="native"), "runerr"),
            (lambda c: c["native"].update(max_parallel=99), "max_parallel"),
            (lambda c: c["execution"].update(retries=99), "retries"),
            (lambda c: c["acpx"].update(connections_extra={}), "connections_extra"),
        ]
        for change, field in changes:
            data = deepcopy(self.raw)
            change(data)
            with self.subTest(field=field):
                self.assert_extra_field(data, field)
