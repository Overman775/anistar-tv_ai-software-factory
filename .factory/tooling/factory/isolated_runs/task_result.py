"""Prepare and integrate stopped writers' private Worktree contributions."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from pydantic import Field

from factory.contracts.admission import WorkerAdmission, WorkerEvidence
from factory.git_environment import checkout_environment
from factory.isolated_runs import worktree
from factory.isolated_runs import worktree_input as inputs
from factory.isolated_runs.apply_result import GitImage, contribution
from factory.isolated_runs.binding import TaskDispatch
from factory.isolated_runs.contracts import SHA256, Commit, Record, Run, RunID
from factory.isolated_runs.probe_deadline import time_left
from factory.locations import CopyGrant
from factory.runtime.contracts import Node, State, agent_key
from factory.runtime.scheduling.claim_policy import assignment_ticket
from factory.runtime.workflow_core import (
    Invalid,
    atomic_json,
    graph_identity,
    lock,
    relative,
    require,
)
from factory.runtime.workspace import worktree_inventory


class TaskInput(Record):
    run_id: RunID
    key: SHA256
    start: Commit
    tree: Commit
    dependencies: dict[str, SHA256]


class TaskResult(Record):
    issued: TaskInput
    task: str
    priority: int
    writer: CopyGrant
    stopped: WorkerEvidence
    tree: Commit
    paths: tuple[str, ...]
    owns: tuple[str, ...]
    reads: tuple[str, ...]


class IntegrationIntent(Record):
    result: TaskResult
    grant: CopyGrant
    before: Commit
    after: Commit


class TaskCopy(Record):
    issued: TaskInput
    grant: CopyGrant


class TaskRevalidationRequired(Invalid):
    """The retained task checkout needs a scoped owner reconciliation."""


class WorktreeProgress(Record):
    tree: Commit
    copies: dict[str, TaskCopy] = Field(default_factory=dict)
    integrated: dict[str, IntegrationIntent] = Field(default_factory=dict)
    pending: IntegrationIntent | None = None
    rejection: str | None = None

    def latest_task_tree(self, task: str) -> Commit:
        prepared = self.copies[task]
        for intent in reversed(self.integrated.values()):
            if intent.result.task == task:
                return intent.result.tree
        return prepared.issued.tree


def read_progress(directory: Path, run: Run) -> WorktreeProgress:
    file = relative(directory, "worktree-progress.json")
    if file.is_file():
        return WorktreeProgress.model_validate_json(file.read_bytes())
    return WorktreeProgress(tree=task_base(run).tree)


def _save_progress(directory: Path, progress: WorktreeProgress) -> None:
    atomic_json(relative(directory, "worktree-progress.json"), progress.model_dump(mode="json"))


def _dependencies(state: State, task: str) -> dict[str, str]:
    tasks = state["graph"]["tasks"]
    nodes = {
        node["task"]: node["id"] for node in state["graph"]["nodes"] if node["stage"] == "accept"
    }
    pending = list(tasks[task].get("depends_on", []))
    versions: dict[str, str] = {}
    while pending:
        dependency = pending.pop()
        if dependency in versions:
            continue
        acceptance = state["nodes"][nodes[dependency]]
        require(acceptance["status"] == "done", f"Dependency {dependency} is not accepted")
        event = next(
            item
            for item in reversed(state["events"])
            if item["event"] == "accepted" and item.get("node") == nodes[dependency]
        )
        versions[dependency] = graph_identity([event, acceptance["gate_result"]])
        pending.extend(tasks[dependency].get("depends_on", []))
    return versions


def _dependency_tree(
    base: TaskBase, progress: WorktreeProgress, dependencies: dict[str, str]
) -> str:
    repo = base.checkout
    tree = base.tree
    for intent in progress.integrated.values():
        result = intent.result
        if result.task in dependencies:
            outputs = _tree(repo, result.tree)
            tree = _replace_tree(repo, tree, {path: outputs.get(path) for path in result.paths})
    return tree


def prepare_writer(
    directory: Path, root: Path, run: Run, state: State, node: Node, dispatch: str
) -> TaskDispatch:
    """Called under the receiver lock, before asking Control to grant a worker."""
    from factory.database.sqlite.isolated_run_registry import Registry

    task = node["task"]
    base = task_base(run)
    owner = Path(base.checkout.root)
    progress = read_progress(directory, run)
    require(progress.pending is None, "Resolve the interrupted integration before issuing writers")
    dependencies = _dependencies(state, task)
    prepared = progress.copies.get(task)
    if prepared is None:
        assert run.copy_grant is not None
        _integration(owner, run, base, run.copy_grant)
        tree = _dependency_tree(base, progress, dependencies)
        issued = pin_input(owner, run, graph_identity(task), tree, dependencies)
        path = prepare_checkout(owner, run, issued, task, recover_unissued=True)
        grant = Registry(root).reserve_task_copy(run.id, task, path)
        verify_checkout(owner, run, issued, task, grant)
        prepared = TaskCopy(issued=issued, grant=grant)
        _save_progress(
            directory, progress.model_copy(update={"copies": {**progress.copies, task: prepared}})
        )
    else:
        refreshed = revalidate_writer(owner, run, progress, task, dependencies)
        if refreshed != prepared:
            _save_progress(
                directory,
                progress.model_copy(update={"copies": {**progress.copies, task: refreshed}}),
            )
        prepared = refreshed
    _complete_checkout_preparation(owner, prepared, task)
    return TaskDispatch(
        task=task,
        node=node["id"],
        grant=prepared.grant,
        input_sha256=graph_identity(prepared.issued.model_dump(mode="json")),
        generation=state.get("epochs", {}).get(agent_key(node), 0),
        operation_key=graph_identity([run.id, dispatch, "prompt"]),
    )


def validate_writer(
    owner: Path, run: Run, task: str, prepared: TaskCopy
) -> tuple[TaskBase, inputs.CheckoutIdentity]:
    base = _input(owner, run, prepared.issued)
    require(run.task_copy_grants.get(task) == prepared.grant, "Task grant differs from Control")
    return base, _writer(owner, run, prepared.issued, task, prepared.grant, base)


def revalidate_writer(
    owner: Path,
    run: Run,
    progress: WorktreeProgress,
    task: str,
    dependencies: dict[str, str],
) -> TaskCopy:
    """Rebind the input only when the retained checkout already proves the required bytes."""
    prepared = progress.copies[task]
    base, linked = validate_writer(owner, run, task, prepared)
    issued = prepared.issued
    settled = progress.latest_task_tree(task)
    current_input = issued.tree
    if issued.dependencies != dependencies:
        current_input = _dependency_tree(base, progress, dependencies)
        # Rebuilding the dependency tree can write Git objects. Recheck before reuse.
        base, linked = validate_writer(owner, run, task, prepared)
    path = prepared.grant.checkout.root.directory
    if current_input != issued.tree and settled != issued.tree:
        raise TaskRevalidationRequired(
            f"Task {task} has changed dependencies and an earlier integrated result. "
            f"Preserve {path} and reconcile the contribution in a new run."
        )
    tree = current_input if current_input != issued.tree else settled
    expected = _tree(base.checkout, tree)
    try:
        actual, _ = _inventory(linked, base, current_input, expected, frozenset())
        require(actual == expected, "Working files differ")
    except Invalid as exc:
        raise TaskRevalidationRequired(
            f"Task {task} checkout {path} needs revalidation: {exc}. "
            f"Preserve private edits and reconcile the index to {current_input} "
            f"and working files to {tree}, then use runs recover {run.id}."
        ) from exc
    if issued.dependencies == dependencies:
        return prepared
    return prepared.model_copy(
        update={"issued": pin_input(owner, run, issued.key, current_input, dependencies)}
    )


def revalidate_held_writer(directory: Path, run: Run, state: State, task: str) -> None:
    """Recheck a retained checkout before releasing its task-specific hold."""
    progress = read_progress(directory, run)
    require(progress.pending is None, "Resolve the interrupted integration before revalidation")
    require(task in progress.copies, "No retained task checkout to revalidate")
    owner = Path(task_base(run).checkout.root)
    refreshed = revalidate_writer(owner, run, progress, task, _dependencies(state, task))
    if refreshed != progress.copies[task]:
        _save_progress(
            directory, progress.model_copy(update={"copies": {**progress.copies, task: refreshed}})
        )


def verify_dispatch(
    directory: Path, run: Run, state: State, instruction: TaskDispatch, dispatch: str
) -> TaskCopy:
    node = next(node for node in state["graph"]["nodes"] if node["id"] == instruction.node)
    attempt = state["nodes"][node["id"]]
    current = (
        assignment_ticket(run.id, state["revision"], node["id"], attempt["attempt"] + 1)
        if attempt["status"] == "pending"
        else attempt.get("dispatch_id")
    )
    prepared = read_progress(directory, run).copies.get(instruction.task)
    require(
        current == dispatch
        and node["task"] == instruction.task
        and node.get("owns")
        and prepared is not None
        and prepared.grant == instruction.grant
        and instruction.input_sha256 == graph_identity(prepared.issued.model_dump(mode="json"))
        and instruction.generation == state.get("epochs", {}).get(agent_key(node), 0)
        and instruction.operation_key == graph_identity([run.id, dispatch, "prompt"]),
        "Task launch differs from the recorded checkout and dependency binding",
    )
    assert prepared is not None
    require(
        prepared.issued.dependencies == _dependencies(state, instruction.task),
        "Task dependency must be revalidated",
    )
    base = task_base(run)
    validate_writer(Path(base.checkout.root), run, instruction.task, prepared)
    return prepared


def publish_writer(
    directory: Path, run: Run, state: State, node: Node, admission: WorkerAdmission
) -> str:
    """Stage a private result for validation on the combined contents."""
    base = task_base(run)
    grant = run.copy_grant
    assert grant is not None
    owner = Path(base.checkout.root)
    progress = read_progress(directory, run)
    task, dispatch = node["task"], admission.ticket.dispatch_id
    if dispatch in progress.integrated:
        return progress.integrated[dispatch].after
    prepared = progress.copies[task]
    dependencies = _dependencies(state, task)
    intent = progress.pending
    if intent is None:
        result = collect(
            owner,
            run,
            prepared.issued,
            task,
            list(state["graph"]["tasks"]).index(task),
            prepared.grant,
            admission,
            frozenset(node["owns"]),
            frozenset(state["graph"]["tasks"][task]["scope"]) - frozenset(node["owns"]),
        )
        previous = progress.latest_task_tree(task)
        if previous != prepared.issued.tree:
            # The physical index remains pinned to first issue. A repair contributes
            # only the change from the latest publication of this task.
            issued = pin_input(owner, run, graph_identity([task, dispatch]), previous, dependencies)
            repo = base.checkout
            paths = _changes(_tree(repo, previous), _tree(repo, result.tree))
            require(set(paths) <= set(result.owns), "Repair changes another writer's output")
            result = result.model_copy(update={"issued": issued, "paths": paths})
        intent = preview(owner, run, grant, result, progress.tree, dependencies)
        _save_progress(directory, progress.model_copy(update={"pending": intent}))
    require(
        progress.rejection is None
        and intent.result.task == task
        and intent.result.stopped == admission.evidence
        and intent.before == progress.tree,
        "Another task integration awaits reconciliation",
    )
    return integrate(owner, run, intent, dependencies)


def commit_writer(
    directory: Path,
    run: Run,
    state: State,
    dispatch: str,
    record: Callable[[IntegrationIntent], None],
) -> None:
    """Commit the recorded postimage only after the original handoff finished."""
    progress = read_progress(directory, run)
    if dispatch in progress.integrated:
        return
    intent = progress.pending
    require(
        intent is not None
        and intent.result.stopped.ticket.dispatch_id == dispatch
        and intent.before == progress.tree
        and progress.rejection is None,
        "No matching task integration to commit",
    )
    assert intent is not None and intent.result.stopped.binding is not None
    node_id = intent.result.stopped.binding.node_id
    attempt = state["nodes"][node_id]
    require(
        state["run_id"] == run.id
        and attempt.get("dispatch_id") == dispatch
        and attempt["status"] == "done"
        and any(
            event["event"] == "finished"
            and event.get("node") == node_id
            and event.get("dispatch_id") == dispatch
            and event.get("outcome") == "PASS"
            for event in state["events"]
        ),
        "Task integration awaits its finished report",
    )
    owner = Path(task_base(run).checkout.root)
    _reconcile_intent(
        owner, run, intent, intent.result.issued.dependencies, destination="after", verify=True
    )
    record(intent)
    _save_progress(
        directory,
        progress.model_copy(
            update={
                "pending": None,
                "tree": intent.after,
                "integrated": {**progress.integrated, dispatch: intent},
            }
        ),
    )


def reject_writer(
    directory: Path,
    run: Run,
    state: State,
    dispatch: str,
    reason: str,
    record: Callable[[IntegrationIntent, str], None],
) -> None:
    """Restore the recorded preimage, retaining the private copy and rejection through loss."""
    progress = read_progress(directory, run)
    intent = progress.pending
    require(
        intent is not None
        and intent.result.stopped.ticket.dispatch_id == dispatch
        and intent.before == progress.tree,
        "No matching task integration to reject",
    )
    assert intent is not None
    assert intent.result.stopped.binding is not None
    attempt = state["nodes"][intent.result.stopped.binding.node_id]
    require(
        state["run_id"] == run.id
        and attempt.get("dispatch_id") == dispatch
        and attempt["status"] in {"running", "unknown", "blocked"},
        "Only an unfinished task integration can be rejected",
    )
    if progress.rejection is None:
        progress = progress.model_copy(update={"rejection": reason})
        _save_progress(directory, progress)
    assert progress.rejection is not None
    owner = Path(task_base(run).checkout.root)
    _reconcile_intent(owner, run, intent, intent.result.issued.dependencies, destination="before")
    record(intent, progress.rejection)
    _save_progress(directory, progress.model_copy(update={"pending": None, "rejection": None}))


type Tree = dict[str, GitImage]


@dataclass(frozen=True)
class TaskBase:
    checkout: inputs.CheckoutIdentity
    commit: str
    tree: str
    supplemental: tuple[inputs.InputFile, ...] = ()
    excluded: tuple[str, ...] = ()


def _base(owner: Path, run: Run) -> TaskBase:
    require(run.mode == "worktree" and run.base is not None, "Task copies require a Worktree")
    assert run.base is not None
    private = run.private_input
    if private is not None:
        inputs.verify_pin(owner, private)
        require(private.commit == run.base.commit, "Private task input differs from the run base")
        return TaskBase(
            private.preview.checkout,
            private.commit,
            private.tree,
            private.preview.supplemental,
            private.preview.excluded,
        )
    checkout = inputs._identity(owner)
    tree = inputs._oid(
        inputs._git(checkout, "rev-parse", "--verify", f"{run.base.commit}^{{tree}}")
    )
    return TaskBase(checkout, run.base.commit, tree)


def task_base(run: Run) -> TaskBase:
    from factory.project.profile_io import bound_project_locations

    locations = bound_project_locations()
    require(locations is not None, "Task copies require the authenticated installed project")
    assert locations is not None
    return _base(locations.project.checkout.root.directory, run)


def _tree(repo: inputs.CheckoutIdentity, tree: str) -> Tree:
    entries = {}
    for item in inputs._git(repo, "ls-tree", "-r", "-z", tree).split(b"\0")[:-1]:
        details, name = item.split(b"\t", 1)
        mode, kind, blob = details.split()
        path = os.fsdecode(name)
        require(
            kind == b"blob" and mode in inputs._MODES and not inputs._protected(path),
            f"Unsupported task tree entry: {path}",
        )
        entries[path] = GitImage(os.fsdecode(blob), mode == b"100755")
    return entries


def _require_tree_conversion(
    checkout: inputs.CheckoutIdentity, base: TaskBase, tree: str, files: Tree
) -> None:
    names = files.keys() | {entry.path for entry in base.supplemental}
    blocked: dict[str, str] = {}
    inputs._filters(checkout, names, blocked, source=tree)
    require(not blocked, "Unsupported task tree conversion: " + ", ".join(sorted(blocked)))


def _tree_ref(owner: Path, key: str) -> str:
    # Keep trees outside the namespace used to check private commit ancestry.
    parts = ("refs", "factory", "task-trees", key)
    metadata = owner / ".git"
    for path in (("packed-refs",), parts, ("logs", *parts)):
        inputs._check_metadata_path(metadata, path)
    return "/".join(parts)


def _bind_tree(base: TaskBase, key: str, tree: str, *, create: bool = False) -> None:
    repo = base.checkout
    ref = _tree_ref(Path(repo.root), key)
    require(
        inputs._oid(inputs._git(repo, "rev-parse", "--verify", f"{tree}^{{tree}}")) == tree,
        "Task pin needs a Git tree",
    )
    if create and not inputs._pin_value(repo, ref):
        inputs._git(repo, "update-ref", "--no-deref", ref, tree, "0" * len(tree))
    require(
        inputs._pin_value(repo, ref) == f"{tree}\n".encode("ascii"),
        "Task tree pin is missing or changed",
    )


def _input_key(issued: TaskInput) -> str:
    return "task-input-" + graph_identity([issued.run_id, issued.key, issued.dependencies])


def pin_input(
    owner: Path, run: Run, key: str, tree: str, dependencies: dict[str, str]
) -> TaskInput:
    """Pin the exact tree selected by the scheduler for these accepted dependency receipts."""
    base = _base(owner, run)
    issued = TaskInput(
        run_id=run.id, key=key, start=base.commit, tree=tree, dependencies=dependencies
    )
    repo = base.checkout
    _require_tree_conversion(repo, base, tree, _tree(repo, tree))
    _bind_tree(base, _input_key(issued), tree, create=True)
    return issued


def _input(owner: Path, run: Run, issued: TaskInput) -> TaskBase:
    base = _base(owner, run)
    require(
        issued.run_id == run.id and issued.start == base.commit, "Task input belongs to another run"
    )
    _bind_tree(base, _input_key(issued), issued.tree)
    return base


def _linked_git(
    owner: Path, path: Path, start: str, repo: inputs.CheckoutIdentity
) -> inputs.CheckoutIdentity:
    checkout = worktree.verify_linked_detached(owner, path)
    linked = replace(repo, root=str(path))
    require(
        inputs._oid(inputs._git(linked, "rev-parse", "--verify", "HEAD")) == start,
        f"Task Worktree HEAD changed: {checkout.root.path}",
    )
    return linked


def _preparation_reason(issued: TaskInput, task: str) -> str:
    return "Factory task preparation " + graph_identity([task, issued.model_dump(mode="json")])


def _matches_preparation(git_dir: Path, issued: TaskInput, task: str) -> bool:
    marker = relative(git_dir, "locked")
    return marker.is_file() and marker.read_bytes().rstrip(b"\n") == (
        _preparation_reason(issued, task).encode("ascii")
    )


def _complete_checkout_preparation(owner: Path, prepared: TaskCopy, task: str) -> None:
    from factory.isolated_runs.project import git

    checkout = prepared.grant.checkout
    with lock(relative(checkout.common_dir.directory, "factory-task-setup.lock"), wait=True):
        if _matches_preparation(checkout.git_dir.directory, prepared.issued, task):
            prepared.grant.verify()
            git(owner, "worktree", "unlock", "--", str(checkout.root.directory))


def prepare_checkout(
    owner: Path, run: Run, issued: TaskInput, task: str, *, recover_unissued: bool = False
) -> Path:
    """Complete only missing preparation effects in the exact unissued checkout."""
    base = _input(owner, run, issued)
    path = worktree.task_location(owner, run, task)
    repo = base.checkout
    created = not os.path.lexists(path)
    recover_supplemental = False
    if created:
        require(task not in run.task_copy_grants, "Reserved task checkout is missing")
        blocked: dict[str, str] = {}
        files = _tree(repo, issued.tree)
        extras = {entry.path for entry in base.supplemental}
        inputs._aliases(set(files) | extras, blocked)
        require(not blocked and not files.keys() & extras, "Unsafe task checkout input inventory")
        _require_tree_conversion(repo, base, issued.tree, files)
        with lock(relative(owner / ".git", "factory-task-setup.lock"), wait=True):
            require(not os.path.lexists(path), "Task checkout appeared during preparation")
            preparation = ("--lock", "--reason", _preparation_reason(issued, task))
            inputs._git(
                repo,
                "worktree",
                "add",
                "--quiet",
                "--detach",
                "--no-checkout",
                *(preparation if recover_unissued else ()),
                "--",
                str(path),
                issued.start,
            )
    linked = _linked_git(owner, path, issued.start, repo)
    if recover_unissued:
        git_dir = worktree.verify_linked_detached(owner, path).git_dir.directory
        require(
            _matches_preparation(git_dir, issued, task),
            "Task checkout does not match its unissued preparation",
        )
        unissued = task not in run.task_copy_grants and not os.path.lexists(
            git_dir / "factory-copy-owner"
        )
        if unissued and {entry.name for entry in path.iterdir()} == {".git"}:
            index = relative(git_dir, "index")
            if index.exists():
                worktree_inventory(path, issued.tree)
            else:
                inputs._git(linked, "read-tree", issued.tree)
            created = True
        else:
            expected = _tree(repo, issued.tree)
            actual, _ = _inventory(
                linked,
                base,
                issued.tree,
                expected,
                frozenset(),
                allow_missing_supplemental=unissued,
            )
            require(actual == expected, "Existing task preparation differs from its issued tree")
            created = False
            recover_supplemental = unissued
    elif created:
        inputs._git(linked, "read-tree", issued.tree)
    if created:
        inputs._git(linked, "checkout-index", "--all")
    if base.supplemental and (created or recover_supplemental):
        worktree.write_supplemental(owner, path, run)
    _input(owner, run, issued)
    return path


def _inventory(
    linked: inputs.CheckoutIdentity,
    base: TaskBase,
    index: str,
    expected: Tree,
    scope: frozenset[str],
    *,
    allow_missing_supplemental: bool = False,
) -> tuple[Tree, dict[str, bytes]]:
    root = Path(linked.root)
    extra = {entry.path for entry in base.supplemental}
    for entry in base.supplemental:
        if not os.path.lexists(relative(root, entry.path)):
            require(allow_missing_supplemental, f"Missing supplemental task input: {entry.path}")
            continue
        inputs.read_supplemental(root, entry)
    indexed, all_new, ignored = worktree_inventory(root, index)
    new = all_new - expected.keys() - extra
    blocked = (
        (new - scope)
        | (ignored - expected.keys() - extra)
        | ((all_new - extra) & set(base.excluded))
    )
    require(not blocked, "Unexpected or ignored task files: " + ", ".join(sorted(blocked)))
    names = set(expected) | new | indexed
    aliases: dict[str, str] = {}
    inputs._aliases(names | extra, aliases)
    require(not aliases, "Aliased task paths: " + ", ".join(sorted(aliases)))
    tree: Tree = {}
    updates: dict[str, bytes] = {}
    algorithm = "sha1" if len(base.commit) == 40 else "sha256"
    with inputs._directory(root) as fd:
        files = inputs._Files(fd)
        for path in sorted(names):
            require(not inputs._protected(path), f"Protected task file: {path}")
            try:
                data, info = files.read(path)
            except FileNotFoundError:
                continue
            blob = hashlib.new(algorithm, f"blob {len(data)}\0".encode("ascii"))
            blob.update(data)
            image = GitImage(blob.hexdigest(), bool(info.st_mode & stat.S_IXUSR))
            tree[path] = image
            if expected.get(path) != image and path in scope:
                updates[path] = data
    return tree, updates


def verify_checkout(owner: Path, run: Run, issued: TaskInput, task: str, grant: CopyGrant) -> None:
    """Verify the initial index and working bytes before granting the first task writer."""
    base = _input(owner, run, issued)
    linked = _writer(owner, run, issued, task, grant, base)
    expected = _tree(base.checkout, issued.tree)
    current, _ = _inventory(linked, base, issued.tree, expected, frozenset())
    require(current == expected, "Prepared task Worktree differs from its issued tree")


def _writer(
    owner: Path,
    run: Run,
    issued: TaskInput,
    task: str,
    grant: CopyGrant,
    base: TaskBase,
) -> inputs.CheckoutIdentity:
    path = worktree.task_location(owner, run, task)
    require(grant.checkout.root.directory == path, "Writer grant belongs to another task copy")
    grant.verify()
    return _linked_git(owner, path, issued.start, base.checkout)


def _replace_tree(
    repo: inputs.CheckoutIdentity, tree: str, changes: dict[str, GitImage | None]
) -> str:
    zero = b"0" * len(tree)
    records = []
    for path, image in sorted(changes.items()):
        if image is None:
            mode, blob = b"0", zero
        else:
            mode = b"100755" if image.executable else b"100644"
            blob = image.object_id.encode("ascii")
        records.append(mode + b" " + blob + b"\t" + os.fsencode(path) + b"\0")
    with tempfile.TemporaryDirectory(prefix="factory-task-index-") as temp:
        env = {"GIT_INDEX_FILE": str(Path(temp) / "index")}
        inputs._git(repo, "read-tree", tree, env=env)
        inputs._git(repo, "update-index", "-z", "--index-info", env=env, data=b"".join(records))
        return inputs._oid(inputs._git(repo, "write-tree", env=env))


def _changes(before: Tree, after: Tree) -> tuple[str, ...]:
    return tuple(
        sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
    )


def _result_key(result: TaskResult) -> str:
    return "task-result-" + graph_identity(
        [
            result.issued.run_id,
            result.task,
            result.stopped.model_dump(mode="json"),
        ]
    )


def collect(
    owner: Path,
    run: Run,
    issued: TaskInput,
    task: str,
    priority: int,
    grant: CopyGrant,
    admission: WorkerAdmission,
    owns: frozenset[str],
    reads: frozenset[str],
) -> TaskResult:
    """Capture only the authorized delta from a positively reconciled writer."""
    base = _input(owner, run, issued)
    linked = _writer(owner, run, issued, task, grant, base)
    stopped = admission.evidence
    address = admission.ticket.scope
    require(
        stopped is not None
        and stopped.status == "effects_stopped"
        and admission.binding is not None
        and stopped.binding == admission.binding
        and stopped.ticket == admission.ticket
        and address.address.run_id == run.id
        and address.resource_id == linked.root
        and address.start_attempt_id == run.start_attempt_id,
        "Task result requires matching writer cessation evidence",
    )
    assert stopped is not None
    repo = base.checkout
    expected = _tree(repo, issued.tree)
    old_extras = {entry.path for entry in base.supplemental} | set(base.excluded)
    require(not owns & old_extras, "A task cannot own supplemental or excluded inputs")
    for path in reads:
        require(not inputs._protected(path), f"Unsupported required task input: {path}")
    current, updates = _inventory(linked, base, issued.tree, expected, owns)
    changed = _changes(expected, current)
    require(
        frozenset(changed) <= owns,
        "Task changed unowned files: " + ", ".join(sorted(set(changed) - owns)),
    )
    blocked: dict[str, str] = {}
    inputs._filters(linked, set(changed), blocked)
    require(not blocked, "Unsupported task output conversion: " + ", ".join(sorted(blocked)))
    for path, data in updates.items():
        object_id = inputs._oid(
            inputs._git(repo, "hash-object", "-w", "--no-filters", "--stdin", data=data)
        )
        require(object_id == current[path].object_id, f"Task output changed: {path}")
    tree = _replace_tree(repo, issued.tree, {path: current.get(path) for path in changed})
    require(_tree(repo, tree) == current, "Task tree differs from the captured bytes")
    contribution(repo, issued.tree, tree)
    result = TaskResult(
        issued=issued,
        task=task,
        priority=priority,
        writer=grant,
        stopped=stopped,
        tree=tree,
        paths=changed,
        owns=tuple(sorted(owns)),
        reads=tuple(sorted(reads)),
    )
    grant.verify()
    _bind_tree(base, _result_key(result), tree, create=True)
    return result


def ordered(results: tuple[TaskResult, ...]) -> tuple[TaskResult, ...]:
    """Use graph priority and stable task ID for simultaneously ready results."""
    require(len({item.task for item in results}) == len(results), "Multiple results for one task")
    return tuple(sorted(results, key=lambda item: (item.priority, item.task)))


def _integration(
    owner: Path, run: Run, base: TaskBase, grant: CopyGrant
) -> inputs.CheckoutIdentity:
    path = worktree.location(owner, run)
    require(
        run.copy_grant == grant and grant.checkout.root.directory == path,
        "Integration needs the run's reserved Worktree",
    )
    grant.verify()
    if run.private_input is not None:
        return _linked_git(owner, path, base.commit, base.checkout)
    linked = replace(base.checkout, root=str(path))
    require(
        worktree.inspect(owner, run) == path
        and inputs._oid(inputs._git(linked, "rev-parse", "--verify", "HEAD")) == base.commit,
        "Integration checkout no longer matches the public Worktree base",
    )
    return linked


def _plan(
    base: TaskBase,
    linked: inputs.CheckoutIdentity,
    result: TaskResult,
    before: str,
    dependencies: dict[str, str],
) -> tuple[Tree, Tree, str]:
    _bind_tree(base, _result_key(result), result.tree)
    require(
        all(dependencies.get(key) == value for key, value in result.issued.dependencies.items()),
        "Task dependency receipts changed before integration",
    )
    repo = base.checkout
    source = _tree(repo, result.issued.tree)
    target = _tree(repo, result.tree)
    paths = result.paths
    require(
        _changes(source, target) == paths and set(paths) <= set(result.owns),
        "Task result inventory differs from its tree or authority",
    )
    current = _tree(repo, before)
    conflicts = sorted(
        path for path in set(paths) | set(result.reads) if current.get(path) != source.get(path)
    )
    require(not conflicts, "Task integration preimages changed: " + ", ".join(conflicts))
    merged = (current.keys() - set(paths)) | (target.keys() & set(paths))
    aliases: dict[str, str] = {}
    merged |= {item.path for item in base.supplemental}
    inputs._aliases(merged, aliases)
    for name in merged:
        parts = inputs._parts(name)
        for index in range(1, len(parts)):
            prefix = "/".join(parts[:index])
            if prefix in merged:
                aliases[name] = prefix
    require(not aliases, "Task integration path collision: " + ", ".join(sorted(aliases)))
    after = _replace_tree(repo, before, {path: target.get(path) for path in paths})
    combined = _tree(repo, after)
    require(
        _changes(current, combined) == paths,
        "Task integration tree differs from its preview",
    )
    # Integration and the next checkout can have different worktree config.
    _require_tree_conversion(repo, base, after, combined)
    _require_tree_conversion(linked, base, after, combined)
    return current, combined, after


def _integration_key(result: TaskResult, before: str) -> str:
    return "integration-" + graph_identity([_result_key(result), before])


def preview(
    owner: Path,
    run: Run,
    grant: CopyGrant,
    result: TaskResult,
    before: str,
    dependencies: dict[str, str],
) -> IntegrationIntent:
    """Plan one publication. Persist the returned intent before writing any working files."""
    base = _input(owner, run, result.issued)
    linked = _integration(owner, run, base, grant)
    expected, _, after = _plan(base, linked, result, before, dependencies)
    current, _ = _inventory(linked, base, base.tree, expected, frozenset())
    require(current == expected, "Integration candidate differs from its recorded tree")
    _bind_tree(base, _integration_key(result, before), after, create=True)
    return IntegrationIntent(result=result, grant=grant, before=before, after=after)


def _reject_ignored_additions(linked: inputs.CheckoutIdentity, additions: set[str]) -> None:
    if not additions:
        return
    # check-ignore does not support Git's literal pathspec flag. A leading
    # './' keeps filenames beginning with ':' literal in its stdin protocol.
    result = subprocess.run(
        [linked.git_executable, "check-ignore", "--no-index", "-z", "--stdin"],
        cwd=linked.root,
        env=checkout_environment(),
        input=inputs._path_bytes({"./" + path for path in additions}),
        capture_output=True,
        timeout=time_left(60),
        check=False,
    )
    require(
        result.returncode in (0, 1) and not result.stderr, "Cannot verify integration ignore rules"
    )
    ignored = {path.removeprefix("./") for path in inputs._names(result.stdout)}
    require(not ignored, "Integration would create ignored output: " + ", ".join(sorted(ignored)))


def integrate(
    owner: Path, run: Run, intent: IntegrationIntent, dependencies: dict[str, str]
) -> str:
    """Reconcile a durable intent, then return the exact tree for subsequent verification."""
    return _reconcile_intent(owner, run, intent, dependencies, destination="after")


def _reconcile_intent(
    owner: Path,
    run: Run,
    intent: IntegrationIntent,
    dependencies: dict[str, str],
    *,
    destination: Literal["before", "after"],
    verify: bool = False,
) -> str:
    base = _input(owner, run, intent.result.issued)
    grant = intent.grant
    linked = _integration(owner, run, base, grant)
    gitdir = grant.checkout.git_dir.directory
    lock_file = "factory-integration.lock"
    inputs._check_metadata_path(gitdir, (lock_file,))
    with lock(gitdir / lock_file, wait=True):
        _integration(owner, run, base, grant)
        _bind_tree(base, _integration_key(intent.result, intent.before), intent.after)
        before_tree, after_tree, after = _plan(
            base, linked, intent.result, intent.before, dependencies
        )
        require(after == intent.after, "Task integration differs from its recorded intent")
        start, end = intent.before, after
        expected, target = before_tree, after_tree
        if destination == "before":
            start, end = end, start
            expected, target = target, expected
        repo = base.checkout
        inventory = expected | target
        current, _ = _inventory(linked, base, base.tree, inventory, frozenset())
        if current == target:
            return end
        require(not verify, "Finished task integration differs from its recorded postimage")
        paths = _changes(expected, current)
        require(current == expected, "Integration state needs reconciliation: " + ", ".join(paths))
        delta = contribution(repo, start, end)
        _reject_ignored_additions(linked, target.keys() - expected.keys())
        blocked: dict[str, str] = {}
        inputs._filters(linked, set(delta.paths), blocked)
        require(not blocked, "Unsupported integration conversion: " + ", ".join(sorted(blocked)))
        inputs._git(linked, "apply", "--check", "--binary", "--whitespace=nowarn", data=delta.patch)
        grant.verify()
        inputs._git(linked, "apply", "--binary", "--whitespace=nowarn", data=delta.patch)
        current, _ = _inventory(linked, base, base.tree, inventory, frozenset())
        require(current == target, "Integrated contents differ from the recorded intent")
        return end
