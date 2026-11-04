# vLLM-Dashboard 测试套件审计发现（Test Audit Findings）

- 审计日期：2026-11-04
- 审计人：QA 严过关（mvp-dev-expert-team-qa，任务 #4）
- 基线 commit：`fff7c4c`（2026-11-04）
- 审计方式：静态审查为主 + 本地完整运行一次后端 pytest 套件（任务书允许的唯一例外）；未启动 uvicorn、未访问外网、未连接任何真实 SSH 机器（10.131.x 仅以 mock 值出现，且被 tests/__init__.py 的 socket 守卫兜底拦截）
- 范围：审计测试套件本身——攻击面覆盖、反作弊、test_audit_* 名实核对、基础设施、基线、记分卡、旧审计声称复核。代码级漏洞归架构/后端审核（任务 #1/#2），但「该行为是否有测试锁定」始终在本报告回答范围内。

## pytest 基线（实测）

- 命令：`PYTHONDONTWRITEBYTECODE=1 python -m pytest tests -q -p no:cacheprovider`（不产生 pyc/缓存）
- 结果：**1 failed, 587 passed, 2 xfailed, 1 warning in 25.46s**（Python 3.13.14）
- 唯一红灯：`tests/test_deployment_version_detection.py::TestCudaEndpointVersions::test_repo_probe_failure_degrades_to_static_list`
- 确定性复现：单文件双跑（1.88s / 1.85s）同点失败，非 flaky；根因与责任提交见 F-QA-02
- 2 个 xfailed 位于 `tests/test_security_regression.py:266,274`：`xfail(strict=True)` 锁定 B1 威胁模型（可信 LAN 下 `/docs` 与 `/openapi.json` 未配 key 时开放；配 key 后必须在门内——修复 B1 时自动转绿，strict 保证「意外转绿」会失败而非静默通过）。与历次审计基线的 "2 xfailed" 一致。

## 摘要

- 严重度分布：**P0×1，P1×3，P2×4**（共 8 条）
- 反作弊五类检测（删用例/断言下降/skip 静音/硬编码断言/框架篡改）：**全部通过**。0 skip；xfail 仅 2 个且为合法威胁模型锁定；无 tautology；无 mock 架空被测对象。
- test_audit_* 7 个文件名实核对：**全部相符**（逐文件见下表）。
- 一句话结论：这套测试**诚实且有基础**（588 用例、攻击面覆盖广、无一处作弊），但存在**结构性盲区**：P0 级攻击面（远端删除模型）零覆盖；10-15 旧审计确认的两个缺陷（P1-1 哨兵泄漏异常路径、P2-1 凭据解密失败抹除）「查过、没修、也没人写测试」后彻底失传，而套件是绿的；子集验证纪律让一个红灯被忽略了 2 天。「测试通过」不等于「行为正确」在本项目是实证成立的。

## Findings

### F-QA-01（P0，盲区）delete_model 远端 rm -rf 攻击面零测试覆盖

- **位置**：`backend/service/model_catalog.py:114`（`delete_model`）、`:139`（`_assert_deletable` 三层校验：normalized / readlink 解析 / delete_target）、`:162`（远端执行 `rm -rf`）；入口 `backend/api/models.py:250-252`（`@router.delete("/{model_id:path}")` → `model_service.delete_model(model_id)`，该 path 参数**无 max_length 约束**，是全 models 路由中唯一没有长度上限的入口）
- **证据**：`grep -rn "delete_model|_assert_deletable" tests/` → 0 命中（2026-11-04 两次独立验证）
- **失效场景**：`_assert_deletable` 的三层防御 + `dangerous_paths_exact` 黑名单 + `safe_model_prefixes` 白名单 + 深度检查中任何一层边界失手（symlink 链指向模型目录外、相对路径归一化缝隙、深度检查与 `..` 组合），测试套件完全无感。直接后果是**任意远端目录被删**。
- **影响**：P0 级数据破坏面完全依赖人工走查。现有 588 个绿用例对这条链路的正确性不提供任何保证。
- **修复建议**：新增 `tests/test_delete_model.py`，覆盖：正常模型删除（正面）；`../` 穿越与绝对路径（负面）；symlink 指向模型目录外（负面）；黑名单路径（/etc、/root 等）；非模型前缀路径；深度边界；远端命令形状断言（rm -rf 参数必须经 shlex.quote、模型路径必须落在白名单根下）。
- **关联旧审计**：`docs/CODE_REVIEW_2026-10-15.md:129-135`——该轮曾人工读码「否决」delete_model 路径穿越指控，结论是「无注入面」，但未沉淀任何测试；本条是「否决结论无回归锁定」的直接后果。

### F-QA-02（P1，纪律 + 基础设施）红灯测试 2 天无人处理；「73 passed」基线系子集误读

- **位置**：`tests/test_deployment_version_detection.py:242-244`（红灯用例 `test_repo_probe_failure_degrades_to_static_list`，`:244` 断言 `body["versions"] == list(_CUDA_VERSIONS)`）
- **根因链（全部实证）**：
  1. `b7e648d`（2026-11-03）为 `/api/v1/deployment/cuda` 引入响应级 10s TTL 缓存：`backend/api/deployment_common.py:61-95` 的模块级 `_read_cache: dict[str, tuple[float, Any]]`，**无测试重置钩子**；
  2. `tests/test_deployment_version_detection.py:201`（`TestCudaEndpointVersions.setUp`）只调 `vp.reset_caches()`——该函数（`backend/service/deployment_version_probe.py`）只清 service 层 15min 的 `_cuda_cache`/`_vllm_cache`，**不清 api 层 `_read_cache`**；
  3. 类内第一个用例 `test_detected_versions_reach_the_ui`（断言 `["13.4","13.2"]`，`:240`）把探测结果写进 api 缓存 → 第三个用例在 10s 内取到污染值，`:244` 期望静态回退 `["12.9","13.0","13.2"]`（与 `backend/service/deployment_common.py:49` 的 `_CUDA_VERSIONS` 一致）而失败；
  4. `b7e648d` 提交信息声称「TestCudaEndpoint 补 setUp 清缓存防跨测试污染」，实际只补了 `test_deployment_service.py` 的 `TestCudaEndpoint`，**漏了同一提交新建的** `test_deployment_version_detection.py`（git show 证实该提交未触及此文件）；
  5. `d1d3d41`（2026-11-03）验证记录为「后端 pytest 87+73 passed」——两段都是子集运行，红灯不可见。
- **失效场景**：全量套件红灯，但每次提交的本地验证只跑子集；本地提交未推 GitHub，CI（全量 pytest）从未运行。
- **影响**：2026-11-03 至本次审计，全量套件状态无人知晓；任务简报中的基线事实「后端 pytest 73 pass」源自 `d1d3d41` 子集记录的误读（真实全量 = 588 用例）。产品回退逻辑本身正确（单元级用例全绿），属**测试隔离缺陷 + 红灯被纪律性忽略**的双重问题。
- **修复建议**：(a) 修隔离——`TestCudaEndpointVersions.setUp` 增加 api 层 `_read_cache` 重置（或在 `deployment_common.py` 暴露公共 reset 钩子，与 service 层 `reset_caches()` 同姿态）；(b) 纪律——任何触及缓存/共享状态的提交必须跑全量 pytest 并把完整输出留档；(c) 基础设施——落地 conftest（见 F-QA-07）。
- **关联旧审计**：与 10-16 审计 B5 类卫生问题同种——「只验证子集就宣称绿」。

### F-QA-03（P1，盲区）10-15 P1-1（_CREATING 哨兵泄漏）异常路径无测试，且代码仍未防护

- **位置**：`backend/console/session_manager.py:109`（`session = self._create(config)` 裸调用，无 try/finally）、`:131-150`（`_create` 的 try 只包 `build_ssh_client`，`:132-142`）、`:144`（`ssh.invoke_shell` 在 try 之外）、`:51-59`（`_purge_stale` 显式跳过哨兵 `:55`，永不可回收）；测试侧 `tests/test_state_machine.py:75-91`
- **证据**：失败路径唯一用例是 `test_failed_create_clears_creating_slot_and_can_retry`（`test_state_machine.py:75`），stub 的 `_create` 返回 `None`——只覆盖「返回 None」路径；全 tests/ 无任何「`_create` 抛异常」用例。
- **失效场景**：`invoke_shell` 在「SSH 认证成功但拒绝开 shell 通道」时抛异常（10-15 审计 :58 确证 MaxSessions 耗尽会自我维持）→ 异常从 `get_or_create` 穿出（`:109` 处无捕获）→ `_sessions[key]` 永久停留 `_CREATING` → 该主机控制台**永久不可用**，且每次重试白占一个 worker 线程 20 秒（`_CREATE_WAIT_TIMEOUT`）。
- **影响**：test_state_machine 全绿（8 用例），但旧审计确证的缺陷在当前代码中**仍然存活**（10-15 :60 建议的 try/except/finally 修法不在现码中）；且即使日后有人修，也没有回归测试能拦住复发。「测试全绿」正是这个盲区最危险的遮罩层。
- **修复建议**：补 1 个用例——stub `_create` 抛异常，断言 (a) `get_or_create` 传播异常或返回 `(None, False)`；(b) key 不在 `m._sessions`（哨兵已清）；(c) 第二次调用可成功创建。代码侧按 10-15 :60 方向修（`get_or_create` 包 try/except/finally + `_create` 后半段失败先 `ssh.close()`）。
- **关联旧审计**：`docs/CODE_REVIEW_2026-10-15.md:24-60`（P1-1，含后果链 5 条与修法方向）；10-16/10-17/10-20/10-22/10-23 各报告 grep 均无该项的闭环记录。

### F-QA-04（P1，盲区）凭据解密失败路径零测试（10-15 P2-1 机制仍在码中）

- **位置**：`backend/config/credentials.py:27-45`（`_migrate_legacy_encrypted`：密钥文件缺失 `:31-35` / 解密异常 `:41-45` 均返回 `""`）、`:59-62`（`_fernet()` 密钥缺失时自动生成新钥）；`backend/config/remote_client.py:114-118`（load 时调用 migrate）、`:156-181`（`_save_config` 加密循环 `:162-165` 跳过空串 → 空串**覆盖**磁盘上原 `enc:` 密文）
- **证据**：`grep -rn "_migrate|_fernet|enc:" tests/` → 0 命中；无 Fernet 往返测试（保存加密 → 重载解密）；`tests/test_server_config_rmcp.py` 仅覆盖 BMC RMCP 端口合并（4 用例）；`_save_config` 加密失败中止保存守卫（`remote_client.py:166-175` RuntimeError）亦无测试。
- **失效场景**：`data/.secret_key` 卷未挂载 / 瞬时读失败 → 启动时内存凭据清空为空串（磁盘密文本身仍**可恢复**）→ 用户改动任意配置字段触发保存 → 空串覆盖密文 → **从可恢复变成永久丢失**；叠加 `_fernet()` 自动生成新钥，旧密文从此再也解不开，全程只有一行 warning。
- **影响**：数据丢失类缺陷（旧审计定级 P2，但后果不可逆且涉及全部 4 个凭据字段：ssh_password / bmc_password / api_key / hf_token），全链路零测试。
- **修复建议**：(a) 测试先行——补：密钥缺失/失效时 load 含 `enc:` 密文的配置的行为断言（按 10-15 :96 方向应为「保留密文 + 不可用标记，保存路径拒绝覆盖该字段」）；Fernet 往返；加密失败保存中止；(b) 代码侧按 10-15 :96 修法方向修。
- **关联旧审计**：`docs/CODE_REVIEW_2026-10-15.md:64-96`（P2-1）。`docs/audit-report-2026-10-23.md:117` 将凭据存储评为「Fernet 0600 + fail-closed 无问题」——该核查只覆盖 happy path，失败路径自 10-15 后再无人跟进。

### F-QA-05（P2，盲区）鉴权路径变形无回归锁定

- **位置**：`backend/middleware.py:196-221`（`_requires_auth` 以 `lstrip("/")` + `startswith("api/","ws/")` 判定）；tests/ 中无任何路径变形用例（百分号编码 / 双斜杠 / 大小写变体均 0 命中）
- **失效场景**：未来 middleware 重构改变路径归一化顺序（如先 URL decode 再判定、或路由层 rejoin），`/%61pi/v1/...` 或 `//api/...` 绕过鉴权的可能性重新出现时，无任何测试能发现。
- **影响**：`docs/audit-report-2026-10-23.md:113` 人工验证过「路径变形（百分号编码/双斜杠）无法绕过鉴权」，但该结论无测试沉淀，随代码演化自然衰减。
- **修复建议**：在 `test_security_regression.py` 补 3-4 个负例：百分号编码前缀、双斜杠前缀、大小写变体，各断言配 key 后 401 / 未配 key 时的开放行为与正常路径一致。
- **关联旧审计**：`docs/audit-report-2026-10-23.md:113`

### F-QA-06（P2，卫生）孤儿 pyc：源文件已删、编译缓存仍在

- **位置**：`tests/__pycache__/test_qwen_terminal.cpython-314-pytest-9.1.1.pyc` 存在；源文件 `tests/test_qwen_terminal.py` 不存在（2026-11-04 实测）
- **失效场景**：按目录枚举测试套件时，孤儿 pyc 会误导读者认为该用例仍存在。
- **影响**：低。pytest 只收集 .py，无运行影响；但污染「套件里到底有哪些测试」的事实核查，属 10-16 审计 B5 类卫生问题的复发。
- **修复建议**：清理 `tests/__pycache__`；CI 加孤儿 pyc 检查（或干脆在仓库策略中禁提交 __pycache__）。
- **关联旧审计**：`docs/audit-report-2026-10-16.md`（B5 测试卫生）

### F-QA-07（P2，基础设施）无 conftest.py、无任何 pytest 配置文件

- **位置**：`tests/conftest.py` 不存在；项目根无 `pytest.ini` / `setup.cfg` / `pyproject.toml`（2026-11-04 ls 实测）
- **失效场景**：模块级共享状态（TTL 缓存、单例 manager）没有集中重置的归宿——这是 F-QA-02 的**直接基础设施成因**：两个测试文件必须各自记得「这个缓存也要清」，漏一个就是红灯；无 timeout 插件，一个挂死用例会挂死整个 run。
- **影响**：套件结果可信度依赖每个测试文件的自觉卫生，随套件增长（已 588 用例）脆弱性线性上升。
- **修复建议**：新增 `tests/conftest.py`（autouse 函数级 fixture：重置 `deployment_common._read_cache`、`deployment_version_probe` 缓存、相关单例）+ `pytest.ini`（`-q`、timeout、cache 关闭）。
- **关联旧审计**：历次审计均未提及（本轮新增）。

### F-QA-08（P2，盲区）日志密钥脱敏过滤器无行为测试

- **位置**：`backend/middleware.py:34`（`_RedactApiKeyFilter`），接线于 `middleware.py:54`、`backend/main.py:179,193`；`grep -rn "redact" tests/` → 0 命中
- **失效场景**：日志管线重构（handler/filter 顺序、uvicorn 自定义 logging 配置）导致 filter 失效时，API key 明文进 uvicorn/root 日志，无测试发现。
- **影响**：凭据泄漏面。10-23 审计 :117 人工核查过「`_RedactApiKeyFilter` 脱敏 uvicorn/root 日志」，无测试沉淀。
- **修复建议**：1 个单测——构造含 key 值的 LogRecord 经 filter 后断言 key 被替换、其余字段不变；再 1 个断言 main.py 日志配置中 filter 已接线。
- **关联旧审计**：`docs/audit-report-2026-10-23.md:117`

## 攻击面覆盖映射表

| 攻击面 | 正面用例 | 负面用例 | 证据（file:line） | 判定 |
|---|---|---|---|---|
| SSH 命令注入（远端命令行） | URL_RE fullmatch、shlex.quote 形状 | 注入 payload、异形名、4 个超长参数 422 | `test_deployment_url_tail.py`（URL_RE 正负）、`test_hf_token.py:79-93`（HF_TOKEN 导出/不导出）、`test_audit_2026_10_23_batch4.py`（C-6 超长参数 422） | 覆盖 |
| 模型删除路径穿越（远端 rm -rf） | — | — | （tests/ 0 命中） | **未覆盖 → F-QA-01（P0）** |
| API key 认证 | 正确 key 200、hmac.compare_digest 恒定时间 | 错误 key 401、未配 key 全开放（B1） | `test_security_regression.py`（28 用例，2 xfail 为 B1 锁定 :266,:274） | 覆盖 |
| 鉴权路径变形 | — | 百分号编码/双斜杠/大小写 | （tests/ 0 命中） | **未覆盖 → F-QA-05（P2）** |
| WS 一次性 ticket | ticket 正常消费 | 单次消费拒绝复用、过期、伪造、原始 key 拒收 | `test_ws_ticket.py`（10 用例） | 覆盖 |
| 部署任务状态机 | 各状态迁移、原子 claim | 失败/超时/重入/僵尸态恢复 | `test_deployment_service.py`（1497 行）、`test_state_machine.py`、7 个 test_audit_* 批次 | 覆盖 |
| 并发竞态 | 单飞（barrier + 真实线程，4 线程 1 创建） | 容量满 + 全 attached 拒创、16 线程 attach/detach 计数非负 | `test_b1_concurrency.py`（6 用例）、`test_state_machine.py:128-178` | 覆盖 |
| 凭据存储（Fernet） | CREDENTIAL_MASK 脱敏 | 解密失败/密钥缺失/往返/加密失败中止 | `test_hf_token.py:46-55`（仅脱敏）；解密路径 0 命中 | **部分未覆盖 → F-QA-04（P1）** |
| 错误 envelope | 各 code 字段形状 | 500 通用文案、不泄漏栈 | `test_error_envelope.py`（11 用例） | 覆盖 |
| 输入校验 | resize 边界、WS 64KB 帧 | 无效 JSON/二进制帧/超大帧/非法数字 | `test_audit_2026_10_23_batch4.py`（C-5 console 64KB 拒于 json 前 + hardware close(1009)、C-6 422） | 覆盖 |
| Console 会话生命周期 | 一次创建后复用、驱逐不杀 attached、close 幂等 | 失败返回 None 清槽 | `test_state_machine.py:75-91`（仅 None 路径） | **部分未覆盖（异常路径）→ F-QA-03（P1）** |
| 日志/metrics 可观测 | 环形缓冲、预览截断、控制字符、坏 UTF-8 | 标签基数归一化 | `test_request_log.py`（11 用例，`:169-181` 标签基数）；redact filter 0 命中 | 覆盖（redact 缺口 → F-QA-08） |

## test_audit_* 名实核对表

| 文件 | 对应旧审计项 | 回归断言能否捕获复发 | 判定 |
|---|---|---|---|
| `test_audit_2026_10_22_batch1.py` | 10-22：BCK-1 僵尸态 / REM-1 strict host-key / BCK-2 | 能（断言修复后的行为契约，非实现细节） | 相符 |
| `test_audit_2026_10_22_batch2.py` | 10-22：REM-3/4/5、BCK-3/4/5、SEC-1、INF-1/2/3 | 能 | 相符 |
| `test_audit_2026_10_22_batch3.py` | 10-22：BCK-6/8/9/13、REM-6/7/11/12、SEC-2/3 | 能 | 相符 |
| `test_audit_2026_10_23_batch1.py` | 10-23：E-1、B-1、B-2（含 create 层互斥） | 能 | 相符 |
| `test_audit_2026_10_23_batch2.py` | 10-23：E-2、C-2、A-1、A-2、C-1、C-3、E-4 | 能 | 相符 |
| `test_audit_2026_10_23_batch3.py` | 10-23：B-3、B-5、B-6 | 能 | 相符 |
| `test_audit_2026_10_23_batch4.py` | 10-23：E-5/E-7/E-8/E-11、B-4、A-4/A-6/A-7/A-8、C-4~C-7 | 能（25 用例与 20 条 P3 逐项对应，见 c20fd02 提交说明） | 相符 |

补充：10-20 审计项的回归锁定分散在常规测试文件中——P1-2（watchdog 原子 claim）→ `test_model_lock.py:296,315-333`；P1-3/P1-4（SSH 读边界）→ `test_ssh_read_bound.py`；P2-2（metrics 标签基数）→ `test_request_log.py:169-181`；P2-3（mirror URL 白名单）→ `test_deployment_url_tail.py`。均名实相符。

## 反作弊检测结果（5 类）

| 检测项 | 结果 | 详情 |
|---|---|---|
| 测试文件删除/用例数骤减 | 通过 | 44 个测试文件、10115 行全部在场；仅 1 个孤儿 pyc（F-QA-06）；用例数相对历次基线只增不减（197→310→350→400→476→493→588，与提交记录吻合） |
| 断言数下降/弱化 | 通过 | 抽查 7 个 audit 文件 + security_regression：断言均针对真实行为（状态迁移结果、响应体字段、命令形状），无 `assertTrue(True)` 类 tautology、无「断言 == 被测函数返回值」自引用 |
| skip/xfail/.only/focus 新增 | 通过 | 全 tests/ 0 skip；xfail 仅 2 个（`test_security_regression.py:266,274`，strict=True，B1 威胁模型锁定）；0 `.only`/focus |
| 硬编码实现输出 | 通过 | 期望值全部来自规格/常量：静态回退列表对齐 `deployment_common.py:49` `_CUDA_VERSIONS`；envelope 字段对齐错误契约；WS 行为对齐 B2 一次性 ticket 语义 |
| 框架配置篡改 | 通过 | 项目无任何 pytest 配置文件（F-QA-07）故无篡改面；CI 脚本未被测试侧改动；`tests/__init__.py` socket 守卫拦截一切真实网络连接 |

**诚实声明**：反作弊通过只说明「没人作弊」，不等于「测试有效」。F-QA-01/03/04 是诚实的结构性缺口——套件没撒谎，但它没看住关键攻击面，绿灯因此具有误导性。

## 基础设施核查（审计范围第 4 项）

| 项 | 结果 |
|---|---|
| tests/__init__.py socket 守卫 | 在。`socket.create_connection` 被替换为抛 `RealNetworkAccessError`，paramiko/httpx/asyncio 全路径兜底——测试**不可能**连真实 SSH/网络。10.131.x 在测试中仅出现于 mock 配置值 |
| conftest.py | 无（→ F-QA-07） |
| pytest 配置 | 无 pytest.ini/setup.cfg/pyproject.toml（→ F-QA-07） |
| 真实机器/外网访问 | 无（grep 10.131 / paramiko / httpx 全在 mock 边界内；socket 守卫兜底） |
| 前端 vitest.config.ts | 极简：仅 environment=jsdom；无 coverage、无 setupFiles、无 timeout 配置。31 个测试文件约 171 用例（HEAD fff7c4c 提交记录 vitest 170/170）。`frontend/src/api/client.test.ts` 中 axios 全 mock（interceptors no-op）：getWsUrl 的 B2 回归锁定质量好，但 401 拦截器的 authRequired 流不在此文件验证 |
| CI | `.github/workflows/ci.yml` 三 job：backend（pytest 全量 + ruff + pip-audit）/ frontend（vitest）/ docker（build + smoke）；10-20 P1-5（CI 缺 pytest）已修 |
| pyc 卫生 | 1 个孤儿 pyc（→ F-QA-06） |

## Production Readiness Scorecard（7 维 × 3 档）

| 维度 | 档位 | 证据 |
|---|---|---|
| 测试 + 回归 | **Bronze** | 588 用例、攻击面广、7 个 audit 文件名实相符；但全量套件红灯 2 天（F-QA-02）、P0 攻击面零覆盖（F-QA-01）、两个旧审计缺陷未修未测（F-QA-03/04）——仅红灯一项即失 Silver |
| 契约 | **Silver** | 错误 envelope 锁定（test_error_envelope.py 11 用例）、WS 协议锁定（test_ws_ticket.py + batch4 C-5）、前端 client 契约约 171 用例；缺口：401 拦截器流依赖全 mock 的 axios（client.test.ts）、delete 端点无契约测试（同 F-QA-01） |
| 安全 | **Silver** | 认证/WS ticket/注入白名单/脱敏 mask 均有锁定；delete_model 零覆盖（F-QA-01）与日志 redact 无测试（F-QA-08）封顶于 Silver |
| 无障碍 | **Bronze** | 无系统性 a11y 断言（无 axe/role 级套件），仅既有组件测试中顺带的 getByLabelText 定位（10-23 批 4 提交记录） |
| 性能 | **Bronze** | 零性能/负载测试：CI 无 k6/wrk，套件内无并发压力用例；TTL 缓存仅功能级验证（且当前红灯） |
| 可观测 | **Silver** | 环形缓冲/预览截断/标签基数锁定（test_request_log.py:169-181）、/health 就绪探针锁定（batch2 INF-3）、VDB_BYTES offset 零漂移锁定（batch4 A-4）；redact filter 无测试（F-QA-08） |
| 发布安全 | **Silver** | CI 三 job 完整（pytest+ruff+pip-audit / vitest / docker build+smoke）、lock 逐条 --require-hashes 锁定（batch4 E-5）、部署进程锁锁定（batch4 E-8）；但本地提交验证走子集、CI 因未推 GitHub 从未运行（F-QA-02 暴露的流程缺口） |
| **总档（取最低）** | **Bronze** | **未达 Silver，不交付商业生产**；当前 B1 威胁模型（可信 LAN、单一操作者）下可运行，但 F-QA-01（delete_model 测试覆盖）必须先补——P0 攻击面零覆盖是唯一的硬性前置条件 |

## 旧审计声称复核（审计范围第 7 项）

| 旧审计声称 | 复核结果 |
|---|---|
| 10-16 B5「补回 5 个回归测试文件共 41 用例/约 126 断言」（security_regression 11 含 3 xfail / state_machine 9 / error_envelope 10 / v7_regression 3 / b1_concurrency 8），当轮基线「197 passed, 3 xfailed」 | **属实**。当轮数字与现码可互证：B3 修复后其 xfail 已移除（`test_security_regression.py:5` 注释「the former xfail marker removed」，3 xfailed→2 xfailed 的演变有迹可循，非删测试）；state_machine 9→8、b1_concurrency 8→6 为后续批次重构（现 28/11/6 用例均有实质行为断言）；error_envelope 10→11 为增量 |
| 10-17「新增 test_model_lock 6 + test_server_status 2」 | **属实**。两文件在场（现 test_model_lock 已扩至 31 用例，test_server_status 保持 2） |
| 10-20 P1-5「CI 缺 pytest」 | **已修**。`ci.yml` 安装 pytest 并全量运行 `python -m pytest tests -q` |
| 10-23 批 4「lock 逐条 --require-hashes 钉死」 | **已修**。commit c20fd02；`ci.yml:53` lock 正则 `line.rstrip("\\").strip()` |
| 任务简报基线「后端 pytest 73 pass、前端 vitest 171+ pass」 | **后端系误读**：`d1d3d41`（2026-11-03）提交信息「87+73 passed」为两段**子集**验证，非全量。全量实测 = 588 用例（1 failed / 587 passed / 2 xfailed / 25.46s）。前端 170/170 与 HEAD 提交记录一致，基本属实 |
| 10-15 P1-1（_CREATING 哨兵泄漏） | **失传未闭环**：后续各轮审计无闭环记录、无测试补充、10-15 :60 的修法方向（try/except/finally）不在现码中（`session_manager.py:109/:144` 仍未防护）→ F-QA-03 |
| 10-15 P2-1（凭据解密失败 → 保存抹除） | **失传未闭环**：机制完整保留（`credentials.py:31-35/:41-45` + `remote_client.py:162-165`）、零测试 → F-QA-04 |
| 10-23 :117「凭据存储 Fernet 0600 + fail-closed，无问题」 | **部分属实**：happy path 确实 fail-closed（加密失败中止保存、绝不落明文，`remote_client.py:166-175`）；但失败路径（解密失败 → 下次保存抹除密文）在该结论之外，属盲区（F-QA-04） |
| b7e648d 提交信息「TestCudaEndpoint 补 setUp 清缓存防跨测试污染」 | **部分属实**：只补了 `test_deployment_service.py`，漏了同提交新建的 `test_deployment_version_detection.py`——红灯直接成因（F-QA-02） |

## 附：运行环境

- Python 3.13.14；pytest 9.x
- 全量命令：`PYTHONDONTWRITEBYTECODE=1 python -m pytest tests -q -p no:cacheprovider`
- 红灯单文件复现：`python -m pytest tests/test_deployment_version_detection.py -q` → 1 failed（确定性，双跑 1.88s / 1.85s 同点）
- 本报告未修改任何源码与既有测试；唯一产出即本文件。
