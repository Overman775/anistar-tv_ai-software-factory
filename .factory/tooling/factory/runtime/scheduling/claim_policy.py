"""Decide resource contention against an already validated checkout snapshot."""

from uuid import NAMESPACE_URL, uuid5

from factory.runtime.contracts import Node, State
from factory.runtime.workflow_core import require


def assignment_ticket(run_id: str, revision: int, node_id: str, attempt: int) -> str:
    """The same permitted attempt has the same identity in every CLI process."""
    return uuid5(NAMESPACE_URL, f"overfactory/{run_id}/{revision}/{node_id}/{attempt}").hex


def waiting_tasks(state: State) -> set[str]:
    """Keep question holds local to the originating task and current attempt."""
    tasks = {node["id"]: node["task"] for node in state["graph"]["nodes"]}
    waiting: set[str] = set()
    for question in state.get("pilot_questions", {}).values():
        node = question["node_id"]
        attempt = state["nodes"].get(node)
        if (
            attempt is not None
            and attempt.get("dispatch_id") == question["dispatch_id"]
            and attempt["status"] in {"running", "unknown"}
            and state.get("epochs", {}).get(question["agent_id"], 0) == question["epoch"]
            and question["delivery"] in {"open", "saved", "unknown"}
        ):
            waiting.add(tasks[node])
    return waiting


def private_writer(state: State, node: Node) -> bool:
    return bool(state.get("parallel_worktree") and node.get("owns"))


def check_contention(
    s: State, nodes: dict[str, Node], node: Node, *, has_active_commands: bool
) -> None:
    from factory.runtime.workflow_graph import overlaps

    busy = [k for k, v in s["nodes"].items() if v["status"] in {"reserved", "running", "unknown"}]
    for k in busy:
        other = nodes[k]
        require(
            node["agent"] is None or node["agent"] != other["agent"],
            "One active turn per logical agent",
        )
        require(
            not overlaps(node.get("owns", []), other.get("owns", [])),
            "QUEUED_OWNERSHIP",
        )
        require(
            not set(node.get("resources", [])) & set(other.get("resources", [])),
            "QUEUED_RESOURCE",
        )
        if private_writer(s, node) and private_writer(s, other) and node["task"] != other["task"]:
            continue
        require(not (node.get("owns") and other.get("owns")), "QUEUED_COPY")
        require(
            not (node.get("owns") or other.get("owns")),
            "QUEUED_SNAPSHOT",
        )
    require(
        not has_active_commands
        or not (node.get("owns") or "project-checks" in node.get("resources", [])),
        "QUEUED_COMMAND_RESOURCE",
    )
    cycle = s.get("final_review")
    require(
        not node.get("owns")
        or not any(
            not binding.get("report")
            and (binding.get("review_id") or cycle is not None and cycle["launch"] == "auto")
            for binding in s.get("review_bindings", {}).values()
        ),
        "QUEUED_SNAPSHOT",
    )
