"""Read the error count from a fidelity replay summary."""

import re

REVALIDATION_BATCH_SIZE = 5
REVALIDATION_HEARTBEAT = "Replay heartbeat: still working."
FIDELITY_REPORT_NOTE = (
    "Original settings are reconstructed by comparing code merge dates with when "
    "the test-period rows were saved, not from a recorded build. Trust each "
    "strategy's agreement field for whether its original replay matches. "
    "Attribution takes the first failure in the date-ordered replay sequence, "
    "not the largest cause."
)


def fidelity_error_count(line: str) -> int:
    if line.startswith("Dry run:"):
        match = re.search(r", ([0-9]+) errors?\.", line)
        if match:
            return int(match[1])
    return 0
