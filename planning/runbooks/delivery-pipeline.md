# Delivery pipeline: one branch, one owner per status

The canonical guide to how a change gets from a Linear ticket to staging (AFX-117, approved Option A: every merge to `main` deploys to staging). CLAUDE.md, the `.claude/skills/` files, the PE prompts and the setup runbooks summarise this file; if they disagree, this file wins and the others are a bug.

```
Ready ──afx start──▶ In Progress ──PR opens──▶ In Review ──squash merge to main──▶ Deploy (staging) ──verified──▶ Done
                          │                        │                                    └──failed──▶ Blocked + needs-wilson
                          └──afx block─────────────┴──▶ Blocked + needs-wilson
```

Only `main` exists. Every merge to `main` deploys to staging (Railway backend, Vercel frontend), which runs paper trading. Nobody pushes to `main` directly; every change reaches it through a PR.

## 1. The agent's steps (cold start)

1. **Pick** a ticket in **Ready** (only Ready; highest priority first). Grep the code first: shipped work with a stale ticket is common.
2. **Claim** it: `python3 scripts/afx.py start AFX-<n> --taker "<who you are>" --link <session URL or branch>`. It moves Ready → In Progress for exactly one taker and refuses everyone else (see [How the claim works](#how-the-claim-works)). If it refuses, stop. Never claim by editing the ticket in Linear yourself.
3. **Branch** from `main`:
   ```bash
   git fetch origin main
   git checkout -b agent/AFX-<n>-<slug> origin/main
   ```
4. **Build** to the ticket's "Done when", nothing more. Run `make lint` and `make test-unit` (skill `pr-preflight`).
5. **Open one PR into `main`** whose title and branch name exactly one AFX ticket: the one it closes. Add the `agent-authored` label: `gh pr edit <number> --add-label agent-authored`.
6. **Comment on the ticket** what was tested and the CI link. Then **stop**. Merge, deploy and Done are automatic; never set In Review, Done or any later state by hand.

**Your PR conflicts with `main`?** Whoever raised the PR resolves it (Wilson's decision, AFX-162): merge `origin/main` into the PR's branch, fix the conflicts, run `make lint` and `make test-unit` again, and push to the same branch. A Money-path PR then needs Wilson's approval again on that new commit. `pr-policy` says when a PR conflicts; nobody else fixes it for you.

**Blocked on a decision?** `python3 scripts/afx.py block AFX-<n> "<the question>"`. It moves the ticket to Blocked, adds `needs-wilson` and posts the question once, however often it is retried. Then stop; don't guess.

**Nothing needs changing after pickup?** Coding agents and the fleet PE run `python3 scripts/afx.py block AFX-<n> "<evidence and recommendation to close>"` and stop without a PR. Include what you checked and why it shows no change is needed. That hands the ticket back to Wilson in Blocked instead of leaving it In Progress with no PR. Wilson decides whether to close it.

### How the claim works

Every taker uses the same `afx start` / `afx block` (AFX-142): Wilson with Claude Code on his laptop, standalone Claude or Devin sessions, the Devin Product Engineer bot's sessions, and the hosted fleet PE.

- **One winner.** Linear can't do "change the status only if it is still Ready", so the claim is decided on GitHub: the winner is whoever first creates the tag `afx-claim/AFX-<n>/<when the ticket entered Ready>`. GitHub refuses a second create of the same tag, so of two takers racing for one ticket exactly one starts; the other is told who has it and stops. A ticket put back into Ready gets a fresh tag.
- **What Linear shows.** Status is the only claim: Ready → In Progress, plus one comment "Claimed by <taker>: <session or branch>". Assignee stays Wilson and delegate is never set (delegating can itself launch a Linear agent session).
- **With or without a Linear key.** With Linear credentials the command does it all in place (it also needs GitHub credentials for the tag). Without them (Devin and other keyless sessions) it pushes an `afx-request/<id>` branch; the `afx-request.yml` workflow runs the same code from `main`, signs in to Linear as the AgentFX Pipeline app user, reports the verdict as a commit status, and deletes the branch. The command reads and prints that status using `GH_TOKEN`, `GITHUB_TOKEN` or `gh auth token`, in that order. The script needs Python 3.11+: in a Devin VM run it as `.venv/bin/python scripts/afx.py ...`.
- **Devin's GitHub identity.** The Devin.ai Integration GitHub App can read the claim verdict without a separately configured `GH_TOKEN` or a personal token from Wilson. Open PRs without choosing a human author (`author_user_id` null), and check that GitHub records `devin-ai-integration[bot]`. See the [identity inventory](identities.md#1-current-inventory) for the per-Bot setting and what to do if a PR opens as Wilson.
- **The fleet** claims with the same function before it launches a worker and tells the worker not to claim again. It doesn't use an empty assignee as its pickup gate. Delegating a ticket to the PE in Linear claims it the same way before the session starts; if the claim is refused no session starts and the Linear agent session gets one error saying why, and if the dispatch then fails the ticket goes back to Ready. The fleet's claim signs in to GitHub as the `agentfx-pe` App; if the App is half set up or its token can't be minted, the claim fails and nothing is dispatched (it never falls back to `GITHUB_TOKEN`).
- **Retries.** Only the taker that created the tag is told to start; any later `afx start` on the ticket is refused, even from a session with the same name. If a claim's outcome is unknown, check the ticket's claim comment in Linear instead of retrying. Re-running `afx block` with the same question posts nothing new.

## 2. Who owns each status

| Status | Owner | How it gets there |
|---|---|---|
| Triage | Anyone | New issues are filed here (skill `file-issue`) |
| Backlog, Ready, Canceled | Wilson | By hand |
| In Progress | `afx start AFX-n` (the shared claim) | Any taker (laptop, agent session, the PE) claims a Ready ticket |
| In Review | Linear GitHub integration | A PR naming the ticket opens |
| Blocked + `needs-wilson` | `afx block`, or deploy sync after a failed staging deploy | Waiting on Wilson |
| Done | Deploy sync only | The change is verified running on staging, not just merged |

**In Staging** and **Needs Input** were retired at the AFX-125 cutover and are archived by Wilson ([cutover checklist](delivery-cutover-checklist.md) step 3). They are no longer in `config/linear/workspace.yaml`. Never move a ticket into either.

## 3. PR rules

- **Exactly one AFX ID in the title and branch.** `pr-policy` fails a PR that names none or several, and deploy sync can only close a ticket the title or branch names.
- **Other tickets:** Linear reads the PR body too. Closing words ("Fixes", "Closes", "Resolves") before an ID close that ticket on merge, and linking words ("Part of", "Related to", "Refs") link the PR to it, so the PR-opened automation can move it to In Review. Mention another ticket only when the reader needs it, without those words in front of the ID, and check afterwards that it didn't move.
- **Squash merge only**; the squash title is the PR title, so the ticket ID lands on `main`.
- **`agent-authored`** is what lets `pr-policy` auto-merge. Never open an empty PR to ask a question: put it on the ticket with `afx.py block`. Old `[NEEDS DESIGN]` / `[NEEDS WILSON]` PRs merge only by hand.

## 4. Review: normal, pipeline and Money-path

`pr-policy` runs on every PR into `main` and checks:
1. the PR names exactly one AFX ticket, in **In Progress** or **In Review**;
2. `CI required` passed on the PR's latest commit;
3. the PR has no merge conflict with `main`;
4. if the ticket has **Risk: Money-path** (code that places, sizes or closes orders, the kill switch, OANDA and user credentials, the validation and risk gates), Wilson has approved the PR's latest commit;
5. if the PR touches `migrations/`, its branch includes the latest `main`;
6. `agentfx-reviewer[bot]` or Wilson has approved the PR's latest commit (every PR, AFX-243).

When all pass on an `agent-authored` PR, `pr-policy` turns on auto-merge (squash) pinned to that commit. A new push re-runs everything.

- **Migration PRs:** If `main` advances, merge `main` into your branch, resolve any divergent migrations, and push so CI tests the combined history. The fleet bot checks the pinned commit against live `main` again before squashing it; it does not leave migration PRs waiting for a later auto-merge. Other PRs don't need to be up to date.

- **Normal risk:** auto-merges once `agentfx-reviewer[bot]` approves the latest commit and the other checks pass, with no human review unless the diff touches a path in `.github/CODEOWNERS`.
- **Money-path code:** `.github/CODEOWNERS` lists the files that place, size and close orders, the kill switch, credentials, and the validation and risk gates (plus `CODEOWNERS` itself, so the list can't be dropped). Any PR touching them needs Wilson's code-owner review, whatever the ticket's Risk label.
- **Not Money-path:** CI, workflows, deploy scripts, `pr-policy`, `afx.py`, delivery and Linear automation, agent identities and tokens, docs. This is the paper-trading-period rule (decided 2026-11-29); AFX-190 re-tightens it before live trading.
- **Independent review (AFX-189, AFX-243):** every PR into `main` waits for `agentfx-reviewer[bot]` to approve its latest commit; Wilson's approval of that commit is the fallback. Neither can approve their own PR, and the App never replaces Wilson's Money-path or code-owner review. The reviewer checks each item of the ticket's "Done when" list (met, not met, after merge, or can't verify), correctness, tests that would fail without the change, scope beyond the ticket, and the `CLAUDE.md` and `.claude/rules/` rules that apply to the changed paths, read from `main` at review time. PRs touching [pipeline paths](../../src/agentfx/integrations/pipeline_paths.py) also get the pipeline checks (merge gate, protected paths, workflow secrets) and read this runbook and `.claude/rules/ci-and-branch-flow.md`. A Done-when item marked not met makes the review request changes. A PR that doesn't name exactly one ticket is not reviewed until it does. On a Money-path PR (the ticket's Money-path label or a code-owned path) the review opens with a short section for Wilson: whether it is safe to approve, what the change does in plain words, and what he will notice afterwards; it is never marked safe while a blocking finding is open.
- **When the reviewer can't review a commit** (too large, out of attempts, interrupted by too many deploys, paused on its daily budget, or stopped after 3 rejections), it says why on the PR and `pr-policy` says "independent reviewer gave up on <commit> (<why>)" or "independent review paused on <commit>", and waits for Wilson to approve that commit. No PR merges without the reviewer's or Wilson's approval of its latest commit.
- **Wilson-authored PRs:** Wilson merges his own Money-path and code-owned PRs by hand, including those opened through Claude Code on his laptop. GitHub bars self-approval, and `pr-policy` explains the by-hand merge on Money-path tickets. See the [approval rules](identities.md#2-pr-approval).
- Don't add `needs-wilson` for risk alone; it is for real blockers.
- A review triggers the "PR review relay" workflow, which re-runs `pr-policy`, so Wilson's approval takes effect without a new push. The `main` ruleset drops an approval on every new push, so he approves again after any later commit.
- **Merge conflicts.** A PR that conflicts with `main` fails `pr-policy` with "has merge conflicts with main: the PR's author merges main in and fixes them" (plus ", then @widarecu approves the new commit" on Money-path), never with a request for an approval that can't take effect. The PR's author (the session or agent that raised it) merges `main` in, fixes the conflicts, re-runs the checks and pushes; Wilson then approves the new commit if the ticket is Money-path. GitHub starts no review workflow on a conflicted PR, so the relay can't see an approval there; instead `pr-policy` sweeps the open PRs into `main` on every push to `main` and every 5 minutes, and re-checks any whose status no longer matches its conflict state, that was reviewed since its last conflict status, or whose status says an independent review is pending, requested changes, gave up or paused, or that a Money-path PR waits for Wilson, and a newer review has arrived since. If the author's session is gone, the daily drift digest lists PRs that stay in conflict for over a day (section 7).

### How the reviewer decides a finding is fixed

On a new push, the reviewer carries forward open findings saved by its earlier reviews of the same PR. It compares the latest commit with the commit in that saved review and asks the model to mark each open finding **fixed**, **not fixed** or **withdrawn**, with a reason. Older review text without saved findings is context only.

For a **medium, high or critical** finding, the model must judge that the change actually fixes the problem, not just works around it. The reviewer's code also requires the comparison to show one of these:

- The cited file was removed.
- A line was added or removed within 10 lines of the cited line, accounting for lines that moved. If the finding cites a file but no line, a readable line change anywhere in that file counts.
- A readable line was added or removed anywhere in a different **fix file** named in the first report (for example, a runbook or test that needs updating when the finding cites code). Later reviews cannot add or change that path. Deleting the fix file does not count on its own.

A qualifying edit is evidence of a change, not proof that it solves the problem. If the comparison is unavailable or does not show any of these changes, the code leaves the finding **not fixed** even if the model called it fixed. High and critical findings also cannot be withdrawn, and a finding that stays open cannot lose its blocking status just because a later review rates it lower. When the code overrules the model, the review shows a **Code check** notice. Read the findings and reasons below it for the actual verdict, even if the summary says the fix was accepted. A separate **Code check** notice means the review requests changes because a ticket's "Done when" item was marked not met.

An open blocker still requires changes. After three rejections on the same PR, a new push will not start another automated review; Wilson can review and approve the latest commit instead. See the limits and fallback below.

### Set up or recover the independent reviewer (AFX-189, AFX-194)

1. Create the `agentfx-reviewer` GitHub App and install it only on `widarecu/agentfx`. Grant **Pull requests: write**, **Contents: read**, and **Metadata: read**. Do not grant **Commit statuses: write** (so the reviewer cannot write `pr-policy` or any other commit status), and do not give it permission to bypass branch protections. For an already-installed App, remove **Commit statuses** in the App's settings and accept the updated installation.
2. In the Railway backend set `AGENT_REVIEWER_GITHUB_APP_CLIENT_ID`, `AGENT_REVIEWER_GITHUB_APP_PRIVATE_KEY`, and `AGENT_REVIEWER_MODEL` to an available Claude model. Set `AGENT_REVIEWER_ENABLED=true` with `AGENT_FLEET_ENABLED=true`. The reviewer reads each PR's ticket through the Platform Engineer Linear app (`AGENT_LINEAR_ENABLED`, `LINEAR_AGENT_CLIENT_ID`, `LINEAR_AGENT_CLIENT_SECRET`); while it cannot read a ticket (not configured, or Linear is down) the review says it is paused, retries on every sweep, and Wilson can approve the commit meanwhile. Use the existing backend Anthropic key. If the App login is not `agentfx-reviewer[bot]`, set both `AGENT_REVIEWER_GITHUB_LOGIN` on Railway and the repository Actions variable `PR_POLICY_REVIEWER` to the actual bot login.
3. On the next PR, look for the review from the App. Only `pr-policy` and `CI required` are required checks on `main` (`agent-review` is not required on `main`). When review attempts for a commit end without a verdict, the reviewer posts the reason on the PR and its Linear ticket; `pr-policy` says the reviewer gave up and Wilson can approve that commit instead. A response that reaches its output token limit ends model attempts for that commit. A new commit needs a new review.

A deploy that interrupts a review does not use up an attempt for that commit. The next sweep retries it, but the interrupted call still counts toward the daily call limit and its reserved cost stays counted toward the daily spend limit. If there is no saved verdict after six interruptions on the same commit by default (`AGENT_REVIEWER_MAX_ATTEMPTS` plus three), the reviewer stops and posts `interrupted n times by deploys`. If a verdict was already saved, the reviewer tries to publish it instead of calling Claude again.

Review attempts and Claude spend are tracked in UTC. The defaults are 60 attempts and $40 a day (`AGENT_REVIEWER_MAX_REVIEWS_PER_DAY`, `AGENT_REVIEWER_MAX_USD_PER_DAY`), sized for every PR being reviewed at about $1 a review; Wilson sets the Railway values and revisits them after a week of real figures. An exhausted credit balance or daily limit pauses new Claude reviews until the next UTC midnight, and the backend posts one Linear notice on the triggering ticket. A pause also leaves a comment on each affected PR explaining the limit and when review can resume. An oversized diff or a changed file without a readable diff (binary files, mode changes, symlinks, submodules, pure renames, or empty files) always routes to Wilson rather than auto-approving: split the PR or ask Wilson to approve the current commit. If the full review prompt (including instructions and history) is too large, shortening the PR description can let the reviewer retry without a new commit. The same human fallback is available during any reviewer outage; it does not bypass Money-path rules. Failed reviews appear on the PR, carry forward into later reviews of the same PR, and are sent to the ticket and, for a resumable PE session, back to that session. After 3 rejections on one PR, the reviewer stops making model calls for that PR and posts one PR comment listing the open findings so Wilson can approve the latest commit as the fallback; later commits on that PR do not trigger another review or comment.

## 5. CI

`ci.yml` runs on every PR into `main` so `CI required` always reports. It checks the whole PR, not just the latest push. If every changed file matches `planning/**`, `**/*.md`, `LICENSE`, `.gitignore` or `portal/web/wireframes/**` and none is an input to the app, agents or tests, it skips Backend, Frontend and E2E. This means changes to Linear templates, agent instructions and skills, and runbooks read by the delivery tests still run the full suite.

If any file is outside the docs-only path or the change check cannot decide, CI runs Backend (unit + integration), Frontend and E2E (with the disposable `test` profile, never `dev` or `uat`). `CI required` fails if any of those jobs fails or is skipped outside the docs-only path. The advisory Settings UI testing bar still runs on every PR.

The OANDA practice key never reaches unreviewed PR code: on PRs, the tests that call OANDA's real API skip themselves. The same suite runs with the key on `CI` pushes to `main`, where the existing docs-only path filter still applies.

**CI fails on your PR:** fix it on the same branch and push. Don't open a second PR. After three honest attempts, `afx block` with the failing output.

## 6. Deploy and Done

A merge to `main` starts `deploy.yml`: plan, Railway + Vercel deploys, staging verification, then the `deployed/staging` tag moves to the verified commit. Its "Sync tickets" job (deploy sync, `scripts/afx.py deploy-sync`) then reads every PR merged since the previous successful `deployed/staging` commit:

Before either deployment can start, the plan checks that the target commit (including a manual retry's SHA) has exactly one Alembic migration head. If it has two heads, the workflow stops with "two migration heads" and lists the revisions. A rejected migration graph counts as a backend deploy failure in ticket sync. Fix the graph on `main` before deploying again.

Railway's service settings for the backend (Dockerfile builder, `/health` check, restart policy) live in `.railway/railway.ts`. The backend deploy job plans that file against staging and applies any difference before `railway up`; a failed plan or apply fails the backend deploy like any other failure. Change those settings in the file through a PR, never in the Railway dashboard.

- **Verified deploy:** each PR's ticket → **Done**, with a staging link comment.
- **Failed deploy:** each ticket → **Blocked** + `needs-wilson`, with the run link. The range isn't consumed: the next successful deploy covers it again and moves those tickets to Done.
- Deploy sync writes only when the repo variable `AFX_DEPLOY_SYNC_MODE` is `apply`; otherwise it only logs what it would do.

**Failed because of the change itself:** a re-run fails the same way, so the ticket needs a fix PR. Wilson removes `needs-wilson` and moves it from Blocked to Ready, which makes it an ordinary Ready ticket: agents and the PE leave `needs-wilson` tickets alone, so the label has to go for anyone to pick it up. An agent claims it with `afx start` (Ready → In Progress) and opens a fix PR that names the same ticket. When that fix's deploy is verified, deploy sync covers the failed commit and the fix together and moves the ticket to Done.

**Retries:** re-run the failed Deploy jobs, or run "Deploy" by hand (`workflow_dispatch`) with the commit's `sha`. Never fix ticket states by hand. A sync that was missed after a deploy is replayed with `python3 scripts/afx.py deploy-sync recover --mode apply` (it needs the `deploy-sync/baseline/<sha>` record the deploy wrote).

## 7. Daily reconciliation

`delivery-reconcile.yml` runs daily at 08:17 Sydney. It replays a missed deploy sync for the current `deployed/staging` (in `apply` mode only), then publishes one drift digest on the run summary without moving any ticket: In Progress for more than 3 days with no PR, In Review with no open PR, Done without a deploy-sync marker, Backlog/Ready moves by an application or anyone other than Wilson, PRs merged into `main` by anyone other than `agentfx-fleet-bot`, open PRs into `main` in conflict with it for more than a day (with their author, dated from `pr-policy`'s first conflict status on the PR's latest commit), and anything it couldn't check. Wilson acts on the drift findings.

If Linear records an application (`botActor`) on a move under Wilson's account, the digest flags the move as drift and names the app. A separate **Moves into Backlog or Ready** section lists every move into either state in the window, with the ticket, previous and new state, UTC time, and who moved it. If Linear records Wilson's user ID but no application, the entry reads `Wilson (by hand or through a tool)` and is not flagged as drift. The section is omitted when no moves into either state occurred in the window.

## 8. Wilson's part

- Moves tickets out of Triage, into Ready, and to Canceled.
- Answers `needs-wilson` tickets.
- Reviews PRs that touch trading code or carry a Money-path approval request.
- Owns the GitHub ruleset, the Linear integration settings, `AFX_DEPLOY_SYNC_MODE` and the hosted PE prompt ([cutover checklist](delivery-cutover-checklist.md)).

## Migrations

Only one branch receives migrations, so keep a single Alembic head on `origin/main` (`.claude/rules/migrations.md`).
