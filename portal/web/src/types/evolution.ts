/**
 * TypeScript types matching the backend's evolution Pydantic schemas
 * (`src/agentfx/api/schemas/evolution.py`).
 *
 * Field names match the API exactly (snake_case) so JSON responses
 * deserialize without translation.
 */

// ─────────────────────────────────────────────────────────────────────
// Configuration sub-types
// ─────────────────────────────────────────────────────────────────────

export interface StopConditions {
  max_generations: number;
  max_wall_clock_seconds: number;
  target_fitness: number;
  /**
   * Opt-in: when true, the loop early-stops on training fitness ≥
   * target_fitness. Default false because training-fitness early-stop
   * routinely sacrifices a more-robust later-generation candidate.
   */
  enable_target_fitness_stop?: boolean;
  no_improvement_generations: number;
}

export interface OrchestratorConfig {
  instrument: string;
  granularity: string;
  population_size: number;
  llm_injection_every_n: number;
  n_llm_proposals: number;
  n_validation_folds: number;
  top_n_to_validate: number;
  crossover_prob: number;
  mutation_prob: number;
  elite_fraction: number;
  tournament_size: number;
  rng_seed: number;
  account_balance: number;
  position_size: number;
  spread_pips: number | null;
  /** New runs are capped at 30:1; historical configs may record more. */
  leverage: number;
  /** Gen-0 seeding controls — see backend OrchestratorConfig. */
  use_prior_winners?: boolean;
  n_prior_winners?: number;
  llm_seed_gen0?: boolean;
  n_llm_gen0_proposals?: number;
  /** Gate B override: min net CAGR per year (default 0.15 = 15%). */
  min_cagr_pct?: number;
}

// ─────────────────────────────────────────────────────────────────────
// Evolution run
// ─────────────────────────────────────────────────────────────────────

export type EvolutionRunStatus =
  | 'queued'
  | 'running'
  | 'completed'
  | 'failed'
  | 'stopped';

export interface EvolutionRun {
  id: string;
  status: EvolutionRunStatus;
  instrument: string;
  granularity: string;
  config_json: Record<string, unknown> & {
    data_years?: number;
    llm_budget_usd?: number;
    /** User-requested explicit window, as ISO strings. */
    data_window_start?: string;
    data_window_end?: string;
    /** Effective values pinned by the worker at run-start. Always set
     * once the run has actually started; used to display "what was
     * actually used" and to make the run reproducible weeks later. */
    effective_data_window_start?: string;
    effective_data_window_end?: string;
    /** AFX-151: the sealed final holdout after the effective window. */
    holdout_window_start?: string | null;
    holdout_window_end?: string | null;
    /** Legacy scalar — single spread for the whole run. Always set for
     * v0.3.0+ runs that completed snapshotting. v0.4.0 single-pair
     * runs still set this so portal back-compat isn't lost; the new
     * per-pair dict is the preferred reader when present. */
    effective_spread_pips?: number;
    /** v0.4.0+ per-pair spread dict. One entry per instrument the run
     * evaluates (today: always one; v0.5.0+ multi-symbol runs will
     * have many). Display this preferentially over the scalar. */
    effective_spread_pips_per_pair?: Record<string, number>;
    /** Set by the worker only when the run failed with a structured
     * reason (e.g. data_window_not_covered). Free-form human message
     * meant for the portal to surface verbatim. */
    failure_message?: string;
  };
  stop_conditions_json: Record<string, unknown>;
  stop_reason: string | null;
  current_generation: number;
  best_genome_id: string | null;
  llm_cost_usd: string;  // Decimal serializes as string
  process_pid: number | null;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
  /** v0.7.x cross-user genome sharing. Set on shadow evolution runs
   * created by importing a peer's `.agenome.json`. NULL for native
   * runs. UI uses these to render the "Imported strategies" section. */
  imported_from_email: string | null;
  imported_from_run_id: string | null;
}

/**
 * One row of `GET /evolution-runs` (AFX-37): the run plus per-run outcome
 * aggregates computed server-side. List-only. The detail endpoint returns
 * a plain `EvolutionRun`.
 */
export interface EvolutionRunListItem extends EvolutionRun {
  /** Genomes in this run that cleared the walk-forward validator (Gate B
   * on the held-out OOS fold). */
  validator_passed_count: number;
  /** Highest training fitness of any genome in the run, i.e. the peak of
   * the run-detail "Best Fitness by Generation" chart. Not restricted to
   * validator-passed genomes. Null until the first generation is scored. */
  best_fitness: number | null;
}

/** Server-side sort keys for `GET /evolution-runs` (`sort_by`). */
export type EvolutionRunSortField =
  | 'created_at'
  | 'validator_passed_count'
  | 'best_fitness';

export type SortOrder = 'asc' | 'desc';

export interface EvolutionRunListResponse {
  items: EvolutionRunListItem[];
  total: number;
  page: number;
  page_size: number;
}

export interface EvolutionRunCreateRequest {
  instrument: string;
  granularity?: string;
  data_years?: number;
  /** Pin the data window explicitly (ISO strings). When both are set,
   * the worker uses them verbatim and ignores `data_years`. Makes the
   * run reproducible regardless of when it's launched. */
  data_window_start?: string;
  data_window_end?: string;
  config?: Partial<OrchestratorConfig>;
  stop_conditions?: Partial<StopConditions>;
  llm_budget_usd?: number;
}

export interface EvolutionRunCreated {
  run_id: string;
  status: string;
  status_url: string;
  instrument: string;
  granularity: string;
  estimated_max_generations: number;
  created_at: string;
}

// ─────────────────────────────────────────────────────────────────────
// Generation
// ─────────────────────────────────────────────────────────────────────

export interface Generation {
  id: string;
  run_id: string;
  index: number;
  started_at: string | null;
  completed_at: string | null;
  llm_invoked: boolean;
  llm_call_id: string | null;
  best_fitness: number | null;
}

export interface GenerationListResponse {
  items: Generation[];
  total: number;
}

// ─────────────────────────────────────────────────────────────────────
// Strategy genome
// ─────────────────────────────────────────────────────────────────────

export type GenomeOrigin =
  | 'seed'
  | 'warm_start'
  | 'crossover'
  | 'mutation'
  | 'llm';

export interface ValidationFold {
  id: string;
  fold_index: number;
  fold_start: string;
  fold_end: string;
  is_oos: boolean;
  sharpe: number | null;
  max_drawdown: number | null;
  hit_rate: number | null;
  n_trades: number | null;
  cagr: number | null;
  passed_gate_b: boolean;
  // v0.4.0 regime tags. Null for legacy K=4 rows.
  regime_volatility: string | null;
  regime_trend: string | null;
  regime_direction: string | null;
}

/**
 * The DSL spec — kept loosely-typed because the structure is recursive
 * (AND/OR conditions can nest). The DslTree component handles the
 * walking; everywhere else just treats this as opaque JSON.
 */
export type DslSpec = {
  version?: number;
  entry?: {
    long?: DslCondition | null;
    short?: DslCondition | null;
  };
  exit?: {
    stop_pips?: number;
    target_pips?: number;
    max_hold_bars?: number;
    /** v0.4.0+ — minimum bars a position must hold before any exit
     * path can fire. Defaults to 0 (legacy behaviour where exits can
     * fire on the very next bar after entry). Set to non-zero on
     * minute timeframes to suppress over-trading. */
    min_hold_bars?: number;
    opposite_signal?: boolean;
  };
  size?: { risk_pct?: number };
  [k: string]: unknown;
};

export type DslExpr =
  | number
  | { ind: string; args: number[] };

export type DslComparison = {
  lhs: DslExpr;
  cmp: '>' | '<' | '>=' | '<=' | 'crosses_above' | 'crosses_below';
  rhs: DslExpr;
};

export type DslLogical = {
  op: 'AND' | 'OR';
  args: DslCondition[];
};

export type DslCondition = DslComparison | DslLogical;

export interface GenomeChild {
  id: string;
  generation_index: number;
}

/**
 * Lightweight projection of a genome — used for the run-wide lineage tree.
 * Excludes the heavy `dsl_json` blob and validation folds; click through to
 * the full `StrategyGenome` via `getGenome(runId, id)` for drill-in.
 */
export interface StrategyGenomeSummary {
  id: string;
  generation_index: number;
  parent_ids: string[];
  origin: GenomeOrigin;
  fitness: number | null;
  validator_passed: boolean | null;
  risk_pct: number | null;
}

export interface StrategyGenomeSummaryList {
  items: StrategyGenomeSummary[];
  total: number;
}

/**
 * Result of the on-demand backtest endpoint
 * (`GET /evolution-runs/{run_id}/genomes/{id}/backtest`).
 *
 * Shapes for `trades` and `signals` are intentionally loose (Record) so
 * the existing Trade / TradeSignal interfaces from `types/optimization.ts`
 * can be used directly — the snake_case → camelCase mapping happens in
 * the API-client layer, mirroring the trial-detail flow.
 */
export interface GenomeBacktestSizing {
  account_balance: number;
  account_currency: string;
  leverage: number;
  leverage_cap_hits: number;
  is_dsl_risk_sized: boolean;
  /**
   * Compounded sizing block (added when capture_signals=True). The
   * `starting_balance` is the initial capital; `ending_balance` is what
   * the running balance worked down to after every closed trade's net
   * P&L was applied; `peak_balance` is the high-water mark along the
   * way. `compounded=true` means subsequent trades were sized against
   * the running balance, not the static starting capital.
   */
  starting_balance?: number;
  ending_balance?: number;
  peak_balance?: number;
  compounded?: boolean;
}

/** Which slice the backtest endpoint covered. `training` matches what
 * the GA's fitness saw (folds 0..K-2). `oos` matches Gate B's held-out
 * final fold. `full` is the entire effective data window. */
export type GenomeBacktestWindow = 'training' | 'oos' | 'full';

export interface GenomeBacktestResult {
  run_id: string;
  genome_id: string;
  instrument: string;
  granularity: string;
  /** Echo of the requested `?window=…` query param. Required so the
   * portal can label the view, tint the chart, and avoid mixing
   * training and OOS data in the same components by mistake. */
  window: GenomeBacktestWindow;
  data_range_start: string;
  data_range_end: string;
  metrics: Record<string, number>;
  trades: Record<string, unknown>[];
  signals: Record<string, unknown>[];
  sizing?: GenomeBacktestSizing;
}

/** Per-fold training metrics + the penalty chain that turned raw
 * fitness into final fitness. Populated for every genome the GA scored
 * (carried-over elites and pre-v0.5.0 rows may be null). The portal
 * renders this to answer "why did this genome get this fitness?"
 * without log-diving. */
export interface GenomeMetrics {
  // Aggregated fields used by the penalty layer (see
  // `_aggregate_fold_metrics` in fitness.py).
  sharpe?: number;
  max_drawdown?: number;
  hit_rate?: number;
  n_trades?: number;
  cagr?: number;
  total_return?: number;
  starting_balance?: number;
  ending_balance?: number;
  peak_balance?: number;
  // Inspection fields from fold-consistency mode.
  per_fold_sharpe?: number[];
  /** Lightweight per-training-fold summary for the portal's training-
   * fold table. Mirrors the validator's ValidationFold shape but
   * without `fold_index` / `is_oos` since the index is the array
   * position and these are ALL training folds. */
  per_fold_training_metrics?: Array<{
    sharpe: number | null;
    max_drawdown: number | null;
    hit_rate: number | null;
    n_trades: number;
    cagr: number | null;
    total_return: number | null;
  }>;
  fold_consistency_std?: number;
  fold_consistency_lambda?: number;
  mean_fold_sharpe?: number;
  // The (raw → each penalty → final) breakdown captured by
  // `_apply_penalties`.
  penalty_breakdown?: {
    raw_fitness: number;
    zero_trade_penalty: number;
    trade_shortfall_penalty: number;
    drawdown_breach_penalty: number;
    gate_b_dilution_factor: number;
    diversity_penalty_factor: number;
    final_fitness: number;
  };
  /**
   * Gate-B-proximity composite (v0.6.0+).
   *
   * The actual value the GA optimises: a weighted sum of five normalised
   * "distance from Gate B threshold" terms minus a fold-consistency penalty.
   * Replaces the old raw_fitness = mean(per-fold Sharpe) − λ·std reading.
   * `aggregated["sharpe"]` still equals the true mean per-fold Sharpe ratio
   * (the semantic shifted — it is no longer equal to raw_fitness).
   */
  raw_fitness?: number;
  /**
   * Per-term breakdown of the Gate-B-proximity composite (v0.6.0+).
   *
   * Each term is a normalised score in roughly [−2, +2]:
   *   0 = at threshold, +1 ≈ double the threshold, −1 ≈ missing by as much
   *   as the threshold value itself.
   */
  gate_b_proximity_terms?: {
    sharpe_term: number;
    cagr_term: number;
    hit_term: number;
    mdd_term: number;
    trades_term: number;
  };
  // Any other backend-computed fields ride here (avg_win, avg_loss,
  // profit_factor, cost breakdown, etc.). Loosely typed so backend
  // additions don't break the frontend.
  [k: string]: unknown;
}

export interface ValidationDsr {
  trial_count: number;
  threshold: number;
  probability: number | null;
  raw_sharpe: number | null;
  sharpe_bar: number | null;
  passed: boolean;
  reason: string;
}

/** Sealed final holdout check for one Gate B finalist (AFX-151). */
export interface ValidationHoldout {
  status: 'passed' | 'failed' | 'blocked' | 'unavailable' | 'error';
  reason: string;
  window_start: string | null;
  window_end: string | null;
  metrics: {
    sharpe?: number | null;
    max_drawdown?: number | null;
    hit_rate?: number | null;
    n_trades?: number | null;
    cagr?: number | null;
  };
  min_trades: number | null;
  failures: string[];
  blocked_by: string | null;
}

export interface StrategyGenome {
  id: string;
  generation_id: string;
  generation_index: number;
  dsl_json: DslSpec;
  parent_ids: string[];
  origin: GenomeOrigin;
  fitness: number | null;
  /** v0.5.0+ — per-fold metrics + penalty breakdown. Null for old rows
   * and for elites that carried over without re-evaluation. */
  metrics_json: GenomeMetrics | null;
  validator_passed: boolean | null;
  validation_failures: string[];
  validation_dsr?: ValidationDsr | null;
  validation_holdout?: ValidationHoldout | null;
  llm_reasoning: string | null;
  llm_call_id: string | null;
  created_at: string;
  children: GenomeChild[];
  validation_folds: ValidationFold[];
}

// ─────────────────────────────────────────────────────────────────────
// Decision log
// ─────────────────────────────────────────────────────────────────────

export type DecisionAgentType = 'orchestrator' | 'ga' | 'llm' | 'validator';

export interface DecisionLogEntry {
  id: string;
  run_id: string;
  generation_id: string | null;
  agent_type: string;  // open-ended; UI should treat as freeform
  action: string;
  inputs_json: Record<string, unknown> | null;
  outputs_json: Record<string, unknown> | null;
  reasoning_text: string | null;
  llm_call_id: string | null;
  created_at: string;
}

export interface DecisionLogListResponse {
  items: DecisionLogEntry[];
  total: number;
  page: number;
  page_size: number;
}

// ─────────────────────────────────────────────────────────────────────
// Cross-user genome sharing (v0.7.x)
// ─────────────────────────────────────────────────────────────────────

export interface ValidationFoldExport {
  fold_index: number;
  fold_start: string;
  fold_end: string;
  is_oos: boolean;
  sharpe: number | null;
  max_drawdown: number | null;
  hit_rate: number | null;
  n_trades: number | null;
  cagr: number | null;
  passed_gate_b: boolean | null;
  regime_direction: string | null;
  regime_volatility: string | null;
  regime_trend: string | null;
}

export interface GenomeExportCore {
  id: string;
  dsl_json: DslSpec;
  origin: string;
  fitness: number | null;
  metrics_json: Record<string, unknown> | null;
  validator_passed: boolean | null;
  validation_failures: unknown[];
  llm_reasoning: string | null;
}

export interface GenomeExportProvenance {
  source_evolution_run_id: string;
  source_instrument: string;
  source_granularity: string;
  source_data_range_start: string | null;
  source_data_range_end: string | null;
}

export interface GenomeExportedBy {
  email: string;
  display_name: string | null;
}

export interface GenomeExportPayload {
  schema_version: number;
  exported_at: string;
  exported_by: GenomeExportedBy;
  app_version: string;
  genome: GenomeExportCore;
  validation_folds: ValidationFoldExport[];
  provenance: GenomeExportProvenance;
  content_hash: string;
}

export interface GenomeImportResponse {
  genome_id: string;
  evolution_run_id: string;
  approval_queue_url: string;
}
