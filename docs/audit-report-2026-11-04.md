# vLLM-Dashboard 全新全栈对抗审核报告（2026-11-04）

> 基线 commit: `fff7c4c`
> 审核方式: 五路并行**纯静态**红队审计（架构安全 / 后端代码 / 前端契约 / 测试套件 / 部署链）+ 项目总监门禁交叉验证（证据抽样 8/8 回读命中，零打回）+ QA 回归测试交付
> 审核团队: MVP开发专家团 v2.1.0 —— 高见远(架构) / 贝洛奇(后端) / 贾思敏(前端) / 严过关(QA) / 卜宕机(运维)；PM 与设计师本轮无产物席位，未召集
> 硬边界: 未启动任何服务、无外网请求、未 SSH 到任何真实机器（10.131.1.7 / 10.131.1.9 未触碰）；data/ 凭据全部脱敏引用；**源码零改动**（仅 tests/ 新增 7 文件 + 1 个既有测试的隔离修复）
> 详细证据: `docs/audit-2026-11-04/{architecture-security,backend,frontend,test-audit,deploy}-findings.md`（五路完整 findings + SSH 调用点全量清单 + 48/33/31/9 行旧审计复核表）

---

## 一、执行摘要

**总体结论：这是一个安全底子扎实、但工程纪律欠账明显的代码库。**

- **安全面（正面，有证据）**：无可利用的注入 / 越权 / 数据损坏路径。67 处 SSH 执行调用点全量核验——用户可控变量均经 `shlex.quote` / 白名单 / 入口 `fullmatch`，凭据走 stdin；38/38 API 契约零错配；XSS 攻击面为零；图标 100% lucide-react（P0-1 合规）；/metrics 在 auth 门内、双 WS 入口票证鉴权、CORS 默认收紧、StaticFiles 有穿越防护。
- **纪律面（负面，是本轮主要收获）**：
  1. **旧审计闭环断裂**：10-15 审计的 P1-1（哨兵泄漏）、P2-1（凭据抹除）、P2-2（下载失败报成功）三项全部未修复或仅部分修复，遗留 20 天；10-23 E-9（BOM）、INF-8 等"声称已修复"实际未落实。10-20 之后的项基本可信。
  2. **测试纪律**：全量套件红灯 2 天无人处理（b7e648d 漏修 api 层缓存隔离），"73 passed" 系子集验证误读（真实基线 588 用例）；P0 级攻击面 delete_model 零测试覆盖。
  3. **供应链与发布安全**：一键安装默认路径零完整性校验；生产内容不可从仓库复现（先部署后提交 + 墙钟 tag）；部署工具 SSH 不校验 host key（与后端 strict 体系双标）。

**最终缺陷清单（门禁合并后 45 项 = P0×1 + P1×6 + P2×38）**：

| 级别 | 数量 | 一句话画像 |
|------|------|-----------|
| P0 | 1 | delete_model 远端 rm -rf 攻击面零测试覆盖（代码防护已核实在位，属纪律类 P0） |
| P1 | 6 | 凭据抹除链 / 哨兵泄漏 / 套件红灯（本轮已修）/ 安装供应链 / 生产不可复现 / 部署工具 host key |
| P2 | 38 | 前端静默失败×8、状态机竞态×2、部署链×15、依赖/脚本/卫生×13 |

---

## 二、P0 发现（1 项）

### D-03 delete_model 远端 rm -rf 攻击面零测试覆盖（源自 F-QA-01）
- **位置**: `backend/service/model_catalog.py:114`（delete_model）、`:139`（_assert_deletable）、`:162`（远端 `rm -rf`）；入口 `backend/api/models.py:250-252`（path 参数无 max_length，全 models 路由唯一无长度上限的入口）
- **现状核实**: 门禁已回读 `:133-162` 确认现有 6 层防护**真实在位**（normpath → 黑名单 dangerous_paths → 白名单 safe_model_prefixes → 深度检查 → shlex.quote → readlink 解析后二次断言）——代码当前安全
- **为何仍是 P0**: 整条防护链零回归测试（`grep delete_model tests/` → 0 命中）。10-15 审计曾人工"否决"路径穿越指控，结论未沉淀任何测试；任何一层边界失手（symlink 链逃逸、归一化缝隙）= 任意远端目录被删，测试套件完全无感
- **处置**: 本轮已补 `tests/test_audit_2026_11_04_delete_model.py`（13 用例全部通过）——防护链已锁定，**此条无需改代码，闭环**

---

## 三、P1 发现（6 项）

### D-01 凭据抹除链：解密失败 → 空串覆盖密文 → 不可逆丢失（源自 F-ARCH-02 + F-BE-02 + F-OPS-13 + F-QA-04，四路独立命中）
- **位置**: `backend/config/credentials.py:31-45`（密钥缺失/解密失败仅 warning 后 `return ""`）、`:59-62`（`_fernet` 密钥缺失时静默生成新钥）；`backend/config/remote_client.py:162-165`（save 时空串跳过加密、原样经 `os.replace` 覆盖磁盘 `enc:` 密文）
- **失效路径**: `data/.secret_key` 一次暂不可用（备份恢复/卷错位/误删）→ 加载时 4 个凭据字段（ssh_password / bmc_password / api_key / hf_token）静默变空串 → 窗口期内**任意一次保存**（哪怕只改端口）→ 空串覆盖磁盘密文，且新密钥生成后旧密文永不可解。全程仅一行 warning，UI 无感知
- **影响**: 唯一**不可逆数据损坏**路径；"可恢复"状态退化为永久丢失
- **修复**: 加载侧 fail-closed（解密失败不转空串，保留密文 + degraded 标记）；保存侧对比磁盘原始 JSON，磁盘为 `enc:*` 而内存为空串时拒绝保存
- **关联旧审计**: 10-15 P2-1（声称已修复——**未修复**，且危害被低估）
- **测试锁定**: `tests/test_audit_2026_11_04_credentials.py` xfail 在位（修复后自动转通过）

### D-02 控制台 _CREATING 哨兵泄漏：该主机控制台永久不可用（源自 F-ARCH-01 + F-BE-04 + F-QA-03）
- **位置**: `backend/console/session_manager.py:100`（锁内写哨兵）、`:109`（锁外裸调 `_create`）、`:144-148`（`invoke_shell`/`setblocking`/`ConsoleSession`/`start_reader` 均在 try 外）、`:51-59` 与 `:67-68`（purge/evict 均显式跳过哨兵）
- **失效路径**: SSH 认证成功但 shell 分配失败（MaxSessions 耗尽等瞬态事件）→ 异常穿透 `get_or_create` → 哨兵永不清除 → 此后该主机所有连接等满 20s 超时返回失败，**直至 dashboard 进程重启**；同时泄漏 1 条 paramiko 连接 + 占用 1/5 会话槽
- **门禁裁定**: 架构师 P1 与后端 P2 冲突 → **定 P1**（P2 指触发概率窄，不改后果严重度；旧审计原级即 P1；该主机控制台永久 DoS）
- **修复**: `_create` 整体 try/except + 失败路径持锁 `del self._sessions[key]` + `ssh.close()`（10-15 已给出同方向修法，未执行）
- **关联旧审计**: 10-15 P1-1（**部分修复**——build_ssh_client 路径已修，窄路径残留）
- **测试锁定**: `tests/test_audit_2026_11_04_sentinel.py` xfail 在位

### D-04 全量测试套件红灯 2 天无人处理（源自 F-QA-02）——**本轮已修复**
- **根因**: b7e648d（11-03）引入 api 层 `_read_cache`（`backend/api/deployment_common.py:61-95`）无重置钩子；`tests/test_deployment_version_detection.py:201` setUp 只清 service 层缓存 → 跨用例串扰 → `:242-244` 红灯；提交信息声称"补 setUp 清缓存"实为漏补本文件
- **叠加**: "73 passed" 系子集验证误读（真实全量 588 用例），CI 未运行，红灯无人知晓
- **处置**: 本轮已修隔离（该测试 setUp/tearDown 补 api 层重置，纯新增 +20/-4，无断言弱化）→ 红灯归零，全量 618 passed / 9 xfailed / **0 failed**（项目总监独立复跑确认）
- **纪律修复**: 触及缓存/共享状态的提交必须跑全量 pytest 并留档

### D-05 一键安装供应链首跳无完整性校验（源自 F-OPS-01）
- **位置**: `install.sh:53-67`（仅当响应含 `Archive-Sha256` 头才校验，否则"跳过完整性校验"仅一行警告）、`:4`（文档化 curl|bash CDN@master 路径）、默认 REPO=内网 Gitea（无 SHA 头 → **默认路径实际零校验**）
- **影响**: Gitea 失陷/投毒 = 安装机（运维工作站，高价值节点）以用户权限执行任意代码
- **修复**: "无头即失败"（要求显式 `VLLM_DASHBOARD_SHA256`）+ release tag 打 sha256 清单 + 中期 Minisign 签名
- **测试锁定**: 不适用（shell 侧，建议 CI 加校验断言）

### D-06 生产内容不可从仓库复现（源自 F-OPS-02）
- **位置**: `tools/server_deploy.py:128-135`（tar 取 worktree 含未提交改动）、`:292-293`（镜像 tag = 墙钟时间戳，无 git 引用）、`:472-484`（push 不校验"已推送 == 已部署"）
- **失效路径**: "先部署后提交"流程使每次发布时 master 都不含生产正在跑的内容；时间戳 tag 无法用 git 对象重建该次部署的精确树；回滚无法回答"那个镜像对应哪份代码"（11-03 事故已实际依赖逐字节人工核对缓解）
- **修复**: 流程反转 commit → 部署（tag = git short hash）→ verify → push；push() 加工作区干净断言

### D-07 部署工具 SSH 不校验 host key：内网 MITM = 目标机 RCE + 源码树泄露（源自 F-OPS-04）
- **位置**: `tools/server_deploy.py:113` `set_missing_host_key_policy(paramiko.AutoAddPolicy())`（门禁回读确认）；对照 `backend/executor/remote/ssh.py:82-103` 后端自身走 `data/ssh_known_hosts` TOFU + 严格校验——**部署链是权限最高的 SSH（docker build/run + SFTP 全量源码），却游离在 strict 体系之外**
- **修复**: 复用后端同一 known_hosts 机制（RejectPolicy + 首连 TOFU 落盘），或支持 key 认证

---

## 四、P2 发现（38 项，汇总表）

> 完整失效路径与修复建议见五路 findings 文件（源 ID 列可精确回查）。

### 后端 / 架构（11）
| ID | 标题 | 关键位置 | 修复方向 | 源 |
|----|------|----------|----------|----|
| D-08 | 下载失败报"完成"（complete 判定先于 fatal） | model_download_status.py:249-258 | fatal 优先（10-15 P2-2 原建议，未执行） | ARCH-03+BE-01 |
| D-09 | 部署"成功"无版本断言（任意版本即通过+写快照） | deployment_pipelines_vllm.py:294-303；env.py:167-179 | 与同文件 :344 严格断言同款（11-03 教训残留） | BE-03 |
| D-10 | mirror 字段 SSRF 加固缺口（无保留地址检查 + follow_redirects） | deployment_common.py:71-75；version_probe.py:175 | 套用 _check_reserved_ipv4 + 关重定向 | BE-05 |
| D-11 | start/stop 40s 交错竞态：刚停的模型被在途 start 复活 | model_lifecycle.py:203-234 | 探测返回后复查状态 + is_stopping 检查 | ARCH-06 |
| D-12 | watchdog 僵尸分支漏 is_stopping 护栏（不变量第 4 次发作） | model_watchdog.py:204-230 | _attempt_restart 入口加护栏（建议第 5 次起集中式 transition guard） | ARCH-07 |
| D-13 | chunked 绕过 64MB body 门（注释自认） | middleware.py:157-168 | Transfer-Encoding chunked → 411 | ARCH-04 |
| D-14 | request_log 中间件孤儿化（无消费者却每请求读 256KB body） | middleware.py:170-193 | 删除（MVP 取舍） | ARCH-05 |
| D-15 | 非 ASCII API key → compare_digest TypeError → 全 /api/* 500 | middleware.py:211 | 启动 ASCII 校验 fail-fast，或 bytes 比较 | ARCH-11 |
| D-16 | 9 文件超 300 行门禁且无强制力（B6 回归） | wc -l 清单（vllm_access_log 389 行等） | 重新拆分 + verify 加 10 行强制脚本 | ARCH-08 |
| D-17 | 分层反向依赖×2 + 同名 deployment_common 漂移风险 | ws/hardware_broadcaster.py:9,39；config/connection_probes.py:134 | 下沉/改名/装配期注入 | ARCH-09 |
| D-18 | 日志脱敏正则仅覆盖 api_key=/ticket= 两种形态 | middleware.py:32 | 扩正则或已知端点固定掩码 | ARCH-10 |

### 前端（8，主题：静默失败——toast 体系删除后错误反馈面收缩）
| ID | 标题 | 关键位置 | 修复方向 | 源 |
|----|------|----------|----------|----|
| D-19 | 关机失败被吞（unhandled rejection + 对话框已关零反馈） | useServerConfig.ts:202-216 | catch + 内联错误（细化 10-21 裁决边界，非推翻） | FE-01 |
| D-20 | 开机失败静默清除等待态 | HomePage.tsx:151-164 | 头部区域内联错误 | FE-02 |
| D-21 | 启动配置保存失败完全静默（用户以为已保存，实际走旧命令） | useModelManager.ts:150-157 | error prop 传入 Modal | FE-03 |
| D-22 | 打开启动配置失败零反馈 | useModelManager.ts:137-148 | 复用 ModelList error banner | FE-04 |
| D-23 | 模型切换：先停失败时启动被静默跳过 | useModelManager.ts:274-282 | 输出"启动未执行" | FE-05 |
| D-24 | Re-check 不受 pollInFlight 守卫 → 10 路并发 SSH 探测 | useDeployment.ts:43-76 | loadAll 同查 pollInFlight | FE-06 |
| D-25 | 模型状态卡首次拉取失败永久 Loading（低可达） | ModelStatusCard.tsx:72 | store 加 error 态 | FE-07 |
| D-26 | 401 风暴：authRequired 未接入任何轮询 hook | stores/auth.ts:7-12 | tick 入口查 authRequired 跳过 | FE-08 |

### 测试基础设施（4）
| ID | 标题 | 位置 | 修复方向 | 源 |
|----|------|------|----------|----|
| D-27 | 鉴权路径变形无回归锁定 | middleware.py:196-221 | 本轮已补 4 个变体用例（通过） | QA-05 |
| D-28 | 孤儿 pyc（源文件已删） | tests/__pycache__/ | 清理 + CI 检查 | QA-06 |
| D-29 | 无 conftest.py / 无任何 pytest 配置（D-04 的基础设施成因） | tests/ | autouse 缓存重置 fixture + ini | QA-07 |
| D-30 | redact filter 无行为测试 | middleware.py:34 | 本轮已补 4 例（通过） | QA-08 |

### 部署与运维（15）
| ID | 标题 | 关键位置 | 修复方向 | 源 |
|----|------|----------|----------|----|
| D-31 | 安装版本不钉死（BRANCH=master 移动靶） | install.sh:14,51 | release tag + "安装请用 tag" | OPS-03 |
| D-32 | 原生安装四脚本全走未锁定 requirements（双轨漂移） | install.sh:88 等 4 处 | 改 --require-hashes -r requirements-lock.txt | OPS-05 |
| D-33 | 部署远程步骤返回码未检查（解压失败静默滑入 build） | server_deploy.py:324-325 | rc!=0 exit + 双端哈希 | OPS-06 |
| D-34 | 无 key+0.0.0.0 开放仅 WARNING（10-16 B1 已裁决，记录在案） | settings.py:6；server_deploy.py:350 | 显式 DEPLOY_ALLOW_OPEN_AUTH=1 确认（advisory） | OPS-07 |
| D-35 | start.sh 非交互"自启动后自杀" + 跨用户误杀面 | start.sh:130,33 | [[ -t 0 ]] 分支 + 用户前缀匹配 | OPS-08 |
| D-36 | 基础镜像浮动 tag + ipmitool 无钉死（已裁决接受，维持记录） | Dockerfile:1,16,24 | digest pin | OPS-09 |
| D-37 | ps1 无 BOM——10-23 E-9"已修"**未落实** | start.ps1 / native_install.ps1 首 3 字节实测 | 补 BOM + CI 断言 | OPS-10 |
| D-38 | API key 文件遗留目标机 + SERVER_PASS 命令行暴露模式 | server_deploy.py:41-54,498-501 | verify 后清理 + 安全注入指引 | OPS-11 |
| D-39 | 部署 env 输入零校验（自注入面 + typo 即注入） | server_deploy.py:13-28 | 严格校验 fail-fast | OPS-12 |
| D-40 | 驱动管线与 11-01 运维基线背离 + UI 回滚入口已删（"B-6 恶化"子结论已勘误，见十四.2） | deployment_pipelines_env.py | 维持现状 + 回滚 API 文档化（B-6 自愈实测在位，无需修复） | OPS-14 |
| D-41 | verify 三脆弱点（i18n 指纹/未锚定容器名/日志错误仅报告） | server_deploy.py:450,403,465 | 构建期注入 __BUILD_HASH__ + 锚定 + 日志>0 即 FAIL | OPS-15 |
| D-42 | health_watch 无连续失败告警、无版本管理 | tools/health_watch.sh | 连续失败计数 + 升级告警 + 纳入部署链 | OPS-16 |
| D-43 | 容器数据卷 uid 无校验（appuser 1000 错位静默降级） | server_deploy.py:333-334 | stat 比对 + chown/中止 | OPS-17 |
| D-44 | .dockerignore 未覆盖 .workbuddy/ 等非交付物 | .dockerignore | 追加或白名单式 | OPS-18 |
| D-45 | start 路径 npm install/ci 混用 + 无 lockfile 新鲜度检查 | start.sh:110-113 | 统一 npm ci + mtime 比较 | OPS-19 |

---

## 五、正面结论（复核确认无问题，均有证据）

1. **SSH 注入面（最高优先核验项）**：67 处 paramiko 执行调用点全量核验——用户可控变量均经 `shlex.quote` / 白名单 / 入口严格 fullmatch，凭据走 stdin，无可利用注入路径（后端 findings 附全量调用点清单表）
2. **API 契约**：38/38 端点前端期望 vs 后端实际零错配，错误 envelope（401/409/422/500）与 WS 协议帧全对齐
3. **XSS**：全 src 无 innerHTML / dangerouslySetInnerHTML / eval sink；远程字符串走 React 默认转义
4. **图标合规（P0-1）**：100% lucide-react（46 图标/19 文件），emoji 正则扫描仅 4 处 xterm 终端文本标记（已裁决放行项）
5. **API key 链路**：header + WS 一次性 ticket + 401 清 key + gate re-seed 完好；/metrics 在 auth 门内；免认证仅 SPA 静态
6. **delete_model 6 层防护**：normpath/黑名单/白名单/深度/shlex.quote/readlink 双重断言在位（已被本轮 13 用例锁定）
7. **11-03 事故修复在位**：`--upgrade-package vllm`（:89/:100）+ `--index-strategy unsafe-best-match`（:144/:153）已落地，消除"未钉版本"场景（残留缺口即 D-09）
8. **凭据未入库**：git 历史实测 data/ 凭据与 .env 从未入库；data/server_config.json 的 ssh_password 以 Fernet 密文存储（当前生产无 D-01 故障态）

---

## 六、旧审计声称复核（全新基线策略的收益）

> 策略：旧审计 5 份报告 + 2 份专项的"声称已修复"清单全部逐条对码复核，不沿用任何旧结论。

| 路 | 复核项数 | 已修复 | 未修复/部分修复 |
|----|---------|--------|-----------------|
| 架构（33 项） | 33 | 29 确认在位 | P1-1/P2-1/P2-2 未修复、C-1/C-4 部分、B6 部分 |
| 后端（7 篇） | 全量 | 10-20/22/23 声称项全部在位 | 10-15 P1-1 部分、P2-1/P2-2 未修复 |
| 前端（31 项） | 31 | 24 已修复 | 401 风暴/FE-5/FE-6/P3-7 未修复、toast 删除致 2 项方案变更 |
| 部署（48 项） | 48 | 41 已修复在位 | P2-1/INF-8/E-6/E-9 未修复、**B-6 恶化**（11-01 事故 + 11-04 删回滚入口叠加） |
| 测试（9 项） | 9 | 6 属实/已修 | 2 项"失传未闭环"（10-15 P1-1/P2-1）、1 项"73 passed"子集误读 |

**关键模式**：
- **10-15 首轮审计闭环率显著偏低**（3 项 P1/P2 遗留 20 天）；10-20 之后各轮声称项基本可信，未发现"声称已修复但回归丢失"的项
- **"声称已修复但未落实"清单**（本轮坐实）：10-15 P2-1（凭据）、10-23 E-9（BOM）、10-22 INF-8、10-23 E-6、10-23 B-6（恶化）
- **人工验证结论无测试沉淀是系统性问题**：10-23 人工确认的"路径变形不可绕过鉴权""redact filter 有效"等结论随代码演化自然衰减——本轮已补测试锁定（D-27/D-30）

---

## 七、Production Readiness Scorecard（QA 评级）

**总档：Bronze**

| 维度 | 评级 | 关键依据 |
|------|------|----------|
| 安全 | Silver | 注入面封闭、auth 链路完整；供应链/host key/SSRF 加固缺口扣分 |
| 契约 | Silver | 前后端 38/38 一致；"成功"语义 3 处失真（D-08/D-09/下载状态） |
| 测试与回归 | **Bronze（封顶）** | 红灯 2 天、P0 面零覆盖、无 conftest、子集验证误读 |
| 可观测 | Silver | 指标/日志/脱敏在位；health_watch 无升级告警 |
| 发布安全 | Silver | verify 7/7 + 回滚兜底在位；生产不可复现（D-06）硬缺口 |
| 无障碍 / 性能 | **Bronze（封顶）** | 无系统化验证 |

---

## 八、回归测试交付（任务 #7，QA 严过关）

- **7 个新测试文件 / 37 用例**（`tests/test_audit_2026_11_04_*.py`）+ 1 个既有测试隔离修复（`test_deployment_version_detection.py`，纯新增 +20/-4，无断言弱化）
- **全量套件（项目总监独立复跑确认）**：618 passed / 9 xfailed / **0 failed** / 24.6s——红灯归零
- **7 条新 xfail（strict=True）= 未修复缺陷的回归锁**（今日失败即缺陷本身，修复后自动转通过，strict 强制摘 marker）：

| xfail 用例 | 缺陷 | 编码的不变量 |
|-----------|------|-------------|
| credentials::test_decrypt_failure_must_not_permanently_wipe_ciphertext | D-01 | 解密失败后磁盘密文必须保留 |
| sentinel::test_create_exception_releases_creating_slot | D-02 | _create 抛异常后哨兵槽位必须释放且可重试 |
| download_status::test_failed_download_with_snapshot_path_must_report_failed | D-08 | marker+fatal 并存必须报 failed |
| vllm_pipeline::test_version_mismatch_must_fail_install | D-09 | 实测版本≠请求版本必须失败 |
| watchdog::test_zombie_restart_must_respect_manual_stop | D-12 | 手动停止在途时僵尸分支不得重启 |
| middleware::test_d13_chunked_body_must_not_bypass_gate | D-13 | 无 Content-Length 不得绕过 body 门 |
| middleware::test_d15_non_ascii_key_wrong_header_returns_401 | D-15 | 非 ASCII key 必须干净 401 |

- **必须今日通过的防护锁定测试（已绿）**：delete_model 全防护链 13 用例（D-03）、鉴权路径变体 4 例（D-27）、redact filter 4 例（D-30）、下载/看门狗对照用例
- **反作弊门（QA 自审 + 项目总监 git 复核）**：无测试删除、无断言弱化、零 skip、断言编码不变量而非实现形状、框架配置零改动——通过
- **D-11（start/stop 竞态）处置**：单元级编码 flaky 风险高（需同时驱动 stop/start 完整路径 + 真实后台任务状态泄漏），降级 advisory，建议集成测试覆盖或 D-11 修复后以状态机级用例补锁

---

## 九、修复优先级建议

**A. 即时（≤1 天，单条 ≤10 行，4 条已有 xfail 锁定——修完自动转绿）**
1. D-09 版本断言（2 处严格断言，对照同文件 :344 同款写法）
2. D-08 fatal 判定顺序对调
3. D-12 watchdog 入口一行 is_stopping 护栏
4. D-15 启动时 API_KEY ASCII 校验

**B. 本周（P1 闭环）**
5. D-01 凭据链（加载 fail-closed + 保存拒绝覆盖）——唯一不可逆数据损坏路径，优先
6. D-02 哨兵（try/except + finally close）
7. D-07 部署工具 known_hosts（复用后端机制）
8. D-05 安装供应链（无头即失败）
9. D-06 发布流程反转（commit → 部署 → push）

**C. 需用户裁决（涉及既有设计裁决边界）**
- D-19~D-26 前端静默失败系列：反馈形态需裁决（10-21"关机失败静默不弹 toast"与 10-23"删 toast 体系"裁决下的替代路径——内联错误行 / Modal error prop / banner 三种现成通道）
- D-40 驱动基线策略（面板标记"外部基线管理" + 是否恢复回滚入口文档化）
- D-34 开放认证显式确认环境变量

**D. 本轮已闭环**：D-03（测试锁定，代码无需改动）、D-04（红灯归零）、D-27/D-30（测试补齐）

---

## 十、门禁裁决记录

| 裁决 | 结论 | 理由 |
|------|------|------|
| 凭据抹除（4 路命中：ARCH P1 / BE P2 / OPS P2 / QA P1 盲区） | 合并 D-01，定 **P1** | 不可逆数据损坏为最高后果；QA 侧（零测试）并入 D-01 修复验收 |
| 哨兵泄漏（ARCH P1 / BE P2） | 合并 D-02，定 **P1** | P2 指触发概率窄，不改严重度；旧审计原级 P1；后果=主机级功能永久不可用 |
| delete_model（QA P0 盲区） | 维持 **P0**（纪律类） | 代码经门禁回读确认安全，但 P0 攻击面零回归锁定=纪律硬伤；测试已补，闭环 |
| 下载失败报成功（ARCH-03 / BE-01） | 合并 D-08，P2 | 同一定位、同一证据，单一计数 |
| 300 行超限清单（ARCH-08 / OPS 重叠） | 单一来源=架构师 wc -l 实测 | 架构师声明 |
| start/stop 竞态 / watchdog（ARCH-06/07 与后端同域） | 以架构师失效路径为准 | 架构师声明 + 后端未重复报告 |
| D-11 竞态单元测试 | 降级 advisory | flaky 风险 > 锁定价值，见第八节 |
| 证据抽样回读（8/8） | 全部命中，零打回 | credentials.py / session_manager.py / model_download_status.py / deployment_pipelines_vllm.py / server_deploy.py / install.sh / model_catalog.py / middleware.py 逐一回读与 findings 一致 |

---

## 十一、审核边界与未覆盖项

1. **纯静态**：未启动服务、未动态探测、未触碰生产机器；动态可利用性未经实弹验证（红队场景按代码推理）
2. 前端 `frontend/dist`（构建产物）与 `node_modules` 未审计；i18n 文案质量不在范围
3. D-34/D-36 为已裁决威胁模型内接受项，记录在案不重复定级
4. 凭据数据流图中真实凭据值全部脱敏；findings 与本报告不含任何真实凭据明文
5. 五路 findings 文件为审计原始证据层，本报告为合并交付层；两者冲突时以 findings 的 file:line 证据为准

---

## 十二、交付物清单

| 交付物 | 路径 |
|--------|------|
| 本报告 | docs/audit-report-2026-11-04.md |
| 架构与安全 findings | docs/audit-2026-11-04/architecture-security-findings.md |
| 后端 findings（含 67 处 SSH 调用点全量清单） | docs/audit-2026-11-04/backend-findings.md |
| 前端 findings（含 38 项契约对照表） | docs/audit-2026-11-04/frontend-findings.md |
| 测试审计 findings（含 Scorecard） | docs/audit-2026-11-04/test-audit-findings.md |
| 部署链 findings（含凭据数据流图） | docs/audit-2026-11-04/deploy-findings.md |
| 回归测试（7 文件 37 用例 + 1 隔离修复） | tests/test_audit_2026_11_04_*.py、tests/test_deployment_version_detection.py |

---

## 十三、修复执行记录（2026-11-04 修复轮）

**范围**：批次 A（D-09/D-08/D-12/D-15，均有 xfail 锁）+ 批次 B（D-01/D-02/D-05/D-06/D-07）= 9 项。**本轮明确不做**：D-13（chunked body 门，xfail 锁保留）、D-19~D-26（前端静默失败反馈形态，待用户裁决）、D-40（驱动基线策略）、D-34（开放认证显式确认）、其余 P2。

### 13.1 已修复项（9）

| ID | 缺陷 | 修复（file:line 锚点） | 验证 |
|----|------|------------------------|------|
| D-09 | 部署"成功"无版本断言 | deployment_pipelines_vllm.py：请求版本（排除 ""/"latest"）与实测不符即 DeploymentError；deployment_pipelines_env.py：`if version and found != version` 同款断言 | xfail 摘除转绿；cuda 侧入口安全论证见 13.2 |
| D-08 | 下载失败报"完成" | model_download_status.py：fatal 判定移到 complete_marker 返回之前 | xfail 摘除转绿 |
| D-12 | watchdog 僵尸分支漏护栏 | model_watchdog.py：_attempt_restart 入口 `is_stopping` 一行护栏 | xfail 摘除转绿 |
| D-15 | 非 ASCII API key → 全 500 | middleware.py：compare_digest 改 bytes 比较；main.py：启动时非 ASCII 键 ERROR 日志（非致命） | xfail 摘除转绿 |
| D-01 | 解密失败永久抹除密文 | remote_client.py _save_config：内存空串且磁盘 `enc:` 开头时保留磁盘密文（加载侧 warning 不动） | xfail 摘除转绿 |
| D-02 | 哨兵槽泄漏 | session_manager.py：get_or_create 的 _create 调用 try/except，异常时持锁删哨兵返回 (None, False)；_create 内 contextlib.suppress 关 ssh | xfail 摘除转绿 |
| D-05 | 供应链完整性无校验和即跳过 | install.sh / install.ps1 同构三分支 fail-closed：Archive-Sha256 头 → VLLM_DASHBOARD_SHA256（env 分支大小写归一+trim，bash 3.2 兼容）→ 中止；README.md 文档行 | 5 分支功能验证 + 3 冒烟（大写/错误值/首尾空白）全过 |
| D-06 | 生产镜像不可复现 | server_deploy.py：tag = `v{git-short}-{wallclock}`（非 git 保持墙钟 tag+WARN）；push 前置断言 SHIP 路径未提交改动（git 失败 fail-closed，非 git 保持旧 warn） | git 脏工作区真实 abort exit 1 验证（零真实 push） |
| D-07 | 部署工具 AutoAddPolicy | server_deploy.py：_DeployHostKeyPolicy strict/TOFU 双模式，复用 data/ssh_known_hosts（与后端同一文件）；变更 key HOST_KEY_CHANGED 中止；损坏文件 fail-closed；TOFU 仅 DEPLOY_SSH_TRUST_FIRST=1 且打印 SHA256 指纹供人工核对 | paramiko 本地 4 分支验证（零真实 TCP/SSH） |

### 13.2 门禁裁决记录（修复轮）

- **后端 diff 逐段回读**：8 文件 +108/-16 全部正确；6 条 xfail 恰好转 XPASS(strict)，与修复项一一对应
- **D-09 cuda 侧疑点闭环（无需改码）**：门禁审查发现 cuda 侧断言未排除字面量 "latest"——追调用链确认入口 `start_cuda_task`（deployment_entry.py:127）经 `CUDA_VER_RE`（deployment_common.py:53，`^\d{1,2}\.\d{1,2}$`）fullmatch 强校验，"latest" 不可能进入 `_run_cuda`；skip 模式直接 return 不进管线。vLLM 侧允许 "latest" 是另一套白名单契约（start_vllm_task 显式排除）。两侧契约不同，写法各自正确
- **部署链门禁发现并修复 2 处瑕疵**：install.sh 的 VLLM_DASHBOARD_SHA256 env 分支未做大小写归一（与 ps1 的 .ToLower() 契约不一致，大写哈希会误 FAIL）；server_deploy.py:76 注释 tag 格式笔误（多一个 v）——均已修复并复验
- **QA xfail 摘除**：仅删 6 行装饰器 + 4 行摘除后失效的 `import pytest`（ruff F401 归零），断言/测试体/框架配置零改动；tests/ 残留 4 个 ruff 错误均为摘除前历史遗留（含 "facade FIRST" 有意序 I001），不属本轮改动面，列入 backlog
- **反作弊核查**：无测试删除、无断言弱化、零 skip、框架配置零改动——通过
- **最终独立复跑（项目总监亲自执行，不采信第一轮数字）**：`python -m pytest tests/ -q` → **624 passed / 3 xfailed / 0 failed**（与 QA 三轮结果一致，无 flaky）
- **3 条残留 xfail 核对**：D-13 chunked body（本轮不修，回归锁保留）+ test_security_regression 两条 /docs 鉴权（B1 历史遗留，非本轮范围）——无一多、无一少
- **最终工作区**：13 文件修改（+370/-46）+ 7 个新增测试文件；未 commit、未 push（用户工作流：团队不提交，用户验证后自行提交部署）

### 13.3 运维提示（部署者必读）

1. **D-07 首次部署**：data/ssh_known_hosts 当前为 0 字节（首部署态）。下次真实 deploy 必须显式 `DEPLOY_SSH_TRUST_FIRST=1` 才会接受并落盘 host key（三行 WARNING 含 SHA256 指纹）；落盘后**立即**用目标机控制台或既有可信副本核对指纹
2. **host key 变更**（如 10.131.1.9 重装）：deploy 会以 HOST_KEY_CHANGED 中止——先带外验证新 key 再更新 known_hosts，绝不静默信任
3. **install.sh / install.ps1**：源不提供 Archive-Sha256 头时（如内网 Gitea 镜像），必须显式设置 `VLLM_DASHBOARD_SHA256=<tarball 哈希>`，否则安装中止（值可用 certutil/sha256sum 计算，大小写不限）
4. **push 模式**：SHIP 路径下有未提交改动时 push 会 abort——先 commit 再 push，保证 pushed == deployed

### 13.4 待用户裁决项（本轮未动）

- **D-19~D-26**：前端静默失败系列——反馈形态（内联提示 / Modal error prop / 顶部 banner）待用户裁决后统一修
- **D-40**：驱动基线策略（生产目标机驱动版本基线如何维护）
- **D-34**：开放认证显式确认（建议引入 DEPLOY_ALLOW_OPEN_AUTH 环境变量，未设置即拒绝无 key 启动）

---

## 十四、修复执行记录（修复轮二，2026-11-04）

**范围**：用户裁决三项——D-19~D-26 前端静默失败（反馈形态裁决：Modal error prop，复用现有机制、不建 toast）、D-34 开放认证显式确认（DEPLOY_ALLOW_OPEN_AUTH）、D-40 驱动基线（维持现状 + 文档化）。

### 14.1 已修复项（10）

| ID | 缺陷 | 修复（file:line 锚点） | 验证 |
|----|------|------------------------|------|
| D-19 | 关机失败被吞（unhandled rejection + 对话框先关零反馈） | useServerConfig.ts:216-239 try/catch，对话框仅成功时关闭；PowerActionDialog 新增 error prop（Modal 内 AlertCircle+text-danger）；HomePage 头部兜底行（对话框已关时可见） | 契约测试改写为新契约（无 rejection + 对话框保持打开 + 错误消息精确断言） |
| D-20 | 开机失败静默清除等待态 | useServerConfig.ts:245-261 记录 powerOnError 后 rethrow（调用方语义不变）；HomePage 头部内联错误 + serverOn 时自动清除 | 头部内联渲染 |
| D-21 | 启动配置保存失败完全静默 | useModelManager.ts:163+ catch 设 launchConfigError，Modal 保持打开；LaunchConfigModal 新增 error prop | 新增测试（Modal 保持打开 + 错误精确断言） |
| D-22 | 打开启动配置失败零反馈 | useModelManager.ts:145-160 catch 走 useModelStore.error（复用 ModelList 既有 error banner） | 既有测试追加断言 |
| D-23 | 先停失败时启动被静默跳过 | useModelManager.ts:293-306 else 分支设 banner 错误"启动未执行" | 既有测试追加断言 |
| D-24 | Re-check 不受 pollInFlight 守卫 → 10 路并发 SSH 探测 | useDeployment.ts:46+ loadAll 与 5s poll 共享守卫；loadAll 采用有界等待（250ms 轮询至在飞轮次结束，axios 30s 超时有界）而非跳过（不静默丢弃用户显式操作） | 既有测试断言值 2→1（旧值编码缺陷行为，QA 裁定通过） |
| D-25 | 模型状态卡首拉失败永久 Loading | stores/modelStatus.ts 加 error 态（仅 model===null 时记录，保留 P2-13 引用稳定优化）；ModelStatusCard 渲染错误+Retry 按钮，5s poll 自动重试 | store + 卡片各新增测试 |
| D-26 | 401 风暴：authRequired 未接入轮询 | stores/auth.ts 非响应式 helper isAuthRequired()（getState 不订阅，不引发重渲）；6 个轮询 tick 入口守卫（useServerConfig ×2 / useModelManager / useDeployment / HomePage 模型状态 / ConnectionsPanel） | 双 tick 跳过测试 |
| D-34 | 无 key+0.0.0.0 开放仅 WARNING | settings.py DEPLOY_ALLOW_OPEN_AUTH 字段（严格 "1"）；main.py check_open_auth_policy() 在 main() 内 fail-fast（有 key 零介入 / =1 允许+WARNING / 其余拒绝启动并给两条出路）；main.py:71-77 模块级 WARNING（开发 uvicorn 路径 keyless 启动不再静默）；server_deploy.py:510-517 部署侧指引 | 9 用例（三场景+严格 "1" 六探针）；e2e 真实启动路径三场景验证 |
| D-40 | 驱动基线背离 + 回滚 API 未文档化 | README-CN.md:78-89 新增「驱动基线与回滚」（外部基线管理声明 + 经验证的 API/手工回滚路径 + 风险提示）；README.md:80 指针。B-6 自愈无需修复（已在位，见 14.2 勘误） | 回滚路径存在性代码证据链（端点→快照消费方→快照写入方逐段 file:line） |

### 14.2 门禁裁决记录（修复轮二）

- **D-34 开发路径裁决**：start.sh/start.ps1 的 `uvicorn backend.main:app` 入口不经过 main()，fail-fast 不覆盖——**接受为文档化残余**（审计目标场景 Docker 生产入口 `python -m backend.main` 已强制；改入口会丢 --reload/host-port 语义超出裁决范围；开发流维持 10-16 B1 可信内网姿态）。门禁补漏：开发路径 keyless 启动原本零日志（middleware keyless 静默放行，原 WARNING 仅在部署工具侧）→ 已补模块级 WARNING（仅 keyless 且未确认时出现，=1/有 key 静默）
- **审计勘误（B-6 误报）**：F-OPS-14 复核表"10-23 B-6 未修复（恶化）"判定有误——B-6 自愈修复（deployment_pipelines_env.py:65-94）由 commit b29f469（10-23 审核批 3）引入，`git merge-base --is-ancestor b29f469 fff7c4c` 证实审计基线 fff7c4c 已含，且 tests/test_audit_2026_10_23_batch3.py 4 用例锁定。根因：部署审计路径沿用 10-23 旧判定未对当前代码反向取证。findings 复核表已就地标注勘误（原句保留、附【勘误】说明），D-40 核心（基线背离 + UI 入口移除 + 回滚 API 未文档化）不受影响
- **前端测试改写裁定（QA 独立裁定）**：2 处既有断言改写均通过——useDeployment.test.ts tick 计数 2→1（旧值编码缺陷行为，新值锁"在飞轮次期间 tick 跳过"不变量，回退即红）；useServerConfig.test.ts 关机契约由"rethrow+对话框已关"（缺陷契约）改写为"无 rejection+对话框保持打开+错误精确断言"（净 4→6 条断言，区分力增强）。其余 3 个测试文件纯新增，框架配置零改动
- **最终验证（项目总监独立执行）**：后端 `python -m pytest tests/ -q` → **633 passed / 3 xfailed / 0 failed**（624 基线 + D-34 新增 9 用例）；ruff backend/ tools/ 干净；前端 tsc -b / lint（0 errors，3 既有 warning）/ vitest 174 passed / build 全绿（QA 独立复跑与实现方结果一致）
- **3 条残留 xfail 不变**：D-13 chunked（不修，锁保留）+ 2 条 /docs 鉴权（B1 历史遗留）
- **最终工作区**：31 文件修改 + 8 个新增测试文件（含本轮 open_auth.py）；未 commit、未 push（用户工作流）

### 14.3 运维提示（修复轮二新增）

1. **D-34 生产部署**：目标机无 API key 时容器将拒绝启动（REFUSING TO START + 两条出路）——部署前必须二选一：设置 `DEPLOY_API_KEY`，或目标机 `DEPLOY_ALLOW_OPEN_AUTH=1`（server_deploy.py 部署时未设 key 会打印该指引）
2. **D-34 开发环境**：start.sh/start.ps1 本地起服务无 key 时 import 期打印 WARNING（不阻断）；如需开发环境也强制，后续可裁决（改入口或 import 期强制）
3. **D-40 回滚 API**：`POST /api/v1/deployment/rollback`（`{"target":"driver"|"vllm"}`，详见 README-CN「驱动基线与回滚」）——对外部基线机器（.7）**不要**经面板/API 做驱动变更（purge 不受 hold 保护）

### 14.4 残余与待裁决

- **残余（已文档化，不改代码）**：D-34 开发路径绕过（14.2）；emoji 扫描 4 处命中均为既有 xterm 终端文本标记（沿用 11-04 裁决放行项）
- **待用户裁决（修复轮二后剩余）**：
  - **D-13**：chunked 绕过 64MB body 门（Transfer-Encoding chunked → 411，xfail 锁在位，修复即转绿）
  - **P2 剩余项**：D-10（mirror SSRF 加固）、D-11（start/stop 竞态）、D-14（request_log 孤儿）、D-16（300 行门禁无强制力）、D-17（分层反向依赖）、D-18（脱敏正则覆盖面）、D-29（无 conftest/pytest 配置）、D-31~D-33、D-35~D-39、D-41~D-45（部署运维 P2 系列）
  - **D-34 延伸**：开发路径是否也强制显式确认（二选一：start 脚本改入口 / import 期强制）

---

## 十五、修复执行记录（修复轮三，2026-07-17）

**范围**：用户裁决"修全部"——十四.4 剩余缺陷全量修复，共 22 项：middleware 三项（D-13/D-14/D-18）、后端竞态与 SSRF（D-11/D-10）、架构重构（D-16/D-17）、测试基础设施（D-28/D-29）、部署链 12 项（D-31/32/33/35/37/38/39/41/42/43/44/45）、D-34 延伸（开发路径显式确认）。D-36 维持已裁决接受（15.4）。

### 15.1 已修复项（22）

| ID | 缺陷 | 修复（file:line 锚点） | 验证 |
|----|------|------------------------|------|
| D-13 | chunked 绕过 64MB body 门 | middleware.py:165-177 body 门对 chunked body（Content-Length 不可解析 + transfer-encoding: chunked）返回 411 + length_required error envelope（:81-83 注释说明不入状态码映射的原因） | xfail 摘除转普通回归（tests/test_audit_2026_11_04_middleware.py 2 用例）；411/413/正常/GET/无 body POST 五支路锁定 |
| D-14 | request_log 中间件孤儿化 | middleware.py:137 中间件整体删除（无消费者却每请求读 256KB body）；backend/service/request_log.py 删除（git status D）；tests/test_request_log.py 只保留存活功能锁（metrics 标签基数/连接 notes/monitor 端点），死代码测试类整段移除、零弱化 | 无引用残留；全量 pytest 绿 |
| D-18 | 脱敏正则仅覆盖两种字面形态 | middleware.py:31-35 扩展为 3 个大小写不敏感模式：query 变体（api_key=/apikey=/api-key=/ticket=）、x-api-key: header 形态、JSON 引号字段（单/双引号） | 4 个 D-18 新用例 + 原 4 个 F-QA-08 用例（原行为不回归）全绿 |
| D-10 | mirror 字段 SSRF 加固缺口 | deployment_common.py:106-113 mirror_host_is_reserved（字面 IPv4 保留段判定，与 server_config._check_reserved_ipv4 同范围）、:127-129 validate_mirror_url 拒保留段 host；deployment_version_probe.py:174-188 fetch 期跳过保留 host + httpx get follow_redirects=False；deployment_routes_tasks.py:90-92 入口拒绝 | tests/test_audit_2026_11_04_d10_d11.py（与 D-11 同文件，11 用例）全绿 |
| D-11 | start/stop 40s 交错竞态 | model_lifecycle.py:158-170 SSH 探测（最长 ~40s）返回后、LOADING 转换前重放入口谓词——模型状态在窗口内已变化（stop 在飞/已停）即拒绝在途 start | 单元级竞态锁（11 用例文件内） |
| D-16 | 9 文件超 300 行门禁无强制力 | 超限 9 文件全部拆分至 ≤300（新增拆分模块 11 个：vllm_access_log_core / model_watchdog_restart / model_stop_ops / deployment_pipelines_vllm_cmds / deployment_task_store / deployment_routes_driver / deployment_cache / ws_console / power_chassis / ssh_probe_round / local_system）；强制门禁 check_line_gate()（server_deploy.py:371-391）在 deploy(:533) 与 push(:851) 前 preflight 执行，超限拒 ship/push | wc -l 实测 backend/ 零文件 >300；门禁 smoke（超限→拒） |
| D-17 | 分层反向依赖×2 | connection_probes.py:36 新增 set_remote_executor_factory 装配期注入点（config 层不再直 import executor）；main.py:27,195 装配器注入真实工厂；hardware_broadcaster 反向依赖经 ws_console.py / local_system.py 下沉 | import 方向复核；全量 pytest 绿 |
| D-28 | 孤儿 pyc（源文件已删） | 删除 backend/tests/tools 下全部 __pycache__（孤儿 pyc 均本地工件，git 零追踪）；ci.yml:81-89 backend job 加 pyc 卫生步骤（`git ls-files \| grep -E '\.pyc$\|__pycache__'` 非空 → COMMIT_FAILED，防 force-add） | CI 断言在位 |
| D-29 | 无 conftest / pytest 配置 | deployment_cache.py:72 新增公共 reset_read_cache()（与 service 层 reset_caches() 同姿态）；tests/conftest.py:21-30 autouse 函数级 fixture（逐测试清 api 层 _read_cache + service 层 probe 缓存）；pytest.ini 新建（testpaths = tests） | --setup-show 实证逐测试 SETUP/TEARDOWN；全量复跑绿 |
| D-31 | 安装版本不钉死 | install.sh:10-11,18 头部注释钉 release tag（生产安装 BRANCH=v1.x.y）；install.sh:140-142 / install.ps1:158-169 安装末打印版本信息块（branch/tag、获取时间、tarball sha、app version） | 脚本冒烟 |
| D-32 | 原生安装四脚本走未锁定 requirements | install.sh:110 / install.ps1:115 / native_install.sh / native_install.ps1 统一 `pip install --require-hashes -r requirements-lock.txt`（双轨漂移消除） | 冒烟 |
| D-33 | 部署远程步骤返回码未检查 | server_deploy.py:401 _sha256_file（1MB 分块）；:583-594 [2/5] 双端哈希（本地 sha256 → sftp.put → sftp.stat 大小比对 TAR_UPLOAD_MISMATCH → 远端 sha256sum 比对 TAR_HASH_MISMATCH，不符即中止）；:598-605 [3/5] 解压 rc!=0 → EXTRACT FAILED 中止（防截断/满盘静默滑入 build） | 4 个回归测试桩扩展（断言零改动）全绿 |
| D-34 延伸 | 开发路径无显式确认 | start.sh:23-46 / start.ps1:14-37 与生产同语义：keyless 需 env（优先）或 .env DEPLOY_ALLOW_OPEN_AUTH=1，否则 REFUSING TO START（exit 1，不拉进程）；key 在零介入；env 优先于 .env（镜像后端 settings 读取语义）；.env.example:21 文档行 | tmpdir 隔离三场景功能测试（拒绝 rc=1 未触进程 / .env=1 过门 WARNING / env key 静默过门） |
| D-35 | start.sh 非交互自杀 + 跨用户误杀面 | start.sh:58-63 is_ours 加 `ps -o user=` 与 `$(id -un)` 比对（多用户主机防误杀）；:138-141 后端超时改 50s 扩展轮询后显式 exit 1（区分进程存活端口未开/进程死亡）；:206 `[[ -t 0 ]]` 分支——非交互 stdin 改 `wait "$backendPid" || true` 常驻 | bash -n + 场景冒烟；start.ps1 同构面记残余（spec 仅点名 start.sh） |
| D-37 | ps1 无 BOM（10-23 E-9 未落实） | 3 个 .ps1 补 BOM（实测首 3 字节 efbbbf）；ci.yml:160-174 新增 ps1-bom job（逐文件 `head -c 3 \| od` 断言，非 efbbbf → 硬失败） | 3 文件实测 + CI 断言在位 |
| D-38 | key 文件遗留 + SERVER_PASS 暴露模式 | server_deploy.py:568 deploy() finally 全路径 `rm -f {KEY_FILE}`（容器 docker run 时经 --env-file 一次性捕获 key，删除安全）；SERVER_PASS 缺失指引重写（弃 `set X=x &` 内联模式——WMI 进程命令行可见，推荐 PowerShell $env: / bash `read -rs`） | 指引输出验证 |
| D-39 | 部署 env 输入零校验 | server_deploy.py:34-78 _validate_env_inputs 模块加载即 re.fullmatch 严格校验（端口 1-65535、路径 `^/[\w./\-]+$` 类、API key 限定 URL-safe 字符集——key 会进 0600 env-file 与远端 wget --header 命令、DEPLOY_TARGET/USER/CONTAINER 字符集），非法 sys.exit(1) 带字段名；:80 模块级调用 | 3 场景冒烟（注入字符拒/端口越界拒/默认通过） |
| D-41 | verify 三脆弱点 | Dockerfile 两 stage 各加 ARG/ENV VDB_BUILD_HASH；vite.config.ts define `__BUILD_HASH__`；main.tsx setAttribute data-build-hash；server_deploy.py:611 `--build-arg VDB_BUILD_HASH={tar_sha}`、:803-810 verify [4/7] 经 docker inspect Config.Env 读回 + `grep -rlF` bundle 证镜像-产物一致（无此 env 的旧镜像 → FAIL）；[1/7] 容器名 `--filter name=^$CONTAINER$` 锚定；[7/7] traceback>0 → ok=False 硬失败 | 本地真实 vite build 指纹注入 dist/assets 实证；容器端行为 CI docker job（15.2 偏差） |
| D-42 | health_watch 无升级告警、无版本管理 | tools/health_watch.sh 17→65 行重写（state 文件：line1=连续失败计数、line2=streak 起始；THRESHOLD 默认 10 超阈写 escalation 标记 + ESCALATED 日志；恢复清零清标记；crontab 仅 advisory 绝不静默改）；server_deploy.py:690,706-716 sync_health_watch 纳入部署链（SFTP 上传 /home/{USER}/bin/ 0755 + sha256 双端校验） | fake-docker 全流程（计数/升级/恢复） |
| D-43 | 容器数据卷 uid 无校验 | server_deploy.py:626-637 [4/5] `stat -c %u` 比对 host 数据目录 vs APPUSER_UID=1000（Dockerfile useradd appuser 为 python:3.12-slim 首个普通用户），不匹配 chown、chown 失败 DATA_UID_MISMATCH 中止 | 代码复核 + 回归测试 |
| D-44 | .dockerignore 未覆盖非交付物 | .dockerignore 49 行黑清单 → 17 行白名单重写（`*` + `!requirements-lock.txt` + `!backend/` + `!frontend/` + 前端内排除 node_modules/dist/.playwright-cli/home.yaml；dockerignore 语义：`*` 不跨 `/`，目录反排除后其内文件不再匹配 `*`） | 无本地 docker，验证路径 = CI docker job（15.2 偏差） |
| D-45 | npm install/ci 混用 + 无 lockfile 新鲜度检查 | start.sh:179-188 `npm ci`（永不改写 lock——旧 install 是漂移源）+ `[ package-lock.json -nt node_modules ]` POSIX 新鲜度比较；start.ps1 同构（LastWriteTimeUtc） | bash -n + 解析全过 |

### 15.2 门禁裁决记录（修复轮三）

- **D-29 timeout ini 偏差（文档化）**：审计建议含 pytest-timeout，但其不在 requirements-lock.txt——无插件时加 ini 键只产生 unknown-ini 警告，故 timeout ini 不加（pytest.ini 注释记录）；全量 635 用例 ~30s 无超时风险
- **ruff 范围对齐**：CI 实际范围 `ruff check backend/ tests/ tools/` 宽于本地门禁（此前仅 backend/），暴露轮一新增 tests 的 12 项违规（F401×1 / I001×3 / SIM117×6 / SIM105×1 / RUF059×1）——全部清零。I001 3 处为有意 facade-first import 顺序（循环导入陷阱，字母序排序会破坏），用 **import 块首行** `# noqa: I001` 锁定（noqa 置于块内其他行会触发 RUF100 且 I001 仍报——已实证）；SIM105→contextlib.suppress、RUF059→下划线改名手动修复，F401/SIM117 经 `--select` 选择性自动修复（语义安全）
- **回归测试桩扩展裁定**：server_deploy 新增远端调用序列（sha256sum / sftp.stat / _sha256_file）使 tests/test_audit_2026_10_23_batch1.py 既有 fake 崩溃（4 failed）——**只扩展桩**（_FAKE_SHA 常量 + sha256sum 分支 + sftp.stat st_size + _sha256_file patch），**既有存活断言零改动**，属行为伴随变更；4 用例恢复，全量回 635/2
- **docker 相关项无本地验证路径**：本地无 docker daemon——.dockerignore 白名单 / Dockerfile ARG-ENV / build 指纹容器端行为以 CI docker job 为验证路径；指纹链注入端（vite define → bundle 字面量）已本地真实 build 实证
- **git stash 事故教训**：本仓库 git stash 静默 no-op——基线对比一律用 `git show HEAD:<file> | ruff check --stdin-filename`，禁用 stash 做基线
- **最终独立复跑（不采信实现方数字）**：pytest **635 passed / 2 xfailed / 0 failed**；ruff `backend/ tests/ tools/` All checks passed；前端 tsc -b / lint 0 errors（3 既有 warning）/ vitest 174 passed / vite build 绿；3 个 .ps1 PARSE_OK + BOM（efbbbf）；bash -n 全过
- **2 条残留 xfail 不变**：均为 /docs 鉴权（B1 历史遗留，非本轮范围）；D-13 xfail 本轮摘除转普通回归锁
- **提交门禁红灯发现与修复（D-29 家族第三实例）**：提交前门禁复跑 `test_audit_2026_10_22_batch3.py::TestSupersedeAwaitingDriver::test_lingering_awaiting_tasks_are_failed` 转红（history delta 0≠2，单独跑绿）——`_MgrTestCase` 基类只 patch 文件路径（STATE_FILE/DATA_DIR），内存单例 `deployment_state` 的 history 仍是 import 期自真实 `data/deployment_state.json` 加载的存量，`push_history` 100 条封顶（`[-100:]` trim）→ 真实文件达上限后 delta 恒 0。修复：setUp 将单例重绑到空 tmp 状态的 `DeploymentState()`（tearDown 还原），**断言零改动**；全量复跑×2 绿。属 D-04/D-29 同类隔离缺口的潜在实例，由真实 data 文件 history 逼近 100 条上限触发
- **D-07 paramiko 5.x policy API 回归（部署前发现，部署链内修复）**：TOFU probe 首跑 known_hosts 恒 0 字节（无指纹行）——host key 回调从未触发。最小复现证实 paramiko 5.1.0 以 `missing_host_key(client, hostkey_name, key)` 调用策略（client.py L448），2.x 遗留名 `check_host_key(hostname, key)` 不再存在；只定义遗留名的策略**静默失效**（基类默认接受一切未知 key）→ 部署工具 strict/TOFU 机制整体失效（D-07 洞重开）；后端 `ssh.py` 的 `_RecordingHostKeyPolicy.missing_host_key(self, client, key, server_hostname)` 参数序亦反（首连未记录主机时握手内 AttributeError，known host 不走回调路径故潜伏）。教训：①「测试锁定实现形状而非库契约」是系统性风险（batch1 既有 fake 按错误参数序调用且注释引用 L448——同步触发语义对、参数序错）；② D-07 轮一「paramiko 本地 4 分支验证」直接调方法名、未走 paramiko 实际调用路径，且未留 committed 回归锁。修复：工具策略改名新签名（strict/TOFU 逻辑体不变）+ 后端参数序修正 + batch1 fake 同步修正 + 新建 committed 回归锁 `tests/test_audit_2026_11_04_host_key_policy.py`（3 用例：strict 拒未知 key / TOFU 持久化并打印 SHA256 指纹 / 持久化失败抛 SSHException）；门禁 642 passed / 2 xfailed

### 15.3 运维提示（修复轮三新增）

1. **D-34 延伸——开发路径也显式确认**：start.sh/start.ps1 无 key 且无 DEPLOY_ALLOW_OPEN_AUTH=1 → REFUSING TO START（exit 1，不拉后端）；直跑 uvicorn（不经 start 脚本）维持 import 期 WARNING（10-16 B1 可信内网姿态）
2. **D-32 原生安装改 lock+哈希**：requirements-lock.txt 缺当前平台 wheel 即硬失败（此前静默 install 漂移）——新增依赖必须同步 lock 文件
3. **D-41 旧镜像 verify [4/7] 会 FAIL**：无 VDB_BUILD_HASH env 的镜像（本轮代码前构建）判定构建指纹缺失——本轮代码后首次部署必须重建镜像（预期行为，非回归）
4. **D-42 watcher 纳入部署链**：部署自动上传 tools/health_watch.sh 至目标机并 sha256 双端校验；crontab 条目需生产目标机人工落实（脚本仅 advisory，绝不静默改 crontab）
5. **D-43 数据目录属主**：生产数据目录须属 uid 1000（appuser）；不匹配时部署自动 chown 并复核，失败即中止
6. **D-38 凭据注入**：DEPLOY_API_KEY/SERVER_PASS 建议经 PowerShell `$env:` / bash `read -rs` 注入（勿经 shell 历史或进程命令行）；部署完成后 key 文件自动删除
7. **D-37 CI 硬断言**：.ps1 的 BOM 现为 CI 断言项——后续编辑工具必须保留 BOM，否则 commit 被 CI 拦截

### 15.4 残余与待裁决（修复轮三后）

- **D-36（已裁决接受，维持记录）**：基础镜像浮动 tag + ipmitool 未钉死（威胁模型内接受项，digest pin 留待后续）
- **start.ps1 的 D-35 同构面**：ps1 侧 timeout-continue / ReadKey 内联模式未列审计 spec（OPS-08 仅点名 start.sh），维持残余
- **D-41/D-44 容器端行为**：本地无 docker，最终以 CI docker job 验证
- **45 项缺陷全部有处置**：44 项已修复/已锁定，1 项（D-36）已裁决接受——**无剩余待裁决项**

### 15.5 部署链执行记录（2026-11-04，目标 10.131.1.9）

- **门禁复跑 + commit + push**：全量 pytest 642 passed / 2 xfailed；ruff `backend/ tests/ tools/` 全绿；commit `4fbf553`（4 文件：工具策略改名 + 后端参数序 + batch1 fake + 新回归锁）；工具 `push()`（line gate + worktree 干净断言）→ gitea master `PUSH_OK`
- **TOFU 首连落盘**：`data/ssh_known_hosts` 由 0 字节 → 93 字节（ssh-ed25519，10.131.1.9）；指纹 `SHA256:bjN/mSwWK6gx6HPI/OOJnEkaFN4DD3z6iDv9d6fKgQ8=`（从落盘文件独立复算一致）
- **带外核对已闭环（2026-11-04 17:35）**：操作员在目标机执行 `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` → `256 SHA256:bjN/mSwWK6gx6HPI/OOJnEkaFN4DD3z6iDv9d6fKgQ8 root@server (ED25519)`，与落盘指纹逐字符一致——此后所有连接走 strict 模式，host key 变更即 `HOST_KEY_CHANGED` 拒连
- **deploy**：`DEPLOY_OK vllm-dashboard:v4fbf553-20261104-171746`（tag = HEAD short + wallclock）；5/5 段全过——tar 330KB / SFTP 上传 sha256 两端核验 / 服务端 docker build / 容器切换 / health gate `HEALTHY`（version 1.3.0，console_sessions=1 活跃会话保持）
- **verify 7/7**：容器新 tag healthy / /health local=prod=1.3.0 / config-server HTTP 200 / bundle 指纹 `index-CqOGk4bQ.js` 与上传哈希 3cda8cf82ef616ed… 一致 / 模型 unsloth/Qwen3.8-27B-NVFP4 running / http+ssh connected / 日志 traceback=0 error=0
- **D-42 crontab**：deploy 输出确认目标机 crontab 条目存在（15.3-4 的人工落实项在本机闭环）
- **姿态**：生产维持 keyless（D-34 open-auth；`DEPLOY_ALLOW_OPEN_AUTH=1` 显式传入容器 env——D-34 传递链真实环境验证通过）；本次未生成 key 文件，无 D-38 清理项
