#!/usr/bin/env python3
"""Agent-facing delivery and evidence commands.

    python scripts/afx.py start AFX-123 --taker "Devin" --link <session-url>
    python scripts/afx.py block AFX-123 "Which pair should this use?"
    python scripts/afx.py request run      # Actions only: afx-request.yml
    python scripts/afx.py deploy-sync record --sha <attempted>
    python scripts/afx.py deploy-sync run --sha <attempted> \
        --backend success --frontend skipped --verify success --run-url <url>
    python scripts/afx.py deploy-sync recover
    python scripts/afx.py reconcile --previous previous/digest.json \
        --state-out digest.json
    python scripts/afx.py evidence whoami

`start` is the one shared claim (AFX-142): of all takers racing for a
Ready ticket exactly one wins (Ready -> In Progress, one comment naming
it); everyone else is refused. Assignee and delegate are never touched.
`block` moves an active ticket to Blocked, adds `needs-wilson` and
posts the question once, however often it is retried.

With Linear credentials set (LINEAR_API_KEY, or the pipeline app's
LINEAR_PIPELINE_CLIENT_ID and _SECRET), both run here. Without it (Devin and other
keyless sessions) they push an `afx-request/*` branch; the
`afx-request.yml` workflow runs the same `start`/`block` with the repo's
key and reports back as the `afx/request` commit status, which this
command waits for. Claims are serialized by `claim_store` (GitHub tags),
so GitHub credentials are needed either way.

`deploy-sync` moves the tickets of the PRs merged since the last
successful `deployed/staging` SHA (see `agentfx.integrations.deploy_sync`).
`--mode` (default `$AFX_DEPLOY_SYNC_MODE`, else `dry-run`) must be `apply`
to write to GitHub or Linear. GitHub auth comes from `GH_TOKEN` via `gh`.

`reconcile` (AFX-123) replays the deploy sync for the current tag (same
`--mode`), then writes one drift digest to `$GITHUB_STEP_SUMMARY`
without moving any ticket (see `agentfx.integrations.delivery_reconcile`).

Exit codes: 0 done, 1 refused (wrong state) or deploy-sync error, 2 error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agentfx.integrations import claim_store  # noqa: E402
from agentfx.integrations import delivery_reconcile as dr  # noqa: E402
from agentfx.integrations import deploy_sync as ds  # noqa: E402
from agentfx.integrations import linear_delivery  # noqa: E402
from agentfx.integrations.revalidation_output import (  # noqa: E402
    FIDELITY_REPORT_NOTE,
    REVALIDATION_BATCH_SIZE,
    REVALIDATION_HEARTBEAT,
    fidelity_error_count,
)

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_ERROR = 2

OUTCOMES = ("success", "failure", "skipped", "cancelled", "")
_STAGING_EVIDENCE_URL = "https://agentfx-staging.up.railway.app"
_REVALIDATION_ID_PATTERN = r"[A-Za-z0-9_][A-Za-z0-9_-]{0,119}"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="afx", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start", help="Claim a Ready ticket (Ready -> In Progress)")
    start.add_argument("issue", help="Ticket identifier, e.g. AFX-123")
    start.add_argument(
        "--taker",
        default=os.environ.get("AFX_TAKER") or _git_user() or "unknown taker",
        help="Who takes the ticket, as the claim comment names it "
        "(default $AFX_TAKER, else git user.name)",
    )
    start.add_argument(
        "--link",
        default=os.environ.get("AFX_TAKER_LINK", ""),
        help="The session or branch doing the work (default $AFX_TAKER_LINK)",
    )
    block = sub.add_parser("block", help="Block an active ticket on Wilson")
    block.add_argument("issue", help="Ticket identifier, e.g. AFX-123")
    block.add_argument("question", help="The question Wilson needs to answer")
    for p in (start, block):
        p.add_argument(
            "--wait",
            type=int,
            default=600,
            help="Keyless only: seconds to wait for the request's verdict",
        )
    request = sub.add_parser(
        "request", help="Run a keyless start/block request (afx-request.yml only)"
    )
    request.add_argument("action", choices=("run",))
    _add_deploy_sync(sub)
    _add_reconcile(sub)
    _add_evidence(sub)
    return parser


def _add_evidence(sub) -> None:
    evidence = sub.add_parser("evidence", help="Read staging evidence")
    actions = evidence.add_subparsers(dest="action", required=True)
    whoami = actions.add_parser("whoami", help="Identify the current evidence agent")
    whoami.set_defaults(path="/whoami")
    replay = actions.add_parser(
        "revalidation",
        help="Run read-only validation fidelity replay",
        allow_abbrev=False,
    )
    replay.set_defaults(path="/revalidation")
    replay.add_argument("--genome-ids", nargs="+", type=_revalidation_id)
    runs = actions.add_parser("runs", help="List paper runs")
    runs.set_defaults(path="/runs")
    runs.add_argument("--status")
    runs.add_argument("--pair")
    trade = actions.add_parser("trade", help="Read one trade")
    trade.add_argument("trade_id")
    trade.set_defaults(path="/trades/{id}")
    for name in ("run", "trades", "orders", "equity", "decisions"):
        action = actions.add_parser(name)
        action.add_argument("run_id")
        suffix = "" if name == "run" else f"/{name}"
        action.set_defaults(path="/runs/{id}" + suffix)
        if name in ("trades", "equity"):
            action.add_argument("--from", metavar="DATETIME")
            action.add_argument("--to", metavar="DATETIME")
        if name == "trades":
            action.add_argument("--exit-reason")
        if name == "decisions":
            action.add_argument("--source", choices=("runner", "agents"), required=True)
        if name != "run":
            _add_evidence_pagination(action)
    _add_evidence_pagination(runs)
    searches = actions.add_parser("searches", help="List strategy searches")
    searches.add_argument("--pair")
    searches.add_argument("--status")
    _add_evidence_pagination(searches)
    candidates = actions.add_parser("candidates", help="Read a search's candidates")
    candidates.add_argument("search_id")
    candidates.set_defaults(path="/searches/{id}/candidates")
    _add_evidence_pagination(candidates)
    summary = actions.add_parser("search-summary", help="Summarize strategy searches")
    for name, action in (("searches", searches), ("search-summary", summary)):
        action.set_defaults(path=f"/{name}")
        action.add_argument("--from", metavar="DATETIME")
        action.add_argument("--to", metavar="DATETIME")
    logs = actions.add_parser("logs", help="Read sanitized staging backend logs")
    logs.add_argument("--level", choices=("INFO", "WARNING", "ERROR", "CRITICAL"))
    logs.add_argument("--component")
    logs.add_argument("--text")
    deployments = actions.add_parser("deployments", help="Read staging deploy history")
    for name, action in (("logs", logs), ("deployments", deployments)):
        action.set_defaults(path=f"/{name}")
        action.add_argument("--from", metavar="DATETIME")
        action.add_argument("--to", metavar="DATETIME")
        _add_evidence_pagination(action)


def _add_evidence_pagination(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", type=int)
    parser.add_argument("--cursor")


def _revalidation_id(value: str) -> str:
    if not re.fullmatch(_REVALIDATION_ID_PATTERN, value):
        raise argparse.ArgumentTypeError("expected a strategy genome ID")
    return value


def _stream_revalidation(
    response, key: str, expected_ids: list[str] | None = None
) -> int:
    complete = False
    errors = 0
    record_errors = 0
    seen = set()
    invalid_records = False
    for raw in response:
        line = raw.decode("utf-8")
        if key in line:
            raise ValueError
        if line == REVALIDATION_HEARTBEAT + "\n":
            continue
        complete = line.startswith("Dry run:") and line.endswith("\n")
        if complete:
            errors = fidelity_error_count(line)
        print(line, end="", flush=True)
        if expected_ids is not None and line.startswith("{"):
            try:
                record = json.loads(line)
            except ValueError:
                invalid_records = True
                continue
            genome_id = record.get("genome_id")
            if not isinstance(genome_id, str) or genome_id in seen:
                invalid_records = True
            else:
                seen.add(genome_id)
            if record.get("today_verdict") == "error":
                record_errors += 1
    if not complete:
        print(
            "afx evidence: incomplete revalidation (missing Dry run: summary)",
            file=sys.stderr,
        )
        return EXIT_ERROR
    if expected_ids is not None and (invalid_records or seen != set(expected_ids)):
        print(
            "afx evidence: incomplete revalidation (unexpected strategy records)",
            file=sys.stderr,
        )
        return EXIT_ERROR
    if errors := max(errors, record_errors):
        print(
            f"afx evidence: revalidation reported {errors} strategy error(s)",
            file=sys.stderr,
        )
        return EXIT_ERROR
    return EXIT_OK


def _read_revalidation(opener, url: str, key: str, genome_ids: list[str] | None) -> int:
    headers = {"X-AFX-Evidence-Key": key}
    if genome_ids is None:
        with opener.open(Request(url, headers=headers), timeout=60) as response:
            payload = json.load(response)
        if not isinstance(payload, dict) or key in json.dumps(payload):
            raise ValueError
        genome_ids = payload.get("genome_ids")
        if not isinstance(genome_ids, list) or any(
            not isinstance(genome_id, str)
            or not re.fullmatch(_REVALIDATION_ID_PATTERN, genome_id)
            for genome_id in genome_ids
        ):
            raise ValueError
    genome_ids = list(dict.fromkeys(genome_ids))
    if not genome_ids:
        print(FIDELITY_REPORT_NOTE)
        print(
            "Dry run: 0 pass, 0 fail, 0 not checked, 0 errors. No validation results changed."
        )
        return EXIT_OK
    result = EXIT_OK
    for start in range(0, len(genome_ids), REVALIDATION_BATCH_SIZE):
        batch = genome_ids[start : start + REVALIDATION_BATCH_SIZE]
        query = urlencode({"genome_ids": batch}, doseq=True)
        with opener.open(
            Request(f"{url}?{query}", headers=headers), timeout=600
        ) as response:
            if _stream_revalidation(response, key, batch) != EXIT_OK:
                result = EXIT_ERROR
    return result


class _NoEvidenceRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_evidence(args: argparse.Namespace) -> int:
    key = os.environ.get("AFX_EVIDENCE_KEY", "").strip()
    if not key:
        print("afx evidence: error: set AFX_EVIDENCE_KEY", file=sys.stderr)
        return EXIT_ERROR

    base_url = os.environ.get("AFX_EVIDENCE_URL") or _STAGING_EVIDENCE_URL
    item_id = (
        getattr(args, "run_id", None)
        or getattr(args, "trade_id", None)
        or getattr(args, "search_id", None)
    )
    path = args.path.format(id=quote(item_id, safe="") if item_id else "")
    filters = {
        name: value
        for name in (
            "status",
            "pair",
            "exit_reason",
            "from",
            "to",
            "source",
            "level",
            "component",
            "text",
            "limit",
            "cursor",
        )
        if (value := getattr(args, name, None)) is not None
    }
    url = f"{base_url.rstrip('/')}/api/v1/evidence{path}"
    replay = args.action == "revalidation"
    if filters:
        url += "?" + urlencode(filters, doseq=True)
    try:
        base = urlsplit(base_url)
        if (
            not base.hostname
            or base.username is not None
            or base.query
            or base.fragment
        ):
            raise ValueError
        local_http = base.scheme == "http" and base.hostname in (
            "localhost",
            "127.0.0.1",
            "::1",
        )
        if base.scheme != "https" and not local_http:
            print(
                "afx evidence: error: AFX_EVIDENCE_URL must use HTTPS "
                "(HTTP is allowed only for localhost, 127.0.0.1, or ::1)",
                file=sys.stderr,
            )
            return EXIT_ERROR
        opener = (
            build_opener(_NoEvidenceRedirects(), ProxyHandler({}))
            if local_http
            else build_opener(_NoEvidenceRedirects())
        )
        if replay:
            return _read_revalidation(opener, url, key, args.genome_ids)
        request = Request(url, headers={"X-AFX-Evidence-Key": key}, method="GET")
        with opener.open(request, timeout=15) as response:
            answer = json.dumps(json.load(response), ensure_ascii=False)
        if key in answer:
            raise ValueError
    except HTTPError as exc:
        exc.close()
        print(f"afx evidence: error: HTTP {exc.code}", file=sys.stderr)
        return EXIT_ERROR
    except (URLError, OSError, HTTPException, ValueError):
        detail = (
            "incomplete revalidation (could not read full response)"
            if replay
            else "could not read evidence response"
        )
        print(f"afx evidence: error: {detail}", file=sys.stderr)
        return EXIT_ERROR
    print(answer)
    return EXIT_OK


def _add_reconcile(sub) -> None:
    rec = sub.add_parser(
        "reconcile", help="Replay a missed deploy sync and publish the drift digest"
    )
    rec.add_argument(
        "--repo", default=os.environ.get("GITHUB_REPOSITORY", "widarecu/agentfx")
    )
    rec.add_argument(
        "--mode",
        choices=("apply", "dry-run"),
        default=os.environ.get("AFX_DEPLOY_SYNC_MODE") or "dry-run",
    )
    rec.add_argument("--run-url", default="")
    rec.add_argument("--window-days", type=int, default=dr.DEFAULT_WINDOW_DAYS)
    rec.add_argument(
        "--wilson-user-id",
        default=os.environ.get("AFX_WILSON_LINEAR_USER_ID")
        or dr.DEFAULT_WILSON_USER_ID,
    )
    rec.add_argument("--previous", help="digest.json from the last run, if any")
    rec.add_argument("--state-out", help="Where to write this run's digest.json")
    rec.add_argument("--summary", default=os.environ.get("GITHUB_STEP_SUMMARY"))


def _read_previous(path: str | None) -> dict | None:
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def reconcile(args, *, gh=None, client=None, now: datetime | None = None) -> int:
    try:
        client = client or linear_delivery.LinearClient.from_env()
    except linear_delivery.LinearError as exc:
        print(f"afx reconcile: error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    result = dr.reconcile(
        gh or ds.GhCli(args.repo),
        client,
        repo=args.repo,
        now=now or datetime.now(UTC),
        window_days=args.window_days,
        wilson_user_id=args.wilson_user_id,
        run_url=args.run_url,
        apply=args.mode == "apply",
        previous=_read_previous(args.previous),
    )
    if args.mode != "apply":
        print("dry-run: deploy sync replay makes no GitHub or Linear writes")
    for line in result.sync_lines:
        print(line)
    print(result.summary, end="")
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(result.summary)
    if args.state_out and result.state:
        with open(args.state_out, "w", encoding="utf-8") as fh:
            json.dump(result.state, fh, indent=2)
    return result.exit_code


def _add_deploy_sync(sub) -> None:
    deploy = sub.add_parser(
        "deploy-sync", help="Sync Linear tickets with a staging deploy"
    )
    actions = deploy.add_subparsers(dest="action", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--repo", default=os.environ.get("GITHUB_REPOSITORY", "widarecu/agentfx")
    )
    common.add_argument(
        "--mode",
        choices=("apply", "dry-run"),
        default=os.environ.get("AFX_DEPLOY_SYNC_MODE") or "dry-run",
    )
    common.add_argument("--staging-url", default=ds.STAGING_URL)
    common.add_argument("--run-url", default="")

    rec = actions.add_parser(
        "record", parents=[common], help="Persist the baseline before the tag moves"
    )
    rec.add_argument("--sha", required=True, help="Attempted SHA")

    run = actions.add_parser(
        "run", parents=[common], help="Move tickets for this deploy's outcome"
    )
    run.add_argument("--sha", required=True, help="Attempted SHA")
    run.add_argument(
        "--baseline", default=None, help="Override the previous successful SHA"
    )
    run.add_argument(
        "--previous-sha",
        default=None,
        help="SHA this run's deployed/staging move replaced; used only when "
        "the tag is already at --sha and no baseline record exists",
    )
    for component in ds.COMPONENTS:
        run.add_argument(f"--{component}", choices=OUTCOMES, required=True)

    actions.add_parser(
        "recover",
        parents=[common],
        help="Replay the sync for the current deployed/staging",
    )


def deploy_sync(args, *, gh=None, linear=None) -> int:
    gh = gh or ds.GhCli(args.repo)
    apply = args.mode == "apply"
    if args.action == "record":
        report = ds.record(gh, args.sha, apply=apply)
    else:
        if linear is None and linear_delivery.has_credentials():
            linear = linear_delivery.DeployIssues(
                linear_delivery.LinearClient.from_env()
            )
        if apply and linear is None:
            print(
                "::error ::no Linear credentials (LINEAR_API_KEY or the "
                "LINEAR_PIPELINE_CLIENT_ID/SECRET pair); cannot apply ticket sync"
            )
            return 1
        if args.action == "run":
            verdict = ds.classify({c: getattr(args, c) for c in ds.COMPONENTS})
            report = ds.sync(
                gh,
                linear,
                attempted=args.sha,
                verdict=verdict,
                run_url=args.run_url,
                staging_url=args.staging_url,
                apply=apply,
                baseline=args.baseline,
                previous=args.previous_sha or None,
            )
        else:
            report = ds.recover(
                gh,
                linear,
                run_url=args.run_url,
                staging_url=args.staging_url,
                apply=apply,
            )
    if not apply:
        print(
            "dry-run: no GitHub or Linear writes "
            "(set AFX_DEPLOY_SYNC_MODE=apply to enable)"
        )
    for line in report.lines:
        print(line)
    return report.exit_code


def _git_user() -> str:
    try:
        out = subprocess.run(
            ["git", "config", "user.name"], capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip()


def _transition(args, client, claims) -> linear_delivery.TransitionResult:
    if args.command == "start":
        return linear_delivery.start(
            client,
            args.issue,
            claims=claims,
            taker=claim_store.Taker(args.taker.strip(), args.link.strip()),
        )
    return linear_delivery.block(client, args.issue, args.question)


def _report(command: str, result: linear_delivery.TransitionResult) -> int:
    if not result.ok:
        print(f"afx {command}: refused: {result.reason}", file=sys.stderr)
        return EXIT_REFUSED
    if result.changed:
        print(f"{result.identifier}: {result.from_state} -> {result.to_state}")
    else:
        print(f"{result.identifier}: already {result.to_state}; nothing to do")
    if result.reason:
        print(f"afx {command}: warning: {result.reason}", file=sys.stderr)
    return EXIT_OK


# Keyless requests: the request is a commit on `afx-request/<uuid>` whose
# tree is main's (so CI, Vercel and the workflow itself run main's code)
# and whose message carries the arguments. Issue numbers, not AFX-n IDs,
# so Linear's GitHub integration never links the request to the ticket.

REQUEST_BRANCH_PREFIX = "afx-request/"
REQUEST_SUBJECT = "afx request"


def request_message(args) -> str:
    number = args.issue.upper().removeprefix("AFX-")
    if not number.isdigit():
        raise ValueError(f"not an AFX ticket: {args.issue}")
    payload = {"command": args.command, "issue": number}
    if args.command == "start":
        payload.update(taker=args.taker.strip(), link=args.link.strip())
    else:
        payload["question"] = args.question.strip()
    return f"{REQUEST_SUBJECT}: {args.command} {number}\n\n{json.dumps(payload)}"


def parse_request(message: str) -> argparse.Namespace:
    body = next(
        (line for line in reversed(message.splitlines()) if line.startswith("{")), ""
    )
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise ValueError("request message carries no JSON payload") from exc
    command, number = data.get("command"), str(data.get("issue") or "")
    if command not in ("start", "block") or not number.isdigit():
        raise ValueError(f"bad request: {data}")
    args = argparse.Namespace(command=command, issue=f"AFX-{number}")
    if command == "start":
        args.taker = str(data.get("taker") or "").strip() or "unknown taker"
        args.link = str(data.get("link") or "")
    else:
        args.question = str(data.get("question") or "")
    return args


def _git(*argv: str) -> str:
    return subprocess.run(
        ["git", *argv], check=True, capture_output=True, text=True
    ).stdout.strip()


def push_request(message: str) -> str:
    """Push the request commit; returns its SHA."""
    _git("fetch", "--quiet", "origin", "main")
    base = _git("rev-parse", "origin/main")
    sha = _git("commit-tree", f"{base}^{{tree}}", "-p", base, "-m", message)
    branch = f"{REQUEST_BRANCH_PREFIX}{uuid.uuid4().hex[:12]}"
    _git("push", "--quiet", "origin", f"{sha}:refs/heads/{branch}")
    return sha


def keyless(
    args,
    *,
    push=push_request,
    github: claim_store.GitHubClaims | None = None,
    sleep=time.sleep,
    poll_seconds: float = 10.0,
) -> int:
    try:
        message = request_message(args)
        github = github or claim_store.GitHubClaims.from_env()
        sha = push(message)
    except (
        ValueError,
        claim_store.ClaimStoreError,
        subprocess.CalledProcessError,
    ) as exc:
        print(
            f"afx {args.command}: error: no LINEAR_API_KEY, and the keyless "
            f"request could not be sent: {exc}",
            file=sys.stderr,
        )
        return EXIT_ERROR
    print(f"no LINEAR_API_KEY: sent request {sha[:12]} to afx-request.yml")
    waited = 0.0
    while True:
        try:
            status = github.request_status(sha)
        except claim_store.ClaimStoreError as exc:
            status = None
            print(f"afx {args.command}: status read failed: {exc}", file=sys.stderr)
        if status and status.get("state") != "pending":
            break
        if waited >= args.wait:
            print(
                f"afx {args.command}: error: no verdict after {args.wait}s; "
                f"check the ticket in Linear before retrying (request {sha})",
                file=sys.stderr,
            )
            return EXIT_ERROR
        sleep(poll_seconds)
        waited += poll_seconds
    state, text = status.get("state"), status.get("description") or ""
    if state == "success":
        print(text)
        return EXIT_OK
    if state == "failure":
        print(f"afx {args.command}: refused: {text}", file=sys.stderr)
        return EXIT_REFUSED
    print(f"afx {args.command}: error: {text} {status.get('target_url') or ''}")
    return EXIT_ERROR


def run_request(
    *,
    client: linear_delivery.LinearClient | None = None,
    github: claim_store.GitHubClaims | None = None,
    env: dict | None = None,
) -> int:
    """`afx-request.yml`: run one keyless request and report it as the
    `afx/request` status on the request commit, then drop its branch."""
    env = os.environ if env is None else env
    sha, ref = env.get("REQUEST_SHA", ""), env.get("REQUEST_REF", "")
    run_url = env.get("RUN_URL", "")
    github = github or claim_store.GitHubClaims.from_env()
    try:
        args = parse_request(env.get("REQUEST_MESSAGE", ""))
        client = client or linear_delivery.LinearClient.from_env()
        result = _transition(args, client, github)
    except (
        linear_delivery.LinearError,
        claim_store.ClaimStoreError,
        ValueError,
    ) as exc:
        github.set_status(sha, "error", str(exc), run_url)
        print(f"afx request: error: {exc}", file=sys.stderr)
        code = EXIT_ERROR
    else:
        if result.ok:
            verdict = (
                f"{result.identifier}: {result.from_state} -> {result.to_state}"
                if result.changed
                else f"{result.identifier}: already {result.to_state}; nothing to do"
            )
        else:
            verdict = result.reason
        github.set_status(sha, "success" if result.ok else "failure", verdict, run_url)
        print(verdict)
        code = EXIT_OK
    if ref.startswith(f"refs/heads/{REQUEST_BRANCH_PREFIX}"):
        github.delete_branch(ref.removeprefix("refs/heads/"))
    return code


def main(
    argv: list[str] | None = None,
    *,
    client: linear_delivery.LinearClient | None = None,
    claims: claim_store.ClaimStore | None = None,
) -> int:
    args = _parser().parse_args(argv)
    if args.command == "evidence":
        return _read_evidence(args)
    if args.command == "deploy-sync":
        return deploy_sync(args)
    if args.command == "reconcile":
        return reconcile(args, client=client)
    if args.command == "request":
        return run_request(client=client)
    if client is None and not linear_delivery.has_credentials():
        return keyless(args)
    try:
        client = client or linear_delivery.LinearClient.from_env()
        if args.command == "start" and claims is None:
            claims = claim_store.GitHubClaims.from_env()
        result = _transition(args, client, claims)
    except (
        linear_delivery.LinearError,
        claim_store.ClaimStoreError,
        ValueError,
    ) as exc:
        print(f"afx {args.command}: error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    return _report(args.command, result)


if __name__ == "__main__":
    sys.exit(main())
