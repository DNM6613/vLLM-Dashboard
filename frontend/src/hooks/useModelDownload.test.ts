import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { I18nProvider } from '../i18n';
import { downloadModel } from '../api/models';
import { useModelDownload } from './useModelDownload';

vi.mock('../api/models', () => ({
  checkCliTools: vi.fn().mockResolvedValue({ hf_installed: true }),
  downloadModel: vi.fn().mockResolvedValue({ log_file: '/tmp/dl.log', model_save_path: '' }),
  getDownloadStatus: vi.fn().mockResolvedValue({ status: 'downloading', progress: 50 }),
  getInstallStatus: vi.fn().mockResolvedValue({ status: 'complete' }),
  installCliTool: vi.fn().mockResolvedValue({ log_file: '/tmp/install.log' }),
  stopDownload: vi.fn().mockResolvedValue({ success: true }),
}));

// F-02: the hook reports a rejected download request through the model
// store's error field (the ModelList banner channel — typed { kind, text }
// since audit follow-up 2026-12-09), so the mock store needs a setState
// that records what was written.
const { storeMock } = vi.hoisted(() => ({
  storeMock: {
    state: {} as { error?: { kind: string; text: string } | null },
    setState: (partial: Record<string, unknown>) => { Object.assign(storeMock.state, partial); },
  },
}));

vi.mock('../stores/model', () => ({
  useModelStore: Object.assign(
    vi.fn(() => ({ fetchModels: vi.fn(), scanModels: vi.fn() })),
    { setState: storeMock.setState },
  ),
  errMsgLocalized: vi.fn((e: unknown) => (e instanceof Error ? e.message : String(e))),
}));

function renderDownload(hfToken: string, onSaveHfToken: (v: string) => Promise<void>) {
  return renderHook(
    () => useModelDownload({
      defaultSavePath: '', onSavePathPersisted: vi.fn(),
      hfToken, onSaveHfToken,
    }),
    { wrapper: I18nProvider },
  );
}

// The token is set AFTER the modal opens: opening resets the field to the
// server-side value (mock '***' or ''), so earlier edits would be clobbered.
async function openAndStart(result: ReturnType<typeof renderDownload>['result'], token?: string) {
  await act(async () => { result.current.setShowDownloadModal(true); });
  await waitFor(() => expect(result.current.checkingCli).toBe(false));
  act(() => { result.current.setDownloadModelName('org/repo'); });
  if (token !== undefined) act(() => { result.current.setHfToken(token); });
  await act(async () => { await result.current.handleDownloadModel(); });
}

describe('useModelDownload HF token save', () => {
  afterEach(() => {
    vi.clearAllMocks();
  });

  it('saves a changed token before starting the download', async () => {
    const onSaveHfToken = vi.fn().mockResolvedValue(undefined);
    const { result } = renderDownload('', onSaveHfToken);
    await openAndStart(result, 'hf_abc123');
    expect(onSaveHfToken).toHaveBeenCalledTimes(1);
    expect(onSaveHfToken).toHaveBeenCalledWith('hf_abc123');
    expect(vi.mocked(downloadModel)).toHaveBeenCalledTimes(1);
    expect(onSaveHfToken.mock.invocationCallOrder[0])
      .toBeLessThan(vi.mocked(downloadModel).mock.invocationCallOrder[0]);
  });

  it('does not send a token save when the field is left untouched (incl. the *** mask)', async () => {
    const onSaveHfToken = vi.fn();
    const { result } = renderDownload('***', onSaveHfToken);
    await openAndStart(result);
    expect(onSaveHfToken).not.toHaveBeenCalled();
    expect(vi.mocked(downloadModel)).toHaveBeenCalledTimes(1);
  });

  it('does not start the download when the token save fails', async () => {
    const onSaveHfToken = vi.fn().mockRejectedValue(new Error('boom'));
    const { result } = renderDownload('', onSaveHfToken);
    await openAndStart(result, 'hf_abc123');
    expect(vi.mocked(downloadModel)).not.toHaveBeenCalled();
  });
});

describe('useModelDownload rapid double-click (audit 2026-10-23 D-5)', () => {
  // The guard must be armed BEFORE the token-save await: with the old
  // placement both rapid clicks passed the guard (it was set only after the
  // save) and the second fired a duplicate download.
  it('arms the in-flight guard before the token save (two clicks → one download)', async () => {
    let resolveSave!: (v: void) => void;
    const onSaveHfToken = vi.fn(
      () => new Promise<void>((r) => { resolveSave = r; }),
    );
    const { result, unmount } = renderDownload('', onSaveHfToken);
    await act(async () => { result.current.setShowDownloadModal(true); });
    await waitFor(() => expect(result.current.checkingCli).toBe(false));
    act(() => { result.current.setDownloadModelName('org/repo'); });
    act(() => { result.current.setHfToken('hf_abc123'); });
    void result.current.handleDownloadModel(); // arms the guard, awaits the save
    void result.current.handleDownloadModel(); // must be a synchronous no-op
    expect(onSaveHfToken).toHaveBeenCalledTimes(1);
    await act(async () => { resolveSave(); });
    await act(async () => { await Promise.resolve(); });
    expect(vi.mocked(downloadModel)).toHaveBeenCalledTimes(1);
    unmount();
  });
});

describe('useModelDownload rejected download request (audit 2026-11-26 F-02)', () => {
  afterEach(() => {
    vi.clearAllMocks();
    storeMock.state.error = null;
  });

  it('a 400 rejection keeps the modal open and surfaces the error via the store banner', async () => {
    vi.mocked(downloadModel).mockRejectedValueOnce(new Error('invalid model path'));
    const { result, unmount } = renderDownload('', vi.fn().mockResolvedValue(undefined));
    await act(async () => { result.current.setShowDownloadModal(true); });
    await waitFor(() => expect(result.current.checkingCli).toBe(false));
    act(() => { result.current.setDownloadModelName('org/repo'); });
    await act(async () => { await result.current.handleDownloadModel(); });
    // Old behavior: the modal closed before the request went out, so a
    // rejection was invisible. Now the failure must be observable.
    expect(result.current.showDownloadModal).toBe(true);
    expect(storeMock.state.error?.kind).toBe('download');
    expect(storeMock.state.error?.text).toContain('invalid model path');
    // The in-flight guard was released, so a corrected retry can fire.
    expect(result.current.downloading).toBe(false);
    unmount();
  });

  it('a successful start closes the modal and writes no error', async () => {
    const { result, unmount } = renderDownload('', vi.fn().mockResolvedValue(undefined));
    await act(async () => { result.current.setShowDownloadModal(true); });
    await waitFor(() => expect(result.current.checkingCli).toBe(false));
    act(() => { result.current.setDownloadModelName('org/repo'); });
    await act(async () => { await result.current.handleDownloadModel(); });
    expect(result.current.showDownloadModal).toBe(false);
    expect(storeMock.state.error ?? null).toBeNull();
    unmount();
  });
});
