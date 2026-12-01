# Identities: who acts as whom in GitHub and Linear

**Status: current operating inventory, checked 2026-11-29 (AFX-176).** Wilson confirmed that no personal Linear API keys or GitHub personal access tokens remain. The inventory distinguishes observed actions from configured or reported access; it shows names, never credential values.

Attribution comes from the account GitHub or Linear records, not from a Source label, a signature, or a claim comment's text. This is how the approval gate distinguishes Wilson from an agent. Claude Code on Wilson's laptop intentionally uses his accounts; the platforms do not distinguish its actions from his.

**Read only the part you need:** actors, permissions and credential locations → section 1. PR approval → section 2. Adding actors, token scopes, rotation and revocation → section 3.

A GitHub App acts as `name[bot]` with an installation token that normally lasts one hour. A Linear app user is a machine account authenticated through an OAuth application; it does not use a paid seat. A ruleset is GitHub's set of merge conditions for `main`; bypass is permission to merge even when a condition is not met.

## 1. Current inventory

| Actor | GitHub identity, access and credential | Linear identity, access and credential |
|---|---|---|
| Wilson, by hand | `widarecu`; the repo admin and named code owner. Browser sign-in or GitHub CLI OAuth via the laptop keychain. Only Wilson can use the admin pull-request bypass. | **Wilson Reyes**; workspace admin, signed in on his own devices. Only Wilson approves moves out of Triage, puts work into Ready, or sets priority. |
| Claude Code on Wilson's laptop | `widarecu`, using the same `gh` sign-in and permissions. Wilson himself merges Money-path and code-owned PRs from this account by hand. | **Wilson Reyes**, through the laptop's Linear connector. Labels and signatures can indicate Claude's involvement, but the platform author is Wilson. |
| Devin (standalone and Product Engineer Bot sessions) | `devin-ai-integration[bot]`, through Cognition's Devin.ai Integration App for Git, `gh` and PRs. The installation was reported as covering all repositories with broad access, including Contents, Pull requests, Actions and Workflows. No Wilson PAT is stored in Devin. Open PRs without choosing a human author (`author_user_id` null); verify the PR author after opening. | **Devin** (Cognition-managed integration) for issue and comment writes; exact scopes not verified. Keyless `afx start` and `afx block` are written by AgentFX Pipeline, not by Devin. |
| Fleet Platform Engineer (PE), including hosted Managed Agents | `agentfx-pe[bot]` for fleet claim tags, Git pushes and PRs. App installed on `widarecu/agentfx` only: Contents and Pull requests read/write, Metadata read, no Workflows. Railway holds `AGENT_PE_GITHUB_APP_CLIENT_ID` and `AGENT_PE_GITHUB_APP_PRIVATE_KEY`; each hosted dispatch puts the minted token in the vault's `GITHUB_TOKEN` entry (identified by `AGENT_PE_GITHUB_VAULT_CREDENTIAL_ID`) and passes the same token to Git. The old personal PAT and Railway `GITHUB_TOKEN` are gone. | **AgentFX Platform Engineer** for the Ready queue, claims, agent-session replies and follow-up findings. Railway holds `LINEAR_AGENT_CLIENT_ID` / `LINEAR_AGENT_CLIENT_SECRET` (read, write, assignable, mentionable); `LINEAR_AGENT_WEBHOOK_SECRET` authenticates incoming calls and cannot write. The hosted connector's vault entry was switched to the same app's bearer token through `AGENT_PE_LINEAR_VAULT_CREDENTIAL_ID`. The session should only read Linear; the backend does the writes. |
| Fleet QA (Quant Analyst) | None; it does not write to GitHub. | **AgentFX QA** for findings in Triage; Railway `LINEAR_QA_CLIENT_ID` / `LINEAR_QA_CLIENT_SECRET` mint a read/write app token. QA does not take Ready work. |
| Fleet PM and Research | None; neither writes to GitHub. | None; neither writes to Linear. |
| Delivery automation (policy, merge, claim, deploy sync, reconcile) | `agentfx-fleet-bot[bot]` enables squash auto-merge: Contents and Pull requests write on this repo, Metadata read, no bypass. `FLEET_BOT_CLIENT_ID` and `FLEET_BOT_PRIVATE_KEY` are in the Actions `fleet-bot` environment restricted to `main`. `github-actions[bot]` writes policy and claim statuses and tags: its built-in token lasts only for the job and has the permissions declared by that job. | **AgentFX Pipeline** for workflow-driven claims, blocks, PR policy, deploy sync and reconciliation. `LINEAR_PIPELINE_CLIENT_ID` and `LINEAR_PIPELINE_CLIENT_SECRET` mint a read/write app token. The old `LINEAR_API_KEY` repository secret was reported removed in AFX-176; do not recreate it. |
| Independent pipeline reviewer | `agentfx-reviewer[bot]` (AFX-189): Pull requests and Commit statuses read/write, Contents and Metadata read, this repo only. Railway holds `AGENT_REVIEWER_GITHUB_APP_CLIENT_ID` and `AGENT_REVIEWER_GITHUB_APP_PRIVATE_KEY`. The model never receives a GitHub token, but the deployed backend can read the App key (AFX-194). | No separate Linear account. The backend sends review feedback or pause notices as **AgentFX Platform Engineer** using that app's credential; the reviewer does not change ticket state. |
| Linear's GitHub integration | **Linear Code** (Linear-managed GitHub App) links PRs to issues. The last settings inventory reported an all-repositories installation and read/write access to Contents, Pull requests, Workflows, Actions, Checks, Commit statuses and Issues. | The integration links the PR and moves the ticket to In Review. It does not set Done on merge; deploy sync owns Done. |

- The independent reviewer's identity is documented from the deployed configuration and the AFX-189 setup. A review or commit status from that App was not observed in the PRs checked for this inventory.
- Cloud Claude Code is not in use (AFX-173 was canceled); no cloud Claude identities were created. The old AgentFX Fleet Linear app is no longer used by the backend: QA and PE have separate app credentials. The old Railway `LINEAR_API_KEY` is gone.
- GitHub may let an authorized integration act as the person who authorized it. The per-Bot Devin author setting can override the organization default; the supported path is to open as the App, as on [PR #226](https://github.com/widarecu/agentfx/pull/226). The Bot setting itself was not independently verified. If a PR still opens as Wilson, have him check the Bot setting and, if needed, revoke **Devin.ai Integration** under GitHub **Settings → Applications → Authorized GitHub Apps**. Do not ask him to approve a PR recorded as his own.
- The hosted PE's GitHub MCP connector is separate from Git and `gh`. The last Console inventory (AFX-166) showed an OAuth sign-in as Wilson; its current sign-in or removal was not independently verified. Do not use it for writes. The hosted PE's Linear connector should have write tools disabled or be removed (AFX-183); whether that tool restriction was applied in the Console was not independently verified.
- AFX-175 was canceled: the narrower filing-only Linear permissions were not rolled out. Do not assume Linear prevents a writer from changing ticket state. Follow the [status owners](delivery-pipeline.md#2-who-owns-each-status); reconciliation flags moves into Backlog or Ready by anyone other than Wilson.

### Actions secret environments

| Environment | Allowed ref | Credential names | Jobs |
|---|---|---|---|
| `fleet-bot` | `main` | `FLEET_BOT_PRIVATE_KEY` (with `FLEET_BOT_CLIENT_ID` as an environment variable) | PR auto-merge |
| `pipeline` | `main` | `LINEAR_PIPELINE_CLIENT_ID`, `LINEAR_PIPELINE_CLIENT_SECRET` | Keyless claim/block, PR policy, deploy ticket sync, daily reconcile |
| `production` | `main` | `RAILWAY_TOKEN`, `RAILWAY_BACKEND_URL` (legacy inventory entry, not read by a workflow), `VERCEL_TOKEN`, `VERCEL_ORG_ID`, `VERCEL_PROJECT_ID` | Backend and frontend deploy |

The `pipeline` and `production` rows are the target for AFX-179, not evidence that the migration has happened. Before merging the workflow change, Wilson configures these environments for the exact branch `main` under the repository's **Settings → Environments → Deployment branches and tags → Selected branches and tags**. GitHub otherwise creates a referenced environment without protections. Keep repository copies through merge so the pipeline keeps working; after merge, Wilson enters and verifies fresh environment values before deleting repository copies, and regenerates the Linear client secret last. Until the repository copies are gone, the branch restriction does not protect those copies.

### Other integration credentials

| Credential | Location and use |
|---|---|
| Railway connector | Hosted PE vault; a Console OAuth sign-in by Wilson, with read-only tools for logs and deployment status. |
| `ANTHROPIC_API_KEY`; `DEVIN_API_KEY` and `DEVIN_ORG_ID` | Railway backend; fleet model calls and Devin session dispatch, respectively. |
| `OANDA_API_KEY`, `OANDA_ACCOUNT_ID` | Railway, for paper trading (practice only). GitHub CI does not use these credentials on PRs or on `main`; real OANDA tests require separately provisioned practice credentials. |

## 2. PR approval

- **Money-path tickets:** Wilson must approve the latest commit. `pr-policy` reads the named human approver from the ownership entry for `.github/CODEOWNERS` (with its default if unreadable). An App review never satisfies this requirement.
- **Code-owned paths:** GitHub requires Wilson's code-owner review for the trading paths and `.github/CODEOWNERS` itself, whatever the ticket's Risk label. The `main` ruleset dismisses prior approvals on a new push. Only the admin role has a bypass, and only on a PR. Never add an App to the bypass list.
- **Wilson-authored Money-path or code-owned PRs**, including those opened through Claude Code on the laptop: GitHub will not let Wilson approve his own PR. On a Money-path ticket, `pr-policy` directs Wilson to merge by hand; on a code-owned path, the ruleset requires the code owner's review, which Wilson cannot give himself. Wilson himself merges either by hand; laptop agents do not use his login to bypass the ruleset. The daily reconcile digest lists all merges not made by `agentfx-fleet-bot[bot]`.
- **Pipeline paths:** CI, workflows, deploy scripts and the delivery gate are not Money-path in the paper period (AFX-188; AFX-190 revisits this before live trading). The independent reviewer or Wilson must approve the latest commit; neither can approve its own PR. The reviewer never replaces a required Money-path or code-owner approval. See [reviewer setup and recovery](delivery-pipeline.md#set-up-or-recover-the-independent-reviewer-afx-189).
- **Other Normal-risk PRs:** no approval requirement unless they touch code-owned paths. When the checks pass on an `agent-authored` PR, the fleet bot enables squash auto-merge.

## 3. Procedures

### Adding a new actor

1. Give it a name and add an inventory row through a PR. Do not reuse Wilson's account.
2. If it writes to GitHub, Wilson creates a GitHub App named `agentfx-<actor>` and installs it only on this repo. For a coding actor, grant Contents write, Pull requests write and Metadata read. Never add the App as a collaborator or to a ruleset bypass list.
3. If it writes to Linear, Wilson creates an OAuth application named "AgentFX <Actor>" and uses it as a Linear app user. Grant the least scope that supports the required actions and record it in the PR. Verify that any narrower filing scopes support the required labels and comments before relying on them.
4. Keep the long-lived credential in the actor's runtime secret store. Every new GitHub Actions secret must go in a protected environment restricted to `main`, never at repository level. Record the name, location, permissions and lifetime in the inventory, never the value.
5. Verify only the platforms the actor uses: open a test PR or file a test Triage issue and check the recorded identity. For a GitHub actor, verify that its review cannot satisfy the Money-path gate. Link the evidence in the inventory PR.

### One permission set per Linear application

Linear cancels earlier tokens when the same application requests different scopes. Use one scope set and one token source for each app: `get_app_token()` for PE, `get_qa_token()` for QA, and the delivery client for Pipeline. App tokens last about 30 days; the backend caches them and workflows mint them as needed. Do not mint tokens for these applications separately. Changing an application's permissions can cancel live tokens. `tests/unit/agents/fleet/test_linear_token_scopes.py` guards this rule.

### Rotating or revoking a credential

| Credential type | Rotate | Revoke at once |
|---|---|---|
| GitHub App private key | Generate a new private key in App settings, update its secret store, then delete the old key. Existing installation tokens expire within an hour. | Delete the key or suspend the App's installation on the repo. |
| Linear OAuth application | Rotate the client secret in application settings and update its secret store. | Revoke the application's access in Linear → Settings → Applications. |
| Personal token or key (Wilson's own use only) | Wilson creates a replacement and deletes the old one. For `scripts/linear/bootstrap.py`, create a temporary key only when needed and delete it just after use. | Wilson deletes it in the owning platform's settings. |
| Third-party integration (Devin, Linear Code) | In that product's settings. | Uninstall the integration, or revoke user authorization if only its access as the user must stop. |

After rotation, update the inventory if the location, lifetime or permissions changed and verify the next action under the actor's name. Rotate at once if a value appeared in a log, ticket or chat.
