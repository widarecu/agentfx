# Why No AgentFX Strategy Is Profitable (December 2026)

**Ticket:** AFX-271 (rescoped 19 Dec 2026 after the staging reset)  
**Data snapshot:** 67 completed post-reset searches (1,005 completed validations) via `scripts/afx.py evidence`, as of `2026-12-27T13:28:56Z`.  
**Scope:** Analysis and proposals only. No trading rules, validation thresholds, prompts, or search code were changed.

---

## Plain-Language Glossary

- **Sharpe ratio:** Risk-adjusted return — average return divided by how bumpy those returns are. Higher is better; 1.0 means steady gains relative to volatility.
- **CAGR (Compound Annual Growth Rate):** Annualized net percentage return after trading costs.
- **Max drawdown:** The largest peak-to-trough drop in account equity during a test period.
- **Out-of-sample (OOS) fold:** A slice of historical price data held back from the search and used only to test whether a strategy still works on unseen data. AgentFX tests each candidate across **5 contiguous OOS folds** (the last 30% of the 4.5-year unsealed window).
- **Gate B:** The aggregate pass/fail bar across the OOS period: median fold Sharpe ≥ 1.0, max drawdown ≤ 10%, win rate ≥ 48%, at least 300 trades, and CAGR ≥ 15%.
- **Per-period fold floor (`oos_fold_floor`):** A separate rule requiring **every single one** of the 5 OOS folds to have CAGR strictly above 0% and max drawdown ≤ 10%.
- **Deflated Sharpe Ratio (DSR):** A statistical penalty for trying many strategies on the same historical data. The more candidates tested (`N`), the higher the Sharpe ratio a winner must achieve to prove it was not just lucky (pass bar: probability ≥ 95%).
- **Minimum hold (`min_hold_bars`):** Number of price bars a trade must stay open before the strategy's normal stop or opposite-signal exit can close it (only a wide catastrophic stop acts during the minimum hold).
- **ATR (Average True Range):** A measure of how much price typically moves per bar in recent history.

---

## Executive Summary

Across **67 completed post-reset searches** (49,456 candidates generated, 47,130 backtested, **1,005 sent to validation**), **zero strategies passed validation**.

Three facts explain why:

1. **Every single validated candidate (1,005 / 1,005) failed the per-period fold floor** because at least one of its 5 OOS folds had non-positive CAGR. Removing Deflated Sharpe alone would have advanced **zero** candidates.
2. **Aggregate Gate B rejected 1,002 / 1,005 candidates**, mostly on CAGR ≥ 15% (935 failed) and trade count ≥ 300 (807 failed) — even when Sharpe ≥ 1.0 (137 passed) and drawdown ≤ 10% (905 passed).
3. **Deflated Sharpe makes passing mathematically out of reach almost immediately.** Because each search uses the same 5-year rolling window (minus 183 sealed days), repeat searches on the same pair and timeframe overlap almost completely and pool their trial counts. Even after the **first search** (`N = 15`, `T = 350` daily OOS observations), the illustrative required annualized Sharpe is **2.90**, rising to **3.16** after 2 searches (`N = 30`) and **3.30** after 3 searches (`N = 45`). The highest median OOS Sharpe achieved by any of the 1,005 candidates was **2.44**.

---

## Question 1: Pre-Reset Paper Losses (Background Only)

Per the 19 Dec 2026 rescope, the cleared pre-reset paper runs were not re-analyzed. Their recorded statistics from the ticket remain background context for Question 3:

- Across 5 paper runs (181 closed trades), only **7** reached their profit target, **90** were stopped out, and **78** closed on an opposite signal.
- Winning trades averaged 13–19 pips, while stop-outs overshot the configured stop in 4 of 5 runs (configured 19, 18, 9, 14 pips vs actual averages 24.6, 29.2, 16.6, 17.8 pips), with many stops carrying `stop_applied = strategy_at_hold_end` (the stop only acted after `min_hold_bars` expired).
- Sample sizes were small (19–62 closed trades per run), so per-strategy attribution of exact dollar losses across stop overshoot, unreachable targets, costs, and entry-signal edge is not re-estimated from cleared data.

---

## Question 2: Why Does the Post-Reset Search Find Nothing?

**Reproducible command:**

```bash
.venv/bin/python scripts/research/analyze_post_reset_searches.py --from 2026-12-19T00:00:00Z --format markdown
```

### 2.1 Stage-by-Stage Funnel (67 Completed Searches)

| Stage | Count | Share of Generated |
|---|---:|---:|
| Candidates generated | 49,456 | 100.0% |
| Discarded before backtest | 2,326 | 4.7% |
| Backtested | 47,130 | 95.3% |
| Not sent to validation | 46,125 | 93.3% |
| Sent to validation (15 per search) | 1,005 | 2.0% |
| Validation completed | 1,005 | 2.0% |
| **Validated (passed all checks)** | **0** | **0.0%** |

**Has anything passed validation since the 19 Dec reset?** No — **0 of 1,005** validated candidates across all 67 completed searches. (Pre-reset Dec 3–19 records were cleared in the staging reset.)

### 2.2 Per-Check Failure Breakdown (1,005 Completed Validations)

| Validation Check | Passed | Failed | Fail Rate |
|---|---:|---:|---:|
| **Aggregate Gate B (overall)** | **3** | **1,002** | **99.7%** |
| — Sharpe ≥ 1.0 | 137 | 868 | 86.4% |
| — Max drawdown ≤ 10% | 905 | 100 | 10.0% |
| — Win rate ≥ 48% | 406 | 599 | 59.6% |
| — Total trades ≥ 300 | 198 | 807 | 80.3% |
| — CAGR ≥ 15% | 70 | 935 | 93.0% |
| **Per-period fold floor (overall)** | **0** | **1,005** | **100.0%** |
| — CAGR > 0% in all 5 folds | 0 | 1,005 | 100.0% |
| — Max drawdown ≤ 10% in all 5 folds | 707 | 298 | 29.7% |
| **Deflated Sharpe probability ≥ 95%** | **0** | **1,005** | **100.0%** |
| **Passed BOTH Gate B and fold floor** | **0** | **1,005** | **100.0%** |

- Across all 5,025 individual OOS folds (1,005 × 5), **2,877** failed CAGR > 0% and **664** failed max drawdown ≤ 10%.
- Candidates failed an average of **2.97 of 5 folds**. Passing-fold distribution (0 / 1 / 2 / 3 / 4 / 5 folds passed): **133 / 271 / 175 / 285 / 141 / 0**.
- Deflated Sharpe probabilities: **median 1.75%**, **90th percentile 17.39%**, **max 45.48%** (pass bar: 95%).

### 2.3 Closest Candidates and Margins

The 5 closest candidates by distance (all from `evorun_20261220_44cc9af7`, AUD/USD M30; ranks 1–4 had identical check values):

| Check & Threshold | Ranks 1–4 (`..._024_008` et al.) | Margin | Rank 5 (`..._027_006`) | Margin |
|---|---:|---:|---:|---:|
| Aggregate Sharpe ≥ 1.0 | 1.138 | +0.138 (pass) | 1.138 | +0.138 (pass) |
| Aggregate drawdown ≤ 10% | 0.26% | +9.74% (pass) | 0.23% | +9.77% (pass) |
| Aggregate win rate ≥ 48% | 62.5% | +14.5% (pass) | 62.5% | +14.5% (pass) |
| Aggregate trades ≥ 300 | 297 | −3 (fail) | 297 | −3 (fail) |
| Aggregate CAGR ≥ 15% | 0.75% | −14.25% (fail) | 0.68% | −14.32% (fail) |
| Fold 3 CAGR > 0% | −0.37% | −0.37% (fail) | −0.34% | −0.34% (fail) |
| Fold 4 CAGR > 0% | −0.0054% | −0.0054% (fail) | −0.0044% | −0.0044% (fail) |
| Folds 5, 6, 7 CAGR > 0% | +0.75% / +0.87% / +1.00% | pass | +0.68% / +0.79% / +0.90% | pass |
| Deflated Sharpe ≥ 95% | 15.92% | −79.08% (fail) | 15.91% | −79.09% (fail) |

Notice two things:
- These candidates had strong risk-adjusted consistency (Sharpe 1.14, 62.5% win rate, 0.26% max drawdown), yet failed CAGR ≥ 15% by 14.25 percentage points because their position sizing was tiny relative to the 10% drawdown budget, and failed Fold 4 by **0.0054%** CAGR.
- The highest aggregate OOS Sharpe across all 1,005 candidates was **2.440** (USD/JPY M10), which passed Aggregate Gate B overall but failed 2 of 5 OOS folds and Deflated Sharpe.

### 2.4 Deflated Sharpe Trial-Count Growth on Overlapping 5-Year Windows

Each PM-started search uses the most recent 5 years of history with the latest 183 days sealed (~4.5 years unsealed; 30% OOS ≈ **350 daily observations**). Because `src/agentfx/api/services/evolution.py` pools prior validation trials whenever evaluation windows overlap by ≥ 50% of the shorter span, **every repeat search on the same pair and timeframe adds 15 more trials** to the same pool.

Across the 40 `(pair, timeframe)` groups in the 67 completed searches, **26 already have repeated overlapping searches** (e.g., GBP/USD M5 has 3 completed searches: reconstructed `N = 15 → 30 → 45`).

Using `src/agentfx/core/deflated_sharpe.py` with `T = 350` daily OOS observations, normal returns (`skew = 0`, `kurtosis = 3`), and the default 95% pass bar:

| Completed Searches on Same Pair/TF | Reconstructed Trials (`N`) | Illustrative Required Annualized Sharpe (95% bar) | Illustrative Required Annualized Sharpe (85% bar) |
|---:|---:|---:|---:|
| 1 (single candidate) | 1 | 1.40 | 0.88 |
| **1 search (15 candidates)** | **15** | **2.90** | **2.41** |
| **2 searches** | **30** | **3.16** | **2.66** |
| **3 searches** | **45** | **3.30** | **2.80** |
| 5 searches | 75 | 3.46 | 2.96 |
| 10 searches | 150 | 3.67 | 3.17 |
| 20 searches | 300 | 3.86 | 3.36 |

**Key takeaway:** With 15 candidates validated per search on ~350 daily OOS observations, the required annualized Sharpe jumps from **1.40** (`N=1`) to **2.90** on the **very first search**, and climbs above **3.30** by the third search. Because no candidate in 67 searches even reached 2.50 median OOS Sharpe, Deflated Sharpe at `p ≥ 0.95` with cumulative cross-search pooling effectively blocks all candidates from search 1 onward. *(Note: the evidence API does not expose the stored `n_trials` or the full-period daily OOS Sharpe used by DSR, so this comparison is illustrative using the repo's exact formula.)*

---

## Question 3: Is the Search Looking in the Wrong Place?

### 3.1 What Shapes Does the Post-Reset Search Actually Produce?

Inspecting the 1,005 post-reset validated candidates reveals a major surprise compared to the pre-reset paper strategies:

| Parameter (1,005 validated candidates) | 10th Percentile | Median | 90th Percentile | Grammar Limit |
|---|---:|---:|---:|---:|
| Stop loss (pips) | 31.2 | **388** | **400** | 5 – 400 |
| Take profit (pips) | 85 | **745** | **800** | 5 – 800 |
| Target / stop ratio | 1.88 | 2.03 | 3.27 | > 1.0 (`stop < target`) |
| Minimum hold (bars) | 0 | **4** | 30 | 0 – (`max_hold - 1`) |
| Maximum hold (bars) | 72 | **2,636** | **2,880** | ≤ 2,880 |

- **391 of 1,005 candidates (38.9%) have `min_hold_bars = 0`.**
- Instead of tight stops and long minimum holds, the post-reset genetic algorithm is pushing stops, targets, and max holds **all the way to the grammar ceilings** (400 pips, 800 pips, 2,880 bars).
- Removing prompt rules in `src/agentfx/agents/evolution/prompts.py` alone would **not** lift `stop < target` or the 400/800/2,880 caps, because `src/agentfx/core/dsl/grammar.py` enforces them independently.

### 3.2 Observational Comparison Across Candidate Cohorts

Comparing the 1,005 validated candidates by `min_hold_bars` and `stop_loss_pips` (observational — different entry signals, not paired causal tests):

| Minimum Hold (bars) | Count | Median OOS Sharpe | P90 OOS Sharpe | Median CAGR | Median Win Rate | Median Trades | Mean Passing Folds / 5 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 0 | 391 | −0.456 | 0.924 | −0.64% | 50.0% | 62 | 1.95 |
| > 0 | 614 | +0.029 | 1.181 | +0.01% | 38.2% | 170 | 2.08 |

| Stop Loss (pips) | Count | Median OOS Sharpe | P90 OOS Sharpe | Median CAGR | Median Win Rate | Median Trades | Mean Passing Folds / 5 |
|---|---:|---:|---:|---:|---:|---:|---:|
| ≤ 50 | 238 | −0.005 | 1.181 | −1.40% | 34.5% | 203 | 1.74 |
| 50 – 200 | 141 | +0.029 | 0.900 | 0.00% | 33.3% | 15 | 2.08 |
| > 200 | 626 | −0.099 | 1.138 | −0.12% | 50.0% | 169 | 2.13 |

Observational data does **not** show that `min_hold_bars = 0` or wider stops alone produce profitable OOS strategies: every cohort has median OOS Sharpe near or below zero and averages ~2 passing folds out of 5.

### 3.3 Controlled Historical Experiments (Harness Built; Real Clean-Window Candles Required)

To test exit design causally (holding entry signal, pair, timeframe, costs, and window fixed), we built `scripts/research/run_exit_ablation.py`, which runs four paired variants through the production backtest engine on a clean historical window strictly before `2021-12-20T00:00:00Z` (before all post-reset search windows):

1. `baseline` — evolved exit parameters
2. `no_min_hold` — `min_hold_bars = 0`
3. `signal_exit_wide_target` — `min_hold_bars = 0`, `take_profit_pips = 800` (reports whether target ever triggered)
4. `atr_stop` — `min_hold_bars = 0`, `stop_loss_pips = clamp(round(2 × median ATR_14), 5, 400)`

**Why not executed yet:** No real historical FX candles or OANDA practice key are provisioned on this VM, and staging DB access is off-limits (Hard Rule 12). We did **not** run profitability claims on synthetic candles. Once an audited pre-`2021-12-20` candle CSV is provided (or run inside staging), the exact command is:

```bash
.venv/bin/python scripts/research/run_exit_ablation.py \
  --candles-csv /path/to/clean_pre_2021_12_20_candles.csv \
  --evidence-json /path/to/post_reset_evidence.json \
  --pair AUD_USD --timeframe M30 --top-n 10 --format markdown
```

---

## Question 4: Proposals for Wilson (Ranked by Expected Effect)

Each proposal below is also posted as a separate comment on AFX-271 for Wilson to approve or reject.

### Proposal 1: Relax the Per-Period OOS Fold Floor from 5/5 to 4/5 Positive Folds
- **Proposed values:** Require at least **4 of 5** OOS folds with CAGR > 0%, worst single fold CAGR ≥ **−2%**, and max drawdown ≤ **10%** in all 5 folds (unchanged).
- **Evidence & derivation:** 1,005 / 1,005 post-reset candidates failed `oos_fold_floor` on CAGR > 0%, including 141 candidates that passed 4/5 folds and the top 5 closest candidates (which missed Fold 4 by −0.0054%). Requiring 5/5 consecutive ~3-month folds to be strictly positive rejects strategies with normal single-quarter flat regimes.
- **Expected effect:** Unblocks the 141 candidates that passed 4/5 folds from automatic rejection while still blocking fragile strategies (0–3 passing folds: 864 candidates remain rejected).
- **Risk:** A strategy with one mild losing quarter (−2% to 0%) can advance to paper trading; mitigated by keeping the 10% drawdown cap in every fold and paper-first validation.

### Proposal 2: Cap Deflated Sharpe Trial Pooling for Paper Promotion & Expose DSR Inputs in Evidence API
- **Proposed values:** For **paper-trading promotion**, cap pooled `N` at **30** (2 searches per pair/timeframe) and use DSR probability ≥ **0.85** (keeping `p ≥ 0.95` and full pooling for live promotion). Also expose `n_trials`, `full_oos_sharpe`, and `required_sharpe` on the `evidence candidates` route.
- **Evidence & derivation:** On ~350 daily OOS observations, `p ≥ 0.95` demands annualized Sharpe **2.90** after just 1 search (`N=15`) and **3.30** after 3 searches (`N=45`), above the best observed median OOS Sharpe (2.44). At `N ≤ 30` and `p ≥ 0.85`, the illustrative bar is **2.41–2.66**, reachable by genuinely strong strategies while still penalizing multiple testing.
- **Expected effect:** Stops Deflated Sharpe from permanently locking out every pair/timeframe after 1–2 searches on the 5-year rolling window.
- **Risk:** Higher false-positive rate into paper trading; acceptable because paper trading is the sandbox before live approval.

### Proposal 3: Align Paper-Promotion Gate B CAGR (≥ 5%) and Trade Count (≥ 150 on H1+)
- **Proposed values:** Lower Gate B CAGR for paper promotion from **15%** to **5%**, and lower `min_trades` from **300** to **150** on timeframes `H1` and higher (keeping 300 on `M1`–`M30`).
- **Evidence & derivation:** 935 / 1,005 candidates failed CAGR ≥ 15% and 807 / 1,005 failed trades ≥ 300, even when Sharpe ≥ 1.0 (137 passed) and drawdown ≤ 10% (905 passed). Low-leverage strategies with 0.26% max drawdown and 1.14 Sharpe cannot hit 15% CAGR without scaling risk.
- **Expected effect:** Lets consistent, low-drawdown strategies reach paper trading instead of forcing the GA to chase high-variance bets to hit 15% CAGR.
- **Risk:** Lower-return strategies may take longer to prove edge on paper.

### Proposal 4: Remove Trading Rules from `prompts.py` and Lift `stop < target` in `grammar.py`
- **Proposed values:** Remove the `stop < target` and `min_hold_bars` recommendations from `src/agentfx/agents/evolution/prompts.py`, and remove the `stop < target` hard constraint in `src/agentfx/core/dsl/grammar.py` (keeping safety bounds on stop/target).
- **Evidence & derivation:** Aligns with Wilson's standing direction (AFX-229: no trading rules in agent instructions) and removes the artificial grammar wall that forces every candidate into `target > stop`.
- **Expected effect:** Opens the search space to mean-reversion and high-win-rate strategies (e.g., wider stop, tighter target) that are currently illegal in the DSL.
- **Risk:** Wider-stop / tighter-target strategies can suffer tail losses if not paired with strict drawdown checks (mitigated by the 10% per-fold drawdown cap).

### Proposal 5: Run the Clean-Window Exit Ablation Job on Real Pre-2021-12-20 Candles
- **Proposed values:** Approve a one-off read-only staging job (or export of audited pre-`2021-12-20` candles) to run `scripts/research/run_exit_ablation.py` on the top post-reset candidates.
- **Evidence & derivation:** Observational post-reset data cannot separate entry-signal quality from exit-parameter effects; real clean-window candles are not available on this VM.
- **Expected effect:** Gives a causal answer on whether removing `min_hold_bars`, exiting on opposite signal, or ATR-sizing stops improves OOS Sharpe on unseen history.
- **Risk:** None (read-only historical replay).

---

## What We Still Do Not Know

1. **Causal effect of exit changes on unseen real history:** Because no real historical FX candles or OANDA practice key are provisioned on this VM, `scripts/research/run_exit_ablation.py` has not yet been run on real clean-window data. Running Proposal 5 settles this.
2. **Exact stored `n_trials` and full-period OOS Sharpe per candidate:** `afx.py evidence candidates` currently omits these fields even though the validation serializer has them. Adding them (part of Proposal 2) replaces reconstructed trial counts with exact persisted numbers.
3. **Whether the current DSL indicator set has enough raw entry-signal edge after spread:** Even with `min_hold_bars = 0`, median OOS Sharpe across 391 candidates was −0.456. After Proposal 5 isolates exit effects, if entry signals still have negative OOS expectancy on clean history, a follow-up ticket should evaluate new features/regimes.
