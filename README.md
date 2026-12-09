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

With an existing repository clone, install manually: run `bash native_install.sh` on Linux / macOS, or `powershell -ExecutionPolicy Bypass -File native_install.ps1` on Windows (a *local native* uvicorn install only — the production docker deploy is `tools/server_deploy.py`). After installation, edit `.env` (created from `.env.example` on first run) to configure your settings.

## Health Watcher Out-of-Band Notifications (webhook)

A successful deploy syncs the health watcher (`tools/health_watch.sh`) to the target as `~/bin/vdb-health-watch.sh` (per-minute crontab entry, installed separately) and prints a NOTE pointing at the webhook configuration below. The watcher restarts an unhealthy container and escalates after N consecutive failed checks (default 10 minutes). Its escalation / recovery signals live on the target host by default (marker file + log line) — optionally, the watcher can also POST to an outbound webhook:

- **Payload**: JSON `{"event","host","container","reason","streak","since","ts"}`, where `event` is `escalated` (down / unhealthy for at least the threshold in consecutive minutes) or `recovered` (the streak resets).
- **Configuration** (two channels, env wins): the `VDB_WATCH_WEBHOOK` environment variable, otherwise the first line of `~/.vdb-health-watch.webhook` on the target host. The file channel is a one-time operator action on the target (`echo '<URL>' > ~/.vdb-health-watch.webhook`) — the deploy chain deliberately does not configure it. Request timeout: `VDB_WATCH_WEBHOOK_TIMEOUT` seconds (default 5).
- **Best-effort**: a failed POST only logs a `WARNING` line and never affects the watcher's counters, escalation, or recovery; a failed notification is re-sent on every subsequent over-threshold tick until recovery. With no webhook configured, the watcher behaves exactly as before.
- **Limitation**: the watcher runs on the same host as the panel container. If the panel container is absent and no webhook is configured, there is no out-of-band channel at all — the signals stay on that host only. ("Notify via the panel" is not a channel: the panel API is unreachable exactly when it is needed.)

## Quick Start

```bash
bash start.sh   # Linux / macOS
```

```powershell
.\start.ps1     # Windows
```

Open http://localhost:5174 in your browser.

Driver baseline and rollback on managed servers (operational procedure, Chinese): [README-CN.md — 驱动基线与回滚](README-CN.md#驱动基线与回滚).
