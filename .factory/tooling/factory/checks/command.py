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


def _sandbox_path(name: str) -> str:
    path = PurePosixPath(name)
    if (
        not path.parts
        or path.is_absolute()
        or str(path) != name
        or any(c in name for c in "\x00\\*?[]")
        or any(part.lower() in {"..", ".git", ".factory"} for part in path.parts)
    ):
        raise PydanticCustomError("sandbox_path", "Expected a literal relative sandbox path")
    return name


SandboxPath = Annotated[Name, AfterValidator(_sandbox_path)]


@with_config(ConfigDict(strict=True, extra="forbid"))
class CommandSandbox(TypedDict, total=False):
    home: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
    home_links: Annotated[dict[SandboxPath, SandboxPath], Field(min_length=1)]
    writable: Annotated[list[SandboxPath], Field(min_length=1)]
    writable_files: Annotated[list[SandboxPath], Field(min_length=1)]
    refresh_input_mtime: Annotated[list[SandboxPath], Field(min_length=1)]
    hide_checkout_and_home: bool
    writable_parents: bool
    local_services: bool
    local_udp: bool
    system_info: Annotated[
        list[Literal["cpu_brand", "cpu_count", "network_interfaces"]], Field(min_length=1)
    ]


def sandbox_paths(options: CommandSandbox) -> list[str]:
    return [
        *options.get("writable", []),
        *options.get("writable_files", []),
        *options.get("home_links", {}),
    ]


type SandboxPolicy = CommandSandbox | Literal["trusted-local"]


def sandbox_shape(options: SandboxPolicy) -> SandboxPolicy:
    if not options:
        raise PydanticCustomError("sandbox_execution", "Expected nonempty sandbox options")
    if isinstance(options, dict):
        if "home_links" in options and "home" not in options:
            raise PydanticCustomError("sandbox_home", "Home links require a prepared home")
        private_paths = [*sandbox_paths(options), *options.get("refresh_input_mtime", [])]
        if "hide_checkout_and_home" in options and not (
            options["hide_checkout_and_home"] and private_paths
        ):
            raise PydanticCustomError(
                "sandbox_path", "Hiding host files requires a private project"
            )
        if "writable_parents" in options and not (
            options["writable_parents"] and options.get("writable")
        ):
            raise PydanticCustomError("sandbox_path", "Parent access requires writable directories")
        if "local_udp" in options and not (options["local_udp"] and options.get("local_services")):
            raise PydanticCustomError("sandbox_services", "Local UDP requires local services")
        if options.get("local_services") is False:
            raise PydanticCustomError("sandbox_services", "Omit local_services to deny network")
        info = options.get("system_info", [])
        if len(info) != len(set(info)):
            raise PydanticCustomError("sandbox_system_info", "Expected distinct system information")
        seen: set[PurePosixPath] = set()
        for name in private_paths:
            path = PurePosixPath(name.casefold())
            if any(path.is_relative_to(p) or p.is_relative_to(path) for p in seen):
                raise PydanticCustomError("sandbox_path", "Expected disjoint private paths")
            seen.add(path)
    return options


CheckSandbox = Annotated[SandboxPolicy, AfterValidator(sandbox_shape)]
Suite = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]*$")]
Suites = Annotated[list[Suite], Field(min_length=1)]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReportFormat(TypedDict):
    root: SandboxPath
    suites: Suites
    tests: NotRequired[Suites]
    aggregate: NotRequired[Suite]


def _report_shape(value: ReportFormat) -> ReportFormat:
    suites = set(value["suites"])
    tests = value.get("tests", [])
    if (
        len(suites) != len(value["suites"])
        or len(tests) != len(set(tests))
        or not set(tests) <= suites
        or ("aggregate" in value and (value["aggregate"] in suites or suites != set(tests)))
    ):
        raise PydanticCustomError(
            "report_suites", "Expected distinct suites, a test subset and a separate test aggregate"
        )
    return value


ResultFormat = Annotated[ReportFormat, AfterValidator(_report_shape)]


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
    result_format: NotRequired[ResultFormat]
    runner: NotRequired[Literal["factory-check"]]
    sandbox: NotRequired[CheckSandbox]


def matches_execution(registered: Execution, candidate: Execution) -> bool:
    """Only stronger input pins may vary between a registration and a task."""
    return {k: v for k, v in candidate.items() if k != "inputs"} == {
        k: v for k, v in registered.items() if k != "inputs"
    } and set(registered.get("inputs", [])) <= set(candidate.get("inputs", []))


def supports_sandbox(value: Execution) -> bool:
    """Only physical, read-only commands can use the registered project policy."""
    return not (
        any(key in value for key in ("runner", "outputs", "stages"))
        or value.get("mode") == "update"
        or (value["argv"][:2] == ["make", "test"] and value.get("mode") == "filtered")
    )


def execution_shape(value: Execution) -> Execution:
    if "result_format" in value and (not supports_sandbox(value) or "selection_files" in value):
        raise PydanticCustomError(
            "report_execution",
            "Structured reports require a physical read-only check without file selection",
        )
    if "sandbox" in value and not supports_sandbox(value):
        raise PydanticCustomError(
            "sandbox_execution", "Sandbox options require a physical read-only project check"
        )
    sandbox = value.get("sandbox")
    if isinstance(sandbox, dict) and not set(sandbox.get("refresh_input_mtime", [])) <= set(
        value.get("inputs", [])
    ):
        raise PydanticCustomError(
            "sandbox_input", "refresh_input_mtime requires declared command inputs"
        )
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
