"""Exercise the same installed graph across four independent project profiles."""

import hashlib
import json
import subprocess
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml

from factory.project.contracts import ProjectCommand
from factory.runtime import graph_inputs
from factory.runtime.workflow_core import Invalid
from tests import CLI
from tests.factory.cli_invocation import invoke_cli
from tests.factory.runtime.workflow_fixture import WorkflowFixture


class ProjectRouteTests(unittest.TestCase):
    @pytest.mark.level("integration")
    def test_project_and_consumer_receipts_on_one_graph(self) -> None:
        surfaces = {"mobile": "mobile/view.dart", "web": "web/app.ts", "backend": "api/service.py"}
        api, guide = "shared/contract.txt", "shared/guide.md"
        signatures = set()
        for profile, change in [*[(k, k) for k in surfaces], ("mixed", "web"), ("mixed", "api")]:
            with self.subTest(profile=profile, change=change):
                f = WorkflowFixture(self.addCleanup)
                chosen = list(surfaces) if profile == "mixed" else [profile]
                checks: list[ProjectCommand] = []
                for key in chosen:
                    file = surfaces[key]
                    for name in (file, api, guide):
                        path = f.root / name
                        path.parent.mkdir(exist_ok=True)
                        path.write_text("stable")
                    inputs = [file, api]
                    checks.append(
                        {
                            "id": key,
                            "level": "slice",
                            "kind": "static",
                            "method": f"Inspect {key} contract",
                            "for": {"paths_any": [file, api]},
                            "execution": {
                                "argv": [
                                    sys.executable,
                                    "-c",
                                    "from pathlib import Path; import sys; assert all(Path(p).read_text() in ('stable','changed') for p in sys.argv[1:]); print('contract checked')",
                                    *inputs,
                                ],
                                "inputs": inputs,
                                "cwd": ".",
                                "timeout_seconds": 10,
                            },
                        }
                    )
                (f.root / "profile.md").write_text(f"{profile} project verification instructions")
                checks.extend(f.verification_commands)
                f.verification_commands = ()
                f.fixture_policy = yaml.safe_dump(
                    {
                        "id": profile,
                        "public_contracts": {api: [guide]},
                        "documents": {"profile-guide": {"path": "profile.md"}},
                        "rules": {"worker": [{"id": "read-guide", "documents": ["profile-guide"]}]},
                        "gates": [
                            {"id": "consumer-checks", "at": ["implement.verify"], "checks": checks}
                        ],
                    }
                )
                config = f.config_file(lambda c: c["execution"].update(workspace="shared"))
                g = deepcopy(f.g)
                g.update(nodes=[], agents={})
                scope = [api, guide] if change == "api" else [surfaces[change]]
                task = g["tasks"]["label"]
                task.update(write_scope=scope, scope=scope, project_check_inputs={})
                plan = graph_inputs.propose(f.root, graph_inputs.PROPOSAL.validate_python(g))

                def call(
                    group: str,
                    *args: str,
                    f: WorkflowFixture = f,
                    config: Path = config,
                ) -> Any:
                    argv = [
                        group,
                        "--workspace",
                        str(f.root),
                        "--config",
                        str(config),
                        *args,
                        "--json",
                    ]
                    if group == "workflow" and (args[0] in {"init", "status", "verify", "accept"}):
                        result = invoke_cli(argv, cwd=Path.cwd())
                    else:
                        result = subprocess.run(
                            [*CLI, *argv], capture_output=True, text=True, check=False
                        )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    return json.loads(result.stdout)["result"]

                call("workflow", "init", plan)
                definitions = f.ledger.read()["definitions"]
                signatures.add(
                    tuple(
                        (key, hashlib.sha256(raw.encode()).hexdigest())
                        for key, raw in sorted(definitions.items())
                    )
                )
                f.start("work-label")
                packet = f.ledger.packet("work-label")
                self.assertIn(
                    f"{profile} project verification instructions",
                    [doc["content"] for doc in packet["instructions"]],
                )
                for name in scope:
                    (f.root / name).write_text("changed")
                offer = (
                    {"code": [scope[0]], "tests": ["behavior"], "docs": [guide]}
                    if change == "api"
                    else {
                        "code": scope,
                        "tests": ["behavior"],
                        "docs_current": "Local client detail",
                    }
                )
                f.ledger.finish("work-label", f.report("work-label", write_result=offer))
                node = "verify-label"
                status = call("workflow", "status")
                ticket = status["verification_tickets"][node]
                self.assertNotIn(node, status["assignment_tickets"])
                expected = set(chosen) if change == "api" else {change}
                verified = call("workflow", "verify", node, "--ticket", ticket)
                self.assertEqual("PASS", verified["outcome"])
                self.assertEqual({"behavior", *expected}, set(verified["receipts"]))
                after_commands = f.ledger.read()
                for key, receipt in verified["receipts"].items():
                    record = after_commands["executions"][receipt]
                    self.assertEqual("PASS", record["status"])
                    if key in surfaces:
                        self.assertTrue({api, surfaces[key]} <= set(record["files"]))
                        self.assertIn(
                            "contract checked",
                            (f.root / record["output"]).read_text(encoding="utf-8"),
                        )
                if change == "api":
                    record = after_commands["executions"][verified["receipts"]["web"]]
                    log = f.root / record["output"]
                    saved = log.read_bytes()
                    log.unlink()
                    with self.assertRaisesRegex(Invalid, "stale engine verification"):
                        f.ledger.verify(node, ticket)
                    self.assertEqual(after_commands, f.ledger.read())
                    log.write_bytes(saved)
                    self.assertEqual(verified, call("workflow", "verify", node, "--ticket", ticket))
                if change == "api":
                    f.start("review-label")
                    f.ledger.finish(
                        "review-label", f.report("review-label", verdict="APPROVE", findings=[])
                    )
                call("workflow", "accept", "accept-label")
                self.assertEqual("done", f.ledger.read()["nodes"]["accept-label"]["status"])
        self.assertEqual(1, len(signatures))
