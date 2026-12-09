"""Unit tests for the HTML email rendering (Phase B).

The actual SMTP path is covered by `test_email.py`. These tests
exercise `render_pm_brief_html` + `render_qa_divergence_html` as
pure functions, plus the `html_body` extension to
`send_agent_message` end-to-end against a mocked SMTP factory.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentfx.notifications import email as email_module

pytestmark = pytest.mark.unit


class TestPMBriefHTML:
    def _brief(self, *, decisions=()):
        from agentfx.agents.fleet.pm_brief import BriefLine, MorningEmail

        return MorningEmail(
            subject="Morning brief, 9 Dec: nothing for you today",
            decisions=decisions,
            factory=("Searching: 0 this week", "Trading on paper: 0"),
            actions="I started 0 strategy searches since the last brief.",
            worries=("No new strategy passed testing.",),
            details=BriefLine("", "Details in the portal", "https://example.com/"),
        )

    def test_includes_all_sections_in_order_even_without_decisions(self):
        brief = self._brief()
        html = email_module.render_pm_brief_html(brief, plaintext_body=brief.markdown())
        headings = [
            "DECISIONS FOR YOU",
            "WHERE THE FACTORY STANDS",
            "WHAT I DID",
            "WHAT WORRIES ME",
        ]
        assert [html.index(x) for x in headings] == sorted(
            html.index(x) for x in headings
        )
        assert "No decisions for you today." in html
        assert 'href="https://example.com/"' in html
        assert "No new strategy passed testing." in html

    def test_rendering_failure_falls_back_to_pre_block(self):
        class _ExplodingBrief:
            def sections(self):
                raise RuntimeError("renderer bug")

        html = email_module.render_pm_brief_html(
            _ExplodingBrief(), plaintext_body="raw body"
        )
        assert "<pre" in html
        assert "raw body" in html

    def test_escapes_decision_and_link(self):
        from agentfx.agents.fleet.pm_brief import BriefLine

        brief = self._brief(
            decisions=(
                BriefLine(
                    "<script>alert(1)</script>",
                    "Open <approval>",
                    'https://example.com/?a=1&b="2"',
                ),
            )
        )
        html = email_module.render_pm_brief_html(brief, plaintext_body="")
        assert "<script>" not in html
        assert "&lt;script&gt;" in html
        assert "Open &lt;approval&gt;" in html
        assert 'href="https://example.com/?a=1&amp;b=&quot;2&quot;"' in html


_GENOME_ID = "genome_gen_evorun_20261027_ab12cd34_003_017"
_APPROVAL_URL = f"https://agentfx-liart.vercel.app/paper/approvals/{_GENOME_ID}"


class TestApprovalRowUrl:
    """AFX-38: single source of truth for the approval-row deep link
    (`/paper/approvals/:genomeId` in the portal router)."""

    def test_absolute_url_with_explicit_base(self):
        assert (
            email_module.approval_row_url(
                _GENOME_ID, portal_base_url="https://agentfx-liart.vercel.app/"
            )
            == _APPROVAL_URL
        )

    def test_base_inferred_from_environment(self, monkeypatch):
        monkeypatch.setenv("ENVIRONMENT", "production")
        assert email_module.approval_row_url(_GENOME_ID) == _APPROVAL_URL

    def test_bare_path_when_no_portal_is_known(self, monkeypatch):
        monkeypatch.setenv("ENVIRONMENT", "test")
        assert (
            email_module.approval_row_url(_GENOME_ID)
            == f"/paper/approvals/{_GENOME_ID}"
        )

    def test_id_is_url_quoted_as_one_path_segment(self):
        assert (
            email_module.approval_row_url("a/b?c d", portal_base_url="https://p")
            == "https://p/paper/approvals/a%2Fb%3Fc%20d"
        )


class TestQADivergenceHTML:
    def _report(self):
        from agentfx.agents.fleet.quant_analyst import (
            DivergenceClassification,
            QADivergenceReport,
            QAWorkOrder,
        )

        return QADivergenceReport(
            headline="Cost model wrong",
            summary="Realized spread 5x backtest.",
            classifications=[
                DivergenceClassification(
                    category="cost_model",
                    confidence=0.9,
                    description="5x the modelled spread.",
                )
            ],
            work_orders=[
                QAWorkOrder(
                    title="Update typical_spread_pips",
                    target_file="DB table",
                    spec="Set EUR_USD M1 to 1.5 pips.",
                    expected_profit_impact="Removes 1% drag per trade.",
                )
            ],
        )

    def test_renders_full_report(self):
        html = email_module.render_qa_divergence_html(self._report(), plaintext_body="")
        assert "Cost model wrong" in html
        assert "cost_model" in html
        assert "90%" in html  # confidence
        assert "Update typical_spread_pips" in html

    def test_renders_new_ticket_link(self):
        from agentfx.integrations.linear_client import FilingResult

        results = [
            FilingResult(
                filed=True,
                identifier="AFX-150",
                url="https://linear.app/agentfx/issue/AFX-150",
                action="created",
            )
        ]
        html = email_module.render_qa_divergence_html(
            self._report(), plaintext_body="", filing_results=results
        )
        assert "New:" in html
        assert 'href="https://linear.app/agentfx/issue/AFX-150"' in html
        assert ">AFX-150</a>" in html

    def test_renders_known_issue_with_status(self):
        from agentfx.integrations.linear_client import FilingResult

        results = [
            FilingResult(
                filed=True,
                identifier="AFX-51",
                url="https://linear.app/agentfx/issue/AFX-51",
                action="commented",
                state_name="In Progress",
            )
        ]
        html = email_module.render_qa_divergence_html(
            self._report(), plaintext_body="", filing_results=results
        )
        assert "Known issue:" in html
        assert 'href="https://linear.app/agentfx/issue/AFX-51"' in html
        assert "(In Progress), evidence added" in html

    def test_renders_reopened_ticket(self):
        from agentfx.integrations.linear_client import FilingResult

        results = [
            FilingResult(
                filed=True,
                identifier="AFX-88",
                url="https://linear.app/agentfx/issue/AFX-88",
                action="reopened",
                state_name="Done",
            )
        ]
        html = email_module.render_qa_divergence_html(
            self._report(), plaintext_body="", filing_results=results
        )
        assert "Reopened:" in html
        assert 'href="https://linear.app/agentfx/issue/AFX-88"' in html
        assert "(was Done), evidence added" in html

    @pytest.mark.parametrize(
        "action,note",
        [
            ("skipped:relation_incomplete", "links to related tickets are incomplete"),
            ("skipped:future_<outcome>", "filing outcome: skipped:future_<outcome>"),
            ("skipped:create_failed", "filing outcome: skipped:create_failed"),
            ("skipped:benign", "filing outcome: skipped:benign"),
        ],
    )
    def test_renders_filed_ticket_with_note(self, action, note):
        from agentfx.integrations.linear_client import FilingResult

        url = "https://linear.app/agentfx/issue/AFX-88"
        res = FilingResult(filed=True, action=action, identifier="AFX-88", url=url)

        assert (
            email_module.format_filing_result_text(res)
            == f"New: [AFX-88]({url}) — {note}"
        )
        html = email_module.format_filing_result_html(res)
        assert html.startswith(f'New: <a href="{url}"')
        assert html.endswith(f">AFX-88</a> — {email_module._escape(note)}")

    def test_renders_created_result_without_ticket_identifier(self):
        from agentfx.integrations.linear_client import FilingResult

        res = FilingResult(filed=True, action="created")
        assert email_module.format_filing_result_text(res) == "New: (unknown)"
        assert (
            email_module.format_filing_result_html(res)
            == "New: <strong>(unknown)</strong>"
        )

    @pytest.mark.parametrize(
        "action,expected_text",
        [
            ("skipped:flag_off", "Not filed: Linear filing is switched off"),
            ("skipped:cap_hit", "Not filed: daily ticket limit reached"),
            ("skipped:create_failed", "Not filed: Linear error"),
            ("skipped:dedupe_comment_failed", "Not filed: Linear error"),
            ("skipped:reopen_failed", "Not filed: Linear error"),
            ("skipped:linear_read_failed", "Not filed: Linear error"),
            (
                "skipped:error",
                "Not filed: QA hit an unexpected error while filing (see the QA logs)",
            ),
            (
                "skipped:undated_evidence",
                "Not filed: no dated evidence to compare with the fix",
            ),
            ("skipped:case_unavailable", "Not filed: QA's memory check failed"),
            (
                "skipped:new_outcome",
                "Not filed: unrecognised filing outcome (skipped:new_outcome)",
            ),
            ("benign", "No ticket needed (benign)"),
        ],
    )
    def test_renders_not_filed_and_benign_reasons(self, action, expected_text):
        from agentfx.integrations.linear_client import FilingResult

        res = FilingResult(filed=False, action=action)
        assert email_module.format_filing_result_text(res) == expected_text
        html = email_module.render_qa_divergence_html(
            self._report(), plaintext_body="", filing_results=[res]
        )
        assert expected_text in html

    @pytest.mark.parametrize(
        "reason",
        [
            "QA's memory check failed: the model's answer was cut off before it was complete.",
            "Linear ticket AFX-116 has no current case file",
        ],
    )
    def test_case_unavailable_shows_the_real_reason_not_linear_error(self, reason):
        # AFX-228: every blocked work order read "Not filed: Linear error".
        from agentfx.integrations.linear_client import FilingResult

        res = FilingResult(
            filed=False, action="skipped:case_unavailable", reason=f"{reason}  "
        )
        expected = f"Not filed: {reason.rstrip('.')}"
        text = email_module.format_filing_result_text(res)
        assert text == expected
        assert "Linear error" not in text
        html = email_module.format_filing_result_html(res)
        assert email_module._escape(expected) in html
        assert "Linear error" not in html

    def test_missing_result_is_not_blamed_on_linear(self):
        assert "Linear error" not in email_module.format_filing_result_text(None)
        assert "Linear error" not in email_module.format_filing_result_html(None)


class TestSendAgentMessageHTML:
    """`send_agent_message` must send multipart/alternative when
    `html_body` is passed."""

    def _settings(self):
        return SimpleNamespace(
            NOTIFICATIONS_ENABLED=True,
            AGENT_FLEET_ENABLED=True,
            SMTP_HOST="smtp.example.com",
            SMTP_PORT=587,
            SMTP_USER="apikey",
            SMTP_PASSWORD="s3cret",
            EMAIL_FROM="alerts@agentfx.com",
            EMAIL_TO="wilson@example.com",
            ENVIRONMENT="test",
        )

    def test_html_body_added_as_alternative(self):
        with (
            patch("agentfx.api.core.config.settings", self._settings()),
            patch.object(
                email_module, "_send_with_one_retry", return_value=(True, "ok")
            ) as sender,
        ):
            email_module.send_agent_message(
                agent_role="PM",
                subject="Hi",
                body="plain text",
                html_body="<p>html body</p>",
            )
        sender.assert_called_once()
        msg = sender.call_args.kwargs["msg"]
        # EmailMessage with add_alternative gives it a multipart shape.
        assert msg.is_multipart() is True
        parts = list(msg.iter_parts())
        content_types = {p.get_content_type() for p in parts}
        assert "text/plain" in content_types
        assert "text/html" in content_types

    def test_plain_body_only_stays_single_part(self):
        with (
            patch("agentfx.api.core.config.settings", self._settings()),
            patch.object(
                email_module, "_send_with_one_retry", return_value=(True, "ok")
            ) as sender,
        ):
            email_module.send_agent_message(
                agent_role="PM",
                subject="Hi",
                body="plain only",
            )
        sender.assert_called_once()
        msg = sender.call_args.kwargs["msg"]
        assert msg.is_multipart() is False
