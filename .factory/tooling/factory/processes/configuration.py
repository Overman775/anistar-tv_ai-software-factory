"""Compose process policy with the authenticated project store."""

from pathlib import Path

from factory.database.sqlite.adapter import installed_method, project_store
from factory.paths import FACTORY_ROOT
from factory.runtime.contracts import Config
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import require


def process_config(root: Path, selected: Path | None) -> Path:
    """Select the process policy against the authenticated installation."""
    method = installed_method(root)
    if method is None:
        return (selected or FACTORY_ROOT / "factory.yaml").resolve()
    config = method / "factory.yaml"
    require(
        selected is None or selected.absolute() == config,
        "Configuration differs from the bound Factory",
    )
    return config


def load_process_config(root: Path, selected: Path | None = None) -> Config:
    config = process_config(root, selected)
    state = project_store(root)
    if state is None:
        return load_config(config)
    return load_config(config, installation=state.installation, workspace_root=root)
