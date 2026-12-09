"""Evolution service tests — CRUD + SqlAlchemyPersister.

Uses an in-memory SQLite session to exercise the SQLAlchemy-backed
persister against the real ORM. Persister-level behaviour is the
orchestrator's contract, so its correctness is critical even though the
orchestrator itself is tested with a mock recorder.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from random import Random

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from agentfx.agents.evolution import Genome, mutate_spec
from agentfx.agents.validator import (
    FoldEvaluation,
    RobustnessEvidence,
    RobustnessParameterResult,
    RobustnessVariantResult,
)
from agentfx.api import models, schemas
from agentfx.api.core.database import Base
from agentfx.api.services import evolution as evolution_service
from agentfx.api.services.evolution import SqlAlchemyPersister
from agentfx.core.dsl import StrategySpec
from agentfx.core.dsl.seeds import MA_CROSSOVER_SEED, RSI_MEAN_REVERSION_SEED
from agentfx.core.validation import make_walk_forward_folds
from agentfx.services.paper_runner import _snapshot_validated_leverage


@pytest.fixture
def engine():
    eng = create_engine("sqlite:///:memory:")

    @event.listens_for(eng, "connect")
    def _enable_fks(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def db(engine):
    with Session(engine) as s:
        yield s


# ─────────────────────────────────────────────────────────────────────────
# ID generation
# ─────────────────────────────────────────────────────────────────────────


class TestIdGeneration:
    def test_run_id_is_evorun_dated(self) -> None:
        run_id = evolution_service.generate_run_id()
        assert run_id.startswith("evorun_")
        parts = run_id.split("_")
        assert len(parts) == 3
        assert len(parts[1]) == 8  # YYYYMMDD
        assert len(parts[2]) == 8  # short uuid

    def test_run_ids_are_unique(self) -> None:
        ids = {evolution_service.generate_run_id() for _ in range(50)}
        assert len(ids) == 50

    def test_generation_id_format(self) -> None:
        gen_id = evolution_service.generate_generation_id("evorun_X", 5)
        assert gen_id == "gen_evorun_X_005"

    def test_genome_id_includes_generation(self) -> None:
        g = evolution_service.generate_genome_id("gen_evorun_X_005", 12)
        assert g == "genome_gen_evorun_X_005_012"

    def test_validation_fold_id_includes_genome(self) -> None:
        f = evolution_service.generate_validation_fold_id("genome_X", 3)
        assert f == "fold_genome_X_3"


# ─────────────────────────────────────────────────────────────────────────
# Run CRUD
# ─────────────────────────────────────────────────────────────────────────


class TestCreateRun:
    def test_basic_create(self, db: Session) -> None:
        body = schemas.EvolutionRunCreate(instrument="EUR_USD", granularity="M1")
        run = evolution_service.create_run(db, body)

        assert run.id.startswith("evorun_")
        assert run.status == models.EvolutionRunStatus.QUEUED
        assert run.instrument == "EUR_USD"
        assert run.granularity == "M1"
        assert run.config_json["population_size"] == 30  # default
        assert run.config_json["leverage"] == 30
        assert run.stop_conditions_json["max_generations"] == 30  # default

    def test_create_persists_data_years_and_budget(self, db: Session) -> None:
        body = schemas.EvolutionRunCreate(
            instrument="GBP_USD", data_years=2, llm_budget_usd=10.0
        )
        run = evolution_service.create_run(db, body)
        assert run.config_json["data_years"] == 2
        assert run.config_json["llm_budget_usd"] == 10.0

    def test_create_with_custom_config(self, db: Session) -> None:
        body = schemas.EvolutionRunCreate(
            instrument="EUR_USD",
            config=schemas.OrchestratorConfigSchema(
                instrument="EUR_USD",
                population_size=50,
                rng_seed=999,
            ),
        )
        run = evolution_service.create_run(db, body)
        assert run.config_json["population_size"] == 50
        assert run.config_json["rng_seed"] == 999

    def test_rng_seed_defaults_to_none_when_caller_omits(self, db: Session) -> None:
        """The schema default was changed from 42 → None so the worker
        can pick a fresh random seed per run. If this regresses to 42
        (or any other fixed value), independent runs deterministically
        converge on the same winner — the GA stops searching and starts
        confirming. See evorun_20260528_2f23b758 et al. for the four
        identical-DSL runs that triggered this change."""
        body = schemas.EvolutionRunCreate(instrument="EUR_USD")
        assert body.config is None  # nothing supplied by the caller

        # When no config block is passed at all, the create_run service
        # picks up the OrchestratorConfigSchema defaults — including the
        # new None default for rng_seed.
        run = evolution_service.create_run(db, body)
        # The resolution happens in the worker, NOT the service layer.
        # The service must NOT silently substitute 42 here — that would
        # bypass the worker's random-seed-per-run logic.
        assert run.config_json.get("rng_seed") is None, (
            "Service-layer create_run must persist rng_seed=None for the "
            "worker to resolve. Got "
            f"{run.config_json.get('rng_seed')!r}. If this is 42 or any "
            "other fixed value, the GA's deterministic-convergence bug "
            "has regressed."
        )

    def test_create_records_creator(self, db: Session) -> None:
        # FK to users.id — create the user first so SQLite's enforced
        # foreign-key constraint is satisfied.
        user = models.User(
            email="creator@example.com",
            hashed_password="x",
            full_name="Creator",
            role=models.UserRole.TRADER,
        )
        db.add(user)
        db.commit()

        body = schemas.EvolutionRunCreate(instrument="EUR_USD")
        run = evolution_service.create_run(db, body, created_by=user.id)
        assert run.created_by == user.id


class TestListRuns:
    def test_filter_by_status(self, db: Session) -> None:
        evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        run2 = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="GBP_USD")
        )
        run2.status = models.EvolutionRunStatus.RUNNING
        db.commit()

        items, total = evolution_service.list_runs(db, status="queued")
        assert total == 1
        assert items[0].run.instrument == "EUR_USD"

    def test_filter_by_instrument(self, db: Session) -> None:
        evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="GBP_USD")
        )

        items, total = evolution_service.list_runs(db, instrument="GBP_USD")
        assert total == 1
        assert items[0].run.instrument == "GBP_USD"

    def test_pagination(self, db: Session) -> None:
        for _ in range(5):
            evolution_service.create_run(
                db, schemas.EvolutionRunCreate(instrument="EUR_USD")
            )
        items, total = evolution_service.list_runs(db, skip=0, limit=2)
        assert total == 5
        assert len(items) == 2


class TestListRunsOutcomeColumns:
    """AFX-37: each listed run carries how many of its genomes cleared the
    walk-forward validator and the best fitness it reached, and the list
    sorts on both server-side.

    Sorting has to happen in SQL, before pagination: the portal shows 10
    runs per page, so a client-side sort would only reorder the visible
    page and never surface a winner sitting on page 4.

    "Best fitness" is the highest *training* fitness of any genome in the
    run, which is the peak of the run-detail page's "Best Fitness by
    Generation" chart. It is deliberately NOT restricted to validator-passed
    genomes; the validator outcome has its own column.
    """

    _T0 = datetime(2026, 10, 27, 8, 0, tzinfo=UTC)

    def _run(
        self,
        db: Session,
        run_id: str,
        *,
        hours_after_t0: int = 0,
        instrument: str = "EUR_USD",
        granularity: str = "M1",
        status: models.EvolutionRunStatus = models.EvolutionRunStatus.COMPLETED,
    ) -> models.EvolutionRun:
        # Explicit created_at so tie-break ordering is deterministic
        # (server_default=now() has 1s resolution on SQLite).
        run = models.EvolutionRun(
            id=run_id,
            status=status,
            instrument=instrument,
            granularity=granularity,
            config_json={},
            stop_conditions_json={},
            created_at=self._T0 + timedelta(hours=hours_after_t0),
        )
        db.add(run)
        db.commit()
        return run

    def _genome(
        self,
        db: Session,
        run: models.EvolutionRun,
        *,
        fitness: float | None,
        validator_passed: bool | None = None,
        gen_index: int = 0,
        idx: int = 0,
    ) -> None:
        gen_id = evolution_service.generate_generation_id(run.id, gen_index)
        if db.get(models.Generation, gen_id) is None:
            db.add(models.Generation(id=gen_id, run_id=run.id, index=gen_index))
            db.commit()
        db.add(
            models.StrategyGenome(
                id=evolution_service.generate_genome_id(gen_id, idx),
                generation_id=gen_id,
                dsl_json=MA_CROSSOVER_SEED.model_dump(mode="json"),
                origin=models.GenomeOrigin.SEED,
                fitness=fitness,
                validator_passed=validator_passed,
            )
        )
        db.commit()

    @staticmethod
    def _ids(rows) -> list[str]:
        return [row.run.id for row in rows]

    @staticmethod
    def _by_id(rows) -> dict:
        return {row.run.id: row for row in rows}

    # ── aggregates ──────────────────────────────────────────────────

    def test_counts_only_validator_passed_genomes_across_all_generations(
        self, db: Session
    ) -> None:
        run = self._run(db, "evorun_a")
        self._genome(db, run, fitness=0.9, validator_passed=True, gen_index=0, idx=0)
        self._genome(db, run, fitness=1.1, validator_passed=False, gen_index=0, idx=1)
        self._genome(db, run, fitness=0.5, validator_passed=None, gen_index=0, idx=2)
        self._genome(db, run, fitness=1.2, validator_passed=True, gen_index=7, idx=0)

        rows, _ = evolution_service.list_runs(db)

        assert len(rows) == 1
        # False (failed Gate B) and None (never validated) don't count.
        assert rows[0].validator_passed_count == 2

    def test_best_fitness_is_run_wide_max_even_when_that_genome_failed_validation(
        self, db: Session
    ) -> None:
        run = self._run(db, "evorun_a")
        self._genome(db, run, fitness=1.264, validator_passed=True, gen_index=3)
        # Training-fitness leader that failed OOS. It is still the best
        # fitness the run achieved (= peak of the detail-page chart).
        self._genome(db, run, fitness=1.41, validator_passed=False, gen_index=9)
        self._genome(db, run, fitness=-0.2, gen_index=0)

        rows, _ = evolution_service.list_runs(db)

        assert rows[0].best_fitness == pytest.approx(1.41)
        assert rows[0].validator_passed_count == 1

    def test_run_without_genomes_has_zero_passed_and_no_best_fitness(
        self, db: Session
    ) -> None:
        self._run(db, "evorun_queued", status=models.EvolutionRunStatus.QUEUED)

        rows, total = evolution_service.list_runs(db)

        assert total == 1
        assert rows[0].validator_passed_count == 0
        assert rows[0].best_fitness is None

    def test_aggregates_do_not_bleed_across_runs(self, db: Session) -> None:
        winner = self._run(db, "evorun_winner", hours_after_t0=0)
        loser = self._run(db, "evorun_loser", hours_after_t0=1)
        self._genome(db, winner, fitness=1.3, validator_passed=True, idx=0)
        self._genome(db, winner, fitness=1.1, validator_passed=True, idx=1)
        self._genome(db, loser, fitness=0.4, validator_passed=False)

        by_id = self._by_id(evolution_service.list_runs(db)[0])

        assert by_id["evorun_winner"].validator_passed_count == 2
        assert by_id["evorun_winner"].best_fitness == pytest.approx(1.3)
        assert by_id["evorun_loser"].validator_passed_count == 0
        assert by_id["evorun_loser"].best_fitness == pytest.approx(0.4)

    def test_non_finite_fitness_is_ignored(self, db: Session) -> None:
        """compute_fitness returns -inf when no training fold yields a
        finite Sharpe. Such a value must not become a run's "best"; if
        it did, the list endpoint would fail to serialise it (FastAPI
        returns 500 for non-finite floats) and the whole page would be
        unusable."""
        mixed = self._run(db, "evorun_mixed", hours_after_t0=0)
        self._genome(db, mixed, fitness=float("-inf"), idx=0)
        self._genome(db, mixed, fitness=0.3, idx=1)
        all_inf = self._run(db, "evorun_all_inf", hours_after_t0=1)
        self._genome(db, all_inf, fitness=float("-inf"))

        by_id = self._by_id(evolution_service.list_runs(db)[0])

        assert by_id["evorun_mixed"].best_fitness == pytest.approx(0.3)
        assert by_id["evorun_all_inf"].best_fitness is None

    def test_total_counts_runs_not_genomes(self, db: Session) -> None:
        busy = self._run(db, "evorun_busy", hours_after_t0=0)
        for i in range(5):
            self._genome(db, busy, fitness=0.1 * i, validator_passed=True, idx=i)
        self._run(db, "evorun_empty", hours_after_t0=1)

        rows, total = evolution_service.list_runs(db)

        assert total == 2
        assert sorted(self._ids(rows)) == ["evorun_busy", "evorun_empty"]

    # ── sorting ─────────────────────────────────────────────────────

    def _seed_three_runs(self, db: Session) -> None:
        # oldest: strong fitness, 1 pass; middle: no genomes yet;
        # newest: weak fitness, 2 passes.
        oldest = self._run(db, "evorun_oldest", hours_after_t0=0)
        self._genome(db, oldest, fitness=1.5, validator_passed=True)
        self._run(db, "evorun_middle", hours_after_t0=1)
        newest = self._run(db, "evorun_newest", hours_after_t0=2)
        self._genome(db, newest, fitness=0.2, validator_passed=True, idx=0)
        self._genome(db, newest, fitness=0.1, validator_passed=True, idx=1)

    def test_default_sort_is_still_newest_first(self, db: Session) -> None:
        self._seed_three_runs(db)

        rows, _ = evolution_service.list_runs(db)

        assert self._ids(rows) == ["evorun_newest", "evorun_middle", "evorun_oldest"]

    def test_sort_by_created_at_ascending(self, db: Session) -> None:
        self._seed_three_runs(db)

        rows, _ = evolution_service.list_runs(
            db, sort_by="created_at", sort_order="asc"
        )

        assert self._ids(rows) == ["evorun_oldest", "evorun_middle", "evorun_newest"]

    def test_sort_by_best_fitness_desc_puts_runs_without_fitness_last(
        self, db: Session
    ) -> None:
        self._seed_three_runs(db)

        rows, _ = evolution_service.list_runs(db, sort_by="best_fitness")

        assert self._ids(rows) == ["evorun_oldest", "evorun_newest", "evorun_middle"]

    def test_sort_by_best_fitness_asc_still_puts_runs_without_fitness_last(
        self, db: Session
    ) -> None:
        self._seed_three_runs(db)

        rows, _ = evolution_service.list_runs(
            db, sort_by="best_fitness", sort_order="asc"
        )

        assert self._ids(rows) == ["evorun_newest", "evorun_oldest", "evorun_middle"]

    def test_sort_by_validator_passed_count_desc(self, db: Session) -> None:
        self._seed_three_runs(db)

        rows, _ = evolution_service.list_runs(db, sort_by="validator_passed_count")

        assert self._ids(rows) == ["evorun_newest", "evorun_oldest", "evorun_middle"]
        assert [r.validator_passed_count for r in rows] == [2, 1, 0]

    def test_sort_by_validator_passed_count_asc(self, db: Session) -> None:
        self._seed_three_runs(db)

        rows, _ = evolution_service.list_runs(
            db, sort_by="validator_passed_count", sort_order="asc"
        )

        assert [r.validator_passed_count for r in rows] == [0, 1, 2]

    def test_ties_are_broken_newest_first(self, db: Session) -> None:
        for hours in (0, 2, 1):
            run = self._run(db, f"evorun_h{hours}", hours_after_t0=hours)
            self._genome(db, run, fitness=0.7, validator_passed=True)

        for sort_by in ("best_fitness", "validator_passed_count"):
            for sort_order in ("desc", "asc"):
                rows, _ = evolution_service.list_runs(
                    db, sort_by=sort_by, sort_order=sort_order
                )
                assert self._ids(rows) == ["evorun_h2", "evorun_h1", "evorun_h0"], (
                    sort_by,
                    sort_order,
                )

    def test_sort_is_applied_before_pagination(self, db: Session) -> None:
        """The run with the best fitness is the OLDEST one, so under the
        default order it lands on the last page. Sorting by best fitness
        must bring it to page 1. A per-page sort can't do that."""
        self._seed_three_runs(db)

        page1, total = evolution_service.list_runs(
            db, skip=0, limit=1, sort_by="best_fitness"
        )
        page3, _ = evolution_service.list_runs(
            db, skip=2, limit=1, sort_by="best_fitness"
        )

        assert total == 3
        assert self._ids(page1) == ["evorun_oldest"]
        assert self._ids(page3) == ["evorun_middle"]

    def test_filters_compose_with_outcome_sort(self, db: Session) -> None:
        eur = self._run(db, "evorun_eur", hours_after_t0=0)
        self._genome(db, eur, fitness=2.0, validator_passed=True)
        aud = self._run(db, "evorun_aud", hours_after_t0=1, instrument="AUD_USD")
        self._genome(db, aud, fitness=0.5, validator_passed=True)

        rows, total = evolution_service.list_runs(
            db, instrument="AUD_USD", sort_by="best_fitness"
        )

        assert total == 1
        assert self._ids(rows) == ["evorun_aud"]

    def test_pm_brief_winner_is_identifiable_from_the_first_page(
        self, db: Session
    ) -> None:
        """The ticket's scenario. The PM brief on 2026-10-27 said "AUD_USD/M30
        produced the first validator-passing genome in 48h (fitness 1.264)".
        That run has to stand out in the list without clicking in, and
        sorting by validator passes has to put it first even when newer
        runs push it off page 1."""
        winner = self._run(
            db,
            "evorun_20261027_dcef6ac7",
            hours_after_t0=0,
            instrument="AUD_USD",
            granularity="M30",
        )
        self._genome(db, winner, fitness=0.81, validator_passed=False, gen_index=2)
        self._genome(db, winner, fitness=1.264, validator_passed=True, gen_index=11)
        # Twelve newer runs today, none with a validator pass, which is
        # enough to push the winner off a 10-row first page.
        for i in range(12):
            run = self._run(
                db,
                f"evorun_20261027_other{i:02d}",
                hours_after_t0=1 + i,
                instrument="AUD_USD" if i % 2 else "EUR_USD",
                granularity="M30",
            )
            self._genome(db, run, fitness=0.05 * i, validator_passed=False)

        default_page1, _ = evolution_service.list_runs(db, limit=10)
        assert "evorun_20261027_dcef6ac7" not in self._ids(default_page1)

        sorted_page1, total = evolution_service.list_runs(
            db, limit=10, sort_by="validator_passed_count", sort_order="desc"
        )

        assert total == 13
        top = sorted_page1[0]
        assert top.run.id == "evorun_20261027_dcef6ac7"
        assert top.validator_passed_count == 1
        assert top.best_fitness == pytest.approx(1.264)
        assert all(r.validator_passed_count == 0 for r in sorted_page1[1:])


class TestStopRun:
    def test_stop_queued_run(self, db: Session) -> None:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        stopped = evolution_service.stop_run(db, run.id)
        assert stopped is not None
        assert stopped.status == models.EvolutionRunStatus.STOPPED
        assert stopped.stop_reason == "manual_stop"
        assert stopped.completed_at is not None

    def test_stop_already_completed_is_idempotent(self, db: Session) -> None:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        run.status = models.EvolutionRunStatus.COMPLETED
        db.commit()

        result = evolution_service.stop_run(db, run.id)
        assert result is not None
        assert result.status == models.EvolutionRunStatus.COMPLETED

    def test_stop_unknown_run(self, db: Session) -> None:
        assert evolution_service.stop_run(db, "evorun_nonexistent") is None


class TestRecoveryQueries:
    def test_find_orphaned_running(self, db: Session) -> None:
        run1 = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        run2 = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="GBP_USD")
        )
        run1.status = models.EvolutionRunStatus.RUNNING
        run2.status = models.EvolutionRunStatus.COMPLETED
        db.commit()

        orphaned = evolution_service.find_orphaned_running_runs(db)
        assert len(orphaned) == 1
        assert orphaned[0].id == run1.id

    def test_find_queued_returns_oldest_first(self, db: Session) -> None:
        # Create 3 with explicit timestamps
        runs = []
        for i in range(3):
            r = evolution_service.create_run(
                db, schemas.EvolutionRunCreate(instrument="EUR_USD")
            )
            r.created_at = datetime(2024, 1, i + 1, tzinfo=UTC)
            runs.append(r)
        db.commit()

        queued = evolution_service.find_queued_runs(db)
        # Oldest first
        assert queued[0].id == runs[0].id
        assert queued[-1].id == runs[-1].id


# ─────────────────────────────────────────────────────────────────────────
# SqlAlchemyPersister
# ─────────────────────────────────────────────────────────────────────────


def _make_genome(spec, fitness: float | None = None) -> Genome:
    from agentfx.api.models import GenomeOrigin

    g = Genome(spec=spec, origin=GenomeOrigin.SEED)
    if fitness is not None:
        g.set_fitness(fitness)
    return g


class TestSqlAlchemyPersisterUpdateRun:
    def test_status_transition(self, db: Session) -> None:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        persister = SqlAlchemyPersister(db)

        persister.update_run(run.id, status="running")
        db.refresh(run)
        assert run.status == models.EvolutionRunStatus.RUNNING

    def test_unknown_status_logged_not_raised(self, db: Session) -> None:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        persister = SqlAlchemyPersister(db)
        # Should NOT crash — just log and ignore
        persister.update_run(run.id, status="totally-fake")
        db.refresh(run)
        # Status unchanged
        assert run.status == models.EvolutionRunStatus.QUEUED

    def test_unknown_run_id_swallowed(self, db: Session) -> None:
        persister = SqlAlchemyPersister(db)
        # Must not raise — log and continue
        persister.update_run("evorun_does_not_exist", status="running")

    def test_multiple_fields_updated(self, db: Session) -> None:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        persister = SqlAlchemyPersister(db)

        now = datetime(2024, 5, 10, 12, 0, tzinfo=UTC)
        persister.update_run(
            run.id,
            status="completed",
            stop_reason="max_generations",
            best_genome_id="genome_X",
            llm_cost_usd=0.42,
            current_generation=15,
            completed_at=now,
        )
        db.refresh(run)
        assert run.status == models.EvolutionRunStatus.COMPLETED
        assert run.stop_reason == "max_generations"
        assert run.best_genome_id == "genome_X"
        assert float(run.llm_cost_usd) == pytest.approx(0.42)
        assert run.current_generation == 15
        # SQLite drops tz info on round-trip; compare wall-clock fields.
        # Postgres preserves tz (verified by integration tests against the
        # real test stack).
        assert run.completed_at.replace(tzinfo=None) == now.replace(tzinfo=None)


class TestSqlAlchemyPersisterSaveGeneration:
    @pytest.mark.parametrize(
        ("stored_leverage", "effective_leverage"), [(20, 20), (50, 30)]
    )
    def test_paper_leverage_snapshot_follows_source_evolution_run(
        self, db: Session, stored_leverage: int, effective_leverage: int
    ):
        run = evolution_service.create_run(
            db,
            schemas.EvolutionRunCreate(instrument="EUR_USD"),
        )
        run.config_json = {**run.config_json, "leverage": stored_leverage}
        db.commit()
        genome = _make_genome(MA_CROSSOVER_SEED, 1.5)
        SqlAlchemyPersister(db).save_generation(
            run.id,
            generation_index=0,
            genomes=[genome],
            llm_invoked=False,
            llm_call_id=None,
            best_fitness=1.5,
        )
        paper = models.Run(
            strategy_genome_id=genome.id, parameters={"instrument": run.instrument}
        )

        _snapshot_validated_leverage(db, paper)
        assert paper.parameters == {
            "instrument": "EUR_USD",
            "leverage": effective_leverage,
        }

        paper.strategy_genome_id = None
        _snapshot_validated_leverage(db, paper)
        assert paper.parameters["leverage"] == effective_leverage
        _snapshot_validated_leverage(db, legacy := models.Run(parameters={}))
        assert legacy.parameters["leverage"] == 30

    def test_save_assigns_genome_ids(self, db: Session) -> None:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        persister = SqlAlchemyPersister(db)

        genomes = [
            _make_genome(MA_CROSSOVER_SEED, 1.5),
            _make_genome(RSI_MEAN_REVERSION_SEED, 1.2),
        ]
        persister.save_generation(
            run.id,
            generation_index=0,
            genomes=genomes,
            llm_invoked=False,
            llm_call_id=None,
            best_fitness=1.5,
        )

        # Each input genome must now have a non-None id (orchestrator
        # contract — parent_ids tracking depends on this).
        for g in genomes:
            assert g.id is not None
            assert g.id.startswith("genome_gen_")

    def test_persists_generation_and_genomes(self, db: Session) -> None:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        persister = SqlAlchemyPersister(db)
        persister.save_generation(
            run.id,
            generation_index=0,
            genomes=[_make_genome(MA_CROSSOVER_SEED, 1.5)],
            llm_invoked=False,
            llm_call_id=None,
            best_fitness=1.5,
        )

        gens = db.scalars(select(models.Generation)).all()
        assert len(gens) == 1
        assert gens[0].run_id == run.id
        assert gens[0].index == 0
        assert gens[0].best_fitness == pytest.approx(1.5)

        genome_rows = db.scalars(select(models.StrategyGenome)).all()
        assert len(genome_rows) == 1
        assert genome_rows[0].generation_id == gens[0].id
        assert genome_rows[0].fitness == pytest.approx(1.5)
        assert genome_rows[0].dsl_json["version"] == 1

    def test_llm_invoked_flag_persisted(self, db: Session) -> None:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        persister = SqlAlchemyPersister(db)
        persister.save_generation(
            run.id,
            generation_index=3,
            genomes=[_make_genome(MA_CROSSOVER_SEED, 1.5)],
            llm_invoked=True,
            llm_call_id="llm_call_xyz",
            best_fitness=1.5,
        )
        gens = db.scalars(select(models.Generation)).all()
        assert gens[0].llm_invoked is True
        assert gens[0].llm_call_id == "llm_call_xyz"

    @pytest.mark.parametrize("risk_pct", [0.001, 0.005, 0.02])
    def test_run_summary_shows_stored_risk_without_rewriting_genome(
        self, db: Session, risk_pct: float
    ) -> None:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        payload = MA_CROSSOVER_SEED.model_dump(mode="json")
        payload["size"]["risk_pct"] = risk_pct
        genome = _make_genome(StrategySpec.from_stored_genome(payload), 1.5)
        SqlAlchemyPersister(db).save_generation(
            run.id,
            generation_index=0,
            genomes=[genome],
            llm_invoked=False,
            llm_call_id=None,
            best_fitness=1.5,
        )

        (row,) = evolution_service.list_run_genome_summaries(db, run.id)
        summary = schemas.StrategyGenomeSummary.model_validate(row)
        assert summary.risk_pct == risk_pct
        assert summary.fitness == 1.5
        assert "dsl_json" not in row
        assert db.get(models.StrategyGenome, genome.id).dsl_json == payload


class TestSqlAlchemyPersisterSaveValidation:
    def test_persists_folds_and_marks_genome(self, db: Session) -> None:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        persister = SqlAlchemyPersister(db)
        # Save one generation + genome first
        genome = _make_genome(MA_CROSSOVER_SEED, 1.5)
        persister.save_generation(
            run.id,
            generation_index=0,
            genomes=[genome],
            llm_invoked=False,
            llm_call_id=None,
            best_fitness=1.5,
        )

        # Build 4 fold evaluations for that genome
        folds = make_walk_forward_folds(
            datetime(2024, 1, 1, tzinfo=UTC),
            datetime(2024, 5, 1, tzinfo=UTC),
            k=4,
        )
        fold_evals = [
            FoldEvaluation(
                fold=f,
                metrics={
                    "sharpe": 1.5,
                    "max_drawdown": 0.05,
                    "hit_rate": 0.55,
                    "n_trades": 500,
                },
                passed_gate_b=True,
                gate_b_failures=[],
            )
            for f in folds
        ]

        evidence = {
            "trial_count": 3_075,
            "threshold": 0.95,
            "probability": 0.97,
            "raw_sharpe": 3.8,
            "sharpe_bar": 3.4,
            "passed": True,
            "reason": "Deflated Sharpe meets the threshold",
        }
        persister.save_validation(
            genome.id,
            folds=fold_evals,
            validator_passed=True,
            validation_failures=[],
            validation_dsr=evidence,
            walk_forward_checks=[
                {
                    "name": "aggregate_oos_gate_b",
                    "passed": True,
                    "failures": [],
                    "thresholds": {"min_trades": 300},
                    "metrics": {"n_trades": 500},
                }
            ],
        )

        fold_rows = db.scalars(select(models.ValidationFold)).all()
        assert len(fold_rows) == 4
        # OOS fold marked correctly
        oos_rows = [f for f in fold_rows if f.is_oos]
        assert len(oos_rows) == 1
        assert oos_rows[0].fold_index == 3

        # Genome row updated
        db.refresh(_orm_genome := db.get(models.StrategyGenome, genome.id))
        assert _orm_genome.validator_passed is True
        assert _orm_genome.validation_failures == []
        assert _orm_genome.validation_dsr == evidence
        walk_forward = _orm_genome.validation_walk_forward
        assert datetime.fromisoformat(walk_forward["validated_at"]).tzinfo is not None
        assert walk_forward["passed"] is True
        assert walk_forward["checks"][0]["passed"] is True
        detail = evolution_service.get_genome_with_lineage(db, run.id, genome.id)
        assert (
            schemas.StrategyGenomePublic.model_validate(
                detail
            ).validation_dsr.model_dump()
            == evidence
        )


class TestValidationAttemptLedger:
    def test_counts_overlap_against_shorter_window_and_survives_deletion(self, db):
        def run(instrument="EUR_USD", granularity="M1"):
            return evolution_service.create_run(
                db,
                schemas.EvolutionRunCreate(
                    instrument=instrument, granularity=granularity
                ),
            )

        persister = SqlAlchemyPersister(db)
        start = datetime(2024, 1, 1, tzinfo=UTC)

        def register(source, genomes, lo, hi):
            return persister.register_validation_attempts(
                source.id,
                genomes,
                (start + timedelta(days=lo), start + timedelta(days=hi)),
            )

        previous = run()
        assert register(previous, ["legacy-1", "legacy-2"], 0, 20) == 2
        assert register(run("GBP_USD"), ["other-pair"], 15, 25) == 1
        assert register(run(granularity="M5"), ["other-timeframe"], 15, 25) == 1
        assert register(run(), ["too-little-overlap"], 21, 31) == 1
        db.delete(previous)
        db.commit()
        # Overlap [15, 20) is exactly half of the shorter [15, 25);
        # the [21, 31) window overlaps by only 40%.
        assert register(run(), ["warm-start", "current-2"], 15, 25) == 4

    def test_replayed_genome_and_window_do_not_add_attempts(self, db):
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        persister = SqlAlchemyPersister(db)
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = start + timedelta(days=10)

        assert (
            persister.register_validation_attempts(run.id, ["existing"], (start, end))
            == 1
        )
        assert (
            persister.register_validation_attempts(
                run.id, ["existing", "new", "new"], (start, end)
            )
            == 2
        )
        assert (
            persister.register_validation_attempts(
                run.id, ["existing"], (start, end + timedelta(days=1))
            )
            == 3
        )

    def test_imported_shadows_cannot_register(self, db):
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        run.imported_from_run_id = "some-origin"
        db.commit()
        start = datetime(2024, 1, 1, tzinfo=UTC)
        with pytest.raises(ValueError, match="native evolution run"):
            SqlAlchemyPersister(db).register_validation_attempts(
                run.id, ["imported"], (start, start + timedelta(days=10))
            )


class TestSqlAlchemyPersisterLogDecision:
    def test_basic_log(self, db: Session) -> None:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        persister = SqlAlchemyPersister(db)
        persister.log_decision(
            run.id,
            agent_type="orchestrator",
            action="run_started",
            reasoning_text="kicking off",
        )
        rows = db.scalars(select(models.DecisionLog)).all()
        assert len(rows) == 1
        assert rows[0].action == "run_started"
        assert rows[0].agent_type == "orchestrator"
        assert rows[0].reasoning_text == "kicking off"

    def test_with_generation_link(self, db: Session) -> None:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        persister = SqlAlchemyPersister(db)
        # Generation must exist for the FK to be honoured (SQLite with
        # PRAGMA foreign_keys=ON enforces this).
        persister.save_generation(
            run.id,
            generation_index=2,
            genomes=[_make_genome(MA_CROSSOVER_SEED, 1.0)],
            llm_invoked=False,
            llm_call_id=None,
            best_fitness=1.0,
        )
        persister.log_decision(
            run.id,
            agent_type="ga",
            action="evaluate_generation",
            generation_index=2,
        )
        rows = db.scalars(select(models.DecisionLog)).all()
        assert len(rows) == 1
        assert rows[0].generation_id is not None
        assert rows[0].generation_id.endswith("_002")

    def test_with_llm_call_id(self, db: Session) -> None:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        persister = SqlAlchemyPersister(db)
        persister.log_decision(
            run.id,
            agent_type="llm",
            action="inject",
            llm_call_id="llm_abc",
        )
        rows = db.scalars(select(models.DecisionLog)).all()
        assert rows[0].llm_call_id == "llm_abc"


# ─────────────────────────────────────────────────────────────────────────
# get_genome_with_lineage
# ─────────────────────────────────────────────────────────────────────────


class TestGetGenomeWithLineage:
    def _seed_two_generations(self, db: Session) -> tuple[str, list[Genome]]:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        persister = SqlAlchemyPersister(db)
        # Gen 0 — seed parent
        parent = _make_genome(MA_CROSSOVER_SEED, 1.5)
        persister.save_generation(
            run.id,
            0,
            [parent],
            llm_invoked=False,
            llm_call_id=None,
            best_fitness=1.5,
        )

        # Gen 1 — child genome with parent_ids referencing the seed
        from agentfx.api.models import GenomeOrigin

        child = Genome(
            spec=MA_CROSSOVER_SEED,
            origin=GenomeOrigin.MUTATION,
            parent_ids=[parent.id],
        )
        child.set_fitness(1.6)
        persister.save_generation(
            run.id,
            1,
            [child],
            llm_invoked=False,
            llm_call_id=None,
            best_fitness=1.6,
        )
        return run.id, [parent, child]

    def test_unknown_genome_returns_none(self, db: Session) -> None:
        result = evolution_service.get_genome_with_lineage(
            db, "evorun_X", "genome_does_not_exist"
        )
        assert result is None

    def test_returns_genome_with_lineage_fields(self, db: Session) -> None:
        run_id, [parent, child] = self._seed_two_generations(db)
        result = evolution_service.get_genome_with_lineage(db, run_id, parent.id)
        assert result is not None
        assert result["id"] == parent.id
        assert result["origin"] == "seed"
        assert result["fitness"] == pytest.approx(1.5)
        # Child is reported in the lineage
        children_ids = [c["id"] for c in result["children"]]
        assert child.id in children_ids

    def test_run_id_mismatch_returns_none(self, db: Session) -> None:
        # genome's generation belongs to a different run
        run_id, [parent, _] = self._seed_two_generations(db)
        result = evolution_service.get_genome_with_lineage(
            db, "evorun_other", parent.id
        )
        assert result is None


# ─────────────────────────────────────────────────────────────────────────
# list_decisions
# ─────────────────────────────────────────────────────────────────────────


class TestListDecisions:
    def test_paginates_and_filters_by_agent_type(self, db: Session) -> None:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        persister = SqlAlchemyPersister(db)
        for i in range(5):
            persister.log_decision(
                run.id,
                agent_type="ga" if i % 2 == 0 else "llm",
                action=f"action_{i}",
            )

        items, total = evolution_service.list_decisions(db, run.id, agent_type="ga")
        assert total == 3  # 3 ga, 2 llm
        assert all(d.agent_type == "ga" for d in items)

    def test_pagination(self, db: Session) -> None:
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD")
        )
        persister = SqlAlchemyPersister(db)
        for i in range(10):
            persister.log_decision(run.id, agent_type="ga", action=f"a{i}")

        items, total = evolution_service.list_decisions(db, run.id, skip=3, limit=2)
        assert total == 10
        assert len(items) == 2


# ─────────────────────────────────────────────────────────────────────────
# find_prior_winners — tiered warm-start candidate selection
# ─────────────────────────────────────────────────────────────────────────


class TestFindPriorWinners:
    """The three-tier filter: validator_passed → fitness>0 → fitness>-50.

    Tier 3 is the load-bearing addition. Without it, a run whose best
    genome is net-negative produces zero warm-start candidates for the
    next run — even though that run is the latest, most-relevant signal
    in the DB. Hard search spaces (M1 majors at realistic spreads)
    routinely look like that for several iterations before the GA finds
    a profitable shape; throwing those signals away resets progress
    every time.
    """

    def _make_completed_run(
        self,
        db: Session,
        *,
        instrument: str = "EUR_USD",
        granularity: str = "M1",
    ) -> models.EvolutionRun:
        run = evolution_service.create_run(
            db,
            schemas.EvolutionRunCreate(instrument=instrument, granularity=granularity),
        )
        run.status = models.EvolutionRunStatus.COMPLETED
        db.commit()
        return run

    def _seed_genome(
        self,
        db: Session,
        *,
        run: models.EvolutionRun,
        fitness: float,
        validator_passed: bool | None = None,
        gen_index: int = 0,
        idx: int = 0,
        dsl_json: dict | None = None,
        origin: object | None = None,
    ) -> models.StrategyGenome:
        """Seed a genome. When `dsl_json` is None we generate a unique
        per-`idx` spec by perturbing MA_CROSSOVER_SEED's fast-window —
        otherwise dedup collapses all per-idx rows into one slot.

        `origin` defaults to GenomeOrigin.SEED for back-compat with
        existing tests. Plateau-exclusion tests pass
        GenomeOrigin.WARM_START to construct cascade-shaped scenarios.
        """
        from agentfx.api.models import GenomeOrigin

        gen_id = f"{run.id}_gen_{gen_index:03d}"
        existing = db.get(models.Generation, gen_id)
        if existing is None:
            db.add(models.Generation(id=gen_id, run_id=run.id, index=gen_index))
            db.commit()
        genome_id = f"genome_{run.id}_{gen_index:03d}_{idx:03d}"

        if dsl_json is None:
            # Each idx gets a structurally-distinct DSL by varying the
            # fast SMA window — otherwise the dedup-by-spec logic
            # collapses them into one slot.
            spec = MA_CROSSOVER_SEED.model_dump(mode="json")
            spec["entry"]["long"]["lhs"]["args"] = [10.0 + idx]
            spec["entry"]["short"]["lhs"]["args"] = [10.0 + idx]
            dsl_json = spec

        db.add(
            models.StrategyGenome(
                id=genome_id,
                generation_id=gen_id,
                dsl_json=dsl_json,
                origin=origin if origin is not None else GenomeOrigin.SEED,
                fitness=fitness,
                validator_passed=validator_passed,
            )
        )
        db.commit()
        return db.get(models.StrategyGenome, genome_id)

    def _mark_run_terminated(
        self,
        db: Session,
        *,
        run: models.EvolutionRun,
        stop_reason: str,
        best_genome_id: str,
    ) -> None:
        """Attach a stop_reason + best_genome_id to a completed run, the
        way the orchestrator does at end-of-loop. Plateau-exclusion
        tests need this so the picker can see "this run's elite came
        from warm-start AND the GA hit no_improvement"."""
        run.stop_reason = stop_reason
        run.best_genome_id = best_genome_id
        db.commit()

    def test_prior_winners_prefer_same_leverage_with_legacy_fallback(
        self, db: Session
    ) -> None:
        current = self._make_completed_run(db)
        legacy = self._make_completed_run(db)
        legacy.config_json = {**legacy.config_json, "leverage": 50}
        db.commit()
        current_genome = self._seed_genome(db, run=current, fitness=0.5, idx=0)
        legacy_genome = self._seed_genome(
            db, run=legacy, fitness=2.0, validator_passed=True, idx=1
        )

        candidates = SqlAlchemyPersister(db).find_prior_winners(
            instrument="EUR_USD", granularity="M1", leverage=30, limit=2
        )

        assert [row["id"] for row in candidates] == [
            current_genome.id,
            legacy_genome.id,
        ]

    def test_all_negative_run_returns_empty_after_tier3_removal(
        self, db: Session
    ) -> None:
        """Tier 3 (`fitness > -50`) was REMOVED in the 2026-06-19
        warm-start redesign. A run whose elites are all net-negative is
        no longer surfaced for warm-start — the orchestrator falls
        back to canonical seeds, which is strictly better than
        seeding the next run with confirmed-losing strategies.
        """
        run = self._make_completed_run(db)
        # Three negative-but-non-degenerate genomes — pre-redesign these
        # would have come back as tier-3 fallback.
        self._seed_genome(db, run=run, fitness=-0.38, idx=0)
        self._seed_genome(db, run=run, fitness=-0.51, idx=1)
        self._seed_genome(db, run=run, fitness=-2.10, idx=2)

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        # Tier 1 (validator_passed) and tier 2 (fitness>0) are both empty;
        # tier 3 is gone, so the result is empty.
        assert rows == []

    def test_degenerate_zero_trade_penalty_never_surfaces(self, db: Session) -> None:
        """Zero-trade genomes get fitness=−100 from the hard penalty.
        These must NEVER warm-start a future run — they're degenerate
        by construction (long == short condition, etc.). Under the
        2026-06-19 redesign tier 2's `fitness > 0` filter handles this
        naturally (no need for tier 3's explicit `>-50` floor)."""
        run = self._make_completed_run(db)
        self._seed_genome(db, run=run, fitness=-100.0, idx=0)  # zero-trade
        self._seed_genome(db, run=run, fitness=-95.5, idx=1)  # legacy float wobble
        self._seed_genome(db, run=run, fitness=-49.9, idx=2)  # pre-redesign tier-3 edge

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        # All three are below tier 2's `fitness > 0` cutoff → empty.
        assert rows == []

    def test_tier_ordering_validator_passed_wins_over_higher_fitness(
        self, db: Session
    ) -> None:
        """Tier 1 (validator_passed) must beat tier 2 even when the
        positive genome has higher raw fitness — generalisation > training."""
        run = self._make_completed_run(db)
        self._seed_genome(db, run=run, fitness=0.5, validator_passed=True, idx=0)
        self._seed_genome(db, run=run, fitness=10.0, validator_passed=False, idx=1)

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=1
        )
        assert len(rows) == 1
        assert rows[0]["fitness"] == pytest.approx(0.5)

    def test_tier2_used_when_no_validator_passes(self, db: Session) -> None:
        """With tier 3 removed and source-run diversity enforced in
        tier 2, a single run contributes at most ONE non-validator-
        passed spec. The negative-fitness genome from the same run is
        excluded both by the `fitness > 0` filter and (redundantly)
        by source-run diversity."""
        run = self._make_completed_run(db)
        self._seed_genome(db, run=run, fitness=0.3, idx=0)
        self._seed_genome(db, run=run, fitness=-0.5, idx=1)

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=2
        )
        # Only the positive-fitness genome qualifies.
        assert len(rows) == 1
        assert rows[0]["fitness"] == pytest.approx(0.3)

    def test_excludes_running_or_failed_runs(self, db: Session) -> None:
        run = self._make_completed_run(db)
        run.status = models.EvolutionRunStatus.RUNNING  # demote
        db.commit()
        self._seed_genome(db, run=run, fitness=0.5, idx=0)

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        assert rows == []

    def test_empty_db_returns_empty(self, db: Session) -> None:
        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        assert rows == []

    def test_dedupes_by_spec_content_so_one_elite_doesnt_fill_all_slots(
        self, db: Session
    ) -> None:
        """The historical b60473a incident: a prior run's elite was
        carried across 3 generations and the picker returned 3 rows
        with the SAME dsl_json. Updated for the 2026-06-19 redesign:
        the same source run also can't fill more than one slot for
        non-validator-passed picks (source-run diversity), so even if
        dedup didn't fire, the diversity rule alone would clamp the
        count. Uses positive-fitness values so tier 2 surfaces them."""
        run = self._make_completed_run(db)
        # Same canonical spec replicated three times (simulating the
        # elite carried across 3 generations of a prior run). Positive
        # fitness so it lives in tier 2 post-redesign.
        for i in range(3):
            self._seed_genome(db, run=run, fitness=0.5, gen_index=i, idx=0)
        # Source-run diversity caps this run's contribution at 1 spec
        # regardless of whether they're dedup'd or not.
        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        assert len(rows) == 1
        assert rows[0]["fitness"] == pytest.approx(0.5)

    def test_dedup_preserves_highest_fitness_representative(self, db: Session) -> None:
        """When the same spec appears multiple times at different
        fitnesses (e.g. elite scored under different generations'
        diversity penalties), dedup keeps the highest-fitness instance
        as the representative. Uses positive-fitness values so tier 2
        surfaces them post-redesign."""
        run = self._make_completed_run(db)
        self._seed_genome(db, run=run, fitness=0.2, gen_index=0, idx=0)
        self._seed_genome(db, run=run, fitness=0.7, gen_index=1, idx=0)
        self._seed_genome(db, run=run, fitness=0.4, gen_index=2, idx=0)

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        # Only one unique spec → exactly one row → highest fitness wins
        assert len(rows) == 1
        assert rows[0]["fitness"] == pytest.approx(0.7)


class TestFindPriorWinnersAntiCascade:
    """The 2026-06-19 staging cascade: every new evolution was warm-
    starting from the previous run's elite, that elite was inherited
    from the run before, and so on. Each run hit `no_improvement` at
    gen 5 because the GA couldn't beat its inherited starting point.
    Two structural defences:
      A. Plateau exclusion: skip runs whose best genome's origin is
         warm_start AND stop_reason is no_improvement.
      B. Source-run diversity: at most 1 spec per source run in
         non-validator-passed tiers.
    Validator_passed=True genomes ALWAYS bypass both defences — Gate B
    clearance is real edge regardless of how the surrounding run ended.
    """

    # Reuse the helpers from TestFindPriorWinners by composition.
    _helpers = TestFindPriorWinners()

    def _make_run(self, db: Session, **kw):
        return self._helpers._make_completed_run(db, **kw)

    def _seed(self, db: Session, **kw):
        return self._helpers._seed_genome(db, **kw)

    def _terminate(self, db: Session, **kw):
        return self._helpers._mark_run_terminated(db, **kw)

    # ─────────────────────────────────────────────────────────────
    # Plateau exclusion
    # ─────────────────────────────────────────────────────────────

    def test_cascade_run_excluded_warm_start_origin_plus_no_improvement(
        self, db: Session
    ) -> None:
        """The literal cascade case: run's best genome was inherited as
        a warm-start and the GA hit no_improvement. That elite is by
        definition a local optimum the GA couldn't escape — passing it
        forward re-creates the plateau in the next run.
        """
        from agentfx.api.models import GenomeOrigin

        run = self._make_run(db)
        # The elite was inherited via warm_start, and the run terminated
        # at no_improvement → cascade shape.
        elite = self._seed(
            db,
            run=run,
            fitness=0.5,
            idx=0,
            origin=GenomeOrigin.WARM_START,
        )
        self._terminate(
            db, run=run, stop_reason="no_improvement", best_genome_id=elite.id
        )

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        assert rows == [], (
            "Plateau filter must skip runs whose elite came from "
            "warm_start AND that hit no_improvement — propagating that "
            "elite is what caused the staging cascade."
        )

    def test_genuine_no_improvement_with_mutation_origin_excluded_by_layer2(
        self, db: Session
    ) -> None:
        """Layer 2 (2026-06-25 loophole fix) supersedes the old Layer-1-only
        semantics for this scenario.

        OLD behaviour (Layer 1 only): a run that hits no_improvement with a
        mutation-origin elite was NOT plateau-excluded because Layer 1 keys
        on origin == warm_start. This allowed the spec to launder into the
        next run's warm-start pool.

        NEW behaviour (Layer 2 added): ANY spec that was the best genome of
        a no_improvement run — regardless of origin — is added to
        `plateau_spec_keys` and excluded from the candidate pool. A
        mutation-origin elite that plateaued is a local optimum just as much
        as a warm_start-origin one.  Layer 1 still does NOT add this run to
        `plateau_run_ids` (origin is mutation, not warm_start) — the
        run-level exclusion is origin-keyed. But Layer 2 blocks the spec
        itself via `_add_until_full`'s `plateau_spec_keys` check.

        Net effect: the picker returns [] for a fresh run, correctly sending
        the orchestrator to canonical seeds rather than recycling a spec the
        GA already proved it cannot escape from.
        """
        from agentfx.api.models import GenomeOrigin

        run = self._make_run(db)
        elite = self._seed(
            db,
            run=run,
            fitness=1.2,
            idx=0,
            origin=GenomeOrigin.MUTATION,
        )
        self._terminate(
            db, run=run, stop_reason="no_improvement", best_genome_id=elite.id
        )

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        # Layer 2 blocks the spec — mutation elite of a no_improvement run
        # is a proven local optimum; the orchestrator should use canonical
        # seeds instead.
        assert rows == [], (
            "Layer 2 must block any spec that was the best genome of a "
            "no_improvement run, regardless of origin.  A mutation-origin "
            "elite that plateaued is still a local optimum."
        )

    def test_no_improvement_with_crossover_origin_excluded_by_layer2(
        self, db: Session
    ) -> None:
        """Same as the mutation case — crossover origin is genuine GA work,
        but if that work ended in a plateau (no_improvement), the spec
        itself is a local optimum. Layer 2 blocks it.

        This is specifically the UAT 2026-06-25 loophole case: Run 1 found
        a crossover elite, hit no_improvement. Under Layer 1 only, the
        spec survived.  Layer 2 closes that loophole by keying on the spec,
        not the origin.
        """
        from agentfx.api.models import GenomeOrigin

        run = self._make_run(db)
        elite = self._seed(
            db,
            run=run,
            fitness=0.8,
            idx=0,
            origin=GenomeOrigin.CROSSOVER,
        )
        self._terminate(
            db, run=run, stop_reason="no_improvement", best_genome_id=elite.id
        )

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        # Layer 2 blocks the crossover-origin plateau spec.
        assert rows == [], (
            "Layer 2 must exclude the crossover-origin plateau spec — "
            "this is the exact loophole from the UAT 2026-06-25 cascade."
        )

    def test_validator_passed_bypasses_plateau_exclusion(self, db: Session) -> None:
        """Hypothetical: a run hits no_improvement, its elite is
        warm_start origin (so it would normally be plateau-excluded),
        BUT that elite also has validator_passed=True. Gate B
        clearance is real OOS edge regardless of the surrounding
        run's termination state — must always be picked.
        """
        from agentfx.api.models import GenomeOrigin

        run = self._make_run(db)
        elite = self._seed(
            db,
            run=run,
            fitness=0.5,
            validator_passed=True,
            idx=0,
            origin=GenomeOrigin.WARM_START,
        )
        self._terminate(
            db, run=run, stop_reason="no_improvement", best_genome_id=elite.id
        )

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        # validator_passed wins despite the plateau-exclusion criteria
        assert len(rows) == 1
        assert rows[0]["fitness"] == pytest.approx(0.5)

    def test_other_stop_reasons_are_not_plateau_excluded(self, db: Session) -> None:
        """`max_generations` or `target_fitness_reached` runs are NOT
        plateau-excluded even when their elite came from warm_start —
        the GA didn't formally give up trying. We're conservative: only
        the explicit `no_improvement` signal triggers exclusion.
        """
        from agentfx.api.models import GenomeOrigin

        run = self._make_run(db)
        elite = self._seed(
            db,
            run=run,
            fitness=0.6,
            idx=0,
            origin=GenomeOrigin.WARM_START,
        )
        self._terminate(
            db, run=run, stop_reason="max_generations", best_genome_id=elite.id
        )

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        assert len(rows) == 1
        assert rows[0]["fitness"] == pytest.approx(0.6)

    # ─────────────────────────────────────────────────────────────
    # Source-run diversity
    # ─────────────────────────────────────────────────────────────

    def test_three_winners_from_one_run_capped_to_one_in_tier_2(
        self, db: Session
    ) -> None:
        """Run A has 3 structurally-distinct positive-fitness genomes.
        Source-run diversity caps its contribution to 1 in tier 2 —
        forces gen-0 of the next run to draw from multiple historical
        lineages.
        """
        run = self._make_run(db)
        self._seed(db, run=run, fitness=1.5, idx=0)
        self._seed(db, run=run, fitness=1.2, idx=1)
        self._seed(db, run=run, fitness=0.8, idx=2)

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        # 3 distinct specs but all from one run → cap at 1
        assert len(rows) == 1
        assert rows[0]["fitness"] == pytest.approx(1.5)

    def test_three_runs_each_with_winner_each_contribute_one(self, db: Session) -> None:
        """3 prior runs each with a positive-fitness elite. Source-run
        diversity allows 1 from each → fills the picker."""
        run_a = self._make_run(db)
        run_b = self._make_run(db)
        run_c = self._make_run(db)
        # Different fitness magnitudes — picker should pick top by
        # fitness within the diversity constraint.
        self._seed(db, run=run_a, fitness=1.0, idx=0)
        self._seed(db, run=run_b, fitness=2.0, idx=1)
        self._seed(db, run=run_c, fitness=1.5, idx=2)

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        assert len(rows) == 3
        # Highest fitness first; one from each run
        fitnesses = sorted([r["fitness"] for r in rows], reverse=True)
        assert fitnesses == [pytest.approx(2.0), pytest.approx(1.5), pytest.approx(1.0)]
        source_runs = {r["source_run_id"] for r in rows}
        assert len(source_runs) == 3

    def test_source_diversity_does_not_apply_to_validator_passed_picks(
        self, db: Session
    ) -> None:
        """Multiple validator_passed genomes from the SAME run are all
        real winners — Gate B clearance is per-genome, not per-run.
        Source-run diversity must not strip these."""
        run = self._make_run(db)
        self._seed(db, run=run, fitness=0.5, validator_passed=True, idx=0)
        self._seed(db, run=run, fitness=0.8, validator_passed=True, idx=1)
        self._seed(db, run=run, fitness=1.0, validator_passed=True, idx=2)

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        # All 3 validator-passed picks survive; source diversity does
        # NOT apply to tier 1.
        assert len(rows) == 3

    def test_validator_passed_then_tier2_uses_remaining_slots(
        self, db: Session
    ) -> None:
        """Run A has 1 validator_passed (tier 1) + 2 distinct positive
        non-validator (tier 2) genomes. Tier 1 takes its slot (no
        diversity cap on tier 1). Tier 2 then enforces 1-per-source
        and skips the other 2 from Run A since Run A is already
        represented. The validator-passed slot doesn't count against
        the diversity constraint for tier 2 — but the run IS already
        in `seen_source_runs` once tier 1 picks one of its specs."""
        run_a = self._make_run(db)
        run_b = self._make_run(db)
        # Run A: 1 validator-passed + 2 positive non-validator
        self._seed(db, run=run_a, fitness=0.5, validator_passed=True, idx=0)
        self._seed(db, run=run_a, fitness=1.5, idx=1)
        self._seed(db, run=run_a, fitness=1.2, idx=2)
        # Run B: 1 positive non-validator
        self._seed(db, run=run_b, fitness=0.9, idx=3)

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        # Expected:
        #   tier 1: Run A validator-passed (always included, fitness 0.5)
        #   tier 2: Run B's 0.9 (Run A is already in seen_source_runs
        #           from tier 1, so its non-validator-passed elites
        #           are diversity-skipped).
        assert len(rows) == 2
        fitnesses = sorted(r["fitness"] for r in rows)
        # validator-passed (0.5) + run B tier-2 pick (0.9)
        assert fitnesses[0] == pytest.approx(0.5)
        assert fitnesses[1] == pytest.approx(0.9)

    # ─────────────────────────────────────────────────────────────
    # Layer 2: canonical-spec exclusion (UAT 2026-06-25 loophole fix)
    # ─────────────────────────────────────────────────────────────

    def test_crossover_origin_no_improvement_spec_not_recycled(
        self, db: Session
    ) -> None:
        """UAT cascade 2026-06-25 loophole: Run 1 stops with
        no_improvement; its best genome has origin=crossover (genuine GA
        work, not warm_start), so Layer 1 (origin-keyed) does NOT exclude
        Run 1 from the pool.  Run 2 is seeded with that same DSL spec
        as a warm_start and also hits no_improvement → Layer 1 filters
        Run 2.  But Run 1's crossover genome is still a candidate and
        would be selected as warm_start for Run 3.

        Layer 2 fix: the crossover spec is in plateau_spec_keys (it was
        the best genome of a no_improvement run), so it must be rejected
        even when it appears in an otherwise-eligible run.  The picker
        must return [] for the new run.
        """
        from agentfx.api.models import GenomeOrigin

        plateau_dsl = MA_CROSSOVER_SEED.model_dump(mode="json")
        plateau_dsl["entry"]["long"]["lhs"]["args"] = [99.0]
        plateau_dsl["entry"]["short"]["lhs"]["args"] = [99.0]

        # Run 1: crossover origin, no_improvement (Layer 1 does NOT filter
        # this run — origin is crossover, not warm_start).
        run1 = self._make_run(db)
        elite1 = self._seed(
            db,
            run=run1,
            fitness=0.558,
            idx=0,
            origin=GenomeOrigin.CROSSOVER,
            dsl_json=plateau_dsl,
        )
        self._terminate(
            db, run=run1, stop_reason="no_improvement", best_genome_id=elite1.id
        )

        # Run 2: a different run that also holds the same DSL (e.g. it
        # was warm-started from Run 1's elite). Its genome has a
        # different origin but the same spec — Layer 2 must catch it.
        run2 = self._make_run(db)
        self._seed(
            db,
            run=run2,
            fitness=0.558,
            idx=0,
            origin=GenomeOrigin.SEED,
            dsl_json=plateau_dsl,
        )
        # Run 2 is NOT terminated with no_improvement — it's just a
        # completed run that happens to carry the same spec. Its genome
        # would survive Layer 1, but Layer 2 must block it because the
        # spec itself is plateau'd.

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        assert rows == [], (
            "Layer 2 must exclude any candidate whose canonical spec "
            "matches a no_improvement run's best genome, regardless of "
            "which run the candidate came from or what its origin is."
        )

    def test_uat_cascade_four_run_scenario(self, db: Session) -> None:
        """Exact reproduction of the UAT 2026-06-25 production cascade.

        Run 1 (clean slate): origin=crossover, fitness=0.558,
                             stop_reason=no_improvement.
        Runs 2/3/4: best genome = Run 1's DSL (warm_start origin),
                    stop_reason=no_improvement each time.
        Layer 1 filters Runs 2/3/4 (warm_start + no_improvement).
        Layer 1 does NOT filter Run 1 (crossover, not warm_start).
        Layer 2 must filter Run 1's spec from the candidate pool.

        After the fix, find_prior_winners for a 5th run returns [].
        """
        from agentfx.api.models import GenomeOrigin

        plateau_dsl = MA_CROSSOVER_SEED.model_dump(mode="json")
        plateau_dsl["entry"]["long"]["lhs"]["args"] = [55.0]
        plateau_dsl["entry"]["short"]["lhs"]["args"] = [55.0]

        # Run 1: genuine GA discovery, hits no_improvement.
        run1 = self._make_run(db)
        elite1 = self._seed(
            db,
            run=run1,
            fitness=0.558,
            idx=0,
            origin=GenomeOrigin.CROSSOVER,
            dsl_json=plateau_dsl,
        )
        self._terminate(
            db, run=run1, stop_reason="no_improvement", best_genome_id=elite1.id
        )

        # Runs 2, 3, 4: each warm-starts from Run 1's elite, each stops
        # at no_improvement. Best genome in each has same dsl_json.
        for run_n in range(2, 5):
            run = self._make_run(db)
            elite = self._seed(
                db,
                run=run,
                fitness=0.558,
                idx=0,
                origin=GenomeOrigin.WARM_START,
                dsl_json=plateau_dsl,
            )
            self._terminate(
                db, run=run, stop_reason="no_improvement", best_genome_id=elite.id
            )

        # A 5th run is about to start. Before the fix, Run 1's elite
        # would be selected as warm-start (origin=crossover survives
        # Layer 1). After the fix, Layer 2 blocks it.
        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        assert rows == [], (
            f"UAT 2026-06-25 cascade: expected empty warm-start pool "
            f"(all specs are plateau'd), got {rows}"
        )

    def test_layer2_does_not_block_different_spec_from_same_run(
        self, db: Session
    ) -> None:
        """Layer 2 is spec-keyed, not run-keyed. A no_improvement run's
        OTHER genomes (not the best_genome) that have a different DSL
        are NOT in plateau_spec_keys and must still be selectable.

        In practice, the picker filters by fitness > 0 and source-run
        diversity anyway, but the spec-exclusion itself must be surgical:
        only the exact plateau'd spec is excluded, not the entire run.
        """
        from agentfx.api.models import GenomeOrigin

        plateau_dsl = MA_CROSSOVER_SEED.model_dump(mode="json")
        plateau_dsl["entry"]["long"]["lhs"]["args"] = [77.0]
        plateau_dsl["entry"]["short"]["lhs"]["args"] = [77.0]

        other_dsl = MA_CROSSOVER_SEED.model_dump(mode="json")
        other_dsl["entry"]["long"]["lhs"]["args"] = [88.0]
        other_dsl["entry"]["short"]["lhs"]["args"] = [88.0]

        # Run A: no_improvement. Its best genome has the plateau DSL.
        # A different genome in the same run has a distinct DSL.
        run_a = self._make_run(db)
        elite_a = self._seed(
            db,
            run=run_a,
            fitness=0.3,
            idx=0,
            origin=GenomeOrigin.CROSSOVER,
            dsl_json=plateau_dsl,
        )
        # A second genome in the same run, with a better fitness and a
        # different spec. Not the best_genome, so NOT in plateau_spec_keys.
        self._seed(
            db,
            run=run_a,
            fitness=0.9,
            gen_index=1,
            idx=0,
            origin=GenomeOrigin.MUTATION,
            dsl_json=other_dsl,
        )
        self._terminate(
            db, run=run_a, stop_reason="no_improvement", best_genome_id=elite_a.id
        )

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        # The plateau_dsl (best_genome of the no_improvement run) is
        # excluded by Layer 2. The other_dsl genome from the same run
        # is NOT excluded — it wasn't the best genome.
        # However: Run A is now in seen_source_runs from… wait — Layer 1
        # does NOT exclude Run A (origin=crossover, not warm_start).
        # Layer 2 excludes the plateau_dsl spec only.
        # The other_dsl genome from Run A has fitness 0.9 and a distinct
        # spec → it should surface as the single tier-2 pick.
        assert len(rows) == 1
        assert rows[0]["fitness"] == pytest.approx(0.9)

    def test_validator_passed_bypasses_layer2_spec_exclusion(self, db: Session) -> None:
        """A validator_passed genome whose DSL matches a plateau spec
        must still be picked — Gate B clearance overrides Layer 2 just
        as it overrides Layer 1.
        """
        from agentfx.api.models import GenomeOrigin

        plateau_dsl = MA_CROSSOVER_SEED.model_dump(mode="json")
        plateau_dsl["entry"]["long"]["lhs"]["args"] = [42.0]
        plateau_dsl["entry"]["short"]["lhs"]["args"] = [42.0]

        # Run A: crossover, no_improvement. Puts plateau_dsl into
        # plateau_spec_keys.
        run_a = self._make_run(db)
        elite_a = self._seed(
            db,
            run=run_a,
            fitness=0.4,
            idx=0,
            origin=GenomeOrigin.CROSSOVER,
            dsl_json=plateau_dsl,
        )
        self._terminate(
            db, run=run_a, stop_reason="no_improvement", best_genome_id=elite_a.id
        )

        # Run B: a separate run that has the same DSL BUT with
        # validator_passed=True. Gate B clearance is real OOS edge.
        run_b = self._make_run(db)
        self._seed(
            db,
            run=run_b,
            fitness=0.4,
            idx=0,
            origin=GenomeOrigin.SEED,
            validator_passed=True,
            dsl_json=plateau_dsl,
        )
        # Run B is completed without no_improvement — it ran fully.

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        # validator_passed bypasses Layer 2 — the spec is plateau'd but
        # Gate B clearance is real edge.
        assert len(rows) == 1
        assert rows[0]["fitness"] == pytest.approx(0.4)

    # ─────────────────────────────────────────────────────────────
    # Integration with config-match (already existing)
    # ─────────────────────────────────────────────────────────────

    def test_plateau_filter_runs_alongside_config_match(self, db: Session) -> None:
        """The two filters compose cleanly: a run must match the
        rubric AND not be plateau-cascaded to contribute."""
        from agentfx.api.models import GenomeOrigin

        # Run A: matching rubric, plateau-cascaded → excluded
        run_a = self._make_run(db)
        elite_a = self._seed(
            db, run=run_a, fitness=1.5, idx=0, origin=GenomeOrigin.WARM_START
        )
        self._terminate(
            db, run=run_a, stop_reason="no_improvement", best_genome_id=elite_a.id
        )

        # Run B: matching rubric, genuine progress → included
        run_b = self._make_run(db)
        elite_b = self._seed(
            db, run=run_b, fitness=0.7, idx=1, origin=GenomeOrigin.MUTATION
        )
        self._terminate(
            db, run=run_b, stop_reason="max_generations", best_genome_id=elite_b.id
        )

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        # Only Run B survives; Run A is plateau-excluded.
        assert len(rows) == 1
        assert rows[0]["fitness"] == pytest.approx(0.7)
        assert rows[0]["source_run_id"] == run_b.id


class TestFindPriorWinnersConfigMatch:
    """Cross-config fitness comparison guard — staging 2026-06-17.

    A run that scored fitness under one evaluation rubric (e.g. 1 year
    of data, min_cagr_pct=0.10) is not directly comparable to a run
    under a different rubric (2 years, min_cagr_pct=0.15). Without
    filtering by config, the picker chases ghosts: every new run keeps
    warm-starting from the loosest prior run's "winners" even when
    they re-evaluate to deeply negative fitness on the new run's harder
    rubric. The filter ensures only runs scored under the SAME rubric
    contribute warm-start candidates.
    """

    def _run_with_config(
        self,
        db: Session,
        *,
        data_window_start: str,
        data_window_end: str,
        min_cagr_pct: float,
        instrument: str = "EUR_USD",
        granularity: str = "M1",
    ) -> models.EvolutionRun:
        """Create a completed run whose config_json carries the given
        eval-rubric fields. Uses raw model construction since
        create_run's schema layer doesn't expose effective_* fields
        (those are populated by the worker at run-start)."""
        run = evolution_service.create_run(
            db,
            schemas.EvolutionRunCreate(instrument=instrument, granularity=granularity),
        )
        run.status = models.EvolutionRunStatus.COMPLETED
        # Match the field names the picker queries via
        # config_json["..."].astext — these mirror what
        # evolution_runner.py writes at run-start.
        cfg = dict(run.config_json or {})
        cfg["effective_data_window_start"] = data_window_start
        cfg["effective_data_window_end"] = data_window_end
        cfg["min_cagr_pct"] = min_cagr_pct
        run.config_json = cfg
        # SQLAlchemy doesn't track in-place mutations of JSON columns —
        # mark dirty so the change persists.
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(run, "config_json")
        db.commit()
        return run

    def _seed_unique_genome(
        self,
        db: Session,
        *,
        run: models.EvolutionRun,
        fitness: float,
        idx: int,
    ) -> None:
        gen_id = f"{run.id}_gen_000"
        existing = db.get(models.Generation, gen_id)
        if existing is None:
            db.add(models.Generation(id=gen_id, run_id=run.id, index=0))
            db.commit()
        spec = MA_CROSSOVER_SEED.model_dump(mode="json")
        # Make each idx structurally unique so dedup doesn't collapse
        # them — picker would otherwise see only one row.
        spec["entry"]["long"]["lhs"]["args"] = [10.0 + idx]
        spec["entry"]["short"]["lhs"]["args"] = [10.0 + idx]
        from agentfx.api.models import GenomeOrigin

        db.add(
            models.StrategyGenome(
                id=f"genome_{run.id}_000_{idx:03d}",
                generation_id=gen_id,
                dsl_json=spec,
                origin=GenomeOrigin.SEED,
                fitness=fitness,
            )
        )
        db.commit()

    def test_filter_excludes_runs_with_different_data_window(self, db: Session) -> None:
        # Run A scored against a 1-year window. Run B against 2 years.
        # When asking for prior winners under the 2-year rubric, only
        # Run B's genomes should qualify even though Run A has higher
        # raw fitness (which it would, since smaller windows yield
        # easier-to-fit Sharpe numbers).
        run_a = self._run_with_config(
            db,
            data_window_start="2023-07-01T00:00:00+00:00",
            data_window_end="2024-07-01T00:00:00+00:00",
            min_cagr_pct=0.15,
        )
        run_b = self._run_with_config(
            db,
            data_window_start="2023-07-01T00:00:00+00:00",
            data_window_end="2025-07-01T00:00:00+00:00",
            min_cagr_pct=0.15,
        )
        self._seed_unique_genome(db, run=run_a, fitness=1.5, idx=0)  # higher
        self._seed_unique_genome(db, run=run_b, fitness=0.4, idx=1)  # lower

        rows = evolution_service.find_prior_winners(
            db,
            instrument="EUR_USD",
            granularity="M1",
            limit=3,
            data_window_start=datetime.fromisoformat("2023-07-01T00:00:00+00:00"),
            data_window_end=datetime.fromisoformat("2025-07-01T00:00:00+00:00"),
            min_cagr_pct=0.15,
        )
        assert len(rows) == 1
        assert rows[0]["source_run_id"] == run_b.id
        assert rows[0]["fitness"] == pytest.approx(0.4)

    def test_filter_excludes_runs_with_different_min_cagr(self, db: Session) -> None:
        # Same data window, different min_cagr_pct. Run with looser
        # 0.10 threshold can produce a higher fitness for a genome
        # that wouldn't clear 0.15 — it must be excluded.
        run_loose = self._run_with_config(
            db,
            data_window_start="2023-07-01T00:00:00+00:00",
            data_window_end="2025-07-01T00:00:00+00:00",
            min_cagr_pct=0.10,
        )
        run_strict = self._run_with_config(
            db,
            data_window_start="2023-07-01T00:00:00+00:00",
            data_window_end="2025-07-01T00:00:00+00:00",
            min_cagr_pct=0.15,
        )
        self._seed_unique_genome(db, run=run_loose, fitness=1.5, idx=0)
        self._seed_unique_genome(db, run=run_strict, fitness=0.4, idx=1)

        rows = evolution_service.find_prior_winners(
            db,
            instrument="EUR_USD",
            granularity="M1",
            limit=3,
            data_window_start=datetime.fromisoformat("2023-07-01T00:00:00+00:00"),
            data_window_end=datetime.fromisoformat("2025-07-01T00:00:00+00:00"),
            min_cagr_pct=0.15,
        )
        assert len(rows) == 1
        assert rows[0]["source_run_id"] == run_strict.id

    def test_no_config_args_preserves_legacy_behaviour(self, db: Session) -> None:
        # Without config args, the picker behaves as before: all
        # completed runs match. Required for legacy callers and tests
        # that don't care about config-match.
        run_a = self._run_with_config(
            db,
            data_window_start="2023-07-01T00:00:00+00:00",
            data_window_end="2024-07-01T00:00:00+00:00",
            min_cagr_pct=0.10,
        )
        run_b = self._run_with_config(
            db,
            data_window_start="2023-07-01T00:00:00+00:00",
            data_window_end="2025-07-01T00:00:00+00:00",
            min_cagr_pct=0.15,
        )
        self._seed_unique_genome(db, run=run_a, fitness=1.5, idx=0)
        self._seed_unique_genome(db, run=run_b, fitness=0.4, idx=1)

        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        # Both runs included; highest fitness wins ordering
        assert len(rows) == 2
        assert rows[0]["fitness"] == pytest.approx(1.5)
        assert rows[1]["fitness"] == pytest.approx(0.4)


class TestFindPriorWinnersImportIsolation:
    """v0.7.x cross-user sharing (Wilson 2026-08-08).

    Imported shadow evolution runs must NEVER seed the importer's
    future evolutions via warm-start. The importer can still deploy
    the imported genome directly to paper via the approval queue —
    but a fresh evolution the importer starts should behave as if
    the import never happened.

    Before the explicit `imported_from_email IS NULL` filter, imports
    were excluded only because their config_json shape didn't match
    the rubric-match keys (`data_window_start` etc.) — a brittle
    accident. These tests lock in the explicit isolation.
    """

    def _run_with_import_attr(
        self,
        db: Session,
        *,
        instrument: str = "EUR_USD",
        granularity: str = "M1",
        imported_from_email: str | None = None,
    ) -> models.EvolutionRun:
        run = evolution_service.create_run(
            db,
            schemas.EvolutionRunCreate(instrument=instrument, granularity=granularity),
        )
        run.status = models.EvolutionRunStatus.COMPLETED
        run.imported_from_email = imported_from_email
        db.commit()
        return run

    def _seed(
        self,
        db: Session,
        *,
        run: models.EvolutionRun,
        fitness: float,
        idx: int = 0,
    ) -> models.StrategyGenome:
        from agentfx.api.models import GenomeOrigin

        gen_id = f"{run.id}_gen_000"
        if db.get(models.Generation, gen_id) is None:
            db.add(models.Generation(id=gen_id, run_id=run.id, index=0))
            db.commit()
        genome_id = f"genome_{run.id}_000_{idx:03d}"
        spec = MA_CROSSOVER_SEED.model_dump(mode="json")
        spec["entry"]["long"]["lhs"]["args"] = [10.0 + idx]
        spec["entry"]["short"]["lhs"]["args"] = [10.0 + idx]
        db.add(
            models.StrategyGenome(
                id=genome_id,
                generation_id=gen_id,
                dsl_json=spec,
                origin=GenomeOrigin.SEED,
                fitness=fitness,
            )
        )
        db.commit()
        return db.get(models.StrategyGenome, genome_id)

    def test_native_run_still_included(self, db: Session) -> None:
        """Baseline: with no imports, the picker still returns the
        native run (proves the new filter doesn't accidentally drop
        legitimate candidates)."""
        native = self._run_with_import_attr(db)
        self._seed(db, run=native, fitness=1.5)
        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        assert len(rows) == 1
        assert rows[0]["fitness"] == pytest.approx(1.5)

    def test_imported_run_excluded(self, db: Session) -> None:
        """Core isolation contract: a shadow run with
        `imported_from_email` set is NEVER a warm-start candidate,
        no matter how high its fitness."""
        imported = self._run_with_import_attr(db, imported_from_email="alice@peer.com")
        self._seed(db, run=imported, fitness=999.0)  # highest possible
        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        assert rows == [], (
            "imported shadow runs must be excluded from warm-start candidates by design"
        )

    def test_mixed_native_and_imported_only_native_returned(self, db: Session) -> None:
        """When native and imported runs coexist for the same pair,
        the picker returns ONLY the native ones."""
        native = self._run_with_import_attr(db)
        imported = self._run_with_import_attr(db, imported_from_email="alice@peer.com")
        self._seed(db, run=native, fitness=0.5, idx=0)
        self._seed(db, run=imported, fitness=1.5, idx=1)  # would win otherwise
        rows = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=3
        )
        assert len(rows) == 1
        assert rows[0]["fitness"] == pytest.approx(0.5), (
            "picker must skip the higher-fitness imported genome and "
            "pick only the native one"
        )


# ─────────────────────────────────────────────────────────────────────────
# Sealed final holdout: single use per lineage (AFX-151)
# ─────────────────────────────────────────────────────────────────────────


class TestSealedHoldoutLedger:
    START = datetime(2026, 5, 27, tzinfo=UTC)
    WINDOW = (START, START + timedelta(days=183))
    LATER = (START + timedelta(days=183), START + timedelta(days=366))

    def _run(self, db, instrument="EUR_USD", granularity="M1"):
        return evolution_service.create_run(
            db,
            schemas.EvolutionRunCreate(instrument=instrument, granularity=granularity),
        )

    def _genome(self, db, run, spec=MA_CROSSOVER_SEED, parents=(), index=0):
        """Save one genome in its own generation; returns its ID."""
        genome = _make_genome(spec, 1.5)
        genome.parent_ids = list(parents)
        SqlAlchemyPersister(db).save_generation(
            run.id,
            generation_index=index,
            genomes=[genome],
            llm_invoked=False,
            llm_call_id=None,
            best_fitness=1.5,
        )
        return genome.id

    def _finish(self, db, genome_id, status):
        SqlAlchemyPersister(db).save_validation(
            genome_id,
            folds=[],
            validator_passed=status == "passed",
            validation_failures=[],
            validation_holdout={
                "status": status,
                "reason": f"Sealed holdout {status}",
                "window_start": self.WINDOW[0].isoformat(),
                "window_end": self.WINDOW[1].isoformat(),
                "metrics": {"sharpe": 1.4, "n_trades": 120},
                "min_trades": 112,
                "failures": [],
                "blocked_by": None,
            },
        )

    def test_first_claim_is_recorded_before_any_verdict(self, db) -> None:
        run = self._run(db)
        genome_id = self._genome(db, run)

        assert (
            SqlAlchemyPersister(db).claim_holdout(run.id, genome_id, self.WINDOW)
            is None
        )

        [row] = db.scalars(select(models.HoldoutEvaluation)).all()
        assert row.genome_id == genome_id
        assert (row.instrument, row.granularity) == ("EUR_USD", "M1")
        assert row.spec_key == evolution_service.holdout_spec_key(
            MA_CROSSOVER_SEED.model_dump(mode="json")
        )
        assert row.passed is None  # spent, even if the backtest never returns

    def test_same_genome_cannot_be_judged_twice(self, db) -> None:
        run = self._run(db)
        genome_id = self._genome(db, run)
        persister = SqlAlchemyPersister(db)
        persister.claim_holdout(run.id, genome_id, self.WINDOW)

        blocker = persister.claim_holdout(run.id, genome_id, self.WINDOW)

        assert blocker == (
            "this genome was already judged on the holdout 2026-05-27 to 2026-11-26"
        )
        assert db.query(models.HoldoutEvaluation).count() == 1

    def test_crashed_attempt_still_blocks_a_retry(self, db) -> None:
        run = self._run(db)
        genome_id = self._genome(db, run)
        persister = SqlAlchemyPersister(db)
        persister.claim_holdout(run.id, genome_id, self.WINDOW)
        self._finish(db, genome_id, "error")

        assert db.scalars(select(models.HoldoutEvaluation)).one().passed is None
        assert persister.claim_holdout(run.id, genome_id, self.WINDOW) is not None

    def test_retuned_descendant_is_blocked_on_an_overlapping_holdout(self, db) -> None:
        run = self._run(db)
        persister = SqlAlchemyPersister(db)
        parent = self._genome(db, run)
        persister.claim_holdout(run.id, parent, self.WINDOW)
        self._finish(db, parent, "failed")

        # Two mutations down, in a later run that warm-started from it.
        later_run = self._run(db)
        child = self._genome(
            db, later_run, mutate_spec(MA_CROSSOVER_SEED, Random(1)), [parent]
        )
        grandchild = self._genome(
            db, later_run, mutate_spec(MA_CROSSOVER_SEED, Random(2)), [child], index=1
        )
        overlapping = (
            self.WINDOW[0] + timedelta(days=90),
            self.WINDOW[1] + timedelta(days=90),
        )

        blocker = persister.claim_holdout(later_run.id, grandchild, overlapping)

        assert blocker == (
            f"bred from genome {parent} after it was judged on the holdout "
            "2026-05-27 to 2026-11-26"
        )
        assert db.query(models.HoldoutEvaluation).count() == 1

    def test_parent_and_child_already_finalists_each_get_one_check(self, db) -> None:
        """Both were bred before either saw the holdout, so judging the
        parent first tells the child nothing: no retuning happened."""
        run = self._run(db)
        persister = SqlAlchemyPersister(db)
        parent = self._genome(db, run)
        child = self._genome(
            db, run, mutate_spec(MA_CROSSOVER_SEED, Random(1)), [parent], index=1
        )
        bred = datetime(2026, 11, 26, 9, tzinfo=UTC)
        for genome_id in (parent, child):
            db.get(models.StrategyGenome, genome_id).created_at = bred
        db.commit()

        assert persister.claim_holdout(run.id, parent, self.WINDOW) is None
        db.scalars(select(models.HoldoutEvaluation)).one().created_at = (
            bred + timedelta(hours=2)
        )
        db.commit()

        assert persister.claim_holdout(run.id, child, self.WINDOW) is None
        assert db.query(models.HoldoutEvaluation).count() == 2

    def test_fresh_offspring_of_a_common_seed_are_not_blocked(self, db) -> None:
        """A canonical seed judged in one run must not lock out every
        later run: its untested copy seeds new genomes as usual."""
        persister = SqlAlchemyPersister(db)
        first_run = self._run(db)
        persister.claim_holdout(first_run.id, self._genome(db, first_run), self.WINDOW)

        later_run = self._run(db)
        seed_copy = self._genome(db, later_run)  # same strategy, new ID
        offspring = self._genome(
            db,
            later_run,
            mutate_spec(MA_CROSSOVER_SEED, Random(3)),
            [seed_copy],
            index=1,
        )

        assert persister.claim_holdout(later_run.id, seed_copy, self.WINDOW) is not None
        assert persister.claim_holdout(later_run.id, offspring, self.WINDOW) is None

    def test_same_strategy_under_a_new_genome_id_is_blocked(self, db) -> None:
        persister = SqlAlchemyPersister(db)
        first_run = self._run(db)
        first = self._genome(db, first_run)
        persister.claim_holdout(first_run.id, first, self.WINDOW)
        # The ledger outlives the run it came from.
        db.delete(first_run)
        db.commit()

        second_run = self._run(db)
        rediscovered = self._genome(db, second_run)  # same spec, no parents

        blocker = persister.claim_holdout(second_run.id, rediscovered, self.WINDOW)
        assert blocker is not None
        assert f"the same strategy as genome {first}" in blocker

    def test_failed_strategy_is_rejected_on_every_later_holdout(self, db) -> None:
        run = self._run(db)
        persister = SqlAlchemyPersister(db)
        failed = self._genome(db, run)
        persister.claim_holdout(run.id, failed, self.WINDOW)
        self._finish(db, failed, "failed")

        again = self._genome(db, self._run(db))  # identical strategy
        blocker = persister.claim_holdout(run.id, again, self.LATER)

        assert blocker is not None
        assert "rejected permanently" in blocker

    def test_passed_lineage_may_face_a_later_unseen_holdout(self, db) -> None:
        run = self._run(db)
        persister = SqlAlchemyPersister(db)
        parent = self._genome(db, run)
        persister.claim_holdout(run.id, parent, self.WINDOW)
        self._finish(db, parent, "passed")

        child = self._genome(
            db, run, mutate_spec(MA_CROSSOVER_SEED, Random(1)), [parent], index=1
        )
        assert persister.claim_holdout(run.id, child, self.LATER) is None
        assert db.query(models.HoldoutEvaluation).count() == 2

    def test_unrelated_genome_pair_and_timeframe_are_independent(self, db) -> None:
        run = self._run(db)
        persister = SqlAlchemyPersister(db)
        persister.claim_holdout(run.id, self._genome(db, run), self.WINDOW)

        other = self._genome(db, run, RSI_MEAN_REVERSION_SEED, index=1)
        assert persister.claim_holdout(run.id, other, self.WINDOW) is None

        gbp = self._run(db, instrument="GBP_USD")
        assert (
            persister.claim_holdout(gbp.id, self._genome(db, gbp), self.WINDOW) is None
        )
        m5 = self._run(db, granularity="M5")
        assert persister.claim_holdout(m5.id, self._genome(db, m5), self.WINDOW) is None

    def test_unknown_genome_or_empty_window_raises(self, db) -> None:
        run = self._run(db)
        persister = SqlAlchemyPersister(db)
        with pytest.raises(ValueError, match="not found"):
            persister.claim_holdout(run.id, "genome_missing", self.WINDOW)
        with pytest.raises(ValueError, match="nonempty window"):
            persister.claim_holdout(
                run.id, self._genome(db, run), (self.START, self.START)
            )

    @pytest.mark.parametrize("status", ["passed", "failed"])
    def test_verdict_is_saved_and_shown_in_the_genome_output(self, db, status) -> None:
        run = self._run(db)
        genome_id = self._genome(db, run)
        SqlAlchemyPersister(db).claim_holdout(run.id, genome_id, self.WINDOW)
        self._finish(db, genome_id, status)

        row = db.scalars(select(models.HoldoutEvaluation)).one()
        assert row.passed is (status == "passed")
        detail = evolution_service.get_genome_with_lineage(db, run.id, genome_id)
        public = schemas.StrategyGenomePublic.model_validate(detail)
        assert public.validation_holdout.status == status
        assert public.validation_holdout.window_start == self.WINDOW[0]
        assert public.validation_holdout.window_end == self.WINDOW[1]
        assert public.validation_holdout.metrics == {"sharpe": 1.4, "n_trades": 120}
        assert public.validation_holdout.min_trades == 112

    def test_genome_that_never_reached_the_holdout_shows_none(self, db) -> None:
        run = self._run(db)
        genome_id = self._genome(db, run)
        SqlAlchemyPersister(db).save_validation(
            genome_id, folds=[], validator_passed=False, validation_failures=["x"]
        )
        detail = evolution_service.get_genome_with_lineage(db, run.id, genome_id)
        assert (
            schemas.StrategyGenomePublic.model_validate(detail).validation_holdout
            is None
        )

    @pytest.mark.parametrize("status", ["passed", "failed"])
    def test_holdout_tested_genomes_never_seed_another_run(self, db, status) -> None:
        """No re-seeding after a failure, and a pass must not steer
        evolution either: warm start skips both, by ID and by strategy."""
        persister = SqlAlchemyPersister(db)
        run = self._run(db)
        tested = self._genome(db, run)
        untested = self._genome(db, run, RSI_MEAN_REVERSION_SEED, index=1)
        run.status = models.EvolutionRunStatus.COMPLETED
        db.commit()
        persister.claim_holdout(run.id, tested, self.WINDOW)
        self._finish(db, tested, status)

        # The same strategy saved again under another ID, untested itself.
        twin_run = self._run(db)
        self._genome(db, twin_run)
        twin_run.status = models.EvolutionRunStatus.COMPLETED
        db.commit()

        picked = evolution_service.find_prior_winners(
            db, instrument="EUR_USD", granularity="M1", limit=5
        )
        assert [row["id"] for row in picked] == [untested]


# ─────────────────────────────────────────────────────────────────────────
# ±10% parameter robustness on the validation record (AFX-153)
# ─────────────────────────────────────────────────────────────────────────


class TestParameterRobustnessRecord:
    def _genome(self, db):
        run = evolution_service.create_run(
            db, schemas.EvolutionRunCreate(instrument="EUR_USD", granularity="M1")
        )
        genome = _make_genome(RSI_MEAN_REVERSION_SEED, 1.5)
        SqlAlchemyPersister(db).save_generation(
            run.id,
            generation_index=0,
            genomes=[genome],
            llm_invoked=False,
            llm_call_id=None,
            best_fitness=1.5,
        )
        return run, genome.id

    def test_per_parameter_results_are_saved_and_shown(self, db) -> None:
        run, genome_id = self._genome(db)
        evidence = RobustnessEvidence(
            status="failed",
            reason="Parameter robustness failed on 1 of 8 parameters: ...",
            perturbation=0.10,
            min_retention=0.5,
            max_drawdown_cap=0.10,
            baseline={"sharpe": 2.0, "cagr": 0.3},
            parameters=[
                RobustnessParameterResult(
                    path="entry.long.lhs.args[0]",
                    description="rsi argument 1",
                    baseline_value=14.0,
                    passed=False,
                    variants=[
                        RobustnessVariantResult(
                            direction="down",
                            value=13,
                            status="failed",
                            metrics={"sharpe": 0.3, "cagr": -0.02},
                            failures=["net return -2.0% is not profitable"],
                        ),
                        RobustnessVariantResult(
                            direction="up", value=15, status="passed"
                        ),
                    ],
                )
            ],
            failed_parameters=["entry.long.lhs.args[0]"],
        )
        SqlAlchemyPersister(db).save_validation(
            genome_id,
            folds=[],
            validator_passed=False,
            validation_failures=[evidence.reason],
            validation_robustness=asdict(evidence),
        )

        row = db.get(models.StrategyGenome, genome_id)
        assert row.validation_robustness == asdict(evidence)
        detail = evolution_service.get_genome_with_lineage(db, run.id, genome_id)
        public = schemas.StrategyGenomePublic.model_validate(detail)
        robustness = public.validation_robustness
        assert robustness.status == "failed"
        assert robustness.failed_parameters == ["entry.long.lhs.args[0]"]
        [param] = robustness.parameters
        assert (param.path, param.baseline_value, param.passed) == (
            "entry.long.lhs.args[0]",
            14.0,
            False,
        )
        assert [(v.direction, v.value, v.status) for v in param.variants] == [
            ("down", 13, "failed"),
            ("up", 15, "passed"),
        ]
        assert param.variants[0].metrics == {"sharpe": 0.3, "cagr": -0.02}

    def test_genome_that_never_reached_the_check_shows_none(self, db) -> None:
        run, genome_id = self._genome(db)
        SqlAlchemyPersister(db).save_validation(
            genome_id, folds=[], validator_passed=False, validation_failures=["x"]
        )
        detail = evolution_service.get_genome_with_lineage(db, run.id, genome_id)
        public = schemas.StrategyGenomePublic.model_validate(detail)
        assert public.validation_robustness is None
