"""Persist and preview already-redacted command diagnostics."""

from pathlib import Path

from factory.isolated_runs.contracts import Record, Run
from factory.isolated_runs.opensandbox_contracts import OpenSandboxCommandError
from factory.isolated_runs.project import run_directory
from factory.runtime.workflow_core import atomic_json

LOG_NAME = "command-error.json"


class CommandLog(Record):
    run_id: str
    stage: str
    exit_code: int
    stderr: str

    def summary(self) -> dict[str, object]:
        last_lines = "".join(self.stderr.splitlines(keepends=True)[-20:])
        tail = last_lines.encode("utf-8")[-8192:].decode("utf-8", errors="ignore")
        return {
            "run_id": self.run_id,
            "stage": self.stage,
            "exit_code": self.exit_code,
            "stderr_tail": tail,
            "stderr_empty": not self.stderr,
            "truncated": tail != self.stderr,
            "command": f"runs logs {self.run_id}",
        }


def record_error(root: Path, run: Run, error: OpenSandboxCommandError) -> dict[str, object]:
    log = CommandLog(run_id=run.id, stage=run.stage, exit_code=error.exit_code, stderr=error.stderr)
    atomic_json(run_directory(root, run.id) / LOG_NAME, log.model_dump(mode="json"))
    return log.summary()
