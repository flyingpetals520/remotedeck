@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" app.py
  pause
  exit /b
)
where python >nul 2>nul
if errorlevel 1 (
  echo Python 3.9+ is required. Install Python and add it to PATH.
  pause
  exit /b 1
)
python app.py
pause
