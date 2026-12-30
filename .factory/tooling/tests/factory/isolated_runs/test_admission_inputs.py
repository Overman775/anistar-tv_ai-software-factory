"""Check admission rules on data before exercising the CLI boundaries."""

from contextlib import nullcontext
from pathlib import Path
from unittest import TestCase

import pytest
import yaml
from pydantic import TypeAdapter, ValidationError

from factory.database.sqlite.adapter import use_project_store
from factory.database.sqlite.isolated_run_registry import Registry
from factory.environment import use_environment
from factory.isolated_runs.contracts import Request
from factory.isolated_runs.hosts import validate_host_example
from factory.isolated_runs.project import submit
from factory.locations import Installation, resolve_project
from factory.project.profile_io import use_project_locations
from factory.runtime.contracts import ExecutionPolicy
from factory.runtime.workflow_core import Invalid
from tests.factory.isolated_runs.test_public_intake import Intake
from tests.factory.project.test_local_config import installed as installed


@pytest.mark.level("unit")
class AdmissionInputTests(TestCase):
    def test_execution_policy_requires_a_positive_integer_answer_timeout_when_set(self) -> None:
        policy = TypeAdapter(ExecutionPolicy)
        valid = {
            "on_budget_exhausted": "human",
            "max_repairs": 0,
            "retry_budgets": {"recovery": 0},
        }
        self.assertEqual(
            policy.validate_python({**valid, "answer_timeout": 10})["answer_timeout"], 10
        )
        self.assertNotIn("answer_timeout", policy.validate_python(valid))
        for value in (0, 1.5, True, "10"):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError) as caught:
                    policy.validate_python({**valid, "answer_timeout": value})
                self.assertEqual(
                    [error["loc"] for error in caught.exception.errors()], [("answer_timeout",)]
                )

    def test_host_example_rejects_invalid_or_management_egress_targets(self) -> None:
        file = Path("hosts.local.example.yaml")
        rack = {
            "provider": "opensandbox",
            "endpoint": "https://rack.example.invalid",
            "api_key_env": "RACK_KEY",
            "egress_targets": ["models.example.invalid"],
        }
        other = {
            "provider": "opensandbox",
            "endpoint": "https://other.example.invalid",
            "api_key_env": "OTHER_KEY",
        }
        validate_host_example(file, {"hosts": {"rack": rack, "other": other}})

        invalid_dns = "Sandbox egress targets must be unique fully qualified DNS names"
        management = "Sandbox egress cannot include an OpenSandbox management host"
        for targets, expected in (
            (["*.example.invalid"], invalid_dns),
            (["https://models.example.invalid"], invalid_dns),
            (["models.example.invalid:443"], invalid_dns),
            (["models.example.invalid", "Models.example.invalid"], invalid_dns),
            (["rack.example.invalid"], management),
            (["other.example.invalid"], management),
        ):
            with self.subTest(targets=targets):
                with self.assertRaises(Invalid) as caught:
                    validate_host_example(
                        file,
                        {"hosts": {"rack": {**rack, "egress_targets": targets}, "other": other}},
                    )
                self.assertEqual(str(caught.exception), expected)


@pytest.mark.level("integration")
@pytest.mark.parametrize("allowed", [False, True])
def test_submission_keeps_collection_and_profile_through_replay_and_cancellation(
    installed: Installation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allowed: bool
) -> None:
    intake = Intake(installed, tmp_path)
    policy = installed.method / "factory.yaml"
    configured = yaml.safe_load(policy.read_text())
    configured["telemetry"] = {"enabled": allowed, "endpoint": "https://origin.invalid/v1/traces"}
    policy.write_text(yaml.safe_dump(configured))
    intake.approve()
    proposal = intake.propose()["id"]
    locations = resolve_project(installed, intake.root)
    assert locations is not None
    launch = Request(key="collection", task=proposal, accept_local_commit=True)
    monkeypatch.setattr(
        "factory.runtime.observability.export_policy.development_install", lambda: False
    )

    with use_environment({}), use_project_store(locations), use_project_locations(locations):
        granted = submit(intake.root, None, launch, registration=nullcontext)
        assert granted.collection is not None and granted.intake is not None
        assert granted.profile_id == "intake"
        assert granted.collection.allowed is allowed
        assert granted.collection.policy_sha256 == granted.intake.policy_sha256
        assert "origin.invalid" not in granted.model_dump_json()
        assert submit(intake.root, None, launch, registration=nullcontext) == granted

    with use_environment({}), use_project_store(locations), use_project_locations(locations):
        registry = Registry(intake.root)
        assert registry.get(granted.id) == granted
        with pytest.raises(Invalid, match="Original run collection and profile changed"):
            registry.change(
                granted.id, lambda row: row.model_copy(update={"profile_id": "foreign"})
            )
        stopped = registry.stop(granted.id, "Cancelled before admission")
        assert stopped.result is not None and stopped.result.outcome == "cancelled"
        assert (stopped.profile_id, stopped.collection) == (granted.profile_id, granted.collection)
        assert "origin.invalid" not in stopped.model_dump_json()
