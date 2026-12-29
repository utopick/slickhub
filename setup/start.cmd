@echo off
cd /d "%~dp0.."
echo Starting Local AI Hub on http://127.0.0.1:8765 ...
start "" "http://127.0.0.1:8765"
uv run uvicorn server:app --host 127.0.0.1 --port 8765 --reload
pause
