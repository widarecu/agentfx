# Cloud coding agent setup (AFX-6)

Lets a Claude Code cloud session clone this repo, run its tests, and work issues from the Linear **Ready** queue — so you can approve the result from your phone without opening the laptop. The delivery flow it follows is [delivery-pipeline.md](delivery-pipeline.md).

## 1. One-time setup Wilson does

### 1a. In the cloud agent provider (Claude Code cloud / similar)

Create an environment for this repo (`widarecu/agentfx`) and set **these secrets by name**:

| Env var | What it's for | Where to get it |
|---|---|---|
| `ANTHROPIC_API_KEY` | the cloud agent's own LLM calls | `console.anthropic.com → API keys` |
| `LINEAR_API_KEY` | `.mcp.json`'s Linear server. `scripts/afx.py start/block` use it when present; without it they send the same claim through the `afx-request.yml` workflow | See [identities.md](identities.md) for which Linear identity this must belong to |
| `GITHUB_TOKEN` | push `agent/AFX-*` branches + open PRs on this repo | See [identities.md](identities.md) for which GitHub identity this must belong to; permissions on `widarecu/agentfx` only: `Contents: write`, `Pull requests: write`, `Metadata: read` |
| `OANDA_API_KEY` | local integration tests that hit OANDA (optional: they skip without it, as on PR CI) | OANDA practice account (**never** live) |
| `OANDA_ACCOUNT_ID` | ditto | same OANDA practice account |

Deliberately not set (the cloud agent must not touch these):

| Env var | Why withheld |
|---|---|
| `RAILWAY_TOKEN` (the deploy token) | deploys only run from `main` CI, never from an agent branch. This withholds the deploy token from a cloud Claude session only; other agents do hold Railway access today, see below |
| `FERNET_KEY` | encrypts user credentials at rest; only the deployed app needs it |
| `SMTP_PASSWORD` / SendGrid key | notifications go via the deployed app, not the agent |
| Any `*_UAT` or `*_PRODUCTION` database URL | agent only runs the `test` profile |

### Railway access agents hold today (AFX-254)

Cloud Claude Code is not in use (AFX-173 was canceled), but two other agents can reach Railway staging. Both are for reading logs and deployment status only ([CLAUDE.md hard rule 12](../../CLAUDE.md#hard-rules)):

| Agent | Railway access | What it is for | Limit |
|---|---|---|---|
| Devin (Product Engineer Bot and the sessions it starts) | `MCP_RAILWAY_TOKEN`, a Railway project token for the whole staging project, stored as Wilson's personal Devin secret and used by the Railway CLI MCP server | Reading staging logs and deployment status | The rule only. The token itself can read every staging variable and change settings; it is not locked down |
| Fleet PE (hosted Managed Agents) | Railway connector, a Console OAuth sign-in by Wilson | Reading logs and deployment status | Nine read-only tools enabled by name ([PE setup](pe-managed-agents-setup.md)) |

Both are scheduled for removal or narrowing before live trading (AFX-190). Paper-run data comes from the evidence service instead ([EVIDENCE_SERVICE.md](../architecture/EVIDENCE_SERVICE.md#2-who-can-read-what)). The full inventory is in [identities.md](identities.md#deploy-and-other-integration-credentials).

### 1b. In GitHub (one click)

Repo → Settings → General → Pull Requests → turn on **Allow auto-merge**. `pr-policy` uses it to squash-merge passing `agent-authored` PRs into `main`.

### 1c. In the Linear workspace

Nothing — the GitHub integration is already live, and `.mcp.json` points at `https://mcp.linear.app/mcp` which uses `LINEAR_API_KEY` from env.

## 2. What the cloud agent needs to be able to do, verified in-session

The agent should be able to run these from a fresh clone, all green:

```bash
# Env sanity
test -n "$ANTHROPIC_API_KEY" -a -n "$LINEAR_API_KEY" -a -n "$GITHUB_TOKEN" \
  || echo "MISSING SECRET"

# Install
make dev                 # creates venv, installs dev deps + pre-commit

# Fast gate (no Docker)
make test-unit           # backend pytest (-m unit) + frontend Vitest

# Slow gate (needs Docker — most cloud providers give you docker-in-docker)
make docker-up PROFILE=test
make test-integration    # pytest -m "integration and not slow" against Postgres on :5433
make docker-down PROFILE=test
```

`make test-unit` alone is the pre-PR gate the operating model requires (per CLAUDE.md hard rule 8). `test-integration` is needed only when the change touches DB code.

## 3. First trial

Pick a small Ready issue and follow [delivery-pipeline.md](delivery-pipeline.md) §1 end to end:

1. `python3 scripts/afx.py start AFX-N --taker "Claude (cloud)" --link <session URL>` moves it Ready → In Progress.
2. Branch `agent/AFX-N-slug` off `main`, implement, run `make lint` and `make test-unit`.
3. Open a PR into `main` with `AFX-N` in the title and label it `agent-authored` → Linear moves it to **In Review**.
4. `pr-policy` passes once `CI required` is green (Money-path: once Wilson approves the latest commit) and squash-merges it.
5. The merge deploys to staging; deploy sync moves the ticket to **Done** after staging verification (or Blocked + `needs-wilson` if the deploy fails).

## 4. Troubleshooting

- **Agent picks up a Money-path issue** (trading code, not pipeline work): that's fine. Its PR still gets `agent-authored`; `pr-policy` holds it until Wilson approves the latest commit, then merges it.
- **`make test-integration` fails with "could not connect to server"**: Docker-in-Docker not enabled on the cloud agent provider. Fall back to the agent provider's hosted Postgres and set `DATABASE_URL` manually; the test profile uses port 5433 by default.
- **Linear MCP times out**: usually means `LINEAR_API_KEY` isn't set in the agent env. Check with `env | grep LINEAR_` (never log the value itself).
- **GitHub push rejected (403)**: `GITHUB_TOKEN` scope is wrong. It needs `Contents: write` + `Pull requests: write` on this repo specifically.

## 5. Off-limits (same as every agent)

- `dev` / `uat` profiles → **test** profile only.
- Live OANDA keys → **practice** only.
- Pushing to `main` → never; always through a PR that passes `CI required` and `pr-policy`.
- `needs-wilson` issues → leave them even if Ready.
