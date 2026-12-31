"""Source locking and approval validation; no run-state mutations."""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from factory import file_reader
from factory.planning.plan_document import split_metadata_block
from factory.runtime import upstream
from factory.runtime.contracts import LockedSource, Source
from factory.runtime.reports import acceptance
from factory.runtime.workflow_core import (
    Invalid,
    acceptance_guard,
    digest,
    graph_identity,
    relative,
    require,
)
from factory.tasks.card import identifiers, task_header
from factory.validation import validation_message

SOURCE = TypeAdapter[Source](Source)
LOCKED_SOURCE = TypeAdapter[LockedSource](LockedSource)


def _has_plan_metadata(text: str) -> bool:
    header, _ = split_metadata_block(text)
    return bool(re.search(r"(?m)^(?:plan_id|approved_revision|plan_state)\s*:", header))


def require_programmatic_source(source: LockedSource) -> None:
    """Keep an accepted plan from entering as ordinary text or a local task."""
    if source["kind"] == "approved_plan":
        return
    path = Path(source.get("path", ""))
    require(
        not (
            path.parts[:2] == ("docs", "plans")
            and len(path.parts) == 3
            or _has_plan_metadata(source["snapshot"])
        ),
        "BLOCKED_NO_APPROVED_PLAN: submit the plan with its approval evidence",
    )


def lock_source(root: str | Path, raw: object, check_expected: bool = True) -> LockedSource:
    try:
        src = SOURCE.validate_python(raw)
    except ValidationError as exc:
        label = "Invalid workflow source"
        if isinstance(raw, dict) and raw.get("kind") == "approved_plan":
            label = "BLOCKED_NO_APPROVED_PLAN"
        raise Invalid(validation_message(label, exc, SOURCE)) from None
    require(bool(src.get("path")) != bool(src.get("text")), "Source needs exactly one path or text")
    content = (
        file_reader.read_bytes(relative(root, src["path"]))
        if src.get("path")
        else src["text"].encode()
    )
    text = content.decode("utf-8")
    src.setdefault("kind", "local_task" if src.get("path") else "direct")
    src.setdefault(
        "execution_mode", "approved_plan" if src["kind"] == "approved_plan" else "single_task"
    )
    require(
        src["kind"] in {"direct", "local_task", "factory_decompose_task", "approved_plan"},
        "Invalid source kind",
    )
    require(src["execution_mode"] in {"single_task", "approved_plan"}, "Invalid execution mode")
    require(
        (src["kind"] == "approved_plan") == (src["execution_mode"] == "approved_plan"),
        "Approved-plan kind and execution_mode must agree",
    )
    if src["execution_mode"] == "approved_plan":
        require(
            src.get("path") and src.get("selected_scope"),
            "Approved plan needs path and selected_scope",
        )
        approval_kind = src.get("approval_evidence", "canonical_plan_metadata")
        if approval_kind == "explicit_external_hash_approval":
            # Canonical sources must never bypass their revision/status validator.
            require(
                Path(src["path"]).parts[:2] != ("docs", "plans") and not _has_plan_metadata(text),
                "BLOCKED_NO_APPROVED_PLAN: canonical plan requires canonical validation",
            )
            approval = src.get("external_approval")
            if approval is None:
                raise Invalid("BLOCKED_NO_APPROVED_PLAN: missing external approval")
            require(
                approval.get("state") == "approved"
                and approval.get("source_path") == src["path"]
                and approval.get("content_sha256") == digest(content)
                and approval.get("selected_scope") == src["selected_scope"],
                "BLOCKED_NO_APPROVED_PLAN: external approval does not match content/path/scope",
            )
            # Provenance authenticity and semantic scope are checked by the parent,
            # like actual user authorization elsewhere in this ledger.
        else:
            declared = upstream.plan_identity(text, src["path"], src["selected_scope"])
            require(
                src.get("acceptance") == declared["acceptance"],
                "Acceptance differs from approved plan; re-intake required",
            )
            for label in ("plan_id", "plan_revision", "approved_revision"):
                if check_expected and label in src:
                    require(src.get(label) == declared.get(label), "Approved plan identity changed")
            src.update(declared)
    if "decomposition_run" in src or "upstream_tasks" in src:
        require(
            src["kind"] == "approved_plan" and bool(src.get("decomposition_run")),
            "Decomposition needs its approved source and published run ID",
        )
        imported = upstream.decomposition(Path(root), text, src["decomposition_run"])
        if check_expected and "upstream_tasks" in src:
            require(src["upstream_tasks"] == imported, "SOURCE_DRIFT in prepared decomposition")
        src["upstream_tasks"] = imported
    acceptance_guard(acceptance.criteria_map, src.get("acceptance"))
    if src["kind"] == "factory_decompose_task":
        fields = acceptance_guard(task_header, text, "Acceptance criteria")
        inherited = identifiers(fields["Acceptance criteria"])
        if inherited:
            require(
                sorted(inherited) == sorted(c["id"] for c in src["acceptance"]),
                "Task acceptance differs from decomposition",
            )
        else:
            require(
                src.get("acceptance_origin") == "task_local" and src.get("parent_plan_ref"),
                "Preparatory task needs local acceptance and parent plan provenance",
            )
    normalized = "\n".join(
        line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    ).rstrip()
    semantic = {
        "content": normalized,
        "selected_scope": src.get("selected_scope", "all"),
        "kind": src["kind"],
        "execution_mode": src["execution_mode"],
        "directive": src.get("directive", "none"),
        "decomposition_run": src.get("decomposition_run"),
        "no_plan_ref": src.get("no_plan_ref"),
        "delegated_planning_ref": src.get("delegated_planning_ref"),
        "semantic_gap": src.get("semantic_gap"),
        "acceptance": src["acceptance"],
        "selected_acceptance_ids": src.get("selected_acceptance_ids"),
        "acceptance_origin": src.get("acceptance_origin"),
        "parent_plan_ref": src.get("parent_plan_ref"),
        "upstream_tasks": src.get("upstream_tasks"),
    }
    content_hash = digest(content)
    semantic_hash = graph_identity(semantic)
    if check_expected:
        require(
            not src.get("content_hash") or src["content_hash"] == content_hash,
            "SOURCE_DRIFT in prepared graph",
        )
        require(
            not src.get("hash") or src["hash"] == semantic_hash,
            "SOURCE_DRIFT in prepared graph semantics",
        )
    src["content_hash"], src["hash"] = content_hash, semantic_hash
    src["snapshot"] = text
    return LOCKED_SOURCE.validate_python(src)
