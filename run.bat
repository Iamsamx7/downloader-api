@echo off
REM Start the Video Downloader API on http://localhost:8000
cd /d "%~dp0"
python -m uvicorn main:app --reload --port 8000
pause
