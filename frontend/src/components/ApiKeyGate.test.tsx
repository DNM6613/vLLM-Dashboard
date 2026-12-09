import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nProvider } from '../i18n';
import { ApiKeyGate } from './ApiKeyGate';
import { useAuthStore } from '../stores/auth';
import { getStoredApiKey, setStoredApiKey } from '../utils/apiKey';
import { getDashboardHealth } from '../api/serverConfig';

vi.mock('../utils/apiKey', () => ({
  getStoredApiKey: vi.fn(() => ''),
  setStoredApiKey: vi.fn(),
}));
vi.mock('../api/serverConfig', () => ({
  getDashboardHealth: vi.fn(),
}));

// jsdom refuses navigation; stub reload so the post-verify reload path runs.
// Restores the original descriptor on restore().
function stubLocationReload(): { reload: ReturnType<typeof vi.fn>; restore: () => void } {
  const reload = vi.fn();
  const desc = Object.getOwnPropertyDescriptor(window, 'location');
  Object.defineProperty(window, 'location', {
    configurable: true,
    writable: true,
    value: { href: 'http://localhost/', reload },
  });
  return {
    reload,
    restore: () => {
      if (desc) Object.defineProperty(window, 'location', desc);
      else delete (window as unknown as { location?: unknown }).location;
    },
  };
}

describe('ApiKeyGate stale-key reseeding (audit 2026-10-22 FE-9)', () => {
  afterEach(() => {
    useAuthStore.setState({ authRequired: false });
    vi.clearAllMocks();
    cleanup();
  });

  it('clears the dead-key prefill once the 401 interceptor has cleared storage', () => {
    // Mounted while the key was still valid — the useState initializer
    // seeds the (soon-to-die) key even though the gate renders nothing.
    vi.mocked(getStoredApiKey).mockReturnValue('dead-key');
    useAuthStore.setState({ authRequired: false });
    const { rerender } = render(
      <I18nProvider>
        <ApiKeyGate />
      </I18nProvider>,
    );
    // 401: the interceptor clears the stored key and flips authRequired —
    // the gate's initializer never re-runs, so it must re-seed on its own.
    vi.mocked(getStoredApiKey).mockReturnValue('');
    useAuthStore.setState({ authRequired: true });
    rerender(
      <I18nProvider>
        <ApiKeyGate />
      </I18nProvider>,
    );
    // type="password": query by label rather than role (password inputs
    // expose no textbox role in jsdom's a11y tree).
    const input = screen.getByLabelText('API Key') as HTMLInputElement;
    expect(input.type).toBe('password');
    expect(input.value).toBe('');
  });
});

describe('ApiKeyGate happy path & empty-key rejection (audit 2026-11-26 T-10)', () => {
  let locationStub: { reload: ReturnType<typeof vi.fn>; restore: () => void } | null = null;

  afterEach(() => {
    useAuthStore.setState({ authRequired: false });
    locationStub?.restore();
    locationStub = null;
    vi.clearAllMocks();
    cleanup();
  });

  it('stays closed (renders nothing) while authRequired is false — the app behind it stays visible', () => {
    useAuthStore.setState({ authRequired: false });
    const { container } = render(
      <I18nProvider>
        <ApiKeyGate />
      </I18nProvider>,
    );
    expect(container.innerHTML).toBe('');
    expect(screen.queryByText('API Key Required')).toBeNull();
  });

  it('stores the typed key, verifies it, then reloads to unlock the app', async () => {
    vi.mocked(getStoredApiKey).mockReturnValue('');
    vi.mocked(getDashboardHealth).mockResolvedValue(undefined as never);
    locationStub = stubLocationReload();
    useAuthStore.setState({ authRequired: true });
    render(
      <I18nProvider>
        <ApiKeyGate />
      </I18nProvider>,
    );
    const input = screen.getByLabelText('API Key') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'fresh-key' } });
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(locationStub!.reload).toHaveBeenCalledTimes(1));
    expect(setStoredApiKey).toHaveBeenCalledWith('fresh-key');
    expect(getDashboardHealth).toHaveBeenCalledTimes(1);
  });

  it('empty (or whitespace-only) key never submits: no store write, no verify', async () => {
    vi.mocked(getStoredApiKey).mockReturnValue('');
    useAuthStore.setState({ authRequired: true });
    render(
      <I18nProvider>
        <ApiKeyGate />
      </I18nProvider>,
    );
    const input = screen.getByLabelText('API Key') as HTMLInputElement;
    const confirm = screen.getByRole('button', { name: 'Confirm' }) as HTMLButtonElement;
    // empty input: the confirm button is disabled
    expect(confirm.disabled).toBe(true);
    // even a forced form submit is refused by the handleConfirm guard
    fireEvent.submit(input.form!);
    // whitespace-only: still disabled, still refused
    fireEvent.change(input, { target: { value: '   ' } });
    expect((screen.getByRole('button', { name: 'Confirm' }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.submit(input.form!);
    expect(setStoredApiKey).not.toHaveBeenCalled();
    expect(getDashboardHealth).not.toHaveBeenCalled();
    await Promise.resolve();
    expect(setStoredApiKey).not.toHaveBeenCalled();
  });

  it('a failed verification shows the 401 error and does not reload', async () => {
    vi.mocked(getStoredApiKey).mockReturnValue('');
    vi.mocked(getDashboardHealth).mockRejectedValue(
      Object.assign(new Error('Request failed with status code 401'), {
        response: { status: 401 },
      }),
    );
    locationStub = stubLocationReload();
    useAuthStore.setState({ authRequired: true });
    render(
      <I18nProvider>
        <ApiKeyGate />
      </I18nProvider>,
    );
    const input = screen.getByLabelText('API Key') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'wrong-key' } });
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }));
    await screen.findByText('Invalid API key');
    expect(locationStub!.reload).not.toHaveBeenCalled();
  });
});
