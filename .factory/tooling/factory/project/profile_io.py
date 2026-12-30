"""Load local declarative profiles; resolve files and preserve exact provenance."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, NotRequired, Unpack, cast

import yaml
from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, with_config
from typing_extensions import TypedDict

from factory import file_reader
from factory.decisions.decision_contract import DefinitionData
from factory.locations import Installation, ProjectLocations, resolve_project, resolve_runtime
from factory.paths import FACTORY_ROOT
from factory.project.contracts import (
    AcceptedDocument,
    Gate,
    MaterialEntry,
    Policy,
    ProjectData,
    Rule,
    Selection,
    Snapshot,
)
from factory.project.profile_rules import (
    document_paths,
    local_policy_files,
    relative,
    require,
    rule_groups,
    select_rules,
    validate,
)
from factory.validation import validation_message


@with_config(ConfigDict(strict=True, extra="forbid", defer_build=True))
class ProfileManifest(ProjectData):
    gate_files: NotRequired[list[str]]
    decision_files: NotRequired[list[str]]


@with_config(ConfigDict(strict=True, extra="forbid", defer_build=True))
class GateFile(TypedDict):
    gates: Annotated[list[Gate], Field(min_length=1)]


@with_config(ConfigDict(strict=True, extra="forbid", defer_build=True))
class DecisionFile(TypedDict):
    decisions: Annotated[list[DefinitionData], Field(min_length=1)]


PROFILE_MANIFEST = TypeAdapter[ProfileManifest](ProfileManifest)
GATE_FILE = TypeAdapter[GateFile](GateFile)
DECISION_FILE = TypeAdapter[DecisionFile](DecisionFile)
SNAPSHOT = TypeAdapter[Snapshot](Snapshot)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprint(value: object) -> str:
    return sha(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    )


def safe_path(root: str | Path, rel: str, *, exists: bool = True) -> Path:
    relative(rel)
    root = Path(root).resolve()
    file = root / rel
    require(file.resolve().is_relative_to(root), f"path escapes root: {rel}")
    require(
        not any(
            (root / Path(*Path(rel).parts[:i])).is_symlink()
            for i in range(1, len(Path(rel).parts) + 1)
        ),
        f"symlink path: {rel}",
    )
    if exists:
        require(file.is_file(), f"missing file: {rel}")
    return file


def project_path(root: str | Path, rel: str) -> Path:
    """Check the declared spelling even on case-insensitive filesystems."""
    file = safe_path(root, rel, exists=False)
    parent = Path(root).resolve()
    for part in Path(rel).parts:
        folded = unicodedata.normalize("NFC", part).casefold()
        aliases = [
            entry.name
            for entry in parent.iterdir()
            if unicodedata.normalize("NFC", entry.name).casefold() == folded
        ]
        require(aliases, f"missing file: {rel}")
        require(aliases == [part], f"project path has a case or Unicode alias: {rel}")
        parent /= part
    require(file.is_file(), f"missing file: {rel}")
    return file


def parse_yaml(data: str | bytes) -> Any:
    class UniqueLoader(yaml.SafeLoader):
        pass

    def mapping(
        loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False
    ) -> dict[str, Any]:
        result = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if not (isinstance(key, str) and key not in result):
                raise ValueError("Project policy: " + f"duplicate/invalid YAML key: {key}")
            result[key] = loader.construct_object(value_node, deep=deep)
        return result

    UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    try:
        return yaml.load(data, Loader=UniqueLoader)  # noqa: S506  # SafeLoader with duplicate-key rejection.
    except yaml.YAMLError as exc:
        raise ValueError(f"Project policy: invalid YAML: {exc}") from exc


def compose_profile(
    raw: str | bytes, read_definition: Callable[[str], str | bytes], *, connected: bool = False
) -> tuple[ProjectData, list[str]]:
    """Resolve explicit definition files, then validate the combined policy.

    Reader owns storage (checkout, pinned snapshot or accepted Git tree).
    Bundles cannot include files or override unrelated profile fields.
    """
    try:
        data = PROFILE_MANIFEST.validate_python(parse_yaml(raw))
    except ValidationError as exc:
        raise ValueError(validation_message("Project policy", exc, PROFILE_MANIFEST)) from None
    if connected:
        require("factory" in data, "missing factory selector (expected current)")
    gate_files = data.pop("gate_files", None)
    decision_files = data.pop("decision_files", None)
    paths = [*(gate_files or []), *(decision_files or [])]
    require(len(set(paths)) == len(paths), "duplicate definition file")
    for rel in paths:
        relative(rel)
    if gate_files is not None:
        require("gates" not in data, "choose gate_files or inline gates")
        try:
            data["gates"] = [
                gate
                for rel in gate_files
                for gate in GATE_FILE.validate_python(parse_yaml(read_definition(rel)))["gates"]
            ]
        except ValidationError as exc:
            raise ValueError(validation_message("Project gates", exc, GATE_FILE)) from None
    if decision_files is not None:
        require("decisions" not in data, "choose decision_files or inline decisions")
        try:
            data["decisions"] = [
                decision
                for rel in decision_files
                for decision in DECISION_FILE.validate_python(parse_yaml(read_definition(rel)))[
                    "decisions"
                ]
            ]
        except ValidationError as exc:
            raise ValueError(validation_message("Project decisions", exc, DECISION_FILE)) from None
    return validate(data), paths


_bound_project: ContextVar[ProjectLocations | None] = ContextVar("bound_project", default=None)
_detached_project: ContextVar[tuple[Installation, Path] | None] = ContextVar(
    "detached_project", default=None
)


@contextmanager
def use_detached_project(installation: Installation, workspace: Path) -> Iterator[None]:
    """Use the qualified mounted method for one detached checkout."""
    require(_bound_project.get() is None, "Conflicting project location binding")
    require(
        not installation.is_source and workspace.resolve(strict=True) == workspace,
        "Invalid detached project selection",
    )
    selection = (installation, workspace)
    require(_detached_project.get() in (None, selection), "Conflicting detached project binding")
    with _detached_project.set(selection):
        yield


def selected_config_project(
    workspace: str | Path | None = None,
) -> tuple[Installation, Path] | None:
    bound = bound_project_locations(workspace)
    if bound is not None:
        return bound.installation, bound.workspace.root.directory
    return detached_config_project(workspace)


def detached_config_project(
    workspace: str | Path | None = None,
) -> tuple[Installation, Path] | None:
    selected = _detached_project.get()
    if selected is not None and workspace is not None:
        require(
            Path(workspace).resolve() == selected[1], "Workspace differs from detached checkout"
        )
    return selected


@contextmanager
def _bind_verified_project(locations: ProjectLocations) -> Iterator[None]:
    """Carry the result of the caller's physical checkout verification."""
    require(_detached_project.get() is None, "Conflicting detached project binding")
    require(_bound_project.get() in (None, locations), "Conflicting project location binding")
    with _bound_project.set(locations):
        yield


@contextmanager
def use_project_locations(locations: ProjectLocations) -> Iterator[None]:
    """Carry one validated checkout/installation through command-internal callbacks."""
    require(_detached_project.get() is None, "Conflicting detached project binding")
    controller = locations.project.checkout.root.directory
    active = resolve_project(locations.installation, controller)
    require(active is not None and active.project == locations.project, "Project binding changed")
    assert active is not None
    if locations.run_id is not None:
        active = resolve_runtime(active, locations.workspace.root.directory, locations.run_id)
    require(active == locations, "Project location selection changed")
    with _bind_verified_project(locations):
        yield


def bound_project_locations(workspace: str | Path | None = None) -> ProjectLocations | None:
    locations = _bound_project.get()
    if locations is not None and workspace is not None:
        require(
            Path(workspace).resolve() == locations.workspace.root.directory,
            "Workspace differs from the bound project checkout",
        )
    return locations


def configured_profile(config: str | Path) -> Path:
    """Resolve an explicit source/development profile reference."""
    config = Path(config).absolute()
    settings = parse_yaml(file_reader.read_bytes(config))
    require(isinstance(settings, dict), "factory settings must be a mapping")
    return safe_path(config.parent, settings.get("project"))


def configured_policy(
    config: str | Path,
    workspace: str | Path | None = None,
    *,
    installation: Installation | None = None,
) -> Policy:
    """Resolve the same profile for every consumer of the selected composition."""
    selected = selected_config_project(workspace)
    if selected is not None:
        require(installation in (None, selected[0]), "Conflicting project installation")
        installation, workspace = selected
    if installation is None or installation.is_source:
        return load_profile(configured_profile(config))
    require(
        Path(config).absolute() == installation.method / "factory.yaml",
        "use the selected method settings",
    )
    require(workspace is not None, "select an explicit project checkout")
    assert workspace is not None
    return load_installed_profile(installation, workspace)


def load_installed_profile(installation: Installation, workspace: str | Path) -> Policy:
    """Read the project policy of an explicitly selected installed checkout."""
    manifest = project_path(workspace, ".factory/project.yaml")
    return load_profile(
        manifest,
        workspace_root=workspace,
        connected=True,
        resolve=project_path,
        method_root=installation.method,
    )


def profile_workspace(path: str | Path) -> Path:
    """Installed profiles belong to the nearest .factory directory's project."""
    path = Path(path).absolute()
    return next((p.parent for p in path.parents if p.name == ".factory"), path.parent)


def load_profile(
    path: str | Path,
    *,
    read_bytes: Callable[[Path], bytes] = file_reader.read_bytes,
    resolve: Callable[[str | Path, str], Path] = safe_path,
    workspace_root: str | Path | None = None,
    omit_local_files: Collection[str] = (),
    connected: bool = False,
    method_root: Path = FACTORY_ROOT,
) -> Policy:
    """Read a profile, explicit gate/decision files and local rules once. Never run project code."""
    path = Path(path).absolute()
    require(not path.is_symlink(), "symlink profile")
    path = path.parent.resolve() / path.name
    workspace = (
        Path(workspace_root).resolve()
        if workspace_root is not None
        else profile_workspace(path).resolve()
    )
    profile_root = path.parent.relative_to(workspace).as_posix()
    raw = read_bytes(path)
    files = {str(path): sha(raw)}

    def read_definition(rel: str) -> bytes:
        file = resolve(path.parent, rel)
        content = read_bytes(file)
        files[str(file)] = sha(content)
        return content

    data, _ = compose_profile(raw, read_definition, connected=connected)
    for name, rel in data.get("skills", {}).items():
        require(
            not any(
                (method_root / folder / name).exists() for folder in ("skills", "gates/skills")
            ),
            f"project skill shadows an installed skill: {name}",
        )
        if rel in omit_local_files:
            continue
        skill = resolve(path.parent, rel)
        content = read_bytes(skill)
        files[str(skill)] = sha(content)
        lines = content.decode("utf-8").splitlines()
        closing = next((i for i, line in enumerate(lines[1:], 1) if line == "---"), None)
        require(
            lines and lines[0] == "---" and closing is not None,
            f"missing project skill metadata: {name}",
        )
        metadata = parse_yaml("\n".join(lines[1:closing]))
        require(
            isinstance(metadata, dict) and metadata.get("name") == name,
            f"project skill metadata name must match: {name}",
        )
    if connected:
        for document in data.get("documents", {}).values():
            resolve(workspace, document["path"])
        for rules in rule_groups(data).values():
            for rule in rules:
                if "project_file" in rule:
                    resolve(workspace, rule["project_file"])
    local_paths = local_policy_files(data, profile_root)
    for rel in local_paths:
        if rel in omit_local_files:
            continue
        file = path.parent / rel
        if str(file) not in files:
            file = resolve(path.parent, rel)
            files[str(file)] = sha(read_bytes(file))
    composition = {
        "data": data,
        "files": {Path(p).relative_to(path.parent).as_posix(): h for p, h in files.items()},
    }
    policy: Policy = {
        "data": data,
        "path": str(path),
        "workspace": str(workspace),
        "profile_root": profile_root,
        "files": files,
        "hash": fingerprint(composition),
    }
    if connected:
        policy["connected"] = True
    return policy


def project_skills(policy: Policy) -> dict[str, Path]:
    """Explicit registration inputs. The profile loader has already validated them."""
    root = Path(policy["path"]).parent
    return {name: root / rel for name, rel in policy["data"].get("skills", {}).items()}


def selected_materials(
    policy: Policy,
    workspace: str | Path,
    *,
    resolve: Callable[[str | Path, str], Path] = safe_path,
    **selection: Unpack[Selection],
) -> list[tuple[Path, Rule]]:
    root = Path(policy["path"]).parent
    data = policy["data"]
    if policy.get("connected"):
        require(
            Path(workspace).resolve() == Path(policy["workspace"]),
            "workspace differs from the pinned project",
        )
        if resolve is safe_path:
            resolve = project_path
    result = []
    for rule in select_rules(data, **selection):
        if "file" in rule:
            file = resolve(root, rule["file"])
            result.append((file, rule))
        else:
            result.extend((resolve(workspace, rel), rule) for rel in document_paths(data, rule))
    return result


def material_entries(
    policy: Policy,
    workspace: str | Path,
    *,
    read_bytes: Callable[[Path], bytes] = file_reader.read_bytes,
    resolve: Callable[[str | Path, str], Path] = safe_path,
    **selection: Unpack[Selection],
) -> list[MaterialEntry]:
    """One read per file, all selection reasons retained; rule scope stays local."""
    entries: dict[str, MaterialEntry] = {}
    for file, rule in selected_materials(policy, workspace, resolve=resolve, **selection):
        key = str(file)
        if key not in entries:
            raw = read_bytes(file)
            digest = sha(raw)
            require(policy["files"].get(key, digest) == digest, f"policy drift: {file}")
            entries[key] = {
                "path": key,
                "content": raw.decode("utf-8"),
                "sha256": digest,
                "reason": "project profile",
                "audience": selection["audience"],
                "rules": [],
            }
        entries[key]["rules"].append(
            cast(Rule, {k: rule[k] for k in ("id", "for", "usage") if k in rule})
        )
    return list(entries.values())


def freeze_materials(
    policy: Policy, workspace: str | Path, selections: Iterable[Selection]
) -> dict[str, str]:
    """Fingerprint all selected documents once per file."""
    result = {}
    for selection in selections:
        for file, _ in selected_materials(policy, workspace, **selection):
            if str(file) not in result:
                result[str(file)] = sha(file_reader.read_bytes(file))
    return result


def check_frozen(files: dict[str, str]) -> None:
    for path, expected in files.items():
        require(
            Path(path).is_file()
            and not Path(path).is_symlink()
            and sha(file_reader.read_bytes(Path(path))) == expected,
            f"policy drift: {path}",
        )


def snapshot(
    policy: Policy,
    *,
    source: str,
    documents: dict[str, AcceptedDocument] | None = None,
    withheld_materials: Collection[str] = (),
) -> Snapshot:
    """Portable review snapshot. Source is the coordinator's pinned policy baseline."""
    contents: dict[str, str] = {}
    for p, expected in policy["files"].items():
        raw = file_reader.read_bytes(Path(p))
        require(sha(raw) == expected, "policy changed while capturing snapshot")
        contents[Path(p).relative_to(Path(policy["path"]).parent).as_posix()] = raw.decode("utf-8")
    payload = {
        "profile": policy["data"],
        "manifest": Path(policy["path"]).name,
        "source": source,
        "contents": contents,
        "documents": documents or {},
        "files": {
            Path(p).relative_to(Path(policy["path"]).parent).as_posix(): h
            for p, h in policy["files"].items()
        },
    }
    payload["profile_root"] = policy["profile_root"]
    if withheld_materials:
        payload["withheld_materials"] = sorted(set(withheld_materials))
    value = _snapshot_data(payload | {"sha256": "0" * 64})
    value["sha256"] = fingerprint({k: v for k, v in value.items() if k != "sha256"})
    return value


def _snapshot_data(raw: object) -> Snapshot:
    try:
        return SNAPSHOT.validate_python(raw)
    except ValidationError as exc:
        raise ValueError(
            validation_message("Invalid pinned project_policy", exc, SNAPSHOT)
        ) from None


def validate_snapshot(raw: object) -> ProjectData:
    value = _snapshot_data(raw)
    require(
        value["sha256"] == fingerprint({k: v for k, v in value.items() if k != "sha256"}),
        "project_policy hash mismatch",
    )
    for path in value["files"]:
        relative(path)
    require(
        value["contents"].keys() == value["files"].keys(), "policy content/file inventory mismatch"
    )
    for path, content in value["contents"].items():
        require(
            sha(content.encode("utf-8")) == value["files"][path],
            f"policy content hash mismatch: {path}",
        )
    require(value["manifest"] in value["contents"], "missing profile manifest")

    def read_definition(rel: str) -> str:
        require(rel in value["contents"], f"missing pinned gate/decision file: {rel}")
        return value["contents"][rel]

    composed, _ = compose_profile(value["contents"][value["manifest"]], read_definition)
    prefix = relative(value["profile_root"])
    withheld = {relative(path) for path in value.get("withheld_materials", [])}
    require(
        all(
            rel in value["contents"] or (PurePosixPath(prefix) / rel).as_posix() in withheld
            for rel in local_policy_files(composed, prefix)
        ),
        "missing pinned local policy file",
    )
    require(
        not withheld.intersection(value["documents"])
        and not withheld.intersection(
            (PurePosixPath(prefix) / rel).as_posix() for rel in value["contents"]
        ),
        "withheld Review material contains bytes",
    )
    require(composed == value["profile"], "parsed profile differs from pinned manifest bytes")
    for path, doc in value["documents"].items():
        relative(path)
        require(
            sha(doc["content"].encode("utf-8")) == doc["sha256"], f"invalid pinned document: {path}"
        )
    return composed


def filter_review_snapshot(value: Snapshot, permits: Callable[[str], bool]) -> Snapshot:
    """Project an accepted snapshot to the paths Review is authorized to retain."""
    validate_snapshot(value)
    root = PurePosixPath(value["profile_root"])
    withheld = set(value.get("withheld_materials", []))
    documents = {}
    contents = {}
    raw_manifest = PROFILE_MANIFEST.validate_python(
        parse_yaml(value["contents"][value["manifest"]])
    )
    control = {
        value["manifest"],
        *raw_manifest.get("gate_files", []),
        *raw_manifest.get("decision_files", []),
    }
    for path, data in value["documents"].items():
        if permits(path):
            documents[path] = data
        else:
            withheld.add(path)
    for rel, text in value["contents"].items():
        path = (root / rel).as_posix()
        if permits(path):
            contents[rel] = text
        elif rel in control:
            raise ValueError(f"Review policy excludes its accepted configuration input: {path}")
        else:
            withheld.add(path)
    result: Snapshot = {
        **value,
        "documents": documents,
        "contents": contents,
        "files": {rel: value["files"][rel] for rel in contents},
    }
    if withheld:
        result["withheld_materials"] = sorted(withheld)
    result["sha256"] = fingerprint({k: v for k, v in result.items() if k != "sha256"})
    validate_snapshot(result)
    return result


def review_materials(
    value: Snapshot,
    factory_root: str | Path,
    workspace: str | Path,
    *,
    role: str | None = None,
    stage: str | None = None,
    scope: list[str] | None = None,
    audience: str = "worker",
    available_only: bool = False,
) -> list[MaterialEntry]:
    """Deliver accepted policy bytes even when candidate modifies its own rules."""
    data = validate_snapshot(value)
    rules = select_rules(
        data, process="code-review", audience=audience, role=role, stage=stage, scope=scope
    )
    entries: dict[str, MaterialEntry] = {}
    withheld = set(value.get("withheld_materials", []))
    for rule in rules:
        local = rule.get("file")
        for rel in [local] if local else document_paths(data, rule):
            scoped_path = (PurePosixPath(value["profile_root"]) / rel).as_posix() if local else rel
            if scoped_path in withheld:
                continue
            if local:
                require(rel in value["contents"], f"missing pinned rule: {rel}")
                content, digest = value["contents"][rel], value["files"][rel]
                # Paths locate provenance only; never read candidate bytes here.
                path = str(Path(workspace) / value["profile_root"] / rel)
            else:
                if available_only and rel not in value["documents"]:
                    continue
                require(rel in value["documents"], f"missing pinned project document: {rel}")
                content, digest = (
                    value["documents"][rel]["content"],
                    value["documents"][rel]["sha256"],
                )
                path = str(Path(workspace) / rel)
            entry = entries.setdefault(
                path,
                dict(
                    path=path,
                    content=content,
                    sha256=digest,
                    reason="accepted review policy: " + value["source"],
                    audience="project",
                    rules=[],
                ),
            )
            entry["rules"].append(
                cast(Rule, {k: rule[k] for k in ("id", "for", "usage") if k in rule})
            )
    require(
        "AGENTS.md" in value["documents"] or "AGENTS.md" in withheld,
        "missing accepted AGENTS.md for review",
    )
    # Historical snapshots can already contain their accepted owner document.
    user_path = ".factory/memory/USER.md"
    key = str(Path(workspace) / user_path)
    if user_path in value["documents"] and key not in entries:
        user = value["documents"][user_path]
        entries[key] = MaterialEntry(
            path=key,
            content=user["content"],
            sha256=user["sha256"],
            reason="accepted user instructions",
            audience="project",
        )
    if agents_document := value["documents"].get("AGENTS.md"):
        entries[str(Path(workspace) / "AGENTS.md")] = MaterialEntry(
            content=agents_document["content"],
            sha256=agents_document["sha256"],
            path=str(Path(workspace) / "AGENTS.md"),
            reason="accepted project instructions: " + value["source"],
            audience="project",
        )
    return list(entries.values())
