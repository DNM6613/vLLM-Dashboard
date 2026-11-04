
# Audit 2026-10-22 INF-4 (user ruling): renamed from deploy.ps1 — this
# script installs a LOCAL NATIVE uvicorn instance (venv + local static\).
# It is NOT the production path; the production docker deploy is
# tools/server_deploy.py. (Comment before any statement: PowerShell would
# otherwise execute a bare string as an expression and print it.)

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "  vLLM-Dashboard 本地原生安装脚本" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan
Write-Host "  ⚠ 注意：本脚本只做本地原生安装（venv + uvicorn + 本地 static\），" -ForegroundColor Yellow
Write-Host "    不触碰生产 docker 容器。" -ForegroundColor Yellow
Write-Host "    生产部署（10.131.1.9 docker 容器）请改用 tools/server_deploy.py。" -ForegroundColor Yellow

Write-Host "`n[1/5] 检查 Python 安装..." -ForegroundColor Yellow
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

Write-Host "`n[2/5] 创建虚拟环境..." -ForegroundColor Yellow
if (Test-Path "venv") {
    Write-Host "  发现已有虚拟环境，是否删除重建? (y/n)" -ForegroundColor Yellow
    $choice = Read-Host
    if ($choice -eq "y") {
        Remove-Item -Recurse -Force "venv"
        python -m venv venv
        Write-Host "  ✓ 虚拟环境已重建" -ForegroundColor Green
    }
} else {
    python -m venv venv
    Write-Host "  ✓ 虚拟环境已创建" -ForegroundColor Green
}

Write-Host "`n[3/5] 安装依赖..." -ForegroundColor Yellow
& ".\venv\Scripts\Activate.ps1"
python -m pip install --upgrade pip
# Audit 2026-11-04 D-32: locked + hash-verified install (Dockerfile/CI
# posture) — the `>=`-floor requirements.txt let the native track drift
# from the pinned container track.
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

Write-Host "`n========================================" -ForegroundColor Cyan
Write-Host "  本地原生安装完成!" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan
Write-Host "`n启动服务:" -ForegroundColor White
Write-Host "  .\venv\Scripts\activate" -ForegroundColor Gray
Write-Host "  python -m backend.main" -ForegroundColor Gray
Write-Host "`n或使用 uvicorn:" -ForegroundColor White
Write-Host "  uvicorn backend.main:app --host 0.0.0.0 --port 5174 --reload" -ForegroundColor Gray
Write-Host "`n访问地址:" -ForegroundColor White
Write-Host "  http://localhost:5174" -ForegroundColor Cyan
Write-Host "  http://localhost:5174/docs (Swagger API)" -ForegroundColor Cyan
