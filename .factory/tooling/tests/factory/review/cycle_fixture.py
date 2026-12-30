"""Local Review candidate and command inputs for the two entry points."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

from factory.processes import improvement_child, improvement_patch
from factory.review.protocol.shapes import ImprovementStart
from tests.ocr_fixture import provision


@dataclass(frozen=True)
class ExpectedFile:
    before: bytes | None
    after: bytes | None

    @property
    def old_sha256(self) -> str | None:
        return hashlib.sha256(self.before).hexdigest() if self.before is not None else None

    @property
    def new_sha256(self) -> str | None:
        return hashlib.sha256(self.after).hexdigest() if self.after is not None else None


class ReviewCycleFixture:
    edited_path = "lib/example.dart"
    deleted_path = "lib/obsolete.dart"
    added_path = "lib/history.dart"

    def __init__(self, root: Path, *, baseline_paths: Sequence[str] = ()) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        edited = self.root / self.edited_path
        deleted = self.root / self.deleted_path
        edited.parent.mkdir(parents=True, exist_ok=True)
        self._git("init", "-q", "--initial-branch=main")
        before = b"before\n"
        removed = b"legacy receipt\n"
        edited.write_bytes(before)
        deleted.write_bytes(removed)
        self._git("add", "--", self.edited_path, self.deleted_path, *baseline_paths)
        self._git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=.git/unused-hooks",
            "commit",
            "-qm",
            "Review cycle baseline",
        )
        self.base_sha = self.head_sha()
        self.expected_files = {
            self.edited_path: ExpectedFile(before, b"Approved label\n"),
            self.deleted_path: ExpectedFile(removed, None),
            self.added_path: ExpectedFile(None, b"return history\n"),
        }
        self.write_candidate()
        provision(self.root)

    @property
    def scope(self) -> list[str]:
        return sorted(self.expected_files)

    def _git(self, *args: str) -> bytes:
        return subprocess.check_output(["git", "-C", str(self.root), *args])

    def head_sha(self) -> str:
        return self._git("rev-parse", "HEAD").decode("ascii").strip()

    def improvement_start(self, paths: list[str]) -> ImprovementStart:
        store = self.root / ".factory/memory/self-improvement/parent-fixture/blobs"
        return improvement_child._comparison(
            {
                "parent": "parent-fixture",
                "source_sha256": hashlib.sha256(b"child task").hexdigest(),
                "before": improvement_patch.capture(self.root, paths, store),
            }
        )

    def write_candidate(self) -> None:
        for path, expected in self.expected_files.items():
            source = self.root / path
            if expected.after is None:
                source.unlink(missing_ok=True)
            else:
                source.write_bytes(expected.after)

    def change_bytes(self) -> None:
        """Change one byte without changing HEAD or the set of changed paths."""
        previous = self.expected_files[self.edited_path]
        current = b"Approved Label\n"
        self.expected_files[self.edited_path] = ExpectedFile(previous.before, current)
        (self.root / self.edited_path).write_bytes(current)

    @contextmanager
    def git_read_only(self) -> Iterator[None]:
        """Restrict Git subprocesses to read commands through a POSIX PATH shim."""
        if os.name != "posix":
            raise NotImplementedError("The fixture Git PATH shim requires POSIX")
        git = shutil.which("git")
        if git is None:
            raise FileNotFoundError("git")
        with tempfile.TemporaryDirectory(prefix="factory-read-only-git-") as temporary:
            shim = Path(temporary) / "git"
            argv = shlex.join([sys.executable, "-c", _READ_ONLY_GIT, git])
            shim.write_text(f'#!/bin/sh\nexec {argv} "$@"\n', encoding="utf-8")
            shim.chmod(0o700)
            path = temporary + os.pathsep + os.environ.get("PATH", "")
            with patch.dict(os.environ, PATH=path, GIT_OPTIONAL_LOCKS="0"):
                yield


_READ_ONLY_GIT = """\
import os
import sys

git, *args = sys.argv[1:]
read_only_config = {
    "core.quotePath=true",
    "core.hooksPath=/dev/null",
    "core.fsmonitor=false",
    "core.filemode=true",
    "core.splitIndex=false",
}
command = args
while command:
    if command[0] in {"--no-replace-objects", "--no-optional-locks", "--literal-pathspecs", "--no-pager"}:
        command = command[1:]
    elif command[0] == "-C" or (
        command[0] == "-c" and len(command) > 1 and command[1] in read_only_config
    ):
        command = command[2:]
    else:
        break
if (
    command
    and command[0] in {
        "archive", "cat-file", "diff", "diff-tree", "ls-files", "ls-tree",
        "merge-base", "rev-parse", "show", "status",
    }
    or command == ["branch", "--show-current"]
    or command == ["worktree", "list", "--porcelain", "-z"]
    or command == ["--version"]
    or command == ["init", "--quiet", "--template="]
       and os.path.basename(os.getcwd()) == "repo"
       and os.path.basename(os.path.dirname(os.getcwd())).startswith("factory-ocr-rule-")
):
    os.execv(git, [git, *args])
sys.exit("fixture forbids Git command: " + repr(command))
"""


class ReviewCommandProbe:
    """Read the observed stdout of actually launched sandboxed Review commands."""

    _prefix = "FIXTURE_REVIEW_COMMAND "

    def __init__(self, root: Path) -> None:
        self.logs = root / ".factory/memory/review-logs"

    def argv(self, stage: str, *, code: str = "") -> list[str]:
        return [sys.executable, "-B", "-c", f"print({(self._prefix + stage)!r})\n{code}"]

    def runs(self) -> list[str]:
        return [
            line.removeprefix(self._prefix)
            for log in sorted(self.logs.rglob("stdout.log"))
            for line in log.read_text(encoding="utf-8").splitlines()
            if line.startswith(self._prefix)
        ]


class RecordedCheck:
    """Run real fixture commands with observations shared by fresh processes."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory.resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.log = self.directory / "executions.jsonl"

    def argv(self, stage: str) -> list[str]:
        return [
            sys.executable,
            "-B",
            "-c",
            _RECORDED_CHECK,
            str(self.log),
            stage,
            str(self._failure(stage)),
        ]

    def runs(self) -> list[str]:
        if not self.log.exists():
            return []
        return [str(json.loads(line)) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def fail_next(self, stage: str) -> None:
        self._failure(stage).touch()

    def _failure(self, stage: str) -> Path:
        digest = hashlib.sha256(stage.encode("utf-8")).hexdigest()
        return self.directory / f"fail-{digest}"


_RECORDED_CHECK = """\
import json
import sys
from pathlib import Path

log, stage, failure = sys.argv[1:]
with Path(log).open("ab", buffering=0) as stream:
    stream.write((json.dumps(stage) + "\\n").encode("utf-8"))
try:
    Path(failure).unlink()
except FileNotFoundError:
    print(f"fixture check passed: {stage}")
else:
    print(f"fixture check failed: {stage}", file=sys.stderr)
    sys.exit(1)
"""
