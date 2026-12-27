import type { PaperRunPublic } from '../types/paper';

type RunAuth = Pick<PaperRunPublic, 'status' | 'stop_reason' | 'credentials_rejected' | 'credentials_reconciling'>;

export function selectPaperRunAuthBanner(run: RunAuth) {
  if (run.credentials_rejected || run.stop_reason === 'OANDA_AUTH_LOST') {
    return {
      title: run.credentials_rejected ? 'OANDA API token rejected' : 'OANDA authorization was lost',
      instruction: 'Save and verify a valid OANDA API token. Affected runs are restarted automatically after verification.',
      settingsLabel: 'Settings → OANDA Credentials',
      settingsUrl: '/settings',
    };
  }
  if (run.credentials_reconciling) {
    return {
      title: 'Checking open positions at OANDA',
      instruction: 'Trading is paused until AgentFX confirms that its records match the open positions at OANDA.',
    };
  }
  return null;
}

export function selectPaperRunStatus(run: RunAuth): PaperRunPublic['status'] {
  if (run.status !== 'RUNNING' && run.status !== 'APPROVED') return run.status;
  if (run.credentials_rejected || run.stop_reason === 'OANDA_AUTH_LOST') return 'ERROR';
  return run.credentials_reconciling ? 'APPROVED' : run.status;
}

export function selectResumeActionView(run: RunAuth) {
  if (run.status !== 'HALTED_MANUAL' && run.status !== 'ERROR') return null;
  return {
    disabledReason: run.credentials_rejected
      ? 'Update and verify a new token in Settings → OANDA Credentials before resuming.'
      : null,
  };
}

export function selectStrandedPositionsView(
  run: Pick<PaperRunPublic, 'instrument' | 'stranded_positions'>,
) {
  if (!run.stranded_positions?.length) return null;
  return {
    title: 'Position open at broker and unmanaged',
    detail: 'These positions were last known to be open at OANDA. Check OANDA directly for their current state.',
    positions: run.stranded_positions.map((trade) => ({
      id: trade.trade_id,
      label: `${run.instrument} · ${trade.side} · ${trade.units} units @ ${trade.entry_price}`,
    })),
  };
}
