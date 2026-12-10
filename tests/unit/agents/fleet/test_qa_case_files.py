from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from agentfx.agents.fleet import case_files, case_recall
from agentfx.agents.fleet import quant_analyst as qa
from agentfx.agents.fleet.case_files import CaseReadiness
from agentfx.agents.fleet.qa_memory_summary import (
    build_qa_memory_summary,
    read_weekly_qa_closures,
)
from agentfx.api.models import AgentDecision, QACaseFile
from agentfx.integrations import linear_client
from agentfx.services import agent_orchestrator

NOW = datetime(2026, 12, 1, tzinfo=UTC)
RUN = "run_1795119693507_paper_AUD_USD_M30_c0e9f35e28"
GENOME = "genome_gen_evorun_20261102_a5ae9ae0_017_008"
FILE = "src/agentfx/agents/fleet/quant_analyst.py"


def issue(number=115, *, updated="2026-11-30T00:00:00Z"):
    return {
        "id": str(number),
        "identifier": f"AFX-{number}",
        "title": "The paper runner issue",
        "url": f"https://linear.app/agentfx/issue/AFX-{number}",
        "description": "",
        "state": {"type": "completed", "name": "Done"},
        "completedAt": "2026-11-28T06:41:39Z",
        "updatedAt": updated,
        "archivedAt": "2026-11-29T00:00:00Z",
    }


def case(number=115, *, related=(), duplicate=None, identifiers=None):
    source = issue(number)
    return QACaseFile(
        issue_id=source["id"],
        identifier=source["identifier"],
        title=source["title"],
        url=source["url"],
        outcome="fixed",
        state_name="Done",
        state_type="completed",
        related_tickets=[{"identifier": r} for r in related],
        duplicate_of_identifier=duplicate,
        identifiers=identifiers or {},
        linked_prs=[],
        recent_comments=[{"body": "Exact last comment.\nLine two."}],
        wilson_comments=[{"body": "Exact decision from Wilson."}],
        linear_updated_at=case_files.timestamp(source["updatedAt"]),
    )


def pull(merged_at=None):
    return {
        "number": 192,
        "title": "AFX-115 Fix the issue",
        "html_url": "https://github.com/widarecu/agentfx/pull/192",
        "state": "closed" if merged_at else "open",
        "merged_at": merged_at,
        "body": f"Changed `{FILE}`.",
        "updated_at": "2026-11-30T00:00:00Z",
        "changed_files": 1,
    }


def test_case_sync_refreshes_changes_preserves_archives_and_attaches_new_merge(
    monkeypatch,
):
    db = MagicMock()
    stored = {}
    db.add.side_effect = lambda row: stored.update({row.issue_id: row})
    db.query.return_value.order_by.return_value.all.side_effect = lambda: list(
        stored.values()
    )
    db.query.return_value.filter.return_value.order_by.return_value = []
    src = [issue(), issue(42)]
    details = {key: [] for key in linear_client._CASE_CONNECTIONS}
    exact = f"Decision: keep this.\n\n`{RUN}`\tDo not paraphrase."
    gh = Mock()
    inventory = {}
    monkeypatch.setattr(case_files.settings, "AGENT_LINEAR_ENABLED", True)
    monkeypatch.setattr(linear_client, "qa_read_client", Mock())
    monkeypatch.setattr(linear_client, "read_viewer_id", Mock(return_value="qa-app"))
    monkeypatch.setattr(linear_client, "read_team_issues", lambda *_: list(src))
    monkeypatch.setattr(linear_client, "read_case_details", lambda *_: details)
    monkeypatch.setattr(case_files, "_github_inventory", lambda: (gh, inventory))
    monkeypatch.setattr(
        "agentfx.services.agent_orchestrator._usd_spent_on", lambda db, *, day: 0.0
    )
    summarize_original = case_files._case_summary

    def summarize_case(db, source, comments, prs, *, closed):
        if not comments and not prs:
            return summarize_original(db, source, comments, prs, closed=closed)
        return case_files.CaseSummary(
            claimed="Claim",
            cause="Model cause",
            changed="Change",
            evidence_distinction="Check times",
        )

    summarize = Mock(side_effect=summarize_case)
    monkeypatch.setattr(case_files, "_case_summary", summarize)
    initial = case_files.sync_case_files(db, now=NOW)
    assert initial.ready
    assert stored["115"].summary_cause == "No reason was recorded."
    assert stored["42"].archived_at is not None

    src = [issue(updated="2026-11-30T11:01:00Z")]
    details["comments"] = [
        {
            "id": "comment",
            "createdAt": "2026-11-30T11:00:00Z",
            "user": {"id": case_files.DEFAULT_WILSON_USER_ID, "name": "Wilson Reyes"},
            "body": exact,
        }
    ]
    updated = case_files.sync_case_files(db, now=NOW)
    assert updated.ready
    assert len(updated.cases) == 2
    assert stored["115"].wilson_comments == [
        {
            "id": "comment",
            "created_at": "2026-11-30T11:00:00Z",
            "author": "Wilson Reyes",
            "body": exact,
        }
    ]
    assert stored["115"].recent_comments == stored["115"].wilson_comments
    assert stored["115"].identifiers["run_ids"] == [RUN]

    merged = pull("2026-11-30T12:00:00Z")
    inventory["AFX-115"] = [merged]
    gh.pull.return_value = merged
    gh.reviews.return_value = [{"body": "Review body"}]
    gh.case_review_comments.return_value = [{"body": f"Inline comment cites {GENOME}"}]
    gh.case_files.return_value = [
        {"filename": FILE, "patch": "@@ -20,6 +20,6 @@ def changed():"}
    ]
    assert case_files.sync_case_files(db, now=NOW).ready
    [attached] = stored["115"].linked_prs
    assert attached["merged_at"] == merged["merged_at"]
    assert [c["body"] for c in attached["review_comments"]] == [
        "Review body",
        f"Inline comment cites {GENOME}",
    ]
    assert stored["115"].identifiers["genome_ids"] == [GENOME]
    assert stored["115"].identifiers["files"] == [FILE]
    assert stored["115"].identifiers["functions"] == ["changed"]
    assert summarize.call_count == 3


@pytest.fixture
def case_sync(monkeypatch):
    db = MagicMock()
    stored = {}
    db.add.side_effect = lambda row: stored.update({row.issue_id: row})
    db.query.return_value.order_by.return_value.all.side_effect = lambda: sorted(
        stored.values(), key=lambda row: row.identifier
    )
    sources = [issue()]
    details = {key: [] for key in linear_client._CASE_CONNECTIONS}
    gh, inventory = Mock(), {}
    monkeypatch.setattr(case_files.settings, "AGENT_LINEAR_ENABLED", True)
    monkeypatch.setattr(linear_client, "qa_read_client", Mock())
    monkeypatch.setattr(linear_client, "read_viewer_id", Mock(return_value="qa-app"))
    monkeypatch.setattr(linear_client, "read_team_issues", lambda *_: sources)
    monkeypatch.setattr(linear_client, "read_case_details", lambda *_: details)
    monkeypatch.setattr(case_files, "_github_inventory", lambda: (gh, inventory))
    monkeypatch.setattr(
        "agentfx.services.agent_orchestrator._usd_spent_on", lambda db, *, day: 0.0
    )
    summary = Mock(wraps=case_files._case_summary)
    monkeypatch.setattr(case_files, "_case_summary", summary)
    marker = db.query.return_value.filter.return_value.first
    marker.return_value = None

    def record_decision(db, decision):
        if decision.action == "case_sync_complete":
            marker.return_value = ("qa_case_sync_complete",)

    monkeypatch.setattr(
        case_files, "record_decision", Mock(side_effect=record_decision)
    )
    monkeypatch.setattr(
        case_files.llm,
        "structured_call",
        Mock(
            return_value=SimpleNamespace(
                output=case_files.CaseSummary(
                    claimed="Claim",
                    cause="Cause",
                    changed="Change",
                    evidence_distinction="Check times",
                ),
                model="haiku",
                input_tokens=1,
                output_tokens=1,
                cache_read_tokens=0,
                usd_cost=0,
            )
        ),
    )
    return SimpleNamespace(
        db=db,
        stored=stored,
        sources=sources,
        details=details,
        gh=gh,
        inventory=inventory,
        summary=summary,
    )


def test_default_case_rebuild_limit_resumes_and_readiness_does_not_rebuild(case_sync):
    case_sync.sources[:] = [issue(n) for n in range(1, 27)]
    initial = case_files.load_case_readiness(case_sync.db)
    assert initial.reason == "Linear ticket AFX-1 has no current case file"
    case_sync.summary.assert_not_called()

    incomplete = case_files.sync_case_files(case_sync.db, now=NOW)
    assert incomplete.reason == "Linear ticket AFX-26 has no current case file"
    assert len(case_sync.stored) == case_sync.summary.call_count == 25

    assert case_files.sync_case_files(case_sync.db, now=NOW).ready
    assert case_sync.summary.call_count == 26
    assert len(case_files.load_case_readiness(case_sync.db).cases) == 26


def test_stale_cases_only_block_findings_that_match_them(case_sync, monkeypatch):
    case_sync.sources.append(issue(116))
    assert not case_files.sync_case_files(case_sync.db, max_rebuild=1).ready
    cold = case_files.load_case_readiness(case_sync.db)
    assert not cold.ready
    assert case_files.sync_case_files(case_sync.db).ready
    case_sync.sources[1]["updatedAt"] = "2026-12-01T05:00:00Z"
    readiness = case_files.load_case_readiness(case_sync.db)
    assert readiness.ready
    assert set(readiness.stale) == {"AFX-116"}

    spec = linear_client.FindingSpec(
        "qa:stale", "Finding", "Body", "QA agent", "Bug", "QA"
    )
    observations = [case_recall.Observation(i, "Finding", (), {}) for i in range(3)]
    judgment = case_recall.VerdictBatch(
        verdicts=[
            case_recall.ObservationVerdict(
                observation_index=i,
                verdict="known_open" if name else "new",
                case_identifier=name,
                related_case_identifiers=[],
                evidence_items=[],
            )
            for i, name in enumerate(("AFX-115", "AFX-116", None))
        ]
    )
    model = Mock(return_value=SimpleNamespace(output=judgment))
    monkeypatch.setattr(case_recall.llm, "structured_call", model)
    monkeypatch.setattr(case_recall.llm, "count_input_tokens", lambda *_: 1)
    monkeypatch.setattr(case_recall, "_record_call", Mock())
    cold_filer, _ = case_recall.prepare_case_filer(
        case_sync.db, cold, observations, key="qa"
    )
    assert cold_filer(spec, 0).action == "skipped:case_unavailable"
    model.assert_not_called()

    changed = case_sync.sources[1]
    fresh = {
        **case_sync.sources[0],
        "state": {"type": "backlog", "name": "Backlog"},
        "archivedAt": None,
    }
    monkeypatch.setattr(
        linear_client, "_search_open_by_fingerprint", Mock(return_value=changed)
    )
    monkeypatch.setattr(linear_client, "_fetch_issue", Mock(return_value=fresh))
    comment = Mock(
        return_value=linear_client.FilingResult(filed=True, action="commented")
    )
    monkeypatch.setattr(linear_client, "_comment_on_open_issue", comment)
    with case_files.track_qa_run_changes():
        filer, reason = case_recall.prepare_case_filer(
            case_sync.db, readiness, observations, key="qa"
        )
        assert not reason
        assert filer(spec, 0).action == "commented"
        for index in (1, 2):
            result = filer(spec, index)
            assert result.action == "skipped:case_unavailable"
            assert result.case_identifier == "AFX-116"
        comment.assert_called_once()
        case_sync.sources[0]["updatedAt"] = "2026-12-01T05:00:00Z"
        assert set(case_files.load_case_readiness(case_sync.db).stale) == {"AFX-116"}
    assert set(case_files.load_case_readiness(case_sync.db).stale) == {
        "AFX-115",
        "AFX-116",
    }


def test_case_sync_with_time_slice_finishes_current_case_but_defers_the_rest(
    case_sync,
    monkeypatch,
    caplog,
):
    case_sync.sources.append(issue(116))
    tick = iter([0, 31])
    monkeypatch.setattr(case_files, "monotonic", lambda: next(tick))

    with caplog.at_level("INFO", logger=case_files.__name__):
        result = case_files.sync_case_files(case_sync.db, rebuild_seconds=30)

    assert result.reason == "Linear ticket AFX-116 has no current case file"
    assert set(case_sync.stored) == {"115"}
    assert "qa_case_sync: built 1 of 2" in caplog.text


def test_case_sync_leaves_daily_budget_for_qa_reports(case_sync, monkeypatch):
    case_sync.sources.append(issue(116))
    for source in case_sync.sources:
        source["description"] = "The paper runner stopped."
    monkeypatch.setattr(case_files.settings, "AGENT_FLEET_DAILY_USD_CAP", 2.0)
    case_files.llm.structured_call.return_value.usd_cost = 0.25

    def total_spend(db, *, day):
        return 0.75 + sum(
            call.args[1].usd_cost for call in case_files.record_decision.call_args_list
        )

    monkeypatch.setattr(agent_orchestrator, "_usd_spent_on", total_spend)

    result = case_files.sync_case_files(case_sync.db)

    assert (
        result.reason == "Daily QA case summary budget reached before syncing AFX-116"
    )
    assert case_files.llm.structured_call.call_count == 1
    assert set(case_sync.stored) == {"115"}
    assert agent_orchestrator.is_within_daily_budget(case_sync.db)


def test_case_sync_at_budget_cap_still_rebuilds_later_model_free_cases(
    case_sync, monkeypatch, caplog
):
    case_sync.sources[0]["description"] = "A case that needs a summary."
    case_sync.sources.append(issue(116))
    monkeypatch.setattr(case_files.settings, "AGENT_FLEET_DAILY_USD_CAP", 2.0)
    spending = Mock(return_value=1.0)
    monkeypatch.setattr(agent_orchestrator, "_usd_spent_on", spending)

    with caplog.at_level("INFO", logger=case_files.__name__):
        result = case_files.sync_case_files(case_sync.db)
    assert not result.ready
    assert set(case_sync.stored) == {"116"}
    assert not case_files.case_sync_completed(case_sync.db)
    assert "built 1 of 2" in caplog.text
    assert not any(record.levelname == "WARNING" for record in caplog.records)
    case_files.llm.structured_call.assert_not_called()

    spending.return_value = 0.0
    assert case_files.sync_case_files(case_sync.db).ready
    assert case_files.case_sync_completed(case_sync.db)
    case_files.llm.structured_call.assert_called_once()


def test_case_sync_metadata_changes_do_not_regenerate_summary(case_sync):
    source = case_sync.sources[0]
    source["description"] = "A case that needs a summary."
    assert case_files.sync_case_files(case_sync.db).ready

    source["updatedAt"] = "2026-12-01T03:00:00Z"
    source["archivedAt"] = source["updatedAt"]
    case_sync.details["labels"].append({"id": "label", "name": "New label"})
    case_sync.details["comments"].append(
        {
            "id": "comment",
            "createdAt": source["updatedAt"],
            "user": {"id": case_files.DEFAULT_WILSON_USER_ID, "name": "Wilson Reyes"},
            "body": "A comment stored verbatim, not sent to the summarizer.",
        }
    )

    assert case_files.sync_case_files(case_sync.db).ready
    row = case_sync.stored["115"]
    assert row.labels == ["New label"]
    assert row.archived_at == case_files.timestamp(source["updatedAt"])
    assert row.wilson_comments[0]["body"] == case_sync.details["comments"][0]["body"]
    case_files.llm.structured_call.assert_called_once()


def test_budget_deferred_prefix_does_not_consume_every_sync_window(
    case_sync, monkeypatch
):
    case_sync.sources[:] = [
        dict(issue(115), description="Needs a paid summary."),
        dict(issue(116), description="Also needs a paid summary."),
        issue(117),
        issue(118),
    ]
    monkeypatch.setattr(case_files.settings, "AGENT_FLEET_DAILY_USD_CAP", 2.0)
    monkeypatch.setattr(agent_orchestrator, "_usd_spent_on", lambda *a, **kw: 1.0)
    elapsed = 0

    def read_details(*_):
        nonlocal elapsed
        elapsed += 16
        return case_sync.details

    monkeypatch.setattr(case_files, "monotonic", lambda: elapsed)
    monkeypatch.setattr(linear_client, "read_case_details", read_details)

    assert not case_files.sync_case_files(case_sync.db, rebuild_seconds=30).ready
    assert not case_sync.stored
    assert not case_files.sync_case_files(
        case_sync.db, rebuild_seconds=30, start_offset=1
    ).ready
    assert set(case_sync.stored) == {"117"}
    assert not case_files.sync_case_files(
        case_sync.db, rebuild_seconds=30, start_offset=2
    ).ready
    assert set(case_sync.stored) == {"117", "118"}
    case_files.llm.structured_call.assert_not_called()


def test_case_sync_refreshes_without_model_at_summary_budget_cap(
    case_sync, monkeypatch
):
    assert case_files.sync_case_files(case_sync.db).ready
    monkeypatch.setattr(case_files.settings, "AGENT_FLEET_DAILY_USD_CAP", 2.0)
    spending = Mock(return_value=1.0)
    monkeypatch.setattr(agent_orchestrator, "_usd_spent_on", spending)
    updated = "2026-12-01T03:00:00Z"
    case_sync.sources[0]["updatedAt"] = updated
    case_sync.details["comments"] = [
        {
            "id": "qa-note",
            "createdAt": updated,
            "user": {"id": "qa-app", "name": "AgentFX QA"},
            "body": RUN,
        }
    ]
    monkeypatch.setattr(
        linear_client,
        "read_case_details",
        lambda _, issue_id: (
            case_sync.details
            if issue_id == "115"
            else case_sync.details | {"comments": []}
        ),
    )
    case_sync.sources.append(issue(116))

    assert case_files.sync_case_files(case_sync.db).ready
    row = case_sync.stored["115"]
    assert row.linear_updated_at == case_files.timestamp(updated)
    assert row.recent_comments[0]["body"] == RUN
    assert case_sync.stored["116"].summary_cause == "No reason was recorded."
    spending.assert_not_called()

    case_sync.sources.append(dict(issue(117), description="The diagnosis changed."))
    result = case_files.sync_case_files(case_sync.db)
    assert (
        result.reason == "Daily QA case summary budget reached before syncing AFX-117"
    )
    assert "117" not in case_sync.stored
    spending.assert_called_once()
    case_files.llm.structured_call.assert_not_called()


def test_qa_only_changes_refresh_comments_and_identifiers_without_summary(case_sync):
    assert case_files.sync_case_files(case_sync.db).ready
    case_sync.sources[0]["updatedAt"] = "2026-12-01T03:00:00Z"
    case_sync.details["comments"] = [
        {
            "id": "comment",
            "createdAt": "2026-12-01T03:00:00Z",
            "user": {"id": "qa-app", "name": "Renamed QA app"},
            "body": RUN,
        }
    ]

    assert case_files.sync_case_files(case_sync.db).ready
    row = case_sync.stored["115"]
    assert row.linear_updated_at == case_files.timestamp("2026-12-01T03:00:00Z")
    assert row.recent_comments[0]["body"] == RUN
    assert row.identifiers["run_ids"] == [RUN]
    assert row.summary_cause == "No reason was recorded."
    assert case_sync.summary.call_count == 1

    case_sync.sources[0]["updatedAt"] = "2026-12-01T04:00:00Z"
    case_sync.sources[0]["description"] = "The diagnosis changed."
    assert case_files.sync_case_files(case_sync.db).ready
    assert case_sync.summary.call_count == 2

    case_sync.sources[0]["updatedAt"] = "2026-12-01T05:00:00Z"
    case_sync.details["comments"].append(
        {
            "id": "human",
            "createdAt": "2026-12-01T05:00:00Z",
            "user": {"id": "human-author", "name": "AgentFX QA"},
            "body": "Human note.",
        }
    )
    assert case_files.sync_case_files(case_sync.db).ready
    assert case_sync.summary.call_count == 3
    assert [c["body"] for c in case_sync.summary.call_args.args[2]] == ["Human note."]


def test_unknown_linear_reference_does_not_block_completeness(caplog):
    case_files.check_completeness(
        [case()], [issue()], {"AFX-9999": [pull("2026-11-30T10:00:00Z")]}
    )
    assert "Linear ticket AFX-9999 does not exist in the team inventory" in caplog.text


@pytest.mark.parametrize("merged_at", [None, "2026-11-30T10:00:00Z"])
def test_retitle_detaches_pr_from_case_on_next_sync(case_sync, merged_at):
    listed = pull(merged_at)
    case_sync.inventory["AFX-115"] = [listed]
    case_sync.gh.pull.return_value = listed
    case_sync.gh.case_files.return_value = [{"filename": FILE}]
    case_sync.gh.reviews.return_value = []
    case_sync.gh.case_review_comments.return_value = []
    assert case_files.sync_case_files(case_sync.db).ready
    row = case_sync.stored["115"]
    assert row.linked_prs[0]["number"] == listed["number"]

    case_sync.gh.pull.return_value = dict(listed, title="Fix the issue")
    case_sync.inventory.clear()
    reason = "PR #192 no longer names AFX-115 but is still attached"
    readiness = case_files.load_case_readiness(case_sync.db)
    assert readiness.ready
    assert readiness.stale == {"AFX-115": reason}

    assert case_files.sync_case_files(case_sync.db).ready
    assert row.linked_prs == []
    assert case_files.load_case_readiness(case_sync.db).ready


def test_pr_that_changes_mid_sync_is_skipped_then_retried(case_sync, caplog):
    assert case_files.sync_case_files(case_sync.db).ready
    case_sync.sources.append(issue(116))
    listed = pull("2026-11-30T10:00:00Z")
    changing = dict(listed, updated_at="2026-11-30T11:00:00Z")
    case_sync.inventory["AFX-115"] = [listed]
    case_sync.gh.case_files.return_value = [{"filename": FILE}]
    case_sync.gh.pull.return_value = changing
    case_sync.gh.reviews.return_value = []
    case_sync.gh.case_review_comments.return_value = []
    assert case_files.sync_case_files(case_sync.db).ready
    assert "PR #192 changed during case sync" in caplog.text
    assert case_sync.stored["115"].linked_prs == []
    assert "116" in case_sync.stored
    assert case_files.load_case_readiness(case_sync.db).ready

    case_sync.inventory["AFX-115"] = [changing]
    assert (
        case_files.load_case_readiness(case_sync.db).stale["AFX-115"]
        == "Merged PR #192 is not attached to AFX-115"
    )
    assert case_files.sync_case_files(case_sync.db).ready
    assert case_sync.stored["115"].linked_prs[0]["updated_at"] == changing["updated_at"]


def test_identifier_extraction_ignores_field_names_and_standalone_letters():
    ids = case_files.extract_identifiers(
        [
            f"run_id run_ids genome_id genome_ids M D W {RUN} {GENOME} evorun_20261102_a5ae9ae0",
            "S5 M30 H12 D1 W1 MN1",
        ]
    )
    assert ids["run_ids"] == ["evorun_20261102_a5ae9ae0", RUN]
    assert ids["genome_ids"] == [GENOME]
    assert ids["timeframes"] == ["D1", "H12", "M30", "MN1", "S5", "W1"]


@pytest.mark.parametrize("rejected", [False, True])
def test_case_summary_accounting_persists_even_when_rejected(monkeypatch, rejected):
    source = issue()
    source["description"] = "The paper runner stopped."
    monkeypatch.setattr(case_files.settings, "AGENT_LINEAR_ENABLED", True)
    monkeypatch.setattr(linear_client, "qa_read_client", Mock())
    monkeypatch.setattr(linear_client, "read_team_issues", lambda *_: [source])
    monkeypatch.setattr(
        linear_client,
        "read_case_details",
        lambda *_: {key: [] for key in linear_client._CASE_CONNECTIONS},
    )
    monkeypatch.setattr(case_files, "_github_inventory", lambda: (Mock(), {}))
    monkeypatch.setattr(
        case_files.llm,
        "structured_call",
        Mock(
            return_value=SimpleNamespace(
                output=None
                if rejected
                else case_files.CaseSummary(
                    claimed="The paper runner stopped.",
                    cause="No reason was recorded.",
                    changed="Nothing recorded.",
                    evidence_distinction="Check entry dates.",
                ),
                model="haiku",
                input_tokens=1,
                output_tokens=1,
                cache_read_tokens=0,
                usd_cost=0.02,
                skipped_reason="invalid output" if rejected else None,
            )
        ),
    )
    engine = create_engine("sqlite://")
    AgentDecision.__table__.create(engine)
    QACaseFile.__table__.create(engine)
    with Session(engine, expire_on_commit=False) as db:
        result = case_files.sync_case_files(db, now=NOW)
        if rejected:
            assert result.reason == "Cannot summarize AFX-115 (invalid output)"
            assert db.get(QACaseFile, source["id"]) is None
        else:
            assert result.ready, result.reason
            assert (
                db.get(QACaseFile, source["id"]).summary_claimed
                == "The paper runner stopped."
            )
        assert case_files.case_sync_completed(db) is not rejected
        decision = db.query(AgentDecision).filter_by(action="case_summary").one()
        assert decision.action == "case_summary"
        assert decision.usd_cost == 0.02


@pytest.mark.parametrize(
    ("current", "source", "pulls", "reason"),
    [
        ([], [issue()], {}, "Linear ticket AFX-115 has no current case file"),
        (
            [case()],
            [issue(updated="2026-12-01T00:00:00Z")],
            {},
            "Linear ticket AFX-115 has no current case file",
        ),
        (
            [case()],
            [issue()],
            {"AFX-115": [pull("2026-11-30T10:00:00Z")]},
            "Merged PR #192 is not attached to AFX-115",
        ),
    ],
)
def test_completeness_refuses_missing_stale_or_unattached_cases(
    current, source, pulls, reason
):
    with pytest.raises(case_files.CaseUnavailable, match=reason):
        case_files.check_completeness(current, source, pulls)


def test_linear_inventory_failure_returns_readiness_reason(monkeypatch):
    monkeypatch.setattr(case_files.settings, "AGENT_LINEAR_ENABLED", True)
    monkeypatch.setattr(linear_client, "qa_read_client", Mock())
    monkeypatch.setattr(
        linear_client, "read_team_issues", Mock(side_effect=RuntimeError("timeout"))
    )
    readiness = case_files.sync_case_files(MagicMock())
    assert not readiness.ready
    assert readiness.reason == "Linear cannot be read: timeout"


def test_sightings_count_a_group_once_and_use_logged_cost_after_closure():
    row = case()
    row.effective_at = datetime(2026, 11, 28, tzinfo=UTC)
    decision = {
        "case_identifier": row.identifier,
        "canonical_case_identifier": row.identifier,
        "verdict": "explained",
        "cost_pnl": -12.5,
        "evidence_items": [
            {"id": "trade_recent", "observed_at": NOW.isoformat(), "pnl": -12.5}
        ],
    }
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value = [
        SimpleNamespace(
            created_at=row.effective_at, outputs_json={"findings": [decision]}
        ),
        SimpleNamespace(
            created_at=NOW,
            outputs_json={
                "findings": [decision, dict(decision, grouped_under_index=0)]
            },
        ),
    ]
    case_files._refresh_sightings(db, [row])
    assert row.seen_since_closed_count == 1
    assert row.last_seen_at == NOW
    assert row.seen_cost_pnl == -12.5


def test_recurrence_comment_is_logged_against_the_original_closed_case():
    row = case()
    row.effective_at = datetime(2026, 11, 28, tzinfo=UTC)
    result = linear_client.FilingResult(
        filed=True,
        action="commented",
        identifier="AFX-201",
        case_identifier="AFX-114",
        canonical_case_identifier=row.identifier,
        verdict="known_open",
        evidence_items=(
            linear_client.FindingEvidence("trade_fresh", NOW.isoformat(), -7),
        ),
        cost_pnl=-7,
    )
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value = [
        SimpleNamespace(
            created_at=NOW, outputs_json={"findings": qa._filing_decisions([result])}
        ),
    ]

    case_files._refresh_sightings(db, [row])

    assert row.seen_since_closed_count == 1
    assert row.seen_cost_pnl == -7


def test_repeated_trade_evidence_contributes_pnl_once_per_case():
    first, second = case(), case(116)
    first.effective_at = second.effective_at = datetime(2026, 11, 28, tzinfo=UTC)
    observed_at = "2026-11-29T00:00:00+00:00"
    trade = {"id": "trade_1", "pnl": -7, "observed_at": observed_at}
    exit_trade = {"id": "trade_exit_trade_1", "pnl": -7, "observed_at": observed_at}
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value = [
        SimpleNamespace(
            created_at=when,
            outputs_json={"findings": findings},
        )
        for when, findings in (
            (
                datetime(2026, 11, 29, tzinfo=UTC),
                [
                    {
                        "case_identifier": first.identifier,
                        "evidence_items": [exit_trade],
                        "cost_pnl": -7,
                    }
                ],
            ),
            (
                NOW,
                [
                    {
                        "case_identifier": first.identifier,
                        "canonical_case_identifier": second.identifier,
                        "evidence_items": [
                            trade,
                            exit_trade,
                            {
                                "id": "trade_2",
                                "pnl": -2,
                                "observed_at": NOW.isoformat(),
                            },
                        ],
                        "cost_pnl": -9,
                    },
                    {
                        "case_identifier": first.identifier,
                        "cost_pnl": -3,
                        "evidence_items": [
                            {"id": "trade_3", "pnl": -3, "observed_at": NOW.isoformat()}
                        ],
                    },
                ],
            ),
        )
    ]

    case_files._refresh_sightings(db, [first, second])

    assert first.seen_since_closed_count == 3
    assert first.seen_cost_pnl == -12
    assert second.seen_cost_pnl == -9


@pytest.mark.parametrize("outcome", ["fixed", "declined"])
def test_sightings_require_post_close_evidence_and_exclude_old_trade_cost(outcome):
    row = case()
    row.outcome = outcome
    row.effective_at = datetime(2026, 11, 28, tzinfo=UTC)
    old = {"id": "trade_old", "observed_at": "2026-11-27T00:00:00Z", "pnl": -99}
    on_close = {
        "id": "trade_on_close",
        "observed_at": row.effective_at.isoformat(),
        "pnl": -99,
    }
    undated = {"id": "trade_undated", "pnl": -99}
    recent = {"id": "log_recent", "observed_at": NOW.isoformat()}
    recent_trade = {"id": "trade_recent", "observed_at": NOW.isoformat(), "pnl": -4}
    db = MagicMock()
    decisions = db.query.return_value.filter.return_value

    def report(*evidence):
        return SimpleNamespace(
            created_at=NOW,
            outputs_json={
                "findings": [
                    {
                        "case_identifier": row.identifier,
                        "evidence_items": list(evidence),
                        "cost_pnl": sum(item.get("pnl", 0) for item in evidence),
                    }
                ]
            },
        )

    decisions.order_by.return_value = [report(old), report(on_close), report(undated)]
    assert case_files.read_case_sightings(db, [row]) == {}

    decisions.order_by.return_value += [
        report(old, recent_trade),
        report(old, on_close, undated, recent),
    ]
    sighting = case_files.read_case_sightings(db, [row])[row.identifier]
    assert sighting.count == 2
    assert sighting.cost_pnl == -4
    assert sighting.latest_example == "log_recent"


@pytest.mark.parametrize("has_sightings", [False, True])
def test_stored_report_shows_known_issues_only_after_logged_sightings(has_sightings):
    fixed, declined, by_design = case(38), case(52), case(91)
    by_design.outcome = declined.outcome = "declined"
    by_design.wilson_comments = [{"body": "**This is by design.**"}]
    closed = datetime(2026, 11, 28, tzinfo=UTC)
    for row in (fixed, declined, by_design):
        row.effective_at = closed
    first = {"id": "trade_1", "pnl": -12, "observed_at": "2026-11-29T00:00:00Z"}
    latest = {"id": "trade_2", "pnl": 2.5, "observed_at": NOW.isoformat()}
    report = {"work_orders": [{"title": "Order was <delayed>"}]}
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value = [
        SimpleNamespace(
            created_at=when,
            outputs_json={"report": report, "findings": findings},
        )
        for when, findings in (
            (closed, [{"case_identifier": "AFX-52", "cost_pnl": -999}]),
            (
                datetime(2026, 11, 29, tzinfo=UTC),
                [{"case_identifier": "AFX-52", "evidence_items": [first]}],
            ),
            (
                NOW,
                [
                    {"case_identifier": "AFX-52", "evidence_items": [first, latest]},
                    {"case_identifier": "AFX-38", "evidence_items": [first]},
                    {
                        "case_identifier": "AFX-91",
                        "evidence_items": [
                            {"id": "log_by_design", "observed_at": NOW.isoformat()}
                        ],
                    },
                ],
            ),
        )
        if has_sightings or when == closed
    ]
    memory_summary = build_qa_memory_summary(
        db, CaseReadiness((fixed, declined, by_design)), (2, 3)
    )
    from agentfx.notifications.email import render_qa_memory_text

    # AFX-235: the memory summary is kept in the stored report, not emailed.
    body = render_qa_memory_text("Report", memory_summary)
    assert "2 of 3 QA-filed tickets closed as Duplicate or Canceled (67%)" in body
    assert ("Known issues seen again" in body) == has_sightings
    if has_sightings:
        assert body.index("AFX-52") < body.index("AFX-38")
        assert "declined on 2026-11-28 · 2 seen since · cost (trade P&L): -9.50" in body
        assert "latest example: 2026-12-01: Order was <delayed>" in body
        assert "trade_2" in body
        assert "by design on 2026-11-28" in body
        assert "(https://linear.app/agentfx/issue/AFX-52)" in body


def test_weekly_qa_closures_use_closure_dates_and_both_filing_labels(monkeypatch):
    def row(issue_id, state, when, labels=("agent-filed", "QA agent")):
        return {
            "id": issue_id,
            "completedAt": when if state == "Done" else None,
            "canceledAt": when if state in {"Duplicate", "Canceled"} else None,
            "state": {
                "name": state,
                "type": "completed" if state == "Done" else state.lower(),
            },
            "labels": {"nodes": [{"name": label} for label in labels]},
        }

    since = "2026-11-24T00:00:00+00:00"
    recent = "2026-11-29T12:00:00Z"
    gql = Mock(
        side_effect=[
            {
                "issues": {
                    "nodes": [
                        row("fixed", "Done", since),
                        row("dupe", "Duplicate", recent),
                    ],
                    "pageInfo": {"hasNextPage": True, "endCursor": "page-2"},
                }
            },
            {
                "issues": {
                    "nodes": [
                        row("declined", "Canceled", recent),
                        row("old", "Canceled", "2026-11-23T23:59:59Z"),
                        row("future", "Canceled", "2026-12-02T00:00:00Z"),
                        row("pe", "Canceled", recent, ("agent-filed", "PE agent")),
                        row("human", "Canceled", recent, ("QA agent",)),
                        row("open", "Ready", recent),
                    ],
                    "pageInfo": {"hasNextPage": False},
                }
            },
        ]
    )
    monkeypatch.setattr(linear_client, "_gql", gql)
    monkeypatch.setattr(linear_client, "qa_read_client", Mock())
    monkeypatch.setattr(linear_client.settings, "AGENT_LINEAR_ENABLED", True)
    assert read_weekly_qa_closures(NOW) == (2, 3)
    assert [call.args[2]["after"] for call in gql.call_args_list] == [None, "page-2"]
    assert all(call.args[2]["since"] == since for call in gql.call_args_list)


@pytest.mark.parametrize("report_type", ["divergence", "tech"])
def test_stored_report_includes_its_first_recurrence(
    evidence_db, monkeypatch, tmp_path, report_type
):
    timestamp = case_files.timestamp

    def sqlite_timestamp(value):
        if isinstance(value, datetime) and value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return timestamp(value)

    monkeypatch.setattr(case_files, "timestamp", sqlite_timestamp)
    row = case()
    row.effective_at = datetime(2026, 11, 28, tzinfo=UTC)
    readiness = CaseReadiness(cases=[row])
    result = linear_client.FilingResult(
        filed=False,
        action="skipped:explained",
        case_identifier=row.identifier,
        evidence_items=(linear_client.FindingEvidence("recent", NOW.isoformat()),),
    )
    monkeypatch.setenv("AGENT_MEMORY_ROOT", str(tmp_path))
    monkeypatch.setattr(qa, "load_case_readiness", lambda _: readiness)
    monkeypatch.setattr(qa, "prepare_case_filer", lambda *_, **__: (None, None))
    monkeypatch.setattr(qa, "read_weekly_qa_closures", lambda _: None)
    if report_type == "divergence":
        monkeypatch.setattr(qa, "_file_work_orders_to_linear", lambda **_: [result])
        monkeypatch.setattr(qa, "_snapshot_run", lambda *_, **__: {})
        monkeypatch.setattr(
            qa,
            "_call_sonnet",
            lambda _: SimpleNamespace(
                output=qa.QADivergenceReport(
                    work_orders=[qa.QAWorkOrder(title="Recurred")]
                ),
                reasoning="",
                model="sonnet",
                usd_cost=0,
                input_tokens=0,
                output_tokens=0,
                cache_read_tokens=0,
            ),
        )
        qa._write_divergence_report(db=evidence_db, run_id="r", today=NOW.date())
        path = tmp_path / "paper_divergence" / f"r_{NOW.date()}.md"
    else:
        monkeypatch.setattr(qa, "_file_tech_anomalies_to_linear", lambda **_: [result])
        monkeypatch.setattr(
            qa,
            "_call_sonnet_tech",
            lambda _: SimpleNamespace(
                output=qa.TechnicalHealthReport(
                    anomalies=[
                        qa.TechnicalAnomaly(severity="degraded", headline="Recurred")
                    ]
                ),
                reasoning="",
                model="sonnet",
                usd_cost=0,
                input_tokens=0,
                output_tokens=0,
                cache_read_tokens=0,
            ),
        )
        qa._write_tech_report(
            db=evidence_db,
            today=NOW.date(),
            snapshot={"window_hours": 24, "record_count": 100, "records": []},
        )
        path = tmp_path / "tech_health" / f"{NOW.date()}.md"
    text = path.read_text()
    assert "Known issues seen again" in text
    assert row.identifier in text.split("Known issues seen again", 1)[1]
    assert evidence_db.query(AgentDecision).count() == 1


@pytest.mark.parametrize("report_type", ["divergence", "tech"])
@pytest.mark.parametrize(
    "reason",
    [
        "Linear cannot be read: timeout",
        "Linear ticket AFX-115 has no current case file",
        "Merged PR #192 is not attached to AFX-115",
    ],
)
def test_report_analyses_and_logs_when_case_filing_is_disabled(
    monkeypatch, tmp_path, report_type, reason
):
    monkeypatch.setenv("AGENT_MEMORY_ROOT", str(tmp_path))
    monkeypatch.setattr(
        qa, "load_case_readiness", lambda _: CaseReadiness(reason=reason)
    )
    file_finding = Mock()
    monkeypatch.setattr(linear_client, "file_case_finding", file_finding)
    recorded = Mock()
    monkeypatch.setattr(qa, "record_decision", recorded)
    send = Mock()
    monkeypatch.setattr("agentfx.notifications.email.send_agent_message", send)
    db = MagicMock()
    reply = SimpleNamespace(
        reasoning="test",
        model="sonnet",
        usd_cost=0,
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=0,
    )
    if report_type == "divergence":
        reply.output = qa.QADivergenceReport(
            headline="Observed",
            work_orders=[
                qa.QAWorkOrder(
                    title="Check trade", evidence_ids=["trade_1", "trade_exit_trade_1"]
                )
            ],
        )
        analysis = Mock(return_value=reply)
        monkeypatch.setattr(qa, "_call_sonnet", analysis)
        monkeypatch.setattr(
            qa,
            "_snapshot_run",
            lambda *_, **__: {
                "trades_recent": [
                    {
                        "id": "trade_1",
                        "entry_time": "2026-11-29T00:00:00Z",
                        "exit_evidence_id": "trade_exit_trade_1",
                        "exit_time": "2026-11-30T00:00:00Z",
                        "pnl": -5.0,
                    }
                ],
            },
        )
        qa._write_divergence_report(db=db, run_id="r", today=NOW.date())
    else:
        reply.output = qa.TechnicalHealthReport(
            headline="Observed",
            anomalies=[
                qa.TechnicalAnomaly(
                    severity="critical",
                    headline="Check error",
                    evidence_ids=["log_1"],
                )
            ],
        )
        analysis = Mock(return_value=reply)
        monkeypatch.setattr(qa, "_call_sonnet_tech", analysis)
        qa._write_tech_report(
            db=db,
            today=NOW.date(),
            snapshot={
                "record_count": 100,
                "window_hours": 24,
                "records": [{"id": "log_1", "ts": "2026-11-29T00:00:00Z"}],
            },
        )
    analysis.assert_called_once()
    file_finding.assert_not_called()
    outputs = recorded.call_args.args[1].outputs
    assert outputs["filing_disabled_reason"] == reason
    assert outputs["findings"][0]["reason"] == reason
    assert outputs["findings"][0]["verdict"] == "unverified"
    assert (
        outputs["findings"][0]["evidence_items"][0]["observed_at"]
        == "2026-11-29T00:00:00Z"
    )
    if report_type == "divergence":
        assert outputs["findings"][0]["cost_pnl"] == -5.0
    # AFX-235: reports are stored; the QA digest is the only routine email.
    send.assert_not_called()


@pytest.mark.parametrize(
    ("key", "value"), [("run_ids", RUN), ("genome_ids", GENOME), ("files", FILE)]
)
def test_over_limit_recall_unions_exact_matches_links_and_model_choices(
    monkeypatch, key, value
):
    exact = case(115, identifiers={key: [value]}, duplicate="AFX-116")
    duplicate_target = case(116, related=("AFX-117",))
    related = case(117)
    model = case(118, related=("AFX-119",))
    model_related = case(119)
    unrelated = case(120)
    cases = (exact, duplicate_target, related, model, model_related, unrelated)
    observation = case_recall.Observation(0, "An observed issue", (), {key: [value]})
    monkeypatch.setattr(case_recall.settings, "AGENT_QA_MEMORY_MAX_TOKENS", 1)
    monkeypatch.setattr(case_recall.llm, "count_input_tokens", lambda *_: 2)
    monkeypatch.setattr(case_recall, "record_decision", Mock())
    answers = iter(
        [
            case_recall.CaseSelection(identifiers=[model.identifier]),
            case_recall.VerdictBatch(
                verdicts=[
                    case_recall.ObservationVerdict(
                        observation_index=0,
                        verdict="explained",
                        case_identifier=exact.identifier,
                        related_case_identifiers=[],
                        evidence_items=[],
                    )
                ]
            ),
        ]
    )
    call = Mock(
        side_effect=lambda **_: SimpleNamespace(
            output=next(answers),
            model="sonnet",
            input_tokens=1,
            output_tokens=1,
            cache_read_tokens=0,
            usd_cost=0,
        )
    )
    monkeypatch.setattr(case_recall.llm, "structured_call", call)
    fake_filing = Mock(return_value=linear_client.FilingResult(filed=False))
    monkeypatch.setattr(linear_client, "file_case_finding", fake_filing)
    filer, reason = case_recall.prepare_case_filer(
        MagicMock(), CaseReadiness(cases), [observation], key="qa"
    )
    assert not reason
    index_prompt, judgment_prompt = [c.kwargs["system"] for c in call.call_args_list]
    assert all(c.identifier in index_prompt for c in cases)
    assert all(c.identifier in judgment_prompt for c in cases[:-1])
    assert unrelated.identifier not in judgment_prompt
    assert "Exact decision from Wilson." in judgment_prompt
    assert "Exact last comment.\\nLine two." in judgment_prompt
    assert all(
        c.kwargs["user"].startswith("Observations:")
        and exact.identifier not in c.kwargs["user"]
        for c in call.call_args_list
    )
    filer(
        linear_client.FindingSpec(
            fingerprint="qa:recall",
            title="Observed",
            body="Evidence",
            source_label="QA agent",
            type_label="Bug",
            area_label="Agent fleet",
        ),
        0,
    )
    assert fake_filing.call_args.kwargs["case"].identifier == exact.identifier


@pytest.mark.parametrize("action", ["created", "skipped:relation_incomplete"])
def test_batch_tracks_a_new_ticket_before_linear_search_can_find_it(
    monkeypatch, action
):
    observations = [
        case_recall.Observation(index, "A new observation", (), {})
        for index in range(2)
    ]
    monkeypatch.setattr(case_recall.llm, "count_input_tokens", lambda *_: 1)
    monkeypatch.setattr(case_recall, "_record_call", Mock())
    monkeypatch.setattr(
        case_recall.llm,
        "structured_call",
        Mock(
            return_value=SimpleNamespace(
                output=case_recall.VerdictBatch(
                    verdicts=[
                        case_recall.ObservationVerdict(
                            observation_index=index,
                            verdict="new",
                            case_identifier=None,
                            related_case_identifiers=[],
                            evidence_items=[],
                        )
                        for index in range(2)
                    ]
                )
            )
        ),
    )
    filing = Mock(
        side_effect=[
            linear_client.FilingResult(
                filed=True, action=action, issue_id="fresh", identifier="AFX-120"
            ),
            linear_client.FilingResult(filed=False, action="skipped:no_new_evidence"),
        ]
    )
    monkeypatch.setattr(linear_client, "file_case_finding", filing)
    filer, reason = case_recall.prepare_case_filer(
        MagicMock(),
        CaseReadiness((case(),)),
        observations,
        key="qa_batch",
    )
    assert not reason
    spec = linear_client.FindingSpec(
        fingerprint="same-problem",
        title="Finding",
        body="Evidence",
        source_label="QA agent",
        type_label="Bug",
        area_label="Agent fleet",
    )

    assert filer(spec, 0).filed
    assert not filer(spec, 1).filed
    assert filing.call_args_list[0].kwargs["case"] is None
    assert filing.call_args_list[1].kwargs["case"] == linear_client.CaseLink(
        "fresh", "AFX-120"
    )


def _llm_reply(output, *, skipped_reason=None):
    return SimpleNamespace(
        output=output,
        skipped_reason=skipped_reason,
        model="claude-sonnet-5",
        input_tokens=1,
        output_tokens=1,
        cache_read_tokens=0,
        usd_cost=0,
    )


def _verdicts(*names):
    return case_recall.VerdictBatch(
        verdicts=[
            case_recall.ObservationVerdict(
                observation_index=index,
                verdict="known_open" if name else "new",
                case_identifier=name,
                related_case_identifiers=[],
                evidence_items=[],
            )
            for index, name in enumerate(names)
        ]
    )


SPEC = linear_client.FindingSpec(
    fingerprint="qa:afx-228",
    title="Observed",
    body="Evidence",
    source_label="QA agent",
    type_label="Bug",
    area_label="Agent fleet",
)


def test_cut_off_case_selection_still_judges_and_files(monkeypatch):
    # AFX-228, staging 2026-12-09 00:16: the selection answer hit max_tokens
    # with only a thinking block, and every work order in the run was skipped.
    matched = case(115, identifiers={"run_ids": [RUN]})
    cases = (matched, *(case(n) for n in range(116, 120)))
    observation = case_recall.Observation(0, "Finding", (), {"run_ids": [RUN]})
    monkeypatch.setattr(case_recall.settings, "AGENT_QA_MEMORY_MAX_TOKENS", 1)
    monkeypatch.setattr(case_recall.llm, "count_input_tokens", lambda *_: 2)
    monkeypatch.setattr(case_recall, "record_decision", Mock())
    replies = iter(
        [
            _llm_reply(None, skipped_reason="max_tokens"),
            _llm_reply(_verdicts(matched.identifier)),
        ]
    )
    call = Mock(side_effect=lambda **_: next(replies))
    monkeypatch.setattr(case_recall.llm, "structured_call", call)
    filing = Mock(
        return_value=linear_client.FilingResult(filed=True, action="commented")
    )
    monkeypatch.setattr(linear_client, "file_case_finding", filing)

    filer, reason = case_recall.prepare_case_filer(
        MagicMock(), CaseReadiness(cases), [observation], key="qa"
    )

    assert not reason
    assert filer(SPEC, 0).action == "commented"
    assert filing.call_args.kwargs["case"].identifier == matched.identifier
    selection, judgment = call.call_args_list
    assert selection.kwargs["max_tokens"] >= 16_384
    assert judgment.kwargs["max_tokens"] >= 16_384
    assert "AFX-116" not in judgment.kwargs["system"]


def test_judgment_never_sends_more_case_text_than_the_budget(monkeypatch):
    # AFX-228, staging 2026-12-08 20:06: following links pulled in nearly all
    # 219 cases and the judgment prompt was 1,155,287 tokens (limit 1,000,000).
    per_case = 5_300
    cases = tuple(
        case(n, related=(f"AFX-{n + 1}",) if n < 318 else ()) for n in range(100, 319)
    )
    chosen = "AFX-200"
    observation = case_recall.Observation(0, "Finding", (), {})

    def count(_model, text):
        return per_case * text.count('"issue_id"') + 1

    monkeypatch.setattr(case_recall.settings, "AGENT_QA_MEMORY_MAX_TOKENS", 50_000)
    monkeypatch.setattr(case_recall.llm, "count_input_tokens", count)
    monkeypatch.setattr(case_recall, "record_decision", Mock())
    replies = iter(
        [
            _llm_reply(case_recall.CaseSelection(identifiers=[chosen])),
            _llm_reply(_verdicts(chosen)),
        ]
    )
    call = Mock(side_effect=lambda **_: next(replies))
    monkeypatch.setattr(case_recall.llm, "structured_call", call)
    monkeypatch.setattr(
        linear_client,
        "file_case_finding",
        Mock(return_value=linear_client.FilingResult(filed=True, action="commented")),
    )

    filer, reason = case_recall.prepare_case_filer(
        MagicMock(), CaseReadiness(cases), [observation], key="qa"
    )

    assert not reason
    prompt = call.call_args_list[1].kwargs["system"]
    sent = {c.identifier for c in cases if f'"issue_id":"{c.issue_id}"' in prompt}
    assert count(None, prompt) <= case_recall.JUDGMENT_CASE_TOKEN_BUDGET
    # The chosen case and its nearest links are kept: 200 ± 18 links.
    assert sent == {f"AFX-{n}" for n in range(182, 219)}
    assert filer(SPEC, 0).action == "commented"


def test_relevant_cases_are_ranked_by_how_directly_they_were_found():
    both = case(115, identifiers={"files": [FILE]}, related=("AFX-119",))
    chosen_only = case(116)
    matched_new = case(117, identifiers={"files": [FILE]})
    matched_new.linear_updated_at = datetime(2026, 12, 5, tzinfo=UTC)
    linked = case(119, related=("AFX-120",))
    two_links = case(120)
    unrelated = case(121)
    cases = (two_links, linked, unrelated, matched_new, chosen_only, both)
    observation = case_recall.Observation(0, "Finding", (), {"files": [FILE]})

    ranked = case_recall.select_cases(
        cases, [observation], [both.identifier, chosen_only.identifier]
    )

    assert [c.identifier for c in ranked] == [
        "AFX-115",
        "AFX-117",
        "AFX-116",
        "AFX-119",
        "AFX-120",
    ]


def _failing_lookup(db, monkeypatch, send):
    monkeypatch.setattr(case_recall.llm, "count_input_tokens", lambda *_: 1)
    monkeypatch.setattr(
        case_recall.llm,
        "structured_call",
        Mock(return_value=_llm_reply(None, skipped_reason="max_tokens")),
    )
    monkeypatch.setattr("agentfx.notifications.email.send_agent_message", send)
    filer, reason = case_recall.prepare_case_filer(
        db,
        CaseReadiness((case(),)),
        [case_recall.Observation(0, "Finding", (), {})],
        key="qa",
    )
    return filer, reason


@pytest.mark.parametrize(
    ("earlier", "notified"),
    [
        ((True, True), True),
        ((True,), False),
        ((True, True, True), False),
        ((True, True, False, True), True),
    ],
)
def test_consecutive_failed_lookups_notify_wilson_once(monkeypatch, earlier, notified):
    engine = create_engine("sqlite://")
    AgentDecision.__table__.create(engine)
    send = Mock(return_value=True)
    with Session(engine) as db:
        # Most recent first.
        for age, failed in enumerate(earlier, start=1):
            db.add(
                AgentDecision(
                    id=f"earlier-{age}",
                    agent_role="QA",
                    action="case_lookup",
                    decision_key=f"case_lookup:{age}",
                    outputs_json={"failed": failed, "reason": ""},
                    created_at=datetime(2020, 1, 28 - age, tzinfo=UTC),
                )
            )
        db.flush()
        filer, reason = _failing_lookup(db, monkeypatch, send)

    assert reason == (
        "QA's memory check failed: the model's answer was cut off before it "
        "was complete."
    )
    assert filer(SPEC, 0).reason == reason
    assert send.called is notified
    if notified:
        notice = send.call_args.kwargs
        assert "3 runs in a row" in notice["subject"]
        assert reason in notice["body"]


def test_failure_streak_check_errors_do_not_hide_the_lookup_reason(monkeypatch):
    db = MagicMock()
    db.query.side_effect = RuntimeError("database unavailable")
    send = Mock()
    filer, reason = _failing_lookup(db, monkeypatch, send)
    assert reason.startswith("QA's memory check failed:")
    assert filer(SPEC, 0).reason == reason
    send.assert_not_called()
