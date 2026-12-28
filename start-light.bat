@echo off
setlocal
cd /d "%~dp0"
set "HOST=127.0.0.1"
set "PORT=5001"
echo [bili2vrc light] http://127.0.0.1:5001
rem Share the regular dependency checks, yt-dlp update and Nuxt build.
call "%~dp0start.bat"
exit /b %errorlevel%
