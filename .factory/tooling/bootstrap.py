#!/usr/bin/env python3
"""Prepare or use the factory-owned venv; setup is explicit, run is offline."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from itertools import takewhile
from pathlib import Path

if __name__ == "__main__" and sys.version_info[:2] != (3, 14):
    message = "Python 3.14 required. Select an installed Python 3.14 with FACTORY_SETUP_PYTHON."
    if "--json" in takewhile(lambda arg: arg != "--", sys.argv[1:]):
        print(
            json.dumps(
                {"ok": False, "error": {"code": "environment_not_ready", "message": message}}
            )
        )
        sys.exit(1)
    sys.exit("BLOCKED: " + message)

from typing import NotRequired, TypedDict

TOOLS = Path(__file__).resolve().parent
AGENTS = TOOLS.parent
ENV = AGENTS / ".venv"
MARKER = ENV / ".factory-ready.json"
REQUIREMENTS = TOOLS / "requirements.txt"
DEV_WHEELHOUSE = "runtime-wheels"
UPDATE_PENDING = ".update.pending"


class EnvironmentIdentity(TypedDict):
    requirements: str
    environment: str
    python: list[int]
    development: bool
    dev_requirements: NotRequired[str]


def interpreter(environment: Path = ENV, platform: str = os.name) -> Path:
    return environment / ("Scripts/python.exe" if platform == "nt" else "bin/python")


def clean_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if environ is None else environ)
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PIP_TARGET", "PIP_PREFIX", "PIP_USER"):
        env.pop(key, None)
    # Do not inherit pip configuration that can redirect installs outside the venv.
    env["PIP_CONFIG_FILE"] = os.devnull
    return env


def identity(
    development: bool = False, *, read_bytes: Callable[[Path], bytes] = Path.read_bytes
) -> EnvironmentIdentity:
    result: EnvironmentIdentity = {
        "requirements": hashlib.sha256(read_bytes(REQUIREMENTS)).hexdigest(),
        "environment": str(ENV),
        "python": list(sys.version_info[:3]),
        "development": development,
    }
    if development:
        result["dev_requirements"] = hashlib.sha256(
            read_bytes(TOOLS / "requirements-dev.txt")
        ).hexdigest()
    return result


def check_bundle(*, read_bytes: Callable[[Path], bytes] = Path.read_bytes) -> None:
    import sysconfig

    registration = Path(sysconfig.get_path("purelib")) / "factory-bundle.pth"
    if not registration.is_file() or read_bytes(registration).decode("ascii").replace(
        "\r\n", "\n"
    ) != bundle_site_line(TOOLS):
        raise RuntimeError("Factory package missing or from another bundle; rerun setup")
    expected = (TOOLS / "factory/__init__.py").resolve()
    origin = subprocess.check_output(
        [
            sys.executable,
            "-E",
            "-s",
            "-B",
            "-P",
            "-c",
            "import importlib.util,json; s=importlib.util.find_spec('factory'); print(json.dumps(s.origin if s else None))",
        ],
        text=True,
        env=clean_environment(),
    )
    origin = json.loads(origin)
    if not origin or Path(origin).resolve() != expected:
        raise RuntimeError("Factory package missing or from another bundle; rerun setup")


def bundle_site_line(bundle: Path) -> str:
    return f"import sys; sys.path.append({ascii(str(bundle.resolve()))})\n"


def check(*, read_bytes: Callable[[Path], bytes] = Path.read_bytes) -> None:
    if (AGENTS / ".venv.setup.lock").exists():
        raise RuntimeError("Python setup in progress; wait for it to finish")
    if sys.version_info[:2] != (3, 14):
        raise RuntimeError("Python 3.14 required; recreate the venv with Python 3.14")
    if (
        ENV.is_symlink()
        or Path(sys.prefix).resolve() != ENV.resolve()
        or sys.prefix == sys.base_prefix
    ):
        raise RuntimeError(
            "Use the project launcher at .factory/tooling/bin/cli (Windows: cli.cmd)"
        )
    marker = json.loads(read_bytes(MARKER).decode("utf-8")) if MARKER.is_file() else {}
    if not isinstance(marker, dict) or marker != identity(
        marker.get("development", False), read_bytes=read_bytes
    ):
        raise RuntimeError(f"Factory environment missing/stale/moved; run {LAUNCHER} setup")
    import yaml

    if not Path(yaml.__file__).resolve().is_relative_to(ENV.resolve()):
        raise RuntimeError("PyYAML must come from the factory venv")
    check_bundle(read_bytes=read_bytes)


def setup(
    development: bool = False,
    *,
    has_active_workflow: Callable[[Path], bool] | None = None,
    json_mode: bool = False,
) -> None:
    if sys.version_info[:2] != (3, 14):
        raise RuntimeError(
            "Python 3.14 required; install a supported Python using official OS instructions"
        )
    with environment_use(AGENTS, replacing=True, source=True):
        _setup_locked(development, has_active_workflow, json_mode=json_mode)


def _setup_locked(
    development: bool, has_active_workflow: Callable[[Path], bool] | None, *, json_mode: bool
) -> None:
    import venv

    if has_active_workflow is None:
        from factory.database.provider import current_database

        has_active_workflow = current_database().has_active_workflow
    if has_active_workflow(AGENTS):
        raise RuntimeError("Stop/archive the active workflow before changing Python dependencies")
    lock = AGENTS / ".venv.setup.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise RuntimeError(
            "Python setup already locked; inspect the owner before removing a stale lock"
        ) from exc
    os.close(fd)
    try:
        if ENV.is_symlink() or (ENV.exists() and not (ENV / "pyvenv.cfg").is_file()):
            raise RuntimeError("Refusing to replace a symlink or non-venv .factory/.venv")
        if MARKER.is_symlink():
            raise RuntimeError("Refusing symlink readiness marker")
        if ENV.exists():
            version = subprocess.check_output(
                [
                    str(interpreter()),
                    "-E",
                    "-s",
                    "-c",
                    "import sys; print(sys.version_info[:2] == (3, 14))",
                ],
                text=True,
                env=clean_environment(),
            ).strip()
            if version != "True":
                raise RuntimeError(
                    "Venv Python must be 3.14; recreate .factory/.venv with Python 3.14"
                )
        # Once setup starts, failure must not leave an old success marker.
        MARKER.unlink(missing_ok=True)
        if not ENV.exists():
            venv.EnvBuilder(with_pip=True, symlinks=os.name != "nt").create(ENV)
        python = interpreter()
        env = clean_environment()
        commands = [
            [
                str(python),
                "-E",
                "-s",
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-user",
                "--require-hashes",
                "-r",
                str(TOOLS / "requirements-dev.txt" if development else REQUIREMENTS),
            ],
            [str(python), "-E", "-s", "-m", "pip", "check"],
        ]
        site = json.loads(
            subprocess.check_output(
                [
                    str(python),
                    "-E",
                    "-s",
                    "-c",
                    "import json,sysconfig; print(json.dumps(sysconfig.get_path('purelib')))",
                ],
                text=True,
                env=env,
            )
        )
        (Path(site) / "factory-bundle.pth").write_text(bundle_site_line(TOOLS), encoding="ascii")
        for command in commands:
            subprocess.run(command, check=True, env=env, stdout=sys.stderr if json_mode else None)
        if development:
            _download_runtime_wheels(python, env, json_mode=json_mode)
        subprocess.run(
            [
                str(python),
                "-E",
                "-s",
                "-B",
                str(Path(__file__).resolve()),
                "_ready_dev" if development else "_ready",
            ],
            check=True,
            env=env,
            stdout=sys.stderr if json_mode else None,
        )
    finally:
        lock.unlink()


def _download_runtime_wheels(python: Path, env: Mapping[str, str], *, json_mode: bool) -> None:
    wheelhouse = ENV / DEV_WHEELHOUSE
    with tempfile.TemporaryDirectory(prefix=".runtime-wheels-", dir=ENV) as temporary:
        download = Path(temporary) / DEV_WHEELHOUSE
        subprocess.run(
            [
                str(python),
                "-E",
                "-s",
                "-m",
                "pip",
                "download",
                "--disable-pip-version-check",
                "--only-binary=:all:",
                "--require-hashes",
                "--dest",
                str(download),
                "-r",
                str(REQUIREMENTS),
            ],
            check=True,
            env=env,
            stdout=sys.stderr if json_mode else None,
        )
        if wheelhouse.exists():
            shutil.rmtree(wheelhouse)
        download.rename(wheelhouse)


def base_interpreter() -> Path:
    # CPython records the executable behind a venv; typeshed does not expose it.
    return Path(sys._base_executable).resolve(strict=True)  # type: ignore[attr-defined]


def prepare_environment(environment: Path, engine: Path, *, json_mode: bool) -> None:
    """Create a runtime-only environment where it will actually execute."""
    import venv

    from factory.runtime.workflow_core import atomic_json

    venv.EnvBuilder(with_pip=True, symlinks=os.name != "nt").create(environment)
    python = interpreter(environment)
    approved_pip = {
        "PIP_CONFIG_FILE",
        "PIP_FIND_LINKS",
        "PIP_NO_INDEX",
        "PIP_INDEX_URL",
        "PIP_EXTRA_INDEX_URL",
        "PIP_CERT",
    }
    env = {
        key: value
        for key, value in clean_environment().items()
        if not key.upper().startswith("PIP_") or key.upper() in approved_pip
    }
    # Pip parses FIND_LINKS as a list. Preserve a single local directory with spaces.
    if location := env.get("PIP_FIND_LINKS"):
        directory = Path(location)
        if directory.is_absolute() and directory.is_dir():
            env["PIP_FIND_LINKS"] = directory.as_uri()
    commands = (
        [
            "install",
            "--disable-pip-version-check",
            "--no-cache-dir",
            "--no-user",
            "--only-binary=:all:",
            "--require-hashes",
            "-r",
            str(engine / "requirements.txt"),
        ],
        ["check", "--disable-pip-version-check"],
    )
    for args in commands:
        subprocess.run(
            [str(python), "-I", "-B", "-m", "pip", *args],
            env=env,
            check=True,
            stdout=sys.stderr if json_mode else None,
        )
    probe = _probe_environment(environment)
    site = Path(probe["site"])
    (site / "factory-bundle.pth").write_text(bundle_site_line(engine), encoding="ascii")
    atomic_json(
        environment / ".factory-ready.json",
        {
            **probe,
            "requirements": hashlib.sha256((engine / "requirements.txt").read_bytes()).hexdigest(),
            "interpreter": str(python.resolve(strict=True)),
        },
    )


class InstalledProbe(TypedDict):
    environment: str
    python: list[int]
    site: str


def _probe_environment(environment: Path) -> InstalledProbe:
    result = subprocess.check_output(
        [
            str(interpreter(environment)),
            "-I",
            "-B",
            "-S",
            "-c",
            "import json,sys,sysconfig; print(json.dumps(dict(environment=sys.prefix,"
            "python=list(sys.version_info[:3]),site=sysconfig.get_path('purelib'))))",
        ],
        text=True,
        env=clean_environment(),
    )
    payload = json.loads(result)
    return InstalledProbe(
        environment=payload["environment"], python=payload["python"], site=payload["site"]
    )


def installed_environment(home: Path) -> Path:
    """Check the installed interpreter and import search path before running the CLI."""
    from importlib.machinery import PathFinder

    from factory.installation import BASE_PYTHON, _regular
    from factory.runtime.workflow_core import require

    engine = home / "engine"
    environment = home / ".venv"
    python = interpreter(environment)
    marker = environment / ".factory-ready.json"
    selected = home / BASE_PYTHON
    require(
        _regular(marker) and _regular(selected), "Missing installed Factory environment witness"
    )
    record = json.loads(marker.read_bytes())
    base = Path(selected.read_text(encoding="utf-8").removesuffix("\n"))
    require(
        environment.resolve() == environment
        and record["environment"] == str(environment)
        and python.resolve(strict=True) == base
        and record["interpreter"] == str(base),
        "Factory environment is moved or uses a foreign interpreter",
    )
    configuration = environment / "pyvenv.cfg"
    require(
        _regular(configuration)
        and [
            line.split("=", 1)[1].strip().lower()
            for line in configuration.read_text(encoding="utf-8").splitlines()
            if line.split("=", 1)[0].strip().lower() == "include-system-site-packages"
            and "=" in line
        ]
        == ["false"],
        "Installed Factory cannot include system site-packages",
    )
    probe = _probe_environment(environment)
    site = Path(probe["site"])
    require(
        probe["environment"] == str(environment)
        and probe["python"][:2] == [3, 14]
        and probe["python"] == record["python"]
        and probe["site"] == record["site"]
        and site.is_relative_to(environment)
        and site.resolve() == site,
        "Factory interpreter did not open the selected environment",
    )
    requirements = hashlib.sha256((engine / "requirements.txt").read_bytes()).hexdigest()
    require(
        requirements == record["requirements"], "Installed Factory runtime requirements changed"
    )
    registration = site / "factory-bundle.pth"
    require(
        _regular(registration)
        and registration.read_text(encoding="ascii") == bundle_site_line(engine),
        "Factory registration must point to the selected engine",
    )
    require(set(site.glob("*.pth")) == {registration}, "Unexpected .pth in the Factory environment")
    for module in ("factory", "sitecustomize", "usercustomize"):
        require(
            PathFinder.find_spec(module, [str(site)]) is None,
            f"Foreign module in Factory environment: {module}",
        )
    for module, expected in {"factory": engine, "yaml": site, "pydantic": site}.items():
        specification = PathFinder.find_spec(module, [str(expected)])
        original = expected / module / "__init__.py"
        require(
            specification is not None
            and specification.origin == str(original)
            and _regular(original),
            f"Factory runtime import is missing or from another location: {module}",
        )
    require(_regular(engine / "factory/cli.py"), "Installed Factory CLI is missing")
    return python


def installation_entry(args: list[str], *, as_json: bool) -> int:
    from shlex import quote

    from factory.cli_help import installation_parser
    from factory.installation import emit, install, target_home

    with output_mode(as_json):
        parsed = installation_parser().parse_args(args)
    home = target_home(parsed.to)
    asset = parsed.ocr_asset.absolute() if parsed.ocr_asset is not None else None
    result = install(
        {"kind": "local", "path": str(AGENTS.parent)},
        home,
        preview=parsed.preview,
        repair=parsed.repair,
        asset=asset,
    )
    if not as_json:
        result["launcher"] = quote(str(result["launcher"]))
    emit(result, as_json=as_json)
    return 0


def _installation_step(args: list[str]) -> int:
    from factory.install_source import OwnedFile, PreparedSource, SourceOrigin
    from factory.installation import finalize, repair_ready

    operation, home, *inputs = args
    if operation == "_finalize_install":
        origin, asset = inputs
        finalize(Path(home), SourceOrigin(**json.loads(origin)), Path(asset) if asset else None)
    else:
        root, origin, inventory, missing, asset = inputs
        staged = PreparedSource(
            Path(root),
            SourceOrigin(**json.loads(origin)),
            tuple(OwnedFile(**entry) for entry in json.loads(Path(inventory).read_bytes())),
        )
        staged.verify()
        repair_ready(Path(home), staged, tuple(json.loads(missing)), Path(asset) if asset else None)
    return 0


def run_installed(home: Path, args: list[str]) -> int:
    from factory.installation import SETTINGS, _key, _regular, read_receipt
    from factory.runtime.workflow_core import require

    with environment_use(home):
        record = read_receipt(home)
        require(record["ready"], "Factory installation is incomplete")
        require(_regular(home / SETTINGS), "Factory settings are missing")
        python = installed_environment(home)
        require(
            record.get("environment") == _key(home / ".venv"),
            "Factory environment directory changed",
        )
        return subprocess.run(
            [str(python), "-I", "-B", "-m", "factory.cli", "--_factory-home", str(home), *args],
            env=clean_environment(),
            check=False,
        ).returncode


def _cli_args(args: list[str]) -> list[str]:
    """Recover Windows arguments that cmd.exe would expand or split."""
    if not args or args[0] != "--argv-base64":
        return args
    if len(args) < 2:
        raise ValueError("Missing encoded launcher arguments")
    token = args[1]
    payload = json.loads(base64.b64decode(token + "=" * (-len(token) % 4), b"-_", validate=True))
    if not isinstance(payload, list) or not all(
        isinstance(arg, str) and "\x00" not in arg for arg in payload
    ):
        raise ValueError("Invalid encoded launcher arguments")
    return [*payload, *args[2:]]


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    # The platform launcher forwards the original argv, including leading flags.
    if args[:1] == ["--json"]:
        while args[:1] == ["--json"]:
            args.pop(0)
        args.insert(1, "--json")
    installed_home = None
    if len(args) >= 2 and args[0] == "_installed":
        installed_home = Path(args[1])
        args = _cli_args(args[2:])
    as_json = json_requested(args)
    try:
        if installed_home is not None:
            return run_installed(installed_home, args)
        if args[:1] == ["install"]:
            return installation_entry(args[1:], as_json=as_json)
        if args and args[0] in {"_finalize_install", "_repair_install"}:
            return _installation_step(args)
        if args and args[0] == "setup":
            from factory.cli_help import setup_parser

            with output_mode(as_json):
                setup_parser().parse_args(args[1:])
            setup(json_mode=as_json)
            if as_json:
                emit_json(
                    {
                        "ok": True,
                        "result": {
                            "environment": str(ENV),
                            "python": str(interpreter()),
                            "development": False,
                        },
                    }
                )
            else:
                print(f"Factory Python ready. Run `{LAUNCHER} help agents`.")
            return 0
        if args == ["_setup_dev"]:
            setup(development=True)
            return 0
        if args in (["_ready"], ["_ready_dev"]):
            if (
                ENV.is_symlink()
                or MARKER.is_symlink()
                or Path(sys.prefix).resolve() != ENV.resolve()
                or sys.prefix == sys.base_prefix
            ):
                raise RuntimeError("Readiness requires the project venv")
            import yaml

            if sys.version_info[:2] != (3, 14):
                raise RuntimeError(
                    "Venv Python must be 3.14; recreate .factory/.venv with Python 3.14"
                )
            if not Path(yaml.__file__).resolve().is_relative_to(ENV.resolve()):
                raise RuntimeError("PyYAML must be installed in the factory venv")
            check_bundle()
            MARKER.write_text(json.dumps(identity(args == ["_ready_dev"])) + "\n", encoding="utf-8")
            # Setup still owns its lock; ordinary run/check is blocked until release.
            return 0
        if args and args[0] == "cli":
            forwarded = _cli_args(args[1:])
            as_json = json_requested(forwarded)
            with environment_use(AGENTS, source=True):
                check()
                return subprocess.run(
                    [sys.executable, "-E", "-s", "-B", "-P", "-m", "factory.cli", *forwarded],
                    env=clean_environment(),
                    check=False,
                ).returncode
        raise RuntimeError(f"Run the project launcher at {LAUNCHER}")
    except (
        OSError,
        ValueError,
        RuntimeError,
        ImportError,
        KeyError,
        TypeError,
        subprocess.CalledProcessError,
    ) as exc:
        installing = args[:1] == ["install"]
        if installed_home is not None or installing:
            next_action = (
                "Use the original downloaded launcher: cli install --help or cli install --repair."
            )
        else:
            next_action = f"Run {LAUNCHER} setup --help from the project root for setup options."
        if as_json:
            code = "environment_not_ready"
            if installing or args[:1] == ["setup"]:
                code = "install_failed" if installing else "setup_failed"
            emit_error(code, str(exc), next_action=next_action)
            return 1
        print(f"BLOCKED: {exc}\n{next_action}", file=sys.stderr)
        return 1


@contextmanager
def _startup_lock(home: Path, name: str, *, exclusive: bool) -> Iterator[int]:
    import fcntl

    path = home / name
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "rb+") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Unsafe activation lock: {path}")
        fcntl.flock(
            stream.fileno(), (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
        )
        yield stream.fileno()


def _directory_key(path: Path) -> list[int]:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or path.resolve() != path:
        raise ValueError(f"Unexpected update directory: {path}")
    return [info.st_dev, info.st_ino]


def _update_bytes(path: Path) -> bytes:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o022
        or path.resolve() != path
    ):
        raise ValueError(f"Unknown update ownership: {path}")
    return path.read_bytes()


def _update_matches(path: Path, entry: dict[str, object] | None) -> bool:
    if entry is None:
        return not path.exists() and not path.is_symlink()
    try:
        content = _update_bytes(path)
    except FileNotFoundError:
        return False
    return (
        hashlib.sha256(content).hexdigest() == entry["sha256"]
        and stat.S_IMODE(path.lstat().st_mode) == entry["mode"]
    )


def rollback_update(home: Path) -> None:
    """Recover only witnessed owned bytes. This path runs without target package imports."""
    pending = home / UPDATE_PENDING
    journal = json.loads(_update_bytes(pending / "transaction.json"))
    original_receipt = _update_bytes(pending / "installation.json")
    old = json.loads(original_receipt)
    if (
        journal["home"] != str(home)
        or old["home"] != str(home)
        or _directory_key(home) != journal["directory"]
        or old["directory"] != journal["directory"]
        or _directory_key(pending) != journal["journal"]
    ):
        raise ValueError(f"Unknown update ownership. Reconcile {pending} before retrying.")

    # Check all witnesses before restoring or removing any path.
    entries = journal["next"]
    for name, newer in entries.items():
        relative = Path(name)
        if (
            not relative.parts
            or relative.is_absolute()
            or ".." in relative.parts
            or relative.parts[0] not in {"bin", "engine", "factories"}
            or name == "factories/current/factory.yaml"
        ):
            raise ValueError(f"Unsafe update recovery entry: {name}")
        previous = old["files"].get(name)
        path = home / relative
        if (
            path.resolve() != path
            or (previous is not None and not _update_matches(pending / "old" / relative, previous))
            or (not _update_matches(path, previous) and not _update_matches(path, newer))
        ):
            raise ValueError(f"Unknown update ownership at {path}. Reconcile {pending}.")

    environment = home / ".venv"
    backup = pending / "old-venv"
    live = _directory_key(environment) if environment.exists() or environment.is_symlink() else None
    archived = _directory_key(backup) if backup.exists() or backup.is_symlink() else None
    was = old["environment"]
    replacement = journal["replacement_environment"]
    if archived is not None:
        if replacement is None or archived != was or live not in (None, replacement):
            raise ValueError(f"Unknown virtual environment ownership. Reconcile {pending}.")
    elif live != was:
        raise ValueError(f"Missing original virtual environment. Reconcile {pending}.")

    for name in entries:
        path = home / name
        previous = old["files"].get(name)
        if _update_matches(path, previous):
            continue
        if previous is None:
            path.unlink()
        else:
            path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            _put_update_bytes(
                pending, path, _update_bytes(pending / "old" / name), previous["mode"]
            )
    if archived is not None:
        if live == replacement:
            shutil.rmtree(environment)
        backup.rename(environment)
    _put_update_bytes(pending, home / "installation.json", original_receipt, 0o600)


def _put_update_bytes(scratch: Path, target: Path, contents: bytes, mode: int) -> None:
    fd, temporary = tempfile.mkstemp(dir=scratch, prefix="restore-")
    with os.fdopen(fd, "wb") as output:
        output.write(contents)
        os.fchmod(output.fileno(), mode)
    os.replace(temporary, target)


def finish_update(home: Path) -> None:
    # One rename opens admission. Leftover private staging after a crash cannot affect it.
    with tempfile.TemporaryDirectory(dir=home, prefix=".update-retired-") as directory:
        (home / UPDATE_PENDING).rename(Path(directory) / "owned")


def _installed_update(home: Path, args: list[str]) -> int:
    """Stage an independent copy before releasing the invoking runtime lease."""
    from factory.cli_help import update_parser
    from factory.installation import _key, _missing, read_receipt
    from factory.runtime.workflow_core import require

    requested = json_requested(args)
    with output_mode(requested):
        update_parser().parse_args(args)
    with tempfile.TemporaryDirectory(prefix="factory-activate-") as directory:
        support = Path(directory)
        engine = support / "engine"
        with environment_use(home):
            record = read_receipt(home)
            require(record["ready"], "Repair the invoking installation before updating")
            require(not _missing(home, record["files"]), "Repair the invoking installation first")
            python = installed_environment(home)
            require(
                _key(home / ".venv") == record.get("environment"), "Environment identity changed"
            )
            for name in record["files"]:
                source = Path(name)
                if source.is_relative_to("engine"):
                    target = support / source
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(home / source, target)
            site = Path(_probe_environment(home / ".venv")["site"])
            assert python == interpreter(home / ".venv")
            # The base interpreter opens only copied dependencies; startup hooks stay disabled.
            shutil.copytree(
                site, support / "site", ignore=shutil.ignore_patterns("*.pth", "__pycache__")
            )
        return subprocess.run(
            update_python(engine, support / "site", "_update_install", str(home), *args),
            env=clean_environment(),
            check=False,
            umask=0o077,
        ).returncode


def update_python(engine: Path, site: Path, *args: str) -> list[str]:
    return [
        str(base_interpreter()),
        "-E",
        "-s",
        "-B",
        "-S",
        "-c",
        "import runpy,sys; sys.path[:0]=sys.argv[1:3]; "
        "del sys.argv[:3]; runpy.run_path(sys.argv[0], run_name='__main__')",
        str(engine),
        str(site),
        str(engine / "bootstrap.py"),
        *args,
    ]


def _installed_health(home: Path, lease: int) -> int:
    import fcntl

    from factory.installation import _key, read_receipt
    from factory.runtime.workflow_core import require

    pending = home / UPDATE_PENDING
    require(pending.is_dir(), "No update health check is pending")
    lock = pending / "build.lock"
    require(
        lock.resolve() == lock and os.path.samestat(lock.stat(), os.fstat(lease)),
        "The update health check needs the pending activation lease",
    )
    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
    require(
        read_receipt(home).get("environment") == _key(home / ".venv"),
        "Candidate environment directory changed",
    )
    python = str(installed_environment(home))
    # Exec keeps the same leased process alive through project health and real doctor.
    os.set_inheritable(lease, True)
    os.execve(
        python,
        [
            python,
            "-I",
            "-B",
            str(TOOLS / "bootstrap.py"),
            "_check_updated_projects",
            str(home),
            "--json",
        ],
        clean_environment(),
    )


def _start_installed(home: Path, args: list[str], lease: ExitStack) -> None:
    if _cli_args(args[2:])[:1] == ["_update-health"]:
        return
    pending = home / UPDATE_PENDING
    if args[0] == "_recover-update" or pending.exists() or pending.is_symlink():
        with (
            _startup_lock(home, "installation.lock", exclusive=True),
            _startup_lock(home, ".environment.use.lock", exclusive=True),
        ):
            if pending.exists() or pending.is_symlink():
                with _startup_lock(pending, "build.lock", exclusive=True):
                    rollback_update(home)
                    finish_update(home)
        # Rollback may have restored this very bootstrap and launcher.
        launcher = home / "bin/factory"
        os.execv(str(launcher), [str(launcher), *args[2:]])
    lease.enter_context(_startup_lock(home, ".environment.use.lock", exclusive=False))
    if pending.exists() or pending.is_symlink():
        raise ValueError("An update was interrupted. Retry to recover the original installation.")


def _startup_error(args: list[str], exc: Exception) -> int:
    message = str(exc)
    if isinstance(exc, BlockingIOError):
        message = "Factory activation is in progress. Retry after it finishes."
    if "--json" in takewhile(lambda arg: arg != "--", args):
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": {
                        "code": "update_failed"
                        if args[:1] == ["update"]
                        else "environment_not_ready",
                        "message": message,
                    },
                }
            )
        )
    else:
        print(f"BLOCKED: {message}", file=sys.stderr)
    return 1


# The outer lease is held before the launcher imports replaceable engine code.
_startup_lease = ExitStack()
_startup_args = sys.argv[1:]
if (
    __name__ == "__main__"
    and len(_startup_args) >= 2
    and _startup_args[0] in {"_installed", "_recover-update"}
):
    try:
        _start_installed(Path(_startup_args[1]), _startup_args, _startup_lease)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        _startup_lease.close()
        sys.exit(_startup_error(_cli_args(_startup_args[2:]), exc))

from factory.cli_output import (  # noqa: E402
    LAUNCHER,
    configure_process_io,
    emit_error,
    emit_json,
    json_requested,
    output_mode,
)
from factory.maintenance import environment_use  # noqa: E402


def _update_step(args: list[str]) -> int:
    try:
        if args[:1] == ["_prepare_updated_environment"]:
            home = Path(args[1])
            prepare_environment(home / ".venv", home / "engine", json_mode=True)
            return 0
        if args[:1] == ["_check_updated_projects"]:
            from factory import cli
            from factory.installation import _check_update_projects
            from factory.locations import Installation

            home = Path(args[1])
            _check_update_projects(
                Installation.installed(home, cli_file=home / "engine/factory/cli.py")
            )
            return cli.main(["doctor", "--json"], installation_home=home)
        if args[:1] == ["_validate_updated_settings"]:
            from factory.installation import _check_update_settings

            _check_update_settings(Path(args[1]), TOOLS.parent, TOOLS)
            return 0
        if args and args[0] == "_update_install":
            from factory.cli_help import update_parser
            from factory.installation import update

            as_json = json_requested(args)
            with output_mode(as_json):
                parsed = update_parser().parse_args(args[2:])
            return update(Path(args[1]), parsed, as_json=as_json)
    except (
        OSError,
        ValueError,
        RuntimeError,
        ImportError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        return _startup_error(["update", *args[1:]], exc)
    raise ValueError("Unknown update step")


def _entrypoint() -> int:
    args = sys.argv[1:]
    if len(args) < 2 or args[0] != "_installed":
        configure_process_io(args)
        if args and args[0] in {
            "_prepare_updated_environment",
            "_check_updated_projects",
            "_validate_updated_settings",
            "_update_install",
        }:
            return _update_step(args)
        return main()
    home = Path(args[1])
    forwarded = _cli_args(args[2:])
    configure_process_io(forwarded)
    try:
        if forwarded[:1] == ["_update-health"]:
            return _installed_health(home, int(forwarded[1]))
        if forwarded[:1] == ["update"]:
            _startup_lease.close()
            return _installed_update(home, forwarded[1:])
        return main()
    except (
        OSError,
        ValueError,
        RuntimeError,
        ImportError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        return _startup_error(forwarded, exc)


if __name__ == "__main__":
    with _startup_lease:
        sys.exit(_entrypoint())
