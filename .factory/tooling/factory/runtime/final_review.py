"""Connect a final Implement assignment to a pinned Code Review result."""

import subprocess
from contextlib import chdir
from pathlib import Path
from typing import Any

from factory.database.provider import current_database
from factory.git_environment import checkout_environment
from factory.processes.records import ProcessRun
from factory.review import cycle_runtime, review_run, rule_package, selection
from factory.review.command_plan import stages_for
from factory.review.protocol.evidence import validate_tool_results
from factory.review.protocol.plan import review_checks
from factory.review.protocol.shapes import LocalSnapshot, ReviewContext
from factory.review.render_review_report import render_report_text
from factory.review.report_versions import versioned_report
from factory.runtime import verifier
from factory.runtime.contracts import (
    Config,
    FinalReview,
    Graph,
    Node,
    ReviewBinding,
    State,
    agent_key,
)
from factory.runtime.workflow_config import effective_review_grouping
from factory.runtime.workflow_core import graph_identity, require
from factory.tasks.contracts import Task


def settings(root: Path, config: Config) -> FinalReview | None:
    if "verifier" not in config["_defaults"]:
        require(
            "review_launch" not in config.get("implement", {}),
            "implement.review_launch requires a Verifier profile",
        )
        return None
    launch = config.get("implement", {}).get("review_launch", "auto")
    mode = config.get("review", {}).get("mode", "auto")
    base = None
    if launch != "disabled":
        result = subprocess.run(
            ["git", "--no-optional-locks", "rev-parse", "--verify", "HEAD^{commit}"],
            cwd=root,
            env=checkout_environment(),
            check=False,
            capture_output=True,
            text=True,
        )
        require(result.returncode == 0, "Final Code Review requires an accepted Git baseline")
        base = result.stdout.strip()
    return {
        "base_sha": base,
        "launch": launch,
        "mode": mode,
        "grouping": effective_review_grouping(config),
    }


def configure_verifier(graph: Graph, config: Config) -> None:
    """Keep early Judge checks. Give the final review-stage assignment to Verifier."""
    profile = config["_defaults"]["verifier"]
    for task_id, task in graph["tasks"].items():
        if len(graph["tasks"]) > 1 and task["kind"] != "integration":
            continue
        steps = [n for n in graph["nodes"] if n["task"] == task_id]
        steps = retain_focused_verification(graph, steps, task)
        accept = next(n for n in steps if n["stage"] == "accept")
        agent = f"verifier-{task_id}"
        graph["agents"][agent] = {"role": "verifier", "profile": profile}
        reviewed = [n for n in steps if n["stage"] == "review"]
        if reviewed:
            for node in reviewed:
                node["agent"] = agent
            continue
        key = f"verifier-{task_id}"
        graph["nodes"].append(
            {
                "task": task_id,
                "id": key,
                "stage": "review",
                "agent": agent,
                "owns": [],
                "depends_on": accept["depends_on"],
                "resources": [],
            }
        )
        accept["depends_on"] = [key]


def retain_focused_verification(graph: Graph, steps: list[Node], task: Task) -> list[Node]:
    focused = [
        check["id"]
        for check in task["required_checks"]
        if (check["kind"] == "observation" and check.get("assessor") != "judge")
        or (check["kind"] != "observation" and check["execution"].get("mode") == "filtered")
    ]
    full = [n for n in steps if n["stage"] == "verify" and "required_check_ids" not in n]
    if full and focused:
        full[0]["required_check_ids"] = focused
        full = full[1:]
    for check in full:
        graph["nodes"].remove(check)
        for dependent in graph["nodes"]:
            dependent["depends_on"] = list(
                dict.fromkeys(
                    prerequisite
                    for key in dependent["depends_on"]
                    for prerequisite in (check["depends_on"] if key == check["id"] else [key])
                )
            )
    return [node for node in steps if node not in full]


def request(state: State, node: Node) -> dict[str, Any]:
    task = state["graph"]["tasks"][node["task"]]
    sources = state["graph"]["sources"]
    criteria = verifier.task_criteria(state, node)
    requirements = [
        {"id": key, "source_id": source_id, "text": item["requirement"]}
        for key, (source_id, item) in criteria.items()
    ] or [{"id": "task-goal", "source_id": task["source"], "text": task["outcome"]}]
    policy = state["config"]["_project"]
    registered = {
        check["id"]: check
        for gate in policy["data"].get("gates", [])
        for check in gate.get("checks", [])
        if set(gate["at"]) & {"code-review.complete", "implement.verify"}
    }
    return {
        "mode": "local",
        "target": task["outcome"],
        "base_sha": state["final_review"]["base_sha"],
        "scope_files": sorted(task["scope"]),
        "project_profile": (Path(policy["profile_root"]) / Path(policy["path"]).name).as_posix(),
        "additional_checks": [
            {
                "id": check["id"],
                "kind": check["kind"],
                "method": check["method"],
                "execution": check["execution"],
                **(
                    {"after": registered[check["id"]]["after"]}
                    if check["id"] in registered and registered[check["id"]].get("after")
                    else {}
                ),
            }
            for check in task["required_checks"]
            if check["kind"] != "observation"
            and not check["execution"].get("outputs")
            and check["execution"].get("mode") != "filtered"
        ],
        **({"policy_decisions": task["policy_decisions"]} if "policy_decisions" in task else {}),
        "context": {
            "sources": [
                {
                    "id": source_id,
                    "locator": verifier.source_locator(state, source_id),
                    "content": sources[source_id]["snapshot"],
                    "captured_at": state["run_id"],
                }
                for source_id in sorted(
                    {task["source"], *(item["source_id"] for item in requirements)}
                )
            ],
            "requirements": requirements,
            "limitations": [],
            "pr": None,
        },
        "command_selection_reason": "Registered checks from the accepted project policy apply to this change.",
    }


def binding_key(state: State, node: Node, snapshot_id: str) -> str:
    obligations = verifier.review_obligations(state, node)
    return "implement-review-" + graph_identity(
        [state["run_id"], node["id"], snapshot_id, obligations]
    )


def _requirements(context: ReviewContext) -> set[tuple[str, str, str, str]]:
    sources = {item["id"]: (item["locator"], item["content"]) for item in context["sources"]}
    return {
        (entry["id"], entry["text"], *sources[entry["source_id"]])
        for entry in context["requirements"]
    }


def require_manual_context(manifest: dict[str, Any], raw: dict[str, Any]) -> None:
    expected = raw["context"]
    actual = manifest["context"]
    require(
        manifest["target"] == raw["target"]
        and _requirements(actual) == _requirements(expected)
        and {(item["locator"], item["content"]) for item in expected["sources"]}
        <= {(item["locator"], item["content"]) for item in actual["sources"]},
        "Manual Review task or accepted requirements differ from Implement",
    )


def require_manual_plan(manifest: dict[str, Any], raw: dict[str, Any]) -> None:
    decisions = manifest.get("policy_decisions", {})
    expected_decisions = raw.get("policy_decisions", {})
    require(
        all(decisions.get(key) == value for key, value in expected_decisions.items()),
        "Manual Review project decisions differ from Implement",
    )
    projected = {
        **manifest,
        "additional_checks": raw["additional_checks"],
        "policy_decisions": expected_decisions,
    }
    expected = review_checks(projected)
    projected["checks"] = expected
    actual = {check["id"]: check for check in manifest["checks"]}
    require(
        all(
            actual.get(check["id"]) == check
            and stages_for(manifest, check["id"]) == stages_for(projected, check["id"])
            for check in expected
        ),
        "Manual Review does not cover the Implement command plan",
    )


def preferred_mutation_author(
    state: State, node: Node, candidate: LocalSnapshot
) -> dict[str, str] | None:
    observed = {
        path: value["sha256"] if value is not None else "DELETED"
        for path, value in candidate["observed"].items()
    }
    active_handles = {
        item.get("handle")
        for item in state["nodes"].values()
        if item["status"] in {"reserved", "running", "unknown"}
    }
    for writer in state["graph"]["nodes"]:
        if writer["task"] != node["task"] or not set(candidate["files"]) <= set(
            writer.get("owns", [])
        ):
            continue
        dispatch = state["nodes"][writer["id"]]
        handle = dispatch.get("handle")
        report = dispatch.get("report")
        agent = state["graph"]["agents"][agent_key(writer)]
        if (
            agent["role"] != "implementer"
            or dispatch["status"] != "done"
            or not handle
            or handle in active_handles
            or report is None
            or report["files"] != observed
        ):
            continue
        return {
            "handle": handle,
            "role": "implementer",
            "snapshot_id": candidate["id"],
            "profile": dispatch.get("profile", agent["profile"]),
            "instructions": graph_identity(state["config"]["_files"]),
            "context": graph_identity(
                [report["source_hash"], observed, state["config"]["_project"]["hash"]]
            ),
        }
    return None


def require_manual_publication(
    run: ProcessRun,
    report: dict[str, Any],
    manifest: dict[str, Any],
    mode: str,
) -> None:
    status = report["pipeline_status"]
    stage = report.get("completed_stage")
    pinned = run.subject.get("rules_policy")
    if pinned:
        require(
            report.get("rules_policy_id") == pinned["id"], "Review report uses another rule policy"
        )
        if stage == "empty_scope":
            rows = manifest.get("selection", [])
            require(
                status == "COMPLETE"
                and bool(rows)
                and not manifest["scope_files"]
                and not manifest.get("selection_error")
                and all(row["role"] == "excluded" for row in rows)
                and report["selection_summary"] == selection.counts(rows)
                and not report.get("open_prior_findings")
                and not report.get("required_mutation_rechecks")
                and not run.state.facts["rule_package"]["calls"]
                and cycle_runtime.checks_green(run, manifest),
                "Review report does not prove a completely classified empty scope",
            )
            return
        if stage == "checks_failed":
            receipt = cycle_runtime.receipts(run).get(str(report.get("blocked_check") or ""))
            require(
                status == "INCOMPLETE"
                and bool(manifest["scope_files"])
                and receipt is not None
                and receipt["status"] in {"FAIL", "BLOCKED"}
                and receipt["snapshot_id"] == report["snapshot_id"]
                and report.get("check_receipts", {}).get(receipt["tool_id"], {}).get("attempt_id")
                == receipt["attempt_id"]
                and "rule_package" not in run.state.facts,
                "Review check stop needs the current failed receipt before reading",
            )
            assert receipt is not None
            _, _, errors, _ = validate_tool_results([receipt], manifest)
            require(
                not errors
                or receipt["status"] == "BLOCKED"
                and report["stop_reason"] == "execution_unknown",
                "Review check receipt is invalid",
            )
            return
        if status == "COMPLETE":
            require(
                stage == "reading" and cycle_runtime.checks_green(run, manifest),
                "Review report needs current green receipts and completed reading",
            )
    if status == "COMPLETE":
        levels = {"auto": 0, "low": 1, "medium": 2, "high": 3}
        depth = report.get("decision_route", {}).get("depth")
        require(
            depth in levels and levels[depth] >= levels[mode],
            "Manual Review depth is below the Implement floor",
        )


def public_binding(root: Path, binding: ReviewBinding) -> ReviewBinding:
    previous = binding.get("previous_report")
    if previous is None:
        return binding
    value = binding.copy()
    run_id = binding.get("review_id")
    if run_id is not None:
        try:
            current = current_database().processes.get(root, run_id)
        except ValueError, KeyError, OSError:
            current = None
        if current is not None and (prior := current.subject.get("previous_review")):
            if prior.get("prior_reference_visible") and prior.get("reference") == previous:
                return value
    value.pop("previous_report", None)
    return value


def sync(
    root: Path,
    state: State,
    node: Node,
    binding: ReviewBinding,
    candidate: LocalSnapshot,
    manual_run: str | None,
) -> tuple[dict[str, Any], ReviewBinding]:
    repo = current_database().processes
    launch = state["final_review"]["launch"]
    raw = request(state, node)
    with chdir(root):
        if "review_id" in binding:
            run_id = binding["review_id"]
            require(
                manual_run is None or review_run.identifier(manual_run) == run_id,
                "Another Review is already pinned",
            )
            run = repo.get(root, run_id)
        elif launch == "manual":
            require(manual_run is not None, "Waiting for a manual Code Review ID")
            assert manual_run is not None
            run = repo.get(root, review_run.identifier(manual_run))
        else:
            require(manual_run is None, "Built-in Review owns this node's run")
            opened = review_run.initialize_request(
                raw,
                binding["key"],
                candidate=candidate,
                mode=state["final_review"]["mode"],
                grouping_limits=state["final_review"].get("grouping"),
                preferred_author=preferred_mutation_author(state, node, candidate),
                previous_report=binding.get("previous_report"),
            )
            run = repo.get(root, opened["run_id"])
        saved_policy = rule_package.pinned_policy(run)
        manifest = run.subject["manifest"]
        policy = manifest["project_policy"]
        accepted = state["config"]["_project"]
        accepted_root = Path(accepted["path"]).parent
        require(
            (Path(policy["profile_root"]) / policy["manifest"]).as_posix() == raw["project_profile"]
            and policy["profile"] == accepted["data"]
            and all(
                accepted["files"].get(str(accepted_root / path)) == digest
                for path, digest in policy["files"].items()
            ),
            "Review project policy differs from the accepted Implement policy",
        )
        require(
            manifest.get("snapshot_id") == binding["snapshot_id"],
            "Review snapshot differs from Implement",
        )
        if launch == "manual":
            previous = binding.get("previous_report")
            if previous is not None:
                require(
                    run.subject.get("previous_review", {}).get("reference") == previous,
                    "Manual Review must include the previous accepted report",
                )
            require(
                set(manifest["local_snapshot"]["observed"]) == set(candidate["observed"]),
                "Manual Review scope differs from Implement",
            )
            require_manual_context(manifest, raw)
            require_manual_plan(manifest, raw)
            if "review_id" not in binding:
                expected = rule_package.accepted(
                    root,
                    Path(state["config"]["_path"]).parent,
                    candidate["base_sha"],
                    raw["project_profile"],
                    has_scope=bool(selection.visible_paths(candidate.get("selection", []))),
                    grouping=effective_review_grouping(state["config"]),
                )
                require(
                    saved_policy["id"] == expected["id"]
                    and run.subject["review_grouping"]
                    == effective_review_grouping(state["config"]),
                    "Manual Review rules, filters or grouping differ from the accepted Implement policy",
                )
        new: ReviewBinding = {**binding, "review_id": run.run_id}
        publication: dict[str, Any] | None = None
        if run.state.facts.get("final"):
            reference, report = versioned_report(run)
            if launch == "manual":
                require_manual_publication(run, report, manifest, state["final_review"]["mode"])
            prior = new.get("report")
            if prior is None or reference["version"] > prior["version"]:
                new["report"] = reference
            publication = {
                "reference": reference,
                "markdown": render_report_text(report, reference),
                **{
                    key: report[key]
                    for key in ("rule_warnings", "behavior_effects", "recheck_summary")
                    if key in report
                },
            }
        return {
            "run_id": run.run_id,
            **review_run.inspect(run, manifest),
            "publication": publication,
        }, new
