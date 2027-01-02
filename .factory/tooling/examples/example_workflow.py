"""Example for a project that registers the ui-regression check and owns its Makefile."""

from pathlib import Path

from factory.runtime.graph_inputs import ProposedGraph, propose


def proposal() -> ProposedGraph:
    return {
        "sources": {
            "request": {
                "text": "Correct the specified label; preserve behavior.",
                "acceptance": [
                    {
                        "id": "AC-01",
                        "applies_to": "global",
                        "requirement": "Specified label is shown without behavior change",
                        "verification": "Check the label and unchanged action",
                    }
                ],
            }
        },
        "agents": {
            "author": {"role": "implementer", "profile": "middle-implementer"},
        },
        "tasks": {
            "label": {
                "slice": "ui-copy",
                "source": "request",
                "outcome": "Specified label is shown",
                "reason": "Local copy-only change with direct oracle",
                "risk": "low",
                "kind": "fix",
                "independent_review": False,
                "scope": ["lib/example.dart"],
                "depends_on": [],
                "acceptance_ids": ["AC-01"],
                "required_checks": [
                    {
                        "id": "ui-regression",
                        "category": "project",
                        "criteria": ["AC-01"],
                        "method": "Run the project UI regression tests",
                        "kind": "tests",
                        "execution": {
                            "argv": ["make", "test"],
                            "cwd": ".",
                            "timeout_seconds": 600,
                            "inputs": ["Makefile"],
                        },
                    }
                ],
                "policy_decisions": {},
                "project_check_inputs": {},
            }
        },
        "nodes": [
            {
                "id": "write-label",
                "task": "label",
                "stage": "work",
                "agent": "author",
                "depends_on": [],
                "owns": ["lib/example.dart"],
                "resources": ["project-checks"],
            },
            {
                "id": "verify-label",
                "task": "label",
                "stage": "verify",
                "agent": None,
                "depends_on": ["write-label"],
                "owns": [],
                "resources": ["project-checks"],
            },
            {
                "id": "accept-label",
                "task": "label",
                "stage": "accept",
                "agent": None,
                "depends_on": ["verify-label"],
                "owns": [],
                "resources": [],
            },
        ],
    }


if __name__ == "__main__":
    print(propose(Path.cwd(), proposal()))
