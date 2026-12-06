import { describe, expect, it } from 'vitest';

import { selectGenomeOverfitComparison } from '../../src/pages/genomeOverfitView';

describe('selectGenomeOverfitComparison', () => {
  it.each([50, '50'])('hides the comparison when saved leverage is %s:1', (saved) => {
    expect(selectGenomeOverfitComparison(saved, 30, true)).toEqual({
      kind: 'different-leverage',
      message: 'This backtest uses 30:1 leverage. The original run specified 50:1, so its saved results may differ and the overfit check is hidden.',
      showComparison: false,
      tabHint: null,
      gateBHint: "These are replay results. See the genome's saved validation for the original Gate B verdict.",
    });
  });

  it.each([20, 30])('allows comparison at the same leverage (%d:1)', (leverage) => {
    expect(selectGenomeOverfitComparison(leverage, leverage, true)).toEqual({
      kind: 'comparable',
      showComparison: true,
      tabHint: 'Side-by-side comparison appears below the tiles.',
      gateBHint: "Gate B's authoritative verdict is the OOS row in the comparison table — switch to the OOS tab to see the trades behind it.",
    });
  });

  it('keeps the comparison for older runs without a saved leverage override', () => {
    expect(selectGenomeOverfitComparison(undefined, 30, true)).toMatchObject({
      kind: 'comparable',
      showComparison: true,
    });
  });

  it('does not compare when replay sizing is unavailable', () => {
    expect(selectGenomeOverfitComparison(50, undefined, true)).toMatchObject({
      kind: 'unavailable',
      showComparison: false,
    });
  });

  it('does not compare when the recorded leverage is invalid', () => {
    expect(selectGenomeOverfitComparison('unknown', 30, true)).toMatchObject({
      kind: 'unavailable',
      showComparison: false,
    });
  });

  it('omits comparison instructions when there is no saved OOS fold', () => {
    const view = selectGenomeOverfitComparison(30, 30, false);
    expect(view.showComparison).toBe(false);
    expect(view.tabHint).toBeNull();
    expect(view.gateBHint).not.toContain('comparison table');
  });
});
