import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from agentfx.agents.fleet import pm_factory_review as review
from agentfx.agents.fleet.case_files import CaseReadiness
from agentfx.agents.fleet.llm import LLMCallResult
from agentfx.agents.fleet.pm_brief import build_morning_email
from agentfx.api import models
from agentfx.api.models.agent_decision import AgentDecision
from agentfx.core.forward_test import ForwardTestContract
from agentfx.integrations.linear_client import FilingResult
from agentfx.notifications.email import render_pm_brief_html

_MONDAY = datetime(2026, 12, 14, 8, tzinfo=UTC)
_START = datetime(2026, 12, 7, tzinfo=UTC)
_END = _START + timedelta(days=7)


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(review.settings, "AGENT_FLEET_OWNER_EMAIL", "")
    engine = create_engine("sqlite:///:memory:")
    models.EvolutionRun.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _search(db, key, created, *, pair="EUR_USD", timeframe="H4", **kwargs):
    db.add(
        models.EvolutionRun(
            id=key,
            instrument=pair,
            granularity=timeframe,
            status=kwargs.pop("status", models.EvolutionRunStatus.COMPLETED),
            created_at=created,
            config_json={},
            stop_conditions_json={},
            **kwargs,
        )
    )
    db.add(models.Generation(id=f"{key}-gen", run_id=key, index=0))


def _candidate(db, key, search_key, passed, reasons=None, holdout=None, **kwargs):
    db.add(
        models.StrategyGenome(
            id=key,
            generation_id=f"{search_key}-gen",
            dsl_json={},
            origin=models.GenomeOrigin.SEED,
            validator_passed=passed,
            validation_failures=reasons or [],
            validation_holdout=holdout,
            **kwargs,
        )
    )


def test_search_week_counts_each_failed_check_once_per_candidate(db):
    _search(db, "one", _START, created_by=42)
    _search(db, "two", _END - timedelta(seconds=1), timeframe="M30", created_by=42)
    _search(db, "three", _START, pair="AUD_USD", created_by=42)
    _search(db, "four", _START, created_by=42, status=models.EvolutionRunStatus.FAILED)
    _search(db, "previous", _START - timedelta(seconds=1), created_by=42)
    _search(db, "next", _END, created_by=42)
    _search(db, "import", _START, imported_from_run_id="elsewhere", created_by=42)
    _search(db, "another-user", _START, created_by=43)
    _candidate(
        db,
        "failed-a",
        "one",
        False,
        [
            "Trade Count 14 < 30",
            "Max DD 12.0% > cap 10%",
            "OOS fold 1/2: Max DD 12.0% > cap 10%",
            "OOS fold 2/2: Max DD 13.0% > cap 10%",
            "OOS fold 2/2: CAGR -1.0% is not profitable",
            "Deflated Sharpe unavailable (12 trials): no ledger",
        ],
    )
    _candidate(db, "failed-b", "one", False, ["Trade Count 11 < 30"])
    _candidate(
        db,
        "failed-c",
        "two",
        False,
        ["Sealed holdout failed: Hit Rate 43.0% < 48.0%"],
        {"status": "failed"},
    )
    _candidate(db, "failed-legacy", "two", False)
    _candidate(db, "passed", "two", True)
    _candidate(db, "untested", "one", None)
    for key in ("previous", "next", "import", "another-user"):
        _candidate(db, f"passed-{key}", key, True)
    db.commit()

    coverage, failures, not_evaluated, _ = review._search_evidence(
        db, start=_START, end=_END, owner_id=42
    )
    assert coverage == [
        {
            "pair": "AUD_USD",
            "timeframe": "H4",
            "searches_by_status": {"completed": 1},
            "validated": 0,
            "passed": 0,
            "rejected_without_final_test": 0,
        },
        {
            "pair": "EUR_USD",
            "timeframe": "H4",
            "searches_by_status": {"completed": 1, "failed": 1},
            "validated": 2,
            "passed": 0,
            "rejected_without_final_test": 2,
        },
        {
            "pair": "EUR_USD",
            "timeframe": "M30",
            "searches_by_status": {"completed": 1},
            "validated": 3,
            "passed": 1,
            "rejected_without_final_test": 1,
        },
    ]
    assert failures == {
        "Trade count": 2,
        "Maximum drawdown": 1,
        "Walk-forward fold: Maximum drawdown": 1,
        "Walk-forward fold: Annualised return": 1,
        "Sealed final test": 1,
        "Unclassified or missing check": 1,
    }
    assert not_evaluated == {"Sharpe adjusted for repeated testing": 1}


def test_unavailable_checks_are_not_counted_as_measured_failures(db):
    _search(db, "evolution", _START)
    for status, reason in (
        ("blocked", "Sealed holdout already used: previous candidate"),
        ("unavailable", "Sealed holdout unavailable: the data window is too short"),
        ("error", "Sealed holdout: the backtest failed, so the holdout is spent"),
        ("error", "Sealed holdout: the single-use claim could not be recorded"),
    ):
        _candidate(db, reason, "evolution", False, [reason], {"status": status})
    _candidate(
        db,
        "dsr-unavailable",
        "evolution",
        False,
        ["Deflated Sharpe unavailable (12 trials): no ledger"],
    )
    _candidate(
        db,
        "dsr-failed",
        "evolution",
        False,
        ["Deflated Sharpe 82.00% is below the 95.00% requirement"],
    )
    db.commit()

    review.run_factory_review_if_due(db=db, now=_MONDAY, can_spend=lambda _: False)

    decision = db.scalars(select(AgentDecision)).one()
    assert decision.inputs_json["validation_failures"] == {
        "Sharpe adjusted for repeated testing": 1,
    }
    assert decision.inputs_json["validation_checks_not_evaluated"] == {
        "Sealed final test": 4,
        "Sharpe adjusted for repeated testing": 1,
    }
    assert (
        "Validation checks not evaluated (insufficient evidence): "
        "Sealed final test: 4; Sharpe adjusted for repeated testing: 1."
        in decision.outputs_json["lines"]
    )


def test_review_uses_thresholds_that_decided_each_recorded_check(db, monkeypatch):
    _search(db, "evolution", _START)
    _candidate(
        db,
        "custom-floor",
        "evolution",
        False,
        ["CAGR 5.0% < required 8.0%"],
        validation_walk_forward={
            "checks": [
                {
                    "name": "aggregate_oos_gate_b",
                    "passed": False,
                    "thresholds": {"min_cagr": 0.08, "min_trades": 30},
                },
                {
                    "name": "oos_fold_floor",
                    "passed": True,
                    "thresholds": {"cagr_strictly_above": 0},
                },
            ],
        },
        validation_dsr={"threshold": 0.9, "probability": 0.92, "passed": True},
    )
    _candidate(
        db,
        "scaled-holdout",
        "evolution",
        False,
        ["Sealed holdout failed: Trade Count 6 < 7"],
        {"status": "failed", "thresholds": {"min_cagr": 0.06, "min_trades": 7}},
    )
    _candidate(db, "legacy", "evolution", True)
    db.commit()
    monkeypatch.setitem(review.GATE_B_THRESHOLDS, "min_trades", 399)
    call = Mock(return_value=LLMCallResult(None, "", "review-model", 500, 50, 0, 0.03))
    monkeypatch.setattr(review.llm, "structured_call", call)

    review.run_factory_review_if_due(db=db, now=_MONDAY, can_spend=lambda _: True)

    data = json.loads(call.call_args.kwargs["user"])
    assert data["current_validation_defaults"]["min_trades"] == 399
    assert data["recorded_validation_thresholds"] == [
        {
            "pair": "EUR_USD",
            "timeframe": "H4",
            "check": check,
            "thresholds": thresholds,
            "check_results": results,
        }
        for check, thresholds, results in (
            (
                "aggregate_oos_gate_b",
                {"min_cagr": 0.08, "min_trades": 30},
                {"failed": 1},
            ),
            ("deflated_sharpe", {"probability": 0.9}, {"passed": 1}),
            ("oos_fold_floor", {"cagr_strictly_above": 0}, {"passed": 1}),
            ("sealed_holdout", {"min_cagr": 0.06, "min_trades": 7}, {"failed": 1}),
        )
    ]


def _paper_run(db, key, *, parameters=None, live=False):
    db.add(
        models.Run(
            id=key,
            user_id=42,
            pair="EUR_USD",
            status=models.RunStatus.RUNNING,
            environment=models.RunEnvironment.LIVE
            if live
            else models.RunEnvironment.PAPER,
            parameters=parameters or {},
            max_drawdown=0.12,
        )
    )


def _brief(db, *, through, previous=None):
    return build_morning_email(
        db,
        today=through.date(),
        state={"as_of_utc": through.isoformat(), "paper_runs": {"active": []}},
        recommendations=[],
        genome_facts={},
        owner_id=None,
        queue={},
        previous_brief_at=previous,
        actions_through=through,
    )


def test_review_uses_current_checks_and_reaches_next_morning_email(db, monkeypatch):
    _search(db, "evolution", _START)
    _candidate(db, "rejected", "evolution", False, ["Trade Count 14 < 30"])
    contract = ForwardTestContract.create(min_closed_trades=73, max_drawdown=0.07)
    _paper_run(
        db,
        "paper-with-contract",
        parameters={
            "granularity": "H4",
            "name": "Breakout",
            "forward_test_contract": contract.to_dict(),
        },
    )
    _paper_run(db, "paper-without-contract", parameters={"name": "Older"})
    _paper_run(db, "live", live=True, parameters={"name": "Not on paper"})
    db.commit()
    monkeypatch.setitem(review.GATE_B_THRESHOLDS, "min_trades", 399)
    monkeypatch.setattr(review.settings, "AFX_DSR_THRESHOLD", 0.91)
    monkeypatch.setattr(review.settings, "AGENT_PM_REVIEW_MODEL", "review-model")
    call = Mock(
        return_value=LLMCallResult(
            review.FactoryAssessment(observation="Too few trades in the search."),
            "",
            "review-model",
            500,
            50,
            0,
            0.03,
        )
    )
    monkeypatch.setattr(review.llm, "structured_call", call)
    can_spend = Mock(return_value=True)
    review.run_factory_review_if_due(db=db, now=_MONDAY, can_spend=can_spend)
    review.run_factory_review_if_due(
        db=db, now=_MONDAY + timedelta(days=3), can_spend=can_spend
    )

    can_spend.assert_called_once()
    assert can_spend.call_args.args[0] > 0
    call.assert_called_once()
    assert call.call_args.kwargs["model"] == "review-model"
    assert set(call.call_args.kwargs["schema"].model_fields) == {
        "observation",
        "finding_ids",
    }
    assert '"min_trades": 399' in call.call_args.kwargs["user"]
    assert '"deflated_sharpe": 0.91' in call.call_args.kwargs["user"]
    assert '"threshold": 73' in call.call_args.kwargs["user"]
    assert all(
        value not in call.call_args.kwargs["system"] for value in ("399", "0.91", "73")
    )
    decision = db.scalars(select(AgentDecision)).one()
    assert decision.usd_cost == 0.03
    assert decision.decision_key == "pm_factory_review_2026-12-07"
    assert db.get(models.StrategyGenome, "rejected").validation_failures == [
        "Trade Count 14 < 30"
    ]
    assert (
        db.get(models.Run, "paper-with-contract").parameters["forward_test_contract"]
        == contract.to_dict()
    )
    through = decision.created_at.replace(tzinfo=UTC) + timedelta(seconds=1)
    email = _brief(db, through=through)
    for rendered in (email.markdown(), render_pm_brief_html(email, email.markdown())):
        assert "WEEKLY FACTORY REVIEW" in rendered
        assert (
            "EUR/USD H4: 1 search (1 completed); 1 candidate tested, 0 passed."
            in rendered
        )
        assert "Trade count: 1" in rendered
        assert "lacks a completed final test on held-back data" in rendered
        assert "0 of 73 closed trades; 73 more needed" in rendered
        assert "12.0% exceeds live cap 7.0%" in rendered
        assert "no locked test requirements" in rendered
        assert "Not on paper" not in rendered
        assert "PM assessment: Too few trades in the search." in rendered
    assert not _brief(
        db, through=through + timedelta(days=1), previous=through
    ).factory_review
    assert call.call_count == 1


def test_empty_week_has_an_evidence_note_and_no_model_call(db, monkeypatch):
    call = Mock()
    monkeypatch.setattr(review.llm, "structured_call", call)
    case_filer = Mock()
    monkeypatch.setattr(review, "prepare_case_filer", case_filer)
    can_spend = Mock()
    review.run_factory_review_if_due(db=db, now=_MONDAY, can_spend=can_spend)
    call.assert_not_called()
    can_spend.assert_not_called()
    decision = db.scalars(select(AgentDecision)).one()
    assert decision.model is None
    assert "Not enough evidence to assess validation" in " ".join(
        decision.outputs_json["lines"]
    )
    case_filer.assert_not_called()
    assert any(
        "No Triage tickets filed" in line for line in decision.outputs_json["lines"]
    )
    assert any(
        "sealed promotion holdout" in line.lower()
        for line in decision.outputs_json["lines"]
    )
    assert (
        "No paper runs to assess for live readiness." in decision.outputs_json["lines"]
    )
    review.run_factory_review_if_due(
        db=db, now=_MONDAY + timedelta(days=7), can_spend=can_spend
    )
    assert len(db.scalars(select(AgentDecision)).all()) == 2


def test_review_brief_accepts_naive_prior_timestamp_and_aware_cutoff(db):
    review.run_factory_review_if_due(db=db, now=_MONDAY, can_spend=lambda _: False)
    decision = db.scalars(select(AgentDecision)).one()
    stored_at = decision.created_at.replace(tzinfo=None)
    through = stored_at.replace(tzinfo=UTC) + timedelta(seconds=1)

    assert _brief(
        db, through=through, previous=stored_at - timedelta(seconds=1)
    ).factory_review
    assert not _brief(
        db, through=through, previous=stored_at + timedelta(seconds=1)
    ).factory_review


def test_review_model_can_be_overridden_by_environment(monkeypatch):
    monkeypatch.setenv("AGENT_PM_REVIEW_MODEL", "operator-selected-model")

    assert (
        type(review.settings)(_env_file=None).AGENT_PM_REVIEW_MODEL
        == "operator-selected-model"
    )


def test_weekly_review_files_at_most_five_and_brief_only_lists_them(db, monkeypatch):
    ids = []
    for i, pair in enumerate(
        ("EUR_USD", "GBP_USD", "USD_JPY", "AUD_USD", "USD_CAD", "NZD_USD")
    ):
        _search(
            db,
            f"search-{i}",
            _START,
            pair=pair,
            status=models.EvolutionRunStatus.FAILED,
        )
        ids.append(f"failed_search_{pair}_H4")
    db.commit()
    call = Mock(
        return_value=LLMCallResult(
            review.FactoryAssessment(
                observation="Some searches failed.",
                finding_ids=[
                    "change_threshold",
                    ids[0],
                    *ids,
                ],
            ),
            "",
            "review-model",
            500,
            50,
            0,
            0.03,
        )
    )
    monkeypatch.setattr(review.llm, "structured_call", call)
    monkeypatch.setattr(review, "load_case_readiness", lambda _: CaseReadiness())
    file_finding = Mock(
        side_effect=[
            FilingResult(
                filed=True,
                action="created",
                identifier=f"AFX-{300 + i}",
                url=f"https://linear.app/agentfx/issue/AFX-{300 + i}",
            )
            for i in range(5)
        ]
    )
    prepare = Mock(return_value=(file_finding, ""))
    monkeypatch.setattr(review, "prepare_case_filer", prepare)
    can_spend = Mock(return_value=True)

    review.run_factory_review_if_due(db=db, now=_MONDAY, can_spend=can_spend)
    review.run_factory_review_if_due(db=db, now=_MONDAY, can_spend=can_spend)

    assert prepare.call_count == 1
    assert prepare.call_args.kwargs["allow_recurrence"] is False
    assert prepare.call_args.kwargs["can_spend"] is can_spend
    assert file_finding.call_count == 5
    assert [item.args[0].fingerprint for item in file_finding.call_args_list] == [
        f"pm:factory:{slug}:{_START.date()}" for slug in ids[:5]
    ]
    for item in file_finding.call_args_list:
        spec = item.args[0]
        assert spec.source_label == "PM agent"
        assert spec.evidence_items
        assert "1 of 1 searches" in spec.body
        assert "## Question" in spec.body
        assert "**Suggested priority:** Medium" in spec.body
        assert "sealed promotion holdout" in spec.body.lower()
    through = db.scalars(select(AgentDecision)).one().created_at.replace(
        tzinfo=UTC
    ) + timedelta(seconds=1)
    email = _brief(db, through=through)
    for i in range(5):
        issue = f"https://linear.app/agentfx/issue/AFX-{300 + i}"
        assert issue in email.markdown()
        assert f'href="{issue}"' in render_pm_brief_html(email, email.markdown())
    assert not _brief(
        db, through=through + timedelta(days=1), previous=through
    ).factory_tickets
    assert file_finding.call_count == 5


def test_failed_search_fingerprint_distinguishes_weeks():
    snapshot = {
        "week_start": _START.date().isoformat(),
        "search_coverage": [
            {
                "pair": "EUR_USD",
                "timeframe": "H4",
                "searches_by_status": {"failed": 1},
            }
        ],
        "validation_checks_not_evaluated": {},
        "paper_runs": [],
    }
    slug = "failed_search_EUR_USD_H4"
    fingerprint = review._filing_options(snapshot, now=_MONDAY)[slug].fingerprint
    assert (
        review._filing_options(snapshot, now=_MONDAY)[slug].fingerprint == fingerprint
    )
    assert (
        review._filing_options(
            {**snapshot, "week_start": _END.date().isoformat()},
            now=_MONDAY + timedelta(days=7),
        )[slug].fingerprint
        != fingerprint
    )


def test_existing_ticket_is_listed_as_covered_and_paper_idea_is_for_new_search(
    db, monkeypatch
):
    for run_id in ("paper-with-drawdown", "another-with-drawdown"):
        _paper_run(
            db,
            run_id,
            parameters={
                "granularity": "H4",
                "forward_test_contract": ForwardTestContract.create(
                    max_drawdown=0.07
                ).to_dict(),
            },
        )
    db.commit()
    monkeypatch.setattr(
        review.llm,
        "structured_call",
        Mock(
            return_value=LLMCallResult(
                review.FactoryAssessment(
                    observation="The paper run exceeded its drawdown cap.",
                    finding_ids=["fresh_search_EUR_USD_H4"],
                ),
                "",
                "review-model",
                500,
                50,
                0,
                0.03,
            )
        ),
    )
    monkeypatch.setattr(review, "load_case_readiness", lambda _: CaseReadiness())
    filer = Mock(
        return_value=FilingResult(
            filed=False,
            action="skipped:covered",
            identifier="AFX-76",
            url="https://linear.app/agentfx/issue/AFX-76",
        )
    )
    monkeypatch.setattr(review, "prepare_case_filer", Mock(return_value=(filer, "")))

    review.run_factory_review_if_due(db=db, now=_MONDAY, can_spend=lambda _: True)

    spec = filer.call_args.args[0]
    assert "As of the review on 2026-12-14 08:00 UTC" in spec.body
    assert "Week starting" not in spec.body
    assert "Paper run paper-with-drawdown" in spec.body
    assert "Paper run another-with-drawdown" in spec.body
    assert "12.0% exceeds live cap 7.0%" in spec.body
    assert "Leave the running strategy unchanged." in spec.body
    decision = db.scalars(select(AgentDecision)).one()
    assert [option["id"] for option in decision.inputs_json["filing_options"]] == [
        "fresh_search_EUR_USD_H4"
    ]
    email = _brief(
        db, through=decision.created_at.replace(tzinfo=UTC) + timedelta(seconds=1)
    )
    assert "Already covered — Consider a fresh search" in email.markdown()
    assert "AFX-76" in email.markdown()
    assert "Filed in Triage" not in email.markdown()


def test_review_with_unsupported_selection_never_checks_case_memory(db, monkeypatch):
    _search(db, "search", _START)
    db.commit()
    monkeypatch.setattr(
        review.llm,
        "structured_call",
        Mock(
            return_value=LLMCallResult(
                review.FactoryAssessment(
                    observation="No change supported.", finding_ids=["lower_threshold"]
                ),
                "",
                "review-model",
                500,
                50,
                0,
                0.03,
            )
        ),
    )
    readiness = Mock()
    monkeypatch.setattr(review, "load_case_readiness", readiness)

    review.run_factory_review_if_due(db=db, now=_MONDAY, can_spend=lambda _: True)

    readiness.assert_not_called()
    decision = db.scalars(select(AgentDecision)).one()
    assert decision.outputs_json["tickets"] == []
    assert (
        "No Triage tickets filed: no supported proposal was selected."
        in decision.outputs_json["lines"]
    )


@pytest.mark.parametrize("has_budget", [False, True])
def test_skip_or_failed_model_keeps_facts_and_accounts_for_any_spend(
    db, monkeypatch, has_budget
):
    _search(db, "evolution", _START)
    db.commit()
    call = Mock(return_value=LLMCallResult(None, "", "review-model", 500, 512, 0, 0.04))
    monkeypatch.setattr(review.llm, "structured_call", call)
    review.run_factory_review_if_due(db=db, now=_MONDAY, can_spend=lambda _: has_budget)
    decision = db.scalars(select(AgentDecision)).one()
    assert "1 search (1 completed)" in " ".join(decision.outputs_json["lines"])
    if has_budget:
        call.assert_called_once()
        assert decision.usd_cost == 0.04
        assert "Model analysis was unavailable." in decision.outputs_json["lines"]
    else:
        call.assert_not_called()
        assert decision.usd_cost is None
        assert "Not enough of the daily fleet budget" in decision.reasoning_text
