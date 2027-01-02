"""Bind live command receipts to command boundary conditions."""

from __future__ import annotations

import hashlib
import json
import platform
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from factory.checks import factory_check
from factory.checks.command import Execution, matches_execution
from factory.checks.factory_check import file_sha256, make_environment
from factory.database.sqlite.adapter import project_store
from factory.project.profile_rules import trusted_local_checks
from factory.runtime.commands.boundary import CommandConditions, command_conditions
from factory.runtime.commands.verification import is_filtered_make

if TYPE_CHECKING:
    from factory.project.contracts import ProjectData
    from factory.runtime.contracts import ExecutionReceipt


def uses_make_checker(execution: Execution) -> bool:
    return execution.get("runner") == "factory-check" or is_filtered_make(execution)


def check_execution(
    root: Path, profile: ProjectData, check_id: str, execution: Execution
) -> Execution:
    """Resolve the installed receiver's Local default without changing the pinned plan."""
    if "sandbox" in execution:
        return execution
    selected = project_store(root)
    if selected is None or selected.run_id is None or selected.installation.is_source:
        return execution
    registered = trusted_local_checks(profile).get(check_id)
    if registered is None:
        return execution
    if not matches_execution(registered["execution"], execution):
        raise ValueError(f"Local check differs from registered execution: {check_id}")
    return {**execution, "sandbox": "trusted-local"}


@dataclass
class VerificationEnvironment:
    """Fingerprint each launcher once per decision, never across separate commands or reads."""

    root: Path
    _homes: dict[str, str] = field(default_factory=dict, init=False)
    _observed: dict[tuple[Path, str | None, bool, str], CommandConditions] = field(
        default_factory=dict, init=False
    )

    def conditions(
        self, cwd: Path, execution: Execution, *, launcher: str | None
    ) -> CommandConditions:
        checker = uses_make_checker(execution)
        program = "make" if checker else launcher
        sandbox = execution.get("sandbox")
        key = (
            cwd.resolve(),
            program,
            checker,
            json.dumps(sandbox, sort_keys=True) if sandbox else "",
        )
        if key not in self._observed:
            self._observed[key] = command_conditions(
                self.root,
                key[0],
                program,
                env=make_environment() if checker else None,
                checker=checker,
                sandbox=sandbox,
                homes=self._homes,
            )
        return self._observed[key]


def record_environment(
    root: Path, record: ExecutionReceipt, profile: ProjectData
) -> dict[str, str | None]:
    """Record the host and immediate launchers. External tools/services remain unproven."""
    python = platform.python_version()
    environment: dict[str, str | None] = {
        "platform": "-".join((platform.system(), platform.release(), platform.machine())),
        "factory_python": python,
        "python": python,
        "executable": None,
    }
    observed = VerificationEnvironment(root)
    for spec in [record["spec"], *(stage["spec"] for stage in record.get("composite_stages", []))]:
        execution = check_execution(root, profile, spec["id"], spec["execution"])
        if not execution["argv"]:
            continue
        cwd = root / execution["cwd"]
        conditions = observed.conditions(cwd, execution, launcher=execution["argv"][0])
        encoded = json.dumps(conditions, sort_keys=True, separators=(",", ":")).encode()
        environment[f"{spec['id']}:environment_sha256"] = hashlib.sha256(encoded).hexdigest()
        executable = conditions["executable"]
        if spec is record["spec"]:
            environment["executable"] = executable
        environment[f"{spec['id']}:executable"] = executable
        environment[f"{spec['id']}:sha256"] = conditions["executable_sha256"]
        if uses_make_checker(execution):
            runner_sha: str | None
            ready_sha: str | None
            try:
                runner_sha = factory_check.runner_digest(cwd)
                ready_sha = file_sha256(
                    cwd / factory_check.DEVELOPMENT_ENVIRONMENT / ".factory-ready.json"
                )
            except OSError, ValueError:
                runner_sha = ready_sha = None
            environment[f"{spec['id']}:checker_sha256"] = runner_sha
            environment[f"{spec['id']}:prepared_environment_sha256"] = ready_sha
    return environment


def environment_current(root: Path, record: ExecutionReceipt, profile: ProjectData) -> bool:
    # Earlier launcher-only evidence cannot establish the command's environment.
    return record["environment"] == record_environment(root, record, profile)
