param(
    [Parameter(Mandatory = $true)]
    [string]$WorkspaceRoot
)

$ErrorActionPreference = 'Stop'

$root = [System.IO.Path]::GetFullPath($WorkspaceRoot.Trim().Trim('"')).TrimEnd('\')
if (-not (Test-Path -LiteralPath $root -PathType Container)) {
    throw "Workspace root does not exist: $root"
}
$workerPath = Join-Path $root 'scripts\restart_agentpark_worker.ps1'
. (Join-Path $PSScriptRoot 'restart_guard.ps1')
if (Test-RestartInProgress (Join-Path $root '.runtime')) {
    Write-Host '[INFO] Restart already in progress for this workspace; using the existing restart.'
    exit 0
}
if (-not (Test-Path -LiteralPath $workerPath -PathType Leaf)) {
    throw "Restart worker does not exist: $workerPath"
}

$powershellPath = Join-Path $PSHOME 'powershell.exe'
$eventName = 'Local\AgentParkRestart-' + [guid]::NewGuid().ToString('N')
$stopEvent = [Threading.EventWaitHandle]::new($false, [Threading.EventResetMode]::ManualReset, $eventName)
$commandLine = '"{0}" -NoProfile -ExecutionPolicy Bypass -File "{1}" -WorkspaceRoot "{2}" -StopEventName "{3}"' -f $powershellPath, $workerPath, $root, $eventName
$processStartup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{
    ShowWindow = [uint16]0
}
$created = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine = $commandLine
    CurrentDirectory = $root
    ProcessStartupInformation = $processStartup
}
if ([int]$created.ReturnValue -ne 0 -or [int]$created.ProcessId -le 0) {
    throw "Windows failed to create the independent restart worker: return_value=$($created.ReturnValue)"
}

$workerPid = [int]$created.ProcessId
Write-Host "[INFO] Independent restart worker started: PID $workerPid"
try {
    $deadline = [DateTime]::UtcNow.AddSeconds(45)
    while ([DateTime]::UtcNow -lt $deadline) {
        if ($stopEvent.WaitOne(200)) { exit 0 }
        if (-not (Get-Process -Id $workerPid -ErrorAction SilentlyContinue)) {
            if (Test-RestartInProgress (Join-Path $root '.runtime')) { exit 0 }
            throw 'Restart worker exited before it completed the stop phase.'
        }
    }
    throw 'Timed out waiting for the restart worker to complete the stop phase.'
} finally {
    $stopEvent.Dispose()
}
