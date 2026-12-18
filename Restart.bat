@echo off
setlocal

rem Keep this wrapper short-lived. The restart worker must outlive the server
rem process that invoked this file through a node tool call.
rem The worker stops the old server and launches build_and_run.bat.
rem That shared entry point owns Companion recovery, retries and readiness.
cd /d "%~dp0"
set "WORKSPACE_ROOT=%CD%"

if not "%~1"=="" (
    echo [ERROR] Restart.bat does not accept arguments.
    endlocal & exit /b 2
)

rem Request standard Windows UAC Administrator elevation for direct launches so the
rem restarted server and computer-use inherit elevated privileges (skipped once elevated).
if /i "%AGENTPARK_NO_ELEVATE%"=="1" goto elevation_ready
if defined PYTEST_CURRENT_TEST goto elevation_ready
if defined AGENTPARK_RESTART_LISTENER goto elevation_ready
if defined AGENTPARK_RESTART_REQUEST goto elevation_ready
fltmc >nul 2>&1
if not errorlevel 1 goto elevation_ready
echo [INFO] Requesting Administrator privileges via Windows UAC...
set "AGENTPARK_SELF=%~f0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $bat = $env:AGENTPARK_SELF; $wd = $env:WORKSPACE_ROOT; $cmd = '/d /c \"\"' + $bat + '\"\"'; Start-Process -FilePath $env:ComSpec -ArgumentList $cmd -WorkingDirectory $wd -Verb RunAs; exit 0 } catch { Write-Error $_.Exception.Message; exit 1 }"
exit /b %errorlevel%
:elevation_ready

echo [INFO] Delegating AgentPark restart to an independent worker...
powershell -NoProfile -ExecutionPolicy Bypass -File "%WORKSPACE_ROOT%\scripts\launch_restart_worker.ps1" -WorkspaceRoot "%WORKSPACE_ROOT%"
set "EXIT_CODE=%errorlevel%"

if not "%EXIT_CODE%"=="0" echo [ERROR] Failed to launch the independent AgentPark restart worker.
if not "%EXIT_CODE%"=="0" exit /b %EXIT_CODE%

rem Only close a dedicated cmd /K running this script alone. A plain exit
rem in an interactive shell or a calling batch file would close it too.
set "RESTART_SCRIPT=%~f0"
setlocal EnableDelayedExpansion
set "launch=!cmdcmdline:"=!"
set "launch=!launch:  = !"
for %%C in ("!ComSpec!" cmd.exe cmd) do (
    if /i "!launch!"=="%%~C /K !RESTART_SCRIPT!" exit 0
)
exit /b 0
