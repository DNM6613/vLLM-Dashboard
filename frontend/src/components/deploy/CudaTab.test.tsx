import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import type { CudaInfo, DeployTask } from '../../api/deployment';
import { I18nProvider } from '../../i18n';
import { CudaTab } from './CudaTab';

const baseInfo: CudaInfo = {
  versions: ['13.2', '13.4'],
  versions_source: 'repo',
  min_driver: { '12.9': 575, '13.0': 580, '13.1': 590, '13.2': 595, '13.3': 610, '13.4': 615 },
  selected: '',
  install_system: true,
  driver_major: 595,
  selected_driver_major: null,
  driver_max_cuda: '13.2',
  selected_driver_max_cuda: '',
  current_toolkit: '13.0',
  installed_toolkit: '',
};

const renderTab = (info: CudaInfo) =>
  render(
    <I18nProvider>
      <CudaTab
        locked={false}
        info={info}
        pickedVersion=""
        onPickVersion={vi.fn()}
        installSystem
        onApply={vi.fn().mockResolvedValue(true)}
        busy={false}
      />
    </I18nProvider>,
  );

describe('CudaTab', () => {
  afterEach(cleanup);

  it('renders the versions from the live repo probe', () => {
    renderTab(baseInfo);
    expect(screen.getByText('CUDA 13.2')).toBeTruthy();
    expect(screen.getByText('CUDA 13.4')).toBeTruthy();
    expect(
      screen.queryByText('NVIDIA repo query failed — showing the built-in version list'),
    ).toBeNull();
  });

  it('shows a fallback notice when the repo probe degraded', () => {
    renderTab({ ...baseInfo, versions_source: 'fallback' });
    expect(
      screen.getByText('NVIDIA repo query failed — showing the built-in version list'),
    ).toBeTruthy();
  });
});

// Audit 2026-11-26 T-09 (same guard family as VllmTab): the apply button is
// gated by `busy || acting || taskActive(info.active_task)` — pin the
// external terms so a regression cannot fire a second remote CUDA install.
describe('CudaTab in-flight double-submit guard (audit 2026-11-26 T-09)', () => {
  afterEach(cleanup);

  const renderTabOpts = (opts: { info?: CudaInfo; busy?: boolean; onApply?: ReturnType<typeof vi.fn> }) => {
    const onApply = opts.onApply ?? vi.fn().mockResolvedValue(true);
    const utils = render(
      <I18nProvider>
        <CudaTab
          locked={false}
          info={opts.info ?? baseInfo}
          pickedVersion="13.2"
          onPickVersion={vi.fn()}
          installSystem
          onApply={onApply}
          busy={opts.busy ?? false}
        />
      </I18nProvider>,
    );
    return { ...utils, onApply };
  };

  const applyBtn = () =>
    screen.getByRole('button', { name: /Install CUDA Toolkit|Installing CUDA…/ }) as HTMLButtonElement;

  it('disables the apply button while busy and never calls onApply', () => {
    const { onApply } = renderTabOpts({ busy: true });
    expect(applyBtn().disabled).toBe(true);
    fireEvent.click(applyBtn());
    expect(onApply).not.toHaveBeenCalled();
  });

  it('pins the button to Installing CUDA… and blocks submit while a task is active (taskBusy)', () => {
    const task: DeployTask = {
      id: 't1', kind: 'cuda', title: 'Install CUDA', status: 'running',
      steps: [], current_step: 0, error: '', suggestion: '', result: {},
      created_at: '', started_at: '', finished_at: '',
    };
    const { onApply } = renderTabOpts({ info: { ...baseInfo, active_task: task } });
    expect(applyBtn().textContent).toContain('Installing CUDA…');
    expect(applyBtn().disabled).toBe(true);
    fireEvent.click(applyBtn());
    expect(onApply).not.toHaveBeenCalled();
  });

  it('double-click while an apply is in flight submits exactly once (acting guard)', async () => {
    let settle: (v: boolean) => void = () => {};
    const onApply = vi.fn().mockImplementation(
      () => new Promise<boolean>((resolve) => { settle = resolve; }),
    );
    renderTabOpts({ onApply });
    fireEvent.click(applyBtn());
    expect(applyBtn().disabled).toBe(true);
    fireEvent.click(applyBtn());
    expect(onApply).toHaveBeenCalledTimes(1);
    settle(true);
    await vi.waitFor(() => expect(applyBtn().disabled).toBe(false));
  });
});
