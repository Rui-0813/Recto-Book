@echo off
rem Run Recto from source, sharing the packaged app's library.
rem Without ACB_LIBRARY dev reads .\library\ and the two roots drift apart.
set "ACB_LIBRARY=%APPDATA%\ai-chat-book\library"
cd /d "%~dp0"
python -X utf8 run.py
if errorlevel 1 pause
