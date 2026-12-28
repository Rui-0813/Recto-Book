@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================
echo   AI Chat Book - Engine Check
echo ============================================
echo.

"D:\Myapps\Python.3.14.6\python.exe" tools\check_engine.py

echo.
echo Press any key to close.
pause >nul
