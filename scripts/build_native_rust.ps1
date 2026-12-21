param(
    [Parameter(Mandatory = $true)]
    [string]$WorkspaceRoot,
    [string]$PythonExe = '',
    [switch]$ForceRebuild
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$OutputEncoding = [Console]::OutputEncoding

$root = [System.IO.Path]::GetFullPath($WorkspaceRoot)
$crateRoot = Join-Path $root 'native\agentpark_native'
$manifestPath = Join-Path $crateRoot 'Cargo.toml'
$targetPyd = Join-Path $root 'src\native\_agentpark_native.pyd'

if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
    throw "Native Rust crate manifest is missing: $manifestPath"
}

function Test-NativeExtensionUpToDate {
    if ($ForceRebuild -or -not (Test-Path -LiteralPath $targetPyd -PathType Leaf)) {
        return $false
    }
    $binTime = (Get-Item -LiteralPath $targetPyd).LastWriteTimeUtc
    foreach ($item in @(
        (Join-Path $crateRoot 'Cargo.toml'),
        (Join-Path $crateRoot 'Cargo.lock'),
        (Join-Path $crateRoot 'src')
    )) {
        if (-not (Test-Path -LiteralPath $item)) { continue }
        $entry = Get-Item -LiteralPath $item
        if ($entry.PSIsContainer) {
            foreach ($file in Get-ChildItem -LiteralPath $item -Recurse -File) {
                if ($file.LastWriteTimeUtc -gt $binTime) { return $false }
            }
        } elseif ($entry.LastWriteTimeUtc -gt $binTime) {
            return $false
        }
    }
    return $true
}

if (Test-NativeExtensionUpToDate) {
    Write-Host "[INFO] Native Rust Computer Use extension already up to date: $targetPyd"
    exit 0
}

$cargoHome = if ($env:CARGO_HOME) { $env:CARGO_HOME } else { Join-Path $env:USERPROFILE '.cargo' }
$cargoBin = Join-Path $cargoHome 'bin'
if (Test-Path -LiteralPath $cargoBin -PathType Container) {
    $env:Path = "$cargoBin;$env:Path"
}
$cargoCmd = Get-Command cargo -ErrorAction SilentlyContinue
if (-not $cargoCmd) {
    throw 'Rust cargo toolchain not found. Install Rust via winget install Rustlang.Rustup and re-run.'
}

if (-not $PythonExe) {
    $venvPy = Join-Path $root '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $venvPy -PathType Leaf) {
        $PythonExe = $venvPy
    } else {
        $pyCmd = Get-Command python -ErrorAction SilentlyContinue
        if (-not $pyCmd) { throw 'Python interpreter not found for PYO3_PYTHON.' }
        $PythonExe = $pyCmd.Source
    }
}

$env:PYO3_PYTHON = [System.IO.Path]::GetFullPath($PythonExe)
Write-Host "[INFO] Building native Rust extension ($crateRoot) with PYO3_PYTHON=$($env:PYO3_PYTHON)"
& $cargoCmd.Source build --release --manifest-path $manifestPath
if ($LASTEXITCODE -ne 0) {
    throw "Native Rust extension build failed (cargo exit code $LASTEXITCODE)."
}

$builtDll = Join-Path $crateRoot 'target\release\_agentpark_native.dll'
if (-not (Test-Path -LiteralPath $builtDll -PathType Leaf)) {
    throw "Cargo succeeded but expected DLL is missing: $builtDll"
}

$targetDir = Split-Path -Parent $targetPyd
New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
try {
    Copy-Item -LiteralPath $builtDll -Destination $targetPyd -Force
} catch [System.IO.IOException] {
    $cacheDir = Join-Path $root '.cache'
    New-Item -ItemType Directory -Force -Path $cacheDir | Out-Null
    $stalePath = Join-Path $cacheDir ("_agentpark_native.pyd.stale-" + [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds())
    Move-Item -LiteralPath $targetPyd -Destination $stalePath -Force
    Copy-Item -LiteralPath $builtDll -Destination $targetPyd -Force
    Write-Host "[INFO] Moved locked previous extension to $stalePath"
}
Write-Host "[INFO] Native Rust extension ready: $targetPyd"
