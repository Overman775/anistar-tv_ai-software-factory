"""Command help for observations and findings in the Retro registry."""

from factory.cli_metadata.model import details

REGISTRY = "A permanent controller checkout and the assigned factory variant."

RETRO_HELP = (
    details(
        "retro",
        "Read Retro history and submit observations.",
        REGISTRY,
        "Depends on the selected operation.",
        "list --status awaiting-check",
    ),
    details(
        "retro list",
        "Find open findings or check the queue awaiting verification and decisions.",
        REGISTRY,
        "Reads one page ordered by last observation and finding ID.",
        "--status awaiting-check --process implement",
        default_output="text",
    ),
    details(
        "retro search",
        "Find distinct similar findings by symptom, condition, or operation.",
        REGISTRY + " Supply the words to match.",
        "Reads ranked findings and matched snippets, restricted to the selected scope.",
        "'repeated project retry' --process implement",
        default_output="text",
    ),
    details(
        "retro show",
        "Read a finding's history or resolve an exact source episode.",
        REGISTRY + " Supply a finding ID or both a source ID and an episode key.",
        "Reads observations, decisions and attempts for a finding, or the exact episode receipt.",
        "FINDING_ID",
    ),
    details(
        "retro submit",
        "Submit observations and recover the original receipt by repeating the same package.",
        "An issued Retro registry write dispatch and the JSON report for that dispatch.",
        "Stores observations, finding changes and a receipt as one transaction.",
        "--dispatch DISPATCH --report retro-report.json",
        writes=("retro-registry",),
        default_output="text",
    ),
)
