"""Capture a review subject and check the accepted checkout at each transition."""

import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from factory import file_reader
from factory.checks import factory_check
from factory.git_environment import checkout_environment
from factory.graphs.definition import closure, load
from factory.isolated_runs.binding import overlay_path
from factory.paths import DOCKER_REVIEW_TOOLS, TOOLS
from factory.project.profile_io import (
    detached_config_project,
    filter_review_snapshot,
    parse_yaml,
    selected_config_project,
)
from factory.project.profile_rules import relative
from factory.project.project import review_snapshot
from factory.review import local_snapshot, revision_selection, rule_package, selection
from factory.review.check_receipt_contract import PreparedProvenance
from factory.review.command_plan import command_inputs
from factory.review.path_policy import PathPolicy, load_policy
from factory.review.protocol.artifact_io import Document, load_object
from factory.review.protocol.contracts import validate_manifest
from factory.review.protocol.diff import load_diff_context
from factory.review.protocol.plan import prepare
from factory.review.protocol.shapes import ImprovementStart, LocalSnapshot
from factory.review.review_policy import (
    configured_project,
    factory_reader,
    installed_profile,
    method_pin,
    method_root,
    project_reader,
    verified_overlay,
)
from factory.runtime.commands.boundary import capture_project_command, make_for_project
from factory.runtime.contracts import ReviewGrouping
from factory.runtime.workflow_core import require
from factory.runtime.workspace import ManagedWorktreeCommit

_PYTHON_PROJECT_ENTRY = """\
import runpy
import sys

script, project_directory, *arguments = sys.argv[1:]
sys.path.insert(0, project_directory)
sys.argv = [script, *arguments]
runpy.run_path(script, run_name="__main__")
"""

_SUBJECT_UNITTEST_ENTRY = """\
import json
import sys
import unittest

tools, selection_mode, *arguments = sys.argv[1:]
sys.path.insert(0, tools)
sys.argv = ['unittest', *arguments]
seen = []
original = unittest.TestResult.startTest
def started(self, test):
    seen.append(test.id())
    original(self, test)
unittest.TestResult.startTest = started
result = unittest.main(module=None, exit=False).result
skipped_ids = {test.id() for test, _ in result.skipped if test.id() in seen}
skipped = len(skipped_ids)
print('FACTORY_TEST_SELECTION ' + json.dumps({
    'mode': selection_mode, 'selected': result.testsRun,
    'completed': result.testsRun - skipped, 'skipped': skipped,
    'tests': sorted(name for name in seen if name not in skipped_ids),
}), flush=True)
print('FACTORY_SUBJECT_MODULE ' + json.dumps({
    name: getattr(module, '__file__', None)
    for name, module in sys.modules.items() if name == 'factory'
}), flush=True)
sys.exit(not result.wasSuccessful())
"""


def prepared_python(
    environment: Path, *, development: bool = False, runner_tools: Path = TOOLS
) -> Path:
    interpreter = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    marker = environment / ".factory-ready.json"
    require(
        interpreter.is_file() and os.access(interpreter, os.X_OK) and marker.is_file(),
        "Factory Python is not prepared or executable",
    )
    identity = json.loads(file_reader.read_text(marker, encoding="utf-8"))
    require(isinstance(identity, dict), "Invalid factory environment identity")
    require(
        identity.get("environment") == str(environment)
        and identity.get("python") == list(sys.version_info[:3])
        and identity.get("requirements")
        == sha256(file_reader.read_bytes(runner_tools / "requirements.txt")).hexdigest(),
        "Factory Python environment is stale or does not match the accepted runner",
    )
    if development:
        require(
            identity.get("development") is True
            and identity.get("dev_requirements")
            == sha256(file_reader.read_bytes(runner_tools / "requirements-dev.txt")).hexdigest(),
            "Factory Python development environment is not prepared",
        )
        ruff = environment / ("Scripts/ruff.exe" if os.name == "nt" else "bin/ruff")
        require(
            ruff.is_file() and os.access(ruff, os.X_OK),
            "Factory development environment is missing the ruff executable",
        )
        ruff_probe = capture_project_command(
            [str(ruff), "--version"],
            environment,
            project_root=Path.cwd().resolve(),
            timeout=30,
        )
        require(ruff_probe.returncode == 0, "Factory development ruff executable is not usable")
    modules = ["yaml", "pydantic"]
    if development:
        modules += ["ruff", "mypy.api", "importlinter.cli", "yamllint", "coverage", "pytest"]
    probe = capture_project_command(
        [
            str(interpreter),
            "-E",
            "-s",
            "-B",
            "-P",
            "-c",
            "import importlib,sys; [importlib.import_module(name) for name in sys.argv[1:]]",
            *modules,
        ],
        environment,
        project_root=Path.cwd().resolve(),
        timeout=30,
    )
    require(
        probe.returncode == 0,
        "Factory Python is missing required dependencies: " + probe.stderr.strip(),
    )
    return interpreter


def _record_provenance(
    metadata: PreparedProvenance | None,
    *,
    interpreter: Path,
    factory: Path,
    runner_tools: Path,
    revision: str | None,
) -> None:
    if metadata is None:
        return
    from factory.source_digest import source_digest

    metadata.update(
        {
            "kind": "unittest",
            "runner_revision": revision or "unversioned",
            "runtime": str(interpreter.resolve()),
            "runtime_sha256": sha256(file_reader.read_bytes(interpreter)).hexdigest(),
            "environment_sha256": sha256(
                file_reader.read_bytes(interpreter.parent.parent / ".factory-ready.json")
            ).hexdigest(),
            "subject": str(factory.resolve()),
            "subject_sha256": source_digest(factory),
            "runner_sha256": sha256(_SUBJECT_UNITTEST_ENTRY.encode()).hexdigest(),
            "requirements_sha256": sha256(
                file_reader.read_bytes(runner_tools / "requirements.txt")
            ).hexdigest(),
        }
    )


def _subject_unittest_index(argv: list[str]) -> int | None:
    if not argv or Path(argv[0]) != Path(".factory/.venv/bin/python"):
        return None
    index = 1
    while index < len(argv) and argv[index] in {"-E", "-s", "-B"}:
        index += 1
    return index if argv[index : index + 2] == ["-m", "unittest"] else None


def subject_unittest(
    argv: list[str],
    cwd: str,
    subject_root: Path,
    runtime_root: Path,
    *,
    runner_tools: Path = TOOLS,
    metadata: PreparedProvenance | None = None,
    revision: str | None = None,
    selection_mode: Literal["full", "filtered"] = "full",
) -> list[str] | None:
    """Bind the declared factory Python and unittest imports to separate roots."""
    index = _subject_unittest_index(argv)
    if index is None:
        return None
    require(
        file_reader.read_bytes(subject_root / cwd / ".factory/tooling/requirements.txt")
        == file_reader.read_bytes(runner_tools / "requirements.txt"),
        "Subject dependencies differ from the prepared accepted environment",
    )
    interpreter = prepared_python(runtime_root / ".factory/.venv", runner_tools=runner_tools)
    tools = subject_root / cwd / ".factory/tooling"
    require((tools / "factory/__init__.py").is_file(), f"Missing subject package: {tools}")
    _record_provenance(
        metadata,
        interpreter=interpreter,
        factory=tools.parent,
        runner_tools=runner_tools,
        revision=revision,
    )
    return [
        str(interpreter),
        *argv[1:index],
        "-P",
        "-c",
        _SUBJECT_UNITTEST_ENTRY,
        str(tools.resolve()),
        selection_mode,
        *argv[index + 2 :],
    ]


def _detached_review_tool_root() -> Path:
    root = Path(DOCKER_REVIEW_TOOLS)
    info = root.lstat()
    require(
        root.resolve() == root
        and stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid() == 0
        and info.st_gid != 0
        and stat.S_IMODE(info.st_mode) == 0o710,
        "Docker Review tool staging differs from the bound mount",
    )
    return root


@contextmanager
def accepted_checkout(
    root: Path, revision: str, *, approved_tools: tuple[Path, ...] = ()
) -> Iterator[Path]:
    """Export one accepted revision without executing files from the worktree."""
    prefix = (
        subprocess.check_output(
            ["git", "rev-parse", "--show-prefix"],
            cwd=root,
            text=True,
            env=checkout_environment(),
        )
        .strip()
        .rstrip("/")
    )
    tree = revision + ":" + prefix if prefix else revision
    detached_tools = bool(approved_tools) and detached_config_project(root) is not None
    staging = _detached_review_tool_root() if detached_tools else None
    with tempfile.TemporaryDirectory(prefix="factory-accepted-review-", dir=staging) as temporary:
        directory = Path(temporary).resolve()
        archive = directory / "tools.tar"
        subprocess.run(
            [
                "git",
                "--no-replace-objects",
                "--literal-pathspecs",
                "archive",
                "--format=tar",
                "--output",
                str(archive),
                tree,
                *(("--", *(tool.as_posix() for tool in approved_tools)) if detached_tools else ()),
            ],
            cwd=root,
            check=True,
            env=checkout_environment(),
            capture_output=True,
        )
        installed = directory / "accepted"
        installed.mkdir()
        with tarfile.open(archive) as bundle:
            bundle.extractall(installed, filter="data")
        if staging is not None:
            directories = {directory, installed}
            for path in approved_tools:
                tool = installed / path
                require(
                    tool.resolve() == tool and stat.S_ISREG(tool.lstat().st_mode),
                    "Approved Docker Review tool must be an accepted regular file",
                )
                directories.update(
                    parent for parent in tool.parents if parent.is_relative_to(installed)
                )
            archive.unlink()
            group = staging.stat().st_gid
            for parent in directories:
                os.chown(parent, -1, group)
                parent.chmod(0o750)
        yield installed


@contextmanager
def factory_check_arguments(
    root: Path,
    cwd: str,
    revision: str,
    report: Path,
    metadata: PreparedProvenance,
    *,
    baseline_runtime: Path | None = None,
) -> Iterator[list[str]]:
    """Use accepted Make and dev sources with the explicit candidate checkout."""
    candidate = (root / cwd).resolve()
    runtime = (baseline_runtime / cwd).resolve() if baseline_runtime else candidate
    make = make_for_project(root, candidate, factory_check.make_environment())

    def capture(argv: list[str], directory: Path) -> tuple[int, str]:
        result = capture_project_command(
            argv,
            directory,
            project_root=root,
            env=factory_check.make_environment(),
            timeout=30,
        )
        return result.returncode, result.stdout

    def prepare(accepted: Path) -> list[str]:
        runner = (accepted / cwd).resolve()
        runner_tools = runner / factory_check.FACTORY_DIRECTORY / "tooling"
        interpreter = prepared_python(
            runtime / factory_check.DEVELOPMENT_ENVIRONMENT,
            development=True,
            runner_tools=runner_tools,
        )
        source = factory_check.identify_subject(candidate)
        metadata.update(
            {
                "kind": "factory-check",
                "runner_revision": revision,
                "runtime": str(interpreter.resolve()),
                "runtime_sha256": factory_check.file_sha256(interpreter),
                "environment_sha256": factory_check.file_sha256(
                    interpreter.parent.parent / ".factory-ready.json"
                ),
                "subject": str(candidate / factory_check.FACTORY_DIRECTORY),
                "runner_sha256": factory_check.runner_digest(runner),
                "stages": factory_check.declared_stages(runner, make=make, capture=capture),
                "requirements_sha256": factory_check.file_sha256(runner_tools / "requirements.txt"),
                "dev_requirements_sha256": factory_check.file_sha256(
                    runner_tools / "requirements-dev.txt"
                ),
                "subject_sha256": source["source_sha256"],
                "delivery_entries_sha256": source["delivery_entries_sha256"],
                "makefile_sha256": source["makefile_sha256"],
                "installed_tests_sha256": source["installed_tests_sha256"],
                "integration_tests_sha256": source["integration_tests_sha256"],
                "devtools_sha256": source["devtools_sha256"],
            }
        )
        return factory_check.check_argv(
            runner, candidate, interpreter.parent.parent, report, make=make
        )

    if baseline_runtime:
        yield prepare(root)
    else:
        with accepted_checkout(root, revision) as accepted:
            yield prepare(accepted)


def hashes(paths: Iterable[str]) -> dict[str, str | None]:
    return {
        p: sha256(file_reader.read_bytes(Path(p))).hexdigest() if Path(p).is_file() else None
        for p in sorted(set(paths))
    }


def accepted_graph(factory_root: Path, revision: str | None = None) -> dict[str, str]:
    if revision is None:
        return load(factory_root / "graphs", "code-review")
    read = factory_reader(Path.cwd(), factory_root, revision)

    def graph(name: str) -> str:
        content = read(f"graphs/{name}.yaml")
        require(content is not None, f"Missing accepted Review graph: {name}")
        assert content is not None
        return content.decode("utf-8")

    return closure("code-review", graph)


def feature_policy_path(revision: str, supplied: str) -> str | None:
    if selected_config_project(Path.cwd()) is not None:
        return installed_profile(Path.cwd(), supplied)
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
    installed_profile(root, profile.as_posix())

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
        revision = str(manifest.get("policy_base_sha", manifest["base_sha"]))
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
            require(selected_config_project(root) is None, "Installed Review needs a Git head")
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


def command_launcher(
    root: Path, revision: str | None, directory: Path, argv: list[str]
) -> tuple[str | None, Path | None]:
    """Identify Review launchers without running preparation or re-exporting accepted tools."""
    if _subject_unittest_index(argv) is not None:
        environment = root / ".factory/.venv"
        interpreter = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        return str(interpreter), environment
    argument = argv[0]
    if revision is not None and (Path(argument).is_absolute() or "/" in argument):
        if _pinned_tool_path(root, directory, argument, verified_overlay(root)) is not None:
            # The accepted revision authenticates this path. Its extracted location is temporary.
            return None, None
    return argument, None


def _pinned_tool_path(root: Path, directory: Path, argument: str, overlay: bool) -> Path | None:
    file = (directory / argument).absolute()
    require(
        ".." not in file.parts or file.resolve().is_relative_to(root),
        "Check program escapes the reviewed workspace",
    )
    if file.is_relative_to(root):
        relative_path = file.relative_to(root)
        if not overlay or not overlay_path(relative_path.as_posix()):
            return relative_path
    return None


@contextmanager
def command_arguments(
    revision: str | None,
    argv: list[str],
    cwd: str,
    *,
    metadata: PreparedProvenance | None = None,
    selection_mode: Literal["full", "filtered"] = "full",
) -> Iterator[list[str]]:
    """Run project-local check programs from the accepted tree, with candidate data as cwd."""
    root = Path.cwd().resolve()
    if revision is None:
        targeted = subject_unittest(
            argv,
            cwd,
            root,
            root,
            metadata=metadata,
            revision=revision,
            selection_mode=selection_mode,
        )
        if targeted is not None:
            yield targeted
            return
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
    overlay = verified_overlay(root)
    for index in scripts:
        if path := _pinned_tool_path(root, directory, argv[index], overlay):
            paths[index] = path
    if not paths:
        targeted = subject_unittest(
            argv,
            cwd,
            root,
            root,
            runner_tools=root / cwd / ".factory/tooling",
            metadata=metadata,
            revision=revision,
            selection_mode=selection_mode,
        )
        if targeted is not None:
            yield targeted
            return
        yield argv
        return
    with accepted_checkout(root, revision, approved_tools=tuple(paths.values())) as installed:
        targeted = subject_unittest(
            argv,
            cwd,
            root,
            root,
            runner_tools=installed / cwd / ".factory/tooling",
            metadata=metadata,
            revision=revision,
            selection_mode=selection_mode,
        )
        if targeted is not None:
            yield targeted
            return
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


def _bound_policy_base(root: Path, raw: dict[str, Any]) -> str | None:
    from factory.isolated_runs.binding import control_directory, read_binding

    trusted = raw.get("policy_base_sha")
    if trusted is None:
        return None
    control = control_directory()
    require(control is not None, "A separate Review policy base requires the bound Worktree")
    assert control is not None
    binding = read_binding(control)
    require(
        binding.mode == "worktree"
        and Path(binding.workspace) == root
        and binding.review_policy_base_sha is not None
        and binding.review_policy_base_sha == trusted
        and binding.base_sha == raw.get("base_sha"),
        "Review policy base differs from the trusted Worktree binding",
    )
    return binding.review_policy_base_sha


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
        installed_review_settings,
        review_grouping,
    )

    raw = load_object(request)
    require(
        "implement_verified_checks" not in raw
        or candidate is not None
        and raw.get("mode") == "local",
        "Implement verification evidence requires automatic Review of the bound candidate",
    )
    root = Path.cwd().resolve()
    checkout = str(root)
    factory_root = method_root(root, factory_root)
    pinned_method = method_pin(root, factory_root)
    require(
        raw.get("candidate_checkout", checkout) == checkout, "Open the captured candidate checkout"
    )
    raw = {**raw, "candidate_checkout": checkout}
    comparison_base = None
    feature_identity = None
    if raw.get("mode") == "local":
        _bound_policy_base(root, raw)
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
    selected = selected_config_project(root)
    engine = selected[0].engine if selected is not None else factory_root / "tooling"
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
            "roles/reviewer.md",
            "contracts/reviewer.md",
            "gates/roles/reviewer.md",
            "gates/common/verification-rules.md",
            "skills/factory-code-review/SKILL.md",
        ]
    ]
    paths += [str(p.resolve()) for p in (engine / "factory").rglob("*.py")]
    paths.extend(str(engine / path) for path in ("bootstrap.py", "bin/cli", "bin/cli.cmd"))
    paths.extend([str(factory_root / "factory.yaml")] if pinned_method is None else [])
    if selected is not None:
        paths.append(str(engine / "factory/ocr-release.json"))
    paths.append(str(Path(__file__).resolve()))
    if manifest.get("diff_file"):
        paths.append(manifest["diff_file"])
    captured: dict[str, Any] = {
        "manifest": manifest,
        "files": hashes(paths),
        "workspace": str(Path.cwd().resolve()),
        "tool_revision": revision,
        "source_evidence_identity": pinned_sources,
        **({"method_pin": pinned_method} if pinned_method is not None else {}),
        **({"comparison_base": comparison_base} if comparison_base else {}),
        **({"feature_identity": feature_identity} if feature_identity else {}),
    }
    if pinned_method is not None:
        _, captured["method_settings"] = installed_review_settings(factory_root / "factory.yaml")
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
    if manifest["mode"] == "local" or pinned_method is not None:
        fresh(captured)
    return captured


def capture_local(
    root: Path,
    factory_root: Path,
    *,
    base: str | None,
    scope: list[str] | None,
    profile: str | None,
    policy_base: str | None = None,
    improvement_start: ImprovementStart | None = None,
) -> tuple[LocalSnapshot, str]:
    head, revision = local_snapshot.accepted_base(root, base)
    trusted = policy_base or revision
    factory = factory_reader(root, factory_root, trusted)
    active_profile = installed_profile(root, profile) or configured_project(factory)
    access = load_policy(factory, project_reader(root, trusted), active_profile)
    return local_snapshot.capture_filtered(
        root,
        head=head,
        base=revision,
        scope=scope,
        policy=access,
        improvement_start=improvement_start,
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
    policy_base = request.get("policy_base_sha")
    profile = request.pop("project_profile", None)
    require(
        profile is None or isinstance(profile, str), "Local Review project_profile must be a path"
    )
    local, profile_path = capture_local(
        root,
        factory_root,
        base=base,
        scope=scope,
        profile=profile,
        policy_base=policy_base,
        improvement_start=candidate.get("improvement_start") if candidate else None,
    )
    if candidate is not None:
        require(candidate == local, "Implement candidate differs from the local Review snapshot")
    rows = local["selection"]
    trusted = policy_base or local["base_sha"]
    access = load_policy(
        factory_reader(root, factory_root, trusted),
        project_reader(root, trusted),
        profile_path,
    )
    blocked = set(selection.paths(rows, role="excluded"))

    def permits(path: str) -> bool:
        return path not in blocked and access.classify(path).role != "excluded"

    policy = review_snapshot(root, trusted, profile_path, permits=permits)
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


def fresh(
    subject: dict[str, Any], *, managed_commit: ManagedWorktreeCommit | None = None
) -> dict[str, Any]:
    from factory.runtime.workflow_config import (
        factory_without_grouping,
        installed_review_settings,
        matches_factory_grouping_source,
        settings_match,
        validate_review_grouping_source,
    )

    manifest = subject["manifest"]
    root = Path.cwd().resolve()
    if root != Path(subject["workspace"]):
        raise ValueError("Open the reviewed workspace")
    verified_overlay(root)
    pinned_method = subject.get("method_pin")
    require(
        pinned_method == method_pin(root, Path(subject["workspace"])),
        "Review method pin changed; start a new Review",
    )
    if pinned_method is not None:
        _, current_settings = installed_review_settings(
            Path(pinned_method["root"]) / "factory.yaml"
        )
        require(
            settings_match(subject["method_settings"], current_settings),
            "Review settings changed; start a new Review",
        )
    if manifest["mode"] == "local" and not local_snapshot.matches_checkout(
        manifest["local_snapshot"], Path.cwd(), managed_commit=managed_commit
    ):
        raise ValueError("review local snapshot drift; start a new run")
    if "improvement_start" in manifest.get("local_snapshot", {}):
        local_snapshot.check_visibility(
            Path.cwd(), manifest["local_snapshot"], rule_package.access_of(subject["rules_policy"])
        )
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
