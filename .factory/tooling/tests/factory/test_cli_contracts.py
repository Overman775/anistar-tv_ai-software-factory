import json
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

import pytest

from factory.cli import main
from factory.cli_contracts import HelpCatalog, validate_catalog, validate_topic


@pytest.mark.level("integration")
class CLIContractTests(unittest.TestCase):
    def read_catalog(self, *path: str) -> HelpCatalog:
        stdout = StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(main(["help", *path, "--json"]), 0)
        return validate_catalog(json.loads(stdout.getvalue()))

    def test_live_catalog_preserves_parser_values(self) -> None:
        catalog = self.read_catalog()
        self.assertEqual(catalog["schema_version"], 1)
        self.assertEqual(catalog["program"], "cli")
        entries = {tuple(command["path"]): command for command in catalog["commands"]}
        revise = entries[("workflow", "revise")]["arguments"]
        self.assertFalse(any("--retry-tests" in argument["flags"] for argument in revise))
        verify = {
            argument["name"]: argument for argument in entries[("workflow", "verify")]["arguments"]
        }
        self.assertEqual(verify["node"]["flags"], [])
        self.assertTrue(verify["node"]["required"])
        self.assertEqual(verify["ticket"]["flags"], ["--ticket"])
        self.assertTrue(verify["ticket"]["required"])
        self.assertIsNone(verify["ticket"]["default"])
        handoff = {
            argument["name"]: argument
            for argument in entries[("workflow", "replace-session")]["arguments"]
        }["task_handoff"]
        self.assertEqual(handoff["flags"], ["--task-handoff"])
        self.assertEqual(handoff["nargs"], 2)
        self.assertEqual(handoff["metavar"], ["TASK", "SUMMARY"])
        self.assertIsNone(handoff["default"])
        setup = {argument["name"]: argument for argument in entries[("setup",)]["arguments"]}
        self.assertEqual(set(setup), {"json"})
        self.assertEqual(setup["json"]["flags"], ["--json"])
        self.assertIsNone(setup["json"]["default"])

    def test_json_help_publishes_error_instead_of_malformed_catalog(self) -> None:
        catalog = self.read_catalog("workflow", "revise")
        invalid = {**catalog, "private_field": "private input"}
        for args in (
            ["help", "workflow", "revise", "--json"],
            ["workflow", "revise", "--help", "--json"],
        ):
            with self.subTest(args=args):
                stdout = StringIO()
                with (
                    patch("factory.cli_help.catalog_document", return_value=invalid),
                    redirect_stdout(stdout),
                ):
                    self.assertEqual(main(args), 1)
                result = json.loads(stdout.getvalue())
                self.assertIs(result["ok"], False)
                self.assertIn("(extra field)", result["error"]["message"])
                self.assertNotIn("private", result["error"]["message"])

    def test_topic_shape_is_closed_and_strict(self) -> None:
        stdout = StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(main(["help", "json", "--json"]), 0)
        topic = validate_topic(json.loads(stdout.getvalue()))
        self.assertEqual(topic["topic"], ["json"])
        self.assertTrue(topic["text"])
