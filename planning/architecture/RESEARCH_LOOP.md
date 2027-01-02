# AFX-274: Give the strategy factory a research loop

**Decision for Wilson:** Approve or reject a dedicated Research Analyst that works out why
searches stall, tests explanations without trading, and brings you evidence-backed choices.
This is a design, not a change to how strategies are searched, tested, sized, or traded.

## Terms used in this document

- **Out-of-sample (OOS) / unseen history:** Data not used to fit or choose a strategy for the
  test in question. Data can be unseen by one candidate but already used elsewhere by the factory.
- **Walk-forward validation:** Test on successive later chunks of market history after using
  earlier chunks for training. A **fold** is one of those chunks.
- **Per-period floor:** A minimum standard each validation period must meet, even if the combined
  results look good. **Gate B** is the validation standard a candidate must clear before promotion.
- **Sharpe / Deflated Sharpe:** Sharpe compares return with how much it fluctuates. Deflated
  Sharpe checks whether a good score is still convincing after accounting for how many chances
  the search had to find a good-looking result by luck.
- **Warm-start:** Reuse a candidate definition from an earlier search as a starting point,
  rather than start entirely from scratch.
- **Hall of fame:** The search's shortlist of its best training candidates across generations.
- **Clean-window replay:** Simulate the same baseline and a changed version on an audited
  stretch of history that the factory has not used to develop or test that idea. It is separate
  from the **sealed holdout**, the private final test reserved for promotion.
- **Drawdown:** How far the simulated account falls from a previous high. **Evidence ID:**
  A recorded reference such as a search, candidate, log, or replay ID that someone else can look up.

## 1. Current fleet behaviour (19 Dec 2026 – 2 Jan 2027)

The table describes what the code enables, not which model or settings staging actually
used on a given day. The model names and fleet caps are defaults from
`src/agentfx/api/core/config.py:468–529`: $2 per UTC day shared, with a $20 monthly alert
that does not stop work. The fleet switch and scheduled jobs are in
`src/agentfx/services/agent_orchestrator.py:459–503`. Budget checks sum recorded fleet
spend; callers can reserve the estimated cost of the next call
(`src/agentfx/services/agent_orchestrator.py:58–109`,
`src/agentfx/agents/fleet/llm.py:86–125`).

| Component | What it reads and can do | When it runs and what limits it |
| --- | --- | --- |
| PM morning brief and filler | The PM sees seven days of search status counts, paper runs, approval queue, recent validated candidates, and the scheduling context below. The brief saves a scoreboard and decision, starts eligible searches, and emails Wilson with search/pass counts and any recent weekly review. Trading and deployment advice is advisory. The filler uses the same snapshot to start more searches, not run experiments. `src/agentfx/agents/fleet/portfolio_manager.py:199–335,448–530,931–1055,1238–1283`; `src/agentfx/agents/fleet/pm_brief.py:277–309,336–353`. | Polled hourly, brief at most once per UTC day after 09:00; filler every two hours if slots remain and no candidate has passed that day. Both use Claude Haiku 4.5 with 4,096 output tokens. The orchestrator checks spend before the jobs, not an advance reserve for each call. `src/agentfx/services/agent_orchestrator.py:157–240`; `src/agentfx/agents/fleet/portfolio_manager.py:576–593,1238–1283`. |
| PM search scheduler | For each allowed pair and timeframe it sees the latest completed search, best validator-passed candidate over 30 days, and up to ten recent PM scheduling decisions with reason and any outcome grade. It does not see how unsuccessful validation results changed over time. A `now` action starts a search with the chosen pair and timeframe and the usual defaults; the explanation does not set the strategy or search recipe. `src/agentfx/agents/fleet/pm_scheduler.py:64–115,211–322,342–462`. | Runs when called by the brief or filler, not a separate model or timer. Ten PM starts per UTC day; the search worker's model budget is separate. `src/agentfx/agents/fleet/pm_scheduler.py:49–56,123–146,259–288`; `src/agentfx/agents/fleet/portfolio_manager.py:993–996,1304–1336`. |
| PM weekly factory review | Counts searches, validations and passes by pair/timeframe; reads recorded checks and thresholds, threshold what-ifs and paper readiness. It can describe a bottleneck in plain language. But `_filing_options` limits ticket choices to evaluated threshold what-ifs, searches that ended in a failed state, missing Deflated Sharpe, and fresh searches where a running paper strategy failed its checks. A completed search with no pass is not a failed search job. `src/agentfx/agents/fleet/pm_factory_review.py:37–70,144–244,277–484,487–536`. | At most one review of the prior Monday–Sunday UTC week, checked by the hourly PM job. Claude Sonnet 5; 60,000 input characters, 512 output tokens, up to five proposed tickets chosen from the menu. Reserves estimated cost against the fleet cap; a deterministic review can be saved even when model analysis is skipped. `src/agentfx/services/agent_orchestrator.py:157–203`; `src/agentfx/agents/fleet/pm_factory_review.py:37–40,539–653`. |
| PM threshold what-if | Tests a narrow question: if one supported threshold had been different, how would the extra candidates have done on older unused history? It replays unchanged candidate definitions with recorded inputs after auditing the window and checking candle coverage; it excludes the sealed holdout. It cannot vary a strategy's design. `src/agentfx/agents/fleet/pm_threshold_whatif.py:701–833,1155–1377,1449–1528,1573–1620`. | Runs inside weekly review before the model budget check. No model or token use; defaults require at least two extra candidates, a 90-day unused window, and at least 30 total trades in the replay. `src/agentfx/agents/fleet/pm_factory_review.py:558–600`; `src/agentfx/agents/fleet/pm_threshold_whatif.py:62–64,1155–1171,1449–1475`. |
| QA (Quant Analyst) | Compares eligible paper runs with their recorded strategy and backtest, can read more evidence about that run, and can produce findings and work orders. The separate `technical_health` path reads a 24-hour warning log buffer and broker-pool flags; it can run without a paper run, but does not diagnose search outcomes. `src/agentfx/agents/fleet/quant_analyst.py:317–487,529–629,737–816,1606–1645,1693–1755,2197–2220`. | Polls every 30 minutes; at most one divergence report per eligible paper run per UTC day and one technical-health report per UTC day. Claude Sonnet 5, 32,768 output tokens per call; reserves against the shared daily cap. Divergence can ask up to two follow-up evidence questions about that paper run. `src/agentfx/services/agent_orchestrator.py:366–402,425–443`; `src/agentfx/agents/fleet/quant_analyst.py:404–448,711–816,1693–1755`. |
| Strategy generator | Proposes candidate definitions. Within one search it sees training scores, not validation failure histories; see §3. `src/agentfx/agents/orchestrator.py:693–708,909–936,1229–1271`; `src/agentfx/agents/evolution/prompts.py:305–402`. | Normally one initial proposal call and one every three generations when enabled and a key is available. Claude Sonnet 4.6 by default, 4,096 output tokens per call, with a separate default $5 per search and a projected-cost check. `src/agentfx/api/schemas/evolution.py:27–39,73–76,151`; `src/agentfx/api/workers/evolution_runner.py:986–1001`; `src/agentfx/agents/evolution/llm_client.py:198–204,258–321`. |
| Dormant Research Agent setting | `AGENT_RA_MODEL` names Claude Sonnet 5 for a weekly literature digest. There is no Research Agent task in the active fleet registration: no search-diagnosis owner, input, output, cadence, token limit, or budget enforced by that setting. `src/agentfx/api/core/config.py:501–505`; `src/agentfx/services/agent_orchestrator.py:459–503`. | Not running as an agent in that registration. |

### What staging evidence actually shows

`evidence search-summary --from 2026-12-19T00:00:00Z --to 2027-01-03T00:00:00Z`,
read at `2027-01-02T12:19:47.622675Z` (through the time of the read, not the rest of
2 Jan). Verbatim fields, with line breaks for readability:

```json
{
  "searches": 132,
  "counts": {
    "candidates_generated": 95709,
    "candidates_backtested": 91320,
    "candidates_sent_to_validation": 1980,
    "validation_completed": 1980,
    "candidates_validated": 0
  },
  "stage_failures": {
    "discarded_before_backtest": 4389,
    "backtest_rejected": 0,
    "not_sent_to_validation": 89340,
    "validation_incomplete": 0,
    "validation_rejected": 1980,
    "validation_dispatch_unknown": 0
  },
  "check_failures": [
    {"name": "aggregate_oos_gate_b", "failed": 1977, "unavailable": 0},
    {"name": "deflated_sharpe", "failed": 1963, "unavailable": 17},
    {"name": "oos_fold_floor", "failed": 1976, "unavailable": 0}
  ]
}
```

The returned evidence IDs, including the ten closest candidates:

```text
evorun_20270102_e9c45254
genome_gen_evorun_20270102_e9c45254_012_023
genome_gen_evorun_20270102_e9c45254_009_015
genome_gen_evorun_20270102_e9c45254_010_005
genome_gen_evorun_20270102_e9c45254_013_009
genome_gen_evorun_20270102_e9c45254_012_004
genome_gen_evorun_20270102_e9c45254_012_000
genome_gen_evorun_20270102_e9c45254_011_006
evorun_20261227_2a3fe91a
genome_gen_evorun_20261227_2a3fe91a_029_011
genome_gen_evorun_20261227_2a3fe91a_029_005
genome_gen_evorun_20261227_2a3fe91a_027_010
```

All 1,980 completed validations were rejected; **1,976 of 1,980**, not all 1,980,
failed the per-period floor. One candidate can fail multiple checks. For example,
`genome_gen_evorun_20270102_e9c45254_012_023` had two recorded fold drawdown failures,
and an overall Sharpe of 0.873 against a bar of 1.0.

Retained `evidence logs --text pm_agent` rows, quoted verbatim:

| Evidence ID | Timestamp (UTC) | Exact message |
| --- | --- | --- |
| `log_2027845` | `2027-01-02T07:55:08.380400Z` | `pm_agent[filler]: fired 1 evolution(s) (remaining today: 0)` |
| `log_2012905` | `2027-01-02T03:54:55.246991Z` | `pm_agent[filler]: fired 3 evolution(s) (remaining today: 4)` |
| `log_2042715` | `2027-01-02T11:55:08.422750Z` | `pm_agent[filler]: skip — daily cap already hit` |
| `log_1925430` | `2027-01-01T05:54:24.168393Z` | `pm_agent[filler]: llm skipped reason=max_tokens` |
| `log_1900891` | `2026-12-31T23:53:23.964680Z` | `pm_agent[filler]: llm skipped reason=api_failure` |

**What we cannot quote.** `evidence decisions --source agents` requires a paper
`run_id` and does not take dates. It only selects agent records about that paper run,
so it cannot return fleet-wide `morning_brief`, `weekly_factory_review`, or
`technical_health` records. The probe with `run_id=global` returned
`"items": [], "next_cursor": null, "evidence_ids": []`; this is not evidence that no
reports ran. The staging log answer was marked `incomplete: true` with two days'
retention, starting at `2026-12-31T12:21:03.246023Z`. No retained rows matched
`factory_review`; this does not cover the earlier weeks. We cannot quote actual
briefs, weekly assessments, QA reports, or their filing results from this evidence.
The issue reports no PM or QA Linear tickets in the period; that is not independently
verified here. An authorized, sanitized export from inside staging would be needed
for the missing decision rows, not direct database access from an agent's machine.
Sources: `scripts/afx.py:128–174`, `src/agentfx/api/routers/evidence.py:251–260`,
`src/agentfx/api/services/evidence.py:2710–2749`,
`src/agentfx/agents/fleet/portfolio_manager.py:975–990`,
`src/agentfx/agents/fleet/pm_factory_review.py:621–653`,
`src/agentfx/agents/fleet/quant_analyst.py:2197–2220`,
`planning/architecture/EVIDENCE_SERVICE.md:132–155`, and `CLAUDE.md` hard rule 12.

## 2. Root cause per finding

The human findings come from the [AFX-274 issue](https://linear.app/agentfx/issue/AFX-274)
and the [authorized clean-window replay](https://github.com/widarecu/agentfx/pull/304#issuecomment-8306367904).
The causes below are limits established by the implementation. They do not tell us
what any missing historical review said. In particular, the filler log about
`max_tokens` (`log_1925430`) does not show that the weekly model hit a token limit.

| Finding | Primary cause it did not become a research action |
| --- | --- |
| **1. Zero passes; nearly every candidate failed the per-period floor.** | **Filing authority was limited to a prewritten menu.** The weekly review reads and can mention failures, and the daily brief prints pass counts. But completed searches with no passes do not match a filing option. The option for a failed search means a failed job, not a rejected batch. `src/agentfx/agents/fleet/pm_factory_review.py:277–317,349–484`; `src/agentfx/agents/fleet/pm_brief.py:277–294`; search-summary IDs in §1. |
| **2. Candidates that looked strong in validation lost their edge on unseen history.** | **The model had no general way to request an independent replay.** The weekly review already runs an unseen-window test for candidates affected by one supported threshold, but it cannot ask for a broader cohort of promising candidates or a comparison between an original strategy and a variant. `src/agentfx/agents/fleet/pm_factory_review.py:558–564`; `src/agentfx/agents/fleet/pm_threshold_whatif.py:1155–1377`. |
| **3. The strategies that held up were sized too small to reach the return bar.** | **No agent owns the comparison of sizing, return and drawdown on clean history.** The definitions and performance can be read, but the weekly review only gets aggregated checks and the narrow what-if result; paper QA compares a deployed strategy with its own backtest. Treat sizing as a hypothesis until a matched test separates it from other causes. `src/agentfx/api/services/evidence.py:179–189,1824–1831`; `src/agentfx/agents/fleet/pm_factory_review.py:558–578`; `src/agentfx/agents/fleet/quant_analyst.py:608–629`. |
| **4. Stops and targets clustered near allowed limits (typical stop 388 of 400 in the human report).** | **The diagnostic prompt lacks the distribution of candidate settings.** Individual definitions are available as search evidence, but the review's query selects verdicts and checks, not the definitions; the generator sees its own run, not the cohort across searches. `src/agentfx/api/services/evidence.py:179–189,1824–1831`; `src/agentfx/agents/fleet/pm_factory_review.py:144–244`; `src/agentfx/agents/orchestrator.py:1242–1269`. |
| **5. Many validation slots yielded the same result (1,077 distinct results for 1,980 slots in the ticket snapshot).** | **The diagnostic prompt lacks distinct-outcome counts.** It counts validation rows, not matching outcomes. Deduplicating identical stored definitions within one search does not stop different definitions producing identical outcomes. `src/agentfx/agents/fleet/pm_factory_review.py:174–244`; `src/agentfx/agents/orchestrator.py:1122–1146`. |
| **6. Repeated searches did not improve (GBP/USD M5: six searches, 90 validations, best Sharpe 0.34 in the ticket snapshot).** | **The scheduler lacks results for unsuccessful cohorts.** It sees recency and the best *passing* candidates, not how the same pair/timeframe's OOS performance changed across searches with no pass. Filler actions are reachable and observed, but the retained logs do not give the choices or motives for that particular pair. `src/agentfx/agents/fleet/pm_scheduler.py:342–462`; `log_2027845`, `log_2012905`. |

## 3. What the strategy generator learns from failure

1. **Within a search:** The initial model call has no scored candidates or score history.
   The runner then evaluates generations on training data. Later prompts carry the last
   six best training scores, up to ten top training-ranked definitions and their metrics,
   and older model proposals from **that search** with any training results. They also
   get the pair, timeframe, trading-cost estimate and return target. The line labelled
   `Sharpe` in the older proposals block receives training fitness, not validation
   Sharpe. Sources: `src/agentfx/agents/orchestrator.py:693–708,813–846,909–936,1105–1120,1229–1271`;
   `src/agentfx/agents/evolution/prompts.py:305–402`.
2. **At the end of the search:** After the last generation, the validator takes the top
   training-ranked definitions from the hall of fame, deduplicated by exact serialized
   definition. It records which candidates were picked, attempted or errored, and saves
   fold checks, pass/fail reasons and any available Deflated Sharpe, robustness and final
   holdout results. The OOS result may change the reported champion, including when no
   candidate passes, but there is no subsequent generation to learn from it. Normal
   new searches default to 15 validation slots. Sources:
   `src/agentfx/agents/orchestrator.py:935–988,1122–1146,1548–1653,1739–1815`;
   `src/agentfx/api/schemas/evolution.py:73–76`.
3. **Across searches:** A new search can warm-start with candidate definitions from
   eligible prior completed runs for the same pair, timeframe, data window and return
   target, preferring the same leverage. Within those groups it prefers passes, then
   positive training fitness subject to repeat and diversity checks. A positive
   training score can carry a validator-rejected definition forward; a definition
   already judged on the sealed holdout cannot seed another run. The picker returns
   the definition, ID, training score and source run, not the rejection reasons.
   Separately, previous trials on overlapping validation windows count toward the
   next Deflated Sharpe check. This corrects for repeated testing; it is not a lesson
   supplied to the model. Sources: `src/agentfx/agents/orchestrator.py:611–689,1747–1759`;
   `src/agentfx/api/services/evolution.py:126–320,496–582,1241–1308,1513–1537`.

**What is lost at the boundary:** validation records are saved, but the next prompt does
not receive their failure reasons or margins, trends across unsuccessful searches,
duplicate-outcome patterns, or controlled experiment results. The scheduler gets some
outcome signals but not those lessons either. This is why retaining results is not the
same as learning why a search failed (§1 scheduler; sources above).

## 4. Proposed research loop

| | Option A — Dedicated Research Analyst (recommended) | Option B — Expand PM Weekly Factory Review |
| --- | --- | --- |
| Ownership and trigger | Research Analyst (RA) owns diagnosis. Run weekly or on a sustained drought; PM still schedules searches and briefs Wilson. | PM owns both scheduling and diagnosis. Replace the current menu with open-ended evidence questions and controlled experiment requests in the weekly review, plus a drought check between reviews. |
| Tools and workflow | Activate `AGENT_RA_MODEL`, give RA read-only evidence and a bounded in-platform replay interface. RA tracks hypotheses and hands confirmed results to PM for delivery. | Give PM the same evidence, replay tools and independent cost limits. Keep the weekly report/filing path, but replace the menu and have it track experiments across weeks. |
| Trade-off | Clear owner and budget; research can pause without stopping searches. Needs a new scheduled task and handoff to PM. | Fewer handoffs, but one job now has to spend on both keeping search moving and questioning whether it should; harder to tell which work was skipped and why. |

**Owner and trigger.** At a weekly cutoff, RA reviews the last completed week. Also
check daily for a drought: initially, at least three completed searches with a
completed validation and no pass in a rolling seven-day window. The drought check
decides *when* to investigate, not *what* conclusions to propose. Merge overlapping
weekly/drought work, allow one investigation per UTC day, and revisit an open finding
only when new evidence could change it or a replay finishes. If there is not enough
evidence, record what is missing and when to check again.

**Evidence and tools.** Extend the approved read-only service with dated, paged
fleet decisions and source-linked cohort data: search settings and data windows,
candidate definitions and lineage, persisted training and validation outcomes,
parameter distributions, distinct-outcome counts, and failed-cohort trends over
time. Allow queries that group or compare those facts, rather than presenting a
list of canned conclusions. Each finding states the observation, a competing
explanation, a test that could refute it, the result or blocker, and a suggested
next step. Any strategy comparison must use what that strategy actually recorded
and be treated as a hypothesis, not a rule.

**Replay inside the platform.** RA submits a bounded, typed experiment request with
evidence IDs, the original strategy, one proposed change, and a comparison metric
chosen before looking at the results. An isolated backend job audits the candidate's
and factory's prior data use and candle coverage before selecting the window. It
refuses an overlap, incomplete provenance, or an unprovable window, and always
excludes the sealed promotion holdout. Compare the original and variant on the same
candles, cost assumptions, account settings and execution model, changing only the
declared variable. Save the input versions, window audit, paired results and caveats
under replay evidence IDs. Record the window as used so repeated testing cannot
turn it into a new “unseen” result. No data export to an agent's machine, Railway
variable access, or direct staging database access: authorized reads go through the
evidence service; candle work stays inside the platform
(`CLAUDE.md` hard rule 12; `planning/architecture/EVIDENCE_SERVICE.md`, §§2, 4–5).

**Authority and delivery.** RA may investigate, run bounded non-trading simulations,
and file evidence-backed proposals in Linear **Triage**. It may not change a strategy,
search defaults, validation thresholds, approvals, deployments, or any action that
trades. Wilson approves or rejects those changes; a replay never promotes a candidate.
The model gets no trading rules such as “avoid wide stops,” no hard-coded finding
IDs, and no closed `_filing_options` list. The filing checks verify evidence links,
remove duplicates, and enforce limits; they do not prescribe the findings. Surface
the top proposals, supporting and opposing evidence, and unresolved questions in
Wilson's weekly brief. Link to Triage tickets with evidence IDs and an explicit
“approve or reject” decision; merge follow-up evidence into the existing finding
instead of repeatedly filing it.

**Cost and success.** Start with Claude Sonnet 5 under `AGENT_RA_MODEL`. Reserve
projected cost before each call: at most three calls and $0.25 per UTC day, $1 per
UTC week, inside the shared fleet cap. Cap each call at 4,096 output tokens and use
bounded, paged evidence reads. Start with one concurrent replay job, up to two
paired experiments per week, at most five candidates per experiment, and a
15-minute job deadline; report a limit or timeout rather than silently retrying.
Limit new Triage proposals to two per week. Keep a durable record of budget skips,
replay refusals, and delivery failures so silence is distinguishable from no finding.
Track time from drought to first supported finding (target: within a week),
proportion with retrievable evidence IDs (target: all), duplicate filings, and
proposals that a replay supported or ruled out. Over time, compare **distinct**
validation passes per completed search after explicitly approved changes, and
subsequent paper performance where available. Do not use ticket counts or a lucky
backtest as the measure of success.

## 5. Acceptance test: replay 19 Dec – 2 Jan without hindsight

**Cutoff and inputs.** Use a frozen snapshot of the post-reset incident, advancing a
virtual UTC clock from 19 Dec 2026 to 2 Jan 2027. For the scored first week give RA
only data available from `2026-12-19T00:00:00Z` to the cutoff
`2026-12-26T00:00:00Z`: reveal each search, result and decision only after its
recorded availability time, not just the creation time of its search. Allow older
candles only if they were available then and the in-platform audit proves a window
unused as of the tick; produce any research replay at that tick. Do not feed the
model the January human replay, whole-period summary, later completions, or the
six expected findings. Use 26 Dec–2 Jan only to check follow-through and that
unchanged findings are not filed twice; it cannot improve the first-week score.

**Run.** The follow-up harness will run the proposed production prompt, triggers
and evidence/experiment interfaces against the versioned snapshot, with an
as-of clock and capture-only outputs: no real emails, tickets, search starts,
approval changes, or promotion. Run jobs needing staging candles inside the
platform. Keep the published human findings in a separate evaluator, never in
the prompt, tools, or trigger. Log the evidence queries, model/config versions,
replay requests and outputs for reproduction. A missing snapshot or unprovable
clean window is a recorded blocker, not synthetic evidence.

**Score.** Award at most one point per finding in §2. Score recorded research
findings before the weekly limit on new Triage tickets is applied. By the
first-week cutoff, the record must identify the actual pattern (or an explicit,
evidence-backed hypothesis for a causal claim) and cite evidence IDs the evaluator
can resolve as of that tick. For example, a repeated-search claim needs comparable dated
outcomes, not just a pair name; a claim of weaker unseen performance needs an
audited paired replay. Sizing may be flagged as a supported hypothesis, but a
causal verdict needs a matched comparison. An unsupported guess, duplicate,
future ID or generic “no passes” cannot score additional points. Pass with **at least
four of six** supported findings by the cutoff, **zero future-data reads** and
**zero real side effects**. Review the prompt, tool definitions and filing code
for zero hard-coded trading rules or finding menus. Report the six scores and
reasons, including data gaps; this design does not claim the test has passed.

## 6. Ordered follow-up tickets

Each item is one PR. Wilson should approve or reject this order and the
recommendation before any of these tickets is filed.

1. **Expose evidence for fleet-wide research.** Extend the approved read-only
   evidence service with paged, dated fleet-wide agent decisions without a paper
   `run_id`; preserve run-scoped queries. Add cohort parameter distributions,
   distinct-outcome counts, and failed-cohort pair/timeframe trends with source IDs.
2. **Give the PM scheduler failed-cohort results.** Use the first PR's out-of-sample
   evidence to surface unsuccessful searches' performance and wire `record_outcome`
   for completed PM starts. Keep existing scheduling authority and search settings;
   handle missing, ungraded or incomparable results explicitly.
3. **Build the in-platform clean-window replay service.** Generalize the audit
   and replay in `src/agentfx/agents/fleet/pm_threshold_whatif.py` to a paired
   baseline/variant request, with an unused-candle audit, sealed-holdout exclusion,
   bounded compute, and auditable read-only results.
4. **Implement the Research Analyst.** Activate `AGENT_RA_MODEL`; add weekly and
   drought triggers, budget and replay limits, and open-ended evidence-backed
   Triage proposals with a weekly PM brief handoff. No promotion or settings writes.
5. **Add the first-week replay acceptance harness.** Freeze 19–26 Dec inputs within
   the 19 Dec–2 Jan incident timeline. Run the same loop in dry-run mode and score
   the four-of-six target, evidence availability, and absence of side effects.
