"""Contract tests for the project-local Open Code Review dependency."""

import hashlib
import os
import tempfile
import unittest
from contextlib import chdir
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from factory import ocr


class OcrInstallationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="factory ocr ")
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name).resolve()
        self.binary = b"the pinned OCR test asset"
        digest = hashlib.sha256(self.binary).hexdigest()
        with (
            patch("factory.ocr.platform.system", return_value="Linux"),
            patch("factory.ocr.platform.machine", return_value="x86_64"),
        ):
            self.installation = replace(ocr.expected_ocr(self.project), sha256=digest)

    def download(self, url: str, path: Path) -> None:
        self.assertEqual(url, self.installation.url)
        self.assertEqual(path.parent.parent, self.installation.path.parent)
        path.write_bytes(self.binary)

    def test_download_is_staged_then_compatible_binary_is_reused_offline(self) -> None:
        with (
            patch("factory.ocr.expected_ocr", return_value=self.installation),
            patch("factory.ocr._probe") as probe,
        ):
            result, status = ocr.install_ocr(self.project, download=self.download)
            checked = probe.call_args.args[1]
            self.assertNotEqual(checked, result.path)
            self.assertFalse(checked.exists())
            self.assertEqual(status, "installed")
            self.assertEqual(result.path.read_bytes(), self.binary)

            def no_download(_url: str, _path: Path) -> None:
                self.fail("Matching installed binary should be reused offline")

            installed_stat = result.path.stat()
            result, status = ocr.install_ocr(self.project, download=no_download)
            self.assertEqual(status, "reused")
            probe.assert_called_with(self.installation, result.path)
            self.assertEqual(result.path.stat().st_ino, installed_stat.st_ino)
            self.assertEqual(result.path.stat().st_mtime_ns, installed_stat.st_mtime_ns)

    def test_hash_and_probe_failures_preserve_existing_binary(self) -> None:
        destination = self.installation.path
        destination.parent.mkdir(parents=True)
        previous = b"working previous release"
        destination.write_bytes(previous)
        destination.chmod(0o755)

        unpublished = replace(self.installation, sha256="0" * 64)
        with (
            patch("factory.ocr.expected_ocr", return_value=unpublished),
            patch("factory.ocr._probe") as probe,
            self.assertRaises(ocr.OcrError) as raised,
        ):
            ocr.install_ocr(self.project, download=self.download)
        self.assertEqual(raised.exception.code, "ocr_hash")
        probe.assert_not_called()
        self.assertEqual(destination.read_bytes(), previous)

        with (
            patch("factory.ocr.expected_ocr", return_value=self.installation),
            patch("factory.ocr._probe", side_effect=ocr.OcrError("ocr_schema", "wrong schema")),
            self.assertRaises(ocr.OcrError) as raised,
        ):
            ocr.install_ocr(self.project, download=self.download)
        self.assertEqual(raised.exception.code, "ocr_schema")
        self.assertEqual(destination.read_bytes(), previous)
        self.assertEqual(list(destination.parent.iterdir()), [destination])

    def test_missing_and_tampered_binary_are_rejected_without_probing(self) -> None:
        with (
            patch("factory.ocr.expected_ocr", return_value=self.installation),
            patch("factory.ocr._probe") as probe,
        ):
            with self.assertRaises(ocr.OcrError) as missing:
                ocr.diagnose_ocr(self.project)
            self.assertEqual(missing.exception.code, "ocr_missing")
            self.assertFalse(self.installation.path.parent.exists())

            path = self.installation.path
            path.parent.mkdir(parents=True)
            path.write_bytes(b"incorrect local binary")
            path.chmod(0o755)
            with self.assertRaises(ocr.OcrError) as tampered:
                ocr.diagnose_ocr(self.project)
            self.assertEqual(tampered.exception.code, "ocr_hash")
            probe.assert_not_called()

    def test_no_download_for_unsupported_platform(self) -> None:
        with (
            patch("factory.ocr.platform.system", return_value="FreeBSD"),
            patch("factory.ocr.platform.machine", return_value="riscv64"),
            self.assertRaises(ocr.OcrError) as raised,
        ):
            ocr.install_ocr(self.project, download=self.download)
        self.assertEqual(raised.exception.code, "ocr_platform")
        self.assertFalse((self.project / ".factory").exists())

    def test_probe_requires_exact_release_and_a_system_rule_for_the_requested_file(self) -> None:
        version = f"open-code-review {self.installation.version} ({self.installation.commit[:7]}) linux/amd64"
        malformed = (
            ("version", "open-code-review v99.0.0", "{}", "ocr_version"),
            ("schema", version, '{"schema_version":"2","groups":[]}', "ocr_schema"),
            (
                "path",
                version,
                '{"schema_version":"1","groups":[{"files":["other.md"],"source":"system","rule":"x"}]}',
                "ocr_schema",
            ),
            (
                "custom",
                version,
                '{"schema_version":"1","groups":[{"files":["README.md"],"source":"custom","rule":"x"}]}',
                "ocr_schema",
            ),
            (
                "empty system rule",
                version,
                '{"schema_version":"1","groups":[{"files":["README.md"],"source":"system","rule":" "}]}',
                "ocr_schema",
            ),
        )
        for description, output_version, output_delegate, expected_failure in malformed:
            with (
                self.subTest(description=description),
                patch("factory.ocr.git_executable", return_value="git"),
                patch(
                    "factory.ocr._probe_command", side_effect=["", output_version, output_delegate]
                ),
                self.assertRaises(ocr.OcrError) as raised,
            ):
                ocr._probe(self.installation, self.installation.path)
            self.assertEqual(raised.exception.code, expected_failure)

    def test_probe_environment_drops_ambient_git_ocr_and_model_configuration(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "GIT_DIR": "/unrelated",
                "GIT_CONFIG_COUNT": "1",
                "OCR_HOME": "/unrelated",
                "OPENAI_API_KEY": "dummy-fixture-value",
            },
        ):
            environment = ocr.isolated_environment(self.project)
        for name in ("GIT_DIR", "GIT_CONFIG_COUNT", "OCR_HOME", "OPENAI_API_KEY"):
            self.assertNotIn(name, environment)
        self.assertEqual(environment["HOME"], str(self.project))
        self.assertEqual(environment["GIT_CONFIG_NOSYSTEM"], "1")

    def test_probe_resolves_git_from_an_absolute_search_directory(self) -> None:
        filename = "git.exe" if os.name == "nt" else "git"
        trusted = self.project / "absolute path"
        trusted.mkdir()
        expected = trusted / filename
        for candidate in (self.project / filename, expected):
            candidate.write_bytes(b"git resolver fixture")
            candidate.chmod(0o755)

        with chdir(self.project):
            self.assertEqual(ocr.git_executable(f".{os.pathsep}{trusted}"), str(expected))
