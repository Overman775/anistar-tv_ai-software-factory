"""Command declaration validation; no execution or acceptance policy."""

import re
from pathlib import PurePosixPath
from typing import Annotated, Literal, NotRequired

from pydantic import (
    AfterValidator,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    with_config,
)
from pydantic_core import PydanticCustomError
from typing_extensions import TypedDict

from factory.validation import validation_message

Argument = Annotated[str, StringConstraints(min_length=1, pattern=r"^[^\x00]+$")]
Name = Annotated[str, StringConstraints(min_length=1)]
CommandKind = Literal["tests", "static", "docs", "build", "codegen"]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Execution(TypedDict):
    argv: list[Argument]
    cwd: Argument
    timeout_seconds: Annotated[int, Field(ge=1, le=86400)]
    inputs: NotRequired[list[Name]]
    outputs: NotRequired[list[Name]]
    stages: NotRequired[Annotated[list[Name], Field(min_length=1)]]
    mode: NotRequired[Literal["full", "filtered", "update"]]
    selection_files: NotRequired[Literal[True]]
    result_format: NotRequired[Literal["anistar-quality"]]
    runner: NotRequired[Literal["factory-check"]]


def execution_shape(value: Execution) -> Execution:
    if value.get("runner") == "factory-check" and (
        value["argv"] != ["make", "all"]
        or any(
            key in value
            for key in ("stages", "outputs", "mode", "selection_files", "result_format")
        )
    ):
        raise PydanticCustomError(
            "factory_check_execution", "Factory check execution requires argv [make, all]"
        )
    for field, paths in (
        ("inputs", value.get("inputs", [])),
        ("outputs", value.get("outputs", [])),
        ("stages", value.get("stages", [])),
    ):
        if len(set(paths)) != len(paths):
            raise PydanticCustomError("duplicate_execution_field", f"Duplicate execution {field}")
    if "stages" in value:
        if value["argv"] or value.get("outputs") or value.get("selection_files"):
            raise PydanticCustomError(
                "composite_execution_fields",
                "Composite execution has no independent argv, outputs or test file selection",
            )
    elif not value["argv"]:
        raise PydanticCustomError(
            "empty_execution_argv", "Execution argv needs at least one argument"
        )
    return value


def literal_make_target(value: Execution) -> str | None:
    """Resolve the pinned selector from a local Lab Make test declaration."""
    argv = value["argv"]
    if argv[:2] != ["make", "test"] or value.get("mode") != "filtered":
        return None
    targets = [arg for arg in argv[2:] if arg.startswith("TARGET=")]
    target = targets[0][len("TARGET=") :] if len(targets) == 1 else ""
    file, *parts = target.split("::")
    if (
        not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.py", file)
        or any(part in {"", ".", ".."} for part in file.split("/"))
        or any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.,+\[\]-]*", p) for p in parts)
        or not value.get("selection_files")
        or (PurePosixPath(value["cwd"]) / file).as_posix() not in value.get("inputs", [])
    ):
        raise ValueError(
            "Filtered make test requires one literal TARGET and its exact selection file input"
        )
    return target


CommandExecution = Annotated[Execution, AfterValidator(execution_shape)]
EXECUTION = TypeAdapter[Execution](CommandExecution)


def validate_execution(execution: object) -> Execution:
    """Validate a declared command independently of acceptance coverage."""
    try:
        return EXECUTION.validate_python(execution)
    except ValidationError as exc:
        raise ValueError(validation_message("Invalid execution", exc, EXECUTION)) from None
