@echo off
setlocal
cd /d "%~dp0"
set PYTHONHOME=
set PYTHONPATH=
set "PYTHON_EXE=%LocalAppData%\Programs\Python\Python314\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"

echo [INFO] Building WebUI...
pushd webui
if not exist "node_modules" (
  call npm.cmd install
  if errorlevel 1 goto :fail_webui
)
call npm.cmd run build
if errorlevel 1 goto :fail_webui
popd

echo [INFO] Packaging server executable...
"%PYTHON_EXE%" -m PyInstaller --noconfirm --distpath build\portable AgentPark.spec
if errorlevel 1 goto :fail
"%PYTHON_EXE%" -m scripts.windows_update.server_build "build\portable\AgentPark" "dist"
if errorlevel 1 goto :fail
if not exist "dist\AgentPark.exe" goto :fail

echo [INFO] Packaging the Windows updater...
"%PYTHON_EXE%" -c "import tkinter, psutil, pydantic, cryptography, yaml"
if errorlevel 1 goto :fail
"%PYTHON_EXE%" -m PyInstaller --noconfirm AgentParkUpdater.spec
if errorlevel 1 goto :fail
if not exist "dist\AgentParkUpdater.exe" goto :fail

echo [INFO] Packaging silent remote worker executable...
if exist "dist\AgentParkRemote.exe" del /f /q "dist\AgentParkRemote.exe" >nul 2>nul
"%PYTHON_EXE%" -m PyInstaller --noconfirm --clean AgentParkRemote.spec
if errorlevel 1 goto :fail
if not exist "dist\AgentParkRemote.exe" goto :fail

call :mirror_dir "config" "dist\config"
if errorlevel 1 goto :fail
call :mirror_dir "functions" "dist\functions"
if errorlevel 1 goto :fail
call :mirror_dir "nodes" "dist\nodes"
if errorlevel 1 goto :fail
call :mirror_dir ".agents\skills" "dist\.agents\skills"
if errorlevel 1 goto :fail
call :mirror_dir "plugins" "dist\plugins"
if errorlevel 1 goto :fail
call :mirror_dir "docs" "dist\docs"
if errorlevel 1 goto :fail

echo [INFO] Package complete: dist\AgentPark.exe
echo [INFO] Updater: dist\AgentParkUpdater.exe
echo [INFO] Signed release packages: scripts\build_windows_release.ps1
echo [INFO] Remote worker: dist\AgentParkRemote.exe
echo [INFO] Offline doctor: dist\AgentPark.exe doctor --json
endlocal
exit /b 0

:mirror_dir
set "SRC=%~1"
set "DST=%~2"
if not exist "%SRC%" (
  echo [ERROR] Missing source directory: %SRC%
  exit /b 1
)
echo [INFO] Copying %SRC% to %DST%...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$src = Resolve-Path '%SRC%';" ^
  "$dst = '%DST%';" ^
  "if (Test-Path $dst) { Remove-Item -Recurse -Force $dst };" ^
  "New-Item -ItemType Directory -Force -Path $dst | Out-Null;" ^
  "Copy-Item -Path (Join-Path $src '*') -Destination $dst -Recurse -Force -Exclude '__pycache__','*.pyc'"
if errorlevel 1 (
  echo [ERROR] Failed to copy %SRC% to %DST%
  exit /b 1
)
exit /b 0

:fail_webui
popd

:fail
endlocal
exit /b 1
