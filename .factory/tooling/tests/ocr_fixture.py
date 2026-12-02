"""Provision play-through fixtures from the development installation's pinned OCR."""

from functools import lru_cache
from pathlib import Path
from shutil import copy2

from factory.ocr import OcrError, expected_ocr, resolve_ocr
from factory.paths import FACTORY_ROOT


@lru_cache(maxsize=1)
def source() -> Path:
    try:
        return resolve_ocr(FACTORY_ROOT.parent).path
    except OcrError as exc:
        raise RuntimeError(f"Review integration fixtures need `cli ocr install`: {exc}") from exc


def provision(root: Path) -> Path:
    binary = expected_ocr(root).path
    binary.parent.mkdir(parents=True, exist_ok=True)
    copy2(source(), binary)
    return binary
