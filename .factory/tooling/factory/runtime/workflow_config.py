"""Load and validate factory configuration and freeze runtime dependencies."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from typing import Annotated, Literal, NotRequired, TypedDict

import yaml
from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, with_config

from factory import file_reader

# Direct CLI execution and import-by-path use the same tool modules.
from factory.context import context
from factory.graphs.definition import load as load_definitions
from factory.project.contracts import Policy, Selection
from factory.project.profile_io import (
    fingerprint,
    load_profile,
    parse_yaml,
    safe_path,
    selected_materials,
)
from factory.project.profile_rules import rule_groups
from factory.runtime.contracts import (
    Adapter,
    Alias,
    Capabilities,
    Config,
    EscalationPolicy,
    GraphTopology,
    LockedSource,
    MCPTool,
    Model,
    Node,
    Nonblank,
    Profile,
    ProfileChoice,
    ProfileEnforcement,
    ReviewGrouping,
    ReviewGroupingSource,
    Settings,
    State,
    agent_key,
)
from factory.runtime.observability.configuration import TelemetrySettings
from factory.runtime.scheduling import escalation
from factory.runtime.workflow_core import (
    Invalid,
    acceptance_guard,
    digest,
    relative,
    require,
)
from factory.validation import validation_message


@with_config(ConfigDict(strict=True, extra="forbid"))
class ProfileGroup(TypedDict):
    role: NotRequired[Nonblank]
    contract: NotRequired[Nonblank]
    capabilities: Capabilities
    enforcement: NotRequired[ProfileEnforcement]
    mcp: NotRequired[list[MCPTool]]
    model: NotRequired[Alias]
    escalation: NotRequired[EscalationPolicy | None]
    default_profile: NotRequired[Alias]
    profiles: NotRequired[Annotated[dict[Alias, ProfileChoice], Field(min_length=1)]]


ProfileGroups = Annotated[dict[Alias, ProfileGroup], Field(min_length=1)]


@with_config(ConfigDict(strict=True, extra="forbid"))
class FactoryModel(Model):
    adapter: Alias


@with_config(ConfigDict(strict=True, extra="forbid"))
class FactoryConfig(Settings):
    telemetry: NotRequired[TelemetrySettings]
    logs: NotRequired[TelemetrySettings]
    agent_workers: ProfileGroups
    models: Annotated[dict[Alias, FactoryModel], Field(min_length=1)]


FACTORY_CONFIG = TypeAdapter[FactoryConfig](FactoryConfig)
RUNTIME_CONFIG = TypeAdapter[Config](Config)
REVIEW_GROUPING_SOURCE = TypeAdapter(ReviewGroupingSource)


def instruction_pin(config: Config) -> str:
    """Identify the exact configuration path and its complete set of pinned files."""
    checksum = hashlib.sha256()
    for field in (
        config["_path"],
        *(part for pair in sorted(config["_files"].items()) for part in pair),
    ):
        raw = field.encode("utf-8")
        checksum.update(len(raw).to_bytes(8))
        checksum.update(raw)
    return checksum.hexdigest()


def verify_instruction_pin(config: Config, pin: str) -> None:
    require(
        pin == instruction_pin(config),
        "Config/instructions changed since snapshot; reload instructions",
    )


def execution_model(model: FactoryModel) -> Model:
    """Project the model settings consumed by packets and persisted runs."""
    result: Model = {"id": model["id"]}
    if "effort" in model:
        result["effort"] = model["effort"]
    return result


def _profile_choices(role: str, group: ProfileGroup) -> tuple[dict[str, ProfileChoice], str | None]:
    path = f"agent_workers.{role}"
    if "profiles" in group:
        require(
            "model" not in group and "escalation" not in group,
            f"{path}: choose an inline model or named profiles",
        )
        choices = group["profiles"]
        default = group.get("default_profile")
        require(
            default is not None or len(choices) == 1,
            f"{path}.default_profile is required with multiple profiles",
        )
        require(
            default is None or default in choices, f"{path}.default_profile must name a profile"
        )
        return choices, default

    require("default_profile" not in group, f"{path}.default_profile requires named profiles")
    require("model" in group, f"{path}.model is required for an inline profile")
    inline: ProfileChoice = {"model": group["model"]}
    if "escalation" in group:
        inline["escalation"] = group["escalation"]
    return {role: inline}, None


def expand_profiles(settings: FactoryConfig) -> tuple[dict[str, Profile], dict[str, str]]:
    """Resolve model bindings and emit the flat runtime profile catalog."""
    models = settings["models"]
    for alias, model in models.items():
        require(
            model["adapter"] in settings["adapters"],
            f"models.{alias}.adapter must name a known adapter",
        )
    profiles: dict[str, Profile] = {}
    defaults: dict[str, str] = {}
    for role, group in settings["agent_workers"].items():
        role_path = group.get("role", f"roles/{role}.md")
        contract_path = group.get("contract", f"contracts/{role}.md")
        require(
            role_path == f"roles/{role}.md" and contract_path == f"contracts/{role}.md",
            "Profile group and role/contract must identify the same specialty",
        )
        choices, default = _profile_choices(role, group)
        if default is not None:
            defaults[role_path] = default
        for name, choice in choices.items():
            require(
                name != "human" and name not in profiles,
                f"Invalid or duplicate profile name: {name}",
            )
            model_alias = choice["model"]
            require(
                model_alias in models, f"Profile {name} uses an unknown model alias: {model_alias}"
            )
            profiles[name] = {
                "role": role_path,
                "contract": contract_path,
                "capabilities": group["capabilities"].copy(),
                "enforcement": group.get("enforcement", "instructions"),
                "mcp": list(group.get("mcp", [])),
                "model": model_alias,
                "adapter": models[model_alias]["adapter"],
            }
            if "escalation" in choice:
                profiles[name]["escalation"] = deepcopy(choice["escalation"])
    return profiles, defaults


def _validate_adapters(
    adapters: dict[str, Adapter], limits: dict[str, int], path: Path, files: dict[str, str]
) -> None:
    for adapter in adapters.values():
        if adapter["runner"] == "acpx":
            require(f"acpx:{adapter.get('connection')}" in limits, "Unknown connection")
        else:
            require(adapter["harness"] in {"codex", "claude"}, "Unsupported runner/harness mapping")
            require("connection" not in adapter, "Native adapter cannot have ACP connection")
        for name in (adapter["instructions"], adapter["worker_instructions"]):
            f = relative(path.parent, name)
            require(f.is_file(), f"Missing adapter instruction: {name}")
            files[str(f)] = digest(file_reader.read_bytes(f))


def validate_settings(data: object) -> FactoryConfig:
    try:
        return FACTORY_CONFIG.validate_python(data)
    except ValidationError as exc:
        raise Invalid(
            validation_message("Invalid factory configuration", exc, FACTORY_CONFIG)
        ) from None


def _read_settings(path: Path) -> tuple[FactoryConfig, bytes]:
    if yaml is None:
        raise Invalid("Install .factory/tooling/requirements.txt in a virtualenv")
    raw = file_reader.read_bytes(path)
    try:
        data = parse_yaml(raw)
    except ValueError as exc:
        raise Invalid(f"Invalid factory configuration: {exc}") from exc
    return validate_settings(data), raw


def default_profile(path: str | Path, role: str) -> str:
    """Resolve a route from factory settings without loading project policy."""
    settings, _ = _read_settings(Path(path).resolve())
    profiles, defaults = expand_profiles(settings)
    _, runtime_defaults = acceptance_guard(escalation.routing, profiles, defaults)
    return runtime_defaults[role]


def review_mode(path: Path) -> Literal["auto", "low", "medium", "high"]:
    settings, _ = _read_settings(path)
    return settings.get("review", {}).get("mode", "auto")


def effective_review_grouping(settings: Settings) -> ReviewGrouping:
    defaults: ReviewGrouping = {"max_changed_lines": 3000, "max_files_per_group": 10}
    return settings.get("review", {}).get("grouping", defaults)


def review_grouping(path: Path) -> ReviewGrouping:
    """Resolve the effective Review thresholds for a new run."""
    settings, _ = _read_settings(path)
    return effective_review_grouping(settings)


def _direct_yaml_entry(
    node: yaml.Node | None, key: str
) -> tuple[yaml.ScalarNode, yaml.Node] | None:
    if isinstance(node, yaml.MappingNode):
        for field, value in node.value:
            if (
                isinstance(field, yaml.ScalarNode)
                and field.value == key
                and isinstance(value, yaml.Node)
                and field.end_mark is not None
                and value.start_mark is not None
                and field.end_mark.index <= value.start_mark.index
            ):
                return field, value
    return None


def _threshold_spans(source: str, node: yaml.MappingNode) -> list[tuple[int, int]]:
    spans = []
    for name in ("max_changed_lines", "max_files_per_group"):
        entry = _direct_yaml_entry(node, name)
        value = entry[1] if entry else None
        if not (
            isinstance(value, yaml.ScalarNode)
            and value.tag == "tag:yaml.org,2002:int"
            and value.start_mark is not None
            and value.end_mark is not None
        ):
            return []
        start, end = value.start_mark.index, value.end_mark.index
        if source[start:end] != value.value:
            return []
        spans.append((start, end))
    return sorted(spans)


def _block_entry_span(source: str, start: int, end: int) -> tuple[int, int] | None:
    line_start = source.rfind("\n", 0, start) + 1
    following = source.find("\n", end)
    line_end = len(source) if following < 0 else following + 1
    prefix = source[line_start:start]
    if prefix.strip() or source[end:line_end].strip():
        return None
    # YAML permits dedented comments between children of a block mapping.
    # Keep such comments outside the optional section's removal window.
    for line in source[line_start:line_end].splitlines():
        content = line.lstrip()
        if content.startswith("#") and len(line) - len(content) <= len(prefix):
            return None
    return line_start, line_end


def _flow_entry_span(
    source: str, parent: yaml.MappingNode, key: yaml.ScalarNode, start: int, end: int
) -> tuple[int, int] | None:
    index = next(i for i, (field, _value) in enumerate(parent.value) if field is key)
    if index + 1 < len(parent.value):
        following = parent.value[index + 1][0].start_mark
        if following is not None and re.fullmatch(r"\s*,\s*", source[end : following.index]):
            return start, following.index
        return None
    if index:
        previous = parent.value[index - 1][1].end_mark
        if previous is not None and re.fullmatch(r"\s*,\s*", source[previous.index : start]):
            return previous.index, end
        return None
    return start, end


def _without_entry(
    source: str, parent: yaml.MappingNode, key: yaml.ScalarNode, end: int
) -> bytes | None:
    if key.start_mark is None:
        return None
    start = key.start_mark.index
    span = (
        _flow_entry_span(source, parent, key, start, end)
        if parent.flow_style
        else _block_entry_span(source, start, end)
    )
    if span is None:
        return None
    return (source[: span[0]] + source[span[1] :]).encode("utf-8")


def _omit_review_wrapper(
    source: str, review: yaml.MappingNode, key: yaml.ScalarNode, child: yaml.ScalarNode, end: int
) -> int | None:
    if len(review.value) != 1 or key.end_mark is None or child.start_mark is None:
        return None
    opening = source[key.end_mark.index : child.start_mark.index]
    if not review.flow_style:
        return end if re.fullmatch(r":\s*", opening) else None
    if (
        review.end_mark is not None
        and re.fullmatch(r":\s*\{\s*", opening)
        and re.fullmatch(r"\s*\}", source[end : review.end_mark.index])
    ):
        return review.end_mark.index
    return None


def _grouping_projections(raw: bytes) -> tuple[bytes, list[bytes]]:
    """Mask integer values and project removal of this one optional YAML entry."""
    try:
        source = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw, []
    document = yaml.compose(source, Loader=yaml.SafeLoader)
    review_entry = _direct_yaml_entry(document, "review")
    if review_entry is None or not isinstance(document, yaml.MappingNode):
        return raw, []
    review_key, review = review_entry
    grouping_entry = _direct_yaml_entry(review, "grouping")
    if grouping_entry is None or not isinstance(review, yaml.MappingNode):
        return raw, []
    grouping_key, grouping = grouping_entry
    if not isinstance(grouping, yaml.MappingNode) or not (
        spans := _threshold_spans(source, grouping)
    ):
        return raw, []
    end = grouping.end_mark.index if grouping.flow_style and grouping.end_mark else spans[-1][1]
    projections = []
    if without := _without_entry(source, review, grouping_key, end):
        projections.append(without)
    wrapper_end = _omit_review_wrapper(source, review, review_key, grouping_key, end)
    if wrapper_end is not None and (
        without := _without_entry(source, document, review_key, wrapper_end)
    ):
        projections.append(without)

    # A NUL cannot appear literally in valid YAML.
    masked = source
    for start, stop in reversed(spans):
        masked = masked[:start] + "\0" + masked[stop:]
    return masked.encode("utf-8"), projections


def review_config_fingerprint(settings: FactoryConfig, raw: bytes) -> ReviewGroupingSource:
    data = dict(settings)
    review = dict(settings.get("review", {}))
    without_section: list[bytes] = []
    if review.pop("grouping", None) is not None:
        raw, without_section = _grouping_projections(raw)
    if review:
        data["review"] = review
    else:
        data.pop("review", None)
    # Parsed settings also detect value changes propagated through YAML aliases.
    return {
        "values": fingerprint([digest(raw), data]),
        "without_section": [
            fingerprint([digest(candidate), data]) for candidate in without_section
        ],
    }


def factory_without_grouping(path: Path) -> ReviewGroupingSource:
    settings, raw = _read_settings(path)
    return review_config_fingerprint(settings, raw)


def validate_review_grouping_source(value: object) -> ReviewGroupingSource:
    try:
        return REVIEW_GROUPING_SOURCE.validate_python(value)
    except ValidationError as exc:
        raise Invalid(
            validation_message(
                "Invalid accepted Review grouping source", exc, REVIEW_GROUPING_SOURCE
            )
        ) from None


def matches_factory_grouping_source(
    accepted: ReviewGroupingSource, current: ReviewGroupingSource
) -> bool:
    return (
        accepted["values"] == current["values"]
        or accepted["values"] in current["without_section"]
        or current["values"] in accepted["without_section"]
    )


def improvement_profile(config: Config, purpose: Literal["retro", "selection_judge"]) -> str:
    """Select the parent-process worker; the child Implement owns its own defaults."""
    role = "judge" if purpose == "selection_judge" else "retro"
    overrides = config.get("self_improvement", {})
    name = overrides.get(purpose) or config["_defaults"].get(role)
    if name is None or name not in config["_roles"].get(role, []):
        raise Invalid(f"Missing {role} worker profile for {purpose}: {name}")
    return name


def worker_limits(settings: Settings) -> dict[str, int]:
    limits = {"native": settings["native"]["max_parallel_agents"]}
    endpoints = set()
    if "acpx" in settings:
        for name, conn in settings["acpx"]["connections"].items():
            endpoint = (conn["command"], *conn.get("args", []))
            require(
                endpoint not in endpoints,
                "Duplicate backend alias; use one shared connection pool",
            )
            endpoints.add(endpoint)
            limits[f"acpx:{name}"] = conn["max_parallel_agents"]
    return limits


def load_worker_limits(path: Path) -> dict[str, int]:
    settings, _ = _read_settings(path)
    return worker_limits(settings)


def load_config(path: str | Path, *, policy: Policy | None = None) -> Config:
    path = Path(path).resolve()
    settings, raw = _read_settings(path)
    profiles, defaults = expand_profiles(settings)
    models = {name: execution_model(model) for name, model in settings["models"].items()}
    if "orchestrator" in settings:
        require(settings["orchestrator"]["model"] in models, "Unknown orchestrator model alias")
    files = {str(path): digest(raw)}
    if policy is None:
        policy = acceptance_guard(
            load_profile, acceptance_guard(safe_path, path.parent, settings["project"])
        )
        user = relative(path.parent, "memory/USER.md")
        if user.is_file():
            files[str(user)] = digest(file_reader.read_bytes(user))
    require(relative(path.parent, settings["router"]).is_file(), "Missing router policy")
    require(
        relative(path.parent, settings["orchestration"]).is_file(), "Missing orchestration policy"
    )
    limits = worker_limits(settings)

    files.update(policy["files"])
    adapters = settings["adapters"]
    _validate_adapters(adapters, limits, path, files)
    for p in profiles.values():
        require(p["capabilities"]["read"], "Profiles must read assigned instructions")
        for name in (p["role"], p["contract"]):
            f = relative(path.parent, name)
            require(f.is_file(), f"Missing role/contract: {name}")
            files[str(f)] = digest(file_reader.read_bytes(f))
        adapter = adapters[p["adapter"]]
        p["worker_instructions"] = adapter["worker_instructions"]
        p["harness"] = adapter["harness"]
        p["runner"] = adapter["runner"]
        if "connection" in adapter:
            p["connection"] = adapter["connection"]
    for name in (settings["orchestration"], settings["router"]):
        file = relative(path.parent, name)
        files[str(file)] = digest(file_reader.read_bytes(file))

    roles, runtime_defaults = acceptance_guard(escalation.routing, profiles, defaults)
    result = {
        **{key: value for key, value in settings.items() if key not in {"agent_workers", "models"}},
        "models": models,
        "profiles": profiles,
        "routing": {"defaults": defaults},
        "_roles": roles,
        "_defaults": runtime_defaults,
        "_project": policy,
        "_path": str(path),
        "_review_config_without_grouping": review_config_fingerprint(settings, raw),
        "_documents": {},
        "_files": files,
        "_limits": limits,
    }
    try:
        c = RUNTIME_CONFIG.validate_python(result)
    except ValidationError as exc:
        raise Invalid(
            validation_message("Invalid runtime configuration", exc, RUNTIME_CONFIG)
        ) from None
    files = c["_files"]
    definitions = acceptance_guard(load_definitions, path.parent / "graphs", "implement")
    for name, definition in definitions.items():
        files[str(path.parent / "graphs" / f"{name}.yaml")] = digest(definition.encode())
    dependencies: set[Path] = set()
    for relative_path in (
        "skills/factory-implement/SKILL.md",
        "roles/orchestrator.md",
        "workflow/README.md",
        "contracts/common/agent-checkpoint.md",
        "skills/factory-implement/references/execution-source-contract.md",
        "contracts/orchestrator.md",
        "contracts/common/communication.md",
        "contracts/common/project-policy.md",
        "gates/common/verification-rules.md",
        "gates/skills/implement.md",
        "gates/skills/planning/gate.md",
        "gates/skills/decompose/gate.md",
        "gates/skills/code-review/gate.md",
        "contracts/common/review-findings.md",
        "tooling/bin/cli",
        "tooling/bin/cli.cmd",
        "tooling/bootstrap.py",
        "tooling/factory/planning/validate_plan.py",
        "tooling/factory/runtime/reports/acceptance.py",
        "tooling/factory/runtime/workflow.py",
        "tooling/factory/runtime/workflow_core.py",
        "tooling/factory/runtime/workflow_sources.py",
        "tooling/factory/runtime/workflow_config.py",
        "tooling/factory/runtime/workflow_graph.py",
        "tooling/factory/checks/command.py",
        "tooling/factory/runtime/scheduling/assignment.py",
        "tooling/factory/runtime/commands/process.py",
        "tooling/factory/runtime/reports/review_findings.py",
        "tooling/factory/runtime/scheduling/escalation.py",
        "tooling/factory/runtime/reports/transition_gates.py",
        "tooling/factory/gates/gate_contract.py",
        "tooling/factory/gates/catalog.py",
        "tooling/factory/runtime/scheduling/escalation_policy.py",
        "tooling/factory/adapters/acpx_adapter.py",
        "tooling/factory/decisions/decision_contract.py",
        "contracts/common/decisions.md",
        "tooling/factory/project/profile_rules.py",
        "tooling/factory/project/profile_io.py",
        "tooling/factory/project/project.py",
        "tooling/factory/planning/validate_plan.py",
        "tooling/factory/planning/plan_document.py",
        "tooling/factory/planning/plan_rules.py",
        "tooling/factory/planning/plan_revision.py",
    ):
        contract = relative(path.parent, relative_path)
        require(contract.is_file(), f"Missing factory dependency: {relative_path}")
        dependencies.add(contract)
    for reference in (path.parent / "skills/factory-implement/references").glob("*.md"):
        dependencies.add(relative(path.parent, reference.relative_to(path.parent).as_posix()))
    for module in (path.parent / "tooling/factory").rglob("*.py"):
        dependencies.add(relative(path.parent, module.relative_to(path.parent).as_posix()))
    for rel in context.factory_files(c):
        file = relative(path.parent, rel)
        require(file.is_file(), f"Missing context dependency: {rel}")
        dependencies.add(file)
    for dependency in dependencies:
        if str(dependency) not in files:
            files[str(dependency)] = digest(file_reader.read_bytes(dependency))
    _capture_config_documents(c)
    return c


def check_capabilities(profile: Profile, node: Node | None = None) -> None:
    require(
        profile["enforcement"] == "instructions",
        "BLOCKED_CAPABILITIES: generic adapter cannot enforce required tool isolation",
    )
    if node:
        require(
            not node.get("owns") or profile["capabilities"]["edit"],
            "Profile forbids edits",
        )
        require(
            "project-checks" not in node.get("resources", [])
            or profile["capabilities"]["commands"]
            or node["stage"] == "review",
            "Profile forbids project commands",
        )


def _decompose_command_files(config: Config) -> tuple[set[str], set[str]]:
    policy = config["_project"]
    workspace = Path(policy["workspace"])
    scripts = set()
    inputs: set[str] = set()
    for gate in policy["data"].get("gates", []):
        if "decompose.complete" not in gate["at"]:
            continue
        for check in gate["checks"]:
            if check["kind"] != "observation":
                execution = check["execution"]
                scripts.add(str(workspace / execution["argv"][1]))
                inputs.update(str(workspace / name) for name in execution["inputs"])
    return scripts, inputs - scripts


def _factory_instruction_paths(config: Config) -> set[str]:
    root = Path(config["_path"]).parent
    configured = {config["router"], config["orchestration"]}
    for adapter in config["adapters"].values():
        configured.update((adapter["instructions"], adapter["worker_instructions"]))
    for profile in config["profiles"].values():
        configured.update((profile["role"], profile["contract"]))
    return {str(root / name) for name in configured}


def document_paths(config: Config) -> set[str]:
    """Identify prose by configured purpose and project policy by its composed inventory."""
    root = Path(config["_path"]).parent
    gate_scripts, _ = _decompose_command_files(config)
    executable = (
        gate_scripts
        | {p for p in config["_files"] if Path(p).suffix.lower() in {".py", ".sh", ".cmd"}}
        | {config["_path"], str(root / "tooling/requirements.txt")}
    )
    return (
        (
            config["_project"]["files"].keys()
            | _factory_instruction_paths(config)
            | {path for path in config["_files"] if Path(path).suffix.lower() == ".md"}
        )
        - executable
        - set(config.get("_binary_dependencies", []))
    )


def _capture_config_documents(config: Config) -> None:
    contents = config["_documents"]
    _, auxiliary = _decompose_command_files(config)
    policy = config["_project"]
    policy_root = Path(policy["path"]).parent
    declared = (
        {
            str(policy_root / rule["file"])
            for rules in rule_groups(policy["data"]).values()
            for rule in rules
            if "file" in rule
        }
        | {policy["path"]}
        | _factory_instruction_paths(config)
    )
    optional_text = auxiliary - declared
    paths = document_paths(config) | config.get("_project_documents", {}).keys()
    for path in sorted(paths - contents.keys()):
        raw = acceptance_guard(context.accepted_bytes, config, Path(path))
        if path in optional_text and (not _is_utf8(raw) or b"\0" in raw):
            config.setdefault("_binary_dependencies", []).append(path)
        else:
            contents[path] = raw.decode("utf-8")


def _is_utf8(raw: bytes) -> bool:
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def verify_runtime_file(config: Config, path: str, expected: str) -> None:
    file = Path(path)
    require(file.is_file(), "Executable configuration/tooling drift; reconcile explicitly")
    if digest(file_reader.read_bytes(file)) != expected:
        original = config.get("_review_config_without_grouping")
        require(
            path == config["_path"]
            and original is not None
            and matches_factory_grouping_source(original, factory_without_grouping(file)),
            "Executable configuration/tooling drift; reconcile explicitly",
        )


def check_config(state: State) -> None:
    config = state["config"]
    documents = document_paths(config)
    graph_dir = Path(config["_path"]).parent / "graphs"
    pinned = {str(graph_dir / f"{name}.yaml"): raw for name, raw in state["definitions"].items()}
    for path, expected in config["_files"].items():
        if path in pinned:
            require(
                digest(pinned[path].encode()) == expected,
                "Workflow definition changed during intake",
            )
        elif path in documents:
            require(path in config["_documents"], "Missing accepted document in graph state")
            acceptance_guard(context.accepted_bytes, config, Path(path))
        else:
            verify_runtime_file(config, path, expected)
    for path in config.get("_project_documents", {}):
        require(path in config["_documents"], "Missing accepted project document in graph state")
        acceptance_guard(context.accepted_bytes, config, Path(path))


def graph_selections(graph: GraphTopology) -> Iterator[Selection]:
    scope = sorted({p for t in graph["tasks"].values() for p in t["scope"]})
    yield dict(process="implement", audience="coordinator", scope=scope)
    for node in graph["nodes"]:
        if node["stage"] != "accept":
            yield dict(
                process="implement",
                audience="worker",
                stage=node["stage"],
                role=graph["agents"][agent_key(node)]["role"],
                scope=graph["tasks"][node["task"]]["scope"],
            )


def freeze_project(config: Config, graph: GraphTopology, workspace: str | Path) -> Config:
    """Retain accepted documents and capture newly assigned reading."""
    result = deepcopy(config)
    _capture_config_documents(result)
    contents = result["_documents"]
    hashes = result.setdefault("_project_documents", {})
    policy = result["_project"]
    documents = document_paths(result)
    paths = {
        str(file)
        for selection in graph_selections(graph)
        for file, _ in acceptance_guard(
            selected_materials,
            policy,
            workspace,
            resolve=lambda root, rel: context.accepted_path(result, root, rel),
            **selection,
        )
    }
    paths.update(
        str(acceptance_guard(context.accepted_path, result, workspace, document["path"]))
        for document in policy["data"].get("documents", {}).values()
        if document.get("category") == "definition-of-done"
    )
    paths.add(str(acceptance_guard(context.accepted_path, result, workspace, "AGENTS.md")))
    for name in {p for node in graph["nodes"] for p in node.get("read", [])}:
        file = acceptance_guard(context.accepted_path, result, workspace, name, exists=False)
        if str(file) in contents or file.is_file():
            paths.add(str(file))
    executable = result["_files"].keys() - documents
    for path in sorted(paths - contents.keys() - executable):
        raw = file_reader.read_bytes(Path(path))
        hashes[path], contents[path] = digest(raw), raw.decode("utf-8")
    return result


def reconcile_source_documents(
    config: Config,
    workspace: str | Path,
    sources: dict[str, LockedSource],
    *,
    refresh: bool = False,
) -> None:
    """A document used as both approved source and instruction has one accepted text."""
    contents = config["_documents"]
    for source in sources.values():
        if not source.get("path"):
            continue
        path = str(Path(workspace) / source["path"])
        if path not in contents or contents[path] == source["snapshot"]:
            continue
        require(
            refresh
            and path not in config["_project"]["files"]
            and (path not in config["_files"] or path in document_paths(config)),
            "Accepted source and instruction snapshots differ",
        )
        contents[path] = source["snapshot"]
        for inventory in (config["_files"], config.get("_project_documents", {})):
            if path in inventory:
                inventory[path] = source["content_hash"]


def pool(config: Config, profile: str) -> str:
    p = config["profiles"][profile]
    return "native" if p["runner"] == "native" else "acpx:" + p["connection"]
