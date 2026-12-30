"""Validate owned YAML through its runtime contracts without executing project commands."""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

import yaml

from factory import file_reader
from factory.integrations.contracts import load_card
from factory.locations import Installation
from factory.paths import FACTORY_ROOT
from factory.project.profile_io import load_profile, parse_yaml
from factory.review.path_policy import disk_reader, load_filters
from factory.review.rule_selection import load_map
from factory.runtime.contracts import Config
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import Invalid


def copy_bundle(source: Path, target: Path) -> None:
    """Copy owned runtime inputs only; never copy user settings or project data."""
    ignored = shutil.ignore_patterns(
        "__pycache__",
        "*.py[cod]",
        "tests",
        ".DS_Store",
        ".venv",
        ".python",
        ".venv.setup.lock",
        ".ruff_cache",
        ".mypy_cache",
        ".pytest_cache",
        ".coverage*",
        "htmlcov",
    )
    for name in (
        "roles",
        "contracts",
        "gates",
        "graphs",
        "workflow",
        "adapters",
        "tooling",
        "review-rules",
    ):
        shutil.copytree(source / name, target / name, ignore=ignored, symlinks=True)
    for skill in (
        "factory-lessons",
        "factory-meta-self-improvement",
        "factory-planning",
        "factory-implement",
        "factory-decompose",
        "factory-code-review",
    ):
        shutil.copytree(
            source / "skills" / skill, target / "skills" / skill, ignore=ignored, symlinks=True
        )


def load_installed_example(file: Path, agents: Path) -> Config:
    # Check the real installed composition with separate method, engine and project roots.
    with tempfile.TemporaryDirectory(prefix="factory-yaml-local-") as directory:
        root = Path(directory).resolve()
        home = root / "home"
        method = home / "factories/current"
        engine = home / "engine"
        project = root / "project"
        method.mkdir(parents=True)
        (project / ".factory").mkdir(parents=True)
        copy_bundle(agents, method)
        (method / "tooling").rename(engine)
        target = method / "factory.yaml"
        shutil.copyfile(file, target)
        (project / ".factory/project.yaml").write_text("factory: current\nid: yaml-check\n")
        installation = Installation.installed(home, cli_file=engine / "factory/cli.py")
        return load_config(target, installation=installation, workspace_root=project)


def _check_factory_settings(file: Path, agents: Path) -> None:
    if file.stem == "factory.example":
        load_installed_example(file, agents)
    else:
        load_config(file)


def source_files(agents: Path = FACTORY_ROOT) -> list[Path]:
    if agents.is_symlink() or (agents / "skills").is_symlink():
        raise ValueError(f"symlink YAML discovery root: {agents}")
    roots = [agents / name for name in ("tooling", "project", "gates", "graphs", "review-rules")]
    roots += sorted((agents / "skills").glob("factory-*"))
    candidates = [file for file in agents.glob("*") if file.suffix in {".yaml", ".yml"}]
    candidates.extend(agents.glob("integrations/*/integration.yaml"))
    for root in roots:
        if root.is_symlink():
            raise ValueError(f"symlink YAML discovery root: {root}")
        candidates.extend(root.rglob("*"))
    files = set()
    for file in candidates:
        if {
            ".venv",
            ".python",
            "__pycache__",
            ".mypy_cache",
            ".ruff_cache",
            ".pytest_cache",
            "htmlcov",
        }.intersection(file.parts) or file.name.startswith(".coverage"):
            continue
        # rglob does not descend into directory links: reject them before suffix filtering.
        if file.is_symlink() and (
            file.is_dir() or not file.exists() or file.suffix in {".yaml", ".yml"}
        ):
            raise ValueError(f"symlink in owned YAML discovery: {file}")
        if file.suffix in {".yaml", ".yml"} and file.is_file():
            files.add(file)
    return sorted(files)


def _check_files(files: list[Path], agents: Path) -> int:
    if not files:
        print("YAML_CONTRACT: no owned YAML files discovered")
        return 1
    covered: set[Path] = set()
    definitions: list[Path] = []
    failed = False
    for file in files:
        try:
            if file.is_symlink() or any(parent.is_symlink() for parent in file.parents):
                raise ValueError("symlink YAML path")
            data = parse_yaml(file_reader.read_bytes(file))
            if not isinstance(data, dict):
                raise ValueError("document must be a mapping")
            if file.stem in {"factory", "factory.example"}:
                _check_factory_settings(file, agents)
            elif file == agents / "hosts.local.example.yaml":
                from factory.isolated_runs.hosts import validate_host_example

                validate_host_example(file, data)
            elif file == agents / "tooling/yamllint.yaml":
                # The yamllint stage owns validation of its own configuration.
                continue
            elif (
                file.parent.name == "agents"
                and file.parent.parent.name.startswith("factory-")
                and file.parent.parent.parent == agents / "skills"
                and file.stem == "openai"
            ):
                # Harness metadata has no factory-owned semantic contract.
                print(f"{file}: YAML_SYNTAX: PASS (harness metadata)")
                continue
            elif file.parent == agents / "graphs":
                from factory.graphs.definition import load
                from factory.runtime.scheduling.orchestrator_graph import orchestrator_graph

                if file.stem == "implement":
                    orchestrator_graph(load(file.parent, file.stem))
                elif file.stem == "isolated-run":
                    from factory.isolated_runs.contracts import graph

                    graph(file.read_text(encoding="utf-8"), remote=True)
                else:
                    load(file.parent, file.stem)
            elif file.stem in {"review-rules", "review-rules.example"}:
                load_map(disk_reader(file.parent), file.name)
            elif file.stem in {"review-filters", "review-filters.example"}:
                load_filters(disk_reader(file.parent), file.name, required=True)
            elif file.name == "integration.yaml" and file.parent.parent == agents / "integrations":
                load_card(file)
            elif "id" in data or file.stem in {"project", "project.example"}:
                load_profile(file)
                # Provenance also includes opaque rule files and executable inputs.
                # Only explicitly composed definitions establish semantic coverage.
                covered.update(
                    (file.parent / name).resolve()
                    for field in ("gate_files", "decision_files")
                    for name in data.get(field, [])
                )
            elif set(data) in ({"gates"}, {"decisions"}):
                definitions.append(file)
                continue
            else:
                raise ValueError("unknown YAML contract; associate this file with its owner")
            print(f"{file}: YAML_CONTRACT: PASS")
        except (OSError, ValueError, Invalid, yaml.YAMLError, TypeError, KeyError) as exc:
            failed = True
            print(f"{file}: YAML_CONTRACT: {exc}")
    for file in definitions:
        if file.resolve() not in covered:
            failed = True
            print(f"{file}: YAML_CONTRACT: definition needs a checked owning project profile")
        else:
            print(f"{file}: YAML_CONTRACT: PASS (composed project policy)")
    return int(failed)


def _copy_fixtures(source: Path, target: Path) -> None:
    if source.is_symlink():
        raise ValueError(f"symlink fixture source: {source}")
    # Preflight every path, including non-YAML files, before overlaying anything.
    for file in [source, *source.rglob("*")]:
        if file.is_symlink():
            raise ValueError(f"symlink fixture source: {file}")
        destination = target / file.relative_to(source)
        if any(
            parent.is_symlink()
            for parent in (destination, *destination.parents)
            if parent.is_relative_to(target)
        ):
            raise ValueError(f"symlink fixture destination: {destination}")
        if not destination.resolve().is_relative_to(target.resolve()):
            raise ValueError(f"fixture destination escapes temporary root: {destination}")
    shutil.copytree(source, target, dirs_exist_ok=True, symlinks=True)


def _check(agents: Path) -> int:
    fixtures = agents / "tooling/tests/data"
    files = source_files(agents)
    code = _check_files([file for file in files if not file.is_relative_to(fixtures)], agents)
    fixture_files = [file for file in files if file.is_relative_to(fixtures)]
    if fixture_files:
        # Fixture paths target an installed .factory/project layout, not tests/data.
        with tempfile.TemporaryDirectory(prefix="factory-yaml-fixtures-") as directory:
            target = Path(directory).resolve() / ".factory"
            copy_bundle(agents, target)
            _copy_fixtures(fixtures, target)
            print("Checking pinned YAML fixtures in a disposable installed layout")
            code |= _check_files(
                [target / file.relative_to(fixtures) for file in fixture_files], target
            )
    return code


def check(agents: Path = FACTORY_ROOT) -> int:
    try:
        return _check(agents)
    except (OSError, ValueError, shutil.Error) as exc:
        print(f"{agents}: YAML_CONTRACT: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(check())
