"""Run and observe the Implement Runtime inside its own environment."""

import argparse
import os
import stat
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Never

from factory.contracts.admission import (
    WorkerConfirmation,
    WorkerScope,
    WorkerTicket,
)
from factory.database.sqlite.adapter import use_installed_project
from factory.isolated_runs import binding as binding_rules
from factory.isolated_runs.binding import read_binding
from factory.isolated_runs.contracts import (
    COLLECT_REQUEST_BYTES,
    CollectRequest,
    QuestionExpiry,
    Run,
    TerminalObserveRequest,
    decode_collect,
    read_graph,
)
from factory.isolated_runs.service import (
    protected_directory,
    require_installed_interpreter,
)
from factory.locations import Installation, ProjectLocations, physical_checkout, resolve_project
from factory.paths import RUNTIME, RUNTIME_PYTHON, SCRATCH, WORKSPACE
from factory.project.profile_io import bound_project_locations
from factory.runtime.workflow_core import (
    relative,
    require,
)


@contextmanager
def _detached_receiver_scope(args: argparse.Namespace) -> Iterator[None]:
    from factory.database.sqlite.adapter import use_detached_store
    from factory.project.profile_io import use_detached_project
    from factory.runtime.workflow_config import METHOD_CONFIG

    require(
        sys.platform == "linux" and os.geteuid() == 0,
        "Detached Docker requires its controller identity",
    )
    directory, workspace = args.path, Path(WORKSPACE)
    require(
        directory == Path(SCRATCH)
        and Path.cwd().resolve() == workspace
        and Path(sys.executable) == Path(RUNTIME_PYTHON),
        "Detached Docker checkout, scratch or interpreter differs",
    )
    protected_directory(directory, os.geteuid(), 0o077)
    protected_directory(workspace, os.geteuid())
    protected_directory(workspace / ".git", os.geteuid())
    checkout = physical_checkout(workspace)
    require(
        checkout.git_dir.directory == workspace / ".git" and not checkout.linked,
        "Detached Docker checkout must own its Git directory",
    )
    info = relative(directory, "start.json").lstat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o077,
        "Detached Docker startup is not private",
    )
    binding = read_binding(directory)
    scope = binding.worker_scope
    require(
        binding.mode == "container"
        and binding.opensandbox == binding.sandbox_worker_groups
        and (
            binding.docker_runtime_sha256 is None
            if binding.opensandbox
            else binding.opensandbox_runtime_sha256 is None
        )
        and binding.workspace == WORKSPACE
        and binding.config_path == METHOD_CONFIG
        and binding.local_generation is None
        and binding.copy_token is None
        and binding.detached_runtime_sha256 == args.detached_runtime
        and binding.base_sha is not None
        and binding.terminal_authority is not None
        and binding.intake is not None
        and scope is not None
        and (scope.address.run_id, scope.resource_id, scope.start_attempt_id)
        == (binding.run_id, binding.resource_id, binding.start_attempt_id)
        and binding_rules.programmatic(binding),
        "Detached Docker startup differs from its approved binding",
    )
    runtime = Path(RUNTIME)
    protected_directory(runtime, os.geteuid())
    if binding.opensandbox:
        marker = runtime / "payload.sha256"
        info = marker.lstat()
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077
            and marker.read_text(encoding="ascii") == binding.opensandbox_runtime_sha256,
            "OpenSandbox Runtime payload differs from its startup binding",
        )
    installation = Installation.installed(runtime, cli_file=Path(__file__).parents[1] / "cli.py")
    with (
        use_detached_project(installation, workspace),
        use_detached_store(installation, workspace, directory),
    ):
        yield


@contextmanager
def _receiver_scope(args: argparse.Namespace) -> Iterator[tuple[Run, binding_rules.Binding] | None]:
    fields = (args.installation_home, args.owner_root, args.local_id, args.generation)
    if args.detached_runtime is not None:
        require(all(value is None for value in fields), "Conflicting receiver selections")
        require(
            args.action
            in {
                "prepare-docker",
                "remote-preflight",
                "remote-run",
                "remote-grant",
                "export-git",
                "start",
                "remote-start",
                "observe",
                "stop",
                "collect",
                "question-expiry",
                "worktree-grant",
                "worktree-confirm",
                "managed-answer",
                "managed-recover",
                "run-check",
            },
            "Unsupported detached container receiver action",
        )
        with _detached_receiver_scope(args):
            yield None
        return
    if all(value is None for value in fields):
        yield None
        return
    require(all(fields), "Incomplete installed receiver selection")
    from factory.database.sqlite.isolated_run_registry import Registry

    installation = Installation.installed(
        args.installation_home, cli_file=Path(__file__).parents[1] / "cli.py"
    )
    require_installed_interpreter(installation)
    control = resolve_project(installation, args.owner_root)
    require(
        control is not None and control.project.local_id == args.local_id,
        "Installed receiver project binding changed",
    )
    assert control is not None
    root = control.project.checkout.root.directory
    workspace = Path.cwd().resolve()
    owner = os.geteuid()
    with use_installed_project(control):
        require(
            bound_project_locations(root) == control, "Installed receiver project binding changed"
        )
        directory = args.path
        run_id = directory.parent.name
        require(
            directory == relative(binding_rules.run_directory(root, run_id), "receiver"),
            "Receiver directory differs from the bound Control location",
        )
        protected_directory(directory, owner, 0o077)
        run, project_id = Registry(root).receiver_identity(run_id)
        require(
            run.id == run_id and run.reserved and run.resource_id == str(workspace),
            "Receiver checkout differs from the reserved Control resource",
        )
        binding = read_binding(directory)
        binding_rules.require_installed_local_run(run)
        expected = binding_rules.receiver_binding(
            run, str(workspace), locations=control, project_id=lambda: project_id
        )
        require(
            binding.local_generation == args.generation == expected.local_generation,
            "Installed receiver generation changed",
        )
        require(binding == expected, "Receiver startup differs from the reserved Control binding")
        config = installation.method / "factory.yaml"
        require(read_graph(config) == run.definition, "Control definition changed since submission")
    # The verified grant selects the workspace. The store pins and rechecks both
    # Git identities and the Runtime record before exposing that selection.
    assert run.copy_grant is not None
    selected = ProjectLocations(installation, control.project, run.copy_grant.checkout, run_id)
    with use_installed_project(selected):
        yield run, binding


def _prepare_docker_entry(args: argparse.Namespace) -> None:
    from factory.isolated_runs import receiver_prepare

    if args.detached_runtime is None:
        receiver_prepare.preflight(args.path, args.reason, managed=True)
        return
    require(not args.reason and not args.details, "Detached Docker preparation takes no override")
    binding = read_binding(args.path)
    require(not binding.opensandbox, "Wrong detached preparation route")
    receiver_prepare.prepare_detached_container(binding)


class _ObserveParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "observation-invalid\n")


def _follow(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    from factory.isolated_runs.observation_stream import (
        ObservationError,
        observation_deadline,
        parse_observation_request,
    )

    try:
        if args.action != "observe" or args.reason is not None or args.details:
            raise ObservationError("invalid")
        request = parse_observation_request(args.follow)
        with observation_deadline(request.lease_ms) as deadline, ExitStack() as stack:
            try:
                stack.enter_context(_receiver_scope(args))
            except OSError, ValueError:
                raise ObservationError("binding") from None
            try:
                from factory.isolated_runs.observation_reader import serve_observation

                serve_observation(args.path, request, sys.stdout.buffer, deadline)
            except ObservationError:
                raise
            except OSError, ValueError:
                raise ObservationError("source") from None
    except ObservationError as exc:
        parser.exit(1, f"{exc}\n")


def _receiver_parser() -> argparse.ArgumentParser:
    following = any(arg == "--follow" or arg.startswith("--follow=") for arg in sys.argv[1:])
    parser = _ObserveParser() if following else argparse.ArgumentParser()
    parser.add_argument("--installation-home", type=Path)
    parser.add_argument("--owner-root", type=Path)
    parser.add_argument("--local-id")
    parser.add_argument("--generation")
    parser.add_argument("--detached-runtime")
    parser.add_argument("--follow")
    parser.add_argument(
        "action",
        choices=(
            "preflight",
            "prepare-worktree",
            "prepare-managed-worktree",
            "prepare-shared",
            "prepare-docker",
            "start",
            "observe",
            "question-expiry",
            "stop",
            "collect",
            "remote-preflight",
            "remote-start",
            "remote-run",
            "remote-grant",
            "worktree-grant",
            "worktree-confirm",
            "managed-answer",
            "managed-recover",
            "run-check",
            "export-git",
        ),
    )
    parser.add_argument("path", type=Path)
    parser.add_argument("reason", nargs="?")
    parser.add_argument("details", nargs="*")
    return parser


def main() -> None:
    parser = _receiver_parser()
    args = parser.parse_args()
    if args.follow is not None:
        _follow(args, parser)
    else:
        _dispatch(args, parser)


def _dispatch(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    try:
        with _receiver_scope(args) as installed:
            match args.action:
                case "preflight":
                    from factory.isolated_runs import receiver_prepare

                    receiver_prepare.preflight(args.path, args.reason)
                case "prepare-worktree":
                    from factory.isolated_runs import receiver_prepare

                    receiver_prepare.preflight(args.path, None, prepare_worktree=True)
                case "prepare-managed-worktree":
                    from factory.isolated_runs import receiver_prepare

                    receiver_prepare.prepare_managed_worktree(args.path)
                case "prepare-shared":
                    from factory.isolated_runs import receiver_prepare

                    receiver_prepare.prepare_shared(args.path)
                case "prepare-docker":
                    _prepare_docker_entry(args)
                case "start":
                    from factory.isolated_runs import receiver_lifecycle

                    receiver_lifecycle.start(args.path, expected_previous=args.reason)
                case "remote-preflight":
                    from factory.isolated_runs import receiver_prepare

                    receiver_prepare.remote_preflight(args.path)
                case "remote-start":
                    require(
                        args.reason and len(args.details) == 1,
                        "Remote start requires resource and attempt IDs",
                    )
                    from factory.isolated_runs import receiver_lifecycle

                    receipt = receiver_lifecycle.remote_start(
                        args.path, args.reason, args.details[0]
                    )
                    print(receipt.model_dump_json() if receipt is not None else "null")
                case "remote-run":
                    from factory.isolated_runs import receiver_lifecycle

                    receiver_lifecycle.start(args.path, remote=True, expected_previous=args.reason)
                case "remote-grant":
                    from factory.isolated_runs import receiver_commands

                    require(
                        args.reason and len(args.details) == 3,
                        "Remote grant requires resource, attempt, request and digest",
                    )
                    receiver_commands.remote_grant(args.path, args.reason, *args.details)
                case "observe":
                    _print_observation(args)
                case "question-expiry":
                    from factory.isolated_runs import receiver_commands

                    require(
                        args.reason and not args.details, "Question expiry requires one command"
                    )
                    expiry = QuestionExpiry.model_validate_json(args.reason)
                    print(receiver_commands.question_expiry(args.path, expiry).model_dump_json())
                case "stop":
                    require(args.reason, "Stop requires an owner reason")
                    require(len(args.details) <= 1, "Stop accepts only the bound Runtime identity")
                    scope = (
                        WorkerScope.model_validate_json(args.details[0]) if args.details else None
                    )
                    from factory.isolated_runs import receiver_lifecycle

                    print(
                        receiver_lifecycle.stop(
                            args.path, args.reason, scope=scope
                        ).model_dump_json()
                    )
                case "worktree-grant":
                    from factory.isolated_runs import receiver_commands

                    require(args.reason and not args.details, "Worktree grant requires one ticket")
                    ticket = WorkerTicket.model_validate_json(args.reason)
                    print(receiver_commands.worktree_grant(args.path, ticket).model_dump_json())
                case "worktree-confirm":
                    from factory.isolated_runs import receiver_commands

                    require(
                        args.reason and not args.details,
                        "Worktree confirmation requires one receipt",
                    )
                    confirmation = WorkerConfirmation.model_validate_json(args.reason)
                    print(
                        receiver_commands.worktree_confirm(
                            args.path, confirmation
                        ).model_dump_json()
                    )
                case "managed-answer":
                    from factory.isolated_runs import receiver_commands

                    require(
                        args.reason and len(args.details) == 1,
                        "Answer requires binding and command",
                    )
                    scope = WorkerScope.model_validate_json(args.reason)
                    print(
                        receiver_commands.deliver_private_answer(
                            args.path, scope, args.details[0], installed=installed
                        ).model_dump_json()
                    )
                case "managed-recover":
                    require(
                        args.reason
                        and (len(args.details) in {0, 2} or args.details == ["automatic"]),
                        "Recovery requires a binding and optional exact node and dispatch",
                    )
                    scope = WorkerScope.model_validate_json(args.reason)
                    unstarted = (
                        (args.details[0], args.details[1]) if len(args.details) == 2 else None
                    )
                    from factory.isolated_runs import receiver_lifecycle

                    print(
                        receiver_lifecycle.recover_managed_receiver(
                            args.path,
                            scope,
                            unstarted=unstarted,
                            automatic=args.details == ["automatic"],
                        ).model_dump_json()
                    )
                case "collect" | "run-check" | "export-git":
                    _dispatch_protected_action(args)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


def _print_observation(args: argparse.Namespace) -> None:
    from factory.isolated_runs import receiver_read

    terminal = args.reason == "terminal"
    if terminal:
        from factory.isolated_runs import receiver_transfer

        require(len(args.details) == 1, "Terminal observe requires its bound request")
        request = decode_collect(TerminalObserveRequest, args.details[0], COLLECT_REQUEST_BYTES)
        binding = receiver_transfer.require_collection_owner(args.path, request)
        view = receiver_read.observe_view(args.path, terminal=True, binding=binding)
        require(
            view.result is not None and view.result.identity == request.result_identity,
            "Terminal Runtime result differs from the bound result",
        )
        require(
            binding_rules.read_binding(args.path) == binding,
            "Terminal Runtime binding changed during observation",
        )
    else:
        require(args.reason is None and not args.details, "Observe takes no arguments")
        view = receiver_read.observe_view(args.path, bound_closed=True, terminal=False)
    print(view.model_dump_json())


def _dispatch_protected_action(args: argparse.Namespace) -> None:
    match args.action:
        case "collect":
            from factory.isolated_runs import receiver_transfer

            require(args.reason and not args.details, "Collect takes one bound request")
            request = decode_collect(CollectRequest, args.reason, COLLECT_REQUEST_BYTES)
            print(receiver_transfer.collect(args.path, request).model_dump_json())
        case "run-check":
            from factory.isolated_runs import receiver_commands

            require(
                args.detached_runtime and args.reason and not args.details,
                "Need one detached check execution ID",
            )
            receiver_commands.run_detached_check(args.path, args.reason)
        case "export-git":
            from factory.isolated_runs import receiver_transfer

            receiver_transfer.export_detached_sandbox_git(
                args.path, args.detached_runtime, args.reason, args.details
            )


if __name__ == "__main__":
    main()
