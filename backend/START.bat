@echo off
title Solar Analytics Platform
color 0A
echo.
echo  ======================================
echo    Solar Analytics Platform - Starting
echo  ======================================
echo.

cd /d "%~dp0backend"

:: Open browser after 4 seconds
start /b cmd /c "timeout /t 4 /nobreak >nul && start http://localhost:8080"

echo  Server running at: http://localhost:8080
echo  Keep this window open. Close it to stop.
echo  ----------------------------------------
echo.

python -m uvicorn main:app --port 8080 --host 127.0.0.1

echo.
echo  Server stopped. Press any key to close.
pause >nul
