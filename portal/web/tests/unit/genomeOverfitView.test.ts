import { describe, expect, it } from 'vitest';

import { selectGenomeOverfitComparison } from '../../src/pages/genomeOverfitView';

describe('selectGenomeOverfitComparison', () => {
  it.each([50, '50'])('hides the comparison when saved leverage is %s:1', (saved) => {
    expect(selectGenomeOverfitComparison(saved, 30)).toEqual({
      kind: 'different-leverage',
      message: 'This backtest uses 30:1 leverage. The original run specified 50:1, so its saved results may differ and the overfit check is hidden.',
    });
  });

  it.each([20, 30])('allows comparison at the same leverage (%d:1)', (leverage) => {
    expect(selectGenomeOverfitComparison(leverage, leverage)).toEqual({
      kind: 'comparable',
    });
  });

  it('keeps the comparison for older runs without a saved leverage override', () => {
    expect(selectGenomeOverfitComparison(undefined, 30)).toEqual({
      kind: 'comparable',
    });
  });

  it('does not compare when replay sizing is unavailable', () => {
    expect(selectGenomeOverfitComparison(50, undefined)).toEqual({
      kind: 'unavailable',
    });
  });

  it('does not compare when the recorded leverage is invalid', () => {
    expect(selectGenomeOverfitComparison('unknown', 30)).toEqual({
      kind: 'unavailable',
    });
  });
});
