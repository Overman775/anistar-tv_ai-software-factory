from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from factory.database.sqlite import sqlite_diagnostic_journal as journal
from factory.database.sqlite import sqlite_history_repository
from factory.database.sqlite.adapter import use_project_store
from factory.diagnostics.diagnostic_journal import LogRow
from factory.environment import use_environment
from factory.locations import resolve_project
from factory.logging_config import diagnostic_operation
from factory.project.profile_io import use_project_locations
from factory.runtime.lessons import search_lessons
from factory.runtime.observability import acpx_usage as telemetry
from factory.runtime.observability import export_policy
from tests.factory.isolated_runs.test_apply_result import RUN, create
from tests.factory.isolated_runs.test_home_receiver import LocalShell
from tests.factory.isolated_runs.test_public_intake import Intake
from tests.factory.runtime import workflow_fixture
from tests.factory.test_locations import git


def _installed_cli(
    shell: LocalShell, cwd: Path, *args: str, code: int = 0
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [str(shell.launcher), *args],
        cwd=cwd,
        env=shell.env,
        capture_output=True,
        text=True,
        check=False,
        timeout=25,
    )
    assert result.returncode == code, (result.stdout, result.stderr)
    return result


def _recording_transport(shell: LocalShell, path: Path) -> None:
    site = (
        shell.python.parent.parent
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    (site / "sitecustomize.py").write_text("""
import http.client
import json
import os
import subprocess
import sys
from pathlib import Path

def observe_credential(event, args):
    target = os.environ.get("OTLP_FIXTURE_WATCH_CREDENTIAL")
    if event == "open" and target and args[0] == target:
        Path(os.environ["HOME"], "credential-file-opened").touch()

sys.addaudithook(observe_credential)

class RecordingConnection:
    def __init__(self, host, port, timeout):
        self.status = 200
        self.length = 0

    def request(self, method, path, body, headers):
        with Path(os.environ["OTLP_FIXTURE_RECORDS"]).open("a") as stream:
            stream.write(json.dumps([path, body.hex(), headers.get("Authorization")]) + "\\n")
        if path == "/v1/logs" and (profile := os.environ.get("OTLP_FIXTURE_CHANGE_PROFILE")):
            with Path(profile).open("a") as stream:
                stream.write("# changed during delivery\\n")
        if path == "/v1/logs" and (binding := os.environ.get("OTLP_FIXTURE_EXTRA_BINDING")):
            Path(binding).rename(os.environ["OTLP_FIXTURE_PROJECT_ALIAS"])
        if path == "/v1/logs" and (owner := os.environ.get("OTLP_FIXTURE_CHANGE_OWNER")):
            subprocess.run(
                ["git", "-C", owner, "config", "--local", "factory.controlServiceUid", "invalid"],
                check=True,
            )

    def getresponse(self):
        return self

    def getheader(self, header, default=None):
        return "application/x-protobuf" if header == "Content-Type" else default

    def read(self, n):
        return b""

    def close(self):
        pass

http.client.HTTPConnection = RecordingConnection
http.client.HTTPSConnection = RecordingConnection
""")
    shell.env["OTLP_FIXTURE_RECORDS"] = str(path)


def _fixture_inventory(root: Path) -> dict[Path, str]:
    return {
        path.relative_to(root): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file()
    }


def _promisor_object_check(
    shell: LocalShell, root: Path, state: Path, record: Path, tmp_path: Path
) -> None:
    marker = shell.bin / "git-remote-o3record"
    marker.write_text('#!/bin/sh\ntouch "$HOME/promisor-called"\nexit 31\n')
    marker.chmod(0o700)
    for key, value in (
        ("core.repositoryformatversion", "1"),
        ("extensions.partialClone", "fixture"),
        ("remote.fixture.promisor", "true"),
        ("remote.fixture.url", "o3record::synthetic"),
        ("protocol.o3record.allow", "always"),
    ):
        git(root, "config", "--local", key, value)
    complete = _installed_cli(shell, root, "telemetry", "show", "--run", RUN)
    assert json.loads(complete.stdout)["observations"]
    oid = subprocess.run(
        ["git", "rev-parse", "HEAD:.factory/project.yaml"],
        cwd=root,
        env=shell.env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    objects = root / ".git/objects"
    (objects / oid[:2] / oid[2:]).rename(tmp_path / "unavailable-profile-object")
    before_objects = _fixture_inventory(objects)
    before_state = _fixture_inventory(state)
    before_posts = record.read_bytes()
    shell.env["OTLP_FIXTURE_WATCH_CREDENTIAL"] = str(shell.home.method / ".env")
    for args in ((), ("journal",), ("show", "--run", RUN)):
        refused = _installed_cli(shell, root, "telemetry", *args, "--json", code=1)
        error = json.loads(refused.stdout)["error"]
        assert error["code"] == "invalid_operation"
        assert "committed Git objects available locally" in error["message"]
        assert refused.stderr == ""
        assert str(root) not in refused.stdout + refused.stderr
    plain = _installed_cli(shell, root, "telemetry", code=1)
    assert "committed Git objects available locally" in plain.stderr
    assert str(root) not in plain.stderr
    assert not (tmp_path / "promisor-called").exists()
    assert not (tmp_path / "credential-file-opened").exists()
    assert record.read_bytes() == before_posts
    assert _fixture_inventory(objects) == before_objects
    assert _fixture_inventory(state) == before_state


@pytest.mark.level("integration")
@pytest.mark.skipif(os.name != "posix", reason="Installed Local launcher uses POSIX")
def test_installed_telemetry_binds_local_reads_and_explicit_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = create(tmp_path, monkeypatch, private=False)
    shell, root = repo.shell, repo.root
    second = tmp_path / "second"
    second.mkdir()
    other = Intake(shell.home, second)
    other.profile.write_text(other.profile.read_text().replace("id: intake", "id: second"))
    other.commit()
    other.approve()
    second_locations = resolve_project(shell.home, other.root)
    assert second_locations is not None
    worktree = tmp_path / "unbound-worktree"
    git(root, "worktree", "add", "--detach", str(worktree), "HEAD")
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    git(unrelated, "init", "-q")

    record = tmp_path / "recorded-otlp.jsonl"
    _recording_transport(shell, record)
    secret = "SYNTHETIC-OTLP-CREDENTIAL"
    query = "SYNTHETIC-PRIVATE-SEARCH-QUERY"
    settings = shell.home.method / "factory.yaml"
    original = yaml.safe_load(settings.read_text())
    options = {
        **original,
        "telemetry": {
            "enabled": False,
            "endpoint": "http://127.0.0.1:1/v1/traces",
            "headers": {"Authorization": "${env:FIXTURE_OTLP_TOKEN}"},
        },
        "logs": {
            "enabled": False,
            "endpoint": "http://127.0.0.1:1/v1/logs",
            "headers": {"Authorization": "${env:FIXTURE_OTLP_TOKEN}"},
        },
    }
    settings.write_text(yaml.safe_dump(options))
    # Reading this directory as a credential file would fail.
    disabled = _installed_cli(
        shell,
        other.root,
        "telemetry",
        "--workspace",
        str(root),
        "--env-file",
        str(tmp_path),
        "--json",
    )
    assert json.loads(disabled.stdout) == {
        "status": "disabled",
        "consumer": "default",
        "follow": False,
        "project_id": "intake",
    }
    help_result = _installed_cli(shell, unrelated, "help", "telemetry", "--json")
    assert "factory telemetry" in help_result.stdout
    show = _installed_cli(
        shell,
        other.root,
        "telemetry",
        "--env-file",
        str(tmp_path),
        "show",
        "--workspace",
        str(root),
        "--run",
        RUN,
    )
    assert json.loads(show.stdout)["observations"]
    foreign = _installed_cli(shell, other.root, "telemetry", "show", "--run", RUN, "--json", code=1)
    assert json.loads(foreign.stdout)["error"]["code"] == "observation_not_found"
    for cwd in (worktree, unrelated):
        denied = _installed_cli(shell, cwd, "telemetry", "journal", "--json", code=1)
        assert json.loads(denied.stdout)["error"]["code"] == "invalid_operation"
    assert not record.exists()

    options["telemetry"]["enabled"] = True
    options["logs"]["enabled"] = True
    settings.write_text(yaml.safe_dump(options))
    with (
        use_environment({}),
        patch.object(export_policy, "development_install", return_value=False),
    ):
        for locations, count in ((repo.locations, 1), (second_locations, 2)):
            checkout = locations.workspace.root.directory
            with use_project_store(locations), use_project_locations(locations):
                for index in range(count):
                    search_lessons(checkout, f"{query}-{index}")
        with use_project_store(repo.locations), use_project_locations(repo.locations):
            with diagnostic_operation(root, "context"):
                pass
            payload = journal.snapshot(root)[-1]
            journal.append(root, "bulk", [LogRow(payload, None, None, True)] * 129, 1)
    local = _installed_cli(
        shell, root, "telemetry", "--env-file", str(tmp_path), "journal", "--json"
    )
    assert len(json.loads(local.stdout)) >= 129
    missing = _installed_cli(shell, root, "telemetry", "--json", code=1)
    assert json.loads(missing.stdout)["error"]["code"] == "missing_telemetry_credential"
    assert not record.exists()
    assert "FIXTURE_OTLP_TOKEN" not in missing.stdout + missing.stderr

    (shell.home.method / ".env").write_text(f"FIXTURE_OTLP_TOKEN={secret}\n")
    approved = repo.intake.profile.read_bytes()
    shell.env["OTLP_FIXTURE_CHANGE_PROFILE"] = str(repo.intake.profile)
    changed = _installed_cli(shell, root, "telemetry", "--json", code=1)
    assert json.loads(changed.stdout)["error"]["code"] == "invalid_operation"
    assert secret not in changed.stdout + changed.stderr
    del shell.env["OTLP_FIXTURE_CHANGE_PROFILE"]
    first = [json.loads(line) for line in record.read_text().splitlines()]
    assert [path for path, _, _ in first] == ["/v1/traces", "/v1/logs"]
    assert all(query.encode() not in bytes.fromhex(body) for _, body, _ in first)
    assert all(header == secret for _, _, header in first)

    repo.intake.profile.write_bytes(approved)
    duplicate = tmp_path / "duplicate-attachment"
    duplicate.mkdir()
    alias = shell.home.projects / ("a" * 32)
    binding = json.loads((repo.locations.control_state / "binding.json").read_bytes())
    (duplicate / "binding.json").write_text(json.dumps({**binding, "local_id": alias.name}))
    shell.env["OTLP_FIXTURE_EXTRA_BINDING"] = str(duplicate)
    shell.env["OTLP_FIXTURE_PROJECT_ALIAS"] = str(alias)
    ambiguous = _installed_cli(shell, root, "telemetry", "--consumer", "recheck", "--json", code=1)
    assert json.loads(ambiguous.stdout)["error"]["code"] == "invalid_operation"
    assert alias.exists()
    alias.rename(duplicate)
    del shell.env["OTLP_FIXTURE_EXTRA_BINDING"]
    after_ambiguity = record.read_text().splitlines()
    assert [json.loads(line)[0] for line in after_ambiguity[len(first) :]] == [
        "/v1/traces",
        "/v1/logs",
    ]
    _installed_cli(shell, root, "telemetry", "--consumer", "recheck", "--json")
    after_resume = record.read_text().splitlines()
    assert [json.loads(line)[0] for line in after_resume[len(after_ambiguity) :]] == ["/v1/logs"]

    shell.env["OTLP_FIXTURE_CHANGE_OWNER"] = str(root)
    revoked = _installed_cli(shell, root, "telemetry", "--consumer", "owner", "--json", code=1)
    assert json.loads(revoked.stdout)["error"]["code"] == "invalid_operation"
    owner = subprocess.run(
        ["git", "config", "--local", "--get", "factory.controlServiceUid"],
        cwd=root,
        env=shell.env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert owner.stdout.strip() == "invalid"
    after_revocation = record.read_text().splitlines()
    assert [json.loads(line)[0] for line in after_revocation[len(after_resume) :]] == [
        "/v1/traces",
        "/v1/logs",
    ]
    git(root, "config", "--local", "--unset", "factory.controlServiceUid")
    del shell.env["OTLP_FIXTURE_CHANGE_OWNER"]
    _installed_cli(shell, root, "telemetry", "--consumer", "owner", "--json")
    after_owner_resume = record.read_text().splitlines()
    assert [json.loads(line)[0] for line in after_owner_resume[len(after_revocation) :]] == [
        "/v1/logs"
    ]

    peer = _installed_cli(shell, other.root, "telemetry", "--json")
    assert json.loads(peer.stdout)["project_id"] == "second"
    peer_records = [json.loads(line) for line in record.read_text().splitlines()][
        len(after_owner_resume) :
    ]
    assert [path for path, _, _ in peer_records] == ["/v1/traces", "/v1/traces"]
    assert all(query.encode() not in bytes.fromhex(body) for _, body, _ in peer_records)
    assert secret not in peer.stdout + peer.stderr

    settings.write_text("logs: [SYNTHETIC-PRIVATE-MALFORMED-YAML")
    malformed = _installed_cli(shell, other.root, "telemetry", "--json", code=1)
    assert json.loads(malformed.stdout)["error"]["code"] == "invalid_telemetry_config"
    assert "SYNTHETIC-PRIVATE-MALFORMED-YAML" not in malformed.stdout + malformed.stderr
    local_while_malformed = _installed_cli(shell, root, "telemetry", "journal", "--json")
    assert len(json.loads(local_while_malformed.stdout)) >= 129
    show_while_malformed = _installed_cli(shell, root, "telemetry", "show", "--run", RUN)
    assert json.loads(show_while_malformed.stdout)["observations"]
    settings.write_text(yaml.safe_dump(options))
    _promisor_object_check(shell, root, repo.locations.control_state, record, tmp_path)


class TelemetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = workflow_fixture.WorkflowFixture(self.addCleanup, programmatic=True)
        self.f.init()
        self.f.claim("write-label")
        self.state = self.f.ledger.read()
        self.dispatch = self.state["nodes"]["write-label"]
        self.cwd = self.state["workspace"]
        self.state["config"]["acpx"] = {
            "command": "acpx",
            "connections": {"sessions": {"command": "fake", "max_parallel_agents": 1}},
        }
        self.name = f"{self.state['run_id']}-author-e0"
        self.argv = [
            "acpx",
            "--cwd",
            self.cwd,
            "--format",
            "json",
            "sessions",
            "sessions",
            "new",
            "--name",
            self.name,
        ]
        self.state["events"].append(
            {
                "at": 1.0,
                "event": "transport_requested",
                "node": "write-label",
                "operation": "create",
                "dispatch_id": self.dispatch["dispatch_id"],
                "argv": self.argv,
            }
        )

    def record(self, name: str) -> dict[str, object]:
        return {
            "name": name,
            "cwd": self.cwd,
            "acpxRecordId": "record",
            "acpSessionId": "acp",
            "messages": ["secret"],
            "request_token_usage": {
                "r1": {"input_tokens": 10, "output_tokens": 0},
                "r2": {"input_tokens": 20, "cache_read_input_tokens": 0},
            },
            "cumulative_cost": {"amount": 0.02, "currency": "USD"},
        }

    @pytest.mark.level("integration")
    def test_usage_allowlist_and_zero(self) -> None:
        self.state["events"].append(
            {
                "at": 2.0,
                "event": "bound",
                "dispatch_id": self.dispatch["dispatch_id"],
                "node": "write-label",
                "handle": self.name,
                "model": "confirmed-model",
            }
        )
        output = subprocess.CompletedProcess([], 0, stdout=json.dumps(self.record(self.name)))
        with patch(
            "factory.runtime.observability.acpx_usage.acpx_session_probe", return_value=output
        ) as run:
            result = telemetry.collect(self.state)
        sessions = result["sessions"]
        assert isinstance(sessions, list)
        session = sessions[0]
        self.assertEqual(
            session["request_token_usage"],
            self.record(self.name)["request_token_usage"],
        )
        self.assertEqual(session["cumulative_cost"], {"amount": 0.02, "currency": "USD"})
        self.assertNotIn("messages", str(result))
        self.assertEqual(session["attempts"][0]["dispatch_id"], self.dispatch["dispatch_id"])
        self.assertEqual(session["attempts"][0]["transport"], "acp")
        self.assertEqual(session["attempts"][0]["effective_model"], "confirmed-model")
        self.assertEqual(run.call_args.args[0][-4:], ["sessions", "sessions", "show", self.name])

    @pytest.mark.level("integration")
    def test_replaced_timeout_and_missing_cost(self) -> None:
        old = self.state["events"][-1]
        name = self.name[:-1] + "1"
        previous = deepcopy(self.dispatch)
        previous["handle"] = self.name
        current = deepcopy(self.dispatch)
        current["dispatch_id"] = "second-dispatch"
        current["handle"] = name
        self.state["nodes"]["write-label"] = current
        self.state["events"].extend(
            [
                {"at": 2.0, "event": "invalidated", "node": "write-label", "previous": previous},
                {
                    "at": 3.0,
                    "event": "reserved",
                    "node": "write-label",
                    "dispatch_id": "second-dispatch",
                },
                {**old, "dispatch_id": "second-dispatch", "argv": [*self.argv[:-1], name]},
                old,  # Late polling of the original dispatch must keep its owner.
            ]
        )
        record = self.record(name)
        del record["cumulative_cost"]
        responses = [
            subprocess.TimeoutExpired("acpx", 2),
            subprocess.CompletedProcess([], 0, stdout=json.dumps(record)),
        ]
        with patch(
            "factory.runtime.observability.acpx_usage.acpx_session_probe", side_effect=responses
        ) as run:
            result = telemetry.collect(self.state)
        sessions = result["sessions"]
        assert isinstance(sessions, list)
        self.assertEqual([s["collection"] for s in sessions], ["unavailable", "ok"])
        self.assertNotIn("cumulative_cost", sessions[1])
        self.assertEqual(sessions[0]["collection_error"], "timeout")
        self.assertNotIn("collection_error", sessions[1])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(sessions[0]["attempts"][0]["dispatch_id"], previous["dispatch_id"])
        self.assertEqual(sessions[1]["attempts"][0]["dispatch_id"], "second-dispatch")

    @pytest.mark.level("integration")
    def test_only_explicit_bridge_decodes_prompt_partition_and_proven_zero(self) -> None:
        acpx = self.state["config"]["acpx"]
        acpx["connections"]["sessions"]["usage_basis"] = "opencode-acp-usage-v1"
        raw = self.record(self.name) | {
            "request_token_usage": {
                "complete": {
                    "input_tokens": 10,
                    "output_tokens": 4,
                    "cache_read_input_tokens": 30,
                    "cache_creation_input_tokens": 2,
                    "thought_tokens": 3,
                    "total_tokens": 49,
                },
                "zero": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                "mismatch": {"input_tokens": 10, "output_tokens": 4, "total_tokens": 70},
            },
        }
        result = subprocess.CompletedProcess([], 0, stdout=json.dumps(raw))
        with patch(
            "factory.runtime.observability.acpx_usage.acpx_session_probe", return_value=result
        ):
            (session,) = telemetry.ArchiveUsage.model_validate(
                telemetry.collect(self.state)
            ).sessions
            acpx["connections"]["sessions"].pop("usage_basis")
            (unknown,) = telemetry.ArchiveUsage.model_validate(
                telemetry.collect(self.state)
            ).sessions
        normalized = session.normalized_usage
        assert normalized is not None
        self.assertEqual(set(normalized), {"complete", "zero"})
        self.assertEqual(normalized["complete"]["input_tokens"], 42)
        self.assertEqual(normalized["complete"]["output_tokens"], 7)
        self.assertEqual(normalized["zero"]["cache_read_input_tokens"], 0)
        assert unknown.request_token_usage is not None
        self.assertIsNone(unknown.normalized_usage)
        self.assertNotIn(
            "input_tokens", unknown.prompt_counters(unknown.request_token_usage["complete"])
        )
        assert session.request_token_usage is not None
        self.assertIsNone(session.request_token_usage["zero"].cache_read_input_tokens)

    @pytest.mark.level("integration")
    def test_malformed_and_identity_mismatch(self) -> None:
        for output in ("{}", json.dumps(self.record("wrong")), "not json"):
            with (
                self.subTest(output=output),
                patch(
                    "factory.runtime.observability.acpx_usage.acpx_session_probe",
                    return_value=subprocess.CompletedProcess([], 0, stdout=output),
                ),
            ):
                sessions = telemetry.collect(self.state)["sessions"]
                assert isinstance(sessions, list)
                self.assertEqual(sessions[0]["collection"], "unavailable")

    @pytest.mark.level("integration")
    def test_archive_retry_and_cleanup(self) -> None:
        profile = self.f.config["profiles"][self.dispatch["profile"]]
        model = self.f.config["models"][profile["model"]]["id"] or "fixture"
        self.f.ledger.bind("write-label", "handle", model)
        # Fresh fixture avoids active dispatch and checks committed archive recovery.
        self.f.ledger.finish("write-label", self.f.report("write-label", "BLOCKED"))
        with (
            patch(
                "factory.runtime.observability.acpx_usage.collect",
                return_value={"run_id": self.state["run_id"], "sessions": []},
            ) as collect,
            patch(
                "factory.database.sqlite.sqlite_history_repository.confirmed_files",
                side_effect=OSError("interrupted"),
            ),
            self.assertRaises(OSError),
        ):
            self.f.ledger.archive("cancelled", "done")
        with patch(
            "factory.runtime.observability.acpx_usage.collect",
            return_value={"run_id": self.state["run_id"], "sessions": []},
        ):
            archive = Path(self.f.ledger.archive("cancelled", "done"))
        self.assertEqual(collect.call_count, 1)
        self.assertEqual(
            json.loads(
                sqlite_history_repository.member(
                    self.f.root,
                    self.state["run_id"],
                    f".factory/memory/history/{self.state['run_id']}/usage.acpx.json",
                )
            )["sessions"],
            [],
        )
        self.f.ledger.clean()
        self.assertTrue(archive.is_file())
