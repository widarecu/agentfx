# Evidence service: agents read paper runs on staging (AFX-216)

**Status:** design, December 2026. Built by three follow-up tickets (section 9). Nothing here is built yet.

**In one sentence:** one read-only service in the backend answers questions about paper runs, so an agent checks a finding against what actually happened on staging before it calls something a fault.

Terms used below:

- **Evidence ID**: the ID of the row an answer comes from, such as a run ID (`run_...`), a trade ID (`tr_...`) or a runner log entry ID. Agents quote these IDs in tickets so anyone can look up the same facts.
- **Agent key**: a long random secret that identifies one agent to the evidence service. Each agent outside the backend has its own key. A key can only read; it opens nothing else in the backend.
- **Minimum hold**: the strategy setting `min_hold_bars`. While a trade is younger than this many bars, the strategy's own stop and target are switched off and only a wide broker stop protects it (AFX-181, AFX-193).

## 1. Why

On 6 Dec the QA agent filed AFX-211 and AFX-212 as stop-loss faults. Whether they are faults depends on the strategy's minimum hold, which no agent outside the backend could read. Today:

| Who | What they can read on staging |
|---|---|
| QA agent (inside the backend) | One fixed snapshot per run: last 30 trades, last 50 equity points, the strategy and its validation folds (`_snapshot_run` in `agents/fleet/quant_analyst.py`). No follow-up questions. |
| PE, Devin, Claude Code on the laptop | Previously used Railway for logs and deploy status. Use the evidence service for both. |
| Portal API | Runs, trades and orders, but only for a logged-in user. No agent has a login, and none should use Wilson's. |

## 2. Who can read what

| Who | How it reaches the service | What it can read | What it can never do |
|---|---|---|---|
| QA agent | Calls the query layer directly inside the backend. No key needed. | Everything in section 4. | Write; see anything in section 5. |
| PE (hosted Managed Agents session) | HTTP, with its own agent key, through `scripts/afx.py evidence`. | Everything in section 4. | Same. |
| Devin (all sessions) | Same, with its own key. | Same. | Same. |
| Claude Code on Wilson's laptop | Same, with its own key. Its calls are recorded as `claude-laptop`, not as Wilson. | Same. | Same. |
| PM and Research agents | Not given access now. Adding one later is one more key. | Nothing. | |
| Wilson | The portal, as today. | Unchanged. | |

All agents get the same read rights. There is no per-agent filtering of runs: the data is paper trading on practice accounts, and every agent needs the same facts to judge a finding.

## 3. How each agent signs in

Each agent sends its key in one request header, `X-AFX-Evidence-Key`. The backend compares it, in constant time, with the keys it holds and knows which agent is calling **from which key matched**, not from anything the caller claims. The key works only on the evidence endpoints; it is not a portal login, and a portal login does not open the evidence endpoints. A missing, empty or unknown key gets `401`; the error never repeats the key.

The backend's own setting for each key is empty by default, and an empty setting means that agent is switched off. To revoke one agent, blank its setting in Railway; the others keep working.

### What Wilson sets, in order (one sitting, after build ticket 2 is deployed)

| Step | Where | Name | Value |
|---|---|---|---|
| 1 | Laptop terminal | (none) | Run `python3 -c "import secrets; print(secrets.token_urlsafe(32))"` three times: one key each for PE, Devin and the laptop. Paste each straight into the places below; never into a ticket, chat or commit. |
| 2 | Railway, backend service, staging | `EVIDENCE_KEY_PE` | The PE key. |
| 3 | Railway, backend service, staging | `EVIDENCE_KEY_DEVIN` | The Devin key. |
| 4 | Railway, backend service, staging | `EVIDENCE_KEY_CLAUDE_LAPTOP` | The laptop key. Add all three, then apply Railway's staged changes once; the backend restarts with them. |
| 5 | Anthropic Console, vault `agentfx-fleet-pe-vault` | New environment-variable credential `AFX_EVIDENCE_KEY` | The PE key. The backend never rewrites this one (unlike `GITHUB_TOKEN`). |
| 6 | Devin, Settings → Secrets (organisation) | `AFX_EVIDENCE_KEY` | The Devin key. |
| 7 | Laptop, shell profile (for example `~/.zshrc`) | `export AFX_EVIDENCE_KEY=...` | The laptop key. |
| 8 | Each agent, once | | Run `python3 scripts/afx.py evidence whoami`. It must print the agent's own name (`pe`, `devin`, `claude-laptop`) and `staging`. |

The service address is not a secret. The command defaults to the staging backend URL and reads `AFX_EVIDENCE_URL` if set, so no address has to be configured by hand.

Hosted PE reachability is not yet verified. Staging's public health endpoint returned `200` from the Devin VM, which does not check the Managed Agents network. From the hosted PE environment, run `curl --fail --silent --show-error --max-time 15 https://agentfx-staging.up.railway.app/health` without a key. If the Managed Agents environment blocks that host, the PE falls back to reading logs until its network setting allows it.

To rotate a key: generate a new one, update the Railway setting and the agent's copy, then run step 8 for that agent. Rotate at once if a key ever appears in a log, ticket or chat.

## 4. What the service answers

One module, the **query layer** (`src/agentfx/api/services/evidence.py`), holds every approved read. Each kind of evidence is one query function and one response shape. The QA agent calls the functions; the HTTP endpoints call the same functions; the command calls the endpoints. So all three give the same answer.

| Question | Endpoint (all `GET`, under `/api/v1/evidence`) | Answer |
|---|---|---|
| Which agent am I? | `/whoami` | Agent name, environment (`staging`). |
| Which paper runs exist? | `/runs?status=&pair=` | Run ID, pair, granularity, status, stop reason, start and end, trade count, P&L. |
| What is this run and its strategy? | `/runs/{run_id}` | The run, plus the strategy it trades as deployed (from `runs.parameters.dsl_json`, the copy taken at approval): stop, target, minimum hold, maximum hold, stop mode (bar close or wick), risk per trade; and its validation folds. |
| What did its trades do? | `/runs/{run_id}/trades?exit_reason=&from=&to=` | One trade answer per trade (below). Filters allow "all stop exits for this run". |
| One trade | `/trades/{trade_id}` | One trade answer. |
| Its orders | `/runs/{run_id}/orders` | Side, size, status, fill price and time. |
| Its equity | `/runs/{run_id}/equity?from=&to=` | Time, balance, open P&L. |
| What did the runner and the agents decide? | `/runs/{run_id}/decisions?source=runner` or `source=agents` | The paper runner's log for the run (`decision_logs`: orders placed, stops set, exits) and the fleet agents' own decisions about it (`agent_decisions`: QA reports and findings). |
| What did the staging backend log? | `/logs?from=&to=&level=&component=&text=` | Time, severity, logger name and sanitized message from the backend process. |
| What happened to recent staging deployments? | `/deployments?from=&to=` | Workflow start, target commit, outcome and a safe explanation of the failed phase. |
| What strategy searches ran? | `/searches?from=&to=&pair=&status=` | Native search IDs, settings, data windows, outcomes and candidate counts. |
| What did a particular search try? | `/searches/{search_id}/candidates` | Paged strategies and lineage, training backtest results, validation checks and reasons candidates did not advance. |
| Where did candidates stop across searches? | `/search-summary?from=&to=` | Stage totals, failures per check and up to ten measurable near misses. |

### Strategy search

```sh
python3 scripts/afx.py evidence searches --from 2026-12-14 --to 2026-12-20
python3 scripts/afx.py evidence candidates <search_id> --limit 50
python3 scripts/afx.py evidence search-summary --from 2026-12-14 --to 2026-12-20
```

- The range selects searches by creation time (UTC, inclusive). A missing
  bound is filled with a 90-day span; with neither bound, the last 90 days
  are read. Imported copies are excluded. Searches and candidates accept
  `--limit` and `--cursor`; follow the cursor with the same filters. A missing
  or imported search ID returns 404, whereas a native search can have no
  candidates.
- Counts are for candidate rows, not unique strategy definitions. Generated
  includes candidates replaced before backtesting when that discard was
  recorded. Backtested means there is evidence of training evaluation,
  including compiler rejections (counted separately). Sent means dispatch
  was recorded or actual validation evidence exists; completed means a
  validator verdict was saved; validated counts only passes. Historical
  missing dispatches are reported as unknown, not automatically treated as
  rejections.
- Each comparison describes its metric, unit and operator. A fraction of
  `0.10` is 10%; drawdown checks use the magnitude. Positive margins are
  favorable; zero is at the threshold and fails a strict `>` check.
  `check_status` is the recorded verdict for the whole check (or robustness
  variant); `passed` is the individual comparison, if measurable.
  Missing, non-finite or legacy unrecorded values are null. A check with no
  saved record is not replayed or evaluated using today's thresholds.
  For older searches without structured walk-forward checks, recognized
  rejection messages supply the original (possibly rounded) measurements
  and thresholds. For these records, `fold_number` is the one-based OOS
  fold ordinal from the rejection message. Unrecognized messages count as
  failures without exposing their raw text or guessing a measurement.
- The summary counts each failed check once per candidate, even if several
  folds or parameters failed. Non-measurements such as blocked holdouts are
  separate from measured failures. Near misses are rejected candidates with
  measurable deficits for their failed checks: the score sums the worst
  shortfall per check, metric and operator, divided by the absolute
  threshold (or one when it is zero). Smaller is closer to the recorded
  thresholds, not a forecast of passing checks that did not run.
- Older runs did not record candidates displaced before evaluation or
  dispatches that never produced evidence. New runs record these events
  once per discard summary and validation batch, after any validator
  verdicts. The batch records which candidates were selected, attempted,
  or hit a validator error; in-progress attempts may not yet appear.
  Results lost before a generation's normal save boundary are not
  recovered or reconstructed.

### Staging diagnostics

- **Backend logs:** `platform_log_events` keeps 48 hours. Before AFX-255 it stored
  warning timestamps only, so old rows have no text to backfill. Keep WARN and
  above and add INFO from AgentFX loggers for startup and agent-call context;
  exclude HTTP access logs, third-party INFO, DEBUG, and raw traceback bodies.
  This is the backend process stream, not Railway build output or child process
  stdout. For paper-run events in separate processes, use the existing runner
  decisions endpoint. The queue is bounded to 1,000 records and each message to
  2,048 characters; storage scales with two days of accepted application events,
  not every HTTP request. Loss markers signal queue or write failures when
  storage recovers; the lack of a marker is not proof no events were lost.
- **Deployment history:** the backend reads the existing GitHub Actions
  `deploy-result` artifacts for the deploy workflow on `main`. They survive a
  failed or unavailable backend and include the actual target SHA even on manual
  retries. Show the latest attempt for each completed workflow run, not successful
  no-change runs or stale retries. This is workflow history, not out-of-band
  Railway changes. The backend needs a fine-grained token for `widarecu/agentfx`
  with **Actions: read** only, in the staging service's
  `EVIDENCE_GITHUB_ACTIONS_TOKEN` setting. Do not put this token in an agent's
  environment. A missing token or unreachable upstream returns an audited 503.
- Each answer includes the requested and queried time span, retention, the oldest
  available log when known, and an incomplete flag. Deployment queries look back
  at most 30 days; missing or expired artifacts are flagged as gaps. The
  deployment source scans at most five workflow runs per response, so a short
  or empty page may still have a `next_cursor`. Follow it with the same filters.
- `level` is a minimum severity (omit it for all captured levels);
  `component` is an exact logger name and `text` is a case-insensitive literal
  substring of the sanitized message. Use non-sensitive search text only;
  the call record stores its digest rather than the text.

### Validation fidelity dry run

Run `python3 scripts/afx.py evidence revalidation --genome-ids ID1 ID2` with
the existing evidence key. With no IDs, `GET /revalidation` lists eligible IDs
without replaying them. The CLI submits the IDs in sequential batches of at most
five. Each batch streams progress, one JSON record per ID, and a final
`Dry run:` summary. After ten seconds without output it emits a heartbeat to
keep the connection active; the CLI omits heartbeats from its report. Missing
records or summaries, transport failures and strategy errors make the command
exit nonzero. See the [operator runbook](../runbooks/revalidation.md).

This uses the existing evidence identity, not a deploy token, shell, or database
credential. It exposes no apply operation. Replay uses a separate read-only
transaction policy with a 60-second statement timeout and no fixed batch
snapshot. A second simultaneous batch in the same process is refused; this
guard is not shared across workers or replicas. The audit records the batch
outcome, strategies processed and strategy errors, or the busy refusal. It does
not change strategies or validation results.

The report compares all five stored fold metrics to the replay using the original settings: exactly for trade count, within an absolute `0.000001` for the other metrics (floating-point noise, not a trading tolerance). Stored net profit is blank because the original fold rows did not save it. The replay uses the current candle and financing data, not a historical snapshot. For a matching replay, the report isolates the first failure in a declared sequence: drawdown interpretation, execution changes, leverage, growth override, then the fold floor and today's Deflated Sharpe, robustness and holdout checks. It does not attribute a failure to a rule if the original metrics do not match.

### The trade answer

Every trade answer states the facts a reviewer needs to settle a stop question:

| Field | Meaning | Source |
|---|---|---|
| `trade_id`, `run_id`, side, entry and exit time and price, P&L | The trade. | `trades` |
| `exit_reason` | `stop`, `target`, `max_hold`, `opposite_flip`, `user_kill` or `broker_other`. | `trades.exit_reason` |
| `configured_stop_pips`, `min_hold_bars`, `stop_mode` | The strategy's stop distance, minimum hold and stop mode. | the run's strategy |
| `bars_held` | Completed candles between entry and exit, counted the way the runner and the backtest count them (weekends and data gaps do not count). | `candles`, as `_count_bars_since` in `services/paper_runner.py` |
| `broker_stop_pips`, `broker_stop_kind` | The wide broker stop placed with the entry order, and whether it was the **fail-safe** stop (3 × the strategy stop, for strategies without a minimum hold) or the **catastrophic** stop (sized from the account, for strategies with a minimum hold). | the runner's `USER_ORDER_PLACED` log entry for the trade, matched on the broker trade ID |
| `exit_distance_pips` | How far price was from entry, against the trade, at exit. | entry and exit price, pair's pip size |
| `stop_applied` | Which stop closed the trade (below). | worked out from the fields above |
| `explanation` | One plain sentence, for example "Stop was off for the 10-bar minimum hold; at the end of the hold price was already 42 pips past entry, so the runner closed at market." | |
| `evidence_ids` | The trade ID and every log entry ID used. | |

`stop_applied` is one of:

| Value | When | Designed behaviour if |
|---|---|---|
| `strategy` | The strategy's own stop, after the minimum hold. | Exit distance is the configured stop plus normal slippage (wick mode), or plus the last bar's move past the stop (bar-close mode). |
| `strategy_at_hold_end` | Price passed the stop during the hold, and the trade closed on the first bar the hold allowed: at market in wick mode (runner log: "min_hold ended with price ... already past stop level"), at that bar's close in bar-close mode. | `bars_held` equals the minimum hold. This is what a minimum hold does, and the backtest models it (AFX-193); the distance can be several times the stop. |
| `catastrophic` | The broker's catastrophic stop fired (strategies with a minimum hold; usually during the hold). | Exit distance is close to `broker_stop_pips`. |
| `failsafe` | The broker's fail-safe stop fired (no minimum hold). | Exit distance is close to `broker_stop_pips`. |
| `none` | The trade did not exit on a stop. | |
| `unknown` | A needed fact is missing, for example no `USER_ORDER_PLACED` entry for an old trade. The answer says which fact. | Cannot be judged; say so in the ticket. |

The rule that works out `stop_applied` is a small pure function in `src/agentfx/core/stop_attribution.py`, reusing `core/protective_stops.py`, so it can be tested without a database. A **fault** is anything outside the "designed behaviour" column: for example a strategy stop that fired during the hold, or a stop exit far beyond the stop that applied.

AFX-211 and AFX-212 are the first test cases. AFX-212's five trades held exactly 5 hours (10 M30 bars) and closed 39 to 45 pips from entry on a 9-pip stop: consistent with `strategy_at_hold_end` if the strategy's minimum hold is 10 bars. AFX-211's trade (41 pips on a 14-pip stop, held 6.5 hours) needs the minimum hold and the broker stop to classify. The service, not inference from timings, settles both.

### Bounded and paged

- Every list returns at most 50 items by default and 200 at most, with a `next_cursor` to fetch the next page.
- A date range is at most 90 days.
- Database reads run in a read-only transaction with a statement time limit, so even a bug cannot write or run away.
- Each agent key is limited to 60 calls a minute (the existing in-memory rate limiter).

### Same shape for every answer

```json
{
  "environment": "staging",
  "agent": "pe",
  "as_of": "2026-12-06T10:30:00Z",
  "items": [ ... ],
  "next_cursor": null,
  "evidence_ids": ["tr_1796347845790_...", "..."]
}
```

`environment` lets the same contract serve a live environment later: that would be a separate deployment with its own keys and its own value here. Nothing is built for live now.

## 5. What is never exposed

- **No credentials or keys.** The query layer never reads `users`, `user_oanda_credentials` or `user_oanda_accounts`. No answer contains an OANDA key, a password hash, a login token, an agent key or any Railway setting.
- **No personal or account details.** Run fields `user_id`, `approved_by_user_id`, `oanda_account_id` and `process_pid`, and order `metadata`, are left out.
- **No raw stored blobs.** Answers are built field by field from declared shapes that reject unknown fields. Stored JSON (`runs.parameters`, log `outputs_json`) is never passed through as-is: the strategy is re-read through the strategy language's own model, and runner log entries keep only listed fields.
- **No raw platform log text or deployment artifacts.** Messages and logger names
  are sanitized before storage and again before serving. Configured secrets and
  common credential shapes (including authorization headers and connection URLs)
  are redacted, and emails and account numbers are masked. Deployment errors use
  fixed descriptions, not provider replies or raw GitHub job output.
- **No writes.** Every evidence endpoint is `GET`. The only row the service writes is its own call record (section 6), in a separate session.
- **No database login and no free-form queries** for any agent. A new question means a new query function in a reviewed PR.

Tests guard this (build ticket 2): one test lists every route under `/api/v1/evidence` and fails if any accepts anything but `GET`; another seeds secret-looking values (an encrypted OANDA credential, a fake token inside a runner log entry, a user's email) and fails if any endpoint's answer contains them.

## 6. Every call is recorded

Calls from agents, including QA, add one row to `evidence_calls`: the agent, the question (endpoint and its filters), the run asked about, how many items came back, the first evidence IDs returned, the result (`ok`, `not_found`, `refused`) and the time. Authentication refusals (bad key, over the rate limit) are recorded with agent `unknown`. To keep a flood of refusals from creating unbounded database writes, each backend process records at most 60 authentication refusals a minute for anonymous callers combined, and 60 more per authenticated agent. Beyond that, the backend returns `429` without writing a row; anonymous refusals never use an authenticated agent's budget. The key itself is never recorded or logged.

This is separate from `agent_decisions`, which holds the fleet's decisions; a read is not a decision, and outside agents are not fleet roles.

## 7. How the agents use it

Build ticket 3 adds the same instruction to the QA prompt (`_SYSTEM_PROMPT` in `agents/fleet/quant_analyst.py`), the PE prompt (`planning/runbooks/pe-managed-agents-setup.md` and the kickoff) and the `work-issue` skill:

> Before you confirm or fix a finding about paper trading, check it against the evidence service (`python3 scripts/afx.py evidence ...`) and cite the evidence IDs. If the answer shows designed behaviour, say so and do not build a fix.

The command wraps the endpoints one to one, for example:

```bash
python3 scripts/afx.py evidence whoami
python3 scripts/afx.py evidence run run_1795119693507_paper_AUD_USD_M30_c0e9f35e28
python3 scripts/afx.py evidence trades run_1795119693507_paper_AUD_USD_M30_c0e9f35e28 --exit-reason stop
python3 scripts/afx.py evidence trade tr_1796347845790_...
python3 scripts/afx.py evidence logs --level WARNING --text dispatch
python3 scripts/afx.py evidence deployments --limit 5
```

It prints the JSON answer, uses only the Python standard library (so it runs in Devin's VM and the hosted PE), and never prints the key.

Before revoking any agent's Railway access, record a real staging-ticket
read by Devin, the hosted PE, and the laptop orchestrator on AFX-255.

QA memory (AFX-199) recalls past tickets; this service gives the facts to judge them against. The two stay separate.

## 8. Choices made, and what was challenged

| Choice | Why | Rejected |
|---|---|---|
| One query layer, three ways in | One behaviour for every agent; `_snapshot_run` becomes a caller, not a second copy. | A separate copy of the queries in each path. |
| Agent keys checked in the backend | Wilson's decision of 6 Dec: one read-only key per outside agent, set once in Railway and in that agent's environment. | The GitHub-workflow route; database logins for agents; reusing the portal login. |
| Keys stored as plain Railway settings, compared in constant time | Wilson pastes the same value in two places; no hashing step. Railway already holds more sensitive settings, and the PE's Railway access never shows values. | Storing only a hash of each key: one more step for Wilson with little gain on staging. Can be added before live. |
| A new `evidence_calls` table | Records outside agents and plain reads. | `agent_decisions` (fleet roles only, decisions not reads); log lines only (not queryable, rotated away). |
| `stop_applied` worked out by the service | Every agent reaches the same verdict from the same rule. | Leaving each agent to infer it from timings, as the AFX-212 triage note had to. |

Found while designing: `_snapshot_run` and `_run_has_meaningful_activity` read `run.granularity`, which paper runs do not have (granularity is stored in `runs.parameters`). So the QA snapshot shows no granularity, and the zero-trade silence check always waits the 48-hour default instead of, for M30, 24 hours. Reported as a separate finding; build ticket 1 reads granularity from the right place.

## 9. Build tickets, in order

Each is one PR, filed into Triage. Each later ticket needs the earlier one merged.

| # | Ticket | Delivers | Done-when items from AFX-216 it carries |
|---|---|---|---|
| 1 | Evidence query layer, stop attribution and QA use | `api/services/evidence.py`, `core/stop_attribution.py`, the `evidence_calls` table and migration; `_snapshot_run` rebuilt on the layer; QA can ask follow-up questions (for example all stop exits for a run). | "a record names the agent, the question and the time" (for QA calls). Unit tests for every `stop_applied` case, with AFX-211 and AFX-212 shaped trades. |
| 2 | Read-only evidence endpoints and per-agent keys | `api/routers/evidence.py`, the agent-key check in its own module (`api/core/agent_auth.py`, not the portal login), the settings `EVIDENCE_KEY_PE`, `EVIDENCE_KEY_DEVIN`, `EVIDENCE_KEY_CLAUDE_LAPTOP` in `config.py` and `.env.example`, rate limit, call records; this note's section 3 checked against what was built. | "the answer includes the configured stop, minimum hold, bars held, the stop that applied and the exit distance" (`make test-integration`); "no response contains a credential or key, and a write is impossible" (unit test over every endpoint); call records for outside agents. |
| 3 | `afx.py evidence` command, agent instructions, and verdicts on AFX-211 and AFX-212 | The command; the instruction in section 7 in the QA prompt, PE prompt copy and `work-issue` skill. After Wilson has set the keys (section 3), the PE queries both runs and its final message gives each ticket "designed behaviour" or "fault" with the evidence IDs. | "each ticket gets a comment that says designed behaviour or fault with the evidence IDs". |

Out of scope throughout: any write to staging data, database logins or free-form queries for agents, access to OANDA or user credentials, a portal screen, and production or live environments.
