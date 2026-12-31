"""First use of a checked distribution and repair of missing owned files."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

from factory.cli_output import emit_json
from factory.install_source import OwnedFile, PreparedSource, SourceOrigin, prepare_install_source
from factory.installation_receipt import (
    RECEIPT as RECEIPT,
)
from factory.installation_receipt import (
    InstallRecord as InstallRecord,
)
from factory.installation_receipt import (
    _canonical_directory,
)
from factory.installation_receipt import (
    _key as _key,
)
from factory.installation_receipt import (
    _regular as _regular,
)
from factory.installation_receipt import (
    read_receipt as read_receipt,
)
from factory.installation_receipt import (
    write_receipt as write_receipt,
)
from factory.maintenance import environment_use
from factory.paths import LOCAL_ENGINE, LOCAL_METHOD
from factory.runtime.workflow_core import atomic_json, require

if TYPE_CHECKING:
    from factory.locations import Installation
    from factory.ocr import OcrInstallation
    from factory.runtime.contracts import InstalledSource

BASE_PYTHON = "bin/.factory-python"
SETTINGS = LOCAL_METHOD / "factory.yaml"


def install_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument(
        "--to", type=Path, metavar="DIRECTORY", help="Install into this absolute directory"
    )
    parser.add_argument(
        "--preview",
        "--dry-run",
        action="store_true",
        help="Verify the source and show the target without installing",
    )
    parser.add_argument(
        "--repair",
        action="store_true",
        help="Resume an incomplete installation or restore missing owned files",
    )
    parser.add_argument(
        "--ocr-asset",
        type=Path,
        metavar="FILE",
        help="Use this release-pinned local OCR executable",
    )
    return parser


def emit(result: dict[str, object], *, as_json: bool) -> None:
    if as_json:
        emit_json({"ok": True, "result": result})
    else:
        print(f"Factory {result['status']}. Launch with {result['launcher']}")


def target_home(path: Path | None) -> Path:
    require(sys.platform in {"darwin", "linux"}, "Installed Factory Local requires macOS or Linux")
    home = path if path is not None else Path.home().resolve() / ".factory"
    _canonical_directory(home)
    require(home.parent.is_dir(), f"Installation parent does not exist: {home.parent}")
    return home


def _payload(source: PreparedSource, python: Path) -> dict[str, tuple[bytes, int]]:
    payload: dict[str, tuple[bytes, int]] = {}
    for entry in source.files:
        path = Path(entry.path)
        mode = 0o755 if entry.mode == 0o100755 else 0o644
        if path.is_relative_to(".factory/tooling"):
            tail = path.relative_to(".factory/tooling")
            target = Path(LOCAL_ENGINE) / tail
            if tail in (Path("bin/cli"), Path("bin/cli.cmd")):
                command = "bin/factory" + tail.suffix
                payload[command] = ((source.root / path).read_bytes(), mode)
        elif path.is_relative_to(".factory"):
            target = LOCAL_METHOD / path.relative_to(".factory")
        else:
            target = LOCAL_METHOD / path
        payload[target.as_posix()] = ((source.root / path).read_bytes(), mode)
    require(
        "\n" not in str(python) and "\r" not in str(python),
        "Python path cannot contain line breaks",
    )
    payload[BASE_PYTHON] = ((str(python) + "\n").encode(), 0o644)
    return payload


def _manifest(payload: dict[str, tuple[bytes, int]]) -> dict[str, OwnedFile]:
    return {
        name: OwnedFile(name, mode, hashlib.sha256(content).hexdigest())
        for name, (content, mode) in payload.items()
    }


def _missing(home: Path, files: dict[str, OwnedFile]) -> tuple[str, ...]:
    missing = []
    for name, expected in files.items():
        relative = Path(name)
        require(
            relative.parts
            and not relative.is_absolute()
            and ".." not in relative.parts
            and expected.path == name,
            "Unsafe installation receipt path",
        )
        path = home / relative
        if not _regular(path):
            missing.append(name)
        else:
            with path.open("rb") as stream:
                checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            require(
                checksum == expected.sha256 and stat.S_IMODE(path.stat().st_mode) == expected.mode,
                f"Owned Factory file differs from the installation receipt: {path}",
            )
    return tuple(missing)


def _restore(home: Path, payload: dict[str, tuple[bytes, int]], paths: tuple[str, ...]) -> None:
    for name in paths:
        target = home / name
        require(not _regular(target), f"Factory file appeared during installation: {target}")
        target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        content, mode = payload[name]
        fd, name_tmp = tempfile.mkstemp(prefix=".factory-file-", dir=target.parent)
        with os.fdopen(fd, "wb") as output:
            output.write(content)
            os.fchmod(output.fileno(), mode)
        temporary = Path(name_tmp)
        try:
            os.link(temporary, target)
        finally:
            temporary.unlink()


OCR_DIRECTORY = Path("integrations/ocr/installed")
OCR_FILES = ("ocr", "release.json", ".installation.json")


def _ocr_missing(home: Path) -> tuple[str, ...]:
    directory = home / OCR_DIRECTORY
    _canonical_directory(directory)
    return tuple(name for name in OCR_FILES if not _regular(directory / name))


def _settings(engine: Path, home: Path, origin: SourceOrigin, asset: Path | None) -> None:
    from bootstrap import clean_environment, interpreter

    command = subprocess.run(
        [
            str(interpreter(home / ".venv")),
            "-I",
            "-B",
            str(engine / "bootstrap.py"),
            "_finalize_install",
            str(home),
            json.dumps(asdict(origin)),
            str(asset) if asset is not None else "",
        ],
        check=False,
        env=clean_environment(),
        capture_output=True,
        text=True,
    )
    require(command.returncode == 0, command.stderr.strip() or "Factory setup health check failed")


def _verified_ocr(home: Path) -> OcrInstallation:
    from factory import ocr
    from factory.integrations.contracts import load_card
    from factory.integrations.files import matches_pin, read_installation, verify_inventory

    installed = home / OCR_DIRECTORY
    card = load_card(home / LOCAL_METHOD / "integrations/ocr/integration.yaml")
    state = read_installation(installed)
    require(
        state is not None and matches_pin(card, state),
        "Missing or mismatched installed OCR receipt",
    )
    assert state is not None
    verify_inventory(installed, state)
    return ocr.resolve_installation(installed, release=ocr.engine_release(home / LOCAL_ENGINE))


def _verify_ready(home: Path, record: InstallRecord, *, preview: bool) -> None:
    from bootstrap import clean_environment, installed_environment

    with nullcontext() if preview else environment_use(home):
        require(record == read_receipt(home), "Installation changed during inspection")
        python = installed_environment(home)
        require(
            record.get("environment") == _key(home / ".venv"),
            "Factory environment directory changed",
        )
        require(_regular(home / SETTINGS), "Factory settings are missing")
        result = subprocess.run(
            [
                str(python),
                "-I",
                "-B",
                "-m",
                "factory.cli",
                "--_factory-home",
                str(home),
                "doctor",
                "--json",
            ],
            check=False,
            env=clean_environment(),
            capture_output=True,
            text=True,
        )
        if result.returncode:
            detail = (
                json.loads(result.stdout)["error"]["message"]
                if result.stdout
                else result.stderr.strip()
            )
            raise ValueError(detail or "Factory installation diagnosis failed")
        require(record == read_receipt(home), "Installation changed during inspection")


def _validate_cli() -> None:
    """Exercise every command binding before the installation or update is accepted."""
    from factory.cli import build_parser
    from factory.cli_contracts import validate_catalog
    from factory.cli_help import catalog_document

    validate_catalog(catalog_document(build_parser(installed=True)))


def finalize(home: Path, origin: SourceOrigin, asset: Path | None) -> None:
    """Validate configuration and prepare the selected, pinned shared dependency."""
    import yaml

    from factory import ocr
    from factory.integrations.contracts import Installed, load_card
    from factory.integrations.files import RECEIPT as COMPONENT_RECEIPT
    from factory.integrations.files import inventory
    from factory.integrations.ocr import source_matches, validated_source
    from factory.runtime.workflow_config import validate_installed_settings

    _validate_cli()
    settings = home / SETTINGS
    if _regular(settings):
        validate_installed_settings(yaml.safe_load(settings.read_bytes()))
    else:
        data = yaml.safe_load(settings.with_name("factory.example.yaml").read_bytes())
        # The distributed example contains optional sample telemetry and a placeholder origin.
        data.pop("telemetry", None)
        data["source"] = (
            {"kind": "local", "path": origin.location}
            if origin.kind == "local"
            else {"kind": "git", "repository": origin.location, "revision": origin.revision}
        )
        validate_installed_settings(data)
        path = SETTINGS.as_posix()
        _restore(home, {path: (yaml.safe_dump(data, sort_keys=False).encode(), 0o600)}, (path,))

    method = home / LOCAL_METHOD
    engine = home / LOCAL_ENGINE
    release = ocr.engine_release(engine)
    card = load_card(method / "integrations/ocr/integration.yaml")
    validated_source(card)
    require(source_matches(card, release), "The OCR card differs from the selected engine release")
    directory = home / "integrations/ocr"
    installed = home / OCR_DIRECTORY
    _canonical_directory(directory)
    _canonical_directory(installed)
    missing = _ocr_missing(home)
    if not missing:
        _verified_ocr(home)
        return
    directory.mkdir(mode=0o755, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".transaction-", dir=directory) as temporary:
        stage = Path(temporary)
        download = {} if asset is None else {"download": _local_asset(asset)}
        ocr.stage_release(release, stage, **download)
        receipt = Installed(source=card.source, skill_path=None, files=inventory(stage))
        (stage / COMPONENT_RECEIPT).write_text(receipt.model_dump_json(), encoding="utf-8")
        if installed.exists():
            # Restore only missing assets. Compare all retained bytes to the newly verified release.
            require(
                {path.name for path in installed.iterdir()} == set(OCR_FILES) - set(missing),
                "Foreign files in the installed OCR directory",
            )
            for name in set(OCR_FILES) - set(missing):
                require(
                    (stage / name).read_bytes() == (installed / name).read_bytes(),
                    f"Installed OCR {name} differs from the pinned payload",
                )
            _restore(
                installed,
                {
                    name: ((stage / name).read_bytes(), stat.S_IMODE((stage / name).stat().st_mode))
                    for name in missing
                },
                missing,
            )
        else:
            stage.rename(installed)


def _local_asset(asset: Path) -> Callable[[str, Path], None]:
    def copy_asset(_url: str, destination: Path) -> None:
        require(_regular(asset), f"Missing local OCR asset: {asset}")
        shutil.copyfile(asset, destination)

    return copy_asset


def diagnose(installation: Installation, *, as_json: bool) -> int:
    import yaml

    from factory.runtime.workflow_config import validate_installed_settings

    _validate_cli()
    home = installation.home.directory
    record = read_receipt(home)
    missing = _missing(home, record["files"])
    require(not missing, f"Owned Factory files are missing: {', '.join(missing)}")
    settings = home / SETTINGS
    validate_installed_settings(yaml.safe_load(settings.read_bytes()))
    binary = _verified_ocr(home)
    emit(
        {
            "status": "ready",
            "home": str(home),
            "launcher": str(home / "bin/factory"),
            "executable": sys.executable,
            "python_prefix": sys.prefix,
            "engine": str(installation.engine),
            "method": str(installation.method),
            "package": str(Path(__file__).parent),
            "yaml": yaml.__file__,
            "ocr": str(binary.path),
            "source": record["origin"],
            "source_sha256": record["source_sha256"],
        },
        as_json=as_json,
    )
    return 0


def _claim_environment(home: Path, record: InstallRecord) -> Path:
    environment = home / ".venv"
    _canonical_directory(environment)
    if environment.exists() and record.get("environment") == _key(environment):
        return environment

    require(not environment.exists(), "Unowned pending Factory virtual environment")
    pending = home / ".venv.pending"
    _canonical_directory(pending)
    pending.mkdir(mode=0o700, exist_ok=True)
    require(
        next(pending.iterdir(), None) is None,
        "Unowned files in the pending Factory virtual environment",
    )
    record["environment"] = _key(pending)
    write_receipt(home, record)
    # A stop before or after rename leaves a known empty directory or the recorded inode.
    pending.rename(environment)
    return environment


def _activate_initial(
    home: Path, record: InstallRecord, source: PreparedSource, asset: Path | None
) -> None:
    from bootstrap import installed_environment, prepare_environment

    engine = home / LOCAL_ENGINE
    environment = _claim_environment(home, record)
    if (environment / ".factory-ready.json").exists():
        installed_environment(home)
    else:
        # A pending installation has never admitted work. Rebuild only its own venv.
        for child in environment.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
        prepare_environment(environment, engine, json_mode=True)
        installed_environment(home)
    _settings(engine, home, source.origin, asset)
    record["ready"] = True
    record.pop("repairing", None)
    write_receipt(home, record)


def install(
    source: InstalledSource,
    home: Path,
    *,
    preview: bool,
    repair: bool,
    asset: Path | None = None,
    expected: str | None = None,
) -> dict[str, object]:
    from bootstrap import base_interpreter

    home = target_home(home)
    previous = (
        read_receipt(home) if (home / RECEIPT).exists() or (home / RECEIPT).is_symlink() else None
    )
    if previous is not None:
        require(
            previous["ready"] or repair,
            "Factory installation is incomplete. Rerun the original install command with --repair.",
        )
    with tempfile.TemporaryDirectory(prefix="factory-install-") as temporary:
        scratch = Path(temporary).resolve()
        if previous is not None:
            # First-use source verification is independent of runtime imports and project stores.
            if source["kind"] == "local":
                local = Path(source["path"]).resolve()
                require(
                    not local.is_relative_to(home) and not home.is_relative_to(local),
                    "Source overlaps the selected installation",
                )
            stage_target = scratch / "verify-target"
        else:
            stage_target = home
        with prepare_install_source(source, destination=stage_target, scratch=scratch) as staged:
            staged.verify()
            python = base_interpreter()
            payload = _payload(staged, python)
            files = _manifest(payload)
            result: dict[str, object] = {
                "status": "preview" if preview else "installed",
                "home": str(home),
                "launcher": str(home / "bin/factory"),
                "source": asdict(staged.origin),
                "source_sha256": staged.sha256,
                "owned_files": len(files),
            }
            preview_id = hashlib.sha256(
                repr(
                    (home, staged.origin, staged.sha256, _key(home) if home.exists() else None)
                ).encode()
            ).hexdigest()
            if expected is not None:
                require(expected == preview_id, "Install preview is stale")
            result["preview_sha256"] = preview_id
            if previous is not None:
                require(
                    previous["source_sha256"] == staged.sha256 and previous["files"] == files,
                    "Installed distribution differs; use its exact source for repair or use update",
                )
                missing = _missing(home, files)
                if previous["ready"] or previous.get("repairing"):
                    if (
                        previous["ready"]
                        and not missing
                        and not _ocr_missing(home)
                        and (home / ".venv").is_dir()
                    ):
                        _verify_ready(home, previous, preview=preview)
                        result["status"] = "preview" if preview else "already installed"
                        return result
                    require(repair, "Owned Factory files are missing. Rerun with --repair.")
                    if not preview:
                        _repair_ready(home, staged, missing, scratch, asset)
                    return result
                require(
                    not missing or repair, "Owned Factory files are missing. Rerun with --repair."
                )
                if not preview:
                    with environment_use(home, replacing=True):
                        require(
                            read_receipt(home) == previous,
                            "Installation changed during preparation",
                        )
                        _restore(home, payload, missing)
                        _activate_initial(home, previous, staged, asset)
                return result

            required = sum(len(content) for content, _mode in payload.values()) + 160 * 1024**2
            require(
                shutil.disk_usage(home.parent).free >= required,
                f"Insufficient space at {home.parent}",
            )
            if preview:
                return result
            with tempfile.TemporaryDirectory(prefix=".factory-install-", dir=home.parent) as temp:
                candidate = Path(temp) / "home"
                candidate.mkdir(mode=0o700)
                _restore(candidate, payload, tuple(files))
                for name in ("integrations", "cache", "projects"):
                    (candidate / name).mkdir(mode=0o700)
                record: InstallRecord = {
                    "version": 1,
                    "origin": asdict(staged.origin),
                    "source_sha256": staged.sha256,
                    "home": str(home),
                    "directory": _key(candidate),
                    "ready": False,
                    "files": files,
                }
                write_receipt(candidate, record)
                # An independently published installation is nonempty, so rename refuses it.
                _canonical_directory(home)
                candidate.rename(home)
            with environment_use(home, replacing=True):
                require(read_receipt(home) == record, "Installation changed during preparation")
                _activate_initial(home, record, staged, asset)
            return result


def _repair_ready(
    home: Path,
    source: PreparedSource,
    missing: tuple[str, ...],
    scratch: Path,
    asset: Path | None,
) -> None:
    from bootstrap import clean_environment, interpreter, prepare_environment

    # I3 admission must run out of the target interpreter, even when only .venv is missing.
    engine = source.root / ".factory/tooling"
    helper = scratch / "repair-venv"
    prepare_environment(helper, engine, json_mode=True)
    inventory_file = scratch / "inventory.json"
    inventory_file.write_text(
        json.dumps([asdict(entry) for entry in source.files]), encoding="utf-8"
    )
    subprocess.run(
        [
            str(interpreter(helper)),
            "-I",
            "-B",
            str(engine / "bootstrap.py"),
            "_repair_install",
            str(home),
            str(source.root),
            json.dumps(asdict(source.origin)),
            str(inventory_file),
            json.dumps(missing),
            str(asset) if asset is not None else "",
        ],
        check=True,
        env=clean_environment(),
    )


def repair_ready(
    home: Path, staged: PreparedSource, expected_missing: tuple[str, ...], asset: Path | None
) -> None:
    from bootstrap import base_interpreter
    from factory.locations import DirectoryIdentity, Installation
    from factory.maintenance import CORE, activation, identity

    record = read_receipt(home)
    require(
        (record["ready"] or record.get("repairing")) and record["source_sha256"] == staged.sha256,
        "Installation changed before repair",
    )
    payload = _payload(staged, base_interpreter())
    require(_manifest(payload) == record["files"], "Owned repair payload changed")
    targets = tuple(home / name for name in expected_missing) + (
        home / ".venv",
        home / RECEIPT,
        *(home / OCR_DIRECTORY / name for name in OCR_FILES),
    )
    device, inode = record["directory"]
    installation = Installation(
        DirectoryIdentity(path=str(home), device=device, inode=inode),
        home / LOCAL_ENGINE,
        home / LOCAL_METHOD,
        False,
    )
    before = identity(targets)
    with activation(installation, CORE | {"ocr"}, targets, before):
        require(
            read_receipt(home) == record and _missing(home, record["files"]) == expected_missing,
            "Owned repair targets changed",
        )
        require(_regular(home / SETTINGS), "Restore the original Factory settings before repair")
        environment = home / ".venv"
        require(not environment.is_symlink(), "Factory virtual environment is a symlink")
        record["ready"] = False
        record["repairing"] = True
        write_receipt(home, record)
        _restore(home, payload, expected_missing)
        _activate_initial(home, record, staged, asset)


def update_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--from",
        dest="source",
        metavar="SOURCE",
        help="Absolute local source path or a Git repository followed by @COMMIT",
    )
    parser.add_argument("--to", type=Path, metavar="DIRECTORY", help="Update this independent home")
    parser.add_argument(
        "--preview", "--dry-run", action="store_true", help="Inspect without activating"
    )
    parser.add_argument("--expect", metavar="SHA256", help="Require the exact preview identity")


def _update_source(value: str | None, saved: InstalledSource) -> InstalledSource:
    import re

    if value is None:
        return saved
    repository, separator, revision = value.rpartition("@")
    if separator and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
        return {"kind": "git", "repository": repository, "revision": revision}
    path = Path(value)
    require(path.is_absolute() and path.is_dir(), "Use an absolute source path or Git URL@COMMIT")
    return {"kind": "local", "path": str(path)}


def _read_settings(home: Path) -> InstalledSource:
    import yaml

    from factory.runtime.workflow_config import validate_installed_settings

    path = home / SETTINGS
    require(_regular(path), "Factory settings are missing")
    return validate_installed_settings(yaml.safe_load(path.read_bytes()))["source"]


def _check_update_settings(home: Path, method: Path, engine: Path) -> None:
    from factory import ocr
    from factory.database.provider import current_database
    from factory.integrations.contracts import load_card
    from factory.integrations.files import matches_pin, read_installation
    from factory.integrations.ocr import source_matches, validated_source
    from factory.locations import (
        DirectoryIdentity,
        Installation,
        _project_bindings,
        physical_checkout,
    )
    from factory.maintenance import CORE

    # The invoking launcher can still contain the previous schema. Validate the
    # selected installation with the staged candidate's own storage adapter.
    record = read_receipt(home)
    device, inode = record["directory"]
    target = Installation(
        DirectoryIdentity(path=str(home), device=device, inode=inode), engine, method, False
    )
    current_database().maintenance_uses(target, CORE | {"ocr"})
    if target.projects.is_dir():
        for binding in _project_bindings(target.projects):
            detail = f"Project checkout binding changed: {binding.local_id}. Restore the original checkout."
            try:
                checkout = physical_checkout(binding.checkout.root.directory)
            except (OSError, ValueError) as exc:
                raise ValueError(detail) from exc
            require(checkout == binding.checkout, detail)
    _read_settings(home)
    card = load_card(method / "integrations/ocr/integration.yaml")
    validated_source(card)
    require(
        source_matches(card, ocr.engine_release(engine)),
        "The candidate OCR card differs from its engine release",
    )
    state = read_installation(home / OCR_DIRECTORY)
    require(
        state is not None and matches_pin(card, state),
        "Candidate requires a different OCR pin. Restore matching pinned OCR before updating.",
    )


def _check_update_projects(installation: Installation) -> None:
    from factory.integrations import visibility
    from factory.locations import _project_bindings
    from factory.project.initialize import initialize

    for binding in _project_bindings(installation.projects):
        root = binding.checkout.root.directory
        control = installation.projects / binding.local_id
        try:
            preview = initialize(
                installation,
                argparse.Namespace(workspace=str(root), preview=True, id=None, trust=None),
            )
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"Candidate is incompatible with project {binding.local_id}: {exc}"
            ) from exc
        require(preview["local_id"] == binding.local_id, f"Project binding changed: {root}")
        states = preview.get("skills")
        require(isinstance(states, dict), f"Project profile is unavailable: {root}")
        assert isinstance(states, dict)
        receipts = [control / "skill-links.json", *control.glob("integration-*-skill-links.json")]
        for receipt in receipts:
            for name, owned in visibility.decode_receipt(
                receipt, visibility.receipt_bytes(receipt)
            ).items():
                path = root / name
                require(
                    visibility.identity(path) == owned
                    and (path / "SKILL.md").is_file()
                    and (receipt.name != "skill-links.json" or states.get(name) == "linked"),
                    f"Project {binding.local_id} cannot use registered skill: {path}",
                )


def update(home: Path, args: argparse.Namespace, *, as_json: bool) -> int:
    from bootstrap import TOOLS, UPDATE_PENDING, base_interpreter, clean_environment, update_python
    from factory.locations import DirectoryIdentity, Installation
    from factory.maintenance import CORE, activation, blockers, identity

    target = target_home(args.to if args.to is not None else home)
    for parent in target.parents:
        require(not (parent / RECEIPT).exists(), f"Installation target is nested within {parent}")
    require(
        not home.is_relative_to(target) or target == home, "Target contains the invoking Factory"
    )
    require(not (target / UPDATE_PENDING).exists(), f"Start {target / 'bin/factory'} to recover it")

    receipt_path = target / RECEIPT
    if not receipt_path.exists():
        require(target != home, "Invoking Factory receipt is missing")
        require(
            not target.exists() or next(target.iterdir(), None) is None,
            "Installation destination is not empty or owned",
        )
        source = _update_source(args.source, _read_settings(home))
        # Use the verified installed asset as an input to fresh first use. I4 verifies the pin again.
        emit(
            install(
                source,
                target,
                preview=args.preview,
                repair=False,
                asset=_verified_ocr(home).path,
                expected=args.expect,
            ),
            as_json=as_json,
        )
        return 0

    old = read_receipt(target)
    require(old["ready"], "Repair the selected installation before updating")
    source = _update_source(args.source, _read_settings(target))
    device, inode = old["directory"]
    installation = Installation(
        DirectoryIdentity(path=str(target), device=device, inode=inode),
        target / LOCAL_ENGINE,
        target / LOCAL_METHOD,
        False,
    )
    components = CORE | {"ocr"}
    with tempfile.TemporaryDirectory(prefix="factory-update-") as temporary:
        scratch = Path(temporary).resolve()
        with prepare_install_source(
            source, destination=target, owned_destination=installation.home, scratch=scratch
        ) as staged:
            staged.verify()
            payload = _payload(staged, base_interpreter())
            for name in ("bin/factory", "bin/factory.cmd", BASE_PYTHON):
                expected = old["files"][name]
                payload[name] = ((target / name).read_bytes(), expected.mode)
            files = _manifest(payload)
            changes = tuple(
                name
                for name in sorted(old["files"].keys() | files.keys())
                if old["files"].get(name) != files.get(name)
            )
            checks = tuple(target / name for name in sorted(old["files"].keys() | files.keys())) + (
                receipt_path,
                target / SETTINGS,
                target / ".venv",
                *(target / OCR_DIRECTORY / name for name in OCR_FILES),
            )
            before = identity(checks)
            settings_sha = hashlib.sha256((target / SETTINGS).read_bytes()).hexdigest()
            preview_id = hashlib.sha256(
                repr(
                    (
                        old["directory"],
                        old["origin"],
                        old["source_sha256"],
                        settings_sha,
                        staged.origin,
                        staged.sha256,
                    )
                ).encode()
            ).hexdigest()
            require(args.expect is None or args.expect == preview_id, "Update preview is stale")

            def check_target() -> None:
                require(read_receipt(target) == old, "Installation changed during preparation")
                require(not (target / UPDATE_PENDING).exists(), "Installation update is pending")
                require(not _missing(target, old["files"]), "Repair missing owned files first")
                for name in files.keys() - old["files"].keys():
                    require(
                        not _regular(target / name), f"Update would overwrite unowned file: {name}"
                    )
                require(
                    _key(target / ".venv") == old.get("environment"),
                    "Repair the selected virtual environment before updating",
                )
                _verified_ocr(target)

            checked = subprocess.run(
                update_python(
                    staged.root / ".factory/tooling",
                    TOOLS.parent / "site",
                    "_validate_updated_settings",
                    str(target),
                ),
                capture_output=True,
                text=True,
                env=clean_environment(),
                check=False,
            )
            require(
                checked.returncode == 0,
                checked.stdout.strip()
                or checked.stderr.strip()
                or "Candidate settings are incompatible",
            )

            check_target()
            waiting = blockers(installation, components)
            result: dict[str, object] = {
                "status": "preview" if args.preview else "updated",
                "home": str(target),
                "launcher": str(target / "bin/factory"),
                "source": asdict(staged.origin),
                "source_sha256": staged.sha256,
                "preview_sha256": preview_id,
                "changed": [name for name in changes if name in files],
                "removed": [name for name in changes if name not in files],
                "preserved": [str(SETTINGS), "projects/", "integrations/", "cache/"],
                "busy": [asdict(item) for item in waiting],
            }
            if args.preview:
                emit(result, as_json=as_json)
                return 0
            with activation(installation, components, checks, before):
                check_target()
                if (
                    changes
                    or old["origin"] != asdict(staged.origin)
                    or old["source_sha256"] != staged.sha256
                ):
                    _publish_update(target, old, staged, payload, files, changes)
                else:
                    result["status"] = "already current"
            emit(result, as_json=as_json)
            return 0


def _publish_update(
    home: Path,
    old: InstallRecord,
    staged: PreparedSource,
    payload: dict[str, tuple[bytes, int]],
    files: dict[str, OwnedFile],
    changes: tuple[str, ...],
) -> None:
    from bootstrap import (
        UPDATE_PENDING,
        _startup_lock,
        base_interpreter,
        clean_environment,
        finish_update,
        rollback_update,
    )

    pending = home / UPDATE_PENDING
    environment = home / ".venv"
    rebuild = "engine/requirements.txt" in changes
    new: InstallRecord = {
        **old,
        "origin": asdict(staged.origin),
        "source_sha256": staged.sha256,
        "files": files,
        "ready": False,
    }
    with tempfile.TemporaryDirectory(prefix=".update-stage-", dir=home) as temporary:
        stage = Path(temporary)
        publication = stage / "publish"
        publication.mkdir(mode=0o700)
        old_files = publication / "old"
        old_files.mkdir()
        _restore(
            old_files,
            {
                name: ((home / name).read_bytes(), old["files"][name].mode)
                for name in changes
                if name in old["files"]
            },
            tuple(name for name in changes if name in old["files"]),
        )
        shutil.copyfile(home / RECEIPT, publication / RECEIPT)
        shutil.copyfile(home / "engine/bootstrap.py", publication / "recovery.py")
        if rebuild:
            (publication / "new-venv").mkdir(mode=0o700)
            new["environment"] = _key(publication / "new-venv")
        next_files = publication / "next"
        next_files.mkdir()
        _restore(next_files, payload, tuple(name for name in changes if name in files))
        atomic_json(
            publication / "transaction.json",
            {
                "home": str(home),
                "directory": old["directory"],
                "journal": _key(publication),
                "next": {name: asdict(files[name]) if name in files else None for name in changes},
                "replacement_environment": new.get("environment") if rebuild else None,
            },
        )
        require(not pending.exists() and not pending.is_symlink(), "Another update is pending")
        publication.rename(pending)
        try:
            write_receipt(home, new)
            for name in changes:
                if name in files:
                    path = home / name
                    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                    os.replace(pending / "next" / name, path)
                else:
                    (home / name).unlink()
            if rebuild:
                environment.rename(pending / "old-venv")
                (pending / "new-venv").rename(environment)
                with _startup_lock(pending, "build.lock", exclusive=True) as lease:
                    subprocess.run(
                        [
                            str(base_interpreter()),
                            "-E",
                            "-s",
                            "-B",
                            "-S",
                            str(home / LOCAL_ENGINE / "bootstrap.py"),
                            "_prepare_updated_environment",
                            str(home),
                        ],
                        env=clean_environment(),
                        stdout=sys.stderr,
                        check=True,
                        pass_fds=(lease,),
                    )
            with _startup_lock(pending, "build.lock", exclusive=True) as lease:
                result = subprocess.run(
                    [str(home / "bin/factory"), "_update-health", str(lease), "--json"],
                    env=clean_environment(),
                    capture_output=True,
                    text=True,
                    check=False,
                    pass_fds=(lease,),
                )
            require(
                result.returncode == 0,
                result.stdout.strip() or result.stderr.strip() or "Candidate health check failed",
            )
            health = json.loads(result.stdout)["result"]
            require(
                health["home"] == str(home)
                and health["source_sha256"] == staged.sha256
                and health["executable"] == str(environment / "bin/python")
                and health["package"] == str(home / LOCAL_ENGINE / "factory"),
                "Candidate launcher did not verify the installed runtime",
            )
            new["ready"] = True
            write_receipt(home, new)
        except OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError:
            rollback_update(home)
            finish_update(home)
            raise
        finish_update(home)
