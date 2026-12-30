"""Resolve and run versioned component hooks in the preparation workspace."""

import hashlib
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Never

from factory.integrations.contracts import (
    Card,
    HookIdentity,
    HookPhase,
    IntegrationError,
    local_directory,
)
from factory.ocr import isolated_environment
from factory.paths import TOOLING_ROOT


@dataclass(frozen=True)
class HookScript:
    identity: HookIdentity
    content: bytes


type HookScripts = dict[HookPhase, HookScript]


def read_hooks(component: str, directory: Path, card: Card) -> HookScripts:
    scripts: HookScripts = {}
    if card.hooks is None:
        return scripts
    for phase, relative in card.hooks.paths().items():
        parts = PurePosixPath(relative).parts
        try:
            path = local_directory(directory, *parts[:-1]) / parts[-1]
            if path.is_symlink() or path.is_junction() or not path.is_file():
                raise OSError(f"Expected a regular project script at {path}.")
            content = path.read_bytes()
        except (OSError, IntegrationError) as exc:
            raise IntegrationError(
                "integration_hook", f"{component} {phase} hook {relative}: {exc}"
            ) from None
        scripts[phase] = HookScript(
            HookIdentity(path=relative, sha256=hashlib.sha256(content).hexdigest()), content
        )
    return scripts


def identities(scripts: HookScripts) -> dict[HookPhase, HookIdentity]:
    return {phase: script.identity for phase, script in scripts.items()}


@dataclass(frozen=True)
class Preparation:
    component: str
    stage: Path
    installed: Path
    work: Path
    target: Card
    shared: bool = False

    def run(self, phase: HookPhase, script: HookScript) -> None:
        env = isolated_environment(self.work)
        env.update(
            PYTHONPATH=str(TOOLING_ROOT),
            FACTORY_STAGE_DIR=str(self.stage),
            FACTORY_INSTALL_DIR=str(self.installed),
            FACTORY_WORK_DIR=str(self.work),
        )
        if self.shared:
            env["FACTORY_SHARED_COMPONENT"] = "1"
        if self.target.source.version is not None:
            env["FACTORY_SOURCE_VERSION"] = self.target.source.version
        if self.target.source.commit is not None:
            env["FACTORY_SOURCE_COMMIT"] = self.target.source.commit
        location = self.work.parent / f"{phase}.py"
        try:
            location.write_bytes(script.content)
            result = subprocess.run(
                [sys.executable, "-B", "-s", str(location)],
                cwd=self.work,
                env=env,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=600,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.fail(phase, script, str(exc))
        if result.returncode:
            reason = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
            self.fail(phase, script, reason)
        if self.stage.is_symlink() or self.stage.is_junction() or not self.stage.is_dir():
            self.fail(phase, script, "The candidate must remain a regular directory.")
        if phase == "preinstall" and any(self.stage.iterdir()):
            self.fail(phase, script, "Preinstall must leave the candidate directory empty.")

    def fail(self, phase: HookPhase, script: HookScript, reason: str) -> Never:
        raise IntegrationError(
            "integration_hook",
            f"{self.component} {phase} hook {script.identity.path} failed: {reason}",
        )
