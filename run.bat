@echo off
cd /d "%~dp0"
"%~dp0.venv\Scripts\python.exe" run_all.py --no-launch %*
if "%~1"=="" pause
