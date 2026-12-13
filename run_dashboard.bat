@echo off
cd /d "%~dp0"
echo Starting SentinelNOC Central Dashboard on http://127.0.0.1:8080 ...
".venv\Scripts\python.exe" -m uvicorn app.main:app --host 0.0.0.0 --port 8080
pause
