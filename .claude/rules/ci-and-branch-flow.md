---
paths:
  - ".github/**"
  - "scripts/deploy_staging.py"
  - "scripts/railway_deploy.py"
  - "scripts/pr_policy.py"
  - ".railway/**"
  - "Dockerfile"
---

# CI, deploy and branch-flow files

These files control what reaches `main` and staging. These are **Risk: Normal**: they merge without Wilson while nothing trades real money (AFX-188; AFX-190 revisits this before live). Only `.github/CODEOWNERS` itself stays owned, so the trading protection can't be dropped (CLAUDE.md rule 3).

Read `planning/runbooks/delivery-pipeline.md` before changing any of:
- `ci.yml`: the only PR gate; `CI required` must fail when any job fails. The OANDA practice key stays out of PR runs.
- `pr-policy.yml` / `scripts/pr_policy.py` / `pr-review-relay.yml`: one AFX ticket per PR, ticket state, Money-path approval (trading code only), independent pipeline review, squash auto-merge only for `agent-authored`.
- `deploy.yml` "Sync tickets" (`scripts/afx.py deploy-sync`): the only thing allowed to set Linear issues to Done or (after a failed deploy) Blocked.
- `delivery-reconcile.yml`: daily replay of a missed sync plus the drift digest; it never moves other tickets.

Changing which token, App or Linear key a workflow uses, or who may approve: read the matching section of `planning/runbooks/identities.md` first (its opening lines say which section).

## Actions secrets

- Store new Actions secrets in `pipeline`, `production`, `fleet-bot`, or another environment that Wilson has restricted to the exact `main` branch. Never add repository-level secrets. Wilson configures an environment before any job names it: GitHub otherwise creates it with no branch restrictions.
- Keep PR CI and branch relays free of stored secrets. Use trusted `main` code for secret-consuming jobs and pass any branch-supplied request as data, not as shell code. A manual dispatch with secrets must use `main`.
- Record new secret names and their environment in the identities inventory and `TestSecretsOnlyFromMain` in `tests/unit/scripts/test_delivery_workflows.py`. GitHub's built-in `${{ github.token }}` is job-scoped; give it only the permissions the job needs.

Deploy facts:
- `deploy.yml` runs on every push to `main` (each merged PR): plan, then Railway (`scripts/railway_deploy.py`: `railway up --detach`, then polls the deployment until Railway reports it built and healthy, so a failed build or health check fails the job) and Vercel (`vercel deploy --prod`), then staging verification, then the `deployed/staging` tag and ticket sync.
- CI E2E still uses a GitHub Actions Postgres service on 5432 and runs uvicorn/vite on 8000/5173, pinned with `PLAYWRIGHT_BASE_URL` and `API_BASE_URL`. Local E2E uses the Docker test profile (5174/8001). Moving CI to `make e2e` is a pending follow-up.
- The `Dockerfile` is the single production image, also used locally by compose. It runs `alembic upgrade head`, `python scripts/seed_instruments.py`, then `uvicorn agentfx.api.main:app`.
- The `RAILWAY_TOKEN` secret needs a Railway **Project** token, not an Account token; both give the same `Invalid RAILWAY_TOKEN` error.
