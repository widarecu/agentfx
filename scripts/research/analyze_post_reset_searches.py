"""Analyze AFX-271's completed post-reset searches without accessing staging storage.

Collect and report: .venv/bin/python scripts/research/analyze_post_reset_searches.py --save-json /path/to/snapshot.json
Replay as JSON: .venv/bin/python scripts/research/analyze_post_reset_searches.py --input-json /path/to/snapshot.json --format json
"""

import argparse
import json
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime
from math import sqrt
from pathlib import Path
from time import monotonic, sleep

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agentfx.core.deflated_sharpe import (  # noqa: E402
    DEFAULT_DSR_THRESHOLD,
    DSR_WINDOW_OVERLAP,
    SharpeSample,
    deflated_sharpe,
)

RESET = "2026-12-19T00:00:00Z"
AGGREGATE = "aggregate_oos_gate_b"
FLOOR = "oos_fold_floor"
DSR = "deflated_sharpe"
GATE_METRICS = ("sharpe", "max_drawdown", "hit_rate", "n_trades", "cagr")
FOLD_METRICS = ("cagr", "max_drawdown")
SHAPE_METRICS = (
    "stop_loss_pips",
    "take_profit_pips",
    "tp_sl_ratio",
    "min_hold_bars",
    "max_hold_bars",
)
TRIAL_COUNTS = (1, 15, 30, 45, 60, 75, 100, 150, 300)
PROPOSED_DSR_THRESHOLD = 0.85
LOWER_TRADE_FLOOR_TIMEFRAMES = {"H1", "H4", "H12", "D"}
REQUEST_INTERVAL = 1.25


def evidence(*args):
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/afx.py"), "evidence", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or "afx evidence failed")
    return json.loads(result.stdout)


def rate_limited_evidence():
    next_request = monotonic()
    backed_off = False

    def fetch(*args):
        nonlocal next_request, backed_off
        delay = next_request - monotonic()
        if delay > 0:
            sleep(delay)
        next_request = monotonic() + REQUEST_INTERVAL
        try:
            return evidence(*args)
        except ValueError as exc:
            if backed_off or str(exc) != "afx evidence: error: HTTP 429":
                raise
            backed_off = True
            sleep(60)
            next_request = monotonic() + REQUEST_INTERVAL
            return evidence(*args)

    return fetch


def paged(fetch, *args):
    items, cursors, ids = [], set(), set()
    cursor_args = ()
    as_of = None
    while True:
        response = fetch(*args, "--limit", "200", *cursor_args)
        if as_of is None:
            as_of = response["as_of"]
        for item in response["items"]:
            if item["id"] in ids:
                raise ValueError(f"duplicate evidence ID: {item['id']}")
            ids.add(item["id"])
            items.append(item)
        cursor = response["next_cursor"]
        if not cursor:
            return as_of, items
        if cursor in cursors:
            raise ValueError("evidence repeated a pagination cursor")
        cursors.add(cursor)
        cursor_args = ("--cursor", cursor)


def collect(fetch=None, *, from_at=RESET):
    if fetch is None:
        fetch = rate_limited_evidence()
    as_of, searches = paged(
        fetch, "searches", "--from", from_at, "--status", "completed"
    )
    candidates = {}
    for search in searches:
        _, rows = paged(fetch, "candidates", search["id"])
        candidates[search["id"]] = rows
    return {
        "from": from_at,
        "as_of": as_of,
        "searches": searches,
        "candidates": candidates,
    }


def search_funnel(search, candidates):
    counts = search["counts"]
    backtested = counts["candidates_backtested"]
    sent = sum(row["sent_to_validation"] is True for row in candidates)
    completed = sum(type(row["validator_passed"]) is bool for row in candidates)
    validated = sum(row["validator_passed"] is True for row in candidates)
    if (len(candidates), sent, completed, validated) != (
        backtested,
        counts["candidates_sent_to_validation"],
        counts["validation_completed"],
        counts["candidates_validated"],
    ):
        raise ValueError(f"candidate pages disagree with search counts: {search['id']}")
    return Counter(
        searches=1,
        generated=counts["candidates_generated"],
        discarded_before_backtest=counts["candidates_generated"] - backtested,
        backtested=backtested,
        backtest_rejected=sum(
            row["backtest"]["compiler_rejected"] for row in candidates
        ),
        not_sent_to_validation=sum(
            row["sent_to_validation"] is False
            and not row["backtest"]["compiler_rejected"]
            for row in candidates
        ),
        validation_dispatch_unknown=sum(
            row["sent_to_validation"] is None
            and not row["backtest"]["compiler_rejected"]
            for row in candidates
        ),
        sent_to_validation=sent,
        validation_completed=completed,
        validated=validated,
    )


def compare_outcomes(outcomes):
    return {
        "pass": outcomes.count(True),
        "fail": outcomes.count(False),
        "unavailable": outcomes.count(None),
    }


def combined(outcomes):
    if False in outcomes:
        return False
    return True if outcomes and None not in outcomes else None


def distribution(values):
    ordered = sorted(values)
    result = {"count": len(ordered)}
    for label, quantile in (
        ("min", 0),
        ("p10", 0.1),
        ("median", 0.5),
        ("p90", 0.9),
        ("max", 1),
    ):
        value = None
        if ordered:
            position = (len(ordered) - 1) * quantile
            low = int(position)
            high = min(low + 1, len(ordered) - 1)
            value = ordered[low] + (ordered[high] - ordered[low]) * (position - low)
        result[label] = value
    return result


def recorded_checks(checks):
    aggregate, folds, dsr = {}, defaultdict(dict), {}
    for check in checks:
        metric = check["metric"]
        if check["name"] == AGGREGATE:
            aggregate[metric] = check
        elif check["name"] == FLOOR and metric in FOLD_METRICS:
            fold_key = (check["fold_index"], check["fold_number"])
            if fold_key != (None, None):
                folds[fold_key][metric] = check
        elif check["name"] == DSR and metric == "probability":
            dsr = check
    return aggregate, folds, dsr


def proposal_overlap(candidates):
    counts = dict.fromkeys(
        (
            "four_passing_folds",
            "four_passing_folds_and_current_gate_b",
            "proposal_1",
            "proposal_1_and_current_gate_b",
            "proposal_1_and_3",
            "proposal_1_and_3_sharpe_ge_2_41",
            "proposal_1_and_3_sharpe_ge_1",
        ),
        0,
    )
    for candidate in candidates:
        aggregate, folds, _ = recorded_checks(candidate["checks"])
        gate_b = all(
            aggregate.get(metric, {}).get("passed") is True for metric in GATE_METRICS
        )
        if len(folds) != 5:
            continue
        existing = [
            combined([fold.get(metric, {}).get("passed") for metric in FOLD_METRICS])
            for fold in folds.values()
        ]
        if None not in existing and existing.count(True) == 4:
            counts["four_passing_folds"] += 1
            counts["four_passing_folds_and_current_gate_b"] += gate_b
        cagrs = [fold.get("cagr", {}).get("value") for fold in folds.values()]
        drawdowns = [
            fold.get("max_drawdown", {}).get("value") for fold in folds.values()
        ]
        if (
            any(value is None for value in (*cagrs, *drawdowns))
            or sum(value > 0 for value in cagrs) < 4
            or min(cagrs) < -0.02
            or max(drawdowns) > 0.10
        ):
            continue
        counts["proposal_1"] += 1
        counts["proposal_1_and_current_gate_b"] += gate_b
        sharpe, drawdown, hit_rate, trades, cagr = (
            aggregate.get(metric, {}).get("value") for metric in GATE_METRICS
        )
        # Keep the existing trade floor outside the specified slower timeframes.
        trade_floor = (
            150 if candidate["timeframe"] in LOWER_TRADE_FLOOR_TIMEFRAMES else 300
        )
        if (
            all(
                value is not None
                for value in (sharpe, drawdown, hit_rate, trades, cagr)
            )
            and sharpe >= 1.0
            and drawdown <= 0.10
            and hit_rate >= 0.48
            and trades >= trade_floor
            and cagr >= 0.05
        ):
            counts["proposal_1_and_3"] += 1
            counts["proposal_1_and_3_sharpe_ge_2_41"] += sharpe >= 2.41
            counts["proposal_1_and_3_sharpe_ge_1"] += sharpe >= 1.0
    return counts


def validation_breakdown(candidates):
    gate = {metric: [] for metric in GATE_METRICS}
    gate_outcomes, floor_outcomes, dsr_outcomes, probabilities = [], [], [], []
    fold_metrics = {metric: [] for metric in FOLD_METRICS}
    candidate_fold_metrics = {metric: [] for metric in FOLD_METRICS}
    fold_distribution = Counter()
    failing_fold_counts = []
    for candidate in candidates:
        aggregate, fold_checks, dsr = recorded_checks(candidate["checks"])
        folds = [
            {metric: check["passed"] for metric, check in fold.items()}
            for fold in fold_checks.values()
        ]
        gate_values = [
            aggregate.get(metric, {}).get("passed") for metric in GATE_METRICS
        ]
        for metric, verdict in zip(GATE_METRICS, gate_values, strict=True):
            gate[metric].append(verdict)
        gate_outcomes.append(combined(gate_values))
        dsr_outcomes.append(dsr.get("passed"))
        if dsr.get("value") is not None:
            probabilities.append(dsr["value"])

        verdicts = [
            combined([fold.get(metric) for metric in FOLD_METRICS]) for fold in folds
        ]
        complete = len(verdicts) == 5 and None not in verdicts
        floor_outcomes.append(
            combined(verdicts) if complete or False in verdicts else None
        )
        for metric in FOLD_METRICS:
            metric_outcomes = [fold.get(metric) for fold in folds]
            fold_metrics[metric].extend(metric_outcomes)
            candidate_fold_metrics[metric].append(
                combined(metric_outcomes)
                if len(metric_outcomes) == 5 or False in metric_outcomes
                else None
            )
        if complete:
            fold_distribution[verdicts.count(True)] += 1
            failing_fold_counts.append(verdicts.count(False))

    return {
        AGGREGATE: {
            "overall": compare_outcomes(gate_outcomes),
            "metrics": {
                metric: compare_outcomes(outcomes) for metric, outcomes in gate.items()
            },
        },
        FLOOR: {
            "overall": compare_outcomes(floor_outcomes),
            "fold_metrics": {
                metric: compare_outcomes(outcomes)
                for metric, outcomes in fold_metrics.items()
            },
            "candidate_metrics": {
                metric: compare_outcomes(outcomes)
                for metric, outcomes in candidate_fold_metrics.items()
            },
            "out_of_five": {str(i): fold_distribution[i] for i in range(6)},
            "without_five_measured_folds": len(candidates) - len(failing_fold_counts),
            "mean_failed_folds": sum(failing_fold_counts) / len(failing_fold_counts)
            if failing_fold_counts
            else None,
        },
        DSR: {
            "overall": compare_outcomes(dsr_outcomes),
            "probabilities": distribution(probabilities),
        },
        "gate_and_floor_pass": sum(
            g is True and f is True
            for g, f in zip(gate_outcomes, floor_outcomes, strict=True)
        ),
    }


def candidate_shapes(candidates):
    values = {metric: [] for metric in SHAPE_METRICS}
    for candidate in candidates:
        exits = (candidate["strategy"] or {}).get("exit")
        if not exits:
            continue
        stop, target = exits["stop_pips"], exits["target_pips"]
        for metric, value in zip(
            SHAPE_METRICS,
            (
                stop,
                target,
                target / stop,
                exits["min_hold_bars"],
                exits["max_hold_bars"],
            ),
            strict=True,
        ):
            values[metric].append(value)
    return {
        "metrics": {metric: distribution(data) for metric, data in values.items()},
        "zero_min_hold": values["min_hold_bars"].count(0),
        "without_exit_spec": len(candidates) - len(values["min_hold_bars"]),
    }


def exit_observations(candidates):
    holds = {"Zero": [], "Positive": []}
    stops = {"≤ 50": [], "> 50 and ≤ 200": [], "> 200": []}
    for candidate in candidates:
        exits = (candidate["strategy"] or {}).get("exit")
        if not exits:
            continue
        holds["Zero" if exits["min_hold_bars"] == 0 else "Positive"].append(candidate)
        stop = exits["stop_pips"]
        stops[
            "≤ 50" if stop <= 50 else "> 50 and ≤ 200" if stop <= 200 else "> 200"
        ].append(candidate)

    def summarize_groups(groups):
        rows = []
        for group, members in groups.items():
            metrics = {
                metric: distribution(
                    check["value"]
                    for candidate in members
                    for check in candidate["checks"]
                    if check["name"] == AGGREGATE
                    and check["metric"] == metric
                    and check["value"] is not None
                )
                for metric in ("sharpe", "cagr", "hit_rate", "n_trades")
            }
            folds = validation_breakdown(members)[FLOOR]
            failed = folds["mean_failed_folds"]
            rows.append(
                {
                    "group": group,
                    "count": len(members),
                    "median_sharpe": metrics["sharpe"]["median"],
                    "p90_sharpe": metrics["sharpe"]["p90"],
                    "median_cagr": metrics["cagr"]["median"],
                    "median_hit_rate": metrics["hit_rate"]["median"],
                    "median_n_trades": metrics["n_trades"]["median"],
                    "mean_passing_folds": 5 - failed if failed is not None else None,
                    "without_five_measured_folds": folds["without_five_measured_folds"],
                }
            )
        return rows

    return {
        "by_min_hold_bars": summarize_groups(holds),
        "by_stop_loss_pips": summarize_groups(stops),
        "without_exit_spec": len(candidates) - sum(map(len, holds.values())),
    }


def passing_distance(checks):
    failed = {row["name"] for row in checks if row["check_status"] == "failed"}
    if not failed or any(
        row["check_status"] not in ("passed", "failed") or row["metric"] == "unparsed"
        for row in checks
    ):
        return None
    deficits = {}
    for row in checks:
        if (
            row["check_status"] == "failed"
            and row["passed"] is False
            and all(
                row[key] is not None for key in ("threshold", "margin", "comparison")
            )
        ):
            key = (row["name"], row["metric"], row["comparison"])
            deficit = -row["margin"] / (abs(row["threshold"]) or 1)
            deficits[key] = max(deficits.get(key, 0), deficit)
    return sum(deficits.values()) if {key[0] for key in deficits} == failed else None


def trial_growth(searches):
    growth, earlier = [], []
    for search in sorted(
        searches, key=lambda row: (row["completed_at"] or "", row["id"])
    ):
        start, end = search["data_window_start"], search["data_window_end"]
        window = None
        if start and end and search["data_window_source"] == "effective":
            start, end = datetime.fromisoformat(start), datetime.fromisoformat(end)
            if end > start:
                window = (start + (end - start) * 0.7, end)
        batch = search["counts"]["validation_completed"]
        overlapping = []
        if window is not None:
            start, end = window
            for (other_start, other_end), other in earlier:
                shared = min(end, other_end) - max(start, other_start)
                shorter = min(end - start, other_end - other_start)
                if shared >= shorter * DSR_WINDOW_OVERLAP:
                    overlapping.append(other)
            earlier.append((window, search))
        growth.append(
            {
                "search_id": search["id"],
                "completed_at": search["completed_at"],
                "oos_start_estimate": window[0].isoformat() if window else None,
                "oos_end_estimate": window[1].isoformat() if window else None,
                "prior_overlapping_searches": [other["id"] for other in overlapping],
                "batch_trials": batch,
                "reconstructed_n": batch
                + sum(other["counts"]["validation_completed"] for other in overlapping)
                if window
                else None,
            }
        )
    return growth


def modeled_bars(threshold=DEFAULT_DSR_THRESHOLD):
    cases = [(days, 0, 3) for days in (252, 350, 400)] + [
        (350, -2, 3),
        (350, 2, 3),
        (350, 0, 9),
    ]
    return [
        {
            "trials": trials,
            "daily_observations": days,
            "skewness": skew,
            "pearson_kurtosis": kurtosis,
            "reference_annualized_sharpe": 1.0,
            "probability_threshold": threshold,
            "implied_bar": deflated_sharpe(
                SharpeSample(days, 1 / sqrt(252), skew, kurtosis),
                trial_count=trials,
                threshold=threshold,
            )[1],
        }
        for trials in TRIAL_COUNTS
        for days, skew, kurtosis in cases
    ]


def analyze(snapshot):
    totals, grouped, pairs, timeframes = (
        Counter(),
        defaultdict(Counter),
        defaultdict(Counter),
        defaultdict(Counter),
    )
    runs, completed = defaultdict(list), []
    closest, best = [], []
    for search in snapshot["searches"]:
        if search["status"] != "completed":
            raise ValueError(f"snapshot has a non-completed search: {search['id']}")
        pair, timeframe = search["pair"], search["timeframe"]
        key = (pair, timeframe)
        rows = snapshot["candidates"][search["id"]]
        funnel = search_funnel(search, rows)
        totals.update(funnel)
        grouped[key].update(funnel)
        pairs[pair].update(funnel)
        timeframes[timeframe].update(funnel)
        runs[key].append(search)
        for row in rows:
            if row["validator_passed"] is None:
                continue
            completed.append({**row, "timeframe": timeframe})
            checks = row["checks"]
            distance = (
                passing_distance(checks) if row["validator_passed"] is False else None
            )
            candidate = {
                "id": row["id"],
                "search_id": search["id"],
                "pair": pair,
                "timeframe": timeframe,
                "checks": checks,
            }
            if distance is not None:
                closest.append({**candidate, "distance": distance})
            sharpe = next(
                (
                    check["value"]
                    for check in checks
                    if check["name"] == AGGREGATE and check["metric"] == "sharpe"
                ),
                None,
            )
            if sharpe is not None:
                best.append({**candidate, "aggregate_oos_sharpe": sharpe})
    return {
        "from": snapshot["from"],
        "as_of": snapshot["as_of"],
        "search_count": len(snapshot["searches"]),
        "funnel": dict(totals),
        "by_pair": [{"pair": pair, **values} for pair, values in sorted(pairs.items())],
        "by_timeframe": [
            {"timeframe": tf, **values} for tf, values in sorted(timeframes.items())
        ],
        "by_pair_timeframe": [
            {
                "pair": pair,
                "timeframe": tf,
                **values,
                "trial_growth": trial_growth(runs[pair, tf]),
            }
            for (pair, tf), values in sorted(grouped.items())
        ],
        "validation": validation_breakdown(completed),
        "proposal_overlap": proposal_overlap(completed),
        "candidate_shapes": candidate_shapes(completed),
        "exit_observations": exit_observations(completed),
        "closest": sorted(closest, key=lambda row: (row["distance"], row["id"]))[:10],
        "best_aggregate_sharpe": sorted(
            best, key=lambda row: (-row["aggregate_oos_sharpe"], row["id"])
        )[:1],
        "modeled_dsr_bars": modeled_bars() + modeled_bars(PROPOSED_DSR_THRESHOLD),
    }


def table(headers, rows):
    def line(cells):
        return (
            "| "
            + " | ".join("—" if cell is None else str(cell) for cell in cells)
            + " |"
        )

    return "\n".join(
        [line(headers), line(["---"] * len(headers)), *(line(row) for row in rows)]
    )


def exit_observations_markdown(observations):
    parts = [
        "## Q3: Observed exit settings and validation outcomes",
        "Completed validations only. Differences are descriptive, not paired or causal. "
        "Metrics use aggregate OOS values where recorded; mean passing folds uses only "
        "candidates with five measured folds. "
        f"Candidates without an exit spec: {observations['without_exit_spec']}.",
    ]
    for key, title in (
        ("by_min_hold_bars", "Minimum hold (bars)"),
        ("by_stop_loss_pips", "Stop loss (pips)"),
    ):
        parts.append(
            table(
                (
                    title,
                    "Count",
                    "Median OOS Sharpe",
                    "P90 OOS Sharpe",
                    "Median CAGR",
                    "Median hit rate",
                    "Median trades",
                    "Mean passing folds / 5",
                    "Without five measured folds",
                ),
                (
                    (
                        row["group"],
                        row["count"],
                        *(
                            f"{row[field]:.4f}" if row[field] is not None else None
                            for field in (
                                "median_sharpe",
                                "p90_sharpe",
                                "median_cagr",
                                "median_hit_rate",
                                "median_n_trades",
                                "mean_passing_folds",
                            )
                        ),
                        row["without_five_measured_folds"],
                    )
                    for row in observations[key]
                ),
            )
        )
    return parts


def markdown(report):
    funnel_columns = (
        ("searches", "Searches"),
        ("generated", "Generated"),
        ("discarded_before_backtest", "Not backtested"),
        ("backtested", "Backtested"),
        ("backtest_rejected", "Compiler rejected"),
        ("not_sent_to_validation", "Not sent"),
        ("validation_dispatch_unknown", "Dispatch unknown"),
        ("sent_to_validation", "Sent"),
        ("validation_completed", "Validation completed"),
        ("validated", "Validated"),
    )
    sections = [
        "# Post-reset search analysis",
        f"**Searches:** {report['search_count']} completed, created from {report['from']}; "
        f"search-list as of **{report['as_of']}**. Candidate pages were read after the list.",
        "## Funnel",
        "Not backtested is generated minus backtested (includes pre-backtest discards). "
        "Not sent excludes compiler rejections and unknown dispatches.",
    ]
    for title, groups, dimensions in (
        (None, [report["funnel"]], ()),
        ("Pair", report["by_pair"], ("pair",)),
        ("Timeframe", report["by_timeframe"], ("timeframe",)),
        ("Pair and timeframe", report["by_pair_timeframe"], ("pair", "timeframe")),
    ):
        if title:
            sections.append(f"### {title}")
        sections.append(
            table(
                [*map(str.title, dimensions), *(label for _, label in funnel_columns)],
                (
                    [
                        *(row[key] for key in dimensions),
                        *(row.get(key, 0) for key, _ in funnel_columns),
                    ]
                    for row in groups
                ),
            )
        )

    checks = report["validation"]
    outcomes = []
    gate_labels = (
        "Sharpe ≥ 1",
        "Drawdown ≤ 10%",
        "Win rate ≥ 48%",
        "Trades ≥ 300",
        "Annualized return ≥ 15%",
    )
    outcomes.append(("Aggregate Gate B", checks[AGGREGATE]["overall"]))
    outcomes.extend(
        (label, checks[AGGREGATE]["metrics"][metric])
        for metric, label in zip(GATE_METRICS, gate_labels, strict=True)
    )
    floor = checks[FLOOR]
    outcomes.append(("All five fold floors", floor["overall"]))
    for metric, label in zip(
        FOLD_METRICS, ("Annualized return > 0", "Drawdown ≤ 10%"), strict=True
    ):
        outcomes.append(
            (f"{label} in every fold (candidates)", floor["candidate_metrics"][metric])
        )
        outcomes.append((f"{label} (individual folds)", floor["fold_metrics"][metric]))
    outcomes.append(("Deflated Sharpe probability ≥ 95%", checks[DSR]["overall"]))
    probabilities = checks[DSR]["probabilities"]
    sections.extend(
        [
            "## Validation checks",
            "Counts use recorded thresholds; labels show their defaults. A failed check can overlap other failures.",
            table(
                ("Check", "Pass", "Fail", "Unavailable"),
                (
                    (label, result["pass"], result["fail"], result["unavailable"])
                    for label, result in outcomes
                ),
            ),
            f"**Passed both aggregate Gate B and all fold floors:** {checks['gate_and_floor_pass']}.",
            f"**Mean failed folds per candidate with five measured folds:** {floor['mean_failed_folds']}. "
            f"Candidates without five measured folds: {floor['without_five_measured_folds']}.",
            table(
                ("Passing folds out of five", "Candidates"),
                floor["out_of_five"].items(),
            ),
            "### Proposal overlap (recorded candidates)",
            table(
                ("Scenario", "Candidates"),
                (
                    (label, report["proposal_overlap"][key])
                    for key, label in (
                        ("four_passing_folds", "Exactly four passing folds"),
                        (
                            "four_passing_folds_and_current_gate_b",
                            "Four passing folds and current Gate B",
                        ),
                        ("proposal_1", "Proposal 1 fold floor"),
                        (
                            "proposal_1_and_current_gate_b",
                            "Proposal 1 and current Gate B",
                        ),
                        ("proposal_1_and_3", "Proposals 1 and 3"),
                        (
                            "proposal_1_and_3_sharpe_ge_2_41",
                            "Proposals 1 and 3, median OOS Sharpe ≥ 2.41",
                        ),
                        (
                            "proposal_1_and_3_sharpe_ge_1",
                            "Proposals 1 and 3, median OOS Sharpe ≥ 1.0",
                        ),
                    )
                ),
            ),
            "Proposal 2 (cap N at 30 and require probability ≥ 85%) is not evaluable "
            "per candidate: evidence does not expose full_oos_sharpe or stored n_trials. "
            "Median OOS Sharpe cutoffs are illustrative comparisons, not DSR passes.",
            table(
                (
                    "DSR observations",
                    "Median probability",
                    "90th percentile",
                    "Max probability",
                ),
                [[probabilities[k] for k in ("count", "median", "p90", "max")]],
            ),
            "## Candidate shapes (completed validations only)",
            f"Zero minimum hold: {report['candidate_shapes']['zero_min_hold']}; "
            f"no exit specification: {report['candidate_shapes']['without_exit_spec']}. "
            "These are selected candidates, not every proposal or a causal test of the prompts.",
            table(
                ("Metric", "Count", "Min", "P10", "Median", "P90", "Max"),
                (
                    (
                        metric,
                        *(
                            stats[key]
                            for key in ("count", "min", "p10", "median", "p90", "max")
                        ),
                    )
                    for metric, stats in report["candidate_shapes"]["metrics"].items()
                ),
            ),
            *exit_observations_markdown(report["exit_observations"]),
            "## Deflated Sharpe trial-count growth",
            "Reconstructed using completed verdicts ordered by search completion, an estimated evaluation window "
            "covering the final 30% of each effective search window (already excludes the sealed holdout), "
            "and ≥50% overlap of the shorter window. This is not the stored trial ledger: concurrent "
            "registration, omitted runs, or nondefault splits could change the counts.",
            table(
                (
                    "Pair",
                    "Timeframe",
                    "Searches",
                    "Prior overlapping searches per batch",
                    "Reconstructed N per batch",
                ),
                (
                    (
                        row["pair"],
                        row["timeframe"],
                        row["searches"],
                        " → ".join(
                            str(len(run["prior_overlapping_searches"]))
                            if run["reconstructed_n"] is not None
                            else "—"
                            for run in row["trial_growth"]
                        ),
                        " → ".join(
                            str(run["reconstructed_n"])
                            if run["reconstructed_n"] is not None
                            else "—"
                            for run in row["trial_growth"]
                        ),
                    )
                    for row in report["by_pair_timeframe"]
                ),
            ),
            "The modeled bars use a reference annualized Sharpe of 1 "
            "and Pearson (not excess) kurtosis. These are conditional bars, not measured candidate bars.",
        ]
    )
    bars = defaultdict(lambda: defaultdict(list))
    for row in report["modeled_dsr_bars"]:
        bars[row["probability_threshold"]][row["trials"]].append(
            f"{row['implied_bar']:.3f}"
        )
    for threshold, by_trial in bars.items():
        sections.append(f"### {threshold:.0%} probability threshold")
        sections.append(
            table(
                (
                    "Trials",
                    "252 days",
                    "350 days",
                    "400 days",
                    "350 / skew −2",
                    "350 / skew +2",
                    "350 / kurtosis 9",
                ),
                ((trials, *values) for trials, values in by_trial.items()),
            )
        )
    if report["best_aggregate_sharpe"]:
        top = report["best_aggregate_sharpe"][0]
        sections.append(
            f"**Best observed aggregate evaluation Sharpe: {top['aggregate_oos_sharpe']}** "
            f"(`{top['id']}`). This is a median across folds, not the full-window Sharpe "
            "that Deflated Sharpe uses; the latter is not exposed by the candidate endpoint."
        )

    for title, candidates in (
        (
            "Closest rejected candidates (evidence distance, completed searches only)",
            report["closest"],
        ),
        ("Best aggregate evaluation Sharpe", report["best_aggregate_sharpe"]),
    ):
        sections.append(f"## {title}")
        for row in candidates:
            score = (
                row["distance"] if "distance" in row else row["aggregate_oos_sharpe"]
            )
            sections.append(
                f"### `{row['id']}` — {row['pair']} {row['timeframe']}; score {score}"
            )
            sections.append(
                table(
                    (
                        "Check",
                        "Metric",
                        "Fold",
                        "Parameter",
                        "Direction",
                        "Unit",
                        "Op",
                        "Threshold",
                        "Value",
                        "Margin",
                        "Pass",
                        "Check status",
                    ),
                    (
                        (
                            check["name"],
                            check["metric"],
                            check["fold_index"]
                            if check["fold_index"] is not None
                            else check["fold_number"],
                            check["parameter_index"],
                            check["direction"],
                            check["unit"],
                            check["comparison"],
                            check["threshold"],
                            check["value"],
                            check["margin"],
                            check["passed"],
                            check["check_status"],
                        )
                        for check in row["checks"]
                    ),
                )
            )
    return "\n\n".join(sections)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--from",
        "--from-at",
        dest="from_at",
        help=f"Search creation lower bound (default: {RESET}); must match the recorded bound when replaying",
    )
    parser.add_argument(
        "--input-json", type=Path, help="Read a previously saved evidence snapshot"
    )
    parser.add_argument(
        "--save-json",
        type=Path,
        help="Save the source evidence snapshot for offline reuse",
    )
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args(argv)
    try:
        if args.input_json:
            with args.input_json.open() as source:
                snapshot = json.load(source)
            if args.from_at and datetime.fromisoformat(
                args.from_at
            ) != datetime.fromisoformat(snapshot["from"]):
                raise ValueError(
                    "--from must match the saved snapshot's search lower bound"
                )
        else:
            snapshot = collect(from_at=args.from_at or RESET)
        report = analyze(snapshot)
        if args.save_json:
            with args.save_json.open("w") as output:
                json.dump(snapshot, output, allow_nan=False)
                output.write("\n")
        print(
            json.dumps(report, indent=2, allow_nan=False)
            if args.format == "json"
            else markdown(report)
        )
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(f"analysis failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
