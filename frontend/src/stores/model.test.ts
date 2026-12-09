import { beforeEach, describe, expect, it, vi } from 'vitest';
import { getModels, scanModels as scanModelsApi } from '../api/models';
import { LANG_KEY } from '../i18n/strings';
import { ModelStatus } from '../types';
import type { ModelInfo } from '../types';
import { useModelStore } from './model';

vi.mock('../api/models', () => ({
  getModels: vi.fn(),
  syncModelStatus: vi.fn(),
  stopModel: vi.fn(),
  startModel: vi.fn(),
  setModelLock: vi.fn(),
  scanModels: vi.fn(),
  getLaunchConfig: vi.fn(),
  saveLaunchConfig: vi.fn(),
  deleteModel: vi.fn(),
  benchmarkModel: vi.fn(),
  downloadModel: vi.fn(),
  getDownloadStatus: vi.fn(),
  stopDownload: vi.fn(),
  checkCliTools: vi.fn(),
  installCliTool: vi.fn(),
  getInstallStatus: vi.fn(),
}));

const model: ModelInfo = {
  id: 'm1', name: 'Model One', path: '/models/m1',
  status: ModelStatus.STOPPED, size_bytes: 0, locked: false,
};

beforeEach(() => {
  vi.clearAllMocks();
  useModelStore.setState({ models: [], loading: false, error: null });
});

// Audit 2026-10-23 D-10: a background refresh (polls, post-download,
// post-shutdown sync) must not flash the whole-page loading state — only
// the FIRST fetch (empty list) shows the spinner.
describe('useModelStore fetchModels loading flash (D-10)', () => {
  it('shows the spinner while the first (empty-list) fetch is in flight', async () => {
    let release!: (v: ModelInfo[]) => void;
    vi.mocked(getModels).mockImplementation(
      () => new Promise<ModelInfo[]>((r) => { release = r; }),
    );
    const pending = useModelStore.getState().fetchModels();
    // set() runs synchronously before the first await — spinner up now.
    expect(useModelStore.getState().loading).toBe(true);
    release([model]);
    await pending;
    expect(useModelStore.getState().loading).toBe(false);
    expect(useModelStore.getState().models).toHaveLength(1);
  });

  it('writes a typed sync error when the fetch fails (follow-up 2026-12-09)', async () => {
    vi.mocked(getModels).mockRejectedValue(new Error('ssh down'));
    await useModelStore.getState().fetchModels();
    expect(useModelStore.getState().error).toEqual({ kind: 'sync', text: 'ssh down' });
  });

  // Audit follow-up 2026-12-09: the empty-message fallback used to be a
  // hardcoded English literal — it must go through tRaw so a zh UI shows
  // Chinese instead of a mixed-language banner.
  it('falls back to a localized message when the fetch error carries no text', async () => {
    vi.mocked(getModels).mockRejectedValue(new Error(''));
    localStorage.setItem(LANG_KEY, 'zh');
    try {
      await useModelStore.getState().fetchModels();
      expect(useModelStore.getState().error).toEqual({ kind: 'sync', text: '模型获取失败' });
    } finally {
      localStorage.setItem(LANG_KEY, 'en');
    }
    await useModelStore.getState().fetchModels();
    expect(useModelStore.getState().error).toEqual({ kind: 'sync', text: 'Failed to fetch models' });
  });

  // Audit follow-up 2026-12-09 item 3 (same shape as the fetchModels
  // fallback): a scan error with no text used to surface a bare English
  // literal into the zh scan banner ("扫描失败：Scan failed").
  it('falls back to a localized message when the scan error carries no text', async () => {
    vi.mocked(scanModelsApi).mockRejectedValue(new Error(''));
    localStorage.setItem(LANG_KEY, 'zh');
    try {
      const result = await useModelStore.getState().scanModels();
      expect(result.count).toBe(0);
      expect(result.error).toBe('扫描失败');
    } finally {
      localStorage.setItem(LANG_KEY, 'en');
    }
    const result = await useModelStore.getState().scanModels();
    expect(result.error).toBe('Scan failed');
  });

  // Audit follow-up 2026-12-09 item 2: a stale banner error must never
  // outlive a refresh round — even when the models list is empty (the old
  // empty-list branch could leave a download failure on screen forever if
  // no later fetch ran).
  it('clears a stale banner error at fetch start even with an empty models list', async () => {
    useModelStore.setState({ models: [], loading: false, error: { kind: 'download', text: 'disk full' } });
    let release!: (v: ModelInfo[]) => void;
    vi.mocked(getModels).mockImplementation(
      () => new Promise<ModelInfo[]>((r) => { release = r; }),
    );
    const pending = useModelStore.getState().fetchModels();
    // cleared synchronously at the start — before the request resolves
    expect(useModelStore.getState().error).toBeNull();
    release([]);
    await pending;
    expect(useModelStore.getState().error).toBeNull();
    expect(useModelStore.getState().models).toHaveLength(0);
  });

  it('never touches loading while a non-empty list is present (refresh must not flash)', async () => {
    useModelStore.setState({ models: [model], loading: false, error: null });
    let release!: (v: ModelInfo[]) => void;
    vi.mocked(getModels).mockImplementation(
      () => new Promise<ModelInfo[]>((r) => { release = r; }),
    );
    const pending = useModelStore.getState().fetchModels();
    // In-flight refresh over a populated list: loading stayed false the
    // whole way (the empty-list path is the only one that may set it).
    expect(useModelStore.getState().loading).toBe(false);
    release([model]);
    await pending;
    expect(useModelStore.getState().loading).toBe(false);
    expect(useModelStore.getState().models).toHaveLength(1);
  });
});
