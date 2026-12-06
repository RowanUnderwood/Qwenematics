@echo off
REM ============================================================
REM  ComfyUI - harness instance on the RTX Spark laptop (Krea 2 + MiniMax H3)
REM ============================================================
REM  Runs Comfy Desktop's own installed ComfyUI headless (no app
REM  window), so Qwenematics can start, stop and port-check it.
REM  Models, input and output are the ones Comfy Desktop uses.
REM  Offline: no ComfyUI-Manager (it checks the network), and the
REM  Hugging Face libraries are told not to go online.
REM  Port 8188 is also Comfy Desktop's port: if the Desktop app is
REM  open, Qwenematics just uses that server and this one is not needed.
REM ============================================================
setlocal
set "DESKTOP=%LOCALAPPDATA%\Comfy-Desktop"
set "COMFY_DIR=%DESKTOP%\ComfyUI-Installs\ComfyUI\ComfyUI"
set "SHARED=%DESKTOP%\ComfyUI-Shared"
set "MODEL_PATHS=%APPDATA%\Comfy Desktop\instance-model-paths\inst-1793876082227.yaml"
set "PORT=8188"
set "HF_HUB_OFFLINE=1"
set "TRANSFORMERS_OFFLINE=1"

if not exist "%COMFY_DIR%\main.py" (
    echo ERROR: Comfy Desktop's ComfyUI not found at %COMFY_DIR%
    pause
    exit /b 1
)
cd /d "%COMFY_DIR%"
title ComfyUI harness - port %PORT% - RTX Spark
echo Starting ComfyUI on port %PORT% (Krea 2 + MiniMax H3, RTX Spark)
set "EXTRA="
if exist "%MODEL_PATHS%" set EXTRA=--extra-model-paths-config "%MODEL_PATHS%"
.venv\Scripts\python.exe main.py ^
    --listen 127.0.0.1 ^
    --port %PORT% ^
    --disable-auto-launch ^
    --reserve-vram 6 ^
    --input-directory "%SHARED%\input" ^
    --output-directory "%SHARED%\output" ^
    %EXTRA%
endlocal
pause
