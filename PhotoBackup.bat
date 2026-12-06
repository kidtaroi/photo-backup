@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "PY="
where python >nul 2>&1
if %ERRORLEVEL% equ 0 set "PY=python"
if defined PY (
  %PY% --version >nul 2>&1
  if errorlevel 1 set "PY="
)
if not defined PY (
  where py >nul 2>&1
  if %ERRORLEVEL% equ 0 set "PY=py -3"
)
if defined PY (
  %PY% --version >nul 2>&1
  if errorlevel 1 set "PY="
)

if not defined PY (
  echo Python 3 was not found. Installing a private portable copy...
  call :install_python
  if errorlevel 1 goto :failed
  set "PY=%LOCALAPPDATA%\PhotoBackup\python\python.exe"
)

%PY% --version >nul 2>&1
if errorlevel 1 goto :failed
%PY% "%~dp0photo_backup.py"
pause
exit /b 0

:install_python
set "DEST=%LOCALAPPDATA%\PhotoBackup"
set "PYEXE=%DEST%\python\python.exe"
if exist "%PYEXE%" exit /b 0
if not exist "%DEST%\python" mkdir "%DEST%\python"
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference='Stop';" ^
  "$url='https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip';" ^
  "$zip='%DEST%\python.zip';" ^
  "$expected='4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3';" ^
  "Invoke-WebRequest -Uri $url -OutFile $zip;" ^
  "$actual=(Get-FileHash -Algorithm SHA256 $zip).Hash.ToLower();" ^
  "if ($actual -ne $expected) { throw 'Python checksum mismatch' };" ^
  "Expand-Archive -Force $zip '%DEST%\python';" ^
  "$pth='%DEST%\python\python312._pth';" ^
  "(Get-Content $pth) -replace '^#import site','import site' | Set-Content $pth;" ^
  "$getpip=Join-Path $env:TEMP 'get-pip.py';" ^
  "Invoke-WebRequest -Uri 'https://bootstrap.pypa.io/get-pip.py' -OutFile $getpip;" ^
  "& '%PYEXE%' $getpip --user"
if errorlevel 1 (
  echo Could not install portable Python.
  exit /b 1
)
exit /b 0

:failed
echo Photo Backup could not start. Install Python 3 from python.org and try again.
pause
exit /b 1
