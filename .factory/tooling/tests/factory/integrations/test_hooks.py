"""Exercise project-owned hook processes through the integration CLI."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from functools import partial
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from factory.cli import main
from factory.integrations import cli
from factory.integrations.contracts import Backend, Card, Edit, IntegrationError
from factory.integrations.files import RECEIPT
from tests.factory.integrations.fixture_integrations import USER_PATCH, A, B, snapshot_files

REVISION_A = "a" * 40
REVISION_B = "b" * 40
TARGET_B = f"{B}@{REVISION_B}"


@pytest.mark.level("integration")
class HookTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="factory hooks ")
        self.addCleanup(temporary.cleanup)
        workspace = Path(temporary.name).resolve()
        self.root = workspace / "project with spaces"
        self.directory = self.root / ".factory/integrations"
        self.log = workspace / "observed hooks.jsonl"
        self.manifests: dict[str, Path] = {}
        self.allow_override = True

    def backend(self, name: str) -> Backend:
        return Backend(
            stage=partial(self.stage, name),
            check=self.check,
            available=lambda source: (
                source.model_copy(update={"version": B, "commit": REVISION_B})
                if source.version == A
                else None
            ),
            skill_directory=lambda path: path,
            validate_hook_install=(lambda card: None) if self.allow_override else None,
        )

    def component(self, name: str, *, visible: bool | None = None, **hooks: str) -> Path:
        folder = self.directory / name
        folder.mkdir(parents=True, exist_ok=True)
        card: dict[str, object] = {
            "source": {
                "repository": (self.root / "test source").as_uri(),
                "version": A,
                "commit": REVISION_A,
            },
        }
        if hooks:
            card["hooks"] = hooks
        if visible is not None:
            card["skill"] = {"path": ".", "visible": visible}
        (folder / "integration.yaml").write_text(yaml.safe_dump(card), encoding="utf-8")
        return folder

    def hook(self, name: str, phase: str, body: str = "") -> Path:
        path = self.directory / name / "hooks" / f"{phase}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "import json\nimport os\nfrom pathlib import Path\n\n"
            "stage = Path(os.environ['FACTORY_STAGE_DIR'])\n"
            "installed = Path(os.environ['FACTORY_INSTALL_DIR'])\n"
            "work = Path(os.environ['FACTORY_WORK_DIR'])\n"
            "version = os.environ['FACTORY_SOURCE_VERSION']\n"
            "commit = os.environ['FACTORY_SOURCE_COMMIT']\n"
            "assert Path.cwd() == work\n"
            "assert stage != installed and work != stage and work != installed\n"
            f"assert installed == Path({str(path.parent.parent / 'installed')!r})\n"
            f"with Path({str(self.log)!r}).open('a', encoding='utf-8') as stream:\n"
            f"    stream.write(json.dumps([{name!r}, {phase!r}, version, commit]) + '\\n')\n"
            + body,
            encoding="utf-8",
        )
        return path

    def stage(
        self, name: str, root: Path, pinned: Card, target: Card, destination: Path
    ) -> tuple[Edit, ...]:
        self.assertEqual(list(destination.iterdir()), [])
        self.assertEqual(root, self.root)
        source = target.source
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps([name, "stage", source.version, source.commit]) + "\n")
        (destination / "payload.txt").write_text(source.revision, encoding="utf-8")
        if target.skill:
            (destination / "SKILL.md").write_text("Fixture skill.\n", encoding="utf-8")
        if name in self.manifests and pinned != target:
            manifest = self.manifests[name]
            return (
                Edit(manifest, source.revision.encode(), "release", expected=manifest.read_bytes()),
            )
        return ()

    @staticmethod
    def check(root: Path, card: Card, installed: Path) -> dict[str, str]:
        payload = (installed / "payload.txt").read_text(encoding="utf-8")
        if payload != card.source.revision:
            raise IntegrationError("fixture_check", f"Unexpected installed release {payload}.")
        return {"path": str(installed), "revision": payload}

    def run_cli(self, *arguments: str, expected: int = 0) -> list[dict[str, object]]:
        output = io.StringIO()
        backends = {
            path.name: self.backend(path.name) for path in self.directory.iterdir() if path.is_dir()
        }
        with (
            patch.object(cli, "FACTORY_ROOT", self.directory.parent),
            patch.dict(cli.BACKENDS, backends),
            redirect_stdout(output),
        ):
            status = main(["integrations", *arguments, "--json"])
        result = json.loads(output.getvalue())
        self.assertEqual(status, expected, result)
        rows: list[dict[str, object]] = result["components"]
        return rows

    def events(self) -> list[tuple[str, str, str, str]]:
        if not self.log.exists():
            return []
        events = []
        for line in self.log.read_text(encoding="utf-8").splitlines():
            name, phase, version, commit = json.loads(line)
            events.append((name, phase, version, commit))
        return events

    def test_phases_use_the_approved_target_and_one_staging_path(self) -> None:
        name = "phases"
        pre = "hooks/preinstall.py"
        post = "hooks/postinstall.py"
        folder = self.component(name, preinstall=pre, postinstall=post)
        self.hook(
            name,
            "preinstall",
            "assert not any(stage.iterdir())\n"
            "(work / 'input.txt').write_text(version, encoding='utf-8')\n",
        )
        self.hook(
            name,
            "postinstall",
            "assert (work / 'input.txt').read_text(encoding='utf-8') == version\n"
            "assert (stage / 'payload.txt').read_text(encoding='utf-8') == version\n"
            "(stage / 'result.txt').write_text(commit, encoding='utf-8')\n",
        )
        self.assertEqual(self.run_cli("install", name)[0]["status"], "installed")
        self.assertEqual(
            self.events(),
            [(name, phase, A, REVISION_A) for phase in ("preinstall", "stage", "postinstall")],
        )
        self.component(name, preinstall=pre, install="hooks/install.py", postinstall=post)
        install = self.hook(
            name,
            "install",
            "assert not any(stage.iterdir())\n"
            f"assert (installed / 'payload.txt').read_text(encoding='utf-8') == {A!r}\n"
            "assert (work / 'input.txt').read_text(encoding='utf-8') == version\n"
            "(stage / 'payload.txt').write_text(version, encoding='utf-8')\n",
        )
        self.log.unlink()
        result = self.run_cli("update", "--target", f"{name}={TARGET_B}")[0]
        self.assertEqual(result["status"], "installed")
        self.assertEqual(
            self.events(),
            [(name, phase, B, REVISION_B) for phase in ("preinstall", "install", "postinstall")],
        )
        installed = folder / "installed"
        self.assertEqual((installed / "result.txt").read_text(encoding="utf-8"), REVISION_B)
        receipt = json.loads((installed / RECEIPT).read_bytes())
        self.assertEqual(receipt["source"]["version"], B)
        self.assertEqual(
            receipt["hooks"]["install"],
            {"path": "hooks/install.py", "sha256": sha256(install.read_bytes()).hexdigest()},
        )
        self.assertEqual(
            yaml.safe_load((folder / "integration.yaml").read_bytes())["source"]["version"], B
        )

    def test_read_only_modes_and_reuse_never_run_hooks_and_repair_uses_edited_source(self) -> None:
        name = "repair"
        folder = self.component(name, postinstall="hooks/postinstall.py")
        script = self.hook(name, "postinstall")
        self.assertEqual(self.run_cli("install", name)[0]["status"], "installed")
        before = snapshot_files(folder)
        events = self.events()
        self.assertEqual(self.run_cli("diagnose", name)[0]["status"], "ready")
        self.assertEqual(self.run_cli("update")[0]["target"], TARGET_B)
        for mode in ("install", "repair"):
            self.assertEqual(self.run_cli(mode, name, "--dry-run")[0]["status"], "preview")
        self.assertEqual(
            self.run_cli("update", "--target", f"{name}={TARGET_B}", "--dry-run")[0]["status"],
            "preview",
        )
        self.assertEqual(self.run_cli("install", name)[0]["status"], "reused")
        self.assertEqual(self.events(), events)
        self.assertEqual(snapshot_files(folder), before)
        script.write_text(
            script.read_text(encoding="utf-8")
            + "(stage / 'updated.txt').write_text(version, encoding='utf-8')\n",
            encoding="utf-8",
        )
        diagnosis = self.run_cli("diagnose", name, expected=1)[0]
        self.assertEqual(diagnosis["status"], "hook_mismatch")
        self.assertEqual(self.events(), events)
        self.assertEqual(self.run_cli("install", name)[0]["status"], "installed")
        self.assertEqual((folder / "installed/updated.txt").read_text(encoding="utf-8"), A)
        self.assertEqual(self.run_cli("diagnose", name)[0]["status"], "ready")
        (folder / "installed/payload.txt").unlink()
        self.assertEqual(self.run_cli("repair", name)[0]["status"], "installed")
        self.assertEqual(self.run_cli("diagnose", name)[0]["status"], "ready")
        self.assertEqual(self.events(), events * 3)

    def test_old_card_and_receipt_do_not_execute_unreferenced_hook(self) -> None:
        name = "old"
        folder = self.component(name)
        self.hook(name, "preinstall", "raise RuntimeError('unexpected hook')\n")
        self.assertEqual(self.run_cli("install", name)[0]["status"], "installed")
        receipt_path = folder / "installed" / RECEIPT
        receipt = json.loads(receipt_path.read_bytes())
        receipt.pop("hooks", None)
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        self.assertEqual(self.run_cli("diagnose", name)[0]["status"], "ready")
        self.assertEqual(self.run_cli("install", name)[0]["status"], "reused")
        self.assertEqual(self.events(), [(name, "stage", A, REVISION_A)])

    def test_hook_failure_leaves_failed_component_intact_and_other_updates_continue(self) -> None:
        names = ("first", "broken", "last")
        for name in names:
            self.component(name, postinstall="hooks/postinstall.py")
            if name == "broken":
                self.hook(
                    name,
                    "postinstall",
                    f"if version == {B!r}:\n    raise SystemExit('fixture postinstall error')\n",
                )
            else:
                self.hook(name, "postinstall")
        self.assertEqual(
            [row["status"] for row in self.run_cli("install", *names)], ["installed"] * 3
        )
        broken = self.directory / "broken"
        manifest = self.root / "broken-manifest.json"
        manifest.write_bytes(b"original manifest bytes")
        self.manifests["broken"] = manifest
        before = snapshot_files(broken)
        arguments = [part for name in names for part in ("--target", f"{name}={TARGET_B}")]
        rows = self.run_cli("update", *arguments, expected=1)
        self.assertEqual(
            [(row["id"], row["status"]) for row in rows],
            [("first", "installed"), ("broken", "failed"), ("last", "installed")],
        )
        self.assertIn("postinstall", str(rows[1]["reason"]))
        self.assertIn("fixture postinstall error", str(rows[1]["reason"]))
        self.assertEqual(snapshot_files(broken), before)
        self.assertEqual(manifest.read_bytes(), b"original manifest bytes")
        self.assertEqual(self.run_cli("diagnose", "broken")[0]["revision"], A)
        for name in ("first", "last"):
            self.assertEqual(self.run_cli("diagnose", name)[0]["revision"], B)

    def test_approval_expires_when_hook_bytes_change(self) -> None:
        name = "approval"
        folder = self.component(name, postinstall="hooks/postinstall.py")
        script = self.hook(name, "postinstall")
        self.assertEqual(self.run_cli("install", name)[0]["status"], "installed")
        payload = folder / "installed/payload.txt"
        payload.write_bytes(USER_PATCH)
        arguments = ("update", "--target", f"{name}={TARGET_B}")
        decision = self.run_cli(*arguments, expected=1)[0]
        self.assertEqual(decision["status"], "confirmation_required")
        script.write_bytes(script.read_bytes() + b"# New hook bytes; same candidate.\n")
        stale = self.run_cli(
            *arguments, "--confirm", f"{name}={decision['confirmation']}", expected=1
        )[0]
        self.assertEqual(stale["status"], "confirmation_required")
        self.assertEqual(stale["changes"], decision["changes"])
        self.assertNotEqual(stale["confirmation"], decision["confirmation"])
        self.assertEqual(payload.read_bytes(), USER_PATCH)
        latest = self.run_cli(*arguments, "--confirm", f"{name}={stale['confirmation']}")[0]
        self.assertEqual(latest["status"], "installed")
        self.assertEqual(payload.read_text(encoding="utf-8"), B)

    def test_preinstall_cannot_fill_the_stage_and_install_requires_opt_in(self) -> None:
        name = "rejected"
        folder = self.component(name, preinstall="hooks/preinstall.py")
        self.hook(
            name,
            "preinstall",
            "(stage / 'unexpected').write_text('not allowed', encoding='utf-8')\n",
        )
        result = self.run_cli("install", name, expected=1)[0]
        self.assertEqual(result["status"], "failed")
        self.assertIn("preinstall", str(result["reason"]))
        self.assertEqual(self.events(), [(name, "preinstall", A, REVISION_A)])
        self.assertFalse((folder / "installed").exists())
        self.component(name, install="hooks/install.py")
        self.hook(name, "install", "raise RuntimeError('must never run')\n")
        self.allow_override = False
        result = self.run_cli("install", name, expected=1)[0]
        self.assertEqual(result["status"], "failed")
        self.assertIn("install", str(result["reason"]))
        self.assertEqual(self.events(), [(name, "preinstall", A, REVISION_A)])
        self.assertFalse((folder / "installed").exists())

    def test_hook_script_cannot_escape_the_component_or_use_symlinks(self) -> None:
        name = "paths"
        folder = self.component(name, preinstall="../outside.py")
        outside = self.directory / "outside.py"
        outside.write_text(
            f"from pathlib import Path\nPath({str(self.log)!r}).touch()\n", encoding="utf-8"
        )
        result = self.run_cli("install", name, expected=1)[0]
        self.assertEqual(result["status"], "failed")
        self.assertFalse(self.log.exists())
        self.assertFalse((folder / "installed").exists())
        self.component(name, preinstall="hook.py")
        (folder / "hook.py").symlink_to(outside)
        result = self.run_cli("install", name, expected=1)[0]
        self.assertEqual(result["status"], "failed")
        self.assertFalse(self.log.exists())
        self.assertFalse((folder / "installed").exists())

    def test_card_rejects_hooks_from_machine_local_roots(self) -> None:
        local_roots = ("installed", ".backup-fixture", ".transaction-fixture", ".maintenance.lock")
        for index, local_root in enumerate(local_roots):
            with self.subTest(local_root=local_root):
                name = f"rejected-{index}"
                relative = f"{local_root}/script.py"
                folder = self.component(name, preinstall=relative)
                script = folder / relative
                script.parent.mkdir()
                script.write_text(
                    f"from pathlib import Path\nPath({str(self.log)!r}).touch()\n",
                    encoding="utf-8",
                )
                outcome = self.run_cli("install", name, expected=1)[0]
                self.assertEqual(outcome["status"], "failed")
                self.assertEqual(outcome["code"], "integration_card")
                self.assertFalse(self.log.exists())
                self.assertTrue(script.is_file())

        name = "project-script"
        folder = self.component(name, preinstall="project tools/prepare.py")
        script = folder / "project tools/prepare.py"
        script.parent.mkdir()
        self.hook(name, "preinstall").rename(script)
        self.assertEqual(self.run_cli("install", name)[0]["status"], "installed")
        self.assertEqual(
            [event for event in self.events() if event[0] == name],
            [(name, phase, A, REVISION_A) for phase in ("preinstall", "stage")],
        )

    def test_corrupt_link_receipt_preserves_installation_card_and_manifest(self) -> None:
        name = "corrupt-receipt"
        component = self.component(name, visible=True)
        neighbor = self.component("neighbor")
        manifest = self.root / "release-manifest.txt"
        manifest.write_bytes(A.encode())
        self.manifests[name] = manifest
        rows = self.run_cli("install", name, "neighbor")
        self.assertEqual([row["status"] for row in rows], ["installed", "installed"])
        receipt = component / ".skill-links.json"
        self.assertTrue(receipt.is_file())
        receipt.write_bytes(b"corrupt visibility ownership receipt\n")
        prior = snapshot_files(component)

        rows = self.run_cli(
            "update",
            "--target",
            f"{name}={TARGET_B}",
            "--target",
            f"neighbor={TARGET_B}",
            expected=1,
        )
        self.assertEqual(
            [(row["id"], row["status"]) for row in rows],
            [(name, "failed"), ("neighbor", "installed")],
        )
        self.assertIn(".skill-links.json", str(rows[0]["reason"]))
        self.assertEqual(snapshot_files(component), prior)
        self.assertEqual(manifest.read_bytes(), A.encode())
        self.assertEqual((neighbor / "installed/payload.txt").read_text(encoding="utf-8"), B)
