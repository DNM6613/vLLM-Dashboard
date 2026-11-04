# vLLM-Dashboard 一行安装器（Windows）
#
#   curl -fsSL https://cdn.jsdelivr.net/gh/DNM6613/vLLM-Dashboard@master/install.ps1 -o $env:TEMP\vd-install.ps1
#   powershell -ExecutionPolicy Bypass -File $env:TEMP\vd-install.ps1
#
# 可选参数: 安装目录（默认 %USERPROFILE%\vLLM-Dashboard）
# 可选环境变量: VLLM_DASHBOARD_REPO（默认内网 Gitea 镜像 https://10.131.1.14/uforce/vLLM-Dashboard，
#               可改 https://github.com/DNM6613/vLLM-Dashboard；IP 主机需另设
#               VLLM_DASHBOARD_CACERT=/path/ca.crt 或 VLLM_DASHBOARD_INSECURE=1）、
#               VLLM_DASHBOARD_BRANCH（默认 master；**生产安装请钉死 release
#               tag**：VLLM_DASHBOARD_BRANCH=v1.x.y —— branch 在两次发布之间
#               是未验证的移动靶，审计 2026-11-04 D-31）、
#               VLLM_DASHBOARD_SHA256（tarball 期望 SHA256；源不提供 Archive-Sha256
#               响应头时为必需，否则安装中止——审计 2026-11-04 D-05）
param([string]$InstallDir = "")

$ErrorActionPreference = "Stop"

$Repo = if ($env:VLLM_DASHBOARD_REPO) { $env:VLLM_DASHBOARD_REPO } else { "https://10.131.1.14/uforce/vLLM-Dashboard" }
$Branch = if ($env:VLLM_DASHBOARD_BRANCH) { $env:VLLM_DASHBOARD_BRANCH } else { "master" }
if (-not $InstallDir) { $InstallDir = Join-Path $env:USERPROFILE "vLLM-Dashboard" }

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "  vLLM-Dashboard 安装脚本 (Windows)" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan

Write-Host "`n[1/5] 获取源码..." -ForegroundColor Yellow
# 已有安装标记：native_install.sh（2026-10-22 INF-4 由 deploy.sh 改名，
# 旧安装目录里还是 deploy.sh，两个名都认）。
if ((Test-Path (Join-Path $InstallDir "native_install.sh")) -or (Test-Path (Join-Path $InstallDir "deploy.sh"))) {
    # Audit 2026-10-22 INF-14: an existing install is NOT upgraded by this
    # script — say so explicitly and tell the user how to actually upgrade.
    Write-Host "  ✓ 发现已有安装: $InstallDir（跳过下载）" -ForegroundColor Green
    Write-Host "  ⚠ 本脚本不会升级已有安装。要升级请到 $InstallDir 执行:" -ForegroundColor Yellow
    Write-Host "      git fetch; git checkout master; git pull" -ForegroundColor Yellow
    Write-Host "    或删除 $InstallDir 后重跑本脚本（全量重装，.env 会丢失）。" -ForegroundColor Yellow
} else {
    $tmpTar = Join-Path $env:TEMP "vllm-dashboard-install.tar.gz"
    $tmpHeaders = Join-Path $env:TEMP "vllm-dashboard-install.headers"
    Write-Host "  下载 $Repo (branch: $Branch) ..."
    $repoHost = ($Repo -replace '^https?://', '') -replace '/.*$', ''
    $curlArgs = @('-fsSL')
    if ($repoHost -match '^(\d{1,3}\.){3}\d{1,3}$') {
        # 内网 IP 主机：TLS 校验必须显式选择，不再默认关闭
        $caCert = $env:VLLM_DASHBOARD_CACERT
        if ($caCert) {
            $curlArgs += @('--cacert', $caCert)
        } elseif ($env:VLLM_DASHBOARD_INSECURE -eq '1') {
            Write-Host "  ⚠ VLLM_DASHBOARD_INSECURE=1：跳过 TLS 证书校验（不建议）" -ForegroundColor Yellow
            $curlArgs += '-k'
        } else {
            Write-Host "  ✗ 仓库为 IP 主机：请设置 VLLM_DASHBOARD_CACERT=/path/ca.crt（推荐）" -ForegroundColor Red
            Write-Host "    或 VLLM_DASHBOARD_INSECURE=1 跳过 TLS 校验（不建议）" -ForegroundColor Red
            exit 1
        }
    }
    curl.exe @curlArgs "$Repo/archive/$Branch.tar.gz" -o $tmpTar -D $tmpHeaders
    if ($LASTEXITCODE -ne 0) { Write-Host "  ✗ 下载失败" -ForegroundColor Red; exit 1 }
    # 完整性校验（审计 2026-11-04 D-05：无校验和即失败——不再"跳过校验"）
    # 期望 sha256 按优先级取自：
    #   1) Archive-Sha256 响应头（GitHub 提供）；
    #   2) 环境变量 VLLM_DASHBOARD_SHA256（操作者显式提供）；
    #   3) 两者皆无 → 中止，绝不安装未经校验的 tarball。
    $headerLine = Get-Content $tmpHeaders -ErrorAction SilentlyContinue | Where-Object { $_ -match '^Archive-Sha256:' } | Select-Object -First 1
    if ($headerLine) {
        $expectedSha = (($headerLine -split ':', 2)[1]).Trim().ToLower()
    } else {
        $expectedSha = "$env:VLLM_DASHBOARD_SHA256".Trim().ToLower()
        if (-not $expectedSha) {
            Write-Host "  [FAIL] 无法执行完整性校验：源 $Repo 不提供 Archive-Sha256 响应头，且未设置 VLLM_DASHBOARD_SHA256。" -ForegroundColor Red
            Write-Host '         请任选以下一种方式解决后重试：' -ForegroundColor Red
            Write-Host '           1) $env:VLLM_DASHBOARD_SHA256=<tarball sha256>（值从发布方/发布说明获取）；或' -ForegroundColor Red
            Write-Host '           2) 改用提供 Archive-Sha256 响应头的源（如 https://github.com/DNM6613/vLLM-Dashboard）。' -ForegroundColor Red
            exit 1
        }
        Write-Host "  [WARN] 源未提供 Archive-Sha256 头，使用 VLLM_DASHBOARD_SHA256 校验" -ForegroundColor Yellow
    }
    $actualSha = (Get-FileHash -Algorithm SHA256 -Path $tmpTar).Hash.ToLower()
    if ($actualSha -ne $expectedSha) {
        Write-Host "  ✗ Tarball SHA256 不匹配（镜像可能被篡改）" -ForegroundColor Red
        Write-Host "    expected: $expectedSha" -ForegroundColor Red
        Write-Host "    actual:   $actualSha" -ForegroundColor Red
        exit 1
    }
    Write-Host "  ✓ SHA256 校验通过" -ForegroundColor Green
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    tar.exe -xzf $tmpTar -C $InstallDir --strip-components=1
    Remove-Item $tmpTar, $tmpHeaders -ErrorAction SilentlyContinue
    Write-Host "  ✓ 源码已解压到 $InstallDir" -ForegroundColor Green
}
Set-Location $InstallDir

Write-Host "`n[2/5] 检查 Python 安装..." -ForegroundColor Yellow
$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pyCmd) {
    Write-Host "  ✗ Python 未安装或未添加到 PATH" -ForegroundColor Red
    Write-Host "  请先安装 Python 3.10+: https://www.python.org/downloads/" -ForegroundColor Red
    exit 1
}
$pythonVersion = (python --version 2>&1)
if ($LASTEXITCODE -ne 0) {
    Write-Host "  ✗ Python 不可用（可能是 Microsoft Store 占位程序）: $pythonVersion" -ForegroundColor Red
    Write-Host "  请先安装 Python 3.10+: https://www.python.org/downloads/" -ForegroundColor Red
    exit 1
}
Write-Host "  ✓ Python 已安装: $pythonVersion" -ForegroundColor Green

Write-Host "`n[3/5] 创建虚拟环境并安装依赖..." -ForegroundColor Yellow
python -m venv venv
& ".\venv\Scripts\Activate.ps1"
python -m pip install --upgrade pip
# Audit 2026-11-04 D-32: locked + hash-verified install — the SAME posture
# as the Dockerfile and CI (requirements.txt was `>=`-floor only and let
# the native track drift from the pinned container track over time).
pip install --require-hashes -r requirements-lock.txt
if ($LASTEXITCODE -eq 0) {
    Write-Host "  ✓ 依赖安装成功" -ForegroundColor Green
} else {
    Write-Host "  ✗ 依赖安装失败" -ForegroundColor Red
    exit 1
}

Write-Host "`n[4/5] 创建配置文件..." -ForegroundColor Yellow
if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "  ✓ 配置文件已创建 (.env)" -ForegroundColor Green
    Write-Host "  请编辑 .env 文件配置您的参数" -ForegroundColor Yellow
} else {
    Write-Host "  ✓ 配置文件已存在" -ForegroundColor Green
}

Write-Host "`n[5/5] 构建前端（原生部署需要前端产物，否则 5174 仅 API + /docs）..." -ForegroundColor Yellow
if ((Test-Path "frontend") -and (Get-Command node -ErrorAction SilentlyContinue) -and (Get-Command npm -ErrorAction SilentlyContinue)) {
    Push-Location frontend
    try {
        npm ci
        npm run build
    } finally {
        Pop-Location
    }
    if (Test-Path "static\index.html") {
        Remove-Item -Recurse -Force "static"
    } elseif (Test-Path "static") {
        $bak = "static.bak.$([DateTimeOffset]::Now.ToUnixTimeSeconds())"
        Move-Item "static" $bak
        Write-Host "  ⚠ static\ 存在但缺少 index.html，已备份为 $bak" -ForegroundColor Yellow
    }
    Copy-Item -Recurse "frontend\dist" "static"
    Write-Host "  ✓ 前端构建完成（frontend/dist -> static\，STATIC_DIR 默认指向）" -ForegroundColor Green
} else {
    Write-Host "  ⚠ node/npm 不可用或 frontend 目录缺失，已跳过前端构建" -ForegroundColor Yellow
    Write-Host "  原生部署需先构建前端，否则 http://localhost:5174 仅提供 API 与 /docs" -ForegroundColor Yellow
    Write-Host "  安装 Node.js 18+ 后重跑本脚本，或手动执行: cd frontend; npm ci; npm run build; Copy-Item -Recurse dist ..\static" -ForegroundColor Yellow
}

# Audit 2026-11-04 D-31: the tarball carries no .git info, so print
# everything an operator needs to audit WHAT was installed — branch/tag
# used, fetch time, the verified sha256, and the app version.
$appVer = ""
$verFile = Join-Path (Get-Location) "backend\__init__.py"
if (Test-Path $verFile) {
    $m = Select-String -Path $verFile -Pattern '__version__ = "([^"]+)"' | Select-Object -First 1
    if ($m) { $appVer = $m.Matches[0].Groups[1].Value }
}
Write-Host "`n安装版本信息 (审计 2026-11-04 D-31):" -ForegroundColor Cyan
Write-Host "  branch/tag:   $Branch  （生产安装请钉死 release tag: VLLM_DASHBOARD_BRANCH=v1.x.y）" -ForegroundColor Gray
Write-Host "  获取时间:     $([DateTimeOffset]::Now.ToString('yyyy-MM-dd HH:mm:ss zzz'))" -ForegroundColor Gray
$shaDisplay = if ($actualSha) { $actualSha } else { "<已有安装，跳过下载>" }
Write-Host "  tarball sha:  $shaDisplay" -ForegroundColor Gray
Write-Host "  app version:  $appVer  (backend/__init__.py)" -ForegroundColor Gray

Write-Host "`n========================================" -ForegroundColor Cyan
Write-Host "  安装完成!" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan
Write-Host "`n启动服务:" -ForegroundColor White
Write-Host "  cd $InstallDir" -ForegroundColor Gray
Write-Host "  .\start.ps1" -ForegroundColor Gray
Write-Host "`n或手动:" -ForegroundColor White
Write-Host "  .\venv\Scripts\activate" -ForegroundColor Gray
Write-Host "  uvicorn backend.main:app --host 0.0.0.0 --port 5174" -ForegroundColor Gray
Write-Host "`n访问地址:" -ForegroundColor White
Write-Host "  http://localhost:5174" -ForegroundColor Cyan
Write-Host "  http://localhost:5174/docs (Swagger API)" -ForegroundColor Cyan
