function Normalize-PathText {
    param([Parameter(Mandatory = $true)][string]$PathText)
    $cleanPath = $PathText.Trim().Trim('"')
    return [System.IO.Path]::GetFullPath($cleanPath).TrimEnd('\')
}

function Test-ServerCommandLine {
    param([Parameter(Mandatory = $true)][string]$CommandLine)
    return (
        $CommandLine -like '*src.fast_api*' -or
        $CommandLine -like '*src\fast_api.py*' -or
        $CommandLine -like '*src/fast_api.py*'
    )
}

function Test-CompanionCliCommandLine {
    param([Parameter(Mandatory = $true)][string]$CommandLine)
    return (
        ($CommandLine -like '* -m src.cli chat*') -or
        ($CommandLine -like '*\src\cli.py chat*') -or
        ($CommandLine -like '*/src/cli.py chat*')
    )
}

function Get-ProjectProcessKind {
    param([Parameter(Mandatory = $true)][string]$CommandLine)
    if (Test-ServerCommandLine -CommandLine $CommandLine) {
        return 'server'
    }
    if (Test-CompanionCliCommandLine -CommandLine $CommandLine) {
        return 'companion-cli'
    }
    return 'unknown'
}

function Get-CimProcessById {
    param([Parameter(Mandatory = $true)][int]$ProcessId)
    return Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue
}

function Test-ProcessTreeHasWorkspaceRoot {
    param(
        [Parameter(Mandatory = $true)]$ProcessInfo,
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][hashtable]$ProcessSnapshot,
        [int]$MaxDepth = 4
    )
    $rootText = (Normalize-PathText -PathText $Root)
    $current = $ProcessInfo
    for ($depth = 0; $depth -lt $MaxDepth; $depth++) {
        $parentId = [int]$current.ParentProcessId
        if ($parentId -le 0) {
            return $false
        }
        $parent = $ProcessSnapshot[$parentId]
        if ($null -eq $parent) {
            return $false
        }
        $parentCommandLine = [string]$parent.CommandLine
        if (-not [string]::IsNullOrWhiteSpace($parentCommandLine) -and $parentCommandLine.IndexOf($rootText, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
            return $true
        }
        $current = $parent
    }
    return $false
}

function Test-ProjectProcess {
    param(
        [Parameter(Mandatory = $true)]$ProcessInfo,
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][hashtable]$ProcessSnapshot,
        [bool]$TrustWorkspaceIdentity = $false
    )
    $commandLine = [string]$ProcessInfo.CommandLine
    if ([string]::IsNullOrWhiteSpace($commandLine)) {
        return $false
    }
    $processName = [string]$ProcessInfo.Name
    $isPythonProcess = (
        $processName -ieq 'python.exe' -or
        $processName -ieq 'pythonw.exe'
    )
    $rootText = (Normalize-PathText -PathText $Root)
    $hasServerEntry = $isPythonProcess -and (Test-ServerCommandLine -CommandLine $commandLine)
    $hasCompanionCliEntry = $isPythonProcess -and (Test-CompanionCliCommandLine -CommandLine $commandLine)
    $hasWorkspaceRoot = $commandLine.IndexOf($rootText, [System.StringComparison]::OrdinalIgnoreCase) -ge 0
    if ($TrustWorkspaceIdentity) {
        return $hasServerEntry
    }
    if (-not $hasServerEntry -and -not $hasCompanionCliEntry) {
        return $false
    }
    return ($hasWorkspaceRoot -or (Test-ProcessTreeHasWorkspaceRoot -ProcessInfo $ProcessInfo -Root $Root -ProcessSnapshot $ProcessSnapshot))
}

function Test-ProjectWrapperProcess {
    param(
        [Parameter(Mandatory = $true)]$ProcessInfo,
        [Parameter(Mandatory = $true)][string]$Root
    )
    $processName = [string]$ProcessInfo.Name
    if ($processName -ine 'cmd.exe') {
        return $false
    }
    $commandLine = [string]$ProcessInfo.CommandLine
    if ([string]::IsNullOrWhiteSpace($commandLine)) {
        return $false
    }
    $rootText = (Normalize-PathText -PathText $Root)
    return (
        $commandLine.IndexOf($rootText, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 -and (
            $commandLine -like '*build_and_run.bat*' -or
            $commandLine -like '*Restart.bat*'
        )
    )
}

function Get-ProjectWrapperProcessIds {
    param(
        [Parameter(Mandatory = $true)]$ProcessInfo,
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][hashtable]$ProcessSnapshot,
        [int]$MaxDepth = 4
    )
    $rootText = (Normalize-PathText -PathText $Root)
    $ids = @()
    $current = $ProcessInfo
    for ($depth = 0; $depth -lt $MaxDepth; $depth++) {
        $parentId = [int]$current.ParentProcessId
        if ($parentId -le 0) {
            return $ids
        }
        $parent = $ProcessSnapshot[$parentId]
        if ($null -eq $parent) {
            return $ids
        }
        $parentName = [string]$parent.Name
        $parentCommandLine = [string]$parent.CommandLine
        $isCmd = $parentName -ieq 'cmd.exe'
        $isProjectScript = $parentCommandLine.IndexOf($rootText, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 -and (
            $parentCommandLine -like '*build_and_run.bat*' -or
            $parentCommandLine -like '*Restart.bat*'
        )
        if ($isCmd -and $isProjectScript) {
            $ids += $parentId
        }
        $current = $parent
    }
    return $ids
}

function Get-ListeningPids {
    param([Parameter(Mandatory = $true)][int]$Port)
    return @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique)
}

function Wait-ProcessesExited {
    param(
        [Parameter(Mandatory = $true)][int[]]$Pids,
        [Parameter(Mandatory = $true)][int]$TimeoutSeconds
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    do {
        $remaining = @($Pids | Where-Object { Get-Process -Id $_ -ErrorAction SilentlyContinue })
        if ($remaining.Count -eq 0) {
            return $true
        }
        Start-Sleep -Milliseconds 300
    } while ((Get-Date) -lt $deadline)
    return $false
}
