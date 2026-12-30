import os
import shlex
import sys

from factory.paths import TOOLS

CLI = [str(TOOLS / "bin" / ("cli.cmd" if os.name == "nt" else "cli"))]
# Include cold interpreter and coverage startup on concurrent test workers.
CLI_TIMEOUT = 30


def python_client(source: str) -> str:
    """Keep stdin for the protocol and allow spaces in the interpreter path."""
    return f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(source)} "$@"\n'
