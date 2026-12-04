@echo off
rem ChatBI local launcher - double click to start (SQLite mode, no Docker needed)
cd /d D:\code\ai\chatbi
set PY=C:\Users\hannah\.workbuddy\binaries\python\envs\default\Scripts\python.exe

if not exist "%PY%" (
  echo [ERROR] python not found: %PY%
  pause
  exit /b 1
)

echo [1/2] Checking dependencies (first run downloads packages, takes a few minutes)...
"%PY%" -m pip install -q fastapi uvicorn openai python-dotenv numpy "psycopg[binary]" pgvector "langgraph>=1.0,<2"
if errorlevel 1 (
  echo [ERROR] pip install failed - check your network and run again
  pause
  exit /b 1
)

echo [2/2] Starting server: http://127.0.0.1:8000
start "" http://127.0.0.1:8000
"%PY%" -m uvicorn main:app --port 8000
pause
