"""Receiver admission preserves managed read-only graphs and legacy Pilot rules."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from factory.isolated_runs import binding as binding_rules
from factory.isolated_runs import macos_worker, receiver_driver, receiver_read
from factory.runtime.workflow_core import Invalid


@pytest.fixture
def pilot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[MagicMock, MagicMock, MagicMock, MagicMock]:
    binding = MagicMock()
    binding.workspace = str(tmp_path)
    binding.mode = "shared"
    binding.native_local = True
    binding.worker_scope = "project"
    ledger = MagicMock()
    ledger.runs.has_current.return_value = True
    ledger.read.return_value = {
        "status": "active",
        "graph": {"nodes": [{"id": "explore-inspect", "stage": "explore"}]},
        "config": {},
        "events": [],
        "isolated_question": None,
    }
    routes = MagicMock()
    scheduler = MagicMock()
    for name, value in {
        "_LocalLedger": MagicMock(return_value=ledger),
        "Ledger": MagicMock(return_value=ledger),
        "check_shared_checkout": MagicMock(),
        "_check_local_start": MagicMock(),
        "_pilot_sandbox": MagicMock(return_value=None),
        "_local_question_driver": MagicMock(),
        "drive_managed_worktree_graph": scheduler,
        "atomic_json": MagicMock(),
    }.items():
        monkeypatch.setattr(receiver_driver, name, value)
    monkeypatch.setattr(binding_rules, "bound_environment", MagicMock(return_value={}))
    monkeypatch.setattr(receiver_read, "validate_pilot_journal", MagicMock())
    monkeypatch.setattr(macos_worker, "validate_native_local_routes", routes)
    monkeypatch.setattr(macos_worker, "recover_interrupted_attempts", MagicMock())
    return binding, ledger, routes, scheduler


@pytest.mark.level("integration")
def test_managed_read_only_graph_reaches_scheduler(
    pilot: tuple[MagicMock, MagicMock, MagicMock, MagicMock],
) -> None:
    binding, ledger, routes, scheduler = pilot
    receiver_driver.start_pilot(Path(binding.workspace), binding, None)
    routes.assert_called_once_with(ledger.read.return_value["graph"], {})
    scheduler.assert_called_once()
    assert scheduler.call_args.args[0] is ledger
    assert ledger.read.return_value["graph"]["nodes"] == [
        {"id": "explore-inspect", "stage": "explore"}
    ]


@pytest.mark.level("integration")
def test_managed_read_only_graph_still_validates_routes(
    pilot: tuple[MagicMock, MagicMock, MagicMock, MagicMock],
) -> None:
    binding, _, routes, scheduler = pilot
    routes.side_effect = Invalid("invalid native route")
    with pytest.raises(Invalid, match="invalid native route"):
        receiver_driver.start_pilot(Path(binding.workspace), binding, None)
    scheduler.assert_not_called()


@pytest.mark.level("integration")
def test_managed_writer_reaches_scheduler(
    pilot: tuple[MagicMock, MagicMock, MagicMock, MagicMock],
) -> None:
    binding, ledger, routes, scheduler = pilot
    ledger.read.return_value["graph"]["nodes"] = [{"id": "work-refresh", "stage": "work"}]
    receiver_driver.start_pilot(Path(binding.workspace), binding, None)
    routes.assert_called_once()
    scheduler.assert_called_once()


@pytest.mark.level("integration")
def test_legacy_pilot_without_work_is_rejected(
    pilot: tuple[MagicMock, MagicMock, MagicMock, MagicMock],
) -> None:
    binding, _, routes, scheduler = pilot
    binding.worker_scope = None
    with pytest.raises(Invalid, match="Pilot requires a work assignment"):
        receiver_driver.start_pilot(Path(binding.workspace), binding, None)
    routes.assert_not_called()
    scheduler.assert_not_called()
