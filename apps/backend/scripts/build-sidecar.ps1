param(
    [string]$Python = "python",
    [string]$OutputDirectory,
    [switch]$CopyToTauri
)
$ErrorActionPreference = "Stop"
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT -or
    [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString() -ne "X64") {
    throw "Build this sidecar on 64-bit x64 Windows. PyInstaller does not cross-compile."
}
$backend = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$root = (Resolve-Path (Join-Path $backend "../..")).Path
if (-not $OutputDirectory) { $OutputDirectory = Join-Path $backend "dist" }
$OutputDirectory = [System.IO.Path]::GetFullPath($OutputDirectory)
$name = "bettercolab-backend-x86_64-pc-windows-msvc"
$required = @(
    "shared/schemas/openapi.yaml",
    "shared/schemas/ws-events.schema.json",
    "shared/schemas/model-manifest.schema.json",
    "shared/recipes/catalog.v1.json"
)
foreach ($item in $required) {
    if (-not (Test-Path (Join-Path $root $item) -PathType Leaf)) { throw "Missing exact contract: $item" }
}
Push-Location $backend
try {
    & $Python -c "import platform,struct,sys; assert sys.version_info >= (3,11) and struct.calcsize('P') == 8 and platform.machine().upper() in ('AMD64','X86_64'), 'Need 64-bit x64 Python 3.11+'"
    if ($LASTEXITCODE -ne 0) { throw "Unsupported build environment" }
    $pinned = & $Python -c "from importlib.metadata import version; print(version('PyInstaller'))"
    if ($LASTEXITCODE -ne 0 -or $pinned -ne "6.13.0") { throw "Install the pinned build extra first: python -m pip install '.[build]'" }
    $pyi = @(
        '--noconfirm','--clean','--onefile','--name',$name,
        '--distpath',$OutputDirectory,'--paths',(Join-Path $backend 'src'),
        '--hidden-import','uvicorn.logging','--hidden-import','uvicorn.loops.auto',
        '--hidden-import','uvicorn.protocols.http.auto','--hidden-import','uvicorn.protocols.websockets.auto',
        '--hidden-import','uvicorn.lifespan.on','--hidden-import','uvicorn.lifespan.off',
        '--hidden-import','uvicorn.loops.asyncio','--hidden-import','uvicorn.protocols.http.h11_impl',
        '--hidden-import','uvicorn.protocols.websockets.websockets_impl',
        '--collect-submodules','keyring.backends','--collect-submodules','websockets',
        '--copy-metadata','keyring','--hidden-import','keyring.backends.Windows',
        '--collect-submodules','win32ctypes',
        '--add-data', "$(Join-Path $root 'shared/schemas');shared/schemas",
        '--add-data', "$(Join-Path $root 'shared/recipes');shared/recipes",
        '--add-data', "$(Join-Path $backend 'src/bettercolab_backend/weight_verifier.py');bettercolab_backend",
        '--add-data', "$(Join-Path $backend 'src/bettercolab_backend/cleanup.py');bettercolab_backend",
        '--add-data', "$(Join-Path $backend 'src/bettercolab_backend/downloader.py');bettercolab_backend",
        '--add-data', "$(Join-Path $backend 'src/bettercolab_backend/native_worker.py');bettercolab_backend",
        '--add-data', "$(Join-Path $backend 'src/bettercolab_backend/cloud_worker.py');bettercolab_backend",
        '--add-data', "$(Join-Path $backend 'src/bettercolab_backend/output_worker.py');bettercolab_backend",
        (Join-Path $PSScriptRoot "sidecar_entry.py")
    )
    & $Python -m PyInstaller @pyi
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }
    $exe = Join-Path $OutputDirectory "$name.exe"
    if (-not (Test-Path $exe -PathType Leaf)) { throw "Expected sidecar artifact is missing" }
    if ($CopyToTauri) {
        $binaries = Join-Path $root "apps/desktop/src-tauri/binaries"
        New-Item -ItemType Directory -Path $binaries -Force | Out-Null
        & $Python (Join-Path $PSScriptRoot "stage_runtime.py") $binaries
        if ($LASTEXITCODE -ne 0) { throw "Runtime staging failed" }
        Copy-Item -LiteralPath $exe -Destination (Join-Path $binaries "$name.exe")
    }
    Get-FileHash -Algorithm SHA256 -LiteralPath $exe
}
finally {
    Pop-Location
}
