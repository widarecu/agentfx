"""Read-only HTTP access to the shared paper-run evidence queries."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import StringConstraints

from agentfx.api.core.agent_auth import EvidenceAuthRefusal, authenticate_evidence_agent
from agentfx.api.core.database import engine
from agentfx.api.models import RunStatus
from agentfx.api.models.evolution import EvolutionRunStatus
from agentfx.api.services import evidence
from agentfx.integrations.deployment_history import DeploymentHistoryUnavailable
from agentfx.integrations.revalidation_output import REVALIDATION_BATCH_SIZE

_NO_STORE = {"Cache-Control": "no-store"}


class EvidenceRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()
        endpoint = cast(evidence.Endpoint, self.name)

        async def get_evidence(request: Request) -> Response:
            try:
                agent = await authenticate_evidence_agent(request)
            except EvidenceAuthRefusal as exc:
                if exc.audit:
                    await run_in_threadpool(evidence.record_refusal, engine, endpoint)
                exc.headers = (exc.headers or {}) | _NO_STORE
                raise
            request.state.evidence = evidence.EvidenceQueries(engine, agent=agent)
            try:
                response = await handle(request)
            except RequestValidationError:
                await run_in_threadpool(
                    evidence.record_refusal, engine, endpoint, agent=agent
                )
                raise HTTPException(
                    status_code=422,
                    detail="Invalid evidence request.",
                    headers=_NO_STORE,
                ) from None
            except evidence.InvalidEvidenceQuery as exc:
                raise HTTPException(
                    status_code=422, detail=str(exc), headers=_NO_STORE
                ) from None
            except evidence.SearchNotFound:
                raise HTTPException(
                    status_code=404, detail="Search not found.", headers=_NO_STORE
                ) from None
            except DeploymentHistoryUnavailable:
                raise HTTPException(
                    status_code=503,
                    detail="Staging deployment history is unavailable.",
                    headers=_NO_STORE,
                ) from None
            response.headers.update(_NO_STORE)
            return response

        return get_evidence


router = APIRouter(prefix="/evidence", tags=["evidence"], route_class=EvidenceRoute)


def _queries(request: Request) -> evidence.EvidenceQueries:
    return request.state.evidence


Queries = Annotated[evidence.EvidenceQueries, Depends(_queries)]
GenomeID = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,119}$")
]


@router.get("/revalidation")
def revalidation(
    request: Request,
    queries: Queries,
    genome_ids: Annotated[
        list[GenomeID] | None, Query(min_length=1, max_length=REVALIDATION_BATCH_SIZE)
    ] = None,
) -> Response:
    if set(request.query_params) - {"genome_ids"}:
        raise evidence.InvalidEvidenceQuery(
            "Only genome_ids can be supplied to revalidation."
        )
    if genome_ids is None:
        return JSONResponse({"genome_ids": queries.revalidation_ids()})
    return StreamingResponse(
        queries.revalidation(genome_ids),
        media_type="text/plain",
        headers={"X-Accel-Buffering": "no"},
    )


@dataclass
class Pagination:
    limit: Annotated[int, Query(ge=1, le=200)] = 50
    cursor: Annotated[str | None, Query(max_length=2048)] = None


Page = Annotated[Pagination, Depends()]
DateFrom = Annotated[datetime | None, Query(alias="from")]
DateTo = Annotated[datetime | None, Query(alias="to")]


@router.get("/logs")
def logs(
    queries: Queries,
    page: Page,
    date_from: DateFrom = None,
    date_to: DateTo = None,
    level: evidence.LogLevel | None = None,
    component: Annotated[str | None, Query(min_length=1, max_length=160)] = None,
    text: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
) -> evidence.WindowedEvidenceAnswer[evidence.PlatformLog]:
    return queries.logs(
        date_from=date_from,
        date_to=date_to,
        level=level,
        component=component,
        text=text,
        limit=page.limit,
        cursor=page.cursor,
    )


@router.get("/deployments")
def deployments(
    queries: Queries, page: Page, date_from: DateFrom = None, date_to: DateTo = None
) -> evidence.WindowedEvidenceAnswer[evidence.Deployment]:
    return queries.deployments(
        date_from=date_from, date_to=date_to, limit=page.limit, cursor=page.cursor
    )


@router.get("/whoami")
def whoami(queries: Queries) -> evidence.EvidenceAnswer[evidence.Identity]:
    return queries.whoami()


@router.get("/runs")
def runs(
    queries: Queries,
    page: Page,
    status: RunStatus | None = None,
    pair: str | None = None,
) -> evidence.EvidenceAnswer[evidence.RunSummary]:
    return queries.runs(status=status, pair=pair, limit=page.limit, cursor=page.cursor)


@router.get("/runs/{run_id}")
def run(run_id: str, queries: Queries) -> evidence.EvidenceAnswer[evidence.RunDetail]:
    return queries.run(run_id)


@router.get("/searches")
def searches(
    queries: Queries,
    page: Page,
    date_from: DateFrom = None,
    date_to: DateTo = None,
    pair: str | None = None,
    status: EvolutionRunStatus | None = None,
) -> evidence.EvidenceAnswer[evidence.StrategySearch]:
    return queries.searches(
        date_from=date_from,
        date_to=date_to,
        pair=pair,
        status=status,
        limit=page.limit,
        cursor=page.cursor,
    )


@router.get("/searches/{search_id}/candidates")
def candidates(
    search_id: str, queries: Queries, page: Page
) -> evidence.EvidenceAnswer[evidence.SearchCandidate]:
    return queries.candidates(search_id, limit=page.limit, cursor=page.cursor)


@router.get("/search-summary")
def search_summary(
    queries: Queries,
    date_from: DateFrom = None,
    date_to: DateTo = None,
) -> evidence.EvidenceAnswer[evidence.SearchSummary]:
    return queries.search_summary(date_from=date_from, date_to=date_to)


@router.get("/runs/{run_id}/trades")
def trades(
    run_id: str,
    queries: Queries,
    page: Page,
    exit_reason: evidence.ExitReason | None = None,
    date_from: DateFrom = None,
    date_to: DateTo = None,
) -> evidence.EvidenceAnswer[evidence.TradeEvidence]:
    return queries.trades(
        run_id,
        exit_reason=exit_reason,
        date_from=date_from,
        date_to=date_to,
        limit=page.limit,
        cursor=page.cursor,
    )


@router.get("/trades/{trade_id}")
def trade(
    trade_id: str, queries: Queries
) -> evidence.EvidenceAnswer[evidence.TradeEvidence]:
    return queries.trade(trade_id)


@router.get("/runs/{run_id}/orders")
def orders(
    run_id: str, queries: Queries, page: Page
) -> evidence.EvidenceAnswer[evidence.OrderEvidence]:
    return queries.orders(run_id, limit=page.limit, cursor=page.cursor)


@router.get("/runs/{run_id}/equity")
def equity(
    run_id: str,
    queries: Queries,
    page: Page,
    date_from: DateFrom = None,
    date_to: DateTo = None,
) -> evidence.EvidenceAnswer[evidence.EquityEvidence]:
    return queries.equity(
        run_id,
        date_from=date_from,
        date_to=date_to,
        limit=page.limit,
        cursor=page.cursor,
    )


@router.get("/runs/{run_id}/decisions")
def decisions(
    run_id: str, queries: Queries, page: Page, source: Literal["runner", "agents"]
) -> (
    evidence.EvidenceAnswer[evidence.RunnerDecision]
    | evidence.EvidenceAnswer[evidence.AgentDecisionEvidence]
):
    return queries.decisions(
        run_id, source=source, limit=page.limit, cursor=page.cursor
    )
