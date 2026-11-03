import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import type { VllmInfo } from '../../api/deployment';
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
