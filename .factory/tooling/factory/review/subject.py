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
from factory.graphs.definition import load
from factory.project.profile_io import parse_yaml
from factory.project.profile_rules import relative
from factory.project.project import review_snapshot
from factory.review import local_snapshot
from factory.review.command_plan import command_inputs
from factory.review.protocol.artifact_io import Document, load_object
from factory.review.protocol.contracts import validate_manifest
from factory.review.protocol.diff import load_diff_context
from factory.review.protocol.plan import prepare
from factory.review.protocol.shapes import LocalSnapshot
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
                ["git", "cat-file", "-e", f"{revision}:./{path}"], check=False, capture_output=True
            ).returncode
            == 0
        ),
        None,
    )


def accepted_revision(manifest: dict[str, Any], factory_root: Path) -> str | None:
    root = Path.cwd().resolve()
    pinned = manifest["project_policy"]
    profile = Path(pinned["profile_root"]) / pinned["manifest"]
    if manifest["mode"] in {"branch", "pr", "local"}:
        revision = str(manifest["base_sha"])
        policy = review_snapshot(root, revision, profile.as_posix())
        require(
            policy == manifest["project_policy"], "Review policy differs from accepted Git revision"
        )
    else:
        head = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"], check=False, capture_output=True, text=True
        )
        if head.returncode:
            return None
        revision = head.stdout.strip()
        require(revision == manifest["head_sha"], "Feature review requires the current Git head")
        if feature_profile := feature_policy_path(revision, profile.as_posix()):
            require(
                review_snapshot(root, revision, feature_profile) == pinned,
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
                ["git", "diff", "--relative", "--name-only", "-z", revision, "--", ".factory/"]
            )
            .decode()
            .split("\0")
        )
        tracked = set(
            subprocess.check_output(["git", "ls-files", "-z", "--", ".factory"])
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
    for index in scripts:
        file = (directory / argv[index]).absolute()
        require(
            ".." not in file.parts or file.resolve().is_relative_to(root),
            "Check program escapes the reviewed workspace",
        )
        if file.is_relative_to(root):
            paths[index] = file.relative_to(root)
    if not paths:
        yield argv
        return
    prefix = (
        subprocess.check_output(["git", "rev-parse", "--show-prefix"], text=True)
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
    request: Document, factory_root: Path, *, candidate: LocalSnapshot | None = None
) -> dict[str, Any]:
    from factory.runtime.workflow_config import default_profile

    raw = load_object(request)
    checkout = str(Path.cwd().resolve())
    require(
        raw.get("candidate_checkout", checkout) == checkout, "Open the captured candidate checkout"
    )
    raw = {**raw, "candidate_checkout": checkout}
    if raw.get("mode") == "local":
        raw = local_request(raw, candidate)
    manifest = prepare(raw, default_profile(factory_root / "factory.yaml", "reviewer"))
    errors = validate_manifest(manifest)
    _, diff_errors = load_diff_context(manifest)
    if errors or diff_errors:
        raise ValueError("; ".join(errors + diff_errors))
    if manifest["mode"] in {"pr", "branch"}:
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=no"], text=True
        )
        if head != manifest["head_sha"] or dirty:
            raise ValueError(
                "review needs clean checkout at pinned head; preserve user work and use a separate checkout"
            )
    if manifest["mode"] in {"pr", "branch"}:
        actual = subprocess.check_output(
            [
                "git",
                "diff",
                "--no-ext-diff",
                "--no-color",
                manifest["base_sha"] + "..." + manifest["head_sha"],
            ]
        )
        if actual != file_reader.read_bytes(Path(manifest["diff_file"])):
            raise ValueError(
                "diff differs from reviewed Git comparison; capture canonical git diff"
            )
    for p, value in manifest["source_evidence"].items():
        if (
            not Path(p).is_file()
            or file_reader.read_text(Path(p), encoding="utf-8") != value["content"]
        ):
            raise ValueError("source evidence does not match reviewed checkout")
    revision = accepted_revision(manifest, factory_root)
    paths = list(manifest["source_evidence"])
    if manifest["mode"] != "local":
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
    captured = {
        "manifest": manifest,
        "files": hashes(paths),
        "workspace": str(Path.cwd().resolve()),
        "tool_revision": revision,
    }
    if manifest["mode"] == "local":
        fresh(captured)
    return captured


def local_request(raw: dict[str, Any], candidate: LocalSnapshot | None) -> dict[str, Any]:
    base, scope = raw.get("base_sha"), raw.get("scope_files")
    require(base is None or isinstance(base, str), "Local review base_sha must be text")
    require(
        scope is None or isinstance(scope, list) and all(isinstance(path, str) for path in scope),
        "Local review scope_files must be a list of paths",
    )
    root = Path.cwd()
    local = local_snapshot.capture(root, base=base, scope=scope)
    if candidate is not None:
        require(candidate == local, "Implement candidate differs from the local Review snapshot")
    request = dict(raw)
    profile = request.pop("project_profile", ".factory/project/project.yaml")
    require(isinstance(profile, str), "Local Review project_profile must be a path")
    policy = review_snapshot(root, local["base_sha"], profile)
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
    return {
        **request,
        "base_sha": local["base_sha"],
        "head_sha": local["head_sha"],
        "scope_files": sorted(local["files"]),
        "snapshot_id": local["id"],
        "local_snapshot": local,
        "diff_sha256": local["diff_sha256"],
        "project_policy": policy,
        "source_evidence": {**unchanged_sources(local), **raw.get("source_evidence", {})},
    }


def unchanged_sources(local: LocalSnapshot) -> dict[str, dict[str, str]]:
    result = {}
    for path, recorded in local["observed"].items():
        if path in local["files"] or recorded is None or recorded["mode"] == "120000":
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
    manifest = subject["manifest"]
    if Path.cwd().resolve() != Path(subject["workspace"]):
        raise ValueError("Open the reviewed workspace")
    if manifest["mode"] == "local" and not local_snapshot.matches_checkout(
        manifest["local_snapshot"], Path.cwd()
    ):
        raise ValueError("review local snapshot drift; start a new run")
    if hashes(subject["files"]) != subject["files"]:
        raise ValueError("review source drift; start a new run")
    if manifest["mode"] in {"pr", "branch"}:
        if subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() != manifest[
            "head_sha"
        ] or subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=no"], text=True
        ):
            raise ValueError("review HEAD or checkout changed; new intake required")
    errors = validate_manifest(manifest)
    if errors:
        raise ValueError("; ".join(errors))
    return dict(manifest)
