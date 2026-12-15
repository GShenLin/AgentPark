param(
    [Parameter(Mandatory = $true)]
    [string]$WorkspaceRoot
)

$ErrorActionPreference = 'Stop'

function Show-WorkerFailureLog {
    param(
        [Parameter(Mandatory = $true)][string]$LogPath,
        [int]$TailLines = 40
    )
    if (-not (Test-Path -LiteralPath $LogPath -PathType Leaf)) {
        return $null
    }
    $lines = @(Get-Content -LiteralPath $LogPath -Encoding UTF8 -ErrorAction SilentlyContinue)
    if ($lines.Count -eq 0) {
        return $null
    }
    $start = [Math]::Max(0, $lines.Count - $TailLines)
    $snippet = $lines[$start..($lines.Count - 1)]
    Write-Host "[ERROR] Restart worker log ($LogPath):"
    foreach ($line in $snippet) {
        Write-Host "  $line"
    }
    $errorLine = ($snippet | Where-Object { $_ -match '^\[ERROR\]' } | Select-Object -Last 1)
    if ($errorLine) {
        return $errorLine
    }
    return ($snippet | Select-Object -Last 1)
}

$root = [System.IO.Path]::GetFullPath($WorkspaceRoot.Trim().Trim('"')).TrimEnd('\')
if (-not (Test-Path -LiteralPath $root -PathType Container)) {
    throw "Workspace root does not exist: $root"
}
$runtimeDir = Join-Path $root '.runtime'
$workerPath = Join-Path $root 'scripts\restart_agentpark_worker.ps1'
. (Join-Path $PSScriptRoot 'restart_guard.ps1')
if (Test-RestartInProgress $runtimeDir) {
    Write-Host '[INFO] Restart already in progress for this workspace; using the existing restart.'
    exit 0
}
if (-not (Test-Path -LiteralPath $workerPath -PathType Leaf)) {
    throw "Restart worker does not exist: $workerPath"
}

$powershellPath = Join-Path $PSHOME 'powershell.exe'
$eventName = 'Local\AgentParkRestart-' + [guid]::NewGuid().ToString('N')
$stopEvent = [Threading.EventWaitHandle]::new($false, [Threading.EventResetMode]::ManualReset, $eventName)
$commandLine = '"{0}" -NoProfile -ExecutionPolicy Bypass -File "{1}" -WorkspaceRoot "{2}" -StopEventName "{3}" -InvokerPid {4}' -f $powershellPath, $workerPath, $root, $eventName, $PID
# WMI starts a fresh environment. Forward only the listener of the live server.
if ($env:AGENTPARK_RESTART_LISTENER -eq '1') {
    if ($env:AGENTPARK_RESTART_REQUEST) {
        if ($env:AGENTPARK_RESTART_REQUEST -cnotmatch '^[0-9a-f]{32}$') { throw 'Invalid restart request ID.' }
        $commandLine += ' -RequestId ' + $env:AGENTPARK_RESTART_REQUEST
    }
    $listenerPort = [int]$env:AGENTPARK_SERVER_PORT
    if ($listenerPort -lt 1 -or $listenerPort -gt 65535 -or $env:AGENTPARK_SERVER_HOST -notmatch '^[a-zA-Z0-9.:_-]+$') {
        throw 'Invalid restart listener.'
    }
    $commandLine += ' -ListenerPort {0} -ListenerHost "{1}"' -f $listenerPort, $env:AGENTPARK_SERVER_HOST
}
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
$workerLogPath = Join-Path $runtimeDir ("restart-worker-{0}.log" -f $workerPid)
Write-Host "[INFO] Independent restart worker started: PID $workerPid"
try {
    $deadline = [DateTime]::UtcNow.AddSeconds(45)
    while ([DateTime]::UtcNow -lt $deadline) {
        if ($stopEvent.WaitOne(200)) { exit 0 }
        if (-not (Get-Process -Id $workerPid -ErrorAction SilentlyContinue)) {
            if ($stopEvent.WaitOne(0)) { exit 0 }
            if (Test-RestartInProgress $runtimeDir) { exit 0 }
            $summary = Show-WorkerFailureLog -LogPath $workerLogPath
            if ($summary) {
                throw "Restart worker exited before it completed the stop phase. $summary"
            }
            throw "Restart worker exited before it completed the stop phase (no worker log written at $workerLogPath)."
        }
    }
    $summary = Show-WorkerFailureLog -LogPath $workerLogPath
    if ($summary) {
        throw "Timed out waiting for the restart worker to complete the stop phase. $summary"
    }
    throw "Timed out waiting for the restart worker to complete the stop phase (expected log: $workerLogPath)."
} finally {
    $stopEvent.Dispose()
}
