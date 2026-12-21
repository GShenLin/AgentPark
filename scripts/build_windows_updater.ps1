[CmdletBinding()]
param(
    [string]$WorkspaceRoot = (Split-Path -Parent $PSScriptRoot),
    [string]$OutputExe
)

$ErrorActionPreference = 'Stop'

$WorkspaceRoot = (Resolve-Path -LiteralPath $WorkspaceRoot).Path
$crateDir = Join-Path $WorkspaceRoot 'desktop\updater'
if (-not $OutputExe) {
    $OutputExe = Join-Path $WorkspaceRoot 'dist\AgentParkUpdater.exe'
}

$cargoCmd = Get-Command cargo -ErrorAction SilentlyContinue
if (-not $cargoCmd) {
    $userCargo = Join-Path $env:USERPROFILE '.cargo\bin\cargo.exe'
    if (Test-Path -LiteralPath $userCargo) {
        $env:Path = "$(Join-Path $env:USERPROFILE '.cargo\bin');$env:Path"
        $cargoCmd = Get-Command cargo -ErrorAction SilentlyContinue
    }
}
if (-not $cargoCmd) {
    throw 'Rust cargo toolchain is required to build AgentParkUpdater.exe.'
}

Write-Host "[INFO] Building native Rust AgentParkUpdater.exe ($crateDir)"
Push-Location $crateDir
try {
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
