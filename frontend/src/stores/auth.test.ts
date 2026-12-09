// Audit 2026-11-26 T-10: stores/auth.ts (authRequired gate + the 401-storm
// cooldown of audit 2026-11-04 D-26) had no test at all. These cases pin
// the state transitions the 401 interceptor and every poll tick depend on.
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { isAuthRequired, useAuthStore } from './auth';

const COOLDOWN_MS = 5000;

describe('useAuthStore authRequired gate (audit 2026-11-26 T-10)', () => {
  beforeEach(() => {
    useAuthStore.setState({ authRequired: false, lastPromptAt: 0 });
  });

  afterEach(() => {
    useAuthStore.setState({ authRequired: false, lastPromptAt: 0 });
  });

  it('starts (and can be reset) with the gate closed', () => {
    expect(useAuthStore.getState().authRequired).toBe(false);
    expect(isAuthRequired()).toBe(false);
  });

  it('requestAuth flips authRequired on and stamps lastPromptAt', () => {
    const before = Date.now();
    useAuthStore.getState().requestAuth();
    const state = useAuthStore.getState();
    expect(state.authRequired).toBe(true);
    expect(state.lastPromptAt).toBeGreaterThanOrEqual(before);
    // the poll-tick entry point sees the same state without subscribing
    expect(isAuthRequired()).toBe(true);
  });

  it('suppresses further prompts inside the cooldown (401 storm guard)', () => {
    useAuthStore.getState().requestAuth();
    const firstPromptAt = useAuthStore.getState().lastPromptAt;
    // hypothetical: the gate got closed again right away, then more 401s arrive
    useAuthStore.setState({ authRequired: false });
    useAuthStore.getState().requestAuth();
    useAuthStore.getState().requestAuth();
    // still suppressed: no re-flip, and the original prompt time is kept
    expect(useAuthStore.getState().authRequired).toBe(false);
    expect(useAuthStore.getState().lastPromptAt).toBe(firstPromptAt);
  });

  it('allows a new prompt once the cooldown has elapsed', () => {
    useAuthStore.setState({ lastPromptAt: Date.now() - (COOLDOWN_MS + 1000) });
    useAuthStore.getState().requestAuth();
    expect(useAuthStore.getState().authRequired).toBe(true);
  });

  it('isAuthRequired tracks the live store state', () => {
    expect(isAuthRequired()).toBe(false);
    useAuthStore.setState({ authRequired: true });
    expect(isAuthRequired()).toBe(true);
    useAuthStore.setState({ authRequired: false });
    expect(isAuthRequired()).toBe(false);
  });
});