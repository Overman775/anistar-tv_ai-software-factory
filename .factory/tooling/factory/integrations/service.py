"""Apply an approved component replacement and restore the previous state on failure."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from shutil import rmtree
from tempfile import NamedTemporaryFile, mkdtemp
from typing import Any

from pydantic import ValidationError

from factory.database.provider import current_database
from factory.integrations import visibility
from factory.integrations.contracts import (
    ID,
    Backend,
    Card,
    Edit,
    HookIdentity,
    HookPhase,
    Installed,
    IntegrationError,
    load_card,
    local_directory,
)
from factory.integrations.files import (
    RECEIPT,
    adjustments,
    file_identity,
    inventory,
    preserve_files,
)
from factory.integrations.hooks import HookScripts, Preparation, identities, read_hooks

type Result = dict[str, Any]


@dataclass(frozen=True)
class Component:
    root: Path
    id: str
    backend: Backend

    @property
    def directory(self) -> Path:
        if not ID.fullmatch(self.id):
            raise IntegrationError("integration_id", f"Invalid integration ID: {self.id}.")
        return local_directory(self.root, ".factory", "integrations", self.id)

    @property
    def card_path(self) -> Path:
        return self.directory / "integration.yaml"

    @property
    def installed(self) -> Path:
        return local_directory(self.directory, "installed")

    def state(self) -> Installed | None:
        receipt = self.installed / RECEIPT
        if not self.installed.exists():
            return None
        try:
            if receipt.is_symlink() or receipt.is_junction():
                raise OSError("receipt must be a regular file")
            return Installed.model_validate_json(receipt.read_bytes())
        except OSError, ValidationError:
            raise IntegrationError(
                "integration_receipt", f"Missing or invalid installation receipt at {receipt}."
            ) from None

    def diagnose(self, card: Card, state: Installed | None) -> Result:
        self.validate_hook_install(card)
        if state is None:
            raise IntegrationError(
                "integration_missing",
                f"{self.id} is not installed on this machine at {self.installed}.",
            )
        discovery = self.skill_links(card, write=False)
        details = {**self.check(card, state), **discovery}
        if not matches_pin(card, state):
            return {
                **details,
                "status": "version_mismatch",
                "installed": state.source.target,
                "pinned": card.source.target,
                "next_action": f"Run integrations install {self.id} to reconcile the card and local copy.",
            }
        target_hooks = identities(self.hook_scripts(card))
        if state.hooks != target_hooks:
            return {
                **details,
                "status": "hook_mismatch",
                "code": "integration_hook_mismatch",
                "reason": f"{self.id} installed hooks differ from its current project scripts.",
                "installed": state.source.target,
                "pinned": card.source.target,
                "installed_hooks": hook_data(state.hooks),
                "pinned_hooks": hook_data(target_hooks),
                "next_action": f"Run integrations install {self.id} to apply the project hooks.",
            }
        links = discovery.get("links", {})
        if isinstance(links, dict) and {"missing", "stale", "conflict"}.intersection(
            links.values()
        ):
            return {
                **details,
                "status": "visibility_mismatch",
                "installed": state.source.target,
                "pinned": card.source.target,
                "next_action": f"Review the reported skill links and run integrations install {self.id}.",
            }
        return {
            **details,
            "status": "ready",
            "installed": state.source.target,
            "pinned": card.source.target,
        }

    def validate_hook_install(self, card: Card) -> None:
        if not card.hooks or not card.hooks.install:
            return
        validate = self.backend.validate_hook_install
        if validate is None:
            raise IntegrationError(
                "integration_hook_install",
                f"{self.id} does not support an install hook in its adapter.",
            )
        validate(card)

    def hook_scripts(self, card: Card) -> HookScripts:
        self.validate_hook_install(card)
        return read_hooks(self.id, self.directory, card)

    def skill_links(self, card: Card, *, write: bool) -> dict[str, object]:
        directory = self.backend.skill_directory
        if not card.skill or directory is None:
            return {}
        apply = visibility.sync if write else visibility.inspect
        return apply(self.root, self.id, card, directory(self.installed))

    def check(self, card: Card, state: Installed) -> dict[str, str]:
        for name, expected in state.files.items():
            entry = self.installed / name
            if not entry.is_relative_to(
                self.installed
            ) or not entry.parent.resolve().is_relative_to(self.installed):
                raise IntegrationError(
                    "integration_path", f"Installed path escapes its component: {name}."
                )
            if not entry.exists() and not entry.is_symlink():
                raise IntegrationError(
                    "integration_file_missing", f"Installed file is missing at {entry}."
                )
            if file_identity(entry) != expected:
                raise IntegrationError(
                    "integration_damaged", f"Installed file was changed at {entry}."
                )
        return self.backend.check(
            self.root, card.model_copy(update={"source": state.source}), self.installed
        )


def matches_pin(card: Card, state: Installed | None) -> bool:
    return (
        state is not None
        and state.source == card.source
        and state.skill_path == (card.skill.path if card.skill else None)
    )


def hook_data(hooks: dict[HookPhase, HookIdentity]) -> dict[str, dict[str, str]]:
    return {phase: {"path": hook.path, "sha256": hook.sha256} for phase, hook in hooks.items()}


def require_idle(component: Component) -> None:
    if current_database().has_active_workflow(component.root / ".factory"):
        raise IntegrationError(
            "integration_active_run",
            "Stop the active factory run before changing its integrations.",
        )


@contextmanager
def lock(component: Component) -> Iterator[None]:
    directory = component.directory / ".maintenance.lock"
    try:
        directory.mkdir()
    except FileExistsError:
        raise IntegrationError(
            "integration_locked", f"Maintenance is already locked at {directory}."
        ) from None
    try:
        yield
    finally:
        directory.rmdir()


@dataclass(frozen=True)
class SavedEdit:
    edit: Edit
    previous: bytes | None

    @classmethod
    def capture(cls, root: Path, edit: Edit) -> SavedEdit:
        path = edit.path
        if not path.is_relative_to(root) or not path.parent.resolve().is_relative_to(root):
            raise IntegrationError("integration_path", f"Edit outside the project: {path}.")
        if path.is_symlink() or path.is_junction() or path.parent.resolve() != path.parent:
            raise IntegrationError(
                "integration_path", f"Edit requires a project-local file at {path}."
            )
        snapshot = cls(edit, edit.expected)
        snapshot.validate()
        return snapshot

    def validate(self) -> None:
        path = self.edit.path
        actual = path.read_bytes() if path.exists() else None
        if actual != self.previous or path.is_symlink() or path.is_junction():
            raise IntegrationError(
                "integration_changed",
                f"{path.name} changed during maintenance.",
            )

    def write(self, data: bytes | None) -> None:
        path = self.edit.path
        if data is None:
            path.unlink(missing_ok=True)
            return
        with NamedTemporaryFile(dir=path.parent, delete=False) as file:
            name = Path(file.name)
            try:
                file.write(data)
                file.close()
                if path.exists():
                    name.chmod(path.stat().st_mode & 0o777)
                os.replace(name, path)
            finally:
                name.unlink(missing_ok=True)


def confirmation(
    component: Component,
    target: Card,
    local: dict[str, str],
    conflicts: list[str],
    edits: list[SavedEdit],
    scripts: HookScripts,
) -> Result:
    changes = [f"installed/{name}" for name in conflicts]
    affected = {f"installed/{name}": local[name] for name in conflicts}
    for snapshot in edits:
        if snapshot.edit.conflict:
            field = f"{snapshot.edit.path.relative_to(component.root)}:{snapshot.edit.field}"
            changes.append(field)
            affected[field] = hashlib.sha256(snapshot.previous or b"").hexdigest()
    digest = hashlib.sha256(
        json.dumps(
            [target.model_dump(), affected, hook_data(identities(scripts))], sort_keys=True
        ).encode()
    ).hexdigest()
    return {"changes": changes, "confirmation": digest}


def migration(component: Component) -> tuple[Edit, ...]:
    migrate = component.backend.migrate
    return migrate(component.root) if migrate else ()


def update_existing(edits: list[SavedEdit], publish: Callable[[], Result]) -> Result:
    applied: list[SavedEdit] = []
    try:
        for snapshot in edits:
            snapshot.validate()
            snapshot.write(snapshot.edit.content)
            applied.append(snapshot)
        return publish()
    except OSError, ValueError:
        for snapshot in reversed(applied):
            snapshot.write(snapshot.previous)
        raise


def requested_confirmation(
    component: Component,
    card: Card,
    local: dict[str, str],
    conflicts: list[str],
    edits: list[SavedEdit],
    token: str | None,
    scripts: HookScripts,
) -> Result | None:
    decision = confirmation(component, card, local, conflicts, edits, scripts)
    if decision["changes"] and decision["confirmation"] != token:
        return {
            **decision,
            "status": "confirmation_required",
            "next_action": f"Skip or confirm the listed replacements with --confirm {component.id}={decision['confirmation']}.",
        }
    return None


def replace(
    component: Component,
    card: Card,
    target: Card,
    operation: str,
    token: str | None,
) -> Result:
    with lock(component):
        require_idle(component)
        if load_card(component.card_path) != card:
            raise IntegrationError(
                "integration_card_changed",
                "The integration card changed. Read it again before maintenance.",
            )
        return replace_locked(component, card, target, operation, token)


def replace_locked(
    component: Component, card: Card, target: Card, operation: str, token: str | None
) -> Result:
    previous_issue: Result = {}
    try:
        state = component.state()
    except IntegrationError as exc:
        if exc.code != "integration_receipt" or operation not in {"install", "repair"}:
            raise
        state = None
        previous_issue = {"status": "failed", "code": exc.code, "reason": str(exc)}
    if operation == "update" and state is None:
        return {
            "status": "skipped",
            "reason": "Not installed on this machine. Select it in install first.",
        }
    scripts = component.hook_scripts(target)
    if operation == "repair":
        before = previous_issue or repair_preflight(component, card, state)
        repaired = stage_replacement(component, card, target, state, token, scripts)
        return {**repaired, "before_repair": before}
    if (
        target == card
        and state
        and matches_pin(target, state)
        and state.hooks == identities(scripts)
    ):
        try:
            readiness = component.check(target, state)
        except OSError, ValueError:
            if operation != "install":
                raise
        else:
            edits = [SavedEdit.capture(component.root, edit) for edit in migration(component)]
            if decision := requested_confirmation(component, target, {}, [], edits, token, scripts):
                return decision
            recheck_hooks(component, target, scripts)
            return reuse(component, target, readiness, edits)
    return stage_replacement(component, card, target, state, token, scripts)


def reuse(
    component: Component, target: Card, readiness: dict[str, str], edits: list[SavedEdit]
) -> Result:
    result: Result = {**readiness, "status": "reused"}

    def publish() -> Result:
        return component.skill_links(target, write=True)

    if not edits:
        return {**result, **publish()}
    require_idle(component)
    transaction = Path(mkdtemp(prefix=".transaction-", dir=component.directory))
    try:
        result["backup"] = backup(component, transaction, None, edits)
        result.update(update_existing(edits, publish))
    finally:
        discard_preparation(transaction, result)
    return result


def repair_preflight(component: Component, card: Card, state: Installed | None) -> Result:
    try:
        return component.diagnose(card, state)
    except (OSError, ValueError) as exc:
        return {
            "status": "failed",
            "code": getattr(exc, "code", "integration_failed"),
            "reason": str(exc),
        }


def stage_replacement(
    component: Component,
    card: Card,
    target: Card,
    state: Installed | None,
    token: str | None,
    scripts: HookScripts,
) -> Result:
    directory = Path(mkdtemp(prefix=".transaction-", dir=component.directory))
    stage = directory / "candidate"
    stage.mkdir()
    result: Result = {}
    try:
        component.skill_links(target, write=False)
        result = prepare_candidate(component, card, target, state, token, directory, stage, scripts)
    except (OSError, ValueError) as exc:
        result = failed(component, card, state, exc)
    finally:
        # A surviving previous directory is the only copy after an I/O rollback failure.
        if not (directory / "previous").exists():
            discard_preparation(directory, result)
    return result


def discard_preparation(directory: Path, result: Result) -> None:
    try:
        rmtree(directory)
    except OSError as exc:
        result["cleanup_warning"] = f"Could not remove preparation directory {directory}: {exc}"


def prepare_candidate(
    component: Component,
    card: Card,
    target: Card,
    state: Installed | None,
    token: str | None,
    directory: Path,
    stage: Path,
    scripts: HookScripts,
) -> Result:
    staged_edits = build_candidate(component, card, target, stage, scripts)
    if (stage / RECEIPT).exists() or (stage / RECEIPT).is_symlink():
        raise IntegrationError("integration_receipt", f"The source uses reserved file {RECEIPT}.")
    candidate = inventory(stage)
    local = inventory(component.installed)
    keep, conflicts = adjustments(state, local, candidate)
    edits = [*staged_edits, *migration(component)]
    if target != card:
        from factory.integrations.sources import card_update

        edits.append(card_update(component.card_path, target.source))
    snapshots = [SavedEdit.capture(component.root, edit) for edit in edits]
    if decision := requested_confirmation(
        component, target, local, conflicts, snapshots, token, scripts
    ):
        return decision
    preserve_files(component.installed, stage, keep)
    receipt = Installed(
        source=target.source,
        skill_path=target.skill.path if target.skill else None,
        files=candidate,
        hooks=identities(scripts),
    )
    (stage / RECEIPT).write_text(receipt.model_dump_json(), encoding="utf-8")
    require_idle(component)
    if load_card(component.card_path) != card or inventory(component.installed) != local:
        raise IntegrationError(
            "integration_changed",
            "The card or installation changed during maintenance. Review and retry.",
        )
    recheck_hooks(component, target, scripts)
    result = activate(component, target, receipt, directory, stage, snapshots, bool(conflicts))
    if scripts:
        result["hooks_applied"] = hook_data(receipt.hooks)
    return result


def build_candidate(
    component: Component, pinned: Card, target: Card, stage: Path, scripts: HookScripts
) -> tuple[Edit, ...]:
    if not scripts:
        return component.backend.stage(component.root, pinned, target, stage)
    override = scripts.get("install")
    work = stage.parent / "work"
    work.mkdir()
    preparation = Preparation(component.id, stage, component.installed, work, target)
    if pre := scripts.get("preinstall"):
        preparation.run("preinstall", pre)
    edits: tuple[Edit, ...]
    if override:
        preparation.run("install", override)
        edits = ()
    else:
        edits = component.backend.stage(component.root, pinned, target, stage)
    if post := scripts.get("postinstall"):
        protected = {
            name: file_identity(stage / name) for name in component.backend.protected_stage_files
        }
        preparation.run("postinstall", post)
        for name, approved in protected.items():
            artifact = stage / name
            if not artifact.is_file() or file_identity(artifact) != approved:
                raise IntegrationError(
                    "integration_hook_protected_file",
                    f"{component.id} postinstall hook {post.identity.path} altered protected file {name}.",
                )
    return edits


def recheck_hooks(component: Component, target: Card, scripts: HookScripts) -> None:
    if component.hook_scripts(target) != scripts:
        raise IntegrationError(
            "integration_changed",
            f"{component.id} hook scripts changed during preparation. Review and retry.",
        )


def activate(
    component: Component,
    target: Card,
    receipt: Installed,
    directory: Path,
    stage: Path,
    edits: list[SavedEdit],
    has_conflicts: bool,
) -> Result:
    installed = component.installed
    previous = directory / "previous"
    saved = backup(component, directory, installed if has_conflicts else None, edits)
    if installed.exists():
        installed.rename(previous)
    try:
        stage.rename(installed)
        readiness = component.check(target, receipt)
        visibility_result = update_existing(
            edits, lambda: component.skill_links(target, write=True)
        )
    except (OSError, ValueError) as error:
        try:
            if installed.exists():
                installed.rename(stage)
            if previous.exists():
                previous.rename(installed)
        except OSError as rollback_error:
            raise IntegrationError(
                "integration_rollback_io",
                f"{error} The previous copy is held in {directory}. Rollback failed: {rollback_error}",
            ) from rollback_error
        raise
    result: Result = {
        **readiness,
        **visibility_result,
        "status": "installed",
        **({"backup": saved} if saved else {}),
    }
    if previous.exists():
        discard_preparation(previous, result)
    return result


def backup(
    component: Component, directory: Path, installed: Path | None, edits: list[SavedEdit]
) -> str | None:
    requests = [saved for saved in edits if saved.edit.conflict and saved.previous is not None]
    if installed is None and not requests:
        return None
    from shutil import copytree

    destination = component.directory / directory.name.replace(".transaction-", ".backup-")
    destination.mkdir()
    if installed is not None:
        copytree(installed, destination / "installed", symlinks=True)
    for saved in requests:
        assert saved.previous is not None
        path = destination / saved.edit.path.relative_to(component.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(saved.previous)
        path.chmod(0o600)
    return str(destination)


def failed(component: Component, card: Card, state: Installed | None, exc: Exception) -> Result:
    result: Result = {
        "status": "failed",
        "code": getattr(exc, "code", "integration_failed"),
        "reason": str(exc),
    }
    if state is None:
        return result
    try:
        component.check(card, state)
    except (OSError, ValueError) as check_error:
        result["rollback"] = {
            "status": "diagnose_failed",
            "version": state.source.target,
            "reason": str(check_error),
        }
        result["next_action"] = (
            f"Run integrations diagnose {component.id}. Repair {state.source.target} after pinning it if needed."
        )
    else:
        result["rollback"] = {"status": "ready", "version": state.source.target}
    return result
