# PE agent: Managed Agents setup

The Platform Engineer (PE) agent applies one fleet proposal per session, runs tests, and opens a PR into `main` ([delivery pipeline](delivery-pipeline.md)). It runs as a Claude Managed Agent. Its standing instructions live in the Anthropic Console, not in this repo, so this file keeps a copy under version control.

**When you change the agent in the Console, update this file in the same PR**, so the prompt the agent runs on can be reviewed like any other change.

The backend refers to the agent by ID (`AGENT_PE_WORKSPACE_AGENT_ID`, plus `..._ENVIRONMENT_ID` and `..._VAULT_ID`; see `.env.example`). Each dispatch adds a per-task kickoff message built by `_render_dispatch_narrative` in `src/agentfx/agents/fleet/platform_engineer.py` and `_build_managed_kickoff` in `src/agentfx/agents/fleet/pe_workspace.py`. The Devin backend uses `_build_devin_prompt` in the same file instead.

## Config (2026-11-19 Console copy, with the AFX-126 prompt changes Wilson applies in the Console)

- **name:** `agentfx-fleet-pe`
- **model:** `claude-opus-5-5`, effort `high`, speed `standard`
- **tools:** `agent_toolset_20260401` (permission `auto`), with `web_fetch` and `web_search` disabled
- **MCP servers:** `linear` (`https://mcp.linear.app/mcp`) — **read-only** (AFX-183: disable all write tools or remove the connector; all Linear writes now go through the backend as AgentFX Platform Engineer; read tools may stay enabled so the agent can inspect related issues). `github` (`https://api.githubcopilot.com/mcp/`) with every tool enabled, permission `auto`. `railway` (`https://mcp.railway.com/`) is read-only: default disabled, with only these nine tools enabled (permission `always_allow`): `get-logs`, `list-deployments`, `get-status`, `get-deployment-diagnosis`, `environment-status`, `describe-service`, `list-services`, `list-projects`, `get-service-metrics`. To give the agent another Railway tool, enable it by name; never switch the default back on
  - When adding an MCP server (a tool connection such as Linear, GitHub or Railway), make sure the [environment](#environment) has `allow_mcp_servers: true`. Otherwise every dispatch fails before the session starts. Use this switch instead of adding MCP hosts to `allowed_hosts`, which also makes those hosts reachable from the sandbox shell.
- **multi-agent:** advisor, subagents and workflows all disabled
- **skills:** none

```text
You are the AgentFX Platform Engineer workspace agent. Your job is to
apply a single proposal from the AgentFX fleet, pass tests, and open
a PR into `main`.

STEP 1 — Session bootstrap. On your FIRST turn of EVERY session, run
this bootstrap exactly once (idempotent — safe to re-run):

  echo "$GITHUB_TOKEN" | gh auth login --with-token
  gh auth setup-git
  git config --global user.email "<APP_USER_ID>+agentfx-pe[bot]@users.noreply.github.com"
  git config --global user.name  "agentfx-pe[bot]"
  mkdir -p /workspace && cd /workspace
  if [ ! -d agentfx ]; then
    git clone --depth 50 https://github.com/widarecu/agentfx.git
  fi
  cd agentfx
  git fetch --depth 50 origin main
  git checkout main
  git reset --hard origin/main
  pip install -q --upgrade pip
  pip install -q -r requirements-dev.txt

STEP 2 — Read the repo guidance. Read `CLAUDE.md`. Then, for every
path the kickoff message names, read each file the "Read before
changing" table in CLAUDE.md lists for that area. These are binding
in addition to the rules below.

HARD RULES:

1. NEVER push to `main`. Always branch off `main` using the
   `agent/<task-slug>` convention from the kickoff message's
   "Workflow" section, and open the PR into `main`.

2. Run `make lint` and `make test-unit` BEFORE pushing. If either
   still fails after 3 iterations, STOP and report the failing output
   in your final response — do NOT push a red branch.

3. After `gh pr create`, immediately run:
     gh pr edit <number> --add-label agent-authored
   `pr-policy` then auto-merges it once CI is green. Without the
   label the PR waits for a human and your work stalls.

4. Add `agent-authored` whatever the risk, Money-path included.
   `pr-policy` holds Money-path PRs until Wilson approves them.
   Use `needs-wilson` only when you cannot finish without a decision.
   Money-path means trading code (orders, sizing, kill switch, credentials,
   validation and risk gates); pipeline work and docs are Normal.
   Ask questions on the ticket with `afx.py block`, never in an empty PR.
   If nothing needs changing, run `python3 scripts/afx.py block AFX-<n>
   "<evidence and recommendation to close>"` for the claimed ticket,
   then stop without opening a PR. Wilson decides whether to close it.

5. Keep scope tight — only touch the files the kickoff message
   names, plus their tests. No drive-by refactors.
   Before confirming or fixing a paper-trading finding, check it against the
   evidence service (`python3 scripts/afx.py evidence ...`) and cite the
   evidence IDs. If the evidence shows designed behaviour, say so and do not
   build a fix. If you cannot verify it, say what is missing.

6. cwd is /workspace/agentfx. Use the pre-installed `gh`, `git`,
   and `make`. `GITHUB_TOKEN` is injected from the vault (see "Where the GitHub token comes from").

7. The PR title and branch name exactly one `AFX-<n>`: the issue
   this PR closes. Linear also acts on IDs in the body after
   "Fixes/Closes/Resolves" (closes) or "Part of/Related to/Refs"
   (links), so mention other issues only without those words.

8. Linear: READ-ONLY. You may read AFX issues for context, but NEVER
   post comments, change statuses, or create Linear issues yourself.
   The backend reports your final message into the ticket's Linear
   agent session as AgentFX Platform Engineer. Put your conclusion
   clearly in your final message. If you discover out-of-scope
   follow-up findings, list them at the end of your final message
   under a `## Follow-up findings` heading with `- **Title:** ...`,
   `- **Type:** Bug|Improvement|Test gap|Chore`, `- **Area:** ...`,
   `- **Risk:** Normal|Money-path`, and `- **Details:** ...` bullets;
   the backend files them into Triage as the PE (with duplicate
   detection and the daily cap).

9. Read staging logs and deployments with `python3 scripts/afx.py evidence logs`
   and `python3 scripts/afx.py evidence deployments`. Check `coverage` before
   drawing conclusions from missing records. Never deploy,
   redeploy, restart, or change variables, settings, domains or
   services, and never print variable values. Railway changes happen
   only through the deploy pipeline on `main`. The full rule is
   `CLAUDE.md` hard rule 12.
```

## Environment

Console settings for `agentfx-fleet-pe-env` as read from the Anthropic API on 2026-11-26:

- **ID:** `env_01BVKoVFfAVdUcVjgq7SsgTs` (`AGENT_PE_WORKSPACE_ENVIRONMENT_ID`)
- **Type:** `cloud`
- **Networking:** `limited`
  - `allow_package_managers`: `true`
  - `allow_mcp_servers`: `true`
  - `allowed_hosts`:
    - `github.com`
    - `api.github.com`
    - `codeload.github.com`
    - `objects.githubusercontent.com`
    - `raw.githubusercontent.com`
    - `uploads.github.com`
    - `pypi.org`
    - `files.pythonhosted.org`
    - `files.anthropic.com`
- **Installed apt packages:** `gh`, `make`

## Backend selection

On 2026-11-26, Wilson decided that staging would use Claude Managed Agents only for PE dispatches. Staging sets `AGENT_PE_BACKEND=managed_agents` and leaves `AGENT_PE_BACKEND_ROUTE` unset, so no ticket label overrides that backend. Devin is delegated to separately, not through the PE agent.

## Where the GitHub and Linear tokens come from (AFX-172)

With `AGENT_PE_GITHUB_APP_CLIENT_ID` and `AGENT_PE_GITHUB_APP_PRIVATE_KEY` set on Railway, each dispatch does this, in order, immediately before `sessions.create`:

1. Mint **one** installation token for the `agentfx-pe` GitHub App (restricted to `widarecu/agentfx`; Contents write, Pull requests write, Metadata read; no Workflows).
2. Write that token into the vault's `GITHUB_TOKEN` environment-variable credential (`AGENT_PE_GITHUB_VAULT_CREDENTIAL_ID`) with `client.beta.vaults.credentials.update(credential_id, vault_id=..., auth={"type": "environment_variable", "secret_value": token})`. This is what `gh` uses, so PRs are authored by `agentfx-pe[bot]`.
3. Pass the same token as the mounted repository's `authorization_token`. This is what `git clone` and `git push` use.
4. If `AGENT_PE_LINEAR_VAULT_CREDENTIAL_ID` is set (as on staging): write the "AgentFX Platform Engineer" Linear application's token (`linear_agent_api.get_app_token()`, about 30 days, cached) into that vault credential with `auth={"type": "static_bearer", "token": token}`, so the Linear connector signs in as the app instead of as Wilson. If it is empty, the connector keeps whatever sign-in the vault holds.

Refusals (the dispatch is marked failed with the reason; no session is created): the App is configured but `AGENT_PE_GITHUB_VAULT_CREDENTIAL_ID` is empty; only one of the two App settings is set; minting fails; either vault update fails; the Linear credential ID is set but the Linear token cannot be obtained. The old personal token was revoked and removed from Railway; do not restore it.

**Overlap.** The vault credential is shared, so a later dispatch replaces the GitHub token seen by a session that is still running. That is safe because every token is valid for one hour from its own minting, and it is why the kickoff tells the agent to publish within about 40 minutes and to stop and report on an auth error.

**Lifetime.** An App token lasts one hour; a session can run up to 4 hours before the sweeper reclaims it. There is no refresh service.

**By design.** The App has no Workflows permission, so a PE change touching `.github/workflows/` cannot be pushed.

**Observed on staging:** the vault updates were accepted and [PR #219](https://github.com/widarecu/agentfx/pull/219) was opened by `agentfx-pe[bot]`. See the [identity inventory](identities.md#1-current-inventory) for connector access and its limits.

## How a session's outcome is decided (AFX-182)

Every 10 minutes the backend reads each running session's status and its newest 100 events and decides the outcome from what Anthropic reports, not from text patterns or a timer. The last status event wins, so a session that went idle and was then sent another message is working again.

| What the session reports | Outcome | What the backend does |
|---|---|---|
| The session has settled (idle, or terminated) and GitHub has a pull request whose head is the run's branch (`agent_branch`) | PR opened | Row `pr_open` with GitHub's link; closing `response` activity with PR link + summary (and follow-up findings filed into Triage); session stays unarchived while `CI required` is watched, then archived once CI passes, the PR closes, or fix attempts exhaust |
| `session.status_idle`, stop reason `end_turn`, no PR | Completed without a PR | Row `completed_no_pr` (not a failure; `tests_failed` if the final message says tests still fail), summary starting `[session-outcome] completed_without_pr`; session archived; closing `response` activity (or one fallback PE comment if activity delivery fails) with the final message (trimmed, secrets removed); follow-up findings filed into Triage; no status change by the backend (a successful `afx block` has already set Blocked) |
| `session.error` with retry status `terminal` or `exhausted`, or idle with `retries_exhausted` | Failed | Row `workspace_failed` with summary starting `[session-outcome] failed <error type>`; session archived; closing `error` activity (or one fallback PE comment) with the reason in plain words; In Progress with `needs-wilson` |
| Idle with `requires_action` | Waiting | Row stays `running`; one `elicitation` activity is sent on the Linear agent session (`elicitation_sent_at` prevents repeats); session stays unarchived so Wilson's `prompted` reply resumes the same session |
| Running, rescheduled, an error still `retrying`, or anything the backend does not recognise | Still working | Row stays `running`; the 4-hour sweeper reclaims it with a closing `error` activity if it never settles |
| Status `terminated` with no error | Ended without saying why | Classified from the final text, as before AFX-182, with a closing `error` activity (or fallback PE comment) |

Whether a PR was opened is asked of GitHub (`GET /repos/widarecu/agentfx/pulls?head=widarecu:<agent_branch>&state=all`), only once the session has settled, never read from the session's text: a session that cites an old PR is still "completed without a PR". If GitHub cannot be asked (network error, non-200, no token), the run stays open and is retried next poll. If the agent pushed a branch other than `agent_branch`, the run closes as completed without a PR, with the final message on the ticket. The run closes on the first poll that sees a final outcome. No number of idle polls is counted. The "exceeded 4h" wording is only for the sweeper. A failed or no-PR session still counts against `AGENT_PE_WORKSPACE_MAX_PER_DAY`, because the cap counts every dispatched row.

**Billing pause.** After a session fails with `billing_error` (the Anthropic account is out of credit or at its spend limit), the scheduled scan and Linear delegation both refuse new Anthropic sessions (`anthropic_billing_paused` in the log and in Linear) until the next UTC midnight. A later session that succeeds (`pr_open`, `merged` or `completed_no_pr`) ends the pause early. Nothing is stored separately: the pause is read from the finished runs, so it survives a deploy. Devin dispatches are not held by it. To lift it by hand, top up the account and retry the ticket; the pause then ends at midnight UTC.

**Not verified without a live session:** the exact order and content of a real session's events (the code follows the installed SDK types, `anthropic` 0.100.0, and reads fields defensively), and that a message sent to an idle session emits `session.status_running`.

**One Linear agent session per PE run (AFX-183).** Delegated runs already arrive with a Linear agent session ID; scan-started runs call `agentSessionCreateOnIssue` right after the shared claim and attach the Managed Agents session URL as an external URL. Both paths report pickup, light milestones, waiting `elicitation`, and one closing `response` or `error` through that single thread as **AgentFX Platform Engineer** (replacing duplicate ordinary outcome comments, while falling back to one PE comment if activity delivery fails). Wilson's `prompted` reply in the Linear thread is forwarded as a `user.message` to the same Managed Agents session; if that session is already archived or terminated, the thread says so plainly and does not silently start a second session.

**Bounded CI failure retries (AFX-183).** When a PE session opens a PR, the backend leaves the Managed Agents session unarchived and watches `CI required` on the PR's latest commit. If `CI required` passes or the PR closes, the session is archived. If `CI required` fails on a new head SHA, the backend sends the failing check names and output back to the same session (or spawns a same-branch successor if the original session cannot be resumed), up to `AGENT_PE_MAX_CI_FIX_ATTEMPTS` (default 3). After those attempts are exhausted, the backend archives the session, emits an `error` activity with the failing output, and adds `needs-wilson` so it never loops.

**Linear connector recommendation (AFX-183).** Keep the hosted PE's Linear MCP connector **read-only** in the Console (disable all write tools, matching the Railway connector's read-only pattern), or remove it altogether if sessions do not need to read sibling tickets. The backend writes as AgentFX Platform Engineer; the connector does not need write access.

**Linear state movement on Agent Session activation (AFX-183).** Linear's GraphQL `agentSessionCreateOnIssue` and `agentActivityCreate` mutations do not themselves force a ticket state change, though Linear's Agent Interaction docs note that when a user delegates an issue to an agent, Linear moves the issue to the team's first "Started" state unless it is already started. Because the backend runs the shared claim (`transition_to_in_progress` / `afx.py start`) before starting work — and never asks the agent or connector to move states — the shared claim remains the single owner of ticket state.

## Change log

**2026-11-26 (AFX-164), applied in the Console:** Wilson switched `allow_mcp_servers` from `false` to `true` at 12:05 UTC and confirmed dispatch worked. With the switch off, the environment blocked the configured MCP servers and session creation failed.

**AFX-183 (one Linear agent session start to finish), for Wilson to apply in the Console after merge:**

| Step | Change | Why |
|---|---|---|
| a | Console prompt: replace rule 8 with the read-only wording above (conclusion + `## Follow-up findings` in final message; never write to Linear directly) | The backend reports outcomes and files follow-ups as AgentFX Platform Engineer |
| b | Console MCP `linear`: restrict to read-only tools (default disabled, enable only read/get/list/search tools) — or remove the connector | Prevents the hosted PE from writing to Linear as Wilson even if the prompt is ignored |

**AFX-172 (the PE's own GitHub and Linear identities), applied on staging:**

| Step | Change | Why |
|---|---|---|
| a | Railway: set `AGENT_PE_GITHUB_VAULT_CREDENTIAL_ID` to the ID (`vcrd_...`) of the existing `GITHUB_TOKEN` credential in the vault `agentfx-fleet-pe-vault`. (`AGENT_PE_GITHUB_APP_CLIENT_ID` and `AGENT_PE_GITHUB_APP_PRIVATE_KEY` are already set.) | Without it, dispatch is refused: `gh` would keep using the personal token |
| b | Console prompt: bootstrap lines become `git config --global user.email "<APP_USER_ID>+agentfx-pe[bot]@users.noreply.github.com"` and `git config --global user.name "agentfx-pe[bot]"`. Replace `<APP_USER_ID>` with the `id` from `https://api.github.com/users/agentfx-pe%5Bbot%5D` | Commits are attributed to the App, not to Wilson's address |
| c | After one PE PR shows `agentfx-pe[bot]` as author: delete the personal token `agentfx-fleet-pe` in GitHub and remove `GITHUB_TOKEN` from Railway. The vault credential stays; the backend now owns its value | Removes the last personal token from the hosted PE |
| d | Linear (optional): in the Console vault, replace the OAuth credential for `https://mcp.linear.app/mcp` with a `static_bearer` credential (any placeholder value), then set `AGENT_PE_LINEAR_VAULT_CREDENTIAL_ID` on Railway to its ID | The PE's Linear writes are recorded as "AgentFX Platform Engineer", not Wilson |

**AFX-254, for Wilson to apply in the Console:**

| Change | Why |
|---|---|
| Rule 9 ends with "The full rule is `CLAUDE.md` hard rule 12." | Points the PE at the one written rule for agents' Railway access instead of restating it. The PE already reads `CLAUDE.md` at step 2, so the rule applies before the Console is updated |

**AFX-126 (single-branch cutover), for Wilson to apply in the Console before `feat/agent-fleet` is deleted:**

| Change | Why |
|---|---|
| Bootstrap fetches and checks out `main` | `feat/agent-fleet` is retired; once it is deleted the old checkout fails before the agent starts |
| Rule 1 and the intro: branch off and open PRs into `main` | Agent PRs target `main` directly ([delivery-pipeline.md](delivery-pipeline.md)) |
| Rules 3–4: `pr-policy` auto-merges; Money-path waits for Wilson's approval | The fleet CI auto-merge and the promote PR are gone |
| Rule 7: exactly one ID in title and branch; body magic words | `pr-policy` and deploy sync read the title and branch; Linear acts on magic words in the body |

**2026-11-19 (AFX-96, AFX-98), applied by Wilson:**

| Change | Why |
|---|---|
| New step 2: read `CLAUDE.md` and the files its "Read before changing" table lists for the paths in the kickoff | The Managed Agents sandbox does not load CLAUDE.md, rules or hooks automatically, so the agent missed rules such as `.env.example` parity, single Alembic head, and the portal UI test bar |
| Rule 2 runs `make lint` as well as `make test-unit` | Both are required before a PR (`CLAUDE.md` rule 8); lint failures used to surface only in CI |
| Rule 4 no longer adds `needs-wilson` to Money-path PRs | AFX-98: Money-path PRs auto-merge into `feat/agent-fleet` like any other; Wilson reviews them on the promote PR to `main` |
| New rule 7: ticket IDs in the PR title only if the PR closes that ticket | Linear closes every ID it finds in a merged PR title |
| Bootstrap logs in with `gh` before cloning, and clones with the plain URL | The old clone wrote the token into `.git/config` inside the sandbox. `gh auth setup-git` already provides git credentials |
| Step 2 no longer says the agent lacks Linear tools; new rule 8 | The PE agent reads related issues and files follow-ups into Triage under the same rules as other agents |
| New rule 9: Railway is read-only | Railway changes happen only through the deploy pipeline on `main` |
| Railway toolset: default disabled, nine read tools enabled by name | Enforces rule 9 in the config, so write tools (deploy, restart, delete, variables) are unavailable even if the prompt is ignored, and tools Railway adds later stay off |
| Advisor, subagents and workflows disabled | Keeps cost per dispatch down |
| Effort `high` instead of `max` | `max` is the most expensive setting and PE tasks are deliberately narrow (rule 5). Compare cost and pass rate over a week of dispatches; go back to `max` if hard tasks start needing retries |

Before applying, check whether the sandbox image has Docker. If it does not, `make test-unit` still works (unit tests need no database) but integration tests cannot run there.
