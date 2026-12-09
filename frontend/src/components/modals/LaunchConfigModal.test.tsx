import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { I18nProvider } from '../../i18n';
import { LaunchConfigModal } from './LaunchConfigModal';

function mockScrollHeight(ctl: { value: number }) {
  Object.defineProperty(HTMLTextAreaElement.prototype, 'scrollHeight', {
    configurable: true,
    get: () => ctl.value,
  });
}

function renderModal(envVars = 'A=1', commandValue = 'vllm serve /m') {
  function Harness() {
    const [env, setEnv] = useState(envVars);
    const [cmd, setCmd] = useState(commandValue);
    return (
      <I18nProvider>
        <LaunchConfigModal
          modelName="m"
          modelPath="/models/m"
          command={cmd}
          onCommandChange={setCmd}
          envVars={env}
          onEnvVarsChange={setEnv}
          onSave={() => {}}
          saving={false}
          onClose={() => {}}
        />
      </I18nProvider>
    );
  }
  const utils = render(<Harness />);
  const env = utils.container.querySelector('#lc-env-vars') as HTMLTextAreaElement;
  const cmd = utils.container.querySelector('#lc-start-command') as HTMLTextAreaElement;
  return { ...utils, env, cmd };
}

describe('LaunchConfigModal textarea auto-resize', () => {
  const ctl = { value: 100 };

  beforeEach(() => {
    ctl.value = 100;
    mockScrollHeight(ctl);
  });

  afterEach(() => {
    delete (HTMLTextAreaElement.prototype as unknown as { scrollHeight?: unknown }).scrollHeight;
    vi.restoreAllMocks();
  });

  it('sizes each textarea to content exactly (scrollHeight, no trailing blank line)', () => {
    const { env, cmd } = renderModal();
    expect(env.style.height).toBe('100px');
    expect(cmd.style.height).toBe('100px');
  });

  it('hides scrollbars on both textareas', () => {
    const { env, cmd } = renderModal();
    expect(env.className).toContain('no-scrollbar');
    expect(cmd.className).toContain('no-scrollbar');
  });

  it('grows when the content grows', () => {
    const { env } = renderModal();
    expect(env.style.height).toBe('100px');
    ctl.value = 200;
    fireEvent.change(env, { target: { value: 'A=1\nB=2' } });
    expect(env.style.height).toBe('200px');
  });
});

// Audit 2026-11-26 T-09: the Save button is gated by `disabled={saving}` —
// without it a second click fires onSave while a save is in flight (a
// second config write / model restart trigger upstream).
describe('LaunchConfigModal save double-submit guard (audit 2026-11-26 T-09)', () => {
  // no scrollHeight mock needed: the guard is the button's disabled state.
  // cleanup() is required here — the earlier describe never tears its
  // renders down, so screen queries would also hit those modals.
  beforeEach(cleanup);
  afterEach(cleanup);

  const saveBtn = () => screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement;

  it('disables Save while saving and never calls onSave', () => {
    const onSave = vi.fn();
    render(
      <I18nProvider>
        <LaunchConfigModal
          modelName="m"
          modelPath="/models/m"
          command="vllm serve /m"
          onCommandChange={() => {}}
          envVars="A=1"
          onEnvVarsChange={() => {}}
          onSave={onSave}
          saving
          onClose={() => {}}
        />
      </I18nProvider>,
    );
    expect(saveBtn().disabled).toBe(true);
    fireEvent.click(saveBtn());
    expect(onSave).not.toHaveBeenCalled();
  });

  it('a double click across the save round-trip calls onSave exactly once', () => {
    const onSave = vi.fn();
    function Harness() {
      // the parent flips saving=true as soon as the save starts — the
      // classic double-click race window
      const [saving, setSaving] = useState(false);
      return (
        <I18nProvider>
          <LaunchConfigModal
            modelName="m"
            modelPath="/models/m"
            command="vllm serve /m"
            onCommandChange={() => {}}
            envVars="A=1"
            onEnvVarsChange={() => {}}
            saving={saving}
            onSave={() => {
              setSaving(true);
              onSave();
            }}
            onClose={() => {}}
          />
        </I18nProvider>
      );
    }
    render(<Harness />);
    expect(saveBtn().disabled).toBe(false);
    fireEvent.click(saveBtn());
    expect(onSave).toHaveBeenCalledTimes(1);
    // save in flight → the button is disabled, the second click is inert
    expect(saveBtn().disabled).toBe(true);
    fireEvent.click(saveBtn());
    expect(onSave).toHaveBeenCalledTimes(1);
  });
});
