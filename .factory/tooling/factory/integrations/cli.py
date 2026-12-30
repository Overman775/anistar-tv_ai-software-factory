"""CLI for selecting and maintaining project-local integrations."""

import argparse
from pathlib import Path
from typing import Literal

from factory.cli_output import emit_json
from factory.integrations import ocr
from factory.integrations.acpx import ACPX
from factory.integrations.contracts import ID, Backend, IntegrationError, load_card, local_directory
from factory.integrations.files import SHARED_COMPONENTS
from factory.integrations.graphify import GRAPHIFY
from factory.integrations.hooks import identities
from factory.integrations.service import Component, Result, hook_data, replace
from factory.integrations.sources import GIT_SKILL, target_source
from factory.maintenance import MaintenanceBlocked, blockers
from factory.paths import FACTORY_ROOT
from factory.project.profile_io import bound_project_locations

type Mode = Literal["install", "update", "repair", "diagnose"]
MODES: tuple[Mode, ...] = ("install", "update", "repair", "diagnose")

BACKENDS = {"ocr": ocr.BACKEND, "acpx": ACPX, "graphify": GRAPHIFY}
REJECTED_STATUSES = frozenset(
    {"failed", "confirmation_required", "version_mismatch", "hook_mismatch", "visibility_mismatch"}
)


def build_parser(parser: argparse.ArgumentParser, *, mode: Mode) -> argparse.ArgumentParser:
    if mode in {"install", "repair"}:
        parser.add_argument(
            "ids", metavar="ID", nargs="+", help="Explicit integration IDs to maintain."
        )
    elif mode == "diagnose":
        parser.add_argument(
            "ids", metavar="ID", nargs="*", help="Integration IDs to inspect. Default: all cards."
        )
    if mode != "diagnose":
        parser.add_argument(
            "--confirm",
            metavar="ID=TOKEN",
            action="append",
            default=[],
            help="Approve only the listed local replacements and their backup. Repeat for each ID.",
        )
    if mode == "update":
        parser.add_argument(
            "--target",
            metavar="ID=VERSION[@COMMIT]",
            action="append",
            default=[],
            help="Apply one approved exact target from the overview. Repeat for each selected ID. With no targets, show the read-only overview.",
        )
    if mode != "diagnose":
        parser.add_argument(
            "--dry-run", action="store_true", help="Preview the operation without project writes."
        )
    return parser


def selections(values: list[str], option: str) -> dict[str, str]:
    chosen = {}
    for value in values:
        name, _, target = value.partition("=")
        if name in chosen or not ID.fullmatch(name) or not target:
            raise IntegrationError(
                "integration_arguments", f"Use {option} ID=VALUE once per integration."
            )
        chosen[name] = target
    return chosen


def ids(root: Path) -> list[str]:
    bound = bound_project_locations(root)
    directory = (
        local_directory(bound.installation.method, "integrations")
        if bound is not None
        else local_directory(root, ".factory", "integrations")
    )
    if not directory.exists():
        return []
    return sorted(
        child.name
        for child in directory.iterdir()
        if (bound is None or child.name in SHARED_COMPONENTS)
        and (child / "integration.yaml").exists()
    )


def available(component: Component) -> Result:
    card = load_card(component.card_path)
    component.validate_hook_install(card)
    result: Result = {"pinned": card.source.target}
    try:
        state = component.state()
        result["installed"] = state.source.target if state else None
        result["installation_state"] = "installed" if state else "not_installed"
    except (OSError, ValueError) as exc:
        result["installation_state"] = "unreadable"
        result["installation_error"] = str(exc)
    if component.installation is not None:
        return {**result, "status": "distribution_pin", "path": str(component.installed)}
    try:
        adapter = component.backend.available
        if adapter is None:
            raise IntegrationError(
                "integration_source", "No release inventory is available for this integration."
            )
        target = adapter(card.source)
    except (OSError, ValueError) as exc:
        return {**result, "status": "source_unavailable", "reason": str(exc)}
    return {
        **result,
        "status": "available" if target else "up_to_date",
        "target": target.target if target else None,
    }


def operation(
    component: Component, mode: Mode, *, target: str | None, token: str | None, dry_run: bool
) -> Result:
    if mode == "update" and target is None:
        return available(component)
    card = load_card(component.card_path)
    if mode == "diagnose":
        return component.diagnose(card, component.state())
    selected = (
        card.model_copy(update={"source": target_source(card.source, target)}) if target else card
    )
    if component.installation is not None and selected != card:
        raise IntegrationError(
            "integration_shared_pin",
            f"Update the selected Factory distribution to change its shared {component.id} pin.",
        )
    if dry_run:
        scripts = component.hook_scripts(selected)
        state = component.state()
        blocking = (
            blockers(component.installation, frozenset({component.id}))
            if component.installation is not None
            else ()
        )
        return {
            "status": "preview",
            "blockers": [item.public() for item in blocking],
            "operation": mode,
            "path": str(component.installed),
            "installed": state.source.target if state else None,
            "target": selected.source.target,
            **({"planned_hooks": hook_data(identities(scripts))} if scripts else {}),
        }
    return replace(component, card, selected, mode, token)


def component_result(
    root: Path,
    name: str,
    backend: Backend,
    mode: Mode,
    target: str | None,
    token: str | None,
    dry_run: bool,
) -> Result:
    try:
        component = Component.for_project(root, name, backend)
        return {
            "id": name,
            **operation(component, mode, target=target, token=token, dry_run=dry_run),
        }
    except MaintenanceBlocked as exc:
        return {
            "id": name,
            "status": "failed",
            "code": "integration_active_run",
            "reason": str(exc),
            "blockers": [item.public() for item in exc.blockers],
        }
    except (OSError, ValueError, RuntimeError) as exc:
        code = getattr(exc, "code", "integration_failed")
        action = (
            f"Run integrations install {name}."
            if code == "integration_missing"
            else f"Check the reported cause and run integrations repair {name} when ready."
        )
        return {
            "id": name,
            "status": "failed",
            "code": code,
            "reason": str(exc),
            "next_action": action,
        }


def run(args: argparse.Namespace, *, mode: Mode) -> int:
    bound = bound_project_locations()
    root = bound.workspace.root.directory if bound else FACTORY_ROOT.parent
    try:
        targets = selections(getattr(args, "target", []), "--target")
        tokens = selections(getattr(args, "confirm", []), "--confirm")
        selected = list(dict.fromkeys(targets or getattr(args, "ids", []) or ids(root)))
        if tokens.keys() - set(selected):
            raise IntegrationError(
                "integration_arguments", "--confirm requires a selected integration."
            )
        results = [
            component_result(
                root,
                name,
                BACKENDS.get(name, GIT_SKILL),
                mode,
                targets.get(name),
                tokens.get(name),
                getattr(args, "dry_run", False),
            )
            for name in selected
        ]
    except (OSError, ValueError) as exc:
        results = [
            {
                "status": "failed",
                "code": getattr(exc, "code", "integration_failed"),
                "reason": str(exc),
            }
        ]
    ok = all(row["status"] not in REJECTED_STATUSES for row in results)
    if args.json:
        emit_json({"ok": ok, "components": results})
    else:
        for row in results:
            print(f"{row.get('id', mode)}: {row['status']}")
            for key, value in row.items():
                if key not in {"id", "status"} and value is not None:
                    print(f"  {key}: {value}")
    return 0 if ok else 1
