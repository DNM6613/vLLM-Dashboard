import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.tsx'
import { I18nProvider } from './i18n'
import { applyTheme, getStoredTheme } from './hooks/useTheme'

declare const __BUILD_HASH__: string

applyTheme(getStoredTheme())

// Audit 2026-11-04 D-41: the deploy verify step greps this value out of
// the built bundle (vite `define` injects it at build time from the
// VDB_BUILD_HASH build arg) — a stable, i18n-independent fingerprint of
// the deployed frontend.
document.documentElement.setAttribute('data-build-hash', __BUILD_HASH__)

createRoot(document.getElementById('root')!).render(
  <I18nProvider>
    <App />
  </I18nProvider>,
)
