import asyncio
import logging
import logging.handlers
import os
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from agentfx.services.platform_warnings import (
    start_warning_logging,
    stop_warning_logging,
)

from .core.config import settings
from .core.database import engine
from .routers import (
    auth,
    evidence,
    evolution,
    market_data,
    optimization,
    paper,
    runs,
    strategies,
    user_credentials,
)
from .routers.integrations import linear as linear_integration
from .workers.evolution_runner import recover_queued_evolution_runs
from .workers.paper_runner import recover_orphaned_paper_runs

# Configure root logger to use stdout (so Railway tags normal logs as [inf], not [err])
logging.basicConfig(
    level=logging.DEBUG if settings.DEBUG else logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    stream=sys.stdout,
)

# Redirect uvicorn loggers to stdout (they default to stderr)
for _uv_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
    _uv_logger = logging.getLogger(_uv_name)
    _uv_logger.handlers.clear()
    _uv_handler = logging.StreamHandler(sys.stdout)
    _uv_handler.setFormatter(
        logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    )
    _uv_logger.addHandler(_uv_handler)

# Configure file handler
try:
    file_handler = logging.handlers.RotatingFileHandler(
        "agentfx_api.log",
        maxBytes=10 * 1024 * 1024,  # 10MB
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    )
    logging.root.addHandler(file_handler)
except Exception as e:
    print(f"Failed to set up file logging: {e}")

# Set log levels for specific loggers
logging.getLogger("aiohttp").setLevel(logging.INFO)
logging.getLogger("asyncio").setLevel(logging.INFO)

# Disable noisy loggers
logging.getLogger("matplotlib").setLevel(logging.WARNING)
logging.getLogger("PIL").setLevel(logging.WARNING)

# Configure aiohttp to be less verbose
aiohttp_logger = logging.getLogger("aiohttp.client")
aiohttp_logger.setLevel(logging.WARN)

aiohttp_access_logger = logging.getLogger("aiohttp.access")
aiohttp_access_logger.setLevel(logging.WARN)

logger = logging.getLogger(__name__)
logger.info("Logging configured")


async def _recover_run_workers() -> None:
    evolution_deferred: set[str] = set()
    paper_deferred: set[str] = set()
    recoveries = (
        (recover_queued_evolution_runs, evolution_deferred),
        (recover_orphaned_paper_runs, paper_deferred),
    )
    retry_only = False
    while True:
        failed = False
        for recover, deferred in recoveries:
            if retry_only and not deferred:
                continue
            try:
                recovered = await asyncio.to_thread(
                    recover, deferred=deferred, retry_only=retry_only
                )
                if recovered:
                    logger.info("%s: scheduled %d runs", recover.__name__, recovered)
            except Exception:  # noqa: BLE001
                failed = True
                logger.exception("%s failed; will retry", recover.__name__)
        if not failed and not any(deferred for _, deferred in recoveries):
            return
        retry_only = not failed
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    start_warning_logging(engine)
    try:
        async with _running_api():
            yield
    finally:
        await asyncio.to_thread(stop_warning_logging)


@asynccontextmanager
async def _running_api():
    # Startup
    logger.info("Starting up AgentFX API...")

    # Start candle ingestion worker
    from .workers.candle_ingestion import start_ingestion_worker, stop_ingestion_worker
    from .workers.optimization_runner import recover_queued_jobs

    started = await start_ingestion_worker()
    if not started:
        logger.info("Candle ingestion worker skipped (disabled or unconfigured)")

    # Recover any queued optimization jobs from previous runs
    recovered = await recover_queued_jobs()
    if recovered > 0:
        logger.info(f"Scheduled {recovered} optimization jobs for recovery")

    from .workers.paper_runner import auto_restart_supervisor_loop

    recovery_task = asyncio.create_task(
        _recover_run_workers(), name="run-worker-recovery"
    )

    # Start the auto-restart supervisor (Wilson 2026-08-23). Watches
    # for paper runs that halted with a transient stop reason
    # (BROKER_NETWORK, process_crashed) and re-schedules them with
    # backoff. See workers/paper_runner.py auto-restart section.
    supervisor_task = asyncio.create_task(
        auto_restart_supervisor_loop(),
        name="paper-runner-auto-restart-supervisor",
    )

    # Agent Fleet orchestrator (v0.8.0). No-op when AGENT_FLEET_ENABLED
    # is False (default on staging/prod); on dev + uat the PM morning
    # brief loop starts here. See services/agent_orchestrator.py.
    from agentfx.services.agent_orchestrator import (
        register_lifespan_tasks as register_agent_fleet,
        shutdown_lifespan_tasks as shutdown_agent_fleet,
    )

    try:
        fleet_tasks = register_agent_fleet()
        if fleet_tasks:
            logger.info(f"Agent fleet started with {len(fleet_tasks)} task(s)")

        yield  # App runs here
    finally:
        logger.info("Shutting down...")
        recovery_task.cancel()
        supervisor_task.cancel()
        await asyncio.gather(recovery_task, supervisor_task, return_exceptions=True)
        await shutdown_agent_fleet()
        await stop_ingestion_worker()


app = FastAPI(
    title=settings.PROJECT_NAME,
    description="AgentFX Trading Platform API",
    version="0.1.0",
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    lifespan=lifespan,
)

# Parse allowed origins once
_allowed_origins = (
    [origin.strip() for origin in settings.BACKEND_CORS_ORIGINS.split(",")]
    if settings.BACKEND_CORS_ORIGINS
    else ["*"]
)


class CORSPreflightMiddleware(BaseHTTPMiddleware):
    """
    Handle CORS preflight OPTIONS requests before they reach route dependencies.

    This is necessary because FastAPI evaluates route dependencies (like OAuth2PasswordBearer)
    before CORSMiddleware can short-circuit OPTIONS requests. Since OPTIONS requests don't
    include Authorization headers (per CORS spec), the auth dependencies fail with 400/401.

    This middleware intercepts OPTIONS requests early and returns proper CORS headers.
    """

    async def dispatch(self, request: Request, call_next):
        if request.method == "OPTIONS":
            origin = request.headers.get("origin", "")
            # Use origin if provided, otherwise use wildcard
            allow_origin = origin if origin else "*"

            logger.debug(
                f"CORS preflight: method={request.method}, origin={origin}, path={request.url.path}"
            )

            # For CORS preflight, we need to respond with appropriate headers
            return Response(
                status_code=200,
                headers={
                    "Access-Control-Allow-Origin": allow_origin,
                    "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS, PATCH",
                    "Access-Control-Allow-Headers": "Authorization, Content-Type, Accept, Origin, X-Requested-With",
                    "Access-Control-Allow-Credentials": "true",
                    "Access-Control-Max-Age": "600",
                },
            )

        return await call_next(request)


# Set up CORS middleware (still needed for actual requests with credentials)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Add OPTIONS handler AFTER CORSMiddleware so it runs FIRST (LIFO order)
app.add_middleware(CORSPreflightMiddleware)

# Include routers
app.include_router(auth.router, prefix=settings.API_V1_STR)
app.include_router(evidence.router, prefix=settings.API_V1_STR)
app.include_router(market_data.router, prefix=settings.API_V1_STR, tags=["market-data"])
app.include_router(runs.router, prefix=f"{settings.API_V1_STR}/runs", tags=["runs"])
app.include_router(
    strategies.router, prefix=f"{settings.API_V1_STR}/strategies", tags=["strategies"]
)
app.include_router(
    optimization.router, prefix=settings.API_V1_STR, tags=["optimization"]
)
app.include_router(evolution.router, prefix=settings.API_V1_STR, tags=["evolution"])
app.include_router(
    user_credentials.router,
    prefix=settings.API_V1_STR,
    tags=["user-credentials"],
)
app.include_router(
    paper.router,
    prefix=settings.API_V1_STR,
    tags=["paper-runs"],
)
app.include_router(
    linear_integration.router,
    prefix=f"{settings.API_V1_STR}/integrations/linear",
    tags=["integrations-linear"],
)


@app.get("/")
async def root():
    return {"message": "Welcome to AgentFX API"}


_SOURCE_SHA_FILE = Path(__file__).resolve().parents[1] / "SOURCE_SHA"
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def deployed_source_sha() -> str | None:
    """Commit the running backend was built from, or None when unknown.

    The Deploy workflow writes `src/agentfx/SOURCE_SHA` before uploading to
    Railway. `SOURCE_SHA` overrides it; Railway's own GitHub builds set
    `RAILWAY_GIT_COMMIT_SHA`.
    """
    candidates = [settings.SOURCE_SHA]
    try:
        candidates.append(_SOURCE_SHA_FILE.read_text(encoding="utf-8"))
    except OSError:
        pass
    candidates.append(os.getenv("RAILWAY_GIT_COMMIT_SHA", ""))
    for candidate in candidates:
        sha = (candidate or "").strip().lower()
        if _SHA_RE.match(sha):
            return sha
    return None


@app.get("/health")
async def health_check():
    """Health check endpoint; `source_sha` lets Deploy verify staging."""
    return {"status": "healthy", "source_sha": deployed_source_sha()}
