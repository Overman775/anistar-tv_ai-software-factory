"""Publish local skill directories to the two project skill registries."""

import errno
import os
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import TypeAdapter, ValidationError

from factory.integrations.contracts import ID, Card, IntegrationError, Record, local_directory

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
        except FileExistsError:
            states[item.name] = "conflict"
            continue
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
    except (OSError, ValueError) as error:
        try:
            undo.close()
        except (OSError, ValueError) as rollback_error:
            raise IntegrationError(
                "integration_rollback_io",
                f"{error} Skill visibility rollback failed: {rollback_error}",
            ) from rollback_error
        raise


def report(root: Path, id: str, card: Card, skill_dir: Path, *, write: bool) -> dict[str, object]:
    if not card.skill or not ID.fullmatch(id):
        raise IntegrationError(
            "integration_skill", "Skill discovery requires a valid integration ID and skill card."
        )
    directory = local_directory(root, ".factory", "integrations", id)
    receipt = directory / ".skill-links.json"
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
        apply(plan, states, receipt, raw, links, card.skill.visible)
    return {"visible": card.skill.visible, "skill": str(skill_dir / "SKILL.md"), "links": states}


def inspect(root: Path, id: str, card: Card, skill_dir: Path) -> dict[str, object]:
    return report(root, id, card, skill_dir, write=False)


def sync(root: Path, id: str, card: Card, skill_dir: Path) -> dict[str, object]:
    return report(root, id, card, skill_dir, write=True)
