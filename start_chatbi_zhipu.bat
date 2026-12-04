@echo off
rem ChatBI local launcher - Zhipu slot (temporary pin), verified 2026-12-04.
rem Load .env first: plain uvicorn without it runs MOCK mode.
cd /d D:\code\ai\chatbi
set PY=%~dp0.venv\Scripts\python.exe
if not exist "%PY%" set PY=C:\Users\hannah\.workbuddy\binaries\python\envs\default\Scripts\python.exe
if not exist "%PY%" (
  echo [ERROR] python not found
  pause
  exit /b 1
)
if not exist "%~dp0.env" (
  echo [ERROR] .env not found
  pause
  exit /b 1
)
for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%~dp0.env") do set "%%A=%%B"
set CHATBI_USE_GATEWAY=1
set CHATBI_PRIMARY_SLOT=backup-glm-flash
echo [1/2] Backend: http://127.0.0.1:8000  (primary: Zhipu glm-5.3-flash, fallback: DeepSeek)
echo [2/2] Zhipu key expires soon: remove CHATBI_PRIMARY_SLOT line to fall back to DeepSeek.
start "" http://127.0.0.1:8000
"%PY%" -m uvicorn main:app --port 8000
pause
