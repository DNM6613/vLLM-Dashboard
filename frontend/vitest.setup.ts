// Audit 2026-11-26 T-02/F-03: every `localStorage` access in test code
// threw (Node >= 26 exposes an experimental global `localStorage` accessor
// that resolves to undefined without --localstorage-file, and jsdom's own
// storage is unavailable in this environment), so 12 auth-critical cases —
// incl. the B2 "key never in the WS URL" regression lock — never executed;
// the 13th (ChatTab FE-10) red was a cascade of that crash skipping
// cleanup(). Whenever real storage is missing, install a minimal
// in-memory Storage on globalThis (and window).

class MemoryStorage {
  private store = new Map<string, string>();

  getItem(key: string): string | null {
    return this.store.has(key) ? this.store.get(key)! : null;
  }
  setItem(key: string, value: string): void {
    this.store.set(key, String(value));
  }
  removeItem(key: string): void {
    this.store.delete(key);
  }
  clear(): void {
    this.store.clear();
  }
  key(index: number): string | null {
    return [...this.store.keys()][index] ?? null;
  }
  get length(): number {
    return this.store.size;
  }
}

// Descriptor-based check: reading the property would invoke Node's
// experimental getter (which emits a warning and returns undefined).
function storageUsable(target: object): boolean {
  const desc = Object.getOwnPropertyDescriptor(target, 'localStorage');
  if (!desc || desc.get || desc.set) return false;
  const value = desc.value as { clear?: unknown } | null | undefined;
  return !!value && typeof value.clear === 'function';
}

if (!storageUsable(globalThis)) {
  const mem = new MemoryStorage();
  Object.defineProperty(globalThis, 'localStorage', {
    value: mem,
    writable: true,
    configurable: true,
  });
  const w = (globalThis as { window?: unknown }).window;
  if (w && !storageUsable(w)) {
    Object.defineProperty(w, 'localStorage', {
      value: mem,
      writable: true,
      configurable: true,
    });
  }
}

// jsdom without pretendToBeVisual has no requestAnimationFrame — the dock's
// double-rAF expansion would never run (audit 2026-11-26 F-01 tests).
// Provide a setTimeout fallback ONLY when the environment lacks it.
if (typeof globalThis.requestAnimationFrame === 'undefined') {
  globalThis.requestAnimationFrame = (cb: () => void) => setTimeout(() => cb(Date.now()), 16);
  globalThis.cancelAnimationFrame = (id: number) => clearTimeout(id);
}
