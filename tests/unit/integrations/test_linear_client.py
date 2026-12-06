"""Unit tests for `integrations.linear_client` (AFX-11).

The GraphQL transport is mocked — these are tests for our dedupe /
cap / flag logic, not for Linear's API shape. We assert on the
calls that would have gone out, and on the FilingResult we hand
back to the caller.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from agentfx.integrations import linear_client

pytestmark = pytest.mark.unit


def _spec(**overrides) -> linear_client.FindingSpec:
    defaults = dict(
        fingerprint="qa:test:abc",
        title="Fix duplicate order submits",
        body="## Spec\n\nSome details.",
        source_label="QA agent",
        type_label="Bug",
        area_label="Paper runner",
        risk_label="Normal",
    )
    defaults.update(overrides)
    return linear_client.FindingSpec(**defaults)


def _enable(monkeypatch, *, stub_closed=True):
    monkeypatch.setattr(linear_client.settings, "AGENT_LINEAR_ENABLED", True)
    monkeypatch.setattr(linear_client.settings, "LINEAR_QA_CLIENT_ID", "qa-id")
    monkeypatch.setattr(linear_client.settings, "LINEAR_QA_CLIENT_SECRET", "qa-secret")
    monkeypatch.setattr(
        linear_client.linear_agent_api, "get_qa_token", lambda **_kw: ("qa-token", "")
    )
    monkeypatch.setattr(linear_client.settings, "AGENT_LINEAR_TEAM_KEY", "AFX")
    monkeypatch.setattr(linear_client.settings, "AGENT_LINEAR_DAILY_CAP_PER_AGENT", 5)
    if stub_closed:
        monkeypatch.setattr(
            linear_client, "_search_closed_by_fingerprint", lambda *_: []
        )


# ─────────────────────────────────────────────────────────────────────
# Flag + token short-circuits
# ─────────────────────────────────────────────────────────────────────


class TestShortCircuits:
    def test_flag_off_skips_without_any_graphql(self, monkeypatch):
        monkeypatch.setattr(linear_client.settings, "AGENT_LINEAR_ENABLED", False)
        with patch.object(linear_client, "_build_client") as build:
            result = linear_client.file_finding(_spec())
        assert result.filed is False
        assert result.action == "skipped:flag_off"
        build.assert_not_called()

    def test_no_qa_credentials_skips(self, monkeypatch):
        monkeypatch.setattr(linear_client.settings, "AGENT_LINEAR_ENABLED", True)
        monkeypatch.setattr(linear_client.settings, "LINEAR_QA_CLIENT_ID", "")
        monkeypatch.setattr(linear_client.settings, "LINEAR_QA_CLIENT_SECRET", "")
        with patch.object(linear_client, "_build_client") as build:
            result = linear_client.file_finding(_spec())
        assert result.filed is False
        assert result.action == "skipped:no_credentials"
        build.assert_not_called()


# ─────────────────────────────────────────────────────────────────────
# Dedupe path
# ─────────────────────────────────────────────────────────────────────


class TestDedupe:
    def _mock_open_history(self, monkeypatch, existing):
        existing.update(
            description="", state={"type": "started", "name": "In Progress"}
        )
        monkeypatch.setattr(linear_client, "_read_comments", lambda *_: [])
        monkeypatch.setattr(linear_client, "_fetch_issue", lambda *_: existing)

    def test_existing_open_issue_gets_a_comment(self, monkeypatch):
        _enable(monkeypatch)
        existing = {
            "id": "uuid-123",
            "identifier": "AFX-99",
            "url": "https://linear.app/agentfx/issue/AFX-99",
        }
        self._mock_open_history(monkeypatch, existing)
        with (
            patch.object(linear_client, "_build_client", return_value=MagicMock()),
            patch.object(
                linear_client, "_search_open_by_fingerprint", return_value=existing
            ),
            patch.object(linear_client, "_add_comment", return_value=True) as add,
            patch.object(linear_client, "_create_triage_issue") as create,
        ):
            result = linear_client.file_finding(
                _spec(
                    evidence_items=(linear_client.FindingEvidence("trade_20", None),),
                )
            )
        assert result.filed is True
        assert result.action == "commented"
        assert result.identifier == "AFX-99"
        create.assert_not_called()
        add.assert_called_once()

    def test_dedupe_comment_failure_returns_unfiled(self, monkeypatch):
        _enable(monkeypatch)
        existing = {"id": "u", "identifier": "AFX-5", "url": "u"}
        self._mock_open_history(monkeypatch, existing)
        with (
            patch.object(linear_client, "_build_client", return_value=MagicMock()),
            patch.object(
                linear_client, "_search_open_by_fingerprint", return_value=existing
            ),
            patch.object(linear_client, "_add_comment", return_value=False),
            patch.object(linear_client, "_create_triage_issue") as create,
        ):
            result = linear_client.file_finding(
                _spec(
                    evidence_items=(linear_client.FindingEvidence("trade_20", None),),
                )
            )
        # When the comment path fails, we don't fall through to create — that
        # would file a duplicate issue. Caller sees unfiled + an identifier
        # so it can route the finding back to email if needed.
        assert result.filed is False
        assert "dedupe_comment_failed" in result.action
        create.assert_not_called()

    def test_open_match_comments_with_only_the_new_evidence(self, monkeypatch):
        _enable(monkeypatch)
        existing = {"id": "u", "identifier": "AFX-5", "url": "u"}
        self._mock_open_history(monkeypatch, existing)
        evidence = "Paper run: `run_new`\n\nTwo orders opened for a single signal."
        spec = _spec(
            evidence=evidence,
            body="## Proposed fix\n\nGuard order dispatch.",
            evidence_items=(linear_client.FindingEvidence("trade_new", None),),
        )
        with (
            patch.object(linear_client, "_build_client"),
            patch.object(
                linear_client, "_search_open_by_fingerprint", return_value=existing
            ),
            patch.object(linear_client, "_add_comment", return_value=True) as add,
        ):
            result = linear_client.file_finding(spec)
        assert result.action == "commented"
        assert add.call_args.kwargs["issue_id"] == "u"
        assert (
            add.call_args.kwargs["body"]
            == f"{evidence}\n\n**Evidence IDs:** `trade_new`"
        )


# ─────────────────────────────────────────────────────────────────────
# Cap
# ─────────────────────────────────────────────────────────────────────


class TestCap:
    def test_cap_hit_skips_create(self, monkeypatch):
        _enable(monkeypatch)
        monkeypatch.setattr(
            linear_client.settings, "AGENT_LINEAR_DAILY_CAP_PER_AGENT", 2
        )
        with (
            patch.object(linear_client, "_build_client", return_value=MagicMock()),
            patch.object(
                linear_client, "_search_open_by_fingerprint", return_value=None
            ),
            patch.object(linear_client, "_count_files_today", return_value=2),
            patch.object(linear_client, "_create_triage_issue") as create,
        ):
            result = linear_client.file_finding(_spec())
        assert result.filed is False
        assert result.action == "skipped:cap_hit"
        create.assert_not_called()

    def test_cap_count_failure_defaults_to_zero_and_still_files(self, monkeypatch):
        """If we can't count today's files (transient network), don't
        block the new filing — the dedupe path still prevents true
        duplicates."""
        _enable(monkeypatch)
        with (
            patch.object(linear_client, "_build_client", return_value=MagicMock()),
            patch.object(
                linear_client, "_search_open_by_fingerprint", return_value=None
            ),
            patch.object(
                linear_client,
                "_count_files_today",
                side_effect=RuntimeError("boom"),
            ),
            patch.object(
                linear_client,
                "_create_triage_issue",
                return_value={
                    "id": "uuid-new",
                    "identifier": "AFX-100",
                    "url": "u",
                },
            ),
        ):
            result = linear_client.file_finding(_spec())
        assert result.filed is True
        assert result.action == "created"


# ─────────────────────────────────────────────────────────────────────
# Create path
# ─────────────────────────────────────────────────────────────────────


class TestCreate:
    def test_happy_path_returns_created(self, monkeypatch):
        _enable(monkeypatch)
        with (
            patch.object(linear_client, "_build_client", return_value=MagicMock()),
            patch.object(
                linear_client, "_search_open_by_fingerprint", return_value=None
            ),
            patch.object(linear_client, "_count_files_today", return_value=1),
            patch.object(
                linear_client,
                "_create_triage_issue",
                return_value={
                    "id": "uuid-new",
                    "identifier": "AFX-200",
                    "url": "https://linear.app/agentfx/issue/AFX-200",
                },
            ) as create,
        ):
            result = linear_client.file_finding(_spec())
        assert result.filed is True
        assert result.action == "created"
        assert result.identifier == "AFX-200"
        create.assert_called_once()

    def test_create_failure_returns_unfiled(self, monkeypatch):
        _enable(monkeypatch)
        with (
            patch.object(linear_client, "_build_client", return_value=MagicMock()),
            patch.object(
                linear_client, "_search_open_by_fingerprint", return_value=None
            ),
            patch.object(linear_client, "_count_files_today", return_value=0),
            patch.object(linear_client, "_create_triage_issue", return_value=None),
        ):
            result = linear_client.file_finding(_spec())
        assert result.filed is False
        assert result.action == "skipped:create_failed"

    def test_create_exception_never_propagates(self, monkeypatch):
        _enable(monkeypatch)
        with (
            patch.object(linear_client, "_build_client", return_value=MagicMock()),
            patch.object(
                linear_client, "_search_open_by_fingerprint", return_value=None
            ),
            patch.object(linear_client, "_count_files_today", return_value=0),
            patch.object(
                linear_client,
                "_create_triage_issue",
                side_effect=RuntimeError("500"),
            ),
        ):
            result = linear_client.file_finding(_spec())
        # Never raises — fleet code depends on this contract.
        assert result.filed is False
        assert result.action == "skipped:create_failed"


# ─────────────────────────────────────────────────────────────────────
# Rendering
# ─────────────────────────────────────────────────────────────────────


class TestRendering:
    def test_body_includes_fingerprint_marker(self):
        spec = _spec(fingerprint="qa:test:xyz", body="Some evidence.")
        rendered = linear_client._render_body_with_fingerprint(
            spec, now=datetime(2026, 10, 26, 10, 0, tzinfo=UTC)
        )
        assert "**Fingerprint:**" in rendered
        assert "qa:test:xyz" in rendered
        assert "QA agent" in rendered
        assert "2026-10-26" in rendered

    def test_dedupe_comment_includes_evidence_and_fingerprint(self):
        spec = _spec(fingerprint="qa:test:xyz", body="Saw it again.")
        rendered = linear_client._render_dedupe_comment(
            spec, now=datetime(2026, 10, 26, 10, 0, tzinfo=UTC)
        )
        assert "QA agent saw this again" in rendered
        assert "Saw it again." in rendered
        assert "qa:test:xyz" in rendered

    def test_search_marker_is_substring_of_rendered_body(self):
        """AFX-76 pin: the string `_search_open_by_fingerprint` sends to
        Linear's `description: { contains }` filter MUST be a substring
        of what `_render_body_with_fingerprint` actually writes.

        Between 2026-10-27 and 2026-11-03 the two drifted (search string
        had no backticks, rendering wrapped the fingerprint in backticks),
        and the dedupe filter never matched a real duplicate. The QA
        agent re-filed the same findings on every scan (12 duplicate
        tickets across 3 real findings). This test closes that gap.
        """
        fingerprint = "qa:test:paper_runner"
        spec = _spec(fingerprint=fingerprint)
        body = linear_client._render_body_with_fingerprint(
            spec, now=datetime(2026, 11, 3, 11, 46, tzinfo=UTC)
        )
        # Mirror the exact construction `_search_open_by_fingerprint`
        # uses — if either side changes shape without the other, this
        # fails and the operator sees the drift before Linear does.
        search_marker = f"{linear_client._FINGERPRINT_MARKER} `{fingerprint}`"
        assert search_marker in body, (
            f"Search marker {search_marker!r} not found in rendered body — "
            "dedupe would fail against this issue in Linear."
        )

    def test_daily_cap_defaults_to_5_on_bad_settings(self, monkeypatch):
        monkeypatch.setattr(
            linear_client.settings, "AGENT_LINEAR_DAILY_CAP_PER_AGENT", "oops"
        )
        assert linear_client._daily_cap_per_agent() == 5

    def test_daily_cap_zero_is_respected(self, monkeypatch):
        monkeypatch.setattr(
            linear_client.settings, "AGENT_LINEAR_DAILY_CAP_PER_AGENT", 0
        )
        # 0 means "no filing today" — getattr-or default must not clobber.
        assert linear_client._daily_cap_per_agent() == 0


class TestGqlErrorSurfacing:
    """`_gql` must surface Linear's GraphQL error body on HTTP 400 —
    not just "Bad Request". Linear uses 400 for schema violations
    + complexity-gate rejections (seen 2026-10-27 as "Query too
    complex. Complexity: 15055")."""

    def _mk_client_with_response(self, status_code, json_body):
        """Build a mocked requests.Session returning the given status
        + body on `.post()`."""
        session = MagicMock()
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = json_body
        import requests

        if status_code >= 400:

            def _raise():
                err = requests.exceptions.HTTPError(
                    f"{status_code} Client Error: Bad Request"
                )
                raise err

            resp.raise_for_status.side_effect = _raise
        session.post.return_value = resp
        return session

    def test_graphql_error_on_400_surfaces_user_message(self):
        """A 400 with a GraphQL error body should raise with the
        actual message visible (not just HTTP 400)."""
        client = self._mk_client_with_response(
            400,
            {
                "errors": [
                    {
                        "message": "Query too complex",
                        "extensions": {
                            "userPresentableMessage": "Complexity: 15055. Maximum: 10000"
                        },
                    }
                ]
            },
        )
        with pytest.raises(RuntimeError) as exc_info:
            linear_client._gql(client, "query X { a }", {})
        # The real error message must appear in the exception string
        # — otherwise Railway log review shows just "HTTPError 400"
        # and we lose 15 min debugging.
        assert "Query too complex" in str(exc_info.value)
        assert "status=400" in str(exc_info.value)

    def test_200_with_graphql_errors_still_raises(self):
        """GraphQL errors on a 200 (Linear's older behaviour) still raise."""
        client = self._mk_client_with_response(
            200, {"errors": [{"message": "field not found"}]}
        )
        with pytest.raises(RuntimeError) as exc_info:
            linear_client._gql(client, "query X { a }", {})
        assert "field not found" in str(exc_info.value)

    def test_200_with_data_returns_data(self):
        client = self._mk_client_with_response(200, {"data": {"team": {"id": "x"}}})
        result = linear_client._gql(client, "query X { a }", {})
        assert result == {"team": {"id": "x"}}

    def test_400_without_graphql_body_falls_through_to_http_error(self):
        """If the body isn't JSON or has no `errors`, `raise_for_status`
        still runs and raises an HTTPError — don't swallow silently."""
        import requests

        session = MagicMock()
        resp = MagicMock()
        resp.status_code = 400
        resp.json.side_effect = ValueError("not json")
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError(
            "400 Bad Request"
        )
        session.post.return_value = resp
        with pytest.raises(requests.exceptions.HTTPError):
            linear_client._gql(session, "query X { a }", {})


# ─────────────────────────────────────────────────────────────────────
# Evidence-gated filing (AFX-200)
# ─────────────────────────────────────────────────────────────────────


def _issue(identifier, state_type, state_name, **fields):
    return {
        "id": identifier,
        "identifier": identifier,
        "url": f"https://linear.app/agentfx/issue/{identifier}",
        "description": "",
        "state": {"type": state_type, "name": state_name},
        **fields,
    }


def _page(nodes, *, cursor=None):
    return {
        "nodes": nodes,
        "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
    }


class _FindingLinear:
    def __init__(self):
        self.open_matches = []
        self.closed_matches = []
        self.issues = {}
        self.comments = {}
        self.duplicates = {}
        self.writes = []
        self.fail_query = None

    def __call__(self, _client, query, variables):
        if self.fail_query and self.fail_query in query:
            raise RuntimeError("Linear unavailable")
        if "query SearchByFingerprint" in query:
            matches = self.open_matches if "nin:" in query else self.closed_matches
            return {"issues": _page(matches)}
        if "query ReadIssue" in query:
            issue = self.issues.get(variables["id"])
            return {"issues": {"nodes": [issue] if issue else []}}
        if "query IssueRelations" in query:
            target = self.duplicates.get(variables["id"])
            return {
                "issue": {
                    "relations": _page(
                        [{"type": "duplicate", "relatedIssue": {"id": target}}]
                        if target
                        else []
                    )
                }
            }
        if "query IssueEvidence" in query:
            comments = self.comments.get(variables["id"], [])
            if comments and not variables["after"]:
                return {"issue": {"comments": _page([], cursor="page-two")}}
            return {"issue": {"comments": _page(comments)}}
        if "query CountToday" in query:
            return {"issues": {"nodes": []}}
        if "query TriageState" in query:
            return {"team": {"states": {"nodes": [{"id": "triage"}]}}}
        if "mutation CreateTriage" in query:
            args = variables["input"]
            self.writes.append(("issueCreate", args))
            issue = _issue(
                "AFX-201", "triage", "Triage", description=args["description"]
            )
            issue["id"] = args["id"]
            self.issues[issue["id"]] = issue
            return {"issueCreate": {"success": True, "issue": issue}}
        if "mutation AddComment" in query:
            args = variables["input"]
            self.writes.append(("commentCreate", args))
            self.comments.setdefault(args["issueId"], []).append(args)
            return {"commentCreate": {"success": True}}
        self.writes.append(("unexpected", query))
        raise AssertionError(query)


class TestEvidenceGates:
    @pytest.fixture
    def linear(self, monkeypatch):
        _enable(monkeypatch, stub_closed=False)
        monkeypatch.setattr(
            linear_client.linear_agent_api, "get_app_token", lambda: ("pe-token", "")
        )
        linear = _FindingLinear()
        monkeypatch.setattr(linear_client, "_gql", linear)
        monkeypatch.setattr(
            linear_client, "_resolve_team_and_labels", lambda *_, **__: ("team", [])
        )
        return linear

    @pytest.mark.parametrize("actor", ["qa", "pe"])
    @pytest.mark.parametrize(
        "state_type,state_name,expected",
        [
            ("completed", "Done", "skipped:explained"),
            ("canceled", "Canceled", "skipped:declined"),
            ("canceled", "Duplicate", "skipped:unresolved_match"),
            (None, "Unknown", "skipped:unresolved_match"),
        ],
    )
    def test_closed_match_is_never_changed(
        self, linear, actor, state_type, state_name, expected
    ):
        old = _issue(
            "AFX-115", state_type, state_name, completedAt="2026-11-28T00:00:00Z"
        )
        linear.closed_matches.append(old)
        linear.issues[old["id"]] = old
        evidence = (
            linear_client.FindingEvidence("trade_20", "2026-11-20T00:00:00Z"),
            linear_client.FindingEvidence("trade_25", "2026-11-25T00:00:00Z"),
            linear_client.FindingEvidence("trade_equal", "2026-11-28T01:00:00+01:00"),
            linear_client.FindingEvidence("old_genome", None),
        )

        result = linear_client.file_finding(_spec(evidence_items=evidence), actor=actor)

        assert result.action == expected
        assert result.matched_identifier == "AFX-115"
        assert result.evidence_items == evidence
        assert linear.writes == []

    @pytest.mark.parametrize("via_duplicate", [False, True])
    def test_recurrence_is_new_linked_triage_once(self, linear, via_duplicate):
        canonical = _issue(
            "AFX-115", "completed", "Done", completedAt="2026-11-28T00:00:00Z"
        )
        oldest = _issue(
            "AFX-42", "completed", "Done", completedAt="2026-11-19T00:00:00Z"
        )
        duplicate = _issue("AFX-49", "canceled", "Duplicate")
        earlier_duplicate = _issue("AFX-52", "canceled", "Canceled")
        linear.issues.update(
            {
                issue["id"]: issue
                for issue in (canonical, oldest, duplicate, earlier_duplicate)
            }
        )
        if via_duplicate:
            linear.duplicates = {"AFX-49": "AFX-52", "AFX-52": "AFX-115"}
            linear.closed_matches = [duplicate]
            other = earlier_duplicate
        else:
            linear.closed_matches = [oldest, canonical]
            other = oldest
        spec = _spec(
            evidence_items=(
                linear_client.FindingEvidence("trade_new", "2026-11-28T00:00:01Z"),
            )
        )

        result = linear_client.file_finding(spec)
        again = linear_client.file_finding(spec)
        assert result.action == "created"
        assert result.identifier == "AFX-201"
        assert result.matched_identifier == "AFX-115"
        assert again.action == "skipped:recurrence_exists"
        assert [name for name, _ in linear.writes] == ["issueCreate"]
        args = linear.writes[0][1]
        assert args["stateId"] == "triage"
        assert (
            f"**Recurrence of:** [{canonical['identifier']}]({canonical['url']})"
            in args["description"]
        )
        assert f"[{other['identifier']}]({other['url']})" in args["description"]
        assert "trade_new" in args["description"]

        # Re-closing the original case must not fork a second recurrence.
        canonical["completedAt"] = "2026-11-29T00:00:00Z"
        later = _spec(
            evidence_items=(
                linear_client.FindingEvidence("trade_later", "2026-11-30T00:00:00Z"),
            ),
        )
        assert linear_client.file_finding(later).action == "skipped:recurrence_exists"
        assert len(linear.writes) == 1

        first_recurrence = linear.issues[args["id"]]
        first_recurrence.update(
            state={"type": "completed", "name": "Done"},
            completedAt="2026-11-29T12:00:00Z",
        )
        next_result = linear_client.file_finding(later)
        assert next_result.action == "created"
        assert next_result.matched_identifier == "AFX-201"
        assert [name for name, _ in linear.writes] == ["issueCreate", "issueCreate"]
        assert "**Recurrence of:** [AFX-201]" in linear.writes[1][1]["description"]

    @pytest.mark.parametrize("target", ["missing", "AFX-49"])
    def test_broken_duplicate_link_cannot_file(self, linear, target):
        duplicate = _issue("AFX-49", "canceled", "Duplicate")
        linear.closed_matches = [duplicate]
        linear.issues["AFX-49"] = duplicate
        linear.duplicates["AFX-49"] = target
        result = linear_client.file_finding(_spec())
        assert result.action == "skipped:unresolved_match"
        assert not linear.writes

    def test_declined_match_is_never_filed_even_with_new_evidence(self, linear):
        declined = _issue(
            "AFX-52", "canceled", "Canceled", canceledAt="2026-11-28T00:00:00Z"
        )
        linear.closed_matches = [declined]
        linear.issues["AFX-52"] = declined
        new = linear_client.FindingEvidence("trade_new", "2026-11-30T00:00:00Z")
        result = linear_client.file_finding(_spec(evidence_items=(new,)))
        assert result.action == "skipped:declined"
        assert not linear.writes

    def test_open_issue_never_repeats_evidence_and_comments_once_per_utc_day(
        self, linear
    ):
        issue = _issue(
            "AFX-51", "started", "In Progress", description="Cited: trade_20"
        )
        linear.open_matches = [issue]
        linear.issues["AFX-51"] = issue
        linear.comments["AFX-51"] = [{"id": "comment", "body": "Cited: trade_25"}]
        now = datetime(2026, 11, 30, tzinfo=UTC)
        old_ids = (
            linear_client.FindingEvidence("trade_20", None),
            linear_client.FindingEvidence("trade_25", None),
        )
        spec = _spec(evidence_items=old_ids)
        assert (
            linear_client.file_finding(spec, now=now).action
            == "skipped:no_new_evidence"
        )
        assert linear.writes == []
        result = linear_client.file_finding(
            _spec(
                evidence_items=(
                    *old_ids,
                    linear_client.FindingEvidence("trade_251", None),
                ),
                evidence="old trade_25 narrative",
            ),
            now=now,
        )
        assert result.action == "commented"
        assert result.state_name == "In Progress"
        name, args = linear.writes[0]
        assert name == "commentCreate"
        assert args["body"] == "**Evidence IDs:** `trade_251`"
        assert (
            linear_client.file_finding(
                _spec(
                    evidence_items=(
                        linear_client.FindingEvidence("trade_other", None),
                    ),
                ),
                now=now,
            ).action
            == "skipped:nightly_comment_limit"
        )
        assert len(linear.writes) == 1

    def test_duplicate_target_open_gets_evidence_only_if_new(self, linear):
        issue = _issue("AFX-51", "started", "In Progress")
        duplicate = _issue("AFX-52", "canceled", "Duplicate")
        linear.closed_matches = [duplicate]
        linear.issues = {"AFX-51": issue, "AFX-52": duplicate}
        linear.duplicates = {"AFX-52": "AFX-51"}
        evidence = linear_client.FindingEvidence("trade_new", None)
        result = linear_client.file_finding(_spec(evidence_items=(evidence,)))
        assert result.action == "commented"
        assert result.matched_identifier == "AFX-51"
        assert linear.writes[0][1]["issueId"] == "AFX-51"

    def test_legacy_trade_ranges_count_as_citations_only_for_the_same_run(self, linear):
        issue = _issue("AFX-51", "started", "In Progress")
        linear.open_matches = [issue]
        linear.issues["AFX-51"] = issue
        linear.comments["AFX-51"] = [
            {
                "id": "legacy-comment",
                "body": "Paper run: `run_older`\n\nStop exits at "
                "2026-11-20T13:00-18:30 UTC and 2026-11-25T03:30→08:30Z.",
            },
        ]
        spec = _spec(
            evidence_items=(
                linear_client.FindingEvidence("trade_20", "2026-11-20T13:00:00Z"),
                linear_client.FindingEvidence("trade_25", "2026-11-25T03:30:00Z"),
            ),
            legacy_trade_citations={
                "trade_20": linear_client.LegacyTradeCitation(
                    "run_older", "2026-11-20T13:00"
                ),
                "trade_25": linear_client.LegacyTradeCitation(
                    "run_older", "2026-11-25T03:30"
                ),
            },
        )
        assert linear_client.file_finding(spec).action == "skipped:no_new_evidence"
        assert not linear.writes
        spec.legacy_trade_citations["trade_25"] = linear_client.LegacyTradeCitation(
            "run_new", "2026-11-25T03:30"
        )
        assert linear_client.file_finding(spec).action == "commented"
        assert "trade_25" in linear.writes[0][1]["body"]
        assert "trade_20" not in linear.writes[0][1]["body"]

    def test_trade_entered_before_fix_can_recur_at_a_later_exit(self, linear):
        from datetime import date

        from agentfx.agents.fleet import quant_analyst as qa

        case = _issue(
            "AFX-115", "completed", "Done", completedAt="2026-11-25T04:00:00Z"
        )
        linear.issues[case["id"]] = case
        linear.closed_matches = [case]
        snapshot = {
            "trades_recent": [
                {
                    "id": "trade_25",
                    "entry_time": "2026-11-25T03:30:00Z",
                    "exit_evidence_id": "trade_exit_trade_25",
                    "exit_time": "2026-11-25T08:30:00Z",
                }
            ]
        }

        def submit(evidence_id):
            report = qa.QADivergenceReport(
                work_orders=[
                    qa.QAWorkOrder(
                        title="Check trade timing", evidence_ids=[evidence_id]
                    )
                ]
            )
            return qa._file_work_orders_to_linear(
                report=report,
                run_id="run_older",
                today=date(2026, 11, 26),
                snapshot=snapshot,
            )[0]

        assert submit("trade_25").action == "skipped:explained"
        assert not linear.writes
        result = submit("trade_exit_trade_25")
        assert result.action == "created"
        assert result.evidence_items[0].observed_at == "2026-11-25T08:30:00Z"
        assert [kind for kind, _ in linear.writes] == ["issueCreate"]

    def test_new_pool_expiry_updates_open_case_then_recurs_after_fix(self, linear):
        from agentfx.agents.fleet import quant_analyst as qa
        from agentfx.api.models.user_credentials import UserOandaAccount

        case = _issue("AFX-115", "started", "In Progress")
        linear.issues[case["id"]] = case
        linear.open_matches = [case]
        first_expiry = datetime(2026, 11, 27, tzinfo=UTC)
        close = datetime(2026, 11, 28, tzinfo=UTC)
        next_expiry = datetime(2026, 11, 29, tzinfo=UTC)
        account = UserOandaAccount(
            id="account_1",
            oanda_account_id="paper_account",
            current_run_id="run_1",
            lease_expires_at=first_expiry,
        )
        db = MagicMock()
        in_use = db.query.return_value.filter.return_value.filter.return_value
        in_use.all.return_value = [account]

        def submit(scan_time):
            anomalies = qa._pool_health_anomalies(db, now=scan_time)
            return qa._file_tech_anomalies_to_linear(
                report=qa.TechnicalHealthReport(anomalies=anomalies), snapshot={}
            )[0]

        comment = submit(first_expiry)
        assert comment.action == "commented"
        [first] = comment.evidence_items
        assert first.observed_at == first_expiry.isoformat()
        assert first.id in linear.writes[0][1]["body"]
        assert linear.writes[0][1]["issueId"] == case["id"]

        case.update(
            state={"type": "completed", "name": "Done"}, completedAt=close.isoformat()
        )
        linear.open_matches = []
        linear.closed_matches = [case]
        assert submit(next_expiry).action == "skipped:explained"

        account.current_run_id = "run_2"
        account.lease_expires_at = next_expiry
        recurrence = submit(next_expiry)
        assert recurrence.action == "created"
        [later] = recurrence.evidence_items
        assert later.id != first.id
        assert later.observed_at == next_expiry.isoformat()
        assert submit(next_expiry).action == "skipped:recurrence_exists"
        assert [kind for kind, _ in linear.writes] == ["commentCreate", "issueCreate"]
        description = linear.writes[1][1]["description"]
        assert "**Recurrence of:** [AFX-115]" in description
        assert later.id in description

    def test_pool_comment_names_new_account_when_another_expiry_was_cited(self, linear):
        from agentfx.agents.fleet import quant_analyst as qa
        from agentfx.api.models.user_credentials import UserOandaAccount

        expiry = datetime(2026, 11, 28, tzinfo=UTC)
        db = MagicMock()
        in_use = db.query.return_value.filter.return_value.filter.return_value
        in_use.all.return_value = [
            UserOandaAccount(
                id=f"pool_row_{suffix}",
                oanda_account_id=f"paper_account_{suffix}",
                current_run_id=f"run_{suffix}",
                lease_expires_at=expiry,
            )
            for suffix in ("old", "new")
        ]
        anomalies = qa._pool_health_anomalies(db, now=expiry)
        old, new = anomalies[0]._observed_evidence
        case = _issue(
            "AFX-115",
            "started",
            "In Progress",
            description=f"**Evidence IDs:** `{old.id}`",
        )
        linear.issues[case["id"]] = case
        linear.open_matches = [case]

        [result] = qa._file_tech_anomalies_to_linear(
            report=qa.TechnicalHealthReport(anomalies=anomalies), snapshot={}
        )

        assert result.action == "commented"
        [(kind, fields)] = linear.writes
        assert kind == "commentCreate"
        assert new.id in fields["body"]
        assert "paper_account_new" in fields["body"]
        assert old.id not in fields["body"]
        assert "paper_account_old" not in fields["body"]

    @pytest.mark.parametrize("history_location", ["description", "comment"])
    def test_pool_lease_documented_before_evidence_ids_is_not_reposted(
        self, linear, history_location
    ):
        from agentfx.agents.fleet import quant_analyst as qa
        from agentfx.api.models.user_credentials import UserOandaAccount

        legacy_body = (
            "## Evidence\n\n```\n"
            "account_id=other run_id=run_0 lease_expires_at=2026-11-27T00:00:00+00:00; "
            "account_id=paper_account run_id=run_1 lease_expires_at=2026-11-28T00:00:00+00:00\n"
            "```"
        )
        case = _issue("AFX-115", "started", "In Progress")
        linear.issues[case["id"]] = case
        linear.open_matches = [case]
        if history_location == "description":
            case["description"] = legacy_body
        else:
            linear.comments[case["id"]] = [
                {"id": "legacy-comment", "body": legacy_body}
            ]
        expiry = datetime(2026, 11, 28, tzinfo=UTC)
        account = UserOandaAccount(
            id="account_1",
            oanda_account_id="paper_account",
            current_run_id="run_1",
            lease_expires_at=expiry,
        )
        db = MagicMock()
        in_use = db.query.return_value.filter.return_value.filter.return_value
        in_use.all.return_value = [account]

        def submit(now):
            anomalies = qa._pool_health_anomalies(db, now=now)
            return qa._file_tech_anomalies_to_linear(
                report=qa.TechnicalHealthReport(anomalies=anomalies), snapshot={}
            )[0]

        assert submit(expiry).action == "skipped:no_new_evidence"
        assert not linear.writes
        account.lease_expires_at = expiry.replace(day=29)
        assert submit(account.lease_expires_at).action == "commented"
        [(kind, fields)] = linear.writes
        assert kind == "commentCreate"
        assert "lease_expires_at=2026-11-29T00:00:00+00:00" in fields["body"]

    @pytest.mark.parametrize(
        ("history", "cited"),
        [
            (lambda lease: f"  Sample: `{lease}`", True),
            (
                lambda lease: (
                    f"```\naccount_id=other run_id=r lease_expires_at=x; {lease}\n```"
                ),
                True,
            ),
            (lambda lease: lease[:-6], False),
            (lambda lease: f"sub_{lease}", False),
            (lambda lease: lease.replace("paper_account", "paper_account_2"), False),
        ],
        ids=["symptom", "code-block", "truncated", "prefixed", "other-account"],
    )
    def test_legacy_pool_lease_citation_requires_the_exact_lease(self, history, cited):
        lease = (
            "account_id=paper_account run_id=run_1 "
            "lease_expires_at=2026-11-28T00:00:00+00:00"
        )
        item = linear_client.FindingEvidence("pool_abc", None, lease)
        other = linear_client.FindingEvidence("pool_def", None, "account_id=C0")
        spec = _spec(evidence_items=(item, other))

        found = linear_client._cited_evidence_ids(spec, [history(lease)])

        assert ("pool_abc" in found) is cited
        assert "pool_def" not in found

    def test_trade_free_run_recurs_at_its_silence_deadline(self, linear):
        from agentfx.agents.fleet import quant_analyst as qa
        from agentfx.api.models.run import Run, RunStatus

        case = _issue(
            "AFX-115", "completed", "Done", completedAt="2026-11-27T00:00:00Z"
        )
        linear.issues[case["id"]] = case
        linear.closed_matches = [case]
        deadline = datetime(2026, 11, 29, tzinfo=UTC)
        run = Run(
            id="silent_run",
            parameters={"granularity": "M30"},
            status=RunStatus.RUNNING,
            created_at=datetime(2026, 11, 28, tzinfo=UTC),
        )
        db = MagicMock()
        db.get.return_value = run
        query = db.query.return_value.filter.return_value
        query.order_by.return_value.limit.return_value.all.return_value = []
        query.filter.return_value.count.return_value = 0
        snapshot = qa._snapshot_run(db, run_id=run.id, now=deadline)
        evidence_id = snapshot["run_silence"]["id"]
        report = qa.QADivergenceReport(
            work_orders=[
                qa.QAWorkOrder(title="Check zero trades", evidence_ids=[evidence_id])
            ]
        )

        [result] = qa._file_work_orders_to_linear(
            report=report, run_id=run.id, today=deadline.date(), snapshot=snapshot
        )
        assert result.action == "created"
        assert result.evidence_items == (
            linear_client.FindingEvidence(evidence_id, deadline.isoformat()),
        )
        [(kind, fields)] = linear.writes
        assert kind == "issueCreate"
        assert "**Recurrence of:** [AFX-115]" in fields["description"]
        assert evidence_id in fields["description"]

    def test_legacy_range_cannot_hide_a_different_exit(self, linear):
        ticket = _issue(
            "AFX-115",
            "started",
            "In Progress",
            description="Run run_older: 2026-11-25T03:30→08:30Z",
        )
        linear.issues[ticket["id"]] = ticket
        linear.open_matches = [ticket]
        item = linear_client.FindingEvidence("trade_exit_trade_25", None)
        spec = _spec(
            evidence_items=(item,),
            legacy_trade_citations={
                item.id: linear_client.LegacyTradeCitation(
                    "run_older", "2026-11-25T03:30", "08:30"
                ),
            },
        )
        assert linear_client.file_finding(spec).action == "skipped:no_new_evidence"
        assert not linear.writes
        spec.legacy_trade_citations[item.id] = linear_client.LegacyTradeCitation(
            "run_older", "2026-11-25T03:30", "10:00"
        )
        assert linear_client.file_finding(spec).action == "commented"

    def test_pe_followup_adds_new_details_without_treating_them_as_post_fix(
        self, linear
    ):
        ticket = _issue(
            "AFX-51", "started", "In Progress", description="An old diagnostic."
        )
        linear.open_matches = [ticket]
        linear.issues["AFX-51"] = ticket

        def submit(details, day):
            [result] = linear_client.file_followup_findings(
                f"## Follow-up findings\n- **Title:** Check status\n- **Details:** {details}",
                now=datetime(2026, 11, day, tzinfo=UTC),
            )
            return result

        assert submit("An old diagnostic.", 28).action == "skipped:no_new_evidence"
        new = submit("The worker skips the final status read.", 28)
        assert new.action == "commented"
        assert new.evidence_items[0].observed_at is None
        assert (
            submit("The worker skips the final status read.", 29).action
            == "skipped:no_new_evidence"
        )
        ticket["state"] = {"type": "completed", "name": "Done"}
        ticket["completedAt"] = "2026-11-28T00:00:00Z"
        linear.open_matches = []
        linear.closed_matches = [ticket]
        assert (
            submit("The worker never sees a pending status.", 29).action
            == "skipped:explained"
        )
        assert [kind for kind, _ in linear.writes] == ["commentCreate"]
        body = linear.writes[0][1]["body"]
        assert "The worker skips the final status read." in body
        assert new.evidence_items[0].id in body

    def test_open_issue_that_closes_during_history_read_is_not_commented(self, linear):
        issue = _issue("AFX-51", "started", "In Progress")
        linear.open_matches = [issue]
        linear.issues["AFX-51"] = _issue("AFX-51", "completed", "Done")
        result = linear_client.file_finding(
            _spec(evidence_items=(linear_client.FindingEvidence("trade_25", None),))
        )
        assert result.action == "skipped:unresolved_match"
        assert not linear.writes

    @pytest.mark.parametrize("query", ["SearchByFingerprint", "IssueEvidence"])
    def test_linear_read_failure_does_not_file(self, linear, query):
        issue = _issue("AFX-51", "started", "In Progress")
        linear.open_matches = [issue]
        linear.fail_query = query
        result = linear_client.file_finding(
            _spec(evidence_items=(linear_client.FindingEvidence("trade_25", None),))
        )
        assert result.action == "skipped:linear_read_failed"
        assert not linear.writes


# ─────────────────────────────────────────────────────────────────────
# QA identity / OAuth token behavior
# ─────────────────────────────────────────────────────────────────────


def _resp(status, body=None):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = body if body is not None else {}
    r.raise_for_status.return_value = None
    return r


class TestQaIdentity:
    @pytest.fixture(autouse=True)
    def _reset(self):
        linear_client.linear_agent_api._reset_token_cache_for_tests()
        yield
        linear_client.linear_agent_api._reset_token_cache_for_tests()

    def _flags(self, monkeypatch, *, qa=True, pe=True):
        s = linear_client.settings
        monkeypatch.setattr(s, "AGENT_LINEAR_ENABLED", True)
        monkeypatch.setattr(s, "LINEAR_QA_CLIENT_ID", "qa-id" if qa else "")
        monkeypatch.setattr(s, "LINEAR_QA_CLIENT_SECRET", "qa-secret" if qa else "")
        monkeypatch.setattr(s, "LINEAR_AGENT_CLIENT_ID", "pe-id" if pe else "")
        monkeypatch.setattr(s, "LINEAR_AGENT_CLIENT_SECRET", "pe-secret" if pe else "")

    def test_filing_uses_qa_token_as_bearer(self, monkeypatch):
        self._flags(monkeypatch)
        token_calls = []

        def fake_token_post(url, data=None, **_kw):
            token_calls.append(data)
            return _resp(200, {"access_token": "qa-tok", "expires_in": 3600})

        sent = []

        def fake_session_post(self, url, **kw):
            sent.append(dict(self.headers))
            return _resp(200, {"data": {}})

        def fake_create(client, **_k):
            client.post("https://api.linear.app/graphql")
            return {"id": "i", "identifier": "AFX-1"}

        with (
            patch.object(
                linear_client.linear_agent_api.requests, "post", fake_token_post
            ),
            patch("requests.Session.post", fake_session_post),
            patch.object(
                linear_client, "_search_open_by_fingerprint", return_value=None
            ),
            patch.object(
                linear_client, "_search_closed_by_fingerprint", return_value=[]
            ),
            patch.object(linear_client, "_count_files_today", return_value=0),
            patch.object(linear_client, "_create_triage_issue", fake_create),
        ):
            result = linear_client.file_finding(_spec())
        assert result.filed is True
        assert [c["client_id"] for c in token_calls] == ["qa-id"]
        assert token_calls[0]["scope"] == "read,write"
        assert sent[0]["Authorization"] == "Bearer qa-tok"

    def test_missing_qa_pair_files_nothing_and_never_uses_pe(self, monkeypatch):
        self._flags(monkeypatch, qa=False, pe=True)
        with (
            patch.object(linear_client.linear_agent_api.requests, "post") as tok,
            patch("requests.Session.post") as gql,
        ):
            result = linear_client.file_finding(_spec())
        assert result.filed is False
        assert result.action == "skipped:no_credentials"
        tok.assert_not_called()
        gql.assert_not_called()

    def test_token_endpoint_failure_files_nothing_and_leaks_nothing(
        self, monkeypatch, caplog
    ):
        self._flags(monkeypatch)
        caplog.set_level("DEBUG")
        with (
            patch.object(
                linear_client.linear_agent_api.requests,
                "post",
                return_value=_resp(500),
            ),
            patch("requests.Session.post") as gql,
        ):
            result = linear_client.file_finding(_spec())
        assert result.filed is False
        assert result.action == "skipped:token_error"
        gql.assert_not_called()
        blob = caplog.text + result.reason + result.action
        assert "qa-secret" not in blob

    def test_401_forces_one_refresh_and_one_retry(self, monkeypatch):
        self._flags(monkeypatch)
        minted = iter(["tok-1", "tok-2"])
        token_calls = []

        def fake_token_post(url, data=None, **_kw):
            token_calls.append(data["client_id"])
            return _resp(200, {"access_token": next(minted), "expires_in": 3600})

        auth_seen = []
        statuses = iter([401, 200])

        def fake_session_post(self, url, **kw):
            auth_seen.append(self.headers["Authorization"])
            return _resp(next(statuses), {"data": {"ok": 1}})

        with (
            patch.object(
                linear_client.linear_agent_api.requests, "post", fake_token_post
            ),
            patch("requests.Session.post", fake_session_post),
        ):
            token, _ = linear_client.linear_agent_api.get_qa_token()
            client = linear_client._build_client(
                token, refresh=linear_client._refresh_qa_token
            )
            data = linear_client._gql(client, "query {}", {})
        assert data == {"ok": 1}
        assert auth_seen == ["Bearer tok-1", "Bearer tok-2"]
        assert token_calls == ["qa-id", "qa-id"]
