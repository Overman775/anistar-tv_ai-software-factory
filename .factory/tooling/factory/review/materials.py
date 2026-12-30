"""Read only authorized paths from the pinned candidate and project policy."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from factory.paths import FACTORY_ROOT
from factory.processes.records import ProcessRun
from factory.project.profile_io import review_materials
from factory.review import local_snapshot, rule_package
from factory.review.protocol.contracts import valid_scope_path
from factory.review.review_policy import git

Side = Literal["old", "new"]


class CandidateMaterial:
    def __init__(self, run: ProcessRun, root: Path) -> None:
        self.root = root
        self.manifest = run.subject["manifest"]
        self.local = self.manifest.get("local_snapshot")
        self.feature = run.subject.get("feature_identity", {})
        self.explicit = run.subject.get("source_evidence_identity", {})
        self.git_policy = run.subject.get("tool_revision") is not None
        self.policy = rule_package.access_of(run.subject["rules_policy"])
        self.before = run.subject.get("comparison_base") or self.manifest["base_sha"]
        self.after = self.manifest["head_sha"]
        self.operations = self.manifest["selection"]
        self.blocked = {
            path
            for row in self.operations
            if row["role"] == "excluded"
            for path in (row["old"], row["new"])
            if path
        }

    def permits(self, path: str, side: Side) -> bool:
        if not valid_scope_path(path) or path == "." or path in self.blocked:
            return False
        if self.policy.classify(path).role == "excluded" and not any(
            row["role"] != "excluded" and row[side] == path for row in self.operations
        ):
            return False
        return True

    def blob(self, path: str, side: Side) -> local_snapshot.Blob:
        if not self.permits(path, side):
            raise ValueError(f"Path outside permitted Review material: {path}")
        revision = self.before if side == "old" else self.after
        if side == "old" and self.local and (start := self.local.get("improvement_start")):
            if path in start["files"]:
                return local_snapshot.saved_blob(self.root, start, path)
        if side == "new" and path in self.explicit:
            pinned = local_snapshot.current_blob(self.root, path)
            if pinned is None or pinned.identity() != self.explicit[path]:
                raise ValueError(f"Pinned source evidence unavailable: {path}")
            return pinned
        if side == "new" and (self.local or self.feature):
            identities = self.local["observed"] if self.local else self.feature
            if path in identities:
                current = local_snapshot.current_blob(self.root, path)
                if current is None or current.identity() != identities[path]:
                    raise ValueError(f"Pinned candidate bytes unavailable: {path}")
                return current
            in_commit = local_snapshot.git_blob(self.root, self.after, path)
            if local_snapshot.working_identity(self.root, path) != in_commit.identity():
                raise ValueError(f"Unchanged candidate source cannot be verified: {path}")
            return in_commit
        if not isinstance(revision, str):
            raise ValueError(f"No pinned {side} revision for {path}")
        return local_snapshot.git_blob(self.root, revision, path)

    def text(self, path: str, side: Side) -> str:
        blob = self.blob(path, side)
        if b"\0" in blob.content:
            return "\0"
        try:
            return blob.content.decode("utf-8")
        except UnicodeDecodeError:
            return "\0"

    def worker_rules(
        self, role: str | None = "reviewer", *, audience: str = "worker"
    ) -> list[dict[str, Any]]:
        policy = self.manifest["project_policy"]
        if "AGENTS.md" not in policy["documents"] and "AGENTS.md" not in policy.get(
            "withheld_materials", []
        ):
            return []
        entries = review_materials(
            policy,
            FACTORY_ROOT,
            self.root,
            role=role,
            stage="review",
            scope=self.manifest["scope_files"],
            audience=audience,
            available_only=not self.git_policy,
        )
        result = []
        for entry in entries:
            full = Path(entry["path"])
            if full.is_relative_to(self.root):
                path = full.relative_to(self.root).as_posix()
                if self.permits(path, "new"):
                    result.append({**entry, "source": path})
        return result

    def targets(self, side: Side) -> list[str]:
        revision = self.before if side == "old" else self.after
        if not isinstance(revision, str):
            raise ValueError(f"No pinned {side} revision")
        paths = set(
            git(self.root, "ls-tree", "-r", "-z", "--name-only", revision, "--", ".")
            .decode()
            .rstrip("\0")
            .split("\0")
        ) - {""}
        if self.local and (start := self.local.get("improvement_start")):
            paths.difference_update(start["files"])
            paths.update(path for path, original in start["files"].items() if original is not None)
        for row in self.operations:
            if path := row[side]:
                paths.add(path)
            if opposite := row["new" if side == "old" else "old"]:
                if row[side] != opposite:
                    paths.discard(opposite)
        return sorted(path for path in paths if self.permits(path, side))
