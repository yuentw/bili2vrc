@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" goto setup
if not exist "frontend\.output\public\index.html" goto setup
set "HOST=127.0.0.1"
set "PORT=5001"
set "PATH=%CD%\.venv\Scripts;%CD%\.bun\bin;%PATH%"
echo [bili2vrc light] http://127.0.0.1:5001
".venv\Scripts\python.exe" app.py
if errorlevel 1 pause
exit /b

:setup
echo Run uv sync --frozen and build the frontend with bun install --frozen-lockfile and bun run generate in frontend.
pause
exit /b 1
