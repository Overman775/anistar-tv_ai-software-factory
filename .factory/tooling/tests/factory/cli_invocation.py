"""Call the public CLI parser inside a single test process."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from contextlib import chdir, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from factory import cli


def invoke_cli(argv: Sequence[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run sequentially with caller-provided arguments and working directory.

    Imported modules and file descriptors stay shared. Use the launcher for
    startup, stdin, encoding and fresh-interpreter behavior.
    """
    args = list(argv)
    stdout = StringIO()
    stderr = StringIO()
    with chdir(cwd), patch.dict(os.environ), redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = cli.main(args)
        except SystemExit as exc:
            if exc.code is None:
                status = 0
            elif isinstance(exc.code, int):
                status = exc.code
            else:
                raise
    return subprocess.CompletedProcess(args, status, stdout.getvalue(), stderr.getvalue())
