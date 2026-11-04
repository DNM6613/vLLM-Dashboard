# 前端对抗审核 Findings — vLLM-Dashboard（2026-11-04）

- **基线 commit**：`fff7c4c`（`git log -1` 实测：`fff7c4cd60338a853dde3d1ae489e74ffda8fb06`，任务进度卡标题统一；工作树除未跟踪文件外干净）
- **审核对象**：`frontend/src` 全量（69 个源文件：17 hooks / 30 components / 5 stores / 7 api / i18n / utils / styles / pages）
- **审核方式**：纯静态红队走查（不启动 dev server、不访问网络、零源码改动）。每条 finding 均带 `file:line` 实证。
- **范围对照**：9 项审计域全覆盖——API 契约一致性 / API key 链路 / XSS / 状态轮询竞态 / 错误处理 / i18n 回退 / 图标合规 / zustand store 一致性 / 旧审计声称复核。

---

## 摘要

**严重度分布：P0 = 0 · P1 = 0 · P2 = 8 · 建议项（advisory）= 6**

**一句话结论**：前端代码工程质量高——API 契约与后端全部一致（38 个端点逐一对照零错配）、XSS 攻击面为零、图标 100% 来自 lucide-react（emoji 正则扫描仅 4 处终端文本 `✗` 标记，属已裁决放行项）、历史审计的 30+ 项前端修复经逐条对码复核 **绝大多数在位**；本轮新增发现集中在**破坏性/持久性操作失败时的静默吞错**（电源操作、启动配置保存、模型切换确认流）与一处轮询重入缺口，均为 P2 级体验/健壮性缺陷，无安全可利用项、无数据损坏项。

---

## Findings

### F-FE-01 [P2] 关机/电源操作失败被静默吞掉——未处理 Promise rejection，对话框已关、零反馈

- **类别**：错误处理（happy-path 偏差 / 破坏性操作无失败分支）
- **位置**：`frontend/src/hooks/useServerConfig.ts:202-216`（`confirmPowerAction`）、`frontend/src/components/ui/PowerActionDialog.tsx:91`（`onClick={() => onConfirm(action)}` 无 await/catch）
- **失败路径**：用户在 PowerActionDialog 确认 off/soft/reset/cycle → `confirmPowerAction` 先 `setShutdownRequested(false)`（对话框立即关闭）→ `await powerOffServer(action)` 在 try/finally 中**无 catch**（useServerConfig.ts:207-215）。BMC 不可达 / IPMI 失败 / 400 时：① 错误沿 `onConfirm(action)` 裸调用链冒泡为 **unhandled promise rejection**（仅 console 可见）；② `finally` 正常执行（状态同步照跑）；③ 对话框已关，按钮恢复原样，**用户零感知**——无法区分「关机指令已送达」还是「完全没发出去」。
- **影响**：用户以为机器已断电，实际可能仍在运行（或已软关机但误以为硬断电）；对 24/7 面板这是高混淆场景。注意：2026-10-21 用户裁决「关机失败静默不弹 toast」覆盖了 *toast 缺失*，但**未覆盖** unhandled rejection 本身，也未覆盖「操作是否送达」的可判定性。
- **修复建议**：`confirmPowerAction` 加 `catch`，失败时 `setShuttingDown` 复位后经现有 `configMessage` 类内联通道（或重新打开 PowerActionDialog 并显示错误行）给出「电源操作失败：{err}」；至少把 rejection 吃掉避免控制台噪音。
- **关联旧审计**：2026-10-22「已知项：关机失败静默（用户裁决）」——本条是对该裁决边界的细化，非推翻裁决。

### F-FE-02 [P2] 开机失败静默清除等待态——BMC 开机指令失败零解释

- **类别**：错误处理
- **位置**：`frontend/src/pages/HomePage.tsx:151-164`（`handlePowerOnClick` 的 `catch { clearPowerOnWait(); setPowerOnWaiting(false); }`）
- **失败路径**：点击 Power ON → `handlePowerOnServer()`（useServerConfig.ts:222-232，同样 try/finally 无 catch）→ BMC 不可达 / RMCP 超时 / 400 时，`catch` 静默清除 99s 等待态，按钮恢复「Power ON」，**无任何错误说明**。
- **影响**：与 F-FE-01 对称但无历史裁决保护（2026-10-21 裁决只覆盖关机）。用户点了开机、转了圈、什么都没发生——对「机器断电后远程开机」这个核心场景，失败静默 = 用户以为系统坏了或需要刷新页面。
- **修复建议**：catch 中记录错误并经头部区域内联提示（如 BMC 灯位文字临时变红 + 错误码文案），复用 `lightText` 的既有文案体系。
- **关联旧审计**：无（新发现）。

### F-FE-03 [P2] 启动配置保存失败完全静默——用户以为已保存，后续启动仍用旧命令

- **类别**：错误处理（沉默失败，最易造成误操作的一类）
- **位置**：`frontend/src/hooks/useModelManager.ts:150-157`（`handleSaveLaunchConfig` 的 `catch {}`）
- **失败路径**：LaunchConfigModal 改 start_command/env_vars → 点 Save → `saveLaunchConfig` 失败（网络抖动 / 400 / 500）→ 空 catch：`savingLaunchConfig` 复位，**弹窗留在原地、无错误区**（LaunchConfigModal.tsx 无 message prop，已核）、无内联提示。toast 体系已于 2026-10-23 删除（全库 grep `showToast|subscribeToasts|Toaster` 零匹配），此路径**没有任何替代反馈面**。
- **影响**：用户确信启动命令已持久化，关弹窗；下次启动走**旧命令**（如旧模型路径/旧参数）→ 启动失败或错模型，用户归因方向跑偏。与 2026-10-22 FE-4 描述的同一失败路径，当时靠 toast 层级修复，现 toast 体系移除后回归为完全静默。
- **修复建议**：`handleSaveLaunchConfig` 把 `errMsgLocalized(e)` 传入 LaunchConfigModal（加一个 `error?: string` prop 渲染在 footer 上方，复用 ServerConfigModal 的 message 行样式）。
- **关联旧审计**：2026-10-22 FE-4（toast 被 Modal 遮挡，启动配置保存失败零可见反馈）——该路径的反馈面在 toast 体系移除后缺失。

### F-FE-04 [P2] 打开启动配置失败零反馈（10-22 FE-5 仍未修复）

- **类别**：错误处理
- **位置**：`frontend/src/hooks/useModelManager.ts:137-148`（`handleOpenLaunchConfig` 的 `catch {}`，:146-147）
- **失败路径**：ModelList 点 Launch Config 按钮 → `getLaunchConfig(modelId)` 失败 → 空 catch，弹窗不出现、按钮无状态变化。
- **影响**：按钮点击无响应，用户以为 UI 卡死，反复点击。P2 低（触发需 config API 故障），但属用户主动操作零反馈。
- **修复建议**：catch 中经 ModelList 的 `error` banner（已有现成通道，ModelList.tsx:108-114）或 scanMessage 机制给出「Failed to load launch config」。
- **关联旧审计**：2026-10-22 FE-5 ——**未修复**（对码在位核实）。

### F-FE-05 [P2] 模型切换确认流：先停失败时启动被静默跳过，对话框已关无说明（10-22 FE-6 仍未修复）

- **类别**：状态机 / 错误处理
- **位置**：`frontend/src/hooks/useModelManager.ts:274-282`（`confirmStart`）
- **失败路径**：运行中模型 A + 用户启动模型 B → confirmStart 先 `setStartRequest(null)`（确认框立即关闭）→ `doStopModel(A)` 失败（`stopped === false`，stopModel 超时/500）→ `if (stopped)` 分支跳过 `doStartModel(B)`，**无任何「启动未执行」说明**。用户看到的是：确认框消失、A 还在跑、B 没动。
- **影响**：用户以为 B 已在启动（实际 A 仍占用 GPU），等待无果后可能重复操作或误判 B 启动失败。
- **修复建议**：`stopped === false` 时经 ModelList error banner 输出「Stop failed — {B} was not started」；或确认框保留至 stop 确认。
- **关联旧审计**：2026-10-22 FE-6 ——**未修复**（对码在位核实）。

### F-FE-06 [P2] 部署面板 Re-check 不受 pollInFlight 守卫——慢探测期间手动刷新与 5s 轮询叠加 10 路并发 SSH 探测

- **类别**：轮询竞态 / 负载放大
- **位置**：`frontend/src/hooks/useDeployment.ts:43-76`（`loadAll`）vs `:118-142`（`pollInFlight` 只守 5s tick）
- **失败路径**：AI 服务器 sshd 慢（正是守卫存在的场景：单路探测可挂几十秒）→ 5s tick 在飞（`pollInFlight=true`，5 路探测未回）→ 用户点 Re-check → `loadAll()` 直接再起 5 路（loadAll 不查 `pollInFlight`）→ **10 路并发 SSH 探测**挤同一连接池，恰在服务器最慢时放大负载，互相拖慢、延长整体恢复时间。
- **影响**：无数据损坏（各 set 独立，响应乱序只影响单字段瞬时值）；影响是慢机场景的负载放大与恢复延迟——与 5s 守卫要防的问题同构。
- **修复建议**：`loadAll` 入口同样 `if (pollInFlight.current) return; pollInFlight.current = true;` + finally 复位（或 Re-check 期间暂停 tick）。
- **关联旧审计**：无（新发现；与 2026-10-20 BCK-8「N tab = N× 负载」同类的前端侧）。

### F-FE-07 [P2·低] 模型状态卡首次拉取失败后永久停在「Loading…」，无错误态

- **类别**：状态卡死（低可达性）
- **位置**：`frontend/src/components/model/ModelStatusCard.tsx:72`（`loading = model === null`）+ `frontend/src/stores/modelStatus.ts:23-37`（fetch 失败仅 console.error，不置任何错误态）
- **失败路径**：`fetchModelStatus` 首次（或长期）失败（dashboard API 持续 401 未设 key / 网络断）→ `model` 恒 null → 卡片永远渲染「Loading…」，与「正在加载」不可区分，无重试入口。
- **影响**：低可达——401 场景被 ApiKeyGate 全屏遮罩盖住（遮蔽期间不可见）；整站 API 挂时页面本就整体不可用。仅在「dashboard 可达但 runtime-status 单独失败」的窄场景下误导。定 P2 低。
- **修复建议**：store 增加 `error` 字段，ModelStatusCard 在 `model === null && error` 时渲染错误态（复用 N/A 灰色样式 + 短错误文本）。
- **关联旧审计**：2026-10-22 排除项「runtime-status 离线返回 200 disconnected 不卡死」——本条是该排除项的补集（dashboard 侧失败路径未覆盖）。

### F-FE-08 [P2·低] 401 风暴：key 错误时全部轮询器持续打 401，authRequired 未接入任何 hook

- **类别**：错误处理 / 负载
- **位置**：`frontend/src/stores/auth.ts:7-12`（`authRequired`/`requestAuth` 定义处）；消费者缺失：`grep -rn "authRequired|requestAuth" hooks/` 零命中（仅 stores/auth.ts 自身）
- **失败路径**：localStorage 里存了死 key / 用户输错 key → 401 拦截器（client.ts:29-30）清 key + requestAuth（5s 冷却）→ ApiKeyGate 弹起；但 **1s SSH 探测 + 2s API/BMC 探测 + 5s runtime-status + 5s 部署面板 + 15s 模型列表**等所有轮询器照常发请求，每个都 401。
- **影响**：key 错误窗口内约 10 req/s 的 401 打向 dashboard（含 45s/75s 的 SSH 探测路径，每次 401 前并不真正连 AI 服务器——auth 中间件在探测前拦截，故 AI 服务器侧无放大；但 dashboard 自身日志/中间件白跑）。属既有 advisory，未修。
- **修复建议**：轮询 tick 入口查 `useAuthStore.getState().authRequired`，为 true 时跳过本次 tick（gate 关闭后自动恢复）。
- **关联旧审计**：2026-10-16 advisory #3（401 风暴）——**未修复**。

---

## 建议项（advisory，不阻断）

| # | 位置 | 说明 |
|---|---|---|
| A-1 | `components/modals/DeployEnvModal.tsx:142-152` | 内联 `CpuIcon` SVG 注释称「避免 lucide 导入名冲突」，但 lucide `Cpu` 无冲突（`HardwareCards.tsx:2` 正常导入 `Cpu` 使用）。建议删除内联 SVG、统一 import，保持「图标 100% lucide-react」的单一来源。图标合规本身不违规（描边风格一致、非 emoji）。 |
| A-2 | `hooks/useConsoleWebSocket.ts:154-159` | `sendConsoleInput` 导出但全库无调用方——与 2026-10-20「控制台只读化」用户裁决一致（`disableStdin: true`），属**设计内死代码**。建议删除或在注释中显式标注「read-only ruling, never called」，避免后人误当可用 API。 |
| A-3 | `components/hardware/HardwareCards.tsx:39` | `live = sshConnected && safeGpus.length > 0`：hardware WS 断连但 SSH 正常时，GPU 卡显示最后数据且无任何 stale/最后更新时间标记（10-20 P3-7 / 10-22 FE-7，仍未修，P3 级）。 |
| A-4 | `components/model/ModelList.tsx:116` | `t('Sync failed: {error}')` 横幅实际渲染的是 `useModelStore.error`（`fetchModels` 列表拉取失败），不一定是 sync 失败——文案误导。建议按错误来源拆分文案或改「Model list refresh failed」。 |
| A-5 | `components/console/ConnectionsPanel.tsx:38` | 备注保存失败空 catch（注释自述 silent）：旧文本保留，用户再次聚焦可见未变，部分自明；可考虑失焦时短暂闪烁/提示。 |
| A-6 | `api/deployment.ts:31` | `DriverList.active_task` 字段声明但 DriverTab 未消费（任务统一经 `getDeployState().active_task` 渲染，见 :183-185 注释）——死契约字段，建议后端/前端任一侧清理。 |

**图标合规结论（P0 规则）**：全库 46 个不同图标 100% 来自 `lucide-react`（19 个文件），无第二图标库；唯一内联 SVG 见 A-1（风格一致，非 emoji）。无 emoji 功能图标。无 AI 模板味文案（无 Lorem ipsum / Welcome to 占位）。

**XSS 结论**：`grep -rn 'dangerouslySetInnerHTML|\.innerHTML|document\.write|eval(|new Function'` 全 `frontend/src` **零匹配**。所有后端字符串（模型名、GPU 名、请求面板 body、备注、错误信息）均经 React 文本节点默认转义；xterm 输出走 `term.write()` 纯文本 cell 渲染；WebLinksAddon 限 `^https?://` + `window.open(..., 'noopener,noreferrer')`（ConsolePanel.tsx:68-73）。XSS 攻击面为零，与 2026-10-16/10-22/10-23 三次历史结论一致。

**API key 链路结论**：`localStorage['vllm_api_key']` → axios 拦截器 `X-API-Key` 头（client.ts:29-30 401 时 `setStoredApiKey('')` + `requestAuth()`）；WS 走一次性 ticket（`GET /auth/ws-ticket` → `fetchWsTicket`/`getWsUrl`，client.ts:39-52），key 不进 WS URL（10-16 B2 已修）。ApiKeyGate 在 `authRequired` 跳变时 re-seed（ApiKeyGate.tsx:21-27，FE-9 已修）。key 经 http 明文传输为 10-23 C-7 已裁决接受项（可信 LAN 威胁模型），不重复上报。

---

## API 契约对照表（前端期望 vs 后端实际）

> 前端 `frontend/src/api/*` 每个函数逐一对照 `backend/api/*.py` + `backend/schemas/*` + `backend/middleware.py` 错误封装。共 38 条，**全部判定「一致」**。错误封装统一为 `{error: {code, message, details, request_id}}`（middleware.py 序列化全部 HTTPException；422 带 `details.errors`），前端 `apiErrorMessage`（api/deployment.ts:208-231）与 `errMsg`（stores/model.ts:6-26）均以 `error.message` 为主、`detail`（字符串/数组）为旧形兜底，与封装匹配。

| # | 接口 | 前端期望（类型/字段） | 后端实际 | 判定 |
|---|---|---|---|---|
| 1 | `GET /api/v1/models` | `ModelInfo[]`（id/name/path/status/locked/benchmark） | 同形；另带 `download_progress`、`loading_since` 两个前端未声明字段 | 一致（额外字段无害，前端 TS 类型未声明不报错） |
| 2 | `POST /api/v1/models/scan` | `{count, error?, removed_stale?}` | 同形（scanModels 容错包装 stores/model.ts:85-94） | 一致 |
| 3 | `POST /api/v1/models/sync` | `{synced, synced_count, error?}` | 同形；失败时 `{synced:false}`（stores/model.ts:61-69 容错） | 一致 |
| 4 | `POST /api/v1/models/{id}/start` | `{command}`（经 console PTY 投递的启动命令） | 同形（useModelManager.ts:187-189 消费 `command`） | 一致 |
| 5 | `POST /api/v1/models/{id}/stop` | `{stopped}` | 同形（useModelManager.ts:239-242 判 `stopped === false`） | 一致 |
| 6 | `POST /api/v1/models/{id}/lock` | `{locked}` → 200/409 | 同形（单锁互斥，409 语义） | 一致 |
| 7 | `DELETE /api/v1/models/{id}` | 200 + 本地剔除 | 同形 | 一致 |
| 8 | `GET/PUT /api/v1/models/{id}/launch-config` | `{config:{start_command, env_vars}}` | 同形；PUT 校验字段上限（SEC-2 已修：body 出日志排除表） | 一致 |
| 9 | `POST /api/v1/models/{id}/benchmark` | `BenchmarkResult`（tokens_per_second/prompt_tokens/completion_tokens/elapsed_seconds） | 同形（useBenchmark.ts:41-42 追加本地 timestamp） | 一致 |
| 10 | `POST /api/v1/models/download` | 200 启动下载 | 同形（原子认领 + fail-closed，BCK-4 已修） | 一致 |
| 11 | `GET /api/v1/models/download/status` | `{status: downloading/stalled/complete/failed/stopped, progress, size_bytes, total_size_bytes, message}` | 同形（model_download_status.py 五态全覆盖） | 一致 |
| 12 | `POST /api/v1/models/download/stop` | 200 | 同形 | 一致 |
| 13 | `GET /api/v1/models/cli-status` | `CliStatus{hf_installed}` | 同形（DownloadModal.tsx:53 消费） | 一致 |
| 14 | `POST /api/v1/models/cli/install` | `{message?}`（安装日志） | 同形 | 一致 |
| 15 | `POST /api/v1/models/chat` | SSE 流（delta/reasoning/usage/error/done）；`CHAT_MAX_TOKENS=131072` | 同形；后端 max_tokens 上限同为 131072（`api/chat.ts` 与 `backend` 双侧对齐） | 一致 |
| 16 | `GET /api/v1/models/runtime-status` | `ModelRuntimeStatus`（running_requests/queue/api_port/api_key/…） | 同形全字段；AI 服务器离线时 200 `{status:"disconnected"}`（已裁决不卡死） | 一致 |
| 17 | `GET /api/v1/deployment/preflight` | `Preflight` | 同形 | 一致 |
| 18 | `GET /api/v1/deployment/drivers` | `DriverList{drivers?, active_task}` | 同形（`active_task` 前端声明未消费，见 A-6） | 一致（含一处死字段） |
| 19 | `POST /api/v1/deployment/drivers/apply` | `{task_id}` | 同形 | 一致 |
| 20 | `GET /api/v1/deployment/cuda` | `CudaInfo{active_task, current_toolkit, …}` | 同形（CudaTab.tsx:50 消费 `active_task`） | 一致 |
| 21 | `POST /api/v1/deployment/cuda/apply` | `{task_id}` | 同形 | 一致 |
| 22 | `GET /api/v1/deployment/vllm` | `VllmInfo{active_task, installed, …}` | 同形（VllmTab.tsx:47 消费 `active_task`） | 一致 |
| 23 | `POST /api/v1/deployment/vllm/apply` | `{task_id}` | 同形 | 一致 |
| 24 | `GET/PUT /api/v1/deployment/state` | `DeployState{mirrors, selected, locks, active_task}` | 同形；PUT 校验 mirrors ≤300 字符、selected.* ≤512 字符（SEC-1 已修），vllm_runtime 枚举 | 一致 |
| 25 | `POST /api/v1/deployment/reboot` | `{status, task_id}` | 同形 | 一致 |
| 26 | 部署任务模型 | `DeployTask{id, kind, title, status, steps[{name,status}], current_step, error, suggestion, result, created_at, started_at, finished_at, log_tail}`；状态集 queued/running/success/failed/cancelled/awaiting_reboot/interrupted | `Task.to_dict()`（deployment_task_ctx.py）逐字段一致 | 一致 |
| 27 | `GET /api/v1/hardware` | `{gpus: GPUInfo[], cpu, memory, disk, software}` | 同形（software 四字段 os/gpu_driver/cuda_runtime/vllm） | 一致 |
| 28 | `GET /api/v1/config/server` | `ServerConfig`；凭据字段回 `CREDENTIAL_MASK` 掩码 | 同形（ssh_password/bmc_password/api_key/hf_token 四字段掩码；前端 ServerConfigModal.tsx:44-47 用初始值检测清空并二次确认） | 一致 |
| 29 | `PUT /api/v1/config/server` | 全量/部分 `ServerConfig` → 返回更新后配置 | 同形（掩码值被后端剔除不覆写——2026-10-22 排除项复核在位） | 一致 |
| 30 | `GET /api/v1/server/health` | `ServerHealth{reachable, service_ok, error_code}` | 同形 | 一致 |
| 31 | `GET /api/v1/server/ssh-status` | `SshStatus{net_state, error_code, connected, host_down}` | 同形（useServerConfig.ts:59-64 字段全消费） | 一致 |
| 32 | `GET /api/v1/server/bmc-status` | `BmcStatus{configured, connected, power, net_state, error_code, error?}`（`powerFresh` 由前端按 `connected` 派生，useServerConfig.ts:113-118） | 同形（check_bmc_status 返回字段全对得上；`power` 可 null = 探测失败，D-7 已修） | 一致 |
| 33 | `POST /api/v1/server/power` | `{action: off/soft/reset/cycle/reboot}` | 同形（IPMI 动词集与前端 IPMI_ONLY 划分一致：off/reset/cycle 需 BMC，reboot 为 SSH 回退） | 一致 |
| 34 | `GET /health` | `{status, version, console_sessions}` | 同形（`getDashboardHealth` 消费 version；ApiKeyGate 用其做 key 有效性校验） | 一致 |
| 35 | `GET /api/v1/monitor/connections` | `ConnectionInfo[]{ip, count, last_seen, note?}` | 同形（vLLM access log 数据源） | 一致 |
| 36 | `GET /api/v1/monitor/requests?ip=` | `RequestEntry[]{ts, method, path, status, body?}` | 同形（body 预览；无凭据 body——/config/server 与 launch-config 已出排除表） | 一致 |
| 37 | `PUT /api/v1/monitor/connections/{ip}/note` | 200（note ≤200 字符任意文本） | 同形（{ip} 仅 JSON dict 键，不拼路径） | 一致 |
| 38 | `GET /api/v1/auth/ws-ticket` + WS `/ws/console`、`/ws/hardware` | `{ticket, ttl}`；WS 帧 `{type, data}` / `{type:'gpu_metrics', data}` | 同形（ticket 单次消费/60s TTL；console 协议 input/resize/output/error/connected/buffer_truncated 全前端消费；hardware 帧 `{type:'gpu_metrics', data}` 与 stores/hardware 一致） | 一致 |

**结论：38/38 一致，零契约错配。** 路由集合与 2026-10-15 机械差集结论一致（前端无打到不存在路由的调用）。

---

## 图标合规扫描结果

**命令**（实际执行）：
```bash
grep -rPn '[\x{1F300}-\x{1F9FF}\x{2600}-\x{26FF}\x{2700}-\x{27BF}\x{FE0F}]' frontend/src --include='*.ts' --include='*.tsx' --include='*.css'
```

**匹配（共 4 处，全部为 xterm 终端流文本标记，非 DOM 图标）**：

| 位置 | 内容 | 判定 |
|---|---|---|
| `hooks/useConsoleWebSocket.ts:55` | `` terminalWrite(`\r\n\x1b[31m✗ ${msg}\x1b[0m\r\n`) `` | 放行——终端文本流（写 xterm canvas cell，不进入 DOM）；与 2026-10-16 B4 裁决「useConsoleWebSocket.ts / strings.ts 的 ✗ 为 xterm 终端流文本，非 UI 图标」一致 |
| `hooks/useConsoleWebSocket.ts:112` | 同上（error 帧渲染） | 放行（同上） |
| `hooks/useConsoleWebSocket.ts:130` | 同上（连接错误） | 放行（同上） |
| `i18n/strings.ts:209` | `'✗ Connection error': '✗ 连接错误'` | 放行——i18n 词条，最终消费点即上面三处终端写入 |

**图标库单一来源核查**：`from 'lucide-react'` 命中 19 个文件、46 个不同图标名；全库仅 1 处内联 `<svg>`（DeployEnvModal.tsx:145，见 A-1，描边风格与 lucide 一致、`aria-hidden` 正确）；无其他图标库 import（@nutui / heroicons / font-awesome 等零匹配）。

**P0 规则结论：通过**——UI 功能图标 100% 统一描边 SVG（lucide-react），无 emoji 功能图标。

---

## 旧审计声称复核表

> 方法：不信任旧报告结论，逐条对当前 `fff7c4c` 代码对码核实。判定口径：**已修复** = 修复在位且逻辑正确；**部分修复** = 声称修复但仍有残留面；**未修复** = 问题原样在位；**已裁决/设计内** = 按用户裁决接受或属设计语义。

| 旧审计项（来源） | 原声称 | 现状 file:line 证据 | 判定 |
|---|---|---|---|
| B2 WS URL 明文带 key（10-16） | 修复为一次性 ticket | `api/client.ts:39-52` `fetchWsTicket`/`getWsUrl`，WS 握手仅带 ticket，key 不出现在 URL；`grep api_key` 于 WS 路径零命中 | **已修复** |
| B4 ✓/⚠ 文本符号图标（10-16） | 换 lucide | `DownloadModal.tsx:54,59` `CheckCircle2`/`TriangleAlert`；emoji 扫描 0 UI 命中 | **已修复** |
| B6 xterm 48 hex 硬编码（10-16） | 抽 token 层 | `styles/terminalTheme.ts:19-75` 独立 token 模块（含 token 层 hex 豁免注释）；`ConsolePanel.tsx` 不再内联色板 | **已修复** |
| 401 风暴 advisory（10-16 #3） | 建议 authRequired 时暂停轮询 | `grep authRequired` 于 hooks/ 零命中；1s/2s/5s/15s 轮询器无门禁 | **未修复**（→ F-FE-08） |
| DeployEnvModal:43 缺 dep 依赖（10-16 #5） | eslint warning | `DeployEnvModal.tsx:34-44` 值键化依赖（`selDriver`/`hasState`/`persistedCudaInstallSystem`）+ 注释说明 | **已修复** |
| 主 chunk 718kB 无代码分割（10-16 #6 / 10-17 A-4） | 建议路由级拆分 | `vite.config.ts:18` `manualChunks` 在位；10-20 起构建产物 7 chunks（index 135kB 级） | **已修复** |
| P1-1 toast 全盲（10-20） | 补 Toaster | toast 体系整体删除（`grep showToast|subscribeToasts|Toaster` 零匹配）；反馈改内联 banner——但 F-FE-03/04 两条路径因此无反馈面 | **已消除（按删除方案）；衍生 2 条 P2** |
| P2-13 每 5s 整树重渲（10-20） | store 相等检查 + 选择器订阅 | `stores/modelStatus.ts:16-18,29` `_sameModel`；`HomePage.tsx:78-80` 字段级 selector；`HomePage.tsx:97-108` downloadProgressInfo memo | **已修复** |
| P2-14 console WS onopen 不发尺寸（10-20） | onopen 重发 | `useConsoleWebSocket.ts:78-85` onopen 发 `terminalSize()` | **已修复** |
| P2-15 无模型运行不重连 + 10 次上限（10-20/10-22 FE-2） | 去上限 + 无限重连 | `useConsoleWebSocket.ts:20-36` 无上限、30s 封顶退避、注释引用用户裁决 | **已修复** |
| P2-16 Stop 后 FIFO 续发（10-20） | stop 清队列 | `useChat.ts:55-63` `stop` 置 `queueRef=[]` + `setQueue([])`，drain 循环读 queueRef 终止 | **已修复** |
| P2-17 无顶层 ErrorBoundary（10-20） | App 层加 | `components/ui/ErrorBoundary.tsx:14-45` + `App.tsx:10-11` 两路由均包裹 | **已修复** |
| P3-5 同帧双击重复请求（10-20） | ref 同步守卫 | `useBenchmark.ts:27,31` `benchmarkInFlightRef`；`useModelDownload.ts:140-143` 置位提前到 await 前（D-5 加固） | **已修复** |
| P3-6 401 后死 key 预填（10-20） | 清存储 | `api/client.ts:29` 401 → `setStoredApiKey('')` | **已修复** |
| P3-7 GPU 陈旧数据无标记（10-20/10-22 FE-7） | 加 stale 标记 | `HardwareCards.tsx:39` `live = sshConnected && …`，无 WS 断连/stale 指示 | **未修复**（→ A-3，P3） |
| P3-8 部署任务死 API（10-20） | 删除或补入口 | `api/deployment.ts:183-185` 注释：getTasks/getTaskLog/cancelTask 已删，任务经 `getDeployState().active_task` + 共用 TaskPanel 呈现 | **已修复（按删除+改道方案）** |
| P3-9 scanMessage setTimeout 未清理（10-20） | 清理 | `useModelManager.ts:18-28` `scanMsgTimerRef` + `isMountedRef` + unmount 清理 | **已修复** |
| FE-1 Modal Escape 死代码（10-22） | 栈语义 | `Modal.tsx:27-35,57-91` 改为 DOM 顺序 top-most 判定（`compareDocumentPosition`），嵌套/同帧场景正确 | **已修复** |
| FE-3 滚动无近底守卫（10-22） | 守卫重写 | `ChatTab.tsx:103-147` stick-to-bottom 意图模型（内容增长不触发 scroll 事件，用户消息强制跳底，上翻脱离） | **已修复** |
| FE-4 toast 被 Modal 遮挡（10-22） | 层级调整 | toast 体系已删（同 10-20 P1-1）；内联反馈面部分缺失 → F-FE-03 | **方案变更；衍生 P2 在列** |
| FE-5 打开启动配置静默（10-22） | catch 反馈 | `useModelManager.ts:146-147` 空 catch 原样在位 | **未修复**（→ F-FE-04） |
| FE-6 切换确认流静默跳过启动（10-22） | 加说明 | `useModelManager.ts:274-282` `stopped === false` 时仍无说明 | **未修复**（→ F-FE-05） |
| FE-8 启动命令 WS 送达失败静默回滚（10-22） | 终端提示 | `useConsoleWebSocket.ts:46-57` `reportStartDeliveryFailure` 首败写终端红字 | **已修复** |
| FE-9 gate 预填死 key（10-22） | re-seed | `ApiKeyGate.tsx:21-27` `authRequired` 上升沿 re-seed 存储 key | **已修复** |
| FE-10 Chat 无清空入口（10-22） | 接 clear | `ChatTab.tsx:319-327` Trash2 按钮接 `clear`（带 streaming 守卫） | **已修复** |
| FE-11 配置首载失败无重试（10-22） | 重试 | `useServerConfig.ts:143-151` `configLoadFailed` + `apiConnected` 上升沿重试 | **已修复** |
| FE-12 WebLinksAddon 默认行为（10-22） | 限制 handler | `ConsolePanel.tsx:68-73` 自定义 handler 限 `^https?://` + `noopener,noreferrer` | **已修复** |
| D-1 队列编辑 index 漂移（10-23） | 偏移修正 | `ChatTab.tsx:262-270` 删除时 `editing > i → editing-1`、`editing === i → cancel` | **已修复** |
| D-2 详情弹窗跨 IP 覆盖（10-23） | await 后守卫 | `ConnectionsPanel.tsx:88,118,124` `detailIpRef` 守卫 | **已修复** |
| D-3 console WS 卸载不递增 seq（10-23） | 卸载递增 | `useConsoleWebSocket.ts:170-173` unmount `consoleConnectSeqRef.current++` | **已修复** |
| D-4 hardware WS 卸载后建连（10-23） | await 后查标志 | `useHardwareWebSocket.ts:28-33` ticket 返回后查 `isManualClose` | **已修复** |
| D-5 下载防重入漏 token 路径（10-23） | 置位提前 | `useModelDownload.ts:140-143` 守卫通过后、任何 await 前置位 | **已修复** |
| D-6 轮询覆盖刚存备注（10-23） | reqId 守卫 | `ConnectionsPanel.tsx:96-104` `reqId` 只放行最新响应 | **已修复** |
| D-7 BMC 探测失败置 null 二次触发（10-23） | 仅非 null 更新 | `useServerConfig.ts:96-102` 仅 `power !== null` 时移动 ref | **已修复** |
| D-8 ZH 界面硬编码英文（10-23） | i18n 词条 | `api/deployment.ts:230` `tRaw('Request failed')` + `strings.ts:53` `'Request failed': '请求失败'`；aria-label 全部 `t()`（CudaTab.tsx:97、ModelStatusCard.tsx:151） | **已修复** |
| D-9 24/7 转录无上限 + 每 token O(n)（10-23） | 窗口化 + 反向扫 | `ChatTab.tsx:16,135-141,149-151` `TRANSCRIPT_WINDOW=400` + 尾向扫描；`useChat.ts:19,94` 历史裁 20 轮 | **已修复** |
| D-10 fetchModels 双全树重渲（10-23） | 跳过 loading 闪烁 | `stores/model.ts:45-48` 已有列表时不置 `loading:true`；HomePage 字段级订阅（同 P2-13） | **已修复** |
| 前端轮询竞态/xterm/useBenchmark JSON.parse/api_key query（10-15 缺口区） | 当轮未覆盖 | useBenchmark JSON.parse 在 try/catch（useBenchmark.ts:15-19）；WS 全部 cleanup + seq 守卫；key 仅走 header/ticket | **已修复/不适用** |
| gpu-driver-incident-2026-11-01 | 运维事故（NVML 驱动失配），无前端声称 | 文档为 .7 主机 DKMS/P2P 运维记录，无前端修复声称可复核 | **不适用** |

**复核统计**：31 项声称中——已修复 24、未修复 4（401 风暴 / FE-5 / FE-6 / P3-7-FE-7）、方案变更 2（P1-1 toast 删除、FE-4 随删）、不适用 1（11-01 事故文档）。未修复 4 项中 3 项已转本轮 F-FE-04/F-FE-05 与 A-3，1 项转 F-FE-08。

---

## 失效模式自检（对照 generated-code-failure-modes.md 六类）

| # | 失效模式 | 本审核核查结果 | 结论 |
|---|---|---|---|
| 1 | Happy-path 偏差 | 电源操作（F-FE-01/02）、启动配置保存（F-FE-03）、打开配置（F-FE-04）、切换确认流（F-FE-05）均有错误分支缺失/吞错；轮询与 WS 的 cleanup/乱序守卫覆盖良好 | ❌ 命中 5 处（均已列 P2） |
| 2 | 沉默逻辑错误 | 货币/时区/分页类高危区不存在于前端；日期格式化 `fmtDateTime`（utils/format.ts:29-34）按后端 naive-local 语义处理且注释说明；`formatSize` 边界（0/负/NaN→N/A）正确；benchmark merge 时间戳比较（useBenchmark.ts:71-74）无 off-by-one | ✅ 未发现 |
| 3 | 幻觉依赖/接口 | 38 条 API 契约逐一对照后端在位路由与返回形；依赖（react 19 / zustand / xterm / lucide-react）均在 package.json 锁定 | ✅ 通过 |
| 4 | 缺失系统上下文 | 鉴权（key 链路/401/gate）✅；限额（CHAT_MAX_TOKENS 双侧 131072）✅；多租户不适用（单实例）；401 风暴负载面未纳入约束（F-FE-08） | ⚠️ 1 处（F-FE-08） |
| 5 | 性能盲区 | 轮询 in-flight 守卫齐全；useDeployment.loadAll 漏守卫（F-FE-06）；转录窗口化 + 相等检查在位；无 N+1/循环内 IO 模式 | ⚠️ 1 处（F-FE-06） |
| 6 | 静默缺失 import / 未用结果 | tsc 基线通过（fff7c4c 提交记录：本地 build 通过、vitest 170/170）；`sendConsoleInput` 无调用方属设计内死代码（A-2），lint 未拦截但可解释 | ✅ 通过（1 项 A-2 备注） |

---

## 审核方式声明

- 全程只读：仅 `git log/status`、`ls`、`grep`、`sed`、Read 工具；未修改任何源码；未启动 dev server；未访问网络。
- 唯一写入：本文件（`docs/audit-2026-11-04/frontend-findings.md`）。
- 全部 file:line 证据均取自 `fff7c4c` 工作树实测内容，非旧报告转述。
