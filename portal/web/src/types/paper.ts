/**
 * TypeScript mirror of `src/agentfx/api/schemas/paper.py` (US-021 / US-023).
 *
 * Field names are the API's snake_case verbatim so JSON deserializes
 * cleanly. UI-only concerns (Gate B evaluation, status pill styling,
 * quick-pick reject reasons) live alongside the raw types.
 */

// ─────────────────────────────────────────────────────────────────────
// Status vocabulary — matches Postgres `runstatus` enum labels
// (all UPPERCASE per the PR-F migration comment).
// ─────────────────────────────────────────────────────────────────────

export type PaperRunStatus =
  | 'PENDING'
  | 'RUNNING'
  | 'PAUSED'
  | 'COMPLETED'
  | 'ERROR'
  | 'AWAITING_APPROVAL'
  | 'APPROVED'
  | 'HALTED_MANUAL';

export const PAPER_RUN_TERMINAL: readonly PaperRunStatus[] = [
  'COMPLETED',
  'ERROR',
  'HALTED_MANUAL',
] as const;

export function isTerminal(status: PaperRunStatus): boolean {
  return (PAPER_RUN_TERMINAL as readonly string[]).includes(status);
}

// ─────────────────────────────────────────────────────────────────────
// API shape
// ─────────────────────────────────────────────────────────────────────

export interface PaperRunListItem {
  id: string;
  status: PaperRunStatus;
  instrument: string;
  granularity: string;
  oanda_account_id: string | null;
  pnl: number | null;
  snapshot_balance: number | null;
  stop_reason: string | null;
  created_at: string | null;
  /** Human-readable name from the deploy modal (default or
   *  LLM-suggested). Displayed above the run_id on the tile. */
  name: string | null;
}

export interface PaperRunList {
  items: PaperRunListItem[];
  total: number;
  page: number;
  page_size: number;
}

export interface RiskConfig {
  // Optional — v0.6.2 removed the modal input. Present on legacy runs
  // (pre-2026-07-19); absent on new runs, where sizing is fully
  // dynamic (`balance × risk_pct ÷ stop_pips`).
  max_position_size_units?: number;
  // Legacy (pre AFX-104) loss-halt thresholds. Ignored by the runner:
  // paper never halts on loss. See `utils/paperLossHalt.ts`.
  loss_cap_pct?: number | null;
  kill_switch_dd_pct?: number | null;
  stop_loss_pips?: number;
  take_profit_pips?: number;
}

export interface PaperRunPublic {
  id: string;
  status: PaperRunStatus;
  strategy_genome_id: string | null;
  /** Parent evolution run — resolved server-side so the frontend can
   *  link back to `/evolution/{evolution_run_id}/genomes/{strategy_genome_id}`.
   *  Null when the genome or its parents have been deleted. */
  evolution_run_id: string | null;
  instrument: string;
  granularity: string;
  oanda_account_id: string | null;
  oanda_environment: string | null;
  snapshot_balance: number | null;
  current_balance: number | null;
  pnl: number | null;
  risk_config: RiskConfig | null;
  stop_reason: string | null;
  credentials_rejected?: boolean;
  credentials_rejected_at?: string | null;
  credentials_rejected_reason?: string | null;
  credentials_reconciling?: boolean;
  stranded_positions?: {
    trade_id: string;
    side: string;
    units: number;
    entry_price: number;
    entry_timestamp: string | null;
  }[] | null;
  kill_requested_at: string | null;
  approved_at: string | null;
  approved_by_user_id: number | null;
  created_at: string | null;
  started_at: string | null;
  completed_at: string | null;
  user_id: number | null;
  /** v0.6.1: structured traceback the runner subprocess persists when
   *  it crashes with a Python exception. Rendered as a diagnostic
   *  panel on `/paper/:id` when status = ERROR. Null in every other
   *  state, and null even in ERROR if the crash happened at the OS
   *  level (SIGKILL / OOM) before the exception handler could fire. */
  crash_detail: {
    exception_type?: string;
    message?: string;
    traceback?: string;
    crashed_at?: string;
  } | null;
  /** Human-readable name from the deploy modal. */
  name: string | null;
}

export interface DslExitPublic {
  stop_pips: number;
  target_pips: number;
  max_hold_bars: number;
  min_hold_bars: number;
  opposite_signal: boolean;
}

export interface ApprovalQueueItem {
  strategy_genome_id: string;
  run_id: string;
  instrument: string;
  granularity: string;
  fitness: number | null;
  /** Full metrics blob from the genome — Gate B eval reads this. */
  metrics_summary: Record<string, unknown> | null;
  created_at: string | null;
  /** DSL exit block — used by DeployPaperModal to pre-populate SL/TP. */
  dsl_exit: DslExitPublic | null;
  /** v0.7.x — exporter's email if this genome came in via
   * `POST /genomes/import`; null for native genomes. UI shows an
   * `IMPORTED` chip + tooltip. */
  imported_from_email: string | null;
}

export interface ClosestGenome {
  genome_id: string;
  /** Populated when the backend can walk genome → generation → run.
   *  Null on legacy or orphaned genomes. Used to build the
   *  `/evolution/:runId/genomes/:genomeId` link on each table row. */
  evolution_run_id: string | null;
  oos_sharpe: number | null;
  oos_max_drawdown: number | null;
  oos_hit_rate: number | null;
  oos_n_trades: number | null;
  /** 0..4 — how many Gate B thresholds already cleared. */
  gates_cleared: number;
  /** Sum of normalized deficits across the 4 gates. Smaller = closer. */
  distance_score: number;
  /** Short human-readable summary like "Sharpe 0.82 < 1.0 · Trades 292 < 300" — server-formatted. */
  failure_summary: string;
}

/** Diagnostic counts driving the four empty-state banners on
 *  `/paper/approvals` (US-027). Distinguishes "no evolutions yet" vs
 *  "evolutions ran but nothing passed" vs "user already deployed
 *  everything that passed" — three very different situations that all
 *  look identical when the queue happens to be empty.
 *
 *  `top_close_to_passing` holds up to 5 near-miss genomes ordered by
 *  distance-to-passing. Rendered as a comparison table so the user can
 *  eyeball which one to override rather than trusting a single pick. */
export interface ApprovalQueueMeta {
  evolution_run_count: number;
  total_genomes: number;
  validated_count: number;
  passed_count: number;
  touched_count: number;
  top_close_to_passing: ClosestGenome[];
}

export interface ApprovalQueueList {
  items: ApprovalQueueItem[];
  total: number;
  meta: ApprovalQueueMeta;
}

export interface KillPaperRunResponse {
  run_id: string;
  kill_requested_at: string;
  message: string;
}

// ─────────────────────────────────────────────────────────────────────
// US-025 read endpoints — /paper-runs/:id/{trades,decisions,equity}
// ─────────────────────────────────────────────────────────────────────

export interface PaperTradePublic {
  id: string;
  entry_timestamp: string;
  exit_timestamp: string | null;
  side: 'buy' | 'sell' | string;
  quantity: number;
  entry_price: number;
  exit_price: number | null;
  pnl: number | null;
  pnl_pct: number | null;
  /** Reserved for v0.7.0 backtest-vs-live overlay; always 'live' in v0.6.1. */
  origin: string | null;
  /** DSL entry-condition summary, e.g. "sma > sma" or "macd_line crosses_above macd_signal". */
  signal_reason: string | null;
  /** Structured exit classification (v0.6.1). One of stop / target /
   *  max_hold / opposite_flip / user_kill / broker_other. Null while
   *  open or on legacy pre-migration rows. */
  exit_reason: string | null;
  /** Accumulated financing (swap/carry rollover). Signed —
   *  negative = we paid, positive = we received. Null on legacy rows
   *  or when no financing has been recorded yet. */
  financing: number | null;
  /** Accumulated commission across all fills. Signed as a positive
   *  cost (subtracted from net). */
  commission: number | null;
  /** Server-computed: pnl + financing - commission. Null iff pnl null. */
  net_pnl: number | null;
}

export interface PaperTradeList {
  items: PaperTradePublic[];
  total: number;
  limit: number;
  offset: number;
}

export interface PaperDecisionPublic {
  id: string;
  timestamp: string;
  action: string;
  agent_type: string;
  actor_user_id: number | null;
  reason: string | null;
  metadata_json: Record<string, unknown> | null;
}

export interface PaperDecisionList {
  items: PaperDecisionPublic[];
  total: number;
  limit: number;
  offset: number;
}

export interface EquitySnapshotPublic {
  timestamp: string;
  balance: number;
  unrealized_pnl: number;
}

/** Response for `GET /paper-runs/:id/equity` — `LivePnLChart` seeds
 *  from `items` and anchors its zero-line at `snapshot_balance` /
 *  `run_started_at` without a second request. */
export interface EquityList {
  items: EquitySnapshotPublic[];
  run_started_at: string | null;
  snapshot_balance: number | null;
}

// ─────────────────────────────────────────────────────────────────────
// US-026 backtest OOS overlay
// ─────────────────────────────────────────────────────────────────────

export interface BacktestOverlayPoint {
  /** Seconds since the OOS window's first bar — renders directly
   *  against LivePnLChart's hours-since-run-start axis. */
  timestamp_relative_seconds: number;
  balance: number;
}

export type BacktestOverlayReason =
  | 'no_associated_evolution_run'
  | 'no_oos_equity_persisted'
  | 'oos_equity_series_not_persisted';

export interface BacktestOverlayResponse {
  items: BacktestOverlayPoint[];
  source: 'walk_forward_oos' | 'unavailable';
  reason: BacktestOverlayReason | null;
}

// ─────────────────────────────────────────────────────────────────────
// Gate B evaluation — UI-only helper used by ApprovalQueueCard to
// colour each metric independently. Thresholds mirror the backend
// (see `planning/MVP_CONSTRAINTS.md` + `src/agentfx/core/gates.py`).
// Kept as data + a pure function so the Vitest suite locks the
// boundary conditions in one place.
// ─────────────────────────────────────────────────────────────────────

export const GATE_B_THRESHOLDS = {
  sharpe_min: 1.0,
  max_drawdown_max: 0.10, // 10% (as a fraction, negative == drawdown)
  hit_rate_min: 0.48,
  trades_min: 300,
} as const;

export type MetricVerdict = 'pass' | 'borderline' | 'fail';

/**
 * Evaluate a single metric against Gate B.
 *
 * `borderline` is a UI-only bucket for metrics that pass but sit
 * within 10% of the threshold — matches the wireframe's amber colour
 * intent (Wilson: "cards for genomes that fully clear Gate B get a
 * subtle green border to distinguish them").
 */
export function evaluateSharpe(sharpe: number | null | undefined): MetricVerdict {
  if (sharpe == null) return 'fail';
  if (sharpe < GATE_B_THRESHOLDS.sharpe_min) return 'fail';
  if (sharpe < GATE_B_THRESHOLDS.sharpe_min * 1.1) return 'borderline';
  return 'pass';
}

export function evaluateMaxDrawdown(
  maxDrawdown: number | null | undefined,
): MetricVerdict {
  if (maxDrawdown == null) return 'fail';
  // Values arrive as negative or absolute; normalise to absolute.
  const abs = Math.abs(maxDrawdown);
  if (abs > GATE_B_THRESHOLDS.max_drawdown_max) return 'fail';
  if (abs > GATE_B_THRESHOLDS.max_drawdown_max * 0.9) return 'borderline';
  return 'pass';
}

export function evaluateHitRate(
  hitRate: number | null | undefined,
): MetricVerdict {
  if (hitRate == null) return 'fail';
  if (hitRate < GATE_B_THRESHOLDS.hit_rate_min) return 'fail';
  if (hitRate < GATE_B_THRESHOLDS.hit_rate_min * 1.05) return 'borderline';
  return 'pass';
}

export function evaluateTrades(
  trades: number | null | undefined,
): MetricVerdict {
  if (trades == null) return 'fail';
  if (trades < GATE_B_THRESHOLDS.trades_min) return 'fail';
  if (trades < GATE_B_THRESHOLDS.trades_min * 1.05) return 'borderline';
  return 'pass';
}

/** Aggregate: does the genome clear every Gate B threshold? */
export function clearsGateB(
  metrics: Record<string, unknown> | null | undefined,
): boolean {
  if (!metrics) return false;
  const s = evaluateSharpe(toNumber(metrics.sharpe));
  const dd = evaluateMaxDrawdown(toNumber(metrics.max_drawdown));
  const hr = evaluateHitRate(toNumber(metrics.hit_rate));
  const t = evaluateTrades(toNumber(metrics.trades) ?? toNumber(metrics.n_trades));
  return [s, dd, hr, t].every((v) => v !== 'fail');
}

function toNumber(v: unknown): number | null {
  if (typeof v === 'number' && Number.isFinite(v)) return v;
  if (typeof v === 'string') {
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }
  return null;
}

// ─────────────────────────────────────────────────────────────────────
// Reject reasons — advisory quick-pick chips. The API stores the
// free-text field; the enum values below are just UI shortcuts.
// Any custom reason works too.
// ─────────────────────────────────────────────────────────────────────

export const REJECT_QUICK_PICKS: readonly string[] = [
  'Trade count too low',
  'Sharpe borderline',
  'Overfit to regime',
  'Similar to running genome',
  'Wait for re-evolution',
] as const;

// ─────────────────────────────────────────────────────────────────────
// Concurrency banner threshold. Wired here so the wireframe copy
// (10+ runs → amber banner) stays consistent across list + admin view.
// ─────────────────────────────────────────────────────────────────────

export const CONCURRENCY_WARN_THRESHOLD = 10;

/**
 * Status pill palette — used by PaperRunListItem row + ApprovalQueue
 * badges. Kept as a lookup so unknown / future statuses fall back to
 * neutral slate without a runtime error.
 */
export const STATUS_PILL_CLASSES: Record<PaperRunStatus, string> = {
  PENDING: 'bg-slate-100 text-slate-700 dark:bg-slate-700 dark:text-slate-200',
  RUNNING:
    'bg-emerald-100 text-emerald-800 dark:bg-emerald-900/40 dark:text-emerald-300',
  PAUSED:
    'bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-300',
  COMPLETED: 'bg-slate-100 text-slate-700 dark:bg-slate-700 dark:text-slate-200',
  ERROR: 'bg-rose-100 text-rose-800 dark:bg-rose-900/40 dark:text-rose-300',
  AWAITING_APPROVAL:
    'bg-indigo-100 text-indigo-800 dark:bg-indigo-900/40 dark:text-indigo-300',
  APPROVED:
    'bg-emerald-100 text-emerald-800 dark:bg-emerald-900/40 dark:text-emerald-300',
  HALTED_MANUAL:
    'bg-rose-100 text-rose-800 dark:bg-rose-900/40 dark:text-rose-300',
};
