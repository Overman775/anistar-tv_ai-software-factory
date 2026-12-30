"""Locations owned by this installed factory bundle."""

from pathlib import Path

TOOLING_ROOT = Path(__file__).resolve().parents[1]
FACTORY_ROOT = TOOLING_ROOT.parent
TOOLS = TOOLING_ROOT
BIN = TOOLING_ROOT / "bin"
PACKAGE = TOOLING_ROOT / "factory"
TESTS = TOOLING_ROOT / "tests"

MEMORY = ".factory/memory"
ISOLATED_RUN_MEMORY = f"{MEMORY}/isolated-runs"

# Container locations shared by Control and the receiver.
WORKSPACE = "/workspace"
SCRATCH = "/factory-run"
RUNTIME = "/factory-runtime"
RUNTIME_PYTHON = "/opt/factory-runtime/bin/python"
DOCKER_REVIEW_TOOLS = "/run/overfactory-review"

# Relative locations inside the launcher-selected personal installation.
LOCAL_ENGINE = "engine"
LOCAL_METHOD = Path("factories") / "current"
LOCAL_PROJECTS = "projects"
