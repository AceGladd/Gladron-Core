@echo off
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_gladron.ps1" %*
set "GLADRON_EXIT=%ERRORLEVEL%"
if not "%GLADRON_EXIT%"=="0" (
  echo.
  echo Gladron Core failed to start ^(exit code %GLADRON_EXIT%^).
  echo See "%LOCALAPPDATA%\Gladron\logs" for logs and launcher-crash.txt.
  echo %CMDCMDLINE% | findstr /I /C:"%~f0" >nul
  if not errorlevel 1 pause
)
exit /b %GLADRON_EXIT%
