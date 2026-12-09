// Audit 2026-11-26 F-01: pin the dock's post-save state — with the config
// page closed and the deploy env still open, the deploy slot must stay
// VISIBLE (expanded, not inert), not invisible-but-mounted with its 5s
// polling running behind an opacity-0 slot. Also pins the existing
// unmount-after-slide-out behavior and the `inert` guard on the collapsed
// slot (hidden inputs must not take focus).
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import type { ServerConfig } from '../../types';
import { I18nProvider } from '../../i18n';

vi.mock('./ServerConfigModal', () => ({
  ServerConfigPanel: () => <div data-testid="config-panel" />,
}));
vi.mock('./DeployEnvModal', () => ({
  DeployEnvPanel: () => <div data-testid="deploy-panel" />,
}));

import { ServerConfigDeployDock } from './ServerConfigDeployDock';

afterEach(() => { cleanup(); });

const CONFIG = {} as ServerConfig;

function dockProps(configOpen: boolean, deployOpen: boolean) {
  return {
    configOpen,
    deployOpen,
    config: CONFIG,
    onConfigChange: () => {},
    onSave: () => {},
    saving: false,
    message: null,
    onOpenDeployEnv: () => {},
    onCloseDeployEnv: () => {},
    onCloseAll: () => {},
  };
}

describe('ServerConfigDeployDock slot states (F-01)', () => {
  it('post-save state: config closed + deploy open -> deploy slot visible, not inert, config unmounted', async () => {
    render(
      <I18nProvider>
        <ServerConfigDeployDock {...dockProps(false, true)} />
      </I18nProvider>,
    );
    const slot = await screen.findByTestId('deploy-slot');
    // The slot expands via a double rAF after mount.
    await waitFor(() => {
      expect(slot.className).not.toContain('opacity-0');
      expect(slot.className).not.toContain('max-h-0');
      expect(slot.className).toContain('opacity-100');
    });
    expect(slot.hasAttribute('inert')).toBe(false);
    // Centered alone (no left margin without the config panel).
    expect(slot.className).toContain('ml-0');
    expect(screen.queryByTestId('config-panel')).toBeNull();
  });

  it('side-by-side state: both open -> deploy slot visible WITH the left margin', async () => {
    render(
      <I18nProvider>
        <ServerConfigDeployDock {...dockProps(true, true)} />
      </I18nProvider>,
    );
    const slot = await screen.findByTestId('deploy-slot');
    await waitFor(() => {
      expect(slot.className).toContain('opacity-100');
      expect(slot.className).toContain('ml-4');
    });
    expect(slot.hasAttribute('inert')).toBe(false);
    expect(screen.getByTestId('config-panel')).toBeTruthy();
  });

  it('closing the deploy env: slot is inert while collapsing, then unmounts (polling stops)', async () => {
    const { rerender } = render(
      <I18nProvider>
        <ServerConfigDeployDock {...dockProps(true, true)} />
      </I18nProvider>,
    );
    const slot = await screen.findByTestId('deploy-slot');
    await waitFor(() => expect(slot.className).toContain('opacity-100'));
    rerender(
      <I18nProvider>
        <ServerConfigDeployDock {...dockProps(true, false)} />
      </I18nProvider>,
    );
    expect(slot.hasAttribute('inert')).toBe(true);
    await waitFor(() => {
      expect(screen.queryByTestId('deploy-slot')).toBeNull();
    });
  });
});

// Audit 2026-11-26 F-05: useModalFocus keys on the ref identity, and the
// dock now passes the first-visible panel's ref (config while open, deploy
// afterwards). After a save unmounts the config panel, focus must follow
// into the deploy panel's close button instead of dropping to <body>.
describe('ServerConfigDeployDock focus hand-off (F-05)', () => {
  it('after the config panel unmounts, focus moves to the deploy panel close button', async () => {
    // Anchor focus OUTSIDE the dock so a stray drop to <body> (or a failed
    // restore) is distinguishable from a successful hand-off.
    const outside = document.createElement('button');
    document.body.appendChild(outside);
    outside.focus();
    try {
      const { rerender } = render(
        <I18nProvider>
          <ServerConfigDeployDock {...dockProps(true, true)} />
        </I18nProvider>,
      );
      await screen.findByTestId('deploy-slot');
      const configDialog = screen.getByRole('dialog', { name: 'Server Config' });
      expect(document.activeElement)
        .toBe(configDialog.querySelector<HTMLButtonElement>('[data-modal-close]'));

      // "Save": config panel unmounts, deploy slot stays visible (F-01).
      rerender(
        <I18nProvider>
          <ServerConfigDeployDock {...dockProps(false, true)} />
        </I18nProvider>,
      );
      const deployDialog = screen.getByRole('dialog', { name: 'Environment Deployment' });
      expect(document.activeElement)
        .toBe(deployDialog.querySelector<HTMLButtonElement>('[data-modal-close]'));
      expect(document.activeElement).not.toBe(document.body);
    } finally {
      outside.remove();
    }
  });
});
