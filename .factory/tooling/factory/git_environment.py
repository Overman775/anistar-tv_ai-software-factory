"""Environment for commands directed to one explicit Git checkout."""

import os


def checkout_environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
