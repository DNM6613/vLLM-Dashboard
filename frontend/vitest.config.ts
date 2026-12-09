import react from '@vitejs/plugin-react';
import { defineConfig } from 'vitest/config';

export default defineConfig({
  plugins: [react()],
  test: {
    environment: 'jsdom',
    // Audit 2026-11-26 T-02/F-03: pin jsdom's localStorage over Node's
    // experimental global accessor (see vitest.setup.ts) — without this,
    // 12 auth-critical test cases silently never executed.
    setupFiles: ['./vitest.setup.ts'],
  },
});
