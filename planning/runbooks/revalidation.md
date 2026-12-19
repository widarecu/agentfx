# Staging validation replay

After the runner deploys to staging, run the following from the repository with
the existing evidence key:

```sh
python3 scripts/afx.py evidence revalidation > revalidation.txt
```

Omit `--genome-ids` to discover all eligible strategies, or add
`--genome-ids ID1 ID2` to replay a specific list. The command runs read-only
batches of at most five strategies. Check its exit code and keep every batch's
`Dry run:` summary. If a batch is busy, reports errors, or is incomplete, the
command exits nonzero; keep the partial evidence and rerun the affected IDs.

Post the dry-run output and the per-strategy conclusions on the revalidation
ticket **before requesting any changes**. Use each strategy's `agreement` field
to judge the original-settings replay. The settings are reconstructed from merge
dates and saved test-period timestamps, not from a recorded build. The first
attributed failure follows the date-ordered replay sequence and is not necessarily
the largest cause.

The evidence runner cannot apply changes. Only after Wilson explicitly approves
the dry-run summary on the ticket may Wilson, or the staging operator on his
instruction, use the existing manual `scripts/revalidate_genomes.py --apply`
inside the staging service with the same approved scope and strategy IDs. Do
not connect to staging from a local database client or open a Railway shell.
The manual script is not an entrypoint or scheduled job; review its replay inputs
and scope before future rule changes. It does not change paper runs.
