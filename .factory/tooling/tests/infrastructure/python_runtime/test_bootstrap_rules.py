"""Value rules independent of the real launcher environment."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

import bootstrap

pytestmark = pytest.mark.level("unit")


def test_platform_interpreter_paths() -> None:
    assert bootstrap.interpreter(Path("env"), "nt") == Path("env/Scripts/python.exe")
    assert bootstrap.interpreter(Path("env"), "posix") == Path("env/bin/python")


def test_clean_environment_does_not_redirect_pip() -> None:
    original = {
        "PIP_TARGET": "/wrong",
        "PIP_USER": "1",
        "PYTHONPATH": "/wrong",
        "PIP_CONFIG_FILE": "/wrong/config",
        "BENIGN": "preserved",
    }
    expected = dict(original)
    clean = bootstrap.clean_environment(original)
    assert original == expected
    assert clean == {"PIP_CONFIG_FILE": os.devnull, "BENIGN": "preserved"}
    with patch.dict(os.environ, original, clear=True):
        assert bootstrap.clean_environment() == {
            "PIP_CONFIG_FILE": os.devnull,
            "BENIGN": "preserved",
        }
        assert dict(os.environ) == expected


def test_runtime_marker_is_unpublished_if_atomic_replace_is_interrupted(tmp_path: Path) -> None:
    engine = tmp_path / "engine"
    engine.mkdir()
    (engine / "requirements.txt").touch()
    environment = tmp_path / ".venv"
    python = bootstrap.interpreter(environment)
    python.parent.mkdir(parents=True)
    python.touch()
    site = environment / "site-packages"
    site.mkdir()
    marker = environment / ".factory-ready.json"
    with (
        patch("venv.EnvBuilder.create"),
        patch("subprocess.run"),
        patch.object(
            bootstrap,
            "_probe_environment",
            return_value={
                "environment": str(environment),
                "site": str(site),
                "python": [3, 14, 10],
            },
        ),
        patch(
            "factory.runtime.workflow_core.os.replace",
            side_effect=OSError("interrupted marker publication"),
        ),
        pytest.raises(OSError, match="interrupted marker publication"),
    ):
        bootstrap.prepare_environment(environment, engine, json_mode=True)
    assert not marker.exists()
