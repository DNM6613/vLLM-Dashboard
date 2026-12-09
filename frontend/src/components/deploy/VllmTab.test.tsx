import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import type { DeployTask, VllmInfo } from '../../api/deployment';
import { I18nProvider } from '../../i18n';
import { VllmTab } from './VllmTab';

const baseInfo: VllmInfo = {
  uv: '0.12.15',
  uv_missing: false,
  pythons: ['3.12.7'],
  venvs: ['/home/uforce/.vllm'],
  vllm_version: '0.32.0',
  venv_name: '.vllm',
  cuda_versions: ['12.9', '13.0', '13.2'],
  available_versions: ['0.33.0', '0.32.0', '0.31.0'],
  latest_version: '0.33.0',
  selected: { version: '', runtime: 'builtin', cuda: '' },
  snapshot: { version: '', previous_version: '', venv: '' },
};

const renderTab = (info: VllmInfo) =>
  render(
    <I18nProvider>
      <VllmTab
        info={info}
        cudaVersion=""
        cudaInstallSystem
        currentToolkit=""
        pypiMirror=""
        onSaveMirror={vi.fn().mockResolvedValue(true)}
        onApply={vi.fn().mockResolvedValue(true)}
        busy={false}
      />
    </I18nProvider>,
  );

describe('VllmTab version picker', () => {
  afterEach(cleanup);

  it('lists detected PyPI versions, newest first, enabled by default', () => {
    renderTab(baseInfo);
    // the tab also renders the download-source combobox — pin by name
    const select = screen.getByRole('combobox', { name: 'Select version' }) as HTMLSelectElement;
    expect(Array.from(select.options).map((o) => o.value)).toEqual(
      ['0.33.0', '0.32.0', '0.31.0', '__custom'],
    );
    expect(select.disabled).toBe(false);
    // the picker opens on the newest detected version
    expect(select.value).toBe('0.33.0');
  });

  it('choosing Other… reveals the custom input', () => {
    renderTab(baseInfo);
    const select = screen.getByRole('combobox', { name: 'Select version' }) as HTMLSelectElement;
    fireEvent.change(select, { target: { value: '__custom' } });
    const input = screen.getByPlaceholderText('0.29.0') as HTMLInputElement;
    expect(input.value).toBe('');
    fireEvent.change(input, { target: { value: '0.35.1' } });
    expect(select.value).toBe('__custom');
  });

  it('keeps the legacy free-text input when no versions are detected', () => {
    renderTab({ ...baseInfo, available_versions: [], latest_version: '' });
    // the download-source combobox stays; the version picker must not
    expect(screen.queryByRole('combobox', { name: 'Select version' })).toBeNull();
    const input = screen.getByPlaceholderText('0.29.0') as HTMLInputElement;
    expect(input.value).toBe('');
  });
});

// Audit 2026-11-26 T-09: the apply button's guard is
// `busy || acting || taskBusy` — a regression in any term (e.g. taskBusy
// dropped from the expression) lets a second click fire a second remote
// install task. These cases pin each term.
describe('VllmTab in-flight double-submit guard (audit 2026-11-26 T-09)', () => {
  afterEach(cleanup);

  const runningTask: DeployTask = {
    id: 't1', kind: 'vllm', title: 'Install vLLM', status: 'running',
    steps: [], current_step: 0, error: '', suggestion: '', result: {},
    created_at: '', started_at: '', finished_at: '',
  };

  const renderOpts = (opts: {
    info?: VllmInfo;
    busy?: boolean;
    onApply?: ReturnType<typeof vi.fn>;
  }) => {
    const onApply = opts.onApply ?? vi.fn().mockResolvedValue(true);
    const utils = render(
      <I18nProvider>
        <VllmTab
          info={opts.info ?? baseInfo}
          cudaVersion=""
          cudaInstallSystem
          currentToolkit=""
          pypiMirror=""
          onSaveMirror={vi.fn().mockResolvedValue(true)}
          onApply={onApply}
          busy={opts.busy ?? false}
        />
      </I18nProvider>,
    );
    return { ...utils, onApply };
  };

  const applyBtn = () =>
    screen.getByRole('button', { name: /Install vLLM|Installing…/ }) as HTMLButtonElement;

  it('disables Install while busy and never calls onApply', () => {
    const { onApply } = renderOpts({ busy: true });
    expect(applyBtn().disabled).toBe(true);
    fireEvent.click(applyBtn());
    expect(onApply).not.toHaveBeenCalled();
  });

  it('pins Install to Installing… and blocks submit while an apply task is active (taskBusy)', () => {
    const { onApply } = renderOpts({ info: { ...baseInfo, active_task: runningTask } });
    // the label itself proves taskActive(info.active_task) is wired in
    expect(applyBtn().textContent).toContain('Installing…');
    expect(applyBtn().disabled).toBe(true);
    fireEvent.click(applyBtn());
    expect(onApply).not.toHaveBeenCalled();
  });

  it('does not pin the button for a terminal-state task', () => {
    const { onApply } = renderOpts({
      info: { ...baseInfo, active_task: { ...runningTask, status: 'success' } },
    });
    expect(applyBtn().disabled).toBe(false);
    fireEvent.click(applyBtn());
    expect(onApply).toHaveBeenCalledTimes(1);
  });

  it('double-click while an apply is in flight submits exactly once (acting guard)', async () => {
    let settle: (v: boolean) => void = () => {};
    const onApply = vi.fn().mockImplementation(
      () => new Promise<boolean>((resolve) => { settle = resolve; }),
    );
    renderOpts({ onApply });
    fireEvent.click(applyBtn());
    // acting=true: the button is disabled until the apply settles…
    expect(applyBtn().disabled).toBe(true);
    // …so a second click cannot start a second remote task
    fireEvent.click(applyBtn());
    expect(onApply).toHaveBeenCalledTimes(1);
    await act(async () => { settle(true); });
    expect(applyBtn().disabled).toBe(false);
  });
});
