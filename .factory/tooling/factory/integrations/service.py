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
    matches_pin,
    preserve_files,
    read_installation,
    shared_component_definition,
    shared_component_directory,
    verify_installed_file,
    verify_inventory,
)
from factory.integrations.hooks import HookScripts, Preparation, identities, read_hooks
from factory.locations import Installation
from factory.maintenance import MaintenanceBlocked, activation, blockers, identity, runtime_use
from factory.project.profile_io import bound_project_locations

type Result = dict[str, Any]


@dataclass(frozen=True)
class Component:
    root: Path
    id: str
    backend: Backend
    installation: Installation | None = None

    @classmethod
    def for_project(cls, root: Path, name: str, backend: Backend) -> Component:
        bound = bound_project_locations(root)
        return cls(root, name, backend, bound.installation if bound else None)

    @property
    def definition(self) -> Path:
        if self.installation is None:
            return self.directory
        return shared_component_definition(self.installation, self.id)

    @property
    def directory(self) -> Path:
        if not ID.fullmatch(self.id):
            raise IntegrationError("integration_id", f"Invalid integration ID: {self.id}.")
        if self.installation is not None:
            return shared_component_directory(self.installation, self.id)
        return local_directory(self.root, ".factory", "integrations", self.id)

    @property
    def card_path(self) -> Path:
        return self.definition / "integration.yaml"

    @property
    def installed(self) -> Path:
        return local_directory(self.directory, "installed")

    def state(self) -> Installed | None:
        return read_installation(self.installed)

    def diagnose(self, card: Card, state: Installed | None) -> Result:
        scripts = self.hook_scripts(card)
        if state is None:
            raise IntegrationError(
                "integration_missing",
                f"{self.id} is not installed on this machine at {self.installed}.",
            )
        discovery = self.skill_links(card, write=False)
        with runtime_use(self.root, self.id):
            details = {**self.check(card, state), **discovery}
        if not matches_pin(card, state):
            return {
                **details,
                "status": "version_mismatch",
                "installed": state.source.target,
                "pinned": card.source.target,
                "next_action": f"Run integrations install {self.id} to reconcile the card and local copy.",
            }
        target_hooks = identities(scripts)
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
        scripts = read_hooks(self.id, self.definition, card)
        if self.installation is not None:
            project = local_directory(self.root, ".factory", "integrations", self.id)
            override = project / "integration.yaml"
            if override.exists() or override.is_symlink() or override.is_junction():
                local = load_card(override)
                if local.hooks and read_hooks(self.id, project, local) != scripts:
                    raise IntegrationError(
                        "integration_hook_foreign",
                        f"Project hooks at {project} cannot prepare shared {self.id}.",
                    )
        return scripts

    def skill_links(self, card: Card, *, write: bool) -> dict[str, object]:
        directory = self.backend.skill_directory
        if not card.skill or directory is None:
            return {}
        if write and self.installation is not None:
            local_directory(self.root, ".factory", "integrations", self.id).mkdir(
                parents=True, exist_ok=True
            )
        apply = visibility.sync if write else visibility.inspect
        return apply(self.root, self.id, card, directory(self.installed))

    def check(self, card: Card, state: Installed) -> dict[str, str]:
        if self.installation is None:
            for name in state.files:
                verify_installed_file(self.installed, state, self.installed / name)
        else:
            if self.id == "acpx":
                from factory.integrations.acpx import verify_client

                verify_client(self.installed, card, state)
            else:
                verify_inventory(self.installed, state)
            if self.id == "ocr":
                from factory.ocr import engine_release, resolve_installation

                resolve_installation(
                    self.installed, release=engine_release(self.installation.engine)
                )
        return self.backend.check(
            self.root, card.model_copy(update={"source": state.source}), self.installed
        )


def hook_data(hooks: dict[HookPhase, HookIdentity]) -> dict[str, dict[str, str]]:
    return {phase: {"path": hook.path, "sha256": hook.sha256} for phase, hook in hooks.items()}


def require_idle(component: Component) -> None:
    if component.installation is not None:
        if found := blockers(component.installation, frozenset({component.id})):
            raise MaintenanceBlocked(found)
        return
    if current_database().has_active_workflow(component.root / ".factory"):
        raise IntegrationError(
            "integration_active_run",
            "Stop the active factory run before changing its integrations.",
        )


@contextmanager
def lock(component: Component) -> Iterator[None]:
    if component.installation is not None:
        component.directory.mkdir(parents=True, exist_ok=True)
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
    if component.id == "acpx" and component.installation is not None:
        from factory.integrations.acpx import client_migration

        return client_migration(component.root)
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
    if component.installation is not None and target != card:
        raise IntegrationError(
            "integration_shared_pin",
            f"Update the selected Factory distribution to change its shared {component.id} pin.",
        )
    with lock(component):
        if component.installation is None:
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
    if component.installation is not None:
        require_idle(component)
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
    targets = (component.installed, component.card_path)
    expected = identity(targets)
    staged_edits = build_candidate(component, card, target, stage, scripts)
    if (stage / RECEIPT).exists() or (stage / RECEIPT).is_symlink():
        raise IntegrationError("integration_receipt", f"The source uses reserved file {RECEIPT}.")
    candidate = inventory(stage)
    local = inventory(component.installed)
    keep, conflicts = adjustments(state, local, candidate)
    if component.installation is not None:
        # An unreadable receipt cannot authorize replacing unknown payloads.
        # Identical staged bytes can establish ownership of an interrupted install.
        unowned = {
            name
            for name, identity in local.items()
            if (state is None or name not in state.files) and candidate.get(name) != identity
        }
        if unowned:
            name = min(unowned)
            raise IntegrationError(
                "integration_unowned", f"Foreign file in shared {component.id}: {name}."
            )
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

    def publish() -> Result:
        if load_card(component.card_path) != card or inventory(component.installed) != local:
            raise IntegrationError(
                "integration_changed",
                "The card or installation changed during maintenance. Review and retry.",
            )
        recheck_hooks(component, target, scripts)
        return activate(component, target, receipt, directory, stage, snapshots, bool(conflicts))

    if component.installation is not None:
        with activation(component.installation, frozenset({component.id}), targets, expected):
            result = publish()
    else:
        require_idle(component)
        result = publish()
    if scripts:
        result["hooks_applied"] = hook_data(receipt.hooks)
    return result


def build_candidate(
    component: Component, pinned: Card, target: Card, stage: Path, scripts: HookScripts
) -> tuple[Edit, ...]:
    def stage_backend() -> tuple[Edit, ...]:
        if component.installation is not None and component.id == "ocr":
            from factory.integrations.ocr import stage_shared

            return stage_shared(component.installation.engine, target, stage)
        return component.backend.stage(component.root, pinned, target, stage)

    if not scripts:
        return stage_backend()
    override = scripts.get("install")
    work = stage.parent / "work"
    work.mkdir()
    preparation = Preparation(
        component.id,
        stage,
        component.installed,
        work,
        target,
        shared=component.installation is not None,
    )
    if pre := scripts.get("preinstall"):
        preparation.run("preinstall", pre)
    edits: tuple[Edit, ...]
    if override:
        preparation.run("install", override)
        edits = ()
    else:
        edits = stage_backend()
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
    if isinstance(exc, MaintenanceBlocked):
        return {
            **result,
            "code": "integration_active_run",
            "blockers": [item.public() for item in exc.blockers],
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
