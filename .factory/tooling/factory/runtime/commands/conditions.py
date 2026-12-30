"""Bind live command receipts to command boundary conditions."""

from __future__ import annotations

import hashlib
import json
import platform
from pathlib import Path
from typing import TYPE_CHECKING

from factory.checks import factory_check
from factory.checks.command import Execution
from factory.checks.factory_check import file_sha256, make_environment
from factory.runtime.commands.boundary import CommandConditions, command_conditions
from factory.runtime.commands.verification import is_filtered_make

if TYPE_CHECKING:
    from factory.runtime.contracts import ExecutionReceipt


def uses_make_checker(execution: Execution) -> bool:
    return execution.get("runner") == "factory-check" or is_filtered_make(execution)


def verification_conditions(
    root: Path, cwd: Path, execution: Execution, *, launcher: str | None
) -> CommandConditions:
    checker = uses_make_checker(execution)
    return command_conditions(
        root,
        cwd.resolve(),
        "make" if checker else launcher,
        env=make_environment() if checker else None,
        checker=checker,
    )


def record_environment(root: Path, record: ExecutionReceipt) -> dict[str, str | None]:
    """Record the host and immediate launchers. External tools/services remain unproven."""
    python = platform.python_version()
    environment: dict[str, str | None] = {
        "platform": "-".join((platform.system(), platform.release(), platform.machine())),
        "factory_python": python,
        "python": python,
        "executable": None,
    }
    for spec in [record["spec"], *(stage["spec"] for stage in record.get("composite_stages", []))]:
        execution = spec["execution"]
        if not execution["argv"]:
            continue
        cwd = root / execution["cwd"]
        conditions = verification_conditions(root, cwd, execution, launcher=execution["argv"][0])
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


def environment_current(root: Path, record: ExecutionReceipt) -> bool:
    # Earlier launcher-only evidence cannot establish the command's environment.
    return record["environment"] == record_environment(root, record)
