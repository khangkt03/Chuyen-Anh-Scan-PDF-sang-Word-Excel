@echo off
cd /d "%~dp0backend"
start "" "http://127.0.0.1:8088"
"..\.venv\Scripts\uvicorn.exe" app.main:app --host 127.0.0.1 --port 8088
