param(
    [switch]$SkipTests,
    [switch]$UseChinaMirrors
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$BackendDir = Join-Path $Root "apps\backend"
$DesktopDir = Join-Path $Root "apps\desktop"
$VenvPython = Join-Path $BackendDir ".venv\Scripts\python.exe"

Write-Host "=== BetterColab 一键打包 Windows 独立应用 (.exe) ===" -ForegroundColor Cyan

# 1. 检查 Python 虚拟环境
if (-not (Test-Path $VenvPython)) {
    Write-Host "[1/4] 初始化后端虚拟环境并安装依赖..." -ForegroundColor Yellow
    Push-Location $BackendDir
    python -m venv .venv
    $pipArgs = @("-m", "pip", "install", "-e", ".[test,build]")
    if ($UseChinaMirrors) {
        $pipArgs += @("-i", "https://pypi.tuna.tsinghua.edu.cn/simple")
    }
    & $VenvPython @pipArgs
    if ($LASTEXITCODE -ne 0) { throw "后端依赖安装失败" }
    Pop-Location
}

# 2. 运行后端 62 项契约测试
if (-not $SkipTests) {
    Write-Host "[2/4] 运行后端 pytest 验收测试..." -ForegroundColor Yellow
    Push-Location $BackendDir
    & $VenvPython -m pytest
    if ($LASTEXITCODE -ne 0) { throw "后端测试未全部通过，停止打包" }
    Pop-Location
}

# 3. 打包后端 PyInstaller sidecar 并拷入 Tauri binaries/
Write-Host "[3/4] 打包 FastAPI sidecar (.exe)..." -ForegroundColor Yellow
& (Join-Path $BackendDir "scripts\build-sidecar.ps1") -Python $VenvPython -CopyToTauri
if ($LASTEXITCODE -ne 0) { throw "sidecar 打包失败" }

# 4. 安装前端依赖并执行 Tauri v2 正式发行构建
Write-Host "[4/4] 构建 Tauri v2 桌面安装程序..." -ForegroundColor Yellow
Push-Location $DesktopDir
if (-not (Test-Path "node_modules")) {
    if ($UseChinaMirrors) {
        npm install --registry=https://registry.npmmirror.com
    } else {
        npm install
    }
    if ($LASTEXITCODE -ne 0) { throw "前端 npm install 失败" }
}
npm run tauri build -- --config src-tauri/tauri.release.conf.json
if ($LASTEXITCODE -ne 0) { throw "Tauri 构建失败" }
Pop-Location

Write-Host ""
Write-Host "打包成功！成品位置：" -ForegroundColor Green
Write-Host "  便携运行目录: $DesktopDir\src-tauri\target\release\bettercolab.exe"
Write-Host "  安装包目录:   $DesktopDir\src-tauri\target\release\bundle\"
