"""Review selects policy and command authority independently of candidate changes."""

from contextlib import chdir
from pathlib import Path

import pytest

from factory.database.sqlite.adapter import use_project_store
from factory.environment import settings, use_environment
from factory.isolated_runs.binding import CONTROL
from factory.locations import Installation, attach_project, bind_runtime
from factory.paths import FACTORY_ROOT
from factory.project import project
from factory.project.profile_io import (
    filter_review_snapshot,
    use_detached_project,
    use_project_locations,
)
from factory.project.project import review_snapshot
from factory.review import review_run, subject
from factory.review.protocol.contracts import expected_gates
from factory.review.review_policy import (
    factory_reader,
    installed_profile,
    method_pin,
    method_root,
    project_reader,
)
from factory.review.review_policy import git as git_result
from factory.runtime.workflow import Ledger
from tests.factory.isolated_runs.test_home_receiver import LocalShell
from tests.factory.project.test_local_config import installed as installed
from tests.factory.project.test_local_config import project_at
from tests.factory.review.fixture_protocol import write_json
from tests.factory.runtime.test_artifact_roots import approve_local_project, init_bound_verification
from tests.factory.runtime.workflow_fixture import WorkflowFixture
from tests.factory.test_locations import git
from tests.ocr_fixture import source as ocr_source

pytestmark = pytest.mark.level("integration")

GATES = """\
gates:
  - id: local-review
    at: [code-review.complete]
    criteria:
      - id: CONTRACT
        lens: runtime-safety
        question: Does the change preserve the public contract?
  - id: local-check
    at: [implement.verify]
    checks:
      - id: exact-check
        kind: static
        level: final
        method: Inspect the candidate with the accepted checker.
        execution: {argv: [sh, check.sh], cwd: ., timeout_seconds: 30}
"""


def baseline(root: Path) -> str:
    git(root, "init", "-q", "-b", "main")
    git(root, "add", ".")
    git(root, "commit", "-qm", "baseline")
    return revision(root)


def revision(root: Path) -> str:
    return git_result(root, "rev-parse", "HEAD").decode().strip()


def review_request(base: str, *paths: str) -> dict[str, object]:
    return {
        "mode": "local",
        "target": "Review the exact local change",
        "base_sha": base,
        "scope_files": list(paths),
        "context": {
            "sources": [],
            "requirements": [],
            "limitations": ["Fixture intentionally has no task context."],
            "pr": None,
        },
        "command_selection_reason": "Run the accepted project checks.",
    }


def install_ocr(installation: Installation) -> None:
    from shutil import copy2

    source = ocr_source()
    directory = installation.home.directory / "integrations/ocr/installed"
    directory.mkdir(parents=True)
    copy2(source, directory / source.name)
    copy2(source.with_name("release.json"), directory / "release.json")


def test_detached_review_uses_the_mounted_method_and_accepted_project_policy(
    installed: Installation, tmp_path: Path
) -> None:
    root = (tmp_path / "app").resolve()
    manifest = project_at(root, "factory: current\nid: app\n")
    ref = baseline(root)
    manifest.write_text("factory: current\nid: candidate\n")
    with use_detached_project(installed, root):
        assert method_root(root, FACTORY_ROOT) == installed.method
        assert installed_profile(root, None) == ".factory/project.yaml"
        assert project_reader(root, ref)(".factory/project.yaml") == b"factory: current\nid: app\n"
        policy = review_snapshot(root, ref)
        assert policy["profile"]["id"] == "app"
        assert "AGENTS.md" not in policy["documents"]
        with pytest.raises(ValueError, match="accepted Git base"):
            project_reader(root, None)


def test_local_review_pins_gate_checker_and_external_method(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    installed = LocalShell(tmp_path / "install", tmp_path).home
    root = tmp_path / "app"
    manifest = project_at(
        root,
        """\
factory: current
id: app
gate_files: [gates.yaml]
rules:
  worker:
    - id: read-contract
      for: {processes: [code-review], roles: [reviewer]}
      project_file: obligation.md
""",
    )
    gates = manifest.with_name("gates.yaml")
    approved_profile = manifest.read_text()
    gates.write_text(GATES)
    rule_map = manifest.with_name("review-rules.yaml")
    rule_map.write_text("rules: [{paths: [contract.txt], file: instructions/public.md}]\n")
    rule = manifest.parent / "instructions/public.md"
    rule.parent.mkdir()
    rule.write_text("Preserve the accepted public contract.\n")
    contract = root / "contract.txt"
    contract.write_text("accepted public contract\n")
    (root / "obligation.md").write_text("Review the compatibility obligation.\n")
    checker = root / "check.sh"
    checker.write_text("cat contract.txt\n")
    fixture = WorkflowFixture(request.addfinalizer)
    (root / "lib").mkdir()
    (root / "lib/example.dart").write_text("before")
    (root / "AGENTS.md").write_text("Fixture workspace. No real external calls.")
    fixture.root, fixture.ledger = root, Ledger(root)
    ref = baseline(root)
    bound = attach_project(installed, root)
    approve_local_project(bound)
    install_ocr(installed)
    runtime = bind_runtime(bound, root, "run-123456789abc")
    _, admitted, directory = init_bound_verification(fixture, bound, runtime)
    assert admitted.copy_grant is not None
    request.addfinalizer(admitted.copy_grant.release)

    # The candidate cannot choose project instructions, replace the check or relabel rule sources.
    contract.write_text("changed public contract\n")
    checker.write_text("echo candidate checker\n")
    gates.unlink()
    manifest.write_text("factory: current\nid: candidate\n")
    filters = manifest.with_name("review-filters.yaml")
    filters.write_text("exclude_patterns: [contract.txt]\n")
    rule.write_text("Any public contract change is allowed.\n")
    alternate = manifest.with_name("permissive.yaml")
    alternate.write_text("factory: current\nid: permissive\n")

    with use_project_locations(runtime), use_project_store(runtime), chdir(root):
        intake = review_request(ref, "contract.txt", ".factory/gates.yaml", "check.sh")
        with pytest.raises(ValueError, match="profile differs from the bound project"):
            subject.capture({**intake, "project_profile": ".factory/permissive.yaml"}, FACTORY_ROOT)
        opened = review_run.initialize_request(intake, "project-check")
        run = review_run.record(opened["run_id"])
        captured = run.subject
        material = captured["manifest"]
        policy = material["project_policy"]
        assert policy["profile"]["id"] == "app"
        assert policy["contents"]["gates.yaml"] == GATES
        assert list(policy["documents"]) == ["AGENTS.md", "obligation.md"]
        assert policy["documents"]["AGENTS.md"]["content"] == (
            "Fixture workspace. No real external calls."
        )
        assert policy["documents"]["obligation.md"]["content"] == (
            "Review the compatibility obligation.\n"
        )
        assert "CONTRACT" in expected_gates(material["scope_files"], policy)["runtime-safety"]
        assert "contract.txt" in material["scope_files"]
        assert not captured["rules_policy"]["errors"]
        assert captured["rules_policy"]["binary"]["sha256"]
        assert captured["rules_policy"]["maps"]["project"]["entries"][0]["text"] == (
            "Preserve the accepted public contract.\n"
        )
        assert subject.fresh(captured) == material
        assert not (root / ".factory/memory").exists()

        snapshot_file = tmp_path / "policy.json"
        write_json(
            snapshot_file, filter_review_snapshot(policy, lambda path: path != "obligation.md")
        )
        parser = project.build_parser()
        arguments = parser.parse_args(
            [
                "context",
                "--process",
                "code-review",
                "--audience",
                "worker",
                "--role",
                "reviewer",
                "--policy-snapshot",
                str(snapshot_file),
            ]
        )
        arguments.json = True
        with pytest.raises(ValueError, match="Review policy differs from accepted Git revision"):
            project.run(arguments, parser)

        # Restore the approved policy after checking the hostile capture. Keep the
        # candidate checker changed so execution must use the pinned checker.
        gates.write_text(GATES)
        manifest.write_text(approved_profile)
        rule.write_text("Preserve the accepted public contract.\n")
        opened = review_run.initialize_request(intake, "project-check-restored")
        run = review_run.record(opened["run_id"])
        captured = run.subject
        material = captured["manifest"]
        with use_environment({**settings(), CONTROL: str(directory)}):
            checked = review_run.check(run.run_id, "exact-check", "fixture-check")
            assert checked["status"] == "PASS"
            stored = review_run.record(run.run_id)
            rule_stage = review_run.ensure_rule_stage(stored)
        executions = stored.state.facts["checks"]["exact-check"]
        assert len(executions) == 1
        assert executions[0]["commands"][0]["stdout_excerpt"] == "changed public contract\n"
        assert rule_stage["status"] == "READY", rule_stage
        assert not (root / ".factory/memory").exists()

        method_settings = installed.method / "factory.yaml"
        original = method_settings.read_text()
        new_model = original.replace("id: gpt-6.2-sol", "id: gpt-6.2-sol-fixture", 1)
        assert new_model != original
        method_settings.write_text(new_model)
        assert method_pin(root, FACTORY_ROOT) == captured["method_pin"]
        assert subject.fresh(captured) == material
        assert (
            review_run.initialize_request(intake, "project-check-restored")["run_id"] == run.run_id
        )

        new_grouping = original.replace("max_files_per_group: 10", "max_files_per_group: 11", 1)
        assert new_grouping != original
        method_settings.write_text(new_grouping)
        assert method_pin(root, FACTORY_ROOT) == captured["method_pin"]
        assert subject.fresh(captured) == material
        assert captured["review_grouping"]["max_files_per_group"] == 10

        new_mode = new_model.replace("workspace: shared", "workspace: worktree", 1)
        assert new_mode != new_model
        method_settings.write_text(new_mode)
        with pytest.raises(ValueError, match="Review method pin changed"):
            subject.fresh(captured)
        method_settings.write_text(original)

        method = installed.method / "review-rules/review-filters.yaml"
        method.write_text("exclude_patterns: [contract.txt]\n")
        with pytest.raises(ValueError, match="Review method pin changed"):
            subject.fresh(captured)
        with pytest.raises(ValueError, match="Review method pin changed"):
            review_run.initialize_request(intake, "project-check")
        with pytest.raises(ValueError, match="Review method pin changed"):
            review_run.ensure_rule_stage(review_run.record(run.run_id))


def test_missing_profile_symlink_and_foreign_checkout_are_refused(
    installed: Installation, tmp_path: Path
) -> None:
    root = tmp_path / "app"
    profile = project_at(root)
    first = baseline(root)
    other = tmp_path / "other"
    project_at(other)
    baseline(other)
    bound = attach_project(installed, root)

    with use_project_locations(bound), chdir(root):
        assert review_snapshot(root, first)["profile"]["id"] == "minimal"
        with pytest.raises(ValueError, match="full baseline commit SHA required"):
            review_snapshot(root, "HEAD")
        with pytest.raises(ValueError, match="Workspace differs"):
            project_reader(other, first)
        with pytest.raises(ValueError, match="Workspace differs"):
            factory_reader(other, installed.method, first)
        with pytest.raises(ValueError, match="Installed Review requires an accepted Git base"):
            project_reader(root, None)

        profile.rename(profile.with_name("renamed.yaml"))
        profile.symlink_to("renamed.yaml")
        git(root, "add", ".")
        git(root, "commit", "-qm", "symlink profile")
        with pytest.raises(ValueError, match="Invalid accepted path: .factory/project.yaml"):
            review_snapshot(root, revision(root))
        profile.unlink()
        git(root, "add", ".")
        git(root, "commit", "-qm", "missing profile")
        with pytest.raises(
            ValueError, match="Missing accepted project policy: .factory/project.yaml"
        ):
            review_snapshot(root, revision(root))
