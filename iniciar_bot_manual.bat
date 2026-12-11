@echo off
cd /d "%~dp0"
echo Iniciando Cashea Bot en modo sesion persistente (ventana visible)...
".venv\Scripts\python.exe" bot_cashea.py --headed
pause
