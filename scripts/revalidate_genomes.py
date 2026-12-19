"""Replay validation on passing genomes trading on paper or in the queue.

For staging, run the read-only evidence command and post its dry-run report
before requesting any changes. See planning/runbooks/revalidation.md for the
operator workflow, including Wilson's approval required before any apply.
"""

import argparse

from agentfx.api.core.database import SessionLocal
from agentfx.api.services.revalidation import fidelity_lines, revalidate
from agentfx.integrations.revalidation_output import fidelity_error_count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply", action="store_true", help="replace results (Wilson approval only)"
    )
    mode.add_argument(
        "--fidelity",
        action="store_true",
        help="compare with original validation; read only",
    )
    parser.add_argument(
        "--genome-ids", nargs="+", metavar="ID", help="limit to these genome IDs"
    )
    args = parser.parse_args()
    with SessionLocal() as db:
        if not args.fidelity:
            return revalidate(db, apply=args.apply, genome_ids=args.genome_ids)
        errors = 0
        for line in fidelity_lines(db, args.genome_ids):
            print(line, flush=True)
            errors += fidelity_error_count(line)
    return int(errors > 0)


if __name__ == "__main__":
    raise SystemExit(main())
