@echo off
cd /d "%~dp0"
start "WhatsApp service" cmd /k "cd wa && node server.mjs"
start "Invite app" cmd /k "python -m uvicorn server:app --host 127.0.0.1 --port 8000"
timeout /t 4 >nul
start "" http://127.0.0.1:8000
