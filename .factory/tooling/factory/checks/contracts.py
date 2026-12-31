"""Shared declarations for checks selected by policy and used by runtime."""

from typing import Annotated, Literal, NotRequired

from pydantic import ConfigDict, Field, NonNegativeInt, PositiveInt, StringConstraints, with_config
from typing_extensions import TypedDict

from factory.checks.command import CommandExecution, CommandKind

Nonblank = Annotated[str, StringConstraints(pattern=r"\S")]


CheckId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")]
IndependentObservationAssessor = Literal["judge", "verifier"]
ObservationAssessor = Literal["tester"] | IndependentObservationAssessor


@with_config(ConfigDict(strict=True, extra="forbid"))
class CheckDeclaration(TypedDict):
    id: CheckId
    category: Literal["acceptance", "project"]
    criteria: list[Nonblank]
    method: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class ObservationCheck(CheckDeclaration):
    kind: Literal["observation"]
    # The persisted contract includes the old implicit and Tester assignments.
    assessor: NotRequired[ObservationAssessor]


def independent_observation_assessor(check: ObservationCheck) -> IndependentObservationAssessor:
    """Resolve a declaration for independent routing, without granting dispatch authority."""
    assessor = check.get("assessor")
    if assessor == "judge" or assessor == "verifier":
        return assessor
    raise ValueError(f"Observation {check['id']} needs an explicit Judge or Verifier assessor")


@with_config(ConfigDict(strict=True, extra="forbid"))
class ExecutableCheck(CheckDeclaration):
    kind: CommandKind
    execution: CommandExecution


CheckSpec = Annotated[ObservationCheck | ExecutableCheck, Field(discriminator="kind")]


@with_config(ConfigDict(strict=True, extra="forbid"))
class TestSelection(TypedDict):
    mode: Literal["full", "filtered"]
    selected: PositiveInt
    completed: PositiveInt
    skipped: NotRequired[NonNegativeInt]
    files: NotRequired[Annotated[list[Nonblank], Field(min_length=1)]]
    tests: NotRequired[Annotated[list[Nonblank], Field(min_length=1)]]
    skipped_tests: NotRequired[list[Nonblank]]
