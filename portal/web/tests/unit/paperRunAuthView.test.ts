import { describe, expect, it } from 'vitest';
import {
  selectPaperRunAuthBanner,
  selectPaperRunStatus,
  selectResumeActionView,
  selectStrandedPositionsView,
} from '../../src/pages/paperRunAuthView';

const running = { status: 'RUNNING', stop_reason: null } as const;

describe('paper run authorization banner', () => {
  it('is absent when no rejection is known', () => {
    expect(selectPaperRunAuthBanner(running)).toBeNull();
  });

  it('shows the rejected token immediately, even before the run has halted', () => {
    expect(selectPaperRunAuthBanner({ ...running, credentials_rejected: true })).toMatchObject({
      title: 'OANDA API token rejected',
      settingsUrl: '/settings',
      settingsLabel: 'Settings → OANDA Credentials',
      instruction: expect.stringContaining('restarted automatically'),
    });
  });

  it('explains older authorization halts without a shared rejection record', () => {
    expect(selectPaperRunAuthBanner({ status: 'ERROR', stop_reason: 'OANDA_AUTH_LOST' })?.title)
      .toBe('OANDA authorization was lost');
  });

  it('explains why trading is paused while checking positions after verification', () => {
    expect(selectPaperRunAuthBanner({ ...running, credentials_reconciling: true })).toMatchObject({
      title: 'Checking open positions at OANDA',
      instruction: expect.stringContaining('Trading is paused'),
    });
  });
});

describe('paper run auth status', () => {
  it('keeps unrelated terminal statuses unchanged', () => {
    expect(selectPaperRunStatus({ status: 'COMPLETED', stop_reason: null })).toBe('COMPLETED');
  });

  it('shows authorization loss instead of running or approved', () => {
    expect(selectPaperRunStatus({ ...running, credentials_rejected: true })).toBe('ERROR');
    expect(selectPaperRunStatus({ status: 'APPROVED', stop_reason: 'OANDA_AUTH_LOST' })).toBe('ERROR');
  });

  it('does not show the run as trading while positions are being checked', () => {
    expect(selectPaperRunStatus({ ...running, credentials_reconciling: true })).toBe('APPROVED');
  });

  it('shows the run as running again once reconciliation completes', () => {
    expect(selectPaperRunStatus(running)).toBe('RUNNING');
  });
});

describe('paper run resume action', () => {
  it('does not show resume while running', () => {
    expect(selectResumeActionView(running)).toBeNull();
  });

  it('allows a manually halted run to resume with usable credentials', () => {
    expect(selectResumeActionView({ ...running, status: 'HALTED_MANUAL' })).toEqual({ disabledReason: null });
  });

  it('disables resume and explains how to recover when the token was rejected', () => {
    expect(selectResumeActionView({ status: 'ERROR', stop_reason: 'OANDA_AUTH_LOST', credentials_rejected: true })?.disabledReason)
      .toContain('Settings → OANDA Credentials');
  });
});

describe('stranded positions', () => {
  it('does not warn when there are no stranded positions', () => {
    expect(selectStrandedPositionsView({ instrument: 'EUR_USD' })).toBeNull();
    expect(selectStrandedPositionsView({ instrument: 'EUR_USD', stranded_positions: [] })).toBeNull();
  });

  it('names the side, size and price of every unmanaged position', () => {
    expect(selectStrandedPositionsView({
      instrument: 'EUR_USD',
      stranded_positions: [
        { trade_id: 'a', side: 'buy', units: 100, entry_price: 1.22, entry_timestamp: null },
        { trade_id: 'b', side: 'sell', units: 200, entry_price: 1.23, entry_timestamp: null },
      ],
    })).toMatchObject({
      title: 'Position open at broker and unmanaged',
      positions: [
        { id: 'a', label: 'EUR_USD · buy · 100 units @ 1.22' },
        { id: 'b', label: 'EUR_USD · sell · 200 units @ 1.23' },
      ],
    });
  });
});
