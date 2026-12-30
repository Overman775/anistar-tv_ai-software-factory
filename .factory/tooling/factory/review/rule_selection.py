"""Resolve Review instructions with the pinned local OCR delegate."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast

from factory.ocr import OcrInstallation, git_executable, isolated_environment
from factory.project.profile_io import fingerprint, parse_yaml
from factory.review.path_policy import Reader, checked_glob
from factory.review.protocol.contracts import valid_scope_path
from factory.runtime.commands.boundary import capture_project_command

RULE_FILE = "review-rules.yaml"
LAYERS = ("ocr", "factory", "project")
Layer = Literal["ocr", "factory", "project"]
Side = Literal["old", "new"]


@dataclass(frozen=True)
class Entry:
    pattern: str
    source: str
    text: str


@dataclass(frozen=True)
class RuleMap:
    source: str
    version: str | None
    entries: tuple[Entry, ...] = ()


@dataclass(frozen=True)
class FileSide:
    path: str
    side: Side
    content: bytes | None


@dataclass(frozen=True)
class Rule:
    layer: Layer
    pattern: str
    source: str
    text: str


def load_map(read: Reader, map_path: str) -> RuleMap:
    try:
        raw = read(map_path)
        if raw is None:
            return RuleMap(map_path, None)
        data = parse_yaml(raw)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{map_path}: {exc}") from None
    if not isinstance(data, dict) or set(data) != {"rules"} or not isinstance(data["rules"], list):
        raise ValueError(f"{map_path}: expected rules: [{{paths, file}}]")
    directory = PurePosixPath(map_path).parent
    records = []
    for index, record in enumerate(data["rules"], 1):
        location = f"{map_path}: rules[{index}]"
        if not isinstance(record, dict) or set(record) != {"paths", "file"}:
            raise ValueError(f"{location}: expected paths and file")
        path, globs = record["file"], record["paths"]
        if not (
            isinstance(path, str)
            and valid_scope_path(path)
            and "\\" not in path
            and "\0" not in path
            and path.startswith("instructions/")
            and PurePosixPath(path).suffix.lower() in {".md", ".markdown"}
        ):
            raise ValueError(f"{location}: expected a Markdown path inside instructions/: {path!r}")
        if not isinstance(globs, list) or not globs:
            raise ValueError(f"{location}: paths must be a nonempty list")
        for glob_index, pattern in enumerate(globs, 1):
            checked_glob(pattern, f"{location}.paths[{glob_index}]")
        records.append((location, str(directory / path), globs))

    contents: dict[str, str] = {}
    entries: list[Entry] = []
    for location, path, globs in records:
        if path not in contents:
            try:
                content = read(path)
                if content is None or not (text := content.decode("utf-8")).strip() or "\0" in text:
                    raise ValueError("missing or empty Markdown instruction")
            except (OSError, ValueError) as exc:
                raise ValueError(f"{location}: {path}: {exc}") from None
            contents[path] = text
        text = contents[path]
        if "\n" not in text:
            text += "\n"
        entries.extend(Entry(pattern, path, text) for pattern in globs)
    return RuleMap(
        map_path,
        fingerprint({"map": sha256(raw).hexdigest(), "instructions": contents}),
        tuple(entries),
    )


def decode(
    raw: bytes, schema: str, paths: Sequence[str], layer: Layer, entries: Sequence[Entry]
) -> dict[str, Rule | None]:
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("schema_version") != schema:
        raise ValueError(f"OCR delegate response does not use schema {schema}")
    groups = data.get("groups")
    if not isinstance(groups, list):
        raise ValueError("OCR delegate response has no groups")
    rules: dict[str, Rule | None] = {}
    expected = set(paths)
    indexed: dict[str, Entry] = {}
    for configured in entries:
        indexed.setdefault(configured.pattern, configured)
    for group in groups:
        if not isinstance(group, dict):
            raise ValueError("OCR delegate response has an invalid group")
        source, pattern, files, text = (
            group.get(key) for key in ("source", "pattern", "files", "rule")
        )
        if not (
            isinstance(pattern, str)
            and pattern.strip()
            and isinstance(text, str)
            and text.strip()
            and isinstance(files, list)
            and files
        ):
            raise ValueError("OCR delegate response has an invalid group")
        if source == "system":
            rule = Rule(layer, pattern, "built-in", text) if layer == "ocr" else None
        elif source == "custom" and layer != "ocr":
            entry = indexed.get(pattern)
            if entry is None or entry.text != text:
                raise ValueError(f"OCR delegate returned unrecognized {layer} rule: {pattern}")
            rule = Rule(layer, pattern, entry.source, text)
        else:
            raise ValueError(f"OCR delegate returned an unexpected source for {layer}: {source!r}")
        for path in files:
            if not isinstance(path, str) or path not in expected or path in rules:
                raise ValueError("OCR delegate returned an unexpected or duplicate path")
            rules[path] = rule
    if rules.keys() != expected:
        raise ValueError("OCR delegate response did not cover every requested path")
    return rules


def batches(sides: Sequence[FileSide]) -> list[list[FileSide]]:
    # Put distinct paths and identical versions into the same Git context. Split
    # differing bytes or path/file conflicts between candidate sides.
    result: list[list[FileSide]] = []
    contexts: list[dict[str, bytes | None]] = []
    for item in sides:
        for batch, versions in zip(result, contexts, strict=True):
            existing = versions.get(item.path, item.content)
            conflict = item.path.lower().endswith(".m") and any(
                path.lower().endswith(".m")
                and (
                    path.casefold().startswith(item.path.casefold() + "/")
                    or item.path.casefold().startswith(path.casefold() + "/")
                    or path != item.path
                    and path.casefold() == item.path.casefold()
                )
                for path in versions
            )
            if existing == item.content and not conflict:
                batch.append(item)
                versions[item.path] = item.content
                break
        else:
            result.append([item])
            contexts.append({item.path: item.content})
    return result


def path_chunks(paths: Sequence[str], limit: int) -> list[list[str]]:
    result: list[list[str]] = [[]]
    size = 0
    for path in paths:
        cost = len(path.encode("utf-8")) + 8
        if size and size + cost > limit:
            result.append([])
            size = 0
        result[-1].append(path)
        size += cost
    return result


def _execute(
    argv: list[str], repo: Path, env: dict[str, str], *, ocr_context: Path | None = None
) -> bytes:
    try:
        process = capture_project_command(
            argv,
            repo,
            env=env,
            project_root=Path.cwd().resolve(),
            timeout=60,
            output_limit=8_000_000,
            ocr_context=ocr_context,
        )
    except OSError as exc:
        raise ValueError(f"OCR rule context command failed: {exc}") from None
    if process.returncode:
        reason = (process.stderr or process.stdout).strip()
        detail = f": {reason[:1000]}" if reason else ""
        raise ValueError(f"OCR rule context command failed (exit {process.returncode}){detail}")
    return process.stdout.encode()


def _prepare_file(repo: Path, path: str, content: bytes | None) -> None:
    posix = PurePosixPath(path)
    if not (
        valid_scope_path(path)
        and path != "."
        and "\\" not in path
        and "\0" not in path
        and all(part.casefold() != ".git" for part in posix.parts)
    ):
        raise ValueError(f"Invalid path for OCR selection: {path}")
    # At the pinned OCR revision only .m consults the file's bytes.
    if content is not None and path.lower().endswith(".m"):
        file = repo.joinpath(*posix.parts)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)


def _expose_detached_ocr_inputs(folder: Path, repo: Path) -> None:
    from factory.isolated_runs.linux_supervisor import DOCKER_WORKER_ID

    entries = [folder, repo, *repo.rglob("*")]
    mapping = folder / "rules.json"
    if mapping.is_file():
        entries.append(mapping)
    for path in entries:
        info = path.lstat()
        if info.st_uid != os.geteuid() or not (
            stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)
        ):
            raise ValueError("Detached OCR inputs require controller-owned files and directories")
        os.chown(path, -1, DOCKER_WORKER_ID)
        path.chmod(0o750 if stat.S_ISDIR(info.st_mode) else 0o640)


def resolve(
    installation: OcrInstallation,
    sides: Sequence[FileSide],
    maps: Sequence[tuple[Layer, Callable[[], RuleMap]]],
    *,
    allow_partial: bool = False,
) -> dict[str, Any]:
    from factory.project.profile_io import detached_config_project

    detached = detached_config_project(Path.cwd()) is not None
    matches: dict[tuple[str, Side], list[Rule]] = {(item.path, item.side): [] for item in sides}
    versions: dict[str, dict[str, str | None]] = {}
    errors = {}
    grouped = batches(sides)
    passes = 0
    for layer, read in maps:
        try:
            rules = read() if layer != "ocr" else RuleMap("built-in", installation.version)
            versions[layer] = {"source": rules.source, "version": rules.version}
            if layer != "ocr" and not rules.entries:
                continue
            for batch in grouped:
                with tempfile.TemporaryDirectory(
                    prefix="factory-ocr-rule-", dir="/tmp" if detached else None
                ) as temporary:
                    folder = Path(temporary)
                    repo, home = folder / "repo", folder / "home"
                    repo.mkdir()
                    home.mkdir()
                    env = isolated_environment(home)
                    subprocess.run(
                        [git_executable(env["PATH"]), "init", "--quiet", "--template="],
                        cwd=repo,
                        env=env,
                        capture_output=True,
                        timeout=60,
                        check=True,
                    )
                    files = {item.path: item.content for item in batch}
                    for path, content in files.items():
                        _prepare_file(repo, path, content)
                    args = [str(installation.path), "delegate", "rule", "--format", "json"]
                    if rules.entries:
                        mapping = folder / "rules.json"
                        mapping.write_text(
                            json.dumps(
                                {
                                    "rules": [
                                        {"path": entry.pattern, "rule": entry.text}
                                        for entry in rules.entries
                                    ]
                                },
                                ensure_ascii=False,
                            ),
                            encoding="utf-8",
                        )
                        args.extend(["--rule", str(mapping)])
                    if detached:
                        _expose_detached_ocr_inputs(folder, repo)
                    selected = {}
                    limit = 12_000 if installation.platform.startswith("windows") else 96_000
                    for paths in path_chunks(list(files), limit):
                        passes += 1
                        response = _execute(
                            [*args, "--", *paths],
                            repo,
                            env,
                            ocr_context=folder if detached else None,
                        )
                        selected.update(
                            decode(
                                response, installation.schema_version, paths, layer, rules.entries
                            )
                        )
                    for item in batch:
                        if rule := selected[item.path]:
                            matches[item.path, item.side].append(rule)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            if not allow_partial:
                raise ValueError(f"{layer}: {exc}") from None
            errors[layer] = str(exc)
            for items in matches.values():
                items[:] = [rule for rule in items if rule.layer != layer]
    text: dict[str, str] = {}
    links = []
    for (path, side), applied in matches.items():
        for rule in applied:
            data = asdict(rule)
            rule_text = cast(str, data.pop("text"))
            identifier = sha256(rule_text.encode()).hexdigest()
            text.setdefault(identifier, rule_text)
            links.append({"path": path, "side": side, **data, "text_sha256": identifier})
    return {
        "binary": {
            "version": installation.version,
            "sha256": installation.sha256,
            "schema_version": installation.schema_version,
            "platform": installation.platform,
        },
        "layers": versions,
        "matches": links,
        "texts": text,
        "calls": passes,
        "errors": errors,
    }
