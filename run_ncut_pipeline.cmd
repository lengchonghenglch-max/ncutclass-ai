@echo off
setlocal
cd /d "%~dp0"

if "%~1"=="" (
  echo Usage: run_ncut_pipeline.cmd ^<video-url-or-videoID-or-NewID^> [output-dir]
  exit /b 1
)

set "SOURCE=%~1"
set "OUTPUT_DIR=%~2"
if "%OUTPUT_DIR%"=="" set "OUTPUT_DIR=test_out"

powershell -ExecutionPolicy Bypass -File "%~dp0run_ncut_pipeline.ps1" -Source "%SOURCE%" -OutputDir "%OUTPUT_DIR%"
exit /b %errorlevel%
