function compareLeverage(
  savedLeverage: unknown,
  replayLeverage: number | undefined,
) {
  const recorded =
    typeof savedLeverage === 'string' && /^[+-]?\d+$/.test(savedLeverage.trim())
      ? Number(savedLeverage)
      : savedLeverage;
  if (
    replayLeverage == null ||
    (recorded !== undefined && !Number.isInteger(recorded))
  ) {
    return { kind: 'unavailable' } as const;
  }
  if (typeof recorded === 'number' && recorded !== replayLeverage) {
    return {
      kind: 'different-leverage',
      message: `This backtest uses ${replayLeverage}:1 leverage. The original run specified ${recorded}:1, so its saved results may differ and the overfit check is hidden.`,
    } as const;
  }
  return { kind: 'comparable' } as const;
}

export function selectGenomeOverfitComparison(
  savedLeverage: unknown,
  replayLeverage: number | undefined,
  hasSavedOosFold: boolean,
) {
  const comparison = compareLeverage(savedLeverage, replayLeverage);
  const showComparison = hasSavedOosFold && comparison.kind === 'comparable';
  return {
    ...comparison,
    showComparison,
    tabHint: showComparison ? 'Side-by-side comparison appears below the tiles.' : null,
    gateBHint: showComparison
      ? "Gate B's authoritative verdict is the OOS row in the comparison table — switch to the OOS tab to see the trades behind it."
      : "These are replay results. See the genome's saved validation for the original Gate B verdict.",
  };
}
