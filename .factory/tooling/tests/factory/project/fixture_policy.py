from __future__ import annotations

import sys

from factory.project.contracts import ProjectCheck, ProjectData


def fixture_profile() -> ProjectData:
    return {
        "id": "requests",
        "rules": {
            "coordinator": [{"id": "coord", "file": "coordinator.md"}],
            "worker": [
                {
                    "id": "server",
                    "for": {
                        "roles": ["implementer", "judge"],
                        "paths_any": ["services/api/**"],
                    },
                    "file": "backend.md",
                },
                {
                    "id": "browser",
                    "for": {
                        "roles": ["implementer", "judge"],
                        "paths_any": ["apps/web/**"],
                    },
                    "file": "frontend.md",
                },
            ],
        },
        "gates": [],
    }


def policy(checks: list[ProjectCheck] | None = None) -> ProjectData:
    return {
        "id": "gates",
        "gates": [{"id": "work-ready", "at": ["implement.work"], "checks": checks or [check()]}],
    }


def check(cid: str = "lint", code: int = 0) -> ProjectCheck:
    return {
        "id": cid,
        "level": "slice",
        "kind": "static",
        "method": "Fixture static check",
        "execution": {
            "argv": [sys.executable, "-c", f"raise SystemExit({code})"],
            "cwd": ".",
            "timeout_seconds": 10,
        },
    }
