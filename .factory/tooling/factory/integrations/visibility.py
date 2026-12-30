"""Publish local skill directories to the two project skill registries."""

import errno
import os
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING

from pydantic import TypeAdapter, ValidationError

from factory.integrations.contracts import ID, Card, IntegrationError, Record, local_directory
from factory.runtime.workflow_core import lock, relative

if TYPE_CHECKING:
    from factory.locations import Installation


HOSTS = (".agents", ".claude")


class Link(Record):
    target: str
    device: int
    inode: int
    changed: int


RECEIPT = TypeAdapter(dict[str, Link])


def receipt_bytes(path: Path) -> bytes | None:
    if path.is_symlink() or path.is_junction():
        raise IntegrationError(
            "integration_path", f"Expected project-local link ownership at {path}."
        )
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def decode_receipt(path: Path, raw: bytes | None) -> dict[str, Link]:
    if raw is None:
        return {}
    try:
        return RECEIPT.validate_json(raw)
    except ValidationError:
        raise IntegrationError(
            "integration_skill_links", f"Cannot read skill link ownership at {path}."
        ) from None


def write_receipt(path: Path, before: bytes | None, after: bytes | None) -> None:
    if receipt_bytes(path) != before:
        raise IntegrationError("integration_changed", f"Skill link ownership changed at {path}.")
    if before == after:
        return
    if after is None:
        path.unlink()
        return
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(after)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def encode_receipt(links: dict[str, Link]) -> bytes:
    return RECEIPT.dump_json(links, indent=2) + b"\n"


def identity(path: Path) -> Link | None:
    if not path.is_symlink():
        return None
    stat = path.lstat()
    return Link(
        target=os.readlink(path), device=stat.st_dev, inode=stat.st_ino, changed=stat.st_ctime_ns
    )


def status(path: Path, target: str, owned: Link | None, visible: bool) -> str:
    if path.is_symlink():
        current = identity(path)
        if current and current == owned and current.target == target:
            return "linked" if visible else "stale"
        return "conflict"
    if path.exists() or path.is_junction():
        return "conflict"
    return "missing" if visible else "hidden"


@dataclass(frozen=True)
class Placement:
    name: str
    path: Path
    target: str

    def check_folder(self) -> None:
        host, skills, _ = Path(self.name).parts
        local_directory(self.path.parents[2], host, skills)


def remove_empty(directory: Path) -> None:
    try:
        directory.rmdir()
    except OSError as exc:
        if exc.errno not in {errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST}:
            raise


def prepare_host(folder: Path, undo: ExitStack) -> None:
    for directory in (folder.parent, folder):
        try:
            directory.mkdir()
        except FileExistsError:
            local_directory(directory.parent, directory.name)
        else:
            undo.callback(remove_empty, directory)


def remove_created(item: Placement, created: dict[str, Link]) -> None:
    item.check_folder()
    current = identity(item.path)
    expected = created.get(item.name)
    if current and current.target == item.target and (expected is None or expected == current):
        item.path.unlink()


def publish_links(
    plan: list[Placement], states: dict[str, str], updated: dict[str, Link], undo: ExitStack
) -> None:
    created: dict[str, Link] = {}
    for item in plan:
        prepare_host(item.path.parent, undo)
        try:
            item.path.symlink_to(item.target, target_is_directory=True)
        except FileExistsError as error:
            raise IntegrationError(
                "integration_changed", f"Project skill link appeared at {item.path}."
            ) from error
        undo.callback(remove_created, item, created)
        current = identity(item.path)
        if current is None or current.target != item.target:
            raise IntegrationError(
                "integration_changed", f"Project skill link changed at {item.path}."
            )
        created[item.name] = updated[item.name] = current
        states[item.name] = "linked"


def restore_link(item: Placement, restored: dict[str, Link]) -> None:
    item.check_folder()
    item.path.symlink_to(item.target, target_is_directory=True)
    current = identity(item.path)
    if current is None or current.target != item.target:
        raise IntegrationError(
            "integration_changed", f"Cannot restore project skill link at {item.path}."
        )
    # Recreating a symlink changes its identity. The receipt must own the restored link.
    restored[item.name] = current


def hide_links(
    plan: list[Placement], states: dict[str, str], restored: dict[str, Link], undo: ExitStack
) -> None:
    for item in plan:
        item.check_folder()
        if status(item.path, item.target, restored[item.name], False) != "stale":
            raise IntegrationError(
                "integration_changed", f"Project skill link changed at {item.path}."
            )
        item.path.unlink()
        undo.callback(restore_link, item, restored)
        states[item.name] = "hidden"


def apply(
    plan: list[Placement],
    states: dict[str, str],
    receipt: Path,
    original: bytes | None,
    links: dict[str, Link],
    visible: bool,
    *,
    finalize: Callable[[], None] | None = None,
) -> None:
    restored = links.copy()
    updated = links.copy()
    attempted = original

    def restore_receipt() -> None:
        current = receipt_bytes(receipt)
        if current not in (original, attempted):
            raise IntegrationError(
                "integration_changed", f"Skill link ownership changed at {receipt}."
            )
        previous = original if restored == links else encode_receipt(restored)
        if current != previous:
            write_receipt(receipt, current, previous)

    undo = ExitStack()
    undo.callback(restore_receipt)
    try:
        if visible:
            publish_links(plan, states, updated, undo)
            if updated != links:
                attempted = encode_receipt(updated)
                write_receipt(receipt, original, attempted)
        else:
            for item in plan:
                updated.pop(item.name)
            # Fail a receipt write before removing a link whose exact identity cannot be restored.
            attempted = encode_receipt(updated)
            write_receipt(receipt, original, attempted)
            hide_links(plan, states, restored, undo)
        if finalize is not None:
            finalize()
    except (OSError, ValueError) as error:
        try:
            undo.close()
        except (OSError, ValueError) as rollback_error:
            raise IntegrationError(
                "integration_rollback_io",
                f"{error} Skill visibility rollback failed: {rollback_error}",
            ) from rollback_error
        raise


def report(
    root: Path,
    id: str,
    card: Card,
    skill_dir: Path,
    *,
    write: bool,
    finalize: Callable[[], None] | None = None,
) -> dict[str, object]:
    if not card.skill or not ID.fullmatch(id):
        raise IntegrationError(
            "integration_skill", "Skill discovery requires a valid integration ID and skill card."
        )
    receipt = _integration_receipt(root, id)
    raw = receipt_bytes(receipt)
    links = decode_receipt(receipt, raw)
    states = {}
    plan = []
    for host in HOSTS:
        name = f"{host}/skills/{id}"
        try:
            folder = local_directory(root, host, "skills")
        except IntegrationError:
            states[name] = "conflict"
            continue
        path = folder / id
        target = os.path.relpath(skill_dir, folder)
        state = status(path, target, links.get(name), card.skill.visible)
        states[name] = state
        if write and state in ("missing", "stale"):
            plan.append(Placement(name, path, target))
    if plan:
        apply(plan, states, receipt, raw, links, card.skill.visible, finalize=finalize)
    elif finalize is not None:
        finalize()
    return {"visible": card.skill.visible, "skill": str(skill_dir / "SKILL.md"), "links": states}


def inspect(root: Path, id: str, card: Card, skill_dir: Path) -> dict[str, object]:
    return report(root, id, card, skill_dir, write=False)


def sync(root: Path, id: str, card: Card, skill_dir: Path) -> dict[str, object]:
    from factory.project.profile_io import bound_project_locations

    bound = bound_project_locations(root)
    if bound is None:
        return report(root, id, card, skill_dir, write=True)
    checkout = bound.project.checkout
    if bound.workspace != checkout or checkout.linked:
        raise IntegrationError(
            "integration_skill_links", "Register skills in the controlling checkout."
        )
    git_dir = checkout.git_dir.directory
    with discovery_lock(git_dir):
        finalize = _prepare_exclusions(root, git_dir, bound.control_state)
        return report(root, id, card, skill_dir, write=True, finalize=finalize)


def discovery_lock(git_dir: Path) -> AbstractContextManager[None]:
    return lock(relative(git_dir, "factory-project-init.lock"), wait=True)


def _placements(root: Path, targets: dict[str, Path]) -> list[Placement]:
    return [
        Placement(
            f"{host}/skills/{name}",
            root / host / "skills" / name,
            os.path.relpath(target, root / host / "skills"),
        )
        for host in HOSTS
        for name, target in sorted(targets.items())
    ]


def register_project(
    root: Path, git_dir: Path, targets: dict[str, Path], receipt: Path | None, *, write: bool
) -> dict[str, str]:
    """Keep discovery ownership and exact ignore rules in this checkout."""
    from factory.review.review_policy import git

    raw = receipt_bytes(receipt) if receipt is not None else None
    links = decode_receipt(receipt, raw) if receipt is not None else {}
    placements = _placements(root, targets)
    for name, link in links.items():
        parts = Path(name).parts
        if (
            len(parts) != 3
            or parts[0] not in HOSTS
            or parts[1] != "skills"
            or not ID.fullmatch(parts[2])
        ):
            raise IntegrationError(
                "integration_skill_links", f"Invalid owned discovery path: {name}."
            )
        if parts[2] not in targets:
            placements.append(Placement(name, root / name, link.target))
    states = {}
    pending = []
    obsolete = []
    tracked = set(
        git(root, "ls-files", "-z", "--", *(item.name for item in placements)).split(b"\0")
    )
    for item in placements:
        wanted = item.path.name in targets
        try:
            item.check_folder()
        except IntegrationError:
            states[item.name] = "conflict"
            continue
        path = os.fsencode(item.name)
        if any(name == path or name.startswith(path + b"/") for name in tracked):
            states[item.name] = "conflict"
            continue
        state = status(item.path, item.target, links.get(item.name), wanted)
        states[item.name] = state
        if state == "missing":
            pending.append(item)
        if not wanted and state == "stale":
            obsolete.append(item)
    if not write:
        return states
    if "conflict" in states.values() or receipt is None:
        raise IntegrationError(
            "integration_skill_links", "Skill discovery conflict. Check project init --preview."
        )
    finalize = _prepare_exclusions(root, git_dir, receipt.parent)
    if obsolete:
        apply(obsolete, states, receipt, raw, links, visible=False)
        raw = receipt_bytes(receipt)
    if pending:
        apply(pending, states, receipt, raw, decode_receipt(receipt, raw), visible=True)
    finalize()
    return states


def _prepare_exclusions(root: Path, git_dir: Path, control: Path) -> Callable[[], None]:
    info = local_directory(git_dir, "info")
    exclude = info / "exclude"
    before = receipt_bytes(exclude)
    _project_exclusions(before, set(), exclude)

    def publish() -> None:
        owned_paths = set()
        receipts = [control / "skill-links.json", *control.glob("integration-*-skill-links.json")]
        for receipt in receipts:
            for name, owned in decode_receipt(receipt, receipt_bytes(receipt)).items():
                path = PurePosixPath(name)
                if (
                    path.as_posix() != name
                    or len(path.parts) != 3
                    or path.parts[0] not in HOSTS
                    or path.parts[1] != "skills"
                    or not ID.fullmatch(path.name)
                ):
                    raise IntegrationError(
                        "integration_skill_links", f"Invalid owned discovery path: {name}."
                    )
                if receipt.name not in {
                    "skill-links.json",
                    f"integration-{path.name}-skill-links.json",
                }:
                    raise IntegrationError(
                        "integration_skill_links", f"Unexpected discovery receipt at {receipt}."
                    )
                try:
                    folder = local_directory(root, *path.parts[:-1])
                except IntegrationError:
                    continue
                if identity(folder / path.name) == owned:
                    owned_paths.add(name)
        after = _project_exclusions(before, owned_paths, exclude)
        info.mkdir(exist_ok=True)
        if after or before is not None:
            write_receipt(exclude, before, after)

    return publish


def _project_exclusions(before: bytes | None, names: set[str], exclude: Path) -> bytes:
    start = b"# Factory project skill links\n"
    end = b"# End Factory project skill links\n"
    retained = before or b""
    if start in retained:
        prefix, _, tail = retained.partition(start)
        _, present, suffix = tail.partition(end)
        if not present or start in suffix:
            raise IntegrationError(
                "integration_skill_links", f"Malformed Factory block at {exclude}."
            )
        retained = prefix + suffix
    wanted = b"".join(b"/" + os.fsencode(path) + b"\n" for path in sorted(names))
    if wanted:
        retained = retained + (b"\n" if retained and not retained.endswith(b"\n") else b"")
        retained += start + wanted + end
    return retained


def _integration_receipt(root: Path, id: str) -> Path:
    from factory.project.profile_io import bound_project_locations

    bound = bound_project_locations(root)
    if bound is None:
        directory = local_directory(root, ".factory", "integrations", id)
        return directory / ".skill-links.json"
    return bound.control_state / f"integration-{id}-skill-links.json"


def check_shared_graphify(installation: Installation, root: Path, skill: Path) -> None:
    from factory.locations import resolve_project
    from factory.project.profile_io import use_project_locations

    bound = resolve_project(installation, root)
    if bound is None:
        raise IntegrationError(
            "integration_skill_links", "Attach this checkout before using Graphify."
        )
    root = bound.workspace.root.directory
    if not Path.cwd().resolve().is_relative_to(root):
        raise IntegrationError(
            "integration_skill_links", "Use the Graphify skill from its own checkout."
        )
    target = local_directory(
        installation.home.directory, "integrations", "graphify", "installed", "skill"
    )
    with use_project_locations(bound):
        receipt = _integration_receipt(root, "graphify")
        owned = decode_receipt(receipt, receipt_bytes(receipt))
        for host in HOSTS:
            folder = local_directory(root, host, "skills")
            link = folder / "graphify"
            if skill == link / "SKILL.md":
                rel = link.relative_to(root).as_posix()
                if status(link, os.path.relpath(target, folder), owned.get(rel), True) == "linked":
                    return
                break
    raise IntegrationError(
        "integration_skill_links", "Graphify discovery link is not owned by this checkout."
    )
