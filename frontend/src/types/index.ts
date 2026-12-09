export interface GPUInfo {
  index: number;
  name: string;
  memory_total_mb: number;
  memory_used_mb: number;
  temperature_c: number;
  power_draw_w: number;
  power_limit_w: number;
  utilization_gpu: number;
  utilization_memory: number;
  pcie_gen?: number | null;
  pcie_width?: number | null;
  pcie_rx_mbs?: number | null;
  pcie_tx_mbs?: number | null;
}

export interface CPUInfo {
  model: string;
  count: number;
  usage: number;
}

export interface MemoryInfo {
  total: number;
  used: number;
  free: number;
  usage: number;
}

export interface DiskInfo {
  total: number;
  used: number;
  free: number;
  usage: number;
}

export interface HardwareMetrics {
  gpus: GPUInfo[];
  cpu: CPUInfo;
  memory: MemoryInfo;
  disk: DiskInfo;
}

export interface SoftwareInfo {
  os: string;
  gpu_driver: string;
  cuda_runtime: string;
  vllm: string;
}

export interface ServerConfig {
  id: string;
  host: string;
  api_key?: string;
  use_auth: boolean;
  ssh_port: number;
  ssh_username: string;
  ssh_password?: string;
  ssh_key_path?: string;
  venv_name: string;
  model_save_path?: string;
  bmc_host: string;
  bmc_username: string;
  bmc_password?: string;
  /** RMCP+ (IPMI over UDP) port; injected into ipmitool via `-P`. */
  bmc_rmcp_port?: number;
  hf_token?: string | null;
}

// Network-layer state of a header light, probed fresh per request on the
// backend: "up" (green baseline), "degraded" (a single consecutive ICMP
// ping failure — yellow), "down" (>= 2 consecutive failures — red).
export type NetState = 'up' | 'degraded' | 'down';

// Specific service/network error code driving the light's text label.
// "http:<status>" covers vLLM /health non-2xx responses.
export type ProbeErrorCode =
  | 'not_configured'
  | 'ping'
  | 'timeout'
  | 'refused'
  | 'auth'
  | 'no_response'
  | (string & {});

export interface ServerHealth {
  status: string;
  version?: string;
  mode?: string;
  uptime_seconds?: number;
  /** v6: TCP 8000 answered. */
  reachable?: boolean;
  /** v6: /health returned 2xx. */
  service_ok?: boolean;
  error_code?: ProbeErrorCode | null;
  error?: string;
  latency_ms?: number;
}

export interface SshStatus {
  connected: boolean;
  error?: string;
  host_down?: boolean;
  /** v6: per-request ICMP ping state (up / degraded / down). */
  net_state?: NetState;
  error_code?: ProbeErrorCode | null;
  ping_rtt_ms?: number | null;
}

/** Power verbs the power-off dialog can issue.
 *  off/soft/reset/cycle are IPMI chassis commands (require a BMC);
 *  reboot is the SSH-only graceful restart available without a BMC. */
export type PowerAction = 'off' | 'soft' | 'reset' | 'cycle' | 'reboot';

export interface BmcStatus {
  configured: boolean;
  connected: boolean;
  power: 'on' | 'off' | null;
  /** True when `power` comes from a probe that just succeeded (not a sticky
   *  last-known value held while the BMC is unreachable). */
  powerFresh?: boolean;
  error?: string;
  /** v6: per-request ICMP ping state (up / degraded / down). */
  net_state?: NetState;
  error_code?: ProbeErrorCode | null;
  ping_rtt_ms?: number | null;
}

export interface DownloadProgressInfo {
  name: string;
  progress: number;
  sizeBytes: number;
  totalSizeBytes: number;
  stalledSecs: number | null;
}

export interface CliStatus {
  success: boolean;
  hf_installed: boolean;
}

export interface InstallCliResponse {
  status: string;
  pid: number | null;
  log_file: string;
}

export type InstallStatus = 'installing' | 'complete' | 'failed' | 'not_found';

export interface InstallStatusResponse {
  status: InstallStatus;
  message: string;
  log?: string;
}

export const ModelStatus = {
  DOWNLOADED: 'downloaded',
  LOADING: 'loading',
  RUNNING: 'running',
  STOPPED: 'stopped',
  FAILED: 'failed',
} as const;

export type ModelStatusValue = typeof ModelStatus[keyof typeof ModelStatus];

export interface ModelInfo {
  id: string;
  name: string;
  status: ModelStatusValue;
  path: string;
  size_bytes: number;
  config?: { name: string; path: string };
  created_at?: string;
  updated_at?: string;
  last_started_at?: string | null;
  error_message?: string;
  locked?: boolean;
  benchmark?: BenchmarkInfo | null;
}

export interface BenchmarkInfo {
  tokens_per_second: number;
  prompt_tokens: number;
  completion_tokens: number;
  elapsed_seconds: number;
  at: string;
}

export interface BenchmarkResult {
  tokens_per_second: number;
  prompt_tokens: number;
  completion_tokens: number;
  elapsed_seconds: number;
  // Not returned by the backend — the UI stamps Date.now() on save.
  timestamp?: number;
}

export interface ModelRuntimeStatus {
  status: 'connected' | 'disconnected';
  models: string[];
  running_requests: number | null;
  waiting_requests: number | null;
  kv_cache_usage_pct: number | null;
  generation_tokens_per_s: number | null;
  prompt_tokens_per_s: number | null;
  generation_tokens_total: number | null;
  prompt_tokens_total: number | null;
  mtp_hit_rate_pct: number | null;
  prefix_cache_hit_rate_pct: number | null;
  mtp_hit_rate_cumulative_pct: number | null;
  prefix_cache_hit_rate_cumulative_pct: number | null;
  avg_ttft_s: number | null;
  avg_tpot_ms: number | null;
  avg_e2e_latency_s: number | null;
  admission_rejections_total: number | null;
  num_preemptions_total: number | null;
  avg_queue_s: number | null;
  avg_prefill_s: number | null;
  avg_decode_s: number | null;
  api_port: number | null;
  api_key: string | null;
  timestamp: number;
}

export interface StopResult {
  status: string;
  stopped: boolean;
  error?: string;
}

export interface LaunchConfig {
  model_id: string;
  start_command: string;
  env_vars?: string;
}

export interface LaunchConfigResponse {
  has_config: boolean;
  config: LaunchConfig | null;
}

export interface AuthStore {
  authRequired: boolean;
  lastPromptAt: number;
  requestAuth: () => void;
}

// Audit follow-up 2026-12-09 (banner semantics): the ModelList banner is
// fed by several failure channels (fetch, download, launch-config load,
// skipped start). `kind` picks the banner label so a download failure no
// longer renders as "Sync failed".
export type BannerErrorKind = 'sync' | 'download' | 'launch-config' | 'start';

export interface BannerError {
  kind: BannerErrorKind;
  text: string;
}

export interface ModelStore {
  models: ModelInfo[];
  loading: boolean;
  error: BannerError | null;
  fetchModels: () => Promise<void>;
  syncModelStatus: () => Promise<{ synced: boolean; synced_count?: number; error?: string }>;
  stopModel: (modelId: string) => Promise<StopResult>;
  startModel: (modelId: string) => Promise<{ status: string; model_id: string; command: string }>;
  setModelLock: (modelId: string, locked: boolean) => Promise<{ model_id: string; locked: boolean; unlocked: string[] }>;
  clearError: () => void;
  scanModels: () => Promise<{ count: number; error?: string; removed_stale?: string[] }>;
  getLaunchConfig: (modelId: string) => Promise<LaunchConfigResponse>;
  saveLaunchConfig: (modelId: string, config: { start_command: string; env_vars: string }) => Promise<void>;
  deleteModel: (modelId: string) => Promise<void>;
}

export interface HardwareStore {
  gpus: GPUInfo[];
  cpu: CPUInfo | null;
  memory: MemoryInfo | null;
  disk: DiskInfo | null;
  software: SoftwareInfo | null;
  // Audit 2026-10-22 FE-7: epoch ms of the last successful data write —
  // lets the cards mark themselves stale when the WS feed goes quiet
  // (e.g. a deployment task occupies SSH and the probe cannot run).
  lastUpdated: number | null;
  addMetrics: (payload: MetricsPayload) => void;
  fetchHardwareMetrics: () => Promise<void>;
  fetchSoftware: () => Promise<void>;
}

export interface MetricsPayload {
  gpus: GPUInfo[];
  cpu: CPUInfo | null;
  memory: MemoryInfo | null;
  disk: DiskInfo | null;
  timestamp: number;
  error?: string;
}
