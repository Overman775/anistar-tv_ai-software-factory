"""Monotonic delivery progress for one packet and recipient."""

from dataclasses import dataclass
from typing import TypedDict

from pydantic import ConfigDict, with_config

from factory.runtime.contracts import PacketRef
from factory.runtime.workflow_core import require


@dataclass(frozen=True)
class VerifiedContinuity:
    """Trusted adapter observation of retained context for the bound new dispatch."""

    parent: PacketRef
    dispatch_id: str
    recipient: str
    epoch: int


@with_config(ConfigDict(strict=True, extra="forbid"))
class CorrectionDelivery(TypedDict):
    parent: PacketRef
    recipient: str
    epoch: int
    retained_paths: list[str]
    removed_paths: list[str]


@dataclass(frozen=True)
class PacketDelivery:
    served: int
    acknowledged: int

    def __post_init__(self) -> None:
        require(
            0 <= self.acknowledged <= self.served <= self.acknowledged + 1,
            "Invalid packet delivery progress",
        )

    def serve(self, ordinal: int) -> PacketDelivery:
        require(
            1 <= ordinal <= self.served + 1,
            "Chunk was not served in order; restart at chunk 1 if delivery receipt was lost",
        )
        return PacketDelivery(max(self.served, ordinal), max(self.acknowledged, ordinal - 1))

    def confirm(self, final: int) -> PacketDelivery:
        require(
            final >= 1 and self.served == final and self.acknowledged >= final - 1,
            "Packet delivery must be complete before confirmation",
        )
        return PacketDelivery(final, final)
