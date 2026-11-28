@echo off
rem Windows entry point for setup_dev.ps1. Double-click it or run it from cmd.exe.
rem Arguments are passed through, e.g.: setup_dev.bat -CorePath ..\T6-B2CORE
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup_dev.ps1" %*
set "B2_SETUP_EXIT=%ERRORLEVEL%"
rem Keep the window open when launched by double-click (Explorer runs cmd /c "<this file>").
echo %CMDCMDLINE% | find /i "%~nx0" >nul
if not errorlevel 1 pause
exit /b %B2_SETUP_EXIT%
