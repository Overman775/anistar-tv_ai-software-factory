"""Identity, replay and reconciliation rules of a recorded project check."""

from dataclasses import dataclass

from factory.runtime.contracts import CompositeStage, Dispatch, ExecutionReceipt, PendingCheck
from factory.runtime.workflow_core import graph_identity, require


@dataclass(frozen=True)
class CheckExecution:
    execution_id: str
    receipt: ExecutionReceipt

    @staticmethod
    def request_key(run: str, node: str, dispatch: str | None, request: str) -> str:
        require(request.strip(), "Execution request ID required")
        return graph_identity([run, node, dispatch, request])

    def matches_stage(self, stage: CompositeStage, child: ExecutionReceipt) -> bool:
        """A child and its parent share one launch, authority and candidate."""
        parent = self.receipt
        return (
            child.get("composite_parent") == self.execution_id
            and child["run_id"] == parent["run_id"]
            and child["node_id"] == parent["node_id"]
            and child["dispatch_id"] == parent["dispatch_id"]
            and child["request_id"] == parent["request_id"]
            and child["source_hash"] == parent["source_hash"]
            and child.get("engine_grant") == parent.get("engine_grant")
            and child["spec"] == stage["spec"]
            and child["output"] == stage["output"]
            and stage["execution_id"] == f"{self.execution_id}-{stage['spec']['id']}"
            and "result" in child
            and child["result"]["execution_id"] == stage["execution_id"]
            and not child.get("composite_stages")
            and not child["spec"]["execution"].get("stages")
            and (
                parent["status"] != "PASS"
                or (
                    child["status"] == "PASS"
                    and child["input_scope"] == parent["input_scope"]
                    and child["files"] == parent["files"]
                )
            )
        )

    def require_same_check(self, check_id: str) -> None:
        require(
            self.receipt["spec"]["id"] == check_id,
            "Execution request ID already refers to different commands",
        )

    def pending(self) -> PendingCheck:
        return {
            "id": self.receipt["spec"]["id"],
            "execution_id": self.execution_id,
            "result": "RUNNING",
        }

    def belongs_to_running_dispatch(self, dispatch: Dispatch) -> bool:
        return (
            dispatch["status"] == "running"
            and dispatch.get("dispatch_id") == self.receipt["dispatch_id"]
        )

    def require_abandonable(self, *, owner_registered: bool) -> None:
        require(self.receipt["status"] == "RUNNING", "Cannot abandon a finished execution")
        require(
            not owner_registered,
            "Cannot abandon a registered process; reconcile after its group terminates",
        )
