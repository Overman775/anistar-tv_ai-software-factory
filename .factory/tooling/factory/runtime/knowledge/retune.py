"""Compare paired outcomes on the original case and its allowed control."""

from typing import Literal

type ProbeResult = Literal["PASS", "FAIL", "BLOCKED"]
type Comparison = Literal["verified", "not-reproduced", "no-effect", "regression", "blocked"]


def compare(
    baseline: ProbeResult,
    candidate: ProbeResult,
    original_control: ProbeResult,
    candidate_control: ProbeResult,
) -> Comparison:
    if "BLOCKED" in (baseline, candidate, original_control, candidate_control):
        return "blocked"
    if original_control != "PASS":
        return "blocked"
    if candidate_control != "PASS":
        return "regression"
    if baseline == "PASS":
        return "not-reproduced" if candidate == "PASS" else "regression"
    return "verified" if candidate == "PASS" else "no-effect"
