param(
    [Parameter(Mandatory = $true)]
    [string]$WorkspaceRoot,
    [string]$StopEventName,
    [int]$InvokerPid = 0,
    [int]$ListenerPort = 0,
    [string]$ListenerHost,
    [ValidatePattern('^[0-9a-f]{32}$')][string]$RequestId
)

$ErrorActionPreference = 'Stop'
$root = [System.IO.Path]::GetFullPath($WorkspaceRoot.Trim().Trim('"')).TrimEnd('\')
$runtimeDir = Join-Path $root '.runtime'
$logPath = Join-Path $runtimeDir ("restart-worker-{0}.log" -f $PID)
$stopScript = Join-Path $root 'scripts\restart_agentpark.ps1'
$buildScript = Join-Path $root 'build_and_run.bat'
$powershellPath = Join-Path $PSHOME 'powershell.exe'
$env:AGENTPARK_NO_PAUSE = '1'
$env:AGENTPARK_NO_OPEN_WORKSPACE = '1'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$logInitialized = $false
$stopEvent = $null
$restartGuard = $null

function Write-RestartLog([string]$Message) {
    if ($logInitialized -or (Test-Path -LiteralPath $runtimeDir -PathType Container)) {
        Add-Content -LiteralPath $logPath -Encoding UTF8 -Value $Message
    }
    Write-Host $Message
}

function Invoke-LoggedCommand([string]$Executable, [string[]]$CommandArguments) {
    $null = Get-Command $Executable -ErrorAction Stop
    # Windows PowerShell wraps native stderr in ErrorRecords. Keep the transcript
    # and judge the command by its exit code, including all build diagnostics.
    $ErrorActionPreference = 'Continue'
    & $Executable @CommandArguments 2>&1 | ForEach-Object {
        Add-Content -LiteralPath $logPath -Encoding UTF8 -Value ([string]$_) -ErrorAction Stop
        Write-Host ([string]$_)
    }
    return $LASTEXITCODE
}

try {
    New-Item -ItemType Directory -Path $runtimeDir -Force | Out-Null
    try {
        [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
    } catch {
        # Detached or redirected workers may not have a modifiable console handle.
    }
    . (Join-Path $PSScriptRoot 'restart_guard.ps1')
    $stopEvent = if ($StopEventName) {
        try { [Threading.EventWaitHandle]::OpenExisting($StopEventName) }
        catch [Threading.WaitHandleCannotBeOpenedException] {
            # The invoking process has already exited. The worker still owns restart.
        }
    }
    $restartGuard = Open-RestartGuard $runtimeDir
    if ($null -eq $restartGuard) {
        if ($stopEvent) { $stopEvent.Set() | Out-Null }
        Write-Host '[INFO] Restart already in progress for this workspace; duplicate request ignored.'
        exit 0
    }

    Set-Content -LiteralPath $logPath -Encoding UTF8 -Value "===== restart worker $(Get-Date -Format o) PID=$PID ====="
    $logInitialized = $true

    if ($ListenerPort -gt 0) {
        # The locked build entry point checkpoints and stops the old server
        # at launch_prepared_server. Keep it serving during build and repair.
        $env:AGENTPARK_RESTART_LISTENER = '1'
        $env:AGENTPARK_SERVER_PORT = [string]$ListenerPort
        $env:AGENTPARK_SERVER_HOST = $ListenerHost
        $env:AGENTPARK_RESTART_PREPARED = $null
        if ($stopEvent) { $stopEvent.Set() | Out-Null }
    } else {
        Write-RestartLog '[INFO] Stopping previous workspace processes.'
        $stopArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $stopScript, '-WorkspaceRoot', $root)
        if ($InvokerPid -gt 0) {
            $stopArgs += @('-ProtectedProcessIds', [string]$InvokerPid)
        }
        $stopExit = Invoke-LoggedCommand $powershellPath $stopArgs
        if ($stopExit -ne 0) { throw "Stop phase failed with exit code $stopExit." }
        if ($stopEvent) { $stopEvent.Set() | Out-Null }
        $env:AGENTPARK_RESTART_PREPARED = '1'
    }
    Write-RestartLog '[INFO] Starting build_and_run.bat, which owns startup repair and retries.'
    $env:AGENTPARK_STARTUP_LOG = Join-Path $runtimeDir ("restart-build-{0}.log" -f $PID)
    Write-RestartLog "Build transcript: $env:AGENTPARK_STARTUP_LOG"
    # Keep the long-lived CLI's console handles outside the worker's logging pipe.
    $readyPath = Join-Path $runtimeDir ("restart-ready-{0}" -f $PID)
    if (Test-Path -LiteralPath $readyPath) { Remove-Item -LiteralPath $readyPath }
    $env:AGENTPARK_STARTUP_READY_FILE = $readyPath
    $buildProcess = Start-Process -FilePath $env:ComSpec -ArgumentList @('/d', '/s', '/c', ('""{0}""' -f $buildScript)) -WorkingDirectory $root -WindowStyle Hidden -PassThru
    while (-not $buildProcess.WaitForExit(250)) {
        if (Test-Path -LiteralPath $readyPath) {
            Write-RestartLog '[INFO] Server readiness confirmed; restart completed.'
            exit 0
        }
    }
    $buildProcess.WaitForExit()
    $buildExit = $buildProcess.ExitCode
    if ($buildExit -eq 0) { exit 0 }
    if (Test-Path -LiteralPath $env:AGENTPARK_STARTUP_LOG -PathType Leaf) {
        Get-Content -LiteralPath $env:AGENTPARK_STARTUP_LOG -Encoding UTF8 |
            Add-Content -LiteralPath $logPath -Encoding UTF8
    }
    throw "build_and_run.bat failed with exit code $buildExit."
} catch {
    if (-not $logInitialized -and (Test-Path -LiteralPath $runtimeDir -PathType Container)) {
        Set-Content -LiteralPath $logPath -Encoding UTF8 -Value "===== restart worker $(Get-Date -Format o) PID=$PID ====="
        $logInitialized = $true
    }
    Write-RestartLog "[ERROR] $($_.Exception.Message) Inspect $logPath"
    if ($RequestId) {
        # Publish only complete markers, including failures before the server can report them.
        $marker = Join-Path $runtimeDir "restart-failed-$RequestId"
        [IO.File]::WriteAllText("$marker.tmp", [string]$PID)
        [IO.File]::Move("$marker.tmp", $marker)
    }
    exit 1
} finally {
    if ($stopEvent) { $stopEvent.Dispose() }
    if ($null -ne $restartGuard) { $restartGuard.Dispose() }
}
