@echo off
cd /d "%~dp0"
if not exist "logs" mkdir "logs"
:loop
".venv\Scripts\streamlit.exe" run app.py --server.port 8501 --server.headless true >> "logs\dashboard.log" 2>&1
echo [%date% %time%] streamlit exited, restarting in 3s... >> "logs\dashboard.log"
timeout /t 3 /nobreak >nul
goto loop
