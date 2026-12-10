import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock

from agentfx.api import main
from agentfx.api.workers import candle_ingestion, optimization_runner, paper_runner
from agentfx.services import agent_orchestrator, platform_warnings


async def test_lifespan_persists_warnings_from_queued_job_recovery(
    evidence_db, monkeypatch
):
    async def recover():
        logging.getLogger("test.platform_warning_lifespan").warning("recovery warning")
        return 0

    monkeypatch.setattr(main, "engine", evidence_db.get_bind())
    monkeypatch.setattr(
        candle_ingestion, "start_ingestion_worker", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(candle_ingestion, "stop_ingestion_worker", AsyncMock())
    monkeypatch.setattr(optimization_runner, "recover_queued_jobs", recover)
    monkeypatch.setattr(main, "_recover_run_workers", AsyncMock())
    monkeypatch.setattr(paper_runner, "auto_restart_supervisor_loop", AsyncMock())
    monkeypatch.setattr(agent_orchestrator, "register_lifespan_tasks", list)
    monkeypatch.setattr(agent_orchestrator, "shutdown_lifespan_tasks", AsyncMock())

    async with main.lifespan(main.app):
        pass

    assert platform_warnings.count_warnings(evidence_db, datetime.now(UTC)) == 1
