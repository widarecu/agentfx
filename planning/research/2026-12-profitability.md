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
3. **Every candidate failed Deflated Sharpe, and trial pooling raises the modeled bar.** Repeat searches on the same pair and timeframe that overlap pool their trial counts. At 350 daily OOS observations, the illustrative bar is **2.904** for 15 trials and **3.299** for 45 trials. The best recorded median OOS Sharpe was **2.44**, but that is not the full-window Sharpe that Deflated Sharpe uses.

---

## Question 1: Pre-Reset Paper Losses (Background Only)

Per the 19 Dec 2026 rescope, the cleared pre-reset paper runs were not re-analyzed. Their recorded statistics from the ticket remain background context for Question 3:

- Across 5 paper runs (181 closed trades), only **7** reached their profit target, **90** were stopped out, and **78** closed on an opposite signal.
- Winning trades averaged 13–19 pips, while stop-outs overshot the configured stop in 4 of 5 runs (configured 19, 18, 9, 14 pips vs actual averages 24.6, 29.2, 16.6, 17.8 pips), with many stops carrying `stop_applied = strategy_at_hold_end` (the stop only acted after `min_hold_bars` expired).
- Sample sizes were small (19–62 closed trades per run), so per-strategy attribution of exact dollar losses across stop overshoot, unreachable targets, costs, and entry-signal edge is not re-estimated from cleared data.

---

## Question 2: Why Does the Post-Reset Search Find Nothing?

**Replay the recorded evidence snapshot** (omit `--input-json` to fetch fresh evidence with `AFX_EVIDENCE_KEY`):

```bash
.venv/bin/python scripts/research/analyze_post_reset_searches.py --from 2026-12-19T00:00:00Z --input-json /home/ubuntu/shared_files/afx-271-post-reset-evidence.json --format markdown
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

**Proposal overlap:** Of the **141** candidates with exactly four passing folds, **0** passed current aggregate Gate B. Of all **1,005**, **48** pass Proposal 1’s fold floor alone (at least four positive-CAGR folds, worst CAGR ≥ −2%, and all five drawdowns ≤ 10%); **0** also pass current Gate B and **0** pass Proposal 1 + Proposal 3. Proposal 3 keeps Sharpe ≥ 1.0, drawdown ≤ 10%, and win rate ≥ 48%, lowers CAGR to 5%, and requires 150 trades on `H1`/`H4`/`H12`/`D`, 300 on `M1`/`M5`/`M10`/`M15`/`M30`, and leaves the weekly trade floor at 300. Proposal 2 (cap `N` at 30 and require `p ≥ 0.85`) cannot be evaluated per candidate: the evidence API does not expose `full_oos_sharpe` or stored `n_trials`. Among Proposal 1 + 3 survivors, **0** had median OOS Sharpe ≥ **2.41** (the earlier approximate comparison point; the exact modeled `N = 15` bar is **2.386**) and **0** had median OOS Sharpe ≥ **1.0**. Neither cutoff is a DSR pass test.

### 2.3 Closest Candidates and Margins

The 5 closest candidates by distance (all from `evorun_20261220_44cc9af7`, AUD/USD M30; ranks 1–4 had identical check values). The five OOS evaluation folds are numbered **3–7** because folds **0–2** are the three training slices.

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

Using `src/agentfx/core/deflated_sharpe.py` with `T = 350` daily OOS observations, `skew = 0`, Pearson `kurtosis = 3`, and a reference annualized Sharpe of 1. The analyzer reports both thresholds:

| Completed Searches on Same Pair/TF | Reconstructed Trials (`N`) | Illustrative Required Annualized Sharpe (95% bar) | Illustrative Required Annualized Sharpe (85% bar) |
|---:|---:|---:|---:|
| 1 (single candidate) | 1 | 1.399 | 0.882 |
| **1 search (15 candidates)** | **15** | **2.904** | **2.386** |
| **2 searches** | **30** | **3.161** | **2.643** |
| **3 searches** | **45** | **3.299** | **2.781** |
| 5 searches | 75 | 3.462 | 2.944 |
| 10 searches | 150 | 3.668 | 3.150 |
| 20 searches | 300 | 3.860 | 3.342 |

**Key takeaway:** The illustrative 95% bar rises from **1.399** at one trial to **2.904** at 15 trials and **3.299** at 45. All candidates failed the recorded 95% check, but the evidence API does not expose the stored trial counts or full-window daily OOS Sharpe. Comparing the modeled bar with the highest median-fold Sharpe does not establish what would pass with different pooling or probability settings.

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

### 3.3 Controlled Historical Experiments (Clean-Window Staging Run, 2 Jan 2027)

To test exit design causally (holding entry signal, pair, timeframe, costs, and window fixed), we built `scripts/research/run_exit_ablation.py`, which runs four paired variants through the production backtest engine on a clean historical window strictly before `2021-12-20T00:00:00Z` (before all post-reset search windows):

1. `baseline` — evolved exit parameters
2. `no_min_hold` — `min_hold_bars = 0`
3. `signal_exit_wide_target` — `min_hold_bars = 0`, `take_profit_pips = 800`, and `opposite_signal = True` (enables opposite-signal exits; reports how often the target still triggered)
4. `atr_stop` — `min_hold_bars = 0`, `stop_loss_pips = clamp(round(2 × median ATR_14), 5, 400)`, and `take_profit_pips = max(baseline.take_profit_pips, atr_stop + 1)` (the target floor is required by `src/agentfx/core/dsl/grammar.py`'s `stop_pips < target_pips` invariant when `atr_stop` meets or exceeds the baseline target)

**Execution:** Run inside the staging service (read-only) by the laptop orchestrator on Wilson's go-ahead on 2 Jan 2027, using `scripts/research/run_exit_ablation.py` at `967de04`:
- **Clean window:** `2020-10-19T00:00:00Z` to `2021-12-20T00:00:00Z` (14 months; staging holds OANDA candles from mid-Oct 2020, and every post-reset search window starts `2021-12-20` or later).
- **Sample:** `--top-n 5` per group across 8 pair/timeframe groups (40 candidates total, ~15 distinct strategies after de-duplicating clones), from the 132 completed post-reset searches as of `2027-01-02T11:41:43Z`, with recorded spread and leverage, zero financing, and 10,000 balance. Full JSON output is stored on Wilson's laptop.

| Pair TF | Candidate (clones) | Val OOS Sharpe | Variant | Stop / target | Min hold | Clean Sharpe | CAGR | Max DD | Hit | Trades | TP hits |
|---|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|
| AUD_USD M30 | `…9af7_027_006` (3) | 1.14 | baseline | 400 / 669 | 0 | −0.40 | −0.2% | −0.7% | 59% | 244 | 0 |
| AUD_USD M30 | `…9af7_027_006` (3) | 1.14 | no_min_hold | 400 / 669 | 0 | −0.40 | −0.2% | −0.7% | 59% | 244 | 0 |
| AUD_USD M30 | `…9af7_027_006` (3) | 1.14 | signal_exit_wide_target | 400 / 800 | 0 | −0.40 | −0.2% | −0.7% | 59% | 244 | 0 |
| AUD_USD M30 | `…9af7_027_006` (3) | 1.14 | atr_stop | 16 / 669 | 0 | −1.13 | −16.0% | −22.4% | 37% | 562 | 0 |
| AUD_USD M30 | `…9af7_024_008` (2) | 1.14 | baseline | 400 / 669 | 0 | −0.40 | −0.3% | −0.7% | 59% | 244 | 0 |
| AUD_USD M30 | `…9af7_024_008` (2) | 1.14 | no_min_hold | 400 / 669 | 0 | −0.40 | −0.3% | −0.7% | 59% | 244 | 0 |
| AUD_USD M30 | `…9af7_024_008` (2) | 1.14 | signal_exit_wide_target | 400 / 800 | 0 | −0.40 | −0.3% | −0.7% | 59% | 244 | 0 |
| AUD_USD M30 | `…9af7_024_008` (2) | 1.14 | atr_stop | 16 / 669 | 0 | −1.54 | −21.5% | −25.7% | 31% | 652 | 0 |
| USD_JPY M10 | `…fbf7_009_008` (3) | 2.44 | baseline | 29 / 90 | 30 | +0.59 | +11.6% | −8.3% | 51% | 499 | 2 |
| USD_JPY M10 | `…fbf7_009_008` (3) | 2.44 | no_min_hold | 29 / 90 | 0 | +0.37 | +6.5% | −8.8% | 49% | 513 | 2 |
| USD_JPY M10 | `…fbf7_009_008` (3) | 2.44 | signal_exit_wide_target | 29 / 800 | 0 | +0.39 | +6.8% | −8.4% | 49% | 512 | 0 |
| USD_JPY M10 | `…fbf7_009_008` (3) | 2.44 | atr_stop | 8 / 90 | 0 | −0.30 | −30.7% | −46.7% | 26% | 872 | 4 |
| USD_JPY M10 | `…fbf7_011_008` (1) | 2.05 | baseline | 40 / 120 | 60 | +0.63 | +14.4% | −11.9% | 47% | 171 | 6 |
| USD_JPY M10 | `…fbf7_011_008` (1) | 2.05 | no_min_hold | 40 / 120 | 0 | +0.62 | +13.6% | −11.6% | 47% | 174 | 6 |
| USD_JPY M10 | `…fbf7_011_008` (1) | 2.05 | signal_exit_wide_target | 40 / 800 | 0 | +0.54 | +12.1% | −10.9% | 46% | 169 | 0 |
| USD_JPY M10 | `…fbf7_011_008` (1) | 2.05 | atr_stop | 8 / 120 | 0 | +0.48 | +13.0% | −52.7% | 13% | 464 | 6 |
| USD_JPY M10 | `…fbf7_014_017` (1) | 1.90 | baseline | 40 / 120 | 60 | +0.47 | +10.3% | −11.4% | 47% | 171 | 3 |
| USD_JPY M10 | `…fbf7_014_017` (1) | 1.90 | no_min_hold | 40 / 120 | 0 | +0.47 | +10.3% | −11.3% | 46% | 173 | 3 |
| USD_JPY M10 | `…fbf7_014_017` (1) | 1.90 | signal_exit_wide_target | 40 / 800 | 0 | +0.50 | +11.4% | −10.8% | 46% | 171 | 0 |
| USD_JPY M10 | `…fbf7_014_017` (1) | 1.90 | atr_stop | 8 / 120 | 0 | +0.66 | +37.2% | −52.9% | 18% | 390 | 7 |
| USD_JPY M5 | `…c590_023_004` (1) | 1.75 | baseline | 34 / 120 | 51 | +0.40 | +5.1% | −6.8% | 35% | 95 | 11 |
| USD_JPY M5 | `…c590_023_004` (1) | 1.75 | no_min_hold | 34 / 120 | 0 | +0.35 | +4.4% | −6.8% | 34% | 96 | 11 |
| USD_JPY M5 | `…c590_023_004` (1) | 1.75 | signal_exit_wide_target | 34 / 800 | 0 | +0.80 | +12.5% | −6.3% | 35% | 88 | 0 |
| USD_JPY M5 | `…c590_023_004` (1) | 1.75 | atr_stop | 5 / 120 | 0 | −0.37 | −27.8% | −46.4% | 6% | 221 | 6 |
| USD_JPY M5 | `…c590_027_021` (1) | 1.75 | baseline | 34 / 120 | 54 | +0.39 | +5.0% | −6.8% | 35% | 95 | 11 |
| USD_JPY M5 | `…c590_027_021` (1) | 1.75 | no_min_hold | 34 / 120 | 0 | +0.35 | +4.4% | −6.8% | 34% | 96 | 11 |
| USD_JPY M5 | `…c590_027_021` (1) | 1.75 | signal_exit_wide_target | 34 / 800 | 0 | +0.80 | +12.5% | −6.3% | 35% | 88 | 0 |
| USD_JPY M5 | `…c590_027_021` (1) | 1.75 | atr_stop | 5 / 120 | 0 | −0.37 | −27.8% | −46.4% | 6% | 221 | 6 |
| USD_JPY M5 | `…c590_026_025` (3) | 1.48 | baseline | 34 / 120 | 65 | +0.42 | +5.4% | −6.8% | 35% | 94 | 11 |
| USD_JPY M5 | `…c590_026_025` (3) | 1.48 | no_min_hold | 34 / 120 | 0 | +0.35 | +4.4% | −6.8% | 34% | 96 | 11 |
| USD_JPY M5 | `…c590_026_025` (3) | 1.48 | signal_exit_wide_target | 34 / 800 | 0 | +0.80 | +12.6% | −6.4% | 35% | 88 | 0 |
| USD_JPY M5 | `…c590_026_025` (3) | 1.48 | atr_stop | 5 / 120 | 0 | −0.37 | −28.1% | −46.7% | 6% | 221 | 6 |
| AUD_USD H12 | `…f4ef_026_020` (1) | 2.97 | baseline | 400 / 800 | 0 | +0.10 | +0.2% | −1.8% | 52% | 27 | 0 |
| AUD_USD H12 | `…f4ef_026_020` (1) | 2.97 | no_min_hold | 400 / 800 | 0 | +0.10 | +0.2% | −1.8% | 52% | 27 | 0 |
| AUD_USD H12 | `…f4ef_026_020` (1) | 2.97 | signal_exit_wide_target | 400 / 800 | 0 | +0.10 | +0.2% | −1.8% | 52% | 27 | 0 |
| AUD_USD H12 | `…f4ef_026_020` (1) | 2.97 | atr_stop | 90 / 800 | 0 | +0.29 | +2.5% | −10.5% | 45% | 49 | 0 |
| AUD_USD H12 | `…f4ef_029_025` (1) | 2.84 | baseline | 400 / 800 | 0 | −0.08 | −0.2% | −2.5% | 52% | 27 | 0 |
| AUD_USD H12 | `…f4ef_029_025` (1) | 2.84 | no_min_hold | 400 / 800 | 0 | −0.08 | −0.2% | −2.5% | 52% | 27 | 0 |
| AUD_USD H12 | `…f4ef_029_025` (1) | 2.84 | signal_exit_wide_target | 400 / 800 | 0 | −0.08 | −0.2% | −2.5% | 52% | 27 | 0 |
| AUD_USD H12 | `…f4ef_029_025` (1) | 2.84 | atr_stop | 90 / 800 | 0 | +0.02 | −0.3% | −14.5% | 47% | 45 | 0 |
| AUD_USD H12 | `…f4ef_027_015` (3) | 2.84 | baseline | 400 / 800 | 0 | −0.05 | −0.2% | −2.6% | 52% | 27 | 0 |
| AUD_USD H12 | `…f4ef_027_015` (3) | 2.84 | no_min_hold | 400 / 800 | 0 | −0.05 | −0.2% | −2.6% | 52% | 27 | 0 |
| AUD_USD H12 | `…f4ef_027_015` (3) | 2.84 | signal_exit_wide_target | 400 / 800 | 0 | −0.05 | −0.2% | −2.6% | 52% | 27 | 0 |
| AUD_USD H12 | `…f4ef_027_015` (3) | 2.84 | atr_stop | 90 / 800 | 0 | +0.24 | +2.7% | −13.8% | 46% | 48 | 0 |
| GBP_USD H4 | `…cd6e_028_004` (5) | 1.12 | baseline | 391 / 504 | 0 | +1.34 | +5.5% | −2.0% | 67% | 57 | 0 |
| GBP_USD H4 | `…cd6e_028_004` (5) | 1.12 | no_min_hold | 391 / 504 | 0 | +1.34 | +5.5% | −2.0% | 67% | 57 | 0 |
| GBP_USD H4 | `…cd6e_028_004` (5) | 1.12 | signal_exit_wide_target | 391 / 800 | 0 | +1.34 | +5.5% | −2.0% | 67% | 57 | 0 |
| GBP_USD H4 | `…cd6e_028_004` (5) | 1.12 | atr_stop | 71 / 504 | 0 | +0.82 | +18.9% | −9.5% | 49% | 84 | 0 |
| EUR_USD H12 | `…de5e_027_017` (5) | 1.60 | baseline | 400 / 739 | 0 | +0.43 | +1.6% | −1.7% | 67% | 3 | 1 |
| EUR_USD H12 | `…de5e_027_017` (5) | 1.60 | no_min_hold | 400 / 739 | 0 | +0.43 | +1.6% | −1.7% | 67% | 3 | 1 |
| EUR_USD H12 | `…de5e_027_017` (5) | 1.60 | signal_exit_wide_target | 400 / 800 | 0 | +0.47 | +2.0% | −1.7% | 67% | 3 | 1 |
| EUR_USD H12 | `…de5e_027_017` (5) | 1.60 | atr_stop | 89 / 739 | 0 | +0.54 | +8.4% | −6.4% | 40% | 5 | 1 |
| USD_CHF H1 | `…e91a_029_011` (4) | 1.68 | baseline | 400 / 760 | 2 | +0.11 | +0.2% | −1.2% | 56% | 166 | 0 |
| USD_CHF H1 | `…e91a_029_011` (4) | 1.68 | no_min_hold | 400 / 760 | 0 | +0.12 | +0.2% | −1.2% | 56% | 166 | 0 |
| USD_CHF H1 | `…e91a_029_011` (4) | 1.68 | signal_exit_wide_target | 400 / 800 | 0 | +0.12 | +0.2% | −1.2% | 56% | 166 | 0 |
| USD_CHF H1 | `…e91a_029_011` (4) | 1.68 | atr_stop | 20 / 760 | 0 | −0.26 | −9.9% | −26.2% | 38% | 292 | 0 |
| USD_CHF H1 | `…e91a_029_023` (1) | 1.68 | baseline | 400 / 760 | 2 | +0.11 | +0.1% | −0.8% | 56% | 166 | 0 |
| USD_CHF H1 | `…e91a_029_023` (1) | 1.68 | no_min_hold | 400 / 760 | 0 | +0.12 | +0.1% | −0.8% | 56% | 166 | 0 |
| USD_CHF H1 | `…e91a_029_023` (1) | 1.68 | signal_exit_wide_target | 400 / 800 | 0 | +0.12 | +0.1% | −0.8% | 56% | 166 | 0 |
| USD_CHF H1 | `…e91a_029_023` (1) | 1.68 | atr_stop | 20 / 760 | 0 | −0.04 | −2.3% | −15.9% | 43% | 267 | 0 |
| GBP_USD H1 | `…4ead_018_008` (5) | 1.30 | baseline | 368 / 800 | 6 | +1.05 | +3.2% | −1.5% | 65% | 193 | 0 |
| GBP_USD H1 | `…4ead_018_008` (5) | 1.30 | no_min_hold | 368 / 800 | 0 | +0.93 | +2.8% | −1.5% | 65% | 193 | 0 |
| GBP_USD H1 | `…4ead_018_008` (5) | 1.30 | signal_exit_wide_target | 368 / 800 | 0 | +0.93 | +2.8% | −1.5% | 65% | 193 | 0 |
| GBP_USD H1 | `…4ead_018_008` (5) | 1.30 | atr_stop | 35 / 800 | 0 | −0.05 | −4.4% | −20.1% | 40% | 382 | 0 |

**Sharpe change vs. baseline across all 40 candidates (better by > 0.1 / worse by > 0.1 / within 0.1):**
- `no_min_hold`: **0 better / 8 worse / 32 unchanged** (20 of 40 already had `min_hold_bars = 0`)
- `signal_exit_wide_target`: **5 better / 8 worse / 27 unchanged**
- `atr_stop`: **11 better / 29 worse / 0 unchanged**

**Causal verdicts:**
- **Entry-signal generalization is the primary bottleneck:** Baselines that scored 1.1–3.0 validation OOS Sharpe dropped to −0.40 to +0.63 on unseen 2020–2021 history in 6 of 8 groups; only GBP_USD H4 (+1.34) and GBP_USD H1 (+1.05) stayed above 1.0.
- **`no_min_hold` — worsened / no improvement:** Zero candidates improved; 8 worsened (all in groups with `min_hold_bars > 0`).
- **`signal_exit_wide_target` — indistinguishable overall:** 5 improved (USD_JPY M5), 8 worsened, 27 unchanged. Profit targets were rarely reached in any variant (0 TP hits on most rows).
- **`atr_stop` — worsened risk-adjusted performance:** Sharpe fell in 29 of 40 candidates and max drawdown jumped to 15%–53% in most groups. Where the entry signal had an edge (GBP_USD H4: CAGR +5.5% → +18.9% at 9.5% drawdown), the CAGR jump came from larger position sizing due to the tighter stop, not a better exit.
- **Stop-distance sizing under-utilizes the drawdown budget:** Candidates with 368–400 pip stops returned 0.1%–5.5% CAGR with only 0.7%–2.6% drawdown, confirming why wide-stop strategies fail Gate B's 15% CAGR bar even when Sharpe > 1.0.

**Limits:** 14-month clean window only; ~15 distinct strategies across 40 top-5 candidates (heavy cloning); zero financing; H12 groups had only 3–27 trades.

Reproducible commands (local CSV or authorised in-staging read-only DB):

```bash
.venv/bin/python scripts/research/run_exit_ablation.py \
  --candles-csv /path/to/clean_pre_2021_12_20_candles.csv \
  --evidence-json /path/to/post_reset_evidence.json \
  --pair AUD_USD --timeframe M30 --top-n 10 --format markdown
```

```bash
PYTHONPATH=/app/src python /tmp/afx271/run_exit_ablation.py --from-db --window-start "${AFX271_WINDOW_START:?set audited UTC start}" --window-end "${AFX271_WINDOW_END:?set audited UTC end}" --evidence-json /tmp/afx271/post_reset_evidence.json --pair AUD_USD --timeframe M30 --top-n 10 --format markdown
```

`--top-n` ranks candidates that completed validation (including rejections) by aggregate OOS Sharpe. Use `--candidate-ids ID1 ID2` to pin the sample instead.

---

## Question 4: Proposals for Wilson (Ranked by Expected Effect)

Each proposal below is also posted as a separate comment on AFX-271 for Wilson to approve or reject.

### Proposal 1: Relax the Per-Period OOS Fold Floor from 5/5 to 4/5 Positive Folds
- **Proposed values:** Require at least **4 of 5** OOS folds with CAGR > 0%, worst single fold CAGR ≥ **−2%**, and max drawdown ≤ **10%** in all 5 folds (unchanged).
- **Evidence & derivation:** 1,005 / 1,005 post-reset candidates had at least one fold with nonpositive CAGR. Of the 141 candidates with four passing folds, 48 also meet the proposed worst-fold return and drawdown limits.
- **Expected effect:** 48 candidates would clear this one check instead of zero. None of those 48 would clear current Gate B, so the change alone would not advance any candidate in this cohort.
- **Risk:** A strategy with one mild losing quarter (−2% to 0%) can advance to paper trading; mitigated by keeping the 10% drawdown cap in every fold and paper-first validation.
- **Decision:** Approve or reject?

### Proposal 2: Cap Deflated Sharpe Trial Pooling for Paper Promotion & Expose DSR Inputs in Evidence API
- **Proposed values:** For **paper-trading promotion**, cap pooled `N` at **30** (2 searches per pair/timeframe) and use DSR probability ≥ **0.85** (keeping `p ≥ 0.95` and full pooling for live promotion). Also expose `n_trials`, `full_oos_sharpe`, and `required_sharpe` on the `evidence candidates` route.
- **Evidence & derivation:** At 350 daily OOS observations and the inputs in Section 2.4, the 95% bar is **2.904** at 15 trials and **3.299** at 45. At 85% it is **2.386** at 15 trials and **2.643** at 30 trials.
- **Expected effect:** Lowers the modeled bar while still penalizing multiple testing. The current evidence cannot establish which candidates would pass the revised DSR rule.
- **Risk:** Higher false-positive rate into paper trading; acceptable because paper trading is the sandbox before live approval.
- **Decision:** Approve or reject?

### Proposal 3: Align Paper-Promotion Gate B CAGR (≥ 5%) and Trade Count (≥ 150 on H1–D)
- **Proposed values:** Lower Gate B CAGR for paper promotion from **15%** to **5%**, and lower `min_trades` from **300** to **150** on `H1`, `H4`, `H12` and `D`. Keep the existing 300-trade floor elsewhere.
- **Evidence & derivation:** 935 / 1,005 candidates failed CAGR ≥ 15% and 807 / 1,005 failed trades ≥ 300, even when Sharpe ≥ 1.0 (137 passed) and drawdown ≤ 10% (905 passed). Low-leverage strategies with 0.26% max drawdown and 1.14 Sharpe cannot hit 15% CAGR without scaling risk.
- **Expected effect:** Lowers two barriers for lower-return or lower-frequency strategies. Zero observed candidates pass this version of Gate B together with Proposal 1.
- **Risk:** Lower-return strategies may take longer to prove edge on paper.
- **Decision:** Approve or reject?

### Proposal 4: Remove Trading Rules from `prompts.py` and Lift `stop < target` in `grammar.py`
- **Proposed values:** Remove the `stop < target` and `min_hold_bars` recommendations from `src/agentfx/agents/evolution/prompts.py`, and remove the `stop < target` hard constraint in `src/agentfx/core/dsl/grammar.py` (keeping safety bounds on stop/target).
- **Evidence & derivation:** Aligns with Wilson's standing direction (AFX-229: no trading rules in agent instructions) and removes the artificial grammar wall that forces every candidate into `target > stop`.
- **Expected effect:** Opens the search space to mean-reversion and high-win-rate strategies (e.g., wider stop, tighter target) that are currently illegal in the DSL.
- **Risk:** Wider-stop / tighter-target strategies can suffer tail losses if not paired with strict drawdown checks (mitigated by the 10% per-fold drawdown cap).
- **Decision:** Approve or reject?

### Proposal 5: Run the Clean-Window Exit Ablation Job on Real Pre-2021-12-20 Candles *(Executed 2 Jan 2027)*
- **Status:** Authorised by Wilson and executed read-only inside staging on 2 Jan 2027 (`2020-10-19` to `2021-12-20`; results and causal verdicts recorded in Section 3.3). Kept here for traceability alongside the Linear proposal comment.
- **Decision:** Already approved and executed; optional follow-up if longer clean history or financing-adjusted replay is desired.

---

## What We Still Do Not Know

1. **Generalization beyond the 14-month clean window and prompt-removal generation:** The 2 Jan 2027 clean-window staging run settled the paired exit ablations on 14 months of unseen history (`2020-10-19` to `2021-12-20`, zero financing, ~15 distinct strategies), but did not test overnight financing costs or measure how removing `prompts.py` / `grammar.py` rules changes newly generated strategies (which requires a separate search run after Proposal 4).
2. **Exact stored `n_trials` and full-period OOS Sharpe per candidate:** `afx.py evidence candidates` currently omits these fields even though the validation serializer has them. Adding them (part of Proposal 2) replaces reconstructed trial counts with exact persisted numbers.
3. **Whether the current DSL indicator set has enough raw entry-signal edge after spread:** In the 2 Jan 2027 clean-window run, 6 of 8 pair/timeframe groups dropped from 1.1–3.0 validation OOS Sharpe to −0.40 to +0.63 on unseen history, and none of the exit variants rescued them. Only GBP_USD H4 (+1.34) and GBP_USD H1 (+1.05) held above 1.0. If entry-signal overfitting persists after Proposals 1–4, a follow-up ticket should evaluate search regularization and new features/regimes.
