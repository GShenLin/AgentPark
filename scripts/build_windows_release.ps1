[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$BaselineZip,
    [Parameter(Mandatory)][long]$BaselineVersion,
    [Parameter(Mandatory)][string]$Key,
    [Parameter(Mandatory)][string]$Notes,
    [string]$Payload,
    [string]$SourceUrl = 'https://www.agentpark.ren/agentpark/windows/latest.json',
    [string]$Python = 'python',
    [string]$UpdaterPython
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$BaselineZip = (Resolve-Path -LiteralPath $BaselineZip).Path
$Key = (Resolve-Path -LiteralPath $Key).Path
if ($Payload) { $Payload = (Resolve-Path -LiteralPath $Payload).Path }
$Python = (Get-Command $Python).Source
if ($UpdaterPython) { $UpdaterPython = (Get-Command $UpdaterPython).Source } else { $UpdaterPython = $Python }
Push-Location $repo
try {
    $build = & $Python -c 'from src.windows_package_update import WINDOWS_BUILD; print(WINDOWS_BUILD)'
    if ($LASTEXITCODE -or $build -notmatch '^\d+$') { throw 'Cannot determine Windows build number' }
    $output = Join-Path $repo "dist/AgentPark-Windows-$build"
    if (Test-Path -LiteralPath $output) { throw "Release output already exists: $output" }
    $stage = Join-Path $repo ".runtime/windows-release-$build"
    Push-Location webui
    try {
        if (!(Test-Path node_modules)) {
            & npm.cmd ci
            if ($LASTEXITCODE) { throw 'WebUI dependency install failed' }
        }
        & npm.cmd run build
        if ($LASTEXITCODE) { throw 'WebUI build failed' }
    } finally { Pop-Location }
    & $Python -m PyInstaller --noconfirm --workpath "$stage/build" --distpath "$stage/binaries" AgentPark.spec
    if ($LASTEXITCODE) { throw 'AgentPark build failed' }
    & $UpdaterPython -c 'import tkinter, psutil, pydantic, cryptography, yaml'
    if ($LASTEXITCODE) { throw 'Install updater build dependencies in UpdaterPython' }
    & $UpdaterPython -m PyInstaller --noconfirm --workpath "$stage/build" --distpath "$stage/binaries" AgentParkUpdater.spec
    if ($LASTEXITCODE) { throw 'Updater build failed' }
    $publishArgs = @('--baseline-zip', $BaselineZip, '--baseline-version', $BaselineVersion,
                     '--binaries', "$stage/binaries", '--output', $output, '--key', $Key,
                     '--version', $build, '--notes', $Notes)
    if ($Payload) { $publishArgs += @('--payload', $Payload) }
    if ($SourceUrl) { $publishArgs += @('--source-url', $SourceUrl) }
    & $Python -m scripts.windows_update.publish @publishArgs
    if ($LASTEXITCODE) { throw 'Release signing or packaging failed' }
    Write-Output $output
} finally { Pop-Location }
