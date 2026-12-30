from __future__ import annotations

import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.contracts.admission import (
    WorkerAdmission,
    WorkerBinding,
    WorkerEvidence,
    WorkerScope,
    WorkerTicket,
)
from factory.contracts.runs import RunAddress
from factory.git_environment import checkout_environment
from factory.isolated_runs import task_result, worktree, worktree_input
from factory.isolated_runs.binding import Binding
from factory.isolated_runs.contracts import Base, Request, Run
from factory.isolated_runs.git_archive import require_public_base
from factory.isolated_runs.project import run_directory
from factory.locations import CopyGrant, physical_checkout
from factory.paths import FACTORY_ROOT
from factory.runtime.workflow_core import Invalid, atomic_json, digest, graph_identity
from factory.runtime.workspace import (
    commit_managed_candidate,
    plan_managed_terminal,
    worktree_inventory,
)

pytestmark = pytest.mark.level("integration")
RUN_ID = "run-123456789abc"
ATTEMPT = "a" * 32


def git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.hooksPath=/dev/null", *args],
        cwd=root,
        env=checkout_environment(),
        check=True,
        capture_output=True,
    ).stdout


@dataclass(frozen=True)
class Project:
    owner: Path
    candidate: Path
    run: Run
    base: worktree_input.WorktreeInput
    grant: CopyGrant

    def pin(self, tree: str, dependencies: dict[str, str] | None = None) -> task_result.TaskInput:
        deps = dependencies or {}
        return task_result.pin_input(self.owner, self.run, graph_identity(deps), tree, deps)

    def writer(self, issued: task_result.TaskInput, task: str) -> tuple[Path, CopyGrant]:
        path = task_result.prepare_checkout(self.owner, self.run, issued, task)
        grant = CopyGrant(checkout=physical_checkout(path), token=graph_identity(task))
        assert grant.acquire()
        task_result.verify_checkout(self.owner, self.run, issued, task, grant)
        return path, grant

    def stop(self, task: str, path: Path) -> WorkerAdmission:
        stopped = WorkerEvidence(
            status="effects_stopped",
            operation_key=graph_identity(["edit", task]),
            proof_id=f"fixture-{task}-returned",
            binding=WorkerBinding(node_id=task, handle=task, generation=1),
            ticket=WorkerTicket(
                scope=WorkerScope(
                    address=RunAddress(factory_id="fixture", run_id=self.run.id),
                    resource_id=str(path),
                    start_attempt_id=ATTEMPT,
                ),
                dispatch_id=graph_identity(task)[:32],
                pool="writer",
                fingerprint=graph_identity(str(path)),
            ),
        )
        return WorkerAdmission(ticket=stopped.ticket, binding=stopped.binding, evidence=stopped)

    def collect(
        self,
        issued: task_result.TaskInput,
        task: str,
        grant: CopyGrant,
        *owns: str,
        reads: frozenset[str] = frozenset(),
    ) -> task_result.TaskResult:
        return task_result.collect(
            self.owner,
            self.run,
            issued,
            task,
            1,
            grant,
            self.stop(task, grant.checkout.root.directory),
            frozenset(owns),
            reads,
        )

    def preview(
        self,
        result: task_result.TaskResult,
        before: str,
        dependencies: dict[str, str] | None = None,
    ) -> task_result.IntegrationIntent:
        return task_result.preview(
            self.owner, self.run, self.grant, result, before, dependencies or {}
        )

    def apply(
        self, intent: task_result.IntegrationIntent, dependencies: dict[str, str] | None = None
    ) -> str:
        return task_result.integrate(self.owner, self.run, intent, dependencies or {})


@pytest.fixture
def project(tmp_path: Path) -> Project:
    owner = tmp_path.resolve() / "owner checkout"
    owner.mkdir()
    git(owner, "init", "--initial-branch=main")
    git(owner, "config", "user.name", "Task Result Fixture")
    git(owner, "config", "user.email", "fixture@example.invalid")
    git(owner, "config", "commit.gpgSign", "false")
    git(owner, "config", "core.autocrlf", "false")
    (owner / ".gitignore").write_text(".env\n*.ignored\n")
    (owner / "one").write_text("one\n")
    (owner / "two").write_text("two\n")
    (owner / "obsolete").write_text("obsolete\n")
    (owner / "rename source").write_text("rename me\n")
    git(owner, "add", "--all")
    git(owner, "commit", "-qm", "Initial")
    (owner / "one").write_text("staged one\n")
    git(owner, "add", "--", "one")
    (owner / "one").write_text("owner working one\n")
    extra = b"fixture extra outside Git"
    (owner / "extra").write_bytes(extra)
    (owner / ".env").write_text("synthetic ignored fixture\n")
    snapshot = worktree_input.preview(owner, ("extra",))
    start = worktree_input.capture(owner, snapshot, key=RUN_ID)
    definition = (FACTORY_ROOT / "graphs/isolated-run.yaml").read_text()
    run = Run(
        id=RUN_ID,
        config_path=".factory/factory.yaml",
        mode="worktree",
        stage="finalize",
        definition=definition,
        definition_sha256=digest(definition.encode()),
        request=Request(
            key="worktree",
            mode="worktree",
            task="fixture",
            accept_local_commit=True,
            snapshot=snapshot.sha256,
        ),
        private_input=start,
        private_generation="b" * 64,
        original_head=snapshot.head,
        source_branch="main",
        base=Base(commit=start.commit, branch=None),
        created_at=1.0,
        start_attempt_id=ATTEMPT,
    )
    atomic_json(run_directory(owner, run.id) / "input-0.json", extra.hex())
    candidate = worktree.create(owner, run)
    worktree.materialize_supplemental(owner, candidate, run)
    grant = CopyGrant(checkout=physical_checkout(candidate), token="c" * 64)
    assert grant.acquire()
    return Project(owner, candidate, run.model_copy(update={"copy_grant": grant}), start, grant)


def owner_state(root: Path) -> tuple[bytes, ...]:
    return (
        (root / ".git/index").read_bytes(),
        git(root, "rev-parse", "HEAD"),
        git(root, "symbolic-ref", "HEAD"),
        git(root, "diff", "--cached", "--binary"),
        git(root, "diff", "--binary"),
        (root / "extra").read_bytes(),
        (root / ".env").read_bytes(),
    )


def interrupted_apply(project: Project, intent: task_result.IntegrationIntent, state: Path) -> None:
    state.write_text(project.run.model_dump_json(), encoding="utf-8")
    payload = state.with_suffix(".intent")
    payload.write_text(intent.model_dump_json())
    loader = """
import os
import signal
import sys
from pathlib import Path

from factory.isolated_runs.contracts import Run
from factory.isolated_runs.task_result import IntegrationIntent, integrate

owner, run_file, intent_file = map(Path, sys.argv[1:])
run = Run.model_validate_json(run_file.read_bytes())
intent = IntegrationIntent.model_validate_json(intent_file.read_bytes())
integrate(owner, run, intent, intent.result.issued.dependencies)
os.kill(os.getpid(), signal.SIGKILL)
"""
    outcome = subprocess.run(
        [sys.executable, "-c", loader, str(project.owner), str(state), str(payload)],
        env={**checkout_environment(), "PYTHONPATH": str(Path(task_result.__file__).parents[2])},
        cwd=state.parent,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert outcome.returncode == -signal.SIGKILL, outcome.stderr.decode()


def test_pinned_siblings_merge_once_and_seal_one_terminal_child(
    project: Project, tmp_path: Path
) -> None:
    owner = owner_state(project.owner)
    initial = project.pin(project.base.tree)
    path, grant = project.writer(initial, "predecessor")
    (path / "one").write_text("accepted predecessor\n")
    (path / "obsolete").unlink()
    (path / "generated").write_bytes(b"\0generated\xff")
    (path / "generated").chmod(0o755)
    prerequisite = project.collect(initial, "predecessor", grant, "one", "obsolete", "generated")
    accepted = project.apply(project.preview(prerequisite, initial.tree))
    deps = {"predecessor": graph_identity(prerequisite.model_dump(mode="json"))}
    pinned = project.pin(accepted, deps)
    path_a, grant_a = project.writer(pinned, "a")
    assert (path_a / "one").read_text() == "accepted predecessor\n"
    assert not (path_a / "obsolete").exists()
    assert (path_a / "generated").stat().st_mode & 0o100
    (path_a / "two").write_text("a changed two\n")
    (path_a / "new a").write_bytes(b"\0a\x80\0")
    a = project.collect(pinned, "a", grant_a, "two", "new a")
    assert a.paths == ("new a", "two")
    intent = project.preview(a, accepted, deps)
    checkpoint = tmp_path / "run.json"
    interrupted_apply(project, intent, checkpoint)
    resumed = task_result.IntegrationIntent.model_validate_json(
        checkpoint.with_suffix(".intent").read_bytes()
    )
    assert project.apply(resumed, deps) == intent.after
    assert (project.candidate / "new a").read_bytes() == b"\0a\x80\0"
    assert (project.candidate / "two").read_text() == "a changed two\n"

    reopened = task_result.TaskInput.model_validate_json(pinned.model_dump_json())
    path_b, grant_b = project.writer(reopened, "b")
    assert (path_b / "two").read_text() == "two\n"
    assert not (path_b / "new a").exists()
    assert (path_b / "generated").read_bytes() == b"\0generated\xff"
    assert git(path_b, "rev-parse", "HEAD").strip().decode() == pinned.start
    assert git(path_b, "ls-files", "--", "extra") == b""
    (path_b / "rename source").rename(path_b / "renamed")
    assert task_result.prepare_checkout(project.owner, project.run, reopened, "b") == path_b
    assert (path_b / "renamed").is_file()
    b = project.collect(
        reopened, "b", grant_b, "rename source", "renamed", reads=frozenset({"generated"})
    )
    assert b.paths == ("rename source", "renamed")
    assert task_result.ordered((b, a)) == (a, b)
    with pytest.raises(Invalid, match="dependency receipts changed"):
        project.preview(b, intent.after, {"predecessor": "f" * 64})
    combined_intent = project.preview(b, intent.after, deps)
    combined = project.apply(combined_intent, deps)
    assert combined == combined_intent.after
    assert (project.candidate / "renamed").read_text() == "rename me\n"
    assert not (project.candidate / "rename source").exists()
    assert git(project.candidate, "rev-parse", "HEAD").strip().decode() == pinned.start

    binding = Binding(
        run_id=project.run.id,
        workspace=str(project.candidate),
        config_path=".factory/factory.yaml",
        task="fixture",
        mode="worktree",
        base_sha=pinned.start,
        review_policy_base_sha=project.base.preview.head,
        copy_token=project.grant.token,
        terminal_authority=project.run.terminal_authority,
    )
    control = tmp_path / "terminal"
    paths = frozenset(prerequisite.paths + a.paths + b.paths)
    terminal = plan_managed_terminal(
        project.candidate, control, binding, paths, "Accepted test result"
    )
    assert terminal.tree == combined
    commit = commit_managed_candidate(project.candidate, control, binding, terminal)
    assert git(
        project.candidate, "rev-list", "--parents", "-n", "1", commit.sha
    ).decode().split() == [
        commit.sha,
        pinned.start,
    ]
    assert commit.changed_paths == paths
    assert owner_state(project.owner) == owner
    require_public_base(project.owner, project.base.preview.head)


@pytest.mark.parametrize(
    ("path_a", "path_b", "reads", "conflict"),
    [
        ("one", "one", frozenset(), "one"),
        ("shared", "shared", frozenset(), "shared"),
        ("one", "two", frozenset({"one"}), "one"),
    ],
)
def test_conflicting_writes_and_changed_inputs_keep_both_results(
    project: Project, path_a: str, path_b: str, reads: frozenset[str], conflict: str
) -> None:
    base = project.pin(project.base.tree)
    folder_a, grant_a = project.writer(base, "a")
    folder_b, grant_b = project.writer(base, "b")
    if path_a == "shared":
        (folder_a / "rename source").rename(folder_a / path_a)
    (folder_a / path_a).write_text("only a\n")
    (folder_b / path_b).write_text("only b\n")
    a = project.collect(base, "a", grant_a, path_a, "rename source")
    b = project.collect(base, "b", grant_b, path_b, reads=reads)
    integrated = project.apply(project.preview(a, base.tree))
    with pytest.raises(Invalid, match=f"preimages changed: {conflict}"):
        project.preview(b, integrated)
    assert (project.candidate / path_a).read_text() == "only a\n"
    assert (folder_b / path_b).read_text() == "only b\n"
    for result in (a, b):
        assert (
            git(project.owner, "show", f"{result.tree}:{result.paths[-1]}")
            .strip()
            .startswith(b"only")
        )


@pytest.mark.parametrize(
    "issue",
    [
        "ignored",
        "out of scope",
        "supplemental",
        "symlink",
        "staged",
        "missing pin",
        "switched pin",
        "unknown",
    ],
)
def test_unsafe_writer_evidence_never_publishes(project: Project, issue: str) -> None:
    issued = project.pin(project.base.tree)
    path, grant = project.writer(issued, "a")
    (path / "one").write_text("writer contents\n")
    match = "Unexpected or ignored"
    proof = project.stop("a", path)
    if issue == "ignored":
        (path / "x.ignored").touch()
    elif issue == "out of scope":
        (path / "two").write_text("outside write scope\n")
        match = "changed unowned files: two"
    elif issue == "supplemental":
        (path / "extra").write_text("replaced input\n")
        match = "Supplemental Worktree input changed"
    elif issue == "symlink":
        (path / "one").unlink()
        (path / "one").symlink_to(project.owner / "one")
        match = "Unsafe or aliased"
    elif issue == "staged":
        git(path, "add", "--", "one")
        match = "index differs"
    elif issue in {"missing pin", "switched pin"}:
        ref = task_result._tree_ref(project.owner, task_result._input_key(issued))
        args = ("-d", ref) if issue == "missing pin" else (ref, project.base.preview.head)
        git(project.owner, "update-ref", *args)
        match = "pin is missing or changed"
        with pytest.raises(Invalid, match=match):
            task_result.prepare_checkout(project.owner, project.run, issued, "a")
        assert (path / "one").read_text() == "writer contents\n"
    elif issue == "unknown":
        proof = proof.model_copy(
            update={"evidence": WorkerEvidence(ticket=proof.ticket, status="unknown")}
        )
        match = "cessation evidence"
    with pytest.raises(Invalid, match=match):
        task_result.collect(
            project.owner,
            project.run,
            issued,
            "a",
            1,
            grant,
            proof,
            frozenset({"one", "x.ignored"}),
            frozenset(),
        )
    assert (project.candidate / "one").read_text() == "owner working one\n"


def test_task_inventory_separates_git_tags_from_path_bytes(project: Project) -> None:
    issued = project.pin(project.base.tree)
    path, _ = project.writer(issued, "consumer")
    added = {"H untracked", "-file", "new.ignored"}
    if sys.platform != "win32":
        added.update({"? untracked", "line\nbreak"})
    for name in added:
        (path / name).touch()
    indexed, new, ignored = worktree_inventory(path, issued.tree)
    assert indexed == {".gitignore", "one", "two", "obsolete", "rename source"}
    assert new == added | {"extra"}
    assert ignored == {"new.ignored"}
    git(path, "update-index", "--assume-unchanged", "one")
    with pytest.raises(Invalid, match="index differs"):
        worktree_inventory(path, issued.tree)


def test_writer_rechecks_grant_after_dependency_rebuild_and_on_reentry(project: Project) -> None:
    task = "consumer"
    issued = project.pin(project.base.tree)
    _, grant = project.writer(issued, task)
    run = project.run.model_copy(update={"task_copy_grants": {task: grant}})
    prepared = task_result.TaskCopy(issued=issued, grant=grant)
    progress = task_result.WorktreeProgress(tree=issued.tree, copies={task: prepared})
    args = project.owner, run, progress, task
    assert task_result.revalidate_writer(*args, {}) == prepared

    def release_during_rebuild(
        base: task_result.TaskBase,
        progress: task_result.WorktreeProgress,
        dependencies: dict[str, str],
    ) -> str:
        grant.release()
        return base.tree

    with patch.object(task_result, "_dependency_tree", release_during_rebuild):
        with pytest.raises(Invalid, match="reservation is missing"):
            task_result.revalidate_writer(*args, {"parent": "a" * 64})
    with pytest.raises(Invalid, match="reservation is missing"):
        task_result.revalidate_writer(*args, {})


def test_mixed_application_is_held_for_reconciliation(project: Project) -> None:
    issued = project.pin(project.base.tree)
    path, grant = project.writer(issued, "a")
    for name in ("one", "two"):
        (path / name).write_text(f"accepted {name}\n")
    result = project.collect(issued, "a", grant, "one", "two")
    intent = project.preview(result, issued.tree)
    (project.candidate / "one").write_text("accepted one\n")
    with pytest.raises(Invalid, match="needs reconciliation: one"):
        project.apply(intent)
    assert (project.candidate / "one").read_text() == "accepted one\n"
    assert (project.candidate / "two").read_text() == "two\n"
    assert (path / "two").read_text() == "accepted two\n"


def test_wrong_writer_grant_and_stale_cessation_do_not_publish(project: Project) -> None:
    issued = project.pin(project.base.tree)
    path_a, grant_a = project.writer(issued, "a")
    _, grant_b = project.writer(issued, "b")
    (path_a / "one").write_text("edited\n")
    with pytest.raises(Invalid, match="grant belongs to another task"):
        project.collect(issued, "a", grant_b, "one")
    admission = project.stop("a", path_a)
    replacement = admission.ticket.model_copy(update={"dispatch_id": "f" * 32})
    with pytest.raises(Invalid, match="cessation evidence"):
        task_result.collect(
            project.owner,
            project.run,
            issued,
            "a",
            1,
            grant_a,
            admission.model_copy(update={"ticket": replacement}),
            frozenset({"one"}),
            frozenset(),
        )


def test_integration_does_not_publish_an_addition_newly_ignored_by_candidate(
    project: Project,
) -> None:
    issued = project.pin(project.base.tree)
    path_a, grant_a = project.writer(issued, "a")
    path_b, grant_b = project.writer(issued, "b")
    (path_a / ".gitignore").write_text(".env\n*.ignored\nnew output\n")
    (path_b / "new output").write_text("would be ignored\n")
    a = project.collect(issued, "a", grant_a, ".gitignore")
    b = project.collect(issued, "b", grant_b, "new output")
    integrated = project.apply(project.preview(a, issued.tree))
    intent = project.preview(b, integrated)
    with pytest.raises(Invalid, match="ignored output: new output"):
        project.apply(intent)
    assert not (project.candidate / "new output").exists()
    assert (path_b / "new output").read_text() == "would be ignored\n"


@pytest.mark.parametrize("first", ["lines", "attrs"])
def test_combination_rejects_conversion_of_a_sibling_addition(project: Project, first: str) -> None:
    issued = project.pin(project.base.tree)
    lines, lines_grant = project.writer(issued, "lines")
    attrs, attrs_grant = project.writer(issued, "attrs")
    (lines / "lines").write_bytes(b"hello\r\n")
    (attrs / ".gitattributes").write_text("lines text\n")
    results = {
        "lines": project.collect(issued, "lines", lines_grant, "lines"),
        "attrs": project.collect(issued, "attrs", attrs_grant, ".gitattributes"),
    }
    integrated = project.apply(project.preview(results[first], issued.tree))
    second = "attrs" if first == "lines" else "lines"
    refs = git(project.owner, "for-each-ref", "refs/factory/task-trees")
    with pytest.raises(Invalid, match="Unsupported task tree conversion: lines"):
        project.preview(results[second], integrated)
    assert git(project.owner, "for-each-ref", "refs/factory/task-trees") == refs
    assert (project.candidate / "lines").is_file() == (first == "lines")
    assert (project.candidate / ".gitattributes").is_file() == (first == "attrs")
    assert (lines / "lines").read_bytes() == b"hello\r\n"
    assert (attrs / ".gitattributes").read_text() == "lines text\n"
    assert git(project.owner, "show", f"{results['lines'].tree}:lines") == b"hello\r\n"
    assert git(project.owner, "show", f"{results['attrs'].tree}:.gitattributes") == b"lines text\n"


def test_integration_rejects_conversion_of_an_unchanged_tracked_path(project: Project) -> None:
    issued = project.pin(project.base.tree)
    path, grant = project.writer(issued, "attrs")
    (path / ".gitattributes").write_text("one text\n")
    result = project.collect(issued, "attrs", grant, ".gitattributes")
    with pytest.raises(Invalid, match="Unsupported task tree conversion: one"):
        project.preview(result, issued.tree)
    with pytest.raises(Invalid, match="Unsupported task tree conversion: one"):
        project.pin(result.tree, {"attrs": "a" * 64})
    assert not (project.candidate / ".gitattributes").exists()
    assert (project.candidate / "one").read_text() == "owner working one\n"
    assert git(project.owner, "show", f"{result.tree}:.gitattributes") == b"one text\n"


def test_integration_rechecks_conversion_after_preparing_the_intent(project: Project) -> None:
    issued = project.pin(project.base.tree)
    path, grant = project.writer(issued, "a")
    (path / "one").write_text("changed one\n")
    result = project.collect(issued, "a", grant, "one")
    intent = project.preview(result, issued.tree)
    (project.owner / ".git/info/attributes").write_text("two text\n")
    with pytest.raises(Invalid, match="Unsupported task tree conversion: two"):
        project.apply(intent)
    assert (project.candidate / "one").read_text() == "owner working one\n"
    assert git(project.owner, "show", f"{result.tree}:one") == b"changed one\n"


@pytest.mark.parametrize("owner_config", [True, False])
def test_integration_checks_both_worktree_attribute_contexts(
    project: Project, tmp_path: Path, owner_config: bool
) -> None:
    issued = project.pin(project.base.tree)
    path, grant = project.writer(issued, "a")
    (path / "one").write_text("changed one\n")
    result = project.collect(issued, "a", grant, "one")
    checkout = project.owner if owner_config else project.candidate
    other = project.candidate if owner_config else project.owner
    attributes = tmp_path / "checkout-only-attributes"
    attributes.write_text("two text\n")
    git(project.owner, "config", "extensions.worktreeConfig", "true")
    git(checkout, "config", "--worktree", "core.attributesFile", str(attributes))
    assert git(checkout, "check-attr", "text", "--", "two") == b"two: text: set\n"
    assert git(other, "check-attr", "text", "--", "two") == b"two: text: unspecified\n"
    with pytest.raises(Invalid, match="Unsupported task tree conversion: two"):
        project.preview(result, issued.tree)
    assert (project.candidate / "one").read_text() == "owner working one\n"
