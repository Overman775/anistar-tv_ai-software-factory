"""Provision play-through fixtures from the development installation's pinned OCR."""

from functools import lru_cache
from pathlib import Path
from shutil import copy2

from factory.ocr import OcrError, installed_directory, resolve_ocr
from factory.paths import FACTORY_ROOT


@lru_cache(maxsize=1)
def source() -> Path:
    try:
        return resolve_ocr(FACTORY_ROOT.parent).path
    except OcrError as exc:
        raise RuntimeError(
            f"Review integration fixtures need `cli integrations install ocr`: {exc}"
        ) from exc


def provision(root: Path) -> Path:
    path = source()
    binary = installed_directory(root) / path.name
    binary.parent.mkdir(parents=True, exist_ok=True)
    copy2(path, binary)
    copy2(path.with_name("release.json"), binary.with_name("release.json"))
    return binary
