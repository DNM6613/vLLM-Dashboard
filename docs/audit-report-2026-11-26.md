# 2026-11-26 全新全栈对抗审查报告（第七轮）

- **审查基线**：git master @ `263d156`（干净工作区，2026-11-26）
- **方式**：6 路专业 subagent 并行对抗审查（安全 / 后端并发 / 前端健壮性 / 部署运维链 / 测试对抗 / 性能资源），只读；主审对全部 P1 与关键 P2 逐条回读代码复核；安全线在本机 paramiko 5.1.0 实证。纯静态审查——未启动服务、未触碰生产目标机，动态可利用性未经实弹验证。
- **对照基线**：docs/audit-report-2026-11-04.md（45 项，三轮修复闭环）+ 六轮历史审计 + docs/audit-2026-11-04/*.md 分册。已修复/已裁决项不重报；仅报新发现与回归。
- **仓库改动**：零（全部 agent 只读纪律，主审核验亦只读）。

## 一、总判定

代码层面的防护（注入面、auth 链路、delete_model 六层防护、SSH 池身份校验、watchdog 不变量、部署回滚路径、原子落盘）经六路独立确认**基本健全**；本轮 47 项发现集中在三类系统性弱点：

1. **"最后防线"缺测试锁定**：部署 health gate 回滚分支、401 拦截器、B2 安全锁等关键行为存在但无有效测试保护，且唯一 E2E 门禁（CI docker smoke）结构性恒红、整条 CI 在实际 push 路径上休眠。
2. **稳态负载与事件驱动故障**：远端 ~200 SSH exec/min 24/7 + 每 tab 46 HTTP/min + 前端 52×rAF 渲染风暴（第 1 天即存在的劣化）；sshd 半死时 SSH 池 stale 驱逐可杀在途命令 + 默认线程池堆积（事件驱动的首次劣化）。
3. **最新提交（263d156）的核心交互流实际不可用**：保存配置后部署页"保留但不可见"。

## 二、P1 发现（9 项，全部经主审回读代码证实）

### F-01 保存配置后部署页整体不可见但仍挂载（5s 轮询后台继续）
- **位置**：`frontend/src/components/modals/ServerConfigDeployDock.tsx:105-109`；`hooks/useServerConfig.ts:202`；`pages/HomePage.tsx:327`
- **证据**：部署槽可见性条件为 `expanded && configOpen`，而驱动 `expanded/mounted` 的 effect 只依赖 `deployOpen`。保存成功后 `configOpen=false`、`deployOpen` 不变 → 部署槽落入收起类（`max-h-0 opacity-0`）但保持挂载；`useDeployment(true)` 的 5s×5 路探测继续后台运行；焦点落入不可见可聚焦元素；唯一出口 Esc。提交 263d156 声称的"保存后部署页保留"实际是"保留但不可见"。
- **修复**：展开态 class 与 `configOpen` 解耦（`configOpen` 为 false 时部署页居中独立宽度）；收起槽位补 `inert`/`visibility:hidden`；或保存路径显式决定部署页去留。

### O-01 CI 唯一 E2E 启动门禁自 D-34 fail-fast 起必然恒红，整条 CI 在实际 push 路径上休眠
- **位置**：`.github/workflows/ci.yml:143-147`（docker smoke job）×`backend/main.py`（`check_open_auth_policy` fail-fast）×`Dockerfile`（CMD `python -m backend.main`）
- **证据**：smoke 容器仅注入 API_HOST/API_PORT/STATIC_DIR——无 key、无 `DEPLOY_ALLOW_OPEN_AUTH` → `main()` 必 `sys.exit(1)` → 12 次 /health 轮询必败。`git show 9014873` 证实同一提交给 main.py 加 fail-fast 而未同步 ci.yml。仓库仅 `.github/workflows`（无 `.gitea/workflows`），部署工具 push 目标是 gitea 远端 → 含 `pip-audit --strict` CVE 门禁在内的全部自动化门禁在实际 push 路径上从未运行。
- **修复**：docker job 显式注入 `DEPLOY_ALLOW_OPEN_AUTH=1`（或 dummy key）+ 增加带 key 的第二 smoke；workflow 复制到 `.gitea/workflows/` 覆盖真实 push 路径。

### T-01 部署 health gate「新镜像不健康 → 回滚」分支零覆盖
- **位置**：`tools/server_deploy.py:705-717`（`if healthy: ... else: rollback`）×`tests/test_audit_2026_10_23_batch1.py:337-452`
- **证据**：`_fake_remote` 对任何含 `wget` 的命令恒定返回 `"status: healthy"`（:375-376）。四个用例覆盖 run 失败回滚 / SSH 中断回滚 / 健康不回滚 / 无旧镜像退出——INF-2 认定的核心安全网（容器起来了但不健康 → 回滚旧镜像，恰是 11-01 事故与 O-02 keyless 首次部署的真实路径）**从未被执行**；`health_gate()` 自身的轮询判定（6×5s、healthy 子串、degraded body 判负）亦无单测。docstring 承诺"a broken health gate must roll the previous image back"与测试事实不符。
- **修复**：`health_gate` 单测（第 2 次尝试才 healthy→True；恒 degraded→False）+ 集成用例：run rc=0 且 wget 返回 `status: degraded` → 断言 `ROLLED_BACK vllm-dashboard:OLD` 且 `docker run ... OLD` 恰 1 次。

### T-02（=F-03）12 个前端 auth 关键测试因环境根因从未执行（两线独立复现互证）
- **位置**：`frontend/vitest.config.ts`（仅 `environment: 'jsdom'`，无 `setupFiles`）× Node v26.13.1
- **根因**：Node 26 全局对象上存在实验性 `localStorage` 访问器属性（`Object.getOwnPropertyDescriptor` 实测 hasGet/hasSet、取值 undefined + ExperimentalWarning）；vitest jsdom 向 globalThis 拷贝走赋值、命中 Node setter（值被丢弃）→ 读取 undefined。13 个既有失败 = 11 例直接 TypeError（测试夹具代码 `localStorage.clear/setItem/removeItem`：client.test.ts 5、chat.test.ts 5、deployment.test.ts 1、ChatTab.test.tsx:206 1）+ 2 例 ChatTab 级联；生产侧无缺陷（全部调用点有 try/catch 降级）。
- **影响**：失败用例恰是前端认证关键分支——`getWsUrl` 全部 5 例（含 **B2「key 永不进 WS URL」回归锁**）、`openChatStream` 5 例（含 key header、chunk 边界、P3-7 size guard）、i18n fallback、thinking 开关。"已知 13 个既有失败"实际是**前端认证链无有效测试状态**。
- **修复**：vitest `setupFiles` 中 `Object.defineProperty(globalThis, 'localStorage', { value: window.localStorage, writable: true, configurable: true })`（属性 configurable 可覆盖访问器）；修复后 12 例真正生效，若出现真红即被掩盖的真实缺陷，逐条裁决。

### T-03 401 拦截器行为零测试
- **位置**：`frontend/src/api/client.ts:21-25` ×`frontend/src/api/client.test.ts:10-11`
- **证据**：拦截器"401 → 清已存 key + 翻 authRequired（触发 ApiKeyGate 重开）"是认证核心；唯一测试文件把拦截器整个 mock 掉（`interceptors: { response: { use: () => undefined } }`），且该文件全部用例因 T-02 未运行。
- **影响**：401 不再清 key → 死 key 循环；或 200 误清 key → 会话内反复重开门——均无测试变红。
- **修复**：对导出的 axios 实例挂真实拦截器，mock 以 401 reject → 断言 `getStoredApiKey()===''` 且 `authRequired===true`；200 路径断言不清除。

### P-03 硬件广播 0.5s 周期 = 120 次 SSH exec/分钟常驻（30 天累计负载最大单项）
- **位置**：`backend/ws/hardware_broadcaster.py:55`（`_POLL_INTERVAL = 0.5`）
- **证据**：≥1 个硬件 WS 订阅者（任何面板打开）即 2Hz 常驻，每周期一次远端 SSH 快照（`monitor_ops.py` 批量命令含独立 `nvidia-smi dmon` 进程 + /proc + 磁盘）。120 exec/min = 172,800/月；远端 2 次/s 起 nvidia-smi，30 天 ≈ 104 万次。0.5s < dmon `-c 1` 采样窗（~1s）→ 相邻采样窗重叠，PCIe 读数近噪声，2Hz 无信息量；UI 侧 600ms 动画 + 300ms 过渡表明 ≤0.5Hz 即可。
- **修复**：`_POLL_INTERVAL = 2.0`（一行降载 75%）；空结果退避可加到 10s+。

### P-01 每 tab 每 5s 全量拉取并全量解析 vLLM `/metrics`（prometheus 纯 Python 解析器）
- **位置**：`backend/monitor/model_monitor.py:87-92` ×`frontend/src/pages/HomePage.tsx`（5s 轮询 `/models/runtime-status`）
- **证据**：每次请求把 vLLM 完整 Prometheus 文本（含 6 组延迟直方图 ×15 bucket，负载时数百 KB–MB）拉回并 `parse_vllm_metrics` 全量解析，只取 ~20 字段返回。每 tab 12 次/min；3 tabs = 36/min、10 tabs = 2/s。解析成本 ∝ vLLM 负载——恰在最需要看面板时最贵。跨 tab 无共享。
- **修复**：后端对 /metrics 加 2–3s TTL 共享缓存（所有 tab 折叠成 1 路抓取）；或轮询降 10s。

### P-02 每 tab 每 2s 一次 BMC 探测 = fork/exec ipmitool + 新鲜 ICMP，无共享缓存
- **位置**：`backend/executor/remote/power_ops.py:196-208`（`subprocess.run` ipmitool，8s 超时；前置 ICMP ping，模块注释自述"probed fresh on every request (never from cache)"）×`frontend/src/hooks/useServerConfig.ts`（2s tick）
- **证据**：与 SSH 灯的共享后台探针线程（1 轮/秒）设计不对称。BMC 可达时每 tab 30 次 RMCP+ 会话/min（100–500ms 会话建立，最坏挂 8s）+ 30 ICMP/min；3 tabs ≈ 90/min；30 天 ≈ 430 万次 BMC 会话。老款 BMC 并发会话表小且常限速 → 触发限速 → 探测超时 → 灯黄闪。
- **修复**：与 `ssh_probe` 同构的共享后台探针 + 5–10s 缓存，前端 tick 只读缓存。

### P-04 52 个 AnimatedNumber × 60fps 常驻 rAF：帧间隔(500ms) < 动画时长(600ms) → 动画永不结束
- **位置**：`frontend/src/hooks/useAnimatedNumber.ts:12-27` ×`frontend/src/components/hardware/HardwareCards.tsx`
- **证据**：WS 帧每 500ms 触发整树重渲；每 GPU 6 个 + 顶部 4 个 AnimatedNumber，8 GPU = 52 实例。GPU 忙时 `value` 每 500ms 变化 < 600ms → 上一轮 rAF 未跑完即重启，rAF 循环常驻；每实例每帧 1 次 `setDisplay` → ≈3,100 次组件渲染/秒/tab（10 tabs ≈ 31k/s）。GPU 空闲时动画自然停——劣化与 GPU 忙正相关，第 1 天即现、30 天不衰减（浏览器 CPU/电池，i5/集显机型可感知）。
- **修复**：duration ≤300ms + 小 delta 直接跳变跳过 rAF；AnimatedNumber 加 `memo` 且内联 format 提升为稳定引用；GPU 卡片按卡拆 memo 子组件。

## 三、P2 发现（17 项）

| ID | 位置 | 发现 | 修复方向 |
|----|------|------|----------|
| O-02 | `tools/server_deploy.py:679-685` | D-34 残留：keyless 首次部署失败时唯一指引"set DEPLOY_ALLOW_OPEN_AUTH=1 **on the target**"指错机器（实际机制：本地设置 → 工具经 `-e` 传入，`run_container_cmd:479-483` 实锤）；:675-679 注释自称"Deliberately NOT injecting"与代码矛盾。按错误指引操作 → 容器无 flag → 拒启 → 无旧镜像 → `ROLLBACK_IMPOSSIBLE` + exit(1) → **目标机端口永久黑暗且屏幕指引仍错** | NOTE 改"在本机设置"、仅 env 未设置时打印；删过时注释 |
| O-03 | `backend/service/deployment_entry.py:266-271` | driver reconcile 仅比对 major 版本且无"是否重启过"判据：同 major 驱动安装（535.183→535.129）未重启时 30s 后 nvidia-smi 仍报旧模块 → 任务误标 SUCCESS"Reboot verified"，快照记入从未生效的新包 → 状态/现实分叉 + 后续回滚/兼容提示建立在污染数据上 | 任务启动时记录 boot 标识（`/proc/sys/kernel/random/boot_id`），reconcile 仅当前 boot 晚于任务启动时判完成；或比对 dpkg 精确版本 |
| S-01 | `backend/executor/remote/ssh.py:105` | `load_host_keys(known_hosts)` 裸调无捕获：known_hosts 任一行损坏/未知 key type → paramiko 5.1.0 抛 `InvalidHostKey`（**非 SSHException 子类**，本机实证）→ 穿透 `build_ssh_client` → 全部新建 SSH 连接（console/模型/部署探测）失败至人工修文件，报错不可操作。`HostKeys.save` 截断式非原子写——TOFU 首连落盘遇断电/崩溃即自我触发。fail-closed 无安全旁路，定 P2（可用性） | 捕获 `InvalidHostKey` 输出明确可操作错误 + 备份损坏文件；save 改 tmp + `os.replace` 原子写 |
| B-01 | `backend/executor/remote/ssh.py:191-198` | SSH 池 stale 驱逐分支漏 refcount 护栏（`_evict_oldest_idle:224-233` 有 `refcounts>0: continue`，stale 分支无）：SSH 降级态下轮询无成功 get/release → `last_used` 停更 → 下一个成功 get 命中 stale 分支直接 close 持有 140s 长命令（model scan `find`/`du -sbL`）的传输 → 命令以"channel 被关"而非超时失败。正常态被常驻轮询掩盖（潜伏缺陷），stale+in-use 组合零测试覆盖 | stale 分支关闭前查 `refcounts>0` → 不 close 走新建分支（旧 holder release 自清）+ 回归测试 |
| B-02 | `backend/service/model_catalog.py:120-128` | `delete_model` 对 RUNNING 模型 `stop_vllm(force=True)` 全程不置 `_stopping_models`（对照 `stop_model`）：删除的 kill 被 sync 记为崩溃 → 排 T+10s 重启；HF 目录大、`rm -rf` >10s 时 watchdog 对着正在被删除的目录拉起 vLLM → 加载失败/追加崩溃/breaker 挂起，用户看到刚删的模型"复活"报错 | 入口 `_stopping_models.add` + `_watchdog_clear`，finally discard（与 stop_model 同构，两行） |
| F-02 | `frontend/src/hooks/useModelDownload.ts:169,171,223-225` | 模型下载首发请求失败被静默吞：`setShowDownloadModal(false)` 在请求发出前执行，catch 无任何错误状态 → 非法路径/repo 名被后端 400 拒绝时用户只见弹窗消失（与 11-04 静默失败系列同面） | 关弹窗移到成功后；catch 走 ModelList error banner / 新增 downloadError 状态 |
| F-03 | `frontend/vitest.config.ts:6-8` | = T-02（13 例既有失败的根因裁决与修复），两线独立互证 | 同 T-02 |
| O-04 | `tools/health_watch.sh:31-47` | "容器不存在"被当 healthy 静默清零：`ROLLBACK_IMPOSSIBLE` 终态（无容器）下 watcher 每分钟走 else 分支不计数不升级——最后一道自动防线对最坏终态永久失明（D-42 残留） | 区分 absent 与 healthy，absent 计入 down 并参与升级；升级事件经面板 API 或外部通知出目标机 |
| O-05 | `tools/server_deploy.py:573-583` | 部署链无镜像保留/清理策略：tag 每次唯一（`v{git}-{时间戳}`）→ 旧镜像无限累积（数百 MB/个）→ 磁盘满 × "回滚先 stop+rm 旧容器"时序 = 面板下线且手动恢复需先腾满盘（双重终态，低频高影响） | 部署成功后保留最近 N 个 tag；build 前 `df` 水位检查提前 fail-fast |
| T-04 | `backend/api/ws_auth.py:8-14` ×`tests/test_ws_ticket.py` | ticket store 饱和 4096 → 503 与并发双 consume（threading.Lock 恰一次成功）无测试 | `test_ticket_store_full_returns_503`；2 线程同 ticket → 恰 1 个 True |
| T-05 | `backend/middleware.py:118` | body gate `_BODY_METHODS=("POST","PUT","PATCH")` 的 PUT/PATCH 分支未 pin：全部 gate 测试只用 POST——"简化"为只查 POST 则超尺寸 PUT/PATCH 直通 OOM，测试全绿 | 参数化 `(POST,PUT,PATCH)×(64MB→413, 64MB-1→200)` |
| T-06 | `backend/main.py:117-142` | CORS 安全耦合零测试：`VLLM_DASHBOARD_CORS_ALL` 时 `allow_origins=["*"]` 且 `allow_credentials` 必须随之关闭——"通配 origin 必须关 credentials"无断言；默认 origins 列表/预检行为无 pin | TestClient 外部 origin 无 allow-origin 头；`CORS_ALL=1` → `*` 且无 allow-credentials |
| T-07 | `backend/service/model_watchdog.py:76-92` | breaker 600s 时间窗口裁剪未测（全靠真实 `datetime.now()`）：比较符写反/窗口删除 → 10 分钟前 3 次崩溃仍 suspend 健康模型；窗口过宽吞真实事件 → breaker 永不跳——两种回归都测不出 | 注入 `now()-900s` 旧事件 → 不 suspend；1 旧+2 新 → suspend |
| T-08 | `tests/conftest.py:16-26` ×`backend/controller/state_machine.py:41-45` ×`test_model_lock.py:42-56` | 测试经全局单例向**真实** `data/models_state.json` / `data/deployment_state.json` 写入（debounce + atexit flush；实测文件存在）：live dashboard 开发机上跑 pytest 会覆盖真实模型状态（RUNNING 被降级 STOPPED 持久化）与部署历史（100 条假数据挤出 cap）；`.gitignore data/*` 使污染在 `git status` 下不可见。conftest 只重置两个缓存，无状态文件隔离 | conftest autouse fixture 将单例状态文件重指向 tmp_path（或运行前后快照/恢复）；cap 测试改 tmp 实例 |
| T-09 | `frontend/src/components/deploy/VllmTab.tsx:261` ×`ModelList.tsx:217-263` ×`LaunchConfigModal.tsx:49` | 部署/启动 in-flight 防重提交守卫（`busy||acting||taskBusy`/`opInFlight`/`saving`）零测试：`taskBusy` 从表达式删除或 hook 状态机回归 → 连点触发第二次远端部署任务，无测试变红 | `busy/taskBusy=true` → 按钮 disabled 且双击 submit 恰 1 次；`saving=true` 双击 Save → onSave 恰 1 次 |
| T-10 | `frontend/src/components/ApiKeyGate.test.tsx:22-47` | ApiKeyGate 仅覆盖 FE-9 重灌分支：happy path（输入 key → 存储 → 解锁 children）、空 key 拒提交、`stores/auth.ts` 全 store 无测试 | 提交后 `setStoredApiKey` 被调 + children 可见；空输入不调用 |
| P-05 | `backend/api/deployment_routes_tasks.py:42` / `deployment_routes_driver.py:43` / `deployment_routes_env.py:45` | 部署面板打开时每 5s 3 次未缓存 SSH exec，且 `/state` 与 `/drivers` 重复执行同一条 `get_driver_list`（`/cuda`、`/vllm` 已有 TTL+single-flight 缓存，三端点被漏外）。面板打开每 tab 36 exec/min，其中 18/min 纯重复；安装任务数小时、用户常挂面板 | 三端点纳入 `cached_deployment_read`（ttl 5–10s，日志实时 bypass） |
| P-06 | `backend/service/vllm_access_log_core.py:129-135` | `_by_ip` 按 distinct IP 无界增长（2026-10-23 A-5 原方案"超 200 项淘汰"未落实，回归标注）：LAN 可忽略；公网暴露时 30 天单向累计（1 万 IP ≈ 3MB + connections() 全量遍历） | 按 A-5 原方案加容量/TTL 淘汰 |
| P-07 | `backend/remote_probe.py:24-44` ×各 `asyncio.to_thread` 消费方 | sshd 持续半死时默认线程池（容器 2–4 vCPU ≈ 6–8 worker）挂起 worker 堆积：探测线程（hardware 0.5s/`_check_ssh` 每请求/部署 45–75s，`probe_in_thread` 注释自述"deliberately abandoned"）与控制台 `get_or_create`、业务 to_thread 共享池 → 挂起 2–5 个逼近池容量 → 控制台连接/SSH 状态排队 10–45s + 504 率升。项目文档记录的复发性故障模式——**30 天最可能的"第一次倒"（事件驱动、有墙钟上限、自愈）** | 探测类 to_thread 走独立具名 bounded executor（max_workers≈4），与控制台/业务隔离 |

## 四、P3 发现（21 项）

| ID | 位置 | 发现 |
|----|------|------|
| B-03 | `backend/service/model_lifecycle.py:158-183` | D-11 残留窄窗口：陈旧 start（~40s 探测）重查时若 stop 已**完整结束**（STOPPED + 旗标已清）→ 放行复活刚停的模型。需"慢探测+外部启动+窗口内 stop 完成"三重条件。入口记录 `(status, updated_at)` 快照或 stop 落 60s 负冷却 |
| B-04 | `backend/controller/state_machine.py:262-269` | `take_pending_locked_restarts` 全状态机唯一锁外读清空（当前单消费者实际安全，纪律缺口）：两行移入 `with self._lock` |
| B-05 | `backend/api/models.py:145-147` ×`model_watchdog_restart.py:44-52` | 解除锁定 sync 路由在 worker 线程跨线程 `Task.cancel()`（行为有兜底：任务触发时 `_attempt_restart` 首查 locked 仍正确）：路由改 `async def` 或 `_clear` 仅置取消标记 |
| B-06 | `backend/main.py:110-148` | lifespan 清理六项齐全但 `console_session_manager` 无 `close_all()`（影响仅慢关停/`--reload` 下远端 shell 短暂孤儿窗口）：补 `close_all()` 入 lifespan finally |
| B-07 | `backend/monitor/model_monitor.py`（`_disconnected_payload` 返回体 `api_key`） | `/runtime-status` 回显远端 vLLM api_key 未脱敏（UI OpenAI 行需要，注释声明有意）：B1 开放姿态下 LAN 可取。可选最小改动——仅 dashboard 已配置 key 时回显 |
| F-04 | `frontend/src/components/deploy/CudaTab.tsx:97` | i18n 唯一缺失键 `'CUDA {ver}'`（全量扫描 337 键对齐，此键中文版下 aria-label 渲染英文）：strings.ts 补一行 |
| F-05 | `ServerConfigDeployDock.tsx:72` ×`modalShared.ts:72-79` | `useModalFocus` 仅挂载时执行一次，保存后配置页 unmount 焦点逻辑不重跑 → 焦点落 body（被 F-01 放大）：随"首个可见面板"变化重聚焦或槽位不交换 ref |
| F-06 | `frontend/src/components/modals/ServerConfigModal.tsx:188` | 独立包装组件 `ServerConfigModal` 全库零引用（死代码，同 11-04 A-2 性质）：删除或注释标明保留原因 |
| O-04' | `tools/health_watch.sh` | （已并入 P2 表 O-04，此行为占位防编号歧义，见上表） |
| O-05' | `tools/server_deploy.py` | （已并入 P2 表 O-05，同上） |
| T-11 | `backend/controller/state_machine.py:155-162` | QE-14"非法转移放行+告警"契约未 pin：15 处调用均忽略返回值（实际风险低），未来"修复"为拒绝则 status-sync/watchdog 流程断裂测试不红。补 `test_transition_table_is_advisory_only` |
| T-12 | `backend/main.py:164-177` | 静态路径穿越（/assets、serve_spa catch-all）无 app 级测试（StaticFiles 自带保护，风险低）：`GET /assets/../backend/main.py` → 非 200 且 body 不含源码；`GET /api/nonexistent` → 404 envelope |
| T-13 | `backend/console/ws_console.py:37` | /ws/console 的 app 级 ticket 握手无集成用例（test_ws_ticket 全走 /ws/hardware）：`test_expired_ticket_rejected` 参数化两路 |
| T-14 | `tests/test_security_regression.py:288-301` | 2 个 /docs xfail 与实际防御脱节：防御靠路由不存在（`docs_url=None`），`_requires_auth("/docs")` 恒 False——xfail 永远"正确"但 pin 的契约与设计现实不符。改为断言路由不存在（pin 真实防御手段） |
| T-15 | `tests/test_deployment_service.py:401-417` | `test_cancel_between_steps` 用 0.15s 固定 sleep 造竞态窗口：慢 CI 上主线程 >150ms 才 cancel → 稳定 flake 源。runner 内改第二 Event 同步 |
| T-16 | `frontend/src/components/console/ChatTab.test.tsx:237` | 13 例既有失败中唯一非环境项：`getByTitle('Clear chat')` 匹配到两个元素（疑似 thinking 图标加入后 header 出现两个带 title 按钮）→ FE-10 真断言（click → `clear()` 恰 1 次）从未执行。`getAllByTitle` 消歧 + 排查共享 title 是否本就不该 |
| P-08 | `backend/service/deployment_task_manager.py:42` | 完成任务从不从内存 `_tasks`/`_tails` 清除（B-4 只修剪日志文件）：30 天 1 任务/天 ≈ 1.5MB，有界可忽略。终态且被 MAX_TASKS 截断后同步 pop |
| P-09 | `backend/executor/remote/monitor_ops.py:16` | `_cpu_prev_stat` 按 (host,port,user) 存基线，换服务器不清理（KB 级，理论有界）：`invalidate_ssh_version` 同点清旧 host 键 |
| P-10 | `frontend/vite.config.ts:27-30` ×`HomePage.tsx:9` | xterm chunk 已拆（A-4 在位）但静态 import 未懒加载（全仓无 React.lazy/Suspense）：300–400KB 首屏即拉。`React.lazy(() => import('./components/console/ConsolePanel'))` + Suspense |
| P-11 | `backend/service/deployment_state.py:101` | `get()` 每次全量 JSON 深拷贝（SEC-1 残留，2026-10-22 修复清单未含）：分钟级累计 <10ms 可忽略。改浅拷贝/只读视图 |
| P-12 | `backend/config/connection_probes.py:227,241` | 每 tab 每 2s vLLM 存活探测（TCP + GET /health）与 15s 状态同步/5s runtime-status/30s watchdog 四路功能重复（每 tab 30/min TCP connect，10 tabs = 1.5/s 纯为亮灯）：API 灯与 SSH 灯同构（共享后台探针 + 1–2s 缓存） |

## 五、跨线互证与系统性主题

1. **F-03 × T-02（独立互证）**：前端线与测试线各自独立复现 13 例失败、独立定位同一根因（Node 26 实验性 localStorage 访问器遮蔽 jsdom），修复方案一致（setupFiles 一行 defineProperty）。高可信度。
2. **"最后防线"系统性缺锁（T-01 + T-03 + T-02 + O-01 同构）**：代码防护基本在位（六路确认），但关键安全行为的回归防护空心——部署回滚分支零覆盖、401 拦截器零测试、B2 锁被环境静默停用、唯一 E2E 门禁结构性恒红且 CI 在实际 push 路径休眠。修复优先级应高于逐条 P2。
3. **降级态复合失效面（B-01 × P-07）**：同一触发条件（sshd 半死——项目文档记录的复发性故障）下两个独立缺陷：SSH 池 stale 驱逐杀在途命令 + 默认线程池堆积。降级态恰是项目历史事故（BCK-2/D-11/10-21 断电）反复出现的场景。
4. **D-34 家族残留（O-02 × 安全线残余④）**：传递链本身（f3b8cad）经安全线确认正确（严格 "1" fullmatch、无注入面），残留是失败指引指错位置 + 直跑 uvicorn 绕过显式确认（仅 import 期 WARNING）。
5. **稳态负载 vs 事件驱动（性能线总答）**：30 天无内存悬崖（无界结构全有界：entries 2000/history 100/日志 20 文件/console 100KB×5/ticket 4096），LAN 场景不 OOM；劣化 = 第 1 天即存在的稳态负载（P-01/02/03/04）+ 事件驱动首次劣化（P-07）。

## 六、维持裁决项（不重定级，记录在案）

| 项 | 状态 |
|----|------|
| B1/F-OPS-07 开放认证生产姿态 | 已裁决接受。15.5 证实生产现 keyless + `DEPLOY_ALLOW_OPEN_AUTH=1` 实际入容器 env——LAN 任意节点 = 完整面板（root SSH PTY + IPMI 断电 + 部署执行 + host network）。"该网段出现非可信节点需重审"注记仍有效，是当前实际风险面最大项 |
| D-36 基础镜像浮动 tag + ipmitool 未钉死 | 已裁决接受（供应链面，ipmitool 具物理断电能力，浮动 tag 不可复现） |
| /docs、/openapi.json 鉴权 xfail×2 | 裁决保留（B1 威胁模型；防御 = 路由不存在，见 T-14 的测试表述修正建议） |
| D-13 chunked body 门 | 复核为**已修 + xfail 已摘**（`middleware.py:165-175` chunked→411 在位，已转普通回归）——11-04 报告"本轮不修"状态已变化，无遗留 |

## 七、已明确排查无问题的面（六路汇总，均带证据）

1. **SSH 注入面**：67 处 paramiko 执行调用点全量核验（11-04）+ 本轮增量 diff 复核——用户可控变量均经 `shlex.quote`/白名单/入口 fullmatch，凭据走 stdin，无可利用注入路径；`test_pypi_mirror_is_shell_quoted`、`test_deployment_url_tail` 等回归锁抽推演成立。
2. **API key 链路 + WS ticket**：header + 一次性 60s ticket（`secrets.token_urlsafe(32)`、单次消费、4096 上限）、key 不入 WS URL、`ticket=` query 形态在 D-18 脱敏范围、`/ws/*`、`/api/*`、`/health`、`/metrics` 均在 auth 门内；`config.host` IPv4 字面量 + 保留段拒绝（私网放行属 B1 已裁决口径）。
3. **D-07 paramiko 5.x 修复复核通过**：本机 5.1.0 实测 `missing_host_key(self, server_hostkey_name, server_key)` 签名与 `ssh.py`/`server_deploy.py` 逐参吻合；HOST_KEY_CHANGED → `BadHostKeyException` fail-closed；`data/ssh_known_hosts` 现 1 条（10.131.1.9）与 15.5 带外核对一致。残余：回归锁直调策略方法而非经 `SSHClient.connect()` 真实路径（paramiko 再改约定将再次静默退化；lock 锁 5.0.0 缓解，建议加真实调用路径集成断言）。
4. **事件循环零同步阻塞**：全仓 grep 零命中同步 `requests`/`httpx.Client`；全部阻塞路径正确 offload（to_thread/线程池/daemon 线程）；console 0.05s 读循环纯内存读。
5. **资源有界与轮转**：WS 订阅者僵尸驱逐（BCK-7）、console 会话上限 5、ticket 4096、日志 20 文件修剪、容器 stdout 50m×5、access log deque(2000)、deployment history 100、httpx 进程级单例——全链路有界。
6. **部署失败路径无静默黑态**：RUN/HEALTH GATE 双中断路径回滚 + 停旧容器前 `docker inspect` 记录旧镜像 + tar 双端 sha256 + `_stop_and_remove` 删净校验；所有失败路径要么回滚复验要么大声退出（O-04/O-05 为终态后的观测/累积面，非失败路径缺陷）。
7. **watchdog 不变量全集在位**：breaker 仅计真实事件、LOADING 不清历史、`_inflight` 先占后 await、D-12 `is_stopping` 护栏、手动停止取消 pending 任务、409 区分在途竞争 vs 外部恢复——10-17/10-22 事故回归锁齐全。
8. **data/ 落盘原子性**：全部 tmp + `os.replace`；D-01 密文保留防护在位（解密失败不覆盖磁盘密文）。
9. **前后端契约与超时**：38/38 端点零错配（11-04）+ 超时逐域对齐复核（powerOn 150s>120s、hardware 25s<30s、benchmark 120s>60s）；error envelope 全对齐。
10. **前端状态一致性**：reqId 最新响应守卫全覆盖、WS/HTTP 双源原子 set、同帧双击同步 ref 守卫、11-04 的 8 个前端 P2（D-19~D-26）逐条闭环无回归；XSS 面维持零（无 innerHTML/dangerouslySetInnerHTML sink）。
11. **跨平台脚本**：install/native_install/start 四对脚本主路径逐行对齐，BOM 实测 `efbbbf` + CI 断言防回退；安装脚本全走 `--require-hashes -r requirements-lock.txt`。
12. **T3 目标机被入侵反向面**：console 为设计内 root PTY（B1 口径）、输入 64KB 双限、resize 有界；model_chat 目标 URL 仅 derive 自 config + 64MB SSE 上限；目标机失陷场景下 dashboard 不提供超越宿主权限的升级路径。

## 八、修复优先级建议

**A. 即时（≤1 天，多为 1–2 行）**
1. vitest setupFiles localStorage 桩（T-02/F-03）→ 12 例 auth 测试真正启用；**若出现真红逐条裁决**
2. CI docker smoke 注入 `DEPLOY_ALLOW_OPEN_AUTH=1`（或 dummy key）+ 带 key 第二 smoke（O-01）
3. `server_deploy.py` NOTE 指引改"本机设置"+ 删过时注释（O-02，2 行）
4. `hardware_broadcaster._POLL_INTERVAL = 2.0`（P-03，1 行降载 75%）
5. F-01 class 条件与 `configOpen` 解耦 + 收起槽位 `inert`

**B. 本周（P1/P2 加固）**
6. health_gate 单测 + unhealthy→回滚集成用例（T-01）
7. 前端认证测试补齐：401 拦截器（T-03）、CORS（T-06）、ApiKeyGate happy path（T-10）、body gate PUT/PATCH（T-05）、WS ticket 饱和/并发（T-04）
8. ssh.py stale 驱逐 refcount 护栏 + 回归测试（B-01）
9. `delete_model` 入口 `_stopping_models` 旗标（B-02，2 行）
10. ssh.py 捕获 `InvalidHostKey` + known_hosts 原子写（S-01）
11. driver reconcile 加 boot 标识/精确版本比对（O-03）
12. /metrics 2–3s TTL 共享缓存（P-01）、BMC 共享后台探针（P-02）、AnimatedNumber duration≤300ms + memo（P-04）
13. conftest data/ 状态文件隔离（T-08）
14. 部署三端点纳入 `cached_deployment_read`（P-05）

**C. 需用户裁决 / 低优先级**
- O-04/O-05（watcher absent 失明、镜像保留策略）
- P-07（探测/业务线程池隔离）、P-06（`_by_ip` 容量上限）
- D-34 残余④（直跑 uvicorn 绕过显式确认——是否收紧开发入口）
- B-03~B-07、F-04~F-06、T-11~T-16、P-08~P-12（P3 各条按表内修复方向）

## 九、审查过程记录

- **调度**：7 个专业 subagent（application-security-engineer ×2——首 agent 因 provider 流超时失败后以收敛型简报重派、backend-architect、frontend-developer、sre-site-reliability-engineer、test-automation-engineer、performance-benchmarker），单消息并行派发，只读纪律（唯一例外：安全线进度落盘到仓库外临时文件）。
- **核验**：主审对全部 9 项 P1 与 10 项关键 P2（O-01/O-02/O-03、B-01/B-02、F-01/F-03、T-01/T-08、P-01~P-04、S-01）逐条回读代码复核，全部成立；其余 P2/P3 基于 agent 完整证据链采信（各线行号引用精度经交叉验证无失真）。
- **边界**：纯静态审查，未启动服务、未触碰生产目标机、未动态验证可利用性；`frontend/dist`、`node_modules` 未审；凭据值全部脱敏，报告不含任何真实凭据明文。
- **已知项状态变化提示**：D-13 已由"未修（xfail 锁保留）"变为"已修 + 锁已摘"（见六节），11-04 报告第十三节记载与当前代码不符，下轮审计以本报告为准。
