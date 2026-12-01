"""Declarative Code Review routing shared with the Implement call."""

from dataclasses import replace

from factory.graphs.program import Operations
from factory.processes import routing
from factory.processes.records import ProcessRun
from factory.review import mutations


def operations() -> Operations:
    base = routing.register(
        ("intake", "command", "verification", "mutation", "archived"),
        "review_boundary",
        {
            "present_review": routing.offer("coordinate"),
            "run_project_check": routing.offer("check"),
            "verify_results": routing.offer("finish"),
            "review_history": routing.offer("history"),
        },
    )
    mutation = mutations.operations()
    return replace(
        base,
        actions={
            **base.actions,
            **mutation.actions,
            "embedded_review": routing.offer("coordinate"),
        },
        decisions={
            **base.decisions,
            **mutation.decisions,
            "review_invocation": {"standalone": lambda _: True, "embedded": lambda _: False},
        },
        inputs={**base.inputs, **mutation.inputs, "review_invocation": ProcessRun},
    )
