@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_gladron.ps1" %*
exit /b %ERRORLEVEL%
