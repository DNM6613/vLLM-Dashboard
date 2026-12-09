// Audit 2026-11-26 T-03: the 401 response interceptor in client.ts
// (clear the stored key + flip authRequired so ApiKeyGate re-opens) had
// zero coverage — client.test.ts replaces axios wholesale, so the
// interceptors registered there were never exercised. These cases run the
// REAL axios instance from client.ts (real request/response interceptors)
// with a custom adapter, so no network is involved: the adapter is just
// where the fake HTTP response is injected.
import { AxiosError, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import api from './client';
import { getStoredApiKey } from '../utils/apiKey';
import { useAuthStore } from '../stores/auth';

type FakeAdapter = (config: InternalAxiosRequestConfig) => Promise<AxiosResponse>;

function adapterRespondingWith(status: number, data: unknown): FakeAdapter {
  return (config) => {
    const response = {
      data,
      status,
      statusText: '',
      headers: {},
      config,
    } as AxiosResponse;
    if (status >= 200 && status < 300) return Promise.resolve(response);
    return Promise.reject(
      new AxiosError(
        `Request failed with status code ${status}`,
        AxiosError.ERR_BAD_RESPONSE,
        config,
        null,
        response,
      ),
    );
  };
}

describe('client.ts 401 response interceptor (audit 2026-11-26 T-03)', () => {
  beforeEach(() => {
    localStorage.clear();
    // The store is module-level; reset the gate + cooldown between cases.
    useAuthStore.setState({ authRequired: false, lastPromptAt: 0 });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('attaches the stored key as X-API-Key on outgoing requests', async () => {
    localStorage.setItem('vllm_api_key', 'good-key');
    let seen: unknown = null;
    const inner = adapterRespondingWith(200, { ok: true });
    const adapter: FakeAdapter = (config) => {
      seen = config.headers.get('X-API-Key');
      return inner(config);
    };
    const res = await api.get('/probe', { adapter });
    expect(res.status).toBe(200);
    expect(seen).toBe('good-key');
  });

  it('401 clears the stored key and re-opens the auth gate, still rejecting', async () => {
    localStorage.setItem('vllm_api_key', 'dead-key');
    await expect(
      api.get('/probe', { adapter: adapterRespondingWith(401, {}) }),
    ).rejects.toThrow(/401/);
    // dead key must not survive — the gate re-asks instead of pre-filling it
    expect(getStoredApiKey()).toBe('');
    expect(localStorage.getItem('vllm_api_key')).toBeNull();
    // authRequired flipped → ApiKeyGate renders
    expect(useAuthStore.getState().authRequired).toBe(true);
  });

  it('200 keeps the stored key and leaves the gate closed', async () => {
    localStorage.setItem('vllm_api_key', 'good-key');
    const res = await api.get('/probe', { adapter: adapterRespondingWith(200, { ok: true }) });
    expect(res.data).toEqual({ ok: true });
    expect(getStoredApiKey()).toBe('good-key');
    expect(useAuthStore.getState().authRequired).toBe(false);
  });

  it('non-401 errors propagate untouched without clearing the key', async () => {
    localStorage.setItem('vllm_api_key', 'good-key');
    await expect(
      api.get('/probe', { adapter: adapterRespondingWith(500, {}) }),
    ).rejects.toThrow(/500/);
    expect(getStoredApiKey()).toBe('good-key');
    expect(useAuthStore.getState().authRequired).toBe(false);
  });

  it('a network-level failure (no response) leaves the key and gate alone', async () => {
    localStorage.setItem('vllm_api_key', 'good-key');
    await expect(
      api.get('/probe', {
        adapter: () =>
          Promise.reject(
            new AxiosError('Network Error', AxiosError.ERR_NETWORK),
          ),
      }),
    ).rejects.toThrow(/Network Error/);
    expect(getStoredApiKey()).toBe('good-key');
    expect(useAuthStore.getState().authRequired).toBe(false);
  });
});