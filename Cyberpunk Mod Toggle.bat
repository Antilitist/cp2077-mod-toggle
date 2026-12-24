@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "APP=%~dp0cp_mod_toggle.pyw"

call :try_launch pyw -3
if not errorlevel 1 exit /b 0
call :try_launch pythonw
if not errorlevel 1 exit /b 0
call :try_launch py -3
if not errorlevel 1 exit /b 0
call :try_launch python
if not errorlevel 1 exit /b 0

echo.
echo Cyberpunk 2077 Mod Toggle needs Python 3.10 or newer.
echo Install Python from https://www.python.org/downloads/
echo During setup, tick "Add python.exe to PATH".
echo Then double-click this file again.
echo.
pause
exit /b 1

:try_launch
where %1 >nul 2>&1
if errorlevel 1 exit /b 1
%* -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if errorlevel 1 exit /b 1
start "" %* "%APP%"
exit /b 0
