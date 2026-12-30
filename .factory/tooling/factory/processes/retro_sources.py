"""Build scoped Retro inputs from primary workflow records or an explicitly named source."""

from collections import Counter
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from factory.database.port import DatabaseBackend
from factory.processes.improvement_usage import workflow_usage
from factory.processes.retro_costs import packet_delivery, repeated_check
from factory.runtime.contracts import LedgerEvent, State
from factory.runtime.observability.export_feed import RunObservation
from factory.runtime.retro.models import RetroReport, RetroSource, VersionEvidence
from factory.runtime.workflow_core import digest, relative, require


class SourceMaterial(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: RetroSource
    facts: dict[str, Any]
    gaps: list[str] = Field(default_factory=list)


def worker_material(material: SourceMaterial) -> dict[str, Any]:
    """Project the same authorized sources into standalone and improvement tickets."""
    return {
        "source_id": material.source.source_id,
        "process": material.source.process,
        "evidence": list(material.source.evidence),
        "inventories": [
            {"ref": version.ref, "file_count": len(version.files)}
            for version in material.source.versions
        ],
        "facts": material.facts,
        "gaps": material.gaps,
    }


def report_contract(entry: str, *, general: bool = False) -> dict[str, Any]:
    """Document the shared report type and the assignment rules JSON Schema cannot express."""
    command = (
        f"cli {entry} run report --run RUN --dispatch TICKET --handle SESSION "
        "--workspace REGISTRY_WORKSPACE --request REQUEST --report FILE --json"
    )
    instructions = [
        "Submit this graph ticket's report only through report_command in both modes. This "
        "ticket-specific procedure supersedes the role's direct registry submission and "
        "direct coordinator delivery instructions.",
        "Write one UTF-8 JSON object following output_schema. Copy dispatch, variant, and mode "
        "from the packet.",
        "Use only assigned sources. Resolve a supplied file's facts.path under source_workspace. "
        "In each observation copy source_id, process, and one evidence reference from the same "
        "source. When citing version_evidence, use that source's inventories[].ref.",
        "Give each episode a stable identifier unique within its source. Use an empty observations "
        "array when the available evidence supports no observations. Describe evidence gaps in "
        "the summary.",
        "Provide finding_id and expected_revision together for a matched finding. For unresolved "
        "matches, give distinct candidate_ids instead.",
        "Use report_command with this packet's run_id, dispatch, and registry_workspace and the "
        "same bound session and configuration used for packet. Use a stable request ID.",
        "The graph records observations and returns the report and receipt in record mode. "
        "In analysis-only mode it returns the report without writing to the registry.",
    ]
    if general:
        command += " --reviewed-run REVIEWED_RUN"
        instructions.append(
            "Repeat --reviewed-run for every assigned run you reviewed, including each run with "
            "an observation. Use its source_id from the packet."
        )
    return {
        "output_schema": RetroReport.model_json_schema(),
        "report_command": command,
        "report_instructions": instructions,
    }


def supplied_material(
    root: Path, path: str, process: str, *, registry: Path | None = None
) -> SourceMaterial:
    """A file or exported session has its own identity even if there is no workflow run."""
    raw = relative(root, path).read_bytes()
    checksum = digest(raw)
    ref = f"{path}#{checksum}"
    # Local file IDs travel with their registry. Disambiguate external checkouts sharing it.
    identity = path if registry is None or root == registry else str(root / path)
    return SourceMaterial(
        source=RetroSource(
            source_id="file-" + digest(identity.encode())[:24], process=process, evidence=(ref,)
        ),
        facts={"path": path, "sha256": checksum, "bytes": len(raw)},
    )


def _signal(event: LedgerEvent) -> bool:
    return event["event"] in {
        "retry",
        "revised",
        "paused",
        "unknown",
        "correction_decided",
        "approval_resumed",
        "source_prerequisite_resolved",
        "transport_interrupted",
    } or event.get("outcome") in {"FAIL", "BLOCKED"}


def _versions(state: State, run: str) -> tuple[VersionEvidence, ...]:
    # Keep the original paths and the installation identity distinct when
    # the executor used an accepted controller outside the candidate checkout.
    workspace = Path(state["workspace"])
    controller = Path(state["config"]["_path"]).parent
    source_files: dict[str, str] = {}
    installed: dict[str, str] = {}
    config = state["config"]
    engine = Path(config.get("_engine", str(controller / "tooling")))
    for name, checksum in (config["_files"] | config.get("_project_documents", {})).items():
        path = Path(name)
        if path.is_relative_to(workspace):
            source_files[path.relative_to(workspace).as_posix()] = checksum
        if path.is_relative_to(engine):
            installed[(Path(".factory/tooling") / path.relative_to(engine)).as_posix()] = checksum
        elif path.is_relative_to(controller):
            installed[(Path(".factory") / path.relative_to(controller)).as_posix()] = checksum
    versions = []
    if source_files:
        versions.append(VersionEvidence(ref=f"{run}/workspace-files", files=source_files))
    if installed and installed != source_files:
        versions.append(VersionEvidence(ref=f"{run}/controller-files", files=installed))
    return tuple(versions)


def workflow_material(root: Path, run: str, db: DatabaseBackend) -> SourceMaterial:
    from factory.isolated_runs.history import retro_summary

    try:
        state = db.history.archived_state(root, run)
    except FileNotFoundError:
        require(db.runs.has_current(root), f"Archive unavailable for {run}")
        state = db.runs.get_current(root)
        require(state["run_id"] == run, f"Archive unavailable for {run}")
    require(db.history.visible(root, run, state["workspace"]), "Run belongs to another workspace")
    signals = []
    evidence = [f"{run}/status", f"{run}/graph/tasks"]
    counts: Counter[str] = Counter()
    for index, event in enumerate(state["events"]):
        if _signal(event):
            ref = f"{run}/events/{index}"
            evidence.append(ref)
            counts[event["event"]] += 1
            signals.append(
                {
                    k: event.get(k)
                    for k in ("event", "at", "node", "dispatch_id", "decision", "outcome", "reason")
                }
                | {"ref": ref}
            )
    checks = []
    for key, receipt in state.get("executions", {}).items():
        ref = f"{run}/checks/{key}"
        evidence.append(ref)
        checks.append(
            {
                "ref": ref,
                "check": receipt["spec"]["id"],
                "status": receipt["status"],
                "method": receipt["spec"]["method"],
                "node": receipt["node_id"],
                "dispatch": receipt["dispatch_id"],
                "at": receipt["started_at"],
                "ended": receipt.get("ended_at"),
            }
        )
    reports = []
    gaps = []
    references = state.get("report_index", {})
    for report_ref in references.values():
        try:
            original = db.history.stored_evidence(root, run, report_ref["path"], allow_loose=False)
            require(
                original is not None and digest(original) == report_ref["sha256"],
                "Original report digest mismatch",
            )
        except (OSError, ValueError, LookupError) as exc:
            gaps.append(
                f"Unavailable original report {report_ref['path']} ({report_ref['dispatch_id']}): {exc}"
            )
            continue
        reports.append(
            {
                "path": report_ref["path"],
                "sha256": report_ref["sha256"],
                "dispatch": report_ref["dispatch_id"],
            }
        )
    evidence.extend(f"{r['path']}#{r['sha256']}" for r in reports)
    versions = _versions(state, run)
    evidence.extend(version.ref for version in versions)
    delivery = packet_delivery(run, state["events"])
    if slowest := delivery["slowest"]:
        evidence.extend(slowest["refs"].values())
    facts = {
        "run_id": run,
        "status": state["status"],
        "event_counts": dict(counts),
        "signals": signals[:12],
        "checks": checks[:12],
        "check_count": len(checks),
        "packet_delivery": delivery,
        "repeated_check": repeated_check(run, state.get("executions", {})),
        "reports": reports[:8],
        "report_count": len(references),
        "available_report_count": len(reports),
        "scheduled_checks": {
            key: [item["id"] for item in task["required_checks"]]
            for key, task in state["graph"]["tasks"].items()
        },
    }
    try:
        if isolated := retro_summary(root, run):
            facts["isolated_archive"] = isolated
            evidence.append(f"{run}/isolated-archive")
    except OSError, ValueError:
        gaps.append("The controller's accepted result receipt did not pass verification")
    material = SourceMaterial(
        source=RetroSource(
            source_id=run,
            process="implement",
            evidence=tuple(dict.fromkeys(evidence)),
            versions=versions,
        ),
        facts=facts,
        gaps=gaps,
    )
    try:
        record = next(
            (
                r
                for r in db.observations.read_run(
                    root, run, expected_project=state["config"]["_project"]["data"]["id"]
                )
                if isinstance(r, RunObservation) and r.run == run
            ),
            None,
        )
        if record is not None:
            usage = workflow_usage(record)
            material.facts["usage"] = usage
            if (
                "isolated_archive" in material.facts
                and record.usage_evidence
                and (linked := record.usage_evidence.review_checks)
            ):
                archive = material.facts["isolated_archive"]
                archive["review_check_count"] = len(linked)
                archive["review_checks"] = [
                    {
                        "review": row.source_run,
                        "execution": row.execution,
                        "check": row.check,
                        "status": row.status,
                        "at": row.start,
                        "ended": row.end,
                    }
                    for row in linked[:12]
                ]
            material.gaps.extend(usage["gaps"])
            if usage["total_dispatches"] is None:
                material.gaps.append("Total dispatch count unavailable for the selected run")
            if usage["unattributed_sessions"]:
                material.gaps.append(
                    "Measured sessions span several dispatches without per-dispatch attribution"
                )
            if usage["tokens"] is None:
                material.gaps.append(
                    "No reported or exactly derivable token totals for the selected run"
                )
            elif usage["measured_requests"] < usage["token_observations"]:
                material.gaps.append("Token totals cover only some observations")
            applications = record.applications
            material.facts["lesson_applications"] = [
                {
                    "dispatch": a.dispatch,
                    "lesson": a.lesson,
                    "revision": a.revision,
                    "outcome": a.outcome,
                }
                for a in applications[:12]
            ]
            material.facts["lesson_application_count"] = len(applications)
            if not applications:
                material.gaps.append("No recorded lesson application in this run")
        else:
            material.gaps.append("Usage and lesson application observations unavailable")
    except (ValueError, OSError, LookupError) as exc:
        material.gaps.append(f"Usage and lesson application observations unavailable: {exc}")
    return material
