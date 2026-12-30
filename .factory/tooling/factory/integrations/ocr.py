"""Open Code Review adapter for the local integration installer."""

import json
import re
from pathlib import Path

from factory import ocr
from factory.integrations.contracts import Backend, Card, Edit, IntegrationError, Source
from factory.integrations.sources import fetch, latest, tags

REPOSITORY = "https://github.com/alibaba/open-code-review"
RELEASE_INVENTORY = "https://api.github.com/repos/alibaba/open-code-review/releases?per_page=100"
ASSET = re.compile(r"([a-f0-9]{64})\s+\*?opencodereview-([a-z0-9]+-[a-z0-9]+)(?:\.exe)?")


def source_matches(card: Card, release: ocr.OcrRelease) -> bool:
    return (card.source.version, card.source.commit) == (release.version, release.commit)


def validated_source(card: Card) -> None:
    source = card.source
    if source.repository != REPOSITORY or source.package or card.skill or not source.version:
        raise IntegrationError(
            "ocr_card",
            "The OCR card requires the official repository, a release tag and its full commit.",
        )


def upstream_release(source: Source, previous: ocr.OcrRelease) -> ocr.OcrRelease:
    assert source.version and source.commit
    if tags(REPOSITORY).get(source.version) != source.commit:
        raise IntegrationError(
            "ocr_release",
            "The approved OCR release tag and commit are unavailable or do not match.",
        )
    checksums = fetch(f"{ocr.RELEASES}/{source.version}/sha256sum.txt")
    assets: dict[str, str] = {}
    for line in checksums.decode("utf-8").splitlines():
        match = ASSET.fullmatch(line)
        if match:
            sha256, platform = match.groups()
            if platform in assets:
                raise IntegrationError("ocr_manifest", f"Duplicate checksum for {platform}.")
            assets[platform] = sha256
    if not previous.assets.keys() <= assets.keys():
        raise IntegrationError(
            "ocr_manifest", "The approved OCR release is missing platform checksums."
        )
    return ocr.OcrRelease(
        version=source.version,
        commit=source.commit,
        schema_version=previous.schema_version,
        assets=assets,
    )


def available(source: Source) -> Source | None:
    published: object = json.loads(fetch(RELEASE_INVENTORY))
    if not isinstance(published, list):
        raise IntegrationError("ocr_release", "The official OCR release inventory is invalid.")
    revisions = tags(REPOSITORY)
    candidates: dict[str, str | None] = {}
    for entry in published:
        if not isinstance(entry, dict) or entry.get("draft"):
            continue
        version = entry.get("tag_name")
        if isinstance(version, str) and (commit := revisions.get(version)):
            candidates[version] = commit
    return latest(source, candidates)


def stage_shared(engine: Path, card: Card, destination: Path) -> tuple[Edit, ...]:
    validated_source(card)
    release = ocr.engine_release(engine)
    if not source_matches(card, release):
        raise IntegrationError(
            "ocr_manifest", "The OCR card differs from the selected engine release."
        )
    ocr.stage_release(release, destination)
    return ()


def stage(root: Path, pinned: Card, card: Card, destination: Path) -> tuple[Edit, ...]:
    validated_source(card)
    manifest = ocr.pinned_release_path(root)
    original = manifest.read_bytes()
    release = ocr.read_release(manifest)
    if card == pinned:
        if not source_matches(card, release):
            raise IntegrationError(
                "ocr_manifest",
                "The OCR card version and commit must match the release manifest before download.",
            )
        ocr.stage_release(release, destination)
        return ()
    target = upstream_release(card.source, release)
    prior_receipt = ocr.installed_directory(root) / "release.json"
    installed = ocr.read_release(prior_receipt)
    conflict = not source_matches(pinned, release) or (
        source_matches(pinned, installed) and release != installed
    )
    ocr.stage_release(target, destination)
    data = (target.model_dump_json(indent=2) + "\n").encode("utf-8")
    return (Edit(manifest, data, "version / commit / assets", conflict, expected=original),)


def check(_root: Path, card: Card, installed: Path) -> dict[str, str]:
    actual = ocr.check_release(installed)
    if (actual.version, actual.commit) != (card.source.version, card.source.commit):
        raise IntegrationError(
            "ocr_version", f"OCR reports {actual.version}@{actual.commit} at {actual.path}."
        )
    return {
        "path": str(actual.path),
        "version": actual.version,
        "commit": actual.commit,
        "platform": actual.platform,
        "sha256": actual.sha256,
        "schema_version": actual.schema_version,
    }


BACKEND = Backend(stage, check, available=available, protected_stage_files=("release.json",))
