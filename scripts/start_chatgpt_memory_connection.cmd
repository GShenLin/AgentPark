@echo off
setlocal
powershell.exe -NoProfile -File "%~dp0start_chatgpt_memory_connection.ps1"
if errorlevel 1 pause
