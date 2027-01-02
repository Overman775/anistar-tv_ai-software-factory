"""Final whole-task verification against the accepted source and technical evidence."""

import json
import re
import subprocess
from collections.abc import Mapping
from contextlib import chdir
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from factory.context import context
from factory.database.provider import current_database
from factory.isolated_runs.binding import control_directory, read_binding, review_transport_node
from factory.processes.records import ProcessRun
from factory.review import local_snapshot, subject
from factory.review.protocol.shapes import LocalSnapshot, ReviewReportRef
from factory.review.report_versions import read_report, versioned_report
from factory.review.review_policy import git
from factory.runtime.contracts import (
    ExecutionReceipt,
    Node,
    Report,
    ReviewBinding,
    State,
    VerifierOwnerAnswer,
    VerifierOwnerRecord,
    agent_key,
)
from factory.runtime.workflow_core import (
    Invalid,
    acceptance_guard,
    digest,
    graph_identity,
    require,
    snapshot,
)
from factory.runtime.workspace import ManagedWorktreeCommit
from factory.tasks.contracts import Criterion

OWNER_ANSWERS = TypeAdapter[dict[str, VerifierOwnerAnswer]](dict[str, VerifierOwnerAnswer])
_LIST_ITEM = re.compile(r"(?:[-+*]|\d+[.)])\s+(.+)")
_FENCE = re.compile(r"(`{3,}|~{3,})")
_HEADING = re.compile(r"(#{1,6})\s+(.+)")


def dod_clauses(text: str) -> dict[int, str]:
    """Assign source-line IDs to Markdown clauses."""
    lines = text.splitlines()
    clauses: dict[int, list[str]] = {}
    headings: dict[int, str] = {}
    title: int | None = None
    start: int | None = None
    fence: str | None = None
    in_table = False
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if marker := _FENCE.match(line):
            if fence is None:
                fence = marker[1]
            elif marker[1].startswith(fence):
                fence = None
            start = None
        elif fence is None:
            if "|" in line and number < len(lines) and _table_separator(lines[number]):
                in_table = True
                start = None
                continue
            if in_table and "|" in line:
                if not _table_separator(line):
                    clauses[number] = [line]
                continue
            in_table = False
            if heading := _HEADING.fullmatch(line):
                if heading[1] == "#" and not headings:
                    title = number
                headings[number] = heading[2]
                start = None
            elif not line or re.fullmatch(r"[-*_]{3,}", line):
                start = None
            elif item := _LIST_ITEM.fullmatch(line):
                start = number
                clauses[start] = [item[1]]
            elif start is None:
                start = number
                clauses[start] = [line]
            else:
                clauses[start].append(line)
    if title is not None:
        headings.pop(title)
    return {line: "\n".join(words) for line, words in clauses.items()} or headings


def _table_separator(line: str) -> bool:
    columns = line.strip().strip("|").split("|")
    return len(columns) > 1 and all(re.fullmatch(r":?-{3,}:?", cell.strip()) for cell in columns)


def ensure_review_binding_available(root: Path, binding: ReviewBinding) -> None:
    repo = current_database().processes
    if reference := binding.get("report"):
        read_report(repo, root, reference)
    elif review_id := binding.get("review_id"):
        repo.get(root, review_id)


def review_outcome(root: Path, binding: ReviewBinding) -> dict[str, Any] | None:
    reference = binding.get("report")
    if reference is None:
        return None
    report = read_report(current_database().processes, root, reference)
    return {
        "reference": reference,
        "pipeline_status": report["pipeline_status"],
        "code_verdict": report["code_verdict"],
        "stop_reason": report.get("stop_reason"),
        "next_action": report.get("next_action")
        or ("verify_task" if report["code_verdict"] == "APPROVE" else None),
        "blocked_check": report.get("blocked_check"),
        "blocking_finding_ids": report.get("blocking_finding_ids", []),
    }


def accepted_review(
    root: Path, state: State, node_id: str, *, managed_commit: ManagedWorktreeCommit | None = None
) -> set[str]:
    graph = state["graph"]
    if (
        state["final_review"]["launch"] == "auto"
        and not state.get("review_bindings")
        and all(
            task.get("inquiry") in {"research", "diagnosis"}
            and not task.get("write_scope")
            and all(check["kind"] != "codegen" for check in task["required_checks"])
            for task in graph["tasks"].values()
        )
        and all(
            not node.get("owns") and node["stage"] not in {"work", "docs"}
            for node in graph["nodes"]
        )
    ):
        base = state["final_review"]["base_sha"]
        require(
            base is not None and _inquiry_checkout_clean(root, base, state),
            "Inquiry checkout changed",
        )
        return set()
    binding = state.get("review_bindings", {}).get(node_id)
    if binding is None or "report" not in binding:
        raise Invalid("Synchronize the final Code Review and its exact report before Verifier")
    node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
    require(
        binding["obligations"] == review_obligations(state, node),
        "Review obligations changed; synchronize the current task Review",
    )
    report = read_report(current_database().processes, root, binding["report"])
    run = current_database().processes.get(root, binding["report"]["review_id"])
    candidate: LocalSnapshot = run.subject["manifest"]["local_snapshot"]
    control = control_directory()
    if control is not None:
        runtime = read_binding(control)
        if (
            runtime.worker_scope is not None
            and runtime.mode in {"shared", "worktree"}
            and runtime.local_generation is not None
            and state["final_review"]["launch"] == "auto"
            and run.subject["manifest"]["scope_files"]
        ):
            _require_native_review_identity(state, run, binding)
    require(
        local_snapshot.matches_checkout(candidate, root, managed_commit=managed_commit),
        "Code Review candidate changed",
    )
    with chdir(root):
        acceptance_guard(subject.fresh, run.subject, managed_commit=managed_commit)
    require(
        binding["report"]["snapshot_id"] == binding["snapshot_id"], "Code Review snapshot changed"
    )
    require(
        (report["pipeline_status"], report["code_verdict"]) == ("COMPLETE", "APPROVE"),
        f"Code Review {report['pipeline_status']} / {report['code_verdict']} requires "
        f"{report.get('next_action') or 'resolution'} before Verifier",
    )
    require(run.state.terminal == "completed", "Code Review still has open work")
    latest, outcome = versioned_report(run)
    require(
        latest == binding["report"] or not blocks_approval(outcome),
        "A newer Code Review publication blocks approval; synchronize the current report",
    )
    return set(candidate["files"])


def _inquiry_checkout_clean(root: Path, base: str, state: State) -> bool:
    try:
        if git(root, "rev-parse", "--verify", "HEAD").strip().decode() != base:
            return False
        entries = git(root, "ls-files", "-v", "-z", "--").split(b"\0")
        if any(item and not item.startswith(b"H ") for item in entries):
            return False
        if git(root, "status", "--porcelain", "--untracked-files=no"):
            return False
        untracked = set(git(root, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0"))
    except subprocess.CalledProcessError as exc:
        raise Invalid("Cannot verify inquiry checkout") from exc
    runtime_files = {
        ".factory/memory/state/workflow.lock",
        ".factory/memory/project-checks.lock",
        ".factory/memory/project-checks-owner.json",
        *(
            f"{name}{suffix}"
            for name in (".factory/memory/workflow.sqlite3", ".factory/diagnostics/journal.sqlite3")
            for suffix in ("", "-wal", "-shm", "-journal")
        ),
    }
    for execution in state.get("executions", {}).values():
        outputs = [
            execution["output"],
            *(stage["output"] for stage in execution.get("composite_stages", [])),
        ]
        for output in outputs:
            if output.startswith(f".factory/memory/history/{state['run_id']}/checks/"):
                runtime_files.update((output, output + ".supervisor.log"))
        if execution.get("status") == "PASS" and execution.get("output_hash"):
            runtime_files.update(_inquiry_report_files(root, state, execution))
    return not (untracked - {name.encode() for name in runtime_files} - {b""})


def _inquiry_report_files(root: Path, state: State, execution: ExecutionReceipt) -> set[str]:
    """Recognize only retained checker files tied to a sealed execution log."""
    output = execution["output"]
    if not output.startswith(f".factory/memory/history/{state['run_id']}/checks/"):
        return set()
    spec = execution["spec"]["execution"]
    from factory.runtime.commands.verification import filtered_report_current, is_filtered_make

    suffix = (
        ".factory-check"
        if spec.get("runner") == "factory-check"
        else ".filtered-make"
        if spec.get("argv") and is_filtered_make(spec)
        else ""
    )
    if not suffix:
        return set()
    log = root / output
    folder = log.with_suffix(suffix)
    try:
        if (
            log.is_symlink()
            or folder.is_symlink()
            or folder.resolve().parent != log.parent.resolve()
        ):
            return set()
        data = log.read_bytes()
        if digest(data) != execution["output_hash"]:
            return set()
        report = folder / "result.json"
        if report.is_symlink() or report.stat().st_size > 8_000_000:
            return set()
        content = report.read_bytes()
        prefix = (
            b"FACTORY_CHECK_REPORT " if suffix == ".factory-check" else b"FACTORY_FILTERED_REPORT "
        )
        markers = [line[len(prefix) :] for line in data.splitlines() if line.startswith(prefix)]
        if len(markers) != 1:
            return set()
        if suffix == ".factory-check":
            receipt = json.loads(markers[0])
            if receipt["report"] != f"{folder.name}/result.json" or receipt[
                "report_sha256"
            ] != digest(content):
                return set()
        elif not filtered_report_current(log):
            return set()
        result = json.loads(content)
        stages = [item["stage"] for item in result["stages"]]
        if not all(
            isinstance(name, str) and re.fullmatch(r"[a-z][a-z-]*", name) for name in stages
        ):
            return set()
        names = {"result.json", *(f"{name}.log" for name in stages)}
        names.update(f"{name}.xml" for name in stages if name.startswith("test"))
        if "typecheck" in stages:
            names.add("mypy-files.txt")
        if "testcov" in stages:
            names.add("coverage.json")
        if "test" in stages:
            names.add("test.outcomes")
        return {str((folder / name).relative_to(root)) for name in names}
    except OSError, ValueError, KeyError, TypeError:
        return set()


def _require_native_review_identity(state: State, run: ProcessRun, binding: ReviewBinding) -> None:
    require(
        run.run_id == binding.get("review_id")
        and run.subject["manifest"]["snapshot_id"] == binding["snapshot_id"],
        "Code Review belongs to another parent or candidate",
    )
    handles = {dispatch.get("handle") for dispatch in state["nodes"].values()}
    threads: set[str] = set()
    for key, role in (("reviewer-main", "reviewer"), ("managed-review-qa", "judge")):
        attempts = run.state.attempts.get(key, [])
        require(attempts, f"Code Review lacks its independent {role} assignment")
        worker = attempts[-1]
        identity = {
            "parent": state["run_id"],
            "review_id": run.run_id,
            "snapshot_id": binding["snapshot_id"],
            "node": key,
            "dispatch": worker.dispatch,
            "role": role,
            "generation": worker.number - 1,
        }
        transport = review_transport_node(run.run_id, key)
        handle = f"{state['run_id']}-{transport}-e{worker.number - 1}"
        sealed: dict[str, Any] = next(
            (fact["managed_sealed"] for fact in worker.evidence if "managed_sealed" in fact), {}
        )
        thread = sealed.get("thread_id")
        require(
            worker.role == role
            and worker.status == "done"
            and worker.handle == handle
            and worker.handle not in handles
            and {"managed_review": identity} in worker.evidence
            and any("managed_reply" in fact for fact in worker.evidence)
            and sealed.get("operation_key") == graph_identity([identity, "prompt"])
            and sealed.get("stop") is False
            and isinstance(thread, str)
            and bool(thread)
            and thread not in threads,
            "Code Review lacks its qualified independent verdict",
        )
        handles.add(worker.handle)
        threads.add(str(thread))


def blocks_approval(report: dict[str, Any]) -> bool:
    return (
        report.get("code_verdict") in {"NEEDS_WORK", "RETHINK"}
        or report.get("next_action") == "repair_candidate"
    )


def review_obligations(state: State, node: Node) -> str:
    task = state["graph"]["tasks"][node["task"]]
    criteria = task_criteria(state, node)
    sources = {task["source"], *(source_id for source_id, _ in criteria.values())}
    return graph_identity(
        [
            task["outcome"],
            sorted(task["scope"]),
            {key: [source_id, criterion] for key, (source_id, criterion) in criteria.items()},
            task["required_checks"],
            task.get("policy_decisions", {}),
            state["config"]["_project"]["hash"],
            {source_id: state["graph"]["sources"][source_id]["hash"] for source_id in sources},
        ]
    )


def is_verifier(state: State, node: Node) -> bool:
    return (
        "final_review" in state
        and node["agent"] is not None
        and (state["graph"]["agents"][agent_key(node)]["role"] == "verifier")
    )


def review_questions(state: State, node: Node) -> dict[str, str]:
    if not is_verifier(state, node) or state["final_review"]["launch"] == "disabled":
        return {}
    dispatch = state["nodes"][node["id"]]
    if dispatch["status"] != "blocked" or not state.get("review_bindings", {}).get(node["id"]):
        return {}
    report = dispatch.get("report")
    if report is None or report["outcome"] != "BLOCKED":
        return {}
    return {
        ("SYS-INTENT" if key == "task-goal" else key): item["observation"]
        for key, item in report.get("verifier_assessments", {}).items()
        if item["status"] == "missing" and not key.startswith("dod:")
    }


def profile_path(state: State) -> str:
    policy = state["config"]["_project"]
    return (Path(policy["profile_root"]) / Path(policy["path"]).name).as_posix()


def capture_candidate(
    root: Path, state: State, node: Node, *, binary_patch: bool = True
) -> LocalSnapshot:
    cycle = state["final_review"]
    local, _ = subject.capture_local(
        root,
        Path(state["config"]["_path"]).parent,
        base=cycle["base_sha"],
        policy_base=cycle.get("policy_base_sha"),
        scope=state["graph"]["tasks"][node["task"]]["scope"],
        profile=profile_path(state),
        improvement_start=state.get("improvement_start") if cycle["launch"] == "auto" else None,
        binary_patch=binary_patch,
    )
    return local


def candidate_identity(root: Path, state: State, node: Node) -> str:
    task = state["graph"]["tasks"][node["task"]]
    source = state["graph"]["sources"][task["source"]]
    return graph_identity([source["hash"], snapshot(root, task["scope"])])


def owner_obligations(state: State, node: Node) -> dict[str, str]:
    task = state["graph"]["tasks"][node["task"]]
    sources = state["graph"]["sources"]
    assigned = task_criteria(state, node)
    policy = state["config"]["_project"]
    return {
        key: graph_identity(
            [
                node["task"],
                sources[assigned[key][0] if key in assigned else task["source"]]["hash"],
                policy["hash"],
                requirement,
            ]
        )
        for key, requirement in verifier_requirements(state, node).items()
    }


def owner_records(root: Path, state: State, node: Node) -> dict[str, VerifierOwnerRecord]:
    records = state.get("verifier_owner", {}).get(node["id"], {})
    if not records:
        return {}
    candidate = candidate_identity(root, state, node)
    obligations = owner_obligations(state, node)
    return {
        key: record
        for key, record in records.items()
        if record["candidate"] == candidate and record["obligation"] == obligations.get(key)
    }


def prior_owner_records(root: Path, state: State, node: Node) -> dict[str, VerifierOwnerRecord]:
    records = state.get("verifier_owner", {}).get(node["id"], {})
    if not records:
        return {}
    candidate = candidate_identity(root, state, node)
    obligations = owner_obligations(state, node)
    return {
        key: record
        for key, record in records.items()
        if record["candidate"] != candidate
        and record["obligation"] == obligations.get(key)
        and record["answer"]["status"] in {"risk_accepted", "waived"}
    }


def owner_submission(
    root: Path, state: State, node: Node, raw: object
) -> dict[str, VerifierOwnerRecord]:
    require(is_verifier(state, node), "Owner evidence requires a final Verifier node")
    responses = OWNER_ANSWERS.validate_python(raw, strict=True)
    require(bool(responses), "Supply at least one owner answer")
    prior = owner_records(root, state, node)
    saved = state.get("verifier_owner", {}).get(node["id"], {})
    if all(key in prior and prior[key]["answer"] == value for key, value in responses.items()):
        return saved
    dispatch = state["nodes"][node["id"]]
    require(dispatch["status"] == "blocked", "Verifier has no blocked evidence request")
    report = dispatch["report"]
    require(report["outcome"] == "BLOCKED", "Owner evidence cannot override a proven defect")
    task = state["graph"]["tasks"][node["task"]]
    require(report["files"] == snapshot(root, task["scope"]), "Verifier candidate changed")
    if state["final_review"]["launch"] != "disabled":
        accepted_review(root, state, node["id"])
    candidate = candidate_identity(root, state, node)
    obligations = owner_obligations(state, node)
    for key, answer in responses.items():
        item = report["verifier_assessments"].get(key)
        require(
            item is not None
            and item["status"] == "missing"
            and item["observation"] == answer["question"],
            f"Owner answer must match the open Verifier question for {key}",
        )
        require(
            answer["status"] != "waived" or key.startswith("dod:"),
            "Only a DoD clause can be waived",
        )
        require(key not in prior or prior[key]["answer"] == answer, f"Owner already answered {key}")
    return {
        **saved,
        **{
            key: {
                "answer": answer,
                "dispatch_id": dispatch["dispatch_id"],
                "candidate": candidate,
                "obligation": obligations[key],
            }
            for key, answer in responses.items()
        },
    }


def resolves_review_question(
    root: Path, before: ReviewReportRef, after: ReviewReportRef, questions: dict[str, str]
) -> bool:
    if (
        before["review_id"] != after["review_id"]
        or before["snapshot_id"] != after["snapshot_id"]
        or after["version"] <= before["version"]
    ):
        return False
    repository = current_database().processes
    previous = read_report(repository, root, before)
    current = read_report(repository, root, after)
    if (current["pipeline_status"], current["code_verdict"]) != ("COMPLETE", "APPROVE"):
        return False
    prior = {entry["question"]["id"] for entry in previous["question_answers"]}
    for entry in current["question_answers"]:
        question = entry["question"]
        if question["id"] not in prior and question["question"] == questions.get(
            question["criterion_id"]
        ):
            return True
    return False


def task_criteria(state: State, node: Node) -> dict[str, tuple[str, Criterion]]:
    task = state["graph"]["tasks"][node["task"]]
    primary = task["source"]
    selected = set(task["acceptance_ids"])
    criteria: dict[str, tuple[str, Criterion]] = {}
    for source_id, source in state["graph"]["sources"].items():
        if source_id != primary and task["kind"] != "integration":
            continue
        for item in source["acceptance"]:
            key = item["id"] if source_id == primary else f"{source_id}:{item['id']}"
            if key in selected:
                criteria[key] = (source_id, item)
    for item in task.get("local_acceptance_criteria", []):
        key = "local:" + item["id"]
        require(key not in criteria, f"Ambiguous task criterion: {key}")
        criteria[key] = (primary, item)
    return criteria


def source_locator(state: State, source_id: str) -> str:
    source = state["graph"]["sources"][source_id]
    return source.get("path") or f"implement:{state['run_id']}/{source_id}"


def verifier_requirements(state: State, node: Node) -> dict[str, dict[str, str]]:
    task = state["graph"]["tasks"][node["task"]]
    requirements = {
        "task-goal": {
            "source": source_locator(state, task["source"]),
            "requirement": task["outcome"],
        },
        **{
            key: {
                "source": f"{source_locator(state, source_id)}#{item['id']}",
                "requirement": item["requirement"],
            }
            for key, (source_id, item) in task_criteria(state, node).items()
        },
    }
    project = state["config"]["_project"]["data"]
    for key, document in project.get("documents", {}).items():
        if document.get("category") == "definition-of-done":
            path = Path(state["workspace"]) / document["path"]
            require(str(path) in state["config"]["_documents"], "Definition of Done is not pinned")
            content = acceptance_guard(context.accepted_bytes, state["config"], path).decode(
                "utf-8"
            )
            clauses = dod_clauses(content)
            require(clauses, f"No assessable clauses in Definition of Done: {document['path']}")
            for line, clause in clauses.items():
                requirements[f"dod:{key}:L{line}"] = {
                    "source": f"{document['path']}#L{line}",
                    "requirement": clause,
                }
    return requirements


def has_forbidden_verdict(report: Mapping[str, object]) -> bool:
    return "verdict" in report


def validate_verifier_report(
    root: Path,
    state: State,
    node: Node,
    report: Report,
    *,
    managed_commit: ManagedWorktreeCommit | None = None,
) -> set[str]:
    if not is_verifier(state, node):
        return set()
    require(
        not has_forbidden_verdict(report),
        "Verifier records criterion assessments and a whole-task outcome",
    )
    requirements = verifier_requirements(state, node)
    assessments = report.get("verifier_assessments")
    require(
        assessments is not None and assessments.keys() == requirements.keys(),
        "Verifier must assess the goal and every assigned criterion",
    )
    assert assessments is not None
    owner = owner_records(root, state, node)
    prior_owner = prior_owner_records(root, state, node)
    for key, assessment in assessments.items():
        require(
            assessment["source"] == requirements[key]["source"],
            f"Verifier assessment source changed for {key}",
        )
        require(
            assessment["status"] == "missing" or bool(assessment["evidence"]),
            f"Verifier assessment needs primary evidence for {key}",
        )
        require(
            assessment["status"] != "not_applicable" or key.startswith("dod:"),
            f"Only a Definition of Done clause can be assessed as not applicable: {key}",
        )
        reuse = assessment.get("owner_decision_reuse")
        if reuse:
            require(
                assessment["status"] in {"risk_accepted", "waived"} and key in prior_owner,
                f"Verifier assessment requires an applicable prior owner decision for {key}",
            )
        if assessment["status"] in {"owner_observed", "risk_accepted", "waived"}:
            recorded = prior_owner.get(key) if reuse else owner.get(key)
            require(
                recorded is not None
                and recorded["answer"]["status"] == assessment["status"]
                and recorded["answer"]["reference"] in assessment["evidence"],
                f"Verifier assessment requires the recorded owner decision for {key}",
            )
    states = {assessment["status"] for assessment in assessments.values()}
    expected = "FAIL" if "defect" in states else "BLOCKED" if "missing" in states else "PASS"
    require(report["outcome"] == expected, "Verifier outcome must follow its criterion assessments")
    if report["outcome"] == "PASS" and state["final_review"]["launch"] != "disabled":
        return accepted_review(root, state, node["id"], managed_commit=managed_commit)
    return set()
