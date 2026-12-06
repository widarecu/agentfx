export function selectGenomeOverfitComparison(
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
