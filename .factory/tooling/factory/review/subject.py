"""Capture a review subject and check the accepted checkout at each transition."""

import subprocess
import tarfile
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Any

from factory import file_reader
from factory.git_environment import checkout_environment
from factory.graphs.definition import load
from factory.isolated_runs.binding import overlay_path, uses_factory_overlay
from factory.project.profile_io import filter_review_snapshot, parse_yaml
from factory.project.profile_rules import relative
from factory.project.project import review_snapshot
from factory.review import local_snapshot, revision_selection, rule_package, selection
from factory.review.command_plan import command_inputs
from factory.review.path_policy import PathPolicy, load_policy
from factory.review.protocol.artifact_io import Document, load_object
from factory.review.protocol.contracts import validate_manifest
from factory.review.protocol.diff import load_diff_context
from factory.review.protocol.plan import prepare
from factory.review.protocol.shapes import LocalSnapshot
from factory.review.review_policy import configured_project, factory_reader, project_reader
from factory.runtime.contracts import ReviewGrouping
from factory.runtime.workflow_core import require

_PYTHON_PROJECT_ENTRY = """\
import runpy
import sys

script, project_directory, *arguments = sys.argv[1:]
sys.path.insert(0, project_directory)
sys.argv = [script, *arguments]
runpy.run_path(script, run_name="__main__")
"""


def hashes(paths: Iterable[str]) -> dict[str, str | None]:
    return {
        p: sha256(file_reader.read_bytes(Path(p))).hexdigest() if Path(p).is_file() else None
        for p in sorted(set(paths))
    }


def accepted_graph(factory_root: Path) -> dict[str, str]:
    return load(factory_root / "graphs", "code-review")


def feature_policy_path(revision: str, supplied: str) -> str | None:
    configuration = subprocess.run(
        ["git", "show", revision + ":./.factory/factory.yaml"],
        check=False,
        env=checkout_environment(),
        capture_output=True,
    )
    if configuration.returncode == 0:
        settings = parse_yaml(configuration.stdout)
        require(isinstance(settings, dict), "Invalid accepted factory configuration")
        return (PurePosixPath(".factory") / relative(settings.get("project"))).as_posix()
    return next(
        (
            path
            for path in dict.fromkeys((".factory/project/project.yaml", supplied))
            if subprocess.run(
                ["git", "cat-file", "-e", f"{revision}:./{path}"],
                check=False,
                env=checkout_environment(),
                capture_output=True,
            ).returncode
            == 0
        ),
        None,
    )


def accepted_revision(manifest: dict[str, Any], factory_root: Path) -> str | None:
    root = Path.cwd().resolve()
    pinned = manifest["project_policy"]
    profile = Path(pinned["profile_root"]) / pinned["manifest"]

    def capture_policy(at: str, path: str) -> Any:
        if "selection" not in manifest:
            return review_snapshot(root, at, path)
        access = load_policy(factory_reader(root, factory_root, at), project_reader(root, at), path)
        blocked = set(selection.paths(manifest["selection"], role="excluded"))
        return review_snapshot(
            root,
            at,
            path,
            permits=lambda name: name not in blocked and access.classify(name).role != "excluded",
        )

    if manifest["mode"] in {"branch", "pr", "local"}:
        revision = str(manifest["base_sha"])
        policy = capture_policy(revision, profile.as_posix())
        require(
            policy == manifest["project_policy"], "Review policy differs from accepted Git revision"
        )
    else:
        head = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            check=False,
            env=checkout_environment(),
            capture_output=True,
            text=True,
        )
        if head.returncode:
            return None
        revision = head.stdout.strip()
        require(revision == manifest["head_sha"], "Feature review requires the current Git head")
        if feature_profile := feature_policy_path(revision, profile.as_posix()):
            require(
                capture_policy(revision, feature_profile) == pinned,
                "Feature review policy differs from accepted Git revision",
            )
    if factory_root.resolve().is_relative_to(root):
        protected = (
            ".factory/tooling/",
            ".factory/contracts/",
            ".factory/roles/",
            ".factory/gates/",
            ".factory/skills/factory-code-review/",
            ".factory/adapters/",
            ".factory/graphs/",
        )
        changed = (
            subprocess.check_output(
                ["git", "diff", "--relative", "--name-only", "-z", revision, "--", ".factory/"],
                env=checkout_environment(),
            )
            .decode()
            .split("\0")
        )
        tracked = set(
            subprocess.check_output(
                ["git", "ls-files", "-z", "--", ".factory"], env=checkout_environment()
            )
            .decode()
            .split("\0")
        )
        untracked_scope = set(manifest["scope_files"]) - tracked
        require(
            not any(
                p.startswith(protected) or p == ".factory/factory.yaml"
                for p in [*changed, *untracked_scope]
            ),
            "Run review with an independent accepted factory installation for changed review tooling",
        )
    return revision


@contextmanager
def command_arguments(revision: str | None, argv: list[str], cwd: str) -> Iterator[list[str]]:
    """Run project-local check programs from the accepted tree, with candidate data as cwd."""
    root = Path.cwd().resolve()
    if revision is None:
        yield argv
        return
    directory = (root / cwd).resolve()
    executable = Path(argv[0])
    scripts = [0] if executable.is_absolute() or "/" in argv[0] else []
    if (
        executable.name.startswith(("python", "ruby", "node", "perl", "bash", "zsh"))
        or executable.name == "sh"
    ):
        arguments = iter(enumerate(argv[1:], start=1))
        for index, argument in arguments:
            if argument in {"-c", "-e", "-m", "--eval", "--print"}:
                break
            if argument in {"-W", "-X", "--require", "-r"}:
                next(arguments, None)
            elif not argument.startswith("-"):
                scripts.append(index)
                break
    paths = {}
    overlay = uses_factory_overlay(root)
    for index in scripts:
        file = (directory / argv[index]).absolute()
        require(
            ".." not in file.parts or file.resolve().is_relative_to(root),
            "Check program escapes the reviewed workspace",
        )
        if file.is_relative_to(root):
            relative_path = file.relative_to(root)
            if not overlay or not overlay_path(relative_path.as_posix()):
                paths[index] = relative_path
    if not paths:
        yield argv
        return
    prefix = (
        subprocess.check_output(
            ["git", "rev-parse", "--show-prefix"], text=True, env=checkout_environment()
        )
        .strip()
        .rstrip("/")
    )
    tree = revision + ":" + prefix if prefix else revision
    with tempfile.TemporaryDirectory(prefix="factory-accepted-review-") as temporary:
        directory = Path(temporary).resolve()
        archive = directory / "tools.tar"
        subprocess.run(
            ["git", "archive", "--format=tar", "--output", str(archive), tree],
            check=True,
            env=checkout_environment(),
            capture_output=True,
        )
        installed = directory / "accepted"
        installed.mkdir()
        with tarfile.open(archive) as bundle:
            bundle.extractall(installed, filter="data")
        effective = list(argv)
        for index, path in paths.items():
            program = (installed / path).resolve()
            require(
                program.is_relative_to(installed) and program.is_file(),
                f"Missing accepted check tool: {path}",
            )
            effective[index] = str(program)
        project_script = next(
            (index for index, path in paths.items() if index and path.parts[0] != ".factory"), None
        )
        if executable.name.startswith("python") and project_script is not None:
            yield [
                *effective[:project_script],
                "-c",
                _PYTHON_PROJECT_ENTRY,
                effective[project_script],
                str((root / paths[project_script]).parent),
                *effective[project_script + 1 :],
            ]
        else:
            yield effective


def capture(
    request: Document,
    factory_root: Path,
    *,
    candidate: LocalSnapshot | None = None,
    grouping: ReviewGrouping | None = None,
) -> dict[str, Any]:
    from factory.runtime.workflow_config import (
        default_profile,
        factory_without_grouping,
        review_grouping,
    )

    raw = load_object(request)
    checkout = str(Path.cwd().resolve())
    require(
        raw.get("candidate_checkout", checkout) == checkout, "Open the captured candidate checkout"
    )
    raw = {**raw, "candidate_checkout": checkout}
    comparison_base = None
    feature_identity = None
    if raw.get("mode") == "local":
        raw = local_request(raw, candidate, factory_root)
    elif raw.get("mode") in {"pr", "branch"}:
        raw, comparison_base = revision_selection.comparison(raw, Path(checkout), factory_root)
    elif raw.get("mode") == "feature":
        raw, feature_identity = revision_selection.feature(raw, Path(checkout), factory_root)
    manifest = prepare(raw, default_profile(factory_root / "factory.yaml", "reviewer"))
    errors = validate_manifest(manifest)
    _, diff_errors = load_diff_context(manifest)
    if errors or diff_errors:
        raise ValueError("; ".join(errors + diff_errors))
    if manifest["mode"] in {"pr", "branch"}:
        head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True, env=checkout_environment()
        ).strip()
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            text=True,
            env=checkout_environment(),
        )
        if head != manifest["head_sha"] or dirty:
            raise ValueError(
                "review needs clean checkout at pinned head; preserve user work and use a separate checkout"
            )
    pinned_sources = {}
    for path, value in manifest["source_evidence"].items():
        blob = local_snapshot.current_blob(Path(checkout), path)
        if blob is None or blob.content != value["content"].encode("utf-8"):
            raise ValueError("Source evidence does not match the pinned file object")
        pinned_sources[path] = blob.identity()
    revision = accepted_revision(manifest, factory_root)
    paths: list[str] = []
    if manifest["mode"] != "local" and "selection" not in manifest:
        paths.extend(manifest["scope_files"])
    for c in manifest["checks"]:
        for p in command_inputs(manifest, c["id"]):
            if not Path(p).is_file():
                raise ValueError(f"missing check input: {p}")
            paths.append(p)
    for c in manifest["followup_checks"]:
        paths.extend(c["execution"].get("inputs", []))
    paths += [
        str(p.resolve())
        for directory, pattern in [
            ("contracts/common", "*.md"),
            ("skills/factory-code-review/references", "*.md"),
        ]
        for p in (factory_root / directory).glob(pattern)
    ]
    paths += [
        str((factory_root / p).resolve())
        for p in [
            "factory.yaml",
            "roles/reviewer.md",
            "contracts/reviewer.md",
            "gates/roles/reviewer.md",
            "gates/common/verification-rules.md",
            "tooling/factory/context/context.py",
            "tooling/factory/checks/command.py",
            "tooling/factory/runtime/commands/process.py",
            "skills/factory-code-review/SKILL.md",
        ]
    ]
    paths += [str(p.resolve()) for p in (factory_root / "tooling/factory").rglob("*.py")]
    paths.extend(
        str(factory_root / path)
        for path in ("tooling/bootstrap.py", "tooling/bin/cli", "tooling/bin/cli.cmd")
    )
    paths.append(str(Path(__file__).resolve()))
    if manifest.get("diff_file"):
        paths.append(manifest["diff_file"])
    captured: dict[str, Any] = {
        "manifest": manifest,
        "files": hashes(paths),
        "workspace": str(Path.cwd().resolve()),
        "tool_revision": revision,
        "source_evidence_identity": pinned_sources,
        **({"comparison_base": comparison_base} if comparison_base else {}),
        **({"feature_identity": feature_identity} if feature_identity else {}),
    }
    if "selection" in manifest:
        profile = manifest["project_policy"]
        path = (PurePosixPath(profile["profile_root"]) / profile["manifest"]).as_posix()
        if revision is not None or manifest["mode"] == "feature":
            captured["factory_config"] = str(factory_root / "factory.yaml")
            captured["factory_without_grouping"] = factory_without_grouping(
                factory_root / "factory.yaml"
            )
            captured["review_grouping"] = grouping or review_grouping(factory_root / "factory.yaml")
            captured["rules_policy"] = rule_package.accepted(
                Path(checkout),
                factory_root,
                revision,
                path,
                has_scope=bool(manifest["scope_files"]),
                grouping=captured["review_grouping"],
            )
    if manifest["mode"] == "local":
        fresh(captured)
    return captured


def capture_local(
    root: Path,
    factory_root: Path,
    *,
    base: str | None,
    scope: list[str] | None,
    profile: str | None,
) -> tuple[LocalSnapshot, str]:
    head, revision = local_snapshot.accepted_base(root, base)
    factory = factory_reader(root, factory_root, revision)
    active_profile = profile or configured_project(factory)
    access = load_policy(factory, project_reader(root, revision), active_profile)
    return local_snapshot.capture_filtered(
        root, head=head, base=revision, scope=scope, policy=access
    ), active_profile


def local_request(
    raw: dict[str, Any],
    candidate: LocalSnapshot | None,
    factory_root: Path,
) -> dict[str, Any]:
    base, scope = raw.get("base_sha"), raw.get("scope_files")
    require(base is None or isinstance(base, str), "Local review base_sha must be text")
    require(
        scope is None or isinstance(scope, list) and all(isinstance(path, str) for path in scope),
        "Local review scope_files must be a list of paths",
    )
    root = Path.cwd()
    request = dict(raw)
    profile = request.pop("project_profile", None)
    require(
        profile is None or isinstance(profile, str), "Local Review project_profile must be a path"
    )
    local, profile_path = capture_local(root, factory_root, base=base, scope=scope, profile=profile)
    if candidate is not None:
        require(candidate == local, "Implement candidate differs from the local Review snapshot")
    rows = local["selection"]
    access = load_policy(
        factory_reader(root, factory_root, local["base_sha"]),
        project_reader(root, local["base_sha"]),
        profile_path,
    )
    blocked = set(selection.paths(rows, role="excluded"))

    def permits(path: str) -> bool:
        return path not in blocked and access.classify(path).role != "excluded"

    policy = review_snapshot(root, local["base_sha"], profile_path, permits=permits)
    if "project_policy" in raw:
        raw = {**raw, "project_policy": filter_review_snapshot(raw["project_policy"], permits)}
    sources = raw.get("source_evidence", {})
    require(isinstance(sources, dict), "Local Review source evidence must be a map")
    source_evidence = {
        path: item
        for path, item in sources.items()
        if path not in blocked and access.classify(path).role != "excluded"
    }
    for key, value in {
        "head_sha": local["head_sha"],
        "snapshot_id": local["id"],
        "local_snapshot": local,
        "diff_sha256": local["diff_sha256"],
        "diff_file": None,
        "project_policy": policy,
    }.items():
        if key in raw:
            require(raw[key] == value, f"Local review {key} differs from the captured input")
    result = {
        **request,
        "base_sha": local["base_sha"],
        "head_sha": local["head_sha"],
        "scope_files": selection.visible_paths(rows),
        "snapshot_id": local["id"],
        "local_snapshot": local,
        "diff_sha256": local["diff_sha256"],
        "project_policy": policy,
        "selection": rows,
        "source_evidence": {**unchanged_sources(local, access, blocked), **source_evidence},
    }
    if error := local.get("selection_error"):
        result["selection_error"] = error
    return result


def unchanged_sources(
    local: LocalSnapshot,
    policy: PathPolicy,
    blocked: set[str],
) -> dict[str, dict[str, str]]:
    result = {}
    for path, recorded in local["observed"].items():
        if (
            path in local["files"]
            or recorded is None
            or recorded["mode"] == "120000"
            or path in blocked
            or policy.classify(path).role == "excluded"
        ):
            continue
        content = file_reader.read_bytes(Path(path))
        require(
            sha256(content).hexdigest() == recorded["sha256"], "Local source changed during intake"
        )
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if "\0" not in text:
            result[path] = {"content": text, "sha256": recorded["sha256"]}
    return result


def fresh(subject: dict[str, Any]) -> dict[str, Any]:
    from factory.runtime.workflow_config import (
        factory_without_grouping,
        matches_factory_grouping_source,
        validate_review_grouping_source,
    )

    manifest = subject["manifest"]
    if Path.cwd().resolve() != Path(subject["workspace"]):
        raise ValueError("Open the reviewed workspace")
    if manifest["mode"] == "local" and not local_snapshot.matches_checkout(
        manifest["local_snapshot"], Path.cwd()
    ):
        raise ValueError("review local snapshot drift; start a new run")
    if any(
        local_snapshot.working_identity(Path.cwd(), path) != identity
        for path, identity in subject.get("source_evidence_identity", {}).items()
    ):
        raise ValueError("Pinned source evidence changed. Start a new Review.")
    grouping_source = (
        validate_review_grouping_source(subject["factory_without_grouping"])
        if "factory_without_grouping" in subject
        else None
    )
    expected_hashes = subject["files"]
    actual_hashes = hashes(expected_hashes)
    changed = {path for path in expected_hashes if actual_hashes[path] != expected_hashes[path]}
    if changed:
        if (
            changed != {subject.get("factory_config")}
            or grouping_source is None
            or not matches_factory_grouping_source(
                grouping_source, factory_without_grouping(Path(subject["factory_config"]))
            )
        ):
            raise ValueError("review source drift; start a new run")
    if manifest["mode"] in {"pr", "branch"}:
        if subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True, env=checkout_environment()
        ).strip() != manifest["head_sha"] or subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            text=True,
            env=checkout_environment(),
        ):
            raise ValueError("review HEAD or checkout changed; new intake required")
    if expected := subject.get("feature_identity"):
        if any(
            local_snapshot.working_identity(Path.cwd(), path) != identity
            for path, identity in expected.items()
        ):
            raise ValueError("Feature source drift; new intake required")
    errors = validate_manifest(manifest)
    if errors:
        raise ValueError("; ".join(errors))
    return dict(manifest)
