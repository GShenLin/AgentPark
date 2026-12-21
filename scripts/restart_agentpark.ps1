param(
    [Parameter(Mandatory = $true)]
    [string]$WorkspaceRoot,

    [int]$StopTimeoutSeconds = 15,

    [int[]]$ProtectedProcessIds = @(),

    [switch]$FailedLaunch
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'restart_process_utils.ps1')

function Read-JsonFile {
    param([Parameter(Mandatory = $true)][string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return $null
    }
    try {
        $raw = Get-Content -LiteralPath $Path -Raw -Encoding UTF8
    } catch [System.IO.FileNotFoundException] {
        return $null
    } catch [System.Management.Automation.ItemNotFoundException] {
        return $null
    }
    if ([string]::IsNullOrWhiteSpace($raw)) {
        throw "JSON file is empty: $Path"
    }
    return $raw | ConvertFrom-Json
}

function Get-ConfiguredServerPort {
    param([Parameter(Mandatory = $true)][string]$Root)
    $configPath = Join-Path $Root 'config\config.json'
    $config = Read-JsonFile -Path $configPath
    if ($null -eq $config -or $null -eq $config.server) {
        return 8766
    }
    if ($config.server.PSObject.Properties.Name -notcontains 'port') {
        return 8766
    }
    $port = [int]$config.server.port
    if ($port -le 0 -or $port -gt 65535) {
        throw "config/config.json field server.port must be between 1 and 65535."
    }
    return $port
}

function Clear-CompanionInbox {
    param([Parameter(Mandatory = $true)][string]$Root)
    $inboxPath = Join-Path $Root 'memories\companion\inbox.jsonl'
    if (-not (Test-Path -LiteralPath $inboxPath -PathType Leaf)) {
        return
    }
    [System.IO.File]::WriteAllText($inboxPath, '', [System.Text.UTF8Encoding]::new($false))
    Write-Host "[INFO] Cleared companion inbox: $inboxPath"
}

function Save-RestartCheckpoint {
    param([Parameter(Mandatory = $true)][int]$Port)
    $endpoint = "http://127.0.0.1:$Port/api/system/restart/checkpoint"
    Write-Host "[INFO] Saving restart checkpoint through $endpoint"
    try {
        $response = Invoke-RestMethod -Method Post -Uri $endpoint -TimeoutSec 30
    } catch [System.Net.WebException] {
        if ($env:AGENTPARK_RESTART_LISTENER -eq '1') {
            throw "Live restart aborted before stopping the server: $($_.Exception.Message)"
        }
        Write-Host "[WARN] AgentPark checkpoint endpoint is unavailable: $($_.Exception.Message)"
        Write-Host '[WARN] Continuing process cleanup because the verified server process is unhealthy.'
        return $false
    }
    if ($null -eq $response -or -not [bool]$response.ok) {
        throw 'AgentPark did not confirm that the restart checkpoint was saved.'
    }
    Write-Host "[INFO] Restart checkpoint saved: active nodes=$([int]$response.captured) restart_id=$([string]$response.restart_id)"
    return $true
}

function Add-ProcessCandidate {
    param(
        [Parameter(Mandatory = $true)]$Map,
        [Parameter(Mandatory = $true)][int]$ProcessId,
        [Parameter(Mandatory = $true)][string]$Reason,
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][hashtable]$ProcessSnapshot,
        [bool]$TrustWorkspaceIdentity = $false
    )
    if ($ProcessId -le 0 -or $Map.ContainsKey($ProcessId)) {
        return
    }
    $procInfo = Get-CimProcessById -ProcessId $ProcessId
    if ($null -eq $procInfo) {
        return
    }
    if (-not (Test-ProjectProcess -ProcessInfo $procInfo -Root $Root -ProcessSnapshot $ProcessSnapshot -TrustWorkspaceIdentity $TrustWorkspaceIdentity)) {
        Write-Host "[WARN] Ignoring PID $ProcessId from $Reason because it is not an AgentPark server for this workspace."
        Write-Host "       $($procInfo.CommandLine)"
        return
    }
    $Map[$ProcessId] = [pscustomobject]@{
        Pid = $ProcessId
        Reason = $Reason
        Kind = Get-ProjectProcessKind -CommandLine ([string]$procInfo.CommandLine)
        Name = $procInfo.Name
        CommandLine = $procInfo.CommandLine
    }
}

$root = Normalize-PathText -PathText $WorkspaceRoot
if (-not (Test-Path -LiteralPath $root -PathType Container)) {
    throw "Workspace root does not exist: $root"
}

$configuredPort = Get-ConfiguredServerPort -Root $root
$runtimeDir = Join-Path $root '.runtime'
$pidFile = Join-Path $runtimeDir 'agentpark-server.pid'
$candidates = @{}
$wrapperProcessIds = @{}
$processSnapshot = @{}
foreach ($processInfo in (Get-CimInstance Win32_Process -Property ProcessId,ParentProcessId,Name,CommandLine)) {
    $processSnapshot[[int]$processInfo.ProcessId] = $processInfo
}

$protectedWrapperIds = New-Object 'System.Collections.Generic.HashSet[int]'
foreach ($seedPid in (@($PID) + @($ProtectedProcessIds))) {
    if ([int]$seedPid -le 0) {
        continue
    }
    $null = $protectedWrapperIds.Add([int]$seedPid)
    $seedInfo = $processSnapshot[[int]$seedPid]
    if ($null -eq $seedInfo) {
        $seedInfo = Get-CimProcessById -ProcessId ([int]$seedPid)
    }
    if ($null -ne $seedInfo) {
        foreach ($wrapperId in (Get-ProjectWrapperProcessIds -ProcessInfo $seedInfo -Root $root -ProcessSnapshot $processSnapshot -MaxDepth 16)) {
            $null = $protectedWrapperIds.Add([int]$wrapperId)
        }
    }
}

Write-Host "[INFO] Workspace: $root"
Write-Host "[INFO] Configured server port: $configuredPort"

$pidFilePort = $null
$pidPayload = Read-JsonFile -Path $pidFile
if ($null -ne $pidPayload) {
    $payloadRoot = Normalize-PathText -PathText ([string]$pidPayload.workspace_root)
    if ($pidPayload.app -ne 'AgentPark' -or $pidPayload.kind -ne 'fast_api_server' -or $payloadRoot -ine $root) {
        throw "Refusing to trust pid file with unexpected identity: $pidFile"
    }
    if ($pidPayload.PSObject.Properties.Name -contains 'port') {
        $parsedPidPort = 0
        if ([int]::TryParse([string]$pidPayload.port, [ref]$parsedPidPort) -and $parsedPidPort -gt 0 -and $parsedPidPort -le 65535) {
            $pidFilePort = $parsedPidPort
        }
    }
    Add-ProcessCandidate -Map $candidates -ProcessId ([int]$pidPayload.pid) -Reason 'pid-file' -Root $root -ProcessSnapshot $processSnapshot -TrustWorkspaceIdentity $true
}

$candidatePorts = New-Object 'System.Collections.Generic.List[int]'
if ($null -ne $pidFilePort) {
    $candidatePorts.Add($pidFilePort)
}
if (-not $candidatePorts.Contains($configuredPort)) {
    $candidatePorts.Add($configuredPort)
}

foreach ($port in $candidatePorts) {
    foreach ($listeningProcessId in (Get-ListeningPids -Port $port)) {
        Add-ProcessCandidate -Map $candidates -ProcessId ([int]$listeningProcessId) -Reason "configured-port:$port" -Root $root -ProcessSnapshot $processSnapshot
    }
}

$projectProcesses = @($processSnapshot.Values | Where-Object { Test-ProjectProcess -ProcessInfo $_ -Root $root -ProcessSnapshot $processSnapshot })
foreach ($proc in $projectProcesses) {
    Add-ProcessCandidate -Map $candidates -ProcessId ([int]$proc.ProcessId) -Reason 'command-line-scan' -Root $root -ProcessSnapshot $processSnapshot
}

if ($FailedLaunch) {
    # The batch launcher holds startup-launch.lock until readiness/cleanup completes.
    # A Windows venv may run the actual server as a child of the launched interpreter.
    $launchFile = Join-Path $runtimeDir 'startup-process.pid'
    $launchId = [int](Get-Content -LiteralPath $launchFile -Raw -Encoding UTF8)
    if ($launchId -le 0) { throw "Invalid startup PID in $launchFile" }
    foreach ($candidateId in @($candidates.Keys)) {
        if ($candidates[$candidateId].Kind -ne 'server') {
            $candidates.Remove($candidateId)
            continue
        }
        $proc = $processSnapshot[$candidateId]
        if ($null -eq $proc -or ($candidateId -ne $launchId -and [int]$proc.ParentProcessId -ne $launchId)) {
            throw "Refusing failed-launch cleanup: server PID $candidateId does not belong to launch $launchId."
        }
    }
}

$projectWrapperProcesses = @()
if (-not $FailedLaunch) {
    $projectWrapperProcesses = @($processSnapshot.Values | Where-Object { Test-ProjectWrapperProcess -ProcessInfo $_ -Root $root })
}
foreach ($proc in $projectWrapperProcesses) {
    $wrapperProcessId = [int]$proc.ProcessId
    if ($protectedWrapperIds.Contains($wrapperProcessId)) {
        continue
    }
    if (-not $wrapperProcessIds.ContainsKey($wrapperProcessId)) {
        $wrapperProcessIds[$wrapperProcessId] = $true
    }
}

if ($candidates.Count -eq 0 -and $wrapperProcessIds.Count -eq 0) {
    Write-Host '[INFO] No running AgentPark process found for this workspace.'
} else {
    $processIds = @($candidates.Keys | Sort-Object)
    foreach ($processId in $processIds) {
        if ($FailedLaunch) { break }
        $procInfo = Get-CimProcessById -ProcessId ([int]$processId)
        if ($null -eq $procInfo) {
            continue
        }
        foreach ($wrapperProcessId in (Get-ProjectWrapperProcessIds -ProcessInfo $procInfo -Root $root -ProcessSnapshot $processSnapshot)) {
            if (-not $wrapperProcessIds.ContainsKey($wrapperProcessId)) {
                $wrapperProcessIds[$wrapperProcessId] = $true
            }
        }
    }
    foreach ($processId in $processIds) {
        $candidate = $candidates[$processId]
        Write-Host "[INFO] Stopping PID $processId ($($candidate.Reason)): $($candidate.Name)"
    }
    if ($processIds.Count -gt 0) {
        $serverProcessIds = @($processIds | Where-Object { $candidates[$_].Kind -eq 'server' })
        if ($serverProcessIds.Count -gt 0) {
            $checkpointPort = $null
            foreach ($port in $candidatePorts) {
                $listeningProcessIds = @(Get-ListeningPids -Port $port)
                $listeningServerProcessIds = @($serverProcessIds | Where-Object { $listeningProcessIds -contains $_ })
                if ($listeningServerProcessIds.Count -gt 0) {
                    $checkpointPort = $port
                    break
                }
            }
            if ($null -ne $checkpointPort) {
                $checkpointSaved = Save-RestartCheckpoint -Port $checkpointPort
                if (-not $checkpointSaved) {
                    Write-Host '[WARN] Restart will rely on persisted node state and startup recovery.'
                }
            } else {
                Write-Host "[WARN] Verified AgentPark server PID(s) $($serverProcessIds -join ', ') are not listening on port(s) $($candidatePorts -join ', ')."
                Write-Host '[WARN] Skipping the unavailable checkpoint API and continuing stale-process cleanup.'
            }
        }
        foreach ($processId in $processIds) {
            Stop-Process -Id $processId -ErrorAction SilentlyContinue
        }
        if (-not (Wait-ProcessesExited -Pids $processIds -TimeoutSeconds $StopTimeoutSeconds)) {
            $remainingProcessIds = @($processIds | Where-Object { Get-Process -Id $_ -ErrorAction SilentlyContinue })
            foreach ($processId in $remainingProcessIds) {
                Write-Host "[WARN] PID $processId did not exit within $StopTimeoutSeconds seconds; forcing termination."
                Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue
            }
            if (-not (Wait-ProcessesExited -Pids $remainingProcessIds -TimeoutSeconds 5)) {
                throw 'Failed to stop one or more AgentPark processes.'
            }
        }
    }
    foreach ($wrapperProcessId in @($wrapperProcessIds.Keys | Sort-Object)) {
        if ($protectedWrapperIds.Contains([int]$wrapperProcessId)) {
            continue
        }
        if (Get-Process -Id $wrapperProcessId -ErrorAction SilentlyContinue) {
            Write-Host "[INFO] Closing wrapper cmd PID $wrapperProcessId."
            Stop-Process -Id $wrapperProcessId -Force -ErrorAction SilentlyContinue
        }
    }
}

if ($FailedLaunch) {
    Write-Host '[INFO] Failed launch cleanup complete.'
    return
}

$preservedPort = $null
if ($env:AGENTPARK_RESTART_LISTENER -eq '1' -and -not [string]::IsNullOrWhiteSpace($env:AGENTPARK_SERVER_PORT)) {
    $parsedPreservedPort = 0
    if ([int]::TryParse($env:AGENTPARK_SERVER_PORT.Trim(), [ref]$parsedPreservedPort) -and $parsedPreservedPort -gt 0 -and $parsedPreservedPort -le 65535) {
        $preservedPort = $parsedPreservedPort
    }
}

foreach ($port in $candidatePorts) {
    foreach ($listeningProcessId in (Get-ListeningPids -Port $port)) {
        $listeningPid = [int]$listeningProcessId
        $procInfo = Get-CimProcessById -ProcessId $listeningPid
        if ($null -eq $procInfo) {
            continue
        }
        if ($candidates.ContainsKey($listeningPid) -or (Test-ProjectProcess -ProcessInfo $procInfo -Root $root -ProcessSnapshot $processSnapshot)) {
            throw "Workspace AgentPark process PID $listeningPid is still listening on port ${port}: $($procInfo.CommandLine)"
        }
        if ($null -ne $preservedPort -and $port -eq $preservedPort) {
            throw "Preserved server port $port is occupied by PID ${listeningPid}: $($procInfo.CommandLine)"
        }
        Write-Host "[WARN] Port $port is occupied by another process (PID $listeningPid); AgentPark startup will select an available port."
    }
}

if (Test-Path -LiteralPath $pidFile -PathType Leaf) {
    $stalePayload = Read-JsonFile -Path $pidFile
    $stalePid = if ($null -ne $stalePayload) { [int]$stalePayload.pid } else { 0 }
    if ($stalePid -le 0 -or -not (Get-Process -Id $stalePid -ErrorAction SilentlyContinue)) {
        Remove-Item -LiteralPath $pidFile -Force
        Write-Host "[INFO] Removed stale pid file: $pidFile"
    }
}

Clear-CompanionInbox -Root $root

Write-Host '[INFO] Stop phase complete.'
