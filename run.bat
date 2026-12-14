@echo off
title MCPConnect
cd /d "%~dp0"
echo Starting MCPConnect at http://127.0.0.1:8000 ...
start http://127.0.0.1:8000
python server.py
pause
