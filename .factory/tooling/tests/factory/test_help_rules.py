import unittest

import pytest

from factory.cli_contracts import HelpCatalog, validate_catalog, validate_topic
from factory.cli_topics import collect_command_help, help_details


@pytest.mark.level("unit")
class HelpRulesTests(unittest.TestCase):
    def read_catalog(self) -> HelpCatalog:
        argument = {
            "name": "input",
            "flags": ["--input"],
            "required": False,
            "nargs": None,
            "metavar": None,
            "choices": None,
            "default": None,
            "value_type": None,
            "repeatable": False,
            "description": "input",
        }
        command = {
            "path": ["setup"],
            "usage": "setup",
            "description": "setup",
            "arguments": [argument],
            "group_arguments": [],
            "exclusive_groups": [],
            "subcommands": [],
            "aliases": [],
            "requirements": "none",
            "effects": {"description": "none", "may_write": [], "may_contact_or_run": []},
            "examples": [],
            "supports_dry_run": False,
            "output": {"default": "text", "json": "json"},
        }
        catalog = {"schema_version": 1, "program": "cli", "topics": [], "commands": [command]}
        return validate_catalog(catalog)

    def test_catalog_rejects_versions_and_program_names(self) -> None:
        catalog = self.read_catalog()
        for version in (True, 1.0, "1", 2):
            with (
                self.subTest(version=version),
                self.assertRaisesRegex(ValueError, "schema_version"),
            ):
                validate_catalog({**catalog, "schema_version": version})
        with self.assertRaisesRegex(ValueError, "program"):
            validate_catalog({**catalog, "program": "factory"})

    def test_catalog_rejects_nested_extra_fields_and_coercion(self) -> None:
        catalog = self.read_catalog()
        command = catalog["commands"][0]
        argument = command["arguments"][0]
        bad_arguments = (
            ({"required": "false"}, "required"),
            ({"nargs": True}, "nargs"),
            ({"flags": ("--not-a-list",)}, "flags"),
            ({"default": ["value", object()]}, "default"),
            ({"default": [float("nan")]}, "default"),
            ({"default": [("string",)]}, "default"),
            ({"private_argument_field": "private input"}, r"\(extra field\)"),
        )
        for changes, location in bad_arguments:
            with self.subTest(location=location):
                with self.assertRaisesRegex(ValueError, location) as caught:
                    validate_catalog(
                        {
                            **catalog,
                            "commands": [{**command, "arguments": [{**argument, **changes}]}],
                        }
                    )
                self.assertNotIn("private", str(caught.exception))
        bad_commands = (
            ({"effects": {"description": "", "may_write": []}}, r"effects\.may_contact_or_run"),
            ({"output": {"default": "yaml", "json": "json"}}, r"output\.default"),
            (
                {"group_arguments": [{"path": ["workflow"], "arguments": [], "extra": 1}]},
                r"group_arguments\.0\.\(extra field\)",
            ),
            (
                {"exclusive_groups": [{"required": False, "members": [False]}]},
                r"exclusive_groups\.0\.members\.0",
            ),
        )
        for command_changes, location in bad_commands:
            with self.subTest(location=location), self.assertRaisesRegex(ValueError, location):
                validate_catalog({**catalog, "commands": [{**command, **command_changes}]})

    def test_duplicate_and_missing_help_declarations_name_the_command(self) -> None:
        declaration = ("setup", help_details(("setup",)))
        with self.assertRaisesRegex(ValueError, "Duplicate CLI help declaration for 'setup'"):
            collect_command_help(declaration, declaration)
        with self.assertRaisesRegex(ValueError, "Missing CLI help declaration for 'new leaf'"):
            help_details(("new", "leaf"))

    def test_topic_shape(self) -> None:
        topic = {"schema_version": 1, "topic": ["json"], "text": "JSON help"}
        self.assertEqual(validate_topic(topic), topic)
        with self.assertRaisesRegex(ValueError, r"topic\.0"):
            validate_topic({**topic, "topic": [42]})
        with self.assertRaisesRegex(ValueError, r"\(extra field\)"):
            validate_topic({**topic, "commands": []})
