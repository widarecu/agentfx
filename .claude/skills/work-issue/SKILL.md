---
name: work-issue
description: Pick up a Linear AFX issue and take it to an open PR into main. Use when asked to "work on AFX-<n>", "take the top Ready issue", or start any ticketed change.
---

# Work a Linear issue

Canonical flow: `planning/runbooks/delivery-pipeline.md`. Use the Linear MCP tools to read issues.

1. **Choose.** If no issue was named, list team `AFX` issues in state **Ready** and take the highest priority. Only work issues in Ready. If the named issue is not in Ready, stop and say so.
2. **Check it is still open in reality.** Grep the code for the feature before planning; shipped work with a stale ticket is common. If nothing needs changing, claim it as in step 3 if it isn't already claimed for you, then run `python3 scripts/afx.py block AFX-<n> "<evidence and recommendation to close>"`. Use the same hand-back if you discover this after starting work. Stop without opening a PR; Wilson decides whether to close the ticket.
   Before confirming or fixing a paper-trading finding, check it against the evidence service (`python3 scripts/afx.py evidence ...`) and cite the evidence IDs. If the evidence shows designed behaviour, say so and do not build a fix. If you cannot verify it, say what is missing.
   For staging diagnostics, use `python3 scripts/afx.py evidence logs` and `python3 scripts/afx.py evidence deployments`, not Railway. Check `coverage` before drawing conclusions from missing records.
   For the full limits on Railway access, see `CLAUDE.md` hard rule 12.
3. **Claim it:** `python3 scripts/afx.py start AFX-<n> --taker "<who you are>" --link <your session URL or branch>`. This is the one shared claim every taker uses (laptop, Devin, Claude, the fleet): exactly one taker wins a Ready ticket, which moves to In Progress with one comment naming it; everyone else is refused, so if it refuses, stop. Without `LINEAR_API_KEY` it sends the same claim through the `afx-request.yml` workflow and waits for the verdict (needs Python 3.11+: in a Devin VM use `.venv/bin/python scripts/afx.py`). Never claim by editing the status, assignee or delegate in Linear yourself; Wilson stays assignee. If you were launched by the fleet, the ticket is already claimed for you: don't claim again.
4. **Branch** from `main`:
   ```bash
   git fetch origin main
   git checkout -b agent/AFX-<n>-<slug> origin/main
   ```
5. **Build to the issue's "Done when"**, nothing more. Don't change approved scope; propose changes as a comment or a new Triage issue. If a product decision blocks you, first check the ticket's description and comments: Wilson may have answered. If not: `python3 scripts/afx.py block AFX-<n> "<question, with options and a recommendation>"` (Blocked + `needs-wilson` + the question), and stop. Never open an empty PR to ask; if you have finished work you cannot push, put the patch in a ticket comment.
   Keep each PR within the automated reviewer's size limit (180,000 diff characters by default, measured with `git diff origin/main...HEAD | wc -m`). For larger work, plan ordered PRs: this ticket's PR delivers the first self-contained part that meets its "Done when"; use `file-issue` to file each remaining part as a separate Triage ticket and note the order on this ticket.
6. **Before the PR**, run the `pr-preflight` skill.
7. **Open one PR into `main`.** Its title and branch name exactly one AFX ticket: this one. Only mention another ticket in the body if needed, and never after "Fixes", "Closes", "Resolves", "Part of", "Related to" or "Refs": Linear acts on those.
   - In Claude Code, pass your ticket branch explicitly: `gh pr create --base main --head agent/AFX-<n>-<slug>`.
   - Add the `agent-authored` label (`gh pr edit <number> --add-label agent-authored`) so `pr-policy` can auto-merge it. Money-path (trading code only) too: `pr-policy` holds it for Wilson's approval. Don't add `needs-wilson` for risk alone.
8. **Comment on the issue**: what was tested, and the CI link. Then **stop**.
9. **If your PR conflicts with `main`** (`pr-policy` says "has merge conflicts with main"), you raised it, so you resolve it: `git fetch origin main && git merge origin/main`, fix the conflicts, run the `pr-preflight` checks again, and push to the same branch. A Money-path PR then needs Wilson's approval again on the new commit.

Everything after is automatic: PR opened → In Review; merged to `main` → Deploy to staging; verified deploy → Done (deploy sync); failed deploy → Blocked + `needs-wilson`. Never set these by hand.
