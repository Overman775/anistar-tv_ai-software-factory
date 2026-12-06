"""Identity and safe outcomes shared by the controller and OpenSandbox adapter."""

from dataclasses import dataclass
from datetime import datetime


class OpenSandboxError(ValueError):
    """Public-safe error from the remote execution boundary."""


class OpenSandboxUnavailable(OpenSandboxError):
    """A checked resource or its transport cannot currently be reached."""


class OpenSandboxAccessError(OpenSandboxError):
    """The pinned authentication or TLS configuration needs attention."""


class OpenSandboxCreateUnsent(OpenSandboxUnavailable):
    """A connection failed before sending the lifecycle POST."""


class OpenSandboxCreateRejected(OpenSandboxError):
    """The lifecycle server conclusively rejected the create request."""

    def __init__(self, message: str, *, temporary: bool = False):
        super().__init__(message)
        self.temporary = temporary


class OpenSandboxCreateUnknown(OpenSandboxError):
    """Creation may have reached the server and needs reconciliation."""


class OpenSandboxCreateCleaned(OpenSandboxCreateRejected):
    """Creation reached the server, and the SDK cleaned its empty resource."""


class OpenSandboxOwnershipError(OpenSandboxError):
    """An ID or resource differs from its recorded owner."""


class OpenSandboxPolicyError(OpenSandboxError):
    """Preparation or a new assignment failed its trust requirements."""


class OpenSandboxCommandError(OpenSandboxError):
    def __init__(self, exit_code: int, stderr: str = ""):
        self.exit_code = exit_code
        self.stderr = stderr
        super().__init__(f"Remote command exited with code {exit_code}")


@dataclass(frozen=True)
class SandboxResource:
    id: str
    run_id: str
    image: str
    image_id: str | None = None
    platform: str | None = None
    status: str = "running"
    expires_at: datetime | None = None
