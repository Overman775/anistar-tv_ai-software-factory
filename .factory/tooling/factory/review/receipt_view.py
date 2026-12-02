"""Expose command receipts without sending their private process output."""

from collections.abc import Mapping
from typing import Any

_RAW_OUTPUT = {"stdout_path", "stderr_path", "stdout_excerpt", "stderr_excerpt"}


def command_metadata(command: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in command.items() if key not in _RAW_OUTPUT}


def receipt_metadata(receipt: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(receipt)
    if isinstance(commands := result.get("commands"), list):
        result["commands"] = [command_metadata(command) for command in commands]
    return result


def receipt_map(receipts: Mapping[str, Any]) -> dict[str, Any]:
    return {key: receipt_metadata(value) for key, value in receipts.items()}


def receipt_history(receipts: Mapping[str, Any]) -> dict[str, Any]:
    return {key: [receipt_metadata(item) for item in values] for key, values in receipts.items()}


def mutation_attempt(attempt: Mapping[str, Any]) -> dict[str, Any]:
    if (receipt := attempt.get("result")) is None:
        return dict(attempt)
    return {
        **attempt,
        "result": {
            **receipt,
            "baseline": [command_metadata(item) for item in receipt["baseline"]],
            "mutant": [command_metadata(item) for item in receipt["mutant"]],
        },
    }
