import { create } from 'zustand';
import type { AuthStore } from '../types';

const AUTH_PROMPT_COOLDOWN_MS = 5000;

export const useAuthStore = create<AuthStore>((set, get) => ({
  authRequired: false,
  lastPromptAt: 0,
  requestAuth: () => {
    const now = Date.now();
    if (now - get().lastPromptAt < AUTH_PROMPT_COOLDOWN_MS) return;
    set({ authRequired: true, lastPromptAt: now });
  },
}));

// Audit 2026-11-04 D-26: ambient polling kept hammering the API after a 401
// flipped authRequired — every tick just produced another 401 (a 401 storm).
// Every poll tick must call this at its entry and skip the tick while the
// API-key gate is up. `getState()` is used (not the hook) so the poll loops
// stay unsubscribed from the store — no re-renders, no effect re-runs.
export function isAuthRequired(): boolean {
  return useAuthStore.getState().authRequired;
}
