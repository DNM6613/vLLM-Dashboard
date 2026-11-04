# 架构与安全模型对抗审核 Findings — vLLM-Dashboard (2026-11-04)

基线 commit: fff7c4c

审核方式: 纯静态红队对抗审核（未启动任何服务、未发起外网请求、未触碰 10.131.1.7 / 10.131.1.9；全部 file:line 证据在基线 commit 上逐条回读源码复核）。审核范围: main.py 中间件链、middleware.py 鉴权/限流/脱敏、config 层凭据与安全、state_machine、WS 票证与双 WS 入口、monitor 三件套、分层依赖方向、架构弱点 ADR。

## 摘要

- 严重度分布: P0: 0 / P1: 2 / P2: 9，共 11 条发现
- 旧审计声称复核: 33 项中 29 项确认在位、3 项未修复（10-15 的 P1-1 / P2-1 / P2-2，其中两条升格为本次 P1）、1 项部分修复（10-23 C-1 chunked 绕过）、2 项部分/带条件（B6 文件门禁、10-22 C-4）
- 一句话结论: 历史修复整体质量高、关键安全面（WS 票证、凭据加密落盘掩码、docs 端点关闭、body 门、僵尸态检测）均真实在位，未发现可直接利用的 P0；但 10-15 的三条遗留问题 20 天未动，其中"凭据密文被空串覆盖"是不可逆数据损坏路径，"控制台哨兵泄漏"是该主机控制台永久不可用路径，架构上最大弱点是状态不变量分散在 5 个写入者且无集中护栏（本次 F-ARCH-07 即为新增写入路径漏护栏的实证）。

## Findings

### F-ARCH-01
- 严重度: P1（高概率触发的健壮性缺陷，后果为该主机控制台永久不可用）
- 类别: 健壮性 / 资源泄漏
- 位置: backend/console/session_manager.py:100, 109, 131-150, 51-59
- 失效路径: `get_or_create` 在锁内写入 `_CREATING` 哨兵（:100）后在锁外调用 `_create`（:109）。`_create` 只把 `build_ssh_client`（:132-142）包进 try/except（失败时返回 None，哨兵由 :115 清理），但 `ssh.invoke_shell`（:144）、`channel.setblocking`（:145）、`ConsoleSession(...)`（:147）、`start_reader()`（:148）均无保护。上述任一步抛异常（典型: 远端 MaxSessions/MaxStartups 耗尽导致的 paramiko SSHException）时异常直接穿透 `get_or_create`——清理分支 :115 只在 `_create` 返回 None 时执行，而 `_purge_stale`（:55）与 `_evict_one_locked`（:67）都显式跳过 `_CREATING` 哨兵。
- 影响: 该哨兵永久驻留：此后同一主机的所有 `get_or_create` 在 :91 命中哨兵、等满 20s 超时（:101-107）后返回 (None, False)，`get_session`（:125-126）恒返回 None——该主机控制台在进程重启前永久不可用；同时 :133 已建立的 paramiko 客户端未 close，泄漏一条 TCP + 远端认证会话。异常还会穿透 `websocket_console`（:172 的 asyncio.to_thread 重新抛出），已 accept 的 WS 以非协议方式断开（:163 已 accept）。
- 修复建议: 将 :109 的 `self._create(config)` 调用包进 try/except，失败路径持锁执行 `del self._sessions[key]` 后返回 (None, False)；并在 `_create` 内对 `ssh` 局部变量加 finally，异常/失败时 `ssh.close()`。
- 关联旧审计: 2026-10-15 P1-1（旧审计声称已修复——复核为未修复）

### F-ARCH-02
- 严重度: P1（可造成不可逆的数据损坏：磁盘上的凭据密文被静默销毁）
- 类别: 安全 / 数据损坏
- 位置: backend/config/credentials.py:31-35, 41-45, 59-62；backend/config/remote_client.py:114-118, 156-181
- 失效路径: 加载阶段 `_migrate_legacy_encrypted` 在密钥文件缺失（:31-35）或解密失败（:41-45）时仅记 warning 并返回 `""`，`_load_config` 把这个空串写进内存配置（remote_client.py:114-118）。下次任何一次保存，`_save_config` 的加密循环 `if isinstance(value, str) and value:`（:164）跳过空串，空字符串原样进入 `config_dict` 并经 `os.replace`（:181）原子覆盖磁盘上原有的 `enc:...` 密文。更糟的是 `_fernet` 在密钥文件缺失时会静默生成新密钥（credentials.py:59-62）——之后的保存会用一把与原密文不匹配的新密钥加密，而原密文已在同一次保存中被销毁。
- 影响: `data/.secret_key` 暂时不可用（备份恢复、权限修复、磁盘故障、误删）这一单一事件，就把"重新放回密钥文件即可恢复"的可用状态变成"ssh_password / bmc_password / api_key / hf_token 四个凭据全部丢失、只能人工重设"的不可恢复状态；用户只看到一条日志 warning，UI 无任何提示（API 回显层对空凭据不做区分）。
- 修复建议: 加载侧 fail-closed——存在 `enc:` 前缀值但无法解密时，不静默替换为空串，而是让 remote 模式初始化失败并给出明确错误（或至少把该配置标记为 degraded 并在 API 层显式回传）；保存侧——`_save_config` 对比磁盘原始 JSON，若某凭据字段磁盘为 `enc:*` 而内存为空串，拒绝本次保存（raise），防止密文被空串覆盖。
- 关联旧审计: 2026-10-15 P2-1（旧审计声称已修复——复核为未修复，且危害被低估：不止内存清空，密文落盘覆盖是同一条链上的二次损坏）

### F-ARCH-03
- 严重度: P2（契约破坏：把失败报成成功）
- 类别: 契约 / 状态判定
- 位置: backend/service/model_download_status.py:181-195, 249-258
- 失效路径: `complete_marker`（快照路径正则，:195）的判定与返回（:249-256 返回 "complete"）发生在 `has_fatal_error` 判定（:258）之前。只要同一份日志里同时出现快照路径行与致命错误行（如 `hf` 在解析文件列表阶段已写出 snapshots 路径、随后网络/鉴权失败；或失败重试复用/追加同一日志文件），状态即被报为 "complete"，致命错误被完全掩盖。
- 影响: UI 显示"下载完成"，用户基于不完整的模型路径执行启动，后续启动失败且原因被前向掩盖（用户会去查"为什么模型起不来"而不是"下载没成功"）。
- 修复建议: 调整判定优先级：`has_fatal_error` 先于 `complete_marker` 判定（fatal 优先）；或要求 complete marker 出现在日志中最后一个 fatal marker 之后才采信。
- 关联旧审计: 2026-10-15 P2-2（旧审计声称已修复——复核为未修复，判定顺序原样保留）

### F-ARCH-04
- 严重度: P2（B1 威胁模型下可触发的容器 OOM）
- 类别: 安全 / 资源耗尽
- 位置: backend/middleware.py:150-168
- 攻击场景: `body_size_gate_middleware` 只检查 `Content-Length` 头；chunked transfer 请求没有 Content-Length，:160 的 `int(... or 0)` 解析为 0，直接放行。下游 FastAPI/Pydantic 仍会把整个 body 缓冲进内存（:150-154 注释自认该限制）。在默认空 API key 配置下（见 ADR-003），LAN 内任意主机发起多 GB 级 chunked JSON POST 即可 OOM 掉整个容器。
- 影响: 服务整体不可用（容器被 OOM killer 杀死或进程崩溃）。
- 修复建议: 门内增加对 `Transfer-Encoding` 头含 `chunked` 的请求直接 413/411 拒绝（或在 ASGI 层对流式 body 做读取上限）。对 B1 威胁模型这是最便宜的补丁。
- 关联旧审计: 2026-10-23 C-1（部分修复：门已存在，chunked 旁路保留，代码注释自认）

### F-ARCH-05
- 严重度: P2（质量：持续做无用功 + 潜在隐私面）
- 类别: 质量 / 死代码
- 位置: backend/middleware.py:170-193（写入点 :192）；backend/service/request_log.py:65；消费方: 无（backend/api/monitor.py 的接入面板走的是 vllm_access_log）
- 失效路径: 全仓 grep 证实 `request_log` 的唯一写入者是 request_log_middleware（:192），没有任何 API 端点读取它——接入情况面板已由 vllm_access_log 接管。该中间件仍在每个非凭据的 /api/v1 POST/PUT/PATCH 上把最多 256KB 的 body 解码、清洗、落进内存+磁盘日志（:177-189）。
- 影响: 每次请求做无消费者的内存分配与 IO；任何未来"读 request_log"的端点会直接把历史请求 body（含任意非凭据字段）暴露给接入面板，形成潜伏隐私面。
- 修复建议: 删除 request_log_middleware 与 service/request_log.py（MVP 取舍：删）；若确有保留意图，必须给出消费端点并在文档中说明其数据可见性。
- 关联旧审计: none（本次新发现）

### F-ARCH-06
- 严重度: P2（时序竞态，窗口约 40s，单操作者场景触发概率中等）
- 类别: 契约 / 并发
- 位置: backend/service/model_lifecycle.py:203-204, 209-223, 234（start）；274-276, 279-288（start 有 `_start_lock`、stop 无锁）
- 失效路径: `_start_model` 在 :203-204 做 409 状态检查后，:209-213 执行有界但可达 `SSH_CMD_TIMEOUT*4`（约 40s）的 SSH 连通性探测，随后 :234 直接转 LOADING 且不复查状态。`start_model` 虽被 `_start_lock` 串行化（:275），但 `stop_model`（:279-288）不持有该锁。交错序列: 用户 A 点启动，:203 检查通过（模型为 STOPPED）→ 40s 探测窗口内用户点停止、`stop_model` 完成 kill 并把状态落回 STOPPED（:310-312）→ 探测返回，start 继续执行 :234 转 LOADING 并下发启动命令——用户刚停掉的模型被一个"在停止之前已经开始"的请求复活。
- 影响: 显式的用户停止操作在 40s 内被无声撤销；若模型为 locked，watchdog 随后接管一个用户以为已停止的进程。
- 修复建议: 在 SSH 探测返回后、:234 转换前重新读取状态，若不再处于 STOPPED/FAILED 则抛 409 中止；并在转 LOADING 前检查 `is_stopping(model_id)`（lifecycle 模块 :39 已有该谓词，stop 路径 :288 已在维护该标志）。
- 关联旧审计: none（本次新发现；窗口由 10-22 BCK-2 的有界探测引入）

### F-ARCH-07
- 严重度: P2（契约破坏：新增写入路径漏掉既有不变量护栏）
- 类别: 契约 / 不变量
- 位置: backend/service/model_watchdog.py:164-230（zombie 分支 :204-229，全函数无 `is_stopping` 引用）；护栏仅存在于 backend/service/model_status_sync.py:142, 171, 186
- 失效路径: "锁定模型手动停止后不自动拉起"这条不变量在 sync 循环的三处崩溃记录点用 `is_stopping` 护栏保证（model_status_sync.py:142/171/186），但 watchdog 的 BCK-1 僵尸分支没有护栏: 手动停止进行中（`_stopping_models` 已置位，:288），vLLM API 进程尚在 teardown（端口仍活、/health 非 2xx——僵尸判定的标准窗口），且崩溃事件在停之前已挂起时，watchdog 进入 :204-229: 判 present=True、engine_healthy=False → force-kill（:225）→ :230 调 `start_model` 重新启动——把用户刚停的模型拉起来。
- 影响: 与 F-ARCH-06 同型用户可见故障（手动停止被自动化撤销），违反 10-22 事故确立的 stop↔auto-restart 不变量；说明护栏是"逐写入点人肉维护"的，新增写入点（BCK-1 分支）漏护栏后无人拦截。
- 修复建议: 在 `_attempt_restart` 入口（或 zombie 分支入口）加 `if _ms.is_stopping(model_id): return`（保留崩溃事件，下一 tick 重试）。
- 关联旧审计: 2026-10-23 A-1（A-1 只给 sync 三处加了护栏；BCK-1 之后引入的 watchdog 僵尸路径是新增写入者，漏护栏）

### F-ARCH-08
- 严重度: P2（质量/规范回归：B6 修复被新代码冲掉，且无强制力）
- 类别: 质量 / 工程门禁
- 位置（wc -l @ fff7c4c，9 个文件超 300 行门禁）:
  - backend/service/vllm_access_log.py: 389
  - backend/service/deployment_task_manager.py: 376
  - backend/service/model_watchdog.py: 361
  - backend/executor/remote/power_ops.py: 353
  - backend/service/deployment_pipelines_vllm.py: 352
  - backend/api/deployment_routes_env.py: 337
  - backend/service/model_lifecycle.py: 326
  - backend/executor/remote/ssh_probe.py: 314
  - backend/console/session_manager.py: 314
- 失效路径: B6 的 facade 拆分模式真实存在（如 session_manager.py:1-8 的模块头自述"Split per the file-size gate"），但新代码使 9 个文件重新越过 300 行门禁，且仓库内未找到任何 CI/脚本强制该门禁。
- 影响: 门禁形同虚设，文件持续膨胀→单文件认知负担上升→后续拆分成本指数增长；本次审计的行号定位与代码追踪成本已被实际抬高。
- 修复建议: 按既有 facade + re-export 模式重新拆分 9 个文件；在 deploy verify（tools/server_deploy.py 或 CI）中加一个 10 行脚本：`find backend -name '*.py' | xargs wc -l | awk '$1>300{exit 1}'`，超限即失败。
- 关联旧审计: 2026-10-16 B6（部分修复：拆分模式落地但无强制力，新增代码已回归）

### F-ARCH-09
- 严重度: P2（架构：分层方向被反向边破坏 + 同名模块漂移风险）
- 类别: 架构 / 依赖方向
- 位置:
  - backend/ws/hardware_broadcaster.py:9, 39（`from ..api.hardware import get_gpu_monitor` / `get_cpu_info_local, get_disk_info_local, get_memory_info_local`——ws 层 import api 层）
  - backend/config/connection_probes.py:134（`from ..executor.remote_executor import get_remote_executor`——config 层 function-level lazy import executor 层，注释自认用于破环）
  - backend/api/deployment_common.py（160 行: 端点缓存/HTTP 语义）与 backend/service/deployment_common.py（165 行: URL_RE / INFLIGHT_DOMAINS / tail_offset 词汇表）——同名不同职责
- 失效路径: 约定方向是 api→service→executor→config 只向下。两处反向边目前都是单函数 getter、无环，但 ws 层对 api 层的耦合意味着 api.hardware 的任何重构（签名/拆分/移除）会静默击穿 ws 广播层（编译期无警告，运行到才炸）；两个同名 `deployment_common` 则让新贡献者极容易 import 错文件（两个文件都不长，肉眼难分辨职责边界）。
- 影响: 分层纪律逐次被侵蚀（本次已发现 2 条反向边 + 1 组同名冲突），未来每多一条反向边，重构与认知成本再上一个台阶。
- 修复建议: 把 `get_gpu_monitor` 与三个 local-info getter 下沉到共享 service 模块（或构造器注入 broadcaster）；connection_probes 的 executor 依赖改为组合期注入（main.py 装配时传入 callable）；重命名 api 侧文件（如 `api/deployment_cache.py`）。
- 关联旧审计: none（本次新发现；分层规则来自 B6 时期目录组织约定）

### F-ARCH-10
- 严重度: P2（潜伏安全面：脱敏覆盖范围窄）
- 类别: 安全 / 日志脱敏
- 位置: backend/middleware.py:32（`_API_KEY_QUERY_RE = re.compile(r"(api_key=|ticket=)[^&\s\"']+")`），:34-43
- 失效路径: 脱敏过滤器只重写日志参数中字面 `api_key=` / `ticket=` 两种 query 形态。其它形态不被覆盖: `apikey=`、`x-api-key` 形式（连字符/大小写变体）、以 JSON 字段形式出现的 `"api_key": "..."`（如未来任何端点把完整请求体打进日志）、form-encoded 的 `x-api-key`。当前两条凭据 body 路径已被排除出 request_log（:134），所以现状无直接泄漏——但这是"靠别处正确"换来的安全，不是脱敏层自身正确。
- 影响: 任何未来在日志中拼接完整 URL/请求体的新代码路径，都会让 key 以未脱敏形态进入 uvicorn access log 与日志文件；B1 模型下风险有界，但一旦日志外发（ELK/文件收集）即成真实泄漏。
- 修复建议: 把正则扩为大小写不敏感、覆盖 `api[_-]?key` / `apikey` / `ticket` 及 JSON 引号字段形态；或在脱敏层对已知凭据端点直接输出固定掩码，不依赖字符串形态匹配。
- 关联旧审计: 2026-10-20 P2-12（脱敏已接入全部 handler——接线正确，覆盖面窄是既有设计限制，本次重新确认）

### F-ARCH-11
- 严重度: P2（配置错误即全站 500，且报错信息不直观）
- 类别: 健壮性 / 配置
- 位置: backend/middleware.py:211（`hmac.compare_digest(provided, settings.API_KEY)`）；key 来源 backend/config/settings.py（env）
- 失效路径: 两个 `str` 参数的 `hmac.compare_digest` 要求双方均为纯 ASCII；若运维在 env 里配了一个含非 ASCII 字符的 API_KEY（输入法误入中文等），每个进入 :211 的请求都会抛 TypeError（"Non-ASCII characters are not allowed"），经 unhandled exception handler（main.py:191）变成 401 之后的 500——响应体只有通用 "Internal server error"，诊断线索丢失。
- 影响: 一个配置笔误导致全部 /api/* 端点 500（整个面板不可用），且从响应看不出根因。
- 修复建议: 启动时对 `API_KEY` 做 ASCII-only 校验并显式报错退出（fail-fast）；或 compare 前把双方 `encode("utf-8")` 成 bytes 再 `hmac.compare_digest`。
- 关联旧审计: none（本次新发现）

## 旧审计声称复核

判定口径: 已修复 = 修复代码在基线 commit 上逐行复核在位；部分修复 = 方向正确但存在残留缺口；未修复 = 旧审计描述的缺陷原样保留。

| 旧审计项 | 原声称 | 现状 (file:line @ fff7c4c) | 判定 |
|---|---|---|---|
| 2026-10-15 P1-1 | 控制台 _CREATING 哨兵泄漏已修 | 哨兵写入 :100 后异常路径不经过清理分支 :115（console/session_manager.py:100, 109, 131-150） | 未修复 → F-ARCH-01 |
| 2026-10-15 P2-1 | 凭据静默清空已修 | 密钥缺失/解密失败仍返回 ""（config/credentials.py:31-35, 41-45），空串保存覆盖磁盘密文（config/remote_client.py:164, 181） | 未修复 → F-ARCH-02 |
| 2026-10-15 P2-2 | 下载状态判定顺序已修 | complete 仍在 fatal error 之前判定（service/model_download_status.py:249-258） | 未修复 → F-ARCH-03 |
| 2026-10-16 B1 | 空 API key / 0.0.0.0 为威胁模型裁决（xfail 锁定） | settings 默认未变（config/settings.py; middleware.py:196-197 空 key 时 `_auth_enabled()` 为 False） | 用户裁决维持（见 ADR-003） |
| 2026-10-16 B2 | WS 一次性票证 | 256-bit 熵（:37）、60s TTL（:14）、单次消费 pop（:44）、4096 上限（:15, :35-36）、monotonic 时钟（:28, :38, :45）全在位；两个 WS 入口均校验票证（hardware_broadcaster.py:147, session_manager.py:160） | 已修复 |
| 2026-10-16 B3 | install-status 路径白名单 | 双层 fullmatch 白名单在位（api/models.py:237; executor/remote/cli_ops.py:56-59） | 已修复 |
| 2026-10-16 B6 | 文件尺寸门禁拆分 | facade 拆分模式在位（如 session_manager.py:1-8），但 9 文件重新超限、无 CI 强制 | 部分修复 → F-ARCH-08 |
| 2026-10-17 P2-1 | 静默启动失败后 watchdog re-arm | 在位（service/model_lifecycle.py:190-195 `_watchdog_on_crash` 重挂） | 已修复 |
| 2026-10-20 P2-1 | 凭据 body 不进接入日志 | 两条凭据路径排除在位（middleware.py:134） | 已修复 |
| 2026-10-20 P2-2 | 指标标签基数爆炸 | 未匹配 /api、/assets 路径按顶层段分桶在位（middleware.py:84-97） | 已修复 |
| 2026-10-20 P2-12 | 根 handler 脱敏接入 | middleware 侧（middleware.py:50-54）与 uvicorn log_config 侧（main.py:188-193）双处在位 | 已修复 |
| 2026-10-20 P3-13 | CORS 开发 origin 清理 | 默认仅 localhost:5174（main.py:98-101），CORS_ALL 为显式 opt-in 且关闭 credentials + 警告（:102-112） | 已修复 |
| 2026-10-22 BCK-1 | vLLM 僵尸态检测 | sync 侧 /health 引擎探测在位（service/model_status_sync.py:40-56, 112-119）；watchdog 僵尸分支 force-kill+重启在位（service/model_watchdog.py:204-229） | 已修复（新路径缺 is_stopping 护栏 → F-ARCH-07） |
| 2026-10-22 BCK-2 | 启动路径 SSH 探测有界 | `asyncio.wait_for(..., timeout=SSH_CMD_TIMEOUT*4)` 在位（service/model_lifecycle.py:209-223） | 已修复 |
| 2026-10-22 BCK-5 | 停止标志覆盖整个停止窗口 | `_stopping_models.add` 在 kill 前（:288）、finally `discard`（:320-321）在位 | 已修复 |
| 2026-10-22 C-4 | launch-config 文件权限加固 | 目录 700 / 文件 600 在位（config/model_launch_config.py:201, 244），内容仍为明文 JSON | 部分修复 |
| 2026-10-22 SEC-1 | 接入日志 body 上限 | 256KB 上限 + 超限时不读 body 只在位（middleware.py:140, 185-189） | 已修复 |
| 2026-10-22 SEC-2 | launch-config body 不进接入日志 | 路径排除在位（middleware.py:131-134） | 已修复 |
| 2026-10-22 SEC-3 | docs/OpenAPI 端点关闭 | `docs_url=None, redoc_url=None, openapi_url=None` 在位（main.py:79-80） | 已修复 |
| 2026-10-22 REM-1 | paramiko known_hosts 锁范围 | `load_host_keys` 在窄锁内（executor/remote/ssh.py:99），握手在锁外 | 已修复 |
| 2026-10-22 INF-3 | /health 就绪探针 | static index 与 data 目录可写性检查在位，降级返回 503（main.py:128-155） | 已修复 |
| 2026-10-23 A-1 | sync 崩溃记录点 is_stopping 护栏 | 三处护栏在位（service/model_status_sync.py:142, 171, 186） | 已修复 |
| 2026-10-23 A-2 | watchdog 已排程重启任务可取消 | `_restart_tasks` 映射 + cancel 在位（service/model_watchdog.py:69, 77, 121-125） | 已修复 |
| 2026-10-23 A-6 | 停止验证语义（delivered kill 超时不保留旧状态） | 在位（service/model_lifecycle.py:302-317，含 `_watchdog_clear`） | 已修复 |
| 2026-10-23 A-7 | watchdog tick/loop 异常兜底 | tick 与 loop 双层 try/except 在位，不吞 CancelledError（service/model_watchdog.py:294-311） | 已修复 |
| 2026-10-23 A-8 | access log 停止轮询线程 join | `t.join(timeout=20)` 在位（service/vllm_access_log.py:278） | 已修复 |
| 2026-10-23 B-1 | 部署管道停止窗口 | `begin/end_deployment_stop_window` 定义在位（service/model_lifecycle.py:44-78），部署管道接线在位（service/deployment_task_manager.py:160, 187） | 已修复 |
| 2026-10-23 B-2 | INFLIGHT_DOMAINS | 在位（service/deployment_common.py:87-101） | 已修复 |
| 2026-10-23 C-1 | body 尺寸门 | 门在位（middleware.py:155-168）但 chunked 请求绕过（:160 `or 0`） | 部分修复 → F-ARCH-04 |
| 2026-10-23 C-5 | WS 原始帧 64KB 上限 | 常量与原始帧读取上限在位（ws/hardware_broadcaster.py:136; console/session_manager.py:222-247） | 已修复 |
| 2026-10-23 P1-2 | claim-before-await + 409 区分 LOADING/RUNNING | `_inflight.add` 在首个 await 前（service/model_watchdog.py:183-188），409 区分在位（:240-253） | 已修复 |
| 2026-10-23 REM-10 | Dockerfile HEALTHCHECK 带 X-API-Key | HEALTHCHECK CMD 携带 `X-API-Key` 头在位（Dockerfile:62-63） | 已修复 |

另注（本轮走查中确认在位、未单列旧审计项的安全面）: /metrics 处于 auth 门内（middleware.py:199-203 `_requires_auth` 对 "metrics" 返回 True）；免认证路径仅 SPA 静态资源与 /health（_requires_auth 逻辑 :199-203）；StaticFiles 仅挂载 /assets 子目录且 starlette `lookup_path` 的 commonpath 穿越防护覆盖（main.py:163-165）；serve_spa 固定 index.html 路径、无用户输入拼路径（main.py:167-175）；monitor 三件套无轮询线程静默死亡路径（gpu_monitor 的 _run 异常兜底、model_monitor 为按需 async、vllm_metrics 为纯解析器）；凭据 API 回显全字段掩码（api/server_config.py 的 `_mask_credentials` 与 mask 回显保护）。

## 架构弱点 ADR（MADR 简表）

### ADR-001: 状态机转移表仅顾问式（advisory），不拦截非法转移
- Status: Accepted（历史裁决 QE-14 维持）
- Background: 10-17 事故后评估，硬拦截会与 sync/watchdog/手动路径的合法非常规转移（如崩溃降级、锁定的跨状态恢复）冲突；当前 `validate_transition` 对非法转移只记 warning（controller/state_machine.py:17-32 转移表, :159-164 注释 "allowed by design, see QE-14"）。
- Decision: 保持顾问式；真实不变量（"手动停止的锁定模型不被自动拉起"、"手动停止清除崩溃历史"等）由 service 层逐写入点护栏承担（model_status_sync.py:142/171/186、model_watchdog.py:240-253、model_lifecycle.py:317 等）。
- Consequences: 正面——无误拦风险、MVP 不过度设计；负面——每个新状态写入者必须人肉记住全部护栏，漏一处即事故。10-17、10-22 stop↔restart 循环、10-23 A-1、以及本次 F-ARCH-07（BCK-1 新分支漏护栏）是同一失效模式的四次发作，趋势向上。升级路径: 若第 5 次发作，改为集中式 transition guard（所有 update_model_status 调用经唯一入口校验+登记意图）。

### ADR-002: watchdog 熔断/崩溃历史全内存，不持久化
- Status: Accepted
- Background: `_suspended`/`_inflight`/崩溃计数为模块级 dict（service/model_watchdog.py:69 等）；面板重启时 `_load_state` 强制 RUNNING/LOADING 归位 STOPPED（controller/state_machine.py:51-91）。
- Decision: 熔断计数不落盘，面板重启即清零。
- Consequences: 正面——无持久化状态一致性问题，实现最简；负面——一个持续 flapping 的模型每次面板重启都重获完整重启预算（3 次快速重启白获机会）。B1 单操作者模型下可接受（操作者盯着控制台），多操作者/无人值守场景需重新评估。

### ADR-003: 可选单 API key + 默认空 auth（B1 用户裁决）
- Status: Accepted（用户裁决，xfail 测试锁定）
- Background: 用户裁决本项目为可信内网场景：默认 0.0.0.0 监听（config/settings.py）、允许空 API key；`_auth_enabled()` 空 key 返回 False（middleware.py:196-197），WS 票证校验空 key 时直接放行（:218-219）。
- Decision: 单一可选 key 作为唯一信任边界；边界内做纵深加固（body 门 C-1、WS 帧上限 C-5、日志脱敏 P2-12、指标基数 P2-2），不引入多用户/角色模型。
- Consequences: 正面——零配置部署、与单操作者场景匹配；负面——LAN 边界被突破即全部 /api/*、/metrics、WS 暴露，且空 key 下 F-ARCH-04 类资源耗尽攻击无鉴权门槛；CORS_ALL opt-in（main.py:102-107）会进一步扩大暴露面。重新评估触发条件: 部署目标变为不可信网络，或出现第二个操作者。

（完）
