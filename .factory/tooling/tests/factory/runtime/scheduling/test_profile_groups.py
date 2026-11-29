"""Grouped YAML is one input format; runtime profiles remain independent and flat."""

from __future__ import annotations

import unittest
from collections.abc import Callable
from copy import deepcopy
from typing import Any

import yaml

from factory.runtime.workflow_config import (
    default_profile,
    expand_profiles,
    improvement_profile,
    load_config,
    validate_settings,
)
from factory.runtime.workflow_core import Invalid
from tests.factory.runtime import workflow_fixture

ROOT = workflow_fixture.ROOT


class ProfileGroupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.raw = yaml.safe_load((ROOT / "factory.yaml").read_text())

    def test_expansion_preserves_named_profiles_and_copies_mutable_policy(self) -> None:
        parsed = validate_settings(self.raw)
        original = deepcopy(parsed)
        profiles, defaults = expand_profiles(parsed)
        self.assertEqual("middle-implementer", defaults["roles/implementer.md"])
        self.assertEqual("terra", profiles["middle-implementer"]["model"])
        self.assertEqual("luna", profiles["junior-implementer"]["model"])
        self.assertEqual("zcode", profiles["middle-implementer-zcode"]["adapter"])
        profiles["middle-implementer"]["capabilities"]["edit"] = False
        profiles["middle-implementer"]["mcp"].clear()
        policy = profiles["middle-implementer"]["escalation"]
        assert policy is not None
        policy["to"] = "human"
        self.assertTrue(profiles["junior-implementer"]["capabilities"]["edit"])
        self.assertTrue(profiles["junior-implementer"]["mcp"])
        self.assertEqual(original, parsed)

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

    def test_inline_profile_uses_role_name_as_default(self) -> None:
        config = load_config(ROOT / "factory.yaml")
        self.assertEqual("reviewer", config["_defaults"]["reviewer"])
        self.assertEqual("middle-implementer", config["_defaults"]["implementer"])
        self.assertEqual("sol", config["profiles"]["reviewer"]["model"])
        self.assertEqual(["reviewer"], config["_roles"]["reviewer"])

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
        self.assertTrue(profiles["tester"]["mcp"])
        groups["reviewer"].pop("capabilities")
        with self.assertRaisesRegex(Invalid, r"capabilities.*required"):
            validate_settings(self.raw)

    def test_process_selections_fall_back_to_role_defaults(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)
        config = load_config(fixture.config_file(lambda c: c.pop("self_improvement", None)))
        self.assertEqual(config["_defaults"]["retro"], improvement_profile(config, "retro"))
        self.assertEqual(
            config["_defaults"]["judge"], improvement_profile(config, "selection_judge")
        )

    def test_single_named_profile_keeps_its_name_without_explicit_default(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)

        def set_custom_profile(data: dict[str, Any]) -> None:
            reviewer = data["agent_workers"]["reviewer"]
            reviewer["profiles"] = {"local-review": {"model": reviewer.pop("model")}}

        path = fixture.config_file(set_custom_profile)
        config = load_config(path)
        self.assertEqual("local-review", default_profile(path, "reviewer"))
        self.assertEqual(["local-review"], config["_roles"]["reviewer"])
        self.assertNotIn("reviewer", config["profiles"])

    def test_inline_implementer_keeps_terminal_escalation(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)

        def use_inline_implementer(data: dict[str, Any]) -> None:
            implementer = data["agent_workers"]["implementer"]
            implementer.update(implementer.pop("profiles")["senior-implementer"])
            implementer.pop("default_profile")

        path = fixture.config_file(use_inline_implementer)
        config = load_config(path)
        self.assertEqual("implementer", config["_defaults"]["implementer"])
        self.assertEqual(
            {"to": "human", "after_failed_attempts": 2},
            config["profiles"]["implementer"]["escalation"],
        )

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
        for change in changes:
            groups = deepcopy(self.raw["agent_workers"])
            change(groups)
            with self.subTest(change=change), self.assertRaises(Invalid):
                expand_profiles(validate_settings({**self.raw, "agent_workers": groups}))
        flat, _ = expand_profiles(validate_settings(self.raw))
        with self.assertRaises(Invalid):
            expand_profiles(validate_settings({**self.raw, "agent_workers": flat}))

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

    def test_unused_model_still_requires_known_adapter(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)
        path = fixture.config_file(lambda _: None)
        data = yaml.safe_load(path.read_text())
        for definition, reason in (
            ({"id": "unused-model"}, r"models.*adapter.*required"),
            ({"id": "unused-model", "adapter": "missing"}, r"models.unused.adapter.*known adapter"),
        ):
            data["models"]["unused"] = definition
            path.write_text(yaml.safe_dump(data))
            with self.subTest(definition=definition):
                with self.assertRaisesRegex(Invalid, reason):
                    load_config(path)
                with self.assertRaisesRegex(Invalid, reason):
                    default_profile(path, "reviewer")

    def test_aliases_for_same_model_id_keep_separate_transports(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)

        def select_acp_alias(data: dict[str, Any]) -> None:
            data["models"]["terra-zcode"] = {**data["models"]["terra"], "adapter": "zcode"}
            data["agent_workers"]["tester"]["model"] = "terra-zcode"

        path = fixture.config_file(select_acp_alias)
        config = load_config(path)
        self.assertEqual("tester", default_profile(path, "tester"))
        self.assertEqual({"id", "effort"}, set(config["models"]["terra"]))
        self.assertEqual(config["models"]["terra"], config["models"]["terra-zcode"])
        native = config["profiles"]["middle-implementer"]
        acp = config["profiles"]["tester"]
        self.assertEqual(("codex", "native"), (native["adapter"], native["runner"]))
        self.assertEqual(
            ("zcode", "acpx", "zcode"), (acp["adapter"], acp["runner"], acp["connection"])
        )

    def test_legacy_variants_and_default_are_rejected(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)
        path = fixture.config_file(lambda _: None)
        original = yaml.safe_load(path.read_text())
        for keys in (("variants",), ("variants", "default"), ("profiles", "default")):
            data = deepcopy(original)
            group = data["agent_workers"]["implementer"]
            choices = group.pop("profiles")
            default = group.pop("default_profile")
            group[keys[0]] = {"implementer": choices[default]}
            if len(keys) == 2:
                group[keys[1]] = "implementer"
            path.write_text(yaml.safe_dump(data))
            with (
                self.subTest(keys=keys),
                self.assertRaisesRegex(Invalid, r"agent_workers.*extra field"),
            ):
                load_config(path)

    def test_unknown_fields_rejected_before_runtime_use(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)
        path = fixture.config_file(lambda c: None)
        original = yaml.safe_load(path.read_text())
        changes: list[Callable[[Any], object]] = [
            lambda c: c.update(routing={"defaults": {}}),
            lambda c: c.update(profiles={}),
            lambda c: c.update(profiles=c.pop("agent_workers")),
            lambda c: c["agent_workers"]["implementer"].update(
                default_profiel="middle-implementer"
            ),
            lambda c: c["agent_workers"]["implementer"]["profiles"]["middle-implementer"].update(
                effort="high"
            ),
            lambda c: c["models"]["terra"].update(efort="high"),
            lambda c: c["adapters"]["codex"].update(runerr="native"),
            lambda c: c["native"].update(max_parallel=99),
            lambda c: c["execution"].update(retries=99),
            lambda c: c["acpx"].update(connections_extra={}),
        ]
        for change in changes:
            data = deepcopy(original)
            change(data)
            path.write_text(yaml.safe_dump(data))
            with self.subTest(change=change), self.assertRaises(Invalid):
                load_config(path)


if __name__ == "__main__":
    unittest.main()
