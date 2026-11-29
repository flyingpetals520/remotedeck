@echo off
setlocal
net session >nul 2>&1
if errorlevel 1 (
  echo Please run this file as Administrator.
  pause
  exit /b 1
)
netsh advfirewall firewall add rule name="Paper Console 8787" dir=in action=allow protocol=TCP localport=8787
echo Firewall rule added for TCP port 8787.
pause
