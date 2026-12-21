[CmdletBinding()]
param(
    [string]$WorkspaceRoot,
    [string]$OutputExe
)

$ErrorActionPreference = 'Stop'

if (-not $WorkspaceRoot) {
    $WorkspaceRoot = Split-Path -Parent $PSScriptRoot
}
$WorkspaceRoot = (Resolve-Path -LiteralPath $WorkspaceRoot).Path
$crateDir = Join-Path $WorkspaceRoot 'desktop\updater'
if (-not $OutputExe) {
    $OutputExe = Join-Path $WorkspaceRoot 'dist\AgentParkUpdater.exe'
}

$cargoBin = Join-Path $env:USERPROFILE '.cargo\bin'
if (Test-Path -LiteralPath $cargoBin -PathType Container) {
    $env:Path = "$cargoBin;$env:Path"
}
$cargoCmd = Get-Command cargo.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $cargoCmd) {
    throw 'Rust cargo toolchain is required to build AgentParkUpdater.exe.'
}

Write-Host "[INFO] Building native Rust AgentParkUpdater.exe ($crateDir)"
Push-Location $crateDir
try {
    & $cargoCmd.Source --version
    if ($LASTEXITCODE -ne 0) {
        throw "Cannot query Cargo version at $($cargoCmd.Source)"
    }
    & $cargoCmd.Source build --release
    if ($LASTEXITCODE -ne 0) {
        throw "cargo build --release failed with exit code $LASTEXITCODE"
    }
} finally {
    Pop-Location
}

$built = Join-Path $crateDir 'target\release\AgentParkUpdater.exe'
if (-not (Test-Path -LiteralPath $built)) {
    throw "Expected compiled updater missing: $built"
}

$outDir = Split-Path -Parent $OutputExe
if ($outDir) {
    New-Item -ItemType Directory -Force -Path $outDir | Out-Null
}
Copy-Item -LiteralPath $built -Destination $OutputExe -Force
Write-Host "[INFO] Native updater ready: $OutputExe"
