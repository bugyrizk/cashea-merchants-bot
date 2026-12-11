@echo off
cd /d "%~dp0"
echo Abriendo Cashea Bot con inicio de sesion limpio (cambiar cuenta)...
".venv\Scripts\python.exe" app_cashea.py --login
pause
