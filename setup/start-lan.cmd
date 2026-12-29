@echo off
cd /d "%~dp0.."
echo Starting Local AI Hub on LAN (http://0.0.0.0:8765) ...
echo Abre desde otro equipo de tu red: http://^<IP-DE-ESTE-PC^>:8765
echo Recuerda permitir el puerto 8765 en red Privada del Firewall de Windows.
start "" "http://127.0.0.1:8765"
uv run uvicorn server:app --host 0.0.0.0 --port 8765 --reload
pause
