"""Final whole-task verification against the accepted source and technical evidence."""

import re
from contextlib import chdir
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from factory.context import context
from factory.database.provider import current_database
from factory.review import local_snapshot, subject
from factory.review.protocol.shapes import ReviewReportRef
from factory.review.report_versions import read_report, versioned_report
from factory.runtime.contracts import (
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
    graph_identity,
    require,
    snapshot,
)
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


def accepted_review(root: Path, state: State, node_id: str) -> None:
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
    candidate = run.subject["manifest"]["local_snapshot"]
    require(local_snapshot.matches_checkout(candidate, root), "Code Review candidate changed")
    with chdir(root):
        acceptance_guard(subject.fresh, run.subject)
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


def validate_verifier_report(root: Path, state: State, node: Node, report: Report) -> None:
    if not is_verifier(state, node):
        return
    require(
        "verdict" not in report, "Verifier records criterion assessments and a whole-task outcome"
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
        accepted_review(root, state, node["id"])
