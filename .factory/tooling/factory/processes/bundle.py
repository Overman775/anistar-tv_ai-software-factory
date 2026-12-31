"""Verify delivered bytes in an isolated workspace and retain the evidence in the process."""

import json
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from factory.decompose.assemble import policy_evidence
from factory.decompose.generate_task_graph import write_graph
from factory.decompose.graph.relations import build_relation_graph
from factory.decompose.source_lock import prepare
from factory.decompose.staging.manifest import inspect_delivery, staged_hashes
from factory.processes import engine
from factory.processes.records import ProcessRun
from factory.project.contracts import PolicyEvidence
from factory.runtime.workflow_core import graph_identity, relative, require


def fresh(run: ProcessRun) -> PolicyEvidence:
    subject = run.subject
    source = subject["source_lock"]
    workspace = Path(subject["workspace"]) if "workspace" in subject else None
    current = prepare(Path(source["plan_path"]), Path(subject["config"]), workspace=workspace)
    evidence = policy_evidence(subject["config"], workspace=workspace)
    require(
        evidence.identity == subject["policy_binding"],
        "Selected decomposition instructions changed; new intake required",
    )
    require(current == source, "Approved plan or project policy changed; start a new intake")
    return evidence


@contextmanager
def materialize(files: dict[str, str]) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="factory-decompose-gates-") as tmp:
        stage = Path(tmp) / "tasks"
        for name, content in files.items():
            path = relative(stage, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode())
        yield stage


def check(run: ProcessRun) -> dict[str, Any]:
    facts = run.state.facts
    source = run.subject["source_lock"]
    manifest = facts["manifest"]
    with materialize(facts["files"]) as stage:
        work = stage.parent
        hashes, loaded = inspect_delivery(stage)
        require(hashes == manifest["files"], "Delivered bytes differ from the task manifest")
        tasks = loaded["tasks"]
        errors = loaded["errors"]
        basis = graph_identity([source, hashes])
        if len(tasks) != manifest["task_count"]:
            errors.append("Delivered task_count differs from the task manifest")
        if run.state.phase == "repair_ready":
            original = facts["gate"]
            if tasks.keys() != original["tasks"].keys():
                errors.append("Repair changed task identity")
            if basis == original["basis"]:
                errors.append("Repair did not change the candidate")
        lock = work / "source"
        lock.write_text(json.dumps(source))
        output = work / "evidence/dependencies.md"
        result = write_graph(
            loaded,
            config=run.subject["config"],
            workspace=run.subject.get("workspace"),
            staging_dir=stage,
            lock_path=lock,
            output=str(output),
            core_only=False,
            view="pydantic",
        )
        fresh(run)
        require(engine.handlers() == run.handlers, "Registered process handlers changed")
        require(staged_hashes(stage) == hashes, "Candidate changed during checks")
        receipts = output.with_name("decomposition-gates.json")
        record: dict[str, Any] = {
            "status": result["status"],
            "diagnostics": result["diagnostics"],
            "basis": basis,
            "files": hashes,
            "checks": json.loads(receipts.read_bytes()) if receipts.exists() else [],
        }
        if result["status"] != "PASS":
            return record
        public = {}
        upstream = {}
        relations = build_relation_graph(tasks)
        diagram = output.read_text()
        for key, task in tasks.items():
            filename = str(task["filename"])
            name = Path(str(task["markdown_file"])).relative_to(stage).as_posix()
            text = facts["files"][name]
            public[filename] = text
            upstream[key] = {
                "path": run.subject["destination"] + "/" + filename,
                "content_hash": hashes[name],
                "snapshot": text,
                "depends_on": [target for target, _ in relations[key]],
                **{k: task[k] for k in ("blocked_by", "outcome", "acceptance_ids")},
                "contributes_to_acceptance_ids": task.get("contributes_to_acceptance_ids", []),
                "local_acceptance_criteria": task.get("local_acceptance_criteria", []),
            }
        if len(tasks) > 1:
            name = Path(run.subject["destination"]).name
            epic = {
                "kind": "epic",
                "id": name,
                "title": name,
                "outcome": "Tasks from approved plan " + source["plan_id"],
                "tasks": [{"id": key, "file": card["path"]} for key, card in upstream.items()],
            }
            listing = "\n".join(
                f"- [{key}]({Path(card['path']).name})" for key, card in upstream.items()
            )
            public["epic.md"] = (
                f"# {name}\n\nSource: {source['plan_id']} revision {source['plan_revision']}\n\n"
                + listing
                + "\n\n"
                + diagram
                + "\n\n```json\n"
                + json.dumps(epic, ensure_ascii=False, indent=2)
                + "\n```\n"
            )
        return {**record, "public": public, "tasks": upstream, "diagram": diagram}
