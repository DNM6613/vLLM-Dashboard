#!/bin/bash
# vLLM-Dashboard 一行安装器（Linux / macOS）
#
#   curl -fsSL https://cdn.jsdelivr.net/gh/DNM6613/vLLM-Dashboard@master/install.sh | bash
#
# 可选参数: 安装目录（默认 ~/vLLM-Dashboard）
# 可选环境变量: VLLM_DASHBOARD_REPO（默认内网 Gitea 镜像 https://10.131.1.14/uforce/vLLM-Dashboard，
#               可改 https://github.com/DNM6613/vLLM-Dashboard；IP 主机需另设
#               VLLM_DASHBOARD_CACERT=/path/ca.crt 或 VLLM_DASHBOARD_INSECURE=1）、
#               VLLM_DASHBOARD_BRANCH（默认 master；**生产安装请钉死 release
#               tag**：VLLM_DASHBOARD_BRANCH=v1.x.y —— branch 在两次发布之间
#               是未验证的移动靶，审计 2026-11-04 D-31）、
#               VLLM_DASHBOARD_SHA256（tarball 期望 SHA256；源不提供 Archive-Sha256
#               响应头时为必需，否则安装中止——审计 2026-11-04 D-05）
set -euo pipefail

REPO="${VLLM_DASHBOARD_REPO:-https://10.131.1.14/uforce/vLLM-Dashboard}"
BRANCH="${VLLM_DASHBOARD_BRANCH:-master}"
INSTALL_DIR="${1:-$HOME/vLLM-Dashboard}"

echo "========================================"
echo "  vLLM-Dashboard 安装脚本 (Linux / macOS)"
echo "========================================"

echo -e "\n[1/5] 获取源码..."
# 已有安装标记：native_install.sh（2026-10-22 INF-4 由 deploy.sh 改名，
# 旧安装目录里还是 deploy.sh，两个名都认）。
if [ -f "$INSTALL_DIR/native_install.sh" ] || [ -f "$INSTALL_DIR/deploy.sh" ]; then
    # Audit 2026-10-22 INF-14: an existing install is NOT upgraded by this
    # script — say so explicitly and tell the user how to actually upgrade.
    echo "  ✓ 发现已有安装: $INSTALL_DIR（跳过下载）"
    echo "  ⚠ 本脚本不会升级已有安装。要升级请到 $INSTALL_DIR 执行:"
    echo "      git fetch && git checkout master && git pull"
    echo "    或删除 $INSTALL_DIR 后重跑本脚本（全量重装，.env 会丢失）。"
else
    tmpTar=$(mktemp)
    tmpHeaders=$(mktemp)
    trap 'rm -f "$tmpTar" "$tmpHeaders"' EXIT
    echo "  下载 $REPO (branch: $BRANCH) ..."
    CURL_ARGS=(-fsSL)
    repoHost="${REPO#*://}"; repoHost="${repoHost%%/*}"
    if [[ "$repoHost" =~ ^[0-9.]+$ ]]; then
        # 内网 IP 主机：TLS 校验必须显式选择，不再默认关闭
        if [ -n "${VLLM_DASHBOARD_CACERT:-}" ]; then
            CURL_ARGS+=(--cacert "$VLLM_DASHBOARD_CACERT")
        elif [ "${VLLM_DASHBOARD_INSECURE:-}" = "1" ]; then
            echo "  ⚠ VLLM_DASHBOARD_INSECURE=1：跳过 TLS 证书校验（不建议）"
            CURL_ARGS+=(-k)
        else
            echo "  ✗ 仓库为 IP 主机：请设置 VLLM_DASHBOARD_CACERT=/path/ca.crt（推荐）"
            echo "    或 VLLM_DASHBOARD_INSECURE=1 跳过 TLS 校验（不建议）"
            exit 1
        fi
    fi
    curl "${CURL_ARGS[@]}" "$REPO/archive/$BRANCH.tar.gz" -o "$tmpTar" -D "$tmpHeaders"
    # 完整性校验（审计 2026-11-04 D-05：无校验和即失败——不再"跳过校验"）
    # 期望 sha256 按优先级取自：
    #   1) Archive-Sha256 响应头（GitHub 提供）；
    #   2) 环境变量 VLLM_DASHBOARD_SHA256（操作者显式提供）；
    #   3) 两者皆无 → 中止，绝不安装未经校验的 tarball。
    expectedSha=$(grep -i '^Archive-Sha256:' "$tmpHeaders" | head -n1 | tr -d '\r' | awk '{print tolower($2)}' || true)
    if [ -z "$expectedSha" ]; then
        # 与 Archive-Sha256 头/ps1 侧对齐：小写归一 + trim 首尾空白
        # （certutil 等工具输出大写十六进制；bash 3.2 兼容，勿用 ${VAR,,}）
        expectedSha=$(printf '%s' "${VLLM_DASHBOARD_SHA256:-}" | tr '[:upper:]' '[:lower:]' | tr -d ' \t\r\n')
        if [ -z "$expectedSha" ]; then
            echo "  [FAIL] 无法执行完整性校验：源 $REPO 不提供 Archive-Sha256 响应头，且未设置 VLLM_DASHBOARD_SHA256。"
            echo "         请任选以下一种方式解决后重试："
            echo "           1) export VLLM_DASHBOARD_SHA256=<tarball sha256>（值从发布方/发布说明获取）；或"
            echo "           2) 改用提供 Archive-Sha256 响应头的源（如 https://github.com/DNM6613/vLLM-Dashboard）。"
            exit 1
        fi
        echo "  [WARN] 源未提供 Archive-Sha256 头，使用 VLLM_DASHBOARD_SHA256 校验"
    fi
    if command -v sha256sum &> /dev/null; then
        actualSha=$(sha256sum "$tmpTar" | awk '{print $1}')
    else
        actualSha=$(shasum -a 256 "$tmpTar" | awk '{print $1}')
    fi
    if [ "$actualSha" != "$expectedSha" ]; then
        echo "  ✗ Tarball SHA256 不匹配（镜像可能被篡改）"
        echo "    expected: $expectedSha"
        echo "    actual:   $actualSha"
        exit 1
    fi
    echo "  ✓ SHA256 校验通过"
    mkdir -p "$INSTALL_DIR"
    tar xzf "$tmpTar" -C "$INSTALL_DIR" --strip-components=1
    echo "  ✓ 源码已解压到 $INSTALL_DIR"
fi
cd "$INSTALL_DIR"

echo -e "\n[2/5] 检查 Python 安装..."
if command -v python3 &> /dev/null; then
    PYTHON_VERSION=$(python3 --version)
    echo "  ✓ Python 已安装: $PYTHON_VERSION"
else
    echo "  ✗ Python 未安装"
    echo "  请先安装 Python 3.10+: https://www.python.org/downloads/"
    exit 1
fi

echo -e "\n[3/5] 创建虚拟环境并安装依赖..."
python3 -m venv venv
source venv/bin/activate
python -m pip install --upgrade pip
# Audit 2026-11-04 D-32: locked + hash-verified install — the SAME posture
# as the Dockerfile and CI. Before this the native path used requirements.txt
# (all `>=` floors) and drifted from the pinned container track over time.
pip install --require-hashes -r requirements-lock.txt
echo "  ✓ 依赖安装成功（lock + 哈希校验，与容器/CI 同轨）"

echo -e "\n[4/5] 创建配置文件..."
if [ ! -f ".env" ]; then
    cp .env.example .env
    echo "  ✓ 配置文件已创建 (.env)"
    echo "  请编辑 .env 文件配置您的参数"
else
    echo "  ✓ 配置文件已存在"
fi

echo -e "\n[5/5] 构建前端（原生部署需要前端产物，否则 5174 仅 API + /docs）..."
if [ -d "frontend" ] && command -v node &> /dev/null && command -v npm &> /dev/null; then
    (cd frontend && npm ci && npm run build)
    if [ -f static/index.html ]; then
        rm -rf static
    elif [ -d static ]; then
        echo "  ⚠ static/ 存在但缺少 index.html，已备份为 static.bak.$(date +%s)"
        mv static "static.bak.$(date +%s)"
    fi
    cp -r frontend/dist static
    echo "  ✓ 前端构建完成（frontend/dist -> static/，STATIC_DIR 默认指向）"
else
    echo "  ⚠ node/npm 不可用或 frontend 目录缺失，已跳过前端构建"
    echo "  原生部署需先构建前端，否则 http://localhost:5174 仅提供 API 与 /docs"
    echo "  安装 Node.js 18+ 后重跑本脚本，或手动执行: cd frontend && npm ci && npm run build && cp -r dist ../static"
fi

# Audit 2026-11-04 D-31: the tarball carries no .git info, so print
# everything an operator needs to audit WHAT was installed — branch/tag
# used, fetch time, the verified sha256, and the app version. A branch is
# a moving target; pin production installs to a release tag.
appVer=$(grep -oE '__version__ = "[^"]+"' backend/__init__.py 2>/dev/null | head -n1 | cut -d'"' -f2 || true)
echo -e "\n安装版本信息 (审计 2026-11-04 D-31):"
echo "  branch/tag:   $BRANCH  （生产安装请钉死 release tag: VLLM_DASHBOARD_BRANCH=v1.x.y）"
echo "  获取时间:     $(date '+%F %T %Z')"
echo "  tarball sha:  ${actualSha:-<已有安装，跳过下载>}"
echo "  app version:  ${appVer:-?}  (backend/__init__.py)"

echo -e "\n========================================"
echo "  安装完成!"
echo "========================================"
echo -e "\n启动服务:"
echo "  cd $INSTALL_DIR"
echo "  bash start.sh"
echo -e "\n或手动:"
echo "  source venv/bin/activate"
echo "  uvicorn backend.main:app --host 0.0.0.0 --port 5174"
echo -e "\n访问地址:"
echo -e "  http://localhost:5174"
echo -e "  http://localhost:5174/docs (Swagger API)"
