# vLLM-Dashboard

[中文](README-CN.md)

A management panel for vLLM inference servers: monitor model and server hardware status remotely in real time through a browser. Configure environment variables and model launch parameters with ease, with an integrated SSH-based console for server configuration management.

## Features

- **Model management**: view loaded models, start/stop inference services with one click, configure launch parameters
- **Real-time monitoring**: running/queued request counts; hardware metrics (GPU, CPU, memory) refreshed in real time
- **Model download**: pull models from Hugging Face with visible progress
- **Benchmarking**: built-in performance test
- **Web terminal**: built-in SSH console, no extra client needed
- **Power management**: remote power on/off and power status via BMC/IPMI; without BMC/IPMI, remote shutdown via SSH only
- **Server configuration**: unified management of the target server's SSH, inference API, and BMC credentials
- **Access protection**: API-key gate; Chinese/English UI and light/dark themes

## Scope

- Self-hosted single LLM inference server, e.g. debugging and operations of AI servers in labs / data centers

## Environment

- **Deployment environment**: Linux / Windows, Docker or Python 3.10+
- **Managed target**: Linux server with SSH enabled, running the vLLM engine on NVIDIA GPU + CUDA (other GPU brands not supported yet — no test platform available)
- **Browser**: Chrome / Edge / Firefox and other modern browsers
- **API key (optional)**: set `VLLM_DASHBOARD_API_KEY` (or `API_KEY`) in `.env` to gate every API behind the `X-API-Key` header — the UI prompts for the key on first visit. Leave it empty (default) for open access; `tools/server_deploy.py` takes the same key as `DEPLOY_API_KEY` for its health checks.

## Security Notes

- The dashboard (and the vLLM API it manages) is plain `http://` by default. With an API key set, the key travels **unencrypted** in the `X-API-Key` header and is stored in the browser's `localStorage` (readable by any script on the same origin or a malicious browser extension).
- On a trusted lab / data-center LAN this is acceptable. **If you expose the dashboard beyond that network, put a TLS-terminating reverse proxy (Nginx / Caddy) in front** — the app has no built-in TLS.
- Model launch configs (which may contain the vLLM API key) are stored in plaintext under `data/model_launch_configs/` (directory mode 700).

## Installation

One-line install (fetches the source, installs dependencies, and builds the frontend):

Linux / macOS:

```bash
curl -fsSL https://cdn.jsdelivr.net/gh/DNM6613/vLLM-Dashboard@master/install.sh | bash
```

Windows:

```powershell
curl -fsSL https://cdn.jsdelivr.net/gh/DNM6613/vLLM-Dashboard@master/install.ps1 -o $env:TEMP\vd-install.ps1; powershell -ExecutionPolicy Bypass -File $env:TEMP\vd-install.ps1
```

On machines without GitHub access (e.g. intranet hosts), point `VLLM_DASHBOARD_REPO` at a reachable source mirror, then fetch the install script from that mirror.

Integrity: the installer verifies the tarball SHA256 — against the `Archive-Sha256` response header when the source provides one (GitHub does), otherwise against the `VLLM_DASHBOARD_SHA256` environment variable; with neither available the install aborts instead of skipping the check (audit 2026-11-04 D-05).

Docker remote deploy: `tools/server_deploy.py` packages the app locally, uploads it, builds the Docker image on the target, and swaps the container. Set the three required variables, then run:

```bash
export DEPLOY_TARGET=<server-IP>
export DEPLOY_USER=<ssh-user>
export SERVER_PASS=<ssh-password>
python tools/server_deploy.py deploy
```

The target server needs Docker and SSH; the local machine needs Python 3.10+ with `paramiko`. `verify` re-checks a running deployment and `probe` shows its current state.

Optional deploy environment variables — every value is strictly validated when the script starts, and an invalid one aborts the run with `ENV_INVALID` before anything is uploaded:

| Variable | Default | Meaning |
|----------|---------|---------|
| `DEPLOY_KEEP_IMAGES` | `5` | After a **successful** deploy, keep only the newest N image tags on the target and prune the rest (best-effort — a pruning failure is never fatal). `0` disables pruning. |
| `DEPLOY_MIN_FREE_PCT` | `15` | Refuse to start a deploy when the target has less than this percent of disk free (checked before tar / upload / build; must be ≤ 95). `0` disables the check. |
| `DEPLOY_DISK_PROBE_PATH` | `/` | The path the free-space check probes (`df -P`). Point it at the filesystem where the build actually lands when `DEPLOY_BUILD_DIR` sits on a separate mount. |
| `DEPLOY_CONTAINER` | `vllm-dashboard` | The container / image name used throughout the deploy chain (`docker run`, stop/rm, `probe` / `verify`, and the health watcher's default target). |
| `DEPLOY_DATA_VOL` | `/home/<DEPLOY_USER>/vllm-dashboard/data:/app/data` | The `host:container` bind mount for the panel's persistent data. The host-side directory is created at deploy time and chowned to uid 1000 (the container's `appuser`) automatically when owned by a different uid. |
| `DEPLOY_BUILD_DIR` | `/home/<DEPLOY_USER>/vllm-dashboard-build` | The remote directory where the tar is extracted and `docker build` runs. Removed on every terminal path (success or failure). |
| `DEPLOY_TAR_REMOTE` | `/home/<DEPLOY_USER>/_server_deploy.tar` | The remote upload target for the source tarball (size + sha256 verified on both ends). Removed on every terminal path. |
| `DEPLOY_KEY_FILE` | `/home/<DEPLOY_USER>/.vdb_deploy_api_key` | Target-side path of the 0600 `--env-file` carrying `VLLM_DASHBOARD_API_KEY=<key>` (the key never appears on a command line or in `docker inspect`). Written by deploy / probe / verify, removed on every terminal path. |
| `DEPLOY_HEALTH_ATTEMPTS` | `6` | Number of `/health` polls the deploy health gate makes (with `DEPLOY_HEALTH_INTERVAL`; the rollback path is guarded by the same window). |
| `DEPLOY_HEALTH_INTERVAL` | `5` | Seconds between health-gate polls (default window: 6 × 5 s). |
| `DEPLOY_ALLOW_OPEN_AUTH` | unset | Keyless-deploy confirmation (audit D-34): only meaningful when `DEPLOY_API_KEY` is unset, and must be exactly `1` set on the machine running the deploy tool — any other value is rejected as `ENV_INVALID`. It is forwarded into the container via `-e`; without it the new image refuses to start keyless (backend auth gate). Ignored when a key is configured. |

If the free-space probe itself is unreadable (`df` fails or its output is not a number), the watermark check **warns and continues** — the guard must not itself become a single point of deploy failure. This is a different path from `DEPLOY_MIN_FREE_PCT=0` (which explicitly disables the check), but both let the deploy proceed; only a *measured* watermark below the threshold is fatal.

With an existing repository clone, install manually: run `bash native_install.sh` on Linux / macOS, or `powershell -ExecutionPolicy Bypass -File native_install.ps1` on Windows (a *local native* uvicorn install only — the production docker deploy is `tools/server_deploy.py`). After installation, edit `.env` (created from `.env.example` on first run) to configure your settings.

## Health Watcher Out-of-Band Notifications (webhook)

A successful deploy syncs the health watcher (`tools/health_watch.sh`) to the target as `~/bin/vdb-health-watch.sh` (per-minute crontab entry, installed separately) and prints a NOTE pointing at the webhook configuration below. The watcher restarts an unhealthy container and escalates after N consecutive failed checks (default 10 minutes). Its escalation / recovery signals live on the target host by default (marker file + log line) — optionally, the watcher can also POST to an outbound webhook:

- **Payload**: JSON `{"event","host","container","reason","streak","since","ts"}`, where `event` is `escalated` (down / unhealthy for at least the threshold in consecutive minutes) or `recovered` (the streak resets).
- **Configuration** (two channels, env wins): the `VDB_WATCH_WEBHOOK` environment variable, otherwise the first line of `~/.vdb-health-watch.webhook` on the target host. The file channel is a one-time operator action on the target (`echo '<URL>' > ~/.vdb-health-watch.webhook`) — the deploy chain deliberately does not configure it. Request timeout: `VDB_WATCH_WEBHOOK_TIMEOUT` seconds (default 5).
- **Best-effort**: a failed POST only logs a `WARNING` line and never affects the watcher's counters, escalation, or recovery; a failed notification is re-sent on every subsequent over-threshold tick until recovery. With no webhook configured, the watcher behaves exactly as before.
- **Limitation**: the watcher runs on the same host as the panel container. If the panel container is absent and no webhook is configured, there is no out-of-band channel at all — the signals stay on that host only. ("Notify via the panel" is not a channel: the panel API is unreachable exactly when it is needed.)

### The watcher itself: installation, per-tick logic, state files

- **What it covers**: `docker --restart` only handles *exited* containers — a hung-but-alive main process stays unhealthy without being restarted. The container's own HEALTHCHECK (30 s interval, 3 retries) marks it unhealthy first, so the watcher restarts a confirmed dead endpoint, not a transient blip.
- **Installation**: after a successful deploy, `tools/server_deploy.py` uploads `tools/health_watch.sh` to `~/bin/vdb-health-watch.sh` on the target (directory created automatically, `chmod 755`) and sha256-verifies the uploaded copy — the on-host copy can no longer drift from the repo copy. The **crontab entry is advisory only**: the deploy chain never modifies crontab; it checks whether a `vdb-health-watch.sh` entry exists and, if not, prints the recommended line (`* * * * * ~/bin/vdb-health-watch.sh >> ~/.vdb-health-watch.log 2>&1`) for the operator to install.
- **Per tick (cron, every minute)**: the script reads `docker inspect --format '{{.State.Health.Status}}'` and branches on three outcomes:
  - `healthy` — resets the consecutive-failure streak and clears the escalation marker.
  - `unhealthy` — increments the streak and attempts `docker restart` once.
  - absent (`docker inspect` fails — never started / removed / the `ROLLBACK_IMPOSSIBLE` terminal state) — also counts toward the streak (the marker file carries `reason=absent`); **no** restart is attempted, because a restart can only rescue an existing container.
  Only an explicitly `healthy` status resets the streak.
- **Escalation**: when the streak reaches `VDB_WATCH_THRESHOLD` (default `10` — ten minutes on a per-minute cron), the watcher writes the marker file `~/.vdb-health-watch.escalated` (fields `count` / `reason` / `since` / `at`) and logs an `ESCALATED` line; on recovery it clears the marker and resets the counter. The webhook (above) is the optional out-of-band channel for these two events.
- **State files** (on the target, under `~`): `~/.vdb-health-watch.state` (line 1 = consecutive count, line 2 = streak start), `~/.vdb-health-watch.escalated` (marker), `~/.vdb-health-watch.log` (cron redirect). The container name and the state / marker paths can be overridden with `VDB_WATCH_CONTAINER`, `VDB_WATCH_STATE`, `VDB_WATCH_ESCALATE`.

## Quick Start

```bash
bash start.sh   # Linux / macOS
```

```powershell
.\start.ps1     # Windows
```

Open http://localhost:5174 in your browser.

## Driver Baseline and Rollback

**The GPU driver baseline is managed out-of-band by the operator**: the panel does not automatically maintain or verify the target machine's driver baseline (2026-11-04 audit D-40 / OPS-14, operator ruling: keep the status quo and document it — baseline management is not automated in the MVP phase). The current baseline on 10.131.1.7 (self-compiled kernel modules + .run userspace + 7 nvidia apt packages held with `apt-mark hold` + modprobe dwords) is documented in the "方案作废与现行运维基线" section of [docs/gpu-driver-incident-2026-11-01.md](docs/gpu-driver-incident-2026-11-01.md); the authoritative record is `~/p2p-install/NOTES.txt` on that machine. **Do not** install or replace such an external baseline through the panel's driver tab or the driver APIs below: the driver pipeline's `apt-get remove --purge nvidia-*` is not protected by `apt-mark hold` and will destroy the external baseline, and the apt pipeline cannot restore out-of-band configuration such as self-compiled modules.

The UI rollback entry has been removed (commit `01db8d9`; the 2026-11-04 audit OPS-14 noted that "the backend `/deployment/rollback` endpoint is kept untouched"). Rollback currently exists only via the following API / manual-command paths:

- **Driver rollback**: `POST /api/v1/deployment/rollback`, body `{"target": "driver"}`. The backend reads `previous_pkg` from the snapshot (`data/deployment_state.json` → `snapshots.driver.previous_pkg`, refreshed automatically every time a driver task starts: the nvidia-driver packages currently installed per `dpkg` on the target; when none are found, the previous record is kept) and re-runs the full driver pipeline — stop vLLM → purge `nvidia-*` → install the original packages → wait for reboot — after the reboot the new driver version is verified automatically. Preconditions: an SSH target configured in Server Config, a non-empty `previous_pkg`, and the package still present in the target's `ubuntu-drivers` available list — if any is missing, the API returns 400 (with a readable reason).
- **vLLM rollback**: same endpoint, body `{"target": "vllm"}`, reverting to the snapshot's `previous_version`.
- With `VLLM_DASHBOARD_API_KEY` set, requests must carry the `X-API-Key` header (see "Environment").
- **Manual rollback** (log into the target machine when the API is unavailable): `sudo apt-get update -y && sudo apt-get install -y <previous_pkg>`, where `<previous_pkg>` is the package name recorded in the snapshot (of the form `nvidia-driver-615-server-open`). On a driver-install failure the pipeline first tries to reinstall that package automatically (self-heal); if the self-heal also fails, the task log prints this copyable recovery command.

Risk note: after changing the target machine's driver via the panel (or manually), **the operator must record the original baseline themselves** (package name / version, plus out-of-band configuration such as self-compiled modules and modprobe parameters); the `previous_pkg` snapshot only reflects the `dpkg`-visible nvidia-driver packages and is not a complete baseline record.
