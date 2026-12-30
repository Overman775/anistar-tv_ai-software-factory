"""Grouped YAML is one input format; runtime profiles remain independent and flat."""

from __future__ import annotations

import unittest
from collections.abc import Callable
from copy import deepcopy
from typing import Any

import pytest
import yaml

from factory.runtime.workflow_config import (
    default_profile,
    improvement_profile,
    load_config,
)
from factory.runtime.workflow_core import Invalid
from tests.factory.runtime import workflow_fixture

ROOT = workflow_fixture.ROOT


class ProfileGroupTests(unittest.TestCase):
    @pytest.mark.level("integration")
    def test_inline_profile_uses_role_name_as_default(self) -> None:
        config = load_config(ROOT / "factory.yaml")
        self.assertEqual("reviewer", config["_defaults"]["reviewer"])
        self.assertEqual("middle-implementer", config["_defaults"]["implementer"])
        self.assertEqual("sol", config["profiles"]["reviewer"]["model"])
        self.assertEqual(["reviewer"], config["_roles"]["reviewer"])

    @pytest.mark.level("integration")
    def test_process_selections_fall_back_to_role_defaults(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)
        config = load_config(fixture.config_file(lambda c: c.pop("self_improvement", None)))
        self.assertEqual(config["_defaults"]["retro"], improvement_profile(config, "retro"))
        self.assertEqual(
            config["_defaults"]["judge"], improvement_profile(config, "selection_judge")
        )

    @pytest.mark.level("integration")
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

    @pytest.mark.level("integration")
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

    @pytest.mark.level("integration")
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

    @pytest.mark.level("integration")
    def test_aliases_for_same_model_id_keep_separate_transports(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)

        def select_acp_alias(data: dict[str, Any]) -> None:
            data["models"]["terra-zcode"] = {**data["models"]["terra"], "adapter": "zcode"}
            data["agent_workers"]["judge"]["model"] = "terra-zcode"

        path = fixture.config_file(select_acp_alias)
        config = load_config(path)
        self.assertEqual("judge", default_profile(path, "judge"))
        self.assertEqual({"id", "effort"}, set(config["models"]["terra"]))
        self.assertEqual(config["models"]["terra"], config["models"]["terra-zcode"])
        native = config["profiles"]["middle-implementer"]
        acp = config["profiles"]["judge"]
        self.assertEqual(("codex", "native"), (native["adapter"], native["runner"]))
        self.assertEqual(
            ("zcode", "acpx", "zcode"), (acp["adapter"], acp["runner"], acp["connection"])
        )

    @pytest.mark.level("integration")
    def test_legacy_variants_and_default_are_rejected(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)
        path = fixture.config_file(lambda _: None)
        original = yaml.safe_load(path.read_text())
        for keys in (("variants",),):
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

    @pytest.mark.level("integration")
    def test_unknown_fields_rejected_before_runtime_use(self) -> None:
        fixture = workflow_fixture.WorkflowFixture(self.addCleanup)
        path = fixture.config_file(lambda c: None)
        original = yaml.safe_load(path.read_text())
        changes: list[Callable[[Any], object]] = [lambda c: c.update(routing={"defaults": {}})]
        for change in changes:
            data = deepcopy(original)
            change(data)
            path.write_text(yaml.safe_dump(data))
            with self.subTest(change=change), self.assertRaises(Invalid):
                load_config(path)


if __name__ == "__main__":
    unittest.main()
