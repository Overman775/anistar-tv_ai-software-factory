"""Scoped review evidence for a pinned local Git candidate."""

import base64
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import NotRequired

from typing_extensions import TypedDict

from factory.checks.contracts import TestSelection
from factory.review import local_snapshot
from factory.review.protocol.diff import BINARY_NOTICE, parse_diff
from factory.review.protocol.shapes import LocalSnapshot
from factory.runtime import verifier
from factory.runtime.commands.evidence import check_receipts
from factory.runtime.contracts import Node, State
from factory.runtime.history.artifact_ref import Artifact, BinaryEvidence, binary_directory
from factory.runtime.workflow_core import Invalid, require


class ReceiptEvidence(TypedDict):
    execution_id: str
    files: dict[str, str]
    selection: NotRequired[TestSelection]


class JudgeEvidence(TypedDict):
    base_sha: str
    improvement_parent: NotRequired[str]
    diff: str
    binary: NotRequired[BinaryEvidence]
    # Exact text patch bytes when the readable diff contains escaped bytes.
    diff_base64: NotRequired[str]
    receipts: list[ReceiptEvidence]


def capture(state: State, node: Node, dependencies: Mapping[str, object]) -> JudgeEvidence | None:
    base = state.get("final_review", {}).get("base_sha")
    if node["stage"] != "review" or not base:
        return None
    root = Path(state["workspace"])
    scope = state["graph"]["tasks"][node["task"]]["scope"]
    change: LocalSnapshot | None
    try:
        if "improvement_start" in state and state["final_review"]["launch"] == "auto":
            change = verifier.capture_candidate(root, state, node, binary_patch=False)
        else:
            head, resolved = local_snapshot.accepted_base(root, base)
            require(head == base and resolved == base, "Pinned review base changed")
            change = local_snapshot.capture(root, base=base, scope=scope, binary_patch=False)
    except Invalid as exc:
        if str(exc) != "Local review found no change in the requested scope":
            raise
        change = None

    # Earlier tasks retain their original receipts in the dependency handoff.
    current_nodes = {item["id"] for item in state["graph"]["nodes"] if item["task"] == node["task"]}
    receipts: list[ReceiptEvidence] = []
    for key in dependencies:
        if key not in current_nodes:
            continue
        saved = state["nodes"][key]
        if verification := saved.get("engine_verification"):
            ids = verification["receipts"].values()
            check_receipts(
                root,
                state,
                key,
                [state["executions"][k]["result"] for k in ids],
                complete=False,
                engine=True,
            )
            for execution_id in ids:
                record = state["executions"][execution_id]
                entry: ReceiptEvidence = {
                    "execution_id": execution_id,
                    "files": {
                        path: record["files"][path] for path in scope if path in record["files"]
                    },
                }
                if selection := record.get("selection"):
                    entry["selection"] = selection
                receipts.append(entry)
    if change is None:
        return None

    raw_diff = base64.b64decode(change["diff_base64"])
    diff = raw_diff.decode("utf-8", errors="backslashreplace")
    evidence: JudgeEvidence = {"base_sha": base, "diff": diff, "receipts": receipts}
    if f"\n{BINARY_NOTICE}\n" in diff:
        # Only Git's visible binary sections, never an extension or all observed paths.
        paths = parse_diff(diff)["binary"]
        evidence["binary"] = {
            "directory": binary_directory(state["run_id"]),
            "files": {path: change["files"][path] for path in sorted(paths)},
        }
    if start := change.get("improvement_start"):
        evidence["improvement_parent"] = start["parent"]
    if diff.encode("utf-8") != raw_diff:
        evidence["diff_base64"] = change["diff_base64"]
    return evidence


def attachments(state: State, evidence: JudgeEvidence) -> Iterator[Artifact]:
    """Store exact sides with the assignment, sharing one verified body per digest."""
    if "binary" not in evidence:
        return
    root = Path(state["workspace"])
    manifest = evidence["binary"]
    seen: set[str] = set()
    for path, sides in manifest["files"].items():
        for old, side in ((False, sides["new"]), (True, sides["old"])):
            if side is None or side["sha256"] in seen:
                continue
            if not old:
                blob = local_snapshot.current_blob(root, path)
            elif "improvement_parent" in evidence:
                blob = local_snapshot.saved_blob(root, state["improvement_start"], path)
            else:
                blob = local_snapshot.git_blob(root, evidence["base_sha"], path)
            if blob is None or blob.identity() != side:
                raise Invalid(f"Binary review input changed: {path}")
            checksum = side["sha256"]
            seen.add(checksum)
            yield Artifact(
                f"{manifest['directory']}/{checksum}", "attachment", blob.content, expected=checksum
            )
