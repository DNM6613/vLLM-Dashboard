import api from './client';
import { tRaw } from '../i18n/strings';

// ---- types -----------------------------------------------------------------

export interface DriverTag {
  key: string;
  label: string;
  color: string;
}

export interface DriverRow {
  package: string;
  version: number | null;
  attrs: string[];
  tags: DriverTag[];
  recommended: boolean;
  nouveau: boolean;
  installed?: boolean;
  note?: string;
}

export interface DriverList {
  gpu_models: string[];
  drivers: DriverRow[];
  current_driver: string;
  current_major: number | null;
  min_driver: number;
  driver_min_cuda: Record<string, string>;
  pending_task: { id: string; package: string; status: string } | null;
  active_task: DeployTask | null;
}

export interface PreflightItem {
  key: string;
  label: string;
  status: 'ok' | 'warn' | 'fail';
  value: string;
  detail: string;
}

export interface Preflight {
  ok: boolean;
  blocking: boolean;
  items: PreflightItem[];
  checked_at: string;
}

export interface CudaInfo {
  versions: string[];
  // 'repo' = live NVIDIA apt repo probe; 'fallback' = static built-in list
  // (repo unreachable / unparseable) — the UI surfaces the distinction.
  versions_source: 'repo' | 'fallback';
  min_driver: Record<string, number>;
  selected: string;
  install_system: boolean;
  driver_major: number | null;
  selected_driver_major: number | null;
  driver_max_cuda: string;
  selected_driver_max_cuda: string;
  current_toolkit: string;
  installed_toolkit: string;
  // Latest cuda-kind task (any status) + log tail — the tab renders the
  // install progress / outcome in place.
  active_task?: DeployTask | null;
}

export interface VllmInfo {
  uv: string;
  uv_missing: boolean;
  pythons: string[];
  venvs: string[];
  vllm_version: string;
  venv_name: string;
  cuda_versions: string[];
  // Stable versions on PyPI (newest first, capped) — [] when the PyPI
  // probe failed; the UI then keeps the free-text version input.
  available_versions: string[];
  latest_version: string;
  selected: { version: string; runtime: string; cuda: string };
  snapshot: { version: string; previous_version: string; venv: string };
  // Latest vllm-kind task (rollbacks included) + log tail — install
  // progress / outcome rendered in place of the removed task center.
  active_task?: DeployTask | null;
}

export interface DeployTask {
  id: string;
  kind: string;
  title: string;
  status: 'queued' | 'running' | 'success' | 'failed' | 'cancelled' | 'awaiting_reboot' | 'interrupted';
  steps: { name: string; status: string }[];
  current_step: number;
  error: string;
  suggestion: string;
  result: Record<string, unknown>;
  created_at: string;
  started_at: string;
  finished_at: string;
  log_tail?: string[];
}

export interface DeployState {
  mirrors: { pypi: string; hf: string };
  selected: {
    driver: string;
    cuda: string;
    cuda_install_system: boolean;
    vllm_version: string;
    vllm_runtime: string;
  };
  snapshots: {
    driver: { current_pkg: string; previous_pkg: string; previous_version: string };
    cuda: { installed_version: string; toolkit_path: string };
    vllm: { version: string; previous_version: string; venv: string };
  };
  history: { ts: string; kind: string; title: string; status: string }[];
  current_driver_major: number | null;
  pending_driver_task: { id: string; package: string; status: string } | null;
  // Newest deployment task of any kind (any status) + log tail — the
  // modal renders it as a global progress banner on tabs that do not
  // surface the task themselves.
  active_task?: DeployTask | null;
  // The server the deployment modal operates on (badge above the tabs).
  target?: { host: string; ssh_port: number; ssh_username: string } | null;
  locks: { cuda: boolean };
}

// ---- endpoints -------------------------------------------------------------

export const getPreflight = async (): Promise<Preflight> => {
  const response = await api.get('/deployment/preflight', { timeout: 90000 });
  return response.data;
};

export const getDrivers = async (): Promise<DriverList> => {
  const response = await api.get('/deployment/drivers', { timeout: 60000 });
  return response.data;
};

export const applyDriver = async (pkg: string): Promise<{ status: string; task_id: string }> => {
  const response = await api.post('/deployment/drivers/apply', { package: pkg });
  return response.data;
};

// Backend worst case is 45s + 30s of serial SSH probes plus the NVIDIA
// repo version probe (capped ~75s; TTL-cached so it rarely rides a
// request). The timeout must cover that or the 504 hint never reaches.
export const getCudaInfo = async (): Promise<CudaInfo> => {
  const response = await api.get('/deployment/cuda', { timeout: 180000 });
  return response.data;
};

export const applyCuda = async (version: string, installSystem: boolean): Promise<{ status: string; task_id: string | null; message?: string }> => {
  const response = await api.post('/deployment/cuda/apply', { version, install_system: installSystem });
  return response.data;
};

// Worst case: 45s vLLM env probe + the PyPI version fetch (≤30s, TTL-
// cached so it rarely rides a request).
export const getVllmInfo = async (): Promise<VllmInfo> => {
  const response = await api.get('/deployment/vllm', { timeout: 90000 });
  return response.data;
};

export interface VllmApplyPayload {
  version: string;
  runtime_mode: 'builtin' | 'system';
  env_mode: 'new' | 'existing';
  venv_name: string;
  python_version: string;
  source_build: boolean;
  auto_register_service: boolean;
  cuda_version?: string;
}

export const applyVllm = async (payload: VllmApplyPayload): Promise<{ status: string; task_id: string }> => {
  const response = await api.post('/deployment/vllm/apply', payload);
  return response.data;
};

// Audit 2026-10-20 P3-8 (user ruling): the task-center wrappers
// (getTasks/getTask/getTaskLog/cancelTask) were deleted with their dead
// backend endpoints — the task center UI is gone; in-flight task state is
// surfaced via getDeployState().active_task instead.

export const getDeployState = async (): Promise<DeployState> => {
  const response = await api.get('/deployment/state', { timeout: 60000 });
  return response.data;
};

export const updateDeployState = async (payload: {
  mirrors?: { pypi?: string; hf?: string };
  selected?: Partial<DeployState['selected']>;
}): Promise<DeployState> => {
  const response = await api.put('/deployment/state', payload);
  return response.data;
};

export const rebootServer = async (): Promise<{ status: string; task_id: string }> => {
  const response = await api.post('/deployment/reboot');
  return response.data;
};

export const rollbackEnv = async (target: 'driver' | 'vllm'): Promise<{ status: string; task_id: string }> => {
  const response = await api.post('/deployment/rollback', { target });
  return response.data;
};

// ---- helpers -----------------------------------------------------------------

export const API_ERROR_PREFIX = 'Request failed with status';

export function apiErrorMessage(err: unknown): string {
  const e = err as {
    response?: {
      data?: { detail?: unknown; error?: { message?: unknown } };
    };
    message?: string;
  };
  const data = e?.response?.data;
  // The backend's error handler serializes every HTTPException to
  // { error: { code, message, ... } } — that is the primary shape.
  if (data?.error && typeof data.error.message === 'string' && data.error.message) {
    return data.error.message;
  }
  const detail = data?.detail;
  if (typeof detail === 'string' && detail) return detail;
  if (Array.isArray(detail) && detail.length > 0) {
    const first = detail[0] as { msg?: string };
    if (typeof first?.msg === 'string') return first.msg;
  }
  if (typeof e?.message === 'string' && e.message && !e.message.startsWith(API_ERROR_PREFIX)) return e.message;
  // Audit 2026-10-23 D-8: localized fallback (was hardcoded English).
  return tRaw('Request failed');
}
