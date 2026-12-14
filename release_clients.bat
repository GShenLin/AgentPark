@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONPATH="
set "PYTHONHOME="
uv run --no-project --python 3.11 python -u -m scripts.one_click_release
set "release_status=%errorlevel%"
if not "%release_status%"=="0" (
  echo.
  echo Release failed. Fix the error above and double-click again to retry.
  pause
)
exit /b %release_status%
