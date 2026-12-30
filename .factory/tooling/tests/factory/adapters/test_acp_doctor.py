"""Doctor resolves configured executables by the same rules as dispatch."""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from factory.adapters import acpx_adapter
from factory.adapters.acpx_adapter import DoctorConfig, doctor, executable
from factory.cli import main as cli_main
from factory.integrations.acpx import CLIENT_COMMAND, CLIENT_DIRECTORY, client_path
from factory.runtime.workflow_config import validate_settings
from factory.runtime.workflow_core import Invalid
from tests.fixture_bundle import ROOT

_TOOLS = Path(__file__).resolve().parents[3] / "bin"


@pytest.mark.level("integration")
class DoctorTests(unittest.TestCase):
    def test_named_continuation_is_a_strict_connection_opt_in(self) -> None:
        raw = yaml.safe_load((ROOT / "factory.yaml").read_text())
        connection = raw["acpx"]["connections"]["zcode"]
        self.assertNotIn(
            "continuing_session", validate_settings(raw)["acpx"]["connections"]["zcode"]
        )
        connection["continuing_session"] = True
        self.assertIs(
            validate_settings(raw)["acpx"]["connections"]["zcode"]["continuing_session"], True
        )
        connection["continuing_session"] = "true"
        with self.assertRaisesRegex(Invalid, "continuing_session"):
            validate_settings(raw)

    def test_cli_reports_failure_and_selected_route_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config: DoctorConfig = {
                "_path": str(Path(directory) / "factory.yaml"),
                "acpx": {
                    "command": sys.executable,
                    "connections": {
                        "working": {"command": sys.executable, "max_parallel_agents": 1},
                        "missing": {
                            "command": str(Path(directory) / "absent"),
                            "max_parallel_agents": 1,
                        },
                    },
                },
            }
            for args, expected, keys in [
                ([], 1, {"working", "missing"}),
                (["--connection", "working"], 0, {"working"}),
                (["--connection", "missing"], 1, {"missing"}),
            ]:
                output = io.StringIO()
                with (
                    patch.object(
                        sys, "argv", ["adapter", "--workspace", directory, "doctor", *args]
                    ),
                    patch.object(acpx_adapter, "load_config", return_value=config),
                    patch("subprocess.Popen", side_effect=AssertionError("No transport")),
                    redirect_stdout(output),
                ):
                    self.assertEqual(acpx_adapter.main(), expected)
                report = json.loads(output.getvalue())
                self.assertEqual(set(report["connections"]), keys)
                self.assertEqual(bool(report["errors"]), bool(expected))
                self.assertEqual(report["live_handshake"], "NOT_RUN")
            self.assertFalse((Path(directory) / ".factory/memory").exists())
            output = io.StringIO()
            with (
                patch.object(acpx_adapter, "load_config", return_value=config),
                redirect_stdout(output),
            ):
                self.assertEqual(
                    cli_main(["acpx", "--workspace", directory, "doctor", "--json"]), 1
                )
            response = json.loads(output.getvalue())
            self.assertFalse(response["ok"])
            self.assertEqual(response["error"]["code"], "executable_unavailable")
            self.assertEqual(
                response["error"]["message"], "Unavailable ACP executables for missing"
            )

    def test_selected_route_still_requires_client_and_rejects_unknown(self) -> None:
        config: DoctorConfig = {
            "_path": "/unused/factory.yaml",
            "acpx": {
                "command": "/missing/acpx",
                "connections": {"working": {"command": sys.executable, "max_parallel_agents": 1}},
            },
        }
        self.assertIn("acpx", doctor(config, "working")["errors"])
        with self.assertRaisesRegex(ValueError, "Unknown ACP connection"):
            doctor(config, "unknown")

    def test_relative_and_home_paths_match_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "bin" / ("bridge" + Path(sys.executable).suffix)
            binary.parent.mkdir()
            shutil.copy2(sys.executable, binary)
            relative = binary.relative_to(root).as_posix()
            config: DoctorConfig = {
                "_path": str(root / "factory.yaml"),
                "acpx": {
                    "command": relative,
                    "connections": {
                        "local": {"command": relative, "max_parallel_agents": 1},
                        "home": {"command": "~/" + relative, "max_parallel_agents": 1},
                        "missing": {"command": "bin/absent", "max_parallel_agents": 1},
                    },
                },
            }
            with patch.dict(os.environ, {"HOME": str(root), "USERPROFILE": str(root)}):
                result = doctor(config)
                self.assertEqual(result["acpx"], executable(relative, root))
                self.assertEqual(result["connections"]["home"], str(binary.resolve()))
            self.assertEqual(result["connections"]["local"], result["acpx"])
            self.assertIsNone(result["connections"]["missing"])
            self.assertEqual(set(result["errors"]), {"missing"})
            self.assertEqual(result["live_handshake"], "NOT_RUN")

    def test_project_client_ignores_path_and_reports_missing_install(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory ACPX ") as directory:
            root = Path(directory).resolve()
            global_client = client_path(root / "outside")
            global_client.parent.mkdir(parents=True)
            shutil.copy2(sys.executable, global_client)
            factory = root / "project" / ".factory"
            client = client_path(factory / CLIENT_DIRECTORY)
            with patch.dict(os.environ, {"PATH": str(global_client.parent)}):
                with self.assertRaisesRegex(Invalid, "Run integrations install acpx"):
                    executable(CLIENT_COMMAND, factory)
                client.parent.mkdir(parents=True)
                shutil.copy2(sys.executable, client)
                self.assertEqual(executable(CLIENT_COMMAND, factory), str(client))


if __name__ == "__main__":
    unittest.main()
