@echo off
setlocal EnableExtensions
title Build DeskTrackAgent.exe (no Python needed on employee PCs)

cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
  echo Python is required on THIS build machine only.
  pause
  exit /b 1
)

echo Installing PyInstaller + requests...
python -m pip install --upgrade pip pyinstaller requests
if errorlevel 1 (
  echo pip failed.
  pause
  exit /b 1
)

echo Building one-file DeskTrackAgent.exe ...
python -m PyInstaller --noconfirm --clean --onefile --windowed --name DeskTrackAgent desktrack_agent.py
if errorlevel 1 (
  echo Build failed.
  pause
  exit /b 1
)

if not exist "dist\DeskTrackAgent.exe" (
  echo Output missing: dist\DeskTrackAgent.exe
  pause
  exit /b 1
)

copy /Y "dist\DeskTrackAgent.exe" "DeskTrackAgent.exe" >nul
echo.
echo DONE: agent\DeskTrackAgent.exe
echo Copy this file to the VPS with the app, then restart the server.
echo 1-Click Connect will download it automatically — employees need NO Python.
echo.
pause
exit /b 0
