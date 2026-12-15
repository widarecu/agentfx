"""Read the error count from a fidelity replay summary."""

import re


def fidelity_error_count(line: str) -> int:
    if line.startswith("Dry run:"):
        match = re.search(r", ([0-9]+) errors?\.", line)
        if match:
            return int(match[1])
    return 0
