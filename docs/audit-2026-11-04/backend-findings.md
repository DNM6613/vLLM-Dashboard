# vLLM-Dashboard 后端代码级漏洞走查报告

- **审计角色**：后端专家（红队视角，纯静态对抗审核，非开发任务）
- **审计日期**：2026-11-04
- **基线 commit**：`fff7c4c`
- **审计范围**：`backend/` 全部 77 个 .py 文件（12,432 行），覆盖 9 项审计面：SSH 命令注入、路径穿越、并发竞态、资源泄漏、错误吞噬、输入校验、SSRF、console 会话生命周期、旧审计声称复核
- **方法**：逐文件静态阅读 + 调用链回溯 + 对 7 篇旧审计文档（2026-10-15/10-16/10-17/10-20/10-22/10-23 + 11-03 事故复盘）的声称逐条对照当前代码复核。未启动服务、未发外网请求、未 SSH 目标主机。
- **严重度定义**：P0 = 可直接利用安全漏洞 / 数据损坏 / 服务整体不可用；P1 = 高概率健壮性缺陷 / 契约破坏；P2 = 质量 / 小问题 / 加固不一致
- **威胁模型（沿用已裁决）**：可信内网；允许空 API key（B1 裁决）→ 能触达 5174 端口的攻击者已是同类可信用户，"加固不一致"类问题定 P2

## 1. 摘要

| 统计 | P0 | P1 | P2 | 合计 |
|------|----|----|----|------|
| 发现 | 0 | 0 | 5 | 5 |

**核心结论**：后端不存在可利用的注入、越权或数据损坏路径。全部 SSH 命令执行调用点（67 处）中，用户可控变量均经 shlex.quote、字符集白名单或入口严格正则 fullmatch 处理，凭据一律走 channel stdin 不上命令行。主要问题集中在"失败被当成功"的验证缺陷（F-BE-01/03，即 11-03 空转事故的同族失效模式）和一条凭据可恢复态变永久丢失的链路（F-BE-02），以及 console 会话创建异常窄路径的状态泄漏（F-BE-04）。旧审计 7 篇文档的修复声称整体可信，但 10-15 的 P1-1 仅部分修复、P2-1/P2-2 完全未修复。

## 2. Findings

### F-BE-01（P2）模型下载"完成标记优先于致命错误"——失败报成功

- **位置**：`backend/service/model_download_status.py:195`（complete_marker 判定）、`:249-256`（进程退出分支先返回 complete）、`:258-259`（has_fatal_error 后判）
- **问题**：hf 下载日志中 snapshot 路径行（`/models--xxx/snapshots/xxx`）在部分文件下载后即被打印，致命错误（`OSError` / `ConnectionError` / `401 Access denied` 等）可能发生在其后。状态判定顺序为：

  ```python
  # :195
  complete_marker = bool(re.search(r'/models--[\w.()-]+/snapshots/[\w]+', log_content))
  # :249（进程已退出分支）
  if complete_marker:
      ... return "complete"
  # :258
  if has_fatal_error:
      ... return "failed"
  ```

  完成判定先于致命错误判定，一旦两者同时为真，用户收到的是"下载完成"。
- **触发场景**：大模型下载到中途发生磁盘满 / 网络中断 / gated 仓库 token 中途失效 → hf 进程退出 → 状态接口返回 complete → 前端显示成功 → 用户用部分模型文件启动 vLLM，加载失败且难以归因。
- **影响**：失败被报成功（与 11-03 空转事故同一失效模式：任务"成功"无产物实测验证）。无安全影响，属契约完整性问题。
- **修复建议**：把致命错误扫描提到完成标记之前（即 10-15 P2-2 的原修复建议，未执行）；或要求 complete 需同时满足"进程退出码 0 + 无致命模式 + 完成标记"。
- **关联旧审计**：CODE_REVIEW_2026-10-15.md P2-2（声称的修复建议未落地，缺陷原样保留）

### F-BE-02（P2）Fernet 解密失败返回空串 → 任意保存覆盖磁盘密文，凭据永久丢失

- **位置**：`backend/config/credentials.py:27-45`（`_migrate_legacy_encrypted` 密钥缺失 :31-35 与解密异常 :41-45 均 `return ""`）；`backend/config/remote_client.py:114-118`（load 时空串载入内存）、`:162-165`（save 时 `if isinstance(value, str) and value:` 空串跳过加密，以 `""` 原样写盘）
- **问题**：完整破坏链：
  1. Fernet 密钥文件丢失或变更（重新部署 / 备份恢复 / 容器重建）；
  2. 进程加载配置：磁盘上的 `enc:` 密文解密失败 → 内存中该字段变为 `""`；
  3. 用户随后保存**任意**服务器配置（哪怕只改端口）→ save 路径对空串不加密、直接以 `""` 写盘，**覆盖原有 `enc:` 密文**；
  4. 原密文从磁盘销毁——原本"密钥找回即可恢复"的状态退化为永久丢失。
- **触发场景**：上述密钥丢失后执行一次任意保存操作即触发；无外部攻击者参与，属运维事故放大器。
- **影响**：不可逆数据损坏（凭据永久丢失）+ 后续 SSH 连接全部失败且原因不可见（用户以为只是配置改了）。
- **修复建议**：解密失败时保留原始 `enc:` 密文于内存（不转空串），save 时增加"密文保留"守卫——内存值为空且磁盘值为合法 `enc:` 密文则拒绝覆盖、仅当用户显式填写新值才加密写入。这正是 10-15 P2-1 的原修复建议，未执行。
- **关联旧审计**：CODE_REVIEW_2026-10-15.md P2-1（声称的修复建议未落地，缺陷原样保留）

### F-BE-03（P2）部署验证步骤不断言"实测版本 == 请求版本"——11-03 教训残留（两处）

- **位置 1**：`backend/service/deployment_pipelines_vllm.py:287-303`（`_run_vllm` step 3）
  ```python
  m = re.search(r"(\d+\.\d+\.\d+)", stdout)
  if not verify.get("success") or not m:
      raise DeploymentError(...)
  version = m.group(1)
  _ds.deployment_state.set_snapshot("vllm", version=version, ...)
  ```
  任意合法版本号即通过并写入快照，**从不与请求版本（:89 构建的 `spec = f"vllm=={version}"`，入口 `VLLM_VER_RE` 校验）比对**。
- **位置 2**：`backend/service/deployment_pipelines_env.py:167-179`（`_run_cuda` step 3）：`found in ("", "NO_NVCC")` 只断言 nvcc 存在，不断言 `found == version`；:177 直接把实测 `found` 写入 cuda 快照。
- **同族对照（证明代码库自身标准）**：`backend/service/deployment_pipelines_vllm.py:344`（`_run_rollback_vllm` step 2）有严格断言 `if not verify.get("success") or target_version not in stdout: raise`。
- **触发场景**：用户指定 `vllm==0.33.0`，但 venv 处于破损/残留态（如旧 0.32.0 仍 importable、镜像源缓存陈旧），install 步骤"成功"退出 → step 3 打印 0.32.0 → 正则命中 → 任务报 success，快照记录 0.32.0 为"部署成功"。CUDA 同理：仓库实际装回的 toolkit 与请求版本不一致时静默记录。
- **影响**：破坏"成功必须版本实测"的交付契约（2026-11-03 三连 no-op 的直接教训）；快照 / history / rollback 基线被错误版本污染，后续回滚与状态展示全部失真。
- **修复建议**：step 3 增加 `m.group(1) == requested_version`（vllm）与 `found` 匹配请求版本（cuda）的严格断言，与 :344 同款写法；不匹配即 raise，让失败显性化。
- **关联旧审计**：2026-11-03 事故复盘的修复（`--upgrade-package vllm` 于 :89/:100、`--index-strategy unsafe-best-match` 于 :144/:153）**已在位**，消除了"未钉版本"场景；本条是钉住版本场景下验证步骤的残留缺口。

### F-BE-04（P2）console 会话创建异常窄路径：_CREATING 哨兵 + SSH 连接永久泄漏

- **位置**：`backend/console/session_manager.py:100`（哨兵设置）、`:109`（`_create` 调用无 try）、`:115`（清理仅当 `_create` 正常返回 None 可达）、`:130-150`（`_create` 仅 catch `build_ssh_client` :131-142；`invoke_shell` :144 / `setblocking` :145 / `ConsoleSession(...)` :147 / `start_reader()` :148 在 try 之外）、`:172`（`websocket_console` 调用点无 try）、`:51-60`（`_purge_stale` 显式跳过 `_CREATING`）、`:67-68`（`_evict_one_locked` 显式跳过 `_CREATING`）
- **问题**：10-15 P1-1 的修复覆盖了最常见的 `build_ssh_client` 失败路径，但其后四个调用仍裸露。SSH 认证成功但 shell 分配失败（paramiko.SSHException、MaxSessions 用尽、资源耗尽）时异常自 :144 起向上传播 → :109 无 try → :172 无 try → handler 异常终止。后果：
  1. 该主机的 `_CREATING` 哨兵永不清除（purge 与 evict 都显式跳过哨兵，无任何其他路径替换它）→ 之后所有连接等待 `CREATE_WAIT_TIMEOUT` 后返回 "Failed to connect to SSH"，**直至 dashboard 进程重启**；
  2. :132 创建的 paramiko client 未 close（SSH 连接泄漏）；
  3. 哨兵永久占用 `_MAX_SESSIONS=5` 的一个槽位（len 计数含哨兵，:97）。
- **触发场景**：SSH 服务端接受认证后拒绝/失败分配会话——瞬态低频事件，但一旦发生即为该主机控制台的永久 DoS（功能级，非安全级）。
- **影响**：单功能（远程 console）不可用 + 1 条连接泄漏 + 1 槽位泄漏。无数据、无安全影响。
- **修复建议**：`_create` 整体 try/except，异常时 close 已创建的 ssh 并返回 None（与 :131-142 现有处理对齐）；或 `get_or_create` 对 :109 加 try/finally 异常清理哨兵。
- **关联旧审计**：CODE_REVIEW_2026-10-15.md P1-1（**部分修复**：常见路径已修，窄路径残留）

### F-BE-05（P2）mirror 字段缺保留地址检查 + 版本探针跟随重定向——SSRF 加固缺口

- **位置**：`backend/service/deployment_common.py:71-75`（`URL_RE` 仅格式校验：`^https?://[\w.\-]+(?::\d+)?(?:/[\w.\-~]+)*/?(\?[^\s]*)?$`，host 段允许 IP 字面量，**无保留地址检查**）；`backend/api/deployment_routes_tasks.py:83-92`（mirror 写入端点，:90 仅 URL_RE 校验后 :92 写入状态）；`backend/api/deployment_routes_env.py:291`（读状态触发探针）；`backend/service/deployment_version_probe.py:147-153`（`_pypi_json_url`：mirror 以 `/simple` 结尾时派生 `{base}/pypi/vllm/json`）、`:175`（**由 dashboard 主机**发起 `httpx.get(url, timeout=15, follow_redirects=True)`）
- **对照（加固不一致证据）**：`backend/config/server_config.py:18` `_check_reserved_ipv4` 对 `host` / `bmc_host` 拒绝 0.x / 127.x / 169.254.x / 224+（:130、:148 调用）；同类的"会被服务端请求的地址"——mirror——没有同等检查。
- **触发场景**：能触达 dashboard API 的请求方 POST 状态 `mirrors.pypi = "http://169.254.169.254/simple"` → 过 URL_RE → 任意 GET /deployment/vllm → 探针派生 `http://169.254.169.254/pypi/vllm/json` → dashboard 主机向云元数据端点发出 GET。`follow_redirects=True` 使攻击者可控的 mirror 主机（DNS/反代）可把 dashboard 重定向到任意内网 http 端点。
- **影响**：SSRF 探测能力（内网可达性 + 15s 超时差计时预言机 + 元数据端点访问）。数据外泄面受限：响应须可解析为含 `releases` 结构的 JSON 才被采纳，否则丢弃。按已裁决威胁模型（可信内网、API 可达者即同类可信用户），定 P2 加固不一致，非新攻击类。
- **修复建议**：mirror 校验解析 host 后套用与 `_check_reserved_ipv4` 相同的保留段拒绝（至少 169.254/127/0/224+；私有段策略与威胁模型裁决对齐）；或 `_pypi_json_url` 仅对已知公共镜像域名派生；探针请求关闭 `follow_redirects`。
- **关联旧审计**：新发现。2026-10-22 REM-10 的 URL_RE `[^\s]` 修复在位，但当时范围未含保留地址。

## 3. 九项走查覆盖总表

| # | 审计项 | 结论 |
|---|--------|------|
| 1 | SSH 命令注入 | **无可利用注入**。67 处执行调用点全量核验（清单见 §4）：用户可控变量全部 shlex.quote / 字符集白名单 / 入口严格 fullmatch；凭据走 stdin 不上命令行；grep 类命令用 sentinel 防自匹配 |
| 2 | 路径穿越 | 在位。`has_parent_path_segment` + 字符集白名单（api/models.py:127/:134/:198/:206）+ home 包含校验（model_ops.py:60-75）+ 删除链路三层 `_assert_deletable`（model_catalog.py:139-159）+ launch config 目录 0700/文件 0600（model_launch_config.py:201/:244） |
| 3 | 并发竞态 | 在位。原子 claim（锁内 check+create）、INFLIGHT_DOMAINS 互斥域（driver×cuda / vllm×rollback_vllm / reboot 单向）、`_TtlCache` 单飞 + 负面 TTL、BCK-4 同命令查重（model_ops.py:124-131）。残留：F-BE-04（异常窄路径） |
| 4 | 资源泄漏 | 在位。执行层读端墙钟 `_read_and_wait_bounded` + daemon 线程 join deadline（remote_executor.py:188-189），超时 raise TimeoutError 并关 channel；探针墙钟 504（probe_in_thread）；A-8 `stop_polling` join(timeout=20)（vllm_access_log.py:270-278）；console 上限 5 + 驱逐。残留：F-BE-04 单连接泄漏 |
| 5 | 错误吞噬 | **3 处发现**：F-BE-01（下载完成/失败优先级）、F-BE-03×2（部署验证不断言版本）。其余严格：rollback 严格断言（vllm.py:344）、P3-2 `vdb_ec` 重显（env.py:124-131）、删除 REMAINS 复核（model_catalog.py:167-177）、run_long 退出码文件轮询 |
| 6 | 输入校验 | 在位。API 层 Query 长度门（models.py:37-40）、字符集白名单、bool 显式解析（deployment_routes_tasks.py:99-107，防 `bool("false")` 陷阱）、extra_headers 键值白名单（server_config.py）、保留 IP 检查（host/bmc_host）、chat 严格 schema（roles/20 条/8KB/max_tokens 排除 bool） |
| 7 | SSRF | **F-BE-05**（mirror 无保留地址检查 + 探针 follow_redirects） |
| 8 | console 会话生命周期 | 哨兵常见路径已修（10-15 P1-1）、raw frame 64KB 限制在位（:227-247）、驱逐不杀 active WS（:60-74）、ticket 单次消费 + TTL 60s + 上限 4096（ws/ticket.py）。残留：F-BE-04 窄路径 |
| 9 | 旧审计声称复核 | 7 篇逐条复核，结果见 §5。总体可信；10-15 三项中一项部分修复、两项未修复 |

## 4. SSH 命令注入调用点全量清单

执行链：`ctx.exec/run_long`（管线）→ `TaskContext.sudo/exec`（deployment_task_ctx.py:123/:143-144 sudo 包装）→ `RemoteExecutor.execute`（remote_executor.py:217-221）→ `_exec_remote`（:125，paramiko `exec_command` :168/:177，读端墙钟 :188-189）；executor mixin 直接 `self.execute(...)`；`ssh_probe.py:120` 为唯一裸 paramiko 路径（静态命令）。

**A. 部署管线（17 处，deployment_pipelines_env.py / deployment_pipelines_vllm.py）**

| 位置 | 命令 | 可变变量来源 | 判定 |
|------|------|--------------|------|
| env.py:61 | nvidia-* purge | 静态串 | 安全 |
| env.py:67 | `apt-get install {package}` | 入口 `DRIVER_PKG_RE` fullmatch（deployment_entry.py:82）+ 远程 apt 列表实存校验（:87-94） | 白名单 |
| env.py:78 | 自愈重装 `{previous}` | deployment_state 快照 ← dpkg 查询输出（deployment_entry.py:91-97）；内部来源、未 quote（可信单机宿主，已记录） | 内部来源 |
| env.py:162 | repo 脚本 `VER={version}` | 入口 `CUDA_VER_RE` fullmatch（deployment_entry.py:127，`^\d{1,2}\.\d{1,2}$`） | 白名单 |
| env.py:164 | `apt-get install {pkg}` | `pkg = f"cuda-toolkit-{version.replace('.','-')}"` 由已校验版本派生 | 白名单 |
| env.py:166 | `_build_cuda_env_script(task.id)` | task.id = `dep_{ts}_{token_hex(4)}`（deployment_task_manager.py:114，仅 `[A-Za-z0-9_]`） | 内部生成 |
| env.py:171 | `CUDA_VERSION_PROBE` | 静态常量 | 安全 |
| vllm.py:257 | `vllm download-kernels` | venv_path：`_validate_venv_name`/VENV_NAME_RE | 白名单 |
| vllm.py:265 | `_kernel_mirror_fallback_cmd(venv_path)` | 同上 | 白名单 |
| vllm.py:284 | uv venv / python 下载 prepare | venv+py：VENV_NAME_RE / PY_VER_RE（deployment_entry.py:157/:161）；mirror：URL_RE | 白名单 |
| vllm.py:286 | `pip/uv install {spec}` | spec：VLLM_VER_RE；mirror：URL_RE；upgrade_flag：固定串（:100） | 白名单 |
| vllm.py:288 | verify `vllm --version` | venv_path | 白名单 |
| vllm.py:311 | systemd service 脚本 | venv / model 参数：config 与 launch config 已校验 | 白名单 |
| vllm.py:335 | rollback `vllm=={target_version}` | target：快照记录值白名单（rollback 入口校验） | 白名单 |
| vllm.py:338 | rollback verify | venv_path | 白名单 |

**B. Executor mixin（38 处）**

| 模块 | 位置 | 判定依据 |
|------|------|----------|
| cli_ops.py | :19 :44 :61 :72 :76 :85 :89 :108 :112 :134（10 处） | `tool` 白名单仅 "hf"（:31/:59）；`log_file` 严格 fullmatch `/tmp/cli_install_hf\.log`（:59）后 quote；`settings.PIP_INDEX_URL` / `HF_ENDPOINT` 均 shlex.quote；grep 用 sentinel 防自匹配（:84/:106） |
| deployment_ops.py | :59 :99 :158 :208 :210 :225 :234 :240（8 处） | DRIVER_LIST_CMD / preflight / `dpkg -l` 静态串；sudo probe/reboot 静态串，密码经 stdin（:225/:234） |
| model_ops.py | :64 :139 :196 :226 :249（5 处） | `safe_repo`/`save_path` quote 且 save_path 经 home 包含校验（:60-75）；`tok_file`/`hdr_file` 由 API 白名单（`[\w.\-:@~/]+`，api/models.py:198/:206）repo 派生；hf_token 走 stdin + 0600 临时文件（C-3）；stop 用 sentinel 防自匹配 |
| model_scan_ops.py | :81 :113 :129 :139 :163 :177（6 处） | `model_dir`：`has_parent_path_segment` + `re.fullmatch(r'[\w./\-:@~]*')`（:52-62）；绝对路径分支 quote（:70）；其余各点 model/snapshot 路径全部 quote |
| monitor_ops.py | :112 :130 :198 :248（4 处） | nvidia-smi / sysinfo 静态串 + 已校验 config 的 activate（venv 白名单） |
| process_ops.py | :95（1 处） | stop 命令模板 + 动态 sentinel（`secrets.token_hex(8)`，:93）防自匹配；model_path 来自已校验 launch config |
| power_ops.py | :233 :235 :247 :252（4 处） | `sudo ... poweroff` 静态串，密码经 stdin |

**C. 服务层直接调用（11 处）+ 裸 paramiko（1 处）**

| 位置 | 判定依据 |
|------|----------|
| deployment_entry.py:179 | `CUDA_VERSION_PROBE` 静态常量 |
| deployment_entry.py:255 | 静态探针命令（driver 版本查询） |
| deployment_reattach.py:50 :112 :202 :216 | reattach 探针与 kill 脚本：`PFILE` 经 shlex.quote（:203）；`rm -f` 的 paths 由 task.id 派生（`[A-Za-z0-9_]`，deployment_task_manager.py:114） |
| deployment_task_ctx.py:123 :135 :197 :239 :279 | :135 `sudo -n true` 静态；:197 launch 包装（命令来自已校验管线 + task.id 派生 /tmp 路径 :171-175）；:239 轮询退出码文件（task.id 派生）；:279 `rm -f` 同 :216 判定 |
| ssh_probe.py:120 | SSH 服务自愈探针，静态命令串 |

**注入面残留说明**（不构成发现，仅记录）：env.py:78 的 `previous`（dpkg 输出→状态→回注）与 task.id 派生路径未 quote，均依赖"可信单机宿主 + 内部来源"前提，若未来引入多租户或远程来源写入状态快照，需补 quote。

## 5. 旧审计声称复核表

| 文档 | 条目 | 声称 | 当前代码复核结果 |
|------|------|------|------------------|
| CODE_REVIEW_2026-10-15 | P1-1 | console 会话哨兵泄漏 | **部分修复** → F-BE-04：build_ssh_client 失败已清理（:115），其后 4 个调用裸露 |
| CODE_REVIEW_2026-10-15 | P2-1 | 凭据解密失败→空串覆盖密文 | **未修复** → F-BE-02：credentials.py:41-45 仍 `return ""`，save 无密文保留守卫 |
| CODE_REVIEW_2026-10-15 | P2-2 | 下载完成/致命错误优先级 | **未修复** → F-BE-01：:249 仍先于 :258 |
| audit-report-2026-10-16 | B1 | 空 API key 威胁模型 | 裁决接受（可信内网），加固不一致类定 P2（F-BE-05 按此定级） |
| audit-report-2026-10-16 | B2 | WS ticket 机制 | 在位：单次消费 / TTL 60s / 上限 4096 / `secrets.token_urlsafe(32)`（ws/ticket.py） |
| audit-report-2026-10-16 | B3 | install-status log 路径 | 在位：严格 fullmatch `/tmp/cli_install_hf\.log`（api/models.py:237；cli_ops.py:59 二次校验） |
| 2026-10-17 | P2-1 | watchdog 重启重放时序缺口 | **已修复**：`_attempt_restart` 先 `_check_vllm_present_strict` 远端存在性探针（model_watchdog.py:200）+ BCK-1 僵尸态 force-kill 例外（:204-212），与修复建议选项一一致 |
| 2026-10-20 | P1-1~6 | 并发/超时/限流类 | 后端相关项在位（限流、超时墙钟、任务互斥） |
| 2026-10-20 | P2-1 | 凭据 body 掩码 | 在位：`_CREDENTIAL_BODY_PATHS`（middleware.py:134） |
| 2026-10-20 | P2-2 | 指标路径分桶 | 在位：`_normalize_metric_path` 首段分桶（middleware.py:84-97） |
| 2026-10-20 | P2-3/P2-8/P2-10/P2-11/P2-12 | 广播/超时语义/日志 | 在位：gather 并发广播（hardware_broadcaster.py:107-108）；CHAT_TIMEOUT 帧间隔语义（settings.py）；redact 挂 root+uvirc logger（middleware.py:50-54） |
| 2026-10-20 | P3-1/P3-2 | 下载白名单 / `;` 分隔 ec 重显 | 在位：repo/save_path 白名单（api/models.py:198/:206）；`vdb_ec` 重显（env.py:124-131） |
| 2026-10-20 | P3-3 | launch-config model_id 校验 | 在位（api/models.py:78-81） |
| 2026-10-20 | P3-15/P3-16 | CancelledError 重抛 / 密码换行拒绝 | 在位：model_benchmark.py:218-223；task_ctx.py:157-162 显式 raise |
| 2026-10-22 | BCK-1~9/13 | 健壮性簇 | 在位：BCK-1 僵尸 force-kill（watchdog:204-212）、BCK-4 同命令查重（model_ops.py:124-131）、BCK-6 `asyncio.to_thread`（deployment_routes_env.py:138）、BCK-7 keepalive 5s 墙钟（hardware_broadcaster.py:171-173）、BCK-9 只吞 CancelledError（:119-124）、BCK-13 `stop_start_probes`（main.py:69-70） |
| 2026-10-22 | REM-1/3/4/5/6/7/10/11/12 | 远程执行簇 | 在位：REM-10 URL_RE `[^\s]`（deployment_common.py:71-75）；REM-11 supersede 卡死 driver 任务（deployment_entry.py:77-80） |
| 2026-10-22 | REM-8/9 | （用户裁决保留不修） | 按裁决接受，不再复验 |
| 2026-10-22 | SEC-1/2/3/4 | 安全簇 | 在位：256KB 预览门 + 任务参数长度门（middleware.py:140-145；deployment_routes_tasks.py:77-78）；launch-config 排除 body 掩码（middleware.py:134）；docs/redoc/openapi 全禁（main.py:79-80）；`hmac.compare_digest`（middleware.py:211） |
| 2026-10-22 | INF-3 | health 就绪探针 | 在位（main.py:135-148） |
| 2026-10-23 | A-1~A-8 | 访问日志/轮询簇 | 在位：A-4 `VDB_BYTES=` 原始字节游标（vllm_access_log.py:54-55/:343-350）；A-8 `stop_polling` join(20s)（:270-278）；2026-10-24 offset-1 截断修复（:291-297） |
| 2026-10-23 | B-1~B-6 | 部署互斥/停止窗口 | 在位：B-1 停止窗口、B-2/B-5 INFLIGHT_DOMAINS（deployment_common.py）；B-3 `rm -rf /tmp/vllm-src-vdb` 前置清理（vllm.py:111） |
| 2026-10-23 | C-1/C-3/C-4/C-5/C-6 | 上传/凭据/文件簇 | 在位：C-1 64MB 门（middleware.py:155-168，chunked 绕过为**已文档化残留**，见 advisory）；C-3 token 走 stdin（model_ops.py:105-112/:186-190）；C-4 0700/0600/原子写（model_launch_config.py:201/:244）；C-5 raw frame 64KB（session_manager.py:227-247；hardware_broadcaster.py:158-166）；C-6 Query 长度门（api/models.py:37-40） |
| 2026-11-03 | 升级 no-op 三连 | `--upgrade-package` + `unsafe-best-match` | **部分在位**：flag 修复在位（vllm.py:89/:100/:144/:153），但钉版本场景的验证断言缺失 → F-BE-03 |

## 6. Advisory（不编号，低优先）

1. **chunked 传输绕过 413 门**：middleware.py:155-168 的 64MB Content-Length 门对无 Content-Length 的 chunked 请求不生效；代码注释已将其标记为已文档化残留（10-23 C-1）。建议补流式 body 长度门（逐块累计、超限断连）。
2. **TTL 缓存无过期淘汰**：api/deployment_common.py:61-95 `cached_deployment_read` 过期条目不删除，长期运行 + 多参数组合时内存缓慢增长。建议读取时顺手清理过期键。
3. **console 创建-attach 驱逐竞态**：session_manager.py:172-218，session 创建后至 attach 前若槽位耗尽被驱逐，该 WS 收到一次 "Failed to connect" 后自行重连自愈。无数据影响，低优先。

## 7. 审计边界与残留说明

- 纯静态审核：未启动服务、未构造真实请求、未访问 10.131.1.7 / 10.131.1.9；所有结论基于代码文本与调用链。
- `main.py` / `middleware.py` / `controller/state_machine.py` / `ws/ticket.py` 属架构师主审范围；本审核仅对其后端缺陷面做了交叉验证，未出具架构层结论（重叠发现均已标注归属）。
- 远端命令字符串最终在目标主机以 root/sudo 语义执行——本审核按"命令字符串不可被注入"前提评估（§4 已逐一证明该前提成立）；远程主机本身的配置安全不在本范围。
- 单文件 300 行门禁：backend 无超限文件（facade 拆分模式已落地）。
