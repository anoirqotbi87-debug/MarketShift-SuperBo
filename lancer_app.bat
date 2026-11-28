@echo off
pushd "%~dp0"
echo Lancement du Backend...
set PYTHONIOENCODING=utf-8
start "MarketShift Backend" cmd /k "cd /d "%~dp0" && set PYTHONIOENCODING=utf-8 && .venv\Scripts\python.exe main.py"

echo Lancement du Frontend Dashboard (Production Standalone)...
start "MarketShift Dashboard" cmd /k "cd /d "%~dp0dashboard" && npm run build && xcopy /E /I /Y .next\static .next\standalone\.next\static >nul && (if exist public xcopy /E /I /Y public .next\standalone\public >nul) && set PORT=3000 && node .next\standalone\server.js"

echo Lancement termine ! Vous pourrez voir les fenetres ouvertes.
