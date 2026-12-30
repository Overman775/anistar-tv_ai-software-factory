"""Exercise the installed Local admission, helper and check path with synthetic receipts."""

import os
import shlex
import shutil
import sys
from pathlib import Path

import pytest
import yaml
from pydantic import TypeAdapter

from factory.checks.contracts import ExecutableCheck
from tests.factory.isolated_runs.test_home_receiver import (
    NATIVE_PACKET_CLIENT,
    LocalShell,
    eventually,
)
from tests.factory.isolated_runs.test_public_intake import Intake
from tests.factory.isolated_runs.test_pydantic_plans import CODEX, FAKE_LOGIN, codex_response
from tests.factory.isolated_runs.test_pydantic_worker import PASS, completion, configure

pytestmark = [
    pytest.mark.level("e2e"),
    pytest.mark.skipif(
        sys.platform not in {"darwin", "linux"} or os.geteuid() == 0 or not shutil.which("codex"),
        reason="Requires an unprivileged Local host and codex sandbox",
    ),
]


def _sandbox_cli() -> str:
    executable = shutil.which("codex")
    assert executable
    return "#!/bin/sh\n" + f'if test "$1" = sandbox; then exec {shlex.quote(executable)} "$@"; fi\n'


def _controller(shell: LocalShell, *, repair: bool, codex: bool) -> None:
    """Real Local tools. Synthetic HTTP exchanges and no model CLI login."""
    cli = shell.bin / "codex"
    cli.write_text(_sandbox_cli() + "exit 1\n")
    cli.chmod(0o700)
    controller = shell.home.engine / "factory/isolated_runs/pydantic_worker/controller.py"
    command = 'test -z "$OPENROUTER_API_KEY$CODEX_HOME" && printf label > lib/example.dart'
    if codex:
        cli.write_text(
            _sandbox_cli()
            + 'test "$*" = "login status" || exit 1\necho "Logged in using ChatGPT"\n'
        )
        cli.chmod(0o700)
        home = Path(shell.env["HOME"]) / ".codex"
        home.mkdir()
        (home / "auth.json").write_text(FAKE_LOGIN)
        events = [
            codex_response("shell", {"command": command}).text,
            codex_response("return_report", PASS).text,
        ]
        with controller.open("a", encoding="utf-8") as target:
            target.write(f"""
_actual = invoke
async def invoke(*args):
    replies = iter({events!r})
    def send(request):
        assert request.headers["authorization"] == "Bearer fixture-only"
        return httpx2.Response(200, headers={{"content-type":"text/event-stream"}}, text=next(replies))
    return await _actual(*args, transport=httpx2.MockTransport(send))
""")
        return
    shell.env["OPENROUTER_API_KEY"] = "fixture-controller-key"
    replies = [
        completion("shell", {"command": command}).json(),
        completion("return_report", PASS, 2).json(),
    ]
    with controller.open("a", encoding="utf-8") as target:
        target.write(f"""
import os
_actual = invoke
async def invoke(*args):
    rows={replies!r}
    if {repair!r} and args[1]["generation"] == 0:
        function=rows[0]["choices"][0]["message"]["tool_calls"][0]["function"]
        function["arguments"]=function["arguments"].replace("printf label ", "printf wrong ")
    replies = iter(rows)
    def send(request):
        assert "OPENROUTER_API_KEY" not in os.environ
        assert request.headers["authorization"] == "Bearer fixture-controller-key"
        return httpx2.Response(200, json=next(replies))
    return await _actual(*args, transport=httpx2.MockTransport(send))
""")


def _verifier(shell: LocalShell) -> None:
    """A read-only peer using the installed Codex protocol, with no real login."""
    client = shell.bin / "codex"
    bridge = NATIVE_PACKET_CLIENT.replace(
        'while part["next"] is not None:',
        'packet = part["content"]\nwhile part["next"] is not None:',
    ).replace('call("ack_packet"', '    packet += part["content"]\ncall("ack_packet"')
    code = (
        r"""
import json, os, pathlib, re, subprocess, sys
assert "OPENROUTER_API_KEY" not in os.environ
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.179.0")
    sys.exit(0)
if sys.argv[1:] == ["login", "status"]:
    sys.exit(0)
assert sys.argv[1] == "exec"
sys.stdin.buffer.read()
args = json.loads(next(v.split("=",1)[1] for v in sys.argv if v.startswith("mcp_servers.factory.args=")))
node,dispatch = args[-2:]
assert node == "verifier-label"
"""
        + bridge
        + r"""
assert pathlib.Path("lib/example.dart").read_text() == "label"
run = re.search(r"^- run_id = (\S+)",packet,re.M)[1]
source = packet.split("\n- source\n",1)[1]
digest = re.search(r"^  - hash = ([a-f0-9]{64})$",source,re.M)[1]
assessments = {}
for key, suffix in [("task-goal",""),("AC-01","#AC-01")]:
    ref = "implement:" + run + "/request" + suffix
    assert ref in packet
    assessments[key] = {"source": ref, "status": "confirmed",
       "observation":"Read label from lib/example.dart on the current candidate.",
       "evidence":["lib/example.dart:1"]}
engine = re.search(r"^\s*- execution_id = ([a-f0-9]{64})$",packet,re.M)[1]
draft = {"run_id":run, "node_id":node, "dispatch_id":dispatch,
     "source_hash":digest, "terminal":True, "outcome":"PASS",
     "summary":"Confirmed label.", "stage_result":"VERIFIED",
     "verifier_assessments":assessments}
try:
    call("submit_report", draft=draft, receipt_ids=[engine])
except AssertionError as exc:
    assert "receipt_ids=[]" in str(exc), exc
else:
    raise AssertionError("Verifier claimed an engine receipt")
call("submit_report", draft=draft, receipt_ids=[])
bridge.stdin.close()
assert bridge.wait(timeout=5)==0
for event in ({"type":"thread.started","thread_id":dispatch},
              {"type":"turn.started"},{"type":"turn.completed","usage":{}}):
    print(json.dumps(event),flush=True)
"""
    )
    client.write_text(
        _sandbox_cli() + f'exec {shlex.quote(str(shell.python))} -I -c {shlex.quote(code)} "$@"\n'
    )
    client.chmod(0o700)


@pytest.mark.parametrize(
    ("mode", "harness", "mixed", "codex"),
    [
        ("shared", "coder", False, False),
        ("worktree", "freehand", False, False),
        ("worktree", "coder", True, False),
        ("shared", "freehand", False, True),
    ],
)
def test_installed_submit_has_a_fresh_writer_and_an_independent_check(
    tmp_path: Path, mode: str, harness: str, mixed: bool, codex: bool
) -> None:
    root = tmp_path.resolve()
    shell = LocalShell(root / "home", root)
    intake = Intake(shell.home, root)
    _controller(shell, repair=mixed, codex=codex)
    settings = shell.home.method / "factory.yaml"
    data = yaml.safe_load(settings.read_text())
    configure(data, harness)
    if codex:
        data["models"]["direct"] = {"adapter": "direct", **CODEX.model_dump(exclude_unset=True)}
    if mixed:
        _verifier(shell)
        data["implement"]["review_launch"] = "disabled"
    else:
        del data["implement"]["review_launch"]
        del data["agent_workers"]["verifier"]
    data["telemetry"]["enabled"] = False
    del data["agent_workers"]["teacher"]
    settings.write_text(yaml.safe_dump(data))

    gates = yaml.safe_load(intake.gates.read_text())
    [gate] = gates["gates"]
    behavior = gate["checks"][1]
    command = behavior["execution"]["argv"]
    command[-1] = 'test -z "$OPENROUTER_API_KEY" && ' + command[-1]
    gate["checks"] = [behavior]
    intake.gates.write_text(yaml.safe_dump(gates))
    intake.graph["tasks"]["label"]["required_checks"] = [
        TypeAdapter(ExecutableCheck).validate_python(
            {
                **{key: value for key, value in behavior.items() if key != "level"},
                "category": "project",
                "criteria": ["AC-01"],
            }
        )
    ]
    intake.write()
    source = intake.root / "lib/example.dart"
    source.write_text("before\n")
    intake.commit()
    intake.approve()
    proposal = shell.invoke(intake.root, "propose", "--file", str(intake.file))["id"]
    options = ("--mode", mode) if mode == "worktree" else ()
    args = ("submit", "--accept-local-commit", "--key", "writer", "--task", proposal, *options)
    run_id = shell.invoke(intake.root, *args)["id"]
    assert shell.invoke(intake.root, *args)["id"] == run_id
    status = eventually(
        lambda: shell.invoke(intake.root, "status", run_id),
        lambda row: row.get("finished_at") is not None or row.get("question") is not None,
        timeout=155,
    )
    assert status.get("result") and status["result"]["outcome"] == "completed", status
    archive = shell.invoke(intake.root, "verify", run_id)
    assert archive["integrity"] == "valid" and archive["registry_match"] == "matched"
    outcomes = [
        item["outcome"]
        for item in archive["checks"]
        if item["command_sha256"] is not None and item["check_id"] == "behavior"
    ]
    assert "PASS" in outcomes
    assert source.read_text() == ("label" if mode == "shared" else "before\n")
    if mixed:
        assert status["journal_status"]["nodes"]["work-label"]["attempt"] == 2
        assert status["journal_status"]["nodes"]["verifier-label"]["status"] == "done"
    elif codex:
        assert (root / ".codex/auth.json").read_text() == FAKE_LOGIN
    else:
        assert not (root / ".codex/auth.json").exists()
    assert all(
        b"fixture-controller-key" not in f.read_bytes() and b"fixture-only" not in f.read_bytes()
        for f in root.rglob("*")
        if f.is_file()
        and not f.is_symlink()
        and "engine" not in f.parts
        and ".venv" not in f.parts
        and f != root / ".codex/auth.json"
    )
