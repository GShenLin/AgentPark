param(
    [Parameter(Mandatory = $true)]
    [string]$WorkspaceRoot,
    [switch]$ForceRebuild
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$OutputEncoding = [Console]::OutputEncoding

$root = [System.IO.Path]::GetFullPath($WorkspaceRoot)
$hostRoot = Join-Path $root 'desktop\tauri-host'
$binDir = Join-Path $hostRoot 'bin'
$binaryPath = Join-Path $binDir 'AgentParkDesktop.exe'
$manifestPath = Join-Path $hostRoot 'Cargo.toml'

if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
    throw "Tauri desktop host manifest is missing: $manifestPath"
}

function Test-DesktopHostUpToDate {
    if ($ForceRebuild -or -not (Test-Path -LiteralPath $binaryPath -PathType Leaf)) {
        return $false
    }
    $binaryTime = (Get-Item -LiteralPath $binaryPath).LastWriteTimeUtc
    $watchPaths = @(
        (Join-Path $hostRoot 'Cargo.toml'),
        (Join-Path $hostRoot 'Cargo.lock'),
        (Join-Path $hostRoot 'build.rs'),
        (Join-Path $hostRoot 'tauri.conf.json'),
        (Join-Path $hostRoot 'capabilities'),
        (Join-Path $hostRoot 'permissions'),
        (Join-Path $hostRoot 'src'),
        (Join-Path $hostRoot 'assets'),
        (Join-Path $hostRoot 'icons')
    )
    foreach ($item in $watchPaths) {
        if (-not (Test-Path -LiteralPath $item)) { continue }
        $entry = Get-Item -LiteralPath $item
        if ($entry.PSIsContainer) {
            foreach ($file in Get-ChildItem -LiteralPath $item -Recurse -File) {
                if ($file.LastWriteTimeUtc -gt $binaryTime) { return $false }
            }
        } elseif ($entry.LastWriteTimeUtc -gt $binaryTime) {
            return $false
        }
    }
    return $true
}

if (Test-DesktopHostUpToDate) {
    Write-Host "[INFO] Desktop host runtime already up to date: $binaryPath"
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

Write-Host "[INFO] Building Tauri desktop host: $hostRoot"
& $cargoCmd.Source build --release --manifest-path $manifestPath
if ($LASTEXITCODE -ne 0) {
    throw "Tauri desktop host build failed (cargo exit code $LASTEXITCODE)."
}

$builtBinary = Join-Path $hostRoot 'target\release\AgentParkDesktop.exe'
if (-not (Test-Path -LiteralPath $builtBinary -PathType Leaf)) {
    throw "Cargo succeeded but expected binary is missing: $builtBinary"
}

New-Item -ItemType Directory -Force -Path $binDir | Out-Null
Copy-Item -LiteralPath $builtBinary -Destination $binaryPath -Force
Write-Host "[INFO] Desktop host runtime ready: $binaryPath"
