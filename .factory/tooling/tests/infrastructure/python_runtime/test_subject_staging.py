"""The explicit checker retains the source distribution's installer semantics."""

import shutil
from contextlib import nullcontext
from pathlib import Path

import pytest

from devtools.subject import CHECKOUT, Subject, prepared_subject
from factory.install_source import prepare_install_source
from factory.runtime.workflow_core import Invalid


@pytest.mark.level("integration")
@pytest.mark.parametrize("layout", ["lab", "lab-with-lessons", "standalone"])
def test_explicit_subject_preserves_distribution(layout: str, tmp_path: Path) -> None:
    checkout = tmp_path / ("standalone" if layout == "standalone" else "factories/current")
    factory = checkout / "src/.factory"
    for name in (
        "factory.example.yaml",
        "graphs/implement.yaml",
        "project/project.yaml",
        "tooling/bootstrap.py",
        "tooling/bin/cli",
        "tooling/bin/cli.cmd",
        "tooling/factory/cli.py",
        "tooling/factory/runtime/workflow_core.py",
        "tooling/factory/ocr-release.json",
        "tooling/requirements.txt",
        "tooling/requirements-dev.txt",
    ):
        destination = factory / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(CHECKOUT / "src/.factory" / name, destination)
    (factory / "example.txt").write_text("factory content\n", encoding="utf-8")
    if layout == "lab-with-lessons":
        lessons = checkout / "lessons"
        lessons.mkdir()
        (lessons / "example.md").write_text("lesson content\n", encoding="utf-8")

    scratch = tmp_path / "scratch"
    scratch.mkdir()

    def distribution(source: Path) -> str:
        with prepare_install_source(
            {"kind": "local", "path": str(source)},
            destination=tmp_path / "destination",
            scratch=scratch,
        ) as prepared:
            prepared.verify()
            return prepared.sha256

    if layout == "standalone":
        with pytest.raises(Invalid, match="Standalone distribution must carry a lessons catalog"):
            distribution(factory.parent)
    else:
        original = distribution(factory.parent)
    subject = Subject(checkout, explicit=True)
    guard = (
        pytest.raises(ValueError, match="Disposable test subject changed during execution")
        if layout == "lab"
        else nullcontext()
    )
    with guard, prepared_subject(subject, tmp_path) as (staged, _):
        assert staged.identity() == subject.identity()
        if layout == "standalone":
            with pytest.raises(
                Invalid, match="Standalone distribution must carry a lessons catalog"
            ):
                distribution(staged.factory.parent)
        else:
            assert distribution(staged.factory.parent) == original
        if layout == "lab":
            (staged.factory / "example.txt").write_text("changed\n", encoding="utf-8")
