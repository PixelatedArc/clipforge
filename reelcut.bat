@echo off
rem reelcut - ClipForge without the browser UI. Add this folder to PATH to use it from anywhere.
if not exist "%~dp0.venv\Scripts\python.exe" (
  echo reelcut: run setup.bat in %~dp0 first 1>&2
  exit /b 2
)
"%~dp0.venv\Scripts\python.exe" "%~dp0reelcut.py" %*
