"""Decide resource contention against an already validated checkout snapshot."""

from uuid import NAMESPACE_URL, uuid5

from factory.runtime.contracts import Node, State, active_commands
from factory.runtime.workflow_core import Invalid, require


def assignment_ticket(run_id: str, revision: int, node_id: str, attempt: int) -> str:
    """The same permitted attempt has the same identity in every CLI process."""
    return uuid5(NAMESPACE_URL, f"overfactory/{run_id}/{revision}/{node_id}/{attempt}").hex


def next_ticket(state: State, node_id: str) -> str:
    return assignment_ticket(
        state["run_id"], state["revision"], node_id, state["nodes"][node_id]["attempt"] + 1
    )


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


def shared_readiness(state: State, requests: set[str]) -> dict[str, bool]:
    """Keep a queued ticket's position while its checkout or task is unavailable."""

    from factory.runtime.workflow_graph import completed_nodes, execution_graph

    nodes = {node["id"]: node for node in state["graph"]["nodes"]}
    eligible = execution_graph(nodes).ready(completed_nodes(state))
    held = waiting_tasks(state) | state.get("escalation_stops", {}).keys()
    paused = bool(state.get("pause_reason"))
    commands = bool(active_commands(state))
    ready: dict[str, bool] = {}
    for key, attempt in state["nodes"].items():
        if attempt["status"] != "pending":
            continue
        ticket = next_ticket(state, key)
        if ticket not in requests:
            continue
        node = nodes[key]
        ready[ticket] = not paused and node["task"] not in held and key in eligible
        if ready[ticket]:
            try:
                check_contention(state, nodes, node, has_active_commands=commands)
            except Invalid:
                ready[ticket] = False
    return ready
