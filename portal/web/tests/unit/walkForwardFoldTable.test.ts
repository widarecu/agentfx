import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import WalkForwardFoldTable from '../../src/components/WalkForwardFoldTable';
import type { ValidationFold } from '../../src/types/evolution';

function renderFold(isOos: boolean, passedGateB: boolean) {
  const fold: ValidationFold = {
    id: 'fold-1',
    fold_index: 1,
    fold_start: '2026-01-01T00:00:00Z',
    fold_end: '2026-02-01T00:00:00Z',
    is_oos: isOos,
    sharpe: 1.2,
    max_drawdown: 0.05,
    hit_rate: 0.5,
    n_trades: 170,
    cagr: 0.2,
    passed_gate_b: passedGateB,
    regime_volatility: null,
    regime_trend: null,
    regime_direction: null,
  };
  return renderToStaticMarkup(createElement(WalkForwardFoldTable, { folds: [fold] }));
}

describe('WalkForwardFoldTable per-fold Gate B', () => {
  it.each([true, false])('shows n/a for a training fold with flag %s', (flag) => {
    const markup = renderFold(false, flag);
    expect(markup).toMatch(/>n\/a<\/span><\/td><\/tr>/);
  });

  it.each([
    [true, 'pass'],
    [false, 'fail'],
  ] as const)('renders the stored OOS flag %s as %s', (flag, label) => {
    const markup = renderFold(true, flag);
    expect(markup).toContain('>' + label + '</span></td></tr>');
  });

  it('describes the per-fold rule in the column header tooltip', () => {
    const markup = renderFold(true, true);
    expect(markup).toMatch(
      /<th[^>]*title="[^"]*OOS folds[^"]*profitable after costs[^"]*drawdown[^"]*cap[^"]*"[^>]*>Gate B \(per fold\)<\/th>/,
    );
  });
});
