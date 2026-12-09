import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { I18nProvider } from '../../i18n';
import { ModelList } from './ModelList';
import { ModelStatus } from '../../types';
import type { BannerError, ModelInfo } from '../../types';

const baseProps = {
  loading: false,
  refreshing: false,
  scanMessage: null,
  error: null,
  onClearError: () => { },
  starting: false,
  deletingId: null,
  stoppingId: null,
  lockingId: null,
  sshConnected: true,
  benchmarkResults: {},
  onRefresh: () => { },
  onStart: () => { },
  onStop: () => { },
  onToggleLock: () => { },
  onOpenLaunchConfig: () => { },
  onDelete: () => { },
  onOpenDownload: () => { },
  onOpenBenchmark: () => { },
  download: null,
  onCancelDownload: () => { },
  openaiEndpoint: null,
  openaiApiKey: null,
};

const mk = (status: ModelInfo['status']): ModelInfo => ({
  id: 'm1', name: 'Model One', path: '/models/m1', status, size_bytes: 0, locked: false,
});

function renderRow(status: ModelInfo['status']) {
  return render(
    <I18nProvider>
      <ModelList models={[mk(status)]} {...baseProps} />
    </I18nProvider>,
  );
}

describe('ModelList lock button', () => {
  afterEach(cleanup);

  it('shows the lock button only for running models', () => {
    renderRow(ModelStatus.RUNNING);
    expect(screen.queryByRole('button', { name: /auto-restart on crash/ })).toBeTruthy();
    cleanup();
    renderRow(ModelStatus.STOPPED);
    expect(screen.queryByRole('button', { name: /auto-restart on crash/ })).toBeNull();
  });

  it('places the lock button left of the start/stop buttons', () => {
    const { container } = renderRow(ModelStatus.RUNNING);
    const labels = Array.from(container.querySelectorAll('button')).map((b) => b.getAttribute('aria-label') ?? '');
    const lockIdx = labels.findIndex((l) => l.startsWith('Lock'));
    const stopIdx = labels.indexOf('Stop');
    expect(lockIdx).toBeGreaterThanOrEqual(0);
    expect(stopIdx).toBeGreaterThanOrEqual(0);
    expect(lockIdx).toBeLessThan(stopIdx);
  });
});

// Audit follow-up 2026-12-09: the banner label follows the error's kind —
// a download / launch-config / skipped-start failure must not render as
// "Sync failed: …" — and the banner carries a close control.
describe('ModelList typed error banner', () => {
  afterEach(cleanup);

  const renderBanner = (error: BannerError | null, onClearError = vi.fn()) => {
    render(
      <I18nProvider>
        <ModelList models={[]} {...baseProps} error={error} onClearError={onClearError} />
      </I18nProvider>,
    );
    return onClearError;
  };

  it('renders no banner when error is null', () => {
    renderBanner(null);
    expect(screen.queryByText(/failed|Sync/i)).toBeNull();
  });

  it('labels each kind with its own message', () => {
    const cases: Array<[BannerError, string]> = [
      [{ kind: 'sync', text: 'ssh down' }, 'Sync failed: ssh down'],
      [{ kind: 'download', text: 'invalid model path' }, 'Download failed: invalid model path'],
      [{ kind: 'launch-config', text: 'boom' }, 'Launch config failed: boom'],
      [{ kind: 'start', text: 'Alpha could not be stopped' }, 'Start not executed: Alpha could not be stopped'],
    ];
    for (const [error, expected] of cases) {
      cleanup();
      renderBanner(error);
      expect(screen.getByText(expected)).toBeTruthy();
      // no wrong label bleeds in for the other kinds
      if (error.kind !== 'sync') {
        expect(screen.queryByText(/Sync failed/)).toBeNull();
      }
    }
  });

  it('close button dismisses the banner via onClearError', () => {
    const onClearError = renderBanner({ kind: 'download', text: 'disk full' });
    const btn = screen.getByRole('button', { name: 'Close' });
    fireEvent.click(btn);
    expect(onClearError).toHaveBeenCalledTimes(1);
  });
});

describe('ModelList last started', () => {
  afterEach(cleanup);

  it('shows the formatted last start time when present', () => {
    render(
      <I18nProvider>
        <ModelList
          models={[{ ...mk(ModelStatus.STOPPED), last_started_at: '2026-10-29T23:24:24' }]}
          {...baseProps}
        />
      </I18nProvider>,
    );
    expect(screen.getByText('2026-10-29 23:24')).toBeTruthy();
  });

  it('omits the entry when the model was never started', () => {
    renderRow(ModelStatus.STOPPED);
    expect(screen.queryByText(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/)).toBeNull();
  });
});

// Audit 2026-11-26 T-09: every action button is gated by opInFlight
// (deletingId !== null || stoppingId !== null) — dropping the flag from any
// button's disabled expression lets a click fire a second remote op while
// one is already in flight. Pin the gate on both id channels and both model
// states, plus a no-op-in-flight baseline.
describe('ModelList in-flight operation guard (audit 2026-11-26 T-09)', () => {
  afterEach(cleanup);

  const actionButtons = () => {
    const names = ['Lock (auto-restart on crash)', 'Start', 'Stop', 'Launch Config', 'Delete'];
    return names
      .map((n) => screen.queryByRole('button', { name: n }) as HTMLButtonElement | null)
      .filter((b): b is HTMLButtonElement => b !== null);
  };

  it('stoppingId disables every action on the model and clicks reach no handler', () => {
    const handlers = {
      onStart: vi.fn(), onStop: vi.fn(), onToggleLock: vi.fn(),
      onOpenLaunchConfig: vi.fn(), onDelete: vi.fn(),
    };
    render(
      <I18nProvider>
        <ModelList models={[mk(ModelStatus.RUNNING)]} {...baseProps} {...handlers} stoppingId="m1" />
      </I18nProvider>,
    );
    const btns = actionButtons();
    // the running row must expose lock/stop/launch/delete at all
    expect(btns.length).toBe(4);
    for (const b of btns) {
      expect(b.disabled).toBe(true);
      fireEvent.click(b);
    }
    expect(handlers.onStart).not.toHaveBeenCalled();
    expect(handlers.onStop).not.toHaveBeenCalled();
    expect(handlers.onToggleLock).not.toHaveBeenCalled();
    expect(handlers.onOpenLaunchConfig).not.toHaveBeenCalled();
    expect(handlers.onDelete).not.toHaveBeenCalled();
  });

  it('deletingId blocks start/launch/delete on a stopped model too', () => {
    const handlers = { onStart: vi.fn(), onOpenLaunchConfig: vi.fn(), onDelete: vi.fn() };
    render(
      <I18nProvider>
        <ModelList models={[mk(ModelStatus.STOPPED)]} {...baseProps} {...handlers} deletingId="m1" />
      </I18nProvider>,
    );
    const btns = actionButtons();
    expect(btns.map((b) => b.getAttribute('aria-label'))).toEqual(['Start', 'Launch Config', 'Delete']);
    for (const b of btns) {
      expect(b.disabled).toBe(true);
      fireEvent.click(b);
    }
    expect(handlers.onStart).not.toHaveBeenCalled();
    expect(handlers.onOpenLaunchConfig).not.toHaveBeenCalled();
    expect(handlers.onDelete).not.toHaveBeenCalled();
  });

  it('baseline: with nothing in flight the actions are enabled and wired', () => {
    const onStart = vi.fn();
    render(
      <I18nProvider>
        <ModelList models={[mk(ModelStatus.STOPPED)]} {...baseProps} onStart={onStart} />
      </I18nProvider>,
    );
    const start = screen.getByRole('button', { name: 'Start' }) as HTMLButtonElement;
    expect(start.disabled).toBe(false);
    fireEvent.click(start);
    expect(onStart).toHaveBeenCalledWith('m1');
  });
});
