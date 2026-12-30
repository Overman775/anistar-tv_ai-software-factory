"""Project-local, release-pinned Open Code Review executable."""

import hashlib
import os
import platform
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated
from urllib.request import urlopen

from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

RELEASES = "https://github.com/alibaba/open-code-review/releases/download"
_DETACHED_OCR = Path("/opt/factory-runtime/integrations/ocr/installed")


class OcrError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class OcrRelease(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: Annotated[
        str, StringConstraints(pattern=r"^v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?$")
    ]
    commit: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
    schema_version: Annotated[str, StringConstraints(pattern=r"^1$")]
    assets: dict[str, Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]]


@dataclass(frozen=True)
class OcrInstallation:
    path: Path
    platform: str
    sha256: str
    version: str
    commit: str
    schema_version: str

    @property
    def url(self) -> str:
        extension = self.path.suffix
        return f"{RELEASES}/{self.version}/opencodereview-{self.platform}{extension}"


def read_release(manifest: Path) -> OcrRelease:
    try:
        if manifest.is_symlink() or manifest.is_junction():
            raise OSError("release manifest must be a regular file")
        return OcrRelease.model_validate_json(manifest.read_bytes())
    except OSError, ValidationError:
        raise OcrError(
            "ocr_manifest", f"The OCR release manifest is unreadable or invalid at {manifest}."
        ) from None


def pinned_release_path(project_root: Path) -> Path:
    return project_root / ".factory/tooling/factory/ocr-release.json"


def installed_directory(project_root: Path) -> Path:
    directory = project_root.resolve()
    for part in (".factory", "integrations", "ocr", "installed"):
        directory /= part
        if directory.is_symlink() or directory.is_junction():
            raise OcrError("ocr_path", f"OCR requires a project-local directory at {directory}.")
        if directory.exists() and not directory.is_dir():
            raise OcrError("ocr_path", f"OCR directory path is occupied at {directory}.")
    return directory


def installation_for(directory: Path, release: OcrRelease) -> OcrInstallation:
    system, machine = platform.system().lower(), platform.machine().lower()
    architecture = {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)
    host = f"{system}-{architecture}"
    if host not in release.assets:
        raise OcrError("ocr_platform", f"OCR {release.version} has no pinned asset for {host}.")

    filename = "ocr.exe" if system == "windows" else "ocr"
    return OcrInstallation(
        directory / filename,
        host,
        release.assets[host],
        release.version,
        release.commit,
        release.schema_version,
    )


def verify_binary(installation: OcrInstallation, path: Path) -> None:
    if path.is_symlink() or path.is_junction():
        raise OcrError("ocr_path", f"OCR requires a regular executable at {path}.")
    if not path.exists():
        raise OcrError("ocr_missing", f"OCR {installation.version} is missing at {path}.")
    if not path.is_file() or not os.access(path, os.X_OK):
        raise OcrError("ocr_executable", f"OCR is not a regular executable at {path}.")
    try:
        with path.open("rb") as executable:
            actual = hashlib.file_digest(executable, "sha256").hexdigest()
    except OSError:
        raise OcrError(
            "ocr_executable", f"The OCR executable could not be read at {path}."
        ) from None
    if actual != installation.sha256:
        raise OcrError(
            "ocr_hash",
            f"OCR {installation.version} requires SHA-256 {installation.sha256}; found {actual}.",
        )


def engine_release(engine: Path) -> OcrRelease:
    path = engine / "factory/ocr-release.json"
    if path.resolve() != path or path.parent.is_junction():
        raise OcrError("ocr_path", f"OCR requires a regular engine manifest at {path}.")
    return read_release(path)


def resolve_installation(directory: Path, *, release: OcrRelease | None = None) -> OcrInstallation:
    if not directory.is_dir():
        raise OcrError(
            "ocr_missing",
            f"OCR is not installed on this machine at {directory}. Run integrations install ocr.",
        )
    receipt = read_release(directory / "release.json")
    if release is not None and receipt != release:
        raise OcrError("ocr_manifest", "Installed OCR release differs from the engine pin")
    binary = installation_for(directory, receipt)
    verify_binary(binary, binary.path)
    return binary


def resolve_ocr(project_root: Path) -> OcrInstallation:
    """Resolve the executable used by Review without running or installing OCR."""
    from factory.integrations.contracts import IntegrationError, local_directory
    from factory.integrations.files import shared_component_directory
    from factory.project.profile_io import bound_project_locations, detached_config_project

    detached = detached_config_project(project_root)
    if detached is not None:
        if _DETACHED_OCR.resolve() != _DETACHED_OCR:
            raise OcrError("ocr_path", "Detached OCR requires an image-owned directory")
        return resolve_installation(_DETACHED_OCR, release=engine_release(detached[0].engine))

    bound = bound_project_locations(project_root)
    if bound is None:
        return resolve_installation(installed_directory(project_root))
    try:
        directory = local_directory(
            shared_component_directory(bound.installation, "ocr"), "installed"
        )
    except IntegrationError as exc:
        raise OcrError("ocr_path", str(exc)) from None
    return resolve_installation(directory, release=engine_release(bound.installation.engine))


def isolated_environment(home: Path) -> dict[str, str]:
    """Use disposable settings for OCR and Git, retaining only executable discovery."""
    path = os.pathsep.join(entry for entry in os.get_exec_path() if os.path.isabs(entry))
    environment = {
        "PATH": path,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(home),
        "XDG_CACHE_HOME": str(home),
        "XDG_DATA_HOME": str(home),
        "APPDATA": str(home),
        "LOCALAPPDATA": str(home),
        "TMPDIR": str(home),
        "TMP": str(home),
        "TEMP": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    if os.name == "nt":
        environment["NoDefaultCurrentDirectoryInExePath"] = "1"
        environment.update(
            (key, os.environ[key]) for key in ("SystemRoot", "SystemDrive") if key in os.environ
        )
    return environment


def git_executable(path: str) -> str:
    """Find Git in absolute PATH entries without consulting the current directory."""
    filename = "git.exe" if os.name == "nt" else "git"
    for directory in path.split(os.pathsep):
        candidate = Path(directory) / filename
        if candidate.is_absolute() and candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise OcrError(
        "ocr_git", "Git is required in an absolute PATH directory to verify OCR readiness."
    )


def _probe_command(
    arguments: list[str], root: Path, environment: dict[str, str], operation: str
) -> str:
    try:
        result = subprocess.run(
            arguments,
            cwd=root,
            env=environment,
            check=True,
            capture_output=True,
            encoding="utf-8",
            timeout=15,
        )
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or error.stdout or "").strip()[:1000]
        cause = detail or f"exit {error.returncode}"
        raise OcrError("ocr_probe", f"OCR readiness failed during {operation}: {cause}") from None
    except (OSError, subprocess.SubprocessError, UnicodeError) as error:
        raise OcrError("ocr_probe", f"OCR readiness failed during {operation}: {error}") from None
    return result.stdout


class _ProbeGroup(BaseModel):
    model_config = ConfigDict(strict=True)

    files: list[str]
    rule: str
    source: str


class _ProbeResponse(BaseModel):
    model_config = ConfigDict(strict=True)

    schema_version: str
    groups: list[_ProbeGroup]


def _verify_response(output: str, schema_version: str) -> None:
    try:
        probe = _ProbeResponse.model_validate_json(output)
    except ValidationError:
        raise OcrError("ocr_schema", "OCR delegate returned invalid readiness JSON.") from None
    if (
        probe.schema_version != schema_version
        or len(probe.groups) != 1
        or probe.groups[0].files != ["README.md"]
        or probe.groups[0].source != "system"
        or not probe.groups[0].rule.strip()
    ):
        raise OcrError(
            "ocr_schema",
            "OCR delegate readiness requires the pinned schema and a system rule for README.md.",
        )


def _probe(installation: OcrInstallation, executable: Path) -> None:
    with TemporaryDirectory(prefix="factory-ocr-probe-") as temp:
        fixture = Path(temp)
        home, repo = fixture / "home", fixture / "repo"
        home.mkdir()
        repo.mkdir()
        environment = isolated_environment(home)
        git = git_executable(environment["PATH"])
        _probe_command([git, "init", "--quiet", "--template="], repo, environment, "Git init")
        (repo / "README.md").write_text("# OCR readiness\n", encoding="utf-8")
        version = _probe_command([str(executable), "version"], repo, environment, "ocr version")
        host = installation.platform.replace("-", "/")
        reported = re.fullmatch(
            rf"open-code-review {re.escape(installation.version)} \(([0-9a-f]{{7,40}})\) {re.escape(host)}",
            next(iter(version.splitlines()), ""),
        )
        if reported is None or not installation.commit.startswith(reported[1]):
            raise OcrError(
                "ocr_version",
                f"OCR readiness expected {installation.version}@{installation.commit} for {host}.",
            )
        output = _probe_command(
            [str(executable), "delegate", "rule", "--format", "json", "--", "README.md"],
            repo,
            environment,
            "ocr delegate rule",
        )
        _verify_response(output, installation.schema_version)


def check_release(directory: Path) -> OcrInstallation:
    installation = installation_for(directory, read_release(directory / "release.json"))
    verify_binary(installation, installation.path)
    _probe(installation, installation.path)
    return installation


def _download(url: str, destination: Path) -> None:
    try:
        with urlopen(url, timeout=30) as response, destination.open("xb") as output:
            shutil.copyfileobj(response, output)
    except OSError, HTTPException:
        raise OcrError(
            "ocr_download", f"Could not download the pinned OCR asset at {url}."
        ) from None


def stage_release(
    release: OcrRelease, directory: Path, *, download: Callable[[str, Path], None] = _download
) -> OcrInstallation:
    installation = installation_for(directory, release)
    download(installation.url, installation.path)
    installation.path.chmod(0o755)
    verify_binary(installation, installation.path)
    _probe(installation, installation.path)
    (directory / "release.json").write_text(release.model_dump_json(), encoding="utf-8")
    return installation
