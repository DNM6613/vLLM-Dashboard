# vLLM-Dashboard

[English](README.md)

vLLM 推理服务器管理面板：通过浏览器远程实时掌握模型与服务器硬件状态。可便捷配置环境变量和模型启动参数，整合基于SSH的控制台便于服务器配置管理。

## 功能

- **模型管理**：查看已加载模型，一键启动 / 停止推理服务，配置启动参数
- **实时监控**：模型运行中 / 排队请求数，GPU、CPU、内存等硬件指标实时刷新
- **模型下载**：从 Hugging Face 拉取模型，进度可视
- **性能测试**：内置基准测试入口
- **Web 终端**：内置 SSH 控制台，无需额外客户端
- **电源管理**：通过 BMC / IPMI 远程开关机与查看电源状态；无 BMC / IPMI 时仅支持经 SSH 远程关机
- **服务器配置**：统一管理目标服务器的 SSH、推理服务 API、BMC 凭据
- **访问保护**：API Key 门禁；界面支持中英文与明暗主题

## 适用范围

- 自托管的单台 LLM 推理服务器，如实验室 / 机房 AI 服务器的调试与运维

## 适配环境

- **部署环境**：Linux / Windows 系统，Docker 或 Python 3.10+ 环境
- **管理目标**：Linux 服务器，启用 SSH 服务，运行 vLLM 推理引擎，NVIDIA GPU + CUDA 环境（因没有测试开发平台，暂不支持其他品牌）
- **浏览器**：Chrome / Edge / Firefox 等现代浏览器
- **API 密钥（可选）**：在 `.env` 中设置 `VLLM_DASHBOARD_API_KEY`（或别名 `API_KEY`）后，所有 API 需携带 `X-API-Key` 头访问，前端首次访问会弹窗索取密钥；留空（默认）则开放访问。`tools/server_deploy.py` 的健康检查通过 `DEPLOY_API_KEY` 传入同一密钥。

## 安全说明

- 面板（及其管理的 vLLM API）默认走纯 `http://`。设置 API 密钥后，密钥会**不加加密**地通过 `X-API-Key` 头传输，并保存在浏览器 `localStorage`（同源任何脚本或恶意浏览器扩展均可读取）。
- 在受信任的实验室 / 机房内网内可接受；**若需在内网之外暴露，请前置 TLS 终结的反向代理（如 Nginx / Caddy）**——应用本身不提供 TLS。
- 模型启动配置（可能包含 vLLM API 密钥）以明文存于 `data/model_launch_configs/`（目录权限 700）。

## 安装

一键安装（自动拉取源码、安装依赖并构建前端）：

Linux / macOS:

```bash
curl -fsSL https://cdn.jsdelivr.net/gh/DNM6613/vLLM-Dashboard@master/install.sh | bash
```

Windows:

```powershell
curl -fsSL https://cdn.jsdelivr.net/gh/DNM6613/vLLM-Dashboard@master/install.ps1 -o $env:TEMP\vd-install.ps1; powershell -ExecutionPolicy Bypass -File $env:TEMP\vd-install.ps1
```

无法访问 GitHub 的机器（如内网），先设置 `VLLM_DASHBOARD_REPO` 指向可访问的源码镜像，再从镜像获取安装脚本运行。

Docker 远程部署：`tools/server_deploy.py` 在本地打包、上传，在目标机构建 Docker 镜像并替换容器。设置三个必填变量后运行：

```bash
export DEPLOY_TARGET=<服务器IP>
export DEPLOY_USER=<SSH用户名>
export SERVER_PASS=<SSH密码>
python tools/server_deploy.py deploy
```

目标服务器需 Docker 与 SSH；本机需 Python 3.10+ 及 `paramiko`。`verify` 复检已运行的部署，`probe` 查看当前状态。

部署可选环境变量——所有取值在脚本启动时严格校验，任一非法值会在上传任何内容之前以 `ENV_INVALID` 中止本次运行：

| 变量 | 默认 | 含义 |
|------|------|------|
| `DEPLOY_KEEP_IMAGES` | `5` | 部署**成功**后仅保留目标机最新 N 个镜像 tag，其余剪除（尽力而为——剪除失败不影响部署）。`0` 禁用剪除。 |
| `DEPLOY_MIN_FREE_PCT` | `15` | 目标机磁盘可用空间低于该百分比时拒绝启动部署（在打包 / 上传 / 构建前检查；取值须 ≤ 95）。`0` 禁用检查。 |
| `DEPLOY_DISK_PROBE_PATH` | `/` | 可用空间检查探测的路径（`df -P`）。当 `DEPLOY_BUILD_DIR` 位于独立挂载点时，指向构建实际落盘的文件系统。 |
| `DEPLOY_CONTAINER` | `vllm-dashboard` | 部署链全程使用的容器 / 镜像名（`docker run`、stop/rm、`probe` / `verify` 及健康 watcher 的默认目标）。 |
| `DEPLOY_DATA_VOL` | `/home/<DEPLOY_USER>/vllm-dashboard/data:/app/data` | 面板持久数据的 `宿主:容器` 挂载。宿主侧目录部署时自动创建，属主非 uid 1000（容器内 `appuser`）时自动 chown。 |
| `DEPLOY_BUILD_DIR` | `/home/<DEPLOY_USER>/vllm-dashboard-build` | tar 解压与 `docker build` 的远端目录；每条终态路径（成功或失败）后删除。 |
| `DEPLOY_TAR_REMOTE` | `/home/<DEPLOY_USER>/_server_deploy.tar` | 源码 tar 的远端上传目标（大小 + sha256 双端校验）；每条终态路径后删除。 |
| `DEPLOY_KEY_FILE` | `/home/<DEPLOY_USER>/.vdb_deploy_api_key` | 目标机上承载 `VLLM_DASHBOARD_API_KEY=<key>` 的 0600 `--env-file` 路径（密钥绝不出现在命令行或 `docker inspect` 中）；由 deploy / probe / verify 落盘，每条终态路径后删除。 |
| `DEPLOY_HEALTH_ATTEMPTS` | `6` | 部署健康门轮询 `/health` 的次数（与 `DEPLOY_HEALTH_INTERVAL` 共同构成等待窗口；回滚同样受该窗口守护）。 |
| `DEPLOY_HEALTH_INTERVAL` | `5` | 健康门两次轮询之间的间隔秒数（默认窗口 6 × 5 秒）。 |
| `DEPLOY_ALLOW_OPEN_AUTH` | 未设置 | 无密钥部署确认（审计 D-34）：仅在未设置 `DEPLOY_API_KEY` 时有意义，且必须在运行部署工具的本机上显式设为 `1`——其它取值按 `ENV_INVALID` 拒绝。它经 `-e` 传入容器；缺少它时新镜像拒绝以无密钥方式启动（后端 auth 门禁）。配置了密钥时该变量被忽略。 |

若可用空间探测本身不可读（`df` 失败或输出非数字），水位检查**告警并继续**——护栏自身不会成为部署失败的单点。这与 `DEPLOY_MIN_FREE_PCT=0`（显式禁用检查）是两条不同路径，但结果同样是放行部署；只有**实测**水位低于阈值才是致命的。

已有仓库副本时可手动安装：Linux / macOS 运行 `bash native_install.sh`，Windows 运行 `powershell -ExecutionPolicy Bypass -File native_install.ps1`（仅本地原生 uvicorn 安装——生产 docker 部署用 `tools/server_deploy.py`）。安装后编辑 `.env`（首次自动从 `.env.example` 复制）配置参数。

## 健康 watcher 带外通知（webhook）

部署成功后，`tools/server_deploy.py` 会把健康 watcher（`tools/health_watch.sh`）同步到目标机 `~/bin/vdb-health-watch.sh`（每分钟 crontab 条目，单独安装），并打印一条指向下文 webhook 配置的 NOTE。watcher 会重启不健康容器，并在连续检查失败达到阈值（默认 10 分钟）后升级告警。升级 / 恢复信号默认只落在目标机本地（标记文件 + 日志行）——可选地，watcher 还会向带外 webhook 发送 POST 通知：

- **报文**：JSON `{"event","host","container","reason","streak","since","ts"}`，其中 `event` 为 `escalated`（连续宕机 / 不健康达到阈值分钟数）或 `recovered`（连续计数归零恢复）。
- **配置**（双通道，环境变量优先）：环境变量 `VDB_WATCH_WEBHOOK`；否则读取目标机 `~/.vdb-health-watch.webhook` 文件首行。文件通道由运维在目标机一次性配置（`echo '<URL>' > ~/.vdb-health-watch.webhook`）——部署链不会自动配置它。请求超时：`VDB_WATCH_WEBHOOK_TIMEOUT` 秒（默认 5）。
- **尽力而为（best-effort）**：POST 失败仅记一条 `WARNING` 日志，绝不影响 watcher 的计数、升级与恢复主逻辑；通知失败后每个超阈 tick 会重发，直到恢复。未配置 webhook 时，watcher 行为与之前完全一致。
- **局限**：watcher 与面板容器同机。若面板容器 absent 且未配置 webhook，则没有任何带外通道——信号只留在该主机上（「经面板通知」不是通道：面板 API 恰在最需要时不可达）。

### watcher 本体：安装、每 tick 行为与状态文件

- **覆盖场景**：`docker --restart` 只处理**已退出**的容器——主进程挂而不死时容器保持不健康却不会被重启。容器自带的 HEALTHCHECK（30 秒间隔、3 次重试）会先将其标记为 unhealthy，因此 watcher 重启的是已确认死亡的端点，而非瞬时抖动。
- **安装**：部署成功后，`tools/server_deploy.py` 将 `tools/health_watch.sh` 上传到目标机 `~/bin/vdb-health-watch.sh`（目录自动创建、`chmod 755`），并对上传后的副本做 sha256 校验——机上副本与仓库副本不会再漂移。**crontab 条目仅为建议性（ADVISORY）**：部署链绝不修改 crontab，只检查是否存在 `vdb-health-watch.sh` 条目；缺失时打印建议行（`* * * * * ~/bin/vdb-health-watch.sh >> ~/.vdb-health-watch.log 2>&1`），由操作者自行安装。
- **每 tick（cron 每分钟）**：脚本读取 `docker inspect --format '{{.State.Health.Status}}'`，按三种结果分支：
  - `healthy`——连续失败计数归零，并清除升级标记。
  - `unhealthy`——计数 +1，并尝试一次 `docker restart`。
  - absent（`docker inspect` 失败——从未启动 / 已被移除 / `ROLLBACK_IMPOSSIBLE` 终态）——同样计入连续计数（标记文件中带 `reason=absent`），**不**尝试重启：restart 只能救活已存在的容器。
  只有显式 `healthy` 状态才会重置计数。
- **升级**：连续计数达到 `VDB_WATCH_THRESHOLD`（默认 `10`——每分钟 cron 下即 10 分钟）时，watcher 写标记文件 `~/.vdb-health-watch.escalated`（字段 `count` / `reason` / `since` / `at`）并记一条 `ESCALATED` 日志；恢复时清除标记、计数归零。上文 webhook 即这两个事件的可选带外通道。
- **状态文件**（目标机 `~` 下）：`~/.vdb-health-watch.state`（第 1 行 = 连续计数，第 2 行 = 计数起点）、`~/.vdb-health-watch.escalated`（标记）、`~/.vdb-health-watch.log`（cron 重定向）。容器名与状态 / 标记路径可分别用 `VDB_WATCH_CONTAINER`、`VDB_WATCH_STATE`、`VDB_WATCH_ESCALATE` 覆盖。

## 快速开始

```bash
bash start.sh   # Linux / macOS
```

```powershell
.\start.ps1     # Windows
```

浏览器打开 http://localhost:5174。

## 驱动基线与回滚

**驱动基线由操作者外部（out-of-band）管理**：面板不自动维护、不校验目标机的驱动基线（2026-11-04 审计 D-40 / OPS-14，用户裁决：维持现状 + 文档化，MVP 阶段不自动化基线管理）。10.131.1.7 的现行基线（自编译内核模块 + .run 用户态 + 7 个 nvidia apt 包 `apt-mark hold` + modprobe dwords）见 [docs/gpu-driver-incident-2026-11-01.md](docs/gpu-driver-incident-2026-11-01.md)「方案作废与现行运维基线」一节，权威说明以该机的 `~/p2p-install/NOTES.txt` 为准。对这类外部基线**不要**经面板驱动页签或下列驱动 API 做安装 / 更换：驱动管线的 `apt-get remove --purge nvidia-*` 不受 `apt-mark hold` 保护，会破坏外部基线；且 apt 管线无法恢复自编译模块等带外配置。

UI 回滚入口已移除（commit 01db8d9；2026-11-04 审计 OPS-14 记录「后端 /deployment/rollback 端点保留未动」），当前回滚仅以下 API / 手工命令路径：

- **驱动回滚**：`POST /api/v1/deployment/rollback`，body `{"target": "driver"}`。后端读取快照中的 `previous_pkg`（`data/deployment_state.json` → `snapshots.driver.previous_pkg`，每次驱动任务启动时自动刷新：取目标机 `dpkg` 在装的 nvidia-driver 包，取不到则沿用上次记录），重新执行完整驱动管线：停 vLLM → purge `nvidia-*` → 安装原包 → 等待重启，重启后自动核验新驱动版本。前置条件：Server Config 已配置 SSH 目标、`previous_pkg` 非空、且该包仍在目标机 `ubuntu-drivers` 可用列表中——任一不满足 API 返回 400（含可读原因）。
- **vLLM 回滚**：同一端点，body `{"target": "vllm"}`，回退到快照记录的 `previous_version`。
- 设置了 `VLLM_DASHBOARD_API_KEY` 时，请求需携带 `X-API-Key` 头（见「适配环境」）。
- **手工回滚**（API 不可用时登录目标机执行）：`sudo apt-get update -y && sudo apt-get install -y <previous_pkg>`，`<previous_pkg>` 即快照记录的包名（形如 `nvidia-driver-615-server-open`）。驱动安装失败时管线已先尝试自动重装该包（自愈）；自愈亦失败会在任务日志中打印上面这条可复制的恢复命令。

风险提示：经面板（或手工）变更目标机驱动后，**操作者须自行记录原基线**（包名 / 版本，以及自编译模块、modprobe 参数等带外配置）；`previous_pkg` 快照只反映 `dpkg` 可见的 nvidia-driver 包，不构成完整基线记录。
