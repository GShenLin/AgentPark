@echo off
setlocal
if not "%~1"=="" exit /b 2
"%~dp0..\AgentPark.exe" --restart
exit /b %errorlevel%
