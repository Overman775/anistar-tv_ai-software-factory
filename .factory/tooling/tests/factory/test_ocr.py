"""Validate OCR staging, working identity and probe boundaries."""

import hashlib
import json
import os
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from factory import ocr
from factory.integrations.contracts import load_card
from factory.integrations.ocr import BACKEND, REPOSITORY
from factory.integrations.service import Component, replace


class OcrProbeRulesTests(unittest.TestCase):
    @pytest.mark.level("unit")
    def test_probe_environment_drops_ambient_configuration(self) -> None:
        root = Path(Path(__file__).anchor)
        home = root / "symbolic" / "home"
        first, second = str(root / "trusted bin"), str(root / "other bin")
        ambient = {
            "PATH": os.pathsep.join((first, ".", second)),
            "GIT_DIR": "/unrelated",
            "GIT_CONFIG_COUNT": "1",
            "OCR_HOME": "/unrelated",
            "OPENAI_API_KEY": "dummy-fixture-value",
        }
        with patch.dict("os.environ", ambient, clear=True):
            environment = ocr.isolated_environment(home)
        self.assertEqual(environment["PATH"], os.pathsep.join((first, second)))
        for name in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
            self.assertEqual(environment[name], str(home))
        for name in ("GIT_DIR", "GIT_CONFIG_COUNT", "OCR_HOME", "OPENAI_API_KEY"):
            self.assertNotIn(name, environment)
        self.assertEqual(environment["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(environment["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(environment["GIT_TERMINAL_PROMPT"], "0")

    @pytest.mark.level("unit")
    def test_readiness_requires_the_pinned_system_rule_for_readme(self) -> None:
        group = {"files": ["README.md"], "source": "system", "rule": "x"}
        ocr._verify_response(json.dumps({"schema_version": "1", "groups": [group]}), "1")
        for response in (
            "not JSON",
            json.dumps({"schema_version": "2", "groups": [group]}),
            json.dumps({"schema_version": "1", "groups": []}),
            json.dumps({"schema_version": "1", "groups": [{**group, "files": ["other.md"]}]}),
            json.dumps({"schema_version": "1", "groups": [{**group, "source": "custom"}]}),
            json.dumps({"schema_version": "1", "groups": [{**group, "rule": " "}]}),
        ):
            with self.subTest(response=response), self.assertRaises(ocr.OcrError) as raised:
                ocr._verify_response(response, "1")
            self.assertEqual(raised.exception.code, "ocr_schema")


@pytest.mark.level("integration")
class OcrInstallationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="factory ocr ")
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name).resolve()
        self.binary = b"the pinned OCR test asset"
        digest = hashlib.sha256(self.binary).hexdigest()
        self.release = ocr.OcrRelease(
            version="v1.14.4", commit="1" * 40, schema_version="1", assets={"linux-amd64": digest}
        )
        self.component = Component(self.project, "ocr", BACKEND)
        self.component.directory.mkdir(parents=True)
        manifest = ocr.pinned_release_path(self.project)
        manifest.parent.mkdir(parents=True)
        manifest.write_text(self.release.model_dump_json(), encoding="utf-8")
        self.component.card_path.write_text(
            f"source:\n  repository: {REPOSITORY}\n  version: {self.release.version}\n  commit: '{self.release.commit}'\n",
            encoding="utf-8",
        )
        platform = patch("factory.ocr.platform.system", return_value="Linux")
        machine = patch("factory.ocr.platform.machine", return_value="x86_64")
        self.addCleanup(platform.stop)
        self.addCleanup(machine.stop)
        platform.start()
        machine.start()
        self.installation = ocr.installation_for(self.component.installed, self.release)

    def download(self, url: str, path: Path) -> None:
        self.assertEqual(url, self.installation.url)
        self.assertNotEqual(path, self.installation.path)
        path.write_bytes(self.binary)

    def test_detached_ocr_uses_image_copy_with_the_engine_pin(self) -> None:
        engine = self.project / ".factory/tooling"
        image = self.project / "image-ocr"
        image.mkdir()
        manifest = image / "release.json"
        manifest.write_text(self.release.model_dump_json(), encoding="utf-8")
        binary = image / "ocr"
        binary.write_bytes(self.binary)
        binary.chmod(0o755)

        with (
            patch("factory.ocr._DETACHED_OCR", image),
            patch(
                "factory.project.profile_io.detached_config_project",
                return_value=(SimpleNamespace(engine=engine), self.project),
            ),
        ):
            self.assertEqual(ocr.resolve_ocr(self.project).path, binary)

            binary.write_bytes(b"changed image asset")
            with self.assertRaises(ocr.OcrError) as rejected:
                ocr.resolve_ocr(self.project)
            self.assertEqual(rejected.exception.code, "ocr_hash")

            wrong = self.release.model_copy(update={"commit": "2" * 40})
            manifest.write_text(wrong.model_dump_json(), encoding="utf-8")
            with self.assertRaises(ocr.OcrError) as rejected_receipt:
                ocr.resolve_ocr(self.project)
            self.assertEqual(rejected_receipt.exception.code, "ocr_manifest")

    def test_download_is_staged_then_compatible_binary_is_reused_offline(self) -> None:
        card = load_card(self.component.card_path)
        with (
            patch(
                "factory.ocr.stage_release",
                side_effect=lambda release, path: stage(release, path, download=self.download),
            ),
            patch("factory.ocr._probe") as probe,
        ):
            result = replace(self.component, card, card, "install", None)
            self.assertEqual(result["status"], "installed")
            self.assertEqual(probe.call_count, 2)
            self.assertFalse(probe.call_args_list[0].args[1].exists())
            self.assertEqual(self.installation.path.read_bytes(), self.binary)
        with patch("factory.ocr.stage_release") as no_download, patch("factory.ocr._probe"):
            installed_stat = self.installation.path.stat()
            result = replace(self.component, card, card, "install", None)
            self.assertEqual(result["status"], "reused")
            no_download.assert_not_called()
            self.assertEqual(self.installation.path.stat().st_ino, installed_stat.st_ino)

    def test_hash_and_probe_failures_preserve_existing_binary(self) -> None:
        card = load_card(self.component.card_path)
        with (
            patch(
                "factory.ocr.stage_release",
                side_effect=lambda release, path: stage(release, path, download=self.download),
            ),
            patch("factory.ocr._probe"),
        ):
            self.assertEqual(
                replace(self.component, card, card, "install", None)["status"], "installed"
            )
        original = self.installation.path.read_bytes()

        def bad_download(_url: str, target: Path) -> None:
            target.write_bytes(b"incorrect")

        with (
            patch(
                "factory.ocr.stage_release",
                side_effect=lambda release, path: stage(release, path, download=bad_download),
            ),
            patch("factory.ocr._probe") as probe,
        ):
            result = replace(self.component, card, card, "repair", None)
            self.assertEqual(result["code"], "ocr_hash")
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(probe.call_args.args[1], self.installation.path)
            self.assertEqual(result["rollback"]["status"], "ready")
            self.assertEqual(self.installation.path.read_bytes(), original)

        with (
            patch(
                "factory.ocr.stage_release",
                side_effect=lambda release, path: stage(release, path, download=self.download),
            ),
            patch(
                "factory.ocr._probe",
                side_effect=[None, ocr.OcrError("ocr_schema", "wrong schema"), None],
            ),
        ):
            result = replace(self.component, card, card, "repair", None)
            self.assertEqual(result["code"], "ocr_schema")
            self.assertEqual(self.installation.path.read_bytes(), original)

    def test_postinstall_cannot_replace_approved_release_metadata(self) -> None:
        pin = self.component.card_path
        card = load_card(pin)
        manifest = ocr.pinned_release_path(self.project)
        with (
            patch(
                "factory.ocr.stage_release",
                side_effect=lambda release, path: stage(release, path, download=self.download),
            ),
            patch("factory.ocr._probe"),
        ):
            self.assertEqual(
                replace(self.component, card, card, "install", None)["status"], "installed"
            )
            release = self.component.installed / "release.json"
            original = release.read_bytes()
            script = self.component.directory / "post.py"
            script.write_text(
                "import json, os\n"
                "from pathlib import Path\n"
                "path = Path(os.environ['FACTORY_STAGE_DIR']) / 'release.json'\n"
                "data = json.loads(path.read_text(encoding='utf-8'))\n"
                "data['assets']['darwin-arm64'] = '1' * 64\n"
                "path.write_text(json.dumps(data), encoding='utf-8')\n",
                encoding="utf-8",
            )
            with pin.open("a", encoding="utf-8") as file:
                file.write("hooks: {postinstall: post.py}\n")
            before = pin.read_bytes(), manifest.read_bytes()
            requested = load_card(pin)
            result = replace(self.component, requested, requested, "install", None)
        self.assertEqual(result["code"], "integration_hook_protected_file")
        self.assertEqual(result["rollback"]["status"], "ready")
        self.assertEqual(release.read_bytes(), original)
        self.assertEqual((pin.read_bytes(), manifest.read_bytes()), before)
        self.assertEqual(self.installation.path.read_bytes(), self.binary)

    def test_runtime_uses_actual_release_after_card_move_and_rejects_binary_damage(self) -> None:
        card = load_card(self.component.card_path)
        with (
            patch(
                "factory.ocr.stage_release",
                side_effect=lambda release, path: stage(release, path, download=self.download),
            ),
            patch("factory.ocr._probe"),
        ):
            self.assertEqual(
                replace(self.component, card, card, "install", None)["status"], "installed"
            )
        self.component.card_path.write_text(
            self.component.card_path.read_text(encoding="utf-8").replace("v1.14.4", "v1.14.5"),
            encoding="utf-8",
        )
        self.assertEqual(ocr.resolve_ocr(self.project), self.installation)
        path = self.installation.path
        path.write_bytes(b"incorrect local binary")
        with self.assertRaises(ocr.OcrError) as tampered:
            ocr.resolve_ocr(self.project)
        self.assertEqual(tampered.exception.code, "ocr_hash")
        path.unlink()
        with self.assertRaises(ocr.OcrError) as missing:
            ocr.resolve_ocr(self.project)
        self.assertEqual(missing.exception.code, "ocr_missing")

    def test_no_download_for_unsupported_platform(self) -> None:
        with (
            patch("factory.ocr.platform.system", return_value="FreeBSD"),
            patch("factory.ocr.platform.machine", return_value="riscv64"),
            self.assertRaises(ocr.OcrError) as raised,
        ):
            ocr.stage_release(self.release, self.project, download=self.download)
        self.assertEqual(raised.exception.code, "ocr_platform")
        self.assertFalse((self.project / "ocr").exists())

    def test_probe_requires_exact_release_and_a_system_rule_for_the_requested_file(self) -> None:
        version = f"open-code-review {self.installation.version} ({self.installation.commit[:7]}) linux/amd64"
        malformed = (
            ("version", "open-code-review v99.0.0", "{}", "ocr_version"),
            (
                "commit",
                f"open-code-review {self.installation.version} ({'0' * 8}) linux/amd64",
                "{}",
                "ocr_version",
            ),
            ("schema", version, '{"schema_version":"2","groups":[]}', "ocr_schema"),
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

    def test_probe_accepts_the_pinned_eight_character_commit(self) -> None:
        version = (
            f"open-code-review {self.installation.version} "
            f"({self.installation.commit[:8]}) linux/amd64"
        )
        rules = (
            '{"schema_version":"1","groups":[{"files":["README.md"],"source":"system","rule":"x"}]}'
        )
        with (
            patch("factory.ocr.git_executable", return_value="git"),
            patch("factory.ocr._probe_command", side_effect=["", version, rules]),
        ):
            ocr._probe(self.installation, self.installation.path)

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


stage = ocr.stage_release
