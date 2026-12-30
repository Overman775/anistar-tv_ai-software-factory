"""Protected, explicitly selected OpenSandbox worker qualification."""

import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

from factory.isolated_runs.contracts import Record, Run
from factory.isolated_runs.docker import DockerAdapter
from factory.isolated_runs.docker_worker_groups import _require_private_directory
from factory.isolated_runs.hosts import (
    QUALIFICATION_ORIGIN,
    HostTarget,
    SandboxQualificationProfile,
)
from factory.isolated_runs.linux_supervisor import _atomic_receipt
from factory.runtime.workflow_core import require


def _dedicated_docker(uid: int) -> bool:
    return (
        uid > 0
        and os.environ.get("DOCKER_HOST") == f"unix:///run/user/{uid}/docker.sock"
        and not os.environ.get("DOCKER_CONTEXT")
    )


class _QualificationAuthorization(Record):
    checkout: str
    key: str
    proposal: str
    base: str
    image_id: str


@dataclass(frozen=True)
class SandboxQualification:
    """Protected host inputs from the run's explicitly selected local profile."""

    checkout: Path
    target: HostTarget
    profile: SandboxQualificationProfile

    @property
    def root(self) -> Path:
        return Path(self.profile.exchange_root)

    @property
    def image_id(self) -> str:
        return self.profile.image_id

    def require_installed_image(self, image: str) -> None:
        """Validate the installed route's selected Linux deployment without creating a resource."""
        uid = os.geteuid()
        root = self.root
        require(
            sys.platform == "linux"
            and _dedicated_docker(uid)
            and self.target.origin == QUALIFICATION_ORIGIN
            and self.target.ca_path is not None
            and self.target.qualification == self.profile
            and self.profile.codex_lease is None
            and image == self.profile.image
            and (image == self.image_id or re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", image))
            and re.fullmatch(r"sha256:[0-9a-f]{64}", self.image_id)
            and root.is_absolute()
            and root.resolve() == root
            and not root.is_relative_to(self.checkout.resolve(strict=True)),
            "Installed OpenSandbox requires the pinned image on the dedicated Linux deployment",
        )
        _require_private_directory(root, uid)
        DockerAdapter(self.checkout).require_image(image, self.image_id)

    def require_deployment(self, run: Run) -> None:
        uid = os.geteuid()
        root = self.root
        require(
            _dedicated_docker(uid)
            and self.target.origin == QUALIFICATION_ORIGIN
            and self.target.ca_path is not None
            and self.target.qualification == self.profile
            and run.target == self.target
            and run.request.host == self.target.name
            and run.mode == "container"
            and (run.intake is not None or run.pilot_bundle_sha256 is not None)
            and run.reserved
            and run.start_attempt_id is not None
            and re.fullmatch(r"sha256:[0-9a-f]{64}", self.image_id) is not None
            and root.resolve(strict=True) == root
            and not root.is_relative_to(self.checkout.resolve(strict=True))
            and run.image == self.profile.image,
            "OpenSandbox qualification differs from the pinned local rootless deployment",
        )
        _require_private_directory(root, uid)

    def create_mounts(self, run: Run, project_id: str) -> tuple[Path, Path | None]:
        self.require_deployment(run)
        if run.sandbox_approval is not None:
            assert run.image is not None
            self.require_installed_image(run.image)
        require(
            run.create_intent == run.start_attempt_id and run.resource_id is None,
            "OpenSandbox qualification has no bound create intent",
        )
        assert run.image is not None and run.start_attempt_id is not None
        if self.profile.codex_lease is not None:
            require(
                run.image == self.image_id,
                "OpenSandbox protected Codex requires an immutable Docker image ID",
            )
        if run.sandbox_approval is None:
            DockerAdapter(self.checkout).require_image(run.image, self.image_id)
        login = self.login_directory(run, claim=True)
        return self.exchange(project_id, run.id, run.start_attempt_id, create=True), login

    def exchange(
        self, factory_id: str, run_id: str, start_attempt_id: str, *, create: bool = False
    ) -> Path:
        require(
            re.fullmatch(r"[0-9a-f]{32}", factory_id) is not None
            and re.fullmatch(r"run-[0-9a-f]{12}", run_id) is not None
            and re.fullmatch(r"[0-9a-f]{32}", start_attempt_id) is not None,
            "Invalid OpenSandbox worker exchange binding",
        )
        _require_private_directory(self.root, os.geteuid())
        path = self.root / f"{factory_id}-{run_id}-{start_attempt_id}"
        if create:
            path.mkdir(mode=0o700)
        _require_private_directory(path, os.geteuid())
        return path

    def login_directory(self, run: Run, *, claim: bool = False) -> Path | None:
        """Check one lease's exact authorization without reading its login state."""
        if self.profile.codex_lease is None:
            return None
        lease = Path(self.profile.codex_lease)
        checkout = self.checkout.resolve(strict=True)
        uid = os.geteuid()
        require(
            lease.resolve(strict=True) == lease and not lease.is_relative_to(checkout),
            "OpenSandbox Codex lease must be outside the checkout",
        )
        _require_private_directory(lease, uid)
        authz = lease / "authorization.json"
        _private_regular_file(authz, uid)
        authorization = _QualificationAuthorization.model_validate_json(authz.read_bytes())
        require(
            run.target is not None
            and run.target.egress_targets == ("chatgpt.com",)
            and run.mode == "container"
            and run.intake is not None
            and run.base is not None
            and not run.credential_names
            and run.codex_auth_file_env is None
            and run.image == self.image_id
            and run.reserved
            and run.start_attempt_id is not None
            and (not claim or run.create_intent == run.start_attempt_id and run.resource_id is None)
            and authorization
            == _QualificationAuthorization(
                checkout=str(checkout),
                key=run.request.key,
                proposal=run.intake.proposal_id,
                base=run.base.commit,
                image_id=self.image_id,
            ),
            "OpenSandbox Codex lease differs from the approved run",
        )
        login = lease / "login"
        _require_private_directory(login, uid)
        require(
            stat.S_IMODE(login.lstat().st_mode) == 0o700
            and {path.name for path in login.iterdir()} == {"auth.json"},
            "Unexpected Codex lease directory contents or mode",
        )
        state = _private_regular_file(login / "auth.json", uid)
        identity: dict[str, object] = {
            "authorization": authorization.model_dump(mode="json"),
            "run_id": run.id,
            "start_attempt_id": run.start_attempt_id,
            "login_file": [state.st_dev, state.st_ino],
        }
        receipt = lease / "claimed.json"
        if claim:
            _atomic_receipt(receipt, identity)
        else:
            _private_regular_file(receipt, uid)
            require(json.loads(receipt.read_bytes()) == identity, "OpenSandbox Codex lease changed")
        return login


def _private_regular_file(path: Path, uid: int) -> os.stat_result:
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == uid
        and info.st_nlink == 1
        and stat.S_IMODE(info.st_mode) == 0o600
        and 0 < info.st_size <= 64 * 1024,
        "OpenSandbox Codex lease file is not protected",
    )
    return info
