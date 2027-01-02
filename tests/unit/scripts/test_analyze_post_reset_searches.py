import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = (
    Path(__file__).resolve().parents[3]
    / "scripts/research/analyze_post_reset_searches.py"
)
_spec = importlib.util.spec_from_file_location("analyze_post_reset_searches", _SCRIPT)
assert _spec is not None and _spec.loader is not None
analysis = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(analysis)


def check(name, metric, value, threshold, comparison=">=", fold=None, *, status=None):
    if comparison == "<=":
        margin = threshold - value
    else:
        margin = value - threshold
    passed = margin > 0 if comparison == ">" else margin >= 0
    return {
        "name": name,
        "metric": metric,
        "value": value,
        "threshold": threshold,
        "comparison": comparison,
        "margin": margin,
        "passed": passed,
        "check_status": status or ("passed" if passed else "failed"),
        "fold_index": fold,
        "fold_number": None,
        "parameter_index": None,
        "direction": None,
        "unit": "ratio",
    }


def candidate(id_, *, sent=True, verdict=False, min_hold=0):
    return {
        "id": id_,
        "sent_to_validation": sent,
        "validator_passed": verdict,
        "backtest": {"compiler_rejected": False},
        "strategy": {
            "exit": {
                "stop_pips": 25,
                "target_pips": 75,
                "min_hold_bars": min_hold,
                "max_hold_bars": 100,
            },
        },
        "checks": [
            check(analysis.AGGREGATE, "sharpe", 1.5, 1),
            check(analysis.AGGREGATE, "max_drawdown", 0.10, 0.10, "<="),
            check(analysis.AGGREGATE, "hit_rate", 0.48, 0.48),
            check(analysis.AGGREGATE, "n_trades", 300, 300),
            check(analysis.AGGREGATE, "cagr", 0.15, 0.15),
            *(
                comparison
                for fold in range(3, 8)
                for comparison in (
                    check(
                        analysis.FLOOR, "cagr", 0 if fold == 3 else 0.1, 0, ">", fold
                    ),
                    check(
                        analysis.FLOOR,
                        "max_drawdown",
                        0.1,
                        0.1,
                        "<=",
                        fold,
                        status="failed" if fold == 3 else "passed",
                    ),
                )
            ),
            check(analysis.DSR, "probability", 0.02, 0.95),
        ],
    }


def search(id_, month, *, backtested=1):
    return {
        "id": id_,
        "pair": "AUD_USD",
        "timeframe": "M30",
        "status": "completed",
        "data_window_start": "2021-12-20T00:00:00Z",
        "data_window_end": "2026-06-20T00:00:00Z",
        "data_window_source": "effective",
        "completed_at": f"2026-{month:02d}-20T00:00:00Z",
        "counts": {
            "candidates_generated": backtested + 1,
            "candidates_backtested": backtested,
            "candidates_sent_to_validation": 1,
            "validation_completed": 1,
            "candidates_validated": 0,
        },
    }


def test_paginated_snapshot_replays_offline(tmp_path, capsys, monkeypatch):
    searches = [search("first", 11, backtested=2), search("second", 12)]
    pages = dict(
        searches=[searches],
        first=[[candidate("a")], [candidate("skipped", sent=False, verdict=None)]],
        second=[[candidate("b", min_hold=12)]],
    )

    def fetch(command, *args):
        key = command if command == "searches" else args[0]
        paginated = "--cursor" in args
        assert (args[-4:-2] if paginated else args[-2:]) == ("--limit", "200")
        if command == "searches":
            assert args[:4] == ("--from", analysis.RESET, "--status", "completed")
        offset = int(args[-1]) if paginated else 0
        return {
            "as_of": "2026-12-27T13:00:00Z",
            "items": pages[key][offset],
            "next_cursor": str(offset + 1) if offset + 1 < len(pages[key]) else None,
        }

    original_collect = analysis.collect
    monkeypatch.setattr(analysis, "collect", lambda **kw: original_collect(fetch, **kw))
    snapshot_file = tmp_path / "snapshot.json"
    assert analysis.main(["--save-json", str(snapshot_file), "--format", "json"]) == 0
    live_output = capsys.readouterr().out
    report = json.loads(live_output)
    assert report["search_count"] == 2
    assert report["funnel"] == {
        "searches": 2,
        "generated": 5,
        "discarded_before_backtest": 2,
        "backtested": 3,
        "backtest_rejected": 0,
        "not_sent_to_validation": 1,
        "validation_dispatch_unknown": 0,
        "sent_to_validation": 2,
        "validation_completed": 2,
        "validated": 0,
    }
    validation = report["validation"]
    assert validation[analysis.AGGREGATE]["overall"]["pass"] == 2
    assert validation[analysis.FLOOR]["out_of_five"]["4"] == 2
    assert validation[analysis.FLOOR]["fold_metrics"]["max_drawdown"]["pass"] == 10
    assert validation[analysis.FLOOR]["candidate_metrics"]["cagr"]["fail"] == 2
    assert validation[analysis.FLOOR]["mean_failed_folds"] == 1
    assert validation[analysis.DSR]["probabilities"]["p90"] == 0.02
    assert validation["gate_and_floor_pass"] == 0
    assert report["candidate_shapes"]["metrics"]["tp_sl_ratio"]["median"] == 3
    assert report["candidate_shapes"]["zero_min_hold"] == 1
    assert report["closest"][0]["distance"] == pytest.approx(0.93 / 0.95)
    assert report["best_aggregate_sharpe"][0]["checks"] == candidate("a")["checks"]
    assert [
        row["reconstructed_n"] for row in report["by_pair_timeframe"][0]["trial_growth"]
    ] == [1, 2]

    monkeypatch.setattr(
        analysis, "collect", lambda: pytest.fail("offline replay used network")
    )
    assert analysis.main(["--input-json", str(snapshot_file), "--format", "json"]) == 0
    assert capsys.readouterr().out == live_output
    assert (
        analysis.main(["--from", analysis.RESET, "--input-json", str(snapshot_file)])
        == 0
    )
    markdown = capsys.readouterr().out
    assert "| Trials | 252 days | 350 days |" in markdown
    assert "### 85% probability threshold" in markdown
    assert "### 95% probability threshold" in markdown
    assert "Proposals 1 and 3" in markdown
    assert (
        analysis.main(
            ["--from-at", "2026-12-20T00:00:00Z", "--input-json", str(snapshot_file)]
        )
        == 1
    )
    assert "must match" in capsys.readouterr().err


def test_collect_forwards_custom_from_date():
    start = "2026-12-20T00:00:00Z"

    def fetch(*args):
        assert args == (
            "searches",
            "--from",
            start,
            "--status",
            "completed",
            "--limit",
            "200",
        )
        return {"items": [], "as_of": "now", "next_cursor": None}

    assert analysis.collect(fetch, from_at=start)["from"] == start


def test_proposal_overlap_counts_at_thresholds():
    def row(
        timeframe,
        *,
        worst=-0.02,
        worst_drawdown=0.10,
        cagr=0.05,
        trades=150,
        sharpe=2.41,
    ):
        item = candidate("test")
        item["timeframe"] = timeframe
        item["checks"][0] = check(analysis.AGGREGATE, "sharpe", sharpe, 1)
        item["checks"][3] = check(analysis.AGGREGATE, "n_trades", trades, 300)
        item["checks"][4] = check(analysis.AGGREGATE, "cagr", cagr, 0.15)
        item["checks"][5] = check(analysis.FLOOR, "cagr", worst, 0, ">", 3)
        item["checks"][6] = check(
            analysis.FLOOR, "max_drawdown", worst_drawdown, 0.10, "<=", 3
        )
        return item

    assert analysis.proposal_overlap(
        [
            row("H1"),
            row("M30"),
            row("W"),
            row("M30", cagr=0.15, trades=300, sharpe=1.0),
            row("H1", worst=-0.021, cagr=0.15, trades=300),
            row("H1", worst_drawdown=0.101),
            {"checks": []},
        ]
    ) == {
        "four_passing_folds": 6,
        "four_passing_folds_and_current_gate_b": 2,
        "proposal_1": 4,
        "proposal_1_and_current_gate_b": 1,
        "proposal_1_and_3": 2,
        "proposal_1_and_3_sharpe_ge_2_41": 1,
        "proposal_1_and_3_sharpe_ge_1": 2,
    }


def test_empty_and_unmeasured_checks_are_not_failures():
    report = analysis.analyze(
        {"from": analysis.RESET, "as_of": "now", "searches": [], "candidates": {}}
    )
    assert report["search_count"] == 0
    assert report["closest"] == []
    assert report["validation"][analysis.DSR]["probabilities"]["median"] is None
    unknown = analysis.validation_breakdown([{"checks": []}])
    assert unknown[analysis.AGGREGATE]["overall"] == {
        "pass": 0,
        "fail": 0,
        "unavailable": 1,
    }
    assert unknown[analysis.FLOOR]["without_five_measured_folds"] == 1
    assert unknown[analysis.FLOOR]["mean_failed_folds"] is None
    assert unknown[analysis.DSR]["overall"]["unavailable"] == 1


def test_count_mismatch_and_repeated_cursor_are_rejected():
    with pytest.raises(ValueError, match="disagree with search counts"):
        analysis.search_funnel(search("incomplete", 12), [])
    with pytest.raises(ValueError, match="repeated a pagination cursor"):
        analysis.paged(
            lambda *args: {"as_of": "now", "items": [], "next_cursor": "same"},
            "searches",
        )


def test_exit_observations_group_boundaries_and_missing_checks():
    rows = [candidate(str(i), min_hold=i % 2) for i in range(5)]
    for i, (row, stop) in enumerate(zip(rows, (50, 51, 200, 201, 400), strict=True)):
        row["strategy"]["exit"]["stop_pips"] = stop
        row["checks"][0]["value"] = i
    rows[4]["checks"] = []
    result = analysis.exit_observations([*rows, {"strategy": None}])
    zero, positive = result["by_min_hold_bars"]
    assert (zero["count"], positive["count"]) == (3, 2)
    assert zero["median_sharpe"] == 1
    assert zero["p90_sharpe"] == pytest.approx(1.8)
    assert positive["median_cagr"] == 0.15
    assert positive["median_hit_rate"] == 0.48
    assert positive["median_n_trades"] == 300
    assert zero["mean_passing_folds"] == 4
    assert zero["without_five_measured_folds"] == 1
    assert [row["count"] for row in result["by_stop_loss_pips"]] == [1, 2, 2]
    assert result["without_exit_spec"] == 1
    assert (
        analysis.exit_observations([])["by_min_hold_bars"][0]["median_sharpe"] is None
    )
    assert "Mean passing folds / 5" in analysis.exit_observations_markdown(result)[2]


def test_evidence_is_paced_and_backs_off_once(monkeypatch):
    now, requests = [0.0], []

    def fetch(command):
        requests.append((command, now[0]))
        if command != "first" or len(requests) == 1:
            raise ValueError("afx evidence: error: HTTP 429")
        return {"items": []}

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(analysis, "evidence", fetch)
    monkeypatch.setattr(analysis, "monotonic", lambda: now[0])
    monkeypatch.setattr(analysis, "sleep", sleep)
    read = analysis.rate_limited_evidence()
    assert read("first") == {"items": []}
    with pytest.raises(ValueError, match="HTTP 429"):
        read("second")
    assert requests == [("first", 0), ("first", 60), ("second", 61.25)]


def test_trial_growth_requires_overlapping_effective_windows():
    early, late, missing = (
        search("early", 10),
        search("late", 11),
        search("missing", 12),
    )
    late["data_window_start"] = "2026-07-01T00:00:00Z"
    late["data_window_end"] = "2031-07-01T00:00:00Z"
    missing["data_window_source"] = "requested"
    assert [
        row["reconstructed_n"] for row in analysis.trial_growth([late, early, missing])
    ] == [1, 1, None]
    bars = {
        row["trials"]: row["implied_bar"]
        for row in analysis.modeled_bars()
        if (row["daily_observations"], row["skewness"], row["pearson_kurtosis"])
        == (350, 0, 3)
    }
    assert [bars[n] for n in (15, 30, 45)] == pytest.approx(
        [2.904, 3.161, 3.299], abs=0.0005
    )


def test_modeled_dsr_bars_at_85_percent():
    bars = {
        row["trials"]: row["implied_bar"]
        for row in analysis.modeled_bars(threshold=0.85)
        if (row["daily_observations"], row["skewness"], row["pearson_kurtosis"])
        == (350, 0, 3)
        and row["probability_threshold"] == 0.85
    }
    assert [f"{bars[n]:.3f}" for n in (1, 15, 30, 45, 75, 150, 300)] == [
        "0.882",
        "2.386",
        "2.643",
        "2.781",
        "2.944",
        "3.150",
        "3.342",
    ]
