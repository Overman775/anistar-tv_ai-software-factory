#!/usr/bin/env python3
"""Validated run ledger for an agent-driven workflow. Does not call a model."""

from __future__ import annotations

import tempfile
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Literal, overload

from pydantic import ConfigDict, TypeAdapter, ValidationError

from factory.decisions.decision_contract import (
    preserve_obligations as preserve_obligations,
)
from factory.graphs.definition import load as load_definitions
from factory.graphs.definition import parse
from factory.isolated_runs.binding import (
    Binding,
    TaskDispatch,
    control_directory,
    managed_worker_admission,
    mutation,
    read_binding,
    read_terminal_intent,
    request_worker,
    require_copy_grant,
    runtime_fingerprint,
)
from factory.isolated_runs.contracts import owned_outputs
from factory.maintenance import identity, reservation
from factory.paths import FACTORY_ROOT as FACTORY_ROOT
from factory.project.profile_io import check_frozen
from factory.project.profile_rules import boundary_gates as boundary_gates
from factory.project.profile_rules import project_checks as project_checks
from factory.review.local_snapshot import matches_git_start
from factory.review.protocol.shapes import ImprovementStart
from factory.runtime import final_review, teacher, verification, verifier, workflow_query
from factory.runtime.commands import evidence as check_evidence
from factory.runtime.commands.evidence import check_generated, check_receipts
from factory.runtime.commands.process import execute_check as execute_check
from factory.runtime.contracts import (
    ApprovalRequest,
    CommandResult,
    CorrectionRecord,
    EngineVerification,
    LockedGraph,
    LockedSource,
    Nonblank,
    PendingCheck,
    Report,
    ReportDraft,
    RetroNote,
    ReviewBinding,
    VerifierOwnerRecord,
)
from factory.runtime.contracts import Config as Config
from factory.runtime.contracts import Dispatch as Dispatch
from factory.runtime.contracts import ExecutionReceipt as ExecutionReceipt
from factory.runtime.contracts import Graph as Graph
from factory.runtime.contracts import Node as Node
from factory.runtime.contracts import State as State
from factory.runtime.contracts import agent_key as agent_key
from factory.runtime.history import report_history
from factory.runtime.observability import acpx_usage as telemetry
from factory.runtime.observability.usage import Measurement
from factory.runtime.reports import acceptance as acceptance
from factory.runtime.reports import approval, finish_requirements, write_handoff
from factory.runtime.reports import review_findings as review_findings
from factory.runtime.reports import transition_gates as transition_gates
from factory.runtime.run_journal import LEDGER_EVENT as LEDGER_EVENT
from factory.runtime.run_journal import RunJournal
from factory.runtime.scheduling import dispatch, intake, lifecycle_graph, recovery_graph
from factory.runtime.scheduling import escalation as escalation
from factory.runtime.scheduling.assignment import implement_packet as implement_packet
from factory.runtime.scheduling.attempt_graph import advance, invalidate
from factory.runtime.scheduling.orchestrator_graph import (
    Accept,
    Assign,
    Checkpoint,
    Hold,
    Verify,
    assignment_ticket,
    orchestrator_graph,
)
from factory.runtime.scheduling.run_sessions import RunSessions
from factory.runtime.transitions import checks, packets, reports, revisions
from factory.runtime.transitions.revisions import (
    has_prior_dispatch_evidence as has_prior_dispatch_evidence,
)
from factory.runtime.transitions.revisions import (
    preserve_task_guards as preserve_task_guards,
)
from factory.runtime.transitions.revisions import (
    validate_assignment_change as validate_assignment_change,
)
from factory.runtime.transport.evidence import accepted_prompt, pending_transports
from factory.runtime.workflow_config import (
    check_capabilities as check_capabilities,
)
from factory.runtime.workflow_config import check_config as check_config
from factory.runtime.workflow_config import freeze_project as freeze_project
from factory.runtime.workflow_config import load_config as load_config
from factory.runtime.workflow_config import pool as pool
from factory.runtime.workflow_config import reconcile_source_documents, verify_instruction_pin
from factory.runtime.workflow_core import Invalid as Invalid
from factory.runtime.workflow_core import acceptance_guard as acceptance_guard
from factory.runtime.workflow_core import digest as digest
from factory.runtime.workflow_core import graph_identity
from factory.runtime.workflow_core import relative as relative
from factory.runtime.workflow_core import require as require
from factory.runtime.workflow_core import snapshot as snapshot
from factory.runtime.workflow_graph import ancestors as ancestors
from factory.runtime.workflow_graph import (
    completed_nodes,
    expand_intake_checks,
    parse_graph,
    validate_assignment_lineage,
)
from factory.runtime.workflow_graph import diagram as diagram
from factory.runtime.workflow_graph import overlaps as overlaps
from factory.runtime.workflow_graph import validate_graph as validate_graph
from factory.runtime.workflow_sources import lock_source as lock_source
from factory.runtime.workspace import (
    ManagedWorktreeCommit,
    accepted_commit,
    check_workspace,
    checkout_ref,
    commit_managed_candidate,
    managed_worktree_commit,
    plan_managed_terminal,
    verify_managed_terminal,
)
from factory.tasks.contracts import Task as Task
from factory.validation import validation_message

TASK_HANDOFFS = TypeAdapter[dict[str, str]](dict[str, Nonblank], config=ConfigDict(strict=True))


class Ledger(RunJournal):
    """Public workflow commands for one checkout."""

    def init(
        self,
        graph: Graph,
        config: Config,
        *,
        config_pin: str | None = None,
        pilot_bundle_sha256: str | None = None,
        accepted_sources: dict[str, LockedSource] | None = None,
        managed_intake_sha256: str | None = None,
        parallel_worktree: bool = False,
        improvement_start: ImprovementStart | None = None,
    ) -> State:
        if config_pin is not None:
            verify_instruction_pin(config, config_pin)
        check_workspace(self.root, config)
        definitions = load_definitions(Path(config["_path"]).parent / "graphs", "implement")
        orchestrator_graph(definitions)
        write_handoff.assignment_program(tuple(sorted(definitions.items())))
        role = parse("implement", definitions["implement"]).assignments.get("teacher")
        require(role is not None, "Implement needs a Teacher assignment binding")
        assert role is not None
        teacher.validate_delivery(role, teacher.teacher_definitions(definitions, role))
        input_graph = graph
        graph = expand_intake_checks(graph, config)
        intake.configure(graph, config, definitions)
        cycle = final_review.settings(self.root, config)
        if cycle is not None:
            if improvement_start is not None and cycle["launch"] == "manual":
                require(
                    cycle["base_sha"] is not None
                    and matches_git_start(self.root, cycle["base_sha"], improvement_start),
                    "Manual Review requires approved files matching Git at self-improvement start",
                )
            final_review.configure_verifier(graph, config)
        require(
            not finish_requirements.supplemental_nodes(graph),
            "Named verification checks must be in the applicable task plan",
        )
        require(
            not any(
                "diagnosis_for" in node or "diagnostic_probe_for" in node for node in graph["nodes"]
            ),
            "Diagnosis and probe bindings need current Ledger evidence",
        )
        validate_graph(graph, config, self.root)
        validate_assignment_lineage(graph, config)
        acceptance_guard(check_frozen, config["_files"])
        config = freeze_project(config, graph, self.root)
        for task in graph["tasks"].values():
            for p in task["scope"]:
                relative(self.root, p)
        for node in graph["nodes"]:
            for p in node.get("owns", []):
                relative(self.root, p)
        if accepted_sources is not None:
            require(
                graph["sources"] == accepted_sources,
                "Ledger graph differs from the accepted source",
            )
        # Refuse incompatible storage before creating a reservation or taking a lock.
        self.runs.has_current(self.root)
        with (
            reservation(self.root),
            mutation(self.root, config=config["_path"]) as run_id,
            self.locked(),
        ):
            require(
                not self.runs.has_current(self.root),
                "Existing run: resume or archive/clean it first",
            )
            locked_graph: LockedGraph = {
                **graph,
                "sources": (
                    accepted_sources
                    if accepted_sources is not None
                    else {k: lock_source(self.root, src) for k, src in graph["sources"].items()}
                ),
            }
            reconcile_source_documents(config, self.root, locked_graph["sources"])
            if any(
                "decomposition_run" in source or source["kind"] == "factory_decompose_task"
                for source in locked_graph["sources"].values()
            ):
                validate_graph(locked_graph, config, self.root)
            state: State = {
                "definitions": definitions,
                "contract_baseline": snapshot(
                    self.root,
                    sorted(
                        {
                            path
                            for interface, docs in config["_project"]["data"]
                            .get("public_contracts", {})
                            .items()
                            for path in (interface, *docs)
                        }
                    ),
                ),
                "lesson_run_checkout": checkout_ref(self.root),
                "run_id": run_id or "run-" + uuid.uuid4().hex[:12],
                "origin": "managed" if run_id is not None else "direct",
                "revision": 1,
                "status": "active",
                "workspace": str(self.root),
                "graph": locked_graph,
                "config": config,
                "events": [],
                "counters": {},
                "sessions": {},
                "handle_owners": {},
                "nodes": {n["id"]: {"status": "pending", "attempt": 0} for n in graph["nodes"]},
            }
            if cycle is not None:
                state["final_review"] = cycle
            if improvement_start is not None:
                state["improvement_start"] = improvement_start
            if pilot_bundle_sha256 is not None:
                state["pilot_bundle_sha256"] = pilot_bundle_sha256
            if managed_intake_sha256 is not None:
                state["managed_intake_sha256"] = managed_intake_sha256
            if run_id is not None and managed_worker_admission(self.root, config["_path"]):
                state["isolated_workers"] = True
            if (
                parallel_worktree
                and len({node["task"] for node in graph["nodes"] if node.get("owns")}) > 1
            ):
                require(state.get("isolated_workers"), "Concurrent tasks require managed workers")
                state["parallel_worktree"] = True
            check_config(state)
            self.save(state, "created")
            input_graph["sources"] = parse_graph(locked_graph)["sources"]
            return state

    def packet(self, node_id: str) -> dict[str, Any]:
        return packets.packet(self, node_id)

    def prepare_packet(self, node_id: str, *, with_diagnostics: bool = False) -> dict[str, Any]:
        return packets.prepare_packet(self, node_id, with_diagnostics=with_diagnostics)

    def packet_dispatch(
        self, s: State, node_id: str, *, runner: str = "native"
    ) -> tuple[Node, Dispatch]:
        return packets.packet_dispatch(self, s, node_id, runner=runner)

    def issue_file(self, node_id: str, bootstrap: object, *, recipient: str) -> dict[str, Any]:
        return packets.issue_file(self, node_id, bootstrap, recipient=recipient)

    def confirm_file(
        self, node_id: str, bootstrap: object, received: str, *, recipient: str
    ) -> None:
        with self.locked(wait=True):
            packets.confirm_packet_locked(
                self,
                self.read(),
                node_id,
                bootstrap,
                received,
                recipient=recipient,
                native_file=True,
            )

    def read_packet(
        self,
        node_id: str,
        bootstrap: object,
        chunk: int,
        received: str | None = None,
        *,
        recipient: str | None = None,
    ) -> dict[str, Any]:
        with self.locked(wait=True):
            return packets.read_packet_locked(
                self, self.read(), node_id, bootstrap, chunk, received, recipient=recipient
            )

    @staticmethod
    def packet_recipient(dispatch: Dispatch, recipient: str | None) -> str:
        return packets.packet_recipient(dispatch, recipient)

    def confirm_packet(
        self,
        node_id: str,
        bootstrap: object,
        received: str = "",
        materials: str = "",
        *,
        recipient: str | None = None,
    ) -> None:
        with self.locked(wait=True):
            packets.confirm_packet_locked(
                self, self.read(), node_id, bootstrap, received, materials, recipient=recipient
            )

    def set_paused(self, reason: str | None) -> None:
        with reservation(self.root):
            lifecycle_graph.set_paused(self, reason)

    def acknowledge_result(self, node_id: str, dispatch_id: str) -> None:
        with self.locked():
            state = self.read()
            ref = state.get("report_index", {}).get(dispatch_id)
            require(
                ref is not None and ref["node_id"] == node_id,
                "Result dispatch is stale or unavailable",
            )
            processed = state.setdefault("processed_results", [])
            if dispatch_id not in processed:
                processed.append(dispatch_id)
                self.save(state, "result_acknowledged", node=node_id, dispatch_id=dispatch_id)

    def next_actions(self, after: str | None = None) -> dict[str, Any]:
        with self.locked():
            return workflow_query.next_actions(self, self.read(), after, jobs=self.jobs)

    def verify(self, node_id: str, ticket: str) -> EngineVerification | PendingCheck:
        """Continue one scheduled verification with the original command identities."""
        with reservation(self.root), mutation(self.root), self.locked(wait=True):
            state = self.read()
            check_config(state)
            nodes = validate_graph(state["graph"], state["config"], self.root)
            require(
                node_id in nodes and nodes[node_id]["stage"] == "verify",
                "Expected engine verification node",
            )
            node = nodes[node_id]
            attempt = state["nodes"][node_id]
            if attempt.get("dispatch_id") == ticket and (
                result := attempt.get("engine_verification")
            ):
                if result["outcome"] == "PASS":
                    self.check_sources(state, state["graph"]["tasks"][node["task"]])
                    self.check_engine_verification(state, node)
                elif result["outcome"] == "FAIL":
                    self.check_sources(state, state["graph"]["tasks"][node["task"]])
                    self.check_engine_failure(state, node)
                return result
            checkpoint = Checkpoint(state, nodes, self)
            permit = checkpoint.evaluate([node_id])[node_id]
            if isinstance(permit, Hold):
                raise Invalid(permit.reason)
            require(isinstance(permit, Verify), "Verification is not ready")
            if attempt["status"] == "pending":
                number = attempt["attempt"] + 1
                require(
                    ticket
                    == assignment_ticket(state["run_id"], state["revision"], node_id, number),
                    "Missing or stale verification ticket; read workflow status",
                )
                state["nodes"][node_id] = {
                    "status": advance(attempt, "start_verification"),
                    "attempt": number,
                    "dispatch_id": ticket,
                }
                self.save(state, "verification_started", node=node_id, dispatch_id=ticket)
            else:
                require(attempt.get("dispatch_id") == ticket, "Verification attempt changed")
            obligations = finish_requirements.for_node(state, node, engine=True)
            profile = state["config"]["_project"]["data"]
            order = finish_requirements.ordered_commands(
                profile,
                [
                    check
                    for check in obligations["allowed_checks"]
                    if check["kind"] != "observation"
                ],
            )
        blockers: dict[str, str] = {}
        stopped_by: tuple[int, str] | None = None
        for spec in order:
            cid = spec["id"]
            cost = finish_requirements.command_priority(profile, spec)
            current = self.read()
            known = any(
                rec["node_id"] == node_id
                and rec["dispatch_id"] == ticket
                and rec["spec"]["id"] == cid
                for rec in current.get("executions", {}).values()
            )
            if stopped_by is not None and cost > stopped_by[0] and not known:
                blockers[cid] = f"Not run after unsuccessful check {stopped_by[1]}"
                continue
            try:
                op = verification.prepare(self, node_id, cid)
                require(op.dispatch_id == ticket, "Verification attempt changed")
                command = verification.execute(self, op)
            except checks.PendingPacketDelivery:
                # The running attempt can continue under this ticket after acknowledgement.
                raise
            except (Invalid, OSError) as exc:
                blockers[cid] = str(exc)
                stopped_by = min(stopped_by, (cost, cid)) if stopped_by else (cost, cid)
                continue
            if command["result"] == "RUNNING":
                return command
            if command["result"] != "PASS" and cid not in obligations.get("approval_policies", {}):
                stopped_by = min(stopped_by, (cost, cid)) if stopped_by else (cost, cid)
        with mutation(self.root), self.locked(wait=True):
            state = self.read()
            attempt = state["nodes"][node_id]
            require(attempt.get("dispatch_id") == ticket, "Verification attempt changed")
            if result := attempt.get("engine_verification"):
                return result
            verification.require_attempt(state, node)
            pending = self.active_commands(state)
            require(not pending, "Reconcile the original command before advancing verification")
            result = checks.engine_evidence(self, state, node, blockers)
            attempt["engine_verification"] = result
            passed = result["outcome"] == "PASS"
            attempt["status"] = advance(attempt, "pass" if passed else "fail")
            if not passed:
                attempt["reason"] = "; ".join(
                    f"{cid}: {reason}" for cid, reason in result["blockers"].items()
                )
            self.save(
                state,
                "verification_finished",
                node=node_id,
                dispatch_id=ticket,
                outcome=result["outcome"],
            )
            return result

    def check_engine_failure(self, state: State, node: Node) -> EngineVerification:
        result = state["nodes"][node["id"]].get("engine_verification")
        require(
            result is not None and result["outcome"] == "FAIL", "Need a current failed verification"
        )
        assert result is not None
        current = checks.engine_evidence(self, state, node, {})
        require(current["outcome"] == "FAIL", "Verification failure evidence is stale")
        require(current["receipts"] == result["receipts"], "Verification failure receipts changed")
        return result

    def check_engine_verification(self, state: State, node: Node) -> None:
        current = checks.engine_evidence(self, state, node, {})
        require(
            current["outcome"] == "PASS"
            and current == state["nodes"][node["id"]].get("engine_verification"),
            f"Missing or stale engine verification: {node['id']}",
        )

    def check_diagnostic_evidence(self, state: State, diagnostic: Node) -> None:
        attempt = state["nodes"][diagnostic["id"]]
        report = attempt["report"]
        reference = attempt["report_ref"]
        materials = [
            *report.get("role_material", []),
            *(row["material"] for row in attempt.get("role_records", [])),
        ]
        probes = {
            node["id"]: node
            for node in state["graph"]["nodes"]
            if node.get("diagnostic_probe_for") == reference["dispatch_id"]
        }
        for execution in sorted({ref for row in materials for ref in row.get("receipts", [])}):
            try:
                record = state["executions"][execution]
                probe = probes[record["node_id"]]
                require(
                    record["spec"]
                    in finish_requirements.for_node(state, probe, engine=True)["allowed_checks"],
                    "Diagnostic probe command is no longer assigned",
                )
                check_receipts(
                    self.root,
                    state,
                    probe["id"],
                    [record["result"]],
                    complete=False,
                    require_pass=False,
                    engine=True,
                )
            except (ValueError, OSError, KeyError) as exc:
                raise escalation.StaleDiagnosticEvidence(
                    f"Diagnosis {diagnostic['id']} uses stale probe {execution}: {exc}. "
                    f"Refresh with workflow retry {diagnostic['id']} recovery "
                    f"'Refresh stale probe' {reference['sha256']} --dispatch {reference['dispatch_id']}"
                ) from exc

    def claim(
        self,
        node_id: str,
        *,
        ticket: str | None = None,
        dry_run: bool = False,
        task_copy: TaskDispatch | None = None,
    ) -> dict[str, object]:
        with (
            nullcontext() if dry_run else reservation(self.root),
            nullcontext() if dry_run else mutation(self.root),
            nullcontext() if dry_run else self.locked(wait=True),
        ):
            s = self.read()
            require(s["status"] == "active", "Run is not active")
            check_config(s)
            nodes = validate_graph(s["graph"], s["config"], self.root)
            validate_assignment_lineage(s["graph"], s["config"], s.get("corrections", []))
            n, current = nodes[node_id], s["nodes"][node_id]
            require(n["stage"] != "verify", "Use workflow verify for an engine verification")
            if ticket and ticket == current.get("dispatch_id"):
                return {
                    "run_id": s["run_id"],
                    "node_id": node_id,
                    "dispatch_id": ticket,
                    "status": current["status"],
                    "replayed": True,
                    "action": "reconcile",
                }
            checkpoint = Checkpoint(s, nodes, self, enqueue_assignment=not dry_run)
            permit = checkpoint.evaluate([node_id])[node_id]
            if isinstance(permit, Hold):
                if current["status"] != "pending":
                    raise Invalid(f"Already dispatched or unresolved: {permit.reason}")
                raise Invalid(permit.reason)
            require(n["stage"] != "accept", "Use accept for orchestrator node")
            if not isinstance(permit, Assign):
                raise Invalid("Already dispatched or unresolved; never redispatch blindly")
            p, profile_id = permit.pool, permit.profile
            expected = assignment_ticket(
                s["run_id"], s["revision"], node_id, current["attempt"] + 1
            )
            require(
                (dry_run and ticket is None) or expected == ticket,
                "Missing or stale assignment ticket; read workflow status",
            )
            assignment = report_history.assignment(s, n, self.finish_requirements(s, n))
            if dry_run:
                return {
                    "dry_run": True,
                    "run_id": s["run_id"],
                    "node_id": node_id,
                    "profile": profile_id,
                    "pool": p,
                    "attempt": current["attempt"] + 1,
                    "current_status": current["status"],
                    "planned_status": "reserved",
                    "ticket": expected,
                }
            repair = dispatch.repair_reservation(s, n)
            private = bool(s.get("parallel_worktree") and n.get("owns"))
            require(private == (task_copy is not None), "Writer requires its reserved task copy")
            if task_copy is not None:
                require(
                    task_copy.task == n["task"]
                    and task_copy.node == node_id
                    and task_copy.generation == s.get("epochs", {}).get(agent_key(n), 0)
                    and task_copy.operation_key
                    == graph_identity([s["run_id"], expected, "prompt"]),
                    "Task checkout belongs to another assignment",
                )
                task_copy.grant.verify()
            if s.get("isolated_workers"):
                request_worker(s["run_id"], expected, p, task_copy=task_copy)
            current.update(
                {
                    "status": advance(current, "claim"),
                    "dispatch_id": expected,
                    "pool": p,
                    "profile": profile_id,
                    "role": s["graph"]["agents"][agent_key(n)]["role"],
                    "attempt": current["attempt"] + 1,
                }
            )
            current["assignment"] = assignment
            if current["role"] == "implementer" and current["attempt"] == 1 and n.get("owns"):
                current["initial_owned_files"] = snapshot(
                    self.root,
                    [
                        path
                        for path in s["graph"]["tasks"][n["task"]]["scope"]
                        if overlaps([path], n["owns"])
                    ],
                )
            if current["role"] == "doc-writer" and n.get("owns"):
                current["document_baseline"] = snapshot(self.root, n["owns"])
            self.save(
                s,
                "reserved",
                route=checkpoint.paths[node_id],
                node=node_id,
                dispatch_id=current["dispatch_id"],
                role=current["role"],
                harness=s["config"]["profiles"][profile_id].get("harness"),
                **({"repair": repair} if repair is not None else {}),
            )
            profile = s["config"]["profiles"][profile_id]
            model = s["config"]["models"][profile["model"]]
            return {
                "run_id": s["run_id"],
                "node": n,
                "dispatch": current,
                "delivery": {
                    "action": permit.action,
                    "runner": permit.runner,
                    "model_id": model["id"],
                    "effort": model.get("effort"),
                    "handle": permit.handle,
                    "dispatch_id": expected,
                },
                "profile": profile,
            }

    def bind(
        self, node_id: str, handle: str, model: str, *, expected_dispatch: str | None = None
    ) -> None:
        with mutation(self.root), self.locked():
            s = self.read()
            n = next(n for n in s["graph"]["nodes"] if n["id"] == node_id)
            v = s["nodes"][node_id]
            require(
                expected_dispatch is None or expected_dispatch == v.get("dispatch_id"),
                "Stale session binding",
            )
            require(v["status"] == "reserved", "Bind only a reserved dispatch")
            dispatch = v.get("dispatch_id")
            if dispatch is not None:
                self.diagnostic_attempt = (node_id, dispatch)
            aid = agent_key(n)
            profile = s["config"]["profiles"][s["graph"]["agents"][aid]["profile"]]
            expected_model = s["config"]["models"][profile["model"]].get("id")
            RunSessions(s).bind(aid, handle, model, expected_model=expected_model)
            v.update({"status": advance(v, "bind"), "handle": handle})
            self.save(
                s, "bound", node=node_id, dispatch_id=v["dispatch_id"], handle=handle, model=model
            )

    @overload
    def run_check(
        self,
        node_id: str,
        check_id: str,
        request_id: str | None = None,
        *,
        expected_dispatch: str | None = None,
        dry_run: Literal[False] = False,
    ) -> CommandResult | PendingCheck: ...

    @overload
    def run_check(
        self,
        node_id: str,
        check_id: str,
        request_id: str | None = None,
        *,
        expected_dispatch: str | None = None,
        dry_run: bool,
    ) -> CommandResult | PendingCheck | dict[str, object]: ...

    def run_check(
        self,
        node_id: str,
        check_id: str,
        request_id: str | None = None,
        *,
        expected_dispatch: str | None = None,
        dry_run: bool = False,
    ) -> CommandResult | PendingCheck | dict[str, object]:
        if not dry_run:
            require_copy_grant(self.root)
        return checks.run_check(
            self,
            node_id,
            check_id,
            request_id,
            expected_dispatch=expected_dispatch,
            dry_run=dry_run,
        )

    @staticmethod
    def active_commands(state: State) -> dict[str, ExecutionReceipt]:
        return check_evidence.active_commands(state)

    def reconcile_check(
        self, rid: str, abandon_unstarted: bool = False
    ) -> CommandResult | PendingCheck:
        return checks.reconcile_check(self, rid, abandon_unstarted)

    def check_results(self, rid: str) -> list[CommandResult]:
        return checks.check_results(self, rid)

    def finish_requirements(
        self, state: State, node: Node
    ) -> finish_requirements.FinishRequirements:
        return finish_requirements.for_node(state, node)

    @staticmethod
    def report_scope(
        node: Node, task: Task, report: Report | ReportDraft, deferred_writer: bool
    ) -> list[str]:
        return reports.report_scope(node, task, report, deferred_writer)

    def prepare_report(
        self,
        node_id: str,
        draft: object,
        receipt_ids: list[str],
        *,
        submit: bool = False,
        expected_generation: int | None = None,
        expected_handle: str | None = None,
        expected_operation_key: str | None = None,
    ) -> Report:
        return reports.prepare_report(
            self,
            node_id,
            draft,
            receipt_ids,
            submit=submit,
            expected_generation=expected_generation,
            expected_handle=expected_handle,
            expected_operation_key=expected_operation_key,
        )

    def finish(self, node_id: str, raw: object, *, usage: list[Measurement] | None = None) -> None:
        # Runtime facts are derived from current evidence.
        reports.finish(self, node_id, raw, usage=usage)

    def unknown(self, node_id: str, reason: str, *, expected_dispatch: str | None = None) -> None:
        with self.locked():
            s = self.read()
            dispatch.check_identity(s["nodes"][node_id], expected_dispatch)
            dispatch.mark_unknown(s["nodes"][node_id], reason)
            self.save(s, "unknown", node=node_id, reason=reason)

    def resolve(
        self, node_id: str, status: str, evidence: str, *, expected_dispatch: str | None = None
    ) -> None:
        with self.locked():
            s = self.read()
            v = s["nodes"][node_id]
            dispatch.check_identity(v, expected_dispatch)
            recorded_status = status
            if status == "not-received":
                require(expected_dispatch, "Confirm non-delivery against the exact dispatch ID")
                assert expected_dispatch is not None
                require(
                    v["status"] == "unknown" and v.get("handle") and v.get("prompt_submitted"),
                    "Need an unknown ACP prompt with its bound session",
                )
                require(
                    accepted_prompt(s, expected_dispatch) is None,
                    "ACP already returned a receipt for this prompt",
                )
                require(
                    not pending_transports(
                        self.root, s, dispatch_id=expected_dispatch, mutating_only=True
                    ),
                    "ACP transport still needs reconciliation",
                )
                v["prompt_submitted"] = False
                status = "running"
            if status in {"blocked", "reserved"} and "dispatch_id" in v:
                pending_transports(self.root, s, dispatch_id=v["dispatch_id"], mutating_only=True)
            dispatch.reconcile(v, status, evidence)
            details = {"dispatch_id": expected_dispatch} if expected_dispatch else {}
            self.save(
                s,
                "reconciled",
                node=node_id,
                status=recorded_status,
                evidence=evidence,
                **details,
            )

    def replace_session(
        self, agent_id: str, reason: str, terminal_evidence: str, handoff: str | dict[str, str]
    ) -> None:
        with self.locked():
            s = self.read()
            require(
                reason and terminal_evidence and handoff,
                "Need reason, old terminal evidence and handoff",
            )
            require(agent_id in s["graph"]["agents"], "Unknown agent")
            validate_assignment_lineage(s["graph"], s["config"], s.get("corrections", []))
            own = [n["id"] for n in s["graph"]["nodes"] if n.get("agent") == agent_id]
            require(
                not any(s["nodes"][k]["status"] in {"reserved", "running", "unknown"} for k in own),
                "Resolve active/unknown assignments before session replacement",
            )
            tasks = {n["task"] for n in s["graph"]["nodes"] if n.get("agent") == agent_id}
            if isinstance(handoff, str):
                require(
                    len(tasks) == 1, "Multi-task replacement needs one handoff per assigned task"
                )
                handoff = {next(iter(tasks)): handoff}
            try:
                handoffs = TASK_HANDOFFS.validate_python(handoff)
            except ValidationError as exc:
                raise Invalid(
                    validation_message("Invalid task handoff", exc, TASK_HANDOFFS)
                ) from None
            require(set(handoffs) == tasks, "Replacement needs one handoff per assigned task")
            previous = RunSessions(s).replace(agent_id)
            proofs: list[str] = []
            for question in s.get("pilot_questions", {}).values():
                if (
                    question["agent_id"] == agent_id
                    and "waiting_generation" not in question
                    and question["delivery"] in {"open", "saved", "unknown"}
                ):
                    question["delivery"] = "closed"
                    if question.get("receipt_path"):
                        proofs.append(question["receipt_path"])
            self.save(
                s,
                "session_replaced",
                agent=agent_id,
                previous=previous,
                reason=reason,
                terminal_evidence=terminal_evidence,
                task_handoffs=handoffs,
            )
            for proof in proofs:
                path = Path(proof)
                require(
                    path.parent == Path(tempfile.gettempdir())
                    and path.name.startswith("factory-answer-proof-"),
                    "Invalid answer proof path",
                )
                path.unlink(missing_ok=True)

    def expand_scope(self, task_id: str, paths: list[str], reason: str) -> None:
        revisions.expand_scope(self, task_id, paths, reason)

    def revise(
        self,
        graph: Graph | LockedGraph,
        reason: str,
        *,
        retry_tests: tuple[str, str, str, str] | None = None,
    ) -> None:
        revisions.revise(self, graph, reason, retry_tests=retry_tests)

    def _revise_managed_correction(
        self,
        graph: Graph | LockedGraph,
        reason: str,
        *,
        retry_tests: tuple[str, str, str, str] | None = None,
    ) -> None:
        revisions.revise(self, graph, reason, retry_tests=retry_tests, managed_correction=True)

    def reintake(
        self,
        graph: Graph | LockedGraph,
        reason: str,
        authorization: str,
        *,
        documents: list[str] | None = None,
    ) -> None:
        revisions.reintake(self, graph, reason, authorization, documents=documents)

    def retry(
        self,
        node_id: str,
        stage: str,
        reason: str,
        terminal_evidence: str,
        *,
        dry_run: bool = False,
        expected_dispatch: str | None = None,
        evidence_dispatch: str | None = None,
        readiness_dispatch: str | None = None,
    ) -> dict[str, object] | None:
        with nullcontext() if dry_run else self.locked():
            return recovery_graph.execute(
                self,
                self.read(),
                recovery_graph.Retry(
                    node_id,
                    stage,
                    reason,
                    terminal_evidence,
                    dry_run,
                    expected_dispatch,
                    evidence_dispatch,
                    readiness_dispatch,
                ),
            )

    def correct(self, node_id: str, request: object) -> CorrectionRecord:
        with self.locked():
            state = self.read()
            require(state["status"] == "active", "Run is not active")
            require(not state.get("pause_reason"), "Run is paused by user")
            require(not self.active_commands(state), "Unresolved project commands")
            check_config(state)
            try:
                return escalation.correct(self, state, node_id, request)
            except Invalid:
                raise
            except ValueError as exc:
                raise Invalid(str(exc)) from exc

    def resume_task(self, task_id: str, evidence: str, *, stop_id: str | None = None) -> None:
        with reservation(self.root), self.locked():
            recovery_graph.execute(
                self, self.read(), recovery_graph.ResumeTask(task_id, evidence, stop_id)
            )

    def request_approval(self, node_id: str, dispatch_id: str, raw: object) -> ApprovalRequest:
        with reservation(self.root), mutation(self.root), self.locked(wait=True):
            state = self.read()
            require(
                state["status"] == "active" and not state.get("pause_reason"),
                "Run is not available for approval",
            )
            require(not self.active_commands(state), "Unresolved project commands")
            require(
                all(
                    attempt["status"] not in {"reserved", "running", "unknown"}
                    for attempt in state["nodes"].values()
                ),
                "Quiesce the runtime before requesting approval",
            )
            check_config(state)
            nodes = validate_graph(state["graph"], state["config"], self.root)
            node = nodes[node_id]
            require(
                node["stage"] == "verify" and node["agent"] is None,
                "Approval belongs to engine verification",
            )
            dispatch_ = state["nodes"][node_id]
            require(dispatch_.get("dispatch_id") == dispatch_id, "Stale verification dispatch")
            task = state["graph"]["tasks"][node["task"]]
            self.check_sources(state, task)
            request = approval.bind_engine_request(self.root, state, node, task, raw)
            validate_graph(
                approval.expanded_graph(state, node, request), state["config"], self.root
            )
            if existing := dispatch_.get("engine_approval"):
                require(request == existing, "Conflicting approval request already recorded")
                return existing
            dispatch_["engine_approval"] = request
            self.save(
                state,
                "approval_requested",
                node=node_id,
                dispatch_id=dispatch_id,
                request_id=request["id"],
            )
            return request

    def resume_approved(self, node_id: str, request_id: str, evidence: str) -> None:
        with reservation(self.root), mutation(self.root), self.locked():
            recovery_graph.execute(
                self, self.read(), recovery_graph.ResumeApproval(node_id, request_id, evidence)
            )

    def _verified_review_checks(
        self, state: State, nodes: dict[str, Node], node: Node
    ) -> frozenset[str]:
        if state["final_review"]["launch"] != "auto":
            return frozenset()
        required = final_review.engine_only_checks(state, node)
        if not required:
            return frozenset()
        current: set[str] = set()
        for key in ancestors(nodes, node["id"]):
            prior = nodes[key]
            attempt = state["nodes"][key]
            evidence = attempt.get("engine_verification")
            if (
                prior["task"] != node["task"]
                or prior["stage"] != "verify"
                or attempt["status"] != "done"
                or not evidence
            ):
                continue
            covered = required & evidence["receipts"].keys()
            if covered:
                self.check_engine_verification(state, prior)
                current.update(covered)
        require(
            current == required,
            "Missing current Implement verification for Review: "
            + ", ".join(sorted(required - current)),
        )
        return frozenset(current)

    def sync_review(
        self, node_id: str, manual_run: str | None = None, *, dry_run: bool = False
    ) -> dict[str, Any]:
        with (
            nullcontext() if dry_run else mutation(self.root),
            nullcontext() if dry_run else self.locked(wait=True),
        ):
            state = self.read()
            check_config(state)
            nodes = validate_graph(state["graph"], state["config"], self.root)
            node = nodes[node_id]
            require(verifier.is_verifier(state, node), "Need a final Verifier node")
            cycle = state["final_review"]
            require(cycle["launch"] != "disabled", "Final Review is not enabled for this task")
            checkpoint = Checkpoint(state, nodes, self)
            permit = checkpoint.evaluate([node_id])[node_id]
            questions = verifier.review_questions(state, node)
            existing = state.get("review_bindings", {}).get(node_id)
            completed = bool(
                existing
                and existing.get("report")
                and state["nodes"][node_id]["status"] == "done"
                and not any(
                    n["task"] == node["task"]
                    and n["stage"] == "accept"
                    and state["nodes"][key]["status"] == "done"
                    for key, n in nodes.items()
                )
            )
            if questions or completed:
                checkpoint.authorize()
                require(
                    not checkpoint.commands and not checkpoint.active, "Unresolved project work"
                )
                require(completed or node_id in checkpoint.ready, "Dependencies not complete")
                require(
                    not checkpoint.source_stops.get(node["task"]),
                    "External prerequisites are not resolved",
                )
                self.check_sources(state, state["graph"]["tasks"][node["task"]])
            require(
                bool(questions)
                or completed
                or isinstance(permit, Assign)
                or isinstance(permit, Hold)
                and permit.required == "review_sync",
                "Final Verifier boundary is not ready for Review",
            )
            engine_verified = self._verified_review_checks(state, nodes, node)
            obligations = verifier.review_obligations(state, node)
            if existing is not None and existing["obligations"] != obligations:
                existing = None
            if existing is not None:
                verifier.ensure_review_binding_available(self.root, existing)
            candidate = verifier.capture_candidate(self.root, state, node)
            require(
                not (questions or completed)
                or existing is not None
                and existing["snapshot_id"] == candidate["id"],
                "Verifier follow-up requires the original Review snapshot",
            )
            previous = None
            if existing is not None and existing["snapshot_id"] != candidate["id"]:
                previous = existing.get("report") or existing.get("previous_report")
                existing = None
            binding: ReviewBinding = existing or {
                "key": final_review.binding_key(state, node, candidate["id"]),
                "snapshot_id": candidate["id"],
                "obligations": obligations,
            }
            if previous is not None:
                binding["previous_report"] = previous
            if dry_run:
                return {
                    "node": node_id,
                    "launch": cycle["launch"],
                    **final_review.public_binding(self.root, binding),
                }
            if existing is None:
                if cycle["launch"] == "auto":
                    # A child may commit before review_linked. Retry its exact intake
                    # even when Verify has issued new receipts for the same subject.
                    binding["intake_receipts"] = final_review.verification_receipts(state, node)
                state.setdefault("review_bindings", {})[node_id] = binding
                self.save(
                    state,
                    "review_reserved",
                    node=node_id,
                    request_id=binding["key"],
                    review_snapshot_id=binding["snapshot_id"],
                    review_obligations=binding["obligations"],
                )
            status, updated, review_origin = final_review.sync(
                self.root,
                state,
                node,
                binding,
                candidate,
                manual_run,
                engine_verified=engine_verified,
            )
            after = updated.get("report")
            outcome = verifier.review_outcome(self.root, updated)
            reopens = False
            if questions or completed:
                before = binding.get("report")
                reopens = (
                    before is not None
                    and after is not None
                    and after["version"] > before["version"]
                    and (
                        outcome is not None
                        and verifier.blocks_approval(outcome)
                        or bool(questions)
                        and verifier.resolves_review_question(self.root, before, after, questions)
                    )
                )
                if not reopens:
                    return {
                        **status,
                        "binding": final_review.public_binding(self.root, binding),
                        "latest_report": after,
                    }
            if updated != binding:
                state["review_bindings"][node_id] = updated
                previous_nodes = {}
                if reopens:
                    blocked = state["nodes"][node_id]
                    previous_nodes[node_id] = blocked
                    state["nodes"][node_id] = invalidate(blocked)
                self.save(
                    state,
                    "review_linked",
                    node=node_id,
                    request_id=binding["key"],
                    handoff=updated["review_id"],
                    review_origin_id=review_origin,
                    review_snapshot_id=binding["snapshot_id"],
                    **({"review_report": updated["report"]} if "report" in updated else {}),
                    **({"previous_nodes": previous_nodes} if previous_nodes else {}),
                    **({"sha256": updated["report"]["sha256"]} if "report" in updated else {}),
                )
            return {
                **status,
                "binding": final_review.public_binding(self.root, updated),
                "review_outcome": outcome,
            }

    def record_verifier_owner(self, node_id: str, raw: object) -> dict[str, VerifierOwnerRecord]:
        with self.locked(wait=True):
            state = self.read()
            check_config(state)
            nodes = validate_graph(state["graph"], state["config"], self.root)
            node = nodes[node_id]
            checkpoint = Checkpoint(state, nodes, self)
            checkpoint.authorize()
            require(not checkpoint.commands and not checkpoint.active, "Unresolved project work")
            require(node_id in checkpoint.ready, "Dependencies not complete")
            require(
                not checkpoint.source_stops.get(node["task"]),
                "External prerequisites are not resolved",
            )
            self.check_sources(state, state["graph"]["tasks"][node["task"]])
            prior = state.get("verifier_owner", {}).get(node_id, {})
            updated = verifier.owner_submission(self.root, state, node, raw)
            if updated == prior:
                return verifier.owner_records(self.root, state, node)
            blocked = state["nodes"][node_id]
            state.setdefault("verifier_owner", {})[node_id] = updated
            state["nodes"][node_id] = invalidate(blocked)
            self.save(
                state,
                "verifier_owner_recorded",
                node=node_id,
                previous_nodes={node_id: blocked},
                verifier_owner={
                    key: value for key, value in updated.items() if prior.get(key) != value
                },
            )
            return verifier.owner_records(self.root, state, node)

    def accept(self, node_id: str) -> None:
        with mutation(self.root), self.locked():
            s = self.read()
            check_config(s)
            nodes = validate_graph(s["graph"], s["config"], self.root)
            n = nodes[node_id]
            require(n["stage"] == "accept", "Not an acceptance node")
            validate_assignment_lineage(s["graph"], s["config"], s.get("corrections", []))
            checkpoint = Checkpoint(s, nodes, self)
            permit = checkpoint.evaluate([node_id])[node_id]
            if isinstance(permit, Hold):
                raise Invalid(permit.reason)
            if not isinstance(permit, Accept):
                raise Invalid("Already accepted")
            task = permit.task
            s["nodes"][node_id]["gate_result"] = transition_gates.stage_result(
                s,
                n,
                {
                    "outcome": "PASS",
                    "summary": "All current acceptance obligations passed",
                    "files": snapshot(self.root, task["scope"]),
                },
            )
            s["nodes"][node_id]["status"] = advance(s["nodes"][node_id], "accept")
            self.save(
                s,
                "accepted",
                node=node_id,
                route=checkpoint.paths[node_id],
                **teacher.acceptance_details(self.root, s, n),
            )

    def check_current_verification(
        self,
        state: State,
        node: Node,
        report: Report,
        stale_message: str,
        *,
        managed_commit: ManagedWorktreeCommit | None = None,
    ) -> set[str]:
        task = state["graph"]["tasks"][node["task"]]
        obligations = self.finish_requirements(state, node)
        acceptance_guard(finish_requirements.validate_pass, obligations, report)
        check_receipts(self.root, state, node["id"], report.get("checks", []), complete=False)
        require(report["files"] == snapshot(self.root, task["scope"]), stale_message)
        reviewed = verifier.validate_verifier_report(
            self.root, state, node, report, managed_commit=managed_commit
        )
        acceptance_guard(
            transition_gates.evaluate, state["config"]["_project"]["data"], node, task, report
        )
        return reviewed

    def _bound_terminal_scope(self, state: State, binding: Binding) -> frozenset[str]:
        require(
            Path(binding.workspace) == self.root
            and binding.run_id == state["run_id"]
            and binding.worker_scope is not None
            and binding.worker_scope.address.run_id == state["run_id"]
            and binding.worker_scope.resource_id == (binding.resource_id or str(self.root))
            and binding.runtime_sha256 == runtime_fingerprint(state)
            and binding.base_sha is not None,
            "Runtime journal does not match the bound candidate",
        )
        scope = owned_outputs(state["graph"])
        if binding.intake is not None:
            require(scope <= owned_outputs(binding.intake.graph), "Terminal output scope expanded")
        return scope

    def _managed_final_commit(self, state: State) -> ManagedWorktreeCommit | None:
        control = control_directory()
        if control is None or runtime_fingerprint(state) is None:
            return None
        binding = read_binding(control)
        if binding.worker_scope is None:
            return None
        scope = self._bound_terminal_scope(state, binding)
        return managed_worktree_commit(self.root, control, binding, scope)

    def check_completion(
        self,
        s: State,
        *,
        config_error: str | None = None,
        config_checked: bool = False,
        terminal_paths: frozenset[str] = frozenset(),
    ) -> None:
        require(not s.get("pause_reason"), "Run is paused by user")
        require(not self.active_commands(s), "Unresolved project commands")
        if config_error is not None:
            raise Invalid(config_error)
        if not config_checked:
            check_config(s)
        require(
            completed_nodes(s) == s["nodes"].keys(),
            "Unfinished nodes",
        )
        managed_commit = self._managed_final_commit(s)
        reviewed: set[str] = set()
        for tid, task in s["graph"]["tasks"].items():
            acceptance_guard(
                review_findings.gate,
                s,
                tid,
                snapshot(self.root, task["scope"]),
                s["graph"]["sources"][task["source"]]["hash"],
            )
        # Recheck every final acceptance, including cross-task invalidation.
        for n in s["graph"]["nodes"]:
            report = s["nodes"][n["id"]].get("report", {})
            check_generated(self.root, s, n["id"], report.get("checks", []))
            task = s["graph"]["tasks"][n["task"]]
            self.check_sources(s, task)
            current_final = len(s["graph"]["tasks"]) == 1 or task["kind"] == "integration"
            if current_final and n["stage"] == "verify" and "diagnostic_probe_for" not in n:
                self.check_engine_verification(s, n)
            if current_final and n["stage"] == "review":
                reviewed.update(
                    self.check_current_verification(
                        s,
                        n,
                        s["nodes"][n["id"]]["report"],
                        "Final evidence stale",
                        managed_commit=managed_commit,
                    )
                )
        if managed_commit is not None:
            terminal_paths |= managed_commit.changed_paths
        if terminal_paths and (review := s.get("final_review")) and review["launch"] != "disabled":
            require(
                terminal_paths <= reviewed,
                "Managed commit contains changes absent from the pinned Code Review",
            )

    def record_retro(self, run_id: str, incident: str, source: str, observation: str) -> None:
        with self.locked():
            state = self.read()
            require(
                state["run_id"] == run_id and state["status"] == "active", "Need the active run"
            )
            require(
                state["lesson_run_checkout"] == checkout_ref(self.root),
                "Need the run-level Teacher checkout",
            )
            note: RetroNote = {"source": source, "observation": observation}
            if not any(
                event.get("lesson_incident") == incident and event.get("lesson_retro") == note
                for event in state["events"]
            ):
                self.save(state, "retro_recorded", lesson_incident=incident, lesson_retro=note)

    def archive(
        self,
        outcome: str,
        summary: str,
        *,
        probe: telemetry.SessionProbe | None = None,
        authority: str | None = None,
    ) -> str:
        with mutation(self.root) as run_id:
            if run_id is None:
                require(authority is None, "Failure authority applies to a managed Implement run")
                return lifecycle_graph.archive(self, outcome, summary, probe)
            require(outcome in {"completed", "failed"}, "Use runs stop to cancel this run")
            require(
                authority is None or outcome == "failed",
                "Failure authority requires failed outcome",
            )
            if outcome == "completed":
                control = control_directory()
                assert control is not None
                binding = read_binding(control)
                if binding.worker_scope is not None:
                    return lifecycle_graph.archive(
                        self, outcome, summary, probe, managed=(control, binding)
                    )
            return lifecycle_graph.archive(
                self,
                "cancelled" if outcome == "failed" else outcome,
                summary,
                probe,
                accepted_sha=accepted_commit(self.root) if outcome == "completed" else None,
                failure=summary if outcome == "failed" else None,
                failure_authority=authority,
            )

    def archive_managed_worktree(self, summary: str) -> str:
        with mutation(self.root) as run_id:
            control = control_directory()
            require(run_id is not None and control is not None, "Need a managed Runtime binding")
            assert control is not None
            return lifecycle_graph.archive(
                self, "completed", summary, None, managed=(control, read_binding(control))
            )

    def finalize_managed_terminal(
        self, state: State, summary: str, directory: Path, binding: Binding
    ) -> str:
        scope = self._bound_terminal_scope(state, binding)
        plan = plan_managed_terminal(self.root, directory, binding, scope, summary)
        if state.get("parallel_worktree"):
            from factory.database.sqlite.isolated_run_registry import Registry
            from factory.isolated_runs.task_result import read_progress

            progress = read_progress(directory, Registry(self.root).get(state["run_id"]))
            require(
                progress.pending is None and progress.tree == plan.tree,
                "Terminal tree differs from the integrated Worktree candidate",
            )
        self.check_completion(state, terminal_paths=frozenset(plan.paths))
        accepted = commit_managed_candidate(self.root, directory, binding, plan)
        self.check_completion(state, terminal_paths=accepted.changed_paths)
        return accepted.sha

    def verify_archived_terminal(self, state: State, directory: Path, binding: Binding) -> None:
        self._bound_terminal_scope(state, binding)
        intent = read_terminal_intent(directory, binding)
        require(
            intent is not None
            and state.get("isolated_accepted_sha") == intent.commit
            and state.get("summary") == intent.summary,
            "Terminal archive differs from the managed Git intent",
        )
        assert intent is not None
        verify_managed_terminal(self.root, binding, intent)

    def clean(self) -> None:
        with self.locked():
            s = self.read()
            require(s["origin"] == "direct", "Control owns cleanup for a managed run")
            require(s["status"] in {"completed", "cancelled"}, "Keep resumable state")
            require("archive_path" in s, "Archive required before cleanup")
            paths = self.runs.cleanup_paths(self.root, s)
            original = identity(paths)
            require(
                paths == self.runs.cleanup_paths(self.root, s) and original == identity(paths),
                "Working artifacts changed after cleanup preview",
            )
            for path, expected in zip(paths, original, strict=True):
                require(
                    expected is not None and identity((path,)) == (expected,),
                    f"Working artifact changed before disposal: {path.name}",
                )
                path.unlink()
            self.runs.release_current(self.root, s["run_id"])
