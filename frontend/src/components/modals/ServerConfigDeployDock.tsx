import { useEffect, useRef, useState } from 'react';
import { Rocket, Settings, Settings2 } from 'lucide-react';
import type { ServerConfig } from '../../types';
import { useI18n } from '../../i18n/context';
import { Button } from '../ui/Button';
import { ModalHeader } from '../ui/Modal';
import { PANEL_CLASS, useModalFocus, useModalKeys } from '../ui/modalShared';
import { ServerConfigPanel } from './ServerConfigModal';
import { DeployEnvPanel } from './DeployEnvModal';

// Must match the slot's `duration-300` — the closing timer unmounts the
// deploy panel after the slide-out has finished.
const SLIDE_MS = 300;

interface ServerConfigDeployDockProps {
  configOpen: boolean;
  deployOpen: boolean;
  config: ServerConfig;
  onConfigChange: (config: ServerConfig) => void;
  onSave: (payload?: Partial<ServerConfig>) => void;
  saving: boolean;
  message: { type: 'success' | 'error'; text: string } | null;
  onOpenDeployEnv: () => void;
  onCloseDeployEnv: () => void;
  /** Closes the whole dock (config's X / Cancel). */
  onCloseAll: () => void;
}

/**
 * Server config + environment deployment in ONE overlay. The config panel
 * is the left slot, centered like a normal modal while the deploy slot is
 * collapsed; opening "Environment Deployment" expands the right slot — the
 * config panel slides left with it, the pair stays centered, and both
 * panels stretch to the same row height. After the config page closes
 * (save / X) the deploy slot stays visible and recenters on its own
 * (audit 2026-11-26 F-01: it used to collapse invisibly while still
 * mounted, keeping its 5s polling alive behind an opacity-0 slot).
 */
export function ServerConfigDeployDock({
  configOpen, deployOpen, config, onConfigChange, onSave, saving, message,
  onOpenDeployEnv, onCloseDeployEnv, onCloseAll,
}: ServerConfigDeployDockProps) {
  const { t } = useI18n();
  const overlayRef = useRef<HTMLDivElement | null>(null);
  // Audit 2026-11-26 F-05: one ref per slot instead of a single ref swapped
  // between them. useModalFocus keys its effect on the ref IDENTITY, so
  // passing the currently-first-visible panel's ref makes focus re-run when
  // the config panel unmounts after a save (previously focus was stranded on
  // the unmounted close button and dropped to <body>).
  const configPanelRef = useRef<HTMLDivElement | null>(null);
  const deployPanelRef = useRef<HTMLDivElement | null>(null);

  // The deploy panel only mounts while visible — its hook polls the server
  // every 5s and must not run while the slot is collapsed. `mounted` keeps
  // it in the DOM for the 300ms slide-out; `expanded` drives the CSS.
  const [mounted, setMounted] = useState(deployOpen);
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    if (deployOpen) {
      setMounted(true);
      // Double rAF: let the collapsed frame paint first so the width,
      // margin and max-height transitions actually run.
      let raf2 = 0;
      const raf1 = requestAnimationFrame(() => {
        raf2 = requestAnimationFrame(() => setExpanded(true));
      });
      return () => {
        cancelAnimationFrame(raf1);
        if (raf2) cancelAnimationFrame(raf2);
      };
    }
    setExpanded(false);
    const timer = window.setTimeout(() => setMounted(false), SLIDE_MS);
    return () => window.clearTimeout(timer);
  }, [deployOpen]);

  useModalKeys(overlayRef, () => {
    if (deployOpen) onCloseDeployEnv();
    else onCloseAll();
  });
  useModalFocus(configOpen ? configPanelRef : deployPanelRef);

  return (
    <div
      ref={overlayRef}
      className="fixed inset-0 z-[95] flex items-center justify-center p-4 bg-black/60 backdrop-blur-sm"
    >
      <div className="flex w-full max-w-[1520px] items-stretch justify-center">
        {configOpen && (
          <div ref={configPanelRef} role="dialog" aria-modal="true" aria-label={t('Server Config')} tabIndex={-1}
            className={`${PANEL_CLASS} max-w-xl min-w-0 flex-[0_1_36rem]`}>
            <ModalHeader
              icon={<Settings className="w-5 h-5" />}
              title={t('Server Config')}
              onClose={onCloseAll}
              action={
                <Button size="sm" onClick={() => (deployOpen ? onCloseDeployEnv() : onOpenDeployEnv())}>
                  <Settings2 className="w-3.5 h-3.5" /> {t('Environment Deployment')}
                </Button>
              }
            />
            <ServerConfigPanel
              config={config}
              onConfigChange={onConfigChange}
              onSave={onSave}
              saving={saving}
              message={message}
              onClose={onCloseAll}
            />
          </div>
        )}
        {/* Audit 2026-11-26 F-01: visibility follows `expanded` alone —
            gating it on `configOpen` hid the panel (and its 5s polling)
            after a config save. Only the left margin depends on the config
            panel being alongside; `inert` blocks focus into the hidden
            inputs while the slot is collapsed. */}
        {mounted && (
          <div
            data-testid="deploy-slot"
            inert={!expanded}
            className={`transition-all duration-300 ease-out min-w-0 ${
              expanded
                ? `max-h-[90vh] flex-[0_1_56rem] opacity-100 ${configOpen ? 'ml-4' : 'ml-0'}`
                : 'ml-0 max-h-0 flex-[0_1_0] opacity-0'
            }`}
          >
            <div
              ref={deployPanelRef}
              role="dialog"
              aria-modal="true"
              aria-label={t('Environment Deployment')}
              tabIndex={-1}
              className={`${PANEL_CLASS} no-scrollbar h-full w-full`}
            >
              <ModalHeader
                icon={<Rocket className="w-5 h-5" />}
                title={t('Environment Deployment')}
                onClose={onCloseDeployEnv}
              />
              <DeployEnvPanel />
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
