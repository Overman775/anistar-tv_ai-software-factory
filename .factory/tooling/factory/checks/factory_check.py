"""Launch the dedicated delivery checker and bind its report to the selected sources."""

import os
import re
import shutil
import stat
from collections.abc import Callable
from hashlib import file_digest, sha256
from pathlib import Path
from typing import Annotated, Literal, NotRequired, TypedDict

from pydantic import Field, TypeAdapter

from factory import file_reader
from factory.checks.contracts import TestSelection
from factory.source_digest import source_digest

TEST_STAGES = frozenset({"testcov", "test-installed"})
FACTORY_DIRECTORY = Path("src/.factory")
COMMON_LESSONS = Path("lessons")
DEVELOPMENT_ENVIRONMENT = FACTORY_DIRECTORY / ".venv"
_RUNNER_CONFIG = (
    "tooling/pyproject.toml",
    "tooling/imports.ini",
    "tooling/yamllint.yaml",
    "tooling/requirements.txt",
    "tooling/requirements-dev.txt",
    "tooling/bootstrap.py",
    "integrations/ocr/integration.yaml",
)


class SourceIdentity(TypedDict):
    source_sha256: str
    delivery_entries_sha256: str
    makefile_sha256: str | None
    installed_tests_sha256: str
    integration_tests_sha256: str
    devtools_sha256: str


class TestCounts(TypedDict):
    collected: int
    executed: int
    skipped: int


class StageReport(TypedDict):
    stage: str
    status: Literal["PASS", "FAIL", "BLOCKED"]
    exit_code: NotRequired[int]
    commands: list[Annotated[list[str], Field(min_length=1)]]
    tests: NotRequired[TestCounts]
    selection: NotRequired[TestSelection]


class Report(SourceIdentity):
    status: Literal["PASS", "FAIL"]
    source: str
    source_unchanged: bool
    stages: list[StageReport]
    python: str
    executable: str


_REPORT = TypeAdapter[Report](Report)


def file_sha256(path: Path) -> str:
    with file_reader.open_binary(path) as stream:
        return file_digest(stream, "sha256").hexdigest()


def identify_subject(checkout: Path) -> SourceIdentity:
    makefile = checkout / "Makefile"
    delivery = source_digest(
        checkout / FACTORY_DIRECTORY.parent, exclude_root=frozenset({FACTORY_DIRECTORY.name})
    )
    lessons = checkout / COMMON_LESSONS
    if lessons.is_symlink() or lessons.is_junction() or (lessons.exists() and not lessons.is_dir()):
        raise ValueError(f"Expected a common lessons directory: {lessons}")
    if lessons.is_dir():
        delivery = sha256(
            f"src\0{delivery}\0lessons\0{source_digest(lessons)}".encode()
        ).hexdigest()
    return {
        "source_sha256": source_digest(checkout / FACTORY_DIRECTORY),
        "delivery_entries_sha256": delivery,
        "makefile_sha256": file_sha256(makefile) if makefile.is_file() else None,
        "installed_tests_sha256": source_digest(checkout / "tests"),
        "integration_tests_sha256": source_digest(checkout / "integration_tests"),
        "devtools_sha256": source_digest(checkout / "devtools"),
    }


def runner_digest(checkout: Path) -> str:
    digest = sha256()
    if not (checkout / "devtools").is_dir():
        raise ValueError("Accepted factory development tools are missing")
    paths = (Path("Makefile"), Path("pytest.ini"), *(FACTORY_DIRECTORY / n for n in _RUNNER_CONFIG))
    for path in paths:
        digest.update(
            path.as_posix().encode() + b"\0" + file_sha256(checkout / path).encode() + b"\0"
        )
    digest.update(source_digest(checkout / "devtools").encode())
    digest.update(source_digest(checkout / FACTORY_DIRECTORY / "tooling/factory").encode())
    return digest.hexdigest()


def make_executable() -> str:
    if executable := shutil.which("make"):
        return str(Path(executable).resolve())
    raise ValueError("Factory checks require the make executable")


def make_environment() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(
            (
                "MAKE",
                "GNUMAKE",
                "MFLAGS",
                "PYTHON",
                "PYTEST",
                "COVERAGE",
                "MYPY",
                "RUFF",
                "YAMLLINT",
            )
        )
        and key.upper()
        not in {"SUBJECT", "DEV_ENV", "REPORT_DIR", "TARGET", "JOBS", "DURATIONS", "VIRTUAL_ENV"}
    }


def _make_command(runner: Path, make: str) -> list[str]:
    return [
        make,
        "--no-print-directory",
        "-f",
        str(runner / "Makefile"),
        "-C",
        str(runner),
    ]


def declared_stages(
    runner: Path, *, make: str, capture: Callable[[list[str], Path], tuple[int, str]]
) -> list[str]:
    exit_code, stdout = capture([*_make_command(runner, make), "stages"], runner)
    names = stdout.split()
    if (
        exit_code
        or not TEST_STAGES.issubset(names)
        or len(set(names)) != len(names)
        or any(not re.fullmatch(r"[a-z][a-z-]*", name) for name in names)
    ):
        raise ValueError("Accepted Makefile did not declare a valid factory check suite")
    return names


def check_argv(
    runner: Path, subject: Path, environment: Path, report: Path, *, make: str
) -> list[str]:
    return [
        *_make_command(runner, make),
        "all",
        f"SUBJECT={subject}",
        f"DEV_ENV={environment}",
        f"REPORT_DIR={report}",
    ]


def retain_report(source: Path, destination: Path) -> None:
    """Copy checker data, never move a command-owned entry into the receipt store."""
    remaining = 64 * 1024 * 1024
    folder = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        files = sorted(os.listdir(folder))
        if len(files) > 128:
            raise ValueError("Factory checker produced too many report files")
        destination.mkdir(parents=True)
        for name in files:
            # The checker uses this directory only as a disposable mypy cache.
            # Never traverse it, even if it changes during report retention.
            if name == "mypy" and stat.S_ISDIR(
                os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode
            ):
                continue
            # No symlinks, special files, hard links or unbounded reads, even if
            # a command-owned entry changes between listing and opening.
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > remaining:
                    raise ValueError(f"Unsafe factory checker report entry: {name}")
                content = stream.read(remaining + 1)
                if len(content) > remaining:
                    raise ValueError("Factory checker report exceeded its size limit")
            with (destination / name).open("xb") as retained:
                retained.write(content)
            remaining -= len(content)
    finally:
        os.close(folder)


def read_report(
    report: Path, checkout: Path, identity: SourceIdentity, stages: list[str], exit_code: int
) -> tuple[Report, str]:
    """Return the checked report and the digest of the exact bytes validated."""
    if not report.is_file() or report.is_symlink() or report.stat().st_size > 8_000_000:
        raise ValueError("Missing or invalid factory check report")
    content = file_reader.read_bytes(report)
    report_data = _REPORT.validate_json(content, strict=True)
    if (
        Path(report_data["source"]) != checkout / FACTORY_DIRECTORY
        or not report_data["source_unchanged"]
        or report_data["source_sha256"] != identity["source_sha256"]
        or report_data["delivery_entries_sha256"] != identity["delivery_entries_sha256"]
        or report_data["makefile_sha256"] != identity["makefile_sha256"]
        or report_data["installed_tests_sha256"] != identity["installed_tests_sha256"]
        or report_data["integration_tests_sha256"] != identity["integration_tests_sha256"]
        or report_data["devtools_sha256"] != identity["devtools_sha256"]
        or identify_subject(checkout) != identity
    ):
        raise ValueError("Factory check did not confirm the pinned subject")
    reported = report_data["stages"]
    if [stage["stage"] for stage in reported] != stages:
        raise ValueError("Factory check report omitted required stages")
    for stage in reported:
        name = stage["stage"]
        counts = stage.get("tests")
        if stage["status"] == "PASS" and (
            stage.get("exit_code") != 0
            or not stage["commands"]
            or (
                name in TEST_STAGES
                and (
                    counts is None
                    or counts["executed"] <= 0
                    or counts["skipped"] < 0
                    or counts["collected"] != counts["executed"] + counts["skipped"]
                )
            )
        ):
            raise ValueError(f"Factory check report has invalid execution evidence for {name}")
    passed = all(stage["status"] == "PASS" for stage in reported)
    if passed != (exit_code == 0) or passed != (report_data["status"] == "PASS"):
        raise ValueError("Factory check report differs from the observed exit status")
    if not passed and not any(stage["status"] == "FAIL" for stage in reported):
        raise ValueError("Factory check had no verified failing stage")
    return report_data, sha256(content).hexdigest()
