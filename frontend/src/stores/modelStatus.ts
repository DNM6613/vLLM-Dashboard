import { create } from 'zustand';
import { getModelRuntimeStatus } from '../api/modelStatus';
import { tRaw } from '../i18n/strings';
import { errMsgLocalized } from './model';
import type { ModelRuntimeStatus } from '../types';

export interface ModelStatusStore {
  model: ModelRuntimeStatus | null;
  // Audit 2026-11-04 D-25: `model === null` alone is ambiguous (loading vs.
  // failed first fetch) — a failed first fetch used to leave the status card
  // on "Loading…" forever (low reachability). The card renders this error
  // with a retry instead; the 5s poll also retries automatically.
  error: string | null;
  fetchModelStatus: () => Promise<void>;
}

let _msFetchReqId = 0;

// The backend stamps a fresh timestamp on every poll; compare everything
// except it so an unchanged status does not set a new object reference —
// that would re-render the whole HomePage tree on every 5s poll
// (audit 2026-10-20 P2-13).
function _sameModel(a: ModelRuntimeStatus, b: ModelRuntimeStatus): boolean {
  return JSON.stringify({ ...a, timestamp: 0 }) === JSON.stringify({ ...b, timestamp: 0 });
}

export const useModelStatusStore = create<ModelStatusStore>((set, get) => ({
  model: null,
  error: null,

  fetchModelStatus: async () => {
    const reqId = ++_msFetchReqId;
    try {
      const data = await getModelRuntimeStatus();
      if (reqId === _msFetchReqId) {
        const current = get().model;
        if (!current || !_sameModel(current, data)) {
          set({ model: data, error: null });
        } else if (get().error !== null) {
          // Model unchanged, but a previous failure must not linger once a
          // poll answers again.
          set({ error: null });
        }
      }
    } catch (error: unknown) {
      if (reqId === _msFetchReqId) {
        // Audit 2026-11-04 D-25: only record the failure while there is no
        // data to show — with stale data the card keeps rendering it and the
        // next good poll replaces it.
        if (get().model === null) {
          set({ error: errMsgLocalized(error) || tRaw('Failed to load model status') });
        }
        console.error('Failed to fetch model status:', error);
      }
    }
  },
}));
