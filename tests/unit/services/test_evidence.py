from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from agentfx.api.models import (
    AgentDecision,
    Candle,
    DecisionLog,
    EvidenceCall,
    EvolutionRun,
    Generation,
    Order,
    PaperEquitySnapshot,
    Run,
    RunEnvironment,
    RunStatus,
    StrategyGenome,
    Trade,
    ValidationFold,
)
from agentfx.api.models.evolution import GenomeOrigin
from agentfx.api.services.evidence import (
    EvidenceQueries,
    InvalidEvidenceQuery,
    _read_session,
)
from agentfx.core.dsl.seeds import MA_CROSSOVER_SEED

NOW = datetime(2026, 12, 4, 1, 30, tzinfo=UTC)


def _run(run_id="r1", environment=RunEnvironment.PAPER, **exit_rules):
    spec = MA_CROSSOVER_SEED.model_dump()
    spec["exit"].update(exit_rules)
    spec["secret"] = "RAW_STRATEGY_SECRET"
    return Run(
        id=run_id,
        pair="AUD_USD",
        environment=environment,
        status=RunStatus.RUNNING,
        created_at=NOW,
        parameters={
            "dsl_json": spec,
            "granularity": "M30",
            "secret": "PARAMETERS_SECRET",
        },
    )


def _trade(trade_id, run_id, **overrides):
    return Trade(
        **(
            dict(
                id=trade_id,
                run_id=run_id,
                entry_timestamp=NOW,
                exit_timestamp=NOW + timedelta(hours=5),
                side="buy",
                quantity=100,
                entry_price=0.66174,
                exit_price=0.65754,
                exit_reason="stop",
                broker_trade_id="123",
            )
            | overrides
        )
    )


def _runner_log(log_id, run_id, action="USER_ORDER_PLACED", **outputs):
    return DecisionLog(
        id=log_id,
        agent_type="PAPER_RUNNER",
        action=action,
        created_at=NOW + timedelta(hours=5, seconds=1),
        outputs_json={"paper_run_id": run_id, "secret": "RUNNER_SECRET", **outputs},
    )


@pytest.mark.parametrize(
    ("imported", "overridden"), [(False, False), (True, False), (False, True)]
)
def test_run_details_show_recorded_checks_separately_from_fold_flags(
    evidence_db, imported, overridden
):
    run = _run()
    run.strategy_genome_id = "genome"
    cutoff = datetime(2026, 12, 6, tzinfo=UTC)
    evidence_db.add_all(
        [
            run,
            EvolutionRun(
                id="evolution",
                instrument="AUD_USD",
                granularity="M30",
                config_json={},
                stop_conditions_json={},
                imported_from_run_id="source" if imported else None,
            ),
            Generation(id="generation", run_id="evolution", index=0),
            StrategyGenome(
                id="genome",
                generation_id="generation",
                origin=GenomeOrigin.SEED,
                dsl_json={},
                validator_passed=overridden,
                validation_failures=["A fold lost money"],
                validation_walk_forward={
                    "validated_at": (cutoff + timedelta(minutes=1)).isoformat(),
                    "checks": [
                        {"name": "aggregate_oos_gate_b", "passed": True},
                        {
                            "name": "oos_fold_floor",
                            "fold_index": 3,
                            "passed": False,
                            "failures": ["A fold lost money"],
                            "thresholds": {"cagr_strictly_above": 0},
                        },
                    ],
                },
                validation_dsr={"passed": True, "reason": "DSR met the requirement"},
            ),
            ValidationFold(
                id="fold",
                genome_id="genome",
                fold_index=3,
                fold_start=NOW,
                fold_end=cutoff,
                is_oos=True,
                passed_gate_b=False,
                cagr=-0.05,
                created_at=cutoff,
            ),
        ]
    )
    if overridden:
        for index, (previous, effective, reason) in enumerate(
            [(False, True, "Initial approval"), (True, True, "Approval reaffirmed")]
        ):
            evidence_db.add(
                DecisionLog(
                    id=f"override-{index}",
                    run_id="evolution",
                    generation_id="generation",
                    agent_type="USER",
                    action="USER_VALIDATOR_OVERRIDE",
                    created_at=cutoff + timedelta(minutes=2 + index),
                    outputs_json={
                        "genome_id": "genome",
                        "previous_value": previous,
                        "new_value": effective,
                        "reason": reason,
                    },
                )
            )
    evidence_db.commit()

    [detail] = EvidenceQueries(evidence_db.get_bind(), agent="qa").run(run.id).items
    assert detail.validation.validated_at == cutoff + timedelta(minutes=1)
    assert detail.validation.passed is False
    assert detail.strategy.validator_passed is overridden
    if overridden:
        assert detail.validation.override.passed is True
        assert detail.validation.override.reason == "Approval reaffirmed"
    assert detail.validation.failures == ([] if imported else ["A fold lost money"])
    aggregate, floor, dsr, robustness, holdout = detail.validation.checks
    assert (aggregate.name, aggregate.status) == ("aggregate_oos_gate_b", "passed")
    assert (floor.name, floor.status, floor.fold_index) == (
        "oos_fold_floor",
        "failed",
        3,
    )
    assert floor.failures == ["A fold lost money"]
    assert floor.thresholds == {"cagr_strictly_above": 0}
    assert (dsr.status, dsr.reason) == ("passed", "DSR met the requirement")
    assert robustness.status == holdout.status == "not_run"
    [fold] = detail.validation_folds
    assert fold.flag_rule == "oos_fold_floor"
    assert fold.cagr == -0.05


@pytest.mark.parametrize("bars_held", [8, 9, 10])
def test_trade_attribution_uses_deployed_strategy_completed_bars_and_scoped_logs(
    evidence_db,
    bars_held,
):
    db = evidence_db
    run = _run(stop_pips=9, min_hold_bars=10, max_hold_bars=20, eval_mode="wick")
    exit_at = NOW + timedelta(hours=5, seconds=10)
    db.add_all(
        [
            run,
            _run("other"),
            _run("live", RunEnvironment.LIVE),
            _trade("tr_stop", run.id, exit_timestamp=exit_at),
            _trade(
                "tr_target",
                run.id,
                exit_reason="target",
                broker_trade_id="124",
                entry_timestamp=exit_at + timedelta(minutes=30),
                exit_timestamp=exit_at + timedelta(hours=1),
            ),
            _trade("tr_live", "live"),
            _runner_log(
                "correct",
                run.id,
                broker_trade_id="123",
                broker_failsafe_sl_pips=110,
                catastrophic_sl_pips=110,
            ),
            _runner_log(
                "wrong_run", "other", broker_trade_id="123", broker_failsafe_sl_pips=42
            ),
            _runner_log(
                "wrong_trade", run.id, broker_trade_id="999", broker_failsafe_sl_pips=42
            ),
            _runner_log(
                "hold_end",
                run.id,
                "USER_POSITION_CLOSED",
                closed_trade_count=1,
                close_reason="min_hold ended with price 0.65754 already past stop level 0.66084",
            ),
        ]
    )
    for index in range(bars_held + 2):
        offset = index if index <= 5 else index - 1
        candle_time = NOW + timedelta(minutes=30 * offset)
        if index == 6:
            candle_time -= timedelta(minutes=15)
        db.add(
            Candle(
                instrument="AUD_USD",
                timeframe="M30",
                timestamp=candle_time,
                open=0.66,
                close=0.66,
                high=0.66,
                low=0.66,
                complete=index != 6,
            )
        )
    db.commit()
    evidence = EvidenceQueries(db.get_bind(), agent="qa")
    answer = evidence.trades(run.id, exit_reason="stop", date_from=NOW, date_to=exit_at)
    [item] = answer.items
    assert evidence.trade(item.trade_id).items == [item]
    assert (
        item.configured_stop_pips,
        item.min_hold_bars,
        item.stop_mode,
        item.bars_held,
    ) == (9, 10, "wick", bars_held)
    assert (item.broker_stop_kind, item.broker_stop_pips, item.exit_distance_pips) == (
        "catastrophic",
        110,
        42,
    )
    assert item.stop_applied == "strategy_at_hold_end"
    assert item.follows_configuration is True
    assert (
        item.evidence_ids == answer.evidence_ids == ["tr_stop", "correct", "hold_end"]
    )
    assert not evidence.trade("tr_live").items
    assert not evidence.run("live").items
    [detail] = evidence.run(run.id).items
    assert detail.strategy.stop_pips == 9
    assert detail.strategy.risk_pct == MA_CROSSOVER_SEED.size.risk_pct
    assert detail.trade_count == detail.closed_trades_count == 2
    assert "SECRET" not in detail.model_dump_json()


@pytest.mark.parametrize(
    ("seconds_from_exit", "immediate", "order_id", "expected"),
    [
        (-3, False, "202", "strategy"),
        (1, True, "202", "strategy"),
        (1, False, "202", "catastrophic"),
        (-3, False, None, "catastrophic"),
    ],
)
def test_successful_wick_replacement_prevents_crediting_the_canceled_entry_stop(
    evidence_db,
    seconds_from_exit,
    immediate,
    order_id,
    expected,
):
    db = evidence_db
    run = _run(stop_pips=9, min_hold_bars=10, max_hold_bars=20, eval_mode="wick")
    replacement = _runner_log(
        "replacement",
        run.id,
        "USER_EXIT_ORDERS_PLACED",
        broker_trade_id="123",
        stop_loss_order_id=order_id,
        stop_loss_price=0.66084,
        filled_immediately=immediate,
    )
    replacement.created_at = NOW + timedelta(hours=5, seconds=seconds_from_exit)
    db.add_all(
        [
            run,
            _trade("tr_stop", run.id),
            _runner_log(
                "entry", run.id, broker_trade_id="123", catastrophic_sl_pips=42
            ),
            replacement,
        ]
    )
    db.commit()
    [item] = EvidenceQueries(db.get_bind(), agent="qa").trade("tr_stop").items
    assert item.stop_applied == expected
    assert item.broker_stop_pips == 42
    assert ("replacement" in item.evidence_ids) == (expected == "strategy")


def test_allowed_orders_equity_and_decisions_are_shaped_and_paper_scoped(evidence_db):
    db = evidence_db
    db.add_all(
        [
            _run(),
            Order(
                id="o1",
                run_id="r1",
                order_type="market",
                side="sell",
                quantity=4,
                status="filled",
                filled_at=NOW,
                average_fill_price=0.66,
                metadata_={"token": "ORDER_SECRET"},
            ),
            PaperEquitySnapshot(
                id="e1", run_id="r1", timestamp=NOW, balance=10, unrealized_pnl=-1
            ),
            _runner_log(
                "runner",
                "r1",
                signed_units=-4,
                fill_price=0.66,
                broker_failsafe_sl_pips=30,
            ),
            _runner_log("elsewhere", "other"),
            AgentDecision(
                id="agent",
                agent_role="QA",
                action="divergence_report",
                decision_key="run",
                inputs_json={"run_id": "r1", "token": "AGENT_SECRET"},
                outputs_json={
                    "report": {
                        "classifications": [
                            {"category": "cost_model", "description": "AGENT_SECRET"}
                        ]
                    },
                    "findings": [
                        {"identifier": "AFX-123"},
                        {"identifier": "AGENT_SECRET"},
                    ],
                },
            ),
        ]
    )
    db.commit()
    evidence = EvidenceQueries(db.get_bind(), agent="qa")
    order, equity, runner, agent = (
        evidence.orders("r1"),
        evidence.equity("r1", date_to=NOW),
        evidence.decisions("r1", source="runner"),
        evidence.decisions("r1", source="agents"),
    )
    assert order.items[0].fill_price == 0.66
    assert order.items[0].fill_time == NOW
    assert order.items[0].size == 4
    assert equity.items[0].unrealized_pnl == -1
    assert runner.items[0].broker_stop_kind == "failsafe"
    assert agent.items[0].classifications == ["cost_model"]
    assert agent.items[0].finding_ids == ["AFX-123"]
    assert [answer.evidence_ids for answer in (order, equity, runner, agent)] == [
        ["o1"],
        ["e1"],
        ["runner"],
        ["agent"],
    ]
    assert all(
        "SECRET" not in answer.model_dump_json()
        for answer in (order, equity, runner, agent)
    )
    assert evidence.whoami().items[0].agent == "qa"
    assert evidence.whoami().environment == "staging"


@pytest.mark.parametrize(
    ("reason", "expected", "hold_close"),
    [
        ("walk-driven exit at bar 2026-12-04T06:30:00+00:00: stop", "stop", False),
        ("walk-driven exit at bar 2026-12-04T06:30:00+00:00: target", "target", False),
        (
            "walk-driven exit at bar 2026-12-04T06:30:00+00:00: max_hold",
            "max_hold",
            False,
        ),
        (
            "walk-driven opposite_flip at bar 2026-12-04T06:30:00+00:00",
            "opposite_flip",
            False,
        ),
        (
            "min_hold ended with price 0.66700 already past target level 0.66600",
            "target",
            True,
        ),
        ("walk-driven exit at bar RUNNER_SECRET: stop", None, False),
    ],
)
def test_runner_decisions_normalize_known_close_reasons(
    evidence_db, reason, expected, hold_close
):
    db = evidence_db
    run = _run()
    db.add_all(
        [
            run,
            _runner_log("close", run.id, "USER_POSITION_CLOSED", close_reason=reason),
        ]
    )
    db.commit()
    [item] = (
        EvidenceQueries(db.get_bind(), agent="qa")
        .decisions(run.id, source="runner")
        .items
    )
    assert item.exit_reason == expected
    assert item.hold_end_market_close is hold_close
    assert "RUNNER_SECRET" not in item.model_dump_json()


def test_keyset_cursor_limits_windows_and_call_results(evidence_db):
    db = evidence_db
    db.add_all(_run(f"r{i:03}") for i in range(205))
    db.add(_run("not_paper", RunEnvironment.LIVE))
    db.commit()
    evidence = EvidenceQueries(db.get_bind(), agent="qa")
    first = evidence.runs(status=RunStatus.RUNNING, pair="audusd")
    assert len(first.items) == 50
    second = evidence.runs(
        status=RunStatus.RUNNING, pair="audusd", limit=200, cursor=first.next_cursor
    )
    assert len(second.items) == 155
    assert second.next_cursor is None
    assert len(set(first.evidence_ids + second.evidence_ids)) == 205
    with pytest.raises(InvalidEvidenceQuery, match="Invalid evidence cursor"):
        evidence.runs(cursor=first.next_cursor)
    with pytest.raises(InvalidEvidenceQuery, match="Limit"):
        evidence.runs(limit=201)
    with pytest.raises(InvalidEvidenceQuery, match="90 days"):
        evidence.equity("r001", date_from=NOW, date_to=NOW + timedelta(days=91))
    assert not evidence.run("absent").items
    calls = db.query(EvidenceCall).order_by(EvidenceCall.id).all()
    assert [call.result for call in calls] == [
        "ok",
        "ok",
        "refused",
        "refused",
        "refused",
        "not_found",
    ]
    assert calls[0].evidence_ids == first.evidence_ids[:10]
    assert calls[-1].run_id == "absent"


def test_read_session_is_read_only_and_audit_can_write(evidence_db):
    engine = evidence_db.get_bind()
    with _read_session(engine) as read:
        with pytest.raises(OperationalError, match="readonly"):
            read.execute(text("DELETE FROM evidence_calls"))
    EvidenceQueries(engine, agent="qa").whoami()
    assert evidence_db.query(EvidenceCall).count() == 1


def test_postgresql_read_session_sets_transaction_mode_and_timeout_first():
    engine = MagicMock()
    engine.dialect.name = "postgresql"
    with patch("agentfx.api.services.evidence.Session") as session:
        with _read_session(engine) as read:
            assert [str(call.args[0]) for call in read.execute.call_args_list] == [
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
                "SET LOCAL statement_timeout = '3s'",
            ]
        session.assert_called_once_with(engine)
