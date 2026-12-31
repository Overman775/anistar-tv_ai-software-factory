"""Project-local integration cards, installations and maintenance."""

from typing import Literal

type Mode = Literal["install", "update", "repair", "diagnose"]
MODES: tuple[Mode, ...] = ("install", "update", "repair", "diagnose")
