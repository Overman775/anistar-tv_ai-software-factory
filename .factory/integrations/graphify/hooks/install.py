"""Install the pinned Graphify runtime and generate its agents skill."""

import os
import shutil
from pathlib import Path

from factory.integrations.contracts import IntegrationError, local_directory
from factory.integrations.graphify import install_runtime, launcher_path, run, skill_directory
from factory.ocr import isolated_environment


def main() -> None:
    stage = Path(os.environ["FACTORY_STAGE_DIR"])
    work = Path(os.environ["FACTORY_WORK_DIR"])
    version = os.environ["FACTORY_SOURCE_VERSION"].removeprefix("v")
    home = work / "home"
    home.mkdir()
    install_runtime(stage, version, home)
    run(
        [str(launcher_path(stage)), "install", "--project", "--platform", "agents"],
        work,
        isolated_environment(home),
        "agents skill generation",
    )
    generated = local_directory(work, ".agents", "skills", "graphify")
    shutil.copytree(generated, skill_directory(stage), symlinks=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, IntegrationError) as exc:
        raise SystemExit(str(exc)) from None
