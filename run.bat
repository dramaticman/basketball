@echo off
cd /d "%~dp0"
"C:/Users/haife/.workbuddy/binaries/python/versions/3.13.12/python.exe" run_all.py --no-launch %*
if "%~1"=="" pause
