@echo off
setlocal EnableExtensions EnableDelayedExpansion
set "GOOGLE_CLOUD_LOCATION=US"

rem Switch to the script directory to ensure relative paths work
cd /d "%~dp0"
set "AGENTPARK_WORKSPACE_ROOT=%cd%"
if not "%~1"=="" (
    echo [ERROR] build_and_run.bat does not accept arguments.
    exit /b 2
)
rem Request standard Windows UAC Administrator elevation by default so AgentPark and
rem computer-use can operate on elevated Windows system dialogs without UIPI blocks.
if /i "%AGENTPARK_NO_ELEVATE%"=="1" goto elevation_ready
if defined PYTEST_CURRENT_TEST goto elevation_ready
if defined AGENTPARK_RESTART_PREPARED goto elevation_ready
if defined AGENTPARK_RESTART_LISTENER goto elevation_ready
fltmc >nul 2>&1
if not errorlevel 1 goto elevation_ready
echo [INFO] Requesting Administrator privileges via Windows UAC...
set "AGENTPARK_SELF=%~f0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $bat = $env:AGENTPARK_SELF; $wd = $env:AGENTPARK_WORKSPACE_ROOT; $cmd = '/d /c \"\"' + $bat + '\"\"'; $ws = if ($env:AGENTPARK_HIDDEN_LAUNCH -eq '1') { 'Hidden' } else { 'Normal' }; Start-Process -FilePath $env:ComSpec -ArgumentList $cmd -WorkingDirectory $wd -WindowStyle $ws -Verb RunAs; exit 0 } catch { Write-Error $_.Exception.Message; exit 1 }"
exit /b %errorlevel%
:elevation_ready
rem This entry point owns recovery for both direct launches and Restart.bat.
if not exist "%AGENTPARK_WORKSPACE_ROOT%\.runtime" mkdir "%AGENTPARK_WORKSPACE_ROOT%\.runtime"
rem cmd holds this exclusive handle only through readiness, never during interactive chat.
set "AGENTPARK_LOCKED="
call :startup_locked 9>".runtime\startup-launch.lock"
set "AGENTPARK_RESULT=!errorlevel!"
if not defined AGENTPARK_LOCKED (
    if defined AGENTPARK_STARTUP_LOG >>"!AGENTPARK_STARTUP_LOG!" echo [ERROR] Another launcher holds .runtime\startup-launch.lock.
    echo [WARN] Cannot acquire .runtime\startup-launch.lock. Check for a startup already in progress.
    exit /b 1
)
if not "!AGENTPARK_RESULT!"=="0" (
    call :maybe_pause
    exit /b !AGENTPARK_RESULT!
)
goto run_companion

:startup_locked
set "AGENTPARK_LOCKED=1"
call :clock
set "START_TICKS=!NOW_TICKS!"
if not defined AGENTPARK_STARTUP_LOG set "AGENTPARK_STARTUP_LOG=%AGENTPARK_WORKSPACE_ROOT%\.runtime\startup-%RANDOM%-%RANDOM%.log"
set "AGENTPARK_STARTING=1"
set "AGENTPARK_REPAIR_COUNT=0"
set "ORIGINAL_PS_MODULE_PATH=!PSModulePath!"
set "WORKSPACE_STOPPED=!AGENTPARK_RESTART_PREPARED!"
set "AGENTPARK_RESTART_PREPARED="
> "%AGENTPARK_STARTUP_LOG%" echo ===== AgentPark startup %date% %time% =====
echo [INFO] Startup transcript: %AGENTPARK_STARTUP_LOG%

:startup_attempt
rem Windows PowerShell builds must load their own modules even when launched from PowerShell 7.
set "PSModulePath=%SystemRoot%\System32\WindowsPowerShell\v1.0\Modules;!ORIGINAL_PS_MODULE_PATH!"
cd /d "%AGENTPARK_WORKSPACE_ROOT%"
set "AGENTPARK_SERVER_LAUNCHED="
set "AGENTPARK_RUST_SETUP_FAILED="
set "AGENTPARK_DEPENDENCY_UPDATE_FAILED="
>> "%AGENTPARK_STARTUP_LOG%" echo [INFO] Starting build and readiness check; completed repairs: !AGENTPARK_REPAIR_COUNT!
rem Only startup/repair output is captured; interactive Companion retains its console.
call :prepare_startup 3>&1 >> "%AGENTPARK_STARTUP_LOG%" 2>&1
set "AGENTPARK_START_EXIT=!errorlevel!"
if "!AGENTPARK_START_EXIT!"=="0" goto startup_ready
if defined AGENTPARK_RUST_SETUP_FAILED goto startup_failed
cd /d "%AGENTPARK_WORKSPACE_ROOT%"
echo [ERROR] Startup failed with exit code !AGENTPARK_START_EXIT!. See %AGENTPARK_STARTUP_LOG%
powershell -NoProfile -Command "Get-Content -LiteralPath $env:AGENTPARK_STARTUP_LOG -Encoding UTF8 -Tail 24"
>> "%AGENTPARK_STARTUP_LOG%" echo [ERROR] Startup failed with exit code !AGENTPARK_START_EXIT!.
if defined AGENTPARK_SERVER_LAUNCHED (
    echo [ERROR] Server readiness failed. Inspect "!AGENTPARK_WEB_STDERR!"
    >> "%AGENTPARK_STARTUP_LOG%" echo [ERROR] Server readiness failed. Inspect "!AGENTPARK_WEB_STDERR!"
    powershell -NoProfile -ExecutionPolicy Bypass -File "%AGENTPARK_WORKSPACE_ROOT%\scripts\restart_agentpark.ps1" -WorkspaceRoot "%AGENTPARK_WORKSPACE_ROOT%" -FailedLaunch >> "%AGENTPARK_STARTUP_LOG%" 2>&1
    if errorlevel 1 (
        echo [ERROR] Failed to stop the incomplete server; recovery stopped.
        goto startup_failed
    )
)
if !AGENTPARK_REPAIR_COUNT! GEQ 3 goto startup_failed
set /a AGENTPARK_REPAIR_COUNT+=1
echo [INFO] Starting standalone Companion repair !AGENTPARK_REPAIR_COUNT!/3. See %AGENTPARK_STARTUP_LOG%
>> "%AGENTPARK_STARTUP_LOG%" echo [INFO] Starting standalone Companion diagnosis and repair !AGENTPARK_REPAIR_COUNT!/3.
call "%AGENTPARK_WORKSPACE_ROOT%\scripts\repair_startup.bat" "%AGENTPARK_STARTUP_LOG%" >> "%AGENTPARK_STARTUP_LOG%" 2>&1
set "AGENTPARK_REPAIR_EXIT=!errorlevel!"
rem src.startup_repair returns 78 when the selected Companion Preset cannot be resolved.
if "!AGENTPARK_REPAIR_EXIT!"=="79" (
    echo [WARN] Companion dependencies missing. See %AGENTPARK_STARTUP_LOG%
    >> "%AGENTPARK_STARTUP_LOG%" echo [WARN] Companion repair unavailable; retaining startup exit code !AGENTPARK_START_EXIT!.
    goto startup_failed
)
if "!AGENTPARK_REPAIR_EXIT!"=="78" (
    echo [WARN] Automatic repair requires a valid Preset in Settings ^> Companion.
    >> "%AGENTPARK_STARTUP_LOG%" echo [WARN] Companion repair unavailable; retaining startup exit code !AGENTPARK_START_EXIT!.
    goto startup_failed
)
if not "!AGENTPARK_REPAIR_EXIT!"=="0" (
    set "AGENTPARK_START_EXIT=!AGENTPARK_REPAIR_EXIT!"
    >> "%AGENTPARK_STARTUP_LOG%" echo [ERROR] Companion repair failed with exit code !AGENTPARK_REPAIR_EXIT!.
    goto startup_failed
)
>> "%AGENTPARK_STARTUP_LOG%" echo [INFO] Companion repair completed; rebuilding and checking readiness.
goto startup_attempt

:startup_failed
set "AGENTPARK_STARTING="
echo [ERROR] Startup recovery stopped. Inspect %AGENTPARK_STARTUP_LOG%
exit /b !AGENTPARK_START_EXIT!

:startup_ready
set "AGENTPARK_STARTING="
if defined AGENTPARK_STARTUP_READY_FILE >"%AGENTPARK_STARTUP_READY_FILE%" echo ready
exit /b 0

:clock
for /f "tokens=1-4 delims=:., " %%a in ("%time%") do set /a "NOW_TICKS=((100%%a %% 100)*3600+(100%%b %% 100)*60+100%%c %% 100)*100+100%%d %% 100" >nul
exit /b 0

:progress
call :clock
set /a "ELAPSED=(NOW_TICKS-START_TICKS+8640000) %% 8640000 / 100" >nul
echo [+!ELAPSED!s] %~1
echo [+!ELAPSED!s] %~1 >&3
exit /b 0

:prepare_startup
for %%I in ("%AGENTPARK_WORKSPACE_ROOT%") do set "AGENTPARK_WORKSPACE_NAME=%%~nxI"
title AgentPark Launcher - %AGENTPARK_WORKSPACE_NAME%
call :progress "Checking local tools and runtime..."
set "AGENTPARK_DEPENDENCY_UPDATE_LOG=%AGENTPARK_WORKSPACE_ROOT%\.runtime\dependency-update.log"
>>"%AGENTPARK_DEPENDENCY_UPDATE_LOG%" echo.
>>"%AGENTPARK_DEPENDENCY_UPDATE_LOG%" echo ===== AgentPark dependency update session %date% %time% =====
set "AGENTPARK_CLI_ARGS=chat"
set "AGENTPARK_RESTART_EXIT_CODE=43"
set "AGENTPARK_CLI_WINDOW_MANAGED=1"
set "AGENTPARK_CLI_START_HIDDEN=1"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
call "%AGENTPARK_WORKSPACE_ROOT%\scripts\bootstrap_windows_toolchain.bat"
if errorlevel 1 (
    call :maybe_pause
    exit /b 1
)
echo [INFO] Using Python: %PYTHON_EXE%

rem Keep the prompt on the console (handle 3) and compiler output in the transcript.
call :progress "Checking Rust and building native components..."
"%PYTHON_EXE%" "%AGENTPARK_WORKSPACE_ROOT%\scripts\windows_rust_build.py" >&3
if "!errorlevel!"=="2" (
    rem A declined or failed install must never trigger autonomous repair.
    set "AGENTPARK_RUST_SETUP_FAILED=1"
    exit /b 2
)
if errorlevel 1 exit /b 1

call :ensure_rg
call :register_folder_context_menu
set "REUSE_DEPS="
if "!AGENTPARK_REPAIR_COUNT!"=="0" (
    call :progress "Checking WebUI and installed dependencies..."
    "%PYTHON_EXE%" "%AGENTPARK_WORKSPACE_ROOT%\scripts\windows_build_cache.py" plan
    set "PLAN=!errorlevel!"
    if "!PLAN!"=="0" (
        call :progress "Reusing verified WebUI build and installed dependencies."
        goto launch_prepared_server
    )
    if "!PLAN!"=="11" (
        set "REUSE_DEPS=1"
        call :progress "Dependencies unchanged. Rebuilding WebUI only."
    ) else if not "!PLAN!"=="10" exit /b 1
)

echo [INFO] Starting WebUI Build Process...

rem Navigate to webui directory
cd webui
echo [INFO] Current working directory: %cd%

if defined REUSE_DEPS goto compile_webui
call :progress "Installing WebUI dependencies..."
set "AGENTPARK_UPDATE_COMMAND=npm install --no-audit"
call :run_optional_dependency_update "WebUI dependency update"

:compile_webui
"%PYTHON_EXE%" "%AGENTPARK_WORKSPACE_ROOT%\scripts\windows_build_cache.py" begin
if errorlevel 1 exit /b 1
call :progress "Compiling WebUI..."
call npm run build

if %errorlevel% neq 0 (
    set "AGENTPARK_BUILD_EXIT=!errorlevel!"
    echo [ERROR] WebUI build failed with error code !AGENTPARK_BUILD_EXIT!
    call :maybe_pause
    exit /b !AGENTPARK_BUILD_EXIT!
)

echo [INFO] WebUI build successful.

rem Return to root directory
cd ..

if not defined REUSE_DEPS call :progress "Installing Python dependencies..."
rem Use the same index for pyproject build isolation and runtime dependencies.
setlocal
set "PIP_INDEX_URL=https://pypi.org/simple"
if defined AGENTPARK_PIP_INDEX_URL set "PIP_INDEX_URL=!AGENTPARK_PIP_INDEX_URL!"
set "AGENTPARK_UPDATE_COMMAND="%PYTHON_EXE%" -m pip install -e ."
if not defined REUSE_DEPS call :run_optional_dependency_update "AgentPark Python dependency update"

if not defined AGENTPARK_DEPENDENCY_UPDATE_FAILED (
    "%PYTHON_EXE%" "%AGENTPARK_WORKSPACE_ROOT%\scripts\windows_build_cache.py" record
    if errorlevel 1 exit /b 1
)
endlocal

:launch_prepared_server
if not "!WORKSPACE_STOPPED!"=="1" (
    call :progress "Stopping previous workspace processes..."
    call :stop_existing_workspace_processes
    if errorlevel 1 exit /b !errorlevel!
)
rem A repair retry must never stop a server that appeared after the initial stop.
set "WORKSPACE_STOPPED=1"
set "PSModulePath=!ORIGINAL_PS_MODULE_PATH!"
call :progress "Starting AgentPark and waiting for health check..."
call :start_background_server
if errorlevel 1 (
    set "AGENTPARK_START_EXIT=!errorlevel!"
    call :maybe_pause
    exit /b !AGENTPARK_START_EXIT!
)

exit /b 0

:run_companion
echo [INFO] Starting AgentPark CLI: python -m src.cli !AGENTPARK_CLI_ARGS!
"%PYTHON_EXE%" -m src.cli !AGENTPARK_CLI_ARGS!
set "AGENTPARK_CLI_EXIT=!errorlevel!"
if "!AGENTPARK_CLI_EXIT!"=="%AGENTPARK_RESTART_EXIT_CODE%" (
    echo [INFO] Restart requested by companion CLI; exiting without pause.
    exit /b 0
)
call :maybe_pause
exit /b !AGENTPARK_CLI_EXIT!

:maybe_pause
if "%AGENTPARK_STARTING%"=="1" exit /b 0
if /I "%AGENTPARK_NO_PAUSE%"=="1" exit /b 0
pause
exit /b 0

:run_optional_dependency_update
set "AGENTPARK_UPDATE_LABEL=%~1"
set "AGENTPARK_UPDATE_TEMP=%TEMP%\agentpark-dependency-update-%RANDOM%-%RANDOM%.log"
echo [INFO] Running !AGENTPARK_UPDATE_LABEL!: !AGENTPARK_UPDATE_COMMAND!
>>"%AGENTPARK_DEPENDENCY_UPDATE_LOG%" echo.
>>"%AGENTPARK_DEPENDENCY_UPDATE_LOG%" echo ----- !AGENTPARK_UPDATE_LABEL! -----
>>"%AGENTPARK_DEPENDENCY_UPDATE_LOG%" echo [INFO] cwd=%cd%
>>"%AGENTPARK_DEPENDENCY_UPDATE_LOG%" echo [INFO] command=!AGENTPARK_UPDATE_COMMAND!
cmd /d /s /c "!AGENTPARK_UPDATE_COMMAND!" > "!AGENTPARK_UPDATE_TEMP!" 2>&1
set "AGENTPARK_UPDATE_EXIT=!errorlevel!"
if exist "!AGENTPARK_UPDATE_TEMP!" (
    type "!AGENTPARK_UPDATE_TEMP!"
    type "!AGENTPARK_UPDATE_TEMP!" >> "%AGENTPARK_DEPENDENCY_UPDATE_LOG%"
)
if not "!AGENTPARK_UPDATE_EXIT!"=="0" (
    set "AGENTPARK_DEPENDENCY_UPDATE_FAILED=1"
    if defined AGENTPARK_STARTING call :progress "Warning: !AGENTPARK_UPDATE_LABEL! failed. Trying installed packages."
    echo [WARN] !AGENTPARK_UPDATE_LABEL! failed with error code !AGENTPARK_UPDATE_EXIT!.
    echo [WARN] Dependency update output was printed above and saved to:
    echo [WARN]   %AGENTPARK_DEPENDENCY_UPDATE_LOG%
    echo [WARN] Continuing startup because existing installed packages may still be usable.
    >>"%AGENTPARK_DEPENDENCY_UPDATE_LOG%" echo [WARN] !AGENTPARK_UPDATE_LABEL! failed with error code !AGENTPARK_UPDATE_EXIT!.
    >>"%AGENTPARK_DEPENDENCY_UPDATE_LOG%" echo [WARN] Continuing startup because existing installed packages may still be usable.
    if exist "!AGENTPARK_UPDATE_TEMP!" del /q "!AGENTPARK_UPDATE_TEMP!" >nul 2>nul
    exit /b 0
)
echo [INFO] !AGENTPARK_UPDATE_LABEL! completed successfully.
>>"%AGENTPARK_DEPENDENCY_UPDATE_LOG%" echo [INFO] !AGENTPARK_UPDATE_LABEL! completed successfully.
if exist "!AGENTPARK_UPDATE_TEMP!" del /q "!AGENTPARK_UPDATE_TEMP!" >nul 2>nul
exit /b 0

:start_background_server
if not exist ".runtime" mkdir ".runtime"
set "AGENTPARK_WEB_STDOUT=%cd%\.runtime\agentpark-server.log"
set "AGENTPARK_WEB_STDERR=%cd%\.runtime\agentpark-server.err.log"
set "AGENTPARK_WORKSPACE_ROOT=%cd%"
set "AGENTPARK_PYTHON_EXE=%PYTHON_EXE%"
set "AGENTPARK_STARTED_PROCESS_FILE=%cd%\.runtime\startup-process.pid"
echo [INFO] Starting AgentPark web server in background. Logs:
echo [INFO]   %AGENTPARK_WEB_STDOUT%
echo [INFO]   %AGENTPARK_WEB_STDERR%
rem The background server outlives this temporary build/restart launcher.
rem Clear inherited parent ownership; explicit restart/checkpoint owns shutdown.
"%AGENTPARK_PYTHON_EXE%" "%AGENTPARK_WORKSPACE_ROOT%\scripts\launch_windows_server.py"
if errorlevel 1 (
    echo [ERROR] Failed to start AgentPark web server in background.
    exit /b %errorlevel%
)
set "AGENTPARK_SERVER_LAUNCHED=1"
echo [INFO] Waiting for the new web server to become ready...
"%PYTHON_EXE%" -m src.startup_health --workspace-root "%cd%" --process-file "%AGENTPARK_STARTED_PROCESS_FILE%" >"!AGENTPARK_STARTUP_LOG!.health" 2>&1
set "HEALTH_EXIT=!errorlevel!"
type "!AGENTPARK_STARTUP_LOG!.health"
type "!AGENTPARK_STARTUP_LOG!.health" >&3
del /q "!AGENTPARK_STARTUP_LOG!.health"
if "!HEALTH_EXIT!"=="0" call :progress "Startup complete."
exit /b !HEALTH_EXIT!

:stop_existing_workspace_processes
if not exist "scripts\restart_agentpark.ps1" exit /b 0
echo [INFO] Stopping existing AgentPark processes for this workspace...
powershell -NoProfile -ExecutionPolicy Bypass -File "%cd%\scripts\restart_agentpark.ps1" -WorkspaceRoot "%cd%"
if errorlevel 1 (
    echo [ERROR] Failed to stop existing AgentPark processes.
    exit /b %errorlevel%
)
exit /b 0

:register_folder_context_menu
if not exist "scripts\register_folder_context_menu.ps1" exit /b 0
powershell -NoProfile -ExecutionPolicy Bypass -File "%cd%\scripts\register_folder_context_menu.ps1" -WorkspaceRoot "%cd%"
if errorlevel 1 (
    echo [WARN] Failed to register AgentPark folder context menu.
    exit /b 0
)
echo [INFO] AgentPark folder context menu registered.
exit /b 0

:ensure_rg
where rg >nul 2>nul
if not errorlevel 1 (
    echo [INFO] ripgrep detected: rg
    exit /b 0
)

echo [WARN] ripgrep ^(rg^) not found in PATH. Shell rg commands will be unavailable.
where winget >nul 2>nul
if errorlevel 1 (
    echo [WARN] winget not found. Install ripgrep manually: winget install BurntSushi.ripgrep.MSVC
    exit /b 0
)

echo [INFO] Installing ripgrep via winget...
winget install --id BurntSushi.ripgrep.MSVC -e --accept-package-agreements --accept-source-agreements
if errorlevel 1 (
    echo [WARN] ripgrep install failed. Install manually: winget install BurntSushi.ripgrep.MSVC
    exit /b 0
)

where rg >nul 2>nul
if errorlevel 1 (
    echo [WARN] ripgrep installed, but PATH may require a new terminal before rg is available.
) else (
    echo [INFO] ripgrep installed successfully.
)
exit /b 0
