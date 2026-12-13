"""The one daily QA email and the immediate email (AFX-235)."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from agentfx.agents.fleet import llm, qa_digest
from agentfx.agents.fleet import quant_analyst as qa
from agentfx.api.models import AgentDecision, Run, RunEnvironment, RunStatus, Trade
from agentfx.api.models.platform_log_event import PlatformLogEvent
from agentfx.core.dsl.seeds import MA_CROSSOVER_SEED
from agentfx.core.forward_test import ForwardTestContract, evaluate_forward_test
from agentfx.services import agent_orchestrator, platform_warnings

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 9, 0, 30, tzinfo=UTC)
TODAY = NOW.date()
CONTRACT = ForwardTestContract.create(
    backtest_oos_sharpe=1.5, locked_at=NOW - timedelta(days=30)
).to_dict()


def _run(db, run_id, *, pair, granularity, name, days, pnl, balance=10_000.0):
    run = Run(
        id=run_id,
        pair=pair,
        environment=RunEnvironment.PAPER,
        status=RunStatus.RUNNING,
        created_at=NOW - timedelta(days=days),
        approved_at=NOW - timedelta(days=days, hours=1),
        initial_balance=balance,
        snapshot_balance=balance,
        pnl=pnl,
        parameters={
            "name": name,
            "granularity": granularity,
            "forward_test_contract": CONTRACT,
        },
    )
    db.add(run)
    db.commit()
    return run


def _report(db, run_id, work_orders=(), filings=(), facts=(), *, at=NOW):
    db.add(
        AgentDecision(
            id=f"d-{run_id}",
            agent_role="QA",
            action="divergence_report",
            decision_key=qa._report_key_for(run_id, TODAY),
            outputs_json={
                "report": {"work_orders": list(work_orders)},
                "findings": list(filings),
                "finding_facts": list(facts),
            },
            created_at=at,
        )
    )
    db.commit()


def _metrics(trades, pnl, sharpe=1.4, drawdown=0.03):
    return {
        "closed_trades": trades,
        "net_pnl": pnl,
        "sharpe": sharpe,
        "max_drawdown": drawdown,
    }


@pytest.fixture
def outbox(monkeypatch):
    sent = Mock(return_value=True)
    monkeypatch.setattr("agentfx.notifications.email.send_agent_message", sent)
    monkeypatch.setattr(
        "agentfx.notifications.email._infer_portal_base_url",
        lambda: "https://portal.example",
    )
    monkeypatch.setattr(qa_digest, "count_warnings", lambda db, now: 4)
    monkeypatch.setattr(
        qa_digest, "_call_narrative", Mock(side_effect=RuntimeError("offline"))
    )
    return sent


def test_daily_email_still_sends_if_stored_warning_source_fails(
    evidence_db, outbox, monkeypatch
):
    monkeypatch.setattr(qa_digest, "count_warnings", platform_warnings.count_warnings)
    PlatformLogEvent.__table__.drop(evidence_db.get_bind())

    assert qa_digest.deliver_qa_emails(db=evidence_db, now=NOW) == 1
    email = outbox.call_args.kwargs
    assert "warnings in 24h: unknown." in email["body"]
    assert "warnings in 24h: unknown." in email["html_body"]
    assert evidence_db.query(AgentDecision).filter_by(action="daily_digest").one()


def test_daily_email_surfaces_both_funding_events_after_restart(
    evidence_db, outbox, monkeypatch, caplog
):
    monkeypatch.setattr(qa_digest, "count_warnings", platform_warnings.count_warnings)
    monkeypatch.setattr(
        agent_orchestrator, "SessionLocal", lambda: nullcontext(evidence_db)
    )
    monkeypatch.setattr(agent_orchestrator, "is_within_daily_budget", lambda db: False)
    writer = platform_warnings.WarningLogWriter(evidence_db.get_bind())
    writer.start()
    try:
        with caplog.at_level("INFO", logger=agent_orchestrator.__name__):
            agent_orchestrator._pe_scan_tick()
            agent_orchestrator._pe_scan_tick()
        client = Mock()
        exc = ValueError("Your credit balance is too low")
        exc.status_code = 400
        client.messages.stream.side_effect = exc
        failure = llm.structured_call_with_backoff(
            client=client,
            model="sonnet",
            schema=qa.TechnicalHealthReport,
            system="",
            user="",
        )
        assert failure.skipped_reason == "billing_error"
        client.messages.stream.assert_called_once()
    finally:
        writer.stop()

    assert qa_digest.deliver_qa_emails(db=evidence_db, now=datetime.now(UTC)) == 1
    email = outbox.call_args.kwargs
    for body in (email["body"], email["html_body"]):
        assert body.count("daily fleet budget limit was reached") == 1
        assert body.count("account credit or spend limit") == 1
        assert "1 warning in 24h" in body
    assert not any(
        rec.levelname == "WARNING" and rec.name == agent_orchestrator.__name__
        for rec in caplog.records
    )


def test_daily_email_covers_funding_gap_since_last_successful_digest(
    evidence_db, outbox
):
    evidence_db.add_all(
        [
            AgentDecision(
                id=action,
                agent_role="QA",
                action=action,
                decision_key=action,
                created_at=NOW - timedelta(hours=hours),
            )
            for action, hours in [("daily_digest", 28), ("daily_digest_failed", 25)]
        ]
        + [
            PlatformLogEvent(
                created_at=NOW - timedelta(hours=hours), kind=kind, incomplete=False
            )
            for hours, kind in [
                (29, platform_warnings.FundingEvent.DAILY_CAP),
                (27, platform_warnings.FundingEvent.BILLING),
            ]
        ]
    )
    evidence_db.commit()

    assert qa_digest.deliver_qa_emails(db=evidence_db, now=NOW) == 1
    for body in outbox.call_args.kwargs["body"], outbox.call_args.kwargs["html_body"]:
        assert "account credit or spend limit" in body
        assert "daily fleet budget limit" not in body


def test_daily_email_reports_when_its_own_narrative_does_not_fit(
    evidence_db, outbox, monkeypatch, caplog
):
    _run(
        evidence_db, "r1", pair="EURUSD", granularity="H1", name="Paper", days=1, pnl=0
    )
    can_spend = Mock(return_value=False)
    monkeypatch.setattr(agent_orchestrator, "is_within_daily_budget", can_spend)

    with caplog.at_level("INFO", logger=qa_digest.__name__):
        assert qa_digest.deliver_qa_emails(db=evidence_db, now=NOW) == 1

    qa_digest._call_narrative.assert_not_called()
    assert can_spend.call_args.kwargs["reserve_usd"] > 0
    assert any(
        getattr(record, "funding_event", None)
        == platform_warnings.FundingEvent.DAILY_CAP
        for record in caplog.records
    )
    for body in outbox.call_args.kwargs["body"], outbox.call_args.kwargs["html_body"]:
        assert "daily fleet budget limit was reached" in body


def _evaluations(monkeypatch, by_run):
    monkeypatch.setattr(
        qa_digest,
        "_evaluate",
        lambda db, run: evaluate_forward_test(CONTRACT, by_run[run.id]),
    )


_HOLD = {
    "title": "Stop is off during the minimum hold",
    "observation": "Trades closed past the stop at the end of the hold.",
    "category": "execution_timing",
    "target_file": "src/agentfx/services/paper_runner.py",
}
_TRACKED = {
    "filed": True,
    "action": "commented",
    "identifier": "AFX-181",
    "url": "https://linear.app/agentfx/issue/AFX-181",
    "case_identifier": "case-9f1c2d3e4b5a69788796a5b4c3d2e1f0",
}


def test_several_runs_share_one_finding(evidence_db, outbox, monkeypatch):
    _run(
        evidence_db,
        "run-eur",
        pair="EUR_USD",
        granularity="M10",
        name="RSI EMA Crossover",
        days=11,
        pnl=324.4,
    )
    _run(
        evidence_db,
        "run-aud",
        pair="AUD_USD",
        granularity="M30",
        name="RSI Stoch Counter",
        days=20,
        pnl=-360.2,
    )
    _run(
        evidence_db,
        "run-gbp",
        pair="GBP_USD",
        granularity="H1",
        name="Bollinger Fade",
        days=5,
        pnl=-1794.0,
        balance=92_000.0,
    )
    _evaluations(
        monkeypatch,
        {
            "run-eur": _metrics(13, 324.4, sharpe=1.4),
            "run-aud": _metrics(41, -360.2, sharpe=-0.8),
            "run-gbp": _metrics(9, -1794.0, sharpe=0.2),
        },
    )
    _report(
        evidence_db,
        "run-aud",
        [_HOLD],
        [_TRACKED],
        [{"follows_configuration": True, "cited_pnl": -900.0}],
    )
    _report(
        evidence_db,
        "run-gbp",
        [_HOLD],
        [_TRACKED | {"action": "commented"}],
        [{"follows_configuration": True, "cited_pnl": -812.0}],
    )

    assert qa_digest.deliver_qa_emails(db=evidence_db, now=NOW) == 1

    outbox.assert_called_once()
    email = outbox.call_args.kwargs
    body, html = email["body"], email["html_body"]
    assert (
        email["subject"] == "Paper trading, 9 Dec: no action needed. 1 run up, 2 down."
    )
    assert len(email["subject"].split(":", 1)[1].split()) <= 10
    assert body.startswith("ACTION NEEDED: None\n")
    assert "PLATFORM: Healthy. 3 runs trading, no halts, 4 warnings in 24h." in body
    assert (
        "TODAY IN ONE LINE\n3 strategies are trading. Together they are down $1,830."
        in body
    )
    assert (
        "EUR/USD 10-min · RSI EMA Crossover · running 11 days\n"
        "  +$324 (+3.2%) · 13 trades · as expected\n"
        "  Live readiness: NOT YET. Missing: 87 more trades.\n"
        "  https://portal.example/paper/run-eur\n"
    ) in body
    assert (
        "AUD/USD 30-min · RSI Stoch Counter · running 20 days\n"
        "  -$360 (-3.6%) · 41 trades · worse than its backtest\n"
        "  Live readiness: NOT YET. Missing: 59 more trades, a profit, "
        "steadier returns (Sharpe -0.80, needs 1.00), results closer to its backtest.\n"
    ) in body
    # Percent uses each run's own starting balance.
    assert "-$1,794 (-1.9%) · 9 trades · worse than its backtest" in body
    # The shared finding appears once, labelled from the strategy's own data.
    found = body.split("WHAT I FOUND\n")[1].split("\n\n")[0]
    assert found.count("Stop is off during the minimum hold") == 1
    assert "\n2." not in found
    assert "This is how the strategy is configured, not a fault." in found
    assert "The trades involved lost $1,712 across 2 runs." in found
    assert "Tracked: AFX-181." in found
    assert "Filed today: none." in body
    assert "Evidence added: AFX-181 · Stop is off during the minimum hold" in body
    assert body.rstrip().endswith("Each run name links to its page in the portal.")
    assert 'href="https://portal.example/paper/run-aud"' in html
    for removed in (
        "case-9f1c",
        "Known issues",
        "confidence",
        "paper_runner.py",
        "validator_passed",
        "miss rate",
        "Target",
    ):
        assert removed not in body and removed not in html
    # One email a day: a later scan the same day sends nothing new.
    assert (
        qa_digest.deliver_qa_emails(db=evidence_db, now=NOW + timedelta(hours=3)) == 0
    )
    outbox.assert_called_once()


def test_no_findings(evidence_db, outbox, monkeypatch):
    _run(
        evidence_db,
        "run-eur",
        pair="EUR_USD",
        granularity="M10",
        name="RSI EMA Crossover",
        days=0,
        pnl=0.0,
    )
    _evaluations(monkeypatch, {"run-eur": _metrics(0, None, sharpe=None)})

    qa_digest.deliver_qa_emails(db=evidence_db, now=NOW)

    email = outbox.call_args.kwargs
    body = email["body"]
    assert (
        email["subject"]
        == "Paper trading, 9 Dec: no action needed. 0 runs up, 0 down, 1 flat."
    )
    assert "ACTION NEEDED: None" in body
    assert "EUR/USD 10-min · RSI EMA Crossover · started today" in body
    assert "$0 (+0.0%) · 0 trades · too early to judge" in body
    assert "WHAT I FOUND\nNothing new today." in body
    assert "TICKETS\nFiled today: none. Nothing new was found." in body


def test_model_writes_only_summary_and_findings(evidence_db, outbox, monkeypatch):
    _run(
        evidence_db,
        "run-eur",
        pair="EUR_USD",
        granularity="M10",
        name="RSI EMA Crossover",
        days=11,
        pnl=324.0,
    )
    _evaluations(monkeypatch, {"run-eur": _metrics(13, 324.0)})
    _report(
        evidence_db,
        "run-eur",
        [_HOLD],
        [
            {
                "filed": False,
                "action": "skipped:case_unavailable",
                "reason": "QA's memory check failed",
            }
        ],
        [{"follows_configuration": None, "cited_pnl": None}],
    )
    narrative = qa_digest.DigestNarrative(
        summary="One strategy is trading and is up.",
        findings=[
            qa_digest.DigestFindingText(
                headline="Run 3f2a9c1e-77aa-4b8e-9d01-23456789abcd held `min_hold_bars`",
                explanation="It waits before it may close.",
            )
        ],
    )
    monkeypatch.setattr(
        qa_digest,
        "_call_narrative",
        Mock(
            return_value=Mock(
                output=narrative,
                reasoning="",
                model="m",
                input_tokens=1,
                output_tokens=1,
                cache_read_tokens=0,
                usd_cost=0.01,
            )
        ),
    )

    qa_digest.deliver_qa_emails(db=evidence_db, now=NOW)

    facts = qa_digest._call_narrative.call_args.args[0]
    assert facts["runs"][0]["closed_trades"] == 13
    body = outbox.call_args.kwargs["body"]
    assert "TODAY IN ONE LINE\nOne strategy is trading and is up." in body
    assert "1. Run held min hold bars." in body
    assert "3f2a9c1e" not in body
    assert "+$324 (+3.2%) · 13 trades" in body
    assert "Not confirmed as a fault" in body
    # AFX-228: the real reason a work order was not filed.
    assert "Not filed: QA's memory check failed." in body
    assert "Linear error" not in body


def test_halted_run_triggers_immediate_email(evidence_db, outbox, monkeypatch):
    eur = _run(
        evidence_db,
        "run-eur",
        pair="EUR_USD",
        granularity="M10",
        name="RSI EMA Crossover",
        days=11,
        pnl=324.0,
    )
    _run(
        evidence_db,
        "run-aud",
        pair="AUD_USD",
        granularity="M30",
        name="RSI Stoch Counter",
        days=20,
        pnl=-360.0,
    )
    _evaluations(
        monkeypatch,
        {
            "run-eur": _metrics(13, 324.0),
            "run-aud": _metrics(41, -360.0, sharpe=-0.8),
        },
    )
    # QA already reported on the EUR run in the scan that sent the digest.
    _report(evidence_db, "run-eur", at=NOW - timedelta(minutes=1))
    qa_digest.deliver_qa_emails(db=evidence_db, now=NOW)
    digest = (
        evidence_db.query(AgentDecision)
        .filter_by(decision_key=qa_digest.digest_key_for(TODAY))
        .one()
    )
    digest.created_at = NOW
    evidence_db.commit()
    outbox.reset_mock()

    # Later the same day the EUR run halts. QA reports each run once a day,
    # so no new report is written; the halt itself triggers the email.
    eur.status = RunStatus.ERROR
    eur.stop_reason = "process_crashed"
    eur.completed_at = NOW + timedelta(hours=2)
    evidence_db.commit()

    later = NOW + timedelta(hours=2, minutes=30)
    assert qa_digest.deliver_qa_emails(db=evidence_db, now=later) == 1
    email = outbox.call_args.kwargs
    body = email["body"]
    assert (
        email["subject"]
        == "Paper trading, 9 Dec: action needed. EUR/USD 10-min has stopped."
    )
    assert body.startswith(
        "ACTION NEEDED\n1. EUR/USD 10-min · RSI EMA Crossover has stopped "
        "(process crashed). Check it in the portal and resume or stop it.\n"
    )
    # The platform line still covers every run.
    assert "PLATFORM: Healthy. 1 run trading, 1 halt, 4 warnings in 24h." in body
    assert "RSI Stoch Counter" not in body
    assert "TODAY IN ONE LINE" not in body
    assert "Sent straight away." in body

    assert qa_digest.deliver_qa_emails(db=evidence_db, now=later) == 0
    outbox.assert_called_once()


def test_run_ready_for_live(evidence_db, outbox, monkeypatch):
    _run(
        evidence_db,
        "run-eur",
        pair="EUR_USD",
        granularity="M10",
        name="RSI EMA Crossover",
        days=40,
        pnl=820.0,
    )
    _evaluations(monkeypatch, {"run-eur": _metrics(104, 820.0, sharpe=1.6)})

    qa_digest.deliver_qa_emails(db=evidence_db, now=NOW)

    email = outbox.call_args.kwargs
    body = email["body"]
    assert email["subject"] == "Paper trading, 9 Dec: action needed. 1 run up, 0 down."
    assert (
        "ACTION NEEDED\n1. EUR/USD 10-min · RSI EMA Crossover is ready for live. "
        "Decide whether to nominate it." in body
    )
    assert "+$820 (+8.2%) · 104 trades · as expected" in body
    assert "Live readiness: READY" in body
    assert (
        "TODAY IN ONE LINE\n1 strategy is trading. Together they are up $820. 1 run is ready for live."
        in body
    )


def test_readiness_comes_from_the_paper_forward_test(evidence_db, outbox, monkeypatch):
    run = _run(
        evidence_db,
        "run-eur",
        pair="EUR_USD",
        granularity="M10",
        name="RSI EMA Crossover",
        days=3,
        pnl=30.0,
    )
    check = Mock(return_value=evaluate_forward_test(CONTRACT, _metrics(3, 30.0)))
    monkeypatch.setattr(
        "agentfx.api.services.paper.evaluate_paper_run_forward_test", check
    )

    qa_digest.deliver_qa_emails(db=evidence_db, now=NOW)

    check.assert_called_once_with(evidence_db, run)
    body = outbox.call_args.kwargs["body"]
    assert "+$30 (+0.3%) · 3 trades" in body
    assert "Live readiness: NOT YET. Missing: 97 more trades." in body


@pytest.mark.parametrize(
    ("metrics", "expected"),
    [
        (
            _metrics(120, 900.0, drawdown=0.12),
            "FAILED. It fell 12.0% from its peak; the limit is 10%.",
        ),
        (
            _metrics(40, 100.0, drawdown=0.15),
            "FAILED. It fell 15.0% from its peak; the limit is 10%.",
        ),
        (
            _metrics(120, -50.0),
            "FAILED. It did not make a profit over its first 100 trades.",
        ),
        (
            _metrics(41, -360.0, sharpe=1.2),
            "NOT YET. Missing: 59 more trades, a profit.",
        ),
    ],
)
def test_readiness_in_plain_words(metrics, expected):
    assert qa_digest.readiness(evaluate_forward_test(CONTRACT, metrics)) == expected


def test_readiness_without_a_locked_contract():
    evaluation = evaluate_forward_test(None, _metrics(13, 10.0))
    assert qa_digest.readiness(evaluation) == (
        "NOT YET. Missing: a locked forward test (redeploy the run to start one), "
        "87 more trades."
    )


@pytest.mark.parametrize(
    ("sharpe", "trades", "expected"),
    [
        (1.4, 13, "as expected"),
        (0.9, 13, "worse than its backtest"),
        (2.1, 13, "better than its backtest"),
        (1.4, 2, "too early to judge"),
    ],
)
def test_verdict_uses_the_locked_backtest_sharpe(sharpe, trades, expected):
    evaluation = evaluate_forward_test(CONTRACT, _metrics(trades, 10.0, sharpe=sharpe))
    assert qa_digest.verdict(evaluation) == expected


@pytest.mark.parametrize("cause", [None, 0, 1, 99])
def test_platform_problem_is_an_action_and_sends_immediately(
    evidence_db, outbox, cause
):
    qa_digest.deliver_qa_emails(db=evidence_db, now=NOW)
    evidence_db.query(AgentDecision).one().created_at = NOW
    evidence_db.add(
        AgentDecision(
            id="tech",
            agent_role="QA",
            action="technical_health",
            decision_key=qa._tech_health_key_for(TODAY),
            outputs_json={
                "report": {
                    "anomalies": [
                        {
                            "category": "external_api",
                            "severity": "critical",
                            "headline": "OANDA rejects every order",
                            "caused_by_index": cause,
                        },
                        {"category": "noise", "severity": "noted", "headline": "Retry"},
                    ]
                },
                "findings": [
                    {
                        "filed": True,
                        "action": "created",
                        "identifier": "AFX-300",
                        "url": "https://linear.app/agentfx/issue/AFX-300",
                    },
                    None,
                ],
            },
            created_at=NOW + timedelta(hours=1),
        )
    )
    evidence_db.commit()
    outbox.reset_mock()

    assert (
        qa_digest.deliver_qa_emails(db=evidence_db, now=NOW + timedelta(hours=1)) == 1
    )
    email = outbox.call_args.kwargs
    assert (
        email["subject"]
        == "Paper trading, 9 Dec: action needed. Platform problem found."
    )
    assert email["body"].startswith(
        "ACTION NEEDED\n1. Platform problem: OANDA rejects every order. New ticket: AFX-300.\n"
        "PLATFORM: Not healthy: 1 problem. 0 runs trading, no halts, 4 warnings in 24h."
    )
    assert "Filed today: AFX-300 · OANDA rejects every order" in email["body"]


def test_finding_facts_read_the_cited_trades():
    report = qa.QADivergenceReport(
        work_orders=[
            qa.QAWorkOrder(evidence_ids=["trade_exit_t1", "trade_exit_t2"]),
            qa.QAWorkOrder(evidence_ids=["trade_exit_t3"]),
            qa.QAWorkOrder(evidence_ids=[]),
            qa.QAWorkOrder(evidence_ids=["t1", "t2"]),
            qa.QAWorkOrder(evidence_ids=["t1", "trade_exit_t2"]),
        ]
    )
    closed = {"exit_time": "2026-12-08T10:00:00+00:00"}
    snapshot = {
        "trades_recent": [
            {
                "id": "t1",
                "exit_evidence_id": "trade_exit_t1",
                "pnl": -900.0,
                "follows_configuration": True,
                **closed,
            },
            {
                "id": "t2",
                "exit_evidence_id": "trade_exit_t2",
                "pnl": -12.5,
                "follows_configuration": True,
                **closed,
            },
            {"id": "t3", "exit_evidence_id": "trade_exit_t3", "pnl": -40.0, **closed},
        ]
    }
    assert qa._finding_facts(report, snapshot) == [
        {"follows_configuration": True, "trade_pnl": {"t1": -900.0, "t2": -12.5}},
        {"follows_configuration": None, "trade_pnl": {"t3": -40.0}},
        {"follows_configuration": None, "trade_pnl": {}},
        {"follows_configuration": None, "trade_pnl": {}},
        {"follows_configuration": None, "trade_pnl": {"t2": -12.5}},
    ]


@pytest.mark.parametrize(
    "exit_reason, exit_price, flag, label",
    [
        ("target", 1.102, True, "This is how the strategy is configured, not a fault."),
        ("stop", 1.098, False, "This is a fault:"),
        ("broker_other", 1.098, None, "Not confirmed as a fault:"),
    ],
)
def test_finding_label_uses_real_trade_evidence(
    evidence_db, exit_reason, exit_price, flag, label
):
    run = _run(
        evidence_db,
        "run",
        pair="EUR_USD",
        granularity="M10",
        name="Example",
        days=1,
        pnl=-20.0,
    )
    spec = MA_CROSSOVER_SEED.model_dump()
    spec["exit"].update(eval_mode="wick", min_hold_bars=0, stop_pips=9, target_pips=10)
    run.parameters = {**run.parameters, "dsl_json": spec}
    evidence_db.add(
        Trade(
            id="tr_exit",
            run_id=run.id,
            side="buy",
            quantity=100,
            entry_timestamp=NOW - timedelta(hours=1),
            exit_timestamp=NOW,
            entry_price=1.10,
            exit_price=exit_price,
            exit_reason=exit_reason,
            pnl=-20.0,
        )
    )
    evidence_db.commit()

    snapshot = qa._snapshot_run(evidence_db, run_id=run.id, now=NOW)
    [trade] = snapshot["trades_recent"]
    assert trade["follows_configuration"] is flag
    report = qa.QADivergenceReport(
        work_orders=[qa.QAWorkOrder(evidence_ids=[trade["exit_evidence_id"]])]
    )
    facts = qa._finding_facts(report, snapshot)
    assert facts == [{"follows_configuration": flag, "trade_pnl": {"tr_exit": -20.0}}]
    _report(evidence_db, run.id, [_HOLD], facts=facts)
    [finding] = qa_digest.collect_findings(evidence_db, TODAY, [run.id])
    assert finding.label.startswith(label)


@pytest.mark.parametrize(
    "facts, expected",
    [
        (
            [{"trade_pnl": {"t1": -50.0}}, {"trade_pnl": {"t1": -50.0, "t2": -15.0}}],
            -65.0,
        ),
        ([{"cited_pnl": -50.0}, {"cited_pnl": -65.0}], None),
    ],
)
def test_grouped_finding_does_not_inflate_trade_cost(evidence_db, facts, expected):
    _report(evidence_db, "run", [_HOLD, _HOLD], [_TRACKED, _TRACKED], facts)
    [finding] = qa_digest.collect_findings(evidence_db, TODAY, ["run"])
    assert finding.cost == expected


@pytest.mark.parametrize(
    ("second_hold", "exit_reason", "stop_applied", "explanation"),
    [
        (
            10,
            "stop",
            "strategy_at_hold_end",
            "The strategy stop closed the trades at the end of the 10-bar minimum hold.",
        ),
        (20, "stop", "strategy_at_hold_end", None),
        (
            10,
            "stop",
            "failsafe",
            "The broker's backup stop closed the trades before the minimum hold ended.",
        ),
        (
            10,
            "stop",
            "catastrophic",
            "The broker's emergency stop closed the trades before the minimum hold ended.",
        ),
        (10, "target", "none", "The configured profit target triggered the exits."),
    ],
)
def test_configured_exits_reach_digest_without_a_work_order(
    evidence_db,
    outbox,
    monkeypatch,
    tmp_path,
    second_hold,
    exit_reason,
    stop_applied,
    explanation,
):
    monkeypatch.setattr(qa, "load_case_readiness", lambda _: qa.CaseReadiness())
    monkeypatch.setattr(qa, "read_weekly_qa_closures", lambda _: None)
    monkeypatch.setenv("AGENT_MEMORY_ROOT", str(tmp_path))
    for run_id, hold, loss, title in (
        ("first", 10, 40, "Configured hold ended at a loss"),
        ("second", second_hold, 70, "Trade closed after the configured hold"),
    ):
        run = _run(
            evidence_db,
            run_id,
            pair="EUR_USD",
            granularity="M10",
            name="Example",
            days=1,
            pnl=-float(loss),
        )
        report = qa.QADivergenceReport(
            configured_exits=[
                qa.QAConfiguredExit(
                    title=title,
                    observation=f"The run held for {hold} bars and lost ${loss}.",
                    evidence_ids=[f"exit-{run_id}"],
                ),
                qa.QAConfiguredExit(title="Unverified exit", evidence_ids=["missing"]),
                qa.QAConfiguredExit(
                    title="Contradicted exit", evidence_ids=["contradicted"]
                ),
            ],
        )
        snapshot = {
            "granularity": "M10",
            "deployed_strategy": {
                "min_hold_bars": hold,
                "max_hold_bars": None,
                "stop_pips": 20,
                "target_pips": 30 if exit_reason == "target" else None,
                "stop_mode": "wick",
                "opposite_signal": False,
            },
            "trades_recent": [
                {
                    "id": f"trade-{run_id}",
                    "exit_evidence_id": f"exit-{run_id}",
                    "exit_time": NOW.isoformat(),
                    "exit_reason": exit_reason,
                    "stop_applied": stop_applied,
                    "follows_configuration": True,
                    "pnl": -float(loss),
                },
                {
                    "id": f"contradicted-{run_id}",
                    "exit_evidence_id": "contradicted",
                    "exit_time": NOW.isoformat(),
                    "follows_configuration": False,
                },
            ],
        }
        monkeypatch.setattr(qa, "_snapshot_run", lambda *_, **__: snapshot)
        monkeypatch.setattr(
            qa,
            "_call_sonnet",
            lambda _: qa.LLMCallResult(
                output=report,
                reasoning="",
                model="sonnet",
                input_tokens=0,
                output_tokens=0,
                cache_read_tokens=0,
                usd_cost=0,
            ),
        )
        qa._write_divergence_report(db=evidence_db, run_id=run.id, today=TODAY)
        stored = (tmp_path / "paper_divergence" / f"{run_id}_{TODAY}.md").read_text()
        assert title in stored
        assert "Unverified exit" not in stored
        assert "Contradicted exit" not in stored
    if second_hold == 10:
        qa_digest._call_narrative.side_effect = None
        qa_digest._call_narrative.return_value = qa.LLMCallResult(
            output=qa_digest.DigestNarrative(
                findings=[
                    qa_digest.DigestFindingText(
                        headline="A $40 loss",
                        explanation="The run held for 10 bars and lost $40.",
                    )
                ]
            ),
            reasoning="",
            model="sonnet",
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=0,
            usd_cost=0,
        )
    assert qa_digest.deliver_qa_emails(db=evidence_db, now=NOW) == 1
    email = outbox.call_args.kwargs
    body = email["body"]
    if second_hold == 10:
        [facts] = qa_digest._call_narrative.call_args.args[0]["findings"]
        assert facts == {"what_qa_saw": explanation, "runs_affected": 2}
        for rendered in (body, email["html_body"]):
            assert explanation in rendered
            assert "The trades involved lost $110 across 2 runs." in rendered
            assert "The trades involved lost $40." not in rendered
            assert "The trades involved lost $70." not in rendered
            assert "The run held for 10 bars and lost $40." not in rendered
            assert "A $40 loss" not in rendered
    else:
        assert "Configured hold ended at a loss" in body
        assert "Trade closed after the configured hold" in body
        assert body.index("The trades involved lost $70.") < body.index(
            "The trades involved lost $40."
        )
        assert "across 2 runs" not in body
    assert "This is how the strategy is configured, not a fault." in body
    assert "Nothing to fix." in body
    assert "Unverified exit" not in body
    assert "Contradicted exit" not in body


def test_budget_exhaustion_skips_analysis_but_delivers_a_halt(
    evidence_db, outbox, monkeypatch
):
    run = _run(
        evidence_db,
        "halt",
        pair="EUR_USD",
        granularity="M10",
        name="Example",
        days=1,
        pnl=0.0,
    )
    run.status = RunStatus.ERROR
    run.stop_reason = "process_crashed"
    run.completed_at = NOW + timedelta(minutes=10)
    evidence_db.add(
        AgentDecision(
            id="digest",
            agent_role="QA",
            action="daily_digest",
            decision_key=qa_digest.digest_key_for(TODAY),
            created_at=NOW,
        )
    )
    evidence_db.commit()
    analyse = Mock()
    tech = Mock()
    monkeypatch.setattr(qa, "scan_and_run_reports", analyse)
    monkeypatch.setattr(qa, "scan_for_technical_anomalies", tech)
    monkeypatch.setattr(
        agent_orchestrator, "SessionLocal", lambda: nullcontext(evidence_db)
    )
    monkeypatch.setattr(agent_orchestrator.settings, "AGENT_FLEET_DAILY_USD_CAP", 0)
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW + timedelta(minutes=30)
    monkeypatch.setattr(qa_digest, "datetime", clock)

    agent_orchestrator._qa_scan_tick()

    analyse.assert_not_called()
    tech.assert_not_called()
    qa_digest._call_narrative.assert_not_called()
    outbox.assert_called_once()
    assert "EUR/USD 10-min has stopped." in outbox.call_args.kwargs["subject"]


def test_successful_retry_records_delivery_on_the_same_day(evidence_db, outbox):
    key = qa_digest.digest_key_for(TODAY)
    outbox.side_effect = [False, True]
    assert qa_digest.deliver_qa_emails(db=evidence_db, now=NOW) == 0
    assert evidence_db.query(AgentDecision).filter_by(decision_key=key).count() == 0
    assert (
        qa_digest.deliver_qa_emails(db=evidence_db, now=NOW + timedelta(minutes=30))
        == 1
    )
    assert (
        evidence_db.query(AgentDecision)
        .filter_by(decision_key=key)
        .one()
        .outputs_json["sent"]
        is True
    )
    assert (
        qa_digest.deliver_qa_emails(db=evidence_db, now=NOW + timedelta(minutes=60))
        == 0
    )
    assert outbox.call_count == 2


def test_capped_digest_still_delivers_halt_fault_and_platform_alerts(
    evidence_db, outbox
):
    halted, fault = (
        _run(
            evidence_db,
            run_id,
            pair=pair,
            granularity="M10",
            name=run_id,
            days=1,
            pnl=0.0,
        )
        for run_id, pair in (("halt", "EUR_USD"), ("fault", "AUD_USD"))
    )
    # A platform issue already found by the first scan was never delivered.
    evidence_db.add(
        AgentDecision(
            id="tech",
            agent_role="QA",
            action="technical_health",
            decision_key=qa._tech_health_key_for(TODAY),
            outputs_json={
                "report": {
                    "anomalies": [
                        {
                            "category": "external_api",
                            "severity": "degraded",
                            "headline": "API degraded",
                        }
                    ]
                }
            },
            created_at=NOW - timedelta(minutes=5),
        )
    )
    evidence_db.commit()

    outbox.return_value = False
    for minutes in (0, 30, 60):
        assert (
            qa_digest.deliver_qa_emails(
                db=evidence_db, now=NOW + timedelta(minutes=minutes)
            )
            == 0
        )
    assert outbox.call_count == qa_digest.MAX_SEND_ATTEMPTS

    event_time = NOW + timedelta(minutes=75)
    halted.status = RunStatus.ERROR
    halted.stop_reason = "process_crashed"
    halted.completed_at = event_time
    _report(
        evidence_db,
        fault.id,
        [_HOLD],
        facts=[{"follows_configuration": False}],
        at=event_time,
    )
    outbox.reset_mock()
    outbox.return_value = True
    later = NOW + timedelta(minutes=90)
    assert qa_digest.deliver_qa_emails(db=evidence_db, now=later) == 3
    assert [call.kwargs["subject"] for call in outbox.call_args_list] == [
        "Paper trading, 9 Dec: action needed. EUR/USD 10-min has stopped.",
        "Paper trading, 9 Dec: action needed. Fault found on AUD/USD 10-min.",
        "Paper trading, 9 Dec: action needed. Platform problem found.",
    ]
    assert qa_digest.deliver_qa_emails(db=evidence_db, now=later) == 0
    assert outbox.call_count == 3


def test_noted_platform_anomaly_is_not_an_action_or_alert(evidence_db, outbox):
    qa_digest.deliver_qa_emails(db=evidence_db, now=NOW)
    evidence_db.query(AgentDecision).one().created_at = NOW
    evidence_db.add(
        AgentDecision(
            id="tech",
            agent_role="QA",
            action="technical_health",
            decision_key=qa._tech_health_key_for(TODAY),
            outputs_json={
                "report": {
                    "anomalies": [
                        {
                            "category": "external_api",
                            "severity": "noted",
                            "headline": "Slow response",
                        }
                    ]
                }
            },
            created_at=NOW + timedelta(minutes=10),
        )
    )
    evidence_db.commit()
    outbox.reset_mock()

    later = NOW + timedelta(minutes=30)
    assert qa_digest.deliver_qa_emails(db=evidence_db, now=later) == 0
    assert (
        qa_digest.build_digest(evidence_db, today=TODAY, now=later, runs=[]).actions
        == []
    )
    outbox.assert_not_called()


def test_partial_stored_filing_renders_in_both_email_formats(evidence_db, outbox):
    run = _run(
        evidence_db,
        "run",
        pair="EUR_USD",
        granularity="M10",
        name="Example",
        days=1,
        pnl=0.0,
    )
    _report(
        evidence_db,
        run.id,
        [_HOLD],
        [{"action": "skipped:case_unavailable", "state_name": 42}],
        [{"follows_configuration": False}],
    )
    assert qa_digest.deliver_qa_emails(db=evidence_db, now=NOW) == 1
    email = outbox.call_args.kwargs
    assert email["body"].count("Not filed: QA's memory check failed.") == 3
    assert "Not filed: QA's memory check failed." in email["html_body"]


def test_failed_send_is_retried_on_later_scans(evidence_db, outbox):
    outbox.return_value = False
    for minutes in (0, 30, 60, 90):
        qa_digest.deliver_qa_emails(
            db=evidence_db, now=NOW + timedelta(minutes=minutes)
        )
    # Retried, but at most MAX_SEND_ATTEMPTS times a day.
    assert outbox.call_count == qa_digest.MAX_SEND_ATTEMPTS
    key = qa_digest.digest_key_for(TODAY)
    assert evidence_db.query(AgentDecision).filter_by(decision_key=key).count() == 0

    outbox.return_value = True
    qa_digest.deliver_qa_emails(db=evidence_db, now=NOW + timedelta(days=1))
    assert outbox.call_count == qa_digest.MAX_SEND_ATTEMPTS + 1


def test_html_render_error_still_sends_plain_text(evidence_db, outbox, monkeypatch):
    def broken(*_, **__):
        raise ValueError("bad html")

    monkeypatch.setattr("agentfx.notifications.email.render_qa_digest_html", broken)
    qa_digest.deliver_qa_emails(db=evidence_db, now=NOW)
    email = outbox.call_args.kwargs
    assert email["html_body"] is None
    assert email["body"].startswith("ACTION NEEDED: None")
